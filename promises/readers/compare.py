import argparse
import itertools
import json
import random
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path

from harness_core import who_read
from harness_core.who_read import Word

VERSION = (1, 2, 3)
TARGET, REPAIR, OTHER = VERSION
MISSING = 4


def histories(many: bool):
    small = [
        (1, False, True, (1,)),
        (2, False, True, (1,)),
        (1, True, False, (1,)),
        (1, True, True, (1, 4)),
        (1, True, True, (2,)),
        (2, True, False, (1,)),
        (2, True, True, (3,)),
        (2, True, True, (2,)),
    ]
    for size in range(4):
        for seq in itertools.product(small, repeat=size):
            yield [
                (r, yes, asked, names, i, 1)
                for i, (r, yes, asked, names) in enumerate(seq)
            ]
    rng = random.Random(29)
    names = (
        (TARGET,),
        (TARGET, MISSING),
        (REPAIR,),
        (OTHER,),
        (TARGET, REPAIR),
        (REPAIR, MISSING),
    )
    for _ in range(100_000 if many else 1_000):
        yield [
            (
                rng.randint(1, 3),
                rng.random() < 0.6,
                rng.random() < 0.6,
                rng.choice(names) if i else (TARGET,),
                rng.randrange(7),
                rng.choice((0, 1, 1, 2)),
            )
            for i in range(rng.randint(1, 10))
        ]


def compare(rows):
    words, model, links = [], [], set()
    points = defaultdict(list)
    for i, (reader, yes, asked, names, at, unit) in enumerate(rows):
        if asked and yes and unit:
            for j, (r, ok, official, _, when, piece) in enumerate(rows):
                if official and not ok and piece == unit and when < at and r != reader:
                    links.add((str(j), str(i)))
                    points[reader].append((j, at))
    for i, (reader, yes, asked, names, at, unit) in enumerate(rows):
        model.append(
            dict(
                id=i,
                reader=reader,
                time=at,
                piece=unit,
                yes=yes,
                asked=asked,
                names=names,
                above=[TARGET] if REPAIR in names else [],
                points=points[reader],
            )
        )
        words.append(
            Word(
                f"reading {i}" if asked else f"message {i}",
                1,
                0,
                str(unit) if unit else "",
                yes,
                tuple(map(str, names)),
                at,
                ("here", str(reader)),
                "",
            )
        )
    found = {w: "its ID" for w in words if str(TARGET) in w.ids}
    direct = {w for w in found if w.yes}
    above = {
        w
        for w in words
        if w.yes
        and str(MISSING) not in w.ids
        and (str(TARGET) in w.ids or str(REPAIR) in w.ids)
    }
    heirs = who_read._appointed(words, links)
    actual = [
        who_read._decided(found, direct, above, release, heirs).state == who_read.YES
        for release in (False, True)
    ]
    return dict(commit=TARGET, version=VERSION, words=model), " ".join(
        map(str, actual)
    ).lower()


def main():
    parser = argparse.ArgumentParser(
        description="Compare both answers on the same resolved histories. Run from this folder with --many for the full sweep."
    )
    parser.add_argument("--many", action="store_true")
    many = parser.parse_args().many
    with tempfile.TemporaryDirectory() as tmp:
        command = ["lean", "--run", "Readers.lean"]
        if many:
            source = Path(tmp) / "readers.c"
            exe = Path(tmp) / "readers"
            subprocess.run(
                ["lean", "-c", source, "Readers.lean"], check=True, timeout=30
            )
            subprocess.run(["leanc", "-O2", source, "-o", exe], check=True, timeout=60)
            command = [str(exe)]
        with (
            tempfile.TemporaryFile("w+") as cases,
            tempfile.TemporaryFile("w+") as results,
        ):
            expected = []
            for rows in histories(many):
                model, actual = compare(rows)
                cases.write(json.dumps(model, separators=(",", ":")) + "\n")
                expected.append(actual)
            cases.seek(0)
            subprocess.run(command, stdin=cases, stdout=results, check=True, timeout=60)
            results.seek(0)
            bad = 0
            for i, (got, want) in enumerate(zip(expected, results, strict=True)):
                if got != want.strip():
                    if not bad:
                        cases.seek(0)
                        print(
                            "First difference",
                            i,
                            "Python",
                            got,
                            "Lean",
                            want.strip(),
                            next(itertools.islice(cases, i, None)),
                        )
                    bad += 1
            print(len(expected), "histories,", bad, "differences")
            return int(bool(bad))


if __name__ == "__main__":
    raise SystemExit(main())
