"""CI grep: readings are parsed as data, never scraped from a table meant for people.

- No module under `accounts/sources/` uses regular expressions: a source parses a JSON document, nothing else.
- No file under `packages/` builds a regex over a table row that marks the account in use (`(in use)`,
  `In use:`), the kind of parser that broke when a table's layout changed.

Both are calibrated red on planted files.
"""

import ast
import re
from pathlib import Path

_CALLS = {
    "compile",
    "match",
    "search",
    "fullmatch",
    "findall",
    "finditer",
    "sub",
    "split",
}
_MARKERS = [r"\\\(in use\\\)", r"\(in use\)", "In use: ", "In use:"]
_ROW_MARKER = re.compile("(?i)" + "|".join(_MARKERS))


def offences(packages: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(packages.rglob("*.py")):
        if ".venv" in path.parts:
            continue
        tree = ast.parse(path.read_text(errors="replace"))
        modules = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name == "re"
        }
        functions = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "re"
            for alias in node.names
        }
        if "sources" in path.parts and (modules or functions):
            found.append(f"{path.name}: a source that uses regular expressions")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not (
                (isinstance(fn, ast.Name) and fn.id in functions)
                or (
                    isinstance(fn, ast.Attribute)
                    and fn.attr in _CALLS
                    and isinstance(fn.value, ast.Name)
                    and (fn.value.id == "re" or fn.value.id in modules)
                )
            ):
                continue
            pattern = (
                node.args[0]
                if node.args
                else next(
                    (kw.value for kw in node.keywords if kw.arg == "pattern"), None
                )
            )
            if pattern is not None and any(
                isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and _ROW_MARKER.search(part.value)
                for part in ast.walk(pattern)
            ):
                found.append(
                    f"{path.name}:{node.lineno}: a regex over a table row for people"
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
        "import re\nROW = re."
        + "compile(r'^(\\S+@\\S+)\\s+(\\"
        + marker[:-1]
        + "\\)|switch \\S+)\\s+(\\d+%|-)')"
    )
    (tmp_path / "pkg" / "table.py").write_text(row + "\n")
    assert len(offences(tmp_path)) == 2
    (sources / "scraper.py").write_text("import json\n")
    (tmp_path / "pkg" / "table.py").write_text("ROW = None\n")
    assert offences(tmp_path) == []


def test_multiline_parser_is_detected_without_flagging_adjacent_strings(
    tmp_path: Path,
) -> None:
    path = tmp_path / "example.py"
    path.write_text("import re\nrow = re.compile(\n    r'In use: (.*)'\n)\n")
    assert offences(tmp_path) == ["example.py:2: a regex over a table row for people"]
    path.write_text(
        "import re\nrow = re.compile(\n    r'other'\n)\nlabel = 'In use: '\n"
    )
    assert offences(tmp_path) == []


def test_multiline_call_in_a_fragment_still_counts(tmp_path: Path) -> None:
    path = tmp_path / "example.py"
    path.write_text("row = re.compile(\n    r'In use: (.*)'\n)\n")
    assert offences(tmp_path) == ["example.py:1: a regex over a table row for people"]
