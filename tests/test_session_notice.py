"""`slopymem session-notice`: a harness's session-start hook. In a folder with no store it tells the USER (one line)
and the agent (the no-store notice), once per folder; anywhere else it prints nothing. It never raises, never starts
anything, and writes only its own list of folders already told."""
import json, os, subprocess, sys
from pathlib import Path
from slopymemory import session_notice
from slopymemory.registry import Registry
from slopymemory.store import Store
from slopymemory.usage_rules import no_store_notice


def _stdin(folder) -> str:
    return json.dumps({"session_id": "s", "hook_event_name": "SessionStart", "source": "startup", "cwd": str(folder)})


def _linked(tmp_home, tmp_path, name="proj"):
    repo = tmp_path / name; repo.mkdir()
    tmp_home.mkdir(exist_ok=True)
    Store(name=name, dialect="coding", port=8799, database=f"{name}_memory", postgres="system").save()
    r = Registry.load(); r.link(repo, name); r.save()
    return repo


def test_a_folder_without_a_store_tells_the_user_and_the_agent_once(tmp_home, tmp_path):
    tmp_home.mkdir()
    folder = tmp_path / "laptop"; folder.mkdir()
    out = json.loads(session_notice.output(_stdin(folder)))
    assert out["systemMessage"] == (f"slopymemory: no memory store for {folder.resolve()} — nothing is saved here. "
                                    "Ask Claude to set one up, or ignore this folder.")
    assert out["hookSpecificOutput"] == {"hookEventName": "SessionStart",
                                         "additionalContext": no_store_notice(folder.resolve())}
    assert session_notice.output(_stdin(folder)) == ""                    # once per folder
    assert (tmp_home / "noticed").read_text().splitlines() == [str(folder.resolve())]


def test_a_folder_with_a_store_or_inside_a_linked_one_gets_nothing(tmp_home, tmp_path):
    repo = _linked(tmp_home, tmp_path)
    (repo / "sub").mkdir()
    assert session_notice.output(_stdin(repo)) == ""
    assert session_notice.output(_stdin(repo / "sub")) == ""
    assert not (tmp_home / "noticed").exists()


def test_folders_that_can_never_hold_a_store_get_nothing(tmp_home, tmp_path):
    (tmp_path / "x").mkdir()
    _linked(tmp_home, tmp_path / "x")
    for folder in (Path.home(), Path("/"), tmp_path / "x"):              # home, root, an ancestor of a linked folder
        assert session_notice.output(_stdin(folder)) == ""
    assert not (tmp_home / "noticed").exists()


def test_unreadable_input_falls_back_to_the_current_folder(tmp_home, tmp_path, monkeypatch):
    tmp_home.mkdir()
    folder = tmp_path / "here"; folder.mkdir()
    monkeypatch.chdir(folder)
    for bad in ("", "not json", "[]", json.dumps({"cwd": 3})):
        (tmp_home / "noticed").unlink(missing_ok=True)
        assert str(folder.resolve()) in json.loads(session_notice.output(bad))["systemMessage"]


def test_a_broken_registry_or_a_missing_home_never_raises(tmp_home, tmp_path):
    folder = tmp_path / "f"; folder.mkdir()
    assert "systemMessage" in json.loads(session_notice.output(_stdin(folder)))   # no home yet: told, not recorded
    assert not tmp_home.exists()                                                 # and the home is not created
    tmp_home.mkdir()
    (tmp_home / "registry.toml").write_text("[[link]\nthis is not toml")
    assert session_notice.output(_stdin(folder)) == ""


def test_the_cli_prints_the_output_exits_0_and_starts_nothing(tmp_home, tmp_path):
    tmp_home.mkdir()
    folder = tmp_path / "f"; folder.mkdir()
    before = sorted(p.name for p in tmp_home.iterdir())
    env = {**os.environ, "SLOPYMEM_HOME": str(tmp_home)}
    r = subprocess.run([sys.executable, "-m", "slopymemory.cli", "session-notice"], input=_stdin(folder),
                       capture_output=True, text=True, env=env, timeout=20)
    assert r.returncode == 0 and json.loads(r.stdout)["systemMessage"]
    assert sorted(p.name for p in tmp_home.iterdir()) == sorted(before + ["noticed"])


_OK = "slopymemory updated itself 0.6.7 → 0.6.8. What changed: slopymem update --notes"


def _updated():
    from slopymemory import updates
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "ok", "reason": None, "at": "t"})


def test_a_folder_with_a_store_is_told_the_automatic_update_once(tmp_home, tmp_path):
    repo = _linked(tmp_home, tmp_path)
    _updated()
    out = json.loads(session_notice.output(_stdin(repo)))
    assert out == {"systemMessage": _OK,
                   "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": _OK}}
    assert session_notice.output(_stdin(repo)) == ""
    assert not (tmp_home / "noticed").exists()


def test_home_and_root_are_told_the_automatic_update_too(tmp_home, tmp_path):
    tmp_home.mkdir()
    for folder in (Path.home(), Path("/")):
        _updated()
        assert json.loads(session_notice.output(_stdin(folder)))["systemMessage"] == _OK
    assert not (tmp_home / "noticed").exists()


def test_a_folder_without_a_store_gets_the_update_and_the_no_store_line_as_one_message(tmp_home, tmp_path):
    tmp_home.mkdir()
    folder = tmp_path / "laptop"; folder.mkdir()
    _updated()
    out = json.loads(session_notice.output(_stdin(folder)))
    assert out["systemMessage"] == (f"{_OK} slopymemory: no memory store for {folder.resolve()} — nothing is saved "
                                    "here. Ask Claude to set one up, or ignore this folder.")
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert ctx.startswith(_OK) and ctx.endswith(no_store_notice(folder.resolve()))
    assert session_notice.output(_stdin(folder)) == ""                    # both said once


def test_a_folder_already_told_about_its_store_still_gets_the_update_line(tmp_home, tmp_path):
    tmp_home.mkdir()
    folder = tmp_path / "laptop"; folder.mkdir()
    session_notice.output(_stdin(folder))
    _updated()
    assert json.loads(session_notice.output(_stdin(folder)))["systemMessage"] == _OK


def test_an_agent_told_by_the_hook_is_not_told_again_in_its_first_tool_reply(tmp_home, tmp_path):
    from slopymemory import updates
    repo = _linked(tmp_home, tmp_path)
    _updated()
    assert json.loads(session_notice.output(_stdin(repo)))["hookSpecificOutput"]["additionalContext"] == _OK
    assert updates.notice() is None


def test_an_agent_already_told_gets_only_the_users_line_from_the_hook(tmp_home, tmp_path):
    from slopymemory import updates
    folder = tmp_path / "laptop"; folder.mkdir()
    tmp_home.mkdir()
    _updated()
    assert updates.untold("agent") == _OK                                 # told in a tool reply first
    out = json.loads(session_notice.output(_stdin(folder)))
    assert out["systemMessage"].startswith(_OK)
    assert out["hookSpecificOutput"]["additionalContext"] == no_store_notice(folder.resolve())


def test_odd_stdin_never_raises_and_a_non_absolute_or_missing_cwd_says_nothing_of_a_store(tmp_home, tmp_path, monkeypatch):
    tmp_home.mkdir()
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    for bad in (json.dumps({"cwd": "relative/dir"}), json.dumps({"cwd": str(tmp_path / "gone")})):
        assert session_notice.output(bad) == "", bad
    assert not (tmp_home / "noticed").exists()
    for odd in (json.dumps({"cwd": ["x"]}), json.dumps({"cwd": 5}), "[1, 2]", "42", "null"):
        session_notice.output(odd)                                        # no raise (these fall back to the current folder)
    (tmp_home / "noticed").unlink(missing_ok=True)
    _updated()
    out = json.loads(session_notice.output(json.dumps({"cwd": "relative/dir"})))
    assert out["systemMessage"] == _OK                                    # the once-told update line still prints


def test_the_cli_survives_non_utf8_stdin_and_exits_0(tmp_home, tmp_path):
    tmp_home.mkdir()
    env = {**os.environ, "SLOPYMEM_HOME": str(tmp_home)}
    r = subprocess.run([sys.executable, "-m", "slopymemory.cli", "session-notice"], input=b'{"cwd": "\xff\xfe"}',
                       capture_output=True, env=env, timeout=20)
    assert r.returncode == 0 and r.stdout == b"" and b"Traceback" not in r.stderr
