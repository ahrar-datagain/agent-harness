"""S14, the accounts policy (`accounts.toml`): parse, validate, keep the last valid one, and pin `until` times.

```toml
schema = "agent-harness/accounts/1"
check_s = 300                 # a check every 5 minutes
wake_after_reset_s = 120      # also wake at the next usable reset + 2 minutes
alerts_thread = "<orchestrator thread id>"
timezone = "<IANA zone>"      # optional; the zone of every `until`. Default: this machine's zone

[claude]
mode = "switch"               # "switch" | "report"
when_none_has_room = "park"   # "park" | "spend_reserves"
[claude.sources]              # where readings come from; nothing is read without this table
in_use = "t3"                 # the account in use: "t3" (T3's provider snapshot) or "usage" (the usage document)
usage_command = ["/abs/path/usage-tool", "--json"]  # a command that prints a usage document, or:
# usage_url = "http://127.0.0.1:<port>/<path>"  # a usage document over HTTP, loopback only
# usage_key_file = "/abs/path/key"              # optional bearer key for usage_url (0600, yours)
[[claude.accounts]]           # in order of use
account = "<account-A>"       # the account as the tools name it
reserve_pct = 10              # weekly room it keeps (default 0)
min_room_pct = 45             # optional: switch to it only while it has at least this much room
until = "01:30"               # optional, see below

[codex]
mode = "swap"                 # "swap" (one sign-in, swapped) | "instance" (T3 instances; each account needs
                              # `instance`) | "report"
[codex.sources]
in_use = "usage"
usage_command = ["/abs/path/usage-tool", "--json"]
[[codex.accounts]]
account = "<account-C>"

[antigravity]
mode = "report"
```

**`until` is one-shot.** Past it, the account is neither kept nor chosen until the line is changed or removed. Three
forms are accepted: a TOML date-time (`until = 2026-12-12T01:30:00`, local to `timezone` unless it carries an offset),
the text `"YYYY-MM-DD HH:MM"`, or a bare `"HH:MM"`. A bare time is pinned to its next occurrence when the policy that
holds it is first loaded; the pin is logged, so restarts agree, and it is dropped once the line goes. A recurring daily
window is not supported.

Validation refuses, value-free (codes and key paths, never the values): unknown keys, a wrong schema, an account listed
twice for one provider, an instance id T3 does not list (when the list is known), an `until` that is not a time, a
`timezone` the system does not know, numbers out of range, a usage URL that is not loopback (a key may be sent to it),
a relative path, and two usage sources for one provider. An invalid file is never applied in part.

**Sources have no defaults.** A provider without a `sources` table gets no readings and an alert, never a guess. The
usage document every usage source returns is described in `harness_host.accounts.sources.usage_doc`.
"""

import datetime as dt
import hashlib
import os
import re
import tomllib
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from harness_host.accounts._jsonish import arr, num, obj, text
from harness_host.accounts.inputs import read_input

SCHEMA = "agent-harness/accounts/1"
PROVIDERS = ("claude", "codex", "antigravity")
MODES: Mapping[str, frozenset[str]] = {
    "claude": frozenset({"switch", "report"}),
    "codex": frozenset({"swap", "instance", "report"}),
    "antigravity": frozenset({"report"}),
}
NONE_HAS_ROOM = frozenset({"park", "spend_reserves"})
# The check interval is bounded because it is shared load: every check reads the usage sources, and the design
# rules out per-minute polling (60 s floor). Above an hour, "usable for 2 checks" and "broken after 2 checks" would
# stretch past the 5-hour window itself.
CHECK_S_MIN, CHECK_S_MAX = 60, 3600
WAKE_AFTER_RESET_MAX = 3600
# The policy is a hand-edited file of a few dozen lines. A file this large is a mistake (a wrong path), not a policy.
MAX_POLICY_BYTES = 1024 * 1024
IN_USE_SOURCES = frozenset({"t3", "usage"})
SOURCE_KEYS = frozenset({"in_use", "usage_url", "usage_key_file", "usage_command"})
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DATE_HHMM = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T]([01]\d|2[0-3]):([0-5]\d)$")
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})

TOP_KEYS = frozenset(
    {"schema", "check_s", "wake_after_reset_s", "alerts_thread", "timezone", *PROVIDERS}
)
PROVIDER_KEYS: Mapping[str, frozenset[str]] = {
    name: frozenset({"mode", "when_none_has_room", "accounts", "sources"})
    for name in PROVIDERS
}
ACCOUNT_KEYS = frozenset(
    {"account", "reserve_pct", "min_room_pct", "until", "instance"}
)


@dataclass(frozen=True, slots=True)
class Problem:
    code: str
    path: str
    line: int | None = None

    def render(self) -> str:
        return f"{self.code} at {self.path}" + (
            f" (line {self.line})" if self.line is not None else ""
        )


class PolicyError(Exception):
    """An invalid policy: value-free problems only (codes, key paths, line numbers)."""

    def __init__(self, problems: tuple[Problem, ...]) -> None:
        super().__init__("; ".join(p.render() for p in problems))
        self.problems = problems


@dataclass(frozen=True, slots=True)
class Until:
    """`at` for an absolute cut-off; `hhmm` for a bare time of day, pinned at first load."""

    text: str
    at: dt.datetime | None = None
    hhmm: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class AccountPolicy:
    account: str
    reserve_pct: float = 0.0
    min_room_pct: float = 0.0
    until: Until | None = None
    until_at: float | None = None  # epoch seconds, set by resolve_untils
    instance: str | None = None


@dataclass(frozen=True, slots=True)
class Sources:
    """Where one provider's readings come from. No field has a default source."""

    in_use: str | None = None  # "t3" | "usage"
    usage_url: str | None = None
    usage_key_file: str | None = None
    usage_command: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderPolicy:
    name: str
    mode: str
    when_none_has_room: str = "park"
    accounts: tuple[AccountPolicy, ...] = ()
    sources: Sources | None = None

    def index_of(self, account: str) -> int | None:
        for i, a in enumerate(self.accounts):
            if a.account == account:
                return i
        return None

    def get(self, account: str) -> AccountPolicy | None:
        i = self.index_of(account)
        return None if i is None else self.accounts[i]


@dataclass(frozen=True, slots=True)
class Policy:
    check_s: int = 300
    wake_after_reset_s: int = 120
    alerts_thread: str | None = None
    timezone: str | None = None
    providers: tuple[ProviderPolicy, ...] = ()
    sha256: str = ""
    tz: dt.tzinfo = field(default=dt.UTC, compare=False)

    def provider(self, name: str) -> ProviderPolicy | None:
        for p in self.providers:
            if p.name == name:
                return p
        return None

    def labels(self) -> frozenset[str]:
        return frozenset(a.account for p in self.providers for a in p.accounts)


def system_zone() -> dt.tzinfo:
    """This machine's zone, as the C library sees it."""
    zone = dt.datetime.now().astimezone().tzinfo
    return zone if zone is not None else dt.UTC


def _int(
    value: object, path: str, lo: int, hi: int, problems: list[Problem]
) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        problems.append(Problem("not_an_integer", path))
        return None
    if not lo <= value <= hi:
        problems.append(Problem("out_of_range", path))
        return None
    return value


def _pct(value: object, path: str, problems: list[Problem]) -> float | None:
    n = num(value)
    if n is None:
        problems.append(Problem("not_a_number", path))
        return None
    if not 0 <= n < 100:
        problems.append(Problem("out_of_range", path))
        return None
    return n


def _until(
    value: object, path: str, tz: dt.tzinfo, problems: list[Problem]
) -> Until | None:
    if isinstance(value, dt.datetime):
        at = value if value.tzinfo is not None else value.replace(tzinfo=tz)
        return Until(value.isoformat(), at=at)
    if (
        isinstance(value, dt.time)
        and value.tzinfo is None
        and value.second == 0
        and value.microsecond == 0
    ):
        return Until(
            f"{value.hour:02d}:{value.minute:02d}", hhmm=(value.hour, value.minute)
        )
    s = text(value)
    if s is not None:
        s = s.strip()
        m = _HHMM.match(s)
        if m:
            return Until(s, hhmm=(int(m.group(1)), int(m.group(2))))
        m = _DATE_HHMM.match(s)
        if m:
            try:
                at = dt.datetime(*(int(m.group(i)) for i in range(1, 6)), tzinfo=tz)
            except ValueError:
                problems.append(Problem("until_not_a_time", path))
                return None
            return Until(s, at=at)
    problems.append(Problem("until_not_a_time", path))
    return None


def _loopback_url(value: object, path: str, problems: list[Problem]) -> str | None:
    """An http URL on this machine, with its port and any path; a key may be sent to it, so nothing else."""
    s = text(value)
    if s is None:
        problems.append(Problem("not_a_string", path))
        return None
    try:
        parts = urllib.parse.urlsplit(s)
        port = parts.port
    except ValueError:
        problems.append(Problem("usage_url_invalid", path))
        return None
    if parts.scheme != "http" or parts.hostname not in _LOOPBACK or port is None:
        problems.append(Problem("usage_url_not_loopback", path))
        return None
    if parts.fragment or parts.username or parts.password:
        problems.append(Problem("usage_url_invalid", path))
        return None
    return s


def _abs_path(value: object, path: str, problems: list[Problem]) -> str | None:
    s = text(value)
    if s is None or not s or "\x00" in s:
        problems.append(Problem("not_a_path", path))
        return None
    expanded = os.path.expanduser(s) if s.startswith("~/") else s
    if not os.path.isabs(expanded):
        problems.append(Problem("path_not_absolute", path))
        return None
    return expanded


def _sources(name: str, value: object, problems: list[Problem]) -> Sources | None:
    path = f"{name}.sources"
    table = obj(value)
    if table is None:
        problems.append(Problem("not_a_table", path))
        return None
    if table.keys() - SOURCE_KEYS:
        problems.append(Problem("unknown_key", path))
    in_use = None
    if "in_use" in table:
        raw = table.get("in_use")
        if not isinstance(raw, str) or raw not in IN_USE_SOURCES:
            problems.append(Problem("in_use_source_unknown", f"{path}.in_use"))
        else:
            in_use = raw
    url = None
    if "usage_url" in table:
        url = _loopback_url(table.get("usage_url"), f"{path}.usage_url", problems)
    key_file = None
    if "usage_key_file" in table:
        key_file = _abs_path(
            table.get("usage_key_file"), f"{path}.usage_key_file", problems
        )
        if "usage_url" not in table:
            problems.append(
                Problem("usage_key_file_without_url", f"{path}.usage_key_file")
            )
    command: tuple[str, ...] = ()
    if "usage_command" in table:
        items = arr(table.get("usage_command"))
        argv = [text(x) for x in items] if items is not None else []
        words = [w for w in argv if w]
        if not items or len(words) != len(argv):
            problems.append(Problem("usage_command_invalid", f"{path}.usage_command"))
        else:
            program = _abs_path(words[0], f"{path}.usage_command[0]", problems)
            if program is not None:
                command = (program, *words[1:])
    if "usage_url" in table and "usage_command" in table:
        problems.append(Problem("usage_source_ambiguous", path))
    if in_use == "usage" and "usage_url" not in table and "usage_command" not in table:
        problems.append(Problem("in_use_needs_a_usage_source", f"{path}.in_use"))
    return Sources(in_use, url, key_file, command)


def _provider(
    name: str,
    value: object,
    tz: dt.tzinfo,
    known_instances: frozenset[str] | None,
    problems: list[Problem],
) -> ProviderPolicy | None:
    table = obj(value)
    if table is None:
        problems.append(Problem("not_a_table", name))
        return None
    if table.keys() - PROVIDER_KEYS[name]:
        problems.append(Problem("unknown_key", name))
    mode = text(table.get("mode"))
    if mode is None:
        problems.append(
            Problem(
                "missing" if "mode" not in table else "not_a_string", f"{name}.mode"
            )
        )
    elif mode not in MODES[name]:
        problems.append(Problem("mode_unknown", f"{name}.mode"))
        mode = None
    none_has_room = table.get("when_none_has_room", "park")
    if none_has_room not in NONE_HAS_ROOM:
        problems.append(
            Problem("when_none_has_room_unknown", f"{name}.when_none_has_room")
        )
    sources = _sources(name, table["sources"], problems) if "sources" in table else None
    raw_accounts = table.get("accounts", [])
    items = arr(raw_accounts)
    if items is None:
        problems.append(Problem("not_an_array", f"{name}.accounts"))
        items = []
    accounts: list[AccountPolicy] = []
    seen: set[str] = set()
    for i, item in enumerate(items):
        path = f"{name}.accounts[{i}]"
        entry = obj(item)
        if entry is None:
            problems.append(Problem("not_a_table", path))
            continue
        if entry.keys() - ACCOUNT_KEYS:
            problems.append(Problem("unknown_key", path))
        account = text(entry.get("account"))
        if account is None or not account.strip() or any(ord(c) < 32 for c in account):
            problems.append(Problem("account_missing_or_invalid", f"{path}.account"))
            continue
        if account.casefold() in seen:
            problems.append(Problem("account_duplicate", f"{path}.account"))
        seen.add(account.casefold())
        reserve = _pct(entry.get("reserve_pct", 0), f"{path}.reserve_pct", problems)
        min_room = _pct(entry.get("min_room_pct", 0), f"{path}.min_room_pct", problems)
        if reserve is not None and min_room is not None and reserve + min_room >= 100:
            problems.append(Problem("reserve_plus_min_room_too_large", path))
        until = (
            _until(entry["until"], f"{path}.until", tz, problems)
            if "until" in entry
            else None
        )
        instance = None
        if "instance" in entry:
            instance = text(entry.get("instance"))
            if name != "codex" or mode != "instance":
                problems.append(
                    Problem("instance_outside_instance_mode", f"{path}.instance")
                )
            elif not instance:
                problems.append(Problem("instance_invalid", f"{path}.instance"))
            elif known_instances is not None and instance not in known_instances:
                problems.append(Problem("instance_unknown", f"{path}.instance"))
        elif name == "codex" and mode == "instance":
            problems.append(Problem("instance_missing", f"{path}.instance"))
        accounts.append(
            AccountPolicy(
                account.strip(), reserve or 0.0, min_room or 0.0, until, None, instance
            ),
        )
    if mode is None or none_has_room not in NONE_HAS_ROOM:
        return None
    return ProviderPolicy(name, mode, str(none_has_room), tuple(accounts), sources)


def load_policy(
    source: str | bytes,
    *,
    known_instances: frozenset[str] | None = None,
    default_tz: dt.tzinfo | None = None,
) -> Policy:
    """The policy in `source`, or PolicyError. `known_instances`, when given, is the full set of T3 instance ids."""
    data = source.encode() if isinstance(source, str) else source
    digest = hashlib.sha256(data).hexdigest()
    if len(data) > MAX_POLICY_BYTES:
        raise PolicyError((Problem("policy_too_large", "(file)"),))
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise PolicyError((Problem("not_utf8", "(file)"),)) from None
    except tomllib.TOMLDecodeError as error:
        raise PolicyError((Problem("toml_syntax", "(file)", error.lineno),)) from None
    problems: list[Problem] = []
    if doc.keys() - TOP_KEYS:
        problems.append(Problem("unknown_key", "(file)"))
    if doc.get("schema") != SCHEMA:
        problems.append(Problem("schema_missing_or_wrong", "schema"))
    check_s = _int(
        doc.get("check_s", 300), "check_s", CHECK_S_MIN, CHECK_S_MAX, problems
    )
    wake = _int(
        doc.get("wake_after_reset_s", 120),
        "wake_after_reset_s",
        0,
        WAKE_AFTER_RESET_MAX,
        problems,
    )
    alerts_thread = None
    if "alerts_thread" in doc:
        alerts_thread = text(doc.get("alerts_thread"))
        if not alerts_thread:
            problems.append(Problem("not_a_string", "alerts_thread"))
    tz: dt.tzinfo = default_tz or system_zone()
    zone_name = None
    if "timezone" in doc:
        zone_name = text(doc.get("timezone"))
        try:
            if not zone_name:
                raise ValueError
            tz = ZoneInfo(zone_name)
        except ZoneInfoNotFoundError, ValueError:
            problems.append(Problem("timezone_unknown", "timezone"))
            zone_name = None
    providers: list[ProviderPolicy] = []
    for name in PROVIDERS:
        if name in doc:
            p = _provider(name, doc[name], tz, known_instances, problems)
            if p is not None:
                providers.append(p)
    if problems:
        raise PolicyError(tuple(problems))
    return Policy(
        check_s=check_s or 300,
        wake_after_reset_s=120 if wake is None else wake,
        alerts_thread=alerts_thread,
        timezone=zone_name,
        providers=tuple(providers),
        sha256=digest,
        tz=tz,
    )


def pin_key(provider: str, account: AccountPolicy) -> str:
    return f"{provider}/{account.account}/{account.until.text if account.until else ''}"


def resolve_untils(
    policy: Policy, pins: Mapping[str, float], now: float
) -> tuple[Policy, dict[str, float]]:
    """The policy with every `until_at` set, and the pins still in use. A bare "HH:MM" keeps its pin, or is pinned to
    its next occurrence after `now` in the policy's zone."""
    kept: dict[str, float] = {}
    providers: list[ProviderPolicy] = []
    for p in policy.providers:
        accounts: list[AccountPolicy] = []
        for a in p.accounts:
            until_at = None
            if a.until is not None and a.until.at is not None:
                until_at = a.until.at.timestamp()
            elif a.until is not None and a.until.hhmm is not None:
                key = pin_key(p.name, a)
                if key in pins:
                    until_at = pins[key]
                else:
                    until_at = next_occurrence(a.until.hhmm, now, policy.tz)
                kept[key] = until_at
            accounts.append(replace(a, until_at=until_at))
        providers.append(replace(p, accounts=tuple(accounts)))
    return replace(policy, providers=tuple(providers)), kept


def next_occurrence(hhmm: tuple[int, int], now: float, tz: dt.tzinfo) -> float:
    local = dt.datetime.fromtimestamp(now, tz)
    day = local.date()
    for offset in range(3):
        candidate = dt.datetime.combine(
            day + dt.timedelta(days=offset), dt.time(*hhmm), tzinfo=tz
        )
        if candidate.timestamp() > now:
            return candidate.timestamp()
    raise AssertionError("unreachable: a time of day recurs within three days")


@dataclass(frozen=True, slots=True)
class Reload:
    """status: "loaded" (a new valid policy), "unchanged", "invalid" (the last valid one kept), or "missing"."""

    status: str
    policy: Policy | None
    sha256: str | None = None
    problems: tuple[Problem, ...] = ()


class PolicyKeeper:
    """Re-reads the policy file at each check. A valid edit replaces the policy; an invalid one, or a missing file,
    keeps the last valid policy and is reported, never applied in part."""

    def __init__(
        self, path: Path, *, known_instances: frozenset[str] | None = None
    ) -> None:
        self.path = path
        self.known_instances = known_instances
        self.policy: Policy | None = None
        self._invalid: Reload | None = None

    def reload(self) -> Reload:
        try:
            data = read_input(self.path, MAX_POLICY_BYTES)
        except OSError:
            self._invalid = None
            return Reload("missing", self.policy)
        digest = hashlib.sha256(data).hexdigest()
        if self._invalid is not None and digest == self._invalid.sha256:
            return self._invalid
        self._invalid = None
        if self.policy is not None and digest == self.policy.sha256:
            return Reload("unchanged", self.policy, digest)
        try:
            self.policy = load_policy(data, known_instances=self.known_instances)
        except PolicyError as error:
            self._invalid = Reload("invalid", self.policy, digest, error.problems)
            return self._invalid
        return Reload("loaded", self.policy, digest)
