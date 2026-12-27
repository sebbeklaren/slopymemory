"""`slopymem` on PATH without touching a shell rc file or a PATH setting: a command file `<bin>/slopymem` for the
venv's own command (a symlink; on Windows the shim `slopymem.cmd`), where `<bin>` is `$XDG_BIN_HOME`, else
`~/.local/bin` — the folder uv itself installs into, usually on PATH already.

Ours is one whose target is a slopymemory venv's `slopymem` (`…/venv`, then its program folder); anything else there
under that name is someone else's and is never replaced or removed. Standard library only: `install.sh --plan` reads it
on a bare interpreter."""
import os
from pathlib import Path

from . import platform_ops

NAME = "slopymem"


def bin_dir() -> Path:
    d = os.environ.get("XDG_BIN_HOME")
    return Path(d) if d else Path.home() / ".local" / "bin"


def link(bin: Path) -> Path:
    """The command file in `bin`."""
    return bin / platform_ops.command_file(NAME)


def points_to(link: Path) -> Path | None:
    return platform_ops.link_target(link)


def _ours(link: Path) -> bool:
    """A command file for some slopymemory venv's command (this one or an older one), there or gone."""
    t = points_to(link)
    if t is None:
        return False
    venv = t.parent.parent
    return venv.name == "venv" and t == platform_ops.venv_program(venv, NAME)


def state(bin: Path, target: Path) -> str:
    """present | stale (ours, to another venv) | absent | foreign (a slopymem that is not ours) | blocked (bin is not a folder)"""
    if bin.exists() and not bin.is_dir():
        return "blocked"
    f = link(bin)
    if not f.exists() and not f.is_symlink():
        return "absent"
    if not _ours(f):
        return "foreign"
    return "present" if platform_ops.links_to(f, target) else "stale"


def ensure(bin: Path, target: Path) -> bool:
    """Make the command file (or point ours at this venv). True when changed; OSError naming why when it cannot."""
    s = state(bin, target)
    if s == "present":
        return False
    if s == "blocked":
        raise OSError(f"{bin} is not a folder")
    if s == "foreign":
        raise OSError(f"{link(bin)} is there and is not slopymemory's; left as it is")
    bin.mkdir(parents=True, exist_ok=True)
    platform_ops.write_link(link(bin), target)       # atomic: a stale one is swapped, never briefly missing
    return True


def remove(bin: Path, target: Path) -> bool:
    """Remove the command file only when it is for THIS venv's command. True when removed."""
    if state(bin, target) != "present":
        return False
    link(bin).unlink()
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
