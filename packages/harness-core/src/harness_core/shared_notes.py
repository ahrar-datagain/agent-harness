"""The machine-wide notes of all machines are kept at the shared place, and every other machine has a copy.

Only the place has the private list, so it screens: each note when it is written, and all of them each time a machine asks.
What passes goes there as it is, with its number. The list itself never does, and no answer says a word of it.

A copy is a folder like the one it comes from, with the marks of what is retired. So it is read by the same rules, and what
is replaced or retired there is so here. `said.json` beside it says which notes the place has vouched for and when. Only
that makes a file a note: one that somebody changes here is not shown, and the next visit brings it back.

It is never changed piece by piece. All that comes is collected first, a new folder is made of it, and `said.json` names that
one from then on. So whoever asks gets one whole state, whatever breaks off and whenever.

Whether a note was recorded, and what became of the one that it replaces, is read from the finished copy, where everybody else
here will read it too. So the first answer, a second one after a break, and `find` all say the same.

The process that sends the commits asks every few minutes while an agent works. Nobody waits for it, but for whoever records a
note.

Neither end takes what the other one says as it comes. What has not the form that is written here is refused as a whole.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from secrets import token_hex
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
"""So many bytes of notes go in one answer. Whoever asks goes on asking until it has all of them."""
KEPT_S: Final = 600.0
"""How long a state stays after the next one has come. Somebody may still be reading it, and that takes seconds."""
_NEXT: Final = "next"
"""The texts that have come for the next state, each under its number. After a break they need not come again."""
_STATE: Final = "state-"
_DRAFT: Final = ("name", "description", "type", "body")
_OLD: Final = ("replaces", "seen")
"""The note that it takes over from, and the number of the text that its writer has seen of that one."""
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
    if kept and who and "of" in said:
        # Only now it is sure that they lie there.
        row: files.JSON = {"at": time.time(), "of": said["of"]}
        shared.change(config, "notes.json", lambda known: {**known, who: row})
        shared.say(1, {"noted": True})
    return 0


def _question(asked: Row) -> tuple[set[str], dict[str, str]]:
    """The numbers of the texts that the other machine has, and the note that it wants to have recorded, if any."""
    have, add = _texts(asked.get("have")), cast(object, asked.get("add"))
    if have is None or add is not None and not isinstance(add, dict):
        raise No("the question can't be read")
    draft = cast(dict[str, object], add or {})
    said = _texts([*draft.values()])
    if said is None or draft and draft.keys() != {*_DRAFT, *_OLD}:
        raise No("the question can't be read")
    return {*have}, dict(zip(draft, said, strict=True))


def _texts(said: object) -> list[str] | None:
    if not isinstance(said, list):
        return None
    rows = cast(list[object], said)
    found = [one for one in rows if isinstance(one, str)]
    return found if len(found) == len(rows) else None


def _answer(
    config: paths.HarnessPaths, have: Collection[str], add: Mapping[str, str]
) -> tuple[Row, bytes]:
    said: Row = {"added": _add(config, add)} if add else {}
    store, screen = stores.machine_store(config), sharing.Screen(config)
    fit, stay = _fit(ask.look(config, store, screen=screen), screen)
    sends, data = list[str](), bytearray()
    lacks = [one for one in fit if one.sha not in have]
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


def _fit(looked: ask.Folder, screen: sharing.Screen) -> tuple[list[_Note], int]:
    """The notes that go to every machine, and how many stay. One with a line that looks like a credential stays: here that
    line is only left out of answers, and there the whole file would lie."""
    if not looked.steady:
        raise No("somebody is just changing its notes")
    if screen.no_list:
        raise No("it has no private list to screen them with")
    fit = [
        _Note(one.rel, one.sha, one.size, one.at, one.retired_at)
        for one in looked.notes
        if one.whole and one.size <= MOST and not one.hidden and _plain(one.rel)
    ]
    # On some machines two names that differ only in capital letters are one file. Then the first one goes.
    names = {one.rel.lower(): one for one in reversed(fit)}
    fit = [one for one in fit if names[one.rel.lower()] is one]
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
    """Record what another machine has sent, if it is one of those that go to every machine. The answer names no word of the
    list, and not which of its lines it was."""
    draft = write.Draft(*(said[key] for key in _DRAFT))
    config.ensure_state_dir(stores.machine_store(config).folder)
    store = stores.machine_store(config)
    done = {"name": f"{draft.name}.md", "again": False}
    try:
        if write.recorded(config, store, draft, said["replaces"]):
            return {**done, "again": True}
        write.ready(draft, store.rules)
        replaces, seen = (said[key] for key in _OLD)
        write.add(config, store, draft, replaces=replaces, seen=seen)
    except HarnessError as exc:
        if exc.code == "memory_private_list_required":
            raise No("it has no private list to screen it with") from None
        if not exc.code.startswith("memory_"):
            raise  # Its detail can be about the list.
        shown = {key: exc.detail[key] for key in ("in", "line") if key in exc.detail}
        return {"code": exc.code, "detail": shown}
    return done


def reached(
    config: paths.HarnessPaths, looked: ask.Folder, screen: sharing.Screen
) -> tuple[list[tuple[str, str]], int]:
    """At the place: each machine that gets the notes and whether it has all of them as they are now, and how many notes go
    to nobody."""
    kept, stay = shared.kept(config, "notes.json"), 0
    try:
        fit, stay = _fit(looked, screen)
        now = digest([*fit])
    except No:
        now = ""
    me, out = neighbours.name_here(config.state), list[tuple[str, str]]()
    for name in sorted(machines.load(config).keys() - {me}):
        row = kept.get(name)
        if not row:
            out.append((name, "has not asked yet"))
            continue
        what = "has all of them" if row["of"] == now else "has an earlier state"
        out.append((name, f"{what}, {neighbours.since(time.time() - row['at'])} ago"))
    return out, stay


# --- on every other machine -------------------------------------------------------------------------------------------


def due(config: paths.HarnessPaths, place: Place) -> None:
    """Ask again if it is time. How it went stands in `said.json`, and `harness memory` shows it."""
    if 0 <= time.time() - stores.copied(config).get("tried", 0) < EVERY_S:
        return
    with suppress(No, HarnessError, OSError):
        visit(config, place, wait=0)


def send(
    config: paths.HarnessPaths, place: Place, draft: write.Draft, replaces: str
) -> tuple[write.Written, bool]:
    """Have the place record a note. Returns what has become of it, and whether it was recorded already. Raises `No` if the
    place does not answer: then nobody knows whether it has the note, and the same draft can be sent again."""
    old = dict.fromkeys(_OLD, "")
    if replaces:
        try:
            rel, file = retire.inside(config, stores.copy_store(config), replaces)
        except HarnessError:
            # It may have come there since the last visit. Nobody replaces what this machine has never had.
            visit(config, place, wait=WAIT_S)
            rel, file = retire.inside(config, stores.copy_store(config), replaces)
        old = {"replaces": rel, "seen": file.sha}
    said = {key: getattr(draft, key) for key in _DRAFT} | old
    added = cast(Row, visit(config, place, wait=WAIT_S, add=said)["added"])
    if code := added.get("code"):
        raise HarnessError(code, detail=added["detail"])
    name, store = added["name"], stores.copy_store(config)
    if not store.origin or all(rel != name for rel, _ in store.origin.vouched):
        raise HarnessError("memory_note_withheld", detail={"machine": place.name})
    return write.outcome(config, store, name, bool(replaces)), added["again"]


def visit(
    config: paths.HarnessPaths, place: Place, *, wait: float, add: Row | None = None
) -> Row:
    """Ask the place which notes hold, and make the copy say the same. With `add` it records that one first."""
    top = config.ensure_state_dir(stores.copy_folder(config).parent)
    with files.exclusive_lock(top / "visit.lock", timeout_s=wait):
        try:
            try:
                return _visit(config, top, place, add)
            except Again:
                # The place has only now left on this machine by what it is known.
                return _visit(config, top, place, add)
        except (No, HarnessError, OSError) as exc:
            why = shared.plain(exc) if isinstance(exc, No) else _kind(exc)
            row = {"tried": time.time(), "why": why}
            _write(top, {"from": place.name, **stores.copied(config), **row})
            raise


def _visit(config: paths.HarnessPaths, top: Path, place: Place, add: Row | None) -> Row:
    here = _here(stores.copy_store(config))
    coming = config.ensure_state_dir(top / _NEXT)
    texts = {sha: path for path, sha, _ in here.values()} | _came(coming)
    added: Row = {}
    while True:
        with line_to(place, "notes") as line:
            question = {"v": VERSION, "have": sorted(texts), "add": add}
            said = _checked(heard(line, config, place, question), bool(add))
            new = _bring(line, said["sends"], coming)
            if said["more"] and new.keys() <= texts.keys():
                raise No("it says that there is more, and sends nothing new")
            texts |= new
            added |= said.get("added", {})
            if said["more"]:
                add = None
                continue
            if any(one.sha not in texts for one in said["notes"].values()):
                raise No("it has not sent all that it says it has")
            _switch(config, top, here, said, texts, place)
            assert line.stdin and line.stdout
            # If this is not heard any more, the place only believes that something is still missing here.
            with suppress(No, BrokenPipeError):
                shared.say(line.stdin.fileno(), {"kept": True})
                shared.hear(line.stdout.fileno())
            return said | {"added": added}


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
    """Whether the note that was sent is there now, or why not."""
    if code := said.get("code"):
        where: Row = said["detail"]
        shown = {"in": shared.plain(where["in"])} if "in" in where else {}
        shown |= {"line": int(where["line"])} if "line" in where else {}
        if not _CODE.fullmatch(code):
            raise ValueError
        return {"code": code, "detail": shown}
    if not _plain(said["name"]):
        raise ValueError
    return {"name": said["name"], "again": bool(said["again"])}


def _kind(exc: HarnessError | OSError) -> str:
    kind = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    return f"they can't be kept here ({kind})"


def _write(top: Path, said: Row) -> None:
    files.atomic_write(top / "said.json", json.dumps(said).encode())


def _here(store: stores.Store) -> dict[str, tuple[Path, str, int]]:
    """What really lies in the copy, whoever has written it: where, the number of its text and its time."""
    found: dict[str, tuple[Path, str, int]] = {}
    if store.present:
        with folders.opened(store) as top:
            for rel in filter(_plain, folders.listing(top).notes):
                with suppress(OSError):
                    if file := folders.read(top, rel, most=0):
                        at = file.info.st_mtime_ns
                        found[rel] = store.folder / rel, file.sha, at
    return found


def _came(coming: Path) -> dict[str, Path]:
    """What an earlier visit has brought before it was cut off."""
    found: dict[str, Path] = {}
    for file in coming.iterdir():
        if folders.sha256(file.read_bytes()) == file.name:
            found[file.name] = file
        else:
            # harness: allow-private-unlink A part of a text that the harness itself was just writing.
            file.unlink()
    return found


def _bring(
    line: subprocess.Popen[bytes], sends: Sequence[_Note], coming: Path
) -> dict[str, Path]:
    """The texts that are new here. They come right after the answer, one after another."""
    assert line.stdout
    late = threading.Timer(LIMIT_S, finish_group, (line,))
    late.start()
    found: dict[str, Path] = {}
    try:
        for one in sends:
            data = _exactly(line.stdout.fileno(), one.size)
            if folders.sha256(data) != one.sha:
                raise No("what came is not what it has screened")
            found[one.sha] = coming / one.sha
            files.atomic_write(found[one.sha], data, durable=False)
    finally:
        late.cancel()
    return found


def _exactly(fd: int, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        if not (some := os.read(fd, min(size - len(data), 1 << 20))):
            raise No("the line broke off")
        data += some
    return bytes(data)


def _switch(
    config: paths.HarnessPaths,
    top: Path,
    here: Mapping[str, tuple[Path, str, int]],
    said: Row,
    texts: Mapping[str, Path],
    place: Place,
) -> None:
    """Make the copy say what the place says, in one step. Whatever breaks off before that has changed nothing for anybody."""
    last, now = stores.copied(config), time.time()
    there: dict[str, _Note] = said["notes"]
    row: Row = {"from": place.name, "at": now, "tried": now, "why": ""}
    row |= {"screened": said["at"], "stay": said["stay"]}
    row |= {"notes": [[*one] for one in there.values()], "in": last.get("in", "")}
    was = top / row["in"] if row["in"] else None
    if not was or last["notes"] != row["notes"] or not _is_so(was, there, here):
        new = config.ensure_state_dir(top / f"{_STATE}{token_hex(8)}")
        _make(new, was, {rel for rel, *_ in last.get("notes", ())}, there, here, texts)
        row["in"] = new.name
        if was and was.is_dir():
            # From now on it counts how long nobody new has come to it.
            os.utime(was)
    _write(top, row)
    _point(stores.copy_folder(config), row["in"])
    _tidy(top, row["in"], now)


def _marks(there: Mapping[str, _Note]) -> dict[str, int]:
    return {
        retire.mark(one.rel, one.sha): one.retired
        for one in there.values()
        if one.retired is not None
    }


def _is_so(
    folder: Path,
    there: Mapping[str, _Note],
    here: Mapping[str, tuple[Path, str, int]],
) -> bool:
    """Whether the copy lies there as it should. Somebody can have changed it."""
    if any(here.get(rel, ("",))[1:] != (one.sha, one.at) for rel, one in there.items()):
        return False
    with files.open_dir_below(folder, base=folder) as opened:
        return opened is not None and folders.listing(opened).marks == _marks(there)


def _make(
    new: Path,
    was: Path | None,
    ours: Collection[str],
    there: Mapping[str, _Note],
    here: Mapping[str, tuple[Path, str, int]],
    texts: Mapping[str, Path],
) -> None:
    """A folder with these notes and marks. Nobody looks into it yet."""
    for rel, one in there.items():
        path, sha, at = here.get(rel, (None, "", 0))
        if path and (sha, at) == (one.sha, one.at):
            os.link(path, new / rel)
        else:
            files.atomic_write(new / rel, texts[one.sha].read_bytes())
            os.utime(new / rel, ns=(one.at, one.at))
    # What somebody has put there is no note, and not ours to delete.
    for entry in os.scandir(was) if was and was.is_dir() else ():
        if entry.is_file(follow_symlinks=False) and entry.name not in ours:
            with suppress(FileExistsError):
                os.link(entry.path, new / entry.name)
    with (
        files.open_dir_below(new, base=new) as opened,
        folders.marks(cast(int, opened)) as where,
    ):
        for mark, at in _marks(there).items():
            os.close(os.open(mark, os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=where))
            os.utime(mark, ns=(at, at), dir_fd=where)
        os.fsync(where)
        os.fsync(cast(int, opened))


def _point(link: Path, state: str) -> None:
    """Lead the path that people know to this state. A text that somebody has read about there can still be opened."""
    with suppress(OSError):
        if os.readlink(link) == state:
            return
    temp = link.with_name(f"{_STATE}{token_hex(8)}")
    os.symlink(state, temp)
    os.replace(temp, link)


def _tidy(top: Path, state: str, now: float) -> None:
    """Take away what nobody can be reading any more, and at once what the place has taken back: that can be a name which may
    not lie here."""
    for text in (top / _NEXT).iterdir():
        # harness: allow-private-unlink The text lies in the copy by now.
        text.unlink()
    names = {one.name for one in (top / state).iterdir()}
    for left in top.glob(f"{_STATE}*"):
        for one in () if left.is_symlink() else left.iterdir():
            if one.name not in names and not one.is_dir():
                # harness: allow-private-unlink A note of the harness's own copy. All else that lay there is in the new state.
                one.unlink()
        if left.name == state or now - left.lstat().st_mtime < KEPT_S:
            continue
        if left.is_dir() and any(
            one.is_dir() and one.name != folders.AREA for one in left.iterdir()
        ):
            # The harness makes no other folder there.
            continue
        if left.is_symlink():
            # harness: allow-private-unlink A link of the harness that was not put in its place.
            left.unlink()
        else:
            shutil.rmtree(left)
