"""One look at the whole disk: who has taken how much, and what nobody claims.

It only reads names and sizes, never a file. Every folder counts for the owner of the nearest rule above it, so nothing
counts twice, and what no rule names stands under `NOBODY` with its folders. What this user cannot read is what the disk says
is taken and the look has not found: its size is known, and the names of the closed folders. Docker is asked, because its
folders are among those.

A file with several names counts once, and so does a folder that is mounted in two places."""

import hashlib
import os
import re
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import disk, files, host, paths
from harness_core.errors import HarnessError

__all__ = [
    "CLOSED",
    "HELD",
    "NOBODY",
    "Rule",
    "last",
    "look",
    "mounts",
    "rules",
    "settings",
]

NOBODY: Final = "Nobody claims this"
CLOSED: Final = "Can't be read by this user"
HELD: Final = "Deleted, but a program still has it open"
DOCKER: Final = "Docker"
SYSTEM: Final = "The system and its programs"
LIMIT_S: Final = 20 * 60
DEEP: Final = 6
"""Folders are kept by name down to here, below the root and below the home folder. Deeper ones count for them."""
SHOWN: Final = 40
_DOCKER_S: Final = 60.0
"""Docker counts in a service of its own, on which the limits of this run have no hold."""
_LEAST: Final = 50 << 20
_SKIPPED: Final = ("CloudStorage", "Mobile Documents")
"""A Mac shows there what lies on a server. Asking for it can wait for the network, and it takes no space here."""


class Rule(NamedTuple):
    owner: str
    again: str
    """Whether it comes back by itself, or can be made or fetched again: yes, no or partly."""
    paths: tuple[str, ...]
    """From the root, or below the home folder with `~/`. A `*` stands for one name."""


RULES: Final = (
    Rule(
        SYSTEM,
        "no",
        (
            *("/", "~/.local/bin", "~/.local/lib", "~/.local/opt"),
            "~/.local/share/claude",
        ),
    ),
    Rule(
        NOBODY,
        "",
        (*("~", "/srv", "/home", "/Users", "/data", "/mnt", "/media"),),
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


class Settings(NamedTuple):
    owners: dict[str, str]
    """Whose a folder is."""


def settings(config: paths.HarnessPaths) -> Settings:
    """What disk.toml says of this machine. It is a file of its own, because an older harness beside this one refuses
    host.toml with a part that it does not know. `clean` is what an older version asked here. The temporary folder is cleared
    every hour on every machine now."""
    raw = host.read(config.disk_toml)
    try:
        said: Any = tomllib.loads(raw.decode("utf-8")) if raw is not None else {}
        named: Any = said.pop("owners", {})
        said.pop("clean", None)
        if said:
            raise ValueError
        if not all(
            isinstance(name, str) and name.strip() and at.startswith(("/", "~/"))
            for at, name in named.items()
        ):
            raise ValueError
    except ValueError, AttributeError:
        raise HarnessError("disk_settings_invalid", paths=[config.disk_toml]) from None
    return Settings(cast(dict[str, str], named))


def rules(config: paths.HarnessPaths) -> list[Rule]:
    """The rules of the harness, the projects of T3, and a person's own words. The home folder as a project would claim all that
    nobody claims."""
    from harness_core import threads

    found = [*RULES]
    projects, _ = threads.for_work()
    for _, at in projects:
        if Path(at) not in (config.home, Path("/")):
            found.append(_project(at, config.home))
    for at, name in settings(config).owners.items():
        found.append(Rule(name, "partly", (at,)))
    return found


def _project(at: str, home: Path) -> Rule:
    """By its whole path: many projects have a folder with the same name in them."""
    inside = at.startswith(f"{home}/")
    return Rule(f"Project ~{at[len(str(home)) :]}" if inside else f"Project {at}", "partly", (at,))  # fmt: skip


def _matcher(
    config: paths.HarnessPaths, some: Iterable[Rule]
) -> Callable[[str], Rule | None]:
    """The rule for exactly this folder. A later one wins, so a person's own word counts most."""
    exact: dict[str, tuple[int, Rule]] = {}
    wild: list[tuple[int, re.Pattern[str], Rule]] = []
    for number, rule in enumerate(some):
        for at in rule.paths:
            text = str(config.home) + at[1:] if at.startswith("~") else at
            text = text.rstrip("/") or "/"
            if "*" in text:
                form = "[^/]*".join(map(re.escape, text.split("*")))
                wild.append((number, re.compile(form), rule))
            else:
                exact[text] = number, rule

    def rule_for(path: str) -> Rule | None:
        found = [(number, rule) for number, form, rule in wild if form.fullmatch(path)]
        if path in exact:
            found.append(exact[path])
        return max(found, key=lambda one: one[0])[1] if found else None

    return rule_for


def _roots(home: Path) -> list[tuple[str, str]]:
    """Where to begin, and what that is called. The home folder can be a link, and a Mac keeps all that can change on a disk
    of its own."""
    data = "/System/Volumes/Data"
    if sys.platform == "darwin" and os.path.isdir(data):
        return [(data + os.path.realpath(home), str(home)), (data, "")]
    return [(os.path.realpath(home), str(home)), ("/", "")]


class _Walk:
    """Sizes by folder. The home folder comes first: if time runs out, the rest is missing and not that."""

    def __init__(self, home: Path, began: float, ends: Callable[[], bool]) -> None:
        self.home, self.began, self.ends = str(home), began, ends
        self.nodes: list[_Node] = []
        self.sizes: list[int] = []
        self.newest: list[float] = []
        self.files = 0
        self.closed: list[str] = []
        self.cut = False
        self.device = 0
        self._again = _twice(mounts(Path("/proc/self")))
        """The same part of this disk under a second name. It counts where it really lies."""
        self._linked: set[tuple[int, int]] = set()
        self._entered: set[tuple[int, int]] = set()

    def _deep(self, path: str) -> int:
        inside = path == self.home or path.startswith(self.home + "/")
        return path[len(self.home) :].count("/") if inside else path.count("/")

    def go(self, start: str, called: str) -> None:
        """A folder and all below it, unless it lies on another disk than the home folder, or is the same place under its other
        name."""
        if self.cut:
            return
        try:
            info = os.lstat(start)
        except OSError:
            return
        self.device = self.device or info.st_dev
        if info.st_dev != self.device or (info.st_dev, info.st_ino) in self._entered:
            return
        cut = len(start.rstrip("/"))
        stack = [(start, self._node(called or "/", -1, info), True)]
        while stack:
            if self.ends():
                self.cut = True
                return
            path, at, kept = stack.pop()
            named = called + path[cut:].rstrip("/")
            try:
                with os.scandir(path) as entries:
                    self._folder(entries, info.st_dev, named, at, kept, stack)
            except OSError:
                self.closed.append(named)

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
        named: str,
        at: int,
        kept: bool,
        stack: list[tuple[str, int, bool]],
    ) -> None:
        """What lies right in one folder: its size, its newest date, and the folders that are still to be entered. A date that
        is still to come says nothing."""
        size, newest = 0, self.newest[at]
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
                if entry.name in _SKIPPED or key in self._entered:
                    continue
                if entry.path in self._again:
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
            if newest < info.st_mtime <= self.began:
                newest = info.st_mtime
        self.sizes[at] += size
        self.newest[at] = newest


def mounts(process: Path) -> list[tuple[str, str, str]]:
    """Which part of which disk lies where, as this process sees it. Nothing on a Mac."""
    found: list[tuple[str, str, str]] = []
    with suppress(FileNotFoundError):
        for row in (process / "mountinfo").read_text(errors="replace").splitlines():
            _, _, disk_, source, at, *_ = row.replace("\\040", "\0").split(" ")
            found.append((disk_, source.replace("\0", " "), at.replace("\0", " ")))
    return found


def _twice(rows: Sequence[tuple[str, str, str]]) -> set[str]:
    """Where a part of a disk lies that was there already under another name. A folder can be mounted onto itself, too. That
    is its only place."""
    found: set[str] = set()
    for number, (disk_, source, at) in enumerate(rows):
        for other, whole, there in rows[:number]:
            inside = f"{source}/".startswith(f"{whole.rstrip('/')}/")
            if other == disk_ and inside:
                if there.rstrip("/") + source[len(whole.rstrip("/")) :] != at:
                    found.add(at)
                break
    return found


def look(
    config: paths.HarnessPaths,
    *,
    limit_s: float = LIMIT_S,
    roots: Iterable[tuple[str, str]] | None = None,
    now: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Read the disk once, keep what it says, and return it. Only one at a time: two would read all of it twice."""
    files.ensure_private_dir(disk.folder(config))
    try:
        with files.exclusive_lock(disk.folder(config) / ".look", timeout_s=0):
            return _look(config, limit_s, roots, now)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise
        raise HarnessError("disk_look_at_work") from None


def _look(
    config: paths.HarnessPaths,
    limit_s: float,
    roots: Iterable[tuple[str, str]] | None,
    now: Callable[[], float],
) -> dict[str, Any]:
    """Where some folders are closed to this user, what Docker says of itself is better than nothing, and no better. Of the
    closed ones the outermost are named, and nobody knows which is the largest."""
    began = now()
    some = rules(config)
    walk = _Walk(config.home, began, lambda: now() - began > limit_s)
    for start, called in roots if roots is not None else _roots(config.home):
        walk.go(start, called)
    size, used, free = disk.space(config)
    rows = _sorted(config, walk, some)
    if open_ := held(walk.device):
        rows.append(_row(HELD, "yes", open_))
    left = limit_s - (now() - began)
    if not walk.cut and left > 0 and _of_docker(config.home, walk.closed):
        seen = sum(row["size"] for row in rows if row["owner"] == DOCKER)
        if (told := docker_says(min(_DOCKER_S, left))) > seen:
            rows = [row for row in rows if row["owner"] != DOCKER]
            rows.append(_row(DOCKER, "partly", told) | {"told": True})
    rows.sort(key=lambda row: -row["size"])
    closed = max(0, used - sum(row["size"] for row in rows))
    said: dict[str, Any] = {"at": round(began), "took": round(now() - began, 1)}
    said |= {"files": walk.files, "size": size, "used": used, "free": free}
    said |= {"cut": walk.cut, "closed": closed, "owners": rows}
    said["closed_folders"] = sorted(walk.closed, key=lambda p: (p.count("/"), p))[:200]
    if roots is None:
        from harness_core import disk_shm

        until = time.monotonic() + limit_s - (now() - began)
        shared = disk_shm.look(config, _matcher(config, some), now, until)
        if shared:
            said["shared"] = shared
        disk_shm.note(config.state, shared)
        said["took"] = round(now() - began, 1)
    files.update_state(disk.folder(config) / "look.json", lambda _: said)
    sizes = {row["owner"]: row["size"] for row in rows} | {CLOSED: closed}
    by = repr((RULES, sorted(settings(config).owners.items())))
    sums: dict[str, Any] = {"at": round(began), "used": used}
    sums |= {"cut": walk.cut, "owners": sizes}
    sums["rules"] = hashlib.sha256(by.encode()).hexdigest()[:12]
    disk.note(config, now(), sums)
    return said


def _row(owner: str, again: str, size: int = 0) -> dict[str, Any]:
    return {
        **{"owner": owner, "again": again, "size": size},
        **{"newest": 0.0, "folders": list[Any]()},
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


def _of_docker(home: Path, closed: Iterable[str]) -> bool:
    own = next(rule.paths for rule in RULES if rule.owner == DOCKER)
    ways = [f"{home}{at[1:]}" if at.startswith("~") else at for at in own]
    return any(f"{one}/".startswith(f"{way}/") for one in closed for way in ways)


def docker_says(limit_s: float) -> int:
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
) -> list[dict[str, Any]]:
    """Every folder's own size goes to the owner of the nearest rule above it. In each owner's list a folder has the size of all
    below it that is the same owner's. A project that T3 doesn't know is somebody's all the same."""
    rule_for = _matcher(config, some)
    system, nobody = RULES[0], RULES[1]
    whose: list[Rule] = []
    whole = [*walk.sizes]
    newest = [*walk.newest]
    for node in walk.nodes:
        found = rule_for(node.path)
        above = whose[node.above] if node.above >= 0 else None
        if found is None and node.git and above is nobody:
            found = _project(node.path, config.home)
        whose.append(found or above or system)
    for at in range(len(walk.nodes) - 1, -1, -1):
        above = walk.nodes[at].above
        if above >= 0 and whose[above].owner == whose[at].owner:
            whole[above] += whole[at]
            newest[above] = max(newest[above], newest[at])
    found_: dict[str, dict[str, Any]] = {}
    for at, node in enumerate(walk.nodes):
        rule = whose[at]
        row = found_.setdefault(
            rule.owner,
            _row(rule.owner, rule.again),
        )
        row["size"] += walk.sizes[at]
        row["newest"] = max(row["newest"], walk.newest[at])
        row["folders"].append((whole[at], node.path, round(newest[at])))
    for row in found_.values():
        row["newest"] = round(row["newest"])
        row["folders"] = _largest(row["folders"])
    return [*found_.values()]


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
