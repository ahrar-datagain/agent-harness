"""Strict land-check must attribute actual test execution to each input."""

import json
import os
import shlex
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    git_version,
    parity,
    paths,
    proof_plan,
    radar,
    receipts,
    verify,
    verify_policy,
    work,
)
from harness_core.leak.repository import git


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "workspace"
    folder.mkdir()
    (folder / "pytest.ini").touch()
    (folder / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    return folder


def _invoke(
    capsys: pytest.CaptureFixture[str], root: Path, *args: str, expected: int
) -> dict[str, Any]:
    code = harness_cli.main([*args, "--workspace", str(root), "--json"])
    out = capsys.readouterr()
    assert code == expected, (out.out, out.err)
    return json.loads(out.out)


def _member(group: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (group / "t3.json").write_text("{}")
    (group / ".harness.toml").write_text(
        '[verify.mappings]\n"api/a.txt" = ["api/common.py"]\n'
        '[verify.commands.api]\npytest=[".venv/bin/python", "-m", "pytest", "-q"]\n'
    )
    api = group / "api"
    api.mkdir()
    git(api, "init", "-q", "-b", "main")
    git(api, "config", "user.name", "Fixture")
    git(api, "config", "user.email", "fixture@example.org")
    (api / "a.txt").write_text("before")
    (api / "common.py").write_text("def test_local():\n    assert True\n")
    git(api, "add", "--", "a.txt", "common.py")
    git(api, "commit", "-qm", "base")
    (api / "a.txt").write_text("after")
    (api / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (api / "pytest.ini").touch()
    monkeypatch.chdir(api)
    return api


def _work_item(root: Path, files: list[str]) -> None:
    with work.open_db(paths.resolve(), root, write=True) as db:
        assert db is not None
        db.execute(
            """INSERT INTO work_items(id, title, thread_id, files_json, created_at, updated_at)
        VALUES('sample', 'sample', ?, ?, 1, 1)""",
            (radar.current_actor().thread_id, json.dumps(files)),
        )


type _Stores = dict[str, list[Any]]


def _state(*stores: Path) -> _Stores:
    """Every row of these stores, or of every store and every other file of the harness."""
    state = paths.resolve().state
    found: _Stores = {}
    for path in stores or sorted(state.rglob("*")):
        if not path.is_file() or path.name.endswith(("-shm", "-wal")):
            continue
        name = str(path.relative_to(state))
        if not path.read_bytes().startswith(b"SQLite format 3"):
            found[name] = [path.read_bytes()]
            continue
        with closing(sqlite3.connect(path)) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            for (table,) in tables.fetchall():
                if not table.startswith("sqlite_"):
                    rows = db.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
                    found[f"{path.name}:{table}"] = rows.fetchall()
    return found


def _only_the_hand_in(before: _Stores, after: _Stores, outcome: str, *why: str) -> None:
    """A refusal leaves one row that says so, and one for the evidence on models.

    Nothing else changes: not the item, its proofs or receipts, and no row from before.
    """
    new: dict[str, list[Any]] = {}
    for name in before.keys() | after.keys():
        was, now = before.get(name, []), after.get(name, [])
        assert now[: len(was)] == was, name
        if now[len(was) :]:
            new[name.partition(":")[2] or name] = now[len(was) :]
    assert new.keys() <= {"work_events", "events"} and "work_events" in new
    for table, kind in (("work_events", "attempt"), ("events", "work_attempt")):
        for row in new.get(table, []):
            assert kind in row
            meta = json.loads(next(x for x in row if str(x).startswith("{")))
            assert (meta["outcome"], meta["reasons"]) == (outcome, list(why))
    assert all(len(rows) == 1 for rows in new.values())


@pytest.mark.parametrize("submit", [False, True])
def test_member_runs_the_owners_mapping_and_command(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    submit: bool,
) -> None:
    api = _member(repo, monkeypatch)
    assert verify.select_tests(
        repo, api, ["a.txt"], verify_policy.load(repo)
    ).python == ["common.py"]
    policy = verify_policy.load(api)
    assert verify.select_tests(api, api, ["a.txt"], policy).python == ["common.py"]
    assert policy.commands["."]["pytest"][-1] == "-q"
    regular = _invoke(capsys, api, "verify", "a.txt", expected=0)
    assert regular["receipt"]["run_tests"]
    command = regular["steps"][-1]["command"]
    assert "-q" in command and command[-2:] == ["--", "common.py"]
    assert _invoke(capsys, api, "land-check", "a.txt", expected=0)["ok"]
    if submit:
        _work_item(api, ["a.txt"])
    args = (
        ["work", "submit", "sample", "--strict"]
        if submit
        else ["land-check", "--strict", "a.txt"]
    )
    # This member also has an uncommitted pytest.ini outside the selected source.
    refused = _invoke(capsys, api, *args, expected=3)
    checked = refused["land_check"] if submit else refused
    (failure,) = checked["actionable_failures"]
    extra = "--files=pytest.ini" if submit else "pytest.ini"
    assert extra in failure["fix"]
    result = _invoke(capsys, api, *args, extra, expected=0)
    if submit:
        result = result["land_check"]
    assert result["ok"] and result["receipt"]["run_tests"]
    (api / "common.py").write_text("def test_local(): assert False\n")
    failed = _invoke(capsys, api, "land-check", "--strict", "a.txt", expected=3)
    assert not failed["ok"]


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "fresh"])
def test_strict_check_requires_the_edited_test(
    repo: Path, capsys: pytest.CaptureFixture[str], cached: bool
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "service.py").write_text("value = 1\n")
    test = repo / "test_service.py"
    passing = "import service\n\n\ndef test_value():\n    assert service.value == 1\n"
    test.write_text(passing if cached else passing.replace("== 1", "== 2"))
    git(repo, "add", "--", "service.py", test.name, "pytest.ini")
    git(repo, "commit", "-qm", "base")
    args = ["land-check", "--strict", "service.py"]
    if not cached:
        red = _invoke(capsys, repo, *args, expected=3)
        assert red["steps"][-1]["status"] == "failed"
    test.write_text("# local edit\n" + passing)
    if cached:
        local = _invoke(capsys, repo, "verify", "service.py", expected=0)
        assert local["verification_proof"]["code"] == "proof_inputs_unbound"
    blocked = _invoke(capsys, repo, *args, expected=3)
    assert blocked["steps"][-1]["status"] == "passed"
    (failure,) = blocked["actionable_failures"]
    assert failure["path"] == test.name and test.name in failure["fix"]
    assert "--files" not in failure["fix"]
    if cached:
        assert blocked["receipt"]["cached"]
        assert harness_cli.main([*args, "--workspace", str(repo)]) == 3
        assert test.name in capsys.readouterr().out
    assert _invoke(capsys, repo, *args, test.name, expected=0)["ok"]
    git(repo, "commit", "-qm", "Include the test", "--", test.name)
    assert _invoke(capsys, repo, *args, expected=0)["ok"]


@pytest.mark.parametrize(
    ("how", "before", "version"),
    [
        ("check", "nothing", "2.50.1"),
        ("submit", "a run that could not be read either", "2.50.1"),
        ("check", "a run that could not be read either", git_version.NEEDED),
        ("submit", "nothing", git_version.NEEDED),
    ],
)
def test_a_strict_check_that_cannot_read_the_tree_does_not_pass(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
    before: str,
    version: str,
) -> None:
    """The test that ran is edited, and only the comparison with the tree would show it."""
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "service.py").write_text("value = 1\n")
    test = repo / "test_service.py"
    test.write_text("import service\n\n\ndef test_value():\n    assert service.value\n")
    git(repo, "add", "--", "service.py", test.name, "pytest.ini")
    git(repo, "commit", "-qm", "base")
    committed = test.read_text()
    test.write_text("# local edit\n" + committed)
    _work_item(repo, ["service.py"])
    read = parity.read

    def older(
        root: Path, *args: str, data: bytes = b"", missing: bool = False
    ) -> bytes:
        words = [arg.replace("%(objectmode)", "%(unknown)") for arg in args]
        return read(root, *words, data=data, missing=missing)

    check = ["land-check", "--strict", "service.py"]
    submit = ["work", "submit", "sample", "--strict"]
    with monkeypatch.context() as patch:
        patch.setattr(parity, "read", older)
        patch.setattr(git_version, "here", lambda: version)
        if before != "nothing":
            assert _invoke(capsys, repo, "verify", "service.py", expected=0)["ok"]
        said = _invoke(
            capsys, repo, *(submit if how == "submit" else check), expected=3
        )
    (failure,) = said.get("land_check", said)["actionable_failures"]
    assert "could not read the tree" in failure["message"]
    # Nothing shows that the old Git is the reason, so what else it can be stays beside it.
    assert f"git -C {repo} fsck" in failure["fix"]
    if version == git_version.NEEDED:
        assert failure["rule"].endswith("git_unavailable")
        assert "has Git" not in str(failure)
    else:
        assert failure["rule"].endswith("git_too_old")
        assert f"has Git {version}." in failure["fix"]
        assert f"needs Git {git_version.NEEDED} or newer" in failure["fix"]
        assert git_version.how_to_get() in failure["fix"]
    # A Git that can read it finds the edit, and nothing that was recorded stands in the way.
    (failure,) = _invoke(capsys, repo, *check, expected=3)["actionable_failures"]
    assert failure["path"] == test.name
    test.write_text(committed)
    assert _invoke(capsys, repo, *check, expected=0)["ok"]


@pytest.mark.parametrize(
    "plan",
    [
        None,
        {"version": 1, "scope": "unknown"},
        {"version": 1, "scope": "tree"},
        {"version": 1, "scope": "unknown", "reason": "other"},
        {"version": 1, "scope": "unknown", "reason": "proof_git_unavailable"},
    ],
)
def test_a_recorded_run_that_shows_no_comparison_is_run_again(
    repo: Path, capsys: pytest.CaptureFixture[str], plan: dict[str, Any] | None
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "service.py").write_text("value = 1\n")
    test = repo / "test_service.py"
    test.write_text("import service\n\n\ndef test_value():\n    assert service.value\n")
    git(repo, "add", "--", "service.py", test.name, "pytest.ini")
    git(repo, "commit", "-qm", "base")
    test.write_text("# local edit\n" + test.read_text())
    ran = _invoke(capsys, repo, "verify", "service.py", expected=0)
    with receipts.open_db(paths.resolve(), repo, write=True) as db:
        db.execute(
            "UPDATE receipts SET proof_plan_json=? WHERE receipt_id=?",
            (json.dumps(plan) if plan else None, ran["receipt_id"]),
        )
    said = _invoke(capsys, repo, "land-check", "--strict", "service.py", expected=3)
    (failure,) = said["actionable_failures"]
    assert failure["rule"] == "strict.inputs_unbound" and failure["path"] == test.name


def _repositories(group: Path, *names: str) -> None:
    """A folder without Git that holds these repositories, each with a source and its test."""
    (group / "t3.json").write_text("{}")
    (group / "README.md").write_text("words\n")
    (group / "tool.py").write_text("value = 1\n")
    (group / "test_tool.py").write_text("def test_tool():\n    pass\n")
    for name in names:
        root = group / name
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.name", "Fixture")
        git(root, "config", "user.email", "fixture@example.org")
        (root / ".git/info/exclude").write_text(".venv\n__pycache__/\n")
        (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        (root / "pytest.ini").touch()
        (root / "more").mkdir()
        (root / "more/words.txt").write_text("words\n")
        (root / f"{name}.py").write_text("value = 1\n")
        (root / f"test_{name}.py").write_text(
            f"import {name}\n\n\ndef test_value():\n    assert {name}.value\n"
        )
        git(root, "add", "--", f"{name}.py", f"test_{name}.py", "pytest.ini", "more")
        git(root, "commit", "-qm", "base")


def _beside(*names: str, more: str = "") -> str:
    return (
        "Not compared with a commit, because the folder has no Git: "
        f"{', '.join(map(repr, names))}{more}. The same goes for what tests there read."
    )


@pytest.mark.parametrize("members", [(), ("api",), ("api", "web")])
@pytest.mark.parametrize("beside", ["README.md", "tool.py", "t3.json"])
def test_a_file_beside_the_repositories_is_named_and_they_are_compared(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    members: tuple[str, ...],
    beside: str,
) -> None:
    _repositories(repo, "api", "web")
    check = ["land-check", "--strict", beside, *(f"{m}/{m}.py" for m in members)]
    first = _invoke(capsys, repo, *check, expected=0)
    assert _beside(beside) in first["strict_note"]
    assert harness_cli.main([*check, "--workspace", str(repo)]) == 0
    assert f"[strict] {first['strict_note']}\n" in capsys.readouterr().out
    if members or beside == "tool.py":
        again = _invoke(capsys, repo, "verify", *check[2:], expected=0)
        assert again["cached"]
        proof = again["verification_proof"]
        assert proof["grade"] is None and proof["paths"] == [beside]
        assert "No Git tree covers" in proof["message"]
    # An edit in a repository that is not in the check is no matter of the check.
    for name in ("api", "web"):
        test = repo / name / f"test_{name}.py"
        committed = test.read_text()
        test.write_text("# local edit\n" + committed)
        said = _invoke(capsys, repo, *check, expected=3 if name in members else 0)
        if name in members:
            (failure,) = said["actionable_failures"]
            assert failure["rule"] == "strict.inputs_unbound"
            assert failure["path"] == f"{name}/{test.name}"
        else:
            assert _beside(beside) in said["strict_note"]
        test.write_text(committed)
    assert _invoke(capsys, repo, *check, expected=0)["ok"]


@pytest.mark.parametrize("beside", ["README.md", "tool.py"])
def test_an_old_git_refuses_the_repository_and_not_the_file_beside_it(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    beside: str,
) -> None:
    _repositories(repo, "api")
    read = parity.read

    def older(
        root: Path, *args: str, data: bytes = b"", missing: bool = False
    ) -> bytes:
        words = [arg.replace("%(objectmode)", "%(unknown)") for arg in args]
        return read(root, *words, data=data, missing=missing)

    monkeypatch.setattr(parity, "read", older)
    monkeypatch.setattr(git_version, "here", lambda: "2.50.1")
    check = ["land-check", "--strict", beside]
    assert _beside(beside) in _invoke(capsys, repo, *check, expected=0)["strict_note"]
    said = _invoke(capsys, repo, *check, "api/api.py", expected=3)
    (failure,) = said["actionable_failures"]
    assert failure["rule"] == "strict.git_too_old"
    assert failure["path"] == "api/api.py"
    assert "has Git 2.50.1." in failure["fix"]
    assert f"git -C {repo / 'api'} fsck" in failure["fix"]


@pytest.mark.parametrize("damaged", ["api", "web"])
@pytest.mark.parametrize("lost", ["HEAD:", "HEAD:more"])
def test_a_damaged_repository_is_refused_and_named_beside_a_healthy_one(
    repo: Path, capsys: pytest.CaptureFixture[str], damaged: str, lost: str
) -> None:
    """A folder of its commit is gone. The file around it and the other repository are fine."""
    _repositories(repo, "api", "web")
    root = repo / damaged
    healthy = "web" if damaged == "api" else "api"
    tree = git(root, "rev-parse", lost).decode().strip()
    (root / ".git/objects" / tree[:2] / tree[2:]).unlink()
    check = ["land-check", "--strict", "README.md"]
    said = _invoke(capsys, repo, *check, "api/api.py", "web/web.py", expected=3)
    assert f"git -C {root} fsck" in json.dumps(said)
    assert f"git -C {repo / healthy} " not in json.dumps(said)
    assert f"git -C {repo} " not in json.dumps(said)
    if lost == "HEAD:more":
        # Only the comparison with the tree notices this one.
        (failure,) = said["actionable_failures"]
        assert failure["rule"] == "strict.git_unavailable"
        assert failure["path"] == f"{damaged}/{damaged}.py"
    assert _invoke(capsys, repo, *check, f"{healthy}/{healthy}.py", expected=0)["ok"]


@pytest.mark.parametrize(
    "plan",
    [
        # What two older builds wrote about such a run without comparing the repository.
        {"version": 1, "scope": "plain", "reason": "plain"},
        {"version": 1, "scope": "unknown", "reason": "proof_git_unavailable"},
        # Others were left out than this check names, or more of them.
        {"scope": "plain", "reason": "plain", "path_count": 1, "paths": ["api/api.py"]},
        {"scope": "plain", "reason": "plain", "path_count": 2, "paths": ["README.md"]},
        # One that does not say what the settings of the repository ask for.
        {"scope": "plain", "reason": "plain", "path_count": 1, "paths": ["README.md"]},
    ],
)
def test_an_older_record_of_a_mixed_run_is_not_believed(
    repo: Path, capsys: pytest.CaptureFixture[str], plan: dict[str, Any]
) -> None:
    _repositories(repo, "api")
    test = repo / "api/test_api.py"
    committed = test.read_text()
    test.write_text("# local edit\n" + committed)
    paths_given = ["README.md", "api/api.py"]
    ran = _invoke(capsys, repo, "verify", *paths_given, expected=0)
    with receipts.open_db(paths.resolve(), repo, write=True) as db:
        db.execute(
            "UPDATE receipts SET proof_plan_json=? WHERE receipt_id=?",
            (json.dumps(plan), ran["receipt_id"]),
        )
    check = ["land-check", "--strict", *paths_given]
    (failure,) = _invoke(capsys, repo, *check, expected=3)["actionable_failures"]
    assert failure["rule"] == "strict.inputs_unbound"
    test.write_text(committed)
    assert _invoke(capsys, repo, *check, expected=0)["ok"]


def test_a_repository_that_goes_away_during_the_run_is_no_folder_without_git(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """It has no test of its own in the check, so nothing else would notice."""
    _repositories(repo, "api", "web")
    test = repo / "api/test_api.py"
    test.write_text(
        "import os\n\n\ndef test_value():\n"
        "    if os.path.exists('../web/.git'):\n"
        "        os.rename('../web/.git', '../web/gone')\n"
    )
    git(repo / "api", "commit", "-qam", "a test that moves it away")
    words = "web/more/words.txt"
    for more in ((), ("README.md",), ("README.md", "t3.json", "test_tool.py")):
        check = ["land-check", "--strict", "api/api.py", words, *more]
        said = _invoke(capsys, repo, *check, expected=3)
        (failure,) = said["actionable_failures"]
        assert failure["rule"] == "strict.git_unavailable"
        assert failure["path"] == words
        assert f"git -C {repo / 'web'} " in failure["fix"]
        # From now on it has none, and the check says so.
        said = _invoke(capsys, repo, *check, expected=0)
        named = _beside(*more[:3], *[words][: 3 - len(more)], more=" and 1 more" * (len(more) == 3))  # fmt: skip
        assert named in said["strict_note"]
        # That run says nothing about the repository when it is back.
        (repo / "web/gone").rename(repo / "web/.git")
        _invoke(capsys, repo, *check, expected=3)
        (repo / "web/gone").rename(repo / "web/.git")


def _broken(root: Path, how: str) -> None:
    """Leave a `.git` there that leads to no repository."""
    (root / ".git").rename(root.with_name("kept"))
    if how == "link":
        (root / ".git").symlink_to("/nonexistent/repository")
    elif how == "empty":
        (root / ".git").mkdir()
    else:
        (root / ".git").write_text("gitdir: /nonexistent/repository\n")


@pytest.mark.parametrize("group", ["", "group"])
@pytest.mark.parametrize("how", ["healthy", "link", "empty", "file"])
def test_a_repository_that_the_workspace_does_not_see_is_no_folder_without_git(
    repo: Path, capsys: pytest.CaptureFixture[str], group: str, how: str
) -> None:
    _repositories(repo, "api")
    around = repo / group
    if group:
        around.mkdir()
        _repositories(around, "web")
    else:
        (repo / "one").mkdir()
        _repositories(repo / "one", "web")
        (repo / "one/web").rename(repo / "web")
    root = around / "web"
    where = root.relative_to(repo).as_posix()
    if how != "healthy":
        _broken(root, how)
    seen = how == "healthy" and not group
    for name in ("web.py", "more/words.txt"):
        for more in ((), ("README.md",), ("api/api.py",)):
            check = ["land-check", "--strict", f"{where}/{name}", *more]
            said = _invoke(capsys, repo, *check, expected=0 if seen else 3)
            assert where not in said.get("strict_note", "")
            if seen:
                continue
            if not group and how in ("empty", "file"):
                # The workspace sees this one, and Git cannot read it.
                assert f"git -C {root} fsck" in json.dumps(said)
                continue
            (failure,) = said["actionable_failures"]
            assert failure["rule"] == "strict.repository_unseen"
            assert failure["path"] == f"{where}/{name}"
            assert f"'{where}/.git' is there" in failure["message"]
            assert f"--workspace {root}." in failure["fix"]
            advice = shlex.split(failure["command"])[1:]
            assert harness_cli.main(advice) == (0 if how == "healthy" else 3)
            capsys.readouterr()


def test_the_advice_for_an_unseen_repository_compares_its_files(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "group").mkdir()
    _repositories(repo, "api")
    _repositories(repo / "group", "web", "shop")
    names = ["group/web/web.py", "group/web/more/words.txt", "group/shop/shop.py"]
    said = _invoke(capsys, repo, "land-check", "--strict", *names, expected=3)
    shop, web = said["actionable_failures"]
    assert (shop["path"], web["path"]) == (names[2], names[1])
    assert "nothing compares 2 files with a commit" in web["message"]
    test = repo / "group/web/test_web.py"
    test.write_text("# local edit\n" + test.read_text())
    for failure, code in ((shop, 0), (web, 3)):
        assert harness_cli.main([*shlex.split(failure["command"])[1:]]) == code
        assert ("strict.inputs_unbound" in capsys.readouterr().out) == bool(code)


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read everything")
@pytest.mark.parametrize("mode", [0o000, 0o300, 0o600])
@pytest.mark.parametrize("inner", ["group/web", "group"])
def test_a_folder_on_the_way_that_cannot_be_read_does_not_pass_for_one_without_git(
    repo: Path, capsys: pytest.CaptureFixture[str], mode: int, inner: str
) -> None:
    (repo / "group").mkdir()
    _repositories(repo, "api")
    _repositories(repo / "group", "web")
    closed = repo / inner
    closed.chmod(mode)
    try:
        for name in ("web.py", "more/words.txt"):
            check = ["land-check", "--strict", f"group/web/{name}", "README.md"]
            said = _invoke(capsys, repo, *check, expected=3)
            assert "group/web" not in said.get("strict_note", "")
            assert said["actionable_failures"][0]["path"] == f"group/web/{name}"
    finally:
        closed.chmod(0o700)


def test_many_files_beside_a_repository_are_counted_and_believed_again(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _repositories(repo, "api")
    (repo / "notes").mkdir()
    names = [f"notes/{n}.txt" for n in range(5)]
    for name in names:
        (repo / name).touch()
    check = ["land-check", "--strict", "api/api.py", *names]
    for cached in (False, True):
        said = _invoke(capsys, repo, *check, expected=0)
        assert _beside(*names[:3], more=" and 2 more") in said["strict_note"]
        assert said["receipt"]["cached"] is cached


@pytest.mark.parametrize(
    ("line", "issue", "words"),
    [
        ("[verify]\n", "", ""),
        (
            '[verify.mappings]\n"api.py" = ["other.py"]\n',
            "different",
            "origin/main asks for 'api/other.py' for 'api/api.py'.",
        ),
        ("[verify\n", "invalid", "The committed .harness.toml could not be validated"),
        ('[parity]\nline = "origin/gone"\n', "unknown", "Git could not confirm"),
        # Nothing says which of the remote's branches is the line.
        ("", "no_line", proof_plan.LINE_REMEDY),
    ],
)
def test_a_file_beside_a_repository_hides_nothing_its_settings_ask_for(
    repo: Path, capsys: pytest.CaptureFixture[str], line: str, issue: str, words: str
) -> None:
    _repositories(repo, "api")
    api = repo / "api"
    settings = api / ".harness.toml"
    (api / "other.py").write_text("def test_other():\n    assert False\n")
    settings.write_text(line)
    git(api, "add", "--", "other.py", settings.name)
    git(api, "commit", "-qm", "what the line asks for")
    git(api, "remote", "add", "origin", str(repo.parent / "unused"))
    name = "topic" if issue == "no_line" else "main"
    git(api, "update-ref", f"refs/remotes/origin/{name}", "HEAD")
    git(api, "switch", "-qc", "feature")
    settings.write_text("[verify]\n# of the branch\n")
    git(api, "commit", "-qam", "ask for less")

    alone = _invoke(capsys, repo, "verify", "api/api.py", expected=0)
    both = _invoke(capsys, repo, "verify", "api/api.py", "README.md", expected=0)
    for ran in (alone, both):
        assert ran["receipt"]["proof_plan"]["settings_issue"] == issue
        assert words in ran["verification_proof"]["message"]
    told = both["verification_proof"]["message"]
    covers = "No Git tree covers 'README.md'. Verify these paths in a Git checkout."
    assert told.startswith(covers) and (told == covers) is not bool(issue)
    assert "paths include 'README.md'" not in told

    _work_item(repo, ["api/api.py"])
    beside = ["README.md", "t3.json", "test_tool.py", "tool.py"]
    for more in ((), beside[:1], beside):
        if not issue and more:
            continue  # An item takes no file of a folder without Git.
        submit = ["work", "submit", "sample", "--strict"]
        submit += [f"--files={name}" for name in more]
        said = _invoke(capsys, repo, *submit, expected=3 if issue else 0)
        refused = said["land_check"]["actionable_failures"]
        assert [f["rule"] for f in refused] == [proof_plan.POLICY_DIRTY] * bool(issue)
        for failure in refused:
            assert words in failure["message"]
            # The settings are to blame, and no file that only stands beside them.
            affected = failure["message"].partition("paths include ")[2]
            assert affected.startswith("'.harness.toml'. ") is (issue == "unknown")
            assert bool(affected) is (issue == "unknown")


def test_a_passing_mapped_test_does_not_cover_another_source(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = _member(repo, monkeypatch)
    (api / "b.py").write_text("value = 1\n")
    regular = _invoke(capsys, api, "verify", "a.txt", "b.py", expected=0)
    assert (
        regular["receipt"]["run_tests"]
        and regular["steps"][-1]["execution"]["attempts"][-1]["complete"]
    )
    result = _invoke(capsys, api, "land-check", "--strict", "a.txt", "b.py", expected=3)
    assert [r["path"] for r in result["actionable_failures"]] == ["b.py"]
    assert result["receipt"]["cached"]
    _work_item(api, ["a.txt", "b.py"])
    before = _state()
    blocked = _invoke(capsys, api, "work", "submit", "sample", "--strict", expected=3)
    assert blocked["land_check"]["receipt"]["receipt_id"] == regular["receipt_id"]
    assert not blocked["comment_posted"]
    _only_the_hand_in(before, _state(), "unknown", "incomplete_check")


def test_explicit_importer_and_nonstandard_name(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "service.py").write_text("value = 1\n")
    (repo / "other.py").touch()
    (repo / ".harness.toml").write_text(
        '[verify.mappings]\n"other.py" = ["contract.py"]\n'
    )
    for test in ("test_behavior.py", "contract.py"):
        (repo / test).write_text(
            "import service\n\n\ndef test_service():\n    assert service.value == 1\n"
        )
    args = ["land-check", "--strict", "service.py"]
    result = _invoke(capsys, repo, *args, "contract.py", expected=3)
    failures = {f["path"]: f for f in result["actionable_failures"]}
    assert "service.py" in failures and "contract.py" in failures
    hint = failures["service.py"]["fix"]
    assert "test_behavior.py" in hint and "mapping" in hint and "name" in hint
    assert failures["service.py"]["command"].endswith("-- service.py test_behavior.py")
    assert failures["contract.py"]["command"] == ""
    assert _invoke(capsys, repo, *args, "test_behavior.py", expected=0)["ok"]
    assert _invoke(capsys, repo, *args, "test_behavior.py", expected=0)["receipt"][
        "cached"
    ]


@pytest.mark.parametrize("exclude", ["skip", "filter"])
def test_selected_but_unobserved(
    repo: Path, capsys: pytest.CaptureFixture[str], exclude: str
) -> None:
    (repo / "service.py").write_text("value = 1\n")
    (repo / "test_service.py").write_text(
        "import pytest\n\n\ndef test_service():\n    pytest.skip()\n"
        if exclude == "skip"
        else "def test_service():\n    pass\n"
    )
    if exclude == "filter":
        (repo / "pytest.ini").write_text("[pytest]\naddopts = -k missing_case\n")
    selected = ["service.py", "test_service.py"]
    result = _invoke(capsys, repo, "land-check", "--strict", *selected, expected=3)
    assert "harness verify --no-tests" in result["steps"][-1]["output"]
    assert "strict" in result["steps"][-1]["output"]
    assert result["steps"][-1]["status"] == "unverified"
    failures = [
        r for r in result["actionable_failures"] if r["rule"].startswith("strict.")
    ]
    assert [(r["path"], r["rule"]) for r in failures] == [
        (f, "strict.not_observed") for f in selected
    ]
    _work_item(repo, selected)
    cfg = paths.resolve()
    before = _state(work.db_path(cfg, repo))
    refused = _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=3)
    assert not refused["comment_posted"]
    # The code itself has no fault, so nobody returned it.
    _only_the_hand_in(
        before, _state(work.db_path(cfg, repo)), "unknown", "unfinished_check"
    )
    attempt = receipts.get_receipt(
        cfg, repo, refused["land_check"]["receipt"]["receipt_id"]
    )
    assert (
        attempt and not attempt["ok"] and attempt["steps"][-1]["status"] == "unverified"
    )


@pytest.mark.parametrize(
    "kind", ["installed", "type_only", "legacy", "empty", "wrong_tail"]
)
def test_unknown_evidence_refreshed_once(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    from harness_core import verify_plan

    (repo / "sample.py").write_text("value = 1\n")
    (repo / "test_sample.py").write_text("def test_sample():\n    pass\n")
    first = _invoke(capsys, repo, "verify", "sample.py", expected=0)
    steps = first["steps"]
    step = steps[-1]
    if kind == "installed":
        steps = [
            {
                "name": "pytest-mapped",
                "repo": repo.name,
                "ok": True,
                "command": ["pytest", "-q", "test_sample.py"],
            }
        ]
    elif kind == "type_only":
        steps = [{"name": "pyright", "repo": repo.name, "ok": True, "status": "passed"}]
    elif kind == "legacy":
        del step["execution"]
    elif kind == "wrong_tail":
        step["command"][-2] = "-q"
    else:
        step["execution"]["attempts"][0].update(complete=False, observed_indexes=[])
    with receipts.open_db(paths.resolve(), repo, write=True) as db:
        assert db is not None
        db.execute(
            "UPDATE receipts SET steps_json=?,run_tests=1 WHERE receipt_id=?",
            (json.dumps(steps), first["receipt_id"]),
        )

    actual = verify_plan.Plan.execute
    calls: list[str] = []

    def count(plan: verify_plan.Plan):
        calls.append(plan.name)
        return actual(plan)

    monkeypatch.setattr(verify_plan.Plan, "execute", count)
    args = ["land-check", "--strict", "sample.py"]
    refreshed = _invoke(capsys, repo, *args, expected=0)
    assert not refreshed["receipt"]["cached"]
    assert refreshed["receipt"]["receipt_id"] != first["receipt_id"]
    assert _invoke(capsys, repo, *args, expected=0)["receipt"]["cached"]
    assert calls == ["pytest-mapped"]


def test_strict_no_code_and_plain_modes(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("notes.md", "options.toml", "script.sh"):
        (repo / name).touch()
    args = ["land-check", "--strict", "notes.md", "options.toml", "script.sh"]
    assert _invoke(capsys, repo, *args, expected=0)["strict_note"] == (
        "The current strict rules require no test for these targets. "
        + _beside("notes.md", "options.toml", "script.sh")
    )
    assert harness_cli.main([*args, "--workspace", str(repo)]) == 0
    assert (
        "The current strict rules require no test for these targets."
        in capsys.readouterr().out
    )
    for name in ("worker.py", "client.ts"):
        (repo / name).touch()
    regular = _invoke(capsys, repo, "verify", "worker.py", "client.ts", expected=0)
    assert (
        regular["status"] == "untested"
        and _invoke(capsys, repo, "land-check", "worker.py", "client.ts", expected=0)[
            "ok"
        ]
    )
    blocked = _invoke(capsys, repo, *args, "worker.py", "client.ts", expected=3)
    assert {r["path"] for r in blocked["actionable_failures"]} == {
        "worker.py",
        "client.ts",
    }
    assert blocked["strict_note"] == _beside(
        "client.ts", "notes.md", "options.toml", more=" and 2 more"
    )


def test_strict_does_not_run_an_importer_without_selection(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "service.py").write_text("value = 1\n")
    (repo / "test_api.py").write_text(
        'import service\nraise AssertionError("never execute")\n'
    )
    strict = ["land-check", "--strict", "service.py"]
    blocked = _invoke(capsys, repo, *strict, expected=3)
    assert blocked["steps"] == []
    assert "test_api.py" in blocked["actionable_failures"][0]["fix"]
    assert harness_cli.main([*strict, "--workspace", str(repo)]) == 3
    assert "test_api.py" in capsys.readouterr().out


@pytest.mark.parametrize("outcome", ["failed", "timeout"])
def test_failed_strict_submission_cancels_the_earlier_pass(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    from harness_core import telemetry, verify_plan
    from harness_core.mapped_runner import StepResult

    test = "test_contract.py"
    (repo / test).write_text(
        'import os\n\n\ndef test_contract():\n    assert os.getenv("EXAMPLE_OUTCOME") == "pass"\n'
    )
    _work_item(repo, [test])
    monkeypatch.setenv("EXAMPLE_OUTCOME", "pass")
    passed = _invoke(capsys, repo, "verify", test, expected=0)
    cfg = paths.resolve()
    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute(
            "UPDATE receipts SET created_at=created_at-7200 WHERE receipt_id=?",
            (passed["receipt_id"],),
        )
    original = _state(work.db_path(cfg, repo))
    monkeypatch.setenv("EXAMPLE_OUTCOME", "fail")
    if outcome == "timeout":

        def timed_out(plan: verify_plan.Plan) -> StepResult:
            return StepResult(
                plan.name, plan.label, "timeout", 1, [], "idle"
            ).with_execution(plan.tests)

        monkeypatch.setattr(verify_plan.Plan, "execute", timed_out)

    blocked = _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=3)
    assert not blocked["comment_posted"]
    said = {
        "failed": ("returned", "check:pytest-mapped"),
        "timeout": ("unknown", "unfinished_check"),
    }
    _only_the_hand_in(original, _state(work.db_path(cfg, repo)), *said[outcome])
    assert blocked["land_check"]["steps"][-1]["status"] == outcome
    prior = receipts.get_receipt(cfg, repo, passed["receipt_id"])
    assert prior and prior["failed_later"]
    failed_id = prior["failed_later"]
    assert failed_id == blocked["land_check"]["receipt"]["receipt_id"]
    failed = receipts.get_receipt(cfg, repo, failed_id)
    assert failed and not failed["ok"] and failed["tree_sha"] == prior["tree_sha"]
    with receipts.open_db(cfg, repo) as db:
        assert db is not None
        # A timeout must not teach the retry detector that a test was flaky.
        assert db.execute("SELECT COUNT(*) FROM step_history WHERE ok=0").fetchone()[
            0
        ] == int(outcome == "failed")
    with telemetry.open_db(cfg) as db:
        assert db is not None
        assert (
            db.execute(
                "SELECT count(*) FROM events WHERE kind='verify_changed' AND ok=0 AND json_extract(meta,'$.receipt_id')=?",
                (failed_id,),
            ).fetchone()[0]
            == 1
        )


def test_strict_submit_records_both_failed_attempts(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    test = "test_broken.py"
    (repo / test).write_text("def test_broken():\n    assert False\n")
    _work_item(repo, [test])

    def known(*args: object) -> set[tuple[str, str, str]]:
        return {(repo.name, "pytest-mapped", receipts.targets_hash_for([test]))}

    monkeypatch.setattr(receipts, "known_flaky_steps", known)
    cfg = paths.resolve()
    before = _state(work.db_path(cfg, repo))
    blocked = _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=3)
    assert len(blocked["land_check"]["steps"][-1]["execution"]["attempts"]) == 2
    _only_the_hand_in(
        before, _state(work.db_path(cfg, repo)), "returned", "check:pytest-mapped"
    )
    with receipts.open_db(cfg, repo) as db:
        assert db is not None
        assert (
            db.execute("SELECT COUNT(*) FROM step_history WHERE ok=0").fetchone()[0]
            == 2
        )


def test_strict_process_count_and_isolation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import subprocess

    git(repo, "init", "-q", "-b", "main")
    paths_to_check = [f"module{i}.py" for i in range(1000)]
    source = repo / "body.txt"
    source.write_text("value = 1\n")
    for path in paths_to_check:
        os.link(source, repo / path)
    (repo / "test_many.py").write_text(
        "".join(f"import module{i}\n" for i in range(1000)) + "raise AssertionError\n"
    )
    cfg, actor = paths.resolve(), radar.current_actor()
    commands: list[str] = []
    statements: list[str] = []
    connect = sqlite3.connect
    launch = subprocess.Popen

    def track_db(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda stmt: statements.append(stmt.split()[0]))
        return db

    def track(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        commands.append(Path(cmd[0]).name)
        return launch(cmd, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", track_db)
    monkeypatch.setattr(subprocess, "Popen", track)

    def run(size: int) -> tuple[list[str], int]:
        commands.clear()
        statements.clear()
        report = radar.land_check(
            cfg,
            repo,
            actor,
            paths_to_check[:size],
            strict=True,
            include_reviewer_suggestion=False,
        )
        assert not report["ok"] and not report["steps"]
        gaps = [
            r for r in report["actionable_failures"] if r["rule"] == "strict.no_test"
        ]
        assert len(gaps) == size and all("test_many.py" in r["fix"] for r in gaps)
        assert "python" not in commands and "pytest" not in commands
        return commands.copy(), len(statements)

    # A check that finds a stored pass asks once whether a later failure cancels it. Both
    # sizes find one: each has been run before it is counted.
    run(1)
    run(1000)
    one, many = run(1), run(1000)
    print("strict costs", one, many)
    assert one == many


def test_mixed_observed_and_skipped_files_are_named_independently(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for source in ("one.py", "two.py"):
        (repo / source).write_text("n = 1\n")
    (repo / "test_one.py").write_text("def test_one():\n    pass\n")
    (repo / "test_two.py").write_text(
        "import pytest\n\n\ndef test_two():\n    pytest.skip()\n"
    )
    result = _invoke(
        capsys, repo, "land-check", "--strict", "one.py", "two.py", expected=3
    )
    failed = [
        f["path"]
        for f in result["actionable_failures"]
        if f["rule"].startswith("strict.")
    ]
    assert failed == ["two.py"]


def test_strict_submit_cannot_hide_an_uncovered_file(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "app.py").write_text("n = 1\n")
    (repo / "test_other.py").write_text("def test_other():\n    pass\n")
    _work_item(repo, ["app.py"])
    before = _state()
    blocked = _invoke(
        capsys,
        repo,
        "work",
        "submit",
        "sample",
        "--strict",
        "--files",
        "test_other.py",
        expected=3,
    )
    assert blocked["land_check"]["actionable_failures"][0]["path"] == "app.py"
    assert not blocked["comment_posted"]
    _only_the_hand_in(before, _state(), "unknown", "incomplete_check")


def test_direct_import_is_bound_to_the_executing_repository(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("left", "right"):
        member = repo / name
        member.mkdir()
        git(member, "init", "-q")
        (member / "pytest.ini").touch()
        (member / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        (member / "item.py").write_text("value = 1\n")
        (member / "test_contract.py").write_text(
            "import item\n\n\ndef test_value():\n    assert item.value == 1\n"
        )
    args = [
        "land-check",
        "--strict",
        "left/item.py",
        "right/item.py",
        "left/pytest.ini",
        "right/pytest.ini",
        "left/test_contract.py",
    ]
    result = _invoke(capsys, repo, *args, expected=3)
    assert [(r["path"], r["rule"]) for r in result["actionable_failures"]] == [
        ("right/item.py", "strict.no_test")
    ]
    assert "right/test_contract.py" in result["actionable_failures"][0]["fix"]
    assert _invoke(capsys, repo, *args, "right/test_contract.py", expected=0)["ok"]


@pytest.mark.parametrize("entry", ["land", "submit", "claim", "rename", "only"])
def test_removed_target_needs_no_mapping(
    repo: Path, capsys: pytest.CaptureFixture[str], entry: str
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    src = repo / "src"
    src.mkdir()
    keep, gone = "src/keep.py", "src/gone.py"
    for filename in (keep, gone):
        (repo / filename).write_text("value = 1\n")
    (src / "test_keep.py").write_text("def test_keep():\n    pass\n")
    (src / "test_old.py").write_text(
        "import gone\nraise AssertionError('not selected')\n"
    )
    if entry == "rename":
        (src / "test_new.py").write_text("def test_new():\n    pass\n")
    git(repo, "add", "--", "src", "pytest.ini")
    git(repo, "commit", "-qm", "base")
    selected = [gone] if entry == "only" else [keep, gone]
    if entry == "submit":
        _work_item(repo, selected)
    if entry == "claim":
        radar.claim_paths(paths.resolve(), repo, radar.current_actor(), selected)
    if entry == "rename":
        git(repo, "mv", "--", gone, "src/new.py")
        selected.append("src/new.py")
    else:
        git(repo, "rm", "-q", "--", gone)
    if entry != "only":
        (repo / keep).write_text("value = 2\n")
    if entry == "submit":
        result = _invoke(
            capsys, repo, "work", "submit", "sample", "--strict", expected=0
        )["land_check"]
    else:
        args = [] if entry == "claim" else selected
        result = _invoke(capsys, repo, "land-check", "--strict", *args, expected=0)
    assert result["missing"] == [gone] and set(result["targets"]) == set(selected)
    assert not result["actionable_failures"]
    assert result["receipt"]["run_tests"] == (entry != "only")
    assert (
        result["receipt"]["tree_sha"]
        == receipts.compute_tree_fingerprint(repo, selected).tree_sha
    )
    if entry == "rename":
        (src / "test_new.py").unlink()
        blocked = _invoke(capsys, repo, "land-check", "--strict", *selected, expected=3)
        assert [f["path"] for f in blocked["actionable_failures"]] == ["src/new.py"]


@pytest.mark.parametrize("mixed", [False, True])
def test_strict_rejects_unknown_missing_targets_without_a_receipt(
    repo: Path, capsys: pytest.CaptureFixture[str], mixed: bool
) -> None:
    git(repo, "init", "-q", "-b", "main")
    (repo / "keep.py").write_text("value = 1\n")
    (repo / "test_keep.py").write_text("def test_keep():\n    pass\n")
    targets = ["keep.py"] if mixed else []
    targets.append("kep.py")
    report = _invoke(capsys, repo, "land-check", "--strict", *targets, expected=3)
    assert not report["ok"] and not report["receipt"]
    assert [(r["rule"], r["path"]) for r in report["actionable_failures"]] == [
        ("strict.missing_target", "kep.py")
    ]
    assert "mapping" not in report["actionable_failures"][0]["fix"]
    _work_item(repo, targets)
    before = _state()
    submitted = _invoke(
        capsys, repo, "work", "submit", "sample", "--strict", expected=3
    )
    assert not submitted["comment_posted"]
    _only_the_hand_in(before, _state(), "unknown", "missing_file")


@pytest.mark.parametrize("explicit", [False, True])
def test_deletion_runs_surviving_mapped_test(
    repo: Path, capsys: pytest.CaptureFixture[str], explicit: bool
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "helper.py").write_text("value = 1\n")
    (repo / "tests").mkdir()
    test = "tests/test_contract.py" if explicit else "tests/test_helper.py"
    if explicit:
        (repo / ".harness.toml").write_text(
            '[verify.mappings]\n"helper.py" = ["tests/test_contract.py"]\n'
        )
        git(repo, "add", "--", ".harness.toml")
    (repo / test).write_text(
        "import helper\n\n\ndef test_contract():\n    assert helper.value == 1\n"
    )
    git(repo, "add", "--", "helper.py", test, "pytest.ini")
    git(repo, "commit", "-qm", "fixture")
    git(repo, "rm", "-q", "--", "helper.py")
    result = _invoke(capsys, repo, "land-check", "--strict", "helper.py", expected=3)
    assert result["steps"][-1]["status"] == "failed"
    assert "ModuleNotFoundError" in result["steps"][-1]["output"]
    assert not any(f["rule"] == "strict.no_test" for f in result["actionable_failures"])
    (repo / test).write_text("def test_contract():\n    pass\n")
    git(repo, "commit", "-qm", "retire import", "--", test)
    verified = _invoke(capsys, repo, "land-check", "--strict", "helper.py", expected=0)
    assert verified["receipt"]["run_tests"]
    row = receipts.get_receipt(paths.resolve(), repo, verified["receipt"]["receipt_id"])
    assert (
        row
        and verify.proof_refusals(repo, [(row, True)])[(row["receipt_id"], True)] == ""
    )
    (repo / test).unlink()
    result = _invoke(
        capsys, repo, "land-check", "--strict", "helper.py", test, expected=0
    )
    assert not result["receipt"]["run_tests"]
    assert "deletion" in result["strict_note"].lower()


def test_index_only_missing_paths_are_batched_on_unborn_branch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    git(repo, "init", "-q", "-b", "main")
    names = [f"source-{n}.py" for n in range(1000)]
    for name in names:
        (repo / name).touch()
    git(repo, "add", "--", *names)
    for name in names:
        (repo / name).unlink()
    start = subprocess.Popen
    calls: list[int] = []

    def count(args: list[str], *a: Any, **kw: Any) -> subprocess.Popen[Any]:
        if "ls-files" in args:
            calls.append(1)
        return start(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", count)
    for amount in (1, 1000):
        calls.clear()
        report = radar.land_check(
            paths.resolve(),
            repo,
            radar.current_actor(),
            names[:amount],
            strict=True,
            include_reviewer_suggestion=False,
        )
        assert report["ok"] and len(report["missing"]) == amount
        assert calls == [1]
        assert "deletion" in report["strict_note"].lower()


@pytest.mark.parametrize("only", [False, True])
def test_strict_committed_deletion_uses_the_landing_fork(
    repo: Path, capsys: pytest.CaptureFixture[str], only: bool
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "gone.py").touch()
    (repo / "keep.py").write_text("value = 1\n")
    (repo / "test_keep.py").write_text("def test_keep():\n    pass\n")
    git(repo, "add", "--", "gone.py", "keep.py", "test_keep.py", "pytest.ini")
    git(repo, "commit", "-qm", "base")
    git(repo, "switch", "-qc", "feature")
    targets = ["gone.py"] if only else ["keep.py", "gone.py"]
    _work_item(repo, targets)
    git(repo, "rm", "-q", "--", "gone.py")
    if not only:
        (repo / "keep.py").write_text("value = 2\n")
    git(repo, "commit", "-qm", "remove", "--", *targets)
    # A document added only on the line after the fork is not a deletion here.
    git(repo, "switch", "-q", "main")
    (repo / "later.py").touch()
    git(repo, "add", "--", "later.py")
    git(repo, "commit", "-qm", "later")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-q", "feature")
    assert git(repo, "status", "--porcelain") == b""
    for entry in ("land", "submit"):
        if entry == "land":
            result = _invoke(
                capsys, repo, "land-check", "--strict", *targets, expected=0
            )
        else:
            result = _invoke(
                capsys, repo, "work", "submit", "sample", "--strict", expected=0
            )["land_check"]
        assert result["missing"] == ["gone.py"]
        assert result["receipt"]["run_tests"] == (not only)
    rejected = _invoke(capsys, repo, "land-check", "--strict", "later.py", expected=3)
    assert rejected["actionable_failures"][0]["rule"] == "strict.missing_target"
    # This file was introduced on the topic, so only HEAD knows it after git rm.
    (repo / "added.py").touch()
    git(repo, "add", "--", "added.py")
    git(repo, "commit", "-qm", "add")
    git(repo, "rm", "-q", "--", "added.py")
    assert _invoke(capsys, repo, "land-check", "--strict", "added.py", expected=0)["ok"]


@pytest.mark.parametrize("history", ["criss_cross", "unrelated"])
def test_nonunique_fork_keeps_live_deletions(
    repo: Path, capsys: pytest.CaptureFixture[str], history: str
) -> None:
    git(repo, "init", "-q", "-b", "topic")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    for path in ("committed.py", "unstaged.py"):
        (repo / path).touch()
    git(repo, "add", "--", "committed.py", "unstaged.py", "pytest.ini")
    git(repo, "commit", "-qm", "root")
    parent = git(repo, "rev-parse", "HEAD").decode().strip()
    original = git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    git(repo, "rm", "-q", "--", "committed.py")
    without = git(repo, "write-tree").decode().strip()

    def commit(tree: str, title: str, *parents: str) -> str:
        args = [flag for p in parents for flag in ("-p", p)]
        return git(repo, "commit-tree", tree, *args, "-m", title).decode().strip()

    if history == "criss_cross":
        left = commit(original, "left", parent)
        right = commit(original, "right", parent)
        line = commit(original, "line merge", left, right)
        topic = commit(without, "topic merge", right, left)
    else:
        line = commit(original, "unrelated")
        topic = commit(without, "topic", parent)
    git(repo, "update-ref", "refs/heads/topic", topic, parent)
    git(repo, "update-ref", "refs/remotes/origin/main", line)
    (repo / "temporary.py").touch()
    git(repo, "add", "--", "temporary.py")
    git(repo, "commit", "-qm", "add temporary")
    git(repo, "rm", "-q", "--", "temporary.py")
    git(repo, "commit", "-qm", "remove temporary")
    bases = git(repo, "merge-base", "--all", "HEAD", line, missing=True).splitlines()
    assert len(bases) == (2 if history == "criss_cross" else 0)
    (repo / "unstaged.py").unlink()
    args = ["land-check", "--strict"]
    assert _invoke(capsys, repo, *args, "unstaged.py", expected=0)["ok"]
    # The temporary file was removed in an ordinary commit in both histories.
    _work_item(repo, ["temporary.py"])
    assert _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=0)[
        "ok"
    ]
    # Only the criss-cross fixture removed committed.py in a merge alone.
    _invoke(
        capsys,
        repo,
        *args,
        "committed.py",
        expected=3 if history == "criss_cross" else 0,
    )
    refusal = _invoke(capsys, repo, *args, "typo.py", expected=3)
    (issue,) = refusal["actionable_failures"]
    assert issue["rule"] == "strict.missing_target" and "history" in issue["message"]
    assert "ancestor" not in issue["message"]
    assert not refusal["receipt"]


@pytest.mark.parametrize("cause", ["invalid_oid", "read_failure"])
def test_deletion_git_errors_have_access_advice(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    from harness_core import parity
    from harness_core.errors import HarnessError
    from harness_core.leak.model import LeakError

    assert issubclass(LeakError, HarnessError)
    git(repo, "init", "-q", "-b", "topic")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    git(repo, "add", "--", "pytest.ini")
    git(repo, "commit", "-qm", "root")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    real = parity.read

    def broken(folder: Path, *args: str, **kwargs: Any) -> bytes:
        if args[:2] == ("merge-base", "--all"):
            if cause == "invalid_oid":
                return b"not-an-oid\n"
            return real(folder, "rev-parse", "--verify", "refs/heads/absent")
        return real(folder, *args, **kwargs)

    monkeypatch.setattr(parity, "read", broken)
    result = _invoke(capsys, repo, "land-check", "--strict", "missing.py", expected=3)
    issue = result["actionable_failures"][0]
    assert issue["path"] == "missing.py" and "access" in issue["fix"]
    assert "one common ancestor" not in issue["message"]


@pytest.mark.parametrize("kind", ["adjacent", "mapping", "staged"])
def test_removed_source_cannot_drop_unnamed_tracked_test(
    repo: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    source = "src/helper.py"
    test = "tests/test_helper.py"
    if kind == "mapping":
        test = "tests/test_contract.py"
        (repo / ".harness.toml").write_text(
            f'[verify.mappings]\n"{source}" = ["{test}"]\n'
        )
        git(repo, "add", "--", ".harness.toml")
    (repo / source).write_text("value = 1\n")
    (repo / test).write_text(
        "from src import helper\n\n\ndef test_contract():\n    assert helper.value == 1\n"
    )
    git(repo, "add", "--", source, test, "pytest.ini")
    git(repo, "commit", "-qm", "base")
    git(repo, "rm", "-q", "--", source)
    if kind == "staged":
        git(repo, "rm", "-q", "--", test)
    else:
        (repo / test).unlink()
    args = ["land-check", "--workspace", str(repo), "--strict", "--json", "--", source]
    assert harness_cli.main(args) == 3
    report = json.loads(capsys.readouterr().out)
    assert not report["receipt"]
    (issue,) = report["actionable_failures"]
    assert issue["rule"] == "strict.missing_test" and issue["path"] == test
    assert "restore" in issue["fix"].lower() and "include" in issue["fix"].lower()
    if kind == "adjacent":
        _work_item(repo, [source])
        before = _state()
        rejected = _invoke(
            capsys, repo, "work", "submit", "sample", "--strict", expected=3
        )
        assert not rejected["comment_posted"]
        _only_the_hand_in(before, _state(), "unknown", "missing_file")
    accepted = _invoke(capsys, repo, "land-check", "--strict", source, test, expected=0)
    assert not accepted["receipt"]["run_tests"]


@pytest.mark.parametrize("flag", ["skip-worktree", "assume-unchanged", "folder"])
def test_missing_target_requires_an_actual_file_deletion(
    repo: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "src").mkdir()
    name = "src/hidden.py"
    (repo / name).touch()
    git(repo, "add", "--", name)
    git(repo, "commit", "-qm", "base")
    target = name
    if flag == "folder":
        git(repo, "rm", "-q", "--", name)
        target = "src"
    else:
        git(repo, "update-index", "--" + flag, "--", name)
        (repo / name).unlink()
        assert git(repo, "status", "--porcelain", "--", name) == b""
    result = _invoke(capsys, repo, "land-check", "--strict", target, expected=3)
    assert not result["receipt"]
    (issue,) = result["actionable_failures"]
    assert issue["path"] == target
    if flag == "folder":
        assert "individual" in issue["fix"] and "absent from" not in issue["message"]
    else:
        assert flag in issue["message"] and "restore" in issue["fix"].lower()


def test_removed_member_source_keeps_owning_workspace_mapping(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    member = _member(repo, monkeypatch)
    (member / "a.txt").unlink()
    (member / "common.py").unlink()
    for root, prefix in ((repo, "api/"), (member, "")):
        blocked = _invoke(
            capsys, root, "land-check", "--strict", prefix + "a.txt", expected=3
        )
        (issue,) = blocked["actionable_failures"]
        assert issue["rule"] == "strict.missing_test"
        assert issue["path"] == prefix + "common.py"
        both = _invoke(
            capsys,
            root,
            "land-check",
            "--strict",
            prefix + "a.txt",
            prefix + "common.py",
            expected=0,
        )
        assert not both["receipt"]["run_tests"]
    (member / "common.py").write_text("def test_local():\n    pass\n")
    git(member, "add", "--", "common.py", "pytest.ini")
    git(
        member, "commit", "-qm", "Keep the mapped test", "--", "common.py", "pytest.ini"
    )
    direct = _invoke(capsys, member, "land-check", "--strict", "a.txt", expected=0)
    assert direct["receipt"]["run_tests"]
    checked = _invoke(capsys, repo, "land-check", "--strict", "api/a.txt", expected=0)
    assert checked["receipt"]["run_tests"]


@pytest.mark.parametrize("submit", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
def test_strict_describes_what_the_test_file_result_proves(
    repo: Path, capsys: pytest.CaptureFixture[str], submit: bool, as_json: bool
) -> None:
    (repo / "service.py").write_text('raise AssertionError("not called")\n')
    (repo / "test_service.py").write_text("def test_local():\n    pass\n")
    if submit:
        _work_item(repo, ["service.py"])
        args = ["work", "submit", "sample", "--strict"]
    else:
        args = ["land-check", "--strict", "service.py"]
    if as_json:
        result = _invoke(capsys, repo, *args, expected=0)
        note = (result["land_check"] if submit else result)["strict_note"]
    else:
        assert harness_cli.main([*args, "--workspace", str(repo)]) == 0
        note = capsys.readouterr().out
    assert "test file ran and passed" in note
    assert "does not show that the test called the changed code" in note


def test_absent_configured_line_is_named_on_refusal(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / ".harness.toml").write_text('[parity]\nline = "origin/absent"\n')
    (repo / "gone.py").touch()
    (repo / "unstaged.py").touch()
    git(repo, "add", "--", "gone.py", "unstaged.py", ".harness.toml")
    git(repo, "commit", "-qm", "base")
    git(repo, "switch", "-qc", "feature")
    git(repo, "rm", "-q", "--", "gone.py")
    git(repo, "commit", "-qm", "removed")
    (repo / "unstaged.py").unlink()
    assert _invoke(capsys, repo, "land-check", "--strict", "gone.py", expected=0)["ok"]
    result = _invoke(capsys, repo, "land-check", "--strict", "typo.py", expected=3)
    (issue,) = result["actionable_failures"]
    assert issue["rule"] == "strict.missing_target"
    assert "origin/absent" in issue["message"] and "history" in issue["message"]
    assert _invoke(capsys, repo, "land-check", "--strict", "unstaged.py", expected=0)[
        "ok"
    ]


@pytest.fixture
def topic(repo: Path) -> Path:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "service.py").write_text("value = 1\n")
    (repo / "test_service.py").write_text("def test_service():\n    pass\n")
    git(repo, "add", "--", "service.py", "test_service.py", "pytest.ini")
    git(repo, "commit", "-qm", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "feature")
    return repo


@pytest.mark.parametrize("subset", [False, True])
def test_strict_submit_keeps_paths_removed_inside_the_branch(
    topic: Path, capsys: pytest.CaptureFixture[str], subset: bool
) -> None:
    transient = ["temporary file.py", "café.py", "before.py"]
    declared = ["service.py", *transient]
    for name in transient:
        (topic / name).touch()
    git(topic, "add", "--", *transient)
    git(topic, "commit", "-qm", "intermediate files")
    _work_item(topic, declared)
    git(topic, "rm", "-q", "--", transient[0])
    git(topic, "commit", "-qm", "remove first")
    git(topic, "mv", "--", transient[2], "after.py")
    git(topic, "rm", "-q", "--", transient[1])
    (topic / "service.py").write_text("value = 2\n")
    git(topic, "add", "--", "service.py")
    git(topic, "commit", "-qm", "remove second and rename")
    args = ["work", "submit", "sample", "--strict", "--no-comment"]
    if subset:
        args += ["--files", "service.py"]
    result = _invoke(capsys, topic, *args, expected=0)["land_check"]
    assert sorted(result["targets"]) == sorted(declared)
    assert sorted(result["missing"]) == sorted(transient)
    assert result["receipt"]["run_tests"]
    typo = "temporary.py"
    rejected = _invoke(
        capsys, topic, "land-check", "--strict", *declared, typo, expected=3
    )
    (issue,) = rejected["actionable_failures"]
    assert issue["rule"] == "strict.missing_target" and issue["path"] == typo


def test_branch_history_deletion_requires_the_surviving_test(
    topic: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (topic / "transient.py").touch()
    (topic / "test_transient.py").write_text(
        "import transient\n\n\ndef test_contract():\n    pass\n"
    )
    git(topic, "add", "--", "transient.py", "test_transient.py")
    git(topic, "commit", "-qm", "temporary module")
    git(topic, "rm", "-q", "--", "transient.py")
    git(topic, "commit", "-qm", "remove module")
    result = _invoke(
        capsys, topic, "land-check", "--strict", "transient.py", expected=3
    )
    assert result["steps"][-1]["status"] == "failed"
    assert "ModuleNotFoundError" in result["steps"][-1]["output"]


def test_branch_history_batches_only_unknown_paths(
    topic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import parity, strict_verification

    names = [f"work-{i}.py" for i in range(1000)]
    for name in names:
        (topic / name).touch()
    git(topic, "add", "--", *names)
    git(topic, "commit", "-qm", "add files")
    git(topic, "rm", "-q", "--", *names)
    git(topic, "commit", "-qm", "remove files")
    git(topic, "update-ref", "refs/remotes/origin/main", "HEAD")
    (topic / "service.py").unlink()
    status = radar.git_repo_status(topic, topic)
    read = parity.read
    calls: list[str] = []

    def spy(root: Path, *args: str, **kwargs: Any) -> bytes:
        calls.append(args[0])
        return read(root, *args, **kwargs)

    monkeypatch.setattr(parity, "read", spy)
    for count in (0, 1, 1000):
        calls.clear()
        targets = ["service.py", *names[:count]]
        removed, errors = strict_verification.classify_missing(topic, targets, [status])
        assert not errors and removed[topic] == set(targets)
        assert calls.count("ls-files") == 1
        assert calls.count("log") == int(count > 0)

    def failed_log(root: Path, *args: str, **kwargs: Any) -> bytes:
        if args[0] == "log":
            return read(root, "rev-parse", "--verify", "refs/heads/absent")
        return read(root, *args, **kwargs)

    monkeypatch.setattr(parity, "read", failed_log)
    removed, errors = strict_verification.classify_missing(
        topic, ["service.py", names[0]], [status]
    )
    assert removed[topic] == {"service.py"}
    (issue,) = errors
    assert issue["path"] == names[0] and "access" in issue["fix"]


def test_branch_history_excludes_a_merge_only_removal(
    topic: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (topic / "merge-only.py").touch()
    git(topic, "add", "--", "merge-only.py")
    git(topic, "commit", "-qm", "add on topic")
    sibling = git(topic, "commit-tree", "main^{tree}", "-p", "main", "-m", "parallel")
    git(topic, "rm", "-q", "--", "merge-only.py")
    merged = git(
        topic,
        "commit-tree",
        git(topic, "write-tree").decode().strip(),
        "-p",
        "HEAD",
        "-p",
        sibling.decode().strip(),
        "-m",
        "merge",
    )
    git(topic, "update-ref", "refs/heads/feature", merged.decode().strip())
    result = _invoke(
        capsys, topic, "land-check", "--strict", "merge-only.py", expected=3
    )
    assert result["actionable_failures"][0]["rule"] == "strict.missing_target"


@pytest.mark.parametrize(
    "case", ["pushed", "unpushed", "ordinary", "linked", "no_line"]
)
def test_strict_submit_finds_removals_reachable_from_head(
    repo: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "src").mkdir()
    (repo / "src/keep.py").write_text("value = 1\n")
    (repo / "src/test_keep.py").write_text("def test_keep():\n    pass\n")
    removed = "src/other.py"
    if case in ("ordinary", "linked"):
        (repo / removed).touch()
    git(repo, "add", "--", "src", "pytest.ini")
    git(repo, "commit", "-qm", "base")
    line = "refs/remotes/origin/main"
    if case != "no_line":
        # Advance only the local tracking ref to model each completed push.
        git(
            repo, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"
        )
        git(repo, "update-ref", line, "HEAD")
        git(repo, "branch", "--set-upstream-to=origin/main", "main")
    checkout = repo
    if case == "linked":
        checkout = repo.parent / "task"
        git(repo, "worktree", "add", "-qb", "feature", str(checkout))
        (checkout / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    if case not in ("ordinary", "linked"):
        (checkout / removed).touch()
        git(checkout, "add", "--", removed)
        git(checkout, "commit", "-qm", "temporary source")
        if case == "pushed":
            git(repo, "update-ref", line, "HEAD")
    git(checkout, "rm", "-q", "--", removed)
    git(checkout, "commit", "-qm", "remove")
    if case == "linked":
        git(repo, "merge", "--ff-only", "-q", "feature")
    if case in ("pushed", "ordinary", "linked"):
        git(repo, "update-ref", line, "HEAD")
    (checkout / "src/keep.py").write_text("value = 2\n")
    git(checkout, "commit", "-qm", "edit", "--", "src/keep.py")
    if case in ("pushed", "ordinary"):
        git(repo, "update-ref", line, "HEAD")
        assert git(repo, "rev-parse", "@{u}") == git(repo, "rev-parse", "HEAD")
    _invoke(
        capsys,
        checkout,
        "work",
        "start",
        "Example",
        "--offline",
        "--files",
        "src/keep.py",
        "--files",
        removed,
        expected=0,
    )
    result = _invoke(
        capsys, checkout, "work", "submit", "--strict", "--no-comment", expected=0
    )
    report = result["land_check"]
    assert report["missing"] == [removed] and report["receipt"]["run_tests"]
    assert set(report["targets"]) == {removed, "src/keep.py"}
    typo = _invoke(
        capsys, checkout, "land-check", "--strict", "src/other.*", expected=3
    )
    (issue,) = typo["actionable_failures"]
    assert issue["rule"] == "strict.missing_target" and issue["path"] == "src/other.*"


@pytest.mark.parametrize("linked", [False, True])
def test_shallow_history_explains_why_removal_is_unknown(
    topic: Path, linked: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    (topic / "older.py").touch()
    git(topic, "add", "--", "older.py")
    git(topic, "commit", "-qm", "add")
    git(topic, "rm", "-q", "--", "older.py")
    git(topic, "commit", "-qm", "remove")
    git(topic, "commit", "--allow-empty", "-qm", "boundary")
    (topic / ".git/shallow").write_bytes(git(topic, "rev-parse", "HEAD"))
    checkout = topic
    if linked:
        checkout = topic.parent / "task"
        git(topic, "worktree", "add", "-qb", "shallow-task", str(checkout))
    assert git(checkout, "rev-parse", "--is-shallow-repository") == b"true\n"
    report = _invoke(capsys, checkout, "land-check", "--strict", "older.py", expected=3)
    (issue,) = report["actionable_failures"]
    assert "shallow" in issue["message"] and "history" in issue["message"]
    assert "fetch" in issue["fix"].lower()


def test_history_timeout_is_not_a_negative_answer(
    topic: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    start = subprocess.Popen
    timed_out: list[subprocess.Popen[Any]] = []

    def launch(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        child = start(cmd, *args, **kwargs)
        if "log" in cmd and "--diff-filter=D" in cmd:
            communicate = child.communicate

            def interrupted(*a: Any, **kw: Any):
                if kw.get("timeout"):
                    timed_out.append(child)
                    raise subprocess.TimeoutExpired(cmd, kw["timeout"])
                return communicate(*a, **kw)

            monkeypatch.setattr(child, "communicate", interrupted)
        return child

    monkeypatch.setattr(subprocess, "Popen", launch)
    result = _invoke(capsys, topic, "land-check", "--strict", "absent.py", expected=3)
    assert len(timed_out) == 1 and timed_out[0].returncode is not None
    (issue,) = result["actionable_failures"]
    assert "Git did not answer in time" in issue["message"]
    assert "retry" in issue["fix"].lower()


def test_signature_output_cannot_hide_a_deletion(
    topic: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import parity

    git(topic, "config", "log.showSignature", "true")
    (topic / "signed.py").touch()
    git(topic, "add", "--", "signed.py")
    git(topic, "commit", "-qm", "add")
    git(topic, "rm", "-q", "--", "signed.py")
    git(topic, "commit", "-qm", "remove")
    read = parity.read

    def signed(root: Path, *args: str, **kwargs: Any) -> bytes:
        answer = read(root, *args, **kwargs)
        if args[0] == "log" and "--no-show-signature" not in args:
            return b"signature report\n" + answer
        return answer

    monkeypatch.setattr(parity, "read", signed)
    assert _invoke(capsys, topic, "land-check", "--strict", "signed.py", expected=0)[
        "ok"
    ]


@pytest.mark.parametrize(
    "layout", ["ordinary", "linked", "submodule", "bare", "separate"]
)
@pytest.mark.parametrize(
    "change", ["unstaged", "staged", "committed", "typo", "shallow"]
)
def test_strict_deletions_across_git_layouts(
    repo: Path, capsys: pytest.CaptureFixture[str], layout: str, change: str
) -> None:
    root = repo.parent
    if layout == "bare":
        store = root / "store.git"
        git(root, "init", "-q", "--bare", str(store))
        repo = root / "task"
        git(store, "worktree", "add", "-q", "--orphan", "-b", "task", str(repo))
    elif layout == "separate":
        git(repo, "init", "-q", "--separate-git-dir", str(root / "store"))
    else:
        git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / "gone.py").touch()
    git(repo, "add", "--", "gone.py")
    git(repo, "commit", "-qm", "base")
    if layout == "linked":
        git(repo, "worktree", "add", "-qb", "task", str(root / "task"))
        repo = root / "task"
    elif layout == "submodule":
        git(root, "init", "-q", "-b", "main")
        (root / ".gitmodules").write_text(
            '[submodule "workspace"]\npath = workspace\nurl = ../workspace\n'
        )
        git(root, "add", "--", ".gitmodules", "workspace")
        git(root, "submodule", "absorbgitdirs", "--", "workspace")
        assert git(repo, "rev-parse", "--show-superproject-working-tree").strip()

    if change == "unstaged":
        (repo / "gone.py").unlink()
    elif change != "typo":
        git(repo, "rm", "-q", "--", "gone.py")
        if change in ("committed", "shallow"):
            git(repo, "commit", "-qm", "remove")
    if change == "shallow":
        common = Path(
            git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            .decode()
            .strip()
        )
        (common / "shallow").write_bytes(git(repo, "rev-parse", "HEAD"))
        result = _invoke(capsys, repo, "land-check", "--strict", "gone.py", expected=3)
        (issue,) = result["actionable_failures"]
        assert "shallow" in issue["message"] and "fetch" in issue["fix"].lower()
    elif change == "typo":
        result = _invoke(capsys, repo, "land-check", "--strict", "gnoe.py", expected=3)
        (issue,) = result["actionable_failures"]
        assert (
            issue["rule"] == "strict.missing_target" and "history" in issue["message"]
        )
    else:
        result = _invoke(capsys, repo, "land-check", "--strict", "gone.py", expected=0)
        assert result["missing"] == ["gone.py"] and result["ok"]


def test_module_inside_linked_checkout_has_independent_identity(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "test@example.org")
    git(repo, "commit", "-qm", "root", "--allow-empty")
    task = repo.parent / "task"
    git(repo, "worktree", "add", "-qb", "feature", str(task))
    module = task / "component"
    git(task, "init", "-q", "-b", "main", str(module))
    git(module, "config", "user.name", "Fixture")
    git(module, "config", "user.email", "test@example.org")
    (module / "service.py").write_text("value = 1\n")
    (module / "test_service.py").write_text("def test_local():\n    pass\n")
    (module / "gone.py").touch()
    (module / "pytest.ini").touch()
    git(module, "add", "--", "service.py", "test_service.py", "gone.py", "pytest.ini")
    git(module, "commit", "-qm", "independent module")
    (task / ".gitmodules").write_text(
        '[submodule "component"]\npath = component\nurl = ../component\n'
    )
    git(task, "add", "--", ".gitmodules", "component")
    git(task, "submodule", "absorbgitdirs", "--", "component")
    git(task, "commit", "-qm", "add module")
    store = Path(os.fsdecode(git(module, "rev-parse", "--absolute-git-dir").strip()))
    slot = Path(os.fsdecode(git(task, "rev-parse", "--absolute-git-dir").strip()))
    assert store == slot / "modules" / module.name
    (store / "info/exclude").write_text(".venv\n")
    (module / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (module / "service.py").write_text("value = 2\n")
    monkeypatch.chdir(module)
    checked = _invoke(capsys, module, "verify", "service.py", expected=0)
    assert checked["receipt"]["run_tests"]
    assert checked["verification_proof"]["grade"] == "exact_tree"
    assert receipts.get_receipt(paths.resolve(), repo, checked["receipt_id"]) is None
    again = _invoke(capsys, module, "verify", "service.py", expected=0)
    assert again["cached"] and again["receipt_id"] == checked["receipt_id"]
    assert radar.canonical_workspace(task) == repo
    assert radar.workspace_id(task) == radar.workspace_id(repo)
    assert radar.canonical_workspace(module) == module
    assert radar.workspace_id(module) != radar.workspace_id(task)
    git(module, "rm", "-q", "--", "gone.py")
    assert _invoke(capsys, module, "land-check", "--strict", "gone.py", expected=0)[
        "ok"
    ]
    git(module, "commit", "-qm", "remove file")
    assert _invoke(capsys, module, "land-check", "--strict", "gone.py", expected=0)[
        "ok"
    ]
    git(module, "commit", "-qm", "edit", "--", "service.py")
    (store / "shallow").write_bytes(git(module, "rev-parse", "HEAD"))
    result = _invoke(
        capsys, module, "land-check", "--strict", "gone.py", "unknown.py", expected=3
    )
    assert len(result["actionable_failures"]) == 2
    assert all("shallow" in issue["message"] for issue in result["actionable_failures"])


def test_separate_git_dir_shallow_lookup_is_batched(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import parity, strict_verification

    store = repo.parent / "store"
    git(repo, "init", "-q", "--separate-git-dir", str(store))
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "test@example.org")
    (repo / "gone.py").touch()
    git(repo, "add", "--", "gone.py")
    git(repo, "commit", "-qm", "base")
    git(repo, "rm", "-q", "--", "gone.py")
    git(repo, "commit", "-qm", "remove")
    (store / "shallow").write_bytes(git(repo, "rev-parse", "HEAD^"))
    status = radar.git_repo_status(repo, repo)
    read = parity.read
    calls: list[str] = []

    def spy(root: Path, *args: str, **kwargs: Any) -> bytes:
        calls.append(args[0])
        return read(root, *args, **kwargs)

    monkeypatch.setattr(parity, "read", spy)
    for count in (0, 1, 1000):
        names = ["gone.py", *[f"missing-{i}.py" for i in range(count)]]
        calls.clear()
        removed, errors = strict_verification.classify_missing(repo, names, [status])
        assert removed[repo] == {"gone.py"}
        assert len(errors) == count and all(
            "shallow" in issue["message"] for issue in errors
        )
        assert calls.count("log") == 1
        assert calls.count("rev-parse") == int(count > 0)


def test_strict_submit_refuses_a_local_pass_missing_a_line_requirement(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "sample@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "service.py").touch()
    (repo / "test_service.py").write_text("def test_local():\n    pass\n")
    (repo / "extra.py").write_text("def test_required():\n    assert False\n")
    policy = repo / ".harness.toml"
    policy.write_text('[verify.mappings]\n"service.py"=["extra.py"]\n')
    git(
        repo,
        "add",
        "--",
        "service.py",
        "test_service.py",
        "extra.py",
        "pytest.ini",
        policy.name,
    )
    git(repo, "commit", "-qm", "require both tests")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "feature")
    policy.write_text("[verify]\n")
    git(repo, "commit", "-qm", "less coverage", "--", policy.name)
    local = _invoke(capsys, repo, "verify", "service.py", expected=0)
    assert local["verification_proof"]["grade"] == "surroundings"
    _work_item(repo, ["service.py"])
    blocked = _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=3)
    assert not blocked["comment_posted"]
    assert "extra.py" in str(blocked["land_check"]["actionable_failures"])
