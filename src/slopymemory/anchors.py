"""The launcher's half of file anchors. It runs in the project on the user's machine, so it can fingerprint the files
an agent names; the store server never reads the disk. Only the sha256 leaves this module, never a byte of a file."""
import copy
import hashlib
from collections.abc import Iterator
from pathlib import Path

from agent_memory.spaces.file_refs import clean_path

TOOLS = ("memory_save", "memory_retrieve")
_CHUNK = 1 << 20
MAX_BYTES = 32 << 20       # the bounds of one answer's check, so a retrieve stays quick: a larger file is not hashed,
MAX_PATHS = 64             # nor is any anchor past the first this many distinct paths


class Unreadable(Exception):
    """A save names a file the launcher cannot read under the project root."""


def _file_in(root: Path, rel) -> Path | None:
    """`rel` resolved, or None when it is not a regular file inside `root` — a symlink that leads out of the project
    counts as outside."""
    if not isinstance(rel, str) or not rel.strip() or rel.startswith("/"):
        return None
    root = root.resolve()
    try:
        p = (root / rel).resolve(strict=True)
        return p if p.is_relative_to(root) and p.is_file() else None
    except (OSError, RuntimeError, ValueError):       # ValueError: a NUL byte in the path
        return None


def sha256_of(root: Path, rel: str) -> str | None:
    """The file's sha256, or None when `rel` is not a regular readable file inside `root`."""
    p = _file_in(root, rel)
    if p is None:
        return None
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            while chunk := f.read(_CHUNK):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _refs(node) -> Iterator[dict]:
    """The anchors of a memory in a retrieve answer, and of the memories nested in it."""
    if not isinstance(node, dict):
        return
    if isinstance(files := node.get("files"), list):
        yield from (f for f in files if isinstance(f, dict))
    for key in ("related", "superseded_by", "candidates"):
        inner = node.get(key)
        for n in inner if isinstance(inner, list) else (inner,):
            yield from _refs(n)


def _too_large(root: Path, rel: str, max_bytes: int) -> bool:
    p = _file_in(root, rel)
    try:
        return p is not None and p.stat().st_size > max_bytes
    except OSError:
        return False                    # sha256_of cannot read it either


def mark(payload: dict, root: Path, *, max_bytes: int = MAX_BYTES, max_paths: int = MAX_PATHS) -> dict:
    """A copy of a retrieve answer in which every anchor the server left unmarked says `stale` (true or false) or
    `missing`, as the files under `root` are now. An anchor over a bound stays unmarked: not checked. An answer that
    is not `status: ok`, and anything in it that is not an anchor, comes back as it was."""
    if not isinstance(payload, dict) or payload.get("status") != "ok" or not isinstance(payload.get("results"), list):
        return payload
    out = copy.deepcopy(payload)
    now: dict[str, dict] = {}           # path -> {"sha256": as it is now}; no sha256 key = not checked
    for memory in out["results"]:
        for ref in _refs(memory):
            path, saved = ref.get("path"), ref.get("sha256")
            if "stale" in ref or "missing" in ref or not isinstance(path, str) or not isinstance(saved, str):
                continue
            if path not in now:
                if len(now) >= max_paths:
                    continue
                now[path] = {} if _too_large(root, path, max_bytes) else {"sha256": sha256_of(root, path)}
            if "sha256" not in now[path]:
                continue
            if (h := now[path]["sha256"]) is None:
                ref["missing"] = True
            else:
                ref["stale"] = h != saved
    return out


def needs(tool: str, arguments: dict) -> bool:
    return tool in TOOLS and isinstance(arguments.get("files"), list) and bool(arguments["files"])


def fill(tool: str, arguments: dict, root: Path) -> dict:
    """A copy of `arguments` in which every `files` entry without a sha256 key has one. An entry with a sha256 (a hash
    or null) and a malformed entry pass unchanged, for the server to judge. The path is cleaned the way the store
    cleans it, so the hash belongs to the file the store will name. On a save an unreadable file raises Unreadable
    naming it; on a retrieve it is sent as null — the file is gone."""
    out = []
    for e in arguments["files"]:
        if isinstance(e, dict) and "sha256" not in e and (path := clean_path(e.get("path"))) is not None:
            h = sha256_of(root, path)
            if h is None and tool == "memory_save":
                raise Unreadable(f"cannot anchor {path!r}: not a readable file under the project root")
            e = {**e, "path": path, "sha256": h}
        out.append(e)
    return {**arguments, "files": out}


def server_takes_files(tools) -> bool:
    """Whether the store server's tools accept `files` — a server from before anchors would drop them silently."""
    found = {t.name: t for t in tools}
    return all(n in found and "files" in ((found[n].input_schema or {}).get("properties") or {}) for n in TOOLS)
