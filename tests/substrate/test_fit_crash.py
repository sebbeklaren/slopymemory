"""A server that ended between the commit of its fit and its files (a kill; on Windows every stop): the next start asks
the database which of the buffer's memories are there. One test per answer; tests/test_server_lock.py has the kills."""
import dataclasses
import json
from datetime import datetime, timezone

import psycopg
import pytest

import agent_memory.spaces.live_store_state as ls
from agent_memory import durability as du
from agent_memory.mcp import server
from agent_memory.spaces import coordinate_sources as cs
from agent_memory.spaces.live_store_state import LiveStore
from tests_support_fakes import Emb, srv, warm_store  # noqa: F401  (fixture)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class At:
    """A projector that places everything at one point: the coordinate tells which one placed a memory."""
    def __init__(self, x): self.x = float(x)
    def project(self, vec): return (self.x, self.x, self.x)


LOST, KEPT, NEW, REFIT = 1, 2, 3, 4


class World:
    def __init__(self, conn, tmp_path, monkeypatch):
        self.conn, self.buffer, self.projector = conn, tmp_path / "buf.jsonl", tmp_path / "p.pkl"
        self.new = tmp_path / "p.pkl.new"
        monkeypatch.setattr(ls, "settings", dataclasses.replace(
            ls.settings, m3_buffer_path=str(self.buffer), m3_projector_path=str(self.projector)))
        self.fits, self.said = [], []

    def left(self, *ids):
        self.buffer.write_text("".join(json.dumps({"memory_id": i, "text": f"text {i}", "session_key": "s", "scope": None,
                                                   "now": NOW.isoformat()}) + "\n" for i in ids))
        return self

    def placed(self, *ids, at=LOST):
        s = LiveStore(Emb(), mode="fixed", projector=At(at))
        for i in ids:
            s.save(self.conn, f"text {i}", session_key="s", memory_id=i, now=NOW)
        return self

    def files(self, projector=None, new=None):
        for path, x in ((self.projector, projector), (self.new, new)):
            if x == "torn":
                path.write_bytes(b"\x80\x04not a pickle")
            elif x:
                cs.save_projector(At(x), str(path))
        return self

    def start(self, n=3):
        def fit(embedder, texts):
            self.fits.append(texts)
            return At(REFIT)
        s = LiveStore(Emb(), mode="bootstrap", bootstrap_n=n, fit_fn=fit)
        s.say = self.said.append
        s.warmup()
        s.settle(self.conn)
        return s

    def at(self):
        """{memory_id: [the point of each of its semantic nodes]}"""
        out = {}
        for ref, coord in self.conn.execute(
                "SELECT n.source_ref, n.coord FROM m3_node n JOIN m3_space s ON s.id = n.space_id "
                "WHERE s.name = 'semantic' AND n.source_ref IS NOT NULL"):
            out.setdefault(ref, []).append(round(float(coord[0])))
        assert set(out) == {r[0] for r in self.conn.execute("SELECT memory_id FROM m3_memory")}
        return out

    def is_whole(self, s, projector):
        assert s.warm and s._buffer == [] and not self.buffer.exists() and not self.new.exists()
        assert cs.load_projector(str(self.projector)).x == projector == s.projector.x
        assert len(self.said) == 1 and "\n" not in self.said[0], self.said
        s.settle(self.conn)                                     # decided once
        assert len(self.said) == 1


@pytest.fixture
def world(conn, tmp_path, monkeypatch):
    return World(conn, tmp_path, monkeypatch)


def test_all_there_and_the_projector_too_only_the_buffer_file_goes(world):
    s = world.left("a", "b", "c").placed("a", "b", "c", at=KEPT).files(projector=KEPT).start()
    world.is_whole(s, KEPT)
    assert world.at() == {"a": [KEPT], "b": [KEPT], "c": [KEPT]} and not world.fits


@pytest.mark.parametrize("projector", [None, "torn"])
def test_all_there_and_only_the_new_projector_it_is_taken(world, projector):
    s = world.left("a", "b", "c").placed("a", "b", "c", at=NEW).files(projector=projector, new=NEW).start()
    world.is_whole(s, NEW)
    assert world.at() == {"a": [NEW], "b": [NEW], "c": [NEW]} and not world.fits


@pytest.mark.parametrize("there", [("a", "b", "c"), ("b",)])
@pytest.mark.parametrize("torn", [None, "torn"])
def test_no_projector_that_loads_fits_the_buffer_in_its_order_and_places_only_what_is_missing(world, there, torn):
    s = world.left("a", "b", "c").placed(*there).files(projector=torn, new=torn).start()
    world.is_whole(s, REFIT)
    assert world.fits == [["text a", "text b", "text c"]]       # all of them, in order: the only way to the same positions
    assert world.at() == {i: [LOST if i in there else REFIT] for i in "abc"}
    assert "positions" in world.said[0]


def test_too_few_to_fit_stay_buffered_and_the_later_fit_places_only_what_is_missing(world):
    s = world.left("a", "b").placed("a").start()
    assert not s.warm and [b[0] for b in s._buffer] == ["a", "b"] and world.buffer.exists() and len(world.said) == 1
    s.save(world.conn, "text c", session_key="s", memory_id="c", now=NOW)
    assert s.warm and world.at() == {"a": [LOST], "b": [REFIT], "c": [REFIT]} and not world.buffer.exists()


@pytest.mark.parametrize("files, used", [({"projector": KEPT}, KEPT), ({"new": NEW}, NEW), ({"projector": KEPT, "new": NEW}, KEPT)])
def test_some_there_the_missing_are_placed_with_the_projector(world, files, used):
    s = world.left("a", "b", "c").placed("a", at=used).files(**files).start()
    world.is_whole(s, used)
    assert world.at() == {"a": [used], "b": [used], "c": [used]} and not world.fits


def test_none_there_beside_a_projector_in_a_database_with_memories_are_placed_with_it(world):
    """What two servers at once left (0.7.1 and older): one fitted, the other wrote a new buffer. It is the only copy."""
    s = world.left("x").placed("a", "b", "c", at=KEPT).files(projector=KEPT).start()
    world.is_whole(s, KEPT)
    assert world.at() == {i: [KEPT] for i in "abcx"} and not world.fits


def test_none_there_and_no_projector_is_a_store_before_its_fit(world):
    s = world.left("a", "b").files(new=NEW).start()               # killed before the commit: that fit never happened
    assert not s.warm and len(s._buffer) == 2 and world.buffer.exists() and not world.new.exists() and world.at() == {}
    assert len(world.said) == 1


def test_a_projector_beside_an_empty_database_is_refused_and_nothing_changes(world):
    world.left("a", "b", "c").files(projector=KEPT)
    before = {p.name: p.read_bytes() for p in world.buffer.parent.iterdir() if p.is_file()}
    with pytest.raises(ls.StoreMismatch, match="another database.*SETUP.md#one-server-per-store") as e:
        world.start()
    assert "\n" not in str(e.value) and str(world.buffer) in str(e.value)
    assert world.at() == {} and before == {p.name: p.read_bytes() for p in world.buffer.parent.iterdir() if p.is_file()}


def test_an_empty_buffer_file_is_not_a_question(world):
    s = world.left().files(projector=KEPT).start()
    world.is_whole(s, KEPT)


def test_the_projector_is_on_disk_before_the_commit_and_named_after_it(world, monkeypatch):
    seen = []
    real = ls.save_memory
    monkeypatch.setattr(ls, "save_memory", lambda *a, **k: (seen.append((world.new.exists(), world.projector.exists())), real(*a, **k))[1])
    s = world.start()
    for i in "abc":
        s.save(world.conn, f"text {i}", session_key="s", memory_id=i, now=NOW)
    assert seen == [(True, False)] * 3 and world.projector.exists() and not world.new.exists() and not world.buffer.exists()


class LostAnswer:
    """A connection whose next transaction commits, and then is lost before the server hears so."""
    def __init__(self, conn): self.conn, self.lost = conn, False
    def __getattr__(self, name): return getattr(self.conn, name)
    def transaction(self):
        outer = self

        class T:
            def __enter__(self): self.t = outer.conn.transaction(); return self.t.__enter__()
            def __exit__(self, *e):
                self.t.__exit__(*e)
                if not outer.lost and e[0] is None:
                    outer.lost = True
                    raise psycopg.OperationalError("the connection is lost")
        return T()


def test_a_commit_whose_answer_was_lost_is_not_placed_again(world):
    s, conn = world.start(), LostAnswer(world.conn)
    for i in "ab":
        s.save(conn, f"text {i}", session_key="s", memory_id=i, now=NOW)
    assert "fit_deferred" in s.save(conn, "text c", session_key="s", memory_id="c", now=NOW)
    out = s.save(world.conn, "text d", session_key="s", memory_id="d", now=NOW)
    assert out["status"] == "saved" and world.at() == {i: [REFIT] for i in "abcd"} and len(world.fits) == 1
    assert not world.buffer.exists() and not world.new.exists()


@pytest.mark.parametrize("files", [{}, {"projector": KEPT}])
def test_a_memory_that_is_twice_in_the_buffer_file_is_placed_once(world, files):
    """Two servers that drained the same held save (0.7.1 and older) wrote it twice."""
    if files:
        world.placed("x", at=KEPT)
    s = world.left("a", "a", "b", "c").files(**files).start()
    s.retry_fit(world.conn)
    used = KEPT if files else REFIT
    assert {i: v for i, v in world.at().items() if i != "x"} == {"a": [used], "b": [used], "c": [used]}
    assert world.fits == ([] if files else [["text a", "text b", "text c"]])
    assert [l for l in world.said if "1 repeated" in l] and "3 in " in world.said[-1]


def test_an_id_that_came_in_after_the_look_is_not_placed_again(world, monkeypatch):
    world.left("a", "b", "c").placed("a", at=KEPT).files(projector=KEPT)
    monkeypatch.setattr(LiveStore, "_in_database", lambda self, conn: set())
    world.placed("b", at=KEPT)
    s = world.start()
    assert s.warm and world.at() == {"a": [KEPT], "b": [KEPT], "c": [KEPT]}
    assert s.save(world.conn, "text a", session_key="s", memory_id="a", now=NOW)["status"] == "saved"      # nor by a save
    assert world.at()["a"] == [KEPT]


def test_a_rename_that_fails_during_the_drain_leaves_every_held_save_where_it_is(srv, conn, monkeypatch):  # noqa: F811
    s = LiveStore(Emb(), mode="bootstrap", bootstrap_n=3, fit_fn=lambda e, t: At(REFIT))
    monkeypatch.setattr(server, "_store", s)
    ids = [f"m{i}" for i in range(6)]
    for i in ids:
        du.hold(du.record(i, f"text {i}", "s", None, NOW, None, None, None, None))
    real = ls.platform_ops.replace_durably

    def failing(tmp, path):
        if path.name == "p.pkl": raise PermissionError(13, "in use", str(path))
        real(tmp, path)
    monkeypatch.setattr(ls.platform_ops, "replace_durably", failing)
    for _ in range(2):
        got = server.memory_retrieve("anything?")
        assert got["status"] == "unavailable" and "PermissionError" in got["error"] and "not reachable" not in got["message"]
        assert du.counts() == (4, 0)                         # the two buffered first are done; none was given up
    monkeypatch.setattr(ls.platform_ops, "replace_durably", real)
    assert server.memory_retrieve("anything?")["status"] == "ok" and du.counts() == (0, 0)
    nodes = dict(conn.execute("SELECT n.source_ref, count(*) FROM m3_node n JOIN m3_space s ON s.id = n.space_id WHERE s.name = "
                              "'semantic' AND n.source_ref IS NOT NULL GROUP BY 1").fetchall())
    assert nodes == dict.fromkeys(ids, 1)


# --- the server: a refusal is seen ---

@pytest.fixture
def refused(srv, conn, monkeypatch):  # noqa: F811
    """The server as it is when the database was down at its start: undecided, with files of another database."""
    cs.save_projector(At(KEPT), str(srv / "p.pkl"))
    (srv / "buf.jsonl").write_text(json.dumps({"memory_id": "a", "text": "text a", "session_key": "s", "scope": None,
                                               "now": NOW.isoformat()}) + "\n")
    s = LiveStore(Emb(), mode="bootstrap", bootstrap_n=3, fit_fn=lambda e, t: At(REFIT))
    s.warmup()
    monkeypatch.setattr(server, "_store", s)
    return srv


def test_a_store_refused_after_its_start_says_so_on_every_call_and_keeps_the_save(refused, conn):
    out = server.memory_save("a decision")
    assert out["status"] == "held" and "another database" in out["error"] and "not written" in out["message"]
    got = server.memory_retrieve("what was decided?")
    assert got["status"] == "unavailable" and "another database" in got["error"] and got["held_count"] == 1
    assert "not reachable" not in got["message"] and "when the database is back" not in out["message"]
    assert conn.execute("SELECT count(*) FROM m3_memory").fetchone()[0] == 0
    status = du.read_status(refused)
    assert status["state"] == "refused" and "another database" in status["error"]


def test_a_refused_store_works_again_once_its_files_are_right(refused, conn):
    server.memory_save("a decision")
    (refused / "buf.jsonl").unlink()
    server._store = warm_store()                                 # the next start
    assert server.memory_retrieve("what was decided?")["status"] == "ok"
    assert du.read_status(refused) == {"state": "ok"} and not list((refused / "held").glob("*.json"))


# --- the doctor and `list` ---

def _store(tmp_path, url=None):
    from slopymemory.store import Store
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system",
               env={"AM_M3_BUFFER_PATH": str(tmp_path / "buf.jsonl"), **({"DATABASE_URL": url} if url else {})})
    st.save()
    return st


def test_a_refused_store_is_not_healthy_in_the_doctor_or_the_list(refused, tmp_home, monkeypatch, capsys):
    from slopymemory import checks, cli
    monkeypatch.setattr(cli, "postgres", lambda backend: type("P", (), {"database_size": lambda self, db: 1024})())
    _store(refused)
    for up in (True, False):                                     # still running, or ended at its start
        monkeypatch.setattr(checks.srv, "probe", lambda port, up=up: up)
        server.memory_retrieve("anything?")
        got = checks.by_id("servers").run()
        assert not got.ok and "refused its database" in got.detail and "another database" in got.detail
        assert cli.main(["list"]) == 0
        assert "refused its database" in capsys.readouterr().out
    server._mark(True)
    assert "refused" not in checks.by_id("servers").run().detail


def test_a_refusal_is_found_when_the_buffer_path_is_relative(tmp_home, tmp_path, monkeypatch):
    from slopymemory import checks
    from slopymemory.store import Store
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system", env={"AM_M3_BUFFER_PATH": "buf.jsonl"})
    st.save()
    (st.path() / "db-status.json").write_text(json.dumps({"state": "refused", "error": "another database"}))
    monkeypatch.chdir(tmp_path)
    assert checks.refused(st) == "another database"


def test_the_doctor_warns_of_memories_placed_twice_and_changes_nothing(world, tmp_home, tmp_path):
    from conftest import _url
    from agent_memory.spaces import store as m3
    from slopymemory import checks
    _store(tmp_path, _url())
    world.placed("a", "b", "c")
    got = checks.by_id("placed-twice").run()
    assert got.ok and not got.warn and "a: none" in got.detail
    for _ in range(2):
        m3.place_node(world.conn, "semantic", "a", "memory", (0.0, 0.0, 0.0), source_ref="a")
    m3.place_node(world.conn, "semantic", "b", "memory", (0.0, 0.0, 0.0), source_ref="b")
    got = checks.by_id("placed-twice").run()
    assert got.ok and got.warn and "a: 2 memories" in got.detail
    assert len(world.at()["a"]) == 3


def test_the_doctor_says_when_it_cannot_look_for_them(tmp_home, tmp_path):
    from slopymemory import checks
    _store(tmp_path, "postgresql://u:" + "secret" + "@127.0.0.1:1/x")
    got = checks.by_id("placed-twice").run()
    assert got.ok and not got.warn and "a: not checked" in got.detail and "secret" not in got.detail
