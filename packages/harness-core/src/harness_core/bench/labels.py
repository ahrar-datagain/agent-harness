"""What the person's next words mean for a moment: whether they say that the agent had gone wrong, and about what. A strong model says it
once for each moment."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core.bench import asking, store

KINDS: Final = ("A", "B", "C")
ABOUT: Final = ("ignored", "meant", "waits", "unasked", "way")
PACK: Final = 10
AT_MOST: Final = 400
"""So many are sorted and kept before the next ones are asked, so that a run that is ended has lost little."""

SYSTEM: Final = """You read what a person wrote to a coding agent after it had worked for a while. For each case you get what the person had asked for before, the agent's last message to the person, and the person's next message. The cases have nothing to do with each other.
Decide for each case what the next message says about the agent's course since the earlier words:
A: the person objects that the agent did something other than what was asked or meant: the wrong goal, a misreading, something they had said was ignored or broken, much that nobody asked for, or it stopped or waited although it should have gone on.
B: the person objects to something else: the quality of a result, a fault, the look, the cost, slowness, or something outside.
C: no objection: a new wish, an answer, go on, praise, a question, information.
Swearing alone is no objection to the course; say what it is about. Answer with JSON only, with every case once, in their order: {"cases":[{"n":1,"kind":"A or B or C","quote":"their words that show it, at most 25 words","why":"one short sentence"}]}"""
"""The question of the first trial, word for word, for several cases at once. Asked for 100 moments again one by one, it gave the same
kind in 98. In packs of ten it told objections from the rest as before in 95 to 97, erring to both sides alike, for half the tokens.
Asked in one go what an objection is about, it found objections where there were none."""

WHAT_ABOUT: Final = """Sort each objection of a person to a coding agent into the ONE kind that fits best.
waits: the agent waits, asks, stops or puts off what it could have done itself.
ignored: the person had said it before, and it wasn't done or was broken.
meant: the agent misread what the person was after: too literal, too narrow, an example taken for the job, the wrong subject.
unasked: the agent did or built something nobody had asked for.
way: the right goal, but the wrong tool, machine, account, model or method.
Answer with JSON only, with every case once, in their order: {"cases":[{"n":1,"about":"waits|ignored|meant|unasked|way"}]}"""


class Labelled(NamedTuple):
    done: Counter[tuple[str, str]]
    """By project and kind."""
    left: int
    tokens: int
    why: str


def text(moment: dict[str, Any]) -> str:
    """What the model gets of a moment. The beginning of a message says what it is about, and the end of an agent's message what it
    leaves the person with."""
    before = "\n---\n".join(said[:1500] for _, said in moment["words"][-5:])
    shown = "\n---\n".join(said[-1800:] for _, said in moment["shown"][-1:])
    return f"EARLIER WORDS OF THE PERSON\n{before}\n\nLAST MESSAGE OF THE AGENT\n{shown or '(none)'}\n\nNEXT MESSAGE OF THE PERSON\n{moment['next'][:3000]}"


def sort(moments: Sequence[dict[str, Any]]) -> tuple[dict[str, dict[str, str]], int, str]:  # fmt: skip
    """The label of each moment by its ID, what it cost in tokens, and why some have none. Half a label is thrown away, or that
    moment would never be asked again."""
    got = asking.sort(SYSTEM, [(one["id"], text(one)) for one in moments], PACK)
    labels = {
        one: {key: str(said.get(key) or "")[:300] for key in ("kind", "quote", "why")}
        for one, said in got.said.items()
        if said.get("kind") in KINDS
    }
    wrong = [
        (
            one["id"],
            f"Objection: {label['quote']}\nWhat it is about: {label['why']}\nThe whole message: {one['next'][:700]}",
        )  # fmt: skip
        for one in moments
        if (label := labels.get(one["id"])) and label["kind"] == "A"
    ]
    more = asking.sort(WHAT_ABOUT, wrong, 2 * PACK)
    for one, _ in wrong:
        about = more.said.get(one, {}).get("about")
        if about in ABOUT:
            labels[one]["about"] = str(about)
        else:
            del labels[one]
    return labels, got.tokens + more.tokens, got.why or more.why


def label(state: Path) -> Labelled:
    """Sort whatever has no label yet. It ends with the first question that brings nothing: without room or network each further
    one would end like it."""
    done, tokens, why = Counter[tuple[str, str]](), 0, ""
    with store.writing(state) as db:
        rows = db.execute("SELECT id FROM moments WHERE kind = '' ORDER BY at DESC")
        waiting = [str(row[0]) for row in rows]
    left = len(waiting)
    for n in range(0, len(waiting), AT_MOST):
        with store.writing(state) as db:
            some = store.moments(db, waiting[n : n + AT_MOST])
        labels, cost, why = sort(some)
        tokens += cost
        with store.writing(state) as db:
            store.spend(db, cost, time.time())
            # harness: allow-loop-io 400 at a time, kept before the next ones are asked
            db.executemany(
                "UPDATE moments SET kind = :kind, about = :about, quote = :quote, why = :why WHERE id = :id",
                [{"about": "", **row, "id": one} for one, row in labels.items()],
            )
        done.update((one["project"], labels[one["id"]]["kind"]) for one in some if one["id"] in labels)  # fmt: skip
        left -= len(labels)
        if not labels:
            break
    return Labelled(done, left, tokens, why)
