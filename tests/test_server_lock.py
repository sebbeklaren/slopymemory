"""One server per store: the server takes the store's lock before it touches anything, and a second one ends.

Real server processes and a real, throwaway database. The first server is held at one point of its start (or of a
save); the second must end without having changed a file or a table. A stub model and a stub fit, or the real ones."""
import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest

from agent_memory.mcp import server as store_server
from slopymemory import platform_ops, provision
from slopymemory.server import VERSION_ENV, probe

FAKES = str(Path(__file__).parent / "substrate")
SERVER = r'''
import os, time
from pathlib import Path
from agent_memory.mcp import handlers, server
from agent_memory.spaces import live_store_state as ls

here, point = Path(os.environ["HERE"]), os.environ.get("HOLD_AT")

def held_at(name, obj, attr, when=lambda *a: True):
    """Stop once before obj.attr runs, until the test lets go."""
    real = getattr(obj, attr)
    def f(*a, **k):
        if name == point and when(*a) and not (here / "reached").exists():
            (here / "reached").write_text("x")
            while not (here / "go").exists(): time.sleep(0.02)
        return real(*a, **k)
    setattr(obj, attr, f)

if os.environ.get("REAL_MODEL"):
    from agent_memory.spaces import coordinate_sources as fits
    fit = fits.fit_semantic
else:
    import tests_support_fakes as fits
    fit = fits.stub_fit
    server.NomicEmbedder = fits.Emb
real_model = server.NomicEmbedder
server.NomicEmbedder = lambda: (print("the model is loaded", flush=True), real_model())[1]
class Fit: run = staticmethod(fit)
held_at("fit", Fit, "run")
server.LiveStore = type("LiveStore", (ls.LiveStore,), {
    "__init__": lambda self, e: ls.LiveStore.__init__(self, e, fit_fn=lambda *a: Fit.run(*a))})
held_at("warmup", ls.LiveStore, "warmup")
held_at("drain", server, "_drain")
held_at("commit", ls.LiveStore, "_place", lambda *a: a[2].endswith("1"))          # in the transaction, the first memory in it
held_at("rename", ls.platform_ops, "replace_durably", lambda tmp, path: str(path).endswith("projector.pkl"))   # committed
held_at("clear", ls.LiveStore, "_wal_clear")                                       # committed, and the projector has its name
held_at("schema", server.m3, "apply_schema")      # inside _ensure_schema: the first half of the schema is there
held_at("save", handlers, "memory_save", lambda *a: a[3] == "the save in flight")      # not the drain's own saves
server.main()
'''


def _record(i):
    return {"memory_id": f"{i:032x}", "text": f"memory {i}: shelf {i} holds {i * 3} books", "session_key": "s",
            "scope": None, "now": "2026-01-01T00:00:00+00:00", "thread": None, "facets": None, "save_concepts": None,
            "supersedes": None, "files": None}


class World:
    """One store: its state folder, its environment, and the server processes started on it."""

    def __init__(self, tmp_path, port, url="postgresql://127.0.0.1:1/nothing", **env):
        self.here, self.state, self.port, self.url = tmp_path, tmp_path / "state", port, url
        self.lock, self.procs = self.state / "server.lock", []
        self.script = tmp_path / "stub_server.py"
        self.script.write_text(SERVER, encoding="utf-8")
        self.env = {**os.environ, "HERE": str(tmp_path), "DATABASE_URL": url, "AM_MCP_PORT": str(port),
                    "AM_M3_BUFFER_PATH": str(self.state / "m3_buffer.jsonl"), "AM_M3_BOOTSTRAP_N": "3",
                    "AM_M3_PROJECTOR_PATH": str(self.state / "projector.pkl"), "AM_M3_PROJECTOR_MODE": "bootstrap",
                    "AM_MCP_INVOCATION_LOG": str(self.state / "calls.jsonl"), VERSION_ENV: "9.9.9",
                    "PYTHONPATH": os.pathsep.join([FAKES, *filter(None, [os.environ.get("PYTHONPATH")])]), **env}

    def seed(self, buffered, held):
        """Saves waiting in the buffer file and in held/: enough for the next start to fit and place them all."""
        (self.state / "held").mkdir(parents=True)
        (self.state / "m3_buffer.jsonl").write_text(
            "".join(json.dumps(_record(i)) + "\n" for i in range(buffered)), encoding="utf-8")
        for i in range(buffered, buffered + held):
            (self.state / "held" / f"{i:020d}-{i:032x}.json").write_text(json.dumps(_record(i)), encoding="utf-8")
        self.ids = {f"{i:032x}" for i in range(buffered + held)}

    def start(self, hold_at=""):
        log = self.here / f"server{len(self.procs)}.log"
        with open(log, "w") as out:
            p = subprocess.Popen([sys.executable, str(self.script)], env={**self.env, "HOLD_AT": hold_at},
                                 cwd=self.here, stdout=out, stderr=subprocess.STDOUT)
        p.text = lambda: log.read_text(encoding="utf-8", errors="replace")
        self.procs.append(p)
        return p

    def until(self, what, server, timeout=60):
        t0 = time.monotonic()
        while not what():
            assert server.poll() is None, server.text()
            assert time.monotonic() - t0 < timeout, server.text()
            time.sleep(0.02)

    def snapshot(self):
        """Every file of the store but the lock, and the rows of every m3 table."""
        files = {str(p.relative_to(self.state)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in self.state.rglob("*") if p.is_file() and p != self.lock}
        with psycopg.connect(self.url, autocommit=True) as c:
            tables = [r[0] for r in c.execute("select tablename from pg_tables where schemaname = 'public'")]
            return files, {t: c.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables}

    def check_whole(self, extra=0):
        """What one server alone leaves: every memory once, one semantic node each, nothing waiting."""
        with psycopg.connect(self.url, autocommit=True) as c:
            rows = [r[0] for r in c.execute("select memory_id from m3_memory")]
            nodes = dict(c.execute("select n.source_ref, count(*) from m3_node n join m3_space s on s.id = n.space_id "
                                   "where s.name = 'semantic' and n.source_ref is not null group by 1").fetchall())
        assert len(rows) == len(self.ids) + extra and self.ids <= set(rows)
        assert nodes == dict.fromkeys(rows, 1)
        assert not list((self.state / "held").iterdir()) and not (self.state / "held-failed").exists()
        assert not (self.state / "m3_buffer.jsonl").exists() and not (self.state / "projector.pkl.new").exists()
        from agent_memory.spaces.coordinate_sources import load_projector
        assert load_projector(str(self.state / "projector.pkl")) is not None

    def end(self):
        for p in self.procs:                       # our own children only
            p.kill(); p.wait(10)


@pytest.fixture
def world(tmp_path, free_port):
    w = World(tmp_path, free_port)
    yield w
    w.end()


@pytest.fixture
def db_world(tmp_path, free_port, monkeypatch):
    pg = provision.SystemPostgres()
    if not pg.can_provision():
        pytest.skip("no slopymem_template and not a superuser — " + provision.TEMPLATE_HINT)
    monkeypatch.syspath_prepend(FAKES)             # the stub projector's class, to load what the server wrote
    name = f"slopymem_test_lock_{os.getpid()}_{free_port}"      # its own: a drop that fails is one error, not all that follow
    pg.create_database(name)
    url = os.environ.get("TEST_DATABASE_URL", "postgresql:///x_test").rsplit("/", 1)[0] + "/" + name
    w = World(tmp_path, free_port, url)
    yield w
    try:
        w.end()
    finally:
        # Not --force: it fails when autovacuum is in the database, which only a superuser may end. Without it Postgres ends
        # autovacuum itself, and waits 5 s for the connections of the servers killed above.
        subprocess.run(["dropdb", name], check=True)


def _busy(w, second, holder):
    """The second server ended with its own code, soon, and said who holds the store."""
    t0 = time.monotonic()
    assert second.wait(30) == store_server.EXIT_STORE_BUSY, second.text()
    assert time.monotonic() - t0 < store_server.LOCK_WAIT_S + 10
    assert "another server of this store is running or starting" in second.text()
    assert f"pid {platform_ops.lock_state(w.lock)[1].split()[0]}" in second.text()
    assert "the model is loaded" in holder.text() and "the model is loaded" not in second.text()
    assert holder.poll() is None


def _save(port, out):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                return await s.call_tool("memory_save", {"text": "the save in flight"}, read_timeout_seconds=90.0)
    out.append(json.loads(asyncio.run(go()).content[0].text))


def _second_server_changes_nothing(w, point, buffered, held):
    w.seed(buffered, held)
    first, out, call = w.start(hold_at=point), [], None
    if point == "save":                            # it is up and has drained; a save is on disk, not yet in the database
        w.until(lambda: probe(w.port), first)
        call = threading.Thread(target=_save, args=(w.port, out), daemon=True); call.start()
    w.until((w.here / "reached").exists, first)
    before = w.snapshot()
    assert before[0]
    _busy(w, w.start(), first)
    assert w.snapshot() == before
    (w.here / "go").write_text("x")
    w.until(lambda: probe(w.port), first)
    if call:
        call.join(60)
        assert out and out[0]["status"] == "saved", out
    w.check_whole(extra=len(out))


@pytest.mark.pg
@pytest.mark.linux_only
@pytest.mark.parametrize("point", ["warmup", "drain", "fit", "schema", "save"])
def test_a_second_server_ends_without_touching_the_store(db_world, point):
    _second_server_changes_nothing(db_world, point, 2, 2)


@pytest.mark.embed
@pytest.mark.pg
@pytest.mark.linux_only
@pytest.mark.parametrize("point", ["fit", "save"])
def test_a_second_server_ends_without_touching_the_store_with_the_real_model(db_world, point):
    db_world.env.update(REAL_MODEL="1", AM_M3_BOOTSTRAP_N="12")
    _second_server_changes_nothing(db_world, point, 11, 2)


@pytest.mark.pg
@pytest.mark.linux_only
def test_a_killed_holder_does_not_keep_the_next_server_from_the_store(db_world):
    w = db_world
    w.seed(2, 2)
    first = w.start(hold_at="fit")
    w.until((w.here / "reached").exists, first)
    first.send_signal(signal.SIGKILL); first.wait(10)
    second = w.start()
    w.until(lambda: probe(w.port), second)
    w.check_whole()


@pytest.mark.pg
@pytest.mark.linux_only
def test_a_buffered_text_with_a_line_break_that_json_does_not_escape_is_read_whole(db_world, monkeypatch):
    import dataclasses
    from datetime import datetime
    from agent_memory.spaces import live_store_state as ls
    w = db_world
    w.seed(0, 0)
    monkeypatch.setattr(ls, "settings", dataclasses.replace(ls.settings, m3_buffer_path=str(w.state / "m3_buffer.jsonl")))
    texts = {f"{i:032x}": f"first{c}second {i}" for i, c in enumerate(("\u2028", "\u2029", "\x85", "\r", "\r\n"))}
    for mid, text in texts.items():
        ls.LiveStore(None)._wal_append(mid, text, "s", None, datetime.fromisoformat(_record(0)["now"]))
    w.ids = set(texts)
    w.until(lambda: probe(w.port), w.start())
    w.check_whole()
    with psycopg.connect(w.url) as c:
        assert dict(c.execute("select memory_id, text from m3_memory").fetchall()) == texts


def _ended_at(w, point, how="kill"):
    """A start that ends at once at that point of its work."""
    (w.here / "reached").unlink(missing_ok=True)
    p = w.start(hold_at=point)
    w.until((w.here / "reached").exists, p)
    if how == "kill":
        p.kill()
    else:                                          # `slopymem stop` as Windows does it: no request, the process is ended
        from slopymemory import server as launcher
        from slopymemory.store import Store
        st = Store(name="s", dialect="coding", port=w.port, database="s", postgres="system",
                   env={"AM_M3_BUFFER_PATH": w.env["AM_M3_BUFFER_PATH"]})
        with pytest.MonkeyPatch.context() as m:
            m.setattr(platform_ops, "stop_process", lambda pid: os.kill(pid, signal.SIGKILL))
            assert launcher.stop(st) is True
    p.wait(10)


@pytest.mark.pg
@pytest.mark.linux_only
@pytest.mark.parametrize("how", ["kill", "stop"])
@pytest.mark.parametrize("point", ["commit", "rename", "clear"])
def test_a_server_ended_during_its_fit_leaves_a_store_that_starts_and_places_nothing_twice(db_world, point, how):
    w = db_world
    w.seed(4, 0)
    _ended_at(w, point, how)
    assert (w.state / "m3_buffer.jsonl").exists()
    p = w.start()
    w.until(lambda: probe(w.port), p)
    w.check_whole()
    assert p.text().count("the saves buffered before the first fit:") == 1, p.text()


@pytest.mark.embed
@pytest.mark.pg
@pytest.mark.linux_only
def test_after_a_kill_the_real_projector_is_found_not_fitted_again(db_world):
    w = db_world
    w.env.update(REAL_MODEL="1", AM_M3_BOOTSTRAP_N="12")
    w.seed(12, 0)
    _ended_at(w, "rename")
    fitted = (w.state / "projector.pkl.new").read_bytes()
    w.until(lambda: probe(w.port), w.start())
    w.check_whole()
    assert (w.state / "projector.pkl").read_bytes() == fitted


@pytest.mark.pg
@pytest.mark.linux_only
@pytest.mark.parametrize("points", [("rename", "rename"), ("rename", "clear"), ("rename", "clear", "clear")])
def test_a_server_ended_again_while_it_recovers_changes_nothing_of_that(db_world, points):
    w = db_world
    w.seed(4, 0)
    for point in points:
        _ended_at(w, point)
    w.until(lambda: probe(w.port), w.start())
    w.check_whole()


@pytest.mark.pg
@pytest.mark.linux_only
@pytest.mark.parametrize("point", ["commit", "clear"])
def test_a_server_ended_while_it_places_the_missing_ones_places_them_once(db_world, point):
    """The state two servers at once left: a store that is fitted, and a buffer with saves the database does not have."""
    w = db_world
    w.seed(3, 0)
    p = w.start()
    w.until(lambda: probe(w.port), p); p.kill(); p.wait(10)
    more = [_record(i) for i in (0x21, 0x22)]
    (w.state / "m3_buffer.jsonl").write_text("".join(json.dumps(r) + "\n" for r in more), encoding="utf-8")
    w.ids |= {r["memory_id"] for r in more}
    _ended_at(w, point)
    w.until(lambda: probe(w.port), w.start())
    w.check_whole()


@pytest.mark.pg
@pytest.mark.linux_only
def test_a_projector_beside_an_empty_database_ends_the_start_with_the_reason(db_world, monkeypatch):
    w = db_world
    w.seed(3, 1)
    from agent_memory.spaces.coordinate_sources import save_projector
    from tests_support_fakes import Proj
    save_projector(Proj(), str(w.state / "projector.pkl"))
    p = w.start()
    assert p.wait(60) == 1, p.text()
    last = p.text().splitlines()[-1]
    assert "another database" in last and "SETUP.md" in last and "Traceback" not in p.text()
    assert (w.state / "m3_buffer.jsonl").exists() and len(list((w.state / "held").glob("*.json"))) == 1
    assert json.loads((w.state / "db-status.json").read_text())["state"] == "refused"


def test_a_file_that_cannot_be_read_at_the_start_ends_it_with_one_plain_line(world):
    """On every system: a folder stands where the projector should be."""
    (world.state / "projector.pkl").mkdir(parents=True)
    p = world.start()
    assert p.wait(60) == 1, p.text()
    last = p.text().splitlines()[-1]
    assert "Traceback" not in p.text() and "projector.pkl" in last and "SETUP.md#held" in last
    status = json.loads((world.state / "db-status.json").read_text())
    assert status["state"] == "failing" and "projector.pkl" in status["error"]


HOLDER = """import sys, time
from pathlib import Path
from slopymemory import platform_ops
assert platform_ops.hold_for_life(Path(sys.argv[1]), sys.argv[2], 0)
print("held", flush=True); time.sleep(120)"""


def test_a_server_that_finds_the_lock_held_names_the_holder_and_loads_nothing(world):
    """No database and no model: this one runs on every system."""
    world.state.mkdir()
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(world.lock), "4321 0.0.1"],
                              stdout=subprocess.PIPE, text=True)
    world.procs.append(holder)
    assert holder.stdout.readline().strip() == "held"
    p = world.start()
    assert p.wait(60) == store_server.EXIT_STORE_BUSY, p.text()
    assert "another server of this store is running or starting (pid 4321); this one ends without touching the store" in p.text()
    assert [f.name for f in world.state.iterdir()] == ["server.lock"] and "the model is loaded" not in p.text()
    holder.stdout.close()


def test_a_running_server_writes_its_pid_and_version_in_the_lock(world):
    p = world.start()                              # the database does not answer: it starts all the same
    world.until(lambda: probe(world.port), p)
    held, text = platform_ops.lock_state(world.lock)
    assert held and text.split()[1:] == ["9.9.9"]
    assert text.split()[0] == str(platform_ops.port_owner(world.port))


def test_a_lock_file_that_cannot_be_opened_ends_the_server_with_its_name(world):
    world.lock.mkdir(parents=True)
    p = world.start()
    assert p.wait(60) == 1
    assert str(world.lock) in p.text() and "another server" not in p.text() and "Traceback" not in p.text()


def test_a_lock_file_whose_name_the_log_cannot_hold_still_ends_with_the_message(world):
    world.state = world.here / "Å\u0142"
    world.lock = world.state / "server.lock"; world.lock.mkdir(parents=True)
    world.env.update(AM_M3_BUFFER_PATH=str(world.state / "m3_buffer.jsonl"), PYTHONIOENCODING="ascii")
    p = world.start()
    assert p.wait(60) == 1
    assert "cannot be used" in p.text() and "\\u0142" in p.text() and "Traceback" not in p.text()


@pytest.mark.embed
@pytest.mark.linux_only
def test_a_start_after_one_whose_launcher_was_killed_uses_the_server_already_loading(tmp_home, free_port, fake_pg_dump):
    """A session closed one second into the load, and another opened: the real server, no database."""
    from slopymemory import server as launcher
    from slopymemory.store import Store
    st = Store(name="s", dialect="coding", port=free_port, database="s", postgres="system",
               env={"DATABASE_URL": "postgresql://127.0.0.1:1/nothing"}); st.save()
    code = ("import sys; from slopymemory import server; from slopymemory.store import Store; "
            "server.server_command = lambda st: [sys.executable, '-m', server.SERVER_MODULE]; "      # no venv in this home
            "server.ensure_up(Store.load('s'))")
    first = subprocess.Popen([sys.executable, "-c", code])
    try:
        for _ in range(400):
            if platform_ops.lock_state(st.server_lock())[0]: break
            time.sleep(0.05)
        time.sleep(1); assert not probe(st.port)
        first.kill(); first.wait(10)
        loading, pid = launcher.loading(st)
        assert loading and pid
        launcher.ensure_up(st)
        assert launcher.pid_on_port(st.port) == pid
        assert [p for p in platform_ops.pids_like(launcher.SERVER_MODULE) if launcher._is_this_stores(p, st)] == [pid]
    finally:
        first.kill(); first.wait(10)
        launcher.stop(st)                          # also one that is still loading and does not answer yet


@pytest.mark.pg
@pytest.mark.linux_only
@pytest.mark.parametrize("point", ["drain", "fit"])
def test_a_stop_during_the_work_of_a_start_lets_it_finish(db_world, point):
    """Ended between its database and its files, a store would refuse to start or have its memories placed twice."""
    from slopymemory import server as launcher
    from slopymemory.store import Store
    w = db_world
    w.seed(2, 2)
    p = w.start(hold_at=point)
    w.until((w.here / "reached").exists, p)
    st = Store(name="s", dialect="coding", port=w.port, database="s", postgres="system",
               env={"AM_M3_BUFFER_PATH": w.env["AM_M3_BUFFER_PATH"]})
    with pytest.raises(RuntimeError, match="still finishing"):
        launcher.stop(st, wait_s=1)
    assert p.poll() is None
    (w.here / "go").write_text("x")
    assert p.wait(30) == 0 and "Uvicorn running" not in p.text(), p.text()
    w.check_whole()


@pytest.mark.linux_only
def test_a_stop_before_that_work_ends_the_server_at_once(world):
    p = world.start(hold_at="warmup")
    world.until((world.here / "reached").exists, p)
    p.send_signal(signal.SIGTERM)
    assert p.wait(5) == -signal.SIGTERM


def test_a_stop_is_not_forgotten_when_the_work_it_waited_for_fails():
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as e:
        with store_server._finished_before_a_stop():
            signal.raise_signal(signal.SIGTERM)
            raise psycopg.OperationalError("the database went away")
    assert e.value.code == 0 and signal.getsignal(signal.SIGTERM) is before
