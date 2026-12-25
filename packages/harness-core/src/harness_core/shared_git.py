"""How commits go from one machine to another one: the one way in which the harness hands them out, and the one in which it
takes them in. Both ends of the one place use it, for sending and for getting.

**What is handed out is decided before Git speaks.** Git serves a small repository of our own that has a name for each of
these commits and no other name. It only borrows the objects. So whoever is at the other end can ask for any number, and
Git refuses all that is not one of these. No setting of the real repository counts there. Git speaks its older protocol,
because the newer one gives out every number that it has.

**What is taken in changes nothing but the names that were asked for.** Somebody works in that repository, and what is set
up there for their work is not run: no hook, no clean-up, no pruning.
"""

import os
import shutil
import subprocess
import time
from collections.abc import Collection, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryFile
from typing import Final

from harness_core import files, paths
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git
from harness_core.processes import finish_group
from harness_core.shared import Later

FEW: Final = 2000
"""Up to so many objects are kept one by one, as if they had been committed here. Only of more Git makes a pack. Two fetches
that bring the same pack while Git tidies up can lose it, see docs/git-packs.md, and single ones can't be lost that way."""
LEFT_S: Final = 86_400
"""After so long a folder that was served belongs to a process that was ended."""
_CALM: Final = {
    "core.hooksPath": os.devnull,
    "core.fsmonitor": "false",
    "core.logAllRefUpdates": "false",
    # A commit that is lost here can still stand in the graph. Then Git refuses to bring it back.
    "core.commitGraph": "false",
    "maintenance.auto": "false",
    "gc.auto": "0",
    "fetch.writeCommitGraph": "false",
    # With it Git would take away the very names that it was to bring, because no server has them.
    "fetch.prune": "false",
    "fetch.pruneTags": "false",
    # Nobody else is asked for a part of it.
    "transfer.bundleURI": "false",
    "advice.fetchShowForcedUpdates": "false",
    "protocol.version": "0",
    "protocol.fd.allow": "always",
    "fetch.unpackLimit": str(FEW),
    # What has a name here has to be there after the machine has lost its power, too.
    "core.fsync": "committed",
    "core.fsyncMethod": "batch",
}
_FETCH: Final = (
    *("--quiet", "--no-tags", "--no-prune", "--no-write-fetch-head", "--stdin"),
    *("--no-auto-maintenance", "--no-recurse-submodules", "--no-show-forced-updates"),
)


def _clean() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    more = {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"}
    return env | more | {"GIT_NO_REPLACE_OBJECTS": "1"}


# --- handing out ------------------------------------------------------------------------------------------------------


@contextmanager
def offer(
    config: paths.HarnessPaths,
    store: Path,
    commits: Collection[str],
    source: int,
    sink: int,
) -> Generator[subprocess.Popen[bytes]]:
    """Git serves exactly these commits on the line, with all that lies before them. It ends by itself once the other end
    has what it wants. Whoever waits for it says for how long."""
    env = _clean() | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    with _only(config, store, commits, env) as served:
        process = subprocess.Popen(
            ["git", "upload-pack", "--strict", str(served)],
            stdin=source,
            stdout=sink,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        try:
            yield process
        finally:
            finish_group(process)


@contextmanager
def _only(
    config: paths.HarnessPaths,
    store: Path,
    commits: Collection[str],
    env: dict[str, str],
) -> Generator[Path]:
    """A repository that has these commits and nothing else, for as long as it is needed."""
    if any(not OID.fullmatch(one) for one in commits):
        raise HarnessError("commits_not_named")
    area = config.state / "shared" / "served"
    files.ensure_private_dir(area, base=config.state)
    for left in area.iterdir():
        with suppress(OSError):
            if time.time() - left.stat().st_mtime > LEFT_S:
                shutil.rmtree(left, ignore_errors=True)
    served = area / token_hex(8)
    asked = ("rev-parse", "--show-object-format", "--path-format=absolute")
    raw = git(store, *asked, "--git-path", "objects", env=env)
    kind, objects = os.fsdecode(raw).splitlines()
    try:
        made = (
            "--bare",
            "--template=",
            f"--object-format={kind}",
            "--ref-format=files",
        )
        git(area, "init", "-q", *made, str(served), env=env)
        (served / "objects/info").mkdir(exist_ok=True)
        (served / "objects/info/alternates").write_text(f"{objects}\n")
        names = "".join(
            f"{oid} refs/heads/{n:07}\n" for n, oid in enumerate(sorted({*commits}))
        )
        (served / "packed-refs").write_text(names)
        yield served
    finally:
        shutil.rmtree(served, ignore_errors=True)


# --- taking in --------------------------------------------------------------------------------------------------------


def calm(repo: Path) -> dict[str, str]:
    """The environment in which Git changes something in a repository where somebody works, and runs nothing of theirs.

    A hook can stand in the settings as well, under any name. Then the folder of the hooks doesn't count, so each of them
    is switched off by its name."""
    env = _clean()
    raw = git(
        repo,
        *("config", "-z", "--name-only", "--get-regexp", r"^hook\."),
        missing=True,
        env=env,
    )
    keys = os.fsdecode(raw).split("\0")[:-1]
    hooks = {key.partition(".")[2].rpartition(".")[0] for key in keys} - {""}
    said = {**_CALM, **{f"hook.{name}.enabled": "false" for name in sorted(hooks)}}
    # Not with `-c`: that takes a name with a `=` in it apart in the wrong place.
    env["GIT_CONFIG_COUNT"] = str(len(said))
    for n, (key, value) in enumerate(said.items()):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
    return env


def update(repo: Path, orders: Iterable[str]) -> None:
    """Names that change together, or not at all. Each order is a line for `git update-ref --stdin`."""
    if said := "".join(f"{one}\n" for one in orders):
        git(repo, "update-ref", "--stdin", data=os.fsencode(said), env=calm(repo))


def fetch(
    repo: Path,
    source: int,
    sink: int,
    names: Mapping[str, str],
    limit: float,
    *,
    anew: bool = False,
) -> None:
    """Take in what the other end offers on this line: each of these names with its commit, whatever it had before. With
    `anew` all of it comes, also what Git believes to have here.

    Raises `Later` if one of them didn't come. Then some others can be there."""
    source, sink = os.dup(source), os.dup(sink)
    asked = "".join(f"+{oid}:{name}\n" for name, oid in names.items())
    # Two files and no pipes. Git can end while its helper still has the other end of a pipe, and nobody would see that.
    with TemporaryFile() as given, TemporaryFile() as said:
        given.write(os.fsencode(asked))
        given.seek(0)
        try:
            process = subprocess.Popen(
                [
                    "git",
                    "fetch",
                    *_FETCH,
                    *(["--refetch"] * anew),
                    f"fd::{source},{sink}",
                ],
                cwd=repo,
                env=calm(repo),
                pass_fds=(source, sink),
                stdin=given,
                stdout=subprocess.DEVNULL,
                stderr=said,
                start_new_session=True,
            )
        finally:
            os.close(source)
            os.close(sink)
        try:
            process.wait(limit)
        except subprocess.TimeoutExpired:
            raise Later(f"it took longer than {limit / 60:.0f} minutes") from None
        finally:
            finish_group(process)
        if not process.returncode:
            return
        said.seek(0)
        words = os.fsdecode(said.read()).splitlines()
    why = next((x for x in words if x.startswith(("fatal", "error"))), "")
    raise Later(f"Git could not fetch it ({why or process.returncode})")
