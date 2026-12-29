"""The judge is judged: a model of another company answers the same 40 questions and doesn't know what the first one has said.

It gets them in a file that a child in T3 can read, and writes its answers into another one. If the two agree in fewer than 8 of 10,
the question for the judge is wrong, and not the part that was tried. An error of the judge can be another one with each part, so
each part's own trial is what gets checked."""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import files, history_known, history_state
from harness_core.bench import labels, store, trial
from harness_core.errors import HarnessError
from harness_core.history_text import table_of

MANY: Final = 40
ENOUGH: Final = 0.8
LABELS: Final = "labels"
_HOW: Final = """# {many} cases

{question}

Read every case below. Then write one JSON file and nothing else, to
{answers}
in this form, with a word for each of the {many} cases: {{"1": "{example}", "2": "…"}}
The words are: {words}. Decide by yourself and don't look for what others have said to these cases. Change no other file.

"""


class Given(NamedTuple):
    file: Path
    answers: Path
    many: int


class Checked(NamedTuple):
    many: int
    same: int
    differ: Counter[tuple[str, str]]
    """What the first one has said, and what the other one."""
    missing: int


def _question(system: str) -> str:
    """Without the form of the answer, which is another one here."""
    return system.partition("Answer with JSON only")[0].strip()


def _of_a_trial(state: Path, name: str) -> tuple[str, list[tuple[str, str]], str]:
    """What both sides have said alike is one case."""
    with store.writing(state) as db:
        rows = db.execute(
            "SELECT id FROM trials WHERE ? IN ('', id) ORDER BY at DESC LIMIT 1",
            (name,),  # fmt: skip
        ).fetchall()
        if not rows:
            raise HarnessError("bench_no_trial")
        name = str(rows[0][0])
        said = db.execute("SELECT side, moment, points FROM answers WHERE trial = ? ORDER BY side, moment", (name,)).fetchall()  # fmt: skip
        moments = store.moments(db, [str(row[1]) for row in said])
    found: list[tuple[str, str]] = []
    words = trial.typed()
    for side in ("new", "old"):
        points = {str(one): json.loads(raw) for its, one, raw in said if its == side}
        for key, text in trial.cases(moments, points, words).items():
            one, _, n = key.partition("#")
            if came := points[one][int(n)].get("came"):
                found.append((text, str(came)))
    return name, [*dict(found).items()], _question(trial.JUDGE)


def _of_labels(state: Path) -> tuple[str, list[tuple[str, str]], str]:
    with store.writing(state) as db:
        ids = [
            str(row[0])
            for kind, many in (("A", 16), ("B", 8), ("C", 16))
            # harness: allow-loop-io three kinds, whatever there is of each
            for row in db.execute(
                "SELECT id FROM moments WHERE kind = ? ORDER BY random() LIMIT ?",
                (kind, many),
            )  # fmt: skip
        ]
        moments = store.moments(db, ids)
    cases = [(labels.text(one), str(one["label"]["kind"])) for one in moments]
    return LABELS, cases, _question(labels.SYSTEM)


def give(state: Path, name: str) -> Given:
    """Write the file for the other model, and beside it what the first one has said."""
    name, found, question = _of_labels(state) if name == LABELS else _of_a_trial(state, name)  # fmt: skip
    if not found:
        raise HarnessError("bench_no_answers")
    random.Random(name).shuffle(found)
    found = found[:MANY]
    config = history_state.settings()
    past = history_state.look(config)
    clean = history_known.Redactor(history_known.Known(config.secrets, past.secrets if past else None))  # fmt: skip
    folder = files.ensure_private_dir(store.folder(state) / "judge", base=state)
    answers = folder / f"{name}.answers.json"
    words = labels.KINDS if name == LABELS else trial.CAME
    head = _HOW.format(many=len(found), question=question, answers=answers, example=words[0], words=", ".join(words))  # fmt: skip
    body = "\n\n".join(f"## {n}\n\n{clean(text)}" for n, (text, _) in enumerate(found, 1))  # fmt: skip
    files.atomic_write(folder / f"{name}.md", f"{head}{body}\n".encode())
    key = {str(n): said for n, (_, said) in enumerate(found, 1)}
    files.atomic_write(folder / f"{name}.key.json", json.dumps(key).encode())
    return Given(folder / f"{name}.md", answers, len(found))


def compare(answers: Path) -> Checked:
    """What came back, beside what the first one has said."""
    key = answers.with_name(answers.name.removesuffix(".answers.json") + ".key.json")
    try:
        first: Mapping[str, Any] = table_of(json.loads(key.read_bytes()))
        other: Mapping[str, Any] = table_of(json.loads(answers.read_bytes()))
    except FileNotFoundError:
        raise HarnessError("bench_no_answers") from None
    except ValueError:
        raise HarnessError("bench_answers_broken") from None
    pairs = [(str(said), str(other[n])) for n, said in first.items() if n in other]
    differ = Counter(pair for pair in pairs if pair[0] != pair[1])
    return Checked(len(first), len(pairs) - differ.total(), differ, len(first) - len(pairs))  # fmt: skip
