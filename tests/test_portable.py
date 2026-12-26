"""The one helper in tests/portable.py that decides whether a failure is the known Windows gap."""
import pytest

import portable


@pytest.fixture
def on_windows(monkeypatch):
    monkeypatch.setattr(portable, "WINDOWS", True)


def _log(tmp_path, text: str):
    log = tmp_path / "store.log"
    log.write_text(text, encoding="utf-8")
    return log


def test_a_server_that_is_still_running_passes(tmp_path, on_windows):
    portable.assert_outlives_the_session(True, _log(tmp_path, "Traceback (most recent call last):\n"))


def test_on_windows_a_server_ended_without_a_word_is_the_known_gap(tmp_path, on_windows):
    with pytest.raises(pytest.xfail.Exception, match="the server did not outlive the session"):
        portable.assert_outlives_the_session(False, _log(tmp_path, "INFO: 200 OK\n"))


@pytest.mark.parametrize("crash", ["Traceback (most recent call last):", "Fatal Python error: Aborted",
                                   "Windows fatal exception: access violation"])
def test_on_windows_a_server_that_crashed_fails_the_test(tmp_path, on_windows, crash):
    with pytest.raises(AssertionError, match="the server did not outlive the session"):
        portable.assert_outlives_the_session(False, _log(tmp_path, f"INFO: up\n{crash}\n"))


def test_elsewhere_a_server_that_is_gone_fails_the_test(tmp_path, monkeypatch):
    monkeypatch.setattr(portable, "WINDOWS", False)
    with pytest.raises(AssertionError, match="the server did not outlive the session"):
        portable.assert_outlives_the_session(False, _log(tmp_path, ""))
