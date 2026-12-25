"""Every commit goes to one place by itself. Each machine is a home folder of its own, with a stand-in for ssh.

`a` is the place. `b` and `c` have a clone of the same repository each, and `h` is a helper."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from harness_cli import commits
from harness_core import (
    machines,
    migration_view,
    neighbours,
    paths,
    shared,
    shared_send,
    shared_wake,
)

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


# --- what a person sees -------------------------------------------------------------------------------------------------


def neighbours_keep(db: Any, name: str) -> None:
    from harness_core.neighbours_list import keep

    keep(db, time.time(), called=name)
