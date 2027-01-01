"""The launcher fingerprints the files an agent names, inside the project only; the hash leaves, the bytes never do."""
import hashlib
import os
from types import SimpleNamespace as T

import pytest

from portable import WINDOWS

from slopymemory import anchors


def _h(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def test_sha256_of_a_file_under_the_root(tmp_path):
    (tmp_path / "src").mkdir(); (tmp_path / "src" / "a.py").write_bytes(b"x = 1\n")
    assert anchors.sha256_of(tmp_path, "src/a.py") == _h(b"x = 1\n")
    assert anchors.sha256_of(tmp_path, "./src//a.py") == _h(b"x = 1\n")


def test_sha256_streams_a_large_file(tmp_path, monkeypatch):
    data = b"z" * (3 * 1024 * 1024 + 7)
    (tmp_path / "big.bin").write_bytes(data)
    reads = []
    real_open = open

    class Spy:
        def __init__(self, f): self.f = f
        def __enter__(self): return self
        def __exit__(self, *a): return self.f.__exit__(*a)
        def read(self, n=-1):
            reads.append(n)
            return self.f.read(n)

    monkeypatch.setattr("builtins.open", lambda *a, **k: Spy(real_open(*a, **k)))
    assert anchors.sha256_of(tmp_path, "big.bin") == _h(data)
    assert reads and all(n > 0 for n in reads), "read whole instead of in chunks"


@pytest.mark.parametrize("rel", ["missing.py", "dir", "../outside.py", "/etc/hostname", "link_out", ""])
def test_not_a_readable_file_under_the_root_is_none(tmp_path, rel):
    root = tmp_path / "proj"; root.mkdir(); (root / "dir").mkdir()
    (tmp_path / "outside.py").write_text("not yours")
    (root / "link_out").symlink_to(tmp_path / "outside.py")
    assert anchors.sha256_of(root, rel) is None


def test_fill_only_touches_entries_without_a_sha256_key(tmp_path):
    (tmp_path / "a.py").write_text("a")
    args = {"text": "x", "files": [{"path": "a.py"}, {"path": "b.py", "sha256": "f" * 64},
                                                  {"path": "c.py", "sha256": None}, "junk"]}
    got = anchors.fill("memory_save", args, tmp_path)
    assert got["files"][0] == {"path": "a.py", "sha256": _h(b"a")}
    assert got["files"][1:] == args["files"][1:]
    assert args["files"][0] == {"path": "a.py"}, "the caller's dict is not changed"


def test_fill_on_save_refuses_an_unreadable_file_by_name(tmp_path):
    with pytest.raises(anchors.Unreadable) as e:
        anchors.fill("memory_save", {"files": [{"path": "nope.py"}]}, tmp_path)
    assert "nope.py" in str(e.value)


def test_fill_on_retrieve_sends_an_unreadable_file_as_gone(tmp_path):
    got = anchors.fill("memory_retrieve", {"files": [{"path": "nope.py"}]}, tmp_path)
    assert got["files"] == [{"path": "nope.py", "sha256": None}]


def test_needs_and_other_tools():
    assert anchors.needs("memory_save", {"files": [{"path": "a"}]})
    assert not anchors.needs("memory_save", {"files": []}) and not anchors.needs("memory_save", {})
    assert not anchors.needs("memory_ping", {"files": [{"path": "a"}]})


def test_server_takes_files_reads_the_schemas():
    new = [T(name=n, input_schema={"properties": {"files": {}}}) for n in anchors.TOOLS]
    old = [T(name=n, input_schema={"properties": {"text": {}}}) for n in anchors.TOOLS]
    assert anchors.server_takes_files(new) and not anchors.server_takes_files(old)


def test_fill_cleans_a_path_the_way_the_server_does_before_hashing(tmp_path):
    """A stray space or ./ must not make an existing file look gone: the launcher hashes and forwards the same path
    the server will store."""
    (tmp_path / "src").mkdir(); (tmp_path / "src" / "a.py").write_text("a")
    got = anchors.fill("memory_retrieve", {"files": [{"path": " ./src//a.py "}]}, tmp_path)
    assert got["files"] == [{"path": "src/a.py", "sha256": _h(b"a")}]
    saved = anchors.fill("memory_save", {"files": [{"path": "src/a.py "}]}, tmp_path)
    assert saved["files"] == [{"path": "src/a.py", "sha256": _h(b"a")}]


def test_fill_passes_a_path_the_server_would_refuse_unchanged(tmp_path):
    entry = {"path": "src\\a.py"}
    assert anchors.fill("memory_save", {"files": [entry]}, tmp_path)["files"] == [entry]


def test_fill_passes_a_path_with_a_nul_unchanged_for_the_server_to_refuse(tmp_path):
    entry = {"path": "a\x00b.py"}
    assert anchors.fill("memory_save", {"files": [entry]}, tmp_path)["files"] == [entry]
    assert anchors.sha256_of(tmp_path, "a\x00b.py") is None


def test_the_unreadable_message_names_the_file_not_the_project_root(tmp_path):
    with pytest.raises(anchors.Unreadable) as e:
        anchors.fill("memory_save", {"files": [{"path": "nope.py"}]}, tmp_path)
    assert "nope.py" in str(e.value) and str(tmp_path) not in str(e.value)


# ---- mark: every anchor of a retrieve answer says whether its file is unchanged, changed or gone ----

def _answer(*files, **extra):
    return {"status": "ok", "results": [{"memory_id": "m1", "score": 0.9, "text": "t", "files": list(files), **extra}]}


def _ref(path, data: bytes = b"x\n", **extra):
    return {"path": path, "sha256": _h(data), **extra}


def test_mark_says_unchanged_changed_or_gone(tmp_path):
    (tmp_path / "same.py").write_bytes(b"x\n"); (tmp_path / "new.py").write_bytes(b"y\n")
    payload = _answer(_ref("same.py"), _ref("new.py", line=3), _ref("gone.py"))
    got = anchors.mark(payload, tmp_path)
    assert got["results"][0]["files"] == [_ref("same.py", stale=False), _ref("new.py", line=3, stale=True),
                                          _ref("gone.py", missing=True)]
    assert payload == _answer(_ref("same.py"), _ref("new.py", line=3), _ref("gone.py")), "the caller's dict is not changed"


def test_mark_counts_a_symlink_out_of_the_project_as_gone(tmp_path):
    root = tmp_path / "proj"; root.mkdir()
    (tmp_path / "outside.py").write_bytes(b"x\n")
    (root / "link.py").symlink_to(tmp_path / "outside.py")
    assert anchors.mark(_answer(_ref("link.py")), root)["results"][0]["files"] == [_ref("link.py", missing=True)]
    assert anchors.mark(_answer(_ref("link.py")), root, max_bytes=1)["results"][0]["files"] == [
        _ref("link.py", missing=True)], "the size of a file outside the project is no concern"


def test_mark_leaves_the_servers_marks(tmp_path):
    (tmp_path / "a.py").write_bytes(b"x\n")
    marked = [_ref("a.py", stale=True), _ref("a.py", missing=True), _ref("gone.py", stale=False)]
    assert anchors.mark(_answer(*marked), tmp_path) == _answer(*marked)


def test_mark_reaches_memories_nested_in_a_result(tmp_path):
    (tmp_path / "a.py").write_bytes(b"x\n")
    nested = lambda: {"memory_id": "n", "text": "t", "files": [_ref("a.py")]}
    got = anchors.mark(_answer(related=[nested()], superseded_by=nested()), tmp_path)["results"][0]
    assert got["related"][0]["files"] == got["superseded_by"]["files"] == [_ref("a.py", stale=False)]
    got = anchors.mark(_answer(superseded_by={"conflict": True, "candidates": [nested()]}), tmp_path)["results"][0]
    assert got["superseded_by"]["candidates"][0]["files"] == [_ref("a.py", stale=False)]


def test_mark_hashes_each_path_once(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_bytes(b"x\n")
    seen, real = [], anchors.sha256_of
    monkeypatch.setattr(anchors, "sha256_of", lambda root, rel: seen.append(rel) or real(root, rel))
    got = anchors.mark(_answer(_ref("a.py", line=1), _ref("a.py", b"old", line=2),
                               related=[{"files": [_ref("a.py")]}]), tmp_path)
    assert seen == ["a.py"]
    assert [f["stale"] for f in got["results"][0]["files"]] == [False, True]


def test_mark_leaves_a_file_over_the_size_bound_unmarked(tmp_path):
    (tmp_path / "big.bin").write_bytes(b"12345"); (tmp_path / "ok.bin").write_bytes(b"1234")
    payload = _answer(_ref("big.bin", b"12345"), _ref("ok.bin", b"1234"))
    got = anchors.mark(payload, tmp_path, max_bytes=4)
    assert got["results"][0]["files"] == [_ref("big.bin", b"12345"), _ref("ok.bin", b"1234", stale=False)]
    assert anchors.MAX_BYTES == 32 << 20


def test_mark_leaves_the_paths_past_the_bound_unmarked(tmp_path):
    for n in ("a", "b", "c"):
        (tmp_path / n).write_bytes(b"x\n")
    payload = _answer(_ref("a"), _ref("b"), _ref("c"), _ref("a", line=2))
    got = anchors.mark(payload, tmp_path, max_paths=2)
    assert got["results"][0]["files"] == [_ref("a", stale=False), _ref("b", stale=False), _ref("c"),
                                          _ref("a", line=2, stale=False)]
    assert anchors.MAX_PATHS == 64


@pytest.mark.parametrize("payload", [
    None, [], "text", {}, {"status": "ok"}, {"status": "ok", "results": None}, {"status": "ok", "results": ["x", 1]},
    {"status": "ok", "results": [{"files": "a.py", "related": 3, "superseded_by": "m2"}]},
    {"status": "ok", "results": [{"files": ["a.py", {}, {"path": 3, "sha256": "f"}, {"path": "a.py"}]}]},
    {"status": "unavailable", "results": [{"files": [{"path": "a.py", "sha256": "f" * 64}]}]},
    {"results": [{"files": [{"path": "a.py", "sha256": "f" * 64}]}]},
])
def test_mark_returns_a_malformed_or_not_ok_answer_unchanged(tmp_path, payload):
    (tmp_path / "a.py").write_bytes(b"x\n")
    assert anchors.mark(payload, tmp_path) == payload


def test_mark_says_missing_for_a_folder_and_for_a_path_with_a_nul(tmp_path):
    (tmp_path / "dir").mkdir()
    got = anchors.mark(_answer(_ref("dir"), _ref("a\x00b")), tmp_path)
    assert got["results"][0]["files"] == [_ref("dir", missing=True), _ref("a\x00b", missing=True)]


@pytest.mark.skipif(WINDOWS, reason="Windows has no FIFOs")
def test_mark_says_missing_for_a_fifo_without_opening_it(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    assert anchors.mark(_answer(_ref("pipe")), tmp_path)["results"][0]["files"] == [_ref("pipe", missing=True)]


@pytest.mark.skipif(WINDOWS or getattr(os, "geteuid", lambda: 1)() == 0, reason="needs POSIX permissions that bind this user")
def test_mark_says_missing_for_a_file_it_may_not_read(tmp_path):
    p = tmp_path / "locked"; p.write_bytes(b"x\n"); p.chmod(0)
    try:
        assert anchors.mark(_answer(_ref("locked")), tmp_path)["results"][0]["files"] == [_ref("locked", missing=True)]
    finally:
        p.chmod(0o600)
