"""The embedded Postgres: the embedded-postgres wheel's binaries run a cluster under the home's `pg/` for a
machine without a system Postgres. The `pg`-marked tests start a REAL cluster in the test home and stop it in
`finally` — a leaked postmaster is a failure of the test, not of the machine."""
import subprocess
from pathlib import Path
import pytest
from slopymemory import embedded_pg, provision
from slopymemory.store import Store
from slopymemory import platform_ops


@pytest.fixture
def unix_socket(monkeypatch):
    """The unix-socket branch (Linux's), on any system: these tests are about its DSN and its checks."""
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", False)


def _postmasters_for(pgdata: Path) -> list[str]:
    out = subprocess.run(["pgrep", "-af", str(pgdata)], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if "bin/postgres" in l]


@pytest.mark.pg
def test_embedded_server_starts_once_survives_reentry_and_provisions_pgvector(tmp_home):
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    assert not epg.is_running() and epg.database_size("x") is None      # down: None, and no start as a side effect
    assert not (tmp_home / "pg").exists()
    try:
        epg.ensure_running()
        assert epg.is_running()
        assert (tmp_home / "pg" / "postmaster.pid").exists()
        assert (tmp_home / "pg" / ".s.PGSQL.5432").is_socket()          # the socket lives IN the data dir
        epg.ensure_running()                                             # idempotent: no second start
        assert epg.has_pgvector()
        assert epg.can_provision()
        epg.create_database("slopymem_epg_test")
        assert epg.database_exists("slopymem_epg_test")
        assert epg.database_size("slopymem_epg_test") > 0
        d = epg.describe()
        assert "vector" in d and "running" in d and str(tmp_home / "pg") in d
        # The product: the DSN a store's server is given reaches the database, and pgvector is installed in it.
        import psycopg
        with psycopg.connect(embedded_pg.uri(tmp_home / "pg", "slopymem_epg_test")) as c:
            assert c.execute("select extversion from pg_extension where extname = 'vector'").fetchone() is not None
            assert c.execute("show listen_addresses").fetchone() == ("",)    # no TCP port, ever
        epg.drop_database("slopymem_epg_test")
        assert not epg.database_exists("slopymem_epg_test")
        with pytest.raises(ValueError, match="unsafe database name"):
            epg.database_exists("bad'name")
    finally:
        # the leak guard runs, and is asserted, before anything else that could mask it: if the body above
        # raised partway through, a leaked postmaster must be the reported failure, not hidden behind a
        # "stopped is False" from whatever assertion happens to run first.
        stopped = epg.stop()
        leaked = _postmasters_for(tmp_home / "pg")
    assert leaked == []
    assert stopped is True
    assert not epg.is_running()
    assert epg.stop() is False                                           # nothing running: False, not an error
    assert (tmp_home / "pg" / "PG_VERSION").exists()                     # the data survives a stop


@pytest.mark.pg
def test_stop_stops_a_postmaster_that_is_up_but_not_answering(tmp_home, monkeypatch):
    """stop()'s predicate must be "a postmaster process exists", never "it answers" (`is_running()`) — the one
    state a stop matters most (`ensure_running`'s own "started but does not answer" branch, a connect timeout
    under load, a cluster in recovery) is exactly the one the answer predicate reads as down, leaving the
    postmaster running forever if stop() were gated on it."""
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    try:
        epg.ensure_running()
        assert epg.is_running()
        monkeypatch.setattr(epg, "is_running", lambda: False)    # simulate: alive, socket doesn't answer
        try:
            assert epg.stop() is True
            assert not (tmp_home / "pg" / "postmaster.pid").exists()
        finally:
            monkeypatch.undo()    # restore the real predicate before the outer cleanup runs, pass or fail
    finally:
        epg.stop()                                                # idempotent if the assert above already stopped it
    assert _postmasters_for(tmp_home / "pg") == []


def test_stop_on_a_directory_that_is_not_a_cluster_is_nothing_to_stop(tmp_path, monkeypatch):
    """No PG_VERSION, no postmaster: stop() answers False without asking pg_ctl — whose `status` on a missing data
    dir exits 4 and would otherwise surface as a refusal on top of whatever refused first (the install's check
    stopping a cluster that a long socket path kept it from ever creating)."""
    monkeypatch.setattr(embedded_pg.subprocess, "run", lambda *a, **k: pytest.fail("pg_ctl was run"))
    assert embedded_pg.EmbeddedPostgres(tmp_path / "absent").stop() is False
    (tmp_path / "empty").mkdir()
    assert embedded_pg.EmbeddedPostgres(tmp_path / "empty").stop() is False


def test_ensure_running_refuses_a_socket_path_too_long_for_unix_sockets_without_starting(tmp_path, unix_socket):
    deep = tmp_path / ("d" * 120)
    with pytest.raises(provision.InitRefused) as e:
        embedded_pg.EmbeddedPostgres(deep / "pg").ensure_running()
    assert "SLOPYMEM_HOME" in str(e.value) and "SETUP.md#postgres" in str(e.value)
    assert not (deep / "pg").exists()


def test_uri_is_the_unix_socket_dsn_of_the_data_dir(tmp_path, unix_socket):
    pgdata = tmp_path / "pg"
    host = str(pgdata).replace("\\", "\\\\")                                  # libpq: a backslash is escaped
    assert embedded_pg.uri(pgdata, "e_memory") == f"host='{host}' port=5432 user=postgres dbname='e_memory'"
    assert embedded_pg.uri(pgdata, "e_memory").startswith(embedded_pg.uri_prefix(pgdata))
    assert not embedded_pg.uri(tmp_path / "other", "e_memory").startswith(embedded_pg.uri_prefix(pgdata))


def test_uri_quotes_a_host_value_with_a_space_or_an_apostrophe(tmp_path, unix_socket):
    """SLOPYMEM_HOME is user-set; an unquoted keyword DSN breaks obscurely on such a path (libpq: 'missing "="
    after ...'). The value is wrapped in single quotes with `\\` and `'` backslash-escaped, per libpq syntax."""
    from psycopg.conninfo import conninfo_to_dict
    pgdata = tmp_path / "a b's" / "pg"
    dsn = embedded_pg.uri(pgdata, "e_memory")
    assert conninfo_to_dict(dsn) == {"host": str(pgdata), "port": "5432", "user": "postgres", "dbname": "e_memory"}


def test_a_store_on_embedded_postgres_gets_the_embedded_uri(tmp_home):
    st = Store(name="e", dialect="coding", port=8790, database="e_memory", postgres="embedded")
    assert st.server_env()["DATABASE_URL"].startswith(embedded_pg.uri_prefix(tmp_home / "pg"))
    assert st.server_env()["DATABASE_URL"] == embedded_pg.uri(tmp_home / "pg", "e_memory")
    sys_store = Store(name="s", dialect="coding", port=8791, database="s_memory", postgres="system")
    assert sys_store.server_env()["DATABASE_URL"] == "postgresql:///s_memory"


def test_availability_is_the_wheels_binaries_and_its_pgvector(monkeypatch):
    assert embedded_pg.unavailable_reason() is None and embedded_pg.available()      # this venv has the wheel
    monkeypatch.setattr(embedded_pg, "BIN", None)
    monkeypatch.setattr(embedded_pg, "IMPORT_ERROR", ImportError("No module named 'embedded_postgres'"))
    reason = embedded_pg.unavailable_reason()
    assert not embedded_pg.available() and "embedded_postgres" in reason and "install" in reason
    with pytest.raises(provision.InitRefused, match="SETUP.md#postgres"):
        embedded_pg.EmbeddedPostgres(Path("/nonexistent/pg")).ensure_running()


def test_has_pgvector_and_describe_answer_without_a_running_server(tmp_home):
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    assert epg.has_pgvector() is True                # the wheel ships the extension: no server needed to know
    assert epg.can_provision() is True
    d = epg.describe()
    assert "not running" in d and "PostgreSQL" in d and str(tmp_home / "pg") in d


class NoPg:                       # a system Postgres that cannot provision
    def can_provision(self): return False
    def describe(self): return "no system Postgres"


class Pg:
    def can_provision(self): return True


class Broken:                     # psql missing or the server down: the check itself refuses
    def can_provision(self): raise provision.InitRefused("psql not found — install the PostgreSQL client tools — see SETUP.md#postgres")


def test_init_on_a_machine_without_system_postgres_offers_embedded(tmp_home):
    choice = provision.choose_backend(system=NoPg(), embedded_available=True, requested=None)
    assert choice.backend == "embedded"
    assert "system Postgres" in choice.note and "SETUP.md#postgres" in choice.note


def test_choose_backend_prefers_an_existing_embedded_data_dir_then_a_working_system_postgres(tmp_home):
    assert provision.choose_backend(Pg(), True, None) == ("system", None)
    (tmp_home / "pg").mkdir(parents=True)
    assert provision.choose_backend(Pg(), True, None) == ("embedded", None)       # the user already chose it
    c = provision.choose_backend(Pg(), False, None)                               # ...but the wheel is gone: a new
    assert c.backend == "system"                                                  # store lands on the OTHER
    assert "embedded data dir" in c.note and str(tmp_home / "pg") in c.note       # backend than its siblings —
    assert "SETUP.md#postgres" in c.note                                          # that must never be silent


def test_choose_backend_carries_the_system_failure_as_the_note(tmp_home):
    c = provision.choose_backend(Broken(), True, None)
    assert c.backend == "embedded" and "psql not found" in c.note


def test_choose_backend_honours_the_request_or_refuses_with_the_hint(tmp_home):
    assert provision.choose_backend(NoPg(), True, "embedded") == ("embedded", None)
    with pytest.raises(provision.InitRefused, match="slopymem_template"):
        provision.choose_backend(NoPg(), True, "system")
    with pytest.raises(provision.InitRefused, match="psql not found"):
        provision.choose_backend(Broken(), True, "system")
    with pytest.raises(provision.InitRefused, match="SETUP.md#postgres"):
        provision.choose_backend(Pg(), False, "embedded")
    with pytest.raises(provision.InitRefused, match="system | embedded"):
        provision.choose_backend(Pg(), True, "sqlite")


def test_choose_backend_refuses_when_neither_can_naming_both(tmp_home):
    with pytest.raises(provision.InitRefused) as e:
        provision.choose_backend(Broken(), False, None)
    assert "psql not found" in str(e.value) and "embedded" in str(e.value) and "SETUP.md#postgres" in str(e.value)
    with pytest.raises(provision.InitRefused, match="slopymem_template"):
        provision.choose_backend(NoPg(), False, None)


@pytest.mark.pg
def test_a_database_whose_name_starts_with_a_digit_is_created_and_dropped(tmp_home):
    """A folder named `3D` gets the store `3d` and the database `3d_memory` — unquoted, `create database 3d_memory`
    is a syntax error, and memory_init failed on it."""
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    try:
        epg.ensure_running()
        epg.create_database("3d_memory")
        assert epg.database_exists("3d_memory") and epg.vector_installed("3d_memory")
        import psycopg
        with psycopg.connect(embedded_pg.uri(tmp_home / "pg", "3d_memory")) as c:
            assert c.execute("select current_database()").fetchone() == ("3d_memory",)
        epg.drop_database("3d_memory")
        assert not epg.database_exists("3d_memory")
    finally:
        stopped = epg.stop()
        leaked = _postmasters_for(tmp_home / "pg")
    assert leaked == [] and stopped is True



@pytest.mark.pg
def test_a_real_dump_of_an_embedded_database_is_a_file_pg_restore_lists(tmp_home):
    from slopymemory import backups
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    st = Store(name="bk", dialect="coding", port=8799, database="bk_memory", postgres="embedded")
    st.save()
    try:
        epg.ensure_running()
        epg.create_database("bk_memory")
        import psycopg
        with psycopg.connect(embedded_pg.uri(tmp_home / "pg", "bk_memory"), autocommit=True) as c:
            c.execute("create table notes (id int, body text)")
            c.execute("insert into notes values (1, 'kept')")
        out = backups.dump(st)
        assert out.parent == tmp_home / "backups" / "bk" and out.name.startswith("unknown-") and out.stat().st_size > 0
        listing = subprocess.run([str(Path(embedded_pg.BIN) / "pg_restore"), "-l", str(out)],
                                 capture_output=True, text=True, check=True).stdout
        assert "notes" in listing
    finally:
        epg.stop()
    assert _postmasters_for(tmp_home / "pg") == []


# --- loopback TCP with a password: the Windows way (a unix socket there cannot be bound under a non-ASCII path) ------
# These run on Linux too, with the TCP branch switched on: the same cluster, the same pg_hba, the same passfile.

import socket
import psycopg
from psycopg.conninfo import conninfo_to_dict
import slopymemory.store as store_mod
from portable import mode_is


@pytest.fixture
def tcp(monkeypatch, tmp_path):
    """The TCP branch, and no outside libpq setting that could stand in for the passfile."""
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", True)
    for name in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PGPASSFILE", str(tmp_path / "no-such-passfile"))


def _password(home: Path) -> str:
    line = (home / "pg-password").read_text(encoding="utf-8").strip()
    host, port, database, user, password = line.split(":")
    assert (host, port, database, user) == ("127.0.0.1", "*", "*", "postgres")
    return password


def test_uri_quotes_a_data_dir_with_space_and_non_ascii(monkeypatch):
    pgdata = Path("C:/Users/Åsa Öberg/.slopymemory/pg")
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", False)
    assert conninfo_to_dict(embedded_pg.uri(pgdata, "e_memory")) == {
        "host": str(pgdata), "port": "5432", "user": "postgres", "dbname": "e_memory"}
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", True)
    monkeypatch.setattr(embedded_pg, "_port", lambda pgdata: 8899)
    assert conninfo_to_dict(embedded_pg.uri(pgdata, "e_memory")) == {
        "host": "127.0.0.1", "port": "8899", "passfile": str(pgdata.with_name("pg-password")), "password": "",
        "user": "postgres", "dbname": "e_memory"}


def test_the_tcp_port_comes_from_the_store_range_is_recorded_and_store_ports_avoid_it(tmp_home, tcp, monkeypatch, tmp_path):
    monkeypatch.setattr(store_mod, "_bound", lambda p: p == 8899)              # another program holds the top one
    Store(name="a", dialect="coding", port=8898, database="a_memory", postgres="embedded").save()
    pgdata = tmp_home / "pg"
    assert embedded_pg._port(pgdata) == 8897                                    # from the top, past stores and the taken
    assert (tmp_home / "pg-port").read_text(encoding="utf-8").strip() == "8897"
    monkeypatch.setattr(store_mod, "_bound", lambda p: False)
    assert embedded_pg._port(pgdata) == 8897                                    # recorded: never re-picked
    assert store_mod.reserved_ports() == {8897}
    (tmp_home / "pg-port").write_text("8780\n", encoding="utf-8")
    from test_provision import FakePostgres
    repo = tmp_path / "proj"; repo.mkdir()
    plan = provision.plan_init(repo, None, "coding", FakePostgres(), backend="embedded")
    assert plan.store.port == 8781                                              # a new store skips the Postgres port


def test_no_tcp_port_is_recorded_on_the_unix_socket(tmp_home, unix_socket):
    assert embedded_pg.uri(tmp_home / "pg", "x").startswith("host=")
    assert not (tmp_home / "pg-port").exists() and store_mod.reserved_ports() == set()


def test_a_tcp_port_taken_by_another_program_is_named_before_anything_is_created(tmp_home, tcp, free_port):
    tmp_home.mkdir(parents=True, exist_ok=True)
    (tmp_home / "pg-port").write_text(f"{free_port}\n", encoding="utf-8")
    with socket.socket() as other:
        other.bind(("127.0.0.1", free_port)); other.listen()
        with pytest.raises(provision.InitRefused) as e:
            embedded_pg.EmbeddedPostgres(tmp_home / "pg").ensure_running()
    msg = str(e.value)
    assert f"port {free_port}" in msg and "another program" in msg and str(tmp_home / "pg-port") in msg
    assert "SETUP.md#postgres" in msg
    assert not (tmp_home / "pg").exists()


def test_a_tool_s_output_goes_to_a_file_not_a_pipe_and_is_read_as_utf8(tmp_path, monkeypatch):
    """On Windows the postmaster that `pg_ctl start` leaves running inherits pg_ctl's stdout and stderr: with pipes
    the caller waits for an end of file that never comes (measured). Its output is read as UTF-8, not the code page."""
    seen = {}

    def run(args, **kw):
        seen.update(kw)
        assert kw.get("stdout") not in (None, subprocess.PIPE) and kw.get("stderr") not in (None, subprocess.PIPE)
        assert not kw.get("capture_output") and not kw.get("text")
        kw["stderr"].write("could not bind: Åsa\n".encode("utf-8"))
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(embedded_pg.subprocess, "run", run)
    with pytest.raises(provision.InitRefused) as e:
        embedded_pg.EmbeddedPostgres(tmp_path / "pg")._run("pg_ctl", ["start"], timeout=5)
    assert "pg_ctl: could not bind: Åsa" in str(e.value) and seen


@pytest.mark.pg
def test_windows_pg_hba_allows_only_loopback_with_password(tmp_home, tcp, free_port, monkeypatch):
    tmp_home.mkdir(parents=True, exist_ok=True)
    (tmp_home / "pg-port").write_text(f"{free_port}\n", encoding="utf-8")
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    try:
        epg.ensure_running()
        rules = [l.split() for l in (tmp_home / "pg" / "pg_hba.conf").read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.lstrip().startswith("#")]
        assert rules == [["host", "all", "postgres", "127.0.0.1/32", "scram-sha-256"]]
        with psycopg.connect(epg.uri(), connect_timeout=5) as c:
            assert c.execute("show listen_addresses").fetchone() == ("127.0.0.1",)
            assert c.execute("show port").fetchone() == (str(free_port),)
            assert c.execute("show password_encryption").fetchone() == ("scram-sha-256",)
        bare = f"host=127.0.0.1 port={free_port} user=postgres dbname=postgres connect_timeout=5"
        with pytest.raises(psycopg.OperationalError) as e:
            psycopg.connect(bare)
        assert "no password supplied" in str(e.value)
        monkeypatch.setenv("PGPASSWORD", "wrong")
        with pytest.raises(psycopg.OperationalError) as e:
            psycopg.connect(bare)
        assert "password authentication failed" in str(e.value)
        with psycopg.connect(epg.uri(), connect_timeout=5):                 # a PGPASSWORD does not shadow the passfile
            pass
        assert epg.stop() is True and not epg.is_running()
        epg.ensure_running()                                                 # a restart: the recorded port again
        assert (tmp_home / "pg-port").read_text(encoding="utf-8").strip() == str(free_port)
        assert epg.is_running()
    finally:
        epg.stop()
        leaked = _postmasters_for(tmp_home / "pg")
    assert leaked == []


@pytest.mark.pg
def test_password_never_appears_in_the_command_line(tmp_home, tcp, free_port, monkeypatch):
    tmp_home.mkdir(parents=True, exist_ok=True)
    (tmp_home / "pg-port").write_text(f"{free_port}\n", encoding="utf-8")
    calls = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def run(args, *a, **kw):
        calls.append((list(map(str, args)), dict(kw.get("env") or {})))
        return real_run(args, *a, **kw)

    class Popen(real_popen):
        def __init__(self, args, *a, **kw):
            calls.append((list(map(str, args)), dict(kw.get("env") or {})))
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    try:
        epg.ensure_running()
        epg.create_database("pw_test_memory")
        password = _password(tmp_home)
        assert len(password) >= 40
        st = Store(name="pw_test", dialect="coding", port=8790, database="pw_test_memory", postgres="embedded")
        seen_by_others = [" ".join(args) + " " + " ".join(f"{k}={v}" for k, v in env.items()) for args, env in calls]
        seen_by_others += [epg.uri(), epg.describe(), *st.server_env().values(), (tmp_home / "pg" / "log").read_text(errors="replace")]
        seen_by_others += [platform_ops.cmdline(int((tmp_home / "pg" / "postmaster.pid").read_text().split()[0]))]
        assert calls and not any(password in s for s in seen_by_others)
        assert any("--pwfile=" in a for args, _ in calls for a in args)        # initdb got it from a file …
        assert not [p for p in tmp_home.iterdir() if p.name not in ("pg", "pg.lock", "pg-port", "pg-password", "stores")]
        assert mode_is(tmp_home / "pg-password", 0o600)                         # … removed after; the passfile is owner-only
        with psycopg.connect(st.server_env()["DATABASE_URL"], connect_timeout=5) as c:
            assert c.execute("select extversion from pg_extension where extname = 'vector'").fetchone()
    finally:
        epg.stop()


@pytest.mark.pg
def test_on_tcp_the_backup_and_the_doctor_connect_with_the_passfile(tmp_home, tcp, free_port):
    from slopymemory import backups, checks
    tmp_home.mkdir(parents=True, exist_ok=True)
    (tmp_home / "pg-port").write_text(f"{free_port}\n", encoding="utf-8")
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    st = Store(name="bk", dialect="coding", port=8799, database="bk_memory", postgres="embedded")
    st.save()
    try:
        epg.ensure_running()
        epg.create_database("bk_memory")
        with psycopg.connect(st.server_env()["DATABASE_URL"], autocommit=True) as c:
            c.execute("create table notes (id int, body text)")
        out = backups.dump(st)                                               # pg_dump -d <the DSN with the passfile>
        assert out.stat().st_size > 0
        failures: list[str] = []
        assert checks._embedded_part(tmp_home / "pg", [st], failures).startswith("embedded: running") and failures == []
    finally:
        epg.stop()
    assert _postmasters_for(tmp_home / "pg") == []


def test_every_connection_on_tcp_carries_the_password_read_from_the_passfile(tmp_home, tcp, monkeypatch):
    """Not left to libpq's own passfile reading, which on Windows loses a non-ASCII path: the server, the CLI, the
    doctor and the cluster's own checks pass the password in memory; pg_dump gets the passfile by a relative name."""
    from slopymemory import backups, checks, cli
    from agent_memory.mcp import server as substrate
    tmp_home.mkdir(parents=True, exist_ok=True)
    (tmp_home / "pg-port").write_text("8899\n", encoding="utf-8")
    (tmp_home / "pg-password").write_text("127.0.0.1:*:*:postgres:pw-xyz\n", encoding="utf-8")
    st = Store(name="w", dialect="coding", port=8790, database="w_memory", postgres="embedded")
    dsn = st.server_env()["DATABASE_URL"]
    seen = []

    def connect(conninfo, **kw):
        seen.append((conninfo, kw.get("password")))
        raise psycopg.OperationalError("stand-in: no server")

    monkeypatch.setattr(psycopg, "connect", connect)
    import dataclasses
    monkeypatch.setattr(substrate, "settings", dataclasses.replace(substrate.settings, database_url=dsn))
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    (tmp_home / "pg").mkdir(); (tmp_home / "pg" / "PG_VERSION").write_text("18\n")
    assert epg.is_running() is False
    with pytest.raises(psycopg.OperationalError):
        cli.read_memories(st)
    assert checks._postgres_version(st) is None
    with pytest.raises(psycopg.OperationalError):
        substrate._connect()
    monkeypatch.setattr(epg, "ensure_running", lambda: None)
    with pytest.raises(provision.InitRefused):
        epg.database_exists("w_memory")
    assert len(seen) == 5 and all(pw == "pw-xyz" for _, pw in seen), seen
    runs = []
    monkeypatch.setattr(backups, "_binary", lambda store: "pg_dump")
    with pytest.raises(backups.BackupFailed):
        backups.dump(st, run=lambda args, **kw: (runs.append((args, kw)), subprocess.CompletedProcess(args, 1, "", "x"))[1])
    (args, kw), = runs
    assert conninfo_to_dict(args[args.index("-d") + 1])["passfile"] == "pg-password" and kw["cwd"] == tmp_home
    assert not any("pw-xyz" in str(a) for a in args) and "pw-xyz" not in str(kw.get("env"))


def test_the_home_is_restricted_to_its_owner_before_the_password_is_written(tmp_home, tcp, monkeypatch):
    """Windows: a home outside the profile may let other local users read new folders; the restriction (an
    owner-only DACL its children inherit) comes before any secret exists. A stale initdb password file goes first."""
    tmp_home.mkdir(parents=True, exist_ok=True)
    (tmp_home / "pg-password.initdb").write_text("stale\n")
    order = []
    monkeypatch.setattr(platform_ops, "restrict_to_owner",
                        lambda folder: order.append(("restrict", folder, (tmp_home / "pg-password").exists())))
    monkeypatch.setattr(embedded_pg.EmbeddedPostgres, "_run",
                        lambda self, tool, args, timeout: order.append(("run", tool)) or self.pgdata.mkdir() or "")
    embedded_pg.EmbeddedPostgres(tmp_home / "pg")._initdb()
    assert order[0] == ("restrict", tmp_home, False) and order[1] == ("run", "initdb")
    assert not (tmp_home / "pg-password.initdb").exists()


def test_a_home_that_cannot_be_restricted_refuses_the_cluster_naming_why(tmp_home, tcp, monkeypatch):
    def refuse(folder): raise OSError(f"cannot restrict {folder} to its owner: icacls exited 5: Access is denied.")
    monkeypatch.setattr(platform_ops, "restrict_to_owner", refuse)
    with pytest.raises(provision.InitRefused) as e:
        embedded_pg.EmbeddedPostgres(tmp_home / "pg")._initdb()
    assert "Access is denied." in str(e.value) and "SETUP.md#postgres" in str(e.value)
    assert not (tmp_home / "pg-password").exists()


@pytest.fixture
def short_bin(monkeypatch, tmp_path):
    """Windows' view of a wheel installed under a non-ASCII profile: the programs' folder has an ASCII short (8.3)
    path, which every Postgres program must be started by (PostgreSQL bug #16926: initdb puts its own install
    path into a COPY the UTF-8 database refuses when that path is not ASCII)."""
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    long = tmp_path / "Åsa" / "bin"
    long.mkdir(parents=True)
    for t in (*embedded_pg._TOOLS, "pg_dump"):
        (long / platform_ops.exe(t)).write_text("")
    monkeypatch.setattr(embedded_pg, "BIN", long)
    monkeypatch.setattr(embedded_pg, "_vector_control", lambda: long)          # exists: the wheel is complete
    short = Path("C:/SLOPYT~1/ASA~1/bin")
    monkeypatch.setattr(platform_ops, "short_path", lambda p: short if Path(p) == long else Path(p))
    return long, short


def test_every_postgres_program_is_started_by_the_short_path_of_its_folder(tmp_home, tcp, short_bin, monkeypatch):
    long, short = short_bin
    ran = []

    def run(args, **kw):
        ran.append(args[0])
        assert kw.get("window") == "none"                                        # no console window flashes (Windows)
        return subprocess.CompletedProcess(args, 3, b"", b"")                    # pg_ctl status: not running
    monkeypatch.setattr(platform_ops, "no_window_kwargs", lambda: {"window": "none"})
    monkeypatch.setattr(embedded_pg.subprocess, "run", run)
    monkeypatch.setattr(platform_ops, "restrict_to_owner", lambda folder: None)
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    with pytest.raises(provision.InitRefused):
        epg._initdb()                                    # rc 3 is a failure for initdb: the call is what is checked
    assert epg._process_exists() is False
    with pytest.raises(provision.InitRefused):
        epg._run("pg_ctl", ["start"], timeout=5)
    epg.describe()
    from slopymemory import backups
    st = type("S", (), {"postgres": "embedded"})()
    ran.append(backups._binary(st))
    assert ran and all(str(Path(a).parent) == str(short) for a in ran), ran
    assert {Path(a).stem for a in ran} >= {"initdb", "pg_ctl", "postgres", "pg_dump"}


def test_initdb_is_refused_naming_the_fix_when_the_short_path_is_not_ascii(tmp_home, tcp, short_bin, monkeypatch):
    long, _ = short_bin
    monkeypatch.setattr(platform_ops, "short_path", lambda p: Path(p))          # no 8.3 names on that volume
    monkeypatch.setattr(embedded_pg.subprocess, "run", lambda *a, **k: pytest.fail("a Postgres program was run"))
    monkeypatch.setattr(platform_ops, "restrict_to_owner", lambda folder: None)
    with pytest.raises(provision.InitRefused) as e:
        embedded_pg.EmbeddedPostgres(tmp_home / "pg")._initdb()
    msg = str(e.value)
    assert "SLOPYMEM_HOME" in msg and "ASCII" in msg and "#16926" in msg and str(long) in msg
    assert not (tmp_home / "pg-password").exists()                             # refused before anything is made


def test_pg_ctl_start_runs_outside_the_session_by_the_home_s_postgres_task(tmp_home, monkeypatch):
    """Windows starts `pg_ctl start` through the home's Scheduled Task (platform_ops.run_outside_session), so the
    postmaster it leaves running is not in the session's job; its failure still carries pg_ctl's own words."""
    seen = []

    def run_outside(home, purpose, args, *, timeout, note_log):
        seen.append((home, purpose, args, timeout, note_log))
        return 1, b"", "could not bind: Åsa\n".encode("utf-8")

    monkeypatch.setattr(platform_ops, "run_outside_session", run_outside)
    monkeypatch.setattr(embedded_pg, "_port", lambda pgdata: 8899)
    epg = embedded_pg.EmbeddedPostgres(tmp_home / "pg")
    if embedded_pg.unavailable_reason() is not None:
        pytest.skip("the embedded Postgres wheel is not installed")
    with pytest.raises(provision.InitRefused) as e:
        epg._start()
    (home, purpose, args, timeout, note_log), = seen
    assert home == tmp_home and purpose == "postgres" and note_log == epg.log_file()
    assert args[0] == embedded_pg.program("pg_ctl") and args[-1] == "start"
    assert timeout == embedded_pg.START_TIMEOUT_S + 30
    assert "pg_ctl: could not bind: Åsa" in str(e.value)
