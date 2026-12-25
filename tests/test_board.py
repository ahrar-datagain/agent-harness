"""The board for people, and its page. The threads, the pieces, the checks and the service are invented."""

import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest
from tests.test_desk import Desk, launched
from tests.test_desk import later as later
from tests.test_neighbours import Machine
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_readings import HIGH, Writer, verdict
from tests.test_readings import lead as lead
from tests.test_readings import named as named
from tests.test_readings import writer as writer
from tests.test_waiting import ME, Queue
from tests.test_waiting import queue as queue
from tests.test_walks import KEY, PROGRAM, Colophon, keep

import harness_cli
from harness_core import (
    board,
    board_page,
    board_send,
    board_timer,
    calm_git,
    desk,
    neighbours_list,
    paths,
    threads,
    walks,
)
from harness_core.desk import No
from harness_core.errors import HarnessError
from harness_core.walk_folder import Stop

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


def _board(now: float, pieces: list[board.Piece]) -> board.Board:
    return board.Board(now, pieces, [], 0, 0, [], 0, [], [], [], [], [], True, {})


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


def test_ready_without_a_reader_waits_and_one_that_nobody_has_to_read_goes_on(
    lead: Desk, writer: Writer, shown: Board
) -> None:
    described(writer).commits()
    writer.run("say", "It is done", "--ready")
    assert shown.far() == {"Orders": board.WAITS}
    lead.run("plan", "--unit", "ORDERS", "--nobody")
    assert shown.far() == {"Orders": board.READ}


@pytest.mark.parametrize(("unit", "name"), [("THE BOARD", "The board"), ("orders", "Orders"), ("Fix for T3", "Fix for T3"), ("T3 AND US", "T3 and us"), ("iOS app", "iOS app")])  # fmt: skip
def test_a_unit_gets_a_name_as_people_write_it(unit: str, name: str) -> None:
    assert board.nice(unit) == name


def test_what_nobody_has_described_is_only_counted(
    writer: Writer, shown: Board
) -> None:
    writer.run("say", "The query is rewritten")
    found = shown.look()
    assert (found.pieces, found.more, found.bare) == ([], 1, ["ORDERS"])
    described(writer)
    found = shown.look()
    assert [one.name for one in found.pieces] == ["Orders"] and not found.more


def test_the_list_of_a_person_gives_the_name_and_the_desk_the_newer_words(
    writer: Writer, shown: Board
) -> None:
    names = shown.on.home / "pieces.toml"
    names.write_text('[[piece]]\nunit = ["ORDERS", "orders-part"]\nname = "The list of orders"\nsays = "It opens"\n')  # fmt: skip
    shown.set(pieces=str(names))
    shown.on.look()
    # The thread is at work and has said nothing yet. Nobody claims to know how far it is.
    found = shown.look()
    assert (found.pieces, found.working, found.more) == ([], ["The list of orders"], 0)
    writer.run("say", "The query is rewritten")
    described(writer)
    [one] = shown.look().pieces
    assert (one.name, one.says) == ("The list of orders", SAYS)
    assert not shown.look().working


def test_a_piece_that_only_stands_in_a_version_is_there_under_its_name(
    shown: Board,
) -> None:
    names = shown.on.home / "pieces.toml"
    names.write_text('[[piece]]\nunit = "orders-part"\nname = "The list of orders"\nsays = "It opens"\n')  # fmt: skip
    shown.set(pieces=str(names))
    commit = shown.on.git("rev-parse", "HEAD")
    shown.check("next-1", "a" * 40, f"orders-part = {'b' * 12}", f"tidy-up = {'c' * 12}")  # fmt: skip
    found = shown.look()
    assert [(one.name, one.state) for one in found.pieces] == [("The list of orders", board.CHECK)]  # fmt: skip
    assert found.bare == ["tidy-up"]
    # The next version has the same piece with another commit. It is one piece, and the newest counts.
    shown.check("next-2", commit, f"orders-part = {commit[:12]}", says="GREEN")
    assert shown.far() == {"The list of orders": board.OUT}


def test_who_has_stopped_is_only_said_if_the_machine_knows_it(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "The query is rewritten")
    shown.on.look()
    assert shown.far() == {"Orders": board.BUILT}
    shown.on.sql("DELETE FROM orchestration_v2_projection_threads WHERE thread_id = 'mcp:gamma'")  # fmt: skip
    shown.on.look()
    assert shown.far() == {"Orders": board.RESTS}


def test_what_the_lead_has_dealt_with_goes_when_nobody_goes_on(
    lead: Desk, writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "Not needed any more")
    lead.run("take", "ORDERS")
    shown.on.look()
    assert shown.far() == {"Orders": board.BUILT}
    shown.on.sql("DELETE FROM orchestration_v2_projection_threads WHERE thread_id = 'mcp:gamma'")  # fmt: skip
    shown.on.look()
    found = shown.look()
    assert not found.pieces and not found.more


def test_the_board_follows_whoever_leads_now(writer: Writer, shown: Board) -> None:
    described(writer).run("say", "The query is rewritten")
    heir = Desk(shown.on, "beta", shown.cap)
    heir.run("take-over", "mcp:alpha")
    assert shown.far() == {"Orders": board.BUILT}
    shown.set(lead="mcp:beta")
    assert shown.far() == {"Orders": board.BUILT}
    shown.set(lead="mcp:delta")
    assert shown.far() == {}


# ---- The list of each version -------------------------------------------------------------------------------------------


def test_words_of_another_project_never_stand_for_a_piece_of_the_same_name(
    writer: Writer, shown: Board
) -> None:
    writer.run("say", "The query is rewritten")
    launched(shown.on, "far", "ORDERS · of somebody else", "mcp:delta")
    far = Desk(shown.on, "far", shown.cap)
    far.say("--people", "Words from another project")
    found = shown.look()
    assert not found.pieces and found.bare == ["ORDERS"]
    # A second thread that goes on with the same unit for the same lead needs no words of its own.
    described(writer)
    launched(shown.on, "next", "ORDERS · goes on", "mcp:alpha")
    Desk(shown.on, "next", shown.cap).say("I take it from here")
    assert [one.says for one in shown.look().pieces] == [SAYS]


def test_a_line_of_the_list_that_nobody_understands_is_said_and_never_guessed() -> None:
    own, inside, last = "a" * 12, "b" * 40, "c" * 12
    text = f"# made by hand\ncommit {'d' * 40}\n\nmoved = {own} > {inside} {last}\nas it was = {own}\n"  # fmt: skip
    commit, rows, odd = board.pieces_of(text)
    assert (commit, odd) == ("d" * 40, 0)
    assert rows == [["moved", own, last], ["as it was", own, own]]
    for bad in ("no equals", f"= {own}", "short = abc", f"empty = {own} >", f"x = {own} > HEAD", "commit abc"):  # fmt: skip
        assert board.pieces_of(f"commit {'d' * 40}\n{bad}\n")[1:] == ([], 1)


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


def test_a_piece_whose_check_had_no_result_waits_for_the_next_one(
    named: Writer, shown: Board
) -> None:
    tip = described(named).commits()
    named.is_read(tip, "GO")
    named.hears()
    at = shown.check("next-1", "a" * 40, f"orders = {tip[:12]}")
    shown.says(at, "NO RESULT: the PC does not answer\n", ago=120)
    assert shown.far() == {"Orders": board.READ}


def test_git_knows_what_a_newer_version_has_from_the_one_before(shown: Board) -> None:
    """The first check was ended, because the second has all of it. Its list names only what is new."""
    names = shown.on.home / "pieces.toml"
    names.write_text('[[piece]]\nunit = "gate"\nname = "The gate"\nsays = "It opens"\n')
    shown.set(pieces=str(names))
    git, commits = shown.on.git, list[str]()
    git("switch", "-q", "-c", "next")
    for n in range(2):
        (shown.on.root / "app.py").write_text(f"N = {n}\n")
        git("commit", "-qam", f"part {n}")
        commits.append(git("rev-parse", "HEAD"))
    git("switch", "-q", "main")
    at = shown.check("next-1", commits[0], f"gate = {'a' * 12} > {commits[0][:12]}")
    shown.says(at, "NO RESULT: next-2 has all of it\n", ago=120)
    assert shown.far() == {"The gate": board.READ}
    shown.check("next-2", commits[1], f"other = {'b' * 12} > {commits[1][:12]}")
    assert shown.far() == {"The gate": board.CHECK}
    # A machine that doesn't have this commit goes by the list.
    shown.check("next-2", "d" * 40, f"other = {'b' * 12} > {commits[1][:12]}")
    assert shown.far() == {"The gate": board.READ}


def test_what_has_passed_stays_so_while_a_newer_version_is_checked(
    shown: Board,
) -> None:
    names = shown.on.home / "pieces.toml"
    names.write_text('no_piece = ["Joins two"]\n[[piece]]\nunit = "gate"\nname = "The gate"\nsays = "It opens"\n')  # fmt: skip
    shown.set(pieces=str(names))
    git, commits = shown.on.git, list[str]()
    git("switch", "-q", "-c", "next")
    for n in range(2):
        (shown.on.root / "app.py").write_text(f"N = {n}\n")
        git("commit", "-qam", f"part {n}")
        commits.append(git("rev-parse", "HEAD"))
    git("switch", "-q", "main")
    shown.check("next-1", commits[0], f"gate = {commits[0][:12]}", says="GREEN")
    newer = f"joins two = {commits[1][:12]}"
    for says in ("", "RED"):
        shown.check("next-2", commits[1], newer, says=says)
        found = shown.look()
        assert [(one.name, one.state, one.tests) for one in found.pieces] == [("The gate", board.GREEN, 9)]  # fmt: skip
        # A commit that only joins two others is nothing that anybody has to describe.
        assert (found.more, found.bare) == (0, [])


def test_an_open_thread_alone_is_no_proof_that_somebody_builds(
    writer: Writer, shown: Board
) -> None:
    names = shown.on.home / "pieces.toml"
    names.write_text('[[piece]]\nunit = "ORDERS"\nname = "The orders"\nsays = "They open"\n')  # fmt: skip
    shown.set(pieces=str(names))
    for state, ago, there in (("running", 0, 1), ("completed", 3600, 1), ("completed", 30 * 3600, 0)):  # fmt: skip
        shown.on.runs("gamma", state, ago)
        shown.on.look()
        found = shown.look()
        assert (len(found.working), found.pieces) == (there, []), (state, ago)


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
    piece.run("say", "Done", "--ready")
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
    piece.run("say", "The second part", "--ready")
    rows = [(one.state, one.says) for one in shown.look().pieces]
    assert rows == [(board.OUT, SAYS), (board.WAITS, "Orders of last year open as well")]  # fmt: skip


def test_the_next_part_of_a_piece_never_repeats_what_stands_under_out(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    piece = described(writer)
    tip = piece.commits()
    piece.run("say", "Done", "--ready")
    goes_out(shown, tip)
    shown.run("publish")
    later(600)
    # The commit is handed in, so it is on its way. What is new in it, nobody has said.
    second = piece.commits()
    piece.run("say", "The second part", "--ready")
    shown.check("next-2", second, f"orders = {second[:12]}", says="GREEN")
    found = shown.look()
    assert [(one.state, one.says) for one in found.pieces] == [(board.OUT, SAYS), (board.GREEN, "")]  # fmt: skip
    assert (found.more, found.again) == (0, ["ORDERS"])
    assert "nobody has said what is new in the next part: ORDERS" in shown.run()
    shown.run("publish")
    assert shown.page().count(SAYS) == 1 and shown.page().count("<b>Orders</b>") == 2
    shown.on.look()
    later(200)
    assert "or what went out before" in piece.run("say", "Still the second part", "--ready")  # fmt: skip
    # A day later nothing stands under "Out" any more, and the sentence is of use again.
    later(86_400)
    assert [(one.state, one.says) for one in shown.look().pieces] == [(board.GREEN, SAYS)]  # fmt: skip


def test_a_new_part_in_the_list_of_names_has_words_of_its_own(shown: Board) -> None:
    names = shown.on.home / "pieces.toml"
    row = '[[piece]]\nunit = "{}"\nname = "The guard"\nsays = "{}"\n'
    names.write_text(row.format("guard", "It looks") + row.format("guard-new", "It asks as well"))  # fmt: skip
    shown.set(pieces=str(names))
    commit = shown.on.git("rev-parse", "HEAD")
    shown.check("next-1", commit, f"guard = {commit[:12]}", says="GREEN")
    shown.check("next-2", "a" * 40, f"guard-new = {'b' * 12}")
    rows = [(one.name, one.state, one.says) for one in shown.look().pieces]
    assert rows == [("The guard", board.OUT, "It looks"), ("The guard", board.CHECK, "It asks as well")]  # fmt: skip
    # Of two parts on their way, the one that has passed is what people get next.
    shown.check("next-2", "a" * 40, f"guard-new = {'b' * 12}", says="GREEN")
    shown.check("next-3", "c" * 40, f"guard = {'d' * 12}")
    assert [one.state for one in shown.look().pieces] == [board.OUT, board.GREEN]


@pytest.mark.parametrize(("many", "folded"), [(6, 0), (7, 1), (18, 12)])
def test_the_newest_six_stand_there_and_the_rest_is_folded_up(
    shown: Board, many: int, folded: int
) -> None:
    now = time.time()
    pieces = [board.Piece("", f"Piece {n:02}", SAYS, board.OUT, now - n) for n in range(many)]  # fmt: skip
    pieces.append(board.Piece("", "Next", SAYS, board.GREEN, now))
    found = _board(now, pieces)
    page = board_page.draw(_chosen(shown), found)
    before, _, rest = page.partition("<details>")
    inside, _, after = rest.partition("</details>")
    assert before.count("<li><b>Piece") == min(many, 6) and inside.count("<li><b>Piece") == folded  # fmt: skip
    assert bool(folded) == (f"<summary>{folded} more in the last 24 hours</summary>" in inside)  # fmt: skip
    assert "<b>Next</b>" in (after if folded else before) and f"<b>{many}</b>Out" in page  # fmt: skip


def test_two_names_of_one_piece_are_one_and_the_newest_version_counts(
    shown: Board,
) -> None:
    names = shown.on.home / "pieces.toml"
    names.write_text('[[piece]]\nunit = ["guard", "guard-2"]\nname = "The guard"\nsays = "It looks"\n')  # fmt: skip
    shown.set(pieces=str(names))
    git, tips = shown.on.git, list[str]()
    for n in range(3):
        (shown.on.root / "app.py").write_text(f"N = {n}\n")
        git("commit", "-qam", f"part {n}")
        tips.append(git("rev-parse", "HEAD"))
    git("branch", "next")
    git("reset", "-q", "--hard", tips[1])
    shown.check("next-1", tips[0], f"guard = {tips[0][:12]}", says="GREEN")
    shown.check("next-2", tips[1], f"guard-2 = {tips[1][:12]}", says="GREEN")
    shown.check("next-3", tips[2], f"guard = {tips[2][:12]}")
    assert [one.state for one in shown.look().pieces] == [board.OUT, board.CHECK]
    # A red one that was repaired since is no longer on its way.
    shown.check("next-0", "a" * 40, f"guard-2 = {'b' * 12}", says="RED")
    old = time.time() - 3600
    os.utime(shown.checks / "next-0" / "verdict.txt", times=(old, old))
    assert [one.state for one in shown.look().pieces] == [board.OUT, board.CHECK]


def test_the_lead_reads_first_what_they_have_and_what_comes_next(shown: Board) -> None:
    now = time.time()
    pieces = [
        *(board.Piece("", "Alpha", SAYS, board.GREEN, now, tests=19681) for _ in "ab"),
        board.Piece("", "Beta", SAYS, board.BACK, now, 1, 3),
    ]
    empty = _board(now, pieces)
    page = board_page.draw(_chosen(shown), empty)
    assert page.count("19,681 tests passed, goes out soon.") == 1
    assert "1 came back" in page and 'href="#hb-back"' in page and 'id="hb-back"' in page  # fmt: skip
    page = board_page.draw(_chosen(shown), empty._replace(held=now + 3600))
    assert re.search(r"19,681 tests passed, goes out after <time[^>]*>[\d: \w]+</time>\.", page)  # fmt: skip
    two = [pieces[0], pieces[1]._replace(tests=0)]
    page = board_page.draw(_chosen(shown), empty._replace(pieces=two))
    assert page.count("goes out soon</span>") == 2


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


def test_the_commit_says_that_a_piece_has_another_name_in_the_versions(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    """Whoever puts versions together calls the pieces as they like. Nobody has to write both names down anywhere."""
    piece = described(writer)
    tip = piece.commits()
    piece.run("say", "Done", "--ready")
    shown.check("next-1", tip, f"list-at-once = {tip[:12]}")
    # Its line no longer has the commit, and nobody has looked in between.
    piece.run("say", "It waits for its version")
    [found] = shown.look().pieces
    assert (found.name, found.says, found.state) == ("Orders", SAYS, board.CHECK)
    goes_out(shown, tip, "list-at-once")
    shown.run("publish")
    later(600)
    piece.run("say", "I tidy up")
    found = shown.look()
    assert [(one.name, one.state) for one in found.pieces] == [("Orders", board.OUT)]
    # A second part under the same name, that somebody else has repaired for them. It is the same piece.
    git = shown.on.git
    git("commit", "-q", "--allow-empty", "-m", "repaired")
    shown.check("next-2", git("rev-parse", "HEAD"), f"list-at-once = {'e' * 12}")
    git("reset", "-q", "--hard", "HEAD~1")
    assert [(one.name, one.state) for one in shown.look().pieces] == [("Orders", board.OUT), ("Orders", board.CHECK)]  # fmt: skip


def test_what_a_person_calls_a_piece_holds_for_both_of_its_names(
    writer: Writer, shown: Board
) -> None:
    names = shown.on.home / "pieces.toml"
    row = '[[piece]]\nunit = "{}"\nname = "{}"\nsays = "It opens"\n'
    names.write_text(row.format("list-at-once", "The list of orders"))
    shown.set(pieces=str(names))
    tip = writer.commits()
    writer.run("say", "Done", "--ready")
    shown.check("next-1", tip, f"list-at-once = {tip[:12]}")
    assert shown.far() == {"The list of orders": board.CHECK}
    # Only a word now. It is about the same piece, so the board has no second one.
    writer.run("say", "It waits")
    assert shown.far() == {"The list of orders": board.CHECK} and not shown.look().bare
    # Two pieces of one unit. Then a word about the unit is a word about neither of them.
    second = writer.commits()
    writer.run("say", "Done as well", "--ready")
    writer.run("say", "Both wait")
    names.write_text(names.read_text() + row.format("gate", "The gate"))
    shown.check("next-1", "a" * 40, f"list-at-once = {tip[:12]}", f"gate = {second[:12]}")  # fmt: skip
    assert "The gate" in shown.far() and shown.look().bare == ["ORDERS"]


def test_a_name_that_two_units_have_in_the_versions_says_nothing(
    writer: Writer, shown: Board
) -> None:
    tip = described(writer).commits()
    writer.run("say", "Done", "--ready")
    launched(shown.on, "other", "SECOND · part", "mcp:alpha")
    other = Desk(shown.on, "other", shown.cap)
    other.say("Done", "--ready")
    head = shown.on.git("rev-parse", "HEAD")
    shown.check("next-1", "a" * 40, f"repairs = {tip[:12]}")
    shown.check("next-2", "b" * 40, f"repairs = {head[:12]} > {'c' * 12}")
    shown.check("next-3", "d" * 40, f"repairs = {'e' * 12}")
    assert shown.far() == {"Orders": board.CHECK} and "repairs" in shown.look().bare


def test_words_that_come_after_it_went_out_are_never_about_what_is_out(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    tip = writer.commits()
    writer.run("say", "Done", "--ready")
    shown.run("publish")
    goes_out(shown, tip)
    shown.run("publish")
    later(600)
    writer.run("say", "--people", "A second part, and nobody has built it yet")
    found = shown.look()
    assert (found.pieces, found.bare) == ([], ["ORDERS"])
    # It would do no good, so nobody is asked for one.
    assert not found.asks
    writer.run("say", "I begin with the second part")
    assert [(one.state, one.says) for one in shown.look().pieces] == [(board.BUILT, "A second part, and nobody has built it yet")]  # fmt: skip


def test_the_moment_of_the_installation_counts_and_not_that_of_the_look(
    writer: Writer,
    shown: Board,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,  # fmt: skip
) -> None:
    git, when = shown.on.git, [time.time()]

    def installed(chosen: board.Settings, _: paths.HarnessPaths) -> Any:
        return git("rev-parse", "HEAD"), when[0], chosen.repo

    monkeypatch.setattr(board, "_installed", installed)
    shown.check("next-0", (head := git("rev-parse", "HEAD")), f"wall = {head[:12]}", says="GREEN")  # fmt: skip
    shown.run("publish")
    tip = writer.commits()
    writer.run("say", "Done", "--ready")
    later(600)
    # Two versions between two looks, and what somebody says before the second look is about the next part.
    goes_out(shown, tip)
    git("commit", "-q", "--allow-empty", "-m", "one more")
    newest = git("rev-parse", "HEAD")
    shown.check("next-2", newest, f"gate = {newest[:12]}", says="GREEN")
    when[0] = time.time()
    later(300)
    writer.run("say", "--people", "A second part, and nobody has built it yet")
    found = shown.look()
    assert not found.pieces and "ORDERS" in found.bare


def test_two_pieces_in_one_commit_keep_words_of_their_own(
    writer: Writer, shown: Board
) -> None:
    tip = described(writer).commits()
    writer.run("say", "Done", "--ready")
    writer.run("say", "Done", "--ready", "--unit", "THE GATE")
    writer.run("say", "--people", "It opens by itself", "--unit", "THE GATE")
    goes_out(shown, tip)
    for _ in range(2):
        shown.run("publish")
        rows = {one.name: one.says for one in shown.look().pieces}
        assert rows == {"Orders": SAYS, "The gate": "It opens by itself"}


def test_whoever_replaces_a_sentence_for_what_was_handed_in_hears_of_it(
    writer: Writer, shown: Board
) -> None:
    assert board.OTHER not in writer.run("say", "--people", "First words")
    assert board.OTHER not in writer.run("say", "--people", SAYS)
    writer.commits()
    writer.run("say", "Done", "--ready")
    assert board.OTHER not in writer.run("say", "--people", SAYS)
    assert board.OTHER in writer.run("say", "--people", "The second part")
    new = writer.run("say", "--people", "The second part", "--unit", "ORDERS 2")
    assert board.OTHER not in new


@pytest.mark.parametrize("known", [True, False])
def test_a_check_that_ends_later_says_nothing_of_what_was_repaired_since(
    named: Writer, shown: Board, later: Callable[[float], None], known: bool
) -> None:
    piece = described(named)
    first = piece.commits()
    if known:
        piece.ready()
    at = shown.check("next-1", "a" * 40, f"orders = {first[:12]}")
    later(60)
    piece.is_read(piece.commits(), "GO")
    piece.hears()
    assert shown.far() == {"Orders": board.READ}
    later(600)
    # The whole check goes on after its first red test, and writes its verdict at the end.
    shown.says(at, f"RED next-1 {'a' * 12} after 25 min\n")
    assert shown.far() == {"Orders": board.READ}
    if known:
        # Somebody has put the old commit into one more version, after the new one was handed in.
        shown.check("next-2", "c" * 40, f"orders = {first[:12]}", says="RED")
        assert shown.far() == {"Orders": board.READ}
    # What has passed goes out next all the same, whatever comes after it.
    shown.says(at, f"GREEN next-1 {'a' * 12} after 25 min\n")
    assert shown.far() == {"Orders": board.GREEN}


def test_a_version_that_was_left_out_is_not_what_people_get_next(shown: Board) -> None:
    names = shown.on.home / "pieces.toml"
    row = '[[piece]]\nunit = "{}"\nname = "{}"\nsays = "It opens"\n'
    names.write_text(row.format("gate", "The gate") + row.format("wall", "The wall"))
    shown.set(pieces=str(names))
    commit = shown.on.git("rev-parse", "HEAD")
    shown.check("next-1", "a" * 40, f"gate = {'b' * 12}", says="GREEN")
    assert shown.far() == {"The gate": board.GREEN}
    shown.check("next-2", commit, f"wall = {commit[:12]}", says="GREEN")
    assert shown.far() == {"The wall": board.OUT, "The gate": board.READ}


def test_many_old_checks_push_out_nothing_that_counts(
    shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = f"gate = {'b' * 12}"
    shown.check("next-1", "a" * 40, row)
    monkeypatch.setattr(board, "MOST", 2)
    monkeypatch.setattr(board, "LIVE", 1)
    # Newer folders without a list are none.
    for n in range(3):
        (shown.checks / f"other-{n}").mkdir()
    assert [one["name"] for one in board.checks(shown.checks, time.time())] == ["next-1"]  # fmt: skip
    # What is out already is no longer asked for what is in it.
    commit = shown.on.git("rev-parse", "HEAD")
    shown.check("next-2", commit, f"wall = {commit[:12]}", says="GREEN")
    names = shown.on.home / "pieces.toml"
    names.write_text('[[piece]]\nunit = "gate"\nname = "The gate"\nsays = "It opens"\n')  # fmt: skip
    shown.set(pieces=str(names))
    assert shown.far() == {"The gate": board.CHECK}


# ---- A check that begins or ends while somebody looks -------------------------------------------------------------------


def test_a_check_that_moves_while_it_is_read_breaks_nothing(
    shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = f"x = {'b' * 12}"
    first = shown.check("next-1", "a" * 40, row)
    shown.check("next-2", "a" * 40, row, says="GREEN")
    text, scan = board._text, os.scandir  # pyright: ignore[reportPrivateUsage]
    gone = shown.checks / ".look-abc"
    does: list[Callable[[], object]] = []

    def reads(at: Path) -> str:
        said = text(at)
        if at == first / "verdict.txt" and does:
            does.pop()()
        return said

    class Scan:
        """What was there when somebody began to look. One of them is gone right after."""

        def __init__(self, at: Path) -> None:
            gone.mkdir(exist_ok=True)
            with scan(at) as there:
                self.found = [*there]
            gone.rmdir()

        def __enter__(self) -> list[Any]:
            return self.found

        def __exit__(self, *_: object) -> None: ...

    monkeypatch.setattr(board, "_text", reads)
    monkeypatch.setattr(os, "scandir", Scan)

    def states() -> dict[str, str]:
        said = board.everywhere(shown.on.config, time.time())
        assert not said["wrong"] and not said["unread"]
        return {one["name"]: one["state"] for one in said["checks"]}

    # Its verdict comes, or the folder goes, right after somebody has looked for a verdict.
    ends = first / ".verdict"
    ends.write_text(f"GREEN next-1 {'a' * 12} after 9 min\n")
    does.append(lambda: ends.rename(first / "verdict.txt"))
    assert states() == {"next-1": board.CHECK, "next-2": board.GREEN}
    assert states() == {"next-1": board.GREEN, "next-2": board.GREEN}
    does.append(lambda: shutil.rmtree(first))
    assert states() == {"next-2": board.GREEN}


# ---- Other machines -----------------------------------------------------------------------------------------------------


def test_a_writer_and_a_check_on_another_machine_are_on_the_same_board(
    shown: Board,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,  # fmt: skip
) -> None:
    two = another("two")
    two.thread("gamma")
    launched(two, "delta", "ORDERS · the list", "mcp:alpha", shown.on.id)
    shown.on.look()
    two.look()
    shown.on.meets(two)
    far = Desk(two, "delta", capsys)
    # Over there the writer hears that people see this piece only as a number.
    said = far.say("The query is rewritten")
    assert "harness desk say --people" in said
    far.say("--people", SAYS)
    assert "harness desk say --people" not in far.say("It holds")
    checks = two.home / "checks" / "next-1"
    checks.mkdir(parents=True)
    (checks / "pieces.txt").write_text(f"commit {'a' * 40}\nparts = {'b' * 12}\n")
    settings = two.config.config / "board.toml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(f'checks = "{checks.parent}"\n')
    two.look()
    shown.on.meets(two)
    found = shown.look()
    assert [(one.name, one.state) for one in found.pieces] == [("Orders", board.BUILT)]
    assert found.bare == ["parts"]


def test_what_a_machine_says_in_another_form_takes_nothing_from_the_rest() -> None:
    good: dict[str, Any] = {"name": "next-1", "commit": "a" * 40, "state": "check", "at": 5, "odd": 0, "tests": 3, "pieces": [["x", "b" * 12, "c" * 12], ["y", "no", "z"], 7]}  # fmt: skip
    good["began"] = 4
    said: dict[str, Any] = {
        "said": [
            {"thread": "mcp:x", "unit": "A", "text": 'one\n"two"', "at": 1},
            {"thread": "a b", "unit": "A", "text": "", "at": 1},
            5,
        ],  # fmt: skip
        "checks": [good, {**good, "commit": "; rm"}, {**good, "state": "fine"}, {}],
        "shows": [["m\tmcp:l", ["A", "B"], ["C"], 7], ["m\tno id;", [], [], 7]],
        "handed": [
            {"thread": "mcp:x", "unit": "A", "tip": "b" * 12, "at": 1},
            {"thread": "mcp:x", "unit": "A", "tip": "HEAD", "at": 1},
        ],
        **{"wrong": "", "unread": "two\nlines"},
        "newer": [1],
    }
    found = neighbours_list._board(said)  # pyright: ignore[reportPrivateUsage]
    assert [row["text"] for row in found["said"]] == ["one 'two'"]
    assert [row["pieces"] for row in found["checks"]] == [[["x", "b" * 12, "c" * 12]]]
    assert (
        found["shows"] == [["m\tmcp:l", ["A", "B"], ["C"], 7]] and "newer" not in found
    )
    assert [row["tip"] for row in found["handed"]] == ["b" * 12]
    assert found["unread"] == "two lines"
    # An older harness says nothing of it. One in a form that nobody knows here isn't taken for none.
    assert neighbours_list._board({}) == {}  # pyright: ignore[reportPrivateUsage]
    assert "form" in neighbours_list._board({"said": 3})["unread"]  # pyright: ignore[reportPrivateUsage]


def test_a_machine_that_cannot_read_its_part_says_so(
    shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    for exc in (sqlite3.OperationalError("locked"), KeyError("x"), PermissionError()):

        def fails(_: Path, exc: Exception = exc) -> Any:
            raise exc

        monkeypatch.setattr(board, "_said", fails)
        said = board.everywhere(shown.on.config, time.time())
        assert type(exc).__name__ in said["unread"] and not said["wrong"]


def test_a_thread_that_has_moved_still_belongs_to_its_lead(
    writer: Writer, shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    described(writer)
    shown.on.look()
    here, real = shown.on.id, desk.world

    def moved(state: Path, machine: str) -> desk.World:
        world = real(state, machine)
        new = "two", "thread:import:1"
        world.moved[here, "mcp:gamma"] = world.moves[here, "mcp:gamma"] = new
        world.titles[new] = "ORDERS · the list", world.at
        world.states[new] = "running"
        return world

    monkeypatch.setattr(desk, "world", moved)
    assert shown.look().working == ["Orders"]


def test_people_read_when_a_machine_was_last_heard(
    shown: Board, another: Callable[[str], Machine], later: Callable[[float], None]
) -> None:
    two = another("two")
    two.thread("gamma")
    launched(two, "delta", "ORDERS · the list", "mcp:alpha", shown.on.id)
    shown.on.look()
    two.look()
    shown.on.meets(two)
    far = Desk(two, "delta", shown.cap)
    far.say("--people", SAYS)
    far.say("It goes on")
    commit = shown.on.git("rev-parse", "HEAD")
    board.handed(two.config.state, (two.id, "mcp:delta"), "ORDERS", commit, time.time())
    two.look()
    shown.on.meets(two)
    assert not shown.look().unheard
    later(3 * 3600)
    found = shown.look()
    assert found.unheard and "One of the machines was last heard at" in board_page.draw(_chosen(shown), found)  # fmt: skip
    # Of what is out nothing can move any more.
    shown.check("next-1", commit, f"orders = {commit[:12]}", says="GREEN")
    found = shown.look()
    assert [one.state for one in found.pieces] == [board.OUT] and not found.unheard


# ---- What stands on the page --------------------------------------------------------------------------------------------


def test_nothing_that_agents_say_to_each_other_is_on_the_page(
    named: Writer, shown: Board
) -> None:
    piece = described(named)
    piece.commits()
    piece.run("say", "inner words of a line", "--ready", "--unchecked", "inner gap", "--file", "/inner/file.md")  # fmt: skip
    piece.run("say", "--stuck", "inner trouble")
    launched(shown.on, "other", "SECOND · inner title", "mcp:alpha")
    Desk(shown.on, "other", shown.cap).say("inner report")
    shown.run("publish")
    page = shown.page()
    assert SAYS in page and "1 more piece that nobody has described" in page
    for inner in ("inner", "SECOND", "gamma", "mcp:", shown.on.id, "claude", "neon"):
        assert inner not in page.replace("innerHTML", "")


def test_words_are_shown_as_words(writer: Writer, shown: Board) -> None:
    writer.run("say", "--people", "<img src=x onerror=alert(1)> & more")
    writer.run("say", "It goes on", "--unit", "ORDERS")
    page = board_page.draw(_chosen(shown), shown.look())
    assert "&lt;img src=x onerror=alert(1)&gt; &amp; more" in page and "<img" not in page  # fmt: skip


def _chosen(shown: Board) -> board.Settings:
    shown.on.here()
    chosen = board.settings(shown.on.config)
    assert chosen
    return chosen


def test_every_state_has_its_words_and_the_numbers_add_up(shown: Board) -> None:
    now = time.time()
    pieces = [board.Piece(state, f"Piece {state}", SAYS, state, now - 60, 2, 3) for state in board.WAY]  # fmt: skip
    quiet = [board.Quiet(now + 60, now + 120, False)]
    found = _board(now, pieces)._replace(working=["The <b>vault"], more=2, earlier=1, quiet=quiet)  # fmt: skip
    page = board_page.draw(_chosen(shown), found)
    for state in board.WAY:
        assert board_page.WORDS[state][0] in page and f"Piece {state}" in page
    assert sum(map(int, re.findall(r"<b>(\d+)</b>", page))) == len(board.WAY)
    assert "2 more pieces that nobody has described in plain words yet." in page
    assert "1 more has gone out" in page
    assert "without a word yet on how far: The &lt;b&gt;vault." in page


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


def test_whoever_repairs_words_of_a_piece_that_is_out_sees_them_there(
    writer: Writer,
    shown: Board,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,  # fmt: skip
) -> None:
    def fits(text: str) -> str:
        return text

    monkeypatch.setattr(board, "fits", fits)
    writer.run("say", "--people", f"The orders of {PRIVATE}")
    later(300)
    tip = writer.commits()
    writer.run("say", "Done", "--ready")
    shown.run("publish")
    goes_out(shown, tip)
    shown.run("publish")
    assert "1 more piece that nobody" in shown.page() and PRIVATE not in shown.page()
    # The writer hears of it as well.
    shown.on.look()
    later(600)
    assert "--people" in writer.run("say", "It is out")
    writer.run("say", "--people", "The orders of a garden")
    shown.run("publish")
    assert "The orders of a garden" in shown.page() and 'id="hb-out"' in shown.page()
    # From now on they are its words.
    writer.run("say", "--people", "A second part")
    shown.run("publish")
    assert "The orders of a garden" in shown.page()


def test_private_words_of_the_next_part_take_nothing_from_what_is_out(
    writer: Writer,
    shown: Board,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,  # fmt: skip
) -> None:
    def fits(text: str) -> str:
        return text

    tip = described(writer).commits()
    writer.run("say", "Done", "--ready")
    goes_out(shown, tip)
    shown.run("publish")
    later(600)
    monkeypatch.setattr(board, "fits", fits)
    writer.run("say", "--people", f"The orders of {PRIVATE}")
    writer.run("say", "I begin with the second part")
    shown.run("publish")
    assert SAYS in shown.page() and "1 more piece that nobody" in shown.page()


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


def test_it_goes_out_when_something_has_moved_and_as_a_sign_of_life(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    described(writer).run("say", "It goes on")
    assert "Sent, version 1" in shown.run("publish", "--due")
    assert shown.colophon.sites["our-board"]["visibility"] == "private"
    assert "Nothing has moved" in shown.run("publish", "--due")
    # Whoever builds says a new word every few minutes. That alone is no reason for a new version.
    later(600)
    writer.run("say", "It still goes on")
    assert "Nothing has moved" in shown.run("publish", "--due")
    shown.run("publish")
    writer.commits()
    writer.run("say", "Done", "--ready")
    assert "ten minutes" in shown.run("publish", "--due") and shown.versions == 2
    later(600)
    assert "Sent, version 3" in shown.run("publish", "--due")
    assert "Finished, waits for a reader" in shown.page()
    # What nobody has touched is sent once in two hours, so that the page can say if something holds it up.
    later(3600)
    shown.run("publish", "--due")
    assert shown.versions == 3
    later(3600)
    shown.run("publish", "--due")
    assert shown.versions == 4 and not shown.told()


def test_a_look_that_sends_nothing_asks_colophon_nothing(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    shown.run("publish")
    shown.colophon.calls.clear()
    shown.run("publish", "--due")
    assert not shown.colophon.calls and len(shown.colophon.ran) == 1


def test_a_version_of_somebody_else_stays_until_a_person_says_so(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    page = {"index.html": b'<html><head><meta charset="utf-8"></head>By hand</html>'}
    for _ in range(2):
        shown.colophon.store("our-board", "By hand", "private", page)
    out = shown.run("publish", ok=False)
    assert "version 2" in out and "--replaces 2" in out and not shown.colophon.ran
    [line] = shown.lines()
    # The number of another version is no word about this one.
    shown.run("publish", "--replaces", "1", ok=False)
    shown.run("publish", ok=False)
    # The lead isn't told the same once more at each try.
    assert shown.lines() == [line] and "--replaces 2" in line.text
    assert "Sent, version 3" in shown.run("publish", "--replaces", "2")
    assert shown.colophon.sites["our-board"]["name"] == "By hand"
    assert shown.told() == ["The page renews itself again."]
    shown.run("publish")
    # Later somebody writes over it. That one stays too.
    shown.colophon.store("our-board", "By hand", "private", page)
    shown.run("publish", ok=False)
    assert "By hand" in shown.page()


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


def test_a_page_that_is_opened_while_the_board_is_sent_is_said_at_once(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")

    def at(now: str) -> None:
        if now == "after the publish is stored":
            shown.colophon.sites["our-board"]["visibility"] = "public"

    shown.colophon.at = at
    assert "public since a moment ago" in shown.run("publish", ok=False)
    assert "Have it closed now" in shown.told()[0]


def test_a_page_that_is_open_from_outside_is_said_at_once(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    described(writer).run("say", "It goes on")
    shown.colophon.door = {"status": 200, "body": b"open"}
    for _ in range(2):
        assert "Signed out" in shown.run("publish", ok=False)
        assert "Signed out" in shown.told()[0]
    # The timer tries the door again as well, although nothing has moved on the board.
    later(2 * board_send.LEAST_S)
    assert "Signed out" in shown.run("publish", "--due", ok=False)
    shown.colophon.door = {}
    later(4 * board_send.LEAST_S)
    assert "Sent" in shown.run("publish", "--due")
    assert shown.told() == ["The page renews itself again."]


def test_the_key_of_another_workspace_sends_nothing(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    shown.set(workspace="meadow")
    out = shown.run("publish", ok=False)
    assert "garden" in out and "meadow" in out and not shown.colophon.ran


@pytest.mark.parametrize("moment", ["before the publish is stored", "after the publish is stored"])  # fmt: skip
def test_a_send_whose_answer_never_came_is_recognised_by_its_content(
    writer: Writer, shown: Board, moment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    described(writer).run("say", "It goes on")
    shown.run("publish")
    writer.commits()
    writer.run("say", "Done", "--ready")
    stops = [moment]

    def at(now: str) -> None:
        if now in stops:
            stops.clear()
            raise ConnectionError

    shown.colophon.at = at
    real = walks.Service.site

    def site(service: walks.Service, slug: str) -> Any:
        # Right after the send, Colophon can't be asked either.
        if not stops and shown.colophon.ran[1:]:
            raise Stop("Colophon does not answer.")
        return real(service, slug)

    monkeypatch.setattr(walks.Service, "site", site)
    shown.run("publish", ok=False)
    monkeypatch.setattr(walks.Service, "site", real)
    arrived = moment.startswith("after")
    assert shown.versions == (2 if arrived else 1)
    assert "Sent, version" in shown.run("publish") and shown.versions == (3 if arrived else 2)  # fmt: skip
    assert "Finished, waits" in shown.page()


def test_a_colophon_that_is_down_is_tried_less_often_and_named_after_an_hour(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    described(writer).run("say", "It goes on")
    shown.colophon.replies["whoami"] = 503, b"{}"
    shown.run("publish", "--due", ok=False)
    tries = len(shown.colophon.calls)
    for _ in range(4):
        shown.run("publish", "--due", ok=len(shown.colophon.calls) == tries)
    later(3600)
    assert not shown.told()
    shown.run("publish", "--due", ok=False)
    shown.run("publish", ok=False)
    assert len(shown.told()) == 1 and "does not answer" in shown.told()[0]
    del shown.colophon.replies["whoami"]
    later(3600)
    shown.run("publish", "--due")
    assert shown.told() == ["The page renews itself again."]
    # The board is no piece of its own board.
    assert [one.name for one in shown.look().pieces] == ["Orders"]


def test_only_a_look_at_colophon_says_that_all_is_well_again(
    writer: Writer, shown: Board, later: Callable[[float], None]
) -> None:
    described(writer).run("say", "It goes on")
    shown.run("publish")
    site = shown.colophon.sites["our-board"]
    site["visibility"] = "public"
    shown.run("publish", ok=False)
    # Nothing has moved on the board. The page is still open, so the lead still reads that.
    for wait in (700, 1300):
        later(wait)
        shown.run("publish", "--due", ok=False)
        assert "is public now" in shown.told()[0]
    site["visibility"] = "private"
    # Signed out it can still be open all the same.
    shown.colophon.door = {"status": 200, "body": b"open"}
    later(2500)
    assert "Signed out" in shown.run("publish", "--due", ok=False)
    shown.colophon.door = {}
    later(3600)
    shown.run("publish", "--due")
    assert shown.told() == ["The page renews itself again."]


def test_a_send_that_has_arrived_after_all_is_opened_signed_out_too(
    writer: Writer,
    shown: Board,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,  # fmt: skip
) -> None:
    described(writer).run("say", "It goes on")
    real = walks.Service.site

    def site(service: walks.Service, slug: str) -> Any:
        if shown.colophon.ran:
            raise Stop("Colophon does not answer.")
        return real(service, slug)

    monkeypatch.setattr(walks.Service, "site", site)
    shown.run("publish", "--due", ok=False)
    monkeypatch.setattr(walks.Service, "site", real)
    shown.colophon.door = {"status": 200, "body": b"open"}
    later(600)
    assert "Signed out" in shown.run("publish", "--due", ok=False)
    assert shown.versions == 1


def _cannot_ask_git(shown: Board, monkeypatch: pytest.MonkeyPatch) -> str:
    def look(*_: object, **__: object) -> bytes:
        raise HarnessError("git_failed")

    monkeypatch.setattr(calm_git, "look", look)
    return "What is out"


def _is_just_installed(shown: Board, monkeypatch: pytest.MonkeyPatch) -> str:
    shown.set(out="installed")
    return "Which version is installed"


def _cannot_read_the_others(shown: Board, monkeypatch: pytest.MonkeyPatch) -> str:
    real = desk.world

    def world(state: Path, here: str) -> desk.World:
        found = real(state, here)
        found.trouble = "It can't be read (OperationalError)."
        return found

    monkeypatch.setattr(desk, "world", world)
    return "OperationalError"


def _cannot_read_the_checks(shown: Board, monkeypatch: pytest.MonkeyPatch) -> str:
    shown.checks.rename(shown.checks.with_name("away"))
    return "One of your machines says"


@pytest.mark.parametrize("breaks", [_cannot_ask_git, _is_just_installed, _cannot_read_the_others, _cannot_read_the_checks])  # fmt: skip
def test_what_cannot_be_read_never_becomes_a_page(
    writer: Writer,
    shown: Board,
    later: Callable[[float], None],
    breaks: Callable[..., str],  # fmt: skip
) -> None:
    tip = described(writer).commits()
    writer.run("say", "Done", "--ready")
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


def test_settings_that_a_person_has_to_repair_are_said_at_once(
    writer: Writer, shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    described(writer).run("say", "It goes on")
    real = board._parts  # pyright: ignore[reportPrivateUsage]

    def parts(*args: Any) -> list[Any]:
        wrong: dict[str, Any] = {"wrong": "Nobody knows chekcs."}
        return [*real(*args), ("two", 0.0, wrong)]

    monkeypatch.setattr(board, "_parts", parts)
    shown.run("publish", ok=False)
    assert "Nobody knows chekcs" in shown.told()[0] and not shown.colophon.ran


def test_lines_that_nobody_understands_are_named_and_hold_nothing_up(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    shown.check("next-1", "a" * 40, "what?", f"x = {'b' * 12}")
    assert "Sent, version 1" in shown.run("publish")
    assert "1 lines in the list of next-1" in shown.told()[0]


def test_a_page_that_has_no_live_version_can_be_taken_with_its_number(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    page = {"index.html": b'<html><head><meta charset="utf-8"></head>By hand</html>'}
    shown.colophon.store("our-board", "By hand", "private", page)
    shown.colophon.sites["our-board"]["live_version_id"] = None
    assert "is nothing" in shown.run("publish", ok=False)
    assert "Sent, version 2" in shown.run("publish", "--replaces", "1")


def test_somebody_who_makes_the_page_in_the_same_second_is_named(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    page = {"index.html": b'<html><head><meta charset="utf-8"></head>By hand</html>'}

    def at(now: str) -> None:
        if now == "before the publish is stored":
            shown.colophon.store("our-board", "By hand", "private", page)

    shown.colophon.at = at
    assert "version 1 is still there" in shown.run("publish")


def test_somebody_who_publishes_in_the_same_second_is_named(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    shown.run("publish")
    page = {"index.html": b'<html><head><meta charset="utf-8"></head>By hand</html>'}

    def at(now: str) -> None:
        if now == "before the publish is stored":
            shown.colophon.store("our-board", "By hand", "private", page)

    shown.colophon.at = at
    out = shown.run("publish")
    assert "version 2 is still there" in out and "version 2" in shown.told()[0]
    # The next run finds all as it should be. That takes nothing back, and the lead may not have read it yet.
    shown.colophon.at = lambda now: None
    shown.run("publish", "--due")
    assert "version 2 is still there" in shown.told()[0]


def test_a_note_that_cannot_be_read_is_never_taken_for_none(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    shown.run("publish")
    at = shown.on.config.state / "board" / "our-board.json"
    at.write_text("{ half")
    assert str(at) in shown.run("publish", ok=False) and shown.versions == 1
    at.unlink()
    assert "--replaces 1" in shown.run("publish", ok=False)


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


def test_a_quiet_time_for_versions_alone_does_not_silence_the_board(
    writer: Writer, shown: Board
) -> None:
    piece = described(writer)
    tip = piece.commits()
    piece.run("say", "Done", "--ready")
    shown.check("next-1", tip, f"orders = {tip[:12]}", says="GREEN")
    times = shown.on.home / "quiet.tsv"
    begin, end = _stamp(shown, -3600), _stamp(shown, 7200)
    times.write_text(f"{begin}\t{end}\ta release of others\tboard\n")
    shown.set(quiet=str(times))
    assert "Sent, version 1" in shown.run("publish")
    page = shown.page()
    assert re.search(rf"9 tests passed, goes out after <time[^>]*>[^<]*{end[-5:]}<", page)  # fmt: skip
    assert 'data-quiet="[]"' in page
    # Only this very word lets it go on.
    times.write_text(f"{begin}\t{end}\ta release of others\tthe board\n")
    assert "Quiet until" in shown.run("publish")


def test_the_page_knows_the_quiet_times_ahead_and_not_what_they_are_for(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    times = shown.on.home / "quiet.tsv"
    begin, end = _stamp(shown, 3600), _stamp(shown, 7200)
    past = _stamp(shown, -7200), _stamp(shown, -3600)
    # Two for one time are one, or the page would count these hours twice.
    times.write_text(f"{begin}\t{end}\ta deletion\n{begin}\t{end}\ta walk\n{past[0]}\t{past[1]}\tover\n")  # fmt: skip
    shown.set(quiet=str(times))
    shown.run("publish")
    page = shown.page()
    [quiet] = re.findall(r'data-quiet="([^"]*)"', page)
    [[_, _, until]] = json.loads(quiet.replace("&quot;", '"'))
    assert until.endswith(end[-5:]) and "deletion" not in page


@pytest.mark.parametrize("text", ["tomorrow\tnoon\n", "2026-12-26 00:30\n", "2026-12-26 25:00\t2026-12-26 26:00\n", "2026-12-26 00:30\t2026-12-25 02:50\twalk\n", "2026-12-26 00:30\t2026-12-26 00:30\n"])  # fmt: skip
def test_a_quiet_time_that_nobody_understands_keeps_everything_quiet(
    writer: Writer, shown: Board, text: str
) -> None:
    described(writer).run("say", "It goes on")
    times = shown.on.home / "quiet.tsv"
    shown.set(quiet=str(times))
    assert "nothing goes out" in shown.run("publish", ok=False)
    times.write_text(text)
    assert "nothing goes out" in shown.run("publish", ok=False)
    assert not shown.colophon.calls and not shown.colophon.ran


# ---- The page of a project ----------------------------------------------------------------------------------------------

OWN = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Ours</title></head><body>
<a href="https://example.org/x">x</a><a href="#map">map</a><svg id="map"></svg>
{board_page.BEGIN}the old board{board_page.END}
<script src="data.js"></script></body></html>"""


def test_a_page_of_ones_own_keeps_all_but_the_place_of_the_board(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    folder = shown.on.home / "page"
    folder.mkdir()
    (folder / "index.html").write_text(OWN)
    (folder / "data.js").write_text("const MAP = 1;\n")
    (folder / "notes.txt").write_text(f"about {PRIVATE}")
    shown.set(page=str(folder))
    shown.run("publish")
    sent = shown.colophon.live("our-board")
    assert set(sent) == {"index.html", "data.js"}
    page = sent["index.html"].decode()
    assert '<svg id="map"></svg>' in page and SAYS in page and "the old board" not in page  # fmt: skip
    assert page.count(board_page.BEGIN) == page.count(board_page.END) == 1
    # Whoever changes the page changes what goes out next. A private name in it stops all of it.
    (folder / "data.js").write_text("const MAP = 2;\n")
    shown.run("publish")
    assert shown.colophon.live("our-board")["data.js"] == b"const MAP = 2;\n"
    (folder / "data.js").write_text(f"const MAP = 2;\nconst WHO = '{PRIVATE}';\n")
    out = shown.run("publish", ok=False)
    assert "data.js line 2" in out and PRIVATE not in out and shown.versions == 2


def test_files_go_out_under_their_plain_name_and_the_old_board_names_none(
    writer: Writer, shown: Board
) -> None:
    described(writer).run("say", "It goes on")
    folder = shown.on.home / "page"
    (folder / "sub").mkdir(parents=True)
    old = f'{board_page.BEGIN}<img src="gone.png">'
    text = OWN.replace(board_page.BEGIN, old).replace("data.js", "./sub/../data.js")
    (folder / "index.html").write_text(text)
    (folder / "data.js").write_text("const MAP = 1;\n")
    shown.set(page=str(folder))
    assert "Sent, version 1" in shown.run("publish")
    assert set(shown.colophon.live("our-board")) == {"index.html", "data.js"}


@pytest.mark.parametrize("spoil", ["no place", "two places", "turned round", "lost file", "outside", "link"])  # fmt: skip
def test_a_page_without_a_place_or_with_a_lost_file_stays_here(
    writer: Writer, shown: Board, spoil: str
) -> None:
    folder = shown.on.home / "page"
    folder.mkdir()
    (shown.on.home / "secret.js").write_text("x")
    (folder / "data.js").write_text("const MAP = 1;\n")
    begin, end = board_page.BEGIN, board_page.END
    text = {
        **{"no place": OWN.replace(begin, ""), "two places": OWN + begin + end},
        "turned round": OWN.replace(begin, "@").replace(end, begin).replace("@", end),
        "lost file": OWN.replace("data.js", "gone.js"),
        "outside": OWN.replace("data.js", "../secret.js"),
        "link": OWN.replace("data.js", "link.js"),
    }[spoil]
    (folder / "link.js").symlink_to(shown.on.home / "secret.js")
    (folder / "index.html").write_text(text)
    shown.set(page=str(folder))
    out = shown.run("publish", ok=False)
    assert "NOT SENT" in out and not shown.colophon.ran


# ---- Settings, command and timer ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("address = 7\n", "in quotes"),
        ('adress = "x"\n', "nobody knows adress"),
        ('address = "a b"\nworkspace = "w"\nlead = "x"\n', "last part"),
        ('address = "board"\nworkspace = "w"\n', "needs lead"),
        ('checks = "here"\n', "begins with"),
        ('time_zone = "Moon/Base"\n', "europe/berlin"),
        ('out = "--exec=x"\n', "a branch"),
        ("half", "can't be read"),
    ],
)
def test_settings_that_nobody_understands_are_refused_with_the_reason(
    shown: Board, text: str, says: str
) -> None:
    shown.file.write_text(text)
    with pytest.raises(No) as caught:
        board.settings(shown.on.config)
    # The reason stands before the path, which can be long.
    assert says in caught.value.said.partition(str(shown.file))[0].lower()
    assert says in shown.run(ok=False).lower()


def test_a_lead_sees_what_is_missing_and_a_machine_without_a_board_says_how(
    writer: Writer, shown: Board
) -> None:
    writer.run("say", "It goes on")
    out = shown.run()
    assert "nobody has said for people what they are: ORDERS" in out and "Nothing was sent" in out  # fmt: skip
    assert (shown.on.config.state / "board/preview/index.html").is_file()
    shown.set(out="no-such-branch")
    assert "no piece is shown as out" in shown.run()
    shown.file.write_text(f'checks = "{shown.checks}"\n')
    shown.check("next-1", "a" * 40, "what?", f"x = {'b' * 12}")
    assert "next-1: check, 1 pieces, 1 lines that can't be understood" in shown.run()
    assert "No board is set up" in shown.run("publish", ok=False)
    shown.file.unlink()
    assert "docs/board.md" in shown.run(ok=False)
    # Nobody has a board here, so nobody is asked for a sentence.
    shown.on.look()
    assert "--people" not in writer.run("say", "It goes on")


def test_wrong_settings_take_away_no_words_and_the_publisher_reads_of_them(
    writer: Writer, shown: Board
) -> None:
    described(writer)
    good = shown.file.read_text()
    shown.file.write_text('checks = "somewhere"\n')
    said = board.everywhere(shown.on.config, time.time())
    assert [row["text"] for row in said["said"]] == [SAYS] and "begins with" in said["wrong"]  # fmt: skip
    shown.file.write_text(good)
    shutil.rmtree(shown.checks)
    assert "part of the board can't be read" in "".join(shown.look().blind)


def test_a_run_that_colophon_holds_up_ends_before_a_quiet_time(
    writer: Writer, shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    described(writer).run("say", "It goes on")
    monkeypatch.setattr(board_send, "WHOLE_S", 0.3)
    assert board_send.WHOLE_S < board.AHEAD_S

    def pause(service: walks.Service, seconds: float) -> None:
        time.sleep(0.05)

    monkeypatch.setattr(walks.Service, "pause", pause)
    shown.colophon.busy = 1000
    assert "four minutes" in shown.run("publish", ok=False)
    assert not shown.colophon.ran


def test_a_machine_without_a_board_says_nothing_of_one(one: Machine) -> None:
    said = board.everywhere(one.config, time.time())
    assert not any(said.values())


def test_the_timer_calls_the_installed_harness_and_goes_again(
    shown: Board, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, bin_ = tmp_path / "log", tmp_path / "bin"
    bin_.mkdir()
    program = bin_ / "systemctl"
    program.write_text(
        f'#!/bin/sh\necho "$@" >> {log}\ncase "$*" in\n'
        f"*enable\\ --now*) touch {tmp_path}/on;;\n*disable*) rm -f {tmp_path}/on;;\n"
        f"*is-enabled*) [ -e {tmp_path}/on ] && echo enabled || echo disabled;;\n"
        f"*is-active*.service*) echo inactive;;\n"
        f"*is-active*) [ -e {tmp_path}/on ] && echo active || echo inactive;;\nesac\n"
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    assert "Only the installed harness" in shown.run("on", ok=False)

    def yes(*_: object) -> bool:
        return True

    monkeypatch.setattr(board_timer, "runs_from_installed", yes)
    shown.run("on")
    shown.run("on")
    assert board_timer.state() == "on"
    folder = shown.on.home / ".config/systemd/user"
    service = (folder / board_timer.SERVICE).read_text()
    assert '/.local/bin/harness" desk board publish --due\n' in service
    assert "OnCalendar=*:0/10" in (folder / board_timer.TIMER).read_text()
    assert "It goes out by itself." in shown.run()
    (folder / board_timer.TIMER).write_text(board_timer._MARK + "\nold\n")  # pyright: ignore[reportPrivateUsage]
    assert board_timer.state() == "old"
    assert "stays as it is" in shown.run("off") and not list(folder.iterdir())
    assert "wasn't on" in shown.run("off")
    (folder / board_timer.TIMER).write_text("[Timer]\n")
    assert "isn't ours" in shown.run("on", ok=False)
    shutil.rmtree(folder)


def test_a_thread_without_t3_has_no_board(
    shown: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nowhere() -> str:
        return ""

    monkeypatch.setattr(threads, "machine", nowhere)
    chosen = _chosen_without(shown)
    with pytest.raises(No) as caught:
        board.look(shown.on.config, chosen, {}, time.time())
    assert "no T3 here" in caught.value.said


def _chosen_without(shown: Board) -> board.Settings:
    shown.set(lead_at="environment-one")
    return _chosen(shown)
