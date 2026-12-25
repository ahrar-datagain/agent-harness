"""What a person gives once is used by its name, by whoever may, and is never shown."""

import base64
import html
import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from harness_cli import main
from harness_core import (
    actor,
    creds,
    files,
    masked,
    paths,
    vault,
    vault_list,
    vault_store,
)
from harness_core.errors import HarnessError

VALUE = "Invented+Pass/77 é!"
ME = vault.Who("claude", "thread-1", "one", "shop")


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    be(monkeypatch)
    return paths.resolve()


def be(monkeypatch: pytest.MonkeyPatch, **who: str) -> None:
    def me(conf: paths.HarnessPaths) -> vault.Who:
        return ME._replace(**who)

    monkeypatch.setattr(vault, "who", me)


def settings(conf: paths.HarnessPaths, text: str) -> None:
    conf.ensure_config_dir(conf.vault_toml.parent)
    conf.vault_toml.write_text(text)


def typed(password: str) -> dict[str, str]:
    return {"user": "cloud@example.org", "password": password}


def give(
    conf: paths.HarnessPaths, name: str = "shop-admin", **more: Any
) -> dict[str, Any]:
    said: dict[str, Any] = {
        "kind": "test-account",
        "what": "the shop's test site",
        "fields": typed(VALUE),
        "shown": ["user"],
    }
    return vault.give(conf, name, **said | more)


def lies(conf: paths.HarnessPaths) -> int:
    """How many values this machine holds, as the vault or as copies."""
    return sum(len(vault_store.ids(conf, box)) for box in ("values", "copies"))


def refused(code: str) -> Any:
    return pytest.raises(HarnessError, match=f"^{code}$|code={code}\\b|{code}")


SHOW = "import os, sys; v = os.environ['X']; "


def test_a_value_is_used_and_nothing_of_ours_holds_it(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    give(conf)
    code = SHOW + "print('got', v == sys.argv[1]); sys.exit(7)"
    place = [vault.Place("X", "password")]
    command = [sys.executable, "-c", code, VALUE]
    assert vault.run(conf, "shop-admin", command, place, limit=20) == 7
    assert "got True" in capfd.readouterr().out
    every = [*conf.state.rglob("*"), *conf.keys_dir.parent.rglob("*")]
    for file in (one for one in every if one.is_file()):
        assert VALUE.encode() not in file.read_bytes(), file
        assert file.stat().st_mode & 0o077 == 0, file
    [row] = vault.entries(conf)
    assert VALUE not in json.dumps(row, ensure_ascii=False)
    assert (row["used_by"], row["uses"], row["used_on"]) == ("claude", 1, "one")
    assert vault.read(conf, "shop-admin") == {"user": "cloud@example.org"}


@pytest.mark.parametrize("to", ["stdout", "stderr"])
def test_what_a_command_prints_is_masked_in_every_known_spelling(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str], to: str
) -> None:
    give(conf)
    code = SHOW + (
        "import base64, json, urllib.parse as u, time\n"
        "b = base64.b64encode\n"
        "all_ = [v, json.dumps(v), json.dumps(v, ensure_ascii=False), u.quote(v), u.quote(v, safe=''), u.quote_plus(v)]\n"
        "all_ += [b(('x' * n + ':' + v + '\\n').encode()).decode() for n in range(4)]\n"
        "all_ += [v.encode().hex(), v.encode().hex().upper()]\n"
        f"for one in all_: print('<' + one + '>', file=sys.{to})\n"
        f"for sign in v: sys.{to}.write(sign); sys.{to}.flush(); time.sleep(0.002)\n"
        f"print('end', file=sys.{to})"
    )
    vault.run(conf, "shop-admin", [sys.executable, "-c", code], [vault.Place("X", "password")], limit=20)  # fmt: skip
    said = getattr(capfd.readouterr(), "out" if to == "stdout" else "err")
    assert said.count("[vault value removed]") == 13 and said.endswith("end\n")
    for part in masked.spellings(VALUE):
        assert part.decode() not in said


def test_a_mask_holds_back_only_what_can_still_be_the_value() -> None:
    mask = masked.Mask(["abcab", "abcabXYZ"])
    assert mask.feed(b"one two") == b"one two"
    assert mask.feed(b" abc") == b" "
    # It is the shorter value already, and can become the longer one.
    assert mask.feed(b"ab") == b""
    assert mask.feed(b"XYZ!") == masked.NOTE + b"!"
    assert mask.feed(b"abcab") == b""
    assert mask.end() == masked.NOTE
    assert masked.Mask([]).feed(b"as it is") == b"as it is"


def test_a_part_that_waits_too_long_goes_as_a_note_and_the_rest_is_still_known() -> None:  # fmt: skip
    token = "".join(f"Tok{n:02}en-" for n in range(8))
    mask = masked.Mask([token])
    assert mask.feed(b"see:\n" + token[:30].encode() + b"\n") == b"see:\n"
    assert mask.line_waits and mask.line() == masked.NOTE + b"\n"
    assert not mask.line_waits and mask.line() == b""
    assert mask.feed(token[30:].encode() + b"\nend\n") == masked.NOTE + b"\nend\n"
    # In narrow lines the first one is too short to know it by. The others are not.
    out = b""
    for at in range(0, 64, 10):
        out += mask.feed(token[at : at + 10].encode() + b"\n") + mask.line()
    assert out.startswith(token[:10].encode() + b"\n" + masked.NOTE)
    assert token[10:18].encode() not in out and token[-8:].encode() not in out
    # What only looked like it goes on as it is.
    assert mask.feed(token[:30].encode() + b"\n") + mask.line() == masked.NOTE + b"\n"
    assert mask.feed(b"something else\n") == b"something else\n"
    assert mask.feed(token[:9].encode() + b"\n") + mask.line() == token[:9].encode() + b"\n"  # fmt: skip
    assert mask.feed(b"something else\n") == b"something else\n"
    # And where the stream ends in the middle of it.
    assert mask.feed(b"x " + token[:30].encode()) + mask.end() == b"x " + masked.NOTE


def test_a_whole_answer_of_a_site_is_cleaned() -> None:
    value = 'a<b&"c"-Invented'
    page = f"<p>{html.escape(value)}</p> you typed {value}, {json.dumps(value)}"
    said = masked.clean(page, [value])
    assert said.count("[vault value removed]") == 3 and "Invented" not in said
    assert masked.clean("nothing of it", [value]) == "nothing of it"


def _by_number(value: str, signs: str, shape: str) -> str:
    return "".join(shape.format(ord(one)) if one in signs else one for one in value)


def _in_pages(value: str) -> list[str]:
    """What web pages, programs and shells make of it, each written out by hand here."""
    percent = "".join(f"%{b:02X}" if chr(b) in "+/\"<>& '`=;" or b > 127 else chr(b) for b in value.encode())  # fmt: skip
    script = percent.replace("%27", "'")
    return [
        script,
        script.replace("%20", "+"),
        percent,
        percent.lower()
        if value == value.lower()
        else re.sub("%..", lambda m: m[0].lower(), percent),  # fmt: skip
        json.dumps(value).replace("/", "\\/"),
        json.dumps(json.dumps(value)),
        # A script with single quotes, which writes only those as a number.
        _by_number(value.replace("\\", "\\\\"), "'", "\\x{:02x}"),
        json.dumps(value)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e"),  # fmt: skip
        html.escape(value).replace("&#x27;", "&#39;"),
        html.escape(value).replace("&#x27;", "&#039;").replace("&quot;", "&#34;"),
        html.escape(value).replace("&#x27;", "&apos;"),
        *(
            _by_number(value, signs, shape)
            for signs in ("&<>\"'", "&<>\"'/", "&<>\"'+")
            for shape in ("&#{};", "&#x{:x};", "&#x{:X};")
        ),
        html.escape(value)
        .replace("&quot;", "&#x22;")
        .replace("/", "&#x2F;")
        .replace("`", "&#x60;")
        .replace("=", "&#x3D;"),
        html.escape(value)
        .replace("&quot;", "&#34;")
        .replace("&#x27;", "&#39;")
        .replace("+", "&#43;"),
        json.dumps(value)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("'", "\\u0027"),
        '"' + _by_number(value, "&<>\"'", "\\u{:04X}") + '"',
        '"' + _by_number(value, "&<>\"'+`", "\\u{:04X}") + '"',
        '"' + _by_number(value, "\\&<>\"'=;`-", "\\u{:04X}") + '"',
        repr(value),
        repr(value.encode()),
        shlex.quote(value),
        value.replace("'", "'\\''"),
        value.replace("'", "''"),
        *(
            _by_number(value, "&<>\"'", shape)
            for shape in ("&#X{:X};", "&#x{:04x};", "&#x{:04X};")
        ),
        html.escape(html.escape(value)),
        html.escape(html.escape(value).replace("&#x27;", "&#39;")),
        *(
            _by_number(value, signs, shape)
            for signs in ("'", "/", "'\"/")
            for shape in ("\\x{:02x}", "\\x{:02X}", "\\u{:04x}")
            if '"' not in value and "\\" not in value and value.isascii()
        ),
    ]


@pytest.mark.parametrize("value", [VALUE, "Inv'Pass\"<>&99", "inv(ented)*~'x y/z", "p@5s", "Inv'a+b=c`d;<e>-f/g&\"h"])  # fmt: skip
def test_what_a_page_or_a_program_makes_of_it_is_masked(value: str) -> None:
    for text in _in_pages(value):
        said = masked.clean(f"before {text} after", [value])
        assert "[vault value removed]" in said, text
        assert re.fullmatch(r"before \W*(b\W)?\[vault value removed\]\W* after", said), text  # fmt: skip


def test_a_short_value_and_a_broken_line_are_masked_in_base64() -> None:
    for n in range(3):
        value = "Inv" + "?" * 6 + ">" * 6
        wide = base64.b64encode(b"u" * n + b":" + value.encode()).decode()
        assert "+" in wide and "/" in wide
        for text in (wide, wide.replace("+", "-").replace("/", "_"), quote(wide, safe=""), quote(wide, safe="").replace("%2B", "%2b").replace("%2F", "%2f")):  # fmt: skip
            assert len(masked.clean(text, [value]).replace("[vault value removed]", "")) <= 12, text  # fmt: skip
    # Twice, as a store does it with what is one already, and as Windows writes a command.
    for value in ("Invented+Pass/77 é!", "p@5s"):
        for inner in (base64.b64encode(value.encode()), value.encode("utf-16-le")):
            for before in (b"", b"x", b"xy"):
                text = base64.b64encode(before + inner).decode()
                left = masked.clean(text, [value])
                assert len(left.replace("[vault value removed]", "")) <= 8, text
    basic = base64.b64encode(b"u:p@5s").decode()
    assert basic[3:7] not in masked.clean(f"Basic {basic}", ["p@5s"])
    token = "".join(f"Tok{n:02}en-" for n in range(12))
    wide = base64.encodebytes(token.encode()).decode()
    assert wide.count("\n") == 2
    for text in (
        wide,
        wide.replace("\n", "\r\n  "),
        "\n".join([token[:50], token[50:]]),
    ):
        mask = masked.Mask([token])
        pieces = [mask.feed(text[n : n + 7].encode()) for n in range(0, len(text), 7)]
        said = b"".join([*pieces, mask.end()]).decode()
        assert said.strip() in ("[vault value removed]", "[vault value removed]=")
    # A line that could go on in the next one waits for it a moment, and not for ever.
    mask = masked.Mask([token])
    assert mask.feed(b"ready T\n") == b"ready " and mask.line_waits
    assert mask.line() == b"T\n" and not mask.line_waits
    assert mask.feed(b"ready T") == b"ready " and not mask.line_waits
    # The ordinary text around it keeps its lines.
    text = f"one\n  two\n{token[:50]}\n{token[50:]}\nthree\n"
    assert masked.clean(text, [token]) == "one\n  two\n[vault value removed]\nthree\n"


def test_a_value_whose_lines_come_with_pauses_is_masked(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    token = "".join(f"Tok{n:02}en-" for n in range(24))
    give(conf, "long", kind="service-key", fields={"key": token}, shown=[])
    code = SHOW + (
        "import base64, time\n"
        "print('begin', flush=True)\n"
        "for line in base64.encodebytes(v.encode()).decode().splitlines():\n"
        "    print(line, flush=True); time.sleep(0.5)\n"
        "print('end')"
    )
    vault.run(conf, "long", [sys.executable, "-c", code], [vault.Place("X")], limit=20)
    said = capfd.readouterr().out
    wide = base64.b64encode(token.encode()).decode()
    assert not any(wide[n : n + 12] in said for n in range(len(wide) - 12))
    assert said.startswith("begin\n[vault value removed]\n") and said.endswith("\nend\n")  # fmt: skip


def test_a_long_output_is_read_as_fast_as_it_comes() -> None:
    body = "\n".join(base64.b64encode(os.urandom(48)).decode() for _ in range(40))
    edge = "-----{} OPENSSH " + "PRIVATE KEY-----"
    key = f"{edge.format('BEGIN')}\n{body}\n{edge.format('END')}\n"
    mask, line = masked.Mask([key]), b"an ordinary line of a program that builds something\n"  # fmt: skip
    data = line * (1 << 16 // len(line))
    before = time.monotonic()
    for _ in range(16):
        mask.feed((line * 1300)[: 1 << 16])
    assert time.monotonic() - before < 8, len(data)
    # Something that repeats itself is let go at some time.
    mask = masked.Mask(["aaaa"])
    out = b"".join(mask.feed(b"a" * 60_000) for _ in range(6))
    assert masked.NOTE in out and b"aaaa" not in out + mask.end()


def test_a_key_of_many_lines_is_masked_line_by_line() -> None:
    key = "-----BEGIN X-----\n" + "\n".join("AbC9" * 12 for _ in range(3)) + "\n-----END X-----\n"  # fmt: skip
    mask = masked.Mask([key])
    said = mask.feed(b"  | " + b"AbC9" * 12 + b"\n") + mask.end()
    assert b"AbC9" not in said


def test_who_may_and_for_which_project(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    give(conf, "mail-key", kind="service-key", fields={"key": VALUE}, shown=[])
    be(monkeypatch, project="other")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE and VALUE not in repr(entry)
    with refused("vault_other_project"), vault.using(conf, "mail-key", what="look"):
        pass
    # Whoever the owner has not left out may use it, and a file can leave out one of them.
    be(monkeypatch, agent="codex")
    assert len(vault.entries(conf)) == 2
    settings(conf, 'users = ["claude"]\n')
    for what in (vault.entries, vault.uses):
        with refused("vault_not_for_you"):
            what(conf)
    with refused("vault_not_for_you"), vault.using(conf, "shop-admin", what="look"):
        pass
    settings(conf, 'users = ["codex"]\n')
    assert len(vault.entries(conf)) == 2
    be(monkeypatch)
    with refused("vault_not_for_you"):
        vault.entries(conf)


def test_a_wrong_password_is_tried_once_and_the_next_one_works(
    conf: paths.HarnessPaths,
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        give(conf, fields=typed("Newer-Invented-1"))
        entry.worked(False)
    # It was the older value that didn't work, not the one that came meanwhile.
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        assert entry.fields["password"] == "Newer-Invented-1"
        entry.worked(False)
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="sign-in"):
        pass
    assert vault.entries(conf)[0]["broken_at"]
    assert [row["worked"] for row in vault.uses(conf, "shop-admin")] == [0, 0]
    give(conf)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        entry.worked(True)
    assert vault.entries(conf)[0]["worked_at"]


def test_the_older_value_stays_for_a_week(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = typed("First-Invented-1")
    give(conf, fields=first)
    give(conf)
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields == first and entry.version == 1
    # Whoever went back by mistake goes the same way again.
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE and entry.version == 2
    give(conf, fields=typed("Third-Invented-3"))
    assert lies(conf) == 3
    later = time.time() + vault_list.OLDER_S + 5
    monkeypatch.setattr("harness_core.vault.time.time", lambda: later)
    with refused("vault_no_older"):
        vault.back(conf, "shop-admin")
    give(conf, "another")
    assert lies(conf) == 2


def test_taken_out_means_gone(conf: paths.HarnessPaths) -> None:
    give(conf)
    give(conf)
    vault.take_out(conf, "shop-admin")
    assert vault.entries(conf) == []
    assert lies(conf) == 0
    assert vault.uses(conf)[0]["what"] == "taken out"
    with refused("vault_unknown"), vault.using(conf, "shop-admin", what="look"):
        pass


def test_a_store_that_lost_the_value_says_so_and_can_be_repaired(
    conf: paths.HarnessPaths,
) -> None:
    give(conf)
    vault_store.gone(conf, "values", vault_store.ids(conf, "values"))
    with refused("vault_value_lost"), vault.using(conf, "shop-admin", what="look"):
        pass
    give(conf)
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE


def test_harness_creds_has_no_way_to_it(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    give(conf)
    assert main(["creds", "list"]) == 0
    assert json.loads(capfd.readouterr().out)["credentials"] == []
    [id_] = vault_store.ids(conf, "values")
    for name in ("shop-admin", "vault:shop-admin:1", id_):
        assert main(["creds", "exec", name, "--env", "X", "--", "env"]) != 0
        main(["creds", "delete", name])
    main(["creds", "prune"])
    said = capfd.readouterr()
    assert VALUE not in said.out + said.err
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE


@pytest.mark.parametrize(
    ("code", "more"),
    [
        ("vault_name", {"name": "Shop Admin"}),
        ("vault_name", {"name": "../x"}),
        ("vault_kind", {"kind": "password"}),
        ("vault_not_ready", {"kind": "release-key"}),
        ("vault_not_ready", {"kind": "live-sign-in"}),
        ("vault_fact_hidden", {"kind": "fact"}),
        ("vault_hidden", {"shown": ["user", "password"]}),
        ("vault_field", {"shown": ["pin"]}),
        ("vault_empty", {"fields": {"user": "a", "password": " \n"}}),
        ("vault_too_large", {"fields": {"user": "a", "password": "x" * 70_000}}),
        ("vault_short", {"fields": {"user": "a", "password": "abc"}}),
        ("vault_what", {"what": " "}),
        ("vault_value_in_words", {"what": f"the shop, {VALUE}"}),
        ("vault_page", {"page": "http://example.org/login"}),
        ("vault_page", {"page": "https://" + "name:word" + "@example.org"}),
        ("vault_page", {"page": "https://"}),
        ("vault_page", {"page": "javascript:alert(1)"}),
    ],
)
def test_what_is_refused_leaves_nothing(
    conf: paths.HarnessPaths, code: str, more: dict[str, Any]
) -> None:
    with refused(code):
        give(conf, **more)
    assert vault.entries(conf) == []
    assert lies(conf) == 0


def test_a_hidden_value_never_comes_under_a_name_that_may_be_read(
    conf: paths.HarnessPaths,
) -> None:
    give(conf)
    for more in (
        {"kind": "fact", "field": "user"},
        {"field": "user"},
        {"kind": "fact", "texts": {"password": "x"}},
        {"kind": "fact", "field": "pin", "texts": {"pin": "x"}},
    ):
        with refused("vault_field_taken"):
            vault.sort(conf, "shop-admin", "other", **more)  # pyright: ignore[reportArgumentType]
        with refused("vault_field_taken"):
            vault.sort(conf, "shop-admin", "shop-admin", **more)  # pyright: ignore[reportArgumentType]
    vault.sort(conf, "shop-admin", "other", field="pin", texts={"user": "b"})
    assert vault.read(conf, "other") == {"user": "b"}
    with refused("vault_unknown near=other"):
        vault.read(conf, "shop-admin")
    with refused("vault_unknown near=other"):
        vault.read(conf, "othr")


def test_only_a_person_opens_it_to_more(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    key: dict[str, Any] = {"kind": "service-key", "fields": {"key": VALUE}, "shown": []}
    give(conf, **key)
    with refused("vault_loosened"):
        give(conf, **key, projects=["shop", "other"])
    with refused("vault_loosened"):
        give(conf, **key | {"kind": "unsorted"})
    be(monkeypatch, agent="shell")
    give(conf, **key, projects=["shop", "other"])
    assert vault.entries(conf)[0]["projects"] == ["other", "shop"]


def test_a_new_password_leaves_the_rest_as_it_was(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = "https://shop.example/login"
    be(monkeypatch, agent="shell")
    both: dict[str, Any] = {"fields": typed(VALUE) | {"pin": "In-Pin"}, "page": page}
    give(conf, kind="unsorted", projects=["shop", "other"], **both)
    be(monkeypatch)
    new = typed("Second-Invented-2")
    del new["user"]
    with pytest.raises(HarnessError) as caught:
        vault.give(conf, "shop-admin", fields=new)
    assert (caught.value.code, caught.value.detail["field"]) == ("vault_missing", "pin")
    vault.give(conf, "shop-admin", fields=new | {"pin": "In-Pin-2"})
    [row] = vault.entries(conf)
    assert (row["kind"], row["what"]) == ("unsorted", "the shop's test site")
    assert row["projects"] == ["other", "shop"]
    assert row["fields"] == {"password": True, "pin": True, "user": False}
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.page == page and entry.fields["user"] == "cloud@example.org"
        assert entry.fields["password"] == "Second-Invented-2"


def test_an_older_password_comes_back_with_its_own_page(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    be(monkeypatch, agent="shell")
    give(conf, page="https://old.example/login")
    give(conf, page="https://new.example/login", fields=typed("Second-Invented-2"))
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.page == "https://old.example/login"
        assert entry.fields["password"] == VALUE


def test_whoever_only_says_what_it_is_gives_no_new_value(
    conf: paths.HarnessPaths,
) -> None:
    """A site has refused it. Another page, kind or name does not make a password right."""
    give(conf, chat=True)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        entry.worked(False)
    [before] = vault.entries(conf)
    vault.sort(conf, "shop-admin", "shop-admin", page="https://other.example/login")
    vault.sort(conf, "shop-admin", "shop-admin", what="the other shop")
    [row] = vault.entries(conf)
    assert (row["n"], row["broken_at"], row["at"]) == (1, before["broken_at"], before["at"])  # fmt: skip
    assert (row["page"], row["what"], row["chat"]) == ("https://other.example/login", "the other shop", 1)  # fmt: skip
    vault.sort(conf, "shop-admin", "other-shop")
    with refused("vault_broken"), vault.using(conf, "other-shop", what="x"):
        pass
    assert len(vault_store.ids(conf, "values")) == 1
    # The same password given once more is a new one: somebody can have changed it back on the site.
    give(conf, "other-shop")
    with vault.using(conf, "other-shop", what="x") as entry:
        assert entry.version == 2


def test_a_late_yes_does_not_bring_back_what_is_broken(
    conf: paths.HarnessPaths,
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="slow") as slow:
        with vault.using(conf, "shop-admin", what="quick") as quick:
            quick.worked(False)
        slow.worked(True)
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="next"):
        pass


def test_who_asks_is_read_from_the_program_that_runs_it(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    repo = tmp_path / "shop"
    repo.mkdir()
    git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.org", "-C"]
    empty = [*git, str(repo), "commit", "-q", "--allow-empty", "-m", "x"]
    tree = [*git, str(repo), "worktree", "add", "-q", str(tmp_path / "elsewhere")]
    for one in (["git", "init", "-q", str(repo)], empty, tree):
        subprocess.run(one, check=True, timeout=20)
    for key in actor.AGENT_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)
    seen: dict[str, str] = {}
    for sign, agent in (
        ("", "shell"),
        ("CLAUDECODE", "claude"),
        ("CODEX_THREAD_ID", "codex"),
        ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
        ("T3CODE_THREAD_ID", "t3"),
    ):
        with monkeypatch.context() as patch:
            patch.chdir(tmp_path / "elsewhere")
            if sign:
                patch.setenv(sign, "x")
            me = vault.who(conf)
        assert (me.agent, me.project.partition("#")[0]) == (agent, "shop"), sign
        assert me.machine == socket.gethostname()
        seen[agent] = me.thread
    assert seen["t3"] == "x"
    # Claude started by Codex is Codex here, so it gets nothing.
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CODEX_THREAD_ID", "x")
    assert vault.who(conf).agent == "codex"

    def called(state: Path) -> str:
        return "called-by-others"

    monkeypatch.setattr("harness_core.neighbours.name_here", called)
    assert vault.who(conf).machine == "called-by-others"


def test_what_a_stolen_machine_has_used_is_whole(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("early", "often"):
        give(conf, name)
        for _ in range(4):
            with vault.using(conf, name, what="look"):
                pass
    be(monkeypatch, machine="two")
    with vault.using(conf, "often", what="look"):
        pass
    rows, others = vault.used_on(conf, "one")
    assert [(row["name"], row["uses"]) for row in rows] == [("often", 4), ("early", 4)]
    assert others == []
    assert vault.used_on(conf, "gone") == ([], ["one", "two"])


def test_many_at_once_lose_nothing(conf: paths.HarnessPaths) -> None:
    wrong: list[BaseException] = []

    def one(at: int) -> None:
        try:
            give(conf, fields={"user": "a", "password": f"Invented-Number-{at}"})
            with vault.using(conf, "shop-admin", what="look") as entry:
                assert entry.fields["password"].startswith("Invented-Number-")
        except BaseException as exc:
            wrong.append(exc)

    threads = [threading.Thread(target=one, args=(at,)) for at in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not wrong
    assert vault.entries(conf)[0]["n"] == 6 and len(vault.uses(conf)) == 6


@pytest.mark.parametrize(("many", "first"), [(12, False), (20, True)])
def test_many_programs_at_once_get_what_they_ask_for(
    conf: paths.HarnessPaths, tmp_path: Path, many: int, first: bool
) -> None:
    """On two cores, and also where all of them are the first ones that ever use it."""
    if not first:
        give(conf)
    code = (
        "import os, sys, time, pathlib\n"
        "if hasattr(os, 'sched_setaffinity'): os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])\n"
        "from harness_core import paths, vault\n"
        "at, go = int(sys.argv[1]), pathlib.Path(sys.argv[2])\n"
        "conf = paths.resolve()\n"
        "vault.who = lambda conf: vault.Who('claude', 't', 'one', 'shop')\n"
        "print('ready', flush=True)\n"
        "while not go.exists(): time.sleep(0.01)\n"
        "for n in range(3):\n"
        "    vault.give(conf, f'of-{at}', kind='service-key', what='x', fields={'key': f'Invented-{at}-{n}'})\n"
        "    vault.entries(conf)\n"
        "    with vault.using(conf, f'of-{at}', what='look') as entry:\n"
        "        assert entry.fields == {'key': f'Invented-{at}-{n}'}\n"
        "        entry.worked(True)\n"
    )
    env = os.environ | {"PYTHONPATH": ":".join(p for p in sys.path if p)}
    all_ = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(n), str(tmp_path / "go")],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for n in range(many)
    ]
    for one in all_:
        assert one.stdout and one.stdout.readline() == "ready\n"
    before = time.monotonic()
    (tmp_path / "go").touch()
    assert [one.communicate(timeout=60)[1] for one in all_] == [""] * many
    assert time.monotonic() - before < 30
    known = 0 if first else 1
    assert len(vault.entries(conf)) == many + known and lies(conf) == 3 * many + known


def test_a_look_waits_for_nobody_who_writes(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    monkeypatch.setattr(vault_store, "BUSY_S", 0.1)
    with sqlite3.connect(
        conf.state / "vault/vault.sqlite3", isolation_level=None
    ) as db:
        db.execute("BEGIN IMMEDIATE")
        assert len(vault.entries(conf)) == 1 and vault.uses(conf) == []
        with pytest.raises(sqlite3.OperationalError):
            give(conf)
        db.execute("ROLLBACK")
    db.close()


def test_the_list_costs_the_same_with_a_thousand(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[str] = []
    real = files.open_sqlite

    def counted(path: Path, **more: Any) -> sqlite3.Connection:
        db = real(path, **more)
        db.set_trace_callback(said.append)
        return db

    give(conf)
    monkeypatch.setattr(files, "open_sqlite", counted)
    vault.entries(conf)
    one = len(said)
    with sqlite3.connect(conf.state / "vault" / "vault.sqlite3") as db:
        db.execute("""WITH RECURSIVE k(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM k WHERE i < 999)
            INSERT INTO entries SELECT 'more-' || i, kind, what, projects, 1 FROM k, entries""")  # fmt: skip
        db.execute("""INSERT INTO given(name, n, id, page, fields, at, agent, thread, machine, chat, mark, broken_at, until)
            SELECT e.name, 1, e.name, '', g.fields, 1, 'a', 't', 'm', 0, '', 0, 0 FROM entries e, given g WHERE e.name LIKE 'more-%'""")  # fmt: skip
        db.execute("""INSERT INTO uses(ref, name, n, at, agent, thread, machine, project, what)
            SELECT name, name, 1, 1, 'a', 't', 'm', 'p', 'w' FROM entries""")  # fmt: skip
    db.close()
    said.clear()
    assert len(vault.entries(conf)) == 1000 and len(said) == one


@pytest.mark.parametrize(
    "text",
    [
        "keeper",
        "[vault]\nkeeper = 'x'",
        "keper = 'x'",
        "keeper = 'nowhere'",
        "users = ['cloude']",
        "users = 'claude'",
    ],
)
def test_a_wrong_setting_opens_nothing(conf: paths.HarnessPaths, text: str) -> None:
    settings(conf, text)
    with refused("vault_settings"):
        vault.entries(conf)


def _keeper(conf: paths.HarnessPaths, tmp_path: Path, script: str) -> None:
    """Another machine, as far as this one can see: a program in place of ssh runs what it is told in another home, where
    `harness` does what `script` says. With a file `off` there, that machine does not answer."""
    far = tmp_path / "there"
    for at, text in (
        (tmp_path / "bin/ssh", f"[ -e {far}/off ] && exit 255\nfor last; do :; done\necho 'Welcome!'\nHOME={far} exec /bin/sh -c \"$last\""),
        (far / ".local/bin/harness", script),
    ):  # fmt: skip
        at.parent.mkdir(parents=True)
        at.write_text(f"#!/bin/sh\n{text}\n")
        at.chmod(0o700)
    row = "[machines.keeper]\nssh = 'k'\nfolder = '~/x'\npython = 'p'\nuv = 'u'\ncheckouts = []\n"
    settings(conf, "keeper = 'keeper'\n")
    conf.host_toml.write_text(row)


@pytest.fixture
def there(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The other machine's folder."""
    there = tmp_path / "there"
    code = "from harness_core import vault; vault.answer()"
    src = ":".join(p for p in sys.path if p)
    _keeper(conf, tmp_path, f"cd / && XDG_CONFIG_HOME={there}/config XDG_STATE_HOME={there}/state PYTHONPATH={src} exec {sys.executable} -B -c '{code}'")  # fmt: skip
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    return there


def test_another_machine_keeps_it(
    conf: paths.HarnessPaths, there: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        assert entry.fields["password"] == VALUE
        entry.worked(True)
    [row] = vault.entries(conf)
    assert (row["used_on"], row["used_by"], bool(row["worked_at"])) == ("one", "claude", True)  # fmt: skip
    assert not (conf.state / "vault" / "vault.sqlite3").exists()
    assert (there / "state/agent-harness/vault/vault.sqlite3").exists()
    be(monkeypatch, agent="codex")
    assert vault.entries(conf)
    be(monkeypatch)
    with refused("vault_unknown"):
        vault.take_out(conf, "nothing")
    vault.take_out(conf, "shop-admin")
    assert vault.entries(conf) == []
    assert lies(conf) == 0


def test_a_test_account_goes_on_while_the_keeper_is_silent_and_a_key_does_not(
    conf: paths.HarnessPaths, there: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    give(conf, "mail-key", kind="service-key", fields={"key": VALUE}, shown=[])
    fact = {"kind": "fact", "fields": {"number": "4711"}, "shown": ["number"]}
    give(conf, "customer", **fact)
    for name in ("shop-admin", "mail-key"):
        with vault.using(conf, name, what="before"):
            pass
    vault.read(conf, "customer")
    for file in (one for one in conf.state.rglob("*") if one.is_file()):
        assert VALUE.encode() not in file.read_bytes(), file
    (there / "off").touch()
    with refused("vault_keeper_silent"), vault.using(conf, "mail-key", what="while"):
        pass
    assert vault.read(conf, "customer") == {"number": "4711"}
    with vault.using(conf, "shop-admin", what="while") as entry:
        assert entry.fields["password"] == VALUE and entry.version == 1
        entry.worked(True)
    # Whoever did not get it from the keeper does not get it here either.
    for other in ({"agent": "antigravity"}, {"agent": "codex"}):
        be(monkeypatch, **other)
        with refused("vault_keeper_silent"), vault.using(conf, "shop-admin", what="x"):
            pass
    be(monkeypatch, project="other")
    with refused("vault_keeper_silent"):
        vault.read(conf, "customer")
    be(monkeypatch)
    now = time.time()
    with monkeypatch.context() as patch:
        patch.setattr("harness_core.vault.time.time", lambda: now + 86_401)
        with refused("vault_keeper_silent"), vault.using(conf, "shop-admin", what="x"):
            pass
    # And after their time nothing of the copies is left.
    assert lies(conf) == 0
    (there / "off").unlink()
    said = vault.uses(conf, "shop-admin")
    assert [(one["what"], one["worked"]) for one in said] == [("while", 1), ("before", None)]  # fmt: skip


def test_what_failed_while_the_keeper_was_silent_is_known_before_the_next_use(
    conf: paths.HarnessPaths, there: Path
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="first") as entry:
        (there / "off").touch()
        entry.worked(False)
    with refused("vault_keeper_silent"), vault.using(conf, "shop-admin", what="x"):
        pass
    (there / "off").unlink()
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="x"):
        pass
    assert [one["worked"] for one in vault.uses(conf)] == [0]
    give(conf)
    # Nothing is told twice, so the new value is not marked for what the older one did.
    with vault.using(conf, "shop-admin", what="second") as entry:
        assert entry.version == 2


def test_whoever_reads_or_says_no_while_the_keeper_is_silent_spoils_nothing(
    conf: paths.HarnessPaths, there: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    give(conf)
    give(conf, "seldom", fields=typed("Second-Invented-2"))
    assert len(vault.entries(conf)) == 2
    use = ["vault", "run", "shop-admin", "--env", "X=password", "--", sys.executable, "-c", SHOW + "print(len(v))"]  # fmt: skip
    assert main(use) == 0
    capfd.readouterr()
    (there / "off").touch()
    # What it may use here it may also read, as far as that is open, although it has never asked for that alone.
    assert vault.read(conf, "shop-admin") == {"user": "cloud@example.org"}
    assert vault.at_hand(conf) == ["shop-admin"]
    assert main(use) == 0
    assert capfd.readouterr().out == f"{len(VALUE)}\n"
    # The list is there as it was, and says so. Whoever has none hears what will still do.
    with sqlite3.connect(conf.state / "vault/here.sqlite3") as db:
        seen = db.execute("DELETE FROM seen RETURNING *").fetchall()
    assert main(["vault"]) == 3
    assert "did not answer. This machine can still use: shop-admin." in capfd.readouterr().err  # fmt: skip
    with db:
        db.executemany("INSERT INTO seen VALUES(?, ?, ?, ?)", seen)
    db.close()
    assert main(["vault"]) == 0
    said = capfd.readouterr().out
    assert said.startswith("keeper, which keeps the vault, does not answer. This was its list")  # fmt: skip
    assert "shop-admin: " in said and "seldom: " in said
    # The word goes to the keeper, and until then nobody gets it here either.
    assert main(["vault", "worked", "shop-admin", "no"]) == 0
    assert main(use) == 3
    (there / "off").unlink()
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="x"):
        pass
    assert [one["worked"] for one in vault.uses(conf)] == [0, None, None]


def test_another_project_that_asks_takes_no_copy_away(
    conf: paths.HarnessPaths, there: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fact = {"kind": "fact", "fields": {"number": "4711"}, "shown": ["number"]}
    give(conf, "customer", **fact)
    vault.read(conf, "customer")
    be(monkeypatch, project="other")
    with refused("vault_other_project"):
        vault.read(conf, "customer")
    be(monkeypatch)
    (there / "off").touch()
    assert vault.read(conf, "customer") == {"number": "4711"}


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("on_path", [False, True])
def test_every_shell_and_every_place_of_the_harness_will_do(
    conf: paths.HarnessPaths, there: Path, tmp_path: Path, shell: str, on_path: bool
) -> None:
    """A shell that takes its commands from the same line as the question, and may read ahead of its command."""
    ssh = tmp_path / "bin/ssh"
    ssh.write_text(f"#!/bin/sh\nHOME={there} exec /bin/{shell}\n")
    conf.host_toml.write_text(conf.host_toml.read_text() + f"shell = '{shell}'\n")
    if on_path:
        (there / ".local/bin/harness").rename(tmp_path / "bin/harness")
    give(conf)
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE


def test_what_was_shut_out_meanwhile_leaves_no_copy(
    conf: paths.HarnessPaths, there: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="first"):
        pass
    # Taken out on the keeper itself, which cannot reach the copies.
    state, config = str(there / "state"), str(there / "config")
    with monkeypatch.context() as patch:
        patch.setenv("XDG_STATE_HOME", state)
        patch.setenv("XDG_CONFIG_HOME", config)
        vault.take_out(paths.resolve(), "shop-admin")
    assert lies(conf) == 1
    with refused("vault_unknown"), vault.using(conf, "shop-admin", what="x"):
        pass
    assert lies(conf) == 0
    give(conf)
    with vault.using(conf, "shop-admin", what="x") as entry:
        assert entry.version == 2


@pytest.mark.parametrize(
    ("script", "code"),
    [
        ("cat > /dev/null; exit 255", "vault_keeper_silent"),
        ("cat > /dev/null; exit 2", "vault_keeper_old"),
        ("cat > /dev/null; echo '{\"half'", "vault_keeper_silent"),
        ("sleep 9", "vault_keeper_silent"),
    ],
)
def test_a_keeper_that_does_not_answer_is_named(
    conf: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    code: str,
) -> None:
    _keeper(conf, tmp_path, script)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    monkeypatch.setattr(vault, "ANSWER_S", 1.0)
    with refused(code):
        vault.entries(conf)


def test_the_command(
    conf: paths.HarnessPaths,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file = tmp_path / "typed"
    file.write_text(VALUE + "\n")
    made = ["vault", "give", "shop-admin", "--kind", "test-account", "--for", "the test shop", "--page", "https://example.org/login"]  # fmt: skip
    assert main([*made, "--text", "user=cloud@example.org", "--file", f"password={file}", "--from-chat"]) == 0  # fmt: skip
    said = capfd.readouterr().out
    assert "is in the vault" in said and "still stands" in said and VALUE not in said
    show = ["--", sys.executable, "-c", SHOW + "print(v, v == open(sys.argv[1]).read().strip())", str(file)]  # fmt: skip
    # The options stand behind the name, as most people type them.
    assert main(["vault", "run", "shop-admin", "--env", "X", *show]) == 0
    assert capfd.readouterr().out == "[vault value removed] True\n"
    look = "import os; print(open(os.environ['F']).read())"
    assert main(["vault", "run", "shop-admin", "--file", "F=password", "--", sys.executable, "-c", look]) == 0  # fmt: skip
    assert capfd.readouterr().out == "[vault value removed]\n"
    assert not list((conf.state / "creds" / "tmp").iterdir())
    assert main(["vault"]) == 0
    said = capfd.readouterr().out
    assert "shop-admin: the test shop" in said and "2 in all" in said and "typed into a chat" in said  # fmt: skip
    assert main(["vault", "read", "shop-admin"]) == 0
    assert capfd.readouterr().out == "user: cloud@example.org\n"
    assert main(["vault", "uses"]) == 0
    assert "by claude on one, shop" in capfd.readouterr().out
    assert main(["vault", "uses", "--machine", "elsewhere"]) == 0
    assert "These have: one." in capfd.readouterr().out
    assert main(["vault"]) == 0
    assert "nobody said whether it worked" in capfd.readouterr().out
    assert main(["vault", "worked", "shop-admin", "yes"]) == 0
    assert main(["vault"]) == 0
    assert "worked 0" in capfd.readouterr().out
    assert main(["vault", "worked", "shop-admin", "no"]) == 0
    assert "Tell the person once" in capfd.readouterr().out
    assert main(["vault", "run", "shop-admin", "--env", "X", *show]) == 3
    assert "has to be given anew" in capfd.readouterr().err
    be(monkeypatch, thread="another")
    assert main(["vault", "worked", "shop-admin", "yes"]) == 3
    assert "has not given it to a command" in capfd.readouterr().err
    be(monkeypatch)
    assert main(["vault", "give", "shop-admin", "--file", f"password={file}"]) == 0
    assert "has a new value" in capfd.readouterr().out
    assert main(["vault", "run", "shop-admin", "--env", "X"]) == 3
    assert "Say which command" in capfd.readouterr().err
    assert main(["vault", "take-out", "shop-admin"]) == 0
    assert main(["vault", "run", "shop-admin", "--env", "X", "--", "true"]) == 3
    assert "ask the person once" in " ".join(capfd.readouterr().err.split())
    assert main(["vault"]) == 0
    assert "The vault is empty." in capfd.readouterr().out


def test_every_refusal_has_words() -> None:
    import re

    from harness_cli.vault import SAYS

    folder = Path(str(vault.__file__)).parent
    source = "".join(one.read_text() for one in folder.glob("vault*.py"))
    codes = {f"vault_{code}" for code in re.findall(r'\bno\(\s*"(\w+)"', source)}
    codes |= set(re.findall(r'"(vault_\w+)"', source))
    assert (
        len(codes) > 20
        and codes - SAYS.keys() - {"vault_"}
        == {
            "vault_keeper_old",
            "vault_keeper_silent",
        }
        - SAYS.keys()
    )


def test_creds_exec_takes_its_options_before_and_behind_the_name(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    creds.put(conf, "old-key", scope="s", label="l", secret_bytes=VALUE.encode(), backend="openssl-sealed")  # fmt: skip
    code = SHOW + "print(base64.b64encode(v.encode()).decode())"
    assert main(["creds", "exec", "old-key", "--env", "X", "--", sys.executable, "-c", "import base64; " + code]) == 0  # fmt: skip
    said = capfd.readouterr().out
    assert "[vault value removed]" in said
    assert base64.b64encode(VALUE.encode()).decode() not in said
    show = SHOW + "print(len(v), sys.argv[1:])"
    python = [sys.executable, "-c", show]
    for typed, seen in (
        (["--env", "X", "old-key", *python, "-n", "--", "f"], "['-n', '--', 'f']"),
        (["--env", "X", "old-key", "--", *python, "a"], "['a']"),
    ):
        assert main(["creds", "exec", *typed]) == 0
        assert capfd.readouterr().out == f"{len(VALUE)} {seen}\n"


# ---- Where a password may be typed ------------------------------------------------------------------------------------

SHOP, COMPANY = "https://shop.example/login", "https://login.company.example"


def stands(conf: paths.HarnessPaths, name: str = "shop-admin") -> tuple[tuple[str, ...], bool, int]:  # fmt: skip
    with vault.using(conf, name, what="look") as entry:
        assert entry.page == (entry.pages[0] if entry.pages else "")
        return entry.pages, entry.trusts, entry.version


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("https://Shop.Example:443/Login?a=B#c", "https://shop.example/Login?a=B#c"),
        ("https://shop.example:8443", "https://shop.example:8443"),
        ("http://localhost:3000/in", "http://localhost:3000/in"),
        ("http://[::1]:80/in", "http://[::1]/in"),
        ("https://b\u00fccher.example/in", "https://xn--bcher-kva.example/in"),
        # A letter of another alphabet that looks like an o, and one that small letters keep apart from ss.
        ("https://sh\u043ep.example", "https://xn--shp-ted.example"),
        ("https://stra\u00dfe.example", "https://xn--strae-oqa.example"),
    ],
)
def test_a_page_is_kept_as_a_browser_names_it(said: str, kept: str) -> None:
    assert vault_list.checked_page(said) == kept
    assert vault_list.checked_page(kept) == kept


@pytest.mark.parametrize(
    "page",
    [
        "https://$(id).evil.example",
        "https://$(id)\u00e9.evil.example",
        "https://evil.example\\.shop.example/",
        "https://shop.example\\@evil.example/",
        "https://shop.example@evil.example/",
        "https://*.example",
        "https://a..example",
        "https://.example",
        "https://",
        "https:shop.example",
        "https://[::1%25eth0]/",
        "https://[::zz]/",
        "https://shop.example:0/",
        "https://shop.example:99999/",
        "https://shop.example/\u2028x",
        "http://shop.example/",
        "ftp://shop.example/",
        "//shop.example/login",
    ],
)
def test_an_address_that_is_none_is_refused(
    conf: paths.HarnessPaths, page: str
) -> None:
    with refused("vault_page"):
        give(conf, page=page)
    give(conf)
    with refused("vault_page"):
        vault.site(conf, "shop-admin", add=page, person=True)
    assert stands(conf)[0] == ()


def test_only_a_person_adds_an_address_or_lets_a_site_remember(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf, page=SHOP)
    wider: list[dict[str, Any]] = [{"add": COMPANY}, {"trusts": True}]
    for more in wider:
        with refused("vault_only_a_person"):
            vault.site(conf, "shop-admin", **more)
    assert stands(conf) == ((SHOP,), False, 1)
    # On a card, and then at a terminal.
    vault.site(conf, "shop-admin", add=COMPANY + "/a/path?x=1", person=True)
    be(monkeypatch, agent="shell")
    now = vault.site(conf, "shop-admin", trusts=True)
    be(monkeypatch)
    assert now[:3] == ((SHOP, COMPANY), True, [])
    assert vault.site(conf, "shop-admin") == now
    assert vault.site(conf, "shop-admin", add=COMPANY, trusts=True) == now
    # A new password keeps both, and neither makes another version of it.
    give(conf, fields=typed("Second-Invented-2"))
    assert stands(conf) == ((SHOP, COMPANY), True, 2)
    vault.back(conf, "shop-admin")
    assert stands(conf) == ((SHOP, COMPANY), True, 1)
    [row] = vault.entries(conf)
    assert (row["pages"], row["trusts"]) == ([SHOP, COMPANY], True)
    # Whoever may use it can narrow it, and what was the second address is the first then.
    vault.site(conf, "shop-admin", remove=SHOP, trusts=False)
    assert stands(conf) == ((COMPANY,), False, 1)
    with refused("vault_only_page"):
        vault.site(conf, "shop-admin", remove=COMPANY)
    with refused("vault_page_not_there"):
        vault.site(conf, "shop-admin", remove=SHOP)


def test_an_address_that_was_taken_away_does_not_come_back_with_an_older_password(
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page=SHOP)
    give(conf, fields=typed("Second-Invented-2"))
    vault.site(conf, "shop-admin", add=COMPANY, person=True)
    vault.site(conf, "shop-admin", remove=SHOP)
    vault.back(conf, "shop-admin")
    assert stands(conf) == ((COMPANY,), False, 1)


@pytest.mark.parametrize(
    ("says", "same"),
    [
        ({"what": "other words"}, True),
        ({"page": SHOP + "/other"}, True),
        ({"to": "post"}, True),
        ({"texts": {"user": "cloud@example.org", "tenant": "north"}}, True),
        # The same password, and the account of somebody else.
        ({"texts": {"user": "clerk"}}, False),
        ({"to": "post", "texts": {"user": "clerk"}}, False),
    ],
)
def test_whoever_says_what_it_is_has_given_nothing_new(
    conf: paths.HarnessPaths, says: dict[str, Any], same: bool
) -> None:
    give(conf, page=SHOP)
    before, was = vault.site(conf, "shop-admin").id, vault_store.ids(conf, "values")
    more: dict[str, Any] = {"to": "shop-admin"} | says
    # At once, so that both are written in the same second. What lies there is not written over.
    vault.sort(conf, "shop-admin", **more)
    name = more["to"]
    # Under its name the other account of before stays for a week, as after any new value.
    stays = was if not same and name == "shop-admin" else set[str]()
    assert was & vault_store.ids(conf, "values") == stays
    now = vault.site(conf, name).id
    assert (now == before) == same and len(now) == len(before) == 24
    with vault.using(conf, name, what="look") as entry:
        assert entry.fields["password"] == VALUE and entry.id == now
    assert len(vault_store.ids(conf, "values")) == 1 + len(stays)
    # And a new password is always another one.
    vault.give(conf, name, fields={"password": f"{VALUE}2"})
    assert vault.site(conf, name).id != now


def test_an_agent_cannot_lead_a_password_to_another_site(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    evil = "https://evil.example"
    give(conf, page=SHOP)
    for page in (evil, "", SHOP.replace("https://", "https://x."), SHOP.replace(".example", ".example:444")):  # fmt: skip
        with refused("vault_only_a_person"):
            vault.sort(conf, "shop-admin", "shop-admin", page=page)
        with refused("vault_only_a_person"):
            vault.sort(conf, "shop-admin", "other", page=page)
        with refused("vault_only_a_person"):
            give(conf, page=page)
    # Not by a detour either: under a name of its own, with an address or without.
    give(conf, "mine", page=evil, fields=typed("Third-Invented-3"))
    give(conf, "bare", fields=typed("Fourth-Invented-4"))
    with refused("vault_only_a_person"):
        vault.sort(conf, "shop-admin", "mine")
    with refused("vault_only_a_person"):
        vault.sort(conf, "shop-admin", "bare", page=evil)
    assert stands(conf) == ((SHOP,), False, 1)
    # Nor under one for which a person has allowed more than for this one.
    for more in ({"add": evil}, {"trusts": True}):
        give(conf, "trap", page=SHOP, fields=typed("Fifth-Invented-5"))
        vault.site(conf, "trap", person=True, **more)  # pyright: ignore[reportArgumentType]
        with refused("vault_only_a_person"):
            vault.sort(conf, "shop-admin", "trap")
        vault.take_out(conf, "trap")
    # Another path of the same site is no other address, and what has none yet gets its first one.
    vault.sort(conf, "shop-admin", "shop-admin", page="https://shop.example/sign-in")
    vault.sort(conf, "shop-admin", "bare")
    assert stands(conf, "bare")[0] == ("https://shop.example/sign-in",)
    be(monkeypatch, agent="shell")
    vault.sort(conf, "bare", "bare", page=evil)
    assert stands(conf, "bare")[0] == (evil,)


def test_what_a_person_allowed_goes_with_the_name_and_ends_with_it(
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page=SHOP)
    vault.site(conf, "shop-admin", add=COMPANY, trusts=True, person=True)
    vault.sort(conf, "shop-admin", "shop-boss")
    assert stands(conf, "shop-boss")[:2] == ((SHOP, COMPANY), True)
    # A card with the second address, sorted under the name: what was said of the name counts, and not of the card.
    card = {"label": "from card", "what": "x", "shown": ["user"]}
    vault.take(conf, **card, page=COMPANY + "/in", fields=typed("Second-Invented-2"))  # pyright: ignore[reportArgumentType]
    vault.sort(conf, "from-card", "shop-boss")
    assert stands(conf, "shop-boss")[:2] == ((SHOP, COMPANY), True)
    vault.take_out(conf, "shop-boss")
    give(conf, "shop-boss", page=SHOP)
    give(conf, page=SHOP)
    assert stands(conf, "shop-boss")[:2] == stands(conf)[:2] == ((SHOP,), False)


def test_a_name_for_another_site_is_nothing_that_may_go_on(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So whoever gave it hears that a machine that did not answer matters (`vault.give`)."""
    first = give(conf, page=SHOP)
    path = give(conf, page="https://shop.example/sign-in", fields=typed("Second-Invented-2"))  # fmt: skip
    be(monkeypatch, agent="shell")
    other = give(conf, page=COMPANY, fields=typed("Third-Invented-3"))
    assert [one["closes"] for one in (first, path, other)] == [False, False, True]


def test_a_card_for_a_name_that_is_there_can_let_its_site_remember(
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page=SHOP)
    vault.site(conf, "shop-admin", add=COMPANY, person=True)
    card: dict[str, Any] = {"label": "from card", "what": "x", "shown": ["user"]}
    card |= {"page": SHOP, "trusts": True, "fields": typed("Second-Invented-2")}
    got = vault.take(conf, **card)
    # The machines with a copy hear of it too, and what a person had allowed before stays.
    assert (got["name"], got["state"], got["names"]) == ("shop-admin", "renewed", {"shop-admin": "shop-admin"})  # fmt: skip
    assert stands(conf) == ((SHOP, COMPANY), True, 2)


def test_to_allow_something_is_no_use_of_it(conf: paths.HarnessPaths) -> None:
    give(conf, page=SHOP)
    vault.site(conf, "shop-admin", add=COMPANY, person=True)
    [row] = vault.entries(conf)
    assert (row["uses"], row["used_at"]) == (0, None)
    [line] = vault.uses(conf, "shop-admin")
    assert line["what"] == f"said: also typed at {COMPANY} on a card"
    vault.site(conf, "shop-admin")
    assert len(vault.uses(conf, "shop-admin")) == 1


def test_the_commands_for_a_site(
    conf: paths.HarnessPaths,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    give(conf, page=SHOP)
    page = ["vault", "page", "shop-admin", "https://l\u00f6gin.example/x"]
    trust = ["vault", "trust", "shop-admin", "yes"]
    kept = "https://xn--lgin-5qa.example"
    # An agent gets the card, with the address as it is kept.
    for command, words in ((page, kept), (trust, "without a code")):
        assert main(command) == 3
        card = json.loads(capfd.readouterr().out.splitlines()[-1])
        assert words in card["reason"].splitlines()[0] and card["delivery"] == "file"
    assert stands(conf)[:2] == ((SHOP,), False)
    be(monkeypatch, agent="shell")
    # Without a terminal nobody has read it.
    assert main(page) == 3
    assert "Only a person" in capfd.readouterr().err
    asked: list[str] = []

    def says(word: str) -> None:
        def typed_(text: str) -> str:
            asked.append(text)
            return word

        monkeypatch.setattr("builtins.input", typed_)

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    says("no")
    assert main(page) == main(trust) == 3
    assert stands(conf)[:2] == ((SHOP,), False)
    says("Yes ")
    assert main(page) == main(trust) == 0
    assert kept in asked[0] and "shop-admin" in asked[0]
    assert stands(conf)[:2] == ((SHOP, kept), True)
    capfd.readouterr()
    be(monkeypatch)
    # What is so already is said and asks nobody, and to narrow it needs nobody either.
    assert main(page) == main(trust) == 0 and len(asked) == 4
    assert main(["vault"]) == 0
    assert f"typed only at {SHOP} and {kept}. The site may remember" in capfd.readouterr().out  # fmt: skip
    assert main([*page, "--remove"]) == main([*trust[:-1], "no"]) == 0
    assert stands(conf)[:2] == ((SHOP,), False)
    assert main([*page, "--remove"]) == 3
    assert "no such address" in capfd.readouterr().err


def test_a_vault_of_an_older_harness_opens_and_the_older_one_still_reads_it(
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page=SHOP)
    file = conf.state / "vault/vault.sqlite3"
    with sqlite3.connect(file) as db:
        db.execute("DROP TABLE sites")
        db.execute("PRAGMA user_version=1")
    db.close()
    assert vault.site(conf, "shop-admin", trusts=True, person=True).trusts
    before = "SELECT e.name, g.page FROM entries e JOIN given g ON g.name = e.name AND g.n = e.n"  # fmt: skip
    with sqlite3.connect(file) as db:
        assert db.execute(before).fetchall() == [("shop-admin", SHOP)]
        # The older one takes the name out. Whoever gets it next has been allowed nothing.
        db.execute("DELETE FROM entries")
        db.execute("DELETE FROM given")
    db.close()
    give(conf, page=SHOP)
    assert stands(conf)[:2] == ((SHOP,), False)
