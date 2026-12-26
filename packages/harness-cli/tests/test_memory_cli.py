"""`harness memory` end to end, in an isolated home: find, status, add and retire. Every note is synthetic."""

import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, t3_runs, threads
from harness_core.memory import moments, notes, policy, stores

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
@pytest.mark.parametrize("files", [*UNSAID.values()][:2], ids=[*UNSAID][:2])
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


def test_a_lesson_comes_with_the_order_that_says_nothing_of_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    line = "Moment: order. Not for: review, reader. Unless: how others, prior art."
    body = "First step: look.\n\n**Why:** asked for."
    path = world.note("look-first", "Look first", f"{line}\n\n{body}")
    everywhere = machine_notes(world, "Nobody Known")

    def for_all(name: str, body: str) -> None:
        note = NOTE.format(name=name, description=name, kind="feedback", body=f"{body}\n\n**Why:** asked for.")  # fmt: skip
        (everywhere / f"{name}.md").write_text(note)

    for_all("is-it", "Moment: reading.\n\nIs it that?")
    # A note for all machines can have the name of one of the project.
    for_all("look-first", "Moment: order. Not for: review. Unless: never.\n\nAsk who holds it.")  # fmt: skip
    config = paths.resolve()
    title: dict[str, str] = {}
    texts: dict[str, list[str]] = {}

    def came(me: str, message: str) -> threads.Came:
        return threads.Came(title[me], "", "first", texts[me][0])

    def lately(me: str, sender: str) -> list[tuple[str, str, str]]:
        return [("", f"2026-12-26T0{n}:00:00Z", text) for n, text in enumerate(texts[me])][::-1]  # fmt: skip

    def model_at(sender: str, when: Any) -> t3_runs.ModelAt:
        # The sender has changed its provider since the first hour.
        return t3_runs.ModelAt("codex" if when.hour == 0 else "gemini", "m", "executed")

    world.patch.setattr(threads, "came", came)
    world.patch.setattr(threads, "lately", lately)
    world.patch.setattr(t3_runs, "model_at", model_at)
    mark = '[T3 Code: the agent in T3 thread "lead" sent this message, not the user.]'

    def comes(me: str, text: str, name: str = "A new page", **more: Any) -> tuple[str, list[Any]]:  # fmt: skip
        title.setdefault(me, name)
        texts.setdefault(me, []).append(text)
        payload = {"cwd": str(world.checkout), "prompt": f"{mark}\n\n{text}", **more}
        later: list[Any] = []
        return moments.come(config, "claude", payload, me, later), later

    def got(*args: str, **more: Any) -> str:
        said, later = comes(*args, **more)
        return "\n\n".join(filter(None, [said, *(one() for one in later)]))

    said = got("one", "Build it.")
    assert "First step: look." in said and "Ask who holds it." in said
    assert "Different from the order:" in said
    # Once in each thread is enough, also if a new piece comes. What isn't an order gets nothing.
    assert not got("one", "A new piece for you: a page.")
    assert not got("one", "Thanks.")
    # Another message can come right behind the first one, before that is noted. A person's own gets nothing.
    first, second = comes("two", "Build it."), comes("two", "Your next piece: a list.")
    assert "Ask who holds it." in first[0] and not second[0]
    assert [one() for one in first[1] + second[1]] == ["First step: look.", ""]
    assert not got("three", "Build it.", prompt="Build it.")
    form = "Asked: Seen: Not done: Different from the order:"
    assert got("four", f"See How Others do it. {form}") == "Ask who holds it."
    # Whoever reads is asked with each new piece, also if only their first order says that they read.
    role = "Act as the review sub-agent for this task.\n\n"
    assert got("five", f"{role}Read it.", "Sums") == "Is it that?"
    assert got("five", "Now read 1a2b3c4d5e.") == "Is it that?"
    assert not got("five", "Thank you.")
    status = run(capsys, "status")[1]
    assert "is-it: said with 2 messages that lacked it (1 from codex, 1 from gemini), 0 had" in status  # fmt: skip
    assert "look-first (project): said with 2 messages that lacked it (2 from codex), 1 had" in status  # fmt: skip
    assert "look-first: said with 3 messages that lacked it (3 from codex), 0 had" in status  # fmt: skip
    assert "the hand-in lines: said with 2 messages" in status
    # A retired lesson says nothing any more, and one that was changed says the new thing.
    assert run(capsys, "retire", str(path))[0] == 0
    for_all("look-first", "Moment: order.\n\nAsk them first.")
    said = got("six", "Build it.")
    assert "look." not in said and "Ask them first." in said and "who holds" not in said
