"""Keep what was said in T3, Codex and Claude as plain text, and find it again."""

import argparse
import json
import re
import signal
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from harness_cli.discovery import agent_home
from harness_core import history, history_night
from harness_core.errors import HarnessError
from harness_core.history_sessions import Homes

_HINTS = {
    "history_zone_unset": 'Set the time zone that ends your day, for example time_zone = "Europe/Berlin", in history.toml '
    "in the harness's configuration folder. See docs/history.md.",
    "history_config_invalid": "history.toml accepts time_zone (an IANA name), dir and report_to (absolute paths) and "
    'nightly (a time such as "06:00"). See docs/history.md.',
    "history_no_scheduler": "The nightly run needs systemd for this user, and it did not answer. With another scheduler call "
    "`harness history write` once a night and `harness history report --send` a few times a day.",
    "history_not_installed": "Timers call the installed harness, so set them up with it: ~/.local/bin/harness history nightly --apply",
    "history_unit_foreign": "A file with the name of one of our timers was not written by this command. Look at it first.",
    "history_zone_changed": "The text already written ends its days in another time zone. Set time_zone back, or choose a "
    "new dir and write it again.",
    "history_dir_not_empty": "The folder named by dir in history.toml holds other things. Choose a new or an empty one.",
    "history_form_changed": "This text was written by an earlier version in another form. Choose a new dir and write it again, "
    "or move the old folder away. Nothing was changed.",
    "history_inventory_invalid": "The inventory sources.json in the text's folder is damaged. Nothing was changed. Move it away: "
    "then every source is read again, and no text is lost.",
    "history_state_invalid": "A file with the state of the text's folder is damaged. Nothing was changed. Look at it first.",
    "history_file_unreadable": "A text that has to change is not as it was written. Nothing in it was changed.",
    "history_known_invalid": "The file fingerprints.json in the text's folder is damaged. Nothing was written. Move it away to "
    "start a new one: secrets already replaced stay replaced, and later ones are learned again.",
    "history_since_invalid": "--since lies in the future.",
    "history_words_missing": "Give at least one word to look for.",
    "history_source_busy": "T3's file is busy. Nothing was lost: the next run covers the same days.",
    "t3_run_source_missing": "T3's file was not found, or it is not a plain file of this user.",
    "t3_run_schema": "This T3 version stores messages in another shape. Nothing was written, and the text so far is untouched.",
    "state_lock_busy": "Another history run is at work.",
}
# The usual exit status for "try again later".
_AGAIN = 75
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
        prog="harness history", description=__doc__, allow_abbrev=False
    )
    actions = parser.add_subparsers(dest="action", required=True)
    write = actions.add_parser(
        "write", help="write what is new or changed", allow_abbrev=False
    )
    write.add_argument(
        "--since",
        type=_day,
        metavar="DAY",
        help="read every source again whose text reaches that day: 30d or 2026-01-31",
    )
    check = actions.add_parser(
        "check",
        help="write what is new, then compare every piece with its source",
        allow_abbrev=False,
    )
    find = actions.add_parser(
        "find",
        help="find messages that hold every given word",
        description="What was said, word for word, by whom and when. What a project knows or has decided is in its "
        "notes: harness memory find.",
        allow_abbrev=False,
    )
    find.add_argument("words", nargs="+", metavar="WORD", help='quote a "whole phrase"')
    find.add_argument("--owner", action="store_true", help="only what the owner typed")
    find.add_argument("--since", type=_day, metavar="DAY")
    find.add_argument("--project", metavar="NAME")
    find.add_argument("--limit", type=_positive, default=20)
    status = actions.add_parser(
        "status", help="show the folder, the days it covers and the last run"
    )
    forget = actions.add_parser(
        "forget", help="remove one thread's text for good", allow_abbrev=False
    )
    forget.add_argument("thread", metavar="THREAD", help="a thread id or link")
    forget.add_argument(
        "--apply", action="store_true", help="remove it; without this, only list"
    )
    report = actions.add_parser(
        "report", help="is the text kept up, and does the lead know", allow_abbrev=False
    )
    how = report.add_mutually_exclusive_group()
    how.add_argument("--send", action="store_true", help="tell the lead if it is due")
    how.add_argument("--drill", action="store_true", help="send a message marked DRILL")
    nightly = actions.add_parser(
        "nightly", help="show the timers of the nightly run", allow_abbrev=False
    )
    how = nightly.add_mutually_exclusive_group()
    how.add_argument("--apply", action="store_true", help="write them and switch on")
    how.add_argument("--remove", action="store_true", help="switch off and remove")
    for sub in (write, check, find, status, report):
        sub.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def _snippet(text: str, words: Sequence[str]) -> str:
    flat = " ".join(text.split())
    low = flat.lower()
    at = min(
        (i for w in words if (i := low.find(" ".join(w.split()).lower())) >= 0),
        default=0,
    )
    start = max(0, at - 60) if len(flat) > _SNIPPET else 0
    cut = flat[start : start + _SNIPPET]
    return ("…" if start else "") + cut + ("…" if start + _SNIPPET < len(flat) else "")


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


def _tally(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{n} {what}" for what, n in sorted(counts.items()))


def _write(args: argparse.Namespace) -> int:
    home = Path.home()
    homes = Homes(agent_home(home, "CODEX_HOME"), agent_home(home, "CLAUDE_CONFIG_DIR"))
    with _stopping() as stop:
        if args.action == "check":
            report = history.write(homes=homes, stop=stop, check=1)
        else:
            report = history.write(since=args.since, homes=homes, stop=stop)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": report.ok,
                    "whole": report.whole,
                    "stopped": report.stopped,
                    "sources": report.sources,
                    "read": report.read,
                    "left": report.left,
                    "behind": report.behind,
                    "pieces": report.pieces,
                    "written": report.written,
                    "gone": report.gone,
                    "unfinished": report.unfinished,
                    "broken_rows": report.broken_rows,
                    "unknown": report.unknown,
                    "unreadable": [str(p) for p in report.unreadable],
                    "checked": report.checked,
                    "wrong": report.wrong,
                    "secrets": report.secrets,
                    "learned": report.learned,
                    "cleaned": report.cleaned,
                    "cleaned_days": report.cleaned_days,
                    "sessions": report.sessions,
                    "prompts": report.prompts,
                }
            )
        )
        return 1 if report.odd else 0
    print(
        f"{report.sources} threads and sessions. {report.read} had changed, with {report.pieces} pieces: {report.written} files written."
    )
    for what, counts in (
        ("session files", report.sessions),
        ("typed prompts", report.prompts),
    ):
        if counts:
            print(f"{sum(counts.values())} {what}: {_tally(counts)}.")
    if report.stopped:
        print(
            f"Stopped as asked, with {report.left} threads or session files left. The next run goes on."
        )
    if report.secrets:
        print(f"Secrets replaced: {_tally(report.secrets)}.")
    if report.learned:
        print(f"Secrets named for the first time: {report.learned}.")
    if report.cleaned:
        print(
            f"Secrets known by now were replaced in {report.cleaned} older pieces on {report.cleaned_days} days."
        )
    if report.gone:
        print(
            f"{report.gone} pieces are no longer in their source. They stay in the text."
        )
    if report.unfinished:
        print(
            f"{report.unfinished} messages are still being written. They are in the text as they are."
        )
    if report.checked:
        print(f"{report.checked} threads and sessions compared piece by piece.")
    for name in report.wrong:
        print(
            f"The text was not what its source holds, although nothing said so. It was written again: {name}",
            file=sys.stderr,
        )
    for path in report.unreadable:
        print(f"Cannot be read, left as it is: {path}", file=sys.stderr)
    if report.broken_rows:
        print(
            f"{report.broken_rows} rows of T3 or lines of session files cannot be read.",
            file=sys.stderr,
        )
    if report.behind and not report.stopped:
        print(
            f"{report.behind} threads or sessions are not in the text as they are now.",
            file=sys.stderr,
        )
    for kind, n in sorted(report.unknown.items()):
        print(
            f"There are {n} pieces of a kind this version does not know: {kind}. They are not in the text.",
            file=sys.stderr,
        )
    return 1 if report.odd else 0


def _find(args: argparse.Namespace) -> int:
    page = history.find(
        args.words,
        owner=args.owner,
        since=args.since,
        project=args.project,
        limit=args.limit,
    )
    if args.json:
        hits = [{**hit._asdict(), "path": str(hit.path)} for hit in page.hits]
        print(
            json.dumps({"note": history.CONTENT_NOTE, "more": page.more, "hits": hits})
        )
        return 0
    print(history.CONTENT_NOTE)
    for hit in page.hits:
        print(f"\n{hit.day} {hit.clock}  {hit.who}  {hit.where}")
        print(f"  {_snippet(hit.text, args.words)}")
        print(f"  {hit.path}:{hit.line}  thread {hit.thread}")
    if page.more:
        print(
            "\nThere are more. Add a word, --since, --project or --owner, or raise --limit."
        )
    elif not page.hits:
        span = f"{page.days[0]} to {page.days[-1]}" if page.days else "no days yet"
        print(
            f"\nNothing found in the text ({span}). For the last hours ask T3 itself: t3_thread_search. "
            "What a project knows or has decided: harness memory find."
        )
    return 0


def _status(args: argparse.Namespace) -> int:
    state = history.status()
    if args.json:
        print(json.dumps(state))
        return 0
    print(f"{state['dir']} ({state['time_zone']})")
    if not state["days"]:
        print("No text yet. Run: harness history write")
        return 0
    print(f"{state['days']} days, {state['first']} to {state['newest']}")
    if last := state["last"]:
        print(
            f"Last run {last['at']}: {last['sources']} threads and sessions, {last['read']} read, {last['behind']} not done, "
            f"{last['unreadable']} unreadable files, {last['broken_rows']} unreadable rows, {sum(last['unknown'].values())} of an unknown kind."
        )
    if state["gone"]:
        print(
            f"{state['gone']} threads and sessions are only in this text. Their source is gone."
        )
    if state["behind"]:
        print(
            f"{state['behind']} threads of T3 have changed since. The next run takes them."
        )
    if state["remembered_secrets"]:
        print(
            f"{state['remembered_secrets']} secrets are remembered by fingerprint and replaced wherever they stand."
        )
    return 0


def _forget(args: argparse.Namespace) -> int:
    found = history.forget(args.thread, apply=args.apply)
    for path in found:
        print(path)
    if args.apply:
        print(f"Removed {len(found)} files. This thread is never written again.")
    else:
        print(f"{len(found)} files would be removed for good. Add --apply to do it.")
    return 0


def _report(args: argparse.Namespace) -> int:
    if args.drill:
        why = history_night.drill()
        print(f"Not sent: {why}." if why else "The lead has the drill message.")
        return 1 if why else 0
    told = history_night.report(send=args.send)
    found = told.health
    if args.json:
        good = found.good and found.good.isoformat()
        shown = {"state": found.state, "what": found.what, "last_whole_run": good}
        print(json.dumps({**shown, "told": told.sent, "why_not": told.why}))
    else:
        still = {"good": "is up to date", "running": "is being written now"}
        print(
            found.what or f"The daily text {still.get(found.state, 'is not set up')}."
        )
        if args.send and found.state in ("look", "late", "died", "failed", "partly"):
            print("The lead is told." if told.sent else f"Nobody was told: {told.why}.")
    return 1 if found.state == "unknown" or (found.bad and not told.sent) else 0


def _nightly(args: argparse.Namespace) -> int:
    if args.remove:
        history_night.remove()
        print("The timers are off and removed. The text stays.")
    elif args.apply:
        history_night.apply()
        print("The nightly run is set. See it with: systemctl --user list-timers")
    else:
        print(history_night.shown())
        print("Nothing was changed. Add --apply to write these files and switch on.")
    return 0


_ACTIONS = {
    "write": _write,
    "check": _write,
    "find": _find,
    "status": _status,
    "forget": _forget,
    "report": _report,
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
        return _AGAIN if exc.code in history.BUSY else 1
