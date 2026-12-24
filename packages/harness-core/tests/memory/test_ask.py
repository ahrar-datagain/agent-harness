"""One look at a folder of notes and what a question gets from it. Every note and every value here is invented."""

import os
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import ask, folders, notes, policy, retire, stores

DAY = 86_400
T0 = 1_800_000_000


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "memory"
    path.mkdir()
    return path


def store(folder: Path, **rules: int) -> stores.Store:
    return stores.Store("project", folder, True, rules=policy.validate_memory(rules))


def note(
    folder: Path,
    name: str,
    body: str = "",
    *,
    kind: str = "feedback",
    description: str = "",
    over: Path | None = None,
    days: float = 0,
) -> Path:
    """Write a note. ``over``: it takes over from that one, as that one is now. ``days``: how old its file is."""
    path = folder / f"{name}.md"
    claim = ""
    if over is not None:
        said = ask.claim(over.name, folders.sha256(over.read_bytes()))
        claim = f'  supersedes: "{said}"\n'
    path.write_text(
        f"---\nname: {name}\ndescription: {description or name}\nmetadata:\n  type: {kind}\n{claim}---\n\n{body}\n"
    )
    os.utime(path, (T0 - days * DAY, T0 - days * DAY))
    return path


type Asked = Callable[..., ask.Answer]


@pytest.fixture
def asked(config: paths.HarnessPaths, folder: Path) -> Asked:
    def question(*words: str, **more: Any) -> ask.Answer:
        found = ask.look(config, store(folder))
        assert found.complete
        return ask.ask([found], ask.Question(words, **more))

    return question


def names(hits: Sequence[ask.Hit]) -> list[str]:
    return [hit.seen.note.name for hit in hits]


def standing(config: paths.HarnessPaths, folder: Path) -> dict[str, bool]:
    """Every note, and whether it holds."""
    found = ask.look(config, store(folder))
    return {seen.note.name: seen.current for seen in found.notes}


# --- one moment ---------------------------------------------------------------------------------------------------------


def test_no_answer_is_put_together_from_two_moments(
    config: paths.HarnessPaths, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note is added and the one before it is retired while somebody reads. There was no moment without either."""
    first = note(folder, "first", "orchard")
    real = folders.listing
    looks = 0

    def then_somebody_works(top: int) -> folders.Listing:
        nonlocal looks
        looks += 1
        listed = real(top)
        if looks == 1:
            note(folder, "second", "orchard")
            sha = folders.sha256(first.read_bytes())
            assert retire.put(store(folder), first.name, sha)
        return listed

    monkeypatch.setattr(folders, "listing", then_somebody_works)
    found = ask.look(config, store(folder))
    assert found.complete and looks == 4  # once more after the change, and it held
    answer = ask.ask([found], ask.Question(("orchard",)))
    assert names(answer.hits) == ["second"] and answer.past == 1


def test_notes_that_never_stand_still_are_said_not_guessed(
    config: paths.HarnessPaths, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(folder, "quiet", "orchard")
    real = folders.listing

    def always_one_more(top: int) -> folders.Listing:
        note(folder, f"extra-{len(list(folder.iterdir()))}", "orchard")
        return real(top)

    monkeypatch.setattr(folders, "listing", always_one_more)
    found = ask.look(config, store(folder))
    assert not found.steady and not found.complete
    assert "quiet" in {seen.note.name for seen in found.notes}


def test_a_save_in_the_same_tick_of_the_clock_is_seen_in_the_next_round(
    config: paths.HarnessPaths, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It changes nothing that a listing tells. The retirement right after it does."""

    def same(info: os.stat_result) -> folders.Signature:
        return info.st_size, 0, 0, 0

    path = folder / "plan.md"
    path.write_text("state: apple\n")
    monkeypatch.setattr(folders, "signature", same)
    real, done = folders.read, False

    def then_saved(top: int, rel: str, **limits: int) -> folders.File | None:
        nonlocal done
        file = real(top, rel, **limits)
        if not done:
            done = True
            path.write_text("state: berry\n")
            retire.put(store(folder), "plan.md", folders.sha256(path.read_bytes()))
        return file

    monkeypatch.setattr(folders, "read", then_saved)
    (seen,) = ask.look(config, store(folder)).notes
    assert seen.note.body == "state: berry\n" and not seen.current


def test_a_note_saved_while_it_is_read_is_read_again(
    config: paths.HarnessPaths, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = note(folder, "busy", "first wording")
    real, saved = folders.read, 0

    def interrupted(top: int, rel: str, **limits: int) -> folders.File | None:
        nonlocal saved
        file = real(top, rel, **limits)
        if not saved:
            saved += 1
            path.write_text("second wording\n")
        return file

    monkeypatch.setattr(folders, "read", interrupted)
    found = ask.look(config, store(folder))
    assert found.complete and [s.note.body for s in found.notes] == ["second wording\n"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_what_cannot_be_read_is_counted_and_the_rest_is_found(
    config: paths.HarnessPaths, folder: Path
) -> None:
    note(folder, "fine", "findable")
    note(folder, "locked", "findable").chmod(0)
    (folder / "closed").mkdir(mode=0)
    found = ask.look(config, store(folder))
    (folder / "closed").chmod(0o700)
    assert found.steady and found.unreadable == 2 and not found.complete
    assert [seen.rel for seen in found.notes] == ["fine.md"]
    with pytest.raises(HarnessError) as caught:
        ask.look(config, store(folder / "gone"))
    assert caught.value.code == "memory_folder_gone"
    assert ask.look(config, stores.Store("project", folder / "gone", False)).complete


def test_only_plain_notes_are_opened_and_nothing_is_reached_through_a_link(
    config: paths.HarnessPaths,
    folder: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(folder, "ordinary", "findable")
    (folder / "api-token-rotation.md").write_text("findable\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "deep.md").write_text("findable, and somebody else's\n")
    (folder / "linked.md").symlink_to(outside / "deep.md")
    (folder / "notes.txt").write_text("findable\n")
    (folder / "MEMORY.md").write_text("findable\n")
    (folder / "topic").mkdir()
    (folder / "topic" / "deep.md").write_text("# Deep\n\nfindable\n")
    (folder / "topic" / "MEMORY.md").write_text("findable\n")
    real = folders.read

    def swapped(top: int, rel: str, **limits: int) -> folders.File | None:
        assert rel in ("ordinary.md", "topic/deep.md")
        if rel == "topic/deep.md" and not (folder / "topic").is_symlink():
            (folder / "topic").rename(tmp_path / "moved")
            (folder / "topic").symlink_to(outside)
        return real(top, rel, **limits)

    found = ask.look(config, store(folder))
    assert sorted(s.rel for s in found.notes) == ["ordinary.md", "topic/deep.md"]
    seen = found.listing
    assert (seen.unopened, seen.linked, seen.other, seen.index) == (1, 1, 1, True)
    monkeypatch.setattr(folders, "read", swapped)
    found = ask.look(config, store(folder))
    assert found.complete and [s.rel for s in found.notes] == ["ordinary.md"]


# --- what may be shown, before anything is counted ------------------------------------------------------------------------


def test_a_hidden_word_changes_no_answer(
    config: paths.HarnessPaths, folder: Path
) -> None:
    """Two folders that differ in one hidden value of the same length. How often a word is there decides how much it weighs,
    so counting the hidden one would change the order of notes that have nothing to do with it."""

    def answers(value: str) -> list[object]:
        for number in range(1, 21):
            body = "field " * 5
            if number < 5:
                body = "orchard marigold"
            elif number == 5:
                body = "orchard plant"
            elif number == 6:
                body = "marigold plant plant"
            elif number == 7:
                body = "field " * 60 + f"\npwd: {value}"
            (folder / f"n{number:02}.md").write_text(f"# Plot\n\n{body}\n")
            os.utime(folder / f"n{number:02}.md", (T0, T0))
        found = ask.look(config, store(folder))
        assert sum(seen.hidden for seen in found.notes) == 1
        out: list[object] = []
        for words in (("orchard", "marigold"), ("orchard",), ("sparrow",)):
            for limit in (5, 50):
                for topic in ((), ("plot",)):
                    question = ask.Question(words, topic, limit=limit)
                    answer = ask.ask([found], question)
                    out.append((names(answer.hits), answer.matching, answer.past))
        return out

    assert answers("sparrow") == answers("orchard")


def test_every_shape_of_a_credential_line_stays_out_and_its_near_miss_is_found(
    folder: Path, asked: Asked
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
    body += ["", "| Service | Secret |", "|---|---|", f"| billing | {under} |"]
    body += ["", "after the table: bandicoot"]
    note(folder, "sign-in", "\n".join(body))
    for hidden in (*values.values(), under, "rotated", "deploy"):
        assert not asked(*notes.tokens(hidden)).hits, hidden
    for word in ("quokka", "wombat", "numbat", "bilby", "dunnart", "bandicoot"):
        (hit,) = asked(word).hits
        assert hit.seen.hidden == 6


def test_a_note_over_the_size_limit_is_known_by_its_name_and_by_all_it_says(
    config: paths.HarnessPaths, folder: Path
) -> None:
    large = note(folder, "huge-log", "needle " * 20_000, description="a long capture")
    note(folder, "small", "needle once")
    limited = store(folder, max_note_bytes=4096)
    found = ask.look(config, limited)
    assert names(ask.ask([found], ask.Question(("needle",))).hits) == ["small"]
    (hit,) = ask.ask([found], ask.Question(("capture",))).hits
    assert hit.seen.rel == "huge-log.md" and not hit.seen.whole
    # Retired under one limit it is retired under any other. A change at its very end makes it another note.
    assert retire.put(limited, "huge-log.md", hit.seen.sha)
    for one in (limited, store(folder)):
        past = [s.rel for s in ask.look(config, one).notes if not s.current]
        assert past == ["huge-log.md"]
    data = large.read_bytes()
    large.write_bytes(data[:-8] + b"another\n")
    assert all(seen.current for seen in ask.look(config, limited).notes)


# --- which notes still hold -------------------------------------------------------------------------------------------------


def test_the_newest_of_a_chain_holds_and_an_old_word_leads_to_it(
    config: paths.HarnessPaths, folder: Path, asked: Asked
) -> None:
    first = note(folder, "first", "orchard")
    second = note(folder, "second", "grove", over=first)
    note(folder, "third", "meadow", over=second)
    assert standing(config, folder) == {"first": False, "second": False, "third": True}
    answer = asked("orchard")
    (hit,) = answer.hits
    assert hit.seen.rel == "third.md" and hit.via and hit.via.rel == "first.md"
    assert answer.past == 1 and names(asked("meadow").hits) == ["third"]
    assert names(asked("orchard", archived=True).hits) == ["first"]
    # Of whatever type the old one was.
    note(folder, "third", "meadow", over=second, kind="project")
    assert names(asked("orchard", type="project").hits) == ["third"]
    assert not asked("orchard", type="feedback").hits
    past = asked("orchard", type="project", archived=True)
    assert not past.hits and asked("orchard", type="project").past == 0
    # It has the word itself too, so nobody has to explain it by the old one.
    note(folder, "third", "meadow, once an orchard", over=second)
    assert asked("orchard").hits[0].via is None


def test_a_long_chain_has_one_end_in_whatever_order_its_notes_are_listed(
    config: paths.HarnessPaths, folder: Path, asked: Asked
) -> None:
    last = note(folder, "link-0", "orchard")
    for number in range(1, 9):
        last = note(folder, f"link-{number}", "grove", over=last)
    assert [name for name, holds in standing(config, folder).items() if holds] == [
        "link-8"
    ]
    assert names(asked("orchard").hits) == ["link-8"]


def test_two_notes_that_replace_the_same_one_both_stand(
    config: paths.HarnessPaths, folder: Path, asked: Asked
) -> None:
    old = note(folder, "old", "orchard")
    left = note(folder, "left", "grove", over=old)
    right = note(folder, "right", "meadow", over=old)
    assert sorted(names(asked("orchard").hits)) == ["left", "right"]
    # Taking one of them back does not bring the old one back. Taking both does.
    for path, holds in ((left, False), (right, True)):
        sha = folders.sha256(path.read_bytes())
        assert retire.put(store(folder), path.name, sha)
        assert standing(config, folder)["old"] is holds
    assert names(asked("orchard").hits) == ["old"]


def test_a_note_says_it_itself_and_age_never_does(
    config: paths.HarnessPaths, folder: Path
) -> None:
    note(folder, "plan", "text", description="OBSOLETE since the move")
    note(folder, "superseded", "text", description="Superseded builds are deleted")
    note(folder, "years-old", "text", kind="project", days=900)
    assert standing(config, folder) == {
        "plan": False,
        "superseded": True,
        "years-old": True,
    }
    # A line that is not shown says nothing, whoever wrote it.
    note(folder, "plan", "text", description="OBSOLETE, the pwd: violetleaf7 is gone")
    assert standing(config, folder)["plan"] is True


def test_a_claim_that_fits_nothing_is_said_on_both_sides(
    config: paths.HarnessPaths, folder: Path
) -> None:
    old = note(folder, "old", "orchard")
    note(folder, "new", "grove", over=old)
    old.write_text(old.read_text() + "One more line.\n")

    def seen() -> dict[str, ask.Seen]:
        return {s.note.name: s for s in ask.look(config, store(folder)).notes}

    known = seen()
    assert known["old"].current and known["new"].current
    assert known["new"].unmet == "old.md" and known["new"].replaces is None
    assert known["old"].outdated_by == [known["new"]]
    old.rename(folder / "renamed.md")
    known = seen()
    assert known["new"].unmet == "old.md" and not known["old"].outdated_by
    # Whoever takes the new one back has said enough about it.
    sha = folders.sha256((folder / "new.md").read_bytes())
    retire.put(store(folder), "new.md", sha)
    assert seen()["new"].unmet == ""
    # Written by hand, without a digest, it names nothing for certain.
    (folder / "hand.md").write_text("---\nsupersedes: renamed.md\n---\nText\n")
    assert seen()["hand"].unmet == "renamed.md" and seen()["old"].current


def test_an_old_status_note_comes_last_marked_and_never_goes(
    folder: Path, asked: Asked
) -> None:
    for number in range(7):
        note(folder, f"rule-{number}", "orchard", days=number)
    for number in range(4):
        text = "orchard " * (9 - number)
        note(folder, f"state-{number}", text, kind="project", days=61 + number)
    note(folder, "state-now", "orchard", kind="project", days=60)
    answer = asked("orchard")
    assert len(answer.hits) == 5 and not any(hit.seen.behind for hit in answer.hits)
    assert names(answer.old) == ["state-0", "state-1"]
    assert [hit.seen.behind for hit in answer.old] == [61, 62]
    assert (answer.matching, answer.matching_old, answer.past) == (8, 4, 0)
    # Places that no current note needs are theirs too.
    assert len(asked("orchard", limit=50).old) == 4
    assert names(asked("orchard", type="project", limit=2).hits) == ["state-now"]
    # An idle project keeps its latest state: age is counted from its own newest note.
    for path in folder.glob("[!s]*.md"):
        path.unlink()
    (folder / "state-now.md").unlink()
    assert not any(hit.seen.behind for hit in asked("orchard").hits)


def test_a_replaced_note_leads_to_an_old_one_in_the_old_places(
    folder: Path, asked: Asked
) -> None:
    old = note(folder, "before", "orchard", kind="project", days=200)
    note(folder, "after", "grove", kind="project", days=100, over=old)
    note(folder, "today", "meadow")
    answer = asked("orchard")
    assert not answer.hits and names(answer.old) == ["after"]


# --- the question -----------------------------------------------------------------------------------------------------------


def test_the_name_weighs_more_than_the_text_and_all_folders_are_ranked_together(
    config: paths.HarnessPaths, folder: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    note(folder, "release-steps", "Check alembic first.", kind="project")
    note(folder, "unrelated", "Nothing to see.")
    note(other, "alembic-heads", "Two heads break the gate.")
    looked = [ask.look(config, store(where)) for where in (folder, other)]

    def found(**question: Any) -> list[str]:
        return names(ask.ask(looked, ask.Question(**question)).hits)

    assert found(words=("alembic",)) == ["alembic-heads", "release-steps"]
    assert found(words=("alembic",), limit=1) == ["alembic-heads"]
    assert found(words=("alembic",), type="project") == ["release-steps"]
    assert found(topic=("alembic",)) == ["alembic-heads"]
    assert len(found(words=("steps",), topic=("heads",))) == 2
    assert found(words=("wombat",)) == []
    # Without a word the newest come first.
    note(folder, "newest", "", days=-1)
    looked[0] = ask.look(config, store(folder))
    assert found(type="feedback")[0] == "newest" and len(found(type="feedback")) == 3


def test_what_a_question_may_hold(folder: Path, asked: Asked) -> None:
    note(folder, "odd", 'He said "NEAR(x)" * AND café — naïve OR not')
    for text in ('"NEAR(x)" *', "AND", "cafe", "NAÏVE", "name:x -x ^x {x}"):
        assert names(asked(*notes.tokens(text)).hits) == ["odd"], text
    words = [f"w{number}" for number in range(ask.MOST_WORDS - 1)]
    assert names(asked(*words, "cafe").hits) == ["odd"]


def test_a_note_is_found_by_a_file_it_names(folder: Path, asked: Asked) -> None:
    note(folder, "exact", "Fixed in `packages/core/cache.py`.", days=3)
    note(folder, "bare", "The file `cache.py` moved.", days=2)
    note(folder, "same-name", "Also other/place/cache.py for the old one.", days=1)
    note(folder, "other", "Touches packages/core/gate.py only, no cache.pyc")
    order = ["exact", "bare", "same-name"]
    assert names(asked(path="./packages/core/cache.py").hits) == order
    assert names(asked("moved", path="packages/core/cache.py").hits) == ["bare"]
    assert not asked(path="docs/cache.md").hits


def test_a_question_costs_the_same_statements_and_two_listings_whatever_the_size(
    config: paths.HarnessPaths,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every note is opened once, because the notes are the only store. Nothing else grows with them."""
    counts: dict[str, int] = {}

    def counted(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **more: Any) -> Any:
            counts[name] = counts.get(name, 0) + 1
            return real(*args, **more)

        return call

    class Connection(sqlite3.Connection):
        def execute(self, *args: Any) -> sqlite3.Cursor:
            counts["statements"] = counts.get("statements", 0) + 1
            return super().execute(*args)

        def executemany(self, *args: Any) -> sqlite3.Cursor:
            counts["statements"] = counts.get("statements", 0) + 1
            return super().executemany(*args)

    real = sqlite3.connect

    def connect(name: str) -> sqlite3.Connection:
        assert name == ":memory:"
        return real(name, factory=Connection)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(folders, "listing", counted("listings", folders.listing))
    monkeypatch.setattr(folders, "read", counted("read", folders.read))
    seen: list[dict[str, int]] = []
    for size in (1, 1000):
        for number in range(size):
            (folder / f"n{number}.md").write_text(f"# Note {number}\n\norchard\n")
        counts.clear()
        before = sorted(p.name for p in folder.iterdir())
        ask.ask([ask.look(config, store(folder))], ask.Question(("orchard",)))
        assert counts.pop("read") == size
        seen.append(dict(counts))
        assert sorted(p.name for p in folder.iterdir()) == before
    assert seen == [{"statements": 3, "listings": 2}] * 2
    assert not config.state.exists()  # and nothing is left on disk


def test_an_sqlite_without_the_search_is_named(
    folder: Path, asked: Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(folder, "any", "orchard")

    class Without(sqlite3.Connection):
        def execute(self, *_: Any) -> sqlite3.Cursor:
            raise sqlite3.OperationalError("no such module: fts5")

    real = sqlite3.connect

    def connect(name: str) -> sqlite3.Connection:
        return real(name, factory=Without)

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(HarnessError) as caught:
        asked("orchard")
    assert caught.value.code == "memory_search_unsupported"
