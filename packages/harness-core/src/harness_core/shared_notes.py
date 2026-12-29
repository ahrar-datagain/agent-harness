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
WAIT_S: Final = 60.0
LIMIT_S: Final = 120
MOST: Final = 16 << 20
KEPT_S: Final = 600.0
_NEXT: Final = "next"
_STATE: Final = "state-"
_DRAFT: Final = ("name", "description", "type", "body")
_OLD: Final = ("replaces", "seen")
_RETIRES: Final = ("name", "seen", "back", "by", "environment", "thread", "why")
_SHA: Final = re.compile(r"[0-9a-f]{64}")
_CODE: Final = re.compile(r"[a-z]+(_[a-z]+)+")


class Nothing(No):
    pass


class _Note(NamedTuple):
    rel: str
    sha: str
    size: int
    at: int
    retired: int | None


def give(config: paths.HarnessPaths) -> int:
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(LIMIT_S)
    who, data = "", b""
    try:
        asked = shared.hear(0)
        if asked.get("v") != VERSION:
            raise No("its harness has another version of this")
        who = shared.caller(config, asked)
        said, data = _answer(config, who, *_question(asked))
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
        row: files.JSON = {"at": time.time(), "of": said["of"]}
        shared.change(config, "notes.json", lambda known: {**known, who: row})
        shared.say(1, {"noted": True})
    return 0


def _question(asked: Row) -> tuple[set[str], dict[str, str], dict[str, str]]:
    have = _texts(asked.get("have"))
    if have is None:
        raise No("the question can't be read")
    add = _form(asked.get("add"), (*_DRAFT, *_OLD))
    return {*have}, add, _form(asked.get("retire"), _RETIRES)


def _form(said: object, keys: Collection[str]) -> dict[str, str]:
    if said is None:
        return {}
    rows = cast(dict[str, object], said) if isinstance(said, dict) else {}
    texts = _texts([*rows.values()])
    if texts is None or rows.keys() != {*keys}:
        raise No("the question can't be read")
    return dict(zip(rows, texts, strict=True))


def _texts(said: object) -> list[str] | None:
    if not isinstance(said, list):
        return None
    rows = cast(list[object], said)
    found = [one for one in rows if isinstance(one, str)]
    return found if len(found) == len(rows) else None


def _answer(
    config: paths.HarnessPaths,
    who: str,
    have: Collection[str],
    add: Mapping[str, str],
    retires: Mapping[str, str],
) -> tuple[Row, bytes]:
    said: Row = {"added": _add(config, add)} if add else {}
    if retires:
        said["retired"] = _retire(config, who, retires)
    store, screen = stores.machine_store(config), sharing.Screen(config)
    fit, marks, stay = goes = _fit(ask.look(config, store, screen=screen), screen)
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
    said |= {"marks": {rel: one._asdict() for rel, one in marks.items()}}
    said |= {"stay": stay, "more": len(sends) < len(lacks), "of": goes.number}
    return said, bytes(data)


class _Goes(NamedTuple):
    notes: list[_Note]
    marks: dict[str, retire.Record]
    stay: int

    @property
    def number(self) -> str:
        return digest([self.notes, sorted(self.marks.items())])


def _fit(looked: ask.Folder, screen: sharing.Screen) -> _Goes:
    if not looked.steady:
        raise No("somebody is just changing its notes")
    if screen.no_list:
        raise No("it has no private list to screen them with")
    fit = [
        _Note(one.rel, one.sha, one.size, one.at, one.retired_at)
        for one in looked.notes
        if one.whole and one.size <= MOST and not one.hidden and _plain(one.rel)
    ]
    names = {one.rel.lower(): one for one in reversed(fit)}
    fit = [one for one in fit if names[one.rel.lower()] is one]
    gone = {one.rel for one in fit if one.retired is not None}
    marks = {one.rel: one.record for one in looked.notes if one.rel in gone}
    stay = len(looked.notes) - len(fit) + looked.withheld + looked.unreadable
    return _Goes(fit, marks, stay)


def _plain(rel: str) -> bool:
    with suppress(HarnessError):
        return (
            rel.endswith(".md")
            and bool(paths.safe_name(rel.removesuffix(".md"), what="note"))
            and rel != notes.INDEX_NAME
            and not notes.credential_named(rel)
        )
    return False


def _add(config: paths.HarnessPaths, said: Mapping[str, str]) -> Row:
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
        return _refused(exc)
    return done


def _refused(exc: HarnessError) -> Row:
    if exc.code == "memory_private_list_required":
        raise No("it has no private list to screen it with") from None
    if not exc.code.startswith("memory_"):
        raise exc
    shown = {key: exc.detail[key] for key in ("in", "line") if key in exc.detail}
    return {"code": exc.code, "detail": shown}


def _retire(config: paths.HarnessPaths, who: str, said: Mapping[str, str]) -> Row:
    store = stores.machine_store(config)
    try:
        stores.usable(store)
        rel, file = retire.inside(config, store, said["name"])
        if file.sha != said["seen"]:
            raise HarnessError("memory_note_changed")
        if said["back"]:
            return {"changed": retire.take(store, rel, file.sha)}
        why = reason(config, said["why"])
        record = retire.record({**said, "machine": who, "why": why})
        if record is None:
            raise No("the question can't be read")
        return {"changed": retire.put(store, rel, file.sha, record)}
    except HarnessError as exc:
        return _refused(exc)


def reason(config: paths.HarnessPaths, why: str) -> str:
    rules = sharing.rules(config)
    if rules is None:
        raise HarnessError("memory_private_list_required")
    if sharing.named(rules, retire.reason(why)):
        raise HarnessError("memory_reason_not_shareable")
    return why


def reached(
    config: paths.HarnessPaths, looked: ask.Folder, screen: sharing.Screen
) -> tuple[list[tuple[str, str]], int]:
    kept, stay = shared.kept(config, "notes.json"), 0
    try:
        goes = _fit(looked, screen)
        now, stay = goes.number, goes.stay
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


def due(config: paths.HarnessPaths, place: Place) -> None:
    if 0 <= time.time() - stores.copied(config).get("tried", 0) < EVERY_S:
        return
    with suppress(No, HarnessError, OSError):
        visit(config, place, wait=0)


def known(config: paths.HarnessPaths, place: Place, given: str) -> tuple[str, str]:
    try:
        rel, file = retire.inside(config, stores.copy_store(config), given)
    except HarnessError:
        fresh(config, place)
        rel, file = retire.inside(config, stores.copy_store(config), given)
    return rel, file.sha


def send(
    config: paths.HarnessPaths,
    place: Place,
    draft: write.Draft,
    replaces: str = "",
    seen: str = "",
) -> tuple[write.Written, bool]:
    said = {key: getattr(draft, key) for key in _DRAFT}
    said |= {"replaces": replaces, "seen": seen}
    added = cast(Row, visit(config, place, wait=WAIT_S, add=said)["added"])
    if code := added.get("code"):
        raise HarnessError(code, detail=added["detail"])
    name, store = added["name"], stores.copy_store(config)
    if not store.origin or all(rel != name for rel, _ in store.origin.vouched):
        raise HarnessError("memory_note_withheld", detail={"machine": place.name})
    return write.outcome(config, store, name, bool(replaces)), added["again"]


def fresh(config: paths.HarnessPaths, place: Place) -> None:
    try:
        visit(config, place, wait=WAIT_S)
    except No as no:
        raise Nothing(str(no)) from None


def retire_there(
    config: paths.HarnessPaths,
    place: Place,
    rel: str,
    sha: str,
    said: retire.Record,
    *,
    back: bool,
) -> bool:
    fresh(config, place)
    origin = stores.copy_store(config).origin
    if not origin or (rel, sha) not in origin.vouched:
        raise HarnessError("memory_note_changed")
    form = said._asdict() | {"name": rel, "seen": sha, "back": "yes" if back else ""}
    asks = {key: form[key] for key in _RETIRES}
    done: Row | None = visit(config, place, wait=WAIT_S, retires=asks)["retired"]
    if done is None:
        raise HarnessError("memory_place_too_old", detail={"machine": place.name})
    if code := done.get("code"):
        raise HarnessError(code, detail=done["detail"])
    return done["changed"]


def visit(
    config: paths.HarnessPaths,
    place: Place,
    *,
    wait: float,
    add: Row | None = None,
    retires: Row | None = None,
) -> Row:
    top = config.ensure_state_dir(stores.copy_folder(config).parent)
    asks = {"add": add, "retire": retires}
    with files.exclusive_lock(top / "visit.lock", timeout_s=wait):
        try:
            try:
                return _visit(config, top, place, asks)
            except Again:
                return _visit(config, top, place, asks)
        except (No, HarnessError, OSError) as exc:
            why = shared.plain(exc) if isinstance(exc, No) else _kind(exc)
            row = {"tried": time.time(), "why": why}
            _write(top, {"from": place.name, **stores.copied(config), **row})
            raise


def _visit(
    config: paths.HarnessPaths, top: Path, place: Place, asks: Mapping[str, Row | None]
) -> Row:
    here = _here(stores.copy_store(config))
    coming = config.ensure_state_dir(top / _NEXT)
    texts = {sha: path for path, sha, _ in here.values()} | _came(coming)
    done: Row = {"added": {}, "retired": None}
    while True:
        with line_to(place, "notes") as line:
            question = {"v": VERSION, "have": sorted(texts), **asks}
            said = _checked(heard(line, config, place, question), asks)
            new = _bring(line, said["sends"], coming)
            if said["more"] and new.keys() <= texts.keys():
                raise No("it says that there is more, and sends nothing new")
            texts |= new
            done |= {key: said[key] for key in done.keys() & said.keys()}
            if said["more"]:
                asks = {}
                continue
            if any(one.sha not in texts for one in said["notes"].values()):
                raise No("it has not sent all that it says it has")
            _switch(config, top, here, said, texts, place)
            assert line.stdin and line.stdout
            with suppress(No, BrokenPipeError):
                shared.say(line.stdin.fileno(), {"kept": True})
                shared.hear(line.stdout.fileno())
            return said | done


def _checked(said: Row, asks: Mapping[str, Row | None]) -> Row:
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
        row: Row = {"notes": found, "sends": sends, "at": float(said["at"])}
        row |= {"stay": int(said["stay"]), "more": bool(said["more"])}
        marks = {rel: retire.record(x) for rel, x in said.get("marks", {}).items()}
        if None in marks.values() or not marks.keys() <= found.keys():
            raise ValueError
        row["marks"] = marks
        if asks.get("add"):
            row["added"] = _outcome(said["added"])
        if asks.get("retire") and "retired" in said:
            row["retired"] = _outcome(said["retired"])
        return row
    except KeyError, TypeError, ValueError, AttributeError:
        raise No("its answer can't be read") from None


def _outcome(said: Row) -> Row:
    if code := said.get("code"):
        where: Row = said["detail"]
        shown = {"in": shared.plain(where["in"])} if "in" in where else {}
        shown |= {"line": int(where["line"])} if "line" in where else {}
        if not _CODE.fullmatch(code):
            raise ValueError
        return {"code": code, "detail": shown}
    if "changed" in said:
        return {"changed": bool(said["changed"])}
    if not _plain(said["name"]):
        raise ValueError
    return {"name": said["name"], "again": bool(said["again"])}


def _kind(exc: HarnessError | OSError) -> str:
    kind = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    return f"they can't be kept here ({kind})"


def _write(top: Path, said: Row) -> None:
    files.atomic_write(top / "said.json", json.dumps(said).encode())


def _here(store: stores.Store) -> dict[str, tuple[Path, str, int]]:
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
    found: dict[str, Path] = {}
    for file in coming.iterdir():
        if folders.sha256(file.read_bytes()) == file.name:
            found[file.name] = file
        else:
            file.unlink()
    return found


def _bring(
    line: subprocess.Popen[bytes], sends: Sequence[_Note], coming: Path
) -> dict[str, Path]:
    assert line.stdout
    late = threading.Timer(LIMIT_S, finish_group, (line,))
    late.start()
    found: dict[str, Path] = {}
    try:
        for one in sends:
            data = shared.exactly(line.stdout.fileno(), one.size)
            if folders.sha256(data) != one.sha:
                raise No("what came is not what it has screened")
            found[one.sha] = coming / one.sha
            files.atomic_write(found[one.sha], data, durable=False)
    finally:
        late.cancel()
    return found


def _switch(
    config: paths.HarnessPaths,
    top: Path,
    here: Mapping[str, tuple[Path, str, int]],
    said: Row,
    texts: Mapping[str, Path],
    place: Place,
) -> None:
    last, now = stores.copied(config), time.time()
    there: dict[str, _Note] = said["notes"]
    row: Row = {"from": place.name, "at": now, "tried": now, "why": ""}
    row |= {"screened": said["at"], "stay": said["stay"]}
    row |= {"notes": [[*one] for one in there.values()], "in": last.get("in", "")}
    marks: dict[str, retire.Record] = said["marks"]
    row["marks"] = {rel: one._asdict() for rel, one in marks.items()}
    was = top / row["in"] if row["in"] else None
    same = all(last.get(key) == row[key] for key in ("notes", "marks"))
    if not was or not same or not _is_so(was, there, here):
        new = config.ensure_state_dir(top / f"{_STATE}{token_hex(8)}")
        ours = {rel for rel, *_ in last.get("notes", ())}
        _make(new, was, ours, there, marks, here, texts)
        row["in"] = new.name
        if was and was.is_dir():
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
    if any(here.get(rel, ("",))[1:] != (one.sha, one.at) for rel, one in there.items()):
        return False
    with files.open_dir_below(folder, base=folder) as opened:
        return opened is not None and folders.listing(opened).marks == _marks(there)


def _make(
    new: Path,
    was: Path | None,
    ours: Collection[str],
    there: Mapping[str, _Note],
    marks: Mapping[str, retire.Record],
    here: Mapping[str, tuple[Path, str, int]],
    texts: Mapping[str, Path],
) -> None:
    for rel, one in there.items():
        path, sha, at = here.get(rel, (None, "", 0))
        if path and (sha, at) == (one.sha, one.at):
            os.link(path, new / rel)
        else:
            files.atomic_write(new / rel, texts[one.sha].read_bytes())
            os.utime(new / rel, ns=(one.at, one.at))
    for entry in os.scandir(was) if was and was.is_dir() else ():
        if entry.is_file(follow_symlinks=False) and entry.name not in ours:
            with suppress(FileExistsError):
                os.link(entry.path, new / entry.name)
    with (
        files.open_dir_below(new, base=new) as opened,
        folders.marks(cast(int, opened)) as where,
    ):
        said = {retire.mark(rel, there[rel].sha): one for rel, one in marks.items()}
        for mark, at in _marks(there).items():
            fd = os.open(mark, os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=where)
            retire.write(fd, said.get(mark, retire.Record()))
            os.utime(mark, ns=(at, at), dir_fd=where)
        os.fsync(where)
        os.fsync(cast(int, opened))


def _point(link: Path, state: str) -> None:
    with suppress(OSError):
        if os.readlink(link) == state:
            return
    temp = link.with_name(f"{_STATE}{token_hex(8)}")
    os.symlink(state, temp)
    os.replace(temp, link)


def _forget(old: Path, new: Path) -> None:
    names = {one.name for one in new.iterdir()}
    for one in [*old.iterdir()]:
        if one.name not in names and not one.is_dir():
            one.unlink()
    marks = Path(folders.AREA) / folders.MARKS
    for one in [*(old / marks).glob("*")]:
        now = new / marks / one.name
        says = now.read_bytes() if now.exists() else retire.text(retire.Record())
        if _SHA.fullmatch(one.name) and one.read_bytes() != says:
            at = one.stat()
            files.atomic_write(one, says, durable=False)
            os.utime(one, ns=(at.st_atime_ns, at.st_mtime_ns))


def _tidy(top: Path, state: str, now: float) -> None:
    for text in (top / _NEXT).iterdir():
        text.unlink()
    for left in top.glob(f"{_STATE}*"):
        if left.name == state:
            continue
        since = left.lstat()
        if not left.is_symlink():
            _forget(left, top / state)
            os.utime(left, ns=(since.st_atime_ns, since.st_mtime_ns))
        if now - since.st_mtime < KEPT_S:
            continue
        if left.is_dir() and any(
            one.is_dir() and one.name != folders.AREA for one in left.iterdir()
        ):
            continue
        if left.is_symlink():
            left.unlink()
        else:
            shutil.rmtree(left)
