"""Where nobody can say which `.harness.toml` holds, no command decides or writes by the wrong one.

Two ways into that doubt: a repository beside this one is closed, so its neighbour no longer looks like part of a folder of
repositories, or the `.git` of a linked worktree is empty. Both times another file would speak: here it is full of WRONG."""

import ast
import inspect
import json
import os
import sqlite3
import subprocess
from annotationlib import Format
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import (
    colophon_tickets,
    parity,
    paths,
    proof_plan,
    radar,
    walks,
    watchdog,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.handoff_interval import HandoffPolicy

pytestmark = [
    pytest.mark.usefixtures("isolated_agent_environment"),
    pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything"),
]
RIGHT = """
[leak]
private_names = "block"
[ui]
require_walkthrough = true
[parity]
line = "origin/main"
[work]
project = "RIGHT"
"""
WRONG = """
[leak]
private_names = "allow"
[review]
high_risk_paths = ["WRONG/**"]
[ui]
frontend_repo = "WRONG"
[parity]
line = "origin/WRONG"
[work]
project = "WRONG"
[verify.mappings]
"WRONG.py" = ["tests/test_WRONG.py"]
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


@dataclass
class World:
    product: Path
    here: Path
    """Where the command runs."""
    folder: Path
    """The folder that leaves the doubt."""
    git: str = ""
    """What the `.git` of that folder says when it is in order."""

    @contextmanager
    def before(self) -> Generator[None]:
        """The time before the other repository was there: this one is the workspace, and nothing is in doubt."""
        aside = self.product.parents[1] / "aside"
        self.folder.chmod(0o700)
        self.folder.rename(aside)
        try:
            yield
        finally:
            aside.rename(self.folder)
            self.folder.chmod(0)

    def repair(self) -> None:
        self.folder.chmod(0o700)
        if self.git:
            (self.folder / ".git").write_text(self.git)


@pytest.fixture
def product(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\nname = A\nemail = a@example.invalid\n[init]\ndefaultBranch = main\n"
    )
    monkeypatch.setenv("CODEX_THREAD_ID", "writer")
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", "/nonexistent/x")
    product = tmp_path / "work" / "product"
    for name in ("backend", "frontend"):
        repo = product / name
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "a.py").write_text("NAME = 'Zorblatt'\n")
        git(repo, "init", "-q")
        git(repo, "add", "src/a.py")
        git(repo, "commit", "-qm", "one")
    (product / ".harness.toml").write_text(RIGHT)
    (product / "backend" / ".harness.toml").write_text(WRONG)
    return product


@pytest.fixture(params=["closed", "worktree"])
def world(
    request: pytest.FixtureRequest, product: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[World]:
    here, folder, says = product / "backend", product / "frontend", ""
    if request.param == "worktree":
        here = folder = product.parents[1] / "trees" / "one"
        git(product / "backend", "worktree", "add", "-q", str(here), "-b", "topic")
        (here / ".harness.toml").write_text(WRONG)
        says = (here / ".git").read_text()
        (here / ".git").write_text("")
    else:
        folder.chmod(0)
    monkeypatch.chdir(here)
    yield World(product, here, folder, says)
    folder.chmod(0o700)


@pytest.fixture
def closed(product: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """The first way only, for a command that needs a repository that works."""
    monkeypatch.chdir(product / "backend")
    (product / "frontend").chmod(0)
    yield World(product, product / "backend", product / "frontend")
    (product / "frontend").chmod(0o700)


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = harness_cli.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def recorded() -> dict[str, int]:
    """How many rows each store has, without the counts of what was run."""
    rows: dict[str, int] = {}
    for file in paths.resolve().state.rglob("*.sqlite3"):
        if file.name != "telemetry.sqlite3":
            with sqlite3.connect(f"file:{file}?mode=ro", uri=True) as db:
                for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall():
                    count = db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                    rows[f"{file.name}:{name}"] = count
            db.close()
    return {name: count for name, count in rows.items() if count}


# --- what stops -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("verify src/a.py", id="[verify] verify"),
        pytest.param("land-check src/a.py", id="[verify] [review] land-check"),
        pytest.param("consult src/a.py", id="[review] consult"),
        pytest.param("work start first --offline", id="[work] work start"),
        pytest.param(
            "work start first --offline --project ABC", id="work start --project"
        ),
        pytest.param("work start --work LOCAL-1 --project ABC", id="work start --work"),
        pytest.param("work submit", id="[ui] [land] [parity] work submit"),
        pytest.param("work land", id="[ui] [land] [parity] work land"),
        pytest.param("work done", id="[ui] [land] [parity] work done"),
        pytest.param(
            "ui capture --url http://127.0.0.1:9 --routes /", id="[ui] capture"
        ),
        pytest.param(
            "ui walkthrough --url http://127.0.0.1:9 --routes /",
            id="[ui] [land] walkthrough",
        ),
    ],
)
def test_a_command_that_decides_is_refused(
    world: World, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    before = recorded()
    code, out, err = run(capsys, *command.split())
    name = command.split()[0]
    assert code == 3 and not err
    assert out.startswith(f"{name}: BLOCKED (workspace_policy_unreadable). ")
    assert f"{world.folder} cannot be read, or its .git does not lead to" in out
    assert "Open, repair or remove that folder, then run the command again." in out
    code, out, _ = run(capsys, *command.split(), "--json")
    said = json.loads(out)
    assert code == 3 and said["ok"] is False
    assert said["folder"] == str(world.folder)
    assert recorded() == before


@pytest.mark.parametrize("command", ["verify src/a.py", "candidate status", "gc --fix"])
def test_a_name_that_looks_like_a_secret_is_not_printed(
    product: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """The refusal, and what is only warned about or shown. The folder it lies in is named, so that somebody can find it."""
    secret = product / "password=hunter2999"
    (product / "frontend").rename(secret)
    monkeypatch.chdir(product / "backend")
    secret.chmod(0)
    try:
        said = [
            *run(capsys, *command.split())[1:],
            *run(capsys, *command.split(), "--json")[1:],
            *run(capsys, "doctor", "--workspace", ".")[1:],
            *run(capsys, "work", "status", "--local-only")[1:],
            str(workspace_policy.InDoubt(Path.home() / secret.name)),
        ]
    finally:
        secret.chmod(0o700)
    assert "hunter2999" not in "".join(said)
    assert (
        f"{product}/[not shown: it matches a credential pattern] cannot be" in said[0]
    )


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("land topic", id="[parity] [land] [review] land"),
        pytest.param("land --ff-only --apply", id="[parity] land --ff-only"),
        pytest.param("gc --fix", id="[parity] gc --fix"),
        pytest.param("candidate status", id="[parity] candidate"),
        pytest.param("work config --default-type bug", id="[work] work config"),
        pytest.param("work sync", id="[work] work sync"),
        pytest.param("work verify", id="[verify] work verify"),
        pytest.param("task verify {task}", id="[verify] task verify"),
    ],
)
def test_nothing_is_landed_deleted_or_sent(
    closed: World,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    git(closed.here, "branch", "topic")
    merged = closed.product.parents[1] / "trees" / "merged"
    git(closed.here, "worktree", "add", "-q", str(merged), "-b", "merged")
    begun = "work start begun --offline --project ABC --files src/a.py".split()
    with closed.before():
        assert run(capsys, *begun)[0] == 0
    assert run(capsys, "task", "add", "t", "--files", "src/a.py")[0] == 0
    task = json.loads(run(capsys, "task", "list", "--json")[1])["tasks"][0]["id"]
    if command == "work sync":
        signed_in = colophon_tickets.ColophonStatus(True, True, True)

        def whoami(**_: object) -> colophon_tickets.ColophonStatus:
            return signed_in

        def projects(**_: object) -> list[dict[str, str]]:
            return []

        monkeypatch.setattr(colophon_tickets, "whoami", whoami)
        monkeypatch.setattr(colophon_tickets, "list_projects", projects)
    before, refs = recorded(), git(closed.here, "for-each-ref")
    code, out, _ = run(capsys, *command.format(task=task).split())
    assert code == 3 and f"{closed.folder} cannot be read" in out
    assert recorded() == before and git(closed.here, "for-each-ref") == refs
    assert (merged / "src" / "a.py").is_file()


def test_a_named_project_needs_no_table_where_nothing_is_created(
    closed: World, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, *"work config --json --project ABC".split())
    assert code == 0 and json.loads(out)["settings"]["project_key"] == "ABC", err
    code, out, err = run(capsys, *"work sync --project ABC".split())
    assert "BLOCKED" not in out + err


def test_an_item_is_found_from_the_folder_around(
    closed: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In doubt `backend` is taken for the workspace. An item started then was missing in `product` later."""
    start = "work start first --offline --project ABC".split()
    assert run(capsys, *start)[0] == 3
    closed.repair()
    assert run(capsys, *start)[0] == 0
    for folder in (closed.here, closed.product):
        monkeypatch.chdir(folder)
        shown = json.loads(run(capsys, *"work status --local-only --json".split())[1])
        assert [item["title"] for item in shown["local_items"]] == ["first"]


# --- what goes on -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("verify --unmapped", id="[verify] verify --unmapped"),
        pytest.param("work context src/a.py", id="[verify] [ui] work context"),
        pytest.param("work status --local-only", id="[work] work status"),
        pytest.param("ui routes src/a.py", id="[ui] ui routes"),
        pytest.param("ui specs", id="[ui] ui specs"),
        pytest.param("brief", id="[parity] [handoff] brief"),
        pytest.param("radar", id="[parity] radar"),
        pytest.param("gc", id="[parity] gc"),
        pytest.param("stats", id="[parity] stats"),
        pytest.param("doctor --workspace .", id="[review] [ui] [land] [work] doctor"),
    ],
)
def test_a_command_that_only_shows_says_it_and_goes_on(
    closed: World, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    code, out, err = run(capsys, *command.split())
    assert "BLOCKED" not in out and f"{closed.folder} cannot be read" in out + err
    closed.folder.chmod(0o700)
    assert code == run(capsys, *command.split())[0]


@pytest.mark.parametrize("asked", ["", "--workspace .", "--workspace . --fix"])
def test_doctor_counts_it_and_says_it_once(
    closed: World,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    asked: str,
) -> None:
    """`verify` and `work start` stop for it with the same status. What else there is to say of the workspace stays."""

    def nothing_else(**_: object) -> onboarding.Inspection:
        return onboarding.Inspection()

    monkeypatch.setattr(onboarding, "inspect", nothing_else)
    doctor = ["doctor", *asked.split()]
    code, out, _ = run(capsys, *doctor, "--json")
    checks = json.loads(out)["checks"]
    (line,) = [c for c in checks if str(closed.folder) in c["message"]]
    assert line["code"] == "workspace.policy_in_doubt" and not line["note"]
    assert line["next"] == f"Look at {closed.folder}."
    assert code == json.loads(out)["exit_code"] == 3
    assert f"[you] {closed.folder} cannot be read" in run(capsys, *doctor)[1]
    closed.repair()
    code, out, _ = run(capsys, *doctor, "--json")
    if not asked:
        assert code == 0
    later = {c["code"] for c in json.loads(out)["checks"]}
    assert later - {c["code"] for c in checks} <= {"workspace.policy_shadowed"}


def test_a_close_is_not_foretold(
    closed: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """`work context` shows the item and its contract. Whether it could be closed depends on the table."""
    with closed.before():
        run(
            capsys, *"work start first --offline --project ABC --files src/a.py".split()
        )
    context = json.loads(run(capsys, "work", "context", "--json")[1])
    assert context["active_work"]["title"] == "first"
    assert context["contract"]["decision"] is None
    assert any(
        "Nobody can say whether a close" in gap for gap in context["evidence"]["gaps"]
    )


@pytest.mark.parametrize("name", [".harness.toml", ".harness-work.json"])
def test_a_plain_folder_and_an_older_file_are_no_exception(
    tmp_path: Path, name: str
) -> None:
    """`docs` is in no repository. The file around holds for it as long as one repository shows what `product` is."""
    product, docs = (
        tmp_path / "work" / "product",
        tmp_path / "work" / "product" / "docs",
    )
    docs.mkdir(parents=True)
    repos = [product / "backend", product / "frontend"]
    for repo in repos:
        (repo / ".git").mkdir(parents=True)
    (product / name).write_text(
        RIGHT if name.endswith("toml") else '{"project": "RIGHT"}'
    )
    asked = docs if name.endswith("toml") else repos[0]
    try:
        assert workspace_policy.load_section(asked, "work") == {"project": "RIGHT"}
        for repo in repos if asked == docs else repos[1:]:
            repo.chmod(0)
        assert workspace_policy.doubt(asked) in repos
        with pytest.raises(workspace_policy.InDoubt):
            workspace_policy.load_section(asked, "work")
    finally:
        for repo in repos:
            repo.chmod(0o700)


def _closed_folder(tree: Path) -> None:
    tree.chmod(0)


def _empty_git(tree: Path) -> None:
    (tree / ".git").write_text("")


def _main_gone(tree: Path) -> None:
    main = Path((tree / ".git").read_text().split(": ")[1]).parents[2]
    main.parent.rename(main.parent.with_name("moved"))


@pytest.fixture
def task(product: Path) -> Iterator[Path]:
    """A task folder: a linked worktree, and folders that are in no repository."""
    task = product.parents[1] / "tasks" / "one"
    (task / "docs" / "deep").mkdir(parents=True)
    tree = task / "backend"
    git(product / "backend", "worktree", "add", "-q", str(tree), "-b", "topic")
    yield task
    tree.chmod(0o700)


@pytest.mark.parametrize(
    "broken, clone",
    [
        (_closed_folder, False),
        (_closed_folder, True),
        (_empty_git, False),
        (_empty_git, True),
        (_main_gone, False),
    ],
)
def test_a_folder_beside_a_worktree_that_leads_nowhere(
    task: Path, broken: Callable[[Path], None], clone: bool
) -> None:
    """`docs` has the rules of `product`, and only the worktree beside it says so."""
    asked = [task / "docs", task / "docs" / "deep"]
    for folder in (task, *asked):
        assert workspace_policy.load_section(folder, "work") == {"project": "RIGHT"}
    if clone:
        (task / "tool" / ".git").mkdir(parents=True)
    broken(task / "backend")
    for folder in asked if clone else (task, *asked):
        assert workspace_policy.doubt(folder) == task / "backend"
        with pytest.raises(workspace_policy.InDoubt):
            workspace_policy.load_section(folder, "work")


@pytest.mark.parametrize(
    ("text", "doubt"),
    [
        pytest.param("gitdir: ../.git/modules/one", False, id="copied submodule"),
        pytest.param("gitdir: /nonexistent/one", False, id="separate Git folder"),
        pytest.param("gitdir: /nonexistent/.git/worktrees/x", False, id="other name"),
        pytest.param("gitdir: /nonexistent/one/.git/worktrees/x", True, id="worktree"),
        pytest.param("gitdir:", True, id="leads nowhere"),
        pytest.param("one", True, id="something else"),
        pytest.param("", True, id="empty"),
    ],
)
def test_only_what_could_mark_a_task_folder_leaves_a_plain_folder_in_doubt(
    product: Path, text: str, doubt: bool
) -> None:
    """What was read and leads to something else than a worktree has answered, also if that is gone."""
    one, docs = product.parent / "one", product.parent / "docs"
    one.mkdir()
    docs.mkdir()
    (one / ".git").write_text(text)
    assert workspace_policy.doubt(docs) == (one if doubt else None)


def test_one_repository_of_its_own_shows_what_a_folder_is(product: Path) -> None:
    """The folder that the lookup ends at, with a file of its own or without one, whatever else is in it or around it."""
    around = product.parent
    (product / "docs").mkdir()
    (product / "data").mkdir(mode=0)
    (around / "data").mkdir(mode=0)
    try:
        for asked in (product, product / "docs", product / "backend"):
            assert workspace_policy.doubt(asked) is None
        # A file around it would hold for it, if that is a folder of repositories.
        (around / ".harness.toml").write_text(RIGHT)
        assert workspace_policy.doubt(product) == around / "data"
        (around / ".harness.toml").unlink()
        # Without one that leads on, nobody knows what it is, although the file is there.
        for name in ("backend", "frontend"):
            (product / name / ".git").rename(product / name / "was")
            (product / name / ".git").write_text("")
        for asked in (product, product / "docs"):
            assert workspace_policy.doubt(asked) == product / "backend"
        for name in ("backend", "frontend"):
            (product / name / ".git").unlink()
            (product / name / "was").rename(product / name / ".git")
        (product / ".harness.toml").unlink()
        assert workspace_policy.doubt(product) is None
        # `docs` says nothing for itself. Each folder above it was asked.
        assert workspace_policy.doubt(product / "docs") == product / "data"
    finally:
        (product / "data").chmod(0o700)
        (around / "data").chmod(0o700)


def test_a_worktree_of_something_else_that_is_gone_is_no_doubt(product: Path) -> None:
    """It was read, and it says that this is no task folder: there a worktree has the name of its main checkout."""
    old = product.parent / "old"
    old.mkdir()
    (old / ".git").write_text("gitdir: /nonexistent/backend/.git/worktrees/old\n")
    (product.parent / "docs").mkdir()
    assert workspace_policy.doubt(product.parent / "docs") is None


def test_a_file_that_never_holds_leaves_no_doubt(tmp_path: Path) -> None:
    """The lookup ends at the home folder. What is closed in there says nothing about a plain folder below it."""
    home = tmp_path / "home"
    (home / "notes").mkdir(parents=True)
    (home / ".harness.toml").write_text(RIGHT)
    (home / "closed").mkdir(mode=0)
    try:
        assert workspace_policy.doubt(home / "notes") is None
        assert workspace_policy.location(home / "notes").path is None
    finally:
        (home / "closed").chmod(0o700)


@pytest.mark.parametrize("event", ["SessionStart", "PostToolUse"])
def test_no_hook_stops(world: World, event: str) -> None:
    config = paths.resolve()
    data = {"hook_event_name": event, "session_id": "writer", "cwd": str(world.here)}
    said = radar.context(event, data, config.state, config=config)
    if event == "SessionStart" and world.folder != world.here:
        assert said and f"{world.folder} cannot be read" in said
    actor = radar.current_actor()
    assert isinstance(
        watchdog.record_observation(config, world.here, actor, kind="start"), str
    )
    assert watchdog.handoff_policy(world.here) == HandoffPolicy()


def test_private_names_are_checked_and_the_reason_is_told(
    closed: World, capsys: pytest.CaptureFixture[str]
) -> None:
    listed = Path.home() / ".config" / "agent-harness" / "leak-denylist.txt"
    listed.parent.mkdir(parents=True)
    listed.write_text("Zorblatt\n")
    code, out, err = run(capsys, "leak", "scan", "--tree")
    assert code != 0 and "src/a.py" in out + err
    assert f"private names are checked as with block: {closed.folder} leaves it" in err
    # The file of the repository would allow them, and it does where it is the one that holds.
    (closed.product / ".harness.toml").unlink()
    assert run(capsys, "leak", "scan", "--tree")[0] == 0


# --- the rule: strict, unless somebody says that they only show -------------------------------------------------------


SOURCES = Path(harness_cli.__file__).parents[4]
POLICY = "workspace_policy"
NAMES = {".harness.toml", ".harness-review.json", ".harness-work.json", "config.toml"}
type Name = tuple[str, str]


@dataclass
class Function:
    module: str
    qualname: str
    node: ast.FunctionDef | ast.AsyncFunctionDef
    imports: dict[str, Name]

    def unless_asked(self) -> Iterator[ast.AST]:
        """What it does for whoever does not ask it to write: all but what is under `if write:`.

        That needs a keyword of its own that is False until somebody gives it. Whoever does is a writer."""
        given = self.node.args
        asks = any(
            one.arg == "write" and isinstance(at, ast.Constant) and at.value is False
            for one, at in zip(given.kwonlyargs, given.kw_defaults, strict=True)
        )
        pending: list[ast.AST] = [self.node]
        while pending:
            node = pending.pop()
            yield node
            if asks and isinstance(node, ast.If) and ast.unparse(node.test) == "write":
                pending += node.orelse
            else:
                pending += ast.iter_child_nodes(node)

    def used(self, within: Iterable[ast.AST] | None = None) -> Iterator[Name]:
        """Every function of the harness that the source names, by module and name."""
        for node in ast.walk(self.node) if within is None else within:
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id in self.imports:
                    yield self.imports[node.value.id][1], node.attr
            elif isinstance(node, ast.Name):
                module, name = self.imports.get(node.id, (self.module, node.id))
                yield module.rpartition(".")[2], name


@pytest.fixture(scope="module")
def functions() -> dict[Name, Function]:
    found: dict[Name, Function] = {}
    for file in sorted(SOURCES.glob("packages/*/src/**/*.py")):
        module = ".".join(file.relative_to(SOURCES).parts[3:]).removesuffix(".py")
        tree = ast.parse(file.read_text())
        imports = {
            alias.asname or alias.name: (node.module or "", alias.name)
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        for owner in (
            tree,
            *(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)),
        ):
            prefix = f"{owner.name}." if isinstance(owner, ast.ClassDef) else ""
            for node in owner.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key = module.rpartition(".")[2], prefix + node.name
                    found[key] = Function(module, prefix + node.name, node, imports)
    return found


def signature(call: Callable[..., object]) -> dict[str, inspect.Parameter]:
    """Its parameters, with the annotations as they are written."""
    return {**inspect.signature(call, annotation_format=Format.STRING).parameters}


def ways() -> dict[str, Callable[..., object]]:
    """Whatever this module tells about a workspace, found in the module."""
    return {
        name: value
        for name, value in vars(workspace_policy).items()
        if inspect.isfunction(value)
        and value.__module__ == workspace_policy.__name__
        and not name.startswith("_")
        and next(iter(signature(value)), "") == "workspace"
    }


def filled(call: Callable[..., Any], world: World, **known: object) -> object:
    """Call it with something for each argument that it has to have."""
    by_type: dict[str, object] = {
        "Path": world.here,
        "HarnessPaths": paths.resolve(),
        "Actor": radar.current_actor(),
        "str": "x",
        "Purpose": "inspect",
        "Sequence": [world.here],
        "list": [],
        "Collection": ["x"],
        "Call": walks.Call(
            *(paths.resolve(), world.here, world.here, "a-walk"),
            check=True,
            say=lambda _: None,
        ),
    }
    given: dict[str, object] = {}
    for name, wanted in signature(call).items():
        if wanted.default is inspect.Parameter.empty and wanted.kind not in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            kind = (
                str(wanted.annotation)
                .removesuffix(" | None")
                .partition("[")[0]
                .rpartition(".")[2]
            )
            if name in known:
                given[name] = known[name]
            elif kind in by_type:
                given[name] = by_type[kind]
            else:  # a class of its own module that needs nothing
                given[name] = getattr(import_module(call.__module__), kind)()
    return call(**given)


def answer(call: Callable[[], object]) -> object:
    try:
        return call()
    except HarnessError as refusal:
        return refusal


def test_every_way_to_the_rules_refuses(world: World) -> None:
    found = ways()
    assert {"location", "load_section", "landing_profiles"} <= found.keys()
    for name, call in found.items():
        for table in sorted(workspace_policy.TABLES - workspace_policy.ANSWERED):
            said = answer(lambda c=call, t=table: filled(c, world, name=t, table=t))
            # Refused. Or it is no rule: a word about the file, the folder that leaves the doubt, or a plain no. Nothing at
            # all is a rule too: it says that there are no settings.
            assert (
                isinstance(said, (workspace_policy.InDoubt, str))
                or said is False
                or said == world.folder
            ), (name, table, said)


def only_answered(function: Function) -> bool:
    """Whether it asks for no other tables than those that have an answer of their own in doubt."""
    tables = {
        argument.value
        for node in ast.walk(function.node)
        if isinstance(node, ast.Call)
        for argument in node.args
        if isinstance(argument, ast.Constant)
        and argument.value in workspace_policy.TABLES
    }
    asked = {name for module, name in function.used() if module == POLICY}
    named = asked <= {"load_section"} and bool(tables)
    return (named or "allow_private_names" in asked) and (
        tables <= workspace_policy.ANSWERED
    )


def test_no_reader_gives_the_rules_of_the_wrong_file(
    world: World, functions: dict[Name, Function]
) -> None:
    """Whoever asks this module directly is found in the sources and called. Nobody keeps a list of them. In doubt none of
    them says what the wrong file says, and none says what it says where there are no settings at all."""
    asked = {(POLICY, name) for name in ways()} - {(POLICY, "validate")}

    def ask(function: Function) -> object:
        owner: Any = import_module(function.module)
        *classes, name = function.qualname.split(".")
        for part in classes:
            owner = getattr(owner, part)()
        return answer(lambda: filled(getattr(owner, name), world))

    said = {
        key: ask(function)
        for key, function in functions.items()
        if key[0] != POLICY
        and asked & set(function.used())
        # Those say so. What that means is held below.
        and (POLICY, "only_shows") not in set(function.used())
        # A command. Those are run above.
        and not function.module.startswith("harness_cli.")
        # The inner halves of `walks.publish`. It has asked for a setting before it takes the walk that they get.
        and key not in {("walks", "_run"), ("walks", "_screen")}
    }
    assert {
        ("consult", "load_policy"),
        ("verify_policy", "load"),
        ("ui_proof", "load_ui_policy"),
        ("parity", "policy"),
        ("colophon_tickets", "read_workspace_config"),
    } <= said.keys()
    world.repair()
    for file in (world.product, world.product / "backend", world.here):
        (file / ".harness.toml").unlink(missing_ok=True)
    assert workspace_policy.doubt(world.here) is None
    for key, told in said.items():
        assert "WRONG" not in repr(told), key
        if not only_answered(functions[key]):
            assert repr(told) != repr(ask(functions[key])), key


def test_nobody_reads_the_file_past_the_lookup(functions: dict[Name, Function]) -> None:
    """Whoever names the file and takes it apart gets it from this module, or from a commit."""
    readers = {"tomllib.load", "tomllib.loads", "json.load", "json.loads"}
    past = [
        key
        for key, function in functions.items()
        if key[0] != POLICY
        # Codex calls its own file by one of these names.
        and key != ("codex", "of_a_copy")
        and any(
            isinstance(node, ast.Constant) and node.value in NAMES
            for node in ast.walk(function.node)
        )
        and any(
            isinstance(node, ast.Call) and ast.unparse(node.func) in readers
            for node in ast.walk(function.node)
        )
        and ("parity", "read") not in set(function.used())
    ]
    assert past == []


def writers_shown(
    functions: dict[Name, Function],
) -> tuple[set[str], list[tuple[Name, str]]]:
    """Each place that says it only shows, and what is reached from there and writes.

    The sources are followed as far as they go. A cache is no record. Asking somebody to write is writing, also where
    only a run can say whether it is asked. Handing on what one was asked oneself is not: whoever asked is found."""
    pending: list[tuple[Name, str]] = []
    for key, function in functions.items():
        decorated = [ast.unparse(d) for d in function.node.decorator_list]
        if f"{POLICY}.only_shows()" in decorated:
            pending.append((key, function.qualname))
        for node in ast.walk(function.node):
            if isinstance(node, ast.With) and any(
                "only_shows()" in ast.unparse(item) for item in node.items
            ):
                for body in node.body:
                    used = function.used(ast.walk(body))
                    pending += [(name, key[1]) for name in used]
    starts = {start for _, start in pending}
    seen: set[Name] = set()
    writers: list[tuple[Name, str]] = []
    while pending:
        key, start = pending.pop()
        if key in seen or key not in functions:
            continue
        seen.add(key)
        function = functions[key]
        writes = any(
            isinstance(node, ast.keyword)
            and node.arg == "write"
            and ast.unparse(node.value) not in ("False", "write")
            for node in function.unless_asked()
        )
        if writes and "cache" not in key[1]:
            writers.append((key, start))
        pending += [(name, start) for name in function.used(function.unless_asked())]
    return starts, writers


def test_whoever_only_shows_records_nothing(functions: dict[Name, Function]) -> None:
    starts, writers = writers_shown(functions)
    assert len(starts) >= 5
    assert writers == []


@pytest.mark.parametrize(
    ("does", "writes"),
    [
        ("receipts.open_db(config, ws)", False),
        ("receipts.open_db(config, ws, write=True)", True),
        ("receipts.open_db(config, ws, write=bool(ws))", True),
        ("receipts.recorded_against(config, ws, [])", True),
        ("work.without_certificates(config, ws, [])", True),
    ],
)
def test_a_page_that_writes_is_found(
    functions: dict[Name, Function], does: str, writes: bool
) -> None:
    source = f"@{POLICY}.only_shows()\ndef page(config, ws):\n    {does}\n"
    (node,) = ast.parse(source).body
    assert isinstance(node, ast.FunctionDef)
    imports = {name: ("harness_core", name) for name in ("receipts", "work")}
    page = {("page", "page"): Function("page", "page", node, imports)}
    _, writers = writers_shown(page | functions)
    assert [start for _, start in writers] == ["page"] * writes


# --- what it costs ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("count", [3, 40])
@pytest.mark.parametrize("around", ["none", "holds", "worktrees", "worktrees, no file"])
def test_repositories_are_read_only_where_the_file_around_does_not_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, around: str, count: int
) -> None:
    folder = tmp_path / "group"
    main = folder / "r0"
    (main / ".git").mkdir(parents=True)
    for number in range(1, count):
        repo = folder / f"r{number}"
        if "worktrees" in around:
            known = main / ".git" / "worktrees" / repo.name
            known.mkdir(parents=True)
            repo.mkdir()
            (repo / ".git").write_text(f"gitdir: {known}\n")
        else:
            (repo / ".git").mkdir(parents=True)
    if "no" not in around:
        (folder / ".harness.toml").write_text(RIGHT)
    asked: list[Path] = []
    real = radar.repo_owner

    def leads_on(repo: Path) -> None:
        asked.append(repo)
        assert real(repo)

    monkeypatch.setattr(workspace_policy, "_leads_on", leads_on)
    with workspace_policy.command_scope():
        for _ in range(3):
            assert workspace_policy.doubt(main) is None
    others = {repo for repo in asked if repo != main}
    assert len(others) == (count - 1 if around == "worktrees" else 0)
    assert len(asked) == (1 + count if around == "worktrees" else 1)


@pytest.mark.parametrize("count", [3, 40])
def test_one_lookup_lists_a_folder_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """What a plain folder is, is asked of the repositories that the lookup has read already."""
    for number in range(count):
        (tmp_path / "a" / "b" / f"r{number}" / ".git").mkdir(parents=True)
    (tmp_path / "a" / "b" / "docs").mkdir()
    listed: list[Path] = []

    def counted(real: Callable[[Path], object]) -> Callable[[Path], object]:
        def ask(where: Path) -> object:
            listed.append(Path(where))
            return real(where)

        return ask

    monkeypatch.setattr(os, "scandir", counted(os.scandir))
    monkeypatch.setattr(os, "listdir", counted(os.listdir))
    assert workspace_policy.doubt(tmp_path / "a" / "b" / "docs") is None
    assert tmp_path / "a" / "b" in listed
    assert len(listed) == len(set(listed))


def test_the_proof_check_knows_no_settings(world: World) -> None:
    repo = world.here
    (approved,) = proof_plan.approved_settings(repo, [repo]).values()
    assert approved.issue == "unknown" and approved.policy is None


def test_the_leftovers_are_a_config_error(closed: World) -> None:
    """Cleaning up and landing already stop at those."""
    seen = parity.leftovers_snapshot(paths.resolve(), closed.here)
    codes = [issue["code"] for issue in seen["issues"]]
    assert "workspace_policy_unreadable" in codes
    assert parity.is_config_error("workspace_policy_unreadable")
    # Also where they are only shown: what may be removed is no advice from the wrong file.
    with workspace_policy.only_shows(), pytest.raises(workspace_policy.InDoubt):
        parity.policy(closed.here)
