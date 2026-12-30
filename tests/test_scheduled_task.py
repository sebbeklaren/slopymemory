"""Store servers and the embedded Postgres started through a per-user Scheduled Task on Windows, so they are children
of the Task Scheduler and not of the session's job object. Linux: the detached start as before, nothing else run.

The Windows side is driven here by patching IS_WINDOWS and standing in for `schtasks.exe`; whether a process
started this way outlives the session is measured in CI (tests/test_launcher.py's `assert_outlives_the_session`
and the e2e-windows job). The starter the task runs (`slopymemory.task_start`) is the same code on both systems and
is run for real here."""
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slopymemory import platform_ops, task_start

BREAKAWAY = 0x01000000
SID = "S-1-5-21-1-2-3-1001"


@pytest.fixture
def windows(monkeypatch, tmp_path):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    for name, value in (("DETACHED_PROCESS", 0x8), ("CREATE_NEW_PROCESS_GROUP", 0x200),
                        ("CREATE_NO_WINDOW", 0x08000000), ("CREATE_BREAKAWAY_FROM_JOB", BREAKAWAY)):
        monkeypatch.setattr(subprocess, name, value, raising=False)
    monkeypatch.setattr(platform_ops, "_oem_codepage", lambda: 65001)
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(platform_ops, "_user_sid", lambda: SID)
    monkeypatch.setattr(platform_ops, "restrict_to_owner", lambda folder: Path(folder).mkdir(parents=True, exist_ok=True))
    if not platform_ops.sys.platform == "win32":         # its Windows branch needs _winapi; the real one is tested apart
        monkeypatch.setattr(platform_ops, "open_append", lambda path: open(path, "ab"))
    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "pythonw.exe").write_bytes(b"")
    monkeypatch.setattr(platform_ops.sys, "executable", str(scripts / "python.exe"))
    return scripts


class FakeSchtasks:
    """Stands in for schtasks.exe: records each call, keeps the registered tasks, and on /Run does what the starter
    would (reads the request, writes the result) unless told the task never starts."""

    def __init__(self, *, create_rc=0, run_rc=0, starts=True, pid=4242, returncode=None, listing=""):
        self.calls, self.tasks, self.xml = [], {}, {}
        self.create_rc, self.run_rc, self.starts, self.pid, self.returncode = create_rc, run_rc, starts, pid, returncode
        self.listing = listing

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        assert args[0].lower().endswith(r"system32\schtasks.exe") and not kw.get("shell")
        verb = args[1]
        if verb == "/Create":
            name, xml_file = args[args.index("/TN") + 1], args[args.index("/XML") + 1]
            data = Path(xml_file).read_bytes()
            assert data.startswith(b"\xff\xfe"), "schtasks reads a task's XML as UTF-16"
            self.xml[name] = data.decode("utf-16")
            if self.create_rc == 0:
                self.tasks[name] = self.xml[name]
            return subprocess.CompletedProcess(args, self.create_rc, b"", b"ERROR: Access is denied.\r\n" if self.create_rc else b"")
        if verb == "/Run":
            name = args[args.index("/TN") + 1]
            if self.run_rc:
                return subprocess.CompletedProcess(args, self.run_rc, b"", b"ERROR: The system cannot find the file specified.\r\n")
            if self.starts:
                request_file = Path(_arguments(self.tasks[name])[-1])
                request = json.loads(request_file.read_text(encoding="utf-8"))
                request_file.unlink()
                Path(request["result"]).write_text(json.dumps({"nonce": request["nonce"], "pid": self.pid,
                                                            "returncode": self.returncode, "done": True}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, b"SUCCESS: Attempted to run the scheduled task.\r\n", b"")
        if verb == "/Query":
            if "/TN" in args:
                name = args[args.index("/TN") + 1]
                if name not in self.tasks:
                    return subprocess.CompletedProcess(args, 1, b"", b"ERROR: The system cannot find the file specified.\r\n")
                return subprocess.CompletedProcess(args, 0, self.tasks[name].encode("utf-16"), b"")
            return subprocess.CompletedProcess(args, 0, self.listing.encode(), b"")
        if verb == "/Delete":
            self.tasks.pop(args[args.index("/TN") + 1], None)
            return subprocess.CompletedProcess(args, 0, b"SUCCESS\r\n", b"")
        raise AssertionError(f"unexpected schtasks call {args}")

    def verbs(self):
        return [a[1] for a, _ in self.calls]


def _arguments(xml: str) -> list[str]:
    """The task's arguments, split as Windows splits `-m slopymemory.task_start <path>` (a path with a space is
    quoted; a backslash is a backslash)."""
    import re
    text = re.search(r"<Arguments>(.*)</Arguments>", xml, re.S)[1]
    text = text.replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    m = re.fullmatch(r"(\S+) (\S+) (.*)", text)
    last = m[3][1:-1] if m[3].startswith('"') and m[3].endswith('"') else m[3]
    return [m[1], m[2], last]


def _popen_recording(seen):
    def popen(args, **kw):
        seen.append((args, kw))
        return types_process()
    return popen


class types_process:
    pid = 777

    def poll(self):
        return None


# -- names -------------------------------------------------------------------------------------------------------

def test_a_task_name_is_in_our_folder_names_its_purpose_and_is_stable_per_home(tmp_path):
    a = platform_ops.task_name(tmp_path / "home", "store-repo")
    assert a.startswith("\\slopymemory\\") and a.endswith("-store-repo")
    assert a == platform_ops.task_name(tmp_path / "home", "store-repo")
    assert a != platform_ops.task_name(tmp_path / "other", "store-repo")         # two homes never share a task
    assert not set(a[len("\\slopymemory\\"):]) & set('\\/:*?"<>|')


# -- the task's definition ---------------------------------------------------------------------------------------

def test_the_task_runs_as_the_user_only_while_logged_on_without_admin_triggers_or_a_time_limit(tmp_path, windows):
    xml = platform_ops.task_xml(tmp_path / "home", "store-repo")
    assert "<UserId>S-1-5-21-1-2-3-1001</UserId>" in xml
    assert "<LogonType>InteractiveToken</LogonType>" in xml and "<RunLevel>LeastPrivilege</RunLevel>" in xml
    assert "<Triggers" not in xml                                  # started on demand only
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml   # the 72 h default would end it
    assert "<MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>" in xml
    assert "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>" in xml
    assert "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>" in xml
    assert "<Priority>5</Priority>" in xml                          # normal; the default 7 is below normal
    assert f"<Command>{windows / 'pythonw.exe'}</Command>" in xml   # no console, so no window
    request = platform_ops.task_paths(tmp_path / "home", "store-repo")["request"]
    assert _arguments(xml) == ["-m", "slopymemory.task_start", str(request)]
    assert f"<WorkingDirectory>{request.parent}</WorkingDirectory>" in xml


def test_the_task_xml_escapes_a_path_with_xml_characters(tmp_path, windows):
    xml = platform_ops.task_xml(tmp_path / "A & <B>", "store-repo")
    assert "A &amp; &lt;B&gt;" in xml and "A & <B>" not in xml


# -- starting through the task -----------------------------------------------------------------------------------

def test_linux_starts_the_server_detached_as_before_and_runs_no_schtasks(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_ops.subprocess, "run", lambda *a, **k: pytest.fail("ran a program"))
    seen = []
    log = tmp_path / "s.log"
    p = platform_ops.popen_outside_session(tmp_path / "home", "store-repo", ["srv"], env={"A": "1"}, cwd=tmp_path,
                                           log=log, ready_port=1, wait_s=5, popen=_popen_recording(seen))
    (args, kw), = seen
    assert args == ["srv"] and kw["env"] == {"A": "1"} and kw["cwd"] == tmp_path and kw["start_new_session"]
    assert kw["stdin"] is subprocess.DEVNULL and kw["stderr"] is subprocess.STDOUT
    assert p.pid == 777 and log.read_bytes() == b""                 # nothing written to the log on Linux
    assert not (tmp_path / "home" / "run").exists()


def test_windows_creates_the_task_runs_it_and_returns_the_started_process(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks(pid=4242)
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    log = tmp_path / "s.log"
    p = platform_ops.popen_outside_session(tmp_path / "home", "store-repo", ["srv", "-m", "x"], env={"A": "1"},
                                           cwd=tmp_path, log=log, ready_port=8765, wait_s=60,
                                           popen=lambda *a, **k: pytest.fail("started directly"))
    assert fake.verbs() == ["/Create", "/Run"]
    create, run = fake.calls[0][0], fake.calls[1][0]
    name = platform_ops.task_name(tmp_path / "home", "store-repo")
    assert create[1:] == ["/Create", "/TN", name, "/XML", create[5], "/F"]
    assert run[1:] == ["/Run", "/TN", name]
    assert p.pid == 4242 and p.poll() is None
    assert f"through the Scheduled Task {name}" in log.read_text(encoding="utf-8")
    run_dir = tmp_path / "home" / "run"
    assert not any(run_dir.glob("*.xml")) and not any(run_dir.glob("*.request.json"))     # nothing left that holds the env


def test_the_request_the_starter_reads_carries_the_command_env_cwd_log_and_port(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks()
    requests = []
    real = fake.__call__

    def run(args, **kw):
        if args[1] == "/Run":
            requests.append(json.loads(Path(_arguments(fake.tasks[args[3]])[-1]).read_text(encoding="utf-8")))
        return real(args, **kw)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    log = tmp_path / "s.log"
    platform_ops.popen_outside_session(tmp_path / "home", "store-repo", ["srv"], env={"A": "Å"}, cwd=tmp_path,
                                       log=log, ready_port=8765, wait_s=60)
    request, = requests
    assert request["args"] == ["srv"] and request["env"] == {"A": "Å"} and request["cwd"] == str(tmp_path)
    assert request["stdout"] == str(log) and request["stderr"] is None and request["ready_port"] == 8765 and request["wait_s"] == 60


def test_a_server_that_died_at_once_reports_its_exit_code(tmp_path, windows, monkeypatch):
    monkeypatch.setattr(platform_ops.subprocess, "run", FakeSchtasks(returncode=3))
    p = platform_ops.popen_outside_session(tmp_path / "home", "store-repo", ["srv"], env={}, cwd=tmp_path,
                                           log=tmp_path / "s.log", ready_port=1, wait_s=60)
    assert p.poll() == 3 and p.returncode == 3


@pytest.mark.parametrize("fake, said", [
    (FakeSchtasks(create_rc=1), "Access is denied."),
    (FakeSchtasks(run_rc=1), "cannot find the file"),
    (FakeSchtasks(starts=False), "did not start within"),
])
def test_a_task_that_cannot_be_used_falls_back_to_the_detached_start_and_says_which(tmp_path, windows, monkeypatch,
                                                                                    fake, said):
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    monkeypatch.setattr(platform_ops, "TASK_START_S", 0.3)
    seen = []
    log = tmp_path / "s.log"
    p = platform_ops.popen_outside_session(tmp_path / "home", "store-repo", ["srv"], env={}, cwd=tmp_path,
                                           log=log, ready_port=1, wait_s=60, popen=_popen_recording(seen))
    assert p.pid == 777 and seen[0][0] == ["srv"]
    text = log.read_text(encoding="utf-8")
    assert "Scheduled Task" in text and said in text and "started directly instead" in text
    assert "detached start: broke away" in text                     # popen_detached's own line follows
    assert not any((tmp_path / "home" / "run").glob("*.request.json"))   # a late task finds no request and starts nothing


def test_no_pythonw_falls_back_and_says_so(tmp_path, windows, monkeypatch):
    (windows / "pythonw.exe").unlink()
    monkeypatch.setattr(platform_ops.subprocess, "run", lambda *a, **k: pytest.fail("ran schtasks"))
    log = tmp_path / "s.log"
    platform_ops.popen_outside_session(tmp_path / "home", "store-repo", ["srv"], env={}, cwd=tmp_path, log=log,
                                       ready_port=1, wait_s=60, popen=_popen_recording([]))
    assert "pythonw.exe" in log.read_text(encoding="utf-8")


def test_running_a_tool_through_the_task_returns_its_code_and_output(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks(returncode=0)
    real = fake.__call__

    def run(args, **kw):
        if args[1] == "/Run":
            request = json.loads(Path(_arguments(fake.tasks[args[3]])[-1]).read_text(encoding="utf-8"))
            Path(request["stdout"]).write_bytes(b"server started\n")
            Path(request["stderr"]).write_bytes(b"")
            assert request["ready_port"] is None
        return real(args, **kw)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    note = tmp_path / "pg.log"
    rc, out, err = platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl", "start"],
                                                    timeout=5, note_log=note)
    assert (rc, out, err) == (0, b"server started\n", b"")
    assert "through the Scheduled Task" in note.read_text(encoding="utf-8")
    assert not list((tmp_path / "home" / "run").glob("postgres.*"))


def test_running_a_tool_on_linux_is_a_plain_run(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", False)
    rc, out, err = platform_ops.run_outside_session(tmp_path / "home", "postgres",
                                                    [sys.executable, "-c", "import sys; print('o'); sys.stderr.write('e'); sys.exit(4)"],
                                                    timeout=30, note_log=tmp_path / "pg.log")
    assert rc == 4 and out.strip() == b"o" and err == b"e" and not (tmp_path / "pg.log").exists()


def test_running_a_tool_falls_back_to_a_plain_run_when_the_task_cannot_be_used(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks(create_rc=1)
    plain = []

    def run(args, **kw):
        if args[0].lower().endswith("schtasks.exe"):
            return fake(args, **kw)
        plain.append(args)
        kw["stdout"].write(b"ok")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    note = tmp_path / "pg.log"
    rc, out, _ = platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl", "start"], timeout=5,
                                                  note_log=note)
    assert plain == [["pg_ctl", "start"]] and (rc, out) == (0, b"ok")
    assert "started directly instead" in note.read_text(encoding="utf-8")


# -- uninstall and the doctor ------------------------------------------------------------------------------------

def test_removing_the_tasks_deletes_this_home_s_tasks_only(tmp_path, windows, monkeypatch):
    home = tmp_path / "home"
    ours = [platform_ops.task_name(home, "store-repo"), platform_ops.task_name(home, "postgres")]
    other = platform_ops.task_name(tmp_path / "other", "store-repo")
    listing = "".join(f'"{n}","N/A","Ready"\r\n' for n in [*ours, other, "\\Microsoft\\Windows\\Defrag\\ScheduledDefrag"])
    listing = listing.replace(ours[1], ours[1].upper())             # Windows names ignore case
    fake = FakeSchtasks(listing=listing)
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    removed = platform_ops.remove_tasks(home)
    assert removed == [ours[0], ours[1].upper()]
    deleted = [a[a.index("/TN") + 1] for a, _ in fake.calls if a[1] == "/Delete"]
    assert deleted == removed and all(a[-1] == "/F" for a, _ in fake.calls if a[1] == "/Delete")


def test_removing_the_tasks_is_nothing_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_ops.subprocess, "run", lambda *a, **k: pytest.fail("ran a program"))
    assert platform_ops.remove_tasks(tmp_path) == []


def test_removing_the_tasks_fails_loudly_when_one_cannot_be_deleted(tmp_path, windows, monkeypatch):
    name = platform_ops.task_name(tmp_path, "store-repo")

    def run(args, **kw):
        if args[1] == "/Query":
            return subprocess.CompletedProcess(args, 0, f'"{name}","N/A","Ready"\r\n'.encode(), b"")
        return subprocess.CompletedProcess(args, 1, b"", b"ERROR: Access is denied.\r\n")

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    with pytest.raises(OSError, match="Access is denied"):
        platform_ops.remove_tasks(tmp_path)


def test_a_task_problem_names_a_missing_and_a_stale_task_and_none_for_ours(tmp_path, windows, monkeypatch):
    home = tmp_path / "home"
    fake = FakeSchtasks()
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    assert "missing" in platform_ops.task_problem(home, "store-repo")
    platform_ops.popen_outside_session(home, "store-repo", ["srv"], env={}, cwd=tmp_path, log=tmp_path / "s.log",
                                       ready_port=1, wait_s=5)
    assert platform_ops.task_problem(home, "store-repo") is None
    name = platform_ops.task_name(home, "store-repo")
    fake.tasks[name] = fake.tasks[name].replace("pythonw.exe", "pythonw-old.exe")
    assert "pythonw-old.exe" in platform_ops.task_problem(home, "store-repo")


def test_a_task_problem_is_none_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_ops.subprocess, "run", lambda *a, **k: pytest.fail("ran a program"))
    assert platform_ops.task_problem(tmp_path, "store-repo") is None


# -- the starter the task runs (the same code on both systems; run for real) ------------------------------------

def _request(tmp_path, args, **kw):
    request = {"nonce": "n1", "args": args, "env": None, "cwd": str(tmp_path), "stdout": str(tmp_path / "out.log"),
            "stderr": None, "ready_port": None, "wait_s": 30, "result": str(tmp_path / "r.json"), **kw}
    f = tmp_path / "x.request.json"
    f.write_text(json.dumps(request), encoding="utf-8")
    return f


def _result(tmp_path):
    return json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))


def test_the_starter_runs_the_command_waits_for_its_exit_and_records_its_code(tmp_path):
    f = _request(tmp_path, [sys.executable, "-c", "print('hello'); raise SystemExit(5)"])
    assert task_start.main([str(f)]) == 0
    r = _result(tmp_path)
    assert r["nonce"] == "n1" and r["returncode"] == 5 and r["done"] and r["pid"] > 0
    assert "hello" in (tmp_path / "out.log").read_text(encoding="utf-8")
    assert not f.exists()                                           # the request holds an environment: read, then gone


def test_the_starter_leaves_once_the_port_answers_and_the_server_keeps_running(tmp_path, free_port):
    code = (f"import socket, time; s = socket.socket(); s.bind(('127.0.0.1', {free_port})); s.listen(); "
            f"time.sleep(30)")
    f = _request(tmp_path, [sys.executable, "-c", code], ready_port=free_port)
    t0 = time.monotonic()
    assert task_start.main([str(f)]) == 0
    assert time.monotonic() - t0 < 20
    r = _result(tmp_path)
    assert r["returncode"] is None and r["done"] and r["ready"]
    try:
        socket.create_connection(("127.0.0.1", free_port), timeout=2).close()     # still there, still listening
    finally:
        platform_ops.stop_process(r["pid"])


def test_the_starter_records_a_command_that_cannot_start(tmp_path):
    f = _request(tmp_path, [str(tmp_path / "no-such-program")])
    assert task_start.main([str(f)]) == 1
    r = _result(tmp_path)
    assert r["done"] and r["pid"] is None and "no-such-program" in r["error"]


def test_the_starter_does_nothing_when_its_request_was_taken_back(tmp_path):
    assert task_start.main([str(tmp_path / "gone.request.json")]) == 1
    assert not (tmp_path / "r.json").exists()


def test_the_starter_writes_stderr_to_its_own_file_when_asked(tmp_path):
    f = _request(tmp_path, [sys.executable, "-c", "import sys; sys.stderr.write('bad')"], stderr=str(tmp_path / "err"))
    task_start.main([str(f)])
    assert (tmp_path / "err").read_text() == "bad"


def test_the_starter_retries_a_result_the_starting_side_is_reading(tmp_path, monkeypatch):
    """Windows refuses to replace a file another process has open (the starting side polls the result): the starter
    tries again instead of ending without a word."""
    real, refused = task_start.os.replace, []

    def replace(src, dst):
        if not refused:
            refused.append(dst)
            raise PermissionError(13, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(task_start.os, "replace", replace)
    f = _request(tmp_path, [sys.executable, "-c", "pass"])
    assert task_start.main([str(f)]) == 0
    assert refused and _result(tmp_path)["returncode"] == 0


def test_a_task_started_server_can_be_killed_and_waited_for_as_a_popen_can(tmp_path, monkeypatch):
    """Callers holding the handle `spawn_detached` returns (tests that end their own children) use kill() and wait():
    a TaskStarted ends the process by its pid (platform_ops.stop_process) and waits for it to be gone."""
    result = tmp_path / "r.json"
    result.write_text(json.dumps({"nonce": "n", "pid": 4242, "returncode": None, "done": True}), encoding="utf-8")
    p = platform_ops.TaskStarted(result, "n", 4242)
    stopped, alive = [], [True]
    monkeypatch.setattr(platform_ops, "stop_process", lambda pid: (stopped.append(pid), alive.clear()))
    monkeypatch.setattr(platform_ops, "_gone", lambda pid: not alive)
    p.kill()
    assert stopped == [4242] and p.wait(5) is None
    monkeypatch.setattr(platform_ops, "stop_process", lambda pid: (_ for _ in ()).throw(ProcessLookupError(pid)))
    p.kill()                                                         # already gone: nothing to say
    alive.append(True)
    with pytest.raises(subprocess.TimeoutExpired):
        p.wait(0.3)


def test_a_start_line_that_cannot_be_written_append_only_is_written_plainly_and_never_stops_the_start(
        tmp_path, windows, monkeypatch):
    """CI: right after `pg_ctl start` through the task, opening Postgres's own log append-only (FILE_APPEND_DATA)
    was refused with WinError 32 while postgres held it, and that error ended `install-postgres`. The line is then
    written as Python's "ab" writes it (which postgres's handle allows), naming the refusal; a line that cannot be
    written at all is skipped: the start itself succeeded."""
    fake = FakeSchtasks(returncode=0)
    real = fake.__call__

    def run(args, **kw):
        if args[1] == "/Run":
            req = json.loads(Path(_arguments(fake.tasks[args[3]])[-1]).read_text(encoding="utf-8"))
            Path(req["stdout"]).write_bytes(b""); Path(req["stderr"]).write_bytes(b"")
        return real(args, **kw)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    note = tmp_path / "pg.log"

    def refused(path):
        if Path(path) == note:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return open(path, "ab")

    monkeypatch.setattr(platform_ops, "open_append", refused)
    rc, _, _ = platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl", "start"], timeout=5,
                                                note_log=note)
    text = note.read_text(encoding="utf-8")
    assert rc == 0 and "through the Scheduled Task" in text and "append-only open refused" in text
    monkeypatch.setattr(platform_ops, "_open_plain", lambda path: (_ for _ in ()).throw(PermissionError(13, "no")))
    note.unlink()
    rc, _, _ = platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl", "start"], timeout=5,
                                                note_log=note)
    assert rc == 0 and not note.exists()
