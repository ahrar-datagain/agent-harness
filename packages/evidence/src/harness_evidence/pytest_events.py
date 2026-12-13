"""Private pytest plugin and frame reader. No harness imports in the child's interpreter."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shlex
import sys
from collections import defaultdict
from collections.abc import Generator, Mapping
from dataclasses import astuple, dataclass
from typing import Any, BinaryIO, cast

TESTED_PYTEST = ("8.3.4", "9.0.3", "9.1.1", "9.2.0")
PYTEST_SERIES = tuple(dict.fromkeys(v.rsplit(".", 1)[0] for v in TESTED_PYTEST))
TESTED_PYTHON = ("3.11", "3.12", "3.13", "3.15")


def tested(version: str) -> bool:
    match = re.fullmatch(r"([0-9]+\.[0-9]+)\.[0-9]+", version)
    return bool(match and match[1] in PYTEST_SERIES)


class Unsupported(ValueError):
    """Fixed refusal, distinct from an incomplete result stream."""

    def __init__(self, code: str):
        self.code = code


def pytest_load_initial_conftests(args: list[str]) -> None:
    workers = ""
    options = iter(args)
    for arg in options:
        if arg == "--":
            break
        if arg in ("-n", "--numprocesses"):
            workers = next(options, "")
        elif arg.startswith("--numprocesses="):
            workers = arg.partition("=")[2]
        elif arg.startswith("-n"):
            workers = arg[2:].removeprefix("=")
    if workers in ("auto", "logical") or (
        workers.isdecimal() and any(c != "0" for c in workers)
    ):
        import pytest

        data = ["unsupported", os.environ["HARNESS_EVENTS_NONCE"], "check_workers"]
        os.write(
            int(os.environ["HARNESS_EVENTS_FD"]), json.dumps(data).encode() + b"\n"
        )
        raise pytest.UsageError("A local check needs a single process.")
    if os.environ.pop("HARNESS_FULL_COLLECTION", ""):
        # Discovery-only approval comparison. Keep every other project option.
        kept: list[str] = []
        options = iter(args)
        for arg in options:
            if arg in ("--ignore", "--ignore-glob"):
                next(options, None)
            elif not arg.startswith(("--ignore=", "--ignore-glob=")):
                kept.append(arg)
        args[:] = kept


@dataclass(frozen=True)
class Attempt:
    case: str
    number: int
    outcome: str
    called: bool
    phases: tuple[str, ...]
    starts: int = 0
    returns: int = 0
    active: bool = False


@dataclass(frozen=True)
class Plugin:
    local: bool
    name: str
    version: str
    digest: str
    hooks: tuple[str, ...]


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
    kinds: tuple[str, ...] = ()
    external: str | None = None
    outside_call: bool = False
    roots: tuple[tuple[str, str], ...] = ()
    unclear: tuple[tuple[str, str], ...] = ()
    missing_source: bool = False
    error_files: tuple[str, ...] = ()
    inventory: tuple[Plugin, ...] = ()
    changed_plugins: bool = False
    python: str = f"{sys.version_info.major}.{sys.version_info.minor}"


_stream: BinaryIO
_hash = hashlib.sha256()
_count = 0


def _emit(*args: object) -> None:
    global _count
    raw = json.dumps(args, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    _stream.write(raw)
    _hash.update(raw)
    _count += 1


def _declared(config: Any) -> dict[str, object]:
    """Get keys from the file pytest selected, values from its public reader.

    getini includes defaults. Comparing values with the defaults also loses
    choices that happen to equal this version's defaults.
    """
    from importlib import import_module

    from iniconfig import IniConfig

    keys: dict[str, object] = {}
    path = config.inipath
    if path:
        if path.suffix == ".toml":
            try:
                tomllib = import_module("tomllib")
            except ModuleNotFoundError:
                tomllib = import_module("tomli")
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
                section = parsed[section_name]
                for name in section:
                    keys[name] = section[name]
    for override in config.getoption("override_ini", default=()) or ():
        key, _, raw = override.partition("=")
        keys[key] = raw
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


def _settings(config: Any) -> tuple[list[str], dict[str, object]]:
    declared = _declared(config)
    inactive: dict[str, object] = {}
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
        try:
            value = config.getini(key)
        except ValueError:
            # Plain pytest warns for a declared option whose plugin is absent.
            # Pin the declaration separately and never treat it as an active retry.
            inactive[key] = declared[key]
            continue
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
            args = iter(tokens)
            for arg in args:
                if arg in (
                    "--tb",
                    "--color",
                    "--durations",
                    "--verbosity",
                    "--show-capture",
                ):
                    next(args, None)
                    continue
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
    return result, inactive


_seen: set[str] = set()
_copy = ""
_checkout = ""
_modules_in_copy: dict[str, str] = {}
_packages: dict[str, str] = {}
_outside: set[str] = set()


def _provided(name: str) -> str | None:
    if name.partition(".")[0] in sys.stdlib_module_names:
        return None
    if name in _modules_in_copy:
        return _modules_in_copy[name]
    return _packages.get(name.partition(".")[0])


_worktrees: tuple[str, ...] = ()
_environment: tuple[str, ...] = ()
_roots: dict[str, str] = {}
_undecided: list[tuple[str, str]] = []
_installed_names: set[str] = set()
_missing_source = False


def _project_path(path: str) -> str | None:
    actual = os.path.realpath(path)
    if actual.startswith(_environment) or actual + os.sep in _environment:
        return None
    for top in _worktrees:
        if actual + os.sep == top:
            return ""
        if actual.startswith(top):
            return actual[len(top) :]
    return None


def _distribution(name: str) -> str:
    return re.sub("[-_.]+", "-", name).lower()


def _installed(project: str | None) -> tuple[set[str], set[str]]:
    """One public metadata inventory. A wheel and an editable can supply different hints."""
    from importlib import metadata
    from urllib.parse import unquote, urlsplit

    owned: set[str] = set()
    for dist in metadata.distributions():
        name = dist.name
        if not name:
            continue
        if project and _distribution(name) == _distribution(project):
            owned.add(_distribution(name))
            continue
        raw = dist.read_text("direct_url.json")
        if raw:
            details = json.loads(raw)
            location: str = details.get("url", "")
            url = urlsplit(location)
            # A local project can be one member of a workspace. A downloaded
            # archive stored in the checkout does not establish ownership.
            if (
                url.scheme == "file"
                and url.netloc in ("", "localhost")
                and "dir_info" in details
                and os.path.isabs(url.path)
                and _project_path(unquote(url.path)) is not None
            ):
                owned.add(_distribution(name))
    if not owned and not project:
        return set(), set()
    mapping = metadata.packages_distributions()
    return {
        name
        for name, distributions in mapping.items()
        if any(_distribution(d) in owned for d in distributions)
    }, set(mapping)


def _path_position() -> int:
    # The interpreter supplies its own standard-library paths. A guessed
    # installation prefix misses framework builds and virtual environments.
    import sysconfig

    system = {
        os.path.realpath(s)
        for s in (
            sysconfig.get_path("stdlib"),
            sysconfig.get_path("platstdlib"),
            sysconfig.get_config_var("DESTSHARED"),
        )
        if s
    }
    indices = [i for i, p in enumerate(sys.path) if os.path.realpath(p) in system]
    return max(indices) + 1 if indices else len(sys.path)


def _map_sources(config: Any) -> None:
    """Discover the active paths before installing the copy's finder."""
    import importlib.util
    import sysconfig

    global _worktrees, _environment, _missing_source
    spec = json.loads(os.environ.pop("HARNESS_SOURCES"))
    _worktrees = tuple(
        dict.fromkeys(
            os.path.realpath(p) + os.sep
            for p in (_checkout, spec["related"])
            if p and os.path.realpath(p) + os.sep != _copy
        )
    )
    _environment = tuple(
        os.path.realpath(p) + os.sep
        for p in (
            sys.prefix,
            sysconfig.get_path("purelib"),
            sysconfig.get_path("platlib"),
        )
        if p
    )
    candidates = set(spec["candidates"])
    project = spec["distribution"]
    # Directory inventory is shared by candidate discovery and the origin map.
    directories: dict[str, list[str]] = {}
    names: dict[str, list[str]] = defaultdict(list)

    def failed(error: OSError) -> None:
        raise error

    for directory, subdirs, files in os.walk(_copy, onerror=failed):
        relative = os.path.relpath(directory, _copy)
        modules = [f[:-3] for f in files if f.endswith(".py") and f[:-3].isidentifier()]
        directories[relative] = modules
        if relative in candidates:
            for name in (*modules, *subdirs):
                if (
                    name.isidentifier()
                    and name not in ("__init__", "__pycache__")
                    and name not in sys.stdlib_module_names
                ):
                    names[name].append(relative)

    def add(folder: str, reason: str) -> None:
        if folder in directories and folder != ".":
            _roots.setdefault(folder, reason)

    for path in config.getini("pythonpath"):
        add(os.path.relpath(os.path.realpath(path), _copy), "pytest")
    for folder in spec["explicit"]:
        add(folder, "person")
    for path in sys.path:
        relative = _project_path(path)
        if relative:
            add(relative, "path")

    owned, known = _installed(project)
    _installed_names.update(owned)
    ambiguous: set[tuple[str, str]] = set()
    unresolved = (ImportError, ValueError, AttributeError)
    for name in sorted(names):
        try:
            found = importlib.util.find_spec(name)
        except unresolved:
            continue
        if found is None:
            continue
        locations = list(found.submodule_search_locations or ())
        if not locations and found.origin:
            locations.append(found.origin)
        for location in locations:
            relative = _project_path(location)
            if relative:
                add(os.path.dirname(relative), "editable")
            elif os.path.isabs(location) and not os.path.realpath(location).startswith(
                _copy
            ):
                if name in owned:
                    for folder in names[name]:
                        add(folder, "build")
                elif not project or name not in known:
                    ambiguous.update((folder, name) for folder in names[name])
    _undecided.extend(
        sorted((folder, name) for folder, name in ambiguous if folder not in _roots)
    )
    paths = [os.path.join(_copy, p) for p in _roots]
    # Keep real pytest settings in the runner's declared order, including
    # versions that insert these paths themselves before loading our plugin.
    position = _path_position()
    sys.path[position:position] = [p for p in paths if p not in sys.path]
    roots: dict[tuple[str, ...], str] = {(): "."}
    roots.update({tuple(p.split(os.sep)): p for p in _roots})
    for relative, modules in directories.items():
        parts = () if relative == "." else tuple(relative.split(os.sep))
        for cut in range(len(parts) + 1):
            base = roots.get(parts[:cut])
            if base is None or not all(p.isidentifier() for p in parts[cut:]):
                continue
            prefix = ".".join(parts[cut:])
            if prefix and "__init__" in modules:
                _modules_in_copy[prefix] = base
                if len(parts) - cut == 1:
                    _packages[prefix] = base
            if prefix:
                prefix += "."
            for module in modules:
                if module != "__init__":
                    _modules_in_copy[prefix + module] = base
    _missing_source = bool(owned and not any(_provided(n) for n in owned))


class _ProjectFinder:
    """Let PathFinder see the configured source roots before an editable hook."""

    @staticmethod
    def find_spec(fullname: str, path: Any = None, target: Any = None) -> Any:
        if _provided(fullname) is None:
            return None
        from importlib.machinery import PathFinder

        spec = PathFinder.find_spec(fullname, path, target)
        if spec and spec.origin and os.path.realpath(spec.origin).startswith(_copy):
            return spec
        return None


def _module(name: str, module: Any) -> None:
    global _missing_source
    namespace: dict[str, Any] = getattr(module, "__dict__", {})
    filename = namespace.get("__file__")
    if type(filename) is str:
        _seen.add(filename)
        folder = _provided(name)
        if (
            folder is None
            and name in _installed_names
            and not os.path.realpath(filename).startswith(_copy)
        ):
            _missing_source = True
        if folder is not None and not os.path.realpath(filename).startswith(_copy):
            _outside.add(folder)


def _executed(event: str, args: tuple[Any, ...]) -> None:
    if event == "exec":
        code = args[0]
        _seen.add(code.co_filename)
        if code.co_name == "<module>":
            # Direct exec_module calls can omit sys.modules registration.
            # Match the active loader to avoid attributing unrelated nested execs.
            frame = inspect.currentframe()
            while frame:
                if frame.f_code.co_name == "exec_module":
                    module = frame.f_locals.get("module")
                    spec = getattr(module, "__spec__", None)
                    name = getattr(spec, "name", None)
                    if type(name) is str and (
                        sys.modules.get(name) is module
                        or getattr(spec, "origin", None) == code.co_filename
                    ):
                        _module(name, module)
                        folder = _provided(name)
                        if (
                            folder is not None
                            and os.path.isabs(code.co_filename)
                            and not os.path.realpath(code.co_filename).startswith(_copy)
                        ):
                            _outside.add(folder)
                    break
                frame = frame.f_back


def _modules() -> None:
    for name, module in tuple(sys.modules.items()):
        _module(name, module)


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
        elif path.startswith(_worktrees) and not path.startswith(site + _environment):
            working.add(path[len(_checkout) :])
    proof = hashlib.sha256(
        json.dumps([sorted(copied), sorted(working), list(_roots.items())]).encode()
    ).hexdigest()
    return len(copied), len(working), proof


if __name__.startswith("_local_check_"):
    _copy = os.path.realpath(os.getcwd()) + os.sep
    location = os.environ.pop("HARNESS_CHECKOUT", "")
    _checkout = os.path.realpath(location) + os.sep if location else ""
    import pytest

    sys.addaudithook(_executed)

    @pytest.hookimpl(tryfirst=True, specname="pytest_load_initial_conftests")
    def pytest_resolve_imports(early_config: Any) -> None:
        _map_sources(early_config)
        _modules()
        sys.meta_path.insert(0, _ProjectFinder())


_UNREADABLE_PLUGIN = (Unsupported, OSError)
_source_cache: dict[str, tuple[tuple[int, ...], str]] = {}
_at_collection: tuple[Plugin, ...] | None = None
_late_registration = False


def _fingerprint(path: str) -> str:
    file = os.stat(path)
    key = (file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns, file.st_ctime_ns)
    previous = _source_cache.get(path)
    if previous is not None:
        if previous[0] != key:
            raise OSError
        return previous[1]
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while chunk := source.read(65536):
            digest.update(chunk)
    value = digest.hexdigest()
    _source_cache[path] = (key, value)
    return value


def _implementation_files(function: Any) -> set[str]:
    """Include every project wrapper and the hook beneath it exactly once."""
    seen: set[int] = set()
    files: set[str] = set()
    while function is not None:
        if id(function) in seen:
            raise Unsupported("check_plugin")
        seen.add(id(function))
        code = getattr(function, "__code__", None)
        if code is not None and os.path.isabs(code.co_filename):
            origin = os.path.realpath(code.co_filename)
            if origin.startswith(_copy):
                files.add(origin)
        function = getattr(function, "__wrapped__", None)
    return files


def _inventory(manager: Any) -> tuple[Plugin, ...]:
    """Collect every hook implementation, including class and instance plugins."""
    from importlib import metadata
    from types import ModuleType

    installs = {
        id(obj): (dist.project_name, dist.version)
        for obj, dist in manager.list_plugin_distinfo()
    }
    distributions: Mapping[str, list[str]] | None = None
    objects: dict[tuple[bool, str, str], list[tuple[str, str, tuple[str, ...]]]] = (
        defaultdict(list)
    )
    for _, plugin in manager.list_name_plugin():
        if plugin is None or plugin is sys.modules[__name__]:
            continue
        if isinstance(plugin, ModuleType):
            owner = plugin
            identity = plugin.__name__
        else:
            cls = plugin if isinstance(plugin, type) else type(plugin)
            owner = sys.modules.get(cls.__module__)
            identity = cls.__module__ + "." + cls.__qualname__
        source = getattr(owner, "__file__", None)
        if not source or not owner:
            raise Unsupported("check_plugin")
        path = os.path.realpath(source)
        local = path.startswith(_copy)
        if not local and owner.__name__.partition(".")[0] in ("_pytest", "pluggy"):
            continue
        callers = manager.get_hookcallers(plugin) or ()
        hooks = tuple(sorted(h.name for h in callers))
        if not hooks:
            continue
        version = ""
        if local:
            label = path[len(_copy) :]
            # pytest may derive the module name from the temporary directory.
            identity = (
                label
                if isinstance(plugin, ModuleType)
                else type(plugin).__qualname__
                if not isinstance(plugin, type)
                else plugin.__qualname__
            )
        else:
            distinfo = installs.get(id(plugin)) or installs.get(id(owner))
            if distinfo:
                label, version = distinfo
            else:
                if distributions is None:
                    distributions = metadata.packages_distributions()
                names = distributions.get(owner.__name__.partition(".")[0], [])
                label = names[0] if len(names) == 1 else owner.__name__
                if len(names) == 1:
                    version = metadata.version(label)
        objects[local, label, version].append((identity, _fingerprint(path), hooks))
        # A registered module can re-export an implementation. Bind the
        # defining project file too, even if the import statement is unchanged.
        for caller in callers:
            for impl in caller.get_hookimpls():
                if impl.plugin is not plugin:
                    continue
                for origin in _implementation_files(impl.function) - {path}:
                    key = origin[len(_copy) :]
                    objects[True, key, ""].append(
                        (identity, _fingerprint(origin), (caller.name,))
                    )
    return tuple(
        Plugin(
            local,
            label,
            version,
            hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest(),
            tuple(sorted({name for _, _, hooks in rows for name in hooks})),
        )
        for (local, label, version), rows in sorted(objects.items())
    )


def pytest_plugin_registered(plugin: Any, plugin_name: str, manager: Any) -> None:
    global _late_registration
    if _at_collection is not None:
        _late_registration = True


def pytest_sessionstart(session: Any) -> None:
    global _stream
    import pytest

    fd = int(os.environ.pop("HARNESS_EVENTS_FD"))
    os.set_inheritable(fd, False)
    _stream = os.fdopen(fd, "wb")
    settings, inactive = _settings(session.config)
    base = hashlib.sha256(
        json.dumps([settings, inactive, _undecided], default=str).encode()
    ).hexdigest()
    _emit(
        "begin",
        os.environ.pop("HARNESS_EVENTS_NONCE"),
        pytest.__version__,
        f"{sys.version_info.major}.{sys.version_info.minor}",
        base,
        settings + [f"{key} (declared but not in effect)" for key in inactive],
        any("rerun" in key or "retry" in key for key in settings),
    )


def _collected_kind(item: Any) -> str:
    if item.nodeid not in _collected:
        # A plugin may insert an item in modifyitems. There was no opportunity
        # to bind its original callable. Require the separate reported-only consent.
        _collected[item.nodeid] = "other"
        _emit("case", item.nodeid, item.get_closest_marker("xfail") is not None)
    return _collected[item.nodeid]


def pytest_deselected(items: Any) -> None:
    for item in items:
        _collected_kind(item)
        _emit("out", item.nodeid)


_tool: int | None = None
_counters: dict[int, list[int]] = {}
_targets: dict[str, Any] = {}
_collected: dict[str, str] = {}
_calling: int | None = None


def _outer_call(code: Any) -> bool:
    if _calling is not None and _calling != id(code):
        return False
    # Inspect the actual depth at each local event. When an exception
    # unwinds a call there is no return event to decrement a depth counter.
    current = inspect.currentframe()
    callback = current.f_back if current else None
    target = callback.f_back if callback else None
    del current
    if target is None or target.f_code is not code:
        return False
    parent = target.f_back
    while parent is not None:
        if parent.f_code is code:
            return False
        parent = parent.f_back
    return True


def _start(code: Any, offset: int) -> None:
    if _outer_call(code):
        _counters[id(code)][0] += 1


def _returned(code: Any, offset: int, result: object) -> None:
    if _outer_call(code):
        _counters[id(code)][1] += 1


def _kind(item: Any) -> str:
    if getattr(sys, "monitoring", None) is None:
        return "legacy-python"
    if type(item).__name__ == "DoctestItem":
        return "doctest"
    obj = getattr(item, "obj", None)
    if not callable(obj):
        return "other"
    if getattr(obj, "is_hypothesis_test", False):
        return "property"
    try:
        code = getattr(inspect.unwrap(obj), "__code__", None)
    except ValueError:
        code = None
    if code is None:
        return "other"
    path = getattr(item, "path", None)
    if (
        not path
        or not os.path.realpath(path).startswith(_copy)
        or os.path.realpath(code.co_filename) != os.path.realpath(path)
    ):
        return "foreign-function"
    _targets[item.nodeid] = code
    return "python"


def _observe(code: Any) -> None:
    global _tool
    m = getattr(sys, "monitoring", None)
    if m is None or id(code) in _counters:
        return
    if _tool is None:
        for candidate in (3, 4, 0, 1, 2, 5):
            if m.get_tool(candidate) is not None:
                continue
            try:
                m.use_tool_id(candidate, __name__)
            except ValueError:
                continue
            _tool = candidate
            break
        if _tool is None:
            return
        m.register_callback(_tool, m.events.PY_START, _start)
        m.register_callback(_tool, m.events.PY_RETURN, _returned)
    _counters[id(code)] = [0, 0]
    m.set_local_events(_tool, code, m.events.PY_START | m.events.PY_RETURN)


def _release() -> None:
    global _tool
    m = getattr(sys, "monitoring", None)
    if _tool is not None and m is not None and m.get_tool(_tool) == __name__:
        for code in _targets.values():
            if _counters.pop(id(code), None) is not None:
                m.set_local_events(_tool, code, 0)
        m.register_callback(_tool, m.events.PY_START, None)
        m.register_callback(_tool, m.events.PY_RETURN, None)
        m.free_tool_id(_tool)
    _tool = None
    _targets.clear()
    _collected.clear()
    _counters.clear()


def _active(code: Any) -> bool:
    m = getattr(sys, "monitoring", None)
    return bool(
        _tool is not None
        and m is not None
        and m.get_tool(_tool) == __name__
        and m.get_local_events(_tool, code) == m.events.PY_START | m.events.PY_RETURN
    )


if __name__.startswith("_local_check_"):
    import pytest

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_itemcollected(item: Any) -> Generator[None, Any, Any]:
        # Bind before modifyitems can substitute a different callable.
        kind = _kind(item)
        _collected[item.nodeid] = kind
        if kind == "python" and not item.config.getoption("collectonly", default=False):
            _observe(_targets[item.nodeid])
        _emit("case", item.nodeid, item.get_closest_marker("xfail") is not None)
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(item: Any) -> Generator[None, Any, Any]:
        global _calling
        code = _targets.get(item.nodeid)
        counts = _counters.get(id(code))
        # Calling B as a helper inside A is part of A. B still needs its own
        # complete attempt, and a second call of A is still a repeat.
        previous, _calling = _calling, id(code)
        if code is None or counts is None:
            try:
                return (yield)
            finally:
                _calling = previous
        # A setup or collection hook may already have called the test. Charge
        # that entry to this attempt and never mistake it for the call phase.
        active = counts == [0, 0] and _active(code)
        try:
            return (yield)
        finally:
            _calling = previous
            _emit(
                "body",
                item.nodeid,
                counts[0],
                counts[1],
                active and _active(code),
            )
            counts[:] = [0, 0]

    def pytest_unconfigure(config: Any) -> None:
        _release()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection_finish(session: Any) -> Generator[None, Any, Any]:
        global _at_collection
        result = yield
        for item in session.items:
            _emit("in", item.nodeid, _collected_kind(item))
        try:
            _at_collection = _inventory(session.config.pluginmanager)
        except _UNREADABLE_PLUGIN:
            _emit("plugin-error")
        else:
            _emit("ready", [astuple(item) for item in _at_collection])
        return result

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(
        session: Any, exitstatus: int
    ) -> Generator[None, Any, Any]:
        result = yield
        try:
            changed = _late_registration or _at_collection != _inventory(
                session.config.pluginmanager
            )
        except _UNREADABLE_PLUGIN:
            changed = True
        _finish(exitstatus, changed)
        return result


def pytest_collectreport(report: Any) -> None:
    if report.failed:
        _emit("collection_error", report.nodeid.partition("::")[0])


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


def _finish(exitstatus: int, changed: bool) -> None:
    outside_call = any(row != [0, 0] for row in _counters.values())
    _release()
    _emit(
        "origins",
        *_origins(),
        min(_outside, default=None),
        outside_call,
        list(_roots.items()),
        _undecided,
        _missing_source,
        changed,
    )
    _emit("end", _count, _hash.hexdigest(), int(exitstatus))
    _stream.close()


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError


def _strings(value: Any) -> tuple[str, ...]:
    _require(type(value) is list and all(type(v) is str for v in value))
    return tuple(value)


def _pairs(value: Any) -> tuple[tuple[str, str], ...]:
    _require(type(value) is list)
    result: list[tuple[str, str]] = []
    for row in value:
        left, right = _strings(row)
        result.append((left, right))
    return tuple(result)


def read(source: BinaryIO, nonce: str, *, collect: bool = False) -> Report:
    """Check frame order, the exact stream and complete attempt lifetimes."""
    first = source.readline()
    header = json.loads(first)
    if header == ["unsupported", nonce, "check_workers"]:
        raise Unsupported("check_workers")
    kind, token, version, python, base, settings, retry = header
    inventory: tuple[Plugin, ...] = ()
    changed_plugins = False
    controls = ""
    _require(
        kind == "begin"
        and token == nonce
        and type(version) is str
        and type(base) is str
        and type(python) is str
        and re.fullmatch(r"[0-9]+\.[0-9]+", python) is not None
        and type(retry) is bool
    )
    digest = hashlib.sha256(first)
    error_files: list[str] = []
    ready = False
    discovered: list[str] = []
    xfails: list[str] = []
    selected: list[str] = []
    kinds: list[str] = []
    witness: dict[str, tuple[int, int, bool]] = {}
    dropped: list[str] = []
    attempts: list[Attempt] = []
    numbers: dict[str, int] = defaultdict(int)
    running: dict[str, list[str]] = {}
    origin: tuple[int, int, str] | None = None
    outside: str | None = None
    outside_call = False
    layouts: tuple[tuple[str, str], ...] = ()
    unclear: tuple[tuple[str, str], ...] = ()
    missing_source = False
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
                and not witness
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
                tuple(p.name for p in inventory),
                tuple(discovered),
                tuple(selected),
                tuple(dropped),
                tuple(xfails),
                tuple(attempts),
                len(error_files),
                status,
                retry,
                *origin,
                tuple(kinds),
                outside,
                outside_call,
                layouts,
                unclear,
                missing_source,
                tuple(error_files),
                inventory,
                changed_plugins,
                python,
            )
        digest.update(raw)
        _require(origin is None)
        if name == "origins":
            (
                copied,
                working,
                proof,
                outside,
                outside_call,
                layers,
                choices,
                missing_source,
                changed_plugins,
            ) = values
            _require(type(changed_plugins) is bool)
            layouts = _pairs(layers)
            unclear = _pairs(choices)
            _require(type(missing_source) is bool)
            _require(type(outside_call) is bool)
            _require(outside is None or type(outside) is str)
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
        elif name == "plugin-error":
            raise Unsupported("check_plugin")
        elif name == "ready":
            _require(not ready and len(values) == 1 and type(values[0]) is list)
            pins: list[Plugin] = []
            for local, label, release, fingerprint, functions in cast(
                list[Any], values[0]
            ):
                _require(
                    type(local) is bool
                    and type(label) is str
                    and type(release) is str
                    and type(fingerprint) is str
                    and len(fingerprint) == 64
                )
                pins.append(
                    Plugin(local, label, release, fingerprint, _strings(functions))
                )
            inventory = tuple(pins)
            controls = hashlib.sha256(
                json.dumps(["hooks/1", base, values[0]]).encode()
            ).hexdigest()
            retry = retry or any(
                ("rerun" in p.name or "retry" in p.name) and not p.local
                for p in inventory
            )
            ready = True
        elif name == "collection_error":
            (filename,) = _strings(values)
            error_files.append(filename)
        elif name in ("in", "out", "case"):
            _require(not ready and type(values[0]) is str and bool(values[0]))
            if name == "case":
                case, xfail = values
                _require(type(xfail) is bool)
                discovered.append(case)
                if xfail:
                    xfails.append(case)
            elif name == "in":
                case, mode = values
                _require(
                    mode
                    in (
                        "python",
                        "legacy-python",
                        "doctest",
                        "property",
                        "other",
                        "foreign-function",
                    )
                )
                selected.append(case)
                kinds.append(mode)
            else:
                (case,) = values
                dropped.append(case)
        elif name == "body":
            case, starts, returns, active = values
            _require(
                ready
                and not collect
                and case not in witness
                and running.get(case) == ["passed"]
                and type(starts) is int
                and type(returns) is int
                and 0 <= returns <= starts
                and type(active) is bool
            )
            witness[case] = (starts, returns, active)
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
                    Attempt(
                        case,
                        numbers[case],
                        outcome,
                        called,
                        (*parts, result),
                        *witness.pop(case, (0, 0, False)),
                    )
                )
        else:
            raise ValueError
    raise ValueError
