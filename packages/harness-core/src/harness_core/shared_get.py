"""A commit that another machine has made: ask the shared place for it, and bring it here.

All of it goes over one line, as to open that takes longer than everything else. First a question and its answer. Whoever
wants the commit says so, and on the same line Git at the other end hands it to Git here.

Nobody's branch, files or `FETCH_HEAD` change. What comes gets a name of its own in the same command, because Git can lose
a commit without one (docs/git-packs.md).

**Nothing that the other end says is taken as it comes.** Its answer has to have the form that we write and to be about what
was asked (`_checked`). Its texts are made fit to be read by people (`shared.plain`). And a commit counts as here only once
Git here has found every object of it and of all that lies before it (`_whole`).
"""

import subprocess
import threading
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, cast

from harness_core import (
    files,
    git_packs,
    neighbours,
    parity,
    paths,
    radar,
    receipts,
    screen,
    shared,
    shared_git,
    who_has,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, lines, offline
from harness_core.neighbours_list import digest
from harness_core.processes import finish_group
from harness_core.screen import few
from harness_core.shared_give import LIMIT_S, NUMBER, VERSION, called, sent

type Row = dict[str, Any]

GOT: Final = "refs/harness/got/"
"""The names of what came here. They are not in `shared.GOES`, so nobody sends them on, and nothing goes round in circles."""
NEW: Final = "refs/harness/getting/"
"""The same while it comes. If this is cut off, the next time takes the place of what is left."""
_STAY: Final = (
    *("refs/heads/", "refs/tags/", GOT),
    # The shared place throws nothing away that a branch ever had.
    *(f"{shared.AREA}/*/{shared.HEADS}/**", f"{shared.AREA}/*/{shared.BEFORE}/**"),
)
"""The names that keep a commit, with the published line. Every other one goes by itself: T3 deletes its own, the open work of
a folder gets a new one every few minutes, a branch of a remote goes when it is gone there, and `NEW` with the next transfer."""
_BLOCK: Final = ("commits", "made_on", "on", "under", "said", "sent", "more_sent")
ANSWER_S: Final = 30.0
"""How long an answer may take, from the first knock on. An ordinary one takes three or four seconds."""
GIT_S: Final = 120.0


class _Asks:
    """The repositories of this workspace, and which commits are asked for."""

    def __init__(self, ws: Path, words: Sequence[str]) -> None:
        root = radar.canonical_workspace(ws)
        typed = {receipts.canonical_repo_key(r, ws): r for r in parity.members(ws)}
        named = {receipts.canonical_repo_key(r, root): r for r in parity.members(root)}
        # In a worktree HEAD is what is checked out there.
        self.repos = {name: typed.get(name, repo) for name, repo in named.items()}
        ends = list(dict.fromkeys(e for word in words for e in word.split("..") if e))
        self.here: dict[str, dict[str, str]] = {}
        self.about: Row = {}
        self.cannot: list[str] = []
        for name, repo in self.repos.items():
            try:
                # harness: allow-loop-io a few questions for each repository of the workspace
                about = shared.about(repo)
                known = zip(ends, who_has.commits_of(repo, ends), strict=True)
                self.here[name] = {end: commit for end, commit in known if commit}
                self.about[name] = about
            except shared.No as no:
                self.cannot.append(str(no))
            except HarnessError, OSError, ValueError:
                self.cannot.append(f"{name} can't be read here")
        self.words = {word: said for word in words if (said := self._number(word))}

    def _number(self, word: str) -> str:
        """A name such as `main` is another commit on another machine. So only numbers go there, and names that say of
        which machine they are. A number goes as it was typed: it can begin another commit there."""
        ends = [
            end
            if NUMBER.fullmatch(end) or shared.named(end)
            else next((of[end] for of in self.here.values() if end in of), "")
            for end in word.rsplit("..", 1)
        ]
        return "..".join(ends) if all(ends) else ""


def words_of(config: paths.HarnessPaths, typed: Sequence[str]) -> list[str]:
    """What somebody has typed, by the names that Git has for it here. A quoted list is one word with a line for each."""
    me = neighbours.name_here(config.state)
    lines = [one for word in typed for one in word.splitlines() if one.strip()]
    return list(dict.fromkeys(called(one, me) for one in lines or typed))


def ask(
    config: paths.HarnessPaths, ws: Path, listed: Row, words: Sequence[str], get: bool
) -> Row | None:
    """What the shared place knows of these commits. With `get` they are here afterwards, as far as they can be had.

    None where nobody has set a shared place, and where no word is the number of a commit. On the place itself nobody has
    to be asked: what is known there comes into the list that is `listed` already.
    """
    found: Row = {"name": "", "why": "", "repos": [], "unread": [], "shut": []}
    found |= {"lacks": listed["unknown"], "alone": False}
    got: dict[str, Row] = {}
    found["got"] = got if get else None
    try:
        place = shared.place(config)
    except HarnessError as exc:
        why = f"host.toml here is wrong ({exc.code}), and says which machine it is"
        return {**found, "name": "The shared place", "why": why}
    found["alone"] = not place
    if not place and not get:
        return None
    try:
        asks = _Asks(ws, words)
        for word in words if get else ():
            _have(config, asks, word, got)
    except HarnessError as exc:
        why = f"it could not be done here ({exc.code})"
        return {**found, "name": "This list", "why": why}
    except shared.No as no:
        return {**found, "name": "This list", "why": str(no)}
    if place and place.here:
        repos = [(asks.repos[one["repo"]], one) for one in listed["repos"]]
        sent(config, repos)
    if not place or place.here or not asks.words:
        return found if get else None
    found["name"] = place.name
    question = {"v": VERSION, "words": asks.words, "repos": asks.about}
    tried: set[str] = set()
    greeted = False
    try:
        if not asks.about:
            raise shared.No("; ".join(asks.cannot))
        # A line for each repository, and one more if what came is not whole. Then all of it comes anew, also what Git
        # believes to have here.
        while True:
            with line_to(place, "give") as line:
                try:
                    said = _checked(heard(line, config, place, question), asks)
                except shared.Again:
                    if greeted:
                        raise
                    greeted = True
                    continue
                found |= {**said, "cannot": asks.cannot}
                _only_more(found["repos"], listed)
                _one_meaning(asks, said, place.name, got)
                left = _left(config, asks, said["repos"], got) if get else []
                if not left:
                    break
                at, ends = left[0]
                name: str = at["repo"]
                anew = name in tried
                _bring(config, line, asks.repos[name], at, ends, got, anew=anew)
                whole = ends.keys() <= got.keys()
                if len(left) == 1 and whole:
                    break
                if not whole and anew:
                    raise shared.No("what came is not whole, so it was not kept")
                tried.add(name)
    except shared.No as no:
        why = str(no).removeprefix(f"{place.name} says: ")
        found["why"] = why
    except HarnessError as exc:
        found["why"] = f"it could not be done here ({exc.code})"
    return found


def _bring(
    config: paths.HarnessPaths,
    line: subprocess.Popen[bytes],
    repo: Path,
    at: Row,
    ends: dict[str, str],
    got: dict[str, Row],
    *,
    anew: bool,
) -> None:
    """Add to `got` those of these commits that are here now, whole, also if the line breaks off after some of them. One at a
    time brings something into a repository."""
    with _alone(config, repo, "getting", LIMIT_S):
        # Somebody else can have brought them in the meantime.
        _keep(config, repo, ends, got)
        left = {word: commit for word, commit in ends.items() if word not in got}
        if not left:
            return
        try:
            _fetch(line, repo, at, {*left.values()}, anew=anew)
        except shared.No:
            # Git can stumble over what is missing here. Everything anew is much, so nothing else is a reason for that.
            if anew or _whole(repo, "--all"):
                raise
        finally:
            _keep(config, repo, left, got, came=True)
            # Only one at a time is here, so every other name of this kind is left of one that was cut off.
            old = _names(repo, NEW).items()
            shared_git.update(repo, [f"delete {ref} {oid}" for ref, oid in old])


@contextmanager
def _alone(
    config: paths.HarnessPaths, repo: Path, what: str, limit: float
) -> Generator[None]:
    """Only one at a time does this in a repository, from whichever of its folders."""
    lock = shared.file(config, f"{what}-{digest(str(parity.store(repo)))}.lock")
    files.ensure_private_dir(lock.parent, base=config.state)
    with files.exclusive_lock(lock, timeout_s=limit):
        yield


@contextmanager
def line_to(place: shared.Place, word: str) -> Generator[subprocess.Popen[bytes]]:
    """The line to the place, where `harness commits WORD` answers. Nothing of it is left after the block, whatever the other end does."""
    line = shared.begin(place.there, word, subprocess.PIPE)
    try:
        yield line
    finally:
        finish_group(line)
        for pipe in (line.stdin, line.stdout, line.stderr):
            if pipe:
                pipe.close()


def heard(
    line: subprocess.Popen[bytes],
    config: paths.HarnessPaths,
    place: shared.Place,
    question: Row,
) -> Row:
    """Its answer. If there is none, or it says no, that is raised as a reason: `Again` if the place has only now left on this
    machine by what it is known."""
    assert line.stdin and line.stdout
    late = threading.Timer(ANSWER_S, finish_group, (line,))
    late.start()
    try:
        shared.say(line.stdin.fileno(), {**question, "who": shared.me(config)})
        said = shared.hear(line.stdout.fileno())
    except shared.Away:
        raise
    except shared.No, BrokenPipeError:
        with suppress(subprocess.TimeoutExpired):
            line.wait(2)
        raise shared.No(_ended(line)) from None
    finally:
        late.cancel()
    if no := shared.refused(place.name, said):
        raise no
    return said


def _ended(line: subprocess.Popen[bytes]) -> str:
    code = line.returncode
    if code is None or code < 0:
        return f"no answer within {ANSWER_S:.0f} seconds"
    why = shared.ended(code)
    if code == 255 and line.stderr:
        # Then it was ssh itself, and its last line says what is wrong.
        said = line.stderr.read().decode(errors="replace").strip().splitlines()
        why += f" ({screen.line(said[-1])})" if said else ""
    return why


def _checked(said: Row, asks: _Asks) -> Row:
    """The answer, if it has the form that we write and is about what was asked. A part of it that isn't refuses all of it:
    then nobody knows what the rest is worth."""
    try:
        repos = [_repo(one, asks) for one in said["repos"]]
        texts = {key: [*map(shared.plain, said[key])] for key in ("unread", "shut")}
        return {
            **texts,
            "repos": repos,
            "many": [w for w in asks.words if w in said["many"]],
        }
    except LookupError, TypeError, ValueError, AttributeError, ArithmeticError, OSError:
        raise shared.No(
            "its answer can't be read, or is about something else"
        ) from None


def _repo(said: Row, asks: _Asks) -> Row:
    ends: dict[str, str] = {}
    for word, commits in cast(dict[str, str], said["ends"]).items():
        typed, came = asks.words[word].rsplit("..", 1), commits.rsplit("..", 1)
        for one, commit in zip(typed, came, strict=True):
            if not OID.fullmatch(commit):
                raise ValueError
            if NUMBER.fullmatch(one) and not commit.startswith(one):
                raise ValueError
        ends[word] = commits
    blocks = [_block(block) for block in said["blocks"]]
    about = {"repo": said["repo"], "line": shared.plain(said["line"])}
    if said["repo"] not in asks.about or type(said["store"]) is not int:
        raise ValueError
    return {**about, "store": said["store"], "ends": ends, "blocks": blocks}


def _block(said: Row) -> Row:
    """What is known of some commits. Its texts stay as they are, and whoever prints one makes it fit for that."""
    block = {key: said[key] for key in _BLOCK if key in said}
    for row in block["commits"]:
        if not OID.fullmatch(row["commit"]):
            raise ValueError
        row |= {"short": row["commit"][: len(row["short"])], "at": int(row["at"])}
    for row in block.get("sent", ()):
        if row["kind"] not in shared.GOES.values():
            raise ValueError
        row |= {key: int(row[key]) for key in ("on_top", "since")}
    # What can't be shown lacks something.
    who_has.block_lines(block, "", alone=False)
    return block


def _one_meaning(asks: _Asks, said: Row, place: str, got: dict[str, Row]) -> None:
    """A few digits can begin one commit here and another one there. Then nobody but the one who asks knows which is meant."""
    for word in asks.words:
        here = {known[word] for known in asks.here.values() if word in known}
        there = {one["ends"][word] for one in said["repos"] if word in one["ends"]}
        if word not in said["many"] and (not here or here | there == here):
            continue
        got.pop(word, None)
        other = "more than one commit" if word in said["many"] else "another commit"
        raise shared.No(f"{word} begins {other} there. Give more digits")


def _only_more(repos: Sequence[Row], listed: Row) -> None:
    """Leave out what the list here says already. Of a commit that everybody has, the place mostly knows nothing more."""
    known = {
        row["commit"]
        for repo in listed["repos"]
        for block in repo["blocks"]
        for row in block["commits"]
    }
    for repo in repos:
        repo["blocks"] = [
            block
            for block in repo["blocks"]
            if any(block.get(key) for key in ("sent", "said", "made_on"))
            or not known.issuperset(row["commit"] for row in block["commits"])
        ]


def _left(
    config: paths.HarnessPaths, asks: _Asks, repos: Sequence[Row], got: dict[str, Row]
) -> list[tuple[Row, dict[str, str]]]:
    """Each repository over there with the commits that are still to come from it. What a name stands for is known only
    now, so it can be here already."""
    left: dict[str, tuple[Row, dict[str, str]]] = {}
    for word in asks.words:
        have = [one for one in repos if word in one["ends"]]
        if word in got or not have:
            continue
        if len(have) > 1:
            names = " and ".join(one["repo"] for one in have)
            raise shared.No(
                f"{names} both have a commit {word}. Give more digits, if it is a number"
            )
        name, commit = have[0]["repo"], _end(have[0], word)
        # harness: allow-loop-io the few commits that somebody has typed
        _keep(config, asks.repos[name], {word: commit}, got)
        if word not in got:
            left.setdefault(name, (have[0], {}))[1][word] = commit
    return [*left.values()]


def _end(repo: Row, word: str) -> str:
    return repo["ends"][word].rpartition("..")[2]


# --- the commit here -------------------------------------------------------------------------------------------------------


def _git(repo: Path, *words: str) -> subprocess.CompletedProcess[str]:
    """A question to Git here, without a replaced commit and without anything that it would fetch for it."""
    clean = {k: v for k, v in offline().items() if not k.startswith("GIT_")}
    names = ("GIT_NO_REPLACE_OBJECTS", "GIT_NO_LAZY_FETCH")
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *words],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            env=clean | dict.fromkeys(names, "1") | {"LC_ALL": "C"},
            timeout=GIT_S,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError("shared_git_too_long", detail={"step": words[0]}) from None


def _whole(repo: Path, commit: str) -> bool:
    """Whether this very commit is here with every file that it has, and all commits before it with all of theirs. With
    `--all` the same of every name here.

    Git gives a commit its number from what is in it, and has reckoned that anew for all that came. Here it goes through all
    that the commit names, and stops at the first thing that is missing. It must not believe two files of its own for that:
    the one that says where a shallow clone ends, and the one that repeats what the commits say, also of a lost one.
    """
    return complete(repo, [commit])


def complete(repo: Path, commits: Iterable[str]) -> bool:
    """The same check for several tips, walking their common history only once."""
    asked = ("rev-list", "--quiet", "--objects", "--stdin")
    how = ("-c", "core.commitGraph=false", "--shallow-file", "", *asked)
    try:
        parity.read(repo, *how, data=lines([*commits]))
    except HarnessError:
        return False
    return True


def _have(
    config: paths.HarnessPaths, asks: _Asks, word: str, got: dict[str, Row]
) -> None:
    """Add the commit to `got` if it is here already."""
    if len({known[word] for known in asks.here.values() if word in known}) > 1:
        raise shared.No(f"more than one repository here has a commit {word}")
    for name, known in asks.here.items():
        # harness: allow-loop-io only the repository that has it is asked further
        if word in known and word not in got:
            _keep(config, asks.repos[name], {word: known[word]}, got)


def _keep(
    config: paths.HarnessPaths,
    repo: Path,
    ends: Mapping[str, str],
    got: dict[str, Row],
    *,
    came: bool = False,
) -> None:
    """Add to `got` those of these commits that are whole here. One that no name keeps gets one, before Git throws it away."""
    whole = {commit for commit in ends.values() if _whole(repo, commit)}
    if not whole:
        return
    line = ""
    with suppress(HarnessError, OSError, ValueError):
        line = who_has.published(repo)
    stay = (*_STAY, *([f"refs/remotes/{line}"] if line else []))
    # Git changes such names together or not at all. So nobody else changes one between the look at them and that. This is
    # another lock than the one for a transfer: nobody waits minutes for that to hear that a commit is here.
    with _alone(config, repo, "got", ANSWER_S):
        for commit in whole:
            asked = ("for-each-ref", "--count=1", f"--contains={commit}", *stay)
            # harness: allow-loop-io the few commits that somebody has typed
            if not _git(repo, *asked).stdout:
                # So one name stays for each line of work, however often somebody asks for its newest.
                old = _names(repo, GOT, f"--merged={commit}").items()
                orders = [f"delete {ref} {oid}" for ref, oid in old]
                shared_git.update(repo, [f"update {GOT}{commit} {commit}", *orders])
        names = _names(repo, GOT)
    about = {"folder": str(repo), "name": "", "came": came}
    rows = {
        commit: {
            **about,
            "commit": commit,
            "look": _ways(repo, commit, line or "HEAD"),
        }
        for commit in whole
    }
    got |= {word: rows[commit] for word, commit in ends.items() if commit in rows}
    # One of them can have another one in its history, also one from before. Then one name keeps both.
    for row in got.values():
        if row["folder"] == str(repo):
            name = GOT + row["commit"]
            row["name"] = name if name in names else ""


def _ways(repo: Path, commit: str, line: str) -> list[str]:
    """The commands that show it, as somebody can run them from any folder."""
    short = _git(repo, "rev-parse", "--short=12", commit).stdout.strip() or commit
    above = _git(repo, "rev-list", "--parents", "--max-count=1", commit, "--").stdout
    # Of one with two parents Git shows only what is in neither. A snapshot of open work can have two.
    if len(above.split()) > 2:
        ways = [screen.command("git -C {} show --first-parent {}", repo, short)]
    else:
        ways = [screen.command("git -C {} show {}", repo, short)]
    ways.append(screen.command("git -C {} log {}", repo, short))
    if not _git(repo, "merge-base", line, commit).returncode:
        ways.append(screen.command("git -C {} diff {}...{}", repo, line, short))
    elif not _git(repo, "rev-parse", "--verify", f"{line}^{{commit}}").returncode:
        # They have nothing in common, so there is no point from which it began.
        ways.append(screen.command("git -C {} diff {} {}", repo, line, short))
    return [way for way in ways if way]


def _fetch(
    line: subprocess.Popen[bytes],
    repo: Path,
    at: Row,
    commits: Iterable[str],
    *,
    anew: bool,
    area: str = NEW,
) -> None:
    """Git here takes the commits from Git at the other end, on the line that is open."""
    assert line.stdin and line.stdout
    # Under a name that says that nobody has looked at it yet. A name of what is here is only given to what is whole.
    first = {area + commit: commit for commit in commits}
    shared.say(line.stdin.fileno(), {"store": at["store"]})
    fds = (line.stdout.fileno(), line.stdin.fileno())
    try:
        shared_git.fetch(repo, *fds, first, LIMIT_S, anew=anew)
    except shared.No as no:
        with suppress(HarnessError):
            if lost := git_packs.lost(repo):
                raise shared.No(f"{lost} {lost.way}") from None
        # Git says in it what the other end has said to it.
        raise shared.No(screen.line(no, 600)) from None


@contextmanager
def receiving(
    line: subprocess.Popen[bytes], repo: Path, at: Row, commits: set[str], *, anew: bool
) -> Generator[None]:
    """Keep what comes under temporary names until the caller has given it permanent ones.

    Every visit has its own names, so a failed transfer or a lost race leaves nobody else's names to clear away.
    """
    area = f"refs/harness/receiving/{token_hex(16)}/"
    try:
        if commits:
            _fetch(line, repo, at, commits, anew=anew, area=area)
        yield
    finally:
        if commits:
            old = _names(repo, area)
            shared_git.update(repo, (f"delete {ref} {oid}" for ref, oid in old.items()))


def _names(repo: Path, area: str, *more: str) -> dict[str, str]:
    """The names of this kind, with the commit of each."""
    form = "--format=%(refname) %(objectname)"
    known = _git(repo, "for-each-ref", form, *more, area).stdout
    return {ref: oid for ref, oid in (row.split(" ") for row in known.splitlines())}


# --- what is printed -------------------------------------------------------------------------------------------------------


def _not_here(found: Row, ws: Path) -> list[str]:
    """Whoever only asks has to know that Git here does not have it yet, and how that is changed."""
    if found["got"] is not None:
        return []
    lacks: dict[str, None] = {}
    for word in found["lacks"]:
        for commit in [
            _end(one, word) for one in found["repos"] if word in one["ends"]
        ]:
            typed = word.rpartition("..")[2]
            lacks[typed if commit.startswith(typed) else commit[:12]] = None
    if not lacks:
        return []
    ask = "harness radar who --workspace {} --commit {} --get"
    way = screen.command(ask, ws, [*lacks])
    how = f"To have it here: `{way}`." if way else "With `--get` it comes here."
    return [f"Not here yet: {', '.join(lacks)}. {how}"]


def lines_of(found: Row, ws: Path) -> list[str]:
    """What the shared place knows, and what came here, for whoever reads it in a terminal."""
    out: list[str] = []
    name = found["name"]
    if any(repo["blocks"] for repo in found["repos"]):
        out.append(f"On {name}, where the commits of all machines lie:")
    for repo in found["repos"]:
        for block in repo["blocks"][: who_has.BLOCKS]:
            out += who_has.block_lines(block, "", alone=False)
        if over := len(repo["blocks"]) - who_has.BLOCKS:
            out += [f"And {over} more there. `--json` has them all."] * (over > 0)
    if found["why"]:
        out.append(
            f"{name} was of no help: {found['why']}. What only {name} knows is missing above. Try again in a minute, or run"
            " this on the machine where the commit was made."
        )
    elif name and not any(repo["ends"] for repo in found["repos"]):
        out.append(
            f"{name} knows no such commit either, or more than one that begins so. A machine sends a new one there within a"
            " minute."
        )
    if found["unread"]:
        out.append(
            f"On {name} nobody can look into this, so something can be missing: {few(found['unread'])}."
        )
    out += [f"{name} can't say everything: {one}." for one in found["shut"]]
    out += [
        f"{name} was not asked for all of it: {x}." for x in found.get("cannot", ())
    ]
    if found["alone"] and found["lacks"]:
        out.append(
            "No machine is set as the place for the commits of all, so only this one was looked at. docs/commits.md of the "
            "harness says how to set it."
        )
    # Two words can be the same commit.
    got: dict[str, Row] = found["got"] or {}
    rows = {row["commit"]: row for row in got.values()}
    looks = [line for row in rows.values() for line in _look(row, len(rows) == 1)]
    return out + _not_here(found, ws) + looks


def _look(got: Row, alone: bool) -> list[str]:
    what = "It" if alone else got["commit"][:12]
    how = "came here just now, whole" if got["came"] else "is here already, whole"
    under = f", under {got['name']}" if got["name"] else ""
    said = f"{what} {how}{under}. No branch and no file has changed."
    if not got["look"]:
        return [f"{said} It lies in {screen.name(got['folder'])}."]
    return [f"{said} Look at it with:", *(f"    {way}" for way in got["look"])]
