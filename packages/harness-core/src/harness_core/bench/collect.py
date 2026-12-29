"""Moments out of recorded conversations: a person asked for something, an agent worked, and then the person wrote again.

What the person typed comes from `shared_words`, and which conversation belongs to which thread from T3. A conversation that holds no
word of a person is not read at all: most are helpers', and their lead's messages are no person's.

A run reads what is new in each file and makes the moments that can no longer change. What lies behind the last of them waits for the
next run."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    files,
    history_sessions,
    history_state,
    history_t3,
    paths,
    shared_words,
)
from harness_core.bench import others, store
from harness_core.bench.recorded import (
    PIECE,
    Read,
    Sought,
    Task,
    find,
    of_t3,
    read,
    start,
    start_of,
    when,
)
from harness_core.errors import HarnessError
from harness_core.history_text import key_of

AT_ONCE: Final = 4
"""So many programs read side by side. An agent on this machine must not notice it."""
TOGETHER_S: Final = 900.0
TOGETHER_STEPS: Final = 3
"""Two messages less than 15 minutes apart, with fewer than three steps between them, are one."""
WORK: Final = 12
"""From so many steps on somebody has worked, and it is a moment."""
WORDS: Final = 20
"""So many messages of the person before the work belong to a moment."""
_WHOLE: Final = 1 << 62
_COMMAND: Final = re.compile(r"/[a-z][\w:-]*(?:\s|$)")
"""`/compact` is for the program, not for the agent. A path has a second stroke."""


class Collected(NamedTuple):
    new: Counter[str]
    """By project."""
    size: int
    files: int
    seconds: float


type Words = list[tuple[float, str]]


def _homes() -> history_sessions.Homes:
    return history_sessions.Homes(Path.home() / ".codex", Path.home() / ".claude")


def typed(
    config: paths.HarnessPaths, now: float
) -> tuple[dict[str, Words], dict[str, str]]:
    """What people typed in the last 60 days, by thread, and the project of each."""
    found = shared_words.everywhere(config)
    here = next((age for age in found.ages if not age.machine), None)
    if here and here.why and not found.rows:
        raise HarnessError("bench_no_words")
    words, projects = defaultdict[str, Words](list), dict[str, str]()
    for _, row in found.rows:
        at = when(row.at)
        if at > now - store.DAYS * 86_400 and not _COMMAND.match(row.text.strip()):
            words[row.thread].append((at, row.text))
            projects[row.thread] = row.project
    return {thread: sorted(rows) for thread, rows in words.items()}, projects


def _threads() -> dict[str, str]:
    """T3's thread for each conversation of Claude and Codex, by the ID the program gave it. What T3 doesn't know has been in a
    terminal, and its words stand under the name of the conversation itself."""
    try:
        with history_t3.source() as db:
            return {str(row[0]): str(row[1]) for row in db.execute(history_t3.SESSIONS)}
    except HarnessError as exc:
        if exc.code != "t3_run_source_missing":
            raise
        return {}


def _found(
    db_said: Mapping[str, tuple[str, int]],
    words: Mapping[str, Words],
    threads: dict[str, str],
    pool: ProcessPoolExecutor,
    now: float,
) -> dict[str, tuple[str, int]]:
    """Look for the thread of each conversation that T3 doesn't know, and put it into ``threads``. A file is looked through once, and
    later only what is new in it."""
    sought, sizes, names = list[Sought](), dict[str, int](), dict[str, str]()
    for name, source in history_sessions.sources(_homes()).items():
        if "/" in name or source.native in threads or name in words:
            continue
        for path in source.files:
            with suppress(FileNotFoundError):
                info, (thread, upto) = path.stat(), db_said.get(str(path), ("", 0))
                if thread:
                    threads[source.native] = thread
                elif info.st_mtime > now - store.DAYS * 86_400 and info.st_size != upto:
                    packed = path.suffix == ".zst"
                    begin = upto if upto < info.st_size and not packed else 0
                    sought.append(Sought(str(path), name.startswith("codex:"), begin))
                    sizes[str(path)], names[str(path)] = info.st_size, source.native
    said = dict[str, tuple[str, int]]()
    for one, thread in zip(sought, pool.map(find, sought), strict=True):
        said[one.path] = thread, sizes[one.path]
        if thread:
            threads[names[one.path]] = thread
    return said


def _starts(words: Mapping[str, Words]) -> dict[str, list[tuple[float, str]]]:
    found = defaultdict[str, list[tuple[float, str]]](list)
    for thread, rows in words.items():
        for at, text in rows:
            if begins := start_of(text):
                found[begins].append((at, thread))
    return dict(found)


def _tasks(
    words: Mapping[str, Words],
    threads: Mapping[str, str],
    known: Mapping[str, tuple[int, int, int]],
    bases: Mapping[str, float],
) -> tuple[list[Task], dict[str, tuple[int, int, int]]]:
    """What is new in the files of threads to which a person has written, in pieces, and how each file stands now. Codex packs
    what is old, and that can only be read from the beginning."""
    tasks, now = list[Task](), dict[str, tuple[int, int, int]]()
    for name, source in history_sessions.sources(_homes()).items():
        thread = threads.get(source.native, name)
        if thread not in words or "/" in name:
            continue
        since = max(words[thread][0][0], bases.get(thread, 0.0))
        for path in source.files:
            with suppress(FileNotFoundError):
                info = path.stat()
                inode, size, upto = known.get(str(path), (0, 0, 0))
                if (inode, size) == (info.st_ino, info.st_size):
                    continue
                begin = upto if inode == info.st_ino and size < info.st_size else 0
                end, codex = info.st_size, name.startswith("codex:")
                now[str(path)] = info.st_ino, end, begin
                if path.suffix == ".zst":
                    begin, end = 0, _WHOLE
                step = end if end == _WHOLE else PIECE
                tasks += [
                    Task(
                        str(path), source.native, codex, at, min(end, at + step), since
                    )  # fmt: skip
                    for at in range(begin, end, step)
                ]
    return tasks, now


class _Asked(NamedTuple):
    first: float
    last: float
    text: str


def _asked(words: Iterable[tuple[float, str]], steps: Sequence[float]) -> list[_Asked]:
    """What the person wrote, with messages that belong together as one."""
    found: list[_Asked] = []
    for at, text in words:
        if found:
            last = found[-1]
            between = bisect_left(steps, at) - bisect_right(steps, last.last)
            if at - last.last < TOGETHER_S and between < TOGETHER_STEPS:
                found[-1] = _Asked(last.first, at, f"{last.text}\n{text}")
                continue
        found.append(_Asked(at, at, text))
    return found


def cut_up(
    thread: str,
    project: str,
    words: Words,
    steps: Sequence[tuple[float, str, str]],
    shown: Sequence[tuple[float, str, bool]],
    base: float,
    now: float,
) -> tuple[list[dict[str, Any]], float]:
    """The moments of a thread since ``base``, and from where the next run goes on. The last thing a person wrote is left for later as
    long as something can still be added to it. A step in the same answer has its time. Whatever comes later shows that the
    agent went on."""
    times = [step[0] for step in steps]
    asked = _asked((one for one in words if one[0] >= base), times)
    if asked and now - asked[-1].last < TOGETHER_S and len(times) - bisect_right(times, asked[-1].last) < TOGETHER_STEPS:  # fmt: skip
        asked.pop()
    said, found = [one[0] for one in shown], list[dict[str, Any]]()
    for before, after in zip(asked, asked[1:], strict=False):
        mine = steps[bisect_right(times, before.last) : bisect_left(times, after.first)]
        if len(mine) < WORK:
            continue
        last = shown[bisect_right(said, before.last) : bisect_left(said, after.first)][-1:]  # fmt: skip
        over = bool(last and last[0][2] and mine[-1][0] <= last[0][0] + 1)
        until = bisect_right(words, before.last, key=lambda one: one[0])
        found.append(
            {
                "id": hashlib.sha256(f"{thread}\n{after.first}".encode()).hexdigest()[
                    :16
                ],  # fmt: skip
                "project": project,
                "thread": thread,
                "at": after.first,
                "words": [[*one] for one in words[max(0, until - WORDS) : until]],
                "steps": [[*one] for one in mine],
                "shown": [[at, text] for at, text, _ in last],
                "ended": over,
                "next": after.text,
            }
        )
    return found, asked[-1].first if asked else base


def _cut(
    db: sqlite3.Connection,
    got: Iterable[Read],
    threads: Mapping[str, str],
    words: Mapping[str, Words],
    projects: Mapping[str, str],
    now: float,
) -> Counter[str]:
    """The moments of what was read now and what an earlier run has left. Only what lies behind the last moment of a thread is
    kept. That a turn was over can be said only in the last record of an answer, or only in a later run than the message
    itself."""

    def whose(one: Read, session: str) -> str:
        """A copy names the conversation it was made of, and T3 may have forgotten that one: then it is the same thread."""
        name = f"{'codex' if one.task.codex else 'claude'}:{one.task.session}"
        return threads.get(session) or threads.get(one.task.session, name)

    steps = {
        row[0]: row[1:]
        for row in db.execute("SELECT id, thread, at, line, folder FROM steps")
    }
    shown = {
        row[0]: row[1:]
        for row in db.execute("SELECT id, thread, at, text, ended FROM shown")
    }
    old_steps, old_shown = {**steps}, {**shown}
    for one in got:
        for x in one.steps:
            steps.setdefault(x.id, (whose(one, x.session), x.at, x.line, x.folder))
        for y in one.shown:
            over = y.ended or bool(shown.get(y.id, (0,))[-1])
            shown[y.id] = whose(one, y.session), y.at, y.text, over
    did, said = defaultdict[str, list[Any]](list), defaultdict[str, list[Any]](list)
    for whole, by in ((steps, did), (shown, said)):
        for thread, *row in sorted(whole.values(), key=lambda row: row[1]):
            by[thread].append(row)
    bases = dict[str, float](db.execute("SELECT thread, base FROM threads"))
    new, rows = Counter[str](), list[tuple[Any, ...]]()
    for thread in did.keys() & words.keys():
        found, bases[thread] = cut_up(thread, projects[thread], words[thread], did[thread], said[thread], bases.get(thread, 0.0), now)  # fmt: skip
        new[projects[thread]] += len(found)
        rows += [(x["id"], x["project"], thread, x["at"], x["ended"], store.packed(x)) for x in found]  # fmt: skip
    db.executemany(
        "INSERT OR IGNORE INTO moments(id, project, thread, at, ended, data) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    db.executemany(
        "INSERT OR REPLACE INTO threads(thread, base) VALUES (?, ?)", [*bases.items()]
    )
    for table, last, whole, old in (("steps", "line, folder", steps, old_steps), ("shown", "text, ended", shown, old_shown)):  # fmt: skip
        db.executemany(
            f"INSERT OR REPLACE INTO {table}(id, thread, at, {last}) VALUES (?, ?, ?, ?, ?)",
            [
                (id_, *row)
                for id_, row in whole.items()
                if old.get(id_) != row and row[1] >= bases.get(row[0], 0.0)
            ],  # fmt: skip
        )
        db.execute(f"DELETE FROM {table} WHERE at < (SELECT base FROM threads t WHERE t.thread = {table}.thread)")  # fmt: skip
    return +new


def _forget(state: Path, db: sqlite3.Connection) -> None:
    """What the owner has had forgotten goes here too. The answers that quote it go with `tidy`."""
    past = history_state.look(history_state.settings())
    names = [str(row[0]) for row in db.execute("SELECT thread FROM moments UNION SELECT thread FROM steps UNION SELECT thread FROM shown")]  # fmt: skip
    gone = [name for name in names if past and key_of(name) in past.forgotten]
    if gone:
        store.unjudge(state)
    for table in ("moments", "steps", "shown") if gone else ():
        db.execute(f"DELETE FROM {table} WHERE thread IN (SELECT value FROM json_each(?))", (json.dumps(gone),))  # fmt: skip


def collect(state: Path) -> Collected:
    """Read what is new and make the moments of it. One run at a time: a second one waits, and then has little to do."""
    with files.exclusive_lock(store.folder(state) / "collect.lock", timeout_s=600):
        began = time.time()
        words, projects = typed(paths.resolve(), began)
        threads = _threads()
        with store.writing(state) as db:
            known = {
                row[0]: row[1:]
                for row in db.execute("SELECT path, inode, size, upto FROM files")
            }
            bases = dict(db.execute("SELECT thread, base FROM threads"))
            before = {
                row[0]: row[1:]
                for row in db.execute("SELECT path, thread, upto FROM sought")
            }
        with ProcessPoolExecutor(AT_ONCE, initializer=start, initargs=(_starts(words),)) as pool:  # fmt: skip
            sought = _found(before, words, threads, pool, began)
            tasks, stand = _tasks(words, threads, known, bases)
            begins = {thread: max(rows[0][0], bases.get(thread, began - others.FIRST_S)) for thread, rows in words.items()}  # fmt: skip
            told = others.rows(begins)
            threads |= {thread: thread for thread in told}
            more = [pool.submit(of_t3, thread, rows, begins[thread]) for thread, rows in told.items()]  # fmt: skip
            got = [*pool.map(read, tasks), *(one.result() for one in more)]
        upto = {path: begin for path, (_, _, begin) in stand.items()}
        for one in got:
            if one.task.path:
                upto[one.task.path] = max(upto[one.task.path], one.to)
        with store.writing(state) as db:
            db.executemany(
                "INSERT OR REPLACE INTO files(path, inode, size, upto) VALUES (?, ?, ?, ?)",
                [
                    (path, inode, size, upto[path])
                    for path, (inode, size, _) in stand.items()
                ],  # fmt: skip
            )
            db.executemany(
                "INSERT OR REPLACE INTO sought(path, thread, upto) VALUES (?, ?, ?)",
                [(path, *row) for path, row in sought.items()],
            )
            new = _cut(db, got, threads, words, projects, began)
            _forget(state, db)
            store.tidy(state, db, began)
        size = sum(end - begin for _, end, begin in stand.values())
        return Collected(new, size, len(stand), time.time() - began)
