"""`harness memory` end to end, in an isolated home: find, status, add and retire. Every note is synthetic."""

import io
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths
from harness_core.memory import index, notes, policy, startmap, stores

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
    assert answer["project"] == {
        "available": True,
        "readers": list(policy.DEFAULT_PROJECT_READERS),
    }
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
    code, out, _ = run(capsys, "find", "rollback")
    # Whoever finds nothing here hears where the words themselves may be.
    assert out.startswith("No note matched.") and "harness history find WORDS" in out
    assert "harness history find" not in run(capsys, "find", "cache")[1]
    with open(world.folder / "release-steps.md", "a") as handle:
        handle.write("appended zeppelin\n")
    assert run(capsys, "find", "zeppelin")[1].startswith("No note matched.")
    assert "release-steps" in run(capsys, "find", "zeppelin", "--fresh")[1]
    # A returned note is checked against its file: one rewritten in place is read again before it is shown.
    assert "release-steps" in run(capsys, "find", "zeppelin")[1]
    with open(world.folder / "release-steps.md", "w") as handle:
        handle.write("---\nname: release-steps\n---\nNo airships here.\n")
    assert run(capsys, "find", "zeppelin")[1].startswith("No note matched.")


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
    assert run(capsys, "status", "--all-projects")[0] == 3
    # Nothing was indexed for a caller who may not read: no cache exists for the project store.
    assert not (world.home / ".local/state/agent-harness/memory/stores").exists()


UNSAID = {
    "no table": {},
    "a policy file without one": {"app": "[handoff]\nage_minutes = 90\n"},
    "an empty table": {"app": "[memory]\n"},
    "a table about other things": {"app": "[memory]\nretire_after_days = 30\n"},
    "a container without one": {"": "[handoff]\nage_minutes = 90\n"},
}
"""Policy files by the folder they are in, none of which says who reads."""
UNREADABLE = {
    "an unknown name": {"app": '[memory]\nproject_readers = ["everyone"]\n'},
    "an unknown key": {"app": '[memory]\nproject_readers = ["any"]\nreaders = 1\n'},
    "no list": {"app": '[memory]\nproject_readers = "any"\n'},
    "no TOML": {"app": '[memory]\nproject_readers = ["any"\n'},
    "no table": {"app": "memory = 3\n"},
    "in the container": {"": '[memory]\nproject_readers = ["any"]\nmap_bytes = 1\n'},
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
        for argv in (("find", "build"), ("status",), ("retire",), ("map",)):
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
    assert store["unopened"] == 1 and store["oversize"] == 0
    index_file: dict[str, Any] = store["index_file"]
    assert index_file["bytes"] == 16_351 and index_file["lines"] == 51
    assert index_file["budget_bytes"] == 20_000 and index_file["warning"] is True
    assert report["machine"]["notes"] == 0
    assert report["policy"]["project_readers"] == list(policy.DEFAULT_PROJECT_READERS)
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
    assert lines[1] == (
        "   db-access: [line 3 of db-access.md is not shown: it matches a credential pattern]"
    )
    assert lines[3] == (
        "   left out: 3 line(s) of this note match a credential pattern and are neither indexed nor shown"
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
    assert (
        "lines left out of the search (they match a credential pattern): 3"
        in everything
    )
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
    assert json.loads(run(capsys, "status", "--json")[1])["machine"]["notes"] == 2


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


def test_add_replaces_a_note_and_keeps_the_old_one_out_of_ordinary_results(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    old = world.folder / "build-cache.md"
    before = old.read_bytes()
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
    assert Path(answer["archived"]).read_bytes() == before and not old.exists()
    assert "  supersedes: build-cache\n" in new.read_text()
    found = run(capsys, "find", "build", "cache")[1]
    assert str(new) in found and str(old) not in found
    # By name or by the path `find` printed: both name the note to replace.
    code, out, _ = run(
        capsys, "add", "--type", "feedback", "--name", "cache-location", "--description",
        "Third ruling", "--replaces", "cache-location",
    )  # fmt: skip
    assert code == 0 and "replaced: " in out and "kept at " in out
    assert "Third ruling" in new.read_text()
    code, _, err = run(capsys, *ADD, "x", "--replaces", "no-such-note")
    assert code == 1 and "memory_note_not_found" in err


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
        and "line=10" in err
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
    assert harness_cli.main(["memory", "add", "--from", "x"]) == 2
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
    world.note(
        "client-pool", "What Zorblatt Industries asked for", "Thirty connections."
    )
    code, out, err = run(capsys, "add", "--scope", "machine", "--from", "client-pool")
    assert code == 1 and "memory_note_not_shareable" in err and "Zorblatt" not in err
    assert not list(machine.iterdir())
    code, out, err = run(capsys, *wide)
    assert (code, out, err) == (
        0,
        f"recorded: {machine / 'pool-size.md'}  (machine-wide)\n",
        "",
    )
    code, out, err = run(
        capsys,
        "add",
        "--scope",
        "machine",
        "--from",
        str(world.folder / "release-steps.md"),
    )
    assert code == 0 and not err and (machine / "release-steps.md").is_file()
    # A note that never said what type it is needs one to be recorded.
    (world.folder / "untyped.md").write_text("Just some lines.\n")
    untyped = ("add", "--scope", "machine", "--from", "untyped")
    code, out, err = run(capsys, *untyped)
    assert code == 1 and "memory_type_invalid" in err and "--type: user, " in err
    code, out, err = run(capsys, *untyped, "--type", "reference", "--description", "x")
    assert code == 0 and (machine / "untyped.md").is_file()
    copied = notes.parse((machine / "release-steps.md").read_text(), stem="x")
    assert (copied.type, copied.description) == ("project", "How a release is cut")
    assert "Clear the cache first." in copied.body
    assert (
        world.folder / "release-steps.md"
    ).is_file()  # the project note stays where it was
    # Any caller in any project gets them.
    (world.checkout / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["claude"]\n'
    )
    world.be("codex")
    os.utime(machine, (1_700_000_000, 1_700_000_000))
    found = run(capsys, "find", "pool", "release")[1]
    assert (
        "pool-size.md  (machine-wide)" in found
        and "release-steps.md  (machine-wide)" in found
    )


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


def test_retire_is_a_dry_run_until_apply_and_undo_puts_everything_back(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    old = aged(world, "migration-status", 100)
    labelled = aged(world, "first-approach", 0, "SUPERSEDED by the pooler", "reference")
    aged(world, "standing", 100, "Owner ruling on rollbacks")
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text(
        "- [Migration](migration-status.md) — where it stood\n"
        "- [Cache](build-cache.md) — still current\n"
        "- [First](first-approach.md) and [Cache](build-cache.md)\n"
    )
    before = files_of(world.folder)
    code, out, err = run(capsys, "retire")
    assert code == 0 and not err
    assert f"project store: {world.folder}" in out
    assert (
        "notes: 5; would move 2 (status 1, labelled 1); kept though old or labelled: 0 linked from a "
        "current note, 1 with a standing-rule word, 0 list(s)" in out
    )
    assert f"status    {old}" in out and f"labelled  {labelled}" in out
    assert (
        "dry run: nothing was changed (2 note(s) in 1 store(s), older than 60 days or labelled)"
        in out
    )
    assert files_of(world.folder) == before
    assert not (world.home / ".local/state/agent-harness/memory/archive").exists()
    # A longer limit keeps the status note; the labelled one goes whatever its age.
    assert (
        "would move 1 (status 0, labelled 1)"
        in run(capsys, "retire", "--days", "365")[1]
    )

    code, out, err = run(capsys, "retire", "--apply")
    assert code == 0 and not err
    assert "moved 2 of 2 chosen (status 1, labelled 1)" in out
    assert (
        "index and lists: 1 file(s) edited, 1 line(s) dropped, 1 link(s) reworded"
        in out
    )
    name = next(line for line in out.splitlines() if line.startswith("run: ")).rsplit(
        "/", 1
    )[1]
    assert f"to bring it back: harness memory retire --undo {name} --apply" in out
    assert not old.exists() and not labelled.exists()
    assert index_file.read_text() == (
        "- [Cache](build-cache.md) — still current\n"
        "- First (archived) and [Cache](build-cache.md)\n"
        "- Older notes are archived, not deleted. Ask for them: `harness memory find --archived WORDS`.\n"
    )
    # Out of ordinary results, and found when asked for.
    assert run(capsys, "find", "migration")[1].startswith("No note matched.")
    code, out, err = run(capsys, "find", "--archived", "migration")
    lines = out.splitlines()
    kept = world.home / ".local/state/agent-harness/memory/archive" / name
    assert code == 0 and not err
    assert lines[0].startswith("1. project  2026-12-02  " + str(kept))
    assert lines[0].endswith("/notes/migration-status.md")
    assert lines[1] == f"   archived in {name}; it was {old}"
    assert "read them as history" in lines[-1] and "retire --list" in lines[-1]
    answer = json.loads(run(capsys, "find", "--archived", "pooler", "--json")[1])
    assert answer["results"][0]["archived"] == {"run": name, "was": str(labelled)}
    # Only the archive is searched when it is asked for.
    assert run(capsys, "find", "--archived", "build", "cache")[1].startswith(
        "No note matched."
    )

    code, out, _ = run(capsys, "retire", "--list")
    assert (code, out) == (
        0,
        f"{name}  harness memory retire: moved 2, put back 0, files edited 1, edits taken back 0\n",
    )
    after = files_of(world.folder)
    code, out, err = run(capsys, "retire", "--undo", name)
    assert code == 0 and not err
    assert f"{name}: would put back 2 note(s) and 1 edited file(s)" in out
    assert (
        f"dry run: nothing was changed. To do it: harness memory retire --undo {name} --apply"
        in out
    )
    assert files_of(world.folder) == after
    code, out, err = run(capsys, "retire", "--undo", name, "--apply")
    assert (
        code == 0
        and not err
        and f"{name}: put back 2 note(s) and 1 edited file(s)" in out
    )
    assert files_of(world.folder) == before
    assert old.stat().st_mtime == 1_600_000_000 - 100 * DAY
    assert run(capsys, "find", "--archived", "migration", "--fresh")[1].startswith(
        "No note matched."
    )
    assert str(old) in run(capsys, "find", "migration", "--fresh")[1]
    code, out, _ = run(capsys, "retire", "--undo", name, "--apply", "--json")
    again = json.loads(out)
    assert code == 0 and again["restored"] == [] and again["already"] == 3
    assert (
        "moved 2, put back 2, files edited 1, edits taken back 1"
        in run(capsys, "retire", "--list")[1]
    )


def test_undo_names_what_it_left_and_says_so_with_its_exit_status(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    old = aged(world, "migration-status", 100)
    out = run(capsys, "retire", "--apply", "--json")[1]
    report = json.loads(out)
    assert report["applied"] and report["stores"][0]["moved"] == [str(old)]
    old.write_text("a new note took the name\n")
    code, out, err = run(capsys, "retire", "--undo", report["run"], "--apply")
    assert code == 1 and not err
    assert "put back 0 note(s) and 0 edited file(s)" in out
    assert f"left as it is (1): not what the run left there\n  occupied: {old}" in out
    assert old.read_text() == "a new note took the name\n"
    code, _, err = run(capsys, "retire", "--undo", "run-that-never-was")
    assert code == 1 and "memory_run_not_found" in err and "retire --list" in err
    code, _, err = run(capsys, "retire", "--undo", "../../etc")
    assert code == 1 and "memory_run_not_found" in err


def test_retire_all_projects_refusals_and_usage(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    aged(world, "migration-status", 100)
    other = world.home / ".claude" / "projects" / "-another-project" / "memory"
    other.mkdir(parents=True)
    for name, at in (("today", 1_600_000_000), ("long-ago", 1_600_000_000 - 90 * DAY)):
        (other / f"{name}.md").write_text(
            NOTE.format(name=name, description=name, kind="project", body="Text.")
        )
        os.utime(other / f"{name}.md", (at, at))
    code, out, _ = run(capsys, "retire", "--all-projects", "--json")
    report = json.loads(out)
    assert code == 0 and not report["applied"] and report["run"] is None
    assert sorted(
        (s["folder"], len(s["would_move"])) for s in report["stores"]
    ) == sorted([(str(world.folder), 1), (str(other), 1)])
    code, out, _ = run(capsys, "retire", "--all-projects", "--apply", "--json")
    report = json.loads(out)
    assert sum(len(s["moved"]) for s in report["stores"]) == 2 and report["run"]
    assert not (other / "long-ago.md").exists() and (other / "today.md").exists()
    # One run for the whole command.
    listed = json.loads(run(capsys, "retire", "--list", "--json")[1])
    assert listed["total"] == 1 and listed["runs"][0]["moved"] == 2
    assert run(capsys, "retire", "--apply")[1].endswith("Nothing to retire.\n")
    # A caller the workspace does not let read project notes changes nothing.
    world.readers("claude", "shell")
    world.be("codex")
    for argv in (
        ("retire",),
        ("retire", "--apply"),
        ("retire", "--undo", report["run"], "--apply"),
    ):
        code, out, err = run(capsys, *argv)
        assert code == 3 and not out and "Nothing was read or changed." in err
    world.be("claude")
    for argv in (
        ("retire", "--list", "--apply"),
        ("retire", "--list", "--undo", "x"),
        ("retire", "--undo", "x", "--days", "3"),
        ("retire", "--list", "--all-projects"),
        ("retire", "--days", "0"),
    ):
        assert harness_cli.main(["memory", *argv]) == 2
    capsys.readouterr()


def test_a_replaced_note_is_found_in_the_archive_and_its_links_follow_the_new_one(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.note(
        "pool-notes",
        "What uses the pool",
        "See [[build-cache]] and [it](build-cache.md).",
    )
    old = world.folder / "build-cache.md"
    code, out, err = run(
        capsys, "add", "--type", "feedback", "--name", "cache-location", "--description",
        "The build cache lives in the state folder", "--replaces", "build-cache",
    )  # fmt: skip
    assert code == 0 and not err
    assert (
        f"links now point at the new note in: {world.folder / 'pool-notes.md'}" in out
    )
    assert (
        (world.folder / "pool-notes.md")
        .read_text()
        .endswith("See [[cache-location]] and [it](cache-location.md).\n")
    )
    code, out, _ = run(capsys, "find", "--archived", "outside", "checkout")
    assert (
        code == 0
        and f"; it was {old}" in out
        and "build-cache: Keep the build cache" in out
    )
    assert run(capsys, "find", "outside", "checkout", "--fresh")[1].startswith(
        "No note matched."
    )
    name = json.loads(run(capsys, "retire", "--list", "--json")[1])["runs"][0]
    assert (name["tool"], name["moved"], name["files_edited"]) == (
        "harness memory add",
        1,
        1,
    )
    code, out, _ = run(capsys, "retire", "--undo", name["run"], "--apply")
    assert code == 0 and "put back 1 note(s) and 1 edited file(s)" in out
    assert (
        f"still there, beside the note it replaced: {world.folder / 'cache-location.md'}"
        in out
    )
    assert (
        old.is_file()
        and "See [[build-cache]] and [it](build-cache.md)."
        in (world.folder / "pool-notes.md").read_text()
    )


def test_an_archived_machine_wide_note_is_returned_only_while_it_passes_the_private_list(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    private = world.home / ".config/agent-harness/leak-denylist.txt"
    private.parent.mkdir(parents=True)
    private.write_text("Zorblatt Industries\n")
    wide = ("add", "--scope", "machine", "--type", "reference", "--name", "pool-size")
    assert (
        run(capsys, *wide, "--description", "The pool of the Quokka service is 20")[0]
        == 0
    )
    code, out, err = run(
        capsys, *wide, "--description", "The pool is 30 now", "--replaces", "pool-size"
    )
    assert code == 0 and not err and "replaced: " in out
    world.be("codex")
    found = run(capsys, "find", "--archived", "quokka")[1]
    assert "pool-size.md  (machine-wide)" in found and "archived in run-" in found
    assert "The pool is 30 now" not in found
    # The private list grows: what was archived before is screened against it as it is now.
    private.write_text("Zorblatt Industries\nQuokka\n")
    code, out, err = run(capsys, "find", "--archived", "quokka", "--fresh")
    assert code == 0 and out.startswith("No note matched.")
    assert "1 machine-wide note(s) withheld" in err and "Quokka" not in err


HAND = "- [Build cache](build-cache.md) — written by hand\n"
OPT_IN = "[memory]\ngenerated_map = true\nmap_bytes = 1024\n"


def test_map_prints_everywhere_and_is_written_only_where_the_workspace_opted_in(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text(HAND)
    code, out, err = run(capsys, "map")
    assert code == 0 and not err and startmap.is_generated(out)
    assert (
        "`harness memory find WORDS`" in out
        and "- 2 note(s): feedback 1, project 1." in out
    )
    assert (
        "- [build-cache](build-cache.md) — Keep the build cache outside the checkout"
        in out
    )
    assert len(out.encode()) <= 2048 and index_file.read_text() == HAND
    code, out, err = run(capsys, "map", "--write")
    assert code == 1 and not out and "memory_map_not_opted_in" in err
    assert "generated_map = true" in err and index_file.read_text() == HAND
    # Nothing else writes it either: not a question, not a status, not a new note.
    for argv in (("find", "cache"), ("status",), (*ADD, "Keep the pool at 20")):
        assert run(capsys, *argv)[0] == 0
    assert index_file.read_text() == HAND
    code, _, err = run(capsys, "map", "--restore")
    assert code == 1 and "memory_map_no_history" in err

    (world.checkout / ".harness.toml").write_text(OPT_IN)
    code, out, err = run(capsys, "map", "--write")
    assert (
        code == 0 and err == f"memory: the start map was written again: {index_file}\n"
    )
    assert f"{index_file}: " in out and "of 1,024 bytes, 2 note(s) named" in out
    assert "the file that was there is kept at " in out and "map --restore" in out
    written = index_file.read_text()
    assert startmap.is_generated(written) and len(written.encode()) <= 1024
    code, out, err = run(capsys, "map", "--write")
    assert (
        code == 0 and not err and "it already said this, so nothing was written" in out
    )
    # A question and a status still write nothing; a new note writes it again, and says so once.
    before = index_file.stat().st_mtime_ns
    for argv in (("find", "cache", "--fresh"), ("status",)):
        assert run(capsys, *argv)[0] == 0
    assert index_file.stat().st_mtime_ns == before
    code, out, err = run(
        capsys, *ADD[:4], "pool-rule", "--description", "Keep the pool at 20"
    )
    assert (
        code == 0 and err == f"memory: the start map was written again: {index_file}\n"
    )
    assert "[pool-rule](pool-rule.md) — Keep the pool at 20" in index_file.read_text()

    code, out, err = run(capsys, "map", "--restore")
    assert code == 0 and not err and out.startswith(f"restored: {index_file} (from ")
    assert "generated_map = true" in out and index_file.read_text() == HAND
    assert harness_cli.main(["memory", "map", "--write", "--restore"]) == 2
    world.be("codex")
    (world.checkout / ".harness.toml").write_text(
        OPT_IN + 'project_readers = ["claude"]\n'
    )
    for argv in (("map",), ("map", "--write"), ("map", "--restore")):
        code, out, err = run(capsys, *argv)
        assert code == 3 and not out and "Nothing was read or changed." in err
    assert index_file.read_text() == HAND
    capsys.readouterr()


def test_going_back_says_from_which_day_the_index_is_and_keeps_an_edited_map(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text(HAND)
    (world.checkout / ".harness.toml").write_text(OPT_IN)
    assert run(capsys, "map", "--write")[0] == 0
    today = notes.utc_date(int(time.time()))
    edited = index_file.read_text() + "- [My topic](my-topic.md) — added by a session\n"
    index_file.write_text(edited)
    code, _, err = run(capsys, *ADD, "Keep the pool at 20")
    assert code == 0 and "somebody had edited the map. That version is kept at " in err
    index_file.write_text(edited)
    code, out, _ = run(capsys, "map", "--restore", "--json")
    back = json.loads(out)
    assert code == 0 and index_file.read_text() == HAND
    assert back["until"] == today and Path(back["from"]).read_text() == HAND
    assert Path(back["edited_map_kept"]).read_text() == edited
    code, out, _ = run(capsys, "map", "--restore")
    assert code == 0 and f"kept by hand until {today}" in out
    assert "Notes recorded since are not in it" in out


def test_the_replaced_index_is_found_and_never_takes_the_place_of_a_note(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "Summer" + "2026" + "zq"
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text(
        "# Index\n- [Build cache](build-cache.md) — the wombat machine has the fast disk\n"
        f"- The staging password is {secret}\n"
        + "- cache cache cache src/cache.py\n"
        * 5
    )
    for n in range(6):
        world.note(f"cache-{n}", f"Cache rule {n}", "About the cache.")
    # With no map in its place it is what a session loads anyway, so nobody is sent to it.
    assert json.loads(run(capsys, "find", "wombat", "--json")[1])["kept_index"] == []
    (world.checkout / ".harness.toml").write_text(OPT_IN)
    assert run(capsys, "map", "--write")[0] == 0
    today = notes.utc_date(int(time.time()))
    # A word that no note has. The index is a line of its own, and says from which day it is.
    code, out, _ = run(capsys, "find", "wombat", "zebra")
    assert code == 0 and out.startswith("No note matched.\n")
    assert "harness history find" not in out
    assert (
        f"also in the index that was kept by hand until {today} (words: wombat): "
        in out
    )
    # Words that notes have too: all five places are the notes'.
    code, out, _ = run(capsys, "find", "cache", "--json")
    answer = json.loads(out)
    assert len(answer["results"]) == 5 and answer["more"] is True
    assert all(Path(r["path"]).parent == world.folder for r in answer["results"])
    (was,) = answer["kept_index"]
    assert was["until"] == today and was["words"] == ["cache"]
    assert "wombat machine" in Path(was["path"]).read_text()
    code, out, _ = run(capsys, "find", "--path", "src/cache.py", "--json")
    assert [k["path"] for k in json.loads(out)["kept_index"]] == [was["path"]]
    # The credential rule holds for it, and an edited map is none of these.
    assert json.loads(run(capsys, "find", secret, "--json")[1])["kept_index"] == []
    for file in Path(was["path"]).parent.with_name("kept-index").iterdir():
        assert secret.lower().encode() not in file.read_bytes().lower()
    index_file.write_text(index_file.read_text() + "- a line about the numbat\n")
    assert run(capsys, "map", "--write")[0] == 0
    for argv in (("numbat",), ("wombat", "--archived"), ("wombat", "--type", "user")):
        code, out, _ = run(capsys, "find", *argv, "--json")
        assert code == 0 and json.loads(out)["kept_index"] == []
    # A word that most notes hold leads to no index either.
    with monkeypatch.context() as patched:
        patched.setattr(index, "COMMON_FLOOR", 3)
        assert json.loads(run(capsys, "find", "cache", "--json")[1])["kept_index"] == []
        code, out, _ = run(capsys, "find", "cache", "wombat", "--json")
        assert [k["words"] for k in json.loads(out)["kept_index"]] == [["wombat"]]
    # Switched off again, the index is on its way back to its place.
    (world.checkout / ".harness.toml").write_text("[memory]\ngenerated_map = false\n")
    assert json.loads(run(capsys, "find", "wombat", "--json")[1])["kept_index"] == []


def test_a_map_that_cannot_follow_is_said_and_fails_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.checkout / ".harness.toml").write_text(OPT_IN)
    index_file = world.folder / notes.INDEX_NAME
    index_file.symlink_to(world.home / "elsewhere.md")
    code, out, err = run(capsys, *ADD, "Keep the pool at 20", "--json")
    assert code == 0 and json.loads(out)["map_failed"] == "memory_map_unwritable"
    assert "could not be brought up to date (memory_map_unwritable)" in err
    assert "What this command did stands." in err
    old = aged(world, "migration-status", 100, kind="project")
    code, out, err = run(capsys, "retire", "--apply")
    # Both old status notes went: the note just recorded is newer by years.
    assert code == 0 and not old.exists() and "moved 2 of 2 chosen" in out
    assert "could not be brought up to date" in err


def test_while_the_notes_are_read_for_the_first_time_nobody_hears_that_there_are_none(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index, "BUSY_SECONDS", 0.05)
    (world.checkout / ".harness.toml").write_text(OPT_IN)
    config = paths.resolve({"HOME": str(world.home)})
    (store,) = stores.project_stores(config, world.checkout, env={})
    state = stores.state_dir(config, store)
    asked = (("find", "cache"), ("find", "cache", "--json"))
    # First while the other process makes the file, then while it reads the notes into it.
    for made in (False, True):
        with index.Index(store.folder, state, max_note_bytes=4096) as other:
            holder = sqlite3.connect(other.path, isolation_level=None)
            if not made:
                holder.execute("PRAGMA user_version=0")
            holder.execute("BEGIN IMMEDIATE")
            try:
                for argv in asked:
                    code, out, _ = run(capsys, *argv)
                    assert code == 75 and "for the first time" in out
                    assert "No note matched" not in out
                    assert "--json" not in argv or not json.loads(out)["complete"]
                code, out, _ = run(capsys, "status")
                assert code == 0 and "for the first time" in out
                # What acts on all notes does not act on some of them.
                for argv in (("map",), ("map", "--write"), ("retire", "--apply")):
                    code, _, err = run(capsys, *argv)
                    assert code == 75 and "memory_cache_busy" in err
            finally:
                holder.execute("ROLLBACK")
                if not made:
                    holder.execute(f"PRAGMA user_version={index.FORMAT}")
                holder.close()
    code, out, _ = run(capsys, "find", "cache", "--json")
    assert (
        code == 0 and json.loads(out)["complete"] is True and json.loads(out)["results"]
    )


def held(path: Path) -> sqlite3.Connection:
    """Another process in the middle of reading notes into this cache."""
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_what_was_retired_is_told_when_another_folder_has_to_wait(
    world: World,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(index, "BUSY_SECONDS", 0.05)
    other = tmp_path / "work" / "shop"
    (other / ".git").mkdir(parents=True)
    folder = world.home / ".claude/projects" / stores.folder_name(other) / "memory"
    folder.mkdir(parents=True)
    (folder / "shop.md").write_text("The shop\n")
    old = aged(world, "old-status", 100, kind="project")
    config = paths.resolve({"HOME": str(world.home)})
    found = stores.project_stores(config, tmp_path / "work", env={})
    (shop,) = [store for store in found if store.checkout == other]
    with index.Index(
        folder, stores.state_dir(config, shop), max_note_bytes=4096
    ) as cache:
        world.patch.chdir(tmp_path / "work")
        holder = held(cache.path)
        try:
            code, out, err = run(capsys, "retire", "--apply")
            assert code == 75 and not old.exists()
            assert "to bring it back: harness memory retire --undo" in out
            assert "Nothing was changed" not in out + err
            assert f"reading these notes now (memory_cache_busy): {folder}" in err
            code, out, _ = run(capsys, "retire", "--json")
            answer = json.loads(out)
            assert code == 75 and answer["not_looked_at"] == [str(folder)]
            assert [r["folder"] for r in answer["stores"]] == [str(world.folder)]
        finally:
            holder.close()
    code, out, _ = run(capsys, "retire", "--json")
    assert code == 0 and json.loads(out)["not_looked_at"] == []


def test_a_note_is_replaced_while_another_process_reads_the_notes(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the search for links to the old note needs the cache. That it was left out is said."""
    monkeypatch.setattr(index, "BUSY_SECONDS", 0.05)
    assert run(capsys, "find", "cache")[0] == 0
    config = paths.resolve({"HOME": str(world.home)})
    (store,) = stores.project_stores(config, world.checkout, env={})
    holder = held(stores.state_dir(config, store) / index.FILENAME)
    try:
        code, out, _ = run(
            capsys, *ADD, "Keep the pool at 20", "--replaces", "build-cache"
        )
    finally:
        holder.close()
    assert code == 0 and not (world.folder / "build-cache.md").exists()
    assert "other notes were not searched for links to the old note" in out


def test_notes_that_were_found_are_given_while_the_replaced_index_is_being_read(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index, "BUSY_SECONDS", 0.05)
    (world.checkout / ".harness.toml").write_text(OPT_IN)
    (world.folder / notes.INDEX_NAME).write_text("- The cache was moved in May\n")
    assert run(capsys, "map", "--write")[0] == 0
    config = paths.resolve({"HOME": str(world.home)})
    (store,) = stores.project_stores(config, world.checkout, env={})
    kept = startmap.kept_index(config, store, store.rules)
    assert kept is not None
    with kept:
        holder = held(kept.path)
        try:
            code, out, _ = run(capsys, "find", "cache", "--json")
        finally:
            holder.close()
    answer = json.loads(out)
    assert code == 75 and not answer["complete"] and not answer["kept_index"]
    assert "build-cache" in [r["name"] for r in answer["results"]]
    code, out, _ = run(capsys, "find", "cache", "--json")
    assert code == 0 and json.loads(out)["kept_index"]


def test_where_the_map_is_generated_retire_and_undo_write_it_again_instead_of_editing_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.checkout / ".harness.toml").write_text(OPT_IN)
    old = aged(world, "migration-status", 100, kind="project")
    world.note("who", "Prefers short answers", "Text.", "user")
    index_file = world.folder / notes.INDEX_NAME
    index_file.write_text("- [Migration](migration-status.md) — by hand\n")
    code, out, err = run(capsys, "retire", "--apply", "--json")
    report = json.loads(out)
    assert (
        code == 0 and err == f"memory: the start map was written again: {index_file}\n"
    )
    # The hand-written file was not edited line by line: it was kept whole and replaced.
    assert report["stores"][0]["edited"] == [] and report["stores"][0]["moved"] == [
        str(old)
    ]
    text = index_file.read_text()
    assert startmap.is_generated(text) and "migration-status" not in text
    assert "- [who](who.md) — Prefers short answers" in text
    history = list(
        (world.home / ".local/state/agent-harness/memory/stores").glob(
            "*/map-history/*.md"
        )
    )
    assert [p.read_text() for p in history] == [
        "- [Migration](migration-status.md) — by hand\n"
    ]
    code, out, err = run(capsys, "retire", "--undo", report["run"], "--apply")
    assert (
        code == 0 and err == f"memory: the start map was written again: {index_file}\n"
    )
    assert old.is_file() and startmap.is_generated(index_file.read_text())
    assert "- 4 note(s): user 1, feedback 1, project 2." in index_file.read_text()


def test_the_opt_in_is_this_workspaces_and_never_replaces_another_projects_index(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.checkout / ".harness.toml").write_text(OPT_IN)
    aged(world, "migration-status", 100)
    other = world.home / ".claude" / "projects" / "-another-project" / "memory"
    other.mkdir(parents=True)
    for name, at in (("today", 1_600_000_000), ("long-ago", 1_600_000_000 - 90 * DAY)):
        (other / f"{name}.md").write_text(
            NOTE.format(name=name, description=name, kind="project", body="Text.")
        )
        os.utime(other / f"{name}.md", (at, at))
    (other / notes.INDEX_NAME).write_text(
        "- [Long ago](long-ago.md)\n- [Today](today.md)\n"
    )
    code, _, err = run(capsys, "retire", "--all-projects", "--apply")
    assert code == 0
    assert (
        err
        == f"memory: the start map was written again: {world.folder / notes.INDEX_NAME}\n"
    )
    assert startmap.is_generated((world.folder / notes.INDEX_NAME).read_text())
    # The other project did not opt in through this workspace: its index is only kept right, by hand.
    assert (other / notes.INDEX_NAME).read_text() == (
        "- [Today](today.md)\n"
        "- Older notes are archived, not deleted. Ask for them: `harness memory find --archived WORDS`.\n"
    )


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
        code, out, err = run(capsys, "retire", "--days", "1")
        assert code == 0 and str(folder) not in out and "notes of shop" in err
    # What is about the refused repository alone is refused whole.
    world.patch.chdir(other)
    for argv in (("map",), (*ADD, "x")):
        code, out, _ = run(capsys, *argv)
        assert code == 3 and not out, argv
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
    assert run(capsys, "find", "violetleaf")[0] == 0  # there is a cache of it now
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
        assert code in (0, 3), argv

    # A session of the open project that was told to use the other's folder, by what it inherits.
    world.patch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", world.folder.parent.name)
    for argv in (("find", "violetleaf"), ("map",), ("status",), ("retire",)):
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
    for argv in (("find", "violetleaf"), ("map",), ("status",), ("status", "--json")):
        kept_from("codex", *argv)
    kept_from("codex", "status", "--all-projects")
    # Nor can the folder be named any more, on the command line or in a policy file.
    for where in (world.folder, world.folder / "..", world.home / ".local/state"):
        code, out, _ = run(capsys, "find", "violetleaf", "--dir", str(where))
        assert code == 2 and not out
    (mine / ".harness.toml").write_text(f'[memory]\ndir = "{world.folder}"\n')
    code, out, err = run(capsys, "find", "violetleaf")
    assert code == 1 and not out and "key=memory.dir" in err
    own.unlink()
    assert files_of(world.home) == before  # and no cache was made on the way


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
    assert run(capsys, "retire")[::2] == (0, "")
    # Recording there is closed all the same, and does not end up in the repository that is open.
    before = sorted(world.folder.iterdir())
    for argv in ((*ADD, "Keep the pool at 20"), ("map",)):
        code, out, err = run(capsys, *argv)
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


def test_other_projects_are_for_a_claude_session_or_a_person(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.readers("any")
    aged(world, "migration-status", 100)
    other = world.home / ".claude" / "projects" / "-another-project" / "memory"
    other.mkdir(parents=True)
    note = other / "their-plan.md"
    note.write_text(
        NOTE.format(
            name="their-plan", description="OBSOLETE plan", kind="project", body="x"
        )
    )
    code, out, _ = run(capsys, "retire", "--all-projects", "--apply", "--json")
    done = json.loads(out)
    assert code == 0 and not note.exists() and len(done["stores"]) == 2
    note.write_text(
        NOTE.format(name="their-plan", description="A plan", kind="project", body="x")
    )
    for provider in ("codex", "t3"):
        world.be(provider)
        for argv in (
            ("status", "--all-projects"),
            ("retire", "--all-projects"),
            ("retire", "--undo", done["run"]),
            ("retire", "--undo", done["run"], "--apply"),
        ):
            code, out, err = run(capsys, *argv)
            assert code == 3 and not out and "-another-project" not in err, argv
            assert "1 other project(s)" in err
        # Its own project's notes it gets as before.
        assert run(capsys, "find", "cache")[0] == 0
        assert run(capsys, "retire")[0] == 0
        # And it takes back what it did to them itself.
        mine = aged(world, f"plan-of-{provider}", 100)
        own_run = json.loads(run(capsys, "retire", "--apply", "--json")[1])["run"]
        assert not mine.exists()
        assert run(capsys, "retire", "--undo", own_run, "--apply")[0] == 0
        assert mine.exists()
    for provider in ("shell", "claude"):
        world.be(provider)
        assert run(capsys, "status", "--all-projects")[0] == 0
        code, out, _ = run(capsys, "retire", "--undo", done["run"])
        assert code == 1 and "occupied: " in out and "would put back" in out


def test_usage_errors_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert harness_cli.main(["memory", "find"]) == 2
    assert harness_cli.main(["memory", "find", "x", "--limit", "0"]) == 2
    assert harness_cli.main(["memory", "find", "x", "--limit", "51"]) == 2
    capsys.readouterr()
    assert harness_cli.main(["--help"]) == 0
    assert "  memory " in capsys.readouterr().out
    # Each of the two places to search says which question belongs to the other.
    for argv, other in (
        (["memory", "find", "--help"], "harness history find"),
        (["history", "find", "--help"], "harness memory find"),
    ):
        assert harness_cli.main(argv) == 0
        assert other in " ".join(capsys.readouterr().out.split())
