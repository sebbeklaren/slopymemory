"""The platform layer: Linux behaviour as before; the Windows branches, which this machine cannot run for real,
are driven by patching IS_WINDOWS and standing in for the constants and `msvcrt` that exist only there."""
import ast
import contextlib
import errno
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import tomllib
import types
from pathlib import Path

import pytest

from slopymemory import paths, platform_ops, updates
from portable import WINDOWS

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


HOLDER = """import subprocess, sys, time
from pathlib import Path
from slopymemory import platform_ops
print(platform_ops.hold_for_life(Path(sys.argv[1]), sys.argv[2], 0), flush=True)
if sys.argv[3:]:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=False)
    print(child.pid, flush=True)
time.sleep(60)
"""


@pytest.fixture
def holder():
    """Start a process that takes the lock for its life; `started` programs of its own on request."""
    procs = []

    def start(path, text="4242 0.0.1", *more):
        p = subprocess.Popen([sys.executable, "-c", HOLDER, str(path), text, *more], stdout=subprocess.PIPE, text=True)
        procs.append(p)
        p.took = p.stdout.readline().strip()
        return p

    yield start
    for p in procs:
        p.kill(); p.wait(10); p.stdout.close()


def test_a_lock_held_for_life_is_refused_to_a_second_process_until_the_first_is_killed(tmp_path, holder):
    p = tmp_path / "server.lock"
    first = holder(p)
    assert first.took == "True"
    assert holder(p).took == "False"
    first.kill(); first.wait(10)                                  # SIGKILL; TerminateProcess on Windows
    assert platform_ops.hold_for_life(p, "next", 3) is True


def test_holding_for_life_waits_for_the_holder_to_end_but_no_longer_than_asked(tmp_path, holder):
    p = tmp_path / "server.lock"
    first = holder(p)
    t0 = time.monotonic()
    assert platform_ops.hold_for_life(p, "x", 0.5) is False
    assert 0.5 <= time.monotonic() - t0 < 5
    timer = threading.Timer(0.5, first.kill); timer.start()
    assert platform_ops.hold_for_life(p, "x", 20) is True
    timer.join()


def test_a_program_the_holder_started_does_not_keep_the_lock(tmp_path, holder):
    p = tmp_path / "server.lock"
    first = holder(p, "x", "and a child")
    child = int(first.stdout.readline())
    first.kill(); first.wait(10)
    try:
        assert platform_ops.hold_for_life(p, "next", 3) is True
        assert platform_ops._gone(child) is False                 # it was still running
    finally:
        platform_ops.stop_process(child)


def test_the_holder_s_text_is_read_while_it_holds_and_replaces_a_longer_older_one(tmp_path, holder):
    p = tmp_path / "server.lock"
    first = holder(p, "123456 0.0.1 and more")
    assert platform_ops.lock_state(p) == (True, "123456 0.0.1 and more")
    first.kill(); first.wait(10)
    for _ in range(100):                                          # Windows: the system releases it, in its own time
        if not platform_ops.lock_state(p)[0]: break
        time.sleep(0.05)
    assert platform_ops.lock_state(p)[0] is False
    assert holder(p, "7 0.0.2").took == "True"
    assert platform_ops.lock_state(p) == (True, "7 0.0.2")


def test_looking_at_a_lock_neither_creates_nor_keeps_it(tmp_path):
    p = tmp_path / "server.lock"
    assert platform_ops.lock_state(p) == (False, "") and not p.exists()
    p.touch()
    assert platform_ops.lock_state(p) == (False, "")
    assert platform_ops.hold_for_life(p, "x", 0) is True


@linux_only
def test_two_who_look_at_once_do_not_take_each_other_for_a_holder(tmp_path):
    p = tmp_path / "server.lock"; p.touch()
    with platform_ops.locked(p, shared=True):
        assert platform_ops.lock_state(p) == (False, "")


def test_a_lock_file_can_be_deleted_once_nobody_holds_it(tmp_path, holder):
    p = tmp_path / "server.lock"
    first = holder(p)
    platform_ops.lock_state(p)
    first.kill(); first.wait(10)
    for _ in range(100):
        try:
            p.unlink(); break
        except PermissionError:                                   # Windows: not closed yet
            time.sleep(0.05)
    assert not p.exists()


def test_a_lock_file_that_cannot_be_opened_is_an_error_not_a_held_lock(tmp_path):
    p = tmp_path / "server.lock"; p.mkdir()
    with pytest.raises(OSError):
        platform_ops.hold_for_life(p, "x", 0)
    if sys.platform != "win32":                                   # there a folder opens for reading: a file that is not ours
        p.rmdir(); p.touch(); p.chmod(0)
    with pytest.raises(OSError):
        platform_ops.lock_state(p)
    with pytest.raises(OSError):
        platform_ops.hold_for_life(tmp_path / "no folder" / "server.lock", "x", 0)


@linux_only
@pytest.mark.parametrize("code", [errno.ENOLCK, errno.EOPNOTSUPP, errno.EBADF])
def test_a_file_system_that_cannot_lock_is_an_error_not_a_held_lock(tmp_path, monkeypatch, code):
    import fcntl
    p = tmp_path / "server.lock"; p.touch()
    monkeypatch.setattr(fcntl, "flock", lambda fd, how: (_ for _ in ()).throw(OSError(code, os.strerror(code))))
    for look in (lambda: platform_ops.hold_for_life(p, "x", 5), lambda: platform_ops.lock_state(p)):
        with pytest.raises(OSError) as e:
            look()
        assert e.value.errno == code


def test_windows_only_a_refused_byte_is_a_held_lock(tmp_path, windows, monkeypatch):
    code = [errno.EACCES]

    def locking(fd, mode, nbytes):
        raise OSError(code[0], "refused")

    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(LK_NBLCK="nb", LK_UNLCK="un", locking=locking))
    p = tmp_path / "server.lock"; p.write_bytes(b"\0" + b"9 0.0.1")
    for code[0] in (errno.EACCES, errno.EDEADLK):
        assert platform_ops.hold_for_life(p, "x", 0) is False
        assert platform_ops.lock_state(p) == (True, "9 0.0.1")
    code[0] = errno.EINVAL
    with pytest.raises(OSError):
        platform_ops.hold_for_life(p, "x", 0)
    with pytest.raises(OSError):
        platform_ops.lock_state(p)


def test_the_lock_file_is_opened_without_text_translation_where_the_system_has_one(tmp_path, monkeypatch):
    flags, real, binary = [], os.open, 1 << 30
    monkeypatch.setattr(platform_ops.os, "O_BINARY", binary, raising=False)
    monkeypatch.setattr(platform_ops.os, "open", lambda path, how, *a: (flags.append(how), real(path, how & ~binary, *a))[1])
    p = tmp_path / "server.lock"
    platform_ops.hold_for_life(p, "x", 0)
    platform_ops.lock_state(p)
    assert len(flags) >= 2 and all(how & binary for how in flags)


def test_a_holder_whose_text_cannot_be_written_still_holds(tmp_path, monkeypatch):
    p = tmp_path / "server.lock"
    monkeypatch.setattr(platform_ops.os, "write", lambda fd, data: (_ for _ in ()).throw(OSError(28, "disk full")))
    assert platform_ops.hold_for_life(p, "x", 0) is True
    monkeypatch.undo()
    assert platform_ops.lock_state(p)[0] is True


def test_windows_locks_byte_0_alone_and_the_text_is_written_and_read_after_it(tmp_path, windows, monkeypatch):
    locked_at = []

    def locking(fd, mode, nbytes):
        locked_at.append((mode, os.lseek(fd, 0, os.SEEK_CUR), nbytes))
        if mode == "nb" and len(locked_at) > 1:
            raise PermissionError(13, "locked")

    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(LK_NBLCK="nb", LK_UNLCK="un", locking=locking))
    p, starts, real = tmp_path / "server.lock", [], os.read
    assert platform_ops.hold_for_life(p, "77 0.0.3", 0) is True
    monkeypatch.setattr(platform_ops.os, "read", lambda fd, n: (starts.append(os.lseek(fd, 0, os.SEEK_CUR)), real(fd, n))[1])
    assert platform_ops.lock_state(p) == (True, "77 0.0.3")
    assert locked_at == [("nb", 0, 1)] * 2 and starts[0] == 1
    assert p.read_bytes()[1:] == b"77 0.0.3"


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
    """A detached child gets a console of its own with no window (CREATE_NO_WINDOW), not none at all
    (DETACHED_PROCESS): a console program started by a process without a console gets a NEW, visible console window,
    and the venv's python.exe starts the real interpreter as its child, as pg_ctl starts postgres.exe (CI measured
    both with a console). Under CREATE_NO_WINDOW those children inherit the windowless console."""
    assert platform_ops.detach_kwargs() == {"creationflags": 0x200 | 0x08000000 | BREAKAWAY}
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
    assert seen == [0x200 | 0x08000000 | BREAKAWAY, 0x200 | 0x08000000]
    assert "breakaway refused" in (tmp_path / "log").read_text()


def test_windows_detached_start_logs_that_it_broke_away(tmp_path, windows):
    with open(tmp_path / "log", "a") as log:
        platform_ops.popen_detached(["x"], popen=lambda args, **kw: "process", stdout=log)
    assert "broke away" in (tmp_path / "log").read_text()


def test_an_appending_log_keeps_every_writer_s_lines(tmp_path):
    """A child's log is appended to by others while it runs (the starting side says how the child was started). A
    handle opened "ab" on Windows writes at its own file position, so an inherited one overwrote those lines (CI: the
    store log lost its "through the Scheduled Task" line). `open_append` gives a handle every write of which goes to
    the end."""
    log, go = tmp_path / "s.log", tmp_path / "go"
    code = ("import os, sys, time\n"
            "sys.stdout.write('a\\n'); sys.stdout.flush()\n"
            f"while not os.path.exists({str(go)!r}): time.sleep(0.02)\n"
            "sys.stdout.write('c\\n'); sys.stdout.flush()\n")
    with platform_ops.open_append(log) as out:
        child = subprocess.Popen([sys.executable, "-c", code], stdout=out)
    deadline = time.monotonic() + 30
    while b"a" not in log.read_bytes():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    with platform_ops.open_append(log) as other:
        other.write(b"b\n")
    go.write_text("")
    assert child.wait(30) == 0
    assert log.read_bytes().splitlines() == [b"a", b"b", b"c"]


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


def _sleeper(*argv):
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *argv])


def test_port_taken_sees_a_listener_that_answers_nothing(free_port):
    import socket
    assert platform_ops.port_taken(free_port) is False
    with socket.socket() as s:
        s.bind(("127.0.0.1", free_port)); s.listen(0)
        for _ in range(3):                                        # also once its queue is full
            assert platform_ops.port_taken(free_port) is True


@pytest.mark.linux_only                        # Windows has no folder to sync
@pytest.mark.parametrize("code, raises", [("EINVAL", False), ("EBADF", False), ("ENOTSUP", False), ("EIO", True)])
def test_replace_durably_accepts_a_file_system_that_cannot_sync_a_folder(tmp_path, monkeypatch, code, raises):
    import errno
    tmp, path = tmp_path / "t", tmp_path / "f"; tmp.write_text("new")
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(getattr(errno, code), "refused")))
    with pytest.raises(OSError) if raises else contextlib.nullcontext():
        platform_ops.replace_durably(tmp, path)
    assert path.read_text() == "new"


def test_port_owner_finds_this_process_listening(free_port):
    assert platform_ops.port_owner(free_port) is None
    with socket.socket() as s:
        s.bind(("127.0.0.1", free_port))
        s.listen()
        assert platform_ops.port_owner(free_port) == os.getpid()


def test_cmdline_of_this_process_names_pytest():
    assert "pytest" in platform_ops.cmdline(os.getpid())


@linux_only
def test_environ_of_a_child_is_space_joined_and_a_gone_process_is_unreadable(monkeypatch):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env={"AM_MCP_PORT": "1234"})
    try:
        for _ in range(50):                             # it can read empty for a moment right after the spawn
            if platform_ops.environ(child.pid):
                break
            time.sleep(0.1)
        assert "AM_MCP_PORT=1234 " in platform_ops.environ(child.pid)
    finally:
        child.kill()
        child.wait()
    assert platform_ops.environ(child.pid).startswith("(unreadable: ")
    assert platform_ops.cmdline(child.pid).startswith("(unreadable: ")


def test_launcher_pids_finds_a_fake_launcher():
    a, b = _sleeper("slopymem-mcp"), _sleeper("unrelated")
    try:
        time.sleep(0.3)
        found = platform_ops.launcher_pids(set())
        assert a.pid in found and b.pid not in found
        assert a.pid not in platform_ops.launcher_pids({a.pid})
    finally:
        for p in (a, b):
            p.kill()
            p.wait()


@linux_only
def test_stop_process_on_linux_sends_sigterm():
    child = _sleeper()
    platform_ops.stop_process(child.pid)
    assert child.wait(5) == -signal.SIGTERM


@linux_only
def test_required_tools_on_linux_is_ss(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    assert platform_ops.required_tools() == (True, "ss (iproute2): /usr/bin/ss")


def test_required_tools_on_windows_needs_nothing(windows, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert platform_ops.required_tools() == (True, "no system tools needed")


class _FakePsutilError(Exception):
    pass


class _NoSuchProcess(_FakePsutilError):
    pass


class _AccessDenied(_FakePsutilError):
    pass


@pytest.fixture
def psutil(windows, monkeypatch):
    """A stand-in for psutil, which only a Windows install has."""
    fake = types.SimpleNamespace(Error=_FakePsutilError, NoSuchProcess=_NoSuchProcess, AccessDenied=_AccessDenied,
                                 CONN_LISTEN="LISTEN")
    monkeypatch.setitem(sys.modules, "psutil", fake)
    return fake


def _conn(ip, port, status, pid):
    return types.SimpleNamespace(laddr=types.SimpleNamespace(ip=ip, port=port), status=status, pid=pid)


def test_windows_port_owner_is_the_listener_on_loopback(psutil):
    conns = [_conn("127.0.0.1", 5000, "ESTABLISHED", 1), _conn("192.168.0.2", 5000, "LISTEN", 2),
             _conn("0.0.0.0", 5000, "LISTEN", 3), _conn("127.0.0.1", 5000, "LISTEN", 4),
             _conn("127.0.0.1", 50001, "LISTEN", 5), _conn("0.0.0.0", 6000, "LISTEN", 6)]
    psutil.net_connections = lambda kind: conns
    psutil.Process = lambda pid: types.SimpleNamespace(cmdline=lambda: ["python.exe"])
    assert platform_ops.port_owner(5000) == 4
    assert platform_ops.port_owner(6000) == 6                   # a wildcard listener answers on 127.0.0.1 too
    assert platform_ops.port_owner(7000) is None


def test_windows_port_owner_ignores_a_listener_whose_process_is_gone(psutil):
    """The TCP table can still name a process for a moment after it was ended."""
    psutil.net_connections = lambda kind: [_conn("127.0.0.1", 5000, "LISTEN", 4)]
    def gone(pid):
        def cmdline():
            raise _NoSuchProcess("process PID not found")
        return types.SimpleNamespace(cmdline=cmdline)

    psutil.Process = gone
    assert platform_ops.port_owner(5000) is None


def test_windows_port_owner_keeps_a_listener_it_may_not_read(psutil):
    def denied(pid):
        raise _AccessDenied("denied")

    psutil.net_connections = lambda kind: [_conn("127.0.0.1", 5000, "LISTEN", 4)]
    psutil.Process = denied
    assert platform_ops.port_owner(5000) == 4


def test_windows_cmdline_and_environ_are_space_joined_like_linux(psutil):
    psutil.Process = lambda pid: types.SimpleNamespace(
        cmdline=lambda: ["python.exe", "-m", "agent_memory.mcp.server"], environ=lambda: {"AM_MCP_PORT": "1234"})
    assert platform_ops.cmdline(7) == "python.exe -m agent_memory.mcp.server "
    assert platform_ops.environ(7) == "AM_MCP_PORT=1234 "


def test_windows_cmdline_and_environ_of_an_unreadable_process(psutil):
    def process(pid):
        raise _AccessDenied("denied")

    psutil.Process = process
    assert platform_ops.cmdline(7) == "(unreadable: denied)"
    assert platform_ops.environ(7) == "(unreadable: denied)"


def test_windows_launcher_pids_matches_the_exe_and_the_module(psutil):
    rows = {10: ["C:\\v\\Scripts\\slopymem-mcp.exe"], 11: ["python.exe", "C:\\v\\Scripts\\SLOPYMEM-MCP.EXE"],
            12: ["python.exe", "-m", "slopymemory.launcher"], 13: ["slopymem-mcp"], 14: ["slopymem.exe", "status"],
            15: None, 16: ["slopymem-mcp.exe"]}
    psutil.process_iter = lambda attrs: [types.SimpleNamespace(info={"pid": p, "cmdline": c}) for p, c in rows.items()]
    assert platform_ops.launcher_pids({16}) == [10, 11, 12, 13]


def test_windows_stop_process_terminates(psutil):
    done = []
    psutil.Process = lambda pid: types.SimpleNamespace(terminate=lambda: done.append(pid))
    platform_ops.stop_process(42)
    assert done == [42]


@pytest.mark.parametrize("raised, expected", [(_NoSuchProcess, ProcessLookupError), (_AccessDenied, PermissionError)])
def test_windows_stop_process_fails_with_the_errors_linux_gives(psutil, raised, expected):
    def process(pid):
        raise raised("nope")

    psutil.Process = process
    with pytest.raises(expected):
        platform_ops.stop_process(42)


def test_our_own_dependency_on_psutil_is_for_windows_only():
    """Linux has psutil anyway, as a dependency of embedded-postgres; our code must not come to rely on that."""
    lock = tomllib.loads((Path(__file__).resolve().parents[1] / "uv.lock").read_text())
    root = next(p for p in lock["package"] if p["name"] == "slopymemory")
    assert {"name": "psutil", "marker": "sys_platform == 'win32'"} in root["dependencies"]


# What only platform_ops may say: locking, owner-only modes, detaching, the layout of a venv, and how processes
# and ports are looked up.
LINUX_SHAPES = re.compile(r'''^\s*import\s+[\w., ]*\bfcntl\b|^\s*from\s+fcntl\s+import\b|^\s*from\s+os\s+import\b.*\bfchmod\b'''
                          r'''|\bos\.fchmod\b|\bfchmod\(|\bstart_new_session\b'''
                          r'''|venv"? / "bin"|"bin" / "(?:python|slopymem)|venv/bin/|venv/lib/'''
                          r'''|["']/proc\b|\[\s*["']ss["']|\bwhich\(\s*["']ss["']''', re.M)


@pytest.mark.parametrize("line", ["import fcntl", "import os, fcntl", "    import fcntl as f", "from fcntl import flock",
                                  "from os import path, fchmod", "fchmod(fd, 0o600)", "os.fchmod(fd, mode)",
                                  'Path("/proc").iterdir()', 'open(f"/proc/{pid}/cmdline")', "x = '/proc'",
                                  'subprocess.run(["ss", "-ltnp"])', 'shutil.which("ss")', "which('ss')"])
def test_the_guard_sees_every_spelling(line):
    assert LINUX_SHAPES.search(line)


def test_only_platform_ops_does_what_differs_between_the_systems():
    src = Path(__file__).resolve().parents[1] / "src"
    hits = [f"{f.relative_to(src)}: {m.group(0).strip()}" for f in sorted(src.rglob("*.py"))
            if f.name != "platform_ops.py" for m in LINUX_SHAPES.finditer(f.read_text(encoding="utf-8"))]
    assert not hits, "\n".join(hits)


# --- what a Windows run found --------------------------------------------------------------------------------------

def test_replace_durably_puts_the_new_content_in_place_and_leaves_no_temporary_file(tmp_path):
    tmp, path = tmp_path / "r.tmp", tmp_path / "r.json"
    path.write_text("old", encoding="utf-8")
    tmp.write_text("new", encoding="utf-8")
    platform_ops.replace_durably(tmp, path)
    assert path.read_text(encoding="utf-8") == "new" and not tmp.exists()


def text_file_hits(source: str) -> list[int]:
    """The lines that open a text file without saying how: `encoding=` always, `newline=` too when writing."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        if name not in ("read_text", "write_text", "open", "fdopen"):
            continue
        keywords = {k.arg: k.value for k in node.keywords}
        write = name == "write_text"
        if name in ("open", "fdopen"):
            receiver = getattr(getattr(node.func, "value", None), "id", None)
            if receiver == "os" and name == "open":
                continue                                  # a descriptor, not a text file
            # `path.open(mode)`; `open(file, mode)`, `io.open(file, mode)` and `os.fdopen(fd, mode)`
            at = 0 if isinstance(node.func, ast.Attribute) and name == "open" and receiver != "io" else 1
            mode = node.args[at] if len(node.args) > at else keywords.get("mode")
            text = mode.value if isinstance(mode, ast.Constant) else None
            if text is not None and "b" in text:
                continue
            write = mode is not None and (text is None or any(c in text for c in "wax+"))    # unknown: may write
        if "encoding" not in keywords or (write and "newline" not in keywords):
            hits.append(node.lineno)
    return hits


@pytest.mark.parametrize("line", [
    "f.read_text()", "open(f)", "path.open()", 'path.open("a")', 'io.open(f, "w")',
    'f.write_text(t, encoding="utf-8")', 'open(f, "w", encoding="utf-8")', 'open(f, mode="r+", encoding="utf-8")',
    'os.fdopen(fd, "w", encoding="utf-8")', 'path.open("a", encoding="utf-8")', 'path.open(mode="x", encoding="utf-8")',
    'open(f, how, encoding="utf-8")'])
def test_the_text_file_guard_sees_a_planted_spelling(line):
    assert text_file_hits(line) == [1]


@pytest.mark.parametrize("line", [
    "os.open(p, os.O_RDONLY)", 'open(f, "rb")', 'path.open("ab")', 'os.fdopen(fd, "wb")', 'io.open(f, "rb")',
    'open(f, encoding="utf-8")', 'path.open(encoding="utf-8")', 'f.read_text(encoding="utf-8")',
    'f.write_text(t, encoding="utf-8", newline="\\n")', 'path.open("a", encoding="utf-8", newline="")'])
def test_the_text_file_guard_passes_what_is_said_in_full(line):
    assert text_file_hits(line) == []


def test_every_text_file_is_read_and_written_as_utf8():
    """Without `encoding=` Python takes the machine's code page: on Windows a CLAUDE.md with a non-ASCII letter is
    read wrong and written back wrong. Without `newline=` a write turns every line end into CRLF there."""
    src = Path(__file__).resolve().parents[1] / "src"
    hits = [f"{f.relative_to(src)}:{line}" for f in sorted(src.rglob("*.py"))
            for line in text_file_hits(f.read_text(encoding="utf-8"))]
    assert not hits, "\n".join(hits)


def _ours(tmp_path, port=8899):
    """The embedded cluster's own layout on TCP: pg-password and pg-port side by side."""
    home = tmp_path / "slopy test" / "Åsa"; home.mkdir(parents=True, exist_ok=True)
    (home / "pg-port").write_text(f"{port}\n", encoding="utf-8")
    return home / "pg-password"


def test_a_passfile_is_read_in_python_and_given_to_libpq_as_the_password(tmp_path, monkeypatch):
    """libpq on Windows opens a passfile through the ANSI file API, so a path with a letter like Å is not found (CI,
    the store under C:\\Users\\runneradmin\\slopy test\\Åsa). The password is read here instead, in memory only."""
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", True)
    passfile = _ours(tmp_path)
    passfile.write_text("127.0.0.1:*:*:postgres:s3cr-et_x\n", encoding="utf-8")
    dsn = f"host=127.0.0.1 port=8899 passfile={platform_ops.conninfo_quote(passfile)} password='' user=postgres dbname='e'"
    assert platform_ops.pg_password(dsn) == {"password": "s3cr-et_x"}
    assert platform_ops.pg_password("host='/x/pg' port=5432 user=postgres dbname='e'") == {}     # the unix socket
    assert platform_ops.pg_password("postgresql:///e_memory") == {}
    assert platform_ops.pg_password("not a = 'conninfo") == {}                               # psycopg says why, later
    assert platform_ops.pg_password(dsn.replace("pg-password", "absent")) == {}              # libpq says why, later


def test_a_pg_tool_gets_the_passfile_by_a_relative_name_and_runs_beside_it(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", True)
    passfile = _ours(tmp_path)
    dsn = f"host=127.0.0.1 port=8899 passfile={platform_ops.conninfo_quote(passfile)} password='' user=postgres dbname='e'"
    from psycopg.conninfo import conninfo_to_dict
    conninfo, cwd = platform_ops.pg_tool_conninfo(dsn)
    assert cwd == passfile.parent and conninfo_to_dict(conninfo)["passfile"] == "pg-password"
    assert conninfo_to_dict(conninfo)["dbname"] == "e" and conninfo_to_dict(conninfo)["port"] == "8899"
    socket_dsn = "host='/x/pg' port=5432 user=postgres dbname='e'"
    assert platform_ops.pg_tool_conninfo(socket_dsn) == (socket_dsn, None)                      # unchanged


def test_only_the_embedded_cluster_s_own_passfile_is_read_and_only_its_line(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", True)
    passfile = _ours(tmp_path)
    passfile.write_text("# a comment\nother:5432:*:postgres:wrong\n127.0.0.1:*:*:someone:wrong\n"
                        "127.0.0.1:*:*:postgres:right\n", encoding="utf-8")
    ours = f"host=127.0.0.1 port=8899 passfile={platform_ops.conninfo_quote(passfile)} password='' user=postgres dbname='e'"
    assert platform_ops.pg_password(ours) == {"password": "right"}
    for other in (ours.replace("port=8899", "port=8898"),                     # not our recorded port
                  ours.replace("host=127.0.0.1", "host=db.example"),          # not loopback
                  ours.replace("user=postgres", "user=app")):                 # not our role
        assert platform_ops.pg_password(other) == {} and platform_ops.pg_tool_conninfo(other) == (other, None)
    elsewhere = tmp_path / "mine" / ".pgpass"; elsewhere.parent.mkdir()
    elsewhere.write_text("127.0.0.1:*:*:postgres:theirs\n", encoding="utf-8")
    adopted = f"host=127.0.0.1 port=8899 passfile={platform_ops.conninfo_quote(elsewhere)} user=postgres dbname='e'"
    assert platform_ops.pg_password(adopted) == {} and platform_ops.pg_tool_conninfo(adopted) == (adopted, None)


def test_on_linux_an_adopted_dsn_with_its_own_passfile_is_left_to_libpq(tmp_path, monkeypatch):
    """An adopted store's [env] DATABASE_URL may name its own passfile: libpq matches it, as before this module."""
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", False)
    passfile = _ours(tmp_path)                                          # even a file laid out like ours
    passfile.write_text("127.0.0.1:*:*:postgres:x\n", encoding="utf-8")
    dsn = f"host=127.0.0.1 port=8899 passfile={platform_ops.conninfo_quote(passfile)} user=postgres dbname='e'"
    assert platform_ops.pg_password(dsn) == {}
    assert platform_ops.pg_tool_conninfo(dsn) == (dsn, None)


def test_restrict_to_owner_is_nothing_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_ops.subprocess, "run", lambda *a, **k: pytest.fail("ran a program"))
    d = tmp_path / "home"; d.mkdir(mode=0o755)
    before = stat.S_IMODE(d.stat().st_mode)
    platform_ops.restrict_to_owner(d)
    assert stat.S_IMODE(d.stat().st_mode) == before


def test_restrict_to_owner_on_windows_grants_the_user_s_sid_alone_and_inherited(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_ops, "_oem_codepage", lambda: 65001)          # a console set to UTF-8
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    ran = []

    def run(args, **kw):
        ran.append((args, kw))
        if args[0].endswith("whoami.exe"):
            return subprocess.CompletedProcess(args, 0, b'"desk\\\xc3\x85sa \xc3\x96berg","S-1-5-21-1-2-3-1001"\r\n', b"")
        return subprocess.CompletedProcess(args, 0, b"processed 1 files", b"")

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    home = tmp_path / "Åsa home"
    platform_ops.restrict_to_owner(home)
    (who, _), (icacls, kw) = ran
    assert who[0].lower().endswith(r"system32\whoami.exe") and who[1:] == ["/user", "/fo", "csv", "/nh"]
    assert icacls[0].lower().endswith(r"system32\icacls.exe") and icacls[1] == str(home)
    assert icacls[2:] == ["/inheritance:r", "/grant:r", "*S-1-5-21-1-2-3-1001:(OI)(CI)F"]
    assert not kw.get("shell") and home.is_dir()


def test_restrict_to_owner_fails_loudly_with_the_path_and_icacls_output(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_ops, "_oem_codepage", lambda: 65001)          # a console set to UTF-8

    def run(args, **kw):
        if args[0].endswith("whoami.exe"):
            return subprocess.CompletedProcess(args, 0, b'"d\\u","S-1-5-21-9"\r\n', b"")
        return subprocess.CompletedProcess(args, 5, b"", b"Access is denied.")

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    with pytest.raises(OSError) as e:
        platform_ops.restrict_to_owner(tmp_path / "h")
    assert str(tmp_path / "h") in str(e.value) and "Access is denied." in str(e.value)


@pytest.mark.skipif(not platform_ops.IS_WINDOWS, reason="the real icacls")
def test_restrict_to_owner_leaves_no_one_else_on_the_folder_for_real(tmp_path):
    home = tmp_path / "slopy test" / "Åsa"
    platform_ops.restrict_to_owner(home)
    (home / "sub").mkdir(); (home / "sub" / "f").write_text("x")                    # the owner still writes there
    for target in (home, home / "sub" / "f"):
        out = subprocess.run([platform_ops._system32("icacls.exe"), str(target)], capture_output=True).stdout
        aces = out.decode("utf-8", errors="replace").replace(str(target), "")
        assert not any(who in aces for who in ("Everyone", "Authenticated Users", "BUILTIN\\Users")), aces


def test_restrict_to_owner_reads_whoami_and_icacls_in_the_console_s_oem_code_page(tmp_path, monkeypatch):
    """Console tools on Windows write in the OEM code page (850 on a Western machine), not the ANSI one: a user name
    or a folder with Å must come back as Å in the message, not as mojibake."""
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_ops, "_oem_codepage", lambda: 850)

    def run(args, **kw):
        if args[0].endswith("whoami.exe"):
            return subprocess.CompletedProcess(args, 0, '"desk\\Åsa","S-1-5-21-7"\r\n'.encode("cp850"), b"")
        return subprocess.CompletedProcess(args, 5, f"{tmp_path / 'Åsa'}: Åtkomst nekad.".encode("cp850"), b"")

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    with pytest.raises(OSError) as e:
        platform_ops.restrict_to_owner(tmp_path / "Åsa")
    assert "Åtkomst nekad." in str(e.value)
    assert platform_ops.console_text("Å".encode("cp850")) == "Å"
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", False)
    assert platform_ops.console_text("Å".encode("utf-8")) == "Å"                # Linux: UTF-8, as before


def _winreg(monkeypatch, value):
    """A `winreg` that answers LongPathsEnabled with `value` (an exception class: raises it) and has no way to write."""
    import contextlib, sys, types
    def open_key(root, sub):
        assert (root, sub) == ("HKLM", r"SYSTEM\CurrentControlSet\Control\FileSystem")
        return contextlib.nullcontext("key")
    def query(key, name):
        assert name == "LongPathsEnabled"
        if isinstance(value, type):
            raise value()
        return value, 4
    monkeypatch.setitem(sys.modules, "winreg",
                        types.SimpleNamespace(HKEY_LOCAL_MACHINE="HKLM", OpenKey=open_key, QueryValueEx=query))
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)


@pytest.mark.parametrize("value, want", [(1, True), (0, False), (FileNotFoundError, False), (PermissionError, False)])
def test_long_paths_are_read_from_the_registry_and_a_missing_value_is_off(monkeypatch, value, want):
    _winreg(monkeypatch, value)
    assert platform_ops.long_paths_enabled() is want


def test_short_path_is_the_path_itself_off_windows(tmp_path):
    assert platform_ops.short_path(tmp_path / "Åsa") == tmp_path / "Åsa"


@pytest.mark.skipif(not WINDOWS, reason="asks Windows for an 8.3 name")
def test_short_path_names_the_same_folder_on_windows(tmp_path):
    d = tmp_path / "a long folder name Å"
    d.mkdir()
    s = platform_ops.short_path(d)
    assert s.exists() and os.path.samefile(s, d)
    assert platform_ops.short_path(tmp_path / "missing") == tmp_path / "missing"      # no 8.3 name to give: itself


@pytest.mark.skipif(not platform_ops.IS_WINDOWS, reason="Windows' sharing rules")
@pytest.mark.parametrize("holder", ["python ab", "GENERIC_WRITE share read+write", "FILE_APPEND_DATA share read+write"])
def test_an_append_only_open_beside_another_writer_s_handle(tmp_path, holder):
    """Measures which handle a running program may hold on its log while `open_append` opens it (CI: WinError 32
    on Postgres's log). Not a gate on its own: `note_start` falls back to "ab" when this is refused."""
    import _winapi
    log = tmp_path / "log"
    log.write_bytes(b"x\n")
    if holder == "python ab":
        held = open(log, "ab")
        close = held.close
    else:
        access = 0x40000000 if holder.startswith("GENERIC_WRITE") else 0x0004
        h = _winapi.CreateFile(str(log), access, 0x1 | 0x2, 0, 3, 0x80, 0)
        close = lambda: _winapi.CloseHandle(h)
    try:
        with platform_ops.open_append(log) as f:
            f.write(b"y\n")
    finally:
        close()
    assert log.read_bytes() == b"x\ny\n"


@pytest.fixture(autouse=True)
def _windows_flag_names(monkeypatch):
    """The Windows branches run here with IS_WINDOWS patched: Linux's subprocess lacks the flag they name."""
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)


def test_processes_are_found_by_a_part_of_their_command_line_but_not_the_asker():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "a needle in the line"])
    try:
        for _ in range(100):
            if found := platform_ops.pids_like("needle in the"): break
            time.sleep(0.05)
        assert p.pid in found and os.getpid() not in platform_ops.pids_like("")
        assert platform_ops.pids_like("no process has this " + "text") == []
    finally:
        p.kill(); p.wait(10)


def test_a_process_list_that_cannot_be_read_is_none(monkeypatch):
    if platform_ops.IS_WINDOWS:
        import psutil
        monkeypatch.setattr(psutil, "process_iter", lambda *a: (_ for _ in ()).throw(psutil.AccessDenied()))
    else:
        monkeypatch.setattr(platform_ops, "_proc_argvs", lambda: (_ for _ in ()).throw(PermissionError("/proc")))
    assert platform_ops.pids_like("x") is None


def test_windows_a_venv_s_two_processes_count_as_one(windows, monkeypatch):
    """Its python.exe starts the interpreter with the same command line: the one that does the work is told."""
    def process(pid, ppid, *argv):
        return types.SimpleNamespace(info={"pid": pid, "ppid": ppid, "cmdline": list(argv) or None})
    listed = [process(10, 1, "py", "-m", "the.server"), process(11, 10, "py", "-m", "the.server"),
              process(20, 1, "py", "-m", "the.server"), process(30, 20, "other"), process(4, 0)]
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(process_iter=lambda attrs: listed))
    assert platform_ops.pids_like("the.server") == [11, 20]


@pytest.mark.parametrize("code, busy, ok", [(32, 3, True), (5, 3, True), (32, 99, False), (17, 1, False)])
def test_a_rename_on_windows_is_tried_again_while_another_program_has_the_file(monkeypatch, code, busy, ok):
    calls, slept = [], []

    def move(tmp, path):
        calls.append(1)
        if len(calls) <= busy:
            e = PermissionError(13, "in use"); e.winerror = code
            raise e
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_ops, "_move_through", move, raising=False)
    monkeypatch.setattr(platform_ops.time, "sleep", slept.append)
    if ok:
        platform_ops.replace_durably("a", "b")
        assert len(calls) == busy + 1
    else:
        with pytest.raises(PermissionError):
            platform_ops.replace_durably("a", "b")
        assert len(calls) == (1 if code == 17 else 7) and sum(slept) < 2
