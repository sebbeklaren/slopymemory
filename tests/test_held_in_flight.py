"""A save in progress when its store server is stopped is finished on the next start. Windows stops a server hard, so
this rests on the server writing every save to held/ before it touches the database, and replaying held/ on start.

The real server process over HTTP, started and stopped by `slopymemory.server`; only the database, the live store and
the model are stand-ins (a JSON file is the database), so it needs neither Postgres nor the embedder."""
import asyncio
import json
import sys
import threading
import time

import pytest

from slopymemory import server
from slopymemory.store import Store
from portable import WINDOWS

SERVER = r'''
import json, os, time
from pathlib import Path
from agent_memory.mcp import handlers, server

HERE = Path(os.environ["STUB_DIR"])
DB = HERE / "database.json"

def rows():
    return json.loads(DB.read_text(encoding="utf-8")) if DB.exists() else {}

class Conn:
    def close(self): pass

class Store:
    _buffer = ()
    def __init__(self, embedder=None): pass
    def warmup(self): pass
    def settle(self, conn): pass
    def retry_fit(self, conn): pass
    @staticmethod
    def _has_row(conn, memory_id): return memory_id in rows()

def save(conn, store, session_key, text, *a, memory_id=None, **k):
    if (HERE / "slow").exists():                       # the database is slow: the save is in flight
        (HERE / "in-flight").write_text("x", encoding="utf-8")
        time.sleep(60)
    DB.write_text(json.dumps({**rows(), memory_id: text}), encoding="utf-8")
    return {"status": "saved", "memory_id": memory_id}

def retrieve(conn, store, query, k=5, **kw):
    return {"status": "ok", "results": [{"memory_id": i, "score": 1.0, "text": t} for i, t in rows().items()]}

server.NomicEmbedder, server.LiveStore, server._connect = (lambda: None), Store, Conn
handlers.memory_save, handlers.memory_retrieve = save, retrieve
server.main()
'''
TEXT = "The save that was cut off keeps seven copies."


def _call(port, tool, args):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                return await s.call_tool(tool, args, read_timeout_seconds=90.0)
    return asyncio.run(go())


@pytest.fixture
def stub(tmp_home, tmp_path, free_port, fake_pg_dump, monkeypatch):
    script = tmp_path / "stub_server.py"
    script.write_text(SERVER, encoding="utf-8")
    monkeypatch.setenv("STUB_DIR", str(tmp_path))
    monkeypatch.setattr(server, "server_command", lambda st: [sys.executable, str(script)])
    st = Store(name="cut", dialect="coding", port=free_port, database="cut_memory", postgres="system")
    st.save()
    started = []
    real_spawn = server.spawn_detached
    monkeypatch.setattr(server, "spawn_detached", lambda st: (started.append(p := real_spawn(st)), p)[1])
    yield st, tmp_path, started
    try:
        server.stop(st)
    finally:
        for p in started:                              # our own children only
            p.kill()


def test_a_save_in_progress_when_the_server_is_stopped_is_finished_on_the_next_start(stub):
    st, here, started = stub
    (here / "slow").write_text("x", encoding="utf-8")
    server.ensure_up(st, deadline_s=60)

    def save():
        try:
            _call(st.port, "memory_save", {"text": TEXT})
        except BaseException:                          # the server goes away under this call: that is the case tested
            pass
    client = threading.Thread(target=save, daemon=True)
    client.start()
    deadline = time.monotonic() + 30
    while not (here / "in-flight").exists():
        assert time.monotonic() < deadline, st.log_file().read_text(encoding="utf-8", errors="replace")
        time.sleep(0.05)

    if WINDOWS:
        assert server.stop(st) is True                 # platform_ops.stop_process: ended at once
    else:                                              # Linux's SIGTERM lets the save finish, and stop says that it has not ended
        with pytest.raises(RuntimeError, match="did not exit"):
            server.stop(st, wait_s=2)
    for p in started:                                  # end it, as Windows does
        p.kill()
        p.wait(10)
    assert not (here / "database.json").exists()       # the save never reached the database
    [held] = st.path().glob("held/*.json")
    assert json.loads(held.read_text(encoding="utf-8"))["text"] == TEXT

    (here / "slow").unlink()
    server.ensure_up(st, deadline_s=60)
    out = _call(st.port, "memory_retrieve", {"query": "how many copies?"})
    assert TEXT in json.dumps(out.structured_content or [c.text for c in out.content])
    assert list(st.path().glob("held/*.json")) == []
