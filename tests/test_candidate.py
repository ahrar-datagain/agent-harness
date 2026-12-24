"""The line for testing, the line for release and the writer's untouched checkout."""

import json
import shlex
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
def repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, candidate_enabled: None
) -> Path:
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
    record: dict[str, Any] = json.loads(out.out)
    # Compare durable membership. Attempts change independently.
    for field in ("checks", "release_state", "testing_state"):
        record.pop(field, None)
    return record


def test_this_release_refuses_writes_and_ignores_existing_candidate_pairs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import landings, radar

    root = repository(tmp_path / "repo")
    source = topic(root, "one", "a", "initial")
    before = git(root, "show-ref")
    accept_args = ["accept", "a", "--owner", "lead", "--source", "one"]
    for args in (
        accept_args,
        [*accept_args, "--again"],
        ["withdraw", "a"],
        ["hold", "a", "--reason", "review"],
        ["include", "a"],
        ["refresh"],
        ["run", "release", "--on", "here"],
    ):
        assert ask(root, capsys, *args, ok=False)["code"] == "candidate_not_ready"
    assert harness_cli.main(["candidate", "refresh", "--workspace", str(root)]) == 3
    assert (
        capsys.readouterr().out.strip()
        == "Candidate changes are not ready in this version, so nothing was changed."
    )
    assert git(root, "show-ref") == before
    cfg = paths.resolve()
    assert not work.db_path(cfg, root).exists()
    with radar.open_db(cfg, root, write=True) as db:
        landings.publish(
            db, "repo", [landings.Published(source, git(root, "rev-parse", "HEAD"))]
        )
        record = landings.read(db, ["repo"])["repo"]
        assert not record.made and not record.became(source)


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
    repo: Path,
    cap: pytest.CaptureFixture[str],
    unit: str,
    *options: str,
    ok: bool = True,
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
        ok=ok,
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
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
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
    assert "nor another unit" not in detail["message"]
    command = detail["message"].split("To replace it run ")[1].removesuffix(".")
    _paste_candidate(repo, monkeypatch, capsys, shlex.split(command))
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


@pytest.mark.usefixtures("candidate_enabled")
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
    web_only = [*args[:4], "--source", "web=patch"]
    # Omitting API deliberately keeps its accepted source, even on a retry.
    assert ask(group, capsys, *web_only, "--again") == {**result, "kept": ["api"]}
    assert ask(group, capsys, *web_only) == result
    assert (
        harness_cli.main(["candidate", *web_only, "--again", "--workspace", str(group)])
        == 0
    )
    assert "kept from before: api" in capsys.readouterr().out
    # Removing a repository requires withdrawing the whole unit first.
    ask(group, capsys, "withdraw", "change")
    assert ask(group, capsys, *web_only)["release"] == {"web": w}
    fresh = ask(
        group, capsys, "accept", "renamed", "--owner", "lead", "--source", "api=patch"
    )
    assert fresh["release"] == {"api": a, "web": w}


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
    refs_step = Store.refs

    def stop_at_switch(store: Store, current: Candidate, action: str) -> None:
        if stop == 2 and action == "prune":
            raise OSError("interrupted after switch")
        refs_step(store, current, action)
        if stop == 1 and action == "create":
            raise OSError("interrupted before switch")

    for stop in (1, 2):
        with monkeypatch.context() as patch:
            patch.setattr(Store, "refs", stop_at_switch)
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
        visible = ask(repo, capsys, "status")
        assert len(visible["members"]) == stop
        recovered = ask(repo, capsys, "refresh")
        assert recovered == visible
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
    from harness_core import candidate_store

    cfg = paths.resolve()
    topic(repo, "one", "a", "initial")
    store = candidate_store.Store(cfg, repo, {"repo": repo})
    with store.writing():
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
    assert ask(repo, capsys, "status")["members"] == []
    assert accept(repo, capsys, "one", ok=False)["code"] == "candidate_fetch_required"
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
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    topic(repo, "one", "file", "mine")
    accept(repo, capsys, "one")
    moved = topic(repo, "other", "file", "theirs")
    git(repo, "merge", "--ff-only", moved)
    git(repo, "update-ref", LINE, moved)
    moved_message = ask(repo, capsys, "status", ok=False)["message"]
    command = moved_message.split("Run ")[1].removesuffix(".")
    _paste_candidate(repo, monkeypatch, capsys, shlex.split(command))
    trouble = ask(repo, capsys, "status")
    assert trouble["members"][0]["blocked"]
    assert "base " in trouble["members"][0]["hold"]
    assert trouble["release"] == trouble["testing"] == trouble["base"]
    corrected = topic(repo, "one", "file", "both")
    ready = accept(repo, capsys, "one", "--again", "--expect", trouble["generation"])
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
    assert "not confirmed" in shown and "review H" in shown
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
    raw, current = store.read()
    assert current
    assert json.loads(raw)["version"] == 4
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
            _, row = store.read()
        assert row and len(row.members) == size
        return queries.count("SELECT")

    assert count(1) == 2
    many = [replace(current.members[0], unit=f"member{i}") for i in range(1000)]
    store.swap(raw, replace(current, generation="f" * 32, members=many))
    assert count(1000) == 2
    for version in (1, 2, 3, 999):
        with work.open_db(cfg, repo, write=True) as db:
            db.execute(
                "UPDATE candidate SET value=?", (json.dumps({"version": version}),)
            )
        refused = ask(repo, capsys, "status", ok=False)
        assert refused["code"] == "candidate_version_unknown"
        assert "written by another version" in refused["message"]


@pytest.mark.parametrize("resubmit", [False, True])
def test_a_fix_brought_in_by_a_child_belongs_to_the_earlier_unit(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    resubmit: bool,
) -> None:
    first = topic(repo, "a", "first", "one")
    accept(repo, capsys, "a")
    fix = topic(repo, "a", "fix", "two", first)
    child = topic(repo, "b", "child", "three", fix)
    accept(repo, capsys, "b")
    assert (
        harness_cli.main(
            [
                "candidate",
                "accept",
                "a",
                "--source",
                "a",
                "--owner",
                "writer-a",
                "--again",
                "--workspace",
                str(repo),
            ]
        )
        == 0
    )
    assert f"{fix} comes with a now, b no longer supplies it" in capsys.readouterr().out
    held = ask(repo, capsys, "hold", "a", "--reason", "review H")
    assert held["release"] == held["base"]
    a, b = held["members"]
    assert b["needs"] == "a"
    assert a["sources"]["repo"]["commits"] == [first, fix]
    assert b["sources"]["repo"]["commits"] == [child]
    assert b["sources"]["repo"]["parent"] == fix
    assert b["sources"]["repo"]["start"] == first
    if resubmit:
        assert harness_cli.main(["candidate", "status", "--workspace", str(repo)]) == 0
        text = capsys.readouterr().out
        assert fix in text
        command = _advice(text, "harness candidate accept ")
        # A plain retry at the same tip never moves the start by itself.
        assert (
            accept(repo, capsys, "b", "--again")["members"][1]["sources"]["repo"][
                "start"
            ]
            == first
        )
        monkeypatch.chdir(repo)
        assert harness_cli.main(command[1:]) == 0
        changed = capsys.readouterr().out
        assert f"repo starts after {fix} now" in changed and "leaves with a" in changed
        again = ask(repo, capsys, "status")
        assert again["members"][1]["sources"]["repo"]["start"] == fix
        assert git(repo, "ls-tree", "--name-only", again["release"]["repo"]) == "child"
    included = ask(repo, capsys, "include", "a")
    assert included["release"] == included["testing"]
    amended = ask(
        repo, capsys, "accept", "a", "--owner", "writer-a", "--source", first, "--again"
    )
    assert (
        "fix"
        in git(repo, "ls-tree", "--name-only", amended["testing"]["repo"]).splitlines()
    ) != resubmit


def test_first_clash_can_be_published_or_an_earlier_member(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def content(*positions: int) -> str:
        return "".join(
            f"{i} {'edited' if i in positions else 'original'}\n" for i in range(50)
        )

    initial = topic(repo, "initial", "f", content())
    git(repo, "merge", "--ff-only", initial)
    git(repo, "update-ref", LINE, initial)
    topic(repo, "a", "f", content(5))
    topic(repo, "b", "f", content(40).replace("40 edited", "40 other"))
    accept(repo, capsys, "a")
    moved = topic(repo, "remote", "f", content(40))
    git(repo, "merge", "--ff-only", moved)
    git(repo, "update-ref", LINE, moved)
    ask(repo, capsys, "refresh")
    assert ask(repo, capsys, "preview", "b", "--source", "b", ok=False)["units"] == [
        f"base {moved[:12]}",
        "b",
    ]
    topic(repo, "c", "f", content(17), initial)
    accept(repo, capsys, "c")
    topic(repo, "d", "f", content(17).replace("17 edited", "17 other"), initial)
    assert ask(repo, capsys, "preview", "d", "--source", "d", ok=False)["units"] == [
        "c",
        "d",
    ]


def test_holding_also_holds_dependants_then_restores_only_those_without_a_hold(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = topic(repo, "a", "common", "a")
    accept(repo, capsys, "a")
    topic(repo, "b", "common", "b", a)
    accept(repo, capsys, "b")
    topic(repo, "independent", "other", "independent", a)
    accept(repo, capsys, "independent")
    before = ask(repo, capsys, "status")
    held = ask(repo, capsys, "hold", "a", "--reason", "review H")
    assert held["testing"] == before["testing"]
    assert held["members"][1]["hold"] == "needs a"
    assert git(repo, "ls-tree", "--name-only", held["release"]["repo"]) == "other"
    assert ask(repo, capsys, "include", "a")["release"] == before["testing"]
    ask(repo, capsys, "hold", "a", "--reason", "review H")
    ask(repo, capsys, "hold", "b", "--reason", "own review")
    assert ask(repo, capsys, "include", "a")["members"][1]["hold"] == "own review"


def test_withdraw_preserves_and_retries_blocked_members(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = topic(repo, "a", "common", "a")
    accept(repo, capsys, "a")
    b = topic(repo, "b", "common", "b", a)
    accept(repo, capsys, "b")
    topic(repo, "c", "common", "c", b)
    accept(repo, capsys, "c")
    removed = ask(repo, capsys, "withdraw", "a")
    assert [m["unit"] for m in removed["members"]] == ["b", "c"]
    assert removed["members"][0]["hold"] == "needs a, which was withdrawn"
    assert removed["members"][1]["hold"]
    assert removed["release"] == removed["testing"] == removed["base"]
    git(repo, "merge", "--ff-only", a)
    git(repo, "update-ref", LINE, a)
    restored = ask(repo, capsys, "refresh")
    assert not any(m["hold"] for m in restored["members"])
    assert git(repo, "show", restored["release"]["repo"] + ":common") == "c"


def test_a_merge_is_refused_even_on_a_fast_forward(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "one", "a", "a")
    topic(repo, "two", "b", "b")
    git(repo, "switch", "two")
    git(repo, "merge", "--no-ff", "-m", "merge", "one")
    git(repo, "switch", "main")
    detail = ask(
        repo,
        capsys,
        "accept",
        "merged",
        "--owner",
        "writer",
        "--source",
        "two",
        ok=False,
    )
    assert (
        "git rebase" in detail["message"]
        and git(repo, "rev-parse", "HEAD") in detail["message"]
    )
    git(repo, "switch", "two")
    git(repo, *_advice(detail["message"], "git ")[1:])
    git(repo, "switch", "main")
    ready = ask(
        repo, capsys, "accept", "merged", "--owner", "writer", "--source", "two"
    )
    assert git(repo, "ls-tree", "--name-only", ready["release"]["repo"]) == "a\nb"


def test_a_dead_candidate_writer_releases_the_lock(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    topic(repo, "a", "a", "a")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os,sys
from pathlib import Path
from harness_core import paths
from harness_core.candidate_store import Store
root=Path(sys.argv[1])
with Store(paths.resolve(),root,{"repo":root}).writing():
    os._exit(17)
""",
            str(repo),
        ],
        timeout=15,
        check=False,
    )
    assert proc.returncode == 17
    assert accept(repo, capsys, "a")["members"][0]["unit"] == "a"


def test_only_involved_siblings_are_consulted(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    group = repo.parent / "group"
    group.mkdir()
    api = repository(group / "api")
    topic(api, "one", "a", "a")
    notes = repository(group / "notes")
    git(notes, "remote", "remove", "origin")
    assert ask(group, capsys, "status")["base"] == {}
    current = ask(
        group, capsys, "accept", "one", "--source", "api=one", "--owner", "writer"
    )
    assert set(current["base"]) == {"api"}
    web = repository(group / "web")
    topic(web, "two", "b", "b")
    assert ask(group, capsys, "status") == current
    both = ask(
        group, capsys, "accept", "two", "--source", "web=two", "--owner", "writer"
    )
    assert set(both["release"]) == {"api", "web"}
    single = ask(group, capsys, "withdraw", "one")
    assert set(single["release"]) == {"web"}
    assert not git(api, "for-each-ref", "refs/harness/candidates")
    git(api, "remote", "remove", "origin")
    assert ask(group, capsys, "refresh") == single


def test_accept_lists_commits_and_names_who_brought_a_commit(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = topic(repo, "one", "a", "a")
    second = topic(repo, "two", "b", "b", first)
    assert (
        harness_cli.main(
            [
                "candidate",
                "accept",
                "child",
                "--owner",
                "writer",
                "--source",
                "two",
                "--workspace",
                str(repo),
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert first in text and second in text
    detail = ask(
        repo, capsys, "accept", "parent", "--owner", "lead", "--source", "one", ok=False
    )
    assert "child" in detail["message"]


def test_a_patch_published_under_another_id_is_explicitly_empty(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = topic(repo, "one", "a", "a")
    accept(repo, capsys, "one")
    (repo / "a").write_text("a")
    git(repo, "add", "--", "a")
    git(repo, "commit", "-qm", "same content with a different message")
    assert git(repo, "rev-parse", "HEAD") != source
    git(repo, "update-ref", LINE, "HEAD")
    result = ask(repo, capsys, "refresh")
    assert result["members"][0]["adds_nothing"]
    assert harness_cli.main(["candidate", "status", "--workspace", str(repo)]) == 0
    text = capsys.readouterr().out
    command = text.split("adds nothing · withdraw with ")[1].splitlines()[0]
    _paste_candidate(repo, monkeypatch, capsys, shlex.split(command))
    fix = topic(repo, "one", "a", "corrected")
    assert accept(repo, capsys, "one")["release"]["repo"] == fix


def test_unknown_units_and_changed_generations_explain_the_remedy(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for args in (
        ["withdraw", "absent"],
        ["hold", "x", "--reason", "pending", "--expect", "stale"],
    ):
        refused = ask(repo, capsys, *args, ok=False)
        command = refused["message"].split("Run ")[1].split(" before retrying.")[0]
        assert command == "harness candidate status"
        _paste_candidate(repo, monkeypatch, capsys, shlex.split(command))
    topic(repo, "x", "x", "ready")
    assert accept(repo, capsys, "x")["members"][0]["unit"] == "x"


def test_a_source_already_taken_is_named(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = topic(repo, "one", "a", "a")
    topic(repo, "two", "b", "b", first)
    accept(repo, capsys, "two")
    detail = ask(
        repo, capsys, "accept", "parent", "--owner", "lead", "--source", "one", ok=False
    )
    assert "two" in detail["message"]


def test_a_second_hold_cannot_take_credit_for_the_first_dependency(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = topic(repo, "a", "common", "a")
    accept(repo, capsys, "a")
    topic(repo, "d", "other", "d")
    accept(repo, capsys, "d")
    topic(repo, "b", "common", "b", a)
    accept(repo, capsys, "b")
    ask(repo, capsys, "hold", "a", "--reason", "H")
    both = ask(repo, capsys, "hold", "d", "--reason", "D")
    assert both["members"][2]["hold"] == "needs a"
    restored = ask(repo, capsys, "include", "a")
    assert not restored["members"][2]["hold"]
    assert git(repo, "show", restored["release"]["repo"] + ":common") == "b"


def test_a_migration_that_needs_the_held_parent_stays_in_testing(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = repo / "alembic" / "versions"
    folder.mkdir(parents=True)
    (folder / "one.py").write_text("revision='001'\ndown_revision=None\n")
    git(repo, "add", "--", "alembic/versions/one.py")
    git(repo, "commit", "-qm", "root")
    git(repo, "update-ref", LINE, "HEAD")
    a = topic(
        repo, "a", "alembic/versions/a.py", "revision='002'\ndown_revision='001'\n"
    )
    accept(repo, capsys, "a")
    topic(
        repo, "b", "alembic/versions/b.py", "revision='003'\ndown_revision='002'\n", a
    )
    current = accept(repo, capsys, "b")
    held = ask(repo, capsys, "hold", "a", "--reason", "review")
    assert held["testing"] == current["testing"] and held["release"] == held["base"]
    assert held["members"][1]["hold"] == "needs a"


def test_refresh_records_the_published_pairs_once_even_after_a_later_edit(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import landings, radar
    from harness_core.candidate_store import Store

    def evidence() -> landings.Records:
        with radar.open_db(paths.resolve(), repo) as db:
            if db is None:
                return landings.Records()
            return landings.read(db, ["repo"])["repo"]

    root = git(repo, "rev-parse", "main")
    first = topic(repo, "first", "a", "a")
    accept(repo, capsys, "first")
    held = topic(repo, "held", "h", "h")
    accept(repo, capsys, "held")
    ask(repo, capsys, "hold", "held", "--reason", "review")
    second = topic(repo, "second", "b", "b")
    result = accept(repo, capsys, "second")
    tip = result["release"]["repo"]
    assert tip not in (second, result["testing"]["repo"])
    assert not evidence().published
    git(repo, "merge", "--ff-only", tip)
    (repo / "b").write_text("changed after publication")
    git(repo, "commit", "-qam", "later")
    git(repo, "update-ref", LINE, "main")
    batches: list[int] = []
    publish = landings.publish

    def counted(db: Any, key: str, entries: list[landings.Published]) -> None:
        batches.append(len(entries))
        publish(db, key, entries)

    monkeypatch.setattr(landings, "publish", counted)

    def stop(*args: object) -> None:
        raise OSError("after evidence, before switching the work row")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_save", stop)
        ask(repo, capsys, "refresh", ok=False)
    assert evidence().became(second) == [tip]
    assert [m["unit"] for m in ask(repo, capsys, "refresh")["members"]] == ["held"]
    ask(repo, capsys, "refresh")
    records = evidence()
    assert batches == [2, 2]
    assert records.published == [
        landings.Published(second, tip, first, LINE),
        landings.Published(first, first, root, LINE),
    ]
    assert not records.landed and not records.became(held)
    assert git(repo, "rev-parse", "second") == second
    # A continuation of the old source must not restore the earlier version of b.
    topic(repo, "continued", "c", "new", second)
    ready = accept(repo, capsys, "continued")
    assert (
        git(repo, "show", ready["release"]["repo"] + ":b")
        == "changed after publication"
    )
    assert git(repo, "rev-list", "--count", "main.." + ready["release"]["repo"]) == "1"


@pytest.mark.parametrize("parent", ["amended", "child", "withdrawn"])
def test_a_new_source_starts_after_its_latest_accepted_ancestor(
    repo: Path, capsys: pytest.CaptureFixture[str], parent: str
) -> None:
    topic(repo, "a", "a", "a")
    git(repo, "switch", "a")
    (repo / "debug").write_text("only on the old branch")
    git(repo, "add", "--", "debug")
    git(repo, "commit", "--amend", "--no-edit")
    old = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "main")
    accept(repo, capsys, "a")
    anchor = old
    if parent != "amended":
        anchor = topic(repo, "b", "a" if parent == "withdrawn" else "b", "b", old)
        accept(repo, capsys, "b")
    if parent == "withdrawn":
        ask(repo, capsys, "withdraw", "a")
    else:
        topic(repo, "a", "a", "a")
        accept(repo, capsys, "a", "--again")
    last = topic(repo, "c", "c", "c", anchor)
    result = accept(repo, capsys, "c")
    if parent == "withdrawn":
        assert "resumed" not in result and result["members"][0]["recovery"]
    if parent == "child":
        result = ask(repo, capsys, "hold", "b", "--reason", "review")
    files = git(repo, "ls-tree", "--name-only", result["release"]["repo"]).splitlines()
    assert files == (["c"] if parent == "withdrawn" else ["a", "c"])
    source = result["members"][-1]["sources"]["repo"]
    assert source["parent"] == anchor and source["commits"] == [last]


@pytest.mark.parametrize("independent", [False, True])
def test_an_earlier_fix_cannot_take_a_later_unit(
    repo: Path, capsys: pytest.CaptureFixture[str], independent: bool
) -> None:
    first = topic(repo, "a", "a", "a")
    accept(repo, capsys, "a")
    topic(repo, "b", "b", "b", "main" if independent else first)
    before = accept(repo, capsys, "b")
    tip = before["testing"]["repo"]
    topic(repo, "a", "again", "fix", tip)
    result = ask(
        repo,
        capsys,
        "accept",
        "a",
        "--again",
        "--owner",
        "writer-a",
        "--source",
        "a",
        ok=False,
    )
    assert (
        "git rebase --onto" in result["message"] and "withdraw" not in result["message"]
    )
    assert ask(repo, capsys, "status") == before
    assert (
        git(repo, "show", ask(repo, capsys, "withdraw", "a")["release"]["repo"] + ":b")
        == "b"
    )


def test_an_undo_needs_the_held_change_even_if_it_replays_cleanly(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = topic(repo, "a", "debug", "debug")
    accept(repo, capsys, "a")
    git(repo, "switch", "-qc", "b", first)
    git(repo, "rm", "debug")
    git(repo, "commit", "-qm", "undo")
    git(repo, "switch", "main")
    accept(repo, capsys, "b")
    topic(repo, "d", "other", "d")
    accept(repo, capsys, "d")
    held = ask(repo, capsys, "hold", "a", "--reason", "review")
    git(repo, "merge", "--ff-only", held["release"]["repo"])
    git(repo, "update-ref", LINE, "main")
    fresh = ask(repo, capsys, "refresh")
    assert [m["unit"] for m in fresh["members"]] == ["a", "b"]
    assert fresh["members"][1]["hold"] == "needs a"
    restored = ask(repo, capsys, "include", "a")
    assert git(repo, "ls-tree", "--name-only", restored["release"]["repo"]) == "other"


def test_refresh_writes_pairs_first_and_parks_each_independent_clash(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import land, landings, radar

    published = topic(repo, "p", "p", "p")
    accept(repo, capsys, "p")
    for name in ("a", "b", "clean"):
        topic(repo, name, name, "source")
        accept(repo, capsys, name)
    git(repo, "merge", "--ff-only", published)
    for name in ("a", "b"):
        (repo / name).write_text("published")
    git(repo, "add", "--", "a", "b")
    git(repo, "commit", "-qm", "competing work")
    git(repo, "update-ref", LINE, "main")
    plan = land.plan

    def watch(*args: Any, **kwargs: Any) -> land.Incoming:
        with radar.open_db(paths.resolve(), repo) as db:
            assert db is not None
            assert landings.read(db, ["repo"])["repo"].became(published) == [published]
        return plan(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(land, "plan", watch)
        fresh = ask(repo, capsys, "refresh")
    assert [m["blocked"] for m in fresh["members"]] == [True, True, False]
    for m in fresh["members"][:2]:
        assert "base " in m["hold"] and repr(m["unit"]) in m["hold"]
    assert git(repo, "show", fresh["release"]["repo"] + ":clean") == "source"
    topic(repo, "a", "a", "corrected")
    updated = accept(repo, capsys, "a", "--again")
    assert [m["blocked"] for m in updated["members"]] == [False, True, False]
    assert "base " in ask(repo, capsys, "withdraw", "a")["members"][0]["hold"]


def test_a_failed_git_parent_check_is_not_a_dependency(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import land

    topic(repo, "a", "a", "a")
    accept(repo, capsys, "a")
    topic(repo, "b", "b", "b")
    before = accept(repo, capsys, "b")

    def no_answer(*args: object) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(land, "_contains", no_answer)
        result = ask(repo, capsys, "withdraw", "a", ok=False)
    assert result["code"] in ("invalid_base", "git_unreadable")
    assert ask(repo, capsys, "status") == before


@pytest.mark.parametrize("moved", [False, True], ids=["P3", "Y1"])
def test_accepting_a_withdrawn_parent_retries_its_dependants(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    moved: bool,
) -> None:
    first = topic(repo, "a", "file", "first")
    accept(repo, capsys, "a")
    topic(repo, "b", "file", "second", first)
    accept(repo, capsys, "b")
    assert ask(repo, capsys, "withdraw", "a")["members"][0]["needs"] == "a"
    if moved:
        published = topic(repo, "other", "unrelated", "new on main")
        git(repo, "merge", "--ff-only", published)
        git(repo, "update-ref", LINE, published)
        assert ask(repo, capsys, "refresh")["members"][0]["needs"] == "a"
    topic(repo, "a", "other", "fix", first)
    result = accept(repo, capsys, "a")
    assert [m["unit"] for m in result["members"]] == ["a", "b"]
    assert git(repo, "show", result["release"]["repo"] + ":file") == "second"


def test_a_continuation_does_not_replay_the_commit_already_in_another_branch(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "prefix", "other", "independent")
    accept(repo, capsys, "prefix")
    original = topic(repo, "a", "common", "initial")
    topic(repo, "b", "common", "updated by b", original)
    accept(repo, capsys, "b")
    added = topic(repo, "a", "own", "my addition", original)
    after = accept(repo, capsys, "a")
    assert after["members"][-1]["sources"]["repo"]["commits"] == [added]
    assert git(repo, "show", after["release"]["repo"] + ":common") == "updated by b"


@pytest.mark.parametrize("with_fix", [False, True], ids=["W1", "W2"])
def test_a_withdrawn_branch_comes_back_whole_under_another_name(
    repo: Path, capsys: pytest.CaptureFixture[str], with_fix: bool
) -> None:
    commits = [topic(repo, "tax", "tax.py", "initial")]
    accept(repo, capsys, "tax")
    ask(repo, capsys, "withdraw", "tax")
    if with_fix:
        commits.append(topic(repo, "tax", "fix.py", "fix", "tax"))
    fresh = ask(repo, capsys, "accept", "vat", "--owner", "writer", "--source", "tax")
    assert fresh["members"][0]["sources"]["repo"]["commits"] == commits
    assert "transfers" not in fresh
    for line in ("testing", "release"):
        assert git(repo, "diff", "--name-only", "tax", fresh[line]["repo"]) == ""


def _paste_candidate(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    (repo / ".harness.toml").write_text("")
    monkeypatch.chdir(repo)
    assert command[:2] == ["harness", "candidate"]
    assert harness_cli.main(command[1:]) == 0
    capsys.readouterr()


def _advice(message: str, prefix: str) -> list[str]:
    (command,) = [s for s in message.split("`")[1::2] if s.startswith(prefix)]
    return shlex.split(command)


@pytest.mark.parametrize("withdraw", [False, True], ids=["O2-rebase", "W3-withdraw"])
def test_rebase_advice_or_deliberate_withdrawal_then_hand_in_again(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    withdraw: bool,
) -> None:
    first = topic(repo, "a", "a.py", "first")
    accept(repo, capsys, "a")
    second = topic(repo, "b", "b.py", "second", first)
    accept(repo, capsys, "b")
    fix = topic(repo, "a", "a2.py", "fix", second)
    args = ["accept", "a", "--owner", "writer-a", "--source", "a", "--again"]
    refusal = ask(repo, capsys, *args, ok=False)
    assert refusal["code"] == "candidate_takes_unit"
    if withdraw:
        # A separate, deliberate choice by the lead, never the printed remedy.
        ask(repo, capsys, "withdraw", "b")
    else:
        git(repo, "switch", "a")
        git(repo, *_advice(refusal["message"], "git ")[1:])
        git(repo, "switch", "main")
    assert harness_cli.main(["candidate", *args, "--workspace", str(repo)]) == 0
    text = capsys.readouterr().out
    if withdraw:
        assert " ".join([first, second, fix]) in text
    result = ask(repo, capsys, "status")
    assert [m["unit"] for m in result["members"]] == (["a"] if withdraw else ["a", "b"])
    for line in ("testing", "release"):
        assert git(repo, "diff", "--name-only", fix, result[line]["repo"]) == ""


def test_a_rebased_child_does_not_make_its_old_prefix_a_boundary(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "x", "x", "independent")
    accept(repo, capsys, "x")
    first = topic(repo, "a", "a", "first")
    accept(repo, capsys, "a")
    fix = topic(repo, "a", "a2", "my fix", first)
    topic(repo, "b", "b", "child", fix)
    accept(repo, capsys, "b")
    git(repo, "rebase", "--onto", "main", first, "b")
    git(repo, "switch", "main")
    accept(repo, capsys, "b", "--again")
    result = accept(repo, capsys, "a", "--again")
    assert "transfers" not in result  # b no longer brings that ID after rebasing.
    assert result["members"][1]["sources"]["repo"]["commits"] == [first, fix]
    assert git(repo, "show", result["release"]["repo"] + ":a2") == "my fix"


@pytest.mark.parametrize("build_on", [True, False], ids=["Y2", "Z3"])
def test_follow_the_rebase_advice_for_a_clash_with_the_published_line(
    repo: Path, capsys: pytest.CaptureFixture[str], build_on: bool
) -> None:
    old = topic(repo, "b", "shared", "b")
    accept(repo, capsys, "b")
    if not build_on:
        topic(repo, "c", "shared", "c", old)
        accept(repo, capsys, "c")
        topic(repo, "d", "independent", "d", old)
        accept(repo, capsys, "d")
    topic(repo, "a", "a", "a")
    accept(repo, capsys, "a")
    published = topic(repo, "p", "shared", "published")
    git(repo, "merge", "--ff-only", published)
    git(repo, "update-ref", LINE, published)
    assert harness_cli.main(["candidate", "refresh", "--workspace", str(repo)]) == 0
    text = capsys.readouterr().out
    result = ask(repo, capsys, "status")
    blocked = [m["unit"] for m in result["members"] if m["blocked"]]
    assert blocked == (["b"] if build_on else ["b", "c"])
    assert git(repo, "show", result["release"]["repo"] + ":shared") == "published"

    git(repo, "switch", "b")
    if build_on:
        args = ["rebase", result["testing"]["repo"]]
    else:
        detail = text.split("b · writer-b")[1].split("c · writer-c")[0]
        args = _advice(detail, "git ")[1:]
        assert args == ["rebase", published]
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, *args)
    assert git(repo, "diff", "--name-only", "--diff-filter=U") == "shared"
    (repo / "shared").write_text("b")
    git(repo, "add", "--", "shared")
    git(repo, "-c", "core.editor=true", "rebase", "--continue")
    git(repo, "switch", "main")
    if build_on:
        refused = accept(repo, capsys, "b", "--again", ok=False)
        assert refused["code"] == "candidate_takes_unit"
        git(repo, "switch", "b")
        git(repo, *_advice(refused["message"], "git ")[1:])
        git(repo, "switch", "main")
    fixed = accept(repo, capsys, "b", "--again")
    assert not any(m["blocked"] for m in fixed["members"])
    for line in ("testing", "release"):
        tip = fixed[line]["repo"]
        assert git(repo, "show", tip + ":shared") == ("b" if build_on else "c")
        assert git(repo, "show", tip + ":a") == "a"
        if not build_on:
            assert git(repo, "show", tip + ":independent") == "d"


def test_an_old_end_stays_an_end_when_a_later_unit_grows(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = topic(repo, "a", "a", "first")
    accept(repo, capsys, "a")
    old_end = topic(repo, "b", "b", "second", first)
    accept(repo, capsys, "b")
    topic(repo, "b", "more", "third", old_end)
    accept(repo, capsys, "b", "--again")
    topic(repo, "a", "own", "my fix", old_end)
    refusal = accept(repo, capsys, "a", "--again", ok=False)
    assert refusal["code"] == "candidate_takes_unit"
    git(repo, "switch", "a")
    git(repo, *_advice(refusal["message"], "git ")[1:])
    git(repo, "switch", "main")
    after = accept(repo, capsys, "a", "--again")
    assert (
        git(repo, "ls-tree", "--name-only", after["release"]["repo"])
        == "a\nb\nmore\nown"
    )


@pytest.mark.parametrize("published_api", [False, True])
def test_correcting_one_repository_restores_the_whole_unit(
    repo: Path, capsys: pytest.CaptureFixture[str], published_api: bool
) -> None:
    group = repo.parent / "workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    original = topic(api, "t", "a", "finished")
    topic(web, "t", "w", "feature")
    args = ["accept", "t", "--owner", "wt", "--source", "web=t"]
    before = ask(group, capsys, *args, "--source", "api=t")
    if published_api:
        git(api, "merge", "--ff-only", original)
        git(api, "update-ref", LINE, original)
    # The other writer's branch may already have moved past the hand-in.
    topic(api, "t", "unfinished", "later", original)
    published = topic(web, "other", "w", "published")
    git(web, "merge", "--ff-only", published)
    git(web, "update-ref", LINE, published)
    assert harness_cli.main(["candidate", "refresh", "--workspace", str(group)]) == 0
    advice = _advice(capsys.readouterr().out, "git ")
    assert advice == ["git", "rebase", published]
    git(web, "switch", "t")
    with pytest.raises(subprocess.CalledProcessError):
        git(web, *advice[1:])
    assert git(web, "diff", "--name-only", "--diff-filter=U") == "w"
    (web / "w").write_text("corrected")
    git(web, "add", "--", "w")
    git(web, "-c", "core.editor=true", "rebase", "--continue")
    git(web, "switch", "main")
    corrected = git(web, "rev-parse", "t")

    preview = ask(group, capsys, "preview", "t", "--source", "web=t")
    assert (
        preview["testing"] == preview["release"] == {"api": original, "web": corrected}
    )
    assert ask(group, capsys, "status")["members"][0]["blocked"]
    fixed = ask(group, capsys, *args, "--again")
    assert fixed["kept"] == ["api"]
    assert fixed["testing"] == fixed["release"] == {"api": original, "web": corrected}
    kept = fixed["members"][0]["sources"]["api"]
    prior = before["members"][0]["sources"]["api"]
    assert kept["tip"] == prior["tip"] and kept["start"] == prior["start"]
    assert kept["shared"] + kept["commits"] == prior["commits"] == [original]
    assert kept["commits"] == ([] if published_api else [original])
    assert fixed.pop("restored") == ["t"]
    assert ask(group, capsys, *args, "--again") == fixed


def test_a_renamed_parent_releases_the_unit_waiting_for_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent = topic(repo, "tax", "shared", "tax")
    accept(repo, capsys, "tax")
    topic(repo, "b", "shared", "b", parent)
    accept(repo, capsys, "b")
    ask(repo, capsys, "withdraw", "tax")
    git(repo, "branch", "vat", parent)
    assert (
        harness_cli.main(
            [
                "candidate",
                "accept",
                "vat",
                "--source",
                "vat",
                "--owner",
                "writer",
                "--workspace",
                str(repo),
            ]
        )
        == 0
    )
    assert (
        "b now builds on vat, which carries the same commits as tax"
        in capsys.readouterr().out
    )
    result = ask(repo, capsys, "refresh")
    assert [m["unit"] for m in result["members"]] == ["vat", "b"]
    assert git(repo, "show", result["release"]["repo"] + ":shared") == "b"


@pytest.mark.parametrize("event", ["same name", "renamed", "unrelated", "clash"])
def test_a_returning_parent_frees_every_matching_waiter_in_order(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    event: str,
) -> None:
    topic(repo, "tax", "first", "tax")
    parent = topic(repo, "tax", "second", "also tax", "tax")
    accept(repo, capsys, "tax")
    for unit, name in (("b", "first"), ("c", "second")):
        topic(repo, unit, name, unit, parent)
        accept(repo, capsys, unit)
    ask(repo, capsys, "hold", "c", "--reason", "review")
    ask(repo, capsys, "withdraw", "tax")
    if event == "unrelated":
        topic(repo, "tax", "unrelated", "new")
        result = accept(repo, capsys, "tax")
        assert [m["unit"] for m in result["members"]] == ["b", "c", "tax"]
        for m in result["members"][:2]:
            assert m["blocked"] and len(m["recovery"]) == 1
        # The first explicit retry restores the shared parent for both waiters.
        text = _retry_waiting_unit(repo, capsys, monkeypatch, "b")
        assert "Back on Build on · b, c" in text
        result = ask(repo, capsys, "status")
    else:
        source = "tax" if event == "same name" else "vat"
        if event == "clash":
            topic(repo, source, "first", "conflict", parent)
        elif source != "tax":
            git(repo, "branch", source, parent)
        result = accept(repo, capsys, source)
        assert [m["unit"] for m in result["members"]] == [source, "b", "c"]
        assert result["restored"] == (["c"] if event == "clash" else ["b", "c"])
        assert result["members"][1]["blocked"] == (event == "clash")
    c = next(m for m in result["members"] if m["unit"] == "c")
    assert c["hold"] == "review" and not c["blocked"]
    assert git(repo, "show", result["testing"]["repo"] + ":second") == "c"
    assert git(repo, "show", result["release"]["repo"] + ":second") == "also tax"


def _retry_waiting_unit(
    root: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    unit: str,
) -> str:
    assert harness_cli.main(["candidate", "status", "--workspace", str(root)]) == 0
    text = capsys.readouterr().out
    commands = [
        shlex.split(s)
        for s in text.split("`")[1::2]
        if s.startswith("harness candidate ")
    ]
    (retry,) = [cmd for cmd in commands if cmd[3] == unit]
    assert retry[2] == "accept" and "--again" in retry and "--expect" in retry
    (root / ".harness.toml").write_text("")
    monkeypatch.chdir(root)
    assert harness_cli.main(retry[1:]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("both", [False, True])
def test_a_renamed_parent_must_match_each_repository(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    both: bool,
) -> None:
    group = repo.parent / "workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    for root in (api, web):
        parent = topic(root, "tax", "file", root.name)
        topic(root, "b", "file", "child", parent)
    for unit in ("tax", "b"):
        ask(
            group,
            capsys,
            "accept",
            unit,
            "--owner",
            "a writer",
            "--rechain-migrations",
            "--source",
            f"api={unit}",
            "--source",
            f"web={unit}",
        )
    ask(group, capsys, "withdraw", "tax")
    sources = ["--source", "api=tax"]
    if both:
        sources.extend(["--source", "web=tax"])
    else:
        topic(web, "other", "unrelated", "independent")
        sources.extend(["--source", "web=other"])
    result = ask(group, capsys, "accept", "vat", "--owner", "writer", *sources)
    if not both:
        assert result["members"][0]["needs"] == "tax"
        _retry_waiting_unit(group, capsys, monkeypatch, "b")
        result = ask(group, capsys, "status")
    assert [m["unit"] for m in result["members"]] == ["vat", "b"]
    assert result["members"][1]["owner"] == "a writer"
    assert result["members"][1]["rechain"]
    for root in (api, web):
        assert git(root, "show", result["release"][root.name] + ":file") == "child"


def test_a_partial_correction_after_a_move_cannot_break_the_stored_candidate(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core.candidate_store import Store

    group = repo.parent / "workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    for root in (api, web):
        topic(root, "t", "file", "writer")
    args = ["accept", "t", "--owner", "wt", "--source", "web=t"]
    before = ask(group, capsys, *args, "--source", "api=t")
    store = Store(paths.resolve(), group, {"api": api, "web": web})
    for root in (api, web):
        published = topic(root, "new", "file", "published")
        git(root, "merge", "--ff-only", published)
        git(root, "update-ref", LINE, published)
    topic(web, "t", "file", "fixed web")
    raw = store.read()[0]
    refs = [git(root, "show-ref") for root in (api, web)]
    moved = ask(group, capsys, *args, "--again", ok=False)
    assert moved["code"] == "candidate_base_moved"
    generation = moved["message"].split("--expect ")[1].removesuffix(".")
    assert generation == before["generation"]
    refused = ask(group, capsys, *args, "--again", "--expect", generation, ok=False)
    assert refused["code"] == "candidate_conflict" and refused["repo"] == "api"
    assert store.read()[0] == raw
    assert [git(root, "show-ref") for root in (api, web)] == refs
    assert ask(group, capsys, "refresh")["members"][0]["blocked"]
    assert (
        ask(group, capsys, "status")["members"][0]["sources"]
        == before["members"][0]["sources"]
    )


def test_the_switch_rejects_an_unreadable_generation_before_creating_refs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from harness_core.candidate_store import Store

    topic(repo, "t", "file", "writer")
    accept(repo, capsys, "t")
    store = Store(paths.resolve(), repo, {"repo": repo})
    raw, current = store.read()
    assert current
    member = current.members[0]
    broken = replace(member.sources["repo"], parent="", commits=[])
    bad = replace(
        current,
        generation="e" * 32,
        members=[replace(member, sources={"repo": broken})],
    )
    before = git(repo, "show-ref")
    with pytest.raises(work.LocalRefusal) as error:
        store.swap(raw, bad)
    assert error.value.code == "candidate_invalid_update"
    assert "Nothing was stored" in error.value.said
    assert git(repo, "show-ref") == before
    assert store.read() == (raw, current)


def test_the_printed_retry_keeps_a_review_hold_and_its_setter(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = topic(repo, "tax", "shared", "tax")
    accept(repo, capsys, "tax")
    own = topic(repo, "b", "shared", "corrected", parent)
    accept(repo, capsys, "b")
    monkeypatch.setenv("T3CODE_THREAD_ID", "reviewer")
    ask(repo, capsys, "hold", "b", "--reason", "review HIGH")
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    ask(repo, capsys, "withdraw", "tax")
    text = _retry_waiting_unit(repo, capsys, monkeypatch, "b")
    assert parent in text and own in text
    result = ask(repo, capsys, "status")
    member = result["members"][0]
    assert (member["held_by"], member["hold"]) == ("reviewer", "review HIGH")
    assert member["sources"]["repo"]["commits"] == [parent, own]
    assert result["release"] == result["base"]
    assert git(repo, "show", result["testing"]["repo"] + ":shared") == "corrected"
    ended = ask(repo, capsys, "withdraw", "b")
    assert ended["ended_hold"] == {
        "unit": "b",
        "by": "reviewer",
        "reason": "review HIGH",
    }


def test_replacing_an_accepted_source_with_root_head_keeps_the_old_record(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topic(repo, "a", "file", "first")
    before = accept(repo, capsys, "a")
    refused = ask(
        repo,
        capsys,
        "accept",
        "a",
        "--owner",
        "writer-a",
        "--source",
        "HEAD",
        "--again",
        ok=False,
    )
    assert refused["code"] == "candidate_no_change"
    assert ask(repo, capsys, "status") == before


def test_a_replacement_cannot_use_withdrawal_to_bypass_another_units_hold(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = topic(repo, "a", "a", "first")
    accept(repo, capsys, "a")
    second = topic(repo, "b", "b", "second", first)
    accept(repo, capsys, "b")
    ask(repo, capsys, "hold", "b", "--reason", "review HIGH")
    topic(repo, "a", "fix", "correction", second)
    refused = accept(repo, capsys, "a", "--again", ok=False)
    assert "withdraw" not in refused["message"]
    git(repo, "switch", "a")
    git(repo, *_advice(refused["message"], "git ")[1:])
    git(repo, "switch", "main")
    after = accept(repo, capsys, "a", "--again")
    assert git(repo, "ls-tree", "--name-only", after["release"]["repo"]) == "a\nfix"
    assert after["members"][1]["hold"] == "review HIGH"


def test_a_pinned_retry_moves_behind_held_sources_with_its_dependants(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = topic(repo, "tax", "first", "tax")
    parent = topic(repo, "tax", "second", "also tax", "tax")
    accept(repo, capsys, "tax")
    child = topic(repo, "b", "first", "b", parent)
    accept(repo, capsys, "b")
    topic(repo, "c", "first", "c", child)
    accept(repo, capsys, "c")
    topic(repo, "other", "second", "other", parent)
    accept(repo, capsys, "other")
    ask(repo, capsys, "withdraw", "tax")
    # Only part of the withdrawn source returns. The exact parent is still missing.
    git(repo, "branch", "vat", earlier)
    accept(repo, capsys, "vat")
    ask(repo, capsys, "hold", "vat", "--reason", "review")
    topic(repo, "last", "unrelated", "last")
    before = accept(repo, capsys, "last")
    assert [m["unit"] for m in before["members"]] == ["b", "c", "other", "vat", "last"]
    text = _retry_waiting_unit(repo, capsys, monkeypatch, "b")
    fixed = ask(repo, capsys, "status")
    assert [m["unit"] for m in fixed["members"]] == ["other", "vat", "b", "c", "last"]
    assert "Back on Build on · b, c" in text
    assert git(repo, "show", fixed["testing"]["repo"] + ":first") == "c"
    assert git(repo, "ls-tree", "--name-only", fixed["release"]["repo"]) == "unrelated"


def test_failed_retry_never_removes_the_waiter_or_its_hold(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent = topic(repo, "tax", "shared", "tax")
    accept(repo, capsys, "tax")
    child = topic(repo, "b", "shared", "b", parent)
    accept(repo, capsys, "b")
    topic(repo, "c", "child", "c", child)
    accept(repo, capsys, "c")
    old = ask(repo, capsys, "withdraw", "tax")
    held = ask(repo, capsys, "hold", "b", "--reason", "review HIGH")
    stale = shlex.split(old["members"][0]["recovery"][0])
    assert ask(repo, capsys, *stale[2:], ok=False)["code"] == "candidate_changed"
    cycle = topic(repo, "fix", "new", "cycle", "c")
    failure = ask(
        repo,
        capsys,
        "accept",
        "b",
        "--owner",
        "writer-b",
        "--source",
        cycle,
        "--again",
        "--expect",
        held["generation"],
        ok=False,
    )
    assert failure["code"] == "candidate_cycle"
    assert ask(repo, capsys, "status") == held
    moved = topic(repo, "p", "shared", "competing")
    git(repo, "merge", "--ff-only", moved)
    git(repo, "update-ref", LINE, moved)
    retry = shlex.split(held["members"][0]["recovery"][0])
    assert ask(repo, capsys, *retry[2:], ok=False)["code"] == "candidate_conflict"
    visible = ask(repo, capsys, "status", ok=False)
    assert (
        visible["generation"] == held["generation"]
        and visible["members"] == held["members"]
    )


def test_two_conflicts_print_one_command_and_pin_the_first_correction(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    group = repo.parent / "workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    for root in (api, web):
        topic(root, "t", "file", "writer")
    args = ["accept", "t", "--owner", "writer t"]
    before = ask(group, capsys, *args, "--source", "api=t", "--source", "web=t")
    empty = ask(group, capsys, *args, "--source", "api=HEAD", "--again", ok=False)
    assert empty["code"] == "candidate_no_change"
    assert ask(group, capsys, "status") == before
    for root in (api, web):
        published = topic(root, "other", "file", "published")
        git(root, "merge", "--ff-only", published)
        git(root, "update-ref", LINE, published)
        git(root, "branch", "BRANCH", "main")
    blocked = ask(group, capsys, "refresh")
    assert harness_cli.main(["candidate", "status", "--workspace", str(group)]) == 0
    text = capsys.readouterr().out
    assert "api clashes" in text and "web clashes" in text
    command = _advice(text, "harness candidate accept ")
    assert "api=BRANCH" in command and "web=BRANCH" in command
    assert ask(group, capsys, *command[2:], ok=False)["code"] == "candidate_source"
    first = topic(api, "fix", "file", "fixed api")
    refused = ask(group, capsys, *args, "--source", "api=fix", "--again", ok=False)
    assert refused["code"] == "candidate_conflict"
    command = _advice(refused["message"], "harness candidate accept ")
    assert f"api={first}" in command and "web=BRANCH" in command
    assert ask(group, capsys, "status") == blocked
    last = topic(web, "fix", "file", "fixed web")
    command[command.index("web=BRANCH")] = "web=fix"
    _paste_candidate(group, monkeypatch, capsys, command)
    assert ask(group, capsys, "status")["release"] == {"api": first, "web": last}


@pytest.mark.parametrize("event", ["hold", "clash", "withdraw", "amend"])
def test_a_fix_never_outlives_the_shared_feature(
    repo: Path, capsys: pytest.CaptureFixture[str], event: str
) -> None:
    feature = topic(repo, "a", "feature", "feature")
    accept(repo, capsys, "a")
    ask(repo, capsys, "withdraw", "a")
    topic(repo, "b", "other", "other", feature)
    accept(repo, capsys, "b")
    fix = topic(repo, "a", "fix", "fix", feature)
    accept(repo, capsys, "a")
    if event == "hold":
        held = ask(repo, capsys, "hold", "b", "--reason", "review")
        assert held["members"][1]["needs"] == "b"
        assert held["release"] == held["base"]
        other = topic(repo, "unrelated", "new", "new")
        published = accept(repo, capsys, "unrelated")["release"]["repo"]
        assert published == other
        git(repo, "merge", "--ff-only", published)
        git(repo, "update-ref", LINE, published)
        assert [m["unit"] for m in ask(repo, capsys, "refresh")["members"]] == [
            "b",
            "a",
        ]
        ready = ask(repo, capsys, "include", "b")
    elif event == "clash":
        main = topic(repo, "p", "other", "competing")
        git(repo, "merge", "--ff-only", main)
        git(repo, "update-ref", LINE, main)
        aside = ask(repo, capsys, "refresh")
        assert [m["blocked"] for m in aside["members"]] == [True, False]
        for line in ("testing", "release"):
            assert git(repo, "show", aside[line]["repo"] + ":feature") == "feature"
            assert git(repo, "show", aside[line]["repo"] + ":fix") == "fix"
        topic(repo, "b", "other", "resolved")
        ready = accept(repo, capsys, "b", "--again")
    elif event == "withdraw":
        ready = ask(repo, capsys, "withdraw", "b")
    else:
        topic(repo, "b", "other", "revised")
        ready = accept(repo, capsys, "b", "--again")
    for line in ("testing", "release"):
        assert git(repo, "show", ready[line]["repo"] + ":feature") == "feature"
        assert git(repo, "show", ready[line]["repo"] + ":fix") == "fix"
    if event in ("withdraw", "amend"):
        assert ready["members"][-1]["sources"]["repo"]["commits"] == [feature, fix]
        assert {"former": "b", "unit": "a", "repo": "repo", "commit": feature} in ready[
            "transfers"
        ]


@pytest.mark.parametrize("arrives_later", [False, True])
def test_a_hold_names_the_shared_commit_released_by_an_earlier_unit(
    repo: Path, capsys: pytest.CaptureFixture[str], arrives_later: bool
) -> None:
    feature = topic(repo, "feature", "feature", "one")
    topic(repo, "b", "other", "two", "main" if arrives_later else feature)
    accept(repo, capsys, "b")
    topic(repo, "a", "fix", "three", feature)
    accept(repo, capsys, "a")
    command = ["hold", "a", "--reason", "review"]
    if arrives_later:
        ask(repo, capsys, *command)
        topic(repo, "b", "other", "revised", feature)
        command = ["accept", "b", "--source", "b", "--owner", "writer-b", "--again"]
    assert harness_cli.main(["candidate", *command, "--workspace", str(repo)]) == 0
    assert f"{feature} also comes with b, which is not held" in capsys.readouterr().out
    shown = ask(repo, capsys, "status")
    assert (
        git(repo, "ls-tree", "--name-only", shown["release"]["repo"])
        == "feature\nother"
    )


@pytest.mark.parametrize("squashed", [False, True])
def test_a_published_replay_still_supplies_an_interior_commit(
    repo: Path, capsys: pytest.CaptureFixture[str], squashed: bool
) -> None:
    from harness_core import landings, radar

    topic(repo, "prefix", "unrelated", "prefix")
    accept(repo, capsys, "prefix")
    shared = topic(repo, "a", "common", "first")
    complete = topic(repo, "a", "common", "second", shared)
    before = accept(repo, capsys, "a")
    topic(repo, "b", "own", "third", shared)
    accept(repo, capsys, "b")
    published = before["release"]["repo"]
    assert published != complete
    if squashed:
        git(repo, "merge", "--squash", published)
        git(repo, "commit", "-qm", "squash")
        with radar.open_db(paths.resolve(), repo, write=True) as db:
            landings.publish(
                db,
                "repo",
                [landings.Published(published, git(repo, "rev-parse", "HEAD"))],
            )
    else:
        git(repo, "merge", "--ff-only", published)
    git(repo, "update-ref", LINE, "HEAD")
    result = ask(repo, capsys, "refresh")
    assert [m["unit"] for m in result["members"]] == ["b"]
    assert not result["members"][0]["blocked"]
    for line in ("testing", "release"):
        assert git(repo, "show", result[line]["repo"] + ":common") == "second"
        assert git(repo, "show", result[line]["repo"] + ":own") == "third"


def test_a_superseded_end_is_an_id_even_after_git_drops_the_object(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core.candidate_store import Store

    old = topic(repo, "a", "file", "before")
    accept(repo, capsys, "a")
    topic(repo, "a", "file", "after")
    accept(repo, capsys, "a", "--again")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    git(repo, "prune")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "cat-file", "-e", old)
    topic(repo, "b", "next", "ok")
    accept(repo, capsys, "b")
    _, record = Store(paths.resolve(), repo, {"repo": repo}).read()
    assert record and old in record.members[0].ends["repo"]


def test_an_uncovered_commit_stops_the_switch_and_names_the_line(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from harness_core import candidate
    from harness_core.candidate_store import Source

    feature = topic(repo, "a", "feature", "feature")
    topic(repo, "a", "fix", "fix", feature)

    def skip(source: Source, owners: dict[str, str]) -> Source:
        return replace(source, cut=1)

    monkeypatch.setattr(candidate, "_replay_range", skip)
    rejected = accept(repo, capsys, "a", ok=False)
    assert rejected["code"] == "candidate_incomplete"
    assert feature in rejected["message"] and "testing" in rejected["message"]
    assert not git(repo, "for-each-ref", "refs/harness/candidates")


def test_one_ancestry_walk_for_one_and_a_hundred_different_sources(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from harness_core import parity
    from harness_core.candidate_store import Store

    first = topic(repo, "one", "a", "feature")
    accept(repo, capsys, "one")
    store = Store(paths.resolve(), repo, {"repo": repo})
    read = parity.read
    walks: list[str] = []

    def counted(path: Path, *args: str, **kwargs: Any) -> bytes:
        if args[:1] == ("rev-list",):
            walks.append("inputs" if "--parents" in args else "both outputs")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(parity, "read", counted)
    ask(repo, capsys, "hold", "one", "--reason", "review")
    assert walks == ["inputs", "both outputs"]
    raw, record = store.read()
    assert record
    # Make the other 99 linked commits in one Git invocation.
    git(
        repo,
        "fast-import",
        "--quiet",
        data="".join(
            f"commit refs/heads/u{i:03}\nmark :{i + 1}\ncommitter Writer <writer@example.test> 1700000000 +0000\ndata 3\n{i:03}\nfrom {first if i == 0 else f':{i}'}\n\n"
            for i in range(99)
        ),
    )
    ids = git(
        repo, "for-each-ref", "--format=%(objectname)", "refs/heads/u*"
    ).splitlines()
    assert len(set(ids + [first])) == 100
    held = record.members[0]
    members = [held] + [
        replace(
            held,
            unit=f"u{i}",
            sources={
                "repo": replace(
                    held.sources["repo"],
                    parent=first if i == 0 else ids[i - 1],
                    tip=tip,
                    commits=[tip],
                    testing=tip,
                    files=[],
                )
            },
            ends={"repo": [tip]},
        )
        for i, tip in enumerate(ids)
    ]
    store.swap(raw, replace(record, generation="e" * 32, members=members))
    walks.clear()
    assert (
        len(ask(repo, capsys, "hold", "one", "--reason", "second review")["members"])
        == 100
    )
    assert walks == ["inputs", "both outputs"]


def test_seeded_candidate_walk(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every commit marks a distinct file. The oracle never asks who owns it."""
    from dataclasses import replace
    from functools import cache
    from random import Random

    from harness_core import candidate
    from harness_core.candidate_store import Candidate, Member, Source, Store

    rng = Random(22)
    base = git(repo, "rev-parse", "main")
    feature = topic(repo, "feature", "feature", "first")
    fix = topic(repo, "fix", "fix", "second", feature)
    other = topic(repo, "other", "other", "third", feature)
    revised = topic(repo, "revised", "revised", "independent")
    third = topic(repo, "unrelated", "third", "separate")
    parents = {
        feature: [base],
        fix: [feature],
        other: [feature],
        revised: [base],
        third: [base],
    }
    writer = repo.parent / "writer"
    git(repo, "worktree", "add", "-q", str(writer), "fix")
    for checkout in (repo, writer):
        (checkout / ".harness.toml").write_text("")
    store = Store(paths.resolve(), repo, {"repo": repo})

    @cache
    def markers(tip: str) -> frozenset[str]:
        return frozenset(git(repo, "ls-tree", "--name-only", tip).splitlines())

    def check_fresh(record: Candidate) -> None:
        # Keep only the declared sources, order, owner and holds. Reconstruct the
        # whole ranges from the fixture's Git edges. No prior assembly results.
        fresh = Candidate("", record.lines, record.base, [])
        for m in record.members:
            s = m.sources["repo"]
            path: list[str] = []
            at = s.tip
            while at != s.parent:
                path.append(at)
                at = parents[at][0]
            source = Source(s.parent, s.tip, path[::-1], [], "", "", s.origin)
            fresh.members.append(
                Member(m.unit, m.owner, {"repo": source}, m.hold, m.held_by, m.rechain)
            )
        rebuilt = candidate._assemble(  # pyright: ignore[reportPrivateUsage]
            {"repo": repo},
            replace(fresh, members=[]),
            fresh,
            {"repo": []},
            {"repo": parents},
        )

        def eligibility(row: Candidate) -> list[tuple[str, bool, str, bool]]:
            return [(m.unit, m.blocked, m.needs, m.adds_nothing) for m in row.members]

        assert eligibility(rebuilt) == eligibility(record)
        for release in (False, True):
            live = record.tips(release=release)["repo"]
            cold = rebuilt.tips(release=release)["repo"]
            assert git(repo, "rev-parse", live + "^{tree}") == git(
                repo, "rev-parse", cold + "^{tree}"
            )

    def step(root: Path, *args: str, tried: tuple[str, ...] = ()) -> Candidate:
        raw, before = store.read()
        monkeypatch.chdir(root)
        code = harness_cli.main(["candidate", *args])
        output = capsys.readouterr().out
        saved, after = store.read()
        assert code in (0, 3) and after, (args, output)
        if code or args[0] in ("preview", "status"):
            assert saved == raw, (args, output)
        listed = {m.unit: m for m in after.members}
        for old in before.members if before else []:
            if not code and args[:2] == ("withdraw", old.unit):
                assert old.unit not in listed and not tried
                if old.hold:
                    assert old.hold in output and old.held_by in output
                continue
            assert old.unit in listed, (args, output)
            new = listed[old.unit]
            assert old.sources["repo"].tip in new.ends["repo"], (args, output)
            if code or args[:2] != ("accept", old.unit):
                assert new.sources["repo"].tip == old.sources["repo"].tip
            if code or args[0] not in ("include", "hold") or args[1] != old.unit:
                assert (new.hold, new.held_by) == (old.hold, old.held_by)
        if not code and args[0] == "accept":
            source = args[args.index("--source") + 1].split("=")[-1]
            assert listed[args[1]].sources["repo"].tip == git(root, "rev-parse", source)

        def supplier(state: Candidate) -> str:
            return next(
                (
                    m.unit
                    for m in state.members
                    if not m.blocked and "feature" in markers(m.sources["repo"].tip)
                ),
                "",
            )

        if (
            before
            and supplier(before)
            and supplier(after)
            and supplier(before) != supplier(after)
        ):
            assert f"{feature} comes with {supplier(after)} now" in output, (
                args,
                output,
            )
        if (
            args[:2] == ("hold", "a")
            and supplier(after) == "b"
            and not listed["b"].hold
        ):
            assert f"{feature} also comes with b" in output, (args, output)

        # No fix on either line without the complete feature it was built on.
        for release in (False, True):
            expected = set(markers(after.base["repo"]))
            for m in after.members:
                if not m.blocked and not (release and (m.hold or m.needs)):
                    s = m.sources["repo"]
                    # Each branch here starts at base. A transient cut at the
                    # shared feature must never become a declared start.
                    assert s.parent == base
                    expected.update(markers(s.tip))
            assert markers(after.tips(release=release)["repo"]) == expected, (
                args,
                output,
            )

        advice = [
            s for s in output.split("`")[1::2] if s.startswith("harness candidate ")
        ]
        if "To replace it run " in output:
            advice.append(
                output.split("To replace it run ")[1].strip().removesuffix(".")
            )
        for action in ("refresh", "status"):
            if f"Run harness candidate {action}" in output:
                advice.append(f"harness candidate {action}")
        if code:
            assert advice or "Name a branch with changes" in output, (args, output)
        for command in advice:
            assert command not in tried, (args, output)
            after = step(root, *shlex.split(command)[2:], tried=(*tried, command))
        return after

    step(repo, "accept", "a", "--owner", "writer a", "--source", "feature")
    step(writer, "withdraw", "a")
    add_b = ("accept", "b", "--owner", "writer b", "--source")
    step(repo, *add_b, "other")
    step(writer, "accept", "a", "--owner", "writer a", "--source", "HEAD")
    step(repo, "accept", "third", "--owner", "third writer", "--source", "unrelated")
    step(repo, "hold", "a", "--reason", "review a")
    step(writer, "accept", "a", "--owner", "writer a", "--source", "HEAD", "--again")
    step(repo, "include", "a")
    step(repo, "hold", "b", "--reason", "review b")
    step(repo, *add_b, "revised", "--again")
    step(repo, "include", "b")
    step(repo, *add_b, "other", "--again")
    step(repo, "accept", "a", "--owner", "writer a", "--source", "HEAD", "--again")
    for change in (
        ("hold", "b", "--reason", "review"),
        ("include", "b"),
        (*add_b, "revised"),
        (*add_b, "other"),
        ("withdraw", "b"),
        (*add_b, "other"),
    ):
        for command in rng.sample(
            [
                ("hold", "a", "--reason", "review a"),
                ("include", "a"),
                ("preview", "a", "--source", "HEAD"),
                ("withdraw", "a", "--expect", "obsolete"),
                ("status",),
            ],
            2,
        ):
            step(rng.choice((repo, writer)), *command)
        check_fresh(step(rng.choice((repo, writer)), *change))
    advance = topic(repo, "advance", "unrelated", "new base")
    git(repo, "merge", "--ff-only", advance)
    git(repo, "update-ref", LINE, advance)
    check_fresh(step(writer, "status"))


@pytest.mark.parametrize(
    "order", ["withdraw-first", "continue-first", "new-unit", "reverted"]
)
def test_a_publication_gap_never_hides_the_excluded_parent(
    repo: Path, capsys: pytest.CaptureFixture[str], order: str
) -> None:
    from harness_core import landings, radar

    missing = topic(repo, "a", "a", "withheld")
    accept(repo, capsys, "a")
    first = topic(repo, "b", "b", "published", missing)
    last = topic(repo, "b", "b1", "also published", first)
    accept(repo, capsys, "b")
    published = ask(repo, capsys, "hold", "a", "--reason", "review")["release"]["repo"]
    assert git(repo, "ls-tree", "--name-only", published) == "b\nb1"
    git(repo, "merge", "--ff-only", published)
    if order == "reverted":
        git(repo, "rm", "--", "b")
        git(repo, "commit", "-qm", "take one published change back")
    git(repo, "update-ref", LINE, "main")
    remaining = ask(repo, capsys, "refresh")
    assert [m["unit"] for m in remaining["members"]] == ["a"]
    if order != "continue-first":
        ask(repo, capsys, "withdraw", "a")
    unit = "c" if order == "new-unit" else "b"
    topic(repo, unit, "b2", "continuation", last)
    result = accept(repo, capsys, unit)
    if order == "continue-first":
        assert (
            "a"
            not in git(
                repo, "ls-tree", "--name-only", result["release"]["repo"]
            ).splitlines()
        )
        result = ask(repo, capsys, "withdraw", "a")
    expected = {"a", "b1", "b2"}
    if order != "reverted":
        expected.add("b")
    for line in ("testing", "release"):
        assert (
            set(git(repo, "ls-tree", "--name-only", result[line]["repo"]).splitlines())
            == expected
        )
    assert missing in result["members"][0]["sources"]["repo"]["commits"]
    assert any(
        row["unit"] == unit and row["commit"] == missing
        for row in result["restored_commits"]
    )
    with radar.open_db(paths.resolve(), repo) as db:
        assert db is not None
        rows = landings.read(db, ["repo"])["repo"].published
    assert {row.source_oid for row in rows} == {first, last}
    assert ask(repo, capsys, "refresh")["release"] == result["release"]
    refusal = accept(repo, capsys, "a", ok=False)
    assert refusal["code"] == "candidate_no_change" and unit in refusal["message"]


def test_only_landing_evidence_covers_a_preceding_commit(repo: Path) -> None:
    from harness_core import land, landings

    before = topic(repo, "a", "a", "unpublished")
    after = topic(repo, "b", "b", "published", before)
    last = topic(repo, "c", "c", "later", after)
    target = topic(repo, "p", "b", "published")
    pair = landings.Published(after, target)
    actual = landings.Landing("b", target, after, ["b"], applied=True)
    assert [c for c, _ in land.plan(repo, target, last, landed=[actual]).fresh] == [
        last
    ]
    partial = land.plan(repo, target, last, landed=[pair])
    assert [c for c, _ in partial.fresh] == [before, last]
    assert partial.there == [after]
    assert (
        git(repo, "ls-tree", "--name-only", land.prepare(repo, partial)[0]) == "a\nb\nc"
    )


def test_publication_pruning_keeps_each_result_whole(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import landings, radar

    monkeypatch.setattr(landings, "KEPT", 1)
    counts: list[int] = []
    with radar.open_db(paths.resolve(), repo, write=True) as db:
        statements: list[str] = []
        db.set_trace_callback(statements.append)
        for size in (1, 1000):
            tip = f"{size + 1000:040x}"
            rows = [landings.Published(f"{n + 1:040x}", tip) for n in range(size)]
            statements.clear()
            landings.publish(db, "repo", rows)
            result = landings.read(db, ["repo"])["repo"]
            counts.append(len(statements))
            assert result.published == rows[::-1]
    assert counts[0] == counts[1]


@pytest.mark.parametrize("from_refusal", [False, True])
def test_a_web_correction_never_moves_the_unchanged_api_start(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    from_refusal: bool,
) -> None:
    group = repo.parent / "workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    shared = topic(api, "first", "feature", "first")
    topic(api, "x", "extra", "next", shared)
    topic(api, "t", "fix", "third", shared)
    topic(web, "t", "web", "original")
    x = ["accept", "x", "--owner", "x writer", "--source"]
    ask(group, capsys, *x, "api=x")
    args = [
        "accept",
        "t",
        "--owner",
        "t writer",
        "--source",
        "api=t",
        "--source",
        "web=t",
    ]
    original = ask(group, capsys, *args)
    assert original["members"][1]["sources"]["api"]["start"] != shared
    ask(group, capsys, *x, "api=first", "--again")
    if from_refusal:
        moved = topic(web, "move", "web", "competing")
        git(web, "merge", "--ff-only", moved)
        git(web, "update-ref", LINE, moved)
        ask(group, capsys, "refresh")
        # A refusal includes the other repository's pinned tip in its command.
        topic(web, "still-clashing", "web", "still wrong", "t")
        refused = ask(
            group, capsys, *args[:-1], "web=still-clashing", "--again", ok=False
        )
        command = _advice(refused["message"], "harness candidate accept ")
        assert f"api={git(api, 'rev-parse', 't')}" in command
        topic(web, "fixed", "web", "fixed")
        command[command.index("web=BRANCH")] = "web=fixed"
        _paste_candidate(group, monkeypatch, capsys, command)
    else:
        topic(web, "t", "web", "fixed", "t")
        ask(group, capsys, *args, "--again")
    before = ask(group, capsys, "status")
    result = ask(group, capsys, "withdraw", "x")
    assert (
        before["members"][1]["sources"]["api"]["start"]
        == original["members"][1]["sources"]["api"]["start"]
    )
    for line in ("testing", "release"):
        assert git(api, "ls-tree", "--name-only", result[line]["api"]) == "feature\nfix"


def test_a_same_tip_update_cannot_orphan_an_accepted_commit(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from harness_core import candidate
    from harness_core.candidate_store import Source

    feature = topic(repo, "t", "feature", "feature")
    topic(repo, "t", "fix", "fix", feature)
    original = accept(repo, capsys, "t")

    def move_start(source: Source, owners: dict[str, str]) -> Source:
        return replace(source, parent=feature, commits=[source.tip])

    monkeypatch.setattr(candidate, "_replay_range", move_start)
    refused = ask(repo, capsys, "hold", "t", "--reason", "review", ok=False)
    assert refused["code"] == "candidate_incomplete" and feature in refused["message"]
    assert ask(repo, capsys, "status") == original


def test_a_publication_lookup_asks_for_only_the_supplied_ids_in_each_repository(
    repo: Path,
) -> None:
    from harness_core import landings, radar

    with radar.open_db(paths.resolve(), repo, write=True) as db:
        pairs = [landings.Published(f"{n:040x}", "a" * 40) for n in range(1000)]
        landings.publish(db, "repo", pairs)
        landings.publish(db, "web", pairs[:2])
        calls: list[str] = []
        db.set_trace_callback(calls.append)
        for size in (1, 1000):
            calls.clear()
            known = landings.read(
                db,
                ["repo", "web"],
                sources={
                    "repo": [p.source_oid for p in pairs[:size]],
                    "web": [pairs[1].source_oid],
                },
            )
            assert (
                sum("FROM published" in q or "JOIN published" in q for q in calls) == 1
            )
            assert known["repo"].published == pairs[:size][::-1]
            assert known["web"].published == [pairs[1]]


@pytest.mark.parametrize("kind", ["printed", "direct", "only"])
def test_a_rebased_copy_cannot_release_a_held_change(
    repo: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    held = topic(repo, "a", "feature", "under review")
    accept(repo, capsys, "a")
    ask(repo, capsys, "hold", "a", "--reason", "review HIGH")
    if kind == "only":
        git(repo, "config", "user.name", "Second author")
        copied = topic(repo, "b", "feature", "under review")
        assert copied != held
        result = accept(repo, capsys, "b")
    else:
        topic(repo, "b", "child", "next", held)
        accept(repo, capsys, "b")
        published = topic(
            repo, "advance", "child" if kind == "printed" else "new", "main"
        )
        git(repo, "merge", "--ff-only", published)
        git(repo, "update-ref", LINE, published)
        assert harness_cli.main(["candidate", "refresh", "--workspace", str(repo)]) == 0
        text = capsys.readouterr().out
        git(repo, "config", "user.name", "Second author")
        git(repo, "switch", "b")
        if kind == "printed":
            with pytest.raises(subprocess.CalledProcessError):
                git(repo, *_advice(text, "git rebase ")[1:])
            assert git(repo, "diff", "--name-only", "--diff-filter=U") == "child"
            (repo / "child").write_text("next")
            git(repo, "add", "--", "child")
            git(repo, "-c", "core.editor=true", "rebase", "--continue")
        else:
            git(repo, "rebase", published)
        copied = git(repo, "rev-parse", "HEAD^")
        git(repo, "switch", "main")
        assert copied != held
        result = accept(repo, capsys, "b", "--again")
    assert result["release"] == result["base"]
    assert git(repo, "show", result["testing"]["repo"] + ":feature") == "under review"
    b = result["members"][1]
    assert b["needs"] == "a" and not b["adds_nothing"]
    assert ask(repo, capsys, "refresh")["release"] == result["base"]
    if kind == "direct":
        freed = ask(repo, capsys, "include", "a")
        assert freed["testing"] == freed["release"]
    else:
        changed = ask(repo, capsys, "withdraw", "a")
        assert (
            git(repo, "show", changed["release"]["repo"] + ":feature") == "under review"
        )
        assert any(
            row["unit"] == "b" and row["commit"] == copied
            for row in changed["transfers"]
        )


def test_an_uncertain_copy_keeps_all_repositories_off_release(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    group = repo.parent / "workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    for unit in ("a", "b"):
        topic(api, unit, unit, unit)
        ask(group, capsys, "accept", unit, "--owner", unit, "--source", f"api={unit}")
        ask(group, capsys, "hold", unit, "--reason", "review")
    git(api, "config", "user.name", "Third writer")
    topic(api, "copy", "a", "a")
    topic(api, "copy", "b", "b", "copy")
    topic(web, "copy", "web", "independent")
    result = ask(
        group,
        capsys,
        "accept",
        "copy",
        "--owner",
        "third",
        "--source",
        "api=copy",
        "--source",
        "web=copy",
    )
    assert result["release"] == result["base"]
    assert "review" in result["members"][-1]["hold"].lower()
    assert "rebase" in result["members"][-1]["hold"].lower()
    assert git(web, "show", result["testing"]["web"] + ":web") == "independent"


def test_a_parent_correction_names_the_dependent_and_its_first_step(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = topic(repo, "a", "common", "first")
    accept(repo, capsys, "a")
    topic(repo, "b", "common", "second", old)
    before = accept(repo, capsys, "b")
    fix = topic(repo, "a", "common", "corrected first", old)
    refused = accept(repo, capsys, "a", "--again", ok=False)
    assert refused["units"] == ["a", "b"]
    assert (
        "a was not changed" in refused["message"]
        and "submit b first" in refused["message"]
    )
    assert ask(repo, capsys, "status") == before
    git(repo, "switch", "b")
    command = _advice(refused["message"], "git rebase ")
    assert fix in command
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, *command[1:])
    assert git(repo, "diff", "--name-only", "--diff-filter=U") == "common"
    (repo / "common").write_text("both changes")
    git(repo, "add", "--", "common")
    git(repo, "-c", "core.editor=true", "rebase", "--continue")
    git(repo, "switch", "main")
    accept(repo, capsys, "b", "--again")
    fixed = accept(repo, capsys, "a", "--again")
    assert git(repo, "show", fixed["release"]["repo"] + ":common") == "both changes"
    assert fixed["members"][0]["sources"]["repo"]["tip"] == fix


def test_a_linked_member_cannot_open_another_candidate_in_a_sibling_workspace(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    group = repo.parent / "owning workspace"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    original = topic(web, "one", "web", "original")
    ask(group, capsys, "accept", "web", "--owner", "lead", "--source", "web=one")
    incoming = topic(api, "two", "api", "a")
    writer = repo.parent / "elsewhere" / "api-writer"
    writer.parent.mkdir()
    git(api, "worktree", "add", "-q", str(writer), "two")
    monkeypatch.chdir(writer)
    args = ["candidate", "accept", "api", "--owner", "writer", "--source", "api=HEAD"]
    for explicit in ([], ["--workspace", str(writer)], ["--workspace", str(api)]):
        assert harness_cli.main([*args, *explicit]) == 3
        message = capsys.readouterr().out
        assert f"--workspace {shlex.quote(str(group))}" in message
        assert not work.db_path(paths.resolve(), api).exists()
    assert harness_cli.main([*args, "--workspace", str(group)]) == 0
    capsys.readouterr()
    assert ask(group, capsys, "status")["testing"] == {"api": incoming, "web": original}


def test_a_hold_racing_publication_preserves_the_reason_and_every_pair(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import landings, radar

    a = topic(repo, "a", "feature", "feature")
    accept(repo, capsys, "a")
    b = topic(repo, "b", "other", "other")
    original = accept(repo, capsys, "b")["release"]["repo"]
    assert original != b
    held = ask(repo, capsys, "hold", "a", "--reason", "stop for review")
    assert held["testing"]["repo"] == original and held["release"]["repo"] != original
    git(repo, "merge", "--ff-only", original)
    git(repo, "update-ref", LINE, original)
    refreshed = ask(repo, capsys, "refresh")
    assert [m["unit"] for m in refreshed["members"]] == ["a"]
    assert refreshed["members"][0]["hold"] == "stop for review"
    assert harness_cli.main(["candidate", "status", "--workspace", str(repo)]) == 0
    shown = capsys.readouterr().out
    assert "held, but already on the line" in shown and "stop for review" in shown
    assert "lead" in shown and "withdraw" not in shown
    with radar.open_db(paths.resolve(), repo) as db:
        assert db is not None
        pairs = landings.read(db, ["repo"])["repo"].published
    assert {(p.source_oid, p.commit) for p in pairs} == {(a, a), (b, original)}


@pytest.mark.parametrize("empty", [True, False])
def test_status_is_local_and_retries_a_change_between_row_and_refs(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    empty: bool,
) -> None:
    from dataclasses import replace

    from harness_core import candidate
    from harness_core.candidate_store import Candidate, Store

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("status waited for an external service")

    if empty:
        monkeypatch.setattr(candidate, "_published", unexpected)
        assert not ask(repo, capsys, "status")["members"]
        return

    topic(repo, "t", "file", "writer")
    accept(repo, capsys, "t")
    original = Store.refs
    switched = False

    def race(store: Store, record: Candidate, action: str) -> None:
        nonlocal switched
        if not switched and action == "check":
            switched = True
            raw, before = store.read()
            assert before
            store.swap(raw, replace(before, generation="e" * 32))
        original(store, record, action)

    monkeypatch.setattr(candidate, "_published", unexpected)
    monkeypatch.setattr(Store, "refs", race)
    shown = ask(repo, capsys, "status")
    assert switched and shown["generation"] == "e" * 32
    assert [m["unit"] for m in shown["members"]] == ["t"]


@pytest.mark.parametrize("line", ["testing", "release"])
def test_a_substituted_output_commit_cannot_claim_the_submitted_changes(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    line: str,
) -> None:
    from harness_core import land

    base = git(repo, "rev-parse", "main")
    topic(repo, "held", "held", "review")
    accept(repo, capsys, "held")
    previous = ask(repo, capsys, "hold", "held", "--reason", "review")
    source = topic(repo, "t", "feature", "needed")
    # Preserve the expected parent so even a perfectly linked but wrong tree fails.
    wrong = topic(
        repo, "wrong", "wrong", "unexpected", "held" if line == "testing" else "main"
    )
    prepare = land.prepare

    def substitute(root: Path, comes: land.Incoming) -> tuple[str, str]:
        result = prepare(root, comes)
        if comes.source == source and ((comes.target == base) == (line == "release")):
            return wrong, result[1]
        return result

    monkeypatch.setattr(land, "prepare", substitute)
    refused = accept(repo, capsys, "t", ok=False)
    assert refused["code"] == "candidate_incomplete"
    assert source in refused["message"] and line in refused["message"]
    assert ask(repo, capsys, "status") == previous


def test_a_plan_without_publication_rows_keeps_the_same_git_calls(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    from harness_core import land, landings

    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_DATE", "2026-01-01T00:00:00Z")
    first = topic(repo, "one", "first", "one")
    last = topic(repo, "two", "second", "two", first)
    # A landing may make the same tree in the same second under a different ID.
    target = git(
        repo, "commit-tree", first + "^{tree}", "-p", "main", "-m", "landed one"
    )
    assert first != target
    prior = landings.Landing("one", target, first, ["one"], applied=True)

    def plan(lookup: bool) -> tuple[land.Incoming, list[Any]]:
        with patch("subprocess.Popen", wraps=subprocess.Popen) as start:
            result = land.plan(
                repo,
                target,
                last,
                landed=[prior],
                publications=(lambda _ids: []) if lookup else None,
            )
        return result, [call.args[0] for call in start.call_args_list]

    before, calls = plan(False)
    assert calls and before.there == [first]
    assert [commit for commit, _ in before.fresh] == [last]
    assert plan(True) == (before, calls)


def _walk_files(root: Path, answer: dict[str, Any], testing: str, release: str) -> None:
    for side, expected in (("testing", testing), ("release", release)):
        tip = answer[side].get(root.name) or git(root, "rev-parse", LINE)
        assert set(git(root, "ls-tree", "--name-only", tip).splitlines()) == set(
            expected.split()
        ), side


@pytest.mark.parametrize("withdraw_first", [False, True])
def test_seeded_candidate_walk_publication_order(
    repo: Path, capsys: pytest.CaptureFixture[str], withdraw_first: bool
) -> None:
    a = topic(repo, "a", "parent", "first")
    _walk_files(repo, accept(repo, capsys, "a"), "parent", "parent")
    b = topic(repo, "b", "child", "next", a)
    _walk_files(repo, accept(repo, capsys, "b"), "parent child", "parent child")
    held = ask(repo, capsys, "hold", "a", "--reason", "review")
    _walk_files(repo, held, "parent child", "child")
    git(repo, "merge", "--ff-only", held["release"]["repo"])
    git(repo, "update-ref", LINE, "main")
    refreshed = ask(repo, capsys, "refresh")
    _walk_files(repo, refreshed, "parent child", "child")
    assert [m["unit"] for m in refreshed["members"]] == ["a"]
    if withdraw_first:
        _walk_files(repo, ask(repo, capsys, "withdraw", "a"), "child", "child")
    topic(repo, "b", "more", "continuation", b)
    final = accept(repo, capsys, "b")
    if not withdraw_first:
        _walk_files(repo, final, "parent child more", "child")
        final = ask(repo, capsys, "withdraw", "a")
    _walk_files(repo, final, "parent child more", "parent child more")
    assert any(
        item["unit"] == "b" and item["commit"] == a
        for item in final["restored_commits"]
    )


def test_seeded_candidate_walk_conflict_and_rebase(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shared = topic(repo, "a", "feature", "initial")
    topic(repo, "b", "other", "change", shared)
    _walk_files(repo, accept(repo, capsys, "b"), "feature other", "feature other")
    topic(repo, "a", "fix", "fix", shared)
    _walk_files(
        repo, accept(repo, capsys, "a"), "feature other fix", "feature other fix"
    )
    # Keep one unique file for the new base as well as a real conflict.
    (repo / "other").write_text("competing")
    (repo / "advance").write_text("main")
    git(repo, "add", "--", "other", "advance")
    git(repo, "commit", "-qm", "foreign")
    git(repo, "update-ref", LINE, "main")
    after = ask(repo, capsys, "refresh")
    assert [m["blocked"] for m in after["members"]] == [True, False]
    _walk_files(repo, after, "feature other fix advance", "feature other fix advance")
    assert harness_cli.main(["candidate", "status", "--workspace", str(repo)]) == 0
    advice = _advice(capsys.readouterr().out, "git rebase ")
    git(repo, "config", "user.name", "Other committer")
    git(repo, "switch", "b")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, *advice[1:])
    assert git(repo, "diff", "--name-only", "--diff-filter=U") == "other"
    (repo / "other").write_text("resolved")
    git(repo, "add", "--", "other")
    git(repo, "-c", "core.editor=true", "rebase", "--continue")
    assert git(repo, "rev-parse", "HEAD^") != shared
    git(repo, "switch", "main")
    _walk_files(
        repo,
        accept(repo, capsys, "b", "--again"),
        "feature other fix advance",
        "feature other fix advance",
    )
    held = ask(repo, capsys, "hold", "b", "--reason", "review")
    _walk_files(repo, held, "feature other fix advance", "other advance")
    assert held["members"][1]["needs"] == "b"


def test_seeded_candidate_walk_waiting_and_siblings(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    group = repo.parent / "group"
    group.mkdir()
    api, web = repository(group / "api"), repository(group / "web")
    for root in (api, web):
        parent = topic(root, "p", "parent", root.name)
        topic(root, "child", "child", "feature", parent)
        git(root, "switch", "child")
        (root / "parent").write_text("depends")
        git(root, "add", "--", "parent")
        git(root, "commit", "--amend", "--no-edit")
        git(root, "switch", "main")
    for unit, names in (("p", "parent"), ("child", "parent child")):
        result = ask(
            group,
            capsys,
            "accept",
            unit,
            "--owner",
            "writer",
            "--source",
            f"api={unit}",
            "--source",
            f"web={unit}",
        )
        for root in (api, web):
            _walk_files(root, result, names, names)
    held = ask(group, capsys, "hold", "child", "--reason", "review")
    for root in (api, web):
        _walk_files(root, held, "parent child", "parent")
    waiting = ask(group, capsys, "withdraw", "p")
    for root in (api, web):
        _walk_files(root, waiting, "", "")
    retry = shlex.split(waiting["members"][0]["recovery"][0])
    assert retry[retry.index("--expect") + 1] == waiting["generation"]
    _retry_waiting_unit(group, capsys, monkeypatch, "child")
    retried = ask(group, capsys, "status")
    assert retried["members"][0]["hold"] == "review"
    for root in (api, web):
        _walk_files(root, retried, "parent child", "")
    included = ask(group, capsys, "include", "child")
    for root in (api, web):
        _walk_files(root, included, "parent child", "parent child")
    git(api, "merge", "--ff-only", included["release"]["api"])
    git(api, "update-ref", LINE, "main")
    partial = ask(group, capsys, "refresh")
    assert [m["unit"] for m in partial["members"]] == ["child"]
    for root in (api, web):
        _walk_files(root, partial, "parent child", "parent child")


def _names_what_only_this_branch_has(message: str, *commits: str) -> None:
    assert "git rebase" not in message and "or take it out on purpose" in message
    for commit in commits:
        assert commit[:7] in message, message


@pytest.mark.parametrize("only_here", ["a change", "a reused message", "set aside"])
def test_a_fix_on_a_later_unit_never_loses_what_only_its_branch_has(
    repo: Path, capsys: pytest.CaptureFixture[str], only_here: str
) -> None:
    from harness_core import land

    set_aside = only_here == "set aside"
    # Work that somebody amended into the commit that a replay adds for migrations.
    said = land.RECHAINED if only_here == "a reused message" else only_here
    first = topic(repo, "a", "a", "first")
    accept(repo, capsys, "a")
    kept = first
    if not set_aside:
        # The writer has not handed this one in, and b no longer brings it.
        kept = topic(repo, "a", "a1", said, first)
    child = topic(repo, "b", "b", "child", kept)
    accept(repo, capsys, "b")
    if set_aside:
        # The accepted version of a is on no line, and its correction replaces it.
        topic(repo, "p", "a", "published")
        git(repo, "merge", "--ff-only", "p")
        git(repo, "update-ref", LINE, "p")
        assert ask(repo, capsys, "refresh")["members"][0]["blocked"]
    else:
        git(repo, "rebase", "--onto", first, kept, "b")
        git(repo, "switch", "main")
        accept(repo, capsys, "b", "--again")
    topic(repo, "a", "a2", "fix", child)
    refused = accept(repo, capsys, "a", "--again", ok=False)
    assert refused["code"] == "candidate_takes_unit"
    _names_what_only_this_branch_has(refused["message"], kept)
    assert child[:7] in refused["message"].split(" also has ")[0]
    if not set_aside:
        # The first of the two ways that it names.
        git(repo, "rebase", "--onto", kept, child, "a")
        git(repo, "switch", "main")
        result = accept(repo, capsys, "a", "--again")
        assert result["members"][0]["sources"]["repo"]["commits"][:2] == [first, kept]
        _walk_files(repo, result, "a a1 a2 b", "a a1 a2 b")


@pytest.mark.parametrize(
    "undone", ["a copy", "the commit itself", "replaced", "amended on the line"]
)
def test_a_change_that_its_holder_has_undone_is_named(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    undone: str,
) -> None:
    first = topic(repo, "a", "a", "first")
    accept(repo, capsys, "a")
    still = topic(repo, "a", "a0", "not handed in either", first)
    change = topic(repo, "a", "a1", "not handed in", still)
    child = topic(repo, "b", "b", "child", change)
    accept(repo, capsys, "b")
    topic(repo, "a", "a2", "fix", child)
    git(repo, "switch", "b")
    if undone == "amended on the line":
        git(repo, "rebase", "--onto", still, change, "b")
    elif undone != "the commit itself":
        with monkeypatch.context() as later:
            # The same second would give the copies the same IDs.
            later.setenv("GIT_COMMITTER_DATE", "2030-01-01T00:00:00Z")
            git(repo, "rebase", "--force-rebase", first)
        assert git(repo, "rev-parse", "b") != child
    if undone == "replaced":
        topic(repo, "b", "a1", "something else", "b")
    elif undone != "amended on the line":
        git(repo, "revert", "--no-edit", "HEAD^")
    git(repo, "switch", "main")
    accept(repo, capsys, "b", "--again")
    if undone == "amended on the line":
        git(repo, "cherry-pick", change)
        (repo / "a1").write_text("less of it")
        git(repo, "commit", "-qa", "--amend", "--no-edit")
        git(repo, "update-ref", LINE, "HEAD")
        ask(repo, capsys, "refresh")
    refused = accept(repo, capsys, "a", "--again", ok=False)
    assert refused["code"] == "candidate_takes_unit"
    _names_what_only_this_branch_has(refused["message"], change)
    names = refused["message"].split(" also has ")[1]
    assert child[:7] not in names and still[:7] not in names


@pytest.mark.parametrize("correction", ["dropped", "amended"])
def test_a_parent_correction_names_what_only_the_dependent_still_has(
    repo: Path, capsys: pytest.CaptureFixture[str], correction: str
) -> None:
    first = topic(repo, "a", "common", "first")
    old = topic(repo, "a", "extra", "only in the old version", first)
    accept(repo, capsys, "a")
    topic(repo, "b", "common", "second", old)
    before = accept(repo, capsys, "b")
    if correction == "dropped":
        fix = topic(repo, "a", "common", "corrected first", first)
    else:
        git(repo, "switch", "a")
        (repo / "extra").unlink()
        (repo / "common").write_text("corrected first")
        git(repo, "commit", "-qa", "--amend", "--no-edit")
        git(repo, "switch", "main")
        fix = git(repo, "rev-parse", "a")
    refused = accept(repo, capsys, "a", "--again", ok=False)
    assert refused["units"] == ["a", "b"] and "submit b first" in refused["message"]
    _names_what_only_this_branch_has(refused["message"], old)
    assert first[:7] not in refused["message"]
    assert ask(repo, capsys, "status") == before
    # Keep it on the branch of b, and hand it in with that.
    git(repo, "switch", "b")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "rebase", fix)
    (repo / "common").write_text("both changes")
    git(repo, "add", "--", "common")
    git(repo, "-c", "core.editor=true", "rebase", "--continue")
    git(repo, "switch", "main")
    accept(repo, capsys, "b", "--again")
    _walk_files(
        repo, accept(repo, capsys, "a", "--again"), "common extra", "common extra"
    )


@pytest.mark.parametrize("copies", ["of an older line", "published", "re-chained"])
def test_the_rebase_is_printed_where_others_hold_every_commit_under_another_id(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    copies: str,
) -> None:
    from harness_core import parity

    versions = repo / "alembic/versions"
    versions.mkdir(parents=True)
    (versions / "m1.py").write_text('revision = "001"\ndown_revision = None\n')
    (repo / "shared").write_text("".join(f"{i}\n" for i in range(9)))
    git(repo, "add", "--", "alembic", "shared")
    git(repo, "commit", "-qm", "start")
    git(repo, "update-ref", LINE, "HEAD")
    text = (repo / "shared").read_text()
    topic(repo, "a", "a", "first")
    accept(repo, capsys, "a")
    if copies == "published":
        ask(repo, capsys, "hold", "a", "--reason", "review")
        # So that the release has x under an ID of its own too.
        topic(repo, "y", "y", "earlier")
        accept(repo, capsys, "y")
    # The two changes are so close that each is in the context of the other.
    x = topic(repo, "x", "shared", text.replace("2\n", "x\n"))
    accept(repo, capsys, "x")
    if copies == "re-chained":
        for i in (2, 3):
            source = f'revision = "00{i}"\ndown_revision = "001"\n'
            topic(repo, f"m{i}", f"alembic/versions/m{i}.py", source)
            accept(repo, capsys, f"m{i}", "--rechain-migrations")
    released = ask(repo, capsys, "status")["release"]["repo"]
    # The second commit of b changes the line of its first one again.
    one = topic(repo, "b", "shared", text.replace("4\n", "b1\n"))
    topic(repo, "b", "shared", text.replace("4\n", "b\n"), one)
    line = accept(repo, capsys, "b")["testing"]["repo"]
    fix = topic(repo, "a", "a2", "fix", line)
    if copies == "published":
        # What was undone on the published line was decided there.
        git(repo, "merge", "--ff-only", released)
        git(repo, "revert", "--no-edit", "HEAD")
        git(repo, "update-ref", LINE, "HEAD")
        moved = ask(repo, capsys, "refresh")
        assert [m["unit"] for m in moved["members"]] == ["a", "b"]
    else:
        topic(repo, "x", "x2", "more", x)
        assert accept(repo, capsys, "x", "--again")["testing"]["repo"] != line
    read, asked = parity.read, list[str]()

    def counted(path: Path, *args: str, **kwargs: Any) -> bytes:
        asked.extend(args)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(parity, "read", counted)
    refused = accept(repo, capsys, "a", "--again", ok=False)
    assert refused["code"] == "candidate_takes_unit" and asked.count("log") == 1
    git(repo, "switch", "a")
    git(repo, *_advice(refused["message"], "git rebase --onto ")[1:])
    git(repo, "switch", "main")
    result = accept(repo, capsys, "a", "--again")
    assert git(repo, "diff", "--name-only", fix, result["testing"]["repo"]) == (
        "shared" if copies == "published" else "x2"
    )


def test_a_replacement_names_the_accepted_commits_that_the_new_tip_lacks(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    below = topic(repo, "p", "p", "never accepted with a")
    accept(repo, capsys, "p")
    copied = topic(repo, "a", "a", "first", below)
    shared = topic(repo, "a", "shared", "also with b", copied)
    lacking = topic(repo, "a", "a3", "nowhere else", shared)
    accept(repo, capsys, "a")
    git(repo, "switch", "-qC", "b", "main")
    git(repo, "cherry-pick", shared)
    topic(repo, "b", "b", "child", "b")
    accept(repo, capsys, "b")
    topic(repo, "p", "p", "corrected")
    before = accept(repo, capsys, "p", "--again")
    # The new branch has the first one under another ID, and none of the others.
    topic(repo, "new", "other", "a new start")
    git(repo, "switch", "new")
    git(repo, "cherry-pick", copied)
    git(repo, "switch", "main")
    tip = topic(repo, "new", "fix", "fix", "new")
    args = ["accept", "a", "--owner", "writer-a", "--source", "new"]
    said = ask(repo, capsys, *args, ok=False)["message"]
    names, command = said.split("To replace it run ")
    assert f"nor another unit has the change of '{lacking[:7]} nowhere else'" in names
    # The tips before and after are in the message too, by their whole IDs.
    assert not any(c[:7] in names for c in (below, copied, shared))
    assert ask(repo, capsys, "status") == before
    _paste_candidate(repo, monkeypatch, capsys, shlex.split(command.removesuffix(".")))
    after = ask(repo, capsys, "status")
    assert after["members"][1]["sources"]["repo"]["tip"] == tip
