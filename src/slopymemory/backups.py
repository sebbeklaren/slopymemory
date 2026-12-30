"""A backup of a store's database before its server first runs newer code: a schema change in an update must
never be the only copy of the data. `<state>/code-version` records the version that last started the store
(written before its server runs, whether or not it then comes up); when it is absent or older than the installed one,
`pg_dump` writes `<home>/backups/<store>/<old-version>.dump` first."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from . import paths, platform_ops, updates
from .store import Store

KEEP = 2
PG_ROOT = Path("/usr/lib/postgresql")      # Debian layout: one folder per installed major


class BackupFailed(RuntimeError):
    """No dump was made; the message is the reason, one line."""


def _file(store: Store) -> Path:
    return store.path() / "code-version"


def recorded(store: Store) -> str | None:
    try:
        return _file(store).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def needed(store: Store) -> bool:
    """True when the store has not started on this version yet: no record, an unreadable one, or an older one."""
    old = recorded(store)
    if old is None:
        return True
    old_v, new_v = updates.parse(old), updates.parse(updates.installed())
    return old_v is None or new_v is None or old_v < new_v


def mark(store: Store) -> None:
    paths.write_atomic(_file(store), updates.installed() + "\n")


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


def dump(store: Store, run=subprocess.run) -> Path:
    """Dump the store's database; keep the newest KEEP dumps. Raises BackupFailed, leaving no partial file."""
    exe = _binary(store)
    folder = paths.home() / "backups" / store.name
    final = folder / f"{recorded(store) or 'unknown'}.dump"
    tmp = final.with_name(final.name + ".part")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # a passfile by a relative name, beside it (libpq on Windows loses a non-ASCII path to it)
        conninfo, cwd = platform_ops.pg_tool_conninfo(store.server_env()["DATABASE_URL"])
        r = run([exe, "-Fc", "-f", str(tmp), "-d", conninfo], capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=600, **platform_ops.no_window_kwargs(), **({"cwd": cwd} if cwd else {}))
        if r.returncode != 0:
            lines = (r.stderr or "").strip().splitlines()
            raise BackupFailed(lines[0] if lines else f"pg_dump exited with code {r.returncode}")
        tmp.replace(final)
    except subprocess.TimeoutExpired:
        raise BackupFailed("pg_dump did not finish within 600 s") from None
    except OSError as e:
        raise BackupFailed(f"pg_dump could not run: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)
    for old in sorted(folder.glob("*.dump"), key=lambda f: f.stat().st_mtime, reverse=True)[KEEP:]:
        old.unlink(missing_ok=True)
    return final
