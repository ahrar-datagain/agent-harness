import io
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import redirect_stderr, redirect_stdout, suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    everywhere,
    files,
    late,
    listener_cost,
    listener_service,
    machines,
    migration_view,
    neighbours,
    neighbours_list,
    neighbours_meet,
    noticed,
    paths,
    project_views,
    radar,
    t3_runs,
    threads,
    version_there,
    versions,
    ways_try,
    who_hears,
)
from harness_core.errors import HarnessError

from . import _COMMANDS, onboarding, rules_bring  # pyright: ignore[reportPrivateUsage]

SOON_S: Final = 50 * 60
PAUSE_S: Final = 9_000
SETTLED_S: Final = 600
MACHINES: Final = "machines"
_INSTALLS: Final = re.compile(r"onboard|doctor --fix|skills install")
_OF: Final = {"claude": "claudeAgent", "codex": "codex", "antigravity": "antigravity"}
_QUESTIONS: Final = (late.ASKS, "rules.rules.")
_REPORTS: Final = {"readings": "review waits", "roster": "plain model list"}
_REMOVAL: Final = late.ASKS + "unused-reports"
_DAY: Final = 86_400


class Line(NamedTuple):
    code: str
    about: str
    text: str
    folder: Path | None = None


def tell() -> None:
    config = paths.resolve()
    if neighbours_meet.second(config.state):
        return
    os.chdir(config.home)
    file = config.ensure_state_dir(config.state) / "known.json"
    try:
        with files.exclusive_lock(file.with_suffix(".lock"), timeout_s=0):
            _tells(config, file, time.time())
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise


def _tells(config: paths.HarnessPaths, file: Path, now: float) -> None:
    kept = cast(dict[str, Any], files.read_state(file, default={"at": 0, "told": {}}))
    told: dict[str, str] = kept["told"]
    if 0 <= (gone := now - kept["at"]) < SOON_S:
        before = len(told)
        _listener(config, {}, told)
        if len(told) < before:
            files.atomic_write(file, json.dumps(kept).encode())
        return
    try:
        why = noticed.look(config.state, now, _COMMANDS)
    except (HarnessError, sqlite3.Error, OSError, ValueError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    slept = gone >= PAUSE_S and kept["at"]
    proposed = kept.get("proposed", {})
    found = {} if slept else _joined(lines(config))
    unchecked = _listener(config, found, told)
    if not slept:
        for code in told.keys() - found.keys() - unchecked:
            who_hears.matter(config.state, code, "", "")
            del told[code]
        for one in found.values():
            kind = desk.WORD if one.code.startswith(_QUESTIONS) else desk.STUCK
            unit = "OUR MACHINES" if one.about else one.folder.name if one.folder else "THE HARNESS"
            if told.get(one.code) != one.text and who_hears.matter(config.state, one.code, unit, one.text, about=one.about, kind=kind, folder=one.folder):
                told[one.code] = one.text
        with suppress(*neighbours.broken(), TypeError, AttributeError, LookupError):
            proposed = propose(config, now, proposed)
    at = now - SOON_S + SETTLED_S if slept else now
    files.atomic_write(file, json.dumps({"at": at, "told": told, "noticed": why, "proposed": proposed}).encode())
    ways_try.clear(config)
    if slept:
        for one in (file, listener_cost.folder(config.state) / "hour"):
            with suppress(FileNotFoundError):
                os.utime(one, (now, now - listener_cost.HOUR_S + SETTLED_S))
    with suppress(OSError, ValueError):
        version_there.retry()


def _listener(config: paths.HarnessPaths, found: dict[str, Line], told: dict[str, str]) -> set[str]:
    health = listener_service.HEALTH
    failed = found.keys() & listener_service.ENTRIES.keys()
    unchecked = {listener_service.ENTRIES[code] for code in failed}
    for code in failed:
        del found[code]
    previous = {code for code, text in told.items() if code == health or listener_service.old_notice(code, text)}
    if not (failed or previous) or not (here := threads.machine()):
        return unchecked | previous
    pending = listener_service.notices(desk.world(config.state, here)) if previous else []
    problem = listener_service.problem(config)
    if problem:
        if not failed:
            return unchecked | previous
        at = neighbours.name_here(config.state) or os.uname().nodename
        text = _fits(f"On {at}: {problem}", listener_service.CHECK)
        if not who_hears.matter(config.state, health, "THE HARNESS", text, quiet=True):
            return unchecked | previous
        told[health] = text
        pending = [one for one in pending if one.sender[1] != health]
        previous.discard(health)
    listener_service.close_notices(config.state, pending)
    for code in previous:
        del told[code]
    return unchecked | {health}


def _idle(config: paths.HarnessPaths, here: str, now: float, offered: dict[str, float]) -> dict[str, float] | None:
    configured = machines.load(config)
    with neighbours.opened(config.state) as db:
        if not db or not here:
            return None
        db.execute("BEGIN")
        known = {key: (name, heard) for key, name, heard in db.execute("SELECT id, name, heard FROM machines")}
        if here not in known or configured.keys() - {name for name, _ in known.values()}:
            return None
        if (keeper := machines.keeper(configured)) and keeper != known[here][0]:
            return None
        refused = migration_view.kept(db, "refused").get("refused", {})
        rows = neighbours_list.parts(db, neighbours_list.THREADS)
    if known.keys() != {row.machine for row in rows}:
        return None
    last: dict[tuple[str, str], float] = {}
    cutoff = min(row.said["made"] for row in rows) - 2 * late.WEEK_S
    for row in rows:
        called: dict[str, float] = row.said["called"]
        since, made = called.get("since", 0), row.said["made"]
        if "called" in row.said["since"] or neighbours_list.THREADS in refused.get(row.machine, {}):
            return None
        if not 0 <= now - known[row.machine][1] <= late.HOUR_S or not 0 <= now - made <= late.HOUR_S:
            return None
        if not 0 < since <= cutoff - _DAY:
            return None
        active = False
        for name, at in called.items():
            if not since <= at <= made:
                return None
            if target := _COMMANDS.get(name):
                active |= at > cutoff
                last[target] = max(last.get(target, 0), at)
        if not active:
            return None
    idle: dict[str, float] = {}
    for name in _REPORTS.keys() & _COMMANDS.keys():
        at = last.get(_COMMANDS[name], 0)
        if at < offered.get(name, 0):
            return None
        if at and at + _DAY + late.HOUR_S <= cutoff:
            idle[name] = at
    return idle


def propose(config: paths.HarnessPaths, now: float, previous: dict[str, Any]) -> dict[str, Any]:
    here = threads.machine()
    before: dict[str, float] = previous.get("offered", {})
    idle = _idle(config, here, now, before)
    if idle is None:
        return previous
    shown = set(previous.get("shown", ()))
    new = {name for name, at in idle.items() if at > before.get(name, 0)}
    if not new and shown <= idle.keys():
        return previous
    world = desk.world(config.state, here)
    if not (lead := who_hears.leads_part(config.state, "", world=world)) or lead[0] != here:
        return previous
    wanted = new
    if shown:
        if any(one.sender == (here, _REMOVAL) and world.open(one) for one in world.asks):
            wanted = new | (idle.keys() & shown)
        elif not new:
            return {"offered": before}
    names = ", ".join(f"`harness {name}` ({_REPORTS[name]}, {time.strftime('%Y-%m-%d', time.gmtime(idle[name]))})" for name in sorted(wanted))
    why = (
        f"Consider removing only the optional views. No calls recorded for 14 days. Last CLI calls (UTC) were {names}. "
        "Who needs each view, what replaces it and why did use stop? Nothing changes automatically."
    )
    if who_hears.matter(config.state, _REMOVAL, "THE HARNESS", why if names else "", kind=desk.WORD, quiet=not new):
        return {"offered": before | idle, "shown": sorted(wanted)}
    return previous


def _joined(all_: Iterable[Line]) -> dict[str, Line]:
    kinds: dict[str, list[Line]] = {}
    for one in all_:
        kinds.setdefault(one.code, []).append(one)
    found = {code: same[0] for code, same in kinds.items()}
    for code, same in kinds.items():
        if len(same) > 1:
            more = f" That is one of {len(same)} like it. `harness doctor` shows them all."
            text, room = same[0].text, desk.LETTERS - len(more)
            found[code] = same[0]._replace(text=f"{text if len(text) <= room else f'{text[: room - 1]}…'}{more}")
    return found


def lines(config: paths.HarnessPaths) -> Iterator[Line]:
    everywhere.put_right(config)
    rules_bring.put_right(config)
    said, at = io.StringIO(), neighbours.name_here(config.state) or os.uname().nodename
    with redirect_stdout(said), redirect_stderr(io.StringIO()):
        onboarding.run("doctor", ["--json"])
    here, since = threads.machine(), time.time() - late.WEEK_S
    open_ = late.said(config).get(here, {}).get("threads", {})
    used = _used([id_ for id_, one in open_.items() if one["last"] > since])
    kept = [asdict(one) | {"section": MACHINES} for one in onboarding.history_checks()]
    for one in cast(list[dict[str, Any]], [*json.loads(said.getvalue())["checks"], *kept]):
        code, step = str(one["code"]), str(one["next"])
        if one["state"] not in ("you", "fix") or one["note"] or one["section"] in ("checkout", "workspace"):
            continue
        if code == "t3.vault":
            continue
        of = {_OF[part] for part in code.split(".") if part in _OF}
        if not (of & used if of else used or one["section"] != "t3"):
            continue
        about = "" if code.endswith(".sign_in") or code == late.T3_COMMAND or code.startswith(("rules.", late.HOOK)) else MACHINES
        if _INSTALLS.search(step):
            about, step = "", "An installation puts that right."
        if code.startswith(versions.BEHIND):
            whom = who_hears.leads_part(config.state, "")
            if whom and whom[0] == here:
                yield Line(code, "", f"{one['message']} {step}")
            continue
        if code.startswith(late.SILENT):
            found = {who_hears.leads_part(config.state, about): about for about in ("", MACHINES)}
            read = {whom[0]: about for whom, about in found.items() if whom and whom[0] != code.removeprefix(late.SILENT)}
            if not read or (last := [*read][-1]) != here:
                continue
            about = read[last]
        step = step if len(step) < desk.LETTERS / 2 else f"On {at}, `harness doctor` says how."
        yield Line(_id(code), about, _fits(f"On {at}: {one['message']}", step))
    for id_, root in threads.for_work()[0]:
        if Path(root).is_dir():
            for kind, text in radar.troubles(config, Path(root)).items():
                yield Line(_id(f"project.{id_}.{kind}"), "", f"On {at}, {Path(root).name}: {text}"[: desk.LETTERS], Path(root))
    try:
        for key, root, text in project_views.still(config.state, time.time()):
            yield Line(f"views.still.{key}", "", _fits(text, f"On {at}, `harness desk graph --send` sends it now or says why not."), root)
    except (HarnessError, sqlite3.Error, OSError, ValueError, LookupError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        yield Line("views.still", "", f"On {at} nobody can say whether the pages of the projects stand still ({why}).")


def _fits(text: str, step: str) -> str:
    room = desk.LETTERS - len(step) - 1
    return f"{text if len(text) <= room else f'{text[: room - 1]}…'} {step}"


def _id(code: str) -> str:

    def quoted(found: re.Match[str]) -> str:
        return "".join(f"%{one:02X}" for one in found[0].encode(errors="replace"))

    return re.sub(r"[^\w.:@=+/-]", quoted, code, flags=re.ASCII)[:300]


def _used(ids: list[str]) -> set[str]:
    if not ids:
        return set()
    runs = "orchestration_v2_projection_runs"
    columns: dict[str, str] = {"thread_id": "TEXT", "provider_instance_id": "TEXT"}
    index = {f"{runs}_thread_instance_idx": tuple(columns)}
    ask = f"SELECT DISTINCT r.provider_instance_id FROM json_each(?) k CROSS JOIN {runs} r INDEXED BY {runs}_thread_instance_idx ON r.thread_id = k.value"
    with t3_runs.table_reader({runs: columns}, index, functions=()) as db:
        return {str(one).split("_")[0] for (one,) in db.execute(ask, (json.dumps(ids),))}
