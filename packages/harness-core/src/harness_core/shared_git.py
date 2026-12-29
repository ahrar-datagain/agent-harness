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

from harness_core import calm_git, files, parity, paths
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git
from harness_core.processes import finish_group
from harness_core.shared import AREA, Later

FEW: Final = 2000
LEFT_S: Final = 86_400
_TRANSFER: Final = {
    "core.logAllRefUpdates": "false",
    "core.commitGraph": "false",
    "fetch.writeCommitGraph": "false",
    "fetch.prune": "false",
    "fetch.pruneTags": "false",
    "transfer.bundleURI": "false",
    "advice.fetchShowForcedUpdates": "false",
    "protocol.version": "0",
    "protocol.fd.allow": "always",
    "fetch.unpackLimit": str(FEW),
    "core.fsync": "committed",
    "core.fsyncMethod": "batch",
}
_OFFLINE: Final = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "LC_ALL": "C",
}
_FETCH: Final = (
    *("--quiet", "--no-tags", "--no-prune", "--no-write-fetch-head", "--stdin"),
    *("--no-auto-maintenance", "--no-recurse-submodules", "--no-show-forced-updates"),
)


@contextmanager
def offer(
    config: paths.HarnessPaths,
    store: Path,
    commits: Collection[str],
    source: int,
    sink: int,
) -> Generator[subprocess.Popen[bytes]]:
    own = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env = own | _OFFLINE
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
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


def _here(repo: Path) -> dict[str, str]:
    return calm_git.environment(repo, _TRANSFER, files=False) | _OFFLINE


def update(repo: Path, orders: Iterable[str]) -> None:
    if said := "".join(f"{one}\n" for one in orders):
        git(repo, "update-ref", "--stdin", data=os.fsencode(said), env=_here(repo))


def pack_names(repo: Path) -> None:
    if not (parity.store(repo) / "reftable").is_dir():
        git(repo, "pack-refs", "--include", f"{AREA}/*", env=_here(repo))


def fetch(
    repo: Path,
    source: int,
    sink: int,
    names: Mapping[str, str],
    limit: float,
    *,
    anew: bool = False,
) -> None:
    source, sink = os.dup(source), os.dup(sink)
    asked = "".join(f"+{oid}:{name}\n" for name, oid in names.items())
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
                env=_here(repo),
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
