"""Plan, run and reconcile pytest parts. Call once per process from the project root.

The caller supplies immutable revision and run/attempt identifiers. Keep the
plan digest separately from artifacts and propagate each worker's exit status.
No pytest dependency in the planner's data structures or the result reader.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, cast

Row = dict[str, Any]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _key(node: str) -> str:
    # Parametrization can contain local paths or other private text.
    return _sha(node.encode())


def _object(pairs: list[tuple[str, Any]]) -> Row:
    result = dict(pairs)
    _require(len(result) == len(pairs), "Duplicate JSON field")
    return result


def _parse(data: bytes) -> Row:
    value: Any = json.loads(data, object_pairs_hook=_object)
    _require(isinstance(value, dict), "Expected a JSON object")
    return value


def _items(raw: object) -> list[Any]:
    _require(isinstance(raw, list) and raw != [], "Expected a non-empty list")
    return cast(list[Any], raw)


def _write(path: Path, data: Row) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
        stream.write("\n")


def _selection(raw: Row) -> list[str]:
    """Accept whole files with reasons. Never pass arbitrary pytest options."""
    paths: list[str] = []
    for path, reasons in raw.items():
        file = Path(path)
        _require(
            file.is_file()
            and file.resolve().is_relative_to(Path.cwd())
            and not file.is_absolute()
            and file.as_posix() == path
            and not path.startswith(("-", "@"))
            and ".." not in file.parts
            and "::" not in path
            and file.suffix == ".py",
            "Invalid selected test path",
        )
        _require(
            all(isinstance(s, str) and s.strip() for s in _items(reasons)),
            "A selected file needs a reason",
        )
        paths.append(path)
    return sorted(paths)


def split(
    nodes: list[str],
    whole: set[str],
    separate: list[str],
    count: int,
) -> list[list[str]]:
    """Put separate files first, then balance groups by assigned case count."""
    from heapq import heapify, heapreplace

    _require(count > 0 and bool(nodes), "No workers or empty collection")
    _require(len(nodes) == len(set(nodes)), "Duplicate collected test")
    _require(len(set(separate)) == len(separate) <= count, "Invalid separate files")
    groups: dict[str, list[str]] = {}
    together = whole.union(separate)
    for node in sorted(nodes):
        path = node.partition("::")[0]
        groups.setdefault(path if path in together else node, []).append(node)
    _require(set(separate) <= groups.keys(), "Missing separate file")
    parts: list[list[str]] = [[] for _ in range(min(count, len(groups)))]
    for i, path in enumerate(separate):
        parts[i] = groups.pop(path)
    heap = [(len(part), i) for i, part in enumerate(parts)]
    heapify(heap)
    for group in groups.values():
        _, i = heap[0]
        parts[i].extend(group)
        heapreplace(heap, (len(parts[i]), i))
    return parts


def assign(
    nodes: list[str],
    whole: set[str],
    separate: list[str],
    count: int,
) -> list[list[str]]:
    """The same parts with keys in place of the names."""
    return [
        [_key(node) for node in part] for part in split(nodes, whole, separate, count)
    ]


def _outcome(phases: list[str]) -> str:
    # A setup skip has a teardown and no call. A teardown failure, duplicate
    # phase, rerun or unfinished protocol must never count as a clean case.
    match phases:
        case ["setup:passed", "call:passed", "teardown:passed"]:
            return "passed"
        case ["setup:skipped", "teardown:passed"] | [
            "setup:passed",
            "call:skipped",
            "teardown:passed",
        ]:
            return "skipped"
        case _:
            return "failed"


class _Observe:
    def __init__(self, spec: Row, manifest: Row | None = None, part: int = 0):
        self.spec = spec
        self.manifest = manifest
        self.part = part
        self.discovered: list[str] = []
        self.selected: list[str] = []
        self.inventory: Row = {}
        self.phases: dict[str, list[str]] = {}
        self.errors = 0
        self.finished = False

    def pytest_configure(self, config: Any) -> None:
        config.addinivalue_line(
            "markers", "harness_serial_file: run this file in one part"
        )

    def pytest_itemcollected(self, item: Any) -> None:
        self.discovered.append(item.nodeid)

    def pytest_collectreport(self, report: Any) -> None:
        if not report.passed:
            self.errors += 1
            print(f"Collection {report.outcome} for {report.nodeid!r}", file=sys.stderr)

    def pytest_collection_finish(self, session: Any) -> None:
        import pytest

        nodes: list[str] = [item.nodeid for item in session.items]
        if self.errors or Counter(nodes) != Counter(self.discovered):
            raise pytest.UsageError(
                "Incomplete pytest discovery or unexpected deselection"
            )
        whole: set[str] = {
            item.nodeid.partition("::")[0]
            for item in session.items
            if item.get_closest_marker("harness_serial_file") is not None
        }
        cfg = session.config
        config = cfg.inipath
        lock = Path("uv.lock")
        if Path.cwd() != cfg.rootpath:
            raise pytest.UsageError("Run pytest parts from the project root")
        try:
            parts = assign(nodes, whole, self.spec["separate"], self.spec["count"])
            _require(
                set(self.spec["required"]) <= {_key(n) for n in nodes},
                "Missing required test",
            )
            _require(
                set(self.spec["selection"]) <= {n.partition("::")[0] for n in nodes},
                "Uncollected selected file",
            )
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc

        self.inventory = {
            "spec": self.spec,
            "parts": parts,
            "order": _sha(json.dumps(nodes).encode()),
            "runtime": [
                sys.platform,
                platform.machine(),
                platform.python_version(),
                pytest.__version__,
            ],
            "config": _sha(config.read_bytes()) if config else None,
            "lock": _sha(lock.read_bytes()) if lock.is_file() else None,
            "options": cfg.getini("addopts"),
        }
        if self.manifest is not None:
            if self.inventory != self.manifest:
                raise pytest.UsageError(
                    "Collection, grouping or runtime changed after planning"
                )
            expected = set(parts[self.part - 1])
            session.items[:] = [
                item for item in session.items if _key(item.nodeid) in expected
            ]
        self.selected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report: Any) -> None:
        import pytest

        outcome = report.outcome
        if outcome == "skipped":
            # Pytest includes a source path in longrepr. Only its reason
            # tells us whether an unavailable browser caused the skip.
            detail = report.longrepr
            reason = getattr(report, "wasxfail", None)
            if reason is None:
                if isinstance(detail, tuple) and detail:
                    reason = cast(tuple[object, ...], detail)[-1]
                else:
                    reason = detail if isinstance(detail, str) else ""
            if any(
                term in str(reason).lower()
                for term in ("playwright", "browser runtime unavailable")
            ):
                outcome = "browser-unavailable"
        phase = report.when
        if isinstance(report, getattr(pytest, "SubtestReport", ())):
            # A subtest has no collected node of its own. Only the enclosing
            # call can supply that node's successful call phase.
            if outcome in ("passed", "skipped"):
                return
            phase = "subtest"
        self.phases.setdefault(_key(report.nodeid), []).append(f"{phase}:{outcome}")

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        self.finished = (
            exitstatus == 0
            and not self.errors
            and bool(self.inventory)
            and self.selected == [item.nodeid for item in session.items]
        )


def _execute(observer: _Observe) -> int:
    import pytest

    paths = _selection(observer.spec["selection"])
    with tempfile.TemporaryDirectory(prefix="pytest-parts-") as directory:
        args = ["-q", "-o", f"cache_dir={directory}"]
        if not observer.part:
            args += ["--collect-only", "-qq"]
        return int(pytest.main([*args, *paths], plugins=[observer]))


def _plan(args: argparse.Namespace) -> None:
    selection = _parse(args.selection.read_bytes()) if args.selection else {}
    _require(args.selection is None or bool(selection), "Empty selection")
    spec = {
        "version": 1,
        "revision": args.revision,
        "run": args.run,
        "count": args.parts,
        "selection": selection,
        "required": sorted({_key(n) for n in args.require_pass}),
        "separate": args.separate_file,
    }
    observer = _Observe(spec)
    _require(_execute(observer) == 0 and observer.finished, "Collection did not finish")
    _write(args.output, observer.inventory)
    print(
        f"{len(observer.discovered)} collected in {len(observer.inventory['parts'])} parts"
    )


def _manifest(args: argparse.Namespace) -> Row:
    data = args.manifest.read_bytes()
    _require(_sha(data) == args.digest, "Manifest digest mismatch")
    manifest = _parse(data)
    spec = manifest["spec"]
    _require(
        spec["version"] == 1
        and spec["revision"] == args.revision
        and spec["run"] == args.run,
        "Wrong version, revision or attempt",
    )
    ids = [node for part in _items(manifest["parts"]) for node in _items(part)]
    _require(
        all(isinstance(node, str) and len(node) == 64 for node in ids)
        and len(ids) == len(set(ids))
        and set(spec["required"]) <= set(ids),
        "Invalid assignments",
    )
    return manifest


def _counts(cases: dict[str, list[str]], required: set[str]) -> Counter[str]:
    result: Counter[str] = Counter()
    for node, phases in cases.items():
        outcome = _outcome(phases)
        if node in required and outcome != "passed":
            outcome = "failed"
        result[outcome] += 1
    return result


def _run_part(args: argparse.Namespace, manifest: Row) -> None:
    part: int = args.part
    _require(1 <= part <= len(manifest["parts"]), "Unknown part")
    observer = _Observe(manifest["spec"], manifest, part)
    status = _execute(observer)
    expected = manifest["parts"][part - 1]
    required = set(observer.spec["required"])
    counts = _counts(observer.phases, required)
    passed = (
        status == 0
        and observer.finished
        and not counts["failed"]
        and set(observer.phases) == set(expected)
    )
    _write(
        args.output,
        {"part": part, "digest": args.digest, "ok": passed, "cases": observer.phases},
    )
    if not passed:
        for node in observer.selected:
            key = _key(node)
            phases = observer.phases.get(key, list[str]())
            outcome = _outcome(phases)
            if outcome == "failed" or (key in required and outcome != "passed"):
                print(f"Rejected {node!r} with phases {phases!r}", file=sys.stderr)
    print(f"Part {part} — {len(expected)} assigned, {len(observer.phases)} reported")
    _require(passed, "Incomplete or failing part")


def reconcile(reports_dir: Path, digest: str, manifest: Row) -> None:
    parts: list[list[str]] = manifest["parts"]
    required = set(manifest["spec"]["required"])
    expected = Counter(node for part in parts for node in part)
    reported: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    seen: set[int] = set()
    invalid = 0
    # Keep downloaded artifacts separate. Merging them before reading would
    # let a repeated worker overwrite another result.
    reports = sorted(reports_dir.iterdir()) if reports_dir.is_dir() else []
    for folder in reports:
        try:
            path = folder / "report.json"
            _require(
                not folder.is_symlink()
                and list(folder.iterdir()) == [path]
                and not path.is_symlink()
                and path.is_file(),
                "Unexpected artifact",
            )
            result = _parse(path.read_bytes())
            part = result["part"]
            _require(type(part) is int and 1 <= part <= len(parts), "Unexpected part")
            _require(result["digest"] == digest, "Wrong plan or attempt")
            _require(isinstance(result["cases"], dict), "Invalid cases")
            cases: dict[str, list[str]] = result["cases"]
            reported.update(cases.keys())
            counts.update(_counts(cases, required))
            print(
                f"Part {part} — {len(parts[part - 1])} assigned, {len(cases)} reported"
            )
            _require(part not in seen, "Duplicate part")
            seen.add(part)
            _require(set(cases) == set(parts[part - 1]), "Incorrect assignment")
            _require(result["ok"] is True, "Worker failed")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            invalid += 1
            print(
                str(exc) if type(exc) is ValueError else "Unreadable worker report",
                file=sys.stderr,
            )
    missing = (expected - reported).total()
    duplicates = reported.total() - len(reported)
    unexpected = len(reported.keys() - expected.keys())
    for absent in sorted(set(range(1, len(parts) + 1)) - seen):
        print(f"Missing part {absent}")
    print(
        f"{expected.total()} collected · {reported.total()} reported · {len(seen)}/{len(parts)} parts · "
        f"{missing} missing · {duplicates} duplicates · {unexpected} unexpected · "
        f"{counts['passed']} passed · {counts['skipped']} skipped · {counts['failed']} failed"
    )
    _require(
        not invalid
        and len(seen) == len(parts)
        and reported == expected
        and not counts["failed"],
        "Incomplete or failing pytest run",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    worker = commands.add_parser("run-part")
    judge = commands.add_parser("reconcile")
    for command in (plan, worker, judge):
        command.add_argument("--revision", required=True)
        command.add_argument("--run", required=True)
    for command in (worker, judge):
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument("--digest", required=True)
    for command in (plan, worker):
        command.add_argument("--output", type=Path, required=True)
    plan.add_argument("--parts", type=int, required=True)
    plan.add_argument(
        "--selection",
        type=Path,
        help="JSON object mapping relative test files to lists of reasons",
    )
    plan.add_argument("--require-pass", action="append", default=[])
    plan.add_argument("--separate-file", action="append", default=[])
    worker.add_argument("--part", type=int, required=True)
    judge.add_argument(
        "--reports",
        type=Path,
        required=True,
        help="One directory per worker, each with report.json",
    )
    args = parser.parse_args()
    try:
        _require(
            bool(args.run.strip()) and bool(args.revision.strip()),
            "Missing revision or run",
        )
        if args.command == "plan":
            _plan(args)
        elif args.command == "run-part":
            _run_part(args, _manifest(args))
        else:
            reconcile(args.reports, args.digest, _manifest(args))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(
            str(exc)
            if type(exc) is ValueError
            else "Unreadable or malformed pytest data",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
