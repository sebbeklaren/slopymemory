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
    """A store server must outlive the session that started it. Under the MCP SDK's Windows client it does not,
    likely because the client's job object ends it although its start accepted the job breakaway. Whether a real
    harness does the same is measured later in the plan (a Scheduled Task starts the servers if so).
    Call it last: on Windows a server gone without a word in its `log` reports the test as xfailed, the assertions
    before it having passed; a server that crashed fails it."""
    if running:
        return
    message = "the server did not outlive the session"
    text = log.read_text(encoding="utf-8", errors="replace")
    crashed = any(sign in text for sign in ("Traceback (most recent call last)", "Fatal Python error",
                                            "Windows fatal exception"))
    if WINDOWS and not crashed:
        pytest.xfail(message)
    raise AssertionError(f"{message}; its log ends: {text[-2000:]}")
