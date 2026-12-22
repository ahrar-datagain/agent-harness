"""Links to a note that left its store: what a line becomes, and how a file is edited without losing a save.
Every note and name here is synthetic."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.memory import archive, links, policy, startmap, stores

RULES = policy.MemoryPolicy()


def gone(*targets: str) -> links.Fate:
    """Every target given was archived; everything else is still there."""

    def fate(kind: str, target: str) -> str | None:
        return links.ARCHIVED if target in targets else links.STILL_THERE

    return fate


def replaced(old_file: str, old_name: str, new_file: str, new_name: str) -> links.Fate:
    def fate(kind: str, target: str) -> str | None:
        if kind == "file":
            return new_file if target == old_file else links.STILL_THERE
        return new_name if target == old_name else links.STILL_THERE

    return fate


def test_a_list_line_whose_links_all_left_is_dropped_and_any_other_is_reworded() -> (
    None
):
    text = "\n".join(
        [
            "# Index",
            "- [Old plan](old-plan.md) — the first cut",
            "- [Old plan](old-plan.md) and [Live rule](live-rule.md)",
            "* [[old-plan]]",
            "1. see [[old-plan|the plan]] and [[live-rule]]",
            "Prose that cites [Old plan](old-plan.md#why) stays a line.",
            "- [Live rule](live-rule.md) — still here",
            "- no link at all, mentions old-plan.md in words",
        ]
    )
    new, dropped, rewritten = links.relink(text, "", gone("old-plan.md", "old-plan"))
    assert new.split("\n") == [
        "# Index",
        "- Old plan (archived) and [Live rule](live-rule.md)",
        "1. see the plan (archived) and [[live-rule]]",
        "Prose that cites Old plan (archived) stays a line.",
        "- [Live rule](live-rule.md) — still here",
        "- no link at all, mentions old-plan.md in words",
    ]
    assert (dropped, rewritten) == (2, 3)


def test_a_markdown_link_is_judged_by_the_file_it_points_at_from_where_it_is() -> None:
    fate = gone("topic/old.md")
    # From the store's own folder the path is written out; from inside `topic` it is the bare name.
    assert links.relink("see [a](topic/old.md) and [b](old.md)", "", fate)[0] == (
        "see a (archived) and [b](old.md)"
    )
    assert links.relink("see [a](old.md) and [b](../old.md)", "topic", fate)[0] == (
        "see a (archived) and [b](../old.md)"
    )


def test_a_link_to_a_replaced_note_points_at_the_note_that_replaced_it() -> None:
    fate = replaced(
        "cache-rule.md", "cache-rule", "cache-location.md", "cache-location"
    )
    text = "- [Cache](cache-rule.md#where) and [[cache-rule|where it lives]], [[cache-rule]]"
    assert links.relink(text, "", fate) == (
        "- [Cache](cache-location.md#where) and [[cache-location|where it lives]], [[cache-location]]",
        0,
        3,
    )
    # From a subfolder the new target is written the way that folder reaches it.
    assert links.relink("[Cache](../cache-rule.md)", "topic", fate)[0] == (
        "[Cache](../cache-location.md)"
    )


def test_text_with_no_link_to_a_note_that_left_is_returned_as_it_is() -> None:
    text = "- [Live](live.md)\n\ttabs, trailing spaces  \nno newline at the end"
    assert links.relink(text, "", gone("other.md")) == (text, 0, 0)


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(config: paths.HarnessPaths, tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.Store("project", folder, True, rules=RULES)


def rows(run: archive.Run) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in (run.folder / archive.MANIFEST).read_text().splitlines()
    ]


INDEX = (
    "- [Old plan](old-plan.md) — first cut\n- [Live rule](live-rule.md) — still here\n"
)
LIST = "# Plans\n\n- [[old-plan]]\n- [[live-rule]] and [[old-plan]]\n"


def test_an_edited_file_is_recorded_first_and_its_original_is_kept_whole(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    index, plans = store.folder / "MEMORY.md", store.folder / "plans.md"
    index.write_text(INDEX)
    plans.write_text(LIST)
    os.chmod(plans, 0o644)
    os.utime(plans, (1_700_000_000, 1_700_000_000))
    untouched = store.folder / "live-rule.md"
    untouched.write_text("no links here\n")
    run = archive.Run.create(config, tool="test")
    done = links.edit(
        store,
        run,
        ["MEMORY.md", "plans.md", "live-rule.md", "missing.md"],
        gone("old-plan.md", "old-plan"),
        limit=RULES.max_note_bytes,
        pointer=True,
    )
    assert (done.files, done.lines_dropped, done.links_rewritten, done.left) == (
        ["MEMORY.md", "plans.md"],
        2,
        1,
        [],
    )
    assert index.read_text() == (
        "- [Live rule](live-rule.md) — still here\n" + links.POINTER + "\n"
    )
    assert plans.read_text() == "# Plans\n\n- [[live-rule]] and old-plan (archived)\n"
    # A note keeps its time and its mode; the index is simply written now.
    assert plans.stat().st_mtime == 1_700_000_000
    assert (plans.stat().st_mode & 0o777) == 0o644
    assert index.stat().st_mtime > 1_700_000_000
    first, second = rows(run)[1:]
    for row, path, before in ((first, index, INDEX), (second, plans, LIST)):
        assert (row["op"], row["file"]) == ("edit", str(path))
        assert Path(str(row["original"])).read_text() == before
        assert row["written_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert second["mtime_ns"] == 1_700_000_000 * 10**9
    assert sorted(p.name for p in store.folder.iterdir()) == [
        "MEMORY.md",
        "live-rule.md",
        "plans.md",
    ]
    # Said once: a second run that drops another line does not add the pointer again.
    index.write_text(index.read_text() + "- [Old two](old-two.md)\n")
    links.edit(
        store,
        run,
        ["MEMORY.md"],
        gone("old-two.md"),
        limit=RULES.max_note_bytes,
        pointer=True,
    )
    assert (
        index.read_text().count(links.ASK) == 1 and "old-two" not in index.read_text()
    )
    # The first original is still there, and the second edit's original is kept under another name.
    kept = sorted(p.name for p in Path(str(first["original"])).parent.iterdir())
    assert kept == ["MEMORY.md", "MEMORY.md.2", "plans.md"]


def test_a_file_saved_by_someone_else_while_it_was_being_edited_is_left_as_they_saved_it(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = store.folder / "MEMORY.md"
    index.write_text(INDEX)
    theirs = INDEX + "- [Another](another.md) — saved by another session\n"
    real = archive.swap_in

    def another_session_saves_first(
        path: Path, data: bytes, **kwargs: object
    ) -> Path | None:
        fresh = path.with_name("being-saved")
        fresh.write_text(theirs)
        os.replace(fresh, path)
        return real(path, data, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(archive, "swap_in", another_session_saves_first)
    run = archive.Run.create(config, tool="test")
    done = links.edit(
        store, run, ["MEMORY.md"], gone("old-plan.md"), limit=RULES.max_note_bytes
    )
    assert (done.files, done.left) == ([], [("MEMORY.md", "changed")])
    assert index.read_text() == theirs
    assert sorted(p.name for p in store.folder.iterdir()) == ["MEMORY.md"]
    assert [row["op"] for row in rows(run)] == ["format", "edit", "abandoned"]
    assert rows(run)[2]["to"] == rows(run)[1]["original"]


def test_a_generated_start_map_is_never_edited_line_by_line(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    generated = startmap.sealed("# Notes\n\n- [Old plan](old-plan.md) — first cut\n")
    (store.folder / "MEMORY.md").write_text(generated)
    (store.folder / "plans.md").write_text(LIST)
    run = archive.Run.create(config, tool="test")
    done = links.edit(
        store,
        run,
        ["MEMORY.md", "plans.md"],
        gone("old-plan.md", "old-plan"),
        limit=RULES.max_note_bytes,
        pointer=True,
    )
    # Its own command writes it again; an edit here would make it look hand-written.
    assert done.files == ["plans.md"] and done.left == []
    assert (store.folder / "MEMORY.md").read_text() == generated


def test_a_linked_or_oversize_file_is_reported_and_never_edited(
    config: paths.HarnessPaths, store: stores.Store, tmp_path: Path
) -> None:
    (tmp_path / "elsewhere.md").write_text(INDEX)
    (store.folder / "MEMORY.md").symlink_to(tmp_path / "elsewhere.md")
    (store.folder / "plans.md").write_text(LIST)
    run = archive.Run.create(config, tool="test")
    done = links.edit(
        store, run, ["MEMORY.md", "plans.md"], gone("old-plan.md", "old-plan"), limit=10
    )
    assert done.files == [] and done.left == [
        ("MEMORY.md", "unreadable"),
        ("plans.md", "unreadable"),
    ]
    assert (tmp_path / "elsewhere.md").read_text() == INDEX
    assert (store.folder / "plans.md").read_text() == LIST
    assert [row["op"] for row in rows(run)] == ["format"]
