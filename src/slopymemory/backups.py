"""A backup of a store's database before a server of another version runs on it: a schema change must never have the
only copy of the data. `<state>/code-version` records the version whose server may last have touched the data, written
before that server is started, whether or not it then comes up. When it differs from the version about to start,
`pg_dump` first writes `<home>/backups/<store>/<recorded version>-<UTC time>.dump`: a new file each time, never over an
older one. The newest KEEP are kept."""
from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from . import paths, platform_ops, updates
from .store import Store

KEEP = 3          # a failed update, the step back and the step forward each add one: the first must survive the others
TIMEOUT_S = 600                            # SLOPYMEM_BACKUP_TIMEOUT names another, for a database too large for it
PG_ROOT = Path("/usr/lib/postgresql")      # Debian layout: one folder per installed major


class BackupFailed(RuntimeError):
    """No dump was made; the message is the reason, one line."""


class NotRecorded(RuntimeError):
    """The version about to start could not be recorded; the message is the reason, one line."""


def _file(store: Store) -> Path:
    return store.path() / "code-version"


def recorded(store: Store) -> str | None:
    try:
        return _file(store).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None


def forget(store: Store) -> None:
    """Remove the record: which version last touched the data is not known, so the next start backs up first."""
    _file(store).unlink(missing_ok=True)


def before_start(store: Store) -> None:
    """Called under the store's start lock, just before its server is started: back up and record when the data was
    left by another version. The installed version is read again after the backup, which takes time: a package
    replaced meanwhile is what the server would run. BackupFailed or NotRecorded: the server must not be started."""
    for left in (paths.backups_dir() / store.name).glob("*.part"):
        with contextlib.suppress(OSError):          # its launcher is gone, or we would not have the lock: never finished
            left.unlink()
    for _ in range(3):
        version = updates.installed()
        if recorded(store) == version:
            return
        made = dump(store)
        try:
            mark(store, version)
        except NotRecorded:
            # Nothing has run, so the data is as it was. Kept, one more with every retry would push out the older ones.
            # (Unless the record is there after all: the next start will trust it and make no backup.)
            if made is not None and recorded(store) != version:
                with contextlib.suppress(OSError):
                    made.unlink()
            raise
        prune(store)
    raise NotRecorded("the installed version changed again and again while the backup was made; start the store again")


def _sync(file: Path) -> None:
    with open(file, "r+b") as f:            # Windows syncs only a file open for writing
        os.fsync(f.fileno())


def mark(store: Store, version: str | None = None) -> None:
    """Record `version` (default: the installed one), on disk when this returns."""
    f = _file(store)
    tmp = f.with_name(f.name + ".tmp")
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text((version or updates.installed()) + "\n", encoding="utf-8", newline="\n")
        _sync(tmp)
        platform_ops.replace_durably(tmp, f)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise NotRecorded(str(e)) from e


def _binary(store: Store) -> str:
    if store.postgres == "embedded":
        from . import embedded_pg           # here: embedded_pg imports provision, which imports store
        if embedded_pg.BIN is None:
            raise BackupFailed("the embedded Postgres binaries are not installed")
        return embedded_pg.program("pg_dump")          # by its folder's short path on Windows, as every Postgres program
    # pg_dump refuses a server newer than itself, and PATH's is the distro wrapper's default major: the highest installed wins
    root = Path(os.environ.get("SLOPYMEM_PG_ROOT") or PG_ROOT)     # the env names another tree for tests: launcher subprocesses cannot be patched
    majors = sorted((int(d.name) for d in root.glob("*") if d.name.isdigit() and (d / "bin" / platform_ops.exe("pg_dump")).exists()),
                    reverse=True) if root.is_dir() else []
    if majors:
        return str(root / str(majors[0]) / "bin" / platform_ops.exe("pg_dump"))
    found = shutil.which("pg_dump")
    if found is None:
        raise BackupFailed("pg_dump not found on PATH")
    return found


_STAMP = re.compile(r"-(\d{8}T\d{6})Z\.dump")


def _made(f: Path) -> float:
    """When a dump was made: the time in its name, else (a dump from before names had one) the file's own."""
    if m := _STAMP.search(f.name):
        with contextlib.suppress(ValueError):
            return datetime.strptime(m[1], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).timestamp()
    return f.stat().st_mtime


def _dumps(folder: Path) -> list[tuple[float, Path]]:
    """Every dump there with its time, newest first; a file whose time cannot be read (a dangling link) is no dump."""
    found = []
    for f in folder.glob("*.dump"):
        with contextlib.suppress(OSError):
            found.append((_made(f), f))
    return sorted(found, reverse=True)


def _new_name(folder: Path, version: str | None) -> Path:
    """Always later than every dump there, so a clock that stepped back neither names one twice nor has the newest
    dump removed as the oldest."""
    at = max([int(time.time()), *(int(made) + 1 for made, _ in _dumps(folder))])
    left_by = version if version and re.fullmatch(r"[\w.+-]{1,64}", version) else "unknown"
    return folder / f"{left_by}-{datetime.fromtimestamp(at, timezone.utc):%Y%m%dT%H%M%S}Z.dump"


def prune(store: Store) -> None:
    """Remove all but the newest KEEP dumps."""
    for _, old in _dumps(paths.backups_dir() / store.name)[KEEP:]:
        with contextlib.suppress(OSError):
            old.unlink()


def _timeout_s() -> float:
    with contextlib.suppress(ValueError):
        if 0 < (told := float(os.environ.get("SLOPYMEM_BACKUP_TIMEOUT", ""))) < float("inf"):
            return told
    return TIMEOUT_S


def dump(store: Store, run=subprocess.run) -> Path:
    """Dump the store's database into a new file. Raises BackupFailed, leaving no partial file."""
    exe = _binary(store)
    folder, timeout, final = paths.backups_dir() / store.name, _timeout_s(), None
    # a name of its own: a launcher killed alone leaves its pg_dump writing while the next one starts another
    tmp = folder / f"{secrets.token_hex(8)}.part"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # a passfile by a relative name, beside it (libpq on Windows loses a non-ASCII path to it)
        conninfo, cwd = platform_ops.pg_tool_conninfo(store.server_env()["DATABASE_URL"])
        r = run([exe, "-Fc", "-f", str(tmp), "-d", conninfo], capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, **platform_ops.no_window_kwargs(), **({"cwd": cwd} if cwd else {}))
        if r.returncode != 0:
            lines = (r.stderr or "").strip().splitlines()
            raise BackupFailed(lines[0] if lines else f"pg_dump exited with code {r.returncode}")
        _sync(tmp)
        final = _new_name(folder, recorded(store))
        platform_ops.replace_durably(tmp, final)
    except subprocess.TimeoutExpired:
        raise BackupFailed(f"pg_dump did not finish within {timeout:g} s (SLOPYMEM_BACKUP_TIMEOUT=<seconds> gives it "
                           f"longer)") from None
    except OSError as e:
        if final is not None:                       # in place, but perhaps not on disk: one refused start, one file more
            with contextlib.suppress(OSError):
                final.unlink(missing_ok=True)
        raise BackupFailed(f"pg_dump could not run or its file could not be kept: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)
    return final
