"""A yes puts a piece onto the main line: what was handed in and has its reader's yes goes there by itself, and `live` brings it out.

The line only moves to a state on which the full check was green. What is ready together goes as one. If that is red they go one by one,
and the red one goes back to its writer. So does one that clashes, or that brings along what nobody has said yes to.

Until the last moment somebody can say no. So all that was said is looked at once more, and the line moves while nobody can write a word
more, from the very commit that was expected. What was said on a machine that isn't heard counts as not known."""

import json
import subprocess
import time
from collections.abc import Collection, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    calm_git,
    desk,
    files,
    live,
    migration_view,
    neighbours,
    older,
    parity,
    paths,
    readings,
    threads,
    who_has,
    who_hears,
    who_read,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]

_KEPT, _LOOKED, _LOCK = "landing.json", "landing-looked.json", "landing.lock"
_TRIES: Final = 5
"""So often it judges anew if somebody says something in the very moment in which the line is to move."""
ON_WAY_S: Final = 3600
"""So long a piece has from its yes to the line before its lead hears of it. Half of the first 45 took 4 minutes, and the slowest 35."""
_RED, _CLASH, _ALONG = "red", "clash", "along"
_ANEW: Final = "commit, and hand it in once more"
_DOES: Final = {_RED: f"Repair it, {_ANEW}", _CLASH: f"Merge the main line into your branch, {_ANEW}", _ALONG: f"It goes by itself once these are there. Or take them out, {_ANEW}"}  # fmt: skip


class Said(NamedTuple):
    """All that was said of pieces, as it is known here at one moment. `silent`: which machines can have said something that isn't here, why,
    and whether they say so themselves."""

    world: desk.World
    reads: readings.Known
    words: list[who_read.Word]
    silent: dict[str, tuple[str, bool]]

    def facts(self) -> tuple[object, ...]:
        """What decides, without the times: those of another machine shift a little each time that it is heard."""
        world, reads = self.world, self.reads
        return (
            {x.id for x in world.asks if x.kind == desk.DONT and world.open(x)},
            {(x.key, x.sender, x.tip, bool(world.dealt(x))) for x in world.latest() if x.ready},
            {(x.id, x.state) for x in reads.readings},
            {(x.who, x.unit, x.stops) for x in reads.stops},
            {(x.lead, x.unit, bool(x.target), x.joined) for x in reads.plans},
            {(x.place, x.line, x.nth, x.yes, x.ids) for x in self.words},
            {(name, bool(why)) for name, why in world.machines.items()},
            bool(world.trouble),
            {(name, itself) for name, (_, itself) in self.silent.items()},
        )  # fmt: skip


class Piece(NamedTuple):
    """What was handed in as one commit, by one or by several (`lines`). `why` it isn't going, and of what `kind` that is if its writer can do
    something about it."""

    tip: str
    lines: list[desk.Line]
    title: str = ""
    why: str = ""
    kind: str = ""

    @property
    def name(self) -> str:
        return f"{self.lines[-1].unit} {self.tip[:9]}"


def said(state: Path, now: float) -> Said:
    """All that is known now. A verdict is known here before the look has taken it for a word of its reader."""
    world = desk.world(state, threads.machine())
    words, unheard = who_read.heard(state, now)
    refused = {one.rpartition("..")[2] for x in words if not x.yes for one in x.ids}
    reads = readings.known(state, world, now, refused | {x.tip for x in world.lines if x.ready and x.tip})  # fmt: skip
    silent = {x.machine: (x.why, x.itself) for x in unheard} | {name: (why, True) for name, why in world.lost.items()}  # fmt: skip
    return Said(world, reads, who_read.with_verdicts(words, reads), silent)


def _some(names: Sequence[str]) -> str:
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")  # fmt: skip


class Lands:
    """The main line of one project, and what may go there. A line that lies at a remote moves by a pull request, and not here."""

    def __init__(self, config: paths.HarnessPaths, root: Path) -> None:
        self.state, self.root, self.how = config.state, root.resolve(), live.plan(root)  # fmt: skip
        self.folder = live.store(config, root).parent
        self.ref = f"refs/heads/{self.how.line}" if self.how.line else ""
        self.kept = cast(Row, files.read_state(self.folder / _KEPT, default={}))

    def keeps(self, **new: object) -> None:
        self.kept |= new
        files.atomic_write(self.folder / _KEPT, json.dumps(self.kept).encode())

    def line(self) -> str:
        return who_has.commits_of(self.root, [self.ref])[0] if self.ref else ""

    def handed(self, its: Said, line: str) -> list[Piece]:
        """What is handed in, not dealt with, and not on the line yet, the oldest first. What lay there before this program began stays
        with its lead, until somebody hands it in once more."""
        world, since = its.world, self.kept.get("since", time.time())
        lines = [x for x in world.latest() if x.ready and x.tip and x.when >= since and not world.dealt(x)]  # fmt: skip
        lines.sort(key=lambda x: x.when)
        found = dict[str, list[desk.Line]]()
        for tip, one in zip(who_has.commits_of(self.root, [x.tip for x in lines]), lines, strict=True):  # fmt: skip
            found.setdefault(tip, []).append(one)
        found.pop("", None)
        open_ = parity.outside(self.root, found, [line]) if found else {}
        return [Piece(tip, lines) for tip, lines in found.items() if tip in open_]

    def held(self, its: Said, one: Piece) -> str:
        """Who holds it, or on which machine somebody may have said something that nobody knows here: one that has to do with this piece,
        or any that says itself that it can't tell right now. One that is only away for the night holds up nobody else's work."""
        world, reads, read = its.world, its.reads, its.reads.of(one.tip)
        units, writers = {x.unit for x in one.lines}, {world.now(x.sender) for x in one.lines}  # fmt: skip
        if stopped := [x.unit for x in one.lines if reads.stopped(world.now(x.lead), x.unit)]:  # fmt: skip
            return f"{stopped[0]} is stopped"
        for ask in world.asks:
            if ask.kind == desk.DONT and world.open(ask) and (ask.unit in units or writers & {world.now(ask.sender), world.now(ask.lead)}):  # fmt: skip
                return f'{ask.unit} says don\'t: "{threads.one_line(ask.text, 80)}"'
        who = {*writers, *(world.now(x.lead) for x in one.lines), *([read.reader] if read else [])}  # fmt: skip
        its_own = {x[0] for x in who} - {"", desk.PART}
        for machine in sorted(its_own | {x for x, (_, itself) in its.silent.items() if itself}):  # fmt: skip
            why, _ = its.silent.get(machine, ("", False))
            if why := (world.machines.get(machine, "it was never heard") if machine in its_own else "") or why:  # fmt: skip
                return f"nobody knows here what was said on {world.told.get(machine, (machine, 0.0))[0]}: {why}"  # fmt: skip
        return world.trouble

    def judged(self, its: Said, line: str, some: Collection[Piece]) -> list[Piece]:
        """Each of these that has its yes or needs none, and why it can't go all the same."""
        found, answered = list[Piece](), its.reads.answered()
        for one in some:
            new, read = live.between(self.root, line, one.tip), its.reads.of(one.tip)
            state = read.state if read else readings.VOID
            plans = [its.reads.plan(its.world.now(x.lead), x.unit) for x in one.lines]
            nobody = any(x and not x.target and not x.joined for x in plans)
            if state != readings.GO and (state != readings.VOID or not nobody and not all(live.needs_nobody(self.how, x) for x in new.values())):  # fmt: skip
                continue
            kind, why = "", self.held(its, one)
            if not why:
                answers = who_read.answers(self.state, self.root, [*new], [line], its.words, time.time(), lets_in=True, answered=answered)  # fmt: skip
                no = [x[:9] for x, its_ in answers.items() if its_.state in (who_read.NO, who_read.LOOK)]  # fmt: skip
                unread = [x[:9] for x, its_ in answers.items() if its_.state == who_read.NOBODY and not nobody and not live.needs_nobody(self.how, new[x])]  # fmt: skip
                why = f"a reader has said no to {_some(no)} in it" if no else f"no reader has said yes to {_some(unread)}, which it brings along" if unread else ""  # fmt: skip
                kind = _ALONG if why else ""
            found.append(one._replace(title=live.titled(new), why=why, kind=kind))
        return found

    def all(self) -> None:
        """Put on the line what may go there, and then what got its yes meanwhile. Another one at work does it as well."""
        try:
            with files.exclusive_lock(self.folder / _LOCK, timeout_s=0):
                while self.one():
                    pass
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise

    def one(self) -> bool:
        """The next state with all that is ready. False if nothing more can go now. What was red is looked at again once its writer has
        handed it in once more."""
        if not (line := self.line()):
            return False
        its = said(self.state, time.time())
        handed, back = self.handed(its, line), cast(Row, self.kept.get("back", {}))
        for tip in back.keys() - {x.tip for x in handed}:
            who_hears.matter(self.state, f"{desk.LANDS}{tip}", "", "")
        self.keeps(back={x.tip: back[x.tip] for x in handed if x.tip in back})
        red = [x for x in handed if (was := back.get(x.tip)) and was == [_at(x), _RED]]  # fmt: skip
        found = self.judged(its, line, [x for x in handed if x not in red])
        good = [x for x in found if not x.why]
        order = self.kept.get("alone", [])
        alone = [x for x in good if x.tip in order][:1]
        new, picked, clashes = self._joined(line, alone or good)
        held = [x for x in found if x.why] + clashes
        for one in held:
            self._returns(one)
        waits = [f"{x.name}: {x.why}." for x in held] + [f"{x.name}: it was red." for x in red]  # fmt: skip
        self.keeps(waits=[f"{x.name} is being checked for the main line." for x in picked] + waits)  # fmt: skip
        if not picked:
            self.keeps(alone=[x for x in order if x not in {y.tip for y in alone}])
            return bool(alone)
        wrong, late = self._checked(line, new)
        if wrong and len(picked) > 1:
            self.keeps(alone=[x.tip for x in picked])
            return True
        if wrong:
            before, late = self._checked(line, line)
            if not before and not late:
                self._returns(picked[0]._replace(kind=_RED, why=f"the check says no on today's main line. {wrong}"))  # fmt: skip
                return True
            wrong = before and f"the main line itself is red. {before}"
        why = wrong or late and f"nobody could check it. {late}"
        goes, why = (False, why) if why else self._moves(line, new, picked)
        self.keeps(waits=([f"{x.name}: {why}" for x in picked] if why else []) + waits)
        return goes

    def _git(self, *words: str, data: str = "") -> str:
        return calm_git.look(self.root, *words, data=data.encode(), missing=True).decode(errors="replace").strip("\n")  # fmt: skip

    def _joined(self, line: str, pieces: Sequence[Piece]) -> tuple[str, list[Piece], list[Piece]]:  # fmt: skip
        """One state with all that join, what is in it, and what clashes with the line itself. What only clashes with another one that is
        in it waits until that one is on the line."""
        at, picked, clashes = line, list[Piece](), list[Piece]()
        for one in pieces:
            if not (before := self._git("merge-base", at, one.tip)):
                clashes.append(one._replace(kind=_CLASH, why="it has no commit in common with today's main line"))  # fmt: skip
                continue
            tree, *stuck = self._merged(at, one.tip)
            if not stuck and not (stuck := self._undone(before, at, one.tip, tree)):
                at = one.tip if before == at else self._commits(tree, at, one)
                picked.append(one)
            elif at == line:
                files_ = _some([*dict.fromkeys(stuck)])
                clashes.append(one._replace(kind=_CLASH, why=f"it clashes with today's main line in {files_}"))  # fmt: skip
        return at, picked, clashes

    def _merged(self, line: str, tip: str, *words: str) -> list[str]:
        """The joined tree, and the files that clash."""
        said = self._git(*words, "merge-tree", "--write-tree", "--stdin", "-z", "--name-only", "--no-messages", data=f"{line} {tip}\n")  # fmt: skip
        return [x for x in said.split("\0")[1:] if x]

    def _undone(self, before: str, line: str, tip: str, tree: str) -> list[str]:
        """The files in which only `merge=union` hid a clash, and Git brought back what one side had taken out or changed. Where both only
        added something, the piece adds as much to the line as it does by itself."""
        if not (hid := self._merged(line, tip, "-c", "merge.union.driver=git merge-file -q %A %O %B")[1:]):  # fmt: skip
            return []
        its, now = ({*self._git("diff-tree", "-r", "--numstat", *x, "--", *hid).split("\n")} for x in ((before, tip), (line, tree)))  # fmt: skip
        return sorted({x.split("\t")[-1] for x in its ^ now if x})

    def _commits(self, tree: str, line: str, one: Piece) -> str:
        """The same pieces on the same line are the same commit again, so its check holds. It only repeats what the piece says of itself: any
        other word could be one that must not go out."""
        name, mail = (self._git("config", "--get", f"user.{x}") for x in ("name", "email"))  # fmt: skip
        if not name or not mail:
            raise HarnessError("landing_no_name")
        who = f"{name} <{mail}> {max(self._git('log', '--no-walk', '--format=%ct', line, one.tip).split())} +0000"  # fmt: skip
        return self._git("hash-object", "-t", "commit", "-w", "--stdin", data=f"tree {tree}\nparent {line}\nparent {one.tip}\nauthor {who}\ncommitter {who}\n\nJoin {one.title}\n")  # fmt: skip

    def _checked(self, old: str, new: str) -> tuple[str, str]:
        """What says no to this state, or else why nobody could look at it. Both are empty if it is green. The last one that was is
        kept, so that neither this nor the release (`live`) checks the same tree against the same one again."""
        if self.green(old, new):
            return "", ""
        logs = [self.folder / f"landing-{x}.log" for x in ("first", "check")]
        for log in logs:
            log.unlink(missing_ok=True)
        with ThreadPoolExecutor(1) as beside:
            full = beside.submit(live.call, self.how.check or "true", self.root, {"COMMIT": new, "LIVE": old, "PLACE": ""}, self.how.limit_s, logs[1])  # fmt: skip
            try:
                wrong, late = live.first(self.root, self.how, old, new, logs[0]), ""
            except live.Unseen as exc:
                wrong, late = list[str](), exc.said
        if (its := full.result()).code in (None, live.AGAIN):
            late = its.last
        elif its.code:
            wrong.append(its.last)
        if not wrong and not late:
            self.keeps(green=[old, new])
        return " ".join(wrong), late

    def green(self, old: str, new: str) -> bool:
        """Whether this was the last state that was green. If the check asks for `$LIVE`, only compared with the same version."""
        was = self.kept.get("green", ["", ""])
        return was[1] == new and (old in (was[0], new) or "LIVE" not in self.how.check)

    def _moves(self, line: str, new: str, picked: Sequence[Piece]) -> tuple[bool, str]:
        """Judge by all that was said until now, and move the line while nobody can say anything more. True if it went, or if something
        has changed and has to be looked at anew. Else why it stays. Where something has changed, or people never stop saying something,
        the look of the next minute begins once more in any case."""
        tips, state = {x.tip for x in picked}, self.state
        for _ in range(_TRIES):
            who_read.hears(state, now := time.time())
            its = said(state, now)
            if tips != {x.tip for x in self.judged(its, line, [x for x in self.handed(its, line) if x.tip in tips]) if not x.why}:  # fmt: skip
                (self.folder / _LOOKED).unlink(missing_ok=True)
                return True, ""
            with readings.writing(state), migration_view.writing(state, who_read.store(state)), desk.writing(state), neighbours.writing(state):  # fmt: skip
                if self.line() != line:
                    return True, ""
                if said(state, now).facts() != its.facts():
                    continue
                refused = self._forward(line, new)
            text = f"{picked[-1].name} is checked, and the main checkout can't move forward: {refused}"  # fmt: skip
            who_hears.matter(state, f"landing.{self.folder.name}", "THE MAIN LINE", threads.one_line(text, desk.LETTERS) if refused else "", folder=self.root)  # fmt: skip
            if not refused:
                live.begin(self.root)
            return not refused, refused
        (self.folder / _LOOKED).unlink(missing_ok=True)
        return (
            False,
            "somebody says something all the time, so it is looked at again in a minute",
        )

    def _forward(self, line: str, new: str) -> str:
        """From the one commit to the other, or why not. Where a checkout stands on the line, its files go along, or nothing does. Whoever
        moves it by hand in this very moment comes first or second: Git goes only forward, so nothing of theirs is lost. `git merge` moves the
        branch that is there right then, and only for the line it may take what nobody has signed. So no other branch goes along."""
        there = self._stands()
        only = ["-c", "merge.verifySignatures=true", "-c", f"branch.{self.how.line}.mergeOptions=--no-verify-signatures"]  # fmt: skip
        words = [*only, "merge", "-q", "--ff-only", new] if there else ["update-ref", self.ref, new, line]  # fmt: skip
        at = Path(there) if there else self.root
        done = subprocess.run(["git", *words], cwd=at, env=calm_git.environment(at, files=False), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=live.SEEN_S)  # fmt: skip
        if self.line() == new:
            return ""
        if there != self._stands():
            return "somebody has changed to another branch there in this very moment"
        return threads.one_line(done.stderr, 200) or "Git says no"

    def _stands(self) -> str:
        """The checkout that is on the line, if there is one."""
        return next((x["worktree"] for x in parity.worktrees(self.root) if x.get("branch") == self.ref), "")  # fmt: skip

    def _returns(self, one: Piece) -> None:
        """Its writer hears once what stands in its way, if they can do something about it, and again if it is something else by now. If they
        are gone, whoever is above them does."""
        back = cast(Row, self.kept["back"])
        if one.kind and (
            one.kind == _RED or back.get(one.tip, ["", ""])[1] != one.kind
        ):
            what, last = _DOES[one.kind], one.lines[-1]
            text = f"{one.tip[:9]} has its yes and isn't on the main line: {threads.one_line(one.why, desk.LETTERS - 70 - len(what))}. {what}."  # fmt: skip
            who_hears.matter(self.state, f"{desk.LANDS}{one.tip}", last.unit, text, to=last.sender)  # fmt: skip
            self.keeps(back={**back, one.tip: [_at(one), one.kind]})


def _at(one: Piece) -> list[float]:
    """When it was handed in, by the clock of its writer. As it is known here, that shifts a little each time that the machine is heard."""
    return [x.at for x in one.lines]


def begins(config: paths.HarnessPaths, root: Path, now: float) -> None:
    """From now on what is handed in goes by itself. Each machine notes that when it gets this program, all in the same minutes, so that each can
    show who puts a piece on the line."""
    it = Lands(config, root)
    if "since" not in it.kept and it.line():
        try:
            with files.exclusive_lock(it.folder / _LOCK, timeout_s=0):
                Lands(config, root).keeps(since=now)
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise


class Line(NamedTuple):
    """A main line that hand-ins go onto without anybody, since when, and what waits there."""

    root: Path
    ref: str
    since: float
    waits: Sequence[str]


def by_itself(state: Path, repos: Collection[str]) -> dict[str, Line]:
    """Those of these repositories that have one. A hook asks this at each step, so it asks no Git."""
    found = dict[str, Line]()
    for id_, root in older.repositories(state).items():
        with suppress(HarnessError, OSError):
            if id_ in repos and (kept := cast(Row, files.read_state(state / "live" / id_[:16] / _KEPT, default={}))).get("since"):  # fmt: skip
                how = live.plan(root)
                if how.put and how.seen and how.line:
                    found[id_] = Line(root, f"refs/heads/{how.line}", kept["since"], kept.get("waits", ()))  # fmt: skip
    return found


_THERE: Final = "is on the main line, and not live yet"


def on_way(
    state: Path, world: desk.World, lines: Iterable[desk.Line]
) -> dict[str, str]:
    """Which of these have their yes and go onto the line by themselves, by their keys, and where each is, in words. Their lead has nothing to
    do with them. Where nobody knows for sure that all of it goes by itself, it isn't among them. A writer can be settled by now, and then it goes
    by where the lead works. The desk hears only of what is published, so the line itself is asked about what has been away for long."""
    where = dict[str, Collection[str]]()
    yes = [x for x in lines if x.ready and world.verdicts.get(x.tip) == readings.GO]
    for one in yes:
        where[one.key] = world.repos.get(world.now(one.sender)) or world.repos.get(world.now(one.lead), ())  # fmt: skip
    mains = by_itself(state, {x for its in where.values() for x in its}) if yes else {}
    yes = [x for x in yes if (its := where[x.key]) and all(y in mains and x.when >= mains[y].since for y in its)]  # fmt: skip
    long = [x for x in yes if world.at - x.when >= ON_WAY_S]
    there = set[str]()
    for id_, main in mains.items():
        if tips := {x.tip for x in long if id_ in where[x.key]}:
            with suppress(HarnessError, OSError):
                tips = {*who_has.commits_of(main.root, [*tips])} - {""}
                there |= tips - parity.outside(main.root, tips, [main.ref]).keys()
    back = {x.sender[1] for x in world.asks if x.sender[1].startswith(desk.LANDS) and world.open(x)}  # fmt: skip
    found = dict[str, str]()
    for one in yes:
        waits = (why for x in where[one.key] for y in mains[x].waits if (why := y.partition(f" {one.tip[:9]}")[2]).startswith((": ", " is being")))  # fmt: skip
        why, has = next(waits, "").strip(" :."), f"{desk.LANDS}{one.tip}" in back
        if one.tip in there:
            found[one.key] = f", and {_THERE}"
        elif why.startswith("is ") or not why and not has and one not in long:
            found[one.key] = f", and {why or 'goes onto the main line by itself'}"
        else:
            found[one.key] = f", and isn't on the main line: {why or '`harness live` says more'}{', and its writer has it back' if has else ''}"  # fmt: skip
    return found


def later(state: Path, world: desk.World, lines: Collection[desk.Line]) -> list[desk.Line]:  # fmt: skip
    """These lines as their lead hears of them. What goes onto the line by itself is news only if it isn't there after `ON_WAY_S`, also for
    somebody who has seen it on its way."""
    way = on_way(state, world, lines)
    return [x._replace(at=x.at + ON_WAY_S, when=x.when + ON_WAY_S) if x.key in way else x for x in lines if not way.get(x.key, "").endswith(_THERE)]  # fmt: skip


def _named(its: Said, one: Piece) -> list[tuple[object, ...]]:
    """Whom its lead has named to read it, or that nobody has to."""
    plans = [its.reads.plan(its.world.now(x.lead), x.unit) for x in one.lines]
    return [x[:-1] for x in plans if x]


def _steady(why: str) -> str:
    """Without what stands behind the colon: since when, which is another text each minute."""
    return why.partition(":")[0]


def due(config: paths.HarnessPaths, root: Path, now: float) -> None:
    """Once a minute, from the look that runs anyway. It begins where the line is new, or where something was handed in or said."""
    it = Lands(config, root)
    if not (line := it.line()) or "since" not in it.kept:
        return
    its, before = said(config.state, now), cast(Row, files.read_state(it.folder / _LOOKED, default={}))  # fmt: skip
    signs = [f"{x.tip} {_at(x)} {_named(its, x)} {(read := its.reads.of(x.tip)) and read.state} {_steady(it.held(its, x))}" for x in it.handed(its, line)]  # fmt: skip
    signs += [line, str(len(its.words))] if signs else []
    if (before.get("signs", []) != signs or signs and now - before["at"] >= live.AWAY_S) and not live.busy(it.folder / _LOCK):  # fmt: skip
        files.atomic_write(it.folder / _LOOKED, json.dumps({"signs": signs, "at": now}).encode())  # fmt: skip
        live.begin(root, lands=True)
