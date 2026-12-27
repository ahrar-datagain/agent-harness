"""Whoever changes the same place as somebody else knows it, on whichever machine. With invented machines and threads."""

import json
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    locks,
    machines,
    neighbours,
    neighbours_clash,
    neighbours_list,
    neighbours_look,
    neighbours_meet,
    neighbours_place,
    own_changes,
    paths,
    places,
    radar,
    threads,
    trip,
)
from harness_core.errors import HarnessError
from harness_core.neighbours_look import ALL_S
from harness_core.numbers import days as numbers_days
from harness_core.numbers import table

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


def test_a_part_to_which_everybody_adds_says_nothing_and_the_rest_does(
    one: Machine,
) -> None:
    (one.root / ".harness.toml").write_text('[neighbours]\nignore = ["app.py#total"]\n')
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    for at, n in ((a, 2), (b, 3)):
        one.edits(at, "found += row", f"found += {n} * row")
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    for at, n in ((a, 2), (b, 3)):
        one.edits(at, "found *= row", f"found *= {n} * row")
    one.look()
    said = one.told("alpha")
    assert "in app.py" in said and "total in app.py" not in said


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


def talk(one: Machine) -> None:
    one.wrote("alpha", one, "beta")
    one.wrote("beta", one, "alpha")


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


def test_a_thread_that_rests_reads_it_at_its_next_turn(one: Machine) -> None:
    a, b = one.thread("alpha"), one.thread("beta", state="completed", ago=7200)
    one.look()
    one.edits(b, "found = 0", "found = 9")
    one.edits(a, "found = 0", "found = 7")
    one.look()
    assert "(resting for 2 h)" in one.told("alpha")
    one.runs("beta", "running")
    assert "The work of alpha" in one.told("beta")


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


@pytest.mark.parametrize(
    "raw", [{"ignored": []}, {"ignore": "x"}, {"ignore": [""]}, {"ignore": [1]}]
)
def test_a_wrong_setting_is_refused_by_name(raw: dict[str, Any]) -> None:
    with pytest.raises(HarnessError) as error:
        neighbours.validate(raw)
    assert str(error.value.detail["key"]).startswith("neighbours.")


# ---- The number of a migration on several machines ----------------------------------------------------------------------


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


@pytest.fixture
def ends(one: Machine) -> Iterator[None]:
    """Whatever the hooks have started stays for a minute. Here it ends with the test."""
    yield
    mark = neighbours.store(one.config.state).parent / "alive"
    if mark.is_file() and (number := mark.read_text()):
        with suppress(ProcessLookupError):
            os.kill(int(number), signal.SIGKILL)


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


def test_no_t3_no_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = paths.resolve({"HOME": str(tmp_path)})
    assert threads.look(0) is None and not neighbours_look.look(config)
    assert neighbours.render(neighbours.overview(config.state, [], 0.0), 0.0) == []


@pytest.fixture
def room_elsewhere(
    one: Machine, another: Callable[[str], Machine], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    two, now = another("two"), datetime.now(UTC).isoformat()
    model = {"instanceId": "claudeAgent", "model": "claude-opus-5-6"}
    one_model: dict[str, Any] = {"slug": model["model"], "capabilities": {"optionDescriptors": []}}  # fmt: skip
    about: dict[str, Any] = dict(
        instanceId="claudeAgent", driver="claudeAgent", enabled=True
    )
    about |= {"installed": True, "status": "ready", "auth": {"status": "ok"}}
    about |= {"checkedAt": now, "models": [one_model]}
    about["usageLimits"] = {"checkedAt": now, "windows": [{"kind": "session", "usedPercent": 10}]}  # fmt: skip
    for machine, other in (one, two), (two, one):
        t3 = machine.home / ".t3"
        (t3 / "caches").mkdir()
        (t3 / "caches/claudeAgent.json").write_text(json.dumps(about))
        codex = dict(
            about,
            instanceId="codex",
            driver="codex",
            models=[dict(one_model, slug="gpt-5")],
        )
        (t3 / "caches/codex.json").write_text(json.dumps(codex))
        own = {"providerInstances": {"claudeAgent": {"driver": "claudeAgent"}}}
        (t3 / "userdata/settings.json").write_text(json.dumps(own))
        machine.sql("INSERT INTO peer_environment_links VALUES(?, '')", other.id)
    one.thread("lead", modelSelection=model)

    # Before T3 has enough samples, all other readings still count.
    monkeypatch.setattr(neighbours_place, "_memory", lambda: 50)
    monkeypatch.setattr(neighbours_place, "_busy", lambda: 0)
    two.look()
    monkeypatch.setattr(neighbours_place, "_busy", lambda: 90)
    one.look()
    one.meets(two)
    rows = machines.load(one.config)

    def load(_config: paths.HarnessPaths, table: str = "machines") -> dict[str, Any]:
        return dict(rows) if table == "machines" else {}

    monkeypatch.setattr(machines, "load", load)
    return two


def test_a_new_thread_goes_where_there_is_room_with_all_it_needs(
    one: Machine, room_elsewhere: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    two, load = room_elsewhere, machines.load
    model = {"instanceId": "claudeAgent", "model": "claude-opus-5-6"}
    one.git("commit", "-q", "--allow-empty", "-m", "only here")
    brief = one.home / "notes/BRIEF.md"
    brief.parent.mkdir()
    brief.write_text("the brief")

    def opens(**more: object) -> dict[str, Any]:
        base = {"type": "worktree", "baseRef": "main", "startFromOrigin": False}
        call = {"title": "New", "message": f"Read {brief}.", **more}
        call.setdefault("workspaceStrategy", base)
        payload = {"tool_name": f"mcp__t3-code__{places.LAUNCH}", "tool_input": call}
        said = places.decide(one.config, payload, "mcp:lead", time.time())
        return said["hookSpecificOutput"]["updatedInput"] if said else {}

    call = opens()
    assert (call["environmentId"], call["modelSelection"]) == (two.id, model)
    assert call["message"] == f"Read {two.home}/notes/BRIEF.md."
    assert (two.home / "notes/BRIEF.md").read_text() == "the brief"
    begin = call["workspaceStrategy"]["baseRef"]
    assert two.git("rev-parse", begin) == one.git("rev-parse", "HEAD")
    # Nobody's file is written over, and what is only here keeps the thread here.
    (two.home / "notes/BRIEF.md").write_text("theirs")
    assert not opens() and (two.home / "notes/BRIEF.md").read_text() == "theirs"
    (one.root / "app.py").write_text("in no commit")
    assert not opens(message="See app.py", workspaceStrategy={"type": "root"})
    assert not opens(message=f"See {one.root}/app.py")
    assert opens(message="All is in the commit")
    assert not opens(message="Stay", environmentId=one.id)

    # Out of a folder that is shut only that goes which its patterns name, also by a link or with the whole folder.
    kept, notes = one.home / "kept", one.home / "notes"
    (kept / "open").mkdir(parents=True)
    (kept / "open/plan.md").write_text("the plan")
    (kept / "access.md").write_text("only here")
    (notes / "way.md").symlink_to(kept / "access.md")
    (notes / ".env").write_text("A=1")
    (notes / "key.txt").write_text("ghp_" + "a1B2c3D4e5F6" * 3)
    said = one.config.host_toml
    said.parent.mkdir(parents=True, exist_ok=True)
    said.write_text('[places.shut]\n"~/kept" = ["open/**/*.md"]\n')
    assert opens(message=f"See {kept}/open/plan.md.")
    assert (two.home / "kept/open/plan.md").read_text() == "the plan"
    never = ("kept/access.md", "kept", "notes/way.md", "notes/.env", "notes/key.txt")
    for name in never:
        assert not opens(message=f"See {one.home}/{name}."), name
        assert name == "kept" or not (two.home / name).exists()
    # Settings that can't be understood let nobody go.
    said.write_text("[places]\nclosed = true\n")
    assert not opens(message="All is in the commit")
    said.unlink()
    # The same rules apply to a different provider.
    other_model = {"instanceId": "codex", "model": "gpt-5"}
    (notes / "list.md").write_text("a list")
    assert opens(message=f"See {notes}/list.md", modelSelection=other_model)
    assert (two.home / "notes/list.md").read_text() == "a list"
    assert not opens(message=f"See {notes}/key.txt", modelSelection=other_model)
    # The last choice gets a thread only once nobody else has room.
    two.config.host_toml.parent.mkdir(parents=True, exist_ok=True)
    two.config.host_toml.write_text("[places]\nlast = true\n")
    monkeypatch.setattr(neighbours_look, "ALL_S", 0.001)
    for busy, goes in (60, False), (100, True):
        for machine, much in (two, 0), (one, busy):
            monkeypatch.setattr(neighbours_place, "_busy", lambda much=much: much)
            machine.look()
        one.meets(two)
        monkeypatch.setattr(machines, "load", load)
        assert bool(opens(message="All is in the commit")) == goes, busy


def test_a_helper_keeps_its_parent_and_needs_the_same_start(
    one: Machine, room_elsewhere: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = room_elsewhere
    brief = one.home / "notes/BRIEF.md"
    brief.parent.mkdir()
    brief.write_text("the brief")
    there = two.home / "notes/BRIEF.md"
    target = dict(providerInstanceId="codex", model="gpt-5", options={"effort": "high"})
    call = dict(
        isolation="worktree",
        task=f"Read {brief}.",
        target=target,
        mode="wait",
        timeoutMs=4000,
        role="review",
    )
    tool = "mcp__t3-code__delegate_task"

    def decide(deadline: float = float("inf"), **more: Any) -> dict[str, Any]:
        payload = {"tool_name": tool, "tool_input": {**call, **more}}
        said = places.decide(one.config, payload, "mcp:lead", time.time(), deadline)
        return said["hookSpecificOutput"] if said else {}

    assert not decide(0, clientRequestId="late")
    assert not decide(clientRequestId="late")
    assert not decide(isolation="shared")
    assert not decide(target={"environmentId": one.id})
    assert not decide(target={"projectId": "another"})
    unchanged = decide(target={"providerInstanceId": "absent", "model": "other"})
    assert "updatedInput" not in unchanged
    assert "no current" in unchanged["additionalContext"]
    rule = two.config.host_toml
    rule.parent.mkdir(parents=True, exist_ok=True)
    rule.write_text("[places]\ntake = false\n")
    assert not decide()
    rule.unlink()
    (brief.parent / ".env.local").write_text("A=1")
    assert not decide(task=f"Read {brief.parent}.")
    assert not there.exists()
    parent = one.home / ".t3/worktrees/project/lead"
    one.edits(parent, "found = 0", "found = 5")
    assert not decide(task="Review app.py")
    assert not decide(task=f"Review {one.root}/app.py")
    one.edits(parent, "found = 5", "found = 0")
    assert decide(
        target={"driverKind": "codex", "model": "gpt-5"}, task="Review app.py"
    )
    # The main checkout has moved on. The parent's own checkout still matches the other machine.
    one.git("commit", "-q", "--allow-empty", "-m", "only here")
    result = decide(clientRequestId="first")
    assert result["updatedInput"] == {
        **call,
        "task": f"Read {there}.",
        "clientRequestId": "first",
        "target": {**target, "environmentId": two.id, "projectId": "project"},
    }
    assert "taskId" in result["additionalContext"] and there.read_text() == "the brief"
    assert re.fullmatch(places.MATCHER, tool)
    assert not re.fullmatch(places.MATCHER, "mcp__t3-code__task_status")
    assert "environmentId" not in target
    # T3 will fetch the default branch anew. Even stale tracking refs must not send the brief.
    two.git("remote", "add", "origin", str(one.root))
    two.git("update-ref", "refs/remotes/origin/main", "HEAD")
    two.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    brief.write_text("changed")
    tip = decide(clientRequestId="stays")
    assert "t3_thread_launch" in tip["additionalContext"] and "updatedInput" not in tip
    assert not decide(clientRequestId="stays")
    assert not decide()
    assert there.read_text() == "the brief"
    assert decide(clientRequestId="first") == result
    # The same default check must accept a live branch at the parent's commit.
    two.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/lead")
    two.git("update-ref", "refs/remotes/origin/lead", "HEAD")
    assert decide(task="Review app.py")
    # The default branch lives on the caller. Only the exact host and repository can use its answer.
    two.git("config", "core.sshCommand", "false")
    two.config.host_toml.write_text(
        '[machines.one]\nssh="one"\nfolder="~/x"\npython="python3"\nuv="uv"\ncheckouts=[]\n'
    )
    with neighbours.writing(two.config.state) as db:
        db.execute("INSERT OR REPLACE INTO lines VALUES('one',0,0,'','',?)", (one.id,))
    for url in (f"ssh://other{one.root}", f"ssh://one{one.root}-other"):
        two.git("remote", "set-url", "origin", url)
        assert not decide()
    two.git("remote", "set-url", "origin", f"ssh://one{one.root}")
    assert decide()["updatedInput"]["target"]["environmentId"] == two.id
    two.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    assert not decide()
    two.git("remote", "remove", "origin")
    assert decide(target={})["updatedInput"]["target"] == {
        "environmentId": two.id,
        "projectId": "project",
    }
    assert there.read_text() == "changed"
    one.git("commit", "-q", "--allow-empty", "-m", "new work", at=parent)
    assert not decide()
    # T3 lets a helper wait on a machine whose account is empty, and says nothing. So it is said here, each time.
    cache = two.home / ".t3/caches/codex.json"
    now = datetime.now(UTC)
    empty = {"kind": "weekly", "usedPercent": 100}
    empty["resetsAt"] = (now + timedelta(days=3)).isoformat()
    limits = {"checkedAt": now.isoformat(), "windows": [empty]}
    cache.write_text(
        json.dumps(json.loads(cache.read_text()) | {"usageLimits": limits})
    )
    monkeypatch.setattr(neighbours_look, "ALL_S", 0.001)
    two.look()
    one.meets(two)
    for _ in range(2):
        tip = decide(target={**target, "environmentId": two.id, "projectId": "x"})
        assert "no room left on its account of codex until" in tip["additionalContext"]
        assert "updatedInput" not in tip


def test_the_numbers_of_two_machines_look_no_better_than_they_are() -> None:
    """Changes that both have seen, and days that one of them hasn't told yet: each of them would say "better"."""
    all_, end = [numbers_days.later("2026-12-26", -n) for n in range(13, -1, -1)], 1798300000.0  # fmt: skip

    def said(tokens: int, seen: int, told: int = 14) -> table.Machine:
        some, hours = all_[:told], [0, 0, 10, *[0] * 15]
        out = {day: [seen, 10, 10 * (n > 1), int(n > 1), hours] for n, day in enumerate(some[::-1])}  # fmt: skip
        row = {
            **{"rule": numbers_days.RULE, "until": some[-1], "since": some[0]},
            **{"noted": some[0], "spent": {}, "acted": {}},
            "projects": {
                "p": {
                    "name": "shop",
                    "repos": ["r"],
                    "days": {day: [20, 5, 0, tokens] for day in some},
                }
            },  # fmt: skip
            "repos": {
                "r": {
                    "name": "shop",
                    "days": out,
                }
            },  # fmt: skip
            "examples": {"p": {some[-1]: {"objections": [["thread", "1798200000"]]}}},
        }
        # What another machine gets of it is all of it.
        assert neighbours_list.plain(neighbours_list.NUMBERS, row) == row
        return table.Machine("one", end, row)

    def tokens(busy: table.Machine) -> table.Number:
        other = said(1_000_000, 2)._replace(name="other")
        (project,) = table.together({"a": busy, "b": other})
        # Ten changes a day, however many machines have seen them, and as long as one of them has told the day.
        assert table.number(project, "hours").cases == 70
        # What had to be repaired nobody knows of their own last two days. The other one knows it of all.
        assert table.number(project, "repaired").cases == 70
        return table.number(project, "tokens")

    both = tokens(said(99_000_000, 3))
    assert (both.value, both.verdict) == (10, table.OPEN)
    # The one that did nearly all of the work hasn't told two days yet, or it tells nothing any more: its days are missing, not cheap.
    for told in (12, 10):
        late = tokens(said(99_000_000, 3, told=told))
        assert (late.value, late.before, late.cases, late.verdict) == (10, 10, 10 * (told - 7), table.OPEN)  # fmt: skip
    # One that did little and no longer counts takes the number from nobody.
    assert tokens(said(100_000, 1, told=3)).cases == 70
