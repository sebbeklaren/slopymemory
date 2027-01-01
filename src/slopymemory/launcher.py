"""`slopymem-mcp`: the one MCP server every harness registers. Spawned per session in the project's
directory; resolves the directory to a store; starts the store's server on demand and WAITS for it;
bridges stdio ↔ the server's streamable HTTP. Holds no session state of its own. With no store
resolved it offers exactly one tool, `memory_init`, and switches to the store once it is provisioned.
A store server restarted or crashed under an open session is reconnected on the next call — the
harness keeps this process alive across that, so this process has to do it."""
from __future__ import annotations
import asyncio
import concurrent.futures
import json
import os
import shlex
import sys
import threading
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import TypeVar
import anyio
import mcp.types as types
import pydantic_core
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ToolsListChanged
from mcp.shared.exceptions import MCPError
from . import SERVER_NAME, anchors, embedded_pg, paths, server as srv, updates
from .embedded_pg import EmbeddedPostgres
from .provision import TEMPLATE_HINT, InitRefused, SystemPostgres, apply_init, choose_backend, plan_init
from .paths import ConfigError
from .registry import Registry
from .store import Store
from .usage_rules import USAGE_RULES, no_store_instructions

INIT_DESCRIPTION = (
    "This project has no memory store. Calling this creates one: a database and a state directory "
    "under ~/.slopymemory and a registry entry for this directory. Ask the user before calling it. "
    "name: defaults to the directory's name. dialect: 'coding' (default) or 'design'. "
    "postgres: 'system' or 'embedded' (default: the one named below).")


DESCRIPTION_CAP = 2048                  # Claude Code cuts a longer tool description from the end, silently
_CUT_MARK = "… (cut to fit the 2,048-character limit — run `slopymem doctor`)"


def fit_description(text: str) -> str:
    """memory_init's description carries a machine-specific sentence (which Postgres, or why none can be used) whose
    length we do not control; cut it ourselves, with a mark, rather than let a harness cut it without one."""
    return text if len(text) <= DESCRIPTION_CAP else text[:DESCRIPTION_CAP - len(_CUT_MARK)] + _CUT_MARK


# How long a starting launcher waits for an automatic update to finish. The handshake waits on it, and harnesses
# give an MCP server about 30 s to start (Claude Code): past that the session has no memory tools at all.
UPDATE_WAIT_S = 20
TEST_HOOKS = ("SLOPYMEM_FAKE_PG", "SLOPYMEM_CWD", "SLOPYMEM_SERVER_CMD")   # env-driven fakes the tests inject


class _FakePg:  # tests only (SLOPYMEM_FAKE_PG=1|cannot|broken): no database is created
    def database_exists(self, n): return False
    def create_database(self, n): pass
    def has_pgvector(self): return True

    def can_provision(self):
        mode = os.environ.get("SLOPYMEM_FAKE_PG")
        if mode == "broken":
            raise RuntimeError("psql: connection refused")
        return mode != "cannot"

    def describe(self): return "fake"


T = TypeVar("T")

MARK_WAIT_S = 2.0       # a retrieve waits at most this long for its anchored files to be checked


class SessionLost(Exception):
    """The upstream MCP session is gone: the store's server restarted or crashed under it."""


# The v2 SDK's error for a POST the server answered with 404: the server no longer knows the session id, i.e. it
# is a new process on the same port — a JSON-RPC INVALID_REQUEST with "Session not found" from the server's body,
# or "Session terminated" when the 404 carries none.
_SESSION_NOT_FOUND = -32600
# The SDK's answer to a call whose server went away while the call waited on it (the response stream ended, or
# resuming it failed). The server may have acted on the call before it went, so it is never retried.
_DROPPED = ("SSE stream ended without a response", "SSE stream ended and reconnection attempts were exhausted")


class CallDropped(Exception):
    """The server went away with this call in flight: the call may or may not have taken effect."""


def _lost(e: BaseException) -> bool:
    """Does this exception mean the upstream session is gone? Observed with the fake server killed
    mid-session: a new server on the same port → MCPError 'Session not found'; no server on the port →
    the transport's task group dies on the failed POST and every LATER call raises anyio's
    ClosedResourceError (the first one hangs instead — `_on` handles that). BrokenResourceError and
    CONNECTION_CLOSED are the SDK's other two names for the same state: the reader side gone, and the
    read stream closed under a pending request."""
    if isinstance(e, MCPError):        # both are the SDK's own synthetic errors: matched by code AND text, so an
        return (e.code, e.message) in (                  # upstream's genuine error with a shared code never reconnects
            (_SESSION_NOT_FOUND, "Session terminated"), (_SESSION_NOT_FOUND, "Session not found"),
            (types.CONNECTION_CLOSED, "Connection closed"))
    return isinstance(e, (anyio.ClosedResourceError, anyio.BrokenResourceError))


def _dropped(e: BaseException) -> bool:
    return isinstance(e, MCPError) and e.code == types.CONNECTION_CLOSED and e.message in _DROPPED


def _text(e: BaseException) -> str:
    """str(e), or the type's name when that is empty: anyio's stream errors carry no text, and an exception
    object is always truthy, so `e or …` would never reach the fallback."""
    return f"{e}" or type(e).__name__


def _cause(e: BaseException) -> BaseException:
    """anyio re-raises whatever leaves a task group inside an ExceptionGroup ("unhandled errors in a
    TaskGroup (1 sub-exception)"); the message the harness shows must be the cause, not the wrapper."""
    while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
        e = e.exceptions[0]
    return e


def project_folder(value: str) -> Path:
    """The folder `--project` names: absolute and an existing folder, else ValueError with the reason. Never resolved
    against the start folder — a harness that passes it starts the launcher somewhere else on purpose."""
    p = Path(value)
    why = ("is not an absolute path" if not p.is_absolute() else "does not exist" if not p.exists()
           else "is not a folder" if not p.is_dir() else None)
    if why:
        raise ValueError(f"--project {value} {why}; name the project folder by its absolute path — see SETUP.md#registry")
    return p.resolve()


class Launcher:
    def __init__(self, project: str | None = None) -> None:
        # The folder the store is for: --project when the harness names it (it may start the launcher in a folder of
        # its own), else the start folder. Store choice, the file-anchor root and memory_init all read self.cwd.
        self.cwd = Path(os.environ.get("SLOPYMEM_CWD", os.getcwd()))
        self.project_error: str | None = None
        if project is not None:
            try:
                self.cwd = project_folder(project)
            except ValueError as e:            # raised in run() like a registry typo: handshake answered, calls raise it
                self.project_error = str(e)
        self.store: Store | None = None
        self.upstream: ClientSession | None = None
        self.ready = asyncio.Event()           # a connect attempt has concluded (upstream set, or failure set)
        self.failure: str | None = None
        self.closing = asyncio.Event()         # releases the CURRENT upstream connection: shutdown, or a reconnect
        self.connect_task: asyncio.Task | None = None
        self._attempts = 0                     # connect attempts started; a call compares to see if one ran since it looked
        self._connected = False                # did the current attempt ever establish a session? (words the announcement)
        self._reconnecting = asyncio.Lock()    # concurrent callers that found the same loss share one attempt
        self._noticed = False                  # the update notice rides on this session's first tool reply only
        self._update_spawned = False           # the automatic run was started at this launcher's start
        self._takes_files: tuple[object, bool] | None = None   # (upstream session, whether its tools accept files)
        self._checking = asyncio.Lock()        # one check of anchored files at a time
        self._check: concurrent.futures.Future | None = None   # the last check; not done = still stuck past its time
        # At the listen-era protocol (the one Claude Code negotiates) a tools/list_changed reaches a client only over a
        # subscriptions/listen stream it opened, and listChanged is advertised only when that is served: without
        # this handler the tools memory_init brings never appear until the harness restarts.
        self.bus = InMemorySubscriptionBus()
        self.server = Server(SERVER_NAME, instructions=USAGE_RULES,
                             on_subscriptions_listen=ListenHandler(self.bus),
                             on_list_tools=self._on_list_tools, on_call_tool=self._on_call_tool,
                             on_list_prompts=self._on_list_prompts, on_list_resources=self._on_list_resources,
                             on_read_resource=self._on_read_resource)
        if active := [h for h in TEST_HOOKS if os.environ.get(h)]:
            # Never silent: with SLOPYMEM_FAKE_PG set, memory_init reports a store "created" with no
            # database behind it. A stray variable in a user's shell must announce itself.
            print(f"slopymem-mcp: TEST HOOK active: {', '.join(active)}", file=sys.stderr)
        if cmd := os.environ.get("SLOPYMEM_SERVER_CMD"):      # tests: a fake upstream
            srv.server_command = lambda store, _c=shlex.split(cmd): _c

    def _choose(self, requested: str | None = None):
        """Which Postgres `memory_init` uses — `provision.choose_backend`; the test fake stands in for the system
        one, in a world without the embedded one."""
        if os.environ.get("SLOPYMEM_FAKE_PG"):
            return choose_backend(_FakePg(), False, requested)
        return choose_backend(SystemPostgres(), embedded_pg.available(), requested)

    def _pg(self, backend: str):
        if os.environ.get("SLOPYMEM_FAKE_PG"):
            return _FakePg()
        return EmbeddedPostgres(paths.embedded_pg_dir()) if backend == "embedded" else SystemPostgres()

    @staticmethod
    def _backend_sentence(backend: str, note: str | None) -> str:
        where = f"the embedded Postgres under {paths.embedded_pg_dir()}" if backend == "embedded" else "the system Postgres"
        return f" It will use {where}." + (f" ({note})" if note else "")

    def resolve(self) -> Store | None:
        name = Registry.load().resolve(self.cwd)
        return Store.load(name) if name else None

    def _start_connecting(self, store: Store) -> None:
        """Run `connect()` as its OWN top-level task, never inline inside a request handler's task.
        anyio requires whatever task OPENS a cancel scope to be the one that CLOSES it; the upstream
        connection must outlive the single request (or the startup handshake) that triggers it, so it
        cannot be opened from within that request's own task and closed later from a different one
        (that raised "Attempted to exit a cancel scope in a different task than it was entered in" —
        found running this against the SDK's real streamable_http_client/ClientSession task groups).
        This task instead holds the connection open itself until its `closing` event is set — at
        shutdown, or by `_reconnect` when the connection has to be replaced."""
        self.store = store                     # known from here; `self.upstream` is the readiness signal
        self.closing = asyncio.Event()         # this connection's release
        self._attempts += 1
        self._connected = False
        self.connect_task = asyncio.create_task(self.connect(store, self.closing))

    def _superseded(self) -> bool:
        """Is the running connect task no longer the launcher's current one? (A replaced connection that
        was still opening, or whose close overran the deadline, must not write the launcher's state.)"""
        return self.connect_task is not None and self.connect_task is not asyncio.current_task()

    def _unreachable(self, what: str) -> str:
        store = self.store
        return f"store {store.name}: {what} — log: {store.log_file()} — see SETUP.md#servers"

    async def connect(self, store: Store, closing: asyncio.Event | None = None) -> None:
        """Start the server if needed, wait for it, open the upstream session, then hold it open
        until released — opened and closed by this same task. Errors are kept, not raised: the
        handshake with the harness has already been answered; tool calls report the failure."""
        closing = self.closing if closing is None else closing
        session = None
        try:
            await asyncio.to_thread(srv.ensure_up, store)
            async with streamable_http_client(f"http://127.0.0.1:{store.port}/mcp") as (read, write):
                async with ClientSession(read, write) as session:
                    try:                        # the port answering HTTP is not the handshake completing
                        await asyncio.wait_for(session.initialize(), srv.DEADLINE_S)
                    except TimeoutError:
                        raise srv.ServerNotUp(
                            f"store {store.name}: the server on port {store.port} answers HTTP but did not complete "
                            f"the MCP handshake within {srv.DEADLINE_S:.0f}s — log: {store.log_file()} — see SETUP.md#servers")
                    if not self._superseded():
                        self.upstream = session
                        self._connected = True
                        self.ready.set()
                        await closing.wait()           # keep the connection open until released
        except Exception as e:             # any failure is reported through the tools, never swallowed
            e = _cause(e)
            if closing.is_set():           # released on purpose (a reconnect, or shutdown) and the close itself failed —
                failure = f"store {store.name}: the released connection did not close cleanly ({_text(e)})"   # said,
                                                                                                    # but not a store failure
            else:
                # ServerNotUp already names the store, its log file and an anchor (see server.py); any
                # other exception (e.g. an httpx ConnectError from the streamable-http handshake) does not,
                # so it gets the same anchor here rather than surfacing as a bare, uninvestigable message.
                failure = f"{e}" if isinstance(e, srv.ServerNotUp) else (
                    f"store {store.name}: {_text(e)} — log: {store.log_file()} — see SETUP.md#servers")
            print(f"slopymem-mcp: {failure}", file=sys.stderr)
            if not self._superseded():
                self.failure = failure
                self.ready.set()
        finally:
            if self.upstream is session:   # whatever ended this task ended its session: never leave a dead one in place
                self.upstream = None

    async def _session(self) -> ClientSession | None:
        """The live upstream session, or None without a store (init mode, or a config failure — the
        handlers report those as before). With a store and no live session: a call that waited on the
        attempt in flight (the startup connect, or a reconnect another call began) takes its outcome; a
        call that finds an attempt already concluded in failure makes ONE new attempt of its own — the
        server may well be back by now — and raises the failure shape if it is not."""
        waited = not self.ready.is_set()
        await self.ready.wait()
        if self.upstream is None and self.store is not None:
            if waited:
                raise RuntimeError(self.failure or self._unreachable("no server connection"))
            await self._reconnect(self._attempts)
        return self.upstream

    async def _reconnect(self, seen: int) -> None:
        """Replace the upstream connection: release the connect task that holds it (the task that opened
        it closes it — the anyio rule), start a fresh one — `ensure_up` and the handshake, each bounded by
        DEADLINE_S exactly as at startup — and wait for its outcome: a live session, or the failure raised
        with the store, its log and the anchor. Announced on stderr once per attempt — as a lost session when
        the attempt being replaced had one, as "no server connection" when it never did (a startup failure, or
        a failed reconnect). `seen` is the
        attempt whose session the caller found lost: when a newer attempt has been made by the time the
        caller holds the lock, that attempt's outcome is the caller's — one attempt per call, never a
        loop, and never a healthy fresh connection torn down over a loss of the previous one."""
        async with self._reconnecting:
            if self._attempts == seen:
                store = self.store
                what = "server session lost — reconnecting" if self._connected else "no server connection — trying again"
                print(f"slopymem-mcp: store {store.name}: {what}", file=sys.stderr)
                self.closing.set()
                if self.connect_task is not None:
                    try:                        # bounded, as at shutdown: a wedged close must not hang the call
                        await asyncio.wait_for(self.connect_task, srv.DEADLINE_S)
                    except TimeoutError:
                        print(f"slopymem-mcp: store {store.name}: the lost connection did not close within "
                              f"{srv.DEADLINE_S:.0f}s; cancelling it — see SETUP.md#servers", file=sys.stderr)
                # Only now: the old task's close can itself fail (another call's request still in flight on
                # it — the SDK raises BrokenResourceError on teardown) and its except path then sets `ready`
                # and `failure`; both must be reset AFTER it has finished, or the wait below returns at once
                # with no session (observed with two calls losing the session together).
                self.ready.clear()
                self.upstream, self.failure = None, None
                self._start_connecting(store)
            await self.ready.wait()
            if self.upstream is None:
                raise RuntimeError(self.failure or self._unreachable("reconnect failed"))

    async def _forward(self, fn: Callable[[ClientSession], Awaitable[T]]) -> T:
        """One upstream call. A session the server has lost is reconnected once and the call retried
        once; a healthy session never reconnects; a session lost again at once is a failure, not a loop."""
        seen, session = self._attempts, self.upstream      # read together: the attempt this session came from
        try:
            return await self._on(session, fn)
        except SessionLost:
            await self._reconnect(seen)
            try:
                return await self._on(self.upstream, fn)
            except SessionLost as again:
                raise RuntimeError(self._unreachable(f"server session lost again right after reconnecting ({again})")) from again
        except CallDropped as e:            # not retried: the next call finds the loss and reconnects
            raise RuntimeError(self._unreachable(f"the server went away during this call, which was not retried "
                                                 f"and may or may not have taken effect ({e})")) from e

    async def _on(self, session: ClientSession, fn: Callable[[ClientSession], Awaitable[T]]) -> T:
        """Run one call on the session while watching the connect task that holds its connection. When the
        server has crashed, the call's own POST cannot connect, the transport's task group dies and that
        task ends — but the SDK leaves the request waiting forever (its pending-request cleanup runs under
        the same cancellation and is cancelled itself; observed with the fake server). So the connect task
        ending under a call is read as the loss, the call is abandoned and reported lost."""
        if session is None:                # gone between the caller's look and the call
            raise SessionLost("no live server session")
        holder = self.connect_task
        call = asyncio.ensure_future(fn(session))
        try:
            await asyncio.wait({call, holder} if holder is not None else {call}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not call.done():
                call.cancel()
                await asyncio.wait({call})
        if call.cancelled():
            raise SessionLost("the connection closed under the call")
        try:
            return call.result()
        except Exception as e:
            if _lost(e):
                raise SessionLost(_text(e)) from e
            if _dropped(e):
                raise CallDropped(_text(e)) from e
            raise

    async def _on_list_tools(self, ctx, params) -> types.ListToolsResult:
        if await self._session() is None:
            if self.failure:
                raise RuntimeError(self.failure)
            description = INIT_DESCRIPTION
            # The choice shells out to psql; with Postgres down or psql missing the check can raise
            # instead of returning False. That must not take memory_init off the list — the whole
            # point of the tool is to be there to explain the blocker — so it is guarded, and run off
            # the event loop. The description says which backend init will use, and why the system one
            # was passed over when it was.
            try:
                backend, note = await asyncio.to_thread(self._choose)
                description += self._backend_sentence(backend, note)
            except InitRefused as e:                  # neither backend: the message names both and the anchor
                description += f" NOTE: this machine cannot provision a store yet — {e}"
            except Exception as e:                    # a check that crashed rather than refused
                description += f" NOTE: this machine cannot provision a store yet — {TEMPLATE_HINT} (check failed: {e})"
            return types.ListToolsResult(tools=[types.Tool(name="memory_init", description=fit_description(description), inputSchema={
                "type": "object",
                "properties": {"name": {"type": ["string", "null"]},
                               "dialect": {"type": "string", "enum": ["coding", "design"], "default": "coding"},
                               "postgres": {"type": ["string", "null"], "enum": ["system", "embedded", None]}}})])
        return types.ListToolsResult(tools=(await self._forward(lambda u: u.list_tools())).tools)

    async def _on_call_tool(self, ctx, params) -> types.CallToolResult:
        """A failure is the tool's answer (isError with the message), as an MCP client expects from a tool — the
        upstream's own CallToolResult is passed through whole (isError and structuredContent preserved)."""
        name, arguments = params.name, params.arguments or {}
        try:
            if await self._session() is None:
                if self.project_error:             # a bad --project: memory_init must not provision the start folder
                    raise RuntimeError(self.project_error)
                if name != "memory_init":
                    raise RuntimeError(self.failure or f"no memory store for {self.cwd} — call memory_init first — see SETUP.md#registry")
                return types.CallToolResult(content=await self._init(arguments, ctx))
            if anchors.needs(name, arguments):
                arguments = await self._anchor(name, arguments)
                result = await self._forward(lambda u: self._call_anchored(u, name, arguments))
            else:
                result = await self._forward(lambda u: u.call_tool(name, arguments))
            if name == "memory_retrieve" and not result.is_error:
                result = await self._mark(result)
        except Exception as e:
            return types.CallToolResult(content=[types.TextContent(type="text", text=_text(e))], isError=True)
        if not self._noticed:
            self._noticed = True
            try:
                line = updates.notice()        # the cache only: never the network
            except Exception:                  # an optional notice must never break a tool call
                line = None
            if line:
                result.content = [*result.content, types.TextContent(type="text", text=line)]
        return result

    async def _anchor(self, name: str, arguments: dict) -> dict:
        """Fill the hashes a harness left out — the registry read and the hashing both off the event loop."""
        def fill() -> dict:
            root = Registry.load().root_of(self.cwd) or self.cwd
            return anchors.fill(name, arguments, root)
        return await asyncio.to_thread(fill)

    async def _mark(self, result: types.CallToolResult) -> types.CallToolResult:
        """The retrieve's answer with every anchor checked against this project's files (`anchors.mark`). The server's
        answer goes out untouched when there is nothing to add, when its structuredContent is not the same answer as
        its text, on any failure, and when the check takes longer than MARK_WAIT_S: a check never turns a retrieve
        into an error or holds it. It runs in a daemon thread of its own — a read on a mount that stopped answering
        never returns, and must neither fill the shared pool nor hold up the exit. While one is stuck, no other is
        started."""
        def mark() -> types.CallToolResult:
            block = result.content[0]
            try:
                payload = json.loads(block.text)
            except ValueError:                     # not a retrieve answer: nothing to check, nothing to say
                return result
            if result.structured_content not in (None, payload):
                return result
            marked = anchors.mark(payload, Registry.load().root_of(self.cwd) or self.cwd,
                                  max_bytes=anchors.MAX_BYTES, max_paths=anchors.MAX_PATHS)
            if marked == payload:
                return result
            text = pydantic_core.to_json(marked, indent=2).decode()          # as the server writes it
            return result.model_copy(update={
                "content": [block.model_copy(update={"text": text}), *result.content[1:]],
                "structured_content": None if result.structured_content is None else marked})

        def run(done: concurrent.futures.Future) -> None:
            try:
                done.set_result(mark())
            except BaseException as e:
                done.set_exception(e)

        async with self._checking:
            if self._check is not None and not self._check.done():
                print("slopymem-mcp: anchored files not checked: an earlier check has not ended", file=sys.stderr)
                return result
            self._check = done = concurrent.futures.Future()
            done.set_running_or_notify_cancel()    # giving up the wait must not cancel what the thread will set
            try:
                threading.Thread(target=run, args=(done,), daemon=True).start()
                return await asyncio.wait_for(asyncio.wrap_future(done), MARK_WAIT_S)
            except TimeoutError:
                print(f"slopymem-mcp: anchored files not checked: no answer from the disk in {MARK_WAIT_S:g}s",
                      file=sys.stderr)
            except Exception as e:
                if not done.done():                # the thread never started: nothing is stuck
                    done.set_exception(e)
                print(f"slopymem-mcp: anchored files not checked: {_text(e)}", file=sys.stderr)
            return result

    async def _call_anchored(self, session: ClientSession, name: str, arguments: dict):
        """A call carrying `files`, made only on a session whose server takes them — checked on the session the call
        actually goes out on, so a reconnect onto a restarted store (newer or older) is checked again. A yes is kept
        for its session; a no is asked again on every call."""
        if self._takes_files is None or self._takes_files[0] is not session or not self._takes_files[1]:
            self._takes_files = (session, anchors.server_takes_files((await session.list_tools()).tools))
        if not self._takes_files[1]:
            n = self.store.name if self.store else "?"
            raise RuntimeError(f"store {n} runs an older slopymemory that would drop `files` — restart it: "
                               f"slopymem stop {n} && slopymem start {n}")
        return await session.call_tool(name, arguments)

    async def _on_list_prompts(self, ctx, params) -> types.ListPromptsResult:
        if await self._session() is None:
            if self.failure:                # the same message on every surface the harness may read first
                raise RuntimeError(self.failure)
            return types.ListPromptsResult(prompts=[])
        return types.ListPromptsResult(prompts=(await self._forward(lambda u: u.list_prompts())).prompts)

    async def _on_list_resources(self, ctx, params) -> types.ListResourcesResult:
        if await self._session() is None:
            if self.failure:
                raise RuntimeError(self.failure)
            return types.ListResourcesResult(resources=[])
        return types.ListResourcesResult(resources=(await self._forward(lambda u: u.list_resources())).resources)

    async def _on_read_resource(self, ctx, params) -> types.ReadResourceResult:
        if await self._session() is None:
            raise RuntimeError(self.failure or f"no memory store for {self.cwd} — call memory_init first — see SETUP.md#registry")
        return await self._forward(lambda u: u.read_resource(params.uri))    # the upstream's result, passed through

    def _provision(self, args: dict) -> Store:
        """Choose the backend, plan, apply — psql and (for the embedded one) initdb + pg_ctl: off the event loop."""
        backend, _ = self._choose(args.get("postgres"))
        pg = self._pg(backend)
        plan = plan_init(self.cwd, args.get("name"), args.get("dialect", "coding"), pg, backend=backend)
        return apply_init(plan, pg)

    async def _init(self, args: dict, ctx) -> list[types.TextContent]:
        try:
            store = await asyncio.to_thread(self._provision, args)
        except InitRefused as e:
            raise RuntimeError(str(e)) from e
        self.ready.clear()
        self._start_connecting(store)          # own task — see _start_connecting's docstring
        await self.ready.wait()
        if self.upstream is None:
            raise RuntimeError(self.failure or "the store's server did not come up — see SETUP.md#servers")
        await ctx.session.send_tool_list_changed()      # handshake-era clients (the SDK drops it in the listen era)
        await self.bus.publish(ToolsListChanged())       # listen-era clients, over their subscriptions/listen stream
        return [types.TextContent(type="text", text=f"created store {store.name} for {self.cwd} "
                                  f"(database {store.database} on the {store.postgres} Postgres, port {store.port}); "
                                  f"the memory tools are now available")]

    async def run(self) -> None:
        # The daily update check (only if the user said yes at install): a daemon thread, never waited on — a tool
        # call reads whatever the cache says, so a slow network can never delay a reply.
        threading.Thread(target=updates.refresh, daemon=True).start()
        # An automatic update rebuilding the venv holds the lock: connect to a store only after it (Settled 2). Past
        # the bound, start anyway — a stuck update must not cost the session its memory.
        if not await anyio.to_thread.run_sync(updates.wait_for_update, UPDATE_WAIT_S):
            print(f"slopymem-mcp: an automatic update still held the lock after {UPDATE_WAIT_S}s; starting anyway",
                  file=sys.stderr)
        # Started now, not at exit: a harness ends a session with signals and a kill, so no exit code is sure to run.
        # The run waits on its own until no launcher is alive; one waiter at a time.
        self._update_spawned = await anyio.to_thread.run_sync(updates.spawn_auto_run, os.getpid())
        try:
            if self.project_error:                 # a bad --project: never fall back to the start folder
                raise ConfigError(self.project_error)
            store = self.resolve()
        except ConfigError as e:                   # a hand-edited registry/store.toml with a typo: the
            self.failure = str(e)                  # handshake is still answered; the tools raise the message
            self.ready.set()
            print(f"slopymem-mcp: {self.failure}", file=sys.stderr)
            store = None
        if store is not None:
            self._start_connecting(store)           # handshake first, the wait happens under the tools
        elif self.failure is None:
            self.ready.set()                       # init mode: answer immediately
            self.server.instructions = no_store_instructions(self.cwd)   # read at the handshake, which comes next
        try:
            async with stdio_server() as (read, write):
                # tools_changed=True: _init sends notifications/tools/list_changed once a store is
                # provisioned, so the capability advertised at initialize must say the tool list can
                # change — the default (False) would have every harness believe list_tools is static.
                init_options = self.server.create_initialization_options(NotificationOptions(tools_changed=True))
                await self.server.run(read, write, init_options)
        finally:
            self.closing.set()
            if self.connect_task is not None:
                try:                            # bounded: a wedged upstream must not keep the launcher alive
                    await asyncio.wait_for(self.connect_task, srv.DEADLINE_S)
                except TimeoutError:
                    name = self.store.name if self.store else "?"
                    print(f"slopymem-mcp: store {name}: the upstream connection did not close within "
                          f"{srv.DEADLINE_S:.0f}s; cancelling it — see SETUP.md#servers", file=sys.stderr)
            # A newer release the daily check found during this session (best effort: a killed launcher never gets here).
            if not self._update_spawned:
                updates.spawn_auto_run(os.getpid())


def main(argv: list[str] | None = None) -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="slopymem-mcp", description="the slopymemory MCP launcher (stdio)")
    ap.add_argument("--project", metavar="FOLDER",
                    help="the project folder the store is for, as an absolute path (default: the folder it starts in)")
    asyncio.run(Launcher(ap.parse_args(argv).project).run())


if __name__ == "__main__":
    main()
