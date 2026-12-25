"""Messages that wait in T3's queue. The threads, their messages and the machines are invented."""

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one

import harness_cli
from harness_cli import review_hooks
from harness_core import (
    files,
    migration_view,
    neighbours,
    neighbours_list,
    radar,
    t3_runs,
    waiting,
)
from harness_core.errors import HarnessError
from harness_core.guard import codex, settings

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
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
        about = {"text": text, "createdBy": "agent", "senderThreadId": "mcp:beta"}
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
    machine: Machine, event: str = "PostToolBatch", wait: float = 21, **more: Any
) -> str:
    """What the thread reads at its next step, that long after the last one."""
    at = waiting.folder(machine.config.state) / f"{ME}.next"
    if wait and at.exists():
        when = at.stat().st_mtime - wait
        os.utime(at, (when, when))
    return waiting.at_event(event, {**BATCH, **more}, machine.config.state)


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
    assert said.startswith("3 messages that you have read still wait in T3's queue, the oldest for 3 h: \"Stop the walk. It has the wrong data.\".")  # fmt: skip
    assert f'queuedRunId="{first}"' in said and "The number" not in said
    assert step(one) == ""
    for run in (first, second, third):
        queue.leaves(run)
    monkeypatch.setattr(time, "time", lambda: real() + 30 * MIN)
    assert step(one) == ""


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


def test_what_does_not_fit_comes_at_the_next_step(one: Machine, queue: Queue) -> None:
    for n in range(30):
        queue.put(f"{'/compact ' if n in (3, 9) else ''}<{n}>" + "x" * 1500)
    long = queue.put("<30>" + "y" * 20_000)
    seen: list[str] = []
    said = ""
    for _ in range(12):
        # Without a wait: the rest is not held back for another 20 seconds.
        said = step(one, wait=0.01)
        assert len(said) <= waiting.ROOM["claude"], "with all that stands around them"
        seen += [n for n in map(str, range(31)) if f"<{n}>" in said]
        if len(seen) == 31:
            break
        # Those that begin like a command count like all others.
        assert f"{31 - len(seen)} more come" in said and "at your next step" in said
    assert seen == [*map(str, range(31))], "each once, and in turn"
    assert f'the rest: `t3_queue(action="read", queuedRunId="{long}")`' in said


def test_what_only_t3_can_deliver_is_left_there(one: Machine, queue: Queue) -> None:
    """To drop one of these would lose it, or whoever sent it would wait in vain."""
    later = queue.put("Later", run={"explicitQueue": True})
    alone = {
        queue.put("A child is done", delegatedCompletion={"x": 1}): "the result of",
        queue.put("Anew", run={"freshContext": True}): "a fresh session",
        queue.put(
            "As data", run={"outputSchema": {"type": "object"}}
        ): "waits for a result as data",  # fmt: skip
        queue.put("A task", run={"delegatedTaskId": "n1"}): "a task of its own",
    }
    queue.put("Goes in by itself", run={"steerWhenReadyRunId": "run:alpha"})
    queue.put("From afar", senderThreadId=None, linkedSender={"environmentId": "e", "threadId": "mcp:far"})  # fmt: skip
    said = step(one)
    assert "sent for a later turn on purpose:\nLater" in said and later in said
    for text, (run, why) in zip(("A child", "Anew", "As data", "A task"), alone.items(), strict=True):  # fmt: skip
        block = said[said.index(text) :].split("\n\n")[0]
        assert f'"{run}"' not in said and "Leave this one in the queue" in block
        assert why in block
    assert "Goes in by itself" not in said
    assert "an agent, not your user: thread mcp:far on e" in said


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


def test_a_message_that_begins_with_a_path_is_no_command(
    one: Machine, queue: Queue
) -> None:
    queue.put("/srv/app/x.py is wrong")
    assert "If this is a command" not in (said := step(one))
    assert "/srv/app/x.py is wrong" in said
    queue.put("\n\t /compact now")
    said = step(one)
    assert "/compact now" in said and "If this is a command, leave it" in said
    queue.put("/goal x", attachments=[{}])
    # In another form nobody knows how many there are, but there is something.
    odd = queue.put("Odd", attachments="x")
    said = step(one)
    assert "If this is a command" not in said, "T3 takes it for none"
    assert f'"cancel", queuedRunId="{odd}"' not in said and "Odd" in said


def test_what_nobody_could_read_is_shown_again(
    one: Machine, queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook is ended for taking too long, wherever it is just then."""
    queue.put("Don't lose this", ago=200 * MIN)
    assert waiting.tell(one.config.state, ME, "What became of yours")
    with monkeypatch.context() as patch:
        patch.setattr(neighbours, "wants", raising(migration_view.Late()))
        assert step(one) == ""
    said = step(one)
    assert "Don't lose this" in said and "What became of yours" in said


def raising(exc: BaseException) -> Callable[..., Any]:
    def fails(*_: object, **__: object) -> Any:
        raise exc

    return fails


def test_whatever_is_no_matter_of_t3_is_not_hidden(
    one: Machine,
    queue: Queue,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Our own folder cannot be used, and the radar would not know it."""
    queue.put("Old", ago=200 * MIN)
    with monkeypatch.context() as patch:
        # To tell the other machines is no reason to say nothing here.
        patch.setattr(neighbours, "wants", raising(HarnessError("file_unsafe")))
        assert "Old" in step(one)
        assert step(one) == "", "and once"
    queue.put("New")
    monkeypatch.setattr(files, "atomic_write", raising(HarnessError("file_no_space")))
    assert step(one) == ""
    assert "Waiting messages not shown (HarnessError)" in capsys.readouterr().err


def test_what_became_of_a_message_does_not_wait_for_t3(
    one: Machine, queue: Queue
) -> None:
    assert waiting.tell(one.config.state, ME, "What became of yours")
    one.db.rename(one.db.with_suffix(".away"))
    assert step(one, "PreInvocation", wait=0.01) == "What became of yours"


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


@pytest.mark.parametrize("wrong", ["gone", "columns", "index", "payload", "locked"])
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


@pytest.mark.parametrize("kind", ["step", "codex", "turn", "model", "sent", "acp"])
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


@pytest.mark.parametrize("wrong", ["file", "folder", "place"])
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


def test_a_hook_that_does_the_same_is_never_repeated(
    one: Machine, queue: Queue
) -> None:
    """Another one on this machine shows the queue as well, and leaves when it has looked and what it has shown."""
    theirs = one.home / ".local/state/another"
    theirs.mkdir(parents=True)
    one.config.host_toml.parent.mkdir(parents=True, exist_ok=True)
    one.config.host_toml.write_text('[waiting]\nothers = ["~/.local/state/another"]\n')
    file = theirs / "mcp_alpha.json"
    run = queue.put("Once", ago=30 * MIN)
    assert step(one) == "", "it can be about to begin"
    file.write_text(json.dumps({"last_read": time.time(), "shown": {run: 1.0}}))
    for _ in range(3):
        file.write_text(json.dumps({"last_read": time.time(), "shown": {run: 1.0}}))
        assert step(one) == ""
    # It has stopped. What it has shown is not shown again, and what comes now is.
    file.write_text(json.dumps({"last_read": time.time() - 500, "shown": {run: 1.0}}))
    queue.put("New")
    said = step(one)
    assert "New" in said and "Once" not in said
    # That it has shown nothing yet is no reason to take its place.
    several: list[Any] = [None, [], 7]
    for nothing in several:
        file.write_text(json.dumps({"last_read": time.time(), "shown": nothing}))
        assert step(one) == ""
    # It has stopped again, and in this form nobody can know what it has shown.
    file.write_text(json.dumps({"last_read": time.time() - 500, "shown": None}))
    queue.put("Not hidden")
    assert "Not hidden" in step(one)
    # A thread for which it was never there.
    file.unlink()
    queue.put("Newer")
    assert "Newer" in step(one)


# ---- Whoever has sent one -----------------------------------------------------------------------------------------------


def looks(machine: Machine, thread: str) -> None:
    waiting.folder(machine.config.state).mkdir(parents=True, exist_ok=True)
    waiting._next(machine.config.state, thread, time.time(), True)  # pyright: ignore[reportPrivateUsage]


def sends(
    machine: Machine,
    run: str,
    to: str = "beta",
    form: str = "text",
    more: dict[str, Any] | None = None,
    **args: Any,
) -> str:
    """The answer in every form that a provider hands on, and through T3's own tool for tools that are not loaded."""
    answer = {"threadId": f"mcp:{to}", "runId": run, "status": "queued", "delivery": "queued"}  # fmt: skip
    text = json.dumps({**answer, **(more or {})})
    said: dict[str, Any] = {
        "text": {"tool_response": text},
        "list": {"tool_response": [{"type": "text", "text": text}]},
        "content": {"tool_response": {"content": [{"type": "text", "text": text}]}},
        "acp": {"result": text},
        "deferred": {"tool_response": text},
        "acp deferred": {"result": text},
    }[form]
    name, asked = "mcp__t3-code__t3_thread_send", {"threadId": f"mcp:{to}", "message": "x", **args}  # fmt: skip
    if "deferred" in form:
        asked = {"name": "t3_thread_send", "arguments": asked}
        name = "mcp_t3-code_tool_call"
    call = {"toolCall": {"name": name, "args": asked}} if "acp" in form else {"tool_name": name, "tool_input": asked}  # fmt: skip
    return waiting._sent({**said, **call}, machine.config.state, ME, time.time())  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "form", ["text", "list", "content", "acp", "deferred", "acp deferred"]
)
def test_the_sender_hears_why_and_what_to_do(
    one: Machine, queue: Queue, form: str
) -> None:
    queue.put("Old", to="beta", ago=200 * MIN, senderThreadId="mcp:x")
    mine = queue.put("Mine", to="beta", ago=0)
    said = sends(one, mine, form=form)
    assert said.startswith('T3 has queued your message to "The work of beta": an older message waits there, the oldest for 3 h.')  # fmt: skip
    call = f'`t3_queue(action="promote_to_steer", threadId="mcp:beta", queuedRunId="{mine}", targetRunId="run:beta")`'
    assert waiting.MAY in said and call in said and waiting.SEES not in said
    assert "Only if it cannot wait" in said and "fails if the recipient has taken it" in said  # fmt: skip
    # The recipient has a hook that looks at every step.
    looks(one, "mcp:beta")
    assert f"{waiting.SEES} {call}." in sends(one, mine, form=form)


def test_each_reason_has_its_own_words(one: Machine, queue: Queue) -> None:
    mine = queue.put("Mine", to="beta", ago=0)
    assert "T3 does not say why" in sends(one, mine)
    assert 'with `mode="queue"`' in sends(one, mine, mode="queue")
    queue.put("Before", to="beta", ago=MIN, senderThreadId=ME)
    assert "an earlier one of yours still waits there" in sends(one, mine)
    queue.put("Held", to="beta", ago=9 * MIN, run={"queueHeld": True})
    assert "that thread was stopped" in sends(one, mine)
    one.runs("beta", "completed")
    assert sends(one, mine).endswith("No turn runs there, so nobody reads it now.")
    queue.leaves(mine)
    assert sends(one, mine) == "", "it has gone in meanwhile"
    answer = json.dumps({"threadId": "mcp:beta", "runId": "r", "delivery": "steered"})
    # Also if it goes to another machine, where nobody can look.
    for args in ({}, {"environmentId": "elsewhere"}):
        said = {
            "tool_name": "mcp__t3-code__t3_thread_send",
            **{"tool_response": answer, "tool_input": args},
        }
        assert not waiting._sent(said, one.config.state, ME, 0)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("far", [False, True])
@pytest.mark.parametrize(
    ("args", "answer", "run", "why"),
    [
        ({"freshContext": True}, {}, {"freshContext": True}, "a fresh session"),
        ({"outputSchema": {}}, {}, {"outputSchema": {}}, "waits for a result as data"),
        ({}, {"taskId": "n1"}, {"delegatedTaskId": "n1"}, "a task of its own"),
    ],
)
def test_what_gets_a_turn_of_its_own_is_not_to_be_pulled_into_another(
    one: Machine, queue: Queue, far: bool, args: Any, answer: Any, run: Any, why: str
) -> None:
    mine = queue.put("Mine", to="beta", ago=0, run=run)
    where = {"environmentId": "elsewhere"} if far else {}
    said = sends(one, mine, more=answer, **args, **where)
    assert why in said and waiting.OWN in said and "promote" not in said
    if not far:
        # T3 knows it also where the answer does not say it.
        assert waiting.OWN in sends(one, mine)


def test_a_thread_on_another_machine_is_named_with_the_way_to_it(
    one: Machine, queue: Queue, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    two.thread("gamma")
    looks(two, "mcp:gamma")
    said = sends(one, "run:9", to="gamma", environmentId=two.id, form="acp deferred")
    assert waiting.MAY in said, "nobody has told us yet"
    assert "does not say why" in said
    assert 'with `mode="queue"`' in sends(one, "run:9", to="gamma", environmentId=two.id, mode="queue")  # fmt: skip
    one.look()
    two.look()
    one.meets(two)
    said = sends(one, "run:9", to="gamma", environmentId=two.id)
    assert waiting.SEES in said and f'environmentId="{two.id}"' in said
    assert f'`t3_thread_read(environmentId="{two.id}", threadId="mcp:gamma", limit=1)`' in said  # fmt: skip


def test_nothing_else_that_goes_through_that_tool_is_taken_for_a_message(
    one: Machine, queue: Queue
) -> None:
    mine = queue.put("Mine", to="beta", ago=0)
    answer = json.dumps({"threadId": "mcp:beta", "runId": mine, "delivery": "queued"})
    for name in ("t3_thread_launch", "", None, 7):
        call = {"name": name, "arguments": {"threadId": "mcp:beta"}}
        said = {"tool_name": "mcp__other__tool_call", "tool_input": call, "tool_response": answer}  # fmt: skip
        assert not waiting._sent(said, one.config.state, ME, 0)  # pyright: ignore[reportPrivateUsage]


# ---- What is kept -------------------------------------------------------------------------------------------------------


def test_only_threads_that_nobody_has_seen_for_a_month_are_forgotten(
    one: Machine, queue: Queue
) -> None:
    """The file that is locked is written only once, and is in use for as long as the thread is."""
    step(one)
    looks(one, "mcp:long-gone")
    folder, now = waiting.folder(one.config.state), time.time()
    old = now - 40 * 86_400
    for name in (f"{ME}.lock", "mcp:long-gone.next"):
        os.utime(folder / name, (old, old))
    # Some go while they are being looked at, and all others count, in whatever order they come.
    for n in range(20):
        looks(one, f"mcp:{n}")
        (folder / f"mcp:gone-{n}.next").symlink_to("nowhere")
    reads = waiting.everywhere(one.config.state)["reads"]
    assert {"mcp:long-gone", *(f"mcp:{n}" for n in range(20))} <= {*reads}
    waiting._tidy(one.config.state, now)  # pyright: ignore[reportPrivateUsage]
    left = {at.name for at in folder.iterdir()}
    assert {f"{ME}.lock", f"{ME}.next"} <= left and "mcp:long-gone.next" not in left


def test_a_clock_that_was_set_back_closes_nobody_out(
    one: Machine, queue: Queue
) -> None:
    looks(one, ME)
    at = waiting.folder(one.config.state) / f"{ME}.next"
    for ahead, there in ((15, 15), (3600, 0)):
        when = time.time() + ahead
        os.utime(at, (when, when))
        waiting.everywhere(one.config.state)
        assert abs(at.stat().st_mtime - time.time() - there) < 2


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
        assert '3 messages wait for "The work of gamma" on two, the oldest for 3 h.' in text  # fmt: skip
        assert f'`t3_queue(action="list", environmentId="{two.id}", threadId="mcp:gamma")`' in text  # fmt: skip
        assert '1 message waits for "The work of beta"' in text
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


@pytest.mark.parametrize("shell", ["sh", "bash", "dash", "zsh"])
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


def test_the_hooks_come_and_go_with_the_radar(
    one: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        review_hooks,
        "installed_runtime",
        lambda *_: (sys.executable, str(Path(waiting.__file__).parents[1])),  # type: ignore[misc]
    )
    one.here()
    (one.home / ".claude").mkdir()
    settings = one.home / ".claude/settings.json"

    def groups() -> dict[str, list[str]]:
        said: dict[str, Any] = json.loads(settings.read_text()).get("hooks", {}) if settings.exists() else {}  # fmt: skip
        return {
            event: [
                g.get("matcher", "") for g in all_ if "harness-waiting" in json.dumps(g)
            ]  # fmt: skip
            for event, all_ in said.items()
        }

    command = ["radar", "hooks", "add", "--agent", "claude"]
    assert not harness_cli.main(command)
    assert groups()["PostToolBatch"] == [""]
    sent = "^.*(t3_thread_send|t3_thread_send_attachments|request_secret|tool_call)$"
    assert groups()["PostToolUse"] == [sent]
    # An older harness had only the radar. Its repair brings these.
    before = json.loads(settings.read_text())
    for event in ("PostToolBatch", "PostToolUse"):
        before["hooks"][event] = [g for g in before["hooks"][event] if "harness-waiting" not in json.dumps(g)]  # fmt: skip
    settings.write_text(json.dumps(before))
    shutil.rmtree(one.config.state / "waiting")
    checks, changes = review_hooks.inspect_runtime_hooks(one.config, repair=True)
    assert any("waiting" in change for change in changes), (checks, changes)
    assert groups()["PostToolBatch"] == [""] and groups()["PostToolUse"] == [sent]
    assert not harness_cli.main(["radar", "hooks", "remove", "--agent", "claude"])
    assert not any(groups().values())
    capsys.readouterr()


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
    said = step(one)
    assert "Stop the walk" in said and said.endswith("The other one")
    assert asked == ["other", "slow"]
    # What was read counts as read, and is not brought again in full.
    monkeypatch.setattr(waiting, "BESIDE", ())
    assert "Stop the walk" not in step(one)
    # Nobody begins with one of them when half of the time is over.
    queue.put("It has the wrong data")
    reads = waiting._queue  # pyright: ignore[reportPrivateUsage]

    def slowly(*given: Any) -> Any:
        time.sleep(0.3)
        return reads(*given)

    monkeypatch.setattr(waiting, "_queue", slowly)
    monkeypatch.setattr(waiting, "BESIDE", (other,))
    asked.clear()
    assert "It has the wrong data" in step(one) and not asked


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


def test_codex_reads_it_by_the_entries_that_are_trusted_already(
    one: Machine, queue: Queue
) -> None:
    """At the beginning of a turn and after an edit. Their commands stay letter by letter what they were."""
    env = {**os.environ, "HOME": str(one.home), "T3CODE_THREAD_ID": ME}

    def runs(event: str, **more: str) -> str:
        entry = review_hooks.entry(
            "scale", event, one.config.state / "scale", True
        ).entry
        said = {"hook_event_name": event, "cwd": str(one.root), "session_id": "s"}
        ran = subprocess.run(
            ["sh", "-c", entry["hooks"][0]["command"]],
            input=json.dumps({**said, **more}).encode(),
            env=env,
            capture_output=True,
            timeout=20,
        )
        assert not ran.returncode, ran.stderr
        return ran.stdout.decode()

    queue.put("Before the turn")
    assert "Before the turn" in runs("UserPromptSubmit", prompt="go on")
    queue.put("During the turn")
    at = waiting.folder(one.config.state) / f"{ME}.next"
    os.utime(at, (time.time() - 1, time.time() - 1))
    # Claude has a hook of its own for that, after every step.
    assert "During the turn" not in runs("PostToolUse", tool_name="Edit")
    assert "During the turn" in runs("PostToolUse", tool_name="apply_patch")
    assert not waiting.everywhere(one.config.state)["reads"], "not at every step"


def test_codex_reads_it_after_every_tool_once_that_is_trusted(
    one: Machine,
    queue: Queue,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two entries for one event. Those that are trusted already keep their place and every letter."""
    monkeypatch.setattr(
        review_hooks,
        "installed_runtime",
        lambda *_: (sys.executable, str(Path(waiting.__file__).parents[1])),  # type: ignore[misc]
    )
    home = one.home / ".codex"
    home.mkdir()
    rows: list[dict[str, Any]] = []

    def listing(_: Path) -> dict[str, Any]:
        return {"hooks": rows}

    monkeypatch.setattr(codex, "listing", listing)
    theirs = {"hooks": [{"type": "command", "command": "echo theirs"}]}
    (home / "hooks.json").write_text(json.dumps({"hooks": {"PostToolUse": [theirs]}}))
    root = one.config.state / "radar"
    for event in ("PostToolUse", "SessionStart"):
        made = review_hooks.entry("radar", event, root, True)
        change = settings.plan(home / "hooks.json", root / event, registration=made)  # fmt: skip
        one.config.ensure_state_dir(change.state)
        change.save()

    def groups() -> list[dict[str, Any]]:
        return json.loads((home / "hooks.json").read_text())["hooks"]["PostToolUse"]

    before = groups()
    add = ["radar", "hooks", "add", "--agent", "codex"]
    assert harness_cli.main(add) == 3, "nobody has trusted it yet"
    after = groups()
    assert after[:2] == before and len(after) == 4
    assert [g.get("matcher") for g in after] == [None, "^apply_patch$", None, "^.*(t3_thread_send|t3_thread_send_attachments|request_secret|tool_call)$"]  # fmt: skip
    for event, all_ in json.loads((home / "hooks.json").read_text())["hooks"].items():
        rows += [
            {
                **{"source": "user", "sourcePath": str(home / "hooks.json")},
                **{"handlerType": "command", "async": False, "enabled": True},
                **{"eventName": event[0].lower() + event[1:], "trustStatus": "trusted"},
                **{"matcher": g.get("matcher"), "command": g["hooks"][0]["command"]},
            }
            for g in all_
        ]
    capsys.readouterr()
    assert not harness_cli.main(["radar", "hooks", "status", "--agent", "codex"])
    assert "AfterStep enabled and trusted" in capsys.readouterr().out
    queue.put("After any tool")

    def runs(n: int, **more: Any) -> str:
        said = {"hook_event_name": "PostToolUse", "cwd": str(one.root), **more}
        ran = subprocess.run(
            ["sh", "-c", after[n]["hooks"][0]["command"]],
            input=json.dumps(said).encode(),
            env={**os.environ, "HOME": str(one.home), "T3CODE_THREAD_ID": ME},
            capture_output=True,
            timeout=20,
        )
        assert not ran.returncode and not ran.stderr, ran.stderr
        return ran.stdout.decode()

    said = json.loads(runs(2, tool_name="Bash"))["hookSpecificOutput"]
    assert said["hookEventName"] == "PostToolUse"
    assert "After any tool" in said["additionalContext"]
    assert waiting.everywhere(one.config.state)["reads"] == [ME]
    mine = queue.put("Mine", to="beta", ago=0)
    answer = json.dumps({"threadId": "mcp:beta", "runId": mine, "delivery": "queued"})
    sent = runs(3, tool_name="mcp__t3-code__t3_thread_send", tool_input={"threadId": "mcp:beta"}, tool_response={"content": [{"type": "text", "text": answer}]})  # fmt: skip
    assert "T3 has queued your message" in sent
    assert harness_cli.main(["radar", "hooks", "remove", "--agent", "codex"]) == 0
    assert "agent-harness" not in (home / "hooks.json").read_text()


def test_antigravity_reads_at_the_next_call_what_became_of_its_message(
    one: Machine, queue: Queue
) -> None:
    mine = queue.put("Mine", to="beta", ago=0)
    answer = json.dumps({"threadId": "mcp:beta", "runId": mine, "delivery": "queued"})
    payload = {
        "toolCall": {
            "name": "mcp_t3-code_tool_call",
            "args": {"name": "t3_thread_send", "arguments": {"threadId": "mcp:beta"}},
        },
        "result": answer,
    }
    assert step(one, "PreInvocation", invocationNum=2) == ""
    ran = subprocess.run(
        ["sh", "-c", registered(one, "PostToolUse", acp=True)],
        input=json.dumps(payload).encode(),
        env={**os.environ, "HOME": str(one.home), "T3CODE_THREAD_ID": ME},
        capture_output=True,
        timeout=20,
    )
    assert ran.stdout.strip() == b"{}" and not ran.returncode, ran.stderr
    said = step(one, "PreInvocation", wait=0.01, invocationNum=3)
    assert said.startswith('T3 has queued your message to "The work of beta"')
    assert step(one, "PreInvocation", invocationNum=4) == ""
