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
from collections.abc import Callable, Iterable, Iterator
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
    history_sessions,
    history_state,
)
from harness_core.errors import HarnessError
from harness_core.history_sessions import Homes
from harness_core.history_text import key_of
from harness_core.memory import stores

NOW = datetime(2026, 3, 11, 1, 0, tzinfo=UTC)
START = datetime(2026, 3, 9, 6, 0, tzinfo=UTC)
VALUE = "K7tulip@Rq2x"
OTHER = "Rose7@Lq5z"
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
            f"INSERT INTO {_T3}messages VALUES(?,?,'r',?,?,?,NULL,?)",
            mid,
            tid,
            over.get("role", "user"),
            over.get("streaming", 0),
            _stamp(at),
            body,
        )
        return mid

    def file(self, n: int) -> Path:
        folder = self.homes.codex / "sessions" / "2026" / "03" / "10"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"rollout-2026-03-10T10-00-{n:02d}-{_sid(n)}.jsonl"

    def session(
        self, n: int, *said: tuple[str, str], at: datetime | None = None, **meta: Any
    ) -> Path:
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
                line = {"timestamp": _stamp(at or self.at()), **row}
                out.write(json.dumps(line, separators=(",", ":")).encode() + b"\n")
        return path

    def run(self, **over: Any) -> history.Report:
        return history.write(self.homes, now=over.pop("now", NOW), **over)

    def text(self, name: str, day: str = "2026-03-09") -> str:
        path = self.root.joinpath(*day.split("-")) / f"{day}-{key_of(name)}.txt"
        return path.read_text() if path.exists() else ""

    def texts(self) -> bytes:
        """All day files, read without any code of the text's own."""
        return b"\n".join(p.read_bytes() for p in sorted(self.root.rglob("*.txt")))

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
        if file.endswith(".tmp"):
            return "T"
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
            for folder in folders:
                shutil.rmtree(folder, ignore_errors=True)
            for folder, copy in kept:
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


def _on_list(garden: Garden, value: str) -> bool:
    """Whether the list on the disk has this value."""
    path = history_state.settings().secrets
    return path.exists() and history_known.Known(path).clean(value) != value


def _shown(
    garden: Garden, capsys: pytest.CaptureFixture[str], *words: str, hits: bool = True
) -> str:
    """Everything the commands say, also what would go if somebody forgot something. The search has to find something,
    otherwise nothing is proved by it."""
    capsys.readouterr()
    said = ""
    for form in ([], ["--json"]):
        asked = ["history", "find", *(words or ["opens"]), "--limit", "9999", *form]
        assert harness_cli.main(asked) == 0
        said += capsys.readouterr().out
    assert json.loads(said.splitlines()[-1])["hits"] or not hits
    assert harness_cli.main(["history", "status"]) == 0
    assert harness_cli.main(["history", "forget", "t1", f"codex:{_sid(1)}"]) == 0
    return said + "".join(capsys.readouterr())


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
    garden.thread("t5")
    garden.say("t5", "w8 opens")
    garden.thread(VALUE)
    garden.say(VALUE, "w3 opens")
    garden.sql(
        f"INSERT INTO {_T3}messages VALUES('x',?,'r','user',0,'2026-03-09T06:00:00.000Z',NULL,'{{')",
        VALUE,
    )
    garden.run()
    assert len(garden.clear()) == 4


def _new_text(garden: Garden) -> None:
    """The value once more, then a session that names it, and one after that. And one of the old threads is gone."""
    garden.sql(f"DELETE FROM {_T3}threads WHERE thread_id='t5'")
    garden.thread("t2")
    garden.say("t2", f"w4 {VALUE} opens")
    garden.session(2, ("u1", f"w5 the password is {VALUE} ok"))
    garden.session(3, ("u1", "w6 opens"))


def _leave(garden: Garden) -> None:
    """What a kill inside a write leaves behind, with the bare value."""
    path = garden.root / "2026/03/09" / f"2026-03-09-{key_of('t2')}.txt"
    left = path.with_name(f".{path.name}.{'d4' * 8}.tmp")
    left.write_text(f"w4 {VALUE}")
    # Somebody sets the clock back meanwhile.
    later = (NOW + timedelta(days=9999)).timestamp()
    os.utime(left, (later, later))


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
        steps = "S L t3 S s1 t1 odd S S S"
    else:
        _new_text(garden)
        new = ["w4", "w5", "w6"]
        steps = "S S t2 L s2 s3 t5 s1 t1 odd t2 S S"
        if case != "learns":
            # Two were killed: one inside the file that got the bare value, and one right after the list had it.
            assert cuts.at(3, True, garden.run).last == "t2 03-09"
            left = _left_over(garden)
            assert cuts.at(5, False, garden.run).last == "L" and left
            _leave(garden)
            steps = "S -T s1 t1 odd t2 S S s2 s3 t5 S"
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
        if case in ("learns", "better rule"):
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
    assert cut and " ".join(cut.before) == "S S s2 03-09 s3 03-09 S" and helped > 2


@pytest.mark.parametrize("which", ["the command", "the next run"])
def test_what_was_forgotten_goes_wherever_a_kill_comes(
    garden: Garden, cuts: Cuts, which: str
) -> None:
    """A thread with its session, a helper of that one, whose own helper has an earlier name, and a file that something else
    damaged."""
    garden.thread("t1", _sid(6))
    garden.say("t1", "w1 Do not tell her.")
    garden.say("t1", "w2 Not today.", at=START + timedelta(days=1), id="later")
    garden.session(6, ("u1", "w3 Said in a terminal."))
    garden.session(7, ("u1", "w4 It helps."), parent_thread_id=_sid(6))
    garden.thread("t2")
    garden.say("t2", "w9 Tell everyone.")
    garden.run()
    garden.session(5, ("u1", "w5 It helps the helper."), parent_thread_id=_sid(7))
    path = garden.root / "2026/03/10" / f"2026-03-10-{key_of('t1')}.txt"
    path.write_bytes(path.read_bytes() + b"by hand\n")
    garden.say("t1", "w6 Or later.", id="last")

    def command() -> object:
        return history.forget(["t1"], apply=True)

    if which == "the next run":
        assert cuts.at(1, False, command).last == "S"
    cut = None
    for cut in cuts.every(command if which == "the command" else garden.run):
        decided = which == "the next run" or cut.done("S") > 0
        # From the decision on no answer has it, whatever is still there.
        assert bool(history_find.find(["w1"]).hits) is not decided, cut
        report = garden.run()
        left = Counter(["w9"] if decided else ["w1", "w2", "w3", "w4", "w5", "w9"])
        assert _words(garden) == left and _left_over(garden) == [], cut
        assert bool(report.damaged) is not decided, cut
    gone = ["-s6 03-09", "-s7 03-09", "-t1 03-09", "-t1 03-10"]
    assert cut and sorted(x for x in cut.before if x != "S") == gone
    assert cut.before[0] == "S" and len(cut.before) == (5 if which[4] == "c" else 7)


def test_a_first_run_shows_nothing_until_one_went_through_all_sources(
    garden: Garden, cuts: Cuts, capsys: pytest.CaptureFixture[str]
) -> None:
    """What stands in the text by then can be a secret that a later source names."""
    garden.thread("t1")
    garden.say("t1", f"w1 {VALUE} opens")
    # Nobody will ever read this one. It is named, and does not keep the search shut.
    garden.file(1).write_bytes(b"torn\n")
    garden.session(2, ("u1", f"w2 the password is {VALUE} ok"))
    torn, shut, cut = f"codex:{_sid(1)}", 0, None
    for cut in cuts.every(garden.run):
        state = history_state.look(history_state.settings())
        if state and "whole" not in state.run:
            shut += 1
            capsys.readouterr()
            for words in (["find", "opens"], ["forget", "t1"]):
                assert harness_cli.main(["history", *words]) == 75, cut
            out = "".join(capsys.readouterr())
            assert out.count("not finished yet") == 2 and VALUE not in out, cut
            # The name of a source can be its first words.
            assert not history_find.status()["unread"].keys() & {torn}, cut
        # A stop is no end of it.
        garden.run(stop=lambda: True)
        garden.run()
        assert garden.clear() == [] and _words(garden) == Counter(["w1", "w2"]), cut
        assert VALUE not in _shown(garden, capsys), cut
        assert garden.run().unread == {torn: 1}, cut
    assert cut and cut.before.count("L") == 2 and shut > 8


def test_the_state_is_stored_after_every_two_hundred_sources(
    garden: Garden, cuts: Cuts
) -> None:
    garden.run()
    with closing(sqlite3.connect(garden.db)) as db:
        for n in range(205):
            db.execute(
                f"INSERT INTO {_T3}threads VALUES(?,'p1','Bed',NULL,NULL,'{{}}')",
                (f"x{n}",),
            )
            body = json.dumps({"text": f"w{n} {OTHER if n % 9 else VALUE}"})
            db.execute(
                f"INSERT INTO {_T3}messages VALUES(?,?,'r','user',0,?,NULL,?)",
                (f"m{n}", f"x{n}", _stamp(START), body),
            )
        db.commit()
    said = Counter(f"w{n}" for n in range(205))
    state = garden.root.parent
    shutil.copytree(state, state.with_name("before"))
    for inside in (True, False):
        # The state, its links, two hundred files, and the state once more.
        cut = cuts.at(203, inside, garden.run)
        assert cut.last == "S" and cut.done("S") == 3 - inside
        assert len(garden.state().read) == (0 if inside else 200)
        report = garden.run()
        assert (report.read, report.written) == ((205, 5) if inside else (5, 5))
        assert _words(garden) == said and _left_over(garden) == []
        shutil.rmtree(state)
        shutil.copytree(state.with_name("before"), state)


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


def test_what_would_be_forgotten_is_an_answer_like_any_other(
    garden: Garden, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It shows titles and first words. A value that becomes known meanwhile is not among them, and who may not search does
    not get it."""
    garden.session(1, ("u1", f"{VALUE} opens it"))
    garden.run()
    real, meanwhile = history_days.Days.read, [True]

    def slow(days: history_days.Days, path: Path) -> Any:
        doc = real(days, path)
        if meanwhile:
            meanwhile.pop()
            known = history_known.Known(history_state.settings().secrets)
            known.learn("password", VALUE)
            known.use()
            known.save()
        return doc

    with monkeypatch.context() as patch:
        patch.setattr(history_days.Days, "read", slow)
        going = history.forget([f"codex:{_sid(1)}"], apply=False)
    assert going.names == [f'seed-box / "{NOTE} opens it"']
    monkeypatch.setattr(stores, "caller", lambda: "codex")
    assert harness_cli.main(["history", "forget", f"codex:{_sid(1)}"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("history_not_for_caller")


def test_whoever_looks_for_a_secret_does_not_learn_where_it_stands(
    garden: Garden, cuts: Cuts
) -> None:
    """Neither by a hit, nor by its title or project, by a damaged file, or by the word that there is more."""
    for n in range(3):
        garden.thread(f"t{n}")
        garden.say(f"t{n}", f"use {VALUE} it opens")
    garden.sql(f"UPDATE {_T3}threads SET title=? WHERE thread_id='t0'", f"Bed {VALUE}")
    garden.run()
    damaged = garden.root / "2026/03/09" / f"2026-03-09-{key_of('t2')}.txt"
    damaged.write_bytes(damaged.read_bytes() + b"by hand\n")
    garden.session(1, ("u1", f"the password is {VALUE} ok"))
    assert cuts.at(3, False, garden.run).last == "L"
    assert VALUE.encode() in garden.texts()
    for limit in (1, 2, 20):
        page = history_find.find([VALUE], limit=limit)
        assert page.hits == [] and not page.more, limit
    # Nor with a second word, or with a part of it. A damaged file needs every word too, and only in what is left.
    for words in ([VALUE, "zz"], [VALUE, "opens"], ["K7tulip", "zz"], ["opens", "zz"]):
        assert history_find.find(words, limit=1) == history_find.find(["none", "zz"])
    assert len(history_find.find(["use", "opens"]).hits) == 3
    # A damaged file has no name to compare, so it is shown for any project.
    for project, texts in ((VALUE, 0), (f"bed {VALUE}", 0), ("bed t1", 1), ("bed", 2)):
        found = history_find.find(["opens"], project=project).hits
        assert [hit.who for hit in found if hit.who != "Damaged"] == ["Owner"] * texts
    # What is hidden takes no place from what is left.
    page = history_find.find(["opens"], limit=2)
    assert len(page.hits) == 2 and page.more
    assert [hit.who for hit in history_find.find(["opens"]).hits][-1] == "Damaged"


def test_a_title_that_is_hidden_does_not_stand_for_the_others(
    garden: Garden, cuts: Cuts
) -> None:
    """A thread whose title matches is one hit, for the newest day on which something of it is left to show."""
    garden.thread("t1")
    garden.sql(f"UPDATE {_T3}threads SET title='The tulip bed'")
    garden.say("t1", "w1")
    garden.run()
    garden.sql(f"UPDATE {_T3}threads SET title=?", f"Bed {VALUE}")
    garden.say("t1", "w2", at=START + timedelta(days=1), id="d2")
    # The older day still has the older title when the run ends.
    first = garden.root / "2026/03/09" / f"2026-03-09-{key_of('t1')}.txt"
    before = first.read_bytes()
    garden.run()
    first.write_bytes(before)
    garden.session(1, ("u1", f"the password is {VALUE} ok"))
    assert cuts.at(3, False, garden.run).last == "L"
    assert [hit.text for hit in history_find.find(["tulip"]).hits] == ["The tulip bed"]
    assert len(history_find.find(["bed"]).hits) == 1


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
    # One that began and ended while this looked, in the same second as the one before.
    real = history_find.candidates

    def slow(*args: Any) -> list[Path]:
        garden.say("t1", f"More {garden.count} opens.")
        garden.run()
        return list(real(*args))

    monkeypatch.setattr(history_find, "candidates", slow)
    assert harness_cli.main(["history", "find", "opens", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["updating"] is True


def test_a_hit_says_what_could_not_be_read_before_the_state_knows(
    garden: Garden, cuts: Cuts
) -> None:
    garden.run()
    path = garden.session(1, ("u1", "One opens."))
    with path.open("ab") as out:
        out.write(b"torn\n")
    assert cuts.at(3, False, garden.run).last.startswith("s1")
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


def test_a_message_that_is_gone_with_its_file_is_counted_as_lost(
    garden: Garden,
) -> None:
    """The source is still there and has other words. Only the old file had these."""
    garden.thread("t1")
    garden.say("t1", "w1", id="one")
    garden.say("t1", "w2", id="two", at=START + timedelta(days=1))
    garden.run()
    garden.sql(f"DELETE FROM {_T3}messages WHERE message_id='one'")
    (garden.root / "2026/03/09" / f"2026-03-09-{key_of('t1')}.txt").unlink()
    for _ in range(2):
        assert garden.run().unread == {"t1": 1}
    garden.say("t1", "w3", id="three", at=START + timedelta(days=1))
    assert garden.run().unread == {"t1": 1}
    garden.sql(f"DELETE FROM {_T3}threads WHERE thread_id='t1'")
    assert garden.run().unread == {"t1": 1}


def test_a_file_that_somebody_brings_back_is_cleaned_with_the_next_change(
    garden: Garden,
) -> None:
    garden.thread("t1")
    garden.say("t1", f"w1 {VALUE}")
    garden.run()
    path = garden.root / "2026/03/09" / f"2026-03-09-{key_of('t1')}.txt"
    old = path.read_bytes()
    garden.session(1, ("u1", f"the password is {VALUE} ok"))
    garden.run()
    path.write_bytes(old)
    garden.say("t1", "w2")
    garden.run()
    assert garden.clear() == [] and _words(garden) == Counter(["w1", "w2"])
    assert b"other words" not in garden.texts()


def test_a_damaged_file_in_no_known_letters_stops_nothing(
    garden: Garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    garden.thread("t1")
    garden.say("t1", "Dig.")
    garden.run()
    path = garden.root / "2026/03/09" / f"2026-03-09-{key_of('t1')}.txt"
    path.write_bytes(b"broken\nthe password is Ab1\x80cdef99 ok, " + VALUE.encode())
    garden.session(1, ("u1", f"the password is {VALUE} ok"))
    monkeypatch.setattr(history_known, "VERSION", "0123456789abcdef")
    name = str(path.relative_to(garden.root))
    assert garden.run().damaged == [name] and garden.clear() == []
    assert path.read_bytes().startswith(
        b"broken\nthe password is [password removed] ok"
    )
    # A file with nothing but its head has lost its words too.
    path.write_text("# Bed t1\nnote: x\n")
    assert [hit.who for hit in history_find.find(["bed"]).hits][-1] == "Damaged"


def test_a_damaged_file_is_clean_when_it_comes_back_without_its_source(
    garden: Garden,
) -> None:
    """Nobody reads that source again, so nothing else would clean what somebody brings back."""
    garden.thread("t1")
    garden.say("t1", f"Use {VALUE} for the box.")
    garden.run()
    (path,) = garden.root.rglob("2026-*.txt")
    before = path.read_bytes()
    path.write_bytes(before + b"by hand\n")
    garden.sql(f"UPDATE {_T3}threads SET deleted_at='x'")
    garden.thread("t2")
    garden.say("t2", f"the password is {VALUE} ok")
    assert garden.run().damaged == [str(path.relative_to(garden.root))]
    path.write_bytes(before)
    assert garden.run().damaged == [] and garden.clear() == []


def test_forgetting_a_damaged_file_ends_the_damage(garden: Garden) -> None:
    garden.thread("t1")
    garden.say("t1", "Dig.")
    garden.run()
    (path,) = garden.root.rglob("2026-*.txt")
    path.write_bytes(path.read_bytes() + b"by hand\n")
    garden.say("t1", "Rest.")
    assert garden.run().damaged and history_night.health(NOW).state == "failed"
    history.forget(["t1"], apply=True)
    assert garden.state().damaged == [] and history_night.health(NOW).state == "good"


def test_two_messages_with_one_id_are_two(garden: Garden) -> None:
    """Codex counts from the beginning in every turn. A draft that was given up is no first form of what follows."""
    garden.thread("t1")
    at = START + timedelta(hours=1)
    for turn in (1, 2):
        garden.say("t1", "w1 yes", id=f"message:{turn}:native-item:item_1", at=at)
    draft = {"id": "message:3:native-item:item_1", "role": "assistant", "streaming": 1}
    garden.say("t1", "w2 do not", **draft)
    garden.run()
    garden.sql(f"DELETE FROM {_T3}messages WHERE streaming=1")
    garden.say("t1", "w3 go on", **draft | {"id": "message:4:native-item:item_1"})
    garden.run()
    assert _words(garden) == Counter(["w1", "w1", "w2", "w3"])
    # The rest of its words belongs to it, whenever T3 says it was.
    garden.sql(
        f"UPDATE {_T3}messages SET streaming=0, created_at=?, payload_json=? WHERE streaming=1",
        _stamp(at),
        json.dumps({"text": "w3 go on w4"}),
    )
    garden.run()
    assert _words(garden) == Counter(["w1", "w1", "w2", "w3", "w4"])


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


def test_no_word_of_an_answer_is_lost(garden: Garden) -> None:
    """What stands alone in a message is no secret because of the one before it. To guess so took ordinary answers out of
    every text."""
    garden.thread("t1")
    answers = ["Production!", "1Password", "Python3.15", "AuthV2Service", "8080"]
    for n, answer in enumerate(answers):
        garden.say("t1", f"Which is it, the password or the code {'?:.'[n % 3]}")
        garden.say("t1", answer)
    garden.thread("t2")
    garden.say("t2", "We use 1Password and Python3.15 in Production! on 8080.")
    garden.run()
    said = "\n".join(p.read_text() for p in garden.root.rglob("2026-*.txt"))
    assert all(f"\n{answer}\n" in said for answer in answers)
    assert "removed]" not in said and garden.state().secrets.values == 0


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


def test_a_list_that_something_else_took_away_or_shut_is_told_apart(
    garden: Garden, capsys: pytest.CaptureFixture[str]
) -> None:
    """A list that is there and cannot be opened still knows what no source says any more. Nobody is told to begin another
    one."""
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    garden.thread("t1")
    garden.say("t1", f"the password is {VALUE} ok")
    garden.run()
    (path,) = garden.beside.iterdir()
    for shut in (path, garden.beside, garden.root / "state.json", garden.root):
        mode = shut.stat().st_mode & 0o777
        shut.chmod(0)
        for words in (
            ["find", "ok"],
            ["status"],
            ["write"],
            ["write", "--new-secrets"],
        ):
            capsys.readouterr()
            assert harness_cli.main(["history", *words]) == 1, (shut, words)
            err = capsys.readouterr().err
            assert err.startswith("history_text_unreadable") and "Starting" not in err
            assert err.splitlines()[-1].startswith("  history-"), (shut, words)
        shut.chmod(mode)
    # With its folder it is lost, and a new one begins.
    shutil.rmtree(garden.beside)
    assert harness_cli.main(["history", "write"]) == 1
    assert "history_secrets_lost" in capsys.readouterr().err
    assert harness_cli.main(["history", "write", "--new-secrets"]) == 0
    assert history_find.status()["remembered_secrets"] == 1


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
        ({"form": 8, "seal": "0", "state": []}, "history_form_changed"),
        ({"form": 6}, "history_form_changed"),
        ({"form": 7.0}, "history_state_damaged"),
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
        ('""', "history_state_damaged"),
        ("null", "history_state_damaged"),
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


def test_the_folder_may_lie_behind_a_link_and_hold_a_strange_name(
    garden: Garden, tmp_path: Path
) -> None:
    (tmp_path / "disk").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "disk")
    settings = tmp_path / "config/agent-harness/history.toml"
    settings.write_text(f'time_zone = "UTC"\ndir = "{tmp_path}/link/text"\n')
    garden.thread("t1")
    garden.say("t1", "One opens.")
    garden.run()
    (tmp_path / "disk/text/1234").write_text("no folder of a year")
    garden.run()
    assert len(history_find.find(["opens"]).hits) == 1
    # The same folder by its other name has the same list of known secrets.
    settings.write_text(f'time_zone = "UTC"\ndir = "{tmp_path}/disk/text"\n')
    assert garden.run().read == 0


def test_what_belongs_to_something_forgotten_is_known_before_any_word_is_written(
    garden: Garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The helper of a helper has the earlier name, and a stop comes right after the first source. And a thread can have a
    name in the form of our own keys."""
    garden.session(2, ("u1", "w1 It leads."))
    garden.session(1, ("u1", "w2 It helps."), parent_thread_id=_sid(3))
    garden.session(3, ("u1", "w3 It helps too."), parent_thread_id=_sid(2))
    garden.thread("deadbeef1234")
    garden.say("deadbeef1234", "w4")
    garden.session(4, ("u1", "w5 stays"))
    # The thread of this one was deleted in T3. Nobody wants its helper back either.
    garden.thread("t1", _sid(5))
    garden.sql(f"UPDATE {_T3}threads SET deleted_at='x' WHERE thread_id='t1'")
    garden.session(5, ("u1", "w6"), originator="T3 Code")
    garden.session(6, ("u1", "w7"), parent_thread_id=_sid(5))
    history.forget([f"codex:{_sid(2)}", "deadbeef1234"], apply=True)
    asked = iter([False])
    garden.run(stop=lambda: next(asked, True))
    assert _words(garden) == Counter(["w5"])
    # The first line of this one is written while the run is at work. Then it waits for the next one.
    garden.session(7, ("u1", "w8 It helps."), parent_thread_id=_sid(2))
    real = history_sessions.above

    def nobody_yet(source: history_sessions.Source) -> tuple[str, str]:
        return ("", "") if _sid(7) in source.id else real(source)

    with monkeypatch.context() as patch:
        patch.setattr(history_sessions, "above", nobody_yet)
        reading = history_sessions.read

        def read(source: history_sessions.Source) -> history_sessions.Session:
            session = reading(source)
            session.parent, session.forked_from = real(source)
            return session

        patch.setattr(history_sessions, "read", read)
        garden.run()
    assert _words(garden) == Counter(["w5"])
    garden.run()
    assert _words(garden) == Counter(["w5"]) and garden.run().read == 0


def test_a_helper_stays_out_if_the_thread_far_above_it_was_deleted(
    garden: Garden,
) -> None:
    """The one between them has not changed since T3 still had the thread."""
    garden.thread("t1", _sid(1))
    garden.session(1, ("u1", "w1"), originator="T3 Code")
    garden.session(2, ("u1", "w2"), parent_thread_id=_sid(1))
    garden.session(3, ("u1", "w3"), parent_thread_id=_sid(2))
    garden.run()
    garden.sql(f"UPDATE {_T3}threads SET deleted_at='x' WHERE thread_id='t1'")
    garden.session(4, ("u1", "w4"), parent_thread_id=_sid(3))
    garden.run()
    assert "w4" not in _words(garden) and _words(garden)["w3"] == 1


@pytest.mark.parametrize("gone", [(1,), (2,), (1, 2, 3)])
def test_a_helper_stays_out_although_files_above_it_are_gone(
    garden: Garden, gone: tuple[int, ...]
) -> None:
    """Claude deletes its sessions after a month. What was noted of them stays, and T3 knows its own."""
    garden.thread("t1", _sid(1))
    garden.session(1, ("u1", "w1"), originator="T3 Code")
    for n in (2, 3):
        garden.session(n, ("u1", f"w{n}"), parent_thread_id=_sid(n - 1))
    garden.run()
    garden.sql(f"UPDATE {_T3}threads SET deleted_at='x' WHERE thread_id='t1'")
    for n in gone:
        garden.file(n).unlink()
    for n, above in ((4, 3), (5, 1), (6, 4)):
        garden.session(n, ("u1", f"w{n}"), parent_thread_id=_sid(above))
    garden.run()
    assert _words(garden) == Counter(["w2", "w3"]) and garden.run().written == 0


def test_a_missing_file_is_counted_although_its_thread_was_deleted(
    garden: Garden,
) -> None:
    """Of a helper, and of the session of the thread itself. For the text they are gone like the thread: nobody can write
    their files again."""
    garden.thread("t1", _sid(1))
    garden.session(1, ("u1", "w1"))
    garden.session(2, ("u1", "w2"), parent_thread_id=_sid(1))
    garden.session(3, ("u1", "w3"), parent_thread_id=_sid(1))
    garden.run()
    for n in (1, 2):
        (path,) = garden.root.rglob(f"*{key_of(f'codex:{_sid(n)}')}*")
        path.unlink()
    garden.sql(f"UPDATE {_T3}threads SET deleted_at='x' WHERE thread_id='t1'")
    assert len(garden.run().unread) == 2
    assert _words(garden) == Counter(["w3"]) and "gone since" in garden.text(
        f"codex:{_sid(3)}", "2026-03-09"
    )
    assert garden.run().written == 0 and len(garden.run().unread) == 2


def test_only_helpers_go_with_a_deleted_thread(garden: Garden) -> None:
    """A fork goes on by itself. So does a helper that T3 has a thread for, with those that work for it."""
    garden.thread("t1", _sid(1))
    garden.thread("t3", _sid(3))
    garden.session(1, ("u1", "w1"), originator="T3 Code")
    garden.session(2, ("u1", "w2"), forked_from_id=_sid(1))
    garden.session(3, ("u1", "w3"), parent_thread_id=_sid(1))
    garden.session(4, ("u1", "w4"), parent_thread_id=_sid(3))
    # One that was begun with all that the other had, and works for it.
    garden.session(5, ("u1", "w5"), forked_from_id=_sid(1), parent_thread_id=_sid(1))
    garden.sql(f"UPDATE {_T3}threads SET deleted_at='x' WHERE thread_id='t1'")
    garden.run()
    assert {"w2", "w4"} <= _words(garden).keys() and "w5" not in _words(garden)
    # Whoever forgets it does not want its words in a fork either.
    history.forget([f"codex:{_sid(1)}"], apply=True)
    garden.session(6, ("u1", "w6"), forked_from_id=_sid(1))
    garden.run()
    assert not {"w2", "w6"} & _words(garden).keys()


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


type _Piece = tuple[str, str, str]


class World:
    """Sources that change as they like. It knows what each of them says now, and between which numbers each word has to
    stand in the text."""

    def __init__(self, garden: Garden, r: random.Random) -> None:
        self.garden, self.r, self.made, self.words = garden, r, 0, 0
        # What each source says now: by message, the id by which the text knows it, and its words.
        self.now: dict[str, dict[str, tuple[str, str]]] = {}
        self.drafts: dict[str, str] = {}
        self.above: dict[str, str] = {}
        self.forgotten: set[str] = set()
        # How often a piece stood in its source at once: at least, by runs that came to their end, and at most.
        self.least: Counter[_Piece] = Counter()
        self.most: Counter[_Piece] = Counter()
        self.holders: dict[_Piece, set[str]] = {}
        # Whether the last run came to its end, and whether files were ever damaged or removed.
        self.settled = self.hurt = False
        self.broken: tuple[Path, bytes] | None = None
        self.did: Counter[str] = Counter()
        for _ in range(2):
            self.thread()

    def thread(self) -> str:
        self.made += 1
        self.garden.thread(name := f"t{self.made}")
        self.now[name] = {}
        return name

    def word(self) -> str:
        self.words += 1
        return f"w{self.words}"

    def text(self, word: str) -> str:
        return self.r.choice([word] * 7 + [f"{word} {VALUE}", f"use {OTHER} {word}"])

    def at(self) -> datetime:
        return START + timedelta(minutes=self.r.randrange(3 * 24 * 60))

    def change(self) -> None:
        """One of the many things that happen."""
        what = self.r.choice(
            "say say say draft finish finish edit move unsay purge thread session session session helper fork cut".split()
        )
        self.did[what] += bool(getattr(self, f"_{what}")() is not False)

    def _some(self, kind: str) -> str:
        return self.r.choice([n for n in self.now if n[0] == kind] or [""])

    def _say(self, streaming: int = 0) -> bool:
        if not (tid := self._some("t")):
            return False
        mid, said = f"m{len(self.did)}-{self.words}-{self.r.random()}", self.now[tid]
        key, role = mid, "user"
        if self.r.random() < 0.4:
            # Codex counts from the beginning in every turn.
            key, role = f"item_{self.r.randrange(3)}", "assistant"
            mid = f"message:{mid}:native-item:{key}"
        text = self.text(self.word())
        others = [one for m, one in said.items() if m not in self.drafts]
        if others and not streaming and self.r.random() < 0.25:
            # The same words once more, now and then with the same id.
            again = self.r.choice(others)
            text = again[1]
            if again[0].startswith("item_") and role == "assistant":
                key = again[0]
                mid = f"message:{self.r.random()}:native-item:{key}"
        at = self.at()
        self.garden.say(tid, text, id=mid, at=at, role=role, streaming=streaming)
        said[mid] = key, text
        if streaming:
            self.drafts[mid] = tid
        return True

    def _draft(self) -> bool:
        return self._say(1)

    def _finish(self) -> bool:
        """A draft gets the rest of its words, or is given up."""
        if not self.drafts:
            return False
        mid = self.r.choice([*self.drafts])
        tid = self.drafts.pop(mid)
        if self.r.random() < 0.4:
            self.garden.sql(f"DELETE FROM {_T3}messages WHERE message_id=?", mid)
            del self.now[tid][mid]
            return True
        key, text = self.now[tid][mid]
        self._put(tid, mid, key, f"{text} {self.word()}")
        self.garden.sql(f"UPDATE {_T3}messages SET streaming=0 WHERE message_id=?", mid)
        return True

    def _put(self, tid: str, mid: str, key: str, text: str) -> None:
        body = json.dumps({"text": text, "createdBy": "user"})
        self.garden.sql(
            f"UPDATE {_T3}messages SET payload_json=? WHERE message_id=?", body, mid
        )
        self.now[tid][mid] = key, text

    def _any(self) -> tuple[str, str]:
        """A message of T3 that is no draft."""
        found = [
            (tid, mid)
            for tid, said in self.now.items()
            for mid in said
            if tid[0] == "t" and mid not in self.drafts
        ]
        return self.r.choice(found or [("", "")])

    def _edit(self) -> bool:
        tid, mid = self._any()
        if mid:
            self._put(tid, mid, self.now[tid][mid][0], self.text(self.word()))
        return bool(mid)

    def _move(self) -> bool:
        _, mid = self._any()
        self.garden.sql(
            f"UPDATE {_T3}messages SET created_at=? WHERE message_id=?",
            _stamp(self.at()),
            mid,
        )
        return bool(mid)

    def _unsay(self) -> bool:
        tid, mid = self._any()
        if mid:
            self.garden.sql(f"DELETE FROM {_T3}messages WHERE message_id=?", mid)
            del self.now[tid][mid]
        return bool(mid)

    def _purge(self) -> bool:
        if (tid := self._some("t")) and self.r.random() < 0.3:
            for table in ("threads", "messages"):
                self.garden.sql(f"DELETE FROM {_T3}{table} WHERE thread_id=?", tid)
            del self.now[tid]
            self.drafts = {m: t for m, t in self.drafts.items() if t != tid}
            return True
        return False

    def _thread(self) -> bool:
        return self.r.random() < 0.3 and bool(self.thread())

    def _session(self) -> bool:
        name = self._some("s")
        if not name or self.r.random() < 0.3:
            name = self._begin()
        self._go_on(name)
        return True

    def _begin(self, above: str = "", **meta: Any) -> str:
        self.made += 1
        self.now[name := f"s{self.made}"] = {}
        self.garden.session(self.made, **meta)
        if above:
            self.above[name] = above
            if above in self.forgotten:
                self.forgotten.add(name)
        return name

    def _go_on(self, name: str) -> None:
        mid, text = f"u{self.words}-{self.made}", self.text(self.word())
        self.garden.session(int(name[1:]), (mid, text), at=self.at())
        self.now[name][mid] = mid, text

    def _helper(self) -> bool:
        if above := self._some("s"):
            self._go_on(self._begin(above, parent_thread_id=_sid(int(above[1:]))))
        return bool(above)

    def _fork(self) -> bool:
        """It begins with all that the other one has."""
        if above := self._some("s"):
            name = self._begin(above, forked_from_id=_sid(int(above[1:])))
            for mid, (_, text) in self.now[above].items():
                self.garden.session(int(name[1:]), (mid, text), at=self.at())
            self.now[name] = dict(self.now[above])
            self._go_on(name)
        return bool(above)

    def _cut(self) -> bool:
        if name := self._some("s"):
            self.garden.file(int(name[1:])).unlink()
            del self.now[name]
        return bool(name)

    # --- what a person does ---

    def id(self, name: str) -> str:
        return name if name[0] == "t" else f"codex:{_sid(int(name[1:]))}"

    def family(self, name: str) -> set[str]:
        found, size = {name}, 0
        while len(found) != size:
            size = len(found)
            found |= {n for n, above in self.above.items() if above in found}
        return found

    def forget(self, name: str, act: Callable[[Callable[[], object]], object]) -> None:
        """Somebody forgets a source with all that belongs to it, and the command may be killed."""
        act(lambda: history.forget([self.id(name)], apply=True))
        if key_of(self.id(name)) in self.garden.state().forgotten:
            self.did["forget"] += 1
            self.forgotten |= self.family(name)
            self.settled = False
            if self.broken and not self.broken[0].exists():
                self.broken = None

    def hurt_or_heal(self) -> None:
        """Something else damages a file. Later somebody brings it back, or removes it."""
        files, r = sorted(self.garden.root.rglob("2026-*.txt")), self.r
        if self.broken is None:
            if files and r.random() < 0.15:
                path = r.choice(files)
                self.broken, self.hurt = (path, path.read_bytes()), True
                path.write_bytes(self.broken[1] + b"by hand\n")
                self.did["damage"] += 1
        elif not (path := self.broken[0]).exists():
            self.broken = None
        elif r.random() < 0.4:
            if r.random() < 0.6:
                path.write_bytes(self.broken[1])
            else:
                words = {w.decode() for w in _WORD.findall(path.read_bytes())}
                path.unlink()
                self.did["remove"] += 1
                self.least = Counter(
                    {p: n for p, n in self.least.items() if p[2] not in words}
                )
            self.broken = None

    # --- what has to hold ---

    def where(self, words: Iterable[str]) -> str:
        """The files with these words, for whoever reads why this failed."""
        texts = [p.read_text() for p in self.garden.root.rglob("2026-*.txt")]
        found = [t for t in texts if any(re.search(rf"\\b{w}\\b", t) for w in words)]
        return "\n".join([str(self.now), str(self.above), *found])

    def ran(self, whole: bool) -> None:
        """A run looked at the sources as they are now. If it came to its end, all of it is in the text."""
        live: Counter[_Piece] = Counter()
        for name, said in self.now.items():
            mine: Counter[_Piece] = Counter()
            for key, text in said.values():
                for word in _WORD.findall(text.encode()):
                    mine["" if name[0] == "s" else name, key, word.decode()] += 1
            for piece in mine:
                self.holders.setdefault(piece, set()).add(name)
            # What a fork copied stands once.
            live |= mine
        self.most |= live
        self.settled |= whole
        if whole:
            hurt = self.broken and self.broken[0].stem[11:]
            self.least |= Counter(
                {
                    piece: n
                    for piece, n in live.items()
                    if not any(key_of(self.id(h)) == hurt for h in self.holders[piece])
                }
            )

    def bounds(self) -> tuple[Counter[str], Counter[str]]:
        """How often each word stands in the text, at least and at most."""
        least, most = Counter[str](), Counter[str]()
        for piece, n in self.most.items():
            holders = self.holders[piece]
            if not holders & self.forgotten:
                least[piece[2]] += self.least[piece]
            if holders - self.forgotten or not self.settled:
                # Without the file of the one above, a fork cannot tell what is copied.
                most[piece[2]] += n * len(holders) if self.hurt else n
        return least, most


@pytest.mark.parametrize("seed", range(16))
def test_whatever_happens_no_word_is_lost_that_stood_in_the_text(
    garden: Garden, cuts: Cuts, capsys: pytest.CaptureFixture[str], seed: int
) -> None:
    r = random.Random(seed)
    world = World(garden, r)
    killed, good, hits = 0, 0, 0
    teachers = {4: OTHER, 9: VALUE}

    def maybe_killed(act: Callable[[], object]) -> bool:
        nonlocal killed
        end = r.choice([0, r.randrange(1, 16), r.randrange(1, 8)])
        died = bool(cuts.at(end, r.random() < 0.5, act).last) if end else act() is None
        killed += died
        return died

    for step in range(16):
        for _ in range(r.randrange(1, 9)):
            world.change()
        if value := teachers.get(step):
            if seed % 2:
                garden.session(900 + step, ("u1", f"the password is {value} ok"))
            else:
                garden.thread(f"names{step}")
                garden.say(
                    f"names{step}", f"the password is {value} ok", id=f"names{step}"
                )
        world.hurt_or_heal()
        if r.random() < 0.2 and garden.root.exists() and world.most:
            holders = sorted({h for hs in world.holders.values() for h in hs})
            world.forget(r.choice(holders), maybe_killed)
        ask, most = iter(range(10**6)), r.choice([10**6, r.randrange(12)])
        if most < 10**6:
            whole = not garden.run(
                stop=lambda ask=ask, most=most: next(ask) >= most
            ).stopped
        else:
            whole = not maybe_killed(garden.run)
        world.ran(whole)
        count = _words(garden)
        least, most_of = world.bounds()
        assert least <= count, (seed, step, least - count)
        assert count <= most_of, (seed, step, world.where(count - most_of))
        listed = [
            v for v in teachers.values() if garden.root.exists() and _on_list(garden, v)
        ]
        if whole:
            good += 1
            assert (
                listed == [v for at, v in teachers.items() if at <= step][: len(listed)]
            )
            assert len(listed) == sum(at <= step for at in teachers), (seed, step)
            state = garden.state()
            # A damaged file is named as soon as somebody reads it.
            damaged = {
                str(path.relative_to(garden.root))
                for path, _ in filter(None, [world.broken])
            }
            assert damaged >= {*state.damaged}, (seed, step)
            assert _left_over(garden) == [], (seed, step)
            assert state.unread == {} or world.did["remove"], (seed, step)
            data = garden.texts() + (garden.root / "state.json").read_bytes()
            assert not any(v.encode() in data for v in listed), (seed, step)
        if good:
            shown = _shown(garden, capsys, "--owner", hits=False)
            assert not any(v in shown for v in listed), (seed, step)
            page = history_find.find([], owner=True, limit=9999)
            told = {
                w.decode()
                for hit in page.hits
                for w in _WORD.findall(hit.text.encode())
            }
            world.settled, settled = True, world.settled
            assert told <= set(world.bounds()[1]), (seed, step)
            world.settled = settled
            hits += len(page.hits)
    assert killed and good > 1 and hits > 50
    if world.broken:
        world.broken[0].write_bytes(world.broken[1])
    garden.run()
    # Doing it all again changes nothing.
    before = {p: p.stat().st_ino for p in garden.root.rglob("*.txt")}
    garden.read_nothing()
    assert garden.run().written == 0
    assert {p: p.stat().st_ino for p in garden.root.rglob("*.txt")} == before


def _nothing(*_: object) -> None:
    pass


def test_the_random_histories_have_everything_in_them(
    garden: Garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise they would prove less than their name says."""
    did: Counter[str] = Counter()
    for seed in range(16):
        r = random.Random(seed)
        monkeypatch.setattr(garden, "sql", _nothing)
        world = World(garden, r)
        for _ in range(80):
            world.change()
        did += world.did
        for path in garden.homes.codex.rglob("*.jsonl"):
            path.unlink()
    assert (
        min(
            did[k]
            for k in "say draft finish edit move unsay purge thread session helper fork cut".split()
        )
        >= 16
    )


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
    """A later version that finds the value after a word it did not know before, and says that this word names one."""
    find, taught = credential_text.find, credential_text.taught

    def better(text: str) -> list[credential_text.Found]:
        at = text.find("tulipword: ") + 11
        if at < 11 or not text.startswith(VALUE, at):
            return find(text)
        end = at + len(VALUE)
        return [*find(text), credential_text.Found(at, end, "password", True)]

    def more(text: str, hidden: list[tuple[int, int, str]]) -> list[tuple[str, str]]:
        named = [("password", VALUE)] * (f"tulipword: {VALUE}" in text)
        return [*taught(text, hidden), *named]

    monkeypatch.setattr(credential_text, "find", better)
    monkeypatch.setattr(credential_text, "taught", more)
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
