"""Once an hour: what our own programs and the agents using them find broken goes to whoever has to act.

`harness doctor` knows it, but nobody calls it. So it is asked here, and each thing that somebody has to do is one line on one
desk, once, until it says something else. The listener starts this an hour after the last one. If that is dead, the timer of
the disk does."""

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
    used_up,
    version_news,
    version_trials,
    versions,
    who_hears,
)
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError

from . import _COMMANDS, onboarding, rules_bring  # pyright: ignore[reportPrivateUsage]

SOON_S: Final = 50 * 60
PAUSE_S: Final = 9_000
"""After so long without a look this machine has slept or was off. Then everything looks late, and the next look says what is."""
SETTLED_S: Final = 600
"""So soon after that the next look comes, when the machines have met again."""
MACHINES: Final = "machines"
_INSTALLS: Final = re.compile(r"onboard|doctor --fix|skills install")
"""What agents may not run on our machines. An installation does the same, and that is up to whoever leads the harness."""
_OF: Final = {"claude": "claudeAgent", "codex": "codex", "antigravity": "antigravity"}
_MODELS: Final = "t3.line_versions"
_QUESTIONS: Final = (late.ASKS, "rules.rules.", f"{_MODELS}.")
"""How the code of a line begins that asks something. All others say that something doesn't work."""


class Line(NamedTuple):
    code: str
    # The part of the harness that it is about (`desk.PARTS`). Without one it is for whoever leads the harness.
    about: str
    text: str
    # The project that it is about, for whoever leads that.
    folder: Path | None = None


def tell() -> None:
    """Of several only one does it, and none in a state folder that somebody has made to try something."""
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
    # A sleeping machine misses deadlines, but the agents' words still have their own dates.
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
    # As if this one had been earlier, for `tell` and for the listener.
    at = now - SOON_S + SETTLED_S if slept else now
    files.atomic_write(
        file, json.dumps({"at": at, "told": told, "noticed": why}).encode()
    )
    if slept:
        for one in (file, listener_cost.folder(config.state) / "hour"):
            with suppress(FileNotFoundError):
                os.utime(one, (now, now - listener_cost.HOUR_S + SETTLED_S))


def _joined(all_: Iterable[Line]) -> dict[str, Line]:
    """One line for each kind, which says of how many it is the first."""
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
    """All that somebody has to do, as it goes onto a desk. What can be put right by itself comes first. No agent hears any of it at
    its start: it is about the harness, a machine or the settings of a project, and not about their work."""
    everywhere.put_right(config)
    rules_bring.put_right(config)
    # New versions of models are judged here. What came of it stands in the doctor's answer.
    radar.model_reminders(config)
    said, at = io.StringIO(), neighbours.name_here(config.state) or os.uname().nodename
    with redirect_stdout(said), redirect_stderr(io.StringIO()):
        onboarding.run("doctor", ["--json"])
    here, since = threads.machine(), time.time() - late.WEEK_S
    open_ = late.said(config).get(here, {}).get("threads", {})
    used = _used([id_ for id_, one in open_.items() if one["last"] > since])
    # The daily text of what was said is one for the whole machine. The doctor looks at it only for a folder.
    kept = [asdict(one) | {"section": MACHINES} for one in onboarding.history_checks()]
    for one in cast(list[dict[str, Any]], [*json.loads(said.getvalue())["checks"], *kept]):  # fmt: skip
        code, step = str(one["code"]), str(one["next"])
        news = code == _MODELS and one["note"]
        if one["state"] not in ("you", "fix") or one["note"] and not news or one["section"] in ("checkout", "workspace"):  # fmt: skip
            continue
        # The vault says that itself, on its own machine and only after an hour.
        if code == "t3.vault":
            continue
        # Nobody misses what belongs to a provider, or to T3, where no open thread has worked with it in the last week.
        of = {_OF[part] for part in code.split(".") if part in _OF}
        if not (of & used if of else used or one["section"] != "t3"):
            continue
        about = "" if code.endswith(".sign_in") or code == late.T3_COMMAND or code.startswith("rules.") else MACHINES  # fmt: skip
        if _INSTALLS.search(step):
            about, step = "", "An installation puts that right."
        if news:
            yield from _found(config, at)
            continue
        if code.startswith((used_up.ACCOUNT, versions.BEHIND)):
            # Every machine knows it, and it isn't about that one. Whoever leads the harness acts on it, so theirs says it.
            whom = who_hears.leads_part(config.state, "")
            if whom and whom[0] == here:
                yield Line(code, "", f"{one['message']} {step}")
            continue
        if code.startswith(late.SILENT):
            # One machine is enough to say it: that where it is read, and not the silent one.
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
    # harness: allow-loop-io once an hour, for the projects that T3 has here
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
    """A line for a desk, with what to do about it at its end, whatever of the rest has to go."""
    room = desk.LETTERS - len(step) - 1
    return f"{text if len(text) <= room else f'{text[: room - 1]}…'} {step}"


def _found(config: paths.HarnessPaths, at: str) -> Iterator[Line]:
    """What came of new versions of models. Each machine tries them by itself, so nobody else knows what this one has found. If several
    have found the same, only the first of them says it, also once it is answered."""
    here, first = threads.machine(), dict[str, tuple[float, str]]()
    for one in desk.world(config.state, here).asks if here else ():
        if one.at > time.time() - version_trials.WEEK:
            said = (one.at, one.sender[0])
            first[one.sender[1]] = min(said, first.get(one.sender[1], said))
    for what, text in version_news.found(version_trials.view(Catalog())).items():
        if first.get(code := _id(f"{_MODELS}.{what}"), (0, here))[1] == here:
            yield Line(code, "", _fits(f"On {at}: {text}", "All of it: `harness roster versions`."))  # fmt: skip


def _id(code: str) -> str:
    """As the other machines take an ID. A project can be called anything, and a line with any other ID is refused there."""

    def quoted(found: re.Match[str]) -> str:
        return "".join(f"%{one:02X}" for one in found[0].encode(errors="replace"))

    return re.sub(r"[^\w.:@=+/-]", quoted, code, flags=re.ASCII)[:300]


def _used(ids: list[str]) -> set[str]:
    """The providers with which these threads have worked."""
    if not ids:
        return set()
    runs = "orchestration_v2_projection_runs"
    columns: dict[str, str] = {"thread_id": "TEXT", "provider_instance_id": "TEXT"}
    index = {f"{runs}_thread_instance_idx": tuple(columns)}
    ask = f"SELECT DISTINCT r.provider_instance_id FROM json_each(?) k CROSS JOIN {runs} r INDEXED BY {runs}_thread_instance_idx ON r.thread_id = k.value"  # fmt: skip
    with t3_runs.table_reader({runs: columns}, index, functions=()) as db:
        # A second account of a provider is called the same, with something behind it.
        return {str(one).split("_")[0] for (one,) in db.execute(ask, (json.dumps(ids),))}  # fmt: skip
