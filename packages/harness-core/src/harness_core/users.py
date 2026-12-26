"""Who uses what was changed: every place that calls or names it, for whoever reads a repair.

Two language servers find the uses: ty for Python and TypeScript 7 for the screens. They follow each import and know what an object is,
which no search for a name can. Ours is only what they don't have: which names the difference has changed, the two commits as files
for them, and an answer by places. What else was tried, and why it became these two, stands in docs/reach.md.

Everything is read from commits and written into a folder that goes away afterwards. Nothing of the project is run. What nobody
could look for is always said, so that an empty list means that nobody uses it."""

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, Self, cast
from urllib.parse import unquote, urlsplit

import ty

from harness_core import reach, routes, seams
from harness_core.errors import HarnessError

SHOWN: Final = 20
"""So many certain users of one changed place are shown."""
UNSURE: Final = 5
"""And so many of those of which ty doesn't know what they mean."""
UNSEEN: Final = (
    "what is called by a name that is put together only while the program runs, or that stands in a text, SQL, settings, templates or "
    "another repository",
    "a screen that puts an address together from parts: `git grep` finds only one that is written in one piece",
    "who gets it handed on: whoever stores it in a list or gives it to a function calls it under another name",
    "what pytest hands to a test by the name of a parameter",
)

CHANGED: Final = "changed"
NEW: Final = "new"
GONE: Final = "gone"
TOP: Final = "at the top of the file"
PASSES: Final = "only passes it on, or takes it and doesn't use it"
NO_TYPESCRIPT: Final = (
    "There is no TypeScript 7 on this machine, so nobody looked for the users of what was changed in TypeScript and JavaScript. "
    "This gets it: npm install -g typescript@7"
)
TOO_MANY: Final = 200
"""A name that stands at more places behind a dot is not asked at each of them."""
_LIMIT: Final = 120
"""Seconds for all questions to one server. It took 26 at most."""

HINTS: Final = {
    "users_no_answer": "{server} gave no answer, so nobody knows who uses what was changed. Try it once more. If it stays so, tell whoever "
    "leads the harness, and look with `git grep -nw NAME` until then.",
}


class User(NamedTuple):
    path: str
    name: str
    """The place, or `TOP`."""
    lines: tuple[int, ...]
    sure: bool
    how: str
    """What else is to be said."""
    changed: bool
    """It was changed in the same work, so whoever reads that sees it anyway."""
    addresses: tuple[str, ...]


class Part(NamedTuple):
    """Something that was changed, with its users. Those that were not changed themselves come first. Of what is gone these are the
    ones that still name it."""

    path: str
    name: str
    line: int
    state: str
    addresses: tuple[str, ...]
    users: list[User]
    unasked: int
    """So many places have the name behind a dot, too many to ask at each what it means there."""
    looked: bool
    """Without it nobody looked for users."""


class Users(NamedTuple):
    base: str
    tip: str
    commits: int
    files: int
    parts: list[Part]
    no_longer: list[str]
    """Addresses of the server that were there before."""
    grep: str
    """Finds who asks the changed addresses, in the repository of the screens."""
    not_looked: str
    """Why nobody looked for the users of some."""


class _Target(NamedTuple):
    path: str
    top: str
    of: str
    """A method or a value in a class. Empty for what stands at the top of a file."""


type _Spot = tuple[str, int, int]
"""A file, a line from 1, and a sign in it from 0."""

_IS_CLASS: Final = re.compile(
    r"^(?:export +)?(?:default +)?(?:declare +)?(?:abstract +)?(?:class|interface|type|enum|const enum)\b"
)
_FIELD: Final = re.compile(r"(\s+)(?:readonly +)?([A-Za-z_$][\w$]*)\??\s*(?::|=(?!=))")
_ROUTER: Final = re.compile(
    r"\b(?:include_router|APIRouter|FastAPI|BaseSettings)\b|@\w+\.(?:get|post|put|patch|delete|api_route|websocket)\("
    r"|\.(?:get|post|put|patch|delete|use|route)\(|\b(?:GET|POST|PUT|PATCH|DELETE)\b"
)


def _is_python(path: str) -> bool:
    return path.lower().endswith((".py", ".pyi"))


def _word(name: str) -> str:
    return rf"(?<![\w$]){re.escape(name)}(?![\w$])"


# The language servers


class _Server:
    """A language server for the files of a folder. It reads them and runs nothing of them."""

    def __init__(self, name: str, command: Sequence[str], root: Path) -> None:
        self.name, self.root, self.last = name, root, 0
        self.opened: set[str] = set()
        env = {key: value for key, value in os.environ.items() if key not in ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH")}  # fmt: skip
        try:
            self.process = subprocess.Popen(command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)  # fmt: skip
        except OSError:
            raise self._silent() from None
        # It can say much while it is told much, so neither of the two waits for the other.
        self.out = queue.SimpleQueue[bytes | None]()
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.clock = threading.Timer(_LIMIT, self.process.kill)
        self.writer.start()
        self.clock.start()

    def __enter__(self) -> Self:
        here = self.root.as_uri()
        self.ask(
            [
                (
                    "initialize",
                    {
                        "processId": os.getpid(),
                        "rootUri": here,
                        "workspaceFolders": [{"uri": here, "name": "repository"}],
                        "capabilities": {
                            "workspace": {
                                "configuration": True,
                                "workspaceFolders": True,
                            }
                        },  # fmt: skip
                    },
                )
            ]
        )
        self._send({"method": "initialized", "params": {}})
        return self

    def __exit__(self, *_: object) -> None:
        self.clock.cancel()
        self.out.put(None)
        self.process.kill()
        self.writer.join()
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe:
                try:
                    pipe.close()
                except OSError:
                    # What it was still to be told doesn't matter any more.
                    continue
        self.process.wait()

    def _silent(self) -> HarnessError:
        return HarnessError("users_no_answer", detail={"server": self.name})

    def _write(self) -> None:
        while (said := self.out.get()) is not None and self.process.stdin:
            try:
                self.process.stdin.write(said)
                # harness: allow-loop-io a pipe to one server, which has to read each message before it can answer
                self.process.stdin.flush()
            except OSError, ValueError:
                # It has ended. Whoever waits for its answer sees that.
                return

    def _send(self, said: Mapping[str, Any]) -> None:
        text = json.dumps({"jsonrpc": "2.0", **said}).encode()
        self.out.put(b"Content-Length: %d\r\n\r\n" % len(text) + text)

    def _next(self) -> dict[str, Any]:
        pipe, size = self.process.stdout, 0
        while pipe and (line := pipe.readline()).strip():
            if line.lower().startswith(b"content-length:"):
                size = int(line.partition(b":")[2])
        text = pipe.read(size) if pipe and size else b""
        if not size or len(text) < size:
            raise self._silent()
        return json.loads(text)

    def ask(self, questions: Sequence[tuple[str, Mapping[str, Any]]]) -> list[Any]:
        """The answers, in the order of the questions."""
        first = self.last + 1
        for method, params in questions:
            self.last += 1
            self._send({"id": self.last, "method": method, "params": params})
        found: dict[int, Any] = {}
        while len(found) < len(questions):
            said = self._next()
            if "method" not in said:
                if "error" in said:
                    raise self._silent()
                found[said["id"]] = said.get("result")
            elif "id" in said:
                # It asks for its settings, for example. Those that are given stand in the folder.
                items = cast(Mapping[str, Any], said.get("params") or {}).get("items")
                none = None if items is None else [None] * len(items)
                self._send({"id": said["id"], "result": none})
        return [found[n] for n in range(first, self.last + 1)]

    def _open(self, path: str, text: str) -> None:
        if path not in self.opened:
            self.opened.add(path)
            kind = "python" if _is_python(path) else {"tsx": "typescriptreact", "jsx": "javascriptreact"}.get(path.rpartition(".")[2], "typescript")  # fmt: skip
            uri = (self.root / path).as_uri()
            item = {"uri": uri, "languageId": kind, "version": 1, "text": text}
            self._send({"method": "textDocument/didOpen", "params": {"textDocument": item}})  # fmt: skip

    def _spots(self, what: str, spots: Sequence[_Spot], texts: Mapping[str, str], more: Mapping[str, Any]) -> list[list[tuple[str, int]]]:  # fmt: skip
        for path, _, _ in spots:
            self._open(path, texts[path])
        asked = [(f"textDocument/{what}", {"textDocument": {"uri": (self.root / path).as_uri()}, "position": {"line": line - 1, "character": at}, **more}) for path, line, at in spots]  # fmt: skip
        found: list[list[tuple[str, int]]] = []
        for row in self.ask(asked):
            # One place comes alone or in a list, and none as nothing.
            rows = cast(list[Any], row if isinstance(row, list) else [row] if row else [])  # fmt: skip
            places = map(self._place, cast(list[dict[str, Any]], rows))
            found.append([one for one in places if one[0]])
        return found

    def _place(self, said: Mapping[str, Any]) -> tuple[str, int]:
        uri: str = said.get("uri") or said["targetUri"]
        path = Path(unquote(urlsplit(uri).path))
        start = (said.get("range") or said["targetSelectionRange"])["start"]
        # What lies elsewhere belongs to Python or to a library.
        inside = path.is_relative_to(self.root)
        return path.relative_to(self.root).as_posix() if inside else "", start["line"] + 1  # fmt: skip

    def users(self, spots: Sequence[_Spot], texts: Mapping[str, str]) -> list[list[tuple[str, int]]]:  # fmt: skip
        """The file and the line of each use of what stands at each of these spots."""
        return self._spots("references", spots, texts, {"context": {"includeDeclaration": False}})  # fmt: skip

    def meaning(self, spots: Sequence[_Spot], texts: Mapping[str, str]) -> list[list[tuple[str, int]]]:  # fmt: skip
        """Where that is defined which stands at each of these spots. Nothing if the server doesn't know what it is."""
        return self._spots("definition", spots, texts, {})


def _roots(paths: Iterable[str]) -> list[str]:
    """Where Python begins to look for an import: beside each outermost package. Without it a server finds no use in another package
    of the same repository."""
    packages = {path.removesuffix("/__init__.py") for path in paths if path.endswith("/__init__.py")}  # fmt: skip
    found = {one.rpartition("/")[0] or "." for one in packages}
    return [".", *sorted(found - packages - {"."})]


def _lay_out(folder: Path, texts: Mapping[str, str]) -> None:
    made: set[Path] = set()
    for path, text in texts.items():
        # Git takes no such name in, but somebody can make a tree by hand.
        if path.startswith("/") or {"..", ".git"} & {*path.split("/")}:
            continue
        file = folder / path
        if file.parent not in made:
            made.add(file.parent)
            file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", errors="replace", newline="")
    roots = json.dumps(_roots(texts))
    (folder / "ty.toml").write_text(f"[environment]\nroot = {roots}\n")


def _typescript(repo: Path) -> list[str]:
    """TypeScript from 7 on is a language server itself. The project's own comes first."""
    own = repo / "node_modules/typescript/package.json"
    for command, about in (
        (repo / "node_modules/.bin/tsc", own),
        (shutil.which("tsc"), None),
        (shutil.which("tsgo"), None),
    ):
        try:
            if not command:
                continue
            said = json.loads(own.read_text())["version"] if about else subprocess.run([command, "--version"], capture_output=True, text=True, timeout=20, check=True).stdout  # fmt: skip
        except OSError, ValueError, KeyError, subprocess.SubprocessError:
            continue
        if (number := re.search(r"\d+", said)) and int(number[0]) >= 7:
            return [str(command), "--lsp", "--stdio"]
    return []


# What was changed


def _fields(file: reach.File, name: str) -> dict[str, reach.Lines]:
    """The values that a class names itself, with their lines."""
    found: dict[str, reach.Lines] = {}
    some = [one for place, at in file.places if place.name == name for one in at]
    if not any(_IS_CLASS.match(line) for a, b in some for line in file.lines[a - 1 : b]):  # fmt: skip
        return found
    indent, last = "", ""
    for a, b in some:
        depth = 0
        for n in range(a, b + 1):
            line = file.lines[n - 1]
            named = _FIELD.match(line) if depth < 2 else None
            if named and (not indent or named[1] == indent):
                indent, last = named[1], named[2]
                found[last] = (n, n)
            elif last and line[:1].isspace() and line.strip():
                found[last] = (found[last][0], n)
            depth += sum(map(line.count, "([{")) - sum(map(line.count, ")]}"))
        last = ""
    return found


def _touched(one: reach.Lines, hunks: Iterable[reach.Lines]) -> bool:
    return any(a <= one[1] and one[0] <= b for a, b in hunks)


def _inside(file: reach.File, name: str, sides: reach.Sides) -> tuple[list[str], bool]:
    """Which values of a class were changed, and whether anything else of it was."""
    old, new = _fields(sides.old, name), _fields(sides.new, name)
    after = [b for _, b in sides.hunks if b[1] >= b[0]]
    gone = [a for a, b in sides.hunks if b[1] < b[0]]
    some = {one for one in new if _touched(new[one], after)}
    some |= {one for one in old if _touched(old[one], gone)} | old.keys() - new.keys()
    lines = {n for place, at in file.places if place.name == name for a, b in at for n in range(a, b + 1) if file.lines[n - 1].strip()}  # fmt: skip
    values = {n for a, b in new.values() for n in range(a, b + 1)}
    rest = any(_touched((n, n), after) for n in lines - values)
    ordered = [*new, *(one for one in old if one not in new)]
    return [one for one in ordered if one in some], rest or not some or bool(old.keys() ^ new.keys())  # fmt: skip


def _changed(work: reach.Changed) -> dict[_Target, tuple[str, int, str]]:
    """What to look for, each with its name for people, the line where it begins and what became of it. The line of something that
    is gone is one of the file as it was."""
    found: dict[_Target, tuple[str, int, str]] = {}

    def add(path: str, name: str, line: int, state: str) -> None:
        top, _, of = name.partition(".")
        # Whoever makes an object calls `__init__`, and nobody else does by this name.
        one = _Target(path, top, "" if of.startswith("__") else of)
        if one not in found or found[one][0] != top:
            found[one] = name, line, state

    for path, sides in work.files.items():
        now = {place.name: place for place, _ in sides.new.places}
        for place, _ in sides.old.places:
            if place.name not in now:
                add(path, place.name, place.line, GONE)
        for name, place in now.items():
            if (path, name) not in work.places:
                continue
            state = CHANGED if (path, name) in work.before else NEW
            values, rest = _inside(sides.new, name, sides) if state == CHANGED else ([], True)  # fmt: skip
            if rest:
                add(path, name, place.line, state)
            old, new = _fields(sides.old, name), _fields(sides.new, name)
            for one in values:
                state = GONE if one not in new else CHANGED if one in old else NEW
                line = (old if state == GONE else new)[one][0]
                add(path, f"{name}.{one}", line, state)
    return found


def _at(path: str, text: str, line: int, sign: int) -> _Spot:
    """The servers count in halves of UTF-16."""
    return path, line, len(text[:sign].encode("utf-16-le", "replace")) // 2


def _spot(text: str, one: _Target, said: str, line: int) -> _Spot | None:
    """Where it is given its name. Its decorators stand above that, and a class stands above its `__init__`."""
    name = one.of or one.top
    line = 1 if "." in said and not one.of else line
    lines = text.split("\n")[line - 1 :][: None if line == 1 else 100]
    begins = r"^\s*(?:readonly +)?"
    if name == "default":
        begins = r"^export +"
    says = r"\b(?:def|class|function\*?|const|let|var|type|interface|enum|namespace)\s+"
    for asked in (says, begins):
        for n, said in enumerate(lines, line):
            if found := re.search(rf"{asked}{re.escape(name)}(?![\w$])", said):
                return _at(one.path, said, n, found.end() - len(name))
    return None


# Who uses it


class _File:
    def __init__(self, path: str, text: str) -> None:
        self.path, self.raw = path, text.split("\n")
        self.read = reach.read(path, text)
        self.names = {place.name for place, _ in self.read.places}
        self.at = sorted(
            (a, b, place.name) for place, some in self.read.places for a, b in some
        )

    def place(self, line: int) -> str:
        n = bisect_right(self.at, line, key=lambda one: one[0]) - 1
        return self.at[n][2] if n >= 0 and line <= self.at[n][1] else ""

    def imports(self, line: int) -> bool:
        """Whether this line is part of an import at the top of the file."""
        while line > 1 and self.read.lines[line - 1][:1] in ("", " ", "\t", ")", "}"):
            line -= 1
        said = self.read.lines[line - 1]
        return said.startswith(("from ", "import ", "import{")) or bool(
            re.match(r"export\b.*\bfrom\b|export *[{*]", said)
        )

    def takes(self, line: int) -> bool:
        """Whether this line belongs to an import, also to one inside a function."""
        if not self.place(line) and self.imports(line):
            return True
        while line > 1 and re.fullmatch(r"[\s\w$,)}]*", self.read.lines[line - 1]):
            line -= 1
        return bool(re.match(r"\s*(?:from|import)\b", self.read.lines[line - 1]))

    def spots(self, name: str, lines: Iterable[int], before: str = "") -> list[_Spot]:
        """Where the program itself says this name, and no remark or sentence."""
        asked, said = re.compile(before + _word(name)), re.compile(before + rf"(?<!\x01){_word(name)}")  # fmt: skip
        found: list[_Spot] = []
        for n in lines:
            count = len(said.findall(self.read.lines[n - 1]))
            raw = self.raw[n - 1]
            hits = [*asked.finditer(raw)][:count]
            # What a text asks the program for: `f"{total(bill)}"`.
            hits = hits or [one for one in asked.finditer(raw) if re.search(r"\{[^{}]*$", raw[: one.start()]) and '"' in self.read.lines[n - 1]]  # fmt: skip
            found += [_at(self.path, raw, n, one.end() - len(name)) for one in hits]
        return found


class _Files(dict[str, _File]):
    """Each file is read once, and only if somebody asks for it."""

    def __init__(self, texts: Mapping[str, str]) -> None:
        self.texts = texts

    def __missing__(self, path: str) -> _File:
        self[path] = _File(path, self.texts[path])
        return self[path]


class _Uses(NamedTuple):
    sure: dict[_Target, set[tuple[str, int]]]
    unsure: dict[_Target, set[tuple[str, int]]]
    unasked: dict[_Target, int]


_FROM: Final = re.compile(
    r"^[ \t]*from[ \t]+[\w.]+[ \t]+import[ \t]+(\([^)]*\)|[^\n]+)", re.M
)
_TAKEN: Final = re.compile(r"#[^\n]*|(\w+)(?:[ \t]+as[ \t]+(\w+))?")


def _spelled(path: str, text: str, begin: int, end: int) -> _Spot:
    line = text.rfind("\n", 0, begin) + 1
    return _at(path, text[line:end], text.count("\n", 0, begin) + 1, begin - line)


def _imported(server: _Server, spots: Mapping[_Target, _Spot], texts: Mapping[str, str]) -> dict[_Target, set[tuple[str, int]]]:  # fmt: skip
    """What ty doesn't say when it is asked for users: who imports a name, and who uses it under another one that the import gave it,
    as in `from a import total as _total`."""
    items = defaultdict[str, list[tuple[str, int, int, str, int]]](list)
    for path, text in texts.items():
        for some in _FROM.finditer(text):
            for one in _TAKEN.finditer(text, *some.span(1)):
                if one[1]:
                    items[one[1]].append((path, *one.span(1), one[2] or "", one.start(2)))  # fmt: skip
    found = {one: set[tuple[str, int]]() for one in spots}
    todo: list[tuple[_Target, str]] = [(one, one.top) for one in spots if not one.of]
    done = {*todo}
    while todo:
        asked = [(one, *row) for one, name in todo for row in items[name]]
        here = [_spelled(path, texts[path], a, b) for _one, path, a, b, _new, _c in asked]  # fmt: skip
        means = server.meaning(here, texts)
        right = [(*row, spot) for row, spot, some in zip(asked, here, means, strict=True) if spots[row[0]][:2] in some]  # fmt: skip
        for one, *_, spot in right:
            found[one].add(spot[:2])
        named = [(one, new, _spelled(path, texts[path], c, c + len(new))) for one, path, _a, _b, new, c, _spot in right if new]  # fmt: skip
        used = server.users([spot for _one, _new, spot in named], texts)
        for (one, _new, _spot), some in zip(named, used, strict=True):
            found[one].update(some)
        more = dict.fromkeys((one, new) for one, new, _spot in named)
        todo = [row for row in more if row not in done]
        done |= {*todo}
    return found


def _nobody_knows(server: _Server, files: _Files, spots: Sequence[_Spot]) -> list[bool]:
    """Whether the server has no meaning for what stands there. A name can lead to its own import, and then that one is asked. If
    it leads to itself, there is nothing behind it."""

    def rest(spot: _Spot, some: Iterable[tuple[str, int]]) -> list[tuple[str, int]]:
        return [one for one in some if one[0] != spot[0] or not files[spot[0]].takes(one[1])]  # fmt: skip

    found = server.meaning(spots, files.texts)
    again: dict[int, _Spot] = {}
    for n, (spot, some) in enumerate(zip(spots, found, strict=True)):
        if some and not rest(spot, some) and some[0] != spot[:2]:
            file = files[spot[0]]
            raw = file.raw[spot[1] - 1].encode("utf-16-le")[2 * spot[2] :]
            word = re.match(r"[\w$]+", raw.decode("utf-16-le", "replace"))
            again |= {n: one for one in file.spots(word[0], [some[0][1]])[:1]} if word else {}  # fmt: skip
    more = dict(zip(again, server.meaning([*again.values()], files.texts), strict=True))
    return [not rest(spot, more.get(n, some)) for n, (spot, some) in enumerate(zip(spots, found, strict=True))]  # fmt: skip


def _still(server: _Server, files: _Files, was: Mapping[_Target, set[tuple[str, int]]], old: _Files, uses: _Uses) -> None:  # fmt: skip
    """Of those that used something before it went, the ones that name it still and get nothing by it."""
    asked: list[tuple[_Target, _Spot]] = []
    for one, some in was.items():
        places = {(path, old[path].place(line), old[path].imports(line)) for path, line in some if path in files.texts}  # fmt: skip
        for path, place, imports in sorted(places):
            file = files[path]
            lines = (
                [n for a, b, name in file.at if name == place for n in range(a, b + 1)]
                if place
                else [
                    n
                    for n in range(1, len(file.raw) + 1)
                    if not file.place(n) and file.imports(n) == imports
                ]  # fmt: skip
            )
            asked += [(one, spot) for spot in file.spots(one.of or one.top, lines)]
    nobody = _nobody_knows(server, files, [spot for _, spot in asked])
    for (one, spot), gone in zip(asked, nobody, strict=True):
        if gone:
            uses.sure[one].add(spot[:2])


def _unknown(server: _Server, files: _Files, targets: Iterable[_Target], uses: _Uses) -> None:  # fmt: skip
    """Of a method or a value in a class: where its name stands behind something of which the server doesn't know what it is."""
    names = {one.of: [some for some in uses.sure if some.of == one.of] for one in targets if one.of}  # fmt: skip
    if not names:
        return
    behind = re.compile(rf"\.({'|'.join(map(re.escape, sorted(names)))})(?![\w$])")
    where = defaultdict[str, dict[str, set[int]]](lambda: defaultdict(set))
    for path, text in files.texts.items():
        for hit in behind.finditer(text) if seams.counts(path) else ():
            where[hit[1]][path].add(text.count("\n", 0, hit.start()) + 1)
    for name, some in names.items():
        known = {spot for one in uses.sure if one.of == name for spot in uses.sure[one]}
        left = {path: sorted(n for n in lines if (path, n) not in known) for path, lines in where[name].items()}  # fmt: skip
        count = sum(map(len, left.values()))
        if count > TOO_MANY:
            uses.unasked.update(dict.fromkeys(some, count))
            continue
        spots = [spot for path, lines in left.items() for spot in files[path].spots(name, lines, r"\.")]  # fmt: skip
        for spot, nobody in zip(spots, _nobody_knows(server, files, spots), strict=True):  # fmt: skip
            if nobody:
                for one in some:
                    uses.unsure[one].add(spot[:2])


def _find(name: str, command: Sequence[str], targets: Mapping[_Target, tuple[str, int, str]], texts: Mapping[str, str], old: Mapping[str, str], uses: _Uses) -> None:  # fmt: skip
    """Asks one server for the users of all that was changed in its language."""
    files, before = _Files(texts), _Files(old)
    was: dict[_Target, set[tuple[str, int]]] = {}
    spots = [
        {
            one: spot
            for one, (said, line, state) in targets.items()
            if (state == GONE) == gone
            and (spot := _spot(some[one.path], one, said, line))
        }  # fmt: skip
        for gone, some in ((False, texts), (True, old))
    ]
    with tempfile.TemporaryDirectory(prefix="harness-users-") as made:
        folder = Path(made).resolve()
        if spots[1]:
            _lay_out(folder / "before", old)
            with _Server(name, command, folder / "before") as server:
                was = _asked(server, spots[1], old)
        _lay_out(folder / "after", texts)
        with _Server(name, command, folder / "after") as server:
            uses.sure.update(_asked(server, spots[0], texts))
            uses.sure.update({one: set() for one in was})
            _still(server, files, was, before, uses)
            _unknown(server, files, uses.sure, uses)


def _asked(server: _Server, spots: Mapping[_Target, _Spot], texts: Mapping[str, str]) -> dict[_Target, set[tuple[str, int]]]:  # fmt: skip
    found = server.users([*spots.values()], texts)
    more = _imported(server, spots, texts)
    return {one: {*some, *more[one]} for one, some in zip(spots, found, strict=True)}


# The addresses of the server


def _said(row: Mapping[str, Any]) -> str:
    known = "" if row.get("mounted", True) else " (what stands before it isn't known)"
    return f"{row['method']} {row['path']}{known}"


def _addresses(repo: Path, texts: Mapping[str, str]) -> list[dict[str, Any]]:
    """Each address with its file and line."""
    code = {path: text for path, text in texts.items() if reach.is_code(path)}
    some = (
        {path: text for path, text in code.items() if _is_python(path)},
        {path: text for path, text in code.items() if not _is_python(path)},
    )
    found = routes.scan_routes(repo, repo_rel=repo.name, preloaded_sources={repo.name: some})  # fmt: skip
    return cast(list[dict[str, Any]], found["routes"])


_SIGNS: Final = re.compile(r"([.\[\]()*+?{}|^$\\])")
_VARIABLE: Final = re.compile(r"\{.*\}|\[.*\]|:.*")


def _pattern(path: str) -> str:
    """For `git grep -E`: the address without what the screens mostly add in one place, and with anything where a value stands."""
    parts = [one for one in path.split("/") if one]
    while len(parts) > 1 and re.fullmatch(r"api|v\d+", parts[0]):
        parts = parts[1:]
    said = "/".join(
        ("[^/]+" if n < len(parts) - 1 else "")
        if _VARIABLE.fullmatch(one)
        else _SIGNS.sub(r"\\\1", one)
        for n, one in enumerate(parts)
    )
    before = "(^|[^[:alnum:]_-])" if len(parts) > 1 else "/"
    # Not `/bills.service` either, which is a file.
    ends = "[^[:alnum:]_./-]" if said.endswith("/") else "([^[:alnum:]_./-]|$)"
    return before + said + ends


def grep(addresses: Iterable[str]) -> str:
    """One command for all of them."""
    paths = dict.fromkeys(one.split(" ")[1] for one in addresses)
    if not paths:
        return ""
    asked = " ".join(f"-e '{_pattern(one)}'" for one in paths)
    return f"git grep -nE {asked} -- '*.ts' '*.tsx' '*.js' '*.jsx' '*.vue' '*.svelte'"


def look(repo: Path, base: str, tip: str) -> Users:
    """Everything that uses what was changed between two commits."""
    base, tip, commits = reach.between(repo, base, tip)
    work = reach.changed(repo, base, tip, seams.counts)
    changed = _changed(work)
    texts = dict(reach.texts(repo, reach.programs(repo, tip, _wanted)))
    routed = any(_ROUTER.search("\n".join((*one.old.lines, *one.new.lines))) for one in work.files.values())  # fmt: skip
    gone = any(state == GONE for _, _, state in changed.values())
    old = dict(reach.texts(repo, reach.programs(repo, base, _wanted))) if routed or gone else {}  # fmt: skip
    uses = _Uses({}, defaultdict(set), {})
    not_looked = ""
    for python in (True, False):
        some = {one: said for one, said in changed.items() if _is_python(one.path) == python}  # fmt: skip
        command = [ty.find_ty_bin(), "server"] if python else _typescript(repo) if some else []  # fmt: skip
        if some and not command:
            not_looked = NO_TYPESCRIPT
        elif some:
            # A server knows only its own language, and must not be asked about another.
            here, was = ({path: text for path, text in all_files.items() if _is_python(path) == python} for all_files in (texts, old))  # fmt: skip
            _find("ty" if python else "TypeScript", command, some, here, was, uses)
    files = _Files(texts)
    asked_now = _addresses(repo, texts)
    where = defaultdict[reach.Key, list[str]](list)
    named = {path for some in (*uses.sure.values(), *uses.unsure.values()) for path, _ in some}  # fmt: skip
    for row in asked_now:
        if row["file"] in named or row["file"] in work.files:
            place = files[row["file"]].place(row["line"])
            where[row["file"], place].append(_said(row))
    now = {_said(row) for row in asked_now}
    before = map(_said, _addresses(repo, old)) if routed else ()
    no_longer = [*dict.fromkeys(one for one in before if one not in now)]
    parts = [
        Part(
            *(one.path, name, 0 if state == GONE else line, state),
            tuple(where.get((one.path, name), ())),
            _users(one, state == GONE, files, uses, work, where),
            uses.unasked.get(one, 0),
            one in uses.sure,
        )
        for one, (name, line, state) in changed.items()
    ]
    # What is still named and no longer there is broken now.
    parts.sort(key=lambda one: not (one.state == GONE and any(some.sure for some in one.users)))  # fmt: skip
    asked = [one for part in parts for one in part.addresses]
    count = sum(map(seams.counts, texts))
    return Users(base, tip, commits, count, parts, no_longer, grep([*asked, *no_longer]), not_looked)  # fmt: skip


def _wanted(path: str) -> bool:
    """Programs, and what TypeScript has to know of a project."""
    name = path.rpartition("/")[2]
    return seams.counts(path) or name == "package.json" or bool(re.fullmatch(r"[tj]sconfig[\w.-]*\.json", name))  # fmt: skip


def _users(one: _Target, gone: bool, files: _Files, uses: _Uses, work: reach.Changed, where: Mapping[reach.Key, Sequence[str]]) -> list[User]:  # fmt: skip
    found: dict[tuple[str, str], tuple[bool, set[int]]] = {}
    own = f"{one.top}.{one.of}".strip(".")
    for sure, some in ((True, uses.sure.get(one, set())), (False, uses.unsure.get(one, set()))):  # fmt: skip
        for path, line in some:
            place = files[path].place(line)
            # What stands in the changed place itself is no user of it.
            if (path, place) != (one.path, own):
                found.setdefault((path, place), (sure, set()))[1].add(line)
    users: list[User] = []
    for (path, place), (sure, lines) in found.items():
        # An import at the top is no use if the file has one.
        real = {n for n in lines if place or not files[path].imports(n)}
        if not real and any(some == path and other for some, other in found):
            continue
        how = "" if real or gone else PASSES
        shown = tuple(sorted(real or lines))
        said = (path, place) in work.places, tuple(where.get((path, place), ()))
        users.append(User(path, place or TOP, shown, sure, how, *said))
    users.sort(key=lambda user: (not user.sure, user.changed, not reach.is_code(user.path), user.path, user.lines))  # fmt: skip
    return users
