"""Secrets that were named once and are replaced wherever else they stand. Every value here is invented."""

import json
import os
import time
from pathlib import Path

import pytest

from harness_core import files
from harness_core.errors import HarnessError
from harness_core.history_known import (
    Known,
    Mark,
    Redactor,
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
    path = _known(tmp_path, VALUE).path
    text = path.read_text()
    assert VALUE not in text and VALUE.encode().hex() not in text
    assert path.stat().st_mode & 0o777 == 0o600
    # Two machines share nothing: the same value has another fingerprint there.
    other = _known(tmp_path / "b", VALUE).path
    one, two = (dict(json.loads(p.read_text())["values"]) for p in (path, other))
    assert one.keys().isdisjoint(two)
    assert Known(path).clean(VALUE) == NOTE


def test_a_value_is_on_the_disk_before_it_is_used(tmp_path: Path) -> None:
    path = tmp_path / "known.json"
    known = Known(path)
    redact = Redactor(known)
    assert redact(f"the password is {VALUE}") == f"the password is {NOTE}"
    assert redact(f"use {VALUE}") == f"use {VALUE}" and not path.exists()
    assert known.adopt() == {VALUE}
    assert redact(f"use {VALUE}") == f"use {NOTE}" == Known(path).clean(f"use {VALUE}")
    # Nothing new: the file is not touched.
    stamp = path.stat().st_mtime_ns
    redact(f"the password is {VALUE}")
    assert known.adopt() == frozenset() and path.stat().st_mtime_ns == stamp


# --- the set of this text ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["[]", "{", '{"values": []}', '{"key": "00", "values": [], "lengths": []}']
)
def test_a_damaged_set_is_refused_whether_or_not_a_text_needs_it(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "known.json"
    files.atomic_write(path, text.encode())
    for mark in (None, Mark(0, "x")):
        with pytest.raises(HarnessError, match="history_secrets_lost"):
            Known(path, mark)


@pytest.mark.parametrize("change", ["gone", "fewer", "another key", "as many others"])
def test_a_set_that_lacks_what_protects_this_text_is_refused(
    tmp_path: Path, change: str
) -> None:
    known = _known(tmp_path, VALUE, "Rose7@Lq5z")
    path, mark = known.path, known.mark()
    assert Known(path, mark).clean(VALUE) == NOTE
    path.unlink()
    if change == "fewer":
        _known(tmp_path, VALUE)
    elif change != "gone":
        _known(tmp_path, VALUE, "Fern8@Lq5z")
    if change == "as many others":
        said = json.loads(path.read_text())
        path.write_text(json.dumps(said | {"key": getattr(known, "_key").hex()}))
    with pytest.raises(HarnessError, match="history_secrets_lost"):
        Known(path, mark)


def test_a_set_that_knows_more_fits_and_tells_what_is_new(tmp_path: Path) -> None:
    known = _known(tmp_path, VALUE)
    before = known.mark()
    known.learn("code", "Rose7@Lq5z")
    known.adopt()
    more = Known(known.path, before)
    assert more.mark() != before == more.mark(1) and len(more) == 2


def test_a_set_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    known = _known(tmp_path, VALUE)
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    known.path.chmod(0)
    with pytest.raises(HarnessError):
        Known(known.path, known.mark())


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
