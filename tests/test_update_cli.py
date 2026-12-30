import os
import subprocess
from pathlib import Path

import pytest

from slopymemory import cli, platform_ops, updates

_updates_unavailable = platform_ops.updates_unavailable


@pytest.fixture(autouse=True)
def updates_work_here(monkeypatch):
    """These tests are about the updater itself, which the Windows runner would otherwise never reach."""
    monkeypatch.setattr(platform_ops, "updates_unavailable", lambda: None)


def _git(*a, cwd=None):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


def _clone_with_tags(tmp_path, *tags):
    remote, work = tmp_path / "r.git", tmp_path / "src"
    _git("init", "-q", "--bare", str(remote))
    _git("clone", "-q", str(remote), str(work))
    (work / "CHANGELOG.md").write_text("# Changelog\n\n## 0.4.0\n\n- the current one\n")
    (work / "pyproject.toml").write_text('[project]\nname = "slopymemory"\nversion = "0.4.0"\n')
    _git("add", "CHANGELOG.md", "pyproject.toml", cwd=work)
    _git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "a", cwd=work)
    _git("push", "-q", "origin", "HEAD", cwd=work)
    return remote, work


def _publish(tmp_path, remote, version, first_line=None):
    other = tmp_path / f"o{version}"
    _git("clone", "-q", str(remote), str(other))
    cl = other / "CHANGELOG.md"
    body = f"{first_line}\n\n- a newer one" if first_line else "- a newer one"
    cl.write_text(cl.read_text().replace("# Changelog\n\n", f"# Changelog\n\n## {version}\n\n{body}\n\n"))
    (other / "pyproject.toml").write_text(f'[project]\nname = "slopymemory"\nversion = "{version}"\n')
    _git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qam", version, cwd=other)
    _git("tag", f"v{version}", cwd=other)
    _git("push", "-q", "--tags", "origin", "HEAD", cwd=other)


@pytest.fixture
def installed(tmp_home, tmp_path, monkeypatch):
    tmp_home.mkdir(parents=True, exist_ok=True)
    remote, work = _clone_with_tags(tmp_path)
    updates.write_install(work, ["--no-harness"], True, str(remote))
    monkeypatch.setattr(updates, "installed", lambda: "0.4.0")
    calls = []
    monkeypatch.setattr(cli, "run_installer", lambda source, flags, log=None: calls.append((source, flags)) or 0)
    monkeypatch.setattr(cli, "running_stores", lambda: [])
    return remote, work, calls


def test_update_when_current_says_so_and_runs_nothing(installed, capsys):
    _, _, calls = installed
    assert cli.main(["update", "--yes"]) == 0
    assert "already the newest" in capsys.readouterr().out and calls == []


def test_update_pulls_prints_the_changes_and_reruns_the_installer_with_the_recorded_flags(installed, tmp_path, capsys):
    remote, work, calls = installed
    _publish(tmp_path, remote, "0.5.0")
    assert cli.main(["update", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "0.5.0" in out and "a newer one" in out and "the current one" not in out
    assert calls == [(work, ["--no-harness"])]


def test_update_refuses_a_clone_with_local_changes(installed, tmp_path, capsys):
    remote, work, calls = installed
    _publish(tmp_path, remote, "0.5.0")
    (work / "CHANGELOG.md").write_text("edited locally\n")
    assert cli.main(["update", "--yes"]) == 1
    assert "CHANGELOG.md" in capsys.readouterr().err and calls == []


def test_update_with_the_clone_gone_prints_the_manual_path(installed, capsys):
    import shutil
    remote, work, calls = installed
    shutil.rmtree(work, onexc=lambda f, p, _: (os.chmod(p, 0o700), f(p)))     # git objects are read-only: Windows
    assert cli.main(["update", "--yes"]) == 1
    err = capsys.readouterr().err
    assert str(remote) in err and "./install.sh" in err and "SETUP.md#update" in err


def test_update_without_an_install_record_names_the_manual_path(tmp_home, capsys):
    tmp_home.mkdir(parents=True, exist_ok=True)
    assert cli.main(["update"]) == 1
    assert "git pull" in capsys.readouterr().err


def test_update_without_git_names_the_manual_path(installed, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "/nonexistent")
    assert cli.main(["update", "--yes"]) == 1
    assert "SETUP.md#update" in capsys.readouterr().err


def test_update_offers_restarts_and_a_declined_one_says_so(installed, tmp_path, monkeypatch, capsys):
    remote, work, calls = installed
    _publish(tmp_path, remote, "0.5.0")
    from slopymemory.store import Store
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system")
    monkeypatch.setattr(cli, "running_stores", lambda: [st])
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("n\n"))
    restarted = []
    monkeypatch.setattr(cli, "_restart", lambda s: restarted.append(s.name))
    assert cli.main(["update"]) == 0
    assert restarted == [] and "keeps the old code" in capsys.readouterr().out


def test_update_check_off_and_on(installed):
    assert cli.main(["update", "--check", "off"]) == 0 and updates.read_install()["update_check"] is False
    assert cli.main(["update", "--check", "on"]) == 0 and updates.read_install()["update_check"] is True


def test_record_install_writes_the_record_with_the_clones_remote(tmp_home, tmp_path):
    tmp_home.mkdir(parents=True, exist_ok=True)
    remote, work = _clone_with_tags(tmp_path)
    assert cli.main(["record-install", "--source", str(work), "--flags=--no-harness", "--update-check", "yes", "--auto-update", "no"]) == 0
    info = updates.read_install()
    assert info["remote"] == str(remote) and info["flags"] == ["--no-harness"] and info["update_check"] is True


def test_check_on_without_an_install_record_refuses_and_writes_nothing(tmp_home, capsys):
    tmp_home.mkdir(parents=True, exist_ok=True)
    assert cli.main(["update", "--check", "on"]) == 1
    assert "install record" in capsys.readouterr().err and not updates.install_file().exists()


def test_update_with_a_record_missing_its_source_never_runs_git_where_it_stands(tmp_home, tmp_path, monkeypatch, capsys):
    tmp_home.mkdir(parents=True, exist_ok=True)
    updates.install_file().write_text("update_check = true\n")
    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: ran.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    assert cli.main(["update", "--yes"]) == 1
    assert ran == [] and "SETUP.md#update" in capsys.readouterr().err


def test_record_install_without_git_records_no_remote(tmp_home, tmp_path, monkeypatch):
    tmp_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", "/nonexistent")
    assert cli.main(["record-install", "--source", str(tmp_path), "--update-check", "yes", "--auto-update", "no"]) == 0
    assert "remote" not in updates.read_install()


def test_update_installs_what_the_pulled_clone_is_not_a_tag_it_does_not_contain(installed, tmp_path, capsys):
    remote, work, calls = installed
    _publish(tmp_path, remote, "0.5.0")
    other = tmp_path / "side"
    _git("clone", "-q", str(remote), str(other))
    _git("tag", "v9.0.0", "HEAD~1", cwd=other)                       # a tag outside what the clone will pull
    _git("push", "-q", "origin", "v9.0.0", cwd=other)
    assert cli.main(["update", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "0.4.0 -> 0.5.0" in out and "9.0.0" not in out


def test_update_names_an_unreadable_record_as_unreadable(tmp_home, capsys):
    tmp_home.mkdir(parents=True, exist_ok=True)
    updates.install_file().write_text("not = [toml")
    assert cli.main(["update"]) == 1
    assert "unreadable" in capsys.readouterr().err


# --- the automatic run (`update --auto-run`): exit 0 always, one result per outcome, a skip writes none ---

def _head(work, ref="HEAD"):
    return subprocess.run(["git", "-C", str(work), "rev-parse", ref], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def auto(installed, tmp_path, monkeypatch):
    """An install with automatic updates on, 0.5.0 published and already seen by the daily check; running stores
    and restarts faked; the launcher scan sees only launchers a test started (this machine may run real ones)."""
    remote, work, calls = installed
    updates.set_auto(True)
    _publish(tmp_path, remote, "0.5.0")
    updates._write_cache({"checked": __import__("time").time(), "latest": "0.5.0", "installed": "0.4.0", "error": None})
    from slopymemory.store import Store
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system")
    monkeypatch.setattr(cli, "running_stores", lambda: [st])
    restarted, ours = [], set()
    monkeypatch.setattr(cli, "_restart", lambda s: restarted.append(s.name))
    real = updates.launchers_alive
    monkeypatch.setattr(updates, "launchers_alive", lambda exclude: [p for p in real(exclude) if p in ours])
    monkeypatch.setattr(cli, "AUTO_POLL_S", 0.1)
    return remote, work, calls, restarted, ours


def test_auto_run_moves_the_clone_to_the_newest_tag_not_past_it_and_restarts_running_stores(auto, tmp_path):
    remote, work, calls, restarted, _ = auto
    other = tmp_path / "o0.5.0"                                       # a commit on the branch after the tag
    (other / "later.txt").write_text("not released\n")
    _git("add", "later.txt", cwd=other)
    _git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "later", cwd=other)
    _git("push", "-q", "origin", "HEAD", cwd=other)
    assert cli.main(["update", "--auto-run"]) == 0
    assert _head(work) == _head(work, "v0.5.0^{commit}") and not (work / "later.txt").exists()
    assert calls == [(work, ["--no-harness", "--auto-run"])] and restarted == ["a"]
    r = updates.read_result()
    assert (r["from"], r["to"], r["outcome"], r["reason"], r["offers_waiting"]) == ("0.4.0", "0.5.0", "ok", None, [])
    assert r["at"].endswith("+00:00")
    assert "--auto-run" in (updates.paths.logs_dir() / "update.log").read_text()


def test_auto_run_with_a_manual_update_release_between_leaves_the_clone_and_records_blocked(installed, tmp_path, monkeypatch):
    remote, work, calls = installed
    updates.set_auto(True)
    _publish(tmp_path, remote, "0.5.0", first_line="Manual update: the store schema moves")
    updates._write_cache({"checked": __import__("time").time(), "latest": "0.5.0", "installed": "0.4.0", "error": None})
    monkeypatch.setattr(updates, "launchers_alive", lambda exclude: [])
    before = _head(work)
    assert cli.main(["update", "--auto-run"]) == 0
    r = updates.read_result()
    assert r["outcome"] == "blocked" and "Manual update: the store schema moves" in r["reason"] and r["to"] == "0.5.0"
    assert _head(work) == before and calls == []


def test_auto_run_on_a_clone_with_its_own_commits_records_failed(auto):
    remote, work, calls, restarted, _ = auto
    (work / "mine.txt").write_text("mine\n")
    _git("add", "mine.txt", cwd=work)
    _git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "mine", cwd=work)
    before = _head(work)
    assert cli.main(["update", "--auto-run"]) == 0
    r = updates.read_result()
    assert (r["outcome"], r["reason"]) == ("failed", "the clone has its own commits")
    assert _head(work) == before and calls == [] and restarted == []


def test_auto_run_on_a_clone_with_local_changes_records_failed(auto):
    remote, work, calls, restarted, _ = auto
    (work / "CHANGELOG.md").write_text("edited locally\n")
    before = _head(work)
    assert cli.main(["update", "--auto-run"]) == 0
    r = updates.read_result()
    assert r["outcome"] == "failed" and "local changes" in r["reason"]
    assert _head(work) == before and calls == []


def _waiter(argv=("update", "--auto-run")):
    import threading
    out = {}
    t = threading.Thread(target=lambda: out.update(rc=cli.main(list(argv))), daemon=True)
    t.start()
    return t, out


def test_auto_run_waits_while_a_launcher_is_alive_and_updates_once_it_is_gone(auto):
    import time
    remote, work, calls, restarted, ours = auto
    p = subprocess.Popen(["bash", "-c", "exec -a slopymem-mcp sleep 30"])
    try:
        ours.add(p.pid)
        before = _head(work)
        t, out = _waiter()
        time.sleep(1)
        assert t.is_alive() and not updates.result_file().exists() and _head(work) == before and calls == []
        p.kill(); p.wait()
        t.join(8)
        assert not t.is_alive() and out["rc"] == 0
        assert _head(work) == _head(work, "v0.5.0^{commit}") and updates.read_result()["outcome"] == "ok"
    finally:
        p.kill(); p.wait()


def test_a_second_auto_run_while_one_waits_exits_at_once_and_writes_nothing(auto):
    import time
    remote, work, calls, restarted, _ = auto
    before = _head(work)
    with updates.hold_waiter_lock() as held:
        assert held and updates.waiter_lock_file() == updates.paths.home() / "update-waiter.lock"
        t0 = time.monotonic()
        assert cli.main(["update", "--auto-run"]) == 0
        assert time.monotonic() - t0 < 1
    assert not updates.result_file().exists() and _head(work) == before and calls == []


def test_automatic_updates_turned_off_while_waiting_means_nothing_is_done(auto):
    remote, work, calls, restarted, ours = auto
    p = subprocess.Popen(["bash", "-c", "exec -a slopymem-mcp sleep 30"])
    try:
        ours.add(p.pid)
        before = _head(work)
        t, out = _waiter()
        import time; time.sleep(0.5)
        updates.set_auto(False)
        p.kill(); p.wait()
        t.join(8)
        assert not t.is_alive() and out["rc"] == 0
        assert not updates.result_file().exists() and _head(work) == before and calls == []
    finally:
        p.kill(); p.wait()


def test_auto_run_while_the_update_lock_is_held_writes_no_result_and_leaves_the_clone(auto):
    remote, work, calls, restarted, _ = auto
    before = _head(work)
    with updates.hold_update_lock() as held:
        assert held
        assert cli.main(["update", "--auto-run"]) == 0
    assert not updates.result_file().exists() and _head(work) == before and calls == []
    assert "lock" in (updates.paths.logs_dir() / "update.log").read_text()


def test_auto_run_whose_installer_fails_records_failed_and_restarts_nothing(auto, monkeypatch):
    remote, work, calls, restarted, _ = auto
    monkeypatch.setattr(cli, "run_installer", lambda source, flags, log=None: 1)
    assert cli.main(["update", "--auto-run"]) == 0
    r = updates.read_result()
    assert (r["outcome"], r["reason"]) == ("failed", "the installer failed (see ~/.slopymemory/logs/update.log)")
    assert restarted == []


def test_auto_run_offline_records_failed_with_gits_reason(auto, tmp_path):
    remote, work, calls, restarted, _ = auto
    remote.rename(tmp_path / "gone.git")                              # the remote no longer answers
    before = _head(work)
    assert cli.main(["update", "--auto-run"]) == 0
    r = updates.read_result()
    assert r["outcome"] == "failed" and "does not appear to be a git repository" in r["reason"]
    assert _head(work) == before and calls == []


def test_auto_run_with_automatic_updates_off_does_nothing(auto):
    remote, work, calls, restarted, _ = auto
    updates.set_auto(False)
    before = _head(work)
    assert cli.main(["update", "--auto-run"]) == 0
    assert not updates.result_file().exists() and _head(work) == before and calls == []


def test_auto_run_never_raises_and_records_an_unexpected_error(auto, monkeypatch):
    monkeypatch.setattr(cli, "_restart", lambda s: (_ for _ in ()).throw(RuntimeError("boom\nsecond line")))
    monkeypatch.setattr(cli, "running_stores", lambda: (_ for _ in ()).throw(RuntimeError("boom\nsecond line")))
    assert cli.main(["update", "--auto-run"]) == 0
    r = updates.read_result()
    assert (r["outcome"], r["reason"]) == ("failed", "boom")
    assert "Traceback" in (updates.paths.logs_dir() / "update.log").read_text()


def test_auto_run_waits_for_the_session_that_spawned_it_to_exit(auto):
    remote, work, calls, restarted, ours = auto
    p = subprocess.Popen(["bash", "-c", "exec -a slopymem-mcp sleep 1"])
    try:
        ours.add(p.pid)
        import threading
        threading.Thread(target=p.wait, daemon=True).start()          # reap it, as its harness would
        assert cli.main(["update", "--auto-run", "--after-pid", str(p.pid)]) == 0
        assert updates.read_result()["outcome"] == "ok"
    finally:
        p.kill(); p.wait()


def test_auto_update_on_and_off_change_the_record_and_say_so(installed, capsys):
    assert cli.main(["update", "--auto-update", "on"]) == 0 and updates.auto_update() is True
    assert "automatic updates: on" in capsys.readouterr().out
    assert cli.main(["update", "--auto-update", "off"]) == 0 and updates.auto_update() is False
    assert "automatic updates: off" in capsys.readouterr().out


def test_auto_update_without_an_install_record_refuses(tmp_home, capsys):
    tmp_home.mkdir(parents=True, exist_ok=True)
    assert cli.main(["update", "--auto-update", "on"]) == 1
    assert "install record" in capsys.readouterr().err and not updates.install_file().exists()


@pytest.fixture
def at_060(installed, tmp_path, monkeypatch):
    remote, work, _ = installed
    _publish(tmp_path, remote, "0.5.0")
    other = tmp_path / "o0.5.0"
    cl = other / "CHANGELOG.md"
    cl.write_text(cl.read_text().replace("# Changelog\n\n", "# Changelog\n\n## 0.6.0\n\n- the newest one\n\n"))
    _git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qam", "0.6.0", cwd=other)
    _git("push", "-q", "origin", "HEAD", cwd=other)
    _git("pull", "-q", "--ff-only", cwd=work)
    monkeypatch.setattr(updates, "installed", lambda: "0.6.0")
    return work


def test_notes_prints_the_sections_since_the_last_automatic_runs_from(at_060, capsys):
    updates.write_result({"from": "0.4.0", "to": "0.6.0", "outcome": "ok", "reason": None, "at": "x", "offers_waiting": []})
    assert cli.main(["update", "--notes"]) == 0
    out = capsys.readouterr().out
    assert "the newest one" in out and "a newer one" in out and "the current one" not in out


def test_notes_without_an_ok_result_prints_the_newest_section_only(at_060, capsys):
    assert cli.main(["update", "--notes"]) == 0
    out = capsys.readouterr().out
    assert "the newest one" in out and "a newer one" not in out and "the current one" not in out


def test_auto_run_restarts_the_other_stores_when_one_will_not_and_says_which(auto, monkeypatch):
    from slopymemory.store import Store
    a, b = (Store(name=n, dialect="coding", port=p, database=f"{n}_db", postgres="system") for n, p in (("a", 8780), ("b", 8781)))
    monkeypatch.setattr(cli, "running_stores", lambda: [a, b])
    restarted = []
    def restart(s):
        if s.name == "a":
            raise RuntimeError("a: the backup failed\nmore")
        restarted.append(s.name)
    monkeypatch.setattr(cli, "_restart", restart)
    assert cli.main(["update", "--auto-run"]) == 0
    r = updates.read_result()
    assert restarted == ["b"] and r["outcome"] == "failed" and "store a did not restart" in r["reason"]
    assert "the backup failed" in r["reason"]


def _ago(hours):
    import datetime as dt
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()


@pytest.mark.parametrize("outcome,to,hours,runs", [
    ("blocked", "0.5.0", 100, False),          # the same release still needs a manual update
    ("failed", "0.5.0", 1, False),             # failed within the day: not again yet
    ("failed", "0.5.0", 25, True),             # a day has passed
    ("blocked", "0.4.5", 1, True),             # a newer release than the blocked one
])
def test_auto_run_retries_a_failed_or_blocked_release_only_once_it_is_due(auto, outcome, to, hours, runs):
    remote, work, calls, restarted, _ = auto
    last = {"from": "0.4.0", "to": to, "outcome": outcome, "reason": "x", "at": _ago(hours),
            "told_user": True, "told_agent": True}
    updates.write_result(last)
    before = _head(work)
    assert cli.main(["update", "--auto-run"]) == 0
    if runs:
        assert updates.read_result()["outcome"] == "ok" and _head(work) != before
    else:
        assert updates.read_result() == last and _head(work) == before and calls == []


@pytest.mark.parametrize("argv", [["update"], ["update", "--check", "on"], ["update", "--auto-update", "on"]])
def test_update_on_windows_says_it_comes_later_and_runs_no_git(installed, monkeypatch, capsys, argv):
    monkeypatch.setattr(platform_ops, "updates_unavailable", _updates_unavailable)     # the real answer again
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("ran a program"))
    before = updates.install_file().read_bytes()
    assert cli.main(argv) != 0
    said = capsys.readouterr()
    assert "automatic updates on Windows come in a later release" in said.out + said.err
    assert "install.sh" not in said.out + said.err
    assert installed[2] == [] and updates.install_file().read_bytes() == before


def test_notes_never_show_the_unreleased_section_as_the_newest():
    log = "# Changelog\n\n## Unreleased\n\n- not out yet\n\n## 0.7.0\n\n- out\n\n## 0.6.0\n\n- older\n"
    assert cli._newest_section(log) == "## 0.7.0\n\n- out"


def test_a_restart_gives_the_old_server_time_to_finish_a_long_call(monkeypatch):
    """A first fit, or a slow database, can take longer than `stop` waits by itself; a store left stopped is worse."""
    from slopymemory import server
    seen = []
    monkeypatch.setattr(server, "stop", lambda st, wait_s=10.0: seen.append(wait_s))
    monkeypatch.setattr(server, "ensure_up", lambda st: seen.append("up"))
    cli._restart(object())
    assert seen == [server.DEADLINE_S, "up"]


def test_update_says_which_store_did_not_restart_and_goes_on_with_the_others(installed, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace as Named
    restarted = []

    def restart(s):
        if s.name == "stuck": raise RuntimeError("store stuck: server pid 7 did not exit")
        restarted.append(s.name)
    monkeypatch.setattr(cli, "running_stores", lambda: [Named(name="stuck"), Named(name="fine")])
    monkeypatch.setattr(cli, "_restart", restart)
    _publish(tmp_path, installed[0], "0.5.0")
    rc = cli.main(["update", "--yes"])
    out = capsys.readouterr()
    assert rc == 1 and restarted == ["fine"] and "server pid 7 did not exit" in out.out + out.err
