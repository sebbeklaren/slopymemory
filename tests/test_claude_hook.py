"""The session-start hook in Claude Code's settings.json: added, found and removed by its command alone, with every
other key and hook left as it was, and an unparseable file never overwritten."""
import json
import pytest
from slopymemory.harnesses import claude_hook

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
