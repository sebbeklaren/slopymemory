"""`install.sh` driven end to end with a fake `uv`, a fake Python and a fake `slopymem` on PATH: the six steps, the
flag parsing, and the verdict after the doctor (the closing line and the exit status). Nothing real is installed;
the fake uv "syncs" by dropping the fake tools into the venv path the script chose."""
import os, shutil, stat, subprocess
from pathlib import Path
import pytest
from portable import WINDOWS

pytestmark = pytest.mark.linux_only            # install.sh, run by bash

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install.sh"

FAKE_UV = '''#!/bin/sh
echo "fake uv $*" >> "$FAKE_LOG"
case "$1 $2" in
  "--version ") echo "uv 0.0.0-fake";;
  "python find") echo "$FAKE_PY";;
  "sync "*) mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"
            cp "$FAKE_PY" "$UV_PROJECT_ENVIRONMENT/bin/python"; cp "$FAKE_SLOPYMEM" "$UV_PROJECT_ENVIRONMENT/bin/slopymem"
            echo "fake sync: $*";;
  *) echo "fake uv: unexpected $*" >&2; exit 1;;
esac
'''
FAKE_PY = '''#!/bin/sh
# the preflight and the import check are `python -c …`: both succeed quietly here, logged with their arguments
echo "fake python $*" >> "$FAKE_LOG"
case "$*" in                          # the install record as read before record-install rewrites it ('' = no key)
  *auto_update*) printf '%s\n' "${FAKE_AUTO:-}";;
  *update_check*) printf '%s\n' "${FAKE_CHECK:-}";;
esac
exit 0
'''
FAKE_SLOPYMEM = '''#!/bin/sh
echo "fake slopymem $*" >> "$FAKE_LOG"
case "$1" in
  doctor) cat "$FAKE_DOCTOR"; grep -q '^FAIL' "$FAKE_DOCTOR" && exit 1 || exit 0;;
  link-command) exit "${FAKE_LINK_RC:-0}";;
  *) exit 0;;
esac
'''
OK_DOCTOR = "ok   python  fine\nok   harnesses  Claude Code: registered\ndoctor: all checks passed\n"
HARNESS_FAIL = "ok   python  fine\nFAIL harnesses    Claude Code: NOT registered  — see SETUP.md#harnesses\ndoctor: 1 check(s) failed\n"
TWO_FAILS = "FAIL postgres     psql not found — see SETUP.md#postgres\nFAIL harnesses    NOT registered — see SETUP.md#harnesses\ndoctor: 2 check(s) failed\n"


@pytest.fixture
def fakes(tmp_path):
    bin_dir = tmp_path / "bin"; bin_dir.mkdir()
    for name, text in (("uv", FAKE_UV), ("fakepy", FAKE_PY), ("fakeslopymem", FAKE_SLOPYMEM)):
        f = bin_dir / name; f.write_text(text); f.chmod(f.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"; log.write_text("")
    doctor = tmp_path / "doctor.txt"
    def run(*args, doctor_text=OK_DOCTOR, extra_env=None, path_first=None):
        doctor.write_text(doctor_text)
        first = f"{path_first}:" if path_first else ""
        env = {**os.environ, "PATH": f"{first}{bin_dir}:{os.environ['PATH']}", "SLOPYMEM_HOME": str(tmp_path / "home"),
               "FAKE_PY": str(bin_dir / "fakepy"), "FAKE_SLOPYMEM": str(bin_dir / "fakeslopymem"),
               "FAKE_DOCTOR": str(doctor), "FAKE_LOG": str(log)}
        env.pop("VIRTUAL_ENV", None)
        env.update(extra_env or {})
        p = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, cwd=ROOT, timeout=60)
        return p.returncode, p.stdout + p.stderr, log.read_text()
    return run


def test_the_script_parses():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0


def test_six_steps_in_order_and_done_when_the_doctor_is_clean(fakes, tmp_path):
    rc, out, calls = fakes("--yes")
    assert rc == 0, out
    steps = [l for l in out.splitlines() if l.startswith("== ")]
    assert [s[:6] for s in steps] == ["== 1/6", "== 2/6", "== 3/6", "== 4/6", "== 5/6", "== 6/6"]
    assert "fake sync: sync --frozen --no-dev --no-editable --reinstall-package slopymemory" in out
    assert "install-postgres --yes" in calls and "install-model --yes" in calls and "doctor" in calls
    assert "register --detected --no-summary --yes" in calls           # --no-summary: step 6's `summary` is the only copy
    assert "fake slopymem summary" in calls
    assert "link-command --installer --yes" in calls                                # slopymem on PATH, asked (here: --yes)
    assert calls.index("link-command") > calls.index("register --detected")
    assert out.rstrip().endswith("Done. Open any project and ask your agent to set up memory.")
    assert (tmp_path / "home" / "venv" / "bin" / "slopymem").exists()


def test_no_harness_skips_step_5_and_a_lone_harnesses_fail_is_still_a_success(fakes):
    rc, out, calls = fakes("--yes", "--postgres=embedded", "--no-harness", doctor_text=HARNESS_FAIL)
    assert rc == 0, out
    assert "register" not in calls and "install-postgres --postgres embedded --yes" in calls
    assert "skipped (--no-harness)" in out and "expected with --no-harness" in out and "Done." not in out


def test_a_doctor_fail_is_the_verdict_not_done(fakes):
    rc, out, _ = fakes("--yes", doctor_text=HARNESS_FAIL)                     # harnesses failed on a run that registered them
    assert rc == 1 and "Installed, but the doctor found 1 problem(s) above" in out and "Done." not in out
    rc, out, _ = fakes("--yes", "--no-harness", doctor_text=TWO_FAILS)          # a second FAIL beside the expected one
    assert rc == 1 and "found 2 problem(s)" in out and "expected with --no-harness" not in out
    assert "The command is" in out                                              # said in every case: the install did happen


def test_a_doctor_that_does_not_reach_its_verdict_is_a_failure(fakes):
    rc, out, _ = fakes("--yes", doctor_text="ok   python  fine\n")            # no `doctor:` line: the run was cut short
    assert rc == 1 and "did not run to its verdict" in out and "Done." not in out


def test_flags_are_checked_before_anything_runs(fakes):
    rc, out, calls = fakes("--postgres")
    assert rc == 2 and "needs a value" in out and calls == ""
    rc, out, calls = fakes("--postgres", "sqlite")
    assert rc == 2 and "system or embedded" in out and calls == ""
    rc, out, calls = fakes("--bogus")
    assert rc == 2 and "unknown flag" in out
    rc, out, calls = fakes("--help")
    assert rc == 0 and "--no-harness" in out and "set -euo" not in out and calls == ""


def test_the_preflight_runs_on_the_bare_interpreter_before_the_sync(fakes):
    """The size question is asked of the interpreter uv found (`uv python find --system`), with -B and the checkout's
    src on the path, BEFORE the sync creates the venv; the import check runs on the venv's python after it."""
    rc, out, calls = fakes("--yes")
    assert rc == 0 and "Python 3.13:" in out
    lines = calls.splitlines()
    find = next(i for i, l in enumerate(lines) if l.startswith("fake uv python find --system 3.13"))
    pre = next(i for i, l in enumerate(lines) if l.startswith("fake python -B -c import sys; sys.path.insert(0, 'src'); from slopymemory.install_steps import preflight"))
    sync = next(i for i, l in enumerate(lines) if l.startswith("fake uv sync --frozen"))
    imp = next(i for i, l in enumerate(lines) if "import slopymemory, agent_memory" in l)
    assert find < pre < sync < imp


def test_ss_missing_refuses_before_step_1_fetches_nothing_and_names_iproute2(tmp_path):
    """The preflight (step 2's check_tools()) already refused a missing `ss` — but only AFTER step 1 had fetched uv
    (curl) and possibly Python 3.13. A container without iproute2 was the counter-example to "stops before
    downloading anything". Proven with a real, curated PATH (not a monkeypatch): only `uname`/`dirname` (what the
    script needs to reach the check) and fake `uv`/`curl` are reachable — `ss` genuinely cannot be found — so step 1
    is provably never entered."""
    tools = tmp_path / "tools"; tools.mkdir()
    for name in ("uname", "dirname"):
        real = shutil.which(name)
        assert real, f"{name} must be a real system tool for this test to set up its curated PATH"
        (tools / name).symlink_to(real)
    bin_dir = tmp_path / "bin"; bin_dir.mkdir()
    log = tmp_path / "calls.log"; log.write_text("")
    logger = '#!/bin/sh\necho "$0 $*" >> "$FAKE_LOG"\nexit 1\n'
    for name in ("uv", "curl"):
        f = bin_dir / name; f.write_text(logger); f.chmod(f.stat().st_mode | stat.S_IEXEC)
    bash = shutil.which("bash")
    assert bash, "bash must be a real system tool for this test to invoke the script by absolute path"
    env = {"PATH": f"{bin_dir}:{tools}", "SLOPYMEM_HOME": str(tmp_path / "home"), "FAKE_LOG": str(log)}
    p = subprocess.run([bash, str(SCRIPT)], capture_output=True, text=True, env=env, cwd=ROOT, timeout=30)
    assert p.returncode == 1
    out = p.stdout + p.stderr
    assert "ss not found" in out and "iproute2" in out and "SETUP.md#servers" in out
    assert "1/6" not in out                                # step 1 never announced
    assert log.read_text() == ""                            # neither the fake uv nor the fake curl was ever invoked


def test_the_install_is_recorded_with_the_daily_check_on_by_default(fakes):
    rc, out, calls = fakes("--yes")
    assert rc == 0, out
    assert f"record-install --source {ROOT} --flags= --update-check yes --auto-update yes" in calls   # --yes: on


def test_no_update_check_and_the_install_flags_are_recorded(fakes):
    rc, out, calls = fakes("--yes", "--postgres=embedded", "--no-harness", "--no-update-check", doctor_text=HARNESS_FAIL)
    assert rc == 0, out
    assert "record-install --source" in calls and "--update-check no" in calls
    assert "--flags=--no-harness --postgres=embedded" in calls


def test_the_question_is_asked_without_yes_and_a_closed_stdin_answers_the_default(fakes):
    rc, out, calls = fakes()
    assert "Check once a day whether a newer slopymemory is out?" in out
    assert "--update-check yes" in calls


def test_help_lists_the_update_check_flag():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True).stdout
    assert "--no-update-check" in out


def _ubin(tmp_path):
    b = tmp_path / "ubin"; b.mkdir(exist_ok=True)
    return b


def test_the_closing_line_names_slopymem_only_when_it_is_ours(fakes, tmp_path):
    b = _ubin(tmp_path)
    (b / "slopymem").symlink_to(tmp_path / "home" / "venv" / "bin" / "slopymem")      # what link-command makes
    rc, out, _ = fakes("--yes", extra_env={"XDG_BIN_HOME": str(b) + "/"}, path_first=str(b))
    assert rc == 0 and "The command is slopymem." in out


def test_the_closing_line_never_names_someone_elses_slopymem(fakes, tmp_path):
    b = _ubin(tmp_path)
    f = b / "slopymem"; f.write_text("#!/bin/sh\necho other tool\n"); f.chmod(0o755)
    rc, out, _ = fakes("--yes", extra_env={"XDG_BIN_HOME": str(b)}, path_first=str(b))
    assert rc == 0 and "The command is slopymem." not in out
    assert f"The command is {tmp_path / 'home' / 'venv'}/bin/slopymem" in out


def test_a_failing_link_step_never_stops_the_install(fakes):
    rc, out, calls = fakes("--yes", extra_env={"FAKE_LINK_RC": "1"})
    assert rc == 0 and "doctor" in calls and out.rstrip().endswith("set up memory.")


AUTO_Q = "Keep slopymemory up to date by itself? It updates after a session ends, backs your stores up first, and tells you what changed. [Y/n]"


def test_the_automatic_update_question_is_asked_and_a_closed_stdin_answers_yes(fakes):
    rc, out, calls = fakes()
    assert AUTO_Q in out and "--update-check yes --auto-update yes" in calls


def test_no_auto_update_records_no_and_asks_nothing(fakes):
    rc, out, calls = fakes("--no-auto-update")
    assert rc == 0, out
    assert "Keep slopymemory up to date" not in out and "--auto-update no" in calls
    assert "--flags= " in calls                                               # a setting, not a recorded flag


def test_an_earlier_answer_stands(fakes):
    rc, out, calls = fakes(extra_env={"FAKE_AUTO": "no", "FAKE_CHECK": "yes"})
    assert "Keep slopymemory up to date" not in out and "--update-check yes --auto-update no" in calls


def test_an_install_without_an_answer_is_asked_and_a_yes_turns_the_check_on(fakes):
    rc, out, calls = fakes(extra_env={"FAKE_CHECK": "no"})                    # an older install that said no to the check
    assert "Check once a day" not in out and AUTO_Q in out
    assert "--update-check yes --auto-update yes" in calls


def test_no_update_check_also_means_no_automatic_update(fakes):
    rc, out, calls = fakes("--yes", "--no-update-check")
    assert "--update-check no --auto-update no" in calls


def test_auto_run_asks_nothing_adds_nothing_new_and_skips_the_summary_and_closing_lines(fakes):
    rc, out, calls = fakes("--auto-run", extra_env={"FAKE_AUTO": "yes", "FAKE_CHECK": "yes"})
    assert rc == 0, out
    assert "[Y/n]" not in out and "--auto-update yes" in calls and "--auto-run" not in calls
    assert "install-postgres --yes" in calls and "install-model --yes" in calls
    assert "register --detected --no-summary --yes --existing-only" in calls
    assert "link-command --installer --yes --existing-only" in calls
    assert "fake slopymem doctor" in calls and "fake slopymem summary" not in calls
    assert "The command is" not in out and "Done." not in out


def test_auto_run_fails_when_the_doctor_finds_a_problem(fakes):
    rc, out, _ = fakes("--auto-run", doctor_text=TWO_FAILS, extra_env={"FAKE_AUTO": "yes", "FAKE_CHECK": "yes"})
    assert rc == 1 and "Installed, but" not in out
    rc, out, _ = fakes("--auto-run", "--no-harness", doctor_text=HARNESS_FAIL, extra_env={"FAKE_AUTO": "yes"})
    assert rc == 0, out                                                     # the expected FAIL of a --no-harness install


def test_help_lists_the_automatic_update_flag():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True).stdout
    assert "--no-auto-update" in out and "--auto-run" not in out             # the internal mode is not a user flag
