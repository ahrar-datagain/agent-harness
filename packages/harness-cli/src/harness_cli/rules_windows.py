import codecs
import ctypes
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

type Row = dict[str, Any]
_DEFAULTS = {"codex": ".codex/AGENTS.md", "claudeAgent": ".claude/CLAUDE.md", "antigravity": ".gemini/GEMINI.md"}
_HOMES = {"codex": ("CODEX_HOME",), "claudeAgent": ("CLAUDE_CONFIG_DIR",), "antigravity": ("GEMINI_CLI_HOME", "ANTIGRAVITY_HOME")}
_PROFILE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
_MARK = b"agent-harness startup"
_END = b"\n<!-- end agent-harness startup -->\n\n"
_BLOCK = re.compile(rb"<!-- agent-harness startup [0-9a-f]{32} -->\n(.*?)" + re.escape(_END), re.DOTALL)
_PROBLEMS = (OSError, ValueError, KeyError)


def _object(data: object) -> Row:
    if not isinstance(data, dict):
        raise ValueError
    return cast(Row, data)


def _unique(items: list[tuple[str, Any]]) -> Row:
    if len(dict(items)) != len(items):
        raise ValueError
    return dict(items)


def _same(value: object, directory: Path) -> bool:
    return value in (None, "") or isinstance(value, str) and Path(value) == directory


def antigravity(data: Path, name: str) -> Path:
    return data / "providers/antigravity" / hashlib.sha256(name.encode()).hexdigest()


def _standard(home: Path, driver: str, name: str, row: Row) -> bool:
    conf = _object(row.get("config", {}))
    if driver != "antigravity" and name != driver and conf.get("setupMode") == "managed":
        return False
    usual = (home / _DEFAULTS[driver]).parent
    for part in (row, conf):
        if part.get("shadowHomePath") or not all(_same(part.get(key), usual) for key in ("configDir", "homePath", "configDirPath", "userDataDir")):
            return False
        environment = json.dumps([part.get("environment"), part.get("env")]).upper()
        if any(key in environment for key in (*_HOMES[driver], "USERPROFILE", "HOME")):
            return False
    return True


def profiles(home: Path, raw: bytes) -> tuple[dict[str, str], list[str]]:
    settings = _object(json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique))
    instances = _object(settings.get("providerInstances", {}))
    base = {key: {"driver": key, "config": value} for key, value in _object(settings.get("providers", {})).items()}
    projects = _object(settings.get("projectSettingsOverrides", {}))
    overrides = [_object(_object(project).get("providerInstances", {})) for project in projects.values()]
    enabled = {name for group in overrides for name, value in group.items() if _object(value).get("enabled") is True}
    roles: dict[str, str] = {}
    issues: set[str] = set()
    for group in (base, instances, *overrides):
        for name, value in group.items():
            row = _object(value)
            driver = row.get("driver", _object(instances.get(name, {})).get("driver", name))
            conf = _object(row.get("config", {}))
            if not _PROFILE.fullmatch(name) or not isinstance(driver, str):
                raise ValueError
            if any(type(part.get("enabled", True)) is not bool for part in (row, conf)):
                raise ValueError
            if False in (row.get("enabled"), conf.get("enabled")) and name not in enabled:
                continue
            if group is not instances and group is not base and name not in instances and name not in base and name not in ("codex", "claudeAgent"):
                issues.add(name)
                continue
            if name in _DEFAULTS and name != driver or driver not in _DEFAULTS:
                issues.add(name)
                continue
            if not _standard(home, driver, name, row) or roles.setdefault(name, driver) != driver:
                issues.add(name)
    return {key: value for key, value in roles.items() if key not in issues}, sorted(issues)


def _info(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError
    return info


def absent(folder: Path) -> bool:
    try:
        folder.lstat()
    except FileNotFoundError:
        return True
    return False


def _folder(path: Path) -> None:
    for folder in (*reversed(path.parents), path):
        if not stat.S_ISDIR(_info(folder).st_mode):
            raise ValueError


def _read(path: Path) -> bytes | None:
    try:
        info = _info(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError
        return stream.read()


def _block(rule: bytes, own: str) -> bytes:
    return b"<!-- agent-harness startup %s -->\n%s%s" % (hashlib.sha256(own.encode() + b"\n" + rule).hexdigest()[:32].encode(), rule, _END)


def _replacement(raw: bytes | None, rule: bytes, previous: Row, own: str) -> tuple[bytes | None, Row]:
    body = raw or b""
    body.decode("utf-8-sig")
    mine = next((found for found in _BLOCK.finditer(body) if found[0] == _block(found[1], own)), None)
    if not mine and previous and raw is not None and (rule or _MARK in body):
        raise ValueError
    at = len(codecs.BOM_UTF8) if body.startswith(codecs.BOM_UTF8) else 0
    left, right = (body[: mine.start()], body[mine.end() :]) if mine else (body[:at], body[at:])
    rest = left + right
    created = previous.get("created") is True if mine else raw is None
    if not rule:
        return (None if raw is None or created and not rest else rest), {}
    heading = rule.split(b"**", 2)[1] if rule.startswith(b"- **") else rule
    if heading.lower() in rest.lower() or _MARK in rest or _MARK in rule:
        raise ValueError
    return left + _block(rule, own) + right, {"created": created, "alone": not rest}


def _publish(path: Path, before: bytes | None, after: bytes | None, check: Callable[[], None]) -> None:
    fd, temp = tempfile.mkstemp(dir=path.parent)
    stage = Path(temp)
    saved = stage.with_suffix(".before")
    try:
        with os.fdopen(fd, "wb") as file:
            if after is not None:
                file.write(after)
                file.flush()
                os.fsync(file.fileno())
        check()
        _folder(path.parent)
        if _read(path) != before or os.path.lexists(saved):
            raise ValueError
        if before is None:
            os.link(stage, path)
        elif after is None:
            path.rename(saved)
        else:
            replace = getattr(ctypes, "windll").kernel32.ReplaceFileW
            if not replace(str(path), str(stage), str(saved), 0, None, None):
                raise OSError
        if before is not None:
            if _read(saved) != before or _read(path) != after:
                raise ValueError
            saved.unlink()
    finally:
        stage.unlink(missing_ok=True)


def _available(file: Path, label: str) -> str:
    _folder(file.parent)
    if label == "codex" and (_read(file.with_name("AGENTS.override.md")) or b"").strip():
        return "AGENTS.override.md takes precedence"
    if label.startswith("T3 "):
        config = file.parent / "config"
        _folder(config)
        if os.path.lexists(config / ".gemini"):
            _folder(config / ".gemini")
        if any(os.path.lexists(folder / file.name) for folder in (config, config / ".gemini")):
            return "multiple possible instruction files"
    return ""


def project(home: Path, identity: str, rule: str, receipts: Row, own: str, pending: bool, write: bool, excluded: set[str], limit: int) -> Row:
    data = home / ".t3/userdata"
    marker, settings = data / "environment-id", data / "settings.json"
    _folder(data)

    def stamps() -> list[tuple[int, int, int]]:
        return [(info.st_ino, info.st_size, info.st_mtime_ns) for info in map(_info, (marker, settings))]

    before = stamps()
    original = _read(settings)
    if original is None or (_read(marker) or b"").strip() != identity.encode():
        raise ValueError
    roles, uncertain = profiles(home, original)
    targets = {name: home / path for name, path in _DEFAULTS.items() if name not in excluded and name not in uncertain}
    issues = dict.fromkeys(excluded, "alternate home")
    issues.update({f"T3 {name}": "profile unverified" for name in uncertain})
    profiles_dir = data / "providers/antigravity"
    folders = {antigravity(data, name): name for name, driver in roles.items() if driver == "antigravity" and driver not in excluded}
    targets.update({f"T3 {name}": folder / "GEMINI.md" for folder, name in folders.items()})
    try:
        _folder(profiles_dir)
        if any(profile not in folders for profile in profiles_dir.iterdir()):
            issues["T3 Antigravity"] = "unmatched profile folder"
    except FileNotFoundError:
        pass
    except _PROBLEMS:
        issues["T3 Antigravity"] = "unverifiable profile directory"

    def check() -> None:
        _folder(data)
        if stamps() != before:
            raise ValueError

    check()
    optional = _DEFAULTS.keys() - ({*roles.values()} - {"antigravity"})
    unused: list[str] = []
    installed: list[str] = []
    changed: list[str] = []
    kept = receipts.copy()
    for label, file in targets.items():
        previous = _object(receipts.get(label, {}))
        if not rule and not previous and not pending:
            continue
        try:
            if label in optional and not previous and absent(file.parent):
                unused.append(label)
                continue
            if (why := _available(file, label)) and rule:
                issues[label] = why
                continue
            raw = _read(file)
            if raw is None and previous and not previous.get("alone"):
                issues[label] = "the file and the personal text in it are missing"
                continue
            after, record = _replacement(raw, rule.encode(), previous, own)
            if rule and file.name == "GEMINI.md" and after and len(after) > limit:
                issues[label] = "instructions too long"
                continue
            if raw != after:
                if not write:
                    issues[label] = "missing or stale guidance"
                    continue
                _publish(file, raw, after, check)
                changed.append(label)
            if _read(file) != after:
                raise ValueError
            if record:
                kept[label] = record
                if why := _available(file, label):
                    issues[label] = why
                    continue
                installed.append(label)
            else:
                kept.pop(label, None)
        except FileNotFoundError:
            if rule or previous:
                issues[label] = "expected profile is missing"
        except _PROBLEMS:
            issues[label] = "conflicting, edited or unverifiable guidance"
    pending = pending and bool(issues.keys() & targets.keys())
    for label in kept.keys() - targets.keys():
        issues.setdefault(label, "no longer a verified profile")
    try:
        check()
        if _read(settings) != original or (_read(marker) or b"").strip() != identity.encode():
            raise ValueError
    except _PROBLEMS:
        installed.clear()
        issues["T3"] = "identity or settings changed during verification"
    return dict(installed=installed, unused=unused, changed=changed, issues=issues, receipts=kept, pending=pending)


def run(expected: str, identity: str, rule: str, receipts: Row, own: str, pending: bool, write: bool, limit: int) -> None:
    stop = threading.Timer(8, os._exit, (1,))
    stop.daemon = True
    stop.start()
    home = Path.home()
    if home != Path(expected) or not _same(os.environ.get("HOME"), home) or not _same(os.environ.get("T3CODE_HOME"), home / ".t3"):
        raise ValueError
    excluded = {key for key, names in _HOMES.items() if any(os.environ.get(name) for name in names)}
    print(json.dumps(project(home, identity, rule, receipts, own, pending, write, excluded, limit)))
