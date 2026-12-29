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
    replaced: Path | None = None
    beside: tuple[str, ...] = ()
    confirmed: bool = True


def _refuse(code: str, **detail: int | str) -> HarnessError:
    return HarnessError(code, detail=dict(detail))


def check(draft: Draft) -> None:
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
    plain = _PLAIN.fullmatch(value) and value.lower() not in _NOT_TEXT
    return value if plain else json.dumps(value, ensure_ascii=False)


def render(draft: Draft, *, now_ns: int, supersedes: str = "") -> str:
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
    check(draft)
    text = render(draft, now_ns=0)
    _fits(draft, text, rules)
    if notes.read(text, file=f"{draft.name}.md").hidden:
        first = min(notes.visible(text)[1], default=3)
        raise _refuse("memory_note_stays", **_place(draft, text, first))


def recorded(
    config: paths.HarnessPaths, store: stores.Store, draft: Draft, replaces: str
) -> bool:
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
