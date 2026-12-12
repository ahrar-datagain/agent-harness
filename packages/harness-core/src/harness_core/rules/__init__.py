"""Plan reversible changes to a single personal instruction file."""

import codecs
import hashlib
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from harness_core import markdown
from harness_core.errors import HarnessError
from harness_core.skills import tree

# https://code.claude.com/docs/en/memory (startup files over 4 MiB are skipped)
# https://antigravity.google/docs/rules/ (bytes after inline expansion)
# Codex's project_doc_max_bytes limits project files, not its global AGENTS.md.
LIMITS = {"CLAUDE.md": 4 * 1024 * 1024, "GEMINI.md": 24_000}
ANTIGRAVITY_NOTE = "Antigravity shares 20,000 tokens across active rules."
NAMES = {*LIMITS, "AGENTS.md"}
HEADER = re.compile(rb"<!-- Team rules, version ([1-9][0-9]*) -->")
START = b"<!-- BEGIN agent-harness "
END = b"<!-- END agent-harness -->"
MARK = re.compile(rb"<!--\s*(?:BEGIN|END)\s+agent-harness", re.I)
OPEN = re.compile(re.escape(START) + rb"v1 (new|file|join) ([a-f0-9]{64}) -->")
IMPORT = re.compile(rb"(?:^|\s)@(?:\[|[~./\w])")
REFERENCE = re.compile(r"""(?<!\S)@((?:\\ |[^\s"'\\])+)""")


def digest(data: bytes | None) -> str:
    return "-" if data is None else hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Team:
    version: int
    body: bytes = field(repr=False)

    @classmethod
    def parse(cls, raw: bytes) -> Team:
        raw.decode()
        body = raw.replace(b"\r\n", b"\n").rstrip(b"\n") + b"\n"
        header, _, text = body.partition(b"\n")
        match = HEADER.fullmatch(header)
        if not match or not text.strip() or MARK.search(body) or IMPORT.search(body):
            raise ValueError
        if any(c < 32 and c not in (9, 10) for c in body):
            raise ValueError
        return cls(int(match[1]), body)

    def block(self, kind: bytes = b"file", nl: bytes = b"\n") -> bytes:
        body = self.body.replace(b"\n", nl)
        checksum = digest(kind + nl + body).encode()
        return START + b"v1 " + kind + b" " + checksum + b" -->" + nl + body + END + nl


@dataclass
class Plan:
    state: str
    before: bytes | None = field(default=None, repr=False)
    after: bytes | None = field(default=None, repr=False)
    info: os.stat_result | None = field(default=None, repr=False, compare=False)
    block: bytes = field(default=b"", repr=False)
    detail: str = ""
    manual: str = ""
    span: tuple[int, int] | None = None
    destinations: frozenset[Path] = field(default_factory=frozenset[Path], repr=False)

    @property
    def size(self) -> int:
        return len(self.after or b"")


def _splice(plan: Plan, team: Team | None, remove: bool) -> None:
    raw = plan.before or b""
    head = raw.removeprefix(codecs.BOM_UTF8)
    if b"\x00" in head or b"\r" in head.replace(b"\r\n", b""):
        raise ValueError
    head.decode()
    tail = b""
    prefix = raw
    nl = b"\r\n" if head.rpartition(b"\n")[0].endswith(b"\r") else b"\n"
    kind = b"new" if plan.before is None else b"file"
    old = None
    marks = list(MARK.finditer(head))
    if marks:
        plan.state = "damaged"
        if len(marks) != 2:
            return
        first, last = (m.start() for m in marks)
        prefix = raw[: len(raw) - len(head) + first]
        if first and head[first - 1 : first] != b"\n":
            return
        line, _, rest = head[first:last].partition(b"\n")
        nl = b"\r\n" if line.endswith(b"\r") else b"\n"
        begin = OPEN.fullmatch(line.removesuffix(b"\r"))
        if not begin or not (head[last:] == END or head[last:].startswith(END + nl)):
            return
        kind, checksum = begin.groups()
        tail = head[last + len(END) + len(nl) :]
        plan.span = (
            prefix.count(b"\n") + 1,
            raw[: len(raw) - len(tail)].count(b"\n") + int(head[last:] == END),
        )
        if kind == b"join":
            if not prefix.endswith(nl):
                return
            prefix = prefix[: -len(nl)]
        if checksum != digest(kind + nl + rest).encode():
            plan.state = "edited"
            if team:
                plan.block = team.block(kind, nl)
            expected = team.body.splitlines() if team else []
            actual = rest.splitlines()
            offset = next(
                (i for i, (a, b) in enumerate(zip(actual, expected)) if a != b),
                min(len(actual), len(expected)),
            )
            plan.detail = f"Compare from block line {offset + 2} with the team text."
            return
        old = Team.parse(rest)
    elif re.search(rb"<!--\s*(BEGIN|END) shared rules", head, re.I):
        plan.state = "shared"
        return
    elif head and not head.endswith(b"\n"):
        kind = b"join"

    if remove:
        if old:
            plan.state = "remove"
            if kind == b"join" and tail:
                prefix += nl
            plan.after = (
                None if kind == b"new" and not (prefix or tail) else prefix + tail
            )
        return
    assert team
    if old and old.version > team.version:
        plan.state = "newer"
        return
    plan.block = team.block(kind, nl)
    if old and old.version == team.version and old != team:
        plan.state = "different"
        return
    if not old and team.body.strip() in raw.replace(b"\r\n", b"\n"):
        plan.state = "shared"
        return
    plan.state = "current" if old == team else "older" if old else "missing"
    plan.after = prefix + (nl if kind == b"join" else b"") + plan.block + tail


def _read(path: Path) -> tuple[os.stat_result, bytes]:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise HarnessError("rules_unsafe")
    if not info.st_mode & stat.S_IRUSR:
        raise PermissionError
    return info, tree.read(path, info)


def source(root: Path) -> Team | None:
    path = root / "team/agents.md"
    try:
        with tree.directory(path.parent):
            return Team.parse(_read(path)[1])
    except FileNotFoundError:
        return None


def _related(folder: Path, name: str) -> Plan | None:
    """Check another global instruction file without making it a write target."""
    path = folder / name
    try:
        # A missing file is harmless. A dangling link needs attention.
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        target = path.resolve(strict=True)
        if target.name not in NAMES and target.name != "AGENTS.override.md":
            raise HarnessError("rules_unsafe")
        raw = _read(target)[1]
        text = raw.decode()
    except OSError, HarnessError, ValueError:
        return Plan("unreadable", detail=name)
    if name == "AGENTS.override.md":
        return Plan("hidden") if text.strip() else None
    if MARK.search(raw):
        return Plan("shared", detail=f"Found a rules marker in {name}.")
    return None


def _duplicate(path: Path, data: bytes, destinations: frozenset[Path]) -> bool:
    """Check direct Claude imports outside code. Never open arbitrary @mentions."""
    for ref in REFERENCE.findall(markdown.mask_code(data.decode("utf-8-sig"))):
        name = ref.replace("\\ ", " ")
        target = Path.home() / name[2:] if name.startswith("~/") else path.parent / name
        try:
            resolved = target.resolve()
            if resolved in destinations and resolved != path:
                return True
            if resolved.suffix.lower() not in (".md", ".markdown"):
                continue
            if target.is_symlink() and resolved.name not in NAMES:
                continue
            if MARK.search(_read(resolved)[1]):
                return True
        except OSError, HarnessError:
            continue
    return False


def inspect(
    path: Path,
    team: Team | None,
    *,
    remove: bool = False,
    destinations: frozenset[Path] = frozenset(),
) -> Plan:
    """No mutation, no private text in report fields."""
    plan = Plan("missing", destinations=destinations)
    try:
        if any(p.is_symlink() for p in path.parents):
            plan.manual = "a symbolic link"
            path = path.parent.resolve(strict=True) / path.name
            if not os.path.lexists(path):
                return Plan("link")
        with tree.directory(path.parent, owned=True) as parent:
            parent_info = os.fstat(parent)
        if path.name == "AGENTS.md" and not remove:
            if issue := _related(path.parent, "AGENTS.override.md"):
                return issue
        target = path
        if os.path.lexists(path):
            if path.is_symlink():
                plan.manual = "a symbolic link"
                try:
                    target = path.resolve(strict=True)
                except OSError:
                    return Plan("link")
                if target.name not in NAMES:
                    return Plan("link")
            info = target.lstat()
            if (
                info.st_nlink > 1
                or info.st_uid != os.geteuid()
                or not stat.S_ISREG(info.st_mode)
            ):
                return Plan(
                    "link"
                    if plan.manual or stat.S_ISREG(info.st_mode) and info.st_nlink > 1
                    else "unsafe"
                )
            plan.info, plan.before = _read(target)
            if info.st_mode & 0o7200 != 0o200:
                plan.manual = "read-only or special permissions"
            if hasattr(os, "listxattr") and any(
                not name.startswith("security.")
                for name in os.listxattr(target, follow_symlinks=False)
            ):
                plan.manual = "extended file attributes"
        if not parent_info.st_mode & stat.S_IWUSR:
            plan.manual = "a read-only folder"
        if any(
            os.path.lexists(p / marker)
            for p in path.parents
            for marker in (".git", ".hg", ".svn")
        ):
            plan.manual = "a folder under version control"
        _splice(plan, team, remove)
        if not remove and plan.after is not None:
            data = plan.after
            if path.name == "GEMINI.md":
                for other in ("AGENTS.md", "config/AGENTS.md", "config/GEMINI.md"):
                    if issue := _related(path.parent, other):
                        return issue
                plan.detail = ANTIGRAVITY_NOTE
            if (
                path.name == "CLAUDE.md"
                and b"@" in data
                and _duplicate(path, data, destinations)
                or path.name == "GEMINI.md"
                and b"@[" in data
            ):
                plan.state = "include"
            limit = LIMITS.get(path.name)
            if limit and plan.size > limit:
                plan.state = "large"
                plan.detail = f"The proposed file is {plan.size} bytes. The limit is {limit} bytes."
            elif path.name == "CLAUDE.md" and (
                len(data.splitlines()) >= 200 or len(data.decode()) >= 40_000
            ):
                plan.detail = "Consider shortening the file. Claude recommends fewer than 200 lines."
            elif path.name == "AGENTS.md" and plan.size >= 32768:
                plan.detail = "Large global file. The 32 KiB default applies only to project instructions."
    except FileNotFoundError:
        return Plan("link" if plan.manual else "absent")
    except ValueError:
        return Plan("encoding")
    except OSError, HarnessError:
        return Plan("link" if plan.manual == "a symbolic link" else "unreadable")
    return plan
