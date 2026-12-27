"""The session-start hook in Claude Code's settings.json: added, found and removed by its command alone, with every
other key and hook left as it was, and an unparseable file never overwritten."""
import json
import pytest
from slopymemory import platform_ops
from slopymemory.harnesses import claude_hook
from portable import mode_is

CMD = "/opt/mem/venv/bin/slopymem session-notice"
OURS = {"matcher": "startup", "hooks": [{"type": "command", "command": CMD}]}


def test_a_missing_file_is_created_with_only_our_hook(tmp_path):
    f = tmp_path / "settings.json"
    assert claude_hook.state(f, CMD) == "absent"
    assert claude_hook.ensure(f, CMD) is True
    assert json.loads(f.read_text()) == {"hooks": {"SessionStart": [OURS]}}
    assert claude_hook.state(f, CMD) == "present"


def test_an_empty_file_counts_as_no_settings(tmp_path):
    f = tmp_path / "settings.json"; f.write_text("")
    assert claude_hook.state(f, CMD) == "absent"
    assert claude_hook.ensure(f, CMD) is True
    assert json.loads(f.read_text()) == {"hooks": {"SessionStart": [OURS]}}


def test_other_keys_and_hooks_are_kept_and_a_second_ensure_adds_nothing(tmp_path):
    f = tmp_path / "settings.json"
    theirs = {"matcher": "", "hooks": [{"type": "command", "command": "echo hi"}]}
    other = {"model": "x", "hooks": {"SessionStart": [theirs], "Stop": [{"hooks": [{"type": "command", "command": "b"}]}]}}
    f.write_text(json.dumps(other))
    assert claude_hook.ensure(f, CMD) is True
    got = json.loads(f.read_text())
    assert got["model"] == "x" and got["hooks"]["Stop"] == other["hooks"]["Stop"]
    assert got["hooks"]["SessionStart"] == [theirs, OURS]
    assert claude_hook.ensure(f, CMD) is False
    assert json.loads(f.read_text()) == got


def test_a_moved_launcher_replaces_our_entry(tmp_path):
    f = tmp_path / "settings.json"
    claude_hook.ensure(f, "/old/venv/bin/slopymem session-notice")
    assert claude_hook.state(f, CMD) == "stale"
    assert claude_hook.ensure(f, CMD) is True
    assert json.loads(f.read_text()) == {"hooks": {"SessionStart": [OURS]}}


def test_an_unparseable_file_is_refused_and_never_written(tmp_path):
    f = tmp_path / "settings.json"; f.write_text("{ not json")
    assert claude_hook.state(f, CMD) == "unreadable"
    with pytest.raises(OSError, match="settings.json"):
        claude_hook.ensure(f, CMD)
    assert f.read_text() == "{ not json"
    assert claude_hook.remove(f) is False and f.read_text() == "{ not json"


def test_remove_takes_only_ours_and_drops_an_emptied_list(tmp_path):
    f = tmp_path / "settings.json"
    theirs = {"matcher": "", "hooks": [{"type": "command", "command": "echo hi"}]}
    f.write_text(json.dumps({"hooks": {"SessionStart": [theirs]}}))
    claude_hook.ensure(f, CMD)
    assert claude_hook.remove(f) is True
    assert json.loads(f.read_text()) == {"hooks": {"SessionStart": [theirs]}}
    f.write_text(json.dumps({"model": "x"}))
    claude_hook.ensure(f, CMD)
    assert claude_hook.remove(f) is True
    assert json.loads(f.read_text()) == {"model": "x"}
    assert claude_hook.remove(f) is False
    assert claude_hook.remove(tmp_path / "missing.json") is False


def test_a_symlinked_settings_file_is_written_through_and_keeps_its_mode(tmp_path):
    """A dotfiles-managed settings.json stays a link, and a 0600 file stays 0600."""
    real = tmp_path / "dotfiles" / "settings.json"; real.parent.mkdir()
    real.write_text('{"model": "x"}'); real.chmod(0o600)
    link = tmp_path / "settings.json"; link.symlink_to(real)
    assert claude_hook.ensure(link, CMD) is True
    assert link.is_symlink() and mode_is(real, 0o600)
    assert json.loads(real.read_text())["hooks"] == {"SessionStart": [OURS]}
    assert claude_hook.remove(link) is True
    assert link.is_symlink() and json.loads(real.read_text()) == {"model": "x"}
    assert mode_is(real, 0o600)


def test_an_odd_hook_shape_reads_as_unreadable_not_a_crash(tmp_path):
    """A hand-made entry whose `hooks` is not a list must not raise out of state() — uninstall calls it."""
    f = tmp_path / "settings.json"
    for odd in ('{"hooks": {"SessionStart": [{"hooks": 5}]}}', '{"hooks": {"SessionStart": [{"hooks": [5]}]}}',
                '{"hooks": {"SessionStart": [7]}}'):
        f.write_text(odd)
        assert claude_hook.state(f, CMD) in ("absent", "unreadable")
        assert claude_hook.remove(f) is False and f.read_text() == odd


def test_removing_our_hook_from_a_file_that_held_nothing_else_removes_the_file(tmp_path):
    """Left as `{}` it would be a file slopymemory made and the user never needed; Claude Code reads a missing
    settings file the same as an empty one."""
    f = tmp_path / "settings.json"
    claude_hook.ensure(f, CMD)
    assert claude_hook.remove(f) is True
    assert not f.exists()


def test_a_symlinked_settings_file_left_empty_is_kept_as_an_empty_object(tmp_path):
    """A dotfiles-managed link is the user's: it is written through, never deleted."""
    real = tmp_path / "dotfiles" / "settings.json"; real.parent.mkdir()
    link = tmp_path / "settings.json"; link.symlink_to(real)
    claude_hook.ensure(link, CMD)
    assert claude_hook.remove(link) is True
    assert link.is_symlink() and json.loads(real.read_text()) == {}


# --- Windows: the hook is spawned without a shell (exec form), found again in every spelling ---------------------------

WIN_EXE = r"C:\Users\Åsa Öberg\.slopymemory\venv\Scripts\slopymem.exe"


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)


def test_hook_command_on_windows_quotes_a_path_with_spaces(tmp_path, windows):
    """The command is the quoted path and the verb; what settings.json gets is Claude Code's exec form, which no shell
    reads: PowerShell (the shell when Git Bash is missing) only prints a command that starts with a quoted path."""
    cmd = claude_hook.command(WIN_EXE)
    assert cmd == f'"{WIN_EXE}" session-notice'
    f = tmp_path / "settings.json"
    assert claude_hook.ensure(f, cmd) is True
    assert json.loads(f.read_text(encoding="utf-8")) == {"hooks": {"SessionStart": [
        {"matcher": "startup", "hooks": [{"type": "command", "command": WIN_EXE, "args": ["session-notice"]}]}]}}
    assert claude_hook.state(f, cmd) == "present" and claude_hook.ensure(f, cmd) is False
    assert claude_hook.state(f, "") == "stale"                   # how uninstall asks whether one of ours is there
    assert claude_hook.remove(f) is True and not f.exists()


@pytest.mark.parametrize("old", [f"{WIN_EXE} session-notice", f'"{WIN_EXE}" session-notice'])
def test_an_old_unquoted_hook_of_ours_is_recognised_and_updated(tmp_path, windows, old):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": old}]}]}}),
                 encoding="utf-8")
    cmd = claude_hook.command(WIN_EXE)
    assert claude_hook.state(f, cmd) == "stale" and claude_hook.ensure(f, cmd) is True
    assert len(json.loads(f.read_text(encoding="utf-8"))["hooks"]["SessionStart"]) == 1
    assert claude_hook.state(f, cmd) == "present"


def test_settings_with_crlf_keep_crlf(tmp_path):
    f = tmp_path / "settings.json"; f.write_bytes(b'{\r\n  "model": "x"\r\n}\r\n')
    assert claude_hook.ensure(f, CMD) is True
    data = f.read_bytes()
    assert data.count(b"\r\n") == data.count(b"\n") > 3
    assert claude_hook.remove(f) is True
    assert f.read_bytes() == b'{\r\n  "model": "x"\r\n}\r\n'
