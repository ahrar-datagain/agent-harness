"""`harness memory` end to end, in an isolated home: find, status, add and retire. Every note is synthetic."""

import io
import json
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import files, paths
from harness_core.memory import ask, folders, notes, notice, policy, retire, stores

NOTE = """---
name: {name}
description: {description}
metadata:
  type: {kind}
  modified: 2026-12-02T03:08:14Z
---

{body}
"""


SIGNS = {
    "claude": "CLAUDE_CODE_SESSION_ID",
    "codex": "CODEX_THREAD_ID",
    "antigravity": "ANTIGRAVITY_CONVERSATION_ID",
    "t3": "T3CODE_THREAD_ID",
}
"""What each program sets for the commands it runs. A person at a terminal has none of them."""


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
                (
                    "XDG_",
                    "CODEX_",
                    "CLAUDE",
                    "T3CODE_",
                    "ANTIGRAVITY_",
                    "HARNESS_",
                    "AI_AGENT",
                )
            ):
                monkeypatch.delenv(key)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.chdir(self.checkout)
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

    def readers(self, *names: str) -> None:
        """Say in the project's policy who gets its notes."""
        (self.checkout / ".harness.toml").write_text(
            f"[memory]\nproject_readers = {json.dumps(names)}\n"
        )

    def default(self, readers: tuple[str, ...]) -> None:
        self.patch.setattr(policy, "DEFAULT_PROJECT_READERS", readers)

    def be(self, provider: str) -> None:
        for key in SIGNS.values():
            self.patch.delenv(key, raising=False)
        if key := SIGNS.get(provider):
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
    assert lines[0] == f"1. feedback  2020-09-13  {world.folder / 'build-cache.md'}"
    assert lines[1] == "   build-cache: Keep the build cache outside the checkout"
    assert (
        lines[2] == "   why: matched in name, description, body (asked: build, cache)"
    )
    assert lines[3] == "   files: 2 cited: 1 exists, 1 missing (src/old/cache.py)"
    assert lines[4].startswith("2. project  2020-09-13  ")
    assert lines[6] == "   why: matched in body (asked: cache)"
    assert "before relying on" in lines[-1]
    code, out, _ = run(capsys, "find", "--path", "src/cache.py", "--json")
    answer = json.loads(out)
    assert code == 0 and answer["provider"] == "claude"
    assert answer["project"] == {
        "available": True,
        "readers": list(policy.DEFAULT_PROJECT_READERS),
    }
    (only,) = answer["results"]
    assert only["name"] == "build-cache" and only["why"] == "names src/cache.py"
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


def test_a_note_written_after_the_first_question_is_found_by_the_next(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "release-steps" in run(capsys, "find", "release")[1]
    path = world.note("rollback-plan", "How to roll a release back", "Use the tag.")
    code, out, _ = run(capsys, "find", "rollback")
    assert code == 0 and str(path) in out
    path.unlink()
    world.touch_folder()
    code, out, _ = run(capsys, "find", "rollback")
    assert out.startswith("No note matched.")
    with open(world.folder / "release-steps.md", "a") as handle:
        handle.write("appended zeppelin\n")
    assert "release-steps" in run(capsys, "find", "zeppelin")[1]
    with open(world.folder / "release-steps.md", "w") as handle:
        handle.write("---\nname: release-steps\n---\nNo airships here.\n")
    assert run(capsys, "find", "zeppelin")[1].startswith("No note matched.")


def test_every_answer_names_the_daily_text_where_that_search_answers(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    config = paths.resolve().history_toml
    config.parent.mkdir(parents=True, exist_ok=True)
    zone = 'time_zone = "Europe/Berlin"\n'
    for settings, named in (
        (None, False),
        (zone, True),
        (zone + 'readers = ["codex"]\n', False),
        ("time_zone = 1\n", False),
    ):
        if settings is not None:
            config.write_text(settings)
        # Also beside a note that was found: it may not be what was asked for.
        for word, first in (("cache", "1. "), ("numbat", "No note matched.")):
            code, out, err = run(capsys, "find", word)
            assert code == 0 and not err and out.startswith(first)
            assert ("harness history find WORDS" in out) is named, (settings, word)


@pytest.mark.parametrize("provider", ["codex", "antigravity", "t3"])
def test_project_notes_are_not_returned_to_other_callers(
    world: World, capsys: pytest.CaptureFixture[str], provider: str
) -> None:
    world.readers("claude", "shell")
    world.be(provider)
    code, out, err = run(capsys, "find", "build", "cache")
    assert code == 0 and out.startswith("No note matched.")
    # One line: for whom they are, and what opens them, which is not for the one who asks to do.
    (line,) = err.splitlines()
    assert f"provider={provider}" in line
    assert "they are for Claude sessions and a person at a terminal only" in line
    assert "Only the owner or the lead opens them, never the agent that asks" in line
    opened = '["any"]' if provider == "t3" else f'["claude", "shell", "{provider}"]'
    assert line.endswith(f"[memory] and project_readers = {opened}")
    for private in ("build-cache", "release-steps", str(world.folder), "2 notes"):
        assert private not in out + err
    code, out, err = run(capsys, "find", "build", "--scope", "project")
    assert code == 3 and not out and f"provider={provider}" in err
    code, out, _ = run(capsys, "find", "build", "--json")
    answer = json.loads(out)
    assert answer["project"] == {
        "available": False,
        "reason": "reader_not_allowed",
        "readers": ["claude", "shell"],
        "stores_refused": 1,
    }
    assert answer["results"] == [] and answer["provider"] == provider
    code, out, err = run(capsys, "status")
    assert code == 0 and "build-cache" not in out and str(world.folder) not in out
    assert "project notes are not returned to this caller" in out
    # Asking leaves nothing behind.
    assert not (world.home / ".local/state/agent-harness/memory").exists()


UNSAID = {
    "no table": {},
    "a policy file without one": {"app": "[handoff]\nage_minutes = 90\n"},
    "an empty table": {"app": "[memory]\n"},
    "a table about other things": {"app": "[memory]\nold_after_days = 30\n"},
    "a container without one": {"": "[handoff]\nage_minutes = 90\n"},
}
"""Policy files by the folder they are in, none of which says who reads."""
UNREADABLE = {
    "an unknown name": {"app": '[memory]\nproject_readers = ["everyone"]\n'},
    "an unknown key": {"app": '[memory]\nproject_readers = ["any"]\nreaders = 1\n'},
    "no list": {"app": '[memory]\nproject_readers = "any"\n'},
    "no TOML": {"app": '[memory]\nproject_readers = ["any"\n'},
    "no table": {"app": "memory = 3\n"},
    "in the container": {
        "": '[memory]\nproject_readers = ["any"]\nmax_note_bytes = 0\n'
    },
}
"""Policy files that cannot be read, most of which would have let everybody in."""


def in_the_container(world: World, files: dict[str, str]) -> tuple[Path, ...]:
    """Put policy files down, and name the places from which somebody asks: the repository and the folder around it."""
    container = world.checkout.parent
    (container / "shop" / ".git").mkdir(parents=True)
    for folder, text in files.items():
        (container / folder / ".harness.toml").write_text(text)
    return world.checkout, container


@pytest.mark.parametrize("provider", ["claude", "shell", "codex", "t3"])
@pytest.mark.parametrize("default", [("any",), policy.KEEPERS], ids=["open", "closed"])
@pytest.mark.parametrize("files", UNSAID.values(), ids=UNSAID)
def test_where_nobody_said_who_reads_the_default_does(
    world: World,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, str],
    default: tuple[str, ...],
    provider: str,
) -> None:
    """Both answers the owner may give are tested. `policy.DEFAULT_PROJECT_READERS` is the one that ships."""
    world.default(default)
    places = in_the_container(world, files)
    world.be(provider)
    reads = "any" in default or provider in default
    for place in places:
        world.patch.chdir(place)
        code, out, err = run(capsys, "find", "build", "--json")
        answer = json.loads(out)
        assert code == 0 and answer["project"]["available"] is reads
        assert [r["name"] for r in answer["results"]] == ["build-cache"] * reads
        assert bool(err) is not reads
        code, out, err = run(capsys, "find", "build", "--scope", "project")
        assert code == (0 if reads else 3) and bool(out) is reads
        # Machine-wide notes are for every caller, whatever is written there.
        code, out, err = run(capsys, "find", "build", "--scope", "machine")
        assert code == 0 and not err and out.startswith("No note matched.")
    # Recording is closed with reading.
    world.patch.chdir(world.checkout)
    assert run(capsys, *ADD, "Keep the pool at 20")[0] == (0 if reads else 3)


@pytest.mark.parametrize("provider", ["claude", "shell", "codex"])
@pytest.mark.parametrize("files", UNREADABLE.values(), ids=UNREADABLE)
def test_a_table_that_cannot_be_read_opens_nothing(
    world: World,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, str],
    provider: str,
) -> None:
    places = in_the_container(world, files)
    world.be(provider)
    for place in places:
        world.patch.chdir(place)
        for argv in (("find", "build"), ("status",), ("retire", "x")):
            code, out, err = run(capsys, *argv)
            assert code == 1 and not out, argv
            assert "error code=workspace_policy_" in err and "build-cache" not in err
            assert "no project notes are read or changed while the policy file" in err
        code, out, err = run(capsys, "find", "build", "--scope", "machine")
        assert code == 0 and out.startswith("No note matched.")
    code, _, _ = run(capsys, *ADD, "Keep the pool at 20")
    assert code == 1 and not (world.folder / "pool-size.md").exists()


def test_one_repository_with_a_bad_table_is_named(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _, container = in_the_container(world, UNREADABLE["an unknown key"])
    world.patch.chdir(container)
    code, _, err = run(capsys, "find", "build")
    assert code == 1 and "key=memory.readers" in err and "repository=app" in err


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
    assert store["folder"] == str(world.folder)
    assert store["notes"] == 2 and store["types"] == {"feedback": 1, "project": 1}
    assert store["unopened"] == 1 and store["not_searched"] == 0
    index_file: dict[str, Any] = store["index_file"]
    assert index_file["bytes"] == 16_351 and index_file["lines"] == 51
    assert index_file["budget_bytes"] == 20_000 and index_file["warning"] is True
    assert report["machine"]["notes"] == 0
    assert report["policy"]["project_readers"] == list(policy.DEFAULT_PROJECT_READERS)
    code, out, _ = run(capsys, "status")
    assert "16,351 of 20,000 bytes, 51 of 150 lines (82%)" in out and "WARNING" in out
    assert "not opened (credential-looking names): 1" in out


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
def test_a_credential_line_is_never_indexed_or_printed_for_any_reader(
    world: World, capsys: pytest.CaptureFixture[str], provider: str
) -> None:
    # Put together here, so that this file itself holds no line shaped like a credential.
    secret = "Xk29vQmB" + "7tLp4Zs"
    dsn = "postgres://" + "svc_reader:" + secret + "@db.internal.test:5432/app"
    plain = "Summer" + "2026" + "zq"
    path = world.folder / "db-access.md"
    path.write_text(
        f"---\nname: db-access\ndescription: Connect with {dsn}\nmetadata:\n  type: reference\n---\n\n"
        f"The dump lives in ops/dumps/app.sql via {dsn}\nRotate the token monthly, see ops/rotate.sh.\n"
        f"The staging password is {plain}\n"
    )
    world.touch_folder()
    world.readers("any")
    world.be(provider)
    code, out, err = run(capsys, "find", "rotate", "monthly")
    assert code == 0 and not err
    lines = out.splitlines()
    assert lines[0].endswith(str(path)) and lines[0].startswith("1. reference  ")
    assert lines[1] == ("   db-access: Rotate the token monthly, see ops/rotate.sh.")
    assert lines[3] == (
        "   note: left out: 3 line(s) of this note match a credential pattern and are neither searched nor shown"
    )
    # The cited file on a credential line is not known at all; the one on an ordinary line is.
    assert lines[4] == "   files: 1 cited: 0 exist, 1 missing (ops/rotate.sh)"
    (only,) = json.loads(run(capsys, "find", "token", "--json")[1])["results"]
    assert only["name"] == "db-access" and only["lines_left_out"] == 3
    # A guess cannot be confirmed by searching for it, and a word beside the value finds nothing either.
    for guess in (secret, plain, "svc_reader", "staging", "dump"):
        code, out, err = run(capsys, "find", guess)
        assert code == 0 and out.startswith("No note matched."), guess
    assert run(capsys, "find", "--path", "ops/dumps/app.sql")[1].startswith(
        "No note matched."
    )
    everything = run(capsys, "status")[1] + run(capsys, "status", "--json")[1]
    assert "because they match a credential pattern: 3" in everything
    for shaped in (secret, plain, "svc_reader", "db.internal.test"):
        assert shaped not in everything + "\n".join(lines)
    # A credential word with no value beside it hides nothing.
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
    assert json.loads(run(capsys, "status", "--json")[1])["machine"]["withheld"] == 1


ADD = ("add", "--type", "feedback", "--name", "pool-size", "--description")


def test_add_records_a_note_in_one_call_and_the_next_question_finds_it(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sys,
        "stdin",
        io.TextIOWrapper(io.BytesIO(b"Twenty is what the pooler allows.\n")),
    )
    code, out, err = run(
        capsys, *ADD, "Keep the pool at 20: more is refused", "--body-file", "-"
    )
    path = world.folder / "pool-size.md"
    assert (code, out, err) == (0, f"recorded: {path}\n", "")
    text = path.read_text()
    assert text.startswith(
        '---\nname: pool-size\ndescription: "Keep the pool at 20: more is refused"\n'
    )
    assert text.endswith("---\n\nTwenty is what the pooler allows.\n")
    # Nobody adds an index line, and the next question finds the note.
    assert not (world.folder / notes.INDEX_NAME).exists()
    found = run(capsys, "find", "pooler")[1]
    assert (
        str(path) in found
        and "pool-size: Keep the pool at 20: more is refused" in found
    )
    code, out, err = run(capsys, *ADD, "A second writer")
    assert code == 1 and not out and "memory_note_exists" in err and "--replaces" in err
    assert path.read_text() == text


def test_add_replaces_a_note_which_stays_and_leaves_ordinary_results(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    old = world.folder / "build-cache.md"
    (world.folder / notes.INDEX_NAME).write_text(
        "- [x](y.md)\n- [Cache](build-cache.md)\n"
    )
    before = files_of(world.folder)
    code, out, err = run(
        capsys, "add", "--type", "feedback", "--name", "cache-location", "--description",
        "The build cache lives in the state folder", "--replaces", str(old), "--json",
    )  # fmt: skip
    answer = json.loads(out)
    new = world.folder / "cache-location.md"
    assert code == 0 and not err
    assert (answer["path"], answer["replaced"], answer["scope"]) == (
        str(new),
        str(old),
        "project",
    )
    # Nobody edits a line for it, and whoever keeps the index hears which one leads to the old note.
    assert answer["index_lines_to_the_old_note"] == [2]
    assert {k: v for k, v in files_of(world.folder).items() if k in before} == before
    assert ' build-cache.md"\n' in new.read_text()
    found = run(capsys, "find", "build", "cache")[1]
    assert str(new) in found and str(old) not in found
    code, out, _ = run(capsys, "find", "--archived", "outside", "checkout")
    assert code == 0 and str(old) in out and "read them as history" in out
    assert f"\n   replaced by {new}\n" in out
    # By name or by the path `find` printed: both name the note to replace.
    code, out, _ = run(capsys, *ADD, "Third ruling", "--replaces", "cache-location")
    assert code == 0 and f"replaced: {new}. It stays there" in out
    # Both of these are refused, and a name is never written over.
    code, _, err = run(capsys, *ADD, "x", "--replaces", "no-such-note")
    assert code == 1 and "memory_note_not_found" in err
    code, _, err = run(capsys, *ADD, "x", "--replaces", "pool-size")
    assert code == 1 and "memory_replace_same_name" in err and "name of its own" in err
    # To take the last step back is to retire the note that made it.
    code, out, _ = run(capsys, "retire", "pool-size")
    assert code == 0 and f"nothing takes its place now: {new}" in out
    assert str(new) in run(capsys, "find", "outside", "checkout")[1]


def test_add_refuses_loudly_and_writes_nothing(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Put together here, so that this file itself holds no line shaped like a credential.
    secret = "Xk29vQmB" + "7tLp4Zs"
    body = tmp_path / "body.md"
    body.write_text(
        "Connect with postgres://"
        + "svc_reader:"
        + secret
        + "@db.internal.test:5432/app\n"
    )
    before = sorted(p.name for p in world.folder.iterdir())
    code, out, err = run(
        capsys, *ADD, "Where the database is", "--body-file", str(body)
    )
    assert code == 1 and not out
    assert (
        "code=memory_note_has_credential" in err
        and "in=body line=1 " in err
        and "pattern=token.dsn" in err
    )
    assert "Take the value out" in err and secret not in err
    code, _, err = run(capsys, *ADD, "x", "--body-file", str(tmp_path / "no-such-file"))
    assert code == 1 and "memory_body_unreadable" in err and "could not be read" in err
    code, _, err = run(capsys, *ADD, "x", "--name", "Not/a name")
    assert code == 1 and "paths_name_invalid" in err and "without .md" in err
    body.write_bytes(b"\xff\xfe not text")
    assert (
        run(capsys, *ADD, "x", "--body-file", str(body))[2].count(
            "memory_body_not_utf8"
        )
        == 1
    )
    (world.checkout / ".harness.toml").write_text("[memory]\nmax_note_bytes = 300\n")
    # No more than the limit is read, and a body cut in the middle of a character is still named as too large.
    body.write_text("é" * 400)
    err = run(capsys, *ADD, "x", "--body-file", str(body))[2]
    assert "memory_note_too_large" in err and "memory_body_not_utf8" not in err
    (world.checkout / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["claude"]\n'
    )
    world.be("codex")
    code, out, err = run(capsys, *ADD, "x")
    assert (
        code == 3 and not out and "provider=codex" in err and "--scope machine" in err
    )
    assert sorted(p.name for p in world.folder.iterdir()) == before
    assert harness_cli.main(["memory", "add", "--name", "x"]) == 2
    capsys.readouterr()


def test_add_never_invents_a_folder_claude_does_not_read(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "elsewhere" / "new-project"
    (other / ".git").mkdir(parents=True)
    world.patch.chdir(other)
    code, out, err = run(capsys, *ADD, "x")
    assert (
        code == 1
        and not out
        and "memory_store_missing" in err
        and "--scope machine" in err
    )
    assert not (world.home / ".claude/projects" / stores.folder_name(other)).exists()


def test_add_machine_wide_only_what_passes_the_private_list(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    machine = world.home / ".local/state/agent-harness/memory/machine/notes"
    wide = (*ADD, "Keep the pool at 20", "--scope", "machine")
    code, out, err = run(capsys, *wide)
    assert (
        code == 1
        and "memory_private_list_required" in err
        and "leak-denylist.txt" in err
    )
    private = world.home / ".config/agent-harness/leak-denylist.txt"
    private.parent.mkdir(parents=True)
    private.write_text("Zorblatt Industries\n")
    code, out, err = run(
        capsys, *ADD, "What Zorblatt Industries asked for", "--scope", "machine"
    )
    assert code == 1 and "memory_note_not_shareable" in err and "Zorblatt" not in err
    assert not list(machine.iterdir())
    code, out, err = run(capsys, *wide)
    assert (code, out, err) == (
        0,
        f"recorded: {machine / 'pool-size.md'}  (machine-wide)\n",
        "",
    )
    # Any caller in any project gets them.
    (world.checkout / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["claude"]\n'
    )
    world.be("codex")
    os.utime(machine, (1_700_000_000, 1_700_000_000))
    assert "pool-size.md  (machine-wide)" in run(capsys, "find", "pool")[1]


DAY = 86_400


def aged(
    world: World, name: str, days: int, description: str = "", kind: str = "project"
) -> Path:
    """A note whose file was last written ``days`` before the newest note in the folder."""
    path = world.note(
        name, description or f"Where {name} stood", f"The {name} details.", kind
    )
    at = 1_600_000_000 - days * DAY
    os.utime(path, (at, at))
    world.touch_folder()
    return path


def files_of(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_one_note_is_retired_by_its_name_and_taken_back(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    path = world.folder / "release-steps.md"
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text("- [Cache](build-cache.md)\n- [R](release-steps.md)\n")
    before = files_of(world.folder)
    code, out, err = run(capsys, "retire", "release-steps")
    assert code == 0 and not err
    assert out.splitlines() == [
        f"retired: {path}. It stays there and is no longer given as current",
        f"to take it back: harness memory retire {path} --back",
        f"still points there, and nobody changes it for you: {index_file}, line(s) 2",
    ]
    assert {k: v for k, v in files_of(world.folder).items() if k in before} == before
    code, out, _ = run(capsys, "retire", str(path), "--json")
    assert code == 0 and json.loads(out)["changed"] is False
    # Out of ordinary answers, which say so, and found by whoever asks for it.
    code, out, _ = run(capsys, "find", "release")
    assert code == 0 and out.startswith("No note matched.\n1 note(s) that match no")
    code, out, _ = run(capsys, "find", "release", "--archived")
    lines = out.splitlines()
    assert code == 0 and lines[0] == f"1. project  2020-09-13  {path}"
    today = {notes.utc_date(int(at)) for at in (time.time(), time.time() - 60)}
    who = " by claude"
    assert lines[1].removeprefix("   retired on ").removesuffix(who) in today
    assert "read them as history" in lines[-1]
    assert "ask without --archived" in run(capsys, "find", "--archived", "outside")[1]
    code, out, _ = run(capsys, "status")
    assert "no longer current: 0 replaced, 1 retired, 0 over by" in out
    assert f"{who}: {path}\n" in out
    assert "its line(s) 2 lead to notes that are no longer current" in out
    code, out, err = run(capsys, "retire", "release-steps", "--back")
    assert (code, out, err) == (0, f"taken back: {path}. It is current\n", "")
    assert str(path) in run(capsys, "find", "release")[1]
    assert run(capsys, "retire", "release-steps", "--back")[1].startswith("was not")
    assert files_of(world.folder) == before
    # Saved again it is current again, with nobody's help.
    run(capsys, "retire", "release-steps")
    world.note("release-steps", "How a release is cut now", "Ask first.", "project")
    assert str(path) in run(capsys, "find", "release")[1]
    code, _, err = run(capsys, "retire", "no-such-note")
    assert code == 1 and "memory_note_not_found" in err
    assert harness_cli.main(["memory", "retire"]) == 2
    both = ["memory", "retire", "release-steps", "--back", "--reason", "x"]
    assert harness_cli.main(both) == 2
    capsys.readouterr()
    for number in "abc", "NOT-A-NUMBER":
        words = ["memory", "retire", "release-steps", "--seen", number]
        assert harness_cli.main(words) == 2
    world.readers("claude", "shell")
    world.be("codex")
    for argv in (("retire", "release-steps"), ("retire", "release-steps", "--back")):
        code, out, err = run(capsys, *argv)
        assert code == 3 and not out and "Nothing was read or changed." in err


def test_whoever_takes_a_note_back_hears_what_else_that_changes(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    old = world.folder / "build-cache.md"
    new = world.folder / "pool-size.md"
    also = world.folder / "pool-limit.md"
    assert run(capsys, *ADD, "x", "--replaces", "build-cache")[0] == 0
    code, out, _ = run(capsys, "retire", "build-cache", "--back")
    assert code == 0 and "was not retired by name" in out
    assert f"It is still not current: replaced by {new}" in out
    assert "to make it current: harness memory retire, for pool-size.md" in out
    # Two that take over from the same one stand side by side, and every place says so.
    argv = ("add", "--type", "feedback", "--name", "pool-limit", "--description", "x")
    code, out, _ = run(capsys, *argv, "--replaces", "build-cache")
    assert code == 0 and f"note: {new} had already taken over from it. All" in out
    code, out, _ = run(capsys, "find", "limit")
    assert f"note: {new} took over from the same note (build-cache.md)" in out
    code, out, _ = run(capsys, "status")
    assert f"took over from the same note, and all stand: {also}, {new}" in out
    code, out, _ = run(capsys, "retire", "pool-size")
    assert code == 0 and "current again" not in out
    code, out, _ = run(capsys, "retire", "pool-limit", "--json")
    assert json.loads(out)["current_again"] == [str(old)]
    code, out, _ = run(capsys, "retire", "pool-limit", "--back")
    assert f"no longer current: {old}" in out
    # It did not hold already: the other one takes over from it as well, or it is retired itself. So nothing is said of it.
    code, out, _ = run(capsys, "retire", "pool-size", "--back")
    assert code == 0 and "taken back" in out and "no longer current" not in out
    assert run(capsys, "retire", "pool-size")[0] == 0
    assert run(capsys, "retire", "pool-limit")[0] == 0
    assert run(capsys, "retire", "build-cache")[0] == 0
    code, out, _ = run(capsys, "retire", "pool-limit", "--back")
    assert code == 0 and "taken back" in out and "no longer current" not in out
    assert run(capsys, "retire", "build-cache", "--back")[0] == 0
    # Somebody goes on writing in the old note: it is current again, and both sides say so.
    old.write_text(old.read_text() + "wombat\n")
    code, out, _ = run(capsys, "find", "wombat")
    assert f"note: {also} says that it took over from an earlier version of" in out
    said = "says that it took over from build-cache.md, which is not there any more as it was then"
    assert "it " + said in run(capsys, "find", "limit")[1]
    assert f"{also} {said}" in run(capsys, "status")[1]
    report = json.loads(run(capsys, "status", "--json")[1])["stores"][0]
    assert report["took_over_from_nothing"] == [
        {"path": str(also), "says": "build-cache.md"}
    ]


def test_an_old_word_leads_to_the_note_that_holds_now(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, *ADD, "x", "--replaces", "build-cache")[0] == 0
    code, out, _ = run(capsys, "find", "checkout")
    lines = out.splitlines()
    assert code == 0 and lines[0].endswith(str(world.folder / "pool-size.md"))
    assert lines[2] == (
        "   why: it took over from build-cache.md, which matched in description (asked: checkout)"
    )
    (only,) = json.loads(run(capsys, "find", "checkout", "--json")[1])["results"]
    assert only["took_over_from"] == "build-cache.md"
    assert only["standing"] == "current" and only["matched_in"] == ["description"]


def test_old_status_notes_come_after_the_others_and_say_how_old(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    old = aged(world, "migration-status", 100)
    code, out, _ = run(capsys, "find", "migration", "cache", "--json")
    answer = json.loads(out)
    assert code == 0 and [r["standing"] for r in answer["results"]] == [
        "current",
        "current",
        "old",
    ]
    assert (answer["matching"], answer["matching_old"]) == (2, 1)
    code, out, _ = run(capsys, "find", "migration", "cache", "--limit", "1")
    lines = out.splitlines()
    place = lines.index(f"2. project  2020-06-05  {old}")
    assert lines[place + 1] == "   old: 100 days behind the newest note"
    assert "given: 1 of 2 current notes that match and 1 of 1 old ones" in lines
    assert "of these old: 1;" in run(capsys, "status")[1]


def test_what_was_not_searched_is_said(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "not searched" not in run(capsys, "find", "cache")[1]
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text("- a decision about the quokka that is in no note\n")
    code, out, _ = run(capsys, "find", "quokka")
    assert code == 0 and f"kept by hand and not searched: {index_file}" in out
    tree = tmp_path / "trees" / "task-1"
    known = world.checkout / ".git" / "worktrees" / "task-1"
    known.mkdir(parents=True)
    (known / "gitdir").write_text(f"{tree}/.git\n")
    lost = world.home / ".claude/projects" / stores.folder_name(tree) / "memory"
    lost.mkdir(parents=True)
    (lost / "wrong-place.md").write_text("The quokka\n")
    assert run(capsys, "find", "quokka")[1].startswith("No note matched.")
    assert (
        f"not searched, in the folder of a linked worktree: 1 note(s) in {lost}"
        in run(capsys, "status")[1]
    )


def test_a_note_is_never_copied_through_the_body_for_somebody_who_does_not_get_it(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file is named by the caller. What is in it is given only to those who get the notes it lies among."""
    private = world.home / ".config/agent-harness/leak-denylist.txt"
    private.parent.mkdir(parents=True)
    private.write_text("Zorblatt Industries\n")
    world.readers("claude")
    note = world.note("private-plan", "The violetleaf plan", "Text.")
    (tmp_path / "door").symlink_to(world.folder)
    os.link(note, tmp_path / "second-name.md")
    draft = tmp_path / "draft.md"
    draft.write_text("Text of my own.\n")
    (tmp_path / "way").symlink_to(draft)
    machine = world.home / ".local/state/agent-harness/memory/machine/notes"
    world.be("codex")

    def copied(source: Path, name: str) -> tuple[int, str]:
        code, out, err = run(
            capsys, "add", "--scope", "machine", "--type", "reference", "--name", name,
            "--description", "generated", "--body-file", str(source),
        )  # fmt: skip
        assert "violetleaf" not in out + err
        return code, err

    linked = "memory_body_linked"
    assert linked in copied(note, "a")[1]
    (tmp_path / "second-name.md").unlink()
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text("- violetleaf\n")
    for source in (note, tmp_path / "door" / "private-plan.md", index_file):
        code, err = copied(source, "a")
        assert code == 1 and "memory_body_is_note" in err, source
    assert not machine.exists() or not list(machine.iterdir())
    # A file of one's own is taken, by any name, and so is the way through a pipe.
    assert copied(draft, "a")[0] == 0 and copied(tmp_path / "way", "b")[0] == 0
    assert copied(machine / "a.md", "c")[0] == 1
    # Who gets the project's notes may use one.
    world.be("claude")
    assert copied(note, "d")[0] == 0 and "violetleaf" in (machine / "d.md").read_text()


def machine_notes(world: World, *private: str) -> Path:
    folder = world.home / ".local/state/agent-harness/memory/machine/notes"
    folder.mkdir(parents=True)
    listed = world.home / ".config/agent-harness/leak-denylist.txt"
    listed.parent.mkdir(parents=True)
    listed.write_text("\n".join(private) + "\n")
    return folder


def test_a_machine_wide_note_is_given_whole_and_screened_or_not_at_all(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = machine_notes(world, "Zorblatt Industries")
    asked = ("find", "compass", "--scope", "machine")
    long = "# compass\n\n" + "filler text\n" * 5_500 + "As Zorblatt Industries does.\n"
    (folder / "long.md").write_text(long)
    escaped = '---\nname: tip\ndescription: "Zorblatt\\u0020Industries"\n---\ncompass\n'
    (folder / "tip.md").write_text(escaped)
    # A smaller limit reads less of a note. It never makes one pass that did not.
    for limit in (4 << 20, 1024):
        (world.checkout / ".harness.toml").write_text(
            f"[memory]\nmax_note_bytes = {limit}\n"
        )
        for argv in (asked, (*asked, "--json"), ("status", "--json")):
            code, out, err = run(capsys, *argv)
            for private in ("Zorblatt", "tip", "long.md"):
                assert private not in out + err, (argv, limit)
            assert code == 0
        assert "2 machine-wide note(s) withheld" in run(capsys, *asked)[2]
        report = json.loads(run(capsys, "status", "--json")[1])["machine"]
        assert (report["notes"], report["withheld"]) == (0, 2)
    # Text that no longer names the client is given at once, whatever its size and time say.
    (folder / "tip.md").write_text(escaped.replace("Zorblatt", "Abcdefgh"))
    code, out, err = run(capsys, *asked)
    assert code == 0 and "tip: Abcdefgh Industries" in out


def test_a_machine_wide_note_never_gets_old(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """What is said for every project has no last activity to be behind."""
    folder = machine_notes(world, "Nobody Known")
    for name, days in (("new", 0), ("long-ago", 900)):
        said = NOTE.format(name=name, description=name, kind="project", body="compass")
        (folder / f"{name}.md").write_text(said)
        at = 1_600_000_000 - days * DAY
        os.utime(folder / f"{name}.md", (at, at))
    answer = json.loads(run(capsys, "find", "compass", "--json")[1])
    assert [r["standing"] for r in answer["results"]] == ["current", "current"]


def test_who_gets_no_project_notes_can_still_retire_one_that_is_for_everybody(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = machine_notes(world, "Nobody Known")
    said = ("--type", "reference", "--description", "For all")
    run(capsys, "add", "--scope", "machine", "--name", "global-rule", *said)
    rule, why = folder / "global-rule.md", ("--reason", "It is over")
    world.readers("claude", "shell")
    world.be("codex")
    for note in str(rule), "global-rule":
        code, out, _ = run(capsys, "retire", note, *why)
        assert code == 0 and out.startswith(f"retired: {rule}.")
        assert run(capsys, "retire", note, "--back")[0] == 0
    # Of a project's own it hears no more than before, also not whether there is one.
    for note in "release-steps", "no-such-note":
        code, out, err = run(capsys, "retire", note, *why)
        assert code == 3 and not out and "Nothing was read or changed." in err
    # A policy that can't be read closes only the project's.
    (world.checkout / ".harness.toml").write_text("[memory\n")
    code, _, err = run(capsys, "retire", "global-rule", *why)
    assert code == 1 and "--scope machine" in err
    code, out, _ = run(capsys, "retire", "global-rule", "--scope", "machine", *why)
    assert code == 0 and out.startswith(f"retired: {rule}.")


def test_a_name_that_is_there_twice_is_meant_by_its_scope(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = machine_notes(world, "Nobody Known")
    said = ("--type", "reference", "--description", "For all")
    run(capsys, "add", "--scope", "machine", "--name", "release-steps", *said)
    why = ("--reason", "It is over")
    code, _, err = run(capsys, "retire", "release-steps", *why)
    assert code == 1 and "memory_note_ambiguous" in err
    for scope, at in ("machine", folder), ("project", world.folder):
        code, out, _ = run(capsys, "retire", "release-steps", "--scope", scope, *why)
        assert code == 0 and out.startswith(f"retired: {at / 'release-steps.md'}.")


def test_no_other_note_names_one_that_is_withheld(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Also not the one that it took over from, and not the command that takes that back."""
    folder = machine_notes(world, "Nobody Known")
    wide = ("add", "--scope", "machine", "--type", "reference")
    said = ("--description", "northwind")
    assert run(capsys, *wide, "--name", "old", *said)[0] == 0
    code, _, _ = run(capsys, *wide, "--name", "zorblatt", *said, "--replaces", "old")
    assert code == 0
    listed = world.home / ".config/agent-harness/leak-denylist.txt"
    listed.write_text("Zorblatt\n")
    old = str(folder / "old.md")
    # Nobody may hear why the old note was replaced, so it is given: a note too many, never one too few.
    for argv in (
        ("find", "northwind", "--scope", "machine"),
        ("find", "northwind", "--scope", "machine", "--json"),
        ("status", "--json"),
        ("retire", old, "--reason", "It is over"),
        ("retire", old, "--back"),
        ("retire", old, "--json", "--reason", "It is over"),
        ("find", "northwind", "--archived"),
    ):
        code, out, err = run(capsys, *argv)
        assert code == 0 and "zorblatt" not in (out + err).lower(), argv
    # Whoever names it hears what they would hear if it were not there, and nothing is written.
    fresh = (*wide, "--name", "new", *said, "--replaces")
    for argv in (("retire",), ("retire", "--back"), fresh):
        there = run(capsys, *argv, "zorblatt")
        assert there == run(capsys, *argv, "nothing-like-it"), argv
        assert there[0] == 1 and not there[1] and "reason=no_such_note" in there[2]
    assert sorted(one.name for one in folder.glob("*.md")) == ["old.md", "zorblatt.md"]


def test_a_hidden_word_cannot_be_confirmed_by_anything_a_command_says(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two folders that differ in one hidden value of the same length, asked in every way there is."""

    def everything(value: str) -> list[tuple[int, str, str]]:
        for number in range(1, 13):
            words = {1: "orchard marigold", 2: "orchard plant", 3: "marigold plant"}
            body = words.get(number, "field field")
            if number == 7:
                body = "field " * 60 + f"\npwd: {value}"
            if number == 8:
                body = f'field\n\n| name | password |\n|---|---|\n| a | "{value}" |'
            world.note(f"n{number:02}", "Plot", body)
        return [
            run(capsys, *argv, *form)
            for argv in (
                ("find", "orchard"),
                ("find", "sparrow"),
                ("find", "orchard", "marigold"),
                ("find", "orchard", "plot", "--limit", "2"),
                ("find", "sparrow", "--path", "src/cache.py"),
                ("status",),
            )
            for form in ((), ("--json",))
        ]

    assert everything("sparrow") == everything("orchard")


def test_what_a_note_says_it_replaces_is_checked_before_it_is_printed(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """An escape in quotes can say what its line does not."""
    for number, claim in enumerate(('"PIN:\\t4815"', "pwd is violetleaf7")):
        (world.folder / f"n{number}.md").write_text(
            f"---\nname: n{number}\nmetadata:\n  supersedes: {claim}\n---\nwombat\n"
        )
    for argv in (("find", "wombat"), ("status",)):
        for form in ((), ("--json",)):
            code, out, _ = run(capsys, *argv, *form)
            assert code == 0 and "4815" not in out and "violetleaf" not in out
            assert "[not shown: it matches a credential pattern]" in out


def test_a_line_that_is_left_out_decides_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Not what a note says it is, not whether it holds, not what it took over from, and not where the index leads."""
    sign = "pwd: sparrow"
    block = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"

    def everything(*said: str) -> list[tuple[int, str, str]]:
        word, claimed, kind, linked = said
        world.note("n1", f"{word} {sign}", "orchard")
        world.note("n2", "Plot", "orchard")
        (world.folder / "n3.md").write_text(
            f'---\nname: n3\nmetadata:\n  supersedes: "{claimed} {sign}"\n---\norchard\n'
        )
        (world.folder / "n4.md").write_text(
            f"---\nname: n4\ndescription: {block}\nmetadata:\n  type: {kind}\n---\norchard\n"
        )
        (world.folder / notes.INDEX_NAME).write_text(f"- [x]({linked}) {sign}\n")
        for path in world.folder.iterdir():
            if path.is_file():
                os.utime(path, (1_600_000_000, 1_600_000_000))
        return [
            run(capsys, *argv, *form)
            for argv in (
                ("find", "orchard"),
                ("find", "orchard", "--type", "project"),
                ("status",),
                ("retire", "n2"),
                ("status",),
                ("retire", "n2", "--back"),
            )
            for form in ((), ("--json",))
        ]

    one = everything("OBSOLETE", "n1.md", "project ", "n2.md")
    assert one == everything("RUNNING!", "n2.md", "feedback", "n1.md")
    assert "Plot" in one[0][1] and "sparrow" not in repr(one)


def standing_of(capsys: pytest.CaptureFixture[str], name: str) -> str:
    """What the next command knows about a note."""
    for more in ((), ("--archived",)):
        out = run(capsys, "find", name, "--scope", "project", "--json", *more)[1]
        for one in json.loads(out)["results"]:
            if one["path"].endswith(f"/{name}.md"):
                return str(one["standing"])
    return "not found"


def test_what_is_said_after_a_note_was_retired_is_what_holds_then(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody else works on the same notes, right after they were read and before the mark is there."""
    new = world.folder / "pool-size.md"
    old = str(world.folder / "build-cache.md")
    assert run(capsys, *ADD, "x", "--replaces", "build-cache")[0] == 0
    real = retire.put

    def meanwhile(change: Callable[[], object]) -> Callable[..., bool]:
        def put(*given: Any) -> bool:
            change()
            return real(*given)

        return put

    # The note itself is saved. It still takes over from the old one, and nobody retired what it says now.
    text = new.read_text()
    monkeypatch.setattr(
        retire, "put", meanwhile(lambda: new.write_text(text + "One more line.\n"))
    )
    code, out, err = run(capsys, "retire", "pool-size")
    assert code == 1 and not out and "memory_note_changed" in err
    assert "What it says now is not retired or replaced by this command" in err
    assert standing_of(capsys, "pool-size") == "current"
    # Another note takes over from the same old one. The old one is not current again.
    other = ("add", "--type", "feedback", "--name", "third", "--description", "x")
    monkeypatch.setattr(
        retire,
        "put",
        meanwhile(
            lambda: harness_cli.main(["memory", *other, "--replaces", "build-cache"])
        ),
    )
    code, out, _ = run(capsys, "retire", "pool-size")
    assert code == 0 and f"retired: {new}" in out and "current again" not in out
    monkeypatch.setattr(retire, "put", real)
    assert (
        f"current again, because nothing takes its place now: {old}"
        in (run(capsys, "retire", "third")[1])
    )


def test_nobody_takes_back_what_somebody_else_decided(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three agents and one note. Whatever each of them heard is still so when all of them are done."""
    plan = ("retire", "release-steps")
    heard: list[tuple[int, str]] = []
    real, looks = ask.look, iter(range(100))

    def others(before: dict[int, Sequence[str]], after: dict[int, Sequence[str]]):
        def look(*given: Any, **more: Any) -> ask.Folder:
            number = next(looks)
            if number in before:
                heard.append(run(capsys, *before[number])[:2])
            seen = real(*given, **more)
            if number in after:
                heard.append(run(capsys, *after[number])[:2])
            return seen

        return look

    # The second takes it back while the first looks again, and the third retires it once more after that look.
    monkeypatch.setattr(ask, "look", others({1: (*plan, "--back")}, {1: plan}))
    code, out, err = run(capsys, *plan)
    assert code == 1 and not out and "memory_note_changed" in err
    assert [one[0] for one in heard] == [0, 0]
    assert heard[0][1].startswith("taken back") and heard[1][1].startswith("retired: ")
    monkeypatch.setattr(ask, "look", real)
    assert standing_of(capsys, "release-steps") == "retired"
    assert run(capsys, *plan, "--back")[0] == 0
    # The second hears that it was retired already. Then the first cannot make sure, because others save all the while.
    heard.clear()
    looks = iter(range(100))
    listing = folders.listing

    def always_one_more(top: int) -> folders.Listing:
        world.ticks += 1
        (world.folder / f"extra-{world.ticks}.md").write_text("wombat\n")
        return listing(top)

    def restless(*given: Any, **more: Any) -> ask.Folder:
        if next(looks) != 1:
            return real(*given, **more)
        heard.append(run(capsys, *plan)[:2])
        with monkeypatch.context() as patch:
            patch.setattr(folders, "listing", always_one_more)
            return real(*given, **more)

    monkeypatch.setattr(ask, "look", restless)
    code, out, err = run(capsys, *plan)
    assert code == 75 and not out and "nobody can say for certain. Ask again" in err
    assert heard[0][0] == 0 and heard[0][1].startswith("was retired already")
    monkeypatch.setattr(ask, "look", real)
    assert standing_of(capsys, "release-steps") == "retired"


def test_add_says_whether_the_old_note_was_replaced(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It was, it was not, or nobody can say. The new note is recorded each time."""
    old, real = world.folder / "build-cache.md", files.atomic_write

    def meanwhile(path: Path, data: bytes, **more: Any) -> bool:
        old.write_text(old.read_text() + "One more line.\n")
        return real(path, data, **more)

    monkeypatch.setattr(files, "atomic_write", meanwhile)
    code, out, _ = run(capsys, *ADD, "x", "--replaces", "build-cache")
    assert code == 1 and out.startswith("recorded: ") and "not replaced: " in out
    assert "harness memory retire build-cache" in out
    monkeypatch.setattr(files, "atomic_write", real)
    listing = folders.listing

    def always_one_more(top: int) -> folders.Listing:
        world.ticks += 1
        (world.folder / f"extra-{world.ticks}.md").write_text("wombat\n")
        return listing(top)

    monkeypatch.setattr(folders, "listing", always_one_more)
    more = ("add", "--type", "feedback", "--description", "x", "--replaces")
    code, out, _ = run(capsys, *more, "build-cache", "--name", "second")
    assert (
        code == 75
        and out.startswith("recorded: ")
        and "nobody can say for certain" in out
    )
    code, out, _ = run(capsys, *more, "build-cache", "--name", "third", "--json")
    said = json.loads(out)
    assert code == 75 and said["replaced"] is None and said["confirmed"] is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_the_folder_that_leaves_a_doubt_is_named(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """So that a person can do something about it."""
    around, other = world.checkout.parent, world.checkout.with_name("lib")
    (other / ".git").mkdir(parents=True)
    (around / ".harness.toml").write_text('[memory]\nproject_readers = ["any"]\n')
    assert run(capsys, "find", "cache")[0] == 0
    other.chmod(0)
    try:
        found = run(capsys, "find", "cache")
        added = run(capsys, *ADD, "x")
    finally:
        other.chmod(0o700)
    # `find` goes on with the machine-wide notes. It does not say that there is no folder of notes: there is one.
    assert found[0] == 1 and "no notes folder" not in found[1]
    assert added[0] == 3 and not added[1]
    for said in (*found[1:], added[2]):
        assert f"{other} cannot be read, or its .git" in said


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_what_to_do_is_said_and_no_name_that_looks_like_a_secret(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    around = world.checkout.parent
    other = around / "password=hunter2999"
    (other / ".git").mkdir(parents=True)
    (around / ".harness.toml").write_text('[memory]\nproject_readers = ["any"]\n')
    other.chmod(0)
    try:
        said = {
            "find": run(capsys, "find", "cache"),
            "status": run(capsys, "status"),
            "add": run(capsys, *ADD, "x"),
            "retire": run(capsys, "retire", "build-cache"),
        }
        health = notice.health(paths.resolve(), world.checkout, "shell")
    finally:
        other.chmod(0o700)
    assert health is not None and not health.good
    printed = {name: out + err for name, (_, out, err) in said.items()}
    for text in (*printed.values(), health.message + health.next):
        assert "hunter2999" not in text
        assert f"{around}/[not shown: it matches a credential pattern] cannot" in text
        assert "open, repair or remove that folder, and the notes are there" in text


@pytest.mark.parametrize("folders", [2, 800])
def test_a_command_lists_each_folder_once(
    world: World, capsys: pytest.CaptureFixture[str], folders: int
) -> None:
    """However many there are. The rules of three stores are looked up, and whose they are."""
    around = world.checkout.parent
    (around / "lib" / ".git").mkdir(parents=True)
    for number in range(folders):
        (around / f"dir-{number}").mkdir()
    world.patch.chdir(around)
    listed: list[Path] = []

    def counted(real: Callable[..., Any]) -> Callable[..., Any]:
        def ask(where: Any = ".") -> Any:
            if not isinstance(where, int):
                listed.append(Path(where))
            return real(where)

        return ask

    for name in ("scandir", "listdir"):
        world.patch.setattr(os, name, counted(getattr(os, name)))
    config = paths.resolve()
    for command in (
        lambda: run(capsys, "find", "cache"),
        lambda: run(capsys, "status"),
        lambda: notice.hint(config, around),
        lambda: notice.health(config, around, "shell"),
        lambda: stores.project_stores(config, around),
    ):
        listed.clear()
        assert command()
        times = Counter(one for one in listed if one.is_relative_to(around))
        assert times[around] == 1 and set(times.values()) == {1}


def test_a_note_that_was_not_searched_whole_is_said(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.checkout / ".harness.toml").write_text("[memory]\nmax_note_bytes = 1000\n")
    world.note("long", "A long note", "filler " * 300 + "zeppelin")
    said = "over the size limit, so searched by name and description only: 1 note(s)"
    code, out, _ = run(capsys, "find", "zeppelin")
    assert code == 1 and out.startswith("No full answer.") and said in out
    code, out, _ = run(capsys, "find", "cache", "--json")
    answer = json.loads(out)
    assert code == 0 and not answer["complete"] and said in answer["remarks"]
    # Nobody has looked through all of it, so nobody gets a number to try a guess on.
    code, out, _ = run(capsys, "find", "long", "--json")
    (only,) = json.loads(out)["results"]
    assert only["path"].endswith("/long.md") and only["number"] is None


def test_notes_that_keep_changing_are_no_answer(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = folders.listing

    def always_one_more(top: int) -> folders.Listing:
        world.ticks += 1
        (world.folder / f"extra-{world.ticks}.md").write_text("wombat\n")
        return real(top)

    monkeypatch.setattr(folders, "listing", always_one_more)
    code, out, _ = run(capsys, "find", "quokka")
    assert code == 75 and out.startswith("No full answer.") and "Ask again" in out
    code, out, _ = run(capsys, "find", "cache", "--json")
    answer = json.loads(out)
    assert code == 75 and answer["complete"] is False and answer["results"]
    assert "these numbers are not exact" in run(capsys, "status")[1]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_what_could_not_be_read_is_never_said_to_be_nowhere(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    note = world.folder / "build-cache.md"
    note.chmod(0)
    # Nothing found, and one note not read: no answer to a question, and no success either.
    code, out, _ = run(capsys, "find", "wombat", "--json")
    answer = json.loads(out)
    assert code == 1 and answer["complete"] is False and answer["results"] == []
    assert any(f"Not readable now: 1 in {world.folder}" in r for r in answer["remarks"])
    assert run(capsys, "find", "wombat")[1].startswith("No full answer.")
    # Something found: it is given, with the same remark.
    code, out, _ = run(capsys, "find", "release")
    assert code == 0 and "release-steps" in out and "not all notes are in this" in out
    assert "WARNING: 1 could not be read" in run(capsys, "status")[1]
    code, _, err = run(capsys, "retire", "build-cache")
    assert code == 1 and "reason=unreadable" in err
    note.chmod(0o600)
    assert run(capsys, "find", "wombat")[0] == 0
    # A folder that may be entered and not listed is not an empty one.
    for mode in (0o100, 0o000):
        world.folder.chmod(mode)
        try:
            for argv in (("find", "cache"), ("retire", "build-cache")):
                code, out, _ = run(capsys, *argv, "--json")
                assert code != 0 and '"complete": true' not in out, (argv, out)
        finally:
            world.folder.chmod(0o700)
    assert run(capsys, "find", "cache")[0] == 0


def test_a_retired_machine_wide_note_is_returned_only_while_it_passes_the_private_list(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    private = world.home / ".config/agent-harness/leak-denylist.txt"
    private.parent.mkdir(parents=True)
    private.write_text("Zorblatt Industries\n")
    wide = ("add", "--scope", "machine", "--type", "reference")
    said = "The pool of the Quokka service is 20"
    assert run(capsys, *wide, "--name", "pool", "--description", said)[0] == 0
    code, out, err = run(
        capsys, *wide, "--name", "pool-2", "--description", "It is 30 now", "--replaces", "pool"
    )  # fmt: skip
    assert code == 0 and not err and "replaced: " in out
    world.be("codex")
    found = run(capsys, "find", "--archived", "quokka")[1]
    assert "pool.md  (machine-wide)" in found and "It is 30 now" not in found
    # The private list grows: what was retired before is screened against it as it is now.
    private.write_text("Zorblatt Industries\nQuokka\n")
    code, out, err = run(capsys, "find", "--archived", "quokka")
    assert code == 0 and out.startswith("No note matched.")
    assert "1 machine-wide note(s) withheld" in err and "Quokka" not in err


def test_in_a_container_each_repository_says_who_reads_its_notes(
    world: World, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Whoever asks, and from wherever in the container: nobody has to stand in the repository for its rule to hold."""
    world.readers("any")
    other = tmp_path / "work" / "shop"
    (other / ".git").mkdir(parents=True)
    folder = world.home / ".claude/projects" / stores.folder_name(other) / "memory"
    folder.mkdir(parents=True)
    kept = folder / "shop-cache.md"
    kept.write_text(
        NOTE.format(
            name="shop-cache", description="The shop cache", kind="project", body="x"
        )
    )
    (other / ".harness.toml").write_text('[memory]\nproject_readers = ["claude"]\n')
    world.be("codex")
    for where in (world.checkout, other, tmp_path / "work"):
        world.patch.chdir(where)
        code, out, err = run(capsys, "find", "cache", "--json")
        answer = json.loads(out)
        assert code == 0 and "shop-cache" not in out + err
        assert "build-cache" in [r["name"] for r in answer["results"]]
        assert answer["project"]["stores_refused"] == 1
        assert "the notes of shop are not returned to this caller" in err
        code, out, _ = run(capsys, "status")
        assert code == 0 and "the notes of shop are not returned" in out
        assert str(folder) not in out and world.folder.name in out
        code, out, err = run(capsys, "retire", "shop-cache")
        assert code == 1 and not out and "memory_note_not_found" in err
    # What is about the refused repository alone is refused whole.
    world.patch.chdir(other)
    code, out, _ = run(capsys, *ADD, "x")
    assert code == 3 and not out
    # From the other repository the same caller records as before, and a Claude session gets both.
    world.patch.chdir(world.checkout)
    assert run(capsys, *ADD, "Keep the pool at 20")[0] == 0
    world.be("claude")
    code, out, err = run(capsys, "find", "cache", "--json")
    names = {r["name"] for r in json.loads(out)["results"]}
    assert code == 0 and not err and {"shop-cache", "build-cache"} <= names


def test_no_way_of_asking_gets_around_a_projects_own_rule(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """From a project that is open to Codex, for the notes of one that is not."""
    world.readers("claude")
    world.note("private-plan", "The violetleaf plan", "Text.")
    assert run(capsys, "find", "violetleaf")[0] == 0
    mine = tmp_path / "work" / "open"
    (mine / ".git").mkdir(parents=True)
    (mine / ".harness.toml").write_text('[memory]\nproject_readers = ["any"]\n')
    own = world.home / ".claude/projects" / stores.folder_name(mine) / "memory"
    own.mkdir(parents=True)
    world.patch.chdir(mine)
    before = files_of(world.home)

    def kept_from(provider: str, *argv: str) -> None:
        world.be(provider)
        code, out, err = run(capsys, *argv)
        for private in ("violetleaf", "private-plan", str(world.folder)):
            assert private not in out + err, argv
        # 1: nothing found, and there are notes that nobody can look at.
        assert code in (0, 1, 3), argv

    # A session of the open project that was told to use the other's folder, by what it inherits.
    world.patch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", world.folder.parent.name)
    for argv in (("find", "violetleaf"), ("status",), ("retire", "x")):
        kept_from("codex", *argv)
    code, _, err = run(capsys, "find", "violetleaf", "--scope", "project")
    assert code == 3 and "CLAUDE_CODE_PROJECT_DIR_NAME" in err
    assert "nobody can say whose they are, so nobody gets them" in err
    world.patch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME")
    # A setting that says the same, and a link that leads there.
    (mine / ".claude").mkdir()
    setting = mine / ".claude" / "settings.json"
    setting.write_text(json.dumps({"autoMemoryDirectory": str(world.folder)}))
    kept_from("codex", "find", "violetleaf")
    assert "autoMemoryDirectory" in run(capsys, "find", "violetleaf")[2]
    setting.unlink()
    own.rmdir()
    own.symlink_to(world.folder)
    for argv in (("find", "violetleaf"), ("status",), ("status", "--json")):
        kept_from("codex", *argv)
    # Nor can the folder be named any more, on the command line or in a policy file.
    for where in (world.folder, world.folder / "..", world.home / ".local/state"):
        code, out, _ = run(capsys, "find", "violetleaf", "--dir", str(where))
        assert code == 2 and not out
    (mine / ".harness.toml").write_text(f'[memory]\ndir = "{world.folder}"\n')
    code, out, err = run(capsys, "find", "violetleaf")
    assert code == 1 and not out and "key=memory.dir" in err
    own.unlink()
    assert files_of(world.home) == before


def test_nobody_hears_that_notes_are_withheld_where_there_are_none(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The folder around the repositories, and the one beside, have no notes. The default would keep them closed."""
    world.default(policy.KEEPERS)
    world.readers("any")
    _, container = in_the_container(world, {})
    world.be("codex")
    world.patch.chdir(container)
    code, out, err = run(capsys, "find", "cache", "--json")
    answer = json.loads(out)
    assert code == 0 and not err and answer["project"]["available"] is True
    assert "build-cache" in [r["name"] for r in answer["results"]]
    code, out, err = run(capsys, "status")
    assert code == 0 and not err and "project notes: returned to this caller" in out
    # Recording there is closed all the same, and does not end up in the repository that is open.
    before = sorted(world.folder.iterdir())
    code, out, err = run(capsys, *ADD, "Keep the pool at 20")
    assert code == 3 and not out and "Nothing was read or" in err
    assert sorted(world.folder.iterdir()) == before


def test_machine_wide_notes_do_not_depend_on_a_folder_for_the_project(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def none(*_: object, **__: object) -> None:
        raise AssertionError("the project was looked for")

    monkeypatch.setattr(stores, "project_stores", none)
    code, out, err = run(capsys, "find", "cache", "--scope", "machine", "--json")
    assert code == 0 and not err and json.loads(out)["project"] is None
    code, _, err = run(capsys, *ADD, "Keep the pool at 20", "--scope", "machine")
    assert code == 1 and "memory_private_list_required" in err


def test_the_notes_an_old_script_moved_are_still_found(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = world.home / ".local/state/agent-harness/memory/archive"
    old = archive / "run-20261221T051614Z" / world.folder.parent.name / "notes"
    old.mkdir(parents=True)
    said = NOTE.format(
        name="old-plan", description="The numbat plan", kind="project", body="x"
    )
    (old / "old-plan.md").write_text(said)
    theirs = old.parent.parent / "-another-project" / "notes"
    theirs.mkdir(parents=True)
    (theirs / "their-plan.md").write_text(said.replace("old-plan", "their-plan"))
    assert run(capsys, "find", "numbat")[1].startswith("No note matched.")
    code, out, _ = run(capsys, "find", "numbat", "--archived", "--json")
    (only,) = json.loads(out)["results"]
    assert code == 0 and only["path"] == str(old / "old-plan.md")
    assert only["standing"] == "moved"
    assert (
        "moved out of its folder in run-20261221T051614Z"
        in (run(capsys, "find", "numbat", "--archived")[1])
    )
    # Back in its folder with every byte it is given from there. Changed there, both are different notes.
    back = world.folder / "old-plan.md"
    back.write_bytes((old / "old-plan.md").read_bytes())
    code, out, _ = run(capsys, "find", "numbat", "--archived")
    assert out.startswith("No note matched.") and "without --archived" in out
    back.write_text(back.read_text() + "One more line.\n")
    assert str(old / "old-plan.md") in run(capsys, "find", "numbat", "--archived")[1]
    # The archive is there also for a project that has no folder of its own any more.
    back.unlink()
    world.folder.rename(tmp_path / "elsewhere")
    assert str(old / "old-plan.md") in run(capsys, "find", "numbat", "--archived")[1]
    # Who does not get the project's notes does not get these either.
    world.readers("claude")
    world.be("codex")
    code, out, err = run(capsys, "find", "numbat", "--archived")
    assert code == 0 and "numbat" not in out + err


def test_help_does_not_load_the_rule_for_credentials() -> None:
    """It takes longer to load than everything else that help needs."""
    said = "import sys, harness_cli; harness_cli.main(['memory', '--help']); print(*sys.modules)"
    done = subprocess.run(
        [sys.executable, "-c", said], capture_output=True, text=True, check=True
    )
    assert "harness_core.memory.ask" in done.stdout.split()
    assert "harness_core.credential_text" not in done.stdout.split()


def test_usage_errors_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert harness_cli.main(["memory", "find"]) == 2
    assert harness_cli.main(["memory", "find", "x", "--limit", "0"]) == 2
    assert harness_cli.main(["memory", "find", "x", "--limit", "51"]) == 2
    many = [f"w{number}" for number in range(ask.MOST_WORDS + 1)]
    assert harness_cli.main(["memory", "find", *many]) == 2
    assert "at most 200 different words" in capsys.readouterr().err
    for gone in ("map", "retire --days 3", "status --all-projects", "find x --fresh"):
        assert harness_cli.main(["memory", *gone.split()]) == 2
    capsys.readouterr()
    assert harness_cli.main(["--help"]) == 0
    assert "(find, status, add, retire)" in capsys.readouterr().out
    assert harness_cli.main(["memory", "find", "--help"]) == 0
    said = " ".join(capsys.readouterr().out.split())
    assert "in your own words and add five to ten related words, in any order" in said
    # Each of the two places to search says which question belongs to the other.
    for argv, other in (
        (["memory", "find", "--help"], "harness history find"),
        (["history", "find", "--help"], "harness memory find"),
    ):
        assert harness_cli.main(argv) == 0
        assert other in " ".join(capsys.readouterr().out.split())
