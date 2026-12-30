import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import results
from harness_core.errors import HarnessError

type Row = dict[str, Any]
GREEN, RED, NONE = "GREEN", "RED", "NO RESULT"
RULES: Final = (
    "uv lock --check",
    "uv run --no-sync ruff format --check .",
    "uv run --no-sync ruff check .",
    "uv run --no-sync pyright --threads 2",
    "uv run --no-sync harness skills validate",
    "uv run --no-sync python -m harness_cli.switched_off",
    "uv run --no-sync python promises/compare.py",
)
_ALL: Final = 'r=0; while read -r c; do o=$($c 2>&1 </dev/null) || { r=1; echo "$o" | tail -15; echo "FAIL $c"; }; done <<"X"\n%s\nX\nexit $r'


class Verdict(NamedTuple):
    word: str
    why: tuple[str, ...]


class Check:
    def __init__(self, root: Path, commit: str, folder: Path) -> None:
        self.root, self.commit, self.at = root, commit, folder

    def run(self, name: str, size: Sequence[str], command: Sequence[str]) -> Row:
        file = self.at / f"{name}.json"
        file.unlink(missing_ok=True)
        runner = 'test -f runtime.json || exec "$@"; exec python3 packages/harness-core/src/harness_core/version_there.py check uv run --locked -- "$@"'
        call = [sys.executable, "-m", "harness_cli", "run", "--on", "auto", "--commit", self.commit, "--for", "release"]
        call += ["--wait", "20m", "--limit", "10m", "--disk", "1", "--label", f"{self.commit[:8]} {name}", *size, "--report", str(file)]
        call += ["--", "sh", "-c", runner, "check", *command]
        with (self.at / f"{name}.log").open("wb") as log:
            subprocess.run(call, cwd=self.root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=3000)
        try:
            found = results.read_report(file)
        except HarnessError:
            return {}
        return found if found.get("commit") == self.commit else {}

    def verdict(self) -> Verdict:
        its = self.run("rules", ["--cores", "2", "--memory", "5"], ["sh", "-c", _ALL % "\n".join(RULES)])
        if its.get("outcome") != "finished" or its["exit_code"] == 75:
            return Verdict(NONE, (f"the rules: {its.get('reason') or 'no report'}",))
        if not its["exit_code"]:
            return Verdict(GREEN, ())
        said = (self.at / "rules.log").read_text(errors="replace").splitlines()
        red = [f"{x.removeprefix('FAIL ')} says no" for x in said if x.startswith("FAIL ")]
        return Verdict(RED, tuple(red or ["a rule says no"]))
