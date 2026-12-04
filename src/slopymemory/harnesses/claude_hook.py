"""The session-start hook slopymemory adds to Claude Code's settings.json: one SessionStart handler running
`slopymem session-notice`, so a session in a folder without a store tells the user so directly, not only through the
agent. Ours is found by its command (ending in `slopymem session-notice`), never by position; every other key and
hook is left as it was, and a file that does not parse is refused, never overwritten."""
import json
import os
from pathlib import Path

SUFFIX = "slopymem session-notice"
EVENT = "SessionStart"
MATCHER = "startup"                 # a new session; resume/clear/compact would repeat what the folder already heard


def command(slopymem: str) -> str:
    return f"{slopymem} session-notice"


def _load(f: Path) -> dict:
    """The settings as a dict ({} for a missing or empty file); OSError naming the file when it does not parse."""
    try:
        text = f.read_text()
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
    return isinstance(group, dict) and any(isinstance(h, dict) and str(h.get("command", "")).endswith(SUFFIX)
                                           for h in group.get("hooks", []) or [])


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
    return {"matcher": MATCHER, "hooks": [{"type": "command", "command": cmd}]}


def _write(f: Path, data: dict) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".slopymem-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, f)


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
    _write(f, data)
    return True
