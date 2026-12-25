"""Every commit goes to one place by itself. Each machine is a home folder of its own, with a stand-in for ssh.

`a` is the place. `b` and `c` have a clone of the same repository each, and `h` is a helper."""

import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from harness_cli import commits
from harness_core import (
    files,
    machines,
    migration_view,
    neighbours,
    paths,
    shared,
    shared_send,
    shared_service,
    shared_take,
    shared_wake,
)
from harness_core.errors import HarnessError
from harness_core.neighbours_list import digest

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
from harness_core import shared, shared_git, shared_take
word = os.environ.get("LAUNCH", "")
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


def test_the_same_from_two_machines_at_one_moment(world: World) -> None:
    a = world.a
    made: dict[str, str] = {}
    for one in (world.b, world.c):
        one.git("switch", "-qc", "same/name")
        made[f"refs/shared/{one.name}/heads/same/name"] = one.commit(one.name)

    def go(one: Machine) -> int:
        run = [str(one.home / ".local/bin/harness"), "commits", "send"]
        env = {**os.environ, "HOME": str(one.home)}
        return subprocess.run(run, env=env, capture_output=True).returncode

    with ThreadPoolExecutor(4) as pool:
        assert [*pool.map(go, (world.b, world.c) * 2)] == [0] * 4
    assert ours(a.names()) == made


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


def test_the_place_gets_no_number_that_was_not_listed(world: World) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    b.commit("one")
    below = b.commit("two")
    b.commit("three")
    hidden = b.commit("a key in a file")
    b.git("update-ref", "refs/t3/checkpoints/x", hidden)
    b.git("reset", "-q", "--hard", "HEAD~1")
    b.git("config", "uploadpack.allowAnySHA1InWant", "true")
    for number in (below, hidden):
        (a.home / "wants").write_text(number)
        world.cut("greedy")
        assert "Git could not fetch it" in world.send()["why"]
        a.git("for-each-ref", "refs/got")
    ran = subprocess.run(["git", "cat-file", "-e", hidden], cwd=a.repo)
    assert ran.returncode and not a.names("refs/got")
    assert "said" in world.send()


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


def test_of_open_work_only_the_last_state_is_kept(world: World) -> None:
    a, b = world.a, world.b
    states: list[str] = []
    for n in range(3):
        states.append(b.commit(f"open {n}"))
        b.git("update-ref", "refs/harness/open/shop-1a2b", states[-1])
        b.git("reset", "-q", "--hard", "HEAD~1")
        world.send()
        assert ours(a.names()) == {"refs/shared/b/open/shop-1a2b": states[-1]}
    b.git("update-ref", "-d", "refs/harness/open/shop-1a2b")
    world.send()
    ((ref, oid),) = ours(a.names()).items()
    assert ref.startswith("refs/shared/b/before/open/shop-1a2b/") and oid == states[-1]


def test_what_is_published_needs_no_name(world: World) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    world.send()
    a.git("update-ref", "refs/remotes/origin/main", oid)
    b.git("branch", "two")
    world.send()
    # The first one stays until it is cleaned up. The second one is not made anew.
    assert a.names() == {"refs/shared/b/heads/one": oid} | {
        ref: one for ref, one in a.names().items() if ref.endswith("/main")
    }
    b.git("switch", "-q", "main")
    b.git("branch", "-qD", "one", "two")
    world.send()
    assert not ours(a.names())


@pytest.mark.parametrize("clock", ["past", "future"])
def test_a_wrong_clock_at_the_place_loses_nothing(world: World, clock: str) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    made = [b.commit("0")]
    world.send()
    for n in "12":
        made.append(b.commit(n, "--amend"))
        world.cut(clock)
        assert "said" in world.send()
    assert sorted(ours(a.names()).values()) == sorted(made)
    assert all(shared.named(ref) for ref in a.names())


# --- days that go wrong -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "why"),
    [
        ("255", "no connection"),
        ("127", "no harness there"),
        ("2", "its harness is too old for this"),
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


def test_the_place_is_restarted_in_the_middle_of_it(world: World) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    first = b.commit("one")
    world.send()
    second = b.commit("two", "--amend")
    world.cut("stops", "stops")
    for _ in "12":
        assert "away" in world.send()
        # It is named under `before` already, and still has its own name as well.
        assert [*ours(a.names()).values()] == [first, first]
    assert "said" in world.send()
    assert sorted(ours(a.names()).values()) == sorted([first, second])
    a.git("fsck", "--connectivity-only")


def test_a_damaged_name_is_said_and_holds_up_no_other_one(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git leaves it out of its answer, as if it was not there. It is not deleted."""
    a, b = world.a, world.b
    b.git("branch", "one", b.commit("one"))
    b.git("branch", "two", b.commit("two"))
    world.send()
    kept = a.names()
    (b.repo / ".git/refs/heads/one").write_text("no number\n")
    (b.repo / ".git/refs/heads/two").write_text("1" * 40 + "\n")
    new = b.commit("three")
    said = world.send()["said"]
    assert said["damaged"] == ["one", "two"]
    assert a.names() == kept | {"refs/shared/b/heads/main": new}
    assert commits.run([]) == 1
    out = capsys.readouterr().out
    assert "Git can't read 2 here, such as one" in out
    # At the place Git refuses to take anything in as long as one name there is damaged. That is said each time, and
    # nobody repairs it without a person.
    b.git("update-ref", "-d", "refs/heads/two")
    (b.repo / ".git/refs/heads/one").write_text(kept["refs/shared/b/heads/one"] + "\n")
    lost = a.repo / ".git/refs/shared/b/heads/main"
    lost.write_text("no number\n")
    b.git("branch", "four", b.commit("four"))
    assert "bad object refs/shared/b/heads/main" in world.send()["why"]
    lost.unlink()
    said = world.send()["said"]
    assert not said["there"] and not said["damaged"]
    lost.write_text("no number\n")
    assert world.send()["said"]["there"] == ["refs/shared/b/heads/main"]
    assert commits.run([]) == 1
    assert "Git can't read 1 there" in capsys.readouterr().out


def test_a_file_that_is_no_branch_holds_up_no_other_one(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file manager or a backup leaves a second copy beside a branch, under a name that Git does not allow."""
    a, b = world.a, world.b
    world.send()
    (b.repo / ".git/refs/heads/main 2").write_text(b.git("rev-parse", "HEAD") + "\n")
    new = b.commit("two")
    assert world.send()["said"]["damaged"] == ["main 2"]
    assert a.names() == {"refs/shared/b/heads/main": new}
    assert commits.run([]) == 1
    assert "Git can't read 1 here, such as main 2" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("a\u200db", "a\\u200db"),
        ("a\u00a0b", "a\\xa0b"),
        ("a\u2028b", "a\\u2028b"),
        ("a\udcffb", "a\\xffb"),
    ],
)
def test_a_branch_with_a_sign_that_nobody_sees_holds_up_no_other_one(
    world: World, capsys: pytest.CaptureFixture[str], name: str, shown: str
) -> None:
    """Git allows it, and nothing at the place could show it. So a person is told, and gives it another name."""
    a, b = world.a, world.b
    b.git("switch", "-qc", name)
    oid = b.commit("one")
    b.git("branch", "two")
    said = world.send()["said"]
    assert said["odd"] == [shown] and not said["damaged"]
    assert ours(a.names()) == {"refs/shared/b/heads/two": oid}
    assert commits.run([]) == 1
    out = capsys.readouterr().out
    assert (
        f"1 can't go because of a sign in the name that nobody sees, such as {shown}."
        in out
    )
    b.git("branch", "-m", "three")
    assert not world.send()["said"]["odd"]
    assert ours(a.names())["refs/shared/b/heads/three"] == oid
    assert commits.run([]) == 0


@pytest.mark.parametrize("name", ["heads/fix/one", "harness/open/shop-1a2b"])
def test_nothing_is_taken_for_deleted_while_git_cannot_read_all_names(
    world: World, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """Of a folder that nobody may open Git says nothing at all."""
    a, b = world.a, world.b
    b.git("update-ref", f"refs/{name}", b.commit("one"))
    world.send()
    kept = a.names()
    folder = (b.repo / ".git/refs" / name).parent
    folder.chmod(0)
    try:
        new = b.commit("two")
        said = world.send()["said"]
        assert "Git cannot read every branch here" in said["doubt"]
        assert a.names() == kept | {"refs/shared/b/heads/main": new}
        assert commits.run([]) == 1
        assert "Git cannot read every branch here" in capsys.readouterr().out
    finally:
        folder.chmod(0o755)
    assert not world.send()["said"]["doubt"]


def test_what_the_place_says_cannot_write_into_the_screen(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.cut("liar")
    world.send()
    commits.run([])
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\nFAKE" not in out and "0 names are there" in out


def test_why_it_did_not_go_arrives_also_from_the_middle(world: World) -> None:
    """Git at this end still waits for the next word of the other one, and takes some of what comes for that."""
    world.b.commit("one")
    world.cut("breaks")
    assert world.send()["why"] == "a says: Git could not fetch it (this very reason)"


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


def test_what_can_go_in_a_moment_goes_soon(world: World) -> None:
    """Another machine is just being served. That is no reason to stay away for an hour."""
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    lock = f"{digest(str(a.repo / '.git'))}.lock"
    (a.config.state / "shared").mkdir(parents=True, mode=0o700)
    with files.exclusive_lock(a.config.state / "shared" / lock):
        world.cut("busy")
        row = world.send()
    assert "just taking the commits of another machine" in row["why"]
    place, repos = shared.place(b.config), shared.repositories(b.config)
    assert place and row["tries"] == 1
    assert not shared_send.go(b.config, place, repos, all_=False)
    world.patch.setattr(shared_send, "AGAIN_S", (0,))
    assert shared_send.go(b.config, place, repos, all_=False)
    assert ours(a.names()) == {"refs/shared/b/heads/one": oid}
    assert "tries" not in world.send()


def test_a_full_disk_takes_nothing_and_says_so(world: World) -> None:
    world.b.git("switch", "-qc", "one")
    oid = world.b.commit("one")
    world.cut("full")
    assert "GB free" in world.send()["why"]
    assert not world.a.names()
    world.send()
    assert ours(world.a.names()) == {"refs/shared/b/heads/one": oid}


def test_a_damaged_repository_holds_up_no_other_one(world: World) -> None:
    a, b = world.a, world.b
    for one in (a, b):
        other = one.repo.with_name("other")
        if one is a:
            one.git("init", "-q", "-b", "main", str(other), at=one.home)
            one.commit("another beginning", at=other)
        else:
            one.git(
                "clone", "-q", str(a.repo.with_name("other")), str(other), at=b.home
            )
        one.project(other)
    lost = a.repo / ".git/refs/shared/b/heads/lost"
    lost.parent.mkdir(parents=True)
    lost.write_text("1" * 40 + "\n")
    b.git("switch", "-qc", "one", at=b.repo.with_name("other"))
    oid = b.commit("one", at=b.repo.with_name("other"))
    assert world.send()["why"].startswith("a says: ")
    there = a.git("for-each-ref", "--format=%(objectname)", "refs/shared/b/heads/one", at=a.repo.with_name("other"))  # fmt: skip
    assert there == oid


# --- who may, and which repository --------------------------------------------------------------------------------------


def test_a_machine_is_known_by_what_the_place_has_left_on_it(world: World) -> None:
    a, b = world.a, world.b
    assert "said" in world.send() and world.asked("secret") == 1
    held = world.secret(b)["secret"]
    kept = shared.kept(a.config, "secrets.json")["b"]
    # The place keeps nothing with which somebody could show it.
    assert held not in json.dumps(kept) and len(held) == 64
    own = b.config.state / "shared/secret.json"
    assert own.stat().st_mode & 0o777 == 0o600
    # It is in no other file, in no command, and in nothing that is said.
    assert held not in (world.base / "argv").read_text()
    with_it = [x for x in world.base.rglob("*") if x.is_file() and held.encode() in x.read_bytes()]  # fmt: skip
    assert with_it == [own]
    world.send()
    assert world.asked("secret") == 1


def test_whoever_takes_the_name_of_another_one_gets_nothing(world: World) -> None:
    """A helper has a login at the place, and here even the settings and the name of a machine."""
    a, h = world.a, world.h
    h.git("switch", "-qc", "one")
    h.commit("one")
    assert "no machine in [machines] there is called" in world.send(h)["why"]
    with neighbours.writing(h.config.state) as db:
        neighbours_keep(db, "b")
    for _ in "12":
        assert world.send(h)["why"] == "a says: it has just left a new secret on b"
    assert not world.secret(h) and world.secret(world.b)
    # One that stands in both tables is a helper, and so is one that is only called otherwise.
    for names, leads in (("bh", {}), ("h", {"b": "h"})):
        a.settings("b", "c", place="", helpers=names)
        world.leads(leads)
        assert "b is a helper there" in world.send(h)["why"]
    assert not a.names()


def test_a_copy_of_a_machine_is_not_that_machine(world: World) -> None:
    """A disk image or a restored backup brings the secret along. It holds only until the machine is started anew."""
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    world.send()
    copy = Machine.__new__(Machine)
    copy.name, copy.home = "d", world.base / "d"
    shutil.copytree(b.home, copy.home, symlinks=True)
    copy.repo, copy.config = copy.home / "Documents/shop", paths.resolve({"HOME": str(copy.home)})  # fmt: skip
    (copy.home / "boot").write_text("another start")
    with closing(sqlite3.connect(copy.home / ".t3/userdata/statev2.sqlite")) as db:
        db.execute("UPDATE projection_projects SET workspace_root = ?", (str(copy.repo),))  # fmt: skip
        db.commit()
    assert world.secret(copy) == world.secret(b)
    copy.commit("of the copy")
    assert "why" in world.send(copy)
    assert ours(a.names()) == {"refs/shared/b/heads/one": oid}
    # The real one is let in as before, also after that.
    again = b.commit("goes on")
    assert "said" in world.send()
    assert ours(a.names()) == {"refs/shared/b/heads/one": again}
    # If the name leads to the new machine, that one takes the place of the old one by itself.
    world.leads({"b": "d"})
    world.later()
    assert "said" in world.send(copy)
    assert "why" in world.send()
    world.later()
    assert "said" in world.send(copy)


def test_after_a_new_start_and_with_an_old_secret_it_gets_a_new_one(
    world: World,
) -> None:
    b = world.b
    world.send()
    first = world.secret(b)
    (b.home / "boot").write_text("the second start")
    world.later()
    assert "said" in world.send() and world.secret(b) != first
    shared.keep(b.config, "secret.json", first | {"boot": "the second start"})
    world.later()
    assert "said" in world.send() and world.secret(b) != first


def test_two_visits_do_not_take_the_secret_of_each_other(world: World) -> None:
    """After a new start both have none. The second one arrives when the first one has just got its own."""
    a, b = world.a, world.b
    world.patch.setenv("HOME", str(a.home))

    def comes(secret: str) -> str:
        return shared.caller(a.config, {"who": {"name": "b", "secret": secret}})

    with pytest.raises(shared.Again):
        comes("")
    first = world.secret(b)["secret"]
    for wrong in ("", "0" * 64):
        with pytest.raises(shared.Again):
            comes(wrong)
    assert world.secret(b)["secret"] == first and world.asked("secret") == 1
    assert comes(first) == "b"
    # Whoever still has none at the next try has lost it, and gets another one.
    world.later()
    with pytest.raises(shared.Again):
        comes("")
    assert world.secret(b)["secret"] != first
    # The clock of the place was put back since.
    kept = shared.kept(a.config, "secrets.json")
    kept["b"]["at"] = time.time() + 9000
    shared.keep(a.config, "secrets.json", kept)
    with pytest.raises(shared.Again):
        comes("")
    assert world.asked("secret") == 3


def test_the_place_cannot_sign_in_to_a_machine(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    (world.base / "cut-secret").write_text("255 2")
    for why in ("no connection", "its harness is too old for this"):
        said = world.send()["away"]
        assert said == f"a says: it can't sign in to b to see who that is ({why}), and tries again"  # fmt: skip
    assert commits.run([]) == 1
    out = capsys.readouterr().out
    assert out.count("a took nothing 0 min ago: a says: it can't sign in to b") == 1
    place = shared.place(b.config)
    assert place and not a.names()
    # Nobody has to do anything. It goes by itself once that works.
    world.patch.setattr(shared_send, "AGAIN_S", (0,))
    assert shared_send.go(b.config, place, shared.repositories(b.config), all_=False)
    assert ours(a.names()) == {"refs/shared/b/heads/one": oid}


def test_two_visits_of_a_new_machine_at_one_moment(world: World) -> None:
    b = world.b
    more = [second_project(world, name) for name in ("other", "third")]
    world.send()
    rows = shared.kept(b.config, "sent.json")
    assert all("said" in rows[str(at / ".git")] for at in (b.repo, *more))
    # They have come without a secret, and one was left for all of them.
    assert world.asked("secret") == 1


def test_one_that_does_not_know_its_name_says_so(world: World) -> None:
    b = world.b
    with neighbours.writing(b.config.state) as db:
        db.execute("DELETE FROM kept WHERE name = 'called'")
    assert "doesn't know yet what the others call it" in world.send()["away"]
    assert not world.asked("b a")


def test_a_helper_can_never_be_the_place(world: World) -> None:
    b = world.b
    # Also under another name.
    b.config.host_toml.write_text(
        b.config.host_toml.read_text() + TABLE.format(table="helpers", name="other")
    )
    world.leads({"other": "a"})
    with pytest.raises(HarnessError, match="machine_settings_invalid"):
        shared.place(b.config)
    b.settings("a", "c")
    world.leads({})
    shared._goal.cache_clear()  # pyright: ignore[reportPrivateUsage]
    text = TABLE.format(table="helpers", name="a")
    b.config.host_toml.write_text(b.config.host_toml.read_text() + text)
    with pytest.raises(HarnessError, match="machine_settings_invalid"):
        shared.place(b.config)
    b.config.host_toml.write_text(text + "commits = true\n")
    assert shared.place(b.config) is None
    b.settings("a", "c", place="")
    assert shared.place(b.config) is None
    b.config.host_toml.unlink()
    assert shared.place(b.config) is None


def test_a_fork_and_a_second_checkout_are_not_mixed_up(world: World) -> None:
    a, b = world.a, world.b
    # Elsewhere under another name, but its address names the very folder there.
    b.git("remote", "set-url", "origin", f"ssh://x@a{a.repo}")
    said = shared.about(b.repo) | {"name": "called_otherwise"}
    world.patch.setenv("HOME", str(a.home))
    assert shared.find(a.config, said) == a.repo
    stranger = said | {"name": "fork", "remotes": ["example.org/else/fork"]}
    with pytest.raises(shared.No, match="neither its name nor its address"):
        shared.find(a.config, stranger)
    twice = a.repo.parent / "copy/shop"
    twice.parent.mkdir()
    a.git("clone", "-q", str(a.repo), str(twice))
    a.project(twice)
    (a.config.state / "shared/first.json").unlink(missing_ok=True)
    assert shared.find(a.config, said) == a.repo
    with pytest.raises(shared.No, match="more than once"):
        shared.find(a.config, said | {"name": "shop", "remotes": []})
    with pytest.raises(shared.No, match="no project of T3 there"):
        shared.find(a.config, said | {"first": "1" * 40})
    for wrong in ({}, said | {"first": "x"}, said | {"remotes": 3}):
        with pytest.raises(shared.No, match="can't be read"):
            shared.find(a.config, wrong)


def test_of_two_clones_on_one_machine_the_first_one_counts(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = world.a, world.b
    second = b.home / "Documents/copy/shop"
    second.parent.mkdir()
    b.git("clone", "-q", str(a.repo), str(second))
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    b.git("switch", "-qc", "two", at=second)
    other = b.commit("two", at=second)
    b.project(second)
    for _ in "12":
        world.patch.setenv("HOME", str(b.home))
        place = shared.place(b.config)
        assert place
        rows = shared_send.now(b.config, place)
        assert "said" in rows[str(b.repo / ".git")]
        why = rows[str(second / ".git")]["why"]
        assert why == f"{b.repo} holds the same repository, and that one goes"
        assert commits.run([]) == 1
        assert f"  {second}: does not go: {b.repo} holds" in capsys.readouterr().out
        assert ours(a.names()) == {"refs/shared/b/heads/one": oid}
    # Once the first one is gone, the second one takes its place, and nothing is lost.
    b.repo.rename(b.home / "gone")
    world.send()
    found = ours(a.names())
    assert found.pop("refs/shared/b/heads/two") == other
    assert [*found.values()] == [oid]


def test_a_fork_that_is_added_later_is_found(world: World) -> None:
    a, b = world.a, world.b
    world.send()
    fork = a.repo.with_name("fork")
    a.git("clone", "-q", str(a.repo), str(fork))
    a.project(fork)
    said: dict[str, Any] = shared.about(b.repo) | {"name": "fork", "remotes": []}
    world.patch.setenv("HOME", str(a.home))
    assert shared.find(a.config, said) == fork


def test_a_folder_that_was_begun_anew_is_known_again(world: World) -> None:
    """At first it is another repository. Then somebody clones a fork into the same folder."""
    a, b = world.a, world.b
    fork = a.repo.with_name("fork")
    a.git("init", "-q", "-b", "main", str(fork))
    a.commit("something else", at=fork)
    a.project(fork)
    world.patch.setenv("HOME", str(a.home))
    said: dict[str, Any] = shared.about(b.repo) | {"name": "fork", "remotes": []}
    with pytest.raises(shared.No, match="neither its name nor its address"):
        shared.find(a.config, said)
    shutil.rmtree(fork)
    a.git("clone", "-q", str(a.repo), str(fork))
    assert shared.find(a.config, said) == fork


def test_who_may_have_a_project_is_told_without_a_new_commit(world: World) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    b.commit("one")
    world.send()
    name, store = shared.named("refs/shared/b/heads/one"), str(b.repo / ".git")
    place = shared.place(b.config)
    assert name and place

    def goes() -> dict[str, Any]:
        repos = shared.repositories(b.config)
        return shared_send.go(b.config, place, repos, all_=False)

    def keep_away(*names: str) -> None:
        rows = {"a": "commits = true\n", "c": ""}
        b.config.host_toml.write_text(
            "".join(
                TABLE.format(table="machines", name=one) + more
                + ('not_here = ["~/Documents/shop"]\n' if one in names else "")
                for one, more in rows.items()
            )
        )  # fmt: skip

    assert shared.may_go(a.config, a.repo, name, "c") and not goes()
    keep_away("c")
    assert "said" in goes()[store]
    assert not shared.may_go(a.config, a.repo, name, "c") and not goes()
    # Also where it does not go at all, somebody who allows it again does not wait for an hour.
    keep_away("a")
    assert goes()[store]["why"] == "a may not have it by the settings here"
    assert not goes()
    keep_away()
    assert "said" in goes()[store]
    assert shared.may_go(a.config, a.repo, name, "c")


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


def test_a_clone_with_a_part_of_the_history_is_named(world: World) -> None:
    b = world.b
    b.commit("one")
    shallow = b.repo.with_name("part")
    b.git("clone", "-q", "--depth=1", f"file://{b.repo}", str(shallow))
    with pytest.raises(shared.No, match="shallow"):
        shared.about(shallow)


def test_an_address_is_told_without_its_login(world: World) -> None:
    b = world.b
    for n, url in enumerate(
        (
            "https://me:secret@Example.org/x/shop.git",
            "me@example.org:x/shop",
            "ssh://me@example.org:22/x/shop/",
        )  # fmt: skip
    ):
        b.git("remote", "add", f"r{n}", url)
    b.git("remote", "remove", "origin")
    assert shared.about(b.repo)["remotes"] == ["example.org/x/shop"]


# --- names --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ref",
    [
        "refs/shared/big/heads/one",
        "refs/shared/big/heads/fix/a/b",
        "refs/shared/big/heads/before/x",
        "refs/shared/big/open/shop-1a2b",
        "refs/shared/big/before/heads/fix/a/20261225T010203Z-0123456789ab",
        "refs/shared/big/before/open/shop-1a2b/20261225T010203Z-0123456789ab",
    ],
)
def test_a_name_is_the_same_both_ways(ref: str) -> None:
    name = shared.named(ref)
    assert name and str(name) == ref and bool(name.over) == ("/big/before/" in ref)


@pytest.mark.parametrize(
    "ref",
    [
        *("refs/heads/one", "refs/shared", "refs/shared/big/heads", "refs/shared/BIG/heads/x"),
        *("refs/shared/big/tags/x", "refs/shared/big/before/heads/one", "refs/shared/big/heads/a b"),
        *("refs/shared/big/heads/a\ndelete refs/heads/main", "refs/shared/big/heads/../../../heads/main"),
        *("refs/shared/big/heads/x.lock", "refs/shared/big/heads/a//b", "refs/shared/big/heads/a:b"),
        "refs/shared/big/heads/\u202eabc",
        *("refs/shared/big/before/x", "refs/shared/big/before/heads/20261225T010203Z-0123456789ab"),
    ],
)  # fmt: skip
def test_whatever_is_no_such_name_is_none(ref: str) -> None:
    assert shared.named(ref) is None


@pytest.mark.parametrize(
    "said",
    [
        None,
        [],
        {"refs/t3/x": "1" * 40},
        {"refs/heads/x": "1"},
        {"refs/heads/x\ndelete refs/heads/main": "1" * 40},
        {"refs/heads/x": "1" * 40, "refs/tags/x": "1" * 40},
    ],
)
def test_a_list_with_anything_else_in_it_is_refused_as_a_whole(said: object) -> None:
    with pytest.raises(shared.No, match="list of names"):
        shared_take._names("big", said)  # pyright: ignore[reportPrivateUsage]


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


def test_what_goes_wrong_in_the_background_is_shown(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    b = world.b
    world.patch.setenv("HOME", str(b.home))
    good = b.config.host_toml.read_text()
    b.config.host_toml.write_text("[machines.a]\nssh = 1\ncommits = true\n")
    b.config.state.mkdir(parents=True, exist_ok=True)
    shared_send.reader()
    b.config.host_toml.write_text(good)
    assert commits.run([]) == 1
    assert "by itself (machine_settings_invalid)" in capsys.readouterr().out
    world.patch.setattr(shared_send, "STAYS_S", 0)
    shared_send.reader()
    assert commits.run([]) == 0


def test_a_commit_from_a_shell_goes_without_any_hook(world: World) -> None:
    a, b = world.a, world.b
    world.patch.setenv("HOME", str(b.home))
    b.git("switch", "-qc", "one")
    oid = b.commit("one")
    pauses: list[float] = []

    def sleeps(seconds: float) -> None:
        pauses.append(seconds)
        world.patch.setattr(shared_send, "LIFE_S", 0)

    world.patch.setattr(shared_send, "rests", sleeps)
    shared_send.reader(stays=True)
    assert ours(a.names()) == {"refs/shared/b/heads/one": oid}
    # Where no place is set it waits, and doesn't end again and again.
    b.settings("a", place="")
    world.patch.setattr(shared_send, "LIFE_S", 600)
    shared_send.reader(stays=True)
    assert pauses == [shared_send.CALM_S, shared_send.PROJECTS_S]


def test_the_service_is_one_step(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    b, base = world.b, world.base
    world.patch.setenv("HOME", str(b.home))
    unit = b.home / ".config/systemd/user/harness-commits.service"
    assert commits.run(["service"]) == 0 and not unit.exists()
    assert "Nothing was changed" in capsys.readouterr().out
    # Only the installed one is there tomorrow as well.
    assert commits.run(["service", "--apply"]) == 1 and not unit.exists()
    assert "commits_not_installed" in capsys.readouterr().err

    def installed(*_: object) -> bool:
        return True

    world.patch.setattr(shared_service, "runs_from_installed", installed)
    commits.run([])
    assert "commits service --apply" in capsys.readouterr().out
    (base / "no-manager").touch()
    assert commits.run(["service", "--apply"]) == 1 and not unit.exists()
    assert "no_scheduler" in capsys.readouterr().err
    (base / "no-manager").unlink()
    text = ""
    for _ in "12":
        assert commits.run(["service", "--apply"]) == 0
        text = unit.read_text()
        assert (
            '/.local/bin/harness" commits stay\n' in text and "Restart=always" in text
        )
        assert shared_service.state() == "on"
    capsys.readouterr()
    commits.run([])
    assert "--apply" not in capsys.readouterr().out
    unit.write_text(text.replace("Nice=19", "Nice=1"))
    assert shared_service.state() == "old"
    (base / "stuck").touch()
    assert commits.run(["service", "--remove"]) == 1 and unit.exists()
    (base / "stuck").unlink()
    assert commits.run(["service", "--remove"]) == 0 and not unit.exists()
    assert commits.run(["service", "--remove"]) == 0
    assert "No service." in capsys.readouterr().out
    unit.write_text("[Service]\n")
    assert commits.run(["service", "--apply"]) == 1
    assert unit.read_text() == "[Service]\n"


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


def test_every_way_to_move_a_name_is_seen(world: World) -> None:
    b = world.b
    store = b.repo / ".git"
    marks = [shared_send.sign(store)]

    def step(do: Callable[[], object]) -> None:
        do()
        marks.append(shared_send.sign(store))

    step(lambda: b.commit("on a branch that is there"))
    step(lambda: b.git("branch", "deep/er/one"))
    step(lambda: b.git("pack-refs", "--all"))
    step(lambda: b.git("branch", "-D", "deep/er/one"))
    step(lambda: b.git("update-ref", "refs/harness/open/x", "HEAD"))
    step(lambda: b.commit("again", "--amend"))
    assert len({*marks}) == len(marks)
    b.git("update-ref", "refs/t3/x", "HEAD")
    assert shared_send.sign(store) == marks[-1]


def test_the_work_does_not_grow_with_the_number_of_names(world: World) -> None:
    """The same questions to Git for one branch and for three hundred, on both sides."""
    b, base = world.b, world.base
    real = subprocess.run(["which", "git"], capture_output=True, text=True).stdout
    fake = base / "tools/git"
    log = shlex.quote(str(base / "calls"))
    fake.write_text(f'#!/bin/sh\necho x >> {log}\nexec {real.strip()} "$@"\n')
    fake.chmod(0o755)

    def calls(text: str, number: int) -> int:
        b.commit(text)
        for n in range(number):
            b.git("branch", f"{text}/{n}")
        world.send()
        for n in range(number):
            b.git("branch", "-f", f"{text}/{n}", "HEAD~1")
        (base / "calls").unlink()
        world.send()
        return len((base / "calls").read_text().split())

    one = calls("one", 1)
    assert calls("many", 300) == one < 30


# --- what a person sees -------------------------------------------------------------------------------------------------


def test_what_a_person_is_told(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    b = world.b
    world.patch.setenv("HOME", str(b.home))
    assert commits.run(["status"]) == 0
    assert "Nothing has been sent yet" in capsys.readouterr().out
    b.git("switch", "-qc", "one")
    b.commit("one")
    assert commits.run(["send"]) == 0
    said = capsys.readouterr().out
    assert said == (
        "The commits of this machine go to a.\n"
        "What a person commits in a shell goes only once an agent works on this machine. "
        "`harness commits service --apply` changes that.\n"
        "  shop: 2 names are there, 2 new (0 min ago)\n"
    )
    world.cut("255")
    assert commits.run(["send"]) == 1
    assert "shop: has not arrived: no connection" in capsys.readouterr().out
    assert commits.run([]) == 1
    said = capsys.readouterr().out
    assert "a took nothing 0 min ago: no connection. They go later." in said
    b.settings("a", place="")
    assert commits.run([]) == 1
    assert "`commits = true`" in capsys.readouterr().out


def test_the_place_knows_that_it_is_the_place(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = world.a, world.b
    b.git("switch", "-qc", "one")
    for n in "12":
        b.commit(n, *(["--amend"] if n == "2" else []))
        world.send()
    world.patch.setenv("HOME", str(a.home))
    # Its own settings need not say it. What lies there does.
    assert shared.place(a.config) is None and commits.run([]) == 0
    line = f"  {a.repo}, from b: 2 branches, 0 with open work, 1 states from before\n"
    assert line in capsys.readouterr().out
    a.settings("a", "b", "c")
    place = shared.place(a.config)
    assert place and place.here and machines.COMMITS == "commits"
    assert commits.run([]) == 0
    assert "come here" in capsys.readouterr().out


def test_a_place_that_nobody_has_met_yet_is_not_shown_as_a_sender(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    a = world.a
    a.settings("a", "b", "c")
    with neighbours.writing(a.config.state) as db:
        db.execute("DELETE FROM kept WHERE name = 'called'")
    world.patch.setenv("HOME", str(a.home))
    assert commits.run([]) == 1
    out = capsys.readouterr().out
    assert "The commits of all machines go to a." in out
    assert "doesn't know yet what the others call it" in out
    assert "this machine go to" not in out


def neighbours_keep(db: Any, name: str) -> None:
    from harness_core.neighbours_list import keep

    keep(db, time.time(), called=name)
