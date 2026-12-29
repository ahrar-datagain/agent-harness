"""Both versions of a program go to whichever machine has room now, and its main ways are gone there (`ways_go`).

What travels is one tree that is made only for this: `old`, `new`, what to do, and the part of the harness that does it. A run on another
machine carries one tree already, with its checks, its limits, its end and its clean-up. So nothing here sends, compares or tidies up."""

import json
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import (
    anywhere,
    content,
    host,
    machines,
    paths,
    run_service,
    trip,
    ways_go,
)
from harness_core.errors import HarnessError
from harness_core.room import WHY
from harness_core.run_service import Purpose, Size, Stop
from harness_core.ways_go import Task, Way

CODE: Final = (*(one for one in trip.CODE if "/" not in one), "_ways_worker", "ways_compare", "ways_go", "ways_read")  # fmt: skip
_NONE: Final = frozenset({"machines_not_set", "room_run_inside_a_run", "room_group_unknown"})  # fmt: skip
"""Here nobody goes to another machine at all, so that it doesn't is no news."""
_WHY: Final = {**WHY, "machine_lacks": "no other machine has what `needs` names"}
_BEGIN: Final = """\
import sys
sys.path.insert(0, "code")
from harness_core import ways_go
sys.exit(ways_go.there(int(sys.argv[1]), sys.argv[2] == "keep"))
"""


class Away(NamedTuple):
    on: str = ""
    """Which machine did it. Empty: none."""
    ways: list[Way] = []
    why: str = ""
    """Why no other machine did it, where there are some."""


def go(
    root: Path,
    task: Task,
    folder: Path,
    *,
    purpose: Purpose,
    stop: Stop,
    tell: Callable[[str], None],
    wait: float,
    been: Sequence[str] = (),
    keep: Path | None = None,
) -> Away:
    """On the most idle machine that has room, or on the first that gets some. If that one goes away, on the next. Those in
    `been` have gone them already."""
    config = paths.resolve()
    try:
        run_service.outside()
        those = machines.unasked(config, root)
        if host.settings(config).get("listener", {}).get("light"):
            del those[machines.HERE]
        for name in been:
            those.pop(name, None)
        if not those.keys() - {machines.HERE}:
            return Away()
        those = trip.together(those)
        tell("look for a machine that has room")
        tree = _tree(folder / "tree", root, task)
    except HarnessError as exc:
        return Away(why="" if exc.code in _NONE else exc.code)
    why = ""
    for _ in range(anywhere.MOST_LOST + 1):
        wide, size, seen = _room(those, task)
        if next(iter(seen)) == machines.HERE and not seen[machines.HERE].why:
            return Away()
        those.pop(machines.HERE, None)
        seen.pop(machines.HERE, None)
        full = "; ".join(f"{name}: {WHY.get(one.why, one.why)}" for name, one in seen.items() if one.possible)  # fmt: skip
        if all(one.why for one in seen.values()) and full:
            tell(f"wait for room on another machine ({full})")

        def told(name: str, reason: str) -> None:
            if reason == "content":
                tell(f"are gone on {name}")

        call = f'exec "$UV_PYTHON" -I -S -c "$0" {wide} {"keep" if keep else "leave"}'
        travel = partial(
            trip.travel,
            repo=folder / "tree",
            tree=tree,
            argv=["/bin/sh", "-c", call, _BEGIN],
            size=size,
            can=_needs(task),
            purpose=purpose,
            limit=ways_go.longest(task, wide),
            wait=wait,
            label="ways",
            back=folder / "back",
        )
        may = partial(_may, config, root)
        name, came = anywhere.travel(those, seen, travel, may=may, stop=stop, tell=told)
        done = came.outcome
        if name:
            machines.note(config, root, done)
        if done.outcome == "finished" and done.exit_code == 0 and came.brought:
            if keep and (packed := folder / "back" / ways_go.KEPT).is_file():
                ways_go.unpack(packed, keep)
            return Away(name, ways_go.read(folder / "back"))
        said = f"it ended with {done.exit_code}" if done.exit_code else _WHY.get(done.reason, done.reason) or done.outcome  # fmt: skip
        why = f"{name}: {said}" if name else said
        if stop.is_set() or not name or not anywhere.went_away(came):
            break
        del those[name]
        if not those:
            break
    return Away(why=why.replace("_", " "))


def _may(config: paths.HarnessPaths, root: Path, name: str) -> trip.Machine:
    return machines.for_checkout(config, name, root, unasked=True)


def _needs(task: Task) -> list[str]:
    return sorted({word for one in task.plans.values() for word in one.needs})


def _room(those: dict[str, trip.Machine], task: Task) -> tuple[int, Size, dict[str, anywhere.Seen]]:  # fmt: skip
    """As many copies at once as somebody has room for now. If nobody has any, one, which gets its place first."""
    one, needs = ways_go.size(task.plans), _needs(task)
    seen = anywhere.look(those, one, (), needs)
    best = next(iter(seen.values()))
    most = 0 if best.why else min(ways_go.WIDE, int(best.free // one.cores))
    for wide in range(most, 1, -1):
        more = ways_go.size(task.plans, wide)
        # harness: allow-loop-io at most two, and only what the machines have just said
        also = anywhere.look(those, more, (), needs)
        if not all(one.why for one in also.values()):
            return wide, more, also
    return 1, one, seen


def _tree(store: Path, root: Path, task: Task) -> str:
    """The tree that travels, in a store of its own that borrows the files of the two versions. Nothing is written into the checkout.

    Whatever can't be carried as it is, such as a submodule, is refused by name."""
    those = [content.tree_of(root, commit) for commit in task.commits]
    store.mkdir(mode=0o700)
    content.git(store, "init", "-q", "--bare", "--template=")
    borrowed = store / "objects/info/alternates"
    borrowed.parent.mkdir(exist_ok=True)
    borrowed.write_text(f"{content.common(root) / 'objects'}\n")

    def tree(rows: dict[str, str], kind: str) -> str:
        lines = "".join(f"{kind} {id_}\t{name}\n" for name, id_ in rows.items())
        return content.git(store, "mktree", data=lines.encode()).decode().strip()

    here = Path(__file__).parent
    code = "".join(f"{here / name}.py\n" for name in CODE)
    ids = content.git(store, "hash-object", "-w", "--no-filters", "--stdin-paths", data=code.encode()).decode().split()  # fmt: skip
    ours = tree({f"{name}.py": id_ for name, id_ in zip(CODE, ids, strict=True)}, "100644 blob")  # fmt: skip
    old, new = task.commits
    job = json.dumps({"plans": task.plans, "old": old, "new": new, "names": task.names})
    said = content.git(store, "hash-object", "-w", "--stdin", data=job.encode())
    folders = {"old": those[0], "new": those[1], "code": tree({"harness_core": ours}, "040000 tree")}  # fmt: skip
    rows = "".join(f"040000 tree {id_}\t{name}\n" for name, id_ in folders.items())
    rows += f"100644 blob {said.decode().strip()}\tjob.json\n"
    return content.git(store, "mktree", data=rows.encode()).decode().strip()
