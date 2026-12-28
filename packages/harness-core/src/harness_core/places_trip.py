"""Send the files named in a task and prepare its starting commit.

New threads use a temporary ref for a day. T3 chooses the base for helpers, so check it before sending files.
Auto leaves every different file intact, even a previous copy. Other calls can refresh an untouched copy."""

import io
import os
import re
import subprocess
import tarfile
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, cast

from harness_core import (
    files,
    machines,
    migration_view,
    neighbours,
    own_changes,
    parity,
    paths,
    places_files,
    shared,
    shared_git,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git, within
from harness_core.places_files import (
    AREAS,
    LARGEST,
    File,
    Parcel,
    Skipped,
    Stays,
    has_secret,
    mark,
)
from harness_core.processes import finish_group
from harness_core.shared import No
from harness_core.trip import Machine

type Row = dict[str, Any]

VERSION: Final = 1
HELPER: Final = 2
"""Older receivers must refuse a helper. They would take its files without checking where T3 starts it."""
ROOT: Final = 3
"""An explicit auto in the project's main folder. Check the project and take only its named files."""
COMMAND: Final = "places-there"
START: Final = "refs/harness/start/"
DAY_S: Final = 86_400
ANSWER_S: Final = 4.0
TRIP_S: Final = 11.0
KEPT_S: Final = 30 * DAY_S
_CAME: Final = "came.json"
_KEY: Final = re.compile(r"\d{1,12}-[0-9a-f]{8}")


class Busy(No):
    """The receiver has newer reservations than this caller can see."""

    def __init__(self, load: float) -> None:
        super().__init__("its processors are busy")
        self.load = load


class Different(No):
    """T3 would start the helper on a different commit."""


def key(now: float) -> str:
    """A new name for a beginning. It says how old it is."""
    return f"{int(now)}-{token_hex(4)}"


# --- from here --------------------------------------------------------------------------------------------------------


def go(
    config: paths.HarnessPaths,
    name: str,
    way: Machine,
    asked: Row,
    stores: Mapping[str, Path],
    parcel: Parcel,
    limit: float,
) -> Row:
    """Bring everything there. `asked` has the project there, the branch that is to be made, and by repository the commit to
    begin from. Returns the home folder there and the name to begin from. Raises `No` with the reason if anything is missing."""
    end = time.monotonic() + limit
    goods = [*parcel.files, *parcel.own]
    manifest = [
        [one.name, one.mark, n >= len(parcel.files)] for n, one in enumerate(goods)
    ]
    said: Row = {"v": VERSION, **asked, "files": manifest, "folders": parcel.folders}
    if parcel.skipped is not None:
        # An old receiver must see an empty parcel. It might replace a previous copy.
        said.update(
            optional=[manifest, parcel.folders],
            files=[],
            folders=[],
            settings=parcel.settings,
        )
    with (
        _line(way, "admit" if "reservation" in asked else "take", end) as line,
        ThreadPoolExecutor() as some,
    ):
        # Whoever doesn't even answer is given up much sooner than one that is at work.
        silent = threading.Timer(ANSWER_S, finish_group, (line,))
        silent.start()
        try:
            _, sink = _ends(line)
            shared.say(sink, said)
            answer = _heard(name, line)
            silent.cancel()
            if answer.get("checking"):
                shared.say(sink, {"left": end - time.monotonic()})
                answer = _heard(name, line)
            if parcel.skipped is not None and not answer.get("optional"):
                for path in [*(one.name for one in goods), *parcel.folders]:
                    parcel.skipped[path] = "older receiver"
            if answer.get("ready") and asked.get("v") == ROOT:
                if parcel.skipped is not None:
                    parcel.skipped.update(answer.get("skipped", {}))
                return answer
            if asked.get("v") == HELPER and not answer.get("same"):
                raise No(f"{name}: it could not confirm the helper's starting commit")
            for id_, ref in answer.get("verify", {}).items():
                if not ref.startswith("refs/heads/") or id_ not in asked["start"]:
                    raise No("it asked for an unknown branch")
                tip = git(stores[id_], "show-ref", "--verify", "--hash", "--", ref)
                if tip.decode().strip() != asked["start"][id_]:
                    raise Different(
                        f"the helper would start from a different commit in {stores[id_].name}"
                    )
            # Before anything is there: with a password in one of them nothing goes.
            raw = _packed(
                [goods[int(n)] for n in answer["wants"]], parcel.skipped is not None
            )
            bring = partial(_bring, config, name, way, asked, stores, end)
            # Each of them is another repository, so they don't meet.
            for came in [some.submit(bring, str(id_)) for id_ in answer["lacks"]]:
                came.result()
            shared.say(sink, {"size": len(raw)})
            with suppress(BrokenPipeError):
                files.write_all(sink, raw)
            result = _heard(name, line)
            if parcel.skipped is not None and result.get("skipped"):
                parcel.skipped.update(result["skipped"])
            return answer | result
        except (OSError, KeyError, IndexError, TypeError) as exc:
            raise No(f"{name}: {shared.broke(line, exc)}") from None
        finally:
            silent.cancel()


def _bring(
    config: paths.HarnessPaths,
    name: str,
    way: Machine,
    asked: Row,
    stores: Mapping[str, Path],
    end: float,
    id_: str,
) -> None:
    """Hand over the commit of one repository, with all that lies before it and is not there."""
    commit: str = asked["start"][id_]
    with _line(way, "bring", end) as line:
        source, sink = _ends(line)
        try:
            shared.say(sink, {"v": VERSION, **asked, "id": id_})
            _heard(name, line)
            with shared_git.offer(config, stores[id_], [commit], source, sink) as git:
                assert line.stdin
                line.stdin.close()
                git.wait(timeout=max(0.0, end - time.monotonic()))
            _heard(name, line)
        except subprocess.TimeoutExpired:
            raise No(f"{name}: no time left to bring the commit") from None
        except OSError as exc:
            raise No(f"{name}: {shared.broke(line, exc)}") from None


@contextmanager
def _line(way: Machine, word: str, end: float) -> Generator[subprocess.Popen[bytes]]:
    """A line and all its concurrent Git transfers share the peer's absolute deadline."""
    if time.monotonic() >= end:
        raise No("no time left for the transfer")
    line = shared.begin(way, word, of=COMMAND)
    late = threading.Timer(end - time.monotonic(), finish_group, (line,))
    late.start()
    try:
        yield line
    finally:
        late.cancel()
        finish_group(line)
        for pipe in (line.stdin, line.stdout):
            if pipe:
                pipe.close()


def _ends(line: subprocess.Popen[bytes]) -> tuple[int, int]:
    assert line.stdin and line.stdout
    return line.stdout.fileno(), line.stdin.fileno()


def _heard(name: str, line: subprocess.Popen[bytes]) -> Row:
    assert line.stdout
    try:
        said = shared.hear(line.stdout.fileno())
    except No as exc:
        raise No(f"{name}: {shared.broke(line, exc)}") from None
    if no := shared.refused(name, said):
        if said.get("kind") == "busy" and isinstance(said.get("load"), int | float):
            raise Busy(float(said["load"]))
        if said.get("kind") == "different":
            raise Different(str(no))
        raise no
    return said


def _packed(some: list[File], checked: bool) -> bytes:
    """Auto scanned each file before offering it. Otherwise check just those the peer needs."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz", compresslevel=1) as tar:
        for n, one in enumerate(some):
            if not checked and has_secret(one.data):
                raise Stays(f"a password or a key stands in {one.name[-80:]}")
            about = tarfile.TarInfo(str(n))
            about.size, about.mode, about.mtime = (
                len(one.data),
                one.info.st_mode,
                one.info.st_mtime,
            )
            tar.addfile(about, io.BytesIO(one.data))
    return raw.getvalue()


# --- over there -------------------------------------------------------------------------------------------------------


def serve(argv: Sequence[str]) -> int:
    """`harness places-there take`, which another machine starts here."""
    config = paths.resolve()
    try:
        does = {"take": _take, "admit": _admit, "bring": _brought}.get(" ".join(argv))
        if not does:
            raise No("its harness asks for something that is not known there")
        shared.say(1, does(config, shared.hear(0)))
    except Busy as busy:
        shared.say(1, shared.refusal(busy) | {"load": busy.load})
        return 1
    except No as no:
        shared.say(1, shared.refusal(no))
        return 1
    except (Stays, HarnessError, OSError, ValueError, KeyError, TypeError) as exc:
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        shared.say(1, shared.refusal(No(f"it could not be done there ({why})")))
        return 1
    return 0


def repositories(
    config: paths.HarnessPaths, folder: Path, stores: dict[str, Path] | None = None
) -> dict[str, Path]:
    """The repositories of a project by what they are called on every machine."""
    with neighbours.opened(config.state) as db:
        known: dict[str, str] = (
            migration_view.kept(db, "offer").get("offer", {}).get("ids", {})
            if db
            else {}
        )
    found: dict[str, Path] = {}
    for repo, store in own_changes.around(folder):
        # One that can't be read is missing, and whoever needs it hears that.
        with suppress(HarnessError, OSError):
            if id_ := known.get(str(store)) or own_changes.identity(repo):
                found.setdefault(id_, repo)
                if stores is not None:
                    stores.setdefault(id_, store)
    return found


def resolve_ref(repo: Path, ref: str) -> str:
    args = ("rev-parse", "--verify", "--quiet", "--end-of-options")
    return git(repo, *args, f"{ref}^{{commit}}", missing=True).decode().strip()


def for_helper(
    folder: Path, repos: Mapping[str, Path], checkout: Path, branch: str
) -> Row:
    """A local helper starts on its parent's commit. In a plain project folder T3 takes the parent's branch
    in each selected repository, falling back to its default branch. Stay here if the selection is unclear."""
    layout, start = dict[str, str](), dict[str, str]()
    root = folder.resolve()
    for id_, repo in repos.items():
        relative = repo.relative_to(root)
        at = checkout / relative
        if not (at / ".git").exists() or not parity.store(at).samefile(
            parity.store(repo)
        ):
            raise Stays("the parent has a different selection of repositories")
        head = resolve_ref(at, "HEAD")
        if relative.parts:
            local = _sibling(repo, branch)
            if checkout != folder and head != local:
                raise Stays("the parent's branch and checkout disagree")
            head = local
        layout[id_] = str(relative)
        start[id_] = head
    return {"v": HELPER, "layout": layout, "start": start, "branch": ""}


def _sibling(repo: Path, branch: str) -> str:
    """T3's local choice in a project containing several repositories."""
    wanted = branch.removeprefix("refs/heads/").removeprefix("origin/")
    default = _default(repo, "origin")
    for name in (wanted, default):
        if name and name != "HEAD":
            for prefix in ("refs/heads/", "refs/remotes/origin/"):
                if oid := resolve_ref(repo, prefix + name):
                    return oid
    return resolve_ref(repo, "HEAD")


def _default(repo: Path, remote: str) -> str:
    prefix = f"refs/remotes/{remote}/"
    ref = git(
        repo,
        "rev-parse",
        "--verify",
        "--quiet",
        "--symbolic-full-name",
        prefix + "HEAD",
        missing=True,
    )
    name = os.fsdecode(ref).strip().removeprefix(prefix)
    return "" if name == "HEAD" else name


def _remote_start(repo: Path, sibling: bool, caller: tuple[str, ...] = ()) -> str:
    """The live tip T3 would fetch, or the exact branch for the caller to verify if it is the remote."""
    remotes = own_changes.ask(repo, "remote").splitlines()
    primary = "origin" if sibling or "origin" in remotes else next(iter(remotes), "")
    branch = _default(repo, primary) if primary else ""
    if not remotes:
        if sibling and branch:
            return _sibling(repo, branch)
        return resolve_ref(repo, "HEAD")
    remote = primary
    if not branch or sibling:
        # Without a remote default T3 tries the checked-out branch. Local branches may track a different name.
        branch = (
            branch or own_changes.ask(repo, "symbolic-ref", "--short", "HEAD").strip()
        )
        ref = f"refs/heads/{branch}"
        refs = own_changes.ask(
            repo,
            "for-each-ref",
            "--format=%(refname)%09%(upstream:remotename)%09%(upstream:remoteref)",
            ref,
        )
        remote = "origin"
        for row in refs.splitlines():
            name, upstream, target = row.split("\t")
            if name == ref and upstream in remotes and target.startswith("refs/heads/"):
                remote, branch = upstream, target.removeprefix("refs/heads/")
    if remote not in remotes:
        return _sibling(repo, branch)
    ref = f"refs/heads/{branch}"
    if (
        caller
        and own_changes.ask(repo, "remote", "get-url", remote).removesuffix("\n")
        in caller
    ):
        return ref
    tip = own_changes.ask(repo, "ls-remote", "--refs", "--", remote, ref)
    return next(
        (
            oid
            for oid, name in (line.split("\t") for line in tip.splitlines())
            if name == ref
        ),
        "",
    )


def _check(
    config: paths.HarnessPaths, asked: Row, repos: Mapping[str, Path]
) -> dict[str, str]:
    """When the peer would fetch from the caller's very repository, have the caller verify the branch on the open line."""
    ssh = ""
    if caller := asked.get("caller"):
        with neighbours.opened(config.state) as db:
            if db:
                query = "SELECT name FROM lines WHERE id = ? AND problem = ''"
                if row := db.execute(query, (caller,)).fetchone():
                    ssh = machines.load(config).get(row[0], {}).get("ssh", "")
    verify: dict[str, str] = {}
    for id_, repo in repos.items():
        relative = Path(asked["layout"][id_])
        urls: tuple[str, ...] = ()
        if ssh:
            path = Path(asked["root"]) / relative
            urls = (f"ssh://{ssh}{path}", f"{ssh}:{path}")
        tip = _remote_start(repo, bool(relative.parts), urls)
        if tip.startswith("refs/heads/"):
            verify[id_] = tip
        elif not tip:
            raise No("the default branch is missing")
        elif tip != asked["start"][id_]:
            raise Different(
                f"the helper would start from a different commit in {repo.name}"
            )
    return verify


def _asked(
    config: paths.HarnessPaths, asked: Row
) -> tuple[dict[str, Path], dict[str, str], str]:
    """The repositories of the project here, the commit to begin from in each, and what it is to be called."""
    if asked.get("v") not in (VERSION, HELPER, ROOT):
        raise No("its harness has another version")
    folder = dict(threads.for_work()[0]).get(str(asked["project"]))
    if not folder or not os.path.isdir(folder):
        raise No("the project is not there any more")
    repos = repositories(config, Path(folder))
    start = {str(id_): str(oid) for id_, oid in cast(Row, asked["start"]).items()}
    name = str(asked["key"])
    if any(not OID.fullmatch(oid) for oid in start.values()) or not _KEY.fullmatch(
        name
    ):
        raise No("it names no commit")
    if start.keys() - repos.keys():
        raise No("a repository of the project is not there")
    if not places_files.rules(config).take:
        raise No("it takes no agents of others")
    if asked["v"] == ROOT:
        if (
            start
            or asked["branch"]
            or not asked["repos"]
            or set(asked["repos"]) - repos.keys()
        ):
            raise No("the main folder has a different set of repositories")
    elif asked["v"] == HELPER:
        root = Path(folder).resolve()
        layout = {id_: str(repo.relative_to(root)) for id_, repo in repos.items()}
        if not start or start.keys() != repos.keys() or layout != asked["layout"]:
            raise No("the project has a different set of repositories")
    return repos, start, START + name


def _brought(config: paths.HarnessPaths, asked: Row) -> Row:
    if asked.get("v") != VERSION:
        raise No("only a new thread takes a commit")
    repos, start, name = _asked(config, asked)
    id_ = str(asked["id"])
    shared.say(1, {"ready": True})
    shared_git.fetch(repos[id_], 0, 1, {name: start[id_]}, LIMIT_S)
    return {"came": id_}


def _admit(config: paths.HarnessPaths, asked: Row) -> Row:
    """A distinct operation keeps an older peer from accepting work it has not counted."""
    from harness_core import places

    key = str(asked["reservation"])
    try:
        places.admit(
            config,
            asked["target"],
            time.time(),
            reservation=key,
            expected=asked["destination"],
            # Shared helpers and ordinary launches both use the project's root.
            helper=asked.get("v") == HELPER
            or (asked.get("v") == ROOT and asked.get("helper") is True),
            allow_busy=asked.get("allow_busy") is True,
            allow_full=asked.get("allow_full") is True,
        )
    except Busy:
        raise
    except (Stays, *neighbours.broken()) as exc:
        raise No(
            str(exc) if isinstance(exc, Stays) else "could not reserve processor room"
        ) from None
    try:
        return _take(config, asked)
    except BaseException:
        places.release(config, key)
        raise


def _take(config: paths.HarnessPaths, asked: Row) -> Row:
    helper = asked.get("v") == HELPER
    left = ANSWER_S
    if helper and asked.get("caller"):
        shared.say(1, {"checking": True})
        left = min(TRIP_S, float(shared.hear(0)["left"]))
    with within(left):
        repos, start, name = _asked(config, asked)
        verify = _check(config, asked, repos) if helper else {}
    if helper:
        # T3 makes this checkout from its own default. A temporary ref here would have no effect.
        start = {}
    branch = str(asked["branch"])
    if branch and any(_has(repos[id_], branch) for id_ in start):
        raise No(f"there is a branch {shared.plain(branch)} already")
    home = Path.home()
    optional = "optional" in asked
    manifest, folders = asked.get("optional", (asked["files"], asked["folders"]))
    skipped: Skipped = {} if optional else None
    if skipped is not None:
        for item in asked.get("settings", ()):
            if places_files.setting(item) and not _way(item, home).is_file():
                skipped[item] = "settings file missing there"
    if asked["v"] == ROOT and not manifest and not folders:
        # Most readers need just the project. No archive and no update to the list of copied files.
        return {
            "ready": True,
            "home": str(home),
            "optional": optional,
            "skipped": skipped,
        }
    came = {} if optional else shared_state(config)
    wants: list[int] = []
    ways: dict[int, tuple[str, Path]] = {}
    for n, (path, sign, own) in enumerate(manifest):
        try:
            way = _way(path, home)
            if skipped is not None and way.is_file() and way.stat().st_size > LARGEST:
                skipped[path] = "different contents there"
                continue
            if _wants(way, sign, own and not optional, came):
                ways[len(wants)] = path, way
                wants.append(n)
        except (No, OSError) as exc:
            if skipped is None:
                raise
            skipped[path] = (
                "different contents there"
                if isinstance(exc, No)
                else "cannot read there"
            )
    lacks = [
        id_ for id_, oid in start.items() if not own_changes.here(repos[id_], [oid])
    ]
    shared.say(
        1,
        {
            "lacks": lacks,
            "wants": wants,
            "optional": optional,
            "home": str(home),
            "same": helper,
            "verify": verify,
        },
    )
    size = shared.hear(0).get("size")
    for id_, oid in start.items():
        _begin(repos[id_], name, oid)
    for one in folders:
        try:
            _way(one, home).mkdir(0o700, parents=True, exist_ok=True)
        except No, OSError:
            if skipped is None:
                raise
            skipped[one] = "cannot create folder there"
    _unpack(size, ways, came, skipped)
    if skipped is None:
        keep_state(config, came)
    return {"base": name, "skipped": skipped}


LIMIT_S: Final = 60.0


def _has(repo: Path, branch: str) -> bool:
    """Whether a branch of this name can't be made there: it is there, or one that begins with it, or the other way round."""
    said = own_changes.ask(
        repo, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/"
    )
    return any(
        one == branch or one.startswith(f"{branch}/") or branch.startswith(f"{one}/")
        for one in said.splitlines()
    )


def _begin(repo: Path, name: str, oid: str) -> None:
    """Give the commit its name, and let go of those of yesterday."""
    said = own_changes.ask(
        repo, "for-each-ref", "--format=%(refname) %(objectname)", START
    )
    old = [
        f"delete {ref} {was}"
        for ref, was in (row.split() for row in said.splitlines())
        if time.time() - float(ref.removeprefix(START).partition("-")[0] or 0) > DAY_S
    ]
    shared_git.update(repo, [f"update {name} {oid}", *old])


def _way(name: str, home: Path) -> Path:
    """Where a file lies here. Only where work lies, never in the settings of this machine."""
    at = os.path.normpath(home / name[2:] if name.startswith("~/") else name)
    if not at.startswith((f"{home}/", *AREAS)):
        raise No("it names a file outside of the folders for work")
    return Path(at)


def shared_state(config: paths.HarnessPaths) -> Row:
    """What came from other machines: by path what was in the file then, and when."""
    said: object = files.read_state(config.state / "places" / _CAME, default={})
    return cast(Row, said) if isinstance(said, dict) else {}


def keep_state(config: paths.HarnessPaths, came: Row) -> None:
    files.ensure_private_dir(config.state / "places", base=config.state)
    young = {at: row for at, row in came.items() if time.time() - row[1] < KEPT_S}
    files.update_state(
        config.state / "places" / _CAME,
        lambda was: {**(was if isinstance(was, dict) else {}), **young},
    )


def _wants(way: Path, sign: str, own: bool, came: Row) -> bool:
    if not os.path.lexists(way):
        return True
    if way.is_symlink() or not way.is_file():
        if own:
            return False
        raise No(f"{shared.plain(way)} is something else there")
    now = mark(way)
    if now == sign:
        return False
    if came.get(str(way), [""])[0] != now:
        if own:
            return False
        raise No(f"{shared.plain(way)} is there already, with something else in it")
    return True


def _unpack(
    size: object, ways: Mapping[int, tuple[str, Path]], came: Row, skipped: Skipped
) -> None:
    if type(size) is not int or not 0 <= size <= 2 * LARGEST:
        raise No("the files are too large")
    raw = bytearray()
    while len(raw) < size:
        if not (some := os.read(0, min(1 << 20, size - len(raw)))):
            raise No("the files did not come whole")
        raw += some
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        for one in tar:
            path, way = ways[int(one.name)]
            stream = tar.extractfile(one)
            assert stream
            data = stream.read(LARGEST + 1)
            try:
                way.parent.mkdir(0o700, parents=True, exist_ok=True)
                mode = 0o700 if one.mode & 0o100 else 0o600
                if not files.atomic_write(
                    way, data, mode=mode, replace=skipped is None
                ):
                    assert skipped is not None
                    skipped[path] = "a file appeared there"
                    continue
                os.utime(way, (one.mtime, one.mtime), follow_symlinks=False)
                if skipped is None:
                    came[str(way)] = [mark(way), time.time()]
            except HarnessError, OSError:
                if skipped is None:
                    raise
                skipped[path] = "cannot write there"
