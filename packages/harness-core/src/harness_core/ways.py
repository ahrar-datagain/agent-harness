"""The main ways of a program, gone on the old and on the new version: what is different, and had anybody asked for that?

A project names three to twenty ways in `[ways]` of its `.harness.toml`, each one command that goes the whole way and leaves in `$OUT`
what came out. Nobody writes down what is right: the version that is live says it. It goes each way twice, and where it differs from
itself is noise (`ways_compare`). What else is different has to come a second time, in a second pair of runs. Only then a model gets
it, together with what was asked for, and says whether somebody wanted that. The words it rests on have to stand there letter by letter.

Each version lies in a clean folder of its own and gets an empty home, so nothing here reaches a checkout, a live system or what
another run has left. All of it is gone afterwards."""

import math
import os
import re
import shutil
import subprocess
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    ask,
    calm_git,
    colophon_tickets,
    content,
    files,
    inbox,
    machines,
    neighbours,
    paths,
    room,
    ways_away,
    ways_go,
    ways_pictures,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.run_service import Purpose, Stop
from harness_core.ways_compare import EMPTY, Difference
from harness_core.ways_go import (
    ASKED,
    BUILD,
    FAILED,
    FAILS,
    NOT_GONE,
    SAME,
    START,
    TIME,
    UNASKED,
    WIDE,
    WORKS,
    Place,
    Plan,
    Task,
    Way,
)

BAD: Final = frozenset({UNASKED, FAILS})
ROOM: Final = "room"
MOST: Final = 20
KEPT_S: Final = 90 * 86_400
LINES: Final = 40
"""So many differences of one way are kept with a run. The rest is counted."""
LONG: Final = 300
"""So much of a name and of a reason is kept. What came out is shorter already (`ways_compare.CUT`)."""

_NAME: Final = re.compile(r"[a-z0-9][a-z0-9_-]{0,40}")
_TIME: Final = re.compile(r"(\d+)\s*([smh])")
_TICKET: Final = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d+\b")
NO_MORE: Final = "is no way any more in the new version"
ELSEWHERE: Final = 3
"""So many other machines are asked before this one, which may have what they lack: two that agree, and one that can't say anything."""
PATIENCE_S: Final = 900
"""So long they stand in line at the other machines. After that they go here."""
AGAIN_S: Final = 600
"""For a second look nobody waits longer than this. Without it the first one counts."""
HERE: Final = "this machine"


@dataclass
class Result:
    old: str
    new: str
    live: str
    ways: list[Way] = field(default_factory=list[Way])
    why: str = ""
    """Why nothing was compared. Empty if it was."""
    seconds: float = 0
    tokens: int = 0
    on: str = ""
    """The other machine that went the ways, or why none did although there are some."""
    here: str = ""
    pictures: dict[str, Any] = field(default_factory=dict[str, Any])

    @property
    def nobody(self) -> bool:
        """Not one way could be gone, on any machine that was asked. So nobody has looked at this version."""
        its = [one for one in self.ways if NO_MORE not in one.notes]
        return bool(its) and all(one.state in (FAILED, NOT_GONE) for one in its)

    @property
    def good(self) -> bool:
        """Nothing in the way of going live. What nobody could go or compare is not good either."""
        return not self.why and all(one.state not in BAD and one.state != NOT_GONE for one in self.ways)  # fmt: skip


def _wrong(key: str, reason: str) -> HarnessError:
    return workspace_policy.invalid(".harness.toml", f"ways.{key}" if key else "ways", reason)  # fmt: skip


def plan(table: Mapping[str, Any]) -> Plan:
    """What stands in `[ways]`. A word in `needs` has to be one that a machine can say of itself, or nobody would ever go there."""
    ways: dict[str, str] = {}
    its: dict[str, Any] = {}
    pictures: list[str] = []
    for key, value in table.items():
        if key == "pictures" and isinstance(value, list):
            pictures = cast(list[str], value)
        elif key == ROOM and isinstance(value, dict):
            its = cast(dict[str, Any], value)
        elif not isinstance(value, str) or not value.strip():
            raise _wrong(key, "expected_command")
        elif key not in (START, BUILD):
            if not _NAME.fullmatch(key):
                raise _wrong(key, "expected_short_name")
            ways[key] = value
    if not all(isinstance(name, str) and name in ways for name in cast(list[object], pictures)):  # fmt: skip
        raise _wrong("pictures", "expected_names_of_ways_with_invented_data")
    if len(ways) > MOST:
        raise _wrong("", "more_than_twenty")
    cores, memory, limit = its.get("cores", 2), its.get("memory", 4), its.get("limit", "10m")  # fmt: skip
    needs = its.get("needs", [])
    if not isinstance(needs, list) or not all(isinstance(one, str) and room.WORD.fullmatch(one) for one in cast(list[object], needs)):  # fmt: skip
        raise _wrong(f"{ROOM}.needs", "expected_words_of_small_letters_digits_and_dashes")  # fmt: skip
    if set(its) - {"cores", "memory", "limit", "needs", "wait"} or type(cores) is not int or cores < 1 or not isinstance(memory, (int, float)) or memory <= 0:  # fmt: skip
        raise _wrong(ROOM, "expected_cores_memory_limit")

    def seconds(name: str, said: object) -> int:
        if not (at := _TIME.fullmatch(str(said))):
            raise _wrong(f"{ROOM}.{name}", "expected_time")
        return int(at[1]) * {"s": 1, "m": 60, "h": 3600}[at[2]]

    return Plan(ways, table.get(START, ""), table.get(BUILD, ""), cores, float(memory), seconds("limit", limit), cast(list[str], needs), seconds("wait", its["wait"]) if "wait" in its else math.inf, pictures)  # fmt: skip


def named(root: Path) -> Plan:
    """The ways that this checkout names. A worktree can have others than the main checkout, which holds for all other settings."""
    with suppress(OSError, tomllib.TOMLDecodeError):
        if table := tomllib.loads((root / ".harness.toml").read_text()).get("ways"):
            return plan(table)
    return plan(workspace_policy.load_section(root, "ways"))


def commit_of(root: Path, name: str) -> str:
    if name.startswith("-"):
        return ""
    with suppress(HarnessError):
        said = calm_git.look(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")  # fmt: skip
        return said.decode().strip()
    return ""


def live(root: Path) -> tuple[str, str]:
    """The commit that is live, and how that is known. Where the project says how to see it, nothing else counts."""
    from harness_core import live as live_

    if workspace_policy.load_section(root, "live").get("seen"):
        return live_.seen(root), "live"
    for name in ("HEAD", "main", "master"):
        if commit := commit_of(root, f"refs/remotes/origin/{name}"):
            return commit, "main line at origin"
    raise HarnessError("ways_no_old")


class Wish(NamedTuple):
    words: str
    """What somebody asked for, in their words."""
    commits: list[tuple[str, str]]
    """The commits that only the new version has: which, and what they say."""
    undone: list[str]
    """The first lines of those that only the old one has."""
    cut: bool = False
    """There are older commits whose words nobody has read."""

    def where(self, copy: str) -> str | None:
        """Where the copy stands. None if it stands nowhere."""
        if _plain(copy) in _plain(self.words):
            return ""
        return next((c[:9] for c, said in self.commits if _plain(copy) in _plain(said)), None)  # fmt: skip


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[`*_“”\"']", "", text).lower().split())


def _asked(root: Path, old: str, new: str, words: str) -> Wish:
    def log(since: str, to: str) -> list[tuple[str, str]]:
        raw = calm_git.look(root, "log", "--no-merges", f"--max-count={_COMMITS + 1}", "--format=%H%n%B%x00", f"{since}..{to}")  # fmt: skip
        rows = [one.strip().partition("\n") for one in raw.decode(errors="replace").split("\0")]  # fmt: skip
        return [(commit, _message(said)) for commit, _, said in rows if commit]

    commits = log(old, new)
    if not words:
        words = _tickets(root, "\n".join(said for _, said in commits))
    undone = [said.split("\n")[0] for _, said in log(new, old)]
    return Wish(words, commits[:_COMMITS], undone, len(commits) > _COMMITS)


def _message(said: str) -> str:
    return re.sub(r"(?im)^(co-authored-by|signed-off-by):.*$", "", said).strip()


def _tickets(root: Path, text: str) -> str:
    """The words of the tickets that the commits name, where this project has tickets."""
    out: list[str] = []
    with suppress(HarnessError, OSError, subprocess.SubprocessError):
        if not colophon_tickets.read_workspace_config(root):
            return ""
        for key in list(dict.fromkeys(_TICKET.findall(text)))[:5]:
            issue = colophon_tickets.view_issue(key) or {}
            said = [str(issue.get(part) or "") for part in ("title", "description")]
            out.append(f"{key}: {' '.join(said)[:1500]}")
    return "\n".join(out)


def export(root: Path, commit: str, to: Path) -> None:
    packed = to.with_suffix(".tar")
    env = calm_git.environment(root)
    repository.git(root, "archive", "--format=tar", f"--output={packed}", commit, env=env)  # fmt: skip
    ways_go.unpack(packed, to)


def remove(folder: Path) -> None:
    def again(act: Callable[[str], object], path: str, _error: BaseException) -> None:
        """Some programs leave folders that nobody may write to."""
        with suppress(OSError):
            os.chmod(os.path.dirname(path), 0o700)
            os.chmod(path, 0o700)
            act(path)

    shutil.rmtree(folder, onexc=again)


class _Folder:
    """One folder for all of a run. Its lock says that somebody is at work in it: one without is left over, and goes."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.all = files.ensure_private_dir(config.state / "ways" / "now", base=config.state)  # fmt: skip
        for old in self.all.iterdir():
            with suppress(HarnessError, OSError):
                if old.is_dir():
                    with files.exclusive_lock(self.all / f".{old.name}", timeout_s=0):
                        remove(old)
                    self.unlock(old)
        self.path = self.all / token_hex(4)
        self.lock = self.all / f".{self.path.name}"

    def __enter__(self) -> Path:
        self.held = files.exclusive_lock(self.lock, timeout_s=5)
        self.held.__enter__()
        self.path.mkdir(mode=0o700)
        return self.path

    def __exit__(self, *_: object) -> None:
        with suppress(FileNotFoundError):
            remove(self.path)
        self.held.__exit__(None, None, None)
        self.unlock(self.path)

    def unlock(self, folder: Path) -> None:
        for rest in self.all.glob(f".{folder.name}*"):
            rest.unlink(missing_ok=True)


def run(
    root: Path,
    old: str = "",
    new: str = "HEAD",
    wish: str = "",
    *,
    only: Sequence[str] = (),
    keep: Path | None = None,
    stop: Stop | None = None,
    purpose: Purpose = "hand-in",
    tell: Callable[[str], None] = lambda _text: None,
) -> Result:
    """Whether what people do with this program is the same in `new` as in `old`, or whoever asked for `wish` wanted it otherwise.

    Without `old` it is what is live, and without `wish` the tickets that the commits name. `keep` is a new folder for what came
    out, for whoever wants to look. `tell` hears what it waits for and where it goes.

    They go on another machine if one has room, and otherwise here. What fails or is different there without a wish counts only when
    a second machine says the same (`_settled`)."""
    began, config = time.monotonic(), paths.resolve()
    here, how = (commit_of(root, old), "") if old else live(root)
    there = commit_of(root, new)
    if not here or not there:
        raise HarnessError("ways_no_commit")
    result = Result(here, there, how)
    if here == there:
        result.why = "Both are the same commit, so there is nothing to compare."
        return result
    plans = {"old": version(root, here), "new": version(root, there)}
    before, after = plans["old"].ways, plans["new"].ways
    names = [name for name in after if not only or name in only]
    if unknown := set(only) - set(after):
        result.why = f"The new version has no way called {', '.join(sorted(unknown))}."
    elif not names:
        result.why = "The new version names no ways."
    else:
        allowed = set(plans["old"].pictures) & set(plans["new"].pictures) & set(names)
        if allowed:
            allowed.intersection_update(named(root).pictures)
        for which, one in plans.items():
            if one.pictures:
                plans[which] = one._replace(pictures=sorted(allowed))
        task = Task(plans, (here, there), names)
        looks = _Looks(config, root, wish, result, stop or Stop(), purpose, tell)
        looks.go(task, keep)
        if looks.stop.is_set():
            result.ways, result.why = [], "Somebody ended it."
        elif not only:
            result.ways += [Way(name, SAME, "", notes=[NO_MORE]) for name in before if name not in after]  # fmt: skip
    result.seconds = round(time.monotonic() - began, 1)
    _note(config, root, result)
    return result


class _Looks:
    """One machine after another goes the ways, each time only those of which nobody knows yet what to think."""

    def __init__(self, config: paths.HarnessPaths, root: Path, wish: str, result: Result, stop: Stop, purpose: Purpose, tell: Callable[[str], None]) -> None:  # fmt: skip
        self.config, self.root, self.wish, self.result = config, root, wish, result
        self.stop, self.tell = stop, tell
        self.purpose: Purpose = purpose
        self.told = ""
        self.wants: Wish | None = None
        """What was asked for. Nobody looks it up before something is different."""
        self.judged: dict[tuple[str, Difference], Verdict] = {}
        """What was said of a difference of a way that is the same letter by letter."""

    def go(self, task: Task, keep: Path | None) -> None:
        found = {name: list[tuple[str, Way]]() for name in task.names}
        been = list[str]()
        open_ = [*found]
        for turn in range(ELSEWHERE + 1):
            here = turn == ELSEWHERE
            if here and machines.HERE in been:
                break
            if turn and self.result.pictures:
                done = self.result.pictures.get("counts", {})
                task = replace(task, plans={side: p._replace(pictures=sorted(set(p.pictures) - done.keys())) for side, p in task.plans.items()})  # fmt: skip
            on, ways = self._one(_part(task, open_), keep / str(turn) if keep and turn else keep, been, here)  # fmt: skip
            if self.stop.is_set():
                return
            if not ways:
                break
            ways = [way for way in ways if way.name in open_]
            self._think(ways)
            for way in ways:
                found[way.name].append((on, way))
            open_ = [name for name in open_ if _settled(found[name]) is None]
            if here or not open_:
                break
            been.append(on or machines.HERE)
            if on:
                self._say(f"go once more, because of `{open_[0]}` on {on}")
        those = dict.fromkeys(on for its in found.values() for on, _ in its)
        self.result.on = " and ".join(on or HERE for on in those) if any(those) else ""
        self.result.ways = [_settled(its) or _last(its) for its in found.values()]

    def _say(self, text: str) -> None:
        if text != self.told:
            self.told = text
            self.tell(f"the main ways {text}")

    def _one(self, task: Task, keep: Path | None, been: Sequence[str], here: bool) -> tuple[str, list[Way]]:  # fmt: skip
        """Which other machine has gone them, or none if it was this one, and how each came out. Nothing if nobody could who hasn't yet."""

        def brought(on: str, ways: list[Way]) -> tuple[str, list[Way]]:
            if task.plans["new"].pictures and ways and not self.stop.is_set() and (folder / "back").is_dir():  # fmt: skip
                ways_pictures.keep(folder / "back", record_path(self.config, self.root), self.result.pictures)  # fmt: skip
            return on, ways

        own, began = task.plans["new"].wait_s, time.monotonic()
        with _Folder(self.config) as folder:
            if not here:
                wait = min(AGAIN_S if been else PATIENCE_S, own)
                away = ways_away.go(self.root, task, folder, been=been, wait=wait, keep=keep, purpose=self.purpose, stop=self.stop, tell=self._say)  # fmt: skip
                self.result.here = self.result.here or away.why
                if away.on or self.stop.is_set() or machines.HERE in been:
                    return brought(away.on, away.ways)
            place = Place(
                env=ways_go.environment(Path.home()),
                stop=self.stop,
                wide=WIDE if (os.cpu_count() or 1) >= 6 else 1,
                config=self.config,
                purpose=self.purpose,
                wait=AGAIN_S if been else 3600,
                waits=lambda why: self._say(f"wait for room here ({why})" if why else f"are gone here, started without room after {neighbours.since(own) if own >= 60 else f'{own:.0f} s'}" if place.late else "are gone here"),
                patience=own,
                idle=began,
            )  # fmt: skip
            for name, commit in zip(task.plans, task.commits, strict=True):
                export(self.root, commit, folder / name)
            gone = ways_go.go(folder, task, place)
            if keep and gone.trips:
                ways_go.keep(gone.trips, keep)
            return brought("", gone.ways)

    def _think(self, ways: Sequence[Way]) -> None:
        """Whether somebody wanted what is different. What was said of it on one machine isn't asked again on the next, and holds for no
        other one, however alike: 100 that became 105 can be wanted, and 100 that became 99,999 beside it not. Where no model
        could say anything, the next machine asks again."""

        def at(way: Way, one: Difference) -> tuple[str, Difference]:
            """How often it occurs changes nothing about it."""
            return way.name, one._replace(times=1)

        if new := [(way, one) for way in ways for one in way.differences if at(way, one) not in self.judged]:  # fmt: skip
            self.wants = self.wants or _asked(self.root, self.result.old, self.result.new, self.wish)  # fmt: skip
            verdicts, tokens = _judge(new, self.wants)
            self.result.tokens += tokens
            self.judged |= {at(*one): said for one, said in zip(new, verdicts, strict=True)}  # fmt: skip
        for way in ways:
            if not way.differences:
                continue
            if self.wants and self.wants.cut:
                way.notes.append(f"only the words of the newest {_COMMITS} commits were read")  # fmt: skip
            way.verdicts = [self.judged[at(way, one)] for one in way.differences]
            _sum_up(way)
        self.judged = {one: said for one, said in self.judged.items() if said[0] != NOBODY}  # fmt: skip


def _part(task: Task, names: Sequence[str]) -> Task:
    """Only these ways. Where a program has to run they go one after another, and one can rest on what another has done."""
    if any(one.start for one in task.plans.values()):
        return task
    return Task(task.plans, task.commits, [*names])


def _settled(looks: Sequence[tuple[str, Way]]) -> Way | None:
    """What counts of all that the machines have said of a way. None as long as one more has to be asked.

    A program that is broken is broken everywhere. So where nothing is wrong on one machine, the others lack something, or somebody else
    keeps them busy. And what is wrong counts when two of them say the same, on which the old version could be gone. That one
    machine was only busy is no news. What it puts out is another matter."""
    if fine := next((way for _, way in looks if not way.stuck and way.state != UNASKED), None):  # fmt: skip
        for on, way in looks:
            if way is not fine and way.state not in (SAME, ASKED):
                said = f"{way.state} on {on or HERE}, and not on another machine: {way.said}"  # fmt: skip
                if way.state == FAILS or any(one.file != TIME for one in _unwanted(way, NOT_MEANT, OPEN)):  # fmt: skip
                    fine.alone = fine.alone if way.state != FAILS and fine.alone else said  # fmt: skip
                fine.notes += [said] if said not in fine.notes else []
        return fine
    for state in (FAILS, UNASKED, WORKS):
        same = [way for _, way in looks if way.state == state]
        if state == UNASKED:
            for i, way in enumerate(same):
                kinds = {one.kind for other in same[i + 1 :] for one in _unwanted(other)}  # fmt: skip
                if both := {one.kind for one in _unwanted(way)} & kinds:
                    return _only(way, both)
        elif len(same) > 1:
            return same[0]
    return None


def _unwanted(way: Way, *kinds: str) -> list[Difference]:
    """What of it is wrong, of all that is different."""
    if way.state != UNASKED:
        return []
    kinds = kinds or (NOT_MEANT, OPEN, NOBODY)
    return [one for one, (is_, _) in zip(way.differences, way.verdicts, strict=True) if is_ in kinds]  # fmt: skip


def _only(way: Way, both: set[tuple[str, str, str, str]]) -> Way:
    """This way with what a second machine has said as well. The rest was wrong on one of them alone, and stays as a note."""
    alone = [one for one in _unwanted(way) if one.kind not in both]
    if not alone:
        return way
    kept = [(one, said) for one, said in zip(way.differences, way.verdicts, strict=True) if one not in alone]  # fmt: skip
    notes = [f"on one machine and not on another one: {one.line()}" for one in alone[:2]]  # fmt: skip
    out = replace(way, differences=[one for one, _ in kept], verdicts=[said for _, said in kept], notes=[*way.notes, *notes])  # fmt: skip
    _sum_up(out)
    return out


def _last(looks: Sequence[tuple[str, Way]]) -> Way:
    """Nobody has settled it. Then this machine counts, if it had room for that."""
    mine = next((way for on, way in looks if not on), looks[-1][1])
    return mine if mine.state != NOT_GONE else looks[0][1]


def version(root: Path, commit: str) -> Plan:
    """The settings can also stand in the folder around several repositories, which has no versions, or beside a repository that
    others read too, where Git doesn't know the file. Then they hold for every version."""
    table: dict[str, Any] = {}
    with suppress(ValueError):
        if calm_git.look(root, "ls-tree", "--name-only", commit, "--", ".harness.toml"):
            table = tomllib.loads(calm_git.look(root, "show", f"{commit}:.harness.toml").decode())  # fmt: skip
    if "ways" not in table:
        around, file = workspace_policy.section_with_source(root, "ways")
        if file and not ((file.parent / ".git").exists() and calm_git.look(file.parent, "ls-files", "--", file.name)):  # fmt: skip
            return plan(around)
    return plan(table.get("ways", {}))


_MOST_ASKED: Final = 24
_TEXT: Final = 14_000
_COMMITS: Final = 600
_JUDGE_S: Final = 90
MEANT, NOT_MEANT, OPEN, VERSION = "meant", "not meant", "can't tell", "version"
NOBODY: Final = "nobody could say"
type Verdict = tuple[str, str]

QUESTION: Final = """\
Two versions of a program did the same thing, the way people use it every day. You get what is different in what came out, and the \
words of what was asked for: the wish, and what the commits between the two versions say about themselves.

For each difference say one of these:
meant: the words ask for exactly this, or it follows plainly from what they ask for. Copy letter by letter the words it rests on, at \
most 20 words. That a commit is about the same part of the program isn't enough.
not meant: the words say nothing of it or the opposite, and whoever uses the program would meet it. Something that is gone, empty, \
refused, an error or a wrong amount is not meant unless the words name it.
can't tell: the words could be read either way.
version: nothing but the program's own version number, build number or build date.

Answer with JSON only, one entry for each number: {"answers":[{"n":1,"is":"meant|not meant|can't tell|version","words":"the copy, or \
empty","why":"one sentence of at most 25 words that a person without the code understands"}]}"""


def _judge(those: Sequence[tuple[Way, Difference]], wish: Wish) -> tuple[list[Verdict], int]:  # fmt: skip
    """What is behind each difference, in the same order, and the tokens that it took."""
    text = _words(wish)
    parts = [those[i : i + _MOST_ASKED] for i in range(0, min(len(those), 4 * _MOST_ASKED), _MOST_ASKED)]  # fmt: skip

    def put(part: Sequence[tuple[Way, Difference]]) -> ask.Reply:
        rows = [f"{n}. {way.name}: {one.line()}" for n, (way, one) in enumerate(part, 1)]  # fmt: skip
        changed = sorted({way.name for way, _ in part if any("the way itself" in x for x in way.notes)})  # fmt: skip
        also = f"\n\nWhat goes these ways was changed too: {', '.join(changed)}" if changed else ""  # fmt: skip
        return ask.ask(QUESTION, f"{text}\n\n# What is different\n" + "\n".join(rows) + also, limit_s=_JUDGE_S)  # fmt: skip

    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(put, parts))
    verdicts = list[Verdict]()
    for part, reply in zip(parts, replies, strict=True):
        said = _answers(reply)
        verdicts += [_checked(said.get(n), one, wish, reply.why) for n, (_, one) in enumerate(part, 1)]  # fmt: skip
    verdicts += [(OPEN, "more differences than were asked about")] * (len(those) - len(verdicts))  # fmt: skip
    return verdicts, sum(one.tokens_in + one.tokens_out for one in replies)


def _words(wish: Wish) -> str:
    """The first line of each commit always, and the rest as long as there is room."""
    left = _TEXT - sum(len(said.split("\n")[0]) for _, said in wish.commits)
    rows: list[str] = []
    for commit, said in wish.commits:
        first, _, rest = said.partition("\n")
        rest = rest.strip()[: max(0, min(left, 2500))]
        left -= len(rest)
        rows.append(f"{commit[:9]} {first}\n{rest}".strip())
    out = f"# The wish\n{wish.words.strip()[:6000] or '(nobody has written it down apart from the commits)'}"  # fmt: skip
    out += "\n\n# What the commits say\n" + "\n\n".join(rows)
    if wish.undone:
        out += "\n\n# Only the old version has these commits, so what they did is undone\n" + "\n".join(wish.undone[:40])  # fmt: skip
    return out


def _answers(reply: ask.Reply) -> dict[int, dict[str, Any]]:
    rows: object = (reply.answer or {}).get("answers")
    out: dict[int, dict[str, Any]] = {}
    for row in cast(list[object], rows) if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(n := cast(dict[str, Any], row).get("n"), int):  # fmt: skip
            out[n] = cast(dict[str, Any], row)
    return out


def _checked(row: dict[str, Any] | None, one: Difference, wish: Wish, why: str) -> Verdict:  # fmt: skip
    """What the answer is worth. Without the words it rests on, nothing was meant."""
    if row is None:
        return NOBODY, f"no model could judge it ({why})" if why else "it wasn't judged"  # fmt: skip
    is_, copy, said = (str(row.get(key) or "").strip() for key in ("is", "words", "why"))  # fmt: skip
    if is_ == VERSION:
        sides = one.old or "", one.new or ""
        return (VERSION, "") if all(re.search(r"\d", x) for x in sides) else (OPEN, said)  # fmt: skip
    if is_ == MEANT:
        where = wish.where(copy) if len(copy) >= 8 else None
        if where is None:
            return OPEN, "what it was said to rest on stands nowhere"
        return MEANT, f"“{' '.join(copy.split())}”" + (f" ({where})" if where else "")
    return (NOT_MEANT if is_ == NOT_MEANT else OPEN), said


def _sum_up(way: Way) -> None:
    both = list(zip(way.differences, way.verdicts, strict=True))
    for kinds in ((NOT_MEANT,), (OPEN, NOBODY)):
        if those := [(one, said) for one, (is_, said) in both if is_ in kinds]:
            way.state = UNASKED
            shortest = min(those, key=lambda x: (EMPTY in (x[0].old, x[0].new), len(x[0].line())))  # fmt: skip
            more = f" · and {len(those) - 1} more" if len(those) > 1 else ""
            sure = "" if NOT_MEANT in kinds else "perhaps: "
            why = f" · {shortest[1]}" if shortest[1] else ""
            way.said = f"{sure}{shortest[0].line()}{why}{more}"
            return
    way.state = ASKED
    said = dict.fromkeys(said for is_, said in way.verdicts if is_ == MEANT)
    way.said = "; ".join(list(said)[:2]) or "only the number of the version"


def record_path(config: paths.HarnessPaths, root: Path) -> Path:
    """All worktrees of a repository have one."""
    return config.state / "ways" / f"{inbox.identity(content.common(root))}.json"


def _lines(way: Way) -> dict[str, Any]:
    """Each difference with what was said of it. What nobody had asked for goes first, so what is left out is the rest."""
    both = sorted(zip(way.differences, way.verdicts, strict=True), key=lambda x: x[1][0] in (MEANT, VERSION))  # fmt: skip
    rows = [one._asdict() | {"is": is_, "why": why} for one, (is_, why) in both[:LINES]]
    cut = [{k: v[: LONG - 1] + "…" if isinstance(v, str) and len(v) > LONG else v for k, v in row.items()} for row in rows]  # fmt: skip
    return {"differences": cut, "left_out": len(both) - len(rows)}


def _note(config: paths.HarnessPaths, root: Path, result: Result) -> None:
    file = record_path(config, root)
    files.ensure_private_dir(file.parent, base=config.state)
    now = int(time.time())
    row = {
        "at": now,
        "project": content.common(root).parent.name,
        "old": result.old,
        "new": result.new,
        "seconds": result.seconds,
        "tokens": result.tokens,
        "why": result.why,
        "on": result.on,
        "here": result.here,
        **({"pictures": result.pictures} if result.pictures else {}),
        "ways": {
            way.name: {
                "state": way.state,
                "said": way.said,
                "seconds": way.seconds,
                "notes": way.notes,
                **_lines(way),
            }
            for way in result.ways
        },  # fmt: skip
    }

    def add(state: Any) -> Any:
        return {"runs": [*(one for one in state.get("runs", []) if one["at"] > now - KEPT_S), row]}  # fmt: skip

    files.update_state(file, add)


def rows(root: Path) -> list[dict[str, Any]]:
    """The runs of this project, the newest last."""
    config = paths.resolve()
    state = cast(dict[str, Any], files.read_state(record_path(config, root), base=config.state))  # fmt: skip
    return state.get("runs", [])


def difference(kept: Mapping[str, Any]) -> Difference:
    return Difference(*(kept[name] for name in Difference._fields))


def last(root: Path, new: str = "") -> dict[str, Any]:
    """The last run, or the last one that had this version as the new one: with several at work, the last one is soon another's.
    A way of an older run has no `differences`, and that isn't the same as none."""
    new = commit_of(root, new) or new
    if found := next((row for row in reversed(rows(root)) if row["new"].startswith(new)), None):  # fmt: skip
        return found
    raise HarnessError("ways_no_run")


def shown(result: Result) -> dict[str, Any]:
    """As JSON. A tuple with names would lose them."""
    ways = [{**asdict(way), "differences": [one._asdict() for one in way.differences]} for way in result.ways]  # fmt: skip
    return {**asdict(result), "ways": ways, "good": result.good}
