import json
from collections import Counter

from harness_core import desk, handed

MODEL, gives = ("Comes.tla", "Answers.tla", "Comes.cfg", "LeadElsewhere.cfg"), tuple
ANEW = """set -e
for name in Comes LeadElsewhere; do
    sed 's/Moods = 1$/Moods = 2/' "$name.cfg" > "$AT/$name.cfg"
    java -Xmx512m -XX:ActiveProcessorCount=2 -XX:+UseParallelGC -cp "${TLA_JAR:-$HOME/.local/share/tla2tools.jar}" tlc2.TLC \
        -workers 1 -noGenerateSpecTE -metadir "$AT/$name" -config "$AT/$name.cfg" -inv Tells Answers.tla
done"""


def complete(rows):
    if not isinstance(rows, list):
        return False
    questions = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 9:
            return False
        where, who, turn, ended, took, stopped, giver, lead, answer = row
        if where not in ("home", "away") or who not in ("giver", "next") or turn not in ("works", "rests"):
            return False
        if not all(isinstance(value, bool) for value in (ended, took, stopped, answer)):
            return False
        if not all(value in ("none", "going", "has") for value in (giver, lead)):
            return False
        questions.add(tuple(row[:-1]))
    sizes = {("home", "giver"): 16, ("home", "next"): 30, ("away", "giver"): 14, ("away", "next"): 28}
    return len(questions) == len(rows) and Counter(q[:3] for q in questions) == {(*key, turn): n for key, n in sizes.items() for turn in ("works", "rests")}


def read(lines):
    rows = {json.loads(line) for line in lines if line.startswith('"<<')}
    answers = sorted(json.loads(row.replace("<<", "[").replace(">>", "]").replace("TRUE", "true").replace("FALSE", "false")) for row in rows)
    return answers if complete(answers) else []


def ask(rows):
    if not complete(rows):
        raise ValueError("Incomplete delivery answers")
    for where, who, turn, ended, took, stopped, giver_note, lead_note, answer in rows:
        giver, lead = ("home", "mcp:giver"), (where, "mcp:lead")
        mine = giver if who == "giver" else lead
        board = desk.World(mine[0], at=4, machines={"home": "", "away": ""}, led={giver: lead})
        board.states = {giver: "cancelled" if stopped else "running", lead: "running"}
        board.states[mine] = "running" if turn == "works" else "completed"
        if took:
            board.heirs.append((2, giver, lead))
        end = 3 if ended else 0
        job = handed.Job("0123456789ab", "away", giver, handed.COMMAND, "Build", 1, end, handed.FINISHED if ended else "", None, "", "", 0, 0, "", end)
        found = handed.World(board, jobs={job.id: job})
        for address, note in ((giver, giver_note), (lead, lead_note)):
            if note == "has":
                found.read[job.id].add(address)
            elif note == "going":
                found.read[handed._GOES + job.id].add(address)
        news, _ = handed._back(found, mine, board.at, at_step=turn == "works")
        results = [key for line in news for key in line.ids if not key.startswith("notice:")]
        question = f"Lead {where}, {who} {turn}. Ended {ended}, taken over {took}, giver stopped {stopped}. Notes (giver, lead) = ({giver_note}, {lead_note}). Which results?"
        yield question, [job.id] if answer else [], results
