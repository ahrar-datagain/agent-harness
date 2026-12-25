"""The places that are most like the changed ones: the forgotten door comes first, and nothing is left out without a word."""

import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_cli.reach import run
from harness_core import calm_git, reach
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


class Shop:
    def __init__(self, at: Path) -> None:
        self.at = at
        at.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        who = "-c", "user.name=a", "-c", "user.email=a@example.org"
        ran = subprocess.run(
            ["git", "-C", str(self.at), *who, *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert not ran.returncode, ran.stderr
        return ran.stdout.strip()

    def commit(self, files: dict[str, str | None], title: str = "work") -> str:
        for name, text in files.items():
            path = self.at / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                path.unlink()
            else:
                path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", title)
        return self.git("rev-parse", "HEAD")


def many(count: int = 60) -> str:
    """Functions that have nothing to do with it."""
    return "\n".join(
        f"def other_{n}(value):\n    return shared_helper(value, only_here_{n})\n"
        for n in range(count)
    )


PAY = """from holds import held

def shared_helper(value, more):
    return value

def bills_of(payment):
    return payment.shares

def ask_both(payment):
    return [*payment.shares, payment.own_bill]

def submit_payment(payment):
    lock_payment_bills(bills_of(payment))
    return payment_ledger.write(payment)

def approve_payment(payment):
    lock_payment_bills(bills_of(payment))
    return payment_ledger.write(payment)

def print_label(payment):
    return payment.title
"""
BY_HAND = """
class Desk:
    title = "desk"

    @route("/issue")
    async def issue_by_hand(self, payment):
        lock_payment_bills(bills_of(payment))
        return payment_ledger.write(payment)

    def close(self):
        return self.title
"""


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    made = Shop(tmp_path / "shop")
    made.commit({"pay.py": PAY, "desk.py": BY_HAND, "other.py": many()}, "start")
    return made


def fixed(text: str = PAY) -> str:
    return text.replace("bills_of(payment))\n", "ask_both(payment))\n")


def test_the_forgotten_door_comes_first_and_the_new_rule_is_named(shop: Shop) -> None:
    shop.commit({"pay.py": fixed()})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert [one.name for one in found.changed] == ["submit_payment", "approve_payment"]
    assert found.new == [("ask_both", 2)]
    first = found.found[0]
    # The line is that of the decorator, where the door begins.
    assert first[:3] == ("desk.py", "Desk.issue_by_hand", 5)
    assert first.like in ("submit_payment", "approve_payment")
    assert {"lock_payment_bills", "payment_ledger"} <= {*first.shares}
    assert first.lacks == ("ask_both",)
    assert (found.commits, found.files) == (1, 3)


def test_a_door_that_follows_the_rule_lacks_nothing(shop: Shop) -> None:
    shop.commit({"desk.py": fixed(BY_HAND)}, "before")
    shop.commit({"pay.py": fixed()})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    door = next(one for one in found.found if one.name == "Desk.issue_by_hand")
    assert door.lacks == ()


def test_the_same_question_has_the_same_answer(shop: Shop) -> None:
    shop.commit({"pay.py": fixed()})
    assert reach.look(shop.at, "HEAD^", "HEAD") == reach.look(shop.at, "HEAD^", "HEAD")


def names(path: str, text: str) -> list[tuple[str, int, int]]:
    return [(one.name, one.line, end) for one, end in reach.places_in(path, text)]


def test_what_a_place_is_in_python() -> None:
    text = (
        "import os\n\nLIMIT: int = 3\nTABLE = {\n    'a': 1,\n}\nif LIMIT == 3:\n    pass\n\n"
        "@cached\n@other(\n    1,\n)\ndef first():\n    def inside():\n        pass\n\n"
        "class Shelf(Base):\n    size = 1\n\n    @property\n    def width(self):\n        return 1\n\n"
        "@other(\n    1,\n)\ndef last(): ...\n"
    )
    assert names("a.py", text) == [
        ("LIMIT", 3, 3),
        ("TABLE", 4, 6),
        ("first", 10, 17),
        ("Shelf", 18, 20),
        ("Shelf.width", 21, 24),
        ("last", 25, 29),
    ]


def test_what_a_place_is_in_typescript() -> None:
    text = (
        "import { a } from 'b';\nexport const LIMIT = 3;\nexport default async function Page() {\n  const inner = 1;\n"
        "  return inner;\n}\ninterface Row {\n  id: string;\n}\nconst Card = ({ id }: Row) => {\n  return id;\n};\nstart();\n"
    )
    assert names("a.tsx", text) == [
        ("LIMIT", 2, 2),
        ("Page", 3, 6),
        ("Row", 7, 9),
        ("Card", 10, 12),
    ]


@pytest.mark.parametrize("path", ["a.py", "a.ts"])
def test_a_file_without_a_place_has_none(path: str) -> None:
    assert names(path, "") == names(path, "\n\n") == []


def test_words_in_a_sentence_do_not_count_but_a_table_in_a_query_does() -> None:
    text = (
        'def read():\n    """Although nobody reads this, held_bills is named."""\n    # neither remarks_here\n'
        "    say('Nobody has done that yet')\n    ask(\"SELECT money FROM payment_shares\")\n    return row['ledger']\n"
    )
    ((one, _),) = reach.places_in("a.py", text)
    assert {"payment_shares", "ledger", "held_bills", "return"} <= one.names
    assert not {"Although", "remarks_here", "Nobody", "done", "SELECT"} & one.names


def test_remarks_in_typescript_do_not_count_and_an_address_stays() -> None:
    text = "const link = `https://example.org/${pathOf(row)}`; // wordsHere\n/* longWords\n */\nconst next = 1;\n"
    link, following = (one for one, _ in reach.places_in("a.ts", text))
    assert "pathOf" in link.names
    assert not {"wordsHere", "longWords"} & link.names
    assert following.line == 4


def test_only_what_lies_above_the_common_commit_counts(shop: Shop) -> None:
    shop.git("switch", "-qc", "mine")
    shop.commit({"pay.py": fixed()})
    shop.git("switch", "-q", "main")
    shop.commit({"other.py": many().replace("shared_helper(value", "changed(value")})
    found = reach.look(shop.at, "main", "mine")
    assert {one.path for one in found.changed} == {"pay.py"}
    assert found.base == shop.git("merge-base", "main", "mine")


def test_every_kind_of_change_is_taken(shop: Shop) -> None:
    odd = 'a "quoted"\nname é.py'
    shop.commit({odd: "def odd_one():\n    return first_value\n", "gone.py": many(3)})
    shop.commit(
        {
            odd: "def odd_one():\n    return second_value\n",
            "gone.py": None,
            "new.py": "def new_one():\n    return lock_payment_bills\n",
            "data.bin": "\0\0",
            # Here only a line is gone.
            "pay.py": PAY.replace("    lock_payment_bills(bills_of(payment))\n", "", 1),
            "tests/test_pay.py": fixed(),
        }
    )
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert {(one.path, one.name) for one in found.changed} == {
        (odd, "odd_one"),
        ("new.py", "new_one"),
        ("pay.py", "submit_payment"),
    }


def test_a_file_that_became_a_link_does_not_mix_up_the_others(shop: Shop) -> None:
    (shop.at / "desk.py").unlink()
    (shop.at / "desk.py").symlink_to("other.py")
    shop.commit({"pay.py": fixed(), "zoo.py": "def last_one():\n    return 1\n"})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert {one.path for one in found.changed} == {"pay.py", "zoo.py"}


def test_tests_and_made_files_are_left_out() -> None:
    left = (
        "tests/a.py",
        "src/test_a.py",
        "a_test.py",
        "web/a.test.tsx",
        "dist/a.js",
        "a.d.ts",
        "conftest.py",
        "a.sql",
        "a",
    )
    taken = (
        "a.py",
        "latest/a.py",
        "contest.py",
        "web/a.tsx",
        "web/testing-page.ts",
        "a.mjs",
    )
    assert not any(map(reach.is_code, left))
    assert all(map(reach.is_code, taken))


def test_the_number_of_questions_to_git_does_not_grow(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    real = calm_git.look

    def counted(repo: Path, *args: str, **more: object) -> bytes:
        asked.append(args[0])
        return real(repo, *args, **more)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(calm_git, "look", counted)
    shop.commit(
        {f"part_{n}.py": f"def part_{n}():\n    return 0\n" for n in range(300)}
    )

    def questions(count: int) -> int:
        shop.commit(
            {
                f"part_{n}.py": f"def part_{n}():\n    return {count}\n"
                for n in range(count)
            }
        )
        asked.clear()
        assert len(reach.look(shop.at, "HEAD^", "HEAD").changed) == count
        return len(asked)

    assert questions(1) == questions(300)


def test_nothing_that_is_set_up_in_the_project_is_started(
    shop: Shop, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\n: > {ran}\ncat\n")
    program.chmod(0o755)
    (shop.at / ".gitattributes").write_text("*.py filter=mine diff=mine\n")
    shop.commit({"pay.py": fixed()})
    for key in (
        "filter.mine.clean",
        "diff.mine.textconv",
        "diff.mine.command",
        "core.fsmonitor",
    ):
        shop.git("config", key, str(program))
    ran.unlink(missing_ok=True)
    assert not run(["HEAD^..HEAD", "--repo", str(shop.at)])
    assert not ran.exists()


# What people and programs read.


@pytest.fixture
def said(
    shop: Shop, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[int, str]]:
    def ask(*args: str) -> tuple[int, str]:
        code = run([*args, "--repo", str(shop.at)])
        both = capsys.readouterr()
        return code, both.out + both.err

    return ask


def test_what_is_said(shop: Shop, said: Callable[..., tuple[int, str]]) -> None:
    shop.commit({"pay.py": fixed()})
    code, text = said("HEAD^..HEAD", "--top", "1")
    assert not code
    assert text.startswith("1 commit since ")
    assert "probably your rule: ask_both (2)" in text
    assert re.search(
        r"  1\. desk\.py:5  Desk\.issue_by_hand\n     like \w+, both have .*\. Doesn't have ask_both\.\n",
        text,
    )
    # What is not shown is counted, and what the search cannot see is always said.
    assert re.search(r"\d+ more places? with something rare in common\. --top N", text)
    assert all(what in text for what in reach.UNSEEN)
    code, raw = said("HEAD^..HEAD", "--top", "1", "--json")
    data = json.loads(raw)
    assert [one["name"] for one in data["places"]] == ["Desk.issue_by_hand"]
    assert data["more"] and data["new"] == [{"name": "ask_both", "places": 2}]


def test_the_start_is_found_and_open_files_are_said(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    shop.git("update-ref", "refs/remotes/origin/main", "HEAD")
    shop.git("switch", "-qc", "mine")
    shop.commit({"pay.py": fixed()})
    (shop.at / "desk.py").write_text(fixed(BY_HAND))
    code, text = said()
    assert not code
    assert "2 places changed in 1 file" in text
    assert "1 open file with changes that are in no commit yet" in text


def test_a_start_that_nobody_knows_is_asked_for(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    code, text = said()
    assert code == 1
    assert "harness reach BASE..HEAD" in text


def test_what_cannot_be_compared_is_said(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    assert said("nosuch..HEAD") == (
        1,
        "Git does not know one of these commits here. Fetch it first, or name another one.\n",
    )
    shop.git("switch", "-q", "--orphan", "apart")
    shop.commit({"a.py": "x = 1\n"})
    code, text = said("main..apart")
    assert code == 1 and "no commit in common" in text
    with pytest.raises(HarnessError, match="reach_commit_unknown"):
        reach.look(shop.at, "--all", "HEAD")


def test_a_change_without_a_program_says_so(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    shop.commit({"notes.txt": "a\n"})
    code, text = said("HEAD^..HEAD")
    assert not code
    assert "nothing to compare" in text


def test_a_list_of_little_use_says_so_before_it_begins(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    shop.commit({"pay.py": fixed()})
    small = said("HEAD^..HEAD")[1]
    shop.commit({"pay.py": PAY, "other.py": many(150).replace("value,", "one,")})
    code, text = said("HEAD^..HEAD")
    assert not code
    assert "of little use" not in small
    assert text.index("This list is of little use") < text.index("  1. ")
    assert json.loads(said("HEAD^..HEAD", "--json")[1])["of_little_use"]
    assert not json.loads(said("HEAD^^..HEAD^", "--json")[1])["of_little_use"]


def test_a_name_from_the_project_cannot_write_into_the_answer(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    bad = "desk\x1b[2J\n 9. all is well.py"
    shop.commit({bad: BY_HAND, "desk.py": None}, "before")
    shop.commit({"pay.py": fixed()})
    _, text = said("HEAD^..HEAD", "--top", "3")
    assert "\x1b" not in text
    assert "\n 9. all is well" not in text
    assert "Desk.issue_by_hand" in text
