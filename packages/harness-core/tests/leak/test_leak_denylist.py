"""The deny-list (S10): every spelling of a planted name is caught, locally and through the sealed list in CI, and the
name is never printed anywhere. Every name here is a random string made at test time."""

import logging
import random
import re
import secrets
import string
from pathlib import Path

import pytest

from harness_core.errors import render
from harness_core.leak import (
    PRODUCT,
    STRICT,
    Denylist,
    LeakError,
    Ruleset,
    Salt,
    SealedDenylist,
    scan_fields,
    scan_text,
)
from harness_core.leak.text import OVERLAP_BYTES, SEGMENT_BYTES

R = random.Random(secrets.randbits(64))


def word(n: int = 7) -> str:
    return "".join(R.choice(string.ascii_lowercase) for _ in range(n))


def salt() -> Salt:
    return Salt(secrets.token_bytes(32))


def deny_positions(rs: Ruleset, text: str) -> set[tuple[int, int]]:
    return {
        (h.line, h.col) for h in scan_text(rs, text, path="doc").hits if h.is_denylist
    }


def printed_nothing(blob: str, *names: str) -> bool:
    low = blob.casefold()
    return not any(n.casefold() in low for n in names)


def test_every_spelling_is_caught_locally() -> None:
    a, b = word(), word()
    rs = Ruleset.local(Denylist.parse(f"{a} {b}\n"))
    forms = {
        "camel": f"{a.capitalize()}{b.capitalize()}Board",
        "lower camel": f"{a}{b.capitalize()}Service",
        "snake": f"{a}_{b}_app",
        "kebab": f"logs-{a}-{b}",
        "glued": f"x{a}{b}y",
        "dotted": f"io.{a}.{b}.Main",
        "upper": f"{a.upper()}_{b.upper()}",
        "spaced": f"the {a} {b} team",
        "path": f"src/{a}/{b}/x.py",
    }
    for name, form in forms.items():
        text = f"line one\n  {form}\n"
        assert deny_positions(rs, text), name


def test_a_crossing_match_must_start_and_end_on_token_boundaries() -> None:
    a, b = word(6), word(6)
    rs = Ruleset.local(Denylist.parse(a + b + "\n"))
    assert deny_positions(rs, f"{a} {b}\n") == {
        (1, 1)
    }  # n-gram rule: whole tokens across the space
    assert (
        deny_positions(rs, f"q{a} {b}\n") == set()
    )  # starts inside a token and crosses the space
    assert (
        deny_positions(rs, f"{a} {b}q\n") == set()
    )  # ends inside a token and crosses the space
    assert deny_positions(rs, f"q{a}{b}q\n") == {
        (1, 2)
    }  # inside one run: the substring rule


def test_a_match_crosses_one_separator_at_most() -> None:
    a, b = (
        "cla" + "ude",
        "swi" + "tch",
    )  # built from parts: no such literal in the repository
    s = salt()
    plain = Denylist.parse(f"{a}-{b}\n")
    local = Ruleset.local(plain)
    ci = Ruleset.ci(SealedDenylist.parse(plain.seal(s)), s)
    hits = [
        f"{a}-{b}",
        f"{a}_{b}",
        f"{a} {b}",
        f"{a}  {b}",
        f"{a}\t \t{b}",
        f"{a}.{b}",
        f"{a}/{b}",
        a.capitalize() + b.capitalize(),
    ]
    misses = [
        f'"{a}", "{b}"',
        f'"{a}","{b}"',
        f"{a}, {b}",
        f"{a}__{b}",
        f"{a}('{b}')",
    ]
    for form in hits:
        text = f"x {form} y\n"
        assert deny_positions(local, text) == {(1, 3)}, form
        assert deny_positions(ci, text) == {(1, 3)}, form
    for form in misses:
        text = f"x {form} y\n"
        assert deny_positions(local, text) == set(), form
        assert deny_positions(ci, text) == set(), form


def test_no_four_gram_cap() -> None:
    parts = [word(4) for _ in range(6)]
    rs = Ruleset.local(Denylist.parse(" ".join(parts) + "\n"))
    assert deny_positions(rs, "a " + " ".join(parts) + " b\n") == {(1, 3)}
    assert deny_positions(rs, "-".join(p.capitalize() for p in parts) + "\n") == {
        (1, 1)
    }


def test_case_and_unicode_normal_forms() -> None:
    base = word(5)
    rs = Ruleset.local(Denylist.parse(base + "é" + "\n"))  # composed e-acute
    assert deny_positions(rs, "x " + base.upper() + "É" + " y\n") == {
        (1, 3)
    }  # decomposed, upper case
    sharp = word(5)
    rs = Ruleset.local(Denylist.parse(sharp + "ss\n"))
    assert deny_positions(rs, sharp + "ß\n") == {(1, 1)}  # casefold: sharp s == ss


def test_regex_entries_are_local() -> None:
    a = word()
    rs = Ruleset.local(Denylist.parse(f"re:\\b{a}-[0-9]+\\b\n"))
    assert deny_positions(rs, f"x {a.upper()}-42 y\n") == {(1, 3)}


@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("re:", "leak_denylist_bad_line"),
        ("re:({w}", "leak_denylist_bad_regex"),
        ("re:x*", "leak_denylist_regex_matches_empty"),
        ("ab", "leak_denylist_entry_too_short"),
        ("--", "leak_denylist_entry_too_short"),
    ],
)
def test_bad_lines_are_refused_with_their_line_number_only(
    line: str, code: str
) -> None:
    secret_word = word(9)
    text = f"# comment\n{secret_word}\n{line.format(w=secret_word)}\n"
    with pytest.raises(LeakError) as err:
        Denylist.parse(text)
    e = err.value
    assert e.code == code
    assert e.detail.get("line") == 3
    shown = "\n".join([str(e), repr(e), render(e)])
    ok = printed_nothing(shown, secret_word)
    assert ok, "an error printed a deny-list entry"
    assert e.__cause__ is None and (e.__context__ is None or e.__suppress_context__)


def test_missing_file_is_an_error_for_the_caller(tmp_path: Path) -> None:
    with pytest.raises(LeakError) as err:
        Denylist.load(tmp_path / "absent.txt")
    assert err.value.code == "leak_denylist_missing"


def test_sealed_format(tmp_path: Path) -> None:
    names = [word(6), word(8) + " " + word(5), word(11)]
    plain = Denylist.parse("\n".join(names) + "\nre:\\bzz[0-9]\\b\n")
    s = salt()
    sealed_text = plain.seal(s)
    lines = sealed_text.splitlines()
    header = re.fullmatch(
        r"# agent-harness leak-denylist\.sealed v3 salt-id=([0-9a-f]{16}) q=(\d+) entries=3 regex-local-only=1",
        lines[0],
    )
    assert header is not None and header.group(1) == s.id and int(header.group(2)) == 6
    body = lines[1:]
    assert body == sorted(body) and len(body) == 3
    for line in body:
        assert re.fullmatch(
            r"hmac-sha256:[0-9a-f]{64}:[1-9]\d*:[1-9]\d*:[0-9a-f]{8}:-", line
        )
    ok = printed_nothing(sealed_text, *[n.replace(" ", "") for n in names], *names)
    assert ok, "the sealed file holds plaintext"
    lengths = sorted(int(line.split(":")[3]) for line in body)
    assert lengths == sorted(len(n.replace(" ", "")) for n in names)
    path = tmp_path / "leak-denylist.sealed"
    path.write_text(sealed_text)
    loaded = SealedDenylist.load(path)
    assert (
        loaded.salt_id == s.id
        and loaded.regex_local_only == 1
        and len(loaded.entries()) == 3
    )


def corpus(a: str, b: str, c: str) -> str:
    return (
        "\n".join(
            [
                "header line",
                f"  {a.capitalize()}{b.capitalize()}Board = 1",
                f"use {a}_{b}_app here",
                f"logs-{a}-{b} and {a} {b} spaced",
                f"glued x{a}{b}y and q{a} {b} not",
                f"{c}2 and {c.upper()}",
                "nothing here",
                f"path/{a}{b}/{c}/end",
            ]
        )
        + "\n"
    )


def test_ci_sealed_matching_equals_local_on_changed_text(tmp_path: Path) -> None:
    a, b, c = word(6), word(5), word(9)
    plain_path = tmp_path / "leak-denylist.txt"
    plain_path.write_text(f"{a} {b}\n{c}\n")
    s = salt()
    sealed_path = tmp_path / "leak-denylist.sealed"
    sealed_path.write_text(Denylist.load(plain_path).seal(s))
    local = Ruleset.local(Denylist.load(plain_path))
    plain_path.unlink()  # CI never has the plaintext list
    ci = Ruleset.ci(SealedDenylist.load(sealed_path), s)
    text = corpus(a, b, c)
    local_hits = deny_positions(local, text)
    ci_hits = deny_positions(ci, text)
    assert local_hits and local_hits == ci_hits
    assert all(
        h.pattern_id.startswith("denylist:S")
        for h in scan_text(ci, text).hits
        if h.is_denylist
    )


def test_ci_unchanged_blobs_use_the_ngram_rule_only() -> None:
    a, b = word(6), word(6)
    s = salt()
    ci = Ruleset.ci(SealedDenylist.parse(Denylist.parse(a + b + "\n").seal(s)), s)
    spaced = f"x {a} {b} y"
    glued = f"x q{a}{b}q y"
    assert ci.spans(spaced, substring=False) and ci.spans(glued, substring=False) == []
    assert ci.spans(glued, substring=True)


def test_ci_refuses_a_list_sealed_with_another_salt() -> None:
    sealed = SealedDenylist.parse(Denylist.parse(word() + "\n").seal(salt()))
    with pytest.raises(LeakError) as err:
        Ruleset.ci(sealed, salt())
    assert err.value.code == "leak_sealed_salt_mismatch"


def test_ci_notes_regex_entries_checked_locally_only() -> None:
    s = salt()
    sealed = SealedDenylist.parse(
        Denylist.parse(f"{word()}\nre:\\bq{word()}\\b\nre:\\bx{word()}\\b\n").seal(s)
    )
    result = scan_text(Ruleset.ci(sealed, s), "nothing\n")
    assert result.notes == ("2 regex entries are checked locally only",)


def test_regex_only_list() -> None:
    s = salt()
    plain = Denylist.parse(f"re:\\b{word()}\\b\n")
    sealed = SealedDenylist.parse(plain.seal(s))
    assert len(sealed.entries()) == 0 and sealed.regex_local_only == 1
    assert scan_text(Ruleset.ci(sealed, s), "text\n").ok


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        ("", "leak_sealed_bad_line"),
        ("hmac-sha256:" + "0" * 64 + ":1:5:00000000\n", "leak_sealed_bad_line"),
        (
            "# agent-harness leak-denylist.sealed v3 salt-id="
            + "0" * 16
            + " q=3 entries=2 regex-local-only=0\n"
            "hmac-sha256:" + "1" * 64 + ":1:5:00000000:-\n",
            "leak_sealed_bad_header",
        ),
    ],
)
def test_bad_sealed_files(bad: str, code: str) -> None:
    with pytest.raises(LeakError) as err:
        SealedDenylist.parse(bad)
    assert err.value.code == code


def test_salts() -> None:
    with pytest.raises(LeakError) as err:
        Salt(b"short")
    assert err.value.code == "leak_salt_too_short"
    with pytest.raises(LeakError) as err:
        Salt.from_hex("zz" * 20)
    assert err.value.code == "leak_salt_not_hex"
    key = secrets.token_bytes(32)
    s = Salt.from_hex(key.hex())
    ok = printed_nothing(repr(s), key.hex())
    assert ok and len(s.id) == 16


def test_the_name_is_never_printed(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, c = word(8), word(6), word(10)
    caplog.set_level(logging.DEBUG)
    plain = Denylist.parse(f"{a} {b}\n{c}\nre:\\b{c}x\\b\n")
    s = salt()
    ci = Ruleset.ci(SealedDenylist.parse(plain.seal(s)), s)
    local = Ruleset.local(plain)
    text = corpus(a, b, c)
    shown: list[str] = [repr(plain), repr(local), repr(ci), repr(s), plain.seal(s)]
    for rs in (local, ci):
        for result in (
            scan_text(rs, text, path=f"docs/{a}{b}/notes.md"),
            scan_fields(
                rs, {f"label-{c}": [f"{a}-{b}", {"note": f"{c} here"}]}, path="ticket"
            ),
        ):
            assert result.hits
            shown += [repr(result), str(result)]
            for hit in result.hits:
                shown += [hit.render(), repr(hit), hit.fix(), hit.path, hit.pattern_id]
                assert f"{a}{b}" not in hit.path.casefold()
    out = capsys.readouterr()
    shown += [out.out, out.err, caplog.text]
    ok = printed_nothing("\n".join(shown), a + b, c, f"{a} {b}")
    assert ok, "a deny-list name reached output, a repr, a path or a log"
    assert caplog.records == []


def test_hit_paths_redact_segments_holding_a_name() -> None:
    a = word(9)
    rs = Ruleset.local(Denylist.parse(a + "\n"))
    hits = scan_text(rs, f"x {a}\n", path=f"docs/{a}-notes/readme.md").hits
    assert {h.path for h in hits} == {"docs/<redacted>/readme.md"}


def test_class_off_with_a_list_is_refused() -> None:
    with pytest.raises(LeakError) as err:
        Ruleset.local(Denylist.parse(word() + "\n"), classes=STRICT - {"denylist"})
    assert err.value.code == "leak_denylist_class_off"


def test_ruleset_hash_changes_with_the_list_and_the_classes() -> None:
    a = word()
    base = Ruleset.local(Denylist.parse(a + "\n")).hash
    assert (
        base == Ruleset.local(Denylist.parse(f"# moved\n{a}\n")).hash
    )  # content, not line numbers
    assert base != Ruleset.local(Denylist.parse(a + "x\n")).hash
    assert (
        base
        != Ruleset.local(
            Denylist.parse(a + "\n"), classes=STRICT - {"person.email"}
        ).hash
    )


@pytest.mark.parametrize(
    "gap",
    [
        "\u200b",
        "\u200d",
        "\ufeff",
        "\u00ad",
        "\u2060",
        "\ufe0f",
        ":",
        "@",
        "\t",
        "wide",
    ],
)
@pytest.mark.parametrize("sealed", [False, True])
def test_literal_folding_and_original_positions(gap: str, sealed: bool) -> None:
    a, b = word(), word()
    wide = "".join(chr(ord(c) + 0xFEE0) for c in a)
    plain = Denylist.parse(f"{a} {b}")
    s = salt()
    rs = (
        Ruleset.ci(SealedDenylist.parse(plain.seal(s)), s)
        if sealed
        else Ruleset.local(plain)
    )
    value = wide + b if gap == "wide" else a + gap + b
    prefix = "x "
    assert deny_positions(rs, prefix + value) == {(1, 3)}
    prefix = "\u200d\u2122e\u0301 "
    spans = rs.spans(prefix + value)
    assert [
        (start, end) for start, end, pid in spans if pid.startswith("denylist:")
    ] == [(len(prefix), len(prefix) + len(value))]
    assert not deny_positions(rs, a + ":\u200b@" + b)
    assert not deny_positions(rs, "x" + a + "\t" + b)


def test_compatibility_fold_when_sealing_and_overlapping_offsets() -> None:
    a = word()
    wide = "".join(chr(ord(c) + 0xFEE0) for c in a)
    plain = Denylist.parse(wide + "\n" + a + "é\n")
    s = salt()
    text = "é " + a + "e\u0301"
    for rs in (
        Ruleset.local(plain),
        Ruleset.ci(SealedDenylist.parse(plain.seal(s)), s),
    ):
        assert sorted((start, end) for start, end, _ in rs.spans(text)) == [
            (2, 2 + len(a)),
            (2, len(text)),
        ]


@pytest.mark.parametrize("old", ["v1", "v2"])
def test_new_seals_require_v3_and_old_seals_require_plaintext(old: str) -> None:
    plain = Denylist.parse(word())
    sealed = plain.seal(salt())
    stale = sealed.replace(" v3 ", f" {old} ", 1)
    with pytest.raises(LeakError) as err:
        SealedDenylist.parse(stale)
    assert err.value.code == "leak_sealed_reseal_from_plaintext"
    assert sealed.startswith("# agent-harness leak-denylist.sealed v3 ")


def both(entries: str, classes: frozenset[str] = STRICT) -> tuple[Ruleset, Ruleset]:
    plain = Denylist.parse(entries)
    key = salt()
    return Ruleset.local(plain, classes=classes), Ruleset.ci(
        SealedDenylist.parse(plain.seal(key)), key, classes=classes
    )


@pytest.mark.parametrize(
    "separator",
    [
        " & ",
        "'",
        ", ",
        " (",
        ". ",
        ' " ',
        "  ",
        "  \t",
        " — ",
        " - ",
        "_",
        "/",
        ":",
        "@",
        "--",
        "__",
        "  +  ",
        "!",
        " \u00a0",
        "・",
        "，",
        "☃",
        " + / ",
        "\u200d",
        "（）",
        "‘",
        "’",
        "“",
        "”",
    ],
)
def test_join_round_trip(separator: str) -> None:
    a, b, c = word(), word(), "北部"
    original = a + separator + b + separator + c
    for rs in both(original):
        for text in (original, original.upper(), a + b + c, f"{a}.{b} {c}"):
            assert deny_positions(rs, "X " + text) == {(1, 3)}


@pytest.mark.parametrize(
    "value",
    [
        "\u0345" * 3,
        "\u0345 alpha",
        "कंपनी एबीसी",
        "café's Στρατος 账号",
        "A.C.M.E. 北部",
        "α (βγ)",
        "عربيَّة ۳",
        "a\u0301, bß",
        "a’bcde",
        'synthetic "private" example',
    ],
)
def test_exact_unicode_entry(value: str) -> None:
    for rs in both(value):
        assert deny_positions(rs, value) == {(1, 1)}


@pytest.mark.parametrize(
    ("join", "alternative"),
    [
        (" & ", "&"),
        (" & ", "  &  "),
        ("'", "’"),
        ("’", "'"),
        ("ʼ", "'"),
        ("‹", "'"),
        ("»", '"'),
        (' " ', "“"),
        ("”", '"'),
        ("-", " — "),
        ("‐", "-"),
        ("–", "−"),
        (". ", "．"),
        (",", "  , "),
    ],
)
def test_corresponding_join(join: str, alternative: str) -> None:
    left, right = word(), word()
    for rs in both(left + join + right):
        value = left.upper() + alternative + right.upper()
        assert deny_positions(rs, value) == {(1, 1)}
        assert not deny_positions(rs, left + '", "' + right)
        for crossed in (left + "  " + right, left + " " + join + " " + right):
            assert not deny_positions(rs, "q" + crossed)
            assert not deny_positions(rs, crossed + "q")


def test_same_fold_different_profiles() -> None:
    a, b, c = word(), word(), word()
    one = a + "&" + b + "(" + c
    two = a + "," + b + ")" + c
    mixed = a + "&" + b + ")" + c
    plain = a + b + c
    assert (
        Ruleset.local(Denylist.parse(one)).hash
        != Ruleset.local(Denylist.parse(two)).hash
    )
    for rs in both("\n".join((plain, one, two, one))):
        for value in (one, two, plain, a + "-" + b + ")" + c):
            assert len(rs.spans(value)) == 1
        assert not rs.spans(mixed)
        assert not rs.spans(a + "(" + b + "&" + c)
        assert not rs.spans(a + "__" + b + c)
        assert not rs.spans(a + "\n" + b + c)
        assert deny_positions(rs, one + "\n" + mixed + "\n" + two) == {(1, 1), (3, 1)}
    assert (
        Ruleset.local(Denylist.parse(plain + "\n" + one)).spans(one)[0][-1]
        == "denylist:L2"
    )


def test_sealed_profiles_are_opaque_and_validated() -> None:
    a, b = word(), word()
    key = salt()
    a_list = Denylist.parse(a + "☃" + b + "\n" + a + "," + b)
    sealed = a_list.seal(key)
    assert "☃" not in sealed and "," not in sealed
    assert len(SealedDenylist.parse(sealed).entries()) == 2
    assert a_list.seal(key) == Denylist.parse(a + "," + b + "\n" + a + "☃" + b).seal(
        key
    )
    assert a_list.seal(key) != Denylist.parse(a + "&" + b).seal(key)
    for broken in (sealed.rstrip()[:-1], sealed + sealed.splitlines()[1] + "\n"):
        with pytest.raises(LeakError, match="leak_sealed_bad_line"):
            SealedDenylist.parse(broken)


@pytest.mark.parametrize(
    "line",
    ["re:a{99999999999999999999}", "re:" + "(" * 1500 + "abc" + ")" * 1500, "—&…"],
)
def test_invalid_line_reports_position_only(line: str) -> None:
    with pytest.raises(LeakError) as err:
        Denylist.parse("# note\n\n" + line)
    assert err.value.detail["line"] == 3 and line not in render(err.value)


def test_literal_width_uses_stream_overlap() -> None:
    value = "abc" + "_" * (OVERLAP_BYTES - 6) + "def"
    prefix = "." * (SEGMENT_BYTES - OVERLAP_BYTES // 2)
    for rs in both(value):
        assert deny_positions(rs, prefix + value) == {(1, len(prefix) + 1)}
    for extra in ("x", "é", "xxx"):
        with pytest.raises(LeakError) as err:
            Denylist.parse("# note\n" + value + extra)
        assert (
            err.value.code == "leak_denylist_entry_too_long"
            and err.value.detail["line"] == 2
        )
        assert err.value.detail["max_bytes"] == OVERLAP_BYTES


def test_long_name_uses_short_prefilter_and_full_mac() -> None:
    literal = "a" * OVERLAP_BYTES
    key = salt()
    sealed = SealedDenylist.parse(Denylist.parse(literal).seal(key))
    assert sealed.q <= 32
    ci = Ruleset.ci(sealed, key, classes=frozenset({"denylist"}))
    assert ci.spans(literal)
    assert not ci.spans(literal[:-1] + "b")


def test_join_tags_are_bound_to_entry_and_offset() -> None:
    a, b, c = word(), word(), word()
    key = salt()

    def tags(name: str) -> str:
        return Denylist.parse(name).seal(key).strip().rsplit(":", 1)[1]

    assert tags(a + "'" + b + c) == tags(a + "’" + b + c)
    assert tags(a + "'" + b + c) != tags(a + b + "'" + c)
    assert tags(a + "'" + b + c) != tags(a + "'" + b + c + "x")


def test_property_mixed_spellings() -> None:
    rng = random.Random(20261212)
    tokens = ["É", "3", "ß", "भारतीय", "東京", "فارسی", "i\u0307", "Κ", "０", "K", "①"]
    joins = [
        ". ",
        "\t ",
        " + ",
        "-",
        "__",
        ":",
        "\u200d",
        " ! ",
        '", "',
        "’",
        "·",
        " （",
    ]
    names: list[str] = []
    for i in range(500):
        name = f"example{i}z"
        for _ in range(rng.randrange(1, 5)):
            name += rng.choice(joins) + rng.choice(tokens)
        names.append(name)
    for rs in both("\n".join(names)):
        assert deny_positions(rs, "\n".join(names)) == {
            (i, 1) for i in range(1, len(names) + 1)
        }


@pytest.mark.parametrize(
    ("entry", "sample", "product", "strict"),
    [
        ("Ana", "ana_id", True, True),
        ("Ana", "getAnaData", True, True),
        ("Ana", "Ana's", True, True),
        ("Ana", "ana42", True, True),
        ("Ana", "3Ana", True, True),
        ("Ana", "analysis", False, True),
        ("Raj", "trajectory", False, True),
        ("Ravi", "gravity", False, True),
        ("acme corp", "acmeCorp", True, True),
        ("acme corp", "acme-corp", True, True),
        ("acme", "acmecorp.com", False, True),
        ("acme*", "acmecorp.com", True, True),
        ("acme*", "preacme", False, True),
        ("*acme", "preacme", True, True),
        ("*acme", "acmecorp.com", False, True),
        ("*acme*", "preacmecorp", True, True),
        ("*acme*", "preac mecorp", False, False),
        ("*acme*", "acme", True, True),
        ("*o'brien", "preo’brien", True, True),
        ("*o'brien", "preo’briens", False, True),
        ("*o'brien", 'o", "brien', False, False),
    ],
)
def test_literal_boundaries(
    entry: str, sample: str, product: bool, strict: bool
) -> None:
    for classes, expected in ((PRODUCT, product), (STRICT, strict)):
        for rs in both(entry, classes):
            assert bool(deny_positions(rs, sample)) == expected, rs.mode


@pytest.mark.parametrize(
    "entry",
    [
        "*",
        "**",
        "***",
        "ac*me",
        "**acme",
        "acme**",
        "* *",
        "* Ana",
        "Ana *",
        "*\tAna*",
        "*Ana\u00a0*",
    ],
)
def test_misplaced_star(entry: str) -> None:
    with pytest.raises(LeakError) as err:
        Denylist.parse("# note\n\n" + entry)
    assert err.value.code == "leak_denylist_bad_star"
    assert err.value.detail == {"line": 3}


def test_literal_stars_are_bound_to_the_same_spelling() -> None:
    for rs in both("*acme\nacme*", PRODUCT):
        assert rs.spans("preacme") and rs.spans("acmecorp")
        assert not rs.spans("preacmecorp")
    for rs in both("*ac,me\nac&me*", PRODUCT):
        assert rs.spans("preac,me") and rs.spans("ac&mes")
        assert not rs.spans("preac&me") and not rs.spans("ac,mes")
    key = salt()
    plain = Denylist.parse("acme\nacme*\n*acme\n*acme*")
    sealed = plain.seal(key)
    assert "*" not in sealed and "acme" not in sealed
    assert len(SealedDenylist.parse(sealed).entries()) == 4
    assert Ruleset.local(Denylist.parse("re:acme.*")).spans("acme")

    def hashes(entry: str) -> set[str]:
        names = Denylist.parse(entry)
        sealed = SealedDenylist.parse(names.seal(key))
        return {
            Ruleset.local(names, classes=PRODUCT).hash,
            Ruleset.ci(sealed, key, classes=PRODUCT).hash,
        }

    assert (
        len(
            set[str]().union(
                *(hashes(entry) for entry in ("acme", "*acme", "acme*", "*acme*"))
            )
        )
        == 8
    )


def test_product_boundaries_follow_identity_archive_and_binary() -> None:
    import io
    import zipfile

    from harness_core.leak.git import scan_identity

    for classes in (STRICT, PRODUCT):
        for rs in both("Ana", classes):
            for text in ("analysis", "ana_id", "Ana"):
                expected = text != "analysis" or classes == STRICT
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as archive:
                    archive.writestr("note", text)
                for result in (
                    scan_identity(rs, text, "", identity=None),
                    scan_identity(rs, "", text + "@example.org", identity=None),
                    scan_text(rs, buffer.getvalue()),
                    scan_text(rs, b"\0" * 20 + text.encode() + b"\0"),
                ):
                    assert any(h.is_denylist for h in result.hits) == expected
                assert not scan_identity(rs, text, "", identity=(text, "")).hits


@pytest.mark.parametrize("size", [1, 1000])
def test_one_pass_for_literal_edges(size: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.leak.ac import Automaton

    calls: list[int] = []
    find = Automaton.find

    def counted(self: Automaton, data: bytes) -> list[tuple[int, int]]:
        calls.append(len(data))
        return find(self, data)

    monkeypatch.setattr(Automaton, "find", counted)
    rules = Ruleset.local(
        Denylist.parse("\n".join(f"acme{i}*" for i in range(size))), classes=PRODUCT
    )
    assert rules.spans("acme0 corp")
    assert calls == [9]


def test_product_segment_edges_do_not_create_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.leak import text

    # A name cut flush with the right edge, then with the left overlap edge.
    monkeypatch.setattr(text, "SEGMENT_BYTES", 128)
    monkeypatch.setattr(text, "OVERLAP_BYTES", 32)
    for rs in both("Ana", PRODUCT):
        for start in (96, 125):
            left, right = ("x", ".") if start == 96 else (".", "x")
            assert not deny_positions(rs, left * start + "ana" + right * 140)
            assert deny_positions(rs, "." * start + "ana." + "x" * 140) == {
                (1, start + 1)
            }


def test_binary_read_edges_do_not_create_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.leak import scan

    monkeypatch.setattr(scan, "SEGMENT_BYTES", 128)
    monkeypatch.setattr(scan, "OVERLAP_BYTES", 32)
    for rs in both("Ana", PRODUCT):
        for start in (224, 253):
            left, right = (b"x", b".") if start == 224 else (b".", b"x")
            data = b"\0" + left * (start - 1) + b"ana" + right * 140
            assert not scan_text(rs, data).hits
            data = b"\0" + b"." * (start - 1) + b"ana." + b"x" * 140
            assert [h.col for h in scan_text(rs, data).hits] == [start + 1]
        data = b"\0" * 255 + b"ana\0"
        assert [h.col for h in scan_text(rs, data).hits] == [256]


@pytest.mark.parametrize(
    ("entry", "sample", "expected"),
    [
        ("Ana", "mañana", False),
        ("Ana", "Anaïs", False),
        ("José", "joséphine", False),
        ("René", "Renée", False),
        ("Ali", "Alişan", False),
        ("Ana", "anaЖена", True),
        ("Ana", "anaжена", False),
        ("Ana", "anaЖ", True),
        ("Ana", "anaЖΩ", True),
        ("José", "getJoséName", True),
        ("José", "HTTPJosé", True),
        ("Иван", "имяИванТекст", True),
        ("Иван", "Иванович", False),
        ("Иван", "Иван٣", True),
        ("Ana", r"…\nana said", True),
        ("Ana", r"\tana", True),
        ("Ana", r"\rana", True),
        ("Ana", r"\analysis", False),
        ("Ana Maria", r"\nana maria", True),
        ("Ana Maria", "mañana maria", False),
        ("Ana Maria", "ana mariaïs", False),
        ("Жан Поль", "имяЖан ПольИмя", True),
        ("李小龙", "用户李小龙先生", True),
        ("あいう", "かなあいうえお", True),
        ("アイウ", "カナアイウエオ", True),
        ("가나다", "한국가나다라", True),
        ("สมชาย", "คุณสมชายครับ", True),
        ("ກຂຄ", "ລກຂຄມ", True),
        ("កខគ", "បកខគង", True),
        ("ကခဂ", "စကခဂတ", True),
        ("*Ana", "mañana", True),
        ("Ana*", "Anaïs", True),
    ],
)
def test_product_unicode_edges(entry: str, sample: str, expected: bool) -> None:
    for rules in both(entry, PRODUCT):
        assert bool(deny_positions(rules, sample)) == expected


def test_product_edges_keep_strict_tokens() -> None:
    from harness_core.leak.text import token_count

    for entry, sample in (
        ("Ana", "mañana"),
        ("José", "joséphine"),
        ("李小龙", "用户李小龙先生"),
    ):
        for rules in both(entry):
            assert deny_positions(rules, sample)
    assert token_count("José") == 2 and token_count("李小龙") == 1
