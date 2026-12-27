"""`install.ps1`, run by the PowerShell versions found here (Windows PowerShell 5.1 and PowerShell 7 on a Windows
runner): the plan downloads and writes nothing, and a run with no console and no -Yes stops after the plan with
exit 2, never waiting for an answer. Skipped where neither `powershell` nor `pwsh` exists. The file itself is
checked everywhere: pure ASCII, since 5.1 reads a file without a BOM in the machine's ANSI code page."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install.ps1"
SHELLS = [s for s in ("powershell", "pwsh") if shutil.which(s)]
needs_shell = pytest.mark.skipif(not SHELLS, reason="no powershell or pwsh here")
# The shell's own caches, written by PowerShell whatever script it runs (not by install.ps1): on Windows under
# %LOCALAPPDATA%\Microsoft, on Linux (pwsh) under ~/.cache/powershell, ~/.local/share/powershell and ~/.dotnet
SHELL_OWN = {"microsoft", "powershell", ".dotnet"}


def test_install_ps1_is_pure_ascii():
    data = SCRIPT.read_bytes()
    bad = [i for i, b in enumerate(data) if b > 127]
    assert not bad, f"install.ps1 has non-ASCII bytes at {bad[:5]}: Windows PowerShell 5.1 would misread them"


@pytest.fixture
def profile(tmp_path):
    """Every folder the install could write to, empty, under a path with a space and a non-ASCII letter."""
    base = tmp_path / "Åsa prof"
    dirs = {k: base / k for k in ("home", "local", "roaming", "temp")}
    for d in dirs.values():
        d.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SLOPYMEM_", "UV_", "XDG_"))}
    env.update(HOME=str(dirs["home"]), USERPROFILE=str(dirs["home"]), LOCALAPPDATA=str(dirs["local"]),
               APPDATA=str(dirs["roaming"]), TEMP=str(dirs["temp"]), TMP=str(dirs["temp"]))

    def shells(p, d):              # the shell's own, or a folder that only leads to the shell's own
        if any(part.lower() in SHELL_OWN for part in p.relative_to(d).parts):
            return True
        return p.is_dir() and all(shells(c, d) for c in p.iterdir()) and any(True for _ in p.iterdir())

    def written():
        return sorted(str(p.relative_to(base)) for d in dirs.values() for p in d.rglob("*") if not shells(p, d))
    return env, written


def _run(shell, env, *args, timeout=120):
    return subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT), *args],
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
                          env=env, cwd=ROOT, timeout=timeout)


@needs_shell
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("flags", [["-Plan", "-Json"], ["--plan", "--json"]])
def test_plan_downloads_and_writes_nothing(shell, flags, profile):
    env, written = profile
    r = _run(shell, env, *flags)
    assert r.returncode == 0, r.stdout + r.stderr
    plan = json.loads(r.stdout)
    assert plan["schema"] == 1
    assert plan["then"] == "the full plan after the bootstrap"
    b = plan["bootstrap"]
    assert {"uv", "python", "source", "home", "free_bytes", "free_bytes_needed", "blockers"} <= set(b)
    assert b["home"] == str(Path(env["USERPROFILE"]) / ".slopymemory")
    assert b["source"]["lands"] == str(Path(b["home"]) / "src")
    assert b["source"]["from"].endswith(".zip")
    assert written() == []


@needs_shell
@pytest.mark.parametrize("shell", SHELLS)
def test_no_console_and_no_yes_stops_after_the_plan(shell, profile):
    env, written = profile
    r = _run(shell, env, "-NoHarness")
    assert r.returncode == 2, r.stdout + r.stderr
    lines = r.stdout.rstrip().splitlines()
    assert "re-run with -Yes to install" in r.stdout
    assert "-File" in lines[-1] and str(SCRIPT) in lines[-1] and "-Yes" in lines[-1] and "-NoHarness" in lines[-1]
    assert "[y/N]" not in r.stdout
    assert written() == []


@needs_shell
@pytest.mark.parametrize("shell", SHELLS)
def test_the_script_block_forms_need_no_file_and_leave_the_shell_running(shell, profile):
    """`irm <url> | iex` and `& ([scriptblock]::Create((irm <url>))) -Plan -Json`, with the file's text for irm's:
    no execution policy is involved, flags reach the script block, and an exit status never closes the caller's
    shell (it is in $LASTEXITCODE)."""
    env, written = profile
    text = f"(Get-Content -Raw -LiteralPath '{SCRIPT}')"
    def run(cmd):
        return subprocess.run([shell, "-NoProfile", "-Command", cmd], stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="replace", env=env, cwd=ROOT, timeout=120)
    r = run(f"& ([scriptblock]::Create({text})) -Plan -Json; exit $LASTEXITCODE")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout)["schema"] == 1
    r = run(f"{text} | Invoke-Expression; 'the shell is still here'; exit $LASTEXITCODE")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "the shell is still here" in r.stdout
    assert "[scriptblock]::Create((irm https://raw.githubusercontent.com/" in r.stdout
    assert "/slopymemory/v" in r.stdout and "/install.ps1))) -Yes" in r.stdout
    assert written() == []
