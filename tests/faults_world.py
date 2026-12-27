"""A program with known faults, what readers say of it, and its tickets in Colophon. For `test_board.py`."""

import json
import time
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any, Final

import pytest
from tests.test_neighbours import Machine

from harness_core import (
    colophon_tickets,
    desk,
    live,
    neighbours,
    neighbours_list,
    older,
    older_read,
    older_take,
    paths,
    running,
    ticket_facts,
    ticket_writer,
)


def says(what: Any, *_: object) -> Any:
    return what


class Tickets:
    """Some tickets in Colophon. It takes no change to an old version, and never the ID of a removed line again."""

    def __init__(self) -> None:
        self.all, self.writes, self.away = dict[str, dict[str, Any]](), 0, False
        self.lost = False
        """The next call arrives, and its answer doesn't."""

    def call(self, args: list[str], *, stdin: str = "", **_: Any) -> Any:
        what, of = " ".join(args[:2]), dict(zip(args, args[1:], strict=False))
        if self.away:
            raise colophon_tickets.TicketCallError("colophon_call_failed", "It doesn't answer.")  # fmt: skip
        if what in ("issue create", "work update"):
            key = (
                f"{of.get('--project')}-{len(self.all) + 1}"
                if what == "issue create"
                else args[2]
            )
            at = self.all.setdefault(key, {"key": key, "version": 0, "items": {}, "summary": "Faults", "status": "todo", "status_category": "todo", "labels": ["older-faults"], "client_ref": of.get("--client-ref"), "transitions": []})  # fmt: skip
            assert int(of.get("--if-version", 0)) == at["version"]
            self.writes, at["version"] = self.writes + 1, at["version"] + 1
            for item in json.loads(stdin or "[]"):
                at["items"][item["id"]] = {"note": None, "state": "open", **at["items"].get(item["id"], {}), **item}  # fmt: skip
            if self.lost:
                self.lost = False
                raise colophon_tickets.TicketCallError("colophon_call_failed", "The answer was cut off.")  # fmt: skip
            return {**at, "issue_version": at["version"]}
        if what == "issue list":
            return [*self.all.values()]
        at = self.all.get(args[2] if len(args) > 2 else "", {})
        its = [dict(item) for item in at.get("items", {}).values()]
        return {**at, "issue_version": at.get("version"), "items": its, "todos": [], "next": None, "person": {}, "context": {}, "history": [], "artifacts": []}  # fmt: skip

    def lines(self) -> list[tuple[str, bool]]:
        return [(item["title"], item["state"] == "done") for at in self.all.values() for item in at["items"].values() if item["kind"] == "todo"]  # fmt: skip


class Garden:
    """A program with known faults, what readers say of it, and its tickets."""

    def __init__(self, on: Machine, patch: pytest.MonkeyPatch) -> None:
        on.here()
        self.on, self.found, self.now, self.patch = on, Tickets(), time.time(), patch
        self.state, self.world = paths.resolve().state, desk.World("here", self.now)
        first = on.git("rev-list", "--max-parents=0", "HEAD")
        patch.setattr(colophon_tickets, "call", self.found.call)
        patch.setattr(
            colophon_tickets,
            "list_projects",
            lambda: [{"key": "GARDEN"}, {"key": "OTHER"}],
        )
        patch.setattr(ticket_writer, "turn", partial(says, True))
        patch.setattr("harness_core.older_board._Board.kind", partial(says, ("bug", False, "")))  # fmt: skip
        patch.setattr(older, "repositories", partial(says, {first: on.root}))
        patch.setattr(older, "project", partial(says, "GARDEN"))
        patch.setattr(older, "has_list", lambda: True)
        patch.setattr(desk, "world", partial(says, self.world))
        patch.setattr(neighbours, "begin", partial(says, None))

    def commit(self, text: str, body: str, main: bool = True) -> str:
        (self.on.root / "sum.py").write_text(f"def total(rows):\n{body}")
        self.on.git("add", "sum.py")
        self.on.git("commit", "-q", "-m", text)
        if main:
            self.on.git("update-ref", "refs/remotes/origin/main", "HEAD")
        return self.on.git("rev-parse", "HEAD")

    def says(self, text: str, who: str = "a", minutes: int = 0) -> list[str]:
        """A reader on another machine has said this. Returns the numbers of its faults."""
        said = older_read.Said((who, "t"), self.now + minutes * 60, "", text, str(self.on.root), "report")  # fmt: skip
        words, wrong = older_take.take(self.state, self.world, [said], self.now)
        assert words and not wrong
        self.tells(who, *words)
        return [word.id for word in words]

    def tells(self, who: str, *words: older.Word) -> None:
        part = self.world.older.setdefault(who, {"out": {}, "mends": {}, "board": {}, "trouble": []})  # fmt: skip
        part["out"] |= {neighbours_list.digest(older.short(word)): json.loads(json.dumps(older.short(word))) for word in words}  # fmt: skip

    def looks(self, minutes: int) -> list[tuple[str, bool]]:
        at = self.now + minutes * 60
        older.keeps(self.state, at, mends=older_take.repairs(self.state, self.world, at))  # fmt: skip
        ticket_writer.bring(paths.resolve(), at, pages=[])
        return self.found.lines()

    def together(self) -> tuple[str, str, str]:
        """A repair, the commit that has brought it anew together with another piece, and what was there before."""
        base = self.commit("Begin", SUM)
        [id_] = self.says(
            fault("a number is in the total that nobody has checked", base)
        )
        self.looks(1)
        more = "".join(f"    check_number_{n} = rows[{n}]\n" for n in range(12))
        piece = self.commit(
            f"Check each number\n\nMends: {id_}", more + SUM, main=False
        )
        self.on.git("branch", "side")
        self.on.git("reset", "-q", "--hard", base)
        return piece, self.commit("Bring two pieces", more + MENDED), base

    def lives(self, tip: str, said: str, known: dict[str, Any]) -> bool:
        """Whether a ticket whose agent has handed this in says "Live". `said` is its mark on the desk, seen 20 seconds ago,
        and `known` what was known last."""
        repo = [*older.repositories(self.state)][-1]
        line = desk.Line(("here", "w"), "SUM", ("here", "l"), True, "", "", "", tip, "", self.now - 50, self.now - 50)  # fmt: skip
        own = desk._itself(line)  # pyright: ignore[reportPrivateUsage]
        self.about = {str(self.on.root): {"id": repo, "lines": ["1"]}}
        self.world.lines[:] = [line]
        self.world.marks |= {line.key: desk.Mark(self.now - 20, line.at * bool(said), said, 1), own: desk.Mark(self.now, 0, repo, 1)}  # fmt: skip
        memory = {"handed": ticket_facts.noted(line), "repos": [repo], **known}
        return bool(ticket_facts._live(running.All(self.state), self.world, line, memory)[0])  # pyright: ignore[reportPrivateUsage]  # fmt: skip

    def beside(self) -> Path:
        """Another repository, with nothing of this one in it. It comes first where both are asked."""
        other = self.on.root.parent / "beside"
        for args in (("init", "-q", "-b", "main", str(other)), ("-C", str(other), "commit", "-q", "--allow-empty", "-m", "Begin"), ("-C", str(other), "update-ref", "refs/remotes/origin/main", "HEAD")):  # fmt: skip
            self.on.git(*args)
        both = {"other": other, **older.repositories(self.state)}
        self.patch.setattr(older, "repositories", partial(says, both))
        return other

    def ran(self, *versions: tuple[str, str, str, float], repo: Path | None = None) -> None:  # fmt: skip
        """What was seen running of it, so far: the one before, the version, what became of it and when."""
        all_ = [asdict(live.Run(new[:6], old, new, at, state=state, seen_at=at)) for old, new, state, at in versions]  # fmt: skip
        file = live._store(paths.resolve(), repo or self.on.root)  # pyright: ignore[reportPrivateUsage]
        file.write_text(json.dumps({"runs": all_}))


@pytest.fixture
def garden(one: Machine, monkeypatch: pytest.MonkeyPatch) -> Garden:
    return Garden(one, monkeypatch)


SUM: Final = "    seen = len(rows)\n    return sum(rows)\n"
MENDED: Final = "    seen = len(rows)\n    return sum(row for row in rows if row > 0)\n"


def fault(what: str, base: str, weight: str = "HIGH") -> str:
    return f"## OLDER\n\n### {weight}: {what}\nWhere: `sum.py:3` in {base}\nWhen: on the day of a second order\n"


def whose_turn(patch: pytest.MonkeyPatch, state: Path, now: float, me: str, ago: dict[str, int], turns: dict[str, int] = {}, old: str = "", lists: str = "ab", unread: str = "") -> str | None:  # fmt: skip
    """Whom this machine takes for the one that writes the tickets, if it heard the others so many minutes ago. None if it can't say it."""
    its: dict[str, Any] = {}
    for name in (me, *ago):
        turn = {} if name in old else {"turn": turns.get(name, 0)}
        its[name] = {"board": {"list": True, "had": {}, **turn} if name in lists else {}}  # fmt: skip
    patch.setattr(older, "everywhere", partial(says, its.pop(me)))
    listed = {name: now - 60 * minutes for name, minutes in ago.items()}
    return older.turn(state, desk.World(me, now, older=its, listed=listed, unread={*unread}))[0]  # fmt: skip
