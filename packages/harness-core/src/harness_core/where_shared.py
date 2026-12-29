"""One picture of a program across checkouts and machines, through the place that already keeps their commits.

A program is its code repositories, a version their main lines. The first whole publication for that version stays.
A short reservation avoids asking a model twice on a cold start. No connection stays open while a picture is made.
A machine that can't get through makes its own and offers it next time, even if no commit has moved.
"""

import json
import logging
import signal
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import (
    calm_git,
    files,
    machines,
    needs,
    neighbours,
    neighbours_list,
    own_changes,
    parity,
    paths,
    shared,
    shared_get,
    where,
    where_map,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID
from harness_core.neighbours_list import digest
from harness_core.processes import finish_group
from harness_core.shared import No, Row

VERSION: Final = 1
KEPT: Final = 2
TRY_S: Final = 60
NAMES_S: Final = 600
MAKING_S: Final = where.LIMIT_S + 120
ERRORS: Final = (
    HarnessError,
    OSError,
    ValueError,
    TypeError,
    LookupError,
    sqlite3.Error,
    zlib.error,
)


class Program(NamedTuple):
    """Each repository by its first commit, with the exact commit to read. Prefixes in a shared picture belong to its maker."""

    repos: dict[str, tuple[Path, Path, str]]
    prefixes: dict[str, str]

    @property
    def tips(self) -> dict[str, str]:
        return {first: end for first, (_, _, end) in self.repos.items()}

    def ordered(self, prefixes: Mapping[str, str]) -> list[tuple[Path, Path, str]]:
        return [self.repos[first] for first in prefixes]

    def matches(self, row: Row) -> bool:
        return _tips(row) == self.tips

    def follows(self, row: Row) -> bool:
        """Don't go backwards from a later picture, or sideways from a different branch."""
        with suppress(HarnessError):
            for first, (repo, _, tip) in self.repos.items():
                before = row["commits"][row["prefixes"][first]]
                if (
                    before != tip
                    and calm_git.look(repo, "merge-base", before, tip).decode().strip()
                    != before
                ):
                    return False
            return True
        return False

    def may_replace(self, row: Row) -> bool:
        """Keep the starting point only when Git can show this machine is behind."""
        for first, (repo, _, tip) in self.repos.items():
            before = row["commits"][row["prefixes"][first]]
            if before == tip:
                continue
            try:
                base = calm_git.look(repo, "merge-base", before, tip, missing=True)
            except HarnessError as exc:
                logging.getLogger(__name__).warning(
                    "Git could not compare picture commits (%s)", exc.code
                )
                continue
            if base.strip() == tip.encode():
                return False
        return True


def program(root: Path) -> Program:
    """Remember which repositories have code. Looking up a known picture must not read every tree again."""
    around = where.repositories(root)
    return pinned(around, where.lines(around))


def pinned(
    around: Sequence[tuple[Path, Path]],
    lines: dict[Path, str],
    counts: Sequence[where.Program] = (),
) -> Program:
    """Use the same main lines throughout a background pass, even when a fetch finishes between steps."""
    config = paths.resolve()
    folder = config.ensure_state_dir(config.state / "where" / "ours")
    at = folder / f"{digest([str(git) for _, git in around])}.roots.json"
    saved = cast(Row, files.read_state(at))
    starts: dict[str, str]
    mark = digest([_version("parts"), [lines.get(repo) for repo, _ in around]])
    if saved.get("of") == mark:
        starts = saved["starts"]
    else:
        selected = [(repo, git) for repo, git in around if repo in lines]
        if len(selected) > 1:
            counts = counts or where.readable(selected, line=True, tips=lines)
            selected = [
                pair for pair, of in zip(selected, counts, strict=True) if of.read
            ]
        starts = {}
        for repo, git in selected:
            with where.asks_git(repo):
                starts[str(git)] = own_changes.identity(repo, lines[repo])
        files.atomic_write(at, json.dumps({"of": mark, "starts": starts}).encode())
    repos: dict[str, tuple[Path, Path, str]] = {}
    for repo, git in around:
        if not (first := starts.get(str(git))):
            continue
        if first in repos and repos[first][2] != lines[repo]:
            raise where.NoAnswer(
                "where_not_made", why="two versions of one repository in this folder"
            )
        repos[first] = repo, git, lines[repo]
    if not repos:
        raise where.NoAnswer("where_no_code", others="")
    return Program(
        repos,
        {
            first: f"{repo.name}/" if len(repos) > 1 else ""
            for first, (repo, _, _) in repos.items()
        },
    )


def _original(kind: str) -> list[int]:
    """The first shared release used its format numbers in the program's storage address."""
    return [1, 2, 1, 4, 2 if kind == "ways" else 0]


def _group(tips: Mapping[str, str], kind: str) -> str:
    return digest([sorted(tips), kind, _original(kind)])


def _version(kind: str) -> list[int]:
    from harness_core import ways_found, where_picture

    return [
        VERSION,
        where_map.FORM,
        where_picture.FORM,
        where_picture.RULE,
        ways_found.FORM if kind == "ways" else 0,
    ]


def forms() -> dict[str, list[int]]:
    return {"map": _version("parts"), "ways": _version("ways")}


def _tips(row: Row) -> dict[str, str]:
    return {first: row["commits"][prefix] for first, prefix in row["prefixes"].items()}


def _valid(
    row: Row, kind: str, tips: dict[str, str], *, exact: bool, seed: bool = False
) -> bool:
    """Check the version, repository identities, paths and the references a reader follows before accepting a copy."""
    version = _version(kind)
    try:
        ends = _tips(row)
        if (
            ends.keys() != tips.keys()
            or (exact and ends != tips)
            or any(not OID.fullmatch(end) for end in ends.values())
        ):
            return False
        if (
            len(row["commits"]) != len(tips)
            or set(row["prefixes"].values()) != row["commits"].keys()
        ):
            return False
        if not all(
            isinstance(row[key], typ)
            for key, typ in (
                ("project", str),
                ("made", int),
                ("named", dict),
                ("links", list),
            )
        ):
            return False
        if kind == "parts":
            same = (row["form"], row["rule"]) == (version[2], version[3])
            if not row["parts"] or not (same or seed):
                return False
            ids = {p["id"] for p in row["parts"]}
            return (
                len(ids) == len(row["parts"])
                and all(
                    isinstance(row[k], int) for k in ("files", "lines", "alone", "next")
                )
                and all(
                    isinstance(p["id"], int)
                    and p["id"] < row["next"]
                    and isinstance(p["lines"], int)
                    and isinstance(p["does"], str)
                    and all(
                        isinstance(group["name"], str)
                        and group["main_files"]
                        and all(
                            isinstance(group[k], list)
                            and all(isinstance(f, str) for f in group[k])
                            for k in ("files", "named", "main_files")
                        )
                        for group in (p, *p.get("within", []))
                    )
                    for p in row["parts"]
                )
            )
        if (row["map"], row["form"]) != (version[1], version[4]) and not seed:
            return False
        steps = {s["id"] for s in row["steps"]}
        ways = {w["id"]: len(w["steps"]) for w in row["ways"]}
        fields = set(
            "name at key label told kind part reads changes outside uses".split()
        )
        return (
            isinstance(row["all"], int)
            and isinstance(row["beside"], list)
            and len(steps) == len(row["steps"])
            and len(ways) == len(row["ways"])
            and all(
                fields <= s.keys()
                and all(isinstance(s[k], str) for k in ("key", "name", "at", "id"))
                for s in row["steps"]
            )
            and all(
                {"id", "name", "says", "keys", "pool", "told"} <= w.keys()
                and all(isinstance(w[k], str) for k in ("id", "name", "says"))
                and all(
                    isinstance(w[k], list) and all(isinstance(v, str) for v in w[k])
                    for k in ("keys", "pool")
                )
                for w in (*row["ways"], *row["none"])
            )
            and all(set(w["steps"]) <= steps for w in row["ways"])
            and all(
                1 <= n <= ways[key]
                for places in row["lies"].values()
                for key, n in places
            )
        )
    except AttributeError, KeyError, TypeError, ValueError:
        return False


def unfinished(row: Row) -> bool:
    return bool(row.get("busy") or row.get("named", {}).get("why_not"))


def retry_after(row: Row) -> int:
    if row.get("busy"):
        return TRY_S
    return NAMES_S if unfinished(row) or row.get("tried") else 0


def _content(row: Row) -> Row:
    """An offline copy carries its retry time only at home."""
    return {
        k: v
        for k, v in row.items()
        if k not in ("shared", "tried", "why", "busy", "local", "asked", "draft")
    }


def _pack(row: Row) -> bytes:
    """The repositories keep their order. It is also the order of the commits as they are printed."""
    return zlib.compress(json.dumps(row, separators=(",", ":")).encode())


def _unpack(data: bytes) -> Row:
    row = neighbours_list.unpacked(data)
    if not isinstance(row, dict):
        raise No("not a picture")
    return cast(Row, row)


def _allowed(config: paths.HarnessPaths, who: str, asked: Row) -> Program:
    """Both ends must already have the whole program. No names, sentences or files go before the answer to this question."""
    tips = asked["tips"]
    if not isinstance(tips, dict) or not 0 < len(cast(Row, tips)) <= needs.ONE_PROJECT:
        raise No("no program")
    ends = cast(dict[str, str], tips)
    if any(not OID.fullmatch(oid) for oid in (*ends, *ends.values())):
        raise No("unknown commit")
    place = shared.place(config)
    if place and not place.here:
        raise No("this machine does not keep the pictures")
    if not isinstance(asked["allowed"], list) or not all(
        isinstance(item, str) for item in cast(list[object], asked["allowed"])
    ):
        raise No("unknown recipients")
    here = shared.index(config, set(ends))
    for first in ends:
        if not here.get(first) or not all(
            machines.may_have(config, who, repo) for repo in here[first]
        ):
            raise No("this program isn't shared here")
    return Program(
        {
            first: (here[first][0], parity.store(here[first][0]), tip)
            for first, tip in ends.items()
        },
        {},
    )


def _answer(
    config: paths.HarnessPaths,
    who: str,
    asked: Row,
    incoming: Row | None,
    here: Program,
) -> tuple[str, Row]:
    """Decide in one short transaction. Only the place's clock counts. Lost replies are safe to ask for again."""
    tips, kind = asked["tips"], asked["kind"]
    group = _group(tips, kind)
    folder = config.ensure_state_dir(config.state / "where" / "given" / group)
    if kind == "sentences":
        from harness_core import where_says

        if incoming is None:
            return "send", {}
        return "sentences", where_says.exchange(folder, who, asked["allowed"], incoming)
    key = digest(tips if asked["v"] == _original(kind) else [tips, asked["v"]])
    at = folder / key

    def read(name: str) -> Row:
        if not (raw := files.read_bytes(folder / name)):
            return {}
        try:
            data = _unpack(raw)
            row: Row = data["row"]
            if not _valid(row, kind, tips, exact=name == key, seed=name != key):
                raise No("incomplete picture")
            allowed = who == data["by"] or who in data["allowed"]
        except ValueError, KeyError, TypeError, zlib.error:
            logging.getLogger(__name__).warning(
                "Skipping an unreadable shared picture in %s", folder
            )
            return {}
        if not allowed:
            raise No("its maker does not share this picture with this machine")
        return row if name == key else _seed(row)

    with files.exclusive_lock(folder / "lock", timeout_s=1):
        found = read(key)
        claim = folder / "making.json"
        draft = found if unfinished(found) else {}
        if draft and (not asked.get("waiting") or asked.get("draft") == digest(draft)):
            found = {}
        if (
            not found
            and incoming is None
            and asked["offer"]
            and not (draft and asked.get("draft") == "")
        ):
            return "send", {}
        latest = folder / "latest.json"
        recent = _local(latest)
        prior = draft or (
            read(recent["last"]) if not found and "last" in recent else {}
        )
        if incoming is not None and not found:
            if not _valid(incoming, kind, tips, exact=True):
                raise No("the picture does not match the question")
            if draft and unfinished(incoming) and incoming["named"].get("waiting", 0) >= draft["named"].get("waiting", 0):  # fmt: skip
                found = draft
            elif draft and asked.get("draft") != digest(draft):
                incoming = None
        if found or incoming is not None:
            if not found:
                assert incoming is not None
                data = {
                    "by": who,
                    "allowed": asked["allowed"],
                    "row": _content(incoming),
                }
                files.atomic_write(at, _pack(data))
            if draft:
                claims = cast(Row, files.read_state(claim))
                if claims.get(key, {}).get("by") == who:
                    del claims[key]
                    files.atomic_write(claim, json.dumps(claims).encode())
            held = recent.setdefault("held", {})
            before = held.get(who, [])
            if not before or before[0] != key:
                held[who] = [
                    key,
                    *(name for name in before[: KEPT - 1] if name != key),
                ]
                if "last" not in recent or (
                    not (found or draft) and (not prior or here.may_replace(prior))
                ):
                    recent["last"] = key
                files.atomic_write(latest, json.dumps(recent).encode())
                used = {name for some in held.values() for name in some}
                for name in set(before) - used - {recent["last"]}:
                    (folder / name).unlink(missing_ok=True)
            return ("found", found) if found else ("kept", {})
        now = time.time()
        making = {
            name: row
            for name, row in cast(Row, files.read_state(claim)).items()
            if 0 <= now - row["at"] < MAKING_S
        }
        if (
            key in making
            and making[key]["by"] != who
            and (not draft or making[key].get("naming"))
        ):
            return ("found", draft) if draft else ("busy", {})
        making[key] = {"by": who, "at": now, "naming": bool(draft)}
        files.atomic_write(claim, json.dumps(making).encode())
        return "make", prior


def _receive(fd: int, size: int) -> Row:
    if type(size) is not int or not 0 <= size <= shared.LARGEST:
        raise No("bad picture length")
    return _unpack(shared.exactly(fd, size)) if size else {}


def give(config: paths.HarnessPaths) -> int:
    """The other end of the existing commits connection. A release that does not know this form cannot publish."""
    signal.alarm(int(shared.ANSWER_S))
    try:
        asked = shared.hear(0)
        if asked.get("kind") not in ("parts", "ways", "sentences") or asked.get(
            "v"
        ) != _version(asked["kind"]):
            raise No("another version of the picture")
        who = shared.caller(config, asked)
        here = _allowed(config, who, asked)
        action, row = _answer(config, who, asked, None, here)
        if action == "send":
            shared.say(1, {"action": action})
            incoming = _receive(0, shared.hear(0)["size"])
            action, row = _answer(config, who, asked, incoming, here)
        raw = _pack(row) if row else b""
        shared.say(1, {"action": action, "size": len(raw)})
        files.write_all(1, raw)
    except ERRORS as exc:
        with suppress(BrokenPipeError):
            shared.say(
                1,
                shared.refusal(exc if isinstance(exc, No) else No(type(exc).__name__)),
            )
    return 0


def _visit(
    config: paths.HarnessPaths, place: shared.Place, question: Row, offer: Row
) -> tuple[str, Row]:
    with shared_get.line_to(place, "picture") as line:
        assert line.stdin and line.stdout
        source, sink = line.stdout.fileno(), line.stdin.fileno()
        late = threading.Timer(shared.ANSWER_S, finish_group, (line,))
        late.start()
        try:
            shared.say(sink, {**question, "who": shared.me(config)})
            said = shared.hear(source)
            if said.get("action") == "send" and offer:
                raw = _pack(offer)
                shared.say(sink, {"size": len(raw)})
                files.write_all(sink, raw)
                said = shared.hear(source)
            if no := shared.refused(place.name, said):
                raise no
            return said["action"], _receive(source, said["size"])
        finally:
            late.cancel()


def exchange(
    config: paths.HarnessPaths,
    place: shared.Place | None,
    here: Program,
    kind: str,
    offer: Row,
    *,
    draft: str = "",
) -> tuple[str, Row]:
    if any((git / "shallow").exists() for _, git, _ in here.repos.values()):
        raise No("only part of this history is here")
    shut = {
        name: machines.exclusions(config, setting)
        for name, setting in machines.load(config).items()
    }
    permitted = [
        name
        for name, roots in shut.items()
        if all(machines.permits(roots, git) for _, git, _ in here.repos.values())
    ]
    if place and not place.here and place.name not in permitted:
        raise No("this program may not go to the shared place")
    question: Row = {
        "v": _version(kind),
        "tips": here.tips,
        "kind": kind,
        "allowed": permitted,
        "offer": bool(offer),
        "waiting": unfinished(offer),
        "draft": draft,
    }
    if not place or place.here:
        return _answer(
            config,
            neighbours.name_here(config.state) or "here",
            question,
            offer or None,
            here,
        )
    try:
        action, row = _visit(config, place, question, offer)
    except shared.Again:
        action, row = _visit(config, place, question, offer)
    if kind == "sentences" and action == "sentences":
        return action, row
    if action == "found" or (action == "make" and row):
        if not _valid(
            row, kind, here.tips, exact=action == "found", seed=action == "make"
        ):
            raise No("incomplete picture")
    elif action not in ("make", "busy") and not (action == "kept" and offer):
        raise No("unknown answer")
    return action, row


def _seed(row: Row) -> Row:
    """Only group membership, numbers and names carry over. The maker must run the current rules."""
    return {**_content(row), "named": {}}


def _local(at: Path, reader: Callable[[Path], Row] | None = None) -> Row:
    try:
        row = reader(at) if reader else files.read_state(at)
        return cast(Row, row) if isinstance(row, dict) else {}
    except HarnessError as exc:
        if exc.code != "state_file_invalid":
            raise
        logging.getLogger(__name__).warning("Skipping an unreadable picture at %s", at)
        return {}


def keep(
    here: Program,
    kind: str,
    old: Path,
    make: Callable[[Row, bool], Row],
    wait_s: float,
    *,
    parts: Row | None = None,
    read_old: Callable[[Path], Row] | None = None,
) -> Row:
    """Ask once before making anything. The ordinary case, a known commit, never opens a connection."""
    config = paths.resolve()
    place = shared.place(config)
    sharing = place is not None or bool(machines.load(config))
    name = place.name if place else "here" if sharing else ""
    tips, version = here.tips, _version(kind)
    folder = config.ensure_state_dir(config.state / "where" / "ours")
    at = folder / f"{digest([sorted(tips), kind, version])}.json"
    original = folder / f"{_group(tips, kind)}.json"
    last = original.with_suffix(".last")

    def read() -> Row:
        row = _local(at)
        return row if row and _valid(row, kind, tips, exact=False) else {}

    def earlier() -> Row:
        was = _local(last) or _local(original)
        if _valid(was, kind, tips, exact=False, seed=True):
            return _seed(was)
        was = _local(old, read_old)
        if isinstance(was.get("commits"), dict) and was["commits"].keys() == set(
            here.prefixes.values()
        ):
            was["prefixes"] = here.prefixes
            if _valid(was, kind, tips, exact=False, seed=True):
                return _seed(was)
        return {}

    def current(row: Row) -> bool:
        return bool(
            row
            and here.matches(row)
            and (not parts or row["prefixes"] == here.prefixes)
        )

    def reusable(row: Row) -> bool:
        return current(row) and (
            not unfinished(row) or 0 <= time.time() - row.get("asked", 0) < NAMES_S
        )

    def ready(row: Row) -> bool:
        if not current(row):
            return False
        if row.get("shared") == name:
            return not unfinished(row) if sharing else reusable(row)
        return 0 <= time.time() - row.get("tried", 0) < TRY_S

    def save(row: Row) -> None:
        if asked and unfinished(row):
            row["asked"] = asked
        data = json.dumps(row, ensure_ascii=False).encode()
        if not row.get("busy"):
            with files.exclusive_lock(last.with_suffix(".last.lock"), timeout_s=wait_s):
                prior = earlier()
                if not prior or here.may_replace(prior):
                    files.atomic_write(last, data)
        files.atomic_write(at, data)

    previous = read()
    if ready(previous):
        return previous
    asked = previous.get("asked", 0) if current(previous) else 0
    offer = _content(previous) if reusable(previous) else {}
    draft = previous.get("draft", "") if offer else ""
    if not current(previous):
        prior = earlier()
        if prior and here.follows(prior):
            previous = prior
    action, why = "", ""
    if sharing and not (parts and parts.get("tried")):
        try:
            action, row = exchange(config, place, here, kind, offer, draft=draft)
            if action == "make" and row and here.follows(row):
                draft = digest(row) if unfinished(row) and here.matches(row) else ""
                previous = row
                offer = {}
            if action in ("found", "kept"):
                result = {**(row if action == "found" else offer), "shared": name}
                save(result)
                return result
        except ERRORS as exc:
            why = shared.plain(exc) if isinstance(exc, No) else type(exc).__name__
    busy = action == "busy" or bool(parts and parts.get("busy"))
    with files.exclusive_lock(at.with_suffix(".lock"), timeout_s=wait_s):
        latest = read()
        if ready(latest):
            return latest
        if reusable(latest):
            if unfinished(latest) and not why:
                return latest
            if action != "make":
                offer = latest
                draft = latest.get("draft", "")
        if not offer:
            before = previous if previous and here.follows(previous) else {}
            offer = make(before, busy)
            if not busy and unfinished(offer):
                asked = time.time()
            offer["prefixes"] = (
                here.prefixes if parts else before.get("prefixes", here.prefixes)
            )
        offer = _content(offer)
        if not sharing:
            offer["shared"] = ""
            save(offer)
            return offer
        pending = {
            **offer,
            "tried": time.time(),
            "busy": busy,
            "draft": draft,
            "why": why or "waiting for the shared picture",
        }
        save(pending)
    if action == "make":
        try:
            action, row = exchange(config, place, here, kind, offer, draft=draft)
            if action not in ("found", "kept"):
                raise No("the place did not take the picture")
            pending = {**(row if action == "found" else offer), "shared": name}
        except ERRORS as exc:
            pending["why"] = (
                shared.plain(exc) if isinstance(exc, No) else type(exc).__name__
            )
        save(pending)
    return pending
