"""What a project has, by the names of its files, and what each part of the harness needs of it. Here and nowhere else.

`HAS` says by which names of files a project is known to have something. `NEEDS` has one line for each part that works in projects:
without what stands there the part does nothing, says nothing and costs nothing. The listener starts no part that has no line here
(docs/needs.md).

`ways` finds how a project is tested, checked and built: from what the project itself calls so, else from what its tools are always
started with, else from what its server runs. Nothing of that is started here.

What nobody has looked at is never taken for a no: a part then does what it does where nobody can say what a project has."""

import functools
import itertools
import json
import os
import re
import shutil
import stat
import time
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import screen
from harness_core.errors import HarnessError

type Files = Mapping[Path, tuple[str, ...]]
"""Each repository of a project, or the folder itself if it is in none, with the names of all its files."""
UNSEEN: Final = "…"
"""It stands among the names where that list isn't whole."""

# ---- What a project has ------------------------------------------------------------------------------------------------

OTHERS: Final = {
    ending: language
    for language, endings in {
        **{"Go": "go", "Rust": "rs", "Java": "java", "Kotlin": "kt kts", "Swift": "swift", "Scala": "scala sc", "Groovy": "groovy"},
        **{"C": "c h", "C++": "cc cpp cxx hh hpp hxx", "C#": "cs cshtml razor", "F#": "fs fsx", "Visual Basic": "vb", "Objective-C": "m mm"},
        **{"Ruby": "rb erb", "PHP": "php", "Perl": "pl pm", "Lua": "lua", "Elixir": "ex exs heex", "Erlang": "erl hrl", "Crystal": "cr"},
        **{"Dart": "dart", "Vue": "vue", "Svelte": "svelte", "Astro": "astro", "Elm": "elm", "CoffeeScript": "coffee", "Solidity": "sol"},
        **{"Haskell": "hs", "OCaml": "ml mli", "Clojure": "clj cljs cljc", "Lisp": "lisp el scm rkt", "Nim": "nim", "Zig": "zig", "D": "d"},
        **{"R": "r", "Julia": "jl", "Jupyter": "ipynb", "Fortran": "f f90 f95 for", "COBOL": "cbl cob cpy", "Pascal": "pas dpr", "Ada": "adb ads"},
        **{"shell": "sh bash zsh fish", "PowerShell": "ps1 psm1", "SQL": "sql pls plsql", "Apex": "cls trigger", "ABAP": "abap"},
        **{"Verilog": "sv svh", "VHDL": "vhd vhdl", "Terraform": "tf", "GDScript": "gd", "assembler": "asm s"},
    }.items()
    for ending in endings.split()
}  # fmt: skip
"""Languages that nobody reads here, by the ending of their files. One that is missing counts as no program at all, and then the few
scripts beside it would be taken for the whole."""
_READ: Final = r"\.(?:pyi?|[mc]?[jt]sx?)$"

HAS: Final[Mapping[str, tuple[str, re.Pattern[str]]]] = {
    "code that is read": ("Python, TypeScript or JavaScript", re.compile(_READ, re.I)),
    "a program": (
        "a program",
        re.compile(rf"{_READ}|\.(?:{'|'.join(OTHERS)})$", re.I),
    ),  # fmt: skip
    "alembic": (
        "migrations of Alembic",
        re.compile(
            r"(?:^|/)(?:alembic|migrations)/versions/[^/]+\.py$|(?:^|/)alembic(?:\.ini)?$"
        ),
    ),  # fmt: skip
    "other migrations": (
        "migrations of another kind",
        # Their number or date stands in the name of the file, or of its folder.
        re.compile(
            r"(?:^|/)(?:migrations?|migrate)/(?!versions/)(?:[^/]+/)?[a-zV]*\d[^/]*(?:/[^/]+)?\.(?:py|rb|sql|[jt]s|php|exs?|go|java|kt|cs)$"
        ),  # fmt: skip
    ),
}
"""What a person calls it, and the names of files that show it."""

NOTHING: Final[tuple[str, ...]] = ()
NEEDS: Final[Mapping[str, tuple[str, ...]]] = {
    # What the listener says between the steps of an agent.
    "migrations": ("alembic",),
    "where": ("code that is read",),
    # In another language it says in one line that there is no map, and where to look.
    "picture": ("a program",),
    "drawn": ("a program",),
    # These look at a file that was just changed, or at what somebody has written down about it, and never at the project.
    "same file": NOTHING,
    "rules": NOTHING,
    "faults": NOTHING,
    "scale": NOTHING,
    # Only in projects that `host.toml` names.
    "checks": NOTHING,
    # Of T3, of this machine or of the conversation, in whichever folder.
    **dict.fromkeys(
        "began begins clock commands commits compact dear improve kept known leads leftovers lessons notices others packet places reader"
        " released sent starts tickets unheard unread waiting".split(),
        NOTHING,
    ),
    "turn ended": NOTHING,
    # What somebody calls.
    "harness where": ("code that is read",),
    "harness reach": ("code that is read",),
    "harness migration": ("alembic",),
    # The programs that `verify-changed` starts. One of this machine says nothing about a project that doesn't use it.
    "ruff": ("uses ruff",),
    # Without that file at the top it would look at everything there is, for minutes.
    "pyright": ("uses pyright with pyproject.toml",),
    "eslint": ("uses eslint",),
    "oxlint": ("uses oxlint",),
}
"""One line for each part: what a project has to have for it, one of these is enough. `NOTHING` if it asks for nothing of the project,
and `uses NAME` if the project has to name that program itself, with a file at its top where one is named here."""
_USES: Final = re.compile(r"uses (\S+)(?: with (\S+))?")

_WORDS: Final = re.compile(r"[\s\"'`=:();|&\\]+")
_KEPT_S: Final = 600
ONE_PROJECT: Final = 12
"""More repositories than this in one folder are no single project."""
_WALKED: Final = 4_000
"""So many files are looked at where no Git has a list of them."""
_kept: Final[dict[Path, tuple[float, frozenset[str]]]] = {}


def _walk(root: Path) -> Iterator[str]:
    """The files of a folder that is in no repository. What hides or was brought by a program doesn't count."""
    seen = 0
    for at, dirs, names in os.walk(root):
        dirs[:] = [one for one in dirs if one[0] != "." and one not in ("node_modules", "venv", "target", "vendor", "dist", "build")]  # fmt: skip
        for name in names:
            yield os.path.relpath(os.path.join(at, name), root)
        if (seen := seen + len(names)) > _WALKED:
            yield UNSEEN
            return


def _of_git(repo: Path) -> tuple[str, ...]:
    """What Git has, and what is new and not ignored."""
    from harness_core import calm_git

    with suppress(HarnessError):
        raw = calm_git.look(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")  # fmt: skip
        return tuple(os.fsdecode(name) for name in raw.split(b"\0") if name)
    return (UNSEEN,)


@functools.lru_cache(maxsize=8)
def files(root: Path) -> Files:
    """The names of all files of a project. Nothing for a folder that holds many projects: what one of them has says nothing of it."""
    from harness_core import own_changes

    found = own_changes.checkouts(root)
    if len(found) > ONE_PROJECT:
        return {}
    # harness: allow-loop-io the few repositories of one project
    return {repo: _of_git(repo) for repo, _ in found} or {root: tuple(_walk(root))}


def _shown(root: Path) -> frozenset[str]:
    """What this project has, kept for ten minutes. If nobody can say it, it may have everything."""
    now = time.monotonic()
    if (had := _kept.get(root)) and now - had[0] < _KEPT_S:
        return had[1]
    names = [name for its in files(root).values() for name in its]
    its = frozenset(what for what, (_, shows) in HAS.items() if not names or UNSEEN in names or any(map(shows.search, names)))  # fmt: skip
    _kept[root] = now, its
    return its


def has(root: Path, what: str) -> bool:
    return what in _shown(root)


def fits(part: str, root: Path, step: str = "") -> bool:
    """Whether a part has anything to do in this project. `step` is what an agent is just doing: a file or a program that it names
    counts as well, also one that is new or of another project."""
    if not (asks := NEEDS[part]):
        return True
    try:
        if not _shown(root).isdisjoint(asks):
            return True
        named = [found.groups() for one in asks if (found := _USES.fullmatch(one))]
        if any(tool in _used(root) and (not beside or (root / beside).is_file()) for tool, beside in named):  # fmt: skip
            return True
    except HarnessError, OSError:
        return True
    also = _WORDS.split(step) if step else []
    return any(HAS[one][1].search(word) for one in asks if one in HAS for word in also)


_LIKE: Final[Mapping[str, str]] = {"alembic": "other migrations"}
"""What is taken for the same by a person."""


def lacks(part: str, root: Path) -> str:
    """What is said to whoever calls such a part all the same."""
    asks = NEEDS[part]
    said = f"This is only for {' or '.join(HAS[one][0] for one in asks)}"
    like = [_LIKE[one] for one in asks if one in _LIKE]
    shows = (name for names in files(root).values() for name in sorted(names, reverse=True) if any(HAS[one][1].search(name) for one in like))  # fmt: skip
    if one := next(shows, ""):
        return f"{said}. Those of this project are of another kind, such as {screen.name(one)}."
    return f"{said}, and this project has none."


# ---- How it is tested, checked and built --------------------------------------------------------------------------------

TESTED, CHECKED, BUILT = "tested", "checked", "built"
_CALLED: Final[Mapping[str, tuple[str, ...]]] = {
    TESTED: ("test", "tests", "test:unit", "test-unit", "unit", "spec"),
    CHECKED: ("lint", "check", "typecheck", "type-check", "types", "check-types"),
    BUILT: ("build", "compile", "dist"),
}
"""What people call such a command in their own files, the most usual first."""


class Way(NamedTuple):
    command: str
    by: str
    """The file that says so."""


_LOCKS: Final = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun"))  # fmt: skip
_PYTHONS: Final = (("uv.lock", "uv run "), ("poetry.lock", "poetry run "), ("pdm.lock", "pdm run "), ("Pipfile.lock", "pipenv run "))  # fmt: skip
_TARGET: Final = re.compile(r"^([\w.-]+(?: +[\w.-]+)*) *:(?!=)", re.M)
"""One line can begin several."""
_TASK: Final = re.compile(r"^  ([\w:-]+):", re.M)
_ALWAYS: Final[Sequence[tuple[str, str, Mapping[str, str]]]] = (
    # The file at the top of a package, what stands in it, and what its tools are always started with. The first that fits counts.
    ("go.mod", "", {TESTED: "go test ./...", CHECKED: "go vet ./...", BUILT: "go build ./..."}),
    ("Cargo.toml", "", {TESTED: "cargo test", CHECKED: "cargo check", BUILT: "cargo build"}),
    ("gradlew", "", {TESTED: "./gradlew test", CHECKED: "./gradlew check", BUILT: "./gradlew build"}),
    ("mvnw", "", {TESTED: "./mvnw test", BUILT: "./mvnw package"}),
    ("pom.xml", "", {TESTED: "mvn test", BUILT: "mvn package"}),
    ("build.gradle(?:.kts)?", "", {TESTED: "gradle test", CHECKED: "gradle check", BUILT: "gradle build"}),
    ("build.sbt", "", {TESTED: "sbt test", BUILT: "sbt compile"}),
    (r"\.rspec|spec/(?:rails|spec)_helper.rb", "", {TESTED: "bundle exec rspec"}),
    ("test/test_helper.rb", "", {TESTED: "bundle exec rake test"}),
    ("manage.py", "", {TESTED: "{python}python manage.py test", CHECKED: "{python}python manage.py check"}),
    (r"\.?pytest\.(?:ini|toml)", "", {TESTED: "{python}pytest"}),
    ("pyproject.toml", r"\[tool\.pytest", {TESTED: "{python}pytest"}),
    ("setup.cfg|tox.ini", r"^\[(?:tool:)?pytest\]", {TESTED: "{python}pytest"}),
    ("tox.ini", r"^\[testenv", {TESTED: "tox"}),
    ("noxfile.py", "", {TESTED: "nox"}),
    ("tests?/(?:.*/)?(?:conftest|test_[^/]*).py", r"^\s*(?:import|from) pytest|^def test_", {TESTED: "{python}pytest"}),
    (r"tests?/(?:.*/)?[^/]+\.py", "^(?:import|from) unittest", {TESTED: "{python}python -m unittest"}),
    ("mix.exs", "", {TESTED: "mix test", BUILT: "mix compile"}),
    ("Package.swift", "", {TESTED: "swift test", BUILT: "swift build"}),
    (r"[^/]+\.(?:sln|slnx|csproj|fsproj)", "", {TESTED: "dotnet test", BUILT: "dotnet build"}),
    ("pubspec.yaml", r"^\s+sdk: flutter", {TESTED: "flutter test", CHECKED: "flutter analyze"}),
    ("pubspec.yaml", "", {TESTED: "dart test", CHECKED: "dart analyze"}),
    (r"phpunit\.xml(?:\.dist)?", "", {TESTED: "vendor/bin/phpunit"}),
    ("deno.jsonc?", "", {TESTED: "deno test", CHECKED: "deno check ."}),
    ("build.zig", "", {TESTED: "zig build test", BUILT: "zig build"}),
    ("dune-project", "", {TESTED: "dune test", BUILT: "dune build"}),
    ("stack.yaml", "", {TESTED: "stack test", BUILT: "stack build"}),
    (r"[^/]+\.cabal", "", {TESTED: "cabal test", BUILT: "cabal build"}),
    ("meson.build", "", {TESTED: "meson test -C build", BUILT: "meson compile -C build"}),
    ("CMakeLists.txt", "enable_testing|include.CTest", {TESTED: "ctest --test-dir build", BUILT: "cmake --build build"}),
    ("CMakeLists.txt", "", {BUILT: "cmake --build build"}),
)  # fmt: skip
_SERVER: Final = re.compile(r"^(?:\.(?:github|gitea|forgejo)/workflows/[^/]+|\.gitlab-ci|\.circleci/config|azure-pipelines|bitbucket-pipelines|\.travis)\.ya?ml$")  # fmt: skip
_RUNS: Final = re.compile(
    r"^(\s*)(?:- )?(?:run|script|command): *(?:[|>][-+]?)? *(.*)$"
)
_RUNNERS: Final = "pytest|py\\.test|unittest|rspec|vitest|jest|mocha|ava|ctest|bats|phpunit|nosetests|runtests|tox|nox"
_TOOLS_OF: Final = "npm|pnpm|yarn|bun|deno|node|nx|turbo|lerna|go|cargo|g?make|just|task|mix|swift|dotnet|flutter|dart|sbt|gradlew?|mvnw?|rake|rails|composer|bazel(?:isk)?|zig|stack|cabal|dune|meson|python3?|manage\\.py|php|ruby|perl"
_TESTS: Final = re.compile(
    # What only stands in front, then a program that does nothing but test, or a tool with a task of that name, or such a script.
    r"(?:\w+=\S* +)*(?:(?:(?:uv|poetry|pdm|pipenv|hatch|rye) run|bundle exec|npx|bunx|pnpm exec|timeout|xvfb-run|time|python[\d.]* -m|coverage run -m)(?: +(?:-\S+|\d\w*))* +)*"
    rf"(?:(?:\S*/)?(?:{_RUNNERS})(?!\S)|(?:\S*/)?(?:{_TOOLS_OF})(?= )(?!.* (?:publish|install|add|deploy|login)(?!\S)).* [\w@:+-]*(?<![a-z])(?:tests?|spec)(?![a-z])[\w:-]*(?!\S)"
    r"|(?!tests?(?!\S))(?:(?:bash|sh|python[\d.]*|node|ruby|perl) +)?\S*(?<![a-z])tests?(?![a-z])[\w-]*(?:\.(?:sh|py|[cm]?js|rb|pl))?(?!\S))"
)
"""A line that starts the tests. The word alone says nothing: whoever looks for faults looks into `tests/` as well."""
_LARGEST: Final = 400_000
_LONGEST: Final = 80
_FEW: Final = 50
"""So many of the files that are called alike are enough to see what they hold."""


def _read(at: Path) -> str | None:
    """An ordinary file, also behind a link. In a project of somebody else a name can lead to something that never ends. None if there
    is something that isn't read, and nothing at all if it is gone."""
    try:
        with open(os.open(at, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
            if stat.S_ISREG(os.fstat(file.fileno()).st_mode) and len(raw := file.read(_LARGEST + 1)) <= _LARGEST:  # fmt: skip
                return raw.decode(errors="replace")
    except FileNotFoundError:
        return ""
    except OSError:
        pass
    return None


def _text(at: Path) -> str:
    return _read(at) or ""


def _named(folder: Path, names: Iterable[str], above: Iterable[str]) -> Iterator[tuple[str, str, list[str]]]:  # fmt: skip
    """Each file at the top of a package in which people name their own commands: how one is started, and what there is. The packages of
    one repository often share a lock above them."""
    names, above = {*names}, {*above}
    if "package.json" in names:
        scripts: object = None
        with suppress(ValueError, AttributeError):
            scripts = json.loads(_text(folder / "package.json")).get("scripts")
        chosen = next((by for there in (names, above) for lock, by in (*_LOCKS, ("package-lock.json", "npm")) if lock in there), "npm")  # fmt: skip
        if isinstance(scripts, dict):
            # What npm writes into a new project says only that there is no test.
            real = [str(k) for k, v in cast(dict[object, object], scripts).items() if "no test specified" not in str(v)]  # fmt: skip
            yield "package.json", f"{chosen} run ", real
    for one, starts, finds in (("Makefile", "make ", _TARGET), ("GNUmakefile", "make ", _TARGET), ("justfile", "just ", _TARGET), ("Taskfile.yml", "task ", _TASK), ("Taskfile.yaml", "task ", _TASK)):  # fmt: skip
        if one in names:
            yield one, starts, [str(name) for said in finds.findall(_text(folder / one)) for name in said.split()]  # fmt: skip


def _own(folder: Path, names: Iterable[str], above: Iterable[str]) -> dict[str, Way]:  # fmt: skip
    """What the project itself calls testing, checking and building. A program that isn't on this machine is no help here."""
    out: dict[str, Way] = {}
    for file, starts, there in _named(folder, names, above):
        if not shutil.which(starts.split()[0]) and starts.split()[0] in ("task", "just"):  # fmt: skip
            continue
        for what, called in _CALLED.items():
            if what not in out and (name := next(filter({*there}.__contains__, called), "")):  # fmt: skip
                # Only this one of npm goes without `run`.
                command = "npm test" if (starts, name) == ("npm run ", "test") else f"{starts}{name}"  # fmt: skip
                out[what] = Way(command, file)
    return out


def _always(folder: Path, names: Sequence[str], above: Iterable[str]) -> dict[str, Way]:  # fmt: skip
    out: dict[str, Way] = {}
    top = {*names, *above}
    python = next((by for lock, by in _PYTHONS if lock in top), "")
    for pattern, holds, does in _ALWAYS:
        shape = re.compile(pattern)
        if all(what in out for what in does):
            continue
        for name in itertools.islice(filter(shape.fullmatch, names), _FEW):
            if not holds or re.search(holds, _text(folder / name), re.M):
                for what, command in does.items():
                    out.setdefault(what, Way(command.format(python=python), name))
                break
    return out


def _commands(text: str) -> Iterator[str]:
    """What a file of the server starts, line by line. The rest of it is names and remarks, also with the word "test" in them."""
    inside = -1
    for line in text.splitlines():
        if inside >= 0 and line.strip() and len(line) - len(line.lstrip()) <= inside:
            inside = -1
        if found := _RUNS.match(line):
            inside = len(found[1])
            yield found[2].strip()
        elif inside >= 0:
            yield line.strip().removeprefix("- ")


_SORTS: Final = "all|api|backend|ci|client|core|cov|coverage|e2e|fast|frontend|full|integration|quick|run|safety|server|short|slow|smoke|ui|unit|watch|web"  # fmt: skip
_OUR_WORDS: Final = "|".join([_RUNNERS, _TOOLS_OF, *map(re.escape, (
    "uv poetry pdm pipenv hatch rye bundle npx bunx xvfb-run coverage bash sh run exec -m -- . ./... //... ./gradlew ./mvnw ./manage.py bin/rails bin/rake bin/rspec"
    " vendor/bin/phpunit spec check verify build clean lint all unit -v -vv -q -x -s -r -i -B -ra -ntp -race -short -cover -count=1 --all --all-extras --all-features"
    " --all-groups --all-targets --batch-mode --ci --continue --cov --coverage --doc --frozen --if-present --info --lib --locked --no-build --no-daemon"
    " --no-default-features --no-pub --no-restore --no-sync --no-transfer-progress --output-on-failure --parallel --race --recursive --release --run --runInBand"
    " --silent --stacktrace --verbose --workspace --workspaces"
).split()), "-n auto", r"tests?/", rf"tests?[:_-](?:{_SORTS})|(?:{_SORTS})[:_-]tests?", r"(?:\./)?(?:(?:bin|ci|scripts?|tests?|tools?)/)?(?:run[_-]?)?tests?(?:\.sh|\.py)?"])  # fmt: skip
_OURS: Final = re.compile(rf"(?:{_OUR_WORDS})(?: (?:{_OUR_WORDS}))*")
"""A line in which each word is one that stands here. What the server starts is written by somebody who didn't think of an agent, and what
an agent reads goes to the company of its model. Whether a word gives something away can't be seen in it: a customer, a code or a
password can look like any other. So no word of theirs is said, whatever it is and wherever it stands in the line."""


def _on_server(repo: Path, names: Iterable[str]) -> dict[str, Way]:
    """The test that the server starts for each change. A command that has no word of the project's own is said as it stands. Of any
    other only the file is."""
    found = ""
    for file in sorted(filter(_SERVER.match, names), key=lambda one: (not re.search(r"test|\bci\b", one), one)):  # fmt: skip
        # harness: allow-loop-io the files of the server, each small
        for line in _commands(_text(repo / file)):
            if not any(_TESTS.match(one.strip()) for one in re.split(r"&&|\|\||;", line)):  # fmt: skip
                continue
            if len(line) <= _LONGEST and _OURS.fullmatch(line):
                return {TESTED: Way(line, file)}
            found = found or file
    return {TESTED: Way("", found)} if found else {}


_BEGINS: Final = re.compile(r"(?:package\.json|pyproject\.toml|go\.mod|Cargo\.toml|Makefile|manage\.py|pytest\.ini|Gemfile|pom\.xml|mix\.exs)")  # fmt: skip
"""By these the top of a package is known where the top of the repository isn't one."""
_ASIDE: Final = re.compile(r"(?:^|/)(?:tests?|fixtures?|testdata|examples?|samples?|templates?|node_modules|vendor|third_party|\.[^/]+)/", re.I)  # fmt: skip
_TELLS: Final = re.compile(
    rf"(?:^|/)(?:{'|'.join([*(at for at, _, _ in _ALWAYS), *(re.escape(lock) for lock, _ in (*_LOCKS, *_PYTHONS)), 'package(?:-lock)?.json', '(?:GNUm|M)akefile', 'justfile', 'Taskfile.ya?ml', 'Gemfile'])})$"
)  # fmt: skip
"""Everything that `_always` and `_named` ask for. All other names of a project are looked at once, and not for each of its packages."""
PLACES: Final = 3
"""So many parts are said. More are only counted."""


class Found(NamedTuple):
    by: dict[str, dict[str, Way]]
    """How each part is tested, checked and built, by its folder."""
    more: int = 0
    """Further parts that nobody has looked at."""


def _package(repo: Path, folder: str, names: Sequence[str]) -> dict[str, Way]:
    """`names` are in order, so that those of one folder stand together."""
    there = itertools.takewhile(lambda one: one.startswith(folder), itertools.islice(names, bisect_left(names, folder), None))  # fmt: skip
    its = [name.removeprefix(folder) for name in there]
    above = [name for name in names if "/" not in name] if folder else its
    return _always(repo / folder, its, above) | _own(repo / folder, its, above)


def _parts(repo: Path, names: Sequence[str]) -> Found:
    """The first parts of a repository whose top only holds them together. Each says it for itself. Those near the top come first, and
    what lies in an example or a test is a part only where nothing else is."""
    tops = {f"{at}/" for at, _, name in (one.rpartition("/") for one in names) if at and _BEGINS.fullmatch(name)}  # fmt: skip

    def kind(top: str) -> tuple[bool, bool]:
        return bool(_ASIDE.search(top)), top.count("/") > 2

    for _, group in itertools.groupby(sorted(tops, key=lambda top: (kind(top), top.count("/"), top)), kind):  # fmt: skip
        left, found = [*group], dict[str, dict[str, Way]]()
        while left and len(found) < PLACES:
            if TESTED in (its := _package(repo, top := left.pop(0), names)):
                found[top] = its
        if found:
            return Found(found, len(left))
    return Found({})


def _names(names: Iterable[str]) -> list[str]:
    return sorted(filter(_TELLS.search, names))


def ways(root: Path, below: bool = False) -> Found:
    """How each part of a project is tested, checked and built. Empty where nothing says it. In a folder without Git, such as somebody's
    home, anything can lie, so only whoever wants it sees what lies `below` its top."""
    out: dict[str, dict[str, Way]] = {}
    more = 0
    for repo, names in files(root).items():
        before = "" if repo == root or root.is_relative_to(repo) else f"{repo.relative_to(root).as_posix()}/"  # fmt: skip
        some = _names(names)
        found = _package(repo, "", some)
        if TESTED not in found and (below or (repo / ".git").exists()):
            parts = _parts(repo, some)
            out |= {before + top: its for top, its in parts.by.items()}
            more += parts.more
            if parts.by and not found:
                continue
        # harness: allow-loop-io the few repositories of one project
        found = found if TESTED in found else _on_server(repo, names) | found
        if found:
            out[before] = found
    return Found(out, more)


_SAYS: Final[Mapping[str, tuple[str, ...]]] = {
    "claude": ("CLAUDE.md", ".claude/CLAUDE.md"),
    "codex": ("AGENTS.md",),
    "antigravity": ("GEMINI.md", "AGENTS.md"),
}
"""What an agent of each provider reads by itself before it begins."""


def _reads(folder: Path, provider: str) -> str:
    """The project's own words to this agent, with the file that they bring in."""
    said = "\n".join(_text(folder / one) for one in _SAYS.get(provider, ()))
    return said + (_text(folder / "AGENTS.md") if "@AGENTS.md" in said else "")


UNKNOWN: Final = "Nothing here says how this project is tested: not the server's files, no package and no Makefile."


def _how(way: Way) -> str:
    return f"with `{way.command}`" if way.command else f"as {screen.name(way.by)} says"


def told(root: Path, provider: str = "", asked: bool = False) -> str:
    """How this project is tested, checked and built, in one line for whoever begins there. Nothing if the project's own words to
    this agent say it already, or if there is no program. If a program is there and nothing says it, that is said. Whoever has
    `asked` gets an answer in each case."""
    found, more = ways(root, below=asked)
    # From a folder inside a repository they read what stands at its top as well.
    tops = dict.fromkeys([root, *(repo for repo in files(root) if root.is_relative_to(repo))])  # fmt: skip
    said = "\n".join(_reads(top, provider) for top in tops) if provider else ""
    lines: dict[str, list[str]] = {}
    for place, its in found.items():
        words = said + (_reads(root / place, provider) if provider and place else "")
        # Of several parts only the first thing each: whoever works in one finds the rest beside it.
        says = [(what, way) for what in (TESTED, CHECKED, BUILT) if (way := its.get(what))]  # fmt: skip
        if not _in(says[0][1].command or says[0][1].by, words):
            how = ", ".join(f"{what} {_how(way)}" for what, way in (says if len(found) == 1 else says[:1]))  # fmt: skip
            lines.setdefault(how, []).append(
                screen.name(place.rstrip("/")) or "This project"
            )
    if lines:
        others = f" {more} more {'parts are' if more > 1 else 'part is'} here, and `harness verify-changed` names the test of what you change." if more else ""  # fmt: skip
        return f"{'; '.join(f'{_and(where)} {how}' for how, where in [*lines.items()][:PLACES])}.{others}"  # fmt: skip
    names = [name for its in files(root).values() for name in its]
    program = any(map(HAS["a program"][1].search, names))
    if asked:
        if not files(root):
            return "Many projects lie here, and each says for itself how it is tested."
        return UNKNOWN if program or UNSEEN in names else "No program is here, so there is nothing to test."  # fmt: skip
    if found or not program or _in("test", said) or not any((repo / ".git").exists() for repo in files(root)):  # fmt: skip
        return ""
    return UNKNOWN


def _places(names: Sequence[str]) -> str:
    *some, last = [*names[:2], f"{len(names) - 2} more"] if len(names) > 3 else names
    return f"{', '.join(some)} and {last}" if some else last


def _and(names: Sequence[str]) -> str:
    return f"{_places(names)} {'are' if len(names) > 1 else 'is'}"


def tests_of(root: Path, changed: Iterable[str]) -> str:
    """What somebody starts themselves who has changed these files: the test of the nearest part around each. Nothing if no program was
    changed."""
    folders = {f"{name.rpartition('/')[0]}/" for name in changed if HAS["a program"][1].search(name)}  # fmt: skip
    found: dict[str, Way] = {}
    unknown = False
    for repo, names in files(root).items() if folders else ():
        before = "" if repo == root or root.is_relative_to(repo) else f"{repo.relative_to(root).as_posix()}/"  # fmt: skip
        inside = "" if before or repo == root else f"{root.relative_to(repo).as_posix()}/"  # fmt: skip
        mine = {(inside + at.removeprefix(before)).strip("/") for at in folders if at.startswith(before)}  # fmt: skip
        if not mine:
            continue
        some = _names(names)
        if way := _package(repo, "", some).get(TESTED):
            found[before] = way
            continue
        # harness: allow-loop-io the packages around what was changed, each once
        parts = _around(repo, some, mine)
        found |= {before + top: way for top, way in parts.items() if way}
        if None in parts.values():
            if way := _on_server(repo, names).get(TESTED):
                found[before] = way
            unknown = unknown or not way and not _parts(repo, some).by
    if not found:
        return UNKNOWN if unknown else ""
    alike: dict[str, list[str]] = {}
    for place, way in found.items():
        alike.setdefault(_how(way), []).append(screen.name(place.rstrip("/")))
    its = [f"{how}{f' in {_places(where)}' if where != [''] else ''}" for how, where in alike.items()]  # fmt: skip
    more = f", and {len(its) - PLACES} more ways in its other parts" if len(its) > PLACES else ""  # fmt: skip
    return f"This project is tested {' and '.join(its[:PLACES])}{more}. That is not started here."


def _around(repo: Path, names: Sequence[str], folders: Iterable[str]) -> dict[str, Way | None]:  # fmt: skip
    """The nearest part around each of these folders that says how it is tested. None under no name if one lies in none."""
    begins = {at for at, _, name in (one.rpartition("/") for one in names) if _BEGINS.fullmatch(name)}  # fmt: skip
    its: dict[str, Way | None] = {}
    nearest = set[str]()
    for at in folders:
        while at:
            if at in begins and at not in its:
                its[at] = _package(repo, f"{at}/", names).get(TESTED)
            if its.get(at):
                break
            at = at.rpartition("/")[0]
        nearest.add(at)
    return {f"{at}/" if at else "": its.get(at) for at in sorted(nearest)}


def _in(command: str, words: str) -> bool:
    """Whether somebody has written this command down, in whichever of the usual ways."""
    short = re.sub(r"\b(?:run|exec|python|uv|poetry|bundle) ", "", command)
    return command in words or short in re.sub(r"\b(?:run|exec|python|uv|poetry|bundle) ", "", words)  # fmt: skip


_TOOLS: Final = {found[1] for asks in NEEDS.values() for one in asks if (found := _USES.fullmatch(one))}  # fmt: skip
_SAID: Final = re.compile(rf"(?<![\w-])(?:{'|'.join(map(re.escape, _TOOLS))})(?!\w)")
_ITS_FILE: Final = re.compile(
    rf"(?:^|/)\.?({'|'.join(map(re.escape, _TOOLS))})(?:rc|(?:rc|[.-]?config)(?:\.[\w-]+)?\.(?:toml|jsonc?|[cm]?[jt]s|ya?ml)|\.toml)$"
)
_LISTS: Final = re.compile(
    rf"{_SERVER.pattern}|^\.github/actions/.+\.ya?ml$|(?:^|/)(?:package\.json|[^/]+\.(?:toml|cfg|ini|mk|sh|bash)|[^/]*(?:requirements|constraints)[^/]*\.(?:txt|in)"
    r"|requirements/[^/]+|Pipfile|(?:GNU)?[Mm]akefile|[Jj]ustfile|Rakefile|Taskfile\.ya?ml|(?:setup|noxfile|tasks|dodo)\.py|environment\.ya?ml"
    r"|\.tool-versions|\.?(?:pre-commit|lefthook|lint-?staged)[^/]*|\.husky/[^/]+|[^/]*Dockerfile[^/]*|(?:bin|scripts?|tools?|ci)/[^/.]+)$"
)
"""Where a project says what it needs and what it starts."""


def _beside(root: Path) -> Iterator[tuple[Path, str]]:
    """What lies in a project's folder and in those around it, up to somebody's home: settings there hold in the project as well, such
    as those beside several repositories."""
    for folder in itertools.takewhile(lambda at: at != Path.home(), (root, *root.parents)):  # fmt: skip
        with suppress(OSError):
            yield from ((folder, name) for name in os.listdir(folder) if _ITS_FILE.search(name) or name in ("pyproject.toml", "package.json"))  # fmt: skip


@functools.lru_cache(maxsize=8)
def _used(root: Path) -> frozenset[str]:
    """Which of the programs that a part starts a project uses itself: there is a file for it, or its name stands where the project says
    what it needs and starts. Each of those files is read once. Without one of them nobody knows, so then it may be all."""
    if not (its := files(root)) or any(UNSEEN in names for names in its.values()):
        return frozenset(_TOOLS)
    all_ = [*_beside(root), *((repo, name) for repo, names in its.items() for name in names)]  # fmt: skip
    found = {one[1] for _, name in all_ if (one := _ITS_FILE.search(name))}
    for folder, name in all_:
        if found >= _TOOLS:
            break
        if not _LISTS.search(name):
            continue
        # harness: allow-loop-io the files that say what a project needs, each once
        if (text := _read(folder / name)) is None:
            return frozenset(_TOOLS)
        found.update(_SAID.findall(text))
    return frozenset(found)
