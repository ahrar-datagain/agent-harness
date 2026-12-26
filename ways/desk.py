"""A helper hands in its piece, its lead reads that between two steps, asks something and hears the answer, and the piece goes off the desk."""

import re

from invented import harness, shop, t3

shop()
t3(("lead", "LEAD · the shop", ""), ("helper", "ORDERS · the list loads at once", "lead"))  # fmt: skip
lead, helper = "mcp:lead", "mcp:helper"
harness("1-empty", "desk", me=lead)
harness("2-word", "desk", "say", "Which list comes first?", "--word", "Orders or prices?", "--until-then", "I do the orders", me=helper)  # fmt: skip
asked = harness("3-asked", "desk", me=lead)
harness("4-ready", "desk", "say", "The list of orders opens at once.", "--ready", "--asked", "Open the list within one second.", "--seen", "The list opened in 0.2 s at 10:30.", "--not-done", "nothing", "--different", "nothing", me=helper)  # fmt: skip
harness("5-desk", "desk", me=lead)
harness("6-units", "desk", "units", me=lead)
number = re.search(r"harness desk answer (\w+)", asked)
harness("7-answer", "desk", "answer", number[1] if number else "none", "Orders first", me=lead)  # fmt: skip
harness("7-answer", "desk", me=helper)
harness("8-take", "desk", "take", "ORDERS", me=lead)
harness("8-take", "desk", me=lead)
harness("8-take", "desk", "open", me=lead)
