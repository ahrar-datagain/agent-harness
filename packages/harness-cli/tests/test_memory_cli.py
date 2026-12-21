"""`harness memory find` and `status` end to end, in an isolated home. Every note is synthetic."""

import json
import os
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core.memory import notes, policy, stores

NOTE = """---
name: {name}
description: {description}
metadata:
  type: {kind}
  modified: 2026-12-02T03:08:14Z
---

{body}
"""


class World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home = tmp_path / "home"
        self.checkout = tmp_path / "work" / "app"
        (self.checkout / ".git").mkdir(parents=True)
        (self.checkout / "src").mkdir()
        (self.checkout / "src" / "cache.py").write_text("")
        self.home.mkdir()
        self.patch = monkeypatch
        for key in list(os.environ):
            if key.startswith(
                ("XDG_", "CODEX_", "CLAUDE", "T3CODE_", "ANTIGRAVITY_", "HARNESS_")
            ):
                monkeypatch.delenv(key)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.chdir(self.checkout)
        # These tests hold whichever default ships: each says which default it is about.
        self.default(policy.CLAUDE_ONLY)
        self.folder = (
            self.home
            / ".claude"
            / "projects"
            / stores.folder_name(self.checkout)
            / "memory"
        )
        self.folder.mkdir(parents=True)
        self.ticks = 0
        self.note(
            "build-cache",
            "Keep the build cache outside the checkout",
            "Fixed in `src/cache.py`; the old one was src/old/cache.py.",
        )
        self.note(
            "release-steps", "How a release is cut", "Clear the cache first.", "project"
        )

    def note(
        self, name: str, description: str, body: str, kind: str = "feedback"
    ) -> Path:
        path = self.folder / f"{name}.md"
        path.write_text(
            NOTE.format(name=name, description=description, kind=kind, body=body)
        )
        os.utime(path, (1_600_000_000, 1_600_000_000))
        self.touch_folder()
        return path

    def touch_folder(self) -> None:
        """Give the folder a new time well in the past, as it has a few seconds after any real change."""
        self.ticks += 100
        at = 1_700_000_000 + self.ticks
        os.utime(self.folder, (at, at))

    def default(self, readers: tuple[str, ...]) -> None:
        self.patch.setattr(policy, "DEFAULT_PROJECT_READERS", readers)

    def be(self, provider: str) -> None:
        for key in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "T3CODE_THREAD_ID"):
            self.patch.delenv(key, raising=False)
        key = {
            "claude": "CLAUDE_CODE_SESSION_ID",
            "codex": "CODEX_THREAD_ID",
            "t3": "T3CODE_THREAD_ID",
        }.get(provider)
        if key:
            self.patch.setenv(key, "session-1")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    made = World(tmp_path, monkeypatch)
    made.be("claude")
    return made


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = harness_cli.main(["memory", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_find_returns_dated_pointers_with_the_reason_and_the_cited_files(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, "find", "build", "cache")
    assert code == 0 and not err
    lines = out.splitlines()
    assert lines[0] == f"1. feedback  2026-12-02  {world.folder / 'build-cache.md'}"
    assert lines[1] == "   build-cache: Keep the build cache outside the checkout"
    assert (
        lines[2] == "   why: matched in name, description, body (words: build, cache)"
    )
    assert lines[3] == "   files: 2 cited: 1 exists, 1 missing (src/old/cache.py)"
    assert lines[4].startswith("2. project  2026-12-02  ")
    assert lines[6] == "   why: matched in body (words: build, cache)"
    assert "before relying on" in lines[-1]
    code, out, _ = run(capsys, "find", "--path", "src/cache.py", "--json")
    answer = json.loads(out)
    assert code == 0 and answer["provider"] == "claude"
    assert answer["project"] == {"available": True, "readers": ["claude"]}
    (only,) = answer["results"]
    assert only["name"] == "build-cache" and only["why"] == ["cites src/cache.py"]
    assert only["path"] == str(world.folder / "build-cache.md")
    assert only["scope"] == "project" and only["type"] == "feedback"
    assert only["files"] == {
        "cited": 2,
        "exist": 1,
        "missing": ["src/old/cache.py"],
        "unchecked": 0,
    }
    code, out, _ = run(capsys, "find", "nothing-like-this")
    assert code == 0 and out.startswith("No note matched.")
    assert "not in any note: nothing, like, this" in out


def test_a_note_written_after_the_first_question_is_found_by_the_next(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "release-steps" in run(capsys, "find", "release")[1]
    path = world.note("rollback-plan", "How to roll a release back", "Use the tag.")
    code, out, _ = run(capsys, "find", "rollback")
    assert code == 0 and str(path) in out
    path.unlink()
    world.touch_folder()
    assert run(capsys, "find", "rollback")[1].startswith("No note matched.")
    with open(world.folder / "release-steps.md", "a") as handle:
        handle.write("appended zeppelin\n")
    assert run(capsys, "find", "zeppelin")[1].startswith("No note matched.")
    assert "release-steps" in run(capsys, "find", "zeppelin", "--fresh")[1]
    # A returned note is checked against its file: one rewritten in place is read again before it is shown.
    assert "release-steps" in run(capsys, "find", "zeppelin")[1]
    with open(world.folder / "release-steps.md", "w") as handle:
        handle.write("---\nname: release-steps\n---\nNo airships here.\n")
    assert run(capsys, "find", "zeppelin")[1].startswith("No note matched.")


@pytest.mark.parametrize("provider", ["codex", "t3", "shell"])
def test_project_notes_are_not_returned_to_other_callers(
    world: World, capsys: pytest.CaptureFixture[str], provider: str
) -> None:
    world.be(provider)
    code, out, err = run(capsys, "find", "build", "cache")
    assert code == 0 and out.startswith("No note matched.")
    assert f"provider={provider}" in err and "memory.project_readers" in err
    for private in ("build-cache", "release-steps", str(world.folder), "2 notes"):
        assert private not in out + err
    code, out, err = run(capsys, "find", "build", "--scope", "project")
    assert code == 3 and not out and f"provider={provider}" in err
    code, out, _ = run(capsys, "find", "build", "--json")
    answer = json.loads(out)
    assert answer["project"] == {
        "available": False,
        "reason": "reader_not_allowed",
        "readers": ["claude"],
    }
    assert answer["results"] == [] and answer["provider"] == provider
    code, out, err = run(capsys, "status")
    assert code == 0 and "build-cache" not in out and str(world.folder) not in out
    assert "project notes: not returned to this caller" in out
    assert run(capsys, "status", "--all-projects")[0] == 3
    # Nothing was indexed for a caller who may not read: no cache exists for the project store.
    assert not (world.home / ".local/state/agent-harness/memory/stores").exists()


@pytest.mark.parametrize("provider", ["claude", "codex", "t3", "shell"])
@pytest.mark.parametrize("default", [policy.CLAUDE_ONLY, policy.EVERYONE])
def test_either_default_the_owner_may_choose_is_one_constant(
    world: World,
    capsys: pytest.CaptureFixture[str],
    default: tuple[str, ...],
    provider: str,
) -> None:
    world.default(default)
    world.be(provider)
    code, out, err = run(capsys, "find", "build", "--json")
    answer = json.loads(out)
    reads = default == policy.EVERYONE or provider == "claude"
    assert code == 0 and answer["project"]["available"] is reads
    assert answer["project"]["readers"] == list(default)
    assert [r["name"] for r in answer["results"]] == (["build-cache"] if reads else [])
    assert bool(err) is not reads
    # A workspace can still narrow or widen it, whatever the default is.
    (world.checkout / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["codex"]\n'
    )
    answer = json.loads(run(capsys, "find", "build", "--json")[1])
    assert answer["project"]["available"] is (provider == "codex")


def test_policy_widens_who_reads_and_a_bad_table_is_refused(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.be("codex")
    (world.checkout / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["claude", "codex"]\n'
    )
    code, out, err = run(capsys, "find", "build")
    assert code == 0 and not err and "build-cache" in out
    (world.checkout / ".harness.toml").write_text("[memory]\nreaders = 1\n")
    code, out, err = run(capsys, "find", "build")
    assert code == 1 and not out
    assert "workspace_policy_invalid" in err and "key=memory.readers" in err


def test_a_linked_worktree_asks_the_main_checkout_store(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = tmp_path / "trees" / "task-1"
    tree.mkdir(parents=True)
    (world.checkout / ".git" / "worktrees" / "task-1").mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {world.checkout}/.git/worktrees/task-1\n")
    world.patch.chdir(tree)
    code, out, _ = run(capsys, "find", "release")
    assert code == 0 and str(world.folder / "release-steps.md") in out


def test_status_counts_and_warns_before_a_limit_is_reached(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.folder / "api-token-notes.md").write_text("never opened\n")
    (world.folder / notes.INDEX_NAME).write_text(
        "- [a](a.md) line\n" * 50 + "x" * 15_500 + "\n"
    )
    world.touch_folder()
    code, out, err = run(capsys, "status", "--json")
    report = json.loads(out)
    assert code == 0 and not err and report["provider"] == "claude"
    (store,) = report["stores"]
    assert store["folder"] == str(world.folder) and store["rule"] == "derived"
    assert store["notes"] == 2 and store["types"] == {"feedback": 1, "project": 1}
    assert store["unopened"] == 1 and store["oversize"] == 0
    index_file: dict[str, Any] = store["index_file"]
    assert index_file["bytes"] == 16_351 and index_file["lines"] == 51
    assert index_file["budget_bytes"] == 20_000 and index_file["warning"] is True
    assert report["machine"]["notes"] == 0
    assert report["policy"]["project_readers"] == ["claude"]
    code, out, _ = run(capsys, "status")
    assert "16,351 of 20,000 bytes (81%)" in out and "WARNING" in out
    assert "not opened (credential-looking names): 1" in out
    assert run(capsys, "status", "--all-projects", "--json")[0] == 0


def test_a_project_claude_never_opened_says_so_and_creates_nothing(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "elsewhere" / "new-project"
    (other / ".git").mkdir(parents=True)
    world.patch.chdir(other)
    code, out, _ = run(capsys, "find", "anything")
    assert code == 0 and out.startswith("No note matched.")
    assert "no notes folder for this project" in out
    assert not (world.home / ".local/state/agent-harness/memory").exists()
    assert not (world.home / ".claude/projects" / stores.folder_name(other)).exists()


@pytest.mark.parametrize("provider", ["claude", "codex", "shell"])
def test_a_line_shaped_like_a_credential_is_never_printed_to_any_reader(
    world: World, capsys: pytest.CaptureFixture[str], provider: str
) -> None:
    secret = "Xk29vQmB" + "7tLp4Zs"
    # Put together here, so that this file itself holds no line shaped like a credential.
    dsn = "postgres://" + "svc_reader:" + secret + "@db.internal.test:5432/app"
    path = world.folder / "db-access.md"
    path.write_text(
        f"---\nname: db-access\ndescription: Connect with {dsn}\nmetadata:\n  type: reference\n---\n\n"
        f"The dump lives in ops/dumps/app.sql via {dsn}\nRotate it monthly, see ops/rotate.sh.\n"
    )
    world.touch_folder()
    world.default(policy.EVERYONE)
    world.be(provider)
    marker = "[line {} of db-access.md is not shown: it matches a credential pattern]"
    code, out, err = run(capsys, "find", "rotate", "monthly")
    assert code == 0 and not err
    lines = out.splitlines()
    assert lines[0].endswith(str(path)) and lines[0].startswith("1. reference  ")
    assert lines[1] == "   db-access: " + marker.format(3)
    assert lines[3] == (
        "   files: 2 cited: 0 exist, 2 missing ("
        + marker.format(8)
        + ", ops/rotate.sh)"
    )
    code, out, _ = run(capsys, "find", "--path", "ops/dumps/app.sql", "--json")
    (only,) = json.loads(out)["results"]
    assert only["description"] == marker.format(3) and only["lines_not_shown"] == [3, 8]
    assert only["why"] == ["cites " + marker.format(8)]
    everything = out + run(capsys, "status")[1] + run(capsys, "status", "--json")[1]
    for shaped in (secret, "svc_reader", "db.internal.test"):
        assert shaped not in everything + lines[1] + lines[3]
    assert (
        secret not in run(capsys, "find", secret)[1]
    )  # found by it, and still not shown


def test_a_password_written_in_plain_words_is_not_printed_either(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = "Summer" + "2026" + "!x"  # a value no token shape catches
    world.note(
        "staging-login",
        f"The staging password is {plain}",
        "Log in as admin, see deploy/staging.sh for the host.",
        kind="reference",
    )
    world.default(policy.EVERYONE)
    world.be("codex")
    code, out, err = run(capsys, "find", "staging", "--json")
    (only,) = json.loads(out)["results"]
    assert code == 0 and not err
    assert only["name"] == "staging-login" and only["lines_not_shown"] == [3]
    assert only["description"] == (
        "[line 3 of staging-login.md is not shown: it matches a credential pattern]"
    )
    assert plain not in out and plain not in run(capsys, "find", "staging")[1]
    # A line that names no credential is shown as it is.
    assert "build-cache: Keep the build cache" in run(capsys, "find", "build")[1]


def test_machine_wide_notes_reach_every_caller_only_while_they_pass_the_private_list(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    machine = world.home / ".local/state/agent-harness/memory/machine/notes"
    machine.mkdir(parents=True)
    (machine / "shared-tip.md").write_text(
        NOTE.format(
            name="shared-tip",
            description="A tip for every project",
            kind="feedback",
            body="Use the pool.",
        )
    )
    (machine / "slipped-in.md").write_text(
        NOTE.format(
            name="slipped-in",
            description="A tip that names a client",
            kind="feedback",
            body="Use the pool as Zorblatt Industries does.",
        )
    )
    os.utime(machine, (1_700_000_000, 1_700_000_000))
    world.be("codex")
    # No private list: nothing machine-wide is returned, and the caller is told why.
    code, out, err = run(capsys, "find", "pool")
    assert code == 0 and out.startswith("No note matched.")
    assert "machine-wide notes are withheld: there is no private list" in err
    private = world.home / ".config/agent-harness/leak-denylist.txt"
    private.parent.mkdir(parents=True)
    private.write_text("Zorblatt Industries\n")
    code, out, err = run(capsys, "find", "pool")
    assert code == 0 and "shared-tip.md  (machine-wide)" in out
    assert "slipped-in" not in out + err and "Zorblatt" not in out + err
    assert "1 machine-wide note(s) withheld" in err
    # A workspace that allows private names in its own files does not widen this.
    (world.checkout / ".harness.toml").write_text('[leak]\nprivate_names = "allow"\n')
    assert "slipped-in" not in run(capsys, "find", "pool")[1]
    code, out, _ = run(capsys, "find", "pool", "--scope", "machine", "--json")
    assert [r["scope"] for r in json.loads(out)["results"]] == ["machine"]
    assert json.loads(run(capsys, "status", "--json")[1])["machine"]["notes"] == 2


def test_usage_errors_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert harness_cli.main(["memory", "find"]) == 2
    assert harness_cli.main(["memory", "find", "x", "--limit", "0"]) == 2
    assert harness_cli.main(["memory", "find", "x", "--limit", "51"]) == 2
    capsys.readouterr()
    assert harness_cli.main(["--help"]) == 0
    assert "  memory " in capsys.readouterr().out
