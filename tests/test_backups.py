import subprocess, sys, os, time
from pathlib import Path
import pytest
from slopymemory import backups, platform_ops, server, updates
from slopymemory.store import Store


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


def _up_script(tmp_home):
    f = tmp_home / "up.py"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("import os,http.server\n"
                 "class H(http.server.BaseHTTPRequestHandler):\n"
                 "    def do_GET(s): s.send_response(406); s.end_headers()\n"
                 "    def log_message(s,*a): pass\n"
                 "http.server.HTTPServer(('127.0.0.1', int(os.environ['AM_MCP_PORT'])), H).serve_forever()\n")
    return f


def test_needed_when_no_record_or_an_older_or_an_unreadable_one(tmp_home, free_port):
    st = _store(tmp_home, free_port)
    assert backups.needed(st)
    backups.mark(st)
    assert not backups.needed(st)
    (st.path() / "code-version").write_text("0.0.1\n")
    assert backups.needed(st)
    (st.path() / "code-version").write_text("garbage\n")
    assert backups.needed(st)


def test_dump_runs_pg_dump_to_a_file_named_by_the_old_version(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    (st.path() / "code-version").write_text("0.6.7\n")
    run = FakeRun()
    out = backups.dump(st, run=run)
    assert out == tmp_home / "backups" / "s" / "0.6.7.dump" and out.read_text() == "dump"
    cmd, kw = run.calls[0]
    assert cmd[1:2] == ["-Fc"] and cmd[-2:] == ["-d", "postgresql:///s_db"] and kw["timeout"] == 600
    assert list(out.parent.iterdir()) == [out]                       # no .part left


def test_dump_without_a_record_is_named_unknown(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    assert backups.dump(st, run=FakeRun()).name == "unknown.dump"


def test_dump_keeps_the_newest_two(tmp_home, free_port, pg_dump_on_path):
    st = _store(tmp_home, free_port)
    for i, v in enumerate(["0.6.5", "0.6.6", "0.6.7"]):
        (st.path() / "code-version").write_text(v)
        f = backups.dump(st, run=FakeRun())
        os.utime(f, (1000 + i, 1000 + i))
    assert sorted(p.name for p in f.parent.iterdir()) == ["0.6.6.dump", "0.6.7.dump"]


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
        assert dumps == ["s"] and not backups.needed(st)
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
        names = sorted(p.name for p in (tmp_home / "backups" / "s").iterdir())
        assert names == sorted(["unknown.dump", f"{real}.dump"])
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
    assert "pg_dump not found on PATH" in str(e.value) and "not started on the new code" in str(e.value)
    assert "SETUP.md#update" in str(e.value)
    assert spawned == [] and not (st.path() / "code-version").exists()


def test_a_server_already_up_is_not_dumped(tmp_home, free_port, fake_http_server, monkeypatch):
    st = Store(name="u", dialect="coding", port=fake_http_server, database="u_db", postgres="system"); st.save()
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
