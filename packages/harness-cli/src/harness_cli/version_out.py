"""How our own versions go live: `harness release put COMMIT` has one checked and packed wherever there is room, publishes it and brings it
onto every machine of host.toml at the same time. `seen`, `look` and `back` are what `[live]` asks for beside it.

What is tried is what is installed: one package of wheels, checksums and skills. Each machine builds its program from it, compares it
with the one it has and goes back by itself (`version_there`). One that is off holds nothing up and gets the next version."""

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, NamedTuple, cast

from harness_cli import private_list, release_check, version_check
from harness_cli.release_check import STEP_S, execute, late
from harness_core import (
    calm_git,
    files,
    leak,
    machines,
    neighbours,
    paths,
    stays,
    threads,
    version_there,
    who_has,
)
from harness_core.errors import HarnessError
from harness_core.live import AGAIN

type Row = dict[str, Any]
HERE_S, TAKE_S, ASK_S = 15, 420, 20
_LOAD: Final = "import sys;b=sys.stdin.buffer;c=b.read(int(b.readline()));exec(compile(c,'version_there','exec'),{'__name__':'__main__'})"
_THERE: Final = Path(version_there.__file__).read_bytes()
"""Read together with this program, because `put` exchanges the files of both."""
KEPT: Final = 5
"""So many versions with their package and their logs stay here."""
_PACKAGE, _WHY = "package.tgz", "NO PACKAGE "
BRANCHES: Final = "version/"
"""Each version has one of its own at the remote, only for as long as its pull request needs it."""


class Stopped(Exception):
    """Nothing goes out, and this is why."""


class Nobody(Exception):
    """Nobody could look at it, so it is neither good nor bad. Whoever has called this tries again by itself (`live.AGAIN`)."""


class Place(NamedTuple):
    """`reach` is what stands before a command there, `shell` a program that reads it instead."""

    name: str
    reach: tuple[str, ...]
    shell: str
    python: str


class Said(NamedTuple):
    word: str
    has: str = ""
    bad: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()


def everywhere(config: paths.HarnessPaths) -> list[Place]:
    """This machine and each other account of host.toml once, also one that only does runs."""
    found = {"": Place(neighbours.name_here(config.state) or machines.HERE, (), "", sys.executable)}  # fmt: skip
    for table in ("machines", "helpers"):
        for name, row in machines.load(config, table).items():
            there = machines.reach(row)
            found.setdefault(f"{row['ssh']} {there.shell}", Place(name, there.reach, there.shell, there.python))  # fmt: skip
    names = [one.name for one in found.values()]
    return [one._replace(name=f"{one.name}-{at}") if names.index(one.name) < at else one for at, one in enumerate(found.values())]  # fmt: skip


def ask(place: Place, words: Sequence[str], limit_s: float, package: bytes = b"") -> Said:  # fmt: skip
    """Run `version_there` on that machine, which needs only a Python for it."""
    code = _THERE
    call = [place.python, "-I", "-c", _LOAD, *words]
    if not place.reach:
        argv, first = call, b""
    elif place.shell:
        # Bash takes no more of the pipe than this line.
        argv, first = [*place.reach, place.shell], f"{shlex.join(call)}; exit 127\n".encode()  # fmt: skip
    else:
        argv, first = [*place.reach, shlex.join(call)], b""
    given = first + f"{len(code)}\n".encode() + code + package
    try:
        done = subprocess.run(argv, input=given, capture_output=True, timeout=limit_s)
    except subprocess.TimeoutExpired:
        return Said("late", bad=("it gives no answer in time",))
    except OSError as exc:
        return Said("away", bad=(str(exc.strerror),))
    if done.returncode == 255:
        return Said("away", bad=(_last(done.stderr) or "it can't be reached",))
    for line in reversed(done.stdout.decode(errors="replace").splitlines()):
        with suppress(ValueError, KeyError, TypeError):
            its = json.loads(line)
            return Said(its["word"], its["has"], tuple(its["bad"]), tuple(its["steps"]))
        if words[0] == "has" and re.fullmatch(r"[0-9a-f]{40}|", line.strip()):  # fmt: skip
            return Said("has", line.strip())
    return Said("late", bad=(_last(done.stderr) or f"it ended with {done.returncode}",))


def _last(said: bytes) -> str:
    lines = [one for one in said.decode(errors="replace").splitlines() if one.strip()]
    return threads.one_line(lines[-1], 200) if lines else ""


def all_(config: paths.HarnessPaths, words: Sequence[str], limit_s: float, package: bytes = b"", only: str = "") -> dict[str, Said]:  # fmt: skip
    those = [one for one in everywhere(config) if only in ("", one.name)]
    if not those:
        raise Stopped(f"No machine is called {only}.")

    def asks(one: Place) -> Said:
        return ask(one, words, limit_s, package)

    with ThreadPoolExecutor(len(those)) as pool:
        said = pool.map(asks, those)
        return {one.name: it for one, it in zip(those, said, strict=True)}


# --- the package ----------------------------------------------------------------------------------------------------


def _does(call: Sequence[str], at: Path, env: Mapping[str, str] | None = None, limit_s: float = STEP_S) -> str:  # fmt: skip
    what = " ".join(call[:4])
    try:
        return execute(call, at, dict(os.environ if env is None else env), limit_s).decode(errors="replace")  # fmt: skip
    except subprocess.CalledProcessError as exc:
        raise Stopped(f"{what}: {_last(exc.stderr or exc.stdout or b'')}") from None
    except subprocess.TimeoutExpired:
        raise Nobody(f"{what} came to no end in {limit_s / 60:.0f} minutes") from None


def _env(home: Path | None = None) -> dict[str, str]:
    env = version_there.clean(home or Path.home())
    return env | {"UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or str(Path.home() / ".cache/uv")}  # fmt: skip


def pack(tree: Path, work: Path, commit: str, wheels: Sequence[Path]) -> bytes:
    """What goes to each machine: our wheels, what they need from others by the lock and its checksums, and the skills."""
    out, home = work / "out", work / "home-of-skills"
    (out / "wheels").mkdir(parents=True)
    home.mkdir(mode=0o700)
    for one in wheels:
        shutil.copy(one, out / "wheels")
    _does(["uv", "--no-config", "export", "-q", "--frozen", "--all-packages", "--no-dev", "--no-emit-workspace", "--format", "requirements-txt", "-o", str(out / "needs.txt")], tree, _env())  # fmt: skip
    pin = hashlib.sha256((tree / "skills/manifest.json").read_bytes()).hexdigest()
    _does([sys.executable, "-m", "harness_cli", "skills", "bundle", "--release-root", str(tree), "--revision", commit, "--pin", pin], tree, _env(home))  # fmt: skip
    data = version_there.data(home)
    (out / "package.json").write_text(json.dumps({"commit": commit, "pin": pin}))
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name in ("package.json", "needs.txt", "wheels"):
            tar.add(out / name, name)
        tar.add(data / "skill-revisions" / f"{commit}.json", f"skill-revisions/{commit}.json")  # fmt: skip
        tar.add(data / "skill-releases" / pin, f"skill-releases/{pin}")
    return packed.getvalue()


def tried(work: Path, commit: str, package: bytes) -> None:
    """Install it once in an empty home, as a machine will that has none yet."""
    home = work / "tried"
    (home / ".claude").mkdir(parents=True, mode=0o700)
    code = Path(version_there.__file__)
    done = subprocess.run([sys.executable, "-I", str(code), "take", commit, sys.executable], input=package, env=_env(home), capture_output=True, timeout=STEP_S)  # fmt: skip
    if done.returncode or version_there.has(version_there.data(home) / "runtime") != commit:  # fmt: skip
        why = f"A trial in an empty home: {_last(done.stdout or done.stderr)}"
        raise (Nobody if b'"word": "late"' in done.stdout else Stopped)(why)


def make(tree: Path, commit: str, to: Path) -> int:
    """In a copy of the version, on whichever machine has room (`_made`): build its package, look at what came out, and try it. The copy
    does it with its own program, so a new part of the package needs no version before it that knows it."""
    with TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        work = Path(temp)
        try:
            wheels, lib = release_check.build(tree, work, offline=False)
            rules = leak.Ruleset.local(private_list.read()[0])
            if hits := [hit for one in wheels for hit in leak.scan_archive(rules, one, path=one.name).hits]:  # fmt: skip
                raise Stopped(f"The leak scan of the package: {hits[0].render()}")
            if not release_check.resources_match(tree / release_check.CORE, lib / "harness_core"):  # fmt: skip
                raise Stopped("The core package lacks the budgets of the skills.")
            release_check.observe(tree, lib, work)
            package = pack(tree, work, commit, wheels)
            tried(work, commit, package)
        except (Stopped, Nobody, HarnessError, subprocess.SubprocessError) as exc:
            why = _last(exc.stderr or b"") if isinstance(exc, subprocess.CalledProcessError) else str(exc)  # fmt: skip
            print(f"{_WHY}{'a step came to no end' if late(exc) else why}")
            return AGAIN if isinstance(exc, Nobody) or late(exc) else 1
    (to / _PACKAGE).write_bytes(package)
    return 0


def _made(check: version_check.Check) -> bytes:
    """The package, from whoever had room to make it."""
    to = check.at / "made"
    shutil.rmtree(to, ignore_errors=True)
    size = ["--cores", "2", "--memory", "3", "--bring", str(to)]
    its = check.run("package", "auto", size, ["uv", "run", "--no-sync", "harness", "release", "make", check.commit])  # fmt: skip
    said = (check.at / "package.log").read_text(errors="replace").splitlines()
    why = next((x.removeprefix(_WHY) for x in reversed(said) if x.startswith(_WHY)), its.get("reason") or "no report")  # fmt: skip
    if its.get("outcome") != "finished" or its["exit_code"] == AGAIN:
        raise Nobody(f"the package: {why}")
    if its["exit_code"]:
        raise Stopped(f"The package can't be made: {why}")
    try:
        return (to / _PACKAGE).read_bytes()
    except FileNotFoundError:
        raise Nobody("the package did not come back") from None
    finally:
        shutil.rmtree(to, ignore_errors=True)


# --- put, seen, look, back ------------------------------------------------------------------------------------------


def _store(config: paths.HarnessPaths) -> Path:
    return files.ensure_private_dir(config.ensure_state_dir(config.state) / "releases", base=config.state)  # fmt: skip


def _commit(root: Path, name: str) -> str:
    return calm_git.look(root, "rev-parse", "--verify", f"{name}^{{commit}}").decode().strip()  # fmt: skip


def _kept(file: Path) -> Row:
    return cast(Row, files.read_state(file, default={}))


def _released(root: Path, commit: str, live: str, accept: str) -> None:
    """Whether anything that is to be published must not be. The private names and the whole history are only here."""
    looks = [sys.executable, "-m", "harness_cli", "release", "check", "--source", "--base", live, "--candidate", commit, "--json"]  # fmt: skip
    done = subprocess.run([*looks, *(["--accept", accept] if accept else [])], cwd=root, env=_env(), capture_output=True, text=True, timeout=2 * STEP_S)  # fmt: skip
    said = cast(Row, json.loads(done.stdout or "{}"))
    if said.get("verdict") == "pass":
        return
    if holds := " ".join(said.get("holds", ())):
        # Only what is bound to these two commits can be taken as it is. All else has to be mended.
        takes = f" For the lead, if it is right as it is: `harness release accept {commit[:12]} {its}`." if (its := said.get("digest")) and not said.get("accepted") else ""  # fmt: skip
        raise Stopped(f"The release check holds it.{takes} It says: {holds}")
    # An older checker calls everything that it didn't expect `unavailable`, also a step that took too long.
    if (error := said.get("error", "it gives no answer")) in ("late", "unavailable") or not said:  # fmt: skip
        raise Nobody(f"the release check came to no end ({error})")
    raise Stopped(f"The release check says no: {error}. {said.get('diagnostic', '')}".strip())  # fmt: skip


def _checked(root: Path, commit: str, live: str, at: Path, accept: str) -> bytes:
    """The package, once everything that could be wrong with this commit has been looked at. All of it at once, and what needs a
    processor on whichever machine has room."""
    check = version_check.Check(root, commit, live, at)
    with ThreadPoolExecutor(2) as beside:
        source, made = beside.submit(_released, root, commit, live, accept), beside.submit(_made, check)  # fmt: skip
        said = check.verdict()
        if said.word == version_check.NONE:
            print(f"No result ({said.why[0]}), so once more.", flush=True)
            said = check.verdict()
    print(f"{said.word} {commit[:12]}" + "".join(f"\n  {one}" for one in said.why), flush=True)  # fmt: skip
    # What is red stays red, also if somebody else could say nothing.
    if said.word == version_check.RED:
        raise Stopped(f"{said.word}: {said.why[0]}")
    source.result()
    package = made.result()
    if said.word != version_check.GREEN:
        raise Nobody(f"{said.word}: {said.why[0]}")
    files.atomic_write(at.parent / "skipped.json", json.dumps(check.skipped()).encode())
    return package


def _published(root: Path, live: str, commit: str) -> str:
    """`main` at the remote goes forward to it, and never anywhere else. Before that it gets a pull request of its own, with the words
    of its commits. Without one it goes out all the same, and this says why there is none."""
    env, branch, trouble = _calm(), f"{BRANCHES}{commit[:12]}", ""
    log = calm_git.look(root, "log", "--reverse", "--no-merges", "--format=%s%x00%b%x01", f"{live}..{commit}")  # fmt: skip
    its = [one.strip("\n").partition("\0") for one in log.decode(errors="replace").split("\1") if one.strip()]  # fmt: skip
    title = its[-1][0] + (f", and {len(its) - 1} more" if len(its) > 1 else "") if its else commit[:12]  # fmt: skip
    text = "\n\n".join(f"### {title_}\n\n{body.strip()}" for title_, _, body in its)
    try:
        _does(["git", "push", "-q", "origin", f"{commit}:refs/heads/{branch}"], root, env, 120)  # fmt: skip
        opens = ["gh", "pr", "create", "--base", "main", "--head", branch, "--title", title[:250], "--body", text[:60_000]]  # fmt: skip
        done = subprocess.run(opens, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)  # fmt: skip
        if done.returncode and "already exists" not in done.stderr:
            trouble = _last((done.stderr or done.stdout).encode())
    except (Stopped, Nobody, OSError, subprocess.SubprocessError) as exc:
        trouble = threads.one_line(str(exc), 200)
    _does(["git", "push", "-q", "origin", f"{commit}:refs/heads/main"], root, env)
    _does(["git", "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main"], root, env)  # fmt: skip
    return f"It has no pull request: {trouble}" if trouble else ""


def _calm() -> dict[str, str]:
    """The account that this checkout names, and not the one of whoever has called this."""
    return {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")} | {"GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}  # fmt: skip


def _swept(root: Path, commit: str) -> None:
    """The branches of the versions go, once their pull requests have noticed that `main` has them. Also one that was left behind."""
    env, branch = _calm(), f"{BRANCHES}{commit[:12]}"
    asks = ["gh", "pr", "view", branch, "--json", "state", "--jq", ".state"]
    state = ""
    with suppress(Stopped, Nobody, HarnessError, OSError, subprocess.SubprocessError):  # fmt: skip
        for again in range(10):
            time.sleep(3 if again else 0)
            # harness: allow-loop-io one question every three seconds until it has noticed
            state = subprocess.run(asks, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30).stdout.strip()  # fmt: skip
            if state != "OPEN":
                break
        rows = [one.split("\t") for one in _does(["git", "ls-remote", "--heads", "origin", f"{BRANCHES}*"], root, env, 60).splitlines()]  # fmt: skip
        here = [one for one in who_has.commits_of(root, [id_ for id_, _ in rows]) if one]  # fmt: skip
        outside = calm_git.look(root, "rev-list", *here, "--not", "refs/remotes/origin/main").decode().split() if here else []  # fmt: skip
        # Without its branch, one that is still open would count as given up. That one goes with the next version.
        if gone := [f":{name}" for id_, name in rows if id_ in {*here} - {*outside} and not (state == "OPEN" and name.endswith(branch))]:  # fmt: skip
            _does(["git", "push", "-q", "origin", *gone], root, env, 120)


def put(config: paths.HarnessPaths, root: Path, commit: str, place: str = "", *, sends: bool = True) -> int:  # fmt: skip
    """Onto all machines, or onto one that was away while the others got what is live now. If it isn't sent, it is only checked and its
    package lies here, so that sending it takes no longer than that."""
    # From here on the files of this program are exchanged.
    stays.load("harness_core", "harness_cli")
    store = _store(config)
    at = files.ensure_private_dir(store / commit[:12], base=config.state)
    last, kept = store / "last.json", at / _PACKAGE
    accept, trouble = _kept(store / "accepted.json").get(commit, ""), ""
    try:
        live = _commit(root, "refs/remotes/origin/main")
        both = calm_git.look(root, "merge-base", live, commit, missing=True).decode().strip()  # fmt: skip
        if not place and both != live:
            raise Stopped("The published main has something that this one lacks.")
        if place and (both != commit or not kept.is_file()):
            raise Stopped(f"{place} alone gets only what is live already, and its package is here no more.")  # fmt: skip
        if not kept.is_file():
            # Published already, and only the package is gone: then it is checked against what came before it.
            files.atomic_write(kept, _checked(root, commit, live if live != commit else _commit(root, f"{commit}^"), at, accept))  # fmt: skip
        if sends and live != commit and not place:
            trouble = _published(root, live, commit)
    except (Stopped, Nobody, HarnessError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, Nobody) or late(exc):
            print(f"{'Not sent yet, because nobody' if sends else 'Nobody'} could look at it: {exc if isinstance(exc, Nobody) else 'a step came to no end'}")  # fmt: skip
            return AGAIN
        print(f"{'Not sent. ' * sends}{exc}")
        return 1
    if not sends:
        print(f"{commit[:9]} is checked, and its package lies here.")
        return 0
    began, was = time.monotonic(), version_there.has(version_there.data() / "runtime")
    was = os.environ.get("LIVE") or (_kept(last).get("was", "") if was == commit else was)  # fmt: skip
    there = [str(root)] + ([str(root.relative_to(Path.home()))] if root.is_relative_to(Path.home()) else [])  # fmt: skip
    said = all_(config, ["take", commit, "", *there], TAKE_S, kept.read_bytes(), only=place)  # fmt: skip
    now = {k: v._asdict() for k, v in said.items()}
    before = _kept(last)
    if place and before.get("commit") == commit:
        its = before | {"said": before["said"] | now}
    else:
        its = {"commit": commit, "was": was, "said": now, "trouble": trouble}
    files.atomic_write(last, json.dumps(its).encode())
    for name, one in said.items():
        print(f"{name}: {one.word}" + "".join(f"\n  {x}" for x in (*one.bad, *one.steps)))  # fmt: skip
    has = [name for name, one in said.items() if one.has == commit]
    refused = [name for name, one in said.items() if one.word in ("went back", "not taken")]  # fmt: skip
    print(f"{len(has)} of {len(said)} machines have it after {time.monotonic() - began:.0f} s")  # fmt: skip
    if place:
        return 0 if has else 1
    if trouble:
        print(trouble)
    for old in sorted((x for x in store.iterdir() if x.is_dir()), key=lambda x: x.stat().st_mtime)[:-KEPT]:  # fmt: skip
        shutil.rmtree(old, ignore_errors=True)
    if len(refused) > len(has):
        # What most can't take is wrong itself, not one of the machines.
        if has:
            back(config, "", was)
        print(f"Most machines can't take it: {said[refused[0]].bad[0]}")
        has = []
    _swept(root, commit)
    return 0 if has else 1


def seen(config: paths.HarnessPaths) -> int:
    for name, one in all_(config, ["has"], ASK_S).items():
        print(f"{name} {one.has}" if one.has else f"{name} away {(one.bad or ('it has no harness',))[0]}")  # fmt: skip
    return 0


def look(config: paths.HarnessPaths) -> int:
    """One line for each thing that is worse there than before, and one for each step that only a person can do."""
    last = _kept(_store(config) / "last.json")
    before = last.get("said", {})
    if last.get("trouble"):
        print(f"main: STEP {last['trouble']}")
    found = all_(config, ["look"], TAKE_S)
    for name, one in found.items():
        if one.word == "away" or not one.has:
            continue
        for text in one.bad:
            print(f"{name}: {text}")
        for text in one.steps:
            print(f"{name}: STEP {text}")
        if (was := before.get(name)) and was["word"] in ("went back", "not taken"):  # fmt: skip
            print(f"{name}: STEP It keeps the version of before, because {was['bad'][0]}")  # fmt: skip
    return (
        1
        if any(one.bad and one.has and one.word != "away" for one in found.values())
        else 0
    )


def back(config: paths.HarnessPaths, place: str, commit: str = "") -> int:
    """To one version, named to each machine. "The one of before" is another one where this one was never taken."""
    commit = commit or _kept(_store(config) / "last.json").get("was", "")
    if not commit:
        raise Stopped("Say to which version: harness release back --to COMMIT")
    said = all_(config, ["back", commit], TAKE_S, only=place)
    for name, one in said.items():
        print(f"{name}: {one.word}" + "".join(f"\n  {x}" for x in one.bad))
    return 0 if any(one.word.startswith("back on") for one in said.values()) else 1


def run(argv: Sequence[str]) -> int:
    if "check" in argv[:1] or argv[:1] and argv[0].startswith("--"):
        return release_check.run(argv)
    parser = argparse.ArgumentParser(prog="harness release", description=__doc__)
    those = parser.add_subparsers(dest="action", required=True)
    puts = those.add_parser("put")
    puts.add_argument("commit")
    puts.add_argument("place", nargs="?", default="")
    those.add_parser("seen", help="Each machine with the version it has.")
    those.add_parser("look", help="What is worse there than before.")
    goes = those.add_parser("back", help="The version of before, everywhere or in one place.")  # fmt: skip
    goes.add_argument("place", nargs="?", default="")
    goes.add_argument("--to", default="", metavar="COMMIT")
    ready = those.add_parser("ready", help="Check a version and make its package, and send nothing.")  # fmt: skip
    ready.add_argument("commit")
    makes = those.add_parser("make", help="In a copy of a version: its package, tried once, into $HARNESS_OUT.")  # fmt: skip
    makes.add_argument("commit")
    accept = those.add_parser("accept", help="The lead takes what the release check holds, as it is.")  # fmt: skip
    accept.add_argument("commit")
    accept.add_argument("digest")
    args = parser.parse_args(argv)
    config = paths.resolve()
    if args.action == "seen":
        return seen(config)
    if args.action == "look":
        return look(config)
    if args.action == "back":
        try:
            return back(config, args.place, args.to)
        except Stopped as exc:
            print(exc)
            return 1
    root = Path.cwd()
    if args.action == "make":
        return make(root, args.commit, Path(os.environ["HARNESS_OUT"]))
    commit = _commit(root, args.commit)
    if args.action == "accept":
        file = _store(config) / "accepted.json"
        kept = _kept(file)
        files.atomic_write(file, json.dumps({**kept, commit: args.digest}).encode())
        print(f"{commit[:9]} may go out with that. `harness live go` tries again.")
        return 0
    return put(config, root, commit, getattr(args, "place", ""), sends=args.action == "put")  # fmt: skip
