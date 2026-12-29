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
    neighbours,
    neighbours_meet,
    noticed,
    paths,
    project_views,
    radar,
    t3_runs,
    threads,
    versions,
    ways_pictures,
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
    if 0 <= (gone := now - kept["at"]) < SOON_S:
        return
    told: dict[str, str] = kept["told"]
    try:
        why = noticed.look(config.state, now, _COMMANDS)
    except (HarnessError, sqlite3.Error, OSError, ValueError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    slept = gone >= PAUSE_S and kept["at"]
    if not slept:
        found = _joined(lines(config))
        for code in told.keys() - found.keys():
            who_hears.matter(config.state, code, "", "")
            del told[code]
        for one in found.values():
            kind = desk.WORD if one.code.startswith(_QUESTIONS) else desk.STUCK
            unit = "OUR MACHINES" if one.about else one.folder.name if one.folder else "THE HARNESS"  # fmt: skip
            if told.get(one.code) != one.text and who_hears.matter(config.state, one.code, unit, one.text, about=one.about, kind=kind, folder=one.folder):  # fmt: skip
                told[one.code] = one.text
    at = now - SOON_S + SETTLED_S if slept else now
    files.atomic_write(
        file, json.dumps({"at": at, "told": told, "noticed": why}).encode()
    )
    ways_pictures.expire(config, now)
    ways_try.clear(config)
    if slept:
        for one in (file, listener_cost.folder(config.state) / "hour"):
            with suppress(FileNotFoundError):
                os.utime(one, (now, now - listener_cost.HOUR_S + SETTLED_S))


def _joined(all_: Iterable[Line]) -> dict[str, Line]:
    kinds: dict[str, list[Line]] = {}
    for one in all_:
        kinds.setdefault(one.code, []).append(one)
    found = {code: same[0] for code, same in kinds.items()}
    for code, same in kinds.items():
        if len(same) > 1:
            more = (
                f" That is one of {len(same)} like it. `harness doctor` shows them all."
            )
            text, room = same[0].text, desk.LETTERS - len(more)
            found[code] = same[0]._replace(text=f"{text if len(text) <= room else f'{text[: room - 1]}…'}{more}")  # fmt: skip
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
    for one in cast(list[dict[str, Any]], [*json.loads(said.getvalue())["checks"], *kept]):  # fmt: skip
        code, step = str(one["code"]), str(one["next"])
        if one["state"] not in ("you", "fix") or one["note"] or one["section"] in ("checkout", "workspace"):  # fmt: skip
            continue
        if code == "t3.vault":
            continue
        of = {_OF[part] for part in code.split(".") if part in _OF}
        if not (of & used if of else used or one["section"] != "t3"):
            continue
        about = "" if code.endswith(".sign_in") or code == late.T3_COMMAND or code.startswith(("rules.", late.HOOK)) else MACHINES  # fmt: skip
        if _INSTALLS.search(step):
            about, step = "", "An installation puts that right."
        if code.startswith(versions.BEHIND):
            whom = who_hears.leads_part(config.state, "")
            if whom and whom[0] == here:
                yield Line(code, "", f"{one['message']} {step}")
            continue
        if code.startswith(late.SILENT):
            found = {who_hears.leads_part(config.state, about): about for about in ("", MACHINES)}  # fmt: skip
            read = {whom[0]: about for whom, about in found.items() if whom and whom[0] != code.removeprefix(late.SILENT)}  # fmt: skip
            if not read or (last := [*read][-1]) != here:
                continue
            about = read[last]
        step = (
            step
            if len(step) < desk.LETTERS / 2
            else f"On {at}, `harness doctor` says how."
        )
        yield Line(_id(code), about, _fits(f"On {at}: {one['message']}", step))
    for id_, root in threads.for_work()[0]:
        if Path(root).is_dir():
            for kind, text in radar.troubles(config, Path(root)).items():
                yield Line(_id(f"project.{id_}.{kind}"), "", f"On {at}, {Path(root).name}: {text}"[: desk.LETTERS], Path(root))  # fmt: skip
    try:
        for key, root, text in project_views.still(config.state, time.time()):
            yield Line(f"views.still.{key}", "", _fits(text, f"On {at}, `harness desk graph --send` sends it now or says why not."), root)  # fmt: skip
    except (HarnessError, sqlite3.Error, OSError, ValueError, LookupError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        yield Line("views.still", "", f"On {at} nobody can say whether the pages of the projects stand still ({why}).")  # fmt: skip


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
    ask = f"SELECT DISTINCT r.provider_instance_id FROM json_each(?) k CROSS JOIN {runs} r INDEXED BY {runs}_thread_instance_idx ON r.thread_id = k.value"  # fmt: skip
    with t3_runs.table_reader({runs: columns}, index, functions=()) as db:
        return {str(one).split("_")[0] for (one,) in db.execute(ask, (json.dumps(ids),))}  # fmt: skip
