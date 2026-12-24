"""Check detection and indexed work everywhere. CI also checks elapsed scan time."""

import os
import random
import secrets
import string
import time
from typing import SupportsIndex

import pytest

from harness_core.leak import (
    PRODUCT,
    Denylist,
    Hit,
    Ruleset,
    Salt,
    SealedDenylist,
    scan_text,
)
from harness_core.leak.ac import Automaton
from harness_core.leak.builtins import VALUE_RULES

R = random.Random(secrets.randbits(64))
ALNUM = string.ascii_letters + string.digits
TEN_MB_BUDGET_S = 10.0
"""Measured about 2.5 s on an 18-core Linux host (one thread, CPython 3.15); the budget leaves room for load."""
CI_BUDGET_S_PER_MB = 10.0


def word(n: int) -> str:
    return "".join(R.choice(string.ascii_lowercase) for _ in range(n))


def mixed_text(size: int) -> str:
    # Include a known detection even when the random text has no matches.
    parts = [digit_tail() + "\n"]
    n = len(parts[0])
    while n < size:
        k = R.random()
        if k < 0.01:
            piece = "".join(
                R.choice(ALNUM) for _ in range(4000)
            )  # a minified-looking long run
        elif k < 0.02:
            piece = "café naïve über"
        else:
            piece = "".join(R.choice(ALNUM) for _ in range(R.randint(2, 12)))
        parts.append(piece)
        parts.append(R.choice(" _-./\n(),:=\"'"))
        n += len(piece) + 1
    return "".join(parts)[:size]


def thirty_lengths() -> Denylist:
    return Denylist.parse("\n".join(word(5 + i) for i in range(30)) + "\n")


def timed(rs: Ruleset, text: str) -> tuple[float, tuple[Hit, ...]]:
    start = time.perf_counter()
    result = scan_text(rs, text)
    return time.perf_counter() - start, result.hits


def test_ten_megabytes_within_budget(capsys: pytest.CaptureFixture[str]) -> None:
    text = mixed_text(10_000_000)
    rs = Ruleset.local(thirty_lengths())
    took, hits = timed(rs, text)
    assert Hit("text", 1, 1, "token.prefixed") in hits
    with capsys.disabled():
        print(f"\n[perf] local scan, 10 MB, 30 entries + built-ins: {took:.2f} s")
    if os.environ.get("CI", "").lower() in ("true", "1"):
        assert took < TEN_MB_BUDGET_S


def adversarial_text() -> str:
    unit = (
        "a" * 5000
        + " "
        + "x@" * 500
        + " "
        + "1." * 500
        + " "
        + "://" * 300
        + " "
        + "fd12:" * 300
        + " "
        + digit_tail()
        + " "
        + "/" * 500
        + "\n"
    )
    return unit * (1_000_000 // len(unit))


@pytest.mark.parametrize("factor", [1, 4])
def test_adversarial_python_indexed_walks(factor: int) -> None:
    # Count Python character indexing in spans. The regex engine runs in C
    # and is covered separately by the full scan time ratio in CI.
    text = Counted(adversarial_text() * factor)
    Counted.steps = 0
    spans = Ruleset.local().spans(text)
    assert 0 < Counted.steps <= 2 * len(text)
    assert sum(kind == "token.prefixed" for _, _, kind in spans) == text.count("\n")


def test_adversarial_input_scales_linearly(capsys: pytest.CaptureFixture[str]) -> None:
    small = adversarial_text()
    large = small * 4
    rs = Ruleset.local(thirty_lengths())

    def sample(text: str) -> float:
        elapsed, hits = timed(rs, text)
        assert sum(hit.pattern_id == "token.prefixed" for hit in hits) == text.count(
            "\n"
        )
        return elapsed

    sample(small[:10000])  # warm
    t1 = min(sample(small) for _ in range(2))
    t4 = min(sample(large) for _ in range(2))
    with capsys.disabled():
        print(
            f"\n[perf] adversarial 1 MB {t1:.2f} s, 4 MB {t4:.2f} s, ratio {t4 / t1:.2f}"
        )
    if os.environ.get("CI", "").lower() in ("true", "1"):
        assert t4 / t1 < 6.0


def test_ci_sealed_cost_per_changed_megabyte(
    capsys: pytest.CaptureFixture[str],
) -> None:
    salt = Salt(secrets.token_bytes(32))
    rs = Ruleset.ci(SealedDenylist.parse(thirty_lengths().seal(salt)), salt)
    text = mixed_text(1_000_000)
    took, hits = timed(rs, text)
    assert Hit("text", 1, 1, "token.prefixed") in hits
    with capsys.disabled():
        print(f"\n[perf] CI sealed scan, 1 MB changed text, |L| = 30: {took:.2f} s")
    if os.environ.get("CI", "").lower() in ("true", "1"):
        assert took < CI_BUDGET_S_PER_MB


def test_automaton_finds_exactly_what_a_naive_search_finds() -> None:
    patterns = sorted({word(R.randint(2, 6)).encode() for _ in range(60)})
    data = "".join(R.choice("abcdef") for _ in range(20000)).encode()
    expected = {
        (i + len(p), n)
        for n, p in enumerate(patterns)
        for i in range(len(data) - len(p) + 1)
        if data[i : i + len(p)] == p
    }
    assert set(Automaton(patterns).find(data)) == expected


def digit_tail() -> str:
    return "aa" + "_live_" + (string.digits * 3)[:24] + "aB"


def test_prefixed_digit_run_is_bounded() -> None:
    # Exercise both the hex path and the mixed-case identifier check.
    for suffix in ("", "Z"):
        took, hits = timed(Ruleset.local(), digit_tail() + suffix + "\n")
        assert hits == (Hit("text", 1, 1, "token.prefixed"),)
        if os.environ.get("CI", "").lower() in ("true", "1"):
            assert took < 0.5


@pytest.mark.parametrize("prefix", ["", "é"])
def test_dense_literal_offsets_do_not_rescan_the_line(prefix: str) -> None:
    import sys
    from types import FrameType

    needle = word(8)
    rs = Ruleset.local(Denylist.parse(needle))
    piece = prefix + needle
    count = 20_000
    text = piece * count
    calls = 0

    def track(frame: FrameType, event: str, arg: object) -> None:
        nonlocal calls
        if event == "c_call" and frame.f_code.co_name == "_local_literals":
            if getattr(arg, "__name__", "") in ("isascii", "decode"):
                calls += 1

    saved = sys.getprofile()
    try:
        sys.setprofile(track)
        spans = rs.spans(text)
    finally:
        sys.setprofile(saved)
    assert len(spans) == count
    assert spans[-1][:2] == (len(text) - len(needle), len(text))
    assert calls <= 1


class Counted(str):
    steps = 0

    def __getitem__(self, key: SupportsIndex | slice, /) -> str:
        result = super().__getitem__(key)
        if isinstance(key, slice):
            return Counted(result)
        Counted.steps += 1
        return result


@pytest.mark.parametrize(
    "unit",
    [
        "https://a:{",
        "https://{",
        "https://a:" + "{" * 40,
        "https://a:{" + ("x" + "@a.co ") * 150,
    ],
    ids=["password", "username", "braces", "addresses"],
)
def test_expression_work_is_bounded_by_input(unit: str) -> None:
    for size in (2048, 8192):
        Counted.steps = 0
        text = Counted((unit * (size // len(unit) + 1))[:size])
        for rule in VALUE_RULES:
            list(rule.find(text))
        # One walk per scheme for the login and email rules, plus their
        # prefix checks. Count indexed characters, independent of CPU speed.
        assert text.steps <= 4 * len(text)


@pytest.mark.parametrize(
    "unit",
    [
        "https://" + "$" + "{ENV}_$" + "{USER:-app}:pre_$" + "{DB_PASS}@db ",
        "https://a:" + "{os.environ['PROD_DB_PASSWORD_01']}@db ",
        "https://a:" + "$" + "{PW:-" + "{" * 40,
        "https://a:" + "$" + "(echo " + ("x" + "@a.co ") * 150,
        "https://a:" + "{pw or os.getenv('DB_PASSWORD_V2_PROD','postgres')}@db ",
        "https://a:" + "$" + "{PW:+$" + "{OTHER:-postgres}}@db ",
        "https://a:" + "{{ index .Values " + '"param2026" ' * 45 + "}}@db ",
    ],
    ids=["compound", "lookup", "unclosed", "echo", "nested", "fallback", "index"],
)
def test_template_scan_cost(unit: str) -> None:
    # Count indexed characters through matching AND the product exception.
    rules = Ruleset.local(classes=PRODUCT)
    for size in (1, 1000):
        Counted.steps = 0
        text = Counted(unit * size)
        rules.spans(text)
        assert Counted.steps <= 16 * len(text)
