import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    disk_cleaners,
    files,
    machines,
    neighbours,
    own_changes,
    paths,
    shared,
    shared_send,
    threads,
    user_timer,
)
from harness_core.errors import HarnessError, render
from harness_core.memory import stores
from harness_core.neighbours_list import THREADS, parts

HOUR_S: Final = 3600
WEEK_S: Final = 7 * 86_400
SILENT: Final = "late.silent."
T3_COMMAND: Final = "late.t3_command"
HOOK: Final = "late.hook."
ASKS: Final = "asks."


class Late(NamedTuple):
    code: str
    message: str
    step: str
    now: bool = True


def day(at: float) -> str:
    return f"{datetime.fromtimestamp(at).astimezone():%-d %b %H:%M %Z}"


def found(config: paths.HarnessPaths) -> list[Late]:
    from harness_core import used_up, versions

    out: list[Late] = []
    for part in (_timers, _hooks, _cleaners, _exchange, _silent, _helpers, _t3_command, versions.late, used_up.disks, used_up.watchers, used_up.instructions):  # fmt: skip
        try:
            out += part(config, time.time())
        except (HarnessError, OSError, ValueError, LookupError, TypeError, AttributeError, sqlite3.Error, subprocess.SubprocessError) as exc:  # fmt: skip
            out.append(Late(f"late.{part.__name__}", f"Nobody can say what is late here ({part.__name__}): {render(exc)}.", "See: harness doctor"))  # fmt: skip
    return out


def _hooks(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    from harness_core import unsaid

    for one in unsaid.found(config.state, now):
        id_ = hashlib.sha256(one.why.encode()).hexdigest()[:8]
        yield Late(HOOK + id_, f"Since {day(one.since)} a hook fails at its part `{one.part}`, and no agent is told: {one.why}.", f"See: harness where --show {one.at}")  # fmt: skip


def _t3_command(config: paths.HarnessPaths, _: float) -> Iterator[Late]:
    from harness_core import move_there, processes
    from harness_core.everywhere import search_path

    where = search_path(config)
    links = (Path(one, "t3") for one in where.split(os.pathsep))
    typed = shutil.which("t3", path=where) or next((str(one) for one in links if one.is_symlink()), "")  # fmt: skip
    home = paths.t3_home().expanduser()
    said = move_there.read(home / "userdata/server-runtime.json")
    if not typed or not processes.alive(said.get("pid", 0)) or not move_there.t3_owns_store(home / "userdata"):  # fmt: skip
        return
    if not (is_ := threads.one_line(said.get("serverVersion"), 60)):
        return
    try:
        done = subprocess.run([typed, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)  # fmt: skip
        has = "" if done.returncode else threads.one_line(done.stdout.strip().removeprefix("t3 v"), 60)  # fmt: skip
    except subprocess.TimeoutExpired:
        return
    except OSError:
        has = ""
    if has == is_:
        return
    own = next((str(one) for one in (home / "bin/t3", home / "wsl-runtime/current/t3") if os.access(one, os.X_OK)), "")  # fmt: skip
    what = f"gets version {has}" if has else "gets an error"
    step = f"Let {typed} start {own}, which T3 keeps up to date." if own and own != typed else f"T3's installer writes {typed} anew."  # fmt: skip
    yield Late(T3_COMMAND, f"Whoever types `t3` here {what}, and the T3 that runs is {is_}. The harness asks the one that runs.", step)  # fmt: skip


def _timers(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    if not (ours := {one.stem for one in user_timer.folder().glob("harness-*.timer")}):
        return
    ask = ("-pId", "-pResult", "-pExecMainExitTimestamp", "--timestamp=unix")
    said = user_timer.systemctl("show", *ask, *(f"{one}.service" for one in ours))
    ended = [dict(one.split("=", 1) for one in text.splitlines()) for text in said.strip().split("\n\n")]  # fmt: skip
    file = config.ensure_state_dir(config.state) / "late.json"
    good = cast(dict[str, float], files.read_state(file, default={}))
    good |= {run["Id"].removesuffix(".service"): float(at[1:]) for run in ended if run["Result"] == "success" and (at := run["ExecMainExitTimestamp"])}  # fmt: skip
    for row in json.loads(user_timer.systemctl("list-timers", "--all", "--output=json", *(f"{one}.timer" for one in ours))):  # fmt: skip
        name, last, next_ = row["unit"].removesuffix(".timer"), (row["last"] or 0) / 1e6, (row["next"] or 0) / 1e6  # fmt: skip
        at = good.setdefault(name, last or now)
        period = next_ - last if 0 < last < next_ else 86_400
        if now - at > max(2 * period, HOUR_S):
            yield Late(f"late.{name}", f"{name} has not done its work since {day(at)}, and should every {neighbours.since(period)}.", f"See: systemctl --user status {name}")  # fmt: skip
    files.atomic_write(file, json.dumps(good).encode())


def _cleaners(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    for text in disk_cleaners.trouble(config, now):
        yield Late(f"late.clean-up.{text.split()[0]}", f"A clean-up needs somebody: {text}.", "See: harness disk")  # fmt: skip


def _exchange(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    if not (place := shared.place(config)) or place.here:
        return
    notes, rows = stores.copied(config), shared.kept(config, "sent.json")
    rows[shared_send.LINE] = {**rows.get(shared_send.LINE, {}), "name": "any project"}
    stays = (user_timer.folder() / "harness-commits.service").exists()
    lacks: defaultdict[str, list[tuple[float, str]]] = defaultdict(list)
    why, at = str(notes.get("why", "")), float(notes.get("at", 0))
    if at and now - at > HOUR_S and (why or stays):
        why = why or shared_send.trouble(config.state) or "nothing here asks any more"
        lacks[why].append((at, "gives no notes"))
    if bad := [row for row in rows.values() if now - row.get("since", now) > HOUR_S]:
        names = sorted({row["name"] for row in bad})
        more = f" and {len(names) - 2} more" * (len(names) > 2)
        why = str(bad[0].get("why") or bad[0].get("away"))
        lacks[why].append((min(row["since"] for row in bad), f"gets no commits of {', '.join(names[:2])}{more}"))  # fmt: skip
    for why, what in lacks.items():
        kinds = " and ".join(one[1] for one in what)
        see = "memory status" if what[0][1] == "gives no notes" else "commits"
        yield Late(f"late.{see.split()[0]}", f"{place.name} {kinds} since {day(min(what)[0])}: {why}. What the one has, the other lacks.", f"See: harness {see}")  # fmt: skip
    lately: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for thread in said(config).get(threads.machine(), {}).get("threads", {}).values():
        for id_ in thread["repos"]:
            lately[id_][thread["project"]] += now - thread["last"] < WEEK_S
    asks: defaultdict[tuple[str, bool, str], set[str]] = defaultdict(set)
    for row in rows.values():
        if row.get("meant") == "ask":
            of = lately[own_changes.identity(Path(row["folder"]))].most_common(1)
            by = "It is no project of T3 there" if "project" in row["why"] else "`not_here` in host.toml keeps it here"  # fmt: skip
            asks[of[0][0] if of else row["name"], bool(of and of[0][1]), by].add(row["name"])  # fmt: skip
    for (project, works, by), names in sorted(asks.items()):
        yield Late(f"{ASKS}{project}", f"Is it meant that {project} ({', '.join(sorted(names))}) doesn't go to {place.name}? {by}. Agents commit here, and whoever works on it elsewhere lacks that.", "This is asked once.", works)  # fmt: skip


def said(config: paths.HarnessPaths) -> dict[str, shared.Row]:
    with neighbours.opened(config.state) as db:
        return {one.machine: one.said for one in (parts(db) if db else ()) if one.name == THREADS}  # fmt: skip


def _silent(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    here, all_ = threads.machine(), said(config)
    with neighbours.opened(config.state) as db:
        rows = db.execute("SELECT id, name, heard FROM machines ORDER BY name").fetchall() if db else []  # fmt: skip
    for id_, name, heard in rows:
        offer = all_.get(id_, {}).get("offer", {})
        sleeps = not offer or offer["memory"] < 0 or offer["last"]
        if id_ != here and not sleeps and now - heard > HOUR_S:
            yield Late(f"{SILENT}{id_}", f"{name} has not been heard since {day(heard)}. What its threads say reaches nobody, and nothing reaches them.", f"Look whether it is on: ssh {name}")  # fmt: skip


def _helpers(config: paths.HarnessPaths, now: float) -> Iterator[Late]:
    from harness_core import versions

    rows = machines.only_helpers(config)
    kept, new = versions.helpers(config), dict[str, dict[str, Any]]()
    with ThreadPoolExecutor(max(1, len(rows))) as pool:
        there = dict(zip(rows, pool.map(_answers, rows.values()), strict=True))
    for name, said_ in there.items():
        last = kept.get(name, {})
        if said_ is None:
            new[name] = {**last, "silent": last.get("silent", now)}
            continue
        awake = now if "silent" in last else last.get("awake", now)
        has = versions.seen(last.get("version", {}), said_, now) if said_ else {}
        new[name] = {"heard": now, "awake": awake, "version": has}
    if new != kept:
        text = json.dumps(new).encode()
        files.atomic_write(config.ensure_state_dir(config.state) / "helpers.json", text)
    for name, one in new.items():
        if (
            rows[name].get(machines.ANY)
            and now - (since := one.get("silent", now)) > HOUR_S * 0.8
        ):
            yield Late(f"{SILENT}helper.{name}", f"{name}, which only does runs, has given no answer since {day(since)}. Runs go elsewhere meanwhile.", f"Look whether it is on: ssh {rows[name]['ssh']}")  # fmt: skip


def _answers(row: Mapping[str, Any]) -> dict[str, Any] | None:
    from harness_core import versions

    there = machines.reach(row)
    ask = shlex.join([there.python, "-I", "-S", "-c", versions.ASK])
    argv = [*there.reach, there.shell or ask]
    try:
        done = subprocess.run(argv, input=ask.encode() if there.shell else b"", capture_output=True, timeout=10)  # fmt: skip
    except OSError, subprocess.TimeoutExpired:
        return None
    if done.returncode == 255:
        return None
    with suppress(ValueError):
        found = [json.loads(line) for line in done.stdout.splitlines()]
        return versions.row(*max(found, key=lambda one: one[1])) if found else {}
    return {}
