"""An agent has only the number of a commit, and gets it from the shared place. With invented machines."""

import hashlib
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest
from tests import test_neighbours
from tests.test_neighbours import Machine

import harness_cli
from harness_core import (
    machines,
    neighbours,
    shared,
    shared_get,
    shared_give,
    trip,
)

pytestmark = [
    pytest.mark.usefixtures("isolated_agent_environment"),
    # The shared place takes nothing with less than 5 GB free, and a volume in memory can have less.
    pytest.mark.on_disk,
]
# The first machine with its repository, and how more of them are made.
one, another = test_neighbours.one, test_neighbours.another
HARNESS = "import sys, harness_cli; raise SystemExit(harness_cli.main(sys.argv[1:]))"


def hosts(machine: Machine, *names: str) -> None:
    """host.toml, as it is on all of them: `place` is where all commits go. The first one takes runs of checks as well, for
    which it stands in the other table under another name. That takes nothing away from it."""
    row = 'ssh = "{0}"\nfolder = "~/x"\npython = "python3"\nuv = "uv"\ncheckouts = []\n'
    text = "".join(
        f"[machines.{name}]\n{row.format(name)}{'commits = true' * (name == 'place')}\n"
        for name in names
    )
    text += f"[helpers.runs]\n{row.format(names[0])}"
    machine.config.host_toml.parent.mkdir(parents=True, exist_ok=True)
    machine.config.host_toml.write_text(text)


class World:
    """`one` asks. `two` has made commits. `place` has all of them."""

    def __init__(self, one: Machine, two: Machine, place: Machine) -> None:
        self.one, self.two, self.place, self.patch = one, two, place, one.patch
        self.lines = 0
        for machine, name in (one, "one"), (two, "two"), (place, "place"):
            hosts(machine, "one", "two", "place")
            self.called(machine, name)
        # The place has left a secret on each of them, by which it knows them again.
        left: dict[str, Any] = {}
        for machine, name in (one, "one"), (two, "two"):
            secret = name[0].encode().hex() * 32
            row = {"boot": cast(Any, shared)._boot(), "secret": secret}
            shared.keep(machine.config, "secret.json", row)
            left[name] = {"hash": hashlib.sha256(secret.encode()).hexdigest(), "at": 0}
        shared.keep(place.config, "secrets.json", left)
        launcher = place.home / ".local/bin/harness"
        launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(HARNESS)} "$@"\n'
        )
        self.reached("sh", "-c")
        begin = shared.begin

        def counted(*asked: Any) -> subprocess.Popen[bytes]:
            self.lines += 1
            return begin(*asked)

        self.patch.setattr(shared, "begin", counted)
        # Other checks can have all processors of this machine for a while.
        self.patch.setattr(shared_get, "ANSWER_S", 120.0)

    def called(self, machine: Machine, name: str) -> None:
        """What the others call it."""
        with neighbours.writing(machine.config.state) as db:
            said = json.dumps(name)
            db.execute("INSERT OR REPLACE INTO kept VALUES('called', 0, ?)", (said,))

    def reached(self, *way: str) -> None:
        """How the place is reached from now on."""

        def reach(_: Any) -> trip.Machine:
            home = f"HOME={self.place.home}"
            return trip.Machine(("env", home, *way), "python3", "uv", "~/x")

        self.patch.setattr(machines, "reach", reach)

    def threads(self) -> None:
        """The place knows who works where, as from any look."""
        self.two.look()
        load = machines.load
        self.place.meets(self.two)
        self.patch.setattr(machines, "load", load)
        self.reached("sh", "-c")
        self.one.here()

    def sent(self, commit: str, ref: str) -> None:
        self.place.git("fetch", "-q", str(self.two.root), f"+{commit}:{ref}")
        key, all_ = f"{self.place.root}\ntwo", ["one", "two", "place"]
        shared.keep(self.place.config, "others.json", {key: all_})

    def who(self, *words: str) -> int:
        self.one.here()
        at = ["--workspace", str(self.one.root)]
        return harness_cli.main(["radar", "who", *at, "--commit", *words])


@pytest.fixture
def world(request: pytest.FixtureRequest) -> World:
    first, more = map(request.getfixturevalue, ("one", "another"))
    return World(first, more("two"), more("place"))


def picture(machine: Machine) -> dict[str, Any]:
    """All that somebody could work with there. New objects and names of `refs/harness/got` are not in it."""
    git = machine.root / ".git"
    files = ("HEAD", "index", "config", "FETCH_HEAD", "ORIG_HEAD")
    return {
        "refs": [
            row
            for row in machine.git("for-each-ref").splitlines()
            if shared_get.GOT not in row
        ],
        "git": {x: (git / x).read_bytes() for x in files if (git / x).exists()},
        "work": {
            str(x): x.read_bytes()
            for x in machine.root.rglob("*")
            if x.is_file() and ".git" not in x.relative_to(machine.root).parts
        },
    }


def beta(world: World) -> tuple[Path, str]:
    """A commit on a branch of `two`, on which a thread works, sent to the place."""
    at = world.two.thread("beta")
    commit = world.two.commits(at, "sort by time") if _edit(at) else ""
    world.threads()
    world.sent(commit, "refs/shared/two/heads/beta")
    return at, commit


def _edit(at: Path) -> bool:
    with (at / "app.py").open("a") as file:
        file.write(f"# {time.time_ns()}\n")
    return True


def test_it_comes_here_whole_and_nothing_else_changes(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    at, commit = beta(world)
    # What somebody has set up for their own work there. None of it is run.
    ran = world.one.home / "ran"
    hook = world.one.root / ".git/hooks/reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho file >> {ran}\n")
    hook.chmod(0o755)
    world.one.git("config", "hook.a=b.event", "reference-transaction")
    world.one.git("config", "hook.a=b.command", f"echo setting >> {ran}")
    world.one.git("config", "fetch.writeCommitGraph", "true")
    ran.unlink(missing_ok=True)
    before = picture(world.one), picture(world.place)
    assert world.who(commit[:9], "--get") == 0
    assert not ran.exists()
    assert not [*(world.one.root / ".git/objects/info").glob("commit-graph*")]
    out = capsys.readouterr().out
    ref = f"refs/harness/got/{commit}"
    assert f"It came here just now, whole, under {ref}." in out
    assert "Not here yet" not in out
    assert (picture(world.one), picture(world.place)) == before
    assert world.one.git("for-each-ref", "--format=%(refname)", shared_get.GOT) == ref
    # Every command is run as it is printed, from a folder that is none of these.
    ways = [x.strip() for x in out.splitlines() if x.startswith("    git -C ")]
    shown = [
        subprocess.run(shlex.split(way), cwd="/", capture_output=True, text=True)
        for way in ways
    ]
    assert len(ways) == 3 and not any(x.returncode for x in shown)
    assert all("sort by time" in x.stdout for x in shown[:2])
    assert f"origin/main...{commit[:12]}" in ways[2]
    assert shown[2].stdout == world.two.git("diff", "main...beta") + "\n"
    # A second time it is here, and the place is asked only who made it.
    assert world.who(commit, "--get") == 0
    again = capsys.readouterr().out
    assert f"It is here already, whole, under {ref}. No branch" in again
    # Who made it stands right below, so nobody is sent to look for that.
    assert "From two: branch 'beta'." in again and "knows no more" not in again
    # The next one of the same line takes the place of this one.
    _edit(at)
    newer = world.two.commits(at, "and by name")
    world.sent(newer, "refs/shared/two/heads/beta")
    assert world.who(newer, "--get") == 0
    held = world.one.git("for-each-ref", "--format=%(objectname)", shared_get.GOT)
    assert held == newer
    # Asked for together, each is only said to be under a name that is there.
    _edit(at)
    newest = world.two.commits(at, "and by size")
    world.sent(newest, "refs/shared/two/heads/beta")
    capsys.readouterr()
    assert world.who(newer, newest, "--get") == 0
    out = capsys.readouterr().out
    assert f"{newer[:12]} is here already, whole. No branch" in out
    assert f"came here just now, whole, under refs/harness/got/{newest}." in out


def test_what_is_not_whole_is_not_kept(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _, commit = beta(world)

    def broken(_repo: Path, _commit: str) -> bool:
        return False

    world.patch.setattr(shared_get, "_whole", broken)
    assert world.who(commit, "--get") == 1
    assert "what came is not whole, so it was not kept" in capsys.readouterr().out
    assert not world.one.git("for-each-ref", shared_get.GOT)


# --- the place answers from its own list, and not in the words of whoever asks ------------------------------------------


def asked(world: World, words: Any, repos: Any = None, then: Any = None) -> Any:
    """What the place answers to a question that somebody has put together by hand. `then` is what they say after it."""
    about = {"x": shared.about(world.one.root)}
    question = {"v": shared_give.VERSION, "words": words}
    question["repos"] = about if repos is None else repos
    question["who"] = shared.me(world.one.config)
    said = f"harness-commits {json.dumps(question)}\n"
    said += f"harness-commits {json.dumps(then)}\n" if then else ""
    way = ["env", f"HOME={world.place.home}"]
    call = [*way, sys.executable, "-c", HARNESS, "commits", "give"]
    done = subprocess.run(call, input=said.encode(), capture_output=True, timeout=30)
    assert not done.returncode and not done.stderr, done.stderr
    return json.loads(done.stdout.split(b"\n")[0].removeprefix(b"harness-commits "))


def own(world: World) -> None:
    kept = world.place.config.state / "checkout.json"
    kept.write_text(json.dumps({"path": str(world.place.root)}))


def test_no_name_that_is_not_meant_for_a_machine_is_in_its_answer(world: World) -> None:
    """`one` may have the commit, by its own branch. Other names have it too, and `one` hears of none of them."""
    at, commit = beta(world)
    _edit(at)
    later = world.two.commits(at, "goes on")
    git, root = world.place.git, world.place.root
    git("update-ref", "-d", "refs/shared/two/heads/beta")
    world.sent(later, "refs/shared/two/heads/for-a-client")
    world.sent(later, "refs/shared/two/open/for-a-client-0a1b2c3d")
    world.sent(commit, "refs/shared/one/heads/mine")
    git("update-ref", "refs/t3/for-a-client", later)
    git("worktree", "add", "-q", "--detach", str(root.parent / "for-a-client"), later)
    shared.keep(world.place.config, "others.json", {f"{root}\ntwo": ["place"]})
    for word in commit, f"{commit}..{commit}", "0" * 12:
        said = asked(world, {"w": word})
        assert "for-a-client" not in json.dumps(said), said
    said = asked(world, {"w": commit})["repos"][0]
    assert [x["rest"] for x in said["blocks"][0]["sent"]] == ["mine"]
    # Nor of one that Git can't read there. That something is missing is said, and not what.
    (root / ".git/refs/shared/two/heads/for-a-client").write_text("no commit\n")
    for word in commit, "0" * 12:
        said = asked(world, {"w": word})
        assert "for-a-client" not in json.dumps(said), said
        assert "1 name(s) in project that Git can't read" in str(said["unread"])


def test_open_work_goes_only_to_our_own_machines(world: World) -> None:
    at, commit = beta(world)
    own(world)
    _edit(at)
    open_ = world.two.commits(at, "a snapshot")
    world.sent(open_, "refs/shared/two/open/project-0a1b2c3d")
    world.sent(open_, "refs/shared/two/before/heads/x/20261225T013000Z-0a1b2c3d4e5f")
    name = "refs/shared/two/open/project-0a1b2c3d"
    for word in open_, name:
        assert asked(world, {"w": word})["repos"][0]["ends"] == {"w": open_}
    world.called(world.one, "stranger")
    assert asked(world, {"w": commit})["repos"][0]["ends"] == {"w": commit}
    for word in open_, name:
        assert not asked(world, {"w": word})["repos"]


# --- nothing that the other end says is taken as it comes ----------------------------------------------------------------


# --- every command that is printed works as it stands -----------------------------------------------------------------------
