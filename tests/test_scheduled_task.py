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
    monkeypatch.setattr(platform_ops, "_scheduler_state", lambda: "running", raising=False)
    monkeypatch.setattr(platform_ops, "_task_start_failed", {}, raising=False)
    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "pythonw.exe").write_bytes(b"")
    monkeypatch.setattr(platform_ops.sys, "executable", str(scripts / "python.exe"))
    return scripts


class FakeSchtasks:
    """Stands in for schtasks.exe: records each call, keeps the registered tasks, and on /Run does what the starter
    would (reads the request, writes the result) unless told the task never starts."""

    def __init__(self, *, create_rc=0, run_rc=0, starts=True, pid=4242, returncode=None, listing="",
                 answers_in="utf-8", list_rc=0):
        self.calls, self.tasks, self.xml = [], {}, {}
        self.create_rc, self.run_rc, self.starts, self.pid, self.returncode = create_rc, run_rc, starts, pid, returncode
        self.listing, self.answers_in, self.list_rc = listing, answers_in, list_rc
        self.folder_cleanups = []

    def __call__(self, args, **kw):
        assert kw.get("creationflags", 0) & 0x08000000, f"a helper program without CREATE_NO_WINDOW: {args}"
        if args[0].lower().endswith("powershell.exe"):             # removes our folder when it is empty
            self.folder_cleanups.append(args)
            return subprocess.CompletedProcess(args, 0, b"", b"")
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
                if request["note"]:
                    platform_ops.note_start(Path(request["note"][0]), request["note"][1])
                Path(request["result"]).write_text(json.dumps({"nonce": request["nonce"], "pid": self.pid,
                                                            "returncode": self.returncode, "done": True}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, b"SUCCESS: Attempted to run the scheduled task.\r\n", b"")
        if verb == "/Query":
            if "/TN" in args:
                name = args[args.index("/TN") + 1]
                if name.endswith("\\"):                              # a folder: its tasks, as the whole listing gives them
                    rows = "".join(l for l in self.listing.splitlines(True) if l.lower().startswith('"' + name.lower()))
                    if self.list_rc or not rows:
                        return subprocess.CompletedProcess(args, 1, b"", b"ERROR: The system cannot find the file specified.\r\n")
                    return subprocess.CompletedProcess(args, 0, rows.encode(), b"")
                if name not in self.tasks:
                    return subprocess.CompletedProcess(args, 1, b"", b"ERROR: The system cannot find the file specified.\r\n")
                return subprocess.CompletedProcess(args, 0, self.tasks[name].encode(self.answers_in, errors="replace"), b"")
            if self.list_rc:
                return subprocess.CompletedProcess(args, self.list_rc, b"", b"ERROR: The task image is corrupt.\r\n")
            return subprocess.CompletedProcess(args, 0, self.listing.encode(), b"")
        if verb == "/Delete":
            name = args[args.index("/TN") + 1]
            if self.tasks.pop(name, None) is None and name.lower() not in self.listing.lower():
                return subprocess.CompletedProcess(args, 1, b"", b"ERROR: The system cannot find the file specified.\r\n")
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
                                       log=log, ready_port=8765, wait_s=60, keep_env=("A",))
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
        assert kw["creationflags"] & 0x08000000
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
    assert "missing" in platform_ops.task_problem(home, "store-repo").what
    platform_ops.popen_outside_session(home, "store-repo", ["srv"], env={}, cwd=tmp_path, log=tmp_path / "s.log",
                                       ready_port=1, wait_s=5)
    assert platform_ops.task_problem(home, "store-repo") is None
    name = platform_ops.task_name(home, "store-repo")
    fake.tasks[name] = fake.tasks[name].replace("pythonw.exe", "pythonw-old.exe")
    assert "pythonw-old.exe" in platform_ops.task_problem(home, "store-repo").what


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
    code = (f"import http.server as h; "
            f"h.HTTPServer(('127.0.0.1', {free_port}), h.SimpleHTTPRequestHandler).serve_forever()")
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


# -- faults a review found: encodings, the request file, repair, removal ------------------------------------------

def _start(tmp_path, home=None, purpose="store-repo", popen=None, **kw):
    return platform_ops.popen_outside_session(home or tmp_path / "home", purpose, ["srv"],
                                              **{"env": {}, "cwd": tmp_path, "log": tmp_path / "s.log", "ready_port": 1,
                                                 "wait_s": 60, "popen": popen or _popen_recording([]), **kw})


@pytest.mark.parametrize("answers_in, oem", [("utf-8", 437), ("utf-16", 437), ("cp850", 850), ("cp437", 437)])
def test_a_healthy_task_under_a_non_ascii_home_has_no_problem_in_any_encoding_schtasks_answers_in(
        tmp_path, windows, monkeypatch, answers_in, oem):
    """CI: under `...\\Åsa` schtasks answered UTF-8 without a BOM, read as code page 437 it said `├àsa`, and the doctor
    called a healthy task broken. A console in the OEM code page may answer in that one."""
    scripts = tmp_path / "Åsa" / "Scripts"; scripts.mkdir(parents=True); (scripts / "pythonw.exe").write_bytes(b"")
    monkeypatch.setattr(platform_ops.sys, "executable", str(scripts / "python.exe"))
    monkeypatch.setattr(platform_ops, "_oem_codepage", lambda: oem)
    monkeypatch.setattr(platform_ops.subprocess, "run", FakeSchtasks(answers_in=answers_in))
    _start(tmp_path, tmp_path / "Åsa")
    assert platform_ops.task_problem(tmp_path / "Åsa", "store-repo") is None


def test_letters_the_console_s_code_page_lacks_do_not_make_a_healthy_task_broken(tmp_path, windows, monkeypatch):
    home = tmp_path / "Жанна"
    scripts = home / "Scripts"; scripts.mkdir(parents=True); (scripts / "pythonw.exe").write_bytes(b"")
    monkeypatch.setattr(platform_ops.sys, "executable", str(scripts / "python.exe"))
    monkeypatch.setattr(platform_ops, "_oem_codepage", lambda: 850)
    fake = FakeSchtasks(answers_in="cp850")                          # every Cyrillic letter comes back as `?`
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    _start(tmp_path, home)
    assert platform_ops.task_problem(home, "store-repo") is None
    name = platform_ops.task_name(home, "store-repo")
    fake.tasks[name] = fake.tasks[name].replace("Scripts", "Old")    # the ASCII part still has to be ours
    assert "runs" in platform_ops.task_problem(home, "store-repo").what


def test_a_broken_task_is_registered_again_without_running_it(tmp_path, windows, monkeypatch):
    home, fake = tmp_path / "home", FakeSchtasks()
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    assert "registered again" in platform_ops.repair_task(home, "postgres")
    assert platform_ops.task_problem(home, "postgres") is None and platform_ops.repair_task(home, "postgres") is None
    assert "/Run" not in fake.verbs() and not list((home / "run").iterdir())
    fake.tasks.clear(); fake.create_rc = 1
    assert "Access is denied" in platform_ops.repair_task(home, "postgres")          # said, not raised


def test_the_request_is_written_last_and_none_is_there_while_the_task_is_registered(tmp_path, windows, monkeypatch):
    fake, seen = FakeSchtasks(), {}
    run_dir = tmp_path / "home" / "run"

    def run(args, **kw):
        seen[args[1]] = sorted(f.name for f in run_dir.glob("*.request.json*"))
        return fake(args, **kw)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    _start(tmp_path)
    assert seen == {"/Create": [], "/Run": ["store-repo.request.json"]}


def test_a_request_that_cannot_be_put_in_place_leaves_nothing_behind(tmp_path, windows, monkeypatch):
    monkeypatch.setattr(platform_ops.subprocess, "run", FakeSchtasks())

    def refuse(src, dst):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(platform_ops.os, "replace", refuse)
    assert _start(tmp_path).pid == 777                               # started directly
    assert not list((tmp_path / "home" / "run").glob("*request*"))


def test_a_start_sweeps_left_requests_but_not_another_start_s_fresh_one(tmp_path, windows, monkeypatch):
    monkeypatch.setattr(platform_ops.subprocess, "run", FakeSchtasks())
    run_dir = tmp_path / "home" / "run"; run_dir.mkdir(parents=True)
    old = time.time() - 3600
    for name, age in (("store-repo.request.json.tmp", None), ("store-gone.request.json", old), ("postgres.request.json", None)):
        (run_dir / name).write_text("{}")
        if age:
            platform_ops.os.utime(run_dir / name, (age, age))
    assert [f.name for f in platform_ops.leftover_requests(tmp_path / "home")] == ["store-gone.request.json"]
    _start(tmp_path)
    assert [f.name for f in run_dir.glob("*request*")] == ["postgres.request.json"]
    platform_ops.sweep_requests(tmp_path / "home")                   # uninstall: every one
    assert not list(run_dir.glob("*request*"))


def test_the_run_folder_is_restricted_at_every_start_and_no_request_is_written_when_it_cannot_be(
        tmp_path, windows, monkeypatch):
    fake = FakeSchtasks()
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    (tmp_path / "home" / "run").mkdir(parents=True)                  # made by a start whose icacls failed

    def refuse(folder):
        raise OSError(f"cannot restrict {folder} to its owner: icacls exited 5")

    monkeypatch.setattr(platform_ops, "restrict_to_owner", refuse)
    assert _start(tmp_path).pid == 777 and "/Run" not in fake.verbs()
    assert "icacls exited 5" in (tmp_path / "s.log").read_text(encoding="utf-8")
    assert not list((tmp_path / "home" / "run").iterdir())


def _request_env(tmp_path, monkeypatch, start):
    fake, seen = FakeSchtasks(returncode=0), []

    def run(args, **kw):
        if args[1] == "/Run":
            request = json.loads(Path(_arguments(fake.tasks[args[3]])[-1]).read_text(encoding="utf-8"))
            seen.append(request["env"])
            if request["stderr"]:
                Path(request["stdout"]).write_bytes(b""); Path(request["stderr"]).write_bytes(b"")
        return fake(args, **kw)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    start()
    return seen[0]


def test_the_request_holds_only_what_the_server_reads_not_the_session_s_keys(tmp_path, windows, monkeypatch):
    env = {"Path": "p", "SYSTEMROOT": "r", "USERPROFILE": "u", "HF_HOME": "h", "HTTPS_PROXY": "x", "AM_DEFAULT_K": "5",
           "SLOPYMEM_HOME": "s", "PGPASSWORD": "needed by libpq", "OMP_NUM_THREADS": "4", "NUMBA_CACHE_DIR": "n", "MINE": "from store.toml",
           "ANTHROPIC_API_KEY": "k", "GITHUB_TOKEN": "k", "HF_TOKEN": "k", "AWS_SECRET_ACCESS_KEY": "k", "EXTRA": "asked for"}
    monkeypatch.setenv("SLOPYMEM_SERVER_ENV", "EXTRA, NOT_SET")
    got = _request_env(tmp_path, monkeypatch, lambda: _start(tmp_path, env=env, keep_env=("MINE",)))
    assert set(env) - set(got) == {"ANTHROPIC_API_KEY", "GITHUB_TOKEN", "HF_TOKEN", "AWS_SECRET_ACCESS_KEY"}


def test_postgres_s_request_holds_the_system_s_variables_alone(tmp_path, windows, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "PGPASSWORD", "AM_DEFAULT_K"):
        monkeypatch.setenv(name, "k")
    got = _request_env(tmp_path, monkeypatch, lambda: platform_ops.run_outside_session(
        tmp_path / "home", "postgres", ["pg_ctl"], timeout=5, note_log=tmp_path / "pg.log"))
    assert "PATH" in {k.upper() for k in got} and not {"ANTHROPIC_API_KEY", "PGPASSWORD", "AM_DEFAULT_K"} & set(got)


def test_a_direct_start_on_windows_passes_the_same_environment_as_the_task_start(tmp_path, windows, monkeypatch):
    """A variable must not work in one start and not in the other."""
    env = {"PATH": "p", "AM_DEFAULT_K": "5", "MINE": "from store.toml", "ANTHROPIC_API_KEY": "k"}
    through_task = _request_env(tmp_path, monkeypatch, lambda: _start(tmp_path, env=env, keep_env=("MINE",)))
    monkeypatch.setattr(platform_ops.subprocess, "run", FakeSchtasks(create_rc=1))
    seen = []
    _start(tmp_path, env=env, keep_env=("MINE",), popen=_popen_recording(seen))
    assert seen[0][1]["env"] == through_task == {k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY"}


def test_postgres_s_direct_start_on_windows_passes_the_same_environment_as_the_task_start(tmp_path, windows, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    start = lambda: platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl"], timeout=5,
                                                     note_log=tmp_path / "pg.log")
    through_task = _request_env(tmp_path, monkeypatch, start)
    fake, seen = FakeSchtasks(create_rc=1), []

    def run(args, **kw):
        if args[0].lower().endswith("schtasks.exe"):
            return fake(args, **kw)
        seen.append(kw.get("env"))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    start()
    assert seen == [through_task] and "ANTHROPIC_API_KEY" not in through_task


def test_a_request_the_starter_took_is_waited_for_and_the_program_is_not_started_twice(tmp_path, windows, monkeypatch):
    import threading
    fake = FakeSchtasks(starts=False)

    def run(args, **kw):
        done = fake(args, **kw)
        if args[1] == "/Run":
            request_file = Path(_arguments(fake.tasks[args[3]])[-1])
            request = json.loads(request_file.read_text(encoding="utf-8"))
            request_file.unlink()                                    # taken; the word comes after TASK_START_S
            threading.Timer(0.8, lambda: Path(request["result"]).write_text(
                json.dumps({"nonce": request["nonce"], "pid": 4242, "returncode": None, "done": False}))).start()
        return done

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    monkeypatch.setattr(platform_ops, "TASK_START_S", 0.2)
    p = _start(tmp_path, popen=lambda *a, **k: pytest.fail("started a second time"))
    assert p.pid == 4242


def test_a_starter_that_took_the_request_and_says_nothing_is_not_waited_for_forever(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks(starts=False)

    def run(args, **kw):
        done = fake(args, **kw)
        if args[1] == "/Run":
            Path(_arguments(fake.tasks[args[3]])[-1]).unlink()
        return done

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    monkeypatch.setattr(platform_ops, "TASK_START_S", 0.2)
    monkeypatch.setattr(platform_ops, "TASK_TAKEN_S", 0.2, raising=False)
    assert _start(tmp_path).pid == 777
    assert "took the request" in (tmp_path / "s.log").read_text(encoding="utf-8")


def test_a_task_that_never_starts_names_the_cause_and_is_not_waited_for_again(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks(starts=False)
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    monkeypatch.setattr(platform_ops, "TASK_START_S", 0.2)
    _start(tmp_path, purpose="store-a")
    assert "logged on" in (tmp_path / "s.log").read_text(encoding="utf-8")
    _start(tmp_path, purpose="store-b", log=tmp_path / "b.log")
    assert fake.verbs().count("/Run") == 1 and "not tried again" in (tmp_path / "b.log").read_text(encoding="utf-8")
    _start(tmp_path, tmp_path / "other")                             # another home is tried
    assert fake.verbs().count("/Run") == 2


def test_a_stopped_task_scheduler_is_not_called_a_missing_task(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks()
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    missing = platform_ops.task_problem(tmp_path, "store-a")
    assert "missing" in missing.what and missing.startable
    monkeypatch.setattr(platform_ops, "_scheduler_state", lambda: "stopped")
    stopped = platform_ops.task_problem(tmp_path, "store-a")
    assert "missing" not in stopped.what and "service" in stopped.what and not stopped.startable
    platform_ops.repair_task(tmp_path, "store-a")
    assert "/Create" not in fake.verbs()


@pytest.mark.skipif(sys.platform != "win32", reason="the real service")
def test_the_task_scheduler_service_reads_as_running():
    assert platform_ops._scheduler_state() == "running"


@pytest.mark.skipif(sys.platform != "win32", reason="the real console")
def test_a_helper_program_has_no_console_window():
    code = "import ctypes; k = ctypes.windll.kernel32; k.GetConsoleWindow.restype = ctypes.c_void_p; print(k.GetConsoleWindow())"
    assert platform_ops._tool([sys.executable, "-c", code], timeout=30).stdout.strip() == b"None"


def test_removing_one_store_s_task_leaves_the_others(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks()
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    for purpose in ("store-a", "store-b"):
        _start(tmp_path, purpose=purpose)
    home = tmp_path / "home"
    assert platform_ops.remove_task(home, "store-a") == platform_ops.task_name(home, "store-a")
    assert list(fake.tasks) == [platform_ops.task_name(home, "store-b")] and not list((home / "run").glob("store-a.*"))
    assert platform_ops.remove_task(home, "store-a") is None         # not there: nothing to do
    assert fake.folder_cleanups


def test_the_listing_asks_for_our_folder_not_every_task_on_the_machine(tmp_path, windows, monkeypatch):
    name = platform_ops.task_name(tmp_path, "postgres")
    fake = FakeSchtasks(listing=f'"{name}","N/A","Ready"\r\n')
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    assert platform_ops.list_tasks(tmp_path) == [name]
    assert [a[1:] for a, _ in fake.calls] == [["/Query", "/TN", "\\slopymemory\\", "/FO", "CSV", "/NH"]]


def test_a_failed_listing_still_removes_the_tasks_whose_names_can_be_told(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks()
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    _start(tmp_path, purpose="store-a"); _start(tmp_path, purpose="postgres")
    fake.list_rc, home = 1, tmp_path / "home"
    assert len(platform_ops.remove_tasks(home, ["store-a", "postgres"])) == 2 and not fake.tasks
    with pytest.raises(OSError) as e:                                # it may be there or not: said by name
        platform_ops.remove_tasks(home, ["store-b"])
    assert f'schtasks /Delete /TN "{platform_ops.task_name(home, "store-b")}" /F' in str(e.value)
    assert "image is corrupt" in str(e.value)


def test_our_empty_folder_goes_with_the_last_task(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks(listing=f'"{platform_ops.task_name(tmp_path, "postgres")}","N/A","Ready"\r\n')
    monkeypatch.setattr(platform_ops.subprocess, "run", fake)
    platform_ops.remove_tasks(tmp_path)
    (args,) = fake.folder_cleanups
    assert "GetTasks(1).Count -eq 0" in args[-1] and "DeleteFolder('slopymemory'" in args[-1]      # only when empty


def test_a_line_with_a_lone_surrogate_never_stops_a_start(tmp_path):
    platform_ops.note_start(tmp_path / "s.log", "bad \udce5 name")
    assert "bad ? name" in (tmp_path / "s.log").read_text(encoding="utf-8")


def test_a_locked_leftover_output_does_not_stop_postgres_s_start(tmp_path, windows, monkeypatch):
    fake = FakeSchtasks(returncode=0)

    def run(args, **kw):
        if args[1] == "/Run":
            request = json.loads(Path(_arguments(fake.tasks[args[3]])[-1]).read_text(encoding="utf-8"))
            Path(request["stdout"]).write_bytes(b"ok"); Path(request["stderr"]).write_bytes(b"")
        return fake(args, **kw)

    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    run_dir = tmp_path / "home" / "run"; run_dir.mkdir(parents=True)
    for name in ("postgres.out", "postgres.old.out"):
        (run_dir / name).write_bytes(b"an earlier start's")
    real = Path.unlink

    def unlink(self, *a, **k):
        if self.read_bytes().startswith(b"an earlier") if self.exists() else False:
            raise PermissionError(13, "used by another process")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    rc, out, _ = platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl"], timeout=5,
                                                  note_log=tmp_path / "pg.log")
    assert (rc, out) == (0, b"ok") and "through the Scheduled Task" in (tmp_path / "pg.log").read_text(encoding="utf-8")


def test_a_task_xml_that_cannot_be_deleted_does_not_start_the_program_twice(tmp_path, windows, monkeypatch):
    monkeypatch.setattr(platform_ops.subprocess, "run", FakeSchtasks())
    real = Path.unlink

    def unlink(self, *a, **k):
        if self.name.endswith(".xml"):
            raise PermissionError(13, "used by another process")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert _start(tmp_path, popen=lambda *a, **k: pytest.fail("started a second time")).pid == 4242


def test_the_starter_keeps_watching_when_something_that_is_not_http_holds_the_port(tmp_path):
    """The server then dies on its bind: its exit code must reach the starting side, which also asks over HTTP."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); s.listen()
        f = _request(tmp_path, [sys.executable, "-c", "import time; time.sleep(1.5); raise SystemExit(7)"],
                     ready_port=s.getsockname()[1])
        assert task_start.main([str(f)]) == 0
    assert _result(tmp_path)["returncode"] == 7


def test_a_home_whose_path_cannot_be_encoded_starts_directly_and_never_raises(tmp_path, windows, monkeypatch):
    monkeypatch.setattr(platform_ops.subprocess, "run", FakeSchtasks())
    assert _start(tmp_path, tmp_path / "bad \udce5 home").pid == 777
    assert "its definition cannot be written" in (tmp_path / "s.log").read_text(encoding="utf-8")


def test_postgres_s_start_line_is_written_before_pg_ctl_opens_the_log(tmp_path, windows, monkeypatch):
    """CI: written after the start, the line raced pg_ctl's `>> log` and was lost without a word (refused while the log
    was held, or overwritten by Postgres's first line). The starter writes it before it starts pg_ctl."""
    note, held = tmp_path / "pg" / "log", []

    class PgCtl:
        pid = 4242

        def poll(self):
            return 0

    def start(args, **kw):
        held.append(note.read_text(encoding="utf-8") if note.exists() else "")       # from here the log is pg_ctl's
        return PgCtl()

    def opening(path):
        if held and Path(path) == note:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return open(path, "ab")

    fake = FakeSchtasks()

    def run(args, **kw):
        if args[1] == "/Run":                                        # the real starter, as the task runs it
            assert task_start.main([_arguments(fake.tasks[args[3]])[-1]]) == 0
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return fake(args, **kw)

    monkeypatch.setattr(platform_ops, "popen_detached", start)
    monkeypatch.setattr(platform_ops, "open_append", opening)
    monkeypatch.setattr(platform_ops, "_open_plain", opening)
    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    assert platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl"], timeout=5, note_log=note)[0] == 0
    line = f"slopymemory: detached start: through the Scheduled Task {platform_ops.task_name(tmp_path / 'home', 'postgres')}\n"
    assert held == [line] and note.read_text(encoding="utf-8") == line


def test_a_starter_that_cannot_start_pg_ctl_leaves_the_direct_start_as_the_last_word(tmp_path, windows, monkeypatch):
    note, fake = tmp_path / "log", FakeSchtasks()

    def refuse(args, **kw):
        raise FileNotFoundError(2, "no such program")

    def run(args, **kw):
        if not args[0].lower().endswith("schtasks.exe"):
            return subprocess.CompletedProcess(args, 0)
        if args[1] == "/Run":
            task_start.main([_arguments(fake.tasks[args[3]])[-1]])
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return fake(args, **kw)

    monkeypatch.setattr(platform_ops, "popen_detached", refuse)
    monkeypatch.setattr(platform_ops.subprocess, "run", run)
    platform_ops.run_outside_session(tmp_path / "home", "postgres", ["pg_ctl"], timeout=5, note_log=note)
    assert "started directly instead" in note.read_text(encoding="utf-8").splitlines()[-1]


@pytest.mark.parametrize("name", ["HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME", "HF_MODULES_CACHE",
                                  "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"])
def test_a_windows_server_looks_for_the_model_where_the_install_put_it(name):
    """huggingface_hub and transformers read these; a server not given one looks in another folder, offline."""
    assert platform_ops._windows_env({name: "x"}, server=True) == {name: "x"}


@pytest.mark.parametrize("name", ["HF_TOKEN", "HF_API_TOKEN", "HF_OIDC_ID_TOKEN", "hf_api_token", "PGP_PASSPHRASE", "PGP_HOME",
                                  "PG_SECRET", "PYTHON_KEYRING_PASSWORD", "TORCH_API_KEY"])
def test_a_secret_does_not_reach_a_windows_server_by_its_prefix_but_does_when_named(name):
    assert platform_ops._windows_env({name: "s"}, server=True) == {}
    assert platform_ops._windows_env({name: "s", "SLOPYMEM_SERVER_ENV": name}, server=True)[name] == "s"
    assert platform_ops._windows_env({name: "s"}, server=True, keep=[name]) == {name: "s"}


@pytest.mark.parametrize("name", ["HF_TOKEN_PATH", "PGPASSWORD", "PGPASSFILE", "PGSSLKEY", "TOKENIZERS_PARALLELISM"])
def test_a_setting_that_only_looks_like_a_secret_or_that_libpq_needs_reaches_a_windows_server(name):
    assert platform_ops._windows_env({name: "x"}, server=True) == {name: "x"}
