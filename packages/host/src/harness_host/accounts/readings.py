"""Usage readings as data: one record per account per check, and the bounded history the planner reads.

A reading never holds a sign-in, a token or an email the policy does not name. Every source maps the tools' own names
to the policy's labels in memory and returns records keyed by label.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum

from harness_host.accounts._jsonish import arr, num, obj, text

# How many readings per account the planner keeps: enough for use rates and for "no reading on two checks in a row",
# and one hour of history at the 5-minute check. The account list bounds the rest.
HISTORY = 12


class Status(StrEnum):
    OK = "ok"
    NO_READING = "no_reading"
    AUTH_BROKEN = "auth_broken"
    RATE_LIMITED = "rate_limited"
    UNKNOWN_OUTCOME = "unknown_outcome"
    # The account in use cannot be read now, usually because nothing has run and its access token has expired (Claude
    # Code renews it only on its next request). Not broken and not "no reading": its last known windows stay true.
    IN_USE_UNREADABLE = "in_use_unreadable"


# Causes of `no_reading` that say we did not ask, or could not ask, rather than that the account failed. They never
# count toward "no reading on two checks in a row".
NOT_ASKED = frozenset(
    {
        "no_source",
        "no_source_configured",
        "usage_source_unreachable",
        "usage_key_missing",
        "usage_key_unsafe",
        "usage_key_rejected",
        "usage_command_failed",
        "usage_command_timed_out",
        "usage_document_shape",
        "usage_document_not_json",
        "usage_document_too_large",
        "source_failed",
        "check_budget",
        "t3_cache_missing",
        "t3_cache_shape",
        "unknown_to_tools",
        "in_use_uncertain",
    }
)


# Only documented metadata values can enter a log, including last_ok on restart.
# An unknown model scope must stay non-null so it never consumes general room.
REDACTED = "<redacted>"
_SCOPES = frozenset({"model", "seven_day_model", "five_hour_model"})
_CAUSES = NOT_ASKED | {
    "cache_empty",
    "nothing_cached",
    "no_in_use_reading",
    "t3_no_windows",
    "t3_usage_stale",
    "sign_in_dead",
    "sign_in_refused",
    "sign_in_conflict",
    "token_expired",
    "invalid_grant",
    "usage_401",
    "usage_auth",
    "usage_other",
    "refresh_outcome_unknown",
    "rate_limited_429",
    "upstream_502",
    "upstream_no_answer",
    "hub_404",
    "hub_500",
    "hub_busy",
    "hub_blocked",
    "hub_cooldown",
}


def safe_scope(value: object) -> str | None:
    return (
        value
        if value is None or (isinstance(value, str) and value in _SCOPES)
        else REDACTED
    )


def safe_cause(value: object) -> str | None:
    return (
        value
        if value is None or (isinstance(value, str) and value in _CAUSES)
        else REDACTED
    )


@dataclass(frozen=True, slots=True)
class Window:
    """One usage window. `kind` is "five_hour", "weekly" or "other"; `scope` names a model-scoped limit, which is
    logged but not planned on."""

    kind: str
    used_pct: float
    resets_at: float | None = None
    scope: str | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "used_pct": self.used_pct,
            "resets_at": self.resets_at,
            "scope": self.scope,
        }

    @staticmethod
    def from_json(value: object) -> Window | None:
        o = obj(value)
        if o is None:
            return None
        kind, used = text(o.get("kind")), num(o.get("used_pct"))
        if kind is None or used is None:
            return None
        return Window(kind, used, num(o.get("resets_at")), safe_scope(o.get("scope")))


@dataclass(frozen=True, slots=True)
class Reading:
    provider: str
    account: str
    status: Status
    observed_at: float
    source: str
    windows: tuple[Window, ...] = ()
    blocked: bool = False
    cause: str | None = None
    detail: str | None = None
    retry_after_s: float | None = None
    asked: bool = True  # False: the source did not ask (nothing cached, a token it will not refresh, a failed source)

    @property
    def counts_as_failure(self) -> bool:
        """A `no_reading` that says the account was asked and gave nothing usable."""
        return (
            self.status is Status.NO_READING
            and self.asked
            and (self.cause or "") not in NOT_ASKED
        )

    def to_json(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "account": self.account,
            "status": self.status.value,
            "observed_at": self.observed_at,
            "source": self.source,
            "windows": [w.to_json() for w in self.windows],
            "blocked": self.blocked,
            "cause": self.cause,
            "detail": self.detail,
            "retry_after_s": self.retry_after_s,
            "asked": self.asked,
        }

    @staticmethod
    def from_json(value: object) -> Reading | None:
        o = obj(value)
        if o is None:
            return None
        provider, account, status = (
            text(o.get("provider")),
            text(o.get("account")),
            text(o.get("status")),
        )
        observed, source = num(o.get("observed_at")), text(o.get("source"))
        if (
            provider is None
            or account is None
            or status is None
            or observed is None
            or source is None
        ):
            return None
        try:
            parsed = Status(status)
        except ValueError:
            return None
        windows = tuple(
            w
            for w in (Window.from_json(x) for x in arr(o.get("windows")) or [])
            if w is not None
        )
        return Reading(
            provider,
            account,
            parsed,
            observed,
            source,
            windows,
            o.get("blocked") is True,
            safe_cause(o.get("cause")),
            text(o.get("detail")),
            num(o.get("retry_after_s")),
            o.get("asked") is not False,
        )


type Key = tuple[str, str]


@dataclass(frozen=True, slots=True)
class ReadingBook:
    """The newest readings per (provider, account), oldest first, at most HISTORY each, plus the last `ok` reading of
    each account whatever its age (the windows of an account in use that cannot be read stay known)."""

    history: Mapping[Key, tuple[Reading, ...]] = field(default_factory=lambda: {})
    last_ok: Mapping[Key, Reading] = field(default_factory=lambda: {})

    def add(self, readings: Iterable[Reading]) -> ReadingBook:
        history = dict(self.history)
        last_ok = dict(self.last_ok)
        for r in readings:
            key = (r.provider, r.account)
            history[key] = (*history.get(key, ()), r)[-HISTORY:]
            if r.status is Status.OK:
                last_ok[key] = r
        return replace(self, history=history, last_ok=last_ok)

    def series(self, provider: str, account: str) -> tuple[Reading, ...]:
        return self.history.get((provider, account), ())

    def latest(self, provider: str, account: str) -> Reading | None:
        s = self.series(provider, account)
        return s[-1] if s else None

    def last_ok_of(self, provider: str, account: str) -> Reading | None:
        return self.last_ok.get((provider, account))
