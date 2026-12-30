"""The store's server as a process: probe it, start it detached from the harness session (it must
outlive the session), wait for it under a start lock (two launchers → one server), stop it on request.
The server binds its port only after the embedder is loaded, so "answers HTTP" means "ready"."""
from __future__ import annotations
import contextlib
import http.client
import os
import signal                                   # `os` and `signal`: tests reach SIGTERM and kill through us
import subprocess
import time
from . import backups, paths, platform_ops, updates
from .embedded_pg import EmbeddedPostgres
from .provision import InitRefused
from .store import Store

SERVER_MODULE = "agent_memory.mcp.server"
# Measured cold start on the development machine: 11.1 s to the first HTTP answer,
# dominated by the embedder load. Deadline = 3× that, floored at 60 s, so a slow disk or a first
# model fetch does not read as a failure.
DEADLINE_S = 60.0
FOREIGN_S = 3.0          # a port held by a program that is not this store's server is waited for no longer than this
VERSION_ENV = "SLOPYMEM_SERVER_VERSION"        # in a server's environment: the version that started it (0.7.0 and older: none)


class ServerNotUp(RuntimeError):
    """The store's server is not answering; the message names the store, the diagnosis and the anchor."""


def _timed_out(store: Store, seconds: float) -> ServerNotUp:
    return ServerNotUp(f"store {store.name}: no server answering on port {store.port} after {seconds:.0f}s; "
                       f"log: {store.log_file()} — see SETUP.md#servers")


def _died(store: Store, returncode: int) -> ServerNotUp:
    return ServerNotUp(f"store {store.name}: server exited with code {returncode} before it answered — "
                       f"last log lines: {log_tail(store)} — log: {store.log_file()} — see SETUP.md#servers")


def _silent(store: Store, seconds: float) -> ServerNotUp:
    pid = None
    with contextlib.suppress(RuntimeError):         # no `ss`: said without the pid
        pid = pid_on_port(store.port)
    who = "a program" if pid is None else f"a server (pid {pid})" if _owns(pid, store) else f"another program (pid {pid})"
    return ServerNotUp(f"store {store.name}: {who} holds port {store.port} but does not answer after {seconds:.0f}s; nothing "
                       f"was started; log: {store.log_file()} — see SETUP.md#servers")


def log_tail(store: Store, lines: int = 5) -> str:
    """The last lines of the store's log, or why they could not be read — never an exception."""
    try:
        tail = store.log_file().read_text(errors="replace", encoding="utf-8").splitlines()[-lines:]
    except OSError as e:
        return f"(log unreadable: {e})"
    return " | ".join(l.strip() for l in tail) or "(log empty)"


def probe(port: int, timeout: float = 0.5) -> bool:
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        c.request("GET", "/mcp")
        c.getresponse()
        return True
    except (OSError, http.client.HTTPException):    # refused, timed out, or answered with something not HTTP
        return False
    finally:
        try:
            c.close()
        except Exception:
            pass


def server_command(store: Store) -> list[str]:
    return [str(paths.venv_python()), "-m", SERVER_MODULE]


# The servers this process started, by pid. The handle is KEPT for the life of this process: the child is
# detached on purpose (it outlives us), and a Popen dropped while its child runs is a
# ResourceWarning that says exactly that — holding it is the honest way to have no warning.
_spawned: dict[int, subprocess.Popen] = {}


def spawn_detached(store: Store):
    """Start the server detached from us and RETURN its handle (a Popen; on Windows the store's Scheduled Task's
    `TaskStarted`, see `platform_ops.popen_outside_session`): the caller polls it, so a server that dies at once is
    reported at once, with its exit code."""
    store.log_file().parent.mkdir(parents=True, exist_ok=True)
    store.path().mkdir(parents=True, exist_ok=True)
    env = {**os.environ, **store.server_env(), VERSION_ENV: updates.installed()}
    p = platform_ops.popen_outside_session(paths.home(), f"store-{store.name}", server_command(store), env=env,
                                           cwd=store.path(), log=store.log_file(), ready_port=store.port,
                                           wait_s=DEADLINE_S, keep_env=(*store.server_env(), VERSION_ENV))
    if isinstance(p, subprocess.Popen):
        _spawned[p.pid] = p
    return p


def _check_record(store: Store) -> None:
    """The record says the installed version may have touched the data last. When the server on the port was started by
    another version, that one goes on writing: the record is removed, or the next start would make no backup. Never
    raises: a stop must go on, and a start's own error must be the one told."""
    try:
        version = updates.installed()
        if backups.recorded(store) != version:      # the next start backs up as it is
            return
        pid = pid_on_port(store.port)
        if pid is None or not _owns(pid, store):
            return
        env = platform_ops.environ(pid)             # inherited, so also right for a venv's child interpreter on Windows
        if f"{VERSION_ENV}={version} " in env or env.startswith("(unreadable"):
            return
        said = f"port {store.port} is served by pid {pid}, started by another version, or by 0.7.0's launcher: "
        try:
            backups.forget(store)
            said += "the record of the version is removed, the next start backs the database up first"
        except OSError as e:
            said += f"the record of the version could not be removed, so the next start may make no backup: {e}"
    except Exception as e:
        said = f"which version serves port {store.port} was not checked: {type(e).__name__}: {e}"
    platform_ops.note_start(store.log_file(), said)


def ensure_up(store: Store, deadline_s: float = DEADLINE_S) -> None:
    if probe(store.port):
        _check_record(store)
        return
    store.path().mkdir(parents=True, exist_ok=True)
    with platform_ops.locked(store.lock_file()):     # the second caller waits here while the first starts
        t0 = time.monotonic()
        while not probe(store.port):
            if not platform_ops.port_taken(store.port):
                break
            # A server that is up but slow (a suspend, swap, load). One started beside it would change the data under it.
            waited = time.monotonic() - t0
            if waited >= deadline_s or waited >= FOREIGN_S and _foreign(store):
                raise _silent(store, waited)
            time.sleep(0.25)
        else:
            _check_record(store)
            return
        if store.postgres == "embedded":              # the server's database must be answering before the server is
            try:
                EmbeddedPostgres(paths.embedded_pg_dir()).ensure_running()
            except InitRefused as e:                  # names the tool's reason and #postgres; the store is added here
                raise ServerNotUp(f"store {store.name}: {e}") from e
        # Backed up and recorded before the server runs, not once it answers: from its start on it may change the
        # data, also when this process is killed or gives up before then.
        try:
            backups.before_start(store)
        except backups.BackupFailed as e:
            raise ServerNotUp(f"store {store.name}: not started on {updates.installed()} — the backup failed: {e} "
                              f"— see SETUP.md#update") from e
        except backups.NotRecorded as e:
            raise ServerNotUp(f"store {store.name}: not started — the version about to run could not be recorded: {e} "
                              f"— see SETUP.md#update") from e
        p = spawn_detached(store)
        t0 = time.monotonic()
        try:
            while time.monotonic() - t0 < deadline_s:
                if probe(store.port):
                    return
                if p.poll() is not None:
                    raise _died(store, p.returncode)
                time.sleep(0.25)
            raise _timed_out(store, deadline_s)
        finally:
            _check_record(store)                      # another server may have taken the port meanwhile


def pid_on_port(port: int) -> int | None:
    """The pid listening on the port (`platform_ops.port_owner`)."""
    return platform_ops.port_owner(port)


def _owns(pid: int, store: Store) -> bool:
    """Is the process on the store's port the store's server? Its command names the server module, or its
    environment carries the port this store gave it (every server spawned here does; so do the test fakes)."""
    return (SERVER_MODULE in platform_ops.cmdline(pid)
            or f"AM_MCP_PORT={store.port} " in platform_ops.environ(pid))


def _foreign(store: Store) -> bool:
    """Whether the port is known to be held by a program that is not this store's server. False when it cannot be told."""
    try:
        pid = pid_on_port(store.port)
    except RuntimeError:                            # no `ss`
        return False
    if pid is None or platform_ops.cmdline(pid).startswith("(unreadable") or platform_ops.environ(pid).startswith("(unreadable"):
        return False
    return not _owns(pid, store)


def stop(store: Store, wait_s: float = 10.0) -> bool:
    """Stop the store's server (SIGTERM; Windows: ended at once) and wait for the port to close. False when nothing was running. Raises
    RuntimeError (with the anchor) when the port is held by something that is not this store's server, or
    when the server is still listening after `wait_s`."""
    pid = pid_on_port(store.port)
    if pid is None:
        if probe(store.port):
            raise RuntimeError(f"store {store.name}: port {store.port} answers but no owning process found "
                               f"(a process of another user?) — see SETUP.md#servers")
        return False
    if not _owns(pid, store):
        if platform_ops.ended(pid) and not probe(store.port):       # it ended between the two looks
            return False
        raise RuntimeError(f"store {store.name}: port {store.port} is held by pid {pid}, which is not this store's "
                           f"server (command: {platform_ops.cmdline(pid).strip()[:120]}); not signalled — see SETUP.md#servers")
    _check_record(store)            # an older server may have come up after a newer one's start had failed
    platform_ops.stop_process(pid)
    t0 = time.monotonic()
    while time.monotonic() - t0 < wait_s:
        if not probe(store.port):
            return True
        time.sleep(0.2)
    # Not False: False means "nothing was running", and `remove` would go on to drop the database under
    # a server that is still serving it.
    raise RuntimeError(f"store {store.name}: server pid {pid} did not exit within {wait_s:g} s of being asked to stop; "
                       f"still listening on port {store.port} — see SETUP.md#servers")
