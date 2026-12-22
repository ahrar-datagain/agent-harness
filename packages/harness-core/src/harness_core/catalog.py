"""Resolve model lines only from T3's per-instance, machine-level snapshots.

One Catalog belongs to one command. Never retain T3 settings or cache payloads
in the projected catalog, diagnostics, receipts or telemetry.
"""

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Final

from harness_core import files
from harness_core.errors import HarnessError
from harness_core.files import JSON

DEFAULT_MAX_AGE_HOURS: Final = 24
# T3's unconfigured default instances. Other instances come from providerInstances.
_IMPLICIT: Final = ("codex", "claudeAgent")
_INSTANCE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
_TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+-]*")
# Model or namespace/model. The longest observed token was 28 characters.
_MAX_IDENTIFIER = 96
_MAX_TOKEN = 64
_MAX_NAMESPACES = 1
_VERSION = re.compile(r"([kv]?)([0-9]+(?:\.[0-9]+)*)")
_SNAPSHOT = re.compile(r"-([0-9]{8}|(?:[0-9]{4}-)?[0-9]{2}-[0-9]{2})$")
EFFORT_IDS: Final = frozenset(
    {"effort", "reasoningEffort", "thought_level", "reasoning_effort"}
)
_TIERS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_REFRESH = "In T3, open Settings → Providers and select Refresh provider status."
_CHOOSE = "Choose a listed selector or check the provider in T3 if none are available."
_SETTINGS = "Check T3CODE_HOME and the provider settings in T3."
type Report = dict[str, Any]


def _identifier(value: str) -> bool:
    if len(value) > _MAX_IDENTIFIER or value.count("/") > _MAX_NAMESPACES:
        return False
    return all(
        len(part) <= _MAX_TOKEN and _TOKEN.fullmatch(part) for part in value.split("/")
    )


def valid_selector(instance: str, line: str, effort: str | None = None) -> bool:
    return (
        bool(_INSTANCE.fullmatch(instance))
        and _identifier(line)
        and (effort is None or bool(_TOKEN.fullmatch(effort)))
    )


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
        # A yearless MM-DD after a variant and an earlier version is a snapshot.
        # Bare major-minor pairs such as 10-12 are still ordinary versions.
        parts = base.split("-")
        if _VERSION.fullmatch(parts[-1]) or not any(
            _VERSION.fullmatch(p) for p in parts
        ):
            return leaf, ""
    try:
        date.fromisoformat(digits if len(digits) == 8 else "2000" + digits)
    except ValueError:
        return leaf, ""
    return base, digits


def _line(slug: str) -> tuple[str, tuple[int, ...], str]:
    """Only compare one contiguous numeric run. Preserve namespaces and variants."""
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
            # Independent numbers can encode different axes. Keep the opaque slug.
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


def model_line(slug: str) -> str:
    """Group an observed model ID by line without looking up today's catalog."""
    return _line(slug)[0]


def credited(
    asked: str, last: str | None, answered: Sequence[str] | None = None
) -> tuple[str | None, str | None]:
    """Name the model as T3 lists it, and the line a finished run counts for.

    asked is the configured model, last the one that gave the final reply, and
    answered every model that replied. The line is None unless one model did
    the whole run, because evidence about two models is evidence about neither.
    """
    if last is None:
        return None, None

    def listed(name: str) -> str:
        # Antigravity appends the effort. T3 also lists models whose own name
        # ends in one, so only the name that was asked for settles which it is.
        base, _, tier = name.lower().rpartition("-")
        return asked if tier in _TIERS and base == asked.lower() else name

    last = listed(last)
    wanted, *models = (
        _line(name)[:2] for name in (asked, last, *map(listed, answered or ()))
    )
    line = models[0][0]
    if models[0] == wanted:
        certain = True
    elif line.rpartition("-")[2] in _TIERS:
        # An effort, or part of another model's name. Nothing here can tell.
        certain = False
    else:
        # Without a list, an earlier model stays unseen. A name with no version
        # in it, such as "default", never promised a particular model.
        certain = bool(answered) or not any(c.isdigit() for c in asked)
    return last, line if certain and len(set(models)) == 1 else None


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
        efforts = tuple(
            _token(_object(c).get("id")) for c in _array(descriptor.get("options"))
        )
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
        if (
            isinstance(percent, bool)
            or not isinstance(percent, (int, float))
            or not 0 <= percent <= 100
        ):
            raise ValueError
        window: Report = {"usedPercent": percent}
        # Never pass free-form labels, links, messages or credential metadata through.
        kind = row.get("kind")
        window["kind"] = kind if kind in ("weekly", "monthly", "session") else "other"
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
            if row.get(scope) is not None:
                identifiers = _array(row[scope])
                if not all(
                    isinstance(item, str) and _identifier(item) for item in identifiers
                ):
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
        "needs_access": usage.get("needsUsageAccess") is not None
        and _flag(usage, "needsUsageAccess"),
        "zero_spend_cap": usage.get("zeroSpendCap") is not None
        and _flag(usage, "zeroSpendCap"),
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
    tier = requested.lower()
    if tier not in _TIERS:
        # Native modes may control orchestration or inject a prompt. Never rank them.
        return requested if requested in model.efforts else None
    shared = {e.lower(): e for e in model.efforts if e.lower() in _TIERS}
    if tier in shared:
        return shared[tier]
    if not shared:
        return None
    highest = max(shared, key=_TIERS.index)
    return shared[highest] if _TIERS.index(tier) > _TIERS.index(highest) else None


@dataclass
class _Provider:
    instance: str
    limit: int | None
    age: int | None = None
    checked_at: str | None = None
    problem: Report | None = None
    warnings: list[str] = field(default_factory=list[str])
    usage: Report | None = None
    lines: dict[str, list[_Model]] = field(default_factory=dict[str, list[_Model]])
    aliases: dict[str, list[_Model]] = field(default_factory=dict[str, list[_Model]])
    version_aliases: dict[str, list[_Model]] = field(
        default_factory=dict[str, list[_Model]]
    )
    defaults: list[_Model] = field(default_factory=list[_Model])
    by_slug: dict[str, _Model] = field(default_factory=dict[str, _Model])

    def project(self, obj: dict[str, JSON], now: datetime) -> None:
        checked = _timestamp(obj.get("checkedAt"))
        self.checked_at = checked.isoformat()
        elapsed = (now - checked).total_seconds()
        self.age = int(elapsed)
        models = [_model(row) for row in _array(obj.get("models"))]
        self.by_slug = {m.slug.lower(): m for m in models}
        if len(self.by_slug) != len(models):
            raise ValueError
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
            self.warnings.append(
                f"{self.instance} catalog is stale ({self.age // 3600}h "
                f"{self.age // 60 % 60}m old). {_REFRESH}"
            )
        try:
            self.usage = _usage(obj.get("usageLimits"), now)
        except ValueError, OverflowError:
            self.usage = {"code": "usage_invalid", "hint": "Check usage data in T3."}

    def metadata(self) -> Report:
        return {
            "providerInstanceId": self.instance,
            "age_seconds": self.age,
            "checked_at": self.checked_at,
            "max_age_hours": self.limit
            if self.limit is not None
            else DEFAULT_MAX_AGE_HOURS,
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
        if len(current) > 1 and (
            all(m.version for m in current) or not any(m.version for m in current)
        ):
            best = max(m.version for m in current)
            peers = [m for m in current if m.version == best]
            rolling = [m for m in peers if not m.stamp]
            if rolling:
                return rolling, "version"
            # Compare full dates only within a release. MM-DD alone cannot order years.
            if all(len(m.stamp) == 8 for m in peers):
                latest = max(m.stamp for m in peers)
                peers = [m for m in peers if m.stamp == latest]
            return peers, "snapshot"
        return current, "line"

    @cached_property
    def selectors(self) -> tuple[str, ...]:
        """Only offer canonical lines with an unambiguous current target."""
        names = {m.line for m in self.by_slug.values() if not m.legacy}
        return tuple(
            sorted(
                name for name in names | {"default"} if len(self._matches(name)[0]) == 1
            )
        )

    def choose(self, line: str, effort: str | None) -> Report:
        if self.problem:
            return self.problem
        exact = self.by_slug.get(line)
        version_aliases = self.version_aliases.get(line, [])
        if exact is None and len(version_aliases) == 1:
            exact = version_aliases[0]
        if exact and (exact.version or exact.stamp or version_aliases):
            members, _ = self._matches(exact.line)
            current = (
                members[0].slug
                if len(members) == 1 and members[0].line == exact.line
                else None
            )
            kind = "a legacy version" if exact.legacy else "a version"
            hint = f"{line} is {kind} of {exact.line}. "
            hint += (
                f"Use {self.instance}/{exact.line} for the current model {current}."
                if current
                else "This line has no unique current model. " + _CHOOSE
            )
            return _error("version_id_not_line", hint) | {
                "model_line": exact.line,
                "legacy": exact.legacy,
                "current_model": current,
            }
        matches, method = self._matches(line)
        if len(version_aliases) > 1:
            matches = version_aliases
        group = self.lines.get(line, [])
        if not matches:
            if line == "default":
                return _error("default_missing", _CHOOSE)
            return _error("line_legacy" if group else "line_not_found", _CHOOSE)
        if len(matches) > 1:
            return _error("line_ambiguous", _CHOOSE) | {
                "conflicting_models": sorted(m.slug for m in matches)
            }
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
        if effort is not None:
            applied = _apply_effort(model, effort)
            if applied is None:
                return details | _error(
                    "effort_unsupported",
                    "Choose an offered effort or omit --effort.",
                )
            target["options"] = {model.option: applied}
            if applied.lower() != effort.lower():
                warnings.append(
                    f"Requested effort {effort} lowered to {applied}, the highest offered."
                )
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
                # The reserved selector only follows a provider's explicit flag.
                if all(m.legacy for m in members):
                    rows.append(
                        {"line": line, "status": "retired", "ok": True, "target": None}
                    )
                elif line == "default" and not any(
                    m.default and not m.legacy for m in members
                ):
                    rows.append(
                        {"line": line, "status": "reserved", "ok": True, "target": None}
                    )
                else:
                    rows.append({"line": line, **self.choose(line, None)})
        usage = self.usage
        if usage and "windows" in usage:
            # Scope and duration are inputs to advice, not display metadata.
            usage = usage | {
                "windows": [
                    {
                        k: v
                        for k, v in window.items()
                        if k in {"kind", "id", "usedPercent", "resetsAt"}
                    }
                    for window in usage["windows"]
                ]
            }
        return (
            self.metadata()
            | {
                "lines": rows,
                "usage": usage,
                "warnings": self.warnings,
                "ok": all(row["ok"] for row in rows)
                and not (self.usage and "code" in self.usage),
            }
            | (self.problem or {})
        )


def _read(path: Path) -> dict[str, JSON]:
    value = files.read_state(path, default=False)
    if value is False:
        raise FileNotFoundError
    return _object(value)


class _LegacySettings(ValueError):
    """Only T3 can migrate the previous per-driver provider table."""


def _settings(home: Path) -> dict[str, str | None]:
    raw = _read(home / "userdata/settings.json")
    # T3 migrates legacy per-driver settings using private provider history.
    # Applying implicit defaults here could resurrect an explicitly disabled driver.
    if _object(raw.get("providers", {})):
        raise _LegacySettings
    instances: dict[str, str | None] = {key: key for key in _IMPLICIT}
    for key, entry in _object(raw.get("providerInstances", {})).items():
        if not _INSTANCE.fullmatch(key):
            raise ValueError
        instance = _object(entry)
        driver = _token(instance.get("driver"))
        config = _object(instance.get("config", {}))
        enabled = _flag(instance, "enabled", True) and _flag(config, "enabled", True)
        instances[key] = driver if enabled else None
    return instances


def _provider(
    home: Path, instance: str, driver: str, limit: int | None, now: datetime
) -> _Provider:
    provider = _Provider(instance, limit)
    try:
        data = _read(home / "caches" / f"{instance}.json")
        if data.get("instanceId") != instance or data.get("driver") != driver:
            provider.problem = _error("catalog_mismatch", _REFRESH)
        elif not _flag(data, "enabled") or data.get("status") == "disabled":
            provider.problem = _error("provider_disabled", _SETTINGS)
        elif (
            not _flag(data, "installed")
            or data.get("status") not in ("ready", "warning")
            or data.get("availability", "available") != "available"
        ):
            provider.problem = _error("provider_unavailable", _REFRESH)
        else:
            provider.project(data, now)
    except FileNotFoundError:
        provider.problem = _error("catalog_missing", _REFRESH)
    except OSError, HarnessError:
        provider.problem = _error("catalog_unreadable", _REFRESH)
    except ValueError, OverflowError, RecursionError:
        provider.problem = _error("catalog_invalid", _REFRESH)
    return provider


class Catalog:
    """Load settings once and only read the distinct instances needed for this operation."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        max_age_hours: int | None = None,
        now: datetime | None = None,
    ):
        self.now = now or datetime.now(UTC)
        self.limit = max_age_hours
        self.home = home or Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
        self.providers: dict[str, _Provider] = {}
        self.instances: dict[str, str | None] = {}
        self.problem: Report | None = None
        try:
            if self.home.parts[:1] == ("~",):
                self.home = Path.home().joinpath(*self.home.parts[1:])
            if not self.home.is_absolute():
                raise ValueError
            self.instances = _settings(self.home)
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

    def _get(self, instance: str) -> _Provider:
        if instance not in self.providers:
            driver = self.instances.get(instance)
            if driver:
                provider = _provider(self.home, instance, driver, self.limit, self.now)
            else:
                problem = self.problem
                if not problem:
                    if instance in self.instances:
                        problem = _error("provider_disabled", _SETTINGS)
                    else:
                        problem = _error(
                            "provider_unknown", _SETTINGS, self.enabled_instances
                        )
                provider = _Provider(
                    instance,
                    self.limit,
                    problem=problem,
                )
            self.providers[instance] = provider
        return self.providers[instance]

    def known_lines(self, instance: str) -> frozenset[str] | None:
        """Every line T3 lists here, retired ones included. None without a readable list."""
        return frozenset(self._get(instance).lines) or None

    def usage_limits(self, instance: str) -> Report | None:
        """Return the projected windows for this same command's snapshot."""
        return self._get(instance).usage

    def resolve(self, instance: str, line: str, effort: str | None = None) -> Report:
        if not valid_selector(instance, line, effort):
            return _error(
                "selector_invalid", "Use INSTANCE/LINE and an optional effort tier."
            )
        provider = self._get(instance)
        result = provider.choose(line.lower(), effort)
        # Share the immutable, sorted choices across failed lookups in this snapshot.
        if not result["ok"] and not provider.problem:
            result["candidates"] = provider.selectors
        return (
            provider.metadata()
            | result
            | {
                "line": line,
                "requested_effort": effort,
                "warnings": provider.warnings + result.get("warnings", []),
            }
        )

    def roster(self) -> Report:
        providers = [self._get(key).inventory() for key in self.enabled_instances]
        if not providers:
            return {"providers": providers} | (
                self.problem or _error("no_enabled_providers", _SETTINGS)
            )
        return {
            "ok": all(provider["ok"] for provider in providers),
            "providers": providers,
        }
