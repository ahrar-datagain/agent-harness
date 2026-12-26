"""What will soon be used up and stop somebody: the week of an account, the disk, the file watchers, and what a provider reads
of an AGENTS.md.

Each is one line, from when it begins until it is over. Meanwhile it says the same, because another number each hour would be
news each hour."""

import json
import os
from collections import defaultdict
from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import disk, files, neighbours, own_changes, paths, shared, threads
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
_NAMES: Final = {"claudeAgent": "Claude", "codex": "Codex", "antigravity": "Gemini"}
_ALL_MODELS: Final = ("seven_day", "primary", "secondary", "gemini-weekly")
_READS: Final = {"Codex": 32 << 10, "Gemini": 24_000}
"""How many bytes of an AGENTS.md they read. They leave out the rest and tell nobody."""


def _kept(config: paths.HarnessPaths, name: str) -> dict[str, Any]:
    return cast(dict[str, Any], files.read_state(config.state / name, default={}))


def _keep(config: paths.HarnessPaths, name: str, new: dict[str, Any]) -> None:
    """Where there is nothing to say, `harness doctor` leaves nothing behind."""
    if new != _kept(config, name):
        text = json.dumps(new).encode()
        files.atomic_write(config.ensure_state_dir(config.state) / name, text)


def accounts(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """By what every machine says of its accounts. Two use the same one if its week begins again at the same moment."""
    all_, used = said(config), defaultdict[str, dict[str, float]](dict)
    begins: dict[str, float] = {}
    with neighbours.opened(config.state) as db:
        ask = "SELECT id, name FROM machines WHERE heard > ? OR id = ? ORDER BY name"
        here = (now - HOUR_S, threads.machine())
        rows = db.execute(ask, here).fetchall() if db else []
    for id_, name in rows:
        offer = all_.get(id_, {}).get("offer", {})
        for provider, windows in offer.get("used", {}).items():
            for window, (percent, until) in windows.items():
                if until - now > _ITSELF_S:
                    # Some read it a second apart. It becomes an ID on a desk, so no space.
                    key = f"{provider}/{window}/{round(until / 1000)}"
                    used[key][name], begins[key] = percent, until
    kept, new = _kept(config, "accounts_used.json"), dict[str, Any]()
    for key, of in used.items():
        one = new[key] = _account(key, of, begins[key], kept.get(key, {"was": []}), now)
        if "text" in one:
            yield Late(ACCOUNT + key, one["text"], _PLAN)
    _keep(config, "accounts_used.json", new)


def _account(key: str, of: dict[str, float], until: float, kept: dict[str, Any], now: float) -> dict[str, Any]:  # fmt: skip
    """Its readings, and what is said of it if somebody has to hear it."""
    percent, was = max(of.values()), cast(list[list[float]], kept["was"])
    if not was or now - was[-1][0] > HOUR_S / 4:
        was.append([now, percent])
    # The pace of the last hour, so from the youngest reading that is as old as that.
    while len(was) > 1 and now - was[1][0] >= _LOOK_S:
        del was[0]
    ago, more = now - was[0][0], percent - was[0][1]
    ends = until
    if percent >= _ALL:
        ends = now
    elif ago >= _LOOK_S and more > 0:
        ends = now + (100 - percent) * ago / more
    soon = ends < until and (percent >= _MUCH or ends - now <= _SOON_S)
    # Said once for this week, also if the pace changes. It is over early only if it was wrong and much is left.
    if "text" in kept and (soon or percent >= _MUCH or now < kept["ends"]):
        if not soon or ends > kept["ends"] - HOUR_S:
            return {**kept, "was": was}
    if not soon:
        return {"was": was}
    provider, window = key.rpartition("/")[0].split("/", 1)
    whose, names = _NAMES.get(provider, provider), sorted(of)
    whose += "" if window in _ALL_MODELS else f" ({window})"
    # A line on a desk has 300 letters, and the longest one still has to say when it begins again.
    where = ", ".join(names[:2]) + f" and {len(names) - 2} more" * (len(names) > 2)
    pace = f" at about {datetime.fromtimestamp(ends).astimezone():%-d %b %H:%M} at this pace ({percent:.0f} % at {datetime.fromtimestamp(now):%H:%M})"  # fmt: skip
    text = f"The {whose} account of {where} is used up{pace if percent < _ALL else ''}. It begins again on {day(until)}."  # fmt: skip
    return {"was": was, "ends": ends, "text": text}


def disks(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """In the words of `disk`, which knows by when one is full. They hold until another one is, or none is any more."""
    read, kept = disk.read(config), _kept(config, "disk_said.json")
    # Those for which somebody has to act at once. None yet, if one only will be full in a few days.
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
    """How many files one user may have watched. Whoever gets no more finds no pages, or stops with "too many open files"."""
    if not (file := Path("/proc/sys/fs/inotify/max_user_instances")).exists():
        return
    most, taken, kept = int(file.read_text()), 0, _kept(config, "watchers.json")
    for link in Path("/proc").glob("[0-9]*/fd/*"):
        # Most end while this looks, or belong to somebody else.
        with suppress(OSError):
            taken += os.readlink(link) == "anon_inode:inotify"
    # Until it is well below, so that it isn't news each time that one goes and comes.
    much = taken * 100 >= most * (60 if kept else _MUCH)
    _keep(config, "watchers.json", kept := {"since": kept.get("since", now)} if much else {})  # fmt: skip
    if kept:
        yield Late("late.watchers", f"Since {day(kept['since'])} most of the {most:,} file watchers are taken that Linux gives one user here (fs.inotify.max_user_instances).", "End what nobody uses, or send new work elsewhere.")  # fmt: skip


def instructions(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """An AGENTS.md that is read only in part. Of the machines that have it the one says so on which an agent worked on it last."""
    here, all_ = threads.machine(), said(config)
    for main in shared.repositories(config).values():
        file = main / "AGENTS.md"
        size = file.stat().st_size if file.is_file() else 0
        # Gemini also reads what stands there, so a file that goes on there is whole.
        goes_on = any((main / ".agents/rules").glob("*.md"))
        lack = [f"{name} reads only its first {most:,} bytes" for name, most in _READS.items() if size > most and not (goes_on and name == "Gemini")]  # fmt: skip
        if not lack:
            continue
        id_ = own_changes.identity(main)
        last = {machine: max((one["last"] for one in row.get("threads", {}).values() if id_ in one["repos"]), default=0) for machine, row in all_.items()}  # fmt: skip
        if last and now - max(last.values()) < WEEK_S and max(last, key=last.__getitem__) == here:  # fmt: skip
            yield Late(f"late.instructions.{id_}", f"The AGENTS.md of {main.name} is too long: {', '.join(lack)}. No agent is told that something is missing.", "Shorten it to the rules that hold now.")  # fmt: skip
