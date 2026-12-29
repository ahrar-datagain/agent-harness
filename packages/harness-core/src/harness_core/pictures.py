import asyncio
import filecmp
import json
import os
import re
import shutil
import tempfile
import time
from collections import defaultdict
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from harness_core import _directories, compact, files, fs, inbox, unsaid
from harness_core.leak.scan import regular_reader

LIFE = 14 * 86400
MEDIA = re.compile(r"\.(?:png|apng|jpe?g|gif|webp|avif|heic|heif|bmp|tiff?|svg|mp4|webm|mov|m4v|avi|mkv)$", re.I)
_LINK = re.compile(r"!?\[[^\]\n]*\]\(<?([^>\n]+?)>?(?:\s+\"[^\"]*\")?\)")
_READ = ("Read", "view_image", "view_file", "client_view_file", "read_file")
type Row = dict[str, Any]


def _paths(data: Row, end: bool) -> set[Path]:
    names: list[str] = []
    if end:
        text = data.get("last_assistant_message") or ""
        if log := data.get("transcriptPath"):
            with suppress(OSError, ValueError):
                for line in reversed(compact.tail(regular_reader(log, os.O_RDONLY))):
                    if b"PLANNER_RESPONSE" in line:
                        entry = json.loads(line)
                        text = entry.get("content") or entry.get("text") or entry.get("response") or ""
                        break
        names = [unquote(name) for name in _LINK.findall(str(text))]
    else:
        for call in data.get("tool_calls", [data.get("toolCall", data)]):
            if (call.get("tool_name") or call.get("name")) in _READ and not call.get("error"):
                args: Row = call.get("tool_input") or call.get("args") or call.get("rawInput") or {}
                names += [args[k] for k in ("file_path", "path", "Path", "AbsolutePath", "absolute_path") if isinstance(args.get(k), str)]
    return {Path(data.get("cwd") or "/") / name for name in names if MEDIA.search(name) and "://" not in name}


def _folder(path: Path) -> list[int]:
    info = path.lstat()
    born = os.statx(path, os.STATX_BTIME).stx_btime_ns if hasattr(os, "statx") else getattr(info, "st_birthtime_ns", 0)
    return [info.st_dev, info.st_ino, born or 0]


def restored(root: Path, path: Path, info: os.stat_result) -> bool:
    try:
        put = json.loads((root / inbox.identity(path)).read_bytes()).get("put")
    except FileNotFoundError:
        return False
    return bool(put and put[:2] == [info.st_size, info.st_mtime_ns] and put[3:] == [info.st_dev, info.st_ino])


class Pictures:
    def __init__(self, state: Path) -> None:
        self.root = state / "pictures"
        self.held: dict[Path, Row] = {}
        self.turns = defaultdict[str, set[Path]](set)
        self.missing: dict[Path, float] = {}
        self.parents: dict[tuple[str, Path], list[int]] = {}
        self.due: dict[str, float] = {}
        self.lock = asyncio.Lock()
        self.made: dict[str, list[int]] = {}
        for note in self.root.glob("?" * 64):
            with unsaid.noted("pictures"):
                row = json.loads(note.read_bytes())
                path = Path(row["path"])
                self.held[path] = row
                if row["who"]:
                    self.turns[row["who"]].add(path)
        with unsaid.noted("pictures"), suppress(FileNotFoundError):
            self.made = json.loads((self.root / "folders").read_bytes())

    async def step(self, who: str, event: str, body: bytes) -> None:
        end = event in ("Stop", "StopFailure", "SessionEnd")
        read = event in ("PostToolUse", "PostToolBatch") and (b'"Read"' in body or b'"view_image"' in body or b'view_file"' in body or b'"read_file"' in body)
        if not end and not read and (who not in self.turns or time.time() < self.due.get(who, 0)):
            return
        async with self.lock:
            with unsaid.noted("pictures"):
                await asyncio.to_thread(self._step, who, end, body if read or end else b"")

    def _step(self, who: str, end: bool, body: bytes) -> None:
        now = time.time()
        names = _paths(json.loads(body), end) if body else set[Path]()
        check = who in self.turns and now >= self.due.get(who, 0)
        if check:
            self.due[who] = now + 120
        for name in names:
            with unsaid.noted("pictures"), suppress(FileNotFoundError):
                path = name.parent.resolve(strict=True) / name.name
                if path.is_relative_to(self.root) or not path.is_file() or path.is_symlink():
                    continue
                note = files.ensure_private_dir(self.root) / inbox.identity(path)
                saved = note.with_suffix(path.suffix)
                put = self.held.get(path, {}).get("put")
                if put and (list(_directories.key(path.lstat())) != put or not filecmp.cmp(path, saved, shallow=False)):
                    put = None
                with open(path, "rb", opener=regular_reader) as source, tempfile.NamedTemporaryFile(dir=self.root, delete_on_close=False) as copy:
                    shutil.copyfileobj(source, copy)
                    copy.close()
                    os.replace(copy.name, saved)
                row = self.held[path] = dict(path=str(path), when=now, who=who, parent=_folder(path.parent), put=put)
                files.atomic_write(note, json.dumps(row).encode(), durable=False)
                self.turns[who].add(path)
                if (who, path.parent) not in self.parents:
                    self.parents[who, path.parent] = [os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)]
        if check or (end and who in self.turns):
            self._check(now, who, end, hour=False)
        if end:
            self.due.pop(who, None)
            self.turns.pop(who, None)

    async def sweep(self, hour: bool) -> None:
        async with self.lock:
            with unsaid.noted("pictures"):
                await asyncio.to_thread(self._check, time.time(), hour=hour)

    def _check(self, now: float, who: str | None = None, end: bool = False, hour: bool = True) -> None:
        before = self.made.copy()
        try:
            for path in list(self.held if who is None else self.turns.get(who, ())):
                with unsaid.noted("pictures"):
                    row = self.held[path]
                    expired = now - row["when"] >= LIFE
                    if end or (expired and hour):
                        owner = row["who"] if who is None else who
                        for fd in self.parents.pop((owner, path.parent), ()):
                            os.close(fd)
                    if end and row["who"] == who:
                        row["who"] = ""
                        files.atomic_write(self.root / inbox.identity(path), json.dumps(row).encode(), durable=False)
                    if expired and hour:
                        self._expire(path, row)
                    elif os.path.lexists(path):
                        self.missing.pop(path, None)
                    elif not expired:
                        with suppress(FileExistsError):
                            self._restore(path, row, now)
            if who is None and hour:
                for name in sorted(self.made, reverse=True):
                    with suppress(OSError):
                        path = Path(name)
                        if path.exists() and path.resolve() == path and _folder(path) == self.made[name]:
                            path.rmdir()
                        del self.made[name]
        finally:
            if self.made != before:
                files.atomic_write(self.root / "folders", json.dumps(self.made).encode())

    def _expire(self, path: Path, row: Row) -> None:
        note = self.root / inbox.identity(path)
        saved = note.with_suffix(path.suffix)
        if row["put"] and path.is_file() and path.parent.resolve() == path.parent:
            with fs.SafeDir.open(path.parent, root=Path("/")) as parent:
                info = os.stat(path.name, dir_fd=parent.fd, follow_symlinks=False)
                if list(_directories.key(info)) == row["put"] and filecmp.cmp(path, saved, shallow=False):
                    parent.remove_file(path.name, info)
        saved.unlink(missing_ok=True)
        note.unlink()
        self.turns.get(row["who"], set()).discard(path)
        self.missing.pop(path, None)
        del self.held[path]

    def _restore(self, path: Path, row: Row, now: float) -> None:
        if who := row["who"]:
            if path not in self.missing:
                gone = path.parent.stat().st_mtime if path.parent.exists() else now
                if pins := self.parents.get((who, path.parent)):
                    original = os.fstat(pins[-1 if row["put"] else 0])
                    if not original.st_nlink:
                        gone = original.st_ctime
                self.missing[path] = max(row["when"], min(gone, now))
            due = self.missing[path] + 120
            if due > now:
                self.due[who] = min(due, self.due.get(who, due))
                return
            if path.parent.exists() and _folder(path.parent) not in (row["parent"], self.made.get(str(path.parent))):
                return
        note = self.root / inbox.identity(path)
        saved = note.with_suffix(path.suffix)
        if path.parent.resolve() != path.parent:
            return
        for folder in reversed(path.parents):
            if not folder.exists():
                folder.mkdir(0o700)
                self.made[str(folder)] = _folder(folder)
                if who and folder == path.parent:
                    pins = self.parents.setdefault((who, folder), [])
                    if len(pins) == 2:
                        os.close(pins.pop())
                    pins.append(os.open(folder, os.O_RDONLY | os.O_DIRECTORY))
        with open(saved, "rb", opener=regular_reader) as source, tempfile.NamedTemporaryFile(dir=path.parent) as copy:
            shutil.copyfileobj(source, copy)
            copy.flush()
            row["put"] = list(_directories.key(os.fstat(copy.fileno())))
            files.atomic_write(note, json.dumps(row).encode(), durable=False)
            with _directories.directory(path.parent, owned=True) as fd:
                os.link(copy.name, path.name, dst_dir_fd=fd)
        self.missing.pop(path, None)
        row["put"][2] = path.lstat().st_ctime_ns
        files.atomic_write(note, json.dumps(row).encode(), durable=False)
