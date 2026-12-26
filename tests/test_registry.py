from pathlib import Path
import pytest
from slopymemory.registry import Registry
from portable import WINDOWS


def test_empty_when_no_file(tmp_home):
    r = Registry.load()
    assert r.links == []
    assert r.resolve(Path("/nowhere")) is None


def test_longest_prefix_wins_and_worktrees_resolve(tmp_home, tmp_path):
    repo = tmp_path / "repo"; (repo / ".claude" / "worktrees" / "w1").mkdir(parents=True)
    other = tmp_path / "repo" / "sub"; other.mkdir()
    r = Registry.load(); r.link(repo, "repo-store"); r.link(other, "sub-store"); r.save()
    r2 = Registry.load()
    assert r2.resolve(repo / ".claude" / "worktrees" / "w1") == "repo-store"
    assert r2.resolve(other) == "sub-store"
    assert r2.resolve(other / "deeper") == "sub-store"
    assert r2.resolve(tmp_path) is None


def test_link_refuses_a_linked_path_and_unlink_removes_it(tmp_home, tmp_path):
    r = Registry.load(); r.link(tmp_path, "a")
    with pytest.raises(ValueError, match="already linked to a"):
        r.link(tmp_path, "b")
    assert r.unlink(tmp_path) is True
    assert r.unlink(tmp_path) is False
    assert r.resolve(tmp_path) is None


def test_save_writes_toml_under_home(tmp_home, tmp_path):
    import tomllib
    # Test basic save: valid TOML that round-trips
    r = Registry.load(); r.link(tmp_path, "a"); r.save()
    text = (tmp_home / "registry.toml").read_text()
    # Contract: valid TOML that round-trips, contains the store value
    data = tomllib.loads(text)
    assert data.get("link") is not None and 'store = "a"' in text
    # Round-trip: load() after save() equals the saved registry
    r2 = Registry.load()
    assert r2 == r
    # Test escaping: special characters in paths round-trip correctly
    weird_dir = tmp_path / ("we ird 'quote'" if WINDOWS else 'we"ird\\quote')    # Windows forbids " in names
    weird_dir.mkdir()
    r3 = Registry.load(); r3.link(weird_dir, "special"); r3.save()
    text3 = (tmp_home / "registry.toml").read_text()
    # Contract: text parses as valid TOML and round-trips exactly
    tomllib.loads(text3)  # Must not raise
    r4 = Registry.load()
    assert r4 == r3
    assert r4.resolve(weird_dir) == "special"


def test_a_malformed_registry_is_a_named_config_error_not_a_crash(tmp_home):
    from slopymemory.paths import ConfigError
    tmp_home.mkdir(parents=True)
    (tmp_home / "registry.toml").write_text("link = [ { path = ")
    with pytest.raises(ConfigError) as e:
        Registry.load()
    assert "SETUP.md#registry" in str(e.value) and str(tmp_home / "registry.toml") in str(e.value)
    (tmp_home / "registry.toml").write_text('link = [ { path = "/x" } ]')          # no store key
    with pytest.raises(ConfigError, match="store"):
        Registry.load()


def test_save_is_atomic_no_tmp_file_remains(tmp_home, tmp_path):
    r = Registry.load(); r.link(tmp_path, "a"); r.save()
    assert Registry.load() == r
    assert [p.name for p in tmp_home.iterdir()] == ["registry.toml"]


def test_root_of_is_the_linked_folder_for_a_subfolder(tmp_home, tmp_path):
    from slopymemory.registry import Registry
    repo = tmp_path / "repo"; (repo / "src" / "deep").mkdir(parents=True)
    r = Registry.load(); r.link(repo, "repo"); r.save()
    assert Registry.load().root_of(repo / "src" / "deep") == repo.resolve()
    assert Registry.load().root_of(tmp_path / "elsewhere") is None
