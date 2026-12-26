"""`slopymem session-notice`: what a harness's session-start hook prints. In a folder with no store, the user is told
in one line and the agent gets the no-store notice — once per folder, so a folder the user leaves without memory is
not nagged about. The last automatic update's result is told once, in any folder (a store, home, `/`), to both.

It never raises and starts nothing: a hook that failed or hung would cost every session in every folder. It writes
only `<home>/noticed` (one folder per line, and only when the home exists) and the update result's told mark."""
import json
import os
from pathlib import Path

from . import paths, updates
from .provision import refuse_unsuitable_dir
from .registry import Registry
from .usage_rules import no_store_notice


def _folder(stdin_text: str) -> Path | None:
    """The session's folder from the hook's JSON (`cwd`), else the current folder. None when `cwd` is a string that is
    not an absolute path of a folder that exists: nothing is said about a store there."""
    try:
        cwd = json.loads(stdin_text).get("cwd")
    except (ValueError, AttributeError):
        cwd = None
    if isinstance(cwd, str) and cwd:
        p = Path(cwd)
        return p.resolve() if p.is_absolute() and p.is_dir() else None
    return Path(os.getcwd()).resolve()


def _no_store(folder: Path) -> bool:
    """True once per folder that has no store and could hold one (then recorded as told)."""
    try:
        reg = Registry.load()
        if reg.resolve(folder) is not None:
            return False
        refuse_unsuitable_dir(folder, reg)               # home, `/`, an ancestor of a linked folder: never a store
        seen_file = paths.home() / "noticed"
        if seen_file.exists() and str(folder) in seen_file.read_text(encoding="utf-8").splitlines():
            return False
        if paths.home().is_dir():
            with open(seen_file, "a", encoding="utf-8", newline="\n") as f:
                f.write(f"{folder}\n")
    except Exception:                                     # refused (home, `/`, an ancestor), a broken registry, an unreadable file: say nothing
        return False
    return True


def output(stdin_text: str) -> str:
    """The hook's stdout: one JSON object, or "" when there is nothing to say."""
    try:
        folder = _folder(stdin_text)
    except Exception:
        return ""
    try:
        update = updates.untold("user")
        told = updates.untold("agent") if update else None    # told here, so the first tool reply does not repeat it
    except Exception:
        update = told = None
    no_store = folder is not None and _no_store(folder)
    user = [update] if update else []
    agent = [told] if told else []
    if no_store:
        user.append(f"slopymemory: no memory store for {folder} — nothing is saved here. "
                    "Ask Claude to set one up, or ignore this folder.")
        agent.append(no_store_notice(folder))
    if not user:
        return ""
    out = {"systemMessage": " ".join(user)}
    if agent:                                             # an agent already told in a tool reply gets nothing new
        out["hookSpecificOutput"] = {"hookEventName": "SessionStart", "additionalContext": "\n\n".join(agent)}
    return json.dumps(out)
