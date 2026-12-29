import argparse
import json
import re
import signal
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from harness_cli.discovery import agent_home
from harness_core import history, history_find, history_night, paths, room
from harness_core.errors import HarnessError
from harness_core.history_days import shown
from harness_core.history_known import UNREADABLE
from harness_core.history_sessions import Homes
from harness_core.history_state import settings

_HINTS = {
    "history_zone_unset": 'Set the time zone that ends your day, for example time_zone = "Europe/Berlin", in history.toml '
    "in the harness's configuration folder. See docs/history.md.",
    "history_config_invalid": "history.toml accepts time_zone (an IANA name), dir (an absolute path), nightly (a time such "
    'as "06:00") and readers (a list of claude, codex, antigravity, shell or any). See docs/history.md.',
    "history_not_for_caller": "This text is not given to this caller, because it can hold private data. Only its owner changes that, "
    "with readers in history.toml. Ask your user what you need to know.",
    "no_scheduler": "The nightly run needs systemd for this user, and it did not answer. With another scheduler call "
    "`harness history write` once a night.",
    "history_not_installed": "The timer calls the installed harness, so set it up with it: ~/.local/bin/harness history nightly --apply",
    "history_unit_foreign": "A file with the name of our timer or its service was not written by this command. Look at it first.",
    "history_timer_on": "The timer could not be switched off, or nobody could say whether it is. Its files are still there. "
    "Look at it: systemctl --user status harness-history.timer",
    "history_run_at_work": "The timer is off, and its files are still there, because a run is at work. Wait for its end, or stop it "
    "with systemctl --user stop harness-history.service. Then remove again.",
    "history_zone_changed": "The text already written ends its days in another time zone. Set time_zone back, or choose a "
    "new dir and write it again.",
    "history_dir_not_empty": "The folder of the text holds other things, or a text by an earlier version. Choose a new or an empty "
    "one with dir in history.toml. Nothing was changed.",
    "history_form_changed": "This text has the form of another version of the harness. Nothing was changed. Use that version, or "
    "choose a new dir and write it again.",
    "history_state_damaged": "state.json in the text's folder is damaged, or something else changed it. It says what must never be "
    "written again, so nothing was written and nothing is shown. Bring back a good copy. If there is none, choose a new dir in "
    "history.toml, name there with `harness history forget` what was forgotten here, and then write the text again.",
    UNREADABLE: "This folder or file cannot be read, so what it holds would be missing without a word. Give its owner the "
    "right to read it, and run the command again. Do not start a new list of secrets for that.",
    "history_first_run": "The first text is not finished yet, so nothing of it is shown yet: a secret can stand in it that "
    "only a later source names. `harness history status` says whether a run is at work. `harness history write` goes on.",
    "history_secrets_lost": "The list of known secrets is missing, damaged or older than the text. So nothing was written and nothing "
    "is shown. Bring back a good copy. If there is none, `harness history write --new-secrets` starts a new "
    "one and reads every source again. What only a source had named that is gone is not known any more.",
    "history_secrets_fit": "The list of known secrets is there and in order, so no new one was started. Nothing was changed.",
    "history_changing": "The text is being updated at this moment. Try again.",
    "history_words_missing": "Give at least one word to look for. Only --owner can go without.",
    "history_source_failed": "T3's file could not be read. Nothing was lost: the next run takes everything.",
    "history_source_busy": "T3's file is busy. Nothing was lost: the next run takes everything.",
    "t3_run_source_missing": "T3's file was not found, or it is not a plain file of this user.",
    "t3_run_schema": "This T3 version stores messages in another shape. Nothing was written, and the text so far is untouched.",
    "state_lock_busy": "Another history run is at work.",
    "history_paused": "Somebody holds the room of this machine, for example a release. The nightly run tries it again.",
}
# The usual exit status for "try again later".
_AGAIN = 75
_LATER = ("history_changing", "history_first_run", "history_paused")
_SNIPPET = 220


def _day(text: str) -> date:
    if m := re.fullmatch(r"(\d{1,5})d", text):
        return datetime.now(UTC).date() - timedelta(int(m[1]))
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "use a number of days such as 30d, or a date such as 2026-01-31"
        ) from None


def _positive(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("use a whole number from 1")
    return int(text)


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="harness history",
        description="Keep what was said in T3, Codex and Claude as plain text, and find it again.",
        allow_abbrev=False,
    )
    actions = parser.add_subparsers(dest="action", required=True)
    write = actions.add_parser(
        "write", help="bring the text up to date", allow_abbrev=False
    )
    write.add_argument(
        "--new-secrets",
        action="store_true",
        help="start a new list of known secrets, because the old one is lost",
    )
    write.add_argument(
        "--gives-way",
        action="store_true",
        help="what the timer calls: begin nothing while somebody holds the room of this machine",
    )
    find = actions.add_parser(
        "find",
        help="find messages that hold every given word",
        description="What was said, word for word, by whom and when. What a project knows or has decided is in its "
        "notes: harness memory find.",
        allow_abbrev=False,
    )
    find.add_argument("words", nargs="*", metavar="WORD", help='quote a "whole phrase"')
    find.add_argument(
        "--owner",
        action="store_true",
        help="only what the owner typed, on all our machines and up to some minutes ago. Without a word: the newest",
    )
    find.add_argument("--since", type=_day, metavar="DAY")
    find.add_argument("--project", metavar="NAME")
    find.add_argument("--limit", type=_positive, default=20)
    status = actions.add_parser(
        "status", help="show the folder, the days it covers and the last run"
    )
    forget = actions.add_parser(
        "forget", help="remove the text of conversations for good", allow_abbrev=False
    )
    forget.add_argument(
        "threads", nargs="+", metavar="THREAD", help="a thread or session id, or a link"
    )
    forget.add_argument(
        "--apply", action="store_true", help="remove it; without this, only list"
    )
    nightly = actions.add_parser(
        "nightly", help="show the timer of the nightly run", allow_abbrev=False
    )
    how = nightly.add_mutually_exclusive_group()
    how.add_argument("--apply", action="store_true", help="write it and switch on")
    how.add_argument("--remove", action="store_true", help="switch off and remove")
    for sub in (write, find, status):
        sub.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def _snippet(text: str, words: Sequence[str], most: int = _SNIPPET) -> str:
    flat = " ".join(text.split())
    low = flat.lower()
    at = min(
        (i for w in words if (i := low.find(" ".join(w.split()).lower())) >= 0),
        default=0,
    )
    start = max(0, at - 60) if len(flat) > most else 0
    cut = flat[start : start + most]
    return ("…" if start else "") + cut + ("…" if start + most < len(flat) else "")


@contextmanager
def _stopping() -> Generator[Callable[[], bool]]:
    """A request to stop ends the run between two steps. A second one ends it at once."""
    asked: list[int] = []

    def ask(number: int, _: object) -> None:
        asked.append(number)
        signal.signal(number, signal.SIG_DFL)

    before = {n: signal.signal(n, ask) for n in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield lambda: bool(asked)
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def _homes() -> Homes:
    home = Path.home()
    return Homes(agent_home(home, "CODEX_HOME"), agent_home(home, "CLAUDE_CONFIG_DIR"))


def _unread(unread: Mapping[str, int], most: int | None = None) -> list[str]:
    """The sources with entries that could not be read, one line each."""
    lines = [f"  {n} in {name}" for name, n in sorted(unread.items())]
    if most is not None and len(lines) > most:
        lines[most:] = [f"  and {len(lines) - most} more: harness history status"]
    return ["Not understood, so a word can be missing:", *lines] if lines else []


def _night(good: object) -> str:
    if not good:
        return "No run has gone well yet, so much can be missing."
    when = datetime.fromisoformat(str(good)).astimezone(settings().zone)
    return f"The text goes up to {when:%-d %b %Y %H:%M}. For later words ask T3: t3_thread_search."


def _write(args: argparse.Namespace) -> int:
    if args.gives_way and room.paused(paths.resolve()):
        raise HarnessError("history_paused")
    if args.new_secrets:
        history.may_begin_a_list()
        print(
            "Starting a new list of known secrets: every thread and session is read again, the text so far stays, and a secret "
            "that only a source named that is gone is not recognized any more.",
            file=sys.stderr,
        )
    with _stopping() as stop:
        report = history.write(_homes(), stop=stop, new_secrets=args.new_secrets)
    if args.json:
        print(json.dumps(asdict(report)))
        return 1 if report.damaged else 0
    print(
        f"{report.sources} threads and sessions. {report.read} had changed and were read, {report.written} files written."
    )
    if report.gone:
        print(f"{report.gone} are no more. Their text stays.")
    if report.alone:
        print(f"{report.alone} were run by T3, which has no thread for them: left out.")
    if report.learned:
        print(
            f"{report.learned} secrets were named for the first time, and stood in {report.cleaned} older files."
        )
    if report.stopped:
        print("Stopped as asked. The next run goes on.")
    for text in _unread(report.unread, 5):
        print(text)
    for name in report.damaged:
        print(f"Changed by something else, left as it is: {name}", file=sys.stderr)
    return 1 if report.damaged else 0


def _find(args: argparse.Namespace) -> int:
    page = history_find.find(
        args.words,
        owner=args.owner,
        since=args.since,
        project=args.project,
        limit=args.limit,
    )
    if args.json:
        hits = [
            {**hit._asdict(), "path": str(hit.path) if hit.path else None}
            for hit in page.hits
        ]
        found = {
            "note": history_find.CONTENT_NOTE,
            "good": page.good,
            "more": page.more,
            "updating": page.updating,
            "asked": page.asked,
        }
        print(json.dumps({**found, "unread": dict(page.unread), "hits": hits}))
        return 0
    print(history_find.CONTENT_NOTE)
    for hit in page.hits:
        print(f"\n{hit.day} {hit.clock}  {hit.who}  {hit.where}")
        if hit.before:
            print(f"  (to: {hit.before})")
        print(f"  {_snippet(hit.text, args.words, 700 if args.owner else _SNIPPET)}")
        at = f"{hit.path}:{hit.line}  " if hit.path else ""
        on = f" on {hit.machine}" if hit.machine else ""
        print(f"  {at}thread {hit.thread}{on}")
        if hit.unread:
            print(
                f"  {hit.unread} entries of this source could not be read. A later word can be among them."
            )
    print()
    if page.more:
        print("There are more. Add a word, --since, --project or --owner, or --limit.")
    elif not page.hits:
        print(
            "Nothing found. That does not prove that nothing was said. What a project knows or has decided: harness memory find."
        )
    if page.asked:
        print("\n".join(page.asked))
        return 0
    print(_night(page.good))
    if page.updating:
        print(
            "The text is being written at this moment, so some of it is newer than the rest. Ask again later."
        )
    for text in _unread(page.unread, 5):
        print(text)
    return 0


def _status(args: argparse.Namespace) -> int:
    state = history_find.status()
    if args.json:
        print(json.dumps(state))
        return 0
    print(f"{state['dir']} ({state['time_zone']})")
    if not (run := state["run"]):
        print("No text yet. Run: harness history write")
        return 0
    if state["days"]:
        print(f"{state['days']} days, {state['first']} to {state['newest']}")
    else:
        print("Nothing was said yet.")
    print(_night(run.get("good")))
    if state["health"]:
        print(state["health"])
    if "sources" in run:
        print(
            f"{run['sources']} threads and sessions, {run['gone']} more that are gone and stay as text, "
            f"{run['alone']} left out because T3 ran them and has no thread. {state['forgotten']} forgotten."
        )
    print(f"{state['remembered_secrets']} secrets are replaced wherever they stand.")
    for text in _unread(state["unread"]):
        print(text)
    for name in state["damaged"]:
        print(f"Changed by something else, left as it is: {name}")
    return 0


def _forget(args: argparse.Namespace) -> int:
    going = history.forget(args.threads, apply=args.apply)
    files, days = len(going.files), len({path.parent for path in going.files})
    if args.apply:
        print(
            f"Removed {files} files on {days} days. These conversations are never written again. T3, Codex and Claude still "
            "have what they had."
        )
        return 0
    print(
        f"{len(going.names)} conversations with {files} files on {days} days would go for good, with their helpers. "
        "Add --apply to do it."
    )
    for name in going.names:
        print(f"  {name}")
    if going.beside:
        print("Forked off in T3, and stays. To forget it too, name it:")
        for name in going.beside:
            print(f"  {name}")
    return 0


def _nightly(args: argparse.Namespace) -> int:
    if args.remove:
        there = history_night.remove()
        print("The timer is off and removed. The text stays." if there else "No timer.")
    elif args.apply:
        history_night.apply()
        print("The nightly run is set. See it with: systemctl --user list-timers")
    else:
        print(history_night.shown())
        print(
            "Nothing was changed. Add --apply to write these files and switch the timer on."
        )
    return 0


_ACTIONS = {
    "write": _write,
    "find": _find,
    "status": _status,
    "forget": _forget,
    "nightly": _nightly,
}


def run(argv: Sequence[str]) -> int:
    args = _parse(argv)
    try:
        return _ACTIONS[args.action](args)
    except HarnessError as exc:
        if exc.code not in _HINTS:
            raise
        print(f"{exc.code}: {_HINTS[exc.code]}", file=sys.stderr)
        if exc.code == UNREADABLE:
            print(f"  {shown(exc.raw_paths[0], settings().root)}", file=sys.stderr)
        return _AGAIN if exc.code in (*history.BUSY, *_LATER) else 1
