from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import cache
from pathlib import Path
from typing import Any

from harness_core import neighbours_identity, own_changes, parity, radar
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, within
from harness_core.skills import ownership, tree

type Marks = dict[str, str]
_queued = ContextVar[tuple[Marks, int] | None]("queued_claims", default=None)


@contextmanager
def received(marks: Marks, began: int = 0) -> Generator[None]:
    token = _queued.set((marks, began))
    try:
        yield
    finally:
        _queued.reset(token)


def _folder(path: str | Path) -> str:
    if key := ownership.current_generation(str(path)):
        return key
    info = os.stat(path, follow_symlinks=False)
    if birth := getattr(info, "st_birthtime_ns", 0):
        return f"{info.st_dev}:{info.st_ino}:{birth}"
    raise ValueError


def _checkout(folder: Path, verify: bool) -> tuple[str, ...]:
    git = (radar.repo_owner(folder) or folder) / ".git"
    if not neighbours_identity.registered(folder, git):
        raise ValueError
    linked = folder / ".git" != git
    registration = parity.registration(folder) if linked else ""
    common = neighbours_identity.checkout_head(git, None)
    head = neighbours_identity.checkout_head(git, folder) if linked else common
    if verify:
        with within(0.5):
            if not neighbours_identity.for_checkout(folder, git, {}, {}):
                raise ValueError
    return str(folder), _folder(folder), str(git), _folder(git), registration, common, head


type Bound = dict[str, tuple[str, ...]]


def _owner(folder: str) -> str:
    at = folder
    while True:
        try:
            os.lstat(at + "/.git")
            return at
        except FileNotFoundError, NotADirectoryError:
            parent = os.path.dirname(at)
            if parent == at:
                return ""
            at = parent


def at_entry(folders: Iterable[str]) -> Bound:
    parents = cache(_owner)
    bound: Bound = {}
    for folder in dict.fromkeys(folders):
        with suppress(HarnessError, OSError, ValueError, tree.Refused):
            root = folder if os.path.lexists(folder + "/.git") else parents(os.path.dirname(folder))
            if root:
                if root not in bound:
                    bound[root] = _checkout(Path(root), False)
            else:
                bound[folder] = folder, _folder(folder)
    return bound


def capture(ws: Path, names: Iterable[str], *, verify: bool = False, bound: Bound | None = None) -> Marks:
    @cache
    def unchanged(at: Path) -> bool:
        return at == ws or at != at.parent and not at.is_symlink() and unchanged(at.parent)

    owner = cache(_owner)
    generation = cache(_folder)

    @cache
    def mark(folder: Path, git: bool) -> str:
        with suppress(HarnessError, OSError, ValueError, tree.Refused):
            identity = _checkout(folder, verify) if git else (str(folder), generation(folder))
            if bound is not None:
                first = bound.get(str(folder))
                if not first or (first[:-2] != identity[:-2] if git else first != identity):
                    return ""
                identity = first
            key = hashlib.sha256(json.dumps([workspace, identity[:-2] if git else identity]).encode()).hexdigest()
            return json.dumps([key, *identity[2:3], *identity[-2:]]) if git else key
        return ""

    result: Marks = {}
    try:
        workspace = str(ws), generation(ws), str(radar.canonical_workspace(ws))
    except HarnessError, OSError, ValueError, RuntimeError:
        return result
    for name in names:
        path = ws / name
        with suppress(HarnessError, OSError, ValueError, RuntimeError):
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                mode = 0
            if stat.S_ISLNK(mode) or path != ws and not unchanged(path.parent):
                continue
            at = path if stat.S_ISDIR(mode) else path.parent
            repo = owner(str(at))
            if repo:
                result[str(path)] = mark(Path(repo), True)
            else:
                while at != ws and at != at.parent and not at.exists():
                    at = at.parent
                result[str(path)] = mark(at, False)
    return result


def original(calls: Sequence[dict[str, Any]]) -> Marks:
    queued = _queued.get()
    return queued[0] if queued is not None else radar.edit_origins(calls)


def arrival() -> int:
    queued = _queued.get()
    return queued[1] if queued else 0


def _advanced(before: str, now: str) -> bool:
    if not before.startswith("[") or not now.startswith("["):
        return False
    old, new = json.loads(before), json.loads(now)
    if old[:2] != new[:2]:
        return False
    with suppress(HarnessError, OSError, ValueError), within(0.5):
        for prior, tip in set(zip(old[2:], new[2:], strict=True)):
            if prior == tip:
                continue
            if not OID.fullmatch(prior) or not OID.fullmatch(tip):
                return False
            if prior not in own_changes.ask(Path(new[1]), "rev-list", "--first-parent", "--max-count=4096", tip).splitlines():
                return False
        return True
    return False


def verified(ws: Path, names: list[str], marks: Marks, disputed: list[str]) -> Marks:
    seen = capture(ws, names, verify=True)
    advanced = cache(_advanced)
    valid: Marks = {}
    for name in names:
        key = str(ws / name)
        now = seen.get(key, "")
        prior = marks.get(key, "")
        if now and (now == prior or marks.get(now) == now or advanced(prior, now)):
            valid[name] = now
        else:
            disputed.append(name)
    return valid


def current(ws: Path, verified: Marks) -> list[str]:
    seen = capture(ws, verified)
    return [name for name, mark in verified.items() if seen.get(str(ws / name)) == mark]


def warning(ws: Path, names: Sequence[str]) -> str:
    if not names:
        return ""
    first = ", ".join(names[:3])
    rest = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return f"Radar could not verify the original workspace for {first}{rest} in {ws.name}. Those claims were not saved."
