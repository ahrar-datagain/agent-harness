"""A language server for the files of one folder: what they define and where, who uses it, and what a name means there.

It speaks the protocol that editors use (https://microsoft.github.io/language-server-protocol/). The server reads the files and runs
nothing of them. All questions of one kind go to it at once, and it ends with the `with` around it."""

import json
import os
import queue
import re
import subprocess
import threading
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, Self, cast
from urllib.parse import unquote, urlsplit

from harness_core import reach
from harness_core.errors import HarnessError

_LIMIT: Final = 120
"""Seconds for all questions to one server. It took 26 at most."""

HINTS: Final = {
    "language_server_silent": "{server} gave no answer, so nobody knows who uses what was changed. Try it once more. If it stays so, tell whoever "
    "leads the harness, and look with `git grep -nw NAME` until then.",
}


type Where = tuple[str, int]
"""A file and a line, from 1."""


class Spot(NamedTuple):
    path: str
    line: int
    at: int
    """The servers count from 0, in halves of UTF-16."""
    name: str


class Symbol(NamedTuple):
    """What a file defines: a function, a value, a class, and what a class has itself."""

    name: str
    lines: reach.Lines
    """With its decorators."""
    spot: Spot
    value: bool


def is_python(path: str) -> bool:
    return path.lower().endswith((".py", ".pyi"))


# Module, namespace, class, enum, interface, struct: what they hold can be named from outside.
_HOLDS: Final = frozenset((2, 3, 5, 10, 11, 23))
# With methods and functions these are no values.
_DOES: Final = _HOLDS | {6, 9, 12}
_KINDS: Final = {"py": "python", "pyi": "python", "ts": "typescript", "mts": "typescript", "cts": "typescript", "tsx": "typescriptreact", "jsx": "javascriptreact"}  # fmt: skip


def _symbols(path: str, rows: Iterable[Mapping[str, Any]], holder: str = "") -> list[Symbol]:  # fmt: skip
    """What a function has inside is its own, and what has no name can't be named."""
    found: list[Symbol] = []
    for row in rows:
        if re.fullmatch(r"[\w$]+", row["name"]):
            begins, whole = row["selectionRange"]["start"], row["range"]
            spot = Spot(path, begins["line"] + 1, begins["character"], row["name"])
            lines = whole["start"]["line"] + 1, whole["end"]["line"] + 1
            found.append(Symbol(holder + row["name"], lines, spot, row["kind"] not in _DOES))  # fmt: skip
            if row["kind"] in _HOLDS:
                found += _symbols(path, row.get("children") or (), f"{holder}{row['name']}.")  # fmt: skip
    return found


class Server:
    """A language server for the files of a folder. It reads them and runs nothing of them."""

    def __init__(self, name: str, command: Sequence[str], root: Path) -> None:
        """It can say much while it is told much, so a thread of its own tells it, and neither of the two waits for the
        other."""
        self.name, self.root, self.last = name, root, 0
        self.opened: set[str] = set()
        env = {key: value for key, value in os.environ.items() if key not in ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH")}  # fmt: skip
        try:
            self.process = subprocess.Popen(command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)  # fmt: skip
        except OSError:
            raise self._silent() from None
        self.out = queue.SimpleQueue[bytes | None]()
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.clock = threading.Timer(_LIMIT, self.process.kill)
        self.clock.daemon = True

    def __enter__(self) -> Self:
        """With `diagnostic` it checks an open file only if somebody asks, and nobody does. If it doesn't even begin, it is
        ended here, because nobody else does it."""
        here = self.root.as_uri()
        can = {"workspace": {"configuration": True, "workspaceFolders": True}, "textDocument": {"documentSymbol": {"hierarchicalDocumentSymbolSupport": True}, "diagnostic": {}}}  # fmt: skip
        begins = {"processId": os.getpid(), "rootUri": here, "workspaceFolders": [{"uri": here, "name": "repository"}], "capabilities": can}  # fmt: skip
        try:
            self.writer.start()
            self.clock.start()
            self.ask([("initialize", begins)])
        except BaseException:
            self.__exit__()
            raise
        self._send({"method": "initialized", "params": {}})
        return self

    def __exit__(self, *_: object) -> None:
        """What it was still to be told doesn't matter any more."""
        self.clock.cancel()
        self.out.put(None)
        self.process.kill()
        if self.writer.is_alive():
            self.writer.join()
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe:
                try:
                    pipe.close()
                except OSError:
                    continue
        self.process.wait()

    def _silent(self) -> HarnessError:
        return HarnessError("language_server_silent", detail={"server": self.name})

    def _write(self) -> None:
        """If it has ended, whoever waits for its answer sees that."""
        while (said := self.out.get()) is not None and self.process.stdin:
            try:
                self.process.stdin.write(said)
                # harness: allow-loop-io a pipe to one server, which has to read each message before it can answer
                self.process.stdin.flush()
            except OSError, ValueError:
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
        """The answers, in the order of the questions. Meanwhile it can ask as well, for its settings for example. Those that
        are given stand in the folder, so it gets none."""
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
                items = cast(Mapping[str, Any], said.get("params") or {}).get("items")
                none = None if items is None else [None] * len(items)
                self._send({"id": said["id"], "result": none})
        return [found[n] for n in range(first, self.last + 1)]

    def _open(self, path: str, text: str) -> dict[str, str]:
        uri = (self.root / path).as_uri()
        if path not in self.opened:
            self.opened.add(path)
            kind = _KINDS.get(path.lower().rpartition(".")[2], "javascript")
            item = {"uri": uri, "languageId": kind, "version": 1, "text": text}
            self._send({"method": "textDocument/didOpen", "params": {"textDocument": item}})  # fmt: skip
        return {"uri": uri}

    def outline(self, under: str, texts: Mapping[str, str]) -> dict[str, list[Symbol]]:
        """What each of these files defines. They need not lie in the folder."""
        asked = [("textDocument/documentSymbol", {"textDocument": self._open(f"{under}/{path}", text)}) for path, text in texts.items()]  # fmt: skip
        return {path: _symbols(path, rows or ()) for path, rows in zip(texts, self.ask(asked), strict=True)}  # fmt: skip

    def _at(self, what: str, spots: Sequence[Spot], texts: Mapping[str, str], **more: Any) -> list[list[Where]]:  # fmt: skip
        """One place comes alone or in a list, and none as nothing."""
        asked = [(f"textDocument/{what}", {"textDocument": self._open(one.path, texts[one.path]), "position": {"line": one.line - 1, "character": one.at}, **more}) for one in spots]  # fmt: skip
        found: list[list[Where]] = []
        for row in self.ask(asked):
            rows = cast(list[Any], row if isinstance(row, list) else [row] if row else [])  # fmt: skip
            places = map(self._place, cast(list[dict[str, Any]], rows))
            found.append([one for one in places if one[0]])
        return found

    def _place(self, said: Mapping[str, Any]) -> Where:
        """Without a path it lies elsewhere, and belongs to Python or to a library."""
        uri: str = said.get("uri") or said["targetUri"]
        path = Path(unquote(urlsplit(uri).path))
        start = (said.get("range") or said["targetSelectionRange"])["start"]
        inside = path.is_relative_to(self.root)
        return path.relative_to(self.root).as_posix() if inside else "", start["line"] + 1  # fmt: skip

    def users(self, spots: Sequence[Spot], texts: Mapping[str, str]) -> list[list[Where]]:  # fmt: skip
        """Each use of what stands at each of these spots. A server passes over a file that no project takes in, or that lies in
        a folder such as `dist`, unless it is open."""
        asked = re.compile(
            rf"(?<![\w$])(?:{'|'.join(map(re.escape, sorted({one.name for one in spots})))})(?![\w$])"
        )
        for path, text in texts.items() if spots else ():
            if asked.search(text):
                self._open(path, text)
        return self._at("references", spots, texts, context={"includeDeclaration": True})  # fmt: skip

    def meaning(self, spots: Sequence[Spot], texts: Mapping[str, str]) -> list[list[Where]]:  # fmt: skip
        """Where that is defined which stands at each of these spots. Nothing if the server doesn't know what it is."""
        return self._at("definition", spots, texts)


def _roots(paths: Iterable[str]) -> list[str]:
    """Where Python begins to look for an import: beside each outermost package. Without it a server finds no use in another package
    of the same repository."""
    packages = {path.removesuffix("/__init__.py") for path in paths if path.endswith("/__init__.py")}  # fmt: skip
    found = {one.rpartition("/")[0] or "." for one in packages}
    return [".", *sorted(found - packages - {"."})]


def _packages(texts: Mapping[str, str]) -> dict[str, str]:
    """The packages of this repository in TypeScript and JavaScript, with their folders."""
    found: dict[str, str] = {}
    for path, text in texts.items():
        if path.endswith("/package.json"):
            try:
                name = json.loads(text)["name"]
            except ValueError, KeyError, TypeError:
                continue
            if isinstance(name, str) and re.fullmatch(
                r"(?:@[\w-][\w.-]*/)?[\w-][\w.-]*", name
            ):
                found[name] = path.rpartition("/")[0]
    return found


def lay_out(folder: Path, texts: Mapping[str, str]) -> Path:
    """Makes the files, and what a server needs to follow an import from one package of the repository into another. Git takes
    in no name that leads out of the folder, but somebody can make a tree by hand. The links are those that an installation puts
    there: without them nothing leads from one package to the other."""
    made: set[Path] = set()
    for path, text in texts.items():
        if path.startswith("/") or {"..", ".git"} & {*path.split("/")}:
            continue
        file = folder / path
        if file.parent not in made:
            made.add(file.parent)
            file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", errors="replace", newline="")
    for name, where in _packages(texts).items():
        link = folder / "node_modules" / name
        if (folder / where).is_dir() and not link.exists():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(folder / where, target_is_directory=True)
    roots = json.dumps(_roots(texts))
    (folder / "ty.toml").write_text(f"[environment]\nroot = {roots}\n")
    return folder
