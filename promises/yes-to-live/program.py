import functools
import itertools
import json
import os
import subprocess
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from harness_core import calm_git, desk, landing, live, parity, readings, who_read

MODEL, gives = ("YesToLive.tla", "Answers.cfg"), tuple
ANEW = 'java -cp ~/.local/share/tla2tools.jar tlc2.TLC -metadir "$AT" -config Answers.cfg YesToLive.tla'
STATE = {"yes": readings.GO, "no": readings.FIX, "mended": readings.FIX, "open": readings.OPEN}
SHOP = """git init -qb main shop; cd shop; git config user.name a; git config user.email a@example.org
printf '[live]\nline = "main"\nread = "landed"\n' > .harness.toml; git add .; git commit -qm start; echo start $(git rev-parse HEAD)
for x in piece-1:main piece-2:piece-1 top-1:piece-1; do git checkout -qb ${x%:*} ${x#*:}
echo 1 > ${x%:*}; git add .; git commit -qm ${x%:*}; echo ${x%:*} $(git rev-parse HEAD); done"""


def complete(rows):
    return len({json.dumps(row[:-1]) for row in rows}) == len(rows) and Counter(row[0] for row in rows) == {
        "What may go onto the main line?": 245,
        "What comes off the main line?": 245,
        "What is on the main line?": 245,
        "How far does the next version go?": 673,
        "When may all of it be sent?": 438,
    }


def read(lines):
    rows = {x[1:-1].replace("\\", "") for x in lines if x.startswith('"<<')}
    return [json.loads(x.replace("<<", "[").replace(">>", "]").replace("{", "[").replace("}", "]")) for x in sorted(rows)]


def ask(rows):
    home, me, found = Path(os.environ["HOME"]), ("here", "somebody"), []
    tips = dict(x.split() for x in subprocess.check_output(["sh", "-ec", SHOP], cwd=home, text=True).splitlines())
    named = {tip: name for name, tip in tips.items()}
    go = live.Go(home / "shop", "")
    lands = landing.Lands(go.config, go.root)
    lands.keeps(watch=tips["start"], since=0.0)
    who_read._keep(lands.state, "", {"": ""}, 0.0)
    for where, name in (
        (live, "begin"),
        (live, "call"),
        (live, "_keep"),
        (live.Go, "_now_live"),
        (live.Go, "_says"),
        (live.Go, "_there"),
        (live.Go, "_watches"),
        (who_read, "hears"),
        (who_read, "_keep"),
    ):
        patch.object(where, name).start()
    parity.read, calm_git.look, live.plan, live.store = map(functools.cache, (parity.read, calm_git.look, live.plan, live.store))
    patch.object(landing, "said", lambda *_: said).start()
    patch.object(landing.Lands, "line", lambda _: at).start()
    patch.object(landing.Lands, "_forward", lambda _, __, new: found.append(new) or "").start()

    @functools.cache
    def then(at, step):
        name, n, how = step
        its = [x for x in lands.joins(at) if named[x.tip].startswith(name) and bool(x.back) == (how == "on")]
        if how == "on":
            return lands._joined(at, [landing.Piece(tips[f"{name}-{n}"], [], name, prior=its[-1] if its else None)])[0]
        return lands._commits(lands._reverse(at, its[-1].commit)[0], at, landing.Piece(its[-1].tip, [], name, kind="remove", prior=its[-1]))

    for question, piece, top, line, runs, model in rows:
        world = desk.World("here", machines={"here": ""})
        reads = readings.Known(world)
        for name, base, words in ("piece", tips["start"], piece), ("top", tips["piece-1"], top):
            for n, word in enumerate(words, 1):
                tip, when, state = tips[f"{name}-{n}"], 1e6 + n, STATE[word]
                reads.add(readings.Reading(f"{name}-{n}", me, name, me, "", base, tip, n, 1, state, me, "", [], "", 0, when, when, when, when, {}, when))
                world.verdicts[tip] = state
                if n == len(words):
                    world.lines.append(desk.Line(me, name, me, True, "", "", "", tip, "", when, when, said=when))
        said = landing.Said(world, reads, who_read.with_verdicts([], reads), {})
        steps = [*itertools.accumulate(map(tuple, line), then, initial=tips["start"])]
        old, at = steps[runs], steps[-1]
        its = lands.joins(at)
        lands.out = {x.tip: x for x in its if x.back}
        found.clear()
        if question == "What may go onto the main line?":
            for x in reads.readings:
                lands._moves(at, x.id, [landing.Piece(x.tip, world.lines)])
        elif question == "What comes off the main line?":
            found += [named[x] for x in lands.refused(said, at, its)]
        elif question == "What is on the main line?":
            found += {*tips} & {*lands._git("ls-tree", "--name-only", at).split("\n")}
        elif question == "How far does the next version go?":
            found += [steps.index(x) for x in {live.ready(go.config, go.root, go.how, old, 2e6, tip=at).commit} - {""}]
        else:
            go._goes(run := live.Run("", old, at, 0))
            found.append("at once" if run.state != live.NOT_OUT else "never again" if live._tried([run], at) else "once the no has ended")
        yield f"piece: {', '.join(piece)}. top: {', '.join(top)}. The main line: {line}, {runs} of it live. {question}", sorted(model), sorted(found)
