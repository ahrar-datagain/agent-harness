import io
import json
import os
import sqlite3
import sys
import time
from contextlib import chdir, closing, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from invented import HOME, ROOT, SHOP, git, harness, migration, note, put, shop, t3

from harness_core import (
    desk,
    machine_sample,
    machines,
    neighbours,
    neighbours_list,
    neighbours_look,
    own_changes,
    paths,
    places,
)

ABOUT = "Somebody looks which machines have room and what holds each one up."

shop()
harness("0-machines", "machines")
harness("0-machines", "machines", "--details")
harness("0-machines", "machines", "--json")
harness("0-machines", "machines", "--sample")
one, two = "mcp:first", "mcp:second"
A_LATER_SECOND = 1.1
harness("1-claim", "radar", "claim", "src/prices.py", "--goal", "Prices with tax", me=one)
time.sleep(A_LATER_SECOND)
harness("2-claim", "radar", "claim", "src/prices.py", "--goal", "The list", me=two)
harness("3-who", "radar", "who", "src/prices.py", me=two)
harness("4-brief", "brief", me=two)
harness("5-numbers", "migration", "status", me=one)
harness("5-numbers", "migration", "next", me=one)
migration(21, 20)
git("add", ".")
git("commit", "-qm", "A migration")
harness("5-numbers", "migration", "status", me=two)
(SHOP / "src/prices.py").write_text("def price(n: int) -> int:\n    return n * 4\n")
harness("6-radar", "radar", me=one)
harness("7-work", "work", "status", me=one)

store = t3(("first", "Prices", ""), ("second", "The list", "first"))
config = paths.resolve()
assert config.state.is_relative_to(HOME)
neighbours_look.look(config, asked=())
with neighbours.writing(config.state) as db:
    here = "environment-here"
    now = time.time()
    report = neighbours_list.own(db, here)[neighbours_list.THREADS][1]
    room_for_the_second = dict(
        providers=["claudeAgent"],
        read={"claudeAgent": now},
        capacity={"claudeAgent": {"claude-opus-5-6": [[15, now + 3600]]}},
        host=machine_sample.report(config),
    )
    report = report | {"offer": report["offer"] | room_for_the_second}
    neighbours_list.say(db, here, {neighbours_list.THREADS: report}, now)
now_at = datetime.now(UTC)
stamp = now_at.isoformat()
t3_home = HOME / ".t3"
(t3_home / "userdata/settings.json").write_text("{}")
(t3_home / "caches").mkdir(exist_ok=True)
effort = {"id": "reasoningEffort", "type": "select", "options": [{"id": "xhigh"}]}
model = {"slug": "gpt-6.3-astra", "capabilities": {"optionDescriptors": [effort]}}
profile = {
    "instanceId": "codex",
    "driver": "codex",
    "enabled": True,
    "installed": True,
    "status": "ready",
    "checkedAt": stamp,
    "models": [model],
    "usageLimits": {"checkedAt": stamp, "windows": [{"kind": "weekly", "usedPercent": 15}]},
}
opus = {"slug": "claude-opus-5-6", "capabilities": {"optionDescriptors": [effort | {"id": "effort"}]}}
ready = t3_home / "caches/claudeAgent.json"
ready.write_text(json.dumps(profile | {"instanceId": "claudeAgent", "driver": "claudeAgent", "models": [opus]}))
harness("8-place", "work", "place", "The list", "--files", "src/prices.py", me=two)
harness("8-place", "work", "place", "The list", "--files", "src/prices.py", "--json", me=two)
harness("8-vault", "work", "place", "--needs-vault", "The list", "--json", me=two)

with sqlite3.connect(store) as db:
    expiry = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    put(db, "peer_environment_links", environment_id="visitor", label="Visiting PC", access="full-access", expires_at=expiry, urls_json="[]", fenced=1)
    db.commit()
    harness("8-linked", "work", "place", "The list", "--json", me=two)
    config.config.mkdir(parents=True, exist_ok=True)
    host = config.config / "host.toml"
    with host.open("x") as settings:
        settings.write("[helpers.visitor]\nssh='visitor.invalid'\nfolder='~/jobs'\npython='python3'\nuv='uv'\ncheckouts=['~/Documents/shop']\n")
    visitor = machines.only_helpers(config)["visitor"]
    offer = report["offer"] | {"takes": True, "links": [], "running": 0, "readers": 0}
    route = {"name": "visitor", "auto": False, "route": neighbours_list.digest(visitor), "offer": offer, "at": time.time()}
    with neighbours.writing(config.state) as peers:
        neighbours_list.keep(peers, time.time(), connected={"visitor": route})
    harness("8-writer", "work", "place", "The list", "--files", "src/prices.py", me=two)
    direct = {"environmentId": "visitor", "projectId": "p", "workspaceStrategy": {"type": "worktree"}, "message": "Work on the list"}
    decision = places.decide(config, {"tool_name": places.LAUNCH, "tool_input": direct}, two, time.time())
    note("8-writer", json.dumps(decision, sort_keys=True))
    host.unlink()
    db.execute("DELETE FROM peer_environment_links WHERE environment_id='visitor'")
    db.commit()
    harness("8-unlinked", "work", "place", "The list", "--json", me=two)
ready.unlink()

config.config.mkdir(parents=True, exist_ok=True)
(t3_home / "caches/codex.json").write_text(json.dumps(profile))
repo = own_changes.identity(SHOP)
for until in (now_at + timedelta(days=1), now_at):
    (config.config / "starts.toml").write_text(f'provider = "codex"\nuntil = {until.isoformat()}\n[repos]\n"{repo}" = "Shop"\n')
    harness("9-owner", "roster", "advise", "--kind", "writer")
    for tool, order in (
        (places.LAUNCH, {"title": "Prices"}),
        (
            places.DELEGATE,
            {
                "task": "List the prices",
                "target": {
                    "providerInstanceId": "claudeAgent",
                    "model": "claude-opus-5-6",
                },
            },
        ),
    ):
        answer = places.decide(config, {"tool_name": tool, "tool_input": order}, one, time.time())
        note("9-owner", f"{tool} {json.dumps(answer, sort_keys=True)}")

claude = profile | {"instanceId": "claudeAgent", "driver": "claudeAgent", "models": [{"slug": "claude-opus-5-6"}]}
claude["usageLimits"] = {"checkedAt": stamp, "windows": [{"kind": "weekly", "usedPercent": 100}]}
(t3_home / "caches/claudeAgent.json").write_text(json.dumps(claude))
order = {"task": "List the prices", "target": {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-6"}}
for event in (places.DELEGATE, places.BULK):
    call = order if event == places.DELEGATE else {"threads": [{"title": "Prices", "prompt": order["task"], "target": order["target"]}]}
    answer = places.decide(config, {"tool_name": event, "tool_input": call}, one, time.time())
    note("10-full", f"{event} {json.dumps(answer, sort_keys=True)}")

desk.leads(config.state, desk.world(config.state, here), (here, one), [repo], time.time())
(config.config / "starts.toml").write_text(f'provider = "codex"\nuntil = {(now_at + timedelta(days=1)).isoformat()}\nall_projects = true\n')
provider, name = "antigravity", "gemini-4-carbon"
(config.config / "start-roles.toml").write_text(f'[[allow]]\nrepos = ["{repo}"]\nrole = "research"\nprovider = "{provider}"\nmodel = "{name}"\n')
(t3_home / "userdata/settings.json").write_text(json.dumps({"providerInstances": {provider: {"driver": provider}}}))
level = {"id": "thought_level", "type": "select", "options": [{"id": "high"}]}
researcher = {"slug": name, "capabilities": {"optionDescriptors": [level]}}
(t3_home / f"caches/{provider}.json").write_text(json.dumps(profile | {"instanceId": provider, "driver": provider, "models": [researcher]}))
request = {
    "clientRequestId": "compare-rates",
    "title": "Compare public rates",
    "message": "Which public rates changed this month?",
    "notifyOnCompletion": True,
    "modelSelection": {"instanceId": provider, "model": name, "options": {"thought_level": "high"}},
}
carrier = harness("11-research", "work", "research", text=json.dumps(request), me=one)
if carrier:
    decision = places.decide(config, {"tool_name": places.LAUNCH, "tool_input": json.loads(carrier)}, one, time.time())
    note("11-research", json.dumps(decision, sort_keys=True))


def windows() -> None:
    import harness_cli
    from harness_cli import rules_windows
    from harness_core import radar_windows

    home = HOME / "computer"
    data = home / ".t3/userdata"
    data.mkdir(parents=True)
    (data / "environment-id").write_text("windows")
    (data / "settings.json").write_text(json.dumps({"providerInstances": {"shop": {"driver": "antigravity"}}}))
    for folder in (home / ".claude", home / ".codex", home / ".gemini", rules_windows.antigravity(data, "shop") / "config"):
        folder.mkdir(parents=True)
    rule = "- **Visible project threads.** Show the person who checks each order."
    (home / ".codex/AGENTS.override.md").write_text("Use the shop ledger.")
    received = rules_windows.project(home, "windows", rule, {}, "shop", False, True, set(), 24000)
    note("12-windows", f"Native guidance in {received['installed']}. Unverified: {received['issues']}")
    checked = rules_windows.project(home, "windows", rule, received["receipts"], "shop", False, False, set(), 24000)
    note("12-windows", f"Read back {checked['installed']}. Unverified: {checked['issues']}")
    (home / ".gemini/GEMINI.md").unlink()
    restored = rules_windows.project(home, "windows", rule, received["receipts"], "shop", False, True, set(), 24000)
    note("12-windows", f"Put back the missing managed file in {restored['changed']}.")
    withdrawn = rules_windows.project(home, "windows", "", received["receipts"], "shop", False, True, set(), 24000)
    note("12-windows", f"Removed managed guidance from {withdrawn['changed']}.")
    group = home / "shops"
    with closing(sqlite3.connect(data / "statev2.sqlite")) as db, db:
        db.executescript((ROOT / "ways/t3_tables.sql").read_text())
        for key in ("fruit", "bread"):
            repo = group / key
            repo.mkdir(parents=True)
            git("init", "-qb", "main", at=repo)
            git("commit", "--allow-empty", "-qm", key, at=repo)
            put(db, "projection_projects", project_id=key, title="Shop", workspace_root=f"X:/shops/{key}")
            put(db, "orchestration_v2_projection_threads", thread_id=f"prices-{key}", project_id=key, title="Prices", payload_json="{}")

    mapped = radar_windows._windows
    command = (sys.executable, "-I", "-S", "-B", "-X", "utf8", "-")
    with (
        chdir(group / "fruit"),
        patch.dict(os.environ, HOME=str(home), T3CODE_HOME=str(home / "wsl")),
        patch.object(radar_windows, "_windows", lambda path: mapped(Path("/mnt/x") / path.relative_to(home))),
        patch.object(radar_windows, "_command", return_value=command),
    ):
        for words in ("brief", "radar threads", "radar threads --all --json", "radar threads --workspace ../bread"):
            with redirect_stdout(io.StringIO()) as out:
                status = harness_cli.main(words.split())
            note("12-windows", f"$ harness {words}\n{out.getvalue()}[{status}]")


windows()
