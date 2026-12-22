"""The line for testing, the line for release and the writer's untouched checkout."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, work

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LINE = "refs/remotes/origin/main"


def git(repo: Path, *args: str, data: str = "") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=data,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout.strip()


def repository(root: Path) -> Path:
    root.mkdir()
    git(root, "init", "-qb", "main")
    git(root, "config", "user.name", "Writer")
    git(root, "config", "user.email", "writer@example.test")
    git(root, "commit", "-qm", "base", "--allow-empty")
    git(root, "remote", "add", "origin", str(root))
    git(root, "update-ref", LINE, "HEAD")
    return root


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return repository(tmp_path / "repo")


def topic(repo: Path, name: str, path: str, value: str, base: str = "main") -> str:
    git(repo, "switch", "-qC", name, base)
    (repo / path).write_text(value)
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", value.strip())
    git(repo, "switch", "-q", "main")
    return git(repo, "rev-parse", name)


def ask(
    repo: Path, cap: pytest.CaptureFixture[str], *args: str, ok: bool = True
) -> dict[str, Any]:
    code = harness_cli.main(["candidate", *args, "--workspace", str(repo), "--json"])
    out = cap.readouterr()
    assert code == (0 if ok else 3), out
    return json.loads(out.out)


def test_preview_is_disposable_and_accept_is_idempotent(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "first", "a", "one")
    second = topic(repo, "second", "b", "two")
    first = ask(repo, capsys, "accept", "a", "--owner", "writer-a", "--source", "first")
    before = git(repo, "count-objects", "-v"), git(repo, "show-ref")
    (repo / "untracked").write_text("leave me")
    peek = ask(repo, capsys, "preview", "b", "--source", "second")
    assert peek["state"] == "preview"
    assert before == (git(repo, "count-objects", "-v"), git(repo, "show-ref"))
    assert ask(repo, capsys, "status") == first
    args = ["accept", "b", "--owner", "writer-b", "--source", "second"]
    result = ask(repo, capsys, *args)
    assert result == ask(repo, capsys, *args) == ask(repo, capsys, "status")
    assert result["state"] == "prepared"
    assert result["testing"] == result["release"]
    tip = result["testing"]["repo"]
    assert git(repo, "show", f"{tip}:b") == "two"
    assert git(repo, "rev-parse", tip + "^") == first["testing"]["repo"]
    assert git(repo, "rev-parse", "second") == second
    assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", LINE)
    assert git(repo, "status", "--porcelain") == "?? untracked"
    assert work.db_path(paths.resolve(), repo).is_file()


def accept(
    repo: Path, cap: pytest.CaptureFixture[str], unit: str, *options: str
) -> dict[str, Any]:
    return ask(
        repo,
        cap,
        "accept",
        unit,
        "--owner",
        f"writer-{unit}",
        "--source",
        unit,
        *options,
    )


def test_later_source_never_restores_a_held_parent(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "one", "a", "initial")
    accept(repo, capsys, "one")
    topic(repo, "two", "b", "second", "one")
    both = accept(repo, capsys, "two")
    reason = "review H: DO NOT INSTALL, L-1 to L-16"
    held = ask(repo, capsys, "hold", "one", "--reason", reason)
    assert held["testing"] == both["testing"]
    assert git(repo, "ls-tree", "--name-only", held["release"]["repo"]) == "b"
    assert ask(repo, capsys, "status")["members"][0]["hold"] == reason
    assert ask(repo, capsys, "include", "one")["release"] == both["testing"]
    without = ask(repo, capsys, "withdraw", "one")
    assert git(repo, "ls-tree", "--name-only", without["testing"]["repo"]) == "b"
    assert without["testing"] == without["release"]
    empty = ask(repo, capsys, "withdraw", "two")
    assert empty["members"] == []
    assert git(repo, "for-each-ref", "refs/harness/candidates") == ""


def test_fixes_require_an_explicit_replacement_and_preserve_the_hold(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = topic(repo, "one", "a", "old")
    accept(repo, capsys, "one")
    held = ask(repo, capsys, "hold", "one", "--reason", "review")
    new = topic(repo, "fix", "a", "fixed", old)
    args = ["accept", "one", "--source", "fix", "--owner", "writer-one"]
    detail = ask(repo, capsys, *args, ok=False)
    assert (
        "--again" in detail["message"]
        and old in detail["message"]
        and new in detail["message"]
    )
    assert ask(repo, capsys, "status") == held
    updated = ask(repo, capsys, *args, "--again")
    assert updated["testing"]["repo"] == new
    assert updated["release"] == held["release"]
    assert len(updated["members"]) == 1


def test_conflict_names_both_units_and_preserves_the_line(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "left", "same file", "one")
    topic(repo, "right", "same file", "two")
    before = accept(repo, capsys, "left")
    refs = git(repo, "show-ref")
    result = ask(
        repo,
        capsys,
        "accept",
        "right",
        "--owner",
        "lead",
        "--source",
        "right",
        ok=False,
    )
    assert result["code"] == "candidate_conflict"
    assert result["paths"] == ["same file"]
    assert result["units"] == ["left", "right"]
    assert ask(repo, capsys, "status") == before
    assert git(repo, "show-ref") == refs


def test_siblings_commit_together_or_neither_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    group = tmp_path / "workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    a = topic(api, "patch", "a", "api")
    w = topic(web, "patch", "w", "web")
    args = [
        "accept",
        "change",
        "--owner",
        "lead",
        "--source",
        "api=patch",
        "--source",
        "web=patch",
    ]
    result = ask(group, capsys, *args)
    assert result["testing"] == result["release"] == {"api": a, "web": w}
    topic(api, "more", "a2", "valid")
    topic(web, "more", "w", "conflict")
    failure = ask(
        group,
        capsys,
        "accept",
        "extra",
        "--owner",
        "lead",
        "--source",
        "api=more",
        "--source",
        "web=more",
        ok=False,
    )
    assert failure["repo"] == "web"
    assert ask(group, capsys, "status") == result


def test_ten_units_on_one_file_rebuild_after_main_moves(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def settings(change: dict[int, int]) -> str:
        return "".join(
            f"[part{i}]\nvalue = {change.get(i, 0)}\n\n# spacing\n\n" for i in range(11)
        )

    def publish(text: str) -> None:
        tip = topic(repo, "published", "settings.toml", text)
        git(repo, "merge", "--ff-only", "published")
        git(repo, "update-ref", LINE, tip)

    publish(settings({}))
    for i in range(10):
        unit = f"unit{i}"
        first = topic(repo, unit, "settings.toml", settings({i: 1}))
        topic(repo, unit, "settings.toml", settings({i: 2}), first)
        accept(repo, capsys, unit)
    ask(repo, capsys, "hold", "unit5", "--reason", "H")
    ask(repo, capsys, "withdraw", "unit2")
    publish(settings({10: 3}))
    assert ask(repo, capsys, "status", ok=False)["code"] == "candidate_base_moved"
    updated = ask(repo, capsys, "refresh")
    assert len(updated["members"]) == 9
    for line, excluded in (("testing", {2}), ("release", {2, 5})):
        tip = updated[line]["repo"]
        wanted = {i: 2 for i in range(10) if i not in excluded}
        assert (
            git(repo, "show", f"{tip}:settings.toml")
            == settings({**wanted, 10: 3}).strip()
        )
        assert int(git(repo, "rev-list", "--count", f"main..{tip}")) == 2 * len(wanted)
    assert git(repo, "status", "--porcelain") == ""


def test_growing_a_member_does_not_restore_a_withdrawn_parent(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "parent", "held", "withdrawn")
    accept(repo, capsys, "parent")
    child = topic(repo, "child", "keep", "original", "parent")
    accept(repo, capsys, "child")
    ask(repo, capsys, "withdraw", "parent")
    topic(repo, "child", "keep", "fixed", child)
    result = accept(repo, capsys, "child", "--again")
    assert git(repo, "ls-tree", "--name-only", result["release"]["repo"]) == "keep"


def test_publication_retires_only_included_members(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "held", "h", "hold")
    accept(repo, capsys, "held")
    ask(repo, capsys, "hold", "held", "--reason", "review")
    topic(repo, "ready", "r", "ready")
    result = accept(repo, capsys, "ready")
    published = result["release"]["repo"]
    git(repo, "merge", "--ff-only", published)
    git(repo, "update-ref", LINE, published)
    new = ask(repo, capsys, "refresh")
    assert [m["unit"] for m in new["members"]] == ["held"]
    assert new["release"]["repo"] == published
    assert git(repo, "ls-tree", "--name-only", new["testing"]["repo"]) == "h\nr"
    assert (
        git(repo, "rev-parse", "held") == result["members"][0]["sources"]["repo"]["tip"]
    )


def test_recover_before_and_after_the_pointer_swap(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.candidate_store import Candidate, Store

    topic(repo, "one", "a", "initial")
    before = accept(repo, capsys, "one")
    topic(repo, "two", "b", "second")
    save = Store.save

    def stop_after_write(
        store: Store,
        expected: str,
        current: Candidate | None,
        discard: Candidate | None,
    ) -> str:
        value = save(store, expected, current, discard)
        if current and len(current.members) == stop:
            raise OSError("interrupted")
        return value

    for stop in (1, 2):
        with monkeypatch.context() as patch:
            patch.setattr(Store, "save", stop_after_write)
            ask(
                repo,
                capsys,
                "accept",
                "two",
                "--owner",
                "lead",
                "--source",
                "two",
                ok=False,
            )
        assert ask(repo, capsys, "status", ok=False)["code"] == "candidate_interrupted"
        recovered = ask(repo, capsys, "refresh")
        assert len(recovered["members"]) == stop
        if stop == 1:
            assert recovered == before
        refs = git(
            repo, "for-each-ref", "--format=%(refname)", "refs/harness/candidates"
        )
        assert {ref.split("/")[-2] for ref in refs.splitlines()} == {
            recovered["generation"]
        }


def test_lock_stale_generation_and_corrupt_record_fail_closed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import candidate_store, radar

    cfg = paths.resolve()
    topic(repo, "one", "a", "initial")
    store = candidate_store.Store(cfg, repo, {"repo": repo})
    actor = radar.current_actor()
    with store.writing(actor):
        busy = ask(
            repo,
            capsys,
            "accept",
            "one",
            "--owner",
            "writer",
            "--source",
            "one",
            ok=False,
        )
        assert busy["code"] == "candidate_busy" and "lead" in busy["message"]
    result = accept(repo, capsys, "one")
    stale = ask(repo, capsys, "withdraw", "one", "--expect", "stale", ok=False)
    assert stale["code"] == "candidate_changed"
    assert ask(repo, capsys, "status") == result
    assert "candidate" not in work.configure(cfg, repo)
    with work.open_db(cfg, repo, write=True) as db:
        db.execute("UPDATE candidate SET value='{}'")
    assert ask(repo, capsys, "refresh", ok=False)["code"] == "candidate_corrupt"


def test_migration_rewrite_is_explicit_and_never_touches_source(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rev = "alembic/versions"
    (repo / rev).mkdir(parents=True)
    (repo / rev / "first.py").write_text('revision = "001"\ndown_revision = None\n')
    git(repo, "add", "--", rev)
    git(repo, "commit", "-qm", "001")
    git(repo, "update-ref", LINE, "HEAD")
    topic(repo, "m2", f"{rev}/m2.py", 'revision = "002"\ndown_revision = "001"\n')
    original = topic(
        repo, "m3", f"{rev}/m3.py", 'revision = "003"\ndown_revision = "001"\n'
    )
    accept(repo, capsys, "m2")
    result = ask(
        repo, capsys, "accept", "m3", "--owner", "writer", "--source", "m3", ok=False
    )
    assert result["code"] == "candidate_rechain_required"
    ready = accept(repo, capsys, "m3", "--rechain-migrations")
    assert '"002"' in git(repo, "show", ready["testing"]["repo"] + f":{rev}/m3.py")
    assert '"001"' in git(repo, "show", original + f":{rev}/m3.py")
    assert git(repo, "status", "--porcelain") == ""


def test_remote_must_agree_with_the_cached_line(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "one", "a", "one")
    git(repo, "merge", "--ff-only", "one")
    assert ask(repo, capsys, "status", ok=False)["code"] == "candidate_fetch_required"
    assert not work.db_path(paths.resolve(), repo).exists()


def test_intermediate_conflict_names_the_earlier_commit(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "left", "common", "left")
    before = accept(repo, capsys, "left")
    bad = topic(repo, "right", "common", "right")
    git(repo, "switch", "right")
    git(repo, "rm", "common")
    git(repo, "commit", "-qm", "undo")
    git(repo, "switch", "main")
    detail = ask(repo, capsys, "preview", "right", "--source", "right", ok=False)
    assert detail["units"] == ["left", "right"]
    assert detail["paths"] == ["common"] and detail["commit"] == bad
    assert ask(repo, capsys, "status") == before


def test_a_moved_source_or_prior_generation_cannot_win(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import land

    first = topic(repo, "one", "a", "one")
    accept(repo, capsys, "one")
    topic(repo, "two", "b", "two")
    before = ask(repo, capsys, "status")
    original = land.prepare

    def change(folder: Path, incoming: land.Incoming) -> tuple[str, str]:
        result = original(folder, incoming)
        git(repo, "update-ref", "refs/heads/two", first)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(land, "prepare", change)
        err = ask(
            repo,
            capsys,
            "accept",
            "two",
            "--owner",
            "lead",
            "--source",
            "two",
            ok=False,
        )
    assert err["code"] == "candidate_inputs_changed"
    assert ask(repo, capsys, "status") == before


def test_writer_can_repair_a_refresh_conflict_without_editing_the_record(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "one", "file", "mine")
    first = accept(repo, capsys, "one")
    moved = topic(repo, "other", "file", "theirs")
    git(repo, "merge", "--ff-only", moved)
    git(repo, "update-ref", LINE, moved)
    trouble = ask(repo, capsys, "refresh", ok=False)
    assert trouble["code"] == "candidate_conflict"
    corrected = topic(repo, "one", "file", "both")
    ready = accept(repo, capsys, "one", "--again", "--expect", first["generation"])
    assert ready["base"]["repo"] == moved
    assert ready["release"]["repo"] == corrected


def test_linked_writer_status_uses_the_canonical_record_and_names_the_hold(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    topic(repo, "one", "changed", "feature")
    accept(repo, capsys, "one")
    held = ask(repo, capsys, "hold", "one", "--reason", "review H")
    parent = repo.parent / "tasks"
    parent.mkdir()
    writer = parent / "writer"
    # Two linked branches in the host's worktree directory are not siblings in a workspace.
    git(repo, "worktree", "add", "-q", str(writer), "one")
    git(repo, "worktree", "add", "-qb", "peer", str(parent / "peer"))
    monkeypatch.chdir(writer)
    assert harness_cli.main(["candidate", "status"]) == 0
    shown = capsys.readouterr().out
    assert "prepared, unchecked" in shown and "review H" in shown
    assert f"Build on {held['testing']['repo']}" in shown
    assert f"Release  {held['release']['repo']}" in shown


def test_store_reads_one_and_a_thousand_members_in_the_same_two_queries(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from dataclasses import replace

    from harness_core.candidate_store import Store

    topic(repo, "one", "a", "initial")
    accept(repo, capsys, "one")
    cfg = paths.resolve()
    store = Store(cfg, repo, {"repo": repo})
    raw, current, _ = store.read()
    assert current
    connect = sqlite3.connect
    queries: list[str] = []

    def traced(*args: Any, **kw: Any) -> sqlite3.Connection:
        db = connect(*args, **kw)
        db.set_trace_callback(lambda sql: queries.append(sql.split(" ", 1)[0]))
        return db

    def count(size: int) -> int:
        queries.clear()
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", traced)
            _, row, _ = store.read()
        assert row and len(row.members) == size
        return queries.count("SELECT")

    assert count(1) == 2
    many = [replace(current.members[0], unit=f"member{i}") for i in range(1000)]
    store.save(raw, replace(current, members=many), None)
    assert count(1000) == 2
    with work.open_db(cfg, repo, write=True) as db:
        db.execute("""UPDATE candidate SET value='{"version":2}'""")
    assert ask(repo, capsys, "status", ok=False)["code"] == "candidate_version_unknown"
