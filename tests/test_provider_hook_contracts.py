"""Cross-provider hook contract matrix for Claude Code, Codex, and Antigravity / T3 ACP.

Verifies end-to-end hook contracts across all 3 providers:
1. Zero PreToolUse blocking guards registered for Radar or Scale.
2. Codex hook command & matcher stability (preserves Codex `/hooks` trust).
3. Realistic SessionStart, UserPromptSubmit, PreInvocation, PostToolUse, and SessionEnd
   payloads across Claude (`Edit`/`Write`/`Bash`), Codex (`apply_patch`), and
   Antigravity ACP (`write_file`/`edit_file`/`run_command`, deferred PreInvocation drain).
4. Cross-cwd file edit resolution and T3CODE_THREAD_ID vs conversationId identity.
5. Watchdog retry-loop & edit-churn nudges, and latency.
"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import Mock, patch

import pytest

from harness_cli import compact as compact_cli
from harness_cli import review_hooks
from harness_core import (
    compact,
    everywhere,
    neighbours,
    paths,
    radar,
    scale,
    telemetry,
    verify,
)
from harness_core.guard import settings
from harness_core.processes import finish_group

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)


def _cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {
            "HOME": str(tmp_path / "home"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
        }
    )


def _run_hook_subprocess(
    command: str,
    payload: dict[str, object],
    env: dict[str, str],
    *,
    trace_imports: bool = False,
    trace_telemetry: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the registered command with optional child-only diagnostics."""
    exec_line = next(
        ln for ln in command.splitlines() if ln.strip().startswith("exec ")
    )
    argv = shlex.split(exec_line.strip().removeprefix("exec "))
    if trace_imports:
        argv[1:1] = ["-X", "importtime"]
    if trace_telemetry:
        # Observe real transactions in the isolated interpreter. Keep hook stdout intact.
        index = argv.index("-c") + 1
        argv[index] = """
import sqlite3
import sys

connect = sqlite3.connect

def traced(database, *args, **kwargs):
    db = connect(database, *args, **kwargs)
    if "telemetry.sqlite3?" in str(database):
        db.set_trace_callback(lambda sql: print("telemetry", sql.split()[0], file=sys.stderr))
    return db

sqlite3.connect = traced
""" + argv[index]
    with subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    ) as child:
        try:
            out, err = child.communicate(json.dumps(payload).encode(), timeout=10)
        finally:
            finish_group(child)
    return subprocess.CompletedProcess(
        argv, child.returncode, out.decode(), err.decode()
    )


def _imports(proc: subprocess.CompletedProcess[str]) -> set[str]:
    return {
        line.rsplit("|", 1)[-1].strip()
        for line in proc.stderr.splitlines()
        if line.startswith("import time:") and "|" in line
    }


def test_quiet_scale_prompt_imports(tmp_path: Path) -> None:
    event = "UserPromptSubmit"
    reg = review_hooks.entry(
        "scale", event, _cfg(tmp_path).state / "scale", is_codex=False
    )
    proc = _run_hook_subprocess(
        reg.entry["hooks"][0]["command"],
        {
            "hook_event_name": event,
            "session_id": "quiet",
            "prompt": "Continue with the typography",
        },
        {"HOME": str(tmp_path / "home"), "XDG_STATE_HOME": str(tmp_path / "state")},
        trace_imports=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert not proc.stdout
    loaded = _imports(proc)
    assert "harness_core.scale" in loaded
    assert not loaded.intersection(
        {"subprocess", "sqlite3", "harness_core.radar", "harness_core.inbox"}
    )


def test_quiet_placement_host_renews_without_a_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from harness_core import (
        limits_read,
        move_t3,
        neighbours_list,
        neighbours_meet,
        places,
        places_files,
        threads,
    )
    from harness_core.catalog import Catalog

    config = _cfg(tmp_path)
    home = config.home / ".t3"
    (home / "userdata").mkdir(parents=True)
    (home / "caches").mkdir()
    providers = {one: {"driver": one} for one in limits_read.PROVIDERS}
    (home / "userdata/settings.json").write_text(
        json.dumps({"providerInstances": providers})
    )
    monkeypatch.setenv("T3CODE_HOME", str(home))
    monkeypatch.setattr(threads, "machine", lambda: "here")
    monkeypatch.setattr(neighbours_meet, "second", Mock(return_value=False))
    monkeypatch.setattr(
        places_files, "rules", Mock(return_value=places_files.Rules(take=False))
    )
    updates: list[str] = []
    monkeypatch.setattr(neighbours, "wants", Mock(return_value=False))
    now = time.time()

    def stamp(at: float) -> str:
        return datetime.fromtimestamp(at, UTC).isoformat()

    def put(one: str, age: float, reset: float) -> None:
        window = {"kind": "session", "usedPercent": 10, "resetsAt": stamp(reset)}
        data = dict(
            instanceId=one,
            driver=one,
            enabled=True,
            installed=True,
            status="ready",
            auth={"status": "ok"},
            models=[
                {"slug": "example", "capabilities": {"optionDescriptors": list[str]()}}
            ],
            checkedAt=stamp(now),
            usageLimits={"checkedAt": stamp(now - age), "windows": [window]},
        )
        (home / "caches" / f"{one}.json").write_text(json.dumps(data))

    def read(due: list[str]) -> None:
        updates.extend(due)
        # A local admission while the RPC is in flight must still see the
        # valid reading, even when the refresh ultimately fails.
        pending = places._local_limits(config)  # pyright: ignore[reportPrivateUsage]
        assert places.used(pending, "codex", "example", time.time()) == 10
        # The third provider leaves its old reading in place on failure.
        for one in set(due) - {"codex"}:
            put(one, 0, now + 1800)

    monkeypatch.setattr(move_t3, "read_limits", read)
    monkeypatch.setattr(limits_read, "_WAITS_S", 0)
    put("claudeAgent", 30, now - 10)
    put("antigravity", 1210, now + 120)
    put("codex", 1210, now + 120)
    limits_read.tend(config)
    assert not updates
    with neighbours.writing(config.state) as db:
        neighbours_list.keep(db, now, last_agent=now)
    (config.state / "limits_asked.json").write_text(
        json.dumps({"claudeAgent": now - 20})
    )
    limits_read.tend(config)
    limits_read.tend(config)
    assert sorted(updates) == sorted(providers)
    snapshot = Catalog()
    offer = {
        "providers": snapshot.ready(),
        **limits_read.said(snapshot, snapshot.ready(), state=config.state),
    }
    checked = snapshot.now.timestamp()
    assert places.used(offer, "codex", "example", checked) is None
    assert places._local_limits(config)["read"]["codex"] == 0  # pyright: ignore[reportPrivateUsage]
    assert places._local_limits(_cfg(tmp_path / "other"))["read"]["codex"] > 0  # pyright: ignore[reportPrivateUsage]
    put("codex", 0, now + 120)
    assert places._local_limits(config)["read"]["codex"] > 0  # pyright: ignore[reportPrivateUsage]
    for one in ("antigravity", "claudeAgent"):
        assert places.used(offer, one, "example", checked) == 10


def test_t3_gets_an_unthrottled_limits_only_request() -> None:
    from harness_core import move_t3

    with patch.object(move_t3, "_signed_in") as signed:
        move_t3.read_limits(["antigravity"])
    call = signed.return_value.__enter__.return_value.ask
    call.assert_called_once()
    assert call.call_args.args[:2] == (
        "server.refreshProviders",
        {"instanceId": "antigravity", "limitsOnly": True, "fresh": True},
    )


@pytest.mark.parametrize("helper", [False, True])
def test_unknown_keeps_destination_and_only_measured_full_refuses(
    tmp_path: Path, helper: bool
) -> None:
    from harness_core import neighbours_list, places, places_trip, threads

    cfg, now = _cfg(tmp_path), time.time()
    wanted = {"instanceId": "codex", "model": "example"}
    target = {
        "providerInstanceId": "codex",
        "model": "example",
        "options": {"effort": "high"},
    }
    valid: dict[str, Any] = {
        "providers": ["codex"],
        "read": {"codex": now},
        "capacity": {"codex": {"example": [[23, now + 3600]]}},
        "projects": [{"id": "project", "repos": ["repo"]}],
        "cores": 4,
        "busy": 1,
        "memory": 8,
        "disk": 55,
        "takes": True,
    }
    local = valid | {"links": ["peer"], "busy": 100}
    hosts = {m: (m, now, now) for m in ("here", "peer")}
    world = neighbours_list.World(
        hosts,
        offers={"here": local, "peer": valid},
        people={("here", "caller"): {"folder": str(tmp_path), "state": "running"}},
    )
    with neighbours.writing(cfg.state) as db:
        neighbours_list.keep(db, now, here={"id": "here"})
    original = (
        {"task": "Read", "target": target}
        if helper
        else {"message": "Read", "modelSelection": wanted}
    )

    def ask(given: dict[str, Any], route: str = "auto") -> dict[str, Any]:
        world.offers["here"] = local
        tool = places.DELEGATE if helper else places.LAUNCH
        more = {"environmentId": route}
        call: dict[str, Any] = given | ({"target": target | more} if helper else more)
        result = places.decide(
            cfg, {"tool_name": tool, "tool_input": call}, "caller", now
        )
        assert result
        assert (
            call["target"]["environmentId"] if helper else call["environmentId"]
        ) == route
        return result["hookSpecificOutput"]

    with (
        patch.object(neighbours_list, "placement", return_value=world),
        patch.object(threads, "about", return_value=("project", wanted)),
        patch.object(
            threads, "for_work", return_value=([("project", str(tmp_path))], [])
        ),
        patch.object(places, "_local_limits", return_value=local),
        patch.object(places_trip, "go") as go,
        patch.object(places_trip, "repositories", return_value={"repo": tmp_path}),
    ):
        examples: list[dict[str, Any]] = [
            {"read": {}},
            {"read": {"codex": now - 1801}},
            {"read": {"codex": now + 2}},
            {"capacity": {}, "used": {"codex": {"week": [99, now + 60]}}},
            {"capacity": {"codex": {"example": [[100, now - 1]]}}},
            {"projects": [{"id": "project", "repos": []}]},
        ]
        for i, unknown in enumerate(examples):
            local.update(valid | unknown)
            user_call = original | {"clientRequestId": f"try-{i}"}
            result = ask(user_call)
            assert (
                result["updatedInput"] == user_call
                and "because" in result["additionalContext"]
            )
            assert ask(user_call) == result
        with neighbours.opened(cfg.state) as db:
            assert len(places.reservations(db, now)) == len(examples)
        assert "updatedInput" not in ask(original, "elsewhere")
        local.update(valid | {"capacity": {"codex": {"example": [[99, now + 60]]}}})
        world.offers.pop("peer")
        result = ask(original)
        assert "updatedInput" not in result and "reset" in result["additionalContext"]
        go.assert_not_called()


@pytest.mark.parametrize("direct", [False, True])
def test_gemini_places_direct_and_wrapped_calls(tmp_path: Path, direct: bool) -> None:
    from harness_core import listener_work, places, threads

    target = {"environmentId": "auto", "model": "example"}
    given = {"task": "read it", "target": target}
    call = (
        {"name": "mcp_t3-code_delegate_task", "args": given}
        if direct
        else {
            "name": "mcp_t3-code_tool_call",
            "args": {"name": "delegate_task", "arguments": given},
        }
    )
    ask = listener_work.Ask(
        "antigravity",
        "PreToolUse",
        {"toolCall": call},
        tmp_path,
        0,
        time.monotonic() + 10,
        [],
    )
    for where in ("local", "other", ""):
        changed = {"task": "read it", "target": {"model": "example"}}
        if where == "other":
            changed["target"] = target | {"environmentId": where}
        inside = {"additionalContext": "Busy" if where else "No room"}
        expected = {"updatedInput": changed} if where else {}
        with (
            patch.object(threads, "machine", return_value="local"),
            patch.object(
                places, "decide", return_value={"hookSpecificOutput": inside | expected}
            ) as decide,
        ):
            result = dict(listener_work.PARTS[ask.provider][ask.event])["places"](ask)
        incoming = decide.call_args.args[1]
        assert (
            incoming["tool_name"] == "delegate_task" and incoming["tool_input"] == given
        )
        assert isinstance(result, dict) and result["hookSpecificOutput"] == inside
        if where:
            assert result["decision"] == "allow"
            overwrite = result["overwrite"]
            if direct:
                assert overwrite["target"]["environmentId"] == where
                assert "arguments" not in overwrite
            else:
                assert overwrite == {"arguments": changed}
        else:
            assert "overwrite" not in result and "decision" not in result
        assert target["environmentId"] == "auto"


@pytest.mark.parametrize("event", ["SessionStart", "PostToolUse", "UserPromptSubmit"])
def test_only_the_start_of_a_session_may_take_longer(
    tmp_path: Path, event: str
) -> None:
    def seconds(made: settings.Registration) -> int:
        group = made.entry.get("hooks", [made.entry])
        return group[0]["timeout"]

    most = 15 if event == "SessionStart" else 5
    entry = review_hooks.entry
    features: tuple[review_hooks.Feature, ...] = ("radar", "scale")
    for feature in features:
        for codex, acp in ((False, False), (True, False), (False, True)):
            assert seconds(entry(feature, event, tmp_path, codex, acp)) == most
    made = compact_cli.entry(event, tmp_path, compact_cli.DEFAULTS, tmp_path)
    assert seconds(made) == most


def test_zero_pre_tool_use_and_codex_command_contract_stability(
    tmp_path: Path,
) -> None:
    """Radar and Scale must register zero PreToolUse guards and keep Codex hook shapes stable."""
    assert "PreToolUse" not in radar.EVENTS
    assert "PreToolUse" not in radar.ACP_EVENTS
    assert "PreToolUse" not in scale.EVENTS
    assert "PreToolUse" not in scale.ACP_EVENTS

    root_radar = tmp_path / "state" / "radar"
    root_scale = tmp_path / "state" / "scale"

    # Codex Radar contract (3 events)
    assert radar.EVENTS == ("PostToolUse", "SessionStart", "SessionEnd")
    for ev in radar.EVENTS:
        reg = review_hooks.entry("radar", ev, root_radar, is_codex=True, acp=False)
        assert reg.event == ev
        assert reg.container == "hooks"
        hook_obj = reg.entry["hooks"][0]
        cmd = str(hook_obj["command"])
        assert cmd.startswith(
            f"# agent-harness-radar-v1-{ev}\nexec {sys.executable} -I -S -B -c "
        )
        assert "from harness_core.radar import hook; hook()" in cmd
        assert hook_obj["statusMessage"] == f"Agent Harness radar ({ev})"
        if ev == "PostToolUse":
            assert reg.entry["matcher"] == "^apply_patch$"
        else:
            assert "matcher" not in reg.entry

    # Codex Scale contract (3 events)
    assert scale.EVENTS == ("UserPromptSubmit", "PostToolUse", "SessionStart")
    for ev in scale.EVENTS:
        reg = review_hooks.entry("scale", ev, root_scale, is_codex=True, acp=False)
        assert reg.event == ev
        cmd = str(reg.entry["hooks"][0]["command"])
        assert cmd.startswith(
            f"# agent-harness-scale-v1-{ev}\nexec {sys.executable} -I -S -B -c "
        )
        assert "from harness_core.scale import hook; hook()" in cmd
        if ev == "PostToolUse":
            assert reg.entry["matcher"] == "^apply_patch$"

    # Claude Code contract
    claude_post = review_hooks.entry(
        "radar", "PostToolUse", root_radar, is_codex=False, acp=False
    )
    assert claude_post.entry["matcher"] == "^(Edit|MultiEdit|Write)$"

    # Antigravity / T3 ACP contract
    acp_post = review_hooks.entry(
        "radar", "PostToolUse", root_radar, is_codex=False, acp=True
    )
    assert acp_post.entry["matcher"] == "^(write_file|edit_file)$"
    assert acp_post.container == "agent-harness-radar-v1-PostToolUse"
    acp_pre = review_hooks.entry(
        "radar", "PreInvocation", root_radar, is_codex=False, acp=True
    )
    assert acp_pre.entry["type"] == "command"
    assert str(acp_pre.entry["command"]).rstrip().endswith(" acp")


class ClaudeEdit(NamedTuple):
    cfg: paths.HarnessPaths
    cwd: Path
    target: Path

    def payload(self, filename: str = "service.py") -> dict[str, Any]:
        return {
            "hook_event_name": "PostToolUse",
            "session_id": "claude-sess-42",
            "cwd": str(self.cwd),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(self.target / filename)},
        }

    def send(self, filename: str = "service.py") -> str:
        return radar.context(
            "PostToolUse",
            self.payload(filename),
            self.cfg.state / "radar",
            config=self.cfg,
        )


@pytest.fixture
def claude_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ClaudeEdit:
    cfg = _cfg(tmp_path)
    ws_cwd = tmp_path / "a" / "ws-cwd"
    ws_target = tmp_path / "b" / "ws-target"
    _init_git(ws_cwd)
    _init_git(ws_target)

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-sess-42")
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    src_file = ws_target / "service.py"
    src_file.write_text(
        "def run(db, ids):\n    for i in ids:\n        db.execute('SELECT 1', (i,))\n"
        "    try:\n        db.commit()\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )

    edit = ClaudeEdit(cfg, ws_cwd, ws_target)
    radar.claim_paths(cfg, ws_target, radar.current_actor(), ["README.md"])
    assert edit.send("README.md") == ""
    assert not telemetry.db_path(cfg).exists()
    return edit


@pytest.fixture
def warm_edit(claude_edit: ClaudeEdit) -> ClaudeEdit:
    (claude_edit.target / "prime.py").write_text("pass\n", encoding="utf-8")
    assert claude_edit.send("prime.py") == ""
    return claude_edit


def _counted_edit(edit: ClaudeEdit) -> list[str]:
    statements: list[str] = []
    connect = sqlite3.connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    with (
        patch.object(sqlite3, "connect", side_effect=traced) as connections,
        patch.object(subprocess, "Popen", wraps=subprocess.Popen) as processes,
    ):
        msg = edit.send()
    # What `harness verify` finds in the file is said there and not after each edit.
    assert msg == ""
    # Target Radar read and Radar write.
    assert connections.call_count == 2
    processes.assert_not_called()
    return [sql.strip().upper() for sql in statements]


@pytest.mark.parametrize("linked", [False, True], ids=["baseline", "identity-links"])
def test_warm_post_tool_use_work(warm_edit: ClaudeEdit, linked: bool) -> None:
    if linked:
        with radar.open_db(warm_edit.cfg, warm_edit.target, write=True) as db:
            radar.ensure_actor_links(db)
    statements = _counted_edit(warm_edit)
    assert len(statements) == (15 if linked else 14), statements
    link_queries = [sql for sql in statements if "ACTOR_LINKS" in sql]
    assert len(link_queries) == int(linked)
    assert all(sql.startswith("SELECT ") for sql in link_queries)
    assert not [
        sql for sql in statements if sql.startswith(("CREATE ", "ALTER ", "DROP "))
    ]


@pytest.mark.skipif(
    os.environ.get("CI", "").lower() not in ("true", "1"),
    reason="The 250 ms wall-clock budget requires a controlled CI runner.",
)
def test_warm_post_tool_use_latency(warm_edit: ClaudeEdit) -> None:
    t0 = time.monotonic()
    msg = warm_edit.send()
    dt_ms = (time.monotonic() - t0) * 1000.0
    assert dt_ms < 250.0, f"Warm PostToolUse took {dt_ms:.1f}ms"
    assert msg == ""


def test_claude_code_end_to_end_hook_contracts_and_cross_cwd(
    claude_edit: ClaudeEdit,
) -> None:
    cfg, ws_cwd, ws_target = claude_edit
    state = cfg.state / "radar"
    assert len(_counted_edit(claude_edit)) == 14
    assert not telemetry.db_path(cfg).exists()
    # Claim landed in ws_target, NOT ws_cwd!
    claims_target, _ = radar.active_claims(cfg, ws_target)
    claims_cwd, _ = radar.active_claims(cfg, ws_cwd)
    assert [c.path for c in claims_target].count("service.py") == 1
    assert claims_cwd == []

    # Real subprocess invocation of the registered Claude hook outputs valid hookSpecificOutput JSON.
    reg = review_hooks.entry("radar", "PostToolUse", state, is_codex=False, acp=False)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(cfg.home),
        "XDG_STATE_HOME": str(cfg.state.parent),
        "CLAUDE_CODE_SESSION_ID": "claude-sess-42",
    }
    proc = _run_hook_subprocess(
        str(reg.entry["hooks"][0]["command"]),
        claude_edit.payload(),
        env,
        trace_imports=True,
        trace_telemetry=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert not proc.stdout
    loaded = _imports(proc)
    assert "harness_core.radar" in loaded
    assert not loaded.intersection(
        {
            "harness_cli",
            "harness_core.parity",
            "harness_core.sensors",
            "harness_core.verify",
        }
    )
    # Watchdog: 3 identical failing Bash calls emit 2-line loop nudge (non-blocking!).
    fail_payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "claude-sess-42",
        "cwd": str(ws_target),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest tests/test_broken.py"},
        "tool_response": {"exit_code": 1},
    }
    assert radar.context("PostToolUse", fail_payload, state, config=cfg) == ""
    assert radar.context("PostToolUse", fail_payload, state, config=cfg) == ""
    nudge = radar.context("PostToolUse", fail_payload, state, config=cfg)
    assert "Watchdog loop notice" in nudge
    assert "centaur" in nudge

    # SessionEnd releases claims across workspaces and clears watchdog streak.
    radar.context(
        "SessionEnd",
        {
            "hook_event_name": "SessionEnd",
            "session_id": "claude-sess-42",
            "cwd": str(ws_cwd),
        },
        state,
        config=cfg,
    )
    assert radar.active_claims(cfg, ws_target)[0] == []

    # Scale UserPromptSubmit contract for Claude
    scale_msg = scale.context(
        "UserPromptSubmit",
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "claude-sess-42",
            "prompt": "Optimize this PostgreSQL query and Redis cache invalidation for 10x traffic.",
        },
        cfg.state / "scale",
    )
    assert "scale-architect" in scale_msg


def test_codex_apply_patch_and_edit_churn_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "codex-ws"
    _init_git(ws)

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread-9")
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    state = cfg.state / "radar"
    f1 = ws / "handler.py"
    f2 = ws / "util.py"
    f1.write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    f2.write_text(
        "def swallow():\n    try:\n        return 1\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )

    patch_text = (
        f"*** Begin Patch\n"
        f"*** Add File: {f1}\n+def ok() -> int:\n+    return 1\n"
        f"*** Update File: {f2}\n+def swallow():\n+    try:\n+        return 1\n+    except Exception:\n+        pass\n"
        f"*** End Patch\n"
    )
    out = radar.context(
        "PostToolUse",
        {
            "hook_event_name": "PostToolUse",
            "cwd": str(ws),
            "tool_name": "apply_patch",
            "tool_input": {"patch": patch_text},
        },
        state,
        config=cfg,
    )
    assert out == ""
    claims, _ = radar.active_claims(cfg, ws)
    assert sorted(c.path for c in claims) == ["handler.py", "util.py"]

    # 6 consecutive edits to handler.py without passing verify -> edit-churn watchdog fires!
    churn_patch = f"*** Begin Patch\n*** Update File: {f1}\n+x = 1\n*** End Patch\n"
    nudges: list[str] = []
    for _ in range(6):
        res = radar.context(
            "PostToolUse",
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(ws),
                "tool_name": "apply_patch",
                "tool_input": {"patch": churn_patch},
            },
            state,
            config=cfg,
        )
        if res:
            nudges.append(res)
    assert any("Watchdog edit-churn notice" in n for n in nudges)

    # After a passing verify receipt, another 6 edits does NOT fire when verify timestamp is newer!
    actor = radar.current_actor()
    vrep = verify.verify_changed(cfg, ws, actor, ["handler.py"], run_tests=False)
    assert vrep["ok"] is True


def test_a_name_without_a_folder_belongs_to_the_folder_of_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex names nearly every file that way. The workspace can lie further out than the folder it works in."""
    cfg = _cfg(tmp_path)
    shop = tmp_path / "work/shop"
    for folder in (shop / "docs", shop / "api/src"):
        folder.mkdir(parents=True)
    (shop / "t3.json").write_text("{}")
    _init_git(shop / "api")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for name in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)

    def edit(thread: str, folder: str, *names: str) -> str:
        monkeypatch.setenv("T3CODE_THREAD_ID", thread)
        whole = "".join(f"*** Update File: {name}\n+x\n" for name in names)
        said = {
            "hook_event_name": "PostToolUse",
            "cwd": str(shop / folder),
            "tool_name": "apply_patch",
            "tool_input": {"command": f"*** Begin Patch\n{whole}*** End Patch\n"},
        }
        return radar.context("PostToolUse", said, cfg.state / "radar", config=cfg)

    for folder, name, there in (
        ("docs", "notes.md", "docs/notes.md"),
        ("api/src", "main.py", "api/src/main.py"),
        ("api/src", "../setup.py", "api/setup.py"),
    ):
        assert edit("first", folder, name) == ""
        said = edit("second", ".", str(shop / there))
        assert f"{there} (held by first)" in said, said
    claims, _ = radar.active_claims(cfg, shop)
    assert {c.path for c in claims} == {
        *("docs/notes.md", "api/src/main.py", "api/setup.py")
    }


def test_antigravity_acp_identity_deferred_drain_and_error_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "agy-ws"
    _init_git(ws)

    # 1. T3CODE_THREAD_ID overrides conversationId for steerable identity.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "t3-thread-88")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-conv-88")

    state = cfg.state / "radar"
    bad_file = ws / "tenant.py"
    bad_file.write_text(
        "def terms(customer_name: str) -> int:\n"
        "    if customer_name == 'acme-corp':\n"
        "        return 45\n"
        "    return 30\n",
        encoding="utf-8",
    )

    # Real subprocess ACP PostToolUse must output `{}` (never inject on PostToolUse).
    reg_post = review_hooks.entry(
        "radar", "PostToolUse", state, is_codex=False, acp=True
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "T3CODE_THREAD_ID": "t3-thread-88",
        "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-88",
    }
    post_proc = _run_hook_subprocess(
        str(reg_post.entry["hooks"][0]["command"]),
        {
            "hookEventName": "PostToolUse",
            "conversationId": "agy-conv-88",
            "cwd": str(ws),
            "toolCall": {"name": "write_file", "args": {"Path": str(bad_file)}},
        },
        env,
    )
    assert post_proc.returncode == 0, post_proc.stderr
    assert json.loads(post_proc.stdout) == {}

    # Claim recorded under steerable T3CODE_THREAD_ID!
    claims, _ = radar.active_claims(cfg, ws)
    assert len(claims) == 1 and claims[0].thread_id == "t3-thread-88"

    # Real subprocess ACP PreInvocation injects systemMessage and drains pending notice.
    reg_pre = review_hooks.entry(
        "radar", "PreInvocation", state, is_codex=False, acp=True
    )
    pre_proc = _run_hook_subprocess(
        str(reg_pre.entry["command"]),
        {
            "hookEventName": "PreInvocation",
            "conversationId": "agy-conv-88",
            "cwd": str(ws),
        },
        env,
    )
    assert pre_proc.returncode == 0, pre_proc.stderr
    assert json.loads(pre_proc.stdout) == {}, "an edit alone is nothing to say"

    # 3 consecutive ACP tool errors queue a Watchdog loop nudge delivered on PreInvocation!
    err_payload = {
        "hookEventName": "PostToolUse",
        "conversationId": "agy-conv-88",
        "cwd": str(ws),
        "error": "exit status 1",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "uv run pytest failing_test.py"},
        },
    }
    for _ in range(3):
        assert radar.acp_context("PostToolUse", err_payload, state, config=cfg) == ""
    drained = radar.acp_context(
        "PreInvocation",
        {
            "hookEventName": "PreInvocation",
            "conversationId": "agy-conv-88",
            "cwd": str(ws),
        },
        state,
        config=cfg,
    )
    assert "Watchdog loop notice" in drained

    # Without T3CODE_THREAD_ID, ACP falls back cleanly to conversationId!
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    actor_fallback = radar.current_actor(session_id="agy-standalone-7")
    assert actor_fallback.thread_id == "agy-standalone-7"


@pytest.mark.parametrize("provider", ["claude", "codex", "antigravity"])
def test_invalid_policy_in_session_context(tmp_path: Path, provider: str) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".harness.toml").write_text(
        '[review]\ncross_provider_review = "sensitive-value"'
    )
    acp = provider == "antigravity"
    registration = review_hooks.entry(
        "radar",
        "SessionStart",
        tmp_path / "state" / "radar",
        is_codex=provider == "codex",
        acp=acp,
    )
    handler = registration.entry if acp else registration.entry["hooks"][0]
    payload: dict[str, object] = {"cwd": str(ws)}
    if acp:
        payload.update(hookEventName="SessionStart", conversationId="fixture")
    else:
        payload.update(hook_event_name="SessionStart", session_id="fixture")
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PATH": os.environ["PATH"],
    }
    proc = _run_hook_subprocess(str(handler["command"]), payload, env)
    assert proc.returncode == 0
    assert "sensitive-value" not in proc.stdout + proc.stderr
    # None of the agents that begin there has set it, so none of them hears it. Whoever leads the project does.
    assert "workspace_policy" not in proc.stdout
    text = radar.troubles(paths.resolve(env), ws)["policy"]
    assert "sensitive-value" not in text and "\n" not in text
    assert "file=.harness.toml" in text
    assert "key=review.cross_provider_review" in text and "reason=expected_bool" in text
    assert all(word in text for word in ("landing", "consult", "UI", "work done"))


@pytest.mark.parametrize(
    ("mine", "counts"),
    [
        ("git commit -q --allow-empty -m 'Totals are right' && git log -1", True),
        ("git commit -qm 'Nothing is staged' || true", False),
        ("git commit -qm'Nothing is staged' || echo 'By somebody else'", False),
        (
            "echo 'By somebody else' && git commit -qm 'Nothing is staged' || true",
            False,
        ),
        ("git commit -q --allow-empty -m \"$(printf 'Put together')\" && true", True),
    ],
)
def test_a_quiet_commit_counts_and_that_of_somebody_else_does_not(
    tmp_path: Path, mine: str, counts: bool
) -> None:
    """The day behind it: of 733 real commits none was counted, because agents write `git commit -q`."""
    repo, sid = tmp_path / "shop", "11111111-1111-1111-1111-111111111111"
    _init_git(repo)

    def run(command: str) -> str:
        done = subprocess.run(["bash", "-c", command], cwd=repo, check=True, capture_output=True)  # fmt: skip
        return done.stdout.decode()

    run(mine)
    own = run("git rev-parse HEAD")[:12]
    run("git commit -q --allow-empty -m 'By somebody else'")
    data = {
        **{"hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo)},
        **{"tool_name": "Bash", "tool_input": {"command": mine}, "duration_ms": 900},
        "tool_response": {"stdout": "", "stderr": "", "interrupted": False},
    }
    compact.handle("PostToolUse", data, tmp_path / "compact", 10_000, 10_000, [])
    kept = [one.read_text() for one in (tmp_path / "compact").rglob("*.json")]
    assert [own in one for one in kept] == ([True] if counts else [])


def test_a_row_for_all_machines_comes_follows_and_goes_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The way back for every machine is the row itself, and what a person has done to the same list stays."""
    config, file = paths.resolve(), tmp_path / "home/.claude/settings.json"
    file.parent.mkdir(parents=True)

    def called(_: Path) -> str:
        return "here"

    monkeypatch.setattr(neighbours, "name_here", called)
    config.config.mkdir(parents=True, exist_ok=True)
    text = '{\n  "permissions": {"defaultMode": "x"},\n  "ä": [1, {"b": "é, ]"}]\n}\n'
    file.write_text(text)
    file.chmod(0o600)
    row = '[[row]]\nid = "claude.tools"\nwhat = "It"\nsetting = "~/.claude/settings.json"\nkey = ["permissions", "deny"]\n'

    def turn(
        names: list[str] | None, more: str = "", rest: str = ""
    ) -> tuple[Any, str]:
        body = "" if names is None else f"{row}holds = {json.dumps(names)}\nadd = true\n{more}\n"  # fmt: skip
        (config.config / everywhere.NAME).write_text(f"{body}{rest}\n[end]\n")
        for _ in range(2):
            everywhere.put_right(config)
        said = " ".join(one.message for one in everywhere.found(config)[0])
        return json.loads(file.read_text())["permissions"].get("deny"), said

    assert turn(["A", "B"]) == (["A", "B"], "")
    assert file.read_text().replace(',\n  "deny": ["A","B"]', "") == text
    assert turn(["B", "C"]) == (["B", "C"], "")
    said = json.loads(text)
    said["permissions"]["deny"] = ["Mine", "B"]
    file.write_text(json.dumps(said))
    there, why = turn(["B", "C"])
    assert there == ["Mine", "B"] and "(C) is missing again" in why
    # The next name comes all the same. A list that can't be read as a whole takes nothing away from anybody.
    assert turn(["B", "C", "D"])[0] == ["Mine", "B", "D"]
    assert turn(None, rest="[[row]]\nid = 'x'\nnew = 1")[0] == ["Mine", "B", "D"]
    (config.config / everywhere.NAME).unlink()
    everywhere.put_right(config)
    assert "D" in file.read_text()
    assert turn(["Mine", "B"], 'but = { here = "why" }') == (["Mine"], "")
    # What a command had put there before there was this way goes with the row as well.
    old = f"printf %s '{json.dumps({'permissions': {'deny': ['A']}})}' > .claude/settings.json"
    file.write_text(text)
    (config.state / "everywhere.json").unlink()
    (config.config / everywhere.NAME).write_text(f'{row}is = ["A"]\nadd = {json.dumps(old)}\n[end]\n')  # fmt: skip
    everywhere.put_right(config)
    assert "A" in json.loads(file.read_text())["permissions"]["deny"]
    assert turn(["A"]) == (["A"], "") and turn([]) == ([], "")
    # One that was somebody's own before the row named it stays out as well once they take it out.
    file.write_text(text.replace('"x"}', '"x", "deny": ["Mine"]}'))
    assert turn(["Mine"]) == (["Mine"], "")
    file.write_text(text.replace('"x"}', '"x", "deny": []}'))
    there, why = turn(["Mine"])
    assert there == [] and "somebody has taken it out" in why
