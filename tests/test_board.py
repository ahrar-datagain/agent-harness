"""The board for people, and its page. The threads, the pieces, the checks and the service are invented."""

import json
import os
import shutil
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from tests.faults_world import MENDED, SUM, Garden, fault
from tests.faults_world import garden as garden
from tests.test_desk import Desk, launched
from tests.test_desk import later as later
from tests.test_neighbours import Machine
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_readings import HIGH, Writer, verdict
from tests.test_readings import lead as lead
from tests.test_readings import named as named
from tests.test_readings import room as room
from tests.test_readings import writer as writer
from tests.test_waiting import ME, Queue
from tests.test_waiting import queue as queue
from tests.walks_world import KEY, PROGRAM, Colophon, keep

import harness_cli
from harness_core import (
    board,
    board_send,
    calm_git,
    colophon_tickets,
    desk,
    handed,
    kept_messages,
    live,
    migration_view,
    neighbours,
    neighbours_list,
    older,
    older_read,
    older_take,
    paths,
    running,
    threads,
    ticket_of,
    ticket_shows,
    ticket_starts,
    ticket_stays,
    ticket_writer,
    walks,
)
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

SAYS = "The list of orders is there at once"
PRIVATE = "WillowMeadow"


class Board:
    """The machine that publishes, its settings, and the stand-in for Colophon."""

    n = 0

    def __init__(self, on: Machine, colophon: Colophon, cap: Any) -> None:
        self.on, self.colophon, self.cap = on, colophon, cap
        self.checks = on.home / "checks"
        self.checks.mkdir()
        self.file = on.config.config / "board.toml"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.set()

    def set(self, **more: str) -> None:
        said = {
            **{"address": "our-board", "workspace": "garden", "lead": "mcp:alpha"},
            **{"checks": str(self.checks), "repo": str(self.on.root), "out": "main"},
            **{"time_zone": "Asia/Kolkata", **more},
        }
        rows = [f"{name} = {json.dumps(value)}\n" for name, value in said.items() if value]  # fmt: skip
        self.file.write_text("".join(rows))

    def run(self, *args: str, ok: bool = True) -> str:
        """As a person at a shell, or as the timer."""
        self.on.here()
        self.on.patch.delenv("T3CODE_THREAD_ID", raising=False)
        self.cap.readouterr()
        code = harness_cli.main(["desk", "board", *args])
        self.on.patch.setenv("T3CODE_THREAD_ID", ME)
        out = self.cap.readouterr().out
        assert code == (0 if ok else 3), out
        return out

    def look(self) -> board.Board:
        self.on.here()
        chosen = board.settings(self.on.config)
        assert chosen
        kept = board_send.last(self.on.config, chosen).get("out", {})
        return board.look(self.on.config, chosen, kept, time.time())

    def far(self) -> dict[str, str]:
        return {one.name: one.state for one in self.look().pieces}

    def page(self) -> str:
        """What people see at Colophon."""
        return self.colophon.live("our-board")["index.html"].decode()

    @property
    def versions(self) -> int:
        site = self.colophon.sites.get("our-board")
        return len(site["versions"]) if site else 0

    def check(self, name: str, commit: str, *rows: str, says: str = "") -> Path:
        at = self.checks / name
        at.mkdir(exist_ok=True)
        (at / "pieces.txt").write_text("\n".join([f"commit {commit}", *rows, ""]))
        self.wrote(at / "pieces.txt")
        if says:
            self.says(at, f"  static: 3 s\n{says} {name} {commit[:12]} after 12 min | 9 tests, 9 passed\n")  # fmt: skip
        return at

    def says(self, at: Path, text: str, ago: float = 0) -> None:
        (at / "verdict.txt").write_text(text)
        self.wrote(at / "verdict.txt", ago)

    def wrote(self, at: Path, ago: float = 0) -> None:
        """Each file is a moment newer than the last one, whatever the clock of the file system can tell apart."""
        self.n += 1
        when = time.time() - ago + self.n / 20
        os.utime(at, (when, when))

    def lines(self) -> list[desk.Line]:
        world = desk.world(self.on.config.state, self.on.id)
        return [line for line in world.lines if line.sender[1] == board.SENDER]

    def told(self) -> list[str]:
        """What the board has said to the lead."""
        return [line.text for line in self.lines()]


def _no_wait(service: walks.Service, seconds: float) -> None:
    pass


@pytest.fixture
def shown(one: Machine, queue: Queue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Generator[Board]:  # fmt: skip
    colophon = Colophon()
    threading.Thread(target=colophon.serve_forever, daemon=True).start()
    program = tmp_path / "colophon"
    program.write_text(PROGRAM.format(python=sys.executable))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(program))
    monkeypatch.setenv("COLOPHON_API", colophon.address)
    monkeypatch.setattr(walks.Service, "pause", _no_wait)
    # The program for the tickets would go on for minutes after the test.
    monkeypatch.setattr(ticket_stays, "look", partial(_says, None))
    one.here()
    keep(KEY.encode())
    names = paths.resolve().leak_denylist
    names.parent.mkdir(parents=True, exist_ok=True)
    names.write_text(f"{PRIVATE}\n")
    yield Board(one, colophon, capsys)
    colophon.shutdown()
    colophon.server_close()
    # Whatever a test did, the board never asked for anything but a private page.
    for ran in colophon.ran:
        assert ran["args"][0] == "publish"
        assert ran["args"][ran["args"].index("--visibility") + 1] == "private"


def described(who: Writer) -> Writer:
    who.run("say", "--people", SAYS)
    return who


# ---- How far a piece is -------------------------------------------------------------------------------------------------


def test_a_piece_goes_its_way_without_anybody_keeping_the_board(
    named: Writer, shown: Board
) -> None:
    piece = described(named)
    piece.run("say", "The query is rewritten")
    assert shown.far() == {"Orders": board.BUILT}
    first = piece.commits()
    reading = piece.ready()
    child = piece.starts(reading)
    piece.hears()
    [one] = shown.look().pieces
    assert (one.state, one.round) == (board.BEING_READ, 1)
    piece.ends(child, verdict(reading["id"], "FIX", first, HIGH, HIGH + " again"))
    piece.hears()
    [one] = shown.look().pieces
    assert (one.state, one.round, one.found) == (board.BACK, 1, 2)
    second = piece.commits()
    piece.is_read(second, "GO")
    piece.hears()
    assert shown.far() == {"Orders": board.READ}
    # Whoever puts versions together moves the piece to a commit of its own.
    shown.on.git("cherry-pick", first, second)
    moved = shown.on.git("rev-parse", "HEAD")
    shown.on.git("branch", "-q", "next", moved)
    shown.on.git("reset", "-q", "--hard", "HEAD~2")
    row = f"orders = {second[:12]} > {shown.on.git('rev-parse', 'next~1')[:12]} {moved[:12]}"  # fmt: skip
    shown.check("next-1", moved, row)
    assert shown.far() == {"Orders": board.CHECK}
    for says, state in (("RED", board.RED), ("GREEN", board.GREEN)):
        shown.check("next-1", moved, row, says=says)
        assert shown.far() == {"Orders": state}
    assert shown.look().pieces[0].tests == 9
    shown.on.git("merge", "-q", "--ff-only", "next")
    [one] = shown.look().pieces
    assert one.state == board.OUT and one.since


# ---- The list of each version -------------------------------------------------------------------------------------------


def test_a_check_counts_only_with_a_verdict_about_this_very_commit(
    shown: Board, later: Callable[[float], None]
) -> None:
    def states() -> dict[str, str]:
        return {one["name"]: one["state"] for one in board.checks(shown.checks, time.time())}  # fmt: skip

    row = f"x = {'b' * 12}"
    shown.check("next-1", "a" * 40, row)
    at = shown.check("next-2", "a" * 40, row)
    shown.says(at, f"GREEN next-2 {'e' * 12} after 9 min\n", ago=120)
    at = shown.check("next-3", "a" * 40, row)
    shown.says(at, "NO RESULT: stopped\n", ago=120)
    shown.check("next-4", "a" * 40, row).rename(shown.checks / "next-4-stopped")
    (shown.checks / "without-a-list").mkdir()
    at = shown.check("next-5", "a" * 40, row, says="GREEN")
    assert states() == {"next-1": board.CHECK, "next-2": board.NONE, "next-3": board.NONE, "next-5": board.GREEN}  # fmt: skip
    # One that is just being written is no missing one.
    for text in ("", "  static: FAIL 1 s\n"):
        shown.says(at, text, ago=5)
        assert states()["next-5"] == board.CHECK
    shown.says(at, "", ago=90)
    assert states()["next-5"] == board.NONE
    # Between two parts nothing changes there for a while. Only after a long time it has certainly ended.
    later(30 * 60)
    assert states()["next-1"] == board.CHECK
    later(15 * 60)
    assert states()["next-1"] == board.NONE


def goes_out(shown: Board, tip: str, name: str = "orders", check: str = "next-1") -> None:  # fmt: skip
    """This commit goes out as it is, in a version with a green check."""
    shown.on.git("merge", "-q", "--ff-only", tip)
    shown.check(check, tip, f"{name} = {tip[:12]}", says="GREEN")


def test_what_is_out_stands_there_whatever_its_thread_does_next(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    """The thread is no piece. Its next part is one, as soon as somebody says what it is or hands it in."""
    piece = described(writer)
    tip = piece.commits()
    piece.hand_in("Done")
    piece.run("say", "It waits for its version")
    goes_out(shown, tip)
    # That word was about what is out now. Nobody has begun anything else, so nothing is missing.
    assert shown.far() == {"Orders": board.OUT} and not shown.look().more
    shown.run("publish")
    later(600)
    piece.run("say", "I begin with the second part")
    found = shown.look()
    assert [(one.name, one.state) for one in found.pieces] == [("Orders", board.OUT)]
    assert (found.more, found.bare) == (1, ["ORDERS"])
    # The board tells the machines what it lacks, and the writer reads it with the next line.
    shown.run("publish")
    shown.on.look()
    later(200)
    assert "or what went out before" in piece.run("say", "It goes on")
    piece.run("say", "--people", "Orders of last year open as well")
    assert "--people" not in piece.run("say", "It goes on")
    rows = [(one.state, one.says) for one in shown.look().pieces]
    # What is out keeps its own words.
    assert rows == [(board.OUT, SAYS), (board.BUILT, "Orders of last year open as well")]  # fmt: skip
    piece.commits()
    piece.hand_in("The second part")
    rows = [(one.state, one.says) for one in shown.look().pieces]
    assert rows == [(board.OUT, SAYS), (board.WAITS, "Orders of last year open as well")]  # fmt: skip


def test_one_question_to_git_for_any_number_of_pieces(
    shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, ...]] = []
    real = calm_git.look

    def look(repo: Path, *args: str, **more: Any) -> bytes:
        asked.append(args)
        return real(repo, *args, **more)

    monkeypatch.setattr(calm_git, "look", look)
    commit = shown.on.git("rev-parse", "HEAD")
    counts: list[int] = []
    for many in (1, 150):
        rows = [f"piece {n} = {n:012x} > {commit[:12]}" for n in range(many)]
        shown.check("next-1", commit, *rows, says="GREEN")
        asked.clear()
        assert shown.look().more + shown.look().earlier == many
        counts.append(len(asked))
    assert counts[0] == counts[1]


# ---- A check that begins or ends while somebody looks -------------------------------------------------------------------


# ---- Other machines -----------------------------------------------------------------------------------------------------


# ---- What stands on the page --------------------------------------------------------------------------------------------


def _chosen(shown: Board) -> board.Settings:
    shown.on.here()
    chosen = board.settings(shown.on.config)
    assert chosen
    return chosen


def test_a_private_name_never_goes_out_and_holds_up_only_its_own_piece(
    writer: Writer, shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer.run("say", "The query is rewritten")
    described(writer)
    # Where the list of names is, the sentence is refused at once.
    refused = writer.run("say", "--people", f"The orders of {PRIVATE}", ok=False)
    assert "private name" in refused and PRIVATE not in refused
    launched(shown.on, "other", "SECOND · part", "mcp:alpha")
    second = Desk(shown.on, "other", shown.cap)
    second.say("It goes on")

    # A machine without the list lets it through, so the one that publishes looks again.
    def fits(text: str) -> str:
        return text

    monkeypatch.setattr(board, "fits", fits)
    second.say("--people", f"The orders of {PRIVATE}")
    out = shown.run("publish")
    page = shown.page()
    assert SAYS in page and "1 more piece that nobody" in page
    assert PRIVATE not in page + out + "".join(shown.told())
    assert ["SECOND" in one and "denylist:L1" in one for one in shown.told()] == [True]
    second.say("--people", "The orders of a garden")
    shown.run("publish")
    assert "The orders of a garden" in shown.page()
    assert shown.told() == ["The page renews itself again."]


def test_without_the_list_of_private_names_nothing_goes_out(
    writer: Writer, shown: Board
) -> None:
    described(writer)
    paths.resolve().leak_denylist.write_text("# nothing\n")
    assert "list of private names" in shown.run("publish", ok=False)
    paths.resolve().leak_denylist.unlink()
    assert "list of private names" in shown.run("publish", ok=False)
    assert not shown.colophon.calls and not shown.colophon.ran


# ---- Where it goes ------------------------------------------------------------------------------------------------------


def test_the_board_only_goes_to_a_private_page_that_is_there(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    shown.run("publish")
    site = shown.colophon.sites["our-board"]
    for wider in ("unlisted", "public", "password", "restricted"):
        site["visibility"] = wider
        assert wider in shown.run("publish", ok=False)
    assert site["visibility"] == "restricted" and shown.versions == 1
    del shown.colophon.sites["our-board"]
    assert "no longer there" in shown.run("publish", ok=False)
    assert not shown.colophon.sites


def _cannot_ask_git(shown: Board, monkeypatch: pytest.MonkeyPatch) -> str:
    def look(*_: object, **__: object) -> bytes:
        raise HarnessError("git_failed")

    monkeypatch.setattr(calm_git, "look", look)
    return "What is out"


@pytest.mark.parametrize("breaks", [_cannot_ask_git])  # fmt: skip
def test_what_cannot_be_read_never_becomes_a_page(
    writer: Writer,
    shown: Board,
    later: Callable[[float], None],
    breaks: Callable[..., str],  # fmt: skip
) -> None:
    tip = described(writer).commits()
    writer.hand_in("Done")
    goes_out(shown, tip)
    shown.run("publish")
    at = shown.on.config.state / "board" / "our-board.json"
    out = json.loads(at.read_bytes())["out"]
    assert shown.far() == {"Orders": board.OUT} and out
    with pytest.MonkeyPatch.context() as patch:
        why = breaks(shown, patch)
        later(2 * 3600)
        said = shown.run("publish", "--due", ok=False)
        # The page stays as it is, and so does all that was noted. It may pass by itself, so nobody is woken.
        assert why in said and shown.versions == 1 and not shown.told()
        assert json.loads(at.read_bytes())["out"] == out
        assert "nothing would go out now" in shown.run()
        later(3600)
        shown.run("publish", "--due", ok=False)
        assert why in shown.told()[0]
    shown.set()
    if not shown.checks.exists():
        shown.checks.with_name("away").rename(shown.checks)
    later(7200)
    shown.run("publish", "--due")
    assert 'id="hb-out"' in shown.page()
    assert shown.told() == ["The page renews itself again."]


# ---- Quiet times --------------------------------------------------------------------------------------------------------


def _stamp(shown: Board, seconds: float) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(time.time() + seconds, _chosen(shown).zone).strftime("%Y-%m-%d %H:%M")  # fmt: skip


def test_in_a_quiet_time_nothing_is_touched(writer: Writer, shown: Board) -> None:
    described(writer).run("say", "It goes on")
    times = shown.on.home / "quiet.tsv"
    # Two that touch are one, and nothing is begun right before one.
    first, middle, last = (_stamp(shown, at) for at in (180, 3600, 7200))
    times.write_text(f"# for people\n{middle}\t{last}\n{first}\t{middle}\tthe walk\n")
    shown.set(quiet=str(times))
    before = {one: one.stat().st_mtime_ns for one in shown.on.config.state.rglob("*")}
    out = shown.run("publish", "--due")
    assert "Quiet until" in out and last[-5:] in out and "walk" not in out
    assert "Quiet until" in shown.run("publish")
    after = {one: one.stat().st_mtime_ns for one in shown.on.config.state.rglob("*")}
    assert before == after and not shown.colophon.calls and not shown.colophon.ran


# ---- What happens stands on its ticket by itself ------------------------------------------------------------------------


class Ticket:
    """One ticket in Colophon: its words, its list, and a version that only whoever has read it last may change."""

    def __init__(self) -> None:
        self.version, self.words, self.items = 1, dict[str, str](), dict[str, Any]()
        self.writes, self.past = 0, list[Any]()
        self.meanwhile: Callable[[], None] | None = None
        """What somebody else does between the reading and the writing."""

    def call(self, args: list[str], *, stdin: str = "", **_: Any) -> Any:
        what, said = " ".join(args[:2]), json.loads(stdin or "null")
        if what == "issue history":
            return [{**one, "version": one["issue_version"]} for one in self.past[::-1]]
        if "--if-version" in args:
            if meanwhile := self.meanwhile:
                self.meanwhile = None
                meanwhile()
            if int(args[args.index("--if-version") + 1]) != self.version:
                raise colophon_tickets.TicketCallError("colophon_call_failed", "Somebody has changed it.")  # fmt: skip
            self.version, self.writes = self.version + 1, self.writes + 1
        if what == "context update":
            self.words |= said["context"]
            self.past.append({"issue_version": self.version, "context": dict(self.words), "actor": {"agent": {"session": "harness-tickets"}}})  # fmt: skip
        elif what == "work update":
            for its in said:
                id_ = its["id"]
                if its.pop("remove", False):
                    del self.items[id_]
                else:
                    self.items[id_] = {"note": None, **self.items.get(id_, {}), **its}
        return {
            **{"version": self.version, "issue_version": self.version},
            **{"status": "work", "status_category": "in_progress", "transitions": []},
            **{"context": dict(self.words), "history": self.past, "artifacts": []},
            **{"items": [dict(its) for its in self.items.values()], "next": None},
        }

    def person(self, name: str, text: str) -> None:
        self.words[name] = f"{text}\n\n{self.words.get(name, '')}".strip()
        self.version += 1


def _says(what: Any, *_: object) -> Any:
    return what


@pytest.fixture
def ticket(shown: Board, monkeypatch: pytest.MonkeyPatch) -> Ticket:
    found = Ticket()
    monkeypatch.setattr(colophon_tickets, "call", found.call)
    monkeypatch.setattr(colophon_tickets, "list_projects", lambda: [{"key": "GARDEN"}])
    monkeypatch.setattr(ticket_writer, "turn", partial(_says, True))
    return found


def works(monkeypatch: pytest.MonkeyPatch, now: float, steps: list[tuple[str, bool]], text: str = "", stops: Any = {}, unseen: bool = False) -> dict[str, str]:  # fmt: skip
    """What an agent has told by now, and what becomes of it on its ticket. `stops` are the threads that somebody has stopped. `unseen` is
    the minute in which T3 begins again."""
    who, now = ("here", "mcp:alpha"), now + 1_000_000
    of = {"ticket": "GARDEN-7", "since": 1_001_000.0, "helps": False, "steps": steps}
    world = desk.World("here", now)
    world.tickets["here"] = 0.0, {"threads": {who[1]: of}}
    world.titles[who], world.states[who], world.last[who] = ("ORDERS · at once", now), "running", now  # fmt: skip
    world.tickets["here"][1]["rests"] = stops
    for name in stops:
        world.tickets["here"][1]["threads"][name] = {**of, "helps": name != who[1]}
        world.states["here", name] = "interrupted"
    if unseen:
        world.states.clear()
        world.unseen.add("here")
    if text:
        world.lines.append(desk.Line(who, "ORDERS", desk.NOBODY, False, text, "", "", "", "", now, now))  # fmt: skip
    monkeypatch.setattr(desk, "world", partial(_says, world))
    return ticket_writer.bring(paths.resolve(), now)


def test_a_ticket_keeps_every_word_of_a_person_and_is_written_only_when_something_happens(
    ticket: Ticket, monkeypatch: pytest.MonkeyPatch
) -> None:
    theirs = {"id": "p", "kind": "todo", "title": "Tell the gardener", "state": "open"}
    alike = {"id": "q", "kind": "todo", "title": "Read all orders", "state": "open"}
    ticket.items = {"p": {**theirs, "note": None}, "q": {**alike, "note": None}}
    ticket.words = {"update": "Typed by hand."}
    ticket.meanwhile = lambda: ticket.person("update", "Written in the same second.")
    steps = [("Read all orders", False), ("Show them at once", False)]
    assert works(monkeypatch, 2000, steps)
    mine = "ORDERS works on it"
    first = dict(ticket.words)
    assert first["update"].endswith("\n\nWritten in the same second.\n\nTyped by hand.")
    # Without anything new nothing is written, however often it looks, also once it has forgotten all it knew.
    writes = ticket.writes
    for at in (2001, 9000, 90_000):
        assert not works(monkeypatch, at, steps)
    shutil.rmtree(ticket_writer.store(paths.resolve().state).parent)
    works(monkeypatch, 90_001, steps)
    assert ticket.words == first and len(ticket.items) == 3
    # What a person writes above, below or into the words of the program stays, and those stand there once.
    ticket.person("update", "Please keep the old order.")
    ticket.words["in_progress"] = first["in_progress"].replace(mine, "ORDERS is slow with it")  # fmt: skip
    ticket.version += 1
    assert works(monkeypatch, 95_000, [("Read all orders", True)], "All are read.")
    assert "Please keep the old order." in ticket.words["update"]
    assert ticket.words["update"].endswith("Typed by hand.")
    assert ticket.words["update"].count(ticket_shows.SIGN) == 1
    assert "ORDERS is slow with it" in ticket.words["in_progress"]
    # A step that a person typed gets its tick from the agent. No step of theirs is ever taken off, and one that they took off stays off.
    assert ticket.items["q"]["state"] == "done" and ticket.items["p"]["state"] == "open"
    works(monkeypatch, 99_000, [("Something else", False)])
    assert {"p", "q"} <= ticket.items.keys()
    [new] = [one for one, its in ticket.items.items() if its["title"] == "Something else"]  # fmt: skip
    del ticket.items[new]
    ticket.version += 1
    works(monkeypatch, 105_000, [("Something else", True)], "It goes on.")
    assert new not in ticket.items
    assert ticket.writes - writes < 10
    assert "Show them at once" not in {one["title"] for one in ticket.items.values()}


def test_nothing_private_goes_onto_a_ticket(
    ticket: Ticket, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = [(f"Ask {PRIVATE} for the list", False), ("Read all orders", False)]
    works(monkeypatch, 2000, steps, f"{PRIVATE} has 40 orders. All others are read.")
    out = json.dumps([ticket.words, ticket.items])
    assert PRIVATE not in out and "All others are read." in out
    assert "something private" in out and "Read all orders" in out


def test_a_pause_of_all_agents_is_written_once_however_they_go_on(
    ticket: Ticket, monkeypatch: pytest.MonkeyPatch
) -> None:
    why = f"{PRIVATE} wants to wait. All pause until Monday."
    names = [*(f"mcp:{number}" for number in range(7)), "mcp:alpha"]
    stops = {one: {"at": 1_002_000.0 + 60 * n, "by": "agent", "why": why, "until": 0.0} for n, one in enumerate(names)}  # fmt: skip
    works(monkeypatch, 3000, [], stops=stops)
    assert "have been paused since" in ticket.words["blockers"]
    assert "All pause until Monday" in ticket.words["blockers"]
    assert PRIVATE not in json.dumps(ticket.words)
    for name in names[:3]:
        del stops[name]
        assert not works(monkeypatch, 3001, [], stops=stops)
    # While T3 begins again nobody knows how its threads are, so none is called closed.
    assert not works(monkeypatch, 9000, [], stops=stops, unseen=True)


def test_a_thread_has_a_ticket_only_if_its_order_gives_it_one(tmp_path: Path) -> None:
    keys, given = {"GARDEN"}, ticket_of.given
    assert given("You build the list, ticket GARDEN-7, for all.", keys) == "GARDEN-7"
    assert given("Take ticket GARDEN-7, in your own folder.", keys) == "GARDEN-7"
    assert given("GARDEN-7 · the list\nNot like GARDEN-5.", keys) == "GARDEN-7"
    for text in (
        *("Look at `GARDEN-5..9`.", "Tickets GARDEN-5 and GARDEN-7 are yours."),
        *("Go on.\nIt is like GARDEN-5.", "Read UTF-8 in ticket SHA-256."),
    ):
        assert not given(text, keys), text


def test_a_commit_that_begins_with_a_ticket_says_whose_the_work_is(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.here()
    config, now = paths.resolve(), time.time()
    alpha = threads.Thread(id="mcp:alpha", title="ORDERS · at once", state="running", project="p", root="", folder="", branch="", parent="", finished=False, last=now, ticket="")  # fmt: skip
    monkeypatch.setattr(ticket_of, "_orders", partial(_says, ({alpha.id: [(now - 900, "Make the list fast.")]}, {})))  # fmt: skip
    assert not ticket_of.look(config, [alpha], {"GARDEN"}, now)
    ticket_of.handed(
        config.state, alpha.id, "UTF-8 everywhere, as GARDEN-5 wants it", now
    )
    ticket_of.handed(config.state, alpha.id, "GARDEN-5, GARDEN-6: both lists", now)
    assert not ticket_of.look(config, [alpha], {"GARDEN"}, now + 1)
    ticket_of.handed(config.state, alpha.id, "GARDEN-7: read all orders at once", now)
    its = ticket_of.look(config, [alpha], {"GARDEN"}, now + 2)[alpha.id]
    # It was at that all the time, and not only since it has handed it in.
    assert (its["ticket"], its["since"], its["helps"]) == ("GARDEN-7", now - 900, False)


# ---- A ticket that starts its agent -------------------------------------------------------------------------------------


class Marked:
    """A project whose tickets start their agents: what a person does at the screen, and what the machine of the agent is asked to do."""

    def __init__(self, ticket: Ticket, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ticket, self.now, self.many = ticket, time.time(), 0
        self.asked, self.changes, self.lost = list[Any](), list[Any](), False
        self.question, self.world = "", desk.World("here", self.now)
        self.page: dict[str, Any] = {"summary": "The list", "description": "It takes ages.\n\n  I want it at once. ", "status": "todo", "status_category": "todo"}  # fmt: skip
        project = {"id": "p", "repos": ["r"], "base": "main", "server": False}
        offers = neighbours_list.World({"here": ("here", 0.0, self.now)}, offers={"here": {"projects": [project], "providers": ["a"], "memory": 99, "disk": 999, "links": []}})  # fmt: skip
        monkeypatch.setattr(colophon_tickets, "call", self.call)
        monkeypatch.setattr(desk, "world", partial(_says, self.world))
        monkeypatch.setattr(handed, "there", self.there)
        monkeypatch.setattr(ticket_starts.Starts, "repos", partial(_says, ["r"]))
        monkeypatch.setattr(ticket_starts.Starts, "offers", partial(_says, offers))
        monkeypatch.setattr(ticket_starts.Starts, "_model", partial(_says, {"instanceId": "a", "model": "m"}))  # fmt: skip
        monkeypatch.setattr(ticket_starts, "leads_of", partial(_says, None))

        def asked(*_: object) -> str | None:
            return self.question

        monkeypatch.setattr(ticket_starts, "_question", asked)

        def local(
            _config: object, payload: dict[str, Any], *_: object
        ) -> dict[str, Any]:
            call = {
                k: v for k, v in payload["tool_input"].items() if k != "environmentId"
            }
            return {"hookSpecificOutput": {"updatedInput": call}}

        monkeypatch.setattr("harness_core.places.decide", local)
        monkeypatch.setattr("harness_core.migration_view.away", partial(_says, None))
        ticket_writer.with_starts(paths.resolve(), lambda one: str(one.sets("GARDEN", {})))  # fmt: skip

    def call(self, args: list[str], *, stdin: str = "", **more: Any) -> Any:
        if args[:2] == ["whoami", "--json"]:
            return {"person": {"id": "me"}}
        if args[:2] == ["issue", "list"]:
            return []
        if "--set" in args:
            self.page["description"] = args[args.index("--set") + 1].removeprefix("description=")  # fmt: skip
        return {**self.ticket.call(args, stdin=stdin, **more), **self.page}

    def there(self, _: object, place: str, ask: Any) -> Any:
        self.asked.append(ask)
        if self.lost:
            raise handed.Unknown("handed_no_answer", "It doesn't answer.")
        return {"how": "begun"}

    def person(self, kind: str, via: str = "dashboard", *, to: str = "", text: str = "", who: str = "me") -> None:  # fmt: skip
        self.many += 1
        if to:
            self.page["status"] = to
        at = datetime.fromtimestamp(self.now, UTC).isoformat()
        issue = {"key": "GARDEN-7", "status": self.page["status"], "status_category": "todo"}  # fmt: skip
        self.page["comments"] = {
            "total": 1,
            "items": [{"body": text, "created_at": at}],
        }
        self.changes.append({"id": self.many, "at": at, "kind": kind, "via": via, "issue": issue, "project": "GARDEN", "changes": {"status": {"to": to}} if to else {}, "actor": {"person": {"id": who, "name": "Ada"}}})  # fmt: skip

    def runs(self, times: int = 3) -> str:
        """Some runs of the program. Returns what then stands on the ticket."""
        for _ in range(times):
            self.now += 150
            self.world.at = self.now
            pages = [{"changes": self.changes, "next": f"{self.many}"}] if self.changes else []  # fmt: skip
            self.changes = []
            ticket_writer.bring(paths.resolve(), self.now, pages=pages)
        return json.dumps(self.ticket.words)

    def begun(self) -> list[Any]:
        return [ask["new"] for ask in self.asked if ask["do"] == "ticket-thread"]

    def told(self) -> list[str]:
        """What its agent has been sent."""
        with migration_view.opened(kept_messages._store(paths.resolve().state)) as db:  # pyright: ignore[reportPrivateUsage]
            return [text for (text,) in db.execute("SELECT text FROM kept_out ORDER BY wrote")] if db else []  # fmt: skip


def test_a_ticket_that_a_person_marks_gets_one_agent_and_only_one(
    ticket: Ticket, monkeypatch: pytest.MonkeyPatch
) -> None:
    its = Marked(ticket, monkeypatch)
    theirs = its.page["description"].strip()
    # No program can mark it, whatever it calls itself.
    its.person("transitioned", "cli", to="for_agent")
    assert not its.runs().strip("{}") and not its.asked
    # One question comes first, and the answer goes on with it.
    its.question = "For the garden or for the shop?"
    its.person("transitioned", to="for_agent")
    assert its.question in its.runs() and not its.begun()
    its.question = ""
    its.person("commented", text="For the garden")
    # Nobody knows whether the first try has begun one. It is asked for the same one, as often as it takes.
    its.lost = True
    assert "asked again" in its.runs()
    its.lost = False
    assert "An agent works on it" in its.runs(4)
    [new] = {json.dumps(one, sort_keys=True) for one in its.begun()}
    assert len(its.begun()) > 1 and "For the garden" in new and "It takes ages." in new
    # Its order stands below the words of the person, and what is private isn't in it.
    thread = json.loads(new)["thread"]
    its.world.tickets["here"] = 0.0, {"orders": {thread: f"# At once\n{PRIVATE} waits. All are read."}}  # fmt: skip
    assert "waits for a yes" in its.runs()
    text = its.page["description"]
    assert text.startswith(f"{theirs}\n") and "## At once" in text and "All are read." in text  # fmt: skip
    assert PRIVATE not in text and not its.told()
    # A yes builds it, and what stops it is the person's word, in the same conversation all the time.
    its.person("commented", text="Yes, but not on Sundays")
    its.runs()
    assert len(its.told()) == 1
    its.person("commented", text="Stop, please")
    assert "Stopped since" in its.runs()
    assert its.asked[-1] == {"do": "ticket-thread-stop", "thread": thread, "why": 'GARDEN-7: Ada wrote "Stop, please"'}  # fmt: skip
    its.world.states["here", thread] = "interrupted"
    many = len(its.asked)
    its.person("transitioned", to="for_agent", who="somebody")
    assert "Stopped since" in its.runs() and len(its.told()) == 1
    its.person("transitioned", to="for_agent")
    its.runs()
    assert "Go on where you stopped" in its.told()[-1] and len(its.asked) == many


# ---- Known faults -------------------------------------------------------------------------------------------------------


def test_a_report_that_only_the_last_message_names_is_taken_once_and_names_no_private_folder(
    garden: Garden, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = garden.commit("Begin", SUM)
    page = tmp_path / "REPORT.md"
    order = fault("a cancelled order still counts in the total", base)
    clean = "\n## SAME DAY\n\nNone.\n\n### Verified clean, No. 7\n- `sum.py:1` keeps its name.\n"
    page.write_text(f"IS IT THAT: part\n\n{order}{clean}")
    last = older_read.Said(("here", "r"), garden.now + 1, "", f"It is all in {page}.", str(garden.on.root), thread="r")  # fmt: skip
    monkeypatch.setattr(older_read, "messages", partial(_says, ([last], {})))
    for minutes in (1, 2):
        older_take.look(garden.state, garden.world, garden.now + 60 * minutes)
        [word] = older.told(older.everywhere(garden.state)).values()

    def private(_: ticket_writer.Run, _mine: Mapping[str, Any], text: str) -> bool:
        return word.name in text and "/" not in text

    monkeypatch.setattr(ticket_writer.Run, "private", private)
    ticket_writer.bring(paths.resolve(), garden.now + 180, pages=[])
    assert len(garden.found.lines()) == 1 and "sum.py:3" in str(garden.found.all)
    assert f"{word.name}, " not in str(garden.found.all)
    [open_] = older.open_(garden.state, garden.world)
    assert open_.repo == word.repo, "whoever opens the file hears of it all the same"
    # Somebody passes the page on. The next reader has a name that may not go out.
    passed, other = (word._replace(by=f"{name}, {word.by.partition(', ')[2]}") for name in ("HELPER", word.name))  # fmt: skip
    older.says(garden.state, garden.now, [passed, other._replace(by=other.by[:-11])])
    ticket_writer.bring(paths.resolve(), garden.now + 360, pages=[])
    said = str(garden.found.all)
    assert "HELPER" not in said and "again a reader with a private name, " in said
    assert "left out here" not in said, said
    # Read once more it is due with a piece, in other words and without the folder. With another piece, or of something else, it is another one.
    one = older.Fault("1", "HIGH", "a cancelled order still counts in the total", "", "app/sum.py", 3, piece="EX-1")  # fmt: skip
    again = "EX-1 (0123456): the total still counts a cancelled order in it"
    assert older.same(one, one._replace(id="2", what=again, path="sum.py", piece=""))
    for more in ({"piece": "EX-2"}, {"path": "b/sum.py", "piece": ""}, {"what": "an order without rows ends the program", "piece": ""}):  # fmt: skip
        assert not older.same(one, one._replace(id="2", **more)), more


def test_what_a_person_says_of_a_fault_stays_and_a_lost_answer_makes_no_second_line(
    garden: Garden,
) -> None:
    base = garden.commit("Begin", SUM)
    what = "a cancelled order still counts in the total"
    # Called no fault in the look that opens its ticket, and found again by another reader days later.
    [id_] = garden.says(fault(what, base))
    garden.tells("a", older.Word(older.NO, garden.now, id_, what="It is meant so"))
    for minutes in (1, 2, 90):
        assert [done for _, done in garden.looks(minutes)] == [True]
    garden.says(fault(what, base), "b", 3 * 1440)
    assert [done for _, done in garden.looks(3 * 1440)] == [True]
    [ticket] = garden.found.all.values()
    [line] = [item for item in ticket["items"].values() if item["kind"] == "todo"]
    assert "This was no fault: It is meant so" in line["note"]
    # Another one is renamed, and Colophon's answer to what a reader adds to it gets lost.
    other = "an order without rows ends the program with an error"
    garden.says(fault(other, base), "a", 4 * 1440)
    garden.found.lost = True
    assert len(garden.looks(4 * 1440)) == 2
    [line] = [item for item in ticket["items"].values() if other in item["title"]]
    line["title"], ticket["version"] = "Empty orders", ticket["version"] + 1
    garden.says(fault(other, base, "CRITICAL"), "b", 5 * 1440)
    garden.found.lost = True
    for minutes in (5 * 1440, 5 * 1440 + 61, 5 * 1440 + 130):
        assert sorted(garden.looks(minutes))[0] == ("Empty orders", False)
    note = ticket["items"][line["id"]]["note"]
    assert len(garden.found.lines()) == 2 and "How grave: CRITICAL" in note, note


def test_only_one_machine_writes_also_when_one_sleeps_or_is_cut_off(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.here()
    state, now = paths.resolve().state, time.time()

    def writer(me: str, ago: dict[str, int], turns: dict[str, int] = {}, old: str = "", lists: str = "ab", unread: str = "") -> str | None:  # fmt: skip
        """Whom this one takes for the writer, if it heard the others so many minutes ago. None if it can't say it."""
        its: dict[str, Any] = {}
        for name in (me, *ago):
            turn = {} if name in old else {"turn": turns.get(name, 0)}
            its[name] = {"board": {"list": True, "had": {}, **turn} if name in lists else {}}  # fmt: skip
        monkeypatch.setattr(older, "everywhere", partial(_says, its.pop(me)))
        return older.turn(state, desk.World(me, now, older=its, listed={name: now - 60 * m for name, m in ago.items()}, unread={*unread}))[0]  # fmt: skip

    assert [writer(me, {name: 0 for name in "abc" if name != me}) for me in "abc"] == ["a"] * 3  # fmt: skip
    # The first one sleeps. Another takes over after a while, and goes on when the first is there again and still takes itself for the one.
    first, second = {"a": 1}, {"a": 1, "b": 2}
    assert writer("b", dict(a=14, c=0), first) == "a" == writer("c", dict(a=14, b=0), first)  # fmt: skip
    assert writer("b", dict(a=16, c=0), first) == "b"
    assert writer("c", dict(a=16, b=0), second) == "b"
    assert writer("a", dict(b=0, c=0), second) == "b" == writer("b", dict(a=0, c=0), second)  # fmt: skip
    # Cut off from all others it stops before another one begins, and one that hears nobody never begins.
    assert writer("a", dict(b=9, c=9), first) == "a"
    assert writer("a", dict(b=11, c=11), first) == ""
    assert writer("b", dict(a=16, c=16)) == ""
    assert writer("b", dict(a=11, c=0), first) == "a"
    # Where only one can, it goes on alone. The version before asks nobody, so nobody writes beside it.
    assert writer("a", dict(b=99, c=99), first, lists="a") == "a"
    assert writer("b", dict(a=0, c=0), second, old="a") == "a"
    # What it can't read or hasn't heard yet is no "nobody": it was set up just now, or the list of another one is damaged.
    assert writer("b", dict(a=0, c=0), dict(b=1), unread="a") is None
    assert writer("b", dict(a=16, c=0), dict(b=1), unread="a") == "b"
    monkeypatch.setattr("harness_core.machines.load", partial(_says, {"a": {}}))
    assert writer("b", {}) is None and writer("b", dict(c=0)) == "b"
    monkeypatch.setattr("harness_core.machines.load", partial(_says, {}))
    assert writer("b", {}) == "b", "a machine without others"
    monkeypatch.undo()
    one.here()
    monkeypatch.setattr(older, "has_list", partial(_says, True))
    # One that wakes up goes on with what it knew only if nobody has had a turn since. Else it begins anew, or leaves it to the other one.
    for ago, turn, asked, writes in ((16, 1, now, True), (16, 2, 0, True), (0, 2, now, False)):  # fmt: skip
        ticket_writer.keeps(state, {ticket_writer.FAULTS: {"turn": 1, "asked": now}}, now)  # fmt: skip
        there: dict[str, Any] = {"b": {"board": {"list": True, "had": {}, "turn": turn * (turn > 1)}}}  # fmt: skip
        world = desk.World("a", now, older=there, listed=dict(b=now - 60 * ago, c=now))
        assert ticket_writer.turn(state, world, now) is writes
        row = ticket_writer.kept(state)[ticket_writer.FAULTS]
        assert row == {"turn": (turn if turn == 1 else 3) * writes, "asked": asked}


def test_a_repair_is_live_only_once_it_runs_and_not_any_more_when_it_went_back(
    garden: Garden,
) -> None:
    (garden.on.root / ".harness.toml").write_text('[live]\nseen = "cat version"\n')
    base = garden.commit("Begin", SUM)
    [id_] = garden.says(fault("a cancelled order still counts in the total", base))
    garden.looks(1)
    fix = garden.commit(f"Leave out what is cancelled\n\nMends: {id_}", MENDED)
    [root] = older.repositories(garden.state).values()

    def stands(minutes: int) -> tuple[bool, bool, bool]:
        [(_, done)] = garden.looks(minutes)
        [ticket] = garden.found.all.values()
        ready = any("isn't live yet" in (item["note"] or "") for item in ticket["items"].values())  # fmt: skip
        return done, ready, bool((running.since(running.of(garden.state, root), fix) or (0,))[0])  # fmt: skip

    # It is on the main line, and nobody has seen anything run yet.
    assert stands(70) == (False, True, False)
    at = garden.now
    garden.ran((base, base, live.LIVE, at))
    assert stands(140) == (False, True, False)
    # The one that was looked at ahead keeps its place in the list, before the one that went live earlier.
    garden.ran((base, fix, live.LIVE, at + 60), (base, base, live.LIVE, at))
    assert stands(210) == (True, False, True)
    assert running.since(running.of(garden.state, root), fix) == (at + 60, fix)
    garden.ran((base, base, live.LIVE, at), (base, fix, live.BACK, at + 60))
    assert stands(280) == (False, True, False)
    garden.ran((base, base, live.LIVE, at), (base, fix, live.LIVE, at + 90))
    assert stands(350) == (True, False, True)
    # Taken back by hand, with a short number, and what was said of it before doesn't hold. The second time it comes and goes with a merge.
    out = garden.commit(f"Take it out\n\nThis reverts commit {fix[:9]}.", SUM)
    garden.ran((base, fix, live.LIVE, at + 90), (fix, out, live.LIVE, at + 120))
    assert running.since(running.of(garden.state, root), fix, (at + 90, fix[:9])) == (0.0, "")  # fmt: skip
    assert stands(360) == (False, False, False)
    fix = garden.commit(f"Leave it out again\n\nMends: {id_}", MENDED, main=False)
    tree = garden.on.git("rev-parse", "HEAD^{tree}")
    merge = garden.on.git("commit-tree", tree, "-p", out, "-p", fix, "-m", "Bring it")
    garden.on.git("reset", "-q", "--hard", merge)
    garden.on.git("update-ref", "refs/remotes/origin/main", merge)
    garden.ran((base, out, live.LIVE, at + 120), (out, merge, live.LIVE, at + 150))
    assert stands(370) == (True, False, True)
    last = garden.commit(f"Take that out\n\nThis reverts commit {merge}, a merge, to go on.", SUM)  # fmt: skip
    garden.ran((base, merge, live.LIVE, at + 150), (merge, last, live.LIVE, at + 180))
    assert stands(380) == (False, False, False)
    # Gone in a version that isn't here yet: nobody can say that it runs.
    [other] = garden.says(fault("an order without rows ends the program", base), "a", 400)  # fmt: skip
    garden.looks(400)
    garden.tells("b", older.Word(older.GONE, at, other, base="f" * 40, repo=[*older.repositories(garden.state)][0], by="B"))  # fmt: skip
    assert sorted(done for _, done in garden.looks(410)) == [False, False]


def test_only_whoever_can_see_it_says_what_runs(garden: Garden) -> None:
    piece, both, base = garden.together()
    lives, now = partial(garden.lives, piece), garden.now
    known = {"live": [now, both[:9]]}
    assert lives("", known) and lives(desk.LIVE, {}) and lives("", {})
    assert [done for _, done in garden.looks(70)] == [True]
    out = garden.commit(f"Not yet\n\nThis reverts commit {both}.", SUM)
    assert not any((lives("", known), lives(desk.LIVE, known), lives(desk.LIVE, {})))
    assert [done for _, done in garden.looks(140)] == [False]
    # Where the project says how to see what runs, a machine that brings nothing out leaves it to the others.
    (garden.on.root / ".harness.toml").write_text('[live]\nseen = "cat version"\n')
    assert lives(desk.LIVE, {}) and not lives(desk.LANDED, known) and not lives("", {})
    # So does one that has brought something out before, since another machine does it: whoever has looked later is right.
    for versions, at, before, says in (("", 0, desk.LIVE, []), ("", 0, "", []), ([both], 9, "", [desk.LIVE]), ([both, out], 9, desk.LIVE, [desk.BACK]), ([base], -99, desk.LIVE, [])):  # fmt: skip
        garden.lives(both, before, {})
        garden.ran(*((base, one, live.LIVE, now + at + n) for n, one in enumerate(versions)))  # fmt: skip
        with patch.object(desk, "_set") as noted:
            desk.went_live(garden.state, garden.about, {}, now)
        assert [row[3] for row in noted.call_args[0][1]] == says
    assert lives(desk.LIVE, known) and not lives(desk.LANDED, known)


def test_a_known_fault_is_one_line_and_gets_its_tick_only_when_its_repair_is_live(
    garden: Garden,
) -> None:
    one, found, looks = garden.on, garden.found, garden.looks
    base = garden.commit("Begin", SUM)
    # Two readers report it in the same minute, on two machines, and Colophon doesn't answer.
    for machine, what in (("a", "a cancelled order still counts in the total"), ("b", "the total still counts an order that was cancelled")):  # fmt: skip
        garden.says(fault(what, base), machine)
    found.away = True
    assert not looks(1)
    found.away = False
    [(title, done)] = looks(20)
    assert "HIGH" in title and not done and "Also numbered: " in str(found.all)
    # Nothing new, nothing written, also after its own store is lost.
    writes = found.writes
    looks(30)
    ticket_writer.store(garden.state).unlink()
    assert len(looks(40)) == 1 and found.writes == writes
    # A repair on a branch ticks nothing. Once it is live it does, and then nothing more is written.
    [id_] = older.open_(garden.state, garden.world)
    fix = garden.commit(f"Leave out what is cancelled\n\nMends: {id_.id}", MENDED, main=False)  # fmt: skip
    assert [done for _, done in looks(50)] == [False]
    one.git("update-ref", "refs/remotes/origin/main", fix)
    assert [done for _, done in looks(120)] == [True]
    writes = found.writes
    assert len(looks(130)) == 1 and found.writes == writes


def test_what_nobody_can_take_says_whose_it_is_and_comes_only_from_a_reader(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.here()
    state, now = paths.resolve().state, time.time()
    here = str(threads.machine())
    world = desk.World(here, now)
    world.titles[here, "r"] = ("OUTSIDE READER 7 · the total", 0)
    monkeypatch.setattr(desk, "world", partial(_says, world))
    monkeypatch.setattr(neighbours, "begin", partial(_says, None))
    row = "7 READY yes ede76be90f47"
    texts = [
        older_read.Said((here, who), now, "", text, str(one.root), thread=who)
        for who, text in (("r", f"IS IT THAT: yes\n\n{row}"), ("w", f"The page is written.\n{row}"))
    ]  # fmt: skip
    monkeypatch.setattr(older_read, "messages", partial(_says, (texts, {})))
    for _ in range(2):
        older_take.look(state, world, now)
    with desk.writing(state) as db:
        [(lead, text)] = db.execute("SELECT lead, text FROM desk_asks WHERE over = 0")
    assert lead == f"part\t{one.git('rev-list', '--max-parents=0', 'HEAD')}"
    assert "“OUTSIDE READER 7” has ended" in text
    assert f"answer of {older_take.clock(now)}: Line 3 " in text and row in text
