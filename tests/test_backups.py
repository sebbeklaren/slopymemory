import errno, re, shlex, subprocess, sys, os, threading, time
from pathlib import Path
import pytest
from slopymemory import backups, paths, platform_ops, server, updates
from slopymemory.registry import Registry
from slopymemory.store import Store
from portable import fake_program


def _store(tmp_home, free_port, name="s"):
    st = Store(name=name, dialect="coding", port=free_port, database=f"{name}_db", postgres="system")
    st.save()
    return st


class FakeRun:
    def __init__(self, code=0, err=""):
        self.calls, self.code, self.err = [], code, err

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.code == 0:
            Path(cmd[cmd.index("-f") + 1]).write_text("dump")
        return subprocess.CompletedProcess(cmd, self.code, "", self.err)


@pytest.fixture
def pg_dump_on_path(fake_pg_dump):
    return fake_pg_dump


def _up_script(tmp_home, stall="never"):
    """A server that answers at once; while the file `stall` exists it holds its port and answers nothing."""
    f = tmp_home / "up.py"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("import os,time,http.server\n"
                 "class H(http.server.BaseHTTPRequestHandler):\n"
                 "    def do_GET(s):\n"
                 f"        while os.path.exists({str(stall)!r}): time.sleep(0.05)\n"
                 "        s.send_response(406); s.end_headers()\n"
                 "    def log_message(s,*a): pass\n"
                 "class S(http.server.HTTPServer):\n"
                 "    allow_reuse_address = os.name != 'nt'\n"          # there it lets a second server take a port in use
                 "S(('127.0.0.1', int(os.environ['AM_MCP_PORT'])), H).serve_forever()\n")
    return f


def test_dump_runs_pg_dump_to_a_file_named_by_the_old_version(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    (st.path() / "code-version").write_text("0.6.7\n")
    run = FakeRun()
    out = backups.dump(st, run=run)
    assert out.parent == tmp_home / "backups" / "s" and out.read_text() == "dump"
    assert re.fullmatch(r"0\.6\.7-\d{8}T\d{6}Z\.dump", out.name)
    cmd, kw = run.calls[0]
    assert cmd[1:2] == ["-Fc"] and cmd[-2:] == ["-d", "postgresql:///s_db"] and kw["timeout"] == 600
    assert list(out.parent.iterdir()) == [out]                       # no .part left


def test_dump_without_a_record_is_named_unknown(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    assert backups.dump(st, run=FakeRun()).name.startswith("unknown-")
    (st.path() / "code-version").write_text("../no file name\n")
    assert backups.dump(st, run=FakeRun()).name.startswith("unknown-")


def test_dump_failure_names_the_first_stderr_line_and_leaves_no_file(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    with pytest.raises(backups.BackupFailed, match="no such database"):
        backups.dump(st, run=FakeRun(1, "pg_dump: no such database\nmore"))
    assert list((tmp_home / "backups" / "s").iterdir()) == []


def test_dump_without_pg_dump_on_path_fails_named(tmp_home, free_port, monkeypatch):
    st = _store(tmp_home, free_port)
    monkeypatch.setenv("PATH", str(tmp_home))
    monkeypatch.setenv("SLOPYMEM_PG_ROOT", str(tmp_home / "none"))
    with pytest.raises(backups.BackupFailed, match="pg_dump not found on PATH"):
        backups.dump(st, run=FakeRun())


def test_embedded_store_uses_the_wheels_pg_dump_or_says_it_is_missing(tmp_home, free_port, monkeypatch):
    from slopymemory import embedded_pg
    st = Store(name="e", dialect="coding", port=free_port, database="e_memory", postgres="embedded"); st.save()
    run = FakeRun()
    monkeypatch.setattr(embedded_pg, "BIN", tmp_home / "wheelbin")
    backups.dump(st, run=run)
    assert run.calls[0][0][0] == str(tmp_home / "wheelbin" / platform_ops.exe("pg_dump"))
    monkeypatch.setattr(embedded_pg, "BIN", None)
    with pytest.raises(backups.BackupFailed, match="embedded Postgres binaries are not installed"):
        backups.dump(st, run=run)


def test_first_start_dumps_then_marks_and_the_second_start_does_not_dump(tmp_home, free_port, monkeypatch):
    st = _store(tmp_home, free_port)
    monkeypatch.setattr(server, "server_command", lambda s: [sys.executable, str(_up_script(tmp_home))])
    dumps = []
    monkeypatch.setattr(backups, "dump", lambda s: dumps.append(s.name))
    try:
        server.ensure_up(st, deadline_s=15)
        assert dumps == ["s"] and backups.recorded(st) == updates.installed()
        server.stop(st)
        server.ensure_up(st, deadline_s=15)
        assert dumps == ["s"]
    finally:
        server.stop(st)


def test_a_version_bump_dumps_named_by_the_old_version(tmp_home, free_port, monkeypatch, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    monkeypatch.setattr(server, "server_command", lambda s: [sys.executable, str(_up_script(tmp_home))])
    real = updates.installed()
    try:
        server.ensure_up(st, deadline_s=15)
        server.stop(st)
        monkeypatch.setattr(updates, "installed", lambda: "99.0.0")
        server.ensure_up(st, deadline_s=15)
        names = sorted(p.name.rsplit("-", 1)[0] for p in (tmp_home / "backups" / "s").iterdir())
        assert names == sorted(["unknown", real])
        assert (st.path() / "code-version").read_text().strip() == "99.0.0"
    finally:
        server.stop(st)


def test_a_failed_backup_refuses_the_start_with_the_reason_and_marks_nothing(tmp_home, free_port, monkeypatch):
    st = _store(tmp_home, free_port)
    monkeypatch.setenv("PATH", str(tmp_home))
    monkeypatch.setenv("SLOPYMEM_PG_ROOT", str(tmp_home / "none"))
    spawned = []
    monkeypatch.setattr(server, "spawn_detached", lambda s: spawned.append(s))
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(st, deadline_s=2)
    assert "pg_dump not found on PATH" in str(e.value) and f"not started on {updates.installed()} " in str(e.value)
    assert "SETUP.md#update" in str(e.value)
    assert spawned == [] and not (st.path() / "code-version").exists()


def test_a_server_already_up_is_not_dumped(tmp_home, free_port, fake_http_server, monkeypatch):
    st = Store(name="u", dialect="coding", port=fake_http_server, database="u_db", postgres="system"); st.save()
    monkeypatch.setattr(server, "_owns", lambda pid, store, *read: True)       # the fake runs in this process
    monkeypatch.setattr(backups, "dump", lambda s: pytest.fail("dumped a running store"))
    server.ensure_up(st)


def _pg_tree(root, majors):
    for m in majors:
        exe = root / m / "bin" / platform_ops.exe("pg_dump")
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)


def test_a_system_store_prefers_the_highest_installed_major_pg_dump(tmp_home, free_port, tmp_path, monkeypatch):
    st = _store(tmp_home, free_port)
    _pg_tree(tmp_path / "pg", ["16", "18", "9"])
    monkeypatch.setenv("SLOPYMEM_PG_ROOT", str(tmp_path / "pg"))
    run = FakeRun()
    backups.dump(st, run=run)
    assert run.calls[0][0][0] == str(tmp_path / "pg" / "18" / "bin" / platform_ops.exe("pg_dump"))


def test_a_system_store_falls_back_to_path_without_an_installed_major(tmp_home, free_port, tmp_path, fake_pg_dump, monkeypatch):
    st = _store(tmp_home, free_port)
    (tmp_path / "pg").mkdir()
    monkeypatch.setenv("SLOPYMEM_PG_ROOT", str(tmp_path / "pg"))
    run = FakeRun()
    backups.dump(st, run=run)
    assert os.path.normcase(run.calls[0][0][0]) == os.path.normcase(fake_pg_dump)   # which() upper-cases .CMD


def test_a_folder_that_is_not_a_major_number_is_ignored(tmp_home, free_port, tmp_path, fake_pg_dump, monkeypatch):
    st = _store(tmp_home, free_port)
    _pg_tree(tmp_path / "pg", ["notanumber"])
    monkeypatch.setenv("SLOPYMEM_PG_ROOT", str(tmp_path / "pg"))
    run = FakeRun()
    backups.dump(st, run=run)
    assert os.path.normcase(run.calls[0][0][0]) == os.path.normcase(fake_pg_dump)   # which() upper-cases .CMD


@pytest.mark.parametrize("tcp", [False, True])
def test_an_adopted_dsn_with_its_own_passfile_reaches_pg_dump_as_it_is(tmp_home, free_port, pg_dump_on_path, monkeypatch, tcp):
    """Only the embedded cluster's own DSN on TCP is rewritten for pg_dump; an adopted store's is libpq's to read."""
    monkeypatch.setattr(platform_ops, "PG_OVER_TCP", tcp)
    dsn = f"host=127.0.0.1 port=5433 passfile='{tmp_home}/elsewhere/.pgpass' user=app dbname=app"
    st = Store(name="s", dialect="coding", port=free_port, database="s_db", postgres="system", env={"DATABASE_URL": dsn})
    st.save()
    run = FakeRun()
    backups.dump(st, run=run)
    cmd, kw = run.calls[0]
    assert cmd[-2:] == ["-d", dsn] and "cwd" not in kw


@pytest.fixture
def migrating(tmp_home, free_port, tmp_path, monkeypatch):
    """A store last started on 0.0.1 whose database is one file: pg_dump copies it, and the new version's server changes
    it to what `writes` holds before it answers, as a schema change does. While `crash` exists the server exits there;
    else it answers `wait` (two) seconds later, and holds its port without an answer while `stall` exists.
    A server started with `wait` "held" goes on loading until the file `hold` is gone."""
    data, crash, bin_dir = tmp_path / "database", tmp_path / "crash", tmp_path / "copying_pg_bin"
    wait, stall, hold = tmp_path / "wait", tmp_path / "stall", tmp_path / "hold"; wait.write_text("2")
    data.write_text("pre-update")
    writes = tmp_path / "writes"; writes.write_text("changed by the new version")
    bin_dir.mkdir()
    fake_program(bin_dir, "pg_dump",
                 f'while [ $# -gt 0 ]; do [ "$1" = "-f" ] && out="$2"; shift; done\ncp "{data}" "$out"',
                 f':next\nif "%~1"=="" goto done\nif "%~1"=="-f" set "out=%~2"\nshift\ngoto next\n:done\ncopy /y "{data}" "%out%" >nul')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SLOPYMEM_PG_ROOT", str(tmp_path / "no_pg_root"))
    st = _store(tmp_home, free_port)
    st.path().mkdir(parents=True, exist_ok=True)
    (st.path() / "code-version").write_text("0.0.1\n")
    up = _up_script(tmp_home, stall)
    up.write_text(f"import os, sys, time\nwait = open({str(wait)!r}).read()\nopen({str(data)!r}, 'w').write(open({str(writes)!r}).read())\n"
                  f"if os.path.exists({str(crash)!r}): sys.exit(3)\n"
                  f"while wait == 'held' and os.path.exists({str(hold)!r}): time.sleep(0.05)\n"
                  f"time.sleep(0 if wait == 'held' else float(wait))\n" + up.read_text())
    cmd = [sys.executable, str(up)]
    monkeypatch.setattr(server, "server_command", lambda s: cmd)
    st.cmd, st.data, st.crash, st.writes, st.wait, st.stall, st.hold, st.started = (
        cmd, data, crash, writes, wait, stall, hold, [])
    spawn = server.spawn_detached
    monkeypatch.setattr(server, "spawn_detached", lambda s: (st.started.append(p := spawn(s)), p)[1])
    yield st
    stall.unlink(missing_ok=True); hold.unlink(missing_ok=True)
    _until(lambda: server.probe(st.port) or all(_ended(p) for p in st.started))
    server.stop(st)


def _dumps(st) -> list[tuple[str, str]]:
    """(version the data was left by, the data), oldest first."""
    return [(re.split(r"-\d{8}T|\.dump$", f.name)[0], f.read_text()) for f in sorted(
        (paths.home() / "backups" / st.name).glob("*.dump"), key=lambda f: f.name.rsplit("-", 1)[-1])]


def _start(st, monkeypatch, version, writes, dies=False, deadline_s=30, wait=2):
    """One start on `version`, whose server changes the data to `writes`. True when it answered in time."""
    st.writes.write_text(writes); st.wait.write_text(str(wait))
    st.crash.touch() if dies else st.crash.unlink(missing_ok=True)
    monkeypatch.setattr(updates, "installed", lambda: version)
    try:
        server.ensure_up(st, deadline_s=deadline_s)
        return True
    except server.ServerNotUp:
        return False


def _ended(p) -> bool:
    """Not `poll()`: the Scheduled Task's starter stops watching once the port answers, and no exit code follows."""
    try:
        p.wait(0)
        return True
    except subprocess.TimeoutExpired:
        return False


def _until(what, seconds=40):
    t0 = time.monotonic()
    while not what():
        assert time.monotonic() - t0 < seconds
        time.sleep(0.02)


def test_a_launcher_killed_before_the_new_server_answers_does_not_cost_the_pre_update_backup(migrating, tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    r = Registry.load(); r.link(repo, "s"); r.save()
    env = {**os.environ, "SLOPYMEM_CWD": str(repo), "SLOPYMEM_SERVER_CMD": shlex.join(migrating.cmd)}
    launcher = subprocess.Popen([sys.executable, "-m", "slopymemory.launcher"], stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        _until(lambda: migrating.data.read_text() == "changed by the new version")
    finally:
        launcher.kill()                                  # SIGKILL; on Windows TerminateProcess
        launcher.wait(); launcher.stdin.close()
    assert _dumps(migrating) == [("0.0.1", "pre-update")]
    _until(lambda: server.probe(migrating.port))         # the server outlives the launcher and comes up
    server.ensure_up(migrating)                          # the next session finds it up
    server.stop(migrating)
    server.ensure_up(migrating, deadline_s=30)           # the next real start
    assert _dumps(migrating) == [("0.0.1", "pre-update")]


def test_starting_again_after_the_new_server_died_does_not_cost_the_pre_update_backup(migrating):
    migrating.crash.touch()
    with pytest.raises(server.ServerNotUp, match="exited with code 3"):
        server.ensure_up(migrating, deadline_s=30)
    assert _dumps(migrating) == [("0.0.1", "pre-update")]
    migrating.crash.unlink()
    server.ensure_up(migrating, deadline_s=30)
    assert _dumps(migrating) == [("0.0.1", "pre-update")]


def test_what_cut_short_dumps_left_is_removed_at_the_next_start_also_without_a_dump(tmp_home, free_port, pg_dump_on_path):
    """Under the start lock no dump of anyone else's can still be finished: its launcher is gone."""
    st = _store(tmp_home, free_port)
    folder = tmp_home / "backups" / "s"; folder.mkdir(parents=True)
    for _ in range(2):                                            # the first makes a dump, the second has no need to
        (folder / "abcd.part").touch()
        backups.before_start(st)
        assert [f.suffix for f in folder.iterdir()] == [".dump"]


def test_the_dump_and_then_the_record_are_on_disk_before_the_server_starts(tmp_home, free_port, monkeypatch, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    events, fsync, replace = [], os.fsync, platform_ops.replace_durably
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append(("synced", os.fstat(fd).st_ino)), fsync(fd))[1])

    def durable(tmp, path):
        events.append(("renamed", tmp.stat().st_ino, path.name))
        replace(tmp, path)

    def spawn(s):
        events.append(("spawned",))
        raise RuntimeError("far enough")

    monkeypatch.setattr(platform_ops, "replace_durably", durable)
    monkeypatch.setattr(server, "spawn_detached", spawn)
    with pytest.raises(RuntimeError, match="far enough"):
        server.ensure_up(st)
    renamed = [e for e in events if e[0] == "renamed"]
    assert [e[2] for e in renamed] == [renamed[0][2], "code-version"] and renamed[0][2].startswith("unknown-") and events[-1] == ("spawned",)
    for e in renamed:
        assert ("synced", e[1]) in events[:events.index(e)]


def test_a_rollback_that_dies_and_the_step_forward_keep_the_pre_update_data(migrating, monkeypatch):
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2"); server.stop(migrating)
    assert not _start(migrating, monkeypatch, "0.0.1", "changed by 0.0.1", dies=True)
    assert _start(migrating, monkeypatch, "0.0.2", "changed again")
    assert _dumps(migrating) == [("0.0.1", "pre-update"), ("0.0.2", "changed by 0.0.2"), ("0.0.1", "changed by 0.0.1")]


def test_data_made_after_a_rollback_whose_start_was_cut_short_is_backed_up_before_the_next_update(migrating, monkeypatch):
    """The update never came up; the rollback's server answers only after its launcher gave up, and is then used."""
    assert not _start(migrating, monkeypatch, "0.0.2", "pre-update", dies=True)
    assert not _start(migrating, monkeypatch, "0.0.1", "weeks of 0.0.1 data", deadline_s=0.5)
    _until(lambda: server.probe(migrating.port))
    server.ensure_up(migrating); server.stop(migrating)
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2")
    assert _dumps(migrating)[-1] == ("0.0.1", "weeks of 0.0.1 data") and ("0.0.1", "pre-update") in _dumps(migrating)


def test_a_rollback_that_works_and_the_step_forward_keep_both_states(migrating, monkeypatch):
    for version, writes in (("0.0.2", "changed by 0.0.2"), ("0.0.1", "weeks of 0.0.1 data"), ("0.0.2", "changed again")):
        assert _start(migrating, monkeypatch, version, writes); server.stop(migrating)
    assert _dumps(migrating) == [("0.0.1", "pre-update"), ("0.0.2", "changed by 0.0.2"), ("0.0.1", "weeks of 0.0.1 data")]


def _dump_at(st, when, monkeypatch):
    monkeypatch.setattr(backups.time, "time", lambda: when)
    return backups.dump(st, run=FakeRun())


def test_the_three_newest_dumps_are_kept_by_the_time_in_the_name(tmp_home, free_port, pg_dump_on_path, monkeypatch):
    st = _store(tmp_home, free_port)
    folder = tmp_home / "backups" / "s"; folder.mkdir(parents=True)
    old = folder / "0.0.1.dump"; old.write_text("old name"); os.utime(old, (1.7e9, 1.7e9))       # no time in it: its mtime
    made = [_dump_at(st, 1.8e9 + i, monkeypatch) for i in range(2)]
    for i, f in enumerate(made):
        os.utime(f, (1000 - i, 1000 - i))                                        # copied about: the name decides
    backups.prune(st)
    assert sorted(folder.iterdir()) == sorted([old, *made])
    made.append(_dump_at(st, 1.8e9 + 5, monkeypatch))
    backups.prune(st)
    assert sorted(folder.iterdir()) == sorted(made)


def test_a_dump_never_replaces_another_and_is_the_newest_even_when_the_clock_steps_back(tmp_home, free_port, pg_dump_on_path, monkeypatch):
    st = _store(tmp_home, free_port)
    made = [_dump_at(st, t, monkeypatch) for t in (1.8e9, 1.8e9, 1.6e9)]
    backups.prune(st)
    assert len(set(made)) == 3 and [f.name for f in made] == sorted(f.name for f in made)
    made.append(_dump_at(st, 1.6e9, monkeypatch))
    backups.prune(st)
    assert sorted(made[0].parent.iterdir()) == made[1:]


def test_two_dumps_at_once_never_write_the_same_file(tmp_home, free_port, pg_dump_on_path):
    """A launcher killed alone leaves its pg_dump writing while the next launcher starts one."""
    st = _store(tmp_home, free_port)
    inner, outer, made = FakeRun(), FakeRun(), []

    def run(cmd, **kw):
        made.append(backups.dump(st, run=inner))
        return outer(cmd, **kw)

    made.append(backups.dump(st, run=run))
    a, b = (r.calls[0][0][r.calls[0][0].index("-f") + 1] for r in (inner, outer))
    assert a != b and made[0] != made[1] and sorted(made[0].parent.iterdir()) == sorted(made)


def test_a_version_that_cannot_be_recorded_refuses_the_start_and_costs_no_backup(tmp_home, free_port, monkeypatch, pg_dump_on_path):
    """A session retries the start on every call: each try must not add a dump until the good ones are gone."""
    st = _store(tmp_home, free_port)
    folder = tmp_home / "backups" / "s"; folder.mkdir(parents=True)
    good = folder / "0.0.1.dump"; good.write_text("pre-update"); os.utime(good, (1000, 1000))
    (st.path() / "code-version").mkdir(parents=True)              # no file can take its place
    spawned = []
    monkeypatch.setattr(server, "spawn_detached", lambda s: spawned.append(s))
    for _ in range(4):
        with pytest.raises(server.ServerNotUp, match="could not be recorded") as e:
            server.ensure_up(st, deadline_s=2)
    assert "the backup failed" not in str(e.value) and "SETUP.md#update" in str(e.value) and spawned == []
    assert list(folder.iterdir()) == [good]


def test_an_update_that_lands_while_a_start_is_backing_up_is_backed_up_for_too(tmp_home, free_port, monkeypatch, pg_dump_on_path):
    """The package replaced under a start: the server would run the newer code, so that version is what is recorded."""
    st = _store(tmp_home, free_port)
    version, dumped = ["0.0.2"], []
    monkeypatch.setattr(updates, "installed", lambda: version[0])
    real = backups.dump

    def dump(s):
        dumped.append(backups.recorded(s))
        version[0] = "0.0.3"
        return real(s)

    monkeypatch.setattr(backups, "dump", dump)
    monkeypatch.setattr(server, "spawn_detached", lambda s: (_ for _ in ()).throw(RuntimeError("far enough")))
    with pytest.raises(RuntimeError, match="far enough"):
        server.ensure_up(st)
    assert backups.recorded(st) == "0.0.3" and dumped == [None, "0.0.2"]


def test_a_record_that_landed_although_writing_it_failed_keeps_its_backup(tmp_home, free_port, monkeypatch, pg_dump_on_path):
    """The rename done, the folder's sync refused: the next start finds the version recorded and makes no backup."""
    st = _store(tmp_home, free_port)
    real = platform_ops.replace_durably

    def replace(tmp, path):
        real(tmp, path)
        if path.name == "code-version":
            raise OSError("sync refused")

    monkeypatch.setattr(platform_ops, "replace_durably", replace)
    with pytest.raises(backups.NotRecorded, match="sync refused"):
        backups.before_start(st)
    assert backups.recorded(st) == updates.installed() and len(_dumps(st)) == 1


def _give_up(st, monkeypatch, version, writes, wait):
    """A start whose server is still loading when its launcher gives up."""
    assert not _start(st, monkeypatch, version, writes, deadline_s=0.5, wait=wait)
    _until(lambda: st.data.read_text() == writes)


def test_a_server_that_stalls_is_waited_for_not_replaced(migrating, monkeypatch):
    """The package is already the new one, the old server holds its port and does not answer for a moment."""
    assert _start(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=0)
    migrating.stall.touch()
    timer = threading.Timer(2, migrating.stall.unlink); timer.start()
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2")
    timer.join()
    assert len(migrating.started) == 1 and _dumps(migrating) == [] and backups.recorded(migrating) == "0.0.1"
    migrating.data.write_text("weeks of 0.0.1 data"); server.stop(migrating)
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2")
    assert _dumps(migrating) == [("0.0.1", "weeks of 0.0.1 data")]


def test_a_server_that_never_answers_is_named_and_nothing_is_started(migrating, monkeypatch):
    assert _start(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=0)
    migrating.stall.touch()
    monkeypatch.setattr(updates, "installed", lambda: "0.0.2")
    with pytest.raises(server.ServerNotUp) as e:
        server.ensure_up(migrating, deadline_s=1.5)
    assert f"pid {server.pid_on_port(migrating.port)}" in str(e.value) and "does not answer" in str(e.value)
    assert f"port {migrating.port}" in str(e.value) and "SETUP.md#servers" in str(e.value)
    assert len(migrating.started) == 1 and _dumps(migrating) == [] and backups.recorded(migrating) == "0.0.1"


def test_a_stalled_server_that_goes_away_is_replaced(migrating, monkeypatch):
    assert _start(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=0)
    migrating.stall.touch()
    pid = server.pid_on_port(migrating.port)
    timer = threading.Timer(1.5, lambda: (platform_ops.stop_process(pid), migrating.stall.unlink())); timer.start()
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2")
    timer.join()
    assert _dumps(migrating) == [("0.0.1", "by 0.0.1")] and backups.recorded(migrating) == "0.0.2"


def test_an_older_server_that_took_the_port_first_is_backed_up_before_the_next_start(migrating, monkeypatch):
    """The old server's start was given up on; the new one, started meanwhile, finds the port taken."""
    _give_up(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=3)
    assert _start(migrating, monkeypatch, "0.0.2", "schema of 0.0.2", wait=6)       # answered by 0.0.1
    assert backups.recorded(migrating) is None
    assert "another version, or by 0.7.0's launcher" in migrating.log_file().read_text(errors="replace")
    _until(lambda: _ended(migrating.started[1]))                         # 0.0.2 dies on the port
    migrating.data.write_text("weeks of 0.0.1 data"); server.stop(migrating)
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2")
    assert _dumps(migrating)[-1] == ("unknown", "weeks of 0.0.1 data")


def test_an_older_server_that_comes_up_after_the_new_one_died_is_backed_up_too(migrating, monkeypatch):
    """Nothing held the port when the new server's start ended: the stop is where the older one is seen."""
    migrating.hold.touch()
    _give_up(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait="held")
    assert not _start(migrating, monkeypatch, "0.0.2", "schema of 0.0.2", dies=True)
    assert backups.recorded(migrating) == "0.0.2"
    migrating.hold.unlink()
    _until(lambda: server.probe(migrating.port))
    migrating.data.write_text("weeks of 0.0.1 data"); server.stop(migrating)
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2")
    assert _dumps(migrating)[-1] == ("unknown", "weeks of 0.0.1 data")


def test_an_older_server_found_up_is_backed_up_also_when_it_ends_by_a_crash(migrating, monkeypatch):
    """The next session finds it answering and starts nothing: the only look at it there may be."""
    migrating.hold.touch()
    _give_up(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait="held")
    assert not _start(migrating, monkeypatch, "0.0.2", "schema of 0.0.2", dies=True)
    migrating.hold.unlink()
    _until(lambda: server.probe(migrating.port))
    server.ensure_up(migrating)
    assert len(migrating.started) == 2 and backups.recorded(migrating) is None
    migrating.data.write_text("weeks of 0.0.1 data")
    platform_ops.stop_process(server.pid_on_port(migrating.port))                   # not by `server.stop`
    _until(lambda: not platform_ops.port_taken(migrating.port))
    assert _start(migrating, monkeypatch, "0.0.2", "changed by 0.0.2")
    assert _dumps(migrating)[-1] == ("unknown", "weeks of 0.0.1 data")


def test_the_look_at_the_running_servers_version_never_raises(migrating, monkeypatch):
    """Broken package metadata: the server is still stopped, and a start's own error is still the one told."""
    assert _start(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=0)

    def gone():
        raise updates.md.PackageNotFoundError("slopymemory")

    monkeypatch.setattr(updates, "installed", gone)
    server.ensure_up(migrating)
    assert server.stop(migrating) is True and not server.probe(migrating.port)
    assert "PackageNotFoundError" in migrating.log_file().read_text(errors="replace")


def test_a_port_whose_owner_cannot_be_asked_is_said_in_the_log(migrating, monkeypatch):
    assert _start(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=0)
    with monkeypatch.context() as m:
        m.setattr(server, "pid_on_port", lambda port: (_ for _ in ()).throw(RuntimeError("ss not found")))
        server.ensure_up(migrating)
    log = migrating.log_file().read_text(errors="replace")
    assert "not checked" in log and "ss not found" in log and backups.recorded(migrating) == "0.0.1"


def test_a_slow_start_overtaken_by_its_own_retry_keeps_the_record(migrating, monkeypatch):
    """Same version both times: a dump at every start of a slow machine would push out the good ones."""
    _give_up(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=3)
    assert _start(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=6)
    _until(lambda: _ended(migrating.started[1]))
    server.stop(migrating)
    assert backups.recorded(migrating) == "0.0.1" and _dumps(migrating) == []


def test_stopping_the_old_server_after_an_update_keeps_the_name_of_its_version(migrating, monkeypatch):
    assert _start(migrating, monkeypatch, "0.0.1", "by 0.0.1", wait=0)
    monkeypatch.setattr(updates, "installed", lambda: "0.0.2")
    server.stop(migrating)
    assert backups.recorded(migrating) == "0.0.1"


def test_a_dump_whose_folder_cannot_be_synced_is_not_both_refused_and_kept(tmp_home, free_port, monkeypatch, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    real = platform_ops.replace_durably

    def replace(tmp, path):
        real(tmp, path)
        raise OSError(errno.EIO, "sync failed")

    monkeypatch.setattr(platform_ops, "replace_durably", replace)
    with pytest.raises(backups.BackupFailed, match="sync failed"):
        backups.dump(st)
    assert list((tmp_home / "backups" / "s").iterdir()) == []


def test_a_record_that_is_not_text_reads_as_unknown(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    (st.path() / "code-version").write_bytes(b"\xff\xfe0")
    backups.before_start(st)
    assert [v for v, _ in _dumps(st)] == ["unknown"] and backups.recorded(st) == updates.installed()


@pytest.mark.linux_only                        # a symlink needs a privilege on Windows
def test_a_dump_that_is_a_dangling_link_stops_nothing(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    folder = tmp_home / "backups" / "s"; folder.mkdir(parents=True)
    (folder / "old.dump").symlink_to(tmp_home / "nowhere")
    backups.before_start(st)
    assert backups.recorded(st) == updates.installed()


def test_the_time_a_dump_may_take_is_a_setting_and_the_refusal_names_it(tmp_home, free_port, monkeypatch, pg_dump_on_path):
    st = _store(tmp_home, free_port)

    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    for told, used in (("3600", "3600"), ("soon", "600"), ("-1", "600"), ("nan", "600")):
        monkeypatch.setenv("SLOPYMEM_BACKUP_TIMEOUT", told)
        with pytest.raises(backups.BackupFailed, match=f"within {used} s.*SLOPYMEM_BACKUP_TIMEOUT"):
            backups.dump(st, run=run)
