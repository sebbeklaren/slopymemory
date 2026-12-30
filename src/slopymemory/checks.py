"""The one list of checks: `doctor` runs it, SETUP.md is generated from it. Each check names the
symptom an agent will be shown, what it verifies, the command that shows the same thing, the fix."""
from __future__ import annotations
import datetime as dt
import importlib.metadata as md
import json
import re
import shutil
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from . import embedded_pg, install_steps, paths, platform_ops, server as srv
from .embedded_pg import EmbeddedPostgres
from .harnesses import status as harness_status
from .provision import InitRefused, SystemPostgres, TEMPLATE_HINT
from .paths import ConfigError
from .registry import Registry
from .store import Store, all_stores, measure, store_problems

WARN_TOTAL_GB = 1.0
WARN_FREE_GB = 2.0


@dataclass
class Finding:
    ok: bool
    detail: str
    warn: bool = False      # passes, but the user should act: printed as WARN


@dataclass
class Check:
    id: str
    symptom: str          # what the user or agent sees
    verify: str           # what the check verifies, in prose
    command: str          # the shell command that shows the same thing
    fix: str
    run: Callable[[], Finding]


def _python() -> Finding:
    py = paths.venv_python()
    home, why = paths.home_and_why()
    if sys.version_info < (3, 13):
        return Finding(False, f"python {sys.version.split()[0]} < 3.13")
    if not py.exists():
        return Finding(False, f"venv python missing: {py}; home {home} ({why})")
    return Finding(True, f"{py} ({sys.version.split()[0]}); home {home} ({why})")


def _package() -> Finding:
    """The substrate ships inside the slopymemory distribution (src/agent_memory) — there is no separate
    `agent-memory` package to look up; what matters is that both import from this venv."""
    try:
        version = md.version("slopymemory")
    except md.PackageNotFoundError as e:
        return Finding(False, f"not installed: {e}")
    try:
        import agent_memory
    except ImportError as e:
        return Finding(False, f"slopymemory {version} but the substrate (agent_memory) does not import: {e}")
    return Finding(True, f"slopymemory {version}; substrate agent_memory {Path(agent_memory.__file__).parent}")


def _postgres() -> Finding:
    """Both backends, each when it matters: the embedded Postgres when its data dir exists or a store is on it; the
    system one when a store is on it, or when nothing else exists yet (a fresh machine: which one will `init` get?).
    A store whose backend cannot be reached is a FAIL naming the store. The doctor is read-only: an embedded cluster
    that is down is reported as down, never started to look inside."""
    stores = all_stores()
    on_embedded = [s for s in stores if s.postgres == "embedded"]
    on_system = [s for s in stores if s.postgres == "system"]
    pgdir = paths.embedded_pg_dir()
    parts, failures = [], []
    if pgdir.exists() or on_embedded:
        parts.append(_embedded_part(pgdir, on_embedded, failures))
    if on_system or not (pgdir.exists() or on_embedded):
        parts.append(_system_part(on_system, failures, fresh=not stores))
    if failures:
        detail = "; ".join(failures)              # a psql refusal already carries the anchor: not a second one
        return Finding(False, detail if "SETUP.md#postgres" in detail else detail + " — see SETUP.md#postgres")
    return Finding(True, "; ".join(parts))


def _embedded_part(pgdir: Path, on_it: list[Store], failures: list[str]) -> str:
    n = f"{len(on_it)} store(s)"
    if (reason := embedded_pg.unavailable_reason()) is not None:
        if on_it:
            failures.append(f"{', '.join(s.name for s in on_it)}: on the embedded Postgres, but {reason}")
        return f"embedded: unavailable — {reason}"
    if not pgdir.exists():                        # only reachable with a store on it
        failures.append(f"{', '.join(s.name for s in on_it)}: on the embedded Postgres, but its data dir {pgdir} does not exist")
        return f"embedded: no data dir at {pgdir}"
    epg = EmbeddedPostgres(pgdir)
    size = f"data {epg.data_size() / 2**20:.0f} MB"
    if not epg.is_running():
        return f"embedded: not running (starts with a store's server); pgvector available; {size}; {n}, databases not verified while down"
    try:
        if not epg.has_pgvector():
            failures.append("embedded Postgres is running without pgvector")
        for st in on_it:
            if not epg.database_exists(st.database):
                failures.append(f"{st.name}: database {st.database} missing on the embedded Postgres")
    except InitRefused as e:
        failures.append(f"embedded Postgres: {e}")
    return f"embedded: running; pgvector present; {size}; {n}"


def _system_part(on_it: list[Store], failures: list[str], fresh: bool) -> str:
    """The system Postgres as before. Its failure is a FAIL when a store depends on it, or when the machine has
    nothing else to provision with; otherwise it is said, and new stores go to the embedded one."""
    names = ", ".join(s.name for s in on_it)
    try:
        pg = SystemPostgres()
        if not pg.has_pgvector():
            raise InitRefused("pgvector is not available on this server")
        for st in on_it:
            if not pg.database_exists(st.database):
                failures.append(f"{st.name}: database {st.database} missing on the system Postgres")
        tpl, su, cdb, can = pg.template_exists(), pg.is_superuser(), pg.can_create_databases(), pg.can_provision()
        detail = (f"system: reachable; pgvector present; template {'yes' if tpl else 'no'}; superuser {'yes' if su else 'no'}; "
                  f"role can create databases: {'yes' if cdb else 'no'}")
        if not can:
            detail += (f"; NEW stores cannot be created on it yet — {TEMPLATE_HINT}"
                       + ("; new stores use the embedded Postgres" if embedded_pg.available() else ""))
        return detail
    except InitRefused as e:            # carries the tool's own stderr and the anchor
        why = str(e)
    except Exception as e:
        why = f"psql failed: {e} — is Postgres running and psql on PATH?"
    if on_it:
        failures.append(f"{names}: system Postgres: {why}")
    elif fresh and embedded_pg.available():
        return f"system: {why}; new stores use the embedded Postgres"
    elif fresh:
        failures.append(f"no Postgres can provision stores: system: {why}; embedded: {embedded_pg.unavailable_reason()}")
    return f"system: {why}"


def _model() -> Finding:
    """The embedder loads from exactly two DIRECTORIES in the Hugging Face cache and nothing else: the weights
    snapshot at the pinned revision (every stored coordinate was embedded with it) and the snapshot of the code
    repository its classes come from, at its own pin. No `refs/main`, no network. So the check is those two
    directories with their files — present: a server starts, online or offline; anything less: it does not.
    Another snapshot of the same model is not the model the stores were built with: loading it would shift every
    coordinate, so that is a FAIL naming the migration, not a warning."""
    try:
        from agent_memory.config import settings
    except ImportError as e:
        return Finding(False, f"the substrate (agent_memory) does not import, so the pins cannot be read: {e} — see SETUP.md#package")
    model, pin, code_pin = settings.embed_model, settings.embed_revision, settings.embed_code_revision
    where = install_steps.model_cache_dir(model)
    fetch = "run `slopymem install-model`"
    weights = install_steps.local_snapshot(model, pin)
    if weights is None:
        present = install_steps.cached_revisions(model)
        if not present:
            return Finding(False, f"{model} is not in {where} — {fetch} (once, about 0.5 GB); no server can start without it")
        others = ", ".join(r[:12] for r in present)
        return Finding(False, f"{where} holds revision(s) {others} but not the pinned {pin[:12]} the stores' coordinates were embedded with. "
                              f"Changing the model or its revision is a migration (every store re-embedded), not a config edit: "
                              f"{fetch} to fetch the pinned snapshot, or set AM_EMBED_REVISION only as part of that migration")
    if (gone := install_steps.missing_files(weights, install_steps.WEIGHT_FILES)):
        return Finding(False, f"{weights} is incomplete (an interrupted download?): missing {', '.join(gone)} — {fetch}")
    repos = install_steps.remote_code_repos(weights)
    for repo in repos:
        code = install_steps.local_snapshot(repo, code_pin)
        if code is None:
            return Finding(False, f"the model's code ({repo}) at its pinned revision {code_pin[:12]} is not in "
                                  f"{install_steps.model_cache_dir(repo)} — {fetch}; no server can start without it")
        if (gone := install_steps.missing_files(code, install_steps.code_files(weights))):
            return Finding(False, f"{code} is incomplete: missing {', '.join(gone)} — {fetch}")
    if (why := _loader_refusal(weights)) is not None:
        return Finding(False, f"the files are there, but the embedder's own resolution of the pinned snapshots refuses, so no server "
                              f"will start: {why}")
    code_note = f"; code {', '.join(repos)} at {code_pin[:12]}" if repos else ""
    return Finding(True, f"{model} at revision {pin[:12]} in {where}{code_note} — both snapshot directories complete and resolved by "
                         f"the embedder itself; servers start from them, online or offline")


def _loader_refusal(weights: Path) -> str | None:
    """The embedder's own offline resolution of both pinned snapshots — the first thing a server does, without the
    model load — or the message it refuses with. The file lists above are the doctor's view of "complete"; the hub's is
    its cached tree listing against what the loader asks for, and the two have disagreed (a snapshot fetched without
    the exported formats read as incomplete to a loader that asked for the whole tree). Only the loader's verdict
    predicts a server start. Delegates to `install_steps.loader_resolves` — the ONE definition `slopymem install-model`
    ends with too, so a snapshot this calls ready and that calls refused cannot happen."""
    from agent_memory.config import settings
    from agent_memory.embed.nomic import NomicEmbedder
    if (why := install_steps.loader_resolves(settings.embed_model, settings.embed_revision, "weights")) is not None:
        return why
    return install_steps.loader_resolves(NomicEmbedder._code_repo(str(weights)), settings.embed_code_revision, "code")


def _registry() -> Finding:
    problems = store_problems()          # store.toml files that do not read, each with its reason
    stores = all_stores()
    for k in ("port", "database"):
        for v, n in Counter(getattr(s, k) for s in stores).items():
            if n > 1:
                problems.append(f"{k} {v} shared by {n} stores")
    try:
        reg = Registry.load()
    except ConfigError as e:
        problems.append(str(e)); reg = Registry()
    for l in reg.links:
        if not Store.exists(l.store):
            problems.append(f"{l.path} links to missing store {l.store}")
    for st in stores:
        if not st.path().exists():
            problems.append(f"{st.name}: state dir missing")
    return Finding(not problems, "; ".join(problems) or f"{len(stores)} store(s), {len(reg.links)} link(s), no collisions")


def _task_row(problem: platform_ops.TaskProblem, store: str) -> str:
    return problem.what + (f"; `slopymem start {store}` recreates it (a running server is left alone)" if problem.startable else "")


def _servers() -> Finding:
    rows = []
    bad = warn = False
    embedded = None
    try:
        for st in all_stores():
            up = srv.probe(st.port)
            pid = srv.pid_on_port(st.port)
            rows.append(f"{st.name}: port {st.port} {'up' if up else 'down'}" + (f" (pid {pid})" if pid else ""))
            if why := refused(st):
                bad = True; rows[-1] += f" — it refused its database, nothing is read or written: {why}"
            if pid and up and srv.port_holder(st)[1] is False:
                bad = True; rows[-1] += " — which is not this store's server; no session is connected to it"
            if pid and not up:
                bad = True; rows[-1] += " — a process holds the port but does not answer HTTP"
            # Windows: the Scheduled Task that starts it (None on Linux); a start without it falls back and says so
            if problem := platform_ops.task_problem(paths.home(), f"store-{st.name}"):
                warn = True; rows[-1] += f" — {_task_row(problem, st.name)}"
            if st.postgres == "embedded" and embedded is None:
                embedded = st.name
    except RuntimeError as e:          # pid_on_port: ss not found (the message names iproute2 and the anchor)
        return Finding(False, str(e))
    except OSError as e:
        return Finding(False, platform_ops.port_lookup_failed(e))
    if embedded is not None and (problem := platform_ops.task_problem(paths.home(), "postgres")):
        warn = True; rows.append(f"embedded Postgres: {_task_row(problem, embedded)}")
    if left := platform_ops.leftover_requests(paths.home()):
        warn = True; rows.append(f"left by an interrupted start, with environment values in it: {', '.join(map(str, left))} — "
                                 f"delete it (the next server start does too)")
    return Finding(not bad, "; ".join(rows) or "no stores", warn=warn)


def _harnesses() -> Finding:
    return harness_status()


def _space() -> Finding:
    root = paths.home()
    # Store data = the state dirs, the logs, an embedded Postgres, the backups, and the files each store's env names
    # (adopted stores keep theirs elsewhere). The venv is measured separately: it is the install, not data.
    data_paths = [paths.stores_dir(), paths.logs_dir(), paths.embedded_pg_dir(), paths.backups_dir()]
    for st in all_stores():
        data_paths += st.state_paths()
    data_total = measure(data_paths)
    venv_total = measure([root / "venv"])
    free = shutil.disk_usage(root if root.exists() else Path.home()).free
    warn = []
    if data_total > WARN_TOTAL_GB * 2**30:
        warn.append(f"store data is {data_total / 2**20:.0f} MB (> {WARN_TOTAL_GB * 1024:.0f} MB)")
    if free < WARN_FREE_GB * 2**30:
        warn.append(f"only {free / 2**30:.1f} GB free")
    detail = "; ".join(warn) or f"{data_total / 2**20:.0f} MB of store data; install (venv) {venv_total / 2**20:.0f} MB; {free / 2**30:.0f} GB free"
    return Finding(not warn, detail)


LOG_TAIL_BYTES = 64 * 1024


def _logs() -> Finding:
    """Error lines are REPORTED, not failed (a server that logged an error and recovered is not a broken
    machine); a log that cannot be read IS a failure — the check would otherwise read as 'all clean'."""
    lines, unreadable = [], False
    for st in all_stores():
        f = st.log_file()
        if not f.exists():
            continue
        try:
            with open(f, "rb") as log:                # only the tail: a log can be huge
                size = log.seek(0, 2)
                log.seek(max(0, size - LOG_TAIL_BYTES))
                tail = log.read().decode(errors="ignore")
        except OSError as e:
            lines.append(f"{st.name}: log unreadable: {e}"); unreadable = True
            continue
        errs = [l for l in tail.splitlines() if "ERROR" in l or "Traceback" in l]
        if errs:
            lines.append(f"{st.name}: {len(errs)} error line(s) in the last {LOG_TAIL_BYTES // 1024} KB; last: {errs[-1][:160]}")
    return Finding(not unreadable, "; ".join(lines) or "no error lines in any server log")


def _when(t) -> str:
    try:
        return dt.datetime.fromtimestamp(float(t)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


def _secrets() -> Finding:
    """Saves the server REFUSED as secrets, per store, from its invocation log: the count, the kinds and when.
    Informational (ok stays True) — the guard doing its job is not a broken machine — but a log that cannot be
    read IS a failure, as for `logs`: the check would otherwise read as 'nothing refused'. The texts were never
    logged, so there is nothing here to repeat."""
    rows, unreadable = [], False
    for st in all_stores():
        f = Path(st.server_env()["AM_MCP_INVOCATION_LOG"])
        if not f.exists():
            continue
        first, refused, kinds = None, [], Counter()
        try:
            with open(f, errors="ignore", encoding="utf-8") as log:
                for line in log:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue                    # a torn line: not a record, not a failure of the check
                    if not isinstance(r, dict):
                        continue
                    if first is None:
                        first = r.get("t")
                    if r.get("refused") == "secret":
                        refused.append(r.get("t")); kinds[str(r.get("kind"))] += 1
        except OSError as e:
            rows.append(f"{st.name}: invocation log unreadable: {e}"); unreadable = True
            continue
        if refused:
            kind_list = ", ".join(f"{k} x{n}" for k, n in sorted(kinds.items()))
            rows.append(f"{st.name}: {len(refused)} save(s) refused as secrets since {_when(first)} "
                        f"(first {_when(refused[0])}, last {_when(refused[-1])}; {kind_list})")
    return Finding(not unreadable, "; ".join(rows) or "no save refused as a secret in any store's invocation log")


def _held_state(d: Path) -> tuple[list[Path], list[Path], dict]:
    """A store's held/ and held-failed/ records and its last recorded database state — files only."""
    held = sorted((d / "held").glob("*.json")) if (d / "held").exists() else []
    failed = sorted((d / "held-failed").glob("*.json")) if (d / "held-failed").exists() else []
    try:
        status = json.loads((d / "db-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        status = {}
    return held, failed, status if isinstance(status, dict) else {}


def refused(st: Store) -> str | None:
    """Why the store's server refused the database it was given (its files belong to another one), from its last recorded
    state; None when it did not. Such a server may still run and answer."""
    status = _held_state(st.server_lock().parent)[2]
    return str(status.get("error", "?")) if status.get("state") == "refused" else None


def _placed_twice() -> Finding:
    """Memories with more than one node in the semantic space, which a server ended during its first fit could leave
    (0.7.1 and older). Read over the store's own DSN, in a session that cannot write; nothing is started to look."""
    import psycopg
    rows, warn = [], False
    for st in all_stores():
        try:
            dsn = st.server_env()["DATABASE_URL"]
            with psycopg.connect(dsn, connect_timeout=3, **platform_ops.pg_password(dsn)) as conn:
                conn.read_only = True
                n = conn.execute("SELECT count(*) FROM (SELECT 1 FROM m3_node n JOIN m3_space s ON s.id = n.space_id "
                                 "WHERE s.name = 'semantic' AND n.source_ref IS NOT NULL GROUP BY n.source_ref "
                                 "HAVING count(*) > 1) twice").fetchone()[0]
        except Exception as e:                      # its database is down or has no tables: another check's business
            rows.append(f"{st.name}: not checked ({type(e).__name__})")
            continue
        warn = warn or n > 0
        rows.append(f"{st.name}: {n} memories" if n else f"{st.name}: none")
    return Finding(True, "; ".join(rows) or "no stores", warn=warn)


def _failed_error(p: Path) -> str:
    try:
        return str(json.loads(p.read_text(encoding="utf-8")).get("error", "?"))
    except (OSError, ValueError, AttributeError):
        return "unreadable record"


def _held() -> Finding:
    """Saves waiting for the database, and saves that failed to be written, per store — from the store's files
    only, so it answers with the server down."""
    rows = []
    for st in all_stores():
        d = st.server_lock().parent
        held, failed, status = _held_state(d)
        torn = len(list((d / "held").glob("*.tmp"))) if (d / "held").exists() else 0
        if torn:
            rows.append(f"{st.name}: {torn} unfinished write(s) in held/ (*.tmp: a write in progress, or left by a "
                        "crash before anything was claimed — safe to delete when no server is running)")
        if not held and not failed:
            continue
        row = f"{st.name}: {len(held)} save(s) held"
        if status.get("since"):
            row += f" since {status['since']}"
        if status.get("error"):
            row += f" — database error: {status['error']}"
        if failed:
            row += f"; {len(failed)} failed: " + "; ".join(_failed_error(p) for p in failed)
        rows.append(row)
    return Finding(not any("save(s) held" in r for r in rows), "; ".join(rows) or "no save is held or failed in any store")


def _update() -> Finding:
    """The installed version, and whether a newer one is known — from the install record and the daily check's cache
    only (no network here). Informational: an older version is not a broken machine."""
    from . import updates
    info, cache = updates.read_install(), updates.read_cache()
    v = updates.installed()
    if why := platform_ops.updates_unavailable():
        return Finding(True, f"slopymemory {v}; {why}")
    state = updates.install_state()
    if state == "missing":
        return Finding(True, f"slopymemory {v}; no install record (installed before 0.4) — update by hand, see SETUP.md#update")
    if state == "unreadable":
        return Finding(True, f"slopymemory {v}; the install record {updates.install_file()} is unreadable — re-run "
                             "./install.sh in your clone to rewrite it — see SETUP.md#update")
    auto = f"; automatic updates {'on' if updates.auto_update() else 'off'}"
    last = updates.read_result()                        # a failed run is told here, not failed: the machine works
    if all(isinstance(last.get(k), str) for k in ("outcome", "from", "to")):
        auto += f"; last: {last['outcome']} {last['from']}→{last['to']}"
    if not info.get("update_check"):
        return Finding(True, f"slopymemory {v}; the daily update check is off (slopymem update --check on){auto}")
    if not info.get("remote"):
        return Finding(True, f"slopymemory {v}; no remote recorded (not installed from a git clone), so no update "
                             f"check can run — update by hand, see SETUP.md#update{auto}")
    if cache.get("error"):
        return Finding(True, f"slopymemory {v}; the last update check failed: {cache['error']}{auto}")
    n = updates.newer()
    return Finding(True, (f"slopymemory {v}; {n} is available — run `slopymem update`" if n
                          else f"slopymemory {v} is the newest known") + auto)


class ReportRefused(Exception):
    pass


def _postgres_version(st) -> str | None:
    """The store's Postgres server version, read over the store's own DSN with a short timeout; None when it
    cannot be reached (the report says so)."""
    import psycopg
    try:
        dsn = st.server_env()["DATABASE_URL"]
        with psycopg.connect(dsn, connect_timeout=3, **platform_ops.pg_password(dsn)) as conn:
            return conn.execute("SHOW server_version").fetchone()[0].split()[0]
    except Exception:
        return None


def _report_lines() -> list[str]:
    """Versions, and per store: its state, held and failed counts, the failed records' errors and the last error
    lines of its server log. Built from counts, states and error strings only — never a record's text, concepts or
    facets, and the stored errors were cleaned of database URLs and passwords when they were written."""
    import platform
    lines = [f"slopymemory {md.version('slopymemory')} (substrate agent_memory, same package) · "
             f"Python {platform.python_version()} · {platform.platform()}"]
    for st in all_stores():
        held, failed, status = _held_state(st.server_lock().parent)
        pg = _postgres_version(st)
        row = (f"store {st.name} ({st.dialect}, {st.postgres} Postgres {pg or 'not running or unreachable'}): "
               f"state {status.get('state', 'unknown')}, "
               f"held {len(held)}, failed {len(failed)}")
        if status.get("error"):
            row += f", error {status['error']}"
        lines.append(row)
        lines += [f"  failed: {_failed_error(p)}" for p in failed]
        log = st.log_file()
        if log.exists():
            errs = [line.rstrip() for line in log.read_text(errors="replace", encoding="utf-8").splitlines()
                    if re.search(r"error|exception|traceback", line, re.I)][-40:]
            lines += [f"  log: {line}" for line in errs]
    return lines


def report() -> str:
    """One block to paste into an issue. Nothing is sent anywhere. Passed through the secrets guard first: a hit
    refuses the whole report — never redacted, per the guard's standing rule."""
    from agent_memory.guard import find_secret
    # The home directory (an embedded Postgres socket path, a log line) would put the user's name in a public issue.
    text = "\n".join(["```", *(line.replace(str(Path.home()), "~") for line in _report_lines()), "```",
                      "Open an issue on the project's GitHub page (the repository the README clones from) and paste "
                      "the block above."])
    hit = find_secret(text)
    if hit is not None:
        raise ReportRefused(f"the report would contain what looks like a {hit.kind}; nothing printed — remove it from "
                            "the store's log or held-failed/ record and run it again — see SETUP.md#held")
    return text


# Shapes, not names — the same three the repository's own scanner refuses. Written so that this module's own text
# (these patterns, the grep in the check's command) is not a hit: no self-exclusion, so a leak here would show too.
_LOCAL_SHAPES = [("a home path", re.compile(r"/home/[A-Za-z]")), ("a macOS home path", re.compile(r"/Users/[A-Za-z]")),
                 ("a private mailbox", re.compile(r"[A-Za-z0-9._%+-]+@(gmail|googlemail|hotmail|outlook|live|yahoo|icloud|proton|protonmail|gmx|aol|yandex|fastmail)\.[a-z]{2,}"))]


def _local_paths(roots: list[Path] | None = None) -> Finding:
    """Both installed packages — the wiring and the substrate, the one that ever carried the author's
    machine — against `_LOCAL_SHAPES`. A hit names the file, the shape and the matched text."""
    if roots is None:
        import slopymemory, agent_memory
        roots = [Path(slopymemory.__file__).parent, Path(agent_memory.__file__).parent]
    hits = []
    for root in roots:
        for f in sorted(root.rglob("*.py")):
            text = f.read_text(errors="ignore", encoding="utf-8")
            for what, rx in _LOCAL_SHAPES:
                if m := rx.search(text):
                    hits.append(f"{f}: {what} ({m.group(0)})")
    return Finding(not hits, "; ".join(hits) or f"no machine-local path or private mailbox in {len(roots)} packages ({', '.join(r.name for r in roots)})")


_VENV = Path("~/.slopymemory/venv")
_PY = platform_ops.venv_program(_VENV, "python").as_posix()
_PACKAGES = platform_ops.site_packages(_VENV).as_posix()
_PG_CTL = f"{_PACKAGES}/embedded_postgres/pginstall/bin/{platform_ops.exe('pg_ctl')}"

CHECKS: list[Check] = [
    Check("python", "the command or the launcher fails to start, or finds no stores where they were installed",
          "Python 3.13+ and the venv interpreter exist; which home is in use and why — SLOPYMEM_HOME when set, else the parent "
          "of the venv this interpreter runs from when that is a slopymemory home (~/.slopymemory itself, or it holds a registry "
          "or a stores dir), else ~/.slopymemory. The launcher a harness starts has no SLOPYMEM_HOME, so an install put "
          "elsewhere is found by that layout, not by the variable",
          f"ls {_PY}; python3 --version; echo ${{SLOPYMEM_HOME:-unset}}", "re-run the installer or the dev install script; "
          "to use an install elsewhere from a shell, export SLOPYMEM_HOME=<that home>", _python),
    Check("package", "import errors on start", "slopymemory and the substrate are installed in the venv",
          f"{_PY} -c 'import slopymemory, agent_memory'", "re-run the install", _package),
    Check("postgres", "init fails or a server dies on start",
          "each backend in use: the embedded Postgres under ~/.slopymemory/pg (running or not — the doctor never starts it; pgvector; data size) when its data dir exists or a store is on it; "
          "the system Postgres (reachable, pgvector, template/superuser/CREATEDB) when a store is on it or nothing exists yet; one database per store on its own backend. "
          "A store whose backend is unreachable fails, by name. `slopymem init --postgres system|embedded` picks; the default is embedded when ~/.slopymemory/pg exists, else system if it can provision, else embedded",
          "slopymem list; ls ~/.slopymemory/pg; tail ~/.slopymemory/pg/log; psql -d postgres -Atc \"select 1 from pg_available_extensions where name='vector'\"",
          "embedded: read ~/.slopymemory/pg/log, re-run the install if the wheel is missing; to stop it manually "
          "(no `slopymem stop` verb for it yet): "
          f"{_PG_CTL} -D ~/.slopymemory/pg -m fast stop; "
          "system: install pgvector / the template; a missing database: `slopymem init` or adopt with `link`. "
          "On Windows, for a program path with a letter outside ASCII: "
          f"{platform_ops.INITDB_NON_ASCII}, so slopymemory starts its programs by the folder's short (8.3) path; on a "
          f"volume that keeps no 8.3 names, {platform_ops.ASCII_HOME}, and run install.ps1 again. "
          "The embedded cluster there listens on 127.0.0.1 with the password in the home's pg-password; see "
          "\"Windows\" above", _postgres),
    Check("model", "no server starts (online or offline), or every retrieval comes back subtly wrong",
          "the two snapshot DIRECTORIES the embedder loads from, and nothing else, are in the Hugging Face cache with their files: "
          "nomic-embed-text-v1.5 at the pinned revision the stores' coordinates were embedded with (AM_EMBED_REVISION) and its code repository "
          "(nomic-bert-2048, whose classes the model uses) at its own pin (AM_EMBED_CODE_REVISION); then the embedder's own offline resolution of both, "
          "the way a server starts (the hub's view of a complete snapshot is its cached tree listing, not the doctor's file list). No refs/main and no network are involved in a start; "
          "`slopymem install-model` fetches exactly those two. Another snapshot of the same model fails: changing the model is a migration (re-embed every store), not a config edit",
          "ls ~/.cache/huggingface/hub/models--nomic-ai--nomic-embed-text-v1.5/snapshots ~/.cache/huggingface/hub/models--nomic-ai--nomic-bert-2048/snapshots",
          "slopymem install-model (once, about 0.5 GB, needs the network)", _model),
    Check("registry", "a directory resolves to the wrong store, or two stores collide", "registry parses; every linked store exists; no two stores share a port or database",
          "cat ~/.slopymemory/registry.toml; slopymem list", "slopymem unlink / link; fix the port in store.toml", _registry),
    Check("servers", "tools hang or the launcher reports 'no server answering'", "each store's server answers HTTP on its port; on Windows also that the "
          "Scheduled Task which starts it (and the one for the embedded Postgres) is there and runs this install's pythonw.exe "
          "(a missing or broken one is a WARN: the next start falls back to a direct start, which may end with the session)",
          "slopymem list; ss -ltnp | grep 87", "slopymem start <store> (on Windows it also recreates a missing or broken Scheduled Task, the store's and Postgres's, also while they run); read ~/.slopymemory/logs/<store>.log; "
          "a server that is still starting, ending or finishing, or a lock file: \"One server per store\" above", _servers),
    Check("harnesses", "the agent has no memory tools", "each detected harness has slopymem-mcp registered at user scope; "
          "also reports when a harness's own file memory was switched off by `slopymem harness-memory off` — see SETUP.md#harness-memory",
          "claude mcp list; codex mcp list", "slopymem register; `slopymem harness-memory on` to bring a harness's own file memory back",
          _harnesses),
    Check("space", "disk is filling", "store data (state dirs, logs, and the files each store's env names — adopted stores keep theirs elsewhere) and free disk space under ~/.slopymemory; the venv is measured separately",
          "du -sh ~/.slopymemory; df -h ~", "slopymem list shows per-store sizes; remove a store you no longer want", _space),
    Check("logs", "something failed and nobody knows what", "the last error line of each server log (tail of the last 64 KB); error lines are reported, not failed; an unreadable log fails",
          "tail -50 ~/.slopymemory/logs/<store>.log", "read the line; the error names its anchor", _logs),
    Check("secrets", "an agent tried to save a key or password",
          "refused saves per store from the invocation logs (count, kinds, first/last time; the texts were never logged); "
          "existing stores can be scanned with `slopymem scan-store <name>`, which reports and never deletes",
          "slopymem scan-store <name>", "remove the memory by hand; tell the agent to save where the secret lives", _secrets),
    Check("held", "a save answered `held`, or a retrieval says saves are not searchable yet",
          "per store, from its files only: saves waiting in held/ for the database, saves in held-failed/ with their "
          "errors, and the database state the server last recorded",
          "ls ~/.slopymemory/stores/*/held ~/.slopymemory/stores/*/held-failed",
          "start Postgres (SETUP.md#postgres); held saves are written on the next tool call. A record in held-failed/ "
          "is kept with its error: fix the cause, then move the file back into held/. When a reply or the server's log says "
          "that a *file* of the store cannot be read or written, the database is not the cause: look for a full disk, the rights on "
          "the store's folder, or a program that keeps the file open (Windows: a virus scanner or a backup). Nothing is lost "
          "meanwhile: a save stays in held/ until it is on disk elsewhere, and every call tries again. A server that cannot "
          "read its files at the start ends; start it again afterwards", _held),
    Check("placed-twice", "some memories weigh more in a search than they should",
          "per store whose database answers: memories placed more than once in the semantic space, which a server ended during its "
          "first fit could leave before 0.7.2 (a WARN with the count)",
          "slopymem doctor", "nothing is lost and no text is stored twice; no command repairs it yet, and new ones are not made. "
          "Keep the count and report it: slopymem doctor --report", _placed_twice),
    Check("update", "`slopymem update` is suggested, or the version seems old",
          "the installed version, whether the daily check and automatic updates are on, the last automatic run, and the newest version "
          "it last saw — from ~/.slopymemory/install.toml and update-check.json, no network",
          "slopymem update --check on; cat ~/.slopymemory/update-check.json",
          "run `slopymem update` (`--auto-update off` stops the automatic ones; the log is ~/.slopymemory/logs/update.log, "
          "see \"Automatic updates\" above); without an install record: `git pull` in your clone, then `./install.sh`", _update),
    Check("local-paths", "a leak of the author's machine into the package",
          "no file of the two installed packages (slopymemory and agent_memory) contains a home path (/home/<user>, /Users/<user>) "
          "or a private mailbox; a hit names the file and the shape",
          f"grep -rE '/home/[A-Za-z]|/Users/[A-Za-z]|@(gmail|outlook|hotmail|yahoo|icloud|proton)' {_PACKAGES}/slopymemory {_PACKAGES}/agent_memory",
          "report it — the repository's scanner missed it", _local_paths),
]


def by_id(i: str) -> Check:
    return next(c for c in CHECKS if c.id == i)


def run_all() -> int:
    bad = 0
    for c in CHECKS:
        try:
            f = c.run()
        except Exception as e:      # a check that crashes is a failed check with the exception as its detail
            f = Finding(False, f"check crashed: {e!r}")
        anchored = f.ok or "SETUP.md#" in f.detail       # a detail that already names its anchor is not given a second
        print(f"{'FAIL' if not f.ok else 'WARN' if f.warn else 'ok  '} {c.id:<12} {f.detail}" + ("" if anchored else f"  — see SETUP.md#{c.id}"))
        bad += not f.ok
    print("doctor: all checks passed" if not bad else f"doctor: {bad} check(s) failed")
    return 0 if not bad else 1


def render_setup(head: str) -> str:
    parts = [head.rstrip() + "\n\n## Checks (generated from `slopymemory.checks` — do not edit below this line)\n"]
    for c in CHECKS:
        parts.append(f"\n## {c.id}\n\n**Symptom:** {c.symptom}\n\n**Verifies:** {c.verify}\n\n"
                     f"**See for yourself:**\n\n```bash\n{c.command}\n```\n\n**Fix:** {c.fix}\n")
    return "".join(parts)
