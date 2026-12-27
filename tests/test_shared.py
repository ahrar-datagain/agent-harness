"""Every commit goes to one place by itself. Each machine is a home folder of its own, with a stand-in for ssh.

`a` is the place. `b` and `c` have a clone of the same repository each, and `h` is a helper."""

import fcntl
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from harness_cli import commits
from harness_core import (
    files,
    history,
    history_find,
    machines,
    migration_view,
    neighbours,
    paths,
    room,
    shared,
    shared_git,
    shared_send,
    shared_tidy,
    shared_wake,
    shared_words,
)
from harness_core.errors import HarnessError
from harness_core.history_sessions import Homes

pytestmark = [
    pytest.mark.usefixtures("isolated_agent_environment"),
    # The shared place takes nothing with less than 5 GB free, and a volume in memory can have less.
    pytest.mark.on_disk,
]

# It becomes the command in the home of the other machine, as sshd does. So nothing of the line is read here. The file `cut`
# says what goes wrong with a visit, once for each word, and `cut-secret` the same for the line on which the place leaves a
# secret. The file `leads` has the names that lead to another machine now.
SSH = """#!{python} -SI
import json, os, pathlib, sys
base, args = pathlib.Path({base!r}), sys.argv[1:]
name, *command = args[args.index("--") + 1:]
name = json.loads((base / "leads").read_text()).get(name, name)
if "-G" in args: print("user x\\nhostname " + name); sys.exit()
me = pathlib.Path(os.environ["HOME"]).name
secret = "commits secret" in command[0]
cut = base / ("cut-secret" if secret else "cut")
words = cut.read_text().split() if cut.exists() else []
if words: cut.write_text(" ".join(words[1:]))
word = words[0] if words else ""
with (base / "argv").open("a") as log: log.write(" ".join(sys.argv) + "\\n")
with (base / "asked").open("a") as log: log.write(f"{{me}} {{name}} {{'secret' if secret else word or 'whole'}}\\n")
if word.isdecimal(): sys.exit(int(word))
env = {{"HOME": str(base / name), "PATH": os.environ["PATH"], "HARNESS_COLOPHON_BIN": "/nonexistent/x"}}
env["LAUNCH"] = word
print("Welcome", flush=True)
os.chdir(base / name)
os.execvpe("sh", ["sh", "-c", command[0]], env)
"""
LAUNCHER = """#!{python}
import os, sys, time
from pathlib import Path
from harness_core import shared, shared_git, shared_take, shared_tidy
word = os.environ.get("LAUNCH", "")
zone = Path(os.environ["HOME"], "tidies")
if zone.exists(): os.environ["TZ"] = zone.read_text(); time.tzset()
else: shared_tidy.begins = lambda config: None
shared._boot = lambda: Path(os.environ["HOME"], "boot").read_text()
if word == "full": shared_take.FREE = 1 << 60
if word == "busy": shared_take.LOCK_S = 0.1
if word == "past": time.time = lambda: 86400.0
if word == "future": time.time = lambda: 4e9
if word == "stops":
    # The machine loses its power while Git is at work: nothing of this process is done any more.
    real = shared_git.subprocess.Popen
    def dies(argv, **more):
        process = real(argv, **more)
        if "fetch" in argv: os.kill(process.pid, 9); os.kill(os.getpid(), 9)
        return process
    shared_git.subprocess.Popen = dies
if word == "liar":
    real = shared_take._visit
    lies = {{"done": "1\\nFAKE \\x1b[31mRED", "names": ["x"], "damaged": ["a\\n\\x1b[31mb"], "goes": ["x"]}}
    shared_take._visit = lambda config: real(config) | lies
if word == "breaks":
    def half(repo, source, sink, names, limit):
        want = b"want " + next(iter(names.values())).encode() + b"\\n"
        os.write(sink, b"%04x" % (len(want) + 4) + want + b"0000")
        raise shared.Later("Git could not fetch it (this very reason)")
    shared_git.fetch = half
if word == "greedy":
    # Somebody at the other end who asks for more than was listed.
    fetch = shared_git.fetch
    def more(repo, source, sink, names, limit):
        fetch(repo, source, sink, {{**names, "refs/got": Path(os.environ["HOME"], "wants").read_text()}}, limit)
    shared_git.fetch = more
from harness_cli import main
sys.exit(main())
"""
SYSTEMCTL = """#!/bin/sh
echo "$@" >>"{base}/systemctl"
case "$*" in
 *restart*) echo active >"{base}/active";;
 *disable*) [ -e "{base}/stuck" ] || echo inactive >"{base}/active";;
 *is-enabled*) echo enabled;;
 *is-active*) cat "{base}/active" 2>/dev/null || echo inactive;;
 *) [ ! -e "{base}/no-manager" ];;
esac
"""
TABLE = """[{table}.{name}]
ssh = "{name}"
folder = "~/x"
python = "python3"
uv = "uv"
checkouts = []
"""


class Machine:
    def __init__(self, base: Path, name: str) -> None:
        self.name, self.home = name, base / name
        self.repo = self.home / "Documents/shop"
        self.config = paths.resolve({"HOME": str(self.home)})
        (self.home / ".local/bin").mkdir(parents=True)
        launcher = self.home / ".local/bin/harness"
        launcher.write_text(LAUNCHER.format(python=sys.executable))
        launcher.chmod(0o755)
        self.repo.parent.mkdir()
        t3 = self.home / ".t3/userdata"
        t3.mkdir(parents=True)
        self.db = t3 / "statev2.sqlite"
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT,"
                " deleted_at TEXT, archived_at TEXT)"
            )
            db.commit()
        self.project(self.repo)

    def project(self, at: Path) -> None:
        with closing(sqlite3.connect(self.db)) as db:
            add = "INSERT INTO projection_projects VALUES(?, 'x', ?, NULL, NULL)"
            db.execute(add, (str(at), str(at)))
            db.commit()

    def git(self, *args: str, at: Path | None = None) -> str:
        who = ("-c", "user.name=a", "-c", "user.email=a@example.org")
        calm = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")
        ran = subprocess.run(
            ["git", *who, *calm, *args],
            cwd=at or self.repo,
            env={**os.environ, "HOME": str(self.home)},
            capture_output=True,
            text=True,
        )
        assert not ran.returncode, ran.stderr
        return ran.stdout.strip()

    def commit(self, text: str, *more: str, at: Path | None = None) -> str:
        ((at or self.repo) / "file").write_text(text)
        self.git("add", "file", at=at)
        self.git("commit", "-q", "-m", text, *more, at=at)
        return self.git("rev-parse", "HEAD", at=at)

    def names(self, below: str = "refs/shared") -> dict[str, str]:
        rows = self.git("for-each-ref", "--format=%(refname) %(objectname)", below)
        return dict(row.split() for row in rows.splitlines())  # type: ignore[misc]

    def settings(self, *names: str, place: str = "a", helpers: str = "h") -> None:
        self.config.host_toml.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(
            TABLE.format(table="machines", name=name)
            + ("commits = true\n" if name == place else "")
            for name in names
        )
        text += "".join(TABLE.format(table="helpers", name=name) for name in helpers)
        self.config.host_toml.write_text(text)


class World:
    def __init__(self, base: Path, patch: pytest.MonkeyPatch) -> None:
        self.base, self.patch = base, patch
        (base / "tools").mkdir()
        ssh = base / "tools/ssh"
        ssh.write_text(SSH.format(python=sys.executable, base=str(base)))
        ssh.chmod(0o755)
        manager = base / "tools/systemctl"
        manager.write_text(SYSTEMCTL.format(base=base))
        manager.chmod(0o755)
        patch.setenv("PATH", f"{base / 'tools'}:{os.environ['PATH']}")
        self.a, self.b, self.c, self.h = (Machine(base, name) for name in "abch")
        self.a.git("init", "-q", "-b", "main", str(self.a.repo), at=base)
        self.a.commit("first")
        for one in (self.b, self.c, self.h):
            one.git("clone", "-q", str(self.a.repo), str(one.repo), at=base)
        self.a.settings("b", "c", place="")
        self.b.settings("a", "c")
        self.c.settings("a", "b")
        self.h.settings("a", helpers="")
        self.leads({})
        patch.setattr(
            shared, "_boot", lambda: Path(os.environ["HOME"], "boot").read_text()
        )
        for one in (self.a, self.b, self.c, self.h):
            # As after the first meeting of all machines.
            (one.home / "boot").write_text(f"the first start of {one.name}")
            with neighbours.writing(one.config.state) as db:
                neighbours_keep(db, one.name)

    def leads(self, names: dict[str, str]) -> None:
        (self.base / "leads").write_text(json.dumps(names))

    def asked(self, what: str = "") -> int:
        log = self.base / "asked"
        rows = log.read_text().splitlines() if log.exists() else []
        return sum(what in row for row in rows)

    def secret(self, who: Machine) -> dict[str, Any]:
        return shared.kept(who.config, "secret.json")

    def later(self) -> None:
        """As if the last secrets had been left some time ago."""
        kept = shared.kept(self.a.config, "secrets.json")
        for left in kept.values():
            left["at"] -= shared.JUST_S
        shared.keep(self.a.config, "secrets.json", kept)

    def introduce(self) -> None:
        """As after a first visit of each, so that the next one is the only one."""
        for one in (self.b, self.c):
            if not self.secret(one):
                secret, boot = one.name * 64, (one.home / "boot").read_text()
                shared.keep(one.config, "secret.json", {"boot": boot, "secret": secret})
                known = shared.kept(self.a.config, "secrets.json")
                left = {"hash": hashlib.sha256(secret.encode()).hexdigest(), "at": 0}
                shared.keep(self.a.config, "secrets.json", {**known, one.name: left})

    def cut(self, *words: str) -> None:
        self.introduce()
        (self.base / "cut").write_text(" ".join(words))

    def send(self, who: Machine | None = None) -> dict[str, Any]:
        """Everything now. Returns what is known of the repository of that name."""
        who = who or self.b
        self.patch.setenv("HOME", str(who.home))
        place = shared.place(who.config)
        assert place
        rows = shared_send.now(who.config, place)
        row = next(row for row in rows.values() if row["name"] == "shop")
        print({key: said for key, said in row.items() if key not in ("sign", "at")})
        return row


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def ours(found: dict[str, str]) -> dict[str, str]:
    """Without the branch that everybody has."""
    return {ref: oid for ref, oid in found.items() if not ref.endswith("/heads/main")}


# --- it arrives ---------------------------------------------------------------------------------------------------------


def test_a_commit_is_there_and_nobody_is_disturbed(world: World) -> None:
    a, b = world.a, world.b
    (a.repo / "open").write_text("somebody works here")
    before = a.git("status", "--porcelain"), a.git("branch", "-a"), a.git("log", "-1")
    b.git("switch", "-qc", "fix/totals")
    oid = b.commit("new")
    assert world.send()["said"] == {
        **{
            "at": str(a.repo),
            "done": 2,
            "names": 2,
            "damaged": [],
            "odd": [],
            "there": [],
            "doubt": "",
        }
    }
    assert ours(a.names()) == {"refs/shared/b/heads/fix/totals": oid}
    assert a.git("show", f"{oid}:file") == "new"
    after = a.git("status", "--porcelain"), a.git("branch", "-a"), a.git("log", "-1")
    assert before == after and not (a.repo / ".git/FETCH_HEAD").exists()
    assert not [*(a.repo / ".git/objects/pack").glob("*")]


def test_only_branches_and_open_work_leave_the_machine(world: World) -> None:
    """What T3 keeps for itself can hold the files of a client and secrets, and nobody has looked at it."""
    a, b = world.a, world.b
    kept: dict[str, str] = {}
    stays = "refs/t3/one refs/harness/got/x refs/harness/open-before/x/1 refs/keep/x refs/tags/v1 refs/stash refs/notes/x"
    for ref in ("refs/harness/open/shop-1a2b", *stays.split()):
        oid = b.commit(f"in {ref}")
        b.git("update-ref", ref, oid)
        b.git("reset", "-q", "--hard", "HEAD~1")
        kept[ref] = oid
    world.send()
    goes = kept.pop("refs/harness/open/shop-1a2b")
    assert ours(a.names()) == {"refs/shared/b/open/shop-1a2b": goes}
    asked = "\n".join(kept.values())
    said = subprocess.run(
        ["git", "cat-file", "--batch-check"],
        cwd=a.repo,
        input=asked,
        capture_output=True,
        text=True,
    ).stdout
    assert said.count("missing") == len(kept) == 7


# --- what a name had before ---------------------------------------------------------------------------------------------


def test_what_was_rewritten_or_deleted_keeps_a_name(world: World) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    first = b.commit("first try")
    world.send()
    second = b.commit("second try", "--amend")
    world.send()
    now = ours(a.names())
    assert now.pop("refs/shared/b/heads/one") == second
    ((ref, oid),) = now.items()
    name = shared.named(ref)
    assert name and oid == first and name[:3] == ("b", "heads", "one")
    assert ref == f"refs/shared/b/before/heads/one/{name.over}"
    assert abs(name.since - time.time()) < 60 and name.over.endswith(first[:12])
    # A branch that only goes on needs none.
    third = b.commit("goes on")
    world.send()
    assert {*ours(a.names()).values()} == {first, third}
    b.git("switch", "-q", "main")
    b.git("branch", "-qD", "one")
    # The name of the branch is free again, also for a longer one.
    b.git("switch", "-qc", "one/deep")
    deep = b.commit("deep")
    world.send()
    found = ours(a.names())
    assert found.pop("refs/shared/b/heads/one/deep") == deep
    assert sorted(found.values()) == sorted([first, third])
    assert all(ref.startswith("refs/shared/b/before/heads/one/") for ref in found)


# --- days that go wrong -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "why"),
    [
        ("255", "no connection"),
    ],
)
def test_while_the_place_is_away_nothing_is_lost(
    world: World, word: str, why: str
) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    world.cut(word)
    assert world.send()["away"] == why
    line = shared.kept(b.config, "sent.json")[shared_send.LINE]
    assert (line["tries"], line["why"]) == (1, why)
    place = shared.place(b.config)
    assert place
    repos = shared.repositories(b.config)
    # It is left alone for a while, and then it goes by itself.
    assert not shared_send.go(b.config, place, repos, all_=False)
    world.patch.setattr(shared_send, "AGAIN_S", (0,))
    assert shared_send.go(b.config, place, repos, all_=False)
    assert ours(a.names()) == {"refs/shared/b/heads/one": oid}
    # And with nothing new nobody is asked.
    asked = (world.base / "asked").read_text()
    assert not shared_send.go(b.config, place, repos, all_=False)
    assert (world.base / "asked").read_text() == asked


def second_project(world: World, name: str) -> Path:
    """Another repository that `a` and `b` have, with a beginning of its own."""
    there, here = (one.repo.with_name(name) for one in (world.a, world.b))
    world.a.git("init", "-q", "-b", "main", str(there), at=world.base)
    world.a.commit(f"the beginning of {name}", at=there)
    world.b.git("clone", "-q", str(there), str(here), at=world.base)
    world.a.project(there)
    world.b.project(here)
    return here


def test_one_that_did_not_arrive_is_not_shown_as_there(world: World) -> None:
    """The line broke for one of two repositories, and what was known of it is from before."""
    b = world.b
    other = second_project(world, "other")
    world.send()
    world.patch.setattr(shared_send, "AT_ONCE", 1)
    for at in (b.repo, other):
        b.commit("new", at=at)
    world.cut("whole", "255")
    world.send()
    rows = shared.kept(b.config, "sent.json")
    assert sorted("away" in rows[str(at / ".git")] for at in (b.repo, other)) == [False, True]  # fmt: skip
    assert commits.run([]) == 1


def test_a_full_disk_takes_nothing_and_says_so(world: World) -> None:
    world.b.git("switch", "-qc", "one")
    oid = world.b.commit("one")
    world.cut("full")
    assert "GB free" in world.send()["why"]
    assert not world.a.names()
    world.send()
    assert ours(world.a.names()) == {"refs/shared/b/heads/one": oid}


# --- who may, and which repository --------------------------------------------------------------------------------------


def test_a_project_can_be_kept_away_from_a_machine(world: World) -> None:
    a, b, c = world.a, world.b, world.c
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    world.send()
    name = shared.named("refs/shared/b/heads/one")
    assert name and shared.may_go(a.config, a.repo, name, "c")
    assert not shared.may_go(a.config, a.repo, name, "h")
    assert shared.may_go(a.config, a.repo, name, "b")
    # Whose code it is only `b` knows. So what it says counts at the place too, and not only for itself.
    text = b.config.host_toml.read_text()
    away = 'not_here = ["~/Documents/shop"]\n[machines.c]\n'
    b.config.host_toml.write_text(text.replace("[machines.c]\n", ""))
    b.config.host_toml.write_text(
        TABLE.format(table="machines", name="a") + "commits = true\n"
        + TABLE.format(table="machines", name="c") + away.partition("[")[0] + '["~/Documents/shop"]\n'
    )  # fmt: skip
    world.send()
    assert not shared.may_go(a.config, a.repo, name, "c")
    assert machines.may_have(c.config, "a", c.repo)
    # And nothing more goes to the place itself where that stands for it.
    b.config.host_toml.write_text(
        TABLE.format(table="machines", name="a")
        + 'commits = true\nnot_here = ["~/Documents"]\n'
    )
    b.commit("two")
    assert world.send()["why"] == "a may not have it by the settings here"
    assert ours(a.names()) == {"refs/shared/b/heads/one": oid}


# --- names --------------------------------------------------------------------------------------------------------------


# --- once a night -------------------------------------------------------------------------------------------------------


def loose(repo: Path, below: str) -> dict[str, tuple[bytes, int, int]]:
    """The names that have a file of their own."""
    top = repo / ".git"
    return {
        str(file.relative_to(top)): (file.read_bytes(), file.stat().st_ino, file.stat().st_mtime_ns)
        for file in (top / below).rglob("*") if file.is_file()
    }  # fmt: skip


def zone(hour: int) -> str:
    """A time zone in which it is this hour now."""
    return f"XXX{time.gmtime().tm_hour - hour:+}"


@pytest.fixture
def clock() -> Iterator[Callable[[int], None]]:
    """The clock of the place says that it is this hour."""
    with pytest.MonkeyPatch.context() as patch:

        def at(hour: int) -> None:
            patch.setenv("TZ", zone(hour))
            time.tzset()

        yield at
    time.tzset()


def tidy(world: World) -> dict[str, Any]:
    world.patch.setenv("HOME", str(world.a.home))
    kept = {ref: oid for ref, oid in world.a.names().items() if "/before/" in ref}
    all_ = {*world.a.git("rev-list", "--glob=refs/shared", "--remotes").split()}
    said = shared_tidy.tidy(world.a.config, world.a.repo)
    # Whatever it does: no commit has lost its last name, and nothing but a state from before has gone.
    assert {*world.a.git("rev-list", "--glob=refs/shared", "--remotes").split()} == all_
    assert {ref: oid for ref, oid in kept.items() if ref not in world.a.names()} == said["went"]  # fmt: skip
    return said


def test_a_picture_that_was_replaced_is_never_taken_for_the_new_one(
    world: World,
) -> None:
    """The first draft would have deleted this one after 30 days: same author, same time, same title, and Git shows no line
    of a picture. What it had instead is nowhere else."""
    a, b = world.a, world.b
    same = {"GIT_AUTHOR_DATE": "1766600000 +0000", "GIT_COMMITTER_DATE": "1766600000 +0000"}  # fmt: skip
    for key, value in same.items():
        world.patch.setenv(key, value)
    b.git("switch", "-qc", "logo")
    picture = b.repo / "logo.bin"
    picture.write_bytes(b"\0\1the first one")
    b.git("add", "logo.bin")
    b.git("commit", "-qm", "The logo")
    first = b.git("rev-parse", "HEAD")
    world.send()
    picture.write_bytes(b"\0\1quite another")
    b.git("commit", "-qa", "--amend", "--no-edit")
    world.send()
    (ref,) = (ref for ref in a.names() if "/before/" in ref)
    assert not tidy(world)["went"] and a.names()[ref] == first
    assert "the first one" in a.git("show", f"{first}:logo.bin")


def test_the_names_of_the_place_are_packed_and_all_others_stay(world: World) -> None:
    a, b, c = world.a, world.b, world.c
    for n, one in enumerate((b, c)):
        one.git("switch", "-qc", "one")
        one.commit(f"{n}")
        world.send(one)
    for name in ("refs/heads/mine", "refs/t3/x/1", "refs/tags/v1", "refs/sharedness/x", "refs/harness/open/y"):  # fmt: skip
        a.git("update-ref", name, "HEAD")
    a.git("update-ref", "refs/t3/packed", "HEAD")
    a.git("pack-refs", "--include", "refs/t3/packed")
    others = {ref: file for ref, file in loose(a.repo, "refs").items() if not ref.startswith("refs/shared/")}  # fmt: skip
    objects = loose(a.repo, "objects")
    names = a.names("refs")
    assert len(others) >= 6 and loose(a.repo, "refs/shared")
    assert tidy(world)["names"] == len(a.names())
    assert not loose(a.repo, "refs/shared") and a.names("refs") == names
    assert loose(a.repo, "refs") == others
    # The commits are not packed. What we had packed could be thrown away, see docs/git-packs.md.
    assert loose(a.repo, "objects") == objects
    # The next visits find all as it was: a branch that is rewritten, one that is gone, and a new one.
    old = b.git("rev-parse", "HEAD")
    new = b.commit("other", "--amend")
    b.git("branch", "two")
    assert world.send()["said"]["done"] == 2
    b.git("branch", "-D", "two")
    world.send()
    found = a.names()
    assert found["refs/shared/b/heads/one"] == new
    assert "refs/shared/b/heads/two" not in found and old in found.values()


@pytest.mark.parametrize(
    ("lies", "goes"),
    [
        ("nowhere else", False),
        ("in a branch of that machine", True),
        ("in a later state of it", True),
        ("on the published line", True),
        ("in a branch of the place itself", False),
        ("in the open work of that machine", False),
        ("in a branch of another machine", False),
        ("in the same commit under another name from before", False),
        ("behind a name that is damaged", False),
        ("behind a folder that nobody may read", False),
        ("behind a link into a folder that is not there", False),
    ],
)
def test_the_name_of_a_state_goes_only_if_its_commit_lies_in_one_that_stays(
    world: World, lies: str, goes: bool
) -> None:
    """A branch of the place can be deleted there and leaves nothing. Open work is taken anew every few minutes."""
    a = world.a
    tree = a.git("rev-parse", "HEAD^{tree}")
    state = a.git("commit-tree", "-p", "HEAD", "-m", "the state", tree)
    after = a.git("commit-tree", "-p", state, "-m", "what came after it", tree)
    before = "refs/shared/b/before/heads/fix/20261224T010203Z-0123456789ab"
    a.git("update-ref", before, state)
    where = {
        "in a branch of that machine": "refs/shared/b/heads/other",
        "in a later state of it": "refs/shared/b/before/heads/x/20261225T010203Z-0123456789ab",
        "on the published line": "refs/remotes/origin/main",
        "in a branch of the place itself": "refs/heads/mine",
        "in the open work of that machine": "refs/shared/b/open/shop-1a2b",
        "in a branch of another machine": "refs/shared/c/heads/other",
        "in the same commit under another name from before": "refs/shared/b/before/heads/y/20261225T010203Z-0123456789ab",
    }.get(lies, "refs/shared/b/heads/other" if "behind" in lies else "")
    if where:
        a.git("update-ref", where, state if "same commit" in lies else after)
    if "behind" in lies:
        lost = a.repo / ".git/refs/shared/b/heads/lost"
        if "damaged" in lies:
            lost.write_text("no number\n")
        elif "folder" in lies:
            lost.mkdir(0)
        else:
            lost.symlink_to(world.base / "gone/x")
        world.patch.setenv("HOME", str(a.home))
        names = loose(a.repo, "refs/shared/b/before")
        said = shared_tidy.tidy(a.config, a.repo)
        if "folder" in lies:
            lost.chmod(0o700)
        # Nothing is packed either.
        assert said == {"why": shared_tidy.UNSURE}
        assert names and loose(a.repo, "refs/shared/b/before") == names
    else:
        assert (tidy(world)["went"] == {before: state}) is goes
        assert (before in a.names()) is not goes


def test_no_commit_ever_loses_its_last_name(world: World) -> None:
    """Many states that lie in each other in every way, from three machines, and each day some branches move or go."""
    a, chance = world.a, random.Random(25)
    tree = a.git("rev-parse", "HEAD^{tree}")
    made = [a.git("rev-parse", "HEAD")]
    went = 0
    for day in range(6):
        for n in range(14):
            made.append(
                a.git(
                    "commit-tree",
                    *("-p", chance.choice(made[-9:])),
                    *("-m", f"{day} {n}", tree),
                )
            )
            machine = chance.choice("bcd")
            name = f"heads/b{chance.randrange(4)}"
            if chance.random() < 0.6:
                name = f"before/{name}/202612{10 + day}T0102{n:02}Z-{made[-1][:12]}"
            a.git("update-ref", f"refs/shared/{machine}/{name}", made[-1])
        went += len(tidy(world)["went"])
        assert not tidy(world)["went"]
    assert went > 5 and sum("/before/" in ref for ref in a.names()) > 5


def test_it_is_done_once_a_night_and_never_while_the_room_is_paused(
    world: World,
    capsys: pytest.CaptureFixture[str],
    clock: Callable[[int], None],
) -> None:
    a, b = world.a, world.b
    begun: list[str] = []

    def away(code: str, *_: object) -> None:
        begun.append(code)

    world.patch.setattr(migration_view, "away", away)
    b.git("switch", "-qc", "one")
    b.commit("one")
    world.send()
    b.commit("two", "--amend")
    world.send()
    b.git("branch", "two", world.a.names()[next(x for x in a.names() if "/before/" in x)])  # fmt: skip
    world.send()
    world.patch.setenv("HOME", str(a.home))
    # Another project holds our starts, as docs/room.md tells it to.
    pause = a.home / "pause"
    own = room.proposal(a.config).replace("~/check-room/pause", str(pause))
    a.config.host_toml.write_text(a.config.host_toml.read_text() + own)
    theirs = os.open(pause, os.O_RDWR | os.O_CREAT)
    fcntl.flock(theirs, fcntl.LOCK_SH)
    assert room.paused(a.config)

    def visits() -> int:
        begun.clear()
        for _ in "123":
            shared_tidy.begins(a.config)
        return len(begun)

    def later(seconds: float, *keys: str) -> None:
        kept = shared.kept(a.config, shared_tidy.KEPT)
        for row in (kept, *kept.get("repos", {}).values()):
            for key in keys:
                row[key] = row.get(key, 0) - seconds
        shared.keep(a.config, shared_tidy.KEPT, kept)

    # Never by day. It is no try either, so the first visit at night starts it.
    for hour in (0, 4, 5, 6, 11, 15, 23):
        clock(hour)
        assert visits() == 0, hour
    shared_tidy.reader()
    assert not shared.kept(a.config, shared_tidy.KEPT)
    clock(2)
    # Of several visits at one moment one starts it, and after a pause it is tried again in a quarter of an hour.
    assert visits() == 1 and "shared_tidy import reader" in begun[0]
    shared_tidy.reader()
    assert loose(a.repo, "refs/shared") and visits() == 0
    later(shared_tidy.AGAIN_S, "tried")
    assert visits() == 1
    os.close(theirs)
    assert not room.paused(a.config)
    # What began at night does not go on by day.
    clock(4)
    shared_tidy.reader()
    assert loose(a.repo, "refs/shared")
    clock(2)
    # Somebody else is at it: then this one leaves at once.
    lock = shared.file(a.config, "tidy.lock")
    with files.exclusive_lock(lock, timeout_s=0):
        shared_tidy.reader()
    assert loose(a.repo, "refs/shared")
    shared_tidy.reader()
    assert not loose(a.repo, "refs/shared")
    later(shared_tidy.AGAIN_S, "tried")
    assert visits() == 0
    capsys.readouterr()
    assert commits.run([]) == 0
    said = capsys.readouterr().out
    assert "The names were last put together 0 min ago" in said
    assert (
        "1 state from before went then, because its commit also lies" in said
        and "No commit went." in said
    )
    # The next night, and a repository that can't be read holds up no other one.
    later(3 * 3600, "at", "tried")
    assert visits() == 0
    later(18 * 3600, "at", "tried")
    assert visits() == 1


def test_what_failed_is_never_said_to_be_done(
    world: World,
    capsys: pytest.CaptureFixture[str],
    clock: Callable[[int], None],
) -> None:
    a, now = world.a, time.time()
    world.send()
    world.patch.setenv("HOME", str(a.home))
    clock(2)
    head, old = a.git("rev-parse", "HEAD"), "refs/shared/b/before/heads/x/20261225T010203Z-0123456789ab"  # fmt: skip
    a.git("update-ref", old, head)
    # Git has lost its power in the middle of it.
    lock = a.repo / ".git/packed-refs.lock"
    lock.touch()

    def said(night: float) -> str:
        world.patch.setattr(time, "time", lambda: now + night * 86_400)
        shared_tidy.reader()
        capsys.readouterr()
        commits.run([])
        return capsys.readouterr().out

    failed = f"In 1 of 1 repositories the last try failed, such as {a.repo}: Git or the disk refused it. No name went there"
    out = said(0)
    assert "The names could not be put together yet." in out and failed in out
    assert "last put together" not in out and old in a.names()
    lock.unlink()
    out = said(1)
    assert "last put together 0 min ago" in out and "the last try" not in out
    assert "1 state from before went then" in out and old not in a.names()
    # The night after that it fails again. What was done, and when, stays true.
    lock.touch()
    a.git("update-ref", "refs/shared/b/heads/new", head)
    out = said(2)
    assert "last put together 24 h ago" in out or "last put together 1 day" in out
    assert "1 state from before went then" in out and failed in out

    # Whatever is no project any more says nothing, at once and for good.
    def none(_: object) -> dict[Path, Path]:
        return {}

    world.patch.setattr(shared, "repositories", none)
    commits.run([])
    assert "the last try" not in capsys.readouterr().out
    said(3)
    assert not shared.kept(a.config, shared_tidy.KEPT)["repos"]


def test_if_the_names_cannot_be_put_together_none_goes(world: World) -> None:
    """What went would be in no list, because the night counts as failed."""
    a = world.a
    old = "refs/shared/b/before/heads/x/20261225T010203Z-0123456789ab"
    a.git("update-ref", old, "HEAD")
    a.git("update-ref", "refs/shared/b/heads/x", "HEAD")
    world.patch.setenv("HOME", str(a.home))

    def fails(_: Path) -> None:
        raise HarnessError("leak_git_failed")

    world.patch.setattr(shared_git, "pack_names", fails)
    with pytest.raises(HarnessError):
        shared_tidy.tidy(a.config, a.repo)
    assert old in a.names()


def test_after_a_visit_it_really_begins(world: World) -> None:
    a, b = world.a, world.b
    (a.home / "tidies").write_text(zone(2))
    b.git("switch", "-qc", "one")
    b.commit("one")
    world.send()
    until = time.monotonic() + 120  # On a full machine a process without any hurry takes a while to begin.
    while loose(a.repo, "refs/shared") and time.monotonic() < until:
        time.sleep(0.1)
    assert not loose(a.repo, "refs/shared") and ours(a.names())


# --- by itself ----------------------------------------------------------------------------------------------------------


def test_after_a_hook_it_goes_by_itself(world: World) -> None:
    a, b = world.a, world.b
    world.patch.setenv("HOME", str(b.home))
    started: list[str] = []
    world.patch.setattr(migration_view, "away", started.append)
    world.patch.setattr(shared_send, "LOOKS_S", 0.05)
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    shared_wake.wakes(b.config.state)
    shared_wake.wakes(b.config.state)
    assert len(started) == 1
    world.patch.setattr(shared_send, "STAYS_S", 0)
    shared_send.reader()
    assert ours(a.names()) == {"refs/shared/b/heads/one": oid}
    # Whoever has set no place is asked again only much later.
    b.settings("a", place="")
    shared_send.reader()
    started.clear()
    (b.config.state / "shared/off").unlink()
    shared_wake.wakes(b.config.state)
    assert not started


def test_a_hook_goes_on_whatever_happens(world: World) -> None:
    world.patch.setenv("HOME", str(world.b.home))
    state = world.b.config.state
    state.mkdir(parents=True, exist_ok=True)
    (state / "shared").write_text("no folder")
    started: list[str] = []
    world.patch.setattr(migration_view, "away", started.append)
    shared_wake.at_event(state)
    (state / "shared").unlink()
    world.patch.setenv("HARNESS_RADAR", "0")
    shared_wake.at_event(state)
    assert not started
    world.patch.delenv("HARNESS_RADAR")
    shared_wake.at_event(state)
    assert started


def test_wrong_settings_do_not_start_a_process_at_each_hook(world: World) -> None:
    b = world.b
    world.patch.setenv("HOME", str(b.home))
    b.config.host_toml.write_text("[machines.a]\nssh = 1\ncommits = true\n")
    b.config.state.mkdir(parents=True, exist_ok=True)
    started: list[str] = []
    world.patch.setattr(migration_view, "away", started.append)
    for _ in range(5):
        shared_wake.wakes(b.config.state)
        shared_send.reader()
    assert len(started) == 1
    off = b.config.state / "shared/off"
    assert 500 < time.time() - off.stat().st_mtime < shared_wake.OFF_S


def test_the_place_sends_its_own_commits_elsewhere_and_nothing_else_changes(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, c = world.a, world.b, world.c
    text = a.config.host_toml.read_text()
    a.config.host_toml.write_text(
        text.replace("[machines.b]", "[machines.b]\ncopy = true")
    )
    a.git("switch", "-qc", "of-a")
    c.git("switch", "-qc", "of-c")
    mine, theirs = a.commit("of a"), c.commit("of c")
    world.send(c)
    world.patch.setenv("HOME", str(a.home))
    world.patch.setattr(shared_send, "STAYS_S", 0)
    started: list[str] = []
    world.patch.setattr(migration_view, "away", started.append)
    shared_wake.wakes(a.config.state)
    assert started
    shared_send.reader()
    # What others have sent goes no further, so nothing goes round in circles.
    assert ours(b.names()) == {"refs/shared/a/heads/of-a": mine}
    assert theirs in a.names().values()
    # `b` is asked for no notes, and is not the place for anybody.
    assert not (a.config.state / "memory").exists() and not shared.place(a.config)

    def says(who: Machine, *args: str) -> str:
        world.patch.setenv("HOME", str(who.home))
        capsys.readouterr()
        commits.run([*args])
        return capsys.readouterr().out

    said = says(a)
    assert "from c: " in said and "The commits of this machine go to b." in said
    assert {"here", "place", "repositories"} <= json.loads(says(a, "--json")).keys()
    # `b` says as well what has come to it, and how its own night went.
    failed = {"tried": 1.0, "why": shared_tidy.UNSURE}
    shared.keep(b.config, shared_tidy.KEPT, {"repos": {str(b.repo): failed}})
    said = says(b)
    assert commits.run([]) == 1
    assert "from a: 1 branch\n" in said and "a name there can't be read" in said
    assert "the place for all is a." in said and "this machine go to a." in said

    def set_(machine: str, word: str) -> None:
        text = a.config.host_toml.read_text()
        if f"[machines.{machine}]" not in text:
            text += TABLE.format(table="machines", name=machine)
        head = f"[machines.{machine}]\n"
        a.config.host_toml.write_text(text.replace(head, f"{head}{word} = true\n"))

    # The place may name itself, as in a file that is the same on all machines.
    set_("a", "commits")
    mine = a.commit("of a, later")
    world.patch.setenv("HOME", str(a.home))
    shared_send.reader()
    assert ours(b.names())["refs/shared/a/heads/of-a"] == mine
    assert not (a.config.state / "memory").exists()
    # With two others nobody knows which one is meant. Then nothing goes, that is said, and all that is sent arrives.
    set_("c", "copy")
    a.commit("of a, last")
    shared_send.reader()
    assert ours(b.names())["refs/shared/a/heads/of-a"] == mine
    said = says(a)
    assert (
        "Nothing goes from here: `copy = true` stands in host.toml with b and c" in said
    )
    assert "from c: " in said and commits.run(["send"]) == 1
    theirs = c.commit("of c, later")
    world.send(c)
    assert theirs in a.names().values()
    # The same file on all machines: `copy` says nothing to those that are not the place.
    shared_file = a.config.host_toml.read_text()
    b.config.host_toml.write_text(shared_file + TABLE.format(table="machines", name="x"))  # fmt: skip
    goal = shared.goal(b.config)
    assert goal and goal.name == "a"
    # Who doesn't know its own name can be the place itself. It asks nobody for anything.
    with neighbours.writing(b.config.state) as db:
        neighbours_keep(db, "")
    assert shared.goal(b.config) is None and shared.NO_NAME in says(b)


# --- what a person sees -------------------------------------------------------------------------------------------------


def test_what_the_owner_typed_is_found_on_every_machine(
    world: World, t3_tables: str
) -> None:
    def say(who: Machine, ago: int, text: str, role: str = "user", **more: str) -> None:
        at, said = shared_words._utc(time.time() - ago), {"text": text, **more}  # pyright: ignore[reportPrivateUsage]
        row = (os.urandom(4).hex(), "t", None, role, 0, at, at, json.dumps(said))
        with closing(sqlite3.connect(who.db)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?,?,?,?,?)", row)  # fmt: skip

    def at(one: Machine) -> None:
        world.patch.setenv("HOME", str(one.home))

    world.introduce()
    for one in (world.a, world.b, world.c):
        with closing(sqlite3.connect(one.db)) as db, db:
            db.executescript("DROP TABLE projection_projects;" + t3_tables)
            db.execute("INSERT INTO orchestration_v2_projection_threads VALUES('t', NULL, 'Beds', '1', NULL, '{}')")  # fmt: skip
        one.config.history_toml.write_text('time_zone = "UTC"\n')
        say(one, 90, "It is up. Shall I paint it? I would.", "assistant")
        say(one, 177 - ord(one.name), f"typed on {one.name}")
        say(one, 70, "said by a script", creationSource="mcp")
        say(one, 70, "came with a thread", creationSource="server")
        at(one)
        history.write(Homes(one.home / "x", one.home / "y"))
        shared_words.settle()
    for n, x in enumerate(("Pq8w" + "E3nBv6", "password: Xk7", "use Xk7")):
        say(world.b, 7 + n, x + ("vQ9zLm2" + "TtR4") * (n > 0))
    for one in (world.c, world.b, world.c):
        at(one)
        shared_words.visit(one.config, shared.place(one.config) or pytest.fail())
    hits = history_find.find((), owner=True).hits
    assert [(hit.text.replace("possible ", ""), hit.machine) for hit in hits] == [
        *(("password: [password removed]", "b"), ("use [password removed]", "b")),
        *((f"typed on {x}", x * (x != "c")) for x in "cba"),
    ]
    assert hits[-1].before == "Shall I paint it?"
    # A machine that can't be asked is named, and one that only takes runs gets nothing.
    seen = (said := world.c.config.state / "said/seen.json").read_text()
    said.write_text(seen.replace('"at": 1', '"at": -1'))
    world.cut("255")
    asked = history_find.find((), owner=True).asked
    assert asked[1].startswith("NOT in it: what was typed on a since")
    known = (toml := world.a.config.host_toml).read_text()
    toml.write_text(known.replace("s.c]\n", "s.c]\nno_vault = true\n"))
    with pytest.raises(shared.No, match="only takes runs"):
        shared_words.visit(one.config, shared.place(one.config) or pytest.fail())
    # The place doesn't stand in its own settings.
    at(world.a)
    assert {x.machine for x in history_find.find((), owner=True).hits} == {"", "b"}


def neighbours_keep(db: Any, name: str) -> None:
    from harness_core.neighbours_list import keep

    keep(db, time.time(), called=name)
