"""Edit only the registered JSON member. Never reserialize a person's settings."""

import json
import os
import re
import secrets
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard, cast

from harness_core import files
from harness_core.errors import HarnessError
from harness_core.guard.publish import (
    PlannedStage,
    check_staging,
    digest,
    publish_bytes,
    stage_name,
    staging,
)
from harness_core.skills import tree

EMPTY: dict[str, Any] = {"matcher": "^Bash$", "hooks": []}
PROBLEMS = (
    subprocess.SubprocessError,
    OSError,
    HarnessError,
    ValueError,
    RecursionError,
    IndexError,
)
"""What can go wrong with the settings of somebody. It costs only the entry that it is about."""


class Unsafe(PermissionError):
    """A fixed diagnosis that never includes personal settings."""


class Edited(ValueError):
    """We cannot prove that the registration is still ours."""


class Invalid(ValueError):
    """The settings were malformed before we could identify a managed entry."""


def record_path(path: Path, state: Path) -> Path:
    return state / ("registration-" + digest(os.fsencode(path)) + ".json")


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise Invalid
    return result


def _invalid(_: str) -> None:
    raise Invalid


def compact(data: object) -> str:
    return json.dumps(data, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _skip(text: str, start: int) -> int:
    while text[start] in " \n\t\r":
        start += 1
    return start


@dataclass(frozen=True)
class Span:
    start: int
    value: int
    end: int


def _members(text: str, start: int) -> dict[str | int, Span]:
    """The full document was validated first. Decode siblings to skip strings and nested values."""
    decoder = json.JSONDecoder()
    pos = _skip(text, start + 1)
    result: dict[str | int, Span] = {}
    while text[pos] not in "}]":
        key: str | int = len(result)
        value = pos
        if text[start] == "{":
            key, last = decoder.raw_decode(text, pos)
            value = _skip(text, _skip(text, last) + 1)
        _, last = decoder.raw_decode(text, value)
        result[key] = Span(pos, value, last)
        pos = _skip(text, last)
        if text[pos] == ",":
            pos = _skip(text, pos + 1)
    return result


def _snapshot(path: Path) -> tuple[os.stat_result | None, bytes | None]:
    with tree.directory(path.parent, owned=True) as parent:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid():
            raise Unsafe("Use a settings directory that you own.")
        if not info.st_mode & stat.S_IWUSR:
            raise Unsafe("The folder is read-only. Check its permissions.")
    if any(
        os.path.lexists(p / marker)
        for p in path.parents
        for marker in (".git", ".hg", ".svn")
    ):
        raise Unsafe(
            "The settings are under version control. Use an agent home outside a repository."
        )
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    if stat.S_ISLNK(info.st_mode) or info.st_nlink != 1:
        raise Unsafe("This is a link. Use a regular settings file in the agent home.")
    if not info.st_mode & stat.S_IWUSR:
        raise Unsafe("The file is read-only. Check its permissions.")
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o7600 != 0o600
    ):
        raise Unsafe("Use a regular settings file you own with read and write access.")
    if hasattr(os, "listxattr") and any(
        not name.startswith("security.")
        for name in os.listxattr(path, follow_symlinks=False)
    ):
        raise Unsafe(
            "The file has extra attributes. Review those before editing it by hand."
        )
    return info, tree.read(path, info)


@dataclass(repr=False)
class Change:
    path: Path
    state: Path
    info: os.stat_result | None
    before: bytes | None
    after: bytes | None
    status: str = "missing"
    disabled: bool = False
    slot: int = -1
    existing: str = ""
    forget: bool = False
    receipt: dict[str, Any] = field(default_factory=dict[str, Any])
    planned_stage: PlannedStage | None = None
    refilling: bool = False
    removing: bool = False
    removal_applied: bool = False
    # Somebody has begun to take it out, and that was cut off.
    leaving: bool = False

    @property
    def record(self) -> Path:
        return record_path(self.path, self.state)

    def check_unchanged(self) -> None:
        info, raw = _snapshot(self.path)
        if (
            raw != self.before
            or self.info
            and (not info or tree.key(self.info) != tree.key(info))
        ):
            raise ValueError

    def splice(
        self, text: str, start: int, end: int, value: str, *, delete: bool = False
    ) -> None:
        raw = (text[:start] + value + text[end:]).encode()
        self.after = None if delete and not raw else raw

    def save(self) -> None:
        receipt = self.receipt
        draft = None
        if self.before != self.after:
            # The live file can change again before we finish the receipt.
            # Keep both the operation and its exact stage identity until then.
            phase = "planned"
            if self.removing:
                phase = "removing"
            elif self.status == "outdated":
                phase = "updating"
            receipt = {
                **receipt,
                "phase": phase,
                "stage": stage_name(self.before, self.after),
            }
            if self.after is not None:
                draft = ".draft-" + secrets.token_hex(16)
                receipt["draft"] = draft
            if self.refilling:
                # Until the exchange, the previously proven empty slot still belongs to us.
                receipt["vacant"] = digest(self.before)

        def check() -> None:
            self.check_unchanged()
            # The receipt contains structural metadata and digests, never settings text.
            # Persist it before exchange so an interruption never strands an unowned hook.
            if receipt and files.read_state(self.record) != receipt:
                files.atomic_write(self.record, compact(receipt).encode())

        def finish() -> None:
            # Still under the publisher lock. A concurrent add must not lose its proof.
            if _snapshot(self.path)[1] != self.after:
                raise Edited
            if self.forget:
                # harness: allow-private-unlink Private per-event ownership receipt under the settings publisher lock.
                self.record.unlink(missing_ok=True)
            elif files.read_state(self.record) != self.receipt:
                files.atomic_write(self.record, compact(self.receipt).encode())

        publish_bytes(
            self.path,
            self.before,
            self.after,
            self.info,
            write=self.before != self.after,
            recheck=check,
            on_success=finish if self.forget or self.receipt else None,
            planned=self.planned_stage,
            draft=draft,
        )


def _handlers(group: dict[str, files.JSON], event: str, container: str) -> files.JSON:
    # Only what belongs to a tool has a group with a matcher there. Recognize the old grouped ACP form as well. A valid
    # ownership receipt is still required before either form may be updated or removed.
    if (
        container != "hooks"
        and event not in ("PreToolUse", "PostToolUse")
        and "hooks" not in group
    ):
        return [group]
    return group.get("hooks")


def _program(group: files.JSON) -> str:
    """What a foreign entry starts: a script by its path, without the last word, which can be the name of the event. Of anything
    else the whole command, because a shared last word or a shared Python says nothing."""
    commands = re.findall(r'(?<="command":")(?:[^"\\]|\\.)*', compact(group))
    if len(commands) != 1:
        return ""
    head = commands[0].rpartition(" ")[0]
    return head if re.search(r"/[^ ]*\.(?:py|sh|js|mjs|rb|pl)(?: |$)", head) else commands[0]  # fmt: skip


def _place(hooks: dict[str, files.JSON], groups: list[dict[str, files.JSON]]) -> int:
    """Where a new entry of ours goes for Codex, which knows each one by its place too: behind all others, so that what a
    person has approved stays approved. Only a program that puts itself at the end again and again would move ours each time.
    It stands behind ours in two lists or more, and before ours in none. Ours goes before it."""
    before, behind = set[str](), dict[str, set[str]]()
    for event, rows in hooks.items():
        rows = rows if isinstance(rows, list) else []
        ours = [n for n, one in enumerate(rows) if "# agent-harness-" in compact(one)]
        for n, one in enumerate(rows):
            if ours and n not in ours and (program := _program(one)):
                if n < ours[-1]:
                    before.add(program)
                else:
                    behind.setdefault(program, set()).add(event)
    last = {one for one, events in behind.items() if len(events) > 1} - before
    place = len(groups)
    while place and _program(groups[place - 1]) in last:
        place -= 1
    return place


def _opened(path: Path, state: Path) -> tuple[Change, str, int]:
    """A whole file of settings, its text and where its JSON begins. An empty one counts as one without any setting."""
    info, raw = _snapshot(path)
    change = Change(path, state, info, raw, raw, forget=True)
    # One that was cut off left its draft there. Nobody could write this file again before that is gone.
    record = files.read_state(change.record, default={})
    if isinstance(record, dict) and isinstance(stage := record.get("stage"), str):
        draft = record.get("draft")
        change.planned_stage = PlannedStage(stage, draft=draft if isinstance(draft, str) else None)  # fmt: skip
    text = (raw or b"").decode("utf-8-sig")
    bom = "\ufeff" if raw and raw.startswith(b"\xef\xbb\xbf") else ""
    text = bom + (text if text.strip(" \t\r\n") else "{}\n")
    root: Any = json.loads(text[len(bom) :], object_pairs_hook=_unique, parse_constant=_invalid)  # fmt: skip
    if not isinstance(root, dict):
        raise ValueError
    return change, text, _skip(text, len(bom))


def _put_in(change: Change, text: str, start: int, name: str, value: files.JSON) -> None:  # fmt: skip
    """One more member behind the others of the object that begins there."""
    members = _members(text, start)
    at = next(reversed(members.values())).end if members else start + 1
    change.splice(text, at, at, (",\n  " if members else "") + compact(name) + ": " + compact(value))  # fmt: skip


def fill_in(path: Path, state: Path, name: str, value: files.JSON) -> bool:
    """Write one value for the whole file if the file doesn't have it at all. One that is there stays, whatever it says."""
    change, text, start = _opened(path, state)
    if missing := name not in _members(text, start):
        _put_in(change, text, start, name, value)
    if missing or change.planned_stage:
        change.save()
    return missing


def keep_in(path: Path, state: Path, keys: Sequence[str], add: Sequence[str], out: Sequence[str]) -> list[str]:  # fmt: skip
    """Put these names into a list of the file and take those out, and say which of them were not there yet. A list that is missing is
    begun, and all else stays as it is, letter for letter."""
    change, text, start = _opened(path, state)
    *above, last = keys
    for number, key in enumerate(above):
        its = _members(text, start).get(key)
        if not its:
            value: files.JSON = [*add]
            for one in reversed(keys[number + 1 :]):
                value = {one: value}
            if add:
                _put_in(change, text, start, key, value)
                change.save()
            return [*add]
        start = its.value
        if text[start] != "{":
            raise ValueError
    if not (its := _members(text, start).get(last)):
        if add:
            _put_in(change, text, start, last, [*add])
            change.save()
        return [*add]
    there: Any = json.loads(text[its.value : its.end])
    if not isinstance(there, list):
        raise ValueError
    was = cast(list[files.JSON], there)
    new = [one for one in add if one not in was]
    now = [*(one for one in was if one not in out), *new]
    if now != was:
        change.splice(text, its.value, its.end, json.dumps(now, ensure_ascii=False))
    if now != was or change.planned_stage:
        change.save()
    return new


def valid_group(
    group: files.JSON, event: str, container: str
) -> TypeGuard[dict[str, files.JSON]]:
    """The editor needs all groups readable. Inspection can still check healthy neighbours."""
    if not isinstance(group, dict) or not isinstance(group.get("matcher", ""), str):
        return False
    handlers = _handlers(group, event, container)
    return isinstance(handlers, list) and all(
        isinstance(item, dict)
        and isinstance(item.get("type"), str)
        and (item["type"] != "command" or isinstance(item.get("command"), str))
        for item in handlers
    )


def _validate(
    root: files.JSON, event: str, container: str
) -> list[dict[str, files.JSON]]:
    if not isinstance(root, dict):
        raise ValueError
    hooks = root.get(container, {})
    if not isinstance(hooks, dict):
        raise ValueError
    # Named ACP entries are exclusively owned. Leave edited or disabled definitions alone.
    if (
        container != "hooks"
        and container in root
        and (set(hooks) != {event} or not hooks[event])
    ):
        raise Edited
    groups = hooks.get(event, [])
    if not isinstance(groups, list):
        raise ValueError
    checked: list[dict[str, files.JSON]] = []
    for group in groups:
        if not valid_group(group, event, container):
            raise ValueError
        checked.append(group)
    return checked


@dataclass(frozen=True)
class Registration:
    """Each registration needs a separate receipt directory and a distinct marker."""

    event: str
    markers: tuple[str, ...]
    entry: dict[str, Any]
    container: str = "hooks"
    append_only: bool = False

    def indexes(self, groups: Sequence[files.JSON]) -> list[int]:
        return [
            i
            for i, group in enumerate(groups)
            if any(marker in compact(group) for marker in self.markers)
        ]


def _occupied(record: files.JSON, count: int) -> bool:
    """Even without a marker, an occupied registration slot can identify an edit."""
    return (
        isinstance(record, dict)
        and "vacant" not in record
        and type(slot := record.get("slot")) is int
        and 0 <= slot < count
    )


def plan(
    path: Path,
    state: Path,
    *,
    remove: bool = False,
    registration: Registration,
) -> Change:
    info, raw = _snapshot(path)
    change = Change(path, state, info, raw, raw, removing=remove)
    event, container = registration.event, registration.container
    root: dict[str, Any] = {}
    try:
        text = (raw or b"").decode("utf-8-sig")
        bom = "\ufeff" if raw and raw.startswith(b"\xef\xbb\xbf") else ""
        blank = not text.strip(" \t\r\n")
        if not blank:
            parsed: files.JSON = json.loads(
                text, object_pairs_hook=_unique, parse_constant=_invalid
            )
            if not isinstance(parsed, dict):
                raise ValueError
            root = parsed
        groups = _validate(root, event, container)
        if "disableAllHooks" in root and type(root["disableAllHooks"]) is not bool:
            raise ValueError
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        # A truncated document can still contain every byte of a managed
        # entry. It cannot tell us that the command itself was edited.
        raise Invalid from exc
    except Invalid, Edited:
        raise
    except ValueError as exc:
        hooks: files.JSON = root.get(container)
        rows = hooks.get(event) if isinstance(hooks, dict) else None
        if isinstance(rows, list):
            # A malformed sibling need not have changed our command. A
            # readable change to our own group still needs review.
            marked = registration.indexes(rows)
            if marked:
                if (
                    len(marked) == 1
                    and (container == "hooks" or len(rows) == 1)
                    and compact(rows[marked[0]]) == compact(registration.entry)
                ):
                    raise Invalid from exc
                raise Edited from exc
            if _occupied(files.read_state(change.record), len(rows)):
                raise Edited from exc
        if any(marker.encode() in (raw or b"") for marker in registration.markers):
            raise
        raise Invalid from exc
    text = bom + text
    codex = container == "hooks" and path.name == "hooks.json"
    if codex and bom:
        raise Unsafe(
            "Codex cannot read this byte-order mark. Save as UTF-8 without a BOM."
        )
    change.disabled = not codex and root.get("disableAllHooks") is True
    desired = registration.entry
    value = compact(desired)
    record = files.read_state(change.record)
    if not isinstance(record, dict):
        raise ValueError
    indexes = registration.indexes(groups)
    if len(indexes) > 1 or (container != "hooks" and len(indexes) != len(groups)):
        raise Edited
    # Keep the existing ownership checks for receipts written before phases.
    phase = record.get("phase", "in_place")
    change.leaving = phase == "removing"
    if phase in ("planned", "updating", "removing"):
        stage = record.pop("stage", None)
        draft = record.pop("draft", None)
        if draft is not None and not isinstance(draft, str):
            raise Edited
        if isinstance(stage, str):
            change.planned_stage = PlannedStage(stage, draft=draft)
            # The last hook may already be gone when a removal resumes. Only
            # the recorded after-image proves this is our completed exchange.
            change.removal_applied = (
                phase == "removing"
                and not indexes
                and stage.endswith("." + digest(raw))
            )
        record["phase"] = "in_place"
        if indexes:
            # Verify either side of an update below. A removal that never
            # exchanged the file still owns the original entry.
            record.pop("vacant", None)
            if not remove:
                change.receipt = record
        elif record.get("vacant") != digest(raw):
            # Neither a proposed nor a vacated position identifies a hook.
            change.forget = remove
            record = {}
        elif remove:
            change.receipt = record
    elif phase != "in_place":
        raise Edited
    top = _skip(text, len(bom)) if not blank else len(text)
    containers: list[tuple[int, dict[str | int, Span]]] = []
    if not blank:
        pos = top
        for member in (container, event, None):
            members = _members(text, pos)
            containers.append((pos, members))
            if member is None or member not in members:
                break
            pos = members[member].value
    depth = len(containers)
    slot = record.get("slot")
    if indexes:
        index = indexes[0]
        change.slot = index
        existing = compact(groups[index])
        proof = digest(existing.encode())
        if (
            not remove
            and value == existing
            and proof not in (record.get("digest"), record.get("previous"))
        ):
            # To the letter what would be written here now. Settings that somebody has copied to another machine have no record
            # there, or an old one. Only that is made anew. All that is around it stays if the entry is taken out one day.
            record = {"digest": proof, "depth": 3, "slot": (slot := index)}
            change.receipt = record
        if (
            digest(existing.encode())
            not in (record.get("digest"), record.get("previous"))
            or type(slot) is not int
            or slot < 0
        ):
            raise Edited
        original = record.get("depth")
        if type(original) is not int or original not in range(4):
            raise ValueError
        entries = _handlers(groups[index], event, container)
        if (
            not isinstance(entries, list)
            or len(entries) != 1
            or not isinstance(entries[0], dict)
        ):
            raise Edited
        # An entry that asks the listener has an address instead.
        change.existing = str(entries[0].get("command") or entries[0]["url"])
        change.status = "current" if value == existing else "outdated"
        current = containers[-1][1][index]
        if not remove:
            # The digest proves ownership even when a neighbour was inserted.
            # Codex also ties trust to the position in the array.
            if codex and slot != index:
                if digest(existing.encode()) != record.get("digest"):
                    change.status = "moved"
                    return change
                # Opt-in reminders follow the group that is still byte for byte ours. Trust still comes from the live
                # provider, and an update asks for it anew at any place. So nothing has to be taken out first, which
                # would move others.
                record = {**record, "slot": index}
                if value == existing:
                    change.receipt = record
                    return change
            if value != existing:
                change.splice(text, current.start, current.end, value)
                change.receipt = {
                    **record,
                    "slot": index,
                    "previous": digest(existing.encode()),
                    "digest": digest(value.encode()),
                }
            return change
        if codex and index + 1 < len(groups):
            change.splice(text, current.start, current.end, compact(EMPTY))
            change.receipt = {**record, "slot": index, "vacant": digest(change.after)}
            return change
        change.forget = True
        change.receipt = record
        # Collapse an owned parent only while it still contains just this entry.
        level = 3
        key: str | int = index
        while level > original and len(containers[level - 1][1]) == 1:
            level -= 1
            key = event if level == 2 else container
        if not level:
            change.splice(
                text,
                top,
                json.JSONDecoder().raw_decode(text, top)[1],
                "",
                delete=bool(record.get("new")),
            )
        else:
            members = containers[level - 1][1]
            span = members[key]
            start, end = span.start, span.end
            if len(members) > 1:
                if next(iter(members)) == key:
                    end = _skip(text, end) + 1
                else:
                    start = text.rindex(",", 0, start)
            change.splice(text, start, end, "")
        if change.after and change.after.decode("utf-8-sig").strip():
            json.loads(change.after)
        return change

    if _occupied(record, len(groups)):
        # The marker and import may both have been edited out of an installed command.
        raise Edited
    if remove:
        change.forget = change.forget or bool(record) and "vacant" not in record
        if not change.planned_stage or change.planned_stage.draft:
            return change
    if (
        codex
        and not registration.append_only
        and type(slot) is int
        and 0 <= slot < len(groups)
        and groups[slot] == EMPTY
        and record.get("vacant") == digest(raw)
    ):
        span = containers[-1][1][slot]
        change.splice(text, span.start, span.end, value)
        change.refilling = True
        depth = 3
    elif (
        codex
        and not registration.append_only
        and (at := _place(root.get(container, {}), groups)) < len(groups)
    ):
        slot, depth = at, 3
        start = containers[-1][1][slot].start
        change.splice(text, start, start, value + ",")
    else:
        slot = len(groups)
        if depth < 3:
            value = compact(event) + ":[" + value + "]"
        if depth < 2:
            value = compact(container) + ":{" + value + "}"
        if not depth:
            change.splice(text, top, top, "{" + value + "}")
        else:
            pos, members = containers[-1]
            at = next(reversed(members.values())).end if members else pos + 1
            change.splice(text, at, at, ("," if members else "") + value)
    if change.planned_stage and not change.planned_stage.draft:
        # Older add receipts predate separate drafts. Verify a partial stage
        # against the exact reconstructed candidate when available.
        change.planned_stage = PlannedStage(change.planned_stage.name, change.after)
        if remove:
            change.after = raw
            return change
    change.slot = slot
    change.receipt = {
        "phase": "in_place",
        "new": raw is None,
        "depth": depth,
        "slot": slot,
        "digest": digest(compact(desired).encode()),
    }
    return change


def recovery_order(path: Path, changes: dict[str, Change]) -> tuple[str, ...]:
    """Recover the event that owns an interrupted exchange before changing its neighbors."""
    if not os.path.lexists(staging(path)):
        return tuple(changes)
    for event, change in changes.items():
        if change.planned_stage:
            # check_staging derives the temporary directory from the live settings path.
            check_staging(path, change.planned_stage)
            return (event, *(other for other in changes if other != event))
    raise Edited
