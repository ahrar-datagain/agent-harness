"""Nothing here grows above its number in `limits.toml`, and nothing lies here switched off without a day."""

import os
import re
import tomllib
from datetime import date, timedelta
from pathlib import Path, PurePosixPath

import pytest

from harness_core import calm_git, parity

HERE = Path(__file__).parents[1]
SAID = tomllib.loads((HERE / "limits.toml").read_text())
MOST = [(unit, *one) for unit in ("KB", "bytes", "files") for one in SAID[unit].items()]
MADE = {*parity.DEFAULT_REGENERABLE_DIRS, "build", "dist"}


def count(root: Path, unit: str, pattern: str) -> int:
    """What Git knows and lies there. In an export without Git everything, but not what a run has made."""
    if (root / ".git").exists():
        known = os.fsdecode(calm_git.look(root, "ls-files", "-z")).split("\0")
    else:
        paths = [one.relative_to(root) for one in root.rglob("*")]
        known = [str(one) for one in paths if MADE.isdisjoint(one.parts)]
    found = [root / one for one in {*known} if PurePosixPath(one).full_match(pattern)]
    # Read whole, so that whoever remembers what a test has read sees when one of them changes.
    sizes = [
        len(os.fsencode(one.readlink()) if one.is_symlink() else one.read_bytes())
        for one in found
        if one.is_symlink() or one.is_file()
    ]
    return {"files": len(sizes), "bytes": sum(sizes), "KB": -(-sum(sizes) // 1024)}[unit]  # fmt: skip


@pytest.mark.parametrize(("unit", "pattern", "most"), MOST)
def test_nothing_grows_above_its_number(unit: str, pattern: str, most: int) -> None:
    over = count(HERE, unit, pattern) - most
    assert over <= 0, (
        f"The harness is at its limit, you are {over:,} {unit} over in `{pattern}`. Shorten what you have written yourself, or"
        " ask your lead for a higher number. Take out no test for it, and delete nothing of others that you haven't understood."
    )


def test_one_file_more_is_counted(tmp_path: Path) -> None:
    for name in ("test_a.py", "deep/test_b.py", ".venv/test_c.py", "docs/a/b.md"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("four")
    assert [count(tmp_path, *one) for one in (("files", "**/test_*.py"), ("files", "docs/**"), ("bytes", "**"), ("KB", "**"))] == [2, 1, 12, 1]  # fmt: skip


def wrong(rows: dict[str, dict[str, date]], code: str, today: date) -> list[str]:
    there = re.findall(r"^([A-Z_]+)(?:: .+)? = False\b", code, re.MULTILINE)
    said = [f"{one} is off and not in the list" for one in there if one not in rows]
    for name, row in rows.items():
        if "decided" not in row:
            last = min(row["until"], row["entered"] + timedelta(days=3))
            said += (
                [f"{name} has to be on or gone since {last}"] if today > last else []
            )
    return said


def test_nothing_is_switched_off_without_a_day() -> None:
    code = "\n".join(one.read_text() for one in HERE.glob("packages/*/src/**/*.py"))
    assert wrong(SAID["off"], code, date.today()) == []
    day = date(2026, 1, 1)
    rows = {"OLD": {"entered": day, "until": day + timedelta(days=9)}, "asked": {"decided": day}}  # fmt: skip
    code = "NEW: Final = False  # later\nOLD = False\nON = True\n"
    assert wrong(rows, code, date(2026, 1, 4)) == ["NEW is off and not in the list"]
    assert "OLD has to be on or gone since 2026-01-04" in wrong(rows, code, date(2026, 1, 5))  # fmt: skip
