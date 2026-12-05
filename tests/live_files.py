"""The user's own harness files no test may change; see the guard in conftest.py."""
import os

GUARDED = (".claude/CLAUDE.md", ".claude/settings.json", ".codex/config.toml", ".codex/AGENTS.md",
           ".pi/agent/mcp.json", ".local/bin/slopymem")


def snapshot(home: str, rels=GUARDED) -> dict:
    """What each guarded file is right now: its bytes, a symlink's target, or None when absent."""
    out = {}
    for rel in rels:
        p = os.path.join(home, rel)
        out[rel] = (("link", os.readlink(p)) if os.path.islink(p) else
                    (open(p, "rb").read() if os.path.isfile(p) else None))
    return out
