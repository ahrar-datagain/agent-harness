"""Which version of the harness each machine and each account has, since when, and which of them stays behind.

`release.json` says what is installed, so nothing new is written down for that. Each machine says it to the others on the way of
`neighbours`. The one that keeps the commits of all also says when each version came onto its `main`. An account that doesn't take
part there leaves a note where all accounts of its machine can read it, and one that does passes it on. So nobody has a list."""

import json
import os
import pwd
import stat
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (  # fmt: skip
    calm_git,
    files,
    installation,
    migration_view,
    neighbours,
    paths,
    shared,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.late import Late, day, said
from harness_core.neighbours_list import which_versions

type Row = dict[str, Any]
BEHIND: Final = "late.behind."
SHORT: Final = 12
_LATE_S: Final = 1800
"""A version goes to one machine after the other, and that takes some minutes."""
_STOOD_S: Final = 300
"""An installation that fails puts the old one back within these. What had stood for longer was taken back by somebody."""
_LOOK_S: Final = 50 * 60
_MOST: Final = 60
_NOTES: Final = Path("/var/tmp")
_NOTE: Final = "agent-harness-version-"
_REFUSED: Final = "pair-updater/*.last.json"
ASK: Final = f"""import glob, json, os
home = os.path.expanduser("~/.local/")
read = lambda file: json.load(open(file))
for one in glob.glob(home + "share/agent-harness/runtime/*/release.json"):
    print(json.dumps([read(one), os.stat(one).st_mtime, [read(file) for file in glob.glob(home + "state/agent-harness/{_REFUSED}")]]))"""
"""For an account that nobody hears otherwise. It holds for every version that is there, also a very old one."""


class One(NamedTuple):
    key: str
    name: str
    has: str
    since: float
    why: str
    # When it was heard last, since when without a gap, and when somebody has put this version back there.
    heard: float
    awake: float
    back: float


def row(release: object, since: float, refused: Iterable[object]) -> Row:
    """What an installation says: its version, since when, and why the one after it was refused, in the words of whoever did
    that. Empty if its record names no version."""
    has = cast(Row, release).get("installed_revision") if isinstance(release, dict) else ""  # fmt: skip
    if not isinstance(has, str) or not installation.REVISION.fullmatch(has):
        return {}
    why = ""
    for one in refused:
        # An updater can also have written down there what it did on another machine.
        if isinstance(one, dict) and (about := cast(Row, one)).get("hold") and about.get("old") == has != about.get("rev"):  # fmt: skip
            why = threads.one_line(about.get("reason", ""), 120)
    return {"has": has[:SHORT], "since": since, "why": why}


def _here(config: paths.HarnessPaths) -> Row:
    found = installation.installed(config)
    if not found.prefix or not found.revision:
        return {}
    refused = list[object]()
    for file in config.state.glob(_REFUSED):
        # It belongs to an updater, which may just be writing.
        with suppress(OSError, ValueError):
            refused.append(json.loads(file.read_bytes()))
    since = (found.prefix / "release.json").stat().st_mtime
    return row({"installed_revision": found.revision}, since, refused)


def leave_note(config: paths.HarnessPaths) -> None:
    """For the other accounts of this machine. Of a home folder that is none of this account, such as one for a trial, nobody
    has to know."""
    if not os.path.samefile(config.home, pwd.getpwuid(os.getuid()).pw_dir):
        return
    if one := _here(config):
        text = json.dumps({**one, "id": threads.machine()}).encode()
        files.atomic_write(_NOTES / f"{_NOTE}{os.getuid()}", text, mode=0o644, durable=False)  # fmt: skip


def _notes() -> dict[str, Row]:
    """By the name of each other account here. Everybody can write in that folder, so only a file of the account itself counts."""
    found: dict[str, Row] = {}
    for file in _NOTES.glob(f"{_NOTE}*"):
        with suppress(OSError, ValueError, KeyError):
            with open(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as opened:  # fmt: skip
                about = os.fstat(opened.fileno())
                text = opened.read(2000)
            if stat.S_ISREG(about.st_mode) and about.st_uid != os.getuid() and file.name == f"{_NOTE}{about.st_uid}":  # fmt: skip
                found[pwd.getpwuid(about.st_uid).pw_name] = json.loads(text)
    return found


def seen(last: Row, one: Row, now: float) -> Row:
    """What is said of a version from one look to the next. One whose record is older than the last one's was put back."""
    if last.get("has") == one["has"]:
        return {**last, "why": one["why"]}
    back = one["since"] < last.get("since", 0) and now - last["seen"] > _STOOD_S
    return {**one, "seen": now, "back": now if back else 0.0}


def look(config: paths.HarnessPaths, last: Row, now: float) -> Row:
    """What this machine says: of each account here which version it has, and as the place for the commits of all which are out."""
    before = last.get("of", {})
    # While it is exchanged there is none for a moment.
    of = {"": seen(before.get("", {}), one, now)} if (one := _here(config)) else {"": before[""]} if "" in before else {}  # fmt: skip
    for name, note in _notes().items():
        with suppress(KeyError, TypeError, AttributeError):
            one = seen(before.get(name, {}), note, now) | {"id": note["id"]}
            # One in another form costs only itself.
            of |= which_versions({"of": {name: one}, "out": []}).get("of", {})
    # The place itself need not stand in its own settings.
    elsewhere = (place := shared.place(config)) and not place.here
    return {
        "of": of,
        "out": [] if elsewhere else _out(config, last, of.get("", {}), now),
    }


def _out(config: paths.HarnessPaths, last: Row, own: Row, now: float) -> list[list[Any]]:  # fmt: skip
    """The versions that came onto `main`, each with its time and whether it was taken back, the newest last."""
    kept = cast(Row, files.read_state(config.state / "checkout.json", default={}))
    if not (at := kept.get("path")):
        return []
    ask = "log", "-g", f"-n{_MOST}", "--date=unix", "--format=%H %gd", "refs/heads/main", "--"  # fmt: skip
    try:
        text = calm_git.look(Path(at), *ask)
    except HarnessError:
        # Without that branch nobody knows what is out. If it was there before, that still holds.
        return last.get("out", [])
    out: list[tuple[str, float]] = []
    for line in reversed(text.decode().splitlines()):
        one, _, when = line.partition(" ")
        names = [name for name, _ in out]
        if one[:SHORT] in names:
            # `main` went back to it.
            del out[names.index(one[:SHORT]) + 1 :]
        else:
            out.append((one[:SHORT], float(when.rpartition("{")[2].rstrip("}"))))
    gone = {name for name, _, is_ in last.get("out", ()) if is_} - {own.get("has")}
    order = {name: at for at, (name, _) in enumerate(out)}
    had = last.get("of", {}).get("", {}).get("has")
    if own and own["back"] == now and own["has"] in order and had in order:
        gone |= {name for name, _ in out[order[own["has"]] + 1 : order[had] + 1]}
    return [[name, at, name in gone] for name, at in out]


# ---- Who stays behind ---------------------------------------------------------------------------------------------------


def known(config: paths.HarnessPaths, now: float) -> tuple[list[One], list[list[Any]], str]:  # fmt: skip
    """Every account of which something is known here, the versions that are out, and the machine that says so."""
    here, all_, awake = threads.machine(), said(config), dict[str, float]()
    with neighbours.opened(config.state) as db:
        rows = db.execute("SELECT id, name, heard FROM machines ORDER BY name").fetchall() if db else []  # fmt: skip
        awake |= migration_view.kept(db, "awake").get("awake", {}) if db else {}
    found, out = list[One](), list[list[Any]]()
    keeps = shared.place(config)
    place = next((id_ for id_, name, _ in rows if keeps and name == keeps.name), here)
    ids = {id_ for id_, *_ in rows}
    for id_, name, heard in rows:
        its = all_.get(id_, {}).get("versions", {})
        when, since = (now if id_ == here else heard), awake.get(id_, 0.0)
        # One from before this says nothing of it at all.
        of = cast(dict[str, Row], its["of"] if its else {"": {}})
        for who, one in of.items():
            # Another account that takes part itself says it already.
            if not who or one["id"] not in ids:
                found.append(One(f"{id_}/{who}" if who else id_, f"{who} on {name}" if who else name, one.get("has", ""), one.get("since", 0.0), one.get("why", ""), when, since, one.get("back", 0.0)))  # fmt: skip
        if id_ == place:
            out = its.get("out", [])
    if not rows and (one := _here(config)):
        found.append(One(here, neighbours.name_here(config.state) or "here", one["has"], one["since"], one["why"], now, 0.0, 0.0))  # fmt: skip
    for name, one in helpers(config).items():
        if its := one.get("version"):
            found.append(One(f"helper.{name}", name, its["has"], its["since"], its["why"], one["heard"], one["awake"], its["back"]))  # fmt: skip
    return found, out, place


def helpers(config: paths.HarnessPaths) -> dict[str, Row]:
    """The servers that only do runs, as the hourly look has found them (`late`)."""
    kept = files.read_state(config.state / "helpers.json", default={})
    # Until 26 December 2026 only those stood there that were silent, each with a time.
    return {name: one if isinstance(one, dict) else {"silent": one} for name, one in cast(Row, kept).items()}  # fmt: skip


class Lack(NamedTuple):
    # Since when the first version is out that it lacks, and whether it had enough time for that.
    first: float
    behind: bool


def lacks(all_: Iterable[One], out: Iterable[list[Any]], place: str, now: float) -> dict[str, Lack]:  # fmt: skip
    """What each account lacks that is awake.

    A version counts once the place for the commits has it, or half of those that are awake: before that it is still on its way,
    or was taken back. What counts isn't how many came since, but for how long there was one that an account could have had."""
    order, times = {one: at for at, (one, *_) in enumerate(out)}, [at for _, at, _ in out]  # fmt: skip
    awake = [one for one in all_ if now - one.heard <= neighbours.SILENT_S]

    def at(one: One) -> int:
        # What never was on `main` is as new as the version that was out when it was installed.
        return order.get(one.has, bisect_right(times, one.since) - 1) if one.has else -1

    if not awake or not times:
        return {}
    half = sorted(map(at, awake))[len(awake) // 2]
    top = max([half, *(at(one) for one in awake if one.key == place)])
    count = [(where, when) for where, (_, when, gone) in enumerate(out) if where <= top and not gone and now - when > _LATE_S]  # fmt: skip
    found: dict[str, Lack] = {}
    for one in awake:
        if later := [when for where, when in count if where > at(one)]:
            # Some are only asked once an hour. What has come out since then says nothing about them.
            had_time = one.heard - max(later[0], one.awake, one.back) > _LATE_S
            found[one.key] = Lack(later[0], had_time)
    return found


def late(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """One line for each that stays behind. It stays as it is until that one has caught up, also while it sleeps."""
    # An installation says it if there can be no note (`harness_cli.always`), and all others count here nevertheless.
    with suppress(OSError, HarnessError):
        leave_note(config)
    all_, out, place = known(config, now)
    lack = lacks(all_, out, place, now)
    kept = cast(dict[str, Row], files.read_state(config.state / "behind.json", default={}))  # fmt: skip
    names = {one.key: one.name for one in all_}
    new: dict[str, Row] = {}
    for one in all_:
        asleep = now - one.heard > neighbours.SILENT_S
        last = kept.get(one.key, {})
        # Whoever wakes gets time before there is a line. One that is there stays, or it would be news after each night.
        if last and last["has"] == one.has and (asleep or one.key in lack):
            new[one.key] = last
        elif one.key in lack and lack[one.key].behind:
            new[one.key] = {"has": one.has, "first": now}
        else:
            continue
        # One from before this can't say which it has. It may just be getting its first one that can, so that takes two looks.
        if not asleep and "text" not in new[one.key] and (one.has or now - new[one.key]["first"] > _LOOK_S):  # fmt: skip
            new[one.key] = {**new[one.key], "text": _text(one, lack[one.key].first, names.get(place, ""))}  # fmt: skip
    if new != kept:
        files.atomic_write(config.ensure_state_dir(config.state) / "behind.json", json.dumps(new).encode())  # fmt: skip
    for key, one in new.items():
        if "text" in one:
            yield Late(
                f"{BEHIND}{key}", one["text"], "This goes once it has caught up."
            )


def _text(one: One, first: float, place: str) -> str:
    has = f"version {one.has[:8]}, since {day(one.since)}, and a newer one is out since {day(first)}" if one.has else "a version so old that it doesn't say which"  # fmt: skip
    # Whoever brings the versions from there has seen how it ended.
    why = f"It was refused there: {threads.one_line(one.why, 100).rstrip('.')}." if one.why else f"The versions go out from {place}, and how it ended is in the log of the installation there."  # fmt: skip
    return f"{one.name} stays behind. It has {has}. {why}"


def view(config: paths.HarnessPaths, now: float) -> list[Row]:
    """For `harness machines`: every machine and account, also one that sleeps, as it was known last."""
    all_, out, place = known(config, now)
    lack = lacks(all_, out, place, now)
    keys = ("name", "has", "since", "why", "heard")
    return [{**{key: getattr(one, key) for key in keys}, "asleep": now - one.heard > neighbours.SILENT_S, "newer_since": lack[one.key].first if one.key in lack and lack[one.key].behind else None} for one in all_]  # fmt: skip


def line(one: Row) -> str:
    text = f"{one['name']}: {one['has'][:8]} since {day(one['since'])}" if one["has"] else f"{one['name']}: doesn't say which"  # fmt: skip
    text += f", last heard {day(one['heard'])}" if one["asleep"] else ""
    text += f", behind: a newer one is out since {day(one['newer_since'])}" if one["newer_since"] else ""  # fmt: skip
    return text + (f", refused: {one['why']}" if one["why"] else "")
