"""What became of each word of the owner. The threads and all that is said in them are invented."""

import json
import re
import sqlite3
import sys
import time
import zlib
from collections.abc import Callable, Collection
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests import t3_tables
from tests.test_move import World
from tests.test_move import world as world
from tests.test_neighbours import Machine
from tests.test_neighbours import another as another
from tests.test_neighbours import one as one

import harness_cli
from harness_cli import move as command
from harness_core import (
    credential_text,
    migration_view,
    move,
    neighbours,
    neighbours_list,
    paths,
    radar,
    vault,
    vault_take,
    waiting,
    words,
)
from harness_core.errors import HarnessError
from harness_core.history_t3 import ATTACHMENT_ONLY
from harness_core.move_there import No

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
MESSAGES = "orchestration_v2_projection_messages"
ITEMS = "orchestration_v2_projection_turn_items"
THREADS = "orchestration_v2_projection_threads"
RUNS = "orchestration_v2_projection_runs"
NOON = datetime(2026, 12, 25, 12, tzinfo=UTC).timestamp()
MIN = 60.0
# In two pieces, so that no check takes it for the address of a real thread.
LINK = "t3" + "-"
INVENTED = "Kite-Invented-77"
TOLD = "It goes into the vault now."


def stamp(when: float) -> str:
    then = datetime.fromtimestamp(when, UTC)
    return then.strftime("%Y-%m-%dT%H:%M:%S.") + f"{then.microsecond // 1000:03d}Z"


class Desk:
    """T3 with two projects, and a clock that goes on as somebody says something."""

    cap: pytest.CaptureFixture[str]

    def __init__(self, home: Path) -> None:
        self.home, self.now, self.n = home, NOON, 0
        self.state = home / ".local/state/agent-harness"
        self.state.mkdir(parents=True)
        t3 = home / ".t3/userdata"
        (t3 / "attachments").mkdir(parents=True)
        self.attachments = t3 / "attachments"
        (t3 / "environment-id").write_text("this-machine")
        self.db = t3 / "statev2.sqlite"
        with closing(sqlite3.connect(self.db)) as db:
            t3_tables.make(db)
            for name in ("shop", "other"):
                (home / name).mkdir()
                row = (name, name.title(), str(home / name))
                db.execute("INSERT INTO projection_projects(project_id, title, workspace_root) VALUES(?, ?, ?)", row)  # fmt: skip
            db.commit()
        self.thread("lead")

    def sql(self, text: str, *values: object) -> None:
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(text, values)
            db.commit()

    def thread(self, name: str, project: str = "shop", **about: Any) -> None:
        row = (name, project, f"The work of {name}", json.dumps(about))
        self.sql(f"INSERT OR REPLACE INTO {THREADS}(thread_id, project_id, title, payload_json) VALUES(?, ?, ?, ?)", *row)  # fmt: skip

    def says(
        self,
        text: str,
        to: str = "lead",
        by: str = "user",
        source: str = "web",
        came: float = 0.0,
        kind: str = "m",
        **more: Any,
    ) -> str:
        """Somebody writes to a thread. Returns the short name that the word has."""
        self.now, self.n = self.now + MIN, self.n + 1
        at = stamp(self.now)
        about = {"text": text, "createdBy": by, "creationSource": source, **more}
        row = (f"{kind}{self.n}", to, at, stamp(self.now + came), json.dumps(about))
        self.sql(f"INSERT INTO {MESSAGES}(message_id, thread_id, role, created_at, updated_at, payload_json) VALUES(?, ?, 'user', ?, ?, ?)", *row)  # fmt: skip
        self.now += came
        return words.handles([(to, at)])[to, at]

    def agent(self, text: str = "Handed in.", to: str = "lead") -> None:
        self.says(text, to, "agent", "mcp", senderThreadId="writer")

    def summary(self, of: str = "lead", kind: str = "compaction") -> None:
        self.now, self.n = self.now + MIN, self.n + 1
        row = (f"i{self.n}", of, kind, stamp(self.now))
        self.sql(f"INSERT INTO {ITEMS}(turn_item_id, thread_id, type, status, updated_at) VALUES(?, ?, ?, 'completed', ?)", *row)  # fmt: skip

    def run_(
        self, status: str, asked: float, began: float = 0, name: str = "r1", **more: Any
    ) -> None:
        """A turn of the lead."""
        about = more | ({"startedAt": stamp(began)} if began else {})
        ordinal = f"(SELECT coalesce(max(ordinal), 0) + 1 FROM {RUNS})"
        row = (name, status, stamp(asked), json.dumps(about))
        self.sql(f"INSERT OR REPLACE INTO {RUNS}(run_id, thread_id, ordinal, status, requested_at, payload_json) VALUES(?, 'lead', {ordinal}, ?, ?, ?)", *row)  # fmt: skip

    def step(
        self,
        me: str = "lead",
        wait: float = 1.0,
        room: int = 9000,
        begins: bool = False,
    ) -> str:
        self.now += wait
        return words.beside(self.state, me, self.now, begins, room)

    def note(self, *given: str, me: str = "lead", **more: Any) -> dict[str, Any]:
        self.now += 1
        return words.note(self.state, me, given, now=self.now, **more)

    def run(self, *args: str, ok: bool = True) -> str:
        """The same at a shell."""
        self.now += 1
        code = harness_cli.main(["desk", *args])
        out = self.cap.readouterr().out
        assert code == (0 if ok else 3), out
        return out

    def open(self, me: str = "lead", full: bool = False) -> str:
        found = words.listing(self.state, me, self.home / "shop", self.now)
        return "\n".join(words.render(found, full))


@pytest.fixture
def desk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Desk:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setattr(words, "zone", lambda: UTC)
    made = Desk(tmp_path)
    made.cap = capsys
    monkeypatch.setattr(time, "time", lambda: made.now)
    monkeypatch.chdir(tmp_path / "shop")
    # Other agents write to it, so it is a lead.
    made.agent()
    assert made.step() == ""
    return made


# ---- A new word ---------------------------------------------------------------------------------------------------------


def test_a_new_word_is_named_once_and_then_every_ten_minutes_until_it_has_a_note(
    desk: Desk,
) -> None:
    one = desk.says("Why is the list so slow?")
    said = desk.step()
    assert said.startswith("1 word of the owner without a note of what became of it: ")
    assert f'{one} (12:02 "Why is the list so slow?")' in said
    assert "harness desk note" in said and "--nothing" in said
    assert desk.step() == "" and desk.step(wait=8 * MIN) == ""
    assert one in desk.step(wait=3 * MIN)
    # A new one is named at once, together with the old one.
    two = desk.says("And make it blue")
    assert (said := desk.step()).startswith("2 words of the owner") and two in said
    done = desk.note(one, two, matter="The list", to="working", said="a writer is at it")  # fmt: skip
    assert done["left"] == [] and done["matter"].id == 1
    assert desk.step(wait=60 * MIN) == ""


def test_what_needs_nothing_is_closed_with_one_word(desk: Desk) -> None:
    some = [desk.says(text) for text in ("yes", "Continue", "ok")]
    assert desk.step().startswith("3 words of the owner")
    assert desk.note(",".join(some[:2]), some[2], nothing=True)["left"] == []
    assert desk.step(wait=60 * MIN) == ""
    assert desk.open() == "Nothing that the owner has said is noted as open here."


def test_a_command_of_t3_is_no_word(desk: Desk) -> None:
    desk.says("/compact")
    assert desk.step() == ""
    desk.says("/compact is too slow, look at that")
    assert "too slow" in desk.step()


def test_one_word_can_be_about_several_matters_and_several_about_one(
    desk: Desk,
) -> None:
    one = desk.says("1. faster 2. blue 3. ask Kim")
    two = desk.says("really faster please")
    desk.note(one, matter="Faster", to="working")
    desk.note(one, matter="Blue")
    desk.note(one, matter="Ask Kim", to="waits", said="Who is Kim?")
    assert desk.note(two, matter="1")["matter"].words[1][1].endswith("12:03:01.000Z")
    said = desk.open()
    assert said.splitlines()[0] == "What the owner has said in Shop: 3 open"
    assert said.index("Waits for the owner (1)") < said.index("Being worked on (1)")
    assert said.index("Being worked on (1)") < said.index("Heard, not begun (1)")
    assert '12:02 "1. faster 2. blue 3. ask Kim", and 1 more' in said
    assert "Ask Kim. Who is Kim? (12:03)" in said


def test_a_word_counts_from_when_it_came_and_has_the_time_at_which_it_was_typed(
    desk: Desk,
) -> None:
    """A phone without a network sends it later. An agent has written meanwhile, and somebody has looked."""
    typed = desk.now + MIN
    desk.agent("Something else")
    desk.step()
    desk.now = typed - MIN
    desk.says("Typed on the train", came=30 * MIN)
    assert f'({words._clock(typed, desk.now, UTC)} "Typed on the train")' in desk.step()  # pyright: ignore[reportPrivateUsage]


# ---- Who counts as the owner --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("by", "source", "more"),
    [
        ("agent", "mcp", {"senderThreadId": "writer"}),
        ("agent", "server", {"notification": {}}),
        ("agent", "provider", {}),
        ("agent", "mcp", {"linkedSender": {"threadId": "x", "environmentId": "y"}}),
        # This is how everything stands there that came in with a thread from another machine, also what agents wrote.
        ("user", "server", {}),
        ("user", "mcp", {}),
        ("user", "provider", {}),
        # T3 stores some answers on a card, and what a schedule sends, like something typed.
        ("user", "web", {"kind": "async-answer:"}),
        ("user", "mobile", {"kind": "approval-feedback:"}),
        ("user", "web", {"kind": "scheduled-task-message:"}),
        ("user", "web", {"scheduledTaskId": "every-morning"}),
    ],
)
def test_only_what_the_owner_has_typed_counts(
    desk: Desk, by: str, source: str, more: dict[str, Any]
) -> None:
    desk.says("Please stop everything", by=by, source=source, **more)
    assert desk.step() == ""
    assert "Nothing" in desk.open()


@pytest.mark.parametrize("source", ["web", "mobile", "a new app"])
def test_whatever_program_the_owner_types_in_counts(desk: Desk, source: str) -> None:
    desk.says("Stop everything", source=source)
    assert "Stop everything" in desk.step()


def test_an_ordinary_conversation_is_left_alone_until_another_agent_writes(
    desk: Desk,
) -> None:
    desk.thread("chat")
    assert desk.step("chat") == ""
    first = desk.says("What is a list?", "chat")
    desk.summary("chat")
    assert desk.step("chat") == "" and desk.step("chat", wait=60 * MIN) == ""
    # From now on it leads others. What was said before counts too.
    desk.agent(to="chat")
    assert first in desk.step("chat")


def test_what_was_typed_before_anybody_kept_this_is_not_asked_for(desk: Desk) -> None:
    desk.thread("old")
    old = [desk.says(f"wish {n}", "old") for n in range(277)]
    desk.agent(to="old")
    assert desk.step("old", wait=20 * MIN) == ""
    assert desk.step("old", wait=60 * MIN) == ""
    # Somebody can say something of one all the same.
    last = words.earlier(desk.state, "old", 3)
    assert [text for *_, text in last] == ["wish 274", "wish 275", "wish 276"]
    assert last[-1][0].startswith(old[-1])
    assert desk.step("old", wait=60 * MIN) == ""
    desk.note(last[-1][0], me="old", matter="The last wish", to="waits")
    assert '"wish 276"' in desk.open("old")


def test_the_first_word_in_a_new_thread_counts_because_it_is_the_task(
    desk: Desk,
) -> None:
    """T3 has the message before the first turn begins, and only then somebody looks."""
    desk.thread("new")
    one = desk.says("You lead the shop. Begin with the list.", "new")
    assert desk.step("new", wait=2 * MIN) == ""
    desk.agent(to="new")
    assert one in desk.step("new")


def test_a_message_that_nobody_can_read_is_no_word(desk: Desk) -> None:
    desk.says("x")
    desk.sql(f"UPDATE {MESSAGES} SET payload_json = '{{' WHERE message_id = 'm{desk.n}'")  # fmt: skip
    assert desk.step() == ""


def test_whoever_writes_notes_leads_also_if_t3_names_no_agent(desk: Desk) -> None:
    desk.thread("quiet")
    desk.note(desk.says("Blue", "quiet"), me="quiet", matter="Blue")
    desk.summary("quiet")
    assert "Matter 1, heard, not begun: Blue" in desk.step("quiet")
    # An agent that only reports back by itself counts too.
    desk.thread("other")
    desk.says("Red", "other")
    desk.says("Done", "other", "agent", "server", delegatedCompletion={"taskId": "x"})
    assert "Red" in desk.step("other")


# ---- What an agent has lost ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["compaction", "handoff", "a fresh session"])
def test_after_a_break_the_open_ones_come_back_word_for_word_once(
    desk: Desk, kind: str
) -> None:
    long = "The list must show every bill.\n\nAlso those of last year, and by city."
    one, two = desk.says(long), desk.says("And blue")
    three = desk.says("Forget the export")
    desk.step()
    desk.note(one, matter="The list", to="working", said="a writer is at it")
    desk.note(two, matter="Blue", to="done", said="live since noon")
    if kind == "a fresh session":
        desk.run_("running", desk.now + 1, desk.now + 1, freshContext=True)
    else:
        desk.summary(kind=kind)
    said = desk.step()
    assert said.startswith("What the owner has said and what is not done yet, word for word")  # fmt: skip
    assert f"Matter 1, being worked on: The list (12:04: a writer is at it)\n  {one}, 12:02: {long}" in said  # fmt: skip
    assert f"Without a note yet:\n  {three}, 12:04: Forget the export" in said
    assert said.index("Without a note") < said.index("Matter 1")
    assert "And blue" not in said, "what is done is no longer needed"
    assert said.count("harness desk note") == 1
    # Once, and the ten minutes begin anew.
    assert desk.step() == "" and desk.step(wait=8 * MIN) == ""
    assert "Forget the export" in desk.step(wait=3 * MIN)


def test_a_fresh_session_counts_from_when_it_began_and_also_once_it_is_over(
    desk: Desk,
) -> None:
    """It can wait in the queue while the turn before it is summed up, and a short one ends before anybody looks."""
    desk.note(desk.says("Blue"), matter="Blue")
    desk.run_("queued", desk.now + 10, freshContext=True)
    desk.now += 20
    desk.summary()
    assert "Blue" in desk.step() and desk.step(wait=30) == ""
    desk.run_("running", desk.now - 40, desk.now, freshContext=True)
    assert "Blue" in desk.step() and desk.step(wait=30) == ""
    desk.run_("completed", desk.now + 1, desk.now + 2, "r2", freshContext=True)
    desk.run_("running", desk.now + 5, desk.now + 5, "r3")
    assert "Blue" in desk.step(wait=9) and desk.step(wait=30) == ""


@pytest.mark.parametrize("room", [0, 50, 150, 400])
def test_what_has_no_room_comes_at_a_later_step_and_is_not_forgotten(
    desk: Desk, room: int
) -> None:
    """Messages from the queue come first and can take nearly all of it."""
    one = desk.says("Why is the list so slow?")
    if room < 300:
        assert desk.step(room=room) == ""
    assert one in desk.step()
    desk.summary()
    assert desk.step(room=room) == ""
    assert "Why is the list so slow?" in desk.step()


def test_a_new_lead_reads_at_its_next_turn_what_a_finished_one_has_left_open(
    desk: Desk,
) -> None:
    desk.thread("old")
    first, bare = desk.says("Repair the checkout", "old"), desk.says("Look at bill 7", "old")  # fmt: skip
    desk.agent(to="old")
    desk.step("old")
    desk.note(first, me="old", matter="Checkout", to="working")
    assert desk.step(begins=True) == "", "that one still works"
    desk.thread("old", settledOverride="settled")
    assert desk.step() == "", "not in the middle of something else"
    said = desk.step(begins=True)
    assert said.startswith("Another thread of this project is finished and has left this open.")  # fmt: skip
    assert "Repair the checkout" in said and "Look at bill 7" in said
    assert desk.step(begins=True) == "" and desk.step(wait=8 * MIN, begins=True) == ""
    # Somebody has to say something of what has no note yet.
    assert bare in desk.step(wait=3 * MIN)
    # Whoever works in a folder of its own is no lead of the project.
    desk.thread("writer", worktreePath="/tree")
    desk.agent(to="writer")
    desk.step("writer")
    assert desk.step("writer", begins=True) == ""
    # If somebody goes on in the old one, its words are its own again.
    desk.thread("old")
    assert desk.step(wait=30 * MIN, begins=True) == ""
    assert bare in desk.step("old", wait=30 * MIN)
    desk.thread("old", settledOverride="settled")
    assert bare in desk.step(wait=30 * MIN)
    desk.note(bare, matter="1")
    assert desk.step(wait=30 * MIN) == ""
    desk.summary()
    assert "Look at bill 7" in desk.step(), "it has the matter from then on"


def test_only_what_a_finished_lead_has_left_here_comes_to_another_one(
    desk: Desk,
) -> None:
    """A conversation that the owner has put away left nothing, and a lead that has moved takes its own along."""
    for name in ("chat", "away", "first"):
        desk.thread(name)
        desk.says(f"What {name} was told", name)
        if name != "chat":
            desk.agent(to=name)
        desk.step(name)
        words_ = words.earlier(desk.state, name, 1)
        if name != "chat":
            desk.note(words_[0][0], me=name, matter=f"The matter of {name}")
        desk.says(f"More for {name}", name)
        desk.step(name)
    desk.thread("chat", archivedAt="2026-12-25T10:00:00.000Z")
    desk.thread("away", handoff={"state": "departed"})
    desk.thread("first", settledOverride="settled")
    desk.summary()
    said = desk.step()
    assert "The matter of first" in said and "More for first" in said
    assert "chat" not in said and "away" not in said
    # On its new machine it has another address. Here its list is only counted.
    words.went(desk.state, "away", "env-b", "there", desk.now)
    desk.summary()
    assert "away" not in desk.step()


def test_a_break_without_anything_open_says_nothing(desk: Desk) -> None:
    desk.note(desk.says("Blue"), matter="Blue", to="done")
    desk.summary()
    assert desk.step() == ""
    desk.says("Green")
    assert desk.step().startswith("1 word of the owner without")


def test_a_picture_is_named_with_its_file_because_no_summary_keeps_it(
    desk: Desk,
) -> None:
    file = desk.attachments / "lead-7f3a.png"
    file.write_bytes(b"")
    picture = {"type": "image", "id": "lead-7f3a", "name": "CleanShot.png"}
    (desk.attachments / "lead-7f3a1.png").write_bytes(b"")
    gone = {"type": "file", "id": "lead-dead", "name": "list.csv"}
    one = desk.says(ATTACHMENT_ONLY, attachments=[picture])
    link = f"Look ![CleanShot.png]({LINK}context://v1/image/image_1) and [list.csv]({LINK}context://v1/file/file_1)"
    two = desk.says(link, attachments=[picture, gone])
    assert f'{one} (12:02 "[picture]"), {two} (12:03 "Look [picture] and [file list.csv]")' in desk.step()  # fmt: skip
    desk.summary()
    said = desk.step()
    assert f"{one}, 12:02: [Picture: {file}]" in said
    assert f"Look [picture] and [file list.csv]\n[Picture: {file}]\n[File: T3 no longer has it]" in said  # fmt: skip


def test_a_quotation_of_an_agent_stands_for_itself_and_the_words_stay(
    desk: Desk,
) -> None:
    link = f"[Assistant quote]({LINK}citation://v1/environment/mcp%3Alaunch)"
    desk.says(f"I like {link} very much")
    assert '"I like [quotation] very much"' in desk.step()


def test_no_password_is_brought_back(desk: Desk) -> None:
    secret = "ghp_" + "a1B2" * 9
    one = desk.says(f"The key is {secret}, use it for the list")
    said = desk.step()
    desk.note(one, matter=f"Use {secret}", to="working", said=f"with {secret}")
    desk.summary()
    said += desk.step() + desk.open(full=True)
    said += words.whole(desk.state, "lead", one)
    assert secret not in said and said.count("use it for the list") >= 3


class Vault:
    """What was handed to the vault, and under which names it has it."""

    def __init__(self) -> None:
        self.given: list[tuple[str, str]] = []
        self.names: dict[tuple[str, str], list[str]] = {}
        self.asked, self.says, self.folder = 0, TOLD, ""

    def typed(
        self, _: paths.HarnessPaths, thread: str, at: object, text: str, folder: str
    ) -> str:
        self.folder = folder
        self.given.append((thread, text))
        if INVENTED not in text:
            return ""
        self.names[thread, str(at)] = [f"chat-password-{len(self.names) + 1}"]
        return self.says

    def typed_names(
        self, _: paths.HarnessPaths, words: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str], list[str]]:
        self.asked += 1
        return {word: self.names[word] for word in words if word in self.names}


@pytest.fixture
def safe(monkeypatch: pytest.MonkeyPatch) -> Vault:
    made = Vault()
    monkeypatch.setattr(vault_take, "typed", made.typed)
    monkeypatch.setattr(vault, "typed_names", made.typed_names)
    return made


def test_a_password_goes_into_the_vault_once_and_its_name_stands_in_its_place(
    desk: Desk, safe: Vault
) -> None:
    # In an ordinary conversation as well, which has no list.
    desk.thread("chat")
    text = f"The password is {INVENTED}, use it for the shop"
    desk.says(text, "chat")
    assert desk.step("chat") == TOLD and desk.step("chat") == ""
    assert safe.folder == str(desk.home / "shop")
    one = desk.says(text)
    said = desk.step()
    assert said.startswith(f"{TOLD}\n\n1 word of the owner") and INVENTED not in said
    desk.note(one, matter="The shop")
    assert desk.step(wait=30) == ""
    assert safe.given == [("chat", text), ("lead", text)]
    desk.summary()
    line = "The password is [password removed], use it for the shop\n[It lies in the vault as chat-password-2]"
    for said in (desk.step(), desk.open(full=True), words.whole(desk.state, "lead", one)):  # fmt: skip
        assert line in said and INVENTED not in said
    del safe.names["lead", next(at for of, at in safe.names if of == "lead")]
    said = desk.open(full=True)
    assert "[password removed], use" in said and "lies in the vault" not in said


def test_only_what_somebody_has_typed_goes_into_the_vault(
    desk: Desk, safe: Vault
) -> None:
    text = f"The password is {INVENTED}"
    desk.agent(text)
    desk.says(text, kind="async-answer:")
    desk.says(text, kind="scheduled-task-message:")
    desk.says(text, source="server")
    desk.says("/compact")
    assert desk.step() == "" and not safe.given


def test_what_the_vault_says_is_lost_to_nobody_who_looks_at_the_list_first(
    desk: Desk, safe: Vault
) -> None:
    """The step that would have said it comes only after the command."""
    old = desk.says("Blue")
    desk.step()
    one = desk.says(f"The password is {INVENTED}")
    assert one in desk.run("open")
    desk.says(f"I mean {INVENTED}")
    assert one in desk.run("open")
    desk.note(old, matter="The colour")
    words.pack(desk.state, "lead", "there", desk.now)
    assert len(safe.given) == 1, "only Blue"
    said = desk.step()
    assert said.startswith(TOLD) and said.count(TOLD) == 1
    assert [text for _, text in safe.given[1:]] == [f"The password is {INVENTED}", f"I mean {INVENTED}"]  # fmt: skip
    assert TOLD not in desk.step(wait=700) and len(safe.given) == 3


def test_what_the_vault_says_comes_before_the_words_and_takes_no_room_that_is_not_there(
    desk: Desk, safe: Vault
) -> None:
    desk.note(desk.says("Make it blue, and not green as it was"), matter="The colour")
    desk.summary()
    one = desk.says(f"The password is {INVENTED}")
    assert desk.step(room=100) == "" and not safe.given
    assert desk.step(room=640) == TOLD
    said = desk.step()
    assert "Make it blue, and not green as it was" in said and one in said
    # Both together never take more than there is, however little that is.
    safe.says = "x" * 300
    for room in range(650, 1700, 50):
        desk.summary()
        desk.says(f"The password is {INVENTED}")
        said = desk.step(room=room)
        assert said.startswith(safe.says) and len(said) <= room


@pytest.mark.parametrize("wrong", [HarnessError("x"), sqlite3.OperationalError("x"), migration_view.Late()])  # fmt: skip
def test_what_the_vault_says_is_said_also_if_the_other_half_goes_wrong(
    desk: Desk, safe: Vault, monkeypatch: pytest.MonkeyPatch, wrong: BaseException
) -> None:
    def fails(*_: object) -> None:
        raise wrong

    with monkeypatch.context() as patch:
        patch.setattr(words, "_broke", fails)
        one = desk.says(f"The password is {INVENTED}")
        assert desk.step() == TOLD
        with pytest.raises((HarnessError, migration_view.Late)):
            desk.step()
    assert one in desk.step() and len(safe.given) == 1


def test_a_list_that_somebody_writes_in_gives_nothing_to_the_vault_twice(
    desk: Desk, safe: Vault
) -> None:
    desk.step()
    desk.says(f"The password is {INVENTED}")
    with closing(sqlite3.connect(words.store(desk.state), isolation_level=None)) as held:  # fmt: skip
        held.execute("BEGIN IMMEDIATE")
        assert waiting.at_event("PostToolBatch", {}, desk.state) == ""
    desk.now += 30
    assert TOLD in waiting.at_event("PostToolBatch", {}, desk.state)
    assert len(safe.given) == 1


@pytest.mark.parametrize("many", [1, 1000])
def test_the_vault_is_asked_once_for_the_names_of_all_words(
    desk: Desk, safe: Vault, many: int
) -> None:
    for n in range(many):
        at = stamp(NOON + 100 + n)
        about = json.dumps({"text": f"The password is {INVENTED}", "createdBy": "user", "creationSource": "web"})  # fmt: skip
        safe.names["lead", at] = [f"name-{n}"]
        desk.sql(f"INSERT INTO {MESSAGES}(message_id, thread_id, role, created_at, updated_at, payload_json) VALUES(?, 'lead', 'user', ?, ?, ?)", f"p{n}", at, at, about)  # fmt: skip
    desk.now += 100 + many
    said = desk.open(full=True)
    assert safe.asked == 1 and said.count("[It lies in the vault as name-") == many
    desk.open()
    desk.says("Blue")
    assert safe.asked == 2 and INVENTED not in said


def test_the_real_vault_gets_it_and_a_broken_one_stops_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    # A comma could belong to it, and then the vault asks instead of keeping half of one.
    one = desk.says(f"The password is {INVENTED} and it is for the shop")
    said = desk.step()
    assert "It goes into the vault now" in said and one in said
    for child in vault_take._running:  # pyright: ignore[reportPrivateUsage]
        child.wait(20)
    vault_take._running.clear()  # pyright: ignore[reportPrivateUsage]
    assert "[It lies in the vault as chat-password]" in desk.open(full=True)
    (desk.state / "vault/here.sqlite3").write_bytes(b"no list at all" * 1000)
    said = desk.open(full=True)
    assert "[password removed]" in said and "lies in the vault" not in said


def test_what_only_looks_like_a_password_stays_as_it_was_said(desk: Desk) -> None:
    wish = "The password is wrong on that page. Key: value table looks bad"
    desk.note(desk.says(wish), matter="The page")
    desk.summary()
    assert wish in desk.step() and wish in desk.open(full=True)


def test_without_a_thread_nobody_writes_and_nobody_sees_what_has_no_project(
    desk: Desk,
) -> None:
    one = desk.says("Blue")
    desk.note(one, matter="Blue")
    for ask in (lambda: desk.note(me="", matter="1", to="done"), lambda: words.whole(desk.state, "", one)):  # fmt: skip
        with pytest.raises(words.Refused) as no:
            ask()
        assert "Only a thread of T3" in no.value.said
    desk.sql(f"DELETE FROM {THREADS}")
    with closing(sqlite3.connect(words.store(desk.state))) as db:
        db.execute("UPDATE matters SET project = ''")
        db.commit()
    found = words.listing(desk.state, "", desk.home, desk.now)
    assert words.render(found) == ["Nothing that the owner has said is noted as open here."]  # fmt: skip


def test_nobody_closes_a_matter_of_another_project_by_a_wrong_number(
    desk: Desk,
) -> None:
    desk.thread("boss", project="other")
    desk.agent(to="boss")
    desk.step("boss")
    desk.note(desk.says("Blue"), matter="Blue")
    desk.note(desk.says("Mine", to="boss"), matter="Mine", me="boss")
    with pytest.raises(words.Refused) as no:
        desk.note(me="boss", matter="1", to="done")
    assert "Matter 1 belongs to another project." in no.value.said
    assert "1 open" in desk.open()
    desk.note(me="boss", matter="2", to="done")


@pytest.mark.parametrize("room", [2500, 9000])
def test_what_does_not_fit_is_counted_and_nothing_is_cut_in_the_middle(
    desk: Desk, room: int
) -> None:
    some = [desk.says(f"Wish {n}: " + "all of it, " * 60) for n in range(20)]
    for n, name in enumerate(some):
        desk.note(name, matter=f"Wish number {n}", to="heard")
    long = desk.says("x" * 5000)
    desk.note(long, matter="Long", to="heard")
    desk.summary()
    said = desk.step(room=room)
    assert len(said) <= room
    shown = said.count("Matter ")
    assert f"{21 - shown} more, all of it: `harness desk open --full`" in said
    assert shown >= room // 1000 and said.count("all of it, " * 59) == shown
    assert words.whole(desk.state, "lead", long) == "x" * 5000


def test_whoever_takes_over_gets_what_a_finished_thread_has_left_open(
    desk: Desk,
) -> None:
    one, two = desk.says("The list"), desk.says("Nobody noted this")
    desk.note(one, matter="The list", to="working")
    desk.step()
    # Another lead in the same folder, one in its own worktree, and one of another project.
    desk.thread("next")
    desk.thread("writer", worktreePath="/somewhere")
    desk.thread("stranger", "other")
    for name in ("next", "writer", "stranger"):
        desk.agent(to=name)
        desk.step(name)
        desk.summary(name)
        assert desk.step(name) == "", "it is still with the first one"
    desk.thread("lead", settledOverride="settled")
    for name in ("writer", "stranger"):
        desk.summary(name)
        assert desk.step(name) == ""
    desk.summary("next")
    said = desk.step("next")
    assert "Matter 1, being worked on: The list" in said and two in said
    # Whoever goes on with it has it, also if the first one comes back.
    desk.note(two, me="next", matter="1", said="goes on here")
    desk.thread("lead")
    desk.summary("next")
    assert "goes on here" in desk.step("next")


# ---- What somebody says of it -------------------------------------------------------------------------------------------


def test_nothing_is_overwritten_and_the_last_note_counts(desk: Desk) -> None:
    one = desk.says("Blue please")
    desk.note(one, matter="Blue", to="working", said="begun")
    desk.note(matter="1", to="done", said="live since noon")
    assert "Done since yesterday (1)\n    1  Blue. live since noon. (12:02)" in desk.open()  # fmt: skip
    # Whoever takes something back says so with a word of its own.
    two = desk.says("No, not blue after all")
    found = desk.note(two, matter="1", to="done", said="taken back, stays grey")
    assert len(found["matter"].words) == 2 and "taken back" in desk.open()
    with closing(sqlite3.connect(words.store(desk.state))) as db:
        rows = db.execute("SELECT state, said FROM notes ORDER BY id").fetchall()
    assert [row[0] for row in rows] == ["working", "done", "done"]
    assert rows[1][1] == "live since noon"
    # A new word alone opens nothing by itself, and closes nothing.
    desk.note(desk.says("Is it blue?"), matter="1")
    assert "Done since yesterday (1)" in desk.open()
    desk.now += 2 * words.DAY_S
    assert "Blue" not in desk.open()


@pytest.mark.parametrize(
    ("given", "more", "why"),
    [
        ([], {"matter": "New"}, "Say which words"),
        (["zz"], {"matter": "New"}, "is no short name"),
        (["0000"], {"matter": "New"}, "There is no word '0000'"),
        ([], {"matter": "7"}, "There is no matter 7"),
        ([], {"matter": "7", "to": "closed"}, "There is no state 'closed'"),
        ([], {"nothing": True}, "Say which words need nothing"),
        (["0000"], {"nothing": True, "said": "x"}, "Leave the rest away"),
        (["0000"], {}, "Say what it is about"),
    ],
)
def test_a_note_that_cannot_be_taken_says_why_and_changes_nothing(
    desk: Desk, given: list[str], more: dict[str, Any], why: str
) -> None:
    desk.says("Blue")
    desk.step()
    with pytest.raises(words.Refused) as no:
        desk.note(*given, **more)
    assert why in no.value.said
    assert "Nobody has said yet what became of these (1)" in desk.open()
    with closing(sqlite3.connect(words.store(desk.state))) as db:
        assert not db.execute("SELECT 1 FROM matters").fetchall()


def test_a_note_can_be_about_a_word_in_another_thread_of_the_project_only(
    desk: Desk,
) -> None:
    desk.thread("second")
    desk.thread("stranger", "other")
    for name in ("second", "stranger"):
        desk.agent(to=name)
        desk.step(name)
    here, there = desk.says("Here", "second"), desk.says("There", "stranger")
    desk.step("second")
    desk.step("stranger")
    assert desk.note(here, matter="Here")["matter"].words[0][0] == "second"
    with pytest.raises(words.Refused, match="words_note_refused"):
        desk.note(there, matter="There")
    assert "There" not in desk.open() and "There" in desk.open("stranger")


def test_a_short_name_is_as_long_as_it_has_to_be() -> None:
    many = [("t", stamp(NOON + n)) for n in range(3000)]
    names = words.handles(many)
    assert len({*names.values()}) == 3000 and len(names[many[0]]) > 4
    assert len(words.handles(many[:3])[many[0]]) == 4


# ---- What is open -------------------------------------------------------------------------------------------------------


def test_the_list_is_that_of_the_project_wherever_somebody_asks(desk: Desk) -> None:
    desk.note(desk.says("Blue"), matter="Blue", to="waits", said="Which blue?")
    desk.thread("asks", worktreePath="/somewhere")
    assert "Blue. Which blue?" in desk.open("asks")
    # A person in a terminal has no thread. There the folder says it.
    deep = desk.home / "shop/deep/down"
    deep.mkdir(parents=True)
    for folder, there in ((deep, True), (desk.home / "other", False)):
        found = words.listing(desk.state, "", folder, desk.now)
        assert ("Blue" in "\n".join(words.render(found))) is there


def test_a_word_that_t3_no_longer_has_keeps_its_matter(desk: Desk) -> None:
    desk.note(desk.says("Blue"), matter="Make it blue", to="working")
    desk.sql(f"DELETE FROM {MESSAGES} WHERE json_extract(payload_json, '$.text') = 'Blue'")  # fmt: skip
    assert "Make it blue" in (said := desk.open())
    assert "(T3 no longer has this message)" in said


def test_a_t3_of_another_form_is_an_error_and_never_nothing_open(desk: Desk) -> None:
    desk.note(desk.says("Blue"), matter="Blue")
    desk.sql(f"ALTER TABLE {MESSAGES} RENAME COLUMN created_at TO made_at")
    for ask in (desk.open, desk.step):
        with pytest.raises(HarnessError, match="t3_run"):
            ask()


def test_a_list_that_cannot_be_read_is_an_error_of_its_own_and_not_of_t3(
    desk: Desk,
) -> None:
    desk.note(desk.says("Blue"), matter="Blue")
    words.store(desk.state).write_bytes(b"no list at all" * 1000)
    for ask in (desk.open, desk.step):
        with pytest.raises(HarnessError, match="words_store_unreadable"):
            ask()
    # A session hears of it at the start, and begins all the same.
    said = radar.build_brief(paths.resolve(), desk.home / "shop", quiet_if_clean=True)
    assert "The owner's words · error code=words_store_unreadable" in said[0]


def test_what_is_done_stays_for_a_day_so_that_the_owner_can_say_if_it_is_not(
    desk: Desk,
) -> None:
    desk.note(desk.says("Blue"), matter="Blue", to="done", said="live since noon")
    desk.now += 23 * 60 * MIN
    assert "Done since yesterday (1)" in desk.open()
    desk.note(desk.says("It is still green"), matter="1", to="working")
    assert "Being worked on (1)" in desk.open()
    desk.note(matter="1", to="done")
    desk.now += 25 * 60 * MIN
    assert "Blue" not in desk.open()


@pytest.mark.parametrize("many", [1, 1000])
def test_it_asks_as_often_for_one_word_as_for_a_thousand(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, many: int
) -> None:
    for n in range(many):
        desk.says(f"wish {n}")
    asked: list[str] = []
    real = words._t3  # pyright: ignore[reportPrivateUsage]

    class Counting:
        def __init__(self, db: Any) -> None:
            self.db = db

        def execute(self, text: str, *values: Any) -> Any:
            asked.append(re.sub(r"\s+", " ", text)[:60])
            return self.db.execute(text, *values)

    from contextlib import contextmanager

    @contextmanager
    def counting() -> Any:
        with real() as db:
            yield Counting(db)

    monkeypatch.setattr(words, "_t3", counting)
    begun = time.monotonic()
    desk.step()
    # One of them for the vault: in which project this thread is.
    assert len(asked) == 5, asked
    asked.clear()
    desk.summary()
    said = desk.step()
    assert f'"wish {many - 1}"' not in said and f": wish {many - 1}\n" in said
    assert ("earlier: `harness desk open --full`" in said) is (many > 1)
    assert len(said) <= 9000 and len(asked) == 5, asked
    asked.clear()
    assert desk.open().count("wish") == many
    assert len(asked) <= 6, asked
    assert time.monotonic() - begun < 3


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("lock", ["EXCLUSIVE", "IMMEDIATE"])
def test_a_step_waits_for_nobody_who_writes_in_the_list(
    desk: Desk, lock: str, again: bool
) -> None:
    desk.says("Blue")
    desk.step()
    one = desk.says("Red")
    if again:
        # Nothing has come since the last look, and it is only time to remind of it.
        assert one in desk.step()
        desk.now += 11 * MIN
    with closing(sqlite3.connect(words.store(desk.state), isolation_level=None)) as held:  # fmt: skip
        held.execute(f"BEGIN {lock}")
        begun = time.monotonic()
        said = waiting.at_event("PostToolBatch", {}, desk.state)
        assert time.monotonic() - begun < 0.45 and one not in said
    desk.now += 30
    assert one in waiting.at_event("PostToolBatch", {}, desk.state)


def test_a_step_without_anything_new_writes_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lead works for an hour on what the owner has typed last."""
    one = desk.says("Blue")
    assert one in desk.step()

    def writing(*_: object) -> None:
        raise AssertionError("nothing has changed")

    monkeypatch.setattr(words, "_writing", writing)
    assert desk.step(wait=30) == desk.step(wait=30) == ""


def test_years_of_words_cost_a_step_nothing(desk: Desk) -> None:
    desk.note(desk.says("Blue"), matter="Blue")
    old = [stamp(NOON - n * 60) for n in range(20_000)]
    with closing(sqlite3.connect(words.store(desk.state))) as db:
        db.executemany("INSERT INTO threads VALUES(?, '', '', 0, ?)", [("chat", 0), ("boss", 1)])  # fmt: skip
        db.executemany("INSERT INTO words VALUES(?, ?, ?, 0)", [(who, at, at) for who in ("chat", "boss", "lead") for at in old])  # fmt: skip
        db.executemany("INSERT INTO about VALUES(1, ?, ?)", [(who, at) for who in ("boss", "lead") for at in old])  # fmt: skip
        db.commit()
    one = desk.says("Red")
    begun = time.monotonic()
    assert desk.step().startswith("1 word of the owner") and one
    assert time.monotonic() - begun < 0.4
    begun = time.monotonic()
    assert "Red" in desk.open()
    assert time.monotonic() - begun < 3


def test_a_long_conversation_without_agents_is_looked_through_once(desk: Desk) -> None:
    desk.thread("chat")
    # Longer ago than anybody asks about, and more than anybody reads.
    row = (json.dumps({"text": "x" * 2000, "createdBy": "user"}),)
    desk.sql(
        f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5000) INSERT INTO {MESSAGES}"
        "(message_id, thread_id, role, created_at, updated_at, payload_json)"
        " SELECT 'old' || i, 'chat', 'user', '2026-11-01T00:00:00.' || i, '2026-11-01T00:00:00.' || i, ? FROM n",
        *row,
    )
    # An agent once wrote there, too. Nobody goes back that far, because it takes as long as the conversation is.
    first = json.dumps({"text": "Done.", "createdBy": "agent", "senderThreadId": "x"})
    desk.sql(f"UPDATE {MESSAGES} SET payload_json = ? WHERE message_id = 'old1'", first)
    begun = time.monotonic()
    assert desk.step("chat") == ""
    assert time.monotonic() - begun < 0.4
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(words, "_WROTE", "no question at all")
        desk.says("And now?", to="chat")
        assert desk.step("chat") == ""


def test_a_pasted_log_takes_no_more_of_a_step_than_a_sentence(
    desk: Desk, safe: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, looked = credential_text.find, list[int]()

    def find(text: str) -> Any:
        looked.append(len(text))
        return real(text)

    monkeypatch.setattr(credential_text, "find", find)
    log = "\n".join(f"12:00:{n % 60:02d} GET /bills/{n} took {n} ms" for n in range(8000))  # fmt: skip
    one = desk.says(f"Look at this: {log}")
    begun = time.monotonic()
    assert f'{one} (12:02 "Look at this: 12:00:00 GET' in desk.step()
    desk.summary()
    said = desk.step()
    assert time.monotonic() - begun < 0.4 and len(looked) == 2 and max(looked) <= 4000
    assert f"[{len(log) + 14} letters in all: `harness desk open --word {one}`]" in said
    assert words.whole(desk.state, "lead", one) == f"Look at this: {log}"
    # The vault gets all of it, once, because a password can stand anywhere in it.
    assert safe.given == [("lead", f"Look at this: {log}")]


# ---- At a shell, and between two steps ----------------------------------------------------------------------------------


def test_the_two_commands_say_what_somebody_needs_next(desk: Desk) -> None:
    one, two = desk.says("Why is the list so slow?"), desk.says("Yes, go on")
    out = desk.run(
        *("note", one, "--matter", "The slow list", "--state", "waits"),
        *("--said", "May the old one go?"),
    )
    assert out.splitlines() == [
        "Matter 1, waits: The slow list",
        f"Still without a note: {two}",
    ]
    assert desk.run("note", two, "--nothing") == "Closed, they need nothing.\n"
    out = desk.run("open")
    assert out.startswith("What the owner has said in Shop: 1 open\n")
    assert "The slow list. May the old one go?" in out
    assert "Yes, go on" not in out
    found = json.loads(desk.run("open", "--json"))
    assert found["project"] == "Shop" and found["without_a_note"] == []
    [matter] = found["matters"]
    assert (matter["id"], matter["state"], matter["said"]) == (1, "waits", "May the old one go?")  # fmt: skip
    [word] = matter["words"]
    assert word["word"] == one and word["text"] == "Why is the list so slow?"
    assert desk.run("open", "--word", two) == "Yes, go on\n"
    last = desk.run("open", "--words", "1").split()
    assert last[0] == two
    found = json.loads(desk.run("note", "--matter", "1", "--state", "done", "--json"))
    assert found["ok"] and found["matter"]["state"] == "done" and found["left"] == []


def test_a_command_that_cannot_be_taken_says_so_in_one_sentence(desk: Desk) -> None:
    out = desk.run("note", "ffff", "--matter", "x", ok=False)
    assert out.startswith("There is no word 'ffff'.") and out.count("\n") == 1
    found = json.loads(desk.run("open", "--word", "ffff", "--json", ok=False))
    assert (found["ok"], found["code"]) == (False, "words_note_refused")
    desk.sql(f"ALTER TABLE {MESSAGES} RENAME COLUMN role TO part")
    out = desk.run("open", ok=False)
    assert "can't be read" in out and "0 open" not in out


def test_two_words_with_the_same_beginning_are_told_apart(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = words._sum  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(words, "_sum", lambda word: "abcd" + real(word))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    desk.says("One")
    desk.says("Two")
    out = desk.run("note", "abcd", "--nothing", ok=False)
    [name, _] = re.findall(r"abcd[0-9a-f]+", out.split(".")[0])
    assert desk.run("open", "--word", name) in ("One\n", "Two\n")


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("PostToolBatch", {}),
        ("PostToolUse", {}),
        ("PreInvocation", {"invocationNum": 3}),
        ("UserPromptSubmit", {}),
    ],
)
def test_every_provider_reads_it_at_the_one_place_between_two_steps(
    desk: Desk, event: str, payload: dict[str, Any]
) -> None:
    desk.says("Why is the list so slow?")
    said = waiting.at_event(event, payload, desk.state)
    assert "1 word of the owner without a note" in said
    assert waiting.at_event(event, payload, desk.state) == ""
    # A helper inside the turn is not the thread, and would count as having read it.
    desk.summary()
    desk.now += 30
    helper = {**payload, "agent_id": "helper"}
    assert waiting.at_event(event, helper, desk.state) == ""
    assert "Why is the list so slow?" in waiting.at_event(event, payload, desk.state)


def test_nobody_reads_it_where_the_hooks_are_switched_off(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.says("Why is the list so slow?")
    monkeypatch.delenv("T3CODE_THREAD_ID")
    assert waiting.at_event("PostToolBatch", {}, desk.state) == ""
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    assert "1 word" in waiting.at_event("PostToolBatch", {}, desk.state)


# ---- On the other machines ----------------------------------------------------------------------------------------------


def full(on: Machine) -> Machine:
    """Its T3 also has what a word needs."""
    with closing(sqlite3.connect(on.db)) as db:
        db.executescript(f"""
            ALTER TABLE {MESSAGES} ADD COLUMN created_at TEXT;
            CREATE INDEX {MESSAGES}_thread_created_idx ON {MESSAGES}(thread_id, created_at, message_id);
            CREATE TABLE {ITEMS}(turn_item_id TEXT PRIMARY KEY, thread_id TEXT, type TEXT, status TEXT, updated_at TEXT);
            CREATE INDEX {ITEMS}_thread_type_idx ON {ITEMS}(thread_id, type, status);""")
    return on


def typed(on: Machine, to: str, text: str, ago: float = 0, **who: Any) -> None:
    at = stamp(time.time() - ago)
    about = {"text": text, "createdBy": "user", "creationSource": "web", **who}
    row = (f"m:{text}", f"mcp:{to}", at, json.dumps(about), at)
    on.sql(f"INSERT INTO {MESSAGES} VALUES(?, ?, 'user', ?, ?, ?)", *row)


def led(on: Machine, name: str) -> None:
    """A lead with three words: one that waits for the owner, one that is done and one without a note."""
    on.here()
    state, me = on.config.state, f"mcp:{name}"
    typed(on, name, "Handed in.", 20, createdBy="agent", senderThreadId="mcp:writer")
    words.beside(state, me, time.time() - 10, False, 9000)
    for n, text in enumerate(("Make it blue", "Is it fast?", "And the rest?")):
        typed(on, name, text, 5 - n)
    found = words.listing(state, me, on.root)
    first, second, _ = found["names"].values()
    words.note(state, me, [first], matter="The colour", to="waits", said="Which blue?")
    words.note(state, me, [second], matter="The speed", to="done")


def test_another_machine_of_the_project_says_how_much_is_open_and_where(
    one: Machine, another: Callable[[str], Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    two = full(another("two"))
    full(one).thread("alpha")
    two.thread("beta", own=False)
    led(one, "alpha")
    one.look()
    two.look()
    two.meets(one)
    with neighbours.opened(two.config.state) as db:
        assert db
        ask = "SELECT said FROM parts WHERE machine = ? AND name = 'threads'"
        said = zlib.decompress(db.execute(ask, (one.id,)).fetchone()[0]).decode()
    for text in ("blue", "colour", "fast", "rest?"):
        assert text not in said, "only numbers leave the machine"
    [(thread, count)] = json.loads(said)["words"].items()
    assert (thread, count[:3], count[4]) == ("mcp:alpha", [1, 1, 1], "Project")
    two.here()
    found = words.listing(two.config.state, "mcp:beta", two.root)
    assert words.render(found) == [
        'On one, in "The work of alpha": 1 open, 1 of them for the owner, 1 without a note. The list lies there: '
        f'`t3_thread_send(threadId="mcp:alpha", environmentId="{one.id}")`'
    ]
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:beta")
    line = (
        "What the owner has said: 1 open, 1 of them for the owner, 1 without a note on one. If they ask what is open:"
        " `harness desk open`."
    )
    assert words.brief(two.config.state, "mcp:beta", two.root, time.time()) == [line]
    assert line in radar.build_brief(two.config, two.root, quiet_if_clean=True)[0]
    one.here()
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
    here = line.replace("on one", "here")
    assert here in radar.build_brief(one.config, one.root, quiet_if_clean=True)[0]


def test_another_project_and_nothing_open_say_nothing(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = full(another("two"))
    full(one).thread("alpha")
    two.thread("beta", own=False)
    led(one, "alpha")
    two.sql("UPDATE projection_projects SET title = 'Something else'")
    # The same repository in a project that is called something else is the same work.
    one.look()
    two.look()
    two.meets(one)
    two.here()
    at = (two.config.state, "mcp:beta")
    assert "alpha" in "".join(words.render(words.listing(*at, two.root)))
    two.sql("INSERT INTO projection_projects VALUES('far', 'Far', '/far', NULL, NULL)")
    about = json.dumps({"worktreePath": None})
    two.sql(f"INSERT INTO {THREADS} VALUES('mcp:far', 'far', 'Far', ?)", about)
    two.runs("far", "running")
    two.look()
    assert words.elsewhere(two.config.state, "mcp:far", "Far") == []
    assert words.brief(two.config.state, "mcp:far", two.root, time.time()) == []


def test_a_machine_that_cannot_count_them_says_so_and_all_else_counts(
    one: Machine,
) -> None:
    full(one).thread("alpha")
    led(one, "alpha")
    one.sql(f"ALTER TABLE {MESSAGES} RENAME COLUMN created_at TO made_at")
    one.look()
    [here] = one.seen("alpha")["machines"]
    assert here["unread"] == ["could not read what became of the owner's words"]
    assert words.brief(one.config.state, "mcp:alpha", one.root, time.time()) == []


@pytest.mark.parametrize(
    "said",
    [
        None,
        [],
        {"mcp:a": [1, 2, 3]},
        {"mcp:a": [1, 0, 0, "x", "Shop"]},
        {"mcp:a": [-1, 0, 0, 5, "Shop"]},
        {"no id at all": [1, 0, 0, 5, "Shop"]},
    ],
)
def test_what_another_machine_says_in_another_form_is_left_out(said: Any) -> None:
    one_ = neighbours_list._words  # pyright: ignore[reportPrivateUsage]
    assert one_(said) == {}
    if isinstance(said, dict):
        right = {"mcp:b": [1, 0, 2, 5.0, "Shop"]}
        assert one_({**said, **right}) == right
    [title] = [row[4] for row in one_({"mcp:b": [1, 0, 2, 5, 'A "x"\nb']}).values()]
    assert "\n" not in title and '"' not in title


# ---- A thread that moves ------------------------------------------------------------------------------------------------


@pytest.fixture
def lead(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """Thread `t1` on machine `a` with a list."""
    monkeypatch.setattr(words, "zone", lambda: UTC)
    world.thread(world.project("shop"))
    world.say("t1", "Handed in.", "user", stamp(time.time() - 60), createdBy="agent", senderThreadId="w")  # fmt: skip
    at = (world.config.state, "t1", time.time() - 0.5, False, 9000)
    assert words.beside(*at) == ""
    picture = world.base / "a/.t3/userdata/attachments/p1-1.png"
    picture.parent.mkdir()
    picture.touch()
    for text in ("Make it blue\nand not green", "Is it fast?", "What about mine?"):
        with_: dict[str, Any] = {"attachments": [{"type": "image", "id": "p1-1"}]} if "mine" in text else {}  # fmt: skip
        world.say("t1", text, "user", stamp(time.time()), createdBy="user", creationSource="web", **with_)  # fmt: skip
        time.sleep(0.003)
    world.tidy = True
    first, second, _ = noted(world)["names"].values()
    words.note(world.config.state, "t1", [first], matter="The colour", to="working")
    words.note(world.config.state, "t1", [], matter="1", to="waits", said="Which blue?")
    words.note(world.config.state, "t1", [second], matter="The speed", to="done")
    return world


def noted(on: World, thread: str = "t1") -> dict[str, Any]:
    return words.listing(on.config.state, thread, on.base / "nowhere")


def leaves(on: World, thread: str) -> dict[str, Any]:
    """Its list, as a move takes it along."""
    words.pack(on.config.state, thread, on.here, time.time())
    return words.leaving(on.config.state, thread, time.time())


@pytest.mark.parametrize("tidy", [True, False])
def test_the_list_goes_along_with_its_thread_and_the_old_machine_says_where_it_is(
    lead: World, safe: Vault, tidy: bool
) -> None:
    lead.tidy = tidy
    lead.say("t1", f"The password is {INVENTED}", "user", stamp(time.time()), createdBy="user", creationSource="web")  # fmt: skip
    assert TOLD in words.beside(lead.config.state, "t1", time.time(), False, 9000)
    before = noted(lead)
    record = lead.go()
    assert record["words"] == "" and record["stage"] == "done"
    there, old = record["there"], lead.config.state
    said = "\n".join(words.render(noted(lead)))
    # T3 calls it "Deleted thread" after that, and then its new address says more.
    called = there if tidy else "title of t1"
    assert said == (
        f'On env-b, in "{called}": 1 open, 1 of them for the owner, 2 without a note. The list lies there: '
        f'`t3_thread_send(threadId="{there}", environmentId="env-b")`'
    )
    lead.use("b")
    state = lead.config.state
    # No turn of this thread has had a summary. It is new here all the same.
    said = words.beside(state, there, time.time(), True, 9000)
    assert "Make it blue\nand not green" in said and "What about mine?" in said
    assert "Which blue?" in said and "The speed" not in said
    assert INVENTED not in said and len(safe.given) == 1 + 3
    assert re.search(r"\[It lay on \S+ in the vault as chat-password-1\]", said)
    # T3 takes no picture along, and nobody would know that there was one.
    assert re.search(
        r"\[Picture on \S+: \S+/a/.t3/userdata/attachments/p1-1.png\]", said
    )
    assert words.beside(state, there, time.time(), False, 9000) == ""
    after = noted(lead, there)
    for was, now in zip(before["matters"], after["matters"], strict=True):
        assert was[4:7] == now[4:7] and was.title == now.title
        assert [at for _, at in was.words] == [at for _, at in now.words]
        assert {thread for thread, _ in now.words} == {there}
    assert [at for _, at in before["bare"]] == [at for _, at in after["bare"]]
    assert after["project"] == "shop" and not after["elsewhere"]
    with closing(sqlite3.connect(words.store(state))) as db:
        ask = "SELECT count(*), count(DISTINCT state) FROM notes"
        assert db.execute(ask).fetchone() == (3, 3), "all that was ever said of them"
    assert not [*(state / "words/arrived").iterdir()]
    # It was not taken away there, and is still not counted there.
    with closing(sqlite3.connect(words.store(old))) as db:
        assert db.execute("SELECT count(*) FROM matters").fetchone() == (2,)


def test_what_is_done_over_there_is_no_longer_open_on_the_old_machine(
    lead: World,
) -> None:
    there = lead.go()["there"]

    def hears() -> list[str]:
        """The old machine, once the new one has said how much is open there."""
        lead.use("b")
        said = {"threads": {}, "words": words.everywhere(lead.config.state, time.time())}  # fmt: skip
        lead.use("a")
        with neighbours.writing(lead.config.state) as db:
            row = ("env-b", time.time(), zlib.compress(json.dumps(said).encode()))
            db.execute("INSERT OR REPLACE INTO parts VALUES(?, 'threads', 1, ?, ?)", row)  # fmt: skip
        return words.render(noted(lead))

    assert "1 open, 1 of them for the owner, 1 without a note" in hears()[0]
    lead.use("b")
    [name] = [noted(lead, there)["names"][word] for word in noted(lead, there)["bare"]]
    words.note(lead.config.state, there, [name], nothing=True)
    words.note(lead.config.state, there, [], matter="1", to="done")
    assert hears() == ["Nothing that the owner has said is noted as open here."]


def test_a_thread_that_comes_back_has_one_list_and_not_two(lead: World) -> None:
    record = lead.go()
    there = record["there"]
    lead.use("b")
    [name] = [noted(lead, there)["names"][word] for word in noted(lead, there)["bare"]]
    words.note(lead.config.state, there, [name], matter="Mine", to="working")
    back = lead.go(there, to="a")["there"]
    assert words.render(noted(lead, there))[0].startswith(
        f'On env-a, in "{back}": 2 open'
    )
    lead.use("a")
    found = noted(lead, back)
    assert [(one.title, one.state) for one in found["matters"]] == [
        *(("The colour", "waits"), ("The speed", "done"), ("Mine", "working")),
    ]
    assert not found["bare"] and not found["elsewhere"]


def test_the_same_address_again_does_not_count_anything_twice(lead: World) -> None:
    """T3 gives a thread that comes back a new address today. Nothing here relies on it."""
    record = lead.go()
    state = lead.config.state
    lies = state / "words/arrived"
    lies.mkdir(parents=True)
    lead.use("b")
    list_ = leaves(lead, record["there"])
    lead.use("a")
    about = {"move": "m2", "there": "t1", "words": list_, "at": time.time()}
    (lies / "m2.json").write_text(json.dumps(about))
    found = noted(lead)
    assert [one.title for one in found["matters"]] == ["The colour", "The speed"]
    assert len(found["bare"]) == 1 and not found["elsewhere"]


def test_a_thread_that_t3_has_here_again_without_a_list_has_the_old_one(
    lead: World,
) -> None:
    lead.go()
    assert not noted(lead)["matters"]
    lead.set("a", "t1", handoff=None)
    assert [one.title for one in noted(lead)["matters"]] == ["The colour", "The speed"]
    assert not noted(lead)["elsewhere"]


def test_a_word_that_moved_can_still_be_named_and_belong_to_another_matter(
    lead: World,
) -> None:
    """Of a long one only the beginning comes back, with the command for the rest."""
    long = "All of it. " * 400
    lead.say("t1", long, "user", stamp(time.time()), createdBy="user", creationSource="web")  # fmt: skip
    name = words.earlier(lead.config.state, "t1", 1)[0][0]
    words.note(lead.config.state, "t1", [name], matter="All")
    there = lead.go()["there"]
    lead.use("b")
    state = lead.config.state
    said = words.beside(state, there, time.time(), True, 9000)
    assert f"`harness desk open --word {name}`" in said
    assert words.whole(state, there, name) == long.strip()
    found = words.note(state, there, [name], matter="Another one")
    assert found["matter"].words[0][0] == there


def test_what_is_typed_there_before_the_list_has_come_is_not_lost(
    lead: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The line breaks, and the list comes much later. Somebody looked at the whole machine before the thread's next step."""
    ask = move.ask

    def deaf(name: str, machine: Any, job: Any, *args: Any, **more: Any) -> Any:
        if job["do"] == "words":
            raise move.Unreached("no line")
        return ask(name, machine, job, *args, **more)

    monkeypatch.setattr(move, "ask", deaf)
    there = lead.go()["there"]
    lead.use("b")
    then = stamp(time.time() - 1800)
    lead.say(there, "Also in red", "user", then, createdBy="user", creationSource="web")
    both = json.dumps({"text": "Also in red", "createdBy": "user", "creationSource": "web"})  # fmt: skip
    lead.ask("b", f"UPDATE {MESSAGES} SET updated_at = ?, payload_json = ? WHERE created_at = ?", then, both, then)  # fmt: skip
    lead.use("a")
    monkeypatch.setattr(move, "ask", ask)
    move.bring_to_an_end(lead.config)
    lead.use("b")
    state = lead.config.state
    words.brief(state, there, lead.base, time.time())
    assert "Also in red" in words.beside(state, there, time.time(), True, 9000)
    found = noted(lead, there)
    assert [one.title for one in found["matters"]] == ["The colour", "The speed"]


def test_t3_says_a_moment_later_that_a_thread_has_come_and_nothing_comes_twice(
    lead: World,
) -> None:
    there = lead.go()["there"]
    lead.use("b")
    state, now = lead.config.state, time.time()
    assert "The colour" in words.beside(state, there, now, True, 9000)
    put_ = f"INSERT INTO {ITEMS}(thread_id, type, status, updated_at) VALUES(?, ?, 'completed', ?)"
    lead.ask("b", put_, there, "handoff", stamp(now + 2))
    assert words.beside(state, there, now + 25, False, 9000) == ""
    # A summary is one all the same, and so is another provider later on.
    lead.ask("b", put_, there, "compaction", stamp(now + 60))
    assert "The colour" in words.beside(state, there, now + 90, False, 9000)
    lead.ask("b", put_, there, "handoff", stamp(now + 3600))
    assert "The colour" in words.beside(state, there, now + 3700, False, 9000)


def test_what_needed_nothing_over_there_is_not_open_again_after_the_way_back(
    lead: World,
) -> None:
    there = lead.go()["there"]
    lead.use("b")
    [name] = [noted(lead, there)["names"][word] for word in noted(lead, there)["bare"]]
    words.note(lead.config.state, there, [name], nothing=True)
    list_ = leaves(lead, there)
    lead.use("a")
    lies = lead.config.state / "words/arrived"
    lies.mkdir()
    about = {"move": "m2", "there": "t1", "words": list_, "at": time.time()}
    (lies / "m2.json").write_text(json.dumps(about))
    assert not noted(lead)["bare"]


def test_a_move_of_long_ago_is_no_longer_told_to_every_machine(lead: World) -> None:
    lead.go()
    state, now = lead.config.state, time.time()
    assert "t1" in words.everywhere(state, now)
    assert words.everywhere(state, now + 31 * 86_400) == {}
    found = words.listing(state, "", lead.base / "a/Documents/shop", now + 31 * 86_400)
    assert not found["elsewhere"]


def test_a_line_that_breaks_leaves_the_list_open_here_until_it_has_arrived(
    lead: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask = move.ask

    def deaf(name: str, machine: Any, job: Any, *args: Any, **more: Any) -> Any:
        if job["do"] == "words":
            raise move.Unreached("no line")
        return ask(name, machine, job, *args, **more)

    monkeypatch.setattr(move, "ask", deaf)
    record = lead.go()
    assert (record["stage"], record["words"]) == ("done", "no line")
    said = "\n".join(words.render(noted(lead), full=True))
    assert "The colour" in said and "Make it blue\nand not green" in said
    monkeypatch.setattr(move, "ask", ask)
    [record] = move.bring_to_an_end(lead.config)
    assert record["words"] == "" and move.records(lead.config)[0]["words"] == ""
    assert "The colour" not in "\n".join(words.render(noted(lead)))
    lead.use("b")
    found = noted(lead, record["there"])
    assert [one.title for one in found["matters"]] == ["The colour", "The speed"]


def wrote(on: World, text: str, thread: str = "t1", **more: Any) -> None:
    on.say(thread, text, "user", stamp(time.time()), createdBy="user", creationSource="web", **more)  # fmt: skip
    time.sleep(0.003)


def test_what_was_typed_last_goes_along_although_nobody_has_read_it(
    lead: World,
) -> None:
    wrote(lead, "And one last thing")
    there = lead.go()["there"]
    lead.use("b")
    said = words.beside(lead.config.state, there, time.time(), True, 9000)
    assert "And one last thing" in said and "no longer has" not in said


def test_until_somebody_clicks_the_words_are_set_aside_again_and_again(
    lead: World,
) -> None:
    """A person confirms the move in T3, days later, and then deletes the old entry. Nobody tells the harness of either."""
    lead.tidy = False
    record = move.card(lead.config, move.begin(lead.config, "b", "t1", []))
    (lead.base / "a/.t3/userdata/attachments/p2-1.png").touch()
    wrote(lead, "Like this", attachments=[{"type": "image", "id": "p2-1"}])
    move.bring_to_an_end(lead.config)
    # This one comes after the last look here. The hooks of its turn have read it, and T3 gives the text on.
    wrote(lead, "And quickly")
    words.beside(lead.config.state, "t1", time.time(), True, 9000)
    about = {"threadId": "t1", "environmentId": "env-b", "projectId": record["project_id"]}  # fmt: skip
    assert lead.t3("a", "threadHandoff.start", about)["_tag"] == "Success"
    lead.clear("a", "t1")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(words, "_t3", lambda: pytest.fail("T3 was asked after that"))
        texts = words.leaving(lead.config.state, "t1", time.time())["texts"]
    # The hook of that last turn has set it aside as well.
    assert len(texts) == 5 and "no longer has" not in str(texts)
    [record] = move.bring_to_an_end(lead.config)
    assert (record["stage"], record["words"]) == ("done", "")
    lead.use("b")
    said = words.beside(lead.config.state, record["there"], time.time(), True, 9000)
    assert "And quickly" in said and "Which blue?" in said
    assert re.search(r"Like this\n\[Picture on \S+: \S+/p2-1.png\]", said)
    assert "no longer has" not in said


def packed(on: World) -> int | None:
    """How many words are set aside, or None if no thread can go at any moment any more."""
    with closing(sqlite3.connect(words.store(on.config.state))) as db:
        ask = "SELECT (SELECT count(*) FROM going), (SELECT count(*) FROM packed)"
        going, many = db.execute(ask).fetchone()
        assert going or not many
        return many if going else None


def test_nothing_is_kept_a_second_time_once_it_has_gone_or_stays(lead: World) -> None:
    lead.mode = "refuse"
    seen: list[int | None] = []
    lead.before = lambda: seen.append(packed(lead))
    with pytest.raises(No, match="Not today"):
        lead.go()
    assert seen == [3] and packed(lead) is None
    lead.mode = ""
    lead.go()
    assert seen == [3, 3] and packed(lead) is None


def test_what_was_set_aside_is_there_until_the_other_side_has_answered(
    lead: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking a move back first asks the other machine whether the thread has arrived there after all."""
    seen: list[int | None] = []
    lead.tidy, ask = False, move.ask
    record = move.card(lead.config, move.begin(lead.config, "b", "t1", []))

    def heard(name: str, machine: Any, job: Any, *args: Any, **more: Any) -> Any:
        if job["do"] == "undo":
            seen.append(packed(lead))
            if len(seen) == 1:
                raise move.Unreached("no line")
        return ask(name, machine, job, *args, **more)

    monkeypatch.setattr(move, "ask", heard)
    with pytest.raises(move.Unreached):
        move.back(lead.config, record["move"])
    assert packed(lead) == 3
    move.bring_to_an_end(lead.config)
    assert seen == [3, 3] and packed(lead) is None


def test_nothing_stays_set_aside_of_a_move_that_was_cut_off_or_has_nothing_to_take(
    lead: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.tidy = False

    def killed(*_: object) -> None:
        sys.exit()

    with monkeypatch.context() as patch:
        patch.setattr(move, "_note", killed)
        with pytest.raises(SystemExit):
            lead.go()
    assert packed(lead) == 3
    [record] = move.records(lead.config)
    move.save(lead.config, record | {"at": record["at"] - 60}, "asked")
    [record] = move.bring_to_an_end(lead.config)
    assert record["stage"] == "stayed" and packed(lead) is None
    # Everything is said to be done before the click, days ago, and so there is no list to take along.
    record = move.card(lead.config, move.begin(lead.config, "b", "t1", []))
    state, old = lead.config.state, time.time() - 2 * words.DAY_S
    words.note(state, "t1", noted(lead)["names"].values(), nothing=True)
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: old)
        for number in ("1", "2"):
            words.note(state, "t1", [], matter=number, to="done")
    assert packed(lead) == 3
    click(lead, record)
    [*_, record] = move.bring_to_an_end(lead.config)
    assert (record["stage"], record["words"]) == ("done", "") and packed(lead) is None


def click(on: World, record: move.Record) -> None:
    about = {"threadId": record["thread"], "environmentId": "env-b", "projectId": record["project_id"]}  # fmt: skip
    assert on.t3("a", "threadHandoff.start", about)["_tag"] == "Success"


@pytest.mark.parametrize("tidy", [True, False])
@pytest.mark.parametrize("nothing_open", [True, False])
def test_what_comes_between_the_look_and_the_click_goes_along(
    lead: World, nothing_open: bool, tidy: bool
) -> None:
    """A word, a picture without a word, and a matter that this lead takes over from one that is finished. Either a hook has
    seen it, or else the old entry is still there."""
    lead.tidy, state = tidy, lead.config.state
    shop = lead.base / "a/Documents/shop"
    lead._enter("a", "t0", f"p:{shop}", shop)  # pyright: ignore[reportPrivateUsage]
    lead.say("t0", "Handed in.", "user", stamp(time.time() - 60), createdBy="agent", senderThreadId="w")  # fmt: skip
    words.beside(state, "t0", time.time() - 0.5, False, 9000)
    wrote(lead, "What about the invoice?", "t0")
    [name] = [
        name for word, name in noted(lead, "t0")["names"].items() if word[0] == "t0"
    ]
    words.note(state, "t0", [name], matter="The invoice", to="working")
    lead.set("a", "t0", settledOverride="settled")
    if nothing_open:
        with closing(sqlite3.connect(words.store(state))) as db:
            db.executescript(
                "UPDATE words SET closed = 1 WHERE thread = 't1'; DELETE FROM about WHERE thread = 't1';"
                "DELETE FROM matters WHERE thread = 't1';"
            )
    record = move.card(lead.config, move.begin(lead.config, "b", "t1", []))
    assert packed(lead) == (0 if nothing_open else 3)
    (lead.base / "a/.t3/userdata/attachments/p3-1.png").touch()
    wrote(lead, "Ship it tonight")
    wrote(lead, ATTACHMENT_ONLY, attachments=[{"type": "image", "id": "p3-1"}])  # fmt: skip
    if tidy:
        words.beside(state, "t1", time.time(), True, 9000)
    words.note(state, "t1", [], matter="3", said="Mine now")
    click(lead, record)
    if tidy:
        # The entry is gone, and with it the one of the lead that was finished.
        lead.clear("a", "t0")
    [record] = move.bring_to_an_end(lead.config)
    assert (record["stage"], record["words"]) == ("done", "")
    # Whoever could look has nothing to say.
    assert bool(record["unread"]) == tidy
    lead.use("b")
    said = words.beside(lead.config.state, record["there"], time.time(), True, 9000)
    assert "Ship it tonight" in said and "What about the invoice?" in said
    assert re.search(r"\[Picture on \S+: \S+/p3-1.png\]", said)
    assert "no longer has" not in said and "(empty)" not in said


def test_the_first_word_on_a_machine_can_come_while_the_thread_waits_for_its_click(
    world: World,
) -> None:
    """Nobody has kept such a list there before, and T3 takes the text of a picture along and no picture."""
    world.thread(world.project("shop"))
    world.say("t1", "Handed in.", "user", stamp(time.time() - 60), createdBy="agent", senderThreadId="w")  # fmt: skip
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    picture = world.base / "a/.t3/userdata/attachments/p1-1.png"
    picture.parent.mkdir()
    picture.touch()
    wrote(world, ATTACHMENT_ONLY, attachments=[{"type": "image", "id": "p1-1"}])
    words.beside(world.config.state, "t1", time.time(), True, 9000)
    world.tidy = True
    click(world, record)
    [record] = move.bring_to_an_end(world.config)
    assert (record["stage"], record["words"]) == ("done", "")
    world.use("b")
    said = words.beside(world.config.state, record["there"], time.time(), True, 9000)
    assert (
        re.search(r"\[Picture on \S+: \S+/p1-1.png\]", said) and "(empty)" not in said
    )


def test_what_somebody_else_adds_to_its_matter_is_set_aside_too(
    lead: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.tidy, state = False, lead.config.state
    shop = lead.base / "a/Documents/shop"
    lead._enter("a", "t2", f"p:{shop}", shop)  # pyright: ignore[reportPrivateUsage]
    lead.say("t2", "Handed in.", "user", stamp(time.time() - 60), createdBy="agent", senderThreadId="w")  # fmt: skip
    words.beside(state, "t2", time.time() - 0.5, False, 9000)
    wrote(lead, "It is the blue of the invoice", "t2")
    [name] = [name for word, name in noted(lead, "t2")["names"].items() if word[0] == "t2"]  # fmt: skip
    record = move.card(lead.config, move.begin(lead.config, "b", "t1", []))
    words.note(state, "t2", [name], matter="1", said="See there")
    assert packed(lead) == 4
    # The move is called off just while a step of the thread sets something aside. Then nothing of it stays.
    wrote(lead, "One more")
    whole = words._whole  # pyright: ignore[reportPrivateUsage]

    def slowly(*given: Any) -> Any:
        said = whole(*given)
        monkeypatch.setattr(words, "_whole", whole)
        move.back(lead.config, record["move"])
        return said

    monkeypatch.setattr(words, "_whole", slowly)
    words.beside(state, "t1", time.time(), True, 9000)
    assert packed(lead) is None


def test_whoever_moves_it_hears_of_the_time_in_which_nobody_could_look(
    lead: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Somebody types something, clicks and deletes the old entry, all of it before anybody has looked again."""
    lead.tidy = False
    record = move.card(lead.config, move.begin(lead.config, "b", "t1", []))
    with closing(sqlite3.connect(words.store(lead.config.state))) as db:
        db.execute("UPDATE going SET at = at - 7200")
        db.commit()
    wrote(lead, "And quickly")
    click(lead, record)
    # Somebody deletes it just while it is read. Then nobody knows whether that was all.
    assert move.read_back("t1", lambda: [lead.clear("a", "t1")]) is None
    # Whoever is killed after a reading must not find that somebody has looked.
    assert move.read_back("t1", lambda: pytest.fail("It is deleted")) is None
    [record] = move.bring_to_an_end(lead.config)
    assert (record["stage"], record["words"]) == ("done", "")
    for asked in ([], ["finish", record["move"]]):
        assert command.run(asked) == 0
        said = " ".join(capsys.readouterr().out.split())
        times = r"nobody could look .* between \d.* and \d\d:\d\d, because"
        assert re.search(times, said), said
    lead.use("b")
    said = words.beside(lead.config.state, record["there"], time.time(), True, 9000)
    assert "Make it blue" in said and "no longer has" not in said


def test_a_move_ends_although_nobody_can_read_t3_after_it(
    lead: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(move, "_STORE_S", 0.2)
    lead.tidy = False
    record = move.card(lead.config, move.begin(lead.config, "b", "t1", []))
    wrote(lead, "And quickly")
    click(lead, record)

    def broken() -> Any:
        raise words.Unread("t3_run_schema")

    monkeypatch.setattr(words, "_t3", broken)
    [record] = move.bring_to_an_end(lead.config)
    assert (record["stage"], record["words"]) == ("done", "")
    [said] = record["unread"]
    assert "nobody could look" in said


def test_a_conversation_without_another_agent_stays_one(world: World) -> None:
    """Nobody keeps what is said there. So nothing of it goes along, and over there nobody is asked about it either."""
    world.thread(world.project("shop"))
    state = world.config.state
    wrote(world, "Just chatting about lunch")
    words.beside(state, "t1", time.time(), True, 9000)
    wrote(world, "Never mind, thanks")
    assert words.beside(state, "t1", time.time(), True, 9000) == ""
    # Nor is there anything to say of what was typed last, although nobody could look at that.
    world.tidy = True
    record = world.go()
    assert (record["words"], record["unread"]) == ("", [])
    world.use("b")
    at = world.config.state, record["there"], time.time(), True, 9000
    assert words.beside(*at) == "" and not noted(world, record["there"])["bare"]


def test_what_has_gone_already_does_not_go_a_second_time(lead: World) -> None:
    lead.go()
    assert words.leaving(lead.config.state, "t1", time.time()) == {}


def test_a_thread_whose_words_cannot_be_set_aside_stays_and_says_why(
    lead: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nothing(*_: object) -> dict[tuple[str, str], str]:
        return {}

    monkeypatch.setattr(words, "_packed", nothing)
    lead.before = lambda: pytest.fail("T3 was asked")
    with pytest.raises(No, match=r"could not be set aside \(.*words_not_set_aside"):
        lead.go()
    assert "The colour" in "\n".join(words.render(noted(lead)))


def test_words_that_an_older_harness_has_brought_without_a_text_have_it_again(
    lead: World,
) -> None:
    """It wrote down that T3 no longer has them. That is so on the machine they come from, and not here."""
    there = lead.go()["there"]
    lead.use("b")
    state = lead.config.state
    words.beside(state, there, time.time(), True, 9000)
    gone = "(T3 no longer has this message)"
    with closing(sqlite3.connect(words.store(state))) as db:
        db.execute("UPDATE brought SET said = json_object('text', ?, 'attachments', json('[]'))", (gone,))  # fmt: skip
        db.commit()
    said = "\n".join(words.render(words.listing(state, there, lead.base), full=True))
    assert "Make it blue\nand not green" in said and gone not in said
    # And one that comes only now.
    with closing(sqlite3.connect(words.store(state))) as db:
        db.execute("DELETE FROM brought")
        db.commit()
    found = [[there, at, gone] for _, at in words.listing(state, there, lead.base)["bare"]]  # fmt: skip
    bare = [at for _, at, _ in found]
    about = {"thread": "old", "matters": [], "bare": bare, "texts": [["old", at, gone] for at in bare]}  # fmt: skip
    lie = words.store(state).parent / "arrived"
    (lie / "m9.json").write_text(json.dumps({"move": "m9", "there": there, "at": time.time(), "words": about}))  # fmt: skip
    said = "\n".join(words.render(words.listing(state, there, lead.base), full=True))
    assert "What about mine?" in said and gone not in said
    with closing(sqlite3.connect(words.store(state))) as db:
        assert db.execute("SELECT count(*) FROM brought").fetchone() == (0,)


@pytest.mark.parametrize("table", ["packed", "unhanded"])
def test_a_list_that_an_older_harness_has_made_gets_what_came_since(
    desk: Desk, table: str
) -> None:
    """Somebody who only reads has to be enough."""
    one = desk.says("Blue")
    assert one in desk.step()
    at = words.store(desk.state)

    def form() -> tuple[int, int]:
        with closing(sqlite3.connect(at)) as db:
            ask = "SELECT count(*) FROM sqlite_schema WHERE name = ?"
            return db.execute(ask, (table,)).fetchone()[0], db.execute("PRAGMA user_version").fetchone()[0]  # fmt: skip

    before = form()
    with closing(sqlite3.connect(at)) as db:
        db.executescript(f"DROP TABLE {table}; PRAGMA user_version = 0;")
    assert form() == (0, 0)
    assert words.brief(desk.state, "", desk.home / "shop", desk.now)
    assert form() == before and before[0] == 1
    assert one in desk.open()
    assert desk.says("Red") in desk.step()


def test_a_list_that_came_twice_is_taken_in_once(lead: World) -> None:
    record = lead.go()
    lead.use("b")
    [file] = (lead.config.state / "words/arrived").iterdir()
    same = file.read_text()
    first = noted(lead, record["there"])
    file.write_text(same)
    again = noted(lead, record["there"])
    assert first["matters"] == again["matters"] and first["bare"] == again["bare"]


def test_a_list_that_nobody_can_read_stays_and_is_never_nothing_open(
    lead: World,
) -> None:
    record = lead.go()
    lead.use("b")
    [file] = (lead.config.state / "words/arrived").iterdir()
    file.write_text(file.read_text()[:100])
    state, there = lead.config.state, record["there"]
    line = "A list that came here with a thread cannot be read, so something can be missing: "
    assert words.render(noted(lead, there)) == [line + str(file)]
    assert file.is_file()
    (said,) = words.brief(state, there, lead.base, time.time())
    assert "a list that came here cannot be read" in said
    # Other machines hear that something can be missing here, and the steps of all threads go on.
    with pytest.raises(HarnessError, match="words_arrived_unreadable"):
        words.everywhere(state, time.time())
    assert words.beside(state, there, time.time(), False, 9000) == ""


def test_a_state_of_a_newer_harness_is_open_here(lead: World) -> None:
    record = lead.go()
    lead.use("b")
    [file] = (lead.config.state / "words/arrived").iterdir()
    file.write_text(file.read_text().replace('"waits"', '"asleep"'))
    [matter, _] = noted(lead, record["there"])["matters"]
    assert (matter.title, matter.state) == ("The colour", "heard")


def test_a_thread_without_a_list_leaves_nothing_there(world: World) -> None:
    world.thread(world.project("shop"))
    assert world.go()["words"] == ""
    world.use("b")
    assert not (world.config.state / "words").exists()
