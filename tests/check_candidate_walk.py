"""Calibrate only the candidate walk, one isolated process per fault.

Run from the tested tree with python -I -B tests/check_candidate_walk.py.
No files in that tree are patched. An invalid edit or broken test is not a detection.
"""

import argparse
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "packages/harness-core/src/harness_core/candidate.py"
sys.path[:0] = [str(path) for path in sorted((ROOT / "packages").glob("*/src"))]
NO_CHECK = ("    _check_lines(result, graphs, repos)", "    pass")
# m2 removed only the guard. With otherwise correct inputs it is a control,
# outside the eleven behavioral faults. m3 to m5 disable it too.
FAULTS = {
    "clean": [],
    "m1": [
        (
            "            shared = True\n",
            "            shared = True\n            parent, origin = commit, supplier\n            break\n",
        )
    ],
    "m3": [NO_CHECK, ("if member.hold or (needs and not blocked):", "if False:")],
    "m4": [NO_CHECK, ("if not (blocked or empty):", "if not empty:")],
    "m5": [
        NO_CHECK,
        (
            "{k: _replay_range(s, owners[k])",
            "{k: s if s.cut else _replay_range(s, owners[k])",
        ),
    ],
    "m6": [
        (
            "                found,\n                owner=named,",
            '                found,\n                hold="", held_by="", owner=named,',
        )
    ],
    "m7": [
        (
            "                not retry\n                and not adopt",
            "                not retry and not again\n                and not adopt",
        ),
        (
            "            sources[key] = source\n",
            '            if again and source.cut:\n                source = replace(source, parent=source.boundary, commits=source.own, cut=0, testing="", release="")\n            sources[key] = source\n',
        ),
    ],
    "m8": [('    if changed:\n        answer["transfers"] = changed', "    pass")],
    "m9": [
        (
            "            if m.hold\n            for k, s in m.sources.items()",
            "            if False\n            for k, s in m.sources.items()",
        )
    ],
    "m10": [
        (
            "m.unit, m.owner, selected, m.rechain, record.generation",
            'm.unit, m.owner, selected, m.rechain, "0" * 32',
        )
    ],
    "m11": [
        (
            "if all(set(s.commits) <= published[k] for k, s in member.sources.items()):",
            "if True:",
        )
    ],
    "m12": [
        ("if not (blocked or needs or member.hold):", "if not (blocked or needs):"),
        ("if needs or member.hold or blocked:", "if needs or blocked:"),
    ],
}


def variant(name: str) -> str:
    text = MODULE.read_text()
    for before, after in FAULTS[name]:
        if text.count(before) != 1:
            raise ValueError(f"{name} no longer matches this revision")
        text = text.replace(before, after)
    return text


def worker(name: str) -> int:
    import pytest

    from harness_core import candidate

    if Path(candidate.__file__).resolve() != MODULE:
        raise RuntimeError("The test would use another checkout")
    if name != "clean":
        exec(compile(variant(name), str(MODULE), "exec"), candidate.__dict__)

    class Outcome:
        assertion = False
        broken = False

        def pytest_runtest_makereport(self, item: Any, call: Any) -> None:
            if call.excinfo:
                if call.when == "call" and call.excinfo.errisinstance(AssertionError):
                    self.assertion = True
                else:
                    self.broken = True

    seen = Outcome()
    result = pytest.main(
        [
            "-q",
            "-x",
            "-p",
            "no:cacheprovider",
            "--tb=short",
            "tests/test_candidate.py",
            "-k",
            "seeded_candidate_walk",
        ],
        plugins=[seen],
    )
    if result == pytest.ExitCode.TESTS_FAILED and seen.assertion and not seen.broken:
        return 10
    return 0 if result == pytest.ExitCode.OK else 2


def attempt(name: str, limit: int) -> str:
    from harness_core.processes import finish_group

    with tempfile.TemporaryDirectory() as home:
        env = dict(
            PATH=os.environ["PATH"],
            LANG="C.UTF-8",
            HOME=home,
            TMPDIR=home,
            HARNESS_COLOPHON_BIN="/nonexistent",
            GIT_TERMINAL_PROMPT="0",
            PYTHONDONTWRITEBYTECODE="1",
        )
        for key in ("STATE", "CONFIG", "CACHE", "DATA", "RUNTIME"):
            folder = Path(home, key)
            folder.mkdir(mode=0o700)
            env["XDG_" + key + ("_DIR" if key == "RUNTIME" else "_HOME")] = str(folder)
        proc = subprocess.Popen(
            [sys.executable, "-IB", __file__, "--worker", name],
            cwd=ROOT,
            env=env,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            return "timed out"
        finally:
            finish_group(proc)
    if name == "clean":
        return "passed" if not code else "baseline failed"
    return {0: "survived", 10: "detected"}.get(code, "broken")


def stop(number: int, frame: Any) -> None:
    raise SystemExit(128 + number)


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--check-anchors", action="store_true")
    cli.add_argument("--worker", choices=FAULTS, help=argparse.SUPPRESS)
    cli.add_argument(
        "--limit", type=int, default=1200, help="seconds per isolated walk"
    )
    args = cli.parse_args()
    if args.worker:
        return worker(args.worker)
    for name in FAULTS:
        compile(variant(name), str(MODULE), "exec")
    if args.check_anchors:
        print("All eleven fault edits match and compile")
        return 0
    signal.signal(signal.SIGTERM, stop)
    states: dict[str, str] = {}
    for name in FAULTS:
        states[name] = attempt(name, args.limit)
        print(name, states[name], flush=True)
        if states["clean"] != "passed":
            return 2
    print(sum(s == "detected" for s in states.values()), "of 11 detected")
    if set(states.values()) - {"passed", "detected", "survived"}:
        return 2
    return int("survived" in states.values())


if __name__ == "__main__":
    raise SystemExit(main())
