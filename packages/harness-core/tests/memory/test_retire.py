"""Retiring notes and bringing a run back. Every note and name here is synthetic."""

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import archive, index, links, policy, retire, stores, write

RULES = policy.MemoryPolicy()
T0 = 1_800_000_000
DAY = 86_400
LIMIT = RULES.max_note_bytes


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(config: paths.HarnessPaths, tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.project_stores(config, tmp_path, RULES, explicit=folder)[0][0]


def note(
    store: stores.Store,
    name: str,
    *,
    kind: str = "project",
    days: int = 0,
    body: str = "",
    description: str = "",
) -> Path:
    path = store.real / f"{name}.md"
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
    state = stores.state_dir(config, store)
    with index.Index(store.real, state, max_note_bytes=LIMIT) as cache:
        cache.refresh(refresh_seconds=0, force=True)
        before = cache.statements
        plan = retire.plan(cache, days=days)
        return plan, cache.statements - before


def rows(run: archive.Run) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in (run.folder / archive.MANIFEST).read_text().splitlines()
    ]


def snapshot(store: stores.Store) -> dict[str, tuple[bytes, int]]:
    """Every file of the store: its bytes, and its time for everything but the index."""
    out: dict[str, tuple[bytes, int]] = {}
    for path in sorted(store.real.rglob("*")):
        if path.is_file():
            rel = path.relative_to(store.real).as_posix()
            out[rel] = (
                path.read_bytes(),
                0 if path.name == "MEMORY.md" else path.stat().st_mtime_ns,
            )
    return out


def a_project(store: stores.Store) -> None:
    """One of everything the rules tell apart."""
    note(store, "newest")
    note(store, "old-status", days=100)
    note(store, "recent-status", days=30, body="Builds on [[old-linked]].")
    note(store, "old-feedback", kind="feedback", days=400)
    note(store, "old-standing", days=100, description="Owner ruling on the cache")
    note(
        store,
        "labelled-ref",
        kind="reference",
        description="SUPERSEDED by the new flow",
    )
    note(
        store,
        "labelled-heading",
        kind="feedback",
        body="# OBSOLETE: the first approach",
    )
    note(store, "old-linked", days=100, body="Then see [the chain](old-chain.md).")
    note(store, "old-chain", days=100)
    note(store, "old-pair-a", days=100, body="With [[old-pair-b]].")
    note(store, "old-pair-b", days=100, body="With [a](old-pair-a.md).")
    many = "\n".join(f"- [[topic-{n}]]" for n in range(10))
    note(
        store,
        "plans",
        days=100,
        body=f"- [[old-status]] — first cut\n- [[old-status]] and [[newest]]\n{many}",
    )
    (store.real / "api-token-notes.md").write_text("never opened\n")
    os.utime(store.real / "api-token-notes.md", (T0 - 900 * DAY, T0 - 900 * DAY))
    (store.real / "MEMORY.md").write_text(
        "- [Old status](old-status.md) — where it stood\n"
        "- [Newest](newest.md) — today\n"
        "- [Pair](old-pair-a.md) with [Old status](old-status.md)\n"
    )


def test_what_moves_and_what_stays(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a_project(store)
    plan, statements = planned(config, store)
    assert [(move.rel, move.rule) for move in plan.moves] == [
        ("old-pair-a.md", "status"),
        ("old-pair-b.md", "status"),
        ("old-status.md", "status"),
        ("labelled-heading.md", "labelled"),
        ("labelled-ref.md", "labelled"),
    ]
    # old-linked is linked from a live note, and old-chain from old-linked, which stays. The list and the
    # index link to old-status and keep nothing.
    assert plan.kept == {"standing_words": 1, "linked": 2, "list": 1}
    assert plan.lists == ("plans.md",) and plan.notes == 12
    assert statements == 2


def test_an_idle_project_keeps_its_latest_state(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    for name in ("first", "second", "third"):
        note(store, name, days=500)
    assert planned(config, store)[0].moves == ()
    # Once the project moves on, what it left behind is old.
    note(store, "today")
    assert len(planned(config, store)[0].moves) == 3
    assert len(planned(config, store, days=600)[0].moves) == 0


def test_the_plan_costs_the_same_statements_for_one_note_and_for_a_thousand(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    counts: list[tuple[int, int]] = []
    for size in (1, 1000):
        folder = tmp_path / f"memory-{size}"
        folder.mkdir()
        store = stores.project_stores(config, tmp_path, RULES, explicit=folder)[0][0]
        for n in range(size):
            note(store, f"status-{n}", days=100, body=f"[[status-{(n + 1) % size}]]")
        note(store, "today")
        plan, statements = planned(config, store)
        counts.append((statements, len(plan.moves)))
    # At one note it links to itself, which keeps nothing; at a thousand they link in a ring and all go.
    assert counts == [(2, 1), (2, 1000)]


def test_the_plan_does_not_look_at_every_chosen_note_for_every_note() -> None:
    """Eight times the notes must cost about eight times the work, not sixty-four. Compared as a ratio of the
    best of three, so that a busy machine does not decide the result."""

    def best(size: int) -> float:
        day = 86_400 * 10**9
        made = [
            retire.Row(
                n,
                f"s-{n}.md",
                "project",
                f"s-{n}",
                "",
                "",
                T0 * 10**9 - 100 * day,
                9,
                1,
            )
            for n in range(size)
        ]
        made.append(
            retire.Row(size, "today.md", "project", "today", "", "", T0 * 10**9, 9, 0)
        )
        ring = [(n, f"s-{(n + 1) % size}") for n in range(size)]
        took: list[float] = []
        for _ in range(3):
            started = time.perf_counter()
            assert len(retire.choose(made, ring, days=60).moves) == size
            took.append(time.perf_counter() - started)
        return min(took)

    assert best(16_000) < 30 * best(2_000)


def test_undo_syncs_its_record_once_for_a_store_however_many_notes_it_puts_back(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    real = archive.Run.record_all

    def counted(self: archive.Run, rows: Any) -> None:
        synced.append(len(rows))
        real(self, rows)

    calls: list[list[int]] = []
    for size in (1, 60):
        folder = tmp_path / f"memory-{size}"
        folder.mkdir()
        store = stores.project_stores(config, tmp_path, RULES, explicit=folder)[0][0]
        note(store, "today")
        for n in range(size):
            note(store, f"status-{n}", days=100)
        plan, _ = planned(config, store)
        run = run_for(config)
        retire.apply(config, store, plan, run, limit=LIMIT)
        monkeypatch.setattr(archive.Run, "record_all", counted)
        synced.clear()
        done = retire.undo(config, run, [store], limit=LIMIT, apply=True)
        monkeypatch.setattr(archive.Run, "record_all", real)
        assert len(done.restored) == size
        calls.append(list(synced))
    assert calls == [[1], [60]]


def test_an_undo_that_stops_half_way_has_recorded_what_it_put_back_and_can_be_finished(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_project(store)
    before = snapshot(store)
    plan, _ = planned(config, store)
    run = run_for(config)
    retire.apply(config, store, plan, run, limit=LIMIT)
    real = archive.put_back
    calls: list[Path] = []

    def fails_on_the_third(source: Path, target: Path) -> bool:
        calls.append(target)
        if len(calls) == 3:
            raise OSError("the disk went away")
        return real(source, target)

    monkeypatch.setattr(archive, "put_back", fails_on_the_third)
    with pytest.raises(OSError):
        retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    monkeypatch.setattr(archive, "put_back", real)
    assert [row["op"] for row in rows(run)[8:]] == ["unedit"] * 2 + ["restore"] * 2
    done = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert len(done.restored) == 3 and done.left == [] and done.already == 4
    assert snapshot(store) == before


def run_for(config: paths.HarnessPaths) -> archive.Run:
    return archive.Run.create(config, tool="harness memory retire", days=60)


def test_a_run_moves_the_notes_and_brings_the_index_and_the_lists_up_to_date(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a_project(store)
    before = snapshot(store)
    plan, _ = planned(config, store)
    run = run_for(config)
    outcome = retire.apply(config, store, plan, run, limit=LIMIT)
    moved = [rel for rel, _ in outcome.moved]
    assert moved == [move.rel for move in plan.moves] and outcome.skipped == []
    for rel, kept in outcome.moved:
        assert not (store.real / rel).exists()
        assert (kept.read_bytes(), kept.stat().st_mtime_ns) == before[rel]
        assert kept == run.folder / store.id / "notes" / rel
    assert (store.real / "MEMORY.md").read_text() == (
        "- [Newest](newest.md) — today\n" + links.POINTER + "\n"
    )
    plans = (store.real / "plans.md").read_text()
    assert (
        "- old-status (archived) and [[newest]]\n" in plans and "first cut" not in plans
    )
    assert (store.real / "plans.md").stat().st_mtime_ns == before["plans.md"][1]
    assert outcome.edited.files == ["MEMORY.md", "plans.md"]
    assert (outcome.edited.lines_dropped, outcome.edited.links_rewritten) == (3, 1)
    manifest = rows(run)
    assert manifest[0] == {
        "op": "format",
        "version": archive.FORMAT,
        "tool": "harness memory retire",
        "days": 60,
    }
    assert [row["op"] for row in manifest[1:]] == ["move"] * 5 + ["edit"] * 2
    first = manifest[1]
    assert first == {
        "op": "move",
        "from": str(store.real / "old-pair-a.md"),
        "to": str(run.folder / store.id / "notes" / "old-pair-a.md"),
        "sha256": hashlib.sha256(before["old-pair-a.md"][0]).hexdigest(),
        "size": len(before["old-pair-a.md"][0]),
        "rule": "status",
    }
    # Nothing else was touched, and the credential-named file is where it was.
    assert (store.real / "api-token-notes.md").read_text() == "never opened\n"
    # A second run finds nothing more to do.
    again, _ = planned(config, store)
    assert again.moves == ()


def test_a_list_that_lost_most_of_its_lines_is_an_ordinary_note_from_then_on(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "today")
    for n in range(6):
        note(store, f"old-{n}", days=100)
    body = "\n".join(f"- [[old-{n}]]" for n in range(6)) + "".join(
        f"\n- [[kept-{n}]]" for n in range(4)
    )
    note(store, "plans", days=100, body=body)
    plan, _ = planned(config, store)
    assert plan.lists == ("plans.md",) and len(plan.moves) == 6
    retire.apply(config, store, plan, run_for(config), limit=LIMIT)
    assert (store.real / "plans.md").read_text().count("[[") == 4
    # Four links left: it is no longer a list, so the next run judges it as the old status note it is.
    after, _ = planned(config, store)
    assert after.lists == () and [move.rel for move in after.moves] == ["plans.md"]


def test_a_name_that_a_note_which_stays_also_answers_to_is_not_reworded(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "today")
    # Two notes call themselves "rollout": the old one in a subfolder leaves, the current one stays.
    note(store, "2025/rollout", days=100)
    note(store, "rollout", kind="reference")
    note(store, "old-alone", days=100)
    (store.real / "MEMORY.md").write_text(
        "- [[rollout]] — the plan\n- [Old](2025/rollout.md)\n- [[old-alone]]\n- [Now](rollout.md)\n"
    )
    plan, _ = planned(config, store)
    assert [move.rel for move in plan.moves] == ["2025/rollout.md", "old-alone.md"]
    retire.apply(config, store, plan, run_for(config), limit=LIMIT)
    assert (store.real / "MEMORY.md").read_text() == (
        "- [[rollout]] — the plan\n- [Now](rollout.md)\n" + links.POINTER + "\n"
    )


def test_a_linked_folder_is_never_written_through(
    config: paths.HarnessPaths, store: stores.Store, tmp_path: Path
) -> None:
    a_project(store)
    door = tmp_path / "door"
    door.symlink_to(store.real)
    linked = stores.project_stores(config, tmp_path, RULES, explicit=door)[0][0]
    assert linked.linked
    before = snapshot(store)
    plan, _ = planned(config, linked)
    assert len(plan.moves) == 5
    run = run_for(config)
    with pytest.raises(HarnessError) as caught:
        retire.apply(config, linked, plan, run, limit=LIMIT)
    assert caught.value.code == "memory_store_linked"
    assert snapshot(store) == before and len(rows(run)) == 1


def test_every_intent_is_on_disk_before_the_first_note_moves(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_project(store)
    before = snapshot(store)
    plan, _ = planned(config, store)
    run = run_for(config)

    def power_cut(self: archive.Run, source: Path, target: Path) -> tuple[str, int]:
        raise RuntimeError("stopped before the first move")

    monkeypatch.setattr(archive.Run, "take", power_cut)
    with pytest.raises(RuntimeError):
        retire.apply(config, store, plan, run, limit=LIMIT)
    assert [row["op"] for row in rows(run)] == ["format"] + ["move"] * 5
    assert snapshot(store) == before


def test_a_note_saved_or_removed_while_the_run_was_looking_is_not_moved(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_project(store)
    plan, _ = planned(config, store)
    # After the plan: one note is saved again, one is removed.
    (store.real / "old-pair-a.md").write_text("saved again after the plan was made\n")
    (store.real / "old-pair-b.md").unlink()
    # After the run has hashed it and before it moves it: another one is saved again.
    late = store.real / "old-status.md"
    real = archive.digest

    def another_session_saves(path: Path) -> tuple[str, int, os.stat_result]:
        seen = real(path)
        if path == late:
            fresh = path.with_name("being-saved")
            fresh.write_text("saved in that moment\n")
            os.replace(fresh, path)
        return seen

    monkeypatch.setattr(archive, "digest", another_session_saves)
    run = run_for(config)
    outcome = retire.apply(config, store, plan, run, limit=LIMIT)
    monkeypatch.setattr(archive, "digest", real)
    assert sorted(outcome.skipped) == [
        ("old-pair-a.md", "changed"),
        ("old-pair-b.md", "gone"),
        ("old-status.md", "changed"),
    ]
    assert [rel for rel, _ in outcome.moved] == [
        "labelled-heading.md",
        "labelled-ref.md",
    ]
    assert late.read_text() == "saved in that moment\n"
    assert (store.real / "old-pair-a.md").read_text().startswith("saved again")
    manifest = rows(run)
    assert [row["op"] for row in manifest[1:5]] == ["move", "move", "move", "restore"]
    restore = manifest[4]
    assert (restore["note"], restore["reason"]) == (str(late), "changed")
    assert not Path(restore["archived"]).exists()
    # The index still names old-status, which stayed, and lost nothing it should keep.
    index_text = (store.real / "MEMORY.md").read_text()
    assert "[Old status](old-status.md) — where it stood" in index_text


def known(config: paths.HarnessPaths, store: stores.Store) -> list[stores.Store]:
    return [store, stores.machine_store(config)]


def test_undo_puts_a_run_back_byte_for_byte_and_a_second_undo_changes_nothing(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a_project(store)
    before = snapshot(store)
    plan, _ = planned(config, store)
    run = run_for(config)
    retire.apply(config, store, plan, run, limit=LIMIT)
    after = snapshot(store)
    assert after != before
    # Without `apply`, it says what it would do and does nothing.
    would = retire.undo(config, run, known(config, store), limit=LIMIT, apply=False)
    assert len(would.restored) == 5 and len(would.unedited) == 2 and would.left == []
    assert snapshot(store) == after and len(rows(run)) == 8
    done = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert sorted(done.restored) == sorted(str(store.real / m.rel) for m in plan.moves)
    assert sorted(done.unedited) == [
        str(store.real / "MEMORY.md"),
        str(store.real / "plans.md"),
    ]
    assert done.left == [] and done.set_aside == []
    assert snapshot(store) == before
    # What the run had written is kept too, and the manifest says what was put back.
    assert [row["op"] for row in rows(run)[8:]] == ["unedit"] * 2 + ["restore"] * 5
    assert sorted(p.name for p in (run.folder / store.id / "undone").iterdir()) == [
        "MEMORY.md",
        "plans.md",
    ]
    again = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert (again.restored, again.unedited, again.left) == ([], [], [])
    assert again.already == 7 and snapshot(store) == before
    # What was put back is the owner's again: edited afterwards, it is not a step left undone.
    (store.real / "MEMORY.md").write_text("rewritten by hand after the undo\n")
    (store.real / "old-status.md").write_text("rewritten by hand after the undo\n")
    later = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert (later.restored, later.unedited, later.left, later.already) == (
        [],
        [],
        [],
        7,
    )
    assert (store.real / "old-status.md").read_text().startswith("rewritten by hand")


def test_undo_leaves_and_names_what_is_no_longer_as_the_run_left_it(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a_project(store)
    plan, _ = planned(config, store)
    run = run_for(config)
    outcome = retire.apply(config, store, plan, run, limit=LIMIT)
    kept = dict(outcome.moved)
    # Since the run: a new note took one name, one archived copy was altered, one was lost, and the index
    # was edited by hand.
    (store.real / "old-pair-a.md").write_text("a new note under the old name\n")
    kept["old-pair-b.md"].write_text("not what was archived\n")
    kept["labelled-ref.md"].unlink()
    index_file = store.real / "MEMORY.md"
    index_file.write_text(index_file.read_text() + "- a line added by hand\n")
    edited = index_file.read_text()
    # A dry run names the same things, and changes none of them.
    as_left = snapshot(store)
    would = retire.undo(config, run, known(config, store), limit=LIMIT, apply=False)
    assert snapshot(store) == as_left
    done = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert sorted(would.left) == sorted(done.left) and would.restored == done.restored
    assert sorted(done.left) == [
        (str(index_file), "changed"),
        (str(store.real / "labelled-ref.md"), "archived_copy_missing"),
        (str(store.real / "old-pair-a.md"), "occupied"),
        (str(store.real / "old-pair-b.md"), "archived_copy_changed"),
    ]
    assert sorted(done.restored) == [
        str(store.real / "labelled-heading.md"),
        str(store.real / "old-status.md"),
    ]
    assert done.unedited == [str(store.real / "plans.md")]
    assert index_file.read_text() == edited
    assert (
        store.real / "old-pair-a.md"
    ).read_text() == "a new note under the old name\n"
    assert kept["old-pair-a.md"].exists() and kept["old-pair-b.md"].exists()


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "shred", "from": "x"},
        {"op": "move", "from": "x"},
        {"op": "move", "from": "x", "to": "/etc/hostname", "sha256": "0" * 64},
        "not json at all",
    ],
)
def test_a_manifest_this_build_cannot_vouch_for_is_refused_before_anything_changes(
    config: paths.HarnessPaths, store: stores.Store, bad: object
) -> None:
    a_project(store)
    plan, _ = planned(config, store)
    run = run_for(config)
    retire.apply(config, store, plan, run, limit=LIMIT)
    after = snapshot(store)
    line = bad if isinstance(bad, str) else json.dumps(bad)
    with open(run.folder / archive.MANIFEST, "a") as handle:
        handle.write(line + "\n")
    with pytest.raises(HarnessError) as caught:
        retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert caught.value.code == "memory_manifest_invalid"
    assert snapshot(store) == after


def test_a_last_row_cut_short_by_a_crash_is_not_a_row(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a_project(store)
    before = snapshot(store)
    plan, _ = planned(config, store)
    run = run_for(config)
    retire.apply(config, store, plan, run, limit=LIMIT)
    with open(run.folder / archive.MANIFEST, "a") as handle:
        handle.write('{"op": "edit", "file": "/somewhere/half-writ')
    done = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert done.left == [] and snapshot(store) == before


def test_the_first_run_made_before_this_command_existed_is_undone_too(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    """Its layout and rows as the one-off script wrote them, then the rows a later repair appended."""
    for name in ("kept", "moved-one", "moved-two"):
        note(store, name, days=100)
    pristine = "- [One](moved-one.md)\n- [Two](moved-two.md)\n- [Kept](kept.md)\n"
    first_edit = "- [Kept](kept.md)\n- Archived notes (2 old status notes): elsewhere\n"
    repaired = first_edit + "- [One](moved-one.md)\n"
    index_file = store.real / "MEMORY.md"
    index_file.write_text(repaired)
    before = snapshot(store)
    run = archive.Run(
        config.ensure_state_dir(archive.root(config)) / "run-20261221T051614"
    )
    project = run.folder / "-Users-someone-project"
    (project / "notes").mkdir(parents=True)
    (project / "edited-originals").mkdir()
    repair = run.folder / "repair-20261221T055940" / "edited-originals"
    repair.mkdir(parents=True)
    (project / "edited-originals" / "MEMORY.md").write_text(pristine)
    (repair / "MEMORY.md").write_text(first_edit)

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    manifest: list[dict[str, Any]] = []
    for name in ("moved-one", "moved-two"):
        source = store.real / f"{name}.md"
        manifest.append(
            {
                "op": "move",
                "from": str(source),
                "to": str(project / "notes" / f"{name}.md"),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "rule": "status",
            }
        )
    os.rename(store.real / "moved-two.md", project / "notes" / "moved-two.md")
    manifest.append(
        {
            "op": "edit",
            "file": str(index_file),
            "original": str(project / "edited-originals" / "MEMORY.md"),
            "written_sha256": sha(first_edit),
            "mtime": 1_766_000_000.5,
        }
    )
    # The repair: moved-one went back to its folder, and its line was put back in the index.
    manifest.append(
        {
            "op": "restore",
            "note": str(store.real / "moved-one.md"),
            "archived": str(project / "notes" / "moved-one.md"),
            "sha256": manifest[0]["sha256"],
            "size": 1,
            "round": 1,
            "repair": "repair-20261221T055940",
        }
    )
    manifest.append(
        {
            "op": "edit",
            "file": str(index_file),
            "original": str(repair / "MEMORY.md"),
            "written_sha256": sha(repaired),
            "mtime": 1_766_000_100.0,
            "repair": "repair-20261221T055940",
        }
    )
    (run.folder / archive.MANIFEST).write_text(
        "".join(json.dumps(row) + "\n" for row in manifest)
    )
    # A dry run only looks: it leaves nothing behind, not even a state folder for the store. The index was
    # edited twice by the run, and both steps are seen as they would go.
    as_left = snapshot(store)
    would = retire.undo(config, run, known(config, store), limit=LIMIT, apply=False)
    assert would.restored == [str(store.real / "moved-two.md")] and would.left == []
    assert would.unedited == [str(index_file), str(index_file)]
    assert not (config.memory_dir / "stores").exists()
    assert len(rows(run)) == len(manifest) and snapshot(store) == as_left
    done = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert done.left == [] and done.restored == [str(store.real / "moved-two.md")]
    assert done.unedited == [str(index_file), str(index_file)]
    assert index_file.read_text() == pristine
    assert (store.real / "moved-two.md").stat().st_mtime_ns == (T0 - 100 * DAY) * 10**9
    assert snapshot(store)["moved-one.md"] == before["moved-one.md"]
    assert sorted(p.name for p in store.real.iterdir()) == [
        "MEMORY.md",
        "kept.md",
        "moved-one.md",
        "moved-two.md",
    ]


def test_a_note_whose_folder_is_not_a_store_any_more_is_left_and_named(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a_project(store)
    plan, _ = planned(config, store)
    run = run_for(config)
    retire.apply(config, store, plan, run, limit=LIMIT)
    after = snapshot(store)
    done = retire.undo(
        config, run, [stores.machine_store(config)], limit=LIMIT, apply=True
    )
    assert done.restored == [] and {why for _, why in done.left} == {"store_gone"}
    assert len(done.left) == 7 and snapshot(store) == after


def test_undoing_a_replacement_brings_the_old_note_back_and_keeps_the_new_one(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    def draft(name: str, description: str) -> write.Draft:
        return write.Draft(name, description, "feedback", "Body.\n")

    old = write.add(config, store, draft("cache-rule", "First ruling"), RULES).path
    first = old.read_bytes()
    # Under the same name: the two change places again, and the newer one is kept in the run.
    same = write.add(
        config,
        store,
        draft("cache-rule", "Second ruling"),
        RULES,
        replaces="cache-rule",
    )
    second = old.read_bytes()
    assert same.archived is not None
    run = archive.Run(same.archived.parents[2])
    done = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert done.restored == [str(old)] and done.left == []
    assert old.read_bytes() == first
    ((note_path, kept),) = done.set_aside
    assert note_path == str(old) and Path(kept).read_bytes() == second
    assert not same.archived.exists()
    assert sorted(p.name for p in store.real.iterdir()) == ["cache-rule.md"]
    # Under another name: the old note comes back, the new one stays and is named.
    other = write.add(
        config,
        store,
        draft("cache-location", "Third ruling"),
        RULES,
        replaces="cache-rule",
    )
    assert other.archived is not None
    run = archive.Run(other.archived.parents[2])
    done = retire.undo(config, run, known(config, store), limit=LIMIT, apply=True)
    assert done.restored == [str(old)] and done.replacements == [str(other.path)]
    assert old.read_bytes() == first and other.path.is_file()


def test_the_archive_cache_holds_this_stores_archived_notes_and_nothing_else(
    config: paths.HarnessPaths, store: stores.Store, tmp_path: Path
) -> None:
    # A store that is one of Claude's project folders, as the first run knew it: by the folder's name.
    claude = tmp_path / "home" / ".claude" / "projects" / "-work-app" / "memory"
    claude.mkdir(parents=True)
    first = stores.project_stores(config, tmp_path, RULES, explicit=claude)[0][0]
    legacy = archive.root(config) / "run-20261221T051614" / "-work-app"
    (legacy / "notes" / "topic").mkdir(parents=True)
    (legacy / "notes" / "topic" / "bettong.md").write_text(
        "About the bettong rollout.\n"
    )
    (legacy / "edited-originals").mkdir()
    (legacy / "edited-originals" / "MEMORY.md").write_text(
        "- [bilby index line](x.md)\n"
    )
    (legacy.parent / "-other-app" / "notes").mkdir(parents=True)
    (legacy.parent / "-other-app" / "notes" / "quoll.md").write_text(
        "About the quoll.\n"
    )
    # A run of this command: this store and another one in it, and a stray file beside `notes`.
    note(store, "today")
    note(store, "numbat-plan", days=100, body="The numbat plan.")
    plan, _ = planned(config, store)
    run = run_for(config)
    retire.apply(config, store, plan, run, limit=LIMIT)
    note(first, "today")
    note(first, "dunnart-plan", days=100, body="The dunnart plan.")
    plan, _ = planned(config, first)
    retire.apply(config, first, plan, run, limit=LIMIT)
    (run.folder / first.id / "stray.md").write_text("A potoroo that is not a note.\n")

    def found(which: stores.Store, word: str) -> list[tuple[str, Path]]:
        with retire.archive_cache(config, which, max_note_bytes=LIMIT) as cache:
            cache.refresh(refresh_seconds=0, force=True)
            return [
                retire.archived_from(which, hit.rel)
                for hit in cache.search(words=[word]).hits
            ]

    assert found(first, "dunnart") == [(run.name, claude / "dunnart-plan.md")]
    assert found(first, "bettong") == [
        ("run-20261221T051614", claude / "topic" / "bettong.md")
    ]
    for word in ("numbat", "quoll", "bilby", "potoroo"):
        assert found(first, word) == [], word
    assert found(store, "numbat") == [(run.name, store.real / "numbat-plan.md")]
    for word in ("dunnart", "bettong", "quoll"):
        assert found(store, word) == [], word


def test_a_run_holds_only_what_is_inside_it_with_no_link_on_the_way(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    run = run_for(config)
    assert run.holds(run.folder / "any-store" / "notes" / "deep" / "note.md")
    assert not run.holds(run.folder) and not run.holds(Path("/etc/hostname"))
    assert not run.holds(run.folder.parent / "run-another" / "note.md")
    assert not run.holds(run.folder / ".." / ".." / "elsewhere.md")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text("text\n")
    (run.folder / "door").symlink_to(outside)
    assert not run.holds(run.folder / "door" / "note.md")
    # A link that stays inside the run is still a link on the way.
    (run.folder / "real").mkdir()
    (run.folder / "inner").symlink_to(run.folder / "real")
    assert run.holds(run.folder / "real" / "note.md")
    assert not run.holds(run.folder / "inner" / "note.md")
    # Reached through a link (a home that is one), a run is still itself.
    (tmp_path / "alias").symlink_to(run.folder.parent)
    through = archive.Run(tmp_path / "alias" / run.name)
    assert through.holds(through.folder / "store" / "notes" / "note.md")
    assert not through.holds(through.folder / "door" / "note.md")
    with pytest.raises(HarnessError) as caught:
        archive.Run.named(config, "run-that-is-not-there")
    assert caught.value.code == "memory_run_not_found"
    assert archive.Run.named(config, run.name).folder == run.folder
    assert archive.Run.named(config, str(run.folder)).folder == run.folder
    for given in (str(tmp_path / "outside"), "../outside", str(outside / run.name)):
        with pytest.raises(HarnessError):
            archive.Run.named(config, given)


def test_a_file_goes_back_only_to_a_name_that_is_free(tmp_path: Path) -> None:
    source, target = tmp_path / "kept.md", tmp_path / "note.md"
    source.write_text("the archived text\n")
    os.chmod(source, 0o640)
    os.utime(source, (1_700_000_000, 1_700_000_000))
    target.write_text("someone's new note\n")
    assert archive.put_back(source, target) is False
    assert source.read_text() == "the archived text\n"
    assert target.read_text() == "someone's new note\n"
    target.unlink()
    assert archive.put_back(source, target) is True and not source.exists()
    assert target.read_text() == "the archived text\n"
    assert (target.stat().st_mtime, target.stat().st_mode & 0o777) == (
        1_700_000_000,
        0o640,
    )


def test_a_run_is_summed_up_without_the_steps_it_gave_up() -> None:
    rows: list[dict[str, Any]] = [
        {"op": "format", "version": 2},
        {"op": "move", "from": "/s/a.md", "to": "/r/a.md", "sha256": "1"},
        {"op": "move", "from": "/s/b.md", "to": "/r/b.md", "sha256": "2"},
        {"op": "abandoned", "to": "/r/b.md"},
        {
            "op": "edit",
            "file": "/s/MEMORY.md",
            "original": "/r/o/MEMORY.md",
            "written_sha256": "3",
        },
        {
            "op": "edit",
            "file": "/s/list.md",
            "original": "/r/o/list.md",
            "written_sha256": "4",
        },
        {"op": "abandoned", "to": "/r/o/list.md"},
        {"op": "restore", "note": "/s/a.md", "archived": "/r/a.md"},
        {"op": "unedit", "file": "/s/MEMORY.md", "written_sha256": "3"},
    ]
    assert archive.summary(rows) == {
        "moved": 1,
        "put_back": 1,
        "files_edited": 1,
        "edits_taken_back": 1,
    }
