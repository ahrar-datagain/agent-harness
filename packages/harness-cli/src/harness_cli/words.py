"""`harness desk open` and `harness desk note`: what the owner has said, and what became of it."""

import argparse
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from harness_core import desk, words
from harness_core.threads import Address

type Said = tuple[dict[str, Any], list[str]]

_GIVEN: Final = re.compile(r"\b(?:given|gave|handed|passed|sent|went|goes) (?:\w+ ){0,3}to\b", re.I)  # fmt: skip

_OPEN = """\
For "what is open?" in any thread of the project: what waits for the owner comes first. Tell them the list in plain words.

Run --words N inside the T3 thread where the owner typed the request. A name known only from a listing lasts 30 days.
To restore it, increase N until the request appears. Check the displayed name with `harness desk open --word NAME`.
If an older listing closed a request that needs work, use `harness desk note NAME --matter "What is needed"`.
"""
_NOTE = """\
  harness desk note 3fa2 91bc --matter "The slow list" --state working --said "a writer is at it"
  harness desk note --matter 4 --to "SLOW LISTS"     that thread has it. The list says when it has begun
  harness desk note --matter 4 --state done --said "live since 10:40" --seen "/walks/slow-list-1045.png"
  harness desk note --matter 7 --seen "0 test files in the live version at 10:45"
  harness desk note --matter 5 --state dropped --said "nobody has used it for a year"
  harness desk note --matter 6 --state off --said "the lead turns it on at 15:00"
  harness desk note 77d0 --matter 4                 one more word about the same matter
  harness desk note 1e5a,0c42 --nothing             "yes" and "go on" need no matter

One word can be about several matters: one command for each. Nothing is closed by itself, and nothing is overwritten.
A new word about a matter that is done or dropped opens it again, also without a state.
`done` without `--seen` is taken, and the matter stays open until a note says what was seen, where people use it, and when:
a picture by its path or address, or a sentence with place and hour. For something that is gone it is the number on the live
version, with the time. "No tests any more" was noted as done one evening, and the next morning 90 were in the live version.
`dropped`: we don't do it, and why. `off`: built, but switched off, and who turns it on when. `done` and `dropped` stay in
the list for a day, so that the owner hears of it and can say if it is not.
"""


def _open(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    me = mine[1]
    if opts.word:
        text = _tried(lambda: words.whole(state, me, opts.word))
        return {"ok": True, "text": text}, [text]
    if opts.words:
        rows = _tried(lambda: words.earlier(state, me, opts.words))
        out = [f"{name}  {when} {begins!r}" for name, when, begins in rows]
        return {"ok": True, "words": rows}, out or [
            "The owner has typed no requests in this thread."
        ]
    found = words.listing(state, me, Path.cwd(), now)
    names, texts = found["names"], found["texts"]

    def word(one: words.Word) -> dict[str, str]:
        return {"word": names[one], "at": one[1], "text": texts(one).whole}

    answer = {
        **{"ok": True, "project": found["project"]},
        "matters": [
            {**one._asdict(), "words": [*map(word, one.words)]}
            for one in found["matters"]
        ],
        "without_a_note": [*map(word, found["bare"])],
        **{"elsewhere": found["elsewhere"], "unread": found["unread"]},
        "given": found["given"],
    }
    return answer, words.render(found, opts.full)


def _note(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    found = _tried(
        lambda: words.note(
            *(state, mine[1], opts.words),
            matter=opts.matter,
            to=opts.state,
            said=opts.said,
            seen=opts.seen,
            nothing=opts.nothing,
            give=opts.to,
            now=now,
        )
    )
    matter: words.Matter | None = found["matter"]
    left: list[str] = found["left"]
    out = ["Closed, they need nothing."]
    if matter:
        out = [f"Matter {matter.id}, {matter.state}: {matter.title}"]
    answer: dict[str, Any] = {"matter": matter._asdict() if matter else None}
    answer["left"] = left
    if matter and matter.state == words.UNSEEN:
        ends = f'harness desk note --matter {matter.id} --seen "what was seen, where people use it, and when"'
        out = [f"Matter {matter.id}, finished, not seen yet, so it stays open: {matter.title}. This ends it: `{ends}`"]  # fmt: skip
        answer["next"] = ends
    if matter and opts.seen and matter.state == words.DONE:
        out.append(f'The owner now reads that this is done. If a part of it is still to come: `harness desk note --matter {matter.id} --state working --said "what is missing, and when it comes"`.')  # fmt: skip
    if matter and opts.to:
        out.append("`harness desk open` says when they have begun. If not after 15 minutes, you read it on your desk.")  # fmt: skip
    elif matter and matter.state == words.WORKING and _GIVEN.search(opts.said):
        out.append(f"Nobody checks that sentence. This says whether they have begun: `harness desk note --matter {matter.id} --to THREAD`")  # fmt: skip
    if left:
        out.append(f"Still without a note: {', '.join(left[:10])}")
    return {"ok": True, **answer}, out


def _tried[T](do: Callable[[], T]) -> T:
    try:
        return do()
    except words.Refused as exc:
        raise desk.No("words_note_refused", exc.said) from None


def add(sub: Any) -> Mapping[str, Callable[..., Said]]:
    form = argparse.RawDescriptionHelpFormatter
    open_ = sub.add_parser(
        *("open",),
        allow_abbrev=False,
        help="what the owner has said and what became of it",
        epilog=_OPEN,
        formatter_class=form,
    )
    open_.add_argument("--full", action="store_true", help="every word in full")
    open_.add_argument("--word", default="", metavar="WORD", help="all of one word")
    open_.add_argument(
        *("--words",),
        type=int,
        default=0,
        metavar="N",
        help="the last N requests typed in this T3 thread, skipping commands",
    )
    note = sub.add_parser(
        *("note",),
        allow_abbrev=False,
        help="say what became of the owner's words",
        epilog=_NOTE,
        formatter_class=form,
    )
    note.add_argument("words", nargs="*", metavar="WORD")
    note.add_argument("--matter", default="", metavar="NUMBER|TITLE")
    note.add_argument("--state", default="", metavar="|".join(words.STATES))
    note.add_argument("--said", default="", metavar="WHAT", help="what became of it")
    note.add_argument(
        *("--seen",),
        default="",
        metavar="WHAT",
        help="what was seen where people use it, and when: a picture, or place and hour",
    )
    note.add_argument(
        *("--to",),
        default="",
        metavar="THREAD",
        help="who works on it now: a name, an ID or a link",
    )
    note.add_argument("--nothing", action="store_true", help="these need no note")
    for one in (open_, note):
        one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"open": _open, "note": _note}
