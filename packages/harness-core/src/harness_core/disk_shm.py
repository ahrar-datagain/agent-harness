"""The folders in /dev/shm in the disk list. Only the thread that made one hears of it, at its next step."""

import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any, Final, cast

from harness_core import disk, disk_clean, disk_look, files, paths, screen
from harness_core.errors import HarnessError

ROOT: Final = Path("/dev/shm")
type Row = dict[str, Any]
_VAR = re.compile(r"^\$(?:\{(\w+)\}|(\w+))(?=/|$)")
_MINE = re.compile(
    r"""(?:^|[.!?]\s+)I (?:created|made) (?:the (?:folder|directory) )?[`'"]?"""
    r"""(/dev/shm/[\w.-]*[\w-])/?[`'"]?(?=[.,;:!?]?(?:\s|$))"""
    r"""(?![,;]?\s+(?i:on|via|over|remotely|through|using ssh)\b)""",
    re.MULTILINE,
)


def amount(size: int) -> str:
    """Many shared folders are smaller than the disk list's first tenth of a GB."""
    if size >= disk.GB // 10:
        return f"{disk.gb(size)} GB"
    if size >= 1 << 20:
        return f"{size / (1 << 20):.1f} MB"
    return f"{size // 1024:,} KB"


def _births(folders: Mapping[str, Row], until: float) -> dict[str, float]:
    """ctime changes with every entry. Ask Linux for the actual birth time, in batches, and match the inode again."""
    dates: dict[tuple[int, int], float] = {}
    for group in batched(folders, 256):
        left = until - time.monotonic()
        if left <= 0:
            raise TimeoutError
        # harness: allow-loop-io one stat per batch of top-level names, never per file
        done = subprocess.run(
            ["stat", "-c", "%d %i %.9W", "--", *group],
            capture_output=True,
            timeout=left,
            env={**os.environ, "LC_ALL": "C"},
        )
        for line in done.stdout.splitlines():
            device, inode, born = line.split()
            dates[int(device), int(inode)] = float(born)
    return {
        name: dates.get((row["device"], row["inode"]), 0)
        for name, row in folders.items()
    }


def _said(
    born: Mapping[str, float], until: float, trouble: list[str]
) -> list[tuple[str, str]]:
    """Only a first-person claim within a day of creation. A brief or mere mention proves nothing. No settings mean that the
    daily text is off, as in `history_night`. Its reader has checked for secrets and forgotten files already, and its flag means
    that there may be gaps."""
    from harness_core import history_days, history_state, history_text
    from harness_core.history_known import Known, Redactor

    try:
        config = history_state.settings()
    except HarnessError as exc:
        if (
            exc.code == "history_zone_unset"
            and not paths.resolve().history_toml.exists()
        ):
            return []
        raise
    days = {
        datetime.fromtimestamp(at + offset, config.zone).date()
        for at in born.values()
        for offset in (0, disk.DAY)
    }

    def read(state: history_state.State, known: Known) -> list[tuple[str, str]]:
        """A day can be forgotten between the listing and this."""
        redact = Redactor(known)
        found: list[tuple[str, str]] = []
        for day in days:
            for at in history_days.folder_of(config.root, day).glob("*.txt"):
                if time.monotonic() >= until:
                    raise TimeoutError
                match = history_days.NAME.fullmatch(at.name)
                if not match or match[2] in state.forgotten or match[1] != str(day):
                    continue
                try:
                    data = history_days.bytes_of(at)
                    if b"/dev/shm/" not in data:
                        continue
                    doc = history_text.parse(data, day, config.zone)
                except FileNotFoundError:
                    continue
                except HarnessError, OSError, ValueError:
                    trouble.append("A daily text file could not be read")
                    continue
                thread = doc.about.get("thread")
                if not thread or doc.about.get("source") != "T3":
                    continue
                for entry in doc.entries:
                    if entry.who == "Agent" and _MINE.search(entry.text):
                        for path in _MINE.findall(redact(entry.text)):
                            if (
                                path in born
                                and 0 <= entry.at.timestamp() - born[path] < disk.DAY
                            ):
                                found.append((path, thread))
        return found

    answer = history_state.answer(config, read)
    if answer and answer[1]:
        trouble.append("Daily text is being updated")
    return answer[0] if answer else []


def _created(command: str) -> Iterator[str]:
    """Literal mkdir targets in command order. Never evaluate a shell or use its output. An operator ends a command, also one
    that only sets a variable."""
    from harness_core.guard import shell

    if "mkdir" not in command or "/dev/shm/" not in command:
        return
    try:
        commands, _ = shell._scan(command)  # pyright: ignore[reportPrivateUsage]
    except shell.Unreadable, RecursionError:
        return
    assigned: dict[str, str] = {}
    stack: list[dict[str, str]] = []
    for words, op in commands:
        if words:
            yield from _targets(words, assigned)
        if op in ("(", "$("):
            stack.append(assigned.copy())
        elif op == ")" and stack:
            assigned = stack.pop()


def _targets(words: list[str], assigned: dict[str, str]) -> Iterator[str]:
    from harness_core.guard import shell

    if all(re.match(r"[a-zA-Z_]\w*=", w) for w in words):
        for word in words:
            key, _, value = word.partition("=")
            assigned[key] = value
        return
    if words[0] == "unset":
        for word in words[1:]:
            assigned.pop(word, None)
        return
    args, _ = shell._unwrap(words, ROOT)  # pyright: ignore[reportPrivateUsage]
    if not args:
        return
    name = os.path.basename(args[0])
    if name in ("bash", "sh", "dash", "zsh", "ksh"):
        if script := shell._script(args):  # pyright: ignore[reportPrivateUsage]
            yield from _created(script)
    elif name == "mkdir" and not {"--help", "--version"}.intersection(args):
        options = True
        targets = iter(args[1:])
        for word in targets:
            if options and word.startswith("-"):
                if word == "--":
                    options = False
                elif word == "--mode" or re.fullmatch(r"-[pvZ]*m", word):
                    next(targets, None)
                continue
            if match := _VAR.match(word):
                key = match[1] or match[2]
                if key not in assigned:
                    continue
                word = assigned[key] + word[match.end() :]
            if word.startswith("/dev/shm/") and not re.search(
                r"[$*?{}]", word.split("/")[3]
            ):
                yield word


def _edits(born: Mapping[str, float], until: float) -> list[tuple[str, str]]:
    """A completed mkdir or file change as the directory appeared. Never use the output of a command or a patch."""
    from harness_core import history_text, who_made

    found: list[tuple[str, str]] = []
    for thread, ended, raw in who_made.changes(born.values(), "/dev/shm/", until):
        step = history_text.table_of(json.loads(raw))
        if step.get("toolNonExecutionKind") or step.get("exitCode") not in (0, None):
            continue
        if step.get("type") == "file_change":
            changed = history_text.items_of(step.get("changes")) or [
                {"path": step.get("fileName"), "operation": step.get("operation")}
            ]
            names = [
                one.get("path")
                for one in changed
                if one.get("operation") not in ("delete", "remove")
            ]
        elif step.get("type") == "command_execution":
            command = step.get("input")
            if not isinstance(command, str) or re.search(r"\bssh\b", command):
                continue
            names = list[object](_created(command))
        else:
            continue
        for name in names:
            if (
                not isinstance(name, str)
                or not name.startswith("/dev/shm/")
                or ".." in name.split("/")
            ):
                continue
            path = "/".join(name.split("/")[:4])
            if path not in born:
                continue
            end = datetime.fromisoformat(ended).timestamp()
            start = datetime.fromisoformat(
                str(step.get("startedAt") or ended)
            ).timestamp()
            if start - 1 <= born[path] <= end + 1 and end - born[path] <= 180:
                found.append((path, thread))
    return found


def _makers(folders: dict[str, Row], until: float, trouble: list[str]) -> None:
    if not folders:
        return
    try:
        born = {p: t for p, t in _births(folders, until).items() if t}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        trouble.append(f"Folder creation times unavailable ({type(exc).__name__})")
        return
    if len(born) != len(folders):
        trouble.append("Some folder creation times unavailable")
    if not born:
        return
    by: defaultdict[str, set[str]] = defaultdict(set)
    source = "T3"
    try:
        claims = _edits(born, until)
        source = "daily text"
        claims.extend(_said(born, until, trouble))
    except (OSError, sqlite3.Error, HarnessError, ValueError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        trouble.append(f"Cannot check {source} ({why})")
        return
    for path, thread in claims:
        by[path].add(thread)
    for path, names in by.items():
        if len(names) == 1:
            thread = next(iter(names))
            if re.fullmatch(r"[\w.:%@=+-]{1,200}", thread):
                folders[path].update(thread=thread, born=born[path])


def look(
    config: paths.HarnessPaths,
    rule: Callable[[str], disk_look.Rule | None],
    now: Callable[[], float],
    until: float,
) -> Row:
    """The same allocated blocks, clock and checks for users as in the temporary folder. Nothing here can be removed. Who made a
    folder is sought for 30 seconds at most, as in other reports from T3, because its store can be busy."""
    if not ROOT.is_dir() or ROOT.is_symlink():
        return {}
    trouble: list[str] = []
    folders: dict[str, Row] = {}
    sockets: dict[str, frozenset[str]] = {}
    result: Row = {"at": now(), "trouble": trouble}
    try:
        device = ROOT.stat().st_dev
        if config.home.stat().st_dev == device:
            return {}
        space = os.statvfs(ROOT)
        result["used"] = (space.f_blocks - space.f_bfree) * space.f_frsize
        unseen = disk.DAY if space.f_flag & os.ST_RELATIME else 0
        counted: set[int] = set()
        with os.scandir(ROOT) as entries:
            for entry in entries:
                if time.monotonic() >= until:
                    raise TimeoutError
                try:
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode) or info.st_dev != device:
                        continue
                    name = entry.path
                    row = folders[name] = dict(
                        path=screen.name(name),
                        device=device,
                        inode=info.st_ino,
                        size=0,
                        newest=0,
                        why="not fully read",
                    )
                    contents = disk_clean.inside(
                        name,
                        False,
                        float("inf"),
                        unseen,
                        counting=counted,
                        ends=lambda: time.monotonic() >= until,
                    )
                    row.update(
                        size=contents.size, newest=contents.last, why=contents.why
                    )
                    sockets[name] = contents.sockets
                except TimeoutError:
                    raise
                except OSError:
                    trouble.append("A folder changed or could not be read")
        eligible = {p: r for p, r in folders.items() if not r["why"] and r["path"] == p}
        _makers(eligible, min(until, time.monotonic() + 30), trouble)
        idle = {
            p: r for p, r in eligible.items() if result["at"] - r["newest"] >= disk.DAY
        }
        if time.monotonic() >= until:
            raise TimeoutError
        if idle and not space.f_flag & os.ST_NOATIME:
            used = disk_clean.in_use(config, str(ROOT), Path("/proc"), now())
            for name, row in idle.items():
                row["why"] = used.why(name, sockets[name])
                row["idle"] = not row["why"]
        elif idle:
            trouble.append("Access times unavailable")
    except (OSError, HarnessError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        trouble.append(f"Shared memory check incomplete ({why})")
    for name, row in folders.items():
        own = rule(name) or rule(str(ROOT))
        row["owner"] = own.owner if own else row.get("thread", disk_look.NOBODY)
    result["folders"] = sorted(folders.values(), key=lambda row: -row["size"])
    return result


def note(state: Path, shared: Row) -> None:
    """Replace pending reminders in one write. Keep the receipt for each unchanged folder even if the group changes."""

    def replace(old: Any) -> Row:
        due: defaultdict[str, list[Row]] = defaultdict(list)
        before = old.get("told", {})
        told = dict(before) if shared.get("trouble") else {}
        for row in shared.get("folders", []):
            path = row["path"]
            if row.get("idle") and row.get("thread"):
                if before.get(path) == [row["inode"], row["born"], row["newest"]]:
                    told[path] = before[path]
                else:
                    due[row["thread"]].append(row)
            elif path in before:
                told[path] = before[path]
        return {"at": shared.get("at", 0), "due": due, "told": told}

    path = state / "disk/shm.json"
    if shared or path.exists():
        files.update_state(path, replace)


def notice(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    """Between steps on this machine only. Never wake a thread or send its names on to a lead."""
    from harness_core import desk

    path = state / "disk/shm.json"
    pending = desk.kept(
        "disk shm",
        state,
        lambda: cast(Row, files.read_state(path)).get("due", {}),
        path,
    )
    if me not in pending:
        return ""
    text = ""

    def take(old: Any) -> Row:
        """All is read anew, because a reset or another delivery can have come before this one since the reading without a
        lock."""
        nonlocal text
        rows: list[Row] = []
        due = old.get("due", {})
        at = old.get("at", 0)
        if 0 <= now - at < disk.DAY:
            for row in due.get(me, []):
                try:
                    info = os.lstat(row["path"])
                except OSError:
                    continue
                if (info.st_dev, info.st_ino) == (
                    row["device"],
                    row["inode"],
                ) and info.st_ctime <= row["newest"]:
                    rows.append(row)
        if rows:
            when = datetime.fromtimestamp(at).astimezone()
            names = screen.named([row["path"] for row in rows])
            size = sum(row["size"] for row in rows)
            line = (
                f"At {when:%d %b %H:%M %Z}, {names} used {amount(size)} in memory with no sign of use for a day. "
                "Check whether you still need this space. Nothing was removed."
            )
            if len(rows) > 5:
                command = (
                    screen.command("harness disk --owner {}", me) or "harness disk"
                )
                line += f" See all folders with `{command}`."
            if len(line) > room:
                return old
            text = line
            old.setdefault("told", {}).update(
                {
                    row["path"]: [row["inode"], row["born"], row["newest"]]
                    for row in rows
                }
            )
        due.pop(me, None)
        return old

    files.update_state(path, take, timeout_s=0)
    return text
