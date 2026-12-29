import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness_core import desk, landing, live, live_pair, live_setup, pulls_ask, readings, staging, who_hears, who_read

MODEL, gives = ("Pair.tla", "Pair.cfg"), tuple
ANEW = 'java -cp "${TLA_JAR:-$HOME/.local/share/tla2tools.jar}" tlc2.TLC -metadir "$AT" -config Pair.cfg Pair.tla'


def complete(rows):
    return (
        len(rows) == 530
        and sum(row[0] == "choose" for row in rows) == 512
        and {(row[1], row[2]) for row in rows if row[0] == "observe"} == {(trial, step) for trial in ("waiting", "late", "unrelated") for step in range(1, 7)}
    )


def read(lines):
    rows = {json.loads(line) for line in lines if line.startswith('"<<')}
    answers = [json.loads(row.replace("<<", "[").replace(">>", "]").replace("TRUE", "true").replace("FALSE", "false")) for row in rows]
    return sorted(answers) if complete(answers) else []


def choices(rows):
    a, b, c, x, y, z, left, right, other = (f"{i:040x}" for i in range(1, 10))
    name = live_pair.key({a: x, b: y})
    offered = {"whole": {b: y, a: x}, "half": {a: x}, "mixed": {a: x, b: z}, "extra": {a: x, b: y, c: z}}

    def records(state, tip, commit):
        return [{}, {tip: commit}, {z: other}, {tip: commit, z: other}][state]

    for _, shape, first, second, yes_a, yes_b, used, ready in rows:
        landed = {a: records(first, x, left), b: records(second, y, right)}
        yes = {tip for tip, approved in ((x, yes_a), (y, yes_b), (z, True)) if approved}
        actual = live_pair.select((a, b), name, offered[shape], landed, yes, {name} if used else set())
        yield f"{shape}, landings {first}/{second}, approvals {yes_a}/{yes_b}, used {used}. Which pair?", (left, right) if ready else None, actual


HISTORY = """for repo in A B; do
    git init -qb main "$repo"
    cd "$repo"
    git config user.name reader
    git config user.email reader@example.org
    echo "$repo" > work
    git add work
    git commit -qm "base $repo" -- work
    git rev-parse HEAD
    git switch -qc part
    echo next >> work
    git commit -qm "piece $repo" -- work
    git rev-parse HEAD
    git switch -q main
    if test "$repo" = A; then
        git merge -q --no-ff -m join part
        git rev-parse HEAD
        echo unrelated > later
        git add later
        git commit -qm unrelated -- later
    else
        git branch waiting
        git update-ref refs/remotes/origin/waiting HEAD
        git merge -q --no-ff -m join part
        git rev-parse HEAD
        git commit-tree part^{tree} -p waiting -m 'Squash PR 7'
    fi
    cd ..
done"""

PROJECT = r"""[live]
line = "main"
promotion = "predict"
repositories = [".", "../B"]
check = '''printf '{"name":"%s","commits":%s,"reversible":true}' "$RELEASE" "$COMMITS"'''
put = "sh switch put"
back = "sh switch back"
seen = 'cat "$TARGET"'
look = 'test -s "$TARGET"'
[ways]
build = '''printf '{"name":"%s","commits":%s,"artifacts":["%064d","%064d"]}' "$RELEASE" "$COMMITS" 3 4'''
read = '''printf '{"operation":"%s","passed":"%s"}' "$OPERATION" "$WAY"'''
"""

SWITCH = r"""set -eu
printf '{"target":"%s","release":%s,"operation":"%s","status":"ok","epoch":"1"}' "$TARGET" "$RELEASE" "$OPERATION" > next
mv next "$TARGET"
echo "$1 $TARGET" >> operations
"""


def verdicts(world, bases, tips, refused):
    known = readings.Known(world)
    writer, reader = ("here", "mcp:writer"), ("here", "mcp:reader")
    for base, tip in zip(bases, tips, strict=True):
        state = readings.FIX if tip == refused else readings.GO
        known.add(readings.Reading(tip[:8], writer, tip, writer, base, base, tip, 1, 1, state, reader, "", [], "", 0, 1, 1, 1, 1, {}))
        world.verdicts[tip] = state
    return landing.Said(world, known, who_read.with_verdicts([], known), {})


def history(home, squash, trial, rows):
    a, x, left, b, y, joined, squashed = subprocess.check_output(["sh", "-ec", HISTORY], cwd=home, text=True, timeout=30).splitlines()
    root, member = home / "A", home / "B"
    old, pins = [a, b], [left, squashed if squash else joined]
    (root / ".harness.toml").write_text(PROJECT)
    (root / "switch").write_text(SWITCH)
    (root / "operations").touch()
    line = "origin/waiting" if squash else "waiting"
    (member / ".harness.toml").write_text(f'[live]\nline="{line}"\nvia="../A"\n')
    before = dict(name="first", commits=old, artifacts=["1" * 64, "2" * 64])
    for target in ("staging", "production"):
        (root / target).write_text(json.dumps(dict(target=target, operation="first", epoch="0", status="ok", release=before)))
    go = live.Go(root, "proof")
    lead = ("here", "mcp:lead")
    world = desk.World("here", machines={"here": ""}, heirs=[(1, (desk.PART, repo), lead) for repo in old])
    unit = f"GO LIVE A {a}"
    sender = ("here", live_setup._PREFIX + desk.key(*lead))
    world.lines.append(desk.Line(sender, unit, lead, False, "", "", "", "", "", 1, 1))
    world.marks[live_setup._approval(root, go.how, a, lead, (unit, 1))] = desk.Mark(1, 0, "", 1)
    pairs = [{a: x, b: "f" * 40}, {a: "e" * 40, b: y}] if trial == "unrelated" else [{a: x, b: y}]
    with patch.object(desk, "spread"):
        for pair in pairs:
            live_pair.record(go.config.state, pair, 1)
    world.marks.update(desk.world(go.config.state, "here").marks)

    def run(step):
        refused = x if trial == "waiting" and step >= 2 else y if trial == "late" and step >= 5 else ""
        facts = verdicts(world, old, (x, y), refused)
        if step == 2:
            ref = "refs/remotes/" if squash else "refs/heads/"
            subprocess.run(["git", "update-ref", ref + line, pins[1], b], cwd=member, check=True, timeout=10)
            if squash:
                pull = {"state": "MERGED", "mergeCommit": {"oid": squashed}, "number": 7}
                with patch.object(pulls_ask, "into", return_value={y: pull}):
                    landing.of(go.config, member)._joined(b, [landing.Piece(y, [])])
        with patch.object(landing, "said", return_value=facts), patch.object(who_read, "hears"):
            worker = staging.Stages(live.Go(root, "proof"))
            if step == 2 and trial == "late":
                with patch.object(worker, "reconcile", side_effect=InterruptedError):
                    worker.work()
            elif step == 4 and worker.data.get("visit"):
                worker.data["visit"]["ways_at"] -= 901
                worker.save(started=worker.data["started"] - 901)
                worker.work(worker.visit().id)
            else:
                worker.work()

    def observed(target):
        return json.loads((root / target).read_text())["release"]["commits"]

    with patch.object(desk, "world", return_value=world), patch.object(who_hears, "matter"):
        for _, _, step, what, staged, promoted, operations in rows:
            try:
                run(step)
                if step == 3:
                    run(step)
            except live.Unseen as exc:
                yield f"{trial}, {what}. Did the program finish?", "yes", exc.said
                return
            except InterruptedError:
                if step != 2 or trial != "late":
                    raise
            else:
                if step == 2 and trial == "late":
                    yield "Did staging reach the interruption before confirmation?", True, False
            expected = (pins if staged else old, pins if promoted else old, sorted(operations))
            actual = (observed("staging"), observed("production"), sorted((root / "operations").read_text().splitlines()))
            yield f"{'Squash' if squash else 'Merge'}, {trial}, {what}. Staging, production and operations?", expected, actual


def ask(rows):
    if not complete(rows):
        raise ValueError("Incomplete pair answers")
    yield from choices(row for row in rows if row[0] == "choose")
    for trial in ("waiting", "late", "unrelated"):
        steps = [row for row in rows if row[:2] == ["observe", trial]]
        for squash in (False, True):
            with TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
                yield from history(Path(home), squash, trial, steps)
