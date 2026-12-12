"""One disposable process. The caller checks these observations against its approved inputs."""

import json
import sys
from collections.abc import Iterable
from contextlib import ExitStack, redirect_stdout
from dataclasses import asdict
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import Any

from harness_core import matrix, skills
from harness_core.checks import compatibility
from harness_core.decisions import database


def exercise(tree: Path, lib: Path) -> dict[str, Any]:
    packages = sorted(
        p.name
        for p in (tree / "packages").glob("*/src/*")
        if (p / "__init__.py").is_file()
    )
    for name in packages:
        origin = import_module(name).__file__
        assert origin and Path(origin).resolve() == lib / name / "__init__.py"
    from harness_cli import main

    assert main(["--help"]) == 0
    skills.Budgets.load()
    tests = "packages.harness-core.tests."

    def check(name: str) -> ModuleType:
        return import_module(tests + "checks.test_" + name)

    claims = check("claims")
    calibration = check("calibration")
    journey = check("journey")
    leftovers = check("leftovers")
    challenges = check("challenges_matrix")
    publication = import_module(tests + "test_publication_matrix")
    watch = import_module("packages.harness-agentd.tests.test_watch_group")

    def decide(items: tuple[matrix.CaseInput, ...]) -> Iterable[matrix.Outcome]:
        for item in items:
            (step,) = item.payload["steps"]
            project = item.payload["project"]
            if item.proposal in (1, 2):
                result = claims.compare(step, claims.Receiver(project=project)).decision
            else:
                owner = calibration if item.proposal == 5 else journey
                result = owner.decision({**step, "project": project})
            yield matrix.Outcome(item.id, result[0], reason=result[1])

    with ExitStack() as stack:
        handoffs = leftovers.Handoffs(stack)
        scratch = Path(stack.enter_context(TemporaryDirectory()))
        adapters: dict[int, matrix.Checker] = {
            1: decide,
            2: decide,
            3: publication.check_times,
            4: lambda batch: map(check("freshness").replay, batch),
            5: decide,
            6: lambda batch: map(check("coverage").replay, batch),
            7: lambda batch: (leftovers.replay(item, handoffs)[0] for item in batch),
            8: check("target").check_targets,
            9: check("scope").check_scopes,
            10: check("brief").read_batch,
            11: lambda batch: challenges.batch(scratch, batch),
            12: decide,
            13: check("corrections").check_corrections,
            14: check("review").batch,
            15: check("premise").check_premises,
            16: check("assignment").check_assignments,
            17: watch.check_watches,
        }
        observations: dict[int, list[dict[str, Any]]] = {}
        errors: list[int] = []

        def measure(items: tuple[matrix.CaseInput, ...]) -> Iterable[matrix.Outcome]:
            proposal = items[0].proposal
            results = observations[proposal] = []
            try:
                for outcome in adapters[proposal](items):
                    results.append(asdict(outcome))
                    yield outcome
            except Exception:
                errors.append(proposal)
                raise

        report = matrix.run_matrix(dict.fromkeys(adapters, measure))
    for module_name, module in tuple(sys.modules.items()):
        root = module_name.partition(".")[0]
        if root in packages and module.__file__:
            assert Path(module.__file__).resolve().is_relative_to(lib / root)
    return dict(
        observations=observations,
        errors=errors,
        issues=report.issues,
        generation=compatibility.CURRENT,
        marker=f"agent-harness/decision-sqlite/{database.FORMAT}",
        packages=packages,
    )


if __name__ == "__main__":
    with redirect_stdout(sys.stderr):
        result = exercise(Path(sys.argv[1]), Path(sys.argv[2]))
    print(json.dumps(result))
