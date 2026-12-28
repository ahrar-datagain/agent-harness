"""Two agents work in one project: each says what it has in hand, hears of the other, and gets a number for its migration."""

import time

from invented import SHOP, git, harness, migration, shop

shop()
# Before handing out work, see the emptiest machines and what holds each one up.
harness("0-machines", "machines")
harness("0-machines", "machines", "--details")
harness("0-machines", "machines", "--json")
harness("0-machines", "machines", "--sample")
one, two = "mcp:first", "mcp:second"
harness("1-start", "work", "start", "Prices with tax", "--offline", "--files", "src/prices.py", me=one)  # fmt: skip
# Who came first is told by the second.
time.sleep(1.1)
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
