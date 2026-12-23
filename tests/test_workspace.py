"""The workspace root and its members stay in step.

The root is not a package: it depends on every member so that a plain `uv sync` installs the whole workspace.
These tests fail when a member is added under packages/ without being wired into the root, or drifts from it.
"""

import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _read(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _members() -> dict[str, Path]:
    """Map each member's distribution name to its folder."""
    members: dict[str, Path] = {}
    for manifest in sorted(ROOT.glob("packages/*/pyproject.toml")):
        members[_read(manifest)["project"]["name"]] = manifest.parent
    return members


def test_members_exist() -> None:
    assert _members(), "no workspace members found under packages/"


def test_every_package_folder_is_a_member() -> None:
    folders = {path for path in (ROOT / "packages").iterdir() if path.is_dir()}
    assert folders == set(_members().values())


def test_root_depends_on_every_member() -> None:
    root = _read(ROOT / "pyproject.toml")
    assert set(root["project"]["dependencies"]) == set(_members())


def test_root_sources_every_member_from_the_workspace() -> None:
    root = _read(ROOT / "pyproject.toml")
    sources = root["tool"]["uv"]["sources"]
    # The guard of the tests belongs to the test environment alone. As a member, a release would install it.
    guard = {"harness-tests-home": {"path": "tests/own_home"}}
    assert sources == {name: {"workspace": True} for name in _members()} | guard
    assert "harness-tests-home" in root["dependency-groups"]["dev"]


def test_members_share_the_root_python_range() -> None:
    expected = _read(ROOT / "pyproject.toml")["project"]["requires-python"]
    for name, folder in _members().items():
        actual = _read(folder / "pyproject.toml")["project"]["requires-python"]
        assert actual == expected, name


def test_members_ship_type_information() -> None:
    for name, folder in _members().items():
        module = name.replace("-", "_")
        assert (folder / "src" / module / "py.typed").is_file(), name
