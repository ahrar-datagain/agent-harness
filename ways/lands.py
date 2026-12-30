import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

from invented import ENV, HOME, SHOP, TREES, git, harness, note, shop, t3

from harness_core import (
    change_page,
    desk,
    gc,
    live,
    live_setup,
    neighbours,
    neighbours_look,
    paths,
    readings,
    threads,
    who_read,
)

ABOUT = "Three helpers hand in, two get their reader's yes and one a no."

shop()
store = t3(
    *((name, f"{name.upper()} · a piece", "lead") for name in ("one", "two", "three", "four")), ("lead", "LEAD · the shop", ""), ("reader", "READER", "lead")
)
git("switch", "-q", "main")
runs = HOME / "runs"
(SHOP / ".harness.toml").write_text(
    f'[live]\nput = "echo $COMMIT > {runs}"\nseen = "cat {runs}"\ncheck = "git grep -q price $COMMIT"\nyes = "nobody"\nread = "landed"\nline = "main"\n'
)
git("add", ".harness.toml")
git("commit", "-qm", "Say how it goes live")
git("config", "user.name", "a")
git("config", "user.email", "a@example.org")
git("push", "-q", "origin", "main")


def commit(name: str) -> str:
    return subprocess.run(["git", "rev-parse", name], cwd=SHOP, env=ENV, check=True, capture_output=True, text=True).stdout.strip()


runs.write_text(commit("main"))
no_service_begins = HOME / "bin/systemd-run"
no_service_begins.parent.mkdir()
no_service_begins.write_text("#!/bin/sh\nexit 1\n")
no_service_begins.chmod(0o755)
ENV["PATH"] = f"{no_service_begins.parent}:{os.environ['PATH']}"
config = paths.resolve()
neighbours_look.ALL_S = 0


def _nothing(root: Path, *, ahead: bool = False, lands: bool = False) -> None:
    pass


live.begin = _nothing


def look() -> None:
    neighbours.wants(config.state, str(SHOP), time.time())
    neighbours_look.look(config, asked=neighbours.asked(config.state), memory=neighbours_look.Memory())


def catch_up() -> None:
    while any(one.itself for one in who_read.heard(config.state, time.time())[1]):
        who_read.look(config.state, threads.machine(), time.time(), at_once=True)


look()
look()
catch_up()
tips, first = dict[str, str](), commit("main~1")


def hand_in(step: str, line: str, verdicts: dict[str, str]) -> None:
    rows = list[dict[str, object]]()
    for name, said in verdicts.items():
        at, n = TREES / f"t3-{name}", len(tips)
        git("worktree", "add", "-qb", f"t3/{name}", str(at), line)
        (at / f"src/{name}.py").write_text(f"{name} = {n}\n")
        git("add", ".", at=at)
        git("commit", "-qm", f"Piece {name}", at=at)
        tips[name] = commit(f"t3/{name}")
        harness(
            step,
            "desk",
            "say",
            f"Piece {name} is there.",
            "--ready",
            "--unit",
            name.upper(),
            "--asked",
            "This piece.",
            "--seen",
            "It works at 10:30.",
            "--not-done",
            "nothing",
            "--different",
            "nothing",
            "--people",
            "The first item is in the list." if name == "one" else "nothing",
            me=f"mcp:{name}",
            at=at,
        )
        now = time.time()
        rows.append(
            {
                "id": f"{n:08x}",
                "thread": f"mcp:{name}",
                "unit": name.upper(),
                "lead": "environment-here\tmcp:lead",
                "repo": first,
                "base": commit(line),
                "tip": tips[name],
                "round": 1,
                "target": "{}",
                "own": "claudeAgent/claude-opus-5-6",
                "at": now,
                "state": said,
                "began": now,
                "ended": now,
                "reader": "environment-here\tmcp:reader",
                "model": "codex/gpt-6.3-astra",
                "found": json.dumps(["HIGH src/two.py:1 wrong"] if said == "fix" else []),
            }
        )
    with readings.writing(config.state) as db:
        names = [*rows[0]]
        db.executemany(f"INSERT INTO readings({', '.join(names)}) VALUES({', '.join(f':{x}' for x in names)})", rows)
    if first_item := next((row for row in rows if row["unit"] == "ONE"), None):
        id_, tip, ended = str(first_item["id"]), tips["one"], first_item["ended"]
        answer = f"For people: You can see the first item in the list.\nShown: First item | Missing | In the list\n## Verdict\nVERDICT {id_} GO {tip}"
        if isinstance(ended, float):
            readings.show(config.state, {id_: readings.verdict(answer, id_, tip)}, ended)
    look()


hand_in("1-ready", "main", {"one": "go", "two": "fix", "three": "go"})
harness("2-lands", "live", "go", "--by-itself", "--lands")
until = time.monotonic() + 30
while runs.read_text().strip() != commit("main") and time.monotonic() < until:
    time.sleep(0.5)
there = [
    name
    for name, tip in tips.items()
    if subprocess.run(["git", "merge-base", "--is-ancestor", tip, runs.read_text().strip()], cwd=SHOP, env=ENV).returncode == 0
]
note("3-live", f"Live now: {', '.join(there) or 'nothing new'}. Files there: {', '.join(sorted(x.name for x in Path(SHOP / 'src').glob('*.py')))}")
pages, names = change_page.records(SHOP, "SHOP")
for site in change_page.make("SHOP", pages, names, {}).values():
    for path, body in site.items():
        if path.endswith(".html"):
            note("3-change", body.decode().partition("<h1>")[2].partition("</h1>")[0])
git("push", "-q", "origin", "main")
hand_in("4-ready", "origin/main", {"four": "go"})
gh = HOME / ".local/bin/gh"
gh.parent.mkdir(parents=True, exist_ok=True)
gh.write_text(f"""#!/bin/sh
state=OPEN; [ -f "$HOME/merged" ] && state=MERGED
case "$1 $2" in
"pr list") echo '[{{"number": 7, "state": "'$state'", "headRefOid": "{tips["four"]}", "mergeable": "MERGEABLE", "statusCheckRollup": [{{"name": "test", "conclusion": "SUCCESS"}}]}}]' ;;
"pr merge") git push -q origin "$(git commit-tree "$6^{{tree}}" -p origin/main -m 'Piece four (#7)'):refs/heads/main"; touch "$HOME/merged" ;;
"api "*) echo true ;;
esac
""")
gh.chmod(0o755)
(SHOP / ".harness.toml").write_text('[live]\nline = "origin/main"\n')
harness("4-pull-request", "live", "go", "--by-itself", "--lands")
at_github = subprocess.run(["git", "--git-dir", str(HOME / "hub.git"), "log", "--format=%s", "main"], env=ENV, capture_output=True, text=True).stdout
note("4-pull-request", f"On the main line at GitHub:\n{at_github}")
with sqlite3.connect(store) as db:
    db.execute("UPDATE orchestration_v2_projection_runs SET status='completed'")
    db.execute(
        """UPDATE orchestration_v2_projection_threads SET payload_json=json_set(payload_json,
        '$.worktreePath',? || substr(thread_id,5),'$.branch','t3/' || substr(thread_id,5), '$.settledOverride','settled',
        '$.settledAt','2000-01-01T00:00:00Z') WHERE thread_id IN ('mcp:one','mcp:three')""",
        (str(TREES / "t3-"),),
    )
(TREES / "t3-three/unsaved").write_text("keep me")
gc.hourly(config)
for name in ("t3-one", "t3-three"):
    note("5-clean", f"{name} still here: {(TREES / name).exists()}")

lead = threads.machine(), "mcp:lead"
if desk.world(config.state, lead[0]).now((desk.PART, first)) != lead:
    desk.leads(config.state, desk.world(config.state, lead[0]), lead, [first], time.time())
world = desk.world(config.state, lead[0])
live_setup.look(config, world, {first: SHOP}, time.time())
harness("6-setup", "desk", me=lead[1])
harness("6-setup", "live", "prepare", "--help", me=lead[1])
harness("6-setup", "live", "allow", me=lead[1])
