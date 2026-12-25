"""One look at the whole disk: who has taken how much, and what nobody claims.

It only reads names and sizes, never a file. Every folder counts for the owner of the nearest rule above it, so nothing
counts twice, and what no rule names stands under `NOBODY` with its folders. What this user cannot read is what the disk says
is taken and the look has not found: its size is known, and the names of the closed folders. Docker is asked, because its
folders are among those.

A file with several names counts once, and so does a folder that is mounted in two places."""

import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import disk, files, host, paths
from harness_core.errors import HarnessError

__all__ = ["CLOSED", "HELD", "NOBODY", "Rule", "last", "look", "rules"]

NOBODY: Final = "Nobody claims this"
CLOSED: Final = "Can't be read by this user"
HELD: Final = "Deleted, but a program still has it open"
DOCKER: Final = "Docker"
SYSTEM: Final = "The system and its programs"
LIMIT_S: Final = 20 * 60
DEEP: Final = 6
"""Folders are kept by name down to here, below the root and below the home folder. Deeper ones count for them."""
SHOWN: Final = 40
_LEAST: Final = 50 << 20
_SKIPPED: Final = ("CloudStorage", "Mobile Documents")
"""A Mac shows there what lies on a server. Asking for it can wait for the network, and it takes no space here."""


class Rule(NamedTuple):
    owner: str
    # Whether it comes back by itself, or can be made or fetched again: yes, no or partly.
    again: str
    # From the root, or below the home folder with ~/. A * stands for one name.
    paths: tuple[str, ...]


RULES: Final = (
    Rule(SYSTEM, "no", ("/", "~/.local")),
    Rule(
        NOBODY,
        "",
        (
            *("~", "~/.local/share", "~/.local/state"),
            *("/srv", "/home", "/Users", "/data", "/mnt", "/media"),
        ),
    ),
    Rule("T3", "no", ("~/.t3", "~/.t3-*")),
    Rule("Claude", "no", ("~/.claude",)),
    Rule("Codex", "no", ("~/.codex",)),
    Rule(
        "Antigravity",
        "no",
        ("~/.gemini", "~/.t3/userdata/providers/antigravity"),
    ),
    Rule("Checkouts that T3 made", "partly", ("~/.t3/worktrees",)),
    Rule(
        "The harness",
        "partly",
        (
            "~/.local/share/agent-harness",
            "~/.local/state/agent-harness",
            "~/.cache/agent-harness",
            "~/harness-trips",
            "~/.kit-before",
        ),
    ),
    Rule(
        "Left in temporary folders",
        "partly",
        ("/tmp", "/var/tmp", "/private/tmp", "/private/var/folders"),
    ),
    Rule(
        "Caches of tools",
        "yes",
        (
            *("~/.cache", "~/.npm", "~/.gradle", "~/.cargo", "~/.rustup", "~/.bun"),
            *("~/go", "~/.pub-cache", "~/.local/share/pnpm", "~/.local/share/uv"),
            *("~/Library/Caches", "~/Library/pnpm", "/var/cache"),
        ),
    ),
    Rule(
        DOCKER,
        "partly",
        (
            *("/var/lib/docker", "/var/lib/containerd", "/var/lib/containers"),
            *("~/.local/share/containers", "~/Library/Containers/com.docker.docker"),
        ),
    ),
    Rule("Logs of the system", "no", ("/var/log", "/var/crash")),
)


class _Node(NamedTuple):
    path: str
    above: int
    git: bool


def rules(config: paths.HarnessPaths) -> list[Rule]:
    """The rules of the harness, the projects of T3, and what `[disk.owners]` in host.toml says of this machine."""
    from harness_core import threads

    said: Any = host.settings(config).get("disk", {})
    table = cast(dict[str, Any], said) if isinstance(said, dict) else {"": said}
    named = table.get("owners", {})
    owners = cast(dict[str, Any], named) if isinstance(named, dict) else {"": named}
    if table.keys() - {"owners"} or not all(
        isinstance(name, str) and name.strip() and at.startswith(("/", "~/"))
        for at, name in owners.items()
    ):
        raise HarnessError("disk_settings_invalid")
    found = [*RULES]
    projects, _ = threads.for_work()
    for _, at in projects:
        # The home folder as a project would claim all that nobody claims.
        if Path(at) not in (config.home, Path("/")):
            found.append(Rule(f"Project {Path(at).name}", "partly", (at,)))
    for at, name in owners.items():
        found.append(Rule(name, "partly", (at,)))
    return found


def _matcher(
    config: paths.HarnessPaths, some: Iterable[Rule]
) -> Callable[[str], Rule | None]:
    """The rule for exactly this folder. A later one wins, so a person's own word counts most."""
    exact: dict[str, Rule] = {}
    wild: list[tuple[re.Pattern[str], Rule]] = []
    for rule in some:
        for at in rule.paths:
            text = str(config.home) + at[1:] if at.startswith("~") else at
            if "*" in text:
                parts = map(re.escape, text.split("*"))
                wild.append((re.compile("[^/]*".join(parts)), rule))
            else:
                exact[text.rstrip("/") or "/"] = rule

    def rule_for(path: str) -> Rule | None:
        if found := exact.get(path):
            return found
        return next((rule for form, rule in wild if form.fullmatch(path)), None)

    return rule_for


def _roots(home: Path) -> list[tuple[str, str]]:
    """Where to begin, and what to leave out of the names. A Mac keeps all that can change on a disk of its own."""
    data = "/System/Volumes/Data"
    if sys.platform == "darwin" and os.path.isdir(data):
        return [(data + str(home), data), (data, data)]
    return [(str(home), ""), ("/", "")]


class _Walk:
    """Sizes by folder. The home folder comes first: if time runs out, the rest is missing and not that."""

    def __init__(self, home: Path, began: float, ends: Callable[[], bool]) -> None:
        self.home, self.began, self.ends = str(home), began, ends
        self.nodes: list[_Node] = []
        self.sizes: list[int] = []
        self.newest: list[float] = []
        self.files = 0
        self.closed: list[str] = []
        # Folders whose number is too small, because time ran out below them.
        self.cut: set[int] = set()
        self._linked: set[tuple[int, int]] = set()
        self._entered: set[tuple[int, int]] = set()

    def _deep(self, path: str) -> int:
        inside = path == self.home or path.startswith(self.home + "/")
        return path[len(self.home) :].count("/") if inside else path.count("/")

    def go(self, start: str, prefix: str) -> None:
        try:
            info = os.lstat(start)
        except OSError:
            return
        name = start[len(prefix) :] or "/"
        stack = [(start, self._node(name, -1, info), True)]
        while stack:
            path, at, kept = stack.pop()
            if self.ends():
                self.cut.update(node for _, node, _ in [*stack, (path, at, kept)])
                return
            try:
                with os.scandir(path) as entries:
                    self._folder(entries, info.st_dev, path, prefix, at, kept, stack)
            except OSError:
                self.closed.append(path[len(prefix) :])

    def _node(self, name: str, above: int, info: os.stat_result) -> int:
        self._entered.add((info.st_dev, info.st_ino))
        self.nodes.append(_Node(name, above, False))
        self.sizes.append(info.st_blocks * 512)
        self.newest.append(0.0)
        return len(self.nodes) - 1

    def _folder(
        self,
        entries: Iterable[os.DirEntry[str]],
        device: int,
        path: str,
        prefix: str,
        at: int,
        kept: bool,
        stack: list[tuple[str, int, bool]],
    ) -> None:
        size, newest = 0, self.newest[at]
        named = path[len(prefix) :].rstrip("/")
        deeper = kept and self._deep(named) < DEEP
        for entry in entries:
            if kept and entry.name == ".git":
                self.nodes[at] = self.nodes[at]._replace(git=True)
            try:
                info = entry.stat(follow_symlinks=False)
                inside = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if info.st_dev != device:
                continue
            if inside:
                key = (info.st_dev, info.st_ino)
                if entry.name in _SKIPPED or deeper and key in self._entered:
                    continue
                if deeper:
                    node = self._node(f"{named}/{entry.name}", at, info)
                    stack.append((entry.path, node, True))
                else:
                    size += info.st_blocks * 512
                    stack.append((entry.path, at, False))
                continue
            if info.st_nlink > 1:
                key = (info.st_dev, info.st_ino)
                if key in self._linked:
                    continue
                self._linked.add(key)
            self.files += 1
            size += info.st_blocks * 512
            # A date that is still to come says nothing.
            if newest < info.st_mtime <= self.began:
                newest = info.st_mtime
        self.sizes[at] += size
        self.newest[at] = newest


def look(
    config: paths.HarnessPaths,
    *,
    limit_s: float = LIMIT_S,
    roots: Iterable[tuple[str, str]] | None = None,
    now: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Read the disk once, keep what it says, and return it."""
    began = now()
    some = rules(config)
    walk = _Walk(config.home, began, lambda: now() - began > limit_s)
    places = [*(roots or _roots(config.home))]
    for start, prefix in places:
        walk.go(start, prefix)
    size, used, free = disk.space(config)
    said = _sorted(config, walk, some)
    owners = cast(list[dict[str, Any]], said["owners"])
    open_ = held(os.stat(places[0][0]).st_dev)
    if open_:
        owners.append(_row(HELD, "yes", open_))
    docker = next((row for row in owners if row["owner"] == DOCKER), None)
    # Its folders belong to root. What it says of itself is better than nothing, and no better than that.
    if (told := docker_says()) > (docker["size"] if docker else 0):
        owners[:] = [row for row in owners if row is not docker]
        owners.append(_row(DOCKER, "partly", told) | {"told": True})
    owners.sort(key=lambda row: -row["size"])
    closed = max(0, used - sum(row["size"] for row in owners))
    said |= {"at": round(began), "took": round(now() - began, 1), "files": walk.files}
    said |= {"size": size, "used": used, "free": free, "closed": closed}
    said |= {"cut": bool(walk.cut)}
    # The outermost ones are enough, and the largest is not known.
    said["closed_folders"] = sorted(walk.closed, key=lambda p: (p.count("/"), p))[:200]
    files.ensure_private_dir(disk.folder(config))
    files.update_state(disk.folder(config) / "look.json", lambda _: said)
    sizes = {row["owner"]: row["size"] for row in owners}
    cut = [row["owner"] for row in owners if row["cut"]] + [CLOSED] * bool(walk.cut)
    sums = {"at": round(began), "used": used, "owners": {**sizes, CLOSED: closed}}
    disk.note(config, now(), {**sums, "cut": cut})
    return said


def _row(owner: str, again: str, size: int = 0) -> dict[str, Any]:
    return {
        **{"owner": owner, "again": again, "size": size},
        **{"cut": False, "newest": 0.0, "folders": list[Any]()},
    }


def held(device: int, proc: Path = Path("/proc")) -> int:
    """How much deleted files take that a program of this user still has open. It comes back when the program ends."""
    seen: dict[int, int] = {}
    for fds in proc.glob("[0-9]*/fd"):
        with suppress(OSError):
            for one in os.scandir(fds):
                with suppress(OSError):
                    info = os.stat(one.path)
                    if (
                        info.st_nlink == 0
                        and info.st_dev == device
                        and stat.S_ISREG(info.st_mode)
                    ):
                        seen[info.st_ino] = info.st_blocks * 512
    return sum(seen.values())


def docker_says(limit_s: float = 120) -> int:
    """What Docker says it takes, or zero where there is none or this user may not ask."""
    try:
        done = subprocess.run(
            ["docker", "system", "df", "--format", "{{.Size}}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=limit_s,
        )
    except OSError, subprocess.SubprocessError:
        return 0
    units = {"B": 1, "kB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}
    found = re.findall(r"^([\d.]+)\s*([kMGT]?B)$", done.stdout, re.MULTILINE)
    return round(sum(float(n) * units[unit] for n, unit in found))


def _sorted(
    config: paths.HarnessPaths, walk: _Walk, some: Iterable[Rule]
) -> dict[str, Any]:
    """Every folder's own size goes to the owner of the nearest rule above it."""
    rule_for = _matcher(config, some)
    system, nobody = RULES[0], RULES[1]
    whose: list[Rule] = []
    # In each owner's list a folder has the size of all below it that is the same owner's.
    whole = [*walk.sizes]
    newest = [*walk.newest]
    for node in walk.nodes:
        found = rule_for(node.path)
        above = whose[node.above] if node.above >= 0 else None
        if found is None and node.git and above is nobody:
            # Somebody's project, though T3 does not know it.
            found = Rule(f"Project {Path(node.path).name}", "partly", ())
        whose.append(found or above or system)
    for at in range(len(walk.nodes) - 1, -1, -1):
        above = walk.nodes[at].above
        if above >= 0 and whose[above].owner == whose[at].owner:
            whole[above] += whole[at]
            newest[above] = max(newest[above], newest[at])
    owners: dict[str, dict[str, Any]] = {}
    for at, node in enumerate(walk.nodes):
        rule = whose[at]
        row = owners.setdefault(
            rule.owner,
            _row(rule.owner, rule.again),
        )
        row["size"] += walk.sizes[at]
        row["cut"] = row["cut"] or at in walk.cut
        row["newest"] = max(row["newest"], walk.newest[at])
        row["folders"].append((whole[at], node.path, round(newest[at])))
    for row in owners.values():
        row["newest"] = round(row["newest"])
        row["folders"] = _largest(row["folders"])
    return {"owners": [*owners.values()]}


def _largest(rows: list[tuple[int, str, int]]) -> list[dict[str, Any]]:
    """The folders worth a name. One whose size is nearly all in one folder below it is passed over for that one."""
    rows.sort(reverse=True)
    below: dict[str, int] = {}
    for size, path, _ in rows:
        above = os.path.dirname(path)
        below[above] = max(below.get(above, 0), size)
    telling = [row for row in rows if below.get(row[1], 0) < 0.85 * row[0]]
    return [
        {"path": path, "size": size, "newest": newest}
        for size, path, newest in telling[:SHOWN]
        if size >= _LEAST
    ]


def last(config: paths.HarnessPaths) -> Mapping[str, Any]:
    """What the last look has said. Empty before the first."""
    with suppress(FileNotFoundError):
        return cast(
            Mapping[str, Any], files.read_state(disk.folder(config) / "look.json")
        )
    return {}
