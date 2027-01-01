import asyncio, hashlib, json, os, shlex, sys
from pathlib import Path
import pydantic_core
import pytest
import mcp.types as types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from slopymemory.registry import Registry
from slopymemory.store import Store
from slopymemory import server
from portable import assert_outlives_the_session, task_gap

FAKE = str(Path(__file__).parent / "fake_mcp_server.py")


def launcher_params(cwd: Path, tmp_home: Path, **extra_env) -> StdioServerParameters:
    env = {**os.environ, "SLOPYMEM_HOME": str(tmp_home), "SLOPYMEM_CWD": str(cwd),
           "SLOPYMEM_SERVER_CMD": shlex.join([sys.executable, FAKE]), **extra_env}
    return StdioServerParameters(command=sys.executable, args=["-m", "slopymemory.launcher"], env=env)


async def test_bridges_to_the_stores_server_starting_it_on_demand(tmp_home, tmp_path, free_port):
    repo = tmp_path / "repo"; repo.mkdir()
    Store(name="repo", dialect="coding", port=free_port, database="x", postgres="system").save()
    r = Registry.load(); r.link(repo, "repo"); r.save()
    params = launcher_params(repo, tmp_home)
    errlog = tmp_path / "launcher.stderr"
    try:
        with open(errlog, "w") as err:
            async with stdio_client(params, errlog=err) as (rd, wr):
                async with ClientSession(rd, wr) as s:
                    init = await s.initialize()                # answered before the server is up
                    from slopymemory.usage_rules import USAGE_RULES
                    assert init.instructions == USAGE_RULES    # store mode sends the same rules
                    names = [t.name for t in (await s.list_tools()).tools]
                    assert names == ["memory_ping", "memory_slow", "memory_session"]
                    res = await s.call_tool("memory_ping", {"text": "hi"})
                    assert res.content[0].text == "pong:hi"
        # The env-driven fakes this test relies on are production code paths; a launcher running with
        # any of them set must say so on stderr, once, so a stray variable in a user's shell is never silent.
        hook_lines = [l for l in errlog.read_text().splitlines() if "TEST HOOK active" in l]
        assert len(hook_lines) == 1 and "SLOPYMEM_CWD" in hook_lines[0] and "SLOPYMEM_SERVER_CMD" in hook_lines[0]
        assert "SLOPYMEM_FAKE_PG" not in hook_lines[0]
        assert_outlives_the_session(server.probe(free_port), Store.load("repo").log_file())
    finally:
        server.stop(Store.load("repo"))


async def test_init_mode_offers_memory_init_then_switches_to_the_store(tmp_home, tmp_path):
    repo = tmp_path / "fresh"; repo.mkdir()
    params = launcher_params(repo, tmp_home, SLOPYMEM_FAKE_PG="1")  # provisioning without a real database
    notifications = []

    async def on_message(message):
        if isinstance(message, types.ServerNotification):
            notifications.append(getattr(message, "root", message))

    try:
        async with stdio_client(params) as (rd, wr):
            async with ClientSession(rd, wr, message_handler=on_message) as s:
                init = await s.initialize()
                assert init.server_info.name == "slopymemory"        # the distinct name, as registered
                from slopymemory.usage_rules import USAGE_RULES
                # No store: the instructions say so first, then the same rules (they apply once memory_init ran).
                assert init.instructions.startswith("MEMORY IS OFF IN THIS FOLDER")
                assert str(repo) in init.instructions.split("\n\n")[0]
                assert init.instructions.endswith(USAGE_RULES)
                tools = (await s.list_tools()).tools
                assert [t.name for t in tools] == ["memory_init"]
                assert "Ask the user before calling it" in tools[0].description
                res = await s.call_tool("memory_init", {"name": "fresh", "dialect": "coding"})
                assert "created store fresh" in res.content[0].text
                names = [t.name for t in (await s.list_tools()).tools]
                assert names == ["memory_ping", "memory_slow", "memory_session"]
        assert Registry.load().resolve(repo) == "fresh"
        # The launcher must advertise tools.listChanged=True at initialize: memory_init sends exactly this
        # notification, and a harness told the list is static may ignore it.
        assert any(isinstance(n, types.ToolListChangedNotification) for n in notifications)
    finally:
        if Store.exists("fresh"):
            server.stop(Store.load("fresh"))


async def _modern_init(repo, tmp_home, listen: bool):
    """A client on the listen-era protocol (MODERN_PROTOCOL_VERSIONS), as Claude Code connects: there a tool-list change reaches the client
    only over a subscriptions/listen stream it opened."""
    import anyio
    from mcp.client.client import Client
    from mcp.shared.subscriptions import ToolsListChanged
    from mcp_types.version import MODERN_PROTOCOL_VERSIONS
    params = launcher_params(repo, tmp_home, SLOPYMEM_FAKE_PG="1")
    async with Client(params, mode="auto") as c:          # discover, as Claude Code does
        assert c.protocol_version in MODERN_PROTOCOL_VERSIONS
        assert c.server_capabilities.tools.list_changed is True
        assert [t.name for t in (await c.list_tools()).tools] == ["memory_init"]
        if not listen:
            res = await c.call_tool("memory_init", {"name": "fresh"})
            assert "created store fresh" in res.content[0].text
        else:
            async with c.listen(tools_list_changed=True) as sub:
                res = await c.call_tool("memory_init", {"name": "fresh"})
                assert "created store fresh" in res.content[0].text
                with anyio.fail_after(10):
                    event = await sub.__anext__()
                assert isinstance(event, ToolsListChanged)
        return [t.name for t in (await c.list_tools()).tools]


async def test_a_modern_client_sees_the_tools_change_after_memory_init(tmp_home, tmp_path):
    repo = tmp_path / "fresh"; repo.mkdir()
    try:
        names = await _modern_init(repo, tmp_home, listen=True)
        assert names == ["memory_ping", "memory_slow", "memory_session"]
    finally:
        if Store.exists("fresh"):
            server.stop(Store.load("fresh"))


async def test_memory_init_succeeds_on_a_modern_client_that_never_listens(tmp_home, tmp_path):
    repo = tmp_path / "fresh"; repo.mkdir()
    try:
        names = await _modern_init(repo, tmp_home, listen=False)
        assert names == ["memory_ping", "memory_slow", "memory_session"]
    finally:
        if Store.exists("fresh"):
            server.stop(Store.load("fresh"))


async def test_when_the_machine_cannot_provision_list_tools_notes_it_and_init_fails(tmp_home, tmp_path):
    """A machine that cannot provision must say so at list_tools time, before any call — and memory_init
    must still refuse, pointing at the same doc anchor."""
    repo = tmp_path / "cannot"; repo.mkdir()
    params = launcher_params(repo, tmp_home, SLOPYMEM_FAKE_PG="cannot")
    try:
        async with stdio_client(params) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                tools = (await s.list_tools()).tools
                assert [t.name for t in tools] == ["memory_init"]
                assert "slopymem_template" in tools[0].description
                res = await s.call_tool("memory_init", {"name": "cannot", "dialect": "coding"})
                assert res.is_error
                assert "SETUP.md#postgres" in res.content[0].text
    finally:
        if Store.exists("cannot"):
            server.stop(Store.load("cannot"))


async def test_a_failing_provisioning_check_still_lists_memory_init_with_the_reason(tmp_home, tmp_path):
    """can_provision() can raise (psql down, missing binary, ...) instead of returning False. That must not
    drop memory_init off the list — it is the only way out."""
    repo = tmp_path / "broken"; repo.mkdir()
    params = launcher_params(repo, tmp_home, SLOPYMEM_FAKE_PG="broken")
    async with stdio_client(params) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            assert [t.name for t in tools] == ["memory_init"]
            assert "slopymem_template" in tools[0].description
            assert "connection refused" in tools[0].description


async def test_memory_init_reports_psqls_own_reason(tmp_home, tmp_path, broken_pg_tools):
    """With the real SystemPostgres and a psql that fails, both memory_init's description and the memory_init
    error must carry psql's stderr and the anchor — not 'exit status 1'. The description carries it whether
    the machine then falls back to the embedded Postgres (the reason the system one was passed over) or has
    nothing to fall back to; the call asks for the system one, so it is the refusal that answers."""
    repo = tmp_path / "psqldown"; repo.mkdir()
    params = launcher_params(repo, tmp_home)
    async with stdio_client(params) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            assert [t.name for t in tools] == ["memory_init"]
            assert "FATAL: boom" in tools[0].description and "SETUP.md#postgres" in tools[0].description
            assert "postgres" in tools[0].input_schema["properties"]
            res = await s.call_tool("memory_init", {"name": "psqldown", "dialect": "coding", "postgres": "system"})
            assert res.is_error
            assert "FATAL: boom" in res.content[0].text and "SETUP.md#postgres" in res.content[0].text
    assert not Store.exists("psqldown") and not (tmp_home / "pg").exists()


async def test_memory_init_says_which_backend_it_will_use(tmp_home, tmp_path):
    repo = tmp_path / "fresh"; repo.mkdir()
    params = launcher_params(repo, tmp_home, SLOPYMEM_FAKE_PG="1")
    async with stdio_client(params) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            assert "system Postgres" in tools[0].description and "NOTE" not in tools[0].description


@pytest.mark.pg
async def test_memory_init_on_the_embedded_postgres_starts_it_and_creates_the_database(tmp_home, tmp_path):
    """The whole path, live: memory_init asked for the embedded backend starts a real cluster under the test
    home, creates the store's database with pgvector in it, and the store's server (the fake here) is spawned
    after it. Both are stopped in `finally`."""
    from slopymemory.embedded_pg import EmbeddedPostgres
    repo = tmp_path / "emb"; repo.mkdir()
    params = launcher_params(repo, tmp_home)
    epg = EmbeddedPostgres(tmp_home / "pg")
    try:
        async with stdio_client(params) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                res = await s.call_tool("memory_init", {"name": "emb", "dialect": "coding", "postgres": "embedded"})
                assert not res.is_error, res.content[0].text
                assert "created store emb" in res.content[0].text and "embedded Postgres" in res.content[0].text
                names = [t.name for t in (await s.list_tools()).tools]
                assert names == ["memory_ping", "memory_slow", "memory_session"]
        st = Store.load("emb")
        assert st.postgres == "embedded" and st.server_env()["DATABASE_URL"].startswith(f"host='{tmp_home / 'pg'}' ")
        assert epg.is_running() and epg.database_exists("emb_memory")
        import psycopg
        with psycopg.connect(st.server_env()["DATABASE_URL"]) as c:
            assert c.execute("select 1 from pg_extension where extname = 'vector'").fetchone() == (1,)
    finally:
        # nested: if server.stop() raises (the server ignores SIGTERM), the cluster is still stopped —
        # a leaked postmaster must never depend on the store server's own shutdown succeeding.
        try:
            if Store.exists("emb"):
                server.stop(Store.load("emb"))
        finally:
            epg.stop()
    assert not epg.is_running()


async def test_a_malformed_store_or_registry_file_still_answers_the_handshake_and_names_the_anchor(tmp_home, tmp_path):
    """SETUP.md tells users to hand-edit these files; a typo must not turn every launcher on the machine into a
    traceback before the handshake — the harness connects, list_tools raises the message with the anchor."""
    from mcp.shared.exceptions import MCPError
    repo = tmp_path / "repo"; repo.mkdir()
    Store(name="repo", dialect="coding", port=8781, database="x", postgres="system").save()
    r = Registry.load(); r.link(repo, "repo"); r.save()
    toml = Store.dir_of("repo") / "store.toml"
    toml.write_text(toml.read_text().replace('database = "x"\n', ""))
    async with stdio_client(launcher_params(repo, tmp_home)) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            with pytest.raises(MCPError) as e:
                await s.list_tools()
            assert "SETUP.md#registry" in str(e.value) and "database" in str(e.value)
            with pytest.raises(MCPError, match="SETUP.md#registry"):     # every surface raises the same message
                await s.list_prompts()
            with pytest.raises(MCPError, match="SETUP.md#registry"):
                await s.list_resources()
    (tmp_home / "registry.toml").write_text("link = [ { path = ")
    async with stdio_client(launcher_params(repo, tmp_home)) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            with pytest.raises(MCPError) as e:
                await s.list_tools()
            assert "SETUP.md#registry" in str(e.value) and "registry.toml" in str(e.value)


@pytest.fixture
def hanging_mcp_server():
    """Answers the HTTP probe but never answers the MCP handshake — a bound port with a wedged loop."""
    import http.server, threading
    release = threading.Event()
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(406); self.end_headers()
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            release.wait()
        def log_message(self, *a): pass
    hs = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); hs.daemon_threads = True
    t = threading.Thread(target=hs.serve_forever, daemon=True); t.start()
    yield hs.server_address[1]
    release.set(); hs.shutdown(); hs.server_close()


async def test_a_server_that_never_completes_the_handshake_is_a_failure_within_the_deadline(tmp_home, tmp_path, hanging_mcp_server, monkeypatch):
    """DEADLINE_S bounds 'answers HTTP'; it must also bound the MCP handshake, or a wedged server hangs
    every tool call with no message. In-process: the deadline is shortened and connect() is awaited."""
    import time
    from slopymemory.launcher import Launcher
    repo = tmp_path / "repo"; repo.mkdir()
    Store(name="hang", dialect="coding", port=hanging_mcp_server, database="x", postgres="system").save()
    r = Registry.load(); r.link(repo, "hang"); r.save()
    monkeypatch.setenv("SLOPYMEM_CWD", str(repo))
    monkeypatch.setattr(server, "_owns", lambda pid, store, *read: True)       # the fake runs in this process
    monkeypatch.setattr(server, "DEADLINE_S", 0.5)
    launcher = Launcher()
    t0 = time.monotonic()
    await launcher.connect(launcher.resolve())
    assert time.monotonic() - t0 < 5
    assert launcher.ready.is_set() and launcher.upstream is None
    assert "hang" in launcher.failure and "SETUP.md#servers" in launcher.failure and "handshake" in launcher.failure
    with pytest.raises(RuntimeError, match="SETUP.md#servers"):
        await launcher._on_list_tools(None, None)


async def test_a_server_that_exits_at_once_is_reported_through_the_tools_at_once(tmp_home, tmp_path, free_port):
    """Through the bridge: the store's server command exits 3 immediately; list_tools must raise the exit
    code, the log tail and the anchor well before DEADLINE_S, not hang for a minute."""
    import time
    from mcp.shared.exceptions import MCPError
    repo = tmp_path / "repo"; repo.mkdir()
    Store(name="repo", dialect="coding", port=free_port, database="x", postgres="system").save()
    r = Registry.load(); r.link(repo, "repo"); r.save()
    params = launcher_params(repo, tmp_home, SLOPYMEM_SERVER_CMD=shlex.join(
        [sys.executable, "-c", "import sys; print('FATAL: no such database'); sys.exit(3)"]))
    t0 = time.monotonic()
    async with stdio_client(params) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            with pytest.raises(MCPError) as e:
                await s.list_tools()
    assert time.monotonic() - t0 < 15
    msg = str(e.value)
    assert "exited with code 3" in msg and "FATAL: no such database" in msg and "SETUP.md#servers" in msg


# --- the store's server restarted or crashed under an open session -------------------------------------
# Observed against the SDK with the fake server killed mid-session: a new server on the same port answers
# the stale session id with 404, which the transport turns into MCPError('Session terminated') on every call
# (the harness shows "connected" while nothing works); with no server on the port the first call's POST fails
# inside the transport, its task group crashes, and that call HANGS (the SDK's pending-request cleanup is
# itself cancelled) while later calls raise anyio.ClosedResourceError. The launcher must serve the next
# call in every one of these states, or fail loud — never hang, never stay dead.

def _linked_store(tmp_path: Path, port: int) -> tuple[Path, Store]:
    repo = tmp_path / "repo"; repo.mkdir()
    store = Store(name="repo", dialect="coding", port=port, database="x", postgres="system"); store.save()
    r = Registry.load(); r.link(repo, "repo"); r.save()
    return repo, store


def _reconnect_lines(errlog: Path) -> list[str]:
    return [l for l in errlog.read_text().splitlines() if "server session lost — reconnecting" in l]


async def _session_seen_by_the_server(s: ClientSession) -> str:
    res = await s.call_tool("memory_session", {})
    assert not res.is_error, res.content[0].text
    return res.content[0].text


async def test_a_server_restarted_under_the_session_is_reconnected_on_the_next_call(tmp_home, tmp_path, free_port, monkeypatch):
    """`slopymem stop && slopymem start` while a harness session is open: the next call goes through, and
    stderr says so exactly once."""
    repo, store = _linked_store(tmp_path, free_port)
    errlog = tmp_path / "launcher.stderr"
    monkeypatch.setattr(server, "server_command", lambda s: [sys.executable, FAKE])   # for the restart below
    try:
        with open(errlog, "w") as err:
            async with stdio_client(launcher_params(repo, tmp_home), errlog=err) as (rd, wr):
                async with ClientSession(rd, wr) as s:
                    await s.initialize()
                    first = await _session_seen_by_the_server(s)
                    assert server.stop(store)                       # killed under the open session...
                    server.ensure_up(store)                         # ...and a NEW server on the same port
                    res = await s.call_tool("memory_ping", {"text": "again"})
                    assert not res.is_error, res.content[0].text
                    assert res.content[0].text == "pong:again"
                    assert await _session_seen_by_the_server(s) != first
                    assert [t.name for t in (await s.list_tools()).tools] == ["memory_ping", "memory_slow", "memory_session"]
        assert len(_reconnect_lines(errlog)) == 1, errlog.read_text()
        assert "store repo" in _reconnect_lines(errlog)[0]
    finally:
        server.stop(store)


async def test_a_server_crashed_under_the_session_is_restarted_and_reconnected_on_the_next_call(tmp_home, tmp_path, free_port):
    """A crash (nothing on the port any more): the next call brings the server back through ensure_up and is
    served — this is the shape where the SDK would otherwise hang the call forever."""
    repo, store = _linked_store(tmp_path, free_port)
    errlog = tmp_path / "launcher.stderr"
    try:
        with open(errlog, "w") as err:
            async with stdio_client(launcher_params(repo, tmp_home), errlog=err) as (rd, wr):
                async with ClientSession(rd, wr) as s:
                    await s.initialize()
                    res = await s.call_tool("memory_ping", {"text": "one"})
                    assert res.content[0].text == "pong:one"
                    assert server.stop(store)
                    assert not server.probe(store.port)
                    res = await asyncio.wait_for(s.call_tool("memory_ping", {"text": "two"}), 30)
                    assert not res.is_error, res.content[0].text
                    assert res.content[0].text == "pong:two"
        assert len(_reconnect_lines(errlog)) == 1, errlog.read_text()
        assert_outlives_the_session(server.probe(store.port), store.log_file())     # the reconnect started it again
    finally:
        server.stop(store)


async def test_a_server_gone_under_a_call_in_flight_fails_that_call_by_name_unretried_and_the_next_is_served(
        tmp_home, tmp_path, free_port, monkeypatch):
    """The server stops while a call waits on it: the SDK answers that call with 'SSE stream ended without a
    response'. The harness is told which store, where its log is and that the call was not retried (a save may
    already have landed, so a retry could store it twice); the next call reconnects and is served."""
    repo, store = _linked_store(tmp_path, free_port)
    monkeypatch.setattr(server, "server_command", lambda s: [sys.executable, FAKE])
    try:
        async with stdio_client(launcher_params(repo, tmp_home), errlog=open(os.devnull, "w")) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                await _session_seen_by_the_server(s)
                slow = asyncio.ensure_future(s.call_tool("memory_slow", {"seconds": 5}))
                await asyncio.sleep(1)
                assert server.stop(store)
                server.ensure_up(store)
                res = await asyncio.wait_for(slow, 30)
                assert res.is_error
                msg = res.content[0].text
                assert "store repo" in msg and "SETUP.md#servers" in msg and "not retried" in msg, msg
                res = await asyncio.wait_for(s.call_tool("memory_ping", {"text": "next"}), 30)
                assert not res.is_error and res.content[0].text == "pong:next", res.content[0].text
    finally:
        server.stop(store)


async def test_a_failed_reconnect_raises_the_failure_shape_and_the_launcher_stays_alive(tmp_home, tmp_path, free_port):
    """The server is gone and cannot come back (its command now exits at once): the call fails at once with the
    store, the log and the anchor — no hang, no loop — and the launcher is still there for the next call,
    which gets its own single attempt."""
    import time
    from mcp.shared.exceptions import MCPError
    repo, store = _linked_store(tmp_path, free_port)
    errlog = tmp_path / "launcher.stderr"
    marker = tmp_path / "started-once"
    try:
        with open(errlog, "w") as err:
            async with stdio_client(launcher_params(repo, tmp_home, FAKE_MCP_ONCE=str(marker)), errlog=err) as (rd, wr):
                async with ClientSession(rd, wr) as s:
                    await s.initialize()
                    assert (await s.call_tool("memory_ping", {"text": "one"})).content[0].text == "pong:one"
                    assert server.stop(store)
                    t0 = time.monotonic()
                    res = await asyncio.wait_for(s.call_tool("memory_ping", {"text": "two"}), 30)
                    assert time.monotonic() - t0 < 15
                    assert res.is_error
                    msg = res.content[0].text
                    assert "store repo" in msg and "exited with code 3" in msg and "SETUP.md#servers" in msg
                    with pytest.raises(MCPError) as e:                 # still alive; the next call gets one attempt too
                        await asyncio.wait_for(s.list_tools(), 30)
                    assert "store repo" in str(e.value) and "SETUP.md#servers" in str(e.value)
        # one attempt per call, no loop — the first announced as a lost session, the second (no session ever
        # came of the failed attempt) as a missing connection
        assert len(_reconnect_lines(errlog)) == 1, errlog.read_text()
        assert len([l for l in errlog.read_text().splitlines() if "no server connection — trying again" in l]) == 1
    finally:
        server.stop(store)                         # also one that is still loading and does not answer yet


async def test_a_healthy_session_makes_no_reconnect_attempt(tmp_home, tmp_path, free_port):
    """Control: calls on a live server all arrive on the one MCP session the launcher opened, and nothing is announced."""
    repo, store = _linked_store(tmp_path, free_port)
    errlog = tmp_path / "launcher.stderr"
    try:
        with open(errlog, "w") as err:
            async with stdio_client(launcher_params(repo, tmp_home), errlog=err) as (rd, wr):
                async with ClientSession(rd, wr) as s:
                    await s.initialize()
                    first = await _session_seen_by_the_server(s)
                    assert (await s.call_tool("memory_ping", {"text": "one"})).content[0].text == "pong:one"
                    assert [t.name for t in (await s.list_tools()).tools] == ["memory_ping", "memory_slow", "memory_session"]
                    assert await _session_seen_by_the_server(s) == first
        assert _reconnect_lines(errlog) == [], errlog.read_text()
    finally:
        server.stop(store)


async def test_concurrent_calls_that_lose_the_session_share_one_reconnect(tmp_home, tmp_path, free_port, monkeypatch):
    """Parallel tool calls both find the session gone: one reconnect, both served — the second must take
    the first's fresh connection, never tear it down over its own loss of the OLD one."""
    repo, store = _linked_store(tmp_path, free_port)
    errlog = tmp_path / "launcher.stderr"
    monkeypatch.setattr(server, "server_command", lambda s: [sys.executable, FAKE])
    try:
        with open(errlog, "w") as err:
            async with stdio_client(launcher_params(repo, tmp_home), errlog=err) as (rd, wr):
                async with ClientSession(rd, wr) as s:
                    await s.initialize()
                    first = await _session_seen_by_the_server(s)
                    assert server.stop(store)
                    server.ensure_up(store)
                    a, b = await asyncio.gather(s.call_tool("memory_ping", {"text": "a"}),
                                                s.call_tool("memory_ping", {"text": "b"}))
                    assert [a.content[0].text, b.content[0].text] == ["pong:a", "pong:b"], (a, b)
                    second = await _session_seen_by_the_server(s)
                    assert second != first
                    assert await _session_seen_by_the_server(s) == second      # and it stayed
        assert len(_reconnect_lines(errlog)) == 1, errlog.read_text()
    finally:
        server.stop(store)


async def test_a_failure_without_text_is_named_by_its_type_on_stderr(tmp_home, tmp_path, monkeypatch, capsys):
    """anyio's stream errors (the shapes a dying connection raises) have an empty str(); both connect-task
    failure lines must then carry the type name — a line that names a blank failure is silent in spirit."""
    import anyio
    from slopymemory.launcher import Launcher
    repo = tmp_path / "repo"; repo.mkdir()
    store = Store(name="blank", dialect="coding", port=8782, database="x", postgres="system"); store.save()
    r = Registry.load(); r.link(repo, "blank"); r.save()
    monkeypatch.setenv("SLOPYMEM_CWD", str(repo))

    def broken(store):
        raise anyio.BrokenResourceError()
    monkeypatch.setattr(server, "ensure_up", broken)
    launcher = Launcher()
    await launcher.connect(store)                                  # a connection that fails
    err = capsys.readouterr().err
    line = [l for l in err.splitlines() if "store blank" in l][-1]
    assert "BrokenResourceError" in line and "SETUP.md#servers" in line, err
    assert "BrokenResourceError" in launcher.failure

    launcher = Launcher()
    launcher.closing.set()                                         # a connection released while it was closing
    await launcher.connect(store)
    err = capsys.readouterr().err
    line = [l for l in err.splitlines() if "store blank" in l][-1]
    assert "did not close cleanly (BrokenResourceError)" in line, err


async def test_the_first_tool_reply_of_a_session_carries_the_update_notice_once(tmp_home, tmp_path, free_port):
    import json, time
    from slopymemory import updates
    repo = tmp_path / "repo"; repo.mkdir()
    Store(name="repo", dialect="coding", port=free_port, database="x", postgres="system").save()
    r = Registry.load(); r.link(repo, "repo"); r.save()
    updates.write_install(tmp_path, [], True, None)                     # no remote: the background check does nothing
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "999.0.0", "error": None}))
    try:
        async with stdio_client(launcher_params(repo, tmp_home)) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                first = await s.call_tool("memory_ping", {"text": "a"})
                second = await s.call_tool("memory_ping", {"text": "b"})
        texts = [c.text for c in first.content]
        assert texts[0] == "pong:a" and "999.0.0 is available" in texts[-1] and "slopymem update" in texts[-1]
        assert [c.text for c in second.content] == ["pong:b"]
    finally:
        server.stop(Store.load("repo"))


async def test_no_notice_when_the_check_is_off(tmp_home, tmp_path, free_port):
    import json, time
    from slopymemory import updates
    repo = tmp_path / "repo"; repo.mkdir()
    Store(name="repo", dialect="coding", port=free_port, database="x", postgres="system").save()
    r = Registry.load(); r.link(repo, "repo"); r.save()
    updates.write_install(tmp_path, [], False, None)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "999.0.0", "error": None}))
    try:
        async with stdio_client(launcher_params(repo, tmp_home)) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                assert [c.text for c in (await s.call_tool("memory_ping", {"text": "a"})).content] == ["pong:a"]
    finally:
        server.stop(Store.load("repo"))


async def test_memory_inits_reply_never_carries_the_notice_and_the_next_store_call_does(tmp_home, tmp_path):
    import json, time
    from slopymemory import updates
    repo = tmp_path / "fresh"; repo.mkdir()
    updates.write_install(tmp_path, [], True, None)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "999.0.0", "error": None}))
    try:
        async with stdio_client(launcher_params(repo, tmp_home, SLOPYMEM_FAKE_PG="1")) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                init = await s.call_tool("memory_init", {"name": "fresh", "dialect": "coding"})
                assert all("is available" not in c.text for c in init.content)
                first = await s.call_tool("memory_ping", {"text": "a"})
                assert "999.0.0 is available" in first.content[-1].text
    finally:
        if Store.exists("fresh"):
            server.stop(Store.load("fresh"))


def test_a_long_init_description_is_cut_to_the_cap_with_a_mark_not_silently():
    from slopymemory.launcher import fit_description
    short = "x" * 100
    assert fit_description(short) == short
    long = "y" * 5000
    out = fit_description(long)
    assert len(out) <= 2048 and out.endswith("… (cut to fit the 2,048-character limit — run `slopymem doctor`)")


async def test_the_launcher_hashes_files_relative_to_the_project_root(tmp_home, tmp_path, free_port):
    import hashlib, json
    repo, store = _linked_store(tmp_path, free_port)
    (repo / "src").mkdir(); (repo / "src" / "a.py").write_bytes(b"print(1)\n")          # the hash is of the bytes: no CRLF on Windows
    try:
        async with stdio_client(launcher_params(repo / "src", tmp_home, FAKE_MCP_FILES="new")) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                res = await s.call_tool("memory_save", {"text": "x", "files": [{"path": "src/a.py"}]})
                plain = await s.call_tool("memory_save", {"text": "x"})
                gone = await s.call_tool("memory_retrieve", {"query": "q", "files": [{"path": "no.py"}]})
                bad = await s.call_tool("memory_save", {"text": "x", "files": [{"path": "no.py"}]})
        assert json.loads(res.content[0].text)["files"] == [
            {"path": "src/a.py", "sha256": hashlib.sha256(b"print(1)\n").hexdigest()}]
        assert json.loads(plain.content[0].text)["files"] is None
        assert json.loads(gone.content[0].text)["files"] == [{"path": "no.py", "sha256": None}]
        assert bad.is_error and "no.py" in bad.content[0].text
    finally:
        server.stop(store)


async def test_files_to_an_older_store_server_are_refused_with_the_restart(tmp_home, tmp_path, free_port):
    repo, store = _linked_store(tmp_path, free_port)
    (repo / "a.py").write_text("a")
    try:
        async with stdio_client(launcher_params(repo, tmp_home, FAKE_MCP_FILES="old")) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                res = await s.call_tool("memory_save", {"text": "x", "files": [{"path": "a.py"}]})
                ok = await s.call_tool("memory_save", {"text": "x"})
        assert res.is_error and "older" in res.content[0].text and f"slopymem stop {store.name}" in res.content[0].text
        assert not ok.is_error
    finally:
        server.stop(store)


async def test_takes_files_is_rechecked_per_upstream_session():
    """A yes is kept for the session it was read on; a new session is asked again."""
    from types import SimpleNamespace as T
    from slopymemory import anchors
    from slopymemory.launcher import Launcher
    launcher = Launcher()
    launcher.store = T(name="s")
    asked = []

    def session():
        async def list_tools():
            asked.append(1)
            return T(tools=[T(name=n, input_schema={"properties": {"files": {}}}) for n in anchors.TOOLS])
        async def call_tool(name, args):
            return "ok"
        return T(list_tools=list_tools, call_tool=call_tool)
    first, second = session(), session()
    assert await launcher._call_anchored(first, "memory_save", {}) == "ok"
    assert await launcher._call_anchored(first, "memory_save", {}) == "ok"
    assert await launcher._call_anchored(second, "memory_save", {}) == "ok"
    assert len(asked) == 2


async def test_the_registry_is_read_off_the_event_loop(monkeypatch, tmp_path):
    import threading
    from slopymemory import anchors, launcher as L
    seen = []

    class Reg:
        def root_of(self, cwd): return tmp_path
    monkeypatch.setattr(L.Registry, "load", staticmethod(lambda: seen.append(threading.current_thread()) or Reg()))
    monkeypatch.setattr(anchors, "fill", lambda tool, args, root: args)
    await L.Launcher()._anchor("memory_save", {"files": [{"path": "a"}]})
    assert seen and seen[0] is not threading.main_thread()


async def test_a_store_restarted_onto_older_code_refuses_files_rather_than_dropping_them(tmp_home, tmp_path, free_port, monkeypatch):
    import json
    repo, store = _linked_store(tmp_path, free_port)
    (repo / "a.py").write_text("a")
    monkeypatch.setattr(server, "server_command", lambda s: [sys.executable, FAKE])   # for the restart below
    try:
        async with stdio_client(launcher_params(repo, tmp_home, FAKE_MCP_FILES="new")) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                ok = await s.call_tool("memory_save", {"text": "x", "files": [{"path": "a.py"}]})
                assert not ok.is_error and json.loads(ok.content[0].text)["files"]
                assert server.stop(store)
                monkeypatch.setenv("FAKE_MCP_FILES", "old")
                server.ensure_up(store)                             # the same store, now on code without files
                res = await s.call_tool("memory_save", {"text": "x", "files": [{"path": "a.py"}]})
        assert res.is_error and "older" in res.content[0].text, res.content[0].text
    finally:
        server.stop(store)


async def test_a_store_restarted_onto_new_code_takes_files_without_another_restart(tmp_home, tmp_path, free_port, monkeypatch):
    """Refused once as an older server, the store is restarted onto code that takes files: the next files call goes
    through — the user is not told to restart again."""
    import json
    repo, store = _linked_store(tmp_path, free_port)
    (repo / "a.py").write_text("a")
    monkeypatch.setattr(server, "server_command", lambda s: [sys.executable, FAKE])   # for the restart below
    try:
        async with stdio_client(launcher_params(repo, tmp_home, FAKE_MCP_FILES="old")) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                refused = await s.call_tool("memory_save", {"text": "x", "files": [{"path": "a.py"}]})
                assert refused.is_error and "older" in refused.content[0].text
                assert server.stop(store)
                monkeypatch.setenv("FAKE_MCP_FILES", "new")
                server.ensure_up(store)                             # the same store, now on code that takes files
                res = await s.call_tool("memory_save", {"text": "x", "files": [{"path": "a.py"}]})
        assert not res.is_error, res.content[0].text
        assert json.loads(res.content[0].text)["files"][0]["path"] == "a.py"
    finally:
        server.stop(store)


# ---- every anchor of a retrieve answer is checked against the session's own project ----

def _anchored_answer(*files) -> dict:
    return {"status": "ok", "results": [{"memory_id": "m1", "score": 0.9, "text": "über", "files": list(files)}]}


def _as_the_server_sends(answer: dict) -> str:
    return pydantic_core.to_json(answer, indent=2).decode()


@pytest.mark.parametrize("structured", ["", "1"])
async def test_an_ordinary_retrieve_says_whether_each_anchored_file_is_unchanged_changed_or_gone(
        tmp_home, tmp_path, free_port, structured):
    repo, store = _linked_store(tmp_path, free_port)
    (repo / "src").mkdir(); a = repo / "src" / "a.py"; a.write_bytes(b"one\n")
    ref = {"path": "src/a.py", "sha256": hashlib.sha256(b"one\n").hexdigest()}
    canned = tmp_path / "answer.json"; canned.write_text(json.dumps(_anchored_answer(ref)), encoding="utf-8")
    seen = []
    try:
        async with stdio_client(launcher_params(repo / "src", tmp_home, FAKE_MCP_ANSWER=str(canned),
                                                FAKE_MCP_STRUCTURED=structured)) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                for change in (lambda: a.write_bytes(b"two\n"), lambda: a.write_bytes(b"one\n"), a.unlink):
                    change()
                    res = await s.call_tool("memory_retrieve", {"query": "q"})
                    assert not res.is_error, res.content[0].text
                    seen.append(res)
        marks = [{"stale": True}, {"stale": False}, {"missing": True}]
        for res, mark in zip(seen, marks, strict=True):
            assert res.content[0].text == _as_the_server_sends(_anchored_answer({**ref, **mark}))
            assert res.structured_content == (json.loads(res.content[0].text) if structured else None)
    finally:
        server.stop(store)


async def test_a_retrieve_naming_the_path_gets_the_servers_answer_byte_for_byte(tmp_home, tmp_path, free_port):
    """The server marked the anchor from what the caller sent: the launcher's own look never contradicts it."""
    repo, store = _linked_store(tmp_path, free_port)
    (repo / "a.py").write_bytes(b"one\n")
    answer = _anchored_answer({"path": "a.py", "sha256": hashlib.sha256(b"one\n").hexdigest(), "stale": True})
    canned = tmp_path / "answer.json"; canned.write_text(json.dumps(answer), encoding="utf-8")
    try:
        async with stdio_client(launcher_params(repo, tmp_home, FAKE_MCP_ANSWER=str(canned))) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                res = await s.call_tool("memory_retrieve", {"query": "q", "files": [{"path": "a.py"}]})
        assert not res.is_error and res.content[0].text == _as_the_server_sends(answer), res.content[0].text
    finally:
        server.stop(store)


async def test_two_folders_linked_to_one_store_each_mark_against_their_own(tmp_home, tmp_path, free_port):
    repo, store = _linked_store(tmp_path, free_port)
    other = tmp_path / "other"; other.mkdir()
    r = Registry.load(); r.link(other, "repo"); r.save()
    (repo / "a.py").write_bytes(b"one\n"); (other / "a.py").write_bytes(b"two\n")
    ref = {"path": "a.py", "sha256": hashlib.sha256(b"one\n").hexdigest()}
    canned = tmp_path / "answer.json"; canned.write_text(json.dumps(_anchored_answer(ref)), encoding="utf-8")
    stale = []
    try:
        for folder in (repo, other):
            async with stdio_client(launcher_params(folder, tmp_home, FAKE_MCP_ANSWER=str(canned))) as (rd, wr):
                async with ClientSession(rd, wr) as s:
                    await s.initialize()
                    res = await s.call_tool("memory_retrieve", {"query": "q"})
                    stale.append(json.loads(res.content[0].text)["results"][0]["files"][0]["stale"])
        assert stale == [False, True]
    finally:
        server.stop(store)


def _answered_with(monkeypatch, cwd: Path, text: str, structured=None, is_error=False):
    """A launcher whose store server answers every call with this; no server runs."""
    from slopymemory import launcher as L
    launcher = L.Launcher()
    launcher.cwd, launcher._noticed = cwd, True
    result = types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                  structured_content=structured, is_error=is_error)

    async def session():
        return object()

    async def forward(fn):
        return result
    monkeypatch.setattr(launcher, "_session", session)
    monkeypatch.setattr(launcher, "_forward", forward)
    return lambda: launcher._on_call_tool(None, types.CallToolRequestParams(name="memory_retrieve",
                                                                            arguments={"query": "q"}))


async def test_a_failure_while_checking_leaves_the_servers_answer_untouched(tmp_home, tmp_path, monkeypatch):
    from slopymemory import anchors
    (tmp_path / "a.py").write_bytes(b"one\n")
    answer = _anchored_answer({"path": "a.py", "sha256": "f" * 64})
    call = _answered_with(monkeypatch, tmp_path, _as_the_server_sends(answer), answer)
    assert '"stale": true' in (await call()).content[0].text                    # it does check, without the fault

    call = _answered_with(monkeypatch, tmp_path, _as_the_server_sends(answer), answer)

    def boom(root, rel):
        raise MemoryError("injected")
    monkeypatch.setattr(anchors, "sha256_of", boom)
    res = await call()
    assert not res.is_error and res.content[0].text == _as_the_server_sends(answer)
    assert res.structured_content == answer


async def test_the_files_are_hashed_off_the_event_loop(tmp_home, tmp_path, monkeypatch):
    import threading
    from slopymemory import anchors
    seen = []
    monkeypatch.setattr(anchors, "sha256_of", lambda root, rel: seen.append(threading.current_thread()))
    await _answered_with(monkeypatch, tmp_path, _as_the_server_sends(_anchored_answer(_STALE_REF)))()
    assert seen and seen[0] is not threading.main_thread()


async def test_a_check_that_does_not_end_is_given_up_and_no_second_one_is_started(tmp_home, tmp_path, monkeypatch):
    """A file on a mount that stopped answering: the retrieve still answers, as the server did."""
    import threading, time
    from slopymemory import anchors, launcher as L
    monkeypatch.setattr(L, "MARK_WAIT_S", 0.5, raising=False)
    (tmp_path / "a.py").write_bytes(b"one\n")
    release, threads, real = threading.Event(), [], anchors.sha256_of

    def blocked(root, rel):
        threads.append(threading.current_thread())
        release.wait(8)
        return real(root, rel)
    monkeypatch.setattr(anchors, "sha256_of", blocked)
    unmarked = _as_the_server_sends(_anchored_answer(_STALE_REF))
    call = _answered_with(monkeypatch, tmp_path, unmarked)
    try:
        started = time.monotonic()
        res = await call()
        assert time.monotonic() - started < 3 and res.content[0].text == unmarked and not res.is_error
        assert threads[0].daemon, "a stuck check must not hold up the launcher's exit"
        started = time.monotonic()
        res = await call()
        assert time.monotonic() - started < 0.4 and res.content[0].text == unmarked
        assert len(threads) == 1, "a second check was started beside the stuck one"
    finally:
        release.set()
    await asyncio.to_thread(threads[0].join, 5)
    assert '"stale": true' in (await call()).content[0].text


async def test_retrieves_at_the_same_time_are_all_checked(tmp_home, tmp_path, monkeypatch):
    import time
    from slopymemory import anchors
    (tmp_path / "a.py").write_bytes(b"one\n")
    real = anchors.sha256_of
    monkeypatch.setattr(anchors, "sha256_of", lambda root, rel: time.sleep(0.05) or real(root, rel))
    call = _answered_with(monkeypatch, tmp_path, _as_the_server_sends(_anchored_answer(_STALE_REF)))
    assert all('"stale": true' in r.content[0].text for r in await asyncio.gather(call(), call(), call()))


@pytest.mark.parametrize("bound, value", [("MAX_BYTES", 4), ("MAX_PATHS", 1)])
async def test_an_anchor_past_a_bound_goes_out_unmarked(tmp_home, tmp_path, monkeypatch, bound, value):
    from slopymemory import anchors
    monkeypatch.setattr(anchors, bound, value)
    (tmp_path / "small").write_bytes(b"1234"); (tmp_path / "big").write_bytes(b"12345")
    refs = [{"path": "small", "sha256": "f" * 64}, {"path": "big", "sha256": "f" * 64}]
    res = await _answered_with(monkeypatch, tmp_path, _as_the_server_sends(_anchored_answer(*refs)))()
    assert not res.is_error
    assert json.loads(res.content[0].text)["results"][0]["files"] == [{**refs[0], "stale": True}, refs[1]]


async def test_an_answer_that_is_not_json_says_nothing_on_stderr(tmp_home, tmp_path, monkeypatch, capsys):
    call = _answered_with(monkeypatch, tmp_path, "Error: not JSON")
    assert (await call()).content[0].text == "Error: not JSON"
    assert "not checked" not in capsys.readouterr().err


_STALE_REF = {"path": "a.py", "sha256": "f" * 64}


@pytest.mark.parametrize("text, structured, is_error", [
    (_as_the_server_sends(_anchored_answer()), None, False),
    (_as_the_server_sends({"status": "ok", "results": []}), None, False),
    (_as_the_server_sends({**_anchored_answer(_STALE_REF), "status": "unavailable"}), None, False),
    (_as_the_server_sends(_anchored_answer(_STALE_REF)), None, True),
    ("Error: not JSON", None, False),
    ("[1, 2]", None, False),
    (_as_the_server_sends(_anchored_answer(_STALE_REF)), {"result": _anchored_answer(_STALE_REF)}, False),
], ids=["no-anchors", "empty", "unavailable", "error", "not-json", "not-an-object", "structured-differs"])
async def test_an_answer_with_nothing_to_check_goes_out_unchanged(tmp_home, tmp_path, monkeypatch, text, structured,
                                                                  is_error):
    res = await _answered_with(monkeypatch, tmp_path, text, structured, is_error)()
    assert res.content[0].text == text and res.structured_content == structured and res.is_error is is_error


# ---- --project: the harness names the folder the store is for, apart from the folder it starts the launcher in ----

def project_params(project: str, start: Path, tmp_home: Path, **extra_env) -> StdioServerParameters:
    env = {k: v for k, v in os.environ.items() if k != "SLOPYMEM_CWD"}
    env.update({"SLOPYMEM_HOME": str(tmp_home), "SLOPYMEM_SERVER_CMD": shlex.join([sys.executable, FAKE]), **extra_env})
    return StdioServerParameters(command=sys.executable, args=["-m", "slopymemory.launcher", "--project", project],
                                 env=env, cwd=str(start))


def _linked_repo(tmp_path: Path, port: int) -> tuple[Path, Path]:
    repo = tmp_path / "repo"; repo.mkdir()
    sandbox = tmp_path / "sandbox"; sandbox.mkdir()
    Store(name="repo", dialect="coding", port=port, database="x", postgres="system").save()
    r = Registry.load(); r.link(repo, "repo"); r.save()
    return repo, sandbox


async def _tool_names(params) -> list[str]:
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            return [t.name for t in (await s.list_tools()).tools]


@pytest.mark.parametrize("named", ["repo", "repo/", "repo/src"])
async def test_project_argument_picks_the_store_of_the_named_folder_not_the_start_folder(tmp_home, tmp_path,
                                                                                         free_port, named):
    repo, sandbox = _linked_repo(tmp_path, free_port)
    (repo / "src").mkdir()
    project = str(tmp_path / named)
    try:
        assert "memory_ping" in await _tool_names(project_params(project, sandbox, tmp_home))
    finally:
        server.stop(Store.load("repo"))


async def test_project_argument_beats_the_cwd_test_hook(tmp_home, tmp_path, free_port):
    repo, sandbox = _linked_repo(tmp_path, free_port)
    try:
        params = project_params(str(repo), sandbox, tmp_home, SLOPYMEM_CWD=str(sandbox))
        assert "memory_ping" in await _tool_names(params)
    finally:
        server.stop(Store.load("repo"))


async def test_project_folder_without_a_store_offers_memory_init_for_that_folder(tmp_home, tmp_path):
    repo = tmp_path / "fresh"; repo.mkdir()
    sandbox = tmp_path / "sandbox"; sandbox.mkdir()
    try:
        async with stdio_client(project_params(str(repo), sandbox, tmp_home, SLOPYMEM_FAKE_PG="1"),
                                errlog=open(os.devnull, "w")) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                assert [t.name for t in (await s.list_tools()).tools] == ["memory_init"]
                res = await s.call_tool("memory_init", {"dialect": "coding"})       # the name comes from the folder
                assert f"for {repo}" in res.content[0].text, res.content[0].text
        r = Registry.load()
        assert r.resolve(repo) == "fresh" and r.resolve(sandbox) is None
    finally:
        if Store.exists("fresh"):
            server.stop(Store.load("fresh"))


@pytest.mark.parametrize("kind", ["relative", "missing", "file"])
async def test_a_bad_project_value_fails_every_call_by_name(tmp_home, tmp_path, kind):
    from mcp.shared.exceptions import MCPError
    sandbox = tmp_path / "sandbox"; sandbox.mkdir()
    (sandbox / "repo").mkdir()                                  # a relative "repo" must NOT resolve against the start
    (tmp_path / "a.txt").write_text("x")
    value = {"relative": "repo", "missing": str(tmp_path / "nope"), "file": str(tmp_path / "a.txt")}[kind]
    async with stdio_client(project_params(value, sandbox, tmp_home, SLOPYMEM_FAKE_PG="1"),
                            errlog=open(os.devnull, "w")) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()                                # the handshake is still answered
            for call in (s.list_tools, s.list_prompts, s.list_resources):
                with pytest.raises(MCPError) as e:
                    await call()
                msg = str(e.value)
                assert "--project" in msg and value in msg and "SETUP.md#registry" in msg, msg
            # memory_init too: called directly, it must not create a store for the start folder
            res = await s.call_tool("memory_init", {"dialect": "coding"})
            assert res.is_error and "--project" in res.content[0].text, res.content[0].text
    assert Registry.load().resolve(sandbox) is None and not Store.exists("sandbox")


async def test_project_named_through_a_symlink_serves_the_same_store(tmp_home, tmp_path, free_port):
    repo, sandbox = _linked_repo(tmp_path, free_port)
    (tmp_path / "alias").symlink_to(repo, target_is_directory=True)
    try:
        assert "memory_ping" in await _tool_names(project_params(str(tmp_path / "alias"), sandbox, tmp_home))
    finally:
        server.stop(Store.load("repo"))



def _fake_slopymem(tmp_home: Path, tmp_path: Path) -> Path:
    """The venv's `slopymem` a launcher's exit would start: here it only records its arguments."""
    marker = tmp_path / "auto-runs"
    exe = tmp_home / "venv" / "bin" / "slopymem"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text(f'#!/bin/sh\necho "$@" >> "{marker}"\n')
    exe.chmod(0o755)
    return marker


async def _one_session(folder: Path, tmp_home: Path) -> None:
    params = launcher_params(folder, tmp_home, SLOPYMEM_PYTHON=str(tmp_home / "venv" / "bin" / "python"))
    async with stdio_client(params) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()


@task_gap("automatic updates on Windows are a later plan; the fake slopymem here is a shell script")
async def test_a_session_starts_one_automatic_run_only_when_it_is_on_and_a_newer_release_is_known(tmp_home,
                                                                                                    tmp_path):
    import json, time
    from slopymemory import updates
    folder = tmp_path / "fresh"; folder.mkdir()
    tmp_home.mkdir(parents=True, exist_ok=True)
    marker = _fake_slopymem(tmp_home, tmp_path)
    updates.write_install(tmp_path, [], True, None, auto_update=False)     # no remote: the background check does nothing
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "999.0.0", "error": None}))
    await _one_session(folder, tmp_home)
    await asyncio.sleep(1)
    assert not marker.exists()                                         # automatic updates off: nothing started
    updates.set_auto(True)
    await _one_session(folder, tmp_home)
    for _ in range(100):
        if marker.exists():
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(0.5)
    [line] = marker.read_text().splitlines()
    assert line.startswith("update --auto-run --after-pid ") and line.split()[-1].isdigit()
    assert (tmp_home / "logs" / "update.log").exists()


async def test_a_launcher_waits_while_an_update_holds_the_lock_and_proceeds_after(tmp_home, tmp_path):
    import threading, time
    from slopymemory import updates
    folder = tmp_path / "fresh"; folder.mkdir()
    tmp_home.mkdir(parents=True, exist_ok=True)
    held, release = threading.Event(), threading.Event()

    def hold():
        with updates.hold_update_lock() as got:
            assert got
            held.set()
            release.wait(10)
    th = threading.Thread(target=hold); th.start()
    try:
        held.wait(5)
        threading.Timer(2.0, release.set).start()
        t0 = time.monotonic()
        async with stdio_client(launcher_params(folder, tmp_home)) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                assert time.monotonic() - t0 >= 1.8                     # not answered while the update ran
                assert [t.name for t in (await s.list_tools()).tools] == ["memory_init"]
    finally:
        release.set(); th.join()


@pytest.mark.parametrize("spawned", [True, False])
async def test_the_run_waits_off_the_event_loop_says_a_timeout_and_spawns_at_start_or_else_at_the_end(
        tmp_home, tmp_path, monkeypatch, capsys, spawned):
    """At start, so a harness that kills its server at session end cannot prevent it; at the end only when the start
    did not spawn (a newer release found during the session)."""
    import contextlib, threading
    from slopymemory import launcher as L, updates
    folder = tmp_path / "fresh"; folder.mkdir()
    monkeypatch.setenv("SLOPYMEM_CWD", str(folder))
    order = []

    def wait(timeout_s=60):
        order.append(("wait", timeout_s, threading.current_thread() is threading.main_thread()))
        return False
    monkeypatch.setattr(updates, "wait_for_update", wait)
    monkeypatch.setattr(updates, "spawn_auto_run", lambda pid: order.append(("spawn", pid)) or spawned)

    @contextlib.asynccontextmanager
    async def fake_stdio():
        yield None, None
    monkeypatch.setattr(L, "stdio_server", fake_stdio)
    launcher = L.Launcher()
    real_resolve = launcher.resolve
    launcher.resolve = lambda: order.append(("resolve",)) or real_resolve()

    async def serve(read, write, options):
        order.append(("serve",))
    launcher.server.run = serve
    await launcher.run()
    spawn = ("spawn", os.getpid())
    assert order == [("wait", L.UPDATE_WAIT_S, False), spawn, ("resolve",), ("serve",), *([] if spawned else [spawn])]
    err = capsys.readouterr().err
    assert len([l for l in err.splitlines() if "update" in l and f"{L.UPDATE_WAIT_S}s" in l]) == 1, err



@task_gap("automatic updates on Windows are a later plan; the fake slopymem here is a shell script")
def test_a_harness_that_signals_its_server_at_session_end_still_got_its_one_automatic_run(tmp_home, tmp_path):
    """Claude Code ends a session with SIGINT, SIGTERM 0.1 s later, then a kill: nothing at exit is reached."""
    import json, signal, subprocess, time
    from slopymemory import updates
    folder = tmp_path / "fresh"; folder.mkdir()
    tmp_home.mkdir(parents=True, exist_ok=True)
    marker = _fake_slopymem(tmp_home, tmp_path)
    updates.write_install(tmp_path, [], True, None, auto_update=True)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "999.0.0", "error": None}))
    params = launcher_params(folder, tmp_home, SLOPYMEM_PYTHON=str(tmp_home / "venv" / "bin" / "python"))
    p = subprocess.Popen([params.command, *params.args], env=params.env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": types.LATEST_PROTOCOL_VERSION, "capabilities": {},
                           "clientInfo": {"name": "t", "version": "0"}}}
        p.stdin.write((json.dumps(init) + "\n").encode()); p.stdin.flush()
        assert b'"id":1' in p.stdout.readline().replace(b" ", b"")         # the handshake was answered
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists()                                             # spawned while the session is live
        p.send_signal(signal.SIGINT); time.sleep(0.1); p.send_signal(signal.SIGTERM)
        p.wait(10)
        time.sleep(0.5)
        [line] = marker.read_text().splitlines()
        assert line == f"update --auto-run --after-pid {p.pid}"
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()


def test_the_update_wait_stays_under_a_harness_mcp_start_timeout():
    """The handshake waits on it, and Claude Code gives an MCP server about 30 s to start: a longer wait loses the
    session its memory tools for the whole session, worse than starting during the update."""
    from slopymemory.launcher import UPDATE_WAIT_S
    assert UPDATE_WAIT_S < 30


@pytest.fixture(autouse=True)
def _backup_step_passes(fake_pg_dump):
    """These tests start stores that have no real database; the backup before a first start is not their subject."""
