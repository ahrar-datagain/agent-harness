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
KEPT_S: Final = 14 * DAY_S
FEW: Final = 8
GROWN: Final = 1.12, 2_500
LETTERS: Final = {"claude": 2.6, "codex": 4.0}
LONG: Final = 8_000
LINES: Final = 2_000
LATE_S: Final = 4 * 3_600
PART: Final = "starts"

KINDS: Final = {"lead": "whoever leads", "helper": "a helper", "reader": "a reader", "terminal": "a person in a terminal"}  # fmt: skip
LOOK: Final = {
    "claude": 'claude -p "/context"',
    "codex": "codex debug prompt-input hello",
}
_NO_ORDER: Final = ("# AGENTS.md instructions", "<environment_context>")
_DRIVERS: Final = {"claude": "claudeAgent", "codex": "codex"}


class Begun(NamedTuple):
    at: str
    tokens: int
    order: int
    version: str
    by: str
    folder: str


class Size(NamedTuple):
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
    if isinstance(content, str):
        return len(content)
    rows = cast(list[object], content) if isinstance(content, list) else []
    return sum(letters(cast(Row, one).get("text") or cast(Row, one).get("content")) for one in rows if isinstance(one, dict))  # fmt: skip


def first(file: Path, claude: bool) -> Begun | None:
    with file.open("rb") as lines:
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
            return None
        elif what == "message" and said.get("role") == "user":
            parts = cast(list[Row], said.get("content") or [])
            order += sum(len(text) for one in parts if not (text := str(one.get("text") or "")).startswith(_NO_ORDER))  # fmt: skip
        elif what == "token_count" and said.get("info"):
            tokens = int(said["info"]["last_token_usage"]["input_tokens"])
            return Begun(str(row["timestamp"]), tokens, order, version, by, folder)
    return None


def look(config: paths.HarnessPaths, now: float) -> None:
    from harness_core import history_sessions
    from harness_core.history_text import project_of

    file = _file(config.state)
    kept = cast(Row, files.read_state(file, default={}))
    since = max(float(kept.get("at") or 0) - 3_600, now - KEPT_S)
    rows = {at: row for at, row in cast(dict[str, list[Any]], kept.get("rows") or {}).items() if row[0] > now - KEPT_S}  # fmt: skip
    homes = history_sessions.Homes(config.home / ".codex", config.home / ".claude")
    new = dict[str, New]()
    for source in history_sessions.sources(homes).values():
        with suppress(OSError, ValueError, LookupError, TypeError):
            if "/" in source.id or source.files[-1].stat().st_mtime < since:
                continue
            program = source.id.partition(":")[0]
            begun = first(source.files[0], program == "claude")
            if not begun or not begun.tokens or begun.order > LONG:
                continue
            at = datetime.fromisoformat(begun.at).timestamp()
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
    from harness_core import desk, readings, rules_lead, t3_runs, threads

    of, lead, readers = dict[tuple[str, str], str](), set[str](), set[str]()
    if here := threads.machine():
        for program, driver in _DRIVERS.items():
            its = [one.native for one in new.values() if one.program == program]
            of |= {(program, native): thread for native, thread in t3_runs.threads_of(driver, its).items()}  # fmt: skip
        begun = {of[one[:2]]: one.at for one in sorted(new.values(), key=lambda one: -one.at) if one[:2] in of}  # fmt: skip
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


def own(state: Path, now: float) -> Row:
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
    from harness_core import paths

    look(paths.resolve(), time.time())
