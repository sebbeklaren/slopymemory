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


def assert_outlives_the_session(running: bool, message: str) -> None:
    """A store server must outlive the session that started it. Under the MCP SDK's Windows client it does not: the
    client ends its job object's members, the server among them, although its start accepted the job breakaway.
    Whether a real harness does the same is measured later in the plan (a Scheduled Task starts the servers if so).
    Call it last: on Windows a failure here reports the test as xfailed, the assertions before it having passed."""
    if WINDOWS and not running:
        pytest.xfail(f"the MCP SDK client's job object ends the store server with the session: {message}")
    assert running, message
