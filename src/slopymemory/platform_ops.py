"""What Linux and Windows do differently: file locks, how a child process is started, where a venv keeps its
programs and packages, owner-only file modes, how a rename is made durable, and how processes and port owners are found and stopped. The other
modules ask here, so there is one place to read.

Standard library only at module level: `install.sh --plan` imports it on a bare interpreter. Everything that exists
on Windows only (`msvcrt`, `psutil`, the `subprocess` creation flags) is referenced inside its Windows branch, so
importing never fails."""
from __future__ import annotations

import contextlib
import csv
import errno
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterable, NamedTuple

IS_WINDOWS = sys.platform == "win32"


# PostgreSQL bug #16926 (Windows), said by the install plan, the embedded Postgres and the doctor. Here because the plan
# runs on a bare interpreter and cannot import `embedded_pg` (psycopg).
INITDB_NON_ASCII = "PostgreSQL's initdb fails on such a path (PostgreSQL bug #16926)"
ASCII_HOME = "set SLOPYMEM_HOME to a folder whose path is plain ASCII (e.g. C:\\slopymemory)"


def port_lookup_failed(error: OSError) -> str:
    """What to say when `port_owner` itself failed."""
    if IS_WINDOWS:
        return f"could not look up which process holds a port: {error}"
    return f"ss failed: {error} — install iproute2"


def updates_unavailable() -> str | None:
    """Why slopymemory cannot update itself or check for a newer version here, else None. Windows: not built yet."""
    return "automatic updates on Windows come in a later release" if IS_WINDOWS else None


def codex_unavailable() -> str | None:
    """Why Codex is not registered here, else None. Windows: not supported yet."""
    return "Codex on Windows comes in a later release" if IS_WINDOWS else None


@contextlib.contextmanager
def locked(path: Path, *, shared: bool = False, blocking: bool = True, mode: int = 0o666):
    """Hold a lock on the file for the `with` block: yields True when held; with `blocking=False`, yields False
    instead of waiting while someone else holds it. An exclusive lock creates the file (with `mode`, less the umask);
    a shared one only reads an existing file, so asking "is anyone writing?" never creates anything. A file that
    cannot be opened raises OSError — that is not "held"."""
    fd = os.open(path, os.O_RDONLY if shared else os.O_RDWR | os.O_CREAT, mode)
    try:
        held = _lock(fd, shared, blocking)
        try:
            yield held
        finally:
            if held:
                with contextlib.suppress(OSError):      # closing releases it; the body's own error must get out
                    _unlock(fd)
    finally:
        os.close(fd)


def _lock(fd: int, shared: bool, blocking: bool) -> bool:
    if IS_WINDOWS:
        # msvcrt has no shared locks, so `shared` is exclusive here: two askers take turns, each for an instant.
        # It locks bytes from the file position (byte 0, which need not exist). Its own blocking mode gives up
        # after 10 s, so waiting is a loop over the non-blocking one.
        import msvcrt
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if not blocking:
                    return False
                time.sleep(0.1)
    import fcntl
    how = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    if blocking:
        fcntl.flock(fd, how)
        return True
    try:
        fcntl.flock(fd, how | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _take(fd: int, *, shared: bool) -> bool:
    """One try at the lock: False only when another holds it. OSError for anything else, such as a file system without
    locks, which `_lock` reads as held."""
    try:
        if IS_WINDOWS:
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in ((errno.EACCES, errno.EDEADLK) if IS_WINDOWS else (errno.EWOULDBLOCK, errno.EAGAIN)):
            return False
        raise
    return True


def _unlock(fd: int) -> None:
    if IS_WINDOWS:
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


_held_for_life: list[int] = []         # descriptors never closed: the system releases their locks when this process ends


def hold_for_life(path: Path, text: str, wait_s: float) -> bool:
    """Take the exclusive lock on the file (created when missing) and keep it until this process ends, however it ends.
    False when another process still holds it after `wait_s`. `text`, for whoever looks (`lock_state`), is written after
    byte 0, the one byte Windows locks and lets nobody else read; a text that cannot be written costs no lock. Programs
    started from here do not keep the lock; a fork that never runs another program would. OSError when the file cannot
    be opened or locked at all: that is not "held"."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o666)
    try:
        deadline = time.monotonic() + wait_s
        while not _take(fd, shared=False):
            if time.monotonic() >= deadline:
                os.close(fd)
                return False
            time.sleep(0.05)
    except BaseException:
        os.close(fd)
        raise
    _held_for_life.append(fd)
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 1)
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, text.encode())
    return True


def lock_state(path: Path) -> tuple[bool, str]:
    """Whether a process holds the lock, and the text it wrote ("" when free: what an ended holder left is not told).
    The text is a hint: a holder writes it a moment after it has the lock. A missing file is a free lock and is not
    created. The look takes the lock for an instant, on Linux shared, so that two who look do not see each other as
    holders; on Windows they can. OSError when the file cannot be opened or locked at all."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return False, ""
    try:
        if _take(fd, shared=True):
            with contextlib.suppress(OSError):          # closing releases it
                _unlock(fd)
            return False, ""
        os.lseek(fd, 1, os.SEEK_SET)
        return True, os.read(fd, 4096).decode(errors="replace")
    finally:
        os.close(fd)


def own_group_kwargs() -> dict:
    """Popen kwargs for a child we still wait for that must not prompt. Linux: a session of its own, so it (and the
    ssh it starts) has no controlling terminal to ask on. Windows: a process group of its own, which keeps our
    console's Ctrl+C from it; a group alone does not take the console away."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def no_window_kwargs() -> dict:
    """`subprocess` kwargs for a helper program we run and wait for. Windows: a console program started by a process
    without a console (a launcher under an app with windows) would open a console window for an instant; with this it
    gets a console without one. Linux: nothing."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WINDOWS else {}


def _tool(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run one of Windows's own helper programs: output captured, nothing to read, no window."""
    return subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, **no_window_kwargs())


def detach_kwargs() -> dict:
    """Popen kwargs for a child that outlives us. Use `popen_detached`, which handles a refused breakaway."""
    if IS_WINDOWS:
        # A console of its own with no window, our own group, and out of the harness's job object, which may kill
        # its members when a session ends. Not DETACHED_PROCESS: a console program started by a process without a
        # console gets a new, visible console window, and the venv's python.exe starts the real interpreter as its
        # child, as pg_ctl starts postgres.exe (CI measured both with a console). Those inherit the windowless one.
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                | subprocess.CREATE_BREAKAWAY_FROM_JOB}
    return {"start_new_session": True}


def popen_detached(args: list[str], *, popen=None, **kwargs):
    """`Popen` for a child that outlives us. A Windows job object may forbid breaking away (CreateProcess answers
    "access denied"): the child is then started inside the job. Which of the two happened is written to the child's
    log (`stdout`), since only that decides whether it survives the session."""
    popen = popen or subprocess.Popen
    flags = detach_kwargs()
    if not IS_WINDOWS:
        return popen(args, **kwargs, **flags)
    note = "broke away from the parent's job (an outer job may still hold it)"
    try:
        process = popen(args, **kwargs, **flags)
    except PermissionError:
        flags["creationflags"] &= ~subprocess.CREATE_BREAKAWAY_FROM_JOB
        process = popen(args, **kwargs, **flags)
        note = "job breakaway refused; running inside the parent's job"
    log = kwargs.get("stdout")
    if hasattr(log, "fileno"):                     # the descriptor, so a text and a binary log are written alike
        os.write(log.fileno(), f"slopymemory: detached start: {note}\n".encode())
    return process


# Windows: a program started from the session, even with the job breakaway granted, was measured ending with the
# session under the MCP SDK's client (measured in CI). So there a store server and the embedded Postgres are started
# by a per-user Scheduled Task instead: the Task Scheduler starts `pythonw.exe -m slopymemory.task_start <request>`, which
# starts the program (`popen_detached`) and writes what became of it; the program is then a child of the Task
# Scheduler, not of the session. One task per home and purpose (`store-<name>`, `postgres`), in our own folder,
# created or updated (/Create /F) at each start, run as the user, only while the user is logged on, with no stored
# password and no admin rights. Anything that keeps the task from starting the program falls back to `popen_detached`
# with a line saying so in the program's log. `repair_task` registers one again without running it. Linux:
# `popen_detached` as before; nothing else is run.
TASK_FOLDER = "\\slopymemory\\"
TASK_START_S = 20.0           # how long the starting side waits for the task's starter to say it started the program
TASK_TAKEN_S = 20.0           # and how much longer once the starter has taken the request
TASK_RETRY_S = 600.0          # a task that never started is not waited for again this soon (by this process)
STALE_REQUEST_S = 120.0       # a request this old belongs to no start still under way
_task_start_failed: dict[str, tuple[float, str]] = {}          # home: when its task did not start, and what was said

# What of the session's environment a program started on Windows is given. The task's request is a file, so it names
# what the programs read instead of holding every key and token the session has; the direct start it falls back to
# passes the same, so no variable works in one start and not in the other. Linux passes the environment whole.
_SYSTEM_ENV = frozenset("""PATH PATHEXT SYSTEMROOT SYSTEMDRIVE WINDIR COMSPEC OS TEMP TMP USERPROFILE USERNAME USERDOMAIN
    COMPUTERNAME HOMEDRIVE HOMEPATH HOME APPDATA LOCALAPPDATA PROGRAMDATA ALLUSERSPROFILE PUBLIC PROGRAMFILES
    PROGRAMFILES(X86) PROGRAMW6432 COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) COMMONPROGRAMW6432 NUMBER_OF_PROCESSORS
    PROCESSOR_ARCHITECTURE PROCESSOR_ARCHITEW6432 PROCESSOR_IDENTIFIER PROCESSOR_LEVEL PROCESSOR_REVISION TZ LANG""".split())
# The server: its own settings, libpq's (a system Postgres), the model cache's and the network's to reach it, and the
# numeric libraries' thread counts.
_SERVER_ENV = frozenset("""DATABASE_URL XDG_CACHE_HOME HUGGINGFACE_HUB_CACHE HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY
    SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE""".split())
_SERVER_ENV_PREFIXES = ("AM_", "SLOPYMEM_", "PG", "PYTHON", "HF_", "TRANSFORMERS_", "TOKENIZERS_", "TORCH_", "OMP_", "MKL_",
                        "KMP_", "OPENBLAS_", "NUMEXPR_", "NUMBA_", "CUDA_")
# A name that only a prefix lets through is held back when the rest of it says it is a secret (the model is public: no
# token is needed), except a path to one and what libpq connects with. PGP_ is not Postgres's.
_SECRET_WORDS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASSPHRASE")
_NOT_HELD_BACK = frozenset({"HF_TOKEN_PATH", "PGPASSWORD", "PGSSLKEY"})
SERVER_ENV_VAR = "SLOPYMEM_SERVER_ENV"        # more names to pass on, separated by commas


def task_name(home: Path, purpose: str) -> str:
    """The task that starts `purpose` for this home: in our folder, a tag of the home's path (two homes, e.g. a
    test's, never share a task), then the purpose."""
    tag = hashlib.sha256(str(Path(home)).lower().encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return f"{TASK_FOLDER}{tag}-{purpose}"


def task_paths(home: Path, purpose: str) -> dict[str, Path]:
    """The files of one start through the task, in `<home>/run`: the request the starter reads (it holds the session's
    environment, so it lives only until the starter has read it), its result, and the task's XML while it is
    registered."""
    run = Path(home) / "run"
    return {k: run / f"{purpose}.{ext}" for k, ext in
            (("request", "request.json"), ("result", "result.json"), ("xml", "task.xml"))}


def _pythonw() -> Path:
    """The windowless interpreter beside ours: the task's program, so no console window ever opens."""
    return Path(sys.executable).with_name("pythonw.exe")


def task_xml(home: Path, purpose: str) -> str:
    """The task's definition, for `schtasks /Create /XML`. No trigger (it runs only when asked); the user's own SID with
    an interactive token (only while logged on, no password kept) at least privilege; no time limit (the default 72 h
    would end it); parallel instances, so a start is never refused for one still running; batteries never stop it;
    priority 5 (normal; the default 7 is below normal, and the server would inherit it)."""
    from xml.sax.saxutils import escape
    request = task_paths(home, purpose)["request"]
    arguments = subprocess.list2cmdline(["-m", "slopymemory.task_start", str(request)])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{escape(f"slopymemory: starts {purpose} outside the session that asks for it (home {home})")}</Description>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(_user_sid())}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <StartWhenAvailable>false</StartWhenAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(_pythonw()))}</Command>
      <Arguments>{escape(arguments)}</Arguments>
      <WorkingDirectory>{escape(str(request.parent))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return _tool([_system32("schtasks.exe"), *args], timeout=60)


def _said(done: subprocess.CompletedProcess) -> str:
    return f"{console_text(done.stderr)} {console_text(done.stdout)}".strip() or f"exit {done.returncode}"


def _open_plain(path: Path):
    return open(path, "ab")


def note_start(log: Path, line: str) -> None:
    """Add a line to a program's log saying how it was started. Append-only first (`open_append`); when that is
    refused (CI: WinError 32 on Postgres's own log), as Python's "ab" writes, naming the refusal. Never raises: a start
    does not fail for its line. A log the program opens by itself has to get its line before the program starts."""
    log = Path(log)
    text = f"slopymemory: detached start: {line}"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        try:
            f = open_append(log)
        except OSError as e:
            f = _open_plain(log)
            text += f" (append-only open refused: {e})"
        with f:
            f.write(f"{text}\n".encode(errors="replace"))         # a path may hold a lone surrogate
    except OSError:
        pass


class TaskStarted:
    """A program the Scheduled Task's starter started: its pid, and `poll()` / `returncode` as a Popen has them, read
    from the starter's result (an exit code is known while the starter still watches the program)."""

    def __init__(self, result: Path, nonce: str, pid: int):
        self.result, self.nonce, self.pid, self.returncode = result, nonce, pid, None

    def read(self) -> dict:
        try:
            r = json.loads(self.result.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return r if r.get("nonce") == self.nonce else {}

    def poll(self) -> int | None:
        if self.returncode is None:
            self.returncode = self.read().get("returncode")
        return self.returncode

    def done(self) -> bool:
        return bool(self.read().get("done"))

    def kill(self) -> None:
        """End it (by its pid: it is not our child). Nothing when it is gone already."""
        try:
            stop_process(self.pid)
        except ProcessLookupError:
            pass

    def wait(self, timeout: float | None = None) -> int | None:
        """Wait until the process is gone; its exit code when the starter saw it (else None, as it is no child of
        ours). subprocess.TimeoutExpired past `timeout`."""
        t0 = time.monotonic()
        while not _gone(self.pid):
            if timeout is not None and time.monotonic() - t0 > timeout:
                raise subprocess.TimeoutExpired(f"pid {self.pid}", timeout)
            time.sleep(0.05)
        return self.poll()


def _gone(pid: int) -> bool:
    """Whether no process has this pid any more."""
    if IS_WINDOWS:
        import psutil
        return not psutil.pid_exists(pid) or ended(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _unlink_quietly(*files: Path) -> None:
    """Delete files another program may still hold (Windows refuses then); one that stays is swept later."""
    for f in files:
        with contextlib.suppress(OSError):
            f.unlink(missing_ok=True)


def _requests(home: Path) -> list[Path]:
    return sorted((Path(home) / "run").glob("*.request.json*")) if IS_WINDOWS else []


def _stale(f: Path) -> bool:
    try:
        return time.time() - f.stat().st_mtime > STALE_REQUEST_S
    except OSError:                                 # gone meanwhile
        return False


def leftover_requests(home: Path) -> list[Path]:
    """Start requests nobody will read any more (a launcher killed in the instant between writing one and its starter
    reading it): each holds environment values. [] on Linux, which writes none."""
    return [f for f in _requests(home) if _stale(f)]


def sweep_requests(home: Path, purpose: str | None = None) -> None:
    """Delete left start requests: all of them, or with `purpose` (a start of it, which holds its lock) its own and
    every stale one, never another start's fresh one."""
    for f in _requests(home):
        if purpose is None or f.name.startswith(f"{purpose}.request.json") or _stale(f):
            _unlink_quietly(f)


def _windows_env(env: dict[str, str], server: bool, keep: Iterable[str] = ()) -> dict[str, str]:
    """The part of `env` a program started on Windows gets, by either start: the system's variables; for a server also
    what it reads (less what looks like a secret), the names in `keep` and those the user names in SLOPYMEM_SERVER_ENV,
    whatever they are called. Windows names ignore case."""
    names = _SYSTEM_ENV
    if server:
        asked = (n.strip() for n in env.get(SERVER_ENV_VAR, os.environ.get(SERVER_ENV_VAR, "")).split(","))
        named = {n.upper() for n in (*keep, *asked) if n}
        names = _SYSTEM_ENV | _SERVER_ENV | named

    def passed(name: str) -> bool:
        name = name.upper()
        if name in names or not server:
            return name in names
        prefix = next((p for p in _SERVER_ENV_PREFIXES if name.startswith(p)), None)
        if prefix is None or name.startswith("PGP_"):
            return False
        return name in _NOT_HELD_BACK or not any(w in name[len(prefix):] for w in _SECRET_WORDS)

    return {k: v for k, v in env.items() if passed(k)}


def register_task(home: Path, purpose: str) -> None:
    """Create the task, or replace its definition (/Create /F); nothing is started or stopped. OSError with the reason
    when it cannot be."""
    name, xml = task_name(home, purpose), task_paths(home, purpose)["xml"]
    xml.parent.mkdir(parents=True, exist_ok=True)
    try:
        xml.write_bytes(task_xml(home, purpose).encode("utf-16"))              # with its BOM, as schtasks reads it
        done = _schtasks("/Create", "/TN", name, "/XML", str(xml), "/F")
    except UnicodeError as e:
        raise OSError(f"its definition cannot be written: {e}") from e
    finally:
        _unlink_quietly(xml)
    if done.returncode:
        raise OSError(f"schtasks /Create exited {done.returncode}: {_said(done)}{_scheduler_note()}")


def _start_through_task(home: Path, purpose: str, args: list[str], *, env: dict, cwd, stdout: Path,
                        stderr: Path | None, ready_port: int | None, wait_s: float,
                        note_log: Path | None = None) -> TaskStarted:
    """Register the task, run it, and wait for its starter to say the program started. OSError (or a
    SubprocessError) with the reason when any of it fails; a request the starter has not read is taken back first,
    so a task that starts late starts nothing. `note_log`: a log the starter writes the start line to first."""
    p = task_paths(home, purpose)
    sweep_requests(home, purpose)
    pythonw = _pythonw()
    if not pythonw.is_file():
        raise OSError(f"no pythonw.exe beside {sys.executable}")
    if (failed := _task_start_failed.get(str(home))) and (ago := time.monotonic() - failed[0]) < TASK_RETRY_S:
        raise OSError(f"not tried again, {ago:.0f} s after this: {failed[1]}")
    # The request holds environment values: the folder is the user's alone before one is written. At every start, since
    # an earlier one may have made the folder and failed here.
    restrict_to_owner(p["request"].parent)
    _unlink_quietly(p["result"])                    # one that stays has another nonce
    register_task(home, purpose)
    nonce = secrets.token_hex(8)
    request = {"nonce": nonce, "args": [str(a) for a in args], "env": env, "cwd": None if cwd is None else str(cwd),
               "stdout": str(stdout), "stderr": None if stderr is None else str(stderr), "ready_port": ready_port,
               "wait_s": wait_s, "result": str(p["result"]),
               "note": note_log and [str(note_log), f"through the Scheduled Task {task_name(home, purpose)}"]}
    tmp = p["request"].with_name(p["request"].name + ".tmp")
    try:                                            # written last: it lives from here to the starter's first read
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            set_owner_only(f.fileno(), 0o600)
            f.write(json.dumps(request))
        os.replace(tmp, p["request"])
        done = _schtasks("/Run", "/TN", task_name(home, purpose))
        if done.returncode:
            raise OSError(f"schtasks /Run exited {done.returncode}: {_said(done)}{_scheduler_note()}")
        started = _wait_for_starter(p, nonce, args[0], str(home))
    except BaseException:
        _unlink_quietly(tmp, p["request"])
        raise
    _task_start_failed.pop(str(home), None)
    return started


def _wait_for_starter(p: dict[str, Path], nonce: str, program: str, home: str) -> TaskStarted:
    """Until the starter says the program started. Past TASK_START_S the request is taken back; a request that is no
    longer there (or is being read) was taken by the starter, which may be starting the program this moment: it is
    waited for TASK_TAKEN_S more. OSError makes the caller start the program directly, so two rare double starts remain:
    a starter silent for longer than both waits that starts it after all, and (before this wait) a `schtasks /Run` that
    timed out although the task ran."""
    deadline, taken = time.monotonic() + TASK_START_S, False
    while True:
        r = TaskStarted(p["result"], nonce, 0).read()
        if r.get("error"):
            raise OSError(f"its starter could not start {program}: {r['error']}")
        if r.get("pid"):
            return TaskStarted(p["result"], nonce, r["pid"])
        if time.monotonic() > deadline:
            if taken:
                raise OSError(f"its starter took the request and said nothing for {TASK_TAKEN_S:g} s")
            try:
                p["request"].unlink()
            except OSError:
                deadline, taken = time.monotonic() + TASK_TAKEN_S, True
                continue
            why = (f"it did not start within {TASK_START_S:g} s; the likely cause: a task of yours runs only while you "
                   f"are logged on at the Windows desktop (a login over SSH alone is not enough)")
            _task_start_failed[home] = (time.monotonic(), why)
            raise OSError(why)
        time.sleep(0.1)


def popen_outside_session(home: Path, purpose: str, args: list[str], *, env: dict, cwd, log: Path,
                          ready_port: int | None, wait_s: float, popen=None, keep_env: Iterable[str] = ()):
    """Start a program that must outlive the session (a store server), its output appended to `log`; returns a Popen
    or, on Windows, a `TaskStarted`. Linux: `popen_detached`. Windows: through the Scheduled Task (see above); when
    that cannot be used, `popen_detached` with a line in `log` saying why. On Windows, by either start, the program gets the
    part of `env` a server reads (`_windows_env`) and every variable named in `keep_env`."""
    log = Path(log)
    if IS_WINDOWS:
        name, env = task_name(home, purpose), _windows_env(env, True, keep_env)
        try:
            started = _start_through_task(home, purpose, args, env=env, cwd=cwd, stdout=log, stderr=None,
                                          ready_port=ready_port, wait_s=wait_s)
            note_start(log, f"through the Scheduled Task {name} (pid {started.pid})")
            return started
        except (OSError, subprocess.SubprocessError) as e:
            note_start(log, f"the Scheduled Task {name} could not be used ({e}); started directly instead")
    with open_append(log) as out:
        return popen_detached(args, popen=popen, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out,
                              stderr=subprocess.STDOUT)


def run_outside_session(home: Path, purpose: str, args: list[str], *, timeout: float,
                        note_log: Path) -> tuple[int, bytes, bytes]:
    """Run a program to its end — `pg_ctl start`, whose postmaster must outlive the session — and return (exit code,
    stdout, stderr). Its output goes to files, never pipes (the postmaster inherits them). Linux: a plain run.
    Windows: through the Scheduled Task, falling back to a plain run. A line in `note_log` says which, and why; it is
    written before the program starts, since `pg_ctl` opens that log itself (`>>`) and a line written meanwhile was lost
    (measured in CI).
    subprocess.TimeoutExpired past `timeout`."""
    env = None                                      # Linux: ours, whole
    if IS_WINDOWS:
        env = _windows_env(dict(os.environ), False)
        result, name = task_paths(home, purpose)["result"], task_name(home, purpose)
        run = result.parent
        _unlink_quietly(*run.glob(f"{purpose}*.out"), *run.glob(f"{purpose}*.err"))
        token = secrets.token_hex(4)                # names of their own: one a program still holds is in no one's way
        out_file, err_file = run / f"{purpose}.{token}.out", run / f"{purpose}.{token}.err"
        started = None
        try:
            started = _start_through_task(home, purpose, args, env=env, cwd=None,
                                          stdout=out_file, stderr=err_file, ready_port=None, wait_s=timeout,
                                          note_log=note_log)
        except (OSError, subprocess.SubprocessError) as e:
            _unlink_quietly(out_file, err_file)
            note_start(note_log, f"the Scheduled Task {name} could not be used ({e}); started directly instead")
        if started is not None:
            t0 = time.monotonic()
            while not started.done():
                if time.monotonic() - t0 > timeout + 5:
                    break
                time.sleep(0.1)
            code = started.poll()
            try:
                if code is None:
                    raise subprocess.TimeoutExpired(args, timeout)
                return code, out_file.read_bytes(), err_file.read_bytes()
            finally:
                _unlink_quietly(out_file, err_file, result)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        done = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=out, stderr=err, timeout=timeout, env=env,
                              **no_window_kwargs())
        out.seek(0)
        err.seek(0)
        return done.returncode, out.read(), err.read()


def _xml_text(data: bytes) -> str:
    """What `schtasks /Query /XML` wrote, whatever the XML's own header says: UTF-16 with a BOM; else the console's
    encoding, which is UTF-8 on a console switched to it (measured in CI) and the OEM code page otherwise. OEM bytes
    past ASCII are hardly ever valid UTF-8, so UTF-8 is tried first."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data[:200]:
        return data.decode("utf-16-le", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return console_text(data)


def _path_pattern(path: Path) -> str:
    """A pattern for a path as schtasks wrote it: the ASCII part to the letter (names ignore case), any other letters as
    whatever the console's code page made of them (`?` for one it lacks)."""
    return re.sub("\0+", lambda m: r'[^\\/"<>]+', "".join(re.escape(c) if c.isascii() else "\0" for c in str(path)))


class TaskProblem(NamedTuple):
    what: str
    startable: bool               # whether `slopymem start <store>` mends it (`repair_task`)


def _scheduler_state() -> str:
    """The Task Scheduler service's state ("running", "stopped", ...); "unknown" when it cannot be asked."""
    try:
        import psutil
        return psutil.win_service_get("Schedule").status()
    except Exception:
        return "unknown"


def _scheduler_note() -> str:
    state = _scheduler_state()
    return "" if state in ("running", "unknown") else f" (Windows's Task Scheduler service, Schedule, is {state})"


def task_problem(home: Path, purpose: str) -> TaskProblem | None:
    """What is wrong with the task that starts `purpose` for this home, else None (and always None on Linux): it is
    missing, or it runs another program or another request than this install's (a moved venv, an older home), or the
    Task Scheduler does not run."""
    if not IS_WINDOWS:
        return None
    from xml.sax.saxutils import unescape
    name = task_name(home, purpose)
    try:
        done = _schtasks("/Query", "/TN", name, "/XML")
    except (OSError, subprocess.SubprocessError) as e:
        return TaskProblem(f"the Scheduled Task {name} could not be read: {e}", False)
    if done.returncode:
        if _scheduler_note():
            return TaskProblem(f"the Scheduled Task {name} cannot be used{_scheduler_note()}; start that service. Until "
                               f"then servers are started directly and may end with the session", False)
        return TaskProblem(f"the Scheduled Task {name} is missing ({_said(done)})", True)
    text = _xml_text(done.stdout)
    command = unescape((re.search(r"<Command>(.*?)</Command>", text, re.S) or [None, ""])[1]).strip().strip('"')
    arguments = unescape((re.search(r"<Arguments>(.*?)</Arguments>", text, re.S) or [None, ""])[1])
    if not re.fullmatch(_path_pattern(_pythonw()), command, re.I):
        return TaskProblem(f"the Scheduled Task {name} runs {command or 'nothing'}, not {_pythonw()}", True)
    if not re.search(_path_pattern(task_paths(home, purpose)["request"]), arguments, re.I):
        return TaskProblem(f"the Scheduled Task {name} starts something else: {arguments.strip()}", True)
    return None


def repair_task(home: Path, purpose: str) -> str | None:
    """Register a missing or broken task again, without running it or touching what it started. What was done, or why
    it could not be, to print; None when there is nothing wrong (always on Linux)."""
    problem = task_problem(home, purpose)
    if problem is None or not problem.startable:
        return problem and problem.what
    try:
        register_task(home, purpose)
    except (OSError, subprocess.SubprocessError) as e:
        return f"{problem.what}; it could not be registered again: {e}"
    return f"{problem.what}: registered again"


def list_tasks(home: Path) -> list[str]:
    """This home's tasks, by name; [] on Linux. OSError when the Task Scheduler cannot be asked."""
    if not IS_WINDOWS:
        return []
    done = _schtasks("/Query", "/TN", TASK_FOLDER, "/FO", "CSV", "/NH")
    if done.returncode:                             # no such folder, or no answer: the whole listing tells the two apart
        done = _schtasks("/Query", "/FO", "CSV", "/NH")
    if done.returncode:
        raise OSError(f"schtasks /Query exited {done.returncode}: {_said(done)}{_scheduler_note()}")
    prefix = task_name(home, "").lower()
    names = []
    for row in csv.reader(console_text(done.stdout).splitlines()):
        if row and row[0].lower().startswith(prefix) and row[0] not in names:
            names.append(row[0])
    return names


def _delete_task(name: str) -> str | None:
    """Delete one task; why it could not be, else None."""
    try:
        done = _schtasks("/Delete", "/TN", name, "/F")
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    return _said(done) if done.returncode else None


def _not_deleted(failed: dict[str, str], why: str = "") -> OSError:
    return OSError(f"Scheduled Task not deleted{why}: " + "; ".join(f"{n}: {e}" for n, e in failed.items())
                   + " — delete by hand: " + "; ".join(f'schtasks /Delete /TN "{n}" /F' for n in failed))


def _remove_empty_folder() -> None:
    """Our folder in the Task Scheduler, once no task of any home is in it. Best effort: schtasks has no command for a
    folder, so its COM interface is asked through PowerShell; an empty folder left behind does nothing."""
    folder = TASK_FOLDER.strip("\\")
    script = (f"$s = New-Object -ComObject Schedule.Service; $s.Connect(); $f = $s.GetFolder('\\{folder}'); "
              f"if ($f.GetTasks(1).Count -eq 0 -and $f.GetFolders(0).Count -eq 0) "
              f"{{ $s.GetFolder('\\').DeleteFolder('{folder}', 0) }}")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        _tool([_system32("WindowsPowerShell\\v1.0\\powershell.exe"), "-NoProfile", "-NonInteractive", "-Command", script],
              timeout=30)


def remove_task(home: Path, purpose: str) -> str | None:
    """Delete the task that starts `purpose` for this home, and its files: its name, or None when there is none (always
    on Linux). OSError when it cannot be deleted."""
    if not IS_WINDOWS:
        return None
    _unlink_quietly(*task_paths(home, purpose).values())
    name = task_name(home, purpose)
    if _schtasks("/Query", "/TN", name).returncode:
        if note := _scheduler_note():
            raise _not_deleted({name: f"the Task Scheduler does not answer{note}"})
        return None
    if why := _delete_task(name):
        raise _not_deleted({name: why})
    _remove_empty_folder()
    return name


def remove_tasks(home: Path, purposes: Iterable[str] = ()) -> list[str]:
    """Delete this home's tasks (and only these) and return their names; [] on Linux. When they cannot be listed (one
    corrupt task on the machine is enough), those of `purposes` are deleted by name. OSError naming every task that
    could not be deleted, after the others are."""
    if not IS_WINDOWS:
        return []
    why = ""
    try:
        names = list_tasks(home)
    except (OSError, subprocess.SubprocessError) as e:
        names, why = [task_name(home, p) for p in purposes], f" (or not there: they could not be listed: {e})"
        if not names:
            raise
    failed = {n: said for n in names if (said := _delete_task(n))}
    removed = [n for n in names if n not in failed]
    if removed:
        _remove_empty_folder()
    if failed:
        raise _not_deleted(failed, why)
    return removed


def open_append(path: Path):
    """A binary file object every write of which goes to the end of the file, also through a handle a child
    inherits. Linux: O_APPEND, as "ab" is. Windows: "ab" only moves Python's own position to the end before each of
    its writes; a child writes at the handle's position and overwrites what others appended meanwhile (measured in
    CI). There the file is opened with FILE_APPEND_DATA alone, which the system appends with."""
    path = Path(path)
    if not IS_WINDOWS:
        return open(path, "ab")
    import _winapi
    import msvcrt
    handle = _winapi.CreateFile(str(path), 0x0004 | 0x00100000,          # FILE_APPEND_DATA | SYNCHRONIZE
                                0x1 | 0x2 | 0x4, 0, 4, 0x80, 0)           # share all; OPEN_ALWAYS; NORMAL
    return open(msvcrt.open_osfhandle(handle, os.O_APPEND), "ab")


def venv_bin(venv: Path) -> Path:
    """Where a venv keeps its programs."""
    return venv / ("Scripts" if IS_WINDOWS else "bin")


def exe(name: str) -> str:
    """A program's file name."""
    return f"{name}.exe" if IS_WINDOWS else name


def on_path(name: str) -> str:
    """How to start a program found on PATH. Linux: by its name. Windows starts only `.exe` files by name, so the
    path is looked up first, which also finds `.cmd` and `.bat`."""
    return (shutil.which(name) or name) if IS_WINDOWS else name


def venv_program(venv: Path, name: str) -> Path:
    """A program of a venv, by its path."""
    return venv_bin(venv) / exe(name)


def command_file(name: str) -> str:
    """The file that makes `name` a command in the user's bin folder. Linux: a symlink of that name. Windows: a
    `.cmd` shim (a symlink there needs a right most users lack)."""
    return f"{name}.cmd" if IS_WINDOWS else name


_PROFILE = "%USERPROFILE%"


def _shim_forms(target: Path):
    """The ways to write `target` in a batch file, best first. ASCII reads the same in every console code page: the
    path as it is; then, under the user's profile (where the home is by default, and the user's name is where a
    letter past ASCII usually sits), `%USERPROFILE%` and the rest, which cmd fills in itself; then the short (8.3)
    form. Last the letters themselves, for a console in the OEM code page. `%` means a variable to cmd: doubled."""
    text = str(target)
    doubled = text.replace("%", "%%")
    if text.isascii():
        yield doubled
    profile = os.environ.get("USERPROFILE", "").rstrip("\\/")
    rest = text[len(profile):]
    if profile and text.lower().startswith(profile.lower()) and rest[:1] in ("\\", "/") and rest.isascii():
        yield _PROFILE + rest.replace("%", "%%")
    short = str(short_path(target))
    if short.isascii():
        yield short.replace("%", "%%")
    yield doubled
    yield short.replace("%", "%%")


def _shim(target: Path) -> bytes:
    """The shim's content: one line that runs `target` with our arguments, in the OEM code page, which is what cmd.exe
    reads a `.cmd` in unless the console was switched. OSError when no form of the path can be written in it.

    `(goto) 2>nul` leaves the batch before the program starts, and the rest of the line still runs: cmd never goes
    back to the file, which `uninstall` deletes, and the program's exit code is cmd's. Measured on Windows: without
    it a deleted shim answers 1 and "The batch file cannot be found"; `%* & exit /b` answers 0 for a failure."""
    codec = f"cp{_oem_codepage()}"
    try:
        "".encode(codec)
    except LookupError:                                       # a code page Python does not know: ASCII alone is safe
        codec = "ascii"
    for form in _shim_forms(target):
        try:
            return f'@(goto) 2>nul & "{form}" %*\r\n'.encode(codec)
        except UnicodeEncodeError:
            pass
    raise OSError(f"{target} cannot be written in the console's code page and Windows gives no short (8.3) path for it")


def link_target(link: Path) -> Path | None:
    """What a command file we could have made points to, else None. Linux: the symlink's target (followed or
    dangling). Windows: the program of a `.cmd` whose one line is the shim's."""
    try:
        if not IS_WINDOWS:
            return Path(os.readlink(link))
        data = link.read_bytes()
        try:
            text = data.decode(f"cp{_oem_codepage()}", errors="replace")
        except LookupError:
            text = data.decode("ascii", errors="replace")
    except OSError:
        return None
    m = re.fullmatch(r'@(?:\(goto\) 2>nul & )?"([^"\r\n]+)" %\*(?:\r?\n)?', text)      # without `(goto)`: the earlier form
    if not m:
        return None
    if m[1].startswith(_PROFILE):                             # written by `_shim_forms`; a literal `%` is doubled
        return Path(os.environ.get("USERPROFILE", "") + m[1][len(_PROFILE):].replace("%%", "%"))
    return Path(m[1].replace("%%", "%"))


def links_to(link: Path, target: Path) -> bool:
    """Whether the command file is the one `write_link` would make for `target`."""
    if not IS_WINDOWS:
        return link_target(link) == Path(target)
    try:
        return link.read_bytes() == _shim(Path(target))
    except OSError:
        return False


def write_link(link: Path, target: Path) -> None:
    """Make (or replace, atomically) the command file `link` that runs `target`."""
    content = _shim(Path(target)) if IS_WINDOWS else None     # before anything is touched: it can fail
    tmp = link.with_name(f".{link.name}.slopymem-tmp")
    tmp.unlink(missing_ok=True)
    if content is None:
        tmp.symlink_to(target)
    else:
        tmp.write_bytes(content)
    os.replace(tmp, link)


def path_hint(folder: Path) -> str:
    """What to tell a user whose PATH lacks `folder`. Nothing is changed for them."""
    if IS_WINDOWS:
        return (f'{folder} is not on your PATH; add this folder to your user PATH (Settings > "Edit environment '
                f'variables for your account" > Path > New), then open a new terminal: {folder}')
    return f'{folder} is not on your PATH; add it in your shell\'s rc file: export PATH="{folder}:$PATH"'


def batch_unsafe(cmd: list[str]) -> str | None:
    """Why `cmd` cannot be run as written, else None. Windows runs a `.cmd` or `.bat` (npm's `claude`) through
    cmd.exe, which reads the arguments again: `%` names a variable even inside quotes, and `&|<>^` split an argument
    that Python did not need to quote (it quotes only for a space or a tab)."""
    if not IS_WINDOWS or not cmd[0].lower().endswith((".cmd", ".bat")):
        return None
    for arg in cmd[1:]:
        if "%" in arg or (set(arg) & set("&|<>^") and not set(arg) & set(" \t")):
            return f"{cmd[0]} is a batch file, and cmd.exe would not pass {arg!r} on as written"
    return None


def site_packages(venv: Path) -> Path:
    """Where a venv (Python 3.13) keeps its packages."""
    return venv / "Lib" / "site-packages" if IS_WINDOWS else venv / "lib" / "python3.13" / "site-packages"


def set_owner_only(fd: int, mode: int) -> None:
    """Give an open file exactly this mode, before anything is written to it. Nothing on Windows: it has no such
    modes, and the user's profile folder, where the home lives, is private by its ACLs."""
    if not IS_WINDOWS:
        os.fchmod(fd, mode)


def _move_through(tmp: Path, path: Path) -> None:
    """Windows: rename, replacing, and return once it is on disk."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    move = kernel32.MoveFileExW
    move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move.restype = wintypes.BOOL
    if not move(str(tmp), str(path), 0x1 | 0x8):         # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
        raise ctypes.WinError(ctypes.get_last_error())


def replace_durably(tmp: Path, path: Path) -> None:
    """`os.replace` that has reached the disk when it returns, so the new name survives a power loss. Linux: the
    rename, then an fsync of the directory (skipped where the file system has none for a directory). Windows cannot open a
    directory to fsync it: the rename itself is asked to write through. There a virus scanner or a backup can have either file
    open for a moment (access denied 5, sharing violation 32): tried again for up to 1.6 s."""
    if IS_WINDOWS:
        for wait in (0.05, 0.1, 0.2, 0.4, 0.4, 0.4, None):
            try:
                return _move_through(tmp, path)
            except OSError as e:
                if wait is None or getattr(e, "winerror", None) not in (5, 32):
                    raise
            time.sleep(wait)
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.EBADF, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


def port_taken(port: int) -> bool:
    """Whether something listens on 127.0.0.1:port, also when it answers nothing. Linux: by connecting, which needs no
    `ss` and sees another user's program too. Windows takes seconds to refuse a connection: the port table is read."""
    if IS_WINDOWS:
        return port_owner(port) is not None
    with socket.socket() as s:
        s.settimeout(0.5)
        try:
            s.connect(("127.0.0.1", port))
        except TimeoutError:                        # its queue is full: there, and stuck
            return True
        except OSError:
            return False
        return True


def port_owner(port: int) -> int | None:
    """The pid listening on the port. Linux: as `ss` shows it — only for the caller's own processes."""
    if IS_WINDOWS:
        import psutil
        listening = {c.laddr.ip: c.pid for c in psutil.net_connections(kind="tcp4")
                     if c.status == psutil.CONN_LISTEN and c.laddr.port == port}
        pid = listening.get("127.0.0.1") or listening.get("0.0.0.0")        # a wildcard listener answers there too
        return None if pid is None or ended(pid) else pid
    try:
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, check=False).stdout
    except FileNotFoundError:
        raise RuntimeError("ss not found — install iproute2 — see SETUP.md#servers") from None
    for line in out.splitlines():
        if f":{port} " in line and "pid=" in line:
            return int(line.split("pid=")[1].split(",")[0])
    return None


def ended(pid: int) -> bool:
    """Whether a process `port_owner` named has ended since. Windows only, where a process that is being ended can
    still hold its port for a moment; False on Linux."""
    if not IS_WINDOWS:
        return False
    import psutil
    try:
        psutil.Process(pid).cmdline()
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, OSError):                 # another user's: there, but not to be read
        return False
    return False


def cmdline(pid: int) -> str:
    """The process's command line, each argument followed by a space; "(unreadable: …)" when it cannot be read."""
    if IS_WINDOWS:
        import psutil
        try:
            return "".join(f"{a} " for a in psutil.Process(pid).cmdline())
        except (psutil.Error, OSError) as e:
            return f"(unreadable: {e})"
    return _proc(pid, "cmdline")


def environ(pid: int) -> str:
    """The process's environment as NAME=value, each followed by a space; "(unreadable: …)" when it cannot be read."""
    if IS_WINDOWS:
        import psutil
        try:
            return "".join(f"{k}={v} " for k, v in psutil.Process(pid).environ().items())
        except (psutil.Error, OSError) as e:
            return f"(unreadable: {e})"
    return _proc(pid, "environ")


def env_vars(pid: int) -> dict[str, str] | None:
    """The process's environment, each value whole (`environ` cannot tell where one that holds a space ends); None when
    it cannot be read."""
    try:
        if IS_WINDOWS:
            import psutil
            return dict(psutil.Process(pid).environ())
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except Exception:                               # OSError, psutil's own errors
        return None
    return dict(v.split("=", 1) for v in os.fsdecode(raw).split("\0") if "=" in v)


def working_folder(pid: int) -> Path | None:
    """The folder the process runs in; None when it cannot be read."""
    try:
        if IS_WINDOWS:
            import psutil
            return Path(psutil.Process(pid).cwd())
        return Path(os.readlink(f"/proc/{pid}/cwd"))
    except Exception:
        return None


def _proc(pid: int, what: str) -> str:
    try:
        return Path(f"/proc/{pid}/{what}").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError as e:
        return f"(unreadable: {e})"


def launcher_pids(exclude: set[int]) -> list[int]:
    """Pids running a launcher (`slopymem-mcp` or `-m slopymemory.launcher`); unreadable ones skipped."""
    if IS_WINDOWS:
        import psutil
        running = ((p.info["pid"], p.info["cmdline"] or []) for p in psutil.process_iter(["pid", "cmdline"]))
    else:
        running = _proc_argvs()
    found = []
    for pid, argv in running:
        if pid in exclude:
            continue
        pair = any(a == "-m" and b == "slopymemory.launcher" for a, b in zip(argv, argv[1:]))
        if pair or any(_is_launcher_program(a) for a in argv):
            found.append(pid)
    return found


def pids_like(needle: str) -> list[int] | None:
    """Pids of the processes whose command line contains `needle`, ours left out; None when the process list cannot be
    read. Another user's process may be missing. On Windows a venv's python.exe starts the interpreter with the same
    command line: of such a pair the interpreter alone is told."""
    try:
        if IS_WINDOWS:
            import psutil
            found = [p.info for p in psutil.process_iter(["pid", "ppid", "cmdline"])
                     if needle in " ".join(p.info["cmdline"] or [])]
            parents = {i["ppid"] for i in found}
            return [i["pid"] for i in found if i["pid"] not in parents and i["pid"] != os.getpid()]
        running = list(_proc_argvs())
    except Exception:                               # OSError, psutil's own errors: a list that is not there
        return None
    return [pid for pid, argv in running if pid != os.getpid() and needle in " ".join(argv)]


def _proc_argvs():
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            argv = (d / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        yield int(d.name), argv


def _is_launcher_program(arg: str) -> bool:
    if IS_WINDOWS:
        # the .exe shim, and the python it starts with the shim's path as its script; names ignore case there
        return re.split(r"[\\/]", arg)[-1].lower() in ("slopymem-mcp", "slopymem-mcp.exe")
    return arg == "slopymem-mcp" or arg.endswith("/slopymem-mcp")


def stop_process(pid: int) -> None:
    """Ask the process to stop (SIGTERM). Windows has no such request for a process without a console, so there it
    is ended at once (TerminateProcess). ProcessLookupError when it is gone, PermissionError when it is not ours."""
    if not IS_WINDOWS:
        os.kill(pid, signal.SIGTERM)
        return
    import psutil
    try:
        psutil.Process(pid).terminate()
    except psutil.NoSuchProcess as e:
        raise ProcessLookupError(str(e)) from e
    except psutil.AccessDenied as e:
        raise PermissionError(str(e)) from e


# The embedded Postgres. Linux: a unix socket in its data dir (a 0700 dir; trust). Windows cannot bind that socket when
# the path holds a non-ASCII letter (measured: "A socket operation encountered a dead network"), and a user
# name can hold any letter: there it listens on 127.0.0.1 only, with a generated password (scram-sha-256).
PG_OVER_TCP = IS_WINDOWS


def conninfo_quote(value: object) -> str:
    """libpq keyword syntax: a value wrapped in single quotes with `\\` and `'` backslash-escaped."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def pg_listen_args(pgdata: Path, port: int, passfile: Path) -> tuple[str, str]:
    """(`pg_ctl -o` options, the start of the conninfo: where to connect and how to authenticate). On the socket,
    `port` names the socket file and `passfile` is unused. On TCP the password comes from `passfile` (pgpass format)
    alone: the explicit empty `password` keeps a PGPASSWORD in the environment from being sent instead, and nothing
    here holds the password itself, so it reaches no command line, environment or log."""
    if not PG_OVER_TCP:
        # -h "": no TCP listener; -k: the socket in the data dir; -p: pins the socket's name
        return f'-h "" -k {shlex.quote(str(pgdata))} -p {port}', f"host={conninfo_quote(pgdata)} port={port}"
    options = f"-h 127.0.0.1 -p {port} -c password_encryption=scram-sha-256"
    if not IS_WINDOWS:                  # the TCP branch run on Linux (its tests): no socket in a system directory
        options += ' -k ""'
    return options, f"host=127.0.0.1 port={port} passfile={conninfo_quote(passfile)} password=''"


def _own_passfile(conninfo: str) -> Path | None:
    """The embedded cluster's passfile when `conninfo` is its own DSN on TCP (127.0.0.1, its role `postgres`, the
    port recorded beside the passfile in `pg-port`), else None: an adopted store's DSN, a system Postgres, the unix
    socket, and every DSN on Linux are libpq's to read, exactly as before."""
    if not PG_OVER_TCP:
        return None
    try:
        from psycopg.conninfo import conninfo_to_dict
        d = conninfo_to_dict(conninfo)
        passfile = Path(d["passfile"])
        if passfile.name != "pg-password" or d.get("host") != "127.0.0.1" or d.get("user") != "postgres":
            return None
        if (passfile.parent / "pg-port").read_text(encoding="utf-8").strip() != str(d.get("port")):
            return None
        return passfile
    except Exception:
        return None


def pg_password(conninfo: str) -> dict:
    """`{"password": ...}` for `psycopg.connect`, read from the embedded cluster's own passfile — in memory, never on
    a command line or in an environment. libpq on Windows opens a passfile through the ANSI file API, so under a path
    with a letter like Å it finds nothing (measured): every Python connection passes this instead. `{}` for any other
    DSN (see `_own_passfile`) or when the file cannot be read: the connection then says why."""
    passfile = _own_passfile(conninfo)
    if passfile is None:
        return {}
    try:
        for line in passfile.read_text(encoding="utf-8").splitlines():
            fields = line.split(":", 4)                    # our own file: one line, no `\:` escapes (token_urlsafe)
            if len(fields) == 5 and fields[0] == "127.0.0.1" and fields[3] == "postgres":
                return {"password": fields[4]}
    except OSError:
        pass
    return {}


def pg_tool_conninfo(conninfo: str) -> tuple[str, Path | None]:
    """(conninfo, cwd) for a libpq program (pg_dump): the embedded cluster's own passfile is named relative to the
    folder it is run in, so its path holds no letter the ANSI API could lose. Any other conninfo comes back as it
    is, with no cwd."""
    passfile = _own_passfile(conninfo)
    if passfile is None:
        return conninfo, None
    from psycopg.conninfo import make_conninfo
    return make_conninfo(conninfo, passfile=passfile.name), passfile.parent


def _oem_codepage() -> int:
    import ctypes
    return ctypes.windll.kernel32.GetOEMCP()


def console_text(data: bytes | None) -> str:
    """A console tool's output as text. Windows: its OEM code page (850 on a Western machine; `locale` gives the
    ANSI one, which reads Å wrong). Linux: UTF-8. Never an error: what cannot be read is replaced."""
    data = data or b""
    if IS_WINDOWS:
        try:
            return data.decode(f"cp{_oem_codepage()}", errors="replace")
        except LookupError:
            pass
    return data.decode("utf-8", errors="replace")


def _system32(program: str) -> str:
    """A Windows tool by its full path, never one found first on PATH."""
    return os.environ.get("SystemRoot", r"C:\Windows").rstrip("\\") + "\\System32\\" + program


def _user_sid() -> str:
    """The current user's SID (Windows), from `whoami /user`. OSError with whoami's own words when it gives none."""
    who = _tool([_system32("whoami.exe"), "/user", "/fo", "csv", "/nh"], timeout=30)
    text = console_text(who.stdout).strip()
    sid = text.rsplit(",", 1)[-1].strip().strip('"') if who.returncode == 0 else ""
    if not sid.startswith("S-1-"):
        raise OSError(f"whoami /user answered {(text or console_text(who.stderr)).strip()!r}")
    return sid


def restrict_to_owner(folder: Path) -> None:
    """Make the folder (created if missing) reachable by its user alone, and everything later made in it. Linux:
    nothing — its files keep their own owner-only modes (0700 data dir, 0600 password), as before. Windows has no such
    modes, and a home outside the profile (D:\\slopy) may let every local user read new subfolders: there the folder
    gets an explicit DACL, inheritance from its parent removed, full control for the user's SID only, passed on to
    every child (OI)(CI). By SID: a user name may hold a space or any letter. OSError with the path and icacls's own
    words when it cannot be done."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        return
    try:
        sid = _user_sid()
    except OSError as e:
        raise OSError(f"cannot restrict {folder} to its owner: {e}") from None
    done = _tool([_system32("icacls.exe"), str(folder), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"], timeout=60)
    if done.returncode != 0:
        said = f"{console_text(done.stderr)} {console_text(done.stdout)}".strip()
        raise OSError(f"cannot restrict {folder} to its owner: icacls exited {done.returncode}: {said}")


def short_path(p: Path) -> Path:
    """On Windows, the short (8.3) form of an existing path (GetShortPathNameW), which is ASCII where the volume
    keeps 8.3 names; the path itself when Windows has none to give (a missing path, 8.3 names off). Elsewhere the
    path itself."""
    if not IS_WINDOWS:
        return Path(p)
    import ctypes
    from ctypes import wintypes
    f = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    f.argtypes, f.restype = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD], wintypes.DWORD
    n = f(str(p), None, 0)
    if n == 0:
        return Path(p)
    buf = ctypes.create_unicode_buffer(n)
    return Path(buf.value) if f(str(p), buf, n) else Path(p)


def unsupported_machine() -> str | None:
    """Why slopymemory cannot be installed on this processor, else None. Windows: x64 only, since there are no ARM64
    builds of what it installs. Linux: None (whether a wheel fits is uv's to say)."""
    if not IS_WINDOWS or (machine := platform.machine()).lower() in ("amd64", "x86_64"):
        return None
    return f"Windows on {machine or 'an unknown processor'} is not supported: slopymemory installs on x64 Windows only"


def long_paths_enabled() -> bool:
    """Whether Windows lets a program use paths past 259 characters (`LongPathsEnabled` in HKLM), read only. False
    when the value is missing or cannot be read. Windows only; the caller asks nowhere else."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            return winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1
    except OSError:
        return False


def required_tools() -> tuple[bool, str]:
    """The system tools the package shells out to and cannot do without. Linux: `ss` (iproute2), which finds the
    process that holds a store's port — `slopymem stop`, `remove`, and the doctor's servers check. Windows: none."""
    if IS_WINDOWS:
        return True, "no system tools needed"
    if shutil.which("ss") is None:
        return False, ("ss not found — slopymem uses it (from iproute2) to find the process on a store's port: `slopymem stop`, "
                       "`remove` and the doctor's servers check. Install iproute2 (e.g. apt install iproute2) and re-run — see SETUP.md#servers")
    return True, f"ss (iproute2): {shutil.which('ss')}"
