"""Somebody looks which machines have room and what holds each one up.
Then two agents work in one project: each says what it has in hand, hears of the other, and gets a number for its migration."""

import json
import time
from datetime import UTC, datetime, timedelta

from invented import HOME, SHOP, git, harness, migration, note, shop, t3

from harness_core import (
    machine_sample,
    neighbours,
    neighbours_list,
    neighbours_look,
    own_changes,
    paths,
    places,
)

shop()
harness("0-machines", "machines")
harness("0-machines", "machines", "--details")
harness("0-machines", "machines", "--json")
harness("0-machines", "machines", "--sample")
one, two = "mcp:first", "mcp:second"
A_LATER_SECOND = 1.1
"""Who came first is told by the second."""
harness("1-claim", "radar", "claim", "src/prices.py", "--goal", "Prices with tax", me=one)  # fmt: skip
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
harness("7-work", "work", "context", me=one)

t3(("first", "Prices", ""), ("second", "The list", "first"))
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
harness("8-place", "work", "place", "The list", "--files", "src/prices.py", me=two)
harness("8-place", "work", "place", "The list", "--files", "src/prices.py", "--json", me=two)  # fmt: skip

config.config.mkdir(parents=True, exist_ok=True)
now_at = datetime.now(UTC)
stamp = now_at.isoformat()
t3_home = HOME / ".t3"
(t3_home / "userdata/settings.json").write_text("{}")
(t3_home / "caches").mkdir(exist_ok=True)
effort = {"id": "reasoningEffort", "type": "select", "options": [{"id": "xhigh"}]}
model = {"slug": "gpt-6.3-astra", "capabilities": {"optionDescriptors": [effort]}}
profile = {"instanceId": "codex", "driver": "codex", "enabled": True, "installed": True, "status": "ready", "checkedAt": stamp, "models": [model], "usageLimits": {"checkedAt": stamp, "windows": [{"kind": "weekly", "usedPercent": 15}]}}  # fmt: skip
(t3_home / "caches/codex.json").write_text(json.dumps(profile))
repo = own_changes.identity(SHOP)
for until in (now_at + timedelta(days=1), now_at):
    (config.config / "starts.toml").write_text(f'provider = "codex"\nuntil = {until.isoformat()}\n[repos]\n"{repo}" = "Shop"\n')  # fmt: skip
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
        answer = places.decide(
            config, {"tool_name": tool, "tool_input": order}, one, time.time()
        )
        note("9-owner", f"{tool} {json.dumps(answer, sort_keys=True)}")
