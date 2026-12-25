"""Whoever changes the same place as somebody else knows it, on whichever machine. With invented machines and threads."""

import json
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from itertools import product
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    files,
    locks,
    machines,
    neighbours,
    neighbours_clash,
    neighbours_list,
    neighbours_look,
    neighbours_meet,
    own_changes,
    paths,
    radar,
    threads,
    trip,
)
from harness_core.errors import HarnessError
from harness_core.neighbours_look import ALL_S
from harness_core.threads import Address

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

DDL = """
CREATE TABLE projection_projects(
 project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT, deleted_at TEXT, archived_at TEXT);
CREATE TABLE peer_environment_links(environment_id TEXT PRIMARY KEY, label TEXT);
CREATE TABLE orchestration_v2_projection_threads(
 thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_runs(
 run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT, requested_at TEXT, completed_at TEXT,
 payload_json TEXT);
CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
 ON orchestration_v2_projection_runs(thread_id, ordinal);
CREATE INDEX orchestration_v2_projection_runs_thread_status_idx
 ON orchestration_v2_projection_runs(thread_id, status);
CREATE INDEX orchestration_v2_projection_runs_recovery_idx ON orchestration_v2_projection_runs(status, thread_id)
 WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting');
CREATE TABLE orchestration_v2_projection_runtime_requests(
 runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, node_id TEXT, provider_turn_id TEXT, kind TEXT, status TEXT,
 created_at TEXT, resolved_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_runtime_requests_thread_status_idx
 ON orchestration_v2_projection_runtime_requests(thread_id, status);
CREATE TABLE orchestration_v2_projection_messages(
 message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, updated_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_messages_latest_user_idx
 ON orchestration_v2_projection_messages(thread_id, updated_at DESC, message_id DESC) WHERE role = 'user';
"""
CODE = """import os


def total(rows):
    found = 0
    for row in rows:
        found += row
    return found


def other(rows):
    found = 1
    for row in rows:
        found *= row
    return found
"""


# By how many seconds a test has moved its clock on. A process that it starts goes by the same clock, as on one machine.
AHEAD = "HARNESS_TESTS_AHEAD_S"
CLOCK = f"""import os, runpy, time
real, ahead = time.time, float(os.environ["{AHEAD}"])
time.time = lambda: real() + ahead
runpy.run_module("harness_cli", run_name="__main__", alter_sys=True)
"""


def stamp(when: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(when))


class Machine:
    """One machine: a home, a T3 with its threads, and a repository with a published line."""

    def __init__(self, base: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.name, self.home, self.patch = name, base / name, monkeypatch
        self.id = f"environment-{name}"
        self.root = self.home / "Documents/project"
        self.config = paths.resolve({"HOME": str(self.home)})
        # What the process that stays knows from one look to the next.
        self.memory = neighbours_look.Memory()
        t3 = self.home / ".t3/userdata"
        t3.mkdir(parents=True)
        (t3 / "environment-id").write_text(self.id)
        self.db = t3 / "statev2.sqlite"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript(DDL)
            row = ("project", "Project", str(self.root))
            add = "INSERT INTO projection_projects VALUES(?, ?, ?, NULL, NULL)"
            db.execute(add, row)
            db.commit()
        # The same command as on a real machine, with the harness that is tested here, and with the clock of the test.
        launcher = self.home / ".local/bin/harness"
        launcher.parent.mkdir(parents=True)
        python = shlex.quote(sys.executable)
        launcher.write_text(
            f'#!/bin/sh\n[ -z "${AHEAD}" ] || exec {python} -c {shlex.quote(CLOCK)} "$@"\n'
            f'exec {python} -m harness_cli "$@"\n'
        )
        launcher.chmod(0o755)

    def git(self, *args: str, at: Path | None = None, when: float = 0) -> str:
        env = {**os.environ, "HOME": str(self.home)}
        if when:
            env |= dict.fromkeys(
                ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"), f"@{int(when)} +0000"
            )
        who = ("-c", "user.name=a", "-c", "user.email=a@example.org")
        # A newer Git would tidy up after a commit in the background, and have a file of its own there for a moment.
        calm = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")
        ran = subprocess.run(
            ["git", *who, *calm, *args],
            cwd=at or self.root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert not ran.returncode, ran.stderr
        return ran.stdout.strip()

    def sql(self, text: str, *values: object) -> None:
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(text, values)
            db.commit()

    def thread(
        self,
        name: str,
        *,
        state: str = "running",
        folder: Path | None = None,
        own: bool = True,
        start: str = "main",
        ago: float = 0,
        **more: Any,
    ) -> Path:
        """An open thread in a worktree of its own, unless told otherwise."""
        at = folder or self.home / ".t3/worktrees/project" / name
        if own and not folder:
            self.git("worktree", "add", "-q", "-b", name, str(at), start)
        about = {"worktreePath": str(at) if own else None, "branch": name, **more}
        add = "INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES(?, 'project', ?, ?)"
        self.sql(add, f"mcp:{name}", f"The work of {name}", json.dumps(about))
        self.runs(name, state, ago)
        return at if own else self.root

    def runs(self, name: str, state: str, ago: float = 0) -> None:
        add = "INSERT OR REPLACE INTO orchestration_v2_projection_runs VALUES(?, ?, 1, ?, ?, NULL, NULL)"
        self.sql(add, f"run:{name}", f"mcp:{name}", state, stamp(time.time() - ago))

    def wrote(self, to: str, sender: Machine, name: str, when: float = 0) -> None:
        """A message that a thread of this machine got from another one."""
        who = {"senderThreadId": f"mcp:{name}"}
        if sender is not self:
            who = {
                "linkedSender": {"environmentId": sender.id, "threadId": f"mcp:{name}"}
            }  # type: ignore[dict-item]
        add = "INSERT INTO orchestration_v2_projection_messages VALUES(?, ?, 'user', ?, ?)"
        key = f"{to}{name}{time.time_ns()}"
        self.sql(
            add,
            key,
            f"mcp:{to}",
            stamp(when or time.time() + 1),
            json.dumps({"text": "private", **who}),
        )

    def here(self) -> None:
        self.patch.setenv("HOME", str(self.home))

    def look(self, now: float | None = None) -> bool:
        """One look, and what the process that stays asks of Git after it."""
        self.here()
        self.memory.git = neighbours_list.Asked()
        news = neighbours_look.look(self.config, now, memory=self.memory)
        neighbours_clash.settle(self.config.state, self.memory.git)
        return news

    def ask(self, at: Path) -> None:
        """What the hook does after an edit."""
        neighbours.wants(self.config.state, str(at), time.time())

    def edits(
        self, at: Path, old: str, new: str, file: str = "app.py", when: float = 0
    ) -> None:
        path = at / file
        path.write_text(path.read_text().replace(old, new))
        when = when or time.time() + 2
        os.utime(path, (when, when))
        self.ask(at)

    def commits(self, at: Path, subject: str = "work", when: float = 0) -> str:
        self.git("commit", "-qam", subject, at=at, when=when or time.time() + 2)
        self.ask(at)
        return self.git("rev-parse", "HEAD", at=at)

    def told(self, name: str) -> str:
        return neighbours.news(self.config.state, [f"mcp:{name}"], time.time())

    def meets(self, *others: Machine) -> None:
        """Exchange with these now, whatever the last time was."""
        self.here()
        rows: dict[str, Any] = {
            other.name: dict(
                ssh=other.name, folder="~/x", python="python3", uv="uv", checkouts=[]
            )
            for other in others
        }
        by_name = {other.name: other for other in others}

        def reach(row: dict[str, Any]) -> trip.Machine:
            there = by_name[row["ssh"]]
            plain = (
                "env",
                f"HOME={there.home}",
                "HARNESS_COLOPHON_BIN=/nonexistent/x",
                "sh",
                "-c",
            )
            return trip.Machine(plain, "python3", "uv", "~/x")

        def load(_config: paths.HarnessPaths) -> dict[str, Any]:
            return rows

        self.patch.setattr(machines, "load", load)
        self.patch.setattr(machines, "reach", reach)
        with neighbours.writing(self.config.state) as db:
            db.execute("DELETE FROM lines")
        self.exchanges()
        for machine in (self, *others):
            machine.compares()
        self.problems = {
            row["name"]: row["problem"] for row in self.seen()["not_reached"]
        }

    def compares(self) -> None:
        """What the process that stays does, if somebody has left it to that one. `ask` says that there is one."""
        if neighbours.handed_over(self.config.state):
            asked = neighbours_meet.compare_here(self.config.state)
            neighbours_clash.settle(self.config.state, asked)

    def exchanges(self) -> None:
        teller = neighbours_meet.Teller(self.config)
        teller.go()
        teller.ends()
        if teller.new.is_set():
            asked = neighbours_meet.compare_here(self.config.state)
            neighbours_clash.settle(self.config.state, asked)

    def seen(self, name: str = "") -> dict[str, Any]:
        return neighbours.overview(self.config.state, [f"mcp:{name}"], time.time())


@pytest.fixture
def one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    found = Machine(tmp_path, "one", monkeypatch)
    found.root.mkdir(parents=True)
    found.git("init", "-q", "-b", "main")
    (found.root / "app.py").write_text(CODE)
    (found.root / "words.json").write_text("{}\n")
    found.git("add", "-A")
    found.git("commit", "-qm", "first", when=1_790_000_000)
    found.git("update-ref", "refs/remotes/origin/main", "HEAD")
    found.here()
    return found


@pytest.fixture
def another(
    one: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Machine]:
    """More machines with the same repository in another folder, and without its published line."""

    def make(name: str) -> Machine:
        found = Machine(tmp_path, name, monkeypatch)
        found.root = found.home / "code/project"
        found.root.parent.mkdir(parents=True)
        one.git("clone", "-q", str(one.root), str(found.root), at=tmp_path)
        found.git("remote", "remove", "origin")
        found.sql("UPDATE projection_projects SET workspace_root = ?", str(found.root))
        return found

    return make


def pair(one: Machine, two: Machine) -> tuple[Path, Path]:
    """A thread on each machine, and each machine knows of the other."""
    a, b = one.thread("alpha"), two.thread("beta")
    one.look()
    two.look()
    one.meets(two)
    assert not one.told("alpha") and not two.told("beta")
    return a, b


def test_both_are_told_once_on_two_machines(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    a, b = pair(one, two)
    two.edits(b, "found += row", "found += 2 * row")
    two.look()
    two.meets(one)
    assert not two.told("beta"), "nobody else is there yet"
    one.edits(a, "found = 0", "found = 7")
    one.look()
    said = one.told("alpha")
    assert '"The work of beta"' in said and "total in app.py (project)" in said
    assert f't3_thread_send(threadId="mcp:beta", environmentId="{two.id}")' in said
    assert "directly" in said and "lead only on a decision" in said
    assert len(said.splitlines()) == 2
    one.meets(two)
    said = two.told("beta")
    assert f't3_thread_send(threadId="mcp:alpha", environmentId="{one.id}")' in said
    # Neither the next edit nor the commit is a new reason.
    one.edits(a, "found = 7", "found = 8")
    one.commits(a)
    one.look()
    one.meets(two)
    assert not one.told("alpha") and not two.told("beta")


def test_another_function_of_the_same_file_is_no_reason(one: Machine) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    one.edits(a, "found += row", "found += 2 * row")
    one.edits(b, "found *= row", "found *= 2 * row")
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    one.edits(b, "found += row", "found += 3 * row")
    one.look()
    assert "total in app.py" in one.told("alpha") and "total in app.py" in one.told(
        "beta"
    )


def long_ago() -> float:
    return time.time() - 7200


def adds_much(one: Machine, at: Path, name: str = "") -> None:
    """A thread changes much in a file of its own."""
    more = "".join(f"\n\ndef more{n}(x):\n    return x + {n}\n" for n in range(12))
    file = f"{name or at.name}.py"
    (at / file).write_text(CODE + more)
    one.git("add", file, at=at)
    one.git("commit", "-qm", file, at=at)
    for n in range(12):
        one.edits(at, f"x + {n}\n", f"x - {n}\n", file)


def unknown(asks: Any, *_: object) -> dict[Any, str]:
    """As between two machines, where Git cannot say whether lines clash."""
    return {ask.key: "" for ask in asks}


def much_else(one: Machine, *names: str) -> list[Path]:
    """Threads that change much, each in a file of its own."""
    found = [one.thread(name) for name in names or ("alpha", "beta")]
    for at in found:
        adds_much(one, at)
    one.look()
    return found


def test_one_number_for_two_migrations_is_never_a_small_part(one: Machine) -> None:
    a, b = much_else(one)
    for at, when in ((a, long_ago()), (b, time.time() + 2)):
        file = at / f"alembic/versions/0007_{at.name}.py"
        file.parent.mkdir(parents=True)
        file.write_text(f"revision = '{at.name}'\n")
        os.utime(file, (when, when))
        one.ask(at)
    one.look()
    for name in ("alpha", "beta"):
        said = one.told(name)
        assert "migration 0007" in said and "Settle it directly" in said


def a_small_part(one: Machine, a: Path, b: Path) -> None:
    """One file without functions. Beside much else that is little for both."""
    one.edits(a, "{}", '{"a": 1}', "words.json")
    one.edits(b, "{}", '{"b": 1}', "words.json")


def test_a_small_part_is_listed_and_interrupts_nobody(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_clash, "find", unknown)
    a, b = much_else(one)
    a_small_part(one, a, b)
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    seen = one.seen("alpha")
    assert not neighbours.short(seen, time.time(), always=False)
    assert not seen["waiting_here"]
    shown = "\n".join(neighbours.render(seen, time.time()))
    assert '"The work of beta"' in shown and "words.json (project)" in shown
    assert "a small part" in shown and 'threadId="mcp:beta"' in shown
    # The more they share, the more there is to settle. Then all of it is said, to both.
    for at, by in ((a, 2), (b, 3)):
        one.edits(at, "found += row", f"found += {by} * row")
        one.edits(at, "found *= row", f"found *= {by} * row")
    one.look()
    for name in ("alpha", "beta"):
        said = one.told(name)
        assert "Settle it directly" in said and "words.json" in said
        assert "other, total in app.py" in said
    assert "Not settled yet" in str(neighbours.short(one.seen("alpha"), time.time()))


def test_two_that_change_one_function_are_told_whatever_else_they_change(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    """One had finished it in the morning, and not published it."""
    two = another("two")
    a, b = one.thread("alpha"), two.thread("beta")
    adds_much(one, a)
    adds_much(two, b)
    two.edits(b, "found += row", "found += 3 * row", when=time.time() - 14_000)

    def looks() -> None:
        one.look()
        two.look()
        one.meets(two)

    looks()
    one.edits(a, "found += row", "found += 2 * row")
    looks()
    for machine, me, other, there in (
        (one, "alpha", "beta", two),
        (two, "beta", "alpha", one),
    ):
        first, way = machine.told(me).splitlines()
        assert f"The work of {other}" in first
        assert "also changes total in app.py (project)." in first
        to = f'threadId="mcp:{other}", environmentId="{there.id}"'
        assert way == f"Write to it only if your lines meet: `t3_thread_send({to})`"
        # Nobody has to answer, so nobody waits for one.
        now = time.time()
        machine.look(now + 100)
        seen = machine.seen(me)
        assert not seen["waiting_here"]
        assert not neighbours.short(seen, now, always=False)
        assert "a small part" in str(neighbours.render(seen, now))
    # Once for each of them, and not at each edit.
    one.edits(a, "found += 2 * row", "found += 5 * row", when=time.time() + 90)
    two.edits(b, "found += 3 * row", "found += 4 * row", when=time.time() + 90)
    looks()
    assert not one.told("alpha") and not two.told("beta")


KINDS: dict[str, dict[str, Any]] = {
    "running": dict(state="running", finished=False),
    "resting": dict(state="completed", finished=False),
    "done": dict(state="completed", finished=True),
}


@pytest.mark.parametrize("ago", [5, 58, 600, 18_000])
@pytest.mark.parametrize("two", [False, True])
def test_no_open_thread_is_left_out(ago: float, two: bool) -> None:
    """Whatever each of the two is, whoever was first, and however long the word of it was on its way."""
    now = 1_790_000_000.0
    a, b = ("m1", "mcp:a"), ("m2" if two else "m1", "mcp:b")
    for kind, other in product(KINDS, KINDS):
        for first, later in ((a, b), (b, a)):
            made = {first: now - 10 - ago, later: now - 10}
            about = dict(title="T", ticket="", last=now, parent="", repos=["r"])
            people = {a: {**about, **KINDS[kind]}, b: {**about, **KINDS[other]}}
            told: set[Address] = set()
            for here in {a[0], b[0]}:
                all_ = neighbours_list.World({}, people=people, names={"r": "r"})
                for who, when in made.items():
                    late = 0 if who[0] == here else 4
                    all_.add("r", "a.py", who, {"total": when + late})
                    much = {f"f{n}": now - 90_000 for n in range(20)}
                    all_.add("r", f"{who[1]}.py", who, much)
                found = neighbours_list.overlaps(all_, here)
                real = neighbours_list._real(all_, found, here)  # pyright: ignore[reportPrivateUsage]
                assert not any(real.values()), "it is a small part of what they do"
                told |= {(here, me) for me, _, _ in real}
            assert told == {who for who in (a, b) if not people[who]["finished"]}


def test_where_an_answer_is_expected_comes_first(one: Machine) -> None:
    """Only three other threads are named in one reading. One number for two migrations must not be the fourth."""
    many = "".join(f"\n\ndef g{n}(x):\n    return x + {n}\n" for n in range(4))
    (one.root / "many.py").write_text(CODE + many)
    one.git("add", "many.py")
    one.git("commit", "-qm", "many")
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    a, *others = much_else(one, *(f"n{n}" for n in range(5)))
    for n, at in enumerate(others):
        old, new = f"x + {n}\n", f"x * {n}\n"
        one.edits(at, old, new, "many.py", when=time.time() + 50 + n)
        one.edits(a, old, f"x - {n}\n", "many.py")
    for at in (a, others[0]):
        file = at / f"alembic/versions/0007_{at.name}.py"
        file.parent.mkdir(parents=True)
        file.write_text(f"revision = '{at.name}'\n")
        os.utime(file, (time.time() + 2, time.time() + 2))
        one.ask(at)
    one.look()
    first, way, *rest = one.told("n0").splitlines()
    assert '"The work of n1"' in first and "migration 0007" in first
    assert "Settle it directly" in way
    # Then those who were at it last.
    assert '"The work of n4"' in rest[0] and '"The work of n3"' in rest[2]
    assert len(rest) == 5 and "1 more threads change the same places" in rest[-1]


def test_what_was_only_a_hint_is_told_again_once_it_is_much(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_clash, "find", unknown)
    a, b = much_else(one)
    one.edits(b, "found += row", "found += 3 * row", when=long_ago())
    one.edits(a, "found += row", "found += 2 * row")
    one.look()
    for name in ("alpha", "beta"):
        assert "only if your lines meet" in one.told(name), name
    one.git("reset", "-q", "--soft", "main", at=a)
    one.git("rm", "-qf", "alpha.py", at=a)
    one.ask(a)
    one.look()
    assert "Write to it now" in one.told("alpha")
    assert "It has been told to write to you" in one.told("beta")
    one.look()
    assert not one.told("alpha") and not one.told("beta")


@pytest.mark.parametrize("chief", [True, False])
def test_of_a_thread_that_is_done_the_branch_is_named(
    one: Machine, chief: bool
) -> None:
    """Nobody writes to it. And what is published is no reason at all."""
    a = one.thread("alpha")
    if chief:
        one.thread("chief", own=False)
    lineage = {"parentThreadId": "mcp:chief", "relationshipToParent": "subagent"}
    child = one.thread("child", state="completed", lineage=lineage)
    adds_much(one, a)
    adds_much(one, child)
    one.edits(child, "found += row", "found += 9 * row", when=long_ago())
    one.look()
    one.edits(a, "found += row", "found += 7 * row")
    one.look()
    first, way = one.told("alpha").splitlines()
    assert "(finished) also changes total in app.py" in first
    done = "That thread is done, don't write to it. Its work is not published yet"
    clash = "Your lines would clash in total in app.py (project)."
    assert way.startswith(f'{clash} {done} on the branch "child".')
    asks = "Ask the one it worked for:"
    assert (asks in way and 'threadId="mcp:chief"' in way) == chief
    assert 'threadId="mcp:child"' not in way
    # Landed is landed.
    one.commits(child)
    one.git("update-ref", "refs/remotes/origin/main", "child")
    one.edits(a, "found *= row", "found *= 7 * row")
    one.look(time.time() + 100)
    assert not one.told("alpha") and not one.seen("alpha")["overlaps"]


def test_a_function_that_many_change_is_a_reason_for_none_of_them(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_clash, "find", unknown)
    names = [f"n{n}" for n in range(neighbours_list.FEW + 1)]
    for n, at in enumerate(much_else(one, *names)):
        one.edits(at, "found += row", f"found += {n + 2} * row")
    one.look()
    assert not [name for name in names if one.told(name)]
    assert len(one.seen("n0")["overlaps"]) == neighbours_list.FEW


def test_what_is_to_be_settled_is_shown_before_all_small_parts(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_clash, "find", unknown)
    names = [f"n{n}" for n in range(7)]
    a, *others = much_else(one, *names)
    for at in (a, others[0]):
        file = at / f"alembic/versions/0007_{at.name}.py"
        file.parent.mkdir(parents=True)
        file.write_text(f"revision = '{at.name}'\n")
        os.utime(file, (time.time() + 2, time.time() + 2))
        one.ask(at)
    one.look()
    assert "Settle it directly" in one.told("n1")
    for n, at in enumerate((a, *others[1:])):
        new = f'{{"n": {n}}}'
        one.edits(at, "{}", new, "words.json", when=time.time() + 90)
    one.look()
    first = next(
        line
        for line in neighbours.render(one.seen("n0"), time.time())
        if "  * " in line
    )
    assert '"The work of n1"' in first and "not answered yet" in first


def test_whoever_takes_away_the_whole_file_takes_all_of_it(one: Machine) -> None:
    """All that one of them does is in a file that the other one deletes. It is one place to Git."""
    a, b = much_else(one)
    for at in (a, b):
        one.git("reset", "-q", "--hard", "main", at=at)
    more = "".join(f"\n\ndef more{n}(x):\n    return x + {n}\n" for n in range(12))
    for name in ("big.py", "far.py"):
        (one.root / name).write_text(CODE + more)
        one.git("add", name)
    one.git("commit", "-qm", "both")
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    for at in (a, b):
        one.git("reset", "-q", "--hard", "main", at=at)
    one.look()
    for n in range(12):
        one.edits(a, f"x + {n}\n", f"x - {n}\n", "big.py")
        one.edits(b, f"x + {n}\n", f"x - {n}\n", "far.py")
    (b / "big.py").unlink()
    os.utime(b, (time.time() + 9, time.time() + 9))
    one.ask(b)
    one.look()
    for name in ("alpha", "beta"):
        said = one.told(name)
        assert "big.py (project)" in said and "Settle it directly" in said, name


def test_what_was_small_and_is_not_any_more_is_told_then_and_once(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_clash, "find", unknown)
    a, b = much_else(one)
    a_small_part(one, a, b)
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    # The rest of what one of them did is gone. Now this is all that it changes.
    one.git("reset", "-q", "--soft", "main", at=a)
    one.git("rm", "-qf", "alpha.py", at=a)
    one.ask(a)
    one.look()
    for name in ("alpha", "beta"):
        assert "Settle it directly" in one.told(name), name
    # And that stays so, however much is added again.
    adds_much(one, a)
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    assert "Not settled yet" in str(neighbours.short(one.seen("alpha"), time.time()))


def talk(one: Machine) -> None:
    one.wrote("alpha", one, "beta")
    one.wrote("beta", one, "alpha")


def test_two_that_are_in_touch_are_told_only_if_they_go_on_without_a_word(
    one: Machine,
) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    now = time.time()
    # About this, or about something else. Nobody but them can know.
    talk(one)
    one.edits(a, "found += row", "found += 2 * row")
    one.edits(b, "found += row", "found += 3 * row")
    one.look(now + 5)
    assert not one.told("alpha") and not one.told("beta")
    assert "· settled ·" in str(neighbours.render(one.seen("beta"), time.time()))
    assert not one.seen("beta")["waiting_here"]
    # Still in touch, and later nobody has changed anything.
    one.edits(b, "found += 3 * row", "found += 4 * row", when=now + 1200)
    for later in (1210, 7200):
        one.look(now + later)
        assert not one.told("alpha") and not one.told("beta"), later
    one.edits(a, "found += 2 * row", "found += 5 * row", when=now + 7300)
    one.look(now + 7310)
    for name in ("alpha", "beta"):
        assert "Settle it directly" in one.told(name), name


@pytest.mark.parametrize("late", [False, True])
def test_what_counts_is_when_they_talked_and_not_when_a_machine_hears_of_it(
    one: Machine, late: bool
) -> None:
    """They talked, and then both began to change the same."""
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    now = time.time()
    one.edits(a, "found += row", "found += 2 * row", when=now + 5)
    one.edits(b, "found += row", "found += 3 * row", when=now + 5)
    if late:
        # The word of the talk comes only when the line lies ready.
        one.look(now + 6)
        assert neighbours.lying(one.config.state)
    one.wrote("alpha", one, "beta", when=now + 1)
    one.wrote("beta", one, "alpha", when=now + 1)
    one.look(now + 8)
    assert not one.told("alpha") and not one.told("beta")
    one.edits(b, "found += 3 * row", "found += 4 * row", when=now + 3600)
    one.look(now + 3601)
    for name in ("alpha", "beta"):
        assert "Settle it directly" in one.told(name), name


def test_whoever_has_agreed_before_the_first_look_is_not_told_later(
    one: Machine,
) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    now = time.time()
    one.edits(a, "found += row", "found += 2 * row", when=now + 1)
    one.edits(b, "found += row", "found += 3 * row", when=now + 2)
    one.wrote("alpha", one, "beta", when=now + 5)
    one.wrote("beta", one, "alpha", when=now + 5)
    one.look(now + 8)
    one.edits(b, "found += 3 * row", "found += 4 * row", when=now + 3600)
    one.look(now + 3601)
    assert not one.told("alpha") and not one.told("beta")


def test_what_lies_ready_is_taken_back_once_they_have_talked(one: Machine) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    one.edits(a, "found += row", "found += 2 * row")
    one.edits(b, "found += row", "found += 3 * row")
    one.look()
    assert len(neighbours.lying(one.config.state)) == 2
    one.wrote("alpha", one, "beta")
    one.look()
    assert "Settle it directly" in one.told("alpha"), "nobody has answered yet"
    one.wrote("beta", one, "alpha")
    one.look()
    assert not one.told("beta")
    # That was after it had begun, so it is settled for good.
    now = time.time()
    one.edits(b, "found += 3 * row", "found += 4 * row", when=now + 7200)
    one.look(now + 7210)
    assert not one.told("alpha") and not one.told("beta")


def test_a_talk_long_before_it_begins_has_settled_nothing(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_clash, "find", unknown)
    now = time.time()
    a, b = much_else(one)
    a_small_part(one, a, b)
    talk(one)
    one.look()
    later = now + 7200
    for at, by in ((a, 2), (b, 3)):
        one.edits(at, "found += row", f"found += {by} * row", when=later)
        one.edits(at, "found *= row", f"found *= {by} * row", when=later)
    one.look(later + 9)
    assert "Settle it directly" in one.told("alpha")
    seen = one.seen("alpha")["overlaps"]
    assert len(seen) == 3 and not any(thing["settled"] for thing in seen)


def test_what_is_settled_stays_so_beside_a_small_part(one: Machine) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    one.edits(a, "found *= row", "found *= 2 * row")
    one.edits(b, "found *= row", "found *= 3 * row")
    one.look()
    assert "changes other in app.py" in one.told("alpha")
    now = time.time()
    talk(one)
    adds_much(one, a)
    adds_much(one, b)
    a_small_part(one, a, b)
    for later in (9, 7200):
        one.look(now + later)
        assert len(one.seen("alpha")["overlaps"]) == 2
        shown = "\n".join(neighbours.render(one.seen("alpha"), now + later))
        assert "· settled ·" in shown, later


def test_a_small_part_that_is_gone_leaves_nothing(one: Machine) -> None:
    a, b = much_else(one)
    a_small_part(one, a, b)
    one.look()
    ask = "SELECT count(*) FROM told"
    with neighbours.opened(one.config.state) as db:
        assert db and db.execute(ask).fetchone() == (2,)
    one.edits(b, '{"b": 1}', "{}", "words.json")
    one.look()
    with neighbours.opened(one.config.state) as db:
        assert db and db.execute(ask).fetchone() == (0,)


def test_what_lies_ready_is_read_though_it_has_become_a_small_part(
    one: Machine,
) -> None:
    """The other one was told already, and waits for an answer."""
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    a_small_part(one, a, b)
    one.look()
    assert "Settle it directly" in one.told("alpha"), "it is all that they change"
    adds_much(one, a)
    adds_much(one, b)
    one.look()
    assert "Settle it directly" in one.told("beta")


def test_without_functions_the_file_is_the_place(one: Machine) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    one.edits(a, "{}", '{"a": 1}', "words.json")
    one.edits(b, "{}", '{"b": 1}', "words.json")
    one.look()
    assert "changes words.json (project)" in one.told("alpha")


def test_what_was_there_before_is_listed_and_speaks_up_when_it_is_changed_again(
    one: Machine,
) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    hour_ago = time.time() - 3600
    one.edits(a, "found = 0", "found = 7", when=hour_ago)
    one.edits(b, "found = 0", "found = 9", when=hour_ago)
    one.commits(b, when=hour_ago)
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    (listed,) = one.seen("alpha")["overlaps"]
    assert listed["place"] == "total" and listed["told"] == 0
    # A new base is no new change, and a new message neither.
    later = time.time() + 30
    one.git("commit", "-q", "--allow-empty", "-m", "of others")
    one.git("rebase", "-q", "main", at=b, when=later)
    log = one.git("reflog", "--date=unix", at=b)
    assert "rebase (pick)" in log
    one.ask(b)
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    one.edits(b, "found += row", "found += 5 * row", when=time.time() + 90)
    one.look()
    assert "total" in one.told("alpha") and "total" in one.told("beta")


def test_it_is_settled_once_both_have_heard_from_each_other(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    a, b = pair(one, two)
    one.edits(a, "found = 0", "found = 7")
    two.edits(b, "found = 0", "found = 9")
    one.look()
    two.look()
    one.meets(two)

    def settled() -> list[bool]:
        for machine in (one, two):
            machine.look()
        one.meets(two)
        return [
            m.seen(n)["overlaps"][0]["settled"]
            for m, n in ((one, "alpha"), (two, "beta"))
        ]

    assert settled() == [False, False]
    two.wrote("beta", one, "alpha")
    assert settled() == [False, False], "it was sent and not answered"
    one.wrote("alpha", two, "beta")
    assert settled() == [True, True]
    # It stays so when the messages are long over.
    later = time.time() + 3 * 86_400
    one.look(later)
    assert one.seen("alpha")["overlaps"][0]["settled"]
    for machine in (one, two):
        with neighbours.opened(machine.config.state) as db:
            assert db and "private" not in str(neighbours_list.parts(db))


def test_only_an_open_thread_holds_anything(one: Machine) -> None:
    a = one.thread("alpha")
    done, kept = (
        one.thread(name, settledOverride=how)
        for name, how in (("done", "settled"), ("kept", "active"))
    )
    one.look()
    for at in (a, done, kept):
        one.edits(at, "found = 0", f"found = {len(str(at))}")
    one.look()
    said = one.told("alpha")
    assert "The work of kept" in said and "The work of done" not in said
    assert not one.told("done")
    one.sql(
        "UPDATE orchestration_v2_projection_threads SET payload_json = json_set(payload_json, '$.archivedAt', 'x')"
    )
    one.look()
    assert not one.seen("alpha")["overlaps"]


def test_nobody_is_invited_to_write_to_a_child_that_is_done(one: Machine) -> None:
    a = one.thread("alpha")
    one.thread("chief", own=False)
    lineage = {"parentThreadId": "mcp:chief", "relationshipToParent": "subagent"}
    child = one.thread("child", state="completed", lineage=lineage)
    one.look()
    one.edits(child, "found = 0", "found = 9")
    one.edits(a, "found = 0", "found = 7")
    one.look()
    said = one.told("alpha")
    assert "(finished)" in said and "don't write to it" in said
    assert 'threadId="mcp:child"' not in said and 'threadId="mcp:chief"' in said


def test_a_thread_that_rests_reads_it_at_its_next_turn(one: Machine) -> None:
    a, b = one.thread("alpha"), one.thread("beta", state="completed", ago=7200)
    one.look()
    one.edits(b, "found = 0", "found = 9")
    one.edits(a, "found = 0", "found = 7")
    one.look()
    assert "(resting for 2 h)" in one.told("alpha")
    one.runs("beta", "running")
    assert "The work of alpha" in one.told("beta")


def test_every_machine_has_the_whole_list_and_names_who_is_silent(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two, three = another("two"), another("three")
    for machine in (one, two, three):
        machine.thread(f"on-{machine.name}")
        machine.look()
    two.meets(two)
    two.meets(one)
    # The third one has never met the first, and the first can be off now.
    two.meets(three)
    names = {row["name"]: row["threads"] for row in three.seen()["machines"]}
    assert names == {"one": 1, "two": 1, "three": 1}
    listed = neighbours_list.listing(three.config.state, None, time.time())["threads"]
    assert {row["thread"] for row in listed} == {
        "mcp:on-one",
        "mcp:on-two",
        "mcp:on-three",
    }
    launcher = one.home / ".local/bin/harness"
    launcher.unlink()
    three.meets(one)
    (line,) = three.seen()["not_reached"]
    assert (line["name"], line["problem"]) == ("one", "no harness there")
    text = "\n".join(neighbours.render(three.seen(), time.time() + 7200))
    assert (
        "Not reached: one (no harness there), tried 2 h ago" in text
        and "heard 2 h ago" in text
    )
    launcher.write_text("#!/bin/sh\nexit 2\n")
    launcher.chmod(0o755)
    three.meets(one)
    assert "too old" in three.seen()["not_reached"][0]["problem"]
    assert (
        len(neighbours_list.listing(three.config.state, None, time.time())["threads"])
        == 3
    )


def test_a_machine_that_was_only_busy_is_asked_again_soon(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    pair(one, two)
    launcher = two.home / ".local/bin/harness"
    text = launcher.read_text()
    launcher.write_text("#!/bin/sh\nexit 1\n")
    now = time.time()

    def row() -> list[Any]:
        with neighbours.writing(one.config.state) as db:
            (found,) = neighbours_meet._lines(db).values()  # pyright: ignore[reportPrivateUsage]
        return found

    def due(after: float) -> float:
        return neighbours_meet._due(row(), "new", row()[0] + after)  # pyright: ignore[reportPrivateUsage]

    one.meets(two)
    assert one.problems == {"two": "its harness broke off (1)"}
    # The second try is waited for, the later ones come with the next look.
    assert (due(10), due(31)) == (20, 0)
    pauses: list[float] = []
    for _ in range(5):
        with neighbours.writing(one.config.state) as db:
            db.execute("UPDATE lines SET tried = ?", (now - 1000,))
        one.exchanges()
        pauses.append(row()[1])
    assert pauses == [60, 120, 240, 300, 300]
    assert (due(299), due(300)) == (float("inf"), 0)
    launcher.write_text(text)
    with neighbours.writing(one.config.state) as db:
        db.execute("UPDATE lines SET tried = ?", (now - 1000,))
    one.exchanges()
    assert row()[3] == ""


def test_all_machines_can_have_the_same_settings(
    one: Machine, another: Callable[[str], Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    two = another("two")
    """Nobody calls itself as the others do: a laptop is named after its network."""
    monkeypatch.setattr(socket, "gethostname", lambda: "192.0.2.5")
    one.thread("alpha")
    one.look()
    assert [m["name"] for m in one.seen()["machines"]] == ["192.0.2.5"]
    # It meets itself once, and knows from then on which one it is.
    one.meets(one, two)
    assert one.problems == {}
    with neighbours.writing(one.config.state) as db:
        assert db.execute("SELECT name FROM lines").fetchall() == [("two",)]
    one.meets(one, two)
    one.look()
    others = neighbours_meet._others(one.config)  # pyright: ignore[reportPrivateUsage]
    assert set(others or ()) == {"two"}, "it does not visit itself again"
    # And here it has the name that is in the settings.
    assert [m["name"] for m in one.seen()["machines"]] == ["one", "two"]


def test_a_machine_that_has_no_settings_has_its_name_from_its_visitors(
    one: Machine, another: Callable[[str], Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    two, three = another("two"), another("three")
    monkeypatch.setattr(socket, "gethostname", lambda: "ubuntu-32gb")
    for machine in (one, two, three):
        machine.thread(f"on-{machine.name}")
        machine.look()
    two.meets(two)
    two.meets(one)
    two.meets(three)
    two.meets(one)
    # The first and the third one never meet. Each knows the other through the second, by the name that this one uses.
    for machine in (one, three):
        machine.look()
        assert [m["name"] for m in machine.seen()["machines"]] == [
            "one",
            "three",
            "two",
        ]
    listed = neighbours_list.listing(three.config.state, None, time.time())["threads"]
    assert {(row["machine"], row["thread"]) for row in listed} == {
        ("one", "mcp:on-one"),
        ("two", "mcp:on-two"),
        ("three", "mcp:on-three"),
    }


def test_a_list_that_was_lost_goes_on_with_its_numbers(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    a, _ = pair(one, two)
    for word in ("7", "8", "9"):
        one.edits(a, "found = ", f"found = {word}")
        one.look()
    one.meets(two)
    shutil.rmtree(neighbours.store(one.config.state).parent)
    one.thread("gamma")
    one.look()
    one.meets(two)
    one.meets(two)
    listed = neighbours_list.listing(two.config.state, None, time.time())["threads"]
    assert "mcp:gamma" in {row["thread"] for row in listed}


def closes(on: Machine, name: str, how: str) -> None:
    """What T3 makes of an entry that somebody closes. Of a deleted one nothing is left but the entry itself."""
    now = stamp(time.time())
    about = {"settled": {"settledOverride": "settled", "settledAt": now}, "archived": {"archivedAt": now}, "deleted": {"deletedAt": now}}  # fmt: skip
    table = "orchestration_v2_projection_threads"
    on.sql(
        f"UPDATE {table} SET payload_json = json_patch(payload_json, ?) WHERE thread_id = ?",
        json.dumps(about[how] | {"updatedAt": now}),
        f"mcp:{name}",
    )
    if how == "deleted":
        on.sql(f"UPDATE {table} SET title = 'Deleted thread' WHERE thread_id = ?", f"mcp:{name}")  # fmt: skip
        for what in ("messages", "runs"):
            on.sql(f"DELETE FROM orchestration_v2_projection_{what} WHERE thread_id = ?", f"mcp:{name}")  # fmt: skip


@pytest.mark.parametrize("closed", ["", "settled", "archived", "deleted"])
def test_a_moved_thread_has_its_new_address_and_keeps_what_it_made(
    one: Machine, another: Callable[[str], Machine], closed: str
) -> None:
    two = another("two")
    a, b = pair(one, two)
    one.edits(a, "found = 0", "found = 7")
    one.commits(a)
    one.look()
    gone = {"state": "departed", "environmentId": two.id, "threadId": "mcp:alpha-2"}
    one.thread("alpha", folder=a, handoff=gone)
    if closed:
        closes(one, "alpha", closed)
    one.git("worktree", "remove", "--force", str(a))
    one.git("branch", "-D", "alpha")
    two.thread("alpha-2")
    two.edits(b, "found = 0", "found = 9")
    two.look()
    one.look()
    one.meets(two)
    said = two.told("beta")
    assert f't3_thread_send(threadId="mcp:alpha-2", environmentId="{two.id}")' in said
    assert "The work of beta" in two.told("alpha-2")


def test_only_the_last_two_thousand_that_have_left_are_followed(one: Machine) -> None:
    """T3 keeps the entry of each one for ever, and the list goes to all machines."""
    one.sql(
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 2500)"
        " INSERT INTO orchestration_v2_projection_threads SELECT 'gone' || i, 'project', 'Deleted thread',"
        " json_object('deletedAt', 'x', 'updatedAt', strftime('%Y-%m-%dT%H:%M:%fZ', '2026-12-01', '+' || i || ' minutes'),"
        " 'handoff', json_object('state', 'departed', 'environmentId', 'two', 'threadId', 'new' || i)) FROM n"
    )
    began = time.monotonic()
    seen = threads.look(time.time())
    assert time.monotonic() - began < 1
    assert seen and seen.moved.keys() == {f"gone{i}" for i in range(501, 2501)}
    assert seen.left.keys() == seen.moved.keys() and not seen.threads


def test_clocks_that_differ_change_nothing(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    launcher = two.home / ".local/bin/harness"
    slow = "import time; real = time.time; time.time = lambda: real() - 7200; import harness_cli, sys; sys.exit(harness_cli.main())"
    launcher.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(slow)} "$@"\n'
    )
    a, b = one.thread("alpha"), two.thread("beta")
    one.look()
    one.meets(two)
    # There it is two hours earlier, and so are the times of its files.
    two.edits(b, "found = 0", "found = 9", when=time.time() - 7200 + 2)
    two.look(time.time() - 7200)
    one.edits(a, "found = 0", "found = 7")
    one.look()
    one.meets(two)
    assert "The work of beta" in one.told("alpha") and "The work of alpha" in two.told(
        "beta"
    )
    assert all(abs(time.time() - row["heard"]) < 60 for row in one.seen()["machines"])


def test_in_a_shared_folder_the_claims_say_who_it_was(one: Machine) -> None:
    a = one.thread("alpha")
    for name in ("lead", "helper", "third"):
        one.thread(name, own=False)
    one.look()
    one.edits(one.root, "found = 0", "found = 9")
    one.edits(a, "found = 0", "found = 7")
    one.look()
    assert not one.told("alpha"), "nobody can say whose change that is"
    for name in ("lead", "helper"):
        radar.claim_paths(
            one.config, one.root, radar.Actor(f"mcp:{name}", "claude", True), ["app.py"]
        )
    one.ask(one.root)
    one.edits(a, "found = 7", "found = 8", when=time.time() + 5)
    one.look()
    said = one.told("alpha")
    assert (
        "The work of lead" in said
        and "The work of helper" in said
        and "third" not in said
    )
    assert "The work of helper" in one.told("lead") and not one.told("third")


def test_a_list_that_everybody_touches_counts_for_nobody(one: Machine) -> None:
    (one.root / ".harness.toml").write_text(
        '[neighbours]\nignore = ["words.json", "gen/*"]\n'
    )
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    for at in (a, b):
        one.edits(at, "{}", f'"{at}"', "words.json")
    one.look()
    assert not one.told("alpha") and not one.seen("alpha")["overlaps"]


@pytest.mark.parametrize(
    "raw", [{"ignored": []}, {"ignore": "x"}, {"ignore": [""]}, {"ignore": [1]}]
)
def test_a_wrong_setting_is_refused_by_name(raw: dict[str, Any]) -> None:
    with pytest.raises(HarnessError) as error:
        neighbours.validate(raw)
    assert str(error.value.detail["key"]).startswith("neighbours.")


def test_one_number_for_two_migrations(one: Machine) -> None:
    for name, file in (("alpha", "0007_a.py"), ("beta", "0007_b.py")):
        at = one.thread(name) / "alembic/versions"
        at.mkdir(parents=True)
        one.look()
        (at / file).write_text("revision = '0007'\n")
        os.utime(at / file, (time.time() + 2, time.time() + 2))
        one.ask(at)
    one.look()
    assert "migration 0007 in alembic/versions" in one.told("alpha")
    listed = neighbours_list.listing(one.config.state, one.root, time.time())["threads"]
    assert [row["migrations"] for row in listed] == [["0007"], ["0007"]]


# ---- The number of a migration on several machines ----------------------------------------------------------------------


def with_migrations(machine: Machine) -> None:
    at = machine.root / "alembic/versions"
    at.mkdir(parents=True)
    (at / "0007_first.py").write_text("revision = '0007'\ndown_revision = None\n")
    machine.git("add", "-A")
    machine.git("commit", "-qm", "a migration", when=1_790_000_100)
    machine.git("update-ref", "refs/remotes/origin/main", "HEAD")


def number(machine: Machine, who: str) -> dict[str, Any]:
    machine.here()
    actor = radar.Actor(f"mcp:{who}", "claude", True)
    return locks.allocate_migration(machine.config, machine.root, actor, slug=who)


# ---- What a branch has made itself --------------------------------------------------------------------------------------


def holds(machine: Machine, later: float = 0) -> dict[str, list[str]]:
    machine.look(time.time() + later)
    rows = neighbours_list.listing(machine.config.state, None, time.time())["threads"]
    return {
        row["thread"][4:]: sorted(row["changes"].get("project", {}).get("app.py", []))
        for row in rows
    }


def test_what_a_branch_took_over_is_not_its_own(one: Machine) -> None:
    a = one.thread("alpha")
    one.edits(a, "found = 0", "found = 7")
    made = one.commits(a, "of alpha")
    b = one.thread("beta", start="alpha")
    one.edits(b, "found = 1", "found = 9")
    one.commits(b, "of beta")
    c = one.thread("gamma")
    later = time.time() + 60
    one.git("cherry-pick", made, at=c, when=later)
    one.git("merge", "-q", "--no-edit", "beta", at=c, when=later)
    assert holds(one) == {"alpha": ["total"], "beta": ["other"], "gamma": []}
    # Rebased onto a new base each has the same as before.
    one.git("commit", "-q", "--allow-empty", "-m", "of others")
    one.git("rebase", "-q", "main", at=b)
    assert holds(one) == {"alpha": ["total"], "beta": ["other"], "gamma": []}
    # What is published is nobody's open change, also as a copy.
    one.git("cherry-pick", made)
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert holds(one, ALL_S + 1) == {"alpha": [], "beta": ["other"], "gamma": []}


def test_what_a_closed_thread_made_belongs_to_nobody(one: Machine) -> None:
    closed = one.thread("closed", settledOverride="settled")
    one.edits(closed, "found = 0", "found = 7")
    one.commits(closed, "of the closed one")
    joined = one.thread("joined", start="closed")
    one.edits(joined, "found = 1", "found = 9")
    one.commits(joined, "own")
    assert holds(one) == {"joined": ["other"]}


@pytest.mark.parametrize(
    ("way", "made"),
    [
        (["merge", "-q", "--ff-only", "feat(edit)"], False),
        (["cherry-pick", "--ff", "feat(edit)"], False),
        (["pull", "-q", "--ff-only", ".", "feat(edit)"], False),
        (["pull", "-q", "--rebase", ".", "feat(edit)"], False),
        (["rebase", "-q", "main"], False),
        (["rebase", "-q", "-i", "main"], True),
        (["cherry-pick", "feat(edit)"], True),
    ],
    ids=["merge", "forward", "pull", "pull on top", "rebase", "reword", "pick"],
)
def test_only_what_makes_a_commit_says_whose_it_is(
    one: Machine, way: list[str], made: bool
) -> None:
    """Git's log names the step first. The name of a branch and the title of a commit can look like one."""
    at = one.home / ".t3/worktrees/project/theirs"
    one.git("worktree", "add", "-q", "-b", "feat(edit)", str(at))
    one.edits(at, "found = 0", "found = 7")
    title = "Fix the (edit): of a (merge) or (pick): path"
    one.commits(at, title, when=time.time() - 60)
    a = one.thread("alpha")
    if way[0] == "rebase":
        # A rebase takes along what was taken over before.
        one.git("merge", "-q", "--ff-only", "feat(edit)", at=a)
        one.git("commit", "-q", "--allow-empty", "-m", "ahead")
        one.patch.setenv("GIT_SEQUENCE_EDITOR", "sed -i -e 1s/pick/reword/")
        one.patch.setenv("GIT_EDITOR", "true")
    elif "--rebase" in way or made:
        # There is something of its own, which goes on top of it.
        one.git("commit", "-q", "--allow-empty", "-m", "own", at=a)
    one.git(*way, at=a)
    one.git("worktree", "remove", "--force", str(at))
    one.git("branch", "-qD", "feat(edit)")
    one.ask(a)
    assert "found = 7" in (a / "app.py").read_text()
    assert holds(one) == {"alpha": ["total"] if made else []}


@pytest.mark.parametrize("title", ["Fix the (merge) path", "rebase (pick): no"])
def test_a_title_that_looks_like_a_step_hides_no_change(
    one: Machine, title: str
) -> None:
    a = one.thread("alpha")
    one.edits(a, "found = 0", "found = 7")
    one.commits(a, title)
    assert holds(one) == {"alpha": ["total"]}


def test_the_line_of_a_fork_is_published(one: Machine) -> None:
    one.edits(one.root, "found = 0", "found = 7")
    one.commits(one.root, "of others")
    one.git("update-ref", "refs/remotes/upstream/main", "HEAD")
    a = one.thread("alpha")
    one.git("reset", "-q", "--hard", "HEAD~1")
    one.edits(a, "found = 1", "found = 9")
    assert holds(one) == {"alpha": ["other"]}


@pytest.mark.parametrize(
    ("path", "head", "place"),
    [
        ("a.py", "async def total(rows, *, at):", "total"),
        ("a.py", "class Total(Base):", "Total"),
        ("a.tsx", "export const Grid = memo(() => {", "Grid"),
        ("a.ts", "import { a } from 'b'", ""),
        ("a.md", "## The rule", "The rule"),
        ("a.json", '"total": [', ""),
        ("a.py", "", ""),
    ],
)
def test_the_name_of_a_place(path: str, head: str, place: str) -> None:
    assert own_changes.place_in(path, head) == place


# ---- What it costs -----------------------------------------------------------------------------------------------------


def questions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from harness_core.leak import repository

    asked: list[str] = []
    real = repository.git

    def counted(cwd: Path, *args: str, **more: Any) -> bytes:
        asked.append(next(a for a in args if a[0] != "-" and "=" not in a))
        return real(cwd, *args, **more)

    from harness_core import parity

    monkeypatch.setattr(own_changes, "git", counted)
    monkeypatch.setattr(parity, "git", counted)
    monkeypatch.setattr(neighbours_clash, "git", counted)
    return asked


def test_git_is_asked_as_often_for_many_threads_as_for_one(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What is asked for a few pairs has its own test, and its own limit.
    monkeypatch.setattr(neighbours_clash, "find", unknown)
    counts: list[int] = []
    at = one.root
    for size in (1, 12):
        for n in range(len(counts), size):
            at = one.thread(f"t{n}", state="completed", ago=60)
            for k in range(1 + n % 3):
                one.edits(at, "found = 0", f"found = 0 + {n}{k}")
                one.commits(at, f"{n} {k}")
        one.look()
        # Now all is known, and one of them commits once more.
        one.edits(at, "found = 1", f"found = 1 + {size}")
        one.commits(at, f"again {size}")
        asked = questions(monkeypatch)
        one.look()
        counts.append(len(asked))
    assert counts[0] == counts[1], "one more command for more threads"
    asked = questions(monkeypatch)
    assert not one.look() and not asked, "nothing has happened"


def test_an_edit_reads_only_the_repository_it_is_in(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread can work in a folder with several, and the hook knows which file was edited."""
    at = one.home / ".t3/worktrees/several"
    a = one.thread("alpha", folder=at)
    for name in ("first", "second"):
        one.git("worktree", "add", "-q", "-b", f"alpha-{name}", str(at / name), "main")
        one.git("clone", "-q", str(one.root), str(one.home / name))
    # Two repositories are two only if each has a Git folder of its own.
    one.git("worktree", "remove", str(at / "second"))
    second = one.home / "second"
    one.git("worktree", "add", "-q", "-b", "alpha", str(at / "second"), at=second)
    one.look()
    asked = questions(monkeypatch)
    edit = {"file_path": str(at / "second/app.py")}
    hooked = dict(cwd=str(a), tool_name="Edit", tool_input=edit)
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    neighbours.at_event(hooked, one.config.state)
    one.look()
    assert asked.count("status") == 1
    neighbours.at_event(dict(cwd=str(a)), one.config.state)
    one.look()
    assert asked.count("status") == 3


def test_what_nobody_names_is_looked_at_in_turn(one: Machine) -> None:
    """Not every program says after a shell command that it has changed something."""
    places = [one.thread(f"t{n}") for n in range(6)]
    one.look()
    later = time.time() + 120
    for at in places:
        path = at / "app.py"
        path.write_text(CODE.replace("found = 0", f"found = {len(str(at))}7"))
        os.utime(path, (later, later))
    seen: list[int] = []
    for n in range(3):
        neighbours_look.look(one.config, later + n, [])
        rows = neighbours_list.listing(one.config.state, None, later)["threads"]
        seen.append(sum(bool(row["changes"]) for row in rows))
    assert seen == [1, 2, 3]


def crowd(state: Path, here: str, size: int, files_: int) -> None:
    """A machine with so many threads, each with some files of its own and one that all change."""
    now = time.time()
    rows = {
        f"mcp:{n}": {
            **dict(
                title=f"The work of {n}",
                project="p",
                branch="b",
                parent="",
                ticket="",
                finished=False,
            ),
            **dict(state="running", last=now, folder="/x", own=True, repos=["r"]),
        }
        for n in range(size)
    }
    people = {
        f"{here}\t{id_}": {
            "keys": {},
            "loose": {
                **{f"{id_}/{k}.py": {"f": now + 5} for k in range(files_)},
                "all.py": {"f": now + 5},
            },
        }
        for id_ in rows
    }
    with neighbours.writing(state) as db:
        db.execute(
            "INSERT OR REPLACE INTO machines VALUES(?, 'here', ?, ?)", (here, now, now)
        )
        neighbours_list.keep(db, now, here={"id": here})
        said = dict(threads=rows, moved={}, heard={}, lines={}, unread=[], trouble="")
        repo = dict(id="r", name="repo", people=people, published=[])
        neighbours_list.say(db, here, {"threads": said, "repo:r": repo}, now)
        neighbours_list.compare(db, state, here, now)


def test_a_thousand_at_one_place_are_a_crowd_and_cost_a_hook_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[list[str]] = []
    sizes: list[int] = []
    for size in (2, 1000):
        state = tmp_path / f"state-{size}"
        began = time.process_time()
        crowd(state, "here", size, 5)
        assert time.process_time() - began < 5
        with neighbours.opened(state) as db:
            assert db
            sizes.append(db.execute("SELECT count(*) FROM told").fetchone()[0])
        statements: list[str] = []
        real = sqlite3.connect

        def connect(*args: Any, **more: Any) -> sqlite3.Connection:
            db = real(*args, **more)
            db.set_trace_callback(statements.append)
            return db

        monkeypatch.setattr(sqlite3, "connect", connect)
        said = neighbours.news(state, ["mcp:1"], time.time())
        assert not neighbours.news(state, ["mcp:1"], time.time())
        monkeypatch.setattr(sqlite3, "connect", real)
        ran.append(statements)
        # Nobody settles anything with a thousand others. The list names them.
        assert ("also changes f in all.py" in said) == (size == 2)
        seen = neighbours.overview(state, ["mcp:1"], time.time())
        shown = "\n".join(neighbours.render(seen, time.time()))
        assert ("999 threads: f in all.py" in shown) == (size == 1000)
    assert sizes == [2, 1000], "with pairs it would be a million"
    assert len(ran[0]) == len(ran[1])


# ---- The hooks -----------------------------------------------------------------------------------------------------------


def hook(machine: Machine, module: str, event: str, *args: str, **payload: Any) -> str:
    state = machine.config.state / module
    env = {
        **{
            "HOME": str(machine.home),
            "PATH": os.environ["PATH"],
            "HARNESS_COLOPHON_BIN": "/nonexistent/x",
        },
        "T3CODE_THREAD_ID": payload.pop("thread"),
    }
    data = {
        "hook_event_name": event,
        "session_id": "11111111-1111-1111-1111-111111111111",
        **payload,
    }
    code = f"import sys; sys.path.append(sys.argv[1]); from harness_core.{module} import hook; hook()"
    folder = str(Path(neighbours.__file__).parents[1])
    ran = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            code,
            folder,
            event,
            str(state),
            *args,
        ],
        input=json.dumps(data),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert not ran.returncode, ran.stderr
    said: dict[str, Any] = json.loads(ran.stdout) if ran.stdout.strip() else {}
    return said.get("hookSpecificOutput", {}).get("additionalContext", "")


def wait_for(what: Callable[[], object], seconds: float = 25) -> None:
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "too late"
        time.sleep(0.1)


@pytest.fixture
def ends(one: Machine) -> Iterator[None]:
    """Whatever the hooks have started stays for a minute. Here it ends with the test."""
    yield
    mark = neighbours.store(one.config.state).parent / "alive"
    if mark.is_file() and (number := mark.read_text()):
        with suppress(ProcessLookupError):
            os.kill(int(number), signal.SIGKILL)


def test_the_hooks_look_by_themselves_and_tell_both(one: Machine, ends: None) -> None:
    """Nobody runs a command here."""
    a, b = one.thread("alpha"), one.thread("beta")
    news = neighbours.store(one.config.state).parent / "news"
    turn = dict(thread="mcp:alpha", cwd=str(a), prompt="go on")
    assert not hook(one, "scale", "UserPromptSubmit", **turn)
    wait_for(lambda: one.seen("alpha").get("machines"))
    for at, word in ((a, "7"), (b, "9")):
        (at / "app.py").write_text(CODE.replace("found = 0", f"found = {word}"))
        os.utime(at / "app.py", (time.time() + 2, time.time() + 2))
    edit = dict(tool_name="Edit", tool_input={"file_path": str(a / "app.py")})
    shell = dict(tool_name="Bash", tool_input={"command": "ls"})
    args = ("1000000", "1000000", "/x")
    alpha = dict(thread="mcp:alpha", cwd=str(a), **edit)
    beta = dict(thread="mcp:beta", cwd=str(b), **shell)
    hook(one, "scale", "PostToolUse", **alpha)
    hook(one, "compact", "PostToolUse", *args, **beta)
    wait_for(lambda: news.is_dir() and len([*news.iterdir()]) == 2)
    assert "The work of beta" in hook(one, "scale", "PostToolUse", **alpha)
    # Whoever works in a shell only is told there.
    assert "The work of alpha" in hook(one, "compact", "PostToolUse", *args, **beta)
    assert not hook(one, "compact", "PostToolUse", *args, **beta)


def test_one_process_looks_for_all_and_ends_by_itself(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    state = one.config.state
    starts = [neighbours.wants(state, str(at), time.time()) for at in (a, b, a, b)]
    assert starts == [True, False, False, False]
    looked: list[list[str]] = []

    def look(_: paths.HarnessPaths, asked: list[str], memory: object) -> bool:
        looked.append(sorted(asked))
        if len(looked) == 1:
            neighbours.wants(state, str(b), time.time())
        return False

    met: list[str] = []
    monkeypatch.setattr(neighbours_look, "look", look)

    def visit(self: neighbours_meet.Teller, name: str, _: object, news: str) -> None:
        met.append(name)
        with neighbours.writing(state) as db:
            line = (name, time.time(), 0, news, "", "")
            db.execute("INSERT OR REPLACE INTO lines VALUES(?, ?, ?, ?, ?, ?)", line)
        # Meanwhile somebody else was here and has left the comparing to this process.
        assert neighbours.hands_over(state, time.time())
        self.back.set()

    compared: list[Path] = []

    def compare_here(state: Path) -> neighbours_list.Asked:
        compared.append(state)
        return neighbours_list.Asked()

    def load(_: object) -> dict[str, Any]:
        return {"two": {}, "three": {}}

    def nice(_: int) -> int:
        return 0

    monkeypatch.setattr(machines, "load", load)
    monkeypatch.setattr(neighbours_meet.Teller, "_visit", visit)
    monkeypatch.setattr(neighbours_look, "compare_here", compare_here)
    monkeypatch.setattr(neighbours_look, "STAYS_S", 0.5)
    monkeypatch.setattr(neighbours_look, "PAUSE", 0.01)
    monkeypatch.setattr(os, "nice", nice)
    before = signal.getsignal(signal.SIGALRM)
    try:
        neighbours_look.reader()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
    assert looked == [sorted(map(str, (a, b))), [str(b)]]
    # There was nothing new to tell after that, so each was met once.
    assert sorted(met) == ["three", "two"] and compared
    assert not neighbours.hands_over(state, time.time()), "nobody is there any more"
    # Now nobody is there, so the next one starts a look again. One that was ended from outside is not waited for.
    now = time.time()
    assert neighbours.wants(state, str(a), now)
    assert not neighbours.wants(state, str(a), now + 1)
    assert neighbours.wants(state, str(a), now + neighbours.ALIVE_S + 1)


@pytest.mark.parametrize("goes", [1, 2])
def test_no_look_and_no_other_machine_waits_for_git(
    one: Machine, monkeypatch: pytest.MonkeyPatch, goes: int
) -> None:
    """Git takes much longer here than a look. What is not answered in one go comes after a rest, at the latest in the end.

    What is left even then is for the next one that looks, which begins at once."""
    a = one.thread("alpha")
    state, did, spent = one.config.state, list[str](), [0.0]
    began = list[int]()
    monkeypatch.setattr(neighbours, "begin", lambda: began.append(1))
    costs = list[float]()
    ask = neighbours_list.Ask(("", "", ""), [], 0, ("", ""), "", "", "")
    left = neighbours_list.Asked("", 0, [ask])
    neighbours.wants(state, str(a), time.time())

    def look(_: object, asked: object, memory: neighbours_look.Memory) -> bool:
        did.append("look")
        if did.count("look") == 1:
            memory.git = left
        if did.count("look") < 3:
            neighbours.wants(state, str(a), time.time())
        return True

    def go(self: neighbours_meet.Teller) -> None:
        did.append("tell")
        self.next = float("inf")

    def settle(
        _: Path, asked: neighbours_list.Asked, now: float
    ) -> neighbours_list.Asked:
        if not asked.asks:
            return asked
        did.append("git")
        spent[0] += 10
        assert abs(now - time.time()) < 5
        return asked if did.count("git") <= goes else neighbours_list.Asked()

    def nothing(_: int) -> int:
        return 0

    def keep(_db: object, _now: float, **said: float) -> None:
        costs.append(said["cost"])

    monkeypatch.setattr(neighbours_look, "keep", keep)
    monkeypatch.setattr(neighbours_look, "look", look)
    monkeypatch.setattr(neighbours_look, "_spent", lambda: spent[0])
    monkeypatch.setattr(neighbours_look, "cpu", lambda: spent[0])
    monkeypatch.setattr(neighbours_clash, "settle", settle)
    monkeypatch.setattr(neighbours_meet.Teller, "go", go)
    monkeypatch.setattr(neighbours_look, "STAYS_S", 0.5)
    monkeypatch.setattr(os, "nice", nothing)
    before = signal.getsignal(signal.SIGALRM)
    try:
        neighbours_look.reader()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
    assert did == ["look", "tell", "git", "look", "tell", "look", "tell", "git"]
    # What Git has taken does not count for the rest after a look.
    assert costs == [0, 0, 0]
    assert len(began) == neighbours.handed_over(state) == goes - 1


def test_a_broken_list_stops_nobody_and_is_made_anew(
    one: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    store = neighbours.store(one.config.state)
    for end in ("-wal", "-shm"):
        Path(f"{store}{end}").unlink(missing_ok=True)
    store.write_bytes(b"no list" * 1000)
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    assert neighbours.at_event({"cwd": str(a)}, one.config.state) == ""
    one.look()
    for at in (a, b):
        one.edits(at, "found = 0", f"found = {len(str(at))}0")
    one.look()
    # What lies ready can be broken as well.
    (slot,) = [
        slot
        for slot in (store.parent / "news").iterdir()
        if "of beta" in slot.read_text()
    ]
    slot.write_text("{")
    assert neighbours.at_event({"cwd": str(a)}, one.config.state) == ""
    assert "Other threads not shown" in capsys.readouterr().err
    assert "The work of alpha" in one.told("beta")


def test_the_commands_show_all_machines(
    one: Machine,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    two = another("two")
    a, b = pair(one, two)
    two.edits(b, "found = 0", "found = 9")
    one.edits(a, "found = 0", "found = 7")
    two.look()
    one.look()
    one.meets(two)
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
    monkeypatch.chdir(a)

    def run(*argv: str) -> str:
        assert harness_cli.main(argv) == 0
        return capsys.readouterr().out

    who = run("radar", "who", "app.py")
    assert '"The work of beta"' in who and "changes total" in who and two.id in who
    text = run("radar")
    assert "All machines:" in text and "not answered yet" in text and "mcp:beta" in text
    assert "Not settled yet with 1 thread(s)" in run("brief")
    rows = json.loads(run("radar", "threads", "--json"))["threads"]
    assert {row["thread"] for row in rows} == {"mcp:alpha", "mcp:beta"}
    assert all(row["link"].startswith("t3-thread:") for row in rows)
    assert "The work of beta" in run("radar", "threads")


def test_a_list_that_is_just_being_made_is_none_yet(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Others look at it while it is made."""
    at, seen = neighbours.store(one.config.state), set[int]()
    plain = files.open_sqlite

    def look(_statement: str) -> None:
        with closing(sqlite3.connect(at)) as db:
            seen.add(db.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0])

    def watched(*args: Any, **more: Any) -> sqlite3.Connection:
        db = plain(*args, **more)
        db.set_trace_callback(look)
        return db

    monkeypatch.setattr(files, "open_sqlite", watched)
    with neighbours.writing(one.config.state):
        pass
    look("when it is made")
    assert len(seen) == 2 and 0 in seen, "nothing, and then all of it"


def test_no_t3_no_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = paths.resolve({"HOME": str(tmp_path)})
    assert threads.look(0) is None and not neighbours_look.look(config)
    assert neighbours.render(neighbours.overview(config.state, [], 0.0), 0.0) == []
