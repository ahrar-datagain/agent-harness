"""Record a note in one call. It is a new file, and nothing else is touched for it.

A note is one Markdown file in the format Claude Code writes: ``name`` and ``description`` at the top, the type and the
time under ``metadata``. It is created only if no file has its name, so two writers never overwrite each other, and a note
is never replaced under its own name.

A note can take over from another one. That one stays where it is and is retired: `record` says so before the new note
is written, and it counts from the moment the new note is there. Nobody adds a line to an index for a note.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from harness_core import files, paths
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError
from harness_core.memory import (
    folders,
    notes,
    record,
    retire,
    sharing,
    startmap,
    stores,
)

_PLAIN: Final = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_NOT_TEXT: Final = frozenset(
    {"true", "false", "null", "yes", "no", "on", "off", "y", "n"}
)


@dataclass(frozen=True)
class Draft:
    name: str
    description: str
    type: str
    body: str = ""


@dataclass(frozen=True)
class Replaced:
    path: Path
    run: str
    before: str
    """The note that had already taken over from it, by its path in the store. Both new notes stand."""
    saved_since: bool
    """Somebody saved it in the same moment. What they saved is current, beside the new note."""


@dataclass(frozen=True)
class Written:
    path: Path
    left_out: tuple[int, ...]
    """Lines of the new note that match a credential pattern and so will be neither searchable nor shown."""
    replaced: Replaced | None = None
    map: startmap.Written | None = None
    """What became of the generated start map, where the workspace keeps one."""
    half: str = ""
    """One of the two files of `record` could not be written, by this error code."""


def _refuse(code: str, **detail: int | str) -> HarnessError:
    return HarnessError(code, detail=dict(detail))


def check(draft: Draft) -> None:
    """Refuse a note that could not be read back as written, or that would never be opened again."""
    paths.safe_name(draft.name, what="note")
    file = draft.name + ".md"
    if file.lower() == notes.INDEX_NAME.lower():
        raise _refuse("memory_name_reserved")
    if notes.credential_named(file):
        raise _refuse("memory_name_credential")
    if draft.type not in notes.TYPES:
        raise _refuse("memory_type_invalid")
    text = draft.description
    if not text or text != text.strip() or any(c in text for c in "\r\n\x00"):
        raise _refuse("memory_description_invalid")
    if "\x00" in draft.body:
        raise _refuse("memory_body_invalid")


def _scalar(value: str) -> str:
    """A one-line value as YAML reads it back unchanged: bare when it can only be text, otherwise quoted."""
    plain = _PLAIN.fullmatch(value) and value.lower() not in _NOT_TEXT
    return value if plain else json.dumps(value, ensure_ascii=False)


def render(draft: Draft, *, now_ns: int, supersedes: str = "") -> str:
    """The file's text. The description is always a quoted scalar, so any one-line text survives."""
    stamp = datetime.fromtimestamp(now_ns // 1_000_000 / 1000, UTC)
    lines = [
        "---",
        f"name: {_scalar(draft.name)}",
        f"description: {json.dumps(draft.description, ensure_ascii=False)}",
        "metadata:",
        "  node_type: memory",
        f"  type: {draft.type}",
        f"  modified: {stamp.isoformat(timespec='milliseconds').replace('+00:00', 'Z')}",
        *([f"  supersedes: {_scalar(supersedes)}"] if supersedes else []),
        "---",
    ]
    body = draft.body.replace("\r\n", "\n").strip("\n")
    return "\n".join(lines) + "\n" + (f"\n{body}\n" if body else "")


def _acceptable(
    config: paths.HarnessPaths, store: stores.Store, draft: Draft, text: str
) -> None:
    """Refuse a note that is too large, holds a token, or may not be machine-wide."""
    data, limit = text.encode("utf-8"), store.rules.max_note_bytes
    if len(data) > limit:
        raise _refuse("memory_note_too_large", bytes=len(data), max=limit)
    shapes = notes.token_shape_hits(text)
    if shapes:
        first = shapes[0]
        raise _refuse(
            "memory_note_has_credential",
            line=first.line,
            pattern=first.pattern_id,
            count=len(shapes),
        )
    if store.scope != "machine":
        return
    screen = sharing.rules(config)
    if screen is None:
        raise _refuse("memory_private_list_required")
    found = sharing.hits(screen, f"{draft.name}.md", data)
    if found:
        # Line 0 is the file name; the note's own lines are counted from 1.
        raise _refuse(
            "memory_note_not_shareable",
            line=found[0].line - 1,
            pattern=found[0].pattern_id,
            count=len(found),
        )


def add(
    config: paths.HarnessPaths,
    store: stores.Store,
    draft: Draft,
    *,
    replaces: str = "",
    clock: Clock = SYSTEM,
) -> Written:
    """Write ``draft`` into ``store``. ``replaces`` names the note it takes over from, the way `retire.inside` reads it."""
    check(draft)
    new = f"{draft.name}.md"
    path = store.folder / new
    with record.writing(config, store, clock=clock) as writer:
        old = sha = supersedes = ""
        if replaces:
            writer.needs_record()
            old, former = retire.inside(store, replaces)
            if old.lower() == new.lower():
                raise _refuse("memory_replace_same_name")
            sha = former.sha
            said = former.data.decode("utf-8", errors="replace")
            supersedes = notes.read(said, file=Path(old).name).note.name
        text = render(draft, now_ns=clock.now_ns(), supersedes=supersedes)
        _acceptable(config, store, draft, text)
        if os.path.lexists(path):
            raise _refuse("memory_note_exists")
        data = text.encode("utf-8")
        replaced = None
        if old:
            run, before = record.run_name(clock), ""
            if (last := writer.record.retired.get((old, sha))) is not None:
                before = last.by
            # First that it is replaced, and by what. That counts only once the new note is there.
            writer.add(
                [
                    record.Row(
                        "retired",
                        run,
                        old,
                        sha,
                        record.REPLACED,
                        by=new,
                        by_sha=folders.sha256(data),
                    )
                ]
            )
            if not files.atomic_write(path, data, replace=False):
                writer.close(run, "abandoned")
                raise _refuse("memory_note_exists")
            writer.close(run, "settled")
            replaced = Replaced(
                store.folder / old, run, before, _differs(store, old, sha)
            )
        elif not files.atomic_write(path, data, replace=False):
            raise _refuse("memory_note_exists")
        return Written(
            path,
            notes.read(text, file=new).hidden,
            replaced,
            startmap.follow(config, writer, clock=clock),
            writer.half,
        )


def _differs(store: stores.Store, rel: str, sha: str) -> bool:
    try:
        return retire.inside(store, rel)[1].sha != sha
    except HarnessError:
        return False  # it is gone, so there is nothing beside the new note
