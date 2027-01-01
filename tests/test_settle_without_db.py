"""What a start does with a buffer file an ended server left, by what the database and the files hold: the table of
`LiveStore.settle`, against a stand-in for the database. So it also runs where there is no Postgres (Windows), with the real
files and renames. tests/substrate/test_fit_crash.py runs the same against a real one."""
import contextlib
import dataclasses
import json

import pytest

from agent_memory.spaces import coordinate_sources as cs
from agent_memory.spaces import live_store_state as ls


class At:
    def __init__(self, x): self.x = x


class Database:
    """Answers which ids are there; `placed` is {memory_id: [projector that placed it, ...]}."""
    def __init__(self, there, others): self.placed = {i: ["before"] for i in there + others}
    def cursor(self): return contextlib.nullcontext(self)
    def execute(self, sql, args=None):
        self.rows = [(i,) for i in self.placed if args is None or i in args[0]]
        return self
    def fetchall(self): return self.rows
    def fetchone(self): return self.rows[0] if self.rows else None

    @contextlib.contextmanager
    def transaction(self):
        before = {i: list(v) for i, v in self.placed.items()}
        try:
            yield
        except BaseException:
            self.placed = before
            raise


@pytest.fixture
def start(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "settings", dataclasses.replace(
        ls.settings, m3_buffer_path=str(tmp_path / "buf.jsonl"), m3_projector_path=str(tmp_path / "p.pkl")))

    def place(self, conn, mid, *a, **k):
        conn.placed.setdefault(mid, []).append(self.projector.x)
        return {"semantic": mid}, [], [], 0, 0
    monkeypatch.setattr(ls.LiveStore, "_place", place)

    def go(there="", others="", projector=None, new=None, buffer="abc", n=3):
        (tmp_path / "buf.jsonl").write_text("".join(json.dumps(
            {"memory_id": i, "text": i, "session_key": "s", "scope": None, "now": "2026-01-01T00:00:00+00:00"}) + "\n" for i in buffer))
        for name, x in (("p.pkl", projector), ("p.pkl.new", new)):
            if x == "torn": (tmp_path / name).write_bytes(b"\x80\x04no")
            elif x: cs.save_projector(At(x), str(tmp_path / name))
        go.db, go.fits, go.said = Database(list(there), list(others)), [], []
        s = ls.LiveStore(None, mode="bootstrap", bootstrap_n=n, fit_fn=lambda e, texts: (go.fits.append("".join(texts)), At("refit"))[1])
        s.say = go.said.append
        s.warmup()
        s.settle(go.db)
        return s
    go.files = lambda: sorted(p.name for p in tmp_path.iterdir())
    return go


@pytest.mark.parametrize("state, placed_with, projector, fits", [
    (dict(there="abc", projector="kept"), {}, "kept", 0),
    (dict(there="abc", new="new"), {}, "new", 0),
    (dict(there="abc", projector="torn", new="new"), {}, "new", 0),
    (dict(there="abc"), {}, "refit", 1),
    (dict(there="b", projector="kept"), dict(a="kept", c="kept"), "kept", 0),
    (dict(there="b", new="new"), dict(a="new", c="new"), "new", 0),
    (dict(there="b", projector="torn", new="torn"), dict(a="refit", c="refit"), "refit", 1),
    (dict(others="xy", projector="kept"), dict(a="kept", b="kept", c="kept"), "kept", 0),
    (dict(there="a", buffer="aab", projector="kept"), dict(b="kept"), "kept", 0),
])
def test_an_interrupted_fit_is_finished(start, state, placed_with, projector, fits):
    s = start(**state)
    assert {i: v for i, v in start.db.placed.items() if v != ["before"]} == {i: [x] for i, x in placed_with.items()}
    assert set(start.db.placed) >= set(state.get("buffer", "abc")) and start.fits == ["abc"] * fits
    assert s.warm and s.projector.x == projector and s._buffer == [] and start.files() == ["p.pkl"]
    assert cs.load_projector(ls.settings.m3_projector_path).x == projector


@pytest.mark.parametrize("state", [dict(), dict(new="new"), dict(buffer="ab", there="a"), dict(buffer="ab")])
def test_a_store_before_its_fit_stays_so(start, state):
    s = start(**state)
    assert not s.warm and len(s._buffer) == len(state.get("buffer", "abc")) and start.files() == ["buf.jsonl"] and not start.fits
    assert len(start.said) == 1
    assert ("tried again" in start.said[0]) is (len(s._buffer) >= 3) and ("wait" in start.said[0]) is (len(s._buffer) < 3)


def test_another_database_is_refused(start):
    with pytest.raises(ls.StoreMismatch):
        start(projector="kept")
    assert start.files() == ["buf.jsonl", "p.pkl"] and start.db.placed == {}


def test_a_projector_that_cannot_be_read_now_is_not_replaced(start, monkeypatch):
    real = open

    def busy(path, *a, **k):
        if str(path).endswith("p.pkl"): raise PermissionError(13, "in use", str(path))
        return real(path, *a, **k)
    monkeypatch.setattr(cs, "open", busy, raising=False)
    with pytest.raises(PermissionError):
        start(there="abc", projector="kept")
    monkeypatch.undo()
    assert start.fits == [] and start.files() == ["buf.jsonl", "p.pkl"]
