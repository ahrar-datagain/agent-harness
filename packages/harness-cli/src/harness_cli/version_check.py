"""The full check of one commit of the harness: the rules in one place, and every test in parts on all machines that take some.

A red test is unsteady, and not red, only if all of this holds: at most three are red, nothing near them has changed since the version
that is live, which was green, and it then passes three times alone and once more among those it ran with, on the same machine.
Whatever is missing or doesn't fit is no result, and no result is never green."""

import ast
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, Final, NamedTuple, cast

from harness_core import calm_git, results
from harness_core.errors import HarnessError

type Row = dict[str, Any]
GREEN, RED, NONE = "GREEN", "RED", "NO RESULT"
PARTS: Final = 60
MOST_RED, TIMES = 3, 3
PYTEST: Final = ("uv", "run", "--no-sync", "pytest", "-q", "-p", "no:cacheprovider")
RULES: Final = (
    "uv lock --check",
    "uv run --no-sync ruff format --check .",
    "uv run --no-sync ruff check .",
    "uv run --no-sync pyright --threads 2",
    "uv run --no-sync harness skills validate",
    "uv run --no-sync python tests/check_release_step.py limits",
)
_ALL: Final = 'r=0; while read -r c; do o=$($c 2>&1 </dev/null) || { r=1; echo "$o" | tail -15; echo "FAIL $c"; }; done <<"X"\n%s\nX\nexit $r'


class Verdict(NamedTuple):
    word: str
    why: tuple[str, ...]


class Check:
    def __init__(self, root: Path, commit: str, live: str, folder: Path) -> None:
        self.root, self.commit, self.live, self.at = root, commit, live, folder

    def run(self, name: str, on: str, size: Sequence[str], command: Sequence[str]) -> Row:  # fmt: skip
        """One run in a copy of this version on a machine that has room, and its report. Empty if there is none that can be read."""
        file = self.at / f"{name}.json"
        file.unlink(missing_ok=True)
        call = [sys.executable, "-m", "harness_cli", "run", "--on", on, "--commit", self.commit, "--for", "release", "--wait", "20m", "--limit", "10m", "--disk", "1", "--label", f"{self.commit[:8]} {name}", *size, "--report", str(file), "--", *command]  # fmt: skip
        with (self.at / f"{name}.log").open("wb") as log:
            subprocess.run(call, cwd=self.root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=3000)  # fmt: skip
        try:
            found = results.read_report(file)
        except HarnessError:
            return {}
        return found if found.get("commit") == self.commit else {}

    def tests(self, name: str, on: str, *which: str, parts: int = 0) -> Row:
        size = ["--cores", "1", "--memory", "1.2", *(["--parts", str(parts)] if parts else []), "--tests"]  # fmt: skip
        return self.run(name, on, size, [*PYTEST, *which])

    def rules(self) -> list[str]:
        its = self.run("rules", "auto", ["--cores", "2", "--memory", "5"], ["sh", "-c", _ALL % "\n".join(RULES)])  # fmt: skip
        if its.get("outcome") != "finished":
            raise _Nothing(f"the rules: {its.get('reason') or 'no report'}")
        if not its["exit_code"]:
            return []
        said = (self.at / "rules.log").read_text(errors="replace").splitlines()
        return [f"{x.removeprefix('FAIL ')} says no" for x in said if x.startswith("FAIL ")] or ["a rule says no"]  # fmt: skip

    def verdict(self) -> Verdict:
        with ThreadPoolExecutor(2) as two:
            rules, tests = two.submit(self.rules), two.submit(self.tests, "tests", "all", parts=PARTS)  # fmt: skip
            try:
                red = rules.result()
                red += [] if red else self._red(tests.result())
            except _Nothing as exc:
                return Verdict(NONE, (str(exc),))
        return Verdict(RED if red else GREEN, tuple(red))

    def _red(self, first: Row) -> list[str]:
        if not _ran(first):
            raise _Nothing(f"the tests: {first.get('outcome', 'no report')} {first.get('reason', '')}")  # fmt: skip
        its = first["tests"]
        parts = [part for part in its["parts"] if part.get("given")]
        red = [*its["not_passed"]]
        steady = {name: why for name in red if (why := self._changed(name))}
        if len(red) > MOST_RED or steady:
            return [f"{name}" + (f" ({steady[name]})" if name in steady else "") for name in red]  # fmt: skip
        found = list[str]()
        for name in red:
            part = next(one for one in parts if name in one["given"])
            # harness: allow-loop-io at most three red tests, each asked again
            again = [self.tests("alone", part["on"], name) for _ in range(TIMES)]
            again.append(self.tests("company", part["on"], *part["given"]))
            if any(not _ran(one) or name in one["tests"]["not_passed"] for one in again):  # fmt: skip
                found.append(f"{name} (red again)")
        skipped = {*its["skipped_names"]} - self._usual()
        if skipped and not found:
            more = self.tests("skipped", "auto", *sorted({name.partition("::")[0] for name in skipped}))  # fmt: skip
            if not _ran(more) or skipped & {*more["tests"]["skipped_names"]}:
                raise _Nothing(f"{len(skipped)} tests were skipped that usually run, such as {min(skipped)}")  # fmt: skip
            found += [f"{name} (skipped at first)" for name in more["tests"]["not_passed"]]  # fmt: skip
        return found

    def _usual(self) -> set[str]:
        """The tests that were skipped in the last green check as well."""
        with_it = self.at.parent / "skipped.json"
        return {*json.loads(with_it.read_text())} if with_it.is_file() else {*self.skipped()}  # fmt: skip

    def skipped(self) -> list[str]:
        with_it = self.at / "tests.json"
        return [*results.read_report(with_it)["tests"]["skipped_names"]] if with_it.is_file() else []  # fmt: skip

    def _show(self, commit: str, file: str) -> str:
        return calm_git.look(self.root, "show", f"{commit}:{file}", missing=True).decode(errors="replace")  # fmt: skip

    def _changed(self, name: str) -> str:
        """What near this test is new. Then it can really be red, however often it passes alone."""
        file = name.partition("::")[0]
        text = self._show(self.commit, file)
        out = calm_git.look(self.root, "diff", "--name-only", "--no-renames", self.live, self.commit, "--")  # fmt: skip
        mapped = tomllib.loads(self._show(self.commit, ".harness.toml"))["verify"]["mappings"]  # fmt: skip
        ours = _imported(file, text)
        for one in out.decode(errors="replace").splitlines():
            module = re.sub(r"(/__init__)?\.py$", "", one)
            near = one in (file, "pyproject.toml", "uv.lock") or file in mapped.get(one, ())  # fmt: skip
            near |= one.endswith("conftest.py") and PurePosixPath(file).is_relative_to(PurePosixPath(one).parent)  # fmt: skip
            if near or one.endswith(".py") and any(module == x or module.endswith(f"/src/{x}") for x in ours):  # fmt: skip
                return f"{one} is new"
        return ""


class _Nothing(Exception):
    """Nobody can say whether it is green."""


def _ran(report: Row) -> bool:
    """Whether every test that was found has one result, and nothing else went wrong."""
    its = cast(Row, report.get("tests") or {})
    return report.get("outcome") == "finished" and report.get("proof") == "tests" and bool(its.get("tests")) and not its["wrong"]  # fmt: skip


def _imported(file: str, text: str) -> Collection[str]:
    """The modules that a test names in its imports, as paths."""
    names = set[str]()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            names |= {one.name for one in node.names}
        elif isinstance(node, ast.ImportFrom):
            parts = PurePosixPath(file).parts
            base = ".".join([*(parts[: len(parts) - node.level] if node.level else ()), *filter(None, [node.module])])  # fmt: skip
            names |= {base, *(f"{base}.{one.name}" for one in node.names)}
    return {one.replace(".", "/") for one in names}
