import itertools
import json
import random

from harness_core import who_read

MODEL, read = ("Readers.lean",), list
ANEW = "lean --run Readers.lean"
COMMIT, REPAIR, OTHER, NOT_THERE = "1234"


def cases():
    small = (
        (1, False, True, COMMIT),
        (2, False, True, COMMIT),
        (1, True, False, COMMIT),
        (1, True, True, COMMIT + NOT_THERE),
        (1, True, True, REPAIR),
        (2, True, False, COMMIT),
        (2, True, True, OTHER),
        (2, True, True, REPAIR),
    )
    all_ = [[(*x, i, 1) for i, x in enumerate(some)] for n in range(4) for some in itertools.product(small, repeat=n)]
    names = COMMIT, COMMIT + NOT_THERE, REPAIR, OTHER, COMMIT + REPAIR, REPAIR + NOT_THERE
    rng = random.Random(29)
    for _ in range(1_000):
        size = range(rng.randint(1, 10))
        all_.append(
            [
                (rng.randint(1, 3), rng.random() < 0.6, rng.random() < 0.6, rng.choice(names) if i else COMMIT, rng.randrange(7), rng.choice((0, 1, 1, 2)))
                for i in size
            ]
        )
    return all_


def complete(rows):
    return len(rows) == len(cases()) and all(row in ("false false", "false true", "true false", "true true") for row in rows)


def histories():
    for rows in cases():
        words = [
            who_read.Word(f"{'reading' if asked else 'message'} {i}", 1, 0, str(piece or ""), yes, tuple(ids), at, ("", str(who)), "")
            for i, (who, yes, asked, ids, at, piece) in enumerate(rows)
        ]
        ours = [(i, w) for i, w in enumerate(words) if who_read._ours(w) and w.unit]
        pairs = [(no, yes) for no in ours for yes in ours if yes[1].yes and not no[1].yes]
        yield words, [(i, j) for (i, no), (j, yes) in pairs if no.unit == yes.unit and no.at < yes.at and no.who != yes.who]


def ask(said):
    for (words, handed), model in zip(histories(), said, strict=True):
        found = {w: "its ID" for w in words if COMMIT in w.ids}
        there = {w for w in words if w.yes and NOT_THERE not in w.ids and {COMMIT, REPAIR} & {*w.ids}}
        heirs = who_read._appointed(words, {(str(i), str(j)) for i, j in handed})
        its = [who_read._decided(found, {w for w in found if w.yes}, there, x, heirs).state for x in (False, True)]
        what = ", ".join(f"{w.place} at {w.at}, reviewer {w.who[1]}: {'yes' if w.yes else 'no'} to {'+'.join(w.ids)} of piece {w.unit}" for w in words)
        yield f"{what}. Is commit {COMMIT} approved, and may it go?", model, " ".join(str(x == who_read.YES).lower() for x in its)


def gives():
    for words, handed in histories():
        points = [(words[j].who, (i, words[j].at)) for i, j in handed]
        its = [
            dict(
                id=i,
                reader=int(w.who[1]),
                time=w.at,
                piece=int(w.unit or 0),
                yes=w.yes,
                asked=who_read._ours(w),
                names=[*map(int, w.ids)],
                above=[1] * (REPAIR in w.ids),
                points=[x for who, x in points if who == w.who],
            )
            for i, w in enumerate(words)
        ]
        yield json.dumps(dict(commit=1, version=[1, 2, 3], words=its))
