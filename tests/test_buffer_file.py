"""The buffer file of a store before its first fit is the only copy of the saves in it: whatever happens to one write, every
save that was confirmed is on disk, whole and once, and the next start reads it. No database is needed."""
import dataclasses
import json
import os

import pytest

from agent_memory import durability as du
from agent_memory.mcp import server
from agent_memory.spaces import live_store_state as ls
from test_settle_without_db import Database


class World:
    def __init__(self, here, monkeypatch):
        self.here, self.file, self.said, self.fail, self.confirmed = here, here / "buf.jsonl", [], [], {}
        s = dataclasses.replace(server.settings, m3_buffer_path=str(self.file), m3_projector_path=str(here / "p.pkl"),
                                mcp_invocation_log=str(here / "calls.jsonl"))
        for mod in (server, du, ls):
            monkeypatch.setattr(mod, "settings", s)
        db = Database([], [])
        db.close = lambda: None
        monkeypatch.setattr(server, "_connect", lambda: db)
        monkeypatch.setattr(server, "_state", {"schema_ready": True, "failing": False})
        monkeypatch.setattr(server, "_recovered", None)
        monkeypatch.setattr(server.handlers, "memory_retrieve", lambda *a, **k: {"status": "ok", "results": []})
        monkeypatch.setattr(ls, "open", self.open, raising=False)
        monkeypatch.setattr(server, "_store", None)
        self.start()

    def open(self, path, mode="r", *a, **k):
        f = open(path, mode, *a, **k)
        if str(path) != str(self.file) or "a" not in mode or not self.fail:
            return f
        how = self.fail.pop()
        if how == "open":
            f.close()
            raise PermissionError(13, "in use by another program", str(path))
        write, fileno = f.write, f.fileno

        class Half:
            def __enter__(s): return s
            def __exit__(s, *e): f.close()
            def __getattr__(s, name): return getattr(f, name)
            def write(s, data):
                if how == "fsync":
                    return write(data)
                write(data[:60]); f.flush()
                raise OSError(28, "No space left on device")
            def fileno(s):                                      # asked for the fsync: the whole line is written by then
                if how == "fsync":
                    raise OSError(5, "Input/output error")
                return fileno()
        return Half()

    def start(self):
        s = ls.LiveStore(None, mode="bootstrap", bootstrap_n=20)
        s.say = self.said.append
        s.warmup()
        server._store = s

    def save(self, text):
        out = server.memory_save(text)
        assert out["status"] in ("buffered", "held")            # both say: it is on disk
        self.confirmed[out["memory_id"] if "memory_id" in out else self.ids()[-1]] = text
        return out

    def ids(self):
        return [json.loads(l)["memory_id"] for l in self.file.read_bytes().decode().split("\n") if l]

    def nothing_is_lost(self):
        """Now, after a restart, and after the next call has drained: every confirmed save is on disk once."""
        for step in (lambda: None, self.start, lambda: server.memory_retrieve("anything?"), self.start):
            step()
            held = {du.load(p)["memory_id"]: du.load(p)["text"] for p in du.held_paths()}
            read = {b[0]: b[1] for b in server._store._buffer}
            assert {**held, **read} == self.confirmed
        assert not held and [b[0] for b in server._store._buffer] == self.ids() and len(self.ids()) == len(self.confirmed)
        assert du.counts() == (0, 0)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.mark.parametrize("how", ["open", "half", "fsync"])
@pytest.mark.parametrize("calls", [1, 2])
def test_a_write_that_fails_during_the_drain_loses_nothing(world, how, calls):
    world.save("before")
    mid = "a" * 32
    du.hold(du.record(mid, "a held memory", "s", None, server.datetime.now(server.timezone.utc), None, None, None, None))
    world.confirmed[mid] = "a held memory"
    world.fail.append(how)
    for _ in range(calls):
        server.memory_retrieve("anything?")
    world.nothing_is_lost()


@pytest.mark.parametrize("how", ["open", "half", "fsync"])
def test_a_write_that_fails_for_a_new_save_loses_nothing(world, how):
    world.save("before")
    world.fail.append(how)
    out = world.save("the one whose write fails")
    assert out["status"] == "held" and "file" in out["message"] and "when the database is back" not in out["message"]
    world.save("after")
    world.nothing_is_lost()


def test_a_cut_off_write_that_cannot_be_taken_back_at_once_is_taken_back_before_the_next(world, monkeypatch):
    world.save("before")
    real, left = os.truncate, [1, 1]

    def truncate(path, n):
        if left:
            left.pop(); raise PermissionError(13, "in use by another program", str(path))
        real(path, n)
    monkeypatch.setattr(ls.os, "truncate", truncate)
    world.fail.append("half")
    assert world.save("one")["status"] == "held"
    assert world.save("two")["status"] == "held"                # nothing is written behind the cut-off line
    world.save("three")
    world.nothing_is_lost()


def _once_not_there(world, monkeypatch):
    """The file is there, and one look says that it is not (Windows: another program has it open)."""
    real, wrong = ls.Path.exists, [1]
    monkeypatch.setattr(ls.Path, "exists", lambda p, **k: False if p == world.file and wrong and wrong.pop() else real(p, **k))


def test_a_file_that_is_wrongly_said_not_to_be_there_is_not_emptied(world, monkeypatch):
    world.save("before")
    _once_not_there(world, monkeypatch)
    world.fail.append("open")
    assert world.save("the one whose write fails")["status"] == "held"
    world.nothing_is_lost()


def test_a_cut_off_write_is_taken_back_also_when_the_file_is_wrongly_said_not_to_be_there(world, monkeypatch):
    world.save("before")
    with monkeypatch.context() as m:
        def busy(*a): raise PermissionError(13, "in use by another program", str(world.file))
        m.setattr(ls.os, "truncate", busy)
        world.fail.append("half")
        assert world.save("one")["status"] == "held"
    _once_not_there(world, monkeypatch)
    world.save("two")
    world.nothing_is_lost()


RECORD = '{"memory_id": "%s", "text": "%s", "session_key": "s", "scope": null, "now": "2026-01-01T00:00:00+00:00"}'


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("cut", [30, 60, 70])
def test_a_cut_off_last_line_does_not_stop_the_start(world, cut, held):
    whole, torn = RECORD % ("a" * 32, "whole"), (RECORD % ("b" * 32, "torn \u00e5\u00e4\u00f6")).encode()[:cut]
    world.file.write_bytes(whole.encode() + b"\n" + torn)
    world.confirmed = {"a" * 32: "whole"}
    if held:
        du.hold(du.record("b" * 32, "torn", "s", None, server.datetime.now(server.timezone.utc), None, None, None, None))
        world.confirmed["b" * 32] = "torn"
    world.start()
    assert len(world.said) == 1 and "cut off" in world.said[0] and "torn" not in world.said[0]
    assert "not confirmed by this version" in world.said[0] and "never confirmed" not in world.said[0]
    assert ("b" * 32 in world.said[0]) is (cut > 48)            # its id can be read from what is left
    assert ("is still in held/" in world.said[0]) is (held and cut > 48)
    assert (str(world.here / "calls.jsonl") in world.said[0]) is (not held and cut > 48)        # its text may be there
    world.save("the next one")
    world.nothing_is_lost()


def test_a_last_line_that_only_misses_its_end_of_line_is_kept_and_nothing_is_glued_to_it(world):
    world.file.write_text(RECORD % ("a" * 32, "whole"))
    world.confirmed = {"a" * 32: "whole"}
    world.start()
    world.save("the next one")
    world.nothing_is_lost()


def test_a_save_that_an_older_version_glued_to_a_cut_off_line_is_read(world):
    glued = (RECORD % ("b" * 32, "torn"))[:60] + RECORD % ("c" * 32, 'says {\\"memory_id\\": \\"x\\"}')
    world.file.write_text(RECORD % ("a" * 32, "whole") + "\n" + glued + "\n" + RECORD % ("d" * 32, "last") + "\n")
    world.start()
    assert [(b[0][0], b[1]) for b in server._store._buffer] == [("a", "whole"), ("c", 'says {"memory_id": "x"}'), ("d", "last")]
    assert len(world.said) == 1 and "cut off" in world.said[0]


A, B, C = RECORD % ("a" * 32, "first"), RECORD % ("b" * 32, "torn"), RECORD % ("c" * 32, 'says }{ and {\\"memory_id\\": \\"x\\"}')
FIRST, THIRD = ("a" * 32, "first"), ("c" * 32, 'says }{ and {"memory_id": "x"}')


@pytest.mark.parametrize("line, read, dropped", [
    (A + C + "\n", [FIRST, THIRD], 0),                          # 0.7.1 wrote behind a whole line without its end
    (C + A + "\n", [THIRD, FIRST], 0),
    (A + C, [FIRST, THIRD], 0),                                 # and was cut off just before the second line's end
    (A + C[:60], [FIRST], 1),                                   # or inside the second line
    (C + A[:20], [THIRD], 1),
    (A + B[:60] + C + "\n", [FIRST, THIRD], 1),
    (B[:60] + A + C + "\n", [FIRST, THIRD], 1),
    (B[:60] + C + "\n", [THIRD], 1),
    (B[:30] + B[:60] + C + "\n", [THIRD], 2),
    (B[:60] + A + B[:60], [FIRST], 2),
    (C + "\n", [THIRD], 0),
], ids=["whole whole", "whole whole, braces first", "whole whole, no end", "whole torn", "whole torn, no id", "whole torn whole",
        "torn whole whole", "torn whole", "torn torn whole", "torn whole torn", "whole"])
def test_every_whole_record_of_a_line_where_an_older_version_joined_saves_is_read(world, line, read, dropped):
    last = ("d" * 32, "a line before")
    world.file.write_text(RECORD % last + "\n" + line)
    world.start()
    assert [b[:2] for b in server._store._buffer] == [last, *read]
    assert len(world.said) == dropped
    assert server.memory_save("the next one")["status"] == "buffered"         # on a line of its own
    world.start()
    assert [b[1] for b in server._store._buffer] == [last[1], *(t for _, t in read), "the next one"]


def test_a_line_that_ends_in_a_record_cut_off_stops_the_start(world):
    """It has its line end, so it is not a write that was cut off: what it is cannot be told."""
    world.file.write_text(A + C[:60] + "\n" + B + "\n")
    before = world.file.read_bytes()
    with pytest.raises(ValueError):
        world.start()
    assert world.file.read_bytes() == before


def test_a_broken_line_that_is_not_a_cut_off_write_still_stops_the_start(world):
    world.file.write_text("not a record\n" + RECORD % ("a" * 32, "whole") + "\n")
    before = world.file.read_bytes()
    with pytest.raises(ValueError):
        world.start()
    assert world.file.read_bytes() == before
