"""Secrets that were named once and are replaced wherever else they stand. Every value here is invented."""

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness_core.errors import HarnessError
from harness_core.history_known import (
    Known,
    Redactor,
    Which,
    holds,
    teaches,
    value_of,
)

VALUE = "K7tulip@Rq2x"
NOTE = "[password removed]"


def _known(path: Path, *values: str) -> Known:
    known = Known(path / "known.json")
    for value in values:
        known.learn("password", value)
    known.use()
    known.save()
    return known


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("VALUE", "NOTE"),
        ("then use VALUE please", "then use NOTE please"),
        ('"VALUE"', '"NOTE"'),
        ("It is VALUE.", "It is NOTE."),
        ("(VALUE), next", "(NOTE), next"),
        ("db://kim:VALUE@seed.example/may", "db://kim:NOTE@seed.example/may"),
        ("kim:VALUE@seed", "kim:NOTE@seed"),
        ("mysql -u kim -pVALUE seeds", "mysql -u kim -pNOTE seeds"),
        ('mysql "-pVALUE" seeds', 'mysql "-pNOTE" seeds'),
        ("(redis-cli -aVALUE)", "(redis-cli -aNOTE)"),
        ("`unzip -PVALUE`", "`unzip -PNOTE`"),
        ('mysql "-pK7tuli\np@Rq2x"', 'mysql "-pNOTE"'),
        ("> K7tuli\n> p@Rq2x last", "> NOTE last"),
        ("BOX=VALUE;x", "BOX=NOTE;x"),
        ("a,VALUE,VALUE", "a,NOTE,NOTE"),
        ("first K7tuli\n  p@Rq2x last", "first NOTE last"),
        ("K7tulip@\r\nRq2x", "NOTE"),
        # Beside a letter or digit it could be any longer word.
        ("xVALUE", "xVALUE"),
        ("VALUE9", "VALUE9"),
        ("K7tulip@Rq2", "K7tulip@Rq2"),
    ],
)
def test_a_value_is_found_between_two_boundaries(
    tmp_path: Path, before: str, after: str
) -> None:
    known = _known(tmp_path, VALUE)
    text = before.replace("VALUE", VALUE)
    wanted = after.replace("VALUE", VALUE).replace("NOTE", NOTE)
    assert known.clean(text) == wanted
    assert known.clean(wanted) == wanted
    # The quick look at a file must never miss what the careful one finds.
    assert text == wanted or holds(text.encode(), [VALUE.encode()])


@pytest.mark.parametrize(
    ("kind", "value", "yes"),
    [
        ("password", VALUE, True),
        ("possible secret", "Rq2xK7tulip", True),
        ("generic secret", "aB3-aB3-aB3", True),
        ("possible password", VALUE, False),
        ("password", "Tulips", False),
        ("password", "K7t@x", False),
        ("password", "tulips-and-roses", False),
        ("password", "tulips2026", False),
        ("password", "TULIPS2026", False),
        ("password", "kim.Reed99@seed.example", False),
        ("password", "https://Seed.example/a?b=9", False),
        ("password", "0123456789abcdef0123456789abcdef01234567", False),
        ("password", "00000000-0000-4000-8000-00000000000a", False),
        ("password", "01J00000000000000000000000", False),
        ("password", "tulip-opus-5-6", False),
        ("password", "beds/north_2/plan.toml", False),
        ("password", "K7 tulip@Rq2x", False),
        ("password", "K7@" + "x" * 200, False),
        ("password", "K7tulip\udc80@Rq2x", False),
    ],
)
def test_only_what_looks_like_a_secret_by_itself_is_remembered(
    kind: str, value: str, yes: bool
) -> None:
    assert teaches(kind, value) is yes


@pytest.mark.parametrize(
    ("kind", "found", "value"),
    [
        ("generic secret", f'api_key = "{VALUE}"', VALUE),
        ("generic secret", f'"token": "{VALUE}",', VALUE),
        ("dsn secret", f"db://kim:{VALUE}@seed.example", VALUE),
        ("password", VALUE, VALUE),
        (
            "generic secret",
            "Authorization: Basic " + "a2ltOlE3dHVsaXA",
            "a2ltOlE3dHVsaXA",
        ),
        ("generic secret", "bearer Q7tulip.x9", "Q7tulip.x9"),
    ],
)
def test_the_value_inside_a_replaced_place(kind: str, found: str, value: str) -> None:
    assert value_of(kind, found) == value


def test_the_file_holds_no_value_and_only_its_owner_can_read_it(tmp_path: Path) -> None:
    path = _known(tmp_path, VALUE).path
    text = path.read_text()
    assert VALUE not in text and VALUE.encode().hex() not in text
    assert path.stat().st_mode & 0o777 == 0o600
    # Two machines share nothing: the same value has another fingerprint there.
    other = _known(tmp_path / "b", VALUE).path
    one, two = (
        {v[0] for v in json.loads(p.read_text())["values"]} for p in (path, other)
    )
    assert one.isdisjoint(two)
    assert Known(path).clean(VALUE) == NOTE


def test_a_value_is_used_once_somebody_says_so(tmp_path: Path) -> None:
    path = tmp_path / "known.json"
    known = Known(path)
    redact = Redactor(known)
    assert redact(f"the password is {VALUE}") == f"the password is {NOTE}"
    assert redact(f"use {VALUE}") == f"use {VALUE}"
    assert known.use() == {VALUE} and known.use() == frozenset()
    assert redact(f"use {VALUE}") == f"use {NOTE}" and not path.exists()
    which = known.save()
    assert which.values == 1 and Known(path, which).clean(VALUE) == NOTE
    # Nothing new: the file is not touched.
    stamp = path.stat().st_mtime_ns
    redact(f"the password is {VALUE}")
    assert known.use() == frozenset() and known.save() == which
    assert path.stat().st_mtime_ns == stamp


@pytest.mark.parametrize(
    ("text", "after"),
    [
        (
            "the code is 482 913 482913 is your login code",
            "the code is [code removed] [code removed] is your login code",
        ),
        (f"{VALUE} opens it. Code: 482 913", f"{NOTE} opens it. Code: [code removed]"),
    ],
)
def test_it_goes_on_until_nothing_is_found(
    tmp_path: Path, text: str, after: str
) -> None:
    """A note can make a secret of what stands beside it."""
    redact = Redactor(_known(tmp_path, VALUE))
    assert redact(text) == after == redact(after)


# --- the list of this text --------------------------------------------------------------------------------------------


type Damage = Callable[[dict[str, Any]], object]


def _with(**change: object) -> Damage:
    def damage(state: dict[str, Any]) -> object:
        return state | change

    return damage


def _twice(state: dict[str, Any]) -> object:
    return state | {"values": state["values"] * 2}


def _value(name: str | None = None, length: object = 0, *more: object) -> Damage:
    """The list with another first value: its fingerprint, its length and its kind."""

    def damage(state: dict[str, Any]) -> object:
        was = state["values"][0]
        return state | {"values": [[name or was[0], length or was[1], *more]]}

    return damage


@pytest.mark.parametrize(
    "damage",
    [
        _with(key="00"),
        _with(key=None),
        _with(values=None),
        _with(values=[]),
        _with(seal=None),
        _value(None, 13, "password"),
        _value(None, "12", "password"),
        _value(None, 12),
        _value("x", 12, "password"),
        _value(None, 12.0, "password"),
        _with(more=1),
        _twice,
        _with(key="AB " * 32),
    ],
)
def test_a_damaged_list_is_refused_whether_or_not_a_text_needs_it(
    tmp_path: Path, damage: Damage
) -> None:
    known = _known(tmp_path, VALUE)
    path, which = known.path, known.which()
    # An empty text is a file all the same, and damaged.
    for text in (json.dumps(damage(json.loads(path.read_text()))), '""', "[]"):
        path.write_text(text)
        for needed in (None, which, Which("0" * 16, 0)):
            with pytest.raises(HarnessError, match="history_secrets_lost"):
                Known(path, needed)
    # Only a person starts a new one, and it is there once it is stored.
    fresh = Known(path, fresh=True)
    assert len(fresh) == 0 and fresh.save().id != which.id
    assert Known(path, fresh.which()).which() == fresh.which()


@pytest.mark.parametrize("change", ["gone", "older", "another", "went another way"])
def test_a_list_that_does_not_belong_to_this_text_is_refused(
    tmp_path: Path, change: str
) -> None:
    known = _known(tmp_path, VALUE)
    path, before = known.path, known.path.read_bytes()
    known.learn("password", "Rose7@Lq5z")
    known.use()
    which = known.save()
    assert Known(path, which).clean(VALUE) == NOTE
    path.unlink()
    if change in ("older", "went another way"):
        path.write_bytes(before)
    elif change == "another":
        _known(tmp_path, VALUE, "Rose7@Lq5z")
    if change == "went another way":
        # As many values, with the same key. One of them is not the one that the files are clean of.
        old = Known(path)
        old.learn("password", "Lily8@Mw3y")
        old.use()
        assert old.save().values == which.values
    with pytest.raises(HarnessError, match="history_secrets_lost"):
        Known(path, which)


def test_a_list_that_knows_more_fits(tmp_path: Path) -> None:
    known = _known(tmp_path, VALUE)
    before = known.which()
    known.learn("code", "Rose7@Lq5z")
    known.use()
    known.save()
    more = Known(known.path, before)
    assert more.which(1) == before and more.which().values == len(more) == 2


def test_a_set_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    known = _known(tmp_path, VALUE)
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    known.path.chmod(0)
    with pytest.raises(HarnessError):
        Known(known.path, known.which())


def test_the_work_grows_with_the_text_and_not_faster(tmp_path: Path) -> None:
    known = _known(tmp_path, *(f"K7tulip@{n:03d}" for n in range(1, 300)))
    shapes = ("a1B+/", "Ab1@", "Ab1 ", "Ab1\n", '{"k":"Ab1@x"},', "x")
    for shape in shapes:
        took: list[float] = []
        for size in (100_000, 800_000):
            text = (shape * (size // len(shape) + 1))[:size]
            start = time.process_time()
            assert known.clean(text) == text
            took.append(time.process_time() - start)
        assert took[1] < 20 * took[0] + 0.2, (shape, took)
        assert took[1] < 10, (shape, took)
