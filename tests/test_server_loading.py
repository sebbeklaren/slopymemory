"""A start looks before it acts: a server of the store that is still loading (it holds the store's lock, or is an older
one that takes none) is waited for; nothing is backed up, recorded or started beside it. Stand-ins for the server, so
neither Postgres nor the model is needed."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slopymemory import backups, paths, platform_ops, server, updates
from slopymemory.store import Store

STAND_IN = r'''
import http.server, os, sys, time
from pathlib import Path
from slopymemory import platform_ops
lock, hint, silent_s, then = sys.argv[1:5]        # what follows is only there to be read in the command line
if lock != "-":
    assert platform_ops.hold_for_life(Path(lock), hint.replace("PID", str(os.getpid())), 5)
print(os.getpid(), flush=True)
time.sleep(float(silent_s))
if then == "ends": sys.exit(0)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s): s.send_response(406); s.end_headers()
    def log_message(s, *a): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["AM_MCP_PORT"])), H).serve_forever()
'''
# What the launcher starts: exits as a server that found the store taken does, `busy` times; then it serves.
STARTED = r'''
import os, sys, time
from pathlib import Path
left = Path(__file__).with_name("busy")
n = int(left.read_text())
if n:
    left.write_text(str(n - 1)); time.sleep(0.3); sys.exit(75)
sys.argv = [sys.argv[0], "-", "", "0", "serves"]
exec(Path(__file__).with_name("stand_in.py").read_text())
'''


@pytest.fixture
def st(tmp_home, free_port, fake_pg_dump, monkeypatch):
    s = Store(name="s", dialect="coding", port=free_port, database="s_db", postgres="system"); s.save()
    s.here, s.starts, s.others = tmp_home, [], []
    (tmp_home / "stand_in.py").write_text(STAND_IN); (tmp_home / "started.py").write_text(STARTED)
    s.busy = lambda n: (tmp_home / "busy").write_text(str(n)); s.busy(0)
    monkeypatch.setattr(server, "server_command", lambda _: [sys.executable, str(tmp_home / "started.py")])
    spawn = server.spawn_detached
    monkeypatch.setattr(server, "spawn_detached", lambda x: (s.starts.append(p := spawn(x)), p)[1])
    backups.mark(s, "0.0.1")                       # the next start is an update: a backup and a new record
    yield s
    if server.probe(s.port):
        server.stop(s)
    for p in s.others:                             # our own children only
        p.kill(); p.wait(10); p.stdout.close()


def _other(st, lock="", hint="PID 9.9.9", silent_s=120, then="ends", port=None, *more):
    """Another server of the store, one no launcher here started; returns the pid it knows itself by."""
    p = subprocess.Popen([sys.executable, str(st.here / "stand_in.py"), str(lock or st.server_lock()), hint, str(silent_s),
                          then, *more], stdout=subprocess.PIPE, text=True,
                         env={**os.environ, "AM_MCP_PORT": str(port or st.port)})
    st.others.append(p)
    return int(p.stdout.readline())


def _dumps(st):
    return sorted(f.name.split("-")[0] for f in (paths.backups_dir() / st.name).glob("*.dump"))


def _untouched(st):
    return st.starts == [] and _dumps(st) == [] and backups.recorded(st) == "0.0.1"


def test_a_loading_server_is_waited_for_and_named_when_it_does_not_come_up(st):
    pid = _other(st)
    t0 = time.monotonic()
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(st, deadline_s=1.5)
    assert 1.5 <= time.monotonic() - t0 < 10
    assert f"(pid {pid}) is still starting after" in str(e.value) and "nothing was started beside it" in str(e.value)
    assert "SETUP.md#servers" in str(e.value) and _untouched(st)


def test_a_loading_server_that_comes_up_is_the_one_used(st):
    _other(st, silent_s=1, then="serves")
    server.ensure_up(st, deadline_s=30)
    assert server.probe(st.port) and _untouched(st)


def test_a_start_right_after_a_stop_waits_for_the_old_server_to_be_gone_and_starts_one(st):
    """A stopped server closes its port before it has ended; until then it holds the lock."""
    _other(st, silent_s=1.5)
    t0 = time.monotonic()
    server.ensure_up(st, deadline_s=30)
    assert time.monotonic() - t0 >= 1
    assert len(st.starts) == 1 and server.probe(st.port) and _dumps(st) == ["0.0.1"]


@pytest.mark.parametrize("hint", ["", "nonsense", "STRANGER 9.9.9", "99999999 9.9.9"])
def test_a_held_lock_means_wait_also_when_its_text_names_no_server_of_this_store(st, hint):
    stranger = _other(st, lock="-", port=1)        # a pid the text may still name: reused by another program
    _other(st, hint=hint.replace("STRANGER", str(stranger)))
    assert server.loading(st) == (True, None)
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(st, deadline_s=1)
    assert "still starting" in str(e.value) and str(st.server_lock()) in str(e.value) and "(pid" not in str(e.value) and _untouched(st)


def test_an_older_server_that_takes_no_lock_is_seen_while_it_loads(st):
    pid = _other(st, "-", "", 120, "ends", None, server.SERVER_MODULE)
    assert server.loading(st) == (True, pid)
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(st, deadline_s=1)
    assert f"(pid {pid})" in str(e.value) and _untouched(st)


def test_another_stores_loading_server_is_not_ours(st):
    _other(st, "-", "", 120, "ends", 1, server.SERVER_MODULE)
    assert server.loading(st) == (False, None)
    server.ensure_up(st, deadline_s=30)
    assert len(st.starts) == 1 and server.probe(st.port)


def test_a_process_list_that_cannot_be_read_is_said_in_the_log_and_the_start_goes_on(st, monkeypatch):
    monkeypatch.setattr(platform_ops, "pids_like", lambda needle: None)
    server.ensure_up(st, deadline_s=30)
    assert len(st.starts) == 1
    assert "an older server that is still starting would not be seen" in st.log_file().read_text()


def test_a_lock_file_that_cannot_be_read_is_an_error_with_its_name_and_starts_nothing(st):
    if os.name == "nt":
        st.server_lock().mkdir()
    else:
        st.server_lock().touch(); st.server_lock().chmod(0)
    t0 = time.monotonic()
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(st, deadline_s=30)
    assert time.monotonic() - t0 < 10
    assert str(st.server_lock()) in str(e.value) and "still starting" not in str(e.value) and _untouched(st)


def test_a_server_that_found_the_store_taken_leaves_the_record_as_it_was(st, monkeypatch):
    """It touched nothing, so what the record said before that start is still true."""
    version = updates.installed()
    st.busy(1)
    spawn = server.spawn_detached

    def another_takes_it_first(s):                 # between the look and the start
        monkeypatch.setattr(server, "spawn_detached", spawn)
        p = spawn(s); _other(st, silent_s=3, then="serves")
        return p

    monkeypatch.setattr(server, "spawn_detached", another_takes_it_first)
    server.ensure_up(st, deadline_s=30)
    assert len(st.starts) == 1 and server.probe(st.port)
    assert backups.recorded(st) == "0.0.1" != version and _dumps(st) == ["0.0.1"]      # the dump made is kept


@pytest.mark.parametrize("before", ["installed", None])
def test_a_start_without_a_change_of_version_that_found_the_store_taken_costs_no_backup(st, before):
    backups.forget(st)
    if before:
        backups.mark(st)
    st.busy(1)
    server.ensure_up(st, deadline_s=30)
    assert len(st.starts) == 2 and backups.recorded(st) == updates.installed()
    assert len(_dumps(st)) == (0 if before else 2)      # unknown stays unknown: each start of it backs up


def test_servers_that_go_on_finding_the_store_taken_do_not_go_on_for_ever(st):
    backups.mark(st)
    st.busy(10_000)
    t0 = time.monotonic()
    with pytest.raises(server.ServerNotUp):
        server.ensure_up(st, deadline_s=3)
    assert time.monotonic() - t0 < 20 and len(st.starts) > 1


def test_the_launcher_and_the_server_mean_the_same_code():
    from agent_memory.mcp.server import EXIT_STORE_BUSY
    assert server.EXIT_STORE_BUSY == EXIT_STORE_BUSY == 75


def test_a_store_removed_while_a_start_waited_is_not_started_nor_made_again(st):
    st.toml_file().unlink(); (st.path() / "code-version").unlink(); st.path().rmdir()
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(st, deadline_s=5)
    assert "no longer exists" in str(e.value) and st.starts == [] and not st.path().exists()


@pytest.mark.parametrize("home, buffer", [("absolute", None), ("relative", None), ("absolute", "state/m3_buffer.jsonl"),
                                          ("absolute", "ELSEWHERE/m3_buffer.jsonl")])
def test_the_launcher_looks_at_the_file_the_server_locks(tmp_path, monkeypatch, home, buffer):
    """The server runs in the store's folder, the launcher anywhere."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SLOPYMEM_HOME", "home" if home == "relative" else str(tmp_path / "home"))
    env = {"AM_M3_BUFFER_PATH": buffer.replace("ELSEWHERE", str(tmp_path / "adopted"))} if buffer else {}
    s = Store(name="s", dialect="coding", port=1, database="s_db", postgres="system", env=env); s.save()
    told = subprocess.run([sys.executable, "-c", "from agent_memory import durability as d; print(d.server_lock().absolute())"],
                          env={**os.environ, **s.server_env()}, cwd=s.path(), capture_output=True, text=True, check=True)
    assert s.server_lock().absolute() == Path(told.stdout.strip())
