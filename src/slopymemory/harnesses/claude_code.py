import json, os, re, shutil, subprocess
from pathlib import Path
from . import Harness, SERVER_NAME, entry_named
from .. import platform_ops


def config_dir() -> Path:
    """Where Claude Code keeps CLAUDE.md and settings.json: $CLAUDE_CONFIG_DIR when set, else ~/.claude."""
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(d) if d else Path.home() / ".claude"        # taken literally, as Claude Code takes it (no ~ expansion)


def _cfg() -> Path:
    """The MCP table's file, where Claude Code reads it: a legacy `.config.json` in its config directory wins when it
    exists; else $CLAUDE_CONFIG_DIR/.claude.json when the variable is set, else ~/.claude.json."""
    legacy = config_dir() / ".config.json"
    if legacy.exists():
        return legacy
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(d) / ".claude.json" if d else Path.home() / ".claude.json"


def _registered_as(launcher: str) -> str | None:
    return entry_named(_cfg(), json.loads, "mcpServers", launcher)


def _registered(launcher: str) -> bool:
    return _registered_as(launcher) is not None


HOOK_SINCE = (2, 1, 139)          # exec form (`args`) in a hook, which is how the hook is written on Windows


def version_note() -> tuple[bool, str] | None:
    """(warn, text) when the session-start hook may not work with the `claude` found here, else None. Windows only.
    An older Claude Code ignores the hook's `args` and reports a failed hook at every session start. A version that
    cannot be read is noted, never taken for old."""
    if not platform_ops.IS_WINDOWS:
        return None
    since = ".".join(map(str, HOOK_SINCE))
    try:
        out = subprocess.run([platform_ops.on_path("claude"), "--version"], capture_output=True, encoding="utf-8",
                             errors="replace", timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    found = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", out or "")
    if not found:
        return False, f"Claude Code version unknown (`claude --version` gave none); the session-start hook needs {since} or later"
    if tuple(map(int, found.groups())) >= HOOK_SINCE:
        return None
    return True, (f"Claude Code {'.'.join(found.groups())} is older than {since}, which the session-start hook needs: "
                  "every session start reports a failed hook — update Claude Code: claude update")


HARNESS = Harness(
    id="claude-code", name="Claude Code",
    detect=lambda: shutil.which("claude") is not None,
    registered=_registered,
    register_cmd=lambda launcher: [platform_ops.on_path("claude"), "mcp", "add", "--scope", "user", "--transport", "stdio", SERVER_NAME, "--", launcher],
    registered_as=_registered_as,
    unregister_cmd=lambda name: [platform_ops.on_path("claude"), "mcp", "remove", "--scope", "user", name],
    config_hint="~/.claude.json ($CLAUDE_CONFIG_DIR/.claude.json when set; a legacy .config.json in the config directory wins when it exists) → top-level mcpServers.slopymemory = {\"type\":\"stdio\",\"command\":\"<launcher>\"}",
    instructions_file=lambda: config_dir() / "CLAUDE.md",
    session_hook=lambda: config_dir() / "settings.json",
    version_note=version_note,
)
