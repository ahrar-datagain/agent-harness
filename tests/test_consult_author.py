"""Current-thread observation is bounded, labelled, and confined to review decisions."""

import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import consult, radar, t3_runs, workspace_policy


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key in (
        "HARNESS_AUTHOR_MODEL",
        "T3CODE_MODEL",
        "ANTIGRAVITY_MODEL",
        "CODEX_MODEL",
        "CLAUDE_MODEL",
        "ANTHROPIC_MODEL",
        "OPENAI_MODEL",
        "GEMINI_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread:synthetic")
    monkeypatch.setenv("CODEX_THREAD_ID", "native")
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path / "t3"


def fake_host(host: Path, body: str) -> None:
    host.write_text(
        f"#!{sys.executable}\nimport sys\nassert sys.argv[1:]==['thread','configure','thread:synthetic','--json']\n"
        + body
    )
    host.chmod(0o700)


@pytest.mark.parametrize("size", [1, 1000])
def test_command_cache_keeps_only_this_operation(
    host: Path, size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        patch.object(
            t3_runs,
            "model_at",
            return_value=t3_runs.ModelAt("codex", "gpt-observed", "executed"),
        ) as read,
        patch("subprocess.Popen", side_effect=AssertionError),
    ):
        with workspace_policy.command_scope():
            for _ in range(size):
                assert consult.decision_author_model("codex") == (
                    "gpt-observed",
                    "executed",
                )
            assert read.call_count == 1 and read.call_args.args[0] == "thread:synthetic"
            assert consult.decision_author_model("claudeAgent") == (
                "unknown",
                "unknown",
            )
            assert read.call_count == 1
            monkeypatch.setenv("T3CODE_THREAD_ID", "thread:other")
            assert consult.decision_author_model("codex") == (
                "gpt-observed",
                "executed",
            )
            assert read.call_count == 2
        read.return_value = t3_runs.ModelAt("codex", "gpt-switched", "declared")
        with workspace_policy.command_scope():
            assert consult.decision_author_model("codex") == (
                "gpt-switched",
                "declared",
            )
            assert read.call_count == 3


def test_fast_paths_do_not_access_host(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        patch.object(t3_runs, "model_at", side_effect=AssertionError),
        patch("subprocess.Popen", side_effect=AssertionError),
    ):
        assert consult.detect_author_model() == ""
        assert consult.decision_author_model("codex", explicit="unknown") == (
            "unknown",
            "unknown",
        )
        monkeypatch.setenv("HARNESS_AUTHOR_MODEL", "gpt-env")
        assert consult.decision_author_model("codex", explicit="gpt-flag") == (
            "gpt-flag",
            "declared",
        )
        assert consult.decision_author_model("codex") == ("gpt-env", "declared")
        monkeypatch.delenv("HARNESS_AUTHOR_MODEL")
        monkeypatch.delenv("T3CODE_THREAD_ID")
        assert consult.decision_author_model("codex") == ("unknown", "unknown")


def test_landing_advice_never_needs_run_reader(
    host: Path, review_catalog: Path, tmp_path: Path
) -> None:
    with patch.object(t3_runs, "model_at", side_effect=AssertionError):
        result, _ = consult.reviewer_suggestion(
            tmp_path, radar.Actor("thread:synthetic", "codex", True), ["a.py"]
        )
        assert result and result["author_model_source"] == "unknown"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"instanceId": "codex", "model": "gpt-declared"},
            ("gpt-declared", "declared"),
        ),
        (
            {"instanceId": "claudeAgent", "model": "claude-other"},
            ("unknown", "unknown"),
        ),
        ({"instanceId": "codex", "model": "bad input"}, ("unknown", "unknown")),
        ({"model": "gpt-missing-instance"}, ("unknown", "unknown")),
        ([], ("unknown", "unknown")),
    ],
)
def test_configure_is_read_only_and_negative_results_are_cached(
    host: Path, payload: object, expected: tuple[str, str]
) -> None:
    fake_host(host, f"print({json.dumps(payload)!r})")
    with (
        patch.object(t3_runs, "model_at", return_value=None) as read,
        workspace_policy.command_scope(),
    ):
        assert consult.decision_author_model("codex") == expected
        host.unlink()
        assert consult.decision_author_model("codex") == expected
        read.assert_called_once()


@pytest.mark.parametrize(
    "body", ["print('bad-json')", "sys.exit(1)", "import time; time.sleep(20)"]
)
def test_failed_host_returns_unknown_within_deadline(
    host: Path, body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_host(host, body)
    monkeypatch.setattr(consult, "AUTHOR_LOOKUP_SECONDS", 0.5)
    begin = time.monotonic()
    with patch.object(t3_runs, "model_at", return_value=None):
        assert consult.decision_author_model("codex") == ("unknown", "unknown")
    assert time.monotonic() - begin < 6


def test_decision_returns_model_source(
    host: Path, review_catalog: Path, tmp_path: Path
) -> None:
    with patch.object(
        t3_runs,
        "model_at",
        return_value=t3_runs.ModelAt("codex", "gpt-observed", "executed"),
    ):
        result = consult.pick_reviewer_target(tmp_path, author_provider="codex")
    assert (
        result["author_model"] == "gpt-observed"
        and result["author_model_source"] == "executed"
    )
