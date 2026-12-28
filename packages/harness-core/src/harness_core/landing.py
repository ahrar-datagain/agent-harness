"""A yes puts a piece onto the main line: what was handed in and has its reader's yes goes there by itself, and `live` brings it out.

The line only moves to a state on which the full check was green. What is ready together goes as one. If that is red they go one by one,
and the red one goes back to its writer. So does one that clashes, or that brings along what nobody has said yes to.

Until the last moment somebody can say no. So all that was said is looked at once more, and the line moves while nobody can write a word
more, from the very commit that was expected. What was said on a machine that isn't heard counts as not known."""

import json
import subprocess
import time
from collections.abc import Collection, Sequence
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
_RED, _CLASH, _ALONG = "red", "clash", "along"
_ANEW: Final = "commit, and hand it in once more"
_DOES: Final = {_RED: f"Repair it, {_ANEW}", _CLASH: f"Merge the main line into your branch, {_ANEW}", _ALONG: f"It goes by itself once these are there. Or take them out, {_ANEW}"}  # fmt: skip


class Said(NamedTuple):
    """All that was said of pieces, as it is known here at one moment."""

    world: desk.World
    reads: readings.Known
    words: list[who_read.Word]

    def facts(self) -> tuple[object, ...]:
        """What decides, without the times: those of another machine shift a little each time that it is heard."""
        world, reads = self.world, self.reads
        return (
            {x.id for x in world.asks if x.kind == desk.DONT and world.open(x)},
            {(x.key, x.sender, x.tip, world.mark(x.key).over < x.at) for x in world.latest() if x.ready},
            {(x.id, x.state) for x in reads.readings},
            {(x.who, x.unit, x.stops) for x in reads.stops},
            {(x.lead, x.unit, bool(x.target), x.joined) for x in reads.plans},
            {(x.place, x.line, x.nth, x.yes, x.ids) for x in self.words},
            {(name, bool(why)) for name, why in world.machines.items()},
            bool(world.trouble),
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
    reads = readings.known(state, world, now, {x.tip for x in world.lines if x.ready and x.tip})  # fmt: skip
    words, _ = who_read.known(state, now)
    there = {x.place for x in words}
    words += [
        who_read.Word(f"reading {x.id}", 1, 0, x.unit, x.state == readings.GO, (f"{x.base}..{x.tip}" if x.base else x.tip,), x.ended or x.when, x.reader, x.model)
        for x in reads.readings if x.state in (readings.GO, readings.FIX) and f"reading {x.id}" not in there
    ]  # fmt: skip
    return Said(world, reads, words)


def _some(names: Sequence[str]) -> str:
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")  # fmt: skip


class Lands:
    """The main line of one project, and what may go there. A line that lies at a remote moves by a pull request, and not here."""

    def __init__(self, config: paths.HarnessPaths, root: Path) -> None:
        self.state, self.root, self.how = config.state, root, live.plan(root)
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
        lines = [x for x in world.latest() if x.ready and x.tip and x.when >= since and world.mark(x.key).over < x.at]  # fmt: skip
        lines.sort(key=lambda x: x.when)
        found = dict[str, list[desk.Line]]()
        for tip, one in zip(who_has.commits_of(self.root, [x.tip for x in lines]), lines, strict=True):  # fmt: skip
            found.setdefault(tip, []).append(one)
        found.pop("", None)
        open_ = parity.outside(self.root, found, [line]) if found else {}
        return [Piece(tip, lines) for tip, lines in found.items() if tip in open_]

    def held(self, its: Said, one: Piece) -> str:
        """Who holds it, or on which machine somebody may have said something that nobody knows here."""
        world, reads, read = its.world, its.reads, its.reads.of(one.tip)
        units, writers = {x.unit for x in one.lines}, {world.now(x.sender) for x in one.lines}  # fmt: skip
        if stopped := [x.unit for x in one.lines if reads.stopped(world.now(x.lead), x.unit)]:  # fmt: skip
            return f"{stopped[0]} is stopped"
        for ask in world.asks:
            if ask.kind == desk.DONT and world.open(ask) and (ask.unit in units or writers & {world.now(ask.sender), world.now(ask.lead)}):  # fmt: skip
                return f'{ask.unit} says don\'t: "{threads.one_line(ask.text, 80)}"'
        who = {*writers, *(world.now(x.lead) for x in one.lines), *([read.reader] if read else [])}  # fmt: skip
        for machine in sorted({x[0] for x in who} - {"", desk.PART}):
            if why := world.machines.get(machine, "it was never heard"):
                return f"nobody knows here what was said on {world.told.get(machine, (machine, 0.0))[0]}: {why}"  # fmt: skip
        return world.trouble

    def judged(self, its: Said, line: str, some: Collection[Piece]) -> list[Piece]:
        """Each of these that has its yes or needs none, and why it can't go all the same."""
        found = list[Piece]()
        # harness: allow-loop-io the hand-ins that wait right now, a handful
        for one in some:
            new, read = live.between(self.root, line, one.tip), its.reads.of(one.tip)
            state = read.state if read else readings.VOID
            plans = [its.reads.plan(its.world.now(x.lead), x.unit) for x in one.lines]
            nobody = any(x and not x.target and not x.joined for x in plans)
            if state != readings.GO and (state != readings.VOID or not nobody and not all(live.needs_nobody(self.how, x) for x in new.values())):  # fmt: skip
                continue
            kind, why = "", self.held(its, one)
            if not why:
                answers = who_read.answers(self.state, self.root, [*new], [line], its.words, time.time(), lets_in=True)  # fmt: skip
                no = [x[:9] for x, its_ in answers.items() if its_.state in (who_read.NO, who_read.LOOK)]  # fmt: skip
                unread = [x[:9] for x, its_ in answers.items() if its_.state == who_read.NOBODY and not nobody and not live.needs_nobody(self.how, new[x])]  # fmt: skip
                why = f"a reader has said no to {_some(no)} in it" if no else f"no reader has said yes to {_some(unread)}, which it brings along" if unread else ""  # fmt: skip
                kind = _ALONG if why else ""
            found.append(one._replace(title=new[one.tip].title, why=why, kind=kind))
        return found

    def all(self) -> None:
        """Put on the line what may go there, and then what got its yes meanwhile. Another one at work does it as well."""
        try:
            with files.exclusive_lock(self.folder / _LOCK, timeout_s=0):
                # harness: allow-loop-io each round has fewer that wait, or something was said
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
        # harness: allow-loop-io what was handed in anew, or is on the line, has nothing in its way any more
        for tip in back.keys() - {x.tip for x in handed}:
            who_hears.matter(self.state, f"{desk.LANDS}{tip}", "", "")
        self.keeps(back={x.tip: back[x.tip] for x in handed if x.tip in back})
        red = [x for x in handed if (was := back.get(x.tip)) and was[1] == _RED and x.lines[-1].when <= was[0]]  # fmt: skip
        found = self.judged(its, line, [x for x in handed if x not in red])
        good = [x for x in found if not x.why]
        alone = [x for x in good if x.tip in self.kept.get("alone", ())][:1]
        new, picked, clashes = self._joined(line, alone or good)
        held = [x for x in found if x.why] + clashes
        for one in held:
            self._returns(one)
        waits = [f"{x.name}: {x.why}." for x in held] + [f"{x.name}: it was red." for x in red]  # fmt: skip
        self.keeps(waits=[f"{x.name} is being checked for the main line." for x in picked] + waits)  # fmt: skip
        if not picked:
            return False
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
        goes = False if why else self._moves(line, new, picked)
        self.keeps(waits=([f"{x.name}: {why}" for x in picked] if why else []) + waits)
        return goes

    def _git(self, *words: str, data: str = "") -> str:
        return calm_git.look(self.root, *words, data=data.encode(), missing=True).decode(errors="replace").strip("\n")  # fmt: skip

    def _joined(self, line: str, pieces: Sequence[Piece]) -> tuple[str, list[Piece], list[Piece]]:  # fmt: skip
        """One state with all that join, what is in it, and what clashes with the line itself. What only clashes with another one that is
        in it waits until that one is on the line."""
        at, picked, clashes = line, list[Piece](), list[Piece]()
        # harness: allow-loop-io each is laid upon the one before
        for one in pieces:
            tree, *stuck = self._merged(at, one.tip)
            if not stuck and not (stuck := self._undone(at, one.tip, tree)):
                at = one.tip if self._git("merge-base", at, one.tip) == at else self._commits(tree, at, one)  # fmt: skip
                picked.append(one)
            elif at == line:
                files_ = _some([*dict.fromkeys(stuck)])
                clashes.append(one._replace(kind=_CLASH, why=f"it clashes with today's main line in {files_}"))  # fmt: skip
        return at, picked, clashes

    def _merged(self, line: str, tip: str, *words: str) -> list[str]:
        """The joined tree, and the files that clash."""
        said = self._git(*words, "merge-tree", "--write-tree", "--stdin", "-z", "--name-only", "--no-messages", data=f"{line} {tip}\n")  # fmt: skip
        return [x for x in said.split("\0")[1:] if x]

    def _undone(self, line: str, tip: str, tree: str) -> list[str]:
        """The files in which only `merge=union` hid a clash, and Git brought back what one side had taken out or changed. Where both only
        added something, the piece adds as much to the line as it does by itself."""
        if not (hid := self._merged(line, tip, "-c", "merge.union.driver=git merge-file -q %A %O %B")[1:]):  # fmt: skip
            return []
        before = self._git("merge-base", line, tip)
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
        kept, so that neither this nor the release (`live`) checks the same tree again."""
        if new == self.kept.get("green"):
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
            self.keeps(green=new)
        return " ".join(wrong), late

    def _moves(self, line: str, new: str, picked: Sequence[Piece]) -> bool:
        """Judge by all that was said until now, and move the line while nobody can say anything more. True if it went, or if something
        has changed and has to be looked at anew. If people never stop saying something, the look of the next minute begins once more."""
        tips, state = {x.tip for x in picked}, self.state
        # harness: allow-loop-io five times at most, and mostly once
        for _ in range(_TRIES):
            readings.look_all(state, now := time.time())
            who_read.look(state, threads.machine(), now, at_once=True)
            its = said(state, now)
            if tips != {x.tip for x in self.judged(its, line, [x for x in self.handed(its, line) if x.tip in tips]) if not x.why}:  # fmt: skip
                return True
            with readings.writing(state), migration_view.writing(state, who_read.store(state)), desk.writing(state), neighbours.writing(state):  # fmt: skip
                if self.line() != line:
                    return True
                if said(state, now).facts() != its.facts():
                    continue
                refused = self._forward(line, new)
            text = f"{picked[-1].name} is checked, and the main checkout can't move forward: {refused}"  # fmt: skip
            who_hears.matter(state, f"landing.{self.folder.name}", "THE MAIN LINE", threads.one_line(text, desk.LETTERS) if refused else "", folder=self.root)  # fmt: skip
            if not refused:
                live.begin(self.root)
            return not refused
        (self.folder / _LOOKED).unlink(missing_ok=True)
        return False

    def _forward(self, line: str, new: str) -> str:
        """From the one commit to the other, or why not. Where a checkout stands on the line, its files go along, or nothing does. Whoever
        moves it by hand in this very moment comes first or second: Git goes only forward, so nothing of theirs is lost."""
        there = next((x["worktree"] for x in parity.worktrees(self.root) if x.get("branch") == self.ref), "")  # fmt: skip
        words = ["merge", "-q", "--ff-only", new] if there else ["update-ref", self.ref, new, line]  # fmt: skip
        at = Path(there) if there else self.root
        done = subprocess.run(["git", *words], cwd=at, env=calm_git.environment(at, files=False), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=live.SEEN_S)  # fmt: skip
        return threads.one_line(done.stderr, 200) or "Git says no" if done.returncode else ""  # fmt: skip

    def _returns(self, one: Piece) -> None:
        """Its writer hears once what stands in its way, if they can do something about it. If they are gone, whoever is above them does."""
        back = cast(Row, self.kept["back"])
        if one.kind and (one.tip not in back or one.kind == _RED):
            what, last = _DOES[one.kind], one.lines[-1]
            text = f"{one.tip[:9]} has its yes and isn't on the main line: {threads.one_line(one.why, desk.LETTERS - 70 - len(what))}. {what}."  # fmt: skip
            who_hears.matter(self.state, f"{desk.LANDS}{one.tip}", last.unit, text, to=last.sender)  # fmt: skip
            self.keeps(back={**back, one.tip: [time.time(), one.kind]})


def since(config: paths.HarnessPaths, root: Path) -> float:
    """From when on a hand-in of this project goes onto its line without anybody, for whoever shows what comes next. Endless if none does."""
    with suppress(HarnessError, OSError):
        if (it := Lands(config, root)).how.put and it.line():
            return it.kept.get("since", 0.0)
    return float("inf")


def _steady(why: str) -> str:
    """Without what stands behind the colon: since when, which is another text each minute."""
    return why.partition(":")[0]


def due(config: paths.HarnessPaths, root: Path, now: float) -> None:
    """Once a minute, from the look that runs anyway. It begins where the line is new, or where something was handed in or said."""
    it = Lands(config, root)
    if not (line := it.line()):
        return
    if "since" not in it.kept:
        it.keeps(since=now)
    its, before = said(config.state, now), cast(Row, files.read_state(it.folder / _LOOKED, default={}))  # fmt: skip
    signs = [f"{x.tip} {(read := its.reads.of(x.tip)) and read.state} {_steady(it.held(its, x))}" for x in it.handed(its, line)]  # fmt: skip
    signs += [line, str(len(its.words))] if signs else []
    if (before.get("signs", []) != signs or signs and now - before["at"] >= live.AWAY_S) and not live.busy(it.folder / _LOCK):  # fmt: skip
        files.atomic_write(it.folder / _LOOKED, json.dumps({"signs": signs, "at": now}).encode())  # fmt: skip
        live.begin(root, lands=True)
