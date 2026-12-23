"""Record a note in one call. It is a new file, and nothing else is touched for it.

A note is one Markdown file in the format Claude Code writes: ``name`` and ``description`` at the top, the type and the
time under ``metadata``. It is created only if no file has its name, so two writers never overwrite each other, and a note
is never replaced under its own name.

A note can take over from another one. The new note itself says so, with the other one's path and the digest of everything
in it (`ask.claim`). So there is one file and one moment: either the new note is there and the old one no longer holds, or
nothing happened. The old note stays where it is. Nobody adds a line to an index for a note.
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
from harness_core.memory import ask, notes, retire, sharing, stores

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
class Written:
    path: Path
    left_out: int
    """Lines of the new note that match a credential pattern and so will be neither searchable nor shown."""
    replaced: Path | None = None
    """``None`` also where one of the two notes was changed in the very moment of the write."""
    beside: tuple[str, ...] = ()
    """Notes that had already taken over from the same one, by their paths in the store. All of them stand."""
    confirmed: bool = True
    """Nobody changed the notes all the while, so what is said about the old one is certain."""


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
    stores.usable(store)
    new = f"{draft.name}.md"
    path = store.folder / new
    rel = sha = ""
    if replaces:
        rel, file = retire.inside(config, store, replaces)
        if rel.lower() == new.lower():
            raise _refuse("memory_replace_same_name")
        if not rel.isprintable():
            raise _refuse("memory_replace_name_odd")
        sha = file.sha
    supersedes = ask.claim(rel, sha) if rel else ""
    text = render(draft, now_ns=clock.now_ns(), supersedes=supersedes)
    _acceptable(config, store, draft, text)
    if os.path.lexists(path):
        raise _refuse("memory_note_exists")
    if rel and not retire.stands(config, store, rel, sha):
        raise _refuse("memory_note_changed")
    if not files.atomic_write(path, text.encode("utf-8"), replace=False):
        raise _refuse("memory_note_exists")
    left_out = notes.read(text, file=new).hidden
    if not rel:
        return Written(path, left_out)
    # What is said about the old note is what holds now, with whatever others did in the meantime.
    looked = ask.look(config, store)
    if not looked.steady:
        return Written(path, left_out, confirmed=False)
    seen = {one.rel: one for one in looked.notes}
    old = seen[new].replaces if new in seen else None
    beside = tuple(one.rel for one in old.replaced_by if one.rel != new) if old else ()
    return Written(path, left_out, store.folder / rel if old else None, beside)
