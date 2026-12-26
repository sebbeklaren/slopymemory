"""What Linux and Windows do differently: file locks, how a child process is started, where a venv keeps its
programs and packages, owner-only file modes. The other modules ask here, so there is one place to read.

Standard library only: `install.sh --plan` imports it on a bare interpreter. Everything that exists on Windows only
(`msvcrt`, the `subprocess` creation flags) is referenced inside its Windows branch, so importing never fails."""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"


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


def _unlock(fd: int) -> None:
    if IS_WINDOWS:
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


def own_group_kwargs() -> dict:
    """Popen kwargs for a child we still wait for that must not prompt. Linux: a session of its own, so it (and the
    ssh it starts) has no controlling terminal to ask on. Windows: a process group of its own, which keeps our
    console's Ctrl+C from it; a group alone does not take the console away."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def detach_kwargs() -> dict:
    """Popen kwargs for a child that outlives us. Use `popen_detached`, which handles a refused breakaway."""
    if IS_WINDOWS:
        # No console and no window (Windows ignores CREATE_NO_WINDOW beside DETACHED_PROCESS; it does no harm),
        # our own group, and out of the harness's job object, which may kill its members when a session ends.
        return {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.CREATE_NO_WINDOW | subprocess.CREATE_BREAKAWAY_FROM_JOB}
    return {"start_new_session": True}


def popen_detached(args: list[str], *, popen=None, **kwargs):
    """`Popen` for a child that outlives us. A Windows job object may forbid breaking away (CreateProcess answers
    "access denied"): the child is then started inside the job. Which of the two happened is written to the child's
    log (`stdout`), since only that decides whether it survives the session."""
    popen = popen or subprocess.Popen
    flags = detach_kwargs()
    if not IS_WINDOWS:
        return popen(args, **kwargs, **flags)
    note = "broke away from the parent's job"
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


def venv_bin(venv: Path) -> Path:
    """Where a venv keeps its programs."""
    return venv / ("Scripts" if IS_WINDOWS else "bin")


def exe(name: str) -> str:
    """A program's file name."""
    return f"{name}.exe" if IS_WINDOWS else name


def venv_program(venv: Path, name: str) -> Path:
    """A program of a venv, by its path."""
    return venv_bin(venv) / exe(name)


def site_packages(venv: Path) -> Path:
    """Where a venv (Python 3.13) keeps its packages."""
    return venv / "Lib" / "site-packages" if IS_WINDOWS else venv / "lib" / "python3.13" / "site-packages"


def set_owner_only(fd: int, mode: int) -> None:
    """Give an open file exactly this mode, before anything is written to it. Nothing on Windows: it has no such
    modes, and the user's profile folder, where the home lives, is private by its ACLs."""
    if not IS_WINDOWS:
        os.fchmod(fd, mode)
