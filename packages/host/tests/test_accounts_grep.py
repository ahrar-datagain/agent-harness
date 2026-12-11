"""CI grep: readings are parsed as data, never scraped from a table meant for people.

- No module under `accounts/sources/` uses regular expressions: a source parses a JSON document, nothing else.
- No file under `packages/` builds a regex over a table row that marks the account in use (`(in use)`,
  `In use:`), the kind of parser that broke when a table's layout changed.

Both are calibrated red on planted files.
"""

import re
from pathlib import Path

_REGEX_CALL = re.compile(
    r"\bre\.(?:compile|match|search|fullmatch|findall|finditer|sub|split)\("
)
_IMPORTS_RE = re.compile(r"^\s*(?:import re\b|from re import)", re.MULTILINE)
_MARKERS = [r"\\\(in use\\\)", r"\(in use\)", "In use: ", "In use:"]
_ROW_MARKER = re.compile("(?i)" + "|".join(_MARKERS))


def offences(packages: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(packages.rglob("*.py")):
        if ".venv" in path.parts:
            continue
        text = path.read_text(errors="replace")
        if "sources" in path.parts and _IMPORTS_RE.search(text):
            found.append(f"{path.name}: a source that uses regular expressions")
        for number, line in enumerate(text.splitlines(), start=1):
            if _REGEX_CALL.search(line) and _ROW_MARKER.search(line):
                found.append(
                    f"{path.name}:{number}: a regex over a table row for people"
                )
    return found


def test_no_table_scraping_in_the_repository() -> None:
    packages = Path(__file__).resolve().parents[2]
    assert packages.name == "packages"
    assert offences(packages) == []


def test_the_grep_is_red_on_planted_parsers(tmp_path: Path) -> None:
    sources = tmp_path / "pkg" / "sources"
    sources.mkdir(parents=True)
    (sources / "scraper.py").write_text("import re\nROWS = []\n")
    marker = "(in " + "use)"
    row = (
        "ROW = re."
        + "compile(r'^(\\S+@\\S+)\\s+(\\"
        + marker[:-1]
        + "\\)|switch \\S+)\\s+(\\d+%|-)')"
    )
    (tmp_path / "pkg" / "table.py").write_text(row + "\n")
    assert len(offences(tmp_path)) == 2
    (sources / "scraper.py").write_text("import json\n")
    (tmp_path / "pkg" / "table.py").write_text("ROW = None\n")
    assert offences(tmp_path) == []
