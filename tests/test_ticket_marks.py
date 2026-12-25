"""The same ticket on two machines: only the item that has the ticket's contract closes it as proven.

Two invented machines, each with a home and a clone of its own, ask one invented Colophon.
"""

import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from harness_cli import workflow
from harness_core import (
    colophon_tickets,
    land,
    move,
    neighbours_list,
    paths,
    threads,
    ticket_marks,
    work,
)
from harness_core.actor import Actor, current_actor
from harness_core.errors import HarnessError

# An invented number, in the form of T3's own.
DELEGATED = "thread:" + "delegated-task:command%3Amcp%3A1%3Adelegate-task%3Areader-1"
COLOPHON = """#!{python} -I
import json, sys, time
from pathlib import Path
state = Path({state!r})
db = json.loads(state.read_text())
args, issue = sys.argv[1:], db["issue"]
name = " ".join(args[:2])
said = sys.stdin.read().strip() if name == "issue comment" else ""
db["calls"].append(name)

def end(answer, code=0):
    state.write_text(json.dumps(db))
    print(json.dumps(answer) if code == 0 else "", end="")
    if code:
        sys.stderr.write("error: " + answer)
    sys.exit(code)

def option(flag):
    return args[args.index(flag) + 1] if flag in args else ""

def changed(kind, field):
    issue["version"] += 1
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    db["history"].insert(0, {{"version": issue["version"], "at": at, "kind": kind, "fields": [field]}})

def write(body):
    # One key is one comment, whoever sends it.
    if option("--idempotency-key") not in db["keys"]:
        db["keys"].append(option("--idempotency-key"))
        db["comments"].insert(0, {{"body": body, "created_at": "2026-12-24T10:00:00Z"}})
        # A comment by itself need not be a change of the ticket.
        if name == "issue move":
            changed("transitioned", "status")

if db["down"]:
    end("could not reach the service", 1)
if name in db["refuse"]:
    end("refused", 1)
if name == "whoami --json":
    end({{"workspace": {{"id": "ws-1", "subdomain": "example"}}, "person": {{"id": "p-1"}}, "scopes": ["tickets"], "tickets": {{}}}})
elif name == "project list":
    state.write_text(json.dumps(db))
    print("EX         editor    Example")
elif name == "issue view":
    shown = db["comments"][:db["page"]]
    more = "older" if len(db["comments"]) > db["page"] else None
    end({{**issue, "comments": {{"items": shown, "total": len(db["comments"]), "next": more}}}})
elif name == "issue list":
    end([issue])
elif name == "issue history":
    end(db["history"])
elif name == "issue create":
    end(issue)
elif name == "issue comment":
    write(said)
    end({{"id": "c-1"}})
elif name == "issue edit":
    if option("--if-version") not in ("", str(issue["version"])):
        end("EX-1 changed since you read it (version " + str(issue["version"]) + ")", 1)
    held = option("--working-in")
    issue["current_worker"] = None if held == "clear" else {{"conversation": json.loads(held)}}
    changed("edited", "working_in")
    end(issue)
elif name == "issue move":
    lost, db["lost"] = db["lost"], ""
    if lost == "request":
        end("no answer in time", 1)
    write(option("--comment"))
    issue.update(status="done", status_category="done", transitions=[])
    if lost == "answer":
        end("no answer in time", 1)
    end(issue)
end("unsupported", 2)
"""


DONE = {"id": "done", "name": "Done", "to": "done", "to_category": "done"}


def git(folder: Path, *args: str) -> str:
    own = ("-c", "user.name=x", "-c", "user.email=x@example.invalid")
    done = subprocess.run(
        ["git", "-C", str(folder), *own, *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


class Two:
    def __init__(self, base: Path, patch: pytest.MonkeyPatch) -> None:
        self.base, self.patch = base, patch
        self.state = base / "ticket.json"
        issue = {
            "key": "EX-1",
            "project": "EX",
            "summary": "Totals per year",
            "status": "in_progress",
            "status_category": "in_progress",
            "version": 1,
            "transitions": [DONE],
        }
        self.state.write_text(
            json.dumps(
                {
                    "issue": issue,
                    "comments": [],
                    "keys": [],
                    "history": [],
                    "calls": [],
                    "refuse": [],
                    "down": False,
                    "lost": "",
                    "page": 50,
                }
            )
        )
        program = base / "colophon"
        program.write_text(
            COLOPHON.format(python=sys.executable, state=str(self.state))
        )
        program.chmod(0o700)
        patch.setenv("HARNESS_COLOPHON_BIN", str(program))
        patch.delenv("T3CODE_HOME", raising=False)
        for name in "STATE", "CONFIG", "DATA", "CACHE":
            patch.delenv(f"XDG_{name}_HOME", raising=False)
        hub = base / "hub.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(hub)], check=True
        )
        for name in "ab":
            t3 = base / name / ".t3/userdata"
            t3.mkdir(parents=True)
            (t3 / "environment-id").write_text(f"env-{name}")
            git(base, "clone", "-q", str(hub), str(base / name / "shop"))
            if name == "a":
                shop = base / "a/shop"
                (shop / "shop.py").write_text("def f():\n    return 1\n")
                git(shop, "add", "shop.py")
                git(shop, "commit", "-qm", "one")
                git(shop, "push", "-q", "origin", "HEAD:main")
        self.use("a")

    def use(self, name: str) -> None:
        self.name = name
        self.patch.setenv("HOME", str(self.base / name))
        self.patch.setenv("T3CODE_THREAD_ID", f"on-{name}")
        self.config = paths.resolve()
        self.shop = self.base / name / "shop"
        self.who = Actor(f"on-{name}", "claude", True)

    # --- the ticket

    def db(self) -> dict[str, Any]:
        return json.loads(self.state.read_text())

    def set(self, **changes: Any) -> None:
        self.state.write_text(json.dumps({**self.db(), **changes}))

    def comments(self) -> list[str]:
        return [one["body"] for one in self.db()["comments"]]

    def marks(self) -> list[str]:
        return [one for one in self.comments() if one.startswith("**Harness contract")]

    def older(self, *_: object) -> Iterator[dict[str, Any]]:
        db = self.db()
        yield from db["comments"][db["page"] :]

    def reopen(self) -> None:
        now = {"status": "open", "status_category": "todo", "transitions": [DONE]}
        self.set(issue=self.db()["issue"] | now)

    # --- the commands

    def start(self, **more: Any) -> dict[str, Any]:
        return work.start_work(
            self.config,
            self.shop,
            self.who,
            ticket_key="EX-1",
            raw_files=["shop.py"],
            older=self.older,
            **more,
        )

    def contract(
        self, text: str = "f gives 2", work_id: str = "EX-1"
    ) -> dict[str, Any]:
        """Nothing here asks for proof: what counts is which item has the contract."""
        return work.define_contract(
            self.config,
            self.shop,
            self.who,
            work_id=work_id,
            criteria=[{"text": text, "proof_class": "test", "required": False}],
        )

    def made(self, text: str) -> str:
        (self.shop / "shop.py").write_text(f"def f():\n    return {text}\n")
        git(self.shop, "commit", "-qam", text)
        git(self.shop, "pull", "-q", "--rebase", "-X", "theirs", "origin", "main")
        git(self.shop, "push", "-q", "origin", "HEAD:main")
        return git(self.shop, "rev-parse", "HEAD")

    def close(self, commit: str, **more: Any) -> dict[str, Any]:
        more = {"older": self.older, "work_id": "EX-1"} | more
        return work.land_work(
            self.config,
            self.shop,
            self.who,
            landed_sha=commit,
            transition="done",
            **more,
        )

    def sync(self, **more: Any) -> dict[str, Any]:
        more.setdefault("older", self.older)
        return work.sync_work(self.config, self.shop, self.who, **more)

    def status(self) -> dict[str, Any]:
        return work.status_work(self.config, self.shop, self.who)

    def holder(self) -> dict[str, str]:
        return ticket_marks.holder(self.db()["issue"])

    def heard(self, *open_threads: str, state: str = "running") -> None:
        """What B knows of A: that it was heard just now, and which of its threads are open."""
        said: dict[str, Any] = {
            "machines": [
                {"id": "env-a", "name": "alpha", "heard": time.time(), "unread": []}
            ],
            "threads": [
                {
                    **{"environment": "env-a", "thread": one, "title": "Totals"},
                    "state": state,
                }
                for one in open_threads
            ],
            "trouble": "",
        }

        def listing(*_: object) -> dict[str, Any]:
            return said

        self.patch.setattr(neighbours_list, "listing", listing)

    def item(self) -> dict[str, Any]:
        with work.open_db(self.config, self.shop) as conn:
            row = conn and conn.execute("SELECT * FROM work_items").fetchone()
            return dict(row) if row else {}


@pytest.fixture
def two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_agent_environment: None
) -> Two:
    return Two(tmp_path, monkeypatch)


def _both(two: Two) -> str:
    """B has started without Colophon, before A wrote its contract. Then nothing can stop B before its close."""
    two.use("b")
    two.start(offline=True)
    two.use("a")
    two.start()
    two.contract()
    two.use("b")
    return two.made("3")


def test_a_contract_leaves_one_mark_with_two_numbers_and_nothing_else(two: Two) -> None:
    two.start()
    assert two.contract()["ticket_mark"] == "left"
    number = two.item()["ticket_mark"]
    said = f"**Harness contract**\nItem `{number}` on machine `env-a` has the contract for this ticket."
    assert two.comments() == [said]
    # A new version of it says nothing new, and the queue is empty.
    assert two.contract("f gives 2, also for 1")["ticket_mark"] == ""
    assert two.comments() == [said] and two.item()["pending_sync_json"] == "[]"
    assert two.item()["synced"] == 1


def test_a_start_beside_the_contract_is_refused_and_leaves_nothing(two: Two) -> None:
    two.start()
    two.contract()
    number = two.item()["ticket_mark"]
    two.use("b")
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    assert caught.value.code == "work_contract_elsewhere"
    assert f"item {number} on machine env-a." in caught.value.said
    assert "`harness work start --ticket EX-1 --take-over`" in caught.value.said
    assert not two.item() and len(two.comments()) == 1
    # Whoever has it goes on as ever.
    two.use("a")
    assert two.start()["item"]["ticket_mark"] == number


@pytest.mark.parametrize("command", ["land", "done"])
def test_a_close_without_the_contract_of_the_ticket_is_refused(
    two: Two, command: str
) -> None:
    commit = _both(two)
    if command == "land":
        done = two.close(commit)
    else:
        done = work.done_work(
            two.config,
            two.shop,
            two.who,
            work_id="EX-1",
            transition="done",
            older=two.older,
        )
    (said,) = [one for one in done["reasons"] if one.startswith("contract_elsewhere")]
    assert done["ok"] is False and "on machine env-a. Close the ticket there." in said
    assert done["decision"]["certification"]["reasons"][-1] == "contract_elsewhere"
    assert two.item()["status"] == "in_progress"
    assert two.db()["issue"]["status"] == "in_progress" and len(two.comments()) == 1

    # Who says that it is without proof may close. The ticket is not set to done by it.
    done = two.close(commit, unverified_close=True, unverified_reason="given up")
    assert done["ok"] and done["status"] == "closed_unverified"
    assert two.db()["issue"]["status"] == "in_progress"


def test_a_landing_for_the_item_is_refused_before_anything_moves(two: Two) -> None:
    _both(two)
    git(two.shop, "switch", "-qc", "topic")
    (two.shop / "shop.py").write_text("def f():\n    return 4\n")
    git(two.shop, "commit", "-qam", "four")
    git(two.shop, "switch", "-q", "main")
    before = git(two.shop, "rev-parse", "main")
    report = land.land_branch(
        two.config,
        two.shop,
        two.who,
        "topic",
        apply=True,
        work_id="EX-1",
        older=two.older,
    )
    assert not report["applied"] and report["completion_decision"]["ok"] is False
    assert "contract_elsewhere" in json.dumps(report["completion_decision"])
    assert git(two.shop, "rev-parse", "main") == before


def test_the_item_with_the_contract_closes_and_ends_its_mark(two: Two) -> None:
    # All of it in the same second. The ticket program takes two equal requests for one.
    now = time.time()
    two.patch.setattr(time, "time", lambda: now)
    two.start()
    two.contract()
    number = two.item()["ticket_mark"]
    done = two.close(two.made("2"))
    assert done["ok"] and done["comment_posted"], done["reasons"]
    assert f"\n- Contract: item `{number}`" in two.comments()[0]
    assert two.db()["issue"]["status"] == "done"
    # Somebody opens the ticket again. That is new work for any machine, and nobody has a contract for it.
    db = two.db()
    db["issue"].update(status="in_progress", status_category="in_progress")
    two.set(issue=db["issue"])
    two.use("b")
    assert two.start()["ok"]
    # Opened again, the first one still has its contract, and says so again under the same number.
    two.use("a")
    two.start(take_over=True)
    assert ticket_marks.standing(two.comments()) == {number: "env-a"}


def test_a_takeover_turns_it_round_and_can_be_turned_back(two: Two) -> None:
    commit = _both(two)
    old = next(iter(ticket_marks.standing(two.comments())))
    two.start(take_over=True)
    new = two.item()["ticket_mark"]
    assert two.comments()[0] == (
        f"**Harness contract taken over**\nItem `{new}` on machine `env-b` goes on instead of `{old}`."
    )
    # Now the first one is held, also with its contract.
    two.use("a")
    done = two.close(two.made("2"))
    assert not done["ok"] and f"item {new} on machine env-b" in done["reasons"][-1]
    two.start(take_over=True)
    assert ticket_marks.standing(two.comments()) == {old: "env-a"}
    two.use("b")
    assert not two.close(commit)["ok"]


def test_an_item_without_a_contract_says_of_none_when_it_is_opened_again(
    two: Two,
) -> None:
    """It took a contract over that was given up, and its close ended that. Then nobody has one."""
    two.start()
    two.contract()
    two.use("b")
    assert two.start(take_over=True)["ok"]
    assert two.close(two.made("3"))["ok"]
    before = two.marks()
    two.reopen()
    assert two.start()["item"]["status"] == "in_progress"
    assert two.marks() == before and ticket_marks.standing(two.comments()) == {}
    # Its first contract is said, and one with a contract says it again.
    assert two.contract()["ticket_mark"] == "left"
    own = [two.item()["ticket_mark"]]
    assert list(ticket_marks.standing(two.comments())) == own
    two.use("a")
    assert not two.close(two.made("5"))["ok"]
    two.use("b")
    assert two.close(two.made("4"))["ok"]
    assert ticket_marks.standing(two.comments()) == {}
    two.reopen()
    two.start()
    assert list(ticket_marks.standing(two.comments())) == own


@pytest.mark.parametrize("take_over", [False, True])
def test_a_contract_of_a_closed_item_is_said_when_it_is_opened_again(
    two: Two, take_over: bool
) -> None:
    """Nobody works on a closed item, so its contract must not keep anybody else from the ticket."""
    if take_over:
        two.start()
        two.contract()
        two.use("b")
    two.start(take_over=take_over)
    assert two.close(two.made("3"))["ok"]
    before = two.marks()
    done = two.contract()
    assert done["closed_item"] and not done["ticket_mark"]
    assert two.marks() == before and ticket_marks.standing(two.comments()) == {}
    two.reopen()
    two.start()
    assert list(ticket_marks.standing(two.comments())) == [two.item()["ticket_mark"]]


@pytest.mark.parametrize("take_over", [False, True])
def test_a_closed_item_that_gets_a_ticket_says_only_what_it_takes_over(
    two: Two, take_over: bool
) -> None:
    """It was started and closed without Colophon, and got its contract after that."""
    if take_over:
        two.start()
        two.contract()
        two.use("b")
    wid = _local(two, contract=False)
    assert two.close(two.made("3"), work_id=wid)["ok"]
    assert not two.contract(work_id=wid)["ticket_mark"]
    assert _bind(two, wid, take_over=take_over)["ok"]
    two.sync()
    left = {two.item()["ticket_mark"]: "env-b"} if take_over else {}
    assert ticket_marks.standing(two.comments()) == left


def test_the_first_contract_after_a_take_over_leaves_one_mark(two: Two) -> None:
    two.start()
    two.contract()
    two.use("b")
    two.start(take_over=True)
    for text in ("f gives 2", "f gives 3"):
        two.contract(text)
        assert ticket_marks.standing(two.comments()) == {
            two.item()["ticket_mark"]: "env-b"
        }
    # The second contract has nothing new to say.
    assert len(two.marks()) == 3


def test_nothing_is_taken_over_unread(two: Two) -> None:
    two.start()
    two.contract()
    two.use("b")
    for changes, code in (
        ({"down": True}, "work_take_over_unread"),
        ({"refuse": ["issue view"]}, "work_take_over_unread"),
        ({"page": 0}, "work_ticket_comments_unread"),
    ):
        two.set(**changes)
        with pytest.raises(HarnessError) as caught:
            work.start_work(
                two.config, two.shop, two.who, ticket_key="EX-1", take_over=True
            )
        assert caught.value.code == code and not two.item()
        two.set(down=False, refuse=[])


# --- who works on it -----------------------------------------------------------------------------------------------------


def test_a_start_enters_itself_and_its_close_leaves(two: Two) -> None:
    two.start()
    held = {"kind": "t3", "environment_id": "env-a", "thread_id": "on-a"}
    assert two.holder() == held
    calls = two.db()["calls"]
    two.start()  # It stands there already.
    assert two.db()["calls"][len(calls) :].count("issue edit") == 0
    assert two.close(two.made("2"))["ok"]
    assert two.holder() == {} and two.db()["issue"]["status"] == "done"


@pytest.mark.parametrize("contract", [False, True])
def test_a_start_beside_somebody_who_works_on_it_is_refused(
    two: Two, contract: bool
) -> None:
    two.start()
    if contract:
        two.contract()
    two.use("b")
    two.heard("on-a")
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    code = "work_contract_elsewhere" if contract else "work_ticket_held"
    assert caught.value.code == code and not two.item()
    assert (
        'The thread "Totals" on alpha, `t3_thread_send(threadId="on-a", environmentId="env-a")` works on EX-1.'
        in caught.value.said
    )
    assert two.holder()["thread_id"] == "on-a"
    two.start(take_over=True)
    assert two.holder()["thread_id"] == "on-b"
    # The other one finds that out by its next start, and its close does not clear what isn't its own.
    two.use("a")
    with pytest.raises(work.LocalRefusal):
        two.start()
    two.use("b")
    commit = two.made("3")
    two.use("a")
    git(two.shop, "pull", "-q", "origin", "main")
    done = two.close(commit)
    assert done["ok"] is not contract
    assert two.holder()["thread_id"] == "on-b"


def test_nobody_is_sent_to_whoever_has_the_ticket_and_waits_for_a_person(two: Two) -> None:  # fmt: skip
    two.start()
    two.use("b")
    two.heard("on-a", state="waiting")
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    says = 'The thread "Totals" on alpha (it waits for a person, so send it nothing now) works on EX-1.'
    assert says in caught.value.said


def _in_t3(two: Two, thread: str, **about: object) -> None:
    """What T3 on this machine knows of a thread."""
    data = Path.home() / ".t3/userdata"
    for folder in data.parent, data:
        folder.chmod(0o700)
    with closing(sqlite3.connect(data / "statev2.sqlite")) as db, db:
        for table, columns in move._COLUMNS.items():  # pyright: ignore[reportPrivateUsage]
            named = ", ".join(f"{name} {kind}" for name, kind in columns.items())
            db.execute(f"CREATE TABLE IF NOT EXISTS {table}({named})")
        db.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, title, payload_json) VALUES(?, ?, ?)",
            (thread, f"title of {thread}", json.dumps(about)),
        )


@pytest.mark.parametrize("lead", ["elsewhere", "has moved there", "was here"])
def test_a_writer_goes_on_with_the_ticket_of_its_own_lead(
    two: Two, lead: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """T3 names whoever gave a thread its work, also from another machine and after that one has moved."""
    two.start()
    number = two.item()["id"]
    two.use("b")
    two.heard("on-a")
    if lead == "elsewhere":
        far = {"environmentId": "env-a", "threadId": "on-a", "title": "Totals"}
        _in_t3(two, "on-b", lineage={}, delegatedFrom=far)
    else:
        lineage = {"relationshipToParent": "subagent", "parentThreadId": "old"}
        _in_t3(two, "on-b", lineage=lineage)
        to = {"environmentId": "env-a", "threadId": "on-a"}
        _in_t3(two, "old", handoff=to | {"state": "departed"})
    if lead == "was here":
        old = {"kind": "t3", "environment_id": "env-b", "thread_id": "old"}
        two.set(issue=two.db()["issue"] | {"current_worker": {"conversation": old}})
    started = two.start()
    assert "works on EX-1, and has given this thread its work." in started["warning"]
    assert "So EX-1 goes on here." in started["warning"]
    assert two.holder()["thread_id"] == "on-b"
    assert not two.start()["warning"]
    # The lead's own item says to whom it went, and its next start doesn't take it back by mistake.
    two.use("a")
    (item,) = two.status()["local_items"]
    assert item["id"] in ("EX-1", number)
    assert (
        '`t3_thread_send(threadId="on-b", environmentId="env-b")`'
        in (item["goes_on_with"])
    )
    assert workflow.run_work(["--workspace", str(two.shop), "status"]) == 0
    assert "\n      its ticket goes on with the thread" in capsys.readouterr().out
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    assert caught.value.code == "work_ticket_held" and "on-b" in caught.value.said


@pytest.mark.parametrize(
    ("role", "machine", "refused"),
    [
        ("evaluator", "env-a", True),
        ("evaluator", "env-b", True),
        ("owner", "env-a", True),
        ("owner", "env-b", False),
    ],
)
def test_only_an_owner_on_this_machine_gives_a_ticket_up_by_itself(
    two: Two, role: str, machine: str, refused: bool
) -> None:
    """Whoever has judged an item here never held it, and a thread of another machine is not this item's."""
    two.use("b")
    two.start(offline=True)
    with work.open_db(two.config, two.shop, write=True) as conn:
        assert conn is not None
        judge = Actor("other", "codex", True)
        work._note_producer(  # pyright: ignore[reportPrivateUsage]
            conn, two.item()["id"], role, actor=judge, model="m", seen_at=1
        )
    held = {"kind": "t3", "environment_id": machine, "thread_id": "other"}
    two.set(issue=two.db()["issue"] | {"current_worker": {"conversation": held}})
    if not refused:
        assert two.start()["ok"] and two.holder()["thread_id"] == "on-b"
        return
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    assert caught.value.code == "work_ticket_held" and two.holder() == held


def test_a_status_looks_once_at_the_threads_and_once_at_each_ticket(two: Two) -> None:
    two.start()
    two.use("b")
    two.start(take_over=True)
    two.use("a")
    (item,) = two.status()["local_items"]
    looks = list[float]()
    real = ticket_marks.open_threads

    def counted(state: Path, now: float) -> dict[str, Any]:
        looks.append(now)
        return real(state, now)

    issue, viewed = two.db()["issue"], list[str]()

    def view(key: str, **_: object) -> dict[str, Any]:
        viewed.append(key)
        return issue

    two.patch.setattr(ticket_marks, "open_threads", counted)
    two.patch.setattr(colophon_tickets, "view_issue", view)
    del item["goes_on_with"]
    for many in 1, 40:
        looks.clear()
        viewed.clear()
        # A folder around this one can keep the same ticket once more.
        items = [dict(item, colophon_key=f"EX-{at // 2}") for at in range(2 * many)]
        failed = work._who_goes_on(  # pyright: ignore[reportPrivateUsage]
            two.config, items, two.who, "ws-1", None, None
        )
        assert not failed and all("on-b" in one["goes_on_with"] for one in items)
        assert (len(looks), len(viewed)) == (1, many)


def test_the_contract_of_ones_own_lead_is_not_left_behind_by_itself(two: Two) -> None:
    two.start()
    two.contract()
    two.use("b")
    two.heard("on-a")
    far = {"environmentId": "env-a", "threadId": "on-a", "title": "Totals"}
    _in_t3(two, "on-b", lineage={}, delegatedFrom=far)
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    assert caught.value.code == "work_contract_elsewhere" and not two.item()
    assert "works on EX-1, and has given this thread its work." in caught.value.said
    assert two.holder()["thread_id"] == "on-a"


@pytest.mark.parametrize(
    "about",
    [
        None,
        {},
        {"lineage": {"relationshipToParent": "fork", "parentThreadId": "on-a"}},
        {"lineage": {"relationshipToParent": "subagent", "parentThreadId": "on-a"}},
        {"delegatedFrom": {"environmentId": "env-a", "threadId": "x", "title": "X"}},
        {"delegatedFrom": {"threadId": "on-a"}},
    ],
)
def test_a_ticket_stays_with_whoever_t3_does_not_name_as_the_lead(
    two: Two, about: dict[str, object] | None
) -> None:
    """The fourth names a thread of the same number on this machine, which is another one."""
    two.start()
    two.use("b")
    two.heard("on-a")
    if about is not None:
        _in_t3(two, "on-b", **about)
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    assert caught.value.code == "work_ticket_held" and not two.item()
    assert "has given this thread its work" not in caught.value.said


def test_a_status_says_what_it_could_not_read_and_asks_only_about_its_own_items(
    two: Two,
) -> None:
    two.start()
    assert "goes_on_with" not in two.status()["local_items"][0]
    two.set(refuse=["issue view"])
    said = two.status()
    assert "issue_view" in [one["call"] for one in said["ticket_warnings"]]
    two.who = Actor("another-one", "claude", True)
    before = two.db()["calls"].count("issue view")
    said = two.status()
    assert "issue_view" not in [one["call"] for one in said["ticket_warnings"]]
    assert two.db()["calls"].count("issue view") == before


def test_a_thread_that_is_not_open_any_more_holds_nothing(two: Two) -> None:
    two.start()
    two.use("b")
    two.heard("another one")
    assert two.start()["ok"] and two.holder()["thread_id"] == "on-b"


def test_a_ticket_that_is_done_is_not_started_by_mistake(two: Two) -> None:
    two.start()
    assert two.close(two.made("2"))["ok"]
    two.use("b")
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    assert caught.value.code == "work_ticket_done" and "EX-1 is done." in str(
        caught.value.said
    )
    assert two.start(take_over=True)["ok"]
    # Whoever had it may open its own item again, as ever.
    two.use("a")
    two.heard()
    assert two.start(take_over=True)["item"]["status"] == "in_progress"


def test_of_two_starts_at_the_same_moment_one_is_refused(two: Two) -> None:
    real = colophon_tickets.edit_issue

    def faster(*args: Any, **more: Any) -> dict[str, Any]:
        """The other machine enters itself between the look and the entry of this one."""
        two.patch.setattr(colophon_tickets, "edit_issue", real)
        two.use("a")
        two.start()
        two.use("b")
        return real(*args, **more)

    two.use("b")
    two.patch.setattr(colophon_tickets, "edit_issue", faster)
    with pytest.raises(work.LocalRefusal) as caught:
        two.start()
    assert caught.value.code == "work_ticket_held"
    assert two.holder()["thread_id"] == "on-a" and not two.item()


def test_a_takeover_in_the_same_workspace_needs_no_option(two: Two) -> None:
    two.start()
    two.contract()
    two.who = Actor("another-one", "claude", True)
    assert two.start()["item"]["thread_id"] == "another-one"
    assert two.holder()["thread_id"] == "another-one"


@pytest.mark.parametrize(
    ("ids", "held"),
    [
        (
            {"T3CODE_THREAD_ID": DELEGATED, "CODEX_THREAD_ID": "s-1"},
            {
                "kind": "native",
                "provider": "codex",
                "session_id": "s-1",
                "device": "env-a",
            },
        ),
        ({"T3CODE_THREAD_ID": DELEGATED}, {}),
        ({}, {}),
    ],
)
def test_who_has_no_number_that_colophon_takes_is_entered_as_a_session_or_not(
    two: Two, ids: dict[str, str], held: dict[str, str]
) -> None:
    """The start goes on in each case."""
    two.who = current_actor(ids)
    assert two.start()["ok"] and two.holder() == held
    calls = len(two.db()["calls"])
    assert two.start()["ok"]
    assert two.db()["calls"][calls:].count("issue edit") == 0


def test_a_ticket_that_takes_no_holder_still_starts(two: Two) -> None:
    two.set(refuse=["issue edit"])
    started = two.start()
    (said,) = started["ticket_warnings"]
    assert started["ok"] and said["call"] == "issue_holder"
    with pytest.raises(HarnessError, match="work_conversation_invalid"):
        colophon_tickets.edit_issue("EX-1", working_in={"kind": "t3", "thread_id": "1"})


# --- what can't be asked now ---------------------------------------------------------------------------------------------


def test_a_contract_made_offline_is_told_with_the_queue(two: Two) -> None:
    two.set(down=True)
    two.start()
    assert two.contract()["ticket_mark"] == "waiting" and not two.comments()
    (op,) = json.loads(two.item()["pending_sync_json"])
    assert op["op"] == "comment"  # Every older version can send it.
    two.set(down=False)
    assert two.sync()["ok"] and two.sync()["ok"]
    assert len(two.marks()) == 1 and two.item()["pending_sync_json"] == "[]"


def test_a_mark_whose_answer_was_lost_is_one_comment(
    two: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    two.start()
    real = colophon_tickets.comment_issue

    def lost(*args: Any, **more: Any) -> dict[str, Any]:
        real(*args, **more)
        raise HarnessError("colophon_timeout")

    monkeypatch.setattr(colophon_tickets, "comment_issue", lost)
    assert two.contract()["ticket_mark"] == "waiting"
    monkeypatch.setattr(colophon_tickets, "comment_issue", real)
    assert two.sync()["ok"]
    assert len(two.marks()) == 1 and two.item()["pending_sync_json"] == "[]"


def test_an_item_that_still_makes_its_ticket_gets_the_mark_behind_it(two: Two) -> None:
    two.set(down=True)
    started = work.start_work(
        two.config, two.shop, two.who, title="Totals", project_key="EX", offline=True
    )
    work.define_contract(
        two.config,
        two.shop,
        two.who,
        work_id=started["item"]["id"],
        criteria=[{"text": "f gives 2", "proof_class": "test"}],
    )
    two.set(down=False)
    assert two.sync()["ok"]
    assert two.item()["colophon_key"] == "EX-1" and len(two.marks()) == 1


def test_contracts_from_before_there_were_marks_are_told_once(two: Two) -> None:
    two.start()
    two.contract()
    with closing(sqlite3.connect(work.db_path(two.config, two.shop))) as db, db:
        db.execute("UPDATE work_items SET ticket_mark=''")
        columns = [row[1] for row in db.execute("PRAGMA table_info(work_items)")]
        names = ", ".join(one for one in columns if one != "id")
        db.execute(
            f"INSERT INTO work_items(id, {names}) WITH RECURSIVE n(i) AS (SELECT 2 UNION ALL SELECT i+1 FROM n WHERE i<20) "
            f"SELECT 'EX-'||i, {names.replace('colophon_key', chr(39) + 'EX-' + chr(39) + '||i')} FROM n, work_items w WHERE w.id='EX-1'"
        )
    two.set(comments=[], keys=[])
    said: list[str] = []
    with work.open_db(two.config, two.shop, write=True) as conn:
        conn.set_trace_callback(said.append)
        work._queue_marks(conn, 1000, limit=50)  # pyright: ignore[reportPrivateUsage]
        conn.set_trace_callback(None)
        count = "SELECT count(*) FROM work_items WHERE ticket_mark!='' AND pending_sync_json LIKE '%\"mark\"%'"
        assert conn.execute(count).fetchone()[0] == 20 and len(said) == 2
    assert two.sync()["ok"] and two.sync()["ok"]
    assert len(two.marks()) == 20 and len(set(two.marks())) == 20


def test_a_close_that_reaches_no_colophon_is_not_certified_and_looks_later(
    two: Two,
) -> None:
    commit = _both(two)
    two.set(down=True)
    done = two.close(commit)
    (said,) = [
        one
        for one in done["decision"]["certification"]["reasons"]
        if one.startswith("contracts_not_looked_for")
    ]
    assert done["ok"] and not done["certified"] and "EX-1 could not be reached" in said
    two.set(down=False)

    synced = two.sync()
    assert synced["errors"] == ["EX-1: work_contract_elsewhere"]
    assert two.db()["issue"]["status"] == "in_progress" and len(two.comments()) == 1
    (waiting,) = work.status_work(two.config, two.shop, two.who)["waiting_tickets"]
    assert "nothing sent, it has a contract that this item doesn't have" in waiting
    assert "harness work start --ticket EX-1 --take-over" in waiting

    # The other one closes. After that this message may go out.
    two.use("a")
    assert two.close(two.made("2"))["ok"]
    two.use("b")
    assert two.sync()["ok"] and len(two.comments()) == 3


def test_a_ticket_that_is_reached_but_not_read_to_the_end_holds_the_close(
    two: Two,
) -> None:
    commit = _both(two)
    for number in range(3):
        db = two.db()
        db["comments"].insert(
            0, {"body": f"{number}", "created_at": "2026-12-24T11:00:00Z"}
        )
        two.set(comments=db["comments"], page=2)

    def breaks(*_: object) -> Iterator[dict[str, Any]]:
        yield {"body": "one more"}
        raise HarnessError("work_ticket_check_history")

    for older in None, breaks:
        done = two.close(commit, older=older)
        assert not done["ok"] and any(
            one.startswith("ticket_comments_unread") for one in done["reasons"]
        )
    # Read to the end, the mark on its last page counts.
    done = two.close(commit)
    assert any(one.startswith("contract_elsewhere") for one in done["reasons"])
    # A close that waits is held in the same way, and tried again by the next sync.
    two.set(down=True)
    assert two.close(commit)["ok"]
    two.set(down=False)
    assert two.sync(older=breaks)["errors"] == ["EX-1: work_ticket_comments_unread"]
    assert two.sync()["errors"] == ["EX-1: work_contract_elsewhere"]
    assert two.db()["issue"]["status"] == "in_progress"


def test_a_note_that_quotes_a_close_ends_nobody_elses_contract(two: Two) -> None:
    commit = _both(two)
    ((mark, _),) = ticket_marks.standing(two.comments()).items()
    quoted = f"see before:\n- Contract: item `{mark}`"
    done = two.close(commit, unverified_close=True, unverified_reason="x", note=quoted)
    assert done["ok"] and quoted in two.comments()[0]
    assert ticket_marks.standing(two.comments()) == {mark: "env-a"}
    # Neither does the note of an item that has a contract itself.
    two.start(take_over=True)
    own = two.item()["ticket_mark"]
    said = f"**Harness land** (`EX-1`)\n- Contract: item `{own}`\n- Note: {quoted}"
    marks = [said, ticket_marks.has(own), ticket_marks.has(mark)]
    assert list(ticket_marks.standing(marks)) == [mark]


def test_the_take_over_that_a_waiting_close_asks_for_leads_to_the_close(
    two: Two,
) -> None:
    """B has closed without Colophon. What still waits there keeps its take-over from nobody."""
    commit = _both(two)
    two.set(down=True)
    assert two.close(commit)["ok"]
    two.set(down=False)
    assert two.sync()["errors"] == ["EX-1: work_contract_elsewhere"]
    begun = two.start(take_over=True)
    assert begun["ok"] and "does not say yet" not in begun["warning"]
    own = two.item()["ticket_mark"]
    assert list(ticket_marks.standing(two.comments())) == [own]
    done = two.close(commit)
    assert done["ok"], done["reasons"]
    # The first one takes the old close out of the queue, which counts for nothing since the item was opened again.
    two.sync()
    two.sync()
    assert two.db()["issue"]["status"] == "done"


@pytest.mark.parametrize("then", ["sync", "close", "take over again"])
def test_a_take_over_that_could_not_be_said_is_named_and_said_next(
    two: Two, then: str
) -> None:
    commit = _both(two)
    two.set(refuse=["issue comment"])
    begun = two.start(take_over=True)
    assert "EX-1 does not say yet that this item goes on instead" in begun["warning"]
    two.set(refuse=[])
    if then == "sync":
        assert two.sync()["ok"]
    elif then == "take over again":
        assert "does not say yet" not in two.start(take_over=True)["warning"]
    done = two.close(commit)
    assert done["ok"], done["reasons"]
    assert two.db()["issue"]["status"] == "done"
    # However often it was tried, it is said once, and it names the item it goes on instead of.
    assert (
        sum(one.startswith("**Harness contract taken") for one in two.comments()) == 1
    )


def _local(two: Two, *, contract: bool) -> str:
    """An item that has no ticket yet, because it was begun without Colophon."""
    begun = work.start_work(
        two.config, two.shop, two.who, title="Totals", project_key="EX", offline=True
    )
    wid = begun["item"]["id"]
    if contract:
        criteria = [{"text": "f gives 2", "proof_class": "test", "required": False}]
        work.define_contract(
            two.config, two.shop, two.who, work_id=wid, criteria=criteria
        )
    return wid


def _bind(two: Two, wid: str, **more: Any) -> dict[str, Any]:
    return work.complete_pending_create(
        two.config,
        two.shop,
        two.who,
        work_id=wid,
        ticket_key="EX-1",
        older=two.older,
        **more,
    )


@pytest.mark.parametrize("before", [False, True])
def test_a_contract_from_before_the_ticket_is_told_when_the_item_gets_one(
    two: Two, before: bool
) -> None:
    """`before`: an older version wrote the contract, so the item has no mark at all."""
    wid = _local(two, contract=True)
    if before:
        with work.open_db(two.config, two.shop, write=True) as conn:
            queue = "json_remove(pending_sync_json, '$[1]')"
            conn.execute(
                f"UPDATE work_items SET ticket_mark='', pending_sync_json={queue}"
            )
    bound = _bind(two, wid)
    assert bound["warning"] == "" and bound["item"]["synced"]
    assert list(ticket_marks.standing(two.comments()).values()) == ["env-a"]
    two.use("b")
    with pytest.raises(HarnessError, match="work_contract_elsewhere"):
        two.start()


def test_an_item_that_gets_a_ticket_takes_its_contract_over_or_not_at_all(
    two: Two,
) -> None:
    two.start()
    two.contract()
    two.use("b")
    wid = _local(two, contract=True)
    two.set(down=True)
    with pytest.raises(HarnessError, match="work_take_over_unread"):
        _bind(two, wid, take_over=True)
    assert two.item()["colophon_key"] == ""
    two.set(down=False)
    with pytest.raises(HarnessError, match="work_contract_elsewhere"):
        _bind(two, wid)
    two.set(refuse=["issue comment"])
    assert (
        "goes on instead of the other one" in _bind(two, wid, take_over=True)["warning"]
    )
    two.set(refuse=[])
    done = two.close(two.made("2"))
    assert done["ok"], done["reasons"]


def test_an_item_does_not_get_a_ticket_that_is_done_by_mistake(two: Two) -> None:
    wid = _local(two, contract=True)
    two.set(issue=two.db()["issue"] | {"status_category": "done"})
    with pytest.raises(HarnessError, match="work_ticket_done"):
        _bind(two, wid)


def test_a_close_whose_answer_was_lost_looks_again_before_it_is_sent_again(
    two: Two,
) -> None:
    two.use("b")
    two.start(offline=True)
    commit = two.made("3")
    two.set(lost="request")
    assert two.close(commit)["queued_sync"]
    two.use("a")
    two.start(offline=True)
    two.contract()
    two.sync()
    assert len(two.marks()) == 1
    two.use("b")
    assert two.sync()["errors"] == ["EX-1: work_contract_elsewhere"]
    assert two.db()["issue"]["status"] == "in_progress"


def test_a_close_that_had_arrived_is_over_whatever_came_after_it(two: Two) -> None:
    """Its answer was lost, and then somebody began again and wrote a contract."""
    two.use("b")
    two.start(offline=True)
    commit = two.made("3")
    two.set(lost="answer")
    assert two.close(commit)["queued_sync"]
    assert two.db()["issue"]["status"] == "done"
    db = two.db()
    two.set(comments=[{"body": ticket_marks.has("c" * 12)}, *db["comments"]])
    two.sync()
    assert two.db()["calls"].count("issue move") == 1
    assert json.loads(two.item()["pending_sync_json"]) == []


def test_without_t3_two_machines_are_not_taken_for_one(two: Two) -> None:
    for name in "ab":
        (two.base / name / ".t3/userdata/environment-id").unlink()
    two.patch.delenv("T3CODE_THREAD_ID")
    who = {name: Actor(f"sess-{name}", "claude", False) for name in "ab"}
    two.who = who["a"]
    two.start()
    assert two.holder()["session_id"] == "sess-a"
    two.use("b")
    two.patch.delenv("T3CODE_THREAD_ID")
    two.who = who["b"]
    two.start(offline=True)
    with pytest.raises(HarnessError, match="work_ticket_held"):
        two.start()
    # On its own machine another session takes the item over, as ever.
    two.use("a")
    two.patch.delenv("T3CODE_THREAD_ID")
    two.who = Actor("sess-c", "claude", False)
    assert two.start()["ok"] and two.holder()["session_id"] == "sess-c"


@pytest.mark.parametrize("mine", [True, False])
def test_a_ticket_made_later_names_its_owner_only_if_that_is_the_sender(
    two: Two, mine: bool
) -> None:
    owner = Actor("sess-9", "claude", False)
    two.who = owner
    _local(two, contract=False)
    two.who = owner if mine else Actor("on-a", "claude", True)
    assert two.sync()["ok"]
    held = two.holder()
    if mine:
        assert (held["kind"], held["session_id"]) == ("native", "sess-9")
    else:
        assert held == {}


def test_a_close_that_waited_leaves_the_ticket_for_every_name_of_its_owner(
    two: Two,
) -> None:
    """A delegated thread is entered as the session of its program."""
    two.patch.setenv("T3CODE_THREAD_ID", DELEGATED)
    two.patch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
    two.who = current_actor()
    two.start()
    assert two.holder()["session_id"] == "s-1"
    commit = two.made("2")
    two.set(down=True)
    assert two.close(commit)["ok"]
    two.set(down=False)
    assert two.sync()["ok"]
    assert two.db()["issue"]["status"] == "done" and two.holder() == {}


def test_closed_items_are_not_read_for_marks(two: Two) -> None:
    two.start()
    with work.open_db(two.config, two.shop, write=True) as conn:
        asked: list[str] = []
        conn.set_trace_callback(asked.append)
        for more in {"work_id": "EX-1"}, {"limit": 50}:
            work._queue_marks(conn, 1000, **more)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
        conn.set_trace_callback(None)
        plans = [
            " ".join(str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {one}"))
            for one in asked
        ]
    assert len(plans) == 2 and "SEARCH work_items USING" in plans[0]
    assert "USING INDEX work_active_summary" in plans[1]
    assert "TEMP B-TREE" not in plans[1]


# --- what counts as a mark -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("oldest_first", "held"),
    [
        (["A has"], {"a": "env-a"}),
        (["A has", "B takes A"], {"b": "env-b"}),
        (["A has", "B takes A", "A takes B"], {"a": "env-a"}),
        (["A has", "B has"], {"a": "env-a", "b": "env-b"}),
        (["A has", "B has", "A ends"], {"b": "env-b"}),
        (["A has", "A ends", "A has"], {"a": "env-a"}),
        (["A has", "other words", "A has, somebody says"], {"a": "env-a"}),
        (["A has, somebody says"], {}),
    ],
)
def test_what_stands_on_a_ticket_follows_from_its_order(
    monkeypatch: pytest.MonkeyPatch, oldest_first: Sequence[str], held: dict[str, str]
) -> None:
    numbers = {"A": "a" * 12, "B": "b" * 12}

    def said(words: str) -> str:
        who, _, what = words.partition(" ")
        monkeypatch.setattr(threads, "machine", lambda: f"env-{who.lower()}")
        if what == "has":
            return ticket_marks.has(numbers[who]).replace("\n", "\r\n") + "\n"
        if what == "ends":
            return f"**Harness land** (`EX-1`)\n{ticket_marks.ends(numbers[who])}\n- Landed commit: `1`\n\nRef 1"
        if what.startswith("takes "):
            return ticket_marks.takes_over(numbers[who], [numbers[what[-1]]])
        if what.startswith("has"):
            return f"I read: {ticket_marks.has(numbers[who])}"
        return words

    bodies = [said(one) for one in oldest_first]
    assert ticket_marks.standing(reversed(bodies)) == {
        number * 12: machine for number, machine in held.items()
    }


def test_the_command_says_what_to_do(
    two: Two, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _both(two)
    monkeypatch = two.patch
    monkeypatch.chdir(two.shop)
    capsys.readouterr()
    assert workflow.run_work(["land", "EX-1", f"--sha={commit}"]) == 3
    assert "contract_elsewhere: EX-1 has a contract" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        workflow.run_work(["start", "Totals", "--take-over"])
    assert workflow.run_work(["start", "--ticket", "EX-1", "--take-over"]) == 0
    assert workflow.run_work(["land", "EX-1", f"--sha={commit}"]) == 0
