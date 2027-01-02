import hashlib
import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from harness_core import _directories, files, paths
from harness_core.errors import HarnessError
from harness_core.files import JSON

if TYPE_CHECKING:
    from harness_core.line_versions import Line, Record

DEFAULT_MAX_AGE_HOURS: Final = 24
_IMPLICIT: Final = ("codex", "claudeAgent")
_INSTANCE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
_TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+-]*")
_MAX_IDENTIFIER = 96
_MAX_TOKEN = 64
_MAX_NAMESPACES = 1
_VERSION = re.compile(r"([kv]?)([0-9]+(?:\.[0-9]+)*)")
_SNAPSHOT = re.compile(r"-([0-9]{8}|(?:[0-9]{4}-)?[0-9]{2}-[0-9]{2})$")
EFFORT_IDS: Final = frozenset({"effort", "reasoningEffort", "thought_level", "reasoning_effort"})
_TIERS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_REFRESH = "In T3, open Settings → Providers and select Refresh provider status."
_CHOOSE = "Choose a listed selector or check the provider in T3 if none are available."
_SETTINGS = "Check T3CODE_HOME and the provider settings in T3."
type Report = dict[str, Any]


def clock() -> datetime:
    return datetime.now(UTC)


def _identifier(value: str) -> bool:
    if len(value) > _MAX_IDENTIFIER or value.count("/") > _MAX_NAMESPACES:
        return False
    return all(len(part) <= _MAX_TOKEN and _TOKEN.fullmatch(part) for part in value.split("/"))


def valid_selector(instance: str, line: str, effort: str | None = None) -> bool:
    return bool(_INSTANCE.fullmatch(instance)) and _identifier(line) and (effort is None or bool(_TOKEN.fullmatch(effort)))


def _object(value: JSON) -> dict[str, JSON]:
    if not isinstance(value, dict):
        raise ValueError
    return value


def _array(value: JSON) -> list[JSON]:
    if not isinstance(value, list):
        raise ValueError
    return value


def _token(value: JSON) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError
    return value


def _flag(obj: Mapping[str, JSON], key: str, default: bool = False) -> bool:
    value = obj.get(key, default)
    if type(value) is not bool:
        raise ValueError
    return value


def _timestamp(value: JSON) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    when = datetime.fromisoformat(value)
    if when.utcoffset() is None:
        raise ValueError
    return when.astimezone(UTC)


def _snapshot(leaf: str) -> tuple[str, str]:
    suffix = _SNAPSHOT.search(leaf)
    if not suffix or not suffix.start():
        return leaf, ""
    base = leaf[: suffix.start()]
    digits = suffix[1].replace("-", "")
    if len(digits) == 4:
        parts = base.split("-")
        if _VERSION.fullmatch(parts[-1]) or not any(_VERSION.fullmatch(p) for p in parts):
            return leaf, ""
    try:
        date.fromisoformat(digits if len(digits) == 8 else "2000" + digits)
    except ValueError:
        return leaf, ""
    return base, digits


def _line(slug: str) -> tuple[str, tuple[int, ...], str]:
    prefix, _, leaf = slug.lower().rpartition("/")
    leaf, stamp = _snapshot(leaf)
    parts = leaf.split("-")
    words: list[str] = []
    numbers: list[int] = []
    previous_word = False
    for part in parts:
        match = _VERSION.fullmatch(part)
        if not match:
            words.append(part)
            previous_word = True
            continue
        if numbers and (previous_word or match[1]):
            return slug.lower(), (), ""
        if match[1] == "k":
            words.append("k")
        numbers.extend(int(n) for n in match[2].split("."))
        previous_word = False
    if not words:
        return slug.lower(), (), ""
    while len(numbers) > 1 and not numbers[-1]:
        numbers.pop()
    return (prefix + "/" if prefix else "") + "-".join(words), tuple(numbers), stamp


def version_key(name: str) -> str:
    return name.lower()


def model_line(slug: str) -> str:
    return _line(slug)[0]


def _order(key: str) -> tuple[Any, ...]:
    _, number, stamp = _line(key)
    return number, not stamp, stamp if len(stamp) == 8 else "", key


def newest_of(keys: Iterable[str]) -> str | None:
    return max(keys, key=_order, default=None)


def _as_asked(name: str, asked: str) -> str:
    base, _, tier = name.lower().rpartition("-")
    return asked if tier in _TIERS and base == asked.lower() else name


def credited(asked: str, last: str | None, answered: Sequence[str] | None = None) -> tuple[str | None, str | None]:
    if last is None:
        return None, None
    last = _as_asked(last, asked)
    wanted, *models = (_line(name)[:2] for name in (asked, last, *(_as_asked(n, asked) for n in answered or ())))
    line = models[0][0]
    if models[0] == wanted:
        certain = True
    elif line.rpartition("-")[2] in _TIERS:
        certain = False
    else:
        certain = bool(answered) or not any(c.isdigit() for c in asked)
    return last, line if certain and len(set(models)) == 1 else None


def answers(last: str | None, listed: Sequence[str] | None, failed: bool) -> str | None:
    if listed is None:
        return None
    names = {name.lower() for name in (*listed, *([last] if last else []))}
    if names and not listed or not names and not failed:
        return None
    return json.dumps(sorted(names), separators=(",", ":"))


@dataclass(frozen=True)
class _Model:
    slug: str
    line: str
    version: tuple[int, ...]
    stamp: str
    legacy: bool
    default: bool
    aliases: tuple[str, ...]
    option: str | None
    efforts: tuple[str, ...]

    @property
    def key(self) -> str:
        return version_key(self.slug)


def _model(value: JSON) -> _Model:
    obj = _object(value)
    slug = obj.get("slug")
    if not isinstance(slug, str) or not _identifier(slug):
        raise ValueError
    aliases: list[str] = []
    for alias in _array(obj.get("aliases", [])):
        if not isinstance(alias, str) or not _identifier(alias):
            raise ValueError
        aliases.append(alias.lower())
    capabilities = _object(obj.get("capabilities", {}))
    option = None
    efforts: tuple[str, ...] = ()
    for item in _array(capabilities.get("optionDescriptors", [])):
        descriptor = _object(item)
        key = _token(descriptor.get("id"))
        role = descriptor.get("role")
        if role != "reasoning" and not (role is None and key in EFFORT_IDS):
            continue
        if option is not None or descriptor.get("type") != "select":
            raise ValueError
        option = key
        efforts = tuple(_token(_object(c).get("id")) for c in _array(descriptor.get("options")))
        if not efforts or len(set(efforts)) != len(efforts):
            raise ValueError
    return _Model(
        slug,
        *_line(slug),
        _flag(obj, "isLegacy"),
        _flag(obj, "isDefault"),
        tuple(dict.fromkeys(aliases)),
        option,
        efforts,
    )


def _usage(value: JSON, now: datetime) -> Report | None:
    if value is None:
        return None
    usage = _object(value)
    checked = _timestamp(usage.get("checkedAt"))
    if checked > now:
        raise ValueError
    windows: list[Report] = []
    for item in _array(usage.get("windows")):
        row = _object(item)
        percent = row.get("usedPercent")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not 0 <= percent <= 100:
            raise ValueError
        window: Report = {"usedPercent": percent}
        kind = row.get("kind")
        window["kind"] = kind if kind in ("weekly", "monthly", "session") else "other"
        if not isinstance(kind, str) or not kind.strip():
            window["missing_kind"] = True
        if row.get("id") is not None:
            window["id"] = _token(row["id"])
        if row.get("resetsAt") is not None:
            window["resetsAt"] = _timestamp(row["resetsAt"]).isoformat()
        duration = row.get("windowDurationMins")
        if duration is not None:
            if type(duration) is not int or duration < 0:
                raise ValueError
            window["windowDurationMins"] = duration
        for scope in ("modelIds", "providerIds"):
            if scope in row and row[scope] is None:
                window["invalid_scope"] = True
            if row.get(scope) is not None:
                identifiers = _array(row[scope])
                if not all(isinstance(item, str) and _identifier(item) for item in identifiers):
                    raise ValueError
                window[scope] = identifiers
        windows.append(window)
    unavailable = usage.get("unavailable")
    if unavailable is not None and not isinstance(unavailable, (bool, dict)):
        raise ValueError
    return {
        "checked_at": checked.isoformat(),
        "age_seconds": int((now - checked).total_seconds()),
        "windows": windows,
        "needs_access": usage.get("needsUsageAccess") is not None and _flag(usage, "needsUsageAccess"),
        "zero_spend_cap": usage.get("zeroSpendCap") is not None and _flag(usage, "zeroSpendCap"),
        "unavailable": unavailable is True or isinstance(unavailable, dict),
    }


def _error(code: str, hint: str, candidates: tuple[str, ...] = ()) -> Report:
    return {
        "ok": False,
        "code": code,
        "hint": hint,
        "candidates": candidates,
        "target": None,
    }


def _apply_effort(model: _Model, requested: str) -> str | None:
    return _level(model.efforts, requested)


def _level(offered: Collection[str], requested: str, higher: bool = False) -> str | None:
    tier = requested.lower()
    if tier not in _TIERS:
        return requested if requested in offered else None
    shared = {e.lower(): e for e in offered if e.lower() in _TIERS}
    if higher:
        for level in _TIERS[_TIERS.index(tier) + 1 :]:
            if level in shared:
                return shared[level]
    if tier in shared:
        return shared[tier]
    if not shared:
        return None
    highest = max(shared, key=_TIERS.index)
    return shared[highest] if _TIERS.index(tier) > _TIERS.index(highest) else None


def reader_options(options: Report, level: str | None, offer: Report, same: bool) -> Report | None:
    key = offer["effort"]
    requested = level or options.get(key)
    if not requested:
        return options
    if not isinstance(requested, str):
        return None
    higher = same and model_line(offer["model"]).rpartition("/")[2] != "gpt-astra"
    applied = _level(offer["tiers"], requested, higher)
    return {**options, key: applied} if applied else None


def nearest(effort: str, offered: Collection[str]) -> str:
    if effort.lower() not in _TIERS:
        return "max"
    at = _TIERS.index(effort.lower())
    has = {_TIERS.index(one.lower()) for one in offered if one.lower() in _TIERS}
    less = has - {_TIERS.index("max")} or has
    return _TIERS[min((one for one in less if one > at), default=max(less, default=at))]


def _newest(models: list[_Model]) -> tuple[list[_Model], str]:
    if len(models) > 1 and (all(m.version for m in models) or not any(m.version for m in models)):
        best = max(m.version for m in models)
        peers = [m for m in models if m.version == best]
        rolling = [m for m in peers if not m.stamp]
        if rolling:
            return rolling, "version"
        if all(len(m.stamp) == 8 for m in peers):
            latest = max(m.stamp for m in peers)
            peers = [m for m in peers if m.stamp == latest]
        return peers, "snapshot"
    return models, "line"


@dataclass(frozen=True)
class Listed:
    models: tuple[_Model, ...]


@dataclass(frozen=True)
class _Pick:
    line: str
    models: list[_Model]
    method: str


@dataclass
class _Provider:
    instance: str
    limit: int | None
    record: Callable[[], Record]
    age: int | None = None
    checked_at: str | None = None
    problem: Report | None = None
    warnings: list[str] = field(default_factory=list[str])
    usage: Report | None = None
    lines: dict[str, list[_Model]] = field(default_factory=dict[str, list[_Model]])
    aliases: dict[str, list[_Model]] = field(default_factory=dict[str, list[_Model]])
    version_aliases: dict[str, list[_Model]] = field(default_factory=dict[str, list[_Model]])
    defaults: list[_Model] = field(default_factory=list[_Model])
    by_slug: dict[str, _Model] = field(default_factory=dict[str, _Model])
    signed_in: bool = False
    summary_ready: bool = False
    reset_account: str = field(default="", repr=False, compare=False)
    reset_credits: int | None = field(default=None, repr=False, compare=False)
    revision: tuple[int, ...] = ()
    summary_order: tuple[str | None, ...] = ()

    def project(self, obj: dict[str, JSON], now: datetime) -> None:
        checked = _timestamp(obj.get("checkedAt"))
        self.checked_at = checked.isoformat()
        elapsed = (now - checked).total_seconds()
        self.age = int(elapsed)
        rows = _array(obj.get("models"))
        models = [_model(row) for row in rows]
        self.by_slug = {m.slug.lower(): m for m in models}
        if len(self.by_slug) != len(models):
            raise ValueError
        if obj.get("modelsRetained", False) is False and obj.get("modelsIncomplete", False) is False:
            self.summary_order = tuple(
                model.key if not model.legacy and _object(row).get("isCustom") is False else None for model, row in zip(models, rows, strict=True)
            )
        for model in models:
            self.lines.setdefault(model.line, []).append(model)
            if model.default and not model.legacy:
                self.defaults.append(model)
            for alias in model.aliases:
                if model_line(alias) != alias:
                    self.version_aliases.setdefault(alias, []).append(model)
                elif not model.legacy:
                    self.aliases.setdefault(alias, []).append(model)
        if elapsed < 0:
            self.problem = _error(
                "catalog_future",
                "Check the local clock and refresh T3.",
                self.selectors,
            )
        elif not models:
            self.problem = _error("catalog_empty", _REFRESH)
        elif self.limit is not None:
            if elapsed > self.limit * 3600:
                self.problem = _error(
                    "catalog_stale",
                    f"{_REFRESH} To accept older data, increase or omit --max-age-hours.",
                    self.selectors,
                )
        elif elapsed > DEFAULT_MAX_AGE_HOURS * 3600:
            self.warnings.append(f"{self.instance} catalog is stale ({self.age // 3600}h {self.age // 60 % 60}m old). {_REFRESH}")
        try:
            self.usage = _usage(obj.get("usageLimits"), now)
        except ValueError, OverflowError:
            self.usage = {"code": "usage_invalid", "hint": "Check usage data in T3."}

    def metadata(self) -> Report:
        return {
            "providerInstanceId": self.instance,
            "age_seconds": self.age,
            "checked_at": self.checked_at,
            "max_age_hours": self.limit if self.limit is not None else DEFAULT_MAX_AGE_HOURS,
            "age_enforced": self.limit is not None,
        }

    def _matches(self, line: str) -> tuple[list[_Model], str]:
        if line == "default":
            return self.defaults, "default"
        current = [m for m in self.lines.get(line, []) if not m.legacy]
        aliases = self.aliases.get(line, [])
        if aliases:
            if current and any(m.line != line for m in aliases):
                return list(dict.fromkeys(aliases + current)), "alias"
            return aliases, "alias"
        return _newest(current)

    def state(self, line: str) -> Line | None:
        state = self.record().lines.get((self.instance, line))
        return state if state and state.words else None

    def listed(self, line: str) -> Listed:
        return Listed(tuple(self.lines.get(line, [])))

    def _exact(self, name: str) -> _Model | None:
        aliases = self.version_aliases.get(name, [])
        return self.by_slug.get(name) or (aliases[0] if len(aliases) == 1 else None)

    def line_of(self, name: str) -> str | None:
        name = name.lower()
        if exact := self._exact(name):
            return exact.line
        lines = {m.line for m in self._matches(name)[0]}
        if len(lines) == 1:
            return lines.pop()
        return name if name in self.lines else None

    def _pick(self, name: str) -> _Pick:
        matches, method = self._matches(name)
        lines = {m.line for m in matches} or {name}
        if len(lines) > 1:
            return _Pick(name, matches, method)
        line = lines.pop()
        listed, state = self.listed(line), self.state(line)
        if not state or not listed.models:
            if method == "alias" or (method == "default" and len(matches) == 1):
                matches, _ = _newest([m for m in listed.models if not m.legacy])
            return _Pick(line, matches, method)
        served, why = state.answer(listed)
        return _Pick(line, [m for m in listed.models if m.key == served], why)

    @cached_property
    def selectors(self) -> tuple[str, ...]:
        names = {m.line for m in self.by_slug.values() if not m.legacy or self.state(m.line)}
        return tuple(sorted(name for name in names | {"default"} if len(self._pick(name).models) == 1))

    def choose(self, line: str, effort: str | None) -> Report:
        if self.problem:
            return self.problem
        exact = self._exact(line)
        version_aliases = self.version_aliases.get(line, [])
        if exact and (exact.version or exact.stamp or version_aliases):
            pick = self._pick(exact.line)
            current = pick.models[0].slug if len(pick.models) == 1 and pick.models[0].line == exact.line else None
            kind = "a legacy version" if exact.legacy else "a version"
            hint = f"{line} is {kind} of {exact.line}. "
            hint += f"Use {self.instance}/{exact.line} for the current model {current}." if current else "This line has no unique current model. " + _CHOOSE
            return _error("version_id_not_line", hint) | {
                "model_line": exact.line,
                "legacy": exact.legacy,
                "current_model": current,
            }
        pick = self._pick(line)
        matches, method = pick.models, pick.method
        if len(version_aliases) > 1:
            matches = version_aliases
        elif method == "left":
            named = ", ".join(m.slug for m in self.lines[pick.line])
            why = f"A person left every version of {pick.line} that T3 lists: {named}. To use one again: harness roster use {self.instance}/VERSION --by WHO --reason WHY"
            return _error("line_versions_all_left", why)
        group = self.lines.get(line, [])
        if not matches:
            if line == "default":
                return _error("default_missing", _CHOOSE)
            return _error("line_legacy" if group else "line_not_found", _CHOOSE)
        if len(matches) > 1:
            return _error("line_ambiguous", _CHOOSE) | {"conflicting_models": sorted(m.slug for m in matches)}
        model = matches[0]
        target: Report = {"providerInstanceId": self.instance, "model": model.slug}
        warnings: list[str] = []
        applied = None
        details: Report = {
            "matched_via": method,
            "effort_option": model.option,
            "efforts": list(model.efforts),
            "is_default": model.default,
        }
        if state := self.state(model.line):
            details["version"] = {
                "in_use": model.key,
                "why": method,
                "pinned": bool(method == "chosen" and state.choice and state.choice.word == "pin"),
            }
        if effort is not None:
            applied = _apply_effort(model, effort)
            if applied is None:
                return details | _error(
                    "effort_unsupported",
                    "Choose an offered effort or omit --effort.",
                )
            target["options"] = {model.option: applied}
            if applied.lower() != effort.lower():
                warnings.append(f"Requested effort {effort} lowered to {applied}, the highest offered.")
        return details | {
            "ok": True,
            "target": target,
            "applied_effort": applied,
            "warnings": warnings,
            "candidate_count": len(group or matches),
        }

    def inventory(self) -> Report:
        rows: list[Report] = []
        if not self.problem:
            for line, members in sorted(self.lines.items()):
                if all(m.legacy for m in members) and not self.state(line):
                    rows.append({"line": line, "status": "retired", "ok": True, "target": None})
                elif line == "default" and not any(m.default and not m.legacy for m in members):
                    rows.append({"line": line, "status": "reserved", "ok": True, "target": None})
                else:
                    rows.append({"line": line, **self.choose(line, None)})
        usage = self.usage
        if usage and "windows" in usage:
            usage = usage | {"windows": [{k: v for k, v in window.items() if k in {"kind", "id", "usedPercent", "resetsAt"}} for window in usage["windows"]]}
        return (
            self.metadata()
            | {
                "lines": rows,
                "usage": usage,
                "warnings": self.warnings,
                "ok": all(row["ok"] for row in rows) and not (self.usage and "code" in self.usage),
            }
            | (self.problem or {})
        )


def _revision(path: Path) -> tuple[int, ...]:
    try:
        return _directories.key(path.lstat())
    except OSError:
        return ()


def _read(path: Path) -> tuple[dict[str, JSON], tuple[int, ...]]:
    revision = _revision(path)
    value = files.read_state(path, default=False)
    if value is False:
        raise FileNotFoundError
    return _object(value), revision if revision == _revision(path) else ()


class _LegacySettings(ValueError):
    pass


def _settings(home: Path) -> tuple[dict[str, str | None], set[str], tuple[int, ...]]:
    raw, revision = _read(home / "userdata/settings.json")
    if _object(raw.get("providers", {})):
        raise _LegacySettings
    instances: dict[str, str | None] = {key: key for key in _IMPLICIT}
    allowed: set[str] = set()
    other_profiles: set[str] = set()
    for key, entry in _object(raw.get("providerInstances", {})).items():
        if not _INSTANCE.fullmatch(key):
            raise ValueError
        instance = _object(entry)
        driver = _token(instance.get("driver"))
        config = _object(instance.get("config", {}))
        enabled = _flag(instance, "enabled", True) and _flag(config, "enabled", True)
        instances[key] = driver if enabled else None
        if key != driver:
            other_profiles.add(driver)
        elif enabled and instance.get("usageAccess") == "allowed":
            allowed.add(key)
    return instances, allowed - other_profiles, revision


def _reset_account(instance: str, auth: dict[str, JSON], usage: JSON) -> tuple[str, int | None]:
    email, workspace = auth.get("email"), auth.get("workspaceId", "")
    if auth.get("status") != "authenticated" or not isinstance(email, str) or not email.strip() or not isinstance(workspace, str):
        return "", None
    identity = json.dumps([instance, email.strip().casefold(), workspace.strip()])
    credits = usage.get("resetCredits") if isinstance(usage, dict) else None
    count = credits.get("availableCount") if isinstance(credits, dict) else None
    return hashlib.sha256(identity.encode()).hexdigest()[:24], count if type(count) is int and count >= 0 else None


def _provider(
    home: Path,
    instance: str,
    driver: str,
    limit: int | None,
    now: datetime,
    record: Callable[[], Record],
) -> _Provider:
    provider = _Provider(instance, limit, record)
    try:
        data, provider.revision = _read(home / "caches" / f"{instance}.json")
        if data.get("instanceId") != instance or data.get("driver") != driver:
            provider.problem = _error("catalog_mismatch", _REFRESH)
        elif not _flag(data, "enabled") or data.get("status") == "disabled":
            provider.problem = _error("provider_disabled", _SETTINGS)
        elif isinstance(advisory := data.get("compatibilityAdvisory"), dict) and advisory.get("status") == "broken":
            version = data.get("version")
            label = f"the installed version of {instance}"
            if isinstance(version, str) and len(version) <= _MAX_TOKEN and _TOKEN.fullmatch(version):
                label = f"{instance} {version}"
            provider.problem = _error("provider_incompatible", f"T3 says {label} does not work with this T3 release.")
        elif not _flag(data, "installed") or data.get("status") not in ("ready", "warning") or data.get("availability", "available") != "available":
            provider.problem = _error("provider_unavailable", _REFRESH)
        else:
            auth = _object(data.get("auth") or {})
            provider.signed_in = auth.get("status") != "unauthenticated"
            provider.summary_ready = data["status"] == "ready" and auth.get("status") == "authenticated"
            provider.project(data, now)
            if instance == driver and driver in ("codex", "claudeAgent", "antigravity"):
                provider.reset_account, provider.reset_credits = _reset_account(instance, auth, data.get("usageLimits"))
    except FileNotFoundError:
        provider.problem = _error("catalog_missing", _REFRESH)
    except OSError, HarnessError:
        provider.problem = _error("catalog_unreadable", _REFRESH)
    except ValueError, OverflowError, RecursionError:
        provider.problem = _error("catalog_invalid", _REFRESH)
    return provider


class Catalog:
    def __init__(
        self,
        *,
        home: Path | None = None,
        max_age_hours: int | None = None,
        now: datetime | None = None,
    ):
        self.now = now or clock()
        self._given = now
        self.limit = max_age_hours
        self.home = home or paths.t3_home()
        self.providers: dict[str, _Provider] = {}
        self.instances: dict[str, str | None] = {}
        self.usage_allowed: set[str] = set()
        self.settings_revision: tuple[int, ...] = ()
        self.problem: Report | None = None
        try:
            if self.home.parts[:1] == ("~",):
                self.home = Path.home().joinpath(*self.home.parts[1:])
            if not self.home.is_absolute():
                raise ValueError
            self.instances, self.usage_allowed, self.settings_revision = _settings(self.home)
        except FileNotFoundError:
            self.problem = _error("settings_missing", _SETTINGS)
        except _LegacySettings:
            self.problem = _error(
                "settings_legacy",
                "Open T3 once to migrate the old provider settings, then retry.",
            )
        except OSError, HarnessError, ValueError, OverflowError, RecursionError:
            self.problem = _error("settings_invalid", _SETTINGS)

    @cached_property
    def enabled_instances(self) -> tuple[str, ...]:
        return tuple(sorted(key for key, driver in self.instances.items() if driver))

    def current_time(self) -> datetime:
        return self._given or clock()

    def summary_current(self, names: set[str]) -> bool:
        def observed(provider: _Provider) -> Report:
            return {key: value for key, value in (provider.usage or {}).items() if key != "age_seconds"}

        fresh = Catalog(home=self.home, now=self.now)
        if not self.settings_revision or fresh.settings_revision != self.settings_revision or not names <= fresh.usage_allowed:
            return False
        for name in names:
            prior = self.providers[name]
            current = fresh._get(name)
            if (
                current.problem
                or not current.summary_ready
                or not prior.revision
                or current.revision != prior.revision
                or current.checked_at != prior.checked_at
                or current.summary_order != prior.summary_order
                or current.by_slug != prior.by_slug
                or observed(current) != observed(prior)
            ):
                return False
        return True

    def _get(self, instance: str) -> _Provider:
        if instance not in self.providers:
            driver = self.instances.get(instance)
            if driver:
                provider = _provider(
                    self.home,
                    instance,
                    driver,
                    self.limit,
                    self.current_time(),
                    lambda: self.record,
                )
            else:
                problem = self.problem
                if not problem:
                    if instance in self.instances:
                        problem = _error("provider_disabled", _SETTINGS)
                    else:
                        problem = _error("provider_unknown", _SETTINGS, self.enabled_instances)
                provider = _Provider(
                    instance,
                    self.limit,
                    lambda: self.record,
                    problem=problem,
                )
            self.providers[instance] = provider
        return self.providers[instance]

    def known_lines(self, instance: str) -> frozenset[str] | None:
        return frozenset(self._get(instance).lines) or None

    @cached_property
    def record(self) -> Record:
        from harness_core import line_versions

        return line_versions.load()

    def models(self) -> list[tuple[str, str, str]]:
        return [
            (instance, line, model.key)
            for instance in self.enabled_instances
            if not (provider := self._get(instance)).problem
            for line, models in provider.lines.items()
            for model in models
        ]

    def readers(self) -> list[Report]:
        found: list[Report] = []
        for instance in self.ready():
            provider = self._get(instance)
            lines: dict[str, list[str]] = {}
            for line in (*provider.selectors, *provider.aliases):
                if target := provider.choose(line, None)["target"]:
                    lines.setdefault(target["model"], []).append(line)
            for item in provider.by_slug.values():
                found.append(
                    {
                        "providerInstanceId": instance,
                        "model": item.slug,
                        "lines": lines.get(item.slug, []),
                        "effort": item.option or "",
                        "tiers": list(item.efforts),
                    }
                )
        return found

    def ready(self) -> list[str]:
        return [instance for instance in self.enabled_instances if not (provider := self._get(instance)).problem and provider.signed_in]

    def listed(self, instance: str, line: str) -> Listed | None:
        provider = self._get(instance)
        return None if provider.problem else provider.listed(line)

    def list_trouble(self, instance: str, line: str) -> Report | None:
        provider = self._get(instance)
        if problem := provider.problem:
            what = f"T3's list for {instance} cannot be used ({problem['code']})."
            return {"code": problem["code"], "text": f"{what} {problem['hint']}"}
        if (age := provider.age or 0) > DEFAULT_MAX_AGE_HOURS * 3600:
            what = f"T3's list for {instance} is {age // 3600} hours old."
            return {"code": "catalog_stale", "text": f"{what} {_REFRESH}"}
        if not provider.lines.get(line):
            return {
                "code": "line_not_found",
                "text": f"T3 lists no version of {line} for {instance}.",
            }
        return None

    def line_of(self, instance: str, name: str) -> str:
        return self._get(instance).line_of(name) or model_line(name)

    @cached_property
    def effort_adders(self) -> dict[str, list[str]]:
        known = {**self.instances, "antigravity": "antigravity"}
        adders = sorted(k for k, driver in known.items() if driver == "antigravity")
        return {key: [name for name in listed if name.rpartition("-")[2] in _TIERS] for key in adders if (listed := self._get(key).by_slug)}

    def usage_limits(self, instance: str) -> Report | None:
        return self._get(instance).usage

    def resolve(
        self,
        instance: str,
        line: str,
        effort: str | None = None,
    ) -> Report:
        if not valid_selector(instance, line, effort):
            return _error("selector_invalid", "Use INSTANCE/LINE and an optional effort tier.")
        provider = self._get(instance)
        result = provider.choose(line.lower(), effort)
        if not result["ok"] and not provider.problem:
            result["candidates"] = provider.selectors
        return (
            provider.metadata()
            | result
            | {
                "line": line,
                "requested_effort": effort,
                "warnings": provider.warnings + ([] if provider.problem else self.record.notes()) + result.get("warnings", []),
            }
        )

    def roster(self) -> Report:
        providers = [self._get(key).inventory() for key in self.enabled_instances]
        if not providers:
            return {"providers": providers} | (self.problem or _error("no_enabled_providers", _SETTINGS))
        notes = self.record.notes()
        return {
            "ok": all(provider["ok"] for provider in providers),
            "providers": providers,
            **({"warnings": notes} if notes else {}),
        }
