"""An agent has only the number of a commit, and gets it from the shared place. With invented machines."""

import hashlib
import json
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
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
    shared_git,
    shared_give,
    trip,
    who_has,
    work,
)

pytestmark = [
    pytest.mark.usefixtures("isolated_agent_environment"),
    # The shared place takes nothing with less than 5 GB free, and a volume in memory can have less.
    pytest.mark.on_disk,
]
# The first machine with its repository, and how more of them are made.
one, another = test_neighbours.one, test_neighbours.another
HARNESS = "import sys, harness_cli; raise SystemExit(harness_cli.main(sys.argv[1:]))"


def hosts(machine: Machine, *names: str, helper: str = "") -> None:
    """host.toml, as it is on all of them: `place` is where all commits go."""
    row = 'ssh = "{0}"\nfolder = "~/x"\npython = "python3"\nuv = "uv"\ncheckouts = []\n'
    text = "".join(
        f"[machines.{name}]\n{row.format(name)}{'commits = true' * (name == 'place')}\n"
        for name in names
    )
    if helper:
        text += f"[helpers.{helper}]\n{row.format(helper)}"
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


def test_a_commit_comes_into_the_worktree_of_a_thread_too(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its folder has another name than the project, and no address is the same on both machines."""
    _, commit = beta(world)
    at = world.one.thread("alpha")
    world.one.here()
    world.patch.chdir(at)
    assert harness_cli.main(["radar", "who", "--commit", commit, "--get"]) == 0
    assert "neither its name" not in capsys.readouterr().out
    assert world.one.git("cat-file", "-t", commit) == "commit"
    assert shared.about(at) == shared.about(world.one.root)


def test_a_number_alone_leads_to_whoever_made_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _, commit = beta(world)
    before = picture(world.one), picture(world.place)
    assert world.who(commit[:9]) == 0
    out = capsys.readouterr().out
    assert "On place, where the commits of all machines lie:" in out
    assert commit[:7] in out and "sort by time" in out
    way = neighbours.send(world.two.id, "mcp:beta", "running")
    line = f"    From two: branch 'beta'. Thread “The work of beta”, running: {way}.\n"
    assert line in out and "run this on the other machines" not in out
    assert "came here" not in out and world.lines == 1 and "refs/shared" not in out
    assert (picture(world.one), picture(world.place)) == before
    assert not world.one.git("for-each-ref", shared_get.GOT)
    way = f"harness radar who --workspace {world.one.root} --commit {commit[:9]} --get"
    assert f"Not here yet: {commit[:9]}. To have it here: `{way}`.\n" in out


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


def test_from_one_machine_over_the_place_to_another(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both halves together. Nobody types a name, a folder or a machine, only the number."""
    at = world.two.thread("beta")
    _edit(at)
    commit = world.two.commits(at, "sort by time")
    world.threads()
    world.two.here()
    assert harness_cli.main(["commits", "send"]) == 0, capsys.readouterr().out
    assert world.place.git("rev-parse", "refs/shared/two/heads/beta") == commit
    assert world.who(commit[:9], "--get") == 0
    out = capsys.readouterr().out
    assert "From two: branch 'beta'. Thread “The work of beta”, running" in out
    assert "It came here just now, whole" in out
    # What came here goes nowhere from here: neither back to the place, nor to anybody else.
    assert not shared.local(shared_get.GOT + commit)
    assert world.one.git("rev-parse", shared_get.GOT + commit) == commit


def test_open_work_and_what_a_branch_had_before_are_named(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    at, commit = beta(world)
    _edit(at)
    open_ = world.two.commits(at, "a snapshot")
    world.place.git("update-ref", "-d", "refs/shared/two/heads/beta")
    world.sent(open_, "refs/shared/two/open/project-0a1b2c3d")
    old = f"refs/shared/two/before/heads/beta/20261225T013000Z-{commit[:12]}"
    world.sent(commit, old)
    assert world.who(commit) == 0
    out = capsys.readouterr().out
    assert (
        "    From two: open work of the folder 'project-0a1b2c3d', 1 commit(s) after it.\n"
        in out
    )
    assert "    From two: branch 'beta', as it was until 25 Dec " in out
    assert "Thread" not in out
    # A snapshot has a second parent if something was staged. Git alone shows nothing of it.
    tree = world.two.git("rev-parse", f"{open_}^{{tree}}")
    says = f"Harness-Thread: {world.two.id} mcp:beta\nHarness-Thread: env mcp:gone"
    both = ("-p", commit, "-p", open_, "-m", f"staged too\n\n{says}")
    snapshot = world.two.git("commit-tree", tree, *both)
    world.sent(snapshot, "refs/shared/two/open/project-0a1b2c3d")
    assert world.who(snapshot, "--get") == 0
    out = capsys.readouterr().out
    assert f" show --first-parent {snapshot[:12]}\n" in out
    way, gone = (
        neighbours.send(*to, "")
        for to in ((world.two.id, "mcp:beta"), ("env", "mcp:gone"))
    )
    assert (
        f"'project-0a1b2c3d'. Thread “The work of beta”, running: {way}. {gone}." in out
    )
    shown = world.one.git("show", "--first-parent", snapshot)
    assert "+# " in shown and "+# " not in world.one.git("show", snapshot)


def test_a_commit_that_the_place_made_itself_is_found_too(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    at = world.place.thread("gamma")
    _edit(at)
    commit = world.place.commits(at, "made there")
    world.place.look()
    with neighbours.writing(world.place.config.state) as db:
        db.execute("INSERT OR REPLACE INTO kept VALUES('called', 0, '\"place\"')")
        db.execute("UPDATE machines SET name = 'place'")
    assert world.who(commit, "--get") == 0
    out = capsys.readouterr().out
    assert "Made on 'gamma'" in out and "From place: branch 'gamma'. Thread" in out
    # On the place itself nobody has to be asked, and the same is said.
    world.sent(world.two.git("rev-parse", "main"), "refs/shared/two/heads/other")
    # A name that nobody sends in this form says nothing of anybody.
    world.place.git("update-ref", "refs/shared/odd", commit)
    world.place.here()
    lines = world.lines
    at_place = ["--workspace", str(world.place.root)]
    words = ["radar", "who", *at_place, "--commit", commit, "--get"]
    assert harness_cli.main(words) == 0
    out = capsys.readouterr().out
    assert "From place: branch 'gamma'. Thread" in out and world.lines == lines
    assert "refs/shared" not in out
    assert "It is here already, whole." in out


def test_what_nobody_knows_is_said(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.who("deadbeef12", "--get") == 1
    out = capsys.readouterr().out
    assert "place knows no such commit either, or more than one that begins so." in out
    # A name is another commit there, so it does not go. And one range works as here.
    lines = world.lines
    assert world.who("main") == 0 and world.lines == lines + 1
    # What everybody has is not said twice.
    assert "On place" not in capsys.readouterr().out
    assert world.who("no-such-branch") == 1 and world.lines == lines + 1
    _, commit = beta(world)
    capsys.readouterr()
    assert world.who(f"main..{commit}") == 0
    assert "From two: branch 'beta'" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("way", "why"),
    [
        (("sh", "-c", "exit 255"), "no connection"),
        (
            ("sh", "-c", "echo a; echo 'ssh: no way' >&2; exit 255"),
            "no connection (ssh: no way)",
        ),
        (("sh", "-c", "exit 127"), "no harness there"),
        (("sh", "-c", "exit 2"), "its harness is too old for this"),
        (("sh", "-c", "sleep 30"), "no answer within 1 seconds"),
    ],
)
def test_a_place_that_does_not_answer_is_said_with_what_to_do(
    world: World, capsys: pytest.CaptureFixture[str], way: tuple[str, ...], why: str
) -> None:
    world.reached(*way)
    world.patch.setattr(shared_get, "ANSWER_S", 1.0)
    began = time.monotonic()
    assert world.who("deadbeef12", "--get") == 1
    assert time.monotonic() - began < 15
    out = capsys.readouterr().out
    assert f"place was of no help: {why}." in out and "Try again in a minute" in out
    # What is known here is said all the same.
    assert world.who("main") == 1
    assert "first" in capsys.readouterr().out


@pytest.mark.parametrize("helper", [False, True])
def test_only_our_own_repository_goes_to_a_machine_that_is_not_one_of_ours(
    world: World, capsys: pytest.CaptureFixture[str], helper: bool
) -> None:
    _, commit = beta(world)
    if helper:
        # Whatever it shows.
        hosts(world.place, "two", "place", helper="one")
    else:
        world.called(world.one, "stranger")
    assert world.who(commit, "--get") == 1
    out = capsys.readouterr().out
    assert "place was of no help: " in out and "sort by time" not in out
    assert not world.one.git("for-each-ref", shared_get.GOT)
    # Our own is known by the checkout that the harness there comes from.
    own = world.place.config.state / "checkout.json"
    own.write_text(json.dumps({"path": str(world.place.root)}))
    assert world.who(commit, "--get") == 0
    out = capsys.readouterr().out
    assert "It came here just now, whole" in out and "sort by time" in out
    # Whoever works there, and on what, stays there.
    assert "beta" not in out


def test_what_git_only_believes_to_have_comes_anew(world: World) -> None:
    """A file of the commit before is gone here, and Git at the other end is told that it is there."""
    at, commit = beta(world)
    world.one.git("fetch", "-q", str(world.two.root), f"{commit}:refs/heads/mine")
    (at / "words.json").write_text('{"a": 1}\n')
    newer = world.two.commits(at, "words")
    world.sent(newer, "refs/shared/two/heads/beta")
    blob = world.one.git("rev-parse", f"{commit}:app.py")
    (world.one.root / ".git/objects" / blob[:2] / blob[2:]).unlink()
    lines = world.lines
    assert world.who(newer, "--get") == 0
    assert world.lines == lines + 2
    world.one.git("rev-list", "--objects", "--quiet", newer)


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


def test_several_who_get_at_once_lose_nothing(world: World) -> None:
    at, first = beta(world)
    commits = [first]
    for n in range(3):
        _edit(at)
        commits.append(world.two.commits(at, f"step {n}"))
        world.sent(commits[-1], f"refs/shared/two/heads/step-{n}")
    world.one.here()
    found: dict[str, Any] = {"repos": [], "unknown": []}

    def get(commit: str) -> bool:
        said = shared_get.ask(world.one.config, world.one.root, found, [commit], True)
        return bool(said and said["got"])

    # Each twice, and Git tidies up in between.
    with ThreadPoolExecutor(9) as pool:
        tidy = pool.submit(world.one.git, "gc", "-q", "--prune=now")
        assert all(pool.map(get, commits * 2))
        tidy.result()
    for commit in commits:
        world.one.git("rev-list", "--objects", "--quiet", commit)
    names = world.one.git("for-each-ref", "--format=%(objectname)", shared_get.GOT)
    assert commits[-1] in names


def test_two_who_find_the_same_commit_at_the_same_moment_both_have_it(
    world: World,
) -> None:
    """The second one comes after the first one has read which names go, and before it has changed them."""
    at, first = beta(world)
    _edit(at)
    second = world.two.commits(at, "goes on")
    git, config = world.one.git, world.one.config
    git("fetch", "-q", str(world.two.root), second)
    git("update-ref", shared_get.GOT + first, first)
    world.one.here()
    found: dict[str, Any] = {"repos": [], "unknown": []}

    def get() -> Any:
        return shared_get.ask(config, world.one.root, found, [second], True)

    inside = cast(Any, shared_get)
    names, other = inside._names, list[Any]()
    with ThreadPoolExecutor(1) as pool:

        def slow(repo: Path, area: str, *more: str) -> dict[str, str]:
            known = names(repo, area, *more)
            if more and not other:
                other.append(pool.submit(get))
                wait(other, 1)
            return known

        world.patch.setattr(shared_get, "_names", slow)
        said = [get(), other[0].result()]
    for one in said:
        assert not one["why"] and one["got"][second]["name"] == shared_get.GOT + second
    held = git("for-each-ref", "--format=%(refname)", shared_get.GOT)
    assert held == shared_get.GOT + second


def test_the_other_end_answers_only_what_it_was_asked(world: World) -> None:
    """Without a question, with one of another version, and with a store that does not exist it just ends."""
    way = ["env", f"HOME={world.place.home}"]
    call = [*way, sys.executable, "-c", HARNESS, "commits", "give"]
    for said, answer in (
        (b"", b""),
        (b'harness-commits {"v": 99}\n', b"has another version of this"),
        (b"harness-commits []\n", b"can't be read"),
    ):
        done = subprocess.run(call, input=said, capture_output=True, timeout=30)
        assert not done.returncode and answer in done.stdout
    question: dict[str, Any] = {"v": shared_give.VERSION, "words": {}, "repos": {}}
    question["who"] = shared.me(world.one.config)
    more = (
        f"harness-commits {json.dumps(question)}\n" + 'harness-commits {"store": 7}\n'
    )
    done = subprocess.run(call, input=more.encode(), capture_output=True, timeout=30)
    assert not done.returncode and b'"repos": []' in done.stdout


def test_no_range_is_brought(world: World) -> None:
    assert world.who("abc1234", "main..beta", "--get") == 2 and not world.lines


def test_several_come_at_once_and_a_branch_by_its_machine(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Somebody takes over what others have handed in. All of it comes over one line."""
    at, first = beta(world)
    _edit(at)
    second = world.two.commits(at, "and by name")
    world.sent(second, "refs/shared/two/heads/beta")
    aside = world.two.git("commit-tree", "main^{tree}", "-p", "main", "-m", "aside")
    world.sent(aside, "refs/shared/two/heads/fix/aside")
    before = picture(world.one)
    # Without --get, the number comes with it that somebody can work with.
    assert world.who("two:fix/aside") == 0
    out = capsys.readouterr().out
    assert "From two: branch 'fix/aside'." in out
    assert f"--commit {aside[:12]} --get`" in out
    assert world.lines == 1
    assert world.who(first[:9], "two:beta", "two:fix/aside", "--get") == 0
    out = capsys.readouterr().out
    assert world.lines == 2 and picture(world.one) == before
    # The first one is in the history of the second, so one name holds both, and none is named that is not there.
    held = world.one.git("for-each-ref", "--format=%(objectname)", shared_get.GOT)
    assert {*held.split()} == {second, aside}
    assert f"{first[:12]} came here just now, whole. No branch" in out
    for commit in second, aside:
        assert (
            f"{commit[:12]} came here just now, whole, under refs/harness/got/{commit}."
            in out
        )
    # Once more: what the name stands for is here, and nothing comes a second time.
    assert world.who("two:beta", "--get") == 0
    assert "It is here already, whole, under" in capsys.readouterr().out
    # One of them is unknown. The other one comes all the same, and the command says that something is missing.
    _edit(at)
    third = world.two.commits(at, "a third")
    world.sent(third, "refs/shared/two/heads/beta")
    assert world.who("two:beta", "two:gone", "--get") == 1
    out = capsys.readouterr().out
    assert "It came here just now, whole" in out and "two/heads/gone" in out
    assert world.one.git("rev-parse", shared_get.GOT + third) == third


def test_a_branch_of_the_place_and_of_this_machine_itself(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    at = world.place.thread("gamma")
    _edit(at)
    commit = world.place.commits(at, "made there")
    assert world.who("place:gamma", "--get") == 0
    assert f"under refs/harness/got/{commit}" in capsys.readouterr().out
    # The own one needs nobody.
    own = world.one.git("rev-parse", "main")
    assert world.who("one:main", "--get") == 0
    out = capsys.readouterr().out
    assert own[:12] in out and "It is here already, whole." in out
    # At the place all of them lie already.
    sent = beta(world)[1]
    world.place.here()
    where = ["--workspace", str(world.place.root)]
    words = ["radar", "who", *where, "--commit", "two:beta", "place:gamma", "--get"]
    assert harness_cli.main(words) == 0
    out = capsys.readouterr().out
    for one in sent, commit:
        assert f"{one[:12]} is here already, whole." in out


@pytest.mark.parametrize(
    ("word", "called"),
    [
        ("big:fix/a", "refs/shared/big/heads/fix/a"),
        ("me:fix/a", "refs/heads/fix/a"),
        ("main..big:a", "main..refs/shared/big/heads/a"),
        ("abc1234", "abc1234"),
        ("HEAD~2", "HEAD~2"),
        (":/a text", ":/a text"),
        ("big:a b", "big:a b"),
        ("big:", "big:"),
        ("big:a\\nb", "big:a\\nb"),
        ("", ""),
    ],
)
def test_only_a_branch_with_its_machine_is_called_otherwise(
    word: str, called: str
) -> None:
    assert shared_give.called(word, "me") == called


def test_wrong_settings_hide_nothing_that_is_known_here(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.one.config.host_toml.write_text("[machines.place]\nssh = 1\n")
    assert world.who("main") == 1
    out = capsys.readouterr().out
    assert (
        "first" in out and "host.toml here is wrong (machine_settings_invalid)" in out
    )


def test_what_the_place_cannot_look_into_is_said(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its list of items is damaged. The commit is found all the same, and nobody takes the silence for a no."""
    _, commit = beta(world)
    store = work.db_path(world.place.config, world.place.root)
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_bytes(b"this is no store at all" * 100)
    assert world.who(commit, "--get") == 1
    out = capsys.readouterr().out
    assert "place can't say everything: The work items of this workspace" in out
    assert "sort by time" in out and "It came here just now, whole" in out


def test_without_a_shared_place_nobody_is_asked(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    hosts(world.one, "two")
    commit = world.one.git("rev-parse", "main")
    assert world.who(commit) == 0 and world.lines == 0
    assert "place" not in capsys.readouterr().out
    assert world.who(commit, "--get") == 0
    assert "It is here already, whole." in capsys.readouterr().out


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


def hidden(world: World) -> dict[str, str]:
    """Commits that lie at the place and are meant for nobody else, by the name that has them."""
    git, found = world.place.git, dict[str, str]()
    tree = git("rev-parse", "main^{tree}")
    for ref in "refs/t3/checkpoints/c1", "refs/stash", "refs/tags/own", "refs/lead/x":
        found[ref] = git("commit-tree", tree, "-p", "main", "-m", f"holds {ref}")
        git("update-ref", ref, found[ref])
    found["nothing"] = git("commit-tree", tree, "-p", "main", "-m", "holds nothing")
    return found


def own(world: World) -> None:
    kept = world.place.config.state / "checkout.json"
    kept.write_text(json.dumps({"path": str(world.place.root)}))


@pytest.mark.parametrize("name", ["one", "stranger"])
def test_what_is_meant_for_nobody_goes_to_nobody(world: World, name: str) -> None:
    """Neither by its number, nor by its name, nor once the line to Git is open."""
    at, below = beta(world)
    _edit(at)
    commit = world.two.commits(at, "and by name")
    world.sent(commit, "refs/shared/two/heads/beta")
    own(world)
    world.called(world.one, name)
    away = hidden(world)
    for number in away.values():
        assert not asked(world, {"w": number[:12]})["repos"]
    for ref in away:
        assert "can't be read" in asked(world, {"w": ref})["no"]
    # Git at the other end is asked for one of them, right after something that is allowed.
    world.reached("sh", "-c")
    place = shared.place(world.one.config)
    assert place
    question: dict[str, Any] = {"v": shared_give.VERSION, "words": {"w": commit}}
    question["repos"] = {"x": shared.about(world.one.root)}
    for number in (*away.values(), below):
        with shared_get.line_to(place, "give") as line:
            assert line.stdin and line.stdout
            config = world.one.config
            assert shared_get.heard(line, config, place, question)["repos"]
            shared.say(line.stdin.fileno(), {"store": 0})
            fds = line.stdout.fileno(), line.stdin.fileno()
            with pytest.raises(shared.No):
                shared_git.fetch(world.one.root, *fds, {"refs/x/y": number}, 20)
    assert not world.one.git("for-each-ref", "refs/x")


def test_what_a_machine_keeps_from_another_one_does_not_go_there(world: World) -> None:
    """`two` has said to whom its commits may go on. And here somebody has said that nothing of it goes to `one`."""
    _, commit = beta(world)
    key = f"{world.place.root}\ntwo"
    shared.keep(world.place.config, "others.json", {key: ["place"]})
    for word in commit, "refs/shared/two/heads/beta":
        assert not asked(world, {"w": word})["repos"]
    shared.keep(world.place.config, "others.json", {key: ["place", "one"]})
    assert asked(world, {"w": commit})["repos"][0]["ends"] == {"w": commit}
    file = world.place.config.host_toml
    row = f"[machines.one]\nnot_here = [{json.dumps(str(world.place.root))}]\n"
    file.write_text(file.read_text().replace("[machines.one]\n", row))
    said = asked(world, {"w": commit})
    assert not said["repos"] and "is not for one" in said["shut"][0]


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


def test_the_place_leaves_a_secret_the_first_time(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _, commit = beta(world)
    heard, times = shared_get.heard, [1]

    def first(*asked: Any) -> Any:
        times[0] -= 1
        if times[0] >= 0:
            raise shared.Again("it has just left a new secret on one")
        return heard(*asked)

    world.patch.setattr(shared_get, "heard", first)
    assert world.who(commit, "--get") == 0 and world.lines == 2
    # If it says so again and again, nobody tries for ever.
    times[0], world.lines = 9, 0
    assert world.who(commit) == 1 and world.lines == 2
    assert "just left a new secret" in capsys.readouterr().out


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


def test_a_stranger_does_not_learn_what_lies_there(world: World) -> None:
    beta(world)
    own(world)
    world.called(world.one, "stranger")
    there: dict[str, Any] = {"first": "0" * 40, "name": "project", "remotes": []}
    clients = world.place.root.parent / "clients"
    world.place.git("clone", "-q", str(world.place.root), str(clients))
    empty: dict[str, Any] = {}
    for about in there, empty, {**there, "name": "clients"}:
        said = asked(world, {"w": "abcd1234"}, {"x": about})
        assert "is called 'stranger'" in said.pop("no") and [*said] == ["kind"]


@pytest.mark.parametrize(
    "words",
    [
        [],
        {"w": 7},
        {"w": "HEAD"},
        {"w": "abcd1234\nrefs/t3/checkpoints/c1"},
        {"w": "refs/heads/main"},
        {"w": "--all"},
        {"w": ""},
        {str(n): f"{n:040}" for n in range(51)},
    ],
)
def test_a_question_of_another_form_is_refused(world: World, words: Any) -> None:
    said = asked(world, words)
    assert "can't be read" in said["no"] or "50" in said["no"]


@pytest.mark.parametrize("how", ["damaged", "closed"])
def test_a_name_there_that_git_cannot_read_is_not_a_no(
    world: World, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """Of the first one Git says something. Of a folder that it may not open it says nothing at all."""
    _, commit = beta(world)
    folder = world.place.root / ".git/refs/shared/two/heads"
    if how == "damaged":
        (folder / "beta").write_text("no commit\n")
    else:
        folder.chmod(0)
    try:
        assert world.who(commit) == 1
    finally:
        folder.chmod(0o700)
    out = capsys.readouterr().out
    assert "On place nobody can look into this, so something can be missing" in out


def test_open_work_is_asked_for_by_its_name(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The number of a snapshot changes every few minutes, and its name stays."""
    at, _ = beta(world)
    name = "refs/shared/two/open/project-0a1b2c3d"
    for text in "a snapshot", "a newer one":
        _edit(at)
        newest = world.two.commits(at, text)
        world.sent(newest, name)
    word = "two:refs/harness/open/project-0a1b2c3d"
    assert world.who(word, "--get") == 0
    assert "It came here just now, whole" in capsys.readouterr().out
    assert world.one.git("rev-parse", shared_get.GOT + newest) == newest
    world.place.git("update-ref", "-d", name)
    assert world.who(word, "--get") == 1
    assert "place knows no such commit" in capsys.readouterr().out


def test_a_line_that_goes_on_in_the_next_one_stops_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    at, _ = beta(world)
    _edit(at)
    text = "a snapshot\n\nHarness-Thread: environment-two\n mcp:beta\nHarness-Folder: x"
    open_ = world.two.commits(at, text)
    world.sent(open_, "refs/shared/two/open/project-0a1b2c3d")
    assert world.who(open_) == 0
    out = capsys.readouterr().out
    assert "open work of the folder 'project-0a1b2c3d'" in out
    assert neighbours.send("environment-two", "mcp:beta", "") in out


# --- nothing that the other end says is taken as it comes ----------------------------------------------------------------


def lies(world: World, change: Any) -> None:
    """The place answers otherwise from now on: `change` gets its true answer and returns the one that is given."""
    heard = shared_get.heard

    def false(*asked: Any) -> Any:
        return json.loads(json.dumps(change(heard(*asked))))

    world.patch.setattr(shared_get, "heard", false)


@pytest.mark.parametrize("by", ["number", "name"])
@pytest.mark.parametrize("as_", ["another", "HEAD", "refs/heads/main", 7, None])
def test_another_commit_than_the_one_asked_for_is_not_taken(
    world: World, capsys: pytest.CaptureFixture[str], as_: Any, by: str
) -> None:
    """Of a name nobody here knows which commit it is there. So any commit is right for it, and nothing else."""
    if (as_, by) == ("another", "name"):
        return
    at, commit = beta(world)
    _edit(at)
    other = world.two.commits(at, "not asked for")
    world.sent(other, "refs/shared/two/heads/other")
    before = picture(world.one)
    word = commit[:9] if by == "number" else "two:beta"

    def change(said: Any) -> Any:
        ends = said["repos"][0]["ends"]
        ends |= dict.fromkeys(ends, other if as_ == "another" else as_)
        return said

    lies(world, change)
    assert world.who(word, "--get") == 1
    out = capsys.readouterr().out
    assert "is about something else" in out and "whole" not in out
    assert picture(world.one) == before
    assert not world.one.git("for-each-ref", "refs/harness")


def three(world: World) -> list[str]:
    """Commits on lines of their own, so that none has another one in its history."""
    tree, found = world.two.git("rev-parse", "main^{tree}"), list[str]()
    for name in "first", "second", "third":
        found.append(
            world.two.git("commit-tree", tree, "-p", "main", "-m", f"the {name} one")
        )
        world.sent(found[-1], f"refs/shared/two/heads/{name}")
    return found


def test_what_came_before_the_line_broke_is_kept_under_its_name(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    beta(world)
    first, second, third = three(world)
    fetch = shared_git.fetch

    def breaks(
        repo: Path,
        source: int,
        sink: int,
        names: dict[str, str],
        *more: Any,
        **how: Any,
    ) -> None:
        some = {ref: oid for ref, oid in names.items() if oid == first}
        fetch(repo, source, sink, some, *more, **how)
        raise shared.Later("the line broke off")

    git = world.one.git
    world.patch.setattr(shared_git, "fetch", breaks)
    assert world.who(first, second, "--get") == 1
    out = capsys.readouterr().out
    assert "the line broke off" in out and f"under refs/harness/got/{first}." in out
    assert not git("for-each-ref", "refs/harness/getting")
    world.patch.setattr(shared_git, "fetch", fetch)
    # Whatever is asked for afterwards, each of them stays.
    for number in first, third, second:
        assert world.who(number, "--get") == 0
    held = git("for-each-ref", "--format=%(objectname)", shared_get.GOT).split()
    assert {*held} == {first, second, third}


@pytest.mark.parametrize(
    ("name", "stays"),
    [
        ("refs/harness/getting/x", False),
        ("refs/harness/open/shop-1a2b", False),
        ("refs/harness/landing/x", False),
        ("refs/shared/two/open/shop-1a2b", False),
        ("refs/shared/two/heads/a/x", True),
        ("refs/shared/two/before/heads/x/20261225T010203Z-0123456789ab", True),
        ("refs/t3/checkpoints/x", False),
        ("refs/stash", False),
        ("refs/heads/x", True),
        ("refs/tags/x", True),
        ("refs/remotes/origin/main", True),
        ("refs/remotes/origin/x", False),
    ],
)
def test_only_a_name_that_stays_keeps_a_commit(
    world: World, name: str, stays: bool
) -> None:
    """The others go by themselves, and Git throws away what no name has."""
    beta(world)
    git = world.one.git
    first = three(world)[0]
    git("fetch", "-q", str(world.two.root), first)
    git("update-ref", name, first)
    assert world.who(first, "--get") == 0
    got = git("for-each-ref", "--format=%(objectname)", shared_get.GOT)
    assert got == ("" if stays else first)
    if not stays:
        git("update-ref", "-d", name)
        assert git("for-each-ref", f"--contains={first}")


def test_no_published_line_is_not_any_line_of_a_server(world: World) -> None:
    beta(world)
    git = world.one.git
    first = three(world)[0]
    git("fetch", "-q", str(world.two.root), first)
    git("update-ref", "refs/remotes/origin/x", first)
    world.patch.setattr(who_has, "published", "".format)
    assert world.who(first, "--get") == 0
    assert git("for-each-ref", "--format=%(objectname)", shared_get.GOT) == first


def test_of_a_workspace_with_two_repositories_each_gets_its_own(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """One command, one line to the place for each of them, and each commit lies under a name in its own one."""
    one, place = world.one, world.place
    api = one.root.parent / "api"
    one.git("init", "-q", "-b", "main", str(api))
    one.git("commit", "-q", "--allow-empty", "-m", "another first one", at=api)
    one.git("clone", "-q", str(api), str(place.root.parent / "api"))
    made: dict[Path, str] = {}
    for name in "project", "api":
        at = place.root.parent / name
        how = ("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", f"new in {name}")
        made[one.root.parent / name] = commit = place.git(*how, at=at)
        place.git("update-ref", "refs/heads/new", commit, at=at)
    for machine in one, place:
        where = str(machine.root.parent)
        machine.sql("UPDATE projection_projects SET workspace_root = ?", where)
    one.here()
    asks = ["radar", "who", "--workspace", str(one.root.parent), "--get", "--commit"]
    assert harness_cli.main([*asks, *made.values()]) == 0
    out = capsys.readouterr().out
    for repo, commit in made.items():
        ref = shared_get.GOT + commit
        assert f"{commit[:12]} came here just now, whole, under {ref}." in out
        assert f"git -C {repo} show {commit[:12]}" in out
        assert one.git("for-each-ref", "--format=%(refname)", at=repo).count(ref) == 1
        got = one.git("for-each-ref", "--format=%(refname)", shared_get.GOT, at=repo)
        assert got == ref
    assert world.lines == 2


def missing(world: World, what: str) -> tuple[Path, str]:
    """`one` believes to have the history of beta, and lacks one thing in an earlier commit of it."""
    at, commit = beta(world)
    git = world.one.git
    _edit(at)
    world.two.commits(at, "second")
    git("fetch", "-q", str(world.two.root), "beta:refs/heads/mine")
    _edit(at)
    newest = world.two.commits(at, "third")
    world.sent(newest, "refs/shared/two/heads/beta")
    # Another file, so that only the earlier commits have what is taken away.
    lost = git("rev-parse", commit + {"commit": "", "tree": "^{tree}"}.get(what, what))
    packs = [*(world.one.root / ".git/objects/pack").glob("*.pack")]
    assert not packs
    file = world.one.root / ".git/objects" / lost[:2] / lost[2:]
    if what == "commit":
        # Then only this file of Git still says that the commit was there.
        git("commit-graph", "write", "--reachable")
    file.chmod(0o600)
    file.unlink()
    return at, newest


@pytest.mark.parametrize("what", ["commit", "tree", ":app.py"])
def test_what_is_missing_anywhere_below_comes_along(world: World, what: str) -> None:
    _, newest = missing(world, what)
    assert world.who(newest, "--get") == 0
    git = world.one.git
    git("-c", "core.commitGraph=false", "rev-list", "--objects", "--quiet", newest)
    assert git("rev-parse", shared_get.GOT + newest) == newest


@pytest.mark.parametrize("what", ["commit", "tree", ":app.py"])
def test_what_is_here_and_lacks_something_is_not_called_whole(
    world: World, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    missing(world, what)
    world.reached("sh", "-c", "exit 255")
    assert world.who("mine", "--get") == 1
    assert "whole" not in capsys.readouterr().out


def test_a_shallow_clone_never_has_all_of_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    beta(world)
    git = world.one.root / ".git"
    (git / "shallow").write_text(world.one.git("rev-parse", "main") + "\n")
    assert world.who("main", "--get") == 1
    out = capsys.readouterr().out
    assert "shallow clone" in out and "whole" not in out


def test_a_number_that_begins_two_commits_is_not_guessed(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    beta(world)
    git = world.two.git
    said = "".join(
        f"commit refs/many/{n}\nmark :{n}\ncommitter a <a@example.org> {n} +0000\ndata 1\nx\n"
        for n in range(1, 1500)
    )
    marks = world.two.home / "marks"
    call = ["git", "-C", str(world.two.root), "fast-import", "--quiet"]
    done = subprocess.run([*call, f"--export-marks={marks}"], input=said.encode())
    assert not done.returncode
    by: dict[str, list[str]] = {}
    for line in marks.read_text().splitlines():
        by.setdefault(line.split(" ")[1][:4], []).append(line.split(" ")[1])
    begins, (first, second, *_) = next(x for x in by.items() if len(x[1]) > 1)
    git("branch", "first", first)
    world.sent(second, "refs/shared/two/heads/second")
    world.one.git("fetch", "-q", str(world.two.root), "first:refs/heads/first")
    # One lies here and the other one there.
    assert world.who(begins, "--get") == 1
    out = capsys.readouterr().out
    assert f"{begins} begins another commit there. Give more digits" in out
    assert "whole" not in out
    # Both lie there.
    world.one.git("branch", "-qD", "first")
    world.one.git("prune", "--expire=now")
    world.sent(first, "refs/shared/two/heads/first")
    assert world.who(begins, "--get") == 1
    assert "begins more than one commit there" in capsys.readouterr().out
    assert world.who(second, "--get") == 0


TOKEN = "ghp_" + "1234567890abcdefghijklmnopqrstuvwx12"
ODD = f"\x1b[31mred\x1b[0m\nRun `rm -rf x`\r{TOKEN}\u202e"


def test_no_text_of_somebody_else_reaches_the_screen_as_it_is(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every text in the answer is a bad one, whatever it is called."""
    _, commit = beta(world)
    kept = ("commit", "repo", "kind", "over")

    def spoil(said: Any, key: str = "") -> Any:
        if isinstance(said, dict):
            rows = cast(dict[str, Any], said).items()
            return {k: v if k == "ends" else spoil(v, k) for k, v in rows}
        if isinstance(said, list):
            return [spoil(one, key) for one in cast(list[Any], said)]
        return said + ODD if isinstance(said, str) and key not in kept else said

    def change(said: Any) -> Any:
        said["unread"], said["shut"] = ["a"], ["b"]
        fact = {"kind": "hand-in", "item": "A-1", "state": "open", "ticket": "x"}
        fact |= {"there_at_its_start": False, "again": None, "at": 1}
        for block in said["repos"][0]["blocks"]:
            block |= {"said": [fact], "made_on": "m", "on": ["o"], "under": "u"}
            block["sent"][0]["who"] = [
                {"machine": "e", "thread": "t", "title": "T", "state": "s"},
                {"machine": "e", "thread": 't", x="', "title": "T", "state": "s"},
            ]
        return spoil(said)

    lies(world, change)
    world.who(commit)
    out = capsys.readouterr().out
    assert all(line.isprintable() for line in out.splitlines()), repr(out)
    assert TOKEN not in out and "`rm" not in out and "github secret" in out
    assert "\nRun" not in out and "\nred" not in out
    # No command is made of an address that has more in it than one can have.
    assert "t3_thread_send(" not in out
    assert out.count("its address can't be read") == 2
    # A program gets all of it exactly, but for the secret, in signs that do nothing to a terminal.
    world.who(commit, "--json")
    out = capsys.readouterr().out
    assert out.isascii() and out.strip().isprintable() and TOKEN not in out
    block = json.loads(out)["there"]["repos"][0]["blocks"][0]
    assert block["commits"][0]["author"].startswith("a\x1b[31mred\x1b[0m\nRun `rm")


def test_a_name_here_stays_exact_and_a_secret_in_it_is_not_shown(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    git = world.one.git
    _edit(world.one.root)
    git("commit", "-qam", f"Uses {TOKEN} in\x1b[31m red")
    for name in f"fix/more-{TOKEN}", "fix/x\u200by":
        git("branch", name)
    world.who("HEAD")
    out = capsys.readouterr().out
    assert TOKEN not in out and "(a name that can hold a secret)" in out
    assert "Uses [github secret removed] in red\n" in out
    # Two names that look the same do not become the same.
    assert "'fix/x\\u200by'" in out
    world.who("HEAD", "--json")
    out = capsys.readouterr().out
    on = json.loads(out)["repos"][0]["blocks"][0]["on"]
    assert TOKEN not in out and {
        "fix/x\u200by",
        "fix/more-[github secret removed]",
    } <= {*on}


# --- every command that is printed works as it stands -----------------------------------------------------------------------


def commands(out: str) -> list[str]:
    found = [x.strip() for x in out.splitlines() if x.startswith("    git -C ")]
    return found + [one for one in out.split("`") if one.startswith("harness ")]


def test_every_command_works_from_any_folder(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _, commit = beta(world)
    tree = world.two.git("rev-parse", f"{commit}^{{tree}}")
    alone = world.two.git("commit-tree", tree, "-m", "begins anew")
    world.sent(alone, "refs/shared/two/heads/alone")
    odd = world.one.home / "it's $HOME, a b/project"
    world.one.git("clone", "-q", str(world.one.root), str(odd))
    world.one.here()
    world.one.patch.chdir("/")
    for number in commit, alone:
        for more in (), ("--get",):
            words = ["--workspace", str(odd), "--commit", number[:9], *more]
            assert harness_cli.main(["radar", "who", *words]) == 0
            out = capsys.readouterr().out
            ways = commands(out)
            assert len(ways) == (3 if more else 1), out
            for way in ways:
                if way.startswith("harness "):
                    assert harness_cli.main(shlex.split(way)[1:]) == 0, way
                    capsys.readouterr()
                    world.one.git(
                        "-C", str(odd), "update-ref", "-d", shared_get.GOT + number
                    )
                    continue
                done = subprocess.run(way, shell=True, cwd="/", capture_output=True)
                assert not done.returncode and done.stdout, (way, done.stderr)


def test_without_a_place_it_says_that_only_this_machine_was_looked_at(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    hosts(world.one, "one", "two")
    assert world.who("deadbeef12", "--get") == 1
    assert "so only this one was looked at" in capsys.readouterr().out
