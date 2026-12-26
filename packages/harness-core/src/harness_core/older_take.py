"""Take in a reading once, follow its places when the live line moves and close published repairs."""

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

from harness_core import (
    desk,
    files,
    migration_view,
    neighbours_list,
    older,
    older_git,
    older_read,
    paths,
    places_trip,
    readings,
    threads,
    who_has,
    who_hears,
)
from harness_core.leak import repository
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest
from harness_core.older import CLOSED, LIES, MENDED, NOT, OPEN, Fault
from harness_core.older_groups import MONTH, Book, changes, same
from harness_core.older_read import Finding, Said


class Entry(NamedTuple):
    said: Said
    found: Finding
    repos: tuple[str, ...]
    unit: str
    writer: threads.Address | None


@lru_cache(4096)
def _words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", text.casefold()))


def _title(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold()) or text


def _wrong(said: Said, reason: str) -> Row:
    return {"reader": said.reader, "at": said.at, "source": said.file, "why": reason}


def _entries(
    book: Book, messages: Collection[Said], repos: dict[str, Path], wrong: Row
) -> tuple[list[Entry], older_read.Heading | None]:
    entries: list[Entry] = []
    head = None
    readers: dict[threads.Address, readings.Reading] = {}
    if messages:
        for r in sorted(
            readings.known(book.state, book.world, book.now).readings,
            key=lambda r: r.at,
        ):
            readers[book.world.now(r.reader)] = r
    by_root: dict[str, dict[str, Path]] = {}
    for said in sorted(messages, key=lambda s: s.at):
        parsed = older_read.parse(said.text, bool(said.file))
        head = parsed.head or head
        for i, reason in enumerate(parsed.wrong):
            wrong[digest([said.reader, said.file, said.text, i])] = _wrong(said, reason)
        if not parsed.faults:
            continue
        reader = book.world.now(said.reader)
        read = readers.get(reader)
        options = book.world.repos.get(reader, ())
        if said.root and (not options or said.file or not set(options) & repos.keys()):
            if said.root not in by_root:
                # One discovery per project, only for a manual import or a reader no longer listed.
                by_root[said.root] = places_trip.repositories(
                    paths.resolve(), Path(said.root)
                )
            repos.update(by_root[said.root])
            options = by_root[said.root].keys()
            if options:
                book.world.repos.setdefault(reader, tuple(options))
        unit = (
            read.unit
            if read
            else said.file or desk.unit_of(book.world.titles.get(reader, ("", 0))[0])
        )
        if not older_read.safe(unit):
            unit = ""
        for index, finding in enumerate(parsed.faults):
            work = read if read and read.base.startswith(finding.base) else None
            if not finding.base and work:
                finding = finding._replace(base=work.base)
            chosen = (work.repo,) if work and work.repo else tuple(options)
            entries.append(
                Entry(
                    said._replace(at=said.at + index / 1000) if said.file else said,
                    finding,
                    chosen,
                    unit,
                    work.writer if work else None,
                )
            )
    return entries, head


def _resolve(
    entries: list[Entry],
    repos: Mapping[str, Path],
    versions: dict[str, older_git.Version],
    wrong: Row,
    home: str,
    files_by_repo: dict[str, dict[older_git.At, older_git.File]],
) -> list[Fault]:
    """Check all cited places in a repository together. Prefer the cited commit over the live fallback."""
    by_repo = defaultdict[str, list[int]](list)
    for i, entry in enumerate(entries):
        for repo in entry.repos:
            if repo in repos:
                by_repo[repo].append(i)
    options = defaultdict[int, list[tuple[bool, Fault]]](list)
    ambiguous: set[int] = set()
    for repo, indices in by_repo.items():
        root = repos[repo]
        version = versions[repo] = older_git.version(root)
        requested = sorted({entries[i].found.base for i in indices})
        named = [rev for rev in requested if rev]
        full = (
            dict(zip(named, who_has.commits_of(root, named), strict=True))
            if named
            else {}
        )
        full[""] = version.tip
        wanted = defaultdict[int, list[older_git.At]](list)
        for i in indices:
            f = entries[i].found
            for rev in dict.fromkeys((full[f.base], version.tip)):
                if rev:
                    wanted[i].append((rev, f.path))
                    if f.path.startswith(root.name + "/"):
                        wanted[i].append((rev, f.path.partition("/")[2]))
        # A bare name is a place only if it occurs exactly once in that version.
        short = {
            rev for batch in wanted.values() for rev, path in batch if "/" not in path
        }
        unique = {rev: older_git.unique_names(root, rev) for rev in short}
        for i, batch in wanted.items():
            if any(
                "/" not in path
                and rev == full[entries[i].found.base]
                and unique[rev].get(path) == ""
                for rev, path in batch
            ):
                ambiguous.add(i)
                wanted[i] = []
                continue
            wanted[i] = [
                (rev, unique[rev][path] if "/" not in path else path)
                for rev, path in batch
                if "/" in path or unique[rev].get(path)
            ]
        data = files_by_repo[repo] = older_git.contents(
            root, (loc for batch in wanted.values() for loc in batch)
        )
        for i in indices:
            said, f, _, unit, writer = entries[i]
            for rev, path in wanted[i]:
                file = data.get((rev, path))
                if not file or f.line > len(file.text):
                    continue
                place, _ = file.where(f.line)
                key = digest([repo, path, place or f.line, _words(f.what)])[:8]
                state = OPEN if f.weight in ("CRITICAL", "HIGH") else LIES
                one = Fault(
                    key,
                    home,
                    f.weight,
                    repo,
                    path,
                    place,
                    f.line,
                    full[f.base] or rev,
                    [],
                    False,
                    f.what,
                    f.day,
                    f.came,
                    unit,
                    said.reader,
                    said.model,
                    writer,
                    said.at,
                    [[said.at, *said.reader]],
                    state,
                    None,
                    0,
                    0,
                    "",
                    0,
                    0,
                    "",
                    "",
                    0,
                    source=f.source or said.file,
                    also=f.also,
                    repair=f.repair,
                )
                if f.mended:
                    one = one._replace(state=MENDED, commit=f.mended, over=said.at)
                options[i].append((rev == full[f.base], one))
                break
    found: list[Fault] = []
    for i, entry in enumerate(entries):
        choices = [f for exact, f in options[i] if exact] or [f for _, f in options[i]]
        if len(choices) == 1 and i not in ambiguous:
            found.extend(choices)
        else:
            problem = (
                "More than one file has that name. Give the full path."
                if i in ambiguous
                else "More than one repository has that place."
                if choices
                else "Neither the cited version nor the live line has that place."
                if set(entry.repos) & repos.keys()
                else "The repository is not on this machine."
            )
            f = entry.found
            wrong[digest([entry.said.reader, entry.said.file, entry.said.root, f])] = (
                _wrong(entry.said, f"{f.path}:{f.line}. {problem}")
            )
    return found


type Spot = tuple[str, str, str]


def _merge(
    book: Book,
    found: list[Fault],
    repos: Mapping[str, Path],
    held: Row,
    *,
    manual: bool = False,
) -> list[str]:
    """An unchanged title survives a different example. Rewording counts only across answers by the same reader."""
    if not found:
        return []
    titles = defaultdict[tuple[Spot, str], list[str]](list)
    readers = defaultdict[tuple[Spot, threads.Address], dict[str, float]](dict)
    beside = defaultdict[Spot, list[str]](list)
    ended = defaultdict[Spot, set[str]](set)
    imported = {key for batch in held.get("imports", {}).values() for key in batch}

    def add(f: Fault) -> None:
        for path, place in [(f.path, f.place), *f.names]:
            spot = f.repo, path, place
            titles[spot, _title(f.what)].append(f.id)
            beside[spot].append(f.id)
            if f.state == CLOSED and f.commit:
                ended[spot].add(f.commit)
            for at, machine, thread in f.seen:
                if f.id not in imported or (machine, thread) != f.reader:
                    readers[spot, threads.follow(book.world.moves, (machine, thread))][
                        f.id
                    ] = at

    for one in book.faults.values():
        add(one)
    closed = defaultdict[str, set[tuple[str, str]]](set)
    for f in found:
        if len(f.base) >= 40:
            for commit in ended[f.repo, f.path, f.place]:
                closed[f.repo].add((f.base, commit))
    included = {
        repo: older_git.contains(repos[repo], pairs) for repo, pairs in closed.items()
    }

    def exact(f: Fault) -> str:
        keys = titles[(f.repo, f.path, f.place), _title(f.what)]
        return next((k for k in keys if same(book.faults[k], f)), "")

    def matches() -> Iterable[tuple[Fault, Fault | None]]:
        # Reserve exact matches first, so a rewording cannot take its neighbour's ID.
        for (reader, at), batch in groupby(found, key=lambda f: (f.reader, f.at)):
            who = threads.follow(book.world.moves, reader)
            answer = list(batch)
            used = {exact(f) for f in answer}
            for f in answer:
                spot = f.repo, f.path, f.place
                key = exact(f)
                if not key and not manual:
                    earlier = readers[spot, who]
                    key = max(
                        (
                            k
                            for k, t in earlier.items()
                            if k not in used and t < at and same(book.faults[k], f)
                        ),
                        key=lambda k: (earlier[k], -abs(book.faults[k].line - f.line)),
                        default="",
                    )
                if key:
                    used.add(key)
                    if not manual:
                        readers[spot, who][key] = max(
                            at, readers[spot, who].get(key, 0)
                        )
                    if key not in titles[spot, _title(f.what)]:
                        titles[spot, _title(f.what)].append(key)
                yield f, book.faults.get(key)

    texts: Row = held.setdefault("texts", {})
    taken: dict[str, None] = {}
    for f, old in matches():
        mark = digest([_words(f.what), _words(f.day)])
        if not old:
            if f.id in book.faults:
                f = f._replace(id=digest([f.id, mark, f.line])[:8])
            if near := next(
                (
                    key
                    for key in beside[f.repo, f.path, f.place]
                    if same(book.faults[key], f)
                ),
                None,
            ):
                f = f._replace(similar=near)
            add(f)
            one = f
        else:
            one = old
            seen = texts.setdefault(
                old.id, [digest([_words(old.what), _words(old.day)])]
            )
            if mark not in seen and not any((m, t) == f.reader for _, m, t in old.seen):
                one = one._replace(seen=[*one.seen, *f.seen])
                if one.state == NOT:
                    one = one._replace(repeat=f.what)
            if old.state == CLOSED and (f.base, old.commit) in included.get(
                f.repo, set()
            ):
                held.setdefault("returned", {})[old.id] = old.commit
                one = one._replace(
                    state=OPEN,
                    who=None,
                    since=0,
                    due=0,
                    asked=0,
                    told=0,
                    over=0,
                    why="",
                    commit="",
                    repeat=f.what,
                    base=f.base,
                )
            if readings.ALL_WEIGHTS.index(f.weight) < readings.ALL_WEIGHTS.index(
                old.weight
            ):
                one = one._replace(
                    weight=f.weight,
                    told=0,
                    due=0,
                    asked=0,
                    state=f.state if old.state == LIES else one.state,
                )
            if f.repair and one.repair != f.repair:
                one = one._replace(repair=f.repair)
            if f.commit and one.state in (OPEN, LIES):
                one = one._replace(state=MENDED, commit=f.commit, over=book.now)
        book.faults[one.id] = one
        marks = texts.setdefault(one.id, [])
        if mark not in marks:
            marks.append(mark)
        taken[one.id] = None
    return list(taken)


def _refresh(
    book: Book,
    repo: str,
    root: Path,
    version: older_git.Version | None,
    held: Row,
    authors: Row,
    items: list[Fault],
    manual: bool,
    data: dict[older_git.At, older_git.File],
) -> None:
    """Only a changed live line needs places and blame again. A new working tip can carry a Mends line."""
    here = book.world.here
    active = {one.id: one for one in items if one.state not in (CLOSED, NOT)}
    people = {
        a: person
        for a, person in older.work(book.world).people.items()
        if repo in person["repos"]
    }
    # Moving branches do not change the published file. Blame only a new place or a new live version.
    previous = held.setdefault("live", {}).get(repo, "")
    marks = held.setdefault("places", {})
    mark = digest(
        [(key, row["branch"], row["ticket"]) for key, row in sorted(people.items())]
    )
    # Read the sign before Git. A concurrent publication must still be seen on the next look.
    checked = held.setdefault("checked", {})
    if not version and not manual:
        sign = digest(
            [
                older_git.sign(root),
                mark,
                sorted(
                    (f.id, f.weight, f.state, f.commit, f.base) for f in active.values()
                ),
            ]
        )
        if checked.get(repo) == sign:
            return
        checked[repo] = sign
    else:
        checked.pop(repo, None)
    version = version or older_git.version(root)
    fresh = {
        one.id: one
        for one in items
        if (
            one.id in active
            and (
                one.id not in authors
                or book.before.get(one.id, one).weight != one.weight
            )
        )
        or (
            previous != version.tip
            and (one.id in active or one.over > book.now - MONTH)
        )
    }
    if version.tip and fresh:
        anchors = held.setdefault("anchors", {})
        revisions = {
            key: previous if previous and key in book.before else one.base
            for key, one in fresh.items()
        }
        wanted = [(version.tip, one.path) for one in fresh.values()]
        wanted.extend(
            (revisions[key], one.path)
            for key, one in fresh.items()
            if key not in anchors
        )
        data.update(older_git.contents(root, (at for at in wanted if at not in data)))
        samples: dict[str, older_git.Sample] = {}
        for key, one in fresh.items():
            if key in anchors:
                samples[key] = anchors[key]
            elif old := data.get((revisions[key], one.path)):
                if one.line <= len(old.text):
                    samples[key] = old.where(one.line)[1]
        fresh = older_git.follow(root, version.tip, data, fresh, samples)
        # The few identifying lines stay local. Never copy a possible secret or any file to a peer.
        for key, one in fresh.items():
            if not one.gone and (current := data.get((version.tip, one.path))):
                samples[key] = current.where(one.line)[1]
            anchors[key] = {
                line: offset
                for line, offset in samples.get(key, {}).items()
                if older_read.safe(line)
            }
        held["live"][repo] = version.tip
        book.faults.update(fresh)
        active.update({key: one for key, one in fresh.items() if key in active})
    needs = active if marks.get(repo) != mark else fresh
    if needs:
        authors.update(
            older_git.writers(root, version, needs.values(), people, book.now)
        )
        marks[repo] = mark
    if manual:
        # During an import only an explicit Mended line needs a publication check. The minute look
        # looks for new trailers across all open branches in one go for the entire project.
        awaiting = {f.commit for f in active.values() if f.state == MENDED and f.commit}
        published = older_git.publication(root, version.tip, awaiting)
        for one in active.values():
            if one.commit in published:
                book.faults[one.id] = one._replace(
                    state=CLOSED, commit=published[one.commit], over=book.now
                )
        return
    returned = held.get("returned", {})
    ends = digest(
        [version.refs, sorted((k, f.commit) for k, f in active.items()), returned]
    )
    if held.setdefault("ends", {}).get(repo) != ends:
        repairs = older_git.repairs(root, version, active.values(), returned)
        for key, (number, live) in repairs.items():
            one = active[key]
            if number == returned.get(key):
                continue
            if one.home == here and (live or one.state != MENDED):
                book.faults[key] = one._replace(
                    state=CLOSED if live else MENDED, commit=number, over=book.now
                )
        held["ends"][repo] = ends


def _behind(previous: Row, current: Row, told: bool) -> bool:
    """Give the first day to backfill. Keep one warning until the backlog is under an hour."""
    now = current["look"]
    lag = now - current["at"]
    return (
        lag > 3600
        and now - current["first"] >= 86400
        and (told or lag >= previous["look"] - previous["at"])
    )


def take(
    state: Path,
    world: desk.World,
    now: float,
    manual: Said | None = None,
    reserve: Callable[[Book, str, str, str], None] | None = None,
) -> tuple[list[str], list[Row]]:
    """Keep the cursor, all faults and their groups together. No database lock while asking Git or T3."""
    with migration_view.opened(older.store(state), 0.1) as db:
        saved: Row = (
            migration_view.kept(db, "older", "writers", "bad", "folders", "lag_told")
            if db
            else {}
        )
    held: Row = saved.get("older", {})
    # Replaying a file must not put a moved fault back or undo a later assignment.
    imports: Row = held.setdefault("imports", {})
    import_key = digest([manual.root, manual.text]) if manual else ""
    if manual and import_key in imports:
        return imports[import_key], []
    messages = [manual] if manual else []
    previous_cursor = held.get("cursor", {})
    if manual is None:
        messages, held["cursor"] = older_read.messages(
            world.here, held.get("cursor", {}), now
        )
    wrong: Row = {}
    book = Book(state, world, now)
    repos = {
        key: Path(value)
        for key, value in saved.get("folders", {}).items()
        if Path(value).is_dir()
    }
    repos.update(older.repositories(state))
    entries, head = _entries(book, messages, repos, wrong)
    versions: dict[str, older_git.Version] = {}
    files_by_repo: dict[str, dict[older_git.At, older_git.File]] = {}
    found = _resolve(entries, repos, versions, wrong, world.here, files_by_repo)
    authors: Row = saved.get("writers", {})
    # A report of a renamed function can arrive at the same look that first sees the rename.
    # Match it against the new and previous names, including recently closed groups.
    for name, version in versions.items():
        if version.tip and held.get("live", {}).get(name) not in (None, version.tip):
            previous = [
                f
                for f in book.before.values()
                if f.repo == name and f.home == world.here
            ]
            _refresh(
                book,
                name,
                repos[name],
                version,
                held,
                authors,
                previous,
                manual is not None,
                files_by_repo[name],
            )
    taken = _merge(book, found, repos, held, manual=manual is not None)
    by_repo = defaultdict[str, list[Fault]](list)
    for f in book.faults.values():
        if f.home == world.here and f.repo in repos:
            by_repo[f.repo].append(f)
    for name, batch in by_repo.items():
        root = repos[name]
        _refresh(
            book,
            name,
            root,
            versions.get(name),
            held,
            authors,
            batch,
            manual is not None,
            files_by_repo.get(name, {}),
        )
    serious = [key for key in taken if book.faults[key].weight in readings.WEIGHTS]
    if head and taken:
        for key in taken:
            if book.faults[key].state == LIES:
                book.faults[key] = book.faults[key]._replace(state=OPEN)
        group = book.manual(taken, head)
        if head.who and manual and not book.groups[group].manual:
            if not reserve:
                raise desk.No(
                    "older_reserve", "Name the writer with the older add command."
                )
            try:
                reserve(book, group, head.who, head.until)
            except desk.No as exc:
                wrong[digest([group, head.who])] = _wrong(manual, exc.said)
    else:
        book.place(k for k in serious if not book.faults[k].group)
    book.settle()
    changed = changes(book.before, book.faults)
    units = changes(book.was, book.groups)
    bad: Row = saved.get("bad", {}).copy()
    if manual:
        rejected: Row = held.setdefault("rejected", {})
        source = digest([manual.root, manual.file])
        for key in rejected.pop(source, []):
            bad.pop(key, None)
        if wrong:
            rejected[source] = list(wrong)
        elif taken:
            imports[import_key] = taken
    # File errors last until a corrected import. Conversation errors travel for one week.
    bad = {
        key: row
        for key, row in (bad | wrong).items()
        if row["source"] or row["at"] > now - older.WEEK
    }
    revised = bad != saved.get("bad", {})
    folders = {k: str(v) for k, v in repos.items() if k in by_repo}
    with older.writing(state) as db:
        if revised:
            older.changed(db, now)
        older.put(db, changed, now)
        older.put(db, units, now, grouping=True)
        neighbours_list.keep(
            db, now, older=held, writers=authors, bad=bad, folders=folders
        )
    if changed or units or revised or authors != older.writers(world):
        world.older_view = None
    if manual is None and "look" in previous_cursor:
        told = saved.get("lag_told", False)
        late = _behind(previous_cursor, held["cursor"], told)
        if late != told:
            why = "The reader of older faults is more than an hour behind and is not catching up."
            if who_hears.matter(state, "older_read", "OUR CHECKS", why if late else ""):
                with older.writing(state) as db:
                    neighbours_list.keep(db, now, lag_told=late)
    if manual and (changed or units or revised):
        desk.spread(state, now)
    return taken, list(wrong.values())


def run(
    state: Path,
    world: desk.World,
    now: float,
    manual: Said | None = None,
    reserve: Callable[[Book, str, str, str], None] | None = None,
) -> tuple[list[str], list[Row]]:
    folder = state / "older"
    files.ensure_private_dir(folder, base=state)
    with (
        files.exclusive_lock(folder / "take.lock", timeout_s=1 if manual else 0),
        repository.within(30),
    ):
        return take(state, world, now, manual, reserve)
