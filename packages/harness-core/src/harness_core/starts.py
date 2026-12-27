"""What a conversation begins with: how many tokens stand in it before its order, by provider and kind.

All of that is read again at every step, 300 to 800 times in one piece of work, so what nobody needs there is the dearest text of all.
Once an hour the size of the first step is taken from the records of Claude and Codex on this machine, less the order itself. Each
machine tells the others the middle one of each kind and project (`improve.own`). If one has grown, whoever leads the harness hears it
once: a new version of a provider brings a new tool, somebody makes a file of rules longer, or a server comes with a hundred names. Only
the same project is compared with itself: each has files of its own, and on one day there is more of this one, on the next of that.

A kind is what the harness knows and nobody guesses: whoever leads (`rules_lead`), a reader that it has started itself (`readings`), a
person in a terminal, and every other thread of T3 as a helper. What T3 can't place is left out, and so is one that begins with an older
conversation in it. Gemini tells nobody how large its first step was. No thread and no text is kept."""

import json
import statistics
import time
from collections import defaultdict
from collections.abc import Iterable, Sequence
from contextlib import suppress
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import files

if TYPE_CHECKING:
    from harness_core import paths

type Row = dict[str, Any]

DAY_S: Final = 86_400
NOW_S: Final = 2 * DAY_S
"""What has begun in these days is how it is now."""
KEPT_S: Final = 14 * DAY_S
FEW: Final = 8
"""With fewer conversations the middle one says more of the day than of the start."""
GROWN: Final = 1.12, 2_500
"""It has grown if it is more by this factor and by so many tokens."""
LETTERS: Final = {"claude": 2.6, "codex": 4.0}
"""So many letters of an order make one token. Measured for Claude on 266 pairs of starts that differed in their order alone, on 24 to 26
December 2026: 2.5 to 2.8. For Codex it is the usual rule."""
LONG: Final = 8_000
"""An order of more letters is an older conversation that T3 hands over, or a whole file. What is left without it would be a guess."""
LINES: Final = 2_000
"""Nobody has a first step behind so many lines."""
LATE_S: Final = 4 * 3_600
PART: Final = "starts"

KINDS: Final = {"lead": "whoever leads", "helper": "a helper", "reader": "a reader", "terminal": "a person in a terminal"}  # fmt: skip
LOOK: Final = {
    "claude": 'claude -p "/context"',
    "codex": "codex debug prompt-input hello",
}
_NO_ORDER: Final = ("# AGENTS.md instructions", "<environment_context>")
"""So begin the two messages that Codex writes itself in the name of whoever asks."""
_DRIVERS: Final = {"claude": "claudeAgent", "codex": "codex"}


class Begun(NamedTuple):
    """The first step of one conversation, and the letters of its order. `by` is the program that began it, in the provider's own word."""

    at: str
    tokens: int
    order: int
    version: str
    by: str
    folder: str


class Size(NamedTuple):
    """What the conversations of one kind begin with in one project on one machine: how many there were in the last two days, the middle
    one of them, and the smallest that it was in two days before. So one that has grown stays grown, also when something else has gone."""

    program: str
    kind: str
    project: str
    many: int
    size: int
    version: str
    least: int
    old: str

    @property
    def grown(self) -> bool:
        factor, more = GROWN
        return bool(self.least) and self.many >= FEW and self.size > self.least * factor and self.size - self.least > more  # fmt: skip

    @property
    def name(self) -> str:
        return f"{KINDS[self.kind]} ({self.program.capitalize()}, {self.project})"


def _file(state: Path) -> Path:
    return state / "listener" / "starts.json"


def letters(content: object) -> int:
    """How many letters of text stand in a part of a record."""
    if isinstance(content, str):
        return len(content)
    rows = cast(list[object], content) if isinstance(content, list) else []
    return sum(letters(cast(Row, one).get("text") or cast(Row, one).get("content")) for one in rows if isinstance(one, dict))  # fmt: skip


def first(file: Path, claude: bool) -> Begun | None:
    """How a record begins. Nothing if there is no step yet, or if it goes on from an older conversation."""
    with file.open("rb") as lines:
        # The last line can be half written.
        rows = (cast(Row, json.loads(raw)) for raw in islice(lines, LINES) if raw.endswith(b"\n"))  # fmt: skip
        return _claude(rows) if claude else _codex(rows)


def _claude(rows: Iterable[Row]) -> Begun | None:
    order = 0
    for row in rows:
        said = cast(Row, row.get("message") or {})
        if row.get("type") == "user":
            order += letters(said.get("content"))
        elif row.get("type") == "assistant" and said.get("model") != "<synthetic>":
            used = cast(Row, said["usage"])
            tokens = sum(int(used.get(name) or 0) for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))  # fmt: skip
            return Begun(str(row["timestamp"]), tokens, order, str(row.get("version") or ""), str(row.get("entrypoint") or ""), str(row.get("cwd") or ""))  # fmt: skip
    return None


def _codex(rows: Iterable[Row]) -> Begun | None:
    order, turn, version, by, folder = 0, False, "", "", ""
    for row in rows:
        said = cast(Row, row.get("payload") or {})
        what = said.get("type")
        if row.get("type") == "session_meta":
            version, by, folder = (str(said.get(name) or "") for name in ("cli_version", "originator", "cwd"))  # fmt: skip
        elif what == "task_started":
            turn = True
        elif what == "message" and said.get("role") == "assistant" and not turn:
            return None  # T3 has put an older conversation in front of the first turn.
        elif what == "message" and said.get("role") == "user":
            parts = cast(list[Row], said.get("content") or [])
            order += sum(len(text) for one in parts if not (text := str(one.get("text") or "")).startswith(_NO_ORDER))  # fmt: skip
        elif what == "token_count" and said.get("info"):
            tokens = int(said["info"]["last_token_usage"]["input_tokens"])
            return Begun(str(row["timestamp"]), tokens, order, version, by, folder)
    return None


def look(config: paths.HarnessPaths, now: float) -> None:
    """Once an hour, in a process of its own: what has begun since the last look, and in the first one all of the last two weeks."""
    from harness_core import history_sessions
    from harness_core.history_text import project_of

    file = _file(config.state)
    kept = cast(Row, files.read_state(file, default={}))
    # A conversation that had no first step at the last look has one now, so an hour is looked at twice.
    since = max(float(kept.get("at") or 0) - 3_600, now - KEPT_S)
    rows = {at: row for at, row in cast(dict[str, list[Any]], kept.get("rows") or {}).items() if row[0] > now - KEPT_S}  # fmt: skip
    homes = history_sessions.Homes(config.home / ".codex", config.home / ".claude")
    new = dict[str, New]()
    for source in history_sessions.sources(homes).values():
        with suppress(OSError, ValueError, LookupError, TypeError):
            # One that Claude has started inside a turn has no beginning of its own.
            if "/" in source.id or source.files[-1].stat().st_mtime < since:
                continue
            program = source.id.partition(":")[0]
            begun = first(source.files[0], program == "claude")
            if not begun or not begun.tokens or begun.order > LONG:
                continue
            at = datetime.fromisoformat(begun.at).timestamp()
            # One that was taken up again carries the same first step in another file.
            key = f"{program} {begun.at} {begun.tokens}"
            if at > now - KEPT_S and key not in rows:
                new[key] = New(program, source.native, at, begun)
    for key, kind in _kinds(config.state, new, now).items():
        program, _, at, begun = new[key]
        rows[key] = [at, kind, project_of(begun.folder), begun.tokens - round(begun.order / LETTERS[program]), begun.version]  # fmt: skip
    config.ensure_state_dir(file.parent)
    files.atomic_write(file, json.dumps({"at": now, "rows": rows}).encode())


class New(NamedTuple):
    program: str
    native: str
    at: float
    begun: Begun


def _kinds(state: Path, new: dict[str, New], now: float) -> dict[str, str]:
    """Which kind of conversation each one is, as far as anybody knows it, with as many questions for one as for a thousand. If T3 can't
    answer now, this look counts for nothing and the next one takes its place: else whoever leads would stand there as a helper."""
    from harness_core import desk, readings, rules_lead, t3_runs, threads

    of, lead, readers = dict[tuple[str, str], str](), set[str](), set[str]()
    if here := threads.machine():
        for program, driver in _DRIVERS.items():
            its = [one.native for one in new.values() if one.program == program]
            of |= {(program, native): thread for native, thread in t3_runs.threads_of(driver, its).items()}  # fmt: skip
        begun = {of[one[:2]]: one.at for one in sorted(new.values(), key=lambda one: -one.at) if one[:2] in of}  # fmt: skip
        # Whoever leads later on led when it began, too: what it needs, it needs from the beginning.
        lead = rules_lead.leading(state, begun)
        known = readings.known(state, desk.world(state, here), now).readings
        readers = {one.reader[1] for one in known if one.reader}
    out: dict[str, str] = {}
    for key, one in new.items():
        if thread := of.get(one[:2]):
            out[key] = "reader" if thread in readers else "lead" if thread in lead else "helper"  # fmt: skip
        elif one.begun.by in ("cli", "codex-tui"):
            out[key] = "terminal"
    return out


# ---- What the machines tell each other ----------------------------------------------------------------------------------


def own(state: Path, now: float) -> Row:
    """How it is on this machine, for the others."""
    from harness_core import neighbours

    kept = cast(Row, files.read_state(_file(state), default={}))
    of: defaultdict[tuple[str, str, str], defaultdict[int, list[tuple[int, str]]]]
    of = defaultdict(lambda: defaultdict(list))
    rows = cast(dict[str, list[Any]], kept.get("rows") or {})
    for key, (at, kind, project, tokens, version) in sorted(rows.items(), key=lambda row: row[1][0]):  # fmt: skip
        of[key.partition(" ")[0], kind, project][int((now - at) // NOW_S)].append((tokens, version))  # fmt: skip
    out = list[Size]()
    for whose, spans in of.items():
        before = [(_middle(some), some[-1][1]) for ago, some in spans.items() if ago > 0 and len(some) >= FEW]  # fmt: skip
        if its := spans.get(0):
            out.append(Size(*whose, len(its), _middle(its), its[-1][1], *min(before, default=(0, ""))))  # fmt: skip
    return {"on": neighbours.name_here(state), "sizes": out, "at": kept["at"]} if out else {}  # fmt: skip


def _middle(some: Sequence[tuple[int, str]]) -> int:
    return round(statistics.median(tokens for tokens, _ in some))


def _sizes(said: Iterable[Row | None]) -> list[tuple[str, Size]]:
    return [(one["on"], Size(*row[:8])) for one in said if one for row in one["sizes"]]


def tell(state: Path, said: Iterable[Row | None], now: float) -> str:
    """One line for whoever leads the harness, as long as something has grown, and always the same words for the same thing."""
    grown = {" ".join((on, *one[:3])): (on, one) for on, one in _sizes(said) if one.grown}  # fmt: skip
    note = _file(state).with_name("starts-told.json")
    told = cast(Row, files.read_state(note, default={}))
    if told.get("what", []) == sorted(grown):
        return str(told.get("text", ""))
    text = ""
    if grown:
        on, one = max(grown.values(), key=lambda row: row[1].size - row[1].least)
        since = f", since {one.version} instead of {one.old}" if one.version != one.old else ""  # fmt: skip
        more = f" {len(grown) - 1} more like it." if len(grown) > 1 else ""
        text = f"A conversation of {one.name} on {on} begins with {one.size:,} tokens, and it was {one.least:,}{since}. Every step reads that again.{more} What is in it: {LOOK[one.program]}. All: harness listener texts"  # fmt: skip
    files.atomic_write(note, json.dumps({"what": sorted(grown), "text": text, "at": now}).encode())  # fmt: skip
    return text


def shown(said: Sequence[Row | None], now: float) -> list[str]:
    """For `harness listener texts`."""
    all_ = _sizes(said)
    many = [(on, one) for on, one in all_ if one.many >= FEW]
    if not all_:
        return []
    out = ["", "What a conversation begins with, before its order: the middle one of the last two days, in tokens"]  # fmt: skip
    for on, one in sorted(many, key=lambda row: -row[1].size):
        was = f"the least before was {one.least:,}" if one.least else "nothing to compare with yet"  # fmt: skip
        out.append(f"  {one.size:>7,}  {one.name}, {on}: {one.many} of them, {one.version}, {was}{'  HAS GROWN' if one.grown else ''}")  # fmt: skip
    if late := [one["on"] for one in said if one and now - one["at"] > LATE_S]:
        out.append(f"  Nobody has counted for hours on {', '.join(late)}, so these numbers are old. Why: python -c 'from harness_core.starts import away; away()' with the Python of the harness there")  # fmt: skip
    if few := len(all_) - len(many):
        out.append(f"  {few} more kinds had fewer than {FEW} conversations each, and that says nothing.")  # fmt: skip
    return out


def away() -> None:
    """Hundreds of files the first time, and a few later. Nobody waits for it."""
    from harness_core import paths

    look(paths.resolve(), time.time())
