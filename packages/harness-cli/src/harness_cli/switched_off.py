"""Nothing of the harness lies switched off without a day: what is built is on, and a holding order has an end (`limits.toml`)."""

import re
import sys
import tomllib
from datetime import date, timedelta
from pathlib import Path


def wrong(root: Path, today: date) -> list[str]:
    rows = tomllib.loads((root / "limits.toml").read_text())["off"]
    code = "\n".join(one.read_text() for one in root.glob("packages/*/src/**/*.py"))
    there = re.findall(r"^([A-Z_]+)(?:: .+)? = False\b", code, re.MULTILINE)
    said = [f"{one} is off and not in the list" for one in there if one not in rows]
    for name, row in rows.items():
        if "decided" not in row:
            last = min(row["until"], row["entered"] + timedelta(days=3))
            said += [f"{name} has to be on or gone since {last}"] if today > last else []  # fmt: skip
    return said


if __name__ == "__main__":
    sys.exit("\n".join(wrong(Path.cwd(), date.today())) or 0)
