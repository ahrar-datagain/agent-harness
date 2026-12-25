"""`harness desk open` and `harness desk note`: what the owner has said, and what became of it."""

import argparse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from harness_core import desk, words
from harness_core.threads import Address

type Said = tuple[dict[str, Any], list[str]]

_OPEN = """\
For "what is open?" in any thread of the project: what waits for the owner comes first. Tell them the list in plain words.
"""
_NOTE = """\
  harness desk note 3fa2 91bc --matter "The slow list" --state working --said "a writer is at it"
  harness desk note --matter 4 --state done --said "live since 10:40"
  harness desk note 77d0 --matter 4                 one more word about the same matter
  harness desk note 1e5a,0c42 --nothing             "yes" and "go on" need no matter

One word can be about several matters: one command for each. Nothing is closed by itself, and nothing is overwritten.
`done` stays in the list for a day, so that the owner can say if it is not.
"""


def _open(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    me = mine[1]
    if opts.word:
        text = _tried(lambda: words.whole(state, me, opts.word))
        return {"ok": True, "text": text}, [text]
    if opts.words:
        rows = words.earlier(state, me, opts.words)
        out = [f"{name}  {when} {begins!r}" for name, when, begins in rows]
        return {"ok": True, "words": rows}, out or ["The owner has typed nothing here."]
    found = words.listing(state, me, Path.cwd(), now)
    names, texts = found["names"], found["texts"]

    def word(one: words.Word) -> dict[str, str]:
        text = texts.get(one)
        return {"word": names[one], "at": one[1], "text": text.whole if text else ""}

    answer = {
        **{"ok": True, "project": found["project"]},
        "matters": [
            {**one._asdict(), "words": [*map(word, one.words)]}
            for one in found["matters"]
        ],
        "without_a_note": [*map(word, found["bare"])],
        **{"elsewhere": found["elsewhere"], "unread": found["unread"]},
    }
    return answer, words.render(found, opts.full)


def _note(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    found = _tried(
        lambda: words.note(
            *(state, mine[1], opts.words),
            matter=opts.matter,
            to=opts.state,
            said=opts.said,
            nothing=opts.nothing,
            now=now,
        )
    )
    matter: words.Matter | None = found["matter"]
    left: list[str] = found["left"]
    out = ["Closed, they need nothing."]
    if matter:
        out = [f"Matter {matter.id}, {matter.state}: {matter.title}"]
    if left:
        out.append(f"Still without a note: {', '.join(left[:10])}")
    answer = {"matter": matter._asdict() if matter else None, "left": left}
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
        help="the last N of this thread, also old ones",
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
    note.add_argument("--nothing", action="store_true", help="these need no note")
    for one in (open_, note):
        one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"open": _open, "note": _note}
