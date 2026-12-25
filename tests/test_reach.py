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
    assert (found.commits, found.files) == (1, 3)


def test_the_same_question_has_the_same_answer(shop: Shop) -> None:
    shop.commit({"pay.py": fixed()})
    assert reach.look(shop.at, "HEAD^", "HEAD") == reach.look(shop.at, "HEAD^", "HEAD")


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


def test_lines_that_are_gone_count_where_they_were(shop: Shop) -> None:
    text = (
        BY_HAND + "\n    @legacy_way\n    def last(self):\n        return self.title\n"
    )
    shop.commit({"desk.py": text})
    shop.commit({"desk.py": text.replace("    @legacy_way\n", "")})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert [one.name for one in found.changed] == ["Desk.last"]
    # An empty line or a remark between two places belongs to none of them.
    shop.commit({"pay.py": PAY.replace("\ndef print", "\n\n# prints\ndef print")})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert not found.changed
    assert not found.found


def test_a_file_that_only_moved_changes_nothing(shop: Shop) -> None:
    shop.git("mv", "pay.py", "bills.py")
    shop.commit({}, "moved")
    assert not reach.look(shop.at, "HEAD^", "HEAD").changed
    shop.git("mv", "bills.py", "cash.py")
    shop.commit({"cash.py": fixed()}, "moved and changed")
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert [one.name for one in found.changed] == ["submit_payment", "approve_payment"]
    assert found.new == [("ask_both", 2)]


def test_a_test_that_became_a_program_is_new(shop: Shop) -> None:
    shop.commit({"tests/till.py": "def close_till():\n    return payment_ledger\n"})
    shop.git("mv", "tests/till.py", "till.py")
    shop.commit({}, "moved")
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert [one.name for one in found.changed] == ["close_till"]


def test_a_text_that_looks_like_a_patch_changes_no_other_place(shop: Shop) -> None:
    patch = '"""\n@@ -1,99 +1,99 @@\ndiff --git a/x b/x\n"""'
    shop.commit({"pay.py": PAY.replace("payment.title", patch)})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert [one.name for one in found.changed] == ["print_label"]


def test_a_door_with_the_name_of_the_rule_stays_in_the_list(shop: Shop) -> None:
    desk = BY_HAND.replace("issue_by_hand", "ask_both")
    shop.commit({"desk.py": desk}, "before")
    shop.commit({"pay.py": fixed()})
    found = {one.name for one in reach.look(shop.at, "HEAD^", "HEAD").found}
    assert "Desk.ask_both" in found
    assert "ask_both" not in found


@pytest.mark.parametrize(
    "asks",
    [
        "@route(more=[Depends(ask_tenant)])\ndef {}(payment):\n    return payment\n",
        "@ask_tenant\ndef {}(payment):\n    return payment\n",
        "def {}(payment):\n    return ask_tenant(payment)\n",
    ],
)
def test_a_rule_is_seen_however_it_is_asked(shop: Shop, asks: str) -> None:
    doors = ("open_one", "open_two")
    plain = "".join(f"def {one}(payment):\n    return payment\n" for one in doors)
    rule = "def ask_tenant(payment):\n    return payment\n"
    shop.commit({"ask.py": rule, "doors.py": plain})
    shop.commit({"doors.py": "".join(asks.format(one) for one in doors)})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert found.new == [("ask_tenant", 2)]
    # What the piece asks now is no place that forgot to ask it.
    assert "ask_tenant" not in {one.name for one in found.found}


def test_a_small_project_has_an_answer(tmp_path: Path) -> None:
    made = Shop(tmp_path / "small")
    two = "def one(x):\n    return x\ndef two(x):\n    return x\n"
    made.commit({"a.py": two})
    made.commit({"a.py": two.replace("return x", "return 2", 1)})
    found = reach.look(made.at, "HEAD^", "HEAD")
    assert [one.name for one in found.changed] == ["one"]
    door = "def door_{0}(bill):\n    return lock_bills(bill)\n"
    doors = {f"f{n}.py": door.format(n) for n in range(4)}
    rule = "def new_rule(x):\n    return x\n"
    made.commit({"rest.py": many(46), "ask.py": rule, **doors})
    asked = {
        k: v.replace("return ", "new_rule(1)\n    return ") for k, v in doors.items()
    }
    made.commit({**asked, "f3.py": doors["f3.py"] + "\n"})
    found = reach.look(made.at, "HEAD^", "HEAD")
    assert found.new == [("new_rule", 3)]
    assert found.found[0].name == "door_3"


def test_a_file_that_became_a_link_does_not_mix_up_the_others(shop: Shop) -> None:
    (shop.at / "desk.py").unlink()
    (shop.at / "desk.py").symlink_to("other.py")
    shop.commit({"pay.py": fixed(), "zoo.py": "def last_one():\n    return 1\n"})
    found = reach.look(shop.at, "HEAD^", "HEAD")
    assert {one.path for one in found.changed} == {"pay.py", "zoo.py"}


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
    assert "perhaps your rule: ask_both (2)\n" in text
    assert re.search(
        r"  1\. desk\.py:5  Desk\.issue_by_hand\n     like \w+ in pay\.py, both have .*\.\n",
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


def test_a_password_in_the_code_is_shown_to_nobody(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    url, key = (
        "postgres:" + "//admin:S3cr3tPr0dPass99@db/prod",
        "SuperSecretKey2026_x9a8b7",
    )
    door = "def {}(shop):\n    return lock_payment_bills(connect('{}', '{}'))\n"
    both = "".join(door.format(name, url, key) for name in ("primary", "replica"))
    shop.commit({"password=my_real_pass_123.py": both}, "before")
    changed = both.replace("shop", "till", 1)
    shop.commit({"password=my_real_pass_123.py": changed})
    for more in ((), ("--json",)):
        _, text = said("HEAD^..HEAD", *more)
        assert "replica" in text
        assert "lock_payment_bills" in text
        assert not re.search("S3cr3t|SuperSecret|my_real_pass", text)


def test_a_large_piece_gets_no_list_unless_somebody_asks_for_it(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    shop.commit({"pay.py": fixed()})
    assert "of little use" not in said("HEAD^..HEAD")[1]
    shop.commit({"pay.py": PAY, "other.py": many(150).replace("value,", "one,")})
    code, text = said("HEAD^..HEAD")
    assert not code
    assert "of little use" in text
    assert "  1. " not in text
    assert "--top 20 shows it all the same" in text
    text = said("HEAD^..HEAD", "--top", "3")[1]
    assert "of little use" in text
    assert "  1. " in text
    assert json.loads(said("HEAD^..HEAD", "--json")[1])["of_little_use"]
    assert not json.loads(said("HEAD^^..HEAD^", "--json")[1])["of_little_use"]


def test_a_new_file_that_is_in_no_commit_is_said(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    shop.commit({"other.py": many(61)})
    shop.commit({"pay.py": fixed()})
    (shop.at / "fresh.py").write_text("x = 1\n")
    for tip in ("HEAD", "@", "main"):
        assert "1 open file" in said(f"HEAD^..{tip}")[1]
    # Whoever asks about an older commit doesn't mean the files that are open now.
    assert "open file" not in said("HEAD^^..HEAD^")[1]


def test_a_branch_without_a_commit_can_ask_about_another(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    shop.commit({"pay.py": fixed()})
    shop.git("switch", "-q", "--orphan", "empty")
    code, text = said("main^..main")
    assert not code
    assert "2 places changed" in text


def test_a_range_without_a_commit_is_no_good_news(
    shop: Shop, said: Callable[..., tuple[int, str]]
) -> None:
    shop.commit({"pay.py": fixed()})
    for wrong in ("HEAD..HEAD^", "HEAD..HEAD"):
        code, text = said(wrong)
        assert code == 1
        assert "No commit to look at" in text


def test_what_git_or_the_settings_refuse_is_said_in_words(
    shop: Shop,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    said: Callable[..., tuple[int, str]],
) -> None:
    assert run(["HEAD^..HEAD", "--repo", str(tmp_path)]) == 1
    assert "Git finds no checkout here" in capsys.readouterr().err
    (shop.at / ".harness.toml").write_text("[verify\n")
    code, text = said()
    assert code == 1
    assert "harness reach BASE..HEAD" in text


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
