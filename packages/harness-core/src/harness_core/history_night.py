"""Whether the daily text is up to date, who hears it when it is not, and the timers of the nightly run.

`health` is the one answer. It compares what a run wrote down with the clock and needs no timer, so it also notices a
timer that is off and a machine that was. The message to the lead (`report`), the line at session start (`line`) and
`harness doctor` only word it. They hold times, counts and reasons, never a title or a word of any text.
"""

import os
import shlex
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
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
# T3 keeps its messages. Claude deletes a session so long after its last use.
_CLAUDE_KEEPS: Final = timedelta(days=30)

# These say that the settings or the record are damaged. A run stops at them as well. Every other error is the reader's
# own, a sandbox for example, and says nothing about the night.
_DAMAGED: Final = (
    "history_config_invalid",
    "history_state_invalid",
    "history_zone_unset",
    "state_file_invalid",
)
# A finding that was away for so long is news when it is back.
_FORGET: Final = timedelta(days=7)

type State = Literal[
    "off", "running", "good", "look", "late", "died", "failed", "partly", "unknown"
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
        """The text is not kept up. ``look`` is not bad: the text goes on, and a person should look at something."""
        return self.state in _BAD

    @property
    def until(self) -> date | None:
        """The day before which a run must succeed so that nothing is lost."""
        return (self.good + _CLAUDE_KEEPS).date() if self.good else None


def _many(n: int, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _set_up() -> datetime:
    when = paths.resolve().history_toml.stat().st_mtime
    return datetime.fromtimestamp(when, UTC)


def _time(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if value and isinstance(value, str) else None


def health(now: datetime | None = None) -> Health:
    now = datetime.now(UTC) if now is None else now
    try:
        config = history.settings()
        state = history.record(config)
        if state and history.at_work(config):
            return Health("running")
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
        return Health("failed", what, since=now, key=f"failed {exc.code}")

    def shown(when: datetime) -> str:
        return f"{when.astimezone(config.zone):%-d %b %H:%M}"

    good, started = _time(state.get("good")), _time(state.get("started"))
    last = cast(dict[str, Any], state.get("last") or {})
    failed = cast(dict[str, Any], state.get("failed") or {})
    ended, broke = _time(last.get("at")), _time(failed.get("at"))
    over = max(filter(None, (ended, broke)), default=None)

    def bad(name: State, what: str, since: datetime | None, detail: str = "") -> Health:
        good_here = good.astimezone(config.zone) if good else None
        return Health(name, what, good_here, since, f"{name} {detail}".strip())

    if started and (over is None or started > over):
        return bad("died", f"The run of {shown(started)} never finished.", started)
    code = str(failed.get("code"))
    broken = broke is not None and (ended is None or broke > ended)
    if broke and broken and code not in history.BUSY:
        what = f"The run of {shown(broke)} ended with {code}."
        return bad("failed", what, broke, code)
    if missing := last.get("missing"):
        what = f"The run of {shown(ended or now)} ended, but T3 holds more than the text on {_many(missing, 'earlier day')}."
        return bad("partly", what, ended)
    if good is None or now - good > _LATE:
        since = f"since {shown(good)}" if good else "yet"
        if over is None:
            what = "No run has ended yet."
        elif broke and broken:
            what = f"No run was whole {since}. T3 was busy at every try, last {shown(broke)}."
        elif last.get("stopped"):
            days, files = last.get("days_left", 0), last.get("files_left", 0)
            what = f"No run was whole {since}. The last one stopped with {_many(days, 'day')} and {_many(files, 'session file')} left."
        elif good:
            what = f"No run was started {since}. Is the timer on?"
        else:
            what = "No run was whole yet."
        return bad("late", what, good + _LATE if good else _set_up())
    odd = cast(dict[str, int], last.get("unknown") or {})
    found = [
        f"{_many(n, one)} {what}"
        for n, one, what in (
            (last.get("unreadable", 0), "file", "cannot be read or was changed"),
            (
                last.get("broken_rows", 0),
                "row",
                "of T3 or of a session file cannot be read",
            ),
            (sum(odd.values()), "piece", "of an unknown kind"),
        )
        if n
    ]
    if found:
        what = f"The text is up to date, except: {', '.join(found)}."
        kinds = [name for name in ("unreadable", "broken_rows") if last.get(name)]
        kinds += sorted(f"unknown {name}" for name in odd)
        return Health(
            "look", what, good.astimezone(config.zone), ended, "look", tuple(kinds)
        )
    return Health("good", "", good.astimezone(config.zone), key="good")


# --- the message ---------------------------------------------------------------------------------------------------

_DO: Final = "Run `harness history write` and read what it says."
_THREADS: Final = "orchestration_v2_projection_threads"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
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
    if found.bad and found.until:
        lines.append(
            f"- Time: nothing is lost if a run succeeds before {found.until:%-d %b}. T3 keeps its messages. Claude deletes a session 30 days after its last use."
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


def _send(text: str) -> str:
    """Send to the lead on record. Returns why it could not be done, or an empty text."""
    thread, why = _lead(history.settings().report_to)
    if thread is None:
        return why
    if why := _closed(thread):
        return why
    # A question asked in the moment after this look would still take the message. T3 has no send that refuses.
    try:
        done = subprocess.run(
            ["t3", "thread", "send", thread, "-"],
            input=text.encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=90,
        )
    except OSError, subprocess.SubprocessError:
        return "T3 did not take the message"
    return "" if done.returncode == 0 else "T3 did not take the message"


def _notes() -> Path:
    # Not in the folder of the text, which must be empty before the first run.
    return paths.resolve().state / "history-report.json"


def _told() -> dict[str, Any]:
    found = read_state(_notes())
    return cast(dict[str, Any], found) if isinstance(found, dict) else {}


def _away(told: Mapping[str, Any], kind: str, now: datetime) -> bool:
    """Whether a finding of this kind was not there lately, so that it is news."""
    seen = _time(cast(dict[str, Any], told.get("looked") or {}).get(kind))
    return seen is None or now - seen > _FORGET


def _due(found: Health, told: Mapping[str, Any], now: datetime) -> bool:
    if found.state in ("off", "running", "unknown"):
        return False
    if not found.bad:
        # The lead heard of a failed night. That it works again is worth a line.
        return bool(told.get("open")) or any(
            _away(told, kind, now) for kind in found.kinds
        )
    at = _time(told.get("at"))
    if told.get("key") != found.key or not told.get("sent") or at is None:
        return True
    return now - at >= _AGAIN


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
        first = {"at": "", "sent": False, "why": "", "open": False}
        note: dict[str, Any] = {**first, **told}
        if _due(found, told, now):
            why = _send(_text(found, now))
            note |= {"at": stamp, "sent": not why, "why": why}
            if not why:
                note["open"] = found.bad
        seen = dict.fromkeys(found.kinds, stamp) if note["sent"] else {}
        note |= {"key": found.key, "looked": {**(told.get("looked") or {}), **seen}}
        update_state(notes, lambda _: cast(JSON, note))
        return Told(found, note["sent"], note["why"])


def drill() -> str:
    """Send a message that says it is a drill. Returns why it could not be sent, or an empty text."""
    return _send(
        "HISTORY, a report by the machine: this is a DRILL. Nothing is wrong. It shows that a failed night would reach you here."
    )


# --- the line at session start -------------------------------------------------------------------------------------


def line(workspace: Path, thread: str | None, *, now: datetime | None = None) -> str:
    """One line for the brief of a session, or an empty text. It says what this reader has to do, which is nothing for
    everybody but the lead, unless nobody could be told."""
    from harness_core.radar import canonical_workspace

    now = datetime.now(UTC) if now is None else now
    found = health(now)
    if found.state != "unknown" and not found.bad:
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
    told = _told()
    if thread is not None and _lead(project)[0] == thread:
        return f"History: {found.what} You lead: {_DO[0].lower()}{_DO[1:]}"
    if told.get("key") == found.key and told.get("sent"):
        return f"History: {found.what} The lead knows. Nothing for you to do."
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


def timers() -> Literal["none", "old", "off", "ok"]:
    """Whether the timers are there, as this version writes them, and on."""
    present = _present(_folder())
    if not present:
        return "none"
    if _lasting(present) != _lasting(units()):
        return "old"
    names = (f"{_RUN}.timer", f"{_CHECK}.timer")
    answer = _systemctl("is-enabled", *names, check=False).split()
    return "ok" if answer == ["enabled", "enabled"] else "off"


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
