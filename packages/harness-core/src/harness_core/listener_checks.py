"""Local checks after edits. Workers identify the checkout, the front shares one queue, and only that agent gets its answer."""

import asyncio
import itertools
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from harness_core import calm_git, code_rules, comments, host, inbox, needs, paths, room
from harness_core.errors import HarnessError
from harness_core.guard import shell, ticket_tools
from harness_core.leak import repository
from harness_core.listener_cost import Costs

if TYPE_CHECKING:
    from harness_core.listener_work import Ask

type Row = dict[str, Any]
type Versions = dict[str, tuple[int, ...]]
type Key = tuple[str, str, str, int]
type Findings = dict[Key, str]

_SETTLE = 0.35
# `git status` took up to 96 ms. Room for a second one, and for the rest before the client's 250 ms.
_GIT_WAIT = 0.16
# A ready answer gets this long for its files, also if the others have used up the step's own time.
_HAND_OVER = 0.03
# A writer who never pauses still gets a whole look after this many pauses.
_LONGEST = 3
# Quick looks have places of their own. They take seconds and never wait for a whole one.
_QUICK_AT_ONCE = 3
_QUICK_SECONDS = 60
# Another machine may have no room. Its look is asked for so often, then the next edit does it.
_TRIES = 3
_COMMENTS: Final[Row] = {
    "comments": True,
    "quick": [
        *(sys.executable, "-I", "-c"),
        "from harness_core.changed_findings import tell_comments; tell_comments()",
    ],
    "suffixes": ".py .pyi .ts .tsx .mts .cts .js .jsx .mjs .cjs .go .css .sh .bash .zsh .ksh .bats".split(),
}
"""The look at new comments that every checkout gets, beside what `host.toml` names for its project."""


def _handing_in(command: str, cwd: Path) -> bool:
    with suppress(shell.Unreadable, RecursionError):
        if "commit" in command and any(
            args[0] == "commit" for _, args in shell.calls(command, cwd)
        ):
            return True
        if "harness" in command:
            parts, _ = shell._scan(command)  # pyright: ignore[reportPrivateUsage]
            for words, _ in parts:
                args, _ = shell._unwrap(words, cwd)  # pyright: ignore[reportPrivateUsage]
                if (
                    args
                    and os.path.basename(args[0]) == "harness"
                    and (
                        args[1:2] == ["land-check"]
                        or args[1:3] == ["desk", "say"]
                        and "--ready" in args
                    )
                ):
                    return True
    return False


_A_PATH = re.compile(r"(?<![\w.$}])/[\w.@+/-]+")
_A_NAME = re.compile(r"[\w.@\[\]-]+")
_A_VALUE = re.compile(r"\b([A-Za-z_]\w*)=[\"']?([^\s\"';&|()`]{1,300})")


def _suffixes(entry: Row) -> tuple[str, ...]:
    return tuple(entry.get("suffixes", [".py", ".pyi"]))


def _visited(command: str, owners: Iterable[Path], home: Path) -> dict[Path, Path]:
    """The checkouts that a command names by a whole path, each with its project. The folder of a task stands for the one of each
    project in it. Nothing is run, no folder is listed, and each is asked once."""
    from harness_core import migration_view

    values = dict(_A_VALUE.findall(command)) | {"HOME": str(home)}
    text = re.sub(r"(?<![\w/])~(?=/)", "$HOME", command)
    for _ in range(3):
        text = re.sub(
            r"\$(?:(\w+)|\{(\w+)\})", lambda m: values.get(m[1] or m[2], m[0]), text
        )
    found: dict[Path, Path] = {}
    known: dict[str, str] = {}
    for at in dict.fromkeys(_A_PATH.findall(text)[:100]):
        folder, climbed = at.rstrip("/"), list[str]()
        while folder.strip("/") and folder not in known:
            if os.path.lexists(folder + "/.git"):
                known[folder] = folder
                break
            climbed.append(folder)
            folder = os.path.dirname(folder)
        root = known.get(folder, "")
        known.update(dict.fromkeys(climbed, root))
        held = [f"{at.rstrip('/')}/{o.name}" for o in owners] if climbed else []
        for one in [root] if root else held:
            if (root or os.path.lexists(one + "/.git")) and Path(one) not in found:
                for repo, git in migration_view.checkouts(Path(one).resolve()):
                    found[repo] = git.parent
    return found


def requests(ask: Ask, settings: Row) -> list[Row]:
    """What to look at after this step. `visits` has the checkouts outside the writer's own folder: whose it is, the files that they
    have named there, and whether they hand it in."""
    from harness_core import listener_work, migration_view, radar

    data = ask.payload
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    who = thread or data.get("session_id") or data.get("conversationId")
    folder = data.get("cwd") or (data.get("workspacePaths") or [""])[0]
    if not who or not folder or not os.path.isabs(folder):
        return []
    cwd = Path(folder).resolve()
    config = paths.resolve()
    entries = {
        host.place(config, root).resolve(): entry
        for root, entry in settings.get("checks", {}).items()
        if ("threads" not in entry or thread in entry["threads"])
        and (
            not settings.get("light")
            or "quick" in entry
            or "line" in entry
            or "ruff" in entry.get("tools", [])
        )
    }
    matches = [(repo, git.parent) for repo, git in migration_view.checkouts(cwd)]
    if len(matches) > needs.ONE_PROJECT:
        matches = [one for one in matches if one[1] in entries]
    scan = ask.event == "PreInvocation"
    handing_in = False
    touched: set[Path] = set()
    visits: dict[Path, tuple[Path, set[str], bool]] = {}
    own = {repo for repo, _ in matches}
    kinds = tuple({s for e in (*entries.values(), _COMMENTS) for s in _suffixes(e)})
    calls = listener_work.calls(ask)
    if ask.provider == "antigravity" and data.get("toolCall"):
        calls = iter([inbox.guard_input(data, True, cwd)])
    for call in calls:
        if command := radar._shell_command_text(call):  # pyright: ignore[reportPrivateUsage]
            commits = _handing_in(command, cwd)
            handing_in |= commits
            if ticket_tools.read_command(command):
                continue
            scan = True
            names = {n for n in _A_NAME.findall(command) if n.endswith(kinds)}
            if not names and not commits:
                continue
            for repo, owner in _visited(command, entries, config.home).items():
                if repo not in own:
                    _, named, before = visits.get(repo, (owner, set[str](), False))
                    visits[repo] = owner, named | names, commits or before
        elif not radar.tool_failed(call) and not str(
            call.get("tool_response")
        ).startswith("<tool_use_error>"):
            for path in radar.edited_paths(call):
                at = (cwd / path).resolve()
                touched.add(at)
                if not any(at.is_relative_to(repo) for repo in own):
                    for repo, owner in _visited(str(at), entries, config.home).items():
                        visits.setdefault(repo, (owner, set[str](), False))
        if call.get("tool_name") in ("apply_patch", "write_stdin"):
            scan = True
    result: list[Row] = []
    for repo, owner, its in (
        (repo, owner, its)
        for repo, owner in [*matches, *((r, v[0]) for r, v in visits.items())]
        for its in (entries.get(owner), _COMMENTS if repo != config.home else None)
        if its
    ):
        entry: Row = its.copy()
        if settings.get("light") and its is not _COMMENTS:
            entry.pop("command", None)
            entry.pop("tools", None)
            if "quick" not in entry and "line" not in entry:
                entry["tools"] = ["ruff"]
        for name in ("command", "quick", "line"):
            if name in entry:
                program, *args = entry[name]
                entry[name] = [str(host.place(config, program)), *args]
        entry.pop("threads", None)
        names = (str(p.relative_to(repo)) for p in touched if p.is_relative_to(repo))
        suffixes = _suffixes(entry)
        more: Row = {}
        if repo not in own:
            _, named, commits = visits[repo]
            named = {n for n in named if n.endswith(suffixes)}
            more = dict(visit=sorted(named), scan=bool(named), handoff=commits, now=commits)  # fmt: skip
        result.append(
            dict(
                repo=str(repo),
                cwd=str(cwd),
                owner=str(owner),
                agent=[ask.provider, who, data.get("agent_id") or ""],
                entry=entry,
                handoff=handing_in,
                now=handing_in or ask.event in ("Stop", "StopFailure"),
                scan=scan,
                seed=ask.event in ("SessionStart", "UserPromptSubmit"),
                since=time.time_ns() - ask.spent * 1_000_000,
                versions=_versions(repo, (p for p in names if p.endswith(suffixes))),
            )
            | more
        )
    return result


def _versions(repo: Path, names: Iterable[str]) -> Versions:
    found: Versions = {}
    for name in names:
        try:
            info = (repo / name).lstat()
            found[name] = info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except FileNotFoundError, NotADirectoryError:
            found[name] = ()
    return found


def _index(repo: Path) -> tuple[int, ...] | None:
    """Linked worktrees have their own index, even when they share the project settings."""
    from harness_core import radar

    try:
        folder = radar.git_folder(repo) or repo / ".git"
        return _versions(folder, ["index"])["index"]
    except OSError:
        return None


def _dirty(
    repo: Path, suffixes: tuple[str, ...]
) -> tuple[tuple[int, ...], Versions, set[str]]:
    index = _index(repo)
    if index is None:
        raise OSError("Cannot read the checkout index")
    with repository.within(5):
        raw = calm_git.look(
            repo,
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "-z",
            "-uall",
            "--no-renames",
            "--ignore-submodules=all",
        )
    names: set[str] = set()
    conflicts: set[str] = set()
    for row in raw.split(b"\0"):
        if row:
            name = os.fsdecode(row[3:])
            if b"U" in row[:2] or row[:2] in (b"AA", b"DD"):
                conflicts.add(name)
            if name.endswith(suffixes):
                names.add(name)
    return index, _versions(repo, names), conflicts


@dataclass
class Report:
    tools: list[str]
    findings: list[Row]
    unavailable: list[str]
    equals: str = ""
    rejected: bool = False
    existing: str = ""
    checked_at: float = field(default_factory=time.time)
    counted: bool = False


def _decode(tool: str, code: int, out: bytes) -> Report:
    data: Any = json.loads(out)
    rows: list[Row] = []
    if tool == "ruff":
        for row in data:
            rows.append(
                dict(
                    path=row["filename"],
                    line=row["location"]["row"],
                    column=row["location"]["column"],
                    rule=row["code"] or tool,
                    message=row["message"],
                    fix=row["fix"].get("message") if row.get("fix") else None,
                )
            )
    elif tool == "pyright":
        for row in data["generalDiagnostics"]:
            if row["severity"] == "error":
                at = row["range"]["start"]
                rows.append(
                    dict(
                        path=row["file"],
                        line=at["line"] + 1,
                        column=at["character"] + 1,
                        rule=row.get("rule") or tool,
                        message=row["message"],
                    )
                )
    else:
        if not all(
            isinstance(part, list)
            for part in (data["tools"], data["findings"], data.get("unavailable", []))
        ):
            raise ValueError
        if not all(
            isinstance(x, str) and x.strip()
            for x in [*data["tools"], *data.get("unavailable", [])]
        ):
            raise ValueError
        report = Report(data["tools"], data["findings"], data.get("unavailable", []))
        if code == 2 and not report.unavailable:
            report.unavailable.append(tool)
        if (
            code not in (0, 1, 2)
            or report.findings
            and not report.tools
            and not report.unavailable
            or code == 1
            and not report.findings
        ):
            raise ValueError
        if report.tools and not report.unavailable:
            report.rejected = code == 1
            equals = data.get("equals")
            if code == 0 and isinstance(equals, str) and equals.isprintable():
                report.equals = equals.strip()
        return report
    if code not in (0, 1) or code == 1 and not rows:
        raise ValueError
    return Report([tool], rows, [])


def _tools(
    repo: Path, owner: Path, entry: Row, names: list[str]
) -> list[tuple[str, list[str]]]:
    if command := entry.get("command") or entry.get("line"):
        return [("project checks", [*command, *names])]
    from harness_core import verify

    files = [x for x in names if (repo / x).is_file()]
    commands: list[tuple[str, list[str]]] = []
    if files:
        for tool in entry["tools"]:
            home = (
                repo
                if any((repo / name).exists() for name in (".venv", "venv"))
                else owner
            )
            exe = verify._find_tool(home, tool)  # pyright: ignore[reportPrivateUsage]
            options = (
                ["check", "--output-format=json"]
                if tool == "ruff"
                else ["--outputjson"]
            )
            commands.append((tool, [*exe, *options, *files] if exe else []))
    return commands


def _untidy(rule: str) -> bool:
    """Whether the program runs all the same: an unused import, a style. In the middle of a change much of it is only early."""
    lint = re.fullmatch(r"([A-Z]+)\d+|\w[\w-]*\(.*\)", rule)
    return bool(lint) and not rule.startswith(("TS", "F5", "F6", "F7", "F82", "E9"))


def _one(text: str) -> str:
    return " ".join(text.split())


def _changed(repo: Path, names: set[str]) -> dict[str, list[range]]:
    """Ignore diagnostics outside the added lines unless the checker itself compared both versions."""
    from harness_core import own_changes

    if not names:
        return {}
    with repository.within(5):
        others = calm_git.look(
            repo, "--literal-pathspecs", "ls-files", "--others", "-z", "--", *names
        )
        changed = {
            os.fsdecode(path): [range(1, sys.maxsize)]
            for path in others.split(b"\0")
            if path
        }
        if tracked := names - changed.keys():
            text = calm_git.look(
                repo,
                "--literal-pathspecs",
                "diff",
                "--no-renames",
                "--default-prefix",
                "--ignore-submodules=all",
                "--unified=0",
                "HEAD",
                "--",
                *tracked,
            )
            path = ""
            for line in os.fsdecode(text).split("\n"):
                if line.startswith("diff --git "):
                    path = own_changes.path_in(line)
                elif match := re.match(r"^@@ -[\d,]+ \+(\d+)(?:,(\d+))? @@", line):
                    start = int(match[1])
                    changed.setdefault(path, []).append(
                        range(start, start + int(match[2] or 1))
                    )
    return changed


def _before(repo: Path, dirty: Versions) -> dict[str, set[int]]:
    """Files already dirty on entry may hold someone else's changes. Remember line hashes, never source."""
    return {
        p: {hash(line.strip()) for line in (repo / p).read_bytes().splitlines()}
        for p in dirty
        if (repo / p).is_file() and not (repo / p).is_symlink()
    }


def _findings(
    repo: Path,
    versions: Versions,
    report: Report,
    original: dict[str, set[int]],
    others: Callable[[str], bool],
) -> tuple[Findings, Versions]:
    """Inserting a line moves a finding, so it goes by its words, and two identical mistakes in different places still count
    twice. If something is wrong in a file that somebody else has changed in here, it is theirs to hear, and nobody is told that
    all is clean. Old problems can still fail the gate, and they never count as new ones of this writer."""
    parsed: list[tuple[str, int, Row]] = []
    hidden = False
    for row in report.findings:
        path = str((repo / row["path"]).resolve().relative_to(repo))
        if (
            not path
            or type(row["line"]) is not int
            or row["line"] < 1
            or type(row["column"]) is not int
            or row["column"] < 1
        ):
            raise ValueError
        if others(path):
            hidden = True
        else:
            parsed.append((path, row["line"], row))
    lines = _changed(
        repo, {p for p, _, row in parsed if p in versions and "new" not in row}
    )
    seen: dict[str, list[bytes]] = {}
    found: Findings = {}
    occurrences: Counter[tuple[str, str, str]] = Counter()
    positions: set[tuple[str, int, int]] = set()
    for path, number, row in parsed:
        if "new" in row:
            if row["new"] is not True:
                continue
        else:
            if not any(number in part for part in lines.get(path, [])):
                continue
            if path in original:
                if path not in seen:
                    seen[path] = (repo / path).read_bytes().splitlines()
                if (
                    number <= len(seen[path])
                    and hash(seen[path][number - 1].strip()) in original[path]
                ):
                    continue
        rule, message = _one(row["rule"]), _one(row["message"])
        identity = (path, rule, message)
        position = (path, number, int(row["column"]))
        if position in positions:
            continue
        positions.add(position)
        occurrences[identity] += 1
        key = (*identity, occurrences[identity])
        fix = row.get("fix") or row.get("remedy") or row.get("around")
        if not fix and rule in ("F821", "reportUndefinedVariable"):
            fix = "Use a name defined in this scope."
        goal = " · " + _one(fix) if fix else ""
        found[key] = f"{_one(path)}:{number}:{row['column']} {rule} — {message}{goal}"
    related = {k[0] for k in found}
    if hidden and not found:
        report.tools.clear()
    elif report.rejected and not found:
        total = len({(p, n, r["column"]) for p, n, r in parsed})
        path, number, row = parsed[0]
        report.existing = (
            f"The gate still rejects {total} existing location{'s' if total != 1 else ''}. "
            f"First at {_one(path)}:{number}:{row['column']} {_one(row['rule'])} — {_one(row['message'])}"
        )
        related.update(p for p, _, _ in parsed)
    return found, _versions(repo, related - versions.keys())


def _still(repo: Path, files: Versions, found: Findings) -> Findings:
    """Of the comments that a look has found those that still stand between the same lines, each with its line now.

    Whoever changes something right beside one may have made it a good one. The look after that edit says so.
    """
    now = _versions(repo, {key[0] for key in found})
    kept: Findings = {}
    for path, its in itertools.groupby(found.items(), key=lambda one: one[0][0]):
        if now[path] == files.get(path):
            kept.update(its)
        elif now[path]:
            text = (repo / path).read_text("utf-8", "replace")
            whole, after = comments.flat(["", *text.split("\n"), ""]), Counter[str]()
            for key, row in its:
                says = f"{key[1]} — {key[2]} · "
                around = row.partition(says)[2]
                if (at := whole.find(around, after[around])) >= 0:
                    after[around] = at + 1
                    line = whole.count("¶", 0, at) // 2 + 1
                    kept[key] = f"{_one(path)}:{line}:1 {says}{around}"
    return kept


def told(counts: Row) -> list[str]:
    """What an hour's looks took, kind by kind, and how the quick ones compare with the whole ones."""
    lines: list[str] = []
    looks: dict[str, dict[str, int]] = counts.get("looks", {})
    for kind, look in sorted(looks.items()):
        get = Counter(look)
        n, heard = max(1, get["started"]), max(1, get["told"])
        lines.append(
            f"{kind} · {get['started']} begun, {get['completed']} finished, {get['stopped']} stopped · "
            f"each: pause {get['pause_ms'] / n / 1000:.1f} s, queue {get['wait_ms'] / n / 1000:.1f} s, "
            f"asking {get['run_ms'] / n / 1000:.1f} s · {get['told']} told, "
            f"{get['step_ms'] / heard / 1000:.1f} s until the next step"
            + (f" · {get['failed']} times no answer" if get["failed"] else "")
            + (f", {get['given_up']} given up" if get["given_up"] else "")
        )
    if visits := counts.get("visits"):
        lines.append(f"{visits} edits in a worktree that isn't the writer's own folder")
    if passed := counts.get("passed_by"):
        lines.append(f"{passed} steps went by while a finished answer lay there")
    if same := counts.get("compared"):
        rules: dict[str, int] = same.get("missed_rules", {})
        most = ", ".join(f"{rule} {n}" for rule, n in Counter(rules).most_common(6))
        lines.append(
            f"{same.get('looks', 0)} whole looks after a quick one of the same files · named by both "
            f"{same.get('same', 0)}, only by the quick one {same.get('quick_only', 0)}, missed by it "
            f"{same.get('missed_in_changed', 0)} in changed files and {same.get('missed_elsewhere', 0)} elsewhere"
            + (f" ({most})" if most else "")
        )
    return lines


@dataclass
class Quick:
    """The look right after an edit. It can name a mistake. Its silence says nothing, so nobody hears of it."""

    running: asyncio.Task[None] | None = None
    files: Versions | None = None
    related: Versions = field(default_factory=dict[str, tuple[int, ...]])
    found: Findings = field(default_factory=dict[Key, str])
    named: set[Key] = field(default_factory=set[Key])
    ready: bool = False
    ended: float = 0


@dataclass(eq=False)
class Work:
    repo: Path
    owner: Path
    entry: Row
    who: tuple[str, ...]
    cwd: Path
    last: float = field(default_factory=time.monotonic)
    dirty: Versions | None = None
    index: tuple[int, ...] | None = None
    paused: bool = False
    original: dict[str, set[int]] = field(default_factory=dict[str, set[int]])
    scan: asyncio.Task[None] | None = None
    again: int = 0
    files: Versions = field(default_factory=dict[str, tuple[int, ...]])
    queued: float = 0
    edited: float = 0
    started: float = 0
    oldest: float = 0
    """The oldest edit that no whole look has answered."""
    due: float = 0
    """When the look for it was to begin."""
    at_once: bool = False
    running: asyncio.Task[None] | None = None
    quick: Quick = field(default_factory=Quick)
    compared: set[Key] = field(default_factory=set[Key])
    tries: int = 0
    ended: float = 0
    ready: Report | None = None
    related: Versions = field(default_factory=dict[str, tuple[int, ...]])
    current: Findings = field(default_factory=dict[Key, str])
    callers: dict[Key, frozenset[str]] = field(
        default_factory=dict[Key, frozenset[str]]
    )
    visible: Findings = field(default_factory=dict[Key, str])
    last_checked: Versions = field(default_factory=dict[str, tuple[int, ...]])
    told: set[Key] = field(default_factory=set[Key])
    warned: set[str] = field(default_factory=set[str])
    reminded: set[Key] = field(default_factory=set[Key])
    handoff: bool = False
    visits: bool = False
    """Somebody at work in a worktree that isn't their own folder."""
    named: set[str] = field(default_factory=set[str])
    """The file names that their commands had there."""
    removed: str = ""
    more: str = ""
    shown: Versions = field(default_factory=dict[str, tuple[int, ...]])
    details: list[str] = field(default_factory=list[str])

    @property
    def suffixes(self) -> tuple[str, ...]:
        return _suffixes(self.entry)

    @property
    def whole(self) -> bool:
        return not self.entry.keys().isdisjoint(("command", "tools", "line"))

    @property
    def away(self) -> bool:
        """The whole look runs on another machine. If it can't, nobody looks here, and nobody is told."""
        return "line" in self.entry

    @property
    def guarded(self) -> bool:
        """No whole look runs on this machine, because people work on it. So the quick one gives way to them too."""
        return self.away or not self.whole and self.kind == "quick"

    @property
    def kind(self) -> str:
        return "comments" if "comments" in self.entry else "quick"

    def new(self, found: Findings) -> list[str]:
        """What this writer hasn't heard yet. What breaks when it runs stands before what is only untidy."""
        keys = [k for k in found if k not in self.told]
        return [found[k] for k in sorted(keys, key=lambda k: _untidy(k[1]))]

    def brief(self, rows: list[str], space: int, versions: Versions) -> list[str]:
        if len(rows) <= space:
            return rows
        self.more = secrets.token_hex(12)
        self.shown, self.details = versions, rows
        cmd = f"harness listener --findings {self.more}"
        return [*rows[: space - 1], f"+{len(rows) - space + 1} more · {cmd}"]

    def pending(self) -> bool:
        """Silent and already reported findings do not count as answers waiting for a hook."""
        r = self.ready
        return bool(
            r
            and not self.paused
            and (
                self.removed
                or r.existing
                or set(r.unavailable) - self.warned
                or not self.told.issuperset(self.visible)
                or (r.tools and not self.visible and not r.unavailable)
            )
        )

    def take_quick(self, *, dated: bool = False) -> str:
        """Only what is wrong. The files stay open for the whole look, which alone may call them clean."""
        quick = self.quick
        quick.ready = False
        fresh = {k: row for k, row in quick.found.items() if k not in self.told}
        new = self.new(fresh)
        self.told.update(quick.found)
        seen = (quick.files or {}) | quick.related
        self.last_checked.update(seen)
        if not self.whole:
            self.files = {p: v for p, v in self.files.items() if seen.get(p) != v}
        if not new:
            return ""
        if self.kind == "comments":
            return self.about_comments(fresh)
        lines = ["Wrong here, from a quick look at what you changed"]
        if dated:
            when = time.strftime("%H:%M:%S UTC", time.gmtime(quick.ended))
            lines[0] += f" as of {when}. Git is still checking for edits"
        lines.extend(self.brief(new, 4, seen))
        lines.append(
            "Fix these. The whole program is checked when you pause, commit or hand in."
            if self.whole
            else "Fix these. Nothing else was checked here."
        )
        return "\n".join(lines)

    def about_comments(self, new: Findings) -> str:
        """Which of the comments just written the rule refuses, and the call that takes them out, from where the writer is."""
        near = self.cwd.is_relative_to(self.repo) or self.repo.is_relative_to(self.cwd)
        at = {k[0]: os.path.relpath(self.repo / k[0], self.cwd) if near else k[0] for k in new}  # fmt: skip
        lines = [(k[1], at[k[0]], int(re.findall(rf":(\d+):1 {k[1]} — ", row)[0])) for k, row in new.items()]  # fmt: skip
        goes = [path for rule, path, _ in lines if rule == comments.RULE]
        stays = [(path, line) for rule, path, line in lines if rule == comments.STAYS]
        more = ("--no-tests", *(() if near else (f"--workspace={self.repo}",)))
        many, it = (f"{len(new)} comments", "them") if len(new) > 1 else ("A comment", "it")  # fmt: skip
        out = [f"Then take {it} out: {comments.command(dict.fromkeys(goes), len(goes), *more)}"] if goes else []  # fmt: skip
        if stays:
            out.append(f"By hand, because `--fix` can't: {code_rules.places(stays)}")  # fmt: skip
        return "\n".join(
            (
                f"{many} that you have just written can't stay, `verify-changed` and `land-check` refuse {it}: {code_rules.places(one[1:] for one in lines)}",
                comments.KEEP,
                *out,
            )
        )

    def take(self, *, dated: bool = False) -> str:
        """At the actual reply. A timed-out question consumes nothing and no unversioned text enters the late mailbox."""
        report = self.ready
        if not report or self.paused:
            return ""
        if (
            dated
            and not (report.existing or self.visible or report.unavailable)
            and report.tools
        ):
            return ""
        bad = set(report.unavailable) - self.warned
        lines = (
            ["Local checks unavailable · " + _one(", ".join(sorted(bad)))]
            if bad
            else []
        )
        self.warned.update(bad)
        if self.removed:
            lines.append(self.removed)
            self.removed = ""
        new = self.new(self.visible)
        self.told.update(self.visible)
        tools = _one(", ".join(report.tools))
        if new:
            lines.append("Local checks")
            space = 5 - len(lines) - bool(tools)
            lines.extend(self.brief(new, space, self.files | self.related))
            if tools:
                lines.append(f"Fix these. I'll recheck automatically ({tools}).")
        elif report.existing:
            lines.append(report.existing)
        elif not self.visible and not report.unavailable and tools:
            if report.equals:
                lines.append(
                    f"Clean: {report.equals}, for your files as they are now. "
                    "Don't start it by hand, also not before the hand-in. Your next edit starts it again."
                )
            elif not lines:
                lines.append(
                    f"Nothing new found · {tools} · {len(self.files)} file{'s' if len(self.files) != 1 else ''}. "
                    "No need to rerun these tools until hand-in."
                )
        self.last_checked.update(self.files)
        self.last_checked.update(self.related)
        self.files.clear()
        self.ready = None
        if dated and lines and (report.existing or self.visible):
            when = time.strftime("%H:%M:%S UTC", time.gmtime(report.checked_at))
            lines.insert(0, f"Findings as of {when}. Git is still checking for edits.")
        return "\n".join(lines)


class Checks:
    def __init__(self, costs: Costs) -> None:
        """`asker` is under which name the front knows whoever asks. It has that before a worker has read the question."""
        self.costs = costs
        self.by_agent: dict[tuple[str, ...], Work] = {}
        self.asker: dict[tuple[str, str], set[tuple[str, ...]]] = {}
        self.waiting: dict[Work, float] = {}
        self.active: set[Work] = set()
        self.quick_waiting: dict[Work, float] = {}
        self.quick_active: set[Work] = set()
        self.driver: asyncio.Task[None] | None = None
        self.scans = asyncio.Semaphore(3)
        self.closed = False

    def count(self, name: str, n: int = 1) -> None:
        row = self.costs.hour().setdefault("checks", {})
        row[name] = row.get(name, 0) + n

    def look(self, kind: str, away: bool = False, **more: int) -> None:
        """What each kind of look took, where it ran and how long its answer waited for a step."""
        looks = self.costs.hour().setdefault("checks", {}).setdefault("looks", {})
        row = looks.setdefault(f"{kind} {'elsewhere' if away else 'here'}", {})
        for name, n in more.items():
            row[name] = row.get(name, 0) + n

    def holds(self, who: tuple[str, str]) -> bool:
        """Whether a finished answer lies here for whoever asks. Without it no step waits for anything."""
        works = (self.by_agent.get(key) for key in self.asker.get(who, ()))
        return any(w and (w.pending() or w.quick.ready) for w in works)

    def offer(self, request: Row, who: tuple[str, str] = ("", "")) -> Work | None:
        """Take up what a step has changed. Its scan may only now find the edit that it commits, so `at_once` holds for that too."""
        if self.closed:
            return None
        key = (*request["agent"], request["repo"], str("comments" in request["entry"]))
        old = self.by_agent.get(key)
        visit: list[str] | None = request.get("visit")
        if visit is not None and not (visit or request["versions"] or old):
            return None
        if who[0]:
            self.asker.setdefault(who, set()).add(key)
        if old and old.entry != request["entry"]:
            self.drop(key)
            old = None
        work = self.by_agent.setdefault(
            key,
            Work(
                Path(request["repo"]),
                Path(request["owner"]),
                request["entry"],
                tuple(request["agent"]),
                Path(request["cwd"]),
            ),
        )
        work.cwd = Path(request["cwd"])
        work.visits = visit is not None and (work.visits or not old)
        work.named.update(visit or ())
        work.last = time.monotonic()
        if work.kind == "quick":
            work.handoff |= request["handoff"] and bool(work.told - work.reminded)
        versions = {p: tuple(v) for p, v in request["versions"].items()}
        if request["now"] or request["scan"] or versions:
            work.at_once = request["now"]
        if work.at_once and work in self.waiting:
            self.waiting[work] = min(self.waiting[work], time.monotonic())
        if versions:
            self.edit(work, versions)
            if work.dirty is not None:
                work.dirty.update(versions)
        seed = request["seed"] and work.dirty is None and work.scan is None
        pending = work.index is None and bool(work.files) and not work.scan
        if request["scan"] or seed or pending:
            self.rescan(work, seed, request["since"])
        return work if work.ready or work.quick.ready or work.handoff else None

    def visited(self, who: tuple[str, str], ends: bool) -> list[Work]:
        """What has an answer in a worktree that is not the asker's own folder. No later step has to name it again."""
        found = [self.by_agent.get(key) for key in self.asker.get(who, ())]
        works = [w for w in found if w and w.visits]
        for work in works:
            work.last = time.monotonic()
            if ends:
                work.at_once = True
                if work in self.waiting:
                    self.waiting[work] = min(self.waiting[work], time.monotonic())
        return [w for w in works if w.ready or w.quick.ready]

    def others(self, work: Work, files: Versions) -> Callable[[str], bool]:
        """Which places are not this writer's to hear of. In a worktree that isn't their own folder that is all but what they
        have changed, and in their own what a visitor has changed."""
        if work.visits:
            return lambda path: path not in files
        theirs = {
            p
            for o in self.by_agent.values()
            if o.visits and o.repo == work.repo
            for p in o.files.keys() | o.last_checked.keys()
        }
        return lambda path: path in theirs and path not in files

    def visitors(
        self, work: Work, now: Versions, named: set[str], since: int
    ) -> Versions:
        """What a visitor's command has named, and written in its own time. Somebody else at work there has their own files."""
        theirs = {
            p
            for o in self.by_agent.values()
            if o.who != work.who and o.repo == work.repo
            for p in o.files.keys() | o.last_checked.keys()
        }
        return {
            p: v
            for p, v in now.items()
            if (not v or v[-1] >= since)
            and os.path.basename(p) in named
            and p not in theirs
        }

    def rescan(
        self, work: Work, seed: bool, since: int, *, verifying: bool = False
    ) -> asyncio.Task[None]:
        if work.scan:
            work.again = work.again or since
        else:
            work.scan = asyncio.create_task(self.scan(work, seed, since, verifying))
        return work.scan

    async def scan(
        self, work: Work, seed: bool, since: int, verifying: bool = False
    ) -> None:
        """One outstanding status per checkout and agent. A second shell command while it runs needs just one more. An edit may
        arrive before the first status has even started, and then it is none of what was there before. While files clash all
        edits are remembered, also a solution that was written before `git add`. A visitor hears of what they have written here
        themselves. Another writer's earlier edits were already there when the command ran. If it fails, the inputs stay for the
        next hook, because a missing checkout must not start Git every 200 ms."""
        try:
            while True:
                named, work.named = work.named, set[str]()
                async with self.scans:
                    index, now, conflicts = await asyncio.to_thread(
                        _dirty, work.repo, work.suffixes
                    )
                    if seed:
                        work.original = await asyncio.to_thread(
                            _before,
                            work.repo,
                            {p: v for p, v in now.items() if p not in conflicts},
                        )
                        for p, stamp in list(now.items()):
                            if (
                                p in work.files
                                or work.again
                                and (not stamp or stamp[-1] >= work.again)
                            ):
                                work.original.pop(p, None)
                                del now[p]
                changed = conflicts & now.keys()
                if not seed:
                    if work.dirty is None:
                        changed.update(
                            p for p, v in now.items() if not v or v[-1] >= since
                        )
                    else:
                        changed.update(
                            p
                            for p in work.dirty.keys() | now.keys()
                            if work.dirty.get(p) != now.get(p)
                        )
                transition = work.paused != bool(conflicts) or (
                    work.paused and work.index is None
                )
                if transition:
                    work.more = ""
                    work.handoff = False
                    work.removed = ""
                    changed.update(work.files)
                if work.visits:
                    mine = self.visitors(work, now, named, since)
                    kept = await asyncio.to_thread(_versions, work.repo, work.files)
                    if any(
                        v != work.files.get(p) for p, v in kept.items() if p not in mine
                    ):
                        self.leave(work)
                    if mine:
                        self.count("visits")
                        self.edit(work, mine)
                    elif transition and work.files:
                        self.edit(work, work.files.copy(), force=True)
                elif changed:
                    versions = await asyncio.to_thread(_versions, work.repo, changed)
                    for other in self.by_agent.values():
                        if other.visits and other.repo == work.repo:
                            seen = other.last_checked | other.files
                            versions = {
                                p: v for p, v in versions.items() if seen.get(p) != v
                            }
                    if verifying and not transition and not work.again:
                        versions = {
                            p: v for p, v in versions.items() if not v or v[-1] >= since
                        }
                    self.edit(work, versions, force=transition)
                work.index = index
                work.paused = bool(conflicts)
                work.dirty = now
                if not work.again:
                    break
                since, work.again = work.again, 0
                seed = verifying = False
        except OSError, HarnessError, ValueError:
            self.count("scan_failed")
            work.paused = True
            work.index = None
            self.waiting.pop(work, None)
            self.quick_waiting.pop(work, None)
            self.cancel(work)
        finally:
            work.scan = None

    def cancel(self, work: Work, *, edits: bool = False) -> None:
        """End what runs. If the writer only edits on, the comments that were found are told all the same, or they would never hear of them."""
        work.ready = None
        if work.running and not work.running.cancelling() and work.running.cancel():
            self.count("superseded")
            self.look("whole", work.away, stopped=1)
        quick = work.quick
        quick.ready &= edits and work.kind == "comments"
        if quick.running and not quick.running.cancelling() and quick.running.cancel():
            self.look(work.kind, stopped=1)

    def leave(self, work: Work) -> None:
        """Somebody else has written in a visitor's file since. What is wrong in it now may be theirs."""
        work.files.clear()
        self.waiting.pop(work, None)
        self.quick_waiting.pop(work, None)
        self.cancel(work)

    def edit(self, work: Work, versions: Versions, *, force: bool = False) -> None:
        if (
            force
            and work.visits
            and any(work.files.get(p) != v for p, v in versions.items())
        ):
            self.leave(work)
            return
        if not force and all(
            work.files.get(p, work.last_checked.get(p)) == v
            for p, v in versions.items()
        ):
            return
        work.more = ""
        work.tries = 0
        work.files.update(versions)
        self.cancel(work, edits=not force)
        now = time.monotonic()
        if not force:
            work.edited = now
        if force or work not in self.waiting:
            work.queued = now
        if "quick" in work.entry:
            self.quick_waiting[work] = now + _SETTLE
        if work.whole:
            work.oldest = work.oldest or now
            pause = 0 if force or work.at_once else work.entry.get("pause", 0)
            self.waiting[work] = max(
                now + _SETTLE, min(now + pause, work.oldest + _LONGEST * pause)
            )
        if not self.driver or self.driver.done():
            self.driver = asyncio.create_task(self.dispatch())

    def indexed(self, work: Work, index: tuple[int, ...] | None) -> bool:
        """Use a status only for the index it saw. On change start a scan without waiting for Git."""
        if work.index is None:
            return False
        if work.index != index:
            if not work.scan and not self.closed:
                self.rescan(work, False, time.time_ns())
            return False
        return not work.paused

    async def readable(self, work: Work) -> bool:
        return self.indexed(work, await asyncio.to_thread(_index, work.repo))

    def overdue(self, now: float) -> None:
        """Count even an agent that never asks again. Charge each answer only once."""
        for work in self.by_agent.values():
            if (
                work.ready
                and not work.ready.counted
                and now - work.due > 120
                and work.pending()
            ):
                work.ready.counted = True
                self.count("over_two_minutes")

    async def replies(
        self, works: list[Work], deadline: float, latest: float = math.inf
    ) -> str:
        """Wait once for the scans of completed checks only. Never cancel a scan with the hook. After `latest` nobody hears it."""
        repos = {w.repo for w in works if w.pending() or w.quick.ready}
        scans = {w.scan for w in self.by_agent.values() if w.repo in repos and w.scan}
        replies: list[str] = []
        if repos:
            wait = _HAND_OVER + (_GIT_WAIT if scans else 0)
            deadline = min(max(deadline, time.monotonic() + wait), latest)
        if scans:
            left = max(0, latest - _HAND_OVER - time.monotonic())
            await asyncio.wait(scans, timeout=min(_GIT_WAIT, left))
        with suppress(TimeoutError):
            async with asyncio.timeout(deadline - time.monotonic()):
                for work in works:
                    if text := await self.answer(work):
                        at = f"In {work.repo.parent.name}/{work.repo.name}:\n"
                        replies.append(at + text if work.visits else text)
        return "\n\n".join(replies)

    async def answer(self, work: Work) -> str:
        """What this writer hears now. The first reply is counted, in its own hour, and never the reminder at hand-in."""
        dated = any(w.scan for w in self.by_agent.values() if w.repo == work.repo)
        if work.ready:
            report = work.ready
            if await self.valid(work):
                text = work.take(dated=dated)
                if text:
                    now = time.monotonic()
                    ms = round((now - work.queued) * 1000)
                    if now - work.due > 120 and not report.counted:
                        self.count("over_two_minutes")
                    self.look(
                        "whole",
                        work.away,
                        told=1,
                        step_ms=round((now - work.ended) * 1000),
                    )
                    checks = self.costs.hour().setdefault("checks", {})
                    sent = checks.setdefault("delivery", {}).setdefault(
                        work.who[0], [0, 0, 0]
                    )
                    sent[0] += 1
                    sent[1] += ms
                    sent[2] = max(sent[2], ms)
                return text
        elif work.quick.ready:
            if await self.quick_valid(work) and (text := work.take_quick(dated=dated)):
                now = time.monotonic()
                self.look(
                    work.kind,
                    told=1,
                    step_ms=round((time.time() - work.quick.ended) * 1000),
                    told_ms=round((now - (work.edited or work.queued)) * 1000),
                )
                return text
        elif work.handoff and not work.files:
            keys = work.told - work.reminded
            versions = {k[0]: work.last_checked[k[0]] for k in keys}
            with suppress(OSError):
                now = await asyncio.to_thread(_versions, work.repo, versions)
                if await self.readable(work) and work.handoff and not work.files:
                    work.handoff = False
                    open_ = {k for k in keys if versions[k[0]] == now[k[0]]}
                    work.reminded.update(open_)
                    lines = [text for k, text in work.current.items() if k in open_]
                    if lines:
                        return "Still open at hand-in\n" + "\n".join(
                            work.brief(lines, 4, now)
                        )
        return ""

    async def quick_valid(self, work: Work) -> bool:
        quick = work.quick
        seen = (quick.files or {}) | quick.related
        found = quick.found
        try:
            if work.kind == "comments":
                still = await asyncio.to_thread(_still, work.repo, seen, found)
                if not await self.readable(work) or quick.found is not found:
                    return False
                quick.found = still
                return quick.ready
            now = await asyncio.to_thread(_versions, work.repo, seen)
        except OSError:
            return False
        return await self.readable(work) and quick.ready and seen == now

    async def valid(self, work: Work) -> bool:
        """A second writer in the same checkout can change a different file. Then what was said of all of it (`equals`,
        `existing`) no longer holds."""
        report = work.ready
        if not report:
            return False
        files = work.files | work.related
        try:
            now = await asyncio.to_thread(_versions, work.repo, files)
        except OSError:
            return False
        if not await self.readable(work) or work.ready is not report:
            return False
        fresh = files == now
        if report.equals or report.existing:
            for other in self.by_agent.values():
                if other.repo != work.repo or other.kind == "comments":
                    continue
                if other.edited > work.started:
                    fresh = False
        if fresh:
            return True
        self.count("stale")
        self.edit(work, {p: now[p] for p in work.files}, force=True)
        return False

    async def findings(self, token: str) -> list[str]:
        for work in self.by_agent.values():
            if token and token == work.more:
                now = await asyncio.to_thread(_versions, work.repo, work.shown)
                if (
                    await self.readable(work)
                    and work.more == token
                    and work.shown == now
                ):
                    return work.details
                break
        return []

    async def dispatch(self) -> None:
        """Only jobs that are due or running are watched, because a merge can start or finish between hooks. A light host keeps
        to the project's number, and begins nothing while another project holds its starts. The services already run at idle CPU
        weight, so the bound for the whole machine is one on memory. Whoever hands in goes first, then whoever has paused
        longest. Elsewhere the places are the machine's, not the project's."""
        while self.waiting or self.active or self.quick_waiting or self.quick_active:
            now = time.monotonic()
            due_now = {
                w
                for queue in (self.waiting, self.quick_waiting)
                for w, due in queue.items()
                if due <= now
            }
            watched = {
                w for w in due_now | self.active | self.quick_active if not w.scan
            }
            indexes = await asyncio.to_thread(
                lambda: {repo: _index(repo) for repo in {w.repo for w in watched}}
            )
            busy = self.active | self.quick_active
            eligible = {
                w
                for w in watched
                if (w in self.waiting or w in self.quick_waiting or w in busy)
                and self.indexed(w, indexes[w.repo])
            }
            held = any(w.guarded for w in self.quick_waiting) and (
                await asyncio.to_thread(room.paused, paths.resolve())
            )
            for work, due in list(self.quick_waiting.items()):
                if len(self.quick_active) >= _QUICK_AT_ONCE:
                    break
                same = sum(other.owner == work.owner for other in self.quick_active)
                if work.guarded and (held or same >= work.entry.get("jobs", 1)):
                    continue
                if (
                    work in eligible
                    and not work.scan
                    and not work.quick.running
                    and time.monotonic() >= due
                ):
                    del self.quick_waiting[work]
                    self.quick_active.add(work)
                    work.quick.running = asyncio.create_task(self.run_quick(work, due))
                    work.quick.running.add_done_callback(
                        lambda _, w=work: self.quick_finished(w)
                    )
            for work, due in sorted(
                self.waiting.items(), key=lambda one: (not one[0].at_once, one[1])
            ):
                away = sum(other.away for other in self.active)
                if not work.away and len(self.active) - away >= 3:
                    continue
                if (
                    work not in eligible
                    or work.scan
                    or work.running
                    or time.monotonic() < due
                ):
                    continue
                same = (
                    away
                    if work.away
                    else sum(o.owner == work.owner for o in self.active)
                )
                if same >= work.entry.get("jobs", 1):
                    continue
                del self.waiting[work]
                work.due = due
                self.active.add(work)
                work.running = asyncio.create_task(self.run(work))
                work.running.add_done_callback(lambda _, w=work: self.finished(w))
            if self.waiting or self.active or self.quick_waiting or self.quick_active:
                await asyncio.sleep(0.2)

    def finished(self, work: Work) -> None:
        self.active.remove(work)
        work.running = None

    def quick_finished(self, work: Work) -> None:
        self.quick_active.remove(work)
        work.quick.running = None

    async def run_quick(self, work: Work, due: float) -> None:
        """One quick look. Only what such a look has named can be gone for it, because it knows nothing about the other rules."""
        began, stamp, quick = time.monotonic(), time.time_ns(), work.quick
        files = work.files.copy()
        self.look(work.kind, started=1, wait_ms=round((began - due) * 1000))
        try:
            names = ["./" + p for p in sorted(files)]
            report = await self.invoke(
                work, "quick look", [*work.entry["quick"], *names], quick=True
            )
            found, related = await asyncio.to_thread(
                _findings,
                work.repo,
                files,
                report,
                work.original,
                self.others(work, files),
            )
            now = await asyncio.to_thread(_versions, work.repo, files)
            if files != now or any(v and v[-1] > stamp for v in related.values()):
                self.look(work.kind, stale=1)
                return
            if report.unavailable:
                self.look(work.kind, failed=1)
            else:
                gone = {
                    k
                    for k in quick.named & work.current.keys() - found.keys()
                    if k[0] in files
                }
                self.count("gone", len(gone))
                self.forget(work, gone)
                quick.named -= gone
            new = found.keys() - work.current.keys()
            self.count("findings", len(new))
            self.look(work.kind, completed=1, findings=len(new))
            work.current.update(found)
            inputs = frozenset(files)
            for key in found:
                if key[0] in related:
                    work.callers[key] = inputs
            quick.named.update(found)
            quick.files, quick.related, quick.found = files, related, found
            quick.ended = time.time()
            quick.ready = not work.told.issuperset(found)
            if not work.whole and not quick.ready:
                work.last_checked.update(files)
                work.files.clear()
        except Exception as exc:
            print(f"Quick look failed ({type(exc).__name__}).", file=sys.stderr)
            self.look(work.kind, failed=1)
        finally:
            self.look(work.kind, run_ms=round((time.monotonic() - began) * 1000))

    def forget(self, work: Work, gone: set[Key]) -> None:
        for key in gone:
            work.current.pop(key, None)
            work.callers.pop(key, None)
        work.told.difference_update(gone)
        work.reminded.difference_update(gone)

    def compare(self, work: Work, files: Versions, found: Findings) -> None:
        """What the quick look had said about the very same files. Each mistake counts once while it stays."""
        if "quick" not in work.entry:
            return
        rows = self.costs.hour().setdefault("checks", {})
        row = rows.setdefault("compared", {})
        if work.quick.files != files:
            row["other_state"] = row.get("other_state", 0) + 1
            return
        quick = work.quick.found.keys()
        for name, keys in (
            ("same", quick & found.keys()),
            ("quick_only", quick - found.keys()),
            ("missed_in_changed", {k for k in found.keys() - quick if k[0] in files}),
            (
                "missed_elsewhere",
                {k for k in found.keys() - quick if k[0] not in files},
            ),
        ):
            fresh = keys - work.compared
            row[name] = row.get(name, 0) + len(fresh)
            if name.startswith("missed"):
                rules = row.setdefault("missed_rules", {})
                for key in fresh:
                    rules[key[1]] = rules.get(key[1], 0) + 1
        row["looks"] = row.get("looks", 0) + 1
        work.compared = {*quick, *found}

    async def invoke(
        self, work: Work, tool: str, cmd: list[str], *, quick: bool = False
    ) -> Report:
        """Elsewhere it may stand in line for a minute first, so it has longer. At idle weight a quick look would wait on a full
        machine for the whole ones. A light machine has none, and people work there, so nothing of ours takes anything from
        them."""
        from harness_core import listener_service

        if not cmd:
            return Report([], [], [tool])
        stop = threading.Event()
        seconds = work.entry.get("seconds", 240 if work.away else 90)
        more: Row = {"weight": "100"} if quick and not work.guarded else {}
        if work.away and not quick:
            more["clears"] = 10
        job = asyncio.create_task(
            asyncio.to_thread(
                listener_service.check,
                work.repo,
                cmd,
                work.entry.get("memory_mib", 2048),
                min(seconds, _QUICK_SECONDS) if quick else seconds,
                stop,
                **more,
            )
        )
        try:
            code, out = await asyncio.shield(job)
            return await asyncio.to_thread(_decode, tool, code, out)
        except asyncio.CancelledError:
            stop.set()
            await asyncio.gather(job, return_exceptions=True)
            raise
        except OSError, ValueError, KeyError, TypeError, AttributeError, HarnessError:
            return Report([], [], [tool])

    async def run(self, work: Work) -> None:
        """After a merge a look begins without an edit of its own. What another machine could not ask keeps its answer from
        being clean, and that is all. The checkout is verified here in the background, because a hook's reply never starts Git.
        A fast checker may have finished before the queue saw the new index. The tool that found something may be the one that
        could not run now, and then nobody knows whether it is still there."""
        began = work.started = time.monotonic()
        stamp = time.time_ns()
        wait = round((began - work.due) * 1000)
        self.count("started")
        self.count("wait_ms", wait)
        row = self.costs.hour()["checks"]
        row["max_wait_ms"] = max(row.get("max_wait_ms", 0), wait)
        self.look(
            "whole",
            work.away,
            started=1,
            pause_ms=max(0, round((work.due - (work.edited or work.due)) * 1000)),
            wait_ms=wait,
        )
        files = work.files.copy()
        report = Report([], [], [])
        try:
            cmds = await asyncio.to_thread(
                _tools,
                work.repo,
                work.owner,
                work.entry,
                ["./" + p for p in sorted(files)],
            )
            for tool, cmd in cmds:
                part = await self.invoke(work, tool, cmd)
                if work.away:
                    if part.unavailable and not part.tools:
                        self.later(work)
                        return
                    work.warned.update(part.unavailable)
                if part.equals:
                    await asyncio.shield(
                        self.rescan(work, False, stamp, verifying=True)
                    )
                elif not await self.readable(work) and work.scan:
                    await asyncio.shield(work.scan)
                if "tools" not in work.entry:
                    report = part
                else:
                    report.checked_at = part.checked_at
                    report.tools.extend(part.tools)
                    report.findings.extend(part.findings)
                    report.unavailable.extend(part.unavailable)
            found, related = await asyncio.to_thread(
                _findings,
                work.repo,
                files,
                report,
                work.original,
                self.others(work, files),
            )
            now = await asyncio.to_thread(_versions, work.repo, files)
            if files != now or any(v and v[-1] > stamp for v in related.values()):
                self.count("stale")
                work.running = None
                self.edit(work, now, force=True)
                return
            report.findings.clear()
            work.related = related
            work.visible = found
            self.count("findings", len(found.keys() - work.current.keys()))
            gone = {
                k
                for k in work.current.keys() - found.keys()
                if k[0] in files
                or k in work.callers
                and work.callers[k].issubset(files)
            }
            if not report.unavailable:
                self.count("gone", len(gone))
                removed = {k[0] for k in gone if files.get(k[0]) == ()}
                if removed:
                    self.count("removed", len(removed))
                    work.removed = f"Finding gone with {_one(min(removed))}. Check that removal was intended."
                self.compare(work, files, found)
            self.forget(work, gone)
            work.current.update(found)
            inputs = frozenset(files)
            for key in found:
                if key[0] in related:
                    work.callers[key] = inputs
                else:
                    work.callers.pop(key, None)
        except Exception as exc:
            print(f"Local checks failed ({type(exc).__name__}).", file=sys.stderr)
            report = Report([], [], ["project checks"])
            work.visible = {}
            work.related = {}
        finally:
            ms = round((time.monotonic() - began) * 1000)
            self.count("run_ms", ms)
            self.look("whole", work.away, run_ms=ms)
        work.ready = report
        work.quick.ready = False
        work.oldest = 0
        work.ended = time.monotonic()
        self.count("completed")
        self.look("whole", work.away, completed=1)
        if report.unavailable:
            self.count("failed")
        if work.ended - work.due > 60:
            self.count("over_minute")

    def later(self, work: Work) -> None:
        """No room there, no connection, or the files changed meanwhile. The edits still wait for a whole look. After the last
        try its writer hears nothing and may take that for good news, so at least the numbers say it."""
        self.look("whole", work.away, failed=1)
        work.tries += 1
        if work.tries < _TRIES:
            self.waiting[work] = time.monotonic() + max(60, work.entry.get("pause", 0))
        else:
            self.look("whole", work.away, given_up=1)

    def drop(self, key: tuple[str, ...]) -> None:
        work = self.by_agent.pop(key)
        self.waiting.pop(work, None)
        self.quick_waiting.pop(work, None)
        work.ready = None
        work.quick.ready = False
        work.index = None
        for task in (work.scan, work.running, work.quick.running):
            if task and not task.cancelling():
                task.cancel()

    def tidy(self, old: float) -> None:
        for key, work in list(self.by_agent.items()):
            if work.last < old:
                self.drop(key)
        for who, keys in list(self.asker.items()):
            if keys.isdisjoint(self.by_agent):
                del self.asker[who]

    def stop(self) -> None:
        self.closed = True
        self.tidy(float("inf"))
