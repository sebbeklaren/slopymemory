"""The version a user sees, the changelog and the tags agree: the version may lead the newest tag (unreleased work on
main), never trail it, and the changelog's top section is always the version."""
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _v(s):
    return tuple(int(x) for x in s.split("."))


def test_version_changelog_and_tags_agree():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    top = re.search(r"^## (\d+\.\d+(?:\.\d+)?)$", (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert top and top.group(1) == version
    tags = subprocess.run(["git", "tag", "--merged", "HEAD", "--list", "v*"], cwd=ROOT, capture_output=True,
                          text=True).stdout.split()
    versions = [_v(t[1:]) if t.count(".") == 2 else _v(t[1:] + ".0") for t in tags if re.fullmatch(r"v\d+(\.\d+){1,2}", t)]
    if versions:
        assert _v(version) >= max(versions)


def test_the_lock_carries_the_same_version():
    """A release bumps pyproject.toml AND uv.lock; a lock left behind installs a package that reports the old version."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    locked = [p["version"] for p in lock["package"] if p["name"] == "slopymemory"]
    assert locked == [version], f"uv.lock says {locked}, pyproject.toml says {version}: bump both"


def test_install_ps1_carries_the_same_version():
    """install.ps1 downloads the tag archive of its own $Version: a release bumps it with pyproject.toml."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    m = re.search(r"^\$Version = '([0-9.]+)'$", (ROOT / "install.ps1").read_text(encoding="ascii"), re.M)
    assert m and m.group(1) == version, f"install.ps1 says {m and m.group(1)}, pyproject.toml says {version}: bump both"
