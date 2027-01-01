# src/agent_memory/spaces/live_store_state.py
"""LiveStore: the one stateful unit for the live MCP memory server. Holds the (loaded/None) semantic
projector, the bootstrap buffer, and the in-memory {session_key: [semantic_node_id]} co-occurrence
map. save()/retrieve() orchestrate the warming-vs-warm logic; all placement/retrieval/edge logic
lives in the stateless spaces primitives (save_memory, retrieve_memories, coordinate_sources)."""
import contextlib
import json
import logging
import os
import re
import uuid
from pathlib import Path

import psycopg

from agent_memory.config import settings
from agent_memory.spaces import coordinate_sources as cs
from agent_memory.spaces.live_store import (AlreadyPlaced, save_memory, retrieve_memories, _memory_texts,
                                            thread_semantic_nodes, place_facets)
from agent_memory.spaces.concepts import place_text_concepts
from agent_memory.spaces.memory_supersession import note_memory_supersession, attach_supersessions
from agent_memory.spaces.related import attach_related
from agent_memory.spaces import file_refs
from agent_memory.spaces import early
from slopymemory import platform_ops

log = logging.getLogger(__name__)

# Multi-space retrieval: the four content-facet spaces whose per-space projectors seed a query alongside semantic.
_FACET_SPACES = ("function", "feeling", "fiction", "player_facing")


def load_facet_projectors(projector_dir: str) -> dict:
    """Load projector_<space>.pkl for each content-facet space present in `projector_dir`. Empty dir
    string -> {} (feature OFF). A missing file skips that space (logged); a corrupt one is handled by
    cs.load_projector (warn -> None -> skipped). Shared by LiveStore.warmup and the self-retrieval
    scan so the env-driven facet-seeding path loads ONE way (no duplicated loop, no signature change
    on the scan)."""
    out: dict = {}
    if not projector_dir:
        return out
    for space in _FACET_SPACES:
        try:
            proj = cs.load_projector(os.path.join(projector_dir, f"projector_{space}.pkl"))
        except OSError as e:                        # one space less in a search; nothing is fitted in its place
            log.warning("facet projector for space=%s cannot be read: %s", space, e)
            proj = None
        if proj is None:
            log.info("facet projector absent for space=%s in %s — space skipped", space, projector_dir)
        else:
            out[space] = proj
    return out


def _normalize_thread(thread) -> str | None:
    """strip+lowercase; empty/whitespace ⇒ absent. A CONTENT tag, never a session id."""
    if not isinstance(thread, str):
        return None
    t = thread.strip().lower()
    return t or None


class StoreMismatch(RuntimeError):
    """The store's files and the database it was given do not belong together; nothing was changed. One line."""


def _records_in(line: bytes) -> list[tuple[bytes, dict | None]]:
    """A line of the buffer file, cut at every place where a record begins, each piece with its record; None: not a whole
    one. Inside a text every quote is escaped, so these bytes can only be where a record begins."""
    def record(piece):
        try:
            return json.loads(piece)
        except ValueError:
            return None
    return [(p, record(p)) for p in re.split(rb'(?=\{"memory_id": ")', line) if p.strip()]


class LiveStore:
    def __init__(self, embedder, *, mode=None, bootstrap_n=None, projector=None, fit_fn=cs.fit_semantic):
        """bootstrap_n must be >= 4 for the default UMAP fit_fn (n_samples > dims=3); tests inject
        a stub fit_fn so smaller values are fine there."""
        self.embedder = embedder
        self.mode = mode or settings.m3_projector_mode
        self.bootstrap_n = bootstrap_n or settings.m3_bootstrap_n
        self.fit_fn = fit_fn
        self.projector = projector                 # None until warm
        self._buffer = []                          # [(memory_id, text, session_key, scope, timestamp, thread, facets, save_concepts, supersedes, files)]
        self._early_vectors = {}                   # memory_id -> document vector, for search before the fit (early.py)
        self._session_nodes = {}    # session_key -> [semantic node_id]; in-memory by design:
                                    # DB keeps memories+edges across restart, only interrupted-session linking is lost
        self._epi = cs.fixed_origin_episodic()
        self._unsettled = False                    # a buffer file whose saves the database may already have: `settle`
        self._wal_size = None                      # not None: a cut-off write is still in the buffer file, after this many bytes
        self.say = log.warning                     # where `settle` tells what it found and did (the server: its log)
        self.facet_projectors = {}                 # multi-space retrieval: {space: projector}; empty = feature OFF.
        self._facet_projectors_loaded = False      # load-once latch (warmup OR first retrieve)

    @property
    def warm(self) -> bool:
        return self.projector is not None

    def _ensure_facet_projectors(self) -> None:
        """Load the per-space facet projectors once (idempotent). Runs at warmup() AND lazily at first
        retrieve (so an injected-projector warm store — constructed without warmup — still picks them
        up). settings.m3_facet_projector_dir == "" -> feature OFF (leaves facet_projectors untouched,
        so a test may inject them directly). A missing projector_<space>.pkl skips that space (printed
        once); a corrupt one is handled by cs.load_projector (warn -> None -> skipped)."""
        if self._facet_projectors_loaded:
            return
        self._facet_projectors_loaded = True
        loaded = load_facet_projectors(settings.m3_facet_projector_dir)
        if loaded:                                   # empty dir -> preserve any test-injected projectors
            self.facet_projectors.update(loaded)
            log.info("loaded %d facet projector(s) from %s: %s",
                     len(loaded), settings.m3_facet_projector_dir, sorted(loaded))

    def warmup(self) -> None:
        """At server start, without the database: warm-load a persisted projector if present (survives restart); else for
        `fixed` mode fit once on the background corpus; `bootstrap` stays cold. A buffer file left by a restart before
        the fit is read (the buffered saves are real content, e.g. interview answers), and what it means is for the
        database to say, at the first connection: `settle`. `fixed` mode never buffers -> fail loud, don't guess."""
        from datetime import datetime
        self._ensure_facet_projectors()             # multi-space retrieval: independent of the semantic warm state
        wal = Path(settings.m3_buffer_path)
        if self.mode == "fixed" and wal.exists():
            raise RuntimeError(
                f"buffer WAL {wal} exists but mode=fixed never buffers — mode/state mismatch; "
                "refusing to guess (inspect + remove or replay manually)")
        if not wal.exists():
            loaded = cs.load_projector(settings.m3_projector_path)
            if loaded is not None:
                self.projector = loaded
                return
        if self.mode == "fixed":
            with open(settings.m3_background_corpus_path, encoding="utf-8") as f:
                bg = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
            self.projector = self.fit_fn(self.embedder, bg)
            cs.save_projector(self.projector, settings.m3_projector_path)
            return
        if wal.exists():                                        # recover
            self._unsettled = True
            seen, repeated = set(), 0
            for r in self._wal_read(wal):
                if r["memory_id"] in seen:                 # two servers at once (0.7.1 and older) drained one held save twice
                    repeated += 1
                    continue
                seen.add(r["memory_id"])
                self._buffer.append((r["memory_id"], r["text"], r["session_key"],
                                     r["scope"], datetime.fromisoformat(r["now"]), r.get("thread"),
                                     r.get("facets"),           # absent in WALs from before facets existed -> None
                                     r.get("save_concepts"),    # absent in pre-concept WALs -> None
                                     r.get("supersedes"),       # absent in pre-supersession WALs -> None
                                     r.get("files")))           # absent in pre-anchor WALs -> None
            if repeated:
                self.say(f"{wal}: {repeated} repeated line(s) of memories already in it are left out")

    def _next_id(self) -> str:
        return uuid.uuid4().hex          # process-restart-safe (a per-process counter collides on source_ref)

    def _wal_append(self, mid, text, session_key, scope, now, thread=None, facets=None,
                    save_concepts=None, supersedes=None, files=None) -> None:
        """Write-ahead one buffered save (pre-warm only): full record to disk BEFORE
        returning 'buffered', so a restart can never silently lose real content (including
        power loss, via fsync). B2: `facets` rides the record (backward-compatible — read with
        .get, like `thread`) so buffered saves place their facets at fit time, not just semantic.
        `save_concepts` rides the same way so buffered saves place their concepts at fit time too.
        `supersedes` rides the same way so a buffered correction's supersession link is written at
        fit time (after the target's row is replayed in)."""
        path = Path(settings.m3_buffer_path)
        os.makedirs(path.parent, exist_ok=True)
        self._wal_cut_back(path)                     # raises while it cannot: nothing is written behind a cut-off line
        line = json.dumps({"memory_id": mid, "text": text, "session_key": session_key,
                           "scope": scope, "now": now.isoformat(), "thread": thread,
                           "facets": facets, "save_concepts": save_concepts,
                           "supersedes": supersedes, "files": files},
                          ensure_ascii=False) + "\n"
        size = None
        try:
            with open(path, "ab") as f:
                size = f.seek(0, os.SEEK_END)        # of the file that is open: to ask for it by name can go wrong
                f.write(line.encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            if size is None:                         # not opened: nothing was written
                raise
            self._wal_size = size
            try:
                self._wal_cut_back(path)
            except OSError as e:
                self.say(f"{path}: a write failed and what it left cannot be taken back yet ({e}); nothing is added to the "
                         "file until it can, new saves wait in held/")
            raise

    def _wal_cut_back(self, path: Path) -> None:
        """Take a failed write back out of the buffer file."""
        if self._wal_size is not None:
            with contextlib.suppress(FileNotFoundError):
                os.truncate(path, self._wal_size)
            self._wal_size = None

    def _wal_read(self, wal: Path) -> list[dict]:
        """The records of the buffer file. This version confirms a save, and deletes its file in held/, only once its whole
        line with the line end is on disk; 0.7.1 and older wrote on behind whatever the last line was. So a line is one record,
        or several that such a version joined, whole ones and cut-off ones: every whole one is read, and each cut-off one is
        left out and said. A line with its line end that does not end in a whole record is neither: it raises, and the file
        stays as it is. The file is made to end with a whole line."""
        data = wal.read_bytes()
        *lines, last = data.split(b"\n")              # not splitlines: a text may hold U+2028 or U+0085
        found = []
        for n, line in enumerate(lines, 1):
            if line.strip():
                found += (pieces := _records_in(line))
                if pieces[-1][1] is None:
                    raise ValueError(f"{wal}: line {n} does not end in a whole record; nothing was changed")
        pieces = _records_in(last) if last.strip() else []
        found += pieces
        tail = 0                                      # the bytes behind the last whole record
        while pieces and pieces[-1][1] is None:
            tail += len(pieces[-1][0]); pieces = pieces[:-1]
        if tail:
            os.truncate(wal, len(data) - tail)
        if pieces:
            with open(wal, "ab") as f:
                f.write(b"\n"); f.flush(); os.fsync(f.fileno())
        for piece in (p for p, record in found if record is None):
            said = f"{wal}: a line cut off while it was written is left out; its save was not confirmed by this version. "
            mid = re.match(rb'\{"memory_id": "([\w-]+)"', piece)
            if mid is None:
                said += "Its memory id cannot be read, so whether it waits in held/ cannot be told"
            elif any((wal.parent / "held").glob(f"*-{mid[1].decode()}.json")):
                said += f"Memory id {mid[1].decode()}: it is still in held/"
            else:
                said += (f"Memory id {mid[1].decode()}: it is not in held/; if its call was answered, its text is in "
                         f"{settings.mcp_invocation_log}")
            self.say(said)
        return [record for _, record in found if record is not None]

    def _wal_clear(self) -> None:
        Path(settings.m3_buffer_path).unlink(missing_ok=True)
        self._wal_size = None

    def _place(self, conn, mid, text, session_key, scope, now, thread=None, facets=None,
               save_concepts=None, files=None):
        """Place one memory (semantic + episodic/project + co-occurrence wiring), then — B2 — persist
        + (iff projectors loaded) place its content facets, star-bound to the new semantic node, and —
        concept-primary — place/dedup/link the memory's typed concepts (768-cosine layer). Returns
        (ids, facets_placed, facets_deferred, concepts_placed). Shared by BOTH the warm path and the
        buffered fit-time replay, so facet + concept placement is identical on both routes."""
        if thread:
            # DB-backed durable wiring: the thread's existing members, regardless of session or
            # process lifetime. Looked up BEFORE save_memory inserts the new row (no self-edge).
            prior = thread_semantic_nodes(conn, thread)
        else:
            prior = list(self._session_nodes.get(session_key, []))
        ids = save_memory(conn, self.projector, self.embedder, self._epi, ref=mid, text=text,
                          timestamp=now, scope=scope, thread=thread,
                          prior_session_nodes=prior)
        placed, deferred = [], []
        if facets:                                             # the gate: no facets -> byte-identical
            placed, deferred = place_facets(
                conn, memory_id=mid, semantic_node_id=ids["semantic"], facets=facets,
                facet_projectors=self.facet_projectors, embedder=self.embedder,
                extractor_version=settings.m3_save_extractor_version)
        concepts_placed = 0
        if save_concepts:                                      # the gate: no concepts -> byte-identical
            concepts_placed = len(place_text_concepts(
                conn, mid, [tuple(c) for c in save_concepts], self.embedder))
        files_anchored = file_refs.write(conn, mid, files)       # no files -> nothing written
        return ids, placed, deferred, concepts_placed, files_anchored

    def _note_session(self, session_key, thread, semantic_node_id) -> None:
        """After a commit only: the in-memory session map must never name a node the database does not hold.
        Tagged saves never join the session clique — the thread IS their boundary."""
        if not thread:
            self._session_nodes.setdefault(session_key, []).append(semantic_node_id)

    @staticmethod
    def _has_row(conn, memory_id) -> bool:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM m3_memory WHERE memory_id = %s", (memory_id,))
            return cur.fetchone() is not None

    @staticmethod
    def _new_projector() -> Path:
        return Path(settings.m3_projector_path + ".new")

    def _in_database(self, conn) -> set:
        """Which of the buffer's memories have a row: a save is one transaction, so a row means it is placed."""
        with conn.cursor() as cur:
            cur.execute("SELECT memory_id FROM m3_memory WHERE memory_id = ANY(%s)", ([b[0] for b in self._buffer],))
            return {row[0] for row in cur.fetchall()}

    def settle(self, conn) -> None:
        """Make the store's files say what its database says, before anything else is done with a buffer that was read
        from disk, or whose fit failed. The fit writes the projector as `.new`, commits, gives it its name, and deletes the
        buffer file; a server can end after any of these steps, also of this one. Two servers at once (0.7.1 and older) could
        leave a buffer beside a projector too. One line says what was found and done.

        The kept projector is used, never a new fit where one loads: the same texts in the same order gave the same
        positions when measured, but in another order points moved by several times the width of the whole map, and
        another version of the libraries may move them too."""
        if not self._unsettled:
            return
        n, there = len(self._buffer), self._in_database(conn)
        projector, new = cs.load_projector(settings.m3_projector_path), False
        if projector is None and there:
            projector = cs.load_projector(str(self._new_projector()))
            new = projector is not None
        found = f"the saves buffered before the first fit: {n} in {settings.m3_buffer_path}, {len(there)} of them in the database"
        if projector is not None:
            if n and not there and conn.execute("SELECT 1 FROM m3_memory LIMIT 1").fetchone() is None:
                raise StoreMismatch(
                    f"{found}, which holds no memory at all, but the store has been fitted ({settings.m3_projector_path}): this "
                    "looks like another database, not like a crash; nothing was changed — see SETUP.md#one-server-per-store")
            self._place_buffer(conn, projector, new=new)
            self.say(f"{found}; " + (f"{n - len(there)} placed now with the store's projector" if n > len(there) else
                                     "the interrupted fit was complete") + "; the buffer file is deleted")
        elif there and n >= self.bootstrap_n:
            self._fit_and_place(conn)
            self.say(f"{found}, and no projector that can be read; fitted again and {n - len(there)} placed. The positions of the "
                     f"{len(there)} are right only if this fit equals the lost one")
        else:
            if not there:
                self._new_projector().unlink(missing_ok=True)   # of a fit that was never committed
            self._unsettled = False
            self.say(f"{found}; " + ("the first fit is due and is tried again now" if n >= self.bootstrap_n else
                                     f"they wait for the first fit, at {self.bootstrap_n}"))

    def _fit_and_place(self, conn) -> dict:
        """Fit the semantic projector on the buffered texts and place the buffer with it. The projector is on disk before
        the commit: after a crash it is found, not computed again (`settle` says why)."""
        projector = self.fit_fn(self.embedder, [b[1] for b in self._buffer])
        self._unsettled = True                       # until the end: a commit whose answer is lost may have happened
        cs.save_projector(projector, str(self._new_projector()))
        return self._place_buffer(conn, projector, new=True)

    def _place_buffer(self, conn, projector, *, new: bool) -> dict:
        """Replay every buffered save that the database does not have through _place (which places each memory's
        facets AND concepts too) — all in one transaction. The projector is adopted, its file named (`new`: it is still
        the `.new` one) and the buffer file cleared only after the commit; on any failure the store stays cold with the
        buffer whole, and the failure propagates. Returns {memory_id: (placed, deferred, concepts_placed,
        files_anchored)} so the triggering save() can report ITS own facet/concept placement accurately."""
        results: dict = {}
        sessions: list = []
        self.projector = projector                  # _place reads it during the replay
        try:
            with conn.transaction():
                there = self._in_database(conn)
                pending = []                         # supersession links, written after every buffered row exists
                for mid, text, session_key, scope, ts, thread, facets, save_concepts, supersedes, files in self._buffer:
                    if mid in there:
                        continue
                    try:
                        ids, placed, deferred, concepts_placed, files_anchored = self._place(
                            conn, mid, text, session_key, scope, ts, thread, facets, save_concepts, files)
                    except AlreadyPlaced:            # committed since the look above
                        continue
                    there.add(mid)
                    results[mid] = (placed, deferred, concepts_placed, files_anchored)
                    sessions.append((session_key, thread, ids["semantic"]))
                    if supersedes:
                        pending.append((mid, supersedes))
                for mid, sup in pending:
                    note_memory_supersession(conn, mid, sup)
            if new:
                platform_ops.replace_durably(self._new_projector(), Path(settings.m3_projector_path))
            else:
                self._new_projector().unlink(missing_ok=True)
            self._wal_clear()
        except BaseException:
            self.projector = None
            raise
        self._unsettled = False
        for session_key, thread, node in sessions:
            self._note_session(session_key, thread, node)
        self._buffer = []
        self._early_vectors = {}                    # early search is over; the full search has the memories now
        return results

    def retry_fit(self, conn) -> bool:
        """A fit deferred by a database failure runs at the next tool call. True when it placed the buffer."""
        self.settle(conn)
        if self.warm or len(self._buffer) < self.bootstrap_n:
            return False
        self._fit_and_place(conn)
        return True

    def save(self, conn, text, *, session_key, now=None, scope=None, memory_id=None, thread=None,
             facets=None, save_concepts=None, supersedes=None, known_ids=None, files=None) -> dict:
        """Optional `facets` = {content-space: text} (validated at the MCP boundary). When
        provided + warm, each facet is persisted (m3_facet) and placed into its space (iff its
        projector is loaded) + bound to the semantic node; the reply gains facets_placed /
        facets_deferred. facets=None/empty -> byte-identical to before facets existed (no facet keys in the reply).
        Buffered saves carry facets on the WAL and place them at fit time (reported deferred until the
        fit; the triggering warm-up save reports its actual placement).

        Concept-primary: optional `save_concepts` = list of [base_space, label] pairs (same dialect as
        retrieve's query_concepts). When provided the memory's typed concepts are placed/deduped/linked
        (768-cosine layer) so the save is immediately concept-retrievable; the reply gains
        concepts_placed = <n>. save_concepts=None/empty -> byte-identical (no concepts_placed key).
        Buffered saves carry save_concepts on the WAL and place them at fit time. `now` defaults to
        the current UTC instant when omitted.

        Supersession: optional `supersedes` = the memory_id of a stored memory this save corrects (on
        the user's explicit confirmation). FAIL-LOUD pre-check BEFORE any placement — the target must exist in
        m3_memory OR the current bootstrap buffer; an unknown/typo'd id returns {status: error} and
        NOTHING is saved (never a half-success). When it holds, the memory-level supersession link
        (by=this save, stale=target) is written — immediately on the warm path, or after the fit-time
        replay for a buffered save (so the buffered target's row exists first) — and the reply gains
        `supersedes`. None/empty -> byte-identical to a save without it."""
        self.settle(conn)                                      # a fit may have failed earlier in the same drain
        mid = memory_id or self._next_id()
        thread = _normalize_thread(thread)
        if not text or not text.strip():
            return {"status": "noop", "note": "empty input — nothing saved"}
        supersedes = supersedes.strip() if isinstance(supersedes, str) else None
        supersedes = supersedes or None
        if supersedes:                                          # fail-loud existence check, pre-placement
            buffered_ids = {b[0] for b in self._buffer} | set(known_ids or ())
            if supersedes not in buffered_ids:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM m3_memory WHERE memory_id = %s", (supersedes,))
                    if cur.fetchone() is None:
                        return {"status": "error",
                                "note": f"supersedes target {supersedes} not found — nothing saved"}
        if now is None:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc)
        if facets:
            self._ensure_facet_projectors()                    # load per-space projectors before placement
        if not self.warm and any(b[0] == mid for b in self._buffer):
            # the same record again (a held copy of a save the buffer already has): buffered once, never twice
            return self._buffered({})
        if not self.warm:                                       # bootstrap buffering
            # The file first: what is in the buffer counts as on disk, and its copy in held/ is deleted.
            self._wal_append(mid, text, session_key, scope, now, thread, facets, save_concepts,
                             supersedes, files)
            self._buffer.append((mid, text, session_key, scope, now, thread, facets, save_concepts,
                                 supersedes, files))
            if len(self._buffer) >= self.bootstrap_n:
                try:
                    results = self._fit_and_place(conn)         # writes buffered supersession links post-replay
                except psycopg.Error as e:                      # cold, buffer whole: retried at the next call
                    from agent_memory.durability import clean_error
                    return self._buffered({"fit_deferred": clean_error(e)})
                out = {"status": "saved", "memory_id": mid, "warmed": True}
                placed, deferred, concepts_placed, files_anchored = results.get(mid, ([], [], 0, 0))
                if supersedes:
                    out["supersedes"] = supersedes
                if facets:
                    out["facets_placed"] = placed
                    out["facets_deferred"] = deferred
                if save_concepts:
                    out["concepts_placed"] = concepts_placed
                if files:
                    out["files_anchored"] = files_anchored
                return out
            out = self._buffered({})
            if supersedes:                                      # recorded on the WAL, link written at fit
                out["supersedes"] = supersedes
            if facets:                                          # persisted on the WAL, not yet placed
                out["facets_placed"] = []
                out["facets_deferred"] = sorted(facets)
            if files:                                           # on the WAL, written at fit
                out["files_anchored"] = 0
                out["files_deferred"] = len(files)
            return out
        # A target known only as a held save has no row yet: the link is written when that save is drained (in
        # order, so before this one), never here where its foreign key would fail.
        pending = (supersedes if supersedes and supersedes in set(known_ids or ())
                   and not self._has_row(conn, supersedes) else None)
        try:
            with conn.transaction():                           # one save, one transaction
                ids, placed, deferred, concepts_placed, files_anchored = self._place(
                    conn, mid, text, session_key, scope, now, thread, facets, save_concepts, files)
                if supersedes and not pending:
                    note_memory_supersession(conn, mid, supersedes)
        except AlreadyPlaced:                                  # the same record again: its first save is the one kept
            return {"status": "saved", "memory_id": mid}
        self._note_session(session_key, thread, ids["semantic"])
        out = {"status": "saved", "memory_id": mid}
        if pending:
            out["supersedes_pending"] = pending
        elif supersedes:
            out["supersedes"] = supersedes
        if facets:
            out["facets_placed"] = placed
            out["facets_deferred"] = deferred
        if save_concepts:
            out["concepts_placed"] = concepts_placed
        if files:
            out["files_anchored"] = files_anchored
        return out

    def _buffered(self, extra: dict) -> dict:
        n = len(self._buffer)
        return {"status": "buffered", "warming": True, "count": n, "need": self.bootstrap_n, **extra,
                "message": early.save_message(n, self.bootstrap_n)}

    def retrieve(self, conn, query, k, *, query_facets=None, facets=None, epoch_range=None,
                 query_concepts=None, files=None, **kwargs) -> dict:
        if not self.warm:                           # before the fit: compare the question with each saved memory
            n = len(self._buffer)
            return {"status": "ok",
                    "results": early.search(self.embedder, self._buffer, self._early_vectors, query, k, files),
                    "early": {"memories": n, "full_search_at": self.bootstrap_n},
                    "message": early.message(n, self.bootstrap_n)}
        self._ensure_facet_projectors()             # lazy load for an injected-projector warm store
        # REVERSIBLE concept-primary switch: when the mode flag is on AND the caller supplied the
        # agent's query→concepts, retrieve as ONE activation field over concepts. The flag
        # defaulting to "memories" (or query_concepts absent) leaves the path below byte-identical —
        # the one-flag revert. retrieve_concept_primary already returns [{memory_id, score, text}].
        if settings.m3_retrieval_mode == "concept_primary" and query_concepts:
            from agent_memory.spaces.word_vote import retrieve_concept_primary
            results = retrieve_concept_primary(conn, self.embedder, query_concepts, k)
            results = file_refs.anchor(conn, results, files, k)    # before supersessions: a path-only hit gets them too
            return {"status": "ok", "results": attach_related(conn, attach_supersessions(conn, results),
                                                              settings.m3_related_per_result)}
        # query_facets (B1 enhancer): None -> raw-text fallback; dict (possibly {}) -> in-distribution
        # facet seeding (no raw-text facet transforms). `facets` is the legacy project/episodic knob.
        mems = retrieve_memories(conn, self.projector, self.embedder, query, k,
                                 query_facets=query_facets, facets=facets, epoch_range=epoch_range,
                                 facet_projectors=self.facet_projectors, **kwargs)
        texts = _memory_texts(conn, [m for m, _ in mems])
        if any(m not in texts for m, _ in mems):
            log.warning("retrieve: %d/%d results have no text row (pre-fix legacy data)",
                        sum(1 for m, _ in mems if m not in texts), len(mems))
        results = [{"memory_id": m, "score": round(s, 4), "text": texts.get(m)} for m, s in mems]
        results = file_refs.anchor(conn, results, files, k)
        return {"status": "ok", "results": attach_related(conn, attach_supersessions(conn, results),
                                                          settings.m3_related_per_result)}
