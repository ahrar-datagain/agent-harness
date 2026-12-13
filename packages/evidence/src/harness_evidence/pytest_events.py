"""Private pytest plugin and frame reader. No harness imports in the child's interpreter."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, BinaryIO

TESTED_PYTEST = ("8.3.4", "9.0.3", "9.1.1", "9.2.0")


@dataclass(frozen=True)
class Attempt:
    case: str
    number: int
    outcome: str
    called: bool
    phases: tuple[str, ...]


@dataclass(frozen=True)
class Report:
    version: str
    controls: str
    settings: tuple[str, ...]
    plugins: tuple[str, ...]
    discovered: tuple[str, ...]
    selected: tuple[str, ...]
    deselected: tuple[str, ...]
    xfails: tuple[str, ...]
    attempts: tuple[Attempt, ...]
    errors: int
    exit: int
    retry: bool
    copied: int
    working: int
    origins: str


_stream: BinaryIO
_hash = hashlib.sha256()
_count = 0


def _emit(*args: object) -> None:
    global _count
    raw = json.dumps(args, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    _stream.write(raw)
    _hash.update(raw)
    _count += 1


def _declared(config: Any) -> set[str]:
    """Get keys from the file pytest selected, values from its public reader.

    getini includes defaults. Comparing values with the defaults also loses
    choices that happen to equal this version's defaults.
    """
    import tomllib

    from iniconfig import IniConfig

    keys: set[str] = set()
    path = config.inipath
    if path:
        if path.suffix == ".toml":
            with path.open("rb") as stream:
                doc = tomllib.load(stream)
            section = (
                doc.get("pytest", {})
                if path.name in ("pytest.toml", ".pytest.toml")
                else doc.get("tool", {}).get("pytest", {})
            )
            keys.update(section.get("ini_options", section))
        else:
            section_name = "tool:pytest" if path.suffix == ".cfg" else "pytest"
            parsed = IniConfig(str(path))
            if section_name in parsed:
                keys.update(parsed[section_name])
    for override in config.getoption("override_ini", default=()) or ():
        keys.add(override.partition("=")[0])
    return keys


def _arguments(args: tuple[str, ...]) -> list[str]:
    """Omit only the observation arguments inserted by our own supervisor."""
    result: list[str] = []
    parts = iter(args)
    for arg in parts:
        if arg in ("--collect-only", "--rootdir=.", "--confcutdir=."):
            continue
        if arg in ("-o", "-p"):
            value = next(parts, "")
            if arg == "-p" and value == __name__:
                continue
            if (
                arg == "-o"
                and value.startswith("cache_dir=")
                and value.endswith(os.sep + "cache")
            ):
                continue
            result.extend((arg, value))
        else:
            result.append(arg)
    return result


def _settings(config: Any) -> list[str]:
    declared = _declared(config)
    result: list[str] = []
    for key in (
        "testpaths",
        "python_files",
        "python_classes",
        "python_functions",
        "norecursedirs",
        "collect_imported_tests",
        "strict_xfail",
        "xfail_strict",
        "empty_parameter_set_mark",
        "pythonpath",
        "strict",
        "strict_parametrization_ids",
        "reruns",
        "reruns_delay",
        "force_reruns",
    ):
        if key not in declared:
            continue
        value = config.getini(key)
        if key == "pythonpath":
            paths: list[str] = [
                os.path.relpath(str(p), str(config.rootpath)) for p in value
            ]
            value = paths
        result.append(f"{key}={value}")
    # Include opaque options too. A plugin can introduce its own selection flags.
    for source, value in (
        ("options", config.getini("addopts")),
        ("command", _arguments(config.invocation_params.args)),
        ("environment", os.environ.get("PYTEST_ADDOPTS")),
    ):
        if value:
            tokens = shlex.split(value) if type(value) is str else list(value)
            selection: list[str] = []
            # Options that change only terminal presentation need no new consent.
            for arg in tokens:
                if arg in {
                    "--disable-warnings",
                    "--showlocals",
                    "--quiet",
                    "--verbose",
                    "--no-header",
                    "--no-summary",
                    "--show-capture=no",
                }:
                    continue
                if arg.startswith(
                    ("--color=", "--tb=", "--durations=", "--verbosity=", "-r")
                ) or (
                    arg.startswith("-")
                    and len(arg) > 1
                    and not set(arg[1:]) - {"q", "v"}
                ):
                    continue
                selection.append(arg)
            if selection:
                result.append(f"{source}={shlex.join(selection)}")
    return result


_seen: set[str] = set()
_copy = ""
_checkout = ""


def _executed(event: str, args: tuple[Any, ...]) -> None:
    if event == "exec":
        _seen.add(args[0].co_filename)


def _modules() -> None:
    for module in tuple(sys.modules.values()):
        name = vars(module).get("__file__") if hasattr(module, "__dict__") else None
        if type(name) is str:
            _seen.add(name)


def _origins() -> tuple[int, int, str]:
    # Only emit counts and a digest. Look at executed code as well as modules
    # still present at exit (a test can remove something from sys.modules).
    import sysconfig

    _modules()
    copied: set[str] = set()
    working: set[str] = set()
    site = tuple(
        os.path.realpath(sysconfig.get_path(k)) + os.sep for k in ("purelib", "platlib")
    )
    for name in _seen:
        if not os.path.isabs(name):
            continue
        path = os.path.realpath(name)
        if path.startswith(_copy):
            copied.add(path[len(_copy) :])
        elif _checkout and path.startswith(_checkout) and not path.startswith(site):
            working.add(path[len(_checkout) :])
    proof = hashlib.sha256(
        json.dumps([sorted(copied), sorted(working)]).encode()
    ).hexdigest()
    return len(copied), len(working), proof


if __name__.startswith("_local_check_"):
    _copy = os.path.realpath(os.getcwd()) + os.sep
    location = os.environ.pop("HARNESS_CHECKOUT", "")
    _checkout = os.path.realpath(location) + os.sep if location else ""
    _modules()
    sys.addaudithook(_executed)


def pytest_sessionstart(session: Any) -> None:
    global _stream
    import pytest

    fd = int(os.environ.pop("HARNESS_EVENTS_FD"))
    os.set_inheritable(fd, False)
    _stream = os.fdopen(fd, "wb")
    config = session.config
    settings = _settings(config)
    manager = config.pluginmanager
    plugins: list[str] = []
    sources: list[str] = []
    for name, plugin in manager.list_name_plugin():
        if plugin is None or plugin is sys.modules[__name__]:
            continue
        module = getattr(plugin, "__name__", type(plugin).__module__)
        if module.startswith("_pytest.") or module.startswith("pluggy."):
            continue
        hooks = manager.get_hookcallers(plugin) or ()
        relevant = any(
            hook.name.startswith(
                (
                    "pytest_collect",
                    "pytest_generate",
                    "pytest_ignore",
                    "pytest_runtest",
                    "pytest_pycollect",
                    "pytest_make_parametrize",
                    "pytest_item",
                )
            )
            for hook in hooks
        )
        if not relevant:
            continue
        path = getattr(plugin, "__file__", None)
        if not path:
            sources.append("unknown")
            continue
        label = "conftest" if os.path.basename(path) == "conftest.py" else name
        plugins.append(label)
        with open(path, "rb") as source:
            sources.append(hashlib.file_digest(source, "sha256").hexdigest())
    retry = any("rerun" in key or "retry" in key for key in settings + plugins)
    controls = hashlib.sha256(
        json.dumps([settings, sorted(plugins), sorted(sources)]).encode()
    ).hexdigest()
    _emit(
        "begin",
        os.environ.pop("HARNESS_EVENTS_NONCE"),
        pytest.__version__,
        controls,
        settings,
        sorted(plugins),
        retry,
        "unknown" in sources,
    )


def pytest_itemcollected(item: Any) -> None:
    _emit("case", item.nodeid, item.get_closest_marker("xfail") is not None)


def pytest_deselected(items: Any) -> None:
    for item in items:
        _emit("out", item.nodeid)


def pytest_collection_finish(session: Any) -> None:
    for item in session.items:
        _emit("in", item.nodeid)
    _emit("ready")


def pytest_collectreport(report: Any) -> None:
    if report.failed:
        _emit("collection_error")


def pytest_runtest_logreport(report: Any) -> None:
    outcome = report.outcome
    if report.when == "call":
        if hasattr(report, "wasxfail"):
            outcome = {"skipped": "xfail", "passed": "xpass"}.get(outcome, outcome)
        elif (
            report.failed
            and isinstance(report.longrepr, str)
            and report.longrepr.startswith("[XPASS(strict)]")
        ):
            outcome = "xpass"
    _emit("phase", report.nodeid, report.when, outcome)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    _emit("origins", *_origins())
    _emit("end", _count, _hash.hexdigest(), int(exitstatus))
    _stream.close()


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError


def _strings(value: Any) -> tuple[str, ...]:
    _require(type(value) is list and all(type(v) is str for v in value))
    return tuple(value)


def read(source: BinaryIO, nonce: str, *, collect: bool = False) -> Report:
    """Check frame order, the exact stream and complete attempt lifetimes."""
    first = source.readline()
    kind, token, version, controls, settings, plugins, retry, unknown = json.loads(
        first
    )
    _require(
        kind == "begin"
        and token == nonce
        and type(version) is str
        and type(controls) is str
        and type(retry) is bool
        and unknown is False
    )
    digest = hashlib.sha256(first)
    errors = 0
    ready = False
    discovered: list[str] = []
    xfails: list[str] = []
    selected: list[str] = []
    dropped: list[str] = []
    attempts: list[Attempt] = []
    numbers: dict[str, int] = defaultdict(int)
    running: dict[str, list[str]] = {}
    origin: tuple[int, int, str] | None = None
    for count, raw in enumerate(source, 1):
        event: list[Any] = json.loads(raw)
        _require(type(event) is list and bool(event))
        name, *values = event
        if name == "end":
            if origin is None:
                raise ValueError
            total, seal, status = values
            _require(
                ready
                and not running
                and type(total) is int
                and total == count
                and seal == digest.hexdigest()
                and type(status) is int
                and not source.read(1)
            )
            _require(
                len(set(discovered)) == len(discovered)
                and len(set(selected + dropped)) == len(selected + dropped)
                and set(discovered) == set(selected + dropped)
            )
            _require(not (set(numbers) - set(selected)))
            return Report(
                version,
                controls,
                _strings(settings),
                _strings(plugins),
                tuple(discovered),
                tuple(selected),
                tuple(dropped),
                tuple(xfails),
                tuple(attempts),
                errors,
                status,
                retry,
                *origin,
            )
        digest.update(raw)
        _require(origin is None)
        if name == "origins":
            copied, working, proof = values
            _require(
                ready
                and type(copied) is int
                and copied >= 0
                and type(working) is int
                and working >= 0
                and type(proof) is str
                and len(proof) == 64
            )
            origin = (copied, working, proof)
        elif name == "ready":
            _require(not ready and not values)
            ready = True
        elif name == "collection_error":
            _require(not values)
            errors += 1
        elif name in ("in", "out", "case"):
            _require(not ready and type(values[0]) is str and bool(values[0]))
            if name == "case":
                case, xfail = values
                _require(type(xfail) is bool)
                discovered.append(case)
                if xfail:
                    xfails.append(case)
            else:
                (case,) = values
                (selected if name == "in" else dropped).append(case)
        elif name == "phase":
            case, phase, result = values
            _require(
                ready and not collect and type(case) is str and type(result) is str
            )
            if phase == "setup":
                _require(
                    case not in running and result in ("passed", "failed", "skipped")
                )
                running[case] = [result]
            elif phase == "call":
                _require(
                    running.get(case) == ["passed"]
                    and result
                    in ("passed", "failed", "skipped", "xpass", "xfail", "rerun")
                )
                running[case].append(result)
            else:
                _require(
                    phase == "teardown"
                    and case in running
                    and result in ("passed", "failed", "skipped")
                )
                parts = running.pop(case)
                called = len(parts) == 2
                _require((parts[0] == "passed") == called)
                if "failed" in (parts[0], result):
                    outcome = "error"
                elif called and parts[1] in ("failed", "rerun", "xpass"):
                    outcome = "xpass" if parts[1] == "xpass" else "failed"
                elif "skipped" in (parts[0], result):
                    outcome = "skipped"
                else:
                    outcome = parts[1]
                numbers[case] += 1
                attempts.append(
                    Attempt(case, numbers[case], outcome, called, (*parts, result))
                )
        else:
            raise ValueError
    raise ValueError
