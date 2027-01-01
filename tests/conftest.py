import os, socket, http.server, subprocess, threading
import pytest


_REAL_RUN = subprocess.run                     # read at import, before any test patches it
REAL_HOME = os.path.expanduser("~")          # read at import, before any test points HOME somewhere else
from live_files import snapshot                 # tests/live_files.py: shared with test_live_guard.py
from portable import WINDOWS, fake_program


@pytest.fixture(autouse=True)
def _real_harness_files_untouched():
    """Live data is not a test bench: a test that reaches the user's own harness files (an uninstall that ran
    against the real harnesses once removed the slopymemory line from the real CLAUDE.md) fails by name."""
    before = snapshot(REAL_HOME)
    yield
    changed = [rel for rel, v in snapshot(REAL_HOME).items() if v != before[rel]]
    assert not changed, f"this test changed the real {', '.join('~/' + c for c in changed)} — isolate HOME/KNOWN"


@pytest.fixture(autouse=True)
def _home_means_userprofile(monkeypatch):
    """Windows takes the home folder from USERPROFILE, not HOME: a test that moves HOME moves both."""
    if not WINDOWS:
        return
    real = monkeypatch.setenv

    def setenv(name, value, prepend=None):
        real(name, value, prepend)
        if name == "HOME":
            real("USERPROFILE", value)
    monkeypatch.setattr(monkeypatch, "setenv", setenv)


@pytest.fixture(autouse=True)
def _no_real_codex(monkeypatch):
    """No test may shell out to a real `codex` binary, even one installed on the machine running
    these tests — every test starts as if Codex were not on PATH; a test that needs it present
    patches this back to True itself."""
    monkeypatch.setattr("slopymemory.harness_memory._codex_available", lambda: False)


@pytest.fixture(autouse=True)
def _no_real_claude_version(monkeypatch):
    """No test may ask a real `claude` for its version (on Windows register and the doctor do); the tests of that
    check put `version_note` back with a fake `claude` on PATH."""
    from slopymemory.harnesses import claude_code
    monkeypatch.setattr(claude_code.HARNESS, "version_note", None, raising=False)


@pytest.fixture(autouse=True)
def _fakes_get_their_variables(monkeypatch):
    """On Windows a store server started through its Scheduled Task gets a named part of the environment: the fake
    servers' own variables are asked for here (inherited by the launcher subprocesses the tests start)."""
    if WINDOWS:
        monkeypatch.setenv("SLOPYMEM_SERVER_ENV", "FAKE_MCP_ANSWER,FAKE_MCP_FILES,FAKE_MCP_MEMORY,FAKE_MCP_ONCE,"
                           "FAKE_MCP_RETRIEVE,FAKE_MCP_STRUCTURED,STUB_DIR")


@pytest.fixture
def tmp_home(tmp_path, monkeypatch):
    """A throwaway home. On Windows the Scheduled Tasks a test's starts made for it are deleted after the test, so a
    run leaves none behind in the machine's Task Scheduler."""
    monkeypatch.setenv("SLOPYMEM_HOME", str(tmp_path / "home"))
    yield tmp_path / "home"
    # Before the test's own patches are undone: a fake `subprocess.run` (some fail the test when anything runs) or
    # IS_WINDOWS off means no real start made a task, so nothing is asked.
    from slopymemory import platform_ops
    if WINDOWS and platform_ops.IS_WINDOWS and platform_ops.subprocess.run is _REAL_RUN:
        try:
            platform_ops.remove_tasks(tmp_path / "home")
        except OSError:
            pass


@pytest.fixture
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fake_http_server():
    """Anything that answers HTTP on a port — enough for the probe."""
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(406); self.end_headers()
        def log_message(self, *a): pass
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = http.server.HTTPServer(("127.0.0.1", port), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    yield port
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def broken_pg_tools(tmp_path, monkeypatch):
    """psql/createdb/dropdb on PATH that fail at once with 'FATAL: boom' on stderr — the shape of a
    Postgres that is down, a role without rights, or a missing database."""
    bin_dir = tmp_path / "fakebin"; bin_dir.mkdir()
    for tool in ("psql", "createdb", "dropdb"):
        fake_program(bin_dir, tool, "echo 'FATAL: boom' >&2\nexit 1", "echo FATAL: boom 1>&2\nexit /b 1")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return bin_dir


@pytest.fixture
def fake_pg_dump(tmp_path, monkeypatch):
    """A `pg_dump` first on PATH that writes a stub file to its -f argument: tests that start a store without a
    real database (and the launcher subprocesses they spawn, which inherit PATH) still pass the backup step."""
    bin_dir = tmp_path / "fake_pg_bin"
    bin_dir.mkdir()
    exe = fake_program(bin_dir, "pg_dump", 'while [ $# -gt 0 ]; do [ "$1" = "-f" ] && out="$2"; shift; done\necho stub > "$out"',
                       ':next\nif "%~1"=="" goto done\nif "%~1"=="-f" set "out=%~2"\nshift\ngoto next\n:done\necho stub> "%out%"')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SLOPYMEM_PG_ROOT", str(tmp_path / "no_pg_root"))      # the machine's own majors must not win over the stub
    return exe
