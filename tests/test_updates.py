from pathlib import Path
import json
import subprocess
import time

import pytest

from slopymemory import updates, platform_ops


@pytest.fixture
def home(tmp_home):
    tmp_home.mkdir(parents=True, exist_ok=True)
    return tmp_home


def _remote(tmp_path, tags):
    r = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(r)], check=True)
    w = tmp_path / "w"
    subprocess.run(["git", "clone", "-q", str(r), str(w)], check=True)
    subprocess.run(["git", "-C", str(w), "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    for t in tags:
        subprocess.run(["git", "-C", str(w), "tag", t], check=True)
    subprocess.run(["git", "-C", str(w), "push", "-q", "--tags", "origin", "HEAD"], check=True)
    return str(r)


def test_install_record_round_trips_and_the_check_can_be_switched(home, tmp_path):
    updates.write_install(tmp_path, ["--no-harness"], True, "https://example.invalid/x.git")
    info = updates.read_install()
    assert info["source"] == str(tmp_path) and info["flags"] == ["--no-harness"] and info["update_check"] is True
    assert info["version"] == updates.installed()
    updates.set_check(False)
    assert updates.read_install()["update_check"] is False


def test_latest_ignores_tags_that_are_not_versions():
    assert updates.latest_of(["v0.3", "v0.4.0", "v1.0-rc1", "latest", "v0.10.1", "v0.9"]) == "0.10.1"
    assert updates.latest_of(["nope"]) is None


def test_refresh_reads_the_remote_and_caches_it(home, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "installed", lambda: "0.4.0")
    updates.write_install(tmp_path, [], True, _remote(tmp_path, ["v0.4.0", "v0.5.0"]))
    c = updates.refresh()
    assert c["latest"] == "0.5.0" and c["error"] is None
    assert updates.newer() == "0.5.0"
    assert updates.notice() == "slopymemory v0.5.0 is available (installed v0.4.0) — tell the user: run `slopymem update`."


def test_a_fresh_cache_is_not_checked_again(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.4.0", "error": None}))
    calls = []
    updates.refresh(run=lambda *a, **k: calls.append(a))
    assert calls == []


def test_a_corrupt_cache_is_treated_as_stale(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text("{torn")
    calls = []

    def fake(cmd, **k):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="abc\trefs/tags/v9.9.9\n", stderr="")
    assert updates.refresh(run=fake)["latest"] == "9.9.9" and len(calls) == 1


def test_no_git_is_recorded_not_raised(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")

    def missing(cmd, **k):
        raise FileNotFoundError("git")
    c = updates.refresh(run=missing)
    assert c["error"] and "git" in c["error"] and updates.notice() is None


def test_a_timeout_is_recorded_not_raised(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")

    def slow(cmd, **k):
        raise subprocess.TimeoutExpired(cmd, 3)
    assert "timed out" in updates.refresh(run=slow)["error"]


def test_the_check_is_off_or_unrecorded_means_no_call_and_no_notice(home, tmp_path):
    calls = []
    updates.refresh(run=lambda *a, **k: calls.append(a))                  # no install.toml at all
    updates.write_install(tmp_path, [], False, "https://example.invalid/x.git")
    updates.refresh(run=lambda *a, **k: calls.append(a))
    assert calls == [] and updates.notice() is None


def test_no_notice_when_installed_is_newer(home, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "installed", lambda: "0.6.0")
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.5.0", "error": None}))
    assert updates.newer() is None and updates.notice() is None


def test_refresh_counts_only_v_tags(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")

    def fake(cmd, **k):
        return subprocess.CompletedProcess(cmd, 0, stdout="a\trefs/tags/2026.09\nb\trefs/tags/v0.5.0\n", stderr="")
    assert updates.refresh(run=fake)["latest"] == "0.5.0"


def test_the_check_can_never_prompt_on_a_terminal(home, tmp_path):
    updates.write_install(tmp_path, [], True, "git@example.invalid:x.git")
    seen = {}

    def spy(cmd, **k):
        seen.update(k)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    updates.refresh(run=spy)
    assert seen["stdin"] == subprocess.DEVNULL and platform_ops.own_group_kwargs().items() <= seen.items()
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0" and "BatchMode=yes" in seen["env"]["GIT_SSH_COMMAND"]


def test_a_binary_install_record_reads_as_unreadable_not_a_crash(home):
    updates.install_file().write_bytes(b"\xff\xfe\x00garbage")
    assert updates.read_install() is None and updates.install_state() == "unreadable"


def test_install_state_tells_missing_from_unreadable(home, tmp_path):
    assert updates.install_state() == "missing"
    updates.write_install(tmp_path, [], True, None)
    assert updates.install_state() == "ok"
    updates.install_file().write_text("not = [toml")
    assert updates.install_state() == "unreadable"


def test_a_cache_of_the_wrong_shape_is_no_notice_not_a_crash(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": 5, "error": None}))
    assert updates.newer() is None and updates.notice() is None


def test_an_unparseable_installed_version_is_no_notice(home, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "installed", lambda: "0.4.0.post1+local")
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.5.0", "error": None}))
    assert updates.newer() is None


def test_a_failed_ls_remote_names_gits_message_without_brackets(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")

    def fail(cmd, **k):
        return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: could not resolve host\nmore\n")
    err = updates.refresh(run=fail)["error"]
    assert err == "git ls-remote failed: fatal: could not resolve host"


def test_flags_written_by_hand_as_one_string_are_split(home, tmp_path):
    updates.install_file().write_text(f'source = "{tmp_path.as_posix()}"\nflags = "--no-harness --postgres=embedded"\nupdate_check = true\n')
    assert updates.install_flags() == ["--no-harness", "--postgres=embedded"]


def test_hand_written_flags_of_any_shape_never_crash_and_keep_quotes(home, tmp_path):
    updates.install_file().write_text(f'source = "{tmp_path.as_posix()}"\nflags = 5\nupdate_check = true\n')
    assert updates.install_flags() == []
    updates.install_file().write_text(f'source = "{tmp_path.as_posix()}"\nflags = "--postgres=\'a b\'"\nupdate_check = true\n')
    assert updates.install_flags() == ["--postgres=a b"]


def test_the_cache_is_written_through_a_temporary_file_of_its_own(home, tmp_path, monkeypatch):
    """Two launchers starting together must not interleave into one fixed .tmp name."""
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")
    names = []
    real = updates.os.replace
    monkeypatch.setattr(updates.os, "replace", lambda a, b: (names.append(Path(a).name), real(a, b))[1])

    def fake(cmd, **k):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    updates.refresh(run=fake)
    assert names and names[0] != "update-check.json.tmp" and names[0].startswith("update-check.json.")


def test_temp_files_left_by_a_killed_check_are_swept(home, tmp_path):
    updates.write_install(tmp_path, [], True, "https://example.invalid/x.git")
    stale = updates.cache_file().parent / "update-check.json.abcd1234"
    stale.write_text("partial")
    import os as _os
    _os.utime(stale, (time.time() - 3 * 86400, time.time() - 3 * 86400))

    def fake(cmd, **k):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    updates.refresh(run=fake)
    assert not stale.exists()


# --- automatic updates: the setting, the result, the lock, liveness, the manual blocker -------------------------

def test_the_auto_update_setting_defaults_off_and_a_yes_turns_the_check_on(home, tmp_path):
    updates.write_install(tmp_path, [], False, None)
    assert updates.auto_update() is False
    updates.set_auto(True)
    assert updates.auto_update() is True and updates.read_install()["update_check"] is True
    updates.set_auto(False)
    assert updates.auto_update() is False
    updates.write_install(tmp_path, [], True, None, auto_update=True)
    assert updates.auto_update() is True


def test_set_auto_without_a_valid_record_raises(home):
    with pytest.raises(ValueError):
        updates.set_auto(True)
    assert not updates.install_file().exists()


def test_untold_words_each_outcome_exactly_and_says_it_once_per_audience(home):
    assert updates.untold("user") is None                      # no result file
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "ok", "reason": None, "at": "t"})
    ok = "slopymemory updated itself 0.6.7 → 0.6.8. What changed: slopymem update --notes"
    assert updates.untold("user") == ok
    assert updates.untold("user") is None
    assert updates.untold("agent") == ok
    assert updates.untold("agent") is None
    updates.write_result({"from": "0.6.7", "to": "0.6.9", "outcome": "failed", "reason": "no network", "at": "t"})
    assert updates.untold("agent") == "slopymemory could not update itself to 0.6.9: no network — run: slopymem update"
    updates.write_result({"from": "0.6.7", "to": "0.6.9", "outcome": "blocked", "reason": "0.6.8: Manual update: x",
                          "at": "t"})
    assert updates.untold("user") == ("slopymemory 0.6.9 needs a manual update (0.6.8: Manual update: x) "
                                      "— run: slopymem update")


def test_untold_ignores_a_result_without_an_outcome_or_unreadable(home):
    updates.write_result({"from": "a", "to": "b"})
    assert updates.untold("user") is None
    updates.result_file().write_text("{not json")
    assert updates.read_result() == {} and updates.untold("agent") is None


def test_untold_returns_the_line_even_when_the_mark_cannot_be_written(home, monkeypatch):
    updates.write_result({"from": "1", "to": "2", "outcome": "ok", "reason": None, "at": "t"})
    monkeypatch.setattr(updates.paths, "write_atomic", lambda *a, **k: (_ for _ in ()).throw(OSError("ro")))
    assert "updated itself 1 → 2" in updates.untold("user")


def test_a_second_holder_of_the_update_lock_gets_false(home):
    assert updates.lock_file() == home / "update.lock"
    with updates.hold_update_lock() as first:
        assert first is True
        with updates.hold_update_lock() as second:
            assert second is False
    with updates.hold_update_lock() as again:
        assert again is True


def test_the_lock_is_not_created_when_the_home_does_not_exist(tmp_home):
    assert not tmp_home.exists()
    with updates.hold_update_lock() as got:
        assert got is False
    assert not tmp_home.exists()


def test_wait_for_update_is_true_when_free_or_released_and_false_on_timeout(home):
    assert updates.wait_for_update(0.5) is True                # no lock file at all
    import threading
    with updates.hold_update_lock():
        t0 = time.time()
        assert updates.wait_for_update(0.5) is False
        assert time.time() - t0 >= 0.45
    assert updates.wait_for_update(0.5) is True

    started = threading.Event()
    release = threading.Event()

    def hold():
        with updates.hold_update_lock():
            started.set()
            release.wait(5)
    th = threading.Thread(target=hold)
    th.start()
    started.wait(5)
    threading.Timer(0.5, release.set).start()
    assert updates.wait_for_update(5) is True
    th.join()


def _sleeper(*argv):
    import sys
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *argv])


def test_launchers_alive_finds_by_command_line_and_honours_exclude(home):
    a, b, c = _sleeper("/x/bin/slopymem-mcp"), _sleeper("-m", "slopymemory.launcher"), _sleeper("unrelated")
    try:
        time.sleep(0.3)
        found = updates.launchers_alive(set())
        assert a.pid in found and b.pid in found and c.pid not in found
        assert a.pid not in updates.launchers_alive({a.pid})
    finally:
        for p in (a, b, c):
            p.kill()
            p.wait()


_LOG = """# Changelog

## 0.6.9

No store restart needed.

- plain

## 0.6.8

Manual update: run the installer by hand, the layout changed.

- thing

## 0.6.7

No store restart needed.
"""


def test_manual_blocker_names_the_first_manual_section_after_the_installed_one():
    assert updates.manual_blocker(_LOG, "0.6.7", "0.6.9") == "0.6.8: Manual update: run the installer by hand, the layout changed."
    assert updates.manual_blocker(_LOG, "0.6.8", "0.6.9") is None
    assert updates.manual_blocker(_LOG, "0.6.7", "0.6.7") is None


def test_untold_words_an_update_whose_store_did_not_restart_as_updated_but(home):
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "failed",
                          "reason": "updated, but store a did not restart: port busy", "at": "t"})
    line = "slopymemory updated itself 0.6.7 → 0.6.8, but store a did not restart: port busy"
    assert updates.untold("user") == line and updates.untold("agent") == line


def test_the_agent_notice_says_the_untold_result_first_then_the_newer_release_worded_by_the_setting(home, tmp_path,
                                                                                                   monkeypatch):
    monkeypatch.setattr(updates, "installed", lambda: "0.6.7")
    updates.write_install(tmp_path, [], True, None, auto_update=True)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.9", "error": None}))
    updates.write_result({"from": "0.6.6", "to": "0.6.7", "outcome": "ok", "reason": None, "at": "t"})
    assert updates.notice() == "slopymemory updated itself 0.6.6 → 0.6.7. What changed: slopymem update --notes"
    assert updates.untold("user") is not None                  # the agent's telling left the user's untouched
    assert updates.notice() == "slopymemory v0.6.9 is out and installs itself after this session"
    updates.set_auto(False)
    assert updates.notice() == ("slopymemory v0.6.9 is available (installed v0.6.7) — tell the user: run "
                                "`slopymem update`.")


class _Popen:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __call__(self, argv, **kw):
        if self.fail:
            raise self.fail
        self.calls.append((argv, kw))
        return object()


def test_spawn_auto_run_starts_one_detached_run_only_when_auto_is_on_and_a_newer_release_is_known(home, tmp_path,
                                                                                                monkeypatch):
    monkeypatch.setattr(updates, "installed", lambda: "0.6.7")
    p = _Popen()
    assert updates.spawn_auto_run(42, popen=p) is False                        # no install record
    updates.write_install(tmp_path, [], True, None, auto_update=False)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.8", "error": None}))
    assert updates.spawn_auto_run(42, popen=p) is False                        # automatic updates off
    updates.set_auto(True)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.7", "error": None}))
    assert updates.spawn_auto_run(42, popen=p) is False and p.calls == []      # nothing newer
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.8", "error": None}))
    assert updates.spawn_auto_run(42, popen=p) is True
    [(argv, kw)] = p.calls
    from slopymemory import paths
    assert argv == [str(paths.venv_python().parent / platform_ops.exe("slopymem")), "update", "--auto-run", "--after-pid", "42"]
    detached = platform_ops.detach_kwargs()           # Windows: popen_detached passes these flags
    assert detached.items() <= kw.items() and kw["stdin"] is subprocess.DEVNULL
    assert kw["stdout"].name == str(home / "logs" / "update.log") and kw["stderr"] is subprocess.STDOUT
    assert "a" in kw["stdout"].mode


def test_spawn_auto_run_never_raises(home, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "installed", lambda: "0.6.7")
    updates.write_install(tmp_path, [], True, None, auto_update=True)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.8", "error": None}))
    assert updates.spawn_auto_run(42, popen=_Popen(fail=FileNotFoundError("no slopymem"))) is False
    monkeypatch.setattr(updates, "newer", lambda: (_ for _ in ()).throw(ValueError("x")))
    assert updates.spawn_auto_run(42, popen=_Popen()) is False


def _ago(hours):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def test_retry_is_not_due_for_a_blocked_release_or_a_failure_of_the_same_release_within_a_day(home):
    assert updates.retry_due("0.6.8") is True                                  # no result yet
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "blocked", "reason": "x", "at": _ago(100)})
    assert updates.retry_due("0.6.8") is False                                 # a manual update is needed
    assert updates.retry_due("0.6.9") is True                                  # an even newer release
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "failed", "reason": "x", "at": _ago(1)})
    assert updates.retry_due("0.6.8") is False
    assert updates.retry_due("0.6.9") is True
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "failed", "reason": "x", "at": _ago(25)})
    assert updates.retry_due("0.6.8") is True
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "ok", "reason": None, "at": _ago(1)})
    assert updates.retry_due("0.6.8") is True


def test_spawn_auto_run_starts_nothing_when_a_retry_is_not_due(home, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "installed", lambda: "0.6.7")
    updates.write_install(tmp_path, [], True, None, auto_update=True)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.8", "error": None}))
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "blocked", "reason": "x", "at": _ago(1)})
    p = _Popen()
    assert updates.spawn_auto_run(42, popen=p) is False and p.calls == []
