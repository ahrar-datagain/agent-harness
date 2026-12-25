"""What is left of a clash: marks in a committed file, and Git's own memory of answers. All of it with the real Git."""

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import clash_left, landings, paths, radar, sensors
from harness_core.leak import repository

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

A, B, C = "<" * 7, "=" * 7, ">" * 7
OPEN = f"drill\n{A} HEAD\nlathe\n{B}\nmill\n{C} topic\n"
RULE = "arch.conflict_marks"


def git(repo: Path, *args: str, ok: bool = True) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=20
    )
    assert not ok or not done.returncode, done.stderr
    return done.stdout.strip()


def commit(repo: Path, files: dict[str, str | bytes]) -> str:
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(
            content if isinstance(content, bytes) else content.encode()
        )
    git(repo, "add", "--", *files)
    git(repo, "commit", "-qm", "more")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in [one for one in os.environ if one.startswith("GIT_")]:
        monkeypatch.delenv(name)
    # Whether this version has the candidate switched on or not.
    monkeypatch.setattr(landings, "CANDIDATE_READY", True)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    root = tmp_path / "shop"
    root.mkdir()
    git(root, "init", "-qb", "main")
    git(root, "config", "user.name", "Writer")
    git(root, "config", "user.email", "writer@example.test")
    commit(root, {"tools.txt": "drill\n", "app.py": "x = 1\n"})
    git(root, "remote", "add", "origin", str(root))
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


def branch(repo: Path, name: str, files: dict[str, str | bytes]) -> str:
    git(repo, "switch", "-qc", name, "main")
    made = commit(repo, files)
    git(repo, "switch", "-q", "main")
    return made


def ask(
    cap: pytest.CaptureFixture[str], repo: Path, *args: str
) -> tuple[int, dict[str, Any]]:
    code = harness_cli.main([*args, "--workspace", str(repo), "--json"])
    said: dict[str, Any] = json.loads(cap.readouterr().out)
    return code, said


@pytest.mark.parametrize(
    ("content", "lines"),
    [
        (OPEN, [2]),
        (OPEN.replace("\n", "\r\n"), [2]),
        (OPEN + OPEN, [2, 8]),
        (f"{A}\n{B}\n{C}", [1]),
        (f"{A} a\n1\n{'|' * 7} base\n0\n{B}\n2\n{C} b\n", [1]),
        (f"{A} a\n{A} b\n{B}\n{C} c\n", [2]),  # The inner one is a whole clash.
        (f"Title\n{B}\ntext\n", []),
        (f"{A} only the beginning\n", []),
        (f"{A} without its end\n{B}\n", []),
        (f"{C} x\n{B}\n{A} y\n", []),
        (f" {A} a\n {B}\n {C} b\n", []),
        (f"{A}< a\n{B}=\n{C}> b\n", []),
        ("\0" + OPEN, []),
        ("", []),
    ],
)
def test_only_all_three_marks_in_their_order_are_a_clash(
    content: str, lines: list[int]
) -> None:
    assert [line for line, _ in clash_left.clashes(content.encode())] == lines


def other(n: int) -> str:
    return OPEN.replace("mill", f"mill {n}")


def test_a_commit_answers_for_what_it_brings_and_for_nothing_else(repo: Path) -> None:
    before = commit(
        repo,
        {
            "old.txt": other(1),
            "two.txt": other(2),
            "moved.txt": other(3),
            "swap.txt": other(4),
            "half.txt": f"{A} HEAD\n",
        },
    )
    git(repo, "mv", "moved.txt", "there.txt")
    after = commit(
        repo,
        {
            "old.txt": "more above\n" + other(1),
            "again.txt": other(3),
            "two.txt": other(5) + "between\n" + other(2),
            "swap.txt": "x\n" + other(6).replace("topic", "a1b2c3 (more)"),
            "half.txt": f"{A} HEAD\n{B}\n{C} topic\n",
            "a name with ü and\nline.sql": other(7),
            "picture.png": b"\0" + OPEN.encode(),
            "list.json": "[\n" + other(8) + "]\n",
            "heading.md": f"Title\n{B}\n",
        },
    )
    assert sorted(clash_left.brought(repo, before, after)) == [
        ("a name with ü and\nline.sql", 2),
        ("half.txt", 1),
        ("list.json", 3),
        ("swap.txt", 3),  # The old clash is solved and a new one is open.
        ("there.txt", 2),  # The old one is there twice now.
        ("two.txt", 2),  # The new one stands above the old one.
    ]
    assert clash_left.brought(repo, after, before + "^") == []
    assert clash_left.brought(repo, after, after) == []


def test_a_submodule_that_became_a_file_is_a_file(repo: Path) -> None:
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},part")
    git(repo, "commit", "-qm", "a part")
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "rm", "-q", "--cached", "part")
    after = commit(repo, {"part": OPEN})
    assert clash_left.brought(repo, before, after) == [("part", 2)]


def test_a_thousand_files_are_as_many_questions_as_one(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = git(repo, "rev-parse", "HEAD")
    one = commit(repo, {"d/0.txt": OPEN})
    many = commit(repo, {f"d/{n}.txt": OPEN for n in range(1000)})
    real, asked = repository.git, list[str]()

    def counted(cwd: Path, *args: str, **more: Any) -> bytes:
        asked.append(args[0])
        return real(cwd, *args, **more)

    monkeypatch.setattr(clash_left, "git", counted)
    assert len(clash_left.brought(repo, before, one)) == 1
    first = asked.copy()
    asked.clear()
    assert len(clash_left.brought(repo, before, many)) == 1000
    assert asked == first == ["diff-tree", "cat-file"]


def test_the_check_of_named_files_finds_new_marks_in_any_kind_of_file(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit(repo, {"old.txt": OPEN})
    for name, content in {
        "old.txt": OPEN + "more\n",
        "tools.txt": OPEN,
        "app.py": f"{A} HEAD\nx = 2\n{B}\nx = 3\n{C} topic\n",
        "latin.csv": OPEN.replace("mill", "m\xfchle"),
    }.items():
        (repo / name).write_bytes(content.encode("latin-1"))
    names = ("old.txt", "tools.txt", "latin.csv", "app.py")
    expected = {("tools.txt", 2), ("latin.csv", 2)}
    code, said = ask(capsys, repo, "land-check", *names[:3])
    found = {(f["path"], f["line"]) for f in said["sensor_findings"]}
    assert code and found == expected and not said["comparison_errors"], said
    # Python can't be read with marks in it, and Ruff says that beside this.
    code, said = ask(capsys, repo, "land-check", *names)
    found = {(f["path"], f["line"]) for f in said["sensor_findings"]}
    assert code and found == expected | {("app.py", 1)}, said
    # Solving the old one does not pay for a new one, and the line is that of the new one.
    (repo / "old.txt").write_text(other(1) + "x\n")
    code, said = ask(capsys, repo, "land-check", "old.txt")
    assert code and [f["line"] for f in said["sensor_findings"]] == [2]
    (repo / "old.txt").write_text(other(1) + OPEN)
    code, said = ask(capsys, repo, "land-check", "old.txt")
    assert code and [f["line"] for f in said["sensor_findings"]] == [2]
    # `harness sensors` compares with nothing, so there the old ones are named too.
    code, said = ask(capsys, repo, "sensors", *names)
    assert code and len(said["findings"]) == 5


def test_a_landing_and_a_hand_in_refuse_a_branch_with_marks(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    branch(repo, "bad", {"list.json": OPEN, "app.py": OPEN})
    branch(repo, "good", {"other.txt": "fine\n"})
    code, said = ask(capsys, repo, "land", "bad", "--into", "main")
    marked = [(f["path"], f["line"], f["rule"]) for f in said["sensor_findings"]]
    assert code and marked == [("app.py", 2, RULE), ("list.json", 2, RULE)]
    assert said["verdict"] == "BLOCKED"
    for action in ("preview", "accept"):
        more = ("--owner", "writer") if action == "accept" else ()
        code, said = ask(
            capsys, repo, "candidate", action, "tax", "--source", "bad", *more
        )
        assert code == 3 and said["code"] == "candidate_clash_left"
        assert "app.py:2, list.json:2" in said["message"]
    code, said = ask(
        capsys,
        repo,
        *("candidate", "accept", "tax", "--owner", "w", "--source"),
        "good",
    )
    assert code == 0, said


def test_marks_that_belong_there_can_be_named(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    allow = json.dumps({"ignore_globs": ["samples/*"]})
    commit(repo, {sensors.CONFIG: allow})
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    branch(repo, "data", {"samples/clash.txt": OPEN})
    assert not ask(capsys, repo, "land", "data", "--into", "main")[1]["sensor_findings"]
    way = ("candidate", "accept", "data", "--owner", "w", "--source", "data")
    assert ask(capsys, repo, *way)[0] == 0


def test_the_folder_around_several_repositories_can_name_them_too(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    around = tmp_path / "around"
    around.mkdir()
    api = repo.rename(around / "api")
    git(api, "remote", "set-url", "origin", str(api))
    branch(api, "data", {"samples/clash.txt": OPEN})
    way = ("candidate", "preview", "data", "--source", "api=data")
    land = ("land", "data", "--repo", "api", "--into", "main")
    assert ask(capsys, around, *way)[1]["code"] == "candidate_clash_left"
    assert ask(capsys, around, *land)[1]["sensor_findings"]
    allow = json.dumps({"ignore_globs": ["api/samples/*"]})
    (around / sensors.CONFIG).write_text(allow)
    code, said = ask(capsys, around, *way)
    assert code == 0, said
    assert not ask(capsys, around, *land)[1]["sensor_findings"]


def test_a_migration_that_is_chained_again_hides_no_clash_and_adds_none(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def revision(name: str, down: str) -> dict[str, str | bytes]:
        text = f"revision = '{name}'\ndown_revision = {down}\n"
        return {f"alembic/versions/{name}.py": text}

    apart = "far\n" * 30
    commit(repo, {**revision("001", "None"), "gone.txt": OPEN, "shared.txt": apart})
    branch(repo, "bad", {**revision("002b", "'001'"), "shared.txt": apart + other(1)})
    branch(repo, "good", revision("002c", "'001'"))
    commit(repo, {**revision("002a", "'001'"), "gone.txt": "solved\n"})
    commit(repo, {"shared.txt": OPEN + apart})
    for name, marked in (("bad", [("shared.txt", 38)]), ("good", [])):
        said = ask(capsys, repo, "land", name, "--into", "main")[1]
        assert said["migrations"]["rechain_needed"], said
        left = [f for f in said["sensor_findings"] if f["rule"] == RULE]
        assert [(f["path"], f["line"]) for f in left] == marked, name


def test_git_fills_in_by_itself_only_where_the_folder_is_and_that_is_said(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    branch(repo, "one", {"tools.txt": "lathe\n"})
    commit(repo, {"tools.txt": "mill\n"})

    def again() -> str:
        git(repo, "merge", "one", ok=False)
        text = (repo / "tools.txt").read_text()
        git(repo, "merge", "--abort")
        return text

    assert A in again() and not clash_left.memory(repo)
    (repo / ".git/rr-cache").mkdir()
    git(repo, "merge", "one", ok=False)
    commit(repo, {"tools.txt": "lathe\nmill\n"})
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    # This is what the line is about: solved, and no mark left that a script could find.
    assert again() == "lathe\nmill\n"
    with monkeypatch.context() as patch:
        patch.setattr(clash_left, "git", None)
        plain = tmp_path / "plain"
        git(repo, "clone", "-q", str(repo), str(plain))
        assert not clash_left.memory(plain), "Git is asked only where the folder is."
    side = tmp_path / "side"
    git(repo, "worktree", "add", "-q", "--detach", str(side))
    said = clash_left.memory(repo)
    assert "nobody has set that" in said and clash_left.memory(side)
    assert "nobody has set that" in "".join(
        ask(capsys, repo, "radar", "status")[1]["clash_memories"]
    )
    for command in (("radar", "status"), ("brief",)):
        harness_cli.main([*command, "--workspace", str(repo)])
        assert said in capsys.readouterr().out, command
    doctor = ask(capsys, repo, "doctor")[1]["checks"]
    named = [c for c in doctor if c["code"] == "workspace.clash_memory"]
    assert len(named) == 1 and named[0]["message"] == said
    off = shlex.split(said.split("`")[1])
    assert off[-3:] == ["config", "rerere.enabled", "false"]
    subprocess.run(off, check=True, timeout=20)
    assert not clash_left.memory(repo) and not clash_left.memory(side)
    assert A in again()
    git(repo, "config", "rerere.enabled", "true")
    assert not clash_left.memory(repo), "Somebody has decided it."


def test_who_is_still_solving_is_not_told_after_each_save(repo: Path) -> None:
    (repo / "app.py").write_text(OPEN)
    assert [f.rule for f in sensors.scan_paths(repo, ["app.py"])] == [RULE]
    actor = radar.Actor("codex", "lead", True)
    (repo / "land.sh").write_text("git add -A\n")
    said, clean, _ = radar._scan_post_edit_whispers(  # pyright: ignore[reportPrivateUsage]
        paths.resolve(), repo, actor, ["app.py", "land.sh"]
    )
    assert clean == ["app.py"] and "arch.broad_git_stage" in said and RULE not in said
