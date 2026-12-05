"""The guard in conftest that fails any test touching the user's real harness files must itself see a change."""
from live_files import snapshot


def test_the_snapshot_sees_a_changed_removed_or_relinked_file(tmp_path):
    (tmp_path / ".claude").mkdir()
    f = tmp_path / ".claude" / "CLAUDE.md"; f.write_text("# slopymemory\nline\n")
    before = snapshot(str(tmp_path))
    f.write_text("")
    assert snapshot(str(tmp_path)) != before
    f.unlink()
    assert snapshot(str(tmp_path))[".claude/CLAUDE.md"] is None
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    (tmp_path / ".local" / "bin" / "slopymem").symlink_to("/a")
    s1 = snapshot(str(tmp_path)); (tmp_path / ".local" / "bin" / "slopymem").unlink()
    (tmp_path / ".local" / "bin" / "slopymem").symlink_to("/b")
    assert snapshot(str(tmp_path)) != s1
