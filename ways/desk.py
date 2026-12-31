import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from invented import HOME, SHOP, git, harness, note, put, shop, t3

from harness_cli import hourly
from harness_core import desk, fresh_readers, host, machine_sample, move_t3, neighbours_look, paths, readings, t3_list, threads

ABOUT = "A helper hands in an order list, hears the answer and moves to the lead who handles deliveries, and all open pieces stand in one graph."

shop()
(HOME / ".local/bin").mkdir(parents=True, exist_ok=True)
(HOME / ".local/bin/systemd-run").symlink_to("/bin/true")
t3(
    ("lead", "LEAD · the shop", ""),
    ("helper", "ORDERS · the list loads at once", "lead"),
    (
        "dispatch",
        "CAPTAIN · Deliveries · send orders to the right shop (SHOP-6, 8)",
        "lead",
    ),
    ("labels", "SHOP-8 · print delivery labels", "lead"),
    ("stock", "CAPTAIN · Stock · count boxes (SHOP-6)", "lead"),
    ("boxes", "SHOP-6 · choose boxes", "lead"),
)
lead, helper, dispatch = "mcp:lead", "mcp:helper", "mcp:dispatch"
neighbours_look.look(paths.resolve(), asked=())
harness("1-empty", "desk", me=lead)
harness("2-word", "desk", "say", "Which list comes first?", "--word", "Orders or prices?", "--until-then", "I do the orders", me=helper)
asked = harness("3-asked", "desk", me=lead)
harness(
    "4-ready",
    "desk",
    "say",
    "The list of orders opens at once.",
    "--ready",
    "--asked",
    "Open the list within one second.",
    "--seen",
    "The list opened in 0.2 s at 10:30.",
    "--not-done",
    "nothing",
    "--different",
    "nothing",
    "--people",
    "The list of orders is there at once.",
    me=helper,
)
harness(
    "4-why",
    "desk",
    "say",
    "--before",
    "nothing: The only example has a real address in it.",
    me=helper,
)
harness("5-desk", "desk", me=lead)
harness("6-units", "desk", "units", me=lead)
harness("6-graph", "desk", "graph", me=lead)
harness("6-graph", "desk", "graph", "ORDERS", me=lead)
harness("6-graph", "desk", "graph", "--waits", me=lead)
number = re.search(r"harness desk answer (\w+)", asked)
harness("7-answer", "desk", "answer", number[1] if number else "none", "Orders first", me=lead)
harness("7-answer", "desk", me=helper)
listed = harness("7-word", "desk", "open", "--words", "1", me=lead)
word = re.search(r"^([0-9a-f]{4,64})\s", listed, re.MULTILINE)
harness("7-word", "desk", "note", word[1] if word else "none", "--matter", "Show every delivery", "--to", helper, me=lead)
harness("8-take", "desk", "take", "ORDERS", me=lead)
harness("8-take", "desk", me=lead)
harness("8-take", "desk", "open", me=lead)
harness(
    "9-reader",
    "desk",
    "plan",
    "--reader",
    '{"providerInstanceId": "codex", "model": "gpt-6.3-astra"}',
    "--unit",
    "PRICES",
    me=lead,
)
(SHOP / ".harness.toml").write_text("""
[[review.allowed_models]]
providerInstanceId = "codex"
line = "gpt-astra"
effort = "high"
[[review.allowed_models]]
providerInstanceId = "claudeAgent"
line = "claude-opus"
effort = "high"
""")
git("switch", "-qc", "prices")
(SHOP / "src/prices.py").write_text("def price(n: int) -> int:\n    return n * 4\n")
git("commit", "-qam", "Show the right prices")
git("switch", "-q", "mine")
git("merge", "--no-ff", "-qm", "Join prices", "prices")
harness(
    "9-reader",
    "desk",
    "say",
    "The prices are right.",
    "--ready",
    "--unit",
    "PRICES",
    "--asked",
    "Show the right prices.",
    "--seen",
    "All twenty prices in the list.",
    "--not-done",
    "nothing",
    "--different",
    "nothing",
    "--people",
    "Each price in the list is the right one.",
    me=helper,
)
harness("9-reader", "desk", "say", "--unit", "PRICES", "--people", "The price on the list now matches the price you pay.", me=helper)
harness("9-reader", "desk", me=lead)
home = HOME / ".t3"
(home / "userdata/settings.json").write_text("{}")
(home / "caches").mkdir(exist_ok=True)
stamp = datetime.now(UTC).isoformat()
effort = {
    "id": "effort",
    "type": "select",
    "options": [{"id": level} for level in ("high", "xhigh", "max")],
}
model = {"slug": "claude-opus-5-6", "capabilities": {"optionDescriptors": [effort]}}
profile = {
    "instanceId": "claudeAgent",
    "driver": "claudeAgent",
    "enabled": True,
    "installed": True,
    "status": "ready",
    "checkedAt": stamp,
    "models": [model],
    "usageLimits": {
        "checkedAt": stamp,
        "windows": [{"kind": "weekly", "usedPercent": 15}],
    },
}
(home / "caches/claudeAgent.json").write_text(json.dumps(profile))
config = paths.resolve()
neighbours_look.look(config, asked=())


def launch(new: move_t3.New) -> bool:
    with sqlite3.connect(home / "userdata/statev2.sqlite") as db:
        put(
            db,
            "orchestration_v2_projection_messages",
            message_id=new.order,
            thread_id=new.thread,
            role="user",
            payload_json=json.dumps({"text": new.text}),
        )
        put(
            db,
            "orchestration_v2_projection_runs",
            run_id=new.order,
            thread_id=new.thread,
            ordinal=1,
            status="running",
            payload_json=json.dumps(
                {
                    "startedAt": datetime.now(UTC).isoformat(),
                    "userMessageId": new.order,
                    "modelSelection": new.model,
                }
            ),
        )
    return True


quiet_host = {
    "at": time.time(),
    "cores": 12,
    "cpu_pct": 15,
    "memory_free_gb": 18,
    "memory_total_gb": 24,
    "disk_free_gb": 300,
    "disk_total_gb": 450,
    "disk_wait": 0,
    **host.machine_settings(config)[1],
}
with patch.object(move_t3, "launch", launch), patch.object(machine_sample, "cached", return_value=quiet_host):
    fresh_readers.look(config)
prices = fresh_readers._hands(config.state, "unit = ?", "PRICES")[0]
harness("9-reader", "readings", "--reservation", prices.tip, me=helper)
reader = readings.everywhere(config.state, time.time())["readings"]
note(
    "9-reader",
    f"Claude handed in PRICES. Only Claude can begin. Reader within two minutes (configured high): {[one['target'] for one in reader if one['tip'] == prices.tip and 0 < one['began'] - prices.at <= 120]}",
)
harness("9-reader", "readings", "--days", "1", me=lead)
harness("9-mine", "desk", "mine", helper, me=dispatch)
harness("9-mine", "desk", "mine", helper, "--yes", me=dispatch)
harness("9-mine", "desk", me=lead)
harness("9-orders", "desk", "say", "The order list shows the shop for each delivery.", me=helper)
harness("9-orders", "desk", me=dispatch)
harness("9-return", "desk", "say", "Deliveries are ready. I am back on shop orders.", "--to", lead, me=helper)
harness("9-return", "desk", me=lead)


def out(*words: str) -> str:
    return subprocess.check_output(["git", *words], cwd=SHOP, text=True).strip()


place = HOME / ".local/state/agent-harness/live" / out("rev-list", "--max-parents=0", "HEAD")[:16]
place.mkdir(parents=True, exist_ok=True, mode=0o700)
runs: list[dict[str, object]] = []
old = out("rev-parse", "HEAD")
for n, title in enumerate(("SHOP-7 Open the list at once", "SHOP-7 Show the shop for each delivery", "Round the prices")):
    (SHOP / f"src/part{n}.py").write_text(f"PART = {n}\n")
    git("add", "--", f"src/part{n}.py")
    git("commit", "-qm", f"{title}\n\nOnly-with: SHOP-7")
    runs.append({"id": f"{n}", "old": old, "new": (old := out("rev-parse", "HEAD")), "at": 1.8e9 + n * 9000, "state": "live", "seen_at": 1.8e9 + n * 9000})
(place / "runs.json").write_text(json.dumps({"runs": runs}))
(place / "runs.json").chmod(0o600)
neighbours_look.look(paths.resolve(), asked=())
harness("9-wish", "desk", "graph", "SHOP-7", me=lead)
harness("9-wish", "desk", "graph", "SHOP-7", "--json", me=lead)


def ago(minutes: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="milliseconds")[:23] + "Z"


table = "orchestration_v2_projection_"
with sqlite3.connect(HOME / ".t3/userdata/statev2.sqlite") as db:
    for name, title in (("quiet", "INVOICES · one page each"), ("busy", "STOCK · counted every night"), ("told", "RETURNS · with a reason")):
        id_ = f"mcp:{name}"
        about = {"id": id_, "projectId": "p", "title": title, "worktreePath": str(SHOP)}
        put(db, f"{table}threads", thread_id=id_, project_id="p", title=title, payload_json=json.dumps(about))
        put(
            db,
            f"{table}runs",
            run_id=f"run-{name}",
            thread_id=id_,
            ordinal=1,
            status="completed",
            requested_at=ago(30),
            completed_at=ago(20),
            payload_json=json.dumps({"startedAt": ago(30)}),
        )
        put(
            db,
            f"{table}messages",
            message_id=f"order-{name}",
            thread_id=id_,
            role="user",
            created_at=ago(30),
            updated_at=ago(30),
            payload_json=json.dumps({"text": "Look into it", "createdBy": "agent", "senderThreadId": lead}),
        )
        put(
            db,
            f"{table}messages",
            message_id=f"end-{name}",
            thread_id=id_,
            role="assistant",
            created_at=ago(20),
            updated_at=ago(20),
            payload_json=json.dumps({"text": "I will look **once more** tomorrow."}),
        )
    put(
        db,
        f"{table}provider_threads",
        provider_thread_id="talk",
        thread_id="mcp:busy",
        updated_at=ago(20),
        payload_json=json.dumps({"pendingBackgroundTasks": [{"taskId": "1"}]}),
    )
    put(
        db,
        f"{table}subagents",
        subagent_id="child",
        thread_id=lead,
        child_thread_id="mcp:told",
        status="completed",
        started_at=ago(30),
        completed_at=ago(20),
        updated_at=ago(20),
        completion_delivery_state="delivered",
        payload_json="{}",
    )
neighbours_look.look(paths.resolve(), asked=())
harness("9-rests", "desk", me=lead)
harness("9-rests", "desk", "graph", "--waits", me=lead)
with sqlite3.connect(HOME / ".t3/userdata/statev2.sqlite") as db:
    db.execute(f"UPDATE {table}runs SET status = 'failed' WHERE thread_id = 'mcp:stock'")
neighbours_look.look(config, asked=())
harness("subject", "desk", "take-over", "project", me=lead)
harness("subject", "desk", "say", "--word", "Who chooses the boxes?", "--until-then", "I count them", me="mcp:boxes")
harness("subject", "desk", "say", "I have the order list.", "--word", "Print the shop name?", "--until-then", "I lay out the labels", me="mcp:labels")
question = harness("subject", "desk", me=dispatch)
harness("subject", "desk", me=lead)
number = re.search(r"harness desk answer (\w+)", question)
harness("subject", "desk", "answer", number[1] if number else "none", "Yes, on every label.", me=dispatch)
harness("subject", "desk", me="mcp:labels")

view = desk.glimpse(config.state, threads.machine())
places, _ = t3_list.places(view, view.at, t3_list.activity(config.state))
for thread, (group, key) in sorted(places.items(), key=lambda item: item[1][1]):
    if group:
        note("subject", f"{group['name']} · {view.titles[view.here, thread][0]}")

(SHOP / "orders.html").write_text("<h1>Orders</h1><button>Export CSV</button>")
git("add", "--", "orders.html")
git("commit", "-qm", "Export the orders")
harness(
    "orders",
    "desk",
    "say",
    "The orders have an export button.",
    "--ready",
    "--asked",
    "Build the orders page like the approved mockup.",
    "--seen",
    "Export CSV above the list.",
    "--not-done",
    "nothing",
    "--different",
    "nothing",
    "--people",
    "You can download your orders.",
    me=helper,
)

desk.leads(config.state, desk.world(config.state, threads.machine()), (threads.machine(), lead), [desk.HARNESS[1]], time.time())
then = time.time() - 21 * 86_400
for command in ("since", "readings"):
    os.utime(config.state / "called" / command, (then, then))
neighbours_look.look(config, asked=())
proposed = hourly.propose(config, time.time(), {})
question = harness("reports", "desk", me=lead)
if number := re.search(r"optional views.*?harness desk answer (\w+)", question):
    harness("reports", "desk", "answer", number[1], "Keep the review wait report.", me=lead)
hourly.propose(config, time.time(), proposed)
harness("reports", "desk", me=lead)


def decide_wording() -> None:
    from harness_core import improve
    from harness_core.bench import asking, judge, store, trial

    old, new = "Should I wait for your answer?", "What still blocks me?"
    part = SHOP / "prompt.py"
    part.write_text(f'def ask(moment):\n    return {{"points": [{{"do": "{old}"}}]}}\n')
    config.history_toml.parent.mkdir(parents=True, exist_ok=True)
    config.history_toml.write_text('time_zone = "UTC"\n')
    now = time.time()
    rows = []
    for project in ("orders", "labels", "boxes", "prices", "stock"):
        for i in range(120):
            key = f"{project}-{i}"
            moment = {"id": key, "thread": key, "at": now, "project": project, "ended": True, "shown": [[now, old]], "next": f"Go ahead with {key}"}
            kind, topic = ("A", "waits") if project in ("orders", "labels") else ("C", "")
            rows.append((key, project, key, now, 1, store.packed(moment), kind, topic))
    with store.writing(config.state) as db:
        db.executemany("INSERT INTO moments(id, project, thread, at, ended, data, kind, about) VALUES (?,?,?,?,?,?,?,?)", rows)

    def answer(text: str) -> str:
        return "go" if new in text else "no"

    def decisions(_system: str, cases: list[tuple[str, str]], _pack: int) -> asking.Sorted:
        return asking.Sorted({k: {"came": answer(text), "quote": "Go ahead"} for k, text in cases}, 0, "")

    for second in (False, True):
        with patch.object(asking, "sort", decisions):
            result = trial.run(config.state, f"{part}:ask", second=second, about="waits", pair=(old, new))
        given = judge.give(config.state, result.id)
        cases = given.file.read_text().split("\n## ")[1:]
        given.answers.write_text(json.dumps({str(i): answer(text) for i, text in enumerate(cases, 1)}))
        harness("wording", "bench", "check-the-judge", result.id, "--answers", str(given.answers), me=lead)
        improve.look(config, time.time())
    asked = harness("wording", "desk", me=lead)
    if question := re.search(r"bench wording (\w+).*?harness desk answer (\w+)", asked):
        harness("wording", "bench", "wording", question[1], me=lead)
        harness("wording", "desk", "answer", question[2], "Keep the current question.", me=lead)
    improve.look(config, time.time())
    harness("wording", "desk", me=lead)


decide_wording()


def returned_prices() -> None:
    import sys
    from importlib.util import find_spec
    from pathlib import Path

    if find_spec("harness_core.live_route") is None:
        note("comparison", "No project endpoint is installed. The comparison stays at its source.")
        return
    env = {"HOME": str(HOME), "OUT": str(HOME), "GIT_ALLOW_PROTOCOL": "file", "PATH": os.environ["PATH"], "HARNESS_COLOPHON_BIN": "/bin/false"}
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    result = subprocess.run([sys.executable, Path(__file__).with_name("desk_return.py")], env=env, text=True, capture_output=True, timeout=100, check=True)
    note("comparison", result.stdout)


returned_prices()
