"""Messages that wait in T3's queue. The threads, their messages and the machines are invented."""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one

from harness_cli import review_hooks
from harness_core import (
    files,
    improve,
    inbox,
    listener_cpu,
    listener_work,
    migration_view,
    move_t3,
    neighbours,
    neighbours_list,
    radar,
    said_once,
    starts,
    t3_runs,
    telemetry,
    texts,
    waiting,
    who_hears,
)
from harness_core.bench import sure
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

T3 = "orchestration_v2_projection_"
ME = "mcp:alpha"
RUNS = "orchestration_v2_projection_runs"
MIN = 60
BATCH: dict[str, Any] = {"hook_event_name": "PostToolBatch", "tool_calls": []}


class Queue:
    """What T3 holds back for a thread."""

    def __init__(self, on: Machine) -> None:
        self.on, self.n = on, 1

    def put(
        self,
        text: str = "Look at this",
        to: str = "alpha",
        ago: float = MIN,
        run: dict[str, Any] | None = None,
        **more: Any,
    ) -> str:
        self.n += 1
        id_, at = f"run:{to}:{self.n}", stamp(time.time() - ago)
        said = {"userMessageId": f"m{self.n}", **(run or {})}
        self.on.sql(
            f"INSERT INTO {RUNS} VALUES(?, ?, ?, 'queued', ?, NULL, ?)",
            *(id_, f"mcp:{to}", self.n, at, json.dumps(said)),
        )
        about = {"text": text, "createdBy": "agent", "senderThreadId": "mcp:beta", "createdAt": at, "updatedAt": at}  # fmt: skip
        self.on.sql(
            "INSERT INTO orchestration_v2_projection_messages VALUES(?, ?, 'user', ?, ?)",
            *(f"m{self.n}", f"mcp:{to}", at, json.dumps({**about, **more})),
        )
        return id_

    def leaves(self, run: str) -> None:
        self.on.sql(f"UPDATE {RUNS} SET status = 'completed' WHERE run_id = ?", run)


@pytest.fixture
def queue(one: Machine, monkeypatch: pytest.MonkeyPatch, ends: None) -> Queue:
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    monkeypatch.setenv("T3CODE_THREAD_ID", ME)
    one.thread("alpha")
    one.thread("beta")
    one.here()
    return Queue(one)


def step(
    machine: Machine,
    event: str = "PostToolBatch",
    wait: float = 21,
    limit: float = 20,
    **more: Any,
) -> str:
    """What the thread reads at its next step, that long after the last one."""
    at = waiting.folder(machine.config.state) / f"{ME}.next"
    if wait and at.exists():
        when = at.stat().st_mtime - wait
        os.utime(at, (when, when))
    # On a busy machine half a second is over before the answer is there, and then it comes at the next step.
    with pytest.MonkeyPatch.context() as longer:
        longer.setattr(migration_view, "LIMIT_S", limit)
        return waiting.at_event(event, {**BATCH, **more}, machine.config.state)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child CPU counters")
def test_finished_commands_and_heavy_advice(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = one.config.state
    root = one.home / ".claude/sessions"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    pid = os.getpid()
    start = int(Path("/proc/self/stat").read_bytes().rpartition(b")")[2].split()[19])
    data = dict(pid=pid, procStart=start, sessionId="active")
    (root / f"{pid}.json").write_text(json.dumps(data))
    payload = dict(session_id="active", cwd=str(one.root))
    settings = {"light": True, "run": {str(one.root): "worker COMMAND"}}
    event = listener_cpu.at_event
    assert not event(state, payload, "UserPromptSubmit", settings)
    child = "import time\nwhile time.process_time() < .05: pass"
    subprocess.run([sys.executable, "-c", child], check=True, timeout=5)
    assert not event(state, payload, "PostToolBatch", settings)
    [row] = listener_cpu.top(state, time.time())
    assert row["name"] == "The work of alpha" and row["seconds"] > 0
    hz = os.sysconf("SC_CLK_TCK")
    with patch.object(listener_cpu, "_ticks", return_value=0) as read:
        assert not event(state, payload, "UserPromptSubmit", settings)
        read.return_value = 60 * hz
        assert not event(state, payload, "PostToolBatch", settings)
        read.return_value += 61 * hz
        with closing(sqlite3.connect(state / "listener/commands.sqlite3")) as db:
            db.execute("BEGIN IMMEDIATE")
            assert not event(state, payload, "PostToolBatch", settings)
        # An intervening prompt cannot erase the missed sample.
        assert not event(state, payload, "UserPromptSubmit", settings)

        def step(_: int) -> str:
            return event(state, payload, "PostToolBatch", settings)

        with ThreadPoolExecutor(2) as pool:
            [advice] = filter(None, pool.map(step, range(2)))
        assert "61.0 CPU" in advice and "worker COMMAND" in advice
        read.return_value += 70 * hz
        assert not step(0)
        now = time.time() + 3600
        assert not listener_cpu.top(state, now)
        read.return_value += 80 * hz
        assert listener_cpu.record(state, ME, (pid, start), True, True, now) == 80
        for n in range(6):
            for ticks in (0, (n + 1) * hz):
                read.return_value = ticks
                assert not listener_cpu.record(state, str(n), (n, 1), True, False, now)
        assert [r["seconds"] for r in listener_cpu.top(state, now)] == [80, 6, 5, 4, 3]
        assert not listener_cpu.record(state, ME, (pid, start + 1), True, True, now)


def test_queue_before_other_notices(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks: list[str] = []

    def other(*_: object) -> str:
        checks.append("looked")
        return "later"

    monkeypatch.setattr(waiting, "BESIDE", (other,))
    later: list[Callable[[], str]] = []
    with files.reuse_readers():
        assert not waiting.at_event("PostToolBatch", BATCH, one.config.state, later)
        assert not checks and later.pop()() == "later"
        assert not waiting.at_event("PostToolBatch", BATCH, one.config.state, later)
        assert not later
        queue.put("urgent")
        assert "urgent" in waiting.at_event(
            "UserPromptSubmit", BATCH, one.config.state, later
        )
        assert len(checks) == 1 and later.pop()() == "later"


def test_one_warm_writer_keeps_distinct_committed_counts(one: Machine) -> None:
    one.here()
    payload = {"session_id": "one", "cwd": str(one.root)}
    inbox.record_texts(payload, [("clock", 1)])
    with (
        files.reuse_readers(),
        patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connects,
    ):
        for session in ("one", "two", "one"):
            inbox.record_texts({**payload, "session_id": session}, [("clock", 2)])
        assert connects.call_count == 1
        with closing(sqlite3.connect(telemetry.db_path(one.config))) as other:
            rows = other.execute(
                "SELECT count(*),sum(count) FROM events WHERE kind='hook_text' GROUP BY thread_id"
            )
            assert sorted(rows) == [(1, 2), (3, 5)]


def test_a_warm_worker_sees_commits_and_replacements(
    one: Machine, queue: Queue
) -> None:
    with files.reuse_readers():
        with waiting._reader() as db:  # pyright: ignore[reportPrivateUsage]
            assert not waiting._queue(db, ME)[0]  # pyright: ignore[reportPrivateUsage]
        queue.put("First.")
        with waiting._reader() as again:  # pyright: ignore[reportPrivateUsage]
            assert again is db and waiting._queue(again, ME)[0]  # pyright: ignore[reportPrivateUsage]
        other = one.db.with_suffix(".new")
        with closing(sqlite3.connect(other)) as fresh:
            fresh.execute("CREATE TABLE unrelated(x)")
        other.replace(one.db)
        with pytest.raises(waiting.Closed), waiting._reader():  # pyright: ignore[reportPrivateUsage]
            pytest.fail("the old connection survived replacement")


def test_each_message_is_shown_in_full_once_and_then_only_counted(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert step(one) == ""
    first = queue.put("Stop the walk.\nIt has the wrong data.", ago=200 * MIN)
    second = queue.put("The number is 7", ago=3 * MIN, createdBy="user", senderThreadId=None)  # fmt: skip
    said = step(one)
    assert "Stop the walk.\nIt has the wrong data." in said and "The number is 7" in said  # fmt: skip
    assert said.index("Stop the walk") < said.index("The number is 7"), "oldest first"
    assert (
        'an agent, not your user: thread mcp:beta "The work of beta", 3 h ago' in said
    )
    assert "your user, typed in T3, 3 min ago" in said
    for run in (first, second):
        assert f'`t3_queue(action="promote_to_steer", queuedRunId="{run}", targetRunId="run:alpha")`' in said  # fmt: skip
    # What is dropped is gone from the thread. Nobody drops what the user has typed.
    assert f'If it is of no use any more: `t3_queue(action="cancel", queuedRunId="{first}")`' in said  # fmt: skip
    assert said.count("cancel") == 1 and "your user would no longer find it" in said
    assert "don't do it twice" in said and "has left the queue" in said
    assert step(one) == "", "only once"
    third = queue.put("One more")
    assert "One more" in (said := step(one)) and "Stop the walk" not in said
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 11 * MIN)
    said = step(one)
    assert said_once.plain(said).startswith("3 messages that you have read still wait in T3's queue, the oldest for 3 h: \"Stop the walk. It has the wrong data.\".")  # fmt: skip
    assert f'queuedRunId="{first}"' in said and "The number" not in said
    assert step(one) == ""
    for run in (first, second, third):
        queue.leaves(run)
    monkeypatch.setattr(time, "time", lambda: real() + 30 * MIN)
    assert step(one) == ""


def test_a_task_is_dropped_only_once_its_sender_has_been_told(
    one: Machine, queue: Queue
) -> None:
    task = {"delegatedTaskId": "t1"}
    run = queue.put("Is it live?", run=task)
    said = step(one)
    told, drop = (
        said.index('t3_thread_send(threadId="mcp:beta"'),
        said.index(f"harness radar drop {run}"),
    )
    assert said.index("do it now") < told < drop
    stay: tuple[dict[str, Any], ...] = ({"createdBy": "user"}, {"senderThreadId": None}, {"attachments": [{}]}, {"text": "[reading 0123abcd] Read it"})  # fmt: skip
    for more in stay:
        queue.put(run=task, **more)
        said = step(one)
        assert "Leave this one in the queue" in said and "radar drop" not in said


def test_no_order_and_no_result_is_lost_when_a_message_is_dropped(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3 can take neither of the two back: what has left the queue, and that it tells nobody how a task ends."""
    one.sql(f"CREATE TABLE IF NOT EXISTS {T3}subagents(subagent_id TEXT PRIMARY KEY, thread_id TEXT, child_thread_id TEXT, status TEXT, started_at TEXT, completed_at TEXT, payload_json TEXT)")  # fmt: skip
    one.sql(f"CREATE INDEX IF NOT EXISTS {RUNS}_delegated_task_idx ON {RUNS}(thread_id, json_extract(payload_json, '$.delegatedTaskId')) WHERE json_valid(payload_json) AND json_extract(payload_json, '$.delegatedTaskId') IS NOT NULL")  # fmt: skip
    given: list[str] = []
    # What happens right before T3 has an order, or has signed us in, and what happens instead of its answer.
    before: dict[str, Callable[[], object]] = {}
    instead: dict[str, Exception] = {}

    class T3Line:
        def ask(self, _what: str, about: dict[str, Any], _seconds: float) -> None:
            kind = str(about["type"]).rpartition(".")[2]
            if about["threadId"] == move_t3._NOBODY:  # pyright: ignore[reportPrivateUsage]
                raise move_t3.Refused(about["type"])
            before.get(kind, lambda: None)()
            given.append(kind)
            if kind == "cancel" and not isinstance(instead.get(kind), move_t3.Refused):
                one.sql(f"UPDATE {RUNS} SET status = 'cancelled' WHERE run_id = ?", about["runId"])  # fmt: skip
            if kind in instead:
                raise instead[kind]

    @contextmanager
    def signed_in() -> Generator[T3Line]:
        before.get("line", lambda: None)()
        yield T3Line()

    monkeypatch.setattr(move_t3, "_signed_in", signed_in)

    def task(id_: str, **more: Any) -> str:
        one.sql(f"INSERT OR IGNORE INTO {T3}subagents(subagent_id, thread_id, child_thread_id, status) VALUES(?, 'mcp:beta', ?, 'pending')", id_, ME)  # fmt: skip
        return queue.put(run={"delegatedTaskId": id_}, **more)

    def changes(run: str, text: str = "Something else") -> None:
        now = datetime.now(UTC).isoformat()
        one.sql(f"UPDATE {T3}messages SET payload_json = json_set(payload_json, '$.text', ?, '$.updatedAt', ?) WHERE message_id = 'm' || ?", text, now, run.rpartition(":")[2])  # fmt: skip

    def drop(run: str) -> tuple[bool, list[str]]:
        given.clear()
        done = waiting.drop(run)[0]
        before.clear()
        instead.clear()
        return done, [*given]

    # The word that can't be taken back comes last, and never if anything went wrong before it.
    assert drop(task("t1")) == (True, ["cancel", "dispose"])
    assert drop(queue.put()) == (True, ["cancel"])
    instead["cancel"] = move_t3.Lost()
    assert drop(task("t2")) == (True, ["cancel"])
    instead["cancel"] = move_t3.Refused("queued-run.cancel")
    assert drop(run := task("t3")) == (False, ["cancel"])
    queue.leaves(run)
    assert drop(run) == (False, [])
    before["line"] = lambda: queue.leaves(run)
    assert drop(run := task("t4")) == (False, [])
    # It has had a turn, or gets one just now, and its end is still to come.
    task("t5")
    assert drop(task("t5")) == (True, ["cancel"])
    before["cancel"] = lambda: task("t6")
    assert drop(task("t6")) == (True, ["cancel"])
    # What its sender changes meanwhile nobody has done: it stays, and is read once more.
    given.clear()
    run = task("t7")
    assert "Look at this" in step(one)
    changes(run, "Look at that")
    assert "changed since you read it:\nLook at that" in step(one)
    before["line"] = lambda: changes(run, "Look there")
    assert "Look there" in waiting.drop(run)[1] and not given
    before.clear()
    # Somebody else's hook has shown it, or T3 itself, and nobody here knows when: only one that was never changed can go.
    # The version from before has noted its own time then.
    for id_, theirs in (("t8", True), ("t9", False), ("before", True)):
        run = task(id_)
        changes(run, "Look here")
        with monkeypatch.context() as others:
            others.setattr(waiting, "_others", Mock(return_value=(True, {run} if theirs else set())))  # fmt: skip
            assert "Look here" not in step(one)
        if id_ == "before":
            with waiting._kept(one.config.state, ME) as kept:  # pyright: ignore[reportPrivateUsage]
                assert kept
                kept["shown"][run] = [time.time() + 1] * 2
        assert "Look here" in waiting.drop(run)[1] and not given
        assert "Look here" not in step(one)
    run = task("t10")
    before["cancel"] = lambda: changes(run, "The very last word")
    done, said = waiting.drop(run)
    assert (done, given) == (False, ["cancel"]) and "The very last word" in said
    before.clear()
    # Somebody else's, and in a shell of which nobody knows whose it is.
    assert drop(task("t11", createdBy="user")) == (False, [])
    assert drop(queue.put(to="beta")) == (False, [])
    monkeypatch.delenv("T3CODE_THREAD_ID")
    assert drop(task("t12")) == (False, [])


def test_nothing_is_said_twice_and_no_message_is_lost_by_that(tmp_path: Path) -> None:
    """How something stands is said once in a conversation. What somebody has said or done is never held back."""
    who, helper, at = ("claude", ""), ("claude", "helper"), tmp_path / "told.json"
    told = said_once.Told(at)

    def says(part: str, text: str, whose: said_once.Who = who, now: float = 1000) -> str:  # fmt: skip
        return "".join(
            said for _, said in told.says(whose, [(part, text)], now, False)[0]
        )

    place = '"X" (resting for 5 min) also changes a.py.\nWrite to it: `send(1)`'
    assert says("others", place) == place
    assert says("others", place.replace("5 min", "2 h")) == ""
    assert says("others", place.replace("a.py", "b.py")) == '"X" (resting for 5 min) also changes b.py.'  # fmt: skip
    assert says("others", place.replace("resting for 5 min", "finished")).startswith('"X" (fin')  # fmt: skip
    assert says("others", place, helper) == place
    # What clashed, then didn't and clashes again is said each time, because it is compared with the last word about it.
    for lines in ("They clash.", "They don't.", "They clash."):
        assert says("others", said_once.about("X a.py", lines)) == lines
        assert says("others", said_once.about("X a.py", lines)) == ""
    assert says("migrations", f"{said_once.EVERY}RED") == "RED" == says("migrations", f"{said_once.EVERY}RED")  # fmt: skip
    # None and some are not the same, each time that it turns.
    turns = [bool(says("migrations", f"{n} open, {n} red")) for n in (0, 1, 5, 0, 2)]
    assert turns == [True, True, False, True, True]
    # What fits no more is never a message or a red check, however long and early the rest is.
    long_ = [("where", "w" * 9000), ("others", "o" * 400), ("new", "Stop."), ("checks", "2 red " * 90)]  # fmt: skip
    first, held = told.says(("room", ""), long_, 1000, False, 9500)
    assert [part for part, _ in first] == ["new", "checks", "others"] and held == long_[
        :1
    ]
    # Two messages, verdicts or results can read the same, also from a part that nobody has thought of here.
    message = "From an agent, 3 min ago:\n\n\nGo on.\nGo on.\n-> Leave it"
    for part in ("waiting", "notices", "kept", "checks", "leftovers", "tickets", "new"):
        assert says(part, message) == message == says(part, message)
    around = f"{said_once.once(waiting.HEAD)}\n{message}"
    assert says("waiting", around) == f"{waiting.HEAD}\n{message}"
    assert says("waiting", around) == message
    names = {name for of in listener_work.PARTS.values() for its in of.values() for name, _ in its}  # fmt: skip
    assert names - said_once.STATES == {
        *("clock", "checks", "waiting", "notices", "kept", "leftovers", "tickets"),
        *("places", "turn ended", "released", "dear", "unheard", "known"),
        *("packet", "reader", "unread", "improve", "where", "starts"),
    }
    # It goes along to the next release. A conversation that knows nothing any more hears everything again.
    told.save()
    told = said_once.Told(at)
    told.load()
    assert says("others", place) == "" and says("clock", "now 10:00", now=2000)
    assert not says("clock", "now 10:04", now=2299) and says("clock", "now", now=2300)
    told.begins(who)
    assert says("others", place) == place
    for broken in ("{", '[["claude"]]', "[1]", "null"):
        at.write_text(broken)
        told.load()
        assert says("others", place) == place


def test_no_trial_takes_a_warning_and_none_runs_without_end(tmp_path: Path) -> None:
    """A program leaves our texts out by itself. Whatever it or another machine has decided, a text that keeps somebody's work, and
    what somebody has written, still comes. And if the machine that decides is off, everybody gets the text again."""
    now, file = 1_800_000_000.0, tmp_path / "listener/improve.json"
    file.parent.mkdir()
    none = ["gone", "", now, [0, 0], [0, 0], 0]
    grave = {name for name, one in texts.TEXTS.items() if one.never}
    assert {"messages", "same file", "written by a program", "start: a warning"} <= grave  # fmt: skip
    for name in texts.TEXTS:
        found = dict.fromkeys(texts.TEXTS, none)
        file.write_text(json.dumps({"at": now, "trial": {"name": name, "since": now}, "found": found}))  # fmt: skip
        said = improve.Said(tmp_path / "texts.json")
        said.follow(tmp_path)
        assert not {said.trial, *said.gone} & grave
        start = "Known here: 5 dated notes.\nDisk of one is full."
        assert said.lets(("a", ""), "a", [("begins", start), ("waiting", "Clean: my file")], now) == [("begins", "Disk of one is full."), ("waiting", "Clean: my file")]  # fmt: skip
    clean = [("checks", "Clean: `ruff`, for your files as they are now.")]
    file.write_text(json.dumps({"at": now, "trial": {"name": "checks: clean", "since": now}}))  # fmt: skip
    said = improve.Said(tmp_path / "texts.json")
    said.follow(tmp_path)
    without = [str(n) for n in range(40) if not said.lets((str(n), ""), str(n), clean, now)]  # fmt: skip
    assert 5 < len(without) < 35
    late = now + improve.LONGEST_S + 2 * improve.DAY_S
    assert all(said.lets((n, ""), n, clean, late) == clean for n in without)
    # What a trial has left out counts as not said. It isn't asked for at each step, and once the trial is over it comes.
    told, who = said_once.Told(tmp_path / "told.json"), ("a", "")
    line = [("migrations", "Migrations: 12 taken")]
    assert told.says(who, line, now, False)[0] == line
    told.left_out(who, line, [])
    assert told.says(who, line, now, False)[0] == []
    told.again()
    assert [told.says(who, line, now, False)[0] for _ in range(2)] == [line, []]
    few = [sure.Sums(3, 9, 27, 3, 3, 9)] * 3
    assert improve.judge("checks: clean", few, few, improve.LONGEST_S) == ("stays", improve.OPEN)  # fmt: skip


def test_a_start_that_has_grown_is_said_once_and_only_within_one_project(one: Machine) -> None:  # fmt: skip
    """Before this there was an alarm because on one day more of another project was done, and one because of long orders."""
    now, state = 1_800_000_000.0, one.config.state

    def write(name: str, ago: float, rows: list[dict[str, Any]]) -> None:
        at = datetime.fromtimestamp(now - ago * starts.DAY_S, UTC).isoformat()
        file = one.home / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(json.dumps({"timestamp": at, **row}) + "\n" for row in rows))  # fmt: skip
        os.utime(file, (now - 60, now - 60))

    def claude(number: int, ago: float, tokens: int, project: str = "shop", order: int = 260, by: str = "cli", thread: str = "") -> None:  # fmt: skip
        used = {
            "input_tokens": 2,
            "cache_read_input_tokens": tokens - 2 + round(order / 2.6),
        }
        about = {
            "cwd": f"/x/{project}",
            "version": f"2.{int(9 - ago)}",
            "entrypoint": by,
        }
        said = {"content": [{"type": "text", "text": "a" * order}]}
        if thread:
            native = {"nativeThreadRef": {"nativeId": f"{project}-{number}-{ago}"}}
            one.sql(f"INSERT INTO {T3}provider_threads VALUES(?, 'claudeAgent', '2026', ?)", thread, json.dumps(native))  # fmt: skip
        write(f".claude/projects/{project}/{project}-{number}-{ago}.jsonl", ago + number / 1000, [{"type": "user", "message": said}, {"type": "assistant", "message": {"usage": used}, **about}])  # fmt: skip

    def codex(number: int, tokens: int, older: bool = False) -> None:
        def message(role: str, text: str) -> dict[str, Any]:
            return {"payload": {"type": "message", "role": role, "content": [{"text": text}]}}  # fmt: skip

        meta = {"cli_version": "0.1", "originator": "codex-tui", "cwd": "/x/shop"}
        rows = [{"type": "session_meta", "payload": meta}, message("user", "# AGENTS.md instructions" + "a" * 900)]  # fmt: skip
        rows += [message("assistant", "long ago")] if older else []
        rows += [{"payload": {"type": "task_started"}}, message("user", "b" * 400), message("assistant", "now")]  # fmt: skip
        used = {"last_token_usage": {"input_tokens": tokens + 100}}
        rows += [{"payload": {"type": "token_count", "info": None}}, {"payload": {"type": "token_count", "info": used}}]  # fmt: skip
        name = f"rollout-2027-01-15T08-00-00-01a2b119-c117-7450-a995-{number:012}.jsonl"
        write(f".codex/sessions/2027/01/15/{name}", number / 1000, rows)

    # T3 is there and can't be asked now. Then nothing is written down, or its helpers would stand there as somebody at a terminal.
    claude(0, 5, 36_000)
    with pytest.raises(HarnessError):
        starts.look(one.config, now)
    assert not (state / "listener/starts.json").exists()
    one.sql(f"CREATE TABLE {T3}provider_threads(thread_id TEXT, driver TEXT, updated_at TEXT, payload_json TEXT)")  # fmt: skip
    one.sql(f"CREATE TABLE {T3}subagents(subagent_id TEXT, thread_id TEXT, origin TEXT, status TEXT, started_at TEXT)")  # fmt: skip
    one.sql(f"CREATE INDEX {T3}subagents_thread_idx ON {T3}subagents(thread_id, started_at, subagent_id)")  # fmt: skip
    one.sql(f"INSERT INTO {T3}subagents VALUES('s', 'mcp:lead', 'app_owned', 'completed', '2027-01-15')")  # fmt: skip
    for number in range(9):
        claude(number, 5, 36_000 + number)
        claude(number, 3, 47_000 + number)
        claude(number, 0.5, 44_000 + number)
        # Another project may be as large as it likes, an older conversation in front says nothing, and `claude -p` is nobody's.
        claude(number, 5, 20_000, "small")
        claude(number, 0.5, 60_000, "large", by="t3-code", thread=f"mcp:{number}")
        claude(number, 0.5, 70_000, "led", by="t3-code", thread="mcp:lead")
        claude(number, 0.5, 80_000, "nobody knows whose", by="t3-code")
        claude(number + 20, 0.5, 90_000, order=starts.LONG + 1)
        claude(number + 40, 0.5, 5_000, by="sdk-cli")
        codex(number, 22_000)
        codex(number + 20, 99_000, older=True)
    starts.look(one.config, now)
    starts.look(one.config, now + 60)
    own = json.loads(json.dumps(starts.own(state, now)))
    assert sorted(own["sizes"]) == [
        ["claude", "helper", "large", 9, 60_000, "2.8", 0, ""],
        ["claude", "lead", "led", 9, 70_000, "2.8", 0, ""],
        ["claude", "terminal", "shop", 9, 44_004, "2.8", 36_004, "2.4"],
        ["codex", "terminal", "shop", 9, 22_000, "0.1", 0, ""],
    ]
    text = starts.tell(state, [own, None], now)
    assert (
        "begins with 44,004 tokens, and it was 36,004, since 2.8 instead of 2.4" in text
    )
    # The same words as long as it is the same thing, or it would be news each hour.
    assert starts.tell(state, [{**own, "sizes": [["claude", "terminal", "shop", 9, 44_500, "2.8", 36_004, "2.4"]]}], now) == text  # fmt: skip
    assert starts.tell(state, [], now) == ""
    assert not any("for hours" in line for line in starts.shown([own], now + 3_600))
    assert any("for hours" in line for line in starts.shown([own], now + 5 * 3_600))
    kept = (state / "listener/starts.json").read_text()
    assert "aaa" not in kept and ".jsonl" not in kept


def test_the_store_is_asked_every_twenty_seconds_and_at_each_turn(
    one: Machine, queue: Queue
) -> None:
    assert step(one) == ""
    queue.put("Now")
    assert step(one, wait=0) == "" and step(one, wait=10) == ""
    # A turn begins: then at once.
    assert "Now" in step(one, "UserPromptSubmit", wait=0)
    queue.put("And now")
    assert step(one, "PreInvocation", wait=0, invocationNum=3) == ""
    assert "And now" in step(one, "PreInvocation", wait=0, invocationNum=0)


def test_a_codex_thread_of_t3_hears_what_waits_though_its_program_names_none(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3 has one program for all of them. Only its own store says which thread a session is."""
    monkeypatch.delenv("T3CODE_THREAD_ID")
    one.sql(
        "CREATE TABLE orchestration_v2_projection_provider_threads(thread_id TEXT, driver TEXT, updated_at TEXT, payload_json TEXT)"
    )
    queue.put("Please stop at step 3")

    def heard(event: str) -> str:
        said: list[dict[str, Any]] = []
        body = json.dumps({"session_id": "0199-one", "cwd": str(one.root)}).encode()
        head = {"event": event, "provider": "codex", "env": {"T3CODE_THREAD_ID": ""}}
        listener_work._does(head, body, said.append)  # pyright: ignore[reportPrivateUsage]
        return " ".join(str(row.get("said", "")) for row in said)

    # A Codex at a terminal, which T3 doesn't know.
    assert "step 3" not in heard("PostToolUse")
    one.sql(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES(?, 'codex', '2026', ?)",
        *(ME, json.dumps({"nativeThreadRef": {"nativeId": "0199-one"}})),
    )
    assert "step 3" in heard("PostToolUse")
    heard("SessionEnd")
    assert "T3CODE_THREAD_ID" not in os.environ


def test_a_thread_whose_steps_do_not_reach_us_is_noticed(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """26 Dec: for a night no thread on Codex heard anything while it worked, and nothing said so."""
    items = "orchestration_v2_projection_turn_items"
    one.sql(f"CREATE TABLE {items}(run_id TEXT, type TEXT, status TEXT, updated_at TEXT, ordinal INTEGER)")  # fmt: skip
    one.sql(f"CREATE INDEX {items}_run_ordinal_idx ON {items}(run_id, ordinal)")
    now, said = time.time(), list[str]()
    monkeypatch.setattr(migration_view, "away", list[str]().append)
    monkeypatch.setattr(who_hears, "matter", lambda *a, **_: said.append(a[3]) if a[1] == "listener-reach" else None)  # fmt: skip # pyright: ignore[reportUnknownArgumentType,reportUnknownLambdaType]

    def works(thread: str, provider: str, began: float, last: float) -> None:
        about = json.dumps({"providerInstanceId": provider, "startedAt": stamp(now - began * MIN)})  # fmt: skip
        one.sql(f"INSERT INTO {RUNS} VALUES(?, ?, 90, 'running', ?, NULL, ?)", thread, thread, stamp(now), about)  # fmt: skip
        one.sql(f"INSERT INTO {items} VALUES(?, 'command_execution', 'completed', ?, 1)", thread, stamp(now - last * MIN))  # fmt: skip
        # What it does now has not ended, so no hook has asked yet.
        one.sql(f"INSERT INTO {items} VALUES(?, 'command_execution', 'running', ?, 2)", thread, stamp(now))  # fmt: skip

    def hour() -> str:
        head: dict[str, Any] = {"event": "Hour", "provider": "", "env": {}}
        listener_work._does(head, b"{}", lambda _: None)  # pyright: ignore[reportPrivateUsage]
        return said[-1]

    # One has just begun, one waits for a long command, and one has been looked after.
    works("mcp:new", "codex", 5, 0)
    works("mcp:long", "codex", 90, 80)
    works("mcp:heard", "claudeAgent", 90, 0)
    waiting.folder(one.config.state).mkdir(parents=True, exist_ok=True)
    (waiting.folder(one.config.state) / "mcp:heard.next").touch()
    at = waiting.folder(one.config.state) / "mcp:long.next"
    at.touch()
    os.utime(at, (now - 80 * MIN, now - 80 * MIN))
    assert hour() == ""
    works("mcp:deaf", "codex", 90, 0)
    assert "threads on codex have worked" in hour()


@pytest.mark.parametrize(("many", "said_"), [(1, "an attachment"), (3, "3 attachments")])  # fmt: skip
def test_an_attachment_is_never_dropped(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch, many: int, said_: str
) -> None:
    run = queue.put("", attachments=[{"type": "image"}] * many)
    said = step(one)
    assert "(without a text)" in said and f"Don't drop it: it has {said_}, and only T3 can give you" in said  # fmt: skip
    assert "cancel" not in said and f'"promote_to_steer", queuedRunId="{run}"' in said
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 11 * MIN)
    assert "still waits in T3's queue, the oldest for 12 min. Take it" in step(one)


def test_a_helper_sees_nothing_and_uses_up_nothing(one: Machine, queue: Queue) -> None:
    queue.put("For the thread")
    assert step(one, agent_id="h1") == ""
    assert not step(one, "PreInvocation", rootConversationId="a", conversationId="b")
    assert "For the thread" in step(one)


def test_two_hooks_at_the_same_moment_show_it_once(one: Machine, queue: Queue) -> None:
    queue.put("Only once")
    said: list[str] = []
    ready = threading.Barrier(8)

    def goes() -> None:
        ready.wait()
        look = waiting._look  # pyright: ignore[reportPrivateUsage]
        said.append(look(one.config.state, ME, 9000, time.time(), True, True, []))

    many = [threading.Thread(target=goes) for _ in range(8)]
    [t.start() for t in many]
    [t.join() for t in many]
    assert sum("Only once" in one_ for one_ in said) == 1


@pytest.mark.parametrize("wrong", ["gone", "columns"])
def test_whatever_is_wrong_with_t3_the_step_goes_on(
    one: Machine, queue: Queue, wrong: str, capsys: pytest.CaptureFixture[str]
) -> None:
    queue.put("Hidden")
    held: sqlite3.Connection | None = None
    if wrong == "gone":
        one.db.unlink()
    elif wrong == "columns":
        one.sql(f"ALTER TABLE {RUNS} RENAME COLUMN requested_at TO asked_at")
    elif wrong == "index":
        one.sql(f"DROP INDEX {RUNS}_thread_status_idx")
    elif wrong == "payload":
        one.sql(f"UPDATE {RUNS} SET payload_json = '{{' WHERE status = 'queued'")
    else:
        held = sqlite3.connect(one.db, isolation_level=None)
        held.execute("BEGIN EXCLUSIVE")
    began = time.monotonic()
    said = step(one)
    assert time.monotonic() - began < 1.5 and "Hidden" not in said
    if held:
        held.close()
    if wrong == "payload":
        # That there is one is known all the same.
        assert "(without a text)" in said and "nobody can read here what it is" in said
        assert "cancel" not in said
        return
    assert said == "" and not capsys.readouterr().err, "that is the radar's part"
    if wrong == "index":
        one.look()
        [here] = one.seen("alpha")["machines"]
        assert here["unread"] == ["could not read which messages wait in T3's queue"]


@pytest.mark.parametrize("kind", ["step", "codex"])
def test_without_a_t3_store_no_hook_says_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A thread is named, and there is no T3 on this machine, or not yet."""
    state = tmp_path / ".local/state/agent-harness"
    answer = json.dumps({"threadId": "mcp:beta", "runId": "r", "delivery": "queued"})
    said: dict[str, Any] = {"cwd": str(tmp_path), "prompt": "go on"}
    feature: review_hooks.Feature = "waiting"
    event, codex_, acp = "PostToolBatch", False, False
    if kind == "codex":
        event, codex_ = waiting.STEP, True
    elif kind == "turn":
        feature, event = "scale", "UserPromptSubmit"
    elif kind == "model":
        feature, event, acp = "scale", "PreInvocation", True
        said |= {"conversationId": "c", "invocationNum": 3}
    elif kind == "sent":
        event = "PostToolUse"
        said |= {"tool_name": "t3_thread_send", "tool_input": {}, "tool_response": answer}  # fmt: skip
    elif kind == "acp":
        event, acp = "PostToolUse", True
        said |= {"toolCall": {"name": "t3_thread_send", "args": {}}, "result": answer}
    made = review_hooks.entry(feature, event, state / feature, codex_, acp).entry
    command = made.get("hooks", [made])[0]["command"]
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "T3CODE_THREAD_ID": ME}
    looked: list[float] = []
    for _ in range(3):
        ran = subprocess.run(
            ["sh", "-c", command],
            input=json.dumps({"hook_event_name": event, **said}).encode(),
            env=env,
            capture_output=True,
            timeout=20,
        )
        assert not ran.returncode and not ran.stderr, ran.stderr
        assert ran.stdout.strip() == (b"{}" if acp else b"")
        at = waiting.folder(state) / f"{ME}.next"
        looked += [at.stat().st_mtime] if at.exists() else []
    if kind in ("step", "codex", "model"):
        assert len(looked) == 3 and len({*looked}) == 1, "tried once, not at each step"


@pytest.mark.parametrize("wrong", ["file"])
def test_settings_that_are_wrong_hide_no_message(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch, wrong: str
) -> None:
    text = '[waiting]\nothers = ["~nobody-here/folder"]\n'
    one.config.host_toml.parent.mkdir(parents=True, exist_ok=True)
    one.config.host_toml.write_text("[waiting\n" if wrong == "file" else text)
    if wrong == "folder":
        monkeypatch.setenv("XDG_CONFIG_HOME", "not/absolute")
    queue.put("Still here")
    said = step(one)
    if wrong == "place":
        assert said == "", "another hook can be about to begin"
        said = step(one)
    assert "Still here" in said


# ---- Whoever has sent one -----------------------------------------------------------------------------------------------


# ---- What is kept -------------------------------------------------------------------------------------------------------


# ---- For all machines ---------------------------------------------------------------------------------------------------


def test_the_radar_and_the_brief_name_each_thread_on_all_machines(
    one: Machine, queue: Queue, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    two.thread("gamma")
    there = Queue(two)
    for n in range(3):
        there.put("SECRET of a client", to="gamma", ago=(200 - n) * MIN)
    queue.put("SECRET too", to="beta", ago=40 * MIN, run={"queueHeld": True})
    queue.put("SECRET too", to="alpha", ago=5 * MIN)
    one.look()
    two.look()
    one.meets(two)
    one.look(time.time() + 90)
    one.here()

    def brief(ws: Path) -> str:
        return radar.build_brief(one.config, ws, self_thread="mcp:lead", advisory=False)[0]  # fmt: skip

    seen = "\n".join(neighbours.render(one.seen("alpha"), time.time()))
    for text in (seen, brief(one.root)):
        assert '3 unread messages wait for "The work of gamma" on two, the oldest for 3 h.' in text  # fmt: skip
        assert f'`t3_queue(action="list", environmentId="{two.id}", threadId="mcp:gamma")`' in text  # fmt: skip
        assert '1 unread message waits for "The work of beta"' in text
        assert "It was stopped, so nobody reads them" in text
        assert "The work of alpha" not in text, "not for long yet"
    assert "longer than 15 min: 2 threads" in seen
    # In a worktree nobody can do something about all of them.
    assert "Waiting: " not in brief(one.home / ".t3/worktrees/project/alpha")
    for machine in (one, two):
        with neighbours.opened(machine.config.state) as db:
            assert db
            for id_ in (one.id, two.id):
                assert "SECRET" not in json.dumps(neighbours_list.own(db, id_))
            assert "SECRET" not in "".join(str(row) for row in db.iterdump())


def test_a_thousand_cost_no_more_questions(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    real = t3_runs.table_reader

    def counted(*args: Any, **more: Any) -> Any:
        @contextmanager
        def reads() -> Any:
            with real(*args, **more) as db:
                db.set_trace_callback(asked.append)
                yield db

        return reads()

    monkeypatch.setattr(t3_runs, "table_reader", counted)
    counts: list[tuple[int, int]] = []
    for many in (2, 1000):
        queue.put("x" * 50)
        with closing(sqlite3.connect(one.db)) as db:
            # A thousand at once, each with a message of its own.
            db.execute(
                f"""INSERT INTO {RUNS} SELECT 'many' || value, ?, 1000 + value, 'queued', ?, NULL,
                    json_object('userMessageId', 'many' || value) FROM json_each(?)""",
                (
                    ME,
                    stamp(time.time() - MIN),
                    json.dumps([*range(many * 2, many * 3)]),
                ),
            )
            db.execute(
                """INSERT INTO orchestration_v2_projection_messages SELECT 'many' || value, ?, 'user', ?, ?
                   FROM json_each(?)""",
                (
                    ME,
                    stamp(0),
                    json.dumps({"text": "x" * 2000}),
                    json.dumps([*range(many * 2, many * 3)]),
                ),
            )
            db.commit()
        asked.clear()
        began = time.monotonic()
        assert step(one) and time.monotonic() - began < 0.4
        first = len(asked)
        asked.clear()
        waiting.everywhere(one.config.state)
        counts.append((first, len(asked)))
    assert counts[0] == counts[1]


# ---- The hooks as they are registered -----------------------------------------------------------------------------------


def registered(machine: Machine, event: str, acp: bool = False) -> str:
    root = machine.config.state / "waiting"
    entry = review_hooks.entry("waiting", event, root, False, acp).entry
    return entry["hooks"][0]["command"]


@pytest.mark.parametrize("shell", ["sh"])
def test_the_line_of_shell_ends_before_python_starts(
    one: Machine, queue: Queue, shell: str, tmp_path: Path
) -> None:
    if subprocess.run(["which", shell], capture_output=True).returncode:
        pytest.skip(f"no {shell} here")
    real = registered(one, "PostToolBatch")
    head, _, rest = real.partition("\nexec ")
    marks = tmp_path / "ran"
    counted = f"{head}\necho >> {shlex.quote(str(marks))}\nexec {rest}"
    env = {**os.environ, "HOME": str(one.home), "T3CODE_THREAD_ID": ME}

    def runs(**more: str) -> str:
        now = {name: said for name, said in (env | more).items() if said}
        ran = subprocess.run(
            [shell, "-c", counted],
            input=json.dumps(BATCH).encode(),
            env=now,
            capture_output=True,
            timeout=20,
        )
        assert not ran.returncode and not ran.stderr, ran.stderr
        return ran.stdout.decode()

    def times() -> int:
        return len(marks.read_text().splitlines()) if marks.exists() else 0

    assert runs(T3CODE_THREAD_ID="") == "" and not times(), "no thread of T3"
    queue.put("Read this")
    said = json.loads(runs())["hookSpecificOutput"]
    assert said["hookEventName"] == "PostToolBatch"
    assert "Read this" in said["additionalContext"] and times() == 1
    for _ in range(3):
        assert runs() == ""
    assert times() == 1, "no Python for twenty seconds"
    # Somebody has forbidden the shell to write over files. Once the time is over it is open all the same.
    counted = f"set -Cu\n{counted}"
    assert runs() == "" and times() == 1 and runs(T3CODE_THREAD_ID="") == ""
    at = waiting.folder(one.config.state) / f"{ME}.next"
    os.utime(at, (time.time() - 1, time.time() - 1))
    assert runs() == "" and times() == 2
    # Nobody can write there. Then nobody knows how late it is, and Python looks.
    at.with_suffix(".now").unlink()
    os.utime(at, (time.time() + 15, time.time() + 15))
    at.parent.chmod(0o500)
    try:
        assert runs() == "" and times() == 3
    finally:
        at.parent.chmod(0o700)


def test_a_slow_part_beside_them_never_costs_the_messages(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All that is said between two steps has half a second together, and a machine can have much to do."""
    asked: list[str] = []

    def slow(*_: Any) -> str:
        asked.append("slow")
        time.sleep(0.6)
        return "never read"

    def other(*_: Any) -> str:
        asked.append("other")
        return "The other one"

    queue.put("Stop the walk")
    monkeypatch.setattr(waiting, "BESIDE", (other, slow, other))
    said = step(one, limit=migration_view.LIMIT_S)
    assert "Stop the walk" in said and said.endswith("The other one")
    assert asked == ["other", "slow"]
    # What was read counts as read, and is not brought again in full.
    monkeypatch.setattr(waiting, "BESIDE", ())
    assert "Stop the walk" not in step(one, limit=migration_view.LIMIT_S)
    # Nobody begins with one of them when half of the time is over.
    queue.put("It has the wrong data")
    reads = waiting._queue  # pyright: ignore[reportPrivateUsage]

    def slowly(*given: Any) -> Any:
        time.sleep(0.3)
        return reads(*given)

    monkeypatch.setattr(waiting, "_queue", slowly)
    monkeypatch.setattr(waiting, "BESIDE", (other,))
    asked.clear()
    assert (
        "It has the wrong data" in step(one, limit=migration_view.LIMIT_S) and not asked
    )


def test_what_every_step_loads_is_small() -> None:
    """A shown text needs the rule for passwords, and that takes a fifth of the time that all of them have. A message that
    a person has just typed also needs the vault."""
    ask = (
        "import sys; from harness_core import waiting, desk, words; print(*sys.modules)"
    )
    ran = subprocess.run([sys.executable, "-c", ask], capture_output=True, check=True, timeout=20)  # fmt: skip
    loaded = ran.stdout.decode().split()
    assert "harness_core.words" in loaded
    heavy = {"credential_text", "leak", "vault", "vault_take"}
    assert not {f"harness_core.{one}" for one in heavy} & {*loaded}
