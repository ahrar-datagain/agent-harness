"""Text from outside on a screen, in a command that somebody pastes, and in `--json`."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from harness_core import ask, screen
from harness_core.bench import asking, collect, store, trial

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

TOKEN = "ghp_" + "0123456789abcdef" * 2 + "0123"
RED = "\x1b[31m"
# What somebody can call a branch, a file or a title, and what no line and no command may do because of it.
ODD = [
    "a\nharness work done",
    "a\r\nb",
    f"{RED}red\x1b[0m",
    "\x9b31mred",
    "\x1b]0;title\x07a",
    "\x1b]8;;http://x.invalid\x1b\\link",
    "a\x00b\x7f\x85",
    "\u202egnp.exe",
    "a\u200bb\ufeff",
    "a\u2028b",
    os.fsdecode(b"bad_\xff.py"),
    "\ud83d",
]


@pytest.mark.parametrize("text", ODD)
def test_nothing_odd_reaches_a_line_or_a_command(text: str) -> None:
    for said in (screen.line(text), screen.name(text)):
        assert said and said.isprintable()
        said.encode()
    assert screen.command("git show {}", text) == ""
    back = json.loads(json.dumps(screen.data({text: [text]})))
    ((key, (value,)),) = back.items()
    assert key == value
    value.encode()


def test_a_line_keeps_the_words_and_ends_no_quotes() -> None:
    assert screen.line(f" Fix  the\n{RED}red\x1b[0m\tbutton ") == "Fix the red button"
    assert screen.line('say `x` or "y"') == "say 'x' or 'y'"
    assert screen.line("Größe 日本 – it's done") == "Größe 日本 – it's done"
    assert screen.line(None) == "" and screen.line(0) == "0"
    assert screen.line({"a": 1}) == "{'a': 1}"
    assert screen.line("x" * 400) == "x" * 299 + "…"
    assert screen.line("x" * 12, 5) == "xxxx…"


def test_two_names_that_differ_do_not_look_the_same() -> None:
    names = [
        *("main", "main ", " main", "ma\u200bin", "ma\nin", "ma in", "main\u00a0"),
        *(os.fsdecode(b"main\xff"), os.fsdecode(b"main\xfe"), "main`", 'main"'),
    ]
    assert len({screen.name(one) for one in names}) == len(names)
    assert screen.name(" main  ") == r"\x20main\x20\x20"
    assert screen.name(b"bad_\xff.py") == r"bad_\xff.py"
    assert screen.name("a\n\x1b\u202e") == r"a\n\x1b\u202e"
    assert screen.name(Path("/a b/it's")) == "/a b/it's"
    for same in ("feat/a#1", "Größe", "日本", "a'b", "a(edit)", "x=1;touch"):
        assert screen.name(same) == same
    assert len(screen.name("x" * 10_000_000)) == screen.MOST


@pytest.mark.parametrize(
    "text",
    [
        f"fix/{TOKEN}",
        f"{TOKEN[:10]}{RED}{TOKEN[10:]}",
        f"{TOKEN[:10]}\u200b{TOKEN[10:]}",
        f"{TOKEN[:10]}\x00{TOKEN[10:]}",
    ],
    ids=["plain", "a colour in it", "a sign without a shape in it", "a zero in it"],
)
def test_no_secret_is_shown_whatever_cuts_it_in_two(text: str) -> None:
    assert screen.name(text) == screen.HIDDEN
    assert screen.command("git show {}", text) == ""
    said = screen.line(f"it is {text} there")
    assert TOKEN[4:10] not in said and TOKEN[10:] not in said and "removed" in said
    # Also where the cut would go through it, and nobody would know the rest again.
    for most in range(10, 60, 7):
        assert "0123" not in screen.line(f"it is {TOKEN}", most)


def test_no_secret_goes_into_json() -> None:
    said = json.dumps(screen.data([{"branch": f"fix/{TOKEN}", TOKEN: (1, None, 2.5)}]))
    assert TOKEN not in said and "fix/" in said and "[1, null, 2.5]" in said
    exact = {"a\nb": ["x\ty", True, None, 3], "it's": Path("/a b")}
    assert screen.data(exact) == exact | {"it's": "/a b"}


def paste(text: str, at: Path) -> list[str]:
    """What a shell makes of it, from another folder."""
    show = 'git() { for one in "$@"; do printf "%s\\0" "$one"; done; }\n'
    said = subprocess.run(
        ["sh", "-c", show + text], cwd=at, capture_output=True, timeout=20, check=True
    )
    return said.stdout.decode().split("\0")[:-1]


@pytest.mark.parametrize(
    "ref",
    [
        *("refs/heads/a;touch${IFS}X", "a$(touch X)", "a|touch X", "a&touch X"),
        *("it's", 'a"b', "a b", "a\\b", "!!", "*", "~", "a#b", "$HOME", "", "a>X"),
    ],
)
def test_a_command_does_what_stands_there_and_nothing_else(
    tmp_path: Path, ref: str
) -> None:
    folder = tmp_path / "my proj's $HOME"
    text = screen.command("git -C {} show {}:{} -- {}", folder, ref, ref, ref)
    words = ["-C", str(folder), "show", f"{ref}:{ref}", "--", ref]
    assert paste(text, tmp_path) == words and not [*tmp_path.iterdir()]


def test_a_command_with_a_backtick_would_end_its_own_quotes() -> None:
    assert screen.command("git show {}", "a`touch X`") == ""


def test_nobody_puts_an_option_into_a_command() -> None:
    evil = "--upload-pack=touch${IFS}X"
    for some in (evil, [evil], ["a", evil]):
        assert screen.command("git fetch origin {}", some) == ""
    # Behind the two dashes, and within a word, it is none.
    assert screen.command("git add -- {}", "-x") == "git add -- -x"
    assert screen.command("git add -- {}", ["a", "-x"]) == "git add -- a -x"
    assert screen.command("git push origin HEAD:{}", "-x") == "git push origin HEAD:-x"


def test_several_words_and_numbers_go_into_a_command() -> None:
    said = screen.command("git log -n {} {} --", 3, ["a b", "c"])
    assert said == "git log -n 3 'a b' c --"
    # The braces of Git are its own.
    said = screen.command("git show stash@{0} {}^{commit}", "a")
    assert said == "git show stash@{0} a^{commit}"
    with pytest.raises(TypeError, match="1 places for 2 values"):
        screen.command("git show {}", "a", "b")


def test_only_our_own_words_end_the_options() -> None:
    odd = Path("/tmp/Client -- Prod/shop")
    assert screen.command("git -C {} diff {} HEAD", odd, "--output=/tmp/x") == ""
    assert screen.command("git -C {} diff {}", odd, ["HEAD", "--output=/tmp/x"]) == ""
    said = screen.command("git -C {} diff {} -- {}", odd, "HEAD", ["-rf", "b"])
    assert said == "git -C '/tmp/Client -- Prod/shop' diff HEAD -- -rf b"


def test_a_list_is_words_of_their_own_or_no_command() -> None:
    assert screen.command("harness radar who --commit {}", []) == ""
    assert screen.command("git show {}:{}", "HEAD", ["a", "b"]) == ""
    assert screen.command("git show {}:{}", ["a", "b"], "c") == ""
    assert screen.command("git show {}:{}", ["HEAD"], ["a b"]) == "git show HEAD:'a b'"


# What nobody sees between the letters of a key. Whoever copies it from the screen has the whole key.
@pytest.mark.parametrize(
    "sign",
    [
        "\u200b",
        "\x1b[31m",
        "\x00",
        "\u202e",
        "\x1b]0;x\x07",
        "\x1bPx y;\x1b\\",
        "\udcff",
    ],
)
def test_a_secret_that_is_cut_in_two_is_found(sign: str) -> None:
    cut = f"use {TOKEN[:12]}{sign}{TOKEN[12:]} there\nand {TOKEN} here"
    for said in (screen.line(cut), screen.data({"a": [cut]})["a"][0]):
        assert TOKEN[12:] not in said and TOKEN[:12] not in said
        assert said.startswith("use ") and said.endswith(" here")
    assert screen.name(f"fix/{TOKEN[:12]}{sign}{TOKEN[12:]}") == screen.HIDDEN
    assert screen.command("git show {}", cut) == ""


def test_a_byte_beside_a_secret_does_not_hide_it() -> None:
    text = f"fix/\udcff{TOKEN}"
    for said in (screen.line(text), screen.data(text), screen.name(text)):
        assert TOKEN not in said


def test_without_a_secret_data_stays_exact() -> None:
    text = "a\n\tb\u200bc \x1b[31mred\x00 \u202e  d"
    assert screen.data(text) == text


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("in\x1b[31m red", "in red"),
        ("a\x1b[31mred\x1b[0m b", "ared b"),
        ("\x1b]0;title\x07 name", "name"),
        ("in\x1b[31m  red", "in red"),
        ("a \u200b b\x00\tc", "a b c"),
        ("  a\n\n b ", "a b"),
        ("a \udcff b", "a \\xff b"),
        ("plain – ünï 中", "plain – ünï 中"),
    ],
)
def test_what_is_left_of_a_line(text: str, said: str) -> None:
    assert screen.line(text) == said


def test_a_secret_that_only_shows_once_the_gap_is_gone() -> None:
    said = screen.line(f"the password:{' ' * 250}hunter2Xy9!qZ")
    assert said.startswith("the password: ") and "hunter2" not in said


@pytest.mark.parametrize("key", [TOKEN, "AKIA" + "J4K5L6M7N8P9Q2R3"])
def test_a_secret_behind_an_underscore_is_one(key: str) -> None:
    text = f"branch_{key}"
    for said in (screen.line(text), screen.data({"a": text})["a"], screen.name(text)):
        assert key not in said
    assert screen.command("git show {}", text) == ""
    assert screen.name("fix_the_name_of_2026_12_25") == "fix_the_name_of_2026_12_25"


def test_a_password_behind_a_long_gap() -> None:
    word = "Xk9#mP2q!"
    gap = f"password{' ' * 100}is {word}"
    for said in (screen.line(gap), screen.data(gap), screen.name(gap)):
        assert word not in said
    assert screen.command("git show {}", gap) == ""
    lines = f"the password\nis\n{word}"
    assert word not in screen.line(lines) and word not in screen.name(lines)
    assert screen.command("git show {}", lines) == ""


def test_a_line_end_stays_one_in_data() -> None:
    """Without it the number of the commit would be taken for the password. Of 6,044 texts of real commits 13 are such."""
    oid = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432"
    text = f"Ask for the password\n\nChecked-By: {oid}"
    assert screen.data(text) == text


def test_bytes_are_a_name_and_not_a_list_of_numbers() -> None:
    assert screen.command("git show {}", b"abc") == "git show abc"
    assert screen.command("git show {}", [b"a b", "c"]) == "git show 'a b' c"
    assert screen.command("git show {}", b"\xff") == ""


def test_no_word_of_a_person_leaves_the_bench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A part gets nothing of what came of a moment, and neither an error nor the result of a trial holds a word of anybody."""
    theirs, given = "zebra", list[trial.Moment]()

    def one(n: int, kind: str) -> trial.Moment:
        said = [[n * 1e5, f"{theirs} {n}"]]
        whose = {"id": f"{n}", "project": f"p{n % 3}", "thread": f"t{n}", "at": n * 1e5}
        then = {"words": said, "steps": [], "shown": said, "ended": True}
        return {**whose, **then, "next": "giraffe", "label": {"kind": kind, "quote": "giraffe"}}  # fmt: skip

    def part(moment: trial.Moment) -> dict[str, object]:
        given.append(moment)
        if len(given) == 1:
            raise ValueError(moment["words"])
        return {"points": [{"do": moment["words"][0][1]}]}

    def judge(system: str, text: str, **_: object) -> ask.Reply:
        rows = [
            {"n": n + 1, "came": "again", "quote": "giraffe"}
            for n in range(text.count("===== CASE"))
        ]
        return ask.Reply({"cases": rows}, "", 1, 1, 0.1)

    monkeypatch.setattr(trial, "part", lambda name: part)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(asking, "ask", judge)
    monkeypatch.setattr(collect, "typed", lambda *_: ({}, {}))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    some = [one(n, "AC"[n // 3 % 2]) for n in range(1, 19)]
    with store.writing(tmp_path) as db:
        db.executemany(
            "INSERT INTO moments(id, project, thread, at, ended, data, kind) VALUES (?, ?, ?, ?, 1, ?, ?)",
            [
                (
                    x["id"],
                    x["project"],
                    x["thread"],
                    x["at"],
                    store.packed({k: v for k, v in x.items() if k != "label"}),
                    x["label"]["kind"],
                )
                for x in some
            ],  # fmt: skip
        )
    tried = trial.run(tmp_path, "part")
    assert len(given) > 6 and "giraffe" not in repr(given)
    assert tried.failed == 1 and tried.why == "ValueError"
    assert theirs not in repr(tried) and "giraffe" not in repr(tried)
    assert tried.all.new.back == tried.all.new.points == len(given) - 1
    modes = {path: path.stat().st_mode & 0o77 for path in (tmp_path / "bench").rglob("*")}  # fmt: skip
    assert modes and not any(modes.values()), modes
