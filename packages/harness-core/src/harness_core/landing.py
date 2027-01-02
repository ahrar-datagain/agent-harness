import json
import re
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    calm_git,
    catalog,
    desk,
    desk_return,
    files,
    goes_on,
    live,
    migration_view,
    neighbours,
    neighbours_list,
    older,
    older_git,
    own_changes,
    parity,
    paths,
    places,
    places_linked,
    pulls_ask,
    readings,
    return_range,
    review_captain,
    rules_source,
    threads,
    waits,
    who_has,
    who_hears,
    who_read,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import is_harness
from harness_core.places_files import Stays

type Row = dict[str, Any]
type _Marks = tuple[tuple[str, tuple[str, ...]], ...]
type _Approval = tuple[desk.Line, str, str, threads.Address, str]

_KEPT, _LOOKED, _LOCK = "landing.json", "landing-looked.json", "landing.lock"
_TRIES: Final = 5
ON_WAY_S: Final = 3600
_PAUSE_S, _MERGED = 30, 200
_RED, _CLASH, _ALONG = "red", "clash", "along"
_GITHUB_RED: Final = "github-red"
_RETURNED: Final = (_CLASH, _RED, _GITHUB_RED)
_ANEW: Final = "commit, and hand it in once more"
_DOES: Final = {
    _RED: f"Repair it, {_ANEW}",
    _GITHUB_RED: f"If the checks pass on a rerun, it goes by itself. Otherwise repair it, {_ANEW}",
    _CLASH: f"Merge the main line into your branch, {_ANEW}",
    _ALONG: f"It goes by itself once these are there. Or take them out, {_ANEW}",
}


class Said(NamedTuple):
    world: desk.World
    reads: readings.Known
    words: list[who_read.Word]
    silent: dict[str, tuple[str, bool]]
    linked: Mapping[_Approval, _Marks] = MappingProxyType({})
    missing_returns: frozenset[str] = frozenset()
    comparison: desk_return.Checked | None = None

    def verdicts(self, direct: Collection[str] = ()) -> list[who_read.Word]:
        return [
            w if w.yes or w.ids[0].rpartition("..")[2] in direct else w._replace(ids=(w.ids[0].rpartition("..")[2],))
            for w in who_read.validated(self.words, self.reads)
            if w.yes or w.place.startswith("reading ")
        ]

    def facts(self) -> tuple[object, ...]:
        world, reads = self.world, self.reads
        return (
            {x.id for x in world.asks if x.kind == desk.DONT and world.open(x)},
            {(x.key, x.sender, x.tip, bool(world.dealt(x))) for x in world.latest() if x.ready},
            {(x.id, x.state, x.replacement) for x in reads.readings},
            {(x.who, x.unit, x.stops) for x in reads.stops},
            {(x.lead, x.unit, bool(x.target), x.joined) for x in reads.plans},
            {(x.place, x.line, x.nth, x.yes, x.ids) for x in self.words},
            reads.answered(),
            {(name, bool(why)) for name, why in world.machines.items()},
            bool(world.trouble),
            {(name, itself) for name, (_, itself) in self.silent.items()},
            self.linked,
            self.missing_returns,
        )


class Join(NamedTuple):
    commit: str
    tip: str
    tips: set[str]
    commits: set[str]
    back: str = ""


def refusals(state: Path, root: Path, line: str, its: Said, tips: set[str], base: str) -> dict[str, who_read.Answer]:
    words = its.verdicts()
    wanted = tips.intersection(w.ids[0] for w in words if not w.yes)
    if not wanted:
        return {}
    answers = who_read.answers(state, root, sorted(wanted | ({line} - {base})), [base], words, time.time(), lets_in=True, answered=its.reads.answered())
    return {p: answers[p] for p in wanted if answers[p].state in (who_read.NO, who_read.LOOK) and answers[p].words[0].ids == (p,)}


class Piece(NamedTuple):
    tip: str
    lines: list[desk.Line]
    title: str = ""
    why: str = ""
    kind: str = ""
    prior: Join | None = None
    guides: bool = False
    low: review_captain.Check | None = None

    @property
    def name(self) -> str:
        return f"{self.lines[-1].unit if self.lines else self.title} {self.tip[:9]}"


def _offered(r: readings.Reading, offer: Row, required: str, now: float) -> bool:
    provider, _, executed = r.model.partition("/")
    model = r.target.get("model")
    if (required and provider != required) or provider != r.target.get("providerInstanceId") or not isinstance(model, str):
        return False
    if r.target.get("environmentId", r.reader[0]) != r.reader[0] or (used := places.used(offer, provider, model, now)) is None:
        return False
    if not any(r.repo in p["repos"] and p["id"] == r.target.get("projectId", p["id"]) for p in offer["projects"]):
        return False
    readers = offer["fresh"].get("readers")
    models = readers or offer["fresh"].get("review", ())
    if executed == model:
        return any((a["providerInstanceId"], a["model"]) == (provider, model) for a in models)

    if (
        used >= places.FULL
        or not isinstance(r.target.get("options"), dict)
        or r.target.keys() - {"environmentId", "projectId", "providerInstanceId", "model", "options"}
    ):
        return False
    options: Row = r.target["options"]
    if len(options) != 1 or catalog.credited(model, executed)[0] != model:
        return False
    key, effort = next(iter(options.items()))
    if key not in catalog.EFFORT_IDS or executed != f"{model}-{effort}":
        return False
    if any((a["providerInstanceId"], a["model"]) == (provider, executed) for a in models):
        return False
    return any(
        (a["providerInstanceId"], a["model"]) == (provider, model)
        and (
            "options" not in a and a.get("effort") == key and isinstance(a.get("tiers"), list) and effort in a["tiers"]
            if readers
            else a.get("options") == options
        )
        for a in models
    )


def _returns(
    reads: readings.Known, words: Sequence[who_read.Word], current: neighbours_list.World, required: str, pending: set[tuple[str, str]]
) -> dict[tuple[str, str], tuple[_Marks, frozenset[str]]]:
    world = reads.world
    raw = defaultdict[str, set[who_read.Word]](set)
    votes = Counter[threads.Address]()
    for w in words:
        if w.place.startswith("reading ") and w.at > 0:
            raw[w.place].add(w._replace(at=0, order=()))
            votes[w.who] += 1
    seen = {r.id: r for r in reads.readings}
    issued = {word.order.id: word.order for word in words if word.order}
    reported = Counter(r.id for r in reads.readings)
    active = Counter(r.reader for r in reads.readings)
    refused = defaultdict[tuple[str, str, threads.Address], float](float)
    for reading in (*reads.readings, *reads.retained):
        if reading.state == readings.FIX:
            key = reading.repo, reading.unit, world.now(reading.lead)
            refused[key] = max(refused[key], reading.when, reading.ended)
    result = dict[tuple[str, str], tuple[_Marks, frozenset[str]]]()
    for writer, (shift, data) in world.readings.items():
        previous = dict[threads.Address, readings.Reading]()
        proven = dict[str, readings.Reading]()
        fixes = defaultdict[threads.Address, set[str]](set)
        marks = defaultdict[threads.Address, list[tuple[str, tuple[str, ...]]]](list)
        copies = Counter(row["id"] for row in data.get("returns", ()))
        unnamed = {row["id"] for row in data.get("readings", ()) if not row.get("target")}
        for row in sorted(data.get("returns", ()), key=lambda one: one["at"]):
            order = readings.reported(writer, row, shift)
            old = previous.get(order.reader)
            known = seen.get(order.id)
            past = issued.get(order.id)
            original = order.lead
            lead = who_hears.brought(world, order.writer, order.lead, order.when, unit=order.unit, tip=order.tip)
            order = order._replace(lead=lead)
            previous[order.reader] = order
            if past and (past.writer, past.lead, past.repo, past.at, past.completed) != (order.writer, original, order.repo, order.at, row["ended"]):
                continue
            if known and order._replace(found=known.found, why=known.why, ticket=known.ticket) != known:
                continue
            name = "" if writer == world.here else world.told[writer][0]
            word = who_read.verdict(order.id, 0, order.unit, order.state, order.base, order.tip, order.reader, order.model, order.also)
            if (
                copies[order.id] != 1
                or reported[order.id] > 1
                or order.id in unnamed
                or order.state not in (readings.GO, readings.FIX)
                or not re.fullmatch("[0-9a-f]{8}", order.id)
                or not 0 < order.handed <= order.when <= order.ended <= world.at
                or order.began <= 0
                or not order.base
                or not row["target"]
                or order.reader[0] not in current.offers
                or not _offered(order, current.offers[order.reader[0]], required, world.at)
                or raw[word.place] != {word._replace(machine=name)}
                or world.now(order.reader) != order.reader
                or world.now(order.writer) != order.writer
                or order.reader == order.writer
            ):
                continue
            links = row["mends"]
            if old is None:
                if order.reader[1] != readings.OURS + order.id or order.round != 1 or any(weight and weight != "LOW" for _, _, weight in links):
                    continue
            else:
                if (
                    old.id not in proven
                    or old.ended > order.handed
                    or (old.repo, world.now(old.lead), old.writer) != (order.repo, world.now(order.lead), order.writer)
                    or order.round != readings.rounds(old) + 1
                ):
                    continue
                if old.unit != order.unit:
                    first, earlier = seen.get(old.id), issued.get(old.id)
                    if not first or not known or not earlier or not past or (writer, order.id) not in pending:
                        continue
                    if (
                        not first.ticket.strip()
                        or first.ticket != known.ticket
                        or old.ticket not in ("", first.ticket)
                        or order.ticket not in ("", first.ticket)
                    ):
                        continue
                    if old.state != readings.GO or order.state != readings.GO or not old.unit or not order.unit:
                        continue
                    if any(refused[order.repo, unit, world.now(order.lead)] >= old.when for unit in (old.unit, order.unit)):
                        continue
                    numbers = tuple(number for number, _, _ in links)
                    points = [(source, weight) for _, source, weight in links if (source, weight) != ("unlinked", "")]
                    if (
                        order.reader[1] != readings.OURS + old.id
                        or votes[order.reader] != 2
                        or active[order.reader] != 2
                        or order.reader == world.now(order.lead)
                        or not old.at <= old.began <= earlier.completed
                        or not order.at <= order.began <= past.completed
                        or old.ended >= order.handed
                        or reads.stopped(world.now(old.lead), old.unit)
                        or not points
                        or len(set(numbers)) != len(numbers)
                        or any(source != old.id or weight not in readings.ALL_WEIGHTS or weight == "LOW" for source, weight in points)
                    ):
                        continue
                    result[writer, order.id] = ((order.tip, numbers),), frozenset()
                    continue
                if old.state == readings.GO and not any(weight != "LOW" for _, _, weight in links):
                    continue
                if any(not (source := proven.get(id_)) or source.reader != order.reader or weight not in readings.ALL_WEIGHTS for _, id_, weight in links):
                    continue
                if links:
                    marks[order.reader].append((order.tip, tuple(number for number, _, _ in links)))
            proven[order.id] = order
            if order.state == readings.FIX:
                fixes[order.reader].add(order.id)
            else:
                if (writer, order.id) in pending:
                    result[writer, order.id] = tuple(marks[order.reader]), frozenset(fixes[order.reader])
                fixes[order.reader].clear()
    return result


def _linked(state: Path, reads: readings.Known, words: Sequence[who_read.Word], silent: Collection[str]) -> dict[_Approval, _Marks]:
    world = reads.world
    missing = world.unread | world.unseen | world.lost.keys() | set(silent)
    known = world.machines.keys() | world.listed.keys() | world.told.keys() | missing
    pending = [(x, r) for x in world.lines if x.ready and (r := reads.of(x.tip)) and r.state == readings.GO and r.reader[0] not in known]
    if not pending:
        return {}
    with suppress(*readings.broken(), Stays, AttributeError):
        with neighbours.opened(state) as db:
            if db is None:
                return {}
            current = neighbours_list.placement(db)
        ways = dict[str, str]()
        peers = places_linked.routes(paths.resolve(), current, ways)
        required = goes_on.required()
        reported = {(m, row["id"], row["tip"]) for m, (_, data) in world.readings.items() for row in data.get("readings", ()) if row.get("target")}
        heard = {w._replace(at=0, order=()) for w in words if w.place.startswith("reading ") and w.at > 0}
        by_id = {r.id: r for r in reads.readings}
        prior = defaultdict[str, set[str]](set)
        for no, go in reads.answered():
            prior[go].add(no)

        def confirmed(r: readings.Reading) -> bool:
            writer = r.writer[0]
            if not (r.handed > 0 and r.began > 0 and r.ended > 0 and r.base and re.fullmatch("[0-9a-f]{8}", r.id)):
                return False
            name = "" if writer == world.here else world.told[writer][0]
            word = who_read.verdict(r.id, 0, r.unit, r.state, r.base, r.tip, r.reader, r.model, r.also)
            return (writer, r.id, r.tip) in reported and word._replace(machine=name) in heard

        returns = _returns(reads, words, current, required, {(r.writer[0], r.id) for _, r in pending})
        marked = {(m, row["id"]): row["mends"] for m, (_, data) in world.readings.items() for row in data.get("returns", ()) if row["mends"]}
        across_units = {
            key: marked[key]
            for _, order in pending
            if (key := (order.writer[0], order.id)) in returns and key in marked
            if (first := by_id.get(order.reader[1].removeprefix(readings.OURS))) and first.unit != order.unit
        }
        independent: set[tuple[str, str]] | None = None
        if across_units:
            from harness_core import review_repairs

            with suppress(*readings.broken(), AttributeError):
                owner, part = next(iter(older.parts(state, world).items()), ("", dict[str, Any]()))
                board = part.get("board", {})
                current_board = owner not in missing and (owner == world.here or 0 <= world.at - world.listed.get(owner, 0) < neighbours.SILENT_S)
                if current_board and board.get("list") and board.get("turn", 0) > 0 and not part.get("trouble"):
                    independent = review_repairs.separate(state, reads)
        found = dict[_Approval, _Marks]()
        for x, r in pending:
            machine, thread = r.reader
            writer = x.sender[0]
            if machine in current.unread or machine not in current.routes or not peers.get(ways.get(machine, ""), {}).get("limited"):
                continue
            if (r.writer, r.lead, r.unit, r.repo) != (x.sender, x.lead, x.unit, desk.repo_of(world, x)) or {writer, x.lead[0]} & missing:
                continue
            if not 0 <= world.at - world.listed.get(writer, 0) < neighbours.SILENT_S:
                continue
            before = prior[r.id]
            if r.round != len(before) + 1 or not confirmed(r):
                continue
            marks, verified = returns.get((writer, r.id), ((), frozenset[str]()))
            if links := across_units.get((writer, r.id)):
                if (
                    independent is None
                    or x.ticket != r.ticket
                    or x.said != r.handed
                    or world.newest.get((x.sender, x.unit)) != x
                    or world.dealt(x)
                    or any(((r.repo, number) in independent) != (source == "unlinked") for number, source, _ in links)
                ):
                    continue
            if before - by_id.keys():
                if verified != frozenset(before):
                    continue
            else:
                active = [by_id[id_] for id_ in before]
                original = min(active, key=lambda old: old.when, default=r)
                if not marks and (thread != readings.OURS + original.id or (writer, original.id) in marked):
                    continue
                if any(old.reader != r.reader or old.writer != r.writer or old.state != readings.FIX or not confirmed(old) for old in active):
                    continue
            if _offered(r, current.offers[machine], required, world.at):
                found[x, r.repo, r.id, r.reader, r.model] = marks
        return found
    return {}


def said(state: Path, now: float, tips: Collection[str] = (), *, comparison: desk_return.Checked | None = None) -> Said:
    world = desk.world(state, threads.machine())
    if comparison:
        comparison.add(world)
    words, unheard = who_read.heard(state, now)
    refused = {one.rpartition("..")[2] for x in words if not x.yes for one in x.ids}
    reads = readings.known(state, world, now, refused | {*tips} | {x.tip for x in world.lines if x.ready and x.tip}).with_history(words)
    silent = {x.machine: (x.why, x.itself) for x in unheard} | {name: (why, True) for name, why in world.lost.items()}
    missing = frozenset(
        tip
        for w in words
        if w.yes and w.ids and w.place.startswith("reading ") and w.who[0] not in world.machines
        if w.who[1].startswith(readings.OURS) and w.who[1] != readings.OURS + w.place.removeprefix("reading ")
        for tip in [w.ids[0].rpartition("..")[2]]
        if not (r := reads.of(tip)) or r.reader != w.who or w.place != f"reading {r.id}"
    )
    return Said(world, reads, who_read.with_verdicts(words, reads), silent, _linked(state, reads, words, silent), missing, comparison)


def _prior_refusals(reads: readings.Known, parent: readings.Reading, older: Collection[str]) -> list[readings.Reading]:
    prior = [
        old
        for oid in older
        if (old := reads.of(oid, parent.writer)) and old.state == readings.FIX and (old.repo, old.unit, old.lead) == (parent.repo, parent.unit, parent.lead)
    ]
    return prior if any(old.replacement for old in prior) or len({old.reader for old in prior}) > 1 else []


def to_read(
    state: Path,
    reads: readings.Known,
    piece: readings.Piece,
    *,
    mends: dict[str, list[str]] | None = None,
    integration: Row | None = None,
    checking: Sequence[who_read.Word] | None = None,
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    root, now = piece.folder, reads.world.at
    new = {x: part for x, part in live.between(root, piece.base, piece.tip).items() if x == piece.tip or x in piece.older}
    words = who_read.known(state, now)[0] if checking is None else checking
    its = Said(reads.world, reads, who_read.with_verdicts(words, reads), {})
    answers = who_read.answers(
        state, root, [*new], [piece.base], its.verdicts(), now, lets_in=True, answered=reads.with_history(words).answered(), cache_patches=checking is None
    )
    needed = {
        x: tuple(part.files) if len(part.parents) == 2 else ()
        for x, part in new.items()
        if answers[x].state in (who_read.NO, who_read.LOOK)
        or answers[x].state == who_read.NOBODY
        and not (len(part.parents) == 2 and live.needs_nobody(live.Plan(), part))
    }
    if mends is not None:
        mends.update({oid: older_git.mended(new[oid].text) for oid in needed if new[oid].files or len(new[oid].parents) != 1})
    at, later = piece.tip, list[str]()
    while integration is not None and at in needed and len(new[at].parents) == 1:
        later.append(at)
        at = new[at].parents[0]
    if (
        integration is not None
        and (merge := new.get(at))
        and len(merge.parents) == 2
        and merge.parents[1] == piece.base
        and (not later or at in needed and (refused := reads.of(at)) and refused.state == readings.FIX)
        and (parent := reads.of(merge.parents[0]))
        and parent.tip in new
        and parent.replacement
        and parent.state != readings.FIX
        and parent.writer[0] == reads.world.here
        and (prior := _prior_refusals(reads, parent, piece.older - {at, *later}))
    ):
        approved = reads.reviewed.get((parent.writer[1], parent.tip))
        integration.update(parent=parent.tip, base=piece.base, tip=at, order=parent.id)
        if (
            parent.state == readings.GO
            and approved
            and approved.approved_project
            and approved.older | {parent.tip} == piece.older - {at, *later}
            and set(needed) == {at, *later}
            and needed[at]
            and answers[parent.tip].state == who_read.YES
            and all(oid in new and older_git.mended(new[oid].text) == names for oid, names in approved.mends.items())
        ):
            proof = dict(integration, mends=approved.mends, receipts=readings.receipts([*prior, parent]))
            for tip in reversed(later):
                decision = reads.of(at)
                checked = reads.reviewed.get((parent.writer[1], at))
                if not decision or decision.state != readings.FIX or not checked or checked.integration != proof:
                    break
                proof.setdefault("returns", []).append([at, decision.id, checked.refusal])
                proof["receipts"].update(readings.receipts([decision]))
                at = tip
            else:
                integration.update(proof)
    if not needed:
        if live.plan(root).line.startswith(live.REMOTE) and (not (read := reads.of(piece.tip)) or read.state != readings.GO):
            return {piece.tip: ()}, set()
        if checking is None:
            desk.note(state, [f"covered.{piece.tip}"], now)
    merged, at = set(needed), piece.tip
    while at in new:
        merged.discard(at)
        at = next(iter(new[at].parents), "")
    return needed, merged


def approved(world: desk.World, tip: str) -> bool:
    return world.verdicts.get(tip) == readings.GO or tip not in world.verdicts and bool(world.mark(f"covered.{tip}").seen)


def _some(names: Sequence[str]) -> str:
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")


class Lands:
    def __init__(self, config: paths.HarnessPaths, root: Path) -> None:
        self.state, self.root, self.how = config.state, root.resolve(), live.plan(root)
        self.folder = live.store(config, root).parent
        self.ref = f"refs/heads/{self.how.line}" if self.how.line else ""
        self.check = self.how.check if live.names_commit(self.how.check) else ""
        self.kept = cast(Row, files.read_state(self.folder / _KEPT, default={}))
        self.out, self.checked = dict[str, Join](), set[str]()
        self._last: Said | None = None
        self._asked: desk.World | None = None
        self._donts = dict[str | threads.Address, tuple[int, desk.Ask]]()
        self._allowed = set[_Approval]()
        self.replaced = set[str]()
        self.earlier = set[str]()

    def keeps(self, **new: object) -> None:
        self.kept |= new
        files.atomic_write(self.folder / _KEPT, json.dumps(self.kept).encode())

    def line(self) -> str:
        return who_has.commits_of(self.root, [self.ref])[0] if self.ref else ""

    def handed(self, its: Said, line: str) -> list[Piece]:
        world, since = its.world, self.kept.get("since", time.time())
        lines = [x for x in world.latest() if x.ready and x.tip and (x.tip in self.out or x.when >= since and not world.dealt(x))]
        lines.sort(key=lambda x: x.when)
        found = dict[str, list[desk.Line]]()
        for tip, one in zip(who_has.commits_of(self.root, [x.tip for x in lines]), lines, strict=True):
            found.setdefault(tip, []).append(one)
        found.pop("", None)
        latest = set(found)
        open_ = parity.outside(self.root, found, [line]) if found else {}
        there = [x for tip in found.keys() - open_ - self.out.keys() for x in found[tip]]
        desk.landed(self.state, [x for x in there if approved(world, x.tip)], world.at)
        self.replaced.clear()
        returned = {tip for tip, (_, why) in self.kept.get("back", {}).items() if why in _RETURNED}
        returned.update(self.kept.get("replaced", ()))
        yes = (r for r in its.reads.readings if r.state == readings.GO and r.handed >= since and r.tip in open_)
        earlier_yes = {(world.now(r.writer), r.unit, world.now(r.lead)): r for r in sorted(yes, key=lambda r: r.handed)}
        for x in lines:
            old = earlier_yes.get((world.now(x.sender), x.unit, world.now(x.lead)))
            if not old or old.tip == x.tip or old.handed >= x.said:
                continue
            seen, todo = set[str](), [x.tip]
            while todo and old.tip not in seen:
                if (part := todo.pop()) in open_ and part not in seen:
                    seen.add(part)
                    todo.extend(open_[part])
            earlier = x._replace(tip=old.tip, said=old.handed, when=old.handed, at=old.at - (old.when - old.handed))
            if old.tip in returned:
                self.replaced.add(old.tip)
            elif old.tip in seen and not world.dealt(earlier):
                found.setdefault(old.tip, []).append(earlier)
        prior = {x.unit: self.out[x.tip] for x in (*its.reads.readings, *(x for x in world.lines if x.ready)) if x.tip in self.out}
        self.earlier = found.keys() - latest
        return [Piece(tip, lines, prior=self.out.get(tip) or prior.get(lines[-1].unit)) for tip, lines in found.items() if tip in open_ or tip in self.out]

    @cached_property
    def _repo(self) -> str:
        return own_changes.identity(self.root)

    def _proved(self, its: Said) -> set[_Approval]:
        if self._last is not its:
            self._last = its
            self._allowed = {key for key, marks in its.linked.items() if not marks}
            repairs = {key: marks for key, marks in its.linked.items() if marks and key[1] == self._repo}
            wanted = {oid for marks in repairs.values() for oid, _ in marks if re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", oid)}
            if wanted:
                with suppress(*readings.broken()):
                    here = own_changes.here(self.root, wanted)
                    if here:
                        raw = parity.read(
                            self.root, "log", "--stdin", "--no-walk=unsorted", "--no-show-signature", "-z", "--format=%H%x00%B", data="\n".join(here).encode()
                        )
                        parts = raw.decode(errors="replace").split("\0")
                        actual = {oid: tuple(older_git.mended(body)) for oid, body in zip(parts[::2], parts[1::2], strict=False)}
                        self._allowed.update(key for key, marks in repairs.items() if all(actual.get(oid) == numbers for oid, numbers in marks))
        return self._allowed

    def _objection(self, its: Said, lines: list[desk.Line]) -> str:
        world = its.world
        if stopped := [x.unit for x in lines if its.reads.stopped(world.now(x.lead), x.unit)]:
            return f"{stopped[0]} is stopped"
        if self._asked is not world:
            self._donts.clear()
            for i, ask in enumerate(world.asks):
                if ask.kind == desk.DONT and world.open(ask):
                    for key in (ask.unit, world.now(ask.sender), world.now(ask.lead)):
                        self._donts.setdefault(key, (i, ask))
            self._asked = world
        keys = (key for x in lines for key in (x.unit, world.now(x.sender)))
        if first := min((self._donts[key] for key in keys if key in self._donts), default=None):
            ask = first[1]
            return f'{ask.unit} says don\'t: "{threads.one_line(ask.text, 80)}"'
        return ""

    def held(self, its: Said, one: Piece) -> str:
        if why := self._objection(its, one.lines):
            return why
        world, read = its.world, its.reads.of(one.tip)
        writers = {world.now(x.sender) for x in one.lines}
        if one.tip in its.missing_returns:
            return readings.UNKNOWN
        if (
            read
            and read.replacement
            and (
                read.replacement == "invalid"
                or read.repo != self._repo
                or not one.lines
                or read.reader[1] != readings.OURS + read.id
                or world.now(read.reader) != read.reader
                or any((x.sender, x.lead, x.unit, x.tip) != (read.writer, read.lead, read.unit, read.tip) for x in one.lines)
            )
        ):
            return readings.UNKNOWN
        who = {*writers, *(world.now(x.lead) for x in one.lines)}
        if read and not (
            its.linked and one.lines and all(x.tip == one.tip and (x, self._repo, read.id, read.reader, read.model) in self._proved(its) for x in one.lines)
        ):
            who.add(read.reader)
        if proof := its.comparison:
            n = proof.nomination
            if one.tip == n.tip:
                vote = proof.evidence["review"]
                if (
                    one.lines != [proof.line()]
                    or self._repo != n.repo
                    or world.now(n.writer) != n.writer
                    or world.now(n.captain) != n.captain
                    or not read
                    or read.state != readings.GO
                    or read.id != vote["id"]
                    or read.writer != n.writer
                    or read.lead != n.captain
                    or read.reader != tuple(vote["reader"])
                    or read.model != vote["model"]
                    or read.base != n.scope.base
                    or read.handed != n.at
                ):
                    return desk_return.WAIT
                who.difference_update(x for x in (n.writer, n.captain, read.reader) if x[0] not in world.machines)
        its_own = {x[0] for x in who} - {"", desk.PART}
        for machine in sorted(its_own | {x for x, (_, itself) in its.silent.items() if itself}):
            why, _ = its.silent.get(machine, ("", False))
            if why := (world.machines.get(machine, "it was never heard") if machine in its_own else "") or why:
                return f"nobody knows here what was said on {world.told.get(machine, (machine, 0.0))[0]}: {why}"
        return world.trouble

    def _stuck(self, its: Said, line: str) -> dict[str, dict[tuple[threads.Address, str, threads.Address], tuple[str, str]]]:
        world, on = its.world, dict[str, dict[tuple[threads.Address, str, threads.Address], tuple[str, str]]]()
        for x in (x for x in world.latest() if x.tip and not x.note):
            lead, dealt = world.now(x.lead), bool(world.dealt(x))
            why = self._objection(its, [x]) if dealt else self.held(its, Piece(x.tip, [x]))
            goes = world.verdicts.get(x.tip) == readings.GO or (plan := its.reads.plan(lead, x.unit)) and not plan.target and not plan.joined
            if why or not dealt and x.ready and not goes:
                on.setdefault(x.tip, {})[lead, x.unit, world.now(x.sender)] = x.tip, why
        for commit, below in ((x, y) for x, its_ in parity.outside(self.root, {*who_has.commits_of(self.root, [*on])} - {""}, [line]).items() for y in its_):
            on.setdefault(below, {}).update(on.get(commit, {}))
        return on

    def judged(self, its: Said, line: str, some: Collection[Piece]) -> list[Piece]:
        found, low = self._candidates(its, line, some)
        if low and not any(not x.why for x in found):
            return self._check_low(its, found, low[min(low)])
        return found

    def _next(self, its: Said, line: str, some: Collection[Piece]) -> list[Piece]:
        found, low = self._candidates(its, line, some)
        if not low:
            return found
        turn = self.kept.get("low", {})
        after, now = turn.get("after", ""), time.time()
        if after in low and now < turn.get("next", 0):
            return found
        if not turn.get("first") and any(not x.why for x in found):
            self.keeps(low={"after": after, "first": True, "next": now})
            return found
        tip = min(low, key=lambda x: (x <= after, x))
        self.keeps(low={"after": tip, "next": now + (_PAUSE_S if tip < max(low) else live.AWAY_S)})
        return self._check_low(its, found, low[tip])

    def _check_low(self, its: Said, found: list[Piece], candidate: tuple[Piece, list[str]]) -> list[Piece]:
        one, commits = candidate
        if checked := review_captain.accepts(self.state, self.root, its.reads, its.words, one.lines[0], commits):
            return [x for x in found if x.why] + [one._replace(low=checked)]
        return found

    def _candidates(self, its: Said, line: str, some: Collection[Piece]) -> tuple[list[Piece], dict[str, tuple[Piece, list[str]]]]:
        ours = bool(some) and is_harness(self.root)
        found, answered, on = list[Piece](), its.reads.answered(), self._stuck(its, line) if some else {}
        remote = self.how.line.startswith(live.REMOTE)
        picked = set[str]()
        low: dict[str, tuple[Piece, list[str]]] = {}
        waived = [all((plan := its.reads.plan(its.world.now(x.lead), x.unit)) and not plan.target and not plan.joined for x in one.lines) for one in some]
        tips = {one.tip for one, skip in zip(some, waived, strict=True) if skip and one.lines}
        paths = readings.review_paths(self.root, line, tips) if self.how.packaged else {}
        for one, skip in zip(some, waived, strict=True):
            if all(x.key in picked for x in one.lines):
                continue
            nobody = skip and not self.how.packaged
            new, read = live.between(self.root, line, one.tip), its.reads.of(one.tip)
            if skip and self.how.packaged:
                if any(oid not in paths or paths[oid].parents != part.parents for oid, part in new.items()):
                    continue
                new = {oid: part._replace(files=paths[oid].files) if len(part.parents) <= 2 else part for oid, part in new.items()}
            state = read.state if read else readings.VOID
            if one.prior and one.tip != one.prior.tip and self._git("merge-base", one.tip, one.prior.tip) != one.prior.tip:
                one = one._replace(prior=None)
            if not one.prior and state in (readings.OPEN, readings.FIX):
                continue
            mine = {(its.world.now(x.lead), x.unit) for x in one.lines}
            above = {who for who, (tip, _) in on.get(one.tip, {}).items() if tip != one.tip}
            others = {x: {who: why for who, (_, why) in on.get(x, {}).items() if who[:2] not in mine and who not in above} for x in new}
            parts, base = ([*new, *one.prior.tips], self.kept["watch"]) if one.prior else ([*new], line)
            answers = who_read.answers(
                self.state,
                self.root,
                parts,
                [base],
                its.verdicts(),
                time.time(),
                lets_in=not (one.prior and one.tip == one.prior.tip and state == readings.FIX),
                answered=answered,
            )
            no = [x[:9] for x, a in answers.items() if a.state in (who_read.NO, who_read.LOOK)]
            unread = [
                x[:9] for x in new if answers[x].state == who_read.NOBODY and (not nobody or others[x]) and (remote or not live.needs_nobody(self.how, new[x]))
            ]
            if one.prior and (answers[one.tip].state != who_read.YES or any(answers[x].state in (who_read.NO, who_read.LOOK) for x in one.prior.tips)):
                continue
            needs_check = state != readings.GO and bool(no or unread or remote and not nobody)
            if needs_check:
                if no or read or one.prior or len(one.lines) != 1 or any(others.values()) or not its.world.mark(review_captain.key(one.lines[0])).said:
                    continue
                unread = []
            who, stuck = next(((who, why) for its_ in others.values() for who, why in its_.items() if why), (None, ""))
            if who:
                title = threads.one_line(its.world.titles.get(who[0], ("", 0))[0], 60)
                of = "" if who[0] in {x for x, _ in mine} else f" of “{title}”" if title else " of another lead"
                stuck = f"it shares commits with {who[1]}{of}: {stuck}"
            kind, why = ("", why) if (why := self.held(its, one)) else (_ALONG, stuck)
            if not why:
                why = (
                    f"a reader has said no to {_some(no)} in it"
                    if no
                    else f"no reader has said yes to {_some(unread)}, which it brings along"
                    if unread
                    else ""
                )
                kind = _ALONG if why else ""
            title = live.titled(new) or one.name
            if ours and (one.prior or any(rules_source.budget(path) for x in new.values() for path in x.files)):
                one = one._replace(guides=True)
            if not why and (prior := one.prior) and self._git("merge-base", one.tip, prior.back) == prior.back:
                one = one._replace(prior=None)
                if any(prior.back in older_git.reverts(x.text) for x in new.values()):
                    title += f"\n\nThis reverts commit {prior.back}."
                else:
                    kind, why = _RED, f"the piece is missing. Run `git revert {prior.back}` or record `This reverts commit {prior.back}.` if restored by hand"
            if needs_check:
                if not why:
                    low[one.tip] = one._replace(title=title), parts
                continue
            found.append(one._replace(title=title, why=why, kind=kind))
            if not why:
                picked.update(x.key for x in one.lines)
        return found, low

    def comparison(self, config: paths.HarnessPaths, proof: desk_return.Checked) -> None:
        n = proof.nomination
        line = proof.project.local.head
        desk_return.require(return_range.on_line(self.root, n.scope.base, line) and return_range.separate(self.root, n.scope, line))
        with files.exclusive_lock(self.folder / _LOCK, timeout_s=0):
            desk_return.require(self.line() == line and self.kept.get("watch") and 0 < self.kept.get("since", 0) <= n.at)
            desk_return.require(files.read_state(self.folder / _KEPT, default={}) == self.kept and n.tip not in self.kept.get("back", {}))
            facts = said(self.state, time.time(), comparison=proof)
            desk_return.require(not self.refused(facts, line, self.joins(line)))
            self.blocked = set[str]()
            candidates = [x for x in self.handed(facts, line) if x.tip == n.tip]
            found = self.judged(facts, line, candidates)
            desk_return.require(len(found) == 1 and not found[0].why and not found[0].low and not found[0].prior)
            new, picked, clashes = self._joined(line, found)
            desk_return.require(picked == found and not clashes and return_range.combined(self.root, n.scope, line, new))
            desk_return.require(not any(self._checked(line, new)))
        checked, _ = desk_return.collect(config, n, again=proof)
        with files.exclusive_lock(self.folder / _LOCK, timeout_s=0):
            desk_return.require(self.line() == line and files.read_state(self.folder / _KEPT, default={}) == self.kept)
            self._advance(line, new, picked, comparison=checked)
            desk_return.require(self.line() == new)

    def all(self) -> None:
        if type(self) is Lands and (self.state / "desk" / "requests").is_dir() and (name := desk_return.pending(self.state, self._repo, time.time())):
            with suppress(*readings.broken(), ImportError, AttributeError, subprocess.SubprocessError):
                desk_return.follow(paths.resolve(), self.root, name)
            self.kept = cast(Row, files.read_state(self.folder / _KEPT, default={}))
        try:
            with files.exclusive_lock(self.folder / _LOCK, timeout_s=0):
                while self.one():
                    pass
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise

    def one(self) -> bool:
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
        self.keeps(back={x.tip: back[x.tip] for x in handed if x.tip in back}, replaced=sorted(self.replaced))
        red = [x for x in handed if (was := back.get(x.tip)) and was == [_at(x), _RED]]
        found = self._next(its, line, [x for x in handed if x not in red])
        good = [x for x in found if not x.why]
        order = self.kept.get("alone", [])
        alone = [x for x in good if x.tip in order][:1]
        new, picked, clashes = self._joined(line, alone or good)
        held = [x for x in found if x.why] + clashes
        for one in held:
            self._returns(one)
        waits = [f"{x.name}: {x.why}." for x in held if x.tip not in self.replaced] + [f"{x.name}: it was red." for x in red]
        if self.blocked and picked and not self.blocked.difference(refusals(self.state, self.root, new, its, self.blocked, self.kept["watch"])):
            self.keeps(waits=[f"{x.name} waits for the refused piece to come off the main line." for x in picked] + waits)
            return False
        self.keeps(waits=[f"{x.name} is being checked for the main line." for x in picked] + waits)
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
                self._returns(picked[0]._replace(kind=_RED, why=f"the check says no on today's main line. {wrong}"))
                return True
            wrong = before and f"the main line itself is red. {before}"
        why = wrong or late and f"nobody could check it. {late}"
        goes, why = (False, why) if why else self._moves(line, new, picked)
        self.keeps(waits=([f"{x.name}: {why}" for x in picked] if why else []) + waits)
        return goes

    def _git(self, *words: str, data: str = "") -> str:
        return calm_git.look(self.root, *words, data=data.encode(), missing=True).decode(errors="replace").strip("\n")

    def joins(self, line: str) -> list[Join]:
        on, out = dict[str, Join](), dict[str, Join]()
        start = self.kept.get("watch", line)
        raw = calm_git.look(self.root, "log", "--first-parent", "--reverse", "--format=%H %T %P%x00%B%x01", f"{start}..{line}", "--").decode(errors="replace")
        for row in raw.split("\1")[:-1]:
            head, _, body = row.partition("\0")
            commit, tree, parent, *other = head.split()
            undo = next(iter(older_git.reverts(body)), "")
            if not other and undo in on and self._reverse(parent, undo) == [tree]:
                out[commit] = on.pop(undo)._replace(back=commit)
                self.checked.add(commit)
            if len(other) == 1:
                tip = other[0]
                if undo in out and (self._merged(parent, tip) if self._git("merge-base", tip, undo) == undo else self._restore(parent, undo, tip)) == [tree]:
                    prior = out.pop(undo)
                    self.checked.add(commit)
                    on[commit] = Join(commit, tip, prior.tips | {tip}, prior.commits | {commit})
                else:
                    on[commit] = Join(commit, tip, {tip}, {commit})
        return [*on.values(), *out.values()]

    def refused(self, its: Said, line: str, pieces: Sequence[Join]) -> dict[str, who_read.Answer]:
        tips = {p for x in pieces if not x.back for p in x.tips}
        return refusals(self.state, self.root, line, its, tips, self.kept.get("watch", line))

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
            if x.back in told or not x.back and failed.get(x.commit) == [line, self.check]:
                continue
            hand, read = handed.get(x.tip), its.reads.of(x.tip)
            unit = hand.unit if hand else read.unit if read else "MAIN LINE"
            if x.back:
                to = hand.sender if hand else read.writer if read else None
                text = f"A reader refused {unit}, now off the line. Fix on {x.tip[:9]}. If you merged main, run `git revert {x.back}` or log a manual return with `This reverts commit {x.back}.` Hand in again."
                if who_hears.matter(self.state, key, unit, text, to=to, folder=self.root):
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
                names = self._git("diff-tree", "-r", "--name-only", line, new).splitlines()
                why = f"the check of {_some(names)} failed. {wrong or late}"
                failed[x.commit] = [line, self.check] if wrong else []
            text = f"A reader said no to {one.name}. It is still on the main line because {why}"
            if who_hears.matter(self.state, key, unit, threads.one_line(text, desk.LETTERS), folder=self.root):
                self.keeps(failed=failed)
        return False

    def _reverse(self, line: str, commit: str) -> list[str]:
        return self._merged(f"{commit} -- {line}", f"{commit}^1", "-c", "merge.union.driver=git merge-file -q %A %O %B")

    def _restore(self, line: str, back: str, tip: str) -> list[str]:
        tree, *clashes = self._reverse(line, back)
        if clashes:
            return [tree, *clashes]
        base = self._git("merge-base", line, tip)
        return self._merged(f"{base} -- {tree}", tip, "-c", "merge.union.driver=git merge-file -q %A %O %B")

    def _joined(self, line: str, pieces: Sequence[Piece]) -> tuple[str, list[Piece], list[Piece]]:
        at, picked, clashes = line, list[Piece](), list[Piece]()
        for one in pieces:
            if not (before := self._git("merge-base", at, one.tip)):
                clashes.append(one._replace(kind=_CLASH, why="it has no commit in common with today's main line"))
                continue
            tree, *stuck = self._restore(at, one.prior.back, one.tip) if one.prior else self._merged(at, one.tip)
            if not stuck and (one.prior or not (stuck := self._undone(before, at, one.tip, tree))):
                if one.guides and (growth := rules_source.growth(self.root, at, tree)):
                    if at == line:
                        why = " ".join(hit["message"] for hit in growth) + " " + growth[0]["next"]
                        clashes.append(one._replace(kind=_RED, why=why.rstrip(".")))
                    continue
                at = self._commits(tree, at, one)
                picked.append(one)
            elif at == line:
                files_ = _some([*dict.fromkeys(stuck)])
                clashes.append(one._replace(kind=_CLASH, why=f"it clashes with today's main line in {files_}"))
        return at, picked, clashes

    def _merged(self, line: str, tip: str, *words: str) -> list[str]:
        said = self._git(*words, "merge-tree", "--write-tree", "--stdin", "-z", "--name-only", "--no-messages", data=f"{line} {tip}\n")
        return [x for x in said.split("\0")[1:] if x]

    def _undone(self, before: str, line: str, tip: str, tree: str) -> list[str]:
        if not (hid := self._merged(line, tip, "-c", "merge.union.driver=git merge-file -q %A %O %B")[1:]):
            return []
        its, now = ({*self._git("diff-tree", "-r", "--numstat", *x, "--", *hid).split("\n")} for x in ((before, tip), (line, tree)))
        return sorted({x.split("\t")[-1] for x in its ^ now if x})

    def _commits(self, tree: str, line: str, one: Piece) -> str:
        name, mail = (self._git("config", "--get", f"user.{x}") for x in ("name", "email"))
        if not name or not mail:
            raise HarnessError("landing_no_name")
        who = f"{name} <{mail}> {max(self._git('log', '--no-walk', '--format=%ct', line, one.tip).split())} +0000"
        parent, title = f"parent {one.tip}\n", f"Join {one.title}"
        if prior := one.prior:
            if one.kind == "remove":
                parent, title = "", f'Revert "{self._git("log", "-1", "--format=%s", prior.commit)}"'
            title += f"\n\nThis reverts commit {prior.back or prior.commit}."
        return self._git("hash-object", "-t", "commit", "-w", "--stdin", data=f"tree {tree}\nparent {line}\n{parent}author {who}\ncommitter {who}\n\n{title}\n")

    def _checked(self, old: str, new: str) -> tuple[str, str]:
        if self.green(old, new):
            return "", ""
        logs = [self.folder / f"landing-{x}.log" for x in ("first", "check")]
        for log in logs:
            log.unlink(missing_ok=True)
        with ThreadPoolExecutor(1) as beside:
            full = beside.submit(live.call, self.check or "true", self.root, {"COMMIT": new, "LIVE": old, "PLACE": ""}, self.how.limit_s, logs[1])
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
        before, at, check = (*self.kept.get("green", []), "", "", "")[:3]
        return (at, check) == (new, self.how.check) and (old in (before, new) or "LIVE" not in check)

    def _moves(self, line: str, new: str, picked: Sequence[Piece]) -> tuple[bool, str]:
        return self._advance(line, new, picked)

    def _advance(self, line: str, new: str, picked: Sequence[Piece], *, comparison: desk_return.Checked | None = None) -> tuple[bool, str]:
        tips, state = {x.tip for x in picked}, self.state
        for _ in range(_TRIES):
            who_read.hears(state, now := time.time())
            its = said(state, now, comparison=comparison) if comparison else said(state, now)
            if picked[0].kind == "remove" and (prior := picked[0].prior):
                valid = bool(self.refused(its, line, [prior]))
            else:
                valid = tips == {x.tip for x in self.judged(its, line, [x for x in self.handed(its, line) if x.tip in tips]) if not x.why}
            if not valid:
                (self.folder / _LOOKED).unlink(missing_ok=True)
                return True, ""
            with readings.writing(state), migration_view.writing(state, who_read.store(state)), desk.writing(state) as local, neighbours.writing(state):
                if self.line() != line:
                    return True, ""
                current = said(state, now, comparison=comparison) if comparison else said(state, now)
                if current.facts() != its.facts() or any(x.low and not review_captain.still(current.reads, x.lines[0], x.low, self._repo) for x in picked):
                    continue
                if comparison:
                    comparison.current(paths.resolve())
                    desk_return.consume(local, comparison.nomination, comparison.evidence["request"])
                refused = self._forward(line, new)
            text = f"{picked[-1].name} is checked, and the main checkout can't move forward: {refused}"
            who_hears.matter(state, f"landing.{self.folder.name}", "THE MAIN LINE", threads.one_line(text, desk.LETTERS) if refused else "", folder=self.root)
            if not refused:
                desk.landed(state, [x.lines[0] for x in picked if x.low], now)
                live.begin(self.root)
            return not refused, refused
        (self.folder / _LOOKED).unlink(missing_ok=True)
        return (
            False,
            "somebody says something all the time, so it is looked at again in a minute",
        )

    def _forward(self, line: str, new: str) -> str:
        there = self._stands()
        only = ["-c", "merge.verifySignatures=true", "-c", f"branch.{self.how.line}.mergeOptions=--no-verify-signatures"]
        words = [*only, "merge", "-q", "--ff-only", new] if there else ["update-ref", self.ref, new, line]
        at = Path(there) if there else self.root
        done = subprocess.run(
            ["git", *words], cwd=at, env=calm_git.environment(at, files=False), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=live.SEEN_S
        )
        if self.line() == new:
            return ""
        if there != self._stands():
            return "somebody has changed to another branch there in this very moment"
        return threads.one_line(done.stderr, 200) or "Git says no"

    def _stands(self) -> str:
        return next((x["worktree"] for x in parity.worktrees(self.root) if x.get("branch") == self.ref), "")

    def _returns(self, one: Piece) -> None:
        if one.tip in self.earlier and one.kind in _RETURNED:
            self.replaced.add(one.tip)
            self.keeps(replaced=sorted(self.replaced))
            return
        back = cast(Row, self.kept["back"])
        if one.kind and (one.kind == _RED or back.get(one.tip, ["", ""])[1] != one.kind):
            what, last = _DOES[one.kind], one.lines[-1]
            text = f"{one.tip[:9]} has its yes and isn't on the main line: {threads.one_line(one.why, desk.LETTERS - 70 - len(what))}. {what}."
            who_hears.matter(self.state, f"{desk.LANDS}{one.tip}", last.unit, text, to=last.sender)
            self.keeps(back={**back, one.tip: [_at(one), one.kind]})


class Pulls(Lands):
    def __init__(self, config: paths.HarnessPaths, root: Path) -> None:
        super().__init__(config, root)
        self.ref, self.branch = f"refs/remotes/{self.how.line}", self.how.line.removeprefix(live.REMOTE)
        self.pulls, self.at_work = dict[str, Row](), False
        self.rejected: set[str] = set()
        self.reviewed_units: dict[str, str] = {}
        self.again: dict[str, float] = {}

    def one(self) -> bool:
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
        self.reviewed_units = {x.tip: desk.key(x.lead[1], x.unit) for x in its.reads.readings}
        return [x for x in super().handed(its, line) if x.tip not in self.kept.get("merged", []) and x.tip not in self.rejected]

    def _remove(self, its: Said, line: str) -> bool:
        merged = self.kept.get("numbers", {})
        tips = set(who_has.commits_of(self.root, [*merged])) - {""} if merged else set[str]()
        self.rejected = set(refusals(self.state, self.root, line, its, tips, line))
        for tip in self.rejected:
            who_hears.matter(
                self.state,
                f"refused.{tip}",
                "MAIN LINE",
                f"A reader said no to pull request #{merged[tip]} ({tip[:9]}), already merged into {self.branch}.",
                folder=self.root,
            )
        return False

    def _joined(self, line: str, pieces: Sequence[Piece]) -> tuple[str, list[Piece], list[Piece]]:
        keys = self.reviewed_units | {x.tip: desk.key(x.lead[1], x.unit) for one in pieces for x in one.lines}
        now = time.monotonic()
        saved: dict[str, str] = self.kept.get("branches", {})
        expected = (saved[keys[x.tip]] for x in pieces if keys[x.tip] in saved and now >= self.again.get(x.tip, 0))
        found = pulls_ask.into(self.root, self.branch, expected) if pieces else {}
        self.pulls, later = found or {}, list[Piece]()
        heads = {p["headRefName"]: p for p in self.pulls.values() if p["state"] == "OPEN" and p.get("headRefName")}
        closed = {p.get("headRefName") for p in self.pulls.values()} - heads.keys()
        branches = {key: name for key, name in saved.items() if name not in closed}
        branches.update({keys[tip]: name for name, p in heads.items() if (tip := p["headRefOid"]) in keys})
        merged = [x.tip for x in pieces if self.pulls.get(x.tip, {}).get("state") == "MERGED"]
        came = cast(dict[str, str], self.kept.get("came_as", {})) | {x: str(cast(Row, self.pulls[x].get("mergeCommit") or {}).get("oid", "")) for x in merged}
        self.keeps(branches=branches, merged=[*self.kept.get("merged", []), *merged][-_MERGED:], came_as=dict([*came.items()][-_MERGED:]))
        desk.landed(self.state, [x for one in pieces if one.tip in merged for x in one.lines], time.time())
        waiting = list[Piece]()
        for one in (x for x in pieces if x.tip not in merged):
            pull = self.pulls.get(one.tip)
            why, kind = "its checks at GitHub are at work", ""
            if found is None:
                why = "GitHub doesn't answer"
            elif not pull or pull["state"] != "OPEN":
                if self.kept.get("back", {}).get(one.tip) == [_at(one), _GITHUB_RED]:
                    why = "its pull request is no longer open at this commit"
                elif now >= self.again.get(one.tip, 0):
                    waiting.append(one)
                    continue
                else:
                    why = "it waits for GitHub to open its pull request"
            elif pull["mergeable"] == "CONFLICTING":
                why, kind = "its pull request clashes with today's main line", _CLASH
            else:
                red, done = pulls_ask.checks(self.root, pull)
                if done:
                    return one.tip, [one], later
                if red:
                    why, kind = f"red at GitHub: {_some(red)}", _GITHUB_RED
                self.at_work |= not red
            later.append(one._replace(why=why, kind=kind))
        if waiting:
            one, *rest = waiting
            branch = branches.setdefault(keys[one.tip], f"change/{one.tip[:12]}")
            self.keeps(branches=branches)
            prior = heads.get(branch, {})
            trouble, blocked = "the pull request needs a branch of its own here", False
            if not prior.get("isCrossRepository") and branch != self.branch:
                try:
                    trouble, blocked = pulls_ask.publish(
                        self.root, line, one.tip, self.branch, branch, prior.get("headRefOid", ""), lambda: self._still(line, one.tip)
                    )
                except HarnessError as exc:
                    trouble = f"couldn't prepare the pull request: {exc}"
            self.again[one.tip] = time.monotonic() + (live.AWAY_S if trouble else _PAUSE_S)
            self.at_work |= not trouble or bool(rest)
            later.append(one._replace(why=trouble or "its checks at GitHub are at work", kind=_RED if blocked else ""))
            later.extend(x._replace(why="its pull request is next") for x in rest)
        return line, [], later

    def _checked(self, old: str, new: str) -> tuple[str, str]:
        return "", ""

    def _still(self, line: str, new: str) -> bool:
        who_read.hears(self.state, now := time.time())
        its = said(self.state, now)
        return any(not x.why for x in self.judged(its, line, [x for x in self.handed(its, line) if x.tip == new]))

    def _moves(self, line: str, new: str, picked: Sequence[Piece]) -> tuple[bool, str]:
        if not self._still(line, new):
            return True, ""
        done = pulls_ask.squash(self.root, self.pulls[new])
        if done:
            numbers = self.kept.get("numbers", {}) | {new: self.pulls[new]["number"]}
            self.keeps(numbers=dict([*numbers.items()][-_MERGED:]))
            back = cast(Row, self.kept.get("back", {}))
            if new in back and back[new][1] == _GITHUB_RED and who_hears.matter(self.state, f"{desk.LANDS}{new}", "", ""):
                del back[new]
                self.keeps(back=back)
        return done, "" if done else "GitHub doesn't merge its pull request"


def of(config: paths.HarnessPaths, root: Path) -> Lands:
    return (Pulls if live.plan(root).line.startswith(live.REMOTE) else Lands)(config, root)


def _at(one: Piece) -> list[float]:
    return [x.at for x in one.lines]


def begins(config: paths.HarnessPaths, root: Path, now: float) -> None:
    it = of(config, root)
    if "watch" not in it.kept and (line := it.line()):
        try:
            with files.exclusive_lock(it.folder / _LOCK, timeout_s=0):
                Lands(config, root).keeps(since=it.kept.get("since", now), watch=line)
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise


def by_itself(state: Path, repos: Collection[str]) -> dict[str, Row]:
    found = dict[str, Row]()
    for id_, root in older.repositories(state).items():
        with suppress(HarnessError, OSError):
            if id_ in repos and (kept := cast(Row, files.read_state(state / "live" / id_[:16] / _KEPT, default={}))).get("since"):
                how = live.plan(root)
                if live.goes_by_itself(how) and how.line:
                    found[id_] = kept
    return found


def on_way(state: Path, world: desk.World, lines: Iterable[desk.Line]) -> dict[str, str]:
    ready = {x: desk.repo_of(world, x) for x in lines if x.ready and x.tip and not world.dealt(x)}
    mains = by_itself(state, {*ready.values()}) if ready else {}
    back = {x.sender[1] for x in world.asks if x.sender[1].startswith(desk.LANDS) and world.open(x)}
    found = dict[str, str]()
    for one, repo in ready.items():
        if not (main := mains.get(repo)):
            continue
        if not approved(world, one.tip):
            found[one.key] = ""
            continue
        stops = (why for x in main.get("waits", ()) if (why := x.partition(f" {one.tip[:9]}")[2]).startswith((": ", " is being")))
        why, has = next(stops, "").strip(" :."), f"{desk.LANDS}{one.tip}" in back
        if why.startswith("is ") or not why and not has and world.at - one.when < ON_WAY_S:
            found[one.key] = f", and {why or 'goes onto the main line by itself'}"
        else:
            found[one.key] = f", and isn't on the main line: {why or '`harness live` says more'}{', and its writer has it back' if has else ''}"
    return found


def later(state: Path, world: desk.World, lines: Collection[desk.Line]) -> list[desk.Line]:
    way = on_way(state, world, lines)
    return [x._replace(at=x.at + ON_WAY_S, when=x.when + ON_WAY_S) if x.key in way else x for x in lines]


def _named(its: Said, one: Piece) -> list[tuple[object, ...]]:
    plans = [its.reads.plan(its.world.now(x.lead), x.unit) for x in one.lines]
    return [(x.lead, x.unit, x.target, x.joined, x.at) for x in plans if x]


def _steady(why: str) -> str:
    return why.partition(":")[0]


def due(config: paths.HarnessPaths, root: Path, now: float) -> None:
    it = of(config, root)
    if not (line := it.line()) or "since" not in it.kept:
        return
    its, before = said(config.state, now), cast(Row, files.read_state(it.folder / _LOOKED, default={}))
    handed = it.handed(its, line)
    signs = [f"{x.tip} {_at(x)} {_named(its, x)} {(read := its.reads.of(x.tip)) and read.state} {_steady(it.held(its, x))}" for x in handed]
    low = [name for x in handed for row in x.lines if (name := review_captain.key(row)) in its.world.marks]
    signs += low
    if type(it) is Lands and (config.state / "desk" / "requests").is_dir() and (pending := desk_return.pending(config.state, own_changes.identity(root), now)):
        signs.append(pending)
    turn = bool(low) and before.get("at", 0) < it.kept.get("low", {}).get("next", 0) <= now
    if signs or any(not x.yes for x in its.verdicts()):
        signs += [line, neighbours_list.digest(sorted((x.place, x.line, x.nth, x.yes, x.ids) for x in its.words))]
    if (turn or before.get("signs", []) != signs or signs and now - before["at"] >= live.AWAY_S) and not live.busy(it.folder / _LOCK):
        files.atomic_write(it.folder / _LOOKED, json.dumps({"signs": signs, "at": now}).encode())
        live.begin(root, lands=True)
