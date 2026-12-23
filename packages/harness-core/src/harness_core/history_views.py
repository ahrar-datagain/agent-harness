"""Two views of each day: `_day.txt` names its files for the eye, `_owner.txt` has only the owner's words. They are made
from the day files alone, whenever one is missing (`history_days`)."""

from collections.abc import Callable
from datetime import date
from typing import Final

from harness_core.files import atomic_write
from harness_core.history_days import VIEWS, Damaged, Days, folder_of
from harness_core.history_text import NAMELESS, Doc, Entry, clock_of, render

__all__ = ["build", "label"]

_FIRST_WORDS: Final = 80


def label(doc: Doc) -> str:
    """What to call this text. A session without a name is called by its first words, which are clean as they stand."""
    if doc.title != NAMELESS:
        return doc.title
    first = next((e for e in doc.entries if e.who != "Agent"), None)
    words = " ".join(first.text.split()) if first else ""
    cut = words[:_FIRST_WORDS].rstrip()
    return f'"{cut}{"…" if len(words) > len(cut) else ""}"' if cut else NAMELESS


def _day(day: date, zone: str, docs: dict[str, Doc]) -> bytes:
    lines = [f"# {day:%A} {day.day} {day:%B} {day.year}", f"day: {day} {zone}", ""]
    for name, doc in sorted(docs.items(), key=lambda x: (x[1].entries[0].at, x[0])):
        n = len(doc.entries)
        about = f"{doc.about.get('project', '')}, {n} {'piece' if n == 1 else 'pieces'}"
        lines.append(f"- {clock_of(doc.entries[0].at)} {label(doc)} ({about}): {name}")
    return ("\n".join(lines) + "\n").encode("utf-8", "replace")


def _owner(day: date, zone: str, docs: dict[str, Doc]) -> bytes:
    said: list[Entry] = []
    for doc in docs.values():
        where = {"in": f"{doc.about.get('project', '')} / {label(doc)}"}
        where["thread"] = doc.about["thread"]
        said += [
            Entry(e.key, e.at, e.who, e.text, {**where, **e.about})
            for e in doc.entries
            if e.who == "Owner"
        ]
    # Within one second a thread keeps its order, and the threads stand by their ids.
    said.sort(key=lambda e: (int(e.at.timestamp()), e.about["thread"]))
    return render(Doc("The owner's words", {"day": f"{day} {zone}"}, said))


def build(days: Days, stop: Callable[[], bool] = lambda: False) -> bool:
    """Make the views of every day that lacks one. Returns whether all days were done."""
    found: dict[date, list[str]] = {}
    for key, files in days.walk().items():
        for day in files:
            found.setdefault(day, []).append(key)
    for day, keys in sorted(found.items()):
        views = [folder_of(days.root, day) / name for name in VIEWS]
        if all(view.exists() for view in views):
            continue
        if stop():
            return False
        docs: dict[str, Doc] = {}
        for path in (days.path(day, key) for key in keys):
            try:
                doc = days.read(path, day)
            except Damaged:
                continue
            if doc.entries:
                docs[path.name] = doc
        for view, make in zip(views, (_day, _owner), strict=True):
            atomic_write(view, make(day, days.zone.key, docs))
    return True
