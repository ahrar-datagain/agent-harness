"""What agents ask every day, asked in a real project and of a copy of what this machine really has: its lists, its threads and its maps.
`harness ways try` leaves all of it to whoever reads a piece."""

import shlex
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from invented import HOME, harness

from harness_core import version_there

ASKED = ("brief", "radar", "radar threads", "machines", "desk", "desk units", "desk graph", "desk graph --waits", "older", "memory find what was decided", "disk", "where --parts", "where --ways", "where hand in a piece that is ready", "leak scan --range HEAD~1..HEAD", "work place 'a new list'", "live", "tickets", "numbers", "readings --days 1", "commits status", "migration status", "move")  # fmt: skip
MAPS = ".cache/agent-harness/where"

shop = version_there.pretend(HOME, version_there.ACCOUNT, all_=True)
real = version_there.checkout(version_there.ACCOUNT) or shop
maps = sorted((version_there.ACCOUNT / MAPS).glob("*/*.db"), key=lambda one: -one.stat().st_mtime)  # fmt: skip
for one in maps:
    if not subprocess.run(["git", "cat-file", "-e", one.name[:40]], cwd=real, capture_output=True).returncode:  # fmt: skip
        (HOME / MAPS / one.parent.name).mkdir(parents=True)
        shutil.copy(one, HOME / MAPS / one.parent.name)
        break
with ThreadPoolExecutor(5) as those:
    for one in [those.submit(harness, words, *shlex.split(words), me="", at=real) for words in ASKED]:  # fmt: skip
        one.result()
