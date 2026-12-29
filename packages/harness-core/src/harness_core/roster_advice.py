"""Read-only, ordered advice using the same snapshot as roster resolution."""

import math
import os
import re
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from importlib.resources import files
from ipaddress import ip_address
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from harness_core import catalog, paths
from harness_core.catalog import Report
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS, TRIAL_KINDS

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
    additions = (
        {"metric", "score", "tested_version", "tested_effort", "tested_harness"}
        if prior
        else {"summary"}
    )
    _require(row.keys() <= keys | additions)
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
        _require(
            all(part and re.fullmatch(r"[a-z0-9-]+", part) for part in host.split("."))
        )
    else:
        _require(addr.is_global)
    if prior:
        _require(line and row["kind"] in KINDS)
        for key in additions - {"score"}:
            _text(row[key])
        _require(type(row["score"]) in (int, float) and math.isfinite(row["score"]))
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
    trial: frozenset[str] = frozenset()
    trial_hours: int = 0

    def apply(self, doc: Report, today: date, source: str) -> None:
        _require(
            doc.keys()
            <= {"thresholds", "billing", "preferences", "facts", "priors", "trial"}
        )
        if "trial" in doc:
            trial = doc["trial"]
            _require(trial and trial.keys() <= {"kinds", "hours"})
            if "kinds" in trial:
                self.trial = frozenset(_sequence(trial["kinds"]))
                _require(self.trial <= TRIAL_KINDS)
            if "hours" in trial:
                self.trial_hours = trial["hours"]
                _require(type(self.trial_hours) is int and 1 <= self.trial_hours <= 720)
        for section in ("preferences", "facts", "priors"):
            _require(isinstance(doc.get(section, []), list))
        limits = doc.get("thresholds", {})
        _require(isinstance(limits, dict) and limits.keys() <= _THRESHOLDS)
        self.thresholds.update(cast(dict[str, float], limits))
        t = self.thresholds
        _require(
            all(
                type(v) in (float, int) and math.isfinite(v) and v > 0
                for v in t.values()
            )
        )
        _require(0 < t["tight_percent"] < t["exhausted_percent"] <= 100)
        for name, value in doc.get("billing", {}).items():
            _require(
                catalog.valid_selector(name, "default")
                and value in ("subscription_weekly", "api_per_token", "unknown")
            )
            self.billing[name] = value
        seen: set[str] = set()
        for row in doc.get("preferences", []):
            _require(
                row.keys() == {"kinds", "lines", "effort", "observed_at", "review_by"}
            )
            lines = _sequence(row["lines"])
            effort = _text(row["effort"])
            for selector in lines:
                instance, _, line = selector.partition("/")
                _require(
                    catalog.valid_selector(instance, line, effort)
                    and catalog.model_line(line) == line
                )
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
    """The other module comes in only here: it takes as long as everything else at the start of a session together."""
    result = _Policy()
    try:
        result.apply(
            tomllib.loads(
                files(__package__).joinpath(_FILE).read_text(encoding="utf-8")
            ),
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

        result.apply(
            tomllib.loads(tree.read(config, info).decode("utf-8")), today, "local"
        )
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


def _state(
    window: Report, checked: datetime, now: datetime, thresholds: dict[str, float]
) -> str:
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


# A missing clock cannot erase an applicable known limit.
_STATES = ("abundant", "unknown", "tight", "exhausted")


class _Capacity:
    """Index general, per-family and per-model constraints once per instance."""

    def __init__(
        self,
        driver: str,
        usage: Report | None,
        now: datetime,
        thresholds: dict[str, float],
        state_of: Callable[
            [Report, datetime, datetime, dict[str, float]], str
        ] = _state,
    ):
        self.driver = driver
        self.limits: dict[str, str] = {}
        self.windows: dict[str, list[Report]] = {}
        if (
            not usage
            or usage.get("code")
            or usage["needs_access"]
            or usage["unavailable"]
        ):
            return
        checked = datetime.fromisoformat(usage["checked_at"])
        if (
            not 0
            <= (now - checked).total_seconds()
            <= thresholds["max_usage_age_minutes"] * 60
        ):
            return
        windows: list[Report] = usage["windows"]
        ids = {w.get("id") for w in windows}
        for window in windows:
            key = window.get("id", "")
            if (
                driver == "codex"
                and key == "individual"
                and ids.intersection({"primary", "secondary"})
            ):
                continue
            if (
                driver == "claudeAgent"
                and key == "monthly_spend"
                and ids.intersection({"seven_day", "five_hour"})
            ):
                continue
            state = state_of(window, checked, now, thresholds)
            models: list[str] | None = window.get("modelIds")
            vendors: list[str] | None = window.get("providerIds")
            if models is not None:
                allowed = None if vendors is None else set(vendors)
                for model in models:
                    if allowed is None or model.partition("/")[0] in allowed:
                        self._add("model:" + model, state, window)
            elif vendors is not None:
                for vendor in vendors:
                    self._add("provider:" + vendor, state, window)
            elif driver == "claudeAgent" and key.startswith("seven_day_"):
                self._add("scope:" + key.removeprefix("seven_day_"), state, window)
            elif driver == "antigravity" and key.startswith(("gemini-", "3p-")):
                self._add("scope:" + key.split("-")[0], state, window)
            else:
                self._add("general", state, window)

    def _add(self, key: str, state: str, window: Report) -> None:
        self.windows.setdefault(key, []).append(window)
        self.limits[key] = max(state, self.limits.get(key, state), key=_STATES.index)

    def _keys(self, slug: str) -> list[str]:
        keys = ["general", "model:" + slug, "provider:" + slug.partition("/")[0]]
        if self.driver == "claudeAgent":
            tokens = re.split("[^a-z0-9]+", slug.lower())
            keys.extend("scope:" + token for token in tokens)
            keys.append("scope:" + "_".join(tokens))
        elif self.driver == "antigravity":
            if slug.startswith("gemini-"):
                keys.append("scope:gemini")
            elif slug.startswith(("claude-", "gpt-")):
                keys.append("scope:3p")
        return keys

    def for_model(self, slug: str) -> str:
        return max(
            (self.limits[k] for k in self._keys(slug) if k in self.limits),
            key=_STATES.index,
            default="unknown",
        )

    def windows_for(self, slug: str) -> list[list[float]]:
        """Only the windows that count for this model, including each separate reset."""
        return [
            [
                window["usedPercent"],
                datetime.fromisoformat(window["resetsAt"]).timestamp()
                if window.get("resetsAt")
                else 0.0,
            ]
            for key in self._keys(slug)
            for window in self.windows.get(key, ())
        ]


def measured(snapshot: catalog.Catalog, instance: str) -> _Capacity:
    from harness_core import limits_read

    return _Capacity(
        snapshot.instances.get(instance) or "",
        snapshot.usage_limits(instance),
        snapshot.now,
        {"max_usage_age_minutes": limits_read.OLD_S / 60},
        lambda _w, _checked, _now, _thresholds: "unknown",
    )


def available(
    usage: list[list[float]], checked: float, now: float, age: float
) -> float | None:
    """A reading belongs to its window. A missing, stale or expired one is not headroom."""
    if not usage or not checked or not 0 <= now - checked <= age:
        return None
    if any(not 0 <= used <= 100 or (reset and reset <= now) for used, reset in usage):
        return None
    return max(used for used, _ in usage)


def reading(
    snapshot: catalog.Catalog, instance: str, model: str, since: float = 0
) -> float | None:
    from harness_core import limits_read

    checked = limits_read.read_at(snapshot, instance)
    if checked <= since or not any(
        i == instance and slug == model for i, _, slug in snapshot.models()
    ):
        return None
    return available(
        measured(snapshot, instance).windows_for(model),
        checked,
        snapshot.now.timestamp(),
        limits_read.OLD_S,
    )


def has_room(
    snapshot: catalog.Catalog, instance: str, model: str, below: float, since: float
) -> bool:
    used = reading(snapshot, instance, model, since)
    return used is not None and used < below


def fallback(provider: str, unconfirmed: bool) -> str:
    if unconfirmed:
        return f"Current availability for {provider} could not be confirmed. Giving priority to a provider with a current reading."
    return f"{provider} is unavailable for new work here."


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


def placement_targets(snapshot: catalog.Catalog) -> dict[str, list[Report]]:
    """Targets resolved by the receiving machine, including its effort options and reserved providers."""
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
            result = snapshot.resolve(
                instance, line, order["effort"], trial=kind in policy.trial
            )
            if not result["ok"]:
                continue
            target = result["target"]
            if kind == "review" or advice.available(instance, result):
                entries.append(target)
    named: list[Report] = []
    lines = dict.fromkeys(
        (i, line) for i, line, _ in snapshot.models() if i not in reserved
    )
    for instance, line in lines:
        result = snapshot.resolve(instance, line, trial="writer" in policy.trial)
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
    """One read-only decision. Local evidence remains unavailable without the run store."""

    def __init__(self, snapshot: catalog.Catalog, *, config: Path | None = None):
        self.catalog = snapshot
        self.policy = _load(
            snapshot.now.date(), config or paths.resolve().config / _FILE
        )
        self.limits: dict[str, _Capacity] = {}
        self.facts: dict[tuple[str, str], list[Report]] = {}
        self.priors: dict[tuple[str, str, str], list[Report]] = {}
        for fact in self.policy.facts.values():
            self.facts.setdefault((fact["provider"], fact.get("line", "")), []).append(
                fact
            )
        for prior in self.policy.priors.values():
            self.priors.setdefault(
                (prior["provider"], prior["line"], prior["kind"]), []
            ).append(prior)

    def _capacity(self, instance: str) -> _Capacity:
        if instance not in self.limits:
            self.limits[instance] = _Capacity(
                self.catalog.instances.get(instance) or "",
                self.catalog.usage_limits(instance),
                self.catalog.now,
                self.policy.thresholds,
            )
        return self.limits[instance]

    def _instance(self, instance: str) -> Report:
        return {
            "billing_model": self.policy.billing.get(instance, "unknown"),
            "facts": self.facts.get((instance, ""), []),
            "capacity": self._capacity(instance).limits.get("general", "unknown"),
        }

    def inventory(self) -> Report:
        """What is said of a model that goes stays visible after its line is gone."""
        roster = self.catalog.roster()
        by_provider: dict[str, list[Report]] = {}
        for fact in self.policy.facts.values():
            by_provider.setdefault(fact["provider"], []).append(fact)
        for provider in roster["providers"]:
            instance = provider["providerInstanceId"]
            provider.update(self._instance(instance))
            provider["facts"] = by_provider.get(instance, [])
            for line in provider["lines"]:
                if line.get("target"):
                    line["capacity"] = self._capacity(instance).for_model(
                        line["target"]["model"]
                    )
        return roster

    def available(self, instance: str, result: Report) -> bool:
        from harness_core import limits_read

        model = catalog.version_key(result["target"]["model"])
        capacity = self._capacity(instance)
        used = available(
            capacity.windows_for(model),
            limits_read.read_at(self.catalog, instance),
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
        from harness_core import selection, start_provider

        order: Report = self.policy.orders[kind].copy()
        wish = start_provider.read(paths.resolve(), self.catalog.now.timestamp())
        warnings = [wish.warning] if wish.warning else []
        provider = "" if kind in ("review", "evaluate") else wish.at(Path.cwd())
        ready: set[str] = set()
        unconfirmed = False
        reserved: tuple[str, ...] = ()
        if provider:
            from harness_core import goes_on

            reserved = goes_on.reserved_for_readers()
        try:
            evidence = selection.stops()
        except HarnessError as exc:
            evidence = None
            if exc.code == "selection_sync_pending":
                warnings.append(
                    "Local evidence unavailable (sync pending). Run harness roster sync."
                )
            else:
                warnings.append(
                    f"Local evidence unavailable ({exc.code}). Check the local store and retry."
                )
        else:
            if evidence is None:
                warnings.append(
                    "Local evidence unavailable (no store). Run harness roster sync."
                )
        try:
            last_sync = selection.last_sync()
        except HarnessError:
            last_sync = None
        if last_sync:
            hours, minutes = divmod(last_sync["age_seconds"] // 60, 60)
            if last_sync["error"]:
                warnings.append(
                    f"The last sync failed ({last_sync['error']}). Local evidence is {hours}h {minutes}m old."
                )
            elif hours >= catalog.DEFAULT_MAX_AGE_HOURS:
                warnings.append(
                    f"Local evidence is {hours}h {minutes}m old. Run harness roster sync."
                )
        candidates: list[Report] = []
        alternative_lines: dict[str, tuple[str, ...]] = {}
        enabled_instances: tuple[str, ...] = ()
        recommended = None
        target = None
        for selector in order["lines"]:
            instance, _, line = selector.partition("/")
            result = self.catalog.resolve(
                instance, line, order["effort"], trial=kind in self.policy.trial
            )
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
                    enabled_instances = choices
                elif choices:
                    alternative_lines[instance] = choices
                continue
            slug = result["target"]["model"]
            actual_line = catalog.model_line(slug)
            if evidence and (counts := evidence.get((instance, actual_line))):
                entry["local_evidence"] = _samples(counts)
            entry["capacity"] = self._capacity(instance).for_model(slug)
            entry["facts"] = entry["facts"] + self.facts.get(
                (instance, actual_line), []
            )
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
            if provider and self.available(instance, result):
                ready.add(selector)
            elif (
                instance == provider
                and instance in self.catalog.ready()
                and reading(self.catalog, instance, catalog.version_key(slug)) is None
            ):
                unconfirmed = True
            entry["eligible"] = entry["capacity"] != "exhausted"
            entry["reason"] = "eligible" if entry["eligible"] else "exhausted"
        if ready:

            def rank(entry: Report) -> tuple[bool, bool]:
                return entry["selector"] not in ready, entry[
                    "providerInstanceId"
                ] != provider

            candidates.sort(key=rank)
            order["lines"] = [e["selector"] for e in candidates]
            if candidates[0]["providerInstanceId"] == provider:
                order.update(owner_ruling=True, source="starts.toml")
            else:
                warnings.append(fallback(provider, unconfirmed))
        for entry in candidates:
            if entry["eligible"]:
                recommended = entry["selector"]
                target = entry["target"]
                entry["reason"] = "first_eligible"
                break
        if order["review_due"]:
            warnings.append("Preference order is due for review.")
        if kind in {"review", "evaluate"}:
            warnings.append(
                "Use harness consult with the files to apply the project’s review policy."
            )
        if target is None:
            warnings.append(
                "No eligible line. Inspect the candidates and refresh the provider data."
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
