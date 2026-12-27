"""A helper hands in an order list, hears the answer and moves to the lead who handles deliveries, and all open pieces stand in one graph."""

import re

from invented import SHOP, git, harness, shop, t3

shop()
t3(
    ("lead", "LEAD · the shop", ""),
    ("helper", "ORDERS · the list loads at once", "lead"),
    ("dispatch", "DELIVERIES · send orders to the right shop", "lead"),
)
lead, helper, dispatch = "mcp:lead", "mcp:helper", "mcp:dispatch"
harness("1-empty", "desk", me=lead)
harness("2-word", "desk", "say", "Which list comes first?", "--word", "Orders or prices?", "--until-then", "I do the orders", me=helper)  # fmt: skip
asked = harness("3-asked", "desk", me=lead)
harness("4-ready", "desk", "say", "The list of orders opens at once.", "--ready", "--asked", "Open the list within one second.", "--seen", "The list opened in 0.2 s at 10:30.", "--not-done", "nothing", "--different", "nothing", me=helper)  # fmt: skip
harness("5-desk", "desk", me=lead)
harness("6-units", "desk", "units", me=lead)
harness("6-graph", "desk", "graph", me=lead)
harness("6-graph", "desk", "graph", "ORDERS", me=lead)
harness("6-graph", "desk", "graph", "--waits", me=lead)
number = re.search(r"harness desk answer (\w+)", asked)
harness("7-answer", "desk", "answer", number[1] if number else "none", "Orders first", me=lead)  # fmt: skip
harness("7-answer", "desk", me=helper)
listed = harness("7-word", "desk", "open", "--words", "1", me=lead)
word = re.search(r"^([0-9a-f]{4,64})\s", listed, re.MULTILINE)
harness("7-word", "desk", "note", word[1] if word else "none", "--matter", "Show every delivery", "--to", helper, me=lead)  # fmt: skip
harness("8-take", "desk", "take", "ORDERS", me=lead)
harness("8-take", "desk", me=lead)
harness("8-take", "desk", "open", me=lead)
# With a reader named, a hand-in brings one by itself, and its writer has nothing left to do.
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
(SHOP / "src/prices.py").write_text("def price(n: int) -> int:\n    return n * 4\n")
git("commit", "-qam", "Show the right prices")
harness("9-reader", "desk", "say", "The prices are right.", "--ready", "--unit", "PRICES", "--asked", "Show the right prices.", "--seen", "All twenty prices in the list.", "--not-done", "nothing", "--different", "nothing", me=helper)  # fmt: skip
harness("9-reader", "desk", me=lead)
harness("9-reader", "readings", "--days", "1", me=lead)
harness("9-mine", "desk", "mine", helper, me=dispatch)
harness("9-mine", "desk", "mine", helper, "--yes", me=dispatch)
harness("9-mine", "desk", me=lead)
harness("9-orders", "desk", "say", "The order list shows the shop for each delivery.", me=helper)  # fmt: skip
harness("9-orders", "desk", me=dispatch)
harness("9-return", "desk", "say", "Deliveries are ready. I am back on shop orders.", "--to", lead, me=helper)  # fmt: skip
harness("9-return", "desk", me=lead)
