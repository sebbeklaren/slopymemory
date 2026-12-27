"""The session-start hook slopymemory adds to Claude Code's settings.json: one SessionStart handler running
`slopymem session-notice`, so a session in a folder without a store tells the user so directly, not only through the
agent. Ours is found by its command (ending in `slopymem session-notice`), never by position; every other key and
hook is left as it was, and a file that does not parse is refused, never overwritten."""
import json
import stat
from pathlib import Path

from .. import paths, platform_ops

SUFFIX = "slopymem session-notice"
EVENT = "SessionStart"
MATCHER = "startup"                 # a new session; resume/clear/compact would repeat what the folder already heard


def command(slopymem: str) -> str:
    """The hook's command as one string. Windows: the path quoted (it may hold a space)."""
    return f'"{slopymem}" session-notice' if platform_ops.IS_WINDOWS else f"{slopymem} session-notice"


def _load(f: Path) -> dict:
    """The settings as a dict ({} for a missing or empty file); OSError naming the file when it does not parse."""
    try:
        text = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise OSError(f"{f} does not parse as JSON ({e}); left as it is") from e
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict) \
            or not isinstance(data.get("hooks", {}).get(EVENT, []), list):
        raise OSError(f"{f} is not shaped as Claude Code settings; left as it is")
    return data


def _ours(group) -> bool:
    handlers = group.get("hooks") if isinstance(group, dict) else None
    return isinstance(handlers, list) and any(isinstance(h, dict) and _our_handler(h) for h in handlers)


def _our_handler(h: dict) -> bool:
    command, program = str(h.get("command", "")), platform_ops.exe("slopymem")
    if command.endswith((SUFFIX, f"{program} session-notice")):
        return True
    if not platform_ops.IS_WINDOWS:
        return False
    return (command.endswith(f'{program}" session-notice')
            or (command.endswith(program) and h.get("args") == ["session-notice"]))


def state(f: Path, cmd: str) -> str:
    """present | stale (ours, with another command path) | absent | unreadable"""
    try:
        groups = _load(f).get("hooks", {}).get(EVENT, [])
    except OSError:
        return "unreadable"
    mine = [g for g in groups if _ours(g)]
    if not mine:
        return "absent"
    return "present" if mine == [_entry(cmd)] else "stale"


def _entry(cmd: str) -> dict:
    """The group written for `command()`'s string. Windows: Claude Code's exec form (`args`; 2.1.139 and later), which
    spawns the program itself, with no shell. A command string there goes to Git Bash, or to PowerShell without it —
    and PowerShell does not run a line that begins with a quoted path."""
    handler = {"type": "command", "command": cmd}
    if platform_ops.IS_WINDOWS and cmd.startswith('"') and cmd.endswith('" session-notice'):
        handler = {"type": "command", "command": cmd[1:-len('" session-notice')], "args": ["session-notice"]}
    return {"matcher": MATCHER, "hooks": [handler]}


def _write(f: Path, data: dict) -> None:
    """Through a symlink (a dotfiles-managed settings.json stays a link) and keeping the file's exact mode."""
    target = f.resolve() if f.is_symlink() else f
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    paths.write_atomic_with_mode(target, json.dumps(data, indent=2) + "\n", mode)


def ensure(f: Path, cmd: str) -> bool:
    """Add our hook (or bring its command up to date). True when the file was written; OSError when it cannot be read."""
    data = _load(f)
    if state(f, cmd) == "present":
        return False
    hooks = data.setdefault("hooks", {})
    hooks[EVENT] = [g for g in hooks.get(EVENT, []) if not _ours(g)] + [_entry(cmd)]
    _write(f, data)
    return True


def remove(f: Path) -> bool:
    """Take our hook out, dropping a SessionStart list (and a hooks table) it leaves empty. True when written;
    False when there was nothing of ours, the file is missing, or it does not parse (then it is left alone)."""
    try:
        data = _load(f)
    except OSError:
        return False
    groups = data.get("hooks", {}).get(EVENT, [])
    kept = [g for g in groups if not _ours(g)]
    if len(kept) == len(groups):
        return False
    if kept:
        data["hooks"][EVENT] = kept
    else:
        del data["hooks"][EVENT]
        if not data["hooks"]:
            del data["hooks"]
    if not data and not f.is_symlink():          # nothing else in it: Claude Code reads a missing file the same way
        f.unlink()
        return True
    _write(f, data)
    return True
