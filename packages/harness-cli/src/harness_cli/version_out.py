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
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Any, Final, NamedTuple, cast

from harness_cli import private_list, release_check, version_check
from harness_cli.release_check import STEP_S, execute, late
from harness_core import (
    calm_git,
    files,
    leak,
    live_route,
    machines,
    neighbours,
    paths,
    pulls_ask,
    stays,
    threads,
    version_there,
    waits,
)
from harness_core import live as releases
from harness_core.errors import HarnessError
from harness_core.live import AGAIN, may_retry

type Row = dict[str, Any]
HERE_S, TAKE_S, ASK_S = 15, 420, 20
_LOAD: Final = "import sys;b=sys.stdin.buffer;c=b.read(int(b.readline()));exec(compile(c,'version_there','exec'),{'__name__':'__main__'})"
_THERE: Final = Path(version_there.__file__).read_bytes()
KEPT: Final = 5
_PACKAGE, _WHY = "package.tgz", "NO PACKAGE "
BRANCHES: Final = "version/"
_PUSH: Final = ("git", "push", "-q", "--no-follow-tags", "--recurse-submodules=no")


class Stopped(Exception):
    pass


class Nobody(Exception):
    pass


class Place(NamedTuple):
    name: str
    reach: tuple[str, ...]
    shell: str
    python: str


class Said(NamedTuple):
    word: str
    has: str = ""
    bad: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    stamp: str = ""
    unsent: bool = False
    target: str = ""
    site: str = ""
    operation: str = ""


def _target(place: Place) -> str:
    return hashlib.sha256(json.dumps(place).encode()).hexdigest()


def everywhere(config: paths.HarnessPaths) -> list[Place]:
    found = {"": Place(neighbours.name_here(config.state) or machines.HERE, (), "", sys.executable)}
    for table in ("machines", "helpers"):
        for name, row in machines.load(config, table).items():
            there = machines.reach(row)
            found.setdefault(f"{row['ssh']} {there.shell}", Place(name, there.reach, there.shell, there.python))
    names: dict[str, int] = {}
    return [one._replace(name=f"{one.name}-{at}") if names.setdefault(one.name, at) < at else one for at, one in enumerate(found.values())]


def destinations(config: paths.HarnessPaths, places: list[Place] | None = None) -> live_route.Delivery:
    chosen = everywhere(config) if places is None else places
    here = neighbours.name_here(config.state)
    known = machines.load(config) | machines.load(config, "helpers")
    by_route = {(p.reach, p.shell, p.python): p.name for p in chosen if p.reach}
    labels: dict[str, str] = {}
    for name, row in known.items():
        route = machines.reach(row)
        canonical = by_route.get((route.reach, route.shell, route.python))
        if not canonical or name == here:
            raise releases.Unseen("live_target", "A release destination has changed.")
        labels[name] = canonical
    result = {place.name: _target(place) for place in chosen}
    if (
        not here
        or len(result) != len(chosen)
        or len(by_route) + 1 != len(chosen)
        or [p.name for p in chosen if not p.reach] != [here]
        or set(labels.values()) != result.keys() - {here}
        or any(labels[k] != k for k in result.keys() - {here})
    ):
        raise releases.Unseen("live_target", "Release destinations are ambiguous.")

    def observe() -> dict[str, live_route.Receipt]:
        with ThreadPoolExecutor(max_workers=4) as pool:
            seen = dict(zip(result, pool.map(_receipt, chosen), strict=True))
        if len({r.stamp for r in seen.values()}) != len(result) or len({r.site for r in seen.values()}) != len(result):
            raise releases.Unseen("live_target", "Two destinations returned the same installation or stamp.")
        return seen

    return live_route.Delivery(result, labels, observe)


def _receipt(place: Place) -> live_route.Receipt:
    challenge = os.urandom(16).hex()
    answer = ask(place, ["receipt", challenge], ASK_S)
    if (
        answer.word != "receipt " + challenge
        or answer.bad
        or not re.fullmatch("[0-9a-f]{40}", answer.has)
        or not re.fullmatch("[0-9a-f]{32}", answer.stamp)
        or not re.fullmatch("[0-9a-f]{64}", answer.site)
    ):
        raise releases.Unseen("live_target", f"Cannot confirm the installation at {place.name}.")
    return live_route.Receipt(answer.has, answer.stamp, answer.site, answer.operation)


def _transfer(
    argv: Sequence[str], first: bytes, loader: bytes, package: bytes, limit_s: float, confirm: Callable[[bool], bool] | None
) -> tuple[subprocess.CompletedProcess[bytes], bool]:
    with TemporaryFile() as errors, subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors) as proc:
        assert proc.stdin and proc.stdout
        timer = threading.Timer(limit_s, proc.kill)
        timer.start()
        sent = False
        try:
            proc.stdin.write(first)
            proc.stdin.flush()
            read = proc.stdout.readline
            if b"HARNESS READY\n" in iter(lambda: read(1024), b""):
                sent = True
                proc.stdin.write(loader)
                proc.stdin.flush()
                if confirm:
                    if read(128) != b"HARNESS MATCH\n" or not confirm(False):
                        raise Stopped("The installation or permission to send changed.")
                    proc.stdin.write(package)
                    proc.stdin.flush()
                    if read(128) != b"HARNESS PREPARED\n" or not confirm(True):
                        raise Stopped("The installation or permission to switch changed.")
                    package = b"switch\n"
            output, _ = proc.communicate(package if sent else b"")
            errors.seek(0)
            return subprocess.CompletedProcess(argv, proc.returncode, output, errors.read()), not sent
        finally:
            if proc.poll() is None:
                with suppress(OSError):
                    proc.communicate()
            timer.cancel()
            timer.join()


def ask(place: Place, words: Sequence[str], limit_s: float, package: bytes = b"", *, confirm: Callable[[bool], bool] | None = None) -> Said:
    code = _THERE
    handshake = confirm is not None or words[0] == "take" and bool(os.environ.get("HARNESS_LIVE_BATCH"))
    load = "print('HARNESS READY',flush=True);" + _LOAD if handshake else _LOAD
    call = [place.python, "-I", "-c", load, *words]
    if not place.reach:
        argv, first = call, b""
    elif place.shell:
        # Bash takes no more of the pipe than this line: https://pubs.opengroup.org/onlinepubs/9799919799/utilities/sh.html
        status = "$?" if handshake else "127"
        argv, first = [*place.reach, place.shell], f"{shlex.join(call)}; exit {status}\n".encode()
    else:
        argv, first = [*place.reach, shlex.join(call)], b""
    loader = f"{len(code)}\n".encode() + code
    unsent = False
    try:
        if handshake:
            done, unsent = _transfer(argv, first, loader, package, limit_s, confirm)
        else:
            done = subprocess.run(argv, input=first + loader + package, capture_output=True, timeout=limit_s)
    except subprocess.TimeoutExpired:
        return Said("late", bad=("it gives no answer in time",))
    except OSError as exc:
        return Said("away", bad=(str(exc.strerror),))
    if done.returncode == 255:
        return Said("away", bad=(_last(done.stderr) or "it can't be reached",), unsent=unsent)
    for line in reversed(done.stdout.decode(errors="replace").splitlines()):
        with suppress(ValueError, KeyError, TypeError):
            its = json.loads(line)
            return Said(
                its["word"],
                its["has"],
                tuple(its["bad"]),
                tuple(its["steps"]),
                its.get("stamp", "") if done.returncode == 0 else "",
                site=its.get("site", ""),
                operation=its.get("operation", ""),
            )
        if words[0] == "has" and re.fullmatch(r"[0-9a-f]{40}|", line.strip()):
            return Said("has", line.strip())
    return Said("late", bad=(_last(done.stderr) or f"it ended with {done.returncode}",))


def _last(said: bytes) -> str:
    lines = [one for one in said.decode(errors="replace").splitlines() if one.strip()]
    return threads.one_line(lines[-1], 200) if lines else ""


def all_(config: paths.HarnessPaths, words: Sequence[str], limit_s: float, package: bytes = b"", only: str = "") -> dict[str, Said]:
    those = [one for one in everywhere(config) if only in ("", one.name)]
    if not those:
        raise Stopped(f"No machine is called {only}.")

    def asks(one: Place) -> Said:
        return ask(one, words, limit_s, package)._replace(target=_target(one))

    with ThreadPoolExecutor(len(those)) as pool:
        said = pool.map(asks, those)
        return {one.name: it for one, it in zip(those, said, strict=True)}


def _does(call: Sequence[str], at: Path, env: Mapping[str, str] | None = None, limit_s: float = STEP_S) -> str:
    what = " ".join(call[:4])
    try:
        return execute(call, at, dict(os.environ if env is None else env), limit_s).decode(errors="replace")
    except subprocess.CalledProcessError as exc:
        raise Stopped(f"{what}: {_last(exc.stderr or exc.stdout or b'')}") from None
    except subprocess.TimeoutExpired:
        raise Nobody(f"{what} came to no end in {limit_s / 60:.0f} minutes") from None


def _env(home: Path | None = None) -> dict[str, str]:
    env = version_there.clean(home or Path.home())
    return env | {"UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or str(Path.home() / ".cache/uv")}


def pack(tree: Path, work: Path, commit: str, wheels: Sequence[Path]) -> bytes:
    out = work / "out"
    (out / "wheels").mkdir(parents=True)
    for one in wheels:
        shutil.copy(one, out / "wheels")
    export = ["uv", "--no-config", "export", "-q", "--frozen", "--all-packages", "--no-dev", "--no-emit-workspace", "--format", "requirements-txt"]
    _does([*export, "-o", str(out / "needs.txt")], tree, _env())
    pin = hashlib.sha256((tree / "skills/manifest.json").read_bytes()).hexdigest()
    release_check.carry_skills(tree, out, commit, pin)
    (out / "package.json").write_text(json.dumps({"commit": commit, "pin": pin, "tools": json.loads((tree / "runtime.json").read_text())}))
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name in ("package.json", "needs.txt", "wheels"):
            tar.add(out / name, name)
        tar.add(out / "skill-revisions" / f"{commit}.json", f"skill-revisions/{commit}.json")
        tar.add(out / "skill-releases" / pin, f"skill-releases/{pin}")
    return packed.getvalue()


def tried(work: Path, commit: str, package: bytes) -> None:
    home = work / "tried"
    (home / ".claude").mkdir(parents=True, mode=0o700)
    code = Path(version_there.__file__)
    done = subprocess.run([sys.executable, "-I", str(code), "take", commit, sys.executable], input=package, env=_env(home), capture_output=True, timeout=STEP_S)
    if done.returncode or version_there.has(version_there.data(home) / "runtime") != commit:
        why = f"A trial in an empty home: {_last(done.stdout or done.stderr)}"
        raise (Nobody if b'"word": "late"' in done.stdout else Stopped)(why)


def make(tree: Path, commit: str, to: Path) -> int:
    with TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        work = Path(temp)
        try:
            wheels, lib = release_check.build(tree, work, offline=False)
            rules = leak.Ruleset.local(private_list.read()[0])
            if hits := [hit for one in wheels for hit in leak.scan_archive(rules, one, path=one.name).hits]:
                raise Stopped(f"The leak scan of the package: {hits[0].render()}")
            if not release_check.resources_match(tree / release_check.CORE, lib / "harness_core"):
                raise Stopped("The core package lacks the budgets of the skills.")
            release_check.observe(tree, lib, work)
            package = pack(tree, work, commit, wheels)
            tried(work, commit, package)
        except (Stopped, Nobody, HarnessError, subprocess.SubprocessError) as exc:
            why = _last(exc.stderr or b"") if isinstance(exc, subprocess.CalledProcessError) else str(exc)
            print(f"{_WHY}{'a step came to no end' if late(exc) else why}")
            return AGAIN if isinstance(exc, Nobody) or late(exc) else 1
    (to / _PACKAGE).write_bytes(package)
    return 0


def _made(check: version_check.Check) -> bytes:
    to = check.at / "made"
    shutil.rmtree(to, ignore_errors=True)
    size = ["--cores", "2", "--memory", "3", "--bring", str(to)]
    its = check.run("package", size, ["uv", "run", "--no-sync", "harness", "release", "make", check.commit])
    said = (check.at / "package.log").read_text(errors="replace").splitlines()
    why = next((x.removeprefix(_WHY) for x in reversed(said) if x.startswith(_WHY)), its.get("reason") or "no report")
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


def _store(config: paths.HarnessPaths) -> Path:
    return files.ensure_private_dir(config.ensure_state_dir(config.state) / "releases", base=config.state)


def _commit(root: Path, name: str) -> str:
    return calm_git.look(root, "rev-parse", "--verify", f"{name}^{{commit}}").decode().strip()


def _kept(file: Path) -> Row:
    return cast(Row, files.read_state(file, default={}))


def _released(root: Path, commit: str, live: str, accept: str) -> None:
    looks = [sys.executable, "-m", "harness_cli", "release", "check", "--source", "--base", live, "--candidate", commit, "--json"]
    done = subprocess.run([*looks, *(["--accept", accept] if accept else [])], cwd=root, env=_env(), capture_output=True, text=True, timeout=2 * STEP_S)
    said = cast(Row, json.loads(done.stdout or "{}"))
    if said.get("verdict") == "pass":
        return
    if holds := " ".join(said.get("holds", ())):
        takes = (
            f" For the lead, if it is right as it is: `harness release accept {commit[:12]} {its}`."
            if (its := said.get("digest")) and not said.get("accepted")
            else ""
        )
        raise Stopped(f"The release check holds it.{takes} It says: {holds}")
    if (error := said.get("error", "it gives no answer")) in ("late", "unavailable") or not said:
        raise Nobody(f"the release check came to no end ({error})")
    raise Stopped(f"The release check says no: {error}. {said.get('diagnostic', '')}".strip())


def _checked(root: Path, commit: str, live: str, at: Path, accept: str) -> bytes:
    check = version_check.Check(root, commit, at)
    with ThreadPoolExecutor(2) as beside:
        source, made = beside.submit(_released, root, commit, live, accept), beside.submit(_made, check)
        said = check.verdict()
        if said.word == version_check.NONE:
            print(f"No result ({said.why[0]}), so once more.", flush=True)
            said = check.verdict()
    print(f"{said.word} {commit[:12]}" + "".join(f"\n  {one}" for one in said.why), flush=True)
    if said.word == version_check.RED:
        raise Stopped(f"{said.word}: {said.why[0]}")
    source.result()
    package = made.result()
    if said.word != version_check.GREEN:
        raise Nobody(f"{said.word}: {said.why[0]}")
    return package


def _published(root: Path, live: str, commit: str, pull: pulls_ask.VersionPull) -> None:
    automatic = releases.automatic_base(root)

    def approved() -> bool:
        if automatic:
            releases.check_objections(paths.resolve(), root, automatic, commit)
        return True

    trouble, blocked = pulls_ask.publish(root, live, commit, "main", pull.branch, approved=approved if automatic else None, version=pull)
    if blocked:
        raise Stopped(trouble)
    approved()
    env = _calm()
    _does([*_PUSH, "origin", f"{commit}:refs/heads/main"], root, env)
    _does(["git", "fetch", "-q", "--no-tags", "--recurse-submodules=no", "origin", "+refs/heads/main:refs/remotes/origin/main"], root, env)


def _calm() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")} | {"GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}


def _swept(root: Path, commit: str, pull: pulls_ask.VersionPull, state: str) -> None:
    if not pull.created:
        return
    for _ in range(9):
        if state != "OPEN":
            break
        waits.apart(3)
        state = pull.state(root, commit)
    if state == "MERGED":
        ref = f"refs/heads/{pull.branch}"
        with suppress(Stopped, Nobody, HarnessError, OSError, subprocess.SubprocessError):
            if _commit(root, "refs/remotes/origin/main") == commit and pull.same_origin(root):
                _does([*_PUSH, f"--force-with-lease={ref}:{commit}", "origin", f":{ref}"], root, _calm(), 120)


def _returning(config: paths.HarnessPaths, root: Path, commit: str, place: str, expected: str, after: str, package: bytes, there: list[str], last: Path) -> int:
    runs = releases.runs(config, root)
    how = releases.plan(root)
    proof = releases.catch_up(root, how, runs, place, expected, after)
    if not proof or not re.fullmatch("[0-9a-f]{32}", after):
        raise Stopped("The missed releases could not be verified.")
    latest = runs[-1]
    receipt = _kept(last)
    reply = receipt["said"][place]
    if (
        receipt.get("batch") != proof.batch
        or receipt.get("previous") != latest.previous
        or receipt.get("commit") != commit
        or receipt.get("was") != latest.old
        or receipt.get("trouble")
        or receipt.get("package") != hashlib.sha256(package).hexdigest()
        or reply.get("unsent") is not True
        or reply.get("word") != "away"
        or reply.get("target") != proof.target
        or place in receipt.get("attempts", {})
    ):
        raise Stopped("The delivery receipt changed.")
    with files.exclusive_lock(last.with_suffix(".lock")):
        if _kept(last) != receipt:
            raise Stopped("A different attempt has started.")
        receipt.setdefault("attempts", {})[place] = after
        files.atomic_write(last, json.dumps(receipt).encode())

    def matches(prepared: bool) -> bool:
        return (
            (not prepared or releases.still_healthy(config, root, how, latest, place))
            and may_retry(config, root, expected, commit, place, proof=proof, after=after)
            and [_target(x) for x in everywhere(config) if x.name == place] == [proof.target]
            and _kept(last) == receipt
            and releases.runs(config, root)[-1:] == [latest]
            and releases.plan(root) == how
            and _commit(root, how.line or "refs/remotes/origin/main") == commit
            and _commit(root, "refs/remotes/origin/main") == commit
        )

    targets = [x for x in everywhere(config) if x.name == place]
    if len(targets) != 1 or _target(targets[0]) != proof.target or not matches(False):
        raise Stopped("The destination or permission to retry changed.")
    words = ["take-after", expected, proof.stamp, proof.batch, ",".join(proof.skipped), str(len(package)), commit, "", *there]
    answer = ask(targets[0], words, TAKE_S, package, confirm=matches)
    with files.exclusive_lock(last.with_suffix(".lock")):
        if _kept(last) != receipt or _commit(root, "refs/remotes/origin/main") != commit:
            raise Stopped("Another release has replaced this one.")
        receipt["said"][place] = answer._replace(target=proof.target)._asdict()
        files.atomic_write(last, json.dumps(receipt).encode())
    print(f"{place}: {answer.word}" + "".join(f"\n  {x}" for x in (*answer.bad, *answer.steps)))
    return 0 if answer.has == commit else 1


def _deliver(
    config: paths.HarnessPaths,
    root: Path,
    places: list[Place],
    before: dict[str, live_route.Receipt],
    members: set[str],
    batch: str,
    commit: str,
    package: bytes,
    checkouts: list[str],
    prior: Row,
    last: Path,
) -> dict[str, Said]:
    digest = hashlib.sha256(package).hexdigest()
    expected = destinations(config, places)
    previous_stamps = {r.stamp for r in before.values()}

    def transfer(place: Place) -> Said:
        was = before[place.name]
        token = hashlib.sha256(was.stamp.encode()).hexdigest()
        operation = hashlib.sha256(json.dumps([os.environ["HARNESS_LIVE_JOB"], batch, commit, digest, _target(place), was]).encode()).hexdigest()
        words = ["receive", was.commit, token, was.site, operation, str(len(package)), digest, commit]
        if place.name in members:
            words.extend(checkouts)

        def confirm(prepared: bool) -> bool:
            current = destinations(config)
            if current[:2] != expected[:2] or _kept(last) != prior or _commit(root, "refs/remotes/origin/main") != commit:
                return False
            if prepared:
                live_route.publishing(root, commit, "switch", current)
            return True

        reply: Said | None = None
        try:
            reply = ask(place, words, TAKE_S, package, confirm=confirm)
        except Stopped, HarnessError:
            return Said("unconfirmed", bad=("Switch authorization changed.",), target=_target(place))
        except OSError, subprocess.SubprocessError:
            pass
        with suppress(HarnessError, OSError, subprocess.SubprocessError):
            proof = _receipt(place)
            if (
                proof.operation == operation
                and proof.site == was.site
                and proof.commit == commit
                and proof.stamp not in previous_stamps
                and (
                    not reply
                    or reply.word in ("away", "late")
                    and not reply.has
                    and not reply.stamp
                    or reply.word == "took it"
                    and not reply.bad
                    and (reply.has, reply.stamp, reply.site, reply.operation) == (commit, proof.stamp, was.site, operation)
                )
            ):
                return Said("took it", commit, stamp=proof.stamp, target=_target(place), site=was.site, operation=operation)
        return Said("unconfirmed", bad=("No matching installation acknowledgement.",), target=_target(place))

    remote = [p for p in places if p.reach]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = {p.name: result for p, result in zip(remote, pool.map(transfer, remote), strict=True)}
    if any(r.bad for r in results.values()):
        raise Stopped("A delivery remains unconfirmed.")
    for place in places:
        if not place.reach:
            results[place.name] = transfer(place)
    return results


def _started(last: Path, place: str) -> Row:
    with files.exclusive_lock(last.with_suffix(".lock")):
        current = _kept(last)
        if current.get("batch"):
            if place:
                current.setdefault("attempts", {})[place] = "started"
            else:
                current["batch"] = ""
            files.atomic_write(last, json.dumps(current).encode())
        return current


def put(config: paths.HarnessPaths, root: Path, commit: str, place: str = "", *, sends: bool = True, if_still: str | None = None, after: str = "") -> int:
    if not sends or (if_still is None and os.environ.get("HARNESS_LIVE_JOB")):
        return _put(config, root, commit, place, sends, if_still, after)
    folder = releases.store(config, root).parent
    pending = folder / "direct.json"
    with files.exclusive_lock(folder / "decision.lock"):
        if releases.changing_guard(folder) or (if_still is None and releases.coordinated(root)) or pending.exists():
            print("A project release is required or another publication is unresolved.")
            return 1
        files.atomic_write(pending, json.dumps({"commit": commit}).encode(), replace=False)
    try:
        return _put(config, root, commit, place, sends, if_still, after)
    finally:
        pending.unlink(missing_ok=True)


def _put(config: paths.HarnessPaths, root: Path, commit: str, place: str, sends: bool, if_still: str | None, after: str) -> int:
    stays.load("harness_core", "harness_cli")
    store = _store(config)
    at = files.ensure_private_dir(store / commit[:12], base=config.state)
    last, kept = store / "last.json", at / _PACKAGE
    pull = pulls_ask.VersionPull(at / f"{commit}.pr", f"{BRANCHES}{commit[:12]}")
    accept = _kept(store / "accepted.json").get(commit, "")
    routed = sends and if_still is None and (bool(os.environ.get("HARNESS_LIVE_JOB")) or releases.coordinated(root))
    batch = os.environ.get("HARNESS_LIVE_BATCH", "") if not place else ""
    automatic = releases.automatic_base(root) if sends and not routed and not place and if_still is None else ""
    try:
        if routed and (place or not os.environ.get("HARNESS_LIVE_JOB") or not re.fullmatch("[a-f0-9]{32}", batch)):
            raise Stopped("Use the coordinated project release.")
        live = _commit(root, "refs/remotes/origin/main")
        if after and not if_still:
            raise Stopped("The expected installation is missing.")
        if if_still is not None and (not place or not sends or live != commit):
            raise Stopped("A retry needs one destination and the current published version.")
        both = calm_git.look(root, "merge-base", live, commit, missing=True).decode().strip()
        if not place and both != live:
            raise Stopped("The published main has something that this one lacks.")
        if place and (both != commit or not kept.is_file()):
            raise Stopped(f"{place} alone gets only what is live already, and its package is here no more.")
        prepared = None if kept.is_file() else _checked(root, commit, live if live != commit else _commit(root, f"{commit}^"), at, accept)
        if automatic:
            releases.check_objections(config, root, automatic, commit)
        if prepared is not None:
            files.atomic_write(kept, prepared)
            del prepared
        if routed:
            base = os.environ.get("LIVE", "")
            if not base or live not in (base, commit):
                raise Stopped("The published base changed.")
            _released(root, commit, base, _kept(store / "accepted.json").get(commit, ""))
            if live != commit:
                view = ["gh", "repo", "view", "--json", "nameWithOwner,viewerPermission", "--jq", "[.nameWithOwner,.viewerPermission]|@tsv"]
                name, _, access = _does(view, root, _calm(), ASK_S).strip().partition("\t")
                if access not in ("ADMIN", "MAINTAIN", "WRITE") or not pulls_ask.VersionPull(pull.attempt, pull.branch, name.lower()).same_origin(root):
                    raise Stopped("Publication access is unconfirmed.")
            live_route.publishing(root, commit, "publish", destinations(config))
        if sends and live != commit and not place:
            _published(root, live, commit, pull)
    except releases.Held as exc:
        print(exc.said)
        return AGAIN
    except (Stopped, Nobody, HarnessError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, Nobody) or late(exc):
            print(f"{'Not sent yet, because nobody' if sends else 'Nobody'} could look at it: {exc if isinstance(exc, Nobody) else 'a step came to no end'}")
            return AGAIN
        print(f"{'Not sent. ' * sends}{exc}")
        return 1
    if not sends:
        print(f"{commit[:9]} is checked, and its package lies here.")
        return 0
    began, was = time.monotonic(), version_there.has(version_there.data() / "runtime")
    was = os.environ.get("LIVE") or (_kept(last).get("was", "") if was == commit else was)
    there = [str(root)] + ([str(root.relative_to(Path.home()))] if root.is_relative_to(Path.home()) else [])
    package = kept.read_bytes()
    action = ["take"]
    if if_still is not None:
        if after:
            try:
                return _returning(config, root, commit, place, if_still, after, package, there, last)
            except (Stopped, HarnessError, OSError, TypeError, KeyError, ValueError, AttributeError) as exc:
                print(f"Retry stopped. {exc}")
                return 1
        if not may_retry(config, root, if_still, commit, place) or _commit(root, "refs/remotes/origin/main") != commit:
            print("The release or the permission to retry it has changed.")
            return 1
        action = ["take-if", if_still]
    prior = _kept(last) if batch else _started(last, place)
    if routed:
        try:
            if _commit(root, "refs/remotes/origin/main") != commit:
                raise Stopped("The published revision changed.")
            verified = everywhere(config)
            before_switch, members = live_route.publishing(root, commit, "distribute", destinations(config, verified))
            said = _deliver(config, root, verified, before_switch, members, batch, commit, package, there, prior, last)
            if len({r.stamp for r in said.values() if r.stamp}) != len(verified):
                raise Stopped("No complete acknowledgement.")
        except HarnessError, Stopped:
            print("Release authority or destinations changed. Distribution stopped.")
            return 1
    else:
        if automatic:
            try:
                releases.check_objections(config, root, automatic, commit)
            except releases.Held as exc:
                print(exc.said)
                return AGAIN
        said = all_(config, [*action, commit, "", *there], TAKE_S, package, only=place)
    now = {k: {key: value for key, value in v._asdict().items() if routed or key not in ("site", "operation")} for k, v in said.items()}
    before = _kept(last)
    if if_still is not None and (before.get("commit"), before.get("was")) != (commit, if_still):
        print("Another release has replaced this one.")
        return 1
    same = before.get("commit") == commit
    state = ""
    trouble = before.get("trouble", "") if same else ""
    if not place:
        recheck = (not same or trouble) and pull.attempt.exists()
        if live != commit or recheck:
            state = pull.state(root, commit)
            if state == "MISSING":
                trouble = trouble or f"No matching pull request was visible for {pull.branch}."
            elif not state:
                trouble = trouble or f"GitHub hasn't confirmed the pull request for {pull.branch}."
            else:
                trouble = ""
    with files.exclusive_lock(last.with_suffix(".lock")):
        current = _kept(last)
        if routed and current != prior:
            print("The previous release receipt changed.")
            return 1
        if place and same:
            if current != before:
                print("Another release has replaced this one.")
                return 1
            its = before | {"said": before["said"] | now}
        else:
            its = {"commit": commit, "was": was, "said": now, "trouble": trouble}
            if batch:
                its.update(batch=batch, package=hashlib.sha256(package).hexdigest())
                if current == prior and prior.get("commit") == was and not prior.get("trouble"):
                    its["previous"] = prior.get("batch", "")
                    its["excluded"] = list(prior.get("attempts", {}))
        files.atomic_write(last, json.dumps(its).encode())
    for name, one in said.items():
        print(f"{name}: {one.word}" + "".join(f"\n  {x}" for x in (*one.bad, *one.steps)))
    has = [name for name, one in said.items() if one.has == commit]
    refused = [name for name, one in said.items() if one.word in ("went back", "not taken")]
    print(f"{len(has)} of {len(said)} machines have it after {time.monotonic() - began:.0f} s")
    if place:
        return 0 if has else 1
    if trouble:
        print(trouble)
    for old in sorted((x for x in store.iterdir() if x.is_dir()), key=lambda x: x.stat().st_mtime)[:-KEPT]:
        shutil.rmtree(old, ignore_errors=True)
    if len(refused) > len(has):
        if has:
            back(config, "", was)
        print(f"Most machines can't take it: {said[refused[0]].bad[0]}")
        has = []
    _swept(root, commit, pull, state)
    return 0 if has else 1


def seen(config: paths.HarnessPaths) -> int:
    for name, one in all_(config, ["has"], ASK_S).items():
        print(f"{name} {one.has}" if one.has else f"{name} away {(one.bad or ('it has no harness',))[0]}")
    return 0


def look(config: paths.HarnessPaths) -> int:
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
        if (was := before.get(name)) and was["word"] in ("went back", "not taken"):
            print(f"{name}: STEP It keeps the version of before, because {was['bad'][0]}")
    return 1 if any(one.bad and one.has and one.word != "away" for one in found.values()) else 0


def back(config: paths.HarnessPaths, place: str, commit: str = "") -> int:
    commit = commit or _kept(_store(config) / "last.json").get("was", "")
    if not commit:
        raise Stopped("Say to which version: harness release back --to COMMIT")
    _started(_store(config) / "last.json", place)
    words = ["back", commit]
    if batch := os.environ.get("HARNESS_BACK_BATCH"):
        words.append(batch)
    said = all_(config, words, TAKE_S, only=place)
    for name, one in said.items():
        print(f"{name}: {one.word}" + "".join(f"\n  {x}" for x in one.bad))
    return 0 if any(one.word.startswith("back on") for one in said.values()) else 1


def run(argv: Sequence[str]) -> int:
    if "check" in argv[:1] or argv[:1] and argv[0].startswith("--"):
        return release_check.run(argv)
    parser = argparse.ArgumentParser(
        prog="harness release",
        description="How our own versions go live: `harness release put COMMIT` has one checked and packed wherever there is room, publishes it and brings it\nonto every machine of host.toml at the same time. `seen`, `look` and `back` are what `[live]` asks for beside it.\n\nWhat is tried is what is installed: one package of wheels, checksums and skills. Each machine builds its program from it, compares it\nwith the one it has and goes back by itself (`version_there`). One that is off holds nothing up and gets the next version.",
    )
    those = parser.add_subparsers(dest="action", required=True)
    puts = those.add_parser("put")
    puts.add_argument("commit")
    puts.add_argument("place", nargs="?", default="")
    puts.add_argument("--if-still", help=argparse.SUPPRESS)
    puts.add_argument("--after", help=argparse.SUPPRESS)
    those.add_parser("seen", help="Each machine with the version it has.")
    those.add_parser("look", help="What is worse there than before.")
    goes = those.add_parser("back", help="The version of before, everywhere or in one place.")
    goes.add_argument("place", nargs="?", default="")
    goes.add_argument("--to", default="", metavar="COMMIT")
    ready = those.add_parser("ready", help="Check a version and make its package, and send nothing.")
    ready.add_argument("commit")
    makes = those.add_parser("make", help="In a copy of a version: its package, tried once, into $HARNESS_OUT.")
    makes.add_argument("commit")
    accept = those.add_parser("accept", help="The lead takes what the release check holds, as it is.")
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
    return put(
        config,
        root,
        commit,
        getattr(args, "place", ""),
        sends=args.action == "put",
        if_still=getattr(args, "if_still", None),
        after=getattr(args, "after", None) or "",
    )
