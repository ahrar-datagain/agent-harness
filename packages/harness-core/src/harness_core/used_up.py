"""What will soon be used up and stop somebody: the week of an account, the disk, the file watchers, and what a provider reads
of an AGENTS.md.

Each is one line, from when it begins until it is over. Meanwhile it says the same, because another number each hour would be
news each hour."""

import json
import os
import re
from collections import defaultdict
from collections.abc import Collection, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, Required, TypedDict, cast

from harness_core import (
    disk,
    files,
    limits_read,
    neighbours,
    own_changes,
    paths,
    shared,
    threads,
)
from harness_core.late import HOUR_S, WEEK_S, Late, day, said

ACCOUNT: Final = "late.account."
_PLAN: Final = "The owner switches accounts themselves, so don't ask. What can't wait goes to a provider that has room."
_MUCH: Final = 80
_ALL: Final = 99
"""Who has one percent left is refused as well."""
_SOON_S: Final = 3 * HOUR_S
"""In two days on seven machines eight weeks ran out. This and `_MUCH` together would have said seven of them at least an hour
and a half before. 80 percent alone came too late, because a whole week can go in nine hours."""
_ITSELF_S: Final = 5 * HOUR_S
"""What begins again so soon needs nobody: a thread waits, or goes on with another provider."""
_LOOK_S: Final = 50 * 60
_SAME_S: Final = 15 * 60
_FELL: Final = 5
_NAMES: Final = {"claudeAgent": "Claude", "codex": "Codex", "antigravity": "Gemini"}
_ALL_MODELS: Final = ("seven_day", "primary", "secondary", "gemini-weekly")
_READS: Final = {"Codex": 32 << 10, "Gemini": 24_000}
"""How many bytes of an AGENTS.md they read. They leave out the rest and tell nobody."""


class _Week(TypedDict, total=False):
    until: Required[float]
    of: dict[str, float]
    """What each machine said last, in percent. `was` has the readings of the last hour."""
    was: list[list[float]]
    lines: int
    """How often it was said. `ends` and `text` are what the last one says."""
    ends: float
    text: str


def _kept(config: paths.HarnessPaths, name: str) -> dict[str, Any]:
    said_ = files.read_state(config.state / name, default={})
    return cast(dict[str, Any], said_) if isinstance(said_, dict) else {}


def _keep(config: paths.HarnessPaths, name: str, new: dict[str, Any]) -> None:
    """Where there is nothing to say, `harness doctor` leaves nothing behind."""
    if new != _kept(config, name):
        text = json.dumps(new).encode()
        files.atomic_write(config.ensure_state_dir(config.state) / name, text)


def accounts(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """By what every machine says of its accounts. Two use the same one if its week begins again at the same moment.

    What nobody speaks of just now stays as it was, because a machine can be silent, and T3 has no numbers right after a start.
    It is over when the week is, or when a machine that had the account says another week and no other one says this one."""
    from harness_core.catalog import Catalog

    weeks: dict[str, _Week] = {}
    for key, one in _kept(config, "accounts_used.json").items():
        week = cast(_Week, {"until": int(key.rpartition("/")[2]) * 1000.0, **one})
        if week["until"] > now:
            weeks[key] = week
    all_, spoken = said(config), defaultdict[str, dict[str, _Said]](dict)
    mine = Catalog()
    left = set[str]()
    with neighbours.opened(config.state) as db:
        ask = "SELECT id, name FROM machines WHERE heard > ? OR id = ? ORDER BY name"
        here = (now - HOUR_S, threads.machine())
        rows = db.execute(ask, here).fetchall() if db else []
    for id_, name in rows:
        offer = all_.get(id_, {}).get("offer", {})
        if id_ == here[1]:
            offer = limits_read.said(mine, mine.ready())
        for provider, windows in offer.get("used", {}).items():
            for window, (percent, until) in windows.items():
                if until <= now:
                    continue
                kind, key = f"{provider}/{window}/", ""
                for other in [one for one in weeks if one.startswith(kind)]:
                    if abs(weeks[other]["until"] - until) < _SAME_S:
                        key = other
                    elif name in weeks[other].get("of", {}):
                        left.add(other)
                if not key and until - now > _ITSELF_S:
                    key = f"{kind}{round(until / 1000)}"
                    weeks[key] = {"until": until}
                if key:
                    read = offer.get("read", {}).get(provider, now)
                    spoken[key][name] = _Said(percent, min(read, now))
    new: dict[str, _Week] = {}
    for key, one in weeks.items():
        says, of = spoken[key], one.get("of", {})
        if key in left:
            of = {name: n for name, n in of.items() if name in says}
        if of or says:
            new[key] = _account(key, {**one, "of": of}, says, now)
    awake = {name for _, name in rows}
    for key, one in new.items():
        if "text" not in one:
            continue
        named = awake.intersection(re.findall(r"[\w.-]+", one["text"]))
        if not (of := one.get("of", {})):
            continue
        if not named <= of.keys():
            one["text"] = re.sub(r"account of .+? is used up", lambda _: f"account of {_where(of)} is used up", one["text"])  # fmt: skip
        yield Late(ACCOUNT + key, one["text"], _PLAN)
    _keep(config, "accounts_used.json", new)


class _Said(NamedTuple):
    percent: float
    at: float
    """When T3 read it. While nobody uses T3, one number stands there for hours and is one reading."""


def _where(of: Collection[str]) -> str:
    names = sorted(of)
    return ", ".join(names[:2]) + f" and {len(names) - 2} more" * (len(names) > 2)


def _account(key: str, kept: _Week, all_: dict[str, _Said], now: float) -> _Week:
    """Its readings, and what is said of it if somebody has to hear it. At most two lines for a week."""
    before, until = kept.get("of", {}), kept["until"]
    top = max(before.values(), default=0)
    kept = {**kept, "of": before | {name: one.percent for name, one in all_.items()}}
    last = max((at for at, _ in kept.get("was", [])), default=0.0)
    says = {name: one for name, one in all_.items() if one.at > last}
    if not says or before and all(before.get(name, -1) < top - _FELL for name in says):
        return kept
    percent, read = max(says.values())
    if percent < top - _FELL:
        if any(one.percent >= top - _FELL for one in all_.values()):
            return kept
        kept = {"until": until, "of": {name: one.percent for name, one in says.items()}}
    was = [*kept.get("was", [])]
    if not was or read - was[-1][0] > HOUR_S / 4:
        was.append([read, percent])
    while len(was) > 1 and read - was[1][0] >= _LOOK_S:
        del was[0]
    ago, more = read - was[0][0], percent - was[0][1]
    ends = until
    if percent >= _ALL:
        ends = now
    elif ago >= _LOOK_S and more > 0:
        ends = max(now, read + (100 - percent) * ago / more)
    kept = {**kept, "was": was}
    near, soon = ends - now <= _SOON_S, ends < until
    if (
        "ends" in kept
        and percent < _MUCH
        and not (near and soon)
        and now >= kept["ends"]
    ):
        del kept["ends"], kept["text"]
    lines = kept.get("lines", int("text" in kept))
    again = lines == 1 and near and kept.get("ends", until) - now > _SOON_S
    if not soon or not (lines == 0 and (near or percent >= _MUCH) or again):
        return kept
    provider, window = key.rpartition("/")[0].split("/", 1)
    from harness_core import words

    whose = _NAMES.get(provider, provider)
    whose += "" if window in _ALL_MODELS else f" ({window})"
    pace = f" at about {words.told_at(ends)} at this pace ({percent:.0f} % at {words.told_at(read, '%H:%M')})"  # fmt: skip
    text = f"The {whose} account of {_where(kept["of"])} is used up{pace if percent < _ALL else ''}. It begins again on {day(until)}."  # fmt: skip
    return {**kept, "ends": ends, "text": text, "lines": lines + 1}


def disks(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """In the words of `disk`, which knows by when one is full. They hold until another one is, or none is any more. `which` has
    only those for which somebody has to act at once. None yet, if one only will be full in a few days."""
    read, kept = disk.read(config), _kept(config, "disk_said.json")
    which = sorted(disk.alarm(config, read, now))
    if not (text := disk.line(config, read, now, keep=False)):
        kept = {}
    elif kept.get("which") != which:
        text = f"Since {day(now)}: {text.removesuffix(disk.ASKS).strip()}"
        kept = {"which": which, "text": text}
    _keep(config, "disk_said.json", kept)
    if kept:
        yield Late("late.disk", str(kept["text"]), "Make room, or send new work elsewhere.")  # fmt: skip


def watchers(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """How many files one user may have watched. Whoever gets no more finds no pages, or stops with "too many open files". What
    ends while this looks, or belongs to somebody else, is passed over. Once it was said, it holds until it is well below, so
    that it isn't news each time that one goes and comes."""
    if not (file := Path("/proc/sys/fs/inotify/max_user_instances")).exists():
        return
    most, taken, kept = int(file.read_text()), 0, _kept(config, "watchers.json")
    for link in Path("/proc").glob("[0-9]*/fd/*"):
        with suppress(OSError):
            taken += os.readlink(link) == "anon_inode:inotify"
    much = taken * 100 >= most * (60 if kept else _MUCH)
    _keep(config, "watchers.json", kept := {"since": kept.get("since", now)} if much else {})  # fmt: skip
    if kept:
        yield Late("late.watchers", f"Since {day(kept['since'])} most of the {most:,} file watchers are taken that Linux gives one user here (fs.inotify.max_user_instances).", "End what nobody uses, or send new work elsewhere.")  # fmt: skip


def instructions(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """An AGENTS.md that is read only in part. Of the machines on which an agent worked on it lately the first by name says so.
    Gemini also reads `.agents/rules`, so for it a file that goes on there is whole."""
    here, all_ = threads.machine(), said(config)
    with neighbours.opened(config.state) as db:
        names = dict[str, str](db.execute("SELECT id, name FROM machines").fetchall() if db else ())  # fmt: skip
    for main in shared.repositories(config).values():
        file = main / "AGENTS.md"
        size = file.stat().st_size if file.is_file() else 0
        goes_on = any((main / ".agents/rules").glob("*.md"))
        lack = [f"{name} reads only its first {most:,} bytes" for name, most in _READS.items() if size > most and not (goes_on and name == "Gemini")]  # fmt: skip
        if not lack:
            continue
        id_ = own_changes.identity(main)
        lately = [machine for machine, row in all_.items() if any(id_ in one["repos"] and now - one["last"] < WEEK_S for one in row.get("threads", {}).values())]  # fmt: skip
        if min(lately, key=lambda one: names.get(one, one), default="") == here:
            yield Late(f"late.instructions.{id_}", f"The AGENTS.md of {main.name} is too long: {', '.join(lack)}. No agent is told that something is missing.", "Shorten it to the rules that hold now.")  # fmt: skip
