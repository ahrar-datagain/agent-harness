import re
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import migration_view, neighbours, packet, threads, where, where_named
from harness_core.memory import moments

type Row = Mapping[str, Any]

FIRST: Final = 4_000
SHORT: Final = 2_500
WAIT_S: Final = 3.0
ABOVE: Final = (
    "Where your order may belong, looked up by a program from its words, in {}. A beginning and not a list of everything: some of it"
    " won't fit, and what has to change can also lie elsewhere."
)
_FILE: Final = re.compile(r"(?<![\w.])(?:~|/)[\w./@+-]+\.(?:md|txt)\b")


def _named(order: str) -> str:
    for name in _FILE.findall(order) if len(order) < SHORT else ():
        with suppress(OSError, RuntimeError):
            with Path(name).expanduser().open(encoding="utf-8", errors="replace") as file:  # fmt: skip
                if text := file.read(FIRST):
                    return text
    return ""


def wishes(came: moments.Came) -> list[str]:
    name, order = (came.title, came.text) if came.first else packet.new_piece(came.text)  # fmt: skip
    if not order:
        return []
    more = [order[:FIRST], *filter(None, [_named(order)])]
    return [name, *(f"{name}\n{text}" for text in more)]


def _changes(came: moments.Came, me: str) -> bool:
    if moments.only_reads(came) or not moments.writes(came):
        return False
    return came.role == "implementation" or threads.got_a_folder(me)


def said(payload: Row, me: str) -> str:
    def answer() -> str:
        with suppress(*neighbours.broken(), LookupError):
            if not (folder := moments.folder(payload)):
                return ""
            message = moments.asked(payload)
            if body := moments.sent(payload):
                came = moments.arrived(me, body) if me else None
                if came and (its := wishes(came)) and _changes(came, me):
                    return where.places(Path(folder), its, ABOVE, WAIT_S)
                message = came.text if came else body
            return where_named.said(Path(folder), message, WAIT_S)
        return ""

    return migration_view.in_time(answer, "where", WAIT_S)
