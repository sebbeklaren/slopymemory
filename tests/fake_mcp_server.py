import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from mcp.server.mcpserver import Context, MCPServer

# FAKE_MCP_ONCE=<marker path>: the first start runs normally and leaves the marker; every later start
# exits at once with code 3 — the shape of a store server whose database has gone away between runs.
if marker := os.environ.get("FAKE_MCP_ONCE"):
    if Path(marker).exists():
        print("FATAL: no such database")
        sys.exit(3)
    Path(marker).touch()

mcp = MCPServer("fake-memory")


@mcp.tool()
def memory_ping(text: str) -> str:
    """Echo, prefixed — proves a call went through the bridge."""
    return f"pong:{text}"


@mcp.tool()
def memory_slow(seconds: float) -> str:
    """Answers after `seconds` — a call still in flight when the server goes away."""
    time.sleep(seconds)
    return "slow:done"


@mcp.tool()
def memory_session(ctx: Context) -> str:
    """Names the server process and the MCP session this call arrived on — two calls that name the same
    session went through one connection; a changed name is a reconnect."""
    return f"{os.getpid()}:{(ctx.headers or {}).get('mcp-session-id') or id(ctx.session)}"


# FAKE_MCP_MEMORY=1: a canned store for the end-to-end client (scripts/e2e_stdio.py) — the shapes the real store's
# tools answer with, and nothing behind them: `buffered` with a count until the twelfth save, `saved` from then on;
# a retrieve says `warming up` before the twelfth save and afterwards returns the saved texts, in save order.
# FAKE_MCP_RETRIEVE=warming keeps the retrieve at `warming up` regardless — the shape the client must refuse.
WARM_AT = 12
_saved: list[str] = []

if os.environ.get("FAKE_MCP_MEMORY"):
    @mcp.tool()
    def memory_save(text: str, scope: str | None = None, thread: str | None = None,
                    save_concepts: list | None = None) -> dict:
        """Canned: buffered until the twelfth save, then saved."""
        _saved.append(text)
        n = len(_saved)
        if n < WARM_AT:
            return {"status": "buffered", "warming": True, "count": n, "need": WARM_AT}
        return {"status": "saved", "memory_id": f"m{n}", "warmed": n == WARM_AT}

    @mcp.tool()
    def memory_retrieve(query: str, k: int = 5, query_concepts: list | None = None) -> dict:
        """Canned: warming up before the twelfth save; then the saved texts in save order."""
        if len(_saved) < WARM_AT or os.environ.get("FAKE_MCP_RETRIEVE") == "warming":
            return {"status": "warming up", "results": []}
        return {"status": "ok", "results": [{"memory_id": f"m{i}", "score": round(1 / i, 3), "text": t}
                                            for i, t in enumerate(_saved[:k], start=1)]}


# FAKE_MCP_FILES=new: memory_save / memory_retrieve take `files` and echo it back — what the launcher sent. =old: the
# same save without a `files` parameter, the shape of a store server from before file anchors.
if (_files := os.environ.get("FAKE_MCP_FILES")) == "new":
    @mcp.tool()
    def memory_save(text: str, files: list | None = None) -> dict:
        """Echo of the files the launcher forwarded."""
        return {"files": files}

    @mcp.tool()
    def memory_retrieve(query: str, files: list | None = None) -> dict:
        """Echo of the files the launcher forwarded."""
        return {"files": files}
elif _files == "old":
    @mcp.tool()
    def memory_save(text: str) -> dict:
        """A pre-anchor save."""
        return {"status": "saved"}

# FAKE_MCP_ANSWER=<file>: memory_retrieve answers with that file's JSON, as a store answers with anchored memories —
# text only, as the real server does; FAKE_MCP_STRUCTURED=1 adds the same answer as structuredContent.
if answer := os.environ.get("FAKE_MCP_ANSWER"):
    @mcp.tool()
    def memory_save(text: str, files: list | None = None) -> dict:
        """Canned beside the retrieve: a server that takes `files` takes them on both tools."""
        return {"status": "saved"}

    def memory_retrieve(query: str, files: list | None = None):
        """Canned: the answer in the file."""
        return json.loads(Path(answer).read_text(encoding="utf-8"))

    memory_retrieve.__annotations__["return"] = dict[str, Any] if os.environ.get("FAKE_MCP_STRUCTURED") else dict
    mcp.tool()(memory_retrieve)


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="127.0.0.1", port=int(os.environ["AM_MCP_PORT"]))
