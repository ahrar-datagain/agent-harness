import hashlib
import json
import math
import os
import re
import stat
import sys
import tomllib
from collections.abc import Callable, Collection, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from importlib.resources import files
from ipaddress import ip_address
from itertools import combinations
from pathlib import Path
from typing import NamedTuple, cast
from urllib.parse import urlsplit

from harness_core import catalog, host, paths
from harness_core.catalog import Report
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS, task_text

from . import limits_read

CRITICAL = frozenset({"hard_change", "plan_challenge", "audit"})
READING = ("review", "evaluate")
_FILE = "roster-facts.toml"
_THRESHOLDS = {
    "tight_percent",
    "exhausted_percent",
    "pace_factor",
    "max_usage_age_minutes",
    "min_runs",
    "min_failures",
    "failure_gap_points",
}
_FACTS = {
    "plan_rule",
    "operational_caveat",
    "quota_multiplier",
    "deprecation",
    "retirement",
}


class _Invalid(ValueError):
    pass


def _require(condition: object, key: str) -> None:
    if not condition:
        raise _Invalid(key)


def _text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise _Invalid(key)
    return value


def _sequence(value: object, key: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise _Invalid(key)
    items = [_text(s, key) for s in cast(list[object], value)]
    _require(len(set(items)) == len(items), key)
    return items


def _dated(row: Report, today: date) -> Report:
    start, end = row["observed_at"], row["review_by"]
    _require(type(start) is date and start <= today, "observed_at")
    _require(type(end) is date and end >= start, "review_by")
    return {
        "observed_at": start.isoformat(),
        "review_by": end.isoformat(),
        "review_due": today > end,
    }


_GROUP = ("suite", "population", "unit", "metric", "observed_at", "tested_effort")


def _tables(value: object, key: str) -> list[Report]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in cast(list[object], value)):
        raise _Invalid(key)
    return cast(list[Report], value)


def _benchmark(group: Report) -> Iterator[Report]:
    fields = {"id", "kind", "source_url", "observed_at", "review_by", "suite", "population", "unit", "metric", "direction", "tolerance", "results"}
    if wrong := group.keys() ^ fields:
        raise _Invalid(f"benchmarks.{min(wrong)}")
    shared = {k: v for k, v in group.items() if k != "results"}
    results = _tables(group["results"], "benchmarks.results")
    _require(results, "benchmarks.results")
    for row in results:
        if extra := row.keys() - {"provider", "version", "listed_as", "effort", "runner", "score"}:
            raise _Invalid(f"results.{min(extra)}")
        provider, version, effort = (_text(row[k], k) for k in ("provider", "version", "effort"))
        _require(catalog.valid_selector(provider, version, effort), "benchmarks.results")
        yield shared | {
            "id": f"{_text(group['id'], 'id')}/{provider}/{version}/{effort}",
            "line": catalog.model_line(version),
            "provider": provider,
            "tested_version": version,
            "listed_as": _text(row.get("listed_as", version), "listed_as"),
            "tested_effort": effort,
            "tested_harness": _text(row["runner"], "runner"),
            "score": row["score"],
        }


def _reference(row: Report, today: date, prior: bool) -> Report:
    keys = {"id", "provider", "line", "kind", "source_url", "observed_at", "review_by"}
    additions = {"metric", "score", "tested_version", "tested_effort", "tested_harness"} if prior else {"summary"}
    optional = {"direction", "pass_threshold", "tolerance", "listed_as", *_GROUP} if prior else set[str]()
    if extra := row.keys() - keys - additions - optional:
        raise _Invalid(min(extra))
    for key in ("id", "kind", "provider"):
        _text(row[key], key)
    line = _text(row["line"], "line") if "line" in row else ""
    _require(catalog.valid_selector(row["provider"], line or "default"), "provider")
    _require(not line or catalog.model_line(line) == line, "line")
    try:
        url = urlsplit(_text(row["source_url"], "source_url"))
        port = url.port
    except ValueError:
        raise _Invalid("source_url") from None
    host = url.hostname or ""
    _require(
        url.scheme == "https"
        and "." in host
        and url.username is None
        and url.password is None
        and port in (None, 443)
        and not url.query
        and not host.endswith((".local", ".internal", ".localhost")),
        "source_url",
    )
    try:
        addr = ip_address(host)
    except ValueError:
        _require(all(part and re.fullmatch(r"[a-z0-9-]+", part) for part in host.split(".")), "source_url")
    else:
        _require(addr.is_global, "source_url")
    if prior:
        _require(line and row["kind"] in KINDS, "kind" if line else "line")
        for key in additions - {"score"}:
            _text(row[key], key)
        _require(type(row["score"]) in (int, float) and math.isfinite(row["score"]), "score")
        for key in ("tolerance", "pass_threshold"):
            if key in row and (type(row[key]) not in (int, float) or not math.isfinite(row[key])):
                row[key] = None
        if row.get("direction") not in (None, "higher", "lower"):
            row["direction"] = None
        if "listed_as" in row:
            _text(row["listed_as"], "listed_as")
        if "suite" in row:
            for key in ("suite", "population", "unit"):
                _text(row[key], key)
            _require(row["direction"] in ("higher", "lower"), "direction")
            _require(row["tolerance"] is not None and row["tolerance"] >= 0, "tolerance")
            _require(catalog.model_line(row["tested_version"]) == line, "tested_version")
    else:
        _require(row["kind"] in _FACTS, "kind")
        _text(row["summary"], "summary")
    return row | _dated(row, today)


@dataclass
class _Policy:
    thresholds: dict[str, float] = field(default_factory=dict[str, float])
    billing: dict[str, str] = field(default_factory=dict[str, str])
    orders: dict[str, Report] = field(default_factory=dict[str, Report])
    facts: dict[str, Report] = field(default_factory=dict[str, Report])
    priors: dict[str, Report] = field(default_factory=dict[str, Report])
    prefer_proven: dict[str, bool] = field(default_factory=dict[str, bool])

    def apply(self, doc: Report, today: date, source: str) -> None:
        if extra := doc.keys() - {"thresholds", "billing", "preferences", "facts", "priors", "benchmarks", "prefer_proven"}:
            raise _Invalid(min(extra))
        for section in ("preferences", "facts", "priors", "benchmarks"):
            _tables(doc.get(section, []), section)
        for section in ("thresholds", "prefer_proven", "billing"):
            _require(isinstance(doc.get(section, {}), dict), section)
        for kind, preferred in doc.get("prefer_proven", {}).items():
            _require(kind in KINDS and type(preferred) is bool, f"prefer_proven.{kind}")
            self.prefer_proven[kind] = preferred
        limits = doc.get("thresholds", {})
        for name, value in limits.items():
            _require(name in _THRESHOLDS and type(value) in (float, int) and 0 < value <= sys.float_info.max, f"thresholds.{name}")
            self.thresholds[name] = value
        t = self.thresholds
        _require(t["exhausted_percent"] <= 100, "thresholds.exhausted_percent")
        _require(t["tight_percent"] < t["exhausted_percent"], "thresholds.tight_percent" if "tight_percent" in limits else "thresholds.exhausted_percent")
        _require(type(t["min_runs"]) is int, "thresholds.min_runs")
        _require(type(t["min_failures"]) is int, "thresholds.min_failures")
        _require(t["failure_gap_points"] <= 100, "thresholds.failure_gap_points")
        for name, value in doc.get("billing", {}).items():
            _require(catalog.valid_selector(name, "default") and value in ("subscription_weekly", "api_per_token", "unknown"), f"billing.{name}")
            self.billing[name] = value
        seen: set[str] = set()
        for row in doc.get("preferences", []):
            if wrong := row.keys() ^ {"kinds", "lines", "effort", "observed_at", "review_by"}:
                raise _Invalid(f"preferences.{min(wrong)}")
            lines = _sequence(row["lines"], "preferences.lines")
            effort = _text(row["effort"], "preferences.effort")
            for selector in lines:
                instance, _, line = selector.partition("/")
                _require(catalog.valid_selector(instance, line, effort) and catalog.model_line(line) == line, "preferences.lines")
            for kind in _sequence(row["kinds"], "preferences.kinds"):
                _require(kind in KINDS and kind not in seen, "preferences.kinds")
                seen.add(kind)
                self.orders[kind] = {
                    "lines": lines,
                    "effort": effort,
                    "source": source,
                    "owner_ruling": False,
                    **_dated(row, today),
                }
        priors = [*doc.get("priors", []), *(p for group in doc.get("benchmarks", []) for p in _benchmark(group))]
        for items, target in ((doc.get("facts", []), self.facts), (priors, self.priors)):
            seen.clear()
            for item in items:
                checked = _reference(item, today, target is self.priors)
                key = checked["id"]
                _require(key not in seen, "id")
                seen.add(key)
                target[key] = checked
        definitions: dict[tuple[str, ...], tuple[str, float]] = {}
        tested: set[tuple[str, ...]] = set()
        for prior in self.priors.values():
            if "suite" not in prior or prior["review_due"]:
                continue
            group = (prior["kind"], *(prior[k] for k in _GROUP))
            rule = prior["direction"], prior["tolerance"]
            previous = definitions.setdefault(group, rule)
            _require(previous == rule, "direction" if previous[0] != rule[0] else "tolerance")
            version = (*group, prior["provider"], prior["tested_version"])
            _require(version not in tested, "tested_version")
            tested.add(version)

    def order(self, kind: str) -> Report:
        priors = [self.priors[k] for k in sorted(self.priors) if self.priors[k]["kind"] == kind]
        overdue = {
            f"The {row['suite']} benchmark from {row['observed_at']} was due for review on {row['review_by']} and no longer counts."
            for row in priors
            if row["review_due"] and "suite" in row
        }
        return self.orders[kind] | {
            "kind": kind,
            "critical": kind in CRITICAL,
            "prefer_proven": self.prefer_proven.get(kind, False),
            "thresholds": self.thresholds,
            "priors": priors,
            "benchmark_warnings": sorted(overdue),
        }


def _load(today: date, config: Path) -> _Policy:
    result = _Policy()
    reason = "invalid"
    try:
        result.apply(
            tomllib.loads(files(__package__).joinpath(_FILE).read_text(encoding="utf-8")),
            today,
            _FILE,
        )
        _require(set(result.orders) == set(KINDS), "preferences.kinds")
        try:
            info = config.lstat()
        except FileNotFoundError:
            return result
        if not stat.S_ISREG(info.st_mode):
            reason = "not_a_plain_file"
            raise ValueError
        if info.st_uid != os.geteuid():
            reason = "wrong_owner"
            raise ValueError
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
    ) as exc:
        key = ""
        if isinstance(exc, (_Invalid, KeyError)):
            key = str(exc.args[0])
        elif isinstance(exc, tomllib.TOMLDecodeError):
            key = f"line.{exc.lineno}"
        elif isinstance(exc, (OSError, HarnessError, UnicodeDecodeError)):
            reason = "not_readable"
        raise HarnessError("roster_config_invalid", detail={"file": _FILE, "key": key or "file", "reason": reason}) from None
    return result


def config_reason(exc: HarnessError) -> str:
    return host.setting_error(_FILE, exc.detail.get("key"), exc.detail.get("reason"))


def validate(config: paths.HarnessPaths, now: float) -> None:
    _load(datetime.fromtimestamp(now, UTC).date(), config.config / _FILE)


def order(kind: str, now: float) -> Report:
    policy = _load(datetime.fromtimestamp(now, UTC).date(), paths.resolve().config / _FILE)
    return policy.order(kind)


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
    return "ahead of pace" if used > 100 * elapsed * thresholds["pace_factor"] else "abundant"


_STATES = ("abundant", "unknown", "ahead of pace", "tight", "exhausted")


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


class Choice(NamedTuple):
    instance: str
    version: str
    effort: str
    local: bool


def _breaks(more: Report, less: Report, limits: Report) -> bool:
    if min(more.get("runs", 0), less.get("runs", 0)) < limits["min_runs"] or more["failures"] < limits["min_failures"]:
        return False
    gap = more["failures"] * less["runs"] - less["failures"] * more["runs"]
    return 100 * gap >= Decimal(str(limits["failure_gap_points"])) * more["runs"] * less["runs"]


def _value(row: Report) -> Decimal:
    score = Decimal(str(row["score"]))
    return score if row["direction"] == "higher" else -score


type _Scores = dict[tuple[str, ...], Report]


def _scores(order: Report) -> dict[tuple[str, str, str], _Scores]:
    groups: dict[tuple[str, ...], list[Report]] = {}
    for prior in order["priors"]:
        if "suite" in prior and not prior["review_due"] and prior["kind"] == order["kind"] and prior["tested_effort"] == order["effort"]:
            groups.setdefault(tuple(prior[k] for k in _GROUP), []).append(prior)
    scores: dict[tuple[str, str, str], _Scores] = {}
    for group, rows in groups.items():
        best = max(map(_value, rows))
        for row in rows:
            key = row["provider"], row["tested_version"], row["tested_effort"]
            proven = best - _value(row) <= Decimal(str(row["tolerance"]))
            scores.setdefault(key, {})[group] = row | {"proven": proven}
    return scores


def _leads(left: _Scores, right: _Scores, prefer_proven: bool) -> str:
    if not right and not prefer_proven:
        return ""
    for key in sorted(left):
        row = left[key]
        best = not right and row["proven"]
        better = key in right and _value(row) - _value(right[key]) > Decimal(str(row["tolerance"]))
        if best or better:
            return f"{row['suite']} {row['score']} {row['unit']} in {row['tested_harness']} on {row['observed_at']} (review by {row['review_by']})"
    return ""


def _tiers(before: dict[Choice, set[Choice]]) -> Iterator[set[Choice]]:
    ancestors: dict[Choice, set[Choice]] = {}
    for choice, parents in before.items():
        seen: set[Choice] = set()
        todo = list(parents)
        while todo:
            parent = todo.pop()
            if parent not in seen:
                seen.add(parent)
                todo.extend(before[parent] - seen)
        ancestors[choice] = seen
    pending = {c: {p for p in parents if c not in ancestors[p]} for c, parents in ancestors.items()}
    while pending:
        ready = {c for c, parents in pending.items() if not parents}
        assert ready
        yield ready
        pending = {c: parents - ready for c, parents in pending.items() if c not in ready}


def _draw(order: Report, choice: Choice) -> tuple[str, str]:
    if not order["task"]:
        return "", ""
    provider = [order["project"], order["ticket"], order["task"], choice.instance]
    model = [*provider, choice.version]
    return hashlib.sha256(json.dumps(provider).encode()).hexdigest(), hashlib.sha256(json.dumps(model).encode()).hexdigest()


def ranking(order: Report, choices: Collection[Choice], now: float) -> dict[Choice, Report]:
    from harness_core import selection

    candidates = sorted(set(choices))
    samples = selection.technical(now) if any(c.local for c in candidates) else {}
    scores = _scores(order)
    limits = order["thresholds"]
    technical = {c: samples.get((c.instance, catalog.version_key(c.version)), {}) if c.local else {} for c in candidates}
    measured = {c: scores.get(c[:3], {}) for c in candidates}
    before = {c: set[Choice]() for c in candidates}
    reasons = {c: set[str]() for c in candidates}
    known = [c for c in candidates if measured[c] or technical[c].get("runs", 0) >= limits["min_runs"]]
    unrated = set(candidates).difference(known)
    if order["prefer_proven"] and unrated:
        for c in known:
            if why := _leads(measured[c], {}, True):
                reasons[c].add(why)
                for other in unrated:
                    before[other].add(c)
    for a, b in combinations(known, 2):
        for left, right in ((a, b), (b, a)):
            good, bad = technical[left], technical[right]
            if _breaks(bad, good, limits):
                before[right].add(left)
                reasons[left].add(
                    f"local failures {good['failures']}/{good['runs']} vs {bad['failures']}/{bad['runs']} for {right.version} "
                    f"({good['since']} to {good['through']})"
                )
                break
        else:
            for left, right in ((a, b), (b, a)):
                if why := _leads(measured[left], measured[right], order["prefer_proven"]):
                    before[right].add(left)
                    reasons[left].add(why)
    result: dict[Choice, Report] = {}
    for level, tier in enumerate(_tiers(before)):
        tied = len({c[:3] for c in tier}) > 1
        for c in tier:
            why = sorted(reasons[c])
            if tied:
                why.append("equal on the evidence, chosen by the task title" if order["task"] else "tie")
            result[c] = {
                "level": level,
                "draw": _draw(order, c),
                "reason": ". ".join(why) or ("only eligible model" if level == 0 else "next eligible model"),
                "technical": technical[c] or None,
                "benchmarks": list(measured[c].values()),
            }
    return result


def placement_targets(snapshot: catalog.Catalog, *, advice: Advice | None = None) -> dict[str, list[Report]]:
    from harness_core import goes_on

    advice = advice or Advice(snapshot)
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

    def _usage(self, entries: list[Report], local: limits_read.LocalUsage) -> None:
        snapshot, pending = local.checked(self.catalog)
        if snapshot.reason in ("unsupported", "missing"):
            return
        now = self.catalog.current_time().timestamp()
        horizon = self.policy.thresholds["max_usage_age_minutes"] * 60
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

    def advise(self, kind: str, *, task: str = "", ticket: str = "") -> Report:
        from harness_core import goes_on, neighbours, own_changes, places, selection, start_provider

        order = self.policy.order(kind)
        now = self.catalog.now.timestamp()
        task = task_text(task)
        wish = start_provider.for_call(start_provider.read(paths.resolve(), now), {"title": task})
        warnings = [wish.warning] if wish.warning else []
        warnings.extend(order["benchmark_warnings"])
        reviewing = kind in READING
        limit = places.READER_LIMIT if reviewing else places.FULL
        project: list[str] = []
        if task or wish.repos:
            try:
                project = sorted({own_changes.identity(repo) for repo, _ in own_changes.around(Path.cwd())})
            except HarnessError, OSError:
                warnings.append("Project identity unavailable. The tie uses only the ticket and task.")
        provider = wish.provider if wish.covers(project) and (wish.required or not reviewing) else ""
        order.update(project=project, ticket=task_text(ticket), task=task)
        status = {"providers": self.catalog.ready(), **limits_read.local(self.catalog, reread=True)}
        with suppress(*neighbours.broken()):
            status["limits"] = goes_on.limits()
        owner_target: Report = {}
        if provider and not reviewing:
            status["fresh"] = placement_targets(self.catalog, advice=self)
            owner_target = places.writer(status, provider, now, required=wish.required)
            order.update(self.policy.orders["writer"])
            order.update(owner_ruling=True, source="starts.toml")
        if wish.required:
            lines = [s for s in order["lines"] if s.startswith(provider + "/")]
            if reviewing and not lines and order["source"] == _FILE:
                lines = [s for s in self.policy.orders["writer"]["lines"] if s.startswith(provider + "/")]
            order.update(lines=lines, owner_ruling=True, source="starts.toml")
        unconfirmed = False
        reserved = () if reviewing else goes_on.reserved_for_readers()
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
        choices: dict[Choice, Report] = {}
        candidates: list[Report] = []
        alternative_lines: dict[str, tuple[str, ...]] = {}
        enabled_instances: tuple[str, ...] = ()
        recommended = None
        target = None
        for selector in sorted(order["lines"]):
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
                alternatives = entry.pop("candidates")
                if result["code"] == "provider_unknown":
                    enabled_instances = () if wish.required else alternatives
                elif alternatives:
                    alternative_lines[instance] = alternatives
                continue
            slug = result["target"]["model"]
            actual_line = catalog.model_line(slug)
            if evidence and (counts := evidence.get((instance, actual_line))):
                entry["local_evidence"] = _samples(counts)
            entry["capacity"] = self._level(instance, slug)
            entry["facts"] = entry["facts"] + self.facts.get((instance, actual_line), [])
            for prior in self.priors.get((instance, actual_line, kind), []):
                flags: list[str] = []
                if "suite" not in prior:
                    flags.append("incomplete benchmark group")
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
            if not owner_target and result["applied_effort"] != order["effort"]:
                entry["reason"] = "effort_unsupported"
                continue
            if wish.required and self.catalog.instances.get(instance) != provider:
                entry["reason"] = "unavailable"
                continue
            if problem := places.account(status, instance, slug, now, limit):
                entry["reason"] = problem
                if instance == provider and instance in status["providers"] and reading(self.catalog, instance, slug) is None:
                    unconfirmed = True
                continue
            if not self.available(instance, result):
                entry["reason"] = "unavailable"
                continue
            entry["eligible"] = True
            entry["reason"] = "eligible"
            choices[Choice(instance, slug, result["applied_effort"], True)] = entry
        self._usage(candidates, limits_read.for_advice(self.catalog))
        ranked = {} if provider and not reviewing else ranking(order, choices.keys(), now)
        for choice, evidence_for_choice in ranked.items():
            entry = choices[choice]
            amount = places.used(status, choice.instance, choice.version, now)
            entry["ranking"] = evidence_for_choice
            entry["near_limit"] = not order["critical"] and amount is not None and amount >= places.TIGHT

        def priority(entry: Report) -> tuple[bool, int]:
            return entry.get("near_limit", False), entry["ranking"]["level"]

        ordered = sorted((choices[c] for c in ranked), key=lambda e: (priority(e), e["ranking"]["draw"], e["selector"]))
        tied: list[str] = []
        if owner_target:
            ordered = [entry for entry in choices.values() if entry["target"] == owner_target]
            if ordered:
                pick = ordered[0]
                recommended = pick["selector"]
                target = pick["target"]
                pick["reason"] = (
                    "The owner chose this provider. This is its first usable writer."
                    if target["providerInstanceId"] == provider
                    else "First usable writer after the preferred provider was unavailable."
                )
        elif ordered:
            pick = ordered[0]
            tied = [e["selector"] for e in ordered if priority(e) == priority(pick)]
            if task or len(tied) == 1:
                recommended = pick["selector"]
                target = pick["target"]
                pick["reason"] = pick["ranking"]["reason"]
                if any(e["near_limit"] and not pick["near_limit"] for e in ordered):
                    pick["reason"] = "room before nearly full accounts. " + pick["reason"]
            else:
                warnings.append("Tie. Give --task the title used for work place to choose between these models.")
            candidates = ordered + [e for e in candidates if "ranking" not in e]
        if provider and target and target["providerInstanceId"] != provider:
            warnings.append(fallback(provider, unconfirmed))
        if order["review_due"]:
            warnings.append("The eligible model list is due for review.")
        if reviewing:
            warnings.append("Use harness consult with the files to apply the project’s review policy.")
        if not ordered:
            warnings.append(
                f"Wait for an eligible {provider} model." if wish.required else "No eligible line. Inspect the candidates and refresh the provider data."
            )
        return {
            "ok": bool(ordered),
            "tied": tied if len(tied) > 1 else [],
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
