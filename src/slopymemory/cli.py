"""`slopymem`: one command for humans and agents. Every subcommand says what it will change and asks
(unless --yes); every failure ends with a SETUP.md anchor. The `memory_init` tool is `init` — one
implementation, the CLI is the reference."""
from __future__ import annotations
import argparse
import contextlib
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
import psycopg
from . import embedded_pg, harness_memory as hm, install_steps, paths, platform_ops, server as srv
from . import checks, updates
from .checks import run_all
from .embedded_pg import EmbeddedPostgres
from . import harnesses
from .harnesses import register, register_detected
from .provision import InitRefused, SystemPostgres, TEMPLATE_HINT, apply_init, choose_backend, plan_init, refuse_unsuitable_dir
from .paths import ConfigError
from .registry import Registry
from .store import Store, all_stores, store_problems, valid_name


def postgres(backend: str = "system"):
    """The Postgres a store is on (`store.postgres`), or the one `init` chose."""
    return EmbeddedPostgres(paths.embedded_pg_dir()) if backend == "embedded" else SystemPostgres()


def confirm(prompt: str, yes: bool) -> bool:
    if yes:
        return True
    print(f"{prompt} [y/N] ", end="", flush=True)
    return sys.stdin.readline().strip().lower() == "y"


def fail(msg: str, code: int = 1) -> int:
    print(f"slopymem: {msg}", file=sys.stderr)
    return code


def _hm_reason(e: Exception) -> str:
    """The text of a harness_memory read failure, its own trailing anchor stripped — a caller that wraps
    it in a longer message adds the anchor itself, once."""
    s = str(e)
    return s[: -len(hm.ANCHOR)] if s.endswith(hm.ANCHOR) else s


def cmd_init(a) -> int:
    try:
        backend, note = choose_backend(postgres("system"), embedded_pg.available(), a.postgres)
        plan = plan_init(Path.cwd(), a.name, a.dialect, postgres(backend), backend=backend)
    except InitRefused as e:
        return fail(str(e))
    if note:
        print(f"note: {note}")
    print(plan.describe())
    if not confirm("create it?", a.yes):
        return fail("nothing created")
    try:
        st = apply_init(plan, postgres(backend))
    except InitRefused as e:
        return fail(str(e))
    print(f"created store {st.name}; its server starts on first use")
    return 0


def _bad_name(name: str) -> int | None:
    if not valid_name(name):
        return fail(f"{name!r} is not a valid store name (lowercase letters, digits, underscore) — `slopymem list` — see SETUP.md#registry")
    return None


def cmd_link(a) -> int:
    if (rc := _bad_name(a.store)) is not None:
        return rc
    if not Store.exists(a.store):
        return fail(f"no store named {a.store} — `slopymem list` — see SETUP.md#registry")
    path = Path(a.path or Path.cwd()).resolve()
    if not path.is_dir():
        return fail(f"{path} is not an existing directory — see SETUP.md#registry")
    reg = Registry.load()
    try:
        refuse_unsuitable_dir(path, reg)        # the same refusals as init: home, /, an ancestor of a link
    except InitRefused as e:
        return fail(str(e))
    print(f"link {path} → store {a.store}")
    if not confirm("link it?", a.yes):
        return fail("nothing linked")
    try:
        reg.link(path, a.store)
    except ValueError as e:
        return fail(f"{e} — see SETUP.md#registry")
    reg.save(); print("linked"); return 0


def cmd_unlink(a) -> int:
    path = Path(a.path or Path.cwd()).resolve()
    reg = Registry.load()
    hit = reg.resolve(path)
    if hit is None or not any(l.path.resolve() == path for l in reg.links):
        return fail(f"{path} is not linked (it resolves to {hit or 'nothing'}) — see SETUP.md#registry")
    print(f"unlink {path} (store {hit} is kept)")
    if not confirm("unlink it?", a.yes):
        return fail("nothing unlinked")
    reg.unlink(path); reg.save(); print("unlinked"); return 0


def cmd_status(a) -> int:
    """One JSON object a harness can read before offering memory. Reads files and probes one port; starts no server,
    not the embedded Postgres, and creates nothing — not even the home folder. The folder is resolved by the
    launcher's own rule (`Registry.resolve`), so a harness never has to copy it."""
    import json
    from .launcher import project_folder
    if a.project is None:
        folder = Path.cwd().resolve()
    else:
        try:
            folder = project_folder(a.project)
        except ValueError as e:
            return fail(str(e), 2)
    name = Registry.load().resolve(folder)          # a broken registry raises ConfigError: main prints it, exit 1
    running = bool(name) and Store.exists(name) and srv.probe(Store.load(name).port)
    latest = updates.read_cache().get("latest")         # the daily check's cache: no network here
    print(json.dumps({"schema": 1, "version": updates.installed(),
                      "launcher": harnesses.launcher_path(), "home": str(paths.home()),
                      "project": {"path": str(folder), "store": name, "running": running},
                      "update": {"latest": latest if isinstance(latest, str) else None,
                                 "auto": updates.auto_update(), "last": updates.read_result() or None}}))
    return 0


def cmd_session_notice(a) -> int:
    """A harness's session-start hook: see session_notice. Always exit 0 — a failing hook would cost every session."""
    from . import session_notice
    try:
        text = sys.stdin.buffer.read().decode("utf-8", "replace")     # bytes that are not UTF-8 must not raise
    except Exception:
        text = ""
    print(session_notice.output(text), end="")
    return 0


def cmd_list(a) -> int:
    try:
        reg = Registry.load()
    except ConfigError as e:                        # list what can be listed; the problem is shown, not fatal
        print(f"?? {e}"); reg = Registry()
    stores = all_stores()
    problems = store_problems()
    if not stores and not problems:
        print("no stores — `slopymem init` in a project directory"); return 0
    for st in stores:
        up = "up" if srv.probe(st.port) else "down"
        if why := checks.refused(st):
            up += f" (it refused its database: {why})"
        pg = postgres(st.postgres)
        size = pg.database_size(st.database)
        if size is not None:
            db = f"{size // 1024} KB"
        elif st.postgres == "embedded" and not pg.is_running():     # idle, not broken: list never starts it
            db = "unknown (embedded Postgres not running)"
        else:
            db = "unknown — see SETUP.md#postgres"
        print(f"{st.name}  {st.dialect}  port {st.port}  {up}  db {st.database}  db size {db}  state {st.state_size() // 1024} KB")
        for p in reg.paths_of(st.name):
            print(f"    {p}")
    for problem in problems:
        print(f"?? {problem}")
    return 0


def _task_purposes(stores: list[Store]) -> list[str]:
    """What this home's Scheduled Tasks (Windows) start for these stores."""
    return [f"store-{st.name}" for st in stores] + (["postgres"] if any(st.postgres == "embedded" for st in stores) else [])


def cmd_start(a) -> int:
    if (rc := _bad_name(a.store)) is not None:
        return rc
    if not Store.exists(a.store):
        return fail(f"no store named {a.store} — `slopymem list` — see SETUP.md#registry")
    st = Store.load(a.store)
    try:
        srv.ensure_up(st)
    except srv.ServerNotUp as e:
        return fail(str(e))
    print(f"{st.name} up on port {st.port}")
    for purpose in _task_purposes([st]):            # Windows: also when it was up already, and no start made them anew
        if said := platform_ops.repair_task(paths.home(), purpose):
            print(said)
    return 0


def cmd_stop(a) -> int:
    if a.store is None and not a.all:
        return fail("stop needs a store name or --all — see SETUP.md#servers")
    if a.store is not None and a.all:
        return fail("give a store name OR --all, not both — see SETUP.md#servers")
    if a.store is not None and (rc := _bad_name(a.store)) is not None:
        return rc
    if a.store is not None and not Store.exists(a.store):
        return fail(f"no store named {a.store} — see SETUP.md#registry")
    targets = all_stores() if a.all else [Store.load(a.store)]
    rc = 0
    for st in targets:
        try:
            print(f"{st.name}: {'stopped' if srv.stop(st) else 'was not running'}")
        except RuntimeError as e:          # ss missing, or the port held by something that is not ours
            rc = fail(str(e))
    return rc


class _NotLocked(RuntimeError):
    """The store's start lock could not be taken; the message says why."""


class _Gone(_NotLocked):
    """There is no such store any more."""


@contextlib.contextmanager
def _no_start(st: Store):
    """Hold the store's start lock: no server of it is started meanwhile. One start may be in progress: waited for."""
    gone = _Gone(f"no store named {st.name} any more — see SETUP.md#registry")
    if not Store.exists(st.name):
        raise gone
    with contextlib.ExitStack() as held:
        try:
            with platform_ops.locked(st.lock_file(), blocking=False) as free:
                pass
            if not free:
                print(f"waiting for a start of store {st.name} to finish", flush=True)
            held.enter_context(platform_ops.locked(st.lock_file()))
        except FileNotFoundError:
            raise gone from None
        except OSError as e:
            raise _NotLocked(f"store {st.name}: its start lock {st.lock_file()} cannot be used: {e} — see SETUP.md#servers") from e
        if not Store.exists(st.name):
            raise gone
        yield


def _delete(path: Path, errors: list[str]) -> None:
    """Delete a file or a tree, each reason why not added to `errors`. Tried for 3 s: another process may hold a file
    for a moment (Windows), or have opened a lock file anew."""
    until = time.monotonic() + 3
    while path.exists() or path.is_symlink():
        said = []
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, onexc=lambda fn, p, e: said.append(f"{p}: {e}"))
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                said.append(f"{path}: {e}")
        if said and time.monotonic() >= until:
            errors.extend(said)
            return
        if said:
            time.sleep(0.1)


def _delete_folder(st: Store, errors: list[str]) -> None:
    """The last of a removed store: its start lock, now released, and its folder. A store made anew under the name
    meanwhile keeps both."""
    until = time.monotonic() + 3
    while st.path().exists() and not Store.exists(st.name):
        try:
            st.lock_file().unlink(missing_ok=True)
            st.path().rmdir()
        except OSError as e:                         # a start that waited still has the lock file open, or made it anew
            if time.monotonic() >= until:
                errors.append(f"{st.path()}: {e}")
                return
            time.sleep(0.1)


def cmd_remove(a) -> int:
    if a.yes:
        return fail("remove refuses --yes: the memories are the user's", code=2)
    if (rc := _bad_name(a.store)) is not None:
        return rc
    if not Store.exists(a.store):
        return fail(f"no store named {a.store} — see SETUP.md#registry")
    st = Store.load(a.store)
    print(f"REMOVE store {st.name}: drops database {st.database} and deletes {st.path()}; unlinks {Registry.load().paths_of(st.name)}")
    if (kept := paths.backups_dir() / st.name).exists():
        print(f"KEPT: {kept}, its backups, which hold its memories — delete the folder yourself if they must go too")
    if not confirm("are you sure?", False):
        return fail("nothing removed")
    print(f"type the store name ({st.name}) to confirm: ", end="", flush=True)
    if sys.stdin.readline().strip() != st.name:
        return fail("name did not match; nothing removed")
    errors, task_rc = [], 0
    try:
        with _no_start(st):                 # none can come between the stop and the drop
            srv.stop(st)
            pg = postgres(st.postgres)
            try:
                if pg.database_exists(st.database):
                    pg.drop_database(st.database)
            except Exception as e:
                return fail(str(e))
            # All but the start lock we hold: whoever waits for it finds the store gone.
            for p in st.path().iterdir():
                if p != st.lock_file():
                    _delete(p, errors)
            _delete(st.server_lock(), errors)   # an adopted store's lies elsewhere; its other files there are not ours
            reg = Registry.load(); reg.links = [l for l in reg.links if l.store != st.name]; reg.save()
            try:
                if task := platform_ops.remove_task(paths.home(), f"store-{st.name}"):
                    print(f"removed the Scheduled Task {task}")
            except (OSError, subprocess.SubprocessError) as e:
                task_rc = fail(str(e))
    except _Gone as e:
        return fail(f"{e}; nothing removed")
    except RuntimeError as e:               # the lock, or the stop
        return fail(str(e))
    _delete_folder(st, errors)
    if errors:
        return fail("state directory not fully removed: " + "; ".join(errors) + " — see SETUP.md#registry")
    print(f"removed {st.name}"); return task_rc


def cmd_doctor(a) -> int:
    if a.report:
        try:
            print(checks.report())
        except checks.ReportRefused as e:
            return fail(str(e))
        return 0
    return run_all()


def run_installer(source: Path, flags: list[str], log=None) -> int:
    """The installer is the one update path for the venv: idempotent, it repairs and changes nothing already right.
    With a log (the automatic run) its output goes there and it never waits on a terminal."""
    if log is None:
        return subprocess.run([str(source / "install.sh"), *flags]).returncode
    return subprocess.run([str(source / "install.sh"), *flags], stdin=subprocess.DEVNULL, stdout=log,
                          stderr=subprocess.STDOUT).returncode


def running_stores() -> list[Store]:
    return [st for st in all_stores() if srv.running(st)]


def _restart(st: Store) -> None:
    srv.stop(st, wait_s=srv.DEADLINE_S)     # a call in progress (a first fit) may take longer than `stop` waits by itself
    srv.ensure_up(st)


def _changes_between(changelog: str, old: str, new: str) -> str:
    """The CHANGELOG sections above the installed version, up to and including the new one."""
    out, keep = [], False
    for line in changelog.splitlines():
        m = re.match(r"^## (\S+)\s*$", line)
        if m:
            v = updates.parse(m.group(1))
            keep = bool(v and updates.parse(old) and v > updates.parse(old) and v <= updates.parse(new))
        if keep:
            out.append(line)
    return "\n".join(out).strip()


def _newest_section(changelog: str) -> str:
    """The newest released section: one headed by a version, never `## Unreleased`."""
    out = []
    for line in changelog.splitlines():
        if m := re.match(r"^## (\S+)\s*$", line):
            if out:
                break
            if updates.parse(m.group(1)):
                out.append(line)
        elif out:
            out.append(line)
    return "\n".join(out).strip()


class _ClonePlease(Exception):
    """A clone an update must not touch: `short` for the automatic run's result line, `long` for a person."""
    def __init__(self, short: str, long: str):
        super().__init__(short)
        self.short, self.long = short, long


def _clone_to_update(info: dict) -> Path:
    """The recorded source clone, when an update may touch it: git there, the clone there, no local changes. Both
    the asked and the automatic update check it the same way."""
    if not isinstance(info.get("source"), str) or not info["source"]:
        raise _ClonePlease("the install record names no source clone",
                           "the install record names no source clone — re-run ./install.sh in your clone — see SETUP.md#update")
    source, remote = Path(info["source"]), info.get("remote")
    if shutil.which("git") is None:
        raise _ClonePlease("git is not on PATH", "git is not on PATH — update by hand: `git pull` in your clone, "
                           "then `./install.sh` — see SETUP.md#update")
    if not (source / ".git").exists():
        how = f"`git clone {remote}` and run `./install.sh` in it" if remote else "clone slopymemory again and run `./install.sh`"
        raise _ClonePlease(f"the clone it was installed from ({source}) is gone",
                           f"the clone this was installed from ({source}) is gone — {how} — see SETUP.md#update")
    dirty = subprocess.run(["git", "-C", str(source), "status", "--porcelain"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL).stdout.strip()
    if dirty:
        raise _ClonePlease(f"the clone at {source} has local changes",
                           f"the clone at {source} has local changes; an update never overwrites them:\n{dirty}\n"
                           "commit or stash them, then run it again — see SETUP.md#update")
    return source


def cmd_update(a) -> int:
    if a.auto_run:
        return cmd_auto_run(a)
    # turning something off and reading the notes stay possible; nothing that would fetch or promise an update
    if not a.notes and "off" not in (a.check, a.auto_update) and (why := platform_ops.updates_unavailable()):
        return fail(why)
    if a.check or a.auto_update:
        try:
            (updates.set_check if a.check else updates.set_auto)((a.check or a.auto_update) == "on")
        except ValueError as e:
            return fail(f"{e} — re-run ./install.sh in your clone to write one — see SETUP.md#update")
        print(f"the daily update check is {a.check}" if a.check else f"automatic updates: {a.auto_update}")
        return 0
    if a.notes:
        return _print_notes()
    info = updates.read_install()
    if updates.install_state() == "unreadable":
        return fail(f"the install record {updates.install_file()} is unreadable — re-run ./install.sh in your clone "
                    "to rewrite it — see SETUP.md#update")
    if not info:
        return fail("this install has no install record (installed before 0.4) — update by hand: `git pull` in your "
                    "clone, then `./install.sh` — see SETUP.md#update")
    try:
        source = _clone_to_update(info)
    except _ClonePlease as e:
        return fail(e.long)
    old = updates.installed()
    pull = subprocess.run(["git", "-C", str(source), "pull", "--ff-only", "--tags"], capture_output=True, text=True)
    if pull.returncode != 0:
        return fail(f"git pull --ff-only refused: {pull.stderr.strip()} — see SETUP.md#update")
    # What the pulled clone IS — the version its installer will install — never a tag it may not contain.
    try:
        target = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError) as e:
        return fail(f"the pulled clone has no readable version in pyproject.toml ({e}) — see SETUP.md#update")
    if not updates.parse(target) or not updates.parse(old) or updates.parse(target) <= updates.parse(old):
        print(f"slopymemory {old} is already the newest")
        return 0
    notes = _changes_between((source / "CHANGELOG.md").read_text(encoding="utf-8"), old, target) if (source / "CHANGELOG.md").exists() else ""
    print(f"updating slopymemory {old} -> {target}\n\n{notes}\n")
    rc = run_installer(source, updates.install_flags())
    if rc != 0:
        return fail(f"the installer failed (its output is above); your stores are unchanged — see SETUP.md#update")
    for st in running_stores():
        if confirm(f"restart store {st.name} now, so it runs the new code?", a.yes):
            try:
                _restart(st); print(f"{st.name}: restarted")
            except RuntimeError as e:         # its server did not stop, or did not come up: the others go on
                rc = fail(f"{st.name}: did not restart: {e}")
        else:
            print(f"{st.name}: not restarted — it keeps the old code until `slopymem stop {st.name}` and `start`")
    return rc


def _print_notes() -> int:
    """What changed: from the last automatic run's starting version when it went through, else the newest section,
    read from the recorded clone (it is what is installed)."""
    info = updates.read_install()
    if not info or not isinstance(info.get("source"), str) or not info["source"]:
        return fail("there is no valid install record (~/.slopymemory/install.toml) to find the clone's CHANGELOG — "
                    "see SETUP.md#update")
    try:
        changelog = (Path(info["source"]) / "CHANGELOG.md").read_text(encoding="utf-8")
    except (OSError, ValueError) as e:
        return fail(f"cannot read the CHANGELOG of the clone at {info['source']}: {e} — see SETUP.md#update")
    r = updates.read_result()
    prev = r.get("from") if r.get("outcome") == "ok" and isinstance(r.get("from"), str) else None
    print((_changes_between(changelog, prev, updates.installed()) if prev else "") or _newest_section(changelog))
    return 0


class _AutoStop(Exception):
    """An automatic run ending with a result: outcome "failed" or "blocked", and why."""
    def __init__(self, outcome: str, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


# Never a prompt: nobody is at a terminal to answer one; a remote that wants a password simply fails.
AUTO_POLL_S = 2                     # how often a waiting automatic run looks for a live launcher
_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}


def _git_auto(source: Path, log, *args: str) -> subprocess.CompletedProcess:
    out = subprocess.run(["git", "-C", str(source), *args], capture_output=True, text=True, timeout=300,
                         stdin=subprocess.DEVNULL, env={**os.environ, **_GIT_ENV})
    log.write(f"$ git {' '.join(args)} -> {out.returncode}\n{out.stderr}")
    log.flush()
    return out


def _git_reason(out: subprocess.CompletedProcess) -> str:
    lines = [l for l in (out.stderr or "").strip().splitlines() if l.strip()]
    return lines[0] if lines else f"git exited with status {out.returncode}"


def cmd_auto_run(a) -> int:
    """The unattended update a launcher starts when it starts (a harness may kill it at its session's end before any
    exit code runs). One waiter at a time: it waits, without bound, until no launcher is alive, then checks again
    that the update is still on and still newer. It always exits 0 and never raises: whatever happens is in
    update-result.json (told once, next session) and update.log — except "nothing to do" and a skip (another run),
    which leave the last result alone. `--after-pid` is accepted and no longer needed: the wait covers it."""
    import datetime as dt
    import time
    import traceback
    try:
        if not updates.auto_update() or not updates.newer():
            return 0
        with updates.hold_waiter_lock() as waiting:
            if not waiting:
                return 0
            while updates.launchers_alive({os.getpid()}):
                time.sleep(AUTO_POLL_S)
            if not updates.auto_update() or not (latest := updates.newer()):     # changed while it waited
                return 0
            if not updates.retry_due(latest):         # blocked, or failed within the day: the user was told once
                return 0
            old = updates.installed()
            paths.logs_dir().mkdir(parents=True, exist_ok=True)
            with open(paths.logs_dir() / "update.log", "a", encoding="utf-8", newline="\n") as log:
                log.write(f"=== {dt.datetime.now(dt.timezone.utc).isoformat()} slopymem update --auto-run {old} -> {latest}\n")
                log.flush()
                result = {"from": old, "to": latest, "outcome": "ok", "reason": None, "offers_waiting": []}
                try:
                    with updates.hold_update_lock() as held:
                        if not held:
                            log.write("skipped: another update holds the update lock\n")
                            return 0
                        _auto_update_clone(latest, old, log)
                except _AutoStop as e:
                    result.update(outcome=e.outcome, reason=e.reason)
                except Exception as e:
                    traceback.print_exc(file=log)
                    result.update(outcome="failed", reason=(str(e).strip().splitlines() or [type(e).__name__])[0])
                log.write(f"{result['outcome']}" + (f": {result['reason']}" if result["reason"] else "") + "\n")
                result["at"] = dt.datetime.now(dt.timezone.utc).isoformat()
                updates.write_result(result)
    except Exception:                         # the log or the result itself would not write: nothing left to tell
        pass
    return 0


def _auto_update_clone(latest: str, old: str, log) -> None:
    """Steps 4-9 of the automatic run, under the lock: the newest release tag, fast-forward only, then the installer
    in its automatic mode, then a restart of every running store. Raises _AutoStop for a result other than ok."""
    try:
        source = _clone_to_update(updates.read_install() or {})
    except _ClonePlease as e:
        raise _AutoStop("failed", e.short)
    tag = f"v{latest}"
    if (out := _git_auto(source, log, "fetch", "--tags")).returncode != 0:
        raise _AutoStop("failed", _git_reason(out))
    show = _git_auto(source, log, "show", f"{tag}:CHANGELOG.md")
    if show.returncode != 0:
        raise _AutoStop("failed", f"cannot read CHANGELOG.md at {tag}: {_git_reason(show)}")
    if blocker := updates.manual_blocker(show.stdout, old, latest):
        raise _AutoStop("blocked", blocker)
    anc = _git_auto(source, log, "merge-base", "--is-ancestor", "HEAD", tag)
    if anc.returncode == 1:
        raise _AutoStop("failed", "the clone has its own commits")
    if anc.returncode != 0:
        raise _AutoStop("failed", _git_reason(anc))
    if (out := _git_auto(source, log, "merge", "--ff-only", tag)).returncode != 0:
        raise _AutoStop("failed", _git_reason(out))
    if run_installer(source, [*updates.install_flags(), "--auto-run"], log=log) != 0:
        raise _AutoStop("failed", "the installer failed (see ~/.slopymemory/logs/update.log)")
    stuck = []                                # one store that will not start (a failed backup) stops no other
    for st in running_stores():
        try:
            _restart(st)
            log.write(f"{st.name}: restarted\n")
        except Exception as e:
            log.write(f"{st.name}: did not restart: {e}\n")
            stuck.append(f"store {st.name} did not restart: {(str(e).strip().splitlines() or [type(e).__name__])[0]}")
    if stuck:
        raise _AutoStop("failed", f"updated, but {'; '.join(stuck)}")


def cmd_record_install(a) -> int:
    try:                                     # not a git clone, or no git at all: installed fine, just never checked
        out = subprocess.run(["git", "-C", a.source, "remote", "get-url", "origin"], capture_output=True, text=True)
        remote = out.stdout.strip() if out.returncode == 0 else None
    except OSError:
        remote = None
    # an automatic update needs the daily check: install.sh already sends yes for both, this keeps the record true
    auto = a.auto_update == "yes"
    updates.write_install(Path(a.source), a.flags.split() if a.flags else [], auto or a.update_check == "yes", remote,
                          auto_update=auto)
    return 0


def read_memories(st: Store) -> list[tuple]:
    """Every memory of a store as (memory_id, created_at, text), read over the DSN the store's own server connects
    with (an adopted store names its own in [env]) — one SELECT, nothing else can be issued through this path."""
    dsn = st.server_env()["DATABASE_URL"]
    with psycopg.connect(dsn, connect_timeout=10, **platform_ops.pg_password(dsn)) as conn:
        conn.read_only = True                     # the session refuses a write too: "never deletes" is enforced, not promised
        with conn.cursor() as cur:
            cur.execute("SELECT memory_id, created_at, text FROM m3_memory ORDER BY created_at")
            return cur.fetchall()


def cmd_scan_store(a) -> int:
    """A REPORT of the memories that look like they carry a secret — the same test `memory_save` refuses new
    saves with, run over what is already stored. Shows memory_id, when, and the kind; never the text (the point
    is not to repeat it), and never deletes: the memories are the user's."""
    if (rc := _bad_name(a.store)) is not None:
        return rc
    if not Store.exists(a.store):
        return fail(f"no store named {a.store} — `slopymem list` — see SETUP.md#registry")
    st = Store.load(a.store)
    try:
        from agent_memory.guard import find_secret     # the substrate's guard: one test for saves and scans
    except ImportError as e:
        return fail(f"the substrate (agent_memory) does not import: {e} — see SETUP.md#package")
    try:
        rows = read_memories(st)
    except psycopg.Error as e:
        why = str(e).strip()
        if st.postgres == "embedded" and not postgres("embedded").is_running():
            why = f"the embedded Postgres is not running (it starts with the store's server: `slopymem start {st.name}`)"
        return fail(f"{st.name}: cannot read database {st.database}: {why} — see SETUP.md#postgres")
    hits = 0
    for memory_id, created, text in rows:
        s = find_secret(text)
        if s is None:
            continue
        hits += 1
        when = created.strftime("%Y-%m-%d %H:%M") if created is not None else "?"
        print(f"{memory_id}  {when}  {s.kind}")
    print(f"{hits} of {len(rows)} memories look like they carry a secret — review and remove by hand: "
          f"slopymem shows, never deletes — see SETUP.md#secrets")
    return 0


def cmd_harness_memory(a) -> int:
    if a.action == "status":
        try:
            st = hm.status()
        except hm.HarnessMemoryError as e:
            return fail(str(e))
        except OSError as e:
            return fail(f"{e}{hm.ANCHOR}")
        for k, v in st.items():
            print(f"{k}: {v}")
        return 0
    targets = [a.harness] if a.harness else [h.id for h in harnesses.detected() if h.id in ("claude-code", "codex")]
    if not targets:
        print("no harness with a switch detected (Claude Code, Codex)")
        return 0
    if a.action == "off":
        print("This switches the harness's OWN file memory off in EVERY project on this machine (user settings), "
              "not only where slopymemory has a store. A project without a store then has no memory at all in that "
              "harness until you set one up, and when slopymemory is unavailable there is no fallback memory. "
              "The memory files are kept; `slopymem harness-memory on` brings it back.")
        if not confirm(f"switch off: {', '.join(targets)}?", a.yes):
            return fail("nothing changed")
    rc = 0
    for t in targets:
        try:
            if a.action == "off":
                print(hm.turn_off(t))
            else:
                print(hm.turn_on(t, choose=_ask_restore(t)))
        except hm.HarnessMemoryError as e:
            # A bare (no --harness) `on` covers every detected harness with a switch; one of them
            # never having been switched off by slopymemory is information, not a failure. An
            # explicit --harness still refuses: the user asked about exactly that one.
            if a.action == "on" and a.harness is None and "no record" in str(e):
                print(f"{t}: nothing to restore")
            else:
                rc = fail(str(e))
        except OSError as e:
            rc = fail(f"{t}: {e}{hm.ANCHOR}")
    return rc


def _ask_restore(harness_id: str):
    """The conflict handler passed to `turn_on`, bound to the harness it is asking about — during
    uninstall or a bare `on` covering several harnesses, "it changed" alone would not say which one.
    Asked when the value changed after slopymemory set it; --yes never answers this."""
    def ask(prior: str, current: str) -> str:
        print(f"{harness_id}: it changed after slopymemory set it: before slopymemory it was {prior}, now it is {current}")
        print("restore the earlier value (r) or keep the current one (k)? ", end="", flush=True)
        return "restore" if sys.stdin.readline().strip().lower() == "r" else "keep"
    return ask


def cmd_register(a) -> int:
    if a.detected:
        if a.harness is not None:
            return fail("give a harness name OR --detected, not both — see SETUP.md#harnesses")
        return register_detected(a.yes, print_summary=not a.no_summary, existing_only=a.existing_only)
    return register(a.harness, a.yes, print_summary=not a.no_summary, existing_only=a.existing_only)


def cmd_link_command(a) -> int:
    """Put `slopymem` on PATH as a link in the user's bin folder (asks first). Never a failure: a no, a foreign
    `slopymem` or a blocked folder is said and the install goes on — the full path always works."""
    from . import command_link as cl
    b, target = cl.bin_dir(), harnesses.command_path()
    declined = paths.home() / "command-link-declined"     # a no given to the installer, remembered across updates
    state = cl.state(b, target)
    if a.existing_only and state != "stale":         # the automatic update: only a link of ours is kept pointing right
        if state == "absent" and not declined.exists():
            print(f"offer waiting: put slopymem on your PATH, a link in {b} (slopymem link-command)")
        return 0
    if state in ("absent", "stale") and not target.exists():     # e.g. SLOPYMEM_PYTHON names an interpreter with no command beside it
        print(f"slopymem not linked: {target} does not exist")
        return 0
    if state == "present":
        print(f"slopymem is already linked in {b}")
    elif state in ("foreign", "blocked"):
        try:
            cl.ensure(b, target)
        except OSError as e:
            print(f"slopymem not linked: {e}; the command is {target}")
        return 0
    elif a.installer and declined.exists():
        print(f"slopymem not linked: you said no earlier (slopymem link-command asks again); the command is {target}")
        return 0
    elif not confirm(f"replace the slopymem link in {b} (it points to {cl.points_to(cl.link(b))}) with one to {target}?"
                     if state == "stale" else f"put slopymem on your PATH: link {cl.link(b)} -> {target}?", a.yes):
        if a.installer and paths.home().is_dir():
            declined.write_text("no\n", encoding="utf-8", newline="\n")          # every `slopymem update` re-runs the installer: ask once
        print(f"not linked; the command is {target}"); return 0
    else:
        declined.unlink(missing_ok=True)
        try:
            cl.ensure(b, target)
        except OSError as e:
            print(f"slopymem not linked: {e}; the command is {target}"); return 0
        print(f"slopymem linked in {b}")
    if not cl.on_path(b, os.environ.get("PATH", "")):
        print(platform_ops.path_hint(b))
    return 0


def cmd_summary(a) -> int:
    print("\n".join(harnesses.summary()))
    return 0


# --- the installer's verbs: each prints, asks unless --yes, is idempotent, names SETUP.md#<id> on failure ---------

def cmd_install_postgres(a) -> int:
    """Which Postgres new stores go on, verified: a scratch database is created, pgvector checked IN it, and it is
    dropped. `--postgres` names one; otherwise the system Postgres is probed and offered, else the embedded one
    (whose data dir this creates — from then on `init` defaults to it). A cluster that was down is left down."""
    system = postgres("system")
    embedded_ok = embedded_pg.available()
    requested = a.postgres
    if requested is None:
        pgdir = paths.embedded_pg_dir()
        if pgdir.exists() and embedded_ok:
            print(f"the embedded Postgres is already set up under {pgdir}; new stores go on it")
            requested = "embedded"
        else:
            try:
                can, why = system.can_provision(), None
            except InitRefused as e:
                can, why = False, str(e)
            if can:
                print(f"found: {system.describe()}")
                requested = "system" if confirm("use the system Postgres for new stores? (no → the embedded one)", a.yes) else "embedded"
            else:
                print(f"the system Postgres cannot provision stores here: {why or TEMPLATE_HINT}")
                print("new stores go on the embedded Postgres (PostgreSQL 18 + pgvector from the embedded-postgres wheel, "
                      f"under {pgdir}, unix socket only)")
                requested = "embedded"
    try:
        choice = choose_backend(system, embedded_ok, requested)
    except InitRefused as e:
        return fail(str(e))
    pg = postgres(choice.backend)
    scratch = f"slopymem_install_check_{os.getpid()}"
    print(f"verify the {choice.backend} Postgres with a scratch database {scratch}: create it, check pgvector installs in it, drop it")
    if not confirm("go on?", a.yes):
        return fail("nothing verified")
    was_running = pg.is_running() if choice.backend == "embedded" else True
    vector, failure = None, None
    try:
        pg.create_database(scratch)
        vector = pg.vector_installed(scratch)
    except InitRefused as e:
        failure = str(e)
    except Exception as e:
        failure = f"{choice.backend} Postgres: the scratch database check failed: {e} — see SETUP.md#postgres"
    finally:                                        # on every path: no scratch database left behind, the cluster as it was
        try:
            if pg.database_exists(scratch):
                pg.drop_database(scratch)
        except Exception as e:
            failure = (failure + "; " if failure else "") + f"the scratch database {scratch} was not dropped: {e} — see SETUP.md#postgres"
        if choice.backend == "embedded" and not was_running:
            try:
                pg.stop()                           # the check started it; a store's server starts it again when needed
            except Exception as e:                  # said beside the check's own failure, never a traceback over it
                failure = (failure + "; " if failure else "") + f"the embedded Postgres was not stopped after the check: {e}"
    if failure:
        return fail(failure)
    if not vector:
        return fail(f"{choice.backend} Postgres: the scratch database was created but pgvector did not install in it — see SETUP.md#postgres")
    print(f"{choice.backend} Postgres verified: {pg.describe()}; new stores go on it")
    return 0


def cmd_install_model(a) -> int:
    """The embedder at its pinned revision into the shared Hugging Face cache — once. Cached: nothing asked."""
    from agent_memory.config import settings          # the substrate's own model name and pins: one source of truth
    model, pin, code_pin = settings.embed_model, settings.embed_revision, settings.embed_code_revision
    if install_steps.weights_complete(model, pin) is not None:
        print(f"{model} at revision {pin[:12]} is already in the Hugging Face cache; checking its code")
    # download_model asks once, with the real size in the question, right before the weights are fetched; the code the
    # config names is checked (and fetched when a file is missing) whether or not the weights were cached
    def ask(note: str) -> bool:
        print(f"download {model} at revision {pin[:12]} — {note}")
        return confirm("go on?", a.yes)
    try:
        local = install_steps.download_model(pin, model, code_revision=code_pin, ask=ask)
    except Exception as e:
        return fail(f"the model download failed: {e} — see SETUP.md#model")
    if local is None:
        return fail("nothing downloaded; no server can start without it — see SETUP.md#model")
    print(f"model ready: {local}")
    return 0


def cmd_uninstall(a) -> int:
    """Everything the install put on the machine, listed first, then asked about twice: the venv, the launcher's
    registrations (each harness's own remove command, only where it IS registered), the offer line (only where
    present), the logs and the registry. The stores and the embedded Postgres are KEPT unless --data, which drops
    every store's database through its own backend and deletes stores/ and pg/ — after a third question that lists
    the store names and is never answered by --yes. --yes without --data is refused: the data left behind must be
    seen."""
    if a.yes and not a.data:
        return fail("uninstall refuses --yes without --data: the stores stay behind and you must see that; run it "
                    "without --yes, or add --data to remove the stores too (asked a third time, by name)", code=2)
    home, venv, logs, reg = paths.home(), paths.home() / "venv", paths.logs_dir(), paths.registry_file()
    stores_dir, pgdir = paths.stores_dir(), paths.embedded_pg_dir()
    stores = all_stores()
    lp = harnesses.launcher_path()
    to_unregister = [h for h in harnesses.detected() if h.registered(lp)]
    offer_files = [(h, h.instructions_file()) for h in harnesses.KNOWN if h.instructions_file is not None
                   and harnesses.offer_line_state(h.instructions_file(), h.offer_line) != "absent"]
    from . import command_link as cl
    link_bin, link_target = cl.bin_dir(), platform_ops.venv_program(venv, "slopymem")
    has_link = cl.state(link_bin, link_target) == "present"
    from .harnesses import claude_hook
    hook_files = [(h, h.session_hook()) for h in harnesses.KNOWN if h.session_hook is not None
                  and claude_hook.state(h.session_hook(), "") in ("present", "stale")]
    # harness-memory state can be unreadable for reasons that have nothing to do with slopymemory (a
    # malformed ~/.claude/settings.json the user broke by hand, a permissions problem) — that must never
    # block uninstall for a user who may never have touched harness-memory. It is said and left alone.
    hm_unreadable = None
    try:
        hm_status = hm.status()
    except (hm.HarnessMemoryError, OSError) as e:
        hm_status = {}
        hm_unreadable = _hm_reason(e)
    to_restore = [t for t, v in hm_status.items()
                  if v in ("off (slopymemory)", "on (changed since slopymemory switched it off)")]
    # a record can exist while the harness's CURRENT state can't be read (codex broken right now) — hm.status()
    # then reports "unknown (...)" for it, which is neither restored (not in to_restore) nor said anywhere else;
    # a record must never outlive the install silently, so it earns its own preview line.
    codex_kept = (not hm_unreadable and hm_status.get("codex", "").startswith("unknown (")
                  and hm.has_record("codex"))
    names = ", ".join(st.name for st in stores) or "none"
    try:                                    # Windows: the tasks that start this home's servers; none on Linux
        tasks, tasks_unreadable = platform_ops.list_tasks(home), None
    except (OSError, subprocess.SubprocessError) as e:
        tasks, tasks_unreadable = [], str(e)
    task_purposes = _task_purposes(stores)
    if pgdir.exists() and "postgres" not in task_purposes:
        task_purposes.append("postgres")
    if not home.exists() and not to_unregister and not offer_files and not hook_files and not has_link and not to_restore and not hm_unreadable and not codex_kept and not tasks:
        print(f"nothing to uninstall: {home} does not exist and no harness has the launcher registered"); return 0
    print("uninstall will remove:")
    if hm_unreadable:
        print(f"  harness memory state unreadable: {hm_unreadable} — see SETUP.md#harness-memory; left as it is")
    elif to_restore:
        print("  harness memory switched off by slopymemory: restored first")
    if codex_kept:
        print(f"  Codex: harness memory record kept — state {hm_status['codex']}; "
              f"restore by hand: codex features enable memories")
    if pgdir.exists():                      # its binaries live in the venv: a cluster left running would outlive them
        print("  (first: stop the embedded Postgres if it is running — its data is kept" + ("" if a.data else " unless --data") + ")")
    if tasks:
        print(f"  the Scheduled Tasks {', '.join(tasks)}")
    elif tasks_unreadable:
        print(f"  the Scheduled Tasks of this home: not listed ({tasks_unreadable}); removed if there: "
              + (", ".join(platform_ops.task_name(home, p) for p in task_purposes) or "none known"))
    print(f"  the venv {venv}" + ("" if venv.exists() else " (not there)"))
    print("  harness registrations: " + (", ".join(h.name for h in to_unregister) or "none"))
    print("  the offer line in: " + (", ".join(str(f) for _, f in offer_files) or "none present"))
    for _, f in hook_files:
        print(f"  the session-start hook in {f}")
    if has_link:
        print(f"  the command link {cl.link(link_bin)}")
    print(f"  {logs} and {reg}")
    if a.data:
        secrets = [str(f) for f in (embedded_pg.port_file(pgdir), embedded_pg.passfile(pgdir)) if f.exists()]   # on TCP only
        print(f"  --data: the databases of {len(stores)} store(s) ({names}), then {stores_dir} and {pgdir}"
              + (f", with {' and '.join(secrets)}" if secrets else ""))
    else:
        print(f"  KEPT: {stores_dir} ({len(stores)} store(s): {names}) and {pgdir} — add --data to remove them too")
    if paths.backups_dir().exists():
        print(f"  KEPT{' with --data too' if a.data else ''}: {paths.backups_dir()}, the stores' backups, which hold their "
              f"memories — delete the folder yourself if they must go too")
    if not confirm("remove these?", a.yes):
        return fail("nothing removed")
    if not confirm("really? this cannot be undone", a.yes):
        return fail("nothing removed")
    rc = 0
    restored = []
    for t in to_restore:                    # a record must never outlive the install silently: restored FIRST
        try:
            print(hm.turn_on(t, choose=_ask_restore(t)))
            restored.append(t)
        except hm.HarnessMemoryError as e:
            rc = fail(str(e))
    if a.data:
        print(f"the stores whose databases will be DROPPED: {names}")
        print("type y to drop them (--yes does not answer this one): ", end="", flush=True)
        if sys.stdin.readline().strip().lower() != "y":
            if restored:
                return fail(f"harness memory ({', '.join(restored)}) was already restored above; nothing else removed")
            return fail("nothing removed")
    kept, foreign = [], []                  # --data: stores whose server may still run, or that a start could still take
    with contextlib.ExitStack() as no_start:
        for st in list(stores) if a.data else []:       # none can come between a store's stop and its drop
            try:
                no_start.enter_context(_no_start(st))
            except _Gone as e:
                print(e); stores.remove(st)
            except _NotLocked as e:
                rc = fail(str(e)); kept.append(st)
        for st in stores:                   # the servers first, in both modes: the venv they run from is going
            if st in kept:
                continue
            try:
                srv.stop(st, wait_s=srv.DEADLINE_S)
            except RuntimeError as e:
                rc = fail(str(e))
                if a.data:
                    (foreign if isinstance(e, srv.NotOurs) else kept).append(st)
        platform_ops.sweep_requests(home)   # Windows: they hold environment values; before anything can end this early
        if kept or foreign:                 # it cannot finish: no database goes, and what is needed to try again stays
            def named(some): return ", ".join(f"store {st.name}" for st in some)
            why = [f"{named(kept)} could not be stopped or locked"] if kept else []
            why += [f"the port of {named(foreign)} is held by something that is not this store's server; end it, or give the "
                    f"store another port in its store.toml"] if foreign else []
            return fail(f"no store was removed, nor the venv: {'; '.join(why)} (see above). Then run "
                        f"`slopymem uninstall --data` again"
                        + (f". The harness memory ({', '.join(restored)}) was already restored above" if restored else ""))
        for st in stores if a.data else []:
            pg = postgres(st.postgres)
            try:
                if pg.database_exists(st.database):
                    pg.drop_database(st.database)
                    print(f"dropped database {st.database} ({st.postgres} Postgres)")
            except Exception as e:          # InitRefused carries its anchor; anything else is said as it is
                rc = fail(f"{st.name}: database {st.database} not dropped: {e}")
                continue
            errors = []                     # whoever waits to start it finds the store gone
            _delete(st.toml_file(), errors); _delete(st.server_lock(), errors)
            if errors:
                rc = fail(f"{st.name}: not fully removed: " + "; ".join(errors))
    if pgdir.exists():                      # in both modes, before the venv: pg_ctl and the postmaster binary live there
        try:
            print("embedded Postgres stopped" if postgres("embedded").stop() else "embedded Postgres was not running")
        except Exception as e:
            # The uninstall ENDS here: pg_ctl and the postmaster binary live in the venv, and removing it under a
            # postmaster that did not stop leaves a cluster nobody can stop cleanly. Nothing after this point is
            # removed (the registrations, the logs, the registry, the venv); what was already done above is printed.
            pg_ctl = (embedded_pg.BIN / "pg_ctl") if embedded_pg.BIN else platform_ops.site_packages(venv) / "embedded_postgres" / "pginstall" / "bin" / platform_ops.exe("pg_ctl")
            return fail(f"the embedded Postgres did not stop: {e}\n"
                        f"nothing more was removed — the venv is KEPT, pg_ctl lives in it. Stop the cluster by hand:\n"
                        f"  {pg_ctl} -D {pgdir} -m fast stop\n"
                        f"(or, if pg_ctl cannot: kill -TERM $(head -1 {pgdir / 'postmaster.pid'})), then run `slopymem uninstall` again")
    if tasks or tasks_unreadable:           # nothing they started runs any more
        try:
            for name in platform_ops.remove_tasks(home, task_purposes):
                print(f"removed the Scheduled Task {name}")
        except (OSError, subprocess.SubprocessError) as e:
            rc = fail(str(e))
    if a.data:
        rc |= _rmtree(stores_dir) | _rmtree(pgdir) | _rmtree(pgdir.with_name(pgdir.name + ".lock"))
        rc |= _rmtree(embedded_pg.port_file(pgdir)) | _rmtree(embedded_pg.passfile(pgdir))   # on TCP (Windows) only
    for h in to_unregister:
        rc |= harnesses.unregister(h, lp)
    for h, f in offer_files:
        try:
            if harnesses.remove_offer_line(f):
                print(f"offer line removed from {f}")
        except OSError as e:
            rc = fail(f"{h.name}: the offer line could not be removed from {f}: {e} — see SETUP.md#harnesses")
    for h, f in hook_files:
        try:
            if claude_hook.remove(f):
                print(f"session-start hook removed from {f}")
        except OSError as e:
            rc = fail(f"{h.name}: the session-start hook could not be removed from {f}: {e} — see SETUP.md#harnesses")
    if has_link:
        try:
            if cl.remove(link_bin, link_target):
                print(f"removed the command link {cl.link(link_bin)}")
        except OSError as e:
            rc = fail(f"the command link {cl.link(link_bin)} could not be removed: {e}")
    rc |= _rmtree(logs) | _rmtree(home / "run")     # run/: the Scheduled Tasks' start results (Windows)
    for mark in ("noticed", "command-link-declined", "update-result.json"):   # carried across an update, never across a reinstall
        rc |= _rmtree(home / mark)
    if reg.exists():
        try:
            reg.unlink()
        except OSError as e:
            rc = fail(f"{reg}: {e}")
    rc |= _rmtree(venv)                     # last: this very process runs from it
    try:
        if home.exists() and not any(home.iterdir()):
            home.rmdir(); print(f"removed {home}")
        elif home.exists():
            print(f"left {home} with: {', '.join(sorted(p.name for p in home.iterdir()))}")
    except OSError as e:
        rc = fail(f"{home}: {e}")
    print("uninstalled" + (" with errors above" if rc else ""))
    return rc


def _rmtree(path: Path) -> int:
    """Remove a tree, 0 or 1 with every reason said; a path that is not there is nothing to do."""
    if not path.exists() and not path.is_symlink():
        return 0
    errors = []
    _delete(path, errors)
    if errors:
        return fail("not fully removed: " + "; ".join(errors))
    print(f"removed {path}")
    return 0


def build() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="slopymem")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init"); s.add_argument("name", nargs="?"); s.add_argument("--dialect", default="coding", choices=["coding", "design"])
    s.add_argument("--postgres", choices=["system", "embedded"], help="default: embedded if ~/.slopymemory/pg exists, else system if it can provision, else embedded")
    s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_init)
    s = sub.add_parser("link"); s.add_argument("store"); s.add_argument("--path"); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_link)
    s = sub.add_parser("unlink"); s.add_argument("--path"); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_unlink)
    s = sub.add_parser("list"); s.set_defaults(fn=cmd_list)
    s = sub.add_parser("status", help="for harnesses: version, launcher, and the store for a folder (starts nothing)")
    s.add_argument("--json", action="store_true", required=True, help="the only output form (schema 1)")
    s.add_argument("--project", metavar="FOLDER", help="absolute path; default: the current folder")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("session-notice", help="for a harness's session-start hook: one line when the folder has no store")
    s.set_defaults(fn=cmd_session_notice)
    s = sub.add_parser("start"); s.add_argument("store"); s.set_defaults(fn=cmd_start)
    s = sub.add_parser("stop"); s.add_argument("store", nargs="?"); s.add_argument("--all", action="store_true"); s.set_defaults(fn=cmd_stop)
    s = sub.add_parser("remove"); s.add_argument("store"); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_remove)
    s = sub.add_parser("doctor"); s.set_defaults(fn=cmd_doctor)
    s.add_argument("--report", action="store_true", help="print a block to paste into an issue (nothing is sent; it connects to each store's Postgres for its version)")
    s = sub.add_parser("update", help="update slopymemory from the clone it was installed from (asked; --auto-update on|off sets the automatic one)")
    s.add_argument("--yes", action="store_true"); s.add_argument("--check", choices=["on", "off"])
    s.add_argument("--auto-update", choices=["on", "off"], help="update by itself after a session ends")
    s.add_argument("--notes", action="store_true", help="what changed in the last update")
    s.add_argument("--auto-run", action="store_true", help=argparse.SUPPRESS)   # a launcher starts it
    s.add_argument("--after-pid", type=int, help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_update)
    s = sub.add_parser("record-install")                                   # the installer's own step; not for users
    s.add_argument("--source", required=True); s.add_argument("--flags", default="")
    s.add_argument("--update-check", choices=["yes", "no"], required=True)
    s.add_argument("--auto-update", choices=["yes", "no"], required=True); s.set_defaults(fn=cmd_record_install)
    s = sub.add_parser("scan-store", help="report memories that look like secrets (never deletes)"); s.add_argument("store"); s.set_defaults(fn=cmd_scan_store)
    s = sub.add_parser("register"); s.add_argument("harness", nargs="?"); s.add_argument("--detected", action="store_true", help="every harness found on this machine")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--no-summary", action="store_true", help="suppress the first-run summary this prints when something changed")
    s.add_argument("--existing-only", action="store_true", help=argparse.SUPPRESS)   # the automatic update: nothing new
    s.set_defaults(fn=cmd_register)
    s = sub.add_parser("link-command", help="put slopymem on your PATH: a link in ~/.local/bin (asks first)")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--installer", action="store_true", help=argparse.SUPPRESS)   # install.sh: a remembered no wins
    s.add_argument("--existing-only", action="store_true", help=argparse.SUPPRESS)   # the automatic update: no new link
    s.set_defaults(fn=cmd_link_command)
    s = sub.add_parser("summary", help="what slopymemory changed on this machine (read-only)"); s.set_defaults(fn=cmd_summary)
    s = sub.add_parser("harness-memory", help="switch a harness's own file memory off or back on (asked; reversible)")
    s.add_argument("action", choices=["off", "on", "status"])
    s.add_argument("--harness", choices=["claude-code", "codex"], help="default: every detected harness with a switch")
    s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_harness_memory)
    s = sub.add_parser("install-postgres", help="choose and verify the Postgres new stores go on (the installer's step 3)")
    s.add_argument("--postgres", choices=["system", "embedded"]); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_install_postgres)
    s = sub.add_parser("install-model", help="the embedder at its pinned revision into the Hugging Face cache, once (step 4)")
    s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_install_model)
    s = sub.add_parser("uninstall", help="remove the install; the stores are kept unless --data")
    s.add_argument("--yes", action="store_true"); s.add_argument("--data", action="store_true", help="also drop every store's database and delete stores/ and pg/")
    s.set_defaults(fn=cmd_uninstall)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build().parse_args(argv)
    try:
        return a.fn(a)
    except ConfigError as e:            # a registry/store file that does not read: the message, not a traceback
        return fail(str(e))
    except hm.HarnessMemoryError as e:  # a harness-memory read/write failure a command did not already catch itself
        return fail(str(e))


if __name__ == "__main__":
    sys.exit(main())
