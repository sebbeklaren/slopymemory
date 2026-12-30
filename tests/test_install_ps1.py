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
from portable import WINDOWS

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


def _profile(base):
    dirs = {k: base / k for k in ("home", "local", "roaming", "temp")}
    for d in dirs.values():
        d.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SLOPYMEM_", "UV_", "XDG_"))}
    env.update(HOME=str(dirs["home"]), USERPROFILE=str(dirs["home"]), LOCALAPPDATA=str(dirs["local"]),
               APPDATA=str(dirs["roaming"]), TEMP=str(dirs["temp"]), TMP=str(dirs["temp"]))
    if not WINDOWS:                # pwsh on a Linux runner: the processor as Windows names it, else a blocker
        env.setdefault("PROCESSOR_ARCHITECTURE", "AMD64")

    def shells(p, d):              # the shell's own cache, or a folder that only leads to it
        if any(part.lower() in SHELL_OWN for part in p.relative_to(d).parts):
            return True
        return p.is_dir() and all(shells(c, d) for c in p.iterdir()) and any(True for _ in p.iterdir())

    def written():
        return {str(p.relative_to(base)) for d in dirs.values() for p in d.rglob("*") if not shells(p, d)}
    return env, written


@pytest.fixture
def profile(tmp_path, shell):
    """Every folder the install could write to, empty, under a path with a space and a non-ASCII letter. What the
    shell itself writes there with no script (Windows PowerShell 5.1 makes an empty AppData\\Roaming under a
    profile that lacks one) is measured first in a twin profile and not counted against install.ps1."""
    twin_env, twin_written = _profile(tmp_path / "twin" / "Åsa prof")
    subprocess.run([shell, "-NoProfile", "-Command",
                    "Get-Command python, uv -CommandType Application -ErrorAction SilentlyContinue | Out-Null; exit 0"],
                   stdin=subprocess.DEVNULL, capture_output=True, env=twin_env, timeout=120)
    the_shells = twin_written()
    env, written = _profile(tmp_path / "Åsa prof")
    return env, lambda: sorted(written() - the_shells)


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
    # ASCII whatever the console's code page: the home's non-ASCII letter comes as \\u escapes (install.ps1 never
    # switches the console to UTF-8, which Postgres' initdb inherits and then refuses an ANSI path in)
    assert r.stdout.isascii(), r.stdout
    plan = json.loads(r.stdout)
    assert plan["schema"] == 1
    assert plan["then"] == "the full plan after the bootstrap"
    b = plan["bootstrap"]
    assert {"uv", "python", "source", "home", "free_bytes", "free_bytes_needed", "blockers"} <= set(b)
    assert b["home"] == str(Path(env["USERPROFILE"]) / ".slopymemory")
    assert b["source"]["lands"] == str(Path(b["home"]) / "src")
    assert b["source"]["from"].endswith(".zip")
    # the profile's home has an Å: the Postgres programs run from their short path, decided at install
    assert b["notes"] == ["home path is not ASCII: Postgres is run from its short path, checked at install"]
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


@needs_shell
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("form", ["file", "scriptblock"])
@pytest.mark.parametrize("spelling", ["space", "equals"])
@pytest.mark.parametrize("zip_", ["C:\\a release Å\\x.zip", "https://example.invalid/r/x.zip"])
def test_install_sh_spellings_of_postgres_and_source_reach_the_script(shell, form, spelling, zip_, profile):
    """`--postgres embedded` / `--postgres=embedded` and `--source <zip>` / `--source=<zip>`, as install.sh takes
    them, as a file and as a script block: the choice is kept (the re-run line repeats it), never replaced by the
    default or bound positionally to another parameter."""
    env, written = profile
    # a colon (a drive letter's, a URL's): pwsh -File splits `--source=C:\\…` there into two arguments (measured on CI)
    flags = (["--postgres", "embedded", "--source", zip_] if spelling == "space"
             else ["--postgres=embedded", f"--source={zip_}"])
    if form == "file":
        r = _run(shell, env, *flags, "--no-harness")
    else:
        quoted = " ".join("'" + f.replace("'", "''") + "'" for f in [*flags, "--no-harness"])
        cmd = f"& ([scriptblock]::Create((Get-Content -Raw -LiteralPath '{SCRIPT}'))) {quoted}; exit $LASTEXITCODE"
        r = subprocess.run([shell, "-NoProfile", "-Command", cmd], stdin=subprocess.DEVNULL, capture_output=True,
                           encoding="utf-8", errors="replace", env=env, cwd=ROOT, timeout=120)
    assert r.returncode == 2, r.stdout + r.stderr
    last = r.stdout.rstrip().splitlines()[-1]
    assert "-Postgres embedded" in last and f'-Source "{zip_}"' in last and "-NoHarness" in last, last
    assert f"the code: {zip_}" in r.stdout
    assert written() == []


def test_link_command_judges_path_by_the_users_own_not_the_installers():
    """The script puts uv's folder, which is also the command's, on its own PATH: link-command must see the PATH the
    user has, or it never says the folder is missing from it."""
    line = next(l for l in SCRIPT.read_text(encoding="ascii").splitlines() if "'link-command'" in l)
    assert "-Env @{ PATH = $keep.PATH }" in line, line


def test_the_closing_line_looks_for_the_command_file_not_the_venvs_program():
    """`slopymem` on PATH is the `.cmd` in the user's bin folder, never `venv\\Scripts\\slopymem.exe`."""
    text = SCRIPT.read_text(encoding="ascii")
    assert "if (Test-CommandOnPath $keep.PATH) { Write-Host 'The command is slopymem.' }" in text


@needs_shell
@pytest.mark.skipif(not WINDOWS, reason="a .cmd is a program on PATH on Windows only")
@pytest.mark.parametrize("shell", SHELLS)
def test_a_command_file_on_the_users_path_is_recognised(shell, tmp_path):
    bin_dir = tmp_path / "Åsa bin"
    bin_dir.mkdir()
    (bin_dir / "slopymem.cmd").write_text("@echo off\n")
    q = lambda p: str(p).replace("'", "''")
    cmd = (f"$ast = [Management.Automation.Language.Parser]::ParseFile('{q(SCRIPT)}', [ref]$null, [ref]$null); "
           "$f = $ast.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] "
           "-and $n.Name -eq 'Test-CommandOnPath' }, $true); Invoke-Expression $f.Extent.Text; "
           f"$env:XDG_BIN_HOME = '{q(bin_dir)}'; "
           f"\"$(Test-CommandOnPath '{q(bin_dir)}') $(Test-CommandOnPath '{q(tmp_path)}')\"")
    r = subprocess.run([shell, "-NoProfile", "-Command", cmd], stdin=subprocess.DEVNULL, capture_output=True,
                       encoding="utf-8", errors="replace", timeout=120)
    assert r.stdout.split() == ["True", "False"], r.stdout + r.stderr
