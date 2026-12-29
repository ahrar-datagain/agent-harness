"""What will soon be used up and stop somebody: the disk, the file watchers, and what a provider reads of an AGENTS.md. An account is not
among them: its owner takes care of it, and a thread that stands still because of it says so itself (`stopped`).

Each is one line, from when it begins until it is over. Meanwhile it says the same, because another number each hour would be
news each hour."""

import json
import os
import tomllib
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    disk,
    files,
    neighbours,
    own_changes,
    paths,
    rules_source,
    shared,
    threads,
)
from harness_core.late import WEEK_S, Late, day, said

_MUCH: Final = 80


def _kept(config: paths.HarnessPaths, name: str) -> dict[str, Any]:
    said_ = files.read_state(config.state / name, default={})
    return cast(dict[str, Any], said_) if isinstance(said_, dict) else {}


def _keep(config: paths.HarnessPaths, name: str, new: dict[str, Any]) -> None:
    """Where there is nothing to say, `harness doctor` leaves nothing behind."""
    if new != _kept(config, name):
        text = json.dumps(new).encode()
        files.atomic_write(config.ensure_state_dir(config.state) / name, text)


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


def _codex_bytes(home: Path) -> int:
    try:
        with (home / ".codex/config.toml").open("rb") as file:
            limit = tomllib.load(file).get("project_doc_max_bytes")
    except OSError, ValueError:
        limit = None
    return limit if type(limit) is int and limit >= 0 else 32 << 10


def instructions(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    """An AGENTS.md that is read only in part. Of the machines on which an agent worked on it lately the first by name says so.
    Gemini also reads `.agents/rules`, so for it a file that goes on there is whole."""
    here, all_ = threads.machine(), said(config)
    reads = {
        "Codex": _codex_bytes(config.home),
        "Gemini": rules_source.ANTIGRAVITY_READS,
    }
    with neighbours.opened(config.state) as db:
        names = dict[str, str](db.execute("SELECT id, name FROM machines").fetchall() if db else ())  # fmt: skip
    for main in shared.repositories(config).values():
        file = main / "AGENTS.md"
        size = file.stat().st_size if file.is_file() else 0
        goes_on = (main / rules_source.CONTINUATION).is_file()
        lack = [f"{name} reads only its first {most:,} bytes" for name, most in reads.items() if size > most and not (goes_on and name == "Gemini")]  # fmt: skip
        if not lack:
            continue
        id_ = own_changes.identity(main)
        lately = [machine for machine, row in all_.items() if any(id_ in one["repos"] and now - one["last"] < WEEK_S for one in row.get("threads", {}).values())]  # fmt: skip
        if min(lately, key=lambda one: names.get(one, one), default="") == here:
            yield Late(f"late.instructions.{id_}", f"The AGENTS.md of {main.name} is too long: {', '.join(lack)}.", "Shorten it to the rules that hold now.")  # fmt: skip
