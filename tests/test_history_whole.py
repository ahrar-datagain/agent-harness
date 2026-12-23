"""Whole runs, whatever their sources do and wherever they are killed. What the text promises (`history`) is checked after
each cut and after the next run. Every name and word here is invented."""

import json
import os
import random
import re
import shutil
import signal
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import harness_cli
from harness_core import (
    credential_text,
    files,
    history,
    history_days,
    history_find,
    history_known,
    history_night,
    history_state,
)
from harness_core.errors import HarnessError
from harness_core.history_sessions import Homes
from harness_core.history_text import key_of

NOW = datetime(2026, 3, 11, 1, 0, tzinfo=UTC)
START = datetime(2026, 3, 9, 6, 0, tzinfo=UTC)
VALUE = "K7tulip@Rq2x"
NOTE = "[password removed]"
MODULES = (history_days, history_state, history_known)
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
        return b"\n".join(p.read_bytes() for p in self.root.rglob("*.txt"))

    def state(self) -> history_state.State:
        state = history_state.look(history_state.settings())
        assert state
        return state

    def read_nothing(self) -> None:
        """As if every source had changed."""
        state = self.state()
        state.read = {}
        state.save()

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


# --- a run that is killed ------------------------------------------------------------------------------------------


class Cut(NamedTuple):
    """Where it was killed: what had reached the disk before, the write or removal it was at, and whether that one was
    still under way. ``last`` is empty if it came to its end."""

    before: list[str]
    last: str = ""
    inside: bool = False

    def done(self, step: str) -> int:
        """How often this had reached the disk."""
        return self.before.count(step) + (self.last == step and not self.inside)


class Cuts:
    """Runs something in a process of its own, and kills that one as the system would."""

    def __init__(self, garden: Garden) -> None:
        self.garden, self.steps = garden, garden.root.parents[2] / "steps"

    def name(self, file: str) -> str:
        """``S`` is the state, ``L`` the list of known secrets, and a day file goes by its source."""
        names = [f"t{n}" for n in range(9)]
        known = {
            key_of(x): x for x in [*names, *(f"codex:{_sid(n)}" for n in range(9))]
        }
        known = {
            key: re.sub(r"codex:[0-9-]+(.)", r"s\1", x) for key, x in known.items()
        }
        known[key_of(VALUE)] = "odd"
        if file == "state.json":
            return "S"
        if m := re.fullmatch(r"\d{4}-(\d\d-\d\d)-([0-9a-f]{12})\.txt", file):
            return f"{known.get(m[2], m[2])} {m[1]}"
        return "L" if file.endswith(".json") else file

    def at(self, last: int, inside: bool, act: Callable[[], object]) -> Cut:
        """Kill it at its step ``last``: inside a write, when the new file lies complete beside the old one, or right after
        it. A step 0 lets it live."""
        self.steps.write_text("")
        if (pid := os.fork()) == 0:
            code = 1
            try:
                self._watch(last, inside)
                act()
                code = 0
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        steps = [
            ("-" if x[0] == "-" else "") + self.name(x.lstrip("-"))
            for x in self.steps.read_text().split()
        ]
        if os.WIFSIGNALED(status):
            assert os.WTERMSIG(status) == signal.SIGKILL and len(steps) == last
            return Cut(steps[:-1], steps[-1], inside)
        assert os.WEXITSTATUS(status) == 0, steps
        return Cut(steps)

    def _watch(self, last: int, inside: bool) -> None:
        """Only in that other process, which ends right after."""
        steps = os.open(self.steps, os.O_WRONLY | os.O_APPEND)
        done = 0

        def step(real: Callable[..., None], mark: str) -> Callable[..., None]:
            def stepping(*args: Any, **how: Any) -> None:
                nonlocal done
                done += 1
                os.write(steps, f"{mark}{Path(args[-1]).name}\n".encode())
                if done == last and inside:
                    os.kill(os.getpid(), signal.SIGKILL)
                real(*args, **how)
                if done == last:
                    os.kill(os.getpid(), signal.SIGKILL)

            return stepping

        os.replace, os.unlink = step(os.replace, ""), step(os.unlink, "-")

    def every(self, act: Callable[[], object]) -> Iterator[Cut]:
        """Do it again and again from the same state, killed inside and right after each step in turn, and once to its end."""
        garden = self.garden
        folders = (garden.root.parent, garden.db.parent, garden.homes.codex)
        kept = [(f, f.with_name(f"{f.name}-kept")) for f in folders if f.exists()]
        for folder, copy in kept:
            shutil.copytree(folder, copy)
        for last in range(2, 400):
            cut = self.at(last // 2, not last % 2, act)
            yield cut
            for folder, copy in kept:
                shutil.rmtree(folder)
                shutil.copytree(copy, folder)
            if not cut.last:
                for _, copy in kept:
                    shutil.rmtree(copy)
                return
        raise AssertionError("it never came to its end")


@pytest.fixture
def cuts(garden: Garden) -> Cuts:
    return Cuts(garden)


def _named(garden: Garden) -> bool:
    """Whether the list of known secrets has the value on the disk."""
    return any(
        json.loads(p.read_text())["values"] for p in garden.beside.glob("*.json")
    )


def _shown(garden: Garden, capsys: pytest.CaptureFixture[str]) -> str:
    """Everything the commands say, also what would go if somebody forgot something."""
    capsys.readouterr()
    for words in (["find", "opens"], ["find", "opens", "--json"], ["status"]):
        assert harness_cli.main(["history", *words]) == 0
    assert harness_cli.main(["history", "forget", "t1", f"codex:{_sid(1)}"]) == 0
    return "".join(capsys.readouterr())


_WORD = re.compile(rb"\bw\d+\b")


def _words(garden: Garden) -> Counter[str]:
    return Counter(w.decode() for w in _WORD.findall(garden.texts()))


def _left_over(garden: Garden) -> list[str]:
    return [p.name for p in garden.root.parent.rglob("*.tmp")]


# --- every row of the map -------------------------------------------------------------------------------------------
#
# The steps of a run stand here in full, as S (the state), L (the list) and the day files by their source. Each case kills
# the run inside and after every one of them.


def _old_text(garden: Garden) -> None:
    """What stood there before: a thread and a session with the bare value, and a source whose very name is the value and
    that has an entry nobody can read."""
    garden.thread("t1")
    garden.say("t1", f"w1 {VALUE} opens it")
    garden.session(1, ("u1", f"{VALUE} opens w2"))
    garden.thread(VALUE)
    garden.say(VALUE, "w3 opens")
    garden.sql(
        f"INSERT INTO {_T3}messages VALUES('x',?,'r','user',0,'2026-03-09T06:00:00.000Z',NULL,'{{')",
        VALUE,
    )
    garden.run()
    assert len(garden.clear()) == 4


def _new_text(garden: Garden) -> None:
    """The value once more, then a session that names it, and one after that."""
    garden.thread("t2")
    garden.say("t2", f"w4 {VALUE} opens")
    garden.session(2, ("u1", f"w5 the password is {VALUE} ok"))
    garden.session(3, ("u1", "w6 opens"))


def _damage(path: Path) -> bytes:
    """Something else cuts the value in two and adds a line. Returns the file as it has to be once the value is out."""
    data = path.read_bytes().replace(VALUE.encode(), b"K7tulip\r\n@Rq2x")
    path.write_bytes(data + b"added by hand\n")
    return path.read_bytes().replace(b"K7tulip\r\n@Rq2x", NOTE.encode())


@pytest.mark.parametrize(
    ("case", "goes"),
    [("learns", False), ("learns", True), ("finishes", True)]
    + [("damaged", False), ("better rule", False)],
)
def test_a_run_is_killed_at_any_step_while_a_value_becomes_known(
    garden: Garden,
    cuts: Cuts,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    goes: bool,
) -> None:
    """``finishes``: the run before this one was killed right after the value was on the list. ``damaged``: then something else
    also changed a file that has the value. ``better rule``: a later version finds the value in an old text, whose source is
    long gone. With ``goes`` the source that named the value is no more when the next run comes."""
    _old_text(garden)
    before, damaged, clean = _words(garden), "", b""
    if case == "better rule":
        garden.thread("t3")
        garden.say("t3", f"w7 tulipword: {VALUE}")
        garden.run()
        garden.sql(f"DELETE FROM {_T3}threads WHERE thread_id='t3'")
        garden.run()
        _better_rule(monkeypatch)
        before["w7"] = 1
        new = list[str]()
        steps = "S L t3 S S s1 t1 odd S"
    else:
        _new_text(garden)
        new = ["w4", "w5", "w6"]
        steps = "S S t2 L s2 s3 s1 t1 odd t2 S"
        if case != "learns":
            assert cuts.at(4, False, garden.run).last == "L"
            steps = "S s1 t1 odd t2 S S s2 s3 S"
        if case == "damaged":
            path = garden.root / "2026/03/09" / f"2026-03-09-{key_of('t1')}.txt"
            clean, damaged = _damage(path), str(path.relative_to(garden.root))
    yesterday = history_night.health(NOW + timedelta(hours=1)).state
    cut = None
    for cut in cuts.every(garden.run):
        named, lost = _named(garden), False
        assert named or not cut.done("L"), cut
        # 1. No answer shows a value that is on the list.
        assert not named or VALUE not in _shown(garden, capsys), cut
        # 4. No word is gone.
        assert _words(garden) >= before, cut
        # 3. It is noticed, from the moment it said that it began until it says that it ended.
        health = history_night.health(NOW + timedelta(hours=1)).state
        if cut.done("S") in range(1, steps.count("S")):
            assert health == "died", cut
        elif not cut.done("S"):
            assert health == yesterday, cut
        else:
            assert health == ("failed" if damaged else "good"), cut
        assert bool(_left_over(garden)) == cut.inside, cut
        said = Counter(before)
        said.update(new)
        if goes:
            garden.file(2).unlink()
            # What nobody has read or learned nobody can know.
            lost = not named
            said -= Counter([] if garden.text(f"codex:{_sid(2)}") else ["w5"])
        report = garden.run(now=NOW + timedelta(hours=2))
        # The next run finishes it.
        assert not report.stopped and _left_over(garden) == [], cut
        assert report.damaged == [damaged] * bool(damaged), cut
        run = garden.state().run
        assert (run["good"] == run["ended"]) is not bool(damaged), cut
        # 2. No file of ours has the value.
        assert lost or garden.clear() == [], cut
        assert _words(garden) == said, cut
        assert lost or VALUE not in _shown(garden, capsys), cut
        if damaged:
            assert (garden.root / damaged).read_bytes() == clean, cut
        else:
            again = garden.run()
            assert (again.read, again.written, again.unread) == (0, 0, report.unread)
    # The files of a day stand in the order of their names, which are no words.
    assert cut and " ".join(cut.before).replace(" 03-09", "") == steps


def test_a_run_is_killed_at_any_step_while_a_helper_becomes_known(
    garden: Garden, cuts: Cuts
) -> None:
    """Whoever forgets a session forgets its helpers. Which ones those are is known before the text of a helper is there."""
    garden.session(1, ("u1", "w1 begins"))
    garden.run()
    garden.session(
        2,
        ("u1", "w2 helps"),
        parent_thread_id=_sid(1),
    )
    garden.session(3, ("u1", "w3 is alone"))
    helped, cut = 0, None
    for cut in cuts.every(garden.run):
        helped += bool(garden.text(f"codex:{_sid(2)}"))
        # Nobody can read again whose helper it was.
        garden.file(2).unlink()
        history.forget([f"codex:{_sid(1)}"], apply=True)
        assert history_find.find(["helps"]).hits == [], cut
        garden.run()
        assert _words(garden) == Counter(["w3"]), cut
    assert cut and " ".join(cut.before) == "S S S s2 03-09 s3 03-09 S" and helped > 2


def test_a_command_to_forget_is_killed_at_any_step(garden: Garden, cuts: Cuts) -> None:
    garden.thread("t1")
    garden.say("t1", "w1 Do not tell her.")
    garden.say("t1", "w2 Not today.", at=START + timedelta(days=1), id="later")
    garden.thread("t2")
    garden.say("t2", "w3 Tell everyone.")
    garden.run()
    cut = None
    for cut in cuts.every(lambda: history.forget(["t1"], apply=True)):
        decided = "S" in cut.before or (cut.last == "S" and not cut.inside)
        # From the decision on no answer has it, whatever is still there.
        assert bool(history_find.find(["w1"]).hits) is not decided, cut
        garden.run()
        assert ("w1" in _words(garden)) is ("w2" in _words(garden)) is not decided, cut
        assert _words(garden)["w3"] == 1 and _left_over(garden) == [], cut
    assert cut and cut.before == ["S", "-t1 03-09", "-t1 03-10"]


# --- secrets -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["K7tulip@\nRq2x opens", "x" * 72 + f" {VALUE} opens"])
def test_a_name_made_of_first_words_shows_no_part_of_a_value(
    garden: Garden, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    """It is shortened and put on one line, and a part of a value is no secret to any rule."""
    garden.session(1, ("u1", text))
    garden.run()
    # Listed, and the file as it was: somebody brought back an old copy, or a search began before the run.
    before = {p: p.read_bytes() for p in garden.root.rglob("*-*.txt")}
    garden.session(2, ("u1", f"the password is {VALUE} ok"))
    garden.run()
    assert garden.clear() == []
    for path, data in before.items():
        path.write_bytes(data)
    assert "K7tul" not in _shown(garden, capsys).replace(" ", "")


def test_an_answer_never_mixes_two_moments(
    garden: Garden, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """While somebody searches, a run learns a value or a person forgets a thread. Then it looks again, and only once."""
    garden.thread("t1")
    garden.say("t1", f"{VALUE} opens it")
    garden.thread("t2")
    garden.say("t2", "Nothing opens.")
    garden.run()
    real = history_find.candidates
    meanwhile: list[Callable[[], object]] = []

    def slow(*args: Any) -> list[Path]:
        found = list(real(*args))
        texts = {p: p.read_bytes() for p in found}
        if meanwhile:
            meanwhile.pop(0)()
            # What this search has read already is as it was.
            for path, data in texts.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        return found

    monkeypatch.setattr(history_find, "candidates", slow)

    def names() -> None:
        garden.session(1, ("u1", f"the password is {VALUE} ok"))
        garden.run()

    meanwhile.append(names)
    assert [hit.text for hit in history_find.find(["opens"]).hits] == [
        "Nothing opens.",
        f"{NOTE} opens it",
    ]
    meanwhile.append(lambda: history.forget(["t2"], apply=True))
    assert [h.thread for h in history_find.find(["opens"]).hits] == ["t1"]
    meanwhile += [
        lambda: history.forget(["x"], apply=True),
        lambda: history.forget(["y"], apply=True),
    ]
    assert harness_cli.main(["history", "find", "opens"]) == 75
    assert "being updated" in capsys.readouterr().err


def test_an_answer_says_that_a_run_is_writing(
    garden: Garden, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Some of it is newer than the rest then. It still comes: a first run can take an hour."""
    garden.thread("t1")
    garden.say("t1", "One opens.")
    garden.run()
    says = "The text is being written at this moment"
    assert not history_find.find(["opens"]).updating
    assert harness_cli.main(["history", "find", "opens"]) == 0
    assert says not in capsys.readouterr().out
    with files.exclusive_lock(garden.root / ".lock"):
        assert harness_cli.main(["history", "find", "opens"]) == 0
        out = capsys.readouterr().out
        assert says in out and "One opens." in out
    # One that began and ended while this looked.
    real = history_find.candidates

    def slow(*args: Any) -> list[Path]:
        garden.run(now=NOW + timedelta(hours=1))
        return list(real(*args))

    monkeypatch.setattr(history_find, "candidates", slow)
    assert harness_cli.main(["history", "find", "opens", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["updating"] is True


def test_a_hit_says_what_could_not_be_read_before_the_state_knows(
    garden: Garden, cuts: Cuts
) -> None:
    path = garden.session(1, ("u1", "One opens."))
    with path.open("ab") as out:
        out.write(b"torn\n")
    assert cuts.at(6, False, garden.run).last.startswith("s1")
    assert garden.state().unread == {}
    assert [hit.unread for hit in history_find.find(["opens"]).hits] == [1]


def test_a_file_of_the_text_that_is_missing_is_written_again_or_named(
    garden: Garden,
) -> None:
    for n in (1, 2):
        garden.thread(f"t{n}")
        for day in range(2):
            at = START + timedelta(days=day)
            garden.say(f"t{n}", f"w{n}{day}", at=at, id=f"{n}-{day}")
    garden.run()
    before = garden.texts()
    folder = garden.root / "2026/03/10"
    (folder / f"2026-03-10-{key_of('t1')}.txt").unlink()
    report = garden.run()
    assert (report.read, report.written, report.unread) == (1, 1, {})
    assert garden.texts() == before
    # Nobody can write it again if its source is gone, before or after.
    garden.sql(f"DELETE FROM {_T3}threads WHERE thread_id='t1'")
    (folder / f"2026-03-10-{key_of('t1')}.txt").unlink()
    assert garden.run().unread == {key_of("t1"): 1}
    garden.sql(f"DELETE FROM {_T3}threads WHERE thread_id='t2'")
    assert garden.run().unread == {key_of("t1"): 1}
    (folder / f"2026-03-10-{key_of('t2')}.txt").unlink()
    for _ in range(2):
        assert garden.run().unread == {key_of("t1"): 1, key_of("t2"): 1}
    assert history_find.status()["unread"] == {key_of("t1"): 1, key_of("t2"): 1}


def test_nothing_stands_twice_when_a_value_becomes_known_on_the_way(
    garden: Garden,
) -> None:
    """Files that this run adds to have it still, and what is compared with them has the note."""
    garden.thread("t1")
    garden.say("t1", f"w1 {VALUE} opens")
    garden.session(1, ("u1", f"w2 {VALUE} opens"))
    garden.run()
    # The same source names it after it used it once more, another one goes on, and a third one repeats the second.
    garden.say("t1", f"w3 {VALUE} opens")
    garden.say("t1", f"w4 the password is {VALUE} ok")
    garden.session(1, ("u2", "w5 opens"))
    said = ("u1", f"w2 {VALUE} opens"), ("u3", "w6 opens")
    garden.session(2, *said, forked_from_id=_sid(1))
    garden.run()
    assert _words(garden) == Counter(["w1", "w2", "w3", "w4", "w5", "w6"])
    assert garden.clear() == [] and b"other words" not in garden.texts()


def test_a_forgotten_teacher_teaches_all_the_same(garden: Garden, cuts: Cuts) -> None:
    garden.thread("t1")
    garden.say("t1", f"{VALUE} opens it")
    garden.thread("t2")
    garden.say("t2", f"the password is {VALUE} ok")
    for cut in cuts.every(garden.run):
        if _named(garden):
            history.forget(["t2"], apply=True)
            garden.run()
            assert garden.clear() == [] and not garden.text("t2"), cut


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
    assert len(history.forget([VALUE], apply=True).files) == 1


def test_a_value_that_a_line_end_cuts_leaves_no_part_behind(garden: Garden) -> None:
    garden.session(1, ("u1", "K7tul\nip@Rq2x opens it"))
    garden.run()
    garden.session(2, ("u1", f"the password is {VALUE} ok"))
    garden.run()
    assert garden.clear() == []
    (hit,) = history_find.find(["opens"]).hits
    assert hit.where == f'seed-box / "{NOTE} opens it"'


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
    garden: Garden, cuts: Cuts
) -> None:
    """Those looked in another place, and refused a folder with anything in it that they do not know."""
    assert garden.root.name == "history-text"
    for _ in cuts.every(garden.run):
        names = (
            {p.name for p in garden.root.iterdir()}
            if garden.root.exists()
            else set[str]()
        )
        assert {n for n in names if n[0] != "."} <= {"state.json"}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        # Another version may seal another state in another way. That is not a damaged one.
        ({"form": 6, "seal": "0", "state": []}, "history_form_changed"),
        ({"form": 4}, "history_form_changed"),
        ({"zone": "Asia/Kolkata"}, "history_zone_changed"),
        ({"seal": "0" * 64}, "history_state_damaged"),
        ({"seal": None}, "history_state_damaged"),
        ({"state": None}, "history_state_damaged"),
        ({"forgotten": {}}, "history_state_damaged"),
        ({"more": 1}, "history_state_damaged"),
        ({"beside": 1}, "history_state_damaged"),
        ("[]", "history_state_damaged"),
        ("{}", "history_state_damaged"),
        ("{", "history_state_damaged"),
        (None, "history_dir_not_empty"),
    ],
)
def test_a_folder_whose_state_is_not_understood_is_left_alone(
    garden: Garden,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any] | str | None,
    code: str,
) -> None:
    garden.thread("t1")
    garden.say("t1", "Dig.")
    garden.run()
    history.forget(["t2"], apply=True)
    path = garden.root / "state.json"
    whole = json.loads(path.read_text())
    if isinstance(change, dict):
        # Any name that the file itself does not have goes into the state inside it.
        there = change.keys() <= {*whole, "beside"}
        (whole if there else whole["state"]).update(change)
        change = json.dumps(whole)
    if change is None:
        path.unlink()
    else:
        path.write_text(change)
    garden.say("t1", "Rest.")
    before = {p: p.read_bytes() for p in garden.root.rglob("*") if p.is_file()}
    says = {
        "history_state_damaged": "Bring back a good copy.",
        "history_form_changed": "Use that version",
    }
    for words in (["write"], ["find", "dig"], ["status"], ["forget", "t1", "--apply"]):
        assert harness_cli.main(["history", *words]) == 1
        out, err = capsys.readouterr()
        assert out == "" and err.startswith(f"{code}: ") and says.get(code, "") in err
    assert {p: p.read_bytes() for p in garden.root.rglob("*") if p.is_file()} == before


def test_a_run_clears_what_a_killed_one_left_and_nothing_else(garden: Garden) -> None:
    """It can hold words and values. What only looks like ours is somebody else's."""
    garden.thread("t1")
    garden.say("t1", "Dig.")
    garden.run()
    folder, end = garden.root / "2026/03/09", f"{'a1' * 8}.tmp"
    text, (known,) = f"2026-03-09-{key_of('t1')}.txt", garden.beside.iterdir()
    ours = [garden.root / f".state.json.{end}", garden.beside / f".{known.name}.{end}"]
    ours += [folder / f".{text}.{end}"]
    foreign = [
        folder / f".letter.txt.{end}",
        folder / f".{text}.bak.{end}",
        folder / f".{text}.tmp",
        folder / f"{text}.{end}",
        folder / f".state.json.{end}",
        folder.parent / f".{text}.{end}",
        garden.root / f".{text}.{end}",
        garden.beside / f".state.json.{end}",
        # The list of another text, which may be written at this moment.
        garden.beside / f".{'0' * 12}.json.{end}",
        garden.root.parent / f".state.json.{end}",
    ]
    for path in (*ours, *foreign):
        path.write_text(VALUE)
    link, inner = folder / f".{text}.{'b2' * 8}.tmp", folder / f".{text}.{'c3' * 8}.tmp"
    link.symlink_to(foreign[0])
    inner.mkdir()
    (inner / "letter.txt").write_text("mine")
    garden.run()
    assert [p for p in ours if p.exists()] == []
    assert {p.read_text() for p in foreign} == {VALUE} and link.is_symlink()
    assert (inner / "letter.txt").read_text() == "mine"


# --- any order of changes, ended anywhere --------------------------------------------------------------------------


class World:
    """Sources that change as they like. It knows what they say now."""

    def __init__(self, garden: Garden, r: random.Random) -> None:
        self.garden, self.r, self.words = garden, r, 0
        # What each source says now, by message.
        self.said: dict[str, dict[str, str]] = {}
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
                mine[mid] = word

    def now(self) -> set[str]:
        return {word for said in self.said.values() for word in said.values()}


@pytest.mark.parametrize("seed", range(12))
def test_whatever_happens_no_word_is_lost_that_stood_in_the_text(
    garden: Garden, cuts: Cuts, capsys: pytest.CaptureFixture[str], seed: int
) -> None:
    r = random.Random(seed)
    world = World(garden, r)
    ever, killed, good = set[str](), 0, 0
    for step in range(16):
        for _ in range(r.randrange(1, 6)):
            world.change()
        if step == 9 and seed % 2:
            garden.session(99, ("u1", f"the password is {VALUE} ok"))
        elif step == 9:
            garden.thread("t0")
            garden.say("t0", f"the password is {VALUE} ok", id="names")
        end = r.choice([0, 0, r.randrange(1, 14), r.randrange(1, 7)])
        if end:
            died = bool(cuts.at(end, r.random() < 0.5, garden.run).last)
            killed += died
            whole = not died
        else:
            ask, most = iter(range(10**6)), r.choice([10**6, r.randrange(12)])
            whole = not garden.run(
                stop=lambda ask=ask, most=most: next(ask) >= most
            ).stopped
        count = _words(garden)
        there = {*count}
        assert set(count.values()) <= {1}, (seed, step)
        assert ever <= there, (seed, step, ever - there)
        ever |= there
        if garden.root.exists() and _named(garden):
            assert VALUE not in _shown(garden, capsys), (seed, step)
            assert not whole or garden.clear() == [], (seed, step)
        if whole:
            good += 1
            assert world.now() <= there and garden.state().unread == {}
            assert step < 9 or _named(garden)
    assert killed > 1 and good > 1
    garden.run()
    # Doing it all again changes nothing.
    before = {p: p.stat().st_ino for p in garden.root.rglob("*.txt")}
    garden.read_nothing()
    assert garden.run().written == 0
    assert {p: p.stat().st_ino for p in garden.root.rglob("*.txt")} == before


@pytest.mark.parametrize("how", ["gone", "damaged"])
def test_a_new_list_of_secrets_is_never_left_with_gaps(
    garden: Garden, cuts: Cuts, how: str
) -> None:
    """The run that starts it is killed anywhere. Then the usual one refuses still, or knows what every source names."""
    garden.thread("t0")
    garden.say("t0", "Dig.")
    garden.thread("t1")
    garden.say("t1", f"the password is {VALUE} ok")
    garden.run()
    (path,) = garden.beside.iterdir()
    path.unlink() if how == "gone" else path.write_text("{")
    refused = 0
    for cut in cuts.every(lambda: garden.run(new_secrets=True)):
        garden.thread("t2")
        garden.say("t2", f"{VALUE} opens it")
        try:
            garden.run()
        except HarnessError as exc:
            assert exc.code == "history_secrets_lost", cut
            refused += 1
            history.may_begin_a_list()
            garden.run(new_secrets=True)
        assert garden.clear() == [] and garden.text("t2"), cut
        assert garden.texts().count(b"password is") == 1, cut
        if how == "damaged":
            # It stays, for whoever wants to look at it.
            assert path.with_suffix(".lost").read_text() == "{", cut
    assert refused > 1


def test_a_person_is_told_what_a_new_list_means_and_cannot_start_one_by_mistake(
    garden: Garden, capsys: pytest.CaptureFixture[str]
) -> None:
    garden.session(1, ("u1", f"the password is {VALUE} ok"))
    command = ["history", "write", "--new-secrets"]
    assert harness_cli.main(["history", "write"]) == 0
    capsys.readouterr()
    assert harness_cli.main(command) == 1
    out, err = capsys.readouterr()
    assert "in order" in err and "Starting" not in err and out == ""
    for path in garden.beside.iterdir():
        path.write_text("{")
    with files.exclusive_lock(garden.root / ".lock"):
        assert harness_cli.main(command) == 75
    assert "Starting" not in capsys.readouterr().err
    assert harness_cli.main(command) == 0
    out, err = capsys.readouterr()
    assert err.startswith("Starting a new list of known secrets: ") and "1 had" in out
    assert history_find.status()["remembered_secrets"] == 1


# --- a better rule ---------------------------------------------------------------------------------------------------


def _better_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later version that finds the value after a word it did not know before."""
    find = credential_text.find

    def better(text: str) -> list[credential_text.Found]:
        at = text.find("tulipword: ") + 11
        if at < 11 or not text.startswith(VALUE, at):
            return find(text)
        end = at + len(VALUE)
        return [*find(text), credential_text.Found(at, end, "password", True)]

    monkeypatch.setattr(credential_text, "find", better)
    monkeypatch.setattr(history_known, "VERSION", "0123456789abcdef")


def test_a_better_rule_can_be_stopped_and_starts_again(
    garden: Garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its version is noted when every file was done."""
    garden.thread("t1")
    for day in range(1, 5):
        said = f"tulipword: {VALUE}" if day == 2 else f"Dig {day}. {VALUE}"
        at = datetime(2026, 2, day, tzinfo=UTC)
        garden.say("t1", said, at=at, id=f"d{day}")
    garden.run()
    garden.sql(f"DELETE FROM {_T3}messages")
    old = garden.state().rule
    _better_rule(monkeypatch)
    asked = iter([False] * 3)
    assert garden.run(stop=lambda: next(asked, True)).stopped
    assert garden.state().rule == old and garden.clear()
    assert VALUE not in str(history_find.find(["dig"]).hits)
    assert not garden.run().stopped
    assert garden.state().rule == history_known.VERSION and garden.clear() == []


# --- how it stands ---------------------------------------------------------------------------------------------------


def test_a_first_night_without_a_word_is_a_good_one(
    garden: Garden, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness_cli.main(["history", "status"]) == 0
    assert "No text yet." in capsys.readouterr().out
    garden.run()
    assert harness_cli.main(["history", "status"]) == 0
    out = capsys.readouterr().out
    assert "Nothing was said yet." in out and "The text goes up to 11 Mar" in out


def test_status_tells_of_one_moment(
    garden: Garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    garden.run()
    looks: list[history_state.Settings] = []
    real = history_state.look

    def look(config: history_state.Settings) -> history_state.State | None:
        looks.append(config)
        return real(config)

    for module in (history_find, history_night):
        monkeypatch.setattr(module, "look", look)
    assert harness_cli.main(["history", "status"]) == 0
    assert len(looks) == 1


def test_everything_the_owner_typed_needs_no_word(garden: Garden) -> None:
    garden.thread("t1")
    garden.say("t1", "Dig.")
    garden.say("t1", "Dug.", role="assistant")
    garden.say("t1", "Rest.")
    garden.run()
    assert [h.text for h in history_find.find([], owner=True).hits] == ["Rest.", "Dig."]
    with pytest.raises(HarnessError, match="history_words_missing"):
        history_find.find([])


def test_without_words_only_the_newest_days_are_opened(
    garden: Garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    garden.thread("t1")
    for day in range(1, 9):
        garden.say(
            "t1", f"Day {day}.", at=datetime(2026, 2, day, tzinfo=UTC), id=f"d{day}"
        )
    garden.run()
    looked: list[Path] = []
    real = Path.read_bytes

    def read(path: Path) -> bytes:
        looked.append(path)
        return real(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    page = history_find.find([], owner=True, limit=2)
    assert [hit.text for hit in page.hits] == ["Day 8.", "Day 7."] and page.more
    assert len([p for p in looked if p.name.startswith("2026-")]) == 3
