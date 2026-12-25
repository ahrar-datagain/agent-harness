"""The machine-wide notes of all machines are kept at the shared place, and every other machine has a copy.

Only the place has the private list, so it screens: each note when it is written, and all of them each time a machine asks.
What passes goes there as it is, with its number. The list itself never does, and no answer says a word of it.

A copy is a folder like the one it comes from, with the marks of what is retired. So it is read by the same rules, and what
is replaced or retired there is so here. `said.json` beside it says which notes the place has vouched for and when. Only
that makes a file a note: one that somebody changes here is not shown, and the next visit brings it back.

The process that sends the commits asks every few minutes while an agent works. Nobody waits for it, but for whoever records a
note.

Neither end takes what the other one says as it comes. What has not the form that is written here is refused as a whole.
"""

import json
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import files, machines, neighbours, paths, shared
from harness_core.errors import HarnessError
from harness_core.memory import (
    ask,
    folders,
    notes,
    retire,
    sharing,
    stores,
    write,
)
from harness_core.neighbours_list import digest
from harness_core.processes import finish_group
from harness_core.shared import Again, No, Place, Row
from harness_core.shared_get import heard, line_to

VERSION: Final = 1
EVERY_S: Final = 300
"""How often a machine asks while an agent works there, and how long it leaves the place alone that did not answer."""
WAIT_S: Final = 60.0
LIMIT_S: Final = 120
MOST: Final = 16 << 20
"""So many bytes of notes go at a time. The others go with the next visit, which then comes at once."""
_DRAFT: Final = ("name", "description", "type", "body")
_SHA: Final = re.compile(r"[0-9a-f]{64}")
_CODE: Final = re.compile(r"[a-z]+(_[a-z]+)+")


# --- at the place -----------------------------------------------------------------------------------------------------


class _Note(NamedTuple):
    """One that every machine may have."""

    rel: str
    sha: str
    size: int
    at: int
    retired: int | None


def give(config: paths.HarnessPaths) -> int:
    """`harness commits notes`, started over ssh."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(LIMIT_S)
    who, data = "", b""
    try:
        asked = shared.hear(0)
        if asked.get("v") != VERSION:
            raise No("its harness has another version of this")
        # Whoever is not in `[machines]` here gets nothing, and nobody gets it by an exception.
        who = shared.caller(config, asked)
        said, data = _answer(config, *_question(asked))
    except No as no:
        said = shared.refusal(no)
    except (HarnessError, OSError, ValueError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        said = shared.refusal(No(f"its harness can't answer ({why})"))
    try:
        shared.say(1, said)
        files.write_all(1, data)
        kept = shared.hear(0).get("kept") is True
    except No, BrokenPipeError:
        return 0
    if kept and who:
        # Only now it is sure that they lie there.
        row: files.JSON = {"at": time.time(), "of": said["of"], "more": said["more"]}
        shared.change(config, "notes.json", lambda known: {**known, who: row})
        shared.say(1, {"noted": True})
    return 0


def _question(asked: Row) -> tuple[dict[str, str], dict[str, str]]:
    """What the other machine has, and the note that it wants to have recorded, if any."""
    have, add = _texts(asked.get("have")), _texts(asked.get("add") or {})
    if have is None or add is None or add and add.keys() != {*_DRAFT, "replaces"}:
        raise No("the question can't be read")
    return have, add


def _texts(said: object) -> dict[str, str] | None:
    if not isinstance(said, dict):
        return None
    rows = cast(dict[str, object], said)
    found = {key: value for key, value in rows.items() if isinstance(value, str)}
    return found if len(found) == len(rows) else None


def _answer(
    config: paths.HarnessPaths, have: Mapping[str, str], add: Mapping[str, str]
) -> tuple[Row, bytes]:
    said: Row = {"added": _add(config, add)} if add else {}
    store = stores.machine_store(config)
    fit, stay = _fit(config, store)
    sends, data = list[str](), bytearray()
    lacks = [one for one in fit if have.get(one.rel) != one.sha]
    if lacks:
        with folders.opened(store) as top:
            for one in lacks:
                if data and len(data) + one.size > MOST:
                    break
                file = folders.read(top, one.rel, most=store.rules.max_note_bytes)
                if not file or file.sha != one.sha:
                    raise No("somebody is just changing its notes")
                data += file.data
                sends.append(one.rel)
    said |= {"at": time.time(), "notes": [[*one] for one in fit], "sends": sends}
    said |= {"stay": stay, "more": len(sends) < len(lacks), "of": digest([*fit])}
    return said, bytes(data)


def _fit(config: paths.HarnessPaths, store: stores.Store) -> tuple[list[_Note], int]:
    """The notes that go to every machine, and how many stay. One with a line that looks like a credential stays: here that
    line is only left out of answers, and there the whole file would lie."""
    screen = sharing.Screen(config)
    looked = ask.look(config, store, screen=screen)
    if not looked.steady:
        raise No("somebody is just changing its notes")
    if screen.no_list:
        raise No("it has no private list to screen them with")
    fit = [
        _Note(one.rel, one.sha, one.size, one.at, one.retired_at)
        for one in looked.notes
        if one.whole and one.size <= MOST and not one.hidden and _plain(one.rel)
    ]
    return fit, len(looked.notes) - len(fit) + looked.withheld + looked.unreadable


def _plain(rel: str) -> bool:
    """A name that `harness memory add` gives. Nothing else is written on another machine."""
    with suppress(HarnessError):
        return (
            rel.endswith(".md")
            and bool(paths.safe_name(rel.removesuffix(".md"), what="note"))
            and rel != notes.INDEX_NAME
            and not notes.credential_named(rel)
        )
    return False


def _add(config: paths.HarnessPaths, said: Mapping[str, str]) -> Row:
    """Record what another machine has sent. Its answer names no word of the list, and not which of its lines it was."""
    draft, replaces = write.Draft(*(said[key] for key in _DRAFT)), said["replaces"]
    config.ensure_state_dir(stores.machine_store(config).folder)
    store = stores.machine_store(config)
    try:
        written = write.add(config, store, draft, replaces=replaces)
    except HarnessError as exc:
        if exc.code == "memory_note_exists" and write.recorded(
            config, store, draft, replaces
        ):
            return {"name": f"{draft.name}.md", "again": True}
        if exc.code == "memory_private_list_required":
            raise No("it has no private list to screen it with") from None
        shown = {key: exc.detail[key] for key in ("in", "line") if key in exc.detail}
        return {"code": exc.code, "detail": shown}
    return {
        "name": written.path.name,
        "replaced": written.replaced.name if written.replaced else "",
        "confirmed": written.confirmed,
        "beside": [*written.beside],
    }


def reached(config: paths.HarnessPaths) -> tuple[list[tuple[str, str]], int]:
    """At the place: each machine that gets the notes and whether it has all of them as they are now, and how many notes go
    to nobody."""
    kept, stay = shared.kept(config, "notes.json"), 0
    try:
        fit, stay = _fit(config, stores.machine_store(config))
        now = digest([*fit])
    except No:
        now = ""
    me, out = neighbours.name_here(config.state), list[tuple[str, str]]()
    for name in sorted(machines.load(config).keys() - {me}):
        row = kept.get(name)
        if not row:
            out.append((name, "has not asked yet"))
            continue
        whole = row["of"] == now and not row["more"]
        what = "has all of them" if whole else "has an earlier state"
        out.append((name, f"{what}, {neighbours.since(time.time() - row['at'])} ago"))
    return out, stay


# --- on every other machine -------------------------------------------------------------------------------------------


def due(config: paths.HarnessPaths, place: Place) -> None:
    """Ask again if it is time. How it went stands in `said.json`, and `harness memory` shows it."""
    if 0 <= time.time() - stores.copied(config).get("tried", 0) < EVERY_S:
        return
    with suppress(No, HarnessError, OSError):
        # As much as anybody will ever have. A place that always says that there is more ends here too.
        for _ in range(20):
            if not visit(config, place, wait=0)["more"]:
                break


def send(
    config: paths.HarnessPaths, place: Place, draft: write.Draft, replaces: str
) -> Row:
    """Have the place record a note. Returns what it says of it. Raises `No` if it does not answer: then nobody knows whether
    it has the note, and the same draft can be sent again."""
    folder = stores.copy_folder(config)
    if replaces.startswith("/") and Path(replaces).parent == folder:
        replaces = Path(replaces).name
    said = {key: getattr(draft, key) for key in _DRAFT} | {"replaces": replaces}
    added = cast(Row, visit(config, place, wait=WAIT_S, add=said)["added"])
    if code := added.get("code"):
        raise HarnessError(code, detail=added["detail"])
    return added


def visit(
    config: paths.HarnessPaths, place: Place, *, wait: float, add: Row | None = None
) -> Row:
    """Ask the place which notes hold, and make the copy say the same. With `add` it records that one first."""
    folder = config.ensure_state_dir(stores.copy_folder(config))
    with files.exclusive_lock(folder.parent / "visit.lock", timeout_s=wait):
        try:
            try:
                return _visit(config, place, add)
            except Again:
                # The place has only now left on this machine by what it is known.
                return _visit(config, place, add)
        except (No, HarnessError, OSError) as exc:
            why = shared.plain(exc) if isinstance(exc, No) else _kind(exc)
            # Beside what is said now: a visit that was cut off has perhaps written half of the new notes.
            row = {"from": place.name, "tried": time.time(), "why": why}
            _write(folder, {**stores.copied(config), **row})
            raise


def _visit(config: paths.HarnessPaths, place: Place, add: Row | None) -> Row:
    store = stores.copy_store(config)
    have = _have(store)
    with line_to(place, "notes") as line:
        question = {"v": VERSION, "have": have, "add": add}
        said = _checked(heard(line, config, place, question), bool(add))
        _keep(store, stores.copied(config), have, said, _brought(line, said), place)
        assert line.stdin and line.stdout
        # If this is not heard any more, the place only believes that something is still missing here.
        with suppress(No, BrokenPipeError):
            shared.say(line.stdin.fileno(), {"kept": True})
            shared.hear(line.stdout.fileno())
        return said


def _checked(said: Row, added: bool) -> Row:
    """The answer, if all of it has the form that `_answer` and `_add` write."""
    try:
        found = {one.rel: one for one in (_Note(*row) for row in said["notes"])}
        for one in found.values():
            numbers = (
                one.size,
                one.at,
                *([] if one.retired is None else [one.retired]),
            )
            good = _plain(one.rel) and _SHA.fullmatch(one.sha) and one.size <= MOST
            if not good or any(type(x) is not int or x < 0 for x in numbers):
                raise ValueError
        sends = [found[rel] for rel in said["sends"]]
        row = {"notes": found, "sends": sends, "at": float(said["at"])}
        row |= {"stay": int(said["stay"]), "more": bool(said["more"])}
        return row | ({"added": _outcome(said["added"])} if added else {})
    except KeyError, TypeError, ValueError, AttributeError:
        raise No("its answer can't be read") from None


def _outcome(said: Row) -> Row:
    """What has become of the note that was sent."""
    if code := said.get("code"):
        where: Row = said["detail"]
        shown = {"in": shared.plain(where["in"])} if "in" in where else {}
        shown |= {"line": int(where["line"])} if "line" in where else {}
        if not _CODE.fullmatch(code):
            raise ValueError
        return {"code": code, "detail": shown}
    names = [
        said["name"],
        *said.get("beside", ()),
        *filter(None, [said.get("replaced")]),
    ]
    if not all(map(_plain, names)):
        raise ValueError
    row = {"name": said["name"], "again": bool(said.get("again"))}
    row |= {"replaced": said.get("replaced", ""), "beside": [*said.get("beside", ())]}
    return row | {"confirmed": bool(said.get("confirmed", True))}


def _kind(exc: HarnessError | OSError) -> str:
    kind = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    return f"they can't be kept here ({kind})"


def _write(folder: Path, said: Row) -> None:
    files.atomic_write(folder.parent / "said.json", json.dumps(said).encode())


def _have(store: stores.Store) -> dict[str, str]:
    """What really lies here, whoever has written it."""
    found: dict[str, str] = {}
    with folders.opened(store) as top:
        for rel in filter(_plain, folders.listing(top).notes):
            with suppress(OSError):
                if file := folders.read(top, rel, most=0):
                    found[rel] = file.sha
    return found


def _brought(line: subprocess.Popen[bytes], said: Row) -> dict[str, bytes]:
    """The notes that are new here. They come right after the answer, one after another."""
    assert line.stdout
    late = threading.Timer(LIMIT_S, finish_group, (line,))
    late.start()
    sends: list[_Note] = said["sends"]
    try:
        data = {one.rel: _exactly(line.stdout.fileno(), one.size) for one in sends}
    finally:
        late.cancel()
    if any(folders.sha256(data[one.rel]) != one.sha for one in sends):
        raise No("what came is not what it has screened")
    return data


def _exactly(fd: int, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        if not (some := os.read(fd, min(size - len(data), 1 << 20))):
            raise No("the line broke off")
        data += some
    return bytes(data)


def _keep(
    store: stores.Store,
    last: Row,
    have: Mapping[str, str],
    said: Row,
    data: Mapping[str, bytes],
    place: Place,
) -> None:
    """Make the copy say what the place says. Somebody can read it all the while, and the machine can stop at any point. So
    first both states count, and in the end only the new one."""
    vouched = {*last.get("notes", {}).items(), *last.get("before", {}).items()}
    before = {rel: sha for rel, sha in have.items() if (rel, sha) in vouched}
    there: dict[str, _Note] = said["notes"]
    new = {
        rel: one.sha
        for rel, one in there.items()
        if rel in data or have.get(rel) == one.sha
    }
    now = time.time()
    row = {"from": place.name, "at": now, "tried": now, "why": ""}
    row |= {"screened": said["at"]}
    row |= {"notes": new, "stay": said["stay"]}
    _write(store.folder, {**row, "before": before})
    for rel, text in data.items():
        files.atomic_write(store.folder / rel, text)
        os.utime(store.folder / rel, ns=(there[rel].at, there[rel].at))
    for rel in before.keys() - new.keys():
        # harness: allow-private-unlink The harness's own copy of a note, which the place has taken back.
        (store.folder / rel).unlink(missing_ok=True)
    with folders.opened(store) as top:
        marks = folders.listing(top).marks
    # What was here and is not any more needs no mark either.
    stale = [one for one in before.items() if new.get(one[0]) != one[1]]
    gone = [(rel, sha) for rel, sha in new.items() if there[rel].retired is None]
    for rel, sha in (*stale, *gone):
        if retire.mark(rel, sha) in marks:
            # harness: allow-loop-io the few notes that somebody has just taken back
            retire.take(store, rel, sha)
    for rel, sha in new.items():
        at, mark = there[rel].retired, retire.mark(rel, sha)
        if at is not None and mark not in marks:
            # harness: allow-loop-io the few notes that somebody has just retired
            retire.put(store, rel, sha)
            os.utime(store.folder / folders.AREA / folders.MARKS / mark, ns=(at, at))
    _write(store.folder, row)
