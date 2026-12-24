"""Private names are a workspace decision. Secret rules remain mandatory."""

import json
import subprocess
from pathlib import Path

import pytest

import harness_cli
from harness_core import paths

NAME = "Quasarpetal"
ALLOW = '[leak]\nprivate_names = "allow"\n'
SUMMARY = "leak private_names=allow allowed_matches="


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Tester",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in (
        "HOME",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv("CODEX_THREAD_ID", "test-policy")
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    deny = paths.resolve().leak_denylist
    deny.parent.mkdir(parents=True)
    deny.write_text(f"{NAME}\nre:protected[0-9]+\n")
    root = tmp_path / "workspace" / "api"
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Tester")
    git(root, "config", "user.email", "test@example.com")
    (root / "note.txt").write_text("ordinary\n")
    git(root, "add", "--", "note.txt")
    git(root, "commit", "-qm", "base")
    (root / "note.txt").write_text(NAME + "\n")
    return root


def test_private_names_are_scoped(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["land-check", "--workspace", str(repo), "note.txt", "--json"]
    assert harness_cli.main(args) == 3
    assert (
        json.loads(capsys.readouterr().out)["leak_hits"][0]["pattern"] == "denylist:L1"
    )
    config = repo / ".harness.toml"
    config.write_text(ALLOW)
    assert harness_cli.main(args) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["leak_hits"] == []
    assert out.err == SUMMARY + "1\n"
    config.unlink()
    assert harness_cli.main(args) == 3


@pytest.mark.parametrize(
    "config", ["", "[leak]", '[leak]\nprivate_names="block"', "[review]"]
)
def test_missing_or_block(
    repo: Path, capsys: pytest.CaptureFixture[str], config: str
) -> None:
    (repo / ".harness.toml").write_text(config)
    assert (
        harness_cli.main(["land", "check", "--workspace", str(repo), "note.txt"]) == 3
    )
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("config", "field"),
    [
        ('[leak]\nprivate_names = "hidden-unsafe"', "key=leak.private_names"),
        ("[leak]\nprivate_names = true", "key=leak.private_names"),
        ("[leak]\nprivate_names = []", "key=leak.private_names"),
        ("leak = 1", "key=leak"),
        (ALLOW + "secrets = false", "key=leak.secrets"),
        (ALLOW + "[hidden-unsafe", "line=3"),
    ],
)
def test_bad_policy_is_value_free(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config: str,
    field: str,
) -> None:
    monkeypatch.chdir(repo)
    (repo / ".harness.toml").write_text(config)
    for args in (
        ["land-check", "--workspace", str(repo), "note.txt"],
        ["leak", "scan", "--tree"],
    ):
        assert harness_cli.main(args) == 1
        out = capsys.readouterr()
        assert "file=.harness.toml" in out.err and field in out.err
        assert "hidden-unsafe" not in out.err and not out.out


def test_unreadable_or_linked_policy_is_not_absent(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = repo / ".harness.toml"
    config.symlink_to("missing")
    assert harness_cli.main(["land-check", "--workspace", str(repo), "note.txt"]) == 1
    assert "workspace_policy_unreadable" in capsys.readouterr().err
    config.unlink()
    config.write_bytes(b"[leak]\n\xff")
    assert harness_cli.main(["land-check", "--workspace", str(repo), "note.txt"]) == 1
    assert "line=2" in capsys.readouterr().err


def test_only_literal_hits_are_allowed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / ".harness.toml").write_text(ALLOW)
    token = "gh" + "p_" + "abcXYZ123" * 4
    paths.resolve().leak_denylist.write_text(f"{NAME}\nre:protected[0-9]+\n{token}\n")
    args = ["land", "check", "--workspace", str(repo), "note.txt", "--json"]
    (repo / "note.txt").write_text(f"{NAME}\nprotected12\n{token}\n")
    assert harness_cli.main(args) == 3
    out = capsys.readouterr()
    assert out.err == SUMMARY + "2\n"
    assert {hit["pattern"] for hit in json.loads(out.out)["leak_hits"]} == {
        "denylist:L2",
        "token.github",
    }
    assert NAME not in out.out and token not in out.out
    (repo / "note.txt").write_text("ordinary")
    assert harness_cli.main(args) == 0
    assert capsys.readouterr().err == SUMMARY + "0\n"


def test_linked_folder_and_child(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import workspace_policy

    policy = repo.parent / ".harness.toml"
    policy.write_text(ALLOW)
    sibling = repo.parent / "ui"
    sibling.mkdir()
    git(sibling, "init", "-q", "-b", "main")
    git(sibling, "commit", "-qm", "base", "--allow-empty")
    task = tmp_path / "linked" / "task"
    task.mkdir(parents=True)
    for root in (repo, sibling):
        git(root, "worktree", "add", "--detach", str(task / root.name))
    child = task / repo.name
    (child / "src" / "nested").mkdir(parents=True)
    (child / "note.txt").write_text(NAME)
    (sibling / ".harness.toml").write_text("[leak]\nprivate_names='block'")
    for ws in (task, child, child / "src" / "nested", repo):
        assert workspace_policy.discover_policy(ws) == policy
        assert workspace_policy.load_section(ws, "leak") == {"private_names": "allow"}
    for ws, rel in ((task, "api/note.txt"), (child, "note.txt")):
        assert harness_cli.main(["land-check", "--workspace", str(ws), rel]) == 0
        assert capsys.readouterr().err == SUMMARY + "1\n"

    # Neither a task mirror nor the incoming branch can opt in for its owner.
    policy.unlink()
    for ws, rel in ((task, "api/note.txt"), (child, "note.txt")):
        (ws / ".harness.toml").write_text(ALLOW)
        assert harness_cli.main(["land-check", "--workspace", str(ws), rel]) == 3
        out = capsys.readouterr()
        assert "workspace_policy_shadowed" in out.err and SUMMARY not in out.err
        assert "denylist:L1" in out.out


def test_landing_uses_destination_policy(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repo, "switch", "-qc", "candidate")
    config = repo / ".harness.toml"
    config.write_text(ALLOW)
    git(repo, "add", "--", "note.txt", ".harness.toml")
    git(repo, "commit", "-qm", "candidate")
    git(repo, "switch", "-q", "main")
    args = ["land", "candidate", "--into", "main", "--workspace", str(repo), "--json"]
    assert harness_cli.main(args) == 3
    assert json.loads(capsys.readouterr().out)["leak_hits"]
    config.write_text(ALLOW)
    assert harness_cli.main(args) == 0
    out = capsys.readouterr()
    assert out.err == SUMMARY + "1\n"
    assert not json.loads(out.out)["applied"]


@pytest.mark.usefixtures("review_catalog")
def test_consult_and_work(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / ".harness.toml").write_text(ALLOW)
    scope = ["--workspace", str(repo), "--json"]
    assert harness_cli.main(["consult", *scope, "note.txt", "--context", NAME]) == 0
    out = capsys.readouterr()
    packet = json.loads(out.out)
    assert packet["delegate_task"]["task"] and packet["dispatch_id"]
    assert len(out.err.splitlines()) == 1 and int(out.err.removeprefix(SUMMARY)) >= 2
    assert (
        harness_cli.main(
            ["work", "start", *scope, "--offline", "--files", "note.txt", NAME]
        )
        == 0
    )
    out = capsys.readouterr()
    wid = json.loads(out.out)["item"]["id"]
    assert out.err == SUMMARY + "1\n"
    for action, opts in (("submit", ["--no-comment"]), ("handoff", [])):
        assert harness_cli.main(["work", action, *scope, wid, *opts]) == 0
        out = capsys.readouterr()
        assert json.loads(out.out)["ok"]
        assert int(out.err.removeprefix(SUMMARY)) > 0


def test_product_scan_and_protected_boundaries(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core.leak import registration
    from harness_core.leak.repository import Repository

    monkeypatch.chdir(repo)
    config = repo / ".harness.toml"
    config.write_text(ALLOW)
    git(repo, "add", "--", "note.txt")
    args = ["leak", "scan", "--staged"]
    for _ in range(2):  # Cold and warm cache both count name-bearing blobs.
        assert harness_cli.main(args) == 0
        assert capsys.readouterr().err == SUMMARY + "1\n"
    config.unlink()
    assert harness_cli.main(args) == 3
    assert "denylist:L1" in capsys.readouterr().out
    config.write_text(ALLOW)
    for path in (
        "packages/harness-cli/pyproject.toml",
        "packages/harness-core/pyproject.toml",
        "skills/manifest.json",
    ):
        (repo / path).parent.mkdir(parents=True)
        (repo / path).touch()
    assert harness_cli.main(args) == 3
    assert not capsys.readouterr().err
    (repo / "skills/manifest.json").unlink()
    registered = Repository.current()
    registration.private(registered).mkdir(mode=0o700, exist_ok=True)
    registration.save(registered, registration.State())
    assert harness_cli.main(args) == 3
    assert not capsys.readouterr().err
    assert harness_cli.main(["leak", "_hook", "commit-msg", "note.txt"]) == 3
    assert not capsys.readouterr().err


@pytest.mark.parametrize("size", [1, 1000])
def test_constant_policy_reads(repo: Path, size: int) -> None:
    import sqlite3
    import tomllib
    from unittest.mock import patch

    from harness_cli import private_list
    from harness_core import leak

    (repo / ".harness.toml").write_text(ALLOW)
    inputs = [f"file-{i}" for i in range(size)]
    for rel in inputs:
        (repo / rel).write_text(NAME)
    with (
        patch.object(tomllib, "load", wraps=tomllib.load) as policy,
        patch.object(leak.Denylist, "load", wraps=leak.Denylist.load) as private,
        patch.object(sqlite3, "connect", side_effect=AssertionError) as sql,
        patch.object(subprocess, "Popen", side_effect=AssertionError) as external,
    ):
        scan = private_list.WorkspaceScan()
        rules = scan.ruleset(repo)
        assert leak.scan_tree(rules, repo, paths=inputs).ok
        assert scan.allowed_matches == size
        assert leak.scan_text(rules, (NAME + "\n") * size).ok
        assert scan.allowed_matches == size * 2
        assert policy.call_count == private.call_count == 1
        assert sql.call_count == external.call_count == 0


def test_sibling_isolation_and_cache_key(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from harness_cli import private_list
    from harness_core import leak

    other = repo.parent / "other"
    other.mkdir()
    git(other, "init", "-q")
    (repo / ".harness.toml").write_text(ALLOW)
    monkeypatch.chdir(repo)
    baseline = leak.Ruleset.local(leak.Denylist.load(paths.resolve().leak_denylist))

    def check(root: Path) -> tuple[bool, int | None, bool]:
        scan = private_list.WorkspaceScan()
        rules = scan.ruleset(root)
        result = leak.scan_text(rules, NAME)
        return result.ok, scan.allowed_matches, rules.hash == baseline.hash

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(check, [repo, other])) == [
            (True, 1, False),
            (False, None, True),
        ]


def test_queued_work_rechecks_policy(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import patch

    from harness_core import colophon_tickets as tickets

    policy = repo / ".harness.toml"
    policy.write_text(ALLOW)
    args = ["work", "--workspace", str(repo), "--json", "--project", "DEMO"]
    assert harness_cli.main([*args, "start", "--offline", NAME]) == 0
    assert capsys.readouterr().err == SUMMARY + "1\n"
    online = tickets.ColophonStatus(True, True, True, workspace_id="demo")
    with (
        patch.object(tickets, "whoami", return_value=online),
        patch.object(tickets, "list_projects", return_value=[]),
        patch.object(tickets, "list_issues", return_value=[]),
        patch.object(
            tickets,
            "_run_colophon",
            return_value=subprocess.CompletedProcess(["colophon"], 0, stdout="DEMO-1"),
        ) as send,
    ):
        policy.unlink()
        assert harness_cli.main([*args, "sync"]) == 3
        assert "leak" in capsys.readouterr().out
        send.assert_not_called()
        policy.write_text(ALLOW)
        assert harness_cli.main([*args, "sync"]) == 0
        assert capsys.readouterr().err == SUMMARY + "1\n"
        assert harness_cli.main([*args, "sync"]) == 0
        assert capsys.readouterr().err == SUMMARY + "0\n"
        # The ticket, once, and who works on it.
        sent = [one.args[0][:2] for one in send.call_args_list]
        assert sent == [["issue", "create"], ["issue", "edit"]]


def _range_candidate(repo: Path, value: str = NAME) -> None:
    git(repo, "switch", "-qc", "candidate")
    (repo / "note.txt").write_text(value + "\n")
    git(repo, "add", "--", "note.txt")
    git(repo, "commit", "-qm", "candidate")
    git(repo, "switch", "-q", "main")


@pytest.mark.parametrize(
    "kind", ["product", "registered", "strict", "note", "blocked", "approved"]
)
def test_range_policy_matches_cli_and_default_api(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    from harness_core import land, radar
    from harness_core.leak import registration
    from harness_core.leak.repository import Repository

    monkeypatch.chdir(repo)
    _range_candidate(
        repo,
        ":".join(("thread", "delegated-task", "example")) if kind == "note" else NAME,
    )
    if kind in {"product", "registered", "strict"}:
        (repo / ".harness.toml").write_text(ALLOW)
    current = Repository.current()
    if kind in {"registered", "strict", "approved"}:
        registration.private(current).mkdir(mode=0o700, exist_ok=True)
        registration.save(current, registration.State(strict=kind == "strict"))
    args = ["leak", "scan", "--range", "main..candidate"]
    if kind == "approved":
        assert harness_cli.main(args) == 3
        capsys.readouterr()
        previous = registration.load(current)
        assert previous and len(previous.approvals) == 1
        next(iter(previous.approvals.values())).approved = True
        registration.save(current, previous)

    expected = 0 if kind in {"product", "note", "approved"} else 3
    for cmd in (args, ["land", "candidate", "--into", "main", "--json"]):
        assert harness_cli.main(cmd) == expected
        out = capsys.readouterr()
        assert (SUMMARY in out.err) == (kind == "product")
        assert NAME not in out.err
    result = land.land_branch(
        paths.resolve(), repo, radar.current_actor(), "candidate", into_ref="main"
    )
    assert result["ok"] is (expected == 0)
    assert bool(result["leak_hits"]) is (expected == 3)


@pytest.mark.parametrize("strict", [True, False])
def test_range_invalid_protected_policy_precedes_scan_but_not_installed_hook(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    strict: bool,
) -> None:
    from unittest.mock import patch

    from harness_core.leak import registration
    from harness_core.leak.repository import Repository

    monkeypatch.chdir(repo)
    _range_candidate(repo, "ordinary content")
    current = Repository.current()
    registration.private(current).mkdir(mode=0o700, exist_ok=True)
    state = registration.State(strict=strict)
    state.identity = state.identity_token(current.identity())
    registration.save(current, state)
    (repo / ".harness.toml").write_text('[leak]\nprivate_names="bad-value"')
    with patch.object(
        Repository, "commit_range", side_effect=AssertionError
    ) as inspect:
        for cmd in (
            ["leak", "scan", "--range", "main..candidate"],
            ["land", "candidate", "--into", "main", "--json"],
        ):
            assert harness_cli.main(cmd) == 1
            err = capsys.readouterr().err
            assert "key=leak.private_names" in err and "bad-value" not in err
        inspect.assert_not_called()
    assert harness_cli.main(["leak", "_hook", "commit-msg", "note.txt"]) == 0
    assert "workspace_policy" not in capsys.readouterr().err


@pytest.mark.parametrize("configured", [True, False])
def test_range_api_explicit_checks_only_add_protection(
    repo: Path, configured: bool
) -> None:
    from harness_core import land, leak, radar

    value = NAME if configured else "Supplementaryliteral"
    _range_candidate(repo, value)
    extra = leak.Denylist.empty() if configured else leak.Denylist.parse(value)
    result = land.land_branch(
        paths.resolve(),
        repo,
        radar.current_actor(),
        "candidate",
        into_ref="main",
        ruleset=leak.Ruleset.local(extra),
    )
    assert not result["ok"] and result["leak_hits"][0]["pattern"] == "denylist:L1"
