import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from invented import ENV, HOME, SHOP, TREES, comes, git, harness, note, put, shop, t3

from harness_core import (
    change_page,
    desk,
    gc,
    live,
    live_setup,
    machine_sample,
    machines,
    neighbours,
    neighbours_list,
    neighbours_look,
    paths,
    processes,
    readings,
    threads,
    ticket_stays,
    waits,
    who_read,
)
from harness_core.ways_go import FAILS

ticket_stays.look = lambda *a, **kw: None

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


def released() -> bool:
    revision = runs.read_text().strip()
    return revision == commit("main") and any(one.state == live.LIVE and one.new == revision for one in live.runs(config, SHOP))


if not waits.until(released, 30, pause=0.5):
    raise RuntimeError("The main line has no completed release receipt.")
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

shops = HOME / "shops"
shops.mkdir()
east, west, counter, visitor = "east", "west", "counter", "visitor"
stage = shops / "running"
count = shops / "calls"
route = shops / "ssh"
route.write_text("""#!/bin/sh
while [ "$1" != -- ] && [ "$#" -gt 0 ]; do shift; done
case "$2" in east|west|counter|visitor|archive) ;; *) exit 255;; esac
test ! -f "$(dirname "$0")/$2/offline" || exit 255
case "$3" in
    *" -I -c "*) export HOME="$(dirname "$0")/$2"; cd "$HOME" || exit 1; exec /bin/sh -c "$3";;
    *" live --project-request;"*) ;; *) exit 255;; esac
export HOME="$(dirname "$0")/$2"
export PATH="$SHOP_PATH"
cd "$HOME" || exit 1
if test -f lose-reply || test -f lose-result; then
    reply=$("$HOME/.local/bin/harness" live --project-request) || exit 1
    case "$reply" in
        *'"phase": "prepare"'*) if test -f lose-reply; then rm lose-reply; exit 255; fi;;
        *'"state": "live"'*) if test -f lose-result; then rm lose-result; exit 255; fi;;
    esac
    printf '%s\\n' "$reply"
    exit 0
fi
exec "$HOME/.local/bin/harness" live --project-request
""")
route.chmod(0o755)


def shop_env(name: str) -> dict[str, str]:
    tools = f"{shops}:{ENV['PATH']}"
    return ENV | {"HOME": str(shops / name), "PATH": tools, "SHOP_PATH": tools, "T3CODE_THREAD_ID": "mcp:lead", "GIT_ALLOW_PROTOCOL": "file"}


def shop_root(name: str) -> Path:
    return shops / name / "Documents/shop"


def command(name: str, *args: str, writer: str = "") -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, "-m", "harness_cli", *args]
    env, cwd = shop_env(name), shop_root(name)
    if writer:
        env["T3CODE_THREAD_ID"] = f"mcp:{writer}"
        cwd = shops / name / ".t3/worktrees/shop" / writer
    end = time.monotonic() + 90
    with subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True) as proc:
        try:
            while True:
                for origin in (east, west, counter, visitor):
                    if state_of(origin).is_dir():
                        neighbours.alive(state_of(origin))
                try:
                    stdout, stderr = proc.communicate(timeout=min(neighbours.ALIVE_S / 2, end - time.monotonic()))
                    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= end:
                        raise
        finally:
            processes.finish_group(proc)


def state_of(name: str) -> Path:
    return shops / name / ".local/state/agent-harness"


def make_shop(name: str, *, prior: bool = False, packaged: bool = False, writer: str = "") -> None:
    folder = shop_root(name)
    folder.parent.mkdir(parents=True)
    if name == east:
        git("init", "-q", "-b", "main", str(folder), at=shops)
        release = (
            'check="harness release ready $COMMIT"\nseen="harness release seen"\nlook="harness release look"\nput="harness release put $COMMIT $PLACE"'
            if packaged
            else f'check="git grep -q price $COMMIT"\nseen="cat {stage}"\nput="shop-put $COMMIT"'
        )
        if writer:
            release = release.replace("shop-put $COMMIT", "harness release put $COMMIT $PLACE")
        (folder / ".harness.toml").write_text(f"""[live]
line="main"
read="landed"
{'aside=[".harness.toml"]' if prior else 'coordination="required"'}
yes="nobody"
{release}
[ways]
price="python3 -c 'from price import price; assert price(2) == 6; print(price(2))' > $OUT/price"
""")
        for text, message in (("n * 3", "Set a price"), ("3 * n", "Update the price")):
            (folder / "price.py").write_text(f"def price(n): return {text}\n")
            git("add", "price.py", ".harness.toml", at=folder)
            git("commit", "-qm", message, at=folder)
    else:
        shutil.copytree(shop_root(east), folder)
    program = shops / name / ".local/bin/harness"
    program.parent.mkdir(parents=True)
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m harness_cli "$@"\n')
    program.chmod(0o755)
    setup = """from invented import t3, HOME, SHOP
from harness_core import desk, paths, neighbours_look, machine_sample, own_changes, who_read, waits, live, ticket_stays
ticket_stays.look=lambda *a,**kw:None
import sys,time
name = sys.argv[1]
store = t3(("lead","LEAD · the Shop",""),("guard","GUARD","lead"),("reader","READER","lead"),own=sys.argv[3])
(store.parent/"environment-id").write_text(name)
config = paths.resolve()
machine_sample.tend(config)
if sys.argv[3]:
    from harness_core import landing
    landing.begins(config, SHOP, time.time())
live.begin = lambda *a, **kw: None
if name == sys.argv[2]:
    desk.leads(config.state,desk.world(config.state,name),(name,"mcp:lead"),[own_changes.identity(SHOP)],time.time())
for _ in range(2):
    neighbours_look.look(config,asked=())
def caught_up():
    who_read.look(config.state,name,time.time(),at_once=True)
    return not any(x.itself for x in who_read.heard(config.state,time.time())[1])
if not waits.until(caught_up, 10):
    raise RuntimeError("Review history was unavailable")
neighbours_look.look(config,asked=())
"""
    subprocess.run(
        [sys.executable, "-c", setup, name, west if prior and not writer else east, writer],
        check=True,
        cwd=folder,
        env=shop_env(name) | {"PYTHONPATH": os.pathsep.join([str(Path(__file__).resolve().parent), os.environ.get("PYTHONPATH", "")])},
        timeout=30,
    )


make_shop(east)
with ThreadPoolExecutor(2) as copies:
    list(copies.map(make_shop, (west, counter, visitor)))
base = subprocess.check_output(["git", "rev-parse", "main~1"], cwd=shop_root(east), env=ENV, text=True).strip()
candidate = subprocess.check_output(["git", "rev-parse", "main"], cwd=shop_root(east), env=ENV, text=True).strip()
stage.write_text(base)


def report_from(place: str) -> dict:

    with neighbours.opened(state_of(place)) as db:
        report = {k: value for k, (_, value) in neighbours_list.own(db, place).items()}
    offer = report["threads"]["offer"]
    offer["host"] = machine_sample.report(paths.resolve(env=shop_env(place)))
    return report


reports = {place: report_from(place) for place in (east, west, counter, visitor)}


def shop_put(name: str) -> Path:
    return shops / name / ".local/bin/shop-put"


def install_put(name: str) -> None:
    shop_put(name).write_text(f'#!/bin/sh\necho "$1" >> "{count}" && echo "$1" > "{stage}"\n')
    shop_put(name).chmod(0o755)


install_put(west)


def connect(name: str, others: list[str]) -> None:
    config = paths.resolve(env=shop_env(name))
    expiry = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    tables = {other: "helpers" if visitor in (name, other) else "machines" for other in others}
    config.config.mkdir(parents=True, exist_ok=True)
    config.host_toml.write_text(
        "".join(
            f"[{table}.{other}]\nany=true\nssh='{other}'\nfolder='~/runs'\npython='python3'\nuv='uv'\ncheckouts=['~/Documents/shop']\n"
            for other, table in tables.items()
        )
    )
    linked = {}
    with sqlite3.connect(shops / name / ".t3/userdata/statev2.sqlite") as db:
        for other, table in tables.items():
            put(db, "peer_environment_links", environment_id=other, label=other, access="full-access", expires_at=expiry, urls_json="[]", fenced=1)
            if table == "machines":
                comes(other, config.state, reports[other])
                with neighbours.writing(config.state) as peers:
                    put(peers, "lines", name=other, id=other, tried=time.time(), rest=0.0)
            else:
                remote = reports[other]["threads"]["offer"]
                limited = remote | {"links": [], "projects": [{"id": "p", "repos": [base], "base": "", "server": False}]}
                linked[other] = dict(name=other, auto=False, route=neighbours_list.digest(machines.only_helpers(config)[other]), offer=limited, at=time.time())
    with neighbours.writing(config.state) as peers:
        neighbours_list.keep(peers, time.time(), connected=linked, called=name)


connect(east, [west, counter, visitor])
connect(west, [east, counter])
connect(counter, [east, west])
connect(visitor, [east])


def stale_schedule(name: str) -> bool:
    private = state_of(name) / "live" / base[:16] / "participation.json"
    held = private.with_name("aside")
    policy = shop_root(name) / ".harness.toml"
    original = policy.read_text()
    before = stage.read_text()
    private.rename(held)
    try:
        policy.write_text(original.replace('coordination="required"', ""))
        result = command(name, "live", "--json", "go", "--by-itself")
        return bool(result.returncode) and stage.read_text() == before
    finally:
        policy.write_text(original)
        held.rename(private)


def go_live(name: str) -> dict[str, str]:
    response = command(name, "live", "--json", "go")
    if response.returncode:
        raise RuntimeError(f"{name}: {response.stdout} {response.stderr}")
    (receipt,) = json.loads(response.stdout)
    return receipt


def price_test(name: str) -> None:
    result = command(name, "ways", "--json", "run", "--old", base, "--new", candidate, "price")
    checked = json.loads(result.stdout)
    if result.returncode or (checked["old"], checked["new"], checked["good"]) != (base, candidate, True) or checked["ways"][0]["state"] != "same":
        raise RuntimeError(result.stdout)


def advance_price(formula: str = "n + n + n") -> str:
    target = shop_root(east)
    (target / "price.py").write_text(f"def price(n): return {formula}\n")
    git("add", "price.py", at=target)
    git("commit", "-qm", "Next price", at=target)
    other = shop_root(west)
    git("fetch", "-q", str(target), "main", at=other)
    git("switch", "-q", "-C", "main", "FETCH_HEAD", at=other)
    return subprocess.check_output(["git", "rev-parse", "main"], cwd=target, env=ENV, text=True).strip()


with ThreadPoolExecutor(3) as callers:
    list(callers.map(price_test, (east, west, visitor)))
    preview = command(east, "live", "--json", "allow", "--coordinate")
    if "proposal" not in preview.stdout:
        raise RuntimeError(preview.stdout + preview.stderr)
    plan = json.loads(preview.stdout)
    digest = plan["proposal"]
    capable = {key for key, member in plan["inventory"]["members"].items() if member["available"]}
    if capable != {west}:
        raise RuntimeError(f"Only west has shop-put. The preview named {capable}.")
    note(
        "7-prices",
        f"Clean preview includes the verified installations and a caller-only visitor: {bool(preview.returncode) and set(plan['inventory']['members']) == {east, west, counter, visitor} and visitor not in plan['inventory']['publishers']}.",
    )
    lost_answer = shops / west / "lose-reply"
    lost_answer.touch()
    stopped_setup = command(east, "live", "--json", "allow", "--coordinate", digest)
    waiting = command(west, "live", "--json", "go")
    note(
        "7-prices",
        f"Lost preparation reply stopped the release before confirmation: {not lost_answer.exists() and bool(stopped_setup.returncode and waiting.returncode) and not count.exists()}.",
    )
    attempts = list(callers.map(lambda name: command(name, "live", "--json", "allow", "--coordinate", digest).returncode, (east, east, west)))
    if attempts.count(0) != 1:
        raise RuntimeError(str(attempts))
    note("7-prices", f"Price checks on the same base and candidate passed on east, west and the limited visitor. Leads commissioned: {attempts.count(0)}.")
    old_policy = shop_root(visitor) / ".harness.toml"
    required = old_policy.read_text()
    old_policy.write_text(required.replace('coordination="required"', ""))
    stale = command(visitor, "live", "--json", "go")
    old_policy.write_text(required)
    note("7-prices", f"Stale checkout refused before any delivery: {bool(stale.returncode) and not count.exists()}.")
    note("7-prices", f"Scheduled release stopped with only the authority history left: {stale_schedule(east)}.")
    first_go, other_go = callers.map(go_live, (east, counter))
late = go_live(visitor)
note(
    "7-prices", f"Only west can execute. The lead, counter and west received its receipt: {late['executor'] == west and first_go == other_go == go_live(west)}."
)
note(
    "7-prices",
    f"Same receipt for both callers and the late visitor: {first_go == other_go == late}. Exact candidate: {late['new'] == candidate}. Ran on {late['executor']}.",
)
(shops / east / "offline").touch()
lost = command(visitor, "live", "--json", "go")
(shops / east / "offline").unlink()
with sqlite3.connect(shops / east / ".t3/userdata/statev2.sqlite") as links:
    links.execute("UPDATE peer_environment_links SET access='read-only' WHERE environment_id=?", (visitor,))
revoked = command(visitor, "live", "--json", "go")
note("7-prices", f"Stopped with no contact: {bool(lost.returncode)}. Stopped when return permission was withdrawn: {bool(revoked.returncode)}.")

note("7-prices", f"Scheduled release stopped on the previous executor without its settings: {stale_schedule(west)}.")
west_lead = west, "mcp:lead"
desk.leads(state_of(west), desk.world(state_of(west), west), west_lead, [base], time.time())
reports[west]["threads"]["desk"] = desk.everywhere(state_of(west), time.time(), [west_lead[1]])
comes(west, state_of(east), reports[west])
same = go_live(west)
second = advance_price()
shop_put(west).rename(shop_put(east))
following = go_live(west)
note("8-move", f"The new lead recovered the same receipt: {same == late}. The next candidate ran on {following['executor']}: {following['new'] == second}.")
note("8-move", f"Each candidate went out once, in order: {count.read_text().splitlines() == [candidate, second]}.")

withdrawn = advance_price("n * 3")
desk.say(state_of(west), west_lead, west_lead, "PRICE", time.time(), text="I withdraw PRICE.", tip=withdrawn)
stopped = command(west, "live", "--json", "go")
broken = advance_price("n + 3")
failed = command(east, "ways", "--json", "run", "--old", second, "--new", broken, "price")
fault = json.loads(failed.stdout)
note("8-move", f"Withdrawn candidate stopped: {bool(stopped.returncode) and stage.read_text().strip() == second}.")
note("8-move", f"New pricing fault detected: {failed.returncode == 1 and fault['new'] == broken and fault['ways'][0]['state'] == FAILS}.")

first_route = route
shops = HOME / "cutover"
shops.mkdir()
route = shops / "ssh"
shutil.copy2(first_route, route)
stage, count = shops / "running", shops / "calls"
make_shop(east, prior=True)
make_shop(west, prior=True)
install_put(west)
target = shop_root(east)
base = subprocess.check_output(["git", "rev-parse", "main~1"], cwd=target, env=ENV, text=True).strip()
candidate = subprocess.check_output(["git", "rev-parse", "main"], cwd=target, env=ENV, text=True).strip()
stage.write_text(base)
for place in (east, west):
    reports[place] = report_from(place)
connect(east, [west])
connect(west, [east])
(earlier,) = json.loads(command(west, "live", "--json", "go", "--by-itself").stdout)
if earlier["state"] != live.LIVE or earlier["new"] != candidate:
    raise RuntimeError("The previous publisher could not prove the price release.")


def refresh_local(name: str) -> None:
    code = """import time
from harness_core import live,paths,neighbours_look,who_read,threads,ticket_stays
ticket_stays.look=lambda *a,**kw:None
live.begin=lambda *a,**kw:None
config=paths.resolve()
who_read.look(config.state,threads.machine(),time.time(),at_once=True)
neighbours_look.look(config,asked=())
"""
    subprocess.run([sys.executable, "-c", code], check=True, cwd=shop_root(name), env=shop_env(name), timeout=15)


def refresh(name: str) -> None:
    refresh_local(name)
    comes(name, state_of(east if name == west else west), report_from(name))


desk.leads(state_of(east), desk.world(state_of(east), east), (east, "mcp:lead"), [base], time.time())
allow = ("live", "--json", "allow", "--coordinate")


def review_policy() -> str:
    policy = target / ".harness.toml"
    policy.write_text(policy.read_text().replace("[live]", '[live]\ncoordination="required"'))
    git("add", ".harness.toml", at=target)
    git("commit", "-qm", "Require coordination", at=target)
    guard = subprocess.check_output(["git", "rev-parse", "main"], cwd=target, env=ENV, text=True).strip()
    git("fetch", "-q", str(target), "main", at=shop_root(west))
    stale = command(east, *allow)
    refresh(east)
    unread = command(east, *allow)
    now = time.time()
    desk.say(state_of(east), (east, "mcp:guard"), (east, "mcp:lead"), "GUARD", now, text="Require coordination.", ready=True, tip=guard, branch="guard")
    with readings.writing(state_of(east)) as db:
        put(
            db,
            "readings",
            id="00aa88ee",
            thread="mcp:guard",
            unit="GUARD",
            lead=east + "\tmcp:lead",
            repo=base,
            base=candidate,
            tip=guard,
            round=1,
            target="{}",
            own="codex",
            at=now,
            state="go",
            began=now,
            ended=now,
            reader=east + "\tmcp:reader",
            model="codex/gpt-6.3-astra",
            found="[]",
        )
    refresh(east)
    if not all(json.loads(r.stdout).get("deferred") for r in (stale, unread)):
        raise RuntimeError("Unverified policy was not refused.")
    return guard


guard = review_policy()
previewed = json.loads(command(east, *allow).stdout)
change = previewed["inventory"]["guard"]
note(
    "9-policy",
    f"Stale offer and missing review stopped the change: True. Previous publisher and receipt verified: {change['publisher'] == west and change['receipt']['id'] == earlier['id']}.",
)

digest = previewed["proposal"]
prepared = command(east, *allow, digest)
if not json.loads(prepared.stdout).get("guard_ready"):
    raise RuntimeError(prepared.stdout + prepared.stderr)
unanswered = shops / west / "lose-result"
unanswered.touch()
with ThreadPoolExecutor(2) as requests:
    waiting = list(requests.map(lambda name: command(name, "live", "--json", "go"), (east, east)))
early = command(west, "live", "--json", "go", "--by-itself")
note(
    "9-policy",
    f"Two requests and a lost reply held subsequent work until the old publisher registered the policy: {not unanswered.exists() and all(x.returncode for x in [*waiting, early]) and count.read_text().splitlines() == [candidate, guard]}.",
)
git("switch", "-q", "-C", "main", guard, at=shop_root(west))
refresh(west)
received = go_live(east)
note(
    "9-policy",
    f"One acknowledged guard through the previous publisher: {received == go_live(west) and received['executor'] == west and received['old'] == candidate and received['new'] == guard}.",
)
following_revision = advance_price()
published = go_live(east)
note(
    "9-policy",
    f"Only then the next price went live: {published['new'] == following_revision and count.read_text().splitlines() == [candidate, guard, following_revision]}.",
)


shops = HOME / "appearance"
shops.mkdir()
stage = shops / "running"
make_shop(east, prior=True, writer="guard")
target = shop_root(east)
at = shops / east / ".t3/worktrees/shop/guard"
git("config", "user.name", "a", at=target)
git("config", "user.email", "a@example.org", at=target)
git("remote", "add", "origin", str(target), at=target)
git("update-ref", "refs/remotes/origin/main", "main", at=target)
git("remote", "set-head", "origin", "main", at=target)
program = shops / east / ".local/bin/harness"
program.write_text(f'#!/bin/sh\ntest "$1 $2" = "release put" && echo "$3" > "{stage}"\n')
program.chmod(0o755)


def main_price() -> str:
    return subprocess.check_output(["git", "rev-parse", "main"], cwd=target, env=ENV, text=True, timeout=10).strip()


stage.write_text(main_price())
command(east, "desk", "plan", "--unit", "STYLE", "--nobody").check_returncode()


def update_shop(path: str, text: str) -> tuple[bool, bool]:
    (at / path).write_text(text)
    git("add", path, at=at)
    git("commit", "-qm", "Update the shop", at=at)
    said = command(
        east,
        "desk",
        "say",
        "--json",
        "--ready",
        "--unit",
        "STYLE",
        "Updated the shop.",
        "--asked",
        "Update the shop.",
        "--seen",
        "Checked at 10:30.",
        "--not-done",
        "nothing",
        "--different",
        "nothing",
        "--people",
        "nothing",
        writer="guard",
    )
    said.check_returncode()
    before = main_price()
    command(east, "live", "go", "--by-itself", "--lands").check_returncode()
    joined = main_price()
    command(east, "live", "go", "--by-itself").check_returncode()
    config = paths.resolve(env=shop_env(east))

    def published() -> bool:
        runs = live.runs(config, target)
        return bool(runs and runs[-1].state == live.LIVE and runs[-1].new == joined and stage.read_text().strip() == joined)

    if not waits.until(published, 30, pause=0.3):
        raise RuntimeError("The shop has no completed receipt for the current price.")
    return bool(json.loads(said.stdout)["reading"].get("reader")), joined != before


style = update_shop("shop.css", "a { color: blue; }\n")
delivered_style = stage.read_text().strip()
git("update-ref", "refs/remotes/origin/main", "main", at=target)
price = update_shop("price.py", "def price(n): return 3 * n if n <= 2 else 2 * n\n")
refresh_local(east)
command(east, "live", "go", "--by-itself", "--lands").check_returncode()
command(east, "live", "go", "--by-itself").check_returncode()
head = main_price()
note("11-style", f"The style went live without a reader: {style == (False, True)}.")
note(
    "11-style",
    f"The price waits for a reader, with the style still on main and live: {price == (True, False) and head == delivered_style == stage.read_text().strip()}.",
)

shops = HOME / "delivery"
shops.mkdir()
stage, count = shops / "running", shops / "calls"
route = shops / "ssh"
shutil.copy2(first_route, route)
make_shop(east, prior=True, packaged=True)
make_shop(west, prior=True)
make_shop(counter, prior=True)
target = shop_root(east)
base = subprocess.check_output(["git", "rev-parse", "main~1"], cwd=target, env=ENV, text=True).strip()
candidate = subprocess.check_output(["git", "rev-parse", "main"], cwd=target, env=ENV, text=True).strip()
stage.write_text(base)
work = shop_root(counter)
git("switch", "-qc", "work", at=work)
till = work / ".harness.toml"
till.write_text("[ways]" + till.read_text().split("[ways]")[1])
git("add", ".harness.toml", at=work)
git("commit", "-qm", "Sell without publishing", at=work)
(work / "order").write_text("open")
refresh(counter)
for place in (east, west, counter):
    reports[place] = report_from(place)
connect(counter, [east, west])
connect(east, [west, counter])
connect(west, [east, counter])
with paths.resolve(env=shop_env(west)).host_toml.open("a") as file:
    for label, destination in [("archive", "archive"), ("alias", east)]:
        print(f"[helpers.{label}]\nany=false\ncheckouts=[]\nssh='{destination}'\nfolder='~/runs'\npython='python3'\nuv='uv'", file=file)
(shops / "archive").mkdir()
git("remote", "add", "origin", "https://github.com/example/shop.git", at=shop_root(west))
git("update-ref", "refs/remotes/origin/main", base, at=shop_root(west))
paths.resolve(env=shop_env(west)).leak_denylist.write_text("example-vanished-marker\n")
gh = shops / "gh"
gh.write_text("#!/bin/sh\nprintf 'example/shop\\tWRITE\\n'\n")
gh.chmod(0o755)

effects = r"""root=HOME.parent
ordinary_has=has
def has(base):
    return ordinary_has(base) or (root/'running').read_text().strip()
def take(commit,python,package,*,prepared=None,confirm=None,still=None):
    assert package.read()==b'offline'
    if confirm and not (confirm() and still()):
        return 'not taken', ['changed'], []
    ready=data()/'runtime'/'package'
    ready.mkdir(parents=True,exist_ok=True)
    (ready/'release.json').write_text(json.dumps(dict(installed_revision=commit)))
    write(dict(commit=commit))
    with (root/'installs').open('a') as out: print(HOME.name,commit,file=out)
    return 'took it',[],[]
def looks(*,all_):
    return [],[]
def forward(checkout,commit):
    with (root/'forwards').open('a') as out: print(HOME.name,commit,file=out)
"""
(shops / "sitecustomize.py").write_text(
    r"""from pathlib import Path
import subprocess
from harness_core import live,pulls_ask,ticket_stays
from harness_cli import version_out
ticket_stays.look=lambda *a,**kw:None
live.begin=lambda *a,**kw:None
live.LOOKS=(0,)
root=Path.home().parent
def published(at,old,new,pull):
    subprocess.run(['git','update-ref','refs/remotes/origin/main',new,old],check=True,cwd=at,timeout=10)
    with (root/'calls').open('a') as out:print(new,file=out)
normal=version_out.ask
def drop_answer(place,words,*a,**kw):
    reply=normal(place,words,*a,**kw)
    lose=root/'lost'
    if words[0]=='receive' and place.name=='archive' and lose.exists():
        lose.unlink()
        return version_out.Said("away")
    return reply
version_out.ask=drop_answer
version_out._checked=lambda *a:b'offline'
version_out._released=lambda *a:None
version_out._published=published
pulls_ask.VersionPull.state=lambda *a:'MERGED'
end=b'if __name__ == "__main__":'
"""
    + f"version_out._THERE=version_out._THERE.replace(end,{effects.encode()!r}+end)\n"
)
ENV["PYTHONPATH"] = str(shops) + os.pathsep + os.environ.get("PYTHONPATH", "")

prior_price = command(west, "live", "--json", "go", "--by-itself")
if prior_price.returncode:
    raise RuntimeError(prior_price.stdout + prior_price.stderr)
(previous,) = json.loads(prior_price.stdout)
desk.leads(state_of(east), desk.world(state_of(east), east), (east, "mcp:lead"), [base], time.time())
guard = review_policy()
comes(east, state_of(counter), report_from(east))
refresh(counter)


def preview_delivery() -> dict:
    return json.loads(command(east, *allow).stdout)


stamp = shops / "archive/.local/share/agent-harness/.came.json"
original = stamp.read_bytes()
duplicate = json.loads((shops / "east/.local/share/agent-harness/.came.json").read_bytes())["stamp"]
stamp.write_text(json.dumps(json.loads(original) | dict(stamp=duplicate)))
refused = preview_delivery()
stamp.write_bytes(original)
proposal = preview_delivery()
if not proposal.get("proposal"):
    raise RuntimeError(proposal)
inventory = proposal["inventory"]
ready = command(east, *allow, proposal["proposal"])
if not json.loads(ready.stdout).get("guard_ready"):
    raise RuntimeError(ready.stdout + ready.stderr)
(shops / "lost").touch()
pending = command(east, "live", "--json", "go")
if not pending.returncode or count.read_text().splitlines() != [candidate, guard]:
    raise RuntimeError(pending.stdout + pending.stderr)
git("switch", "-q", "-C", "main", guard, at=shop_root(west))
refresh(west)
delivered = go_live(east)
receivers = live.runs(paths.resolve(env=shop_env(west)), shop_root(west))[-1].installations
note(
    "10-delivery",
    f"One earlier receipt, four separate installations and a single delivery under two labels: {inventory['guard']['receipt']['id'] == previous['id'] and len(receivers) == len({r[2] for r in receivers.values()}) == 4 and set(receivers) == {east, west, counter, 'archive'}}.",
)
note(
    "10-delivery",
    f"Reused stamp refused and the lost answer recovered without resending: {refused.get('deferred') and not (shops / 'lost').exists() and delivered['new'] == guard and len((shops / 'installs').read_text().splitlines()) == 8}.",
)
note(
    "10-delivery",
    f"Archive unregistered and local order preserved: {not (shops / 'archive/.t3').exists() and inventory['members'][counter]['observer'] and (work / 'order').read_text() == 'open' and not any(s.startswith(('archive ', 'counter ')) and guard in s for s in (shops / 'forwards').read_text().splitlines())}.",
)
