"""What a test needs to say differently on Linux and Windows."""
import os
import stat

import pytest

WINDOWS = os.name == "nt"


def mode_is(path, mode: int) -> bool:
    """The file has exactly this mode. Always true on Windows, which has no POSIX file modes: there the test's other
    assertions (content, no temp file left, the link kept) are what is checked."""
    return WINDOWS or stat.S_IMODE(os.stat(path).st_mode) == mode


def fake_program(folder, name: str, sh: str, cmd: str):
    """A program a test puts on PATH: a shell script, or on Windows a `.cmd` file (found through PATHEXT)."""
    f = folder / (f"{name}.cmd" if WINDOWS else name)
    f.write_text(f"@echo off\n{cmd}\n" if WINDOWS else f"#!/bin/sh\n{sh}\n", encoding="utf-8")
    f.chmod(0o755)
    return f


def task_gap(reason: str):
    """A gap on Windows that a later task of the plan closes; strict, so that task has to take the mark away."""
    return pytest.mark.xfail(WINDOWS, reason=reason, strict=True)


def assert_outlives_the_session(running: bool, log) -> None:
    """A store server must outlive the session that started it, on every system. On Windows the MCP SDK's client
    ended it with the session although its start accepted the job breakaway (measured in CI): there it is now
    started by a per-user Scheduled Task (platform_ops.popen_outside_session), and a server gone is a regression.
    The failure carries the end of its `log`, which says how it was started (the task, or the direct start the task
    fell back to, and why)."""
    if running:
        return
    text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else "(no log)"
    raise AssertionError(f"the server did not outlive the session; its log ends: {text[-2000:]}")
