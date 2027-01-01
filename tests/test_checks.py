import pytest
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
from slopymemory import checks, platform_ops
from slopymemory.store import Store


IDS = ["python", "package", "postgres", "model", "registry", "servers", "harnesses", "space", "logs", "secrets", "held", "placed-twice", "update", "local-paths"]


def test_every_check_has_an_id_symptom_verify_and_fix():
    assert [c.id for c in checks.CHECKS] == IDS
    for c in checks.CHECKS:
        assert c.symptom and c.verify and c.command and c.fix


def test_registry_check_finds_a_store_without_a_state_dir_or_a_shared_port(tmp_home):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()
    Store(name="b", dialect="coding", port=8780, database="b_db", postgres="system").save()
    f = checks.by_id("registry").run()
    assert f.ok is False and "port 8780" in f.detail


def test_setup_md_is_generated_from_the_same_list():
    text = checks.render_setup("# head\n")
    assert text.startswith("# head")
    for i in IDS:
        assert f"## {i}" in text


def test_postgres_check_with_fake_pg_ok_but_no_provision(tmp_home):
    """postgres check with pgvector present, template missing, not superuser -> pass with note"""
    fake_pg = MagicMock()
    fake_pg.has_pgvector.return_value = True
    fake_pg.database_exists.return_value = True
    fake_pg.template_exists.return_value = False
    fake_pg.is_superuser.return_value = False
    fake_pg.can_provision.return_value = False

    with patch("slopymemory.checks.SystemPostgres", return_value=fake_pg):
        f = checks.by_id("postgres").run()

    assert f.ok is True
    assert "slopymem_template" in f.detail


def test_postgres_check_with_psql_missing_and_no_embedded_wheel_fails(tmp_home, monkeypatch):
    """No store yet, psql not found, and no embedded Postgres to fall back on: nothing can provision -> FAIL."""
    monkeypatch.setattr(checks.embedded_pg, "unavailable_reason", lambda: "the embedded-postgres wheel is not installed")
    with patch("slopymemory.checks.SystemPostgres", side_effect=FileNotFoundError("psql")):
        f = checks.by_id("postgres").run()
    assert f.ok is False
    assert "psql failed" in f.detail and "embedded" in f.detail and "not installed" in f.detail


def test_postgres_check_without_system_postgres_passes_when_the_embedded_one_can_serve_new_stores(tmp_home):
    """The machine this backend exists for: no psql at all, no store yet -> ok, and the detail says new stores
    go to the embedded Postgres."""
    with patch("slopymemory.checks.SystemPostgres", side_effect=FileNotFoundError("psql")):
        f = checks.by_id("postgres").run()
    assert f.ok is True
    assert "embedded" in f.detail and "new stores" in f.detail and "psql" in f.detail


def test_space_check_counts_the_backups(tmp_home, monkeypatch):
    from slopymemory import paths
    (paths.home() / "backups" / "s").mkdir(parents=True)
    (paths.home() / "backups" / "s" / "0.0.1.dump").write_bytes(b"x" * 2 * 2**20)
    monkeypatch.setattr(checks, "WARN_TOTAL_GB", 1 / 1024)
    f = checks.by_id("space").run()
    assert not f.ok and "store data is 2 MB" in f.detail


def test_space_check_measures_data_not_venv(tmp_home, monkeypatch):
    """space check measures data only, reports venv separately"""
    from slopymemory import paths

    # Create data and venv files
    (paths.stores_dir()).mkdir(parents=True, exist_ok=True)
    (paths.stores_dir() / "store.txt").write_bytes(b"x" * 10)
    (paths.home() / "venv" / "big.bin").parent.mkdir(parents=True, exist_ok=True)
    (paths.home() / "venv" / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))  # 2 MB venv

    # Set a 1 MB warning threshold (data is only 10 bytes, so it won't warn)
    monkeypatch.setattr(checks, "WARN_TOTAL_GB", 1_000_000 / 2**30)

    f = checks.by_id("space").run()

    # Space check should pass (data is tiny), and detail should show install (venv) separately
    assert f.ok is True
    assert "install (venv)" in f.detail


def test_postgres_check_reports_psqls_own_reason(tmp_home, broken_pg_tools):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()   # a store depends on it
    f = checks.by_id("postgres").run()
    assert f.ok is False and "FATAL: boom" in f.detail and "SETUP.md#postgres" in f.detail and "a" in f.detail


def test_postgres_check_reports_whether_the_role_can_create_databases(tmp_home):
    fake_pg = MagicMock()
    fake_pg.has_pgvector.return_value = True
    fake_pg.template_exists.return_value = True
    fake_pg.is_superuser.return_value = False
    fake_pg.can_create_databases.return_value = False
    fake_pg.can_provision.return_value = False
    with patch("slopymemory.checks.SystemPostgres", return_value=fake_pg):
        f = checks.by_id("postgres").run()
    assert f.ok is True and "role can create databases: no" in f.detail and "CREATEDB" in f.detail


def test_registry_check_fails_on_a_malformed_store_or_registry_file(tmp_home):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()
    bad = tmp_home / "stores" / "bad"; bad.mkdir()
    (bad / "store.toml").write_text("not toml ][")
    f = checks.by_id("registry").run()
    assert f.ok is False and "bad" in f.detail and "SETUP.md#registry" in f.detail
    (tmp_home / "registry.toml").write_text("link = [ { path = ")
    f = checks.by_id("registry").run()
    assert f.ok is False and "registry.toml" in f.detail


@pytest.mark.linux_only                        # ss
def test_servers_check_fails_when_ss_is_missing(tmp_home, tmp_path, monkeypatch):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    f = checks.by_id("servers").run()
    assert f.ok is False and "ss not found" in f.detail and "iproute2" in f.detail


def test_logs_check_fails_on_an_unreadable_log_and_reports_error_lines_without_failing(tmp_home):
    """An unreadable log used to read as 'no error lines' — the check's purpose inverted. Error lines
    found are informational (ok stays True); a log that cannot be read is a failed check."""
    from slopymemory import paths
    a = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); a.save()
    paths.logs_dir().mkdir(parents=True)
    a.log_file().write_text("INFO fine\nERROR something broke\nINFO after\n")
    f = checks.by_id("logs").run()
    assert f.ok is True and "ERROR something broke" in f.detail
    b = Store(name="b", dialect="coding", port=8781, database="b_db", postgres="system"); b.save()
    b.log_file().mkdir()                                  # a directory where the log should be: unreadable
    f = checks.by_id("logs").run()
    assert f.ok is False and "b: log unreadable" in f.detail and "ERROR something broke" in f.detail
    assert "unreadable log fails" in checks.by_id("logs").verify


def test_logs_check_reads_only_the_last_64_kb(tmp_home):
    from slopymemory import paths
    a = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); a.save()
    paths.logs_dir().mkdir(parents=True)
    filler = ("INFO " + "x" * 95 + "\n") * 1000           # ~100 KB between the two error lines
    a.log_file().write_text("ERROR early one\n" + filler + "ERROR late one\nINFO end\n")
    f = checks.by_id("logs").run()
    assert f.ok is True and "ERROR late one" in f.detail and "1 error line" in f.detail and "early" not in f.detail


def test_space_check_follows_the_paths_each_stores_env_names(tmp_home, tmp_path, monkeypatch):
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system")
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    (elsewhere / "buf.jsonl").write_bytes(b"x" * (3 * 2**20))
    st.env = {"AM_M3_BUFFER_PATH": str(elsewhere / "buf.jsonl")}; st.save()
    monkeypatch.setattr(checks, "WARN_TOTAL_GB", 2 * 2**20 / 2**30)          # warn above 2 MB
    f = checks.by_id("space").run()
    assert f.ok is False and "store data is 3 MB" in f.detail
    monkeypatch.setattr(checks, "WARN_TOTAL_GB", 1.0)
    f = checks.by_id("space").run()
    assert f.ok is True and "3 MB of store data" in f.detail


def test_package_check_verifies_the_substrate_not_a_separate_distribution(monkeypatch):
    """The substrate ships inside the slopymemory distribution; there is no `agent-memory` package to look up."""
    def version(name):
        if name == "slopymemory": return "0.2.0"
        raise checks.md.PackageNotFoundError(name)
    monkeypatch.setattr(checks.md, "version", version)
    f = checks._package()
    assert f.ok and "slopymemory 0.2.0" in f.detail and "agent_memory" in f.detail


def test_package_check_fails_when_slopymemory_is_not_installed(monkeypatch):
    def version(name): raise checks.md.PackageNotFoundError(name)
    monkeypatch.setattr(checks.md, "version", version)
    f = checks._package()
    assert not f.ok and "not installed" in f.detail


class FakeEpg:
    """The embedded backend as the check sees it."""
    running = True
    pgvector = True
    databases: set = {"e_db"}
    size = 46 * 2**20

    def __init__(self, pgdata): self.pgdata = pgdata
    def is_running(self): return self.running
    def has_pgvector(self): return self.pgvector
    def database_exists(self, n): return n in self.databases
    def data_size(self): return self.size


def _system_ok():
    fake = MagicMock()
    fake.has_pgvector.return_value = True
    fake.database_exists.return_value = True
    fake.template_exists.return_value = True
    fake.is_superuser.return_value = False
    fake.can_create_databases.return_value = True
    fake.can_provision.return_value = True
    return fake


def test_postgres_check_reports_both_backends_when_both_are_in_use(tmp_home, monkeypatch):
    Store(name="s", dialect="coding", port=8780, database="s_db", postgres="system").save()
    Store(name="e", dialect="coding", port=8781, database="e_db", postgres="embedded").save()
    (tmp_home / "pg").mkdir(parents=True)
    monkeypatch.setattr(checks, "EmbeddedPostgres", FakeEpg)
    with patch("slopymemory.checks.SystemPostgres", return_value=_system_ok()):
        f = checks.by_id("postgres").run()
    assert f.ok is True
    assert "embedded: running" in f.detail and "pgvector" in f.detail and "46 MB" in f.detail and "1 store" in f.detail
    assert "system: reachable" in f.detail


def test_postgres_check_fails_naming_an_embedded_store_whose_database_is_missing(tmp_home, monkeypatch):
    Store(name="e", dialect="coding", port=8781, database="e_db", postgres="embedded").save()
    Store(name="f", dialect="coding", port=8782, database="f_db", postgres="embedded").save()
    (tmp_home / "pg").mkdir(parents=True)
    monkeypatch.setattr(checks, "EmbeddedPostgres", FakeEpg)
    f = checks.by_id("postgres").run()
    assert f.ok is False and "f: database f_db missing" in f.detail and "SETUP.md#postgres" in f.detail
    assert "system" not in f.detail                  # no store uses it: not looked at, not reported


def test_postgres_check_reports_an_embedded_postgres_that_is_down_without_starting_it(tmp_home, monkeypatch):
    Store(name="e", dialect="coding", port=8781, database="e_db", postgres="embedded").save()
    (tmp_home / "pg").mkdir(parents=True)

    class Down(FakeEpg):
        running = False
        def database_exists(self, n): raise AssertionError("the doctor must not start the embedded Postgres")
    monkeypatch.setattr(checks, "EmbeddedPostgres", Down)
    f = checks.by_id("postgres").run()
    assert f.ok is True and "embedded: not running" in f.detail and "not verified" in f.detail


def test_postgres_check_fails_when_an_embedded_stores_data_dir_or_wheel_is_gone(tmp_home, monkeypatch):
    Store(name="e", dialect="coding", port=8781, database="e_db", postgres="embedded").save()
    monkeypatch.setattr(checks, "EmbeddedPostgres", FakeEpg)
    f = checks.by_id("postgres").run()                                        # no data dir at all
    assert f.ok is False and "e" in f.detail and str(tmp_home / "pg") in f.detail and "SETUP.md#postgres" in f.detail
    (tmp_home / "pg").mkdir(parents=True)
    monkeypatch.setattr(checks.embedded_pg, "unavailable_reason", lambda: "the embedded-postgres wheel is not installed")
    f = checks.by_id("postgres").run()
    assert f.ok is False and "not installed" in f.detail and "e" in f.detail


def test_postgres_check_reports_an_embedded_data_dir_nobody_uses_yet(tmp_home, monkeypatch):
    """The dir exists (a first init chose it) but no store is on it yet: reported, not failed."""
    (tmp_home / "pg").mkdir(parents=True)
    monkeypatch.setattr(checks, "EmbeddedPostgres", FakeEpg)
    f = checks.by_id("postgres").run()
    assert f.ok is True and "embedded: running" in f.detail and "0 store" in f.detail


def _log_record(t, **kw):
    import json
    return json.dumps({"tool": "memory_save", "t": t, **kw}) + "\n"


def test_secrets_check_counts_refused_saves_per_store_from_the_invocation_log(tmp_home):
    """Refusals are informational (ok stays True): the guard doing its job is not a broken machine. The count,
    the kinds and the first/last refusal times are what the user needs; the texts were never logged."""
    a = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); a.save()
    log = Path(a.server_env()["AM_MCP_INVOCATION_LOG"]); log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(_log_record(915278400.0, text="fine", status="saved")
                   + _log_record(915364800.0, refused="secret", kind="github_token", status="refused")
                   + "not json at all\n"
                   + _log_record(915451200.0, refused="secret", kind="high_entropy_token", status="refused"))
    b = Store(name="b", dialect="coding", port=8781, database="b_db", postgres="system"); b.save()   # no log yet
    f = checks.by_id("secrets").run()
    assert f.ok is True
    assert "a: 2 save(s) refused as secrets" in f.detail and "github_token" in f.detail and "high_entropy_token" in f.detail
    assert "since 1999-01-02" in f.detail and "first 1999-01-03" in f.detail and "last 1999-01-04" in f.detail
    assert "b:" not in f.detail


def test_secrets_check_is_quiet_when_nothing_was_refused_and_fails_on_an_unreadable_log(tmp_home):
    a = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); a.save()
    log = Path(a.server_env()["AM_MCP_INVOCATION_LOG"]); log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(_log_record(915278400.0, text="fine", status="saved"))
    f = checks.by_id("secrets").run()
    assert f.ok is True and "no save refused as a secret" in f.detail
    log.unlink(); log.mkdir()                                   # a directory where the log should be: unreadable
    f = checks.by_id("secrets").run()
    assert f.ok is False and "a: invocation log unreadable" in f.detail
    assert "scan-store" in checks.by_id("secrets").verify and "scan-store" in checks.by_id("secrets").command


# --- model: BOTH pinned snapshot DIRECTORIES must be in the cache, with their files — nothing else is consulted ---

WEIGHTS_REPO, CODE_REPO = "nomic-ai/nomic-embed-text-v1.5", "nomic-ai/nomic-bert-2048"
AUTO_MAP = {"AutoConfig": f"{CODE_REPO}--configuration_hf_nomic_bert.NomicBertConfig",
            "AutoModel": f"{CODE_REPO}--modeling_hf_nomic_bert.NomicBertModel"}


def _hub(tmp_path, monkeypatch, weights_rev=None, code_rev=None, weight_files=None, code_files=("configuration_hf_nomic_bert.py", "modeling_hf_nomic_bert.py")):
    """A scratch hub cache holding exactly what is asked for: snapshot dirs by commit, no refs/ anywhere."""
    import json, shutil
    from slopymemory import install_steps
    hub = tmp_path / "hub"
    shutil.rmtree(hub, ignore_errors=True)                  # each scenario starts from an empty cache
    monkeypatch.setattr(install_steps, "hub_cache", lambda: hub)
    monkeypatch.setattr(checks, "_loader_refusal", lambda weights: None)   # the loader's own resolution: its own test below
    if weights_rev:
        d = hub / f"models--{WEIGHTS_REPO.replace('/', '--')}" / "snapshots" / weights_rev
        for name in (install_steps.WEIGHT_FILES if weight_files is None else weight_files):
            (d / name).parent.mkdir(parents=True, exist_ok=True); (d / name).write_text("x")
        (d / "config.json").parent.mkdir(parents=True, exist_ok=True)
        (d / "config.json").write_text(json.dumps({"auto_map": AUTO_MAP}))
    if code_rev:
        d = hub / f"models--{CODE_REPO.replace('/', '--')}" / "snapshots" / code_rev
        d.mkdir(parents=True, exist_ok=True)
        for name in code_files:
            (d / name).write_text("# code")
    return hub


def test_model_check_is_ok_only_with_both_pinned_snapshot_directories(tmp_path, monkeypatch):
    from agent_memory.config import settings
    pin, code = settings.embed_revision, settings.embed_code_revision
    other = "0123456789abcdef0123456789abcdef01234567"
    _hub(tmp_path, monkeypatch)
    f = checks.by_id("model").run()
    assert not f.ok and "slopymem install-model" in f.detail
    _hub(tmp_path, monkeypatch, weights_rev=pin, code_rev=code)
    f = checks.by_id("model").run()
    assert f.ok and pin[:12] in f.detail and code[:12] in f.detail and "nomic-bert-2048" in f.detail
    assert not list((tmp_path / "hub").glob("models--*/refs")), "the check must not need a refs/main"
    _hub(tmp_path, monkeypatch, weights_rev=other, code_rev=code)
    f = checks.by_id("model").run()
    assert not f.ok and "migration" in f.detail and pin[:12] in f.detail and other[:12] in f.detail
    _hub(tmp_path, monkeypatch, weights_rev=pin, code_rev=code)
    (tmp_path / "hub" / f"models--{WEIGHTS_REPO.replace('/', '--')}" / "snapshots" / other).mkdir()
    assert checks.by_id("model").run().ok               # the pin is there; another snapshot beside it is no failure


def test_model_check_fails_on_an_incomplete_snapshot_or_missing_code(tmp_path, monkeypatch):
    """A snapshot directory without its files (an interrupted download) is not the model; the code repository at
    its pin, with the module files the config names, is as necessary as the weights."""
    from agent_memory.config import settings
    pin, code = settings.embed_revision, settings.embed_code_revision
    _hub(tmp_path, monkeypatch, weights_rev=pin, code_rev=code, weight_files=("config.json", "tokenizer.json"))
    f = checks.by_id("model").run()
    assert not f.ok and "model.safetensors" in f.detail and "slopymem install-model" in f.detail
    _hub(tmp_path, monkeypatch, weights_rev=pin)                                       # no code snapshot at all
    f = checks.by_id("model").run()
    assert not f.ok and "nomic-bert-2048" in f.detail and code[:12] in f.detail and "slopymem install-model" in f.detail
    _hub(tmp_path, monkeypatch, weights_rev=pin, code_rev=code, code_files=("configuration_hf_nomic_bert.py",))
    f = checks.by_id("model").run()
    assert not f.ok and "modeling_hf_nomic_bert.py" in f.detail


def test_model_check_fails_when_the_files_are_there_but_the_embedder_refuses_to_resolve_the_snapshot(tmp_path, monkeypatch):
    """Seen on a fresh machine: every file the doctor lists was there and the doctor said so, yet no server started —
    the embedder resolves the pinned snapshot through the hub, offline, and the hub called the snapshot incomplete
    (its cached tree listing named files nobody fetched). The doctor asks the loader itself, the way a server does."""
    from agent_memory.config import settings
    pin, code = settings.embed_revision, settings.embed_code_revision
    _hub(tmp_path, monkeypatch, weights_rev=pin, code_rev=code)
    assert checks.by_id("model").run().ok
    monkeypatch.setattr(checks, "_loader_refusal", lambda weights: "the embedder's pinned weights snapshot is not in the Hugging Face cache (IncompleteSnapshotError)")
    f = checks.by_id("model").run()
    assert not f.ok and "IncompleteSnapshotError" in f.detail and "no server" in f.detail


def test_loader_refusal_is_the_embedders_own_resolution_of_both_pins(tmp_path, monkeypatch):
    from agent_memory.embed import nomic
    calls = []
    def resolve(repo, revision, what):
        calls.append((repo, revision, what)); return str(tmp_path)
    monkeypatch.setattr(nomic.NomicEmbedder, "_local_snapshot", staticmethod(resolve))
    (tmp_path / "config.json").write_text('{"auto_map": {"AutoModel": "nomic-ai/nomic-bert-2048--modeling_hf_nomic_bert.NomicBertModel"}}')
    assert checks._loader_refusal(tmp_path) is None
    assert [c[2] for c in calls] == ["weights", "code"] and calls[1][0] == "nomic-ai/nomic-bert-2048"
    def refuse(repo, revision, what): raise RuntimeError(f"{what}: not in the cache")
    monkeypatch.setattr(nomic.NomicEmbedder, "_local_snapshot", staticmethod(refuse))
    assert checks._loader_refusal(tmp_path) == "weights: not in the cache"


def test_python_check_says_which_home_is_in_use_and_why(tmp_home, monkeypatch):
    py = platform_ops.venv_program(tmp_home / "venv", "python"); py.parent.mkdir(parents=True); py.write_text("")
    f = checks.by_id("python").run()
    assert f.ok and f"home {tmp_home}" in f.detail and "SLOPYMEM_HOME" in f.detail
    monkeypatch.delenv("SLOPYMEM_HOME"); monkeypatch.setattr(sys, "prefix", str(tmp_home / "venv"))
    (tmp_home / "registry.toml").write_text("")
    f = checks.by_id("python").run()
    assert f.ok and f"home {tmp_home} (the parent of the venv this interpreter runs from, {tmp_home / 'venv'}; SLOPYMEM_HOME is unset)" in f.detail


def test_local_paths_check_scans_both_packages_for_home_paths_and_a_private_mailbox(tmp_path):
    """The substrate is the package that ever carried the author's machine; the check reads it too, for
    three shapes — a Linux home path, a macOS home path, a private mailbox — and a hit names the file and the shape.
    The fixtures are assembled from halves: the repository's own scanner refuses these shapes as text, in tests too."""
    linux, mac, mailbox = "/home/" + "someone/x", "/Users/" + "someone/x", "someone@" + "gmail.com"
    wiring = tmp_path / "slopymemory"; substrate = tmp_path / "agent_memory"
    for d in (wiring, substrate): d.mkdir()
    (wiring / "ok.py").write_text('p = "~/.slopymemory"  # grep -r "/home/" is not a path\n')
    (substrate / "ok.py").write_text('x = 1\n')
    f = checks._local_paths([wiring, substrate])
    assert f.ok and "2 packages" in f.detail, f.detail
    (substrate / "a.py").write_text(f'p = "{linux}"\n')
    f = checks._local_paths([wiring, substrate])
    assert not f.ok and str(substrate / "a.py") in f.detail and "home path" in f.detail and linux[:7] in f.detail
    (substrate / "a.py").write_text(f'p = "{mac}"\n')
    f = checks._local_paths([wiring, substrate])
    assert not f.ok and str(substrate / "a.py") in f.detail and mac[:8] in f.detail
    (substrate / "a.py").write_text('x = 1\n'); (wiring / "b.py").write_text(f'# ask {mailbox}\n')
    f = checks._local_paths([wiring, substrate])
    assert not f.ok and str(wiring / "b.py") in f.detail and "mailbox" in f.detail and mailbox in f.detail
    assert str(substrate / "a.py") not in f.detail


def test_local_paths_check_is_clean_on_the_installed_packages_including_checks_py_itself():
    """No self-exclusion: the shapes are written so that this module's own pattern text is not a hit, and the two
    installed packages carry no home path and no mailbox."""
    f = checks.by_id("local-paths").run()
    assert f.ok, f.detail


def test_nothing_the_user_reads_calls_the_substrate_vendored_or_exported():
    """The substrate is this repository's own code: no message, check text or document may send a reader looking
    for a source it was copied from."""
    root = Path(__file__).resolve().parent.parent
    files = [*(root / "src").rglob("*.py"), root / "SETUP.md", root / "README.md", root / "pyproject.toml"]
    stale = re.compile(r"vendored|export scanner|the export\b|maintainers' export")
    hits = [f"{f.relative_to(root)}:{i}" for f in files for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
            if stale.search(line)]
    assert not hits, hits
    assert not (root / "EXPORT.txt").exists()


def _store_dir(st):
    return Path(st.server_env()["AM_M3_BUFFER_PATH"]).parent


def test_held_check_reads_the_files_and_fails_while_anything_is_held_or_failed(tmp_home):
    import json
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); st.save()
    d = _store_dir(st)
    (d / "held").mkdir(parents=True); (d / "held-failed").mkdir()
    (d / "held" / "00000000000000000001-a.json").write_text("{}")
    (d / "held-failed" / "00000000000000000002-b.json").write_text(json.dumps({"error": "CheckViolation: x"}))
    (d / "db-status.json").write_text(json.dumps({"state": "failing", "error": "OperationalError: refused",
                                                  "since": "2026-01-01T14:02:00+00:00"}))
    f = checks.by_id("held").run()
    assert not f.ok and "1 save(s) held" in f.detail and "1 failed" in f.detail
    assert "OperationalError: refused" in f.detail and "CheckViolation: x" in f.detail


def test_held_check_is_ok_with_nothing_held(tmp_home):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()
    f = checks.by_id("held").run()
    assert f.ok and "no save is held" in f.detail


def test_report_carries_state_and_errors_and_never_memory_text(tmp_home):
    import json
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); st.save()
    d = _store_dir(st)
    (d / "held").mkdir(parents=True); (d / "held-failed").mkdir()
    canary = "CANARY-TEXT-" + "7f3a"
    (d / "held" / "00000000000000000001-a.json").write_text(json.dumps({"text": canary}))
    (d / "held-failed" / "00000000000000000002-b.json").write_text(
        json.dumps({"record": {"text": canary}, "error": "CheckViolation: x"}))
    (d / "db-status.json").write_text(json.dumps({"state": "failing", "error": "OperationalError: refused"}))
    st.log_file().parent.mkdir(parents=True, exist_ok=True)
    st.log_file().write_text("starting\nERROR: something broke\n")
    out = checks.report()
    assert "state failing" in out and "held 1" in out and "failed 1" in out
    assert "OperationalError: refused" in out and "CheckViolation: x" in out and "ERROR: something broke" in out
    assert canary not in out and "Open an issue" in out


def test_report_refuses_when_a_secret_shaped_value_would_be_printed(tmp_home, monkeypatch):
    import pytest
    monkeypatch.setattr(checks, "_report_lines", lambda: ["token ghp_" + "c" * 36])
    with pytest.raises(checks.ReportRefused):
        checks.report()


def test_doctor_report_prints_the_block_and_exits_zero(tmp_home, capsys):
    from slopymemory import cli
    assert cli.main(["doctor", "--report"]) == 0
    assert "Open an issue" in capsys.readouterr().out


@pytest.fixture
def updates_work_here(monkeypatch):
    """The check's own lines, which the Windows runner would otherwise never reach."""
    monkeypatch.setattr(platform_ops, "updates_unavailable", lambda: None)


@pytest.mark.usefixtures("updates_work_here")
def test_update_check_names_a_newer_version_and_the_command(tmp_home, monkeypatch):
    import json, time
    from slopymemory import updates
    tmp_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(updates, "installed", lambda: "0.4.0")
    updates.write_install(Path("/nonexistent"), [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.5.0", "error": None}))
    f = checks.by_id("update").run()
    assert f.ok and "0.5.0 is available" in f.detail and "slopymem update" in f.detail


@pytest.mark.usefixtures("updates_work_here")
def test_update_check_says_when_it_is_off_or_failing(tmp_home, monkeypatch):
    import json, time
    from slopymemory import updates
    tmp_home.mkdir(parents=True, exist_ok=True)
    updates.write_install(Path("/nonexistent"), [], False, "https://example.invalid/x.git")
    assert "off" in checks.by_id("update").run().detail
    updates.set_check(True)
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": None, "error": "git not found on PATH"}))
    assert "git not found" in checks.by_id("update").run().detail


@pytest.mark.usefixtures("updates_work_here")
def test_update_check_names_an_unreadable_record_and_a_missing_remote(tmp_home):
    from slopymemory import updates
    tmp_home.mkdir(parents=True, exist_ok=True)
    updates.install_file().write_text("not = [toml")
    assert "unreadable" in checks.by_id("update").run().detail
    updates.write_install(Path("/nonexistent"), [], True, None)
    assert "no remote" in checks.by_id("update").run().detail


def test_held_check_mentions_torn_temporary_files(tmp_home):
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); st.save()
    d = _store_dir(st)
    (d / "held").mkdir(parents=True)
    (d / "held" / "00000000000000000001-a.tmp").write_text("partial")
    f = checks.by_id("held").run()
    assert "1 unfinished write" in f.detail


def test_held_check_never_calls_a_temporary_file_safe_to_delete_while_a_server_may_write_it(tmp_home):
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); st.save()
    d = _store_dir(st)
    (d / "held").mkdir(parents=True)
    (d / "held" / "00000000000000000001-a.tmp").write_text("partial")
    detail = checks.by_id("held").run().detail
    assert "when no server is running" in detail


def test_report_names_each_stores_postgres_version_or_why_not(tmp_home, monkeypatch):
    st = Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system"); st.save()
    monkeypatch.setattr(checks, "_postgres_version", lambda s: "17.6")
    out = checks.report()
    assert "Postgres 17.6" in out and "substrate agent_memory" in out
    monkeypatch.setattr(checks, "_postgres_version", lambda s: None)
    assert "Postgres not running or unreachable" in checks.report()


def test_report_says_not_running_or_unreachable(tmp_home, monkeypatch):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()
    monkeypatch.setattr(checks, "_postgres_version", lambda s: None)
    assert "Postgres not running or unreachable" in checks.report()


@pytest.mark.usefixtures("updates_work_here")
def test_update_check_names_the_automatic_setting_and_the_last_run(tmp_home, monkeypatch):
    import json, time
    from slopymemory import updates
    tmp_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(updates, "installed", lambda: "0.6.8")
    updates.write_install(Path("/nonexistent"), [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.8", "error": None}))
    f = checks.by_id("update").run()
    assert f.ok and f.detail == "slopymemory 0.6.8 is the newest known; automatic updates off"
    updates.set_auto(True)
    updates.write_result({"from": "0.6.7", "to": "0.6.8", "outcome": "failed",
                          "reason": "updated, but store a did not restart", "at": "t"})
    f = checks.by_id("update").run()
    assert f.ok and f.detail == "slopymemory 0.6.8 is the newest known; automatic updates on; last: failed 0.6.7→0.6.8"


@pytest.mark.usefixtures("updates_work_here")
def test_update_check_prints_last_only_when_outcome_from_and_to_are_strings(tmp_home, monkeypatch):
    import json, time
    from slopymemory import updates
    tmp_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(updates, "installed", lambda: "0.6.8")
    updates.write_install(Path("/nonexistent"), [], True, "https://example.invalid/x.git")
    updates.cache_file().write_text(json.dumps({"checked": time.time(), "latest": "0.6.8", "error": None}))
    updates.set_auto(True)
    for bad in ({"outcome": "ok"}, {"from": "0.6.7", "to": "0.6.8"}, {"outcome": "ok", "from": "0.6.7", "to": 3}):
        updates.write_result(bad)
        f = checks.by_id("update").run()
        assert "last:" not in f.detail and "?" not in f.detail, f.detail


def test_update_check_on_windows_says_updates_come_later(tmp_home, monkeypatch):
    from slopymemory import updates
    tmp_home.mkdir(parents=True, exist_ok=True)
    updates.write_install(Path("/nonexistent"), [], False, "")
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", True)
    f = checks.by_id("update").run()
    assert f.ok and "automatic updates on Windows come in a later release" in f.detail
    assert "--check on" not in f.detail and "daily update check" not in f.detail


@pytest.mark.parametrize("windows, expected", [
    (False, "ss failed: boom — install iproute2"),                                  # Linux: the text as it was
    (True, "could not look up which process holds a port: boom")])
def test_servers_check_words_a_failed_port_lookup_for_its_system(tmp_home, monkeypatch, windows, expected):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()
    monkeypatch.setattr(platform_ops, "IS_WINDOWS", windows)
    monkeypatch.setattr(checks.srv, "probe", lambda port: False)

    def boom(port):
        raise OSError("boom")
    monkeypatch.setattr(checks.srv, "pid_on_port", boom)
    f = checks.by_id("servers").run()
    assert f.ok is False and f.detail == expected


def test_servers_check_warns_of_a_missing_or_broken_scheduled_task_with_the_fix(tmp_home, monkeypatch):
    """Windows: a store's server (and the embedded Postgres) is started by a Scheduled Task; a missing or broken one
    (platform_ops.task_problem; always None on Linux) is a WARN that names `slopymem start <store>`, which recreates
    it. The check still passes: the next start falls back to a direct start and says so in the log."""
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="embedded").save()
    Store(name="b", dialect="coding", port=8781, database="b_db", postgres="system").save()
    monkeypatch.setattr(checks.srv, "probe", lambda port: True)
    monkeypatch.setattr(checks.srv, "pid_on_port", lambda port: 10)
    problems = {"store-a": "the Scheduled Task \\slopymemory\\x-store-a is missing (ERROR: not found)",
                "postgres": "the Scheduled Task \\slopymemory\\x-postgres runs C:\\old\\pythonw.exe, not C:\\new\\pythonw.exe"}
    asked = []
    monkeypatch.setattr(platform_ops, "task_problem", lambda home, purpose: (
        asked.append((home, purpose)), platform_ops.TaskProblem(problems[purpose], True) if purpose in problems else None)[1])
    f = checks.by_id("servers").run()
    assert f.ok and f.warn
    assert "x-store-a is missing" in f.detail and "`slopymem start a` recreates it" in f.detail
    assert "x-postgres runs C:\\old" in f.detail and "b:" in f.detail and "store-b" not in f.detail
    assert {p for _, p in asked} == {"store-a", "store-b", "postgres"} and all(h == tmp_home for h, _ in asked)
    monkeypatch.setattr(platform_ops, "task_problem", lambda home, purpose: None)
    f = checks.by_id("servers").run()
    assert f.ok and not f.warn


def test_servers_check_gives_no_start_command_for_a_task_that_start_cannot_mend(tmp_home, monkeypatch):
    Store(name="a", dialect="coding", port=8780, database="a_db", postgres="system").save()
    monkeypatch.setattr(checks.srv, "probe", lambda port: True)
    monkeypatch.setattr(checks.srv, "pid_on_port", lambda port: 10)
    monkeypatch.setattr(platform_ops, "task_problem",
                        lambda home, purpose: platform_ops.TaskProblem("the Task Scheduler service is stopped", False))
    f = checks.by_id("servers").run()
    assert f.ok and f.warn and "service is stopped" in f.detail and "recreates" not in f.detail


def test_servers_check_names_a_start_request_left_on_disk(tmp_home, monkeypatch):
    left = tmp_home / "run" / "store-a.request.json"
    monkeypatch.setattr(platform_ops, "leftover_requests", lambda home: [left])
    f = checks.by_id("servers").run()
    assert f.ok and f.warn and str(left) in f.detail and "delete" in f.detail
