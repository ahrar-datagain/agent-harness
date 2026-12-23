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


def _parts(seen: Row, limit: int) -> str:
    count = seen.get("of", 0)
    if not 0 < count <= limit:
        return f"Expected 1 to {limit} parts, saw {count}."
    parts = sorted(seen.get("parts", []), key=lambda p: p["part"])
    for i, p in enumerate(parts, 1):
        if p["part"] != i:
            return f"Expected part {i} of {count}, saw part {p['part']}."
    if len(parts) < count:
        return f"Expected part {len(parts) + 1} of {count}, but it is missing."
    if len(parts) > count:
        return f"Expected {count} parts, saw {len(parts)}."
    if seen["rest"] != []:
        return f"Expected one result per test, but {seen['rest'][0]} has none."
    for p in parts:
        if p["outcome"] != "finished":
            return f"Expected part {p['part']} to finish, saw {p['outcome']}."
        if p["exit_code"] != 0 or p["failed"] != 0:
            return f"Expected part {p['part']} to pass, saw exit {p['exit_code']} and {p['failed']} failures."
    total = sum(p["tests"] for p in parts)
    if total != seen["tests"]:
        return f"Collected {seen['tests']} tests, but parts reported {total}."
    return ""


def _tests(step: Row, seen: Row, tools: Row) -> str:
    versions = seen["runtimes"]
    for name, prefix in step.get("runtimes", {}).items():
        actual = versions.get(name, [])
        if len(actual) != 1 or not (actual[0] + ".").startswith(prefix + "."):
            return f"Expected {name} {prefix}, saw {', '.join(actual) or 'no version'}."
    for tool, version in tools.items():
        name = tool.rsplit("-", 1)[0]
        if versions.get(name) != [version.removeprefix("v")]:
            found = ", ".join(versions.get(name, ())) or "no version"
            return f"Selected {name} {version}, but tests saw {found}."
    if "parts" in step and (issue := _parts(seen, step["parts"])):
        return issue
    ids = step.get("must_pass", [])
    allowed = set(step.get("allow_skips", ()))
    if extra := set(seen["skipped_names"]) - allowed:
        return f"Expected {min(extra)!r} to run, but it was skipped."
    collected = set(seen.get("collected_names", ()))
    mismatch = bool(ids) and seen["names"] != digest(sorted(ids))
    if missing := (set(ids) if mismatch else allowed) - collected:
        return f"Expected {min(missing)!r}, but it was not collected."
    if mismatch:
        if extra := collected - set(ids):
            return f"Collected {min(extra)!r} outside the required set."
        return "Expected exactly the required tests, but the reported IDs differ."
    if ids and seen["passed"] != len(ids):
        return f"Expected {len(ids)} passes, saw {seen['passed']}."
    if seen["passed"] <= 0 or seen["failed"] or seen["wrong"]:
        return f"Expected passing tests, saw {seen['passed']} passes, {seen['failed']} failures and {len(seen['wrong'])} reporting errors."
    return ""


def _argv_difference(label: str, expected: list[str], actual: list[str]) -> str:
    for i, (wanted, found) in enumerate(zip(expected, actual), 1):
        if wanted != found:
            if wanted.startswith("/") or found.startswith("/"):
                return f"The {label} path at argument {i} differs from the plan."
            return f"Expected {label} argument {i} to be {wanted!r}, saw {found!r}."
    return f"Expected {len(expected)} {label} arguments, saw {len(actual)}."


def _reason(step: Row, target: Row, machine: str, code: int, report: Row) -> str:
    done = report["outcome"] == "finished"
    changes = report["changed"] if done else report.get("changed", ())
    for side, path in changes:
        if side != "only in the folder":
            return f"Expected unchanged tracked files, saw {path!r} ({side})."
    if not done:
        why = report.get("reason") or report["outcome"]
        if report["outcome"] == "report_unreadable":
            return f"Expected a readable report, saw {why}."
        seen: Row = report.get("tests") or {}
        if why == "part_missing" and (issue := _parts(seen, step["parts"])):
            return issue
        if why == "tests" and seen.get("wrong"):
            fault, name = seen["wrong"][0]
            return f"Expected one result per test, saw {fault} for {name}."
        if str(why).startswith("tool_") and "tool" in step:
            return f"Expected {step['tool']} on {machine}, saw {why.replace('_', ' ')}."
        if why == "prepare_timed_out":
            return "Expected preparation to finish, but it timed out."
        if str(why).startswith("prepare_"):
            last = report["prepare"][-1]["exit_code"] if report.get("prepare") else None
            return f"Expected preparation exit 0, saw {last if last is not None else 'no exit code'}."
        return f"Expected a finished run, saw {str(why).replace('_', ' ')}."
    if report["exit_code"] != code:
        return f"Runner exited with {code}, but the report says {report['exit_code']}."
    if not report["ended"]:
        return "Expected every process to exit, but shutdown was not confirmed."
    if not report["looked"]:
        return "Expected a file comparison, but the machine did not confirm one."
    if not report["run"]:
        return "Expected a run ID, but the report had none."
    tests = step.get("scope", "command") != "command"
    proof = "tests" if tests else "exit_code"
    identity = dict(machine=machine, commit=target["commit"], tree=target["tree"])
    for field, want in dict(identity, proof=proof).items():
        if report[field] != want:
            return f"Expected {field} {want}, saw {report[field]}."
    if report["command"] != command(step):
        return _argv_difference("command", command(step), report["command"])
    setup = report["prepare"]
    count = int("prepare" in step)
    if len(setup) != count:
        return f"Expected a preparation count of {count}, saw {len(setup)}."
    for p in setup:
        if p["argv"] != step["prepare"]:
            return _argv_difference("preparation", step["prepare"], p["argv"])
        if p["exit_code"] != 0:
            return f"Expected preparation exit 0, saw {p['exit_code']}."
    tools = report["tools"]
    if set(tools) != ({step["tool"]} if "tool" in step else set()):
        return f"Expected {step.get('tool', 'no tool')}, saw {', '.join(tools) or 'no tool'}."
    for k, v in tools.items():
        if v.removeprefix("v").split(".")[0] != k.rsplit("-", 1)[1]:
            return f"Expected {k}, saw version {v}."
    return _tests(step, report["tests"], tools) if tests and not code else ""


def judge(step: Row, target: Row, machine: str, code: int, report: Row) -> Row:
    state = "unconfirmed"
    seen: Row = report.get("tests") or {}
    prepared: list[Row] = []
    try:
        setup = report.get("prepare", ())
        prepared = [dict(exit_code=p["exit_code"], ran_s=p["ran_s"]) for p in setup]
        message = _reason(step, target, machine, code, report)
        if not message:
            state = "failed" if code else "passed"
            message = f"Expected exit 0, saw {code}." if code else ""
    except AttributeError, KeyError, TypeError, ValueError, IndexError:
        message = "Expected a complete report, but a field is missing or malformed."
    return dict(
        name=step["name"],
        machine=machine,
        prepare=prepared,
        tool=step.get("tool"),
        step=digest(step),
        state=state,
        message=" ".join(message.splitlines()),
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
    revised: dict[tuple[str, str], set[str]] = {}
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
                proposal = approved(repo, tip)
                changed = plan != proposal
                if changed:
                    proposed = set(map(digest, proposal))
                    revised[key, tip] = set(map(digest, plan)) - proposed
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
            jobs: list[Row] = [dict(j) for j in row.get("jobs", {}).get(key, [])]
            for job in jobs:
                if job["state"] == "passed":
                    continue
                job.setdefault("message", "The earlier run saved no explanation.")
                if job["step"] in revised.get((key, record[label][key]), ()):
                    hint = "This candidate changes this step. Publish the plan first, then the rename."
                    job["advice"] = (job.get("advice", "") + " " + hint).strip()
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
