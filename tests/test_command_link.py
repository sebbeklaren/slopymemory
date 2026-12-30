"""`slopymem` on PATH: a link in the user's bin folder to the venv's command — never a shell rc edit, never a
`slopymem` that is not ours replaced."""
import os
from pathlib import Path
import pytest
from slopymemory import command_link as cl
from slopymemory import platform_ops
from portable import WINDOWS
import shutil
import subprocess
import sys


@pytest.fixture
def venv_cmd(tmp_path):
    t = platform_ops.venv_program(tmp_path / "home" / "venv", "slopymem"); t.parent.mkdir(parents=True); t.write_text("#!x\n")
    return t


def test_bin_dir_is_xdg_bin_home_else_local_bin(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_BIN_HOME", str(tmp_path / "xb"))
    assert cl.bin_dir() == tmp_path / "xb"
    monkeypatch.delenv("XDG_BIN_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cl.bin_dir() == tmp_path / ".local" / "bin"


def test_a_missing_bin_folder_is_created_and_the_link_is_ours(tmp_path, venv_cmd):
    b = tmp_path / "bin"
    assert cl.state(b, venv_cmd) == "absent"
    assert cl.ensure(b, venv_cmd) is True
    assert cl.points_to(cl.link(b)) == venv_cmd
    assert cl.state(b, venv_cmd) == "present"
    assert cl.ensure(b, venv_cmd) is False


def test_a_link_to_an_older_venv_is_stale_and_replaced(tmp_path, venv_cmd):
    b = tmp_path / "bin"; b.mkdir()
    platform_ops.write_link(cl.link(b), platform_ops.venv_program(tmp_path / "old" / "venv", "slopymem"))  # an older home
    assert cl.state(b, venv_cmd) == "stale"
    assert cl.ensure(b, venv_cmd) is True and cl.state(b, venv_cmd) == "present"


def test_a_foreign_command_is_never_touched(tmp_path, venv_cmd):
    b = tmp_path / "bin"; b.mkdir()
    cl.link(b).write_text("someone else's\n")
    assert cl.state(b, venv_cmd) == "foreign"
    with pytest.raises(OSError, match="not slopymemory's"):
        cl.ensure(b, venv_cmd)
    assert cl.link(b).read_text() == "someone else's\n"
    assert cl.remove(b, venv_cmd) is False and cl.link(b).exists()
    cl.link(b).unlink(); platform_ops.write_link(cl.link(b), Path("/usr/bin/true"))
    assert cl.state(b, venv_cmd) == "foreign" and cl.remove(b, venv_cmd) is False


def test_a_bin_path_that_is_a_file_is_blocked(tmp_path, venv_cmd):
    b = tmp_path / "bin"; b.write_text("a file")
    assert cl.state(b, venv_cmd) == "blocked"
    with pytest.raises(OSError, match="not a folder"):
        cl.ensure(b, venv_cmd)


def test_remove_takes_only_our_link(tmp_path, venv_cmd):
    b = tmp_path / "bin"
    cl.ensure(b, venv_cmd)
    assert cl.remove(b, venv_cmd) is True and not cl.link(b).exists() and not cl.link(b).is_symlink()
    assert cl.remove(b, venv_cmd) is False


def test_on_path_compares_resolved_entries(tmp_path):
    b = tmp_path / "bin"; b.mkdir()
    alias = tmp_path / "alias"; alias.symlink_to(b)
    assert cl.on_path(b, f"/usr/bin{os.pathsep}{b}/")
    assert cl.on_path(b, f"{alias}{os.pathsep}/usr/bin")
    assert not cl.on_path(b, "/usr/bin:/bin")
    assert not cl.on_path(b, "")


# --- the Windows shim (run here with the platform switched; on Windows as it is) -------------------------------------

@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_ops, "_oem_codepage", lambda: 850)
    monkeypatch.setattr(platform_ops, "short_path", lambda p: p)         # a volume without short names, unless said
    monkeypatch.delenv("USERPROFILE", raising=False)


def _exe(root):
    t = root / "venv" / "Scripts" / "slopymem.exe"; t.parent.mkdir(parents=True); t.write_text("MZ")
    return t


def test_the_shim_is_one_quoted_line_with_crlf_in_the_oem_code_page(tmp_path, windows):
    t, b = _exe(tmp_path / "Åsa Öberg" / "home"), tmp_path / "bin"
    assert cl.link(b) == b / "slopymem.cmd" and cl.state(b, t) == "absent"
    assert cl.ensure(b, t) is True and cl.ensure(b, t) is False
    assert (b / "slopymem.cmd").read_bytes() == f'@(goto) 2>nul & "{t}" %*\r\n'.encode("cp850")
    assert cl.state(b, t) == "present" and cl.points_to(cl.link(b)) == t
    assert cl.remove(b, t) is True and not (b / "slopymem.cmd").exists()


def test_the_shim_doubles_a_percent_and_reads_it_back(tmp_path, windows):
    t, b = _exe(tmp_path / "100% & co"), tmp_path / "bin"
    cl.ensure(b, t)
    assert b"100%% & co" in (b / "slopymem.cmd").read_bytes()
    assert cl.state(b, t) == "present" and cl.points_to(cl.link(b)) == t


def test_a_path_the_code_page_cannot_write_goes_by_its_short_path(tmp_path, windows, monkeypatch):
    t, b = _exe(tmp_path / "Łukasz"), tmp_path / "bin"
    short = tmp_path / "LUKASZ~1" / "venv" / "Scripts" / "slopymem.exe"
    monkeypatch.setattr(platform_ops, "short_path", lambda p: short if p == t else p)
    assert cl.ensure(b, t) is True
    assert (b / "slopymem.cmd").read_bytes() == f'@(goto) 2>nul & "{short}" %*\r\n'.encode("ascii")
    assert cl.state(b, t) == "present"
    monkeypatch.setattr(platform_ops, "short_path", lambda p: p)          # a volume without short names
    (b / "slopymem.cmd").unlink()
    with pytest.raises(OSError, match="code page"):
        cl.ensure(b, t)
    assert not (b / "slopymem.cmd").exists()


@pytest.mark.parametrize("theirs", [b"@echo off\r\nstuff\r\n", b'@"C:\\tools\\slopymem.exe" %* & exit /b\r\n',
                                    b'@"C:\\x\\venv\\Scripts\\slopymem.exe" %*\r\ndel C:\\y\r\n'])
def test_a_foreign_cmd_is_never_touched(tmp_path, windows, theirs):
    t, b = _exe(tmp_path / "home"), tmp_path / "bin"
    b.mkdir(); (b / "slopymem.cmd").write_bytes(theirs)
    assert cl.state(b, t) == "foreign" and cl.remove(b, t) is False
    with pytest.raises(OSError, match="not slopymemory's"):
        cl.ensure(b, t)
    assert (b / "slopymem.cmd").read_bytes() == theirs


def test_a_shim_to_an_older_venv_is_stale_and_replaced(tmp_path, windows):
    old, t, b = _exe(tmp_path / "old"), _exe(tmp_path / "new"), tmp_path / "bin"
    cl.ensure(b, old)
    assert cl.state(b, t) == "stale" and cl.ensure(b, t) is True and cl.state(b, t) == "present"


def test_link_command_on_windows_writes_a_cmd_shim_and_leaves_a_foreign_one(tmp_home, tmp_path, monkeypatch, windows, capsys):
    from slopymemory import cli
    b = tmp_path / "ubin"
    monkeypatch.setenv("XDG_BIN_HOME", str(b))
    monkeypatch.setenv("PATH", str(tmp_path / "elsewhere"))
    t = _exe(tmp_home)
    python = tmp_home / "venv" / "Scripts" / "python.exe"
    monkeypatch.setenv("SLOPYMEM_PYTHON", str(python))
    assert cli.main(["link-command", "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"slopymem linked in {b}" in out and (b / "slopymem.cmd").read_bytes() == f'@(goto) 2>nul & "{t}" %*\r\n'.encode("cp850")
    assert f"{b} is not on your PATH" in out and "export" not in out and out.rstrip().endswith(str(b))
    (b / "slopymem.cmd").write_bytes(b"theirs\r\n")
    assert cli.main(["link-command", "--yes"]) == 0
    assert "not slopymemory's" in capsys.readouterr().out and (b / "slopymem.cmd").read_bytes() == b"theirs\r\n"


def test_under_the_profile_a_non_ascii_name_is_left_to_cmd_to_fill_in(tmp_path, windows, monkeypatch):
    """The default home is under %USERPROFILE%, and the user's name is where the letter usually is. cmd fills the
    variable in itself, so the file is ASCII and works in any console code page (a UTF-8 console misreads OEM bytes)."""
    profile = tmp_path / "Åsa"
    monkeypatch.setenv("USERPROFILE", str(profile))
    t, b = _exe(profile / ".slopymemory"), tmp_path / "bin"
    cl.ensure(b, t)
    rest = str(t)[len(str(profile)):]
    assert (b / "slopymem.cmd").read_bytes() == f'@(goto) 2>nul & "%USERPROFILE%{rest}" %*\r\n'.encode("ascii")
    assert cl.state(b, t) == "present" and cl.points_to(cl.link(b)) == t


def test_an_ascii_short_path_comes_before_the_code_page(tmp_path, windows, monkeypatch):
    t, b = _exe(tmp_path / "Åsa Öberg"), tmp_path / "bin"
    short = tmp_path / "SABERG~1" / "venv" / "Scripts" / "slopymem.exe"
    monkeypatch.setattr(platform_ops, "short_path", lambda p: short if p == t else p)
    cl.ensure(b, t)
    assert (b / "slopymem.cmd").read_bytes() == f'@(goto) 2>nul & "{short}" %*\r\n'.encode("ascii")


def test_a_shim_of_the_earlier_one_line_form_is_ours_and_is_rewritten(tmp_path, windows):
    t, b = _exe(tmp_path / "home"), tmp_path / "bin"
    b.mkdir(); (b / "slopymem.cmd").write_bytes(f'@"{t}" %*\r\n'.encode("cp850"))
    assert cl.points_to(cl.link(b)) == t and cl.state(b, t) == "stale"
    assert cl.ensure(b, t) is True and (b / "slopymem.cmd").read_bytes() == f'@(goto) 2>nul & "{t}" %*\r\n'.encode("cp850")


@pytest.mark.skipif(not WINDOWS, reason="needs cmd.exe")
@pytest.mark.parametrize("delete", [False, True])
def test_the_shim_keeps_the_exit_code_also_when_it_is_deleted_while_it_runs(tmp_path, delete):
    """`slopymem uninstall` deletes the shim it was started through: cmd must not go back to the file for more. And a
    failing command must fail: `%* & exit /b` answered 0 (measured)."""
    link = tmp_path / "slopymem.cmd"
    platform_ops.write_link(link, Path(sys.executable))
    code = "import os, sys; sys.argv[2] == 'True' and os.remove(sys.argv[1]); print(sys.argv[3]); sys.exit(3)"
    done = subprocess.run(["cmd.exe", "/d", "/c", str(link), "-c", code, str(link), str(delete), "a b"],
                          capture_output=True, timeout=60)
    assert (done.returncode, done.stdout.strip(), done.stderr) == (3, b"a b", b""), done
    assert link.exists() is not delete


@pytest.mark.skipif(not WINDOWS, reason="needs cmd.exe")
def test_the_shim_runs_a_program_under_a_folder_with_a_percent_and_an_ampersand(tmp_path):
    program = tmp_path / "100% & co" / "x.exe"; program.parent.mkdir()
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe", program)
    link = tmp_path / "slopymem.cmd"
    platform_ops.write_link(link, program)
    done = subprocess.run(["cmd.exe", "/d", "/c", str(link), "/d", "/c", "exit 3"], capture_output=True, timeout=60)
    assert (done.returncode, done.stderr) == (3, b""), done
