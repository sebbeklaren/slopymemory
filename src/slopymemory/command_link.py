"""`slopymem` on PATH without touching a shell rc file: a symlink `<bin>/slopymem` to the venv's own command, where
`<bin>` is `$XDG_BIN_HOME`, else `~/.local/bin` — the folder uv itself installs into, usually on PATH already.

Ours is a symlink whose target is a slopymemory venv's `slopymem` (`…/venv`, then its program folder); anything else
named `slopymem` there is someone else's and is never replaced or removed. Standard library only: `install.sh --plan` reads it on a bare interpreter."""
import os
from pathlib import Path

from . import platform_ops

NAME = "slopymem"


def bin_dir() -> Path:
    d = os.environ.get("XDG_BIN_HOME")
    return Path(d) if d else Path.home() / ".local" / "bin"


def _ours(link: Path) -> bool:
    """A symlink to some slopymemory venv's command (this one or an older one), followed or dangling."""
    if not link.is_symlink():
        return False
    t = Path(os.readlink(link))
    venv = t.parent.parent
    return venv.name == "venv" and t == platform_ops.venv_bin(venv) / platform_ops.exe(NAME)


def state(bin: Path, target: Path) -> str:
    """present | stale (ours, to another venv) | absent | foreign (a slopymem that is not ours) | blocked (bin is not a folder)"""
    if bin.exists() and not bin.is_dir():
        return "blocked"
    link = bin / NAME
    if not link.exists() and not link.is_symlink():
        return "absent"
    if not _ours(link):
        return "foreign"
    return "present" if Path(os.readlink(link)) == Path(target) else "stale"


def ensure(bin: Path, target: Path) -> bool:
    """Make the link (or point ours at this venv). True when changed; OSError naming why when it cannot."""
    s = state(bin, target)
    if s == "present":
        return False
    if s == "blocked":
        raise OSError(f"{bin} is not a folder")
    if s == "foreign":
        raise OSError(f"{bin / NAME} is there and is not slopymemory's; left as it is")
    bin.mkdir(parents=True, exist_ok=True)
    tmp = bin / f".{NAME}.slopymem-tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    os.replace(tmp, bin / NAME)                   # atomic: a stale link is swapped, never briefly missing
    return True


def remove(bin: Path, target: Path) -> bool:
    """Remove the link only when it points at THIS venv's command. True when removed."""
    if state(bin, target) != "present":
        return False
    (bin / NAME).unlink()
    return True


def on_path(bin: Path, path_env: str) -> bool:
    try:
        want = bin.resolve()
    except OSError:
        return False
    for entry in filter(None, path_env.split(os.pathsep)):
        try:
            if Path(entry).resolve() == want:
                return True
        except OSError:
            continue
    return False
