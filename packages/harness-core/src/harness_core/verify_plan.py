"""Resolve a per-checkout test command and bind the selected inputs to its receipt."""

import hashlib
import json
import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness_core import mapped_runner, needs, verify_inputs
from harness_core.errors import HarnessError
from harness_core.verify_policy import VerifyPolicy

PYTEST = "pytest-mapped"
NODE = "node-test"
PYTEST_LOCAL_DOMAIN = "mapped-pytest-v3"
PRIVATE_HOME_PROTOCOL = "private-home-v1"
_PY_MANIFESTS = (
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
)


def _local_domain(step: str) -> str:
    """Older passes of pytest don't count: they could have taken over from their caller that assertions were off."""
    return PYTEST_LOCAL_DOMAIN if step == PYTEST else verify_inputs.DOMAIN


def _pytest_declared(repo: Path) -> bool:
    if any((repo / name).is_file() for name in _PY_MANIFESTS[:4]):
        return True
    for name in ("setup.cfg", "tox.ini"):
        config = repo / name
        if config.is_file() and any(
            line.strip() in ("[tool:pytest]", "[pytest]")
            for line in config.read_text().splitlines()
        ):
            return True
    project = repo / "pyproject.toml"
    if not project.is_file():
        return False
    with project.open("rb") as stream:
        return "pytest" in tomllib.load(stream).get("tool", {})


def _node_declared(repo: Path) -> bool:
    """Only this one command counts. No shell and no script is run just because `package.json` names it."""
    manifest = repo / "package.json"
    if not manifest.is_file():
        return False
    doc: dict[str, Any] = json.loads(manifest.read_bytes())
    return doc.get("scripts", {}).get("test") == "node --test"


def _declared(owner: str, step: str, policy: VerifyPolicy) -> tuple[str, ...] | None:
    runner = "pytest" if step == PYTEST else "node"
    return policy.commands.get(owner, {}).get(runner)


def portable_runner(owner: str, step: str, policy: VerifyPolicy) -> str:
    """Portable requirement, independent of executable lookup and machine identity."""
    return _runner_key(
        step, _declared(owner, step, policy), getattr(policy, "isolate_tests", False)
    )


def default_runner(step: str, key: str) -> bool:
    """Compare the bound declaration, without resolving tools in a different checkout."""
    if key == _runner_key(step, None, False):
        return True
    if step == PYTEST:
        return any(
            key == _runner_key(step, (f"{env}/bin/python", "-m", "pytest"), False)
            for env in _PYTHON_ENVS
        )
    return step == NODE and key == _runner_key(step, ("node", "--test"), False)


_PYTHON_ENVS = (".venv", "venv")


def _runner_key(step: str, declared: tuple[str, ...] | None, isolated: bool) -> str:
    protocol = PRIVATE_HOME_PROTOCOL if isolated else None
    spec = (step, "execution-v1", isolated, protocol, declared)
    return hashlib.sha256(json.dumps(spec, separators=(",", ":")).encode()).hexdigest()


def _command(repo: Path, owner: str, step: str, policy: VerifyPolicy) -> list[str]:
    declared = _declared(owner, step, policy)
    if declared:
        exe, *args = declared
        if exe != "node":
            return [str(repo / exe), *args]
    elif step == PYTEST:
        if not _pytest_declared(repo):
            return []
        for env in _PYTHON_ENVS:
            python = repo / env / "bin/python"
            if python.is_file():
                return [str(python), "-m", "pytest"]
        return [str(repo / ".venv/bin/python"), "-m", "pytest"]
    elif _node_declared(repo):
        args = ["--test"]
    else:
        return []
    env = mapped_runner.project_env(repo)
    node = shutil.which("node", path=env["PATH"])
    return [node or str(repo / "node_modules/.bin/node"), *args]


@dataclass(frozen=True)
class Plan:
    name: str
    repo: Path
    label: str
    command: list[str]
    tests: list[str]
    runner_hash: str
    idle: float
    inputs: verify_inputs.Snapshot = field(
        default=verify_inputs.Snapshot("", "unknown"), compare=False
    )
    declaration: str = ""

    @property
    def signature(self) -> str:
        return self.inputs.bind(self.runner_hash, domain=_local_domain(self.name))

    def execute(self) -> mapped_runner.StepResult:
        if not self.command:
            return mapped_runner.StepResult(
                self.name,
                self.label,
                "unverified",
                0,
                [],
                needs.tests_of(self.repo, self.tests)
                or f"no test command known for {self.label}",
            ).with_execution(self.tests)
        run = (
            mapped_runner.run_pytest if self.name == PYTEST else mapped_runner.run_node
        )
        return run(self.repo, self.label, self.command, self.tests, self.idle)


def loader_names(python: list[str], node: list[str]) -> set[str]:
    loaders: set[str] = set()
    for batch, configs in (
        (python, (*_PY_MANIFESTS, "conftest.py")),
        (node, ("package.json",)),
    ):
        for directory in {d for test in batch for d in Path(test).parents}:
            loaders.update((directory / name).as_posix() for name in configs)
    return loaders


def snapshot(
    repo: Path, targets: list[str], python: list[str], node: list[str]
) -> verify_inputs.Snapshot:
    return verify_inputs.capture(repo, targets, loader_names(python, node))


def resolve(
    ws: Path,
    repo: Path,
    step: str,
    tests: list[str],
    policy: VerifyPolicy,
    inputs: verify_inputs.Snapshot,
) -> Plan:
    """The link to a program is never followed, because its spelling selects the environment. The reporter is part of the key: a
    pass from one that accepted weaker evidence must not last."""
    owner = repo.relative_to(ws).as_posix()
    label = repo.name if owner == "." else owner
    try:
        cmd = _command(repo, owner, step, policy)
        digest = hashlib.sha256(
            json.dumps(
                [
                    _local_domain(step),
                    owner,
                    step,
                    cmd,
                    tests,
                    policy.test_idle_seconds,
                    policy.mappings,
                ],
                sort_keys=True,
            ).encode()
        )
        if cmd and os.access(cmd[0], os.X_OK) and Path(cmd[0]).is_file():
            info = os.stat(cmd[0])
            digest.update(
                str((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)).encode()
            )
            if step == NODE:
                digest.update(mapped_runner.NODE_REPORTER.read_bytes())
            configs = _PY_MANIFESTS if step == PYTEST else ("package.json",)
            for name in (*configs, *tests):
                path = repo / name
                if path.is_file():
                    digest.update(os.fsencode(name))
                    with path.open("rb") as stream:
                        digest.update(hashlib.file_digest(stream, "sha256").digest())
            signature = digest.hexdigest()
        else:
            signature = ""
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise HarnessError(
            "verify_plan_invalid", detail={"reason": type(exc).__name__}
        ) from None
    return Plan(
        step,
        repo,
        label,
        cmd,
        tests,
        signature,
        policy.test_idle_seconds,
        inputs=inputs,
        declaration=portable_runner(owner, step, policy),
    )


def tree_bound(row: dict[str, Any]) -> bool:
    """Local-only tests cannot stand in for an execution on the committed tree."""
    plan: dict[str, Any] = row.get("proof_plan") or {}
    return plan.get("scope") == "tree" and "reason" not in plan


def matches(steps: list[dict[str, Any]], plans: list[Plan]) -> bool:
    """No step from another checkout, earlier runner or partial plan can cover a missing one."""
    actual = [s for s in steps if s.get("name") in (NODE, PYTEST)]
    if len(actual) != len(plans):
        return False
    for step, plan in zip(actual, plans, strict=True):
        if not (
            plan.signature
            and plan.inputs.scope != "unknown"
            and not step.get("reuse_error")
            and step.get("plan_hash") == plan.signature
            and step.get("status") == "passed"
            and step.get("ok") is True
            and step.get("repo") == plan.label
            and step.get("name") == plan.name
            and step.get("command", [])[-len(plan.tests) :] == plan.tests
        ):
            return False
    return True
