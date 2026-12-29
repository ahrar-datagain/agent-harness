"""A yes puts a piece onto the main line, a late refusal takes it off, and `live` brings out what stays.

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
    neighbours_list,
    older,
    older_git,
    parity,
    paths,
    pulls_ask,
    readings,
    threads,
    waits,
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
"""So long a piece has for each step before its lead hears of it. From the yes to the line half of the first 45 took 4 minutes, and the
slowest 35."""
_PAUSE_S, _MERGED = 30, 200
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

    def verdicts(self, direct: Collection[str] = ()) -> list[who_read.Word]:
        return [w if w.yes or w.ids[0].rpartition("..")[2] in direct else w._replace(ids=(w.ids[0].rpartition("..")[2],)) for w in self.words if w.yes or w.place.startswith("reading ")]  # fmt: skip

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


class Join(NamedTuple):
    commit: str
    tip: str
    tips: set[str]
    commits: set[str]
    back: str = ""


def refusals(state: Path, root: Path, line: str, its: Said, tips: set[str], base: str) -> dict[str, who_read.Answer]:  # fmt: skip
    words = its.verdicts()
    wanted = tips.intersection(w.ids[0] for w in words if not w.yes)
    if not wanted:
        return {}
    answers = who_read.answers(state, root, sorted(wanted | ({line} - {base})), [base], words, time.time(), lets_in=True, answered=its.reads.answered())  # fmt: skip
    return {p: answers[p] for p in wanted if answers[p].state in (who_read.NO, who_read.LOOK) and answers[p].words[0].ids == (p,)}  # fmt: skip


class Piece(NamedTuple):
    """What was handed in as one commit, by one or by several (`lines`). `why` it isn't going, and of what `kind` that is if its writer can do
    something about it."""

    tip: str
    lines: list[desk.Line]
    title: str = ""
    why: str = ""
    kind: str = ""
    prior: Join | None = None

    @property
    def name(self) -> str:
        return f"{self.lines[-1].unit if self.lines else self.title} {self.tip[:9]}"


def said(state: Path, now: float, tips: Collection[str] = ()) -> Said:
    """All that is known now. A verdict is known here before the look has taken it for a word of its reader."""
    world = desk.world(state, threads.machine())
    words, unheard = who_read.heard(state, now)
    refused = {one.rpartition("..")[2] for x in words if not x.yes for one in x.ids}
    reads = readings.known(state, world, now, refused | {*tips} | {x.tip for x in world.lines if x.ready and x.tip})  # fmt: skip
    silent = {x.machine: (x.why, x.itself) for x in unheard} | {name: (why, True) for name, why in world.lost.items()}  # fmt: skip
    return Said(world, reads, who_read.with_verdicts(words, reads), silent)


def to_read(state: Path, reads: readings.Known, piece: readings.Piece) -> tuple[dict[str, tuple[str, ...]], set[str]]:  # fmt: skip
    root, now = piece.folder, reads.world.at
    new = {x: part for x, part in live.between(root, piece.base, piece.tip).items() if x == piece.tip or x in piece.older}  # fmt: skip
    words, _ = who_read.known(state, now)
    its = Said(reads.world, reads, who_read.with_verdicts(words, reads), {})
    answers = who_read.answers(state, root, [*new], [piece.base], its.verdicts(), now, lets_in=True, answered=reads.answered())  # fmt: skip
    needed = {
        x: tuple(part.files) if len(part.parents) == 2 else ()
        for x, part in new.items()
        if answers[x].state in (who_read.NO, who_read.LOOK)
        or answers[x].state == who_read.NOBODY
        and not (len(part.parents) == 2 and live.needs_nobody(live.Plan(), part))
    }
    if not needed:
        desk.note(state, [f"covered.{piece.tip}"], now)
    merged, at = set(needed), piece.tip
    while at in new:
        merged.discard(at)
        at = next(iter(new[at].parents), "")
    return needed, merged


def approved(world: desk.World, tip: str) -> bool:
    return world.verdicts.get(tip) == readings.GO or tip not in world.verdicts and bool(world.mark(f"covered.{tip}").seen)  # fmt: skip


def _some(names: Sequence[str]) -> str:
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")  # fmt: skip


class Lands:
    """The main line of one project, and what may go there. `Pulls` is the same for one that lies at GitHub."""

    def __init__(self, config: paths.HarnessPaths, root: Path) -> None:
        self.state, self.root, self.how = config.state, root.resolve(), live.plan(root)  # fmt: skip
        self.folder = live.store(config, root).parent
        self.ref = f"refs/heads/{self.how.line}" if self.how.line else ""
        self.check = self.how.check if live.names_commit(self.how.check) else ""
        self.kept = cast(Row, files.read_state(self.folder / _KEPT, default={}))
        self.out, self.checked = dict[str, Join](), set[str]()
        self.replaced = set[str]()

    def keeps(self, **new: object) -> None:
        self.kept |= new
        files.atomic_write(self.folder / _KEPT, json.dumps(self.kept).encode())

    def line(self) -> str:
        return who_has.commits_of(self.root, [self.ref])[0] if self.ref else ""

    def handed(self, its: Said, line: str) -> list[Piece]:
        """What is handed in, not dealt with, and not on the line yet, the oldest first. What has its yes and is there by now is
        dealt with. What lay there before this program began stays with its lead, until somebody hands it in once more."""
        world, since = its.world, self.kept.get("since", time.time())
        lines = [x for x in world.latest() if x.ready and x.tip and (x.tip in self.out or x.when >= since and not world.dealt(x))]  # fmt: skip
        lines.sort(key=lambda x: x.when)
        found = dict[str, list[desk.Line]]()
        for tip, one in zip(who_has.commits_of(self.root, [x.tip for x in lines]), lines, strict=True):  # fmt: skip
            found.setdefault(tip, []).append(one)
        found.pop("", None)
        open_ = parity.outside(self.root, found, [line]) if found else {}
        there = [x for tip in found.keys() - open_ - self.out.keys() for x in found[tip]]  # fmt: skip
        desk.landed(self.state, [x for x in there if approved(world, x.tip)], world.at)
        self.replaced.clear()
        returned = {tip for tip, (_, why) in self.kept.get("back", {}).items() if why in (_CLASH, _RED)}  # fmt: skip
        returned.update(self.kept.get("replaced", ()))
        yes = (r for r in its.reads.readings if r.state == readings.GO and r.handed >= since and r.tip in open_)  # fmt: skip
        earlier_yes = {(world.now(r.writer), r.unit, world.now(r.lead)): r for r in sorted(yes, key=lambda r: r.handed)}  # fmt: skip
        for x in lines:
            old = earlier_yes.get((world.now(x.sender), x.unit, world.now(x.lead)))
            if not old or old.tip == x.tip or old.handed >= x.said:
                continue
            seen, todo = set[str](), [x.tip]
            while todo and old.tip not in seen:
                if (part := todo.pop()) in open_ and part not in seen:
                    seen.add(part)
                    todo.extend(open_[part])
            earlier = x._replace(tip=old.tip, said=old.handed, when=old.handed, at=old.at - (old.when - old.handed))  # fmt: skip
            if old.tip in returned:
                self.replaced.add(old.tip)
            elif old.tip in seen and not world.dealt(earlier):
                found.setdefault(old.tip, []).append(earlier)
        prior = {x.unit: self.out[x.tip] for x in (*its.reads.readings, *(x for x in world.lines if x.ready)) if x.tip in self.out}  # fmt: skip
        return [Piece(tip, lines, prior=self.out.get(tip) or prior.get(lines[-1].unit)) for tip, lines in found.items() if tip in open_ or tip in self.out]  # fmt: skip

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

    def _stuck(self, its: Said, line: str) -> dict[str, dict[tuple[threads.Address, str, threads.Address], tuple[str, str]]]:  # fmt: skip
        """By commit that isn't on the line, the open pieces that have it and can't go, each by its lead, name and writer, with its commit and who
        holds it, if it isn't only unread. Two leads can have the same name, and two writers of one lead as well."""
        world, on = its.world, dict[str, dict[tuple[threads.Address, str, threads.Address], tuple[str, str]]]()  # fmt: skip
        for x in (x for x in world.latest() if x.tip and not x.note):
            lead, why = world.now(x.lead), self.held(its, Piece(x.tip, [x]))
            goes = world.verdicts.get(x.tip) == readings.GO or (plan := its.reads.plan(lead, x.unit)) and not plan.target and not plan.joined  # fmt: skip
            if its.reads.stopped(lead, x.unit) or not world.dealt(x) and (why or x.ready and not goes):  # fmt: skip
                on.setdefault(x.tip, {})[lead, x.unit, world.now(x.sender)] = x.tip, why
        for commit, below in ((x, y) for x, its_ in parity.outside(self.root, {*who_has.commits_of(self.root, [*on])} - {""}, [line]).items() for y in its_):  # fmt: skip
            on.setdefault(below, {}).update(on.get(commit, {}))
        return on

    def judged(self, its: Said, line: str, some: Collection[Piece]) -> list[Piece]:
        """Each of these that has its yes or needs none, and why it can't go all the same."""
        found, answered, on = list[Piece](), its.reads.answered(), self._stuck(its, line) if some else {}  # fmt: skip
        picked = set[str]()
        for one in some:
            if all(x.key in picked for x in one.lines):
                continue
            new, read = live.between(self.root, line, one.tip), its.reads.of(one.tip)
            state = read.state if read else readings.VOID
            plans = [its.reads.plan(its.world.now(x.lead), x.unit) for x in one.lines]
            nobody = all(x and not x.target and not x.joined for x in plans)
            if one.prior and one.tip != one.prior.tip and self._git("merge-base", one.tip, one.prior.tip) != one.prior.tip:  # fmt: skip
                one = one._replace(prior=None)
            if not one.prior and state in (readings.OPEN, readings.FIX):
                continue
            mine = {(its.world.now(x.lead), x.unit) for x in one.lines}
            above = {who for who, (tip, _) in on.get(one.tip, {}).items() if tip != one.tip}  # fmt: skip
            others = {x: {who: why for who, (_, why) in on.get(x, {}).items() if who[:2] not in mine and who not in above} for x in new}  # fmt: skip
            parts, base = ([*new, *one.prior.tips], self.kept["watch"]) if one.prior else ([*new], line)  # fmt: skip
            answers = who_read.answers(self.state, self.root, parts, [base], its.verdicts(), time.time(), lets_in=not (one.prior and one.tip == one.prior.tip and state == readings.FIX), answered=answered)  # fmt: skip
            no = [x[:9] for x, a in answers.items() if a.state in (who_read.NO, who_read.LOOK)]  # fmt: skip
            unread = [x[:9] for x in new if answers[x].state == who_read.NOBODY and (not nobody or others[x]) and not live.needs_nobody(self.how, new[x])]  # fmt: skip
            if one.prior and (answers[one.tip].state != who_read.YES or any(answers[x].state in (who_read.NO, who_read.LOOK) for x in one.prior.tips)):  # fmt: skip
                continue
            if state != readings.GO and (no or unread):
                continue
            who, stuck = next(((who, why) for its_ in others.values() for who, why in its_.items() if why), (None, ""))  # fmt: skip
            if who:
                title = threads.one_line(its.world.titles.get(who[0], ("", 0))[0], 60)
                of = "" if who[0] in {x for x, _ in mine} else f" of “{title}”" if title else " of another lead"  # fmt: skip
                stuck = f"it shares commits with {who[1]}{of}: {stuck}"
            kind, why = ("", why) if (why := self.held(its, one)) else (_ALONG, stuck)
            if not why:
                why = f"a reader has said no to {_some(no)} in it" if no else f"no reader has said yes to {_some(unread)}, which it brings along" if unread else ""  # fmt: skip
                kind = _ALONG if why else ""
            title = live.titled(new) or one.name
            if not why and (prior := one.prior) and self._git("merge-base", one.tip, prior.back) == prior.back:  # fmt: skip
                one = one._replace(prior=None)
                if any(prior.back in older_git.reverts(x.text) for x in new.values()):
                    title += f"\n\nThis reverts commit {prior.back}."
                else:
                    kind, why = _RED, f"the piece is missing. Run `git revert {prior.back}` or record `This reverts commit {prior.back}.` if restored by hand"  # fmt: skip
            found.append(one._replace(title=title, why=why, kind=kind))
            if not why:
                picked.update(x.key for x in one.lines)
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
        if "watch" not in self.kept:
            self.keeps(watch=line)
        self.blocked = set[str]()
        if self._remove(its, line):
            return True
        handed, back = self.handed(its, line), cast(Row, self.kept.get("back", {}))
        for tip in back.keys() - {x.tip for x in handed}:
            who_hears.matter(self.state, f"{desk.LANDS}{tip}", "", "")
        self.keeps(back={x.tip: back[x.tip] for x in handed if x.tip in back}, replaced=sorted(self.replaced))  # fmt: skip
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
        if self.blocked and picked and not self.blocked.difference(refusals(self.state, self.root, new, its, self.blocked, self.kept["watch"])):  # fmt: skip
            self.keeps(waits=[f"{x.name} waits for the refused piece to come off the main line." for x in picked] + waits)  # fmt: skip
            return False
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

    def joins(self, line: str) -> list[Join]:
        on, out = dict[str, Join](), dict[str, Join]()
        start = self.kept.get("watch", line)
        raw = calm_git.look(self.root, "log", "--first-parent", "--reverse", "--format=%H %T %P%x00%B%x01", f"{start}..{line}", "--").decode(errors="replace")  # fmt: skip
        for row in raw.split("\1")[:-1]:
            head, _, body = row.partition("\0")
            commit, tree, parent, *other = head.split()
            undo = next(iter(older_git.reverts(body)), "")
            if not other and undo in on and self._reverse(parent, undo) == [tree]:
                out[commit] = on.pop(undo)._replace(back=commit)
                self.checked.add(commit)
            if len(other) == 1:
                tip = other[0]
                if undo in out and (self._merged(parent, tip) if self._git("merge-base", tip, undo) == undo else self._restore(parent, undo, tip)) == [tree]:  # fmt: skip
                    prior = out.pop(undo)
                    self.checked.add(commit)
                    on[commit] = Join(commit, tip, prior.tips | {tip}, prior.commits | {commit})  # fmt: skip
                else:
                    on[commit] = Join(commit, tip, {tip}, {commit})
        return [*on.values(), *out.values()]

    def refused(self, its: Said, line: str, pieces: Sequence[Join]) -> dict[str, who_read.Answer]:  # fmt: skip
        tips = {p for x in pieces if not x.back for p in x.tips}
        return refusals(self.state, self.root, line, its, tips, self.kept.get("watch", line))  # fmt: skip

    def _remove(self, its: Said, line: str) -> bool:
        pieces = self.joins(line)
        self.out = {x.tip: x for x in pieces if x.back}
        self.blocked.update(self.refused(its, line, pieces))
        handed = {x.tip: x for x in its.world.lines if x.ready}
        told, failed = self.kept.get("told", []), self.kept.get("failed", {})
        for x in reversed(pieces):
            key = f"refused.{x.commit}"
            if not x.back and x.tips.isdisjoint(self.blocked):
                if failed.pop(x.commit, None) is not None:
                    who_hears.matter(self.state, key, "", "")
                    self.keeps(failed=failed)
                continue
            if x.back in told or not x.back and failed.get(x.commit) == [line, self.check]:  # fmt: skip
                continue
            hand, read = handed.get(x.tip), its.reads.of(x.tip)
            unit = hand.unit if hand else read.unit if read else "MAIN LINE"
            if x.back:
                to = hand.sender if hand else read.writer if read else None
                text = f"A reader refused {unit}, now off the line. Fix on {x.tip[:9]}. If you merged main, run `git revert {x.back}` or log a manual return with `This reverts commit {x.back}.` Hand in again."
                if who_hears.matter(self.state, key, unit, text, to=to, folder=self.root):  # fmt: skip
                    self.keeps(told=[*self.kept.get("told", []), x.back])
                continue
            one = Piece(x.tip, [hand] if hand else [], unit, kind="remove", prior=x)
            tree, *clashes = self._reverse(line, x.commit)
            if clashes:
                why, failed[x.commit] = f"it clashes in {_some(clashes)}", []
            else:
                new = self._commits(tree, line, one)
                wrong, late = self._checked(line, new)
                if not (wrong or late):
                    return self._moves(line, new, [one])[0]
                names = self._git("diff-tree", "-r", "--name-only", line, new).splitlines()  # fmt: skip
                why = f"the check of {_some(names)} failed. {wrong or late}"
                failed[x.commit] = [line, self.check] if wrong else []
            text = f"A reader said no to {one.name}. It is still on the main line because {why}"
            if who_hears.matter(self.state, key, unit, threads.one_line(text, desk.LETTERS), folder=self.root):  # fmt: skip
                self.keeps(failed=failed)
        return False

    def _reverse(self, line: str, commit: str) -> list[str]:
        return self._merged(f"{commit} -- {line}", f"{commit}^1", "-c", "merge.union.driver=git merge-file -q %A %O %B")  # fmt: skip

    def _restore(self, line: str, back: str, tip: str) -> list[str]:
        tree, *clashes = self._reverse(line, back)
        if clashes:
            return [tree, *clashes]
        base = self._git("merge-base", line, tip)
        return self._merged(f"{base} -- {tree}", tip, "-c", "merge.union.driver=git merge-file -q %A %O %B")  # fmt: skip

    def _joined(self, line: str, pieces: Sequence[Piece]) -> tuple[str, list[Piece], list[Piece]]:  # fmt: skip
        """One state with all that join, what is in it, and what clashes with the line itself. What only clashes with another one that is
        in it waits until that one is on the line. Each gets a join of its own, also if it has the line in it already: the first parent
        of what comes onto the line is always the line as it was, and the release goes along those."""
        at, picked, clashes = line, list[Piece](), list[Piece]()
        for one in pieces:
            if not (before := self._git("merge-base", at, one.tip)):
                clashes.append(one._replace(kind=_CLASH, why="it has no commit in common with today's main line"))  # fmt: skip
                continue
            tree, *stuck = self._restore(at, one.prior.back, one.tip) if one.prior else self._merged(at, one.tip)  # fmt: skip
            if not stuck and (one.prior or not (stuck := self._undone(before, at, one.tip, tree))):  # fmt: skip
                at = self._commits(tree, at, one)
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
        parent, title = f"parent {one.tip}\n", f"Join {one.title}"
        if prior := one.prior:
            if one.kind == "remove":
                parent, title = "", f'Revert "{self._git("log", "-1", "--format=%s", prior.commit)}"'  # fmt: skip
            title += f"\n\nThis reverts commit {prior.back or prior.commit}."
        return self._git("hash-object", "-t", "commit", "-w", "--stdin", data=f"tree {tree}\nparent {line}\n{parent}author {who}\ncommitter {who}\n\n{title}\n")  # fmt: skip

    def _checked(self, old: str, new: str) -> tuple[str, str]:
        """What says no to this state, or else why nobody could look at it. Both are empty if it is green. The last one that was is
        kept, so that neither this nor the release (`live`) checks the same tree against the same one again."""
        if self.green(old, new):
            return "", ""
        logs = [self.folder / f"landing-{x}.log" for x in ("first", "check")]
        for log in logs:
            log.unlink(missing_ok=True)
        with ThreadPoolExecutor(1) as beside:
            full = beside.submit(live.call, self.check or "true", self.root, {"COMMIT": new, "LIVE": old, "PLACE": ""}, self.how.limit_s, logs[1])  # fmt: skip
            try:
                wrong, late = live.first(self.root, self.how, old, new, logs[0]), ""
            except live.Unseen as exc:
                wrong, late = list[str](), exc.said
        if (its := full.result()).code in (None, live.AGAIN):
            late = its.last
        elif its.code:
            wrong.append(its.last)
        if not wrong and not late:
            self.keeps(green=[old, new, self.check])
        return " ".join(wrong), late

    def green(self, old: str, new: str) -> bool:
        """Whether this was the last state that was green, by the check that counts now: the piece itself can have changed it. One that doesn't
        name `$COMMIT` was never asked here. If it asks for `$LIVE`, only compared with the same version."""
        before, at, check = (*self.kept.get("green", []), "", "", "")[:3]
        return (at, check) == (new, self.how.check) and (old in (before, new) or "LIVE" not in check)  # fmt: skip

    def _moves(self, line: str, new: str, picked: Sequence[Piece]) -> tuple[bool, str]:
        """Judge by all that was said until now, and move the line while nobody can say anything more. True if it went, or if something
        has changed and has to be looked at anew. Else why it stays. Where something has changed, or people never stop saying something,
        the look of the next minute begins once more in any case."""
        tips, state = {x.tip for x in picked}, self.state
        for _ in range(_TRIES):
            who_read.hears(state, now := time.time())
            its = said(state, now)
            if picked[0].kind == "remove" and (prior := picked[0].prior):
                valid = bool(self.refused(its, line, [prior]))
            else:
                valid = tips == {x.tip for x in self.judged(its, line, [x for x in self.handed(its, line) if x.tip in tips]) if not x.why}  # fmt: skip
            if not valid:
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


class Pulls(Lands):
    """The main line lies at GitHub. A piece gets there by our own pull request that ends with it, squashed, once all its checks there are
    green."""

    def __init__(self, config: paths.HarnessPaths, root: Path) -> None:
        super().__init__(config, root)
        self.ref, self.branch = f"refs/remotes/{self.how.line}", self.how.line.removeprefix(live.REMOTE)  # fmt: skip
        self.pulls, self.at_work = dict[str, Row](), False
        self.rejected: set[str] = set()

    def one(self) -> bool:
        """Checks take ten minutes. While some are at work it looks again every half minute, also at what got its yes meanwhile."""
        self.at_work = False
        if not pulls_ask.fetched(self.root, self.branch):
            self.keeps(waits=["GitHub doesn't answer."])
            return False
        if super().one():
            return True
        if self.at_work:
            waits.apart(_PAUSE_S)
        return self.at_work

    def handed(self, its: Said, line: str) -> list[Piece]:
        """Squashed, it lies there as another commit."""
        return [x for x in super().handed(its, line) if x.tip not in self.kept.get("merged", []) and x.tip not in self.rejected]  # fmt: skip

    def _remove(self, its: Said, line: str) -> bool:
        merged = self.kept.get("numbers", {})
        tips = set(who_has.commits_of(self.root, [*merged])) - {""} if merged else set[str]()  # fmt: skip
        self.rejected = set(refusals(self.state, self.root, line, its, tips, line))
        for tip in self.rejected:
            who_hears.matter(self.state, f"refused.{tip}", "MAIN LINE", f"A reader said no to pull request #{merged[tip]} ({tip[:9]}), already merged into {self.branch}.", folder=self.root)  # fmt: skip
        return False

    def _joined(self, line: str, pieces: Sequence[Piece]) -> tuple[str, list[Piece], list[Piece]]:  # fmt: skip
        """The first that can be merged, and what the others wait for."""
        found = pulls_ask.into(self.root, self.branch) if pieces else {}
        self.pulls, later = found or {}, list[Piece]()
        merged = [x.tip for x in pieces if self.pulls.get(x.tip, {}).get("state") == "MERGED"]  # fmt: skip
        came = cast(dict[str, str], self.kept.get("came_as", {})) | {x: str(cast(Row, self.pulls[x].get("mergeCommit") or {}).get("oid", "")) for x in merged}  # fmt: skip
        self.keeps(merged=[*self.kept.get("merged", []), *merged][-_MERGED:], came_as=dict([*came.items()][-_MERGED:]))  # fmt: skip
        desk.landed(self.state, [x for one in pieces if one.tip in merged for x in one.lines], time.time())  # fmt: skip
        for one in (x for x in pieces if x.tip not in merged):
            pull = self.pulls.get(one.tip)
            why, kind = "its checks at GitHub are at work", ""
            if not pull or pull["state"] != "OPEN":
                why = "GitHub doesn't answer" if found is None else "no open pull request of ours ends with it"  # fmt: skip
            elif pull["mergeable"] == "CONFLICTING":
                why, kind = "its pull request clashes with today's main line", _CLASH
            else:
                red, done = pulls_ask.checks(self.root, pull)
                if done:
                    return one.tip, [one], later
                if red:
                    why, kind = f"red at GitHub: {_some(red)}", _RED
                self.at_work |= not red
            later.append(one._replace(why=why, kind=kind))
        return line, [], later

    def _checked(self, old: str, new: str) -> tuple[str, str]:
        """GitHub has checked it."""
        return "", ""

    def _moves(self, line: str, new: str, picked: Sequence[Piece]) -> tuple[bool, str]:
        """Judge by all that was said until now, and merge just this commit."""
        who_read.hears(self.state, now := time.time())
        its = said(self.state, now)
        if not any(not x.why for x in self.judged(its, line, [x for x in self.handed(its, line) if x.tip == new])):  # fmt: skip
            return True, ""
        done = pulls_ask.squash(self.root, self.pulls[new])
        if done:
            numbers = self.kept.get("numbers", {}) | {new: self.pulls[new]["number"]}
            self.keeps(numbers=dict([*numbers.items()][-_MERGED:]))
        return done, "" if done else "GitHub doesn't merge its pull request"


def of(config: paths.HarnessPaths, root: Path) -> Lands:
    return (Pulls if live.plan(root).line.startswith(live.REMOTE) else Lands)(config, root)  # fmt: skip


def _at(one: Piece) -> list[float]:
    """When it was handed in, by the clock of its writer. As it is known here, that shifts a little each time that the machine is heard."""
    return [x.at for x in one.lines]


def begins(config: paths.HarnessPaths, root: Path, now: float) -> None:
    """From now on what is handed in goes by itself. Each machine notes that when it gets this program, all in the same minutes, so that each can
    show who puts a piece on the line."""
    it = of(config, root)
    if "watch" not in it.kept and (line := it.line()):
        try:
            with files.exclusive_lock(it.folder / _LOCK, timeout_s=0):
                Lands(config, root).keeps(since=it.kept.get("since", now), watch=line)
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise


def by_itself(state: Path, repos: Collection[str]) -> dict[str, Row]:
    """Those of these repositories whose hand-ins go onto the line without anybody, with what is noted there: since when (`since`), and what
    waits. A hook asks this at each step, so it asks no Git."""
    found = dict[str, Row]()
    for id_, root in older.repositories(state).items():
        with suppress(HarnessError, OSError):
            if id_ in repos and (kept := cast(Row, files.read_state(state / "live" / id_[:16] / _KEPT, default={}))).get("since"):  # fmt: skip
                how = live.plan(root)
                if live.goes_by_itself(how) and how.line:
                    found[id_] = kept
    return found


def on_way(state: Path, world: desk.World, lines: Iterable[desk.Line]) -> dict[str, str]:  # fmt: skip
    """Which of these are read and go onto the line by themselves, by their keys, and where each is that has its yes, in words. Their lead has
    nothing to do with them. What is over isn't on its way any more."""
    ready = {x: desk.repo_of(world, x) for x in lines if x.ready and x.tip and not world.dealt(x)}  # fmt: skip
    mains = by_itself(state, {*ready.values()}) if ready else {}
    back = {x.sender[1] for x in world.asks if x.sender[1].startswith(desk.LANDS) and world.open(x)}  # fmt: skip
    found = dict[str, str]()
    for one, repo in ready.items():
        if not (main := mains.get(repo)):
            continue
        if not approved(world, one.tip):
            found[one.key] = ""
            continue
        stops = (why for x in main.get("waits", ()) if (why := x.partition(f" {one.tip[:9]}")[2]).startswith((": ", " is being")))  # fmt: skip
        why, has = next(stops, "").strip(" :."), f"{desk.LANDS}{one.tip}" in back
        if why.startswith("is ") or not why and not has and world.at - one.when < ON_WAY_S:  # fmt: skip
            found[one.key] = f", and {why or 'goes onto the main line by itself'}"
        else:
            found[one.key] = f", and isn't on the main line: {why or '`harness live` says more'}{', and its writer has it back' if has else ''}"  # fmt: skip
    return found


def later(state: Path, world: desk.World, lines: Collection[desk.Line]) -> list[desk.Line]:  # fmt: skip
    """These lines as their lead hears of them. What goes onto the line by itself is news only once nothing has moved it for `ON_WAY_S`: no
    reader, no verdict and no repair. So it is also for somebody who has seen it on its way."""
    way = on_way(state, world, lines)
    return [x._replace(at=x.at + ON_WAY_S, when=x.when + ON_WAY_S) if x.key in way else x for x in lines]  # fmt: skip


def _named(its: Said, one: Piece) -> list[tuple[object, ...]]:
    """Whom its lead has named to read it, or that nobody has to."""
    plans = [its.reads.plan(its.world.now(x.lead), x.unit) for x in one.lines]
    return [x[:-1] for x in plans if x]


def _steady(why: str) -> str:
    """Without what stands behind the colon: since when, which is another text each minute."""
    return why.partition(":")[0]


def due(config: paths.HarnessPaths, root: Path, now: float) -> None:
    """Once a minute, from the look that runs anyway. It begins where the line is new, or where something was handed in or said."""
    it = of(config, root)
    if not (line := it.line()) or "since" not in it.kept:
        return
    its, before = said(config.state, now), cast(Row, files.read_state(it.folder / _LOOKED, default={}))  # fmt: skip
    signs = [f"{x.tip} {_at(x)} {_named(its, x)} {(read := its.reads.of(x.tip)) and read.state} {_steady(it.held(its, x))}" for x in it.handed(its, line)]  # fmt: skip
    if signs or any(not x.yes for x in its.verdicts()):
        signs += [line, neighbours_list.digest(sorted((x.place, x.line, x.nth, x.yes, x.ids) for x in its.words))]  # fmt: skip
    if (before.get("signs", []) != signs or signs and now - before["at"] >= live.AWAY_S) and not live.busy(it.folder / _LOCK):  # fmt: skip
        files.atomic_write(it.folder / _LOOKED, json.dumps({"signs": signs, "at": now}).encode())  # fmt: skip
        live.begin(root, lands=True)
