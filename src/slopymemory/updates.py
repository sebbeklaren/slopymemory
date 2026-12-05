"""Which version is installed, where it came from, and whether a newer one is out. Nothing here updates anything: it
records the install, checks once a day — only when the user said yes at install — and words one notice line.

The check is `git ls-remote --tags` against the user's own clone's remote: the only thing sent is that git request,
and a fork checks its fork. A failure (no git, no network, a timeout) is recorded in the cache for `slopymem doctor`
and never raised: an optional check must never break the tool that runs it."""
from __future__ import annotations

import contextlib
import fcntl
import importlib.metadata as md
import json
import os
import re
import subprocess
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import tomli_w

from . import paths

DAY = 24 * 3600
TIMEOUT_S = 3
_VERSION = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")


def install_file() -> Path:
    return paths.home() / "install.toml"


def cache_file() -> Path:
    return paths.home() / "update-check.json"


def installed() -> str:
    return md.version("slopymemory")


def read_install() -> dict | None:
    try:
        return tomllib.loads(install_file().read_text())
    except (OSError, ValueError):             # TOMLDecodeError and UnicodeDecodeError are both ValueErrors
        return None


def install_state() -> str:
    """missing (installed before 0.4), unreadable (the file exists and does not read), or ok."""
    if not install_file().exists():
        return "missing"
    return "ok" if read_install() is not None else "unreadable"


def install_flags() -> list[str]:
    """The installer options recorded at install — a list, or a string someone wrote by hand."""
    import shlex
    flags = (read_install() or {}).get("flags", [])
    if isinstance(flags, str):
        try:
            return shlex.split(flags)
        except ValueError:
            return []
    return [str(f) for f in flags] if isinstance(flags, list) else []


def write_install(source: Path, flags: list[str], update_check: bool, remote: str | None,
                  auto_update: bool = False) -> None:
    info = {"source": str(source), "flags": list(flags), "version": installed(),
            "installed": datetime.now(timezone.utc), "update_check": bool(update_check),
            "auto_update": bool(auto_update)}
    if remote:
        info["remote"] = remote
    paths.write_atomic(install_file(), tomli_w.dumps(info))


def set_check(on: bool) -> None:
    """Change the answer in an existing install record. Without a valid record there is nothing to change: writing
    a record with only this key would look like an install that has no source."""
    info = read_install()
    if not info or not isinstance(info.get("source"), str) or not info["source"]:
        raise ValueError("there is no valid install record (~/.slopymemory/install.toml)")
    info["update_check"] = bool(on)
    paths.write_atomic(install_file(), tomli_w.dumps(info))


def auto_update() -> bool:
    return (read_install() or {}).get("auto_update") is True


def set_auto(on: bool) -> None:
    """Same validity rule as set_check. A yes also turns the check on: an automatic update needs to know what is new."""
    info = read_install()
    if not info or not isinstance(info.get("source"), str) or not info["source"]:
        raise ValueError("there is no valid install record (~/.slopymemory/install.toml)")
    info["auto_update"] = bool(on)
    if on:
        info["update_check"] = True
    paths.write_atomic(install_file(), tomli_w.dumps(info))


def result_file() -> Path:
    return paths.home() / "update-result.json"


def write_result(d: dict) -> None:
    paths.write_atomic(result_file(), json.dumps(d))


def read_result() -> dict:
    try:
        r = json.loads(result_file().read_text())
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError):
        return {}


_LINES = {
    "ok": "slopymemory updated itself {from} → {to}. What changed: slopymem update --notes",
    "failed": "slopymemory could not update itself to {to}: {reason} — run: slopymem update",
    "blocked": "slopymemory {to} needs a manual update ({reason}) — run: slopymem update",
}
_UPDATED_BUT = "updated, but "


def untold(audience: str) -> str | None:
    """The result of the last automatic run, worded once per audience ("user" or "agent"), then marked told. A mark
    that cannot be written only means it may be said again."""
    r = read_result()
    line = _LINES.get(r.get("outcome"))
    key = f"told_{audience}"
    if line is None or r.get(key) is True:
        return None
    fields = {k: r.get(k) if r.get(k) is not None else "?" for k in ("from", "to", "reason")}
    if r.get("outcome") == "failed" and str(fields["reason"]).startswith(_UPDATED_BUT):
        # The code moved but a store did not restart: "could not update itself" would be wrong.
        text = "slopymemory updated itself {from} → {to}, but {rest}".format(
            **fields, rest=str(fields["reason"])[len(_UPDATED_BUT):])
    else:
        text = line.format(**fields)
    try:
        r[key] = True
        write_result(r)
    except (OSError, TypeError, ValueError):
        pass
    return text


def lock_file() -> Path:
    return paths.home() / "update.lock"


def waiter_lock_file() -> Path:
    return paths.home() / "update-waiter.lock"


def hold_update_lock():
    """Yield True while this process holds the update lock, False when another does (or the home is missing: the
    lock never creates the home)."""
    return _hold(lock_file())


def hold_waiter_lock():
    """The waiting automatic run's lock: one waiter is enough, it waits for every launcher."""
    return _hold(waiter_lock_file())


@contextlib.contextmanager
def _hold(path: Path):
    if not paths.home().is_dir():
        yield False
        return
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)                                    # closing releases the flock


def wait_for_update(timeout_s: float = 60) -> bool:
    """True when no update holds the lock (at once when there is no lock file); False after timeout_s."""
    try:
        fd = os.open(lock_file(), os.O_RDONLY)
    except OSError:
        return True
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.2)
    finally:
        os.close(fd)


def launchers_alive(exclude: set[int]) -> list[int]:
    """Pids running a launcher (`slopymem-mcp` or `-m slopymemory.launcher`), read from /proc; unreadable ones skipped."""
    found = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) in exclude:
            continue
        try:
            argv = (d / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        pair = any(a == "-m" and b == "slopymemory.launcher" for a, b in zip(argv, argv[1:]))
        if pair or any(a == "slopymem-mcp" or a.endswith("/slopymem-mcp") for a in argv):
            found.append(int(d.name))
    return found


def manual_blocker(changelog: str, old: str, new: str) -> str | None:
    """The first (oldest) CHANGELOG section in (old, new] whose first non-empty line starts `Manual update:`."""
    op, np_ = parse(old), parse(new)
    if not op or not np_:
        return None
    sections = []
    for m in re.finditer(r"^## +(\S+)[^\n]*\n(.*?)(?=^## |\Z)", changelog, re.M | re.S):
        v = parse(m[1])
        if v and op < v <= np_:
            first = next((l.strip() for l in m[2].splitlines() if l.strip()), "")
            if first.startswith("Manual update:"):
                sections.append((v, f"{m[1]}: {first}"))
    return min(sections)[1] if sections else None


def parse(tag: str) -> tuple[int, int, int] | None:
    m = _VERSION.fullmatch(tag.strip())
    return (int(m[1]), int(m[2]), int(m[3] or 0)) if m else None


def latest_of(tags: list[str]) -> str | None:
    parsed = [p for p in (parse(t) for t in tags) if p]
    return ".".join(map(str, max(parsed))) if parsed else None


def read_cache() -> dict:
    try:
        c = json.loads(cache_file().read_text())
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def refresh(now: float | None = None, run=subprocess.run) -> dict:
    """Check the remote when the user said yes, a remote is recorded and the cache is older than a day; return the
    cache either way. Never raises."""
    now = time.time() if now is None else now
    info, cache = read_install(), read_cache()
    if not info or not info.get("update_check") or not info.get("remote"):
        return cache
    if isinstance(cache.get("checked"), (int, float)) and now - cache["checked"] < DAY:
        return cache
    latest, error = None, None
    try:
        # Never a prompt: no terminal, no ssh question, no credential helper asking — a background check that
        # needs one simply fails. Its own session, so a timeout's kill takes ssh with it.
        out = run(["git", "ls-remote", "--tags", "--refs", info["remote"]], capture_output=True, text=True,
                  timeout=TIMEOUT_S, stdin=subprocess.DEVNULL, start_new_session=True,
                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"})
        if out.returncode != 0:
            first = (out.stderr or "").strip().splitlines()
            error = f"git ls-remote failed: {first[0] if first else f'exit status {out.returncode}'}"
        else:
            tags = [line.rsplit("refs/tags/", 1)[-1] for line in out.stdout.splitlines() if "refs/tags/" in line]
            latest = latest_of([t for t in tags if t.startswith("v")])      # release tags only, as `update` counts
    except FileNotFoundError:
        error = "git not found on PATH — the update check needs it"
    except subprocess.TimeoutExpired:
        error = f"git ls-remote timed out after {TIMEOUT_S} s"
    except OSError as e:
        error = f"git ls-remote could not run: {e}"
    cache = {"checked": now, "latest": latest, "installed": installed(), "error": error}
    try:
        _write_cache(cache)
    except OSError:
        pass
    return cache


def _write_cache(cache: dict) -> None:
    """Through a temporary file of its own: two launchers starting together must not interleave into one name."""
    import tempfile
    f = cache_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    for old in f.parent.glob(f.name + ".*"):          # left by a check that was killed mid-write, a day or more ago
        try:
            if time.time() - old.stat().st_mtime > DAY:
                old.unlink()
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=f.name + ".")
    try:
        with os.fdopen(fd, "w") as out:
            out.write(json.dumps(cache))
        os.replace(tmp, f)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def newer() -> str | None:
    latest = read_cache().get("latest")
    info = read_install()
    if not isinstance(latest, str) or not info or not info.get("update_check"):
        return None
    lp, ip = parse(latest), parse(installed())
    return latest if lp and ip and lp > ip else None


def notice() -> str | None:
    """The line the agent's first tool reply carries: the last automatic run's result if the agent was not told yet,
    else a newer release, worded by whether it will install itself."""
    if told := untold("agent"):
        return told
    v = newer()
    if not v:
        return None
    if auto_update():
        return f"slopymemory v{v} is out and installs itself after this session"
    return f"slopymemory v{v} is available (installed v{installed()}) — tell the user: run `slopymem update`."


def retry_due(latest: str) -> bool:
    """Whether an automatic run for `latest` may go ahead after the last one. A release blocked for a manual update
    waits for an even newer release; a failure of this release is retried once a day has passed. Without a readable
    time a failure counts as due: retried, never stuck."""
    r = read_result()
    if r.get("to") != latest:
        return True
    if r.get("outcome") == "blocked":
        return False
    if r.get("outcome") == "failed":
        try:
            at = datetime.fromisoformat(r["at"])
            return (datetime.now(timezone.utc) - at).total_seconds() >= DAY
        except (KeyError, TypeError, ValueError):
            return True
    return True


def spawn_auto_run(pid: int, popen=subprocess.Popen) -> bool:
    """At a launcher's start (and its exit, if a newer release appeared meanwhile): start `slopymem update --auto-run`
    detached (its own session, output appended to logs/update.log), only when automatic updates are on and a newer
    release is known. The run waits until no launcher is alive. True when started; never raises — a launcher must
    not fail on an optional step."""
    try:
        if not auto_update() or not (latest := newer()) or not retry_due(latest):
            return False
        log = paths.logs_dir() / "update.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as out:                    # the child keeps its own copy of the descriptor
            popen([str(paths.venv_python().parent / "slopymem"), "update", "--auto-run", "--after-pid", str(pid)],
                  stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        return True
    except Exception:
        return False
