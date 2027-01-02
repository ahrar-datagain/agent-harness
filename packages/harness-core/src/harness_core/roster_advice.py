import math
import os
import re
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from importlib.resources import files
from ipaddress import ip_address
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from harness_core import catalog, paths
from harness_core.catalog import Report
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS

from . import limits_read

CRITICAL = frozenset({"hard_change", "plan_challenge", "audit"})
READING = ("review", "evaluate")
_FILE = "roster-facts.toml"
_THRESHOLDS = {
    "tight_percent",
    "exhausted_percent",
    "pace_factor",
    "max_usage_age_minutes",
}
_FACTS = {
    "plan_rule",
    "operational_caveat",
    "quota_multiplier",
    "deprecation",
    "retirement",
}


def _require(condition: object) -> None:
    if not condition:
        raise ValueError


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError
    return value


def _sequence(value: object) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError
    items = [_text(s) for s in cast(list[object], value)]
    _require(len(set(items)) == len(items))
    return items


def _dated(row: Report, today: date) -> Report:
    start, end = row["observed_at"], row["review_by"]
    if type(start) is not date or type(end) is not date or end < start or start > today:
        raise ValueError
    return {
        "observed_at": start.isoformat(),
        "review_by": end.isoformat(),
        "review_due": today > end,
    }


def _reference(row: Report, today: date, prior: bool) -> Report:
    keys = {"id", "provider", "line", "kind", "source_url", "observed_at", "review_by"}
    additions = {"metric", "score", "tested_version", "tested_effort", "tested_harness"} if prior else {"summary"}
    optional = {"direction", "pass_threshold", "tolerance"} if prior else set[str]()
    _require(row.keys() <= keys | additions | optional)
    for key in ("id", "kind", "provider", "source_url"):
        _text(row[key])
    line = _text(row["line"]) if "line" in row else ""
    _require(catalog.valid_selector(row["provider"], line or "default"))
    _require(not line or catalog.model_line(line) == line)
    url = urlsplit(_text(row["source_url"]))
    host = url.hostname or ""
    _require(
        url.scheme == "https"
        and "." in host
        and url.username is None
        and url.password is None
        and url.port in (None, 443)
        and not url.query
        and not host.endswith((".local", ".internal", ".localhost"))
    )
    try:
        addr = ip_address(host)
    except ValueError:
        _require(all(part and re.fullmatch(r"[a-z0-9-]+", part) for part in host.split(".")))
    else:
        _require(addr.is_global)
    if prior:
        _require(line and row["kind"] in KINDS)
        for key in additions - {"score"}:
            _text(row[key])
        _require(type(row["score"]) in (int, float) and math.isfinite(row["score"]))
        for key in ("pass_threshold", "tolerance"):
            if key in row and (type(row[key]) not in (int, float) or not math.isfinite(row[key]) or (key == "tolerance" and row[key] < 0)):
                row[key] = None
        if "direction" in row and row["direction"] not in ("higher", "lower"):
            row["direction"] = None
    else:
        _require(row["kind"] in _FACTS)
        _text(row["summary"])
    return row | _dated(row, today)


@dataclass
class _Policy:
    thresholds: dict[str, float] = field(default_factory=dict[str, float])
    billing: dict[str, str] = field(default_factory=dict[str, str])
    orders: dict[str, Report] = field(default_factory=dict[str, Report])
    facts: dict[str, Report] = field(default_factory=dict[str, Report])
    priors: dict[str, Report] = field(default_factory=dict[str, Report])

    def apply(self, doc: Report, today: date, source: str) -> None:
        _require(doc.keys() <= {"thresholds", "billing", "preferences", "facts", "priors"})
        for section in ("preferences", "facts", "priors"):
            _require(isinstance(doc.get(section, []), list))
        limits = doc.get("thresholds", {})
        _require(isinstance(limits, dict) and limits.keys() <= _THRESHOLDS)
        self.thresholds.update(cast(dict[str, float], limits))
        t = self.thresholds
        _require(all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in t.values()))
        _require(0 < t["tight_percent"] < t["exhausted_percent"] <= 100)
        for name, value in doc.get("billing", {}).items():
            _require(catalog.valid_selector(name, "default") and value in ("subscription_weekly", "api_per_token", "unknown"))
            self.billing[name] = value
        seen: set[str] = set()
        for row in doc.get("preferences", []):
            _require(row.keys() == {"kinds", "lines", "effort", "observed_at", "review_by"})
            lines = _sequence(row["lines"])
            effort = _text(row["effort"])
            for selector in lines:
                instance, _, line = selector.partition("/")
                _require(catalog.valid_selector(instance, line, effort) and catalog.model_line(line) == line)
            for kind in _sequence(row["kinds"]):
                _require(kind in KINDS and kind not in seen)
                seen.add(kind)
                self.orders[kind] = {
                    "lines": lines,
                    "effort": effort,
                    "source": source,
                    "owner_ruling": False,
                    **_dated(row, today),
                }
        for section, target in (("facts", self.facts), ("priors", self.priors)):
            seen.clear()
            for item in doc.get(section, []):
                checked = _reference(item, today, section == "priors")
                key = checked["id"]
                _require(key not in seen)
                seen.add(key)
                target[key] = checked


def _load(today: date, config: Path) -> _Policy:
    result = _Policy()
    try:
        result.apply(
            tomllib.loads(files(__package__).joinpath(_FILE).read_text(encoding="utf-8")),
            today,
            "lead_working_order",
        )
        _require(set(result.orders) == set(KINDS))
        try:
            info = config.lstat()
        except FileNotFoundError:
            return result
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid())
        from harness_core.skills import tree

        result.apply(tomllib.loads(tree.read(config, info).decode("utf-8")), today, "local")
    except (
        OSError,
        HarnessError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        raise HarnessError("roster_config_invalid") from None
    return result


def order(kind: str, now: float) -> Report:
    policy = _load(datetime.fromtimestamp(now, UTC).date(), paths.resolve().config / _FILE)
    return policy.orders[kind] | {"critical": kind in CRITICAL}


def _policy_versions(roster: Path) -> tuple[tuple[tuple[int, ...], bytes], ...]:
    from harness_core.skills import tree

    def version(path: Path) -> tuple[tuple[int, ...], bytes]:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return (), b""
        return tree.key(info), tree.read(path, info, digest=True)

    config = paths.resolve()
    try:
        return version(config.config / "starts.toml"), version(config.host_toml), version(roster)
    except OSError, HarnessError:
        return ()


def _state(window: Report, checked: datetime, now: datetime, thresholds: dict[str, float]) -> str:
    reset = datetime.fromisoformat(window["resetsAt"]) if "resetsAt" in window else None
    if reset and reset <= now:
        return "unknown"
    used = window["usedPercent"]
    if used >= thresholds["exhausted_percent"]:
        return "exhausted"
    if used >= thresholds["tight_percent"]:
        return "tight"
    minutes = window.get("windowDurationMins")
    if not reset or not minutes:
        return "unknown"
    elapsed = 1 - (reset - checked).total_seconds() / (minutes * 60)
    if not 0 <= elapsed <= 1:
        return "unknown"
    return "tight" if used > 100 * elapsed * thresholds["pace_factor"] else "abundant"


_STATES = ("abundant", "unknown", "tight", "exhausted")


def _weekly_scopes(suffixes: list[str]) -> Callable[[str], list[str]]:
    from harness_core.leak.ac import Automaton

    index = Automaton([suffix.encode() for suffix in suffixes])

    def matching(slug: str) -> list[str]:
        token = re.sub("[^a-z0-9]+", "_", slug)
        return list(dict.fromkeys(suffixes[i] for _, i in index.find(token.encode())))

    return matching


class _Capacity:
    def __init__(
        self,
        snapshot: catalog.Catalog,
        instance: str,
        thresholds: dict[str, float],
        state_of: Callable[[Report, datetime, datetime, dict[str, float]], str] = _state,
    ):
        self.driver = driver = snapshot.instances.get(instance) or ""
        usage = snapshot.usage_limits(instance)
        self.models = snapshot.providers[instance].by_slug
        now = snapshot.now
        self.limits: dict[str, str] = {}
        self.windows: dict[str, list[Report]] = {}
        self.weekly: Callable[[str], list[str]] | None = None
        self.unverified: set[str] = set()
        if not usage or usage.get("code") or usage["needs_access"] or usage["unavailable"]:
            return
        checked = datetime.fromisoformat(usage["checked_at"])
        if not 0 <= (now - checked).total_seconds() <= thresholds["max_usage_age_minutes"] * 60:
            return
        windows: list[Report] = usage["windows"]
        ids = {w.get("id") for w in windows}
        suffixes: dict[str, None] = {}
        for window in windows:
            key = window.get("id", "")
            if window.get("invalid_scope"):
                self.unverified.add("general")
            models: list[str] | None = window.get("modelIds")
            vendors: list[str] | None = window.get("providerIds")
            if models is None and vendors is None:
                if driver == "codex" and key == "individual" and ids.intersection({"primary", "secondary"}):
                    continue
                if driver == "claudeAgent" and key == "monthly_spend" and ids.intersection({"seven_day", "five_hour"}):
                    continue
            if models is not None:
                allowed = None if vendors is None else set(vendors)
                filters: set[str] = set()
                for name in models:
                    model = self.models.get(catalog.version_key(name))
                    if not model or name not in (model.slug, model.key):
                        continue
                    if allowed is None or allowed.intersection(self._vendors(model.key)):
                        filters.add("model:" + model.key)
            elif vendors is not None:
                filters = {"provider:" + vendor for vendor in vendors}
            elif driver == "antigravity" and key.startswith(("gemini-", "3p-")):
                filters = {"scope:" + key.split("-")[0]}
            else:
                filters = {"general"}
            scope = ""
            if driver == "claudeAgent" and key.startswith("seven_day_"):
                suffix = key.removeprefix("seven_day_")
                valid = re.fullmatch("[a-z0-9]+(?:_[a-z0-9]+)*", suffix)
                if window["kind"] != "weekly" or not valid:
                    self.unverified.update(filters)
                if valid:
                    suffixes[suffix] = None
                    scope = "scope:" + suffix + ":"
                elif models is None and vendors is None:
                    continue
            state = state_of(window, checked, now, thresholds)
            for item in filters:
                self._add(scope + item, state, window)
        if suffixes:
            self.weekly = _weekly_scopes(list(suffixes))

    def _add(self, key: str, state: str, window: Report) -> None:
        self.windows.setdefault(key, []).append(window)
        self.limits[key] = max(state, self.limits.get(key, state), key=_STATES.index)

    def _vendors(self, key: str) -> tuple[str, str]:
        model = self.models.get(key)
        return (model.slug if model else key).partition("/")[0], key.partition("/")[0]

    def _filters(self, slug: str) -> list[str]:
        return ["general", "model:" + slug, *("provider:" + vendor for vendor in self._vendors(slug))]

    def _verified(self, slug: str, windows: list[Report]) -> bool:
        if not self.unverified.isdisjoint(self._filters(slug)):
            return False
        seen: set[str] = set()
        weekly = specific = False
        for window in windows:
            key = window.get("id")
            kind = window["kind"]
            if not key or key in seen or window.get("missing_kind") or not window.get("resetsAt"):
                return False
            seen.add(key)
            scoped = "modelIds" in window or "providerIds" in window
            if self.driver == "codex" and key in ("primary", "secondary"):
                if kind not in ("weekly", "session"):
                    return False
                weekly |= kind == "weekly"
            elif self.driver == "claudeAgent" and key == "seven_day":
                if kind != "weekly":
                    return False
                weekly = True
            elif self.driver == "claudeAgent" and key == "five_hour":
                if kind != "session":
                    return False
            elif self.driver == "claudeAgent" and key.startswith("seven_day_"):
                specific = True
            elif not scoped:
                return False
            specific |= kind == "weekly" and "modelIds" in window
        return weekly and ("fable" not in slug or specific)

    def _keys(self, slug: str) -> list[str]:
        slug = catalog.version_key(slug)
        keys = self._filters(slug)
        if self.weekly:
            keys += [f"scope:{suffix}:{key}" for suffix in self.weekly(slug) for key in keys]
        elif self.driver == "antigravity":
            if slug.startswith("gemini-"):
                keys.append("scope:gemini")
            elif slug.startswith(("claude-", "gpt-")):
                keys.append("scope:3p")
        return list(dict.fromkeys(keys))

    def for_model(self, slug: str) -> str:
        return max(
            (self.limits[k] for k in self._keys(slug) if k in self.limits),
            key=_STATES.index,
            default="unknown",
        )

    def resolved(self, slug: str, *, verify: bool) -> tuple[list[list[float]], bool]:
        windows = list({id(window): window for key in self._keys(slug) for window in self.windows.get(key, ())}.values())
        values = [
            [
                window["usedPercent"],
                datetime.fromisoformat(window["resetsAt"]).timestamp() if window.get("resetsAt") else 0.0,
            ]
            for window in windows
        ]
        return values, verify and self._verified(catalog.version_key(slug), windows)

    def windows_for(self, slug: str) -> list[list[float]]:
        return self.resolved(slug, verify=False)[0]


def measured(snapshot: catalog.Catalog, instance: str) -> _Capacity:
    return _Capacity(
        snapshot,
        instance,
        {"max_usage_age_minutes": limits_read.OLD_S / 60},
        lambda _w, _checked, _now, _thresholds: "unknown",
    )


def available(usage: list[list[float]], checked: float, now: float, age: float) -> float | None:
    if not usage or not checked or not 0 <= now - checked <= age:
        return None
    if any(not 0 <= used <= 100 or (reset and reset <= now) for used, reset in usage):
        return None
    return max(used for used, _ in usage)


def reading(snapshot: catalog.Catalog, instance: str, model: str, since: float = 0) -> float | None:
    status = limits_read.local(snapshot)
    checked = status["read"].get(instance, 0.0)
    if checked <= since:
        return None
    return available(
        status["capacity"].get(instance, {}).get(catalog.version_key(model), []),
        checked,
        snapshot.now.timestamp(),
        limits_read.OLD_S,
    )


def has_room(snapshot: catalog.Catalog, instance: str, model: str, below: float, since: float) -> bool:
    used = reading(snapshot, instance, model, since)
    return used is not None and used < below


def fallback(provider: str, unconfirmed: bool) -> str:
    if unconfirmed:
        return f"Current availability for {provider} could not be confirmed. Giving priority to a provider with a current reading."
    return f"No eligible {provider} model was confirmed for this task."


def _samples(counts: dict[str, int]) -> Report:
    def sample(key: str, denominator: str) -> dict[str, int] | None:
        size = counts[denominator]
        return {"count": counts[key], "sample_size": size} if size else None

    return {
        "operations": {
            "rate_limit": sample("rate_limit", "runs"),
            "content_filter": sample("content_filter", "runs"),
            "transport": sample("transport", "runs"),
            "switched": sample("switched", "switch_total"),
        }
    }


type _Scores = dict[tuple[str, str, str, str], tuple[str, float, float | None, float]]


def _passing(entry: Report) -> _Scores:
    if entry["matched_via"] in ("chosen", "trial") or entry["applied_effort"] != entry["requested_effort"]:
        return {}
    scores: _Scores = {}
    for prior in entry["priors"]:
        if prior["stale"]:
            continue
        score = prior["score"]
        direction = prior.get("direction")
        threshold = prior.get("pass_threshold")
        tolerance = prior.get("tolerance")
        if score <= 0 or threshold is None or direction not in ("higher", "lower") or ("tolerance" in prior and tolerance is None):
            return {}
        if (direction == "higher" and score < threshold) or (direction == "lower" and score > threshold):
            return {}
        key = prior["source_url"], prior["metric"], prior["tested_harness"], prior["observed_at"]
        result = direction, threshold, tolerance, score
        if scores.setdefault(key, result) != result:
            return {}
    return scores


def _equal(first: _Scores, other: _Scores) -> bool:
    if not first or first.keys() != other.keys():
        return False
    for key, a in first.items():
        b = other[key]
        if a[:3] != b[:3] or abs(Decimal(str(a[3])) - Decimal(str(b[3]))) > Decimal(str(a[2] or 0)):
            return False
    return True


def placement_targets(snapshot: catalog.Catalog) -> dict[str, list[Report]]:
    from harness_core import goes_on

    advice = Advice(snapshot)
    policy = advice.policy
    reserved = goes_on.reserved_for_readers()
    targets: dict[str, list[Report]] = {"review": [], "writer": []}
    for kind, entries in targets.items():
        order = policy.orders[kind]
        for selector in order["lines"]:
            instance, _, line = selector.partition("/")
            if kind == "writer" and instance in reserved:
                continue
            result = snapshot.resolve(instance, line, order["effort"])
            if not result["ok"]:
                continue
            target = result["target"]
            if kind == "review" or advice.available(instance, result):
                entries.append(target)
    named: list[Report] = []
    lines = dict.fromkeys((i, line) for i, line, _ in snapshot.models() if i not in reserved)
    for instance, line in lines:
        result = snapshot.resolve(instance, line)
        if result["ok"] and advice.available(instance, result):
            named.append(
                {
                    **result["target"],
                    "effort": result["effort_option"] or "",
                    "tiers": result["efforts"],
                }
            )
    targets["named"] = named
    targets["readers"] = snapshot.readers()
    return targets


class Advice:
    def __init__(self, snapshot: catalog.Catalog, *, config: Path | None = None):
        self.catalog = snapshot
        self.config = config or paths.resolve().config / _FILE
        self.policy = _load(snapshot.now.date(), self.config)
        self.limits: dict[str, _Capacity] = {}
        self.facts: dict[tuple[str, str], list[Report]] = {}
        self.priors: dict[tuple[str, str, str], list[Report]] = {}
        for fact in self.policy.facts.values():
            self.facts.setdefault((fact["provider"], fact.get("line", "")), []).append(fact)
        for prior in self.policy.priors.values():
            self.priors.setdefault((prior["provider"], prior["line"], prior["kind"]), []).append(prior)

    def _capacity(self, instance: str) -> _Capacity:
        if instance not in self.limits:
            self.limits[instance] = _Capacity(self.catalog, instance, self.policy.thresholds)
        return self.limits[instance]

    def _level(self, instance: str, model: str = "") -> str:
        capacity = self._capacity(instance)
        level = capacity.for_model(model) if model else capacity.limits.get("general", "unknown")
        if level != "exhausted" and not limits_read.local(self.catalog)["read"].get(instance):
            return "unknown"
        return level

    def _instance(self, instance: str) -> Report:
        return {
            "billing_model": self.policy.billing.get(instance, "unknown"),
            "facts": self.facts.get((instance, ""), []),
            "capacity": self._level(instance),
        }

    def _usage(self, entries: list[Report], local: limits_read.LocalUsage, limit: float = 100) -> dict[str, bool]:
        snapshot, pending = local.checked(self.catalog)
        fits: dict[str, bool] = {}
        if snapshot.reason in ("unsupported", "missing"):
            return fits
        now = self.catalog.current_time().timestamp()
        horizon = self.policy.thresholds["max_usage_age_minutes"] * 60
        threshold = min(limit, self.policy.thresholds["exhausted_percent"])
        for entry in entries:
            target = entry.get("target")
            if not target or (instance := target["providerInstanceId"]) not in self.catalog.usage_allowed:
                continue
            reading = snapshot.targets.get((instance, catalog.version_key(target["model"])))
            if not reading or not reading.windows:
                if reading or snapshot.reason != "current":
                    entry["local_usage"] = {"status": reading.reason if reading else snapshot.reason}
                continue
            elapsed = now - reading.observed_at
            if not 0 <= elapsed < horizon or now >= reading.valid_until:
                entry["local_usage"] = {"status": "stale"}
                continue
            pace = reading.pace_pct_hour
            entry["local_usage"] = {
                "status": reading.reason,
                "windows": [{"used_pct": used, "reset_at": datetime.fromtimestamp(reset, UTC).isoformat()} for used, reset in reading.windows],
                "pace_pct_hour": pace,
                "pending": pending,
            }
            if pending == 0 and pace is not None and entry.get("eligible"):
                used = max(used for used, _ in reading.windows)
                fits[entry["selector"]] = used + pace * (elapsed + horizon) / 3600 < threshold
        return fits

    def inventory(self) -> Report:
        roster = self.catalog.roster()
        limits_read.local(self.catalog, reread=True)
        local = limits_read.for_advice(self.catalog)
        by_provider: dict[str, list[Report]] = {}
        for fact in self.policy.facts.values():
            by_provider.setdefault(fact["provider"], []).append(fact)
        for provider in roster["providers"]:
            instance = provider["providerInstanceId"]
            provider.update(self._instance(instance))
            provider["facts"] = by_provider.get(instance, [])
            for line in provider["lines"]:
                if line.get("target"):
                    line["capacity"] = self._level(instance, line["target"]["model"])
        self._usage([line for provider in roster["providers"] for line in provider["lines"]], local)
        return roster

    def available(self, instance: str, result: Report) -> bool:
        model = catalog.version_key(result["target"]["model"])
        capacity = self._capacity(instance)
        used = available(
            capacity.windows_for(model),
            limits_read.local(self.catalog)["read"].get(instance, 0.0),
            self.catalog.now.timestamp(),
            limits_read.OLD_S,
        )
        return (
            instance in self.catalog.ready()
            and result["age_seconds"] <= catalog.DEFAULT_MAX_AGE_HOURS * 3600
            and used is not None
            and used < self.policy.thresholds["exhausted_percent"]
        )

    def advise(self, kind: str) -> Report:
        return self._advise(kind, active=True)

    def _advise(self, kind: str, *, active: bool) -> Report:
        from harness_core import goes_on, places, selection, start_provider

        order: Report = self.policy.orders[kind].copy()
        now = self.catalog.now.timestamp()
        wish = start_provider.read(paths.resolve(), now)
        warnings = [wish.warning] if wish.warning else []
        reviewing = kind in READING
        limit = places.READER_LIMIT if reviewing else places.FULL
        provider = wish.at(Path.cwd()) if wish.required or not reviewing else ""
        status = limits_read.local(self.catalog, reread=True)
        local = limits_read.for_advice(self.catalog) if active else None
        if wish.required:
            lines = [s for s in order["lines"] if s.startswith(provider + "/")]
            if not lines and order["source"] == "lead_working_order":
                lines = [s for s in self.policy.orders["writer"]["lines"] if s.startswith(provider + "/")]
            order.update(lines=lines, owner_ruling=True, source="starts.toml")
            status = {"providers": self.catalog.ready(), **status}
        ready: set[str] = set()
        unconfirmed = False
        reserved: tuple[str, ...] = ()
        if provider and not reviewing:
            reserved = goes_on.reserved_for_readers()
        try:
            evidence = selection.stops()
        except HarnessError as exc:
            evidence = None
            if exc.code == "selection_sync_pending":
                warnings.append("Local evidence unavailable (sync pending). Run harness roster sync.")
            else:
                warnings.append(f"Local evidence unavailable ({exc.code}). Check the local store and retry.")
        else:
            if evidence is None:
                warnings.append("Local evidence unavailable (no store). Run harness roster sync.")
        try:
            last_sync = selection.last_sync()
        except HarnessError:
            last_sync = None
        if last_sync:
            hours, minutes = divmod(last_sync["age_seconds"] // 60, 60)
            if last_sync["error"]:
                warnings.append(f"The last sync failed ({last_sync['error']}). Local evidence is {hours}h {minutes}m old.")
            elif hours >= catalog.DEFAULT_MAX_AGE_HOURS:
                warnings.append(f"Local evidence is {hours}h {minutes}m old. Run harness roster sync.")
        candidates: list[Report] = []
        alternative_lines: dict[str, tuple[str, ...]] = {}
        enabled_instances: tuple[str, ...] = ()
        recommended = None
        target = None
        for selector in order["lines"]:
            instance, _, line = selector.partition("/")
            result = self.catalog.resolve(instance, line, order["effort"])
            entry: Report = {
                "selector": selector,
                **self._instance(instance),
                **result,
                "eligible": False,
                "local_evidence": None,
                "priors": [],
            }
            candidates.append(entry)
            if not result["ok"]:
                entry["reason"] = result["code"]
                choices = entry.pop("candidates")
                if result["code"] == "provider_unknown":
                    enabled_instances = () if wish.required else choices
                elif choices:
                    alternative_lines[instance] = choices
                continue
            slug = result["target"]["model"]
            actual_line = catalog.model_line(slug)
            if evidence and (counts := evidence.get((instance, actual_line))):
                entry["local_evidence"] = _samples(counts)
            entry["capacity"] = self._level(instance, slug)
            entry["facts"] = entry["facts"] + self.facts.get((instance, actual_line), [])
            for prior in self.priors.get((instance, actual_line, kind), []):
                flags: list[str] = []
                if prior["review_due"]:
                    flags.append("review_due")
                if prior["tested_version"] != slug:
                    flags.append("untested_version")
                if prior["tested_effort"] != result["applied_effort"]:
                    flags.append("effort_mismatch")
                entry["priors"].append(prior | {"stale": flags})
            if instance in reserved:
                entry["reason"] = "reserved_for_readers"
                continue
            if entry["capacity"] == "exhausted":
                entry["reason"] = "exhausted"
                continue
            if wish.required:
                if (
                    self.catalog.instances.get(instance) != provider
                    or not self.available(instance, result)
                    or places.account(status, instance, slug, now, limit)
                ):
                    entry["reason"] = "unavailable"
                    continue
            elif provider and self.available(instance, result):
                ready.add(selector)
            elif instance == provider and instance in self.catalog.ready() and reading(self.catalog, instance, catalog.version_key(slug)) is None:
                unconfirmed = True
            entry["eligible"] = True
            entry["reason"] = "eligible"
        if ready:

            def rank(entry: Report) -> tuple[bool, bool]:
                return entry["selector"] not in ready, entry["providerInstanceId"] != provider

            candidates.sort(key=rank)
            order["lines"] = [e["selector"] for e in candidates]
            if candidates[0]["providerInstanceId"] == provider:
                order.update(owner_ruling=True, source="starts.toml")
        eligible = [entry for entry in candidates if entry["eligible"]]
        peers: list[Report] = []
        if (
            len(eligible) > 1
            and local is not None
            and local.pending == 0
            and not provider
            and not wish.warning
            and order["source"] == "lead_working_order"
            and not order["review_due"]
            and not self.catalog.record.broken
            and (scores := _passing(eligible[0]))
        ):
            protected = () if reviewing else goes_on.reserved_for_readers()
            available_here = {"providers": self.catalog.ready(), **status}
            peers = [
                other
                for other in eligible[1:]
                if other["providerInstanceId"] not in protected
                and _equal(scores, _passing(other))
                and not places.account(available_here, other["providerInstanceId"], other["target"]["model"], now, limit)
            ]
        fits = self._usage(candidates, local, limit) if local else {}
        if eligible:
            pick = eligible[0]
            if fits.get(pick["selector"]) is False:
                pick = next((other for other in peers if fits.get(other["selector"])), pick)
            if pick is not eligible[0] and local:
                versions = _policy_versions(self.config)
                decision = self.catalog.current_time()
                if (
                    not versions
                    or start_provider.read(paths.resolve(), decision.timestamp()) != wish
                    or (not reviewing and pick["providerInstanceId"] in goes_on.reserved_for_readers())
                    or _load(decision.date(), self.config) != self.policy
                    or not self._usage([pick], local, limit).get(pick["selector"])
                    or _policy_versions(self.config) != versions
                ):
                    fresh = catalog.Catalog(home=self.catalog.home, max_age_hours=self.catalog.limit, now=self.catalog.current_time())
                    return Advice(fresh, config=self.config)._advise(kind, active=False)
            recommended = pick["selector"]
            target = pick["target"]
            pick["reason"] = "first_eligible" if pick is eligible[0] else "local_headroom"
        if provider and target and target["providerInstanceId"] != provider:
            warnings.append(fallback(provider, unconfirmed) if ready else f"No current reading confirms the recommended alternative to {provider}.")
        if order["review_due"]:
            warnings.append("Preference order is due for review.")
        if reviewing:
            warnings.append("Use harness consult with the files to apply the project’s review policy.")
        if target is None:
            warnings.append(
                f"Wait for an eligible {provider} model." if wish.required else "No eligible line. Inspect the candidates and refresh the provider data."
            )
        return {
            "ok": target is not None,
            "kind": kind,
            "preference": order,
            "candidates": candidates,
            "alternative_lines": alternative_lines,
            "enabled_instances": enabled_instances,
            "recommended": recommended,
            "target": target,
            "warnings": warnings,
            "independence_verified": False,
            "local_evidence": "available" if evidence is not None else "not available",
            "last_sync": last_sync,
            "evidence_windows_days": {"operations": selection.STOP_DAYS},
        }
