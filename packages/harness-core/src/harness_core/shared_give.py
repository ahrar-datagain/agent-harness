"""At the shared place: what is known here of a commit, and the commit itself for whoever wants it.

Another machine starts this over ssh (`shared_get`). It asks once, and gets the list that `harness radar who --commit` has
here, with the names under which the machines have sent the commit, and the threads that work there.

**What somebody may have is decided here, by who asks, and never by what is asked for.** It is what lies under a name that is
meant for this caller (`_meant`), with all that lies before it. A number or a name in a question only chooses from that.
All else that this repository holds is not there for whoever asks: T3's own snapshots, the stash, what no name has. Only then
Git hands out the commits that were chosen, and it knows no others (`shared_git`).

Nothing changes here for any of it.
"""

import os
import re
import signal
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    files,
    machines,
    neighbours,
    neighbours_list,
    own_changes,
    parity,
    paths,
    radar,
    receipts,
    shared,
    shared_git,
    shared_take,
    who_has,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID

type Row = dict[str, Any]
type Threads = Mapping[tuple[str, str], list[Row]]
"""The open threads of all machines, by machine and branch."""

VERSION: Final = 1
LINES: Final = "published"
LIMIT_S: Final = 900
"""How long one who has come may stay, with all that Git hands out."""
_WORDS: Final = 50
_MOST: Final = 5
_ORDER: Final = (shared.HEADS, shared.OPEN)
_PUBLISHED: Final = "refs/remotes/"
_ALL: Final = (f"{shared.AREA}/", *shared.GOES, _PUBLISHED)
"""Nothing else of what a repository holds is meant for anybody."""
NUMBER: Final = re.compile(r"[0-9a-f]{4,64}")


class _Asked(NamedTuple):
    words: dict[str, list[str]]
    """What was asked for, each with the commit, or the two ends of a range, as numbers or names."""
    repos: dict[str, Row]
    """The repositories of the other machine, as `shared.about` describes them."""


def called(word: str, me: str) -> str:
    """`big:fix/totals` is that branch of that machine, by the name that it has on the machine `me`. So is
    `big:refs/harness/open/shop-1a2b` the open work of that folder. Of a range each end can be one, and everything else stays
    as it is."""

    def one(end: str) -> str:
        machine, colon, rest = end.partition(":")
        kind, rest = shared.local(rest) or (shared.HEADS, rest)
        ref = f"{shared.AREA}/{machine}/{kind}/{rest}" if colon else end
        return _here_called(ref, me) if shared.named(ref) else end

    return "..".join(one(end) for end in word.rsplit("..", 1))


def _here_called(ref: str, me: str) -> str:
    """What is `refs/shared/big/heads/x` for all others is only `refs/heads/x` on `big` itself."""
    name = shared.named(ref)
    if not name or name.over or name.machine != me:
        return ref
    return next(at for at, kind in shared.GOES.items() if kind == name.kind) + name.rest


def give(config: paths.HarnessPaths) -> int:
    """Whoever only asks goes after the answer, and that is no failure."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(LIMIT_S)
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        del os.environ[name]
    offers: list[tuple[Path, list[str]]] = []
    try:
        said = _answer(config, shared.hear(0), offers)
    except shared.No as no:
        said = shared.refusal(no)
    except (HarnessError, OSError, ValueError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        said = shared.refusal(shared.No(f"its harness can't answer ({why})"))
    try:
        shared.say(1, said)
        at = shared.hear(0).get("store")
    except shared.No, BrokenPipeError:
        return 0
    if isinstance(at, int) and 0 <= at < len(offers):
        store, commits = offers[at]
        with shared_git.offer(config, store, commits, 0, 1) as git:
            with suppress(subprocess.TimeoutExpired):
                git.wait(LIMIT_S)
    return 0


def _question(asked: Row) -> _Asked:
    """What was asked, if it has the form that we write. What it means is another question."""
    words, repos = asked.get("words"), asked.get("repos")
    if not isinstance(words, dict) or not isinstance(repos, dict):
        raise shared.No("the question can't be read")
    found = _Asked({}, {})
    for word, said in cast(dict[str, object], words).items():
        ends = said.rsplit("..", 1) if isinstance(said, str) else [""]
        if not all(NUMBER.fullmatch(end) or shared.named(end) for end in ends):
            raise shared.No("the question can't be read")
        found.words[word] = ends
    for name, about in cast(dict[str, object], repos).items():
        if not isinstance(about, dict):
            raise shared.No("the question can't be read")
        found.repos[name] = cast(Row, about)
    if len(found.words) > _WORDS:
        raise shared.No(f"it is asked for more than {_WORDS} commits at a time")
    return found


def _existing(repo: Path, tips: dict[str, str], asked: Row) -> Row:
    """What a receiver can compare without fetching. Give no information on numbers outside the published history."""
    raw, log = asked.get("existing", {}), asked.get("logs", {})
    if not isinstance(raw, dict) or not isinstance(log, dict):
        raise shared.No("the list of existing names can't be read")
    other = cast(Row, raw)
    known = {name: other[name] for name in tips.keys() & other.keys()}
    if not all(isinstance(oid, str) and OID.fullmatch(oid) for oid in known.values()):
        raise shared.No("the list of existing names can't be read")
    copies = shared.copied_lines(repo, known, cast(Row, log))
    rest = {
        name: oid
        for name, oid in known.items()
        if tips[name] != oid and name not in copies
    }
    here = set(own_changes.here(repo, set(rest.values())))
    here -= shared_take.outside(repo, here, tips.values())
    compare = {name: oid for name, oid in rest.items() if oid in here}
    behind = {
        name: ahead
        for name, (oid, ahead, _) in shared.distances(repo, compare).items()
        if tips[name] == oid
    }
    return {"copies": copies, "behind": behind}


def _answer(
    config: paths.HarnessPaths, said: Row, offers: list[tuple[Path, list[str]]]
) -> Row:
    """`master` is only for a project without `main`, and a local `main` never says where a line stands. A name that Git leaves
    out can have a commit too, so nobody may take the silence for a no. Where it isn't known who asks, only the repository goes
    there, and no word on who works in it."""
    if said.get("v") not in (VERSION, LINES):
        raise shared.No("its harness has another version of this")
    asked = _question(said)
    found: Row = {"unread": [], "shut": [], "many": [], "repos": []}
    who, here = _here(config, said, asked.repos, found["shut"])
    if said["v"] == LINES:
        lines: Row = {}
        for key, repo in here.items():
            try:
                # harness: allow-loop-io one set of published names per repository
                wanted = shared.line_names(repo)
                names = shared.tracking(repo, *wanted, "refs/heads/main")
                if "refs/remotes/origin/main" in names or "refs/heads/main" in names:
                    wanted.discard("refs/remotes/origin/master")
                tips = {name: names[name] for name in wanted if names.get(name)}
                known = own_changes.here(repo, set(tips.values()))
                if set(tips.values()).difference(known):
                    found["unread"].append(key)
                    continue
                extra = _existing(repo, tips, asked.repos[key])
                lines[key] = {"store": len(offers), "tips": tips, **extra}
                offers.append((repo, [*tips.values()]))
            except HarnessError, OSError:
                found["unread"].append(key)
        return {**found, "lines": lines}
    of: dict[Path, list[tuple[str, Path]]] = {}
    for name, repo in here.items():
        ws = radar.canonical_workspace(radar.resolve_workspace(repo))
        of.setdefault(ws, []).append((name, repo))
    listings: list[tuple[Path, Row]] = []
    meant: dict[Path, dict[str, str]] = {}
    for ws, repos in of.items():
        for name, repo in repos:
            # harness: allow-loop-io a few questions for each repository of that workspace
            meant[repo] = _meant(config, repo, who)
            ends = _chosen(config, repo, asked.words, meant[repo], found["many"])
            if who or ends.keys() != asked.words.keys():
                found["unread"] += _lost(repo)
            if not ends:
                continue
            key = receipts.canonical_repo_key(repo, ws)
            only = {key: meant[repo]}
            listed = who_has.listing(config, ws, [*ends.values()], only=only)
            for one in listed["repos"]:
                one |= {"repo": name, "ends": ends, "store": len(offers)}
                listings.append((repo, one))
                offers.append(
                    (repo, [end.rpartition("..")[2] for end in ends.values()])
                )
            if who:
                found["unread"] += listed["unread"]
                found["shut"] += listed["shut"]
    if who:
        sent(config, listings, meant)
    else:
        bare: Row = {"said": [], "made_on": "", "on": [], "under": ""}
        for _, one in listings:
            one["blocks"] = [{**block, **bare} for block in one["blocks"]]
    return {**found, "repos": [one for _, one in listings]}


def _here(
    config: paths.HarnessPaths,
    said: Row,
    asked: Mapping[str, Row],
    shut: list[str],
) -> tuple[str, dict[str, Path]]:
    """Which of our own machines asks, and which repositories here are those that it means.

    Every other one is without a name and can only have our own repository. It gets the same answer whatever else it asks
    for, so nobody learns from that what lies here. A client's commit never goes to a machine that is not in `[machines]`
    here."""
    try:
        who = shared.caller(config, said)
    except shared.Later:
        raise
    except shared.No:
        if said.get("v") == LINES:
            raise
        kept: object = files.read_state(config.state / "checkout.json", default={})
        at = cast(Row, kept).get("path") if isinstance(kept, dict) else None
        if not isinstance(at, str):
            raise
        own = radar.repo_owner(Path(at).resolve()) or Path(at).resolve()
        first = shared.about(own)["first"]
        if any(about.get("first") != first for about in asked.values()):
            raise
        return "", dict.fromkeys(asked, own)
    here: dict[str, Path] = {}
    index = shared.index(config, {str(row.get("first")) for row in asked.values()})
    for name, about in asked.items():
        try:
            # harness: allow-loop-io one search for each repository of that workspace
            repo = shared.find(config, about, index)
        except shared.No as no:
            shut.append(str(no))
            continue
        if machines.may_have(config, who, repo):
            here[name] = repo
        else:
            shut.append(f"{name} is not for {who}, by the settings there")
    return who, here


def _lost(repo: Path) -> list[str]:
    """What of the names nobody can read. It says nothing of what they are called."""
    listed = shared.listed(repo, *_ALL, decides=True)
    many = len(listed.damaged)
    said = [f"{many} name(s) in {repo.name} that Git can't read"] if many else []
    return said + ([f"all names in {repo.name}"] if listed.doubt else [])


def _meant(config: paths.HarnessPaths, repo: Path, who: str) -> dict[str, str]:
    """The names here that are meant for this caller, each with its commit: what is published, what other machines have sent,
    and what would leave this one itself. Of what another one has made, that one says to whom it may go on.

    Whoever has no name gets branches, and neither open work nor what a branch had before."""
    me = neighbours.name_here(config.state)
    goes: dict[str, bool] = {}

    def may(ref: str) -> bool:
        if ref.startswith(_PUBLISHED):
            return True
        own = shared.local(ref)
        name = shared.named(ref) or (own and shared.Name(me, *own))
        if not name:
            return False
        if not who:
            return name.kind == shared.HEADS and not name.over
        if name.machine not in goes:
            goes[name.machine] = shared.may_go(config, repo, name, who)
        return goes[name.machine]

    good = shared.listed(repo, *_ALL).good
    return {ref: commit for ref, commit in good.items() if may(ref)}


def _chosen(
    config: paths.HarnessPaths,
    repo: Path,
    words: Mapping[str, Sequence[str]],
    meant: Mapping[str, str],
    many: list[str],
) -> dict[str, str]:
    """The commits that were asked for, by their full number, as far as a name that is meant for this caller has them. The
    commits that no such name has are not there, whatever else holds them."""
    me = neighbours.name_here(config.state)
    ends = {end: _here_called(end, me) for some in words.values() for end in some}
    known, twice = _numbers(repo, [end for end in ends if NUMBER.fullmatch(end)])
    known |= {end: meant[ref] for end, ref in ends.items() if ref in meant}
    out = shared_take.outside(repo, {*known.values()}, {*meant.values()})
    known = {end: commit for end, commit in known.items() if commit not in out}
    many += [w for w, some in words.items() if any(x in twice for x in some)]
    return {
        word: "..".join(known[end] for end in some)
        for word, some in words.items()
        if all(end in known for end in some)
    }


def _numbers(repo: Path, numbers: Sequence[str]) -> tuple[dict[str, str], set[str]]:
    """The commit that each of these begins, and those that begin more than one thing here."""
    commits = who_has.commits_of(repo, numbers)
    known = {
        one: commit for one, commit in zip(numbers, commits, strict=True) if commit
    }
    left = [one for one in numbers if one not in known]
    if not left:
        return known, set()
    raw = parity.read(repo, "cat-file", "--batch-check", data="\n".join(left).encode())
    said = os.fsdecode(raw).splitlines()
    return known, {one for one in left if f"{one} ambiguous" in said}


def _people(config: paths.HarnessPaths) -> Threads:
    found: dict[tuple[str, str], list[Row]] = {}
    with suppress(*neighbours.broken()), neighbours.opened(config.state) as db:
        if db is None:
            return {}
        names = dict(db.execute("SELECT id, name FROM machines"))
        for part in neighbours_list.parts(db):
            if part.name != neighbours_list.THREADS:
                continue
            for id_, row in part.said["threads"].items():
                who = {"thread": id_, "machine": part.machine}
                who |= {key: row[key] for key in ("title", "state")}
                at = names.get(part.machine, ""), row["branch"]
                found.setdefault(at, []).append(who)
    return found


def _by_address(people: Threads, said: str) -> list[Row]:
    """The threads of these addresses, `ENVIRONMENT THREAD` with a comma between two. Of one that is gone only that is known."""
    known = {
        (who["machine"], who["thread"]): who for some in people.values() for who in some
    }
    found: list[Row] = []
    for machine, _, thread in (one.partition(" ") for one in said.split(",") if one):
        gone = {"machine": machine, "thread": thread, "title": "", "state": "gone"}
        if neighbours.ADDRESS.fullmatch(machine) and neighbours.ADDRESS.fullmatch(
            thread
        ):
            found.append(known.get((machine, thread), gone))
    return found[:_MOST]


def sent(
    config: paths.HarnessPaths,
    listings: Sequence[tuple[Path, Row]],
    meant: Mapping[Path, Mapping[str, str]] | None = None,
) -> None:
    """Add to each list of a repository from whom its commits have come, and which threads work there. For another machine
    only by the names that are `meant` for it."""
    people, me = _people(config), neighbours.name_here(config.state)
    for repo, one in listings:
        # harness: allow-loop-io the repositories of one workspace
        _names(repo, one, people, me, None if meant is None else meant[repo])


def _names(
    repo: Path,
    one: Row,
    people: Threads,
    me: str,
    meant: Mapping[str, str] | None,
) -> None:
    """Add to the block of each commit that was asked for under which names it lies here, the nearest first. Of this
    machine's own names those count on which a thread works.

    What is published needs none of it. It is everybody's.
    A snapshot of open work says itself who works there. A line of it can go on in the next one.
    """
    for block in one["blocks"]:
        ends = {end.rpartition("..")[2] for end in one["ends"].values()}
        ends &= {row["commit"] for row in block["commits"]}
        if not ends or one["line"] in block["on"]:
            continue
        commit = min(ends)
        says = "%(trailers:key=Harness-Thread,valueonly,unfold,separator=%x2C)"
        form = f"--format=%(ahead-behind:{commit}) %(refname) {says}%00"
        where = (f"--contains={commit}", f"{shared.AREA}/", *shared.GOES)
        # harness: allow-loop-io one question for each commit that somebody has asked for by its number
        listed = os.fsdecode(parity.read(repo, "for-each-ref", form, *where))
        rows: list[Row] = []
        for line in listed.split("\0"):
            ahead, _, ref, said = [*line.strip("\n").split(" ", 3), "", "", "", ""][:4]
            own = shared.local(ref)
            name = shared.named(ref) or (own and shared.Name(me, *own))
            if not name or meant is not None and ref not in meant:
                continue
            who = people.get((name.machine, name.rest), [])
            if name.kind == shared.OPEN:
                who = _by_address(people, said)
            if name.over:
                who = []
            if who or not own:
                more = {"on_top": int(ahead), "since": name.since, "who": who}
                rows.append({**name._asdict(), **more})
        rows.sort(
            key=lambda row: (
                *(bool(row["over"]), row["on_top"], _ORDER.index(row["kind"])),
                *(-row["since"], row["machine"], row["rest"]),
            )
        )
        block["sent"] = rows[:_MOST]
        block["more_sent"] = max(0, len(rows) - _MOST)
