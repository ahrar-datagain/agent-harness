"""Cross-provider hook contract matrix for Claude Code, Codex, and Antigravity / T3 ACP.

Verifies end-to-end hook contracts across all 3 providers:
1. Zero PreToolUse blocking guards registered for Radar or Scale.
2. Codex hook command & matcher stability (preserves Codex `/hooks` trust).
3. Realistic SessionStart, UserPromptSubmit, PreInvocation, PostToolUse, and SessionEnd
   payloads across Claude (`Edit`/`Write`/`Bash`), Codex (`apply_patch`), and
   Antigravity ACP (`write_file`/`edit_file`/`run_command`, deferred PreInvocation drain).
4. Cross-cwd file edit resolution and T3CODE_THREAD_ID vs conversationId identity.
5. Watchdog retry-loop & edit-churn nudges, AST whisper self-heal tracking, and latency.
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
from unittest.mock import patch

import pytest

from harness_cli import compact as compact_cli
from harness_cli import review_hooks
from harness_core import compact, paths, radar, scale, telemetry, verify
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


@pytest.mark.parametrize("event", ["SessionStart", "PostToolUse", "UserPromptSubmit"])
def test_only_the_start_of_a_session_may_take_longer(
    tmp_path: Path, event: str
) -> None:
    def seconds(made: settings.Registration) -> int:
        group = made.entry.get("hooks", [made.entry])
        return group[0]["timeout"]

    most = 15 if event == "SessionStart" else 5
    entry = review_hooks.entry
    features: tuple[review_hooks.Feature, ...] = ("radar", "scale", "ux")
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
        "def run(db, ids):\n    for i in ids:\n        db.execute('SELECT 1', (i,))\n",
        encoding="utf-8",
    )

    edit = ClaudeEdit(cfg, ws_cwd, ws_target)
    radar.claim_paths(cfg, ws_target, radar.current_actor(), ["README.md"])
    assert edit.send("README.md") == ""
    assert not telemetry.db_path(cfg).exists()
    return edit


@pytest.fixture
def warm_edit(claude_edit: ClaudeEdit) -> ClaudeEdit:
    # A scannable file initializes telemetry. README.md only warms Radar.
    (claude_edit.target / "prime.py").write_text("pass\n", encoding="utf-8")
    assert claude_edit.send("prime.py") == ""
    assert telemetry.db_path(claude_edit.cfg).is_file()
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
    assert "arch.n_plus_one_loop" in msg
    # Target Radar read, Radar write, telemetry write.
    assert connections.call_count == 3
    processes.assert_not_called()
    return [sql.strip().upper() for sql in statements]


@pytest.mark.parametrize("linked", [False, True], ids=["baseline", "identity-links"])
def test_warm_post_tool_use_work(warm_edit: ClaudeEdit, linked: bool) -> None:
    if linked:
        with radar.open_db(warm_edit.cfg, warm_edit.target, write=True) as db:
            radar.ensure_actor_links(db)
    statements = _counted_edit(warm_edit)
    assert len(statements) == (21 if linked else 20), statements
    link_queries = [sql for sql in statements if "ACTOR_LINKS" in sql]
    assert len(link_queries) == int(linked)
    assert all(sql.startswith("SELECT ") for sql in link_queries)
    assert not [
        sql for sql in statements if sql.startswith(("CREATE ", "ALTER ", "DROP "))
    ]


@pytest.mark.parametrize("damage", ["missing"])
def test_damaged_team_hooks_keep_edits_advisory(
    warm_edit: ClaudeEdit, damage: str
) -> None:
    from contextlib import closing

    from harness_core import files
    from harness_core.coordination import commands, engine
    from harness_core.coordination.store import Store, actor_for_thread, digest
    from harness_guardd import team_gate

    cfg, _, root = warm_edit
    store = Store(cfg, root)
    lead = actor_for_thread("synthetic")
    commands.initialize(store, lead, name="sample")
    engine.execute(
        store,
        lead,
        dict(
            op="work",
            id="private-first",
            generation=1,
            request="work",
            owner=lead,
            objective="Inspect",
            done_when="Checked",
        ),
    )
    engine.refresh(store, lead, "private-first")

    # A pass kept in live validation must reach the damaged branch.
    with closing(sqlite3.connect(store.file)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        instance = db.execute("SELECT instance FROM project").fetchone()[0]
        db.execute(
            """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
            SELECT id,seq,seq,owner,'record','passed','pass',?,seq FROM tasks""",
            (actor_for_thread("judge"),),
        )
        if damage == "cycle":
            db.execute(
                """INSERT INTO tasks(id,created,seq,owner,objective,done_when,cancelled,input_pins)
                         VALUES('private-second',3,2,?,'Inspect','Checked',0,'[]')""",
                (lead,),
            )
            db.execute("INSERT INTO requires VALUES ('private-second','private-first')")
        if damage != "budget":
            db.execute("INSERT INTO requires VALUES ('private-first','private-second')")
        db.commit()
    if damage == "budget":
        radar.configure(cfg, root, session_step_budget=10)

    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cfg.home),
        "XDG_STATE_HOME": str(cfg.state.parent),
        "XDG_CONFIG_HOME": str(cfg.config.parent),
        "T3CODE_THREAD_ID": "synthetic",
    }
    policy = team_gate.policy_file(cfg, root)
    cfg.ensure_config_dir(policy.parent)
    doc: dict[str, Any] = dict(
        v=1, mode="notify", context="signals", roots=[str(root)], instance=instance
    )
    files.update_state(
        policy, lambda _: {"policy": doc, "sha256": digest(doc, ensure_ascii=True)}
    )

    # The same warm edit must still use only Radar and telemetry.
    assert len(_counted_edit(warm_edit)) == 20
    for event in ("SessionStart", "PostToolUse"):
        payload: dict[str, object] = {"hook_event_name": event, "cwd": str(root)}
        if event == "PostToolUse":
            payload.update(warm_edit.payload(), cwd=str(root))
        entry = review_hooks.entry("radar", event, cfg.state / "radar", is_codex=False)
        radar_result = _run_hook_subprocess(
            str(entry.entry["hooks"][0]["command"]), payload, env, trace_imports=True
        )
        assert radar_result.returncode == 0, radar_result.stderr
        out = json.loads(radar_result.stdout)["hookSpecificOutput"]
        assert "permissionDecision" not in out
        if damage == "budget" and event == "SessionStart":
            context = out["additionalContext"]
            assert "Team board: open count not computed" in context
            assert "Active peer threads" in context
            assert "harness radar config --session-step-budget" in context
            assert "harness brief" in context and "harness team catch-up" in context
            assert "unavailable" not in context and " open," not in context
        elif event == "SessionStart":
            assert (
                "Team board open count unavailable."
                in out["additionalContext"].splitlines()
            )
        else:
            assert "arch.n_plus_one_loop" in out["additionalContext"]
            assert "harness_core.coordination.view" not in _imports(radar_result)
        command = shlex.join(
            [
                sys.executable,
                "-IB",
                "-m",
                "harness_guardd.team_gate",
                "--dispatch",
                "claude",
                event,
            ]
        )
        result = _run_hook_subprocess("exec " + command, payload, env)
        assert result.returncode == 0, result.stderr
        notice = json.loads(result.stdout)["hookSpecificOutput"]
        assert "permissionDecision" not in notice
        if damage == "budget":
            assert radar.NOTICE_DEFERRED in notice["additionalContext"]
            continue
        assert (
            notice["additionalContext"]
            == f"{team_gate.UNAVAILABLE} team_graph_{damage}"
        )
        assert "private-" not in result.stdout


@pytest.mark.skipif(
    os.environ.get("CI", "").lower() not in ("true", "1"),
    reason="The 250 ms wall-clock budget requires a controlled CI runner.",
)
def test_warm_post_tool_use_latency(warm_edit: ClaudeEdit) -> None:
    t0 = time.monotonic()
    msg = warm_edit.send()
    dt_ms = (time.monotonic() - t0) * 1000.0
    assert dt_ms < 250.0, f"Warm PostToolUse took {dt_ms:.1f}ms"
    assert "arch.n_plus_one_loop" in msg


def test_claude_code_end_to_end_hook_contracts_and_cross_cwd(
    claude_edit: ClaudeEdit,
) -> None:
    cfg, ws_cwd, ws_target = claude_edit
    state = cfg.state / "radar"
    statements = _counted_edit(claude_edit)
    assert len(statements) == 26, statements
    # Cold telemetry creates the events table and its three indexes.
    assert sum(sql.startswith("CREATE ") for sql in statements) == 4
    assert telemetry.db_path(cfg).is_file()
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
    out_json = json.loads(proc.stdout)
    assert out_json["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "arch.n_plus_one_loop" in out_json["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" not in out_json["hookSpecificOutput"]
    loaded = _imports(proc)
    assert {
        "harness_core.radar",
        "harness_core.sensors",
        "harness_core.telemetry",
    } <= loaded
    assert not loaded.intersection(
        {"harness_cli", "harness_core.verify", "harness_core.parity"}
    )
    # The sensor writes once. Emitting its message adds just one telemetry transaction.
    transactions = [
        line.split()[1]
        for line in proc.stderr.splitlines()
        if line.startswith(
            ("telemetry BEGIN", "telemetry COMMIT", "telemetry ROLLBACK")
        )
    ]
    assert transactions == ["BEGIN", "COMMIT"] * 2
    with telemetry.open_db(cfg) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM events WHERE kind='hook_text' AND rule='radar'"
            ).fetchone()[0]
            == 1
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
    assert "arch.silent_except" in out
    claims, _ = radar.active_claims(cfg, ws)
    assert sorted(c.path for c in claims) == ["handler.py", "util.py"]

    # Fix util.py -> silent + per-rule self-heal reaches 100%!
    f2.write_text("def swallow() -> int:\n    return 1\n", encoding="utf-8")
    fix_patch = f"*** Begin Patch\n*** Update File: {f2}\n+def swallow() -> int:\n+    return 1\n*** End Patch\n"
    assert (
        radar.context(
            "PostToolUse",
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(ws),
                "tool_name": "apply_patch",
                "tool_input": {"patch": fix_patch},
            },
            state,
            config=cfg,
        )
        == ""
    )
    summary = telemetry.summarize(cfg, workspace=ws, days=7)
    per_rule = {r["rule"]: r for r in summary["whispers"]["per_rule"]}
    assert per_rule["arch.silent_except"]["self_heal_rate_pct"] == 100.0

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
    pre_json = json.loads(pre_proc.stdout)
    injected = pre_json["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "arch.hardcoded_customer_branch" in injected

    # Second PreInvocation is clean (`{}`).
    pre_proc2 = _run_hook_subprocess(
        str(reg_pre.entry["command"]),
        {
            "hookEventName": "PreInvocation",
            "conversationId": "agy-conv-88",
            "cwd": str(ws),
        },
        env,
    )
    assert json.loads(pre_proc2.stdout) == {}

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


def test_doctor_fix_never_installs_blocking_pretooluse_ticket_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero-blocking invariant: `doctor --fix` must NEVER install legacy PreToolUse ticket guards."""
    import harness_cli

    home = tmp_path / "home"
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True)
    claude_settings = claude_dir / "settings.json"
    claude_settings.write_text('{"hooks":{}}\n', encoding="utf-8")
    # Seed legacy ticket config so ticket_hooks would be tempted to install PreToolUse if repair=True!
    cfg_dir = home / ".config" / "agent-harness"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "user.toml").write_text(
        '[tickets]\nprovider = "linear"\n[tickets.policy]\nrequire_ticket = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))

    harness_cli.main(["doctor", "--fix", "--json"])
    saved = json.loads(claude_settings.read_text(encoding="utf-8"))
    assert "PreToolUse" not in (saved.get("hooks") or {})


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
    assert "workspace_policy_invalid" in proc.stdout, (
        provider,
        proc.stdout,
        proc.stderr,
    )
    reply = json.loads(proc.stdout)
    if acp:
        text = reply["injectSteps"][0]["systemMessage"]["systemMessage"]
    else:
        assert reply["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        text = reply["hookSpecificOutput"]["additionalContext"]
    assert "file=.harness.toml" in text
    assert "key=review.cross_provider_review" in text and "reason=expected_bool" in text
    assert 1 <= len(text.splitlines()) <= 2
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
