"""Measure the embedded Postgres: does it answer on a unix socket in its data dir (design 2a, what Linux does), and
on 127.0.0.1 with a scram-sha-256 password (2b)? One line per step. Exit 0 whatever the answers are; a traceback
means the probe itself is broken. It only touches a temporary directory, under a path with a space and a non-ASCII
letter; a variant that fails there is repeated under a plain ASCII path, to tell the path from the mechanism.

    python scripts/win_pg_probe.py
"""
from __future__ import annotations

import os
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import psycopg

from slopymemory import embedded_pg, platform_ops

PATH_ERRORS = (subprocess.SubprocessError, psycopg.Error, OSError)   # an answer from the system under test
INITDB = ["--encoding=UTF8", "--locale-provider=builtin", "--builtin-locale=C.UTF-8", "--lc-messages=C",
          "--no-instructions"]                                        # as embedded_pg._initdb, auth aside


def one_line(text: object) -> str:
    return " | ".join(line.strip() for line in str(text).splitlines() if line.strip()) or "(no message)"


def say(step: str, result: str) -> None:
    print(f"{step}: {result}", flush=True)


class Failed(Exception):
    """A step answered no; already printed."""


class Cluster:
    def __init__(self, label: str, root: Path) -> None:
        self.label = label
        self.root = root
        self.data = root / "data"
        self.log = root / "server.log"

    def tool(self, name: str, args: list[str], timeout: float = 120) -> tuple[int, str]:
        """One of the wheel's binaries, its output into a file: a server started by it cannot hold a pipe open."""
        out = self.root / f"{name}.out"
        with out.open("wb") as sink:
            done = subprocess.run([str(embedded_pg.BIN / platform_ops.exe(name)), *args], stdin=subprocess.DEVNULL,
                                  stdout=sink, stderr=subprocess.STDOUT, timeout=timeout)
        return done.returncode, out.read_text(encoding="utf-8", errors="replace")

    def step(self, what: str, action) -> object:
        try:
            result = action()
        except (*PATH_ERRORS, Failed) as e:
            say(f"{self.label} {what}", f"FAILED — {one_line(e)}")
            raise Failed from e
        say(f"{self.label} {what}", f"ok{f' — {result}' if result else ''}")
        return result

    def server_log(self) -> str:
        if not self.log.exists():
            return "(no server log)"
        return one_line("\n".join(self.log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]))

    def initdb(self, auth: list[str]) -> None:
        rc, out = self.tool("initdb", ["-D", str(self.data), "-U", embedded_pg.ROLE, *auth, *INITDB])
        if rc:
            raise Failed(f"exit {rc}: {out}")

    def start(self, options: str, captured: bool = False) -> str:
        args = ["-D", str(self.data), "-w", "-t", str(embedded_pg.START_TIMEOUT_S), "-o", options,
                "-l", str(self.log), "start"]
        if not captured:
            rc, out = self.tool("pg_ctl", args)
        else:
            # As embedded_pg._run does it (captured pipes). Popen, not run(): after a timeout run() would wait for
            # the pipes again, without a limit, and they stay open as long as a server that inherited them runs.
            child = subprocess.Popen([str(embedded_pg.BIN / platform_ops.exe("pg_ctl")), *args], text=True,
                                     errors="replace", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
            try:
                stdout, stderr = child.communicate(timeout=embedded_pg.START_TIMEOUT_S + 30)
            except subprocess.TimeoutExpired:
                state = "running" if child.poll() is None else f"exited {child.returncode}"
                child.kill()
                return f"HUNG with captured pipes (pg_ctl {state}); the server may be up, carrying on"
            rc, out = child.returncode, stderr + stdout
        if rc:
            raise Failed(f"exit {rc}: {out} || server log: {self.server_log()}")
        return "returned with captured pipes" if captured else ""

    def stop(self) -> None:
        rc, out = self.tool("pg_ctl", ["-D", str(self.data), "-w", "-t", "30", "-m", "fast", "stop"])
        if rc:
            raise Failed(f"exit {rc}: {out}")

    def stop_if_running(self) -> None:
        if (self.data / "PG_VERSION").exists() and self.tool("pg_ctl", ["-D", str(self.data), "status"])[0] == 0:
            self.step("stop", self.stop)


def query(conninfo: str) -> str:
    with psycopg.connect(conninfo, connect_timeout=10, autocommit=True) as c:
        version = c.execute("show server_version").fetchone()[0]
        c.execute("create extension vector")
        vector = c.execute("select extversion from pg_extension where extname = 'vector'").fetchone()[0]
    return f"server {version}, extension vector {vector}"


def socket_2a(cluster: Cluster, quote, captured: bool) -> None:
    """The product's way: trust auth on a unix socket in the data dir, no TCP listener."""
    cluster.step("initdb", lambda: cluster.initdb(["--auth=trust"]))
    options = f'-h "" -k {quote(str(cluster.data))} -p {embedded_pg.PORT}'
    cluster.step("pg_ctl start", lambda: cluster.start(options, captured))
    say(f"{cluster.label} socket file", "present" if (cluster.data / f".s.PGSQL.{embedded_pg.PORT}").exists() else "absent")
    try:
        cluster.step("connect on the socket + create extension vector",
                     lambda: query(embedded_pg.uri(cluster.data, "postgres")))
    except Failed:
        say(f"{cluster.label} server log", cluster.server_log())
        raise
    cluster.step("stop", cluster.stop)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def tcp_2b(cluster: Cluster) -> None:
    password = secrets.token_urlsafe(24)                             # never printed
    pwfile = cluster.root / "pwfile"
    pwfile.write_text(password + "\n", encoding="ascii", newline="\n")
    cluster.step("initdb", lambda: cluster.initdb(["--auth-local=scram-sha-256", "--auth-host=scram-sha-256",
                                                   f"--pwfile={pwfile}"]))
    pwfile.unlink()
    port = free_port()
    # Elsewhere than Windows the build's default socket directory is a system one, so the socket is switched off.
    options = f"-h 127.0.0.1 -p {port}" + ("" if platform_ops.IS_WINDOWS else ' -k ""')
    cluster.step("pg_ctl start", lambda: cluster.start(options, captured=True))
    base = f"host=127.0.0.1 port={port} user={embedded_pg.ROLE} dbname=postgres"

    def refused() -> str:
        try:
            with psycopg.connect(base, connect_timeout=10):
                pass
        except psycopg.OperationalError as e:
            return f"refused: {one_line(e)}"
        raise Failed("ACCEPTED a connection without a password")

    cluster.step("connect without password", refused)
    cluster.step("connect with password + create extension vector", lambda: query(f"{base} password={password}"))
    cluster.step("stop", cluster.stop)


def attempt(label: str, dirname: str, run) -> bool:
    # Not mkdtemp: on Windows Python 3.13 gives its 0700 an ACL of SYSTEM, Administrators and the owner, and initdb
    # drops the Administrators group of an elevated user (the CI runner), so it could not read its own directory.
    top = Path(tempfile.gettempdir()) / f"pgp-{secrets.token_hex(4)}"
    top.mkdir()
    cluster = Cluster(label, top / dirname)
    try:
        cluster.root.mkdir()
        try:
            run(cluster)
            ok = True
        except Failed:
            ok = False
        finally:
            cluster.stop_if_running()
    finally:
        shutil.rmtree(top, ignore_errors=True)
    say(f"{label} RESULT", "works" if ok else "does not work")
    return ok


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    for name in [n for n in os.environ if n.startswith("PG")]:       # no outside host, password or passfile
        del os.environ[name]
    os.environ["PGPASSFILE"] = str(Path(tempfile.gettempdir()) / f"pgp-no-passfile-{secrets.token_hex(8)}")
    say("wheel", embedded_pg.unavailable_reason() or f"ok — {embedded_pg.BIN}")
    say("psycopg", f"{psycopg.__version__}, libpq {psycopg.pq.version()}, platform {sys.platform}")
    if not embedded_pg.available():
        return
    odd, plain = "pg probe ö", "pg probe"
    # 2a, in order until one works: exactly as embedded_pg runs it today; then with Windows quoting of -k (pg_ctl
    # goes through cmd.exe there, which does not take single quotes off); then the same under an ASCII path.
    quote = (lambda value: f'"{value}"') if platform_ops.IS_WINDOWS else shlex.quote      # no `"` in a Windows name
    if not attempt("2a[as today]", odd, lambda c: socket_2a(c, shlex.quote, captured=True)):
        if not attempt("2a[double quotes]", odd, lambda c: socket_2a(c, quote, captured=False)):
            attempt("2a[double quotes, ascii path]", plain, lambda c: socket_2a(c, quote, captured=False))
    if not attempt("2b", odd, tcp_2b):
        attempt("2b[ascii path]", plain, tcp_2b)


if __name__ == "__main__":
    main()
