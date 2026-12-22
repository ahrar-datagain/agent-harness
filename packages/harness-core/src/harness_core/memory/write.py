"""Record a note in one call, and replace one without losing it.

A note is one Markdown file in the format Claude Code writes: ``name`` and ``description`` at the top, the type
and the time under ``metadata``. It is created only if no file has its name, so two writers never overwrite each
other. Replacing a note publishes the new one and moves the old one into an archive run by one rename (under
the same name, the two first change places): there is never a moment with neither, and what is kept is exactly
what stood there at that instant, even if another writer changed it a moment before.

Nobody adds a line to an index for it. The write changes the folder's time, so the next question looks again.
When a note is replaced, the links that pointed at the old one (in the index file and in other notes) are
pointed at the new one, each edited file recorded in the same run, so that undoing the run undoes them too.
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
    archive,
    index,
    links,
    notes,
    sharing,
    startmap,
    stores,
)
from harness_core.memory.policy import MemoryPolicy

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
    replaced: Path | None
    """The note this one replaced, by the name it had."""
    archived: Path | None
    """Where the replaced note is kept. None with ``replaced`` set: someone removed it in the same moment."""
    left_out: tuple[int, ...]
    """Lines of the new note that match a credential pattern and so will not be searchable."""
    map: startmap.Written | None = None
    """What became of the generated start map, where the workspace keeps one."""
    map_failed: str = ""
    """Why the start map is not up to date, as an error code. The note itself is recorded."""
    relinked: tuple[str, ...] = ()
    """Files (paths inside the store) whose links to the replaced note now point at this one."""
    not_relinked: tuple[tuple[str, str], ...] = ()
    """Files that still point at the replaced note, with why (`links.Edited.left`); ``("", "not_searched")``
    when the other notes could not be searched for links at all."""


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


def inside(store: stores.Store, given: str) -> str:
    """The path inside the store of a note named the way `find` prints it (its full path), by a path relative to
    the store, or by its file name with or without ``.md``. Refuses anything that is not a plain note there."""
    text = given if given.endswith(".md") else given + ".md"
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            rel = Path(os.path.normpath(candidate)).relative_to(store.real).as_posix()
        except ValueError:
            raise _refuse("memory_note_not_found", reason="outside_store") from None
    else:
        rel = Path(os.path.normpath(text)).as_posix()
    if rel.startswith("../") or rel in ("..", ".") or rel.startswith("/"):
        raise _refuse("memory_note_not_found", reason="outside_store")
    if rel == notes.INDEX_NAME or notes.credential_named(rel):
        raise _refuse("memory_note_not_found", reason="not_a_plain_note")
    target = store.real / rel
    if target.is_symlink() or not target.is_file():
        raise _refuse("memory_note_not_found", reason="no_such_note")
    if Path(os.path.realpath(target)) != target or any(
        part.startswith(".") for part in Path(rel).parts
    ):
        # Under a linked or hidden folder: `find` never looks there, so it is not a note of this store.
        raise _refuse("memory_note_not_found", reason="not_a_plain_note")
    return rel


def _name_of(path: Path) -> str:
    """The name a note gives itself, from its first lines only."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise _refuse("memory_note_not_found", reason="no_such_note") from None
    try:
        head = os.read(fd, notes.HEAD_BYTES)
    finally:
        os.close(fd)
    return notes.parse(head.decode("utf-8", errors="replace"), stem=path.stem).name


def add(
    config: paths.HarnessPaths,
    store: stores.Store,
    draft: Draft,
    policy: MemoryPolicy,
    *,
    replaces: str = "",
    clock: Clock = SYSTEM,
) -> Written:
    """Write ``draft`` into ``store``. ``replaces`` names the note it takes over from, the way `inside` reads it."""
    check(draft)
    if not store.present:
        raise _refuse("memory_store_missing")
    if store.linked:
        raise _refuse("memory_store_linked")
    rel = inside(store, replaces) if replaces else ""
    supersedes = _name_of(store.real / rel) if rel else ""
    text = render(draft, now_ns=clock.now_ns(), supersedes=supersedes)
    data = text.encode("utf-8")
    if len(data) > policy.max_note_bytes:
        raise _refuse(
            "memory_note_too_large", bytes=len(data), max=policy.max_note_bytes
        )
    shapes = notes.token_shape_hits(text)
    if shapes:
        first = shapes[0]
        raise _refuse(
            "memory_note_has_credential",
            line=first.line,
            pattern=first.pattern_id,
            count=len(shapes),
        )
    if store.scope == "machine":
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
    path = store.real / f"{draft.name}.md"
    left_out = tuple(sorted(notes.credential_lines(text)))
    following = (
        _following(config, store, policy, rel, supersedes, draft.name) if rel else None
    )
    with files.exclusive_lock(stores.state_dir(config, store) / stores.LOCK):
        if not rel:
            if not files.atomic_write(path, data, replace=False):
                raise _refuse("memory_note_exists")
            written, failed = startmap.follow(
                config, store, policy, clock=clock, locked=True
            )
            return Written(path, None, None, left_out, written, failed)
        former = store.real / rel
        same_name = former == path
        if not same_name and os.path.lexists(path):
            raise _refuse("memory_note_exists")
        try:
            sha, size, _ = archive.digest(former)
        except OSError:
            raise _refuse("memory_note_not_found", reason="no_such_note") from None
        run = archive.Run.create(config, tool="harness memory add", clock=clock)
        kept = run.slot(store, rel)
        # The old note leaves its name by one rename to a name nobody else uses, so what is kept is what stood
        # there at that instant: a save another writer made a moment before is kept, never overwritten. Both
        # rows are synced first, so a run that stops half-way can be finished or undone from them.
        aside = archive.aside_of(former)
        run.record(
            {
                "op": "move",
                "from": str(former),
                "to": str(kept),
                "via": str(aside),
                "sha256": sha,
                "size": size,
                "rule": "replaced",
            }
        )
        run.record(
            {
                "op": "add",
                "note": str(path),
                "sha256": archive.sha256(data),
                "replaces": str(former),
            }
        )
        try:
            _publish(path, aside, data, same_name=same_name)
        except HarnessError, OSError:
            # Nothing changed: the new note is not there and the old one was not moved.
            run.record({"op": "abandoned", "to": str(kept), "note": str(path)})
            raise
        if not same_name:
            try:
                os.rename(former, aside)
            except FileNotFoundError:
                # Someone removed the old note in that moment: the new one stands, and there is nothing to keep.
                run.record({"op": "abandoned", "to": str(kept)})
                written, failed = startmap.follow(
                    config, store, policy, clock=clock, locked=True
                )
                return Written(path, former, None, left_out, written, failed)
            except OSError:
                raise HarnessError("memory_archive_failed", paths=[former]) from None
        try:
            arrived = run.take(aside, kept)
        except OSError:
            raise HarnessError("memory_archive_failed", paths=[aside]) from None
        if arrived != (sha, size):
            run.record(
                {
                    "op": "moved",
                    "to": str(kept),
                    "sha256": arrived[0],
                    "size": arrived[1],
                }
            )
        done = links.Edited()
        if following is not None:
            # A generated start map is written again below, not edited line by line.
            skip = {rel, notes.INDEX_NAME} if policy.generated_map else {rel}
            done = links.edit(
                store,
                run,
                [target for target in following.targets if target not in skip],
                following.fate,
                limit=policy.max_note_bytes,
            )
            if not following.searched:
                done.left.append(("", "not_searched"))
        written, failed = startmap.follow(
            config, store, policy, clock=clock, locked=True
        )
        return Written(
            path,
            former,
            kept,
            left_out,
            written,
            failed,
            tuple(done.files),
            tuple(done.left),
        )


@dataclass(frozen=True)
class _Following:
    """What it takes to point the links to a replaced note at the note that replaced it."""

    targets: tuple[str, ...]
    """The files to look in: the index file and every note the search cache knows to link to the old one."""
    fate: links.Fate
    searched: bool


def _following(
    config: paths.HarnessPaths,
    store: stores.Store,
    policy: MemoryPolicy,
    rel: str,
    was_called: str,
    name: str,
) -> _Following | None:
    """Found before the store's lock is taken, because the look at the folder can take a while the first time
    and no other writer should wait for it. ``None`` when every link is still right: same file, same name."""
    new_rel = f"{name}.md"
    old_names = {Path(rel).stem, was_called} - {name, ""}
    if rel == new_rel and not old_names:
        return None

    def fate(kind: str, target: str) -> str | None:
        if kind == "file":
            return new_rel if target == rel and rel != new_rel else links.STILL_THERE
        return name if target in old_names else links.STILL_THERE

    targets = [notes.INDEX_NAME]
    searched = True
    try:
        state = stores.state_dir(config, store)
        with index.Index(
            store.real, state, max_note_bytes=policy.max_note_bytes
        ) as cache:
            cache.look()
            targets += cache.linkers([Path(rel).name, *sorted(old_names)])
    except HarnessError as exc:
        if exc.code not in (
            "memory_search_unsupported",
            "memory_index_format",
            "memory_cache_busy",
        ):
            raise
        searched = False  # no cache to ask: the index file is still brought up to date
    return _Following(tuple(targets), fate, searched)


def _publish(path: Path, aside: Path, data: bytes, *, same_name: bool) -> None:
    """Put the new note at ``path``. Under the same name the two files change places in one step, so the old
    note is at ``aside`` afterwards and the name is never empty. A failure means nothing changed."""
    if same_name:
        archive.swap_in(path, data, aside=aside)
    elif not files.atomic_write(path, data, replace=False):
        raise _refuse("memory_note_exists")
