"""Rules for code that are YAML files, ours and a project's: ast-grep finds, and only where a change has been counts."""

import difflib
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

RULES: Final = Path(__file__).with_name("rules")
OWN: Final = ".harness/rules"
PART: Final = "part."
"""What begins so says what a file consists of. Every other rule names a fault, whatever its severity is."""


class BrokenRule(ValueError):
    """A rule file that ast-grep refuses. Without it nobody knows what the others would have found."""


class Hit(NamedTuple):
    rule: str
    first: int
    last: int
    start: int
    """In bytes, like `end`."""
    end: int
    text: str
    says: str
    fix: str


_ONLY_SAID: Final = re.compile(r"\s*(?:$|//|#(?:\s|$))")


class Change(NamedTuple):
    lines: frozenset[int]
    """New or other than before."""
    at: frozenset[int]
    """These, and the lines beside each place where something is gone that was more than a comment."""
    gone: Mapping[int, int]
    """The last line with text above each place where something is gone, with the line that opens the block in which that stood, or 0."""


def _ask(
    repo: Path, rules: Sequence[Path], files: Sequence[str]
) -> subprocess.CompletedProcess[str]:
    said = (one.read_text("utf-8").strip().removeprefix("---") for one in rules)
    program = Path(sys.executable).with_name("ast-grep")
    ask = (program, "scan", "--json=stream", "--inline-rules", "\n---\n".join(said))
    return subprocess.run(
        [*ask, "--", *files],
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def rules(repo: Path) -> list[Path]:
    return [*sorted(RULES.glob("*.y*ml")), *sorted((repo / OWN).glob("*.y*ml"))]


def scan(
    repo: Path, files: Sequence[str], only: Sequence[Path] | None = None
) -> dict[str, list[Hit]]:
    """All that the rules find in these files, in one pass."""
    asked = rules(repo) if only is None else only
    found: dict[str, list[Hit]] = {}
    if not files:
        return found
    done = _ask(repo, asked, files)
    if done.returncode not in (0, 1):
        for one in asked:
            alone = _ask(repo, [one], files[:1])
            if alone.returncode not in (0, 1):
                why = [line for line in alone.stderr.splitlines() if "error:" in line]
                raise BrokenRule(f"ast-grep refuses {one}: {' '.join(why)[:300]}")
        raise BrokenRule(f"ast-grep ended with {done.returncode}: {done.stderr[:300]}")
    for line in filter(None, done.stdout.split("\n")):
        row = cast(dict[str, Any], json.loads(line))
        lines, at = row["range"], row["range"]["byteOffset"]
        text = row["text"].removesuffix("\r")
        end = at["end"] - (text != row["text"])
        place = lines["start"]["line"] + 1, lines["end"]["line"] + 1, at["start"], end
        hit = Hit(row["ruleId"], *place, text, row["message"], row["note"] or "")
        found.setdefault(row["file"], []).append(hit)
    return found


def _around(now: Sequence[str], first: int, gone: Sequence[str]) -> tuple[int, int]:
    def deep(line: str) -> int:
        return len(line) - len(line.lstrip())

    its = next((deep(line) for line in gone if line.strip()), 0)
    above = next((n for n in range(first, 0, -1) if now[n - 1].strip()), 0)
    return above, next((n for n in range(above, 0, -1) if now[n - 1].strip() and deep(now[n - 1]) < its), 0)  # fmt: skip


def change(before: str | None, after: str) -> Change:
    """Other line ends are no change: a checkout can have others than the commit."""
    now = after.replace("\r\n", "\n").split("\n")
    if before is None:
        every = frozenset(range(1, len(now) + 1))
        return Change(every, every, {})
    lines: set[int] = set()
    beside: set[int] = set()
    gone: dict[int, int] = {}
    was = before.replace("\r\n", "\n").split("\n")
    match = difflib.SequenceMatcher(None, was, now)
    for tag, old, old_end, first, end in match.get_opcodes():
        if tag == "delete":
            above, opens = _around(now, first, was[old:old_end])
            gone[above] = max(opens, gone.get(above, 0))
            if all(_ONLY_SAID.match(line) for line in was[old:old_end]):
                continue
            beside.update((first, first + 1) if was[old][:1] in (" ", "\t") else (first + 1,))  # fmt: skip
        elif tag != "equal":
            lines.update(range(first + 1, end + 1))
    return Change(frozenset(lines), frozenset(lines | beside), gone)


def faults(hits: Sequence[Hit], where: Change) -> Iterator[Hit]:
    """The hits that a change has touched. One is touched too if a line is gone from its middle or from the end of its block."""
    for hit in hits:
        same = where.lines.isdisjoint(range(hit.first, hit.last + 1))
        whole = where.gone.keys().isdisjoint(range(hit.first, hit.last))
        ends = where.gone.get(hit.last, 0) < hit.first
        if not (same and whole and ends) and not hit.rule.startswith(PART):
            yield hit


def places(found: Iterable[tuple[str, int]], files: int = 3, lines: int = 3) -> str:
    """Where many findings are, in one line: the files with most of them first, and the first lines of each."""
    of: dict[str, list[int]] = {}
    for path, line in sorted(found):
        of.setdefault(path, []).append(line)
    most = sorted(of, key=lambda path: -len(of[path]))
    said = [
        f"{' '.join(path.split())}:{', '.join(map(str, of[path][:lines]))}"
        + (f" (+{more})" if (more := len(of[path]) - lines) > 0 else "")
        for path in most[:files]
    ]
    if rest := most[files:]:
        said.append(f"{sum(len(of[path]) for path in rest)} in {len(rest)} more files")
    return " · ".join(said)
