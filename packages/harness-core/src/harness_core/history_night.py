"""Whether the daily text is up to date, who hears it when it is not, and the timers of the nightly run.

`health` is the one answer. It needs no timer, so it also notices a timer that is off and a machine that was. Each run has
a number, and the numbers say what came last: a clock can go back. Only how long ago the last whole run was needs the
clock. The message to the lead (`report`), the line at session start (`line`) and `harness doctor` only word it. They
hold times, counts and reasons, never a title or a word of any text.
"""

import os
import shlex
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, cast

from harness_core import history, paths, t3_runs
from harness_core.errors import HarnessError
from harness_core.files import (
    JSON,
    atomic_write,
    exclusive_lock,
    read_state,
    update_state,
)
from harness_core.installation import runs_from_installed

__all__ = [
    "Health",
    "Told",
    "apply",
    "drill",
    "health",
    "line",
    "remove",
    "report",
    "timers",
    "units",
]

# One night and the time its retries take.
_LATE: Final = timedelta(hours=26)
_AGAIN: Final = timedelta(hours=24)
# The check runs every six hours. A failure that is older and was told to nobody means that the checks stopped too.
_CHECKED: Final = timedelta(hours=8)
# T3 lets a message wait until the turn of its thread ends. One that waits longer than this has reached nobody.
_WAITED: Final = timedelta(hours=3)
# Two clocks, or one that is set right, differ by less. A time further ahead is wrong.
_AHEAD: Final = timedelta(minutes=10)

# These say that the settings or the record are damaged. A run stops at them as well. Every other error is the reader's
# own, a sandbox for example, and says nothing about the night.
_DAMAGED: Final = (
    "history_config_invalid",
    "history_record_damaged",
    "history_state_invalid",
    "history_zone_unset",
    "state_file_invalid",
)
# A finding that was away for so long is news when it is back.
_FORGET: Final = timedelta(days=7)

type State = Literal[
    "off",
    "running",
    "good",
    "look",
    "stopped",
    "late",
    "died",
    "failed",
    "partly",
    "unknown",
]
_BAD: Final = ("late", "died", "failed", "partly")


class Health(NamedTuple):
    state: State
    what: str = ""
    good: datetime | None = None
    since: datetime | None = None
    key: str = ""
    # What a finding is about, without its numbers, which change from night to night.
    kinds: tuple[str, ...] = ()

    @property
    def bad(self) -> bool:
        """The text is not kept up. ``look`` is not bad: the text goes on, and a person should look at something. Nor is
        ``stopped``: somebody ended the last run, and the next one goes on."""
        return self.state in _BAD


def _many(n: int, what: str, several: str = "") -> str:
    return f"{n} {what}" if n == 1 else f"{n} {several or what + 's'}"


def _set_up() -> datetime:
    when = paths.resolve().history_toml.stat().st_mtime
    return datetime.fromtimestamp(when, UTC)


def _time(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if value and isinstance(value, str) else None


class _Run(NamedTuple):
    number: int
    at: datetime
    said: dict[str, Any]


def _run(state: Mapping[str, Any], name: str) -> _Run | None:
    """What the record says of one run. A record that this version cannot understand is damaged, never a guess."""
    raw = state.get(name)
    if raw is None:
        return None
    try:
        said: dict[str, Any] = (
            {"run": state["run"], "at": raw} if name == "started" else dict(raw)
        )
        at = datetime.fromisoformat(said["at"])
        if at.tzinfo is None or type(said["run"]) is not int:
            raise ValueError
        unknown = said.setdefault("unknown", {})
        counts = [said.get(k, 0) for k in _COUNTS]
        if any(type(n) is not int for n in (*counts, *dict(unknown).values())):
            raise ValueError
        return _Run(said["run"], at, said)
    except KeyError, TypeError, ValueError:
        raise HarnessError("history_record_damaged") from None


_COUNTS: Final = ("behind", "left", "unreadable", "broken_rows", "wrong")


def health(now: datetime | None = None) -> Health:
    now = datetime.now(UTC) if now is None else now
    try:
        config = history.settings()
        state = history.record(config)
        if state and history.at_work(config):
            return Health("running")
        started, last, failed, good = (
            _run(state, name) for name in ("started", "last", "failed", "good")
        )
    except HarnessError as exc:
        if (
            exc.code == "history_zone_unset"
            and not paths.resolve().history_toml.exists()
        ):
            return Health("off")
        if exc.code not in _DAMAGED:
            what = f"The record of the nightly run cannot be read from here: {exc.code}. This says nothing about the night."
            return Health("unknown", what)
        what = f"The nightly run cannot start: {exc.code}."
        if exc.code == "history_record_damaged":
            what = "The record of the nightly run is damaged, so nobody can say how the night was. A new run writes it again."
        return Health("failed", what, since=now, key=f"failed {exc.code}")

    def shown(when: datetime) -> str:
        return f"{when.astimezone(config.zone):%-d %b %H:%M}"

    whole = good.at.astimezone(config.zone) if good else None

    def bad(name: State, what: str, since: datetime | None, detail: str = "") -> Health:
        return Health(name, what, whole, since, f"{name} {detail}".strip())

    ended = [run for run in (last, failed) if run]
    over = max(ended, key=lambda run: run.number, default=None)
    if started and (over is None or started.number > over.number):
        return bad(
            "died", f"The run of {shown(started.at)} never finished.", started.at
        )
    broke = failed if failed and failed is over else None
    code = str(broke.said.get("code")) if broke else ""
    if broke and code not in history.BUSY:
        what = f"The run of {shown(broke.at)} ended with {code}."
        return bad("failed", what, broke.at, code)
    stopped = last is not None and last is over and bool(last.said.get("stopped"))
    if last and not last.said.get("stopped") and (behind := last.said.get("behind")):
        what = f"The run of {shown(last.at)} ended, but {_many(behind, 'thread or session', 'threads or sessions')} are not in the text as they are now."
        return bad("partly", what, last.at)
    left = f"with {last.said.get('left', 0)} threads or sessions left" if last else ""
    if good and good.at - now > _AHEAD:
        what = f"The last whole run is dated {shown(good.at)}, which is still to come. A clock was wrong, so nobody can say how old the text is."
        return bad("late", what, now, "clock")
    if good is None or now - good.at > _LATE:
        since = f"since {shown(good.at)}" if good else "yet"
        if over is None:
            what = "No run has ended yet."
        elif broke:
            what = f"No run was whole {since}. T3 was busy at every try, last {shown(broke.at)}."
        elif stopped:
            what = f"No run was whole {since}. The last one was stopped {left}."
        elif good:
            what = f"No run was started {since}. Is the timer on?"
        else:
            what = "No run was whole yet."
        return bad("late", what, good.at + _LATE if good else _set_up())
    if last and stopped:
        what = f"The run of {shown(last.at)} was stopped {left}. The next one goes on."
        return Health("stopped", what, whole, last.at, "stopped")
    said: dict[str, Any] = last.said if last else {}
    odd = cast(dict[str, int], said.get("unknown", {}))
    found = [
        f"{_many(n, one)} {what}"
        for n, one, what in (
            (said.get("unreadable", 0), "file", "cannot be read or was changed"),
            (
                said.get("broken_rows", 0),
                "row",
                "of T3 or of a session file cannot be read",
            ),
            (sum(odd.values()), "piece", "of an unknown kind"),
            (
                said.get("wrong", 0),
                "text",
                "was not what its source holds, although nothing said so, and was written again",
            ),
        )
        if n
    ]
    if found:
        what = f"The text is up to date, except: {', '.join(found)}."
        kinds = [k for k in ("unreadable", "broken_rows", "wrong") if said.get(k)]
        kinds += sorted(f"unknown {name}" for name in odd)
        return Health(
            "look", what, whole, last.at if last else None, "look", tuple(kinds)
        )
    return Health("good", "", whole, key="good")


# --- the message ---------------------------------------------------------------------------------------------------

_DO: Final = "Run `harness history write` and read what it says."
_THREADS: Final = "orchestration_v2_projection_threads"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_RUNS: Final = "orchestration_v2_projection_runs"
_STATUS: Final[dict[str, dict[str, str]]] = {
    _RUNS: dict.fromkeys(("run_id", "status"), "TEXT")
}
_COLUMNS: Final[dict[str, dict[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "deleted_at", "payload_json"), "TEXT"),
    _REQUESTS: dict.fromkeys(("thread_id", "kind", "status"), "TEXT"),
}


class Told(NamedTuple):
    """What a report did: whether the lead has the message, and else why nobody could be told."""

    health: Health
    sent: bool
    why: str = ""


def _text(found: Health, now: datetime) -> str:
    if found.state == "good":
        return f"HISTORY, a report by the machine: the daily text is whole again. Last run: {found.good:%-d %b %H:%M}. Nothing to do."
    lines = [
        "HISTORY, a report by the machine, not by an agent: "
        + (
            "the daily text is not kept up."
            if found.bad
            else "something in the daily text needs a look."
        ),
        f"- What: {found.what}",
    ]
    if found.good:
        hours = int((now - found.good) / timedelta(hours=1))
        lines.append(
            f"- Last whole run: {found.good:%-d %b %H:%M}, {_many(hours, 'hour')} ago."
        )
    lines.append(f"- Do: {_DO}")
    if found.bad:
        lines.append(
            "- Time: T3, Codex and Claude delete old threads and sessions on their own. What they delete before the next whole run is lost."
        )
    if found.bad:
        lines.append("This is said once, then once a day while it lasts.")
    return "\n".join(lines)


def _lead(project: Path | None) -> tuple[str | None, str]:
    """The T3 thread of the lead on record, or why there is none."""
    from harness_core.coordination.store import Store

    if project is None:
        return None, "report_to is not set in history.toml"
    try:
        with Store(paths.resolve(), project).open() as db:
            row = db.execute(
                "SELECT r.thread FROM project p LEFT JOIN routes r ON r.actor=p.lead"
            ).fetchone()
    except OSError, HarnessError, sqlite3.Error:
        return (
            None,
            "the project named in history.toml has no project record that can be read",
        )
    return (
        (row[0], "") if row and row[0] else (None, "the lead has no thread on record")
    )


def _closed(thread: str) -> str:
    """Why nothing may be sent to this thread now, or an empty text. A message wakes a thread that has ended. And
    `t3 thread send` answers the question a thread waits on with the message instead of sending it."""
    try:
        with t3_runs.table_reader(_COLUMNS, {}, functions=("json_extract",)) as db:
            row = db.execute(
                f"""SELECT deleted_at IS NOT NULL,
                           json_extract(payload_json,'$.archivedAt') IS NOT NULL,
                           json_extract(payload_json,'$.settledAt') IS NOT NULL,
                           EXISTS(SELECT 1 FROM {_REQUESTS} r WHERE r.thread_id=t.thread_id AND r.kind='user_input' AND r.status='pending')
                      FROM {_THREADS} t WHERE thread_id=?1""",
                (thread,),
            ).fetchone()
    except OSError, HarnessError, sqlite3.Error:
        return "T3's file cannot be read"
    if row is None:
        return "the thread of the lead on record is not in T3"
    for closed, name in zip(row[:3], ("deleted", "archived", "settled"), strict=True):
        if closed:
            return f"the thread of the lead on record is {name}"
    return "the lead waits for an answer to a question" if row[3] else ""


def _waits(run: object) -> bool:
    """Whether the turn that T3 made for our message has not begun. T3 holds the queue of a thread whose last turn
    failed or ran into a limit, until a person writes there."""
    try:
        with t3_runs.table_reader(_STATUS, {}, functions=()) as db:
            row = db.execute(
                f"SELECT status='queued' FROM {_RUNS} WHERE run_id=?1", (run,)
            ).fetchone()
    except OSError, HarnessError, sqlite3.Error:
        return False
    return bool(row and row[0])


class _Sent(NamedTuple):
    """T3's turn for the message, or why nobody could be told."""

    run: str = ""
    why: str = ""


def _send(text: str, name: str) -> _Sent:
    """Send to the lead on record. ``name`` names this message, so that a second try after an uncertain one never becomes
    a second message.

    `t3 thread send` would answer a question that the thread waits on. The harness's own bridge puts the message in the
    thread's queue, which never reaches a question, whenever that is asked. One limit stays: a thread that is settled in
    the moment after the look above is woken."""
    from harness_core.coordination import delivery
    from harness_core.coordination.store import Store

    project = history.settings().report_to
    thread, why = _lead(project)
    if thread is None or project is None:
        return _Sent(why=why)
    if why := _closed(thread):
        return _Sent(why=why)
    try:
        store = Store(paths.resolve(), project)
        bound = read_state(delivery.team_binding(store))
        if not isinstance(bound, dict) or not bound:
            return _Sent(
                why="the harness's bridge to T3 is not set up for this project"
            )
        where = str(bound.get("projectId"))
        notice = {"threadId": thread, "batch": name, "text": text}
        answer = delivery.client(store, where)(
            {
                "projectId": where,
                "inspect": False,
                "queue": True,
                "notices": [notice],
            }
        )
        item = answer["items"][0]
        done, run = item["delivery"], str(item.get("runId") or "")
    except (
        HarnessError,
        LookupError,
        OSError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        return _Sent(why=_NOT_TAKEN)
    taken = done in ("queued", "started", "steered")
    return _Sent(run) if taken else _Sent(why=_NOT_TAKEN)


_NOT_TAKEN: Final = "T3 did not take the message"
_WAITING: Final = "the last message still waits in the queue of the lead's thread"


def _notes() -> Path:
    # Not in the folder of the text, which must be empty before the first run.
    return paths.resolve().state / "history-report.json"


def _told() -> dict[str, Any]:
    found = read_state(_notes())
    return cast(dict[str, Any], found) if isinstance(found, dict) else {}


def _away(told: Mapping[str, Any], kind: str, now: datetime) -> bool:
    """Whether a finding of this kind was not there lately, so that it is news."""
    seen = _time(cast(dict[str, Any], told.get("looked") or {}).get(kind))
    return seen is None or not -_AHEAD <= now - seen <= _FORGET


def _due(found: Health, told: Mapping[str, Any], now: datetime) -> bool:
    if found.state in ("off", "running", "stopped", "unknown"):
        return False
    if not found.bad:
        # The lead heard of a failed night. That it works again is worth a line.
        return bool(told.get("open")) or any(
            _away(told, kind, now) for kind in found.kinds
        )
    at = _time(told.get("at"))
    if told.get("key") != found.key or not told.get("sent") or at is None:
        return True
    # A time that is still to come was written by a wrong clock. It must not silence anything.
    return not -_AHEAD <= now - at < _AGAIN


def _heard(told: dict[str, Any], now: datetime) -> dict[str, Any]:
    """The note, with what became of the last message. T3 took it, which is not yet that somebody read it."""
    at = _time(told.get("at"))
    if at is None or not told.get("run") or now - at < _WAITED:
        return told
    if _waits(told["run"]):
        return told | {"sent": False, "why": _WAITING}
    return told | {"sent": True, "why": "", "run": ""}


def report(*, send: bool, now: datetime | None = None) -> Told:
    """The answer, and with ``send`` a message to the lead if it is due: at once for something new, then once a day."""
    now = datetime.now(UTC) if now is None else now
    found = health(now)
    if not send or found.state in ("off", "unknown"):
        return Told(found, False)
    notes = _notes()
    notes.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive_lock(notes.with_name(".history-report.lock"), timeout_s=120):
        told = _told()
        if found.state == "running":
            return Told(found, bool(told.get("sent")), str(told.get("why", "")))
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        first = {"at": "", "sent": False, "why": "", "open": False, "run": ""}
        told = _heard(told, now)
        note: dict[str, Any] = {**first, **told}
        # A second message behind one that waits would tell nobody either.
        if note["why"] != _WAITING and _due(found, told, now):
            count = cast(int, note.get("count", 0))
            run, why = _send(_text(found, now), f"history report {count} {found.key}")
            note |= {"at": stamp, "sent": not why, "why": why, "run": run}
            if not why:
                note |= {"open": found.bad, "count": count + 1}
        seen = dict.fromkeys(found.kinds, stamp) if note["sent"] else {}
        note |= {"key": found.key, "looked": {**(told.get("looked") or {}), **seen}}
        update_state(notes, lambda _: cast(JSON, note))
        return Told(found, note["sent"], note["why"])


def drill() -> str:
    """Send a message that says it is a drill. Returns why it could not be sent, or an empty text."""
    return _send(
        "HISTORY, a report by the machine: this is a DRILL. Nothing is wrong. It shows that a failed night would reach you here.",
        f"history drill {datetime.now(UTC).isoformat()}",
    ).why


# --- the line at session start -------------------------------------------------------------------------------------


def line(workspace: Path, thread: str | None, *, now: datetime | None = None) -> str:
    """One line for the brief of a session, or an empty text. It says what this reader has to do, which is nothing for
    everybody but the lead, unless nobody could be told."""
    from harness_core.radar import canonical_workspace

    now = datetime.now(UTC) if now is None else now
    found = health(now)
    # A finding is said here only if it did not reach the lead: without a timer nobody else would say it.
    told = _told()
    lost = any(_away(told, kind, now) for kind in found.kinds)
    if found.state != "unknown" and not found.bad and not lost:
        return ""
    try:
        project = history.settings().report_to
    except HarnessError:
        project = None
    if project and canonical_workspace(workspace) != project.resolve():
        return ""
    if found.state == "unknown":
        return f"History: {found.what} If other sessions say so too, tell the owner."
    if project is None:
        return f"History: {found.what} {_DO}"
    # What the last report wrote down, and not what this session can find out: it may have the right to read alone.
    if thread is not None and _lead(project)[0] == thread:
        return f"History: {found.what} You lead: {_DO[0].lower()}{_DO[1:]}"
    if found.bad and told.get("key") == found.key and told.get("sent"):
        return f"History: {found.what} The lead has a message about it. Nothing for you to do."
    if told.get("key") == found.key and told.get("why"):
        return f"History: {found.what} Nobody could be told, because {told['why']}. Tell the owner."
    if found.since is None or now - found.since > _CHECKED:
        return f"History: {found.what} Nobody was told, so the checks stopped too. Tell the owner."
    return f"History: {found.what} The lead is told at the next check. Nothing for you to do."


# --- the timers ----------------------------------------------------------------------------------------------------

_RUN: Final = "harness-history"
_CHECK: Final = "harness-history-report"
_MARK: Final = "# Written by `harness history nightly`. A change here is overwritten."
# Folders that a program looks for under another name, with the place it takes by itself.
_PASSED_ON: Final = {
    "CLAUDE_CONFIG_DIR": ".claude",
    "CODEX_HOME": ".codex",
    "T3CODE_HOME": ".t3",
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_STATE_HOME": ".local/state",
}


def _quoted(value: str) -> str:
    for old, new in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        value = value.replace(old, new)
    return f'"{value}"'


def units() -> dict[str, str]:
    """The two timers and their services. They call the installed program, so an update needs no new files."""
    config, settings = paths.resolve(), history.settings()
    harness = config.home / ".local/bin/harness"
    found = (shutil.which(name) for name in ("t3", "node", "rg"))
    folders = [str(harness.parent), *(str(Path(p).parent) for p in found if p)]
    search = ":".join(dict.fromkeys([*folders, "/usr/local/bin", "/usr/bin", "/bin"]))
    env = {"PATH": search}
    env |= {
        name: value
        for name, usual in _PASSED_ON.items()
        if (value := os.environ.get(name)) and Path(value) != config.home / usual
    }
    given = "".join(f"Environment={_quoted(f'{k}={v}')}\n" for k, v in env.items())
    hour, minute, zone = settings.nightly.hour, settings.nightly.minute, settings.zone
    checks = ",".join(
        f"{h:02d}" for h in sorted((hour + n) % 24 for n in (3, 9, 15, 21))
    )

    def service(name: str, unit: str, command: str, limits: str) -> str:
        return (
            f"{_MARK}\n[Unit]\nDescription={name}\n{unit}\n[Service]\nType=oneshot\n"
            f"ExecStart={_quoted(str(harness))} {command}\n{given}Nice=19\nIOSchedulingClass=idle\n{limits}"
        )

    def timer(name: str, when: str) -> str:
        return (
            f"{_MARK}\n[Unit]\nDescription={name}\n\n[Timer]\nOnCalendar=*-*-* {when} {zone.key}\n"
            "Persistent=true\n\n[Install]\nWantedBy=timers.target\n"
        )

    return {
        f"{_RUN}.service": service(
            "Harness: write the daily text",
            f"OnSuccess={_CHECK}.service\nOnFailure={_CHECK}.service\n"
            "# A busy source ends the run with 75: again after 20 minutes, three times. A report is asked for after\n"
            "# each try, and says nothing while the last whole run is recent.\n"
            "StartLimitIntervalSec=12h\nStartLimitBurst=4\n",
            "history write",
            # 1 is a run that ended with something to look at, 2 a wrong command. Neither gets better by itself.
            "CPUWeight=1\nMemoryMax=4G\nTimeoutStartSec=2h\nTimeoutStopSec=3min\n"
            "Restart=on-failure\nRestartSec=20min\nRestartPreventExitStatus=1 2\n",
        ),
        f"{_RUN}.timer": timer(
            "Harness: write the daily text every night", f"{hour:02d}:{minute:02d}:00"
        ),
        f"{_CHECK}.service": service(
            "Harness: tell the lead if the daily text is not kept up",
            "",
            "history report --send",
            "TimeoutStartSec=5min\n",
        ),
        f"{_CHECK}.timer": timer(
            "Harness: is the daily text kept up?", f"{checks}:{minute:02d}:00"
        ),
    }


def _folder() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(paths.resolve().home / ".config")
    return Path(base) / "systemd" / "user"


def _systemctl(*argv: str, check: bool = True) -> str:
    env = {**os.environ}
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        done = subprocess.run(
            ["systemctl", "--user", *argv],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except OSError, subprocess.SubprocessError:
        raise HarnessError("history_no_scheduler") from None
    if check and done.returncode:
        raise HarnessError("history_no_scheduler", detail={"step": argv[0]})
    return done.stdout


def _present(folder: Path) -> dict[str, str]:
    """Our files that are there. A file of the same name that we did not write is never touched."""
    found: dict[str, str] = {}
    for name in units():
        try:
            text = (folder / name).read_text()
        except FileNotFoundError:
            continue
        if not text.startswith(_MARK):
            raise HarnessError("history_unit_foreign", paths=[folder / name])
        found[name] = text
    return found


def _lasting(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Without the lines about the terminal in which they were written."""
    return {
        name: [x for x in text.splitlines() if not x.startswith("Environment=")]
        for name, text in files.items()
    }


def _folders(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Where each service looks for its sources and its text, if it is not the usual place. The search path does not count."""
    return {
        name: sorted(
            x
            for x in text.splitlines()
            if x.startswith("Environment=") and not x.startswith('Environment="PATH=')
        )
        for name, text in files.items()
    }


def timers() -> Literal["none", "old", "elsewhere", "off", "ok"]:
    """Whether the timers are there as this version writes them, look where this session looks, and wait for their time."""
    present, wanted = _present(_folder()), units()
    if not present:
        return "none"
    if _lasting(present) != _lasting(wanted):
        return "old"
    if _folders(present) != _folders(wanted):
        return "elsewhere"
    names = (f"{_RUN}.timer", f"{_CHECK}.timer")
    # A timer can be enabled for the next start of the machine and still not run now.
    for ask, good in (("is-enabled", "enabled"), ("is-active", "active")):
        if _systemctl(ask, *names, check=False).split() != [good, good]:
            return "off"
    return "ok"


def apply() -> None:
    """Write the timers and switch them on. Again changes nothing."""
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise HarnessError("history_not_installed")
    folder, wanted = _folder(), units()
    present = _present(folder)
    _systemctl("--version")
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in wanted.items():
        if present.get(name) != text:
            atomic_write(folder / name, text.encode(), mode=0o644)
    _systemctl("daemon-reload")
    _systemctl("enable", "--now", f"{_RUN}.timer", f"{_CHECK}.timer")


def remove() -> None:
    folder = _folder()
    present = _present(folder)
    if not present:
        return
    _systemctl("disable", "--now", f"{_RUN}.timer", f"{_CHECK}.timer", check=False)
    for name in present:
        # harness: allow-private-unlink These four files carry our mark, which was read just before.
        (folder / name).unlink(missing_ok=True)
    _systemctl("daemon-reload")


def shown() -> str:
    return "\n".join(
        f"# {shlex.quote(str(_folder() / name))}\n{text}"
        for name, text in units().items()
    )
