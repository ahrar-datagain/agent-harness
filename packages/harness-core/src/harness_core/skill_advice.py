import re
import stat
import time
from collections.abc import Collection, Iterable
from contextlib import suppress
from itertools import chain
from pathlib import Path
from typing import Any, Final, cast

from harness_core import needs, said_once, unsaid
from harness_core.guard import shell
from harness_core.skills import header, tree

type Row = dict[str, Any]

_FILES: Final = {
    "centaur": "centaur/SKILL.md",
    "impeccable": "impeccable/SKILL.md",
    "craft-floor": "impeccable/reference/craft-floor.md",
    "frontend-design": "frontend-design/SKILL.md",
    "interface-design": "interface-design/SKILL.md",
}
_SCREEN: Final = (
    ".tsx",
    ".jsx",
    ".vue",
    ".svelte",
    ".astro",
    ".css",
    ".scss",
    ".sass",
    ".less",
    ".htm",
    ".html",
)
_SKIP: Final = frozenset("node_modules vendor .git .venv .next .nuxt .output .svelte-kit .turbo dist build coverage out target".split())
_APP: Final = frozenset("app apps application dashboard admin settings screens views".split())
_SITE: Final = frozenset("marketing landing landingpage brand campaign campaigns".split())
_COPY: Final = re.compile(r"""(?<=>)[^<>{}\n]+(?=<)|(?<=title=")[^"\n]+|(?<=aria-label=")[^"\n]+|(?<=placeholder=")[^"\n]+""")
_COLOUR: Final = re.compile(r"#[\da-fA-F]{3,8}\b|\b(?:rgb|hsl)a?\([\d.,% /]+\)|(?<=color:)\s*[a-zA-Z]+\b")
_REVIEW: Final = re.compile(
    r"\s*(?:Act as the review sub-agent\b|(?:please )?(?:independently )?review (?:this|my|the|these|[0-9a-f]{7})\b)",
    re.I,
)


def _small(old: str, new: str) -> bool:
    if not old or not new or old == new:
        return False
    if re.fullmatch(r"[\w '.,!?-]+", old) and re.fullmatch(r"[\w '.,!?-]+", new):
        return True
    return _COPY.sub("TEXT", _COLOUR.sub("COLOUR", old)) == _COPY.sub("TEXT", _COLOUR.sub("COLOUR", new))


def _minor(args: Row) -> bool:
    patch = args.get("patch") or args.get("command")
    if isinstance(patch, str):
        lines = patch.splitlines()
        if any(s.startswith(("*** Add File:", "*** Move to:")) for s in lines):
            return False
        return _small(*("\n".join(s[1:] for s in lines if s.startswith(sign)) for sign in "-+"))
    if changes := args.get("edits") or args.get("Edits"):
        return all(_minor(change) for change in changes)
    return _small(args.get("old_string") or args.get("Target") or "", args.get("new_string") or args.get("Replacement") or "")


def _candidates(tool: str, args: Row, writes: list[str]) -> Collection[str]:
    if tool in ("Read", "read_file"):
        path = str(args.get("file_path") or args.get("Path") or "")
        return [name for name, relative in _FILES.items() if path.endswith("/skills/" + relative)]
    if tool not in ("Bash", "exec_command", "run_command"):
        return ()
    command = str(args.get("command") or args.get("cmd") or args.get("CommandLine") or "")
    if any(word in command for word in ("SKILL.md", "craft-floor.md", ">", "tee ", "sed -i")):
        try:
            shell.written_files(command, writes)
        except ValueError, RecursionError:
            writes.clear()
    return _FILES.keys()


def _output(tool: str, result: object) -> str:
    from harness_core import radar

    if isinstance(result, dict):
        row = cast(Row, result)
        if row.get("backgroundTaskId") or row.get("interrupted") or row.get("session_id") or row.get("exit_code", 0) != 0:
            return ""
        if radar.tool_failed({"tool_response": row}):
            return ""
        result = row.get("stdout", row.get("output"))
    elif isinstance(result, list):
        parts: list[str] = []
        for block in cast(list[object], result):
            match block:
                case {"type": "text", "text": str(text)}:
                    parts.append(text)
                case _:
                    continue
        result = "\n".join(parts)
    if not isinstance(result, str) or radar.tool_failed({"tool_response": result}):
        return ""
    if re.match(r"\s*(?:<tool_use_error>|exit code [1-9])", result, re.I):
        return ""
    if tool in ("Read", "read_file"):
        return re.sub(r"(?m)^[ \t]*\d+(?:\t|: )", "", result)
    return result


def _body(text: str) -> str:
    lines = text.split("\n")
    if end := header.closing_marker(lines):
        text = "\n".join(lines[end + 1 :])
    return said_once.foreign(text.strip())


def _first(name: str, text: str) -> tuple[str, str]:
    if name == "centaur":
        first = re.search(r"^1\. .*?^2\. .*?(?=^3\. |^## |\Z)", text, re.M | re.S)
        return (first[0] if first else text).strip()[:1_000], ""
    if name == "interface-design" and (at := text.find("# Intent First\n")) >= 0:
        first, rest = _cut(text[at:], 900)
        return first, text[:at] + rest
    room = {
        "impeccable": 1_900,
        "frontend-design": 500,
        "interface-design": 900,
        "craft-floor": 4_800,
    }[name]
    return _cut(text, room)


def _cut(text: str, room: int) -> tuple[str, str]:
    if len(text) <= room:
        return text, ""
    at = text.rfind("\n", 0, room)
    if at < room // 2:
        at = text.rfind(" ", 0, room)
    if at < 1:
        at = room
    return text[:at].rstrip(), text[at:].lstrip()


type _Guide = tuple[str, str, tuple[str, ...]]
_SETTLED_NS: Final = 20_000_000
_loaded: dict[str, tuple[Path, tuple[int, ...], _Guide]] = {}


def _guide(home: Path, name: str) -> _Guide:
    path = home / ".agents/skills" / _FILES[name]
    info = path.stat()
    stamp = tree.key(info)
    if (saved := _loaded.get(name)) and saved[:2] == (path, stamp):
        return saved[2]
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    settled = time.time_ns() - info.st_ctime_ns > _SETTLED_NS
    body = _body(path.read_text(encoding="utf-8"))
    first, rest = _first(name, body)
    if not first or tree.key(path.stat()) != stamp:
        raise ValueError
    pages: list[str] = []
    while rest:
        page, rest = _cut(rest, 8_000)
        pages.append(page)
    guide = body, first, tuple(pages)
    if settled:
        _loaded[name] = path, stamp, guide
    return guide


def load(home: Path) -> None:
    for name in _FILES:
        with suppress(OSError, ValueError):
            _guide(home, name)


class Request:
    def __init__(self, known: Iterable[str]) -> None:
        self.known = set(known)
        self.read: set[str] = set()
        self.results: dict[str, list[str]] = {}
        self.need: dict[str, bool] = {}

    def review(self) -> None:
        self.need["centaur"] = True

    def prompt(self, data: Row, thread: str) -> None:
        from harness_core import goes_on, readings, where_order

        if data.get("source") == "compact":
            if thread and said_once.SKILL + "centaur" not in self.known and (thread.startswith(readings.OURS) or where_order.reviewing(thread)):
                self.review()
            return
        prompt = where_order.asked(data)
        if not prompt:
            return
        body = where_order.sent(data)
        if thread.startswith(readings.OURS) or readings.marked(body or prompt) or _REVIEW.match(body or prompt):
            self.review()
        elif thread and body and said_once.SKILL + "centaur" not in self.known and (came := where_order.arrived(thread, body)):
            if came.role == "review" or came.role not in ("implementation", "design", "test", "research") and goes_on.reads(came.title):
                self.review()
        if prompt.startswith("/"):
            self.read.add(prompt.split()[0][1:].split(":")[-1])

    def tool(self, tool: str, args: Row, changed: list[str], result: object) -> None:
        if tool == "Skill":
            self.read.add(str(args.get("skill") or "").split(":")[-1])
            return
        writes: list[str] = []
        names = _candidates(tool, args, writes)
        if names and not args.get("run_in_background") and (text := _output(tool, result)):
            for name in names:
                self.results.setdefault(name, []).append(text)
        full: bool | None = None
        for path in chain(changed, writes):
            lower = path.lower()
            parts = lower.split("/")
            if _SKIP.intersection(parts[:-1]):
                continue
            screen = lower.endswith(_SCREEN)
            if screen or needs.HAS["a program"][1].search(lower):
                self.review()
            if not screen:
                continue
            if full is None:
                full = not _minor(args)
            parts[-1] = parts[-1].partition(".")[0]
            app = not _SITE.intersection(parts) and (lower.endswith((".tsx", ".jsx", ".svelte", ".vue")) or _APP.intersection(parts))
            for name in (
                "impeccable",
                "craft-floor",
                "frontend-design",
                "interface-design",
            ):
                if name != "interface-design" or app:
                    self.need[name] = self.need.get(name, False) or full

    def pages(self, home: Path) -> dict[str, str]:
        out = {said_once.SKILL + name: "" for name in self.read if name in _FILES}
        later: dict[str, str] = {}
        for name in dict.fromkeys(chain(self.need, self.results)):
            key = said_once.SKILL + name
            full = self.need.get(name, False)
            seen = self.results.pop(name, ())
            send = name in self.need and key not in self.known
            if key in out or (not seen and (not send or not full and key + ".0" in self.known)):
                continue
            with unsaid.noted("skills") if send else suppress(OSError, ValueError):
                body, first, rest = _guide(home, name)
                if rest and any(body in text for text in seen):
                    out[key] = ""
                    continue
                start = key + ".0" if rest else key
                if any(first in text for text in seen):
                    out[start] = ""
                elif send and start not in self.known:
                    out[start] = f"## {name} (~/.agents/skills/{_FILES[name]})\n{first}"
                if not (send and full or seen):
                    continue
                for index, page in enumerate(rest, 1):
                    part = key + (f".{index}" if index < len(rest) else ".end")
                    if any(page in text for text in seen):
                        later[part] = ""
                    elif send and full and part not in self.known:
                        later[part] = f"## {name} (continued)\n{page}"
        return out | later


def retained(home: Path, summary: str) -> set[str]:
    request = Request(())
    request.results = {name: [summary] for name in _FILES}
    return set(request.pages(home))
