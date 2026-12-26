"""The platform layer: Linux behaviour as before; the Windows branches, which this machine cannot run for real,
are driven by patching IS_WINDOWS and standing in for the constants and `msvcrt` that exist only there."""
import os
import re
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from slopymemory import paths, platform_ops, updates

linux_only = pytest.mark.skipif(sys.platform == "win32", reason="the Linux branch")
BREAKAWAY = 0x01000000


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    for name, value in (("DETACHED_PROCESS", 0x8), ("CREATE_NEW_PROCESS_GROUP", 0x200),
                        ("CREATE_NO_WINDOW", 0x08000000), ("CREATE_BREAKAWAY_FROM_JOB", BREAKAWAY)):
        monkeypatch.setattr(subprocess, name, value, raising=False)


def test_locked_excludes_a_second_holder(tmp_path):
    p = tmp_path / "x.lock"
    with platform_ops.locked(p) as first:
        assert first is True
        with platform_ops.locked(p, blocking=False) as held:
            assert held is False
    with platform_ops.locked(p, blocking=False) as held:
        assert held is True


@linux_only
def test_shared_locks_coexist_and_exclude_an_exclusive_one(tmp_path):
    p = tmp_path / "x.lock"
    p.touch()
    with platform_ops.locked(p, shared=True) as one, platform_ops.locked(p, shared=True, blocking=False) as two:
        assert one and two
        with platform_ops.locked(p, blocking=False) as held:
            assert held is False


def test_a_shared_lock_never_creates_the_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        with platform_ops.locked(tmp_path / "none.lock", shared=True):
            pass
    assert not (tmp_path / "none.lock").exists()


def test_windows_lock_takes_byte_0_waits_while_held_and_releases_it(tmp_path, windows, monkeypatch):
    calls, refusals = [], [2]

    def locking(fd, mode, nbytes):
        calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))
        if mode == "nb" and refusals[0]:
            refusals[0] -= 1
            raise PermissionError(13, "locked")

    monkeypatch.setitem(sys.modules, "msvcrt",
                        types.SimpleNamespace(LK_NBLCK="nb", LK_UNLCK="un", locking=locking))
    with platform_ops.locked(tmp_path / "x.lock", blocking=False) as held:
        assert held is False
    assert calls == [("nb", 1, 0)]                      # a refused lock is never "unlocked"
    calls.clear()
    with platform_ops.locked(tmp_path / "x.lock") as held:
        assert held is True
    assert calls == [("nb", 1, 0), ("nb", 1, 0), ("un", 1, 0)]


@linux_only
def test_a_new_lock_file_gets_the_asked_mode(tmp_path):
    before = os.umask(0o022)
    try:
        with platform_ops.locked(tmp_path / "x.lock", mode=0o600):
            pass
    finally:
        os.umask(before)
    assert stat.S_IMODE((tmp_path / "x.lock").stat().st_mode) == 0o600


def test_a_failing_unlock_does_not_replace_the_bodys_error(tmp_path, monkeypatch):
    def unlock(fd):
        raise OSError("unlock failed")

    monkeypatch.setattr(platform_ops, "_unlock", unlock)
    with pytest.raises(ValueError, match="from the body"):
        with platform_ops.locked(tmp_path / "x.lock"):
            raise ValueError("from the body")


def test_hold_yields_false_when_the_lock_file_cannot_be_opened(tmp_home):
    (tmp_home / "a.lock").mkdir(parents=True)
    with updates._hold(tmp_home / "a.lock") as held:
        assert held is False


def test_hold_yields_false_when_taking_the_lock_raises(tmp_home, monkeypatch):
    class Refused:
        def __enter__(self):
            raise PermissionError(13, "gone between two looks")

        def __exit__(self, *a):
            return False

    tmp_home.mkdir(parents=True)
    monkeypatch.setattr(platform_ops, "locked", lambda *a, **kw: Refused())
    with updates._hold(tmp_home / "a.lock") as held:
        assert held is False


def test_hold_lets_the_bodys_error_through(tmp_home):
    tmp_home.mkdir(parents=True)
    with pytest.raises(OSError, match="from the body"):
        with updates._hold(tmp_home / "a.lock") as held:
            assert held is True
            raise OSError("from the body")


@linux_only
def test_detach_kwargs_on_linux_is_a_new_session():
    assert platform_ops.detach_kwargs() == {"start_new_session": True}


@linux_only
def test_own_group_kwargs_on_linux_is_a_new_session():
    assert platform_ops.own_group_kwargs() == {"start_new_session": True}


def test_windows_process_flags(windows):
    assert platform_ops.detach_kwargs() == {"creationflags": 0x8 | 0x200 | 0x08000000 | BREAKAWAY}
    assert platform_ops.own_group_kwargs() == {"creationflags": 0x200}


def _popen_refusing_breakaway(seen):
    def popen(args, **kw):
        seen.append(kw["creationflags"])
        if kw["creationflags"] & BREAKAWAY:
            raise PermissionError(5, "Access is denied")
        return "process"
    return popen


def test_windows_detached_start_falls_back_without_breakaway_and_logs_it(tmp_path, windows):
    seen = []
    with open(tmp_path / "log", "ab") as log:
        assert platform_ops.popen_detached(["x"], popen=_popen_refusing_breakaway(seen), stdout=log) == "process"
    assert seen == [0x8 | 0x200 | 0x08000000 | BREAKAWAY, 0x8 | 0x200 | 0x08000000]
    assert "breakaway refused" in (tmp_path / "log").read_text()


def test_windows_detached_start_logs_that_it_broke_away(tmp_path, windows):
    with open(tmp_path / "log", "a") as log:
        platform_ops.popen_detached(["x"], popen=lambda args, **kw: "process", stdout=log)
    assert "broke away" in (tmp_path / "log").read_text()


@linux_only
def test_linux_detached_start_writes_nothing_and_does_not_retry(tmp_path):
    seen = []

    def popen(args, **kw):
        seen.append(kw)
        raise PermissionError(13, "not executable")

    with open(tmp_path / "log", "ab") as log, pytest.raises(PermissionError):
        platform_ops.popen_detached(["x"], popen=popen, stdout=log)
    assert len(seen) == 1 and seen[0]["start_new_session"] is True
    assert (tmp_path / "log").read_bytes() == b""


@pytest.mark.parametrize("is_windows, bin_name, python, packages", [
    (True, "Scripts", "python.exe", "v/Lib/site-packages"),
    (False, "bin", "python", "v/lib/python3.13/site-packages"),
])
def test_venv_layout_on_each_system(monkeypatch, tmp_home, is_windows, bin_name, python, packages):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", is_windows)
    monkeypatch.delenv("SLOPYMEM_PYTHON", raising=False)
    assert platform_ops.venv_bin(Path("v")) == Path("v") / bin_name
    assert platform_ops.exe("python") == python
    assert platform_ops.site_packages(Path("v")) == Path(packages)
    assert paths.venv_python() == tmp_home / "venv" / bin_name / python
    assert platform_ops.venv_program(Path("v"), "python") == Path("v") / bin_name / python


@linux_only
def test_set_owner_only_sets_the_exact_mode_on_linux(tmp_path):
    fd = os.open(tmp_path / "f", os.O_WRONLY | os.O_CREAT, 0o666)
    try:
        platform_ops.set_owner_only(fd, 0o640)
    finally:
        os.close(fd)
    assert stat.S_IMODE((tmp_path / "f").stat().st_mode) == 0o640


def test_set_owner_only_does_nothing_on_windows(windows, monkeypatch):
    monkeypatch.setattr(os, "fchmod", lambda *a: pytest.fail("fchmod called"), raising=False)
    platform_ops.set_owner_only(-1, 0o600)


# What only platform_ops may say: locking, owner-only modes, detaching, and the layout of a venv.
LINUX_SHAPES = re.compile(r'''^\s*import\s+[\w., ]*\bfcntl\b|^\s*from\s+fcntl\s+import\b|^\s*from\s+os\s+import\b.*\bfchmod\b'''
                          r'''|\bos\.fchmod\b|\bfchmod\(|\bstart_new_session\b'''
                          r'''|venv"? / "bin"|"bin" / "(?:python|slopymem)|venv/bin/|venv/lib/''', re.M)


@pytest.mark.parametrize("line", ["import fcntl", "import os, fcntl", "    import fcntl as f", "from fcntl import flock",
                                  "from os import path, fchmod", "fchmod(fd, 0o600)", "os.fchmod(fd, mode)"])
def test_the_guard_sees_every_spelling(line):
    assert LINUX_SHAPES.search(line)


def test_only_platform_ops_locks_detaches_or_builds_venv_paths():
    src = Path(__file__).resolve().parents[1] / "src"
    hits = [f"{f.relative_to(src)}: {m.group(0).strip()}" for f in sorted(src.rglob("*.py"))
            if f.name != "platform_ops.py" for m in LINUX_SHAPES.finditer(f.read_text())]
    assert not hits, "\n".join(hits)
