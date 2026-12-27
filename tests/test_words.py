"""What became of each word of the owner. The threads and all that is said in them are invented."""

import importlib.util
import json
import re
import sqlite3
import time
from collections.abc import Callable, Collection
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests import t3_tables
from tests.move_world import World
from tests.move_world import world as world
from tests.test_neighbours import Machine
from tests.test_neighbours import one as one

import harness_cli
from harness_cli import rules_bring
from harness_core import (
    ask,
    halves,
    listener_work,
    paths,
    reader,
    rules_look,
    rules_source,
    said_once,
    vault,
    vault_take,
    words,
)
from harness_core.ask import Reply
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
MESSAGES = "orchestration_v2_projection_messages"
ITEMS = "orchestration_v2_projection_turn_items"
THREADS = "orchestration_v2_projection_threads"
RUNS = "orchestration_v2_projection_runs"
NOON = datetime(2026, 12, 25, 12, tzinfo=UTC).timestamp()
MIN = 60.0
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


# ---- Who counts as the owner --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("by", "source", "more"), [("agent", "mcp", {"senderThreadId": "writer"})]
)
def test_only_what_the_owner_has_typed_counts(
    desk: Desk, by: str, source: str, more: dict[str, Any]
) -> None:
    desk.says("Please stop everything", by=by, source=source, **more)
    assert desk.step() == ""
    assert "Nothing" in desk.open()


# ---- What an agent has lost ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["compaction"])
def test_after_a_break_the_open_ones_come_back_in_short_and_once(
    desk: Desk, kind: str
) -> None:
    long = "The list must show every bill.\n\nAlso those of last year, and by city."
    one, two = desk.says(long), desk.says("And blue")
    three = desk.says("Forget the export")
    desk.step()
    desk.note(one, matter="The list", to="working", said="a writer is at it")
    desk.note(two, matter="Blue", to="done", said="live since noon", seen="the page at 12:00")  # fmt: skip
    if kind == "a fresh session":
        desk.run_("running", desk.now + 1, desk.now + 1, freshContext=True)
    else:
        desk.summary(kind=kind)
    said = desk.step()
    assert said.startswith("What the owner has said and what is not done yet, in short")
    brief = "The list must show every bill. Also those of last year"
    assert f"Matter 1, being worked on: The list (12:04: a writer is at it)\n  {one}, 12:02: {brief}" in said  # fmt: skip
    assert len(said) < 2500 and "\n\nAlso" not in said
    assert f"Without a note yet:\n  {three}, 12:04: Forget the export" in said
    assert said.index("Without a note") < said.index("Matter 1")
    assert "And blue" not in said, "what is done is no longer needed"
    assert said.count("harness desk note") == 1
    # Once, although T3 writes the time of the same summary again a moment later. And the ten minutes begin anew.
    desk.summary(kind=kind)
    assert desk.step() == "" and desk.step(wait=6 * MIN) == ""
    assert "Forget the export" in desk.step(wait=3 * MIN)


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


def test_the_real_vault_gets_it_and_a_broken_one_stops_nothing(
    desk: Desk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    # A machine that has no vault says nothing of one.
    desk.says(f"The password is {INVENTED} and it is for the shop")
    assert "vault" not in desk.step()
    at = Path(__file__).parents[1] / "packages/harness-core/tests/conftest.py"
    spec = importlib.util.spec_from_file_location("vault_conftest", at)
    assert spec and spec.loader
    stands_in = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stands_in)
    server = stands_in.Vault(tmp_path / "bao")
    server.let_in(paths.resolve())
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
    server.end()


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


# ---- What somebody says of it -------------------------------------------------------------------------------------------


def test_nothing_is_overwritten_and_the_last_note_counts(desk: Desk) -> None:
    one = desk.says("Blue please")
    desk.note(one, matter="Blue", to="working", said="begun")
    desk.note(matter="1", to="done", said="live since noon")
    assert "Being worked on (1)\n    1  Blue. Finished, not seen yet. live since noon. (12:02)" in desk.open()  # fmt: skip
    desk.note(matter="1", seen="blue on the page at 12:02")
    assert "Done since yesterday (1)\n    1  Blue. live since noon. Seen: blue on the page at 12:02. (12:02)" in desk.open()  # fmt: skip
    # Whoever takes something back says so with a word of its own.
    two = desk.says("No, not blue after all")
    found = desk.note(two, matter="1", to="dropped", said="taken back, stays grey")
    assert len(found["matter"].words) == 2 and "taken back" in desk.open()
    with closing(sqlite3.connect(words.store(desk.state))) as db:
        rows = db.execute("SELECT state, said FROM notes ORDER BY id").fetchall()
    assert [row[0] for row in rows] == ["working", "unseen", "done", "dropped"]
    assert rows[1][1] == "live since noon"
    # A new word alone opens it again.
    desk.note(desk.says("Is it blue?"), matter="1")
    assert "Heard, not begun (1)\n    1  Blue. It was dropped before this new word." in desk.open()  # fmt: skip
    desk.note(matter="1", to="dropped", said="stays grey")
    desk.now += 2 * words.DAY_S
    assert "Blue" not in desk.open()


@pytest.mark.parametrize(
    ("given", "more", "why"),
    [
        ([], {"matter": "New"}, "Say which words"),
        (["zz"], {"matter": "New"}, "is no short name"),
        ([], {"matter": "New", "said": "so " * 140 + "one is missing"}, "34 too many"),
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


# ---- What is open -------------------------------------------------------------------------------------------------------


def test_a_t3_of_another_form_is_an_error_and_never_nothing_open(desk: Desk) -> None:
    desk.note(desk.says("Blue"), matter="Blue")
    desk.sql(f"ALTER TABLE {MESSAGES} RENAME COLUMN created_at TO made_at")
    for asks in (desk.open, desk.step):
        with pytest.raises(HarnessError, match="t3_run"):
            asks()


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
    found = json.loads(desk.run("note", "--matter", "1", "--state", "done", "--seen", "the page at 12:04", "--json"))  # fmt: skip
    assert found["ok"] and found["matter"]["state"] == "done" and found["left"] == []


# ---- The end of a turn is read in the person's place --------------------------------------------------------------------


class Read:
    """An end of a turn, a model that says what the test wants, and what the reader has done with it."""

    message = "All is ready. Shall I install it now?"

    def __init__(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
        self.desk, self.did = desk, list[str]()
        self.meanwhile: Callable[[], object] = lambda: None
        self.half = True

        def with_it(part: str, key: str) -> bool:
            return self.half

        monkeypatch.setattr(halves, "with_it", with_it)
        monkeypatch.setattr(ask, "ask", self.model)
        monkeypatch.setattr(reader, "_sends", self.sends)
        monkeypatch.setattr(reader, "RESTS_S", 0)

    def model(self, system: str, text: str, **_: Any) -> ask.Reply:
        self.did.append("asked")
        if system == reader.AGAINST:
            return ask.Reply({"against": "none"}, "", 2_000, 20, 1.0)
        self.meanwhile()
        number = int(re.findall(r"\[#(\d+)[^\]]*\] Please install", text)[-1])
        point = {"kind": "wait", "from": number, "theirs": "install it today", "says": "yes", "its": "Shall I install it now", "sure": 90}  # fmt: skip
        return ask.Reply({"points": [point]}, "", 2_000, 100, 2.0)

    def sends(self, _: str, line: str) -> str:
        self.did.append(line)
        return ""

    def ends(self, provider: str, **more: Any) -> str:
        """What the agent gets, at once or as a message."""
        self.did.clear()
        name = "last_assistant_message" if provider != "antigravity" else "finalModelOutput"  # fmt: skip
        said = {name: self.message, "terminationReason": "model_stop", **more}

        def holds() -> bool:
            self.did.append("holds")
            return True

        ready = lambda: self.did.append("ready")  # noqa: E731
        line = reader.at_end(provider, said, self.desk.state, "lead", time.monotonic() + 9, holds, ready)  # fmt: skip
        return line or next((one for one in self.did if one.startswith("Before")), "")

    @property
    def why(self) -> str:
        return reader.rows(self.desk.state)[-1]["why"]


@pytest.fixture
def read(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> Read:
    return Read(desk, monkeypatch)


@pytest.mark.parametrize("provider", ["claude", "codex", "antigravity"])
def test_nobody_is_pushed_on_once_the_person_has_written_again(
    desk: Desk, read: Read, provider: str
) -> None:
    status = "running" if provider == "claude" else "completed"
    desk.says("Please install it today.")
    desk.run_(status, desk.now, desk.now)
    read.meanwhile = lambda: desk.says("Stop. Leave it as it is.")
    assert read.ends(provider) == "" and read.why == "somebody has written meanwhile"
    # They want it after all. So it is the word that has kept it back.
    read.meanwhile = lambda: None
    desk.says("Please install it today.")
    desk.run_(status, desk.now, desk.now, "r2")
    assert "install it today" in read.ends(provider) and read.why == ""
    # The person has heard why not, or the work is done. Nobody is asked twice for the same words, also if an agent writes in between.
    desk.agent()
    desk.run_(status, desk.now, desk.now, "r3")
    assert read.ends(provider) == "" and "asked" not in read.did
    desk.says("Thanks.")
    desk.run_(status, desk.now, desk.now, "r4")
    assert read.ends(provider) == "" and "asked" in read.did
    assert read.why == reader.REMINDED


def test_without_words_of_a_person_nobody_waits_for_a_model(
    desk: Desk, read: Read
) -> None:
    desk.run_("running", desk.now, desk.now)
    # Only agents have written.
    assert read.ends("claude") == "" and {*read.did} == {"ready"}
    desk.says("Please install it today.")
    read.half = False
    assert read.ends("claude") == "" and {*read.did} == {"ready"}
    read.half = True
    # It goes on because of a hook already.
    assert read.ends("claude", stop_hook_active=True) == "" and {*read.did} == {"ready"}
    desk.now += reader.DAY_S + MIN
    assert read.ends("claude") == "" and {*read.did} == {"ready"}
    # And with their words it is read, so the ways above were not closed for another reason.
    desk.says("Please install it today.")
    assert "install it today" in read.ends("claude") and "holds" in read.did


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
    words.note(world.config.state, "t1", [second], matter="The speed", to="done", seen="the page at 12:00")  # fmt: skip
    return world


def noted(on: World, thread: str = "t1") -> dict[str, Any]:
    return words.listing(on.config.state, thread, on.base / "nowhere")


# ---- Their general rules -------------------------------------------------------------------------------------------------


def rules_of(*rows: str) -> str:
    """A source with these rules. One that begins with `!` is ours, and any other is the person's own word."""
    said = list[str]()
    for row in rows:
        text, _, more = row.partition(" // ")
        whose = (
            "the lead, 1 Dec 2026" if row.startswith("!") else "the owner, 1 Dec 2026"
        )
        said.append(f"- {text.lstrip('!')}\n  <!-- why: a trial | whose: {whose}{f' | {more}' if more else ''} -->")  # fmt: skip
    return "\n".join(["# Rules", "", "## All", "", *said, "", rules_source.END, ""])


def a_home(tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:  # fmt: skip
    home = tmp_path / name
    for folder in (".claude", ".codex", ".config/agent-harness"):
        (home / folder).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return paths.resolve()


def test_no_rule_of_the_person_is_lost_when_files_are_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    config = a_home(tmp_path, "a", monkeypatch)
    file, source = config.home / ".claude/CLAUDE.md", rules_source.place(config)
    file.write_text("My own words.\n")
    source.write_text(rules_of("**Say it.** Aloud.", "**Codex.** Alone. // for: codex", "**Ask.** First. // for: leads"))  # fmt: skip
    rules_bring.write(config)
    text = file.read_text()
    assert "Aloud" in text and "Alone" not in text and "First" not in text and "why:" not in text  # fmt: skip
    # What stood there before, and what somebody writes into it later, is kept.
    file.write_text(text + "- A rule by hand.\n")
    rules_bring.write(config)
    assert file.read_text() == text
    kept = [one.read_text() for one in (config.state / "rules/kept").iterdir()]
    assert "My own words.\n" in kept and text + "- A rule by hand.\n" in kept
    named = " ".join(one.message for one in rules_bring.checks(config, ever=True))
    assert "What stood in ~/.claude/CLAUDE.md until" in named
    # A source that was cut off is used for nothing.
    whole = source.read_text()
    source.write_text(whole.replace("**Say it.** Aloud.", "**Say it.** Softly.")[:-20])
    with pytest.raises(rules_source.Wrong, match="isn't whole"):
        rules_bring.write(config)
    assert file.read_text() == text
    # Taken out by hand and said in other words by hand: both are in the archive, and one command brings a rule back.
    source.write_text(rules_of("**Say it.** Softly.", "**Codex.** Alone. // for: codex"))  # fmt: skip
    rules_bring.write(config)
    archive = (config.config / rules_source.ARCHIVE).read_text()
    assert "Aloud" in archive and "First" in archive and "Softly" in file.read_text()
    rules_source.back(config, "ask")
    assert "First" in rules_source.written(rules_source.read(source.read_text()), "leads", "a", Path("x"))  # fmt: skip


def test_a_machine_that_lacks_the_rules_is_asked_again_and_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    there = a_home(tmp_path, "b", monkeypatch)
    config = a_home(tmp_path, "a", monkeypatch)
    row = "[machines.{0}]\nssh = '{0}'\nfolder = '/x'\npython = '/x'\nuv = '/x'\ncheckouts = []\n"
    config.host_toml.write_text(row.format("b") + row.format("c"))
    source = rules_source.place(config)
    source.write_text(rules_of("**Say it.** Aloud.", "**Here.** Only. // on: c"))
    monkeypatch.setattr(rules_bring, "ask", lambda to, said: (rules_bring._takes(there, said), "") if to.reach[-1] == "b" else ({}, "no connection"))  # pyright: ignore  # fmt: skip
    assert rules_bring.bring(config) == {"b": "", "c": "no connection"}
    text = (there.home / ".claude/CLAUDE.md").read_text()
    assert "Aloud" in text and "Only" not in text
    # Once its rules are the person's own, what they write stays, also after the next hour.
    own: dict[str, Any] = {"you": "b", "from": "a", "home": "/x", "files": {}, "rules": None}  # fmt: skip
    rules_bring._takes(there, own)  # pyright: ignore[reportPrivateUsage]
    (there.home / ".claude/CLAUDE.md").write_text("Mine alone.\n")
    rules_bring.put_right(there)
    assert (there.home / ".claude/CLAUDE.md").read_text() == "Mine alone.\n"
    # The one that has them isn't asked again, and the other one is, a minute later and until it has them.
    assert rules_bring.bring(config, due=True) == {}
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 61)
    assert rules_bring.bring(config, due=True) == {"c": "no connection"}

    def faults() -> list[str]:
        return [one.message for one in rules_bring.checks(config) if one.state == "you" and not one.note]  # fmt: skip

    # A laptop that has slept for days is no fault. One that answers and can't take them is one, an hour later.
    later = now + 3 * 86_400
    monkeypatch.setattr(time, "time", lambda: later)
    assert (
        rules_bring.bring(config, due=True) == {"c": "no connection"} and not faults()
    )
    monkeypatch.setattr(rules_bring, "ask", lambda *_: ({}, "no harness there"))  # pyright: ignore  # fmt: skip
    later += 7200
    assert (
        rules_bring.bring(config, due=True) == {"c": "no harness there"}
        and not faults()
    )
    later += 3700
    [fault] = faults()
    assert "c doesn't have the general rules of now (no harness there" in fault


def test_only_what_is_proven_changes_a_rule_and_theirs_never_go_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    config = a_home(tmp_path, "a", monkeypatch)
    for name in ("old", "lost"):
        (config.home / f"{name}.py").write_text(f"# the program {name}\n" * 9)
    source = rules_source.place(config)
    source.write_text(rules_of(
        "**Start** with `~/old.py`.", "!**Then** take `~/lost.py`.", "**And** `~/lost.py` too.",
        "!**Until** it is over. // until: 1 Dec 2026", "**Speak** up.", "!**Speak never** aloud.",
        "!**Write** it into `~/not-there-yet.md` and call `harness run command`.",
    ))  # fmt: skip
    said = {"pairs": [
        {"a": "speak", "b": "speak-never", "a_says": "Speak up", "b_says": "Speak never aloud"},
        {"a": "start", "b": "and", "a_says": "words that stand nowhere", "b_says": "too"},
    ]}  # fmt: skip
    asked = list[str]()

    def night() -> list[str]:
        return rules_look.nightly(config, ask_help=lambda _: (0, ""), asks=lambda _, text: asked.append(text) or Reply(said, "", 1, 1, 1.0))  # fmt: skip

    night()
    left = source.read_text()
    # What a model claims is named, and no rule goes by that alone.
    assert "Speak never" in left and "**Until**" not in left and "~/lost.py" in left
    (config.home / "old.py").rename(config.home / "new.py")
    (config.home / "lost.py").unlink()
    night()
    left = source.read_text()
    assert "`~/new.py`" in left and "~/old.py" not in left.replace("was ~/old.py", "")
    assert "**Then**" not in left and "**And**" in left and "**Write**" in left
    assert {code for code, _, _ in rules_look.said(config) if "out" not in code} == {"rules.gone", "rules.against"}  # fmt: skip
    gone = {*rules_source.archived(config)}
    assert gone >= {"then", "until"} and "speak-never" not in gone
    # Without a change nobody is asked again.
    night()
    assert len(asked) == 2 or asked[-1] != asked[-2]
    count = len(asked)
    night()
    assert len(asked) == count


def test_whoever_leads_gets_the_rules_for_it_and_a_helper_never(desk: Desk) -> None:
    """The rules for whoever leads come by themselves: once in a conversation, whole, and to nobody who has only a lead."""
    config = paths.resolve()
    of_leads = rules_source.leads_file(config)
    of_leads.parent.mkdir(parents=True)
    of_leads.write_text("# For whoever leads\n\n" + "".join(f"- Rule {chr(65 + n)}: {'so ' * 60}\n" for n in range(20)))  # fmt: skip
    desk.says("Go on with it.", "lead")
    desk.agent("Write it.", "writer")

    def part(thread: str, event: str = "SessionStart", tool: str = "", provider: str = "claude", **more: Any) -> str:  # fmt: skip
        payload = {"tool_calls": [{"tool_name": tool}], "tool_name": tool, **more}
        ask = listener_work.Ask(provider, event, payload, config.state, 0, 0, [])
        with pytest.MonkeyPatch.context() as env:
            env.setenv("T3CODE_THREAD_ID", thread)
            return str(dict(listener_work.PARTS[provider][event])["leads"](ask))

    whole = of_leads.read_text().strip()
    for provider, event in (("claude", "UserPromptSubmit"), ("codex", "SessionStart"), ("antigravity", "PreInvocation")):  # fmt: skip
        assert part("lead", event, provider=provider) == whole
        assert part("writer", event, provider=provider) == ""
    assert part("lead", agent_id="inside") == "" == part("")
    # It begins a helper of its own in the middle of its work. From then on it leads.
    for provider, step in (("claude", "PostToolBatch"), ("codex", "PostToolUse")):
        assert part("writer", step, "Bash", provider) == ""
        assert part("writer", step, "mcp__t3-code__delegate_task", provider) == whole
    row = ("s1", "writer", "n1", "claude", "app_owned", "running", stamp(NOON), stamp(NOON), "{}")  # fmt: skip
    desk.sql("INSERT INTO orchestration_v2_projection_subagents(subagent_id, thread_id, parent_node_id, provider, origin, status, started_at, updated_at, payload_json) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)", *row)  # fmt: skip
    assert part("writer", source="compact") == whole
    # What doesn't fit beside it isn't lost and doesn't count as told. It comes with the next answer.
    told, who = said_once.Told(config.state / "told.json"), ("s", "")
    heard, left = list[str](), [("leads", whole), ("begins", "Two others work here.")]
    while left:
        now, left = told.says(who, left, NOON, False, 1_500)
        assert sum(len(text) for _, text in now) <= 1_500
        heard += [text for _, text in now]
    assert len(heard) > 2 and "".join(heard).replace("\n", "") == f"{whole}Two others work here.".replace("\n", "")  # fmt: skip
    assert told.says(who, [("leads", whole)], NOON, True, 1_500) == ([], [])
