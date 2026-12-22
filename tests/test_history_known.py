"""Secrets that were named once and are replaced wherever else they stand. Every value here is invented."""

import json
import time
from collections import Counter
from pathlib import Path

import pytest

from harness_core import files, history_known
from harness_core.errors import HarnessError
from harness_core.history_known import Known, holds, teaches, value_of
from harness_core.history_rules import Redactor

VALUE = "K7tulip@Rq2x"
NOTE = "[password removed]"


def _known(path: Path, *values: str) -> Known:
    known = Known(path / "fingerprints.json")
    for value in values:
        known.learn("password", value)
    known.adopt()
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
    known, counts = _known(tmp_path, VALUE), Counter[str]()
    text = before.replace("VALUE", VALUE)
    wanted = after.replace("VALUE", VALUE).replace("NOTE", NOTE)
    assert known.clean(text, counts) == wanted
    assert counts["password"] == wanted.count(NOTE)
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
    ],
)
def test_the_value_inside_a_replaced_place(kind: str, found: str, value: str) -> None:
    assert value_of(kind, found) == value


def test_the_file_holds_no_value_and_only_its_owner_can_read_it(tmp_path: Path) -> None:
    known = _known(tmp_path, VALUE)
    text = known.path.read_text()
    assert VALUE not in text and VALUE.encode().hex() not in text
    assert known.path.stat().st_mode & 0o777 == 0o600
    # Two machines share nothing: the same value has another fingerprint there.
    (tmp_path / "b").mkdir()
    other = _known(tmp_path / "b", VALUE)
    one, two = (json.loads(k.path.read_text()) for k in (known, other))
    assert one["values"].keys().isdisjoint(two["values"])
    assert Known(known.path).clean(VALUE) == NOTE


def test_a_value_is_used_only_after_it_was_adopted(tmp_path: Path) -> None:
    known = Known(tmp_path / "fingerprints.json")
    assert not known.path.exists()
    redact = Redactor(known)
    assert redact(f"the password is {VALUE}") == f"the password is {NOTE}"
    assert redact(f"use {VALUE}") == f"use {VALUE}"
    assert known.adopt() == {VALUE} and known.pending
    assert redact(f"use {VALUE}") == f"use {NOTE}"
    assert redact.counts == {"password": 2}
    known.done()
    # Nothing new: the file is not touched.
    stamp = known.path.stat().st_mtime_ns
    redact(f"the password is {VALUE}")
    assert known.adopt() == frozenset() and not known.pending
    assert known.path.stat().st_mtime_ns == stamp


def test_what_was_learned_survives_a_run_that_ends_early(tmp_path: Path) -> None:
    known = Known(tmp_path / "fingerprints.json")
    known.learn("password", VALUE)
    known.keep()
    again = Known(known.path)
    assert again.pending and again.clean(VALUE) == NOTE


@pytest.mark.parametrize("text", ["[]", '{"values": {}}', '{"key": "00"}'])
def test_a_damaged_file_stops_the_run(tmp_path: Path, text: str) -> None:
    path = tmp_path / "fingerprints.json"
    files.atomic_write(path, text.encode())
    with pytest.raises(HarnessError, match="history_known_invalid"):
        Known(path)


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


def test_the_rules_have_a_name_of_their_own() -> None:
    assert history_known.VERSION
