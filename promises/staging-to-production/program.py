import json
import subprocess
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from harness_core import desk, landing, live, live_release, paths, promotion, readings, who_read

MODEL, gives = ("Promotion.tla", "Answers.tla", "Answers.cfg"), tuple
ANEW = 'java -cp "${TLA_JAR:-$HOME/.local/share/tla2tools.jar}" tlc2.TLC -metadir "$AT" -config Answers.cfg Answers.tla'


def complete(rows):
    questions = {json.dumps(row[:-3] if row[0] == "predict" else row[:-1]) for row in rows}
    return len(questions) == len(rows) and Counter(row[0] for row in rows) == {
        "votes": 16,
        "parts": 16,
        "send": 4608,
        "recover": 36,
        "back": 73,
        "predict": 168,
    }


def read(lines):
    rows = {json.loads(line) for line in lines if line.startswith('"<<')}
    answers = [json.loads(line.replace("<<", "[").replace(">>", "]").replace("TRUE", "true").replace("FALSE", "false")) for line in rows]
    return sorted(answers)


def release(n):
    return promotion.Release(str(n), (f"{n:040x}", f"{n + 10:040x}"), (f"{n:064x}", f"{n + 10:064x}"))


KEEP_A_REVERT_B = """for repo in A B; do
    git init -qb main "$repo"
    cd "$repo"
    git config user.name reader
    git config user.email reader@example.org
    printf '[live]\\nline="main"\\nread="landed"\\n' >.harness.toml
    git add .harness.toml
    git commit -qm "start $repo" -- .harness.toml
    git rev-parse HEAD
    git switch -qc part
    echo 1 > "$repo"
    git add "$repo"
    git commit -qm "piece $repo" -- "$repo"
    git rev-parse HEAD
    git switch -q main
    git merge -q --no-ff -m "join $repo" part
    git rev-parse HEAD
    if test "$repo" = A; then
        echo 2 >> A
        git commit -qm "next part" -- A
    else
        git revert --no-edit -m 1 HEAD >/dev/null
    fi
    git rev-parse HEAD
    cd ..
done"""


class VoteHistory(live_release.Project):
    def __init__(self, home):
        self.config = paths.resolve()
        self.roots = (home / "A", home / "B")


def merge_votes(home):
    a0, piece, a1, a2, b0, other, b1, b2 = subprocess.check_output(["sh", "-ec", KEEP_A_REVERT_B], cwd=home, text=True, timeout=30).splitlines()
    project = VoteHistory(home)
    versions = [(a0, b0), (a1, b1), (a2, b2)]
    tips = {"A1": piece, "B1": other, "B2": b2}

    def word(tip, yes):
        return who_read.Word(f"reading {tip}", 1, 1, tip, yes, (tip,), 1 if yes else 2, ("here", "reader"), "")

    def votes(base, version, refused):
        world = desk.World("here", machines={"here": ""})
        words = [word(tip, True) for tip in (piece, a1, a2, other, b1, b2)]
        if refused:
            words.append(word(tips[refused], False))
        said = landing.Said(world, readings.Known(world), words, {})
        return project.votes(said, versions[base], versions[version])

    return votes


def ask(rows):
    with TemporaryDirectory() as home:
        yield from compare(rows, merge_votes(Path(home)))


def compare(rows, votes):
    one, two = release(1), release(2)
    observed = {
        "exact": one,
        "absent": None,
        "other visit": one,
        "one repo": promotion.Release(one.name, one.commits[:1], one.artifacts[:1]),
        "name": replace(one, name=two.name),
        "commit A": replace(one, commits=(two.commits[0], one.commits[1])),
        "commit B": replace(one, commits=(one.commits[0], two.commits[1])),
        "build A": replace(one, artifacts=(two.artifacts[0], one.artifacts[1])),
        "build B": replace(one, artifacts=(one.artifacts[0], two.artifacts[1])),
    }
    for question, *args in rows:
        if question == "parts":
            commits, builds, answer = args
            row = {"name": one.name, "commits": list((one.commits + two.commits)[:commits]), "artifacts": list((one.artifacts + two.artifacts)[:builds])}
            try:
                live_release.release(row, 2)
                found = True
            except live.Unseen:
                found = False
            what = f"Two repositories, {commits} commits and {builds} builds. Complete?"
        elif question == "votes":
            base, version, no, answer = args
            decision = votes(base, version, no)
            answer, found = (answer, not answer), (decision.refused, decision.approved)
            what = f"From {base} to {version}, no to {no or 'nothing'}. Refused and approved?"
        elif question == "send":
            checked, put, seen, age, healthy, report, current, approved, held, answer = args
            visit = promotion.Visit("now", one, checked, put, seen, 1000 if age else 0, healthy)
            found = promotion.may_send(
                visit,
                "now" if current else "old",
                observed[report],
                1000 + age,
                observed_visit="old" if report == "other visit" else "now",
                approved=approved,
                held=held,
            )
            what = (
                f"Checks {checked}, put {put}, seen {seen}, {age}s after ways, healthy {healthy}, "
                f"sighting {report}, current request {current}, yes {approved}, held {held}. Send?"
            )
        elif question == "recover":
            complete, failed, report, answer = args
            found = promotion.recover(
                one, observed[report], operation="now", observed_operation="old" if report == "other visit" else "now", complete=complete, failed=failed
            )
            what = f"Restart with {report}, complete {complete}, failed {failed}. What next?"
        elif question == "back":
            history, answer = args
            prior = [(release(i), proven, safe) for i, (proven, safe, _) in enumerate(history, 1)]
            refused = {str(i) for i, (_, _, no) in enumerate(history, 1) if no}
            answer = prior[answer - 1][0] if answer else None
            found = promotion.rollback(prior, refused)
            what = f"Previous versions (proven, safe step, refused) {history}. Which release comes back?"
        else:
            n, v, matched, authorized, *answer = args
            old = tuple(release(i).commits for i in range(1, n + 1))
            rebuilt = replace(release(v), artifacts=release(v + 10).artifacts)
            counted = promotion.predictions(old, rebuilt, matched=matched)
            membership = [release(i).commits in counted for i in range(1, 7)]
            found = [len(counted), membership, promotion.automatic(counted + counted, authorized=authorized)]
            what = f"{n} correct predictions, version {v} matched {matched}, authorized {authorized}. Count, membership and automatic after seeing each twice?"
        yield what, answer, found
