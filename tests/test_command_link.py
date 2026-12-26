"""`slopymem` on PATH: a link in the user's bin folder to the venv's command — never a shell rc edit, never a
`slopymem` that is not ours replaced."""
import os
from pathlib import Path
import pytest
from slopymemory import command_link as cl
from portable import task_gap

COMMAND_LINK = "the command link is a symlink; Windows gets a .cmd shim later in the plan"


@pytest.fixture
def venv_cmd(tmp_path):
    t = tmp_path / "home" / "venv" / "bin" / "slopymem"; t.parent.mkdir(parents=True); t.write_text("#!x\n")
    return t


def test_bin_dir_is_xdg_bin_home_else_local_bin(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_BIN_HOME", str(tmp_path / "xb"))
    assert cl.bin_dir() == tmp_path / "xb"
    monkeypatch.delenv("XDG_BIN_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cl.bin_dir() == tmp_path / ".local" / "bin"


@task_gap(COMMAND_LINK)
def test_a_missing_bin_folder_is_created_and_the_link_is_ours(tmp_path, venv_cmd):
    b = tmp_path / "bin"
    assert cl.state(b, venv_cmd) == "absent"
    assert cl.ensure(b, venv_cmd) is True
    assert (b / "slopymem").is_symlink() and (b / "slopymem").resolve() == venv_cmd.resolve()
    assert cl.state(b, venv_cmd) == "present"
    assert cl.ensure(b, venv_cmd) is False


@task_gap(COMMAND_LINK)
def test_a_link_to_an_older_venv_is_stale_and_replaced(tmp_path, venv_cmd):
    b = tmp_path / "bin"; b.mkdir()
    (b / "slopymem").symlink_to(tmp_path / "old" / "venv" / "bin" / "slopymem")     # dangling, an older home
    assert cl.state(b, venv_cmd) == "stale"
    assert cl.ensure(b, venv_cmd) is True and cl.state(b, venv_cmd) == "present"


def test_a_foreign_command_is_never_touched(tmp_path, venv_cmd):
    b = tmp_path / "bin"; b.mkdir()
    (b / "slopymem").write_text("someone else's\n")
    assert cl.state(b, venv_cmd) == "foreign"
    with pytest.raises(OSError, match="not slopymemory's"):
        cl.ensure(b, venv_cmd)
    assert (b / "slopymem").read_text() == "someone else's\n"
    assert cl.remove(b, venv_cmd) is False and (b / "slopymem").exists()
    (b / "slopymem").unlink(); (b / "slopymem").symlink_to("/usr/bin/true")
    assert cl.state(b, venv_cmd) == "foreign" and cl.remove(b, venv_cmd) is False


def test_a_bin_path_that_is_a_file_is_blocked(tmp_path, venv_cmd):
    b = tmp_path / "bin"; b.write_text("a file")
    assert cl.state(b, venv_cmd) == "blocked"
    with pytest.raises(OSError, match="not a folder"):
        cl.ensure(b, venv_cmd)


@task_gap(COMMAND_LINK)
def test_remove_takes_only_our_link(tmp_path, venv_cmd):
    b = tmp_path / "bin"
    cl.ensure(b, venv_cmd)
    assert cl.remove(b, venv_cmd) is True and not (b / "slopymem").exists() and not (b / "slopymem").is_symlink()
    assert cl.remove(b, venv_cmd) is False


def test_on_path_compares_resolved_entries(tmp_path):
    b = tmp_path / "bin"; b.mkdir()
    alias = tmp_path / "alias"; alias.symlink_to(b)
    assert cl.on_path(b, f"/usr/bin{os.pathsep}{b}/")
    assert cl.on_path(b, f"{alias}{os.pathsep}/usr/bin")
    assert not cl.on_path(b, "/usr/bin:/bin")
    assert not cl.on_path(b, "")
