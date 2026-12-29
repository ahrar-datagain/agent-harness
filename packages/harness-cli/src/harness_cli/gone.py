"""What somebody hears who types a command that is gone: one sentence, with the command that does its job now."""

import json
import os
import select
import sys
import time
from collections.abc import Iterator, Sequence
from typing import Final, cast

# By the words of the command. `harness land check` isn't here: that check is still there.
_GONE: Final[dict[tuple[str, ...], str]] = {
    ("ux",): "`harness ux` is gone: walk the page as the `walkthrough` skill says, and put the walk on Colophon with "
    "`harness ui publish FOLDER`.",
    ("land",): "`harness land` is gone: check the change with `harness land-check PATHS` and hand it in with `harness desk "
    "say --ready`. Once its reader has said yes it goes onto the line by itself.",
    ("work", "land"): "`harness work land` is gone: hand your commit in with `harness desk say --ready`. Once its reader has said yes it "
    "goes onto the line by itself, and its ticket hears of it.",
    ("work", "start"): "`harness work start` is gone: `harness work place \"WHAT IT IS\" --files PATH` says who has it already, "
    "`colophon issue create` opens a ticket, and what you do on it shows there by itself.",
    ("work", "verify"): "`harness work verify` is gone: `harness verify-changed PATHS` checks what you changed.",
    ("work", "submit"): "`harness work submit` is gone: `harness desk say \"WHAT IT IS\" --ready` hands in your commit and brings the reader.",
    ("work", "done"): "`harness work done` is gone: `harness desk say \"WHAT IT IS\" --ready` hands in your commit, and the ticket closes by "
    "itself when it runs. `colophon issue` closes one by hand.",
    ("work", "sync"): "`harness work sync` is gone: what you do shows on its ticket by itself, and `harness tickets` says what hasn't arrived.",
    ("verify-changed", "--work"): "`--work` of `harness verify-changed` is gone with the work items: name the files.",
    ("verify", "--work"): "`--work` of `harness verify` is gone with the work items: name the files.",
    ("consult", "--work-id"): "`--work-id` of `harness consult` is gone with the work items: name the files.",
    ("roster", "choice"): "`harness roster choice` is gone: T3 knows the model of each turn, and nobody has to write it down.",
    ("roster", "handback"): "`harness roster handback` is gone: a new version passes by itself once it has finished a run here and a day is over.",
    ("roster", "outcome"): "`harness roster outcome` is gone: `harness roster back INSTANCE/MODEL --by lead --reason WHY` leaves a version that "
    "does bad work.",
    ("roster", "report"): "`harness roster report` is gone: `harness roster advise --kind KIND` says how often each line stopped here, and "
    "`harness roster sync` what it couldn't read.",
    ("work", "config"): "`harness work config` is gone: write `project = \"KEY\"` under `[work]` in the `.harness.toml` of the project, and give "
    "all else to `colophon issue create`.",
    ("work", "handoff"): "`harness work handoff` is gone: whoever leads in another thread's place runs `harness desk "
    "take-over THREAD` there once, and a helper gets what it needs with its next piece by itself.",
    ("team",): "`harness team` is gone: `harness desk` has what your agents handed in or asked, `harness desk units` how far each "
    "piece is, `harness radar` who works where, and `harness desk take-over THREAD` hands over the lead.",
    ("t3-sync",): "`harness t3-sync` is gone: nothing has to be built anew after an update of T3, because messages go through "
    "T3's own `t3_thread_send` and through `harness desk`.",
    ("hooks", "team"): "`harness hooks team` is gone: who else changes the same place comes by itself, and "
    "`harness radar` shows it when asked.",
    ("hooks", "ticket"): "`harness hooks ticket` is gone: what you do shows on its ticket by itself.",
    ("ui", "capture"): "`harness ui capture` is gone: take the pictures in the browser of your walk and hand them in "
    "with `harness ui attach --route ROUTE --image PNG`.",
    ("ui", "walkthrough"): "`harness ui walkthrough` is gone: walk the page as the `walkthrough` skill says, and put "
    "the walk on Colophon with `harness ui publish FOLDER`.",
    ("ui", "record"): "`harness ui record` is gone: `harness desk say --ready` brings the reader and keeps the verdict. "
    "`harness consult --visual` still shows the pictures to whoever gives a second opinion.",
    ("ui", "record-walkthrough"): "`harness ui record-walkthrough` is gone: `harness desk say --ready` brings the reader and keeps the "
    "verdict.",
    ("consult", "--record-verdict"): "`harness consult --record-verdict` is gone: `harness desk say --ready` brings the reader and keeps the "
    "verdict. `harness consult` still picks who gives a second opinion.",
    ("consult", "--mode evaluate"): "`harness consult --mode evaluate` is gone: `harness desk say --ready` brings a reader for the whole "
    "piece. `harness consult` still picks who gives a second opinion.",
    ("older", "give"): "`harness older give` is gone. The captain assigns one writer per ticket, or the lead in a project "
    "without captains. `harness older KEY` shows its faults.",
    ("older", "back"): "`harness older back` is gone: tell your lead that you don't take them. If they belong elsewhere: "
    "`harness older group ID --to KEY`.",
    ("older", "mender"): "`harness older mender` is gone: whoever works on a ticket has its faults.",
    ("older", "mended"): "`harness older mended` is gone: a fault is over when a live commit names it on a line of its own, `Mends: ID`. "
    "If the repair has no such line, an empty commit after it can have it.",
    ("older", "ticket"): "`harness older ticket` is gone: `harness older group ID --to KEY` puts a fault into a ticket.",
    ("ui", "specs"): "`harness ui specs` is gone: `harness ui routes --specs` names the design pages of what a change "
    "touches.",
    ("stats",): "`harness stats` is gone: `harness numbers` says whether a project gets better, and `harness listener` what our own "
    "checks cost.",
    ("eval",): "`harness eval` is gone: `harness older add FILE` keeps a fault that is known, and `harness sensors` finds what breaks a rule.",
    ("routes",): "`harness routes` is gone: `harness where \"WORDS\"` finds the place of an address or a page, and `harness land-check PATHS` "
    "names calls to an address that is gone.",
    ("tk",): "`harness tk` is gone: `harness work show TICKET` shows a ticket with all that belongs to it, `harness work add FILE` puts "
    "what was found where it belongs, and `colophon issue` creates and changes one.",
    ("project",): "`harness project` is gone with `harness tk`: a project is set up in Colophon, and `harness work show TICKET` shows a ticket.",
}  # fmt: skip
FIRST: Final = frozenset(words[0] for words in _GONE)
# The options that can stand before the second word and take the next one with them.
_TAKES: Final = frozenset({"--workspace", "--repo", "--project"})
# For the next piece of a hook's event. An open input without a word costs this once.
_WAITS_S: Final = 1.0
# An event is an edit with its text. What is longer than 256 MiB is a stream without an end.
_MOST: Final = 1 << 28


def _words(argv: Sequence[str]) -> Iterator[str]:
    rest = iter(argv)
    for word in rest:
        if word in _TAKES:
            next(rest, None)
        elif not word.startswith("-"):
            yield word


def said(argv: Sequence[str]) -> str:
    """Empty for a command that is there. It holds with `--help` too: nobody has to learn a command that is gone."""
    words = tuple(_words(argv))[:2]
    options = (option for word, after in zip(argv, (*argv[1:], "")) for option in (word.partition("=")[0], f"{word} {after}", word.replace("=", " ", 1)) if word.startswith("--"))  # fmt: skip
    return (
        _GONE.get(words[:1])
        or _GONE.get(words)
        or next((said for one in options if (said := _GONE.get((*words[:1], one)))), "")
    )


def for_a_hook() -> bool:
    """A hook that some machine still has from an older version gets its event on the standard input. Nobody reads the sentence there,
    and the end code of a wrong command would stop the step of the agent. An event has the whole text of an edit in it, so it
    comes in many pieces."""
    said, until = bytearray(), time.monotonic() + _WAITS_S
    try:
        if sys.stdin.isatty():
            return False
        while len(said) < _MOST and select.select([sys.stdin], [], [], max(0.0, until - time.monotonic()))[0]:  # fmt: skip
            if not (piece := os.read(sys.stdin.fileno(), 1 << 20)):
                break
            said += piece
            until = time.monotonic() + _WAITS_S
        event: object = json.loads(said)
    except AttributeError, OSError, ValueError, RecursionError:
        return False
    return isinstance(event, dict) and not {"hook_event_name", "hookEventName"}.isdisjoint(cast(dict[str, object], event))  # fmt: skip
