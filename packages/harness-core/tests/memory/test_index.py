"""The rebuildable cache: what it notices, what it answers, and what each costs. Every note is synthetic."""

import ast
import hashlib
import inspect
import os
import sqlite3
import textwrap
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from harness_core.clock import ManualClock
from harness_core.errors import HarnessError
from harness_core.memory import index, notes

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
def opened(
    folder: Path, tmp_path: Path
) -> Iterator[Callable[..., tuple[index.Index, ManualClock]]]:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    made: list[index.Index] = []

    def start(**kwargs: Any) -> tuple[index.Index, ManualClock]:
        clock = ManualClock(T0 * NS)
        idx = index.Index(
            folder,
            state,
            max_note_bytes=kwargs.get("max_note_bytes", 4 << 20),
            clock=clock,
        ).__enter__()
        made.append(idx)
        return idx, clock

    yield start
    for idx in made:
        idx.__exit__(None, None, None)


def names(answer: index.Answer) -> list[str]:
    return [hit.name for hit in answer.hits]


def test_a_word_in_the_name_ranks_above_the_same_word_in_a_body(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    note(folder, "alembic-heads", "Two heads break the migration gate.")
    note(folder, "release-steps", "Check alembic before the release.", kind="project")
    note(folder, "unrelated", "Nothing to see.")
    idx, _ = opened()
    fresh = idx.refresh(refresh_seconds=300)
    assert fresh.swept and fresh.live == 3 and fresh.changed == 3
    answer = idx.search(words=["alembic"])
    assert names(answer) == ["alembic-heads", "release-steps"]
    assert answer.used == ("alembic",) and not answer.more
    first, second = answer.hits
    assert first.why == ("name", "description") and second.why == ("body",)
    assert (first.type, second.type) == ("feedback", "project")
    assert names(idx.search(words=["alembic"], type_="project")) == ["release-steps"]
    assert names(idx.search(topic=["alembic"])) == ["alembic-heads"]
    limited = idx.search(words=["alembic"], limit=1)
    assert names(limited) == ["alembic-heads"] and limited.more


def test_a_note_is_found_by_a_file_it_cites(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    note(folder, "exact", "Fixed in `packages/core/cache.py`.", age_s=900)
    note(folder, "same-name", "Also see other/place/cache.py for the old one.")
    note(folder, "bare", "The file `cache.py` moved.", age_s=7200)
    note(folder, "other", "Touches packages/core/gate.py only.")
    idx, _ = opened()
    idx.refresh(refresh_seconds=300)
    answer = idx.search(path="./packages/core/cache.py")
    # The same path first, then a bare file name that could be it, then the same name somewhere else.
    assert names(answer) == ["exact", "bare", "same-name"]
    assert answer.hits[0].why == ("cites packages/core/cache.py",)
    assert answer.hits[1].why == ("cites cache.py",)
    cited = idx.cites_for([hit.id for hit in answer.hits])
    assert cited[answer.hits[0].id] == ["packages/core/cache.py"]
    both = idx.search(words=["gate"], path="packages/core/cache.py", limit=5)
    assert names(both) == ["exact", "bare", "same-name", "other"]


def test_an_unchanged_folder_costs_no_listing_no_read_and_the_same_statements_at_any_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts: dict[int, tuple[int, int]] = {}
    for size in (1, 1000):
        folder = tmp_path / f"memory-{size}"
        folder.mkdir()
        for i in range(size):
            (folder / f"note-{i}.md").write_text(
                f"---\nname: note-{i}\ndescription: synthetic {i}\nmetadata:\n  type: project\n---\n"
                f"shared words and unique{i} see src/mod{i % 7}/file.py\n"
            )
        settle(folder)
        state = tmp_path / f"state-{size}"
        state.mkdir(mode=0o700)
        clock = ManualClock(T0 * NS)
        with index.Index(folder, state, max_note_bytes=4 << 20, clock=clock) as idx:
            assert idx.refresh(refresh_seconds=300).live == size
            changed = idx.statements
            (folder / "note-0.md").write_text("---\nname: note-0\n---\nrewritten\n")
            os.utime(folder, (T0 - 30, T0 - 30))
            before = idx.statements
            assert idx.refresh(refresh_seconds=300, force=True).changed == 1
            one_change = idx.statements - before
            settle(folder)
            idx.refresh(refresh_seconds=300, force=True)
        with index.Index(folder, state, max_note_bytes=4 << 20, clock=clock) as idx:
            with monkeypatch.context() as patch:
                patch.setattr(os, "scandir", _refuse)
                patch.setattr(os, "open", _refuse)
                fresh = idx.refresh(refresh_seconds=300)
                assert not fresh.swept and fresh.live == size
                assert len(idx.search(words=["unique0", "rewritten"]).hits) == 1
                cited = idx.search(path="src/mod3/file.py", limit=3).hits
                assert len(cited) == (3 if size == 1000 else 0)
            counts[size] = (idx.statements, one_change)
        assert changed > 0
    assert counts[1] == counts[1000]


def _refuse(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("an unchanged folder must not be listed or read")


def test_steady_state_statements_never_scan_a_whole_table(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    note(folder, "one", "word")
    idx, _ = opened()
    idx.refresh(refresh_seconds=300)
    plans = idx.plans()
    assert set(plans) == {"match", "path", "newest", "fields", "cites", "common"}
    for name, plan in plans.items():
        assert "SCAN n" not in plan and "SCAN c" not in plan, (name, plan)
        assert "SCAN note" not in plan and "SCAN cite" not in plan, (name, plan)
        # For a virtual table "INDEX 0:" with nothing after it is a scan with no constraint at all.
        assert "VIRTUAL TABLE INDEX 0: " not in plan + " ", (name, plan)
        assert not plan.endswith("VIRTUAL TABLE INDEX 0:"), (name, plan)


def test_changes_made_by_rename_are_seen_at_once_and_appends_within_the_time_limit(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    kept = note(folder, "kept", "original wording")
    gone = note(folder, "gone", "soon deleted")
    idx, clock = opened()
    idx.refresh(refresh_seconds=300)
    # Rename-replace, a new note and a delete all change the folder's own time.
    replace(kept, kept.read_text().replace("original", "revised"))
    note(folder, "added", "brand new")
    gone.unlink()
    os.utime(folder, (T0 - 20, T0 - 20))
    fresh = idx.refresh(refresh_seconds=300)
    assert (fresh.swept, fresh.changed, fresh.removed, fresh.live) == (True, 2, 1, 2)
    assert names(idx.search(words=["revised"])) == ["kept"]
    assert not idx.search(words=["original"]).hits
    assert not idx.search(words=["deleted"]).hits
    # An append in place does not: it is found when the time limit has passed, or when asked.
    with open(kept, "a") as handle:
        handle.write("appended later\n")
    os.utime(folder, (T0 - 20, T0 - 20))
    assert not idx.refresh(refresh_seconds=300).swept
    assert not idx.search(words=["appended"]).hits
    stale = idx.search(words=["revised"])
    assert idx.stale(stale.hits)
    clock.advance(301)
    assert idx.refresh(refresh_seconds=300).swept
    assert names(idx.search(words=["appended"])) == ["kept"]
    assert not idx.stale(idx.search(words=["appended"]).hits)
    with open(kept, "a") as handle:
        handle.write("forced\n")
    assert idx.refresh(refresh_seconds=300, force=True).changed == 1
    assert idx.refresh(refresh_seconds=0).swept


def test_a_folder_touched_moments_ago_is_checked_again_next_time(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    note(folder, "one", "word")
    os.utime(
        folder, (T0 - 1, T0 - 1)
    )  # inside the window where a second write could share the time
    idx, _ = opened()
    assert idx.refresh(refresh_seconds=300).swept
    assert idx.refresh(refresh_seconds=300).swept
    settle(folder)
    assert idx.refresh(refresh_seconds=300).swept
    assert not idx.refresh(refresh_seconds=300).swept


def test_credential_looking_names_and_links_are_never_opened(
    folder: Path,
    tmp_path: Path,
    opened: Callable[..., tuple[index.Index, ManualClock]],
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
    fresh = idx.refresh(refresh_seconds=300)
    assert (fresh.live, fresh.unopened, fresh.linked, fresh.other) == (1, 1, 1, 1)
    assert names(idx.search(words=["findable"])) == ["ordinary"]


def test_a_note_changing_while_it_is_read_waits_for_the_next_look(
    folder: Path,
    opened: Callable[..., tuple[index.Index, ManualClock]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = note(folder, "busy", "first half")
    real = index.read_upto

    def interrupted(fd: int, size: int) -> bytes:
        data = real(fd, size)
        with open(path, "a") as handle:
            handle.write("second half\n")
        return data

    monkeypatch.setattr(index, "read_upto", interrupted)
    idx, _ = opened()
    fresh = idx.refresh(refresh_seconds=300)
    assert (fresh.live, fresh.in_flight) == (0, 1)
    monkeypatch.setattr(index, "read_upto", real)
    settle(folder)
    again = idx.refresh(refresh_seconds=300)  # an unfinished look is never trusted
    assert again.swept and (again.live, again.in_flight) == (1, 0)
    assert names(idx.search(words=["second"])) == ["busy"]


def test_a_note_that_cannot_be_opened_is_counted_and_the_rest_is_still_found(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can open anything")
    note(folder, "fine", "findable text")
    locked = note(folder, "locked", "findable text")
    locked.chmod(0)
    idx, _ = opened()
    fresh = idx.refresh(refresh_seconds=300)
    assert (fresh.live, fresh.unreadable, fresh.in_flight) == (1, 1, 0)
    assert names(idx.search(words=["findable"])) == ["fine"]
    assert not idx.refresh(
        refresh_seconds=300
    ).swept  # reported, and not a reason to look again every time


def test_while_another_process_updates_the_cache_the_last_look_answers(
    folder: Path,
    tmp_path: Path,
    opened: Callable[..., tuple[index.Index, ManualClock]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(folder, "one", "first word")
    idx, _ = opened()
    idx.refresh(refresh_seconds=300)
    monkeypatch.setattr(index, "BUSY_SECONDS", 0.05)
    other, _ = opened()
    writer = sqlite3.connect(tmp_path / "state" / index.FILENAME, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        note(folder, "two", "second word")
        os.utime(folder, (T0 - 20, T0 - 20))
        fresh = other.refresh(refresh_seconds=300)
        assert fresh.busy and not fresh.swept and fresh.live == 1
        assert names(other.search(words=["first"])) == ["one"]
        assert not other.search(words=["second"]).hits
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    after = other.refresh(refresh_seconds=300)
    assert after.swept and not after.busy and after.live == 2


def test_every_shape_of_a_credential_line_is_kept_out_and_its_near_miss_stays(
    folder: Path, tmp_path: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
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
    assert idx.refresh(refresh_seconds=300).live == 1
    for hidden in (*values.values(), under, "rotated", "deploy"):
        assert not idx.search(words=[hidden]).hits, hidden
    for kept in (
        "quokka",
        "wombat",
        "numbat",
        "bilby",
        "dunnart",
        "bandicoot",
        "potoroo",
    ):
        assert [hit.name for hit in idx.search(words=[kept]).hits] == ["sign-in"], kept
    assert idx.summary()["lines_left_out"] == 6
    for file in (tmp_path / "state").iterdir():
        data = file.read_bytes()
        for hidden in (*values.values(), under):
            assert (
                hidden.encode() not in data and hidden.lower().encode() not in data
            ), (file.name, hidden)


def test_notes_are_read_again_when_the_leak_engines_rules_change(
    folder: Path,
    opened: Callable[..., tuple[index.Index, ManualClock]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(
        folder,
        "runbook",
        "Restart the kookaburra pooler.\nKeep the wallaby queue short.",
    )
    idx, _ = opened()
    assert idx.refresh(refresh_seconds=300).live == 1
    assert idx.search(words=["kookaburra"]).hits
    # The same engine file: the folder is not looked at again and the engine is not even loaded.
    asked: list[int] = []

    def other_rules() -> str:
        asked.append(1)
        return "the digest of other rules"

    monkeypatch.setattr(notes, "token_shapes_id", other_rules)
    assert not idx.refresh(refresh_seconds=300).swept and not asked
    # The engine's rule file is another one now, and with it what counts as a token shape.
    monkeypatch.setattr(index, "_engine_stamp", lambda: "another file")
    real = notes.credential_lines

    def wider(text: str) -> frozenset[int]:
        new = {n for n, line in enumerate(text.split("\n"), 1) if "kookaburra" in line}
        return real(text) | new

    monkeypatch.setattr(notes, "credential_lines", wider)
    again = idx.refresh(refresh_seconds=300)
    assert again.swept and again.changed == 1 and asked == [1]
    assert not idx.search(words=["kookaburra"]).hits
    assert idx.search(words=["wallaby"]).hits
    # Recorded: the next look is the cheap one again, and the engine is not asked again.
    assert not idx.refresh(refresh_seconds=300).swept and asked == [1]
    # A rule file with the same rules (a reinstall): asked once, nothing read again.
    monkeypatch.setattr(index, "_engine_stamp", lambda: "a reinstalled file")
    same = idx.refresh(refresh_seconds=300)
    assert same.swept and same.changed == 0 and asked == [1, 1]


def test_the_cache_format_is_raised_whenever_the_rule_is_edited() -> None:
    def shape(function: Callable[..., object]) -> str:
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
        body = cast(ast.FunctionDef, tree.body[0]).body
        if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            del body[0]  # wording is not the rule
        return ast.unparse(tree)

    rule = [
        shape(notes.credential_lines),
        shape(notes._table_lines),  # pyright: ignore[reportPrivateUsage]
        shape(notes._cells),  # pyright: ignore[reportPrivateUsage]
        *(
            pattern.pattern
            for pattern in (
                notes._CREDENTIAL_VALUE,  # pyright: ignore[reportPrivateUsage]
                notes._CREDENTIAL_WORD,  # pyright: ignore[reportPrivateUsage]
                notes._RULE_CELL,  # pyright: ignore[reportPrivateUsage]
                notes._VALUE,  # pyright: ignore[reportPrivateUsage]
                notes._PIPE,  # pyright: ignore[reportPrivateUsage]
                notes._BLOCK_END,  # pyright: ignore[reportPrivateUsage]
            )
        ),
    ]
    digest = hashlib.sha256("\n".join(rule).encode()).hexdigest()[:16]
    # A cache holds what the rule let in when it was built. If this fails you edited the rule: raise
    # `index.FORMAT`, so that every older cache is dropped when it is next opened, and record both here.
    assert (index.FORMAT, digest) == (3, "ee57c0ee90dd7a82")


def test_a_line_that_matches_a_credential_pattern_is_never_indexed(
    folder: Path, tmp_path: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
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
    assert idx.refresh(refresh_seconds=300).live == 1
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
        assert not idx.search(words=[hidden]).hits, hidden
    assert not idx.search(path="ops/dumps/app.sql").hits
    (hit,) = idx.search(words=["rotate", "pooler"]).hits
    assert hit.name == "db-access" and hit.hidden == 6  # lines 3, 8, 10 and the block
    assert (
        hit.description
        == "[line 3 of db-access.md is not shown: it matches a credential pattern]"
    )
    assert idx.cites_for([hit.id]) == {hit.id: ["ops/rotate.sh"]}
    assert idx.summary()["lines_left_out"] == 6
    # Nothing of those lines is in the cache file either.
    for file in (tmp_path / "state").iterdir():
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
    idx.refresh(refresh_seconds=300)
    (again,) = idx.search(words=["dump", "staging"]).hits
    assert again.description == "Connect with the pooler address"
    assert again.hidden == 3 and again.why == ("body",)  # only the key block stays out


def test_a_very_large_note_is_found_by_name_and_says_its_body_is_not_indexed(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    note(folder, "huge-log", "needle " * 2000, description="a very long capture")
    note(folder, "small", "needle once")
    idx, _ = opened(max_note_bytes=4096)
    fresh = idx.refresh(refresh_seconds=300)
    assert (fresh.live, fresh.oversize) == (2, 1)
    assert names(idx.search(words=["needle"])) == ["small"]
    hit = idx.search(words=["capture"]).hits[0]
    assert hit.name == "huge-log" and not hit.body_indexed
    assert idx.summary()["largest"] > 4096


def test_common_words_are_left_out_and_said_so(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    for i in range(index.COMMON_FLOOR * index.COMMON_SHARE + 8):
        (folder / f"n{i}.md").write_text(
            f"---\nname: n{i}\nmetadata:\n  type: project\n---\nharness everywhere\n"
        )
        os.utime(folder / f"n{i}.md", (T0 - 9000 + i, T0 - 9000 + i))
    note(folder, "special", "harness and a zebra")
    idx, _ = opened()
    idx.refresh(refresh_seconds=300)
    mixed = idx.search(words=["harness", "zebra", "unicorn"])
    assert names(mixed) == ["special"]
    assert (mixed.used, mixed.common) == (("zebra", "unicorn"), ("harness",))
    assert mixed.absent == ("unicorn",) and not mixed.newest
    only = idx.search(words=["harness"], limit=2)
    assert only.newest and only.common == ("harness",) and not only.used
    assert names(only) == ["special", f"n{index.COMMON_FLOOR * index.COMMON_SHARE + 7}"]
    many = idx.search(words=[f"w{i}" for i in range(index.RARE_TERMS + 3)])
    assert len(many.used) == index.RARE_TERMS and len(many.extra) == 3


def test_subfolders_plain_notes_and_nested_indexes(
    folder: Path, opened: Callable[..., tuple[index.Index, ManualClock]]
) -> None:
    (folder / "topic").mkdir()
    (folder / "topic" / "deep.md").write_text("# Deep note\n\nburied text\n")
    (folder / "topic" / "MEMORY.md").write_text("- buried index line\n")
    settle(folder / "topic")
    settle(folder)
    idx, _ = opened()
    assert idx.refresh(refresh_seconds=300).live == 1
    hit = idx.search(words=["buried"]).hits[0]
    assert (hit.rel, hit.name, hit.type) == ("topic/deep.md", "deep", "unknown")
    (folder / "topic" / "second.md").write_text("more buried text\n")
    assert (
        idx.refresh(refresh_seconds=300).live == 2
    )  # the subfolder's own time changed


def test_a_subfolder_removed_mid_look_waits_and_a_removed_store_is_said_so(
    folder: Path,
    opened: Callable[..., tuple[index.Index, ManualClock]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(folder, "top", "kept text")
    (folder / "topic").mkdir()
    (folder / "topic" / "deep.md").write_text("deep text\n")
    settle(folder / "topic")
    settle(folder)
    real = os.scandir

    def vanishing(path: Any) -> Any:
        if Path(path).name == "topic":
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(os, "scandir", vanishing)
    idx, _ = opened()
    fresh = idx.refresh(refresh_seconds=300)
    assert (fresh.live, fresh.in_flight) == (1, 1)
    monkeypatch.setattr(os, "scandir", real)
    assert (
        idx.refresh(refresh_seconds=300).live == 2
    )  # an unfinished look is looked at again
    for path in sorted(folder.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    folder.rmdir()
    with pytest.raises(HarnessError) as caught:
        idx.refresh(refresh_seconds=300, force=True)
    assert caught.value.code == "memory_folder_gone"


def test_an_sqlite_that_cannot_run_the_search_is_named_not_mistaken_for_damage(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(folder, "one", "word")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    with index.Index(folder, state, max_note_bytes=4096) as idx:
        idx.refresh(refresh_seconds=300)
    before = (state / index.FILENAME).read_bytes()
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 42, 0))
    with pytest.raises(HarnessError) as caught:
        index.Index(folder, state, max_note_bytes=4096).__enter__()
    assert caught.value.code == "memory_search_unsupported"
    assert (state / index.FILENAME).read_bytes() == before


def test_caches_of_older_formats_are_removed_and_a_newer_one_is_left_alone(
    folder: Path, tmp_path: Path
) -> None:
    note(folder, "one", "word")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    older = [state / f"index-v{index.FORMAT - 1}.sqlite3{s}" for s in ("", "-wal")]
    newer = state / f"index-v{index.FORMAT + 1}.sqlite3"
    for file in (*older, newer):
        file.write_bytes(b"every word of every note")
    with index.Index(folder, state, max_note_bytes=4096) as idx:
        assert idx.refresh(refresh_seconds=300).live == 1 and not idx.rebuilt
    assert not any(file.exists() for file in older)
    assert newer.read_bytes() == b"every word of every note"
    assert (state / index.FILENAME).name == f"index-v{index.FORMAT}.sqlite3"


def test_a_file_from_another_format_is_refused_and_an_unreadable_cache_is_rebuilt(
    folder: Path, tmp_path: Path
) -> None:
    note(folder, "one", "word")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    with index.Index(folder, state, max_note_bytes=4096) as idx:
        idx.refresh(refresh_seconds=300)
    path = state / index.FILENAME
    assert (path.stat().st_mode & 0o777) == 0o600
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version=99")
    db.close()
    before = path.read_bytes()
    with pytest.raises(HarnessError) as caught:
        index.Index(folder, state, max_note_bytes=4096).__enter__()
    assert caught.value.code == "memory_index_format"
    assert path.read_bytes() == before
    for extra in ("-wal", "-shm"):
        Path(str(path) + extra).unlink(missing_ok=True)
    path.write_bytes(b"this is not a database at all, " * 64)
    with index.Index(folder, state, max_note_bytes=4096) as idx:
        assert idx.rebuilt and idx.refresh(refresh_seconds=300).live == 1
        assert [hit.name for hit in idx.search(words=["word"]).hits] == ["one"]
