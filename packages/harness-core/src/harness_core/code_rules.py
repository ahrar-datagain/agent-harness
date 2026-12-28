"""Rules for code that are YAML files, ours and a project's: ast-grep finds, and only where a change has been counts."""

import difflib
import json
import subprocess
import sys
from collections.abc import Iterator, Sequence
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


class Change(NamedTuple):
    lines: frozenset[int]
    """New or other than before."""
    at: frozenset[int]
    """These, and the lines beside each place where something is gone."""
    gone: frozenset[int] = frozenset()
    """Right below each of these lines something is gone."""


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


def change(before: str | None, after: str) -> Change:
    """Other line ends are no change: a checkout can have others than the commit."""
    now = after.replace("\r\n", "\n").split("\n")
    if before is None:
        every = frozenset(range(1, len(now) + 1))
        return Change(every, every)
    lines: set[int] = set()
    beside: set[int] = set()
    gone: set[int] = set()
    was = before.replace("\r\n", "\n").split("\n")
    match = difflib.SequenceMatcher(None, was, now)
    for tag, old, _, first, end in match.get_opcodes():
        if tag == "delete":
            gone.add(first)
            beside.update((first, first + 1) if was[old][:1] in (" ", "\t") else (first + 1,))  # fmt: skip
        elif tag != "equal":
            lines.update(range(first + 1, end + 1))
    return Change(frozenset(lines), frozenset(lines | beside), frozenset(gone))


def faults(hits: Sequence[Hit], where: Change) -> Iterator[Hit]:
    """The hits that a change has touched. One is touched too if a line is gone from its middle."""
    for hit in hits:
        its, inside = range(hit.first, hit.last + 1), range(hit.first, hit.last)
        same = where.lines.isdisjoint(its) and where.gone.isdisjoint(inside)
        if not same and not hit.rule.startswith(PART):
            yield hit
