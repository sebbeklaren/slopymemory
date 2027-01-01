# src/agent_memory/mcp/server.py
"""Host HTTP MCP server exposing memory_save / memory_retrieve over streamable-http.

Long-running so the nomic embedder loads once and stays warm. The DB connection is
PER-REQUEST (concurrency-safe — a single shared psycopg connection is not). The
nomic embedder + the m3 LiveStore (projector warm-loaded via `_store.warmup()`) load
once at startup and stay warm.
"""
import contextlib
import json
import os
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

import psycopg
from pgvector.psycopg import register_vector
from pydantic import Field

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from agent_memory import durability as du
from agent_memory.config import settings
from agent_memory.embed.nomic import NomicEmbedder
from agent_memory.guard import find_secret_in_save, kind_in_field, refusal_message
from agent_memory.mcp import handlers
from agent_memory.spaces import store as m3
from agent_memory.spaces.live_store_state import LiveStore, StoreMismatch
from slopymemory import platform_ops
from agent_memory.store import db

mcp = MCPServer("memory")

_embedder: NomicEmbedder | None = None
_store: "LiveStore | None" = None


REJECTED_MESSAGE = ("The database is up but rejected this save; it is kept on disk and tried again on the next call, and "
                    "if it is rejected again it moves to held-failed/ with the error. Tell the user. See SETUP.md#held")
HELD_MESSAGE = ("Saved to disk, not yet to the database; it will be written when the database is back. Tell the "
                "user. Fix: SETUP.md#postgres. To report it: slopymem doctor --report")
REFUSED_MESSAGE = ("The store's files and its database do not belong together, so nothing is read or written. A save made now "
                   "is kept on disk, not written to the database. Tell the user, with the error. See SETUP.md#one-server-per-store")
# One lock over hold -> save -> release, the drain and the session map. It is load-bearing: the MCP server runs
# synchronous tools in worker threads, so two calls can arrive together
_lock = threading.Lock()
# schema_ready: the schema-ensure ran on a successful connection (once per process — the server may start while
# the database is down). failing: the last database call failed; db-status.json follows every change.
_state = {"schema_ready": False, "failing": False}


def _connect() -> psycopg.Connection:
    """A short connect_timeout, so a database that hangs rather than refuses answers `held` promptly."""
    # connect_timeout bounds the connect; statement_timeout and keepalives bound a database that accepts the
    # connection and then stalls — either way the call ends in an OperationalError and the save answers `held`.
    conn = psycopg.connect(settings.database_url, autocommit=True, connect_timeout=3,
                           options="-c statement_timeout=15000", keepalives=1, keepalives_idle=5,
                           keepalives_interval=2, keepalives_count=3,
                           **platform_ops.pg_password(settings.database_url))   # a passfile, read in Python (Windows)
    try:
        register_vector(conn)
        if not _state["schema_ready"]:
            _ensure_schema(conn)
            _state["schema_ready"] = True
    except BaseException:
        conn.close()
        raise
    return conn


def _mark_safely(ok: bool, err: str | None = None, refused: bool = False) -> str | None:
    """_mark, but a status file that cannot be written never changes the answer: the save's own file is what
    matters, and it is already on disk. Returns the file error, or None."""
    try:
        _mark(ok, err, refused)
        return None
    except OSError as e:
        _state["failing"] = not ok
        return du.clean_error(e)


def _mark(ok: bool, err: str | None = None, refused: bool = False) -> None:
    """Record the database state in db-status.json for `slopymem doctor` and `list`, which read files only. `refused`: the
    database answers, but it is not the one the store's files belong to."""
    now = datetime.now(timezone.utc).isoformat()
    if ok:
        if _state["failing"] or du.read_status(du.state_dir()) not in (None, {"state": "ok"}):
            du.write_status({"state": "ok"})
    else:
        prev = du.read_status(du.state_dir()) or {}
        held, failed = du.counts()
        state = "refused" if refused else "failing"
        du.write_status({"state": state, "error": err,
                         "since": prev.get("since") if prev.get("state") == state else now,
                         "last_seen": now, "held": held, "failed": failed})
    _state["failing"] = not ok


_recovered: dict | None = None              # the last drain's outcome, attached once to the next reply

UNAVAILABLE_MESSAGE = ("The memory database is not reachable; nothing can be retrieved. Tell the user. "
                       "Fix: SETUP.md#postgres. To report it: slopymem doctor --report")
HELD_FILES_MESSAGE = ("Saved to disk, not yet placed: a file of the store cannot be read or written now. It is tried again at the "
                      "next call. Tell the user, with the error. See SETUP.md#held")
FILES_MESSAGE = ("A file of the store cannot be read or written now, so nothing can be retrieved; it is tried again at the next "
                 "call. Tell the user, with the error. See SETUP.md#held")


def _drain(conn, skip: Path | None = None) -> None:
    """Held records in order, each through the same save path with its original id, time, session and fields. An
    already-committed id is released without being placed again; a connection error, or a store whose own files cannot be
    read or written, stops the drain (the rest stay, in order: it is not the record's fault); any other failure moves that record to held-failed/ with its error and the drain goes on."""
    global _recovered
    written, failed, errors = 0, 0, []

    def keep(path, err):
        nonlocal failed
        du.fail(path, err); failed += 1; errors.append(err)

    try:
        ids = du.held_ids()                            # listed once, kept current below — not once per record
        for path in du.held_paths():
            if path == skip:
                continue
            try:
                rec = du.load(path)
                if isinstance(rec, dict) and isinstance(rec.get("record"), dict) and "error" in rec:
                    rec = rec["record"]                 # a held-failed record moved back into held/ — the documented fix
                mid, text, now = rec["memory_id"], rec["text"], datetime.fromisoformat(rec["now"])
                if not isinstance(mid, str) or not isinstance(text, str):
                    raise TypeError("memory_id and text must be strings")
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                keep(path, du.clean_error(e))
                ids.discard(path.stem.split("-", 1)[-1])   # gone from held/: a later record may not count on it
                continue
            if mid in {b[0] for b in getattr(_store, "_buffer", ())} or LiveStore._has_row(conn, mid):
                du.release(path); ids.discard(mid); continue   # already buffered or committed: never placed twice
            _store.settle(conn)                        # after a fit that failed in this drain; its failure is not the record's
            try:
                out = handlers.memory_save(conn, _store, rec.get("session_key") or "default", text,
                                           rec.get("scope"), rec.get("thread"), rec.get("facets"),
                                           rec.get("save_concepts"), rec.get("supersedes"), rec.get("files"),
                                           memory_id=mid, now=now, known_ids=ids - {mid})
            except (psycopg.OperationalError, OSError, StoreMismatch):
                raise
            except Exception as e:                      # noqa: BLE001 — every other failure is kept, never lost
                keep(path, du.clean_error(e)); ids.discard(mid); continue
            if out.get("status") in ("error", "noop"):
                keep(path, out.get("note", out.get("status"))); ids.discard(mid); continue
            du.release(path); written += 1; ids.discard(mid)
    finally:                                   # a connection lost mid-drain still reports what was written before it
        if written or failed:
            prev = _recovered or {"written": 0, "failed": 0, "failed_errors": []}
            _recovered = {"written": prev["written"] + written, "failed": prev["failed"] + failed,
                          "failed_errors": prev["failed_errors"] + errors}


def _prepare(conn, skip: Path | None = None) -> None:
    """At the start of every tool call: decide what a buffer file left by an earlier server means, drain what is held,
    then run a pre-warm fit a failure deferred. In this order: a held save must not be placed on an undecided store."""
    _store.settle(conn)
    if du.held_paths():
        _drain(conn, skip)
    _store.retry_fit(conn)


def _with_recovered(out: dict) -> dict:
    global _recovered
    if _recovered is not None:
        out, _recovered = {**out, "recovered": _recovered}, None
    return out


def _held_reply(memory_id: str, err: str, message: str = HELD_MESSAGE) -> dict:
    return {"status": "held", "memory_id": memory_id, "held_count": du.counts()[0], "error": err,
            "message": message}


_log_lock = threading.Lock()     # tools run in worker threads: one record is one whole line, however long


def _log(record: dict) -> None:
    record["t"] = time.time()
    line = json.dumps(record) + "\n"
    path = Path(settings.mcp_invocation_log)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _log_lock, path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(line)


def _session_key_from_context(ctx: "Context | None") -> str:
    """Co-occurrence session key = the MCP session, derived SERVER-SIDE (session identity is
    infrastructure, never agent-supplied). A coding harness typically opens one MCP session per
    run (connected once at startup, reused), so the Mcp-Session-Id is stable per conversation/run and
    fresh per run. Primary: the `mcp-session-id` request header (the client sends it on every
    post-initialize call). Fallback, for a client that sends no session id: the request's ServerSession
    identity — in the v2 SDK a new object per request, so such a client's saves get no co-occurrence. NOTE (production follow-up): the LiveStore's in-memory {session_key: [nodes]} map
    grows one entry per run with no cleanup — fine at this scale; a long-lived deployment should evict on
    MCP-session-close. The co-occurrence EDGE lives in the DB (spawned at save-time), so retrieval
    needs no session key and cross-session reach is unaffected by eviction."""
    sid = None
    try:
        sid = ctx.request_context.request.headers.get("mcp-session-id")
    except Exception:
        sid = None
    if sid:
        return sid
    try:
        sess = getattr(ctx, "session", None)
    except Exception:              # the v2 Context raises outside a request instead of answering None
        sess = None
    return f"sess-{id(sess)}" if sess is not None else "default"


# Facets are a design-store aspect: a concept-primary (coding) store has no facet projectors, so it never asks for
# them — a model told to send facets sent a concept space as a facet key and was refused.
_FACETS = settings.m3_retrieval_mode != "concept_primary"
_SAVE_FACETS = (
    "For design/why memories, ALSO extract the memory's facets (function/feeling/fiction/"
    "player_facing — same aspect definitions as memory_retrieve's query_facets) and pass them "
    "as `facets`: the memory is then born multi-space (retrievable via any of its aspects), not "
    "semantic-only. Be NONE-honest — omit any aspect the memory is silent on. ") if _FACETS else ""
_RETRIEVE_FACETS = (
    "For design/why questions, extract the query's facets (function/feeling/fiction/player_facing "
    "— same aspect definitions as saving) and pass them as query_facets: in-distribution seeds "
    "massively outperform raw-text routing; omit facets the query is silent on. ") if _FACETS else ""
# The `files` parameters explain themselves in their own schema descriptions: the design dialect's retrieve
# description is already near the 2,048-character cap a harness cuts at.
_FILES_SAVE = (
    "Optional: the files this memory is about, as [{path, sha256?, line? | lines: [start, end]}], path relative to the "
    "project root. sha256 is filled in for you when omitted. Retrieval then finds the memory by path and says when a "
    "file has changed since.")
_FILES_RETRIEVE = (
    "Optional: [{path}] for files you are about to read, edit or audit. Memories anchored to them rank first, marked "
    "anchored. Every result's files lists its anchors, whether or not you named them; stale: true / missing: true "
    "means that file changed, or is gone or cannot be read, since the memory was saved: read the memory as possibly "
    "out of date, never as wrong.")


@mcp.tool(
    description=(
        "Save salient facts/decisions to long-term memory. Call this when the user states "
        "something worth remembering across sessions. `scope` optionally tags the memory (e.g. 'ops/auth'). Co-occurrence "
        "(facts saved together in one session) is tracked automatically — you do NOT supply a "
        "session id. Optionally tag the save with a short `thread` label for the design/rationale "
        "topic it belongs to (e.g. 'combat-weight'); saves sharing a thread are associated durably "
        "across sessions — keep threads narrow (one rationale unit per thread). "
        + _SAVE_FACETS +
        "ALSO extract the memory's typed CONCEPTS and pass `save_concepts=[[space,label],…]` — same "
        "dialect as retrieve's query_concepts — so the memory is immediately concept-retrievable. "
        "When the user explicitly confirms that this save CORRECTS a specific stored memory (one you "
        "quoted to them from retrieval), pass supersedes=<that memory_id>: the correction is durably bound "
        "and retrieval will thereafter attach the standing version to the old memory. Only on their "
        "explicit confirmation — never infer supersession yourself. "
        "Anchor a memory to the files it is about with `files` (see its description). "
        "Never save passwords, keys or tokens: a save that contains one is refused; save where the "
        "secret lives instead. "
        "Returns {status: saved|noop|buffered|refused|held}. "
        "`held` or `unavailable` means the memory database is down — tell the user and show the error."
    )
)
def memory_save(text: str, scope: str | None = None, thread: str | None = None,
                facets: dict[str, str] | None = None, save_concepts: list | None = None,
                supersedes: str | None = None,
                files: Annotated[list | None, Field(description=_FILES_SAVE)] = None,
                ctx: Context | None = None) -> dict:
    session_key = _session_key_from_context(ctx)   # server-derived from the MCP session — never agent-supplied
    hit = find_secret_in_save(text, thread, scope, facets, save_concepts, files)
    if hit is not None:
        # REFUSED, never redacted, before any connection is opened: a memory is repeated on every retrieval,
        # so a secret stored once is leaked forever. Every agent-supplied string is guarded (text, thread,
        # scope, facet values, concept labels). The log carries the KIND and the FIELD NAME only — no text,
        # no snippet, none of the other values — because the invocation log is itself a plain-text file that
        # outlives the session.
        secret, field = hit
        kind = kind_in_field(secret, field)
        _log({"tool": "memory_save", "session_key": session_key,
              "refused": "secret", "kind": kind, "field": field, "status": "refused"})
        return {"status": "refused", "reason": "secret", "kind": kind, "field": field,
                "message": refusal_message(secret, field)}
    try:
        noop = handlers.check_save(text, facets, supersedes, save_concepts, thread, scope, files)
    except handlers.BadArgument as e:
        raise ToolError(str(e)) from e
    if noop is not None:
        return noop
    mid, now = uuid.uuid4().hex, datetime.now(timezone.utc)
    with _lock:
        # Write first: from here on the save survives whatever the database does. An unwritable held/ raises
        # (the save fails loudly with that error, nothing is claimed).
        path = du.hold(du.record(mid, text, session_key, scope, now, thread, facets, save_concepts, supersedes, files))
        own = False                                # True only while this record's own save runs
        try:
            conn = _connect()
            try:
                _prepare(conn, skip=path)          # earlier held saves first: the order they were made in
                own = True
                out = handlers.memory_save(conn, _store, session_key, text, scope, thread, facets,
                                           save_concepts, supersedes, files, memory_id=mid, now=now,
                                           known_ids=du.held_ids() - {mid})
            finally:
                conn.close()
            own = False
            du.release(path)
            # a pre-warm fit the database could not finish: the save is safe in the buffer, the database is not fine
            _mark_safely(not out.get("fit_deferred"), out.get("fit_deferred"))
            out = _with_recovered(out)
        except (psycopg.Error, OSError, StoreMismatch) as e:        # OSError: a drain or status write failed — the save is on disk
            err = du.clean_error(e)
            # Rejected only when THIS record's save failed on its own (a bad value); anything in connecting, the schema,
            # the drain or a deferred fit is the database — a missing extension, lost privileges, a read-only server.
            down = not own or not isinstance(e, psycopg.Error) or isinstance(e, psycopg.OperationalError)
            refused = isinstance(e, StoreMismatch)
            _mark_safely(not down, None if not down else err, refused)
            message = (REFUSED_MESSAGE if refused else HELD_FILES_MESSAGE if isinstance(e, OSError)
                       else HELD_MESSAGE if down else REJECTED_MESSAGE)
            out = _with_recovered(_held_reply(mid, err, message))   # a partial drain before the fault is still reported
    _log({"tool": "memory_save", "session_key": session_key,
          # FULL text, not an 80-char snippet: a warm save's text is recoverable via memory_id, but
          # a BUFFERED save returns memory_id None, so its (text -> concepts) pair would survive only
          # in the WAL. Under a real-use harvest there is no re-run to recover it from.
          "memory_id": out.get("memory_id") or mid, "text": text or "",
          # Log the agent's extraction VERBATIM, not a count/keys summary: the (text -> concepts)
          # pairs cannot be reconstructed after the fact, so they are kept verbatim here so they can
          # be replayed (guarded by a regression test that asserts this field is logged verbatim).
          # Save-side concepts/facets are also persisted
          # (m3_concept_link, m3_facet), so this half is belt-and-braces; the query side (below) is
          # the irrecoverable one.
          "thread": thread or "", "facets": facets or None,
          "save_concepts": save_concepts or None,
          "supersedes": supersedes or "",
          "files": files or None,
          "status": out.get("status", ""), "note": out.get("note", "")})
    return out


@mcp.tool(
    description=(
        "Retrieve memories relevant to a query. Call this BEFORE answering anything that might "
        "have been remembered. Query as a NATURAL QUESTION (like asking a person), not keywords. "
        "Returns a RANKED GRADED SET (each hit: text + relevance score) to REASON OVER — not "
        "ground truth, and not a single answer: read it as core hits (top 2-3) plus connected "
        "reasons pulled in alongside — the tangential-looking results often carry the WHY. Weigh "
        "the set; never take just the top hit. Use k~8 for design/why questions (default 5 suits "
        "quick lookups). Empty results means nothing is known. "
        + _RETRIEVE_FACETS +
        "CONCEPT-PRIMARY mode: also extract the query's sparse typed CONCEPTS — the handful of things "
        "the query is ABOUT, each a short noun phrase typed by space (function/feeling/fiction/"
        "player_facing/semantic), NONE-honest (omit a space with nothing, never invent) — and pass as "
        "query_concepts, a list of [space, label] pairs. Extract MULTIPLE facets of the question, not "
        "just its headline, so the field lights every relevant concept. "
        "A result may carry superseded_by: the user has confirmed that memory CORRECTED — treat the "
        "attached standing version (full text included) as current and the result's own text as "
        "historical. superseded_by.conflict=true means the corrections disagree (reciprocal/divergent) "
        "— surface both candidates to the user to resolve; NEVER silently pick one. "
        "A result may also carry related: memories strongly tied to it (the same thread, or several shared "
        "concepts) that the query did not reach on its own — conventions and decisions that belong with it. "
        "Read them as part of the result; they are extra, never a replacement for one. "
        "`held` or `unavailable` means the memory database is down — tell the user and show the error."
    )
)
def memory_retrieve(query: str, k: int = 5,
                    query_facets: dict[str, str] | None = None,
                    query_concepts: list | None = None,
                    files: Annotated[list | None, Field(description=_FILES_RETRIEVE)] = None) -> dict:
    try:
        handlers.check_retrieve(k, query, query_facets, query_concepts, files)
    except handlers.BadArgument as e:
        raise ToolError(str(e)) from e
    with _lock:
        try:
            conn = _connect()
            try:
                _prepare(conn)
                out = handlers.memory_retrieve(conn, _store, query, k, query_facets=query_facets,
                                               query_concepts=query_concepts, files=files)
            finally:
                conn.close()
            _mark_safely(True)
        except (psycopg.Error, OSError, StoreMismatch) as e:
            err, refused = du.clean_error(e), isinstance(e, StoreMismatch)
            _mark_safely(False, err, refused)
            out = {"status": "unavailable", "results": [], "error": err, "held_count": du.counts()[0],
                   "message": REFUSED_MESSAGE if refused else FILES_MESSAGE if isinstance(e, OSError) else UNAVAILABLE_MESSAGE}
        held, failed = du.counts()
        if out["status"] != "unavailable" and (held or failed):
            out["incomplete"] = {"held": held, "failed": failed}
            out["incomplete_message"] = (f"{held} saved memories are waiting to be written and {failed} failed to be "
                                         "written; they are not searchable yet — see SETUP.md#held")
        out = _with_recovered(out)
    # THE IRRECOVERABLE HALF of the logged record: query_concepts / query_facets seed retrieval
    # and are then discarded — unlike the save side they are persisted NOWHERE. Logging len()/sorted()
    # instead of the values would destroy the (question -> extracted concepts) pair on every call —
    # the exact pair query-concept extraction depends on, and query-concept extraction is the
    # retrieval ceiling. Guarded by a regression test that asserts this field is logged verbatim.
    results = out.get("results", [])
    _log({"tool": "memory_retrieve", "query": query, "k": k,
          "query_facets": query_facets or None,
          "query_concepts": query_concepts or None,
          "files": files or None,
          # `returned` stays a flat id list — existing readers depend on it. `results` adds the
          # OUTCOME half: without the score, "was the right memory surfaced, and WHERE?" is
          # unanswerable after the fact, and a real-use harvest has no re-run. superseded_by is
          # recorded as a presence flag so the supersession behaviour is provable from the record
          # rather than from a transcript read.
          "returned": [r.get("memory_id") for r in results],
          "results": [{"memory_id": r.get("memory_id"), "score": r.get("score"),
                       "superseded_by": bool(r.get("superseded_by")),
                       **({"anchored": bool(r.get("anchored"))} if files else {})} for r in results]})
    return out


def _ensure_schema(conn: psycopg.Connection) -> None:
    """Idempotent boot-time schema-ensure. The m3 server writes EVERY memory to the m3_* tables (via
    the LiveStore), so it MUST ensure the m3 schema + seeded spaces — not only the legacy 768 schema.
    (The end-to-end run once hit `relation "m3_node" does not exist`: main() applied only db.apply_schema;
    the test conftest applied BOTH, masking the gap.) apply_schema is CREATE TABLE IF NOT EXISTS; seed_spaces is
    INSERT ... ON CONFLICT DO NOTHING — both safe to re-run on every boot."""
    db.apply_schema(conn)        # legacy 768 (kept — idempotent, harmless; mirrors conftest)
    m3.apply_schema(conn)        # m3 tables: m3_node, m3_synapse, m3_positive_link, m3_negative_link, m3_memory
    m3.seed_spaces(conn)         # the m3_space rows that m3_node.space_id references


EXIT_STORE_BUSY = 75       # another server holds the store; this one touched nothing (sysexits' "try again later")
LOCK_WAIT_S = 3.0          # a look at the lock holds it for an instant; Windows may free a killed holder's lock late


def _say(line: str) -> None:
    """Print a line that may hold a path: the log may be in a code page without its letters (Windows)."""
    enc = sys.stdout.encoding or "utf-8"
    print(line.encode(enc, "backslashreplace").decode(enc), flush=True)


def _take_the_store() -> None:
    """Hold the store's lock until this process ends, or end now. Everything a start does to a store (the buffer file,
    held saves, the fit, the schema) is safe for one server at a time only."""
    path = du.server_lock()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # The version the launcher started this server as: slopymemory.server.VERSION_ENV
        if platform_ops.hold_for_life(path, f"{os.getpid()} {os.environ.get('SLOPYMEM_SERVER_VERSION') or '?'}", LOCK_WAIT_S):
            return
        holder = (platform_ops.lock_state(path)[1].split() or ["unknown"])[0]
    except OSError as e:
        _say(f"memory server: the store's lock file {path} cannot be used ({e}); this server ends without touching the store")
        sys.exit(1)
    _say(f"memory server: another server of this store is running or starting (pid {holder}); this one ends without "
         "touching the store")
    sys.exit(EXIT_STORE_BUSY)


@contextlib.contextmanager
def _finished_before_a_stop():
    """A stop asked for meanwhile is acted on afterwards: a fit cut off between its commit and its files leaves a store
    that does not start, or places its memories twice. Windows ends a process without asking it."""
    asked, before = [], {}
    for s in (signal.SIGTERM, signal.SIGINT):
        before[s] = signal.signal(s, lambda *_: asked.append(1))
    try:
        yield
    finally:
        for s, how in before.items():
            signal.signal(s, how)
        if asked:                                    # also when the work failed: the caller would go on and serve
            print("memory server: asked to stop while it was starting; that work is over, this server ends", flush=True)
            sys.exit(0)


def main() -> None:
    """The server starts with the database down: saves are held and retrievals answer `unavailable` until it
    answers; the schema-ensure runs on the first successful connection."""
    global _embedder, _store
    _take_the_store()            # first: nothing of the store, and no model, before the lock
    _embedder = NomicEmbedder()  # load once, stay warm
    _store = LiveStore(_embedder)
    _store.say = lambda line: _say(f"memory server: {line}")
    try:
        _store.warmup()
        conn = _connect()
        try:
            with _lock, _finished_before_a_stop():
                _prepare(conn)
                _mark_safely(True)
        finally:
            conn.close()
    except StoreMismatch as e:
        _mark_safely(False, du.clean_error(e), refused=True)
        _say(f"memory server: {e}")
        sys.exit(1)
    except OSError as e:
        err = du.clean_error(e)
        _mark_safely(False, err)
        _say(f"memory server: a file of the store cannot be read or written ({err}); this server ends, start it again once it "
             "can — see SETUP.md#held")
        sys.exit(1)
    except psycopg.Error as e:
        err = du.clean_error(e)
        _mark(False, err)
        print(f"memory server: the database is not reachable at start ({err}); saves are held until it answers "
              "— see SETUP.md#postgres", flush=True)
    # session_idle_timeout=None: v1 never closed an idle session, and the Mcp-Session-Id is the co-occurrence key.
    mcp.run(transport="streamable-http", host=settings.mcp_host, port=settings.mcp_port, session_idle_timeout=None)


if __name__ == "__main__":
    main()
