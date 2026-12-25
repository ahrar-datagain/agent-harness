"""The board for people, and its page. The threads, the pieces, the checks and the service are invented."""

import json
import os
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
from tests.walks_world import KEY, PROGRAM, Colophon, keep

import harness_cli
from harness_core import (
    board,
    board_send,
    calm_git,
    desk,
    paths,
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


# ---- The page of a project ----------------------------------------------------------------------------------------------


# ---- Settings, command and timer ----------------------------------------------------------------------------------------
