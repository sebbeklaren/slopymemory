"""The embedded Postgres: the `embedded-postgres` wheel ships PostgreSQL 18 with pgvector as binaries; this
module runs ONE cluster from them under `paths.embedded_pg_dir()` for a machine without a system Postgres.

- Started on demand (`ensure_running`, before a store server whose `postgres = "embedded"`) with `pg_ctl`, which
  daemonizes the postmaster: on Linux it outlives the launcher and the session that started it, exactly as the
  store servers do. On Windows, under the MCP SDK's client, it was measured ending with the session that started
  it (the cluster then recovers at its next start; committed saves survive): there `pg_ctl start` is run by the
  home's Scheduled Task (`platform_ops.run_outside_session`), as the store servers are. Stopped only on request
  (`stop`).
- Linux: no TCP port, ever: the server listens on a unix socket IN the data directory (which initdb makes 0700, so
  only the owner reaches it) — nothing to collide with a system Postgres. The socket file name still carries a port
  number, so it is pinned (a PGPORT in the environment would otherwise rename the socket under us). The cluster's
  superuser is `postgres` with trust authentication on that socket.
- Windows (`platform_ops.PG_OVER_TCP`; that socket cannot be bound under a non-ASCII path): 127.0.0.1 only, on a
  port from the stores' range recorded in `<home>/pg-port`; `pg_hba.conf` allows nothing but `postgres` from
  127.0.0.1 with scram-sha-256; the password is generated at initdb and kept in `<home>/pg-password` (pgpass
  format), named as `passfile` in the DSN and read from it in Python (`platform_ops.pg_password`) — never on a
  command line, in an environment or a log. Owner-only: before it is written the home gets a DACL granting its
  user alone, inherited by everything in it (`platform_ops.restrict_to_owner`); on Linux the file is mode 0600.
- The DSN a store's server gets says how to connect (`uri`); everything that connects (the server, the doctor,
  pg_dump, the CLI) takes it from there.
- The wheel's Python layer (`get_server`) is NOT used: it picks the socket directory itself (the runtime dir when
  the data path is long) and its command wrappers drop the tools' stderr. The binaries are driven directly, and
  every failure is an `InitRefused` carrying the tool's own reason and the anchor, as with `SystemPostgres`.
"""
from __future__ import annotations
import secrets
import subprocess
import tempfile
from pathlib import Path
import psycopg
from . import paths, platform_ops
from .provision import InitRefused, ident
from .store import measure

try:
    from embedded_postgres._commands import POSTGRES_BIN_PATH as BIN      # the wheel's own record of where its binaries are
    IMPORT_ERROR: ImportError | None = None
except ImportError as e:                # a venv built without the wheel: everything else keeps working; `available()` says why
    BIN = None
    IMPORT_ERROR = e

ROLE = "postgres"
PORT = 5432                             # names the socket file (.s.PGSQL.5432); no TCP listener is opened (Linux)
SOCKET_PATH_MAX = 107                   # sun_path on Linux (macOS allows 104; postgres refuses beyond its own limit anyway)
START_TIMEOUT_S = 60                    # pg_ctl -w waits this long for "ready"; the subprocess gets a margin on top
_TOOLS = ("initdb", "pg_ctl", "postgres")
# On TCP: the only rule. No unix socket, no ::1, no replication, never trust.
PG_HBA = "# slopymemory: postgres from 127.0.0.1 with its password, nothing else\nhost all postgres 127.0.0.1/32 scram-sha-256\n"

# libpq keyword quoting — safe for a data dir with a space or an apostrophe (SLOPYMEM_HOME is user-set)
_quote = platform_ops.conninfo_quote


def port_file(pgdata: Path) -> Path:
    """On TCP: the cluster's port, picked once and kept (a store server's DSN carries it)."""
    return Path(pgdata).with_name("pg-port")


def passfile(pgdata: Path) -> Path:
    """On TCP: the superuser's password, as one pgpass line (`host:port:database:user:password`)."""
    return Path(pgdata).with_name("pg-password")


def _lock_file(pgdata: Path) -> Path:
    return Path(pgdata).with_name(Path(pgdata).name + ".lock")    # beside, not inside: initdb wants an empty dir


def recorded_port(pgdata: Path) -> int | None:
    try:
        return int(port_file(pgdata).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _port(pgdata: Path) -> int:
    """The port: on the socket, the one that names its file; on TCP, the recorded one — picked on first use from the
    stores' range (from its top, past every store's port and any port in use), under the cluster's lock so two
    callers agree. Never called while that lock is held by this process when nothing is recorded yet."""
    if not platform_ops.PG_OVER_TCP:
        return PORT
    if (port := recorded_port(pgdata)) is not None:
        return port
    lock = _lock_file(pgdata)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with platform_ops.locked(lock):
        if (port := recorded_port(pgdata)) is not None:
            return port
        from .store import all_stores, allocate_port          # here: store imports this module lazily too
        port = allocate_port({o.port for o in all_stores()}, from_top=True)
        paths.write_atomic(port_file(pgdata), f"{port}\n")
        return port


def uri_prefix(pgdata: Path) -> str:
    """Everything but the database name — a store's DATABASE_URL on this cluster starts with it."""
    _, where = platform_ops.pg_listen_args(Path(pgdata), _port(pgdata), passfile(pgdata))
    return f"{where} user={ROLE} dbname="


def uri(pgdata: Path, database: str) -> str:
    """The libpq conninfo (keyword form, which psycopg takes as is) for one database on the embedded cluster."""
    return uri_prefix(pgdata) + _quote(database)


def unavailable_reason() -> str | None:
    """None when the wheel can serve: its binaries and its pgvector are there. Otherwise, what is missing."""
    if BIN is None:
        return f"the embedded-postgres wheel is not importable in this venv ({IMPORT_ERROR}) — re-run the install"
    missing = [t for t in _TOOLS if not (BIN / platform_ops.exe(t)).exists()]
    if missing:
        return f"the embedded-postgres wheel lacks {', '.join(missing)} under {BIN} — re-run the install"
    if not _vector_control().exists():
        return f"the embedded-postgres wheel ships no pgvector ({_vector_control()} missing) — re-run the install"
    return None


def program(tool: str) -> str:
    """How a Postgres program of the wheel is started: by the short (8.3) path of its folder on Windows. PostgreSQL
    finds its share and lib folders from its own path, and initdb puts that path into a COPY the UTF-8 database
    refuses when it is not ASCII (PostgreSQL bug #16926), as under a profile named with a letter like Å."""
    return str(platform_ops.short_path(BIN) / platform_ops.exe(tool))


def non_ascii_reason() -> str | None:
    """Why initdb cannot run from where the wheel lies: its programs' path, even in its short form, is not ASCII."""
    if not platform_ops.IS_WINDOWS or BIN is None or str(platform_ops.short_path(BIN)).isascii():
        return None
    return (f"the embedded Postgres cannot be set up from {BIN}: that path has a letter outside ASCII and Windows "
            f"keeps no short (8.3) name for it, and {platform_ops.INITDB_NON_ASCII} "
            f"— {platform_ops.ASCII_HOME} and run the install again — see SETUP.md#postgres")


def available() -> bool:
    return unavailable_reason() is None


def _vector_control() -> Path:
    return BIN.parent / "share" / "extension" / "vector.control"


class EmbeddedPostgres:
    """The `provision.Postgres` protocol over the embedded cluster at `pgdata`, plus its lifecycle."""

    def __init__(self, pgdata: Path) -> None:
        self.pgdata = Path(pgdata)
        self.last_answer = ""

    def socket_file(self) -> Path:
        return self.pgdata / f".s.PGSQL.{PORT}"

    def log_file(self) -> Path:
        return self.pgdata / "log"

    def uri(self, database: str = "postgres") -> str:
        return uri(self.pgdata, database)

    def _where(self) -> str:
        """Where it answers, for a message."""
        if platform_ops.PG_OVER_TCP:
            return f"127.0.0.1:{recorded_port(self.pgdata)}"
        return str(self.socket_file())

    # -- lifecycle ------------------------------------------------------------------------------------------

    def _run(self, tool: str, args: list[str], timeout: float, outside: bool = False) -> str:
        """Run one of the wheel's binaries; a failure carries the tool's OWN reason (its stderr) and the anchor,
        never `returned non-zero exit status N`.
        Its output goes to files, not pipes: on Windows the postmaster `pg_ctl start` leaves running inherits them, and
        a pipe would never reach its end (measured). Read as UTF-8, whatever the console's code page.
        `outside`: what it leaves running must outlive the session (`pg_ctl start`): on Windows it is run through the
        home's Scheduled Task (`platform_ops.run_outside_session`)."""
        if (reason := unavailable_reason()) is not None:
            raise InitRefused(f"{reason} — see SETUP.md#postgres")
        try:
            if outside:
                code, out, err = platform_ops.run_outside_session(self.pgdata.parent, "postgres", [program(tool), *args],
                                                                  timeout=timeout, note_log=self.log_file())
                stdout, stderr = _decode(out), _decode(err)
            else:
                with tempfile.TemporaryFile() as o, tempfile.TemporaryFile() as e:
                    code = subprocess.run([program(tool), *args], stdin=subprocess.DEVNULL,
                                          stdout=o, stderr=e, timeout=timeout,
                                          **platform_ops.no_window_kwargs()).returncode
                    stdout, stderr = _text(o), _text(e)
        except subprocess.TimeoutExpired as e:
            raise InitRefused(f"{tool} did not finish within {timeout:g} s — log: {self.log_file()} — see SETUP.md#postgres") from e
        if code != 0:
            reason = stderr.strip() or stdout.strip() or f"exited with code {code}"
            raise InitRefused(f"{tool}: {reason} — log: {self.log_file()} — see SETUP.md#postgres")
        return stdout

    def is_running(self) -> bool:
        """Does the cluster answer on its socket? The product test, as `server.probe` is for a store server: a
        stale postmaster.pid after a crash or a reboot reads as down, which it is. Nothing is tried where nothing can
        answer yet (no socket file; on TCP, no recorded port or no password), so asking never sets anything up."""
        if platform_ops.PG_OVER_TCP:
            if recorded_port(self.pgdata) is None or not passfile(self.pgdata).exists():
                return False
        elif not self.socket_file().exists():
            return False
        try:
            with psycopg.connect(self.uri(), connect_timeout=5, **platform_ops.pg_password(self.uri())):
                return True
        except psycopg.OperationalError as e:
            self.last_answer = str(e).strip()                  # for "started but does not answer"
            return False

    def _refuse_long_socket_path(self) -> None:
        if platform_ops.PG_OVER_TCP:                                       # no socket
            return
        n = len(str(self.socket_file()).encode())
        if n > SOCKET_PATH_MAX:
            raise InitRefused(f"the embedded Postgres socket path {self.socket_file()} is {n} bytes; unix sockets allow "
                              f"{SOCKET_PATH_MAX} — set SLOPYMEM_HOME to a shorter path — see SETUP.md#postgres")

    def _initdb(self) -> None:
        # Socket: trust auth, only this socket, in a 0700 dir. TCP: a new password, given to initdb in a file of its
        # own (removed after) and kept as the passfile; then pg_hba.conf is replaced by the one loopback rule.
        # UTF-8 with the builtin C.UTF-8 locale: the same on every machine, independent of the environment's LANG.
        # English server messages: the log is read by agents.
        if (why := non_ascii_reason()) is not None:     # before anything is made
            raise InitRefused(why)
        common = ["-D", str(self.pgdata), "-U", ROLE]
        rest = ["--encoding=UTF8", "--locale-provider=builtin", "--builtin-locale=C.UTF-8", "--lc-messages=C",
                "--no-instructions"]
        if not platform_ops.PG_OVER_TCP:
            self._run("initdb", [*common, "--auth=trust", *rest], timeout=120)
            return
        home = self.pgdata.parent
        try:                                            # before any secret exists: what is made in it inherits this
            platform_ops.restrict_to_owner(home)
        except OSError as e:
            raise InitRefused(f"embedded Postgres: {e} — see SETUP.md#postgres") from e
        pwfile = self.pgdata.with_name("pg-password.initdb")
        pwfile.unlink(missing_ok=True)                  # a killed initdb's
        password = secrets.token_urlsafe(32)
        paths.write_atomic_with_mode(passfile(self.pgdata), f"127.0.0.1:*:*:{ROLE}:{password}\n", 0o600)
        paths.write_atomic_with_mode(pwfile, f"{password}\n", 0o600)
        try:
            self._run("initdb", [*common, "--auth=scram-sha-256", f"--pwfile={pwfile}", *rest], timeout=120)
        finally:
            pwfile.unlink(missing_ok=True)
        (self.pgdata / "pg_hba.conf").write_text(PG_HBA, encoding="utf-8", newline="\n")

    def _refuse_a_taken_port(self, port: int) -> None:
        """On TCP, before anything is created or started: the recorded port answering while no postmaster of ours
        runs is another program's, and Postgres would only say "could not bind" in its log."""
        from .store import _bound
        if not _bound(port):
            return
        if (self.pgdata / "PG_VERSION").exists() and self._process_exists():
            return                                              # ours, up but not answering: pg_ctl says so
        owner = ""
        try:
            if (pid := platform_ops.port_owner(port)) is not None:
                owner = f" (pid {pid}: {platform_ops.cmdline(pid).strip()})"
        except Exception:                                       # naming the owner is a courtesy, not the check
            pass
        raise InitRefused(f"the embedded Postgres port {port} (recorded in {port_file(self.pgdata)}) is taken by "
                          f"another program{owner} — stop that program, or delete {port_file(self.pgdata)} to have "
                          f"a free port picked — see SETUP.md#postgres")

    def _start(self) -> None:
        # The listener's options from platform_ops (see pg_listen_args); -l: the server's own output goes to the
        # log, so pg_ctl's output closes when it exits (without -l it would hang us).
        options, _ = platform_ops.pg_listen_args(self.pgdata, _port(self.pgdata), passfile(self.pgdata))
        self._run("pg_ctl", ["-D", str(self.pgdata), "-w", "-t", str(START_TIMEOUT_S), "-o", options,
                             "-l", str(self.log_file()), "start"], timeout=START_TIMEOUT_S + 30, outside=True)

    def ensure_running(self) -> None:
        """Start the cluster if it is not answering — initdb first when the data dir is not a cluster yet. Two
        callers (two launchers starting two embedded stores) serialize on a lock beside the data dir; the second
        finds the cluster up and returns."""
        if self.is_running():
            return
        if (reason := unavailable_reason()) is not None:                   # before anything is created on disk
            raise InitRefused(f"{reason} — see SETUP.md#postgres")
        self._refuse_long_socket_path()
        port = _port(self.pgdata)                     # TCP: recorded, or picked now (it takes the lock below itself)
        lock = _lock_file(self.pgdata)
        lock.parent.mkdir(parents=True, exist_ok=True)
        with platform_ops.locked(lock):
            if self.is_running():
                return
            if platform_ops.PG_OVER_TCP:
                self._refuse_a_taken_port(port)
            if not (self.pgdata / "PG_VERSION").exists():
                self._initdb()
            self._start()
            if not self.is_running():
                raise InitRefused(f"the embedded Postgres started but does not answer on {self._where()}"
                                  f"{': ' + self.last_answer if self.last_answer else ''} — "
                                  f"log: {self.log_file()} — see SETUP.md#postgres")

    def _process_exists(self) -> bool:
        """Whether a postmaster process exists for this data dir — `stop()`'s own predicate, deliberately NOT
        `is_running()`: a postmaster that is up but not answering on its socket (`ensure_running`'s own "started
        but does not answer" branch, a connect timeout under load, a cluster mid-recovery) is exactly the state a
        stop matters most, and the answer predicate reads it as already down. `pg_ctl status` (read-only, no
        connection): rc 0 running, rc 3 not running. Anything else (rc 4: no data dir; or an unexpected code) is
        surfaced, never silently read as "not running"."""
        if (reason := unavailable_reason()) is not None:
            raise InitRefused(f"{reason} — see SETUP.md#postgres")
        result = subprocess.run([program("pg_ctl"), "-D", str(self.pgdata), "status"],
                                capture_output=True, stdin=subprocess.DEVNULL, timeout=30,      # starts nothing: pipes are safe
                                **platform_ops.no_window_kwargs())
        if result.returncode == 0:
            return True
        if result.returncode == 3:
            return False
        reason = _decode(result.stderr).strip() or _decode(result.stdout).strip() or f"pg_ctl status exited {result.returncode}"
        raise InitRefused(f"pg_ctl status: {reason} — log: {self.log_file()} — see SETUP.md#postgres")

    def stop(self, wait_s: float = 30.0) -> bool:
        """Clean shutdown (fast mode: open connections are closed). The predicate is "a postmaster process
        exists" (`_process_exists`), never "it answers" (`is_running`) — gating on the answer predicate would
        leave an alive-but-unreachable postmaster running forever, the one case a stop matters most. False when
        nothing was running — including a data dir that is not a cluster (no PG_VERSION: never initialised, or
        initdb cut short): no postmaster can run there, and `pg_ctl status` on it would refuse (rc 4) instead."""
        if not (self.pgdata / "PG_VERSION").exists() or not self._process_exists():
            return False
        self._run("pg_ctl", ["-D", str(self.pgdata), "-w", "-t", str(int(wait_s)), "-m", "fast", "stop"], timeout=wait_s + 30)
        return True

    # -- the Postgres protocol --------------------------------------------------------------------------------

    def _connect(self, database: str = "postgres") -> psycopg.Connection:
        """A connection to the cluster, starting it when it is down: every protocol method is about to act."""
        self.ensure_running()
        try:
            return psycopg.connect(self.uri(database), autocommit=True, connect_timeout=10,
                                   **platform_ops.pg_password(self.uri(database)))
        except psycopg.OperationalError as e:
            raise InitRefused(f"embedded Postgres: {str(e).strip()} — log: {self.log_file()} — see SETUP.md#postgres") from e

    def _exec(self, sql: str, database: str = "postgres", fetch: bool = False) -> tuple | None:
        try:
            with self._connect(database) as c:
                cur = c.execute(sql)
                return cur.fetchone() if fetch else None
        except psycopg.Error as e:
            raise InitRefused(f"embedded Postgres: {str(e).strip()} — log: {self.log_file()} — see SETUP.md#postgres") from e

    def _one(self, sql: str, database: str = "postgres") -> tuple | None:
        return self._exec(sql, database, fetch=True)

    def database_exists(self, name: str) -> bool:
        name = ident(name)
        return self._one(f"select 1 from pg_database where datname = '{name}'") == (1,)

    def create_database(self, name: str) -> None:
        name = ident(name)
        self._exec(f'create database "{name}"')       # quoted: a name may start with a digit (a folder named 3D)
        self._exec("create extension if not exists vector", database=name)

    def drop_database(self, name: str) -> None:
        name = ident(name)
        self._exec(f'drop database "{name}"')

    def vector_installed(self, name: str) -> bool:
        """Is the vector extension installed IN this database (not merely shipped by the wheel)?"""
        name = ident(name)
        return self._one("select 1 from pg_extension where extname = 'vector'", database=name) == (1,)

    def database_size(self, name: str) -> int | None:
        """pg_database_size in bytes; None when the cluster is down (the caller says so — a size is never worth a
        start) or cannot answer."""
        name = ident(name)
        if not self.is_running():
            return None
        try:
            row = self._one(f"select pg_database_size('{name}')")
            return int(row[0]) if row else None
        except (InitRefused, ValueError, TypeError):
            return None

    def has_pgvector(self) -> bool:
        """Asked of the server when it is up; when it is down, the wheel's own extension files are the answer
        (`pg_available_extensions` reads exactly those) — the doctor never starts the cluster to find out."""
        if self.is_running():
            return self._one("select 1 from pg_available_extensions where name = 'vector'") == (1,)
        return unavailable_reason() is None

    def can_provision(self) -> bool:
        """Static: the wheel's binaries and its pgvector. Starting the cluster is `create_database`'s job, where a
        failure is named at the point of doing."""
        return available()

    def data_size(self) -> int:
        return measure([self.pgdata])

    def describe(self) -> str:
        if (reason := unavailable_reason()) is not None:
            return f"embedded Postgres: unavailable — {reason}"
        version = _decode(subprocess.run([program("postgres"), "--version"], capture_output=True,
                                         stdin=subprocess.DEVNULL, **platform_ops.no_window_kwargs()).stdout).strip() or "PostgreSQL (version unknown)"
        version = version.replace("postgres (PostgreSQL)", "PostgreSQL")
        if self.is_running():
            row = self._one("select default_version from pg_available_extensions where name = 'vector'")
            state = f"running; pgvector {row[0] if row else 'MISSING'}"
        else:
            state = "not running (starts with the first embedded store's server); pgvector available"
        return f"embedded {version} under {self.pgdata} — {state}; data {self.data_size() / 2**20:.0f} MB"


def _decode(data: bytes | None) -> str:
    """A tool's output: UTF-8 (the tools are told `--lc-messages=C`; a path may hold any letter), never the code page."""
    return (data or b"").decode("utf-8", errors="replace")


def _text(f) -> str:
    f.seek(0)
    return _decode(f.read())
