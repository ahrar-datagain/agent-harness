"""What became of each word of the owner. The threads and all that is said in them are invented."""

import importlib.util
import json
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
from harness_core import (
    ask,
    halves,
    paths,
    reader,
    vault,
    vault_take,
    words,
)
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

    def model(self, *_: Any, **__: Any) -> ask.Reply:
        self.did.append("asked")
        self.meanwhile()
        point = {"kind": "wait", "theirs": "install it today", "its": "Shall I install it now", "sure": 90}  # fmt: skip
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
    # The same end without that word. So it is the word that has kept it back.
    read.meanwhile = lambda: None
    desk.run_(status, desk.now, desk.now, "r2")
    assert "install it today" in read.ends(provider) and read.why == ""
    # The person has heard why not, or the work is done. Nobody is asked twice for the same words.
    desk.says("Thanks.")
    desk.run_(status, desk.now, desk.now, "r3")
    assert read.ends(provider) == "" and "before" in read.why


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
