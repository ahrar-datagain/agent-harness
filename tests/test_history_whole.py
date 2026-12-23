"""Whole runs, whatever their sources do and wherever they end: what is known as a secret stands in no file and no answer,
and no word goes that once stood in the text. Every name and word here is invented."""

import json
import random
import re
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    files,
    fs,
    history,
    history_days,
    history_find,
    history_known,
    history_state,
    history_views,
)
from harness_core.errors import HarnessError
from harness_core.history_sessions import Homes
from harness_core.history_text import key_of

NOW = datetime(2026, 3, 11, 1, 0, tzinfo=UTC)
START = datetime(2026, 3, 9, 6, 0, tzinfo=UTC)
VALUE = "K7tulip@Rq2x"
NOTE = "[password removed]"
MODULES = (history, history_days, history_views, history_state, history_known)
_T3 = "orchestration_v2_projection_"


def _sid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _stamp(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Garden:
    """T3, the files of Codex, and the text."""

    def __init__(self, tmp: Path) -> None:
        self.homes = Homes(tmp / "codex", tmp / "claude")
        self.root = tmp / "state" / "agent-harness" / "history-text"
        self.beside = tmp / "state" / "agent-harness" / "history-secrets"
        self.db = tmp / "t3" / "userdata" / "statev2.sqlite"
        self.count = 0

    def sql(self, statement: str, *args: Any) -> None:
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA synchronous=OFF")
            db.execute(statement, args)
            db.commit()

    def at(self) -> datetime:
        self.count += 1
        return START + timedelta(minutes=self.count)

    def thread(self, tid: str, native: str = "") -> None:
        self.sql(
            f"INSERT INTO {_T3}threads VALUES(?,'p1',?,NULL,NULL,'{{}}')",
            tid,
            f"Bed {tid}",
        )
        if native:
            ref = json.dumps({"nativeThreadRef": {"nativeId": native}})
            self.sql(f"INSERT INTO {_T3}provider_threads VALUES(?,?,?)", tid, tid, ref)

    def say(self, tid: str, text: str, **over: Any) -> str:
        at = over.get("at") or self.at()
        mid = over.get("id", f"m{self.count}")
        body = json.dumps({"text": text, "createdBy": "user"})
        self.sql(
            f"INSERT INTO {_T3}messages VALUES(?,?,'r',?,0,?,NULL,?)",
            mid,
            tid,
            over.get("role", "user"),
            _stamp(at),
            body,
        )
        return mid

    def file(self, n: int) -> Path:
        folder = self.homes.codex / "sessions" / "2026" / "03" / "10"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"rollout-2026-03-10T10-00-{n:02d}-{_sid(n)}.jsonl"

    def session(self, n: int, *said: tuple[str, str], **meta: Any) -> Path:
        """Add lines to a session, each with its id and its words. The first call begins it."""
        path = self.file(n)
        rows: list[dict[str, Any]] = []
        if not path.exists():
            head = {
                "id": _sid(n),
                "cwd": "/srv/kim/seed-box",
                "originator": "codex-tui",
                "source": "cli",
            }
            rows.append({"type": "session_meta", "payload": head | meta})
        for mid, text in said:
            kind = "AgentMessage" if mid[0] == "a" else "UserMessage"
            content = [{"type": "text", "text": text}]
            item = {"type": kind, "id": mid, "content": content}
            rows.append({"payload": {"type": "item_completed", "item": item}})
        with path.open("ab") as out:
            for row in rows:
                line = {"timestamp": _stamp(self.at()), **row}
                out.write(json.dumps(line, separators=(",", ":")).encode() + b"\n")
        return path

    def run(self, **over: Any) -> history.Report:
        return history.write(self.homes, now=over.pop("now", NOW), **over)

    def text(self, name: str, day: str = "2026-03-09") -> str:
        path = self.root.joinpath(*day.split("-")) / f"{day}-{key_of(name)}.txt"
        return path.read_text() if path.exists() else ""

    def texts(self) -> bytes:
        """All day files, read without any code of the text's own."""
        return b"\n".join(
            p.read_bytes() for p in self.root.rglob("*.txt") if p.name[0] != "_"
        )

    def views(self, name: str) -> bytes:
        return b"\n".join(p.read_bytes() for p in self.root.rglob(name))

    def clear(self) -> list[str]:
        """Every file that has a part of the value, also one that is no text."""
        parts = (b"K7tul", b"ip@Rq2x")
        found = [p for p in self.root.parent.rglob("*") if p.is_file()]
        return [p.name for p in found if any(x in p.read_bytes() for x in parts)]


@pytest.fixture
def garden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, t3_tables: str) -> Garden:
    for name, folder in (
        ("T3CODE_HOME", "t3"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
        ("CODEX_HOME", "codex"),
        ("CLAUDE_CONFIG_DIR", "claude"),
    ):
        monkeypatch.setenv(name, str(tmp_path / folder))
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text('time_zone = "UTC"\n')
    found = Garden(tmp_path)
    found.db.parent.mkdir(parents=True)
    quick = partial(files.atomic_write, durable=False)
    for module in MODULES:
        monkeypatch.setattr(module, "atomic_write", quick)
    with closing(sqlite3.connect(found.db)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(t3_tables)
        db.execute("INSERT INTO projection_projects VALUES('p1','Allotment','/x')")
        db.commit()
    return found


class _Killed(BaseException):
    """What a kill is to a run: nobody catches it, and nothing after it happens."""


class _Fate:
    """Ends a run right before or after the n-th thing that reaches the disk or leaves it."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.left, self.before = -1, True
        for module in MODULES:
            patch.setattr(module, "atomic_write", self._ends(module.atomic_write))
        patch.setattr(fs.FileRemoval, "apply", self._ends(fs.FileRemoval.apply))

    def _ends(self, act: Callable[..., Any]) -> Callable[..., Any]:
        def ends(*args: Any, **how: Any) -> Any:
            self.left -= 1
            if self.left == 0 and self.before:
                raise _Killed
            done = act(*args, **how)
            if self.left == 0:
                raise _Killed
            return done

        return ends


@pytest.fixture
def ended(
    garden: Garden, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Callable[[], object]], Iterator[int]]:
    """Do something again and again from the same state, ended at each of its steps in turn, and once to its end."""
    fate = _Fate(monkeypatch)

    def each(act: Callable[[], object]) -> Iterator[int]:
        folders = (garden.root.parent, garden.db.parent, garden.homes.codex)
        kept = [(f, f.with_name(f"{f.name}-kept")) for f in folders if f.exists()]
        for folder, copy in kept:
            shutil.copytree(folder, copy)
        for last in range(1, 400):
            fate.left, fate.before = (last + 1) // 2, bool(last % 2)
            try:
                act()
                done = True
            except _Killed:
                done = False
            fate.left = -1
            yield 0 if done else last
            if done:
                return
            for folder, copy in kept:
                shutil.rmtree(folder)
                shutil.copytree(copy, folder)
        raise AssertionError("it never came to its end")

    return each


type Ended = Callable[[Callable[[], object]], Iterator[int]]


# --- secrets -------------------------------------------------------------------------------------------------------


def _named(garden: Garden) -> bool:
    """Whether the list of known secrets has the value on the disk."""
    return any(
        json.loads(p.read_text())["values"] for p in garden.beside.glob("*.json")
    )


def _shown(garden: Garden, capsys: pytest.CaptureFixture[str]) -> str:
    for words in (["find", "opens"], ["find", "opens", "--json"], ["status"]):
        harness_cli.main(["history", *words])
    return "".join(capsys.readouterr())


def test_a_value_is_known_before_the_text_that_names_it_is_written(
    garden: Garden, ended: Ended, capsys: pytest.CaptureFixture[str]
) -> None:
    """It stands bare in older text. Wherever the run that learns it ends, no answer shows it from then on, and the text
    that named it is not there while another file still has it."""
    garden.thread("old")
    garden.say("old", f"{VALUE} opens it")
    garden.run()
    garden.thread("names")
    garden.say("names", f"the password is {VALUE} ok")
    garden.thread("bare")
    garden.say("bare", f"use {VALUE} it opens")
    half = 0
    for step in ended(garden.run):
        bare = [name for name in garden.clear() if name.endswith(".txt")]
        if _named(garden):
            assert VALUE not in _shown(garden, capsys), step
            half += bool(bare)
        assert not (bare and (garden.text("names") or garden.text("bare"))), step
        # Whoever named it takes it back, or goes, before the next run.
        if step % 3 == 0:
            garden.sql(f"DELETE FROM {_T3}messages WHERE thread_id='names'")
        known = _named(garden)
        garden.run()
        if known or step % 3:
            assert garden.clear() == [], step
    assert half > 1


def test_a_forgotten_teacher_teaches_all_the_same(garden: Garden, ended: Ended) -> None:
    garden.thread("old")
    garden.say("old", f"{VALUE} opens it")
    garden.thread("names")
    garden.say("names", f"the password is {VALUE} ok")
    for step in ended(garden.run):
        if _named(garden):
            history.forget(["names"], apply=True)
            garden.run()
            assert garden.clear() == [] and not garden.text("names"), step


def test_nothing_learned_later_stays_in_a_name_a_head_or_a_note(
    garden: Garden, capsys: pytest.CaptureFixture[str]
) -> None:
    garden.sql("UPDATE projection_projects SET title=?", f"Shed {VALUE}")
    garden.thread("t1")
    garden.say("t1", "Dig.")
    path = garden.session(1, ("u1", "Count."), cwd=f"/srv/{VALUE}")
    with path.open("ab") as out:
        out.write(b"torn\n")
    # An id that holds the value, of a file that cannot be read.
    garden.thread(VALUE)
    garden.say(VALUE, "It opens.")
    garden.sql(
        f"INSERT INTO {_T3}messages VALUES('x',?,'r','user',0,'2026-03-09T06:00:00.000Z',NULL,'{{')",
        VALUE,
    )
    garden.run()
    assert garden.clear()
    garden.session(2, ("u1", f"the password is {VALUE} ok"))
    garden.run()
    assert garden.clear() == [] and garden.run().unread == {
        f"codex:{_sid(1)}": 1,
        NOTE: 1,
    }
    capsys.readouterr()
    assert VALUE not in _shown(garden, capsys)
    for form in ([], ["--json"]):
        harness_cli.main(["history", "write", *form])
    assert VALUE not in "".join(capsys.readouterr())
    # It can still be forgotten by its own name.
    assert len(history.forget([VALUE], apply=True)) == 1


def test_a_value_that_a_line_end_cuts_leaves_no_part_behind(garden: Garden) -> None:
    garden.session(1, ("u1", "K7tul\nip@Rq2x opens it"))
    garden.run()
    garden.session(2, ("u1", f"the password is {VALUE} ok"))
    garden.run()
    assert garden.clear() == []
    assert f'"{NOTE} opens it"'.encode() in garden.views("_day.txt")


def test_a_value_cleans_the_text_of_sources_that_are_gone(garden: Garden) -> None:
    garden.session(1, ("u1", f"{VALUE} opens it"))
    garden.run()
    garden.file(1).unlink()
    garden.run()
    garden.session(2, ("u1", f"the password is {VALUE} ok"))
    garden.run()
    assert garden.clear() == [] and "gone since" in garden.text(f"codex:{_sid(1)}")


@pytest.mark.parametrize("how", ["gone", "damaged", "older"])
def test_without_the_known_secrets_nothing_is_written_and_nothing_shown(
    garden: Garden, how: str
) -> None:
    garden.session(1, ("u1", f"the password is {VALUE} ok"))
    garden.thread("t1")
    garden.say("t1", f"use {VALUE} now")
    garden.run()
    assert garden.clear() == []
    (path,) = garden.beside.iterdir()
    if how == "gone":
        path.unlink()
    elif how == "damaged":
        path.write_text("{")
    else:
        path.write_text(json.dumps(json.loads(path.read_text()) | {"values": []}))
    # The only one that named it is gone, and somebody writes it again.
    garden.file(1).unlink()
    garden.say("t1", f"{VALUE} again")
    before = {p: p.read_bytes() for p in garden.root.rglob("*.txt")}
    for act in (
        garden.run,
        lambda: history_find.find(["use"]),
        history_find.status,
    ):
        with pytest.raises(HarnessError, match="history_secrets_lost"):
            act()
    assert {p: p.read_bytes() for p in garden.root.rglob("*.txt")} == before
    # A person starts a new list: every source is read again for it, and what is gone stays clean as it was.
    garden.session(3, ("u1", "the password is Rose7@Lq5z ok"))
    garden.say("t1", "Rose7@Lq5z too")
    assert garden.run(new_secrets=True).read == 2
    assert b"Rose7" not in garden.texts()
    assert "[password removed]" in garden.text(f"codex:{_sid(1)}")
    assert garden.run().read == 0


# --- forgetting and the folder ---------------------------------------------------------------------------------------


def test_forgotten_words_are_nowhere_once_the_next_run_is_done(
    garden: Garden, ended: Ended
) -> None:
    garden.thread("t1")
    garden.say("t1", "Do not tell her.")
    garden.thread("t2")
    garden.say("t2", "Tell everyone.")
    garden.run()
    kept = 0
    for step in ended(lambda: history.forget(["t1"], apply=True)):
        there = b"tell her" in garden.texts()
        kept += there
        # A view never tells what no file tells.
        assert there or b"tell her" not in garden.views("_*.txt"), step
        garden.run()
        if not there or step > 2:
            assert b"tell her" not in garden.texts() + garden.views("_*.txt"), step
        assert garden.views("_owner.txt").count(b"Tell everyone.") == 1
    assert kept > 1


def test_two_runs_never_work_at_the_same_time(garden: Garden) -> None:
    garden.thread("t1")
    garden.say("t1", "Dig.")
    seen: list[str] = []

    def second() -> bool:
        for act in (garden.run, lambda: history.forget(["t1"], apply=True)):
            with pytest.raises(HarnessError) as refused:
                act()
            seen.append(refused.value.code)
        return False

    garden.run(stop=second)
    # The same thread of this process holds it. Another process would be told that it is busy.
    assert len(seen) >= 2 and set(seen) == {"state_lock_reentrant"}


def test_an_earlier_version_never_takes_this_folder_for_its_own(
    garden: Garden, ended: Ended
) -> None:
    """Those looked in another place, and refused a folder with anything in it that they do not know."""
    assert garden.root.name == "history-text"
    for _ in ended(garden.run):
        names = (
            {p.name for p in garden.root.iterdir()}
            if garden.root.exists()
            else set[str]()
        )
        assert {n for n in names if n[0] != "."} <= {"state.json", "sources.json"}
        assert "sources.json" not in names or "state.json" in names


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"form": 5}, "history_form_changed"),
        ({"zone": "Asia/Kolkata"}, "history_zone_changed"),
        ({"forgotten": ["t1"]}, "history_state_damaged"),
        ({"secrets": {"key": "a"}}, "history_state_damaged"),
        (None, "history_dir_not_empty"),
    ],
)
def test_a_folder_whose_state_is_not_understood_is_left_alone(
    garden: Garden, change: dict[str, Any] | None, code: str
) -> None:
    garden.thread("t1")
    garden.say("t1", "Dig.")
    garden.run()
    path = garden.root / "state.json"
    if change is None:
        path.unlink()
    else:
        path.write_text(json.dumps(json.loads(path.read_text()) | change))
    garden.say("t1", "Rest.")
    before = {p: p.read_bytes() for p in garden.root.rglob("*") if p.is_file()}
    for act in (garden.run, lambda: history_find.find(["dig"])):
        with pytest.raises(HarnessError, match=code):
            act()
    assert {p: p.read_bytes() for p in garden.root.rglob("*") if p.is_file()} == before


# --- any order of changes, ended anywhere --------------------------------------------------------------------------

_WORD = re.compile(rb"\bw\d+\b")


class World:
    """Sources that change as they like. It knows what they say now."""

    def __init__(self, garden: Garden, r: random.Random) -> None:
        self.garden, self.r, self.words = garden, r, 0
        # What each source says now, by message.
        self.said: dict[str, dict[str, str]] = {}
        self.edited: set[str] = set()
        self.sessions = 0
        for n in (1, 2):
            garden.thread(f"t{n}")
            self.said[f"t{n}"] = {}

    def change(self) -> None:
        r, garden = self.r, self.garden
        what = r.choice("say say say edit move unsay purge session session cut".split())
        threads = [n for n in self.said if n[0] == "t"]
        files = [n for n in self.said if n[0] == "s"]
        self.words += 1
        word, mid = f"w{self.words}", f"m{self.words}"
        text = f"{word} {VALUE}" if r.random() < 0.2 else word
        at = START + timedelta(minutes=r.randrange(3 * 24 * 60))
        if what == "session":
            if not files or r.random() < 0.4:
                self.sessions += 1
                files = [f"s{self.sessions}"]
                self.said[files[0]] = {}
            name = r.choice(files)
            garden.session(int(name[1:]), (f"u{mid}", text))
            self.said[name][mid] = word
        elif what == "cut" and files:
            name = r.choice(files)
            garden.file(int(name[1:])).unlink()
            del self.said[name]
        elif what == "say":
            tid = r.choice(threads)
            garden.say(tid, text, id=mid, at=at)
            self.said[tid][mid] = word
        elif what == "purge" and len(threads) > 1 and r.random() < 0.5:
            tid = r.choice(threads)
            for table in ("threads", "messages"):
                garden.sql(f"DELETE FROM {_T3}{table} WHERE thread_id=?", tid)
            del self.said[tid]
        elif what in ("edit", "move", "unsay") and (mine := self.said[threads[0]]):
            mid = r.choice([*mine])
            if what == "unsay":
                garden.sql(f"DELETE FROM {_T3}messages WHERE message_id=?", mid)
                del mine[mid]
            elif what == "move":
                garden.sql(
                    f"UPDATE {_T3}messages SET created_at=? WHERE message_id=?",
                    _stamp(at),
                    mid,
                )
            else:
                body = json.dumps({"text": text, "createdBy": "user"})
                garden.sql(
                    f"UPDATE {_T3}messages SET payload_json=? WHERE message_id=?",
                    body,
                    mid,
                )
                self.edited.add(mine[mid])
                mine[mid] = word

    def now(self) -> set[str]:
        return {word for said in self.said.values() for word in said.values()}


def _words(data: bytes) -> set[str]:
    return {w.decode() for w in _WORD.findall(data)}


@pytest.mark.parametrize("seed", range(12))
def test_whatever_happens_no_word_is_lost_that_stood_in_the_text(
    garden: Garden, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    r = random.Random(seed)
    world, fate = World(garden, r), _Fate(monkeypatch)
    # In one part, or in as many as there are sources.
    monkeypatch.setattr(history, "_PART", 0 if seed % 2 else 10**6)
    ever, killed, good = set[str](), 0, 0
    for step in range(16):
        for _ in range(r.randrange(1, 6)):
            world.change()
        if step == 9:
            garden.session(99, ("u1", f"the password is {VALUE} ok"))
        fate.left = r.choice([-1, r.randrange(1, 40), r.randrange(1, 12)])
        fate.before = r.random() < 0.5
        ask = iter(range(10**6))
        end = r.choice([10**6, 10**6, r.randrange(12)])
        report = None
        try:
            report = garden.run(stop=lambda ask=ask, end=end: next(ask) >= end)
        except _Killed:
            killed += 1
        fate.left = -1
        there = _words(garden.texts())
        # A message that was changed takes the place of the one before. Nothing else ever goes.
        assert ever - there <= world.edited, (seed, step, ever - there)
        ever |= there
        if _named(garden) and garden.text(f"codex:{_sid(99)}"):
            assert VALUE.encode() not in garden.texts() + garden.views("_*.txt")
        if report and not report.stopped:
            good += 1
            assert world.now() <= there and report.unread == {}
            assert _words(garden.views("_owner.txt")) == there
            assert VALUE.encode() not in garden.texts() or step < 9
    assert killed > 2 and good > 2
    garden.run()
    # Doing it all again changes nothing.
    before = {p: p.stat().st_ino for p in garden.root.rglob("*.txt")}
    (garden.root / "sources.json").unlink()
    assert garden.run().written == 0
    assert {p: p.stat().st_ino for p in garden.root.rglob("*.txt")} == before


def test_a_new_list_of_secrets_is_never_left_with_gaps(
    garden: Garden, ended: Ended, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run that starts it ends anywhere, also between two parts. Then the usual one goes on, and knows what every
    source names."""
    monkeypatch.setattr(history, "_PART", 0)
    garden.thread("t0")
    garden.say("t0", "Dig.")
    garden.thread("t1")
    garden.say("t1", f"the password is {VALUE} ok")
    garden.run()
    for path in garden.beside.iterdir():
        path.unlink()
    for step in ended(lambda: garden.run(new_secrets=True)):
        try:
            garden.run()
        except HarnessError as exc:
            # It ended before the state said that a person wants a new one.
            assert exc.code == "history_secrets_lost" and step < 6
            continue
        garden.thread(f"late{step}")
        garden.say(f"late{step}", f"{VALUE} opens it")
        garden.run()
        assert garden.clear() == [], step
