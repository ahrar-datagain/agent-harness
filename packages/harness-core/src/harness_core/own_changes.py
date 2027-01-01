import hashlib
import os
import re
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import threads
from harness_core.errors import HarnessError
from harness_core.leak.repository import git, lines

type Places = dict[str, dict[str, str]]

type Dated = dict[str, list[Any]]

type Diffs = dict[Path, tuple[list[Any], dict[str, tuple[Any, dict[str, str]]]]]

READER: Final = "4"
COPIES_S: Final = 90 * 86_400
YOUNG_NS: Final = 2_000_000_000
FEW: Final = 100
MANY: Final = 2_000

_DRIVERS: Final = {
    **dict.fromkeys(("py", "pyi"), "python"),
    **dict.fromkeys(("css", "scss", "less"), "css"),
    **dict.fromkeys(("c", "h", "cc", "cpp", "hpp"), "cpp"),
    **{"md": "markdown", "go": "golang", "rs": "rust", "java": "java"},
    **{"kt": "kotlin", "rb": "ruby", "sh": "bash", "php": "php", "cs": "csharp"},
    **dict.fromkeys(("ts", "tsx", "mts", "js", "jsx", "mjs", "cjs"), ""),
}
_NAMED: Final = re.compile(
    r"\b(?:def|class|function\*?|const|let|var|interface|type|enum|func|fn|struct|trait|module|namespace)"
    r"\s+([A-Za-z_$][\w$]*)"
)
_HEAD: Final = re.compile(r"(?:import|from|export\s+(?:\*|\{)|package|use|require)\b")
_ESCAPED: Final = re.compile(r"\\([0-7]{3}|.)")
_ESCAPES: Final = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


class Commit(NamedTuple):
    key: str
    parents: list[str]


class Checkout(NamedTuple):
    folder: str
    head: str
    branch: str


def ask(
    repo: Path,
    *args: str,
    data: bytes = b"",
    warned: list[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    plain = ("--no-optional-locks", "-c", "core.fsmonitor=false")
    plain += ("-c", "core.preloadIndex=false")
    plain += ("-c", "core.quotePath=false")
    ours = {**os.environ, **(env or {})}
    return os.fsdecode(git(repo, *plain, *args, data=data, env=ours, warned=warned))


def key_of(author: str, when: str, subject: str) -> str:
    text = f"{author}\0{when}\0{subject}".encode(errors="surrogateescape")
    return hashlib.sha256(text).hexdigest()[:16]


def place_in(path: str, said: str) -> str:
    said = said.strip()
    if path.rpartition(".")[2].lower() not in _DRIVERS or _HEAD.match(said):
        return ""
    if named := _NAMED.search(said):
        return named[1]
    return threads.one_line(" ".join(said.lstrip("#").split())[:60])


def path_in(line: str) -> str:
    both = line[len("diff --git ") :]
    one = both[: len(both) // 2]
    if not one.startswith('"'):
        return one[2:]

    def plain(found: re.Match[str]) -> str:
        said = found[1]
        return chr(int(said, 8)) if len(said) == 3 else _ESCAPES.get(said, said)

    return _ESCAPED.sub(plain, one[3:-1])


def _hunks(text: str) -> Places:
    found: dict[str, dict[str, Any]] = {}
    lines: dict[str, list[str]] = defaultdict(list)
    at: dict[str, Any] = {}
    path, mark = "", None
    for line in text.split("\n"):
        if line[:1] in "+-" and mark is not None and line:
            mark.update(os.fsencode(line))
        elif line.startswith("diff --git "):
            path, mark = path_in(line), None
            at = found.setdefault(path, {})
        elif path and line.startswith("@@ "):
            place = place_in(path, line.partition(" @@")[2])
            if not place and (hunk := re.search(r" \+(\d+)(?:,(\d+))? @@", line)):
                start = int(hunk[1])
                lines[path].append(f"{start}:{start + max(1, int(hunk[2] or 1)) - 1}")
            mark = at.setdefault(place, hashlib.blake2b(digest_size=6))
    return {
        path: {name: one.hexdigest() + ("," + ",".join(lines[path]) if not name and lines[path] else "") for name, one in at.items() if name or len(at) == 1}
        or {"": ""}
        for path, at in found.items()
    }


def ranges(places: Mapping[str, Any]) -> list[tuple[int, int]]:
    if "" not in places:
        return []
    return [(int(a), int(b)) for a, b in re.findall(r",(\d+):(\d+)", str(places[""][1]))]


def attributes(folder: Path) -> str:
    at = folder / "languages"
    said = "".join(f"*.{end} diff={how}\n" for end, how in _DRIVERS.items() if how)
    if not at.is_file() or at.read_text() != said:
        from harness_core import files

        files.atomic_write(at, said.encode())
    return f"core.attributesFile={at}"


_PATCH: Final = (
    *("-U0", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv"),
    *("--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules"),
)
_LARGE: Final = ("-c", "core.bigFileThreshold=2m")


def sign(path: Path, now: int) -> tuple[int, ...] | None:
    try:
        at = path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return ()
    if at.st_ctime_ns > now - YOUNG_NS:
        return None
    return at.st_ino, at.st_size, at.st_mtime_ns, at.st_ctime_ns


def _open(
    checkout: Path,
    languages: str,
    store: Path,
    known: Diffs,
    head: str,
    rows: Mapping[str, str],
) -> Places:
    now = time.time_ns()
    rules = checkout / ".gitattributes", store / "info/attributes", store / "config"
    about = [head, languages, *(sign(at, now) for at in rules)]
    last, said = known.pop(checkout, ([], {}))
    said = said if last == about and None not in about else {}
    signs = {path: (kind, sign(checkout / path, now)) for path, kind in rows.items()}
    at = {path: said[path][1] for path, one in signs.items() if path in said and said[path][0] == one}
    if lacks := [path for path in rows if path not in at]:
        diff = "-c", languages, "diff", "HEAD", *_PATCH, "--"
        named = lacks if len(lacks) <= FEW else []
        new = _hunks(ask(checkout, "--literal-pathspecs", *_LARGE, *diff, *named))
        at |= {path: new.get(path, {}) for path in lacks}
    old = {path: (one, at[path]) for path, one in signs.items() if one[1] is not None}
    known[checkout] = about, old
    return at


_BEFORE: Final = {"1": 8, "u": 10, "?": 1}


def loose(checkout: Path, languages: str, store: Path, known: Diffs) -> dict[str, tuple[float, dict[str, str]]]:
    from harness_core import parity

    raw = ask(
        checkout,
        *("status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z", "-uall"),
        *("--no-renames", "--ignore-submodules=all"),
    )
    head, rows = "", dict[str, str]()
    for row in raw.split("\0"):
        if row.startswith("# branch.oid "):
            head = row
        elif words := _BEFORE.get(row[:1]):
            *_, path = row.split(" ", words)
            rows[path] = row[:4]
    if not rows:
        return {}
    if head.endswith(" (initial)") and parity.stands_on_damaged(checkout):
        raise HarnessError("branch_unreadable")
    at: Places = {}
    if tracked := {path: kind for path, kind in rows.items() if kind[0] != "?"}:
        if any(path.endswith(".gitattributes") for path in rows):
            known = {}
        with suppress(HarnessError):
            at = _open(checkout, languages, store, known, head, tracked)
    new = [path for path, kind in rows.items() if kind[0] == "?"]
    if len(new) > MANY:
        for path in new:
            del rows[path]
        rows |= {path.partition("/")[0]: "?" for path in new}
    found: dict[str, tuple[float, dict[str, str]]] = {}
    for path in rows:
        when = _changed(checkout / path)
        found[path] = when, at.get(path) or {"": str(when)}
    return found


def dated(when: float, places: Mapping[str, str], before: Mapping[str, Any]) -> Dated:
    return {name: [min(when, last[0]), mark] if (last := before.get(name)) and last[1] == mark else [when, mark] for name, mark in places.items()}


def _changed(path: Path) -> float:
    for one in (path, *path.parents):
        with suppress(OSError):
            return one.lstat().st_mtime
    return 0.0


def _read(repo: Path, *asked: str, data: bytes) -> dict[str, Commit]:
    raw = ask(
        repo,
        *("log", "--stdin", "--no-show-signature", *asked),
        "--format=%H%x00%P%x00%an%x00%at%x00%s",
        data=data,
    )
    found: dict[str, Commit] = {}
    for line in raw.splitlines():
        if line.count("\0") >= 4:
            oid, parents, author, when, subject = line.split("\0", 4)
            found[oid] = Commit(key_of(author, when, subject), parents.split())
    return found


def commits(
    repo: Path,
    tips: Collection[str],
    published: Collection[str],
    before: Collection[str] = (),
    known: Mapping[str, Commit] | None = None,
) -> dict[str, Commit]:
    from harness_core import parity

    if not tips:
        return {}
    known = known or {}
    without = ["^" + tip for tip in (*published, *before)]
    new: dict[str, Commit] = {}
    if not {*tips} <= {*known, *before}:
        new = _read(repo, "--topo-order", data=lines([*sorted(tips), *without]))
        new = {oid: commit for oid, commit in new.items() if oid not in known}
        above = {oid: commit.parents for oid, commit in new.items()}
        for oid in parity.overlooked(repo, above, published):
            del new[oid]
    if not before:
        return new
    both, has, todo = {**new, **known}, set[str](), [*tips]
    while todo:
        if (oid := todo.pop()) in both and oid not in has:
            has.add(oid)
            todo += both[oid].parents
    return {oid: commit for oid, commit in both.items() if oid in has}


def left(repo: Path, oids: Collection[str]) -> dict[str, Commit]:
    found = here(repo, oids)
    return _read(repo, "--no-walk=unsorted", data=lines(found)) if found else {}


def copies(repo: Path, published: Collection[str], now: float) -> dict[str, str]:
    if not published:
        return {}
    raw = ask(
        repo,
        *("log", "--stdin", "--no-merges", "--no-show-signature"),
        f"--since-as-filter=@{int(now - COPIES_S)}",
        "--format=%H%x00%an%x00%at%x00%s",
        data=lines(sorted(published)),
    )
    rows = (line.split("\0", 3) for line in raw.splitlines() if line.count("\0") >= 3)
    return {key_of(*row): oid for oid, *row in rows}


class Log(NamedTuple):
    made: dict[str, int]
    came: dict[str, int]


def read_log(log: Iterable[tuple[str, str, int, str]]) -> Log:
    from harness_core import parity

    found = Log({}, {})
    for _, oid, when, why in log:
        found.came[oid] = min(found.came.get(oid, when), when)
        if parity.makes(why) and not parity.copies(why):
            found.made[oid] = min(found.made.get(oid, when), when)
    return found


def made_here(repo: Path, branch: str, tip: str) -> bool:
    from harness_core import parity

    head = parity.ref_moves(repo, "HEAD")
    made = read_log(head).made
    if tip in made:
        return True
    ref = f"refs/heads/{branch}"
    finish = f" (finish): returning to {ref}"
    if not head or not head[-1][3].endswith(finish):
        return False
    moves = parity.ref_moves(repo, ref)
    revisions = [tip]
    replays: list[tuple[str, list[tuple[str, str]]]] = []
    while tip not in made:
        if not head or not moves:
            return False
        before, after, _, why = head.pop()
        action = why.removesuffix(finish)
        if action == why or before != tip or after != tip:
            return False
        picked: list[tuple[str, str]] = []
        while head and parity.copies(head[-1][3]):
            parent, oid, _, why = head.pop()
            if oid != before or not why.startswith(f"{action} ("):
                return False
            picked.append((oid, parent))
            before = parent
        if not head or not picked:
            return False
        old, onto, _, start = head.pop()
        source, end, _, why = moves.pop()
        if not start.startswith(f"{action} (start): checkout ") or before != onto:
            return False
        if (source, end, why) != (old, tip, f"{action} (finish): {ref} onto {onto}"):
            return False
        revisions.extend((old, "^" + onto))
        replays.append((old, picked))
        tip = old
    limit = 2 * sum(len(picked) for _, picked in replays)
    known = _read(repo, "--first-parent", f"--max-count={limit + 1}", data=lines(revisions))
    if len(known) > limit:
        return False
    return all(_same_picks(known, old, picked) for old, picked in replays)


def _same_picks(known: Mapping[str, Commit], old: str, picked: Sequence[tuple[str, str]]) -> bool:
    seen: set[str] = set()
    for oid, parent in picked:
        original = known.get(old)
        if not original or len(original.parents) != 1 or original.key in seen or known.get(oid) != Commit(original.key, [parent]):
            return False
        seen.add(original.key)
        old = original.parents[0]
    return old not in known


def together(one: Log, other: Log) -> Log:

    def first(a: dict[str, int], b: dict[str, int]) -> dict[str, int]:
        return {**a, **b, **{oid: min(a[oid], b[oid]) for oid in a.keys() & b.keys()}}

    return Log(first(one.made, other.made), first(one.came, other.came))


class Mine(NamedTuple):
    first: float
    oid: str
    since: float


def _holders(found: Mapping[str, Commit], checkouts: Sequence[Checkout]) -> dict[str, int]:
    has: dict[str, int] = defaultdict(int)
    for bit, checkout in enumerate(checkouts):
        if checkout.head in found:
            has[checkout.head] |= 1 << bit
    for oid, commit in found.items():
        if mine := has.get(oid, 0):
            for parent in commit.parents:
                has[parent] |= mine
    return has


def own(
    found: Mapping[str, Commit],
    published: Collection[str],
    checkouts: Sequence[Checkout],
    logs: Mapping[str, Log],
    old: Mapping[str, Commit],
) -> list[dict[str, Mine]]:
    bit = {checkout.folder: n for n, checkout in enumerate(checkouts)}
    first: dict[str, tuple[int, str]] = {}
    for where, log in logs.items():
        for oid, when in log.made.items():
            commit = found.get(oid) or old.get(oid)
            if commit and len(commit.parents) < 2 and commit.key not in published:
                first[commit.key] = min(first.get(commit.key, (when, where)), (when, where))
    has = _holders(found, checkouts)
    result: list[dict[str, Mine]] = [{} for _ in checkouts]
    for oid, commit in found.items():
        when, where = first.get(commit.key, (0, ""))
        if where in bit and has.get(oid, 0) >> bit[where] & 1:
            mine = Mine(when, oid, logs[where].came.get(oid, when))
            its = result[bit[where]]
            last = its.get(commit.key)
            if last is None or mine.since > last.since:
                its[commit.key] = mine
    return result


def facts(repo: Path, wanted: Collection[str], languages: str) -> dict[str, Places]:
    if not wanted:
        return {}
    asked = ("--stdin", "--no-walk=unsorted", "--no-show-signature", "--format=%x00%H")
    raw = ask(
        repo,
        *_LARGE,
        "-c",
        languages,
        "log",
        *asked,
        "-p",
        *_PATCH,
        data=lines(sorted(wanted)),
    )
    parts = (part.partition("\n") for part in ("\n" + raw).split("\n\0")[1:])
    return {oid: _hunks(patch) for oid, _, patch in parts}


def here(repo: Path, tips: Collection[str]) -> list[str]:
    if not tips:
        return []
    raw = ask(
        repo,
        "cat-file",
        "--batch-check=%(objectname) %(objecttype)",
        data=lines(sorted(tips)),
    )
    return [row.split()[0] for row in raw.splitlines() if row.endswith(" commit")]


def checkouts(folder: Path, *, exclude: Callable[[Path], bool] | None = None) -> list[tuple[Path, Path]]:
    from harness_core import parity, radar

    if not (radar.is_there(folder) and folder.is_dir()):
        return []
    around = (at for at in (folder, *folder.parents) if os.path.lexists(at / ".git"))
    top = next(around, folder)
    repos = parity.members(top, exclude=exclude)
    found, _ = parity.apart(repos, lambda repo: parity.store(repo).resolve())
    return [(repo, found.get(repo, repo / ".git")) for repo in repos]


def linked(folder: Path) -> list[str]:
    if not folder.is_dir():
        return []
    with os.scandir(folder) as inside:
        links = [one.path for one in inside if one.is_symlink()]
    return sorted({os.path.realpath(at) for at in links if os.path.lexists(f"{at}/.git")})


def around(folder: Path) -> list[tuple[Path, Path]]:
    links = [one for at in linked(folder) for one in checkouts(Path(at))]
    return [*dict.fromkeys([*checkouts(folder), *links])]


def lines_of(repo: Path) -> list[str]:
    names = {"origin/main", "origin/master", "origin/qa"}
    with suppress(HarnessError, OSError):
        from harness_core import migration_map

        its = migration_map.settings_of(repo)
        names |= {its[key] for key in ("live", "qa") if its[key]}
    return [f"refs/remotes/{name}" for name in sorted(names)] + _servers_own(repo, names)


def _servers_own(repo: Path, names: Iterable[str]) -> list[str]:
    from harness_core import parity

    known = [f"{parity.REMOTE}{name}" for name in names]
    raw = ask(repo, "for-each-ref", "--format=%(refname) %(symref)", parity.SERVERS_OWN, *known)
    rows = dict(row.split(" ", 1) for row in raw.splitlines())
    own = rows.pop(parity.SERVERS_OWN, "")
    return [own] if own and not rows else []


def published(repo: Path, wanted: Sequence[str], told: Collection[str]) -> tuple[list[str], list[str]]:
    from harness_core import damaged_names, parity

    warned: list[str] = []
    raw = ask(
        repo,
        "for-each-ref",
        "--format=%(objectname) %(refname)",
        *wanted,
        "refs/remotes/*/main",
        "refs/remotes/*/master",
        "refs/heads/main",
        "refs/heads/master",
        warned=warned,
    )
    refs = damaged_names.standing(
        {name: oid for oid, name in (row.split(" ", 1) for row in raw.splitlines())},
        warned,
    )
    served = any(name.startswith("refs/remotes/") for name in refs)
    lines_ = re.compile(r"refs/(remotes/[^/]+|heads)/(main|master)")
    left = [ref for ref in damaged_names.ways(repo, warned, refs, decides=not served) if ref in wanted or ref == damaged_names.REST or lines_.fullmatch(ref)]
    if last := {ref: parity.stood(repo, ref) if ref else "" for ref in left}:
        there = here(repo, {*last.values()} - {""})
        refs |= {ref: oid for ref, oid in last.items() if oid in there}
    mine = [oid for name, oid in refs.items() if name.startswith("refs/remotes/")]
    both = {*mine, *here(repo, told)}
    lost = last.keys() - refs.keys()
    if any(not name.startswith("refs/heads/") for name in lost) or lost and not both:
        raise HarnessError("line_unreadable")
    return sorted(both or set(refs.values())), sorted({*mine})


_PUT: Final = re.compile(
    r"(?:rebase|pull)\b.*\(finish\): .* onto (?P<onto>[0-9a-f]{40,64})$"
    r"|(?:rebase|pull)\b.*\(start\): |reset: moving to |branch: (?:Created from|Reset to) |checkout: moving from "
)


def _under(graph: Mapping[str, Commit], tip: str, seen: set[str]) -> set[str]:
    todo = [tip]
    while todo:
        if (at := todo.pop()) not in seen:
            seen.add(at)
            todo += graph[at].parents if at in graph else ()
    return seen


def put_on(moves: Sequence[tuple[str, str, int, str]], graph: Mapping[str, Commit]) -> str | None:
    found: str | None = None
    had, last = set[str](), "0"
    for before, after, _, why in moves:
        begins = set(before) == {"0"}
        if before != last and not (begins and last == "0"):
            return None
        if begins and why.startswith("commit (initial): "):
            found = ""
        elif (put := _PUT.match(why)) and (to := put["onto"] or after) not in had:
            found = to
        elif found and found in graph and not why.startswith("commit: "):
            if found not in _under(graph, after, set()):
                to = put and (put["onto"] or after)
                found = to if to in _under(graph, found, set()) else None
        _under(graph, after, had)
        last = after
    return found


class Since(NamedTuple):
    commit: str
    published: bool
    below: int


def since(repo: Path, branch: str, tip: str) -> Since | None:
    from harness_core import parity

    lines_, _ = published(repo, lines_of(repo), ())
    moves = parity.ref_moves(repo, f"refs/heads/{branch}" if branch else "HEAD")
    states = {oid for before, after, _, _ in moves for oid in (before, after)}
    states = {tip, *(oid for oid in states if set(oid) != {"0"})}
    there = here(repo, states)
    graph = commits(repo, there, lines_)
    whole = len(there) == len(states) and moves and moves[-1][1] == tip
    start = put_on(moves, graph) if whole else None

    def lowest(at: str) -> str:
        raw = parity.read(repo, "merge-base", at, *lines_, missing=True).decode()
        return raw.split()[0] if raw.split() else ""

    newest = lowest(tip) if lines_ else None
    own_ = {after for _, after, _, why in moves if parity.makes(why)}
    mine = _under(graph, tip, set()) & graph.keys()
    if start == "" and newest is None:
        return Since("", False, 0)
    if start in mine - own_ and (newest is None or lowest(start) == newest):
        below = _under(graph, start, set()) & graph.keys() if lines_ else ()
        return Since(start, False, len(below))
    return None if newest is None else Since(newest, True, 0)


def _reported_lines(repo: Path, tip: str) -> tuple[str, set[str]] | None:
    from harness_core import migration_view, neighbours, neighbours_identity, neighbours_list, neighbours_place, parity, paths
    from harness_core.leak.repository import OID

    git = parity.store(repo).resolve()
    now = time.time()
    with neighbours.opened(paths.resolve().state) as db:
        if not db:
            return None
        db.execute("BEGIN")
        known = migration_view.kept(db, "here", "offer", "refused")
        local = known["here"]["id"]
        offer = known["offer"]
        scope = neighbours_list.received_offer(offer["said"], 0)
        root = offer["ids"][str(git)]
        proof = offer["proofs"][str(git)]
        if not local or local != threads.machine() or not neighbours_identity.current(git, proof, root):
            return None
        projects = [p for p in scope["projects"] if root in p["repos"]]
        if len(projects) != 1:
            return None
        project = projects[0]
        name = project["base"].removeprefix("origin/")
        members = offer["members"][project["id"]]["checkouts"]
        if name not in ("main", "master") or project["repos"].count(root) != 1 or not any(one["git"] == str(git) for one in members.values()):
            return None
        fresh = neighbours_place.FRESH_S
        query = """SELECT l.id FROM lines l JOIN machines m USING (id) JOIN kept k ON k.name = 'offer'
                   WHERE l.problem = '' AND ?1 - l.tried BETWEEN 0 AND ?2 AND ?1 - m.heard BETWEEN 0 AND ?2 AND ?1 - k.at BETWEEN 0 AND ?2"""
        connected = {row[0] for row in db.execute(query, (now, fresh))}.intersection(scope["links"]) - {local}
        reports = neighbours_list.parts(db, neighbours_list.THREADS) if connected else ()
    if not reports or identity(repo, tip) != root:
        return None
    told: set[str] = set()
    for machine, _, _, shift, said in reports:
        if machine not in connected or not (tips := said["lines"].get(root)):
            continue
        peer = neighbours_place.project_of(said["offer"], project["repos"])
        if not peer or peer["repos"] != project["repos"] or peer["base"].removeprefix("origin/") != name:
            continue
        refused = known.get("refused", {}).get(machine, {})
        if said["trouble"] or neighbours_list.THREADS in refused or not 0 <= now - (said["made"] + shift) <= fresh:
            return None
        if len(said["unread"]) != len(said["whose"]) or not {"", root}.isdisjoint(said["whose"]) or not {"lines", "offer"}.isdisjoint(said["since"]):
            return None
        told.update(tips)
    if not told or not all(len(oid) == len(root) and OID.fullmatch(oid) for oid in told) or set(here(repo, told)) != told:
        return None
    main = parity.read(repo, "rev-parse", "--verify", f"refs/heads/{name}^{{commit}}").decode().strip()
    return (main, told) if main == proof["tip"] else None


def _confirmed_base(repo: Path, tip: str, lines_: Sequence[str], start: str, graph: Mapping[str, Commit], keys: set[str]) -> tuple[str, set[str]] | None:
    from harness_core import neighbours, parity

    try:
        if parity.history_cut(repo) or not (report := _reported_lines(repo, tip)):
            return None
        main, told = report
        heads = parity.read(repo, "merge-base", "--independent", *sorted(told.union(lines_))).decode().split()
        if len(heads) != 1 or heads[0] not in told:
            return None
        bases = parity.read(repo, "merge-base", "--all", tip, heads[0], missing=True).decode().split()
        if len(bases) != 1 or bases[0] not in graph:
            return None
        base = bases[0]
        if parity.read(repo, "merge-base", "--all", base, main, missing=True).decode().split() != [base]:
            return None
        while start in graph and start != base:
            start = next(iter(graph[start].parents), "")
        covered = _under(graph, base, set()) & graph.keys()
        if start == base and all(graph[oid].key not in keys for oid in covered):
            return base, covered
    except (*neighbours.broken(), LookupError, TypeError, AttributeError):
        return None
    return None


def began(repo: Path, branch: str, tip: str) -> tuple[str, set[str], int]:
    from harness_core import parity

    lines_, remotes = published(repo, lines_of(repo), ())
    open_ = commits(repo, [tip], lines_)
    if not open_:
        return "", set(), 0
    logs = [read_log(parity.ref_moves(repo, "HEAD"))]
    if branch:
        logs.append(read_log(parity.ref_moves(repo, f"refs/heads/{branch}")))
    made = {oid for log in logs for oid in log.made}
    gone = left(repo, made - open_.keys())
    keys = {(open_.get(oid) or gone[oid]).key for oid in made if oid in open_ or oid in gone}
    base, at = "", tip
    while commit := open_.get(at):
        parent = commit.parents[0] if commit.parents else ""
        if len(commit.parents) < 2 and commit.key in keys:
            base = parent
        at = parent
    published_parents = {parent for one in open_.values() for parent in one.parents if parent not in open_}
    revisions = set(open_)
    if remotes and base in open_ and len(published_parents) > 1 and (confirmed := _confirmed_base(repo, tip, lines_, base, open_, keys)):
        base, covered = confirmed
        revisions.difference_update(covered)
    elif base not in open_ or len(published_parents) > 1:
        raw = parity.read(repo, "merge-base", tip, *lines_, missing=True).decode() if lines_ else ""
        base = raw.split()[0] if raw.split() else ""
    alone = f"refs/remotes/origin/{branch}" not in lines_of(repo)
    first = [when for log in logs for oid, when in log.made.items() if (one := open_.get(oid) or gone.get(oid)) and one.key == open_[tip].key]
    return base, revisions, min(first, default=0) if alone else 0


def unread(repo: Path, base: str, tip: str, read: Collection[tuple[str, str]]) -> dict[str, list[str] | None]:
    if not read:
        return {}
    there = {*here(repo, {oid for one in read for oid in one})}
    mine = commits(repo, [tip], [base])
    found: dict[str, list[str] | None] = {}
    for start, end in read:
        if not {start, end} <= there:
            found[end] = None
            continue
        had = {one.key for one in commits(repo, [end], [start]).values()}
        found[end] = [oid for oid, one in reversed(mine.items()) if one.key not in had]
    return found


def identity(repo: Path, commit: str = "HEAD") -> str:
    from harness_core import parity

    try:
        raw = ask(repo, "rev-list", "--max-parents=0", "--first-parent", commit)
    except HarnessError:
        if (parity.store(repo) / "logs").exists() or ask(repo, "for-each-ref"):
            raise
        return ""
    return raw.split()[0]
