"""`install.sh --plan --json`: everything an install would do, reported before it does anything — so a harness can
show a consent screen built only from what the installer itself says."""
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slopymemory import install_plan, install_steps, platform_ops
from slopymemory.harnesses import Harness, OFFER_LINE
from portable import WINDOWS

ROOT = Path(__file__).resolve().parent.parent


def _tree(root: Path) -> set:
    return {p.relative_to(root) for p in root.rglob("*")} if root.exists() else set()


def _harness(tmp_path, *, registered=False, line_present=False, detected=True) -> Harness:
    f = tmp_path / "AGENT_RULES.md"
    if line_present:
        f.write_text(f"\n# slopymemory\n{OFFER_LINE}\n")
    return Harness(id="h1", name="Harness One", detect=lambda: detected, registered=lambda lp: registered,
                   register_cmd=lambda lp: ["h1", "mcp", "add", "slopymemory", lp], config_hint="~/.h1/config.json",
                   instructions_file=lambda: f)


@pytest.fixture
def quiet(monkeypatch):
    """No network, a roomy disk, the system tool present: each test changes only what it is about."""
    monkeypatch.setattr(install_steps, "remote_size", lambda url: None)
    monkeypatch.setattr(install_steps, "free_bytes", lambda path: 100 * 2**30)
    monkeypatch.setattr(install_steps, "check_tools", lambda: (True, "ss found"))
    monkeypatch.setattr(install_steps, "weights_complete", lambda model, rev: None)
    monkeypatch.setattr(platform_ops, "long_paths_enabled", lambda: True)   # the runner's registry is not the subject


@pytest.fixture
def as_linux(monkeypatch):
    """For what only Linux's plan says: on a Windows runner, plan as Linux does."""
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", False)
    monkeypatch.setattr(install_plan.platform, "system", lambda: "Linux")


@pytest.fixture
def as_windows(monkeypatch, tmp_path):
    """Plan as Windows does, on either system."""
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(install_plan.platform, "system", lambda: "Windows")
    monkeypatch.setattr(install_plan.platform, "machine", lambda: "AMD64")
    for v in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_BIN_DIR", "XDG_BIN_HOME", "XDG_DATA_HOME",
              "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))


def _plan(tmp_path, known, **kw):
    home = tmp_path / "home"
    return install_plan.plan(home / "venv", home, known=known, cache=None, **kw)


def test_a_detected_unregistered_harness_lists_its_exact_command_and_the_line(tmp_path, quiet):
    h = _harness(tmp_path)
    p = _plan(tmp_path, [h])
    lp = str(platform_ops.venv_program(tmp_path / "home" / "venv", "slopymem-mcp"))
    assert p["harnesses"] == [{"id": "h1", "name": "Harness One", "registered": False,
                               "config": "~/.h1/config.json", "instructions_file": str(tmp_path / "AGENT_RULES.md"),
                               "session_hook_file": None,
                               "changes": [f"run: h1 mcp add slopymemory {lp}",
                                           f"add one line to {tmp_path / 'AGENT_RULES.md'}"]}]


def test_a_registered_harness_with_its_line_changes_nothing(tmp_path, quiet):
    p = _plan(tmp_path, [_harness(tmp_path, registered=True, line_present=True)])
    assert p["harnesses"][0]["registered"] is True and p["harnesses"][0]["changes"] == []


def test_an_undetected_harness_is_not_listed(tmp_path, quiet):
    assert _plan(tmp_path, [_harness(tmp_path, detected=False)])["harnesses"] == []


def test_no_harness_lists_no_harness_changes(tmp_path, quiet):
    assert _plan(tmp_path, [_harness(tmp_path)], harness=False)["harnesses"] == []


def test_the_plan_names_the_downloads_and_the_space(tmp_path, quiet):
    p = _plan(tmp_path, [])
    what = {d["what"]: d for d in p["downloads"]}
    assert what["packages"]["bytes"] > 0
    assert "model" in what and what["model"]["bytes"] is None and "0.5 GB" in what["model"]["note"]
    assert p["free_bytes_needed"] == install_steps.MIN_FREE_BYTES and p["free_bytes"] == 100 * 2**30
    assert p["blockers"] == [] and p["unattended_flag"] == "--yes" and p["schema"] == 1


def test_a_cached_model_is_not_a_download(tmp_path, quiet, monkeypatch):
    monkeypatch.setattr(install_steps, "weights_complete", lambda model, rev: tmp_path)
    assert "model" not in {d["what"] for d in _plan(tmp_path, [])["downloads"]}


def test_too_little_space_and_a_missing_tool_are_blockers(tmp_path, quiet, monkeypatch):
    monkeypatch.setattr(install_steps, "free_bytes", lambda path: 2**30)
    monkeypatch.setattr(install_steps, "check_tools", lambda: (False, "ss not found"))
    blockers = _plan(tmp_path, [])["blockers"]
    assert any("ss not found" in b for b in blockers) and any("GB" in b for b in blockers)


def test_the_postgres_choice_follows_the_flag(tmp_path, quiet):
    assert _plan(tmp_path, [], postgres="system")["postgres"]["choice"] == "system"
    emb = _plan(tmp_path, [], postgres="embedded")["postgres"]
    assert emb["choice"] == "embedded" and str(tmp_path / "home" / "pg") in emb["writes"]


def test_the_plan_writes_nothing(tmp_path, quiet):
    before = _tree(tmp_path)
    _plan(tmp_path, [_harness(tmp_path)])
    assert _tree(tmp_path) == before


@pytest.mark.skipif(sys.platform != "linux", reason="the installer is Linux only")
def test_install_sh_plan_json_prints_one_object_and_changes_nothing(tmp_path):
    home = tmp_path / "h"; home.mkdir()
    env = {**os.environ, "HOME": str(home), "SLOPYMEM_HOME": str(home / ".slopymemory"),
           "SLOPYMEM_PLAN_OFFLINE": "1"}
    before = _tree(home)
    r = subprocess.run(["bash", "install.sh", "--plan", "--json", "--no-harness"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    p = json.loads(r.stdout)
    assert p["schema"] == 1 and p["home"] == str(home / ".slopymemory") and p["harnesses"] == []
    assert _tree(home) == before


def test_the_plan_says_what_the_daily_update_check_sends(tmp_path, quiet, as_linux):
    on = _plan(tmp_path, [])["update_check"]
    assert on["enabled"] is True and "git ls-remote" in on["note"]
    assert _plan(tmp_path, [], update_check=False)["update_check"]["enabled"] is False


# ---- review fixes: the plan must name everything the install does --------------------------------------------------

from slopymemory.harnesses import LEGACY_NAME, TRIGGER_PREFIX, trigger_line


def _named(tmp_path, name, *, line=None):
    f = tmp_path / "RULES.md"
    if line is not None:
        f.write_text(f"\n# slopymemory\n{line}\n")
    return Harness(id="h1", name="Harness One", detect=lambda: True, registered=lambda lp: True,
                   register_cmd=lambda lp: ["h1", "mcp", "add", "slopymemory", lp], config_hint="~/.h1/config.json",
                   instructions_file=lambda: f, registered_as=lambda lp: name,
                   unregister_cmd=lambda n: ["h1", "mcp", "remove", n])


def test_a_legacy_name_lists_the_rename_commands(tmp_path, quiet):
    h = _named(tmp_path, LEGACY_NAME, line=trigger_line(LEGACY_NAME))
    changes = _plan(tmp_path, [h])["harnesses"][0]["changes"]
    assert any(c.startswith("run: h1 mcp add slopymemory") for c in changes)
    assert "run: h1 mcp remove memory" in changes


def test_a_users_own_name_with_its_line_changes_nothing(tmp_path, quiet):
    h = _named(tmp_path, "mymem", line=trigger_line("mymem"))
    assert _plan(tmp_path, [h])["harnesses"][0]["changes"] == []


def test_a_stale_line_is_replaced_not_added(tmp_path, quiet):
    h = _named(tmp_path, "slopymemory", line=TRIGGER_PREFIX + " an older wording")
    assert _plan(tmp_path, [h])["harnesses"][0]["changes"] == [f"replace the slopymemory line in {tmp_path / 'RULES.md'}"]


def test_each_harness_names_its_config_and_instructions_file(tmp_path, quiet):
    e = _plan(tmp_path, [_harness(tmp_path)])["harnesses"][0]
    assert e["config"] == "~/.h1/config.json" and e["instructions_file"] == str(tmp_path / "AGENT_RULES.md")


def test_only_python_3_14_means_3_13_is_downloaded_and_its_links_written(tmp_path, quiet, monkeypatch):
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(tmp_path / "uvpy"))
    monkeypatch.setattr(install_plan, "_python_version", lambda exe: (3, 14))
    monkeypatch.setattr(install_plan.shutil, "which", lambda n: "/usr/bin/" + n if n in ("python3", "python3.14", "uv") else None)
    p = _plan(tmp_path, [])
    assert "python" in {d["what"] for d in p["downloads"]}
    assert str(tmp_path / "uvpy") in p["writes"] and str(Path.home() / ".local" / "bin") in p["writes"]


def test_a_3_13_named_python3_is_found(tmp_path, quiet, monkeypatch):
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(tmp_path / "uvpy"))
    monkeypatch.setattr(install_plan, "_python_version", lambda exe: (3, 13))
    monkeypatch.setattr(install_plan.shutil, "which", lambda n: "/usr/bin/" + n if n in ("python3", "uv") else None)
    assert "python" not in {d["what"] for d in _plan(tmp_path, [])["downloads"]}


def test_no_uv_names_the_installers_receipt_folder(tmp_path, quiet, as_linux, monkeypatch):
    monkeypatch.setattr(install_plan.shutil, "which", lambda n: None if n == "uv" else "/usr/bin/" + n)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert str(Path.home() / ".config" / "uv") in _plan(tmp_path, [])["writes"]


def test_not_linux_and_no_curl_without_uv_are_blockers(tmp_path, quiet, as_linux, monkeypatch):
    monkeypatch.setattr(install_plan.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(install_plan.shutil, "which", lambda n: None if n in ("uv", "curl") else "/usr/bin/" + n)
    blockers = " ".join(_plan(tmp_path, [])["blockers"])
    assert "Linux" in blockers and "curl" in blockers


def test_cached_weights_without_their_code_repo_still_download_the_code(tmp_path, quiet, monkeypatch):
    snap = tmp_path / "weights"; snap.mkdir()
    (snap / "config.json").write_text('{"auto_map": {"AutoModel": "org/code-repo--modeling.Model"}}')
    monkeypatch.setattr(install_steps, "weights_complete", lambda model, rev: snap)
    monkeypatch.setattr(install_steps, "local_snapshot", lambda repo, rev: None)
    what = {d["what"]: d for d in _plan(tmp_path, [])["downloads"]}
    assert "model" not in what and "org/code-repo" in what["model code"]["note"]


def test_the_hub_cache_fallback_honours_xdg_cache_home(tmp_path, monkeypatch):
    for v in ("HF_HUB_CACHE", "HF_HOME"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert install_steps.hub_cache_from_env() == tmp_path / "xdg" / "huggingface" / "hub"


@pytest.mark.parametrize("names", [("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME"),
                                   ("HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME"), ("HF_HOME", "XDG_CACHE_HOME"),
                                   ("XDG_CACHE_HOME",)])
def test_the_hub_cache_fallback_finds_the_folder_huggingface_hub_uses(tmp_path, monkeypatch, names):
    """The first name set wins, as in huggingface_hub itself, which is asked in a fresh process."""
    for v in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(v, raising=False)
    for v in names:
        monkeypatch.setenv(v, str(tmp_path / v))
    said = subprocess.run([sys.executable, "-c", "from huggingface_hub.constants import HF_HUB_CACHE; print(ascii(HF_HUB_CACHE))"],
                          capture_output=True, text=True, check=True).stdout
    assert install_steps.hub_cache_from_env() == Path(ast.literal_eval(said))


def test_a_failure_while_planning_is_reported_as_json_not_a_traceback(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise PermissionError("RULES.md: permission denied")
    monkeypatch.setattr(install_plan, "plan", boom)
    code = install_plan.main([str(tmp_path / "venv"), str(tmp_path), "1", "", "", ""])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["schema"] == 1 and "permission denied" in out["blockers"][0]


def test_unknown_package_sizes_mark_the_total_incomplete(tmp_path, quiet):
    pk = next(d for d in _plan(tmp_path, [])["downloads"] if d["what"] == "packages")
    assert pk["unknown_size"] and pk["bytes_complete"] is False


def _hook_harness(tmp_path, *, hook_present=False) -> Harness:
    from slopymemory.harnesses import claude_hook
    settings = tmp_path / "settings.json"
    if hook_present:
        claude_hook.ensure(settings, claude_hook.command(str(platform_ops.venv_program(tmp_path / "home" / "venv", "slopymem"))))
    h = _harness(tmp_path, registered=True, line_present=True)
    h.session_hook = lambda: settings
    return h


def test_a_harness_that_takes_hooks_lists_the_session_hook(tmp_path, quiet):
    p = _plan(tmp_path, [_hook_harness(tmp_path)])
    entry = p["harnesses"][0]
    assert entry["session_hook_file"] == str(tmp_path / "settings.json")
    from slopymemory.harnesses import claude_hook
    command = claude_hook.command(str(platform_ops.venv_program(tmp_path / 'home' / 'venv', 'slopymem')))   # quoted on Windows
    assert entry["changes"] == [f"add a SessionStart hook to {tmp_path / 'settings.json'} running {command} "
                                "(prints one line when a session starts in a folder with no memory store)"]


def test_a_present_session_hook_changes_nothing_and_a_harness_without_hooks_has_none(tmp_path, quiet):
    p = _plan(tmp_path, [_hook_harness(tmp_path, hook_present=True)])
    assert p["harnesses"][0]["changes"] == []
    p = _plan(tmp_path, [_harness(tmp_path, registered=True, line_present=True)])
    assert p["harnesses"][0]["session_hook_file"] is None


def test_the_plan_names_the_command_link_and_its_folder(tmp_path, quiet, monkeypatch):
    b = tmp_path / "ubin"
    monkeypatch.setenv("XDG_BIN_HOME", str(b))
    monkeypatch.setenv("PATH", "/usr/bin")
    p = _plan(tmp_path, [])
    assert p["command_link"] == {"path": str(b / platform_ops.command_file("slopymem")), "target": str(platform_ops.venv_program(tmp_path / "home" / "venv", "slopymem")),
                                 "state": "absent", "on_path": False}
    assert str(b) in p["writes"]


def test_the_plan_says_whether_slopymemory_will_update_itself(tmp_path, quiet, as_linux):
    on = _plan(tmp_path, [])["auto_update"]                                     # no record: the question's default, yes
    assert on == {"enabled": True, "note": "after a session ends: newest release tag, stores backed up first, nothing "
                                           "new added to other programs. Off: --no-auto-update"}
    assert _plan(tmp_path, [], auto_update=False)["auto_update"]["enabled"] is False
    home = tmp_path / "home"; home.mkdir()
    (home / "install.toml").write_text('source = "/x"\nauto_update = false\n')    # an earlier answer stands
    assert _plan(tmp_path, [])["auto_update"]["enabled"] is False
    (home / "install.toml").write_text('source = "/x"\n')                         # never asked yet: asked, default yes
    assert _plan(tmp_path, [])["auto_update"]["enabled"] is True


def test_main_takes_the_automatic_update_answer_as_its_sixth_argument(tmp_path, quiet, as_linux, monkeypatch, capsys):
    monkeypatch.setenv("SLOPYMEM_PLAN_OFFLINE", "1")
    monkeypatch.setattr(install_plan, "_packages", lambda lock, cache: {"what": "packages", "bytes": 0})
    for arg, want in (("no", False), ("yes", True), ("", True)):
        assert install_plan.main([str(tmp_path / "venv"), str(tmp_path / "home"), "0", "", "", arg]) == 0
        assert json.loads(capsys.readouterr().out)["auto_update"]["enabled"] is want


@pytest.mark.skipif(sys.platform != "linux", reason="the installer is Linux only")
def test_install_sh_plan_passes_no_auto_update(tmp_path):
    home = tmp_path / "h"; home.mkdir()
    env = {**os.environ, "HOME": str(home), "SLOPYMEM_HOME": str(home / ".slopymemory"), "SLOPYMEM_PLAN_OFFLINE": "1"}
    r = subprocess.run(["bash", "install.sh", "--plan", "--json", "--no-harness", "--no-auto-update"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout)["auto_update"]["enabled"] is False


# ---- Windows -------------------------------------------------------------------------------------------------------

def _no_tools(monkeypatch):
    """A machine with no uv, no Python and no curl."""
    monkeypatch.setattr(install_plan.shutil, "which", lambda n: None)


def test_plan_on_windows_has_no_linux_blocker_and_windows_paths(tmp_path, quiet, as_windows, monkeypatch):
    _no_tools(monkeypatch)
    p = _plan(tmp_path, [])
    home = tmp_path / "home"
    assert p["blockers"] == []                              # no "Linux only", and curl is not Windows' way to uv
    assert p["launcher"] == str(home / "venv" / "Scripts" / "slopymem-mcp.exe")
    for where in (tmp_path / "Local" / "uv" / "cache", tmp_path / "Local" / "uv", tmp_path / "Roaming" / "uv" / "python",
                  Path.home() / ".local" / "bin", home / "src"):
        assert str(where) in p["writes"], where
    assert str(Path.home() / ".config" / "uv") not in p["writes"]
    # install.ps1 runs uv's installer with UV_NO_MODIFY_PATH=1, as install.sh does: no lasting PATH change
    assert next(d for d in p["downloads"] if d["what"] == "uv")["note"] == "the official installer from astral.sh; your PATH is left as it is"
    assert p["long_paths"] is True and p["schema"] == 1


def test_plan_on_windows_takes_uvs_own_folders_when_told(tmp_path, quiet, as_windows, monkeypatch):
    _no_tools(monkeypatch)
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "cachedir"))
    (tmp_path / "Roaming" / "uv" / "data").mkdir(parents=True)          # an older uv's data folder: uv stays in it
    writes = _plan(tmp_path, [])["writes"]
    assert str(tmp_path / "cachedir") in writes and str(tmp_path / "Roaming" / "uv" / "data" / "python") in writes


# What e2e-windows measured below each folder (CI run 52175086858): the longest file's path, less the folder's.
@pytest.mark.parametrize("constant, measured", [
    ("VENV_DEPTH", 144),           # torch's dist-info licenses
    ("UV_CACHE_DEPTH", 162),       # the same file, unpacked in uv's cache
    ("HF_HOME_DEPTH", 172)])       # the model's code under modules\\transformers_modules
def test_each_long_path_depth_covers_what_ci_measured_with_a_margin(constant, measured):
    assert getattr(install_plan, constant) >= measured + 20


@pytest.mark.parametrize("folder, constant, remedy", [
    ("venv", "VENV_DEPTH", "SLOPYMEM_HOME"),
    ("uv cache", "UV_CACHE_DEPTH", "UV_CACHE_DIR"),
    ("Hugging Face folder", "HF_HOME_DEPTH", "HF_HOME")])
def test_plan_on_windows_blocks_each_too_long_folder_when_long_paths_are_off(folder, constant, remedy, tmp_path, quiet,
                                                                            as_windows, monkeypatch):
    monkeypatch.setattr(platform_ops, "long_paths_enabled", lambda: False)
    most = 259 - getattr(install_plan, constant)
    fits, long = Path("/" + "a" * (most - 1)), Path("/" + "a" * most)

    def plan(path):
        at = {"venv": Path("/v"), "uv cache": Path("/u"), "Hugging Face folder": Path("/h"), folder: path}
        monkeypatch.setenv("UV_CACHE_DIR", str(at["uv cache"]))
        monkeypatch.setenv("HF_HOME", str(at["Hugging Face folder"]))
        return install_plan.plan(at["venv"], tmp_path / "home", known=[], cache=None)
    assert plan(fits)["blockers"] == []
    (b,) = plan(long)["blockers"]
    assert f"the {folder} is too long" in b and str(long) in b and f"at most {most}" in b
    assert "LongPathsEnabled" in b and "admin" in b and remedy in b
    monkeypatch.setattr(platform_ops, "long_paths_enabled", lambda: True)
    p = plan(long)
    assert p["blockers"] == [] and p["long_paths"] is True


def test_plan_on_windows_turns_the_update_check_off_with_its_reason(tmp_path, quiet, as_windows):
    p = _plan(tmp_path, [], update_check=True, auto_update=True)
    assert p["update_check"]["enabled"] is False
    assert p["update_check"]["reason"] == "automatic updates on Windows come in a later release"
    assert "git" not in p["update_check"]["note"]
    assert p["auto_update"]["enabled"] is False and "later release" in p["auto_update"]["note"]


def test_plan_on_windows_blocks_an_arm_machine(tmp_path, quiet, as_windows, monkeypatch):
    monkeypatch.setattr(install_plan.platform, "machine", lambda: "ARM64")
    (b,) = _plan(tmp_path, [])["blockers"]
    assert "ARM64" in b and "x64" in b


def test_plan_on_windows_names_the_scheduled_tasks_among_the_writes(tmp_path, quiet, as_windows):
    """The store servers and the embedded Postgres are started by per-user Scheduled Tasks there (no admin, only
    while the user is logged on); the plan says so, by the tasks' names."""
    p = _plan(tmp_path, [])
    home = tmp_path / "home"
    names = platform_ops.task_name(home, "store-<name>") + ", " + platform_ops.task_name(home, "postgres")
    assert f"Task Scheduler: {names}" in p["writes"]
    t = p["scheduled_tasks"]
    assert t["names"] == [platform_ops.task_name(home, "store-<name>"), platform_ops.task_name(home, "postgres")]
    assert "logged on" in t["note"] and "admin" in t["note"] and "uninstall" in t["note"]


def test_plan_on_linux_has_no_windows_keys(tmp_path, quiet, as_linux):
    p = _plan(tmp_path, [])
    assert "long_paths" not in p and "reason" not in p["update_check"] and "scheduled_tasks" not in p
    assert str(tmp_path / "home" / "src") not in p["writes"]
    assert not any("Task Scheduler" in w for w in p["writes"])


@pytest.mark.skipif(not WINDOWS, reason="asks a real Windows uv where its folders are")
def test_the_windows_folders_are_the_ones_uv_itself_names(monkeypatch):
    for v in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"):
        monkeypatch.delenv(v, raising=False)
    def uv(*args):
        return Path(subprocess.run(["uv", *args], capture_output=True, encoding="utf-8", check=True, timeout=60).stdout.strip())
    assert install_plan._uv_cache() == uv("cache", "dir")
    assert install_plan._uv_python_dir() == uv("python", "dir")


def test_plan_on_windows_names_no_registry_either(tmp_path, quiet, as_windows, monkeypatch):
    """install.ps1 installs uv's Python with --no-registry: no registry entry, nothing to undo."""
    _no_tools(monkeypatch)
    monkeypatch.setattr(install_plan, "_has_python313", lambda: False)   # a runner has a uv-managed one
    note = next(d for d in _plan(tmp_path, [])["downloads"] if d["what"] == "python")["note"]
    assert note == "Python 3.13 through uv (about 30 MB)"


def test_plan_on_linux_names_no_registry(tmp_path, quiet, as_linux, monkeypatch):
    _no_tools(monkeypatch)
    monkeypatch.setattr(install_plan, "_has_python313", lambda: False)   # a runner has a uv-managed one
    note = next(d for d in _plan(tmp_path, [])["downloads"] if d["what"] == "python")["note"]
    assert note == "Python 3.13 through uv (about 30 MB)"


def _non_ascii_home(tmp_path, exists=True):
    home = tmp_path / "Åsa" / "home"
    if exists:
        (home / "venv").mkdir(parents=True)
    return home


def test_windows_plan_blocks_the_embedded_postgres_under_a_path_with_no_ascii_short_form(tmp_path, quiet, as_windows, monkeypatch):
    """PostgreSQL bug #16926: initdb fails when its programs' path is not ASCII; the short (8.3) path is how the
    install gets round it, and where that is not ASCII either the plan says so before anything is downloaded."""
    _no_tools(monkeypatch)
    monkeypatch.setattr(platform_ops, "short_path", lambda p: Path(p))          # 8.3 names off on that volume
    home = _non_ascii_home(tmp_path)
    p = install_plan.plan(home / "venv", home, known=[], cache=None, postgres="embedded")
    assert any("SLOPYMEM_HOME" in b and "ASCII" in b and "#16926" in b for b in p["blockers"]), p["blockers"]
    p = install_plan.plan(home / "venv", home, known=[], cache=None)            # not chosen yet: said, not a blocker
    assert not any("#16926" in b for b in p["blockers"]) and "#16926" in p["postgres"]["path_check"]


def test_windows_plan_takes_an_ascii_short_path_as_fine(tmp_path, quiet, as_windows, monkeypatch):
    _no_tools(monkeypatch)
    home = _non_ascii_home(tmp_path)
    monkeypatch.setattr(platform_ops, "short_path", lambda p: Path(str(p).replace("Åsa", "ASA~1")))
    p = install_plan.plan(home / "venv", home, known=[], cache=None, postgres="embedded")
    assert not any("#16926" in b for b in p["blockers"]) and "path_check" not in p["postgres"]


def test_windows_plan_leaves_a_folder_not_made_yet_to_the_install(tmp_path, quiet, as_windows, monkeypatch):
    """Windows names a short path only for what exists: a non-ASCII folder the install will make is checked then."""
    _no_tools(monkeypatch)
    home = _non_ascii_home(tmp_path, exists=False)
    monkeypatch.setattr(platform_ops, "short_path", lambda p: Path(str(p).replace("Åsa", "ASA~1")))
    p = install_plan.plan(home / "venv", home, known=[], cache=None, postgres="embedded")
    assert not any("#16926" in b for b in p["blockers"])
    assert p["postgres"]["path_check"].startswith("checked at install")


def test_a_uv_on_the_process_path_is_not_planned_as_a_download(tmp_path, quiet, monkeypatch):
    """install.ps1 installs uv when it is missing, then puts uv's folder first on its own process PATH (never the
    user's or the machine's): the full plan it runs next must find that uv, not plan it again."""
    from portable import fake_program
    folder = tmp_path / "uvbin"
    folder.mkdir()
    fake_program(folder, "uv", "exit 0", "exit /b 0")
    monkeypatch.setenv("PATH", str(folder))
    p = _plan(tmp_path, [])
    assert not any(d["what"] == "uv" for d in p["downloads"]), p["downloads"]
