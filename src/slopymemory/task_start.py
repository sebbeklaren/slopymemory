"""What the per-user Scheduled Task runs on Windows (`pythonw.exe -m slopymemory.task_start <request>`): it starts one
program — a store server, or `pg_ctl start` — as a child of the Task Scheduler instead of the session's job, and
tells the starting side what became of it. See `platform_ops.popen_outside_session`.

The request (JSON) names the program, its environment, folder and output files, the port that says it is ready (or
none), how long to watch it and where to write the result. The request holds environment values, so it is read
and deleted first; a request already gone (the starting side gave up waiting and started the program itself) means
nothing is started. The result is written when the program has started, and again when it is done: it exited (its
code), its port answered, or the watch ran out — whichever comes first. The program is started with
`popen_detached`, so it leaves this starter (and any job the Task Scheduler holds it in, where breakaway is allowed).

Under pythonw there is no stdout or stderr: nothing is printed; what went wrong goes into the result."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import platform_ops
from .server import probe


def _write(path: Path, data: dict) -> None:
    """Replace the result whole. Windows refuses to replace a file that is open (the starting side reads it ten
    times a second), so a refusal is tried again for up to 2 s."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    for _ in range(100):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.02)
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    request_file = Path(argv[0])
    try:
        request = json.loads(request_file.read_text(encoding="utf-8"))
        request_file.unlink()
    except (OSError, ValueError):
        return 1
    result = Path(request["result"])
    nonce = request["nonce"]
    if note := request.get("note"):              # before the program starts: it may open that log itself
        platform_ops.note_start(Path(note[0]), note[1])
    try:
        with platform_ops.open_append(request["stdout"]) as out:
            err = platform_ops.open_append(request["stderr"]) if request.get("stderr") else None
            try:
                process = platform_ops.popen_detached(
                    request["args"], env=request.get("env"), cwd=request.get("cwd"), stdin=subprocess.DEVNULL, stdout=out,
                    stderr=err if err is not None else subprocess.STDOUT)
            finally:
                if err is not None:
                    err.close()
    except Exception as e:                       # a program that is not there, a folder that is not: said, not raised
        _write(result, {"nonce": nonce, "pid": None, "returncode": None, "done": True, "error": f"{request['args'][0]}: {type(e).__name__}: {e}"})
        return 1
    _write(result, {"nonce": nonce, "pid": process.pid, "returncode": None, "done": False})
    port, deadline = request.get("ready_port"), time.monotonic() + float(request.get("wait_s") or 0)
    while time.monotonic() < deadline:
        if (code := process.poll()) is not None:
            _write(result, {"nonce": nonce, "pid": process.pid, "returncode": code, "done": True})
            return 0
        if port and probe(port):                # over HTTP, as the starting side asks: another program may hold the port
            _write(result, {"nonce": nonce, "pid": process.pid, "returncode": None, "done": True, "ready": True})
            return 0
        time.sleep(0.1)
    _write(result, {"nonce": nonce, "pid": process.pid, "returncode": process.poll(), "done": True, "watched_out": True})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
