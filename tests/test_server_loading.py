"""A start looks before it acts: a server of the store that is still loading (it holds the store's lock, or is an older
one that takes none) is waited for; nothing is backed up, recorded or started beside it. Stand-ins for the server, so
neither Postgres nor the model is needed."""
import os
import subprocess
import sys
import threading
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
closed_s = float(os.environ.get("CLOSED_S", 0))   # asked to stop, it closes its port this long before it ends
if lock != "-":
    assert platform_ops.hold_for_life(Path(lock), hint.replace("PID", str(os.getpid())), 5)
print(os.getpid(), flush=True)
time.sleep(float(silent_s))
if then == "ends": sys.exit(0)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s): s.send_response(406); s.end_headers()
    def log_message(s, *a): pass
s = http.server.HTTPServer(("127.0.0.1", int(os.environ["AM_MCP_PORT"])), H)
if closed_s:
    import signal
    def stop(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
try:
    s.serve_forever()
except KeyboardInterrupt:
    s.server_close(); time.sleep(closed_s)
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
    for p in s.others:                             # our own children only
        p.kill(); p.wait(10); p.stdout.close()
    for p in s.starts:                             # also one that does not answer yet
        if isinstance(p, subprocess.Popen):
            p.kill(); p.wait(10)
    if server.probe(s.port):                       # Windows: the launcher started it as a task
        server.stop(s)


def _other(st, lock="", hint="PID 9.9.9", silent_s=120, then="ends", port=None, *more):
    """Another server of the store, one no launcher here started; returns the pid it knows itself by."""
    env = {**os.environ, **st.server_env(), **getattr(st, "env_more", {}), "AM_MCP_PORT": str(port or st.port)}
    p = subprocess.Popen([sys.executable, str(st.here / "stand_in.py"), str(lock or st.server_lock()), hint, str(silent_s),
                          then, *more], stdout=subprocess.PIPE, text=True, env=env)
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
    assert f"(pid {pid}) is still starting or ending after" in str(e.value) and "nothing was started beside it" in str(e.value)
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
    assert "still starting or ending" in str(e.value) and str(st.server_lock()) in str(e.value) and "(pid" not in str(e.value) and _untouched(st)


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
    assert str(st.server_lock()) in str(e.value) and "still starting or ending" not in str(e.value) and _untouched(st)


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


def test_a_store_that_is_gone_is_not_started_nor_made_again(st):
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


def test_a_record_that_is_empty_is_not_put_back_as_the_installed_version(st):
    """A damaged file: written back as it was it would name the installed version, and the next start back up nothing."""
    (st.path() / "code-version").write_text("")
    st.busy(1)
    server.ensure_up(st, deadline_s=30)
    assert len(_dumps(st)) == 2


def test_a_server_started_just_before_the_limit_is_looked_at_once(st):
    class Up:
        def poll(self): return None
    _other(st, lock="-", silent_s=0, then="serves")
    for _ in range(100):
        if server.probe(st.port): break
        time.sleep(0.05)
    assert server._comes_up(st, Up(), until=0, deadline_s=1) is True


def test_a_store_removed_just_before_its_start_lock_is_opened_is_said_to_be_gone(st, monkeypatch):
    def gone(*a, **k):
        raise FileNotFoundError(2, "No such file or directory", str(st.lock_file()))
    monkeypatch.setattr(platform_ops, "locked", gone)
    with pytest.raises(server.ServerNotUp, match="no longer exists"):
        server.ensure_up(st, deadline_s=5)


# --- stop ---

def _runs(p):
    return p.poll() is None


@pytest.mark.parametrize("older", [False, True])
def test_stop_ends_a_server_that_is_still_loading(st, older):
    _other(st, "-", "", 120, "ends", None, server.SERVER_MODULE) if older else _other(st)
    assert server.stop(st) is True
    st.others[0].wait(10)
    assert server.loading(st) == (False, None) and server.stop(st) is False


def test_stop_signals_nobody_for_a_pid_an_ended_server_left_in_the_lock(st):
    stranger = _other(st, lock="-", port=1)
    st.server_lock().write_text(f"\0{stranger} 9.9.9")
    assert server.stop(st) is False and _runs(st.others[0])


def test_stop_signals_nobody_when_the_holder_of_the_lock_cannot_be_told(st):
    stranger = _other(st, lock="-", port=1)
    _other(st, hint=f"{stranger} 9.9.9")
    t0 = time.monotonic()
    with pytest.raises(RuntimeError) as e:
        server.stop(st, wait_s=1)
    assert time.monotonic() - t0 < 10
    assert "the file names pid " in str(e.value)
    assert str(st.server_lock()) in str(e.value) and "cannot be told" in str(e.value) and "SETUP.md#servers" in str(e.value)
    assert _runs(st.others[0]) and _runs(st.others[1])


@pytest.mark.linux_only                            # Windows ends a server at once: there is nothing left to finish
@pytest.mark.parametrize("wait_s, told", [(10, None), (0.6, "still finishing")])
def test_stop_waits_until_the_server_has_ended_not_only_its_port(st, wait_s, told):
    st.env_more = {"CLOSED_S": "2"}
    pid = _other(st, silent_s=0, then="serves")
    for _ in range(100):
        if server.probe(st.port): break
        time.sleep(0.05)
    t0 = time.monotonic()
    if told:
        with pytest.raises(RuntimeError) as e:
            server.stop(st, wait_s=wait_s)
        assert f"pid {pid}" in str(e.value) and told in str(e.value) and "listening" not in str(e.value)
    else:
        assert server.stop(st, wait_s=wait_s) is True
        assert time.monotonic() - t0 >= 1.5 and platform_ops.lock_state(st.server_lock())[0] is False


def test_stop_does_not_end_the_server_another_session_starts_right_after(st, monkeypatch):
    first = _other(st)
    real, second = platform_ops.stop_process, []

    def ended_and_replaced(pid):
        real(pid); st.others[0].wait(10); second.append(_other(st))
    monkeypatch.setattr(platform_ops, "stop_process", ended_and_replaced)
    assert server.stop(st) is True
    assert first != second[0] and _runs(st.others[1])


def test_ending_an_older_server_while_it_loads_has_the_next_start_back_up(st):
    """It may have changed the data already, and the record names the installed version."""
    backups.mark(st)
    _other(st, "-", "", 120, "ends", None, server.SERVER_MODULE)
    assert server.stop(st) is True and backups.recorded(st) is None


def test_a_lock_file_that_cannot_be_read_is_an_error_of_stop(st):
    if os.name == "nt":
        st.server_lock().mkdir()
    else:
        st.server_lock().touch(); st.server_lock().chmod(0)
    with pytest.raises(RuntimeError, match="server.lock"):
        server.stop(st)


# --- remove, uninstall ---

class Databases:
    """In place of Postgres; `dropping` runs while a store's database is being dropped."""
    dropping = staticmethod(lambda: None)
    def __init__(self): self.dropped = []
    def database_exists(self, n): return n not in self.dropped
    def drop_database(self, n): self.dropping(); self.dropped.append(n)


@pytest.fixture
def pg(monkeypatch):
    from slopymemory import cli
    d = Databases()
    monkeypatch.setattr(cli, "postgres", lambda backend="system": d)
    return d


def _remove(monkeypatch, name="s"):
    import io
    from slopymemory import cli
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"y\n{name}\n"))
    return cli.main(["remove", name])


def test_remove_ends_a_loading_server_first(st, pg, monkeypatch):
    _other(st)
    pg.dropping = lambda: (st.others[0].wait(10), None)[1]          # raises when it still runs
    assert _remove(monkeypatch) == 0
    assert pg.dropped == ["s_db"] and not st.path().exists()


def test_a_start_that_waits_while_the_store_is_removed_starts_nothing_and_says_so(st, pg, monkeypatch):
    said = []

    def start():
        try: server.ensure_up(st, deadline_s=30)
        except Exception as e: said.append(e)
    waiter = threading.Thread(target=start)

    def dropping():
        waiter.start(); time.sleep(1)
        assert waiter.is_alive()                   # on the start lock
    pg.dropping = dropping
    assert _remove(monkeypatch) == 0
    waiter.join(30)
    assert [type(e) for e in said] == [server.ServerNotUp] and "no longer exists" in str(said[0])
    assert st.starts == [] and not st.path().exists()


def test_remove_waits_for_a_start_in_progress(st, pg, monkeypatch, capsys):
    with platform_ops.locked(st.lock_file()):
        t = threading.Thread(target=_remove, args=(monkeypatch,)); t.start()
        time.sleep(1)
        assert t.is_alive() and pg.dropped == [] and st.toml_file().exists()
    t.join(30)
    assert pg.dropped == ["s_db"] and not st.path().exists()
    assert "waiting for a start of store s" in capsys.readouterr().out


def test_remove_takes_an_adopted_stores_lock_file_and_nothing_else_there(st, pg, monkeypatch, tmp_path):
    adopted = tmp_path / "adopted"; adopted.mkdir()
    (adopted / "m3_buffer.jsonl").write_text("theirs"); (adopted / "server.lock").write_text("\0" + "1 0.0.1")
    st.env = {"AM_M3_BUFFER_PATH": str(adopted / "m3_buffer.jsonl")}; st.save()
    assert _remove(monkeypatch) == 0
    assert [f.name for f in adopted.iterdir()] == ["m3_buffer.jsonl"] and not st.path().exists()


# --- two homes, whose stores can have the same port ---

@pytest.fixture
def other_home(st, tmp_path, monkeypatch):
    """A store of the same name and port in another home, one of its servers running."""
    from types import SimpleNamespace
    home = os.environ["SLOPYMEM_HOME"]
    monkeypatch.setenv("SLOPYMEM_HOME", str(tmp_path / "other home"))        # a space: read from a process's environment
    b = Store(name="s", dialect="coding", port=st.port, database="s_db", postgres="system"); b.save()
    seen = SimpleNamespace(here=st.here, others=st.others, port=b.port, env=b.server_env(), lock=b.server_lock())
    seen.server_env = lambda: seen.env
    monkeypatch.setenv("SLOPYMEM_HOME", home)
    return seen


@pytest.mark.parametrize("lock", [True, False])
def test_another_homes_loading_server_on_the_same_port_is_not_ours(st, other_home, lock):
    _other(other_home, other_home.lock if lock else "-", "PID 9.9.9", 120, "ends", None, server.SERVER_MODULE)
    assert server.loading(st) == (False, None) and server.stop(st) is False and _runs(st.others[0])


def test_another_homes_server_on_our_port_is_not_ended(st, other_home):
    _other(other_home, other_home.lock, "PID 9.9.9", 0, "serves", None, server.SERVER_MODULE)
    for _ in range(100):
        if server.probe(st.port): break
        time.sleep(0.05)
    with pytest.raises(server.NotOurs, match="not this store's"):
        server.stop(st)
    assert _runs(st.others[0])


def _others_answers(st, other_home):
    """The other home's server is up on the port, and serves its own store."""
    pid = _other(other_home, other_home.lock, "PID 9.9.9", 0, "serves", None, server.SERVER_MODULE)
    for _ in range(100):
        if server.probe(st.port): break
        time.sleep(0.05)
    return pid


def _refused(st, other_home, pid, starts=0):
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(st, deadline_s=20)
    said = str(e.value)
    assert f"pid {pid}" in said and "not this store's server" in said and str(other_home.lock.parent) in said
    assert "slopymem doctor" in said and "another port" in said and "SETUP.md#servers" in said
    assert len(st.starts) == starts and _runs(st.others[0])


@pytest.mark.parametrize("looks", [0, 2])
def test_a_start_does_not_take_another_homes_server_on_the_port_for_its_own(st, other_home, monkeypatch, looks):
    """Its memories would be read and written in the other home's store. Also when it answers only at a later look."""
    pid = _others_answers(st, other_home)
    probe, left = server.probe, [None] * looks
    monkeypatch.setattr(server, "probe", lambda port, *a: probe(port, *a) if not left else bool(left.pop()))
    _refused(st, other_home, pid)
    assert backups.recorded(st) == "0.0.1"


def test_nor_when_it_takes_the_port_while_our_own_server_loads(st, other_home, monkeypatch):
    def spawn(store):
        st.starts.append(1); st.pid = _others_answers(st, other_home)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.PIPE)
        st.others.append(p)
        return p
    monkeypatch.setattr(server, "spawn_detached", spawn)
    with pytest.raises(server.ServerNotUp, match="not this store's server"):
        server.ensure_up(st, deadline_s=20)
    assert len(st.starts) == 1


@pytest.mark.parametrize("owner", ["unknown", "no ss", "unreadable"])
def test_an_answer_whose_process_cannot_be_told_is_taken_for_ours_and_said(st, other_home, monkeypatch, owner):
    _others_answers(st, other_home)
    if owner == "unreadable":
        monkeypatch.setattr(platform_ops, "cmdline", lambda pid: "(unreadable: no access)")
    else:
        def look(port):
            if owner == "no ss": raise RuntimeError("ss not found")
        monkeypatch.setattr(server, "pid_on_port", look)
    server.ensure_up(st)
    said = [l for l in st.log_file().read_text().splitlines() if "cannot be told" in l]
    assert not st.starts and len(said) == 1 and str(st.port) in said[0]


def test_a_server_that_ends_while_it_is_looked_at_is_not_called_anothers(st, monkeypatch):
    seen = []
    monkeypatch.setattr(server, "pid_on_port", lambda port: 4242)

    def once(what, value):
        return lambda pid: value if not (what in seen or seen.append(what)) else "(unreadable: it has ended)"
    monkeypatch.setattr(platform_ops, "cmdline", once("command", f"python -m {server.SERVER_MODULE} "))
    monkeypatch.setattr(platform_ops, "environ", once("environment", f"AM_MCP_PORT={st.port} "))
    monkeypatch.setattr(platform_ops, "env_vars", lambda pid: None)
    assert server.port_holder(st) == (4242, True)


def test_the_doctor_names_another_homes_server_on_the_port(st, other_home):
    from slopymemory import checks
    pid = _others_answers(st, other_home)
    got = checks.by_id("servers").run()
    assert not got.ok and f"pid {pid}" in got.detail and "not this store's server" in got.detail


@pytest.mark.parametrize("buffer", ["m3_buffer.jsonl", None])
def test_a_relative_buffer_path_is_read_as_the_server_reads_it(st, monkeypatch, buffer):
    """Against the folder the process runs in; without one that can be read, or without the path, it is not known to be ours."""
    p = subprocess.Popen([sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(60)"], cwd=st.path(), stdout=subprocess.PIPE,
                         env={**{k: v for k, v in os.environ.items() if k != "AM_M3_BUFFER_PATH"}, "AM_MCP_PORT": str(st.port),
                              **({"AM_M3_BUFFER_PATH": buffer} if buffer else {})})
    st.others.append(p)
    pid = int(p.stdout.readline())                 # its own, as a server writes it in the lock: on Windows `p` is the venv's launcher, in another folder
    assert server._is_this_stores(pid, st) is (buffer is not None)
    monkeypatch.setattr(platform_ops, "working_folder", lambda pid: None)
    assert server._is_this_stores(pid, st) is False


# --- remove and update, continued ---

def test_remove_of_a_store_that_went_during_the_questions_says_so(st, pg, monkeypatch, capsys):
    import shutil
    from slopymemory import cli
    monkeypatch.setattr(cli, "confirm", lambda *a: bool(sys.stdin.readline()) and not shutil.rmtree(st.path()))
    assert _remove(monkeypatch) == 1
    assert "no store named s any more" in capsys.readouterr().err and pg.dropped == [] and not st.path().exists()


def test_remove_names_a_start_lock_it_cannot_use(st, pg, monkeypatch, capsys):
    st.lock_file().unlink(missing_ok=True); st.lock_file().mkdir()
    assert _remove(monkeypatch) == 1
    assert str(st.lock_file()) in capsys.readouterr().err and pg.dropped == [] and st.toml_file().exists()


def test_a_store_made_anew_while_the_old_one_is_removed_is_kept(st, pg, monkeypatch):
    from slopymemory import cli
    real = cli._no_start

    import contextlib
    @contextlib.contextmanager
    def then_init(s):
        with real(s):
            yield
        st.save()                                  # another terminal: `init` with the same name
    monkeypatch.setattr(cli, "_no_start", then_init)
    assert _remove(monkeypatch) == 0
    assert st.toml_file().exists()


def test_an_update_restarts_a_store_that_is_still_loading_too(st):
    from slopymemory import cli
    assert cli.running_stores() == []
    _other(st)
    assert [s.name for s in cli.running_stores()] == ["s"]
