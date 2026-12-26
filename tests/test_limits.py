"""Nothing lies here switched off without a day."""

import re
import tomllib
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).parents[1]
SAID = tomllib.loads((HERE / "limits.toml").read_text())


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
