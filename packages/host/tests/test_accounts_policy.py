"""S14: parsing, every refusal (value-free), the forms of `until`, pins, and the keeper."""

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from harness_host.accounts.policy import (
    MAX_POLICY_BYTES,
    PolicyError,
    PolicyKeeper,
    load_policy,
    next_occurrence,
    resolve_untils,
)

HEAD = 'schema = "agent-harness/accounts/1"\n'
FULL = (
    HEAD
    + """check_s = 300
wake_after_reset_s = 120
alerts_thread = "<thread>"
timezone = "America/St_Johns"

[claude]
mode = "switch"
when_none_has_room = "spend_reserves"
[claude.sources]
in_use = "t3"
usage_url = "http://127.0.0.1:8000/usage/doc?all=1"
usage_key_file = "/run/usage-tool/key"
[[claude.accounts]]
account = "<account-A>"
reserve_pct = 10
until = "2030-01-02 01:30"
[[claude.accounts]]
account = "<account-B>"
reserve_pct = 5
min_room_pct = 45

[codex]
mode = "instance"
[codex.sources]
in_use = "usage"
usage_command = ["/opt/usage-tool/bin/usage-tool", "--json"]
[[codex.accounts]]
account = "<account-C>"
instance = "<instance-1>"

[antigravity]
mode = "report"
"""
)


def codes(source: str, known_instances: frozenset[str] | None = None) -> set[str]:
    with pytest.raises(PolicyError) as info:
        load_policy(source, known_instances=known_instances)
    return {p.code for p in info.value.problems}


def test_the_full_example_loads() -> None:
    p = load_policy(FULL, known_instances=frozenset({"<instance-1>"}))
    claude = p.provider("claude")
    assert claude is not None and claude.when_none_has_room == "spend_reserves"
    assert [a.account for a in claude.accounts] == ["<account-A>", "<account-B>"]
    a = claude.accounts[0]
    assert a.until is not None and a.until.at == dt.datetime(
        2030, 1, 2, 1, 30, tzinfo=ZoneInfo("America/St_Johns")
    )
    assert claude.accounts[1].min_room_pct == 45
    assert p.check_s == 300 and p.timezone == "America/St_Johns" and len(p.sha256) == 64
    assert (
        claude.sources is not None
        and claude.sources.usage_url == "http://127.0.0.1:8000/usage/doc?all=1"
    )
    assert (
        claude.sources.in_use == "t3"
        and claude.sources.usage_key_file == "/run/usage-tool/key"
    )
    codex = p.provider("codex")
    assert codex is not None and codex.sources is not None
    assert codex.sources.usage_command == ("/opt/usage-tool/bin/usage-tool", "--json")


def test_defaults() -> None:
    p = load_policy(
        HEAD + '[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\n'
    )
    claude = p.provider("claude")
    assert claude is not None and claude.sources is None  # no source by default
    assert claude.when_none_has_room == "park" and claude.accounts[0].reserve_pct == 0
    assert p.wake_after_reset_s == 120


def test_unknown_keys_are_refused_at_every_level() -> None:
    assert "unknown_key" in codes(HEAD + "extra = 1\n")
    assert "unknown_key" in codes(HEAD + '[claude]\nmode = "switch"\nshiny = 1\n')
    assert "unknown_key" in codes(
        HEAD
        + '[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\nx = 1\n'
    )
    assert "unknown_key" in codes(
        HEAD + '[codex]\nmode = "swap"\n[codex.sources]\nshiny = 1\n'
    )


def test_refusals() -> None:
    assert "schema_missing_or_wrong" in codes('schema = "other/1"\n')
    assert "out_of_range" in codes(HEAD + "check_s = 30\n")
    assert "not_an_integer" in codes(HEAD + "check_s = true\n")
    assert "timezone_unknown" in codes(HEAD + 'timezone = "Mars/Olympus"\n')
    assert "mode_unknown" in codes(HEAD + '[claude]\nmode = "teleport"\n')
    assert "when_none_has_room_unknown" in codes(
        HEAD + '[claude]\nmode = "switch"\nwhen_none_has_room = "x"\n'
    )
    src = HEAD + '[claude]\nmode = "switch"\n[claude.sources]\n'
    for url in (
        "http://example.com:8000/u",
        "https://127.0.0.1:8000/u",
        "http://127.0.0.1/u",
    ):
        assert "usage_url_not_loopback" in codes(src + f'usage_url = "{url}"\n'), url
    userinfo = "user:pw"
    assert "usage_url_invalid" in codes(
        src + f'usage_url = "http://{userinfo}@127.0.0.1:1/u"\n'
    )
    both = 'usage_url = "http://127.0.0.1:1/u"\nusage_command = ["/bin/usage-tool"]\n'
    assert "usage_source_ambiguous" in codes(src + both)
    assert "usage_key_file_without_url" in codes(
        src + 'usage_key_file = "/k"\nusage_command = ["/bin/t"]\n'
    )
    assert "path_not_absolute" in codes(
        src + 'usage_command = ["usage-tool", "--json"]\n'
    )
    assert "usage_command_invalid" in codes(src + "usage_command = []\n")
    assert "in_use_needs_a_usage_source" in codes(src + 'in_use = "usage"\n')
    assert "in_use_source_unknown" in codes(src + 'in_use = "guess"\n')
    dup = (
        HEAD
        + '[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<A>"\n[[claude.accounts]]\naccount = "<a>"\n'
    )
    assert "account_duplicate" in codes(dup)
    assert "out_of_range" in codes(
        HEAD
        + '[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\nreserve_pct = 100\n'
    )
    both = (
        HEAD
        + '[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\nreserve_pct = 60\nmin_room_pct = 40\n'
    )
    assert "reserve_plus_min_room_too_large" in codes(both)
    assert "toml_syntax" in codes(HEAD + "[claude\n")
    assert "policy_too_large" in codes("#" * (MAX_POLICY_BYTES + 1))


def test_instance_ids() -> None:
    inst = HEAD + '[codex]\nmode = "instance"\n[[codex.accounts]]\naccount = "<c>"\n'
    assert "instance_missing" in codes(inst)
    assert "instance_unknown" in codes(
        inst + 'instance = "<nope>"\n', known_instances=frozenset({"<one>"})
    )
    swap = (
        HEAD
        + '[codex]\nmode = "swap"\n[[codex.accounts]]\naccount = "<c>"\ninstance = "<one>"\n'
    )
    assert "instance_outside_instance_mode" in codes(swap)


def test_problems_never_carry_values() -> None:
    secret = "do-not-echo-this-value"
    source = (
        HEAD
        + f'timezone = "{secret}"\n[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "{secret}@x.y"\nuntil = "{secret}"\n'
    )
    with pytest.raises(PolicyError) as info:
        load_policy(source)
    assert secret not in str(info.value)
    assert {p.path for p in info.value.problems} == {
        "timezone",
        "claude.accounts[0].until",
    }


@pytest.mark.parametrize(
    ("value", "expect"),
    [
        ("2030-01-02T01:30:00", dt.datetime(2030, 1, 2, 1, 30, tzinfo=dt.UTC)),
        ("2030-01-02T01:30:00+05:00", dt.datetime(2030, 1, 1, 20, 30, tzinfo=dt.UTC)),
        ('"2030-01-02 01:30"', dt.datetime(2030, 1, 2, 1, 30, tzinfo=dt.UTC)),
    ],
)
def test_until_absolute_forms(value: str, expect: dt.datetime) -> None:
    source = (
        HEAD
        + f'timezone = "UTC"\n[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\nuntil = {value}\n'
    )
    p, _ = resolve_untils(load_policy(source), {}, 0.0)
    claude = p.provider("claude")
    assert claude is not None and claude.accounts[0].until_at == expect.timestamp()


@pytest.mark.parametrize(
    "value", ['"25:00"', '"tomorrow"', '"2030-02-30 01:00"', "2030-01-02", "12"]
)
def test_until_refusals(value: str) -> None:
    source = (
        HEAD
        + f'[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\nuntil = {value}\n'
    )
    assert "until_not_a_time" in codes(source)


def test_a_bare_time_is_pinned_once_and_dropped_with_its_line() -> None:
    tz = ZoneInfo("America/St_Johns")
    source = (
        HEAD
        + 'timezone = "America/St_Johns"\n[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\nuntil = "01:30"\n'
    )
    policy = load_policy(source)
    first_load = dt.datetime(2030, 1, 2, 3, 0, tzinfo=tz).timestamp()
    resolved, pins = resolve_untils(policy, {}, first_load)
    expected = dt.datetime(
        2030, 1, 3, 1, 30, tzinfo=tz
    ).timestamp()  # 01:30 had passed: the next one
    claude = resolved.provider("claude")
    assert claude is not None and claude.accounts[0].until_at == expected
    assert list(pins.values()) == [expected]
    a_day_later = first_load + 26 * 3600
    again, pins2 = resolve_untils(
        policy, pins, a_day_later
    )  # a restart past the cut-off keeps the pin
    claude2 = again.provider("claude")
    assert (
        claude2 is not None
        and claude2.accounts[0].until_at == expected
        and pins2 == pins
    )
    gone = load_policy(
        HEAD + '[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\n'
    )
    assert resolve_untils(gone, pins, a_day_later)[1] == {}
    toml_time = (
        HEAD
        + 'timezone = "UTC"\n[claude]\nmode = "switch"\n[[claude.accounts]]\naccount = "<a>"\nuntil = 01:30:00\n'
    )
    assert load_policy(toml_time).providers[0].accounts[0].until is not None


def test_next_occurrence_across_a_dst_change() -> None:
    tz = ZoneInfo("America/St_Johns")
    before = dt.datetime(
        2030, 3, 9, 12, 0, tzinfo=tz
    ).timestamp()  # DST starts 2030-03-10 02:00 there
    at = next_occurrence((2, 30), before, tz)
    assert at > before and at - before < 26 * 3600


def test_keeper_missing_file_keeps_the_last_policy(tmp_path: Path) -> None:
    f = tmp_path / "accounts.toml"
    f.write_text(HEAD + '[claude]\nmode = "switch"\n')
    keeper = PolicyKeeper(f)
    assert keeper.reload().status == "loaded"
    f.unlink()
    reload = keeper.reload()
    assert reload.status == "missing" and reload.policy is keeper.policy is not None
