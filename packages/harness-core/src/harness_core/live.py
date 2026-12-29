"""Finished means live: what is ready on a project's main line goes out by itself, counts only once it is seen running, and goes
back by itself if something got worse.

A project says how in `[live]` of its `.harness.toml`, and this is the one place that reads it. Without that table nothing happens.
One version is on its way at a time. The next one is looked at while the last is still watched, and follows it only if that ends well.

No end code says that something is live. Only `seen` does, which the project names and which prints a commit. A version that is worse
than the one before it goes back, unless it has changed how data is stored: then its lead is asked at once, because going back could
lose what was written since. What nobody could look at counts as neither good nor bad, and is said."""

import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    calm_git,
    content,
    desk,
    files,
    neighbours,
    older_told,
    own_changes,
    paths,
    processes,
    readings,
    stays,
    threads,
    who_has,
    who_hears,
    who_made,
    who_read,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak import registration
from harness_core.leak.repository import Repository
from harness_core.run_service import Stop
from harness_core.threads import Address

type Row = dict[str, Any]

SECTION: Final = "live"
NOBODY, LEAD, PERSON = "nobody", "lead", "person"
EACH, LANDED = "each", "landed"

FIRST, ASKS, GOES, WATCHED = "looked at first", "waits for a yes", "going out", "watched"  # fmt: skip
LIVE, NOT_OUT, BACK, NO_WAY = "live", "not out", "went back", "worse, and not back"
OPEN: Final = frozenset({FIRST, ASKS, GOES, WATCHED})
"""A run in one of these has not ended. If nobody is at work on it, it broke off."""
AHEAD, FOLLOWS = "looked at while the last one is watched", "looked at, and goes next"
NEXT: Final = frozenset({AHEAD, FOLLOWS})
"""Nothing of such a run has been sent. It only counts for what comes right after the version that it was compared with (`_drops`)."""

SEEN_S, LOOK_S = 60, 300
"""So long `seen` and `look` may take."""
QUICK_S: Final = 600
"""What takes seconds may take so long on a busy machine. If it takes longer, nobody knows whether it is right."""
AGAIN: Final = os.EX_TEMPFAIL
"""`put` and `check` end with this if nobody could look at the version and nothing was sent. Then it stays and is tried again by itself."""
LATE_S: Final = 600
"""After so long whoever sent a version, and the lead, hear that it doesn't run yet."""
REMOTE: Final = "origin/"
"""So begins a main line that lies at GitHub."""
LOOKS: Final = (0, 60, 120)
"""So many seconds after a version is seen running it is looked at."""
LATER_S: Final = (1800, 3600, 7200)
"""And so long afterwards it is looked at once more, as long as it is the one that is live. Some things only show in use."""
AWAY_S: Final = 600
"""So often a place that was away is asked whether it answers again, and a version is tried again that nobody could look at."""
SURE_S: Final = 10
"""After so long a bad sign is looked at once more. Only what is bad twice counts."""
COUNTS_S: Final = 2
"""So often whoever looks at the next version asks whether that still counts."""
KEPT: Final = 400
"""So many versions are kept. In December 2026 25 went out on one day, and who counts a week needs all of them."""
_LOOKED, _NEXT_LOCK = "looked.json", "next.lock"

_TIME: Final = re.compile(r"(\d+)\s*([smh])")
_HEX: Final = re.compile(r"\b[0-9a-f]{7,40}\b")
_PLACE: Final = re.compile(r"([\w@.+-]+)\s+([0-9a-f]{7,40})")
_AWAY: Final = re.compile(r"([\w@.+-]+)\s+away\b[ :,]*(.*)")
_GIVEN: Final = re.compile(r"\bCOMMIT\b")
_NAMED: Final = re.compile(r"([\w./@+-]*\w\.\w+)(?::\d+)?")
_DATA: Final = re.compile(r"(^|/)(alembic/versions|migrations?|db/migrate)/")
_YES: Final = re.compile(r"\W*(yes|ok|okay|go)\b", re.IGNORECASE)
_NO: Final = re.compile(r"\W*(no|not|stop|wait)\b", re.IGNORECASE)
_SAY_YES, _SAY_NO = "Yes, it may go live", "No, leave it as it is"
_REFUSED: Final = "A reader has said no while it was looked at: "
_WENT: Final = ("Went back", "COULD NOT GO BACK")
_STEP: Final = re.compile(r"^([\w@.+-]+: )?STEP ")
_NOT_GONE: Final = "Nobody could go one of its main ways, so nobody has seen it work"
_MENDS: Final = re.compile(r"^Mends: *(LIVE-[0-9a-f]{6})\b", re.MULTILINE)
# Words, colours and layout go live without a reader.
_LOOKS_ONLY: Final = frozenset(".md .rst .txt .css .scss .sass .less .svg .png .jpg .jpeg .webp .gif .ico .woff .woff2".split())  # fmt: skip


class Plan(NamedTuple):
    """How a project goes live. `seen` prints the commit that is live, or one line `NAME COMMIT` for each place."""

    put: str = ""
    seen: str = ""
    back: str = ""
    look: str = ""
    """Prints one line for each thing that isn't as it should be, and ends with 1 if there is one."""
    quick: str = ""
    """Anything else that takes seconds and has to be right before something is sent."""
    check: str = ""
    """What takes minutes and has to be right as well. It runs beside the main ways."""
    yes: str = LEAD
    read: str = EACH
    """landed: only a lead lands work, and only what they have read, so that is a yes. A no still counts."""
    on: str = ""
    line: str = ""
    limit_s: int = 1800
    aside: tuple[str, ...] = ()
    """Files that nobody meets. A version of nothing else isn't put anywhere."""


class Unseen(HarnessError):
    """Nobody can see what is live, or whether a version is right, with a sentence that says why. An error alone keeps only words that can't be private."""

    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


@dataclass
class Run:
    """One version on its way. Kept as JSON, so that anybody can say later what became of it. `was`: what ran in each place when it was looked
    at first. `had`: the places where it has run, without those where the harness itself took it back."""

    id: str
    old: str
    new: str
    at: float
    state: str = FIRST
    unsure: bool = False
    """Nobody could look at it. That is no fault of its own, so it is tried again without a new commit."""
    does: str = ""
    """What it does or waits for within this state, in words."""
    since: float = 0
    """Since when it does that."""
    why: str = ""
    by: str = ""
    title: str = ""
    commits: int = 0
    yes: str = ""
    """Who has said yes, where the project wants one."""
    seen_at: float = 0
    ended: float = 0
    known: list[str] = field(default_factory=list[str])
    """What was wrong already before it, by its sign."""
    later: int = 0
    """How often it was looked at since it is live."""
    places: dict[str, str] = field(default_factory=dict[str, str])
    """Each place with the commit that runs there."""
    away: dict[str, str] = field(default_factory=dict[str, str])
    """Why the others have none."""
    steps: list[str] = field(default_factory=list[str])
    """Something that a person or the lead still has to do. The version stays all the same."""
    notes: list[str] = field(default_factory=list[str])
    asks: dict[str, str] = field(default_factory=dict[str, str])
    """Of each main way what came out differently without anybody having asked for it. Only whoever wrote it can say whether it is meant."""
    alone: list[str] = field(default_factory=list[str])
    """The same of one machine, while it was as before on the next one. It stays here and wakes nobody."""
    was: dict[str, str] = field(default_factory=dict[str, str])
    had: list[str] = field(default_factory=list[str])
    """The places where this version was seen."""
    missed: list[str] = field(default_factory=list[str])
    """Places that were away when it went out, or back. They get what is live as soon as they answer."""
    decision: str = ""
    """The question on a ticket, where the person can answer it as well."""
    told: list[str] = field(default_factory=list[str])
    """The threads that have a line about it."""

    @property
    def key(self) -> str:
        return f"LIVE-{self.id}"


def names_commit(command: str) -> bool:
    """Whether a command of the project says which commit it means. Any other one sees the files that lie in the main checkout."""
    return bool(_GIVEN.search(command))


def _wrong(key: str, reason: str) -> HarnessError:
    return workspace_policy.invalid(".harness.toml", f"{SECTION}.{key}", reason)


def read(table: Mapping[str, Any]) -> Plan:
    """The table as it is meant. A name that isn't known is most likely a misspelled one, and what it says would not hold."""
    texts = (
        "put",
        "seen",
        "back",
        "look",
        "quick",
        "check",
        "yes",
        "read",
        "on",
        "line",
        "limit",
    )
    for key, value in table.items():
        if key == "aside":
            if not isinstance(value, list) or not all(isinstance(x, str) and x for x in cast(list[object], value)):  # fmt: skip
                raise _wrong(key, "expected_a_list_of_paths")
        elif key not in texts:
            raise _wrong(key, "unknown_key")
        elif not isinstance(value, str) or not value.strip() or "\0" in value:
            raise _wrong(key, "expected_text")
    if (yes := table.get("yes", LEAD)) not in (NOBODY, LEAD, PERSON):
        raise _wrong("yes", "expected_nobody_lead_or_person")
    if table.get("read", EACH) not in (EACH, LANDED):
        raise _wrong("read", "expected_each_or_landed")
    if not (at := _TIME.fullmatch(str(table.get("limit", "30m")))):
        raise _wrong("limit", "expected_a_time_such_as_30m")
    said = {key: str(table[key]) for key in texts if key in table and key != "limit"}
    seconds = int(at[1]) * {"s": 1, "m": 60, "h": 3600}[at[2]]
    return Plan(**{**said, "yes": yes}, limit_s=seconds, aside=tuple(table.get("aside", ())))  # fmt: skip


def plan(root: Path) -> Plan:
    return read(workspace_policy.load_section(root, SECTION))


class Said(NamedTuple):
    code: int | None
    """None: it was ended because it took too long."""
    text: str
    last: str


def call(command: str, at: Path, more: Mapping[str, str], limit_s: float, log: Path, late: Callable[[], None] | None = None, *, leaves: bool = False, stop: Stop | None = None) -> Said:  # fmt: skip
    """Run a command of the project with everything it starts, and end all of that with it. One that `leaves` something running may do
    so, such as a server that it has begun. `late` is called once if it still runs after ten minutes."""
    env = os.environ | {"PATH": f"{Path.home() / '.local/bin'}:{os.environ.get('PATH', '')}", **more}  # fmt: skip
    began = time.monotonic()
    with log.open("ab") as out:
        start = out.tell()
        its = subprocess.Popen(["/bin/sh", "-c", command], cwd=at, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)  # fmt: skip
        if stop:
            stop.then(partial(_leave, its))
        code: int | None = None
        try:
            for until, then in ((LATE_S, late), (limit_s, None)):
                with suppress(subprocess.TimeoutExpired):
                    code = its.wait(max(0.0, min(until, limit_s) - (time.monotonic() - began)))  # fmt: skip
                    break
                if then and limit_s > until:
                    then()
        finally:
            if code is None or not leaves:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(its.pid, signal.SIGTERM if code is None else signal.SIGKILL)  # fmt: skip
            if code is None:
                with suppress(subprocess.TimeoutExpired):
                    its.wait(10)
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(its.pid, signal.SIGKILL)
                its.wait()
    with log.open("rb") as file:
        file.seek(start)
        text = file.read(2_000_000).decode(errors="replace")
    lines = [threads.one_line(line, 200) for line in text.splitlines() if line.strip()]
    return Said(code, text, lines[-1] if lines else "It has said nothing.")


def _leave(its: subprocess.Popen[bytes]) -> None:
    if its.poll() is None:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(its.pid, signal.SIGTERM)


def _commit(root: Path, name: str) -> str:
    with suppress(HarnessError):
        return calm_git.look(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").decode().strip()  # fmt: skip
    return ""


def _in(root: Path, old: str, new: str) -> bool:
    """Whether a version has all of another one. What this repository doesn't have is in none."""
    one, other = _commit(root, old), _commit(root, new)
    return bool(one and other) and calm_git.look(root, "merge-base", one, other, missing=True).decode().strip() == one  # fmt: skip


class Seen(NamedTuple):
    places: dict[str, str]
    """The one place of a project that has no names for its places is called ""."""
    away: dict[str, str]

    @property
    def commit(self) -> str:
        """What most places have. Of two that are as frequent the first one named."""
        all_ = [*self.places.values()]
        return max(all_, key=all_.count) if all_ else ""


def places(root: Path, how: Plan, log: Path) -> Seen:
    """What is live, as the project says it. An error if it can't be seen: silence is no answer. A commit that this repository
    doesn't have is live all the same."""
    if not how.seen:
        raise Unseen("live_no_seen", "`seen` is missing in [live].")
    said = call(how.seen, root, {}, SEEN_S, log)
    if said.code != 0:
        raise Unseen("live_not_seen", said.last)
    found, away = dict[str, str](), dict[str, str]()
    for line in filter(None, map(str.strip, said.text.splitlines())):
        if one := _PLACE.fullmatch(line):
            found[one[1]] = _commit(root, one[2]) or one[2]
        elif one := _AWAY.fullmatch(line):
            away[one[1]] = one[2] or "it doesn't answer"
        elif at := next(filter(None, (_commit(root, x) for x in _HEX.findall(line))), ""):  # fmt: skip
            found.setdefault("", at)
    if not found:
        raise Unseen("live_names_no_commit", f"`seen` names no commit: {said.last}")
    return Seen(found, away)


def seen(root: Path) -> str:
    """The commit that is live now. For whoever only wants to know that."""
    folder = store(paths.resolve(), root).parent
    log = folder / f"asked-{token_hex(3)}.log"
    try:
        return places(root, plan(root), log).commit
    finally:
        log.unlink(missing_ok=True)


def store(config: paths.HarnessPaths, root: Path) -> Path:
    """All worktrees of a repository have one."""
    name = own_changes.identity(root)[:16]
    if not name:
        raise HarnessError("live_no_repository")
    return files.ensure_private_dir(config.ensure_state_dir(config.state) / "live" / name, base=config.state) / "runs.json"  # fmt: skip


def runs(config: paths.HarnessPaths, root: Path) -> list[Run]:
    """The versions of this project, the newest last."""
    kept = cast(Row, files.read_state(store(config, root), default={"runs": []}))
    known = {*Run.__dataclass_fields__}
    return [Run(**{k: v for k, v in one.items() if k in known}) for one in kept["runs"]]


@contextmanager
def _changing(config: paths.HarnessPaths, root: Path) -> Generator[list[Run]]:
    """All versions, to change them. Two programs write here: one watches a version while the other looks at the next one."""
    file = store(config, root)
    with files.exclusive_lock(file.with_name("runs.lock")):
        yield (all_ := runs(config, root))
        files.atomic_write(file, json.dumps({"runs": [asdict(x) for x in all_[-KEPT:]]}).encode())  # fmt: skip


def _keep(config: paths.HarnessPaths, root: Path, one: Run, *, new: bool = False) -> bool:  # fmt: skip
    """False if it was taken away meanwhile, because what it was to follow went back. Nothing brings it in again."""
    with _changing(config, root) as all_:
        at = next((n for n, x in enumerate(all_) if x.id == one.id), len(all_))
        if there := new or at < len(all_):
            all_[at : at + 1] = [one]
    return there


class Ready(NamedTuple):
    commit: str = ""
    """What can go out now. Empty: nothing can."""
    behind: int = 0
    """So many commits are on the main line and not live."""
    waits: tuple[str, ...] = ()
    """Why not more of them, each as one sentence."""
    commits: tuple[str, ...] = ()


class _Commit(NamedTuple):
    parents: list[str]
    title: str
    text: str
    files: list[str]
    at: int


def between(root: Path, old: str, new: str) -> dict[str, _Commit]:
    """What `new` has and `old` hasn't, the oldest first. Of a merge only the files that aren't as Git joins them by itself. So a clash that
    somebody has solved is in there, also if they took one side as it was, and what Git joined isn't. Git doesn't say that of a merge of
    more than two, so there it is all that differs from any of them."""
    asked = calm_git.look(root, "log", "--topo-order", "--reverse", "--remerge-diff", "--name-only", "--format=%x01%H%x00%P%x00%ct%x00%s%x00%B%x02", f"{old}..{new}", "--")  # fmt: skip
    found = dict[str, _Commit]()
    for part in asked.decode(errors="replace").split("\1")[1:]:
        head, _, its = part.partition("\2")
        id_, parents, at, title, text = head.split("\0", 4)
        found[id_] = _Commit(parents.split(), title, text, [*filter(None, its.splitlines())], int(at))  # fmt: skip
    for id_, one in found.items():
        if len(one.parents) > 2:
            its = calm_git.look(root, "diff-tree", "-r", "-m", "--name-only", "--no-commit-id", id_)  # fmt: skip
            one.files[:] = dict.fromkeys(filter(None, its.decode(errors="replace").splitlines()))  # fmt: skip
    return found


def titled(its: Mapping[str, _Commit]) -> str:
    """What the newest of these says it does. A merge only says what was joined, so it counts only if there is nothing else."""
    some = [x for x in its.values() if len(x.parents) < 2] or [*its.values()]
    return max(reversed(some), key=lambda x: x.at).title if some else ""


def _aside(how: Plan, file: str) -> bool:
    return any(fnmatchcase(file, f"{one}*" if one.endswith("/") else one) for one in how.aside)  # fmt: skip


def _line(root: Path, how: Plan) -> str:
    return _commit(root, how.line or f"refs/remotes/{who_has.published(root)}")


def _mended(bad: Run, since: Mapping[str, _Commit], all_: Collection[str]) -> bool:
    """Whether something that came after a version that went back says that it repairs it, or takes one of its commits back."""
    from harness_core import older_git

    back = tuple({name for one in since.values() for name in older_git.reverts(one.text)})  # fmt: skip
    return any(bad.key in _MENDS.findall(one.text) for one in since.values()) or any(one.startswith(back) for one in all_)  # fmt: skip


def ready(config: paths.HarnessPaths, root: Path, how: Plan, old: str, now: float, by_hand: bool = False, tip: str = "") -> Ready:  # fmt: skip
    """The newest version of the main line in which everything may go out. Whoever calls it by hand says yes to what no reader has
    seen, and to a version that went back once. Nobody says yes to what a reader has refused. Only a part of the line is judged once
    more by itself: it can lie beside what is live, or have what was refused without its repair."""
    tip = tip or _line(root, how)
    if not old or not tip or old == tip:
        return Ready()
    if not _commit(root, old):
        return Ready(waits=(f"What is live, {old[:9]}, isn't in this repository. Fetch it first.",))  # fmt: skip
    if not _in(root, old, tip):
        return Ready(waits=(f"What is live, {old[:9]}, isn't on the main line, so a new version would take something back.",))  # fmt: skip
    since = between(root, old, tip)
    said, missing = _said(config, root, old, since, now, tip, how)
    taken = by_hand or how.read == LANDED
    waits, good = dict[str, None](), set[str]()
    for id_, one in since.items():
        state = said[id_].state if id_ in said else who_read.NOBODY
        name = f"{id_[:9]} {threads.one_line(one.title, 70)}"
        if state == who_read.NO:
            waits[f"{name}: a reader has said no."] = None
        elif state == who_read.LOOK and not by_hand:
            waits[f"{name}: a reader has said no, and another one yes. `harness live go` sends it all the same."] = None  # fmt: skip
        elif state == who_read.NOBODY and not taken and not needs_nobody(how, one):
            waits[f"{name}: no reader yet." + (" Another machine has not been heard for a while." if missing else "")] = None  # fmt: skip
        else:
            good.add(id_)
    prior = [x for x in said.keys() - since.keys() if said[x].state == who_read.NO or not by_hand and said[x].state == who_read.LOOK]  # fmt: skip
    for x in prior:
        waits[f"{x[:9]} {threads.one_line(said[x].title, 70)}: a reader has said no."] = None  # fmt: skip
    commit = "" if prior else _newest(tip, since, good)
    if commit and commit != tip:
        commit = ready(config, root, how, old, now, by_hand, commit).commit
    if commit and commit != tip and (whole := next((x for x in ("put", "check") if getattr(how, x) and not names_commit(getattr(how, x))), "")):  # fmt: skip
        waits[f"`{whole}` doesn't say $COMMIT, so it means all that is on the main line, and that isn't ready as a whole."] = None  # fmt: skip
        commit = ""
    if not by_hand and (last := _barred(config, root, old, commit or tip, since)):
        what = "is worse and still live" if last.new == old else "went back, and it is in what comes next"  # fmt: skip
        waits = {f"{last.new[:9]} {what}. That goes on with a commit that says `Mends: {last.key}` or takes it back, or by hand.": None} | waits  # fmt: skip
        commit = ""
    if commit == tip and all(_aside(how, file) for x in _under(commit, since) for file in since[x].files):  # fmt: skip
        waits["Nobody would notice anything of it, so it goes along with the next version."] = None  # fmt: skip
        commit = ""
    return Ready(commit, len(since), tuple(waits), tuple(since))


def _said(config: paths.HarnessPaths, root: Path, old: str, since: Mapping[str, _Commit], now: float, tip: str, how: Plan) -> tuple[dict[str, who_read.Answer], list[str]]:  # fmt: skip
    """What readers have said of each of these commits, and which machines can know more."""
    from harness_core import landing

    its = landing.said(config.state, now, since)
    direct = set(calm_git.look(root, "rev-list", "--first-parent", f"{old}..{tip}", how.line, "--").decode().split()) if how.line else set[str]()  # fmt: skip
    words = its.verdicts(direct) if how.line else its.words
    answers = who_read.answers(config.state, root, [*since], [old], words, now, lets_in=True, answered=its.reads.answered())  # fmt: skip
    if how.line and not how.line.startswith(REMOTE):
        lands = landing.Lands(config, root)
        pieces = lands.joins(tip)
        answers |= lands.refused(its, tip, pieces)
        removed = {x for piece in pieces if piece.back for x in piece.commits if x in since}  # fmt: skip
        for join in removed:
            for x in _under(join, since) - _under(since[join].parents[0], since):
                answers[x] = who_read.Answer(who_read.YES, "taken off", [])
        returned = {x.tip for x in pieces if x.commit in lands.checked and (read := its.reads.of(x.tip)) and read.state == readings.FIX}  # fmt: skip
        for x in (lands.checked | returned) & answers.keys():
            if answers[x].state == who_read.NOBODY:
                answers[x] = who_read.Answer(who_read.YES, "checked reversal", [])
    return answers, [why for why, _ in its.silent.values()]


def _owed(how: Plan, all_: Sequence[Run]) -> list[tuple[Run, str]]:
    """The places that were away, each with the version that it missed or still has to give back, the newest first. Only where the
    project can do that for one place."""
    found = list[tuple[Run, str]]()
    for one in reversed(all_):
        command = {LIVE: how.put, BACK: how.back}.get(one.state, "")
        found += [(one, place) for place in one.missed if "PLACE" in command]
        if one.state in (LIVE, NO_WAY):
            break
    return found


def _barred(config: paths.HarnessPaths, root: Path, old: str, commit: str, since: Mapping[str, _Commit]) -> Run | None:  # fmt: skip
    """The last version that went back, if this one still has all of it. What was put back would come again with the next one. Or the one
    that is worse and still live, if nothing in this one repairs it and it didn't go well later."""
    settled = False
    for last in reversed(runs(config, root)):
        settled |= last.new == old and last.state == LIVE
        if last.new == old and last.state == NO_WAY and not settled:
            new = {x: since[x] for x in _under(commit, since)}
            return None if _mended(last, new, between(root, last.old, last.new)) else last  # fmt: skip
        if last.new in since and last.state in (BACK, NO_WAY):
            inside, its = _under(commit, since), _under(last.new, since)
            return last if last.new in inside and not _mended(last, {x: since[x] for x in inside - its}, its) else None  # fmt: skip
    return None


def coming(config: paths.HarnessPaths, root: Path, how: Plan, now: float) -> Run | None:  # fmt: skip
    """What can be looked at already while the last version is watched, compared with that one. None if somebody did it already, or if a
    question is open: what is ready later waits for the answer."""
    all_ = runs(config, root)
    last = next((x for x in reversed(all_) if x.state == WATCHED), None)
    if not last or any(x.state == ASKS for x in all_):
        return None
    commit = ready(config, root, how, last.new, now).commit
    if not commit or _tried(all_, commit) or any(x.state in NEXT and (x.old, x.new) == (last.new, commit) for x in all_):  # fmt: skip
        return None
    return _run(root, last.new, commit, now)


def _run(root: Path, old: str, new: str, now: float) -> Run:
    its = between(root, old, new)
    return Run(token_hex(3), old, new, now, title=threads.one_line(titled(its), 100), commits=len(its))  # fmt: skip


def _tried(all_: Sequence[Run], commit: str) -> Run | None:
    """The last one, if it was this commit and didn't get out. It has been said why, and the same commit would say it again."""
    last = next((x for x in reversed(all_) if x.state != ASKS), None)
    return last if last and last.new == commit and last.state == NOT_OUT and not last.why.startswith(_REFUSED) else None  # fmt: skip


def needs_nobody(how: Plan, one: _Commit) -> bool:
    """Words, colours and layout, what nobody meets, and a merge that has changed nothing itself."""
    return all(Path(file).suffix in _LOOKS_ONLY or _aside(how, file) for file in one.files)  # fmt: skip


def _under(tip: str, since: Mapping[str, _Commit]) -> set[str]:
    found, todo = set[str](), [tip]
    while todo:
        if (one := todo.pop()) in since and one not in found:
            found.add(one)
            todo += since[one].parents
    return found


def _newest(tip: str, since: Mapping[str, _Commit], good: Collection[str]) -> str:
    """The newest commit of the line itself with nothing below it that has to wait."""
    line, at = list[str](), tip
    while at in since:
        line.append(at)
        at = next(iter(since[at].parents), "")
    last, below = "", set[str]()
    for one in reversed(line):
        todo = [one]
        while todo:
            if (x := todo.pop()) in since and x not in below:
                if x not in good:
                    return last
                below.add(x)
                todo += since[x].parents
        last = one
    return last


def _there(command: str, at: Path) -> bool:
    """Whether the program that a command begins with is there. What the shell itself knows is there as well."""
    word = next((x for x in command.split() if not re.fullmatch(r"\w+=\S*", x)), "")
    if "/" in word and not word.startswith(("/", "~", "$", '"', "'")):
        return (at / word).exists()
    asked = subprocess.run(["/bin/sh", "-c", f"command -v {word}"], cwd=at, capture_output=True, timeout=QUICK_S, env=os.environ | {"PATH": f"{Path.home() / '.local/bin'}:{os.environ.get('PATH', '')}"})  # fmt: skip
    return asked.returncode == 0


def first(root: Path, how: Plan, old: str, new: str, log: Path) -> list[str]:
    """All that takes seconds and could turn the version away later. The tools look at the whole of it, not only at what has changed: a
    formatter also reads the code in documents. What they said of the live version already is no fault of this one. The leak
    scan is only for a public one: elsewhere the commit is where it is already, and what stops nobody there must not stop its
    way out."""
    wrong = list[str]()
    for name in ("put", "seen", "back", "check"):
        command = getattr(how, name)
        if not command and name in ("put", "seen"):
            wrong.append(f"`{name}` is missing in [live].")
        elif command and not _there(command, root):
            wrong.append(f"`{name}` calls a program that isn't there: {threads.one_line(command, 80)}")  # fmt: skip
    if tools := _tools(root, how, new):
        env = {"COMMIT": new, "LIVE": old}
        if says := _says_no(root, new, tools, env, log):
            before = _says_no(root, old, {name: tools[name] for name in says}, env, log)
            wrong += [f"The {name} says no: {said}" for name, said in says.items() if name not in before]  # fmt: skip
    if _public(root):
        said = call(f"{shlex.quote(sys.executable)} -m harness_cli leak scan --range {old}..{new}", root, {}, QUICK_S, log)  # fmt: skip
        if _ended("leak scan", said) != 0:
            wrong.append(f"The leak scan says no: {said.last}")
    return wrong


def _tools(root: Path, how: Plan, commit: str) -> dict[str, str]:
    """What this project looks at itself with. Nothing is laid out for one that has none."""
    there = calm_git.look(root, "ls-tree", "--name-only", commit, "--", "ruff.toml", ".ruff.toml", "pyproject.toml", "uv.lock").decode().split()  # fmt: skip
    tools = dict[str, str]()
    if {"ruff.toml", ".ruff.toml"} & {*there} or "pyproject.toml" in there and b"[tool.ruff" in calm_git.look(root, "show", f"{commit}:pyproject.toml"):  # fmt: skip
        its = root / ".venv/bin/ruff"
        if ruff := str(its) if its.is_file() else shutil.which("ruff"):
            ruff = shlex.quote(ruff)
            tools |= {"layout": f"{ruff} format --no-cache --check .", "lint": f"{ruff} check --no-cache ."}  # fmt: skip
    if "uv.lock" in there and shutil.which("uv"):
        tools["lock file"] = "uv lock --check"
    if how.quick:
        tools["quick look of the project"] = how.quick
    return tools


def _says_no(root: Path, commit: str, tools: Mapping[str, str], env: Mapping[str, str], log: Path) -> dict[str, str]:  # fmt: skip
    with _files_of(root, commit) as at:
        all_ = {name: call(command, at, env, QUICK_S, log) for name, command in tools.items()}  # fmt: skip
    return {name: _first_said(said) for name, said in all_.items() if _ended(name, said) != 0}  # fmt: skip


def _ended(name: str, said: Said) -> int:
    """A time limit says something about whoever was busy then, and nothing about the version."""
    if said.code is None:
        raise Unseen("live_late", f"the {name} came to no end")
    return said.code


def _public(root: Path) -> bool:
    """Whether this repository is protected as one that everybody can read."""
    its = Repository.at(root)
    return its.strict() or bool((state := registration.load(its)) and state.strict)


def _first_said(said: Said) -> str:
    """A tool names the place first and counts at the end."""
    lines = [threads.one_line(x, 160) for x in said.text.splitlines() if x.strip()]
    return " … ".join(dict.fromkeys([*lines[:1], *lines[-1:]])) or said.last


class _files_of:
    """The files of a commit in a folder of their own, outside of every checkout, and gone afterwards."""

    def __init__(self, root: Path, commit: str) -> None:
        self.root, self.commit = root, commit

    def __enter__(self) -> Path:
        """Nobody is at work on one version for six hours, so whoever laid out a folder that old was ended in the middle."""
        config = paths.resolve()
        base = files.ensure_private_dir(config.ensure_state_dir(config.state) / "live" / "files", base=config.state)  # fmt: skip
        for one in base.iterdir():
            if time.time() - one.stat().st_mtime > 6 * 3600:
                shutil.rmtree(one, ignore_errors=True)
        self.at = base / token_hex(6)
        try:
            tree = content.tree_of(self.root, self.commit)
            with content.pack(self.root, tree) as packed:
                assert packed.stdout
                content.unpack(packed.stdout, self.at, tree)
        except BaseException:
            self.__exit__()
            raise
        return self.at

    def __exit__(self, *_: object) -> None:
        shutil.rmtree(self.at, ignore_errors=True)


class Look(NamedTuple):
    bad: dict[str, str]
    """Each sign by its words without numbers, so that "3 failed" and "4 failed" are one."""
    steps: list[str] = []
    """What somebody still has to do. That is no fault of the version."""
    unsure: str = ""
    """Why nobody can say it. Empty: somebody can."""


def _looks(root: Path, how: Plan, one: Run, log: Path) -> Look:
    if not how.look:
        return Look({})
    said = call(how.look, root, {"COMMIT": one.new, "LIVE": one.old}, LOOK_S, log)
    if said.code not in (0, 1):
        what = "took too long" if said.code is None else f"ended with {said.code}"
        return Look({}, unsure=f"`look` {what}: {said.last}")
    lines = [threads.one_line(x, 240) for x in said.text.splitlines() if x.strip()]
    steps = [_STEP.sub(r"\1", x) for x in lines if _STEP.match(x)]
    bad = [x for x in lines if not _STEP.match(x)] if said.code else []
    if said.code and not lines:
        bad = ["`look` says no."]
    return Look({re.sub(r"\d+", "#", x): x for x in bad}, steps)


def _where(places: Mapping[str, str]) -> str:
    """Which version is live, and in which places."""
    by = {at: [name for name, its in places.items() if its == at and name] for at in places.values()}  # fmt: skip
    return " and ".join(f"{at[:9]} is live now" + f" on {', '.join(names)}" * bool(names) for at, names in by.items())  # fmt: skip


def _of_place(sign: str, all_: Collection[str]) -> str:
    """The place that a sign names, as in `NAME: what is wrong`."""
    name = sign.partition(":")[0].strip()
    return name if name in all_ else ""


class Go:
    """One version on its way, from the first look to the last. Everything it does is in one log that stays."""

    def __init__(self, root: Path, by: str, *, by_hand: bool = False, unseen: bool = False) -> None:  # fmt: skip
        self.config, self.root = paths.resolve(), root
        self.by, self.by_hand, self.unseen = by, by_hand, unseen
        self.how = plan(root)
        self.folder = store(self.config, root).parent
        self.sleep: Callable[[float], None] = time.sleep
        self.clock: Callable[[], float] = time.monotonic
        self.now: Seen | None = None
        self.stop = Stop()

    def all(self) -> list[Run]:
        """Bring out what is ready, and then what got ready meanwhile. Another one at work does it as well. If this program
        itself is what went out, the new one goes on with the look of the next minute (`due`). Whoever has called it has said
        yes to what was there then, and not to what came later."""
        done = list[Run]()
        try:
            with files.exclusive_lock(self.folder / "one.lock", timeout_s=0):
                self._broken_off()
                while one := self.one():
                    done.append(one)
                    if one.state != LIVE or stays.touched():
                        break
                    self.by_hand = self.unseen = False
                if not done and self.now:
                    self._come_back(self.now)
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise
        return done

    def _broken_off(self) -> None:
        """A run that nobody is at work on any more, because this machine or its program has ended in the middle. Nobody has
        watched it to the end, so nothing follows it that was looked at meanwhile."""
        for one in runs(self.config, self.root):
            if one.state in OPEN - {ASKS}:
                now = self._now_live(one)
                there = now and one.new in now.places.values()
                one.why = "It broke off in the middle" + (", and it runs." if there else ", and it doesn't run.")  # fmt: skip
                self._end(one, LIVE if there else NOT_OUT)
                self._drops()
                self._says(one, f"{one.why} Look whether all is well there. `harness live go` tries again.")  # fmt: skip

    def _keeps(self, one: Run, state: str = "") -> bool:
        new = not one.since
        if new or state not in ("", one.state):
            one.state, one.does, one.since = state or one.state, "", time.time()
        return _keep(self.config, self.root, one, new=new)

    def _does(self, one: Run, what: str) -> None:
        """What stands in brackets is why, and that may change while it still waits for the same."""
        if what.partition(" (")[0] != one.does.partition(" (")[0]:
            one.since = time.time()
        if what != one.does:
            one.does = what
            self._keeps(one)

    def _end(self, one: Run, state: str) -> bool:
        one.ended = time.time()
        return self._keeps(one, state)

    def _log(self, one: Run) -> Path:
        return self.folder / f"{one.id}.log"

    def _now_live(self, one: Run) -> Seen | None:
        with suppress(HarnessError):
            return places(self.root, self.how, self._log(one))
        return None

    def ahead(self) -> Run | None:
        """Look at what comes next while the last one is watched, so that it goes out as soon as that has ended well. Nothing is sent
        here. That is for whoever watches (`_follows`)."""
        try:
            with files.exclusive_lock(self.folder / _NEXT_LOCK, timeout_s=0):
                if not (one := coming(self.config, self.root, self.how, time.time())):
                    return None
                one.by = self.by
                self._keeps(one, AHEAD)
                with self._while_it_counts(one):
                    wrong = self._wrong(one)
                if wrong:
                    return self._stays(one, wrong)
                return one if self._keeps(one, FOLLOWS) else None
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise
        return None

    @contextmanager
    def _while_it_counts(self, one: Run) -> Generator[None]:
        """If what it was to follow goes back, nobody needs the answer, and its room is free for others within seconds."""
        over = threading.Event()

        def looks() -> None:
            while not over.wait(COUNTS_S):
                if not any(x.id == one.id for x in runs(self.config, self.root)):
                    self.stop.set()
                    return

        beside = threading.Thread(target=looks, daemon=True)
        beside.start()
        try:
            yield
        finally:
            over.set()
            beside.join()

    def _follows(self, live: str) -> list[Run]:
        """What was looked at while the version that is live now was watched, the newest last. If there is only one that isn't finished,
        it is waited for: to begin again would take longer."""

        def those() -> list[Run]:
            return [x for x in runs(self.config, self.root) if x.state in NEXT and x.old == live]  # fmt: skip

        if (its := those()) and all(x.state == AHEAD for x in its):
            with suppress(HarnessError), files.exclusive_lock(self.folder / _NEXT_LOCK, timeout_s=self.how.limit_s):  # fmt: skip
                pass
        return [x for x in those() if x.state == FOLLOWS]

    def _drops(self, but: Run | None = None) -> None:
        """What was looked at ahead counts no more: what it was to follow went back, or something else goes in its place."""
        if any(x.state in NEXT for x in runs(self.config, self.root)):
            with _changing(self.config, self.root) as all_:
                all_[:] = [x for x in all_ if x.state not in NEXT or but and x.id == but.id]  # fmt: skip

    def one(self) -> Run | None:
        """One version, if there is one to bring out."""
        asked = next((x for x in reversed(runs(self.config, self.root)) if x.state == ASKS), None)  # fmt: skip
        log = self.folder / "seen.log"
        log.unlink(missing_ok=True)
        try:
            old = places(self.root, self.how, log)
        except Unseen as exc:
            who_hears.matter(self.config.state, f"live.seen.{self.folder.name}", "LIVE", f"Nobody can see what is live in {self.root.name}, so nothing goes out: {exc.said}", folder=self.root)  # fmt: skip
            raise
        who_hears.matter(self.config.state, f"live.seen.{self.folder.name}", "", "")
        self.now, now = old, time.time()
        if self._later(now):
            self.now = None
            return None
        follows = self._follows(old.commit)
        found = ready(self.config, self.root, self.how, old.commit, now, self.by_hand)
        if asked and not self.by_hand and self._still(asked, found):
            found = found._replace(commit=asked.new)
        its = {found.commit} if self.by_hand or not found.commit else {*between(self.root, old.commit, found.commit)}  # fmt: skip
        ahead = next((x for x in reversed(follows) if x.new in its), None)
        self._drops(ahead)
        if ahead and ahead.new != found.commit:
            found = found._replace(commit=ahead.new)
            (self.folder / _LOOKED).unlink(missing_ok=True)
        if not found.commit:
            return None
        if asked and asked.new != found.commit:
            asked.why = f"{found.commit[:9]} goes in its place."
            self._end(asked, NOT_OUT)
            self._quiet(asked)
            asked = None
        tried = _tried(runs(self.config, self.root), found.commit)
        if tried and not self.by_hand and not (tried.unsure and now - tried.ended >= AWAY_S):  # fmt: skip
            return None
        again = tried if tried and tried.unsure else None
        one = asked or ahead or again or _run(self.root, old.commit, found.commit, now)
        one.old, one.places, one.away, one.was = old.commit, old.places, old.away, old.places  # fmt: skip
        one.by = self.by if self.by_hand else one.by or self.by
        if one.state == ASKS:
            if not one.yes:
                return None
            self._quiet(one)
        else:
            if one is not ahead:
                one.at, one.ended, one.why, one.unsure = now, 0, "", False
                one.notes, one.asks, one.alone = [], {}, []
                self._keeps(one, FIRST)
                if wrong := self._wrong(one):
                    return self._stays(one, wrong, said=bool(again) and one.unsure)
            if self.how.yes != NOBODY and not (self.by_hand and self.how.yes == LEAD):
                self._asks(one)
                return None
        self._goes(one, told=bool(again))
        return one

    def _later(self, now: float) -> bool:
        """Look at the one that is live once more after an hour. True if it went back."""
        one = next((x for x in reversed(runs(self.config, self.root)) if x.seen_at), None)  # fmt: skip
        if not one or one.state != LIVE or not self.how.look or one.later >= len(LATER_S) or now - one.seen_at < LATER_S[one.later]:  # fmt: skip
            return False
        one.later = sum(now - one.seen_at >= x for x in LATER_S)
        self._keeps(one)
        worse, _ = self._bad_twice(one, Look(dict.fromkeys(one.known, "")))
        if not worse or self._place_by_place(one, worse):
            self._keeps(one)
            return False
        self._goes_back(one, [*worse.values()])
        return True

    def _still(self, asked: Run, found: Ready) -> bool:
        """Whether the question that is open still holds. What got ready since then waits for the answer and goes with the next one, or
        a person would be asked again for each commit."""
        if asked.new not in found.commits:
            return False
        after = between(self.root, asked.new, found.commit or asked.new)
        return not _mended(asked, after, {asked.new})

    def _stays(self, one: Run, wrong: Sequence[str], *, said: bool = False) -> Run:
        """Nothing was sent. Whoever wrote it and the lead hear why, once."""
        one.why = " ".join(wrong)
        if self._end(one, NOT_OUT) and not said:
            self._says(one, f"Not sent, and nothing has changed for anybody: {one.why}")
        return one

    def _wrong(self, one: Run) -> list[str]:
        """What takes seconds, and then the main ways with the check of the project beside them. What is wrong for certain isn't
        tried again because somebody else could say nothing."""
        try:
            if wrong := first(self.root, self.how, one.old, one.new, self._log(one)):
                return wrong
        except Unseen as exc:
            return self._unseen(one, f"Nobody could look at it: {exc.said}")
        with ThreadPoolExecutor(1) as beside:
            checks = beside.submit(self._checks, one)
            ways = self._ways(one)
            if not checks.done():
                self._does(one, "is checked")
            wrong, nobody = checks.result()
        if certain := [*([] if one.unsure else ways), *([] if nobody else wrong)]:
            one.unsure = False
            return certain
        return self._unseen(one, " ".join([*ways, *wrong])) if ways or wrong else []

    def _checks(self, one: Run) -> tuple[list[str], bool]:
        """What the check of the project says against it, and whether that is only that nobody could say it. One that doesn't name `$COMMIT`
        says something of this version only if that lies in the main checkout from its beginning to its end. Landing moves it on meanwhile."""
        from harness_core import landing

        if not self.how.check or landing.Lands(self.config, self.root).green(one.old, one.new):  # fmt: skip
            return [], False

        def lies() -> bool:
            return names_commit(self.how.check) or _commit(self.root, "HEAD") == one.new

        said = call(self.how.check, self.root, self._env(one), self.how.limit_s, self._log(one), stop=self.stop) if lies() else None  # fmt: skip
        if not said or not lies():
            return ["Nobody could check it: `check` doesn't say $COMMIT, so it sees the main checkout, and another version lies there"], True  # fmt: skip
        if said.code in (None, AGAIN):
            return [f"Nobody could check it: {said.last}"], True
        return [f"The check says no: {said.last}"] if said.code else [], False

    def _ways(self, one: Run) -> list[str]:
        """The main ways on both versions, where the project names some. They compare two commits and never touch what is live."""
        from harness_core import ways, ways_go

        if not workspace_policy.load_section(self.root, "ways"):
            return []
        try:
            result = ways.run(self.root, one.old, one.new, purpose="release", stop=self.stop, tell=partial(self._does, one))  # fmt: skip
        except HarnessError as exc:
            return self._not_gone(one, exc.code)
        if result.nobody:
            return self._not_gone(one, result.ways[0].said)
        for way in result.ways:
            if way.alone:
                one.alone.append(f"The way `{way.name}`: {threads.one_line(way.alone, 200)}")  # fmt: skip
            if way.state == ways_go.UNASKED:
                one.asks[way.name] = threads.one_line(way.said, 600)
            if way.state == ways_go.NOT_GONE:
                one.notes.append(f"The way `{way.name}`, {way.state}: {threads.one_line(way.said, 160)}")  # fmt: skip
        if result.why:
            one.notes.append(f"The main ways were not compared: {result.why}")
        return [f"`{way.name}` fails now and didn't before: {threads.one_line(way.said, 160)}" for way in result.ways if way.state == ways_go.FAILS]  # fmt: skip

    def _not_gone(self, one: Run, why: str) -> list[str]:
        why = f"{_NOT_GONE}: {threads.one_line(why, 160).rstrip('.')}"
        if self.unseen:
            one.notes.append(f"{why}. {one.by} has sent it all the same.")
            return []
        one.unsure = True
        return [f"{why}. Whoever has looked themselves sends it with `harness live go --unseen`"]  # fmt: skip

    def _unseen(self, one: Run, why: str) -> list[str]:
        """A version that nobody has seen at work isn't a good one, and not a bad one either."""
        one.unsure = True
        return [f"{threads.one_line(why, 360).rstrip('.')}. It is tried again every {AWAY_S // 60} minutes, and said only once."]  # fmt: skip

    def _asks(self, one: Run) -> None:
        """Once. Whoever leads the project passes it on where the person has to say it, in words that they understand. The answer counts
        wherever it is given: by the command, on the desk, or on the ticket."""
        self._keeps(one, ASKS)
        if self.how.yes == PERSON:
            one.decision = _on_ticket(self.root, one)
            self._keeps(one)
        what = f"{one.commits} change{'s' * (one.commits != 1)}, the last one: {one.title}"  # fmt: skip
        yes = f"`harness live yes {one.key}`"
        if self.how.yes == PERSON:
            text = f"Ready to go live in {self.root.name}: {what}. Ask the person once, in one sentence: what they will see, and that nothing changes without their yes. Then {yes} or `harness live no {one.key} WHY`."  # fmt: skip
        else:
            text = f"Ready to go live in {self.root.name}: {what}. Yes: {yes}. No: `harness live no {one.key} WHY`. Without an answer it stays as it is."  # fmt: skip
        who_hears.matter(self.config.state, self._part(one), "LIVE", desk.clean(text, "the question", desk.LETTERS), kind=desk.WORD, folder=self.root)  # fmt: skip

    def _env(self, one: Run, place: str = "") -> dict[str, str]:
        return {"COMMIT": one.new, "LIVE": one.old, "PLACE": place}

    @staticmethod
    def _sees(one: Run, now: Seen) -> None:
        one.places, one.away = now.places, now.away
        one.had = sorted({*one.had} | {name for name, at in now.places.items() if at == one.new})  # fmt: skip

    def _by_hand(self, one: Run, now: Seen) -> dict[str, str]:
        """The places to which somebody has sent another version since this one was looked at first. It stays there. Of a place that was away
        then, nobody knows what it had. It is from somebody if it isn't in this version, or older than what was seen there last before this
        version. What this repository doesn't have can't be compared, so then the one before that counts."""
        found = {name: at for name, at in now.places.items() if at not in (one.old, one.new, one.was.get(name))}  # fmt: skip
        if found.keys() <= one.was.keys():
            return found
        before = [*itertools.takewhile(lambda x: x.id != one.id, runs(self.config, self.root))]  # fmt: skip

        def older(name: str, at: str) -> bool:
            then = (at for x in reversed(before) for at in (x.places.get(name), x.was.get(name)) if at)  # fmt: skip
            last = next(filter(None, (_commit(self.root, x) for x in then)), at)
            return last != at and _in(self.root, at, last)

        return {name: at for name, at in found.items() if name in one.was or not _in(self.root, at, one.new) or older(name, at)}  # fmt: skip

    def _refused(self, one: Run) -> str:
        """What a reader has said no to in this version by now. The checks take minutes, and the look at the machines most of one. A no against
        a yes counts as well, but whoever has sent it by hand has seen the one that was there before."""
        who_read.hears(self.config.state, now := time.time())
        since = between(self.root, one.old, one.new)
        said, _ = _said(self.config, self.root, one.old, since, now, one.new, self.how)  # fmt: skip
        no = [f"{x[:9]} {threads.one_line(its.title, 70)}" for x, its in said.items() if its.state == who_read.NO or its.state == who_read.LOOK and not (self.by_hand and its.words[0].at < one.at)]  # fmt: skip
        return f"{no[-1]}" + (f", and {len(no) - 1} more" if len(no) > 1 else "") + "." if no else ""  # fmt: skip

    def _goes(self, one: Run, *, told: bool = False) -> None:
        """`told`: that nobody could look at it has been said already."""
        if not (now := self._now_live(one)):
            self._stays(one, self._unseen(one, "Nobody can see what is live"), said=told)  # fmt: skip
            return
        if hand := self._by_hand(one, now):
            self._stays(one, [f"{_where(hand)}. Somebody has sent that by hand, so it stays. `harness live go` sends this one all the same."])  # fmt: skip
            return
        before = _looks(self.root, self.how, one, self._log(one))
        if no := self._refused(one):
            self._stays(one, [_REFUSED + no])
            return
        self._keeps(one, GOES)
        began = self.clock()

        def late() -> None:
            self._says(one, f"It has been going out for {LATE_S // 60} minutes and doesn't run yet. {self._last(one)}")  # fmt: skip

        said = call(self.how.put, self.root, self._env(one), self.how.limit_s, self._log(one), late, leaves=True)  # fmt: skip
        wait = max(30.0, min(LATE_S, LATE_S - (self.clock() - began))) if said.code == 0 else 0  # fmt: skip
        until = self.clock() + wait
        while not (there := self._there(one)) and self.clock() < until:
            self.sleep(5)
        if not there:
            now = self._now_live(one)
            if said.code == AGAIN and now and one.old in now.places.values():
                self._stays(one, self._unseen(one, said.last), said=told)
                return
            what = "nobody can see what is live" if not now else f"{now.commit[:9]} is live"  # fmt: skip
            one.why = f"It isn't running: {what}. `put` {self._how(said)}: {said.last}"
            if now and one.old in now.places.values() or not self.how.back:
                self._end(one, NOT_OUT)
                self._says(one, one.why)
            else:
                self._goes_back(one, [one.why])
            return
        one.seen_at = time.time()
        if said.code != 0:
            one.notes.append(f"`put` {self._how(said)}: {said.last}")
        one.known, one.missed = [*before.bad], [*one.away]
        self._keeps(one, WATCHED)
        self._watches(one, before)

    @staticmethod
    def _how(said: Said) -> str:
        return "was ended because it took too long" if said.code is None else f"ended with {said.code}"  # fmt: skip

    def _last(self, one: Run) -> str:
        text = self._log(one).read_text(errors="replace")[-4000:].splitlines()
        last = next((x for x in reversed(text) if x.strip()), "It has said nothing.")
        return f"The last it said: {threads.one_line(last, 160)}"

    def _there(self, one: Run) -> bool:
        """Whether it runs in at least one place. Where it doesn't is said of each one that answers."""
        if not (now := self._now_live(one)):
            return False
        self._sees(one, now)
        return one.new in now.places.values()

    def _watches(self, one: Run, before: Look) -> None:
        """For some minutes: does it still run, and is anything worse than before? Only what is bad twice counts."""
        began, unsure = self.clock(), ""
        for after in LOOKS if self.how.look else LOOKS[:1]:
            self.sleep(max(0.0, after - (self.clock() - began)))
            worse, unsure = self._bad_twice(one, before)
            if worse and not self._place_by_place(one, worse):
                self._goes_back(one, [*worse.values()])
                return
        said = " ".join(one.notes)
        stays = [name for name, at in one.places.items() if at != one.new and f" on {name}," not in said]  # fmt: skip
        one.why = f"It isn't on {', '.join(stays)}, which answers." if stays else ""
        self._end(one, LIVE)
        self._quiet(one)
        its = [x for x in one.notes if not x.startswith(_WENT)]
        self._still_open(one, [*one.steps, *its, *filter(None, (one.why, unsure, self._to_writers(one)))])  # fmt: skip

    def _bad_twice(self, one: Run, before: Look) -> tuple[dict[str, str], str]:
        worse, unsure = self._worse(one, before)
        if worse:
            self.sleep(SURE_S)
            again, unsure = self._worse(one, before)
            worse = {x: said for x, said in worse.items() if x in again}
        return worse, unsure

    def _worse(self, one: Run, before: Look) -> tuple[dict[str, str], str]:
        """What is worse with this version. A place to which somebody has sent another one by hand says nothing about it."""
        now = self._now_live(one)
        if not now:
            return {}, "Nobody could see whether it still runs."
        bad = dict[str, str]()
        if one.new not in now.places.values():
            bad["gone"] = f"It doesn't run any more: {now.commit[:9]} does."
        self._sees(one, now)
        its = _looks(self.root, self.how, one, self._log(one))
        one.steps = its.steps
        hand = self._by_hand(one, now)
        bad |= {x: said for x, said in its.bad.items() if x not in before.bad and _of_place(said, now.places) not in hand}  # fmt: skip
        return bad, its.unsure

    def _place_by_place(self, one: Run, worse: Mapping[str, str]) -> bool:
        """What only some places can't take goes back there, and the others keep it. False if that isn't how it is."""
        where = {_of_place(x, one.places) for x in worse.values()}
        if not where:
            return True
        rest = {name for name, at in one.places.items() if at == one.new} - where
        if "" in where or not rest or "PLACE" not in self.how.back or self._data(one):
            return False
        for place in sorted(where):
            its = [x for x in worse.values() if _of_place(x, one.places) == place]
            said = call(self.how.back, self.root, self._env(one, place), self.how.limit_s, self._log(one), leaves=True)  # fmt: skip
            now = self._now_live(one)
            if back := now and now.places.get(place) == one.old:
                one.places[place], one.had = one.old, [x for x in one.had if x != place]
            one.notes.append(f"{_WENT[0] if back else _WENT[1]} on {place}, the others keep it: {its[0]}" + ("" if back else f" ({said.last})"))  # fmt: skip
            self._says(one, one.notes[-1])
        return True

    def _data(self, one: Run) -> list[str]:
        """What it changes in how data is stored. Going back over that could lose what was written since."""
        out = calm_git.look(self.root, "diff", "--name-only", "--no-renames", one.old, one.new, "--")  # fmt: skip
        return [x for x in out.decode(errors="replace").splitlines() if _DATA.search(x)]

    def _goes_back(self, one: Run, why: Sequence[str]) -> None:
        """Everywhere, or only where this version runs if somebody has sent another one to some places. If it runs nowhere any more, somebody
        was faster, and nothing is taken back."""
        one.why = " ".join(why)
        self._drops()
        now = self._now_live(one)
        its = [name for name, at in now.places.items() if at == one.new] if now else []
        if now and not its:
            back = one.old in now.places.values()
            one.missed = [*now.away]
            self._end(one, BACK if back else NOT_OUT)
            again = f" It goes out again with a commit that says `Mends: {one.key}`." if back else ""  # fmt: skip
            self._says(one, f"{_where(now.places)}, and the harness has taken nothing back: somebody was faster, and that stays. Seen: {one.why}{again}")  # fmt: skip
            return
        hand = self._by_hand(one, now) if now else {}
        bars = f"Nothing more goes out by itself until a commit says `Mends: {one.key}` or takes it back."  # fmt: skip
        if data := self._data(one):
            self._end(one, NO_WAY)
            self._says(one, f"WORSE, and it changes stored data ({data[0]}), so it doesn't go back by itself. Decide now. {bars} Seen: {one.why}")  # fmt: skip
            return
        if not self.how.back:
            self._end(one, NO_WAY)
            self._says(one, f"WORSE, and the project names no way back. {bars} Seen: {one.why}")  # fmt: skip
            return
        if hand and "PLACE" not in self.how.back:
            self._end(one, NO_WAY)
            self._says(one, f"WORSE, and `back` would also take what somebody has sent by hand: {_where(hand)}. Decide now. {bars} Seen: {one.why}")  # fmt: skip
            return
        began, said = self.clock(), Said(0, "", "")
        for place in its if hand else [""]:
            last = call(self.how.back, self.root, self._env(one, place), self.how.limit_s, self._log(one), leaves=True)  # fmt: skip
            said = last if said.code == 0 else said
        while True:
            now = self._now_live(one)
            if (back := now and one.new not in now.places.values()) or self.clock() - began > LATE_S / 2:  # fmt: skip
                break
            self.sleep(5)
        if now:
            one.places, one.away, one.missed = now.places, now.away, [*now.away]
        took = f"{round(self.clock() - began)} s"
        self._end(one, BACK if back else NO_WAY)
        if back:
            self._says(one, f"Went back by itself in {took}, {one.old[:9]} runs again. Seen: {one.why} It goes out again with a commit that says `Mends: {one.key}`.")  # fmt: skip
        else:
            self._says(one, f"WORSE, AND IT COULD NOT GO BACK: `back` {self._how(said)}: {said.last} {bars} Seen: {one.why}")  # fmt: skip

    def _come_back(self, now: Seen) -> None:
        """Each place that was away and answers now gets what is live. One that was away while a version went back gives it back as well. If
        somebody has sent another version by hand meanwhile, to this place or to another one, nothing goes there by itself, and that is
        said once. The next version goes to all of them."""
        for one, place in _owed(self.how, runs(self.config, self.root)):
            if place not in now.places:
                continue
            forward = one.state == LIVE
            command, want = (self.how.put, one.new) if forward else (self.how.back, one.old)  # fmt: skip
            one = next(x for x in runs(self.config, self.root) if x.id == one.id)
            others = {name: at for name, at in now.places.items() if name not in one.missed}  # fmt: skip
            hand = self._by_hand(one, now) if forward else {}
            if forward and others and want not in others.values():
                hand = others | hand
            if forward:
                hand |= {name: at for name, at in others.items() if name in one.had and at == one.old}  # fmt: skip
            if hand and now.places[place] != want:
                its = "that" if place in hand else f"another one to {', '.join(hand)}"
                said = f"{self.root.name}: {place} was away, answers again and has {now.places[place][:9]}, not {want[:9]}. Somebody has sent {its} by hand, so {place} stays as it is until the next version goes out."  # fmt: skip
                who_hears.matter(self.config.state, f"{self._part(one)}.{place}", "LIVE", threads.one_line(said, desk.LETTERS), folder=self.root)  # fmt: skip
            elif forward and now.places[place] != want or not forward and now.places[place] == one.new:  # fmt: skip
                before = _looks(self.root, self.how, one, self._log(one))
                said = call(command, self.root, self._env(one, place), self.how.limit_s, self._log(one), leaves=True)  # fmt: skip
                there = self._now_live(one)
                if not there or place in there.away:
                    continue
                now.places[place] = there.places.get(place, "")
                if now.places[place] != want:
                    self._says(one, f"{place} was away, answers again, and still has {now.places[place][:9]}: {said.last}")  # fmt: skip
                elif forward:
                    self._sees(one, there)
                    worse, _ = self._bad_twice(one, before)
                    self._place_by_place(one, {x: said for x, said in worse.items() if _of_place(said, one.places) == place})  # fmt: skip
            one.missed = [x for x in one.missed if x != place]
            self._keeps(one)

    def _part(self, one: Run) -> str:
        return f"live.{self.folder.name}.{one.id}"

    def _quiet(self, one: Run) -> None:
        """What was said of it is over."""
        state = self.config.state
        who_hears.matter(state, self._part(one), "", "")
        if one.told:
            with suppress(*neighbours.broken()), desk.writing(state) as db:
                for thread in one.told:
                    desk.reports(db, f"{self._part(one)}.{thread}", None, {})
            one.told = []
            self._keeps(one)

    def _says(self, one: Run, text: str) -> None:
        """One line for the lead, and one for each thread that wrote something of it, while it can still do something."""
        head = f"{one.key}, {self.root.name} {one.new[:9]}: "
        said = threads.one_line(head + text, desk.LETTERS)
        state = self.config.state
        if not who_hears.matter(state, self._part(one), "LIVE", said, folder=self.root):
            print(f"Nobody could be told: {said}", file=sys.stderr)
        with suppress(*neighbours.broken(), TimeoutError):
            if not (here := threads.machine()):
                return
            who, at = self._writers(one, desk.world(state, here)), time.time()
            with desk.writing(state) as db:
                for to in who:
                    desk.reports(db, f"{self._part(one)}.{to[1]}", to, {"LIVE": (said, at)})  # fmt: skip
            one.told = sorted(thread for _, thread in who)
            self._keeps(one)
            desk.spread(state, at)

    def _writers(self, one: Run, world: desk.World) -> set[Address]:
        """Whoever has handed in something of it, on any machine, and whoever made a commit of it here, wherever they are now. Whoever has taken
        over their desk wrote none of it. A join is nobody's work."""
        its = between(self.root, one.old, one.new)
        known = readings.known(self.config.state, world, time.time())
        handed = [(x.tip, x.sender) for x in world.lines if x.ready and x.tip]
        handed += [(x.tip, x.writer) for x in known.readings]
        full = who_has.commits_of(self.root, [tip for tip, _ in handed])
        who = {by for commit, (_, by) in zip(full, handed, strict=True) if commit in its}  # fmt: skip
        own = [id_ for id_, commit in its.items() if len(commit.parents) < 2]
        made = who_made.threads_of(self.root, own[-50:], 5).values()
        who |= {(world.here, thread) for thread in made if thread}
        return {threads.follow(world.moves, by) for by in who}

    def _to_writers(self, one: Run) -> str:
        """Its writers read once what nobody had asked for, with the old and the new line. What is left for the lead: nothing, unless none of
        them can be reached."""
        if not one.asks:
            return ""
        state, now, here = self.config.state, time.time(), threads.machine()
        rows = [f"The way `{name}`: {said}" for name, said in one.asks.items()]
        with suppress(*neighbours.broken(), TimeoutError):
            world = desk.world(state, here)
            who = sorted(x for x in self._writers(one, world) if who_hears.reach(world, x).how in (who_hears.STEP, who_hears.WAKE))  # fmt: skip
            text = "\n".join(
                [
                    f"{one.key}, {self.root.name} {one.new[:9]}, is live, and something of yours is in it. On the main ways something else comes out now, and no commit and no ticket asks for it:",
                    *(f"- {row}" for row in rows),
                    f"Did you mean that? Then there is nothing to do: the next version is compared with this one. If not, repair it today. If it isn't from you, {f'leave it: {len(who) - 1} more who wrote something of this version read the same' if len(who) > 1 else 'tell your lead'}.",
                    f"To see all of it: `harness ways run {' '.join(one.asks)} --old {one.old[:12]} --new {one.new[:12]}`.",
                ]
            )
            if [x for x in who if older_told.sends(state, world, x, f"live {one.id}", text, now)]:  # fmt: skip
                return ""
        return f"Nobody who wrote it can be reached, and nobody has asked for this: {' '.join(rows)}"

    def _still_open(self, one: Run, said: Sequence[str]) -> None:
        """What is left to do or to know although it is live. That can wait, so it is one line on the desk of the lead, and the next version
        takes its place."""
        state, now = self.config.state, time.time()
        with suppress(*neighbours.broken()):
            if not (here := threads.machine()):
                return
            lead = who_hears.belongs(desk.world(state, here), desk.works_in(self.root))
            text = threads.one_line(f"{self.root.name} {one.new[:9]} is live. Still to do or to know: {'. '.join(x.rstrip('.') for x in said)}.", desk.LETTERS)  # fmt: skip
            with desk.writing(state) as db:
                desk.reports(db, f"live.{self.folder.name}", lead, {"LIVE": (text, now)} if said else {})  # fmt: skip
            desk.spread(state, now)


def mine(config: paths.HarnessPaths, how: Plan) -> bool:
    """Whether this is the machine that brings it out. Two at once would both do it, so it is the one that the project names, or else
    the one that keeps the commits of all."""
    from harness_core import shared

    if how.on:
        return how.on == neighbours.name_here(config.state)
    place = shared.place(config)
    return place is None or place.here


def look(state: Path, world: desk.World, now: float) -> None:
    """Once a minute, from the look that runs anyway. It begins a run where the main line or the word of a reader is new."""
    from harness_core import landing, older

    config = paths.resolve()
    for root in {*older.repositories(state).values()}:
        with suppress(HarnessError, OSError):
            if how := _goes_live(root):
                landing.begins(config, root, now)
                if mine(config, how):
                    if how.put:
                        due(config, root, how, world, now)
                    landing.due(config, root, now)


def hears(state: Path, now: float) -> None:
    """Another machine has just brought something. A yes among it puts its piece on the main line right away, because a look takes a minute and
    more, and begins only every other one. Each yes is asked for once on this machine. What goes wrong here the next look does."""
    from harness_core import landing, neighbours_list, older, readings

    broken = (*neighbours.broken(), LookupError, TypeError)
    config, roots = paths.resolve(), set[Path]()
    with suppress(*broken):
        with neighbours.opened(state) as db:
            said = neighbours_list.parts(db, neighbours_list.THREADS) if db else []
        rows = (x for one in said for x in one.said.get("readings", {}).get("readings", ()))  # fmt: skip
        yes = {x["id"] for x in rows if x["state"] == readings.GO}
        heard = files.ensure_private_dir(config.ensure_state_dir(config.state) / "live", base=config.state) / "heard.json"  # fmt: skip
        if yes - {*cast(Row, files.read_state(heard, default={"yes": []}))["yes"]}:  # fmt: skip
            files.atomic_write(heard, json.dumps({"yes": sorted(yes)}).encode())
            roots = {*older.repositories(state).values()}
    for root in roots:
        with suppress(*broken):
            if (how := _goes_live(root)) and mine(config, how):
                # harness: allow-loop-io the few projects that go live by themselves, once for each yes
                landing.due(config, root, now)


def goes_by_itself(how: Plan) -> bool:
    """Whether a yes is enough here: the harness brings it out, or merges its pull request at GitHub."""
    return bool(how.put and how.seen) or how.line.startswith(REMOTE)


def _goes_live(root: Path) -> Plan | None:
    """How this project goes live by itself, if it says that."""
    file = root / ".harness.toml"
    if not file.is_file() or b"[live]" not in file.read_bytes():
        return None
    how = plan(root)
    return how if goes_by_itself(how) else None


def due(config: paths.HarnessPaths, root: Path, how: Plan, world: desk.World, now: float) -> None:  # fmt: skip
    """Begin where something has changed. While somebody is at work this look doesn't count, because they may end without taking what is new."""
    last = store(config, root).with_name(_LOOKED)
    before = cast(Row, files.read_state(last, default={}))
    for one in runs(config, root):
        if one.state == ASKS and not one.yes:
            _hears(config, root, world, one)
    open_ = [one for one in runs(config, root) if one.state in OPEN]
    signs = {"tip": _line(root, how), "words": max((w.at for w in who_read.known(config.state, now)[0]), default=0), "yes": [one.id for one in open_ if one.yes]}  # fmt: skip
    stuck = [one for one in open_ if one.state != ASKS and now - one.at > LATE_S]
    later = any(one.state == LIVE and one.later < len(LATER_S) and now - one.seen_at >= LATER_S[one.later] for one in [x for x in runs(config, root) if x.seen_at][-1:])  # fmt: skip
    unsure = any(one.state == NOT_OUT and one.unsure for one in runs(config, root)[-1:])
    asks_s = AWAY_S if unsure or _owed(how, runs(config, root)) else 3600
    if before.get("signs") == signs and not stuck and not later and now - before.get("at", 0) < asks_s:  # fmt: skip
        return
    if busy(last.with_name("one.lock")):
        if not busy(last.with_name(_NEXT_LOCK)) and coming(config, root, how, now):
            begin(root, ahead=True)
        return
    files.atomic_write(last, json.dumps({"signs": signs, "at": now}).encode())
    begin(root)


def busy(lock: Path) -> bool:
    try:
        with files.exclusive_lock(lock, timeout_s=0):
            return False
    except HarnessError as exc:
        if exc.code not in ("state_lock_busy", "state_lock_reentrant"):
            raise
        return True


def begin(root: Path, *, ahead: bool = False, lands: bool = False) -> None:
    """Start it as a program of its own, which goes on when whoever has begun it is gone. Where there is a service manager it's a
    service, so that the project's commands have the same surroundings whoever has said yes."""
    call_ = [sys.executable, "-m", "harness_cli", "live", "--workspace", str(root), "go", "--by-itself", *["--ahead"] * ahead, *["--lands"] * lands]  # fmt: skip
    if manager := shutil.which("systemd-run"):
        names = [f"--setenv={k}={v}" for k in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "T3CODE_HOME") if (v := os.environ.get(k))]  # fmt: skip
        env = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", **os.environ}
        unit = [f"--unit=harness-live-{own_changes.identity(root)[:12]}{'-next' * ahead}{'-lands' * lands}", f"--working-directory={root}", f"--property=RuntimeMaxSec={processes.APART_S}"]  # fmt: skip
        with suppress(OSError, subprocess.SubprocessError):
            if not subprocess.run([manager, "--user", "--quiet", "--collect", *unit, *names, "--", *call_], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20).returncode:  # fmt: skip
                return
    processes.apart(call_)


def cut(root: Path, base: str, tip: str, found: Collection[str]) -> str:
    """Which part of a piece could go out now, although a reader has said no to it twice: the commits that no finding is about and that
    share no file with those. Empty if there is none, or if a finding names no file."""
    all_ = {
        id_: {*one.files} for id_, one in between(root, base, tip).items() if one.files
    }
    files_ = {file for its in all_.values() for file in its}
    bad = set[str]()
    for one in found:
        named = {file for file in files_ for at in _NAMED.findall(one) if file == at or file.endswith(f"/{at}")}  # fmt: skip
        if not named:
            return ""
        bad |= named
    stays = set[str]()
    while more := {id_ for id_, its in all_.items() if id_ not in stays and its & bad}:
        stays |= more
        bad |= {file for id_ in more for file in all_[id_]}
    goes = [id_ for id_ in all_ if id_ not in stays]
    if not goes or not any(Path(file).suffix not in _LOOKS_ONLY for id_ in goes for file in all_[id_]):  # fmt: skip
        return ""
    names = ", ".join(id_[:9] for id_ in goes[:4]) + (f" and {len(goes) - 4} more" if len(goes) > 4 else "")  # fmt: skip
    return f"The second no. {len(goes)} of {len(all_)} commits could go out now: {names}. No finding is about them, and they share no file with the others. Say yes and the writer hands in just these, with nothing added, and the rest becomes a piece of its own."


def _on_ticket(root: Path, one: Run) -> str:
    """The same question on the newest ticket that this version names, where the person has buttons for it. Empty if there is none."""
    from harness_core import colophon_tickets

    its = between(root, one.old, one.new)
    keys = [key for x in its.values() for key in colophon_tickets.ISSUE_KEY_RE.findall(x.text) if not key.startswith("LIVE-")]  # fmt: skip
    if not keys:
        return ""
    titles = [threads.one_line(x.title, 90) for x in its.values() if x.files][-3:]
    text = f"May this go live in {root.name}? {'; '.join(titles)}. Until you say yes, everything stays as it is."  # fmt: skip
    with suppress(HarnessError):
        said = colophon_tickets.call(["decision", "request", keys[-1], "--question", text, "--choice", _SAY_YES, "--choice", _SAY_NO, "--idempotency-key", one.key, "--json"])  # fmt: skip
        return str(cast(Row, said).get("id", ""))
    return ""


def _answered(world: desk.World, part: str, one: Run) -> tuple[str, str]:
    """What was said to the question that is open, and by whom."""
    if one.decision:
        from harness_core import colophon_tickets

        with suppress(HarnessError):
            said = cast(Row, colophon_tickets.call(["decision", "view", one.decision, "--json"], timeout=8))  # fmt: skip
            if said.get("state") == "answered":
                return str(said.get("answer") or ""), "the person, on the ticket"
    here = threads.machine()
    for ask in world.asks:
        if ask.sender == (here, part) and ask.kind == desk.WORD and (text := world.mark(ask.id).said):  # fmt: skip
            return text, "the lead, on the desk"
    return "", ""


def _hears(config: paths.HarnessPaths, root: Path, world: desk.World, one: Run) -> None:
    part = f"live.{store(config, root).parent.name}.{one.id}"
    text, who = _answered(world, part, one)
    if _YES.match(text):
        answer(config, root, one.key, who)
    elif _NO.match(text):
        answer(config, root, one.key, who, threads.one_line(text, 200))


def answer(config: paths.HarnessPaths, root: Path, key: str, who: str, no: str = "") -> Run:  # fmt: skip
    """The yes or the no to the version that waits for one."""
    found = [one for one in runs(config, root) if one.state == ASKS and key in ("", one.key, one.id)]  # fmt: skip
    if not found:
        raise HarnessError("live_nothing_asked")
    one = found[-1]
    if no:
        one.why, one.state, one.ended = f"{who} said no: {no}", NOT_OUT, time.time()
    else:
        one.yes = who
    _keep(config, root, one)
    who_hears.matter(config.state, f"live.{store(config, root).parent.name}.{one.id}", "", "")  # fmt: skip
    return one


def shown(config: paths.HarnessPaths, root: Path, now: float) -> tuple[Row, list[str]]:  # fmt: skip
    """Five lines: what is live, what is ready, what is on its way, what went back, and what waits and why."""
    from harness_core import landing

    how = plan(root)
    all_ = runs(config, root)
    log = store(config, root).with_name(f"asked-{token_hex(3)}.log")
    try:
        its = places(root, how, log)
        trouble = ""
    except Unseen as exc:
        its, trouble = Seen({}, {}), exc.said
    finally:
        log.unlink(missing_ok=True)
    old = its.commit
    since = next((one for one in reversed(all_) if one.new == old and one.seen_at), None)  # fmt: skip
    title = since.title if since else ""
    if not title and _commit(root, old):
        title = calm_git.look(root, "log", "-1", "--no-merges", "--format=%s", old, missing=True).decode(errors="replace").strip()  # fmt: skip
    found = ready(config, root, how, old, now)
    found = found._replace(waits=(*landing.Lands(config, root).kept.get("waits", ()), *found.waits))  # fmt: skip
    going = next((one for one in reversed(all_) if one.state in OPEN), None)
    follows = next((one for one in reversed(all_) if one.state in NEXT and one.old == (going.new if going else old)), None)  # fmt: skip
    way = [one for one in (going, follows) if one]
    back = next((one for one in reversed(all_) if one.state in (BACK, NO_WAY, NOT_OUT)), None)  # fmt: skip
    goes = between(root, old, way[-1].new) if way and old else {}
    more = [one for one in found.commits if one not in goes]
    where = [f"{name} has {at[:9]}" for name, at in its.places.items() if at != old]
    where += [f"{name} is away" for name in its.away]
    live = f"{old[:9]} {threads.one_line(title, 70)}" if old else f"nobody can see it: {trouble}"  # fmt: skip
    lines = [
        f"Live:       {live}"
        + (f", since {who_read.clock(since.seen_at)}" if since else "")
        + (f" ({', '.join(where)})" if where else ""),
        f"Ready:      {found.commit[:9]}, {len(more)} on the main line"
        + (" after what is on its way" if way else "")
        + (
            f". It didn't get out, so it goes again {f'every {AWAY_S // 60} minutes' if tried.unsure else 'with the next commit'}, or by `harness live go`"
            if (tried := _tried(all_, found.commit))
            else ""
        )
        if found.commit and more
        else f"Ready:      nothing{' more' if way else ''}. {found.behind} on the main line and not live",
        "On its way: "
        + (
            ". Then ".join(
                f"{one.key} {one.new[:9]} {one.title}, {one.does or one.state} since {who_read.clock(one.since or one.at)}"
                for one in way
            )
            or "nothing"
        ),
        f"Not live:   {back.key} {back.new[:9]}, {back.state} {who_read.clock(back.ended)}: {threads.one_line(back.why, 160)}"
        if back
        else "Not live:   nothing went back",
        f"Waits:      {'; '.join(found.waits[:2])}{f' And {len(found.waits) - 2} more.' if len(found.waits) > 2 else ''}"
        if found.waits
        else "Waits:      nothing",
    ]
    return {
        "live": old,
        "places": its.places,
        "away": its.away,
        "ready": found._asdict(),
        "runs": [asdict(one) for one in all_[-20:]],
    }, lines
