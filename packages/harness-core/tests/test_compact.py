"""Boundary, usage and lifecycle checks for the compaction hook runtime."""

import json
import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from harness_core import compact, files

SID = "0b6f7c1e-1111-4222-8333-444455556666"
PRIVATE = "private canary words"


def stamp(minutes: float = 0) -> str:
    # Relative to the call, not to import: the full suite reaches this file minutes after collection.
    moment = datetime.now(UTC) + timedelta(minutes=minutes)
    return moment.isoformat().replace("+00:00", "Z")


def assistant(total: int, minutes: float = 0, **extra: Any) -> dict[str, Any]:
    usage = {
        "input_tokens": 1,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": total - 11,
        "output_tokens": 10,
    }
    return {
        "type": "assistant",
        "timestamp": stamp(minutes),
        "message": {"model": "m", "usage": usage},
        **extra,
    }


def boundary(post: int, minutes: float = 0) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "compact_boundary",
        "timestamp": stamp(minutes),
        "compactMetadata": {"postTokens": post},
    }


def lines(*rows: dict[str, Any]) -> list[bytes]:
    return [json.dumps(r).encode() for r in rows]


@pytest.mark.parametrize(
    ("command", "stdout", "expected"),
    [
        ('git commit -m "Fix a"', "[main 1a2b3c4d] Fix a\n 1 file changed", "1a2b3c4d"),
        ("FOO=1 git -C repo commit -q -m x", "[feature/x 0123abc] x", "0123abc"),
        ("cd repo && git commit -m x", "[main (root-commit) abcdef1] x", "abcdef1"),
        (
            "git commit -m \"$(cat <<'EOF'\nTitle\n\nBody\nEOF\n)\"",
            "[HEAD 7777777] Title",
            "7777777",
        ),
        ("git commit --amend --no-edit", "[main fedcba9] old", "fedcba9"),
        ("git add b.txt && git commit -m x", "[main 1a2b3c4] x", "1a2b3c4"),
        ("cd r && git add . && git commit -m x", "[main 1a2b3c4] x", "1a2b3c4"),
        ("git add x; git commit -m y", "[main 1a2b3c4] y", None),
        ("git push && git commit -m x", "[main 1a2b3c4] x", None),
        ('git commit -m "$(git log -1 --format=%s)"', "[main 1a2b3c4] x", None),
        ("git commit --porcelain -m x", "[main 1a2b3c4] x", None),
        ("git commit -m x || true", "[main 1a2b3c4] x", None),
        ("git commit -m x && make test", "[main 1a2b3c4] x", None),
        ("git commit -q -m x && cat old.txt", "[main 1a2b3c4] old", None),
        ("git commit -m x &", "[main 1a2b3c4] x", None),
        ("git commit -n -m x", "[main 1a2b3c4] x", "1a2b3c4"),
        (
            "false && git commit -m s; printf '[main abcd123] old'",
            "[main abcd123] old",
            None,
        ),
        ("git commit -m x | cat", "[main abcd123] x", None),
        ("git commit -m x\ngit push", "[main abcd123] x", None),
        ("git commit --dry-run -m x", "[main abcd123] x", None),
        ("git log -1 --format='[main %h]'", "[main abcd123]", None),
        ("echo git commit", "[main abcd123] x", None),
        ("git commit -m x", "nothing to commit, working tree clean", None),
        ("git commit -m x", "[main abcd123] x\n[main abcd124] y", None),
        ("git commit -m x", "[main abc12] x", None),
    ],
)
def test_commit_needs_one_attributable_summary(
    command: str, stdout: str, expected: str | None
) -> None:
    assert (
        compact.commit(command, {"stdout": stdout, "stderr": "", "interrupted": False})
        == expected
    )


def test_commit_rejects_interrupted_background_and_odd_input() -> None:
    ok = {"stdout": "[main abcd123] x", "interrupted": False}
    assert compact.commit("git commit -m x", ok) == "abcd123"
    assert compact.commit("git commit -m x", {**ok, "interrupted": True}) is None
    assert compact.commit("git commit -m x", {**ok, "backgroundTaskId": "b1"}) is None
    assert compact.commit("git commit -m x", {"stdout": "[main abcd123] x"}) is None
    assert compact.commit(None, ok) is None
    assert compact.commit("git commit -m 'unterminated", ok) is None


def run(folder: Path, command: str, **data: Any) -> dict[str, Any]:
    """Really run a command, as the tool does, and give what the hook gets after it."""
    began = time.time()
    subprocess.run(["bash", "-c", command], cwd=folder, check=True, timeout=30)
    return {
        "cwd": str(folder),
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_response": {"stdout": "", "stderr": "", "interrupted": False},
        "duration_ms": int(1000 * (time.time() - began)),
        **data,
    }


def head(folder: Path) -> str:
    done = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=folder, check=True, capture_output=True
    )
    return done.stdout.decode().strip()[:12]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    folder = tmp_path / "repo"
    folder.mkdir()
    (tmp_path / "message").write_text("Words of a file\n")
    run(
        folder,
        "git init -q -b main && git config user.name Example && git config user.email example@example.com"
        " && git commit -q --allow-empty -m Begin && git branch side && echo 1 > a.txt",
    )
    return folder


@pytest.mark.parametrize(
    "command",
    [
        "git add a.txt && git commit -q -m 'Fix the export'",
        "git add a.txt && git commit -q -m 'Fix the export' && git log -1 --oneline",
        "git add a.txt\ngit commit -q -m 'Fix the export'\ngit status --short",
        "git add a.txt; git commit -qm 'Fix the export'; echo done",
        "git add a.txt && git commit -q -F - <<'EOF'\nFix the export\n\nWhy.\nEOF",
        "git add a.txt && git commit -q -m \"$(cat <<'EOF'\nFix the export\nEOF\n)\" && true",
        'git add a.txt && git commit -q -m "Fix \\"the\\" export" && true',
        "git commit -q --amend --allow-empty -m 'Fix the export'",
        "bash -c \"git add a.txt && git commit -q -m 'Fix the export'\"",
        "cd .. && git -C repo commit -q --allow-empty -m 'Fix the export' && ls",
    ],
)
def test_the_log_of_git_shows_a_commit_without_a_summary(
    repo: Path, command: str
) -> None:
    data = run(repo, command)
    assert compact.commit(command, data["tool_response"]) is None
    assert compact.logged(data, time.time()) == head(repo)


def test_a_later_step_does_not_hide_the_commit(repo: Path) -> None:
    data = run(
        repo, "git commit -q --allow-empty -m 'Mine' && git rev-parse HEAD > ../it"
    )
    own = (repo.parent / "it").read_text()[:12]
    run(repo, "git switch -q side && git reset -q --hard main~1")
    assert compact.logged(data, time.time()) == own != head(repo)


@pytest.mark.parametrize(
    "command",
    [
        "git commit -q -m 'Nothing is staged' || true",
        "false && git commit -q --allow-empty -m 'Skipped' || true",
        "git commit --dry-run --allow-empty -m 'Begin' > ../out || true",
        "git -C missing commit -q --allow-empty -m 'Lost' 2> ../out || true",
        "git switch -q side && echo git commit > ../out",
        "git commit -q --amend --allow-empty --no-edit",
        "git commit -q --allow-empty -F ../message",
        "GIT_REFLOG_ACTION='commit (rebase)' git commit -q --allow-empty -m 'Inside'",
        "GIT_COMMITTER_DATE='2020-01-02T03:04:05Z' git commit -q --allow-empty -m 'Old'",
        "GIT_COMMITTER_DATE='2090-01-02T03:04:05Z' git commit -q --allow-empty -m 'Late'",
    ],
)
def test_what_the_log_cannot_prove_does_not_count(repo: Path, command: str) -> None:
    assert compact.logged(run(repo, command), time.time()) is None


def test_the_commit_of_somebody_else_does_not_count(repo: Path) -> None:
    run(repo, "git commit -q --allow-empty -m 'Theirs'")
    data = run(repo, "git commit -q -m 'Mine' || true")
    assert compact.logged(data, time.time()) is None
    # They commit while my tests still run, and their subject stands inside a word of mine.
    data = run(repo, "git commit -q --allow-empty -m 'Mine' && echo testing")
    own = head(repo)
    run(repo, "git commit -q --allow-empty -m 'test'")
    assert compact.logged(data, time.time()) == own != head(repo)


def test_a_relative_folder_that_the_session_has_entered(repo: Path) -> None:
    data = run(repo.parent, "cd repo && git commit -q --allow-empty -m 'Mine' && true")
    assert compact.logged(data, time.time()) == head(repo)
    assert compact.logged({**data, "cwd": str(repo)}, time.time()) == head(repo)
    (repo / "src").mkdir()
    data = run(repo / "src", "cd .. && git commit -q --allow-empty -m 'Up' && true")
    assert compact.logged({**data, "cwd": str(repo)}, time.time()) == head(repo)


def test_the_log_is_only_asked_with_a_time_and_a_folder(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = run(repo, "git commit -q --allow-empty -m 'Mine' && true")
    response = data["tool_response"]
    changes: tuple[dict[str, Any], ...] = (
        {"duration_ms": None},
        {"duration_ms": True},
        {"duration_ms": -1},
        {"cwd": None},
        {"cwd": "repo"},
        {"cwd": str(repo.parent)},
        {"tool_input": {}},
        {"tool_input": {"command": "git commit -m 'unterminated"}},
        {"tool_response": {**response, "interrupted": True}},
        {"tool_response": {**response, "backgroundTaskId": "b1"}},
        {"tool_response": "text"},
    )
    for change in changes:
        assert compact.logged({**data, **change}, time.time()) is None, change
    assert compact.logged(data, time.time() + 60) is None

    def slow(*_: object) -> bytes:
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(compact, "git", slow)
    assert compact.logged(data, time.time()) is None


def todo(content: str, status: str) -> dict[str, str]:
    return {"content": content, "status": status, "activeForm": content}


def finished(tool: str, response: object) -> bool:
    return compact.task_result(tool, response)[0]


def test_finished_uses_structured_results() -> None:
    done = {
        "success": True,
        "taskId": "1",
        "updatedFields": ["status"],
        "statusChange": {"from": "in_progress", "to": "completed"},
    }
    assert finished("TaskUpdate", done)
    assert not finished("TaskUpdate", {**done, "success": False})
    assert not finished(
        "TaskUpdate", {**done, "statusChange": {"from": "completed", "to": "completed"}}
    )
    assert not finished("TaskUpdate", {"success": True, "updatedFields": ["subject"]})
    old = [todo("a", "in_progress"), todo("b", "pending")]
    assert finished(
        "TodoWrite",
        {"oldTodos": old, "newTodos": [todo("b", "pending"), todo("a", "completed")]},
    )
    assert not finished("TodoWrite", {"oldTodos": old, "newTodos": old})
    assert not finished(
        "TodoWrite", {"oldTodos": [], "newTodos": [todo("a", "completed")]}
    )
    dup = [todo("a", "completed"), todo("a", "pending")]
    assert not finished("TodoWrite", {"oldTodos": old, "newTodos": dup})
    assert not finished("TodoWrite", {"newTodos": [todo("a", "completed")]})
    assert not finished("Bash", done)
    assert compact.task_result(
        "TodoWrite",
        {"success": False, "oldTodos": old, "newTodos": [todo("a", "completed")]},
    ) == (False, None)
    assert compact.task_result("TodoWrite", {"newTodos": []}) == (
        False,
        {"done": 0, "active": 0, "open": 0},
    )


@pytest.mark.parametrize("old", [None, "deleted", "", []])
def test_unknown_previous_status_is_not_a_completion(old: object) -> None:
    change = {"to": "completed", **({"from": old} if old is not None else {})}
    assert not finished("TaskUpdate", {"success": True, "statusChange": change})
    assert not finished(
        "TodoWrite",
        {
            "oldTodos": [{"content": "a", "status": old}],
            "newTodos": [todo("a", "completed")],
        },
    )


@pytest.mark.parametrize("name", [None, " ", 32, []])
def test_todo_requires_a_real_name(name: object) -> None:
    identity = {"content": name} if name is not None else {}
    assert not finished(
        "TodoWrite",
        {
            "oldTodos": [{**identity, "status": "in_progress"}],
            "newTodos": [{**identity, "status": "completed"}],
        },
    )


def test_usage_follows_t3_accounting_and_stops_at_compaction() -> None:
    assert compact.usage(lines(assistant(300_000)))[0] == 300_000
    iterated = assistant(999_999)
    iterated["message"]["usage"]["iterations"] = [
        {"type": "advisor", "input_tokens": 5},
        {
            "type": "message",
            "input_tokens": 100,
            "cache_read_input_tokens": 200,
            "output_tokens": 3,
        },
    ]
    assert compact.usage(lines(iterated))[0] == 303
    assert compact.usage(lines(assistant(400_000), boundary(30_000)))[0] == 30_000
    synthetic = assistant(5)
    synthetic["message"]["model"] = "<synthetic>"
    assert (
        compact.usage(lines(assistant(120_000), synthetic, {"type": "user"}))[0]
        == 120_000
    )
    assert compact.usage([b"{broken", *lines(assistant(50_000))])[0] == 50_000
    bad = assistant(10)
    bad["message"]["usage"]["input_tokens"] = -1
    assert compact.usage(lines(bad))[0] is None
    assert compact.usage([]) == (None, None)


@pytest.fixture
def projects(tmp_path: Path) -> Path:
    root = tmp_path / "home/.claude/projects"
    (root / "-work").mkdir(parents=True)
    return root


def write(path: Path, *rows: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\n".join(lines(*rows)) + b"\n")


def test_transcript_accepts_only_the_sessions_own_file(
    projects: Path, tmp_path: Path
) -> None:
    main = projects / "-work" / f"{SID}.jsonl"
    write(main, assistant(1000))
    data = {"session_id": SID, "transcript_path": str(main)}

    def opens(**change: Any) -> bool:
        fd = compact.transcript({**data, **change}, [projects])
        if fd is None:
            return False
        os.close(fd)
        return True

    assert opens()
    assert not opens(session_id="not-a-uuid")
    other = projects / "-work" / "0b6f7c1e-1111-4222-8333-444455556667.jsonl"
    write(other, assistant(1000))
    assert not opens(transcript_path=str(other))
    outside = tmp_path / "elsewhere" / "-work" / f"{SID}.jsonl"
    write(outside, assistant(1000))
    assert not opens(transcript_path=str(outside))
    link = projects / "-link" / f"{SID}.jsonl"
    link.parent.mkdir()
    link.symlink_to(outside)
    assert not opens(transcript_path=str(link))
    sub = projects / "-work" / SID / "subagents" / "agent-a1b2.jsonl"
    write(sub, assistant(2000))
    assert opens(agent_id="a1b2")
    assert not opens(agent_id="../x")
    assert not opens(agent_id="missing")


def test_shared_account_homes_resolve_to_one_projects_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / ".claude"
    (real / "projects/-work").mkdir(parents=True)
    alias = tmp_path / ".claude-second"
    alias.mkdir()
    (alias / "projects").symlink_to(real / "projects")
    path = alias / "projects/-work" / f"{SID}.jsonl"
    write(path, assistant(1000))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(alias))
    roots = compact.roots_from(str(real / "projects"))
    fd = compact.transcript({"session_id": SID, "transcript_path": str(path)}, roots)
    assert fd is not None
    os.close(fd)


class Session:
    def __init__(
        self, tmp_path: Path, projects: Path, *, agent: str | None = None
    ) -> None:
        self.state = tmp_path / "state"
        self.projects = projects
        self.path = projects / "-work" / f"{SID}.jsonl"
        self.agent = agent
        self.rows: list[dict[str, Any]] = []

    def add(self, *rows: dict[str, Any]) -> None:
        self.rows += rows
        target = (
            self.path
            if not self.agent
            else self.path.parent / SID / "subagents" / f"agent-{self.agent}.jsonl"
        )
        write(target, *self.rows)

    def fire(
        self, event: str, soft: int = 100_000, step: int = 50_000, **data: Any
    ) -> Any:
        payload = {
            "hook_event_name": event,
            "session_id": SID,
            "transcript_path": str(self.path),
            **data,
        }
        if self.agent:
            payload["agent_id"] = self.agent
        return compact.handle(event, payload, self.state, soft, step, [self.projects])

    def task_done(self, name: str = "a") -> Any:
        return self.fire(
            "PostToolUse",
            tool_name="TodoWrite",
            tool_input={"todos": []},
            tool_response={
                "oldTodos": [todo(name, "in_progress")],
                "newTodos": [todo(name, "completed"), todo("z", "pending")],
            },
        )


@pytest.fixture
def session(tmp_path: Path, projects: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    return Session(tmp_path, projects)


def advice(reply: Any) -> str:
    return reply["hookSpecificOutput"]["additionalContext"] if reply else ""


def test_advice_at_boundary_once_per_step(session: Session) -> None:
    session.add(assistant(80_000))
    assert session.task_done() is None
    session.add(assistant(120_000))
    reply = session.task_done()
    assert "about 120k tokens" in advice(reply) and "finished a task" in advice(reply)
    assert "/compact" in reply["systemMessage"]
    session.add(assistant(150_000))
    assert session.task_done() is None
    session.add(assistant(171_000))
    assert "171k" in advice(session.task_done())
    session.add(assistant(400_000))
    assert (
        session.fire(
            "PostToolUse",
            tool_name="Bash",
            tool_input={"command": "ls"},
            tool_response={"stdout": "", "interrupted": False},
        )
        is None
    )


def test_compaction_resets_advice_and_ignores_stale_samples(session: Session) -> None:
    session.add(assistant(300_000, -5))
    assert session.task_done()
    assert session.fire("PostCompact", trigger="auto", compact_summary=PRIVATE) is None
    # The transcript still shows the pre-compaction sample: no advice from stale data.
    assert session.task_done() is None
    session.add(boundary(40_000, 1), assistant(260_000, 2))
    assert "260k" in advice(session.task_done())


def test_visible_compaction_resets_advice_without_post_compact(
    session: Session,
) -> None:
    session.add(assistant(300_000, -5))
    assert session.task_done()
    session.add(boundary(40_000, 1), assistant(310_000, 2))
    assert "310k" in advice(session.task_done())


def test_commit_and_task_update_are_boundaries(session: Session) -> None:
    session.add(assistant(200_000))
    reply = session.fire(
        "PostToolUse",
        tool_name="Bash",
        tool_input={"command": f'git commit -m "{PRIVATE}"'},
        tool_response={
            "stdout": f"[main 1234abcd] {PRIVATE}",
            "stderr": "",
            "interrupted": False,
        },
    )
    assert "made a commit" in advice(reply)
    session.add(assistant(260_000))
    reply = session.fire(
        "PostToolUse",
        tool_name="TaskUpdate",
        tool_input={"taskId": "1", "status": "completed"},
        tool_response={
            "success": True,
            "statusChange": {"from": "pending", "to": "completed"},
        },
    )
    assert "finished a task" in advice(reply)


def test_a_quiet_commit_is_a_boundary(session: Session, repo: Path) -> None:
    session.add(assistant(200_000))
    data = run(repo, f"git commit -q --allow-empty -m '{PRIVATE}' && git status")
    assert "made a commit" in advice(session.fire("PostToolUse", **data))
    text = session.fire("PreCompact", trigger="auto")
    assert f"last commit {head(repo)}" in text and PRIVATE not in text
    # A retry that has nothing to commit is no second one.
    session.add(assistant(300_000))
    data = run(repo, f"git commit -q -m '{PRIVATE}' || true")
    assert compact.logged(data, time.time()) == head(repo)
    assert session.fire("PostToolUse", **data) is None


def test_t3_and_subagent_replies(
    session: Session, tmp_path: Path, projects: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-1")
    session.add(assistant(200_000))
    reply = session.task_done()
    assert "systemMessage" not in reply and advice(reply)
    sub = Session(tmp_path, projects, agent="ab12")
    sub.add(assistant(150_000))
    reply = sub.task_done()
    assert "hand-off report" in advice(reply) and "systemMessage" not in reply


def test_checkpoint_round_trip_holds_counts_only(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-1")
    session.add(assistant(10_000))
    session.fire(
        "PostToolUse",
        tool_name="Edit",
        tool_input={"file_path": f"/x/{PRIVATE}.py"},
        tool_response={},
    )
    session.fire(
        "PostToolUse",
        tool_name="Bash",
        tool_input={"command": "git commit -m x"},
        tool_response={"stdout": f"[main 1234abcd] {PRIVATE}", "interrupted": False},
    )
    session.task_done(PRIVATE)
    text = session.fire("PreCompact", trigger="manual", custom_instructions=PRIVATE)
    assert text.startswith(compact.KEEP)
    assert (
        "last commit 1234abcd" in text
        and "1 file edit since" in text
        and "1 done, 0 in progress, 1 open" in text
    )
    restored = advice(session.fire("SessionStart", source="compact"))
    assert (
        "historical, may be stale" in restored
        and "git status" in restored
        and "1234abcd" in restored
    )
    # A prepared compaction copy has another native session id but the same T3 thread: it finds the checkpoint.
    other = "0b6f7c1e-1111-4222-8333-444455556667"
    copy = compact.handle(
        "PreCompact",
        {"hook_event_name": "PreCompact", "session_id": other},
        session.state,
        1,
        1,
        [],
    )
    assert isinstance(copy, str) and "1234abcd" in copy
    stored = b"".join(
        p.read_bytes() for p in (session.state / "sessions").glob("*.json")
    )
    assert (
        PRIVATE.encode() not in stored
        and b"thread-1" not in stored
        and SID.encode() not in stored
    )
    assert session.fire("SessionStart", source="startup") is None


def test_session_start_includes_edit_arriving_before_the_reset_lock(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.fire("PostToolUse", tool_name="Write")
    update = files.update_state

    def interleave(*args: Any, **kwargs: Any) -> files.JSON:
        # Another tool call commits an edit just before SessionStart takes its lock.
        monkeypatch.setattr(files, "update_state", update)
        session.fire("PostToolUse", tool_name="Edit")
        return update(*args, **kwargs)

    monkeypatch.setattr(files, "update_state", interleave)
    assert "2 file edits" in advice(session.fire("SessionStart", source="compact"))
    assert "file edit" not in session.fire("PreCompact")
    session.fire("PostToolUse", tool_name="Write")
    assert "1 file edit since" in session.fire("PreCompact")


@pytest.mark.parametrize("agent", ["main", "", 0, False])
def test_agent_id_cannot_reset_parent_checkpoint(
    session: Session, agent: object
) -> None:
    session.fire("PostToolUse", tool_name="Write")
    assert "file edit" not in advice(
        session.fire("SessionStart", source="compact", agent_id=agent)
    )
    assert "1 file edit" in session.fire("PreCompact")


def test_incomplete_todo_result_does_not_replace_checkpoint_or_spend_advice(
    session: Session,
) -> None:
    session.add(assistant(40_000))
    session.task_done()
    session.add(assistant(120_000))
    response = {
        "oldTodos": [todo("a", "in_progress")],
        "newTodos": [todo("a", "completed"), {"status": "invalid"}],
    }
    assert not session.fire(
        "PostToolUse", tool_name="TodoWrite", tool_response=response
    )
    assert "1 done, 0 in progress, 1 open" in session.fire("PreCompact")
    assert "finished a task" in advice(session.task_done())


def test_unknown_session_or_wrong_event_is_silent(session: Session) -> None:
    assert (
        compact.handle(
            "PostToolUse", {"hook_event_name": "Stop"}, session.state, 1, 1, []
        )
        is None
    )
    assert (
        compact.handle(
            "PreCompact", {"hook_event_name": "PreCompact"}, session.state, 1, 1, []
        )
        == compact.KEEP
    )
    assert (
        compact.handle(
            "PostToolUse",
            {"hook_event_name": "PostToolUse", "session_id": "x"},
            session.state,
            1,
            1,
            [],
        )
        is None
    )


def test_review_regressions(session: Session) -> None:
    # Duplicate names in the old list make the transition ambiguous.
    old = [todo("a", "completed"), todo("a", "pending")]
    assert not finished(
        "TodoWrite", {"oldTodos": old, "newTodos": [todo("a", "completed")]}
    )
    # Only a real system row counts as a compaction.
    quoted = assistant(10)
    quoted["message"]["content"] = [
        {"type": "tool_use", "input": {"pattern": "compact_boundary"}}
    ]
    assert compact.boundary_time(lines(quoted)) is None
    assert compact.boundary_time(lines(boundary(1), quoted)) is not None
    # The edit count survives PostCompact for the SessionStart restore, then starts again.
    session.add(assistant(5_000))
    session.fire("PostToolUse", tool_name="Write", tool_input={}, tool_response={})
    session.fire("PostCompact", trigger="auto")
    assert "1 file edit since" in advice(session.fire("SessionStart", source="compact"))
    assert "file edit" not in session.fire("PreCompact", trigger="auto")


def test_compaction_seen_below_threshold_is_recorded(session: Session) -> None:
    session.add(assistant(500_000, -5))
    assert session.task_done()
    session.add(boundary(40_000, 1), assistant(60_000, 2))
    assert session.task_done() is None
    session.rows = []
    session.add(assistant(290_000, 3))
    assert "290k" in advice(session.task_done())


@pytest.mark.parametrize(
    "command",
    [
        """bash -c 'false && git commit -m x; printf "[main abcdef1] previous"'""",
        """env sh -c 'git commit -q -m x && cat previous.txt'""",
        """bash -c 'git add file && cat previous.txt' && git commit -q -m x""",
        """echo "$(git commit -m x)" """,
    ],
)
def test_shell_output_must_belong_to_a_direct_commit(command: str) -> None:
    assert (
        compact.commit(
            command, {"interrupted": False, "stdout": "[main abcdef1] previous"}
        )
        is None
    )
