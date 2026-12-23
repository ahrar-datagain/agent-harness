"""The rebuildable cache: what it notices, what it answers, and what each costs. Every note is synthetic."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths
from harness_core.clock import ManualClock
from harness_core.errors import HarnessError
from harness_core.memory import folders, index, notes, policy, stores

NS = 1_000_000_000
T0 = 1_800_000_000


def note(
    folder: Path,
    name: str,
    body: str = "",
    *,
    kind: str = "feedback",
    description: str = "",
    age_s: int = 3600,
) -> Path:
    path = folder / f"{name}.md"
    text = (
        f"---\nname: {name}\ndescription: {description or name}\n"
        f"metadata:\n  type: {kind}\n---\n\n{body}\n"
    )
    replace(path, text, age_s=age_s)
    return path


def replace(path: Path, text: str, *, age_s: int = 3600) -> None:
    """Write the way Claude's tools do: a new file renamed over the old one."""
    temp = path.with_name("." + path.name + ".new")
    temp.write_text(text)
    os.utime(temp, (T0 - age_s, T0 - age_s))
    os.replace(temp, path)
    settle(path.parent)


def settle(folder: Path) -> None:
    """Put the folder's own time safely in the past, as it is a few seconds after any real write."""
    os.utime(folder, (T0 - 60, T0 - 60))


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "memory"
    path.mkdir()
    return path


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


def store(folder: Path, **rules: int) -> stores.Store:
    return stores.Store("project", folder, True, rules=policy.validate_memory(rules))


type Opened = Callable[..., tuple[index.Index, ManualClock]]


@pytest.fixture
def opened(folder: Path, config: paths.HarnessPaths) -> Iterator[Opened]:
    made: list[index.Index] = []

    def start(
        retired: set[tuple[str, str]] = set(), **rules: int
    ) -> tuple[index.Index, ManualClock]:
        clock = ManualClock(T0 * NS)
        idx = index.Index(
            config, store(folder, **rules), retired=retired, clock=clock
        ).__enter__()
        made.append(idx)
        return idx, clock

    yield start
    for idx in made:
        idx.close()


def search(
    idx: index.Index,
    words: list[str] | None = None,
    *,
    path: str = "",
    topic: list[str] | None = None,
    type_: str = "",
    limit: int = 5,
) -> index.Answer:
    return idx.search(
        index.Question(tuple(words or ()), path, tuple(topic or ()), type_, limit)
    )


def names(answer: index.Answer) -> list[str]:
    return [hit.name for hit in answer.hits]


def test_a_word_in_the_name_ranks_above_the_same_word_in_a_body(
    folder: Path, opened: Opened
) -> None:
    note(folder, "alembic-heads", "Two heads break the migration gate.")
    note(folder, "release-steps", "Check alembic before the release.", kind="project")
    note(folder, "unrelated", "Nothing to see.")
    idx, _ = opened()
    fresh = idx.refresh()
    assert fresh.swept and fresh.live == 3 and fresh.changed == 3
    answer = search(idx, ["alembic"])
    assert names(answer) == ["alembic-heads", "release-steps"]
    assert answer.used == ("alembic",) and not answer.more
    first, second = answer.hits
    assert first.why == ("name", "description") and second.why == ("body",)
    assert (first.type, second.type) == ("feedback", "project")
    assert names(search(idx, ["alembic"], type_="project")) == ["release-steps"]
    assert names(search(idx, topic=["alembic"])) == ["alembic-heads"]
    limited = search(idx, ["alembic"], limit=1)
    assert names(limited) == ["alembic-heads"] and limited.more


def test_a_note_is_found_by_a_file_it_cites(folder: Path, opened: Opened) -> None:
    note(folder, "exact", "Fixed in `packages/core/cache.py`.", age_s=900)
    note(folder, "same-name", "Also see other/place/cache.py for the old one.")
    note(folder, "bare", "The file `cache.py` moved.", age_s=7200)
    note(folder, "other", "Touches packages/core/gate.py only.")
    idx, _ = opened()
    idx.refresh()
    answer = search(idx, path="./packages/core/cache.py")
    # The same path first, then a bare file name that could be it, then the same name somewhere else.
    assert names(answer) == ["exact", "bare", "same-name"]
    assert answer.hits[0].why == ("cites packages/core/cache.py",)
    assert answer.hits[1].why == ("cites cache.py",)
    assert answer.hits[0].cites == ("packages/core/cache.py",)
    both = search(idx, ["gate"], path="packages/core/cache.py", limit=5)
    assert names(both) == ["exact", "bare", "same-name", "other"]


def test_an_unchanged_folder_costs_no_listing_and_one_read_for_each_note_that_is_given(
    tmp_path: Path, config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same statements and the same files at 1 and at 1,000 notes."""
    counts: dict[int, tuple[int, int, int]] = {}
    for size in (1, 1000):
        folder = tmp_path / f"memory-{size}"
        folder.mkdir()
        for i in range(size):
            (folder / f"note-{i}.md").write_text(
                f"---\nname: note-{i}\ndescription: synthetic {i}\nmetadata:\n  type: project\n---\n"
                f"shared words and unique{i} see src/mod{i % 7}/file.py\n"
            )
        settle(folder)
        here = store(folder)
        clock = ManualClock(T0 * NS)
        with index.Index(config, here, clock=clock) as idx:
            assert idx.refresh().live == size
            (folder / "note-0.md").write_text("---\nname: note-0\n---\nrewritten\n")
            before = idx.statements
            assert idx.refresh(force=True).changed == 1
            one_change = idx.statements - before
            settle(folder)
            clock.advance(1)
            idx.refresh(force=True)
        read: list[str] = []
        real = folders.read

        def counted(top: int, rel: str, **limits: int) -> folders.File | None:
            read.append(rel)
            return real(top, rel, **limits)

        with index.Index(config, here, clock=clock) as idx, monkeypatch.context() as p:
            p.setattr(os, "scandir", _refuse)
            p.setattr(folders, "read", counted)
            asked = index.Question(("unique0", "rewritten"))
            answer, fresh = idx.ask(asked)
            assert not fresh.swept and fresh.live == size and len(answer.hits) == 1
            assert read == ["note-0.md"]
            counts[size] = (idx.statements, one_change, len(read))
            cited = search(idx, path="src/mod3/file.py", limit=3).hits
            assert len(cited) == (3 if size == 1000 else 0)
    assert counts[1] == counts[1000]


def _refuse(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("an unchanged folder must not be listed")


def test_steady_state_statements_never_scan_a_whole_table(
    folder: Path, opened: Opened
) -> None:
    note(folder, "one", "word")
    idx, _ = opened()
    idx.refresh()
    plans = idx.plans()
    asked = {"match", "path", "newest", "fields", "cites", "common", "mark"}
    assert set(plans) == asked
    assert "(rel=?)" in plans["mark"]
    for name, plan in plans.items():
        assert "SCAN n" not in plan and "SCAN c" not in plan, (name, plan)
        assert "SCAN note" not in plan and "SCAN cite" not in plan, (name, plan)
        # For a virtual table "INDEX 0:" with nothing after it is a scan with no constraint at all.
        assert "VIRTUAL TABLE INDEX 0: " not in plan + " ", (name, plan)
        assert not plan.endswith("VIRTUAL TABLE INDEX 0:"), (name, plan)


def test_changes_made_by_rename_are_seen_at_once_and_appends_within_the_time_limit(
    folder: Path, opened: Opened
) -> None:
    kept = note(folder, "kept", "original wording")
    gone = note(folder, "gone", "soon deleted")
    idx, clock = opened()
    idx.refresh()
    # Rename-replace, a new note and a delete all change the folder's own time.
    replace(kept, kept.read_text().replace("original", "revised"))
    note(folder, "added", "brand new")
    gone.unlink()
    os.utime(folder, (T0 - 20, T0 - 20))
    fresh = idx.refresh()
    assert (fresh.swept, fresh.changed, fresh.removed, fresh.live) == (True, 2, 1, 2)
    assert names(search(idx, ["revised"])) == ["kept"]
    assert not search(idx, ["original"]).hits
    assert not search(idx, ["deleted"]).hits
    # An append in place does not: it is found when the time limit has passed, or when asked.
    with open(kept, "a") as handle:
        handle.write("appended later\n")
    os.utime(folder, (T0 - 20, T0 - 20))
    assert not idx.refresh().swept
    assert not search(idx, ["appended"]).hits
    # A note that is about to be given is read once more, and then it is noticed.
    answer, fresh = idx.ask(index.Question(("revised",)))
    assert fresh.swept and names(answer) == ["kept"] and answer.unread == 0
    assert names(search(idx, ["appended"])) == ["kept"]
    with open(kept, "a") as handle:
        handle.write("later still\n")
    os.utime(folder, (T0 - 20, T0 - 20))
    assert not search(idx, ["still"]).hits
    clock.advance(301)
    assert idx.refresh().swept
    assert names(search(idx, ["still"])) == ["kept"]
    with open(kept, "a") as handle:
        handle.write("forced\n")
    assert idx.refresh(force=True).changed == 1
    always, _ = opened(refresh_seconds=0)
    assert always.refresh().swept and always.refresh().swept


def test_a_folder_touched_moments_ago_is_checked_again_next_time(
    folder: Path, opened: Opened
) -> None:
    note(folder, "one", "word")
    os.utime(
        folder, (T0 - 1, T0 - 1)
    )  # inside the window where a second write could share the time
    idx, _ = opened()
    assert idx.refresh().swept
    assert idx.refresh().swept
    settle(folder)
    assert idx.refresh().swept
    assert not idx.refresh().swept


def test_credential_looking_names_and_links_are_never_opened(
    folder: Path,
    tmp_path: Path,
    opened: Opened,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(folder, "ordinary", "findable text")
    secret = folder / "api-token-rotation.md"
    secret.write_text("---\nname: findable\n---\nfindable text\n")
    outside = tmp_path / "outside.md"
    outside.write_text("findable text\n")
    (folder / "linked.md").symlink_to(outside)
    (folder / "notes.txt").write_text("findable text\n")
    (folder / "MEMORY.md").write_text("- [ordinary](ordinary.md) findable\n")
    settle(folder)
    real_open = os.open

    def guarded(path: Any, *args: Any, **kwargs: Any) -> int:
        assert Path(path).name not in ("api-token-rotation.md", "linked.md")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded)
    idx, _ = opened()
    fresh = idx.refresh()
    assert (fresh.live, fresh.unopened, fresh.linked, fresh.other) == (1, 1, 1, 1)
    assert names(search(idx, ["findable"])) == ["ordinary"]


def test_a_note_changing_while_it_is_read_waits_for_the_next_look(
    folder: Path,
    opened: Opened,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = note(folder, "busy", "first half")
    real = folders.read_upto

    def interrupted(fd: int, size: int) -> bytes:
        data = real(fd, size)
        with open(path, "a") as handle:
            handle.write("second half\n")
        return data

    monkeypatch.setattr(folders, "read_upto", interrupted)
    idx, _ = opened()
    fresh = idx.refresh()
    assert (fresh.live, fresh.in_flight) == (0, 1)
    monkeypatch.setattr(folders, "read_upto", real)
    settle(folder)
    again = idx.refresh()  # an unfinished look is never trusted
    assert again.swept and (again.live, again.in_flight) == (1, 0)
    assert names(search(idx, ["second"])) == ["busy"]


def test_a_note_that_cannot_be_opened_is_counted_and_the_rest_is_still_found(
    folder: Path, opened: Opened
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can open anything")
    note(folder, "fine", "findable text")
    locked = note(folder, "locked", "findable text")
    locked.chmod(0)
    idx, _ = opened()
    fresh = idx.refresh()
    assert (fresh.live, fresh.unreadable, fresh.in_flight) == (1, 1, 0)
    assert names(search(idx, ["findable"])) == ["fine"] and not fresh.complete
    # What could not be read is tried again each time. Once it can be read, the answer is whole.
    assert idx.refresh().unreadable == 1
    locked.chmod(0o600)
    fresh = idx.refresh()
    assert fresh.complete and fresh.live == 2
    # What a note said before is not kept as its content when nobody can read what it says now.
    note(folder, "locked", "changed text").chmod(0)
    assert idx.refresh(force=True).unreadable == 1
    assert names(search(idx, ["findable"])) == ["fine"]
    assert [row[0] for row in idx.census()] == ["fine.md"]
    locked.chmod(0o600)


def test_while_another_process_updates_the_cache_the_last_look_answers(
    folder: Path,
    tmp_path: Path,
    opened: Opened,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(folder, "one", "first word")
    idx, _ = opened()
    idx.refresh()
    monkeypatch.setattr(index, "BUSY_SECONDS", 0.05)
    other, _ = opened()
    writer = sqlite3.connect(idx.path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        note(folder, "two", "second word")
        os.utime(folder, (T0 - 20, T0 - 20))
        fresh = other.refresh()
        assert fresh.busy and not fresh.swept and fresh.live == 1
        assert names(search(other, ["first"])) == ["one"]
        assert not search(other, ["second"]).hits
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    after = other.refresh()
    assert after.swept and not after.busy and after.live == 2


def test_every_shape_of_a_credential_line_is_kept_out_and_its_near_miss_stays(
    folder: Path, tmp_path: Path, opened: Opened
) -> None:
    # One value per shape, put together here so that no line of this file is shaped like a credential.
    shapes = {
        "pwd": ("pwd: {}", "pwd prints the quokka folder"),
        "pass": ("the staging pass is {}", "the tests pass on the wombat branch"),
        "bearer": ("curl -H 'X-Api: bearer {}'", "it is sent as a bearer. numbat"),
        "auth": ("auth = {}", "the auth flow uses bilby cookies"),
        "row": ("| deploy token | {} | rotated |", "| step | owner | dunnart |"),
    }
    values = {shape: "Zq" + shape.title() + "7" + "x9Kd" + "3Lm" for shape in shapes}
    under = "Zq" + "Under" + "7x9Kd3Lm"
    body = [line.format(values[shape]) for shape, (line, _) in shapes.items()]
    body += [near for _, near in shapes.values()]
    body += [
        "",
        "| Service | Secret |",
        "|---|---|",
        f"| billing | {under} |",
        "",
        "after the table: bandicoot",
    ]
    body += ["", "| Service | Region |", "|---|---|", "| billing | potoroo |"]
    replace(
        folder / "sign-in.md",
        "---\nname: sign-in\ndescription: How services sign in\nmetadata:\n  type: reference\n---\n\n"
        + "\n".join(body)
        + "\n",
    )
    idx, _ = opened()
    assert idx.refresh().live == 1
    for hidden in (*values.values(), under, "rotated", "deploy"):
        assert not search(idx, [hidden]).hits, hidden
    for kept in (
        "quokka",
        "wombat",
        "numbat",
        "bilby",
        "dunnart",
        "bandicoot",
        "potoroo",
    ):
        assert [hit.name for hit in search(idx, [kept]).hits] == ["sign-in"], kept
    assert idx.summary()["lines_left_out"] == 6
    for file in idx.path.parent.iterdir():
        data = file.read_bytes()
        for hidden in (*values.values(), under):
            assert (
                hidden.encode() not in data and hidden.lower().encode() not in data
            ), (file.name, hidden)


def test_a_line_that_matches_a_credential_pattern_is_never_indexed(
    folder: Path, tmp_path: Path, opened: Opened
) -> None:
    # Put together here, so that this file itself holds no line shaped like a credential.
    value = "Xk29vQmB" + "7tLp4Zs"
    dsn = "postgres://" + "svc_reader:" + value + "@db.internal.test:5432/app"
    plain = "Summer" + "2026" + "zq"
    block = [
        "-----BEGIN " + "RSA PRIVATE KEY" + "-----",
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
        "-----END " + "RSA PRIVATE KEY" + "-----",
    ]
    path = folder / "db-access.md"
    replace(
        path,
        "\n".join(
            [
                "---",
                "name: db-access",
                f"description: Connect with {dsn}",
                "metadata:",
                "  type: reference",
                "---",
                "",
                f"The dump in ops/dumps/app.sql came through {dsn}",
                "Rotate the token monthly, see ops/rotate.sh.",
                f"The staging password is {plain}",
                *block,
                "After the block: restart the pooler.",
            ]
        )
        + "\n",
    )
    idx, _ = opened()
    assert idx.refresh().live == 1
    for hidden in (
        value,
        "svc_reader",
        "internal",
        "dump",
        "dumps",
        plain,
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
        "staging",
    ):
        assert not search(idx, [hidden]).hits, hidden
    assert not search(idx, path="ops/dumps/app.sql").hits
    (hit,) = search(idx, ["rotate", "pooler"]).hits
    assert hit.name == "db-access" and hit.hidden == 6  # lines 3, 8, 10 and the block
    assert (
        hit.description
        == "[line 3 of db-access.md is not shown: it matches a credential pattern]"
    )
    assert hit.cites == ("ops/rotate.sh",)
    assert idx.summary()["lines_left_out"] == 6
    # Nothing of those lines is in the cache file either.
    for file in idx.path.parent.iterdir():
        data = file.read_bytes()
        for hidden in (value, plain, "svc_reader", "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"):
            assert (
                hidden.encode() not in data and hidden.lower().encode() not in data
            ), (file.name, hidden)
    # When the value is taken out of the note, its lines are indexed again.
    replace(
        path,
        path.read_text()
        .replace(dsn, "the pooler address")
        .replace(f"password is {plain}", "login moved to the vault"),
    )
    os.utime(folder, (T0 - 20, T0 - 20))
    idx.refresh()
    (again,) = search(idx, ["dump", "staging"]).hits
    assert again.description == "Connect with the pooler address"
    assert again.hidden == 3 and again.why == ("body",)  # only the key block stays out


def test_a_very_large_note_is_found_by_name_and_says_its_body_is_not_indexed(
    folder: Path, opened: Opened
) -> None:
    note(folder, "huge-log", "needle " * 2000, description="a very long capture")
    note(folder, "small", "needle once")
    idx, _ = opened(max_note_bytes=4096)
    fresh = idx.refresh()
    assert (fresh.live, fresh.oversize) == (2, 1)
    assert names(search(idx, ["needle"])) == ["small"]
    hit = search(idx, ["capture"]).hits[0]
    assert hit.name == "huge-log" and not hit.body_indexed
    assert idx.summary()["largest"] > 4096


def test_common_words_are_left_out_and_said_so(folder: Path, opened: Opened) -> None:
    for i in range(index.COMMON_FLOOR * index.COMMON_SHARE + 8):
        (folder / f"n{i}.md").write_text(
            f"---\nname: n{i}\nmetadata:\n  type: project\n---\nharness everywhere\n"
        )
        os.utime(folder / f"n{i}.md", (T0 - 9000 + i, T0 - 9000 + i))
    note(folder, "special", "harness and a zebra")
    idx, _ = opened()
    idx.refresh()
    mixed = search(idx, ["harness", "zebra", "unicorn"])
    assert names(mixed) == ["special"]
    assert (mixed.used, mixed.common) == (("zebra", "unicorn"), ("harness",))
    assert mixed.absent == ("unicorn",) and not mixed.newest
    only = search(idx, ["harness"], limit=2)
    assert only.newest and only.common == ("harness",) and not only.used
    assert names(only) == ["special", f"n{index.COMMON_FLOOR * index.COMMON_SHARE + 7}"]
    many = search(idx, [f"w{i}" for i in range(index.RARE_TERMS + 3)])
    assert len(many.used) == index.RARE_TERMS and len(many.extra) == 3


def test_subfolders_plain_notes_and_nested_indexes(
    folder: Path, opened: Opened
) -> None:
    (folder / "topic").mkdir()
    (folder / "topic" / "deep.md").write_text("# Deep note\n\nburied text\n")
    (folder / "topic" / "MEMORY.md").write_text("- buried index line\n")
    settle(folder / "topic")
    settle(folder)
    idx, _ = opened()
    assert idx.refresh().live == 1
    hit = search(idx, ["buried"]).hits[0]
    assert (hit.rel, hit.name, hit.type) == ("topic/deep.md", "deep", "unknown")
    (folder / "topic" / "second.md").write_text("more buried text\n")
    assert idx.refresh().live == 2  # the subfolder's own time changed


def test_a_subfolder_removed_mid_look_waits_and_a_removed_store_is_said_so(
    folder: Path,
    opened: Opened,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(folder, "top", "kept text")
    (folder / "topic").mkdir()
    (folder / "topic" / "deep.md").write_text("deep text\n")
    settle(folder / "topic")
    settle(folder)
    real = folders.below

    def vanishing(top: int, rel: str) -> Any:
        return real(top, "gone" if rel == "topic" else rel)

    monkeypatch.setattr(folders, "below", vanishing)
    idx, _ = opened()
    fresh = idx.refresh()
    assert (fresh.live, fresh.in_flight) == (1, 1)
    monkeypatch.setattr(folders, "below", real)
    assert idx.refresh().live == 2  # an unfinished look is looked at again
    for path in sorted(folder.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    folder.rmdir()
    with pytest.raises(HarnessError) as caught:
        idx.refresh(force=True)
    assert caught.value.code == "memory_folder_gone"


def test_an_sqlite_that_cannot_run_the_search_is_named_not_mistaken_for_damage(
    folder: Path, opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(folder, "one", "word")
    idx, _ = opened()
    idx.refresh()
    idx.close()
    before = idx.path.read_bytes()
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 42, 0))
    with pytest.raises(HarnessError) as caught:
        opened()
    assert caught.value.code == "memory_search_unsupported"
    assert idx.path.read_bytes() == before


def test_an_unreadable_cache_is_rebuilt(folder: Path, opened: Opened) -> None:
    note(folder, "one", "word")
    idx, _ = opened()
    idx.refresh()
    idx.close()
    assert (idx.path.stat().st_mode & 0o777) == 0o600
    for extra in ("-wal", "-shm"):
        Path(str(idx.path) + extra).unlink(missing_ok=True)
    idx.path.write_bytes(b"this is not a database at all, " * 64)
    again, _ = opened()
    assert again.rebuilt and again.refresh().live == 1
    assert names(search(again, ["word"])) == ["one"]


def test_a_cache_belongs_to_the_code_and_the_limit_that_made_it(
    folder: Path,
    opened: Opened,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another version of the rule or another limit has a cache of its own, also while a note cannot be read."""
    secret = note(folder, "gardener", "x", description="passcode: standing")
    note(folder, "long", "violetpearl " * 100)
    real = notes.credential_lines

    def older(text: str) -> frozenset[int]:
        return frozenset(
            n for n in real(text) if "passcode" not in text.split("\n")[n - 1]
        )

    with monkeypatch.context() as patched:
        patched.setattr(notes, "credential_lines", older)
        patched.setattr(index, "_made_by", lambda: b"an older version")
        before, _ = opened(max_note_bytes=500)
        before.refresh()
        assert before.search(index.Question(("gardener",))).hits[0].description == (
            "passcode: standing"
        )
        before.close()
    secret.chmod(0)
    now, _ = opened(max_note_bytes=500)
    if os.geteuid() != 0:
        answer, fresh = now.ask(index.Question(("gardener", "standing")), fresh=True)
        assert not answer.hits and not fresh.complete and fresh.unreadable == 1
    secret.chmod(0o600)
    answer, fresh = now.ask(index.Question(("gardener",)))
    assert fresh.complete and answer.hits[0].hidden == 1
    assert "standing" not in answer.hits[0].description
    # The body over the limit is found as soon as the limit allows it. Nothing has to be rebuilt by hand.
    assert not search(now, ["violetpearl"]).hits
    wider, _ = opened(max_note_bytes=2000)
    assert names(wider.ask(index.Question(("violetpearl",)))[0]) == ["long"]
    assert len({before.path, now.path, wider.path}) == 3


def test_every_file_that_decides_what_is_in_a_cache_gives_it_its_name() -> None:
    made = {file.relative_to(index._CORE).as_posix() for file in index._MADE_BY}  # pyright: ignore[reportPrivateUsage]
    assert {
        "memory/index.py",
        "memory/notes.py",
        "credential_text.py",
        "leak/builtins.py",
        "leak/rules.py",
        "leak/scan.py",
        "leak/text.py",
    } <= made
    assert index.filename(1) != index.filename(2)


def test_caches_of_other_versions_stay_for_a_day_and_nothing_else_is_touched(
    folder: Path, opened: Opened
) -> None:
    note(folder, "one", "word")
    idx, _ = opened()
    state = idx.path.parent
    fresh, old = (state / f"notes-{c * 16}.sqlite3" for c in "ab")
    # An early build numbered its file, with other tables under the same number.
    early = state / "index-v1.sqlite3"
    kept = state / "retired.json"
    for file in (fresh, old, Path(str(old) + "-wal"), early, kept):
        file.write_bytes(b"CREATE TABLE note(id)")
    for file in (old, Path(str(old) + "-wal"), early, kept):
        os.utime(file, (T0 - 10**9, T0 - 10**9))
    assert idx.refresh().live == 1
    assert fresh.exists() and early.exists() and kept.exists()
    assert not old.exists() and not Path(str(old) + "-wal").exists()


def test_a_save_that_keeps_size_and_time_is_noticed(
    folder: Path, opened: Opened
) -> None:
    path = note(folder, "guide", "Read the first version")
    idx, clock = opened()
    idx.refresh()
    was = path.stat()
    path.write_text(path.read_text().replace("first", "sixth"))
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert path.stat().st_size == was.st_size
    # A note that is given is read once more: what it said before is in no answer.
    answer, _ = idx.ask(index.Question(("first",)))
    assert not answer.hits
    assert names(search(idx, ["sixth"])) == ["guide"]
    path.write_text(path.read_text().replace("sixth", "third"))
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    clock.advance(1)
    assert idx.refresh(force=True).changed == 1


def test_only_what_the_cache_read_is_given_and_only_if_it_passes(
    folder: Path, opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = note(folder, "plan", "the violet plan")
    note(folder, "other", "the violet other")
    idx, _ = opened()
    seen: dict[str, bytes] = {}

    def passes(rel: str, data: bytes) -> bool:
        seen[rel] = data
        return rel != "other.md"

    answer, _ = idx.ask(index.Question(("violet",)), passes=passes)
    assert names(answer) == ["plan"] and answer.withheld == 1
    assert seen["plan.md"] == path.read_bytes()
    # Somebody saves it again and again: it is left out, and the answer says that something is missing.
    real = folders.read

    def restless(top: int, rel: str, **limits: int) -> folders.File | None:
        if rel == "plan.md":
            with open(path, "a") as handle:
                handle.write("more\n")
        return real(top, rel, **limits)

    monkeypatch.setattr(folders, "read", restless)
    answer, _ = idx.ask(index.Question(("violet",)))
    assert names(answer) == ["other"] and answer.unread == 1


def test_while_the_cache_is_held_a_note_that_is_gone_is_not_given(
    folder: Path, opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = note(folder, "old", "coldcompass")
    note(folder, "stays", "coldcompass too")
    monkeypatch.setattr(index, "BUSY_SECONDS", 0.05)
    idx, _ = opened()
    idx.refresh()
    writer = sqlite3.connect(idx.path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        old.unlink()
        answer, fresh = idx.ask(index.Question(("coldcompass",)), fresh=True)
        assert names(answer) == ["stays"] and answer.unread == 1
        assert fresh.busy and not fresh.complete
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    answer, fresh = idx.ask(index.Question(("coldcompass",)), fresh=True)
    assert names(answer) == ["stays"] and fresh.complete and not answer.unread


def test_two_first_readers_read_each_note_once_between_them(
    folder: Path, opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(folder, "one", "compass")
    first, _ = opened()
    second, _ = opened()
    read: list[str] = []
    real = folders.read

    def counted(top: int, rel: str, **limits: int) -> folders.File | None:
        read.append(rel)
        return real(top, rel, **limits)

    monkeypatch.setattr(folders, "read", counted)
    # The second has seen an empty cache, and waits while the first one fills it.
    empty = second._meta()  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(second, "_meta", lambda: empty)
    assert first.refresh().changed == 1
    fresh = second.refresh()
    assert fresh.changed == 0 and fresh.live == 1 and read == ["one.md"]
    assert names(search(second, ["compass"])) == ["one"]


def test_what_is_shown_is_checked_as_it_is_shown(folder: Path, opened: Opened) -> None:
    """A name, a value that an escape in quotes hides from its line, and a name beside its description."""
    word = "violet" + "leaf"
    code = "48" + "15"
    replace(folder / f"pwd: {word}.md", "# compass\n")
    replace(
        folder / "garden.md", f'---\nname: garden\ndescription: "PIN:\\t{code}"\n---\n'
    )
    replace(
        folder / "login.md", f"---\nname: the PIN\ndescription: {code}\n---\nwombat\n"
    )
    replace(
        folder / "named.md",
        f'---\nname: "PIN:\\t{code}"\ndescription: fine\n---\nnumbat\n',
    )
    idx, _ = opened()
    fresh = idx.refresh()
    assert fresh.unopened == 1 and fresh.live == 3
    assert not search(idx, ["compass"]).hits
    for asked, line in (("garden", 3), ("wombat", 3), ("numbat", 2)):
        (hit,) = search(idx, [asked]).hits
        assert hit.hidden == 1 and code not in hit.name + hit.description, asked
        assert line == 2 or hit.description.startswith(f"[line {line} of ")
    assert search(idx, ["numbat"]).hits[0].name == "named"
    for file in idx.path.parent.iterdir():
        data = file.read_bytes()
        assert word.encode() not in data and code.encode() not in data


def test_retired_notes_are_asked_on_their_own(folder: Path, opened: Opened) -> None:
    old = note(folder, "old", "the numbat plan", kind="project")
    note(folder, "new", "the wombat plan", kind="project")
    sha = folders.sha256(old.read_bytes())
    idx, _ = opened(
        {("old.md", sha), ("new.md", "what it said before"), ("gone.md", sha)}
    )
    idx.look()
    current = index.Question(("plan",))
    retired = index.Question(("plan",), retired=True)
    assert names(idx.search(current)) == ["new"]
    assert names(idx.search(retired)) == ["old"]
    only = idx.search(index.Question(("numbat",)))
    assert not only.hits and only.others and not only.absent
    assert not idx.search(index.Question(("quokka",))).others
    assert [row[0] for row in idx.census()] == ["new.md"]
    assert idx.start(limit=9)[0] == {"project": 1}
    assert idx.summary()["retired"] == 1 and idx.summary()["types"] == {"project": 2}
    # Saved again, it says something else, and that is not what was retired.
    note(folder, "old", "the numbat plan, once more", kind="project")
    assert idx.refresh(force=True).changed == 1
    assert sorted(names(idx.search(current))) == ["new", "old"]


def test_nothing_is_reached_through_a_link(
    folder: Path, tmp_path: Path, opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when a folder becomes one between the listing and the reading."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "deep.md").write_text("a violet secret\n")
    (folder / "topic").mkdir()
    (folder / "topic" / "deep.md").write_text("a violet note\n")
    real = folders.read

    def swapped(top: int, rel: str, **limits: int) -> folders.File | None:
        if rel == "topic/deep.md" and not (folder / "topic").is_symlink():
            (folder / "topic").rename(tmp_path / "moved")
            (folder / "topic").symlink_to(outside)
        return real(top, rel, **limits)

    monkeypatch.setattr(folders, "read", swapped)
    idx, _ = opened()
    fresh = idx.refresh()
    assert (fresh.live, fresh.in_flight) == (0, 1) and not fresh.complete
    assert not search(idx, ["violet"]).hits
    again = idx.refresh()
    assert (again.live, again.linked, again.complete) == (0, 1, True)
