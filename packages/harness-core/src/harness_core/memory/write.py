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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from harness_core import files, paths
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError
from harness_core.memory import ask, folders, notes, policy, retire, sharing, stores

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


def _place(draft: Draft, text: str, line: int) -> dict[str, int | str]:
    """A line of the file, as whoever writes the note knows it: they have seen the body and never the file. Line 0 is the
    file's name. What is only seen as the note is shown has no line."""
    head = text.index("\n---\n") + len("\n---\n")
    above = text.count("\n", 0, head) + 1
    if (shown := line - text.count("\n") - 1) > 0:
        return {"in": {1: "name", 2: "description"}.get(shown, "body")}
    if line <= above:
        return {"in": {0: "name", 2: "name", 3: "description"}.get(line, "head")}
    blank = len(draft.body) - len(draft.body.lstrip("\r\n"))
    return {"in": "body", "line": line - above + draft.body.count("\n", 0, blank)}


def _fits(draft: Draft, text: str, rules: policy.MemoryPolicy) -> bytes:
    data, limit = text.encode("utf-8"), rules.max_note_bytes
    if len(data) > limit:
        raise _refuse("memory_note_too_large", bytes=len(data), max=limit)
    shapes = notes.token_shape_hits(text)
    if shapes:
        first = shapes[0]
        raise _refuse(
            "memory_note_has_credential",
            **_place(draft, text, first.line),
            pattern=first.pattern_id,
            count=len(shapes),
        )
    return data


def _acceptable(
    config: paths.HarnessPaths, store: stores.Store, draft: Draft, text: str
) -> None:
    """Refuse a note that is too large, holds a token, or may not be machine-wide."""
    data = _fits(draft, text, store.rules)
    if store.scope != "machine":
        return
    screen = sharing.rules(config)
    if screen is None:
        raise _refuse("memory_private_list_required")
    file = f"{draft.name}.md"
    note = notes.read(text, file=file).note
    found = sharing.hits(screen, file, data, note)
    if found:
        raise _refuse(
            "memory_note_not_shareable",
            **_place(draft, text, found[0].line - 1),
            pattern=found[0].pattern_id,
            count=len(found),
        )


def ready(draft: Draft, rules: policy.MemoryPolicy) -> None:
    """Refuse here what the machine that keeps the notes of all would not give to anybody: so a secret never leaves this
    machine. One that is only seen with name and description side by side has no line of its own, and counts for the
    description."""
    check(draft)
    text = render(draft, now_ns=0)
    _fits(draft, text, rules)
    if notes.read(text, file=f"{draft.name}.md").hidden:
        first = min(notes.visible(text)[1], default=3)
        raise _refuse("memory_note_stays", **_place(draft, text, first))


def recorded(
    config: paths.HarnessPaths, store: stores.Store, draft: Draft, replaces: str
) -> bool:
    """Whether the note of this name is this very draft. Then somebody has asked twice, because no answer came."""
    try:
        rel, file = retire.inside(config, store, draft.name)
        old = retire.inside(config, store, replaces)[0] if replaces else ""
    except HarnessError:
        return False
    text = file.data.decode("utf-8", errors="replace")
    stamp = re.search(r"^  modified: (\S+)$", text, re.MULTILINE)
    said = notes.read(text, file=rel).supersedes
    if not stamp or said.partition(" ")[2] != old:
        return False
    then = datetime.fromisoformat(stamp[1])
    since = then - datetime.fromtimestamp(0, UTC)
    now_ns = since // timedelta(microseconds=1) * 1000
    return render(draft, now_ns=now_ns, supersedes=said) == text


def add(
    config: paths.HarnessPaths,
    store: stores.Store,
    draft: Draft,
    *,
    replaces: str = "",
    seen: str = "",
    clock: Clock = SYSTEM,
) -> Written:
    """Write ``draft`` into ``store``. ``replaces`` names the note it takes over from, the way `retire.inside` reads it, and
    ``seen`` is the number of its text as the writer knows it, or how that begins. On some machines two names that differ only
    in capital letters are one file."""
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
        if seen and not sha.startswith(seen):
            raise _refuse("memory_note_changed")
    supersedes = ask.claim(rel, sha) if rel else ""
    text = render(draft, now_ns=clock.now_ns(), supersedes=supersedes)
    _acceptable(config, store, draft, text)
    with folders.opened(store) as top:
        taken = {rel.lower() for rel in folders.listing(top).notes}
    if new.lower() in taken or os.path.lexists(path):
        raise _refuse("memory_note_exists")
    if rel and not retire.stands(config, store, rel, sha):
        raise _refuse("memory_note_changed")
    if not files.atomic_write(path, text.encode("utf-8"), replace=False):
        raise _refuse("memory_note_exists")
    return outcome(config, store, new, bool(rel), notes.read(text, file=new).hidden)


def outcome(
    config: paths.HarnessPaths,
    store: stores.Store,
    new: str,
    replaces: bool,
    left_out: int = 0,
) -> Written:
    """What has become of the note `new`, and of the one that it takes over from if it does: what holds now in this store, with
    whatever others did in the meantime."""
    path = store.path / new
    if not replaces:
        return Written(path, left_out)
    looked = ask.look(config, store)
    if not looked.steady:
        return Written(path, left_out, confirmed=False)
    seen = {one.rel: one for one in looked.notes}
    old = seen[new].replaces if new in seen else None
    beside = tuple(one.rel for one in old.replaced_by if one.rel != new) if old else ()
    return Written(path, left_out, old.path if old else None, beside)
