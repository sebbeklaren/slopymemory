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
from pathlib import Path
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


EXIT_STORE_BUSY = 75     # agent_memory.mcp.server's, not imported (that loads all of the server): another server has the store


class ServerNotUp(RuntimeError):
    """The store's server is not answering; the message names the store, the diagnosis and the anchor."""


class NotOurs(RuntimeError):
    """The store's port is held by something that is not this store's server; nobody was signalled."""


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


def _still_loading(store: Store, seconds: float, pid: int | None) -> ServerNotUp:
    who = f"its server (pid {pid})" if pid else f"a server that holds {store.server_lock()}"
    return ServerNotUp(f"store {store.name}: {who} is still starting or ending after {seconds:.0f}s; nothing was started beside it; "
                       f"log: {store.log_file()} — see SETUP.md#servers")


def _removed(store: Store) -> ServerNotUp:
    return ServerNotUp(f"store {store.name} no longer exists; nothing was started — see SETUP.md#registry")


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


def _check_record(store: Store, pid: int | None = None) -> None:
    """The record says the installed version may have touched the data last. When the server on the port (or `pid`, one
    of the store's that is not on it) was started by another version, that one goes on writing: the record is removed, or the next start would make no backup. Never
    raises: a stop must go on, and a start's own error must be the one told."""
    try:
        version = updates.installed()
        if backups.recorded(store) != version:      # the next start backs up as it is
            return
        if pid is None:
            pid = pid_on_port(store.port)
            if pid is None or not _owns(pid, store):
                return
        env = platform_ops.environ(pid)             # inherited, so also right for a venv's child interpreter on Windows
        if f"{VERSION_ENV}={version} " in env or env.startswith("(unreadable"):
            return
        said = f"this store's server, pid {pid}, was started by another version, or by 0.7.0's launcher: "
        try:
            backups.forget(store)
            said += "the record of the version is removed, the next start backs the database up first"
        except OSError as e:
            said += f"the record of the version could not be removed, so the next start may make no backup: {e}"
    except Exception as e:
        said = f"which version serves port {store.port} was not checked: {type(e).__name__}: {e}"
    platform_ops.note_start(store.log_file(), said)


def _put_back(store: Store, before: str | None) -> None:
    """The server just started ended without touching the store: the record says again what it said before."""
    try:
        if not before:                               # none, or an empty file: not known
            backups.forget(store)
        elif backups.recorded(store) != before:
            backups.mark(store, before)
    except (OSError, backups.NotRecorded) as e:
        said = f"the record of the version could not be put back to {before or 'none'}: {e}"
        try:
            backups.forget(store)                    # not known: the next start backs up
        except OSError:
            said += "; the next start may make no backup"
        platform_ops.note_start(store.log_file(), said)


def _start(store: Store):
    """Start the store's server, its database up, its data backed up and the version recorded first."""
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
    return spawn_detached(store)


def _comes_up(store: Store, p, until: float, deadline_s: float) -> bool:
    """Wait for the server just started. False when it ended because another one has the store."""
    while True:                                      # at least one look, however late the start
        if probe(store.port):
            return True
        if p.poll() is not None:
            if p.returncode == EXIT_STORE_BUSY:
                return False
            raise _died(store, p.returncode)
        if time.monotonic() >= until:
            raise _timed_out(store, deadline_s)
        time.sleep(0.25)


def _refuse_anothers(store: Store) -> int | None:
    """The port answers: the pid of the store's server, None when whose it is cannot be told (another OS user, no `ss`),
    which is said and taken for ours. ServerNotUp when it is known not to be: a session would read and write there."""
    pid, ours = port_holder(store)
    if ours is None:
        platform_ops.note_start(store.log_file(), f"which process answers on port {store.port} cannot be told; it is taken for "
                                                  f"this store's server")
        return None
    if ours:
        return pid
    folder = _state_folder(pid)
    raise ServerNotUp(f"store {store.name}: port {store.port} is served by pid {pid}, which is not this store's server (command: "
                      f"{platform_ops.cmdline(pid).strip()[:120]}" + (f"; its store's folder: {folder}" if folder else "") +
                      f"); this session was not connected to it. `slopymem doctor` shows the ports; end that process, or give "
                      f"this store another port in its store.toml — see SETUP.md#servers")


def ensure_up(store: Store, deadline_s: float = DEADLINE_S) -> None:
    """The store's own server answers on its port when this returns. One look at who owns the port each time."""
    if probe(store.port):
        _check_record(store, _refuse_anothers(store))
        return
    if not Store.exists(store.name):                 # before the lock: its file would make the folder again
        raise _removed(store)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(platform_ops.locked(store.lock_file()))      # the second caller waits here while the first starts
        except FileNotFoundError:                    # its folder went between the two lines
            raise _removed(store) from None
        if not Store.exists(store.name):             # removed while we waited
            raise _removed(store)
        t0, started = time.monotonic(), False
        while not probe(store.port):
            waited = time.monotonic() - t0
            # One of its servers may be there without an answer: up but slow (a suspend, swap, load), still loading, or
            # stopped and not yet ended. One started beside it would change the data under it.
            if platform_ops.port_taken(store.port):
                if waited >= deadline_s or waited >= FOREIGN_S and port_holder(store)[1] is False:
                    raise _silent(store, waited)
            else:
                try:
                    busy, pid = loading(store)
                except OSError as e:
                    raise ServerNotUp(f"store {store.name}: not started — its lock file {store.server_lock()} cannot be "
                                      f"used: {e} — see SETUP.md#servers") from e
                if waited >= deadline_s and (busy or started):
                    raise _still_loading(store, waited, pid) if busy else _timed_out(store, waited)
                if not busy:
                    before, at, up = backups.recorded(store), time.monotonic(), None
                    p = _start(store)
                    # The wait is counted from the first server started here; making another ready is not waiting.
                    t0, started = t0 + time.monotonic() - at if started else time.monotonic(), True
                    try:
                        if up := _comes_up(store, p, t0 + deadline_s, deadline_s):
                            _refuse_anothers(store)
                            return
                    finally:
                        if up is not False:           # up, or an error: another server may have taken the port meanwhile
                            _check_record(store)
                    _put_back(store, before)
            time.sleep(0.25)
        _check_record(store, _refuse_anothers(store))


def pid_on_port(port: int) -> int | None:
    """The pid listening on the port (`platform_ops.port_owner`)."""
    return platform_ops.port_owner(port)


def _state_folder(pid: int) -> Path | None:
    """The state folder of the store the process serves, as that server resolves it; None when it cannot be told."""
    buffer = (platform_ops.env_vars(pid) or {}).get("AM_M3_BUFFER_PATH")
    if not buffer:
        return None
    path = Path(buffer)
    if not path.is_absolute():
        folder = platform_ops.working_folder(pid)
        if folder is None:
            return None
        path = folder / path
    return path.parent.resolve()


def _owns(pid: int, store: Store, command: str | None = None, env: str | None = None) -> bool:
    """Is the process on the store's port the store's server? Its command names the server module, or its
    environment carries the port this store gave it (every server spawned here does; so do the test fakes). Not when
    it serves another state folder: two homes can give their stores the same port. `command` and `env`: already read."""
    if not (SERVER_MODULE in (platform_ops.cmdline(pid) if command is None else command)
            or f"AM_MCP_PORT={store.port} " in (platform_ops.environ(pid) if env is None else env)):
        return False
    folder = _state_folder(pid)
    return folder is None or folder == store.server_lock().parent.resolve()


def _is_this_stores(pid: int, store: Store) -> bool:
    """Is the process a server of this very store? For a pid that does not come from the store's port, where `_owns`
    would take another store's server for ours: port and state folder must both be this store's. False when its
    environment cannot be read."""
    return ((platform_ops.env_vars(pid) or {}).get("AM_MCP_PORT") == str(store.port)
            and _state_folder(pid) == store.server_lock().parent.resolve())


def loading(store: Store) -> tuple[bool, int | None]:
    """Whether a server of the store is running (asked when none answers on the port: it is loading, or ending), and
    its pid when that is sure. The one that holds the store's lock: its pid is only what the lock file says, so it is
    told only when that process is this store's. Else one from before the lock, found by its command and environment.
    OSError when the lock file cannot be read."""
    held, text = platform_ops.lock_state(store.server_lock())
    if held:
        said = (text.split() or [""])[0]
        pid = int(said) if said.isdecimal() and len(said) <= 10 else None
        return True, pid if pid and _is_this_stores(pid, store) else None
    pids = platform_ops.pids_like(SERVER_MODULE)
    if pids is None:
        platform_ops.note_start(store.log_file(), "the process list cannot be read: an older server that is still starting "
                                                  "would not be seen")
        return False, None
    pid = next((p for p in pids if _is_this_stores(p, store)), None)
    return pid is not None, pid


def port_holder(store: Store) -> tuple[int | None, bool | None]:
    """Who holds the store's port, and whether that is the store's server; None for what cannot be told."""
    try:
        pid = pid_on_port(store.port)
    except (RuntimeError, OSError):                 # no `ss`; Windows: the lookup was refused
        return None, None
    if pid is None:
        return None, None
    # Read once each: it can end between two looks, and would then be called another's.
    command, env = platform_ops.cmdline(pid), platform_ops.environ(pid)
    if any(not said.strip() or said.startswith("(unreadable") for said in (command, env)):      # empty: it has just ended
        return pid, None
    return pid, _owns(pid, store, command, env)


def _has_ended(store: Store, pid: int) -> bool:
    """Whether the server that was asked to stop is gone, not only its port: until then it may write to the store. One
    another session has started since is not waited for."""
    if probe(store.port):
        return False
    if platform_ops._gone(pid):
        return True
    busy, now = loading(store)                       # an ended child of ours keeps its pid until it is waited for
    return not busy or now not in (None, pid)


def running(store: Store) -> bool:
    """Whether a server of the store answers, or is still loading (a stopped one that is ending counts too)."""
    if probe(store.port):
        return True
    try:
        return loading(store)[1] is not None
    except OSError:                                  # its lock file cannot be read: a start says so
        return False


def stop(store: Store, wait_s: float = 10.0) -> bool:
    """Stop the store's server (SIGTERM; Windows: ended at once), also one that is still loading, and wait for it to
    end. False when nothing was running. Raises RuntimeError (with the anchor) when the port, or the store's lock, is
    held by something that is not known to be this store's server, or when the server has not ended after `wait_s`."""
    t0 = time.monotonic()
    pid = pid_on_port(store.port)
    try:
        if pid is None:
            if probe(store.port):
                raise NotOurs(f"store {store.name}: port {store.port} answers but no owning process found "
                              f"(a process of another user?) — see SETUP.md#servers")
            busy, pid = loading(store)
            while busy and pid is None:              # it may be about to say who it is, or be ending
                if time.monotonic() - t0 >= wait_s:
                    said = (platform_ops.lock_state(store.server_lock())[1].split() or ["none"])[0]
                    raise RuntimeError(f"store {store.name}: a server holds {store.server_lock()}, but which process it is "
                                       f"cannot be told (the file names pid {said}, which is not known to be this store's server); "
                                       f"nothing was signalled — see SETUP.md#servers")
                time.sleep(0.2)
                busy, pid = loading(store)
            if not busy:
                return False
            _check_record(store, pid)
        elif not _owns(pid, store):
            if platform_ops.ended(pid) and not probe(store.port):       # it ended between the two looks
                return False
            raise NotOurs(f"store {store.name}: port {store.port} is held by pid {pid}, which is not this store's "
                          f"server (command: {platform_ops.cmdline(pid).strip()[:120]}); not signalled — see SETUP.md#servers")
        else:
            _check_record(store)        # an older server may have come up after a newer one's start had failed
        t0 = time.monotonic()
        with contextlib.suppress(ProcessLookupError):                   # it has just ended by itself
            platform_ops.stop_process(pid)
        while not _has_ended(store, pid):
            if time.monotonic() - t0 >= wait_s:
                # Not False: False means "nothing was running", and `remove` would go on to drop the database under
                # a server that is still using it.
                what = f"still listening on port {store.port}" if probe(store.port) else "it is still finishing"
                raise RuntimeError(f"store {store.name}: server pid {pid} did not exit within {wait_s:g} s of being asked "
                                   f"to stop; {what} — see SETUP.md#servers")
            time.sleep(0.2)
        return True
    except OSError as e:
        raise RuntimeError(f"store {store.name}: whether a server is running cannot be told, or it cannot be stopped "
                           f"(its lock file: {store.server_lock()}): {e} — see SETUP.md#servers") from e
