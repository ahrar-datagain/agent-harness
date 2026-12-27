"""Whether the picture of a program (`where_start`) reaches whoever begins there, and whether they search less by hand.

Once an hour the records of Claude and Codex on this machine are read: what a hook has said in them, and of the first ten steps in how many
somebody searched by hand and how much came back. No more is looked at, because no more can be said for sure: what a change is, or when one is
done, no record says. Kept are numbers and no word. They stand with the other numbers of a day (`days`), so they reach the other machines and
`harness numbers` by themselves. Nobody goes without the picture for this, so it is this week against the week before it came."""

import json
import re
import statistics
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    files,
    history_sessions,
    paths,
    starts,
    t3_runs,
    texts,
    where_start,
)
from harness_core.numbers import days

type Row = dict[str, Any]

KEPT_S: Final = 56 * days.DAY_S
STEPS: Final = 10
LARGE: Final = 4_000_000
"""A longer line is a picture or a whole file, and says nothing of a search."""
_DRIVERS: Final = {"claude": "claudeAgent", "codex": "codex"}
_SEARCHED: Final = re.compile(rf"{texts.SEARCH}|(?:\\n|[\s;&|(`'\"])(?:ls|tree)(?: |\\n|\"|$)", re.M)  # fmt: skip
_CALLS: Final = frozenset(("custom_tool_call", "function_call", "local_shell_call"))
_ROWS: Final = (b'"session_meta"', b'"response_item"')


class Begun(NamedTuple):
    at: float
    folder: str
    has: int
    """Whether it has the picture: 1 since its first ten steps, 2 since later, 0 not at all."""
    first: list[int]
    """In how many of the first ten steps somebody searched, and how many letters came back in them. Empty as long as it has fewer."""


class _Count:
    def __init__(self) -> None:
        self.at, self.folder, self.has = 0.0, "", 0
        self.steps = self.searched = self.letters = 0
        self.last = ""
        """The step that is going on, and whether somebody has searched in it."""
        self.looks = False
        self.ten = False
        """Ten steps are over: the next one has begun."""

    def had(self) -> None:
        self.has = self.has or 1 + self.ten

    def step(self, id_: str) -> None:
        """A step of this name begins or goes on."""
        self.ten = self.ten or id_ != self.last and self.steps == STEPS
        if id_ != self.last and not self.ten:
            self.last, self.steps, self.looks = id_, self.steps + 1, False

    def calls(self, tool: str, given: object) -> None:
        said = given if isinstance(given, str) else json.dumps(given)
        if not self.ten and not self.looks and _SEARCHED.search(f"{tool} {said}"):
            self.looks = True
            self.searched += 1

    def came(self, answer: object) -> None:
        self.letters += 0 if self.ten else starts.letters(answer)


def _claude(rows: Iterable[bytes], count: _Count) -> None:
    for raw in rows:
        if not count.has and where_start.BEGINS.encode() in raw and b'"hook_additional_context"' in raw:  # fmt: skip
            # Somebody can quote it as well. What a hook has said stands in a line of its own.
            its = cast(Row, cast(Row, json.loads(raw)).get("attachment") or {})
            if its.get("type") == "hook_additional_context":
                count.had()
        if count.ten:
            if count.has:
                return
            continue
        if len(raw) > LARGE or not (b'"type":"assistant"' in raw or b'"type":"user"' in raw):  # fmt: skip
            continue
        row = cast(Row, json.loads(raw))
        said = cast(Row, row.get("message") or {})
        if row.get("isSidechain") or row.get("type") not in ("user", "assistant"):
            continue
        parts = cast(list[Row], said["content"] if isinstance(said.get("content"), list) else [])  # fmt: skip
        answers = [one for one in parts if one.get("type") == "tool_result"]
        if row["type"] == "user" and not count.at and not answers and not row.get("isMeta"):  # fmt: skip
            count.at, count.folder = _when(row["timestamp"]), str(row.get("cwd") or "")
        for one in answers:
            count.came(one.get("content"))
        for one in parts if count.at and row["type"] == "assistant" else ():
            if one.get("type") == "tool_use":
                count.step(str(said.get("id")))
                count.calls(str(one.get("name")), one.get("input"))


def _codex(rows: Iterable[bytes], count: _Count) -> None:
    for raw in rows:
        begins = not count.has and where_start.BEGINS.encode() in raw
        if count.ten and not begins:
            if count.has:
                return
            continue
        if len(raw) > LARGE or not any(one in raw[:400] for one in _ROWS):
            continue
        row = cast(Row, json.loads(raw))
        said = cast(Row, row.get("payload") or {})
        what = str(said.get("type") or "")
        if row.get("type") == "session_meta" and not count.at:
            # One that Codex has started inside a turn begins with what its parent tells it. One that T3 has handed out is its own.
            if said.get("parent_thread_id"):
                return
            count.at, count.folder = _when(row["timestamp"]), str(said.get("cwd") or "")
        elif what == "message" and said.get("role") == "developer":
            # What a hook says comes as this one. Somebody who quotes it is a `user`.
            if begins:
                count.had()
        elif what in _CALLS:
            count.step(str(said.get("call_id")))
            count.calls(str(said.get("name")), said.get("input") or said.get("arguments") or said.get("action"))  # fmt: skip
        elif what.endswith("_call_output"):
            count.came(said.get("output"))


def _when(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def read(file: Path, claude: bool) -> Begun | None:
    """How this conversation began. Nothing if nobody has asked anything in it yet, or if a provider has started it inside a turn."""
    count = _Count()
    with file.open("rb") as lines:
        # The last line can be half written.
        (_claude if claude else _codex)((raw for raw in lines if raw.endswith(b"\n")), count)  # fmt: skip
    if not count.at:
        return None
    return Begun(count.at, count.folder, count.has, [count.searched, count.letters] if count.ten else [])  # fmt: skip


def _file(state: Path) -> Path:
    return state / "numbers" / "began.json"


def look(config: paths.HarnessPaths, now: float) -> None:
    """Once an hour, in a process of its own. One that has no ten steps yet, or not the picture, is read again when it goes on, however long
    it has rested."""
    files.ensure_private_dir(_file(config.state).parent, base=config.state)
    kept = cast(Row, files.read_state(_file(config.state), default={}))
    known = {key: row for key, row in cast(dict[str, list[Any]], kept.get("of") or {}).items() if row[1] > now - KEPT_S}  # fmt: skip
    new = dict[tuple[str, str], Begun]()
    homes = history_sessions.Homes(config.home / ".codex", config.home / ".claude")
    for source in history_sessions.sources(homes).values():
        program, path = source.id.partition(":")[0], source.files[0]
        was = known.get(source.id, ["", 0.0, 0])
        if "/" in source.id or path.suffix == ".zst" or was[2] and len(was) > 3:
            continue
        with suppress(OSError, ValueError, LookupError, TypeError):
            if path.stat().st_mtime < max(float(kept.get("at") or 0) - 3_600, now - KEPT_S):  # fmt: skip
                continue
            if (begun := read(path, program == "claude")) and begun.at > now - KEPT_S:
                new[program, source.native] = begun
                known[source.id] = ["", begun.at, begun.has, *begun.first]
    for (program, native), id_ in _projects(new).items():
        known[f"{program}:{native}"][0] = id_
    files.atomic_write(_file(config.state), json.dumps({"at": now, "of": known}).encode())  # fmt: skip
    by = defaultdict[str, defaultdict[str, list[list[int]]]](lambda: defaultdict(list))
    for id_, at, *row in known.values():
        if id_:
            by[id_][days.day_of(at)].append(row)

    def write(last: Any) -> Any:
        return cast(Row, last or {}) | {"began": by}

    files.update_state(days.file(config.state), write)


def _projects(new: Mapping[tuple[str, str], Begun]) -> dict[tuple[str, str], str]:  # fmt: skip
    """To which project of T3 each one belongs: T3 says it, or else the folder in which it began."""
    thread = dict[tuple[str, str], str]()
    t3 = days.t3_of("9")
    if t3.projects:
        for program, driver in _DRIVERS.items():
            its = [native for one, native in new if one == program]
            # harness: allow-loop-io the two programs whose records are read
            thread |= {(program, native): id_ for native, id_ in t3_runs.threads_of(driver, its).items()}  # fmt: skip
    of = days.Whose(t3.projects)
    folders = {one.folder: of.by(one.folder) or "" for one in new.values()}
    found = {key: t3.threads.get(thread.get(key, "")) or folders[one.folder] for key, one in new.items()}  # fmt: skip
    return {key: id_ for key, id_ in found.items() if id_}


# ---- What it says -------------------------------------------------------------------------------------------------------


def told(said: Iterable[Mapping[str, list[list[int]]]], until: str) -> Row:
    """Of one project, from all machines: since when there is the picture, whom it has reached, and the first ten steps in the week up to this
    day and in the one before the picture. Empty as long as nobody has it."""
    by = defaultdict[str, list[list[int]]](list)
    for one in said:
        for day, rows in one.items():
            by[day] += rows
    since = min((day for day, rows in by.items() if any(row[0] == 1 for row in rows)), default="")  # fmt: skip
    if not since:
        return {}

    def ten(first: str, end: str, had: tuple[int, ...]) -> Row:
        rows = [row[1:] for day, some in by.items() if first <= day < end for row in some if row[0] in had and len(row) > 1]  # fmt: skip
        return {"cases": len(rows), **({"searched": round(statistics.mean(row[0] for row in rows), 1), "letters": round(statistics.median(row[1] for row in rows))} if rows else {})}  # fmt: skip

    # Who began before that day can have got it since, but had none in their first steps.
    after = [row for day, rows in by.items() if day >= since for row in rows]
    return {
        **{"since": since, "conversations": len(after), "had_it": sum(row[0] > 0 for row in after)},
        **{"week": ten(max(since, days.later(until, -6)), days.later(until, 2), (1,)), "before": ten(days.later(since, -7), since, (0, 1))},
    }  # fmt: skip


def shown(one: Row) -> list[str]:
    """For `harness numbers`."""
    if not one:
        return []

    def side(its: Row) -> str:
        return f"{its['searched']} with a search by hand, {its['letters']:,} letters read ({its['cases']} conversations)" if its["cases"] else "nothing yet"  # fmt: skip

    return [
        f"  Began with the picture of the program: {one['had_it']} of {one['conversations']} conversations since {one['since']}",
        f"  Of their first ten steps this week: {side(one['week'])}. In the week before the picture: {side(one['before'])}",
    ]  # fmt: skip


def away() -> None:
    """Thousands of records the first time, and a few later. Nobody waits for it."""
    look(paths.resolve(), time.time())
