"""The published line decides what counts as a complete candidate check."""

import hashlib
import json
import re
import tomllib
from pathlib import Path
from typing import cast

from harness_core import candidate_runs, parity, receipts, workspace_policy
from harness_core.candidate_store import Row, Store
from harness_core.errors import HarnessError

DEFAULT_TIMEOUT = 10.0
_KEYS = set(
    "name scope command limit_s parts on tool prepare prepare_hint runtimes platform_only must_pass".split()
)
_RUN = "outcome exit_code run started_at finished_at removed tools proof".split()
_TESTS = "tests passed skipped failed names results runtimes skipped_names".split()
_FULL = (["pytest"], ["python", "-m", "pytest"], ["uv", "run", "--no-sync", "pytest"])


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _word(v: object) -> bool:
    return isinstance(v, str) and bool(v) and v.isprintable() and v.strip() == v


def _words(v: object) -> bool:
    return type(v) is list and v != [] and all(map(_word, cast(list[object], v)))


def _argv(v: list[str]) -> bool:
    return _words(v) and not (
        Path(v[0]).name in {"sh", "bash", "zsh", "dash"} and "-c" in v
    )


def _valid(s: Row) -> bool:
    scope = s.get("scope", "command")
    limit, count = s.get("limit_s", 2700), s.get("parts", 1)
    ids = s.get("must_pass", [])
    others = s.get("platform_only", {})
    versions = s.get("runtimes", {})
    return (
        not s.keys() - _KEYS
        and _word(s.get("name"))
        and _argv(s.get("command", []))
        and ("prepare" not in s or _argv(s["prepare"]))
        and ("on" not in s or s["on"] == "here")
        and ("{repo}" not in s.get("prepare", []) or s.get("on") == "here")
        and ("prepare_hint" not in s or "prepare" in s and _word(s["prepare_hint"]))
        and (
            "tool" not in s
            or re.fullmatch(r"[a-z][a-z0-9_]*-[0-9]+", str(s["tool"])) is not None
        )
        and type(limit) is int
        and 0 < limit <= 999999
        and type(count) is int
        and 0 < count <= 200
        and scope in ("full", "selection", "required", "command")
        and (scope != "full" or s["command"] in _FULL)
        and (scope != "command" or not {"runtimes", "parts"}.intersection(s))
        and type(others) is dict
        and ("platform_only" not in s or scope == "full")
        and all(_word(k) and _word(v) for k, v in cast(Row, others).items())
        and ("must_pass" in s) == (scope == "required")
        and (scope != "required" or _words(ids) and len(ids) == len(set(ids)))
        and type(versions) is dict
        and all(
            _word(k) and type(v) is str and re.fullmatch(r"\d+(\.\d+)*", v)
            for k, v in cast(Row, versions).items()
        )
    )


def validate(section: object) -> list[Row]:
    data = cast(Row, section)
    if type(data) is not dict:
        raise workspace_policy.invalid(".harness.toml", "candidate", "expected_table")
    if (
        not data
        or data.keys() == {"required_checks"}
        and (data["required_checks"] == [] or _words(data["required_checks"]))
    ):
        return []
    if data.keys() != {"steps"} or type(data["steps"]) is not list:
        raise workspace_policy.invalid(".harness.toml", "candidate", "expected_steps")
    steps = cast(list[Row], data["steps"]).copy()
    names: set[str] = set()
    for i, step in enumerate(steps):
        if type(step) is not dict or not _valid(step) or step["name"] in names:
            raise workspace_policy.invalid(".harness.toml", f"candidate.steps.{i}")
        names.add(step["name"])
    full = [i for i, s in enumerate(steps) if s.get("scope") == "full"]
    if len(full) != 1:
        raise workspace_policy.invalid(
            ".harness.toml", "candidate.steps", "expected_full"
        )
    ids: set[str] = {x for s in steps for x in s.get("must_pass", [])}
    step = steps[full[0]]
    ids.update(step.get("platform_only", ()))
    steps[full[0]] = dict(step, allow_skips=sorted(ids))
    return steps


def approved(repo: Path, commit: str) -> list[Row]:
    entry = parity.read(repo, "ls-tree", "-z", commit, "--", ".harness.toml")
    if not entry:
        return []
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise HarnessError("candidate_settings_invalid")
    raw = parity.read(repo, "cat-file", "blob", commit + ":.harness.toml")
    try:
        steps = validate(tomllib.loads(raw.decode()).get("candidate", {}))
    except ValueError:
        raise HarnessError("candidate_settings_invalid") from None
    for s in steps:
        if "{repo}" in s.get("prepare", []):
            s["prepare"] = [str(repo) if w == "{repo}" else w for w in s["prepare"]]
    return steps


def command(step: Row) -> list[str]:
    return [*step["command"], *step.get("must_pass", [])]


def _tests(step: Row, seen: Row, tools: Row) -> bool:
    versions = seen["runtimes"]
    for name, prefix in step.get("runtimes", {}).items():
        actual = versions.get(name, [])
        if len(actual) != 1 or not (actual[0] + ".").startswith(prefix + "."):
            return False
    if any(
        versions.get(k.rsplit("-", 1)[0]) != [v.removeprefix("v")]
        for k, v in tools.items()
    ):
        return False
    if "parts" in step:
        parts = seen.get("parts", [])
        if not (
            0 < len(parts) == seen.get("of") <= step["parts"]
            and seen["rest"] == []
            and sorted(p["part"] for p in parts) == list(range(1, len(parts) + 1))
            and all(
                p["outcome"] == "finished" and p["exit_code"] == p["failed"] == 0
                for p in parts
            )
            and sum(p["tests"] for p in parts) == seen["tests"]
        ):
            return False
    if ids := step.get("must_pass"):
        if seen["names"] != digest(sorted(ids)) or seen["passed"] != len(ids):
            return False
    return (
        seen["passed"] > 0
        and not seen["failed"]
        and not seen["wrong"]
        and set(seen["skipped_names"]) <= set(step.get("allow_skips", ()))
        and set(step.get("allow_skips", ())) <= set(seen.get("collected_names", ()))
    )


def judge(step: Row, target: Row, machine: str, code: int, report: Row) -> Row:
    state = "unconfirmed"
    seen: Row = report.get("tests") or {}
    prepared: list[Row] = []
    tests = step.get("scope", "command") != "command"
    try:
        tools, setup = report["tools"], report["prepare"]
        prepared = [dict(exit_code=p["exit_code"], ran_s=p["ran_s"]) for p in setup]
        expected = [step["prepare"]] if "prepare" in step else []
        if (
            report["outcome"] == "finished"
            and report["exit_code"] == code
            and report["ended"]
            and report["looked"]
            and report["run"]
            and report["machine"] == machine
            and report["commit"] == target["commit"]
            and report["tree"] == target["tree"]
            and report["command"] == command(step)
            and [p["argv"] for p in setup] == expected
            and all(p["exit_code"] == 0 for p in setup)
            and set(tools) == ({step["tool"]} if "tool" in step else set())
            and all(
                v.removeprefix("v").split(".")[0] == k.rsplit("-", 1)[1]
                for k, v in tools.items()
            )
            and all(side == "only in the folder" for side, _ in report["changed"])
            and report["proof"] == ("tests" if tests else "exit_code")
        ):
            if code:
                state = "failed"
            elif not tests or _tests(step, seen, tools):
                state = "passed"
    except AttributeError, KeyError, TypeError, ValueError:
        state = "unconfirmed"
    return dict(
        name=step["name"],
        machine=machine,
        prepare=prepared,
        tool=step.get("tool"),
        step=digest(step),
        state=state,
        **{k: report.get(k) for k in _RUN},
        tests={k: seen[k] for k in _TESTS if k in seen},
    )


def _state(states: list[str], complete: bool = True) -> str:
    if "failed" in states:
        return "failed"
    return "passed" if complete and set(states) == {"passed"} else "unconfirmed"


def status(store: Store, record: Row, run: candidate_runs.Request | None = None) -> Row:
    plans: Row = {}
    identities: Row = {}
    for label in ("release", "testing"):
        if label == "testing" and record[label] == record["release"]:
            identities[label] = identities["release"]
            break
        targets: Row = {}
        for key, base in record["base"].items():
            repo, tip = store.repos[key], record[label][key]
            if key not in plans:
                plans[key] = approved(repo, base)
            plan = plans[key]
            try:
                changed = plan != approved(repo, tip)
            except HarnessError:
                changed = True
            tree = receipts.git_tree_sha_for_commit(repo, tip, must_answer=True)
            if not tree:
                raise HarnessError("candidate_changed")
            bound = dict(base=base, commit=tip, tree=tree, plan=digest(plan))
            targets[key] = dict(bound, plan_changed=changed)
        identities[label] = dict(
            version=2, line=label, generation=record["generation"], targets=targets
        )
    token = ""
    if run and plans and all(plans.values()):
        token = candidate_runs.execute(store, identities[run.line], plans, run)
    latest = candidate_runs.latest(store)
    checks: Row = {}
    answer: Row = dict(checks=checks)
    for label, identity in identities.items():
        row: Row = latest.get(identity["line"], {})
        if row.get("identity") != identity:
            row = {}
        if run and label == run.line and token and row.get("attempt") != token:
            raise HarnessError("candidate_changed")
        group: Row = {}
        for key, plan in plans.items():
            jobs: list[Row] = row.get("jobs", {}).get(key, [])
            exceptions = (s["platform_only"] for s in plan if "platform_only" in s)
            matched = [j["step"] for j in jobs] == list(map(digest, plan))
            complete = bool(row.get("finished_at")) and matched
            state = _state([j["state"] for j in jobs], complete)
            msg = "Attempt incomplete." if plan else "No plan of checks here."
            group[key] = dict(
                **identity["targets"][key],
                tip=record[label][key],
                state=state,
                jobs=jobs,
                attempt=row.get("attempt"),
                message="" if complete else msg,
                platform_only=next(exceptions, cast(Row, {})),
            )
        checks[label] = group
        answer[label + "_state"] = _state([r["state"] for r in group.values()])
    return answer
