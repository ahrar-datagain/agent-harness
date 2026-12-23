"""Saying which notes are no longer current, and taking it back. Every note and name here is synthetic."""

import os
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import folders, index, policy, record, retire, stores

T0 = 1_800_000_000
DAY = 86_400


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.Store("project", folder, True)


def note(
    store: stores.Store,
    name: str,
    *,
    kind: str = "project",
    days: int = 0,
    body: str = "",
    description: str = "",
) -> Path:
    path = store.folder / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    said = description or f"About {Path(name).name}"
    path.write_text(
        f"---\nname: {Path(name).name}\ndescription: {said}\nmetadata:\n  type: {kind}\n---\n\n{body}\n"
    )
    at = T0 - days * DAY
    os.utime(path, (at, at))
    return path


def planned(
    config: paths.HarnessPaths, store: stores.Store, days: int = 60
) -> tuple[retire.Plan, int]:
    known = record.load(config, store)
    with index.Index(config, store, retired=known.retired) as cache:
        cache.look()
        before = cache.statements
        plan = retire.plan(cache, days=days)
        return plan, cache.statements - before


def carried_out(config: paths.HarnessPaths, store: stores.Store, run: str) -> list[str]:
    plan, _ = planned(config, store)
    with record.writing(config, store) as writer:
        retire.apply(writer, run, plan.chosen)
    return [chosen.rel for chosen in plan.chosen]


def undone(
    config: paths.HarnessPaths, store: stores.Store, run: str, *, apply: bool = True
) -> retire.Undone:
    if not apply:
        return retire.undo(None, store, record.load(config, store), run)
    with record.writing(config, store) as writer:
        return retire.undo(writer, store, writer.record, run)


def snapshot(store: stores.Store) -> dict[str, tuple[bytes, int, int]]:
    return {
        p.relative_to(store.folder).as_posix(): (
            p.read_bytes(),
            p.stat().st_mtime_ns,
            p.stat().st_ctime_ns,
        )
        for p in sorted(store.folder.rglob("*"))
        if p.is_file() and folders.AREA not in p.parts
    }


def a_project(store: stores.Store) -> None:
    """One of everything the rules tell apart."""
    note(store, "newest")
    note(store, "old-status", days=100)
    note(store, "recent-status", days=30, body="Builds on [[old-linked]].")
    note(store, "old-feedback", kind="feedback", days=400)
    note(store, "old-standing", days=100, description="Owner ruling on the cache")
    said = "SUPERSEDED by the new flow"
    note(store, "labelled-ref", kind="reference", description=said)
    first = "# OBSOLETE: the first approach"
    note(store, "labelled-heading", kind="feedback", body=first)
    note(store, "old-linked", days=100)
    many = "\n".join(f"- [[topic-{n}]]" for n in range(10))
    note(store, "plans", days=100, body=f"- [[old-status]]\n{many}")
    (store.folder / "api-token-notes.md").write_text("never opened\n")
    os.utime(store.folder / "api-token-notes.md", (T0 - 900 * DAY, T0 - 900 * DAY))
    (store.folder / "MEMORY.md").write_text(
        "- [Old status](old-status.md) — where it stood\n"
        "- [Newest](newest.md) — today\n"
        "- see [[old-linked]] and [it](./labelled-ref.md)\n"
    )


def test_what_retires_and_what_stays(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a_project(store)
    before = snapshot(store)
    plan, statements = planned(config, store)
    chosen = [
        ("old-linked.md", "status"),
        ("old-status.md", "status"),
        ("labelled-heading.md", "labelled"),
        ("labelled-ref.md", "labelled"),
    ]
    assert [(note.rel, note.why) for note in plan.chosen] == chosen
    assert plan.kept == {"standing_words": 1, "list": 1} and plan.notes == 9
    assert statements == 1
    carried_out(config, store, "run-1")
    # A link to a retired note still leads to it. No note and no line anywhere was changed for it.
    assert snapshot(store) == before
    assert retire.pointing(store, [rel for rel, _ in chosen]) == (1, 3)
    # What is retired is not chosen again, and is not what the others are measured against.
    plan, _ = planned(config, store)
    assert plan.chosen == () and plan.notes == 5


def test_an_idle_project_keeps_its_latest_state(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    for name in ("first", "second", "third"):
        note(store, name, days=500)
    assert planned(config, store)[0].chosen == ()
    # Once the project moves on, what it left behind is old.
    note(store, "today")
    assert len(planned(config, store)[0].chosen) == 3
    assert len(planned(config, store, days=600)[0].chosen) == 0


def test_the_plan_costs_one_statement_for_one_note_and_for_a_thousand(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    counts: list[tuple[int, int]] = []
    for size in (1, 1000):
        folder = tmp_path / f"memory-{size}"
        folder.mkdir()
        store = stores.Store("project", folder, True)
        for n in range(size):
            note(store, f"status-{n}", days=100)
        note(store, "today")
        plan, statements = planned(config, store)
        counts.append((statements, len(plan.chosen)))
    assert counts == [(1, 1), (1, 1000)]


def test_what_keeps_a_note_is_read_from_the_whole_note(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    """Also from a line that is never shown because it looks like a credential."""
    note(store, "newest")
    rule = "Owner rule never deploy if the token is expired"
    note(store, "deploy-rule", days=100, description=rule)
    links = " ".join(f"[[t{n}]]" for n in range(10))
    note(store, "sign-in-list", days=100, body=f"The token is expired: {links}")
    note(store, "over", description="OBSOLETE: the password is standing")
    plan, _ = planned(config, store)
    assert plan.kept == {"standing_words": 1, "list": 1}
    assert [(note.rel, note.why) for note in plan.chosen] == [("over.md", "labelled")]
    with index.Index(config, store) as cache:
        cache.look()
        for word in ("expired", "deploy"):
            hits = cache.search(index.Question((word,))).hits
            assert all("expired" not in hit.description for hit in hits)
        assert not cache.search(index.Question(("expired",))).hits


def test_undo_takes_back_only_what_still_counts(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    for name in ("a", "b", "c", "d"):
        note(store, name, days=100)
    note(store, "today")
    assert carried_out(config, store, "run-1") == ["a.md", "b.md", "c.md", "d.md"]
    note(store, "b", days=100, body="saved again")
    (store.folder / "c.md").unlink()
    # Taken back and retired again: the first run has no hold on it any more.
    with record.writing(config, store) as writer:
        d = retire.one(store, "d")
        writer.add([record.Row("undone", "run-1", d.rel, d.sha)])
        retire.apply(writer, "run-2", [d])
    before = snapshot(store)
    for apply in (False, True):
        done = undone(config, store, "run-1", apply=apply)
        assert (done.back, done.changed) == (["a.md"], ["b.md", "c.md"])
        assert (done.left, done.already) == ([("d.md", "run-2")], 0)
    assert snapshot(store) == before
    assert [rel for rel, _ in record.load(config, store).retired] == ["d.md"]
    again = undone(config, store, "run-1")
    assert again.already == 3 and not again.back and again.left == [("d.md", "run-2")]
    first, second = retire.runs(record.load(config, store))
    assert (first.name, first.why, first.undone) == ("run-1", {"status": 4}, 3)
    assert (second.name, second.why, second.undone) == ("run-2", {"named": 1}, 0)


def test_undoing_a_replacement_leaves_the_new_note_beside_the_old_one(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "old")
    new = note(store, "new")
    old = retire.one(store, "old")
    with record.writing(config, store) as writer:
        sha = folders.sha256(new.read_bytes())
        row = record.Row(
            "retired", "run-1", old.rel, old.sha, record.REPLACED, "new.md", sha
        )
        writer.add([row])
        writer.close("run-1", "settled")
    done = undone(config, store, "run-1")
    assert (done.back, done.beside) == (["old.md"], ["new.md"])
    assert not record.load(config, store).retired


@pytest.mark.parametrize(
    "given", ["topic/deep.md", "topic/deep", "./topic/deep.md", "full"]
)
def test_a_note_is_named_by_its_path_or_its_file_name(
    store: stores.Store, given: str
) -> None:
    path = note(store, "topic/deep")
    rel, file = retire.inside(store, str(path) if given == "full" else given)
    assert rel == "topic/deep.md" and file.data == path.read_bytes()


@pytest.mark.parametrize(
    ("given", "reason"),
    [
        ("../outside", "outside_store"),
        ("topic/../../outside", "outside_store"),
        ("/etc/hosts", "outside_store"),
        ("nothing-here", "no_such_note"),
        ("linked", "no_such_note"),
        ("elsewhere/deep", "no_such_note"),
        ("folder", "no_such_note"),
        ("MEMORY", "not_a_plain_note"),
        ("topic/MEMORY.md", "not_a_plain_note"),
        ("api-token-notes", "not_a_plain_note"),
        (".hidden/deep", "not_a_plain_note"),
        (".harness/kept/x", "not_a_plain_note"),
    ],
)
def test_what_is_not_a_plain_note_in_the_store_is_not_found(
    store: stores.Store, tmp_path: Path, given: str, reason: str
) -> None:
    outside = store.folder.parent / "outside.md"
    outside.write_text("text\n")
    note(store, "topic/deep")
    (store.folder / "MEMORY.md").write_text("- index\n")
    (store.folder / "api-token-notes.md").write_text("never opened\n")
    (store.folder / "linked.md").symlink_to(outside)
    (store.folder / "folder.md").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "deep.md").write_text("text\n")
    (store.folder / "elsewhere").symlink_to(tmp_path / "elsewhere")
    (store.folder / ".hidden").mkdir()
    (store.folder / ".hidden" / "deep.md").write_text("text\n")
    with pytest.raises(HarnessError) as caught:
        retire.inside(store, given)
    assert caught.value.code == "memory_note_not_found"
    assert caught.value.detail["reason"] == reason


def test_a_note_over_the_size_limit_retires_and_is_current_after_any_edit(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    """Of such a note only the first bytes are read, so its size counts too."""
    folder = tmp_path / "memory"
    folder.mkdir()
    rules = policy.MemoryPolicy(max_note_bytes=1024)
    store = stores.Store("project", folder, True, rules=rules)
    note(store, "today")
    path = note(store, "huge", days=100, body="x" * 200_000)
    assert carried_out(config, store, "run-1") == ["huge.md"]
    assert planned(config, store)[0].notes == 1
    with open(path, "a") as handle:
        handle.write("one more line\n")
    assert planned(config, store)[0].notes == 2
