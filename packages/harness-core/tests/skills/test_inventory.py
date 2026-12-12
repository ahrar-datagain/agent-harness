"""Release checks independent of the manifest generator."""

import hashlib
import json
import tomllib
from pathlib import Path

import pytest

from harness_core.skills import tree


def test_shipped_inventory() -> None:
    root = Path(__file__).resolve().parents[4]
    folder = root / "skills"
    path = folder / "manifest.json"
    assert path.is_file(), "missing release pin"
    manifest = json.loads(path.read_bytes())
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]

    def included(path: Path) -> bool:
        while path != folder:
            if tree.leftover(path.name, path.lstat().st_mode):
                return False
            path = path.parent
        return True

    expected = {
        skill.name: [
            {
                "path": f.relative_to(skill).as_posix(),
                "bytes": f.stat().st_size,
                "sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
            }
            for f in sorted(skill.rglob("*"), key=lambda p: p.as_posix())
            if f.is_file() and included(f)
        ]
        for skill in folder.iterdir()
        if skill.is_dir() and included(skill)
    }
    assert len(expected["centaur"]) >= 5
    assert manifest == {
        "schema": "agent-harness/skills/1",
        "harness_version": version,
        "skills": expected,
    }


@pytest.mark.parametrize("damage", ["stale", "partial"])
def test_the_entry_and_link_alone_cannot_decide_presence(
    release: Path, damage: str
) -> None:

    old = release / "skills/example"
    from harness_core import skills

    inventory = skills.build_manifest(release, harness_version="1.0.0")
    (release / "skills/manifest.json").write_bytes(inventory)
    pin = hashlib.sha256(inventory).hexdigest()
    home = skills.Home("example", release.parent / "target")
    state = release.parent / "state"
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    link = home.skills_dir / "example"
    entry = (link / "SKILL.md").read_bytes()
    ref = old / "references/note.md"
    if damage == "stale":
        ref.write_text("Old content.\n")
    else:
        ref.unlink()
    assert (link / "SKILL.md").read_bytes() == entry
    assert link.resolve() == old
    result = skills.check(release, [home], state_dir=state, pin=pin)
    assert not result.ok
    assert result.rows[0].state == "incomplete"
