"""Both versions of a piece, ready to be used by whoever reads it, and what the new one answers differently.

`ways` compares two versions and puts all of it away. Here it stays, because somebody goes on with it by hand: each version is built and has a
home of its own, in which its way `real` has put a copy of what is really there."""

import json
import os
import shlex
import signal
import sys
import time
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from typing import Final

from harness_core import (
    _ways_use,
    calm_git,
    files,
    paths,
    shared_get,
    ways,
    ways_go,
    who_has,
)
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.run_service import Stop

REAL: Final = "real"
"""The way that works on a copy of what is really there. Where a project has it, only this one is gone here."""
KEPT_S: Final = 3600
"""Since somebody has used it last. One has almost a gigabyte, and a machine can have sixty readings a day."""
SHOWN: Final = 40
_SSH: Final = '#!/bin/sh\necho "ssh: no other machine can be reached from a try-out" >&2\nexit 255\n'


def lay(root: Path, range_: str, who: str, stop: Stop) -> str:
    """Whoever asks again gets the same one, with all that they have done in it."""
    config, began = paths.resolve(), time.monotonic()
    old, new = _both(config, root, *range_.partition("..")[::2])
    at = _all(config) / f"{new[:9]}-{sha256(f'{old} {who}'.encode()).hexdigest()[:4]}"
    said = at / "said.txt"
    clear(config)
    if said.exists():
        return said.read_text()
    if at.exists():
        ways.remove(at)
    at.mkdir(mode=0o700)
    commits = {"old": old, "new": new}
    for name, commit in commits.items():
        ways.export(root, commit, at / name)
    plans = {name: ways.version(root, commit) for name, commit in commits.items()}
    names = [one for one in plans["new"].ways if one == REAL] or [*plans["new"].ways]
    env = ways_go.environment(Path.home())
    place = ways_go.Place(env, stop, ways_go.WIDE if (os.cpu_count() or 1) >= 6 else 1)
    gone = ways_go.go(at, ways_go.Task(plans, (old, new), names), place)
    for name, commit in commits.items():
        _git(root, commit, old, at / name)
    (at / "bin").mkdir()
    (at / "bin/ssh").write_text(_SSH)
    its = {name: _own(at, name, gone, env) for name in commits}
    its["after"] = its["old"] | {"PATH": its["old"]["PATH"].replace(f"{at}/old/", f"{at}/new/")}  # fmt: skip
    of = {name: {"at": str(at / name.replace("after", "new")), "env": env} for name, env in its.items()}  # fmt: skip
    files.atomic_write(at / "use.json", json.dumps(of).encode())
    use = at / "use"
    use.write_text(f'#!/bin/sh\nexec {shlex.join([sys.executable, "-I", _ways_use.__file__, str(at)])} "$@"\n')  # fmt: skip
    for one in (use, at / "bin/ssh"):
        one.chmod(0o700)
    kept = {its[name]["HOME"] for name in commits}
    for trip in [one for both in gone.trips or () for one in both]:
        if not any(Path(one).is_relative_to(trip.folder) for one in kept):
            ways.remove(trip.folder)
    text = _text(at, plans, commits, gone, time.monotonic() - began)
    files.atomic_write(said, text.encode())
    return text


def _all(config: paths.HarnessPaths) -> Path:
    return files.ensure_private_dir(config.state / "ways" / "try", base=config.state)


def clear(config: paths.HarnessPaths) -> None:
    for one in _all(config).iterdir():
        if one.stat().st_mtime < time.time() - KEPT_S:
            _end(one)
            ways.remove(one)


def _end(room: Path) -> None:
    """What somebody has started in there and forgotten. Each has its home in the room, or stands in it."""
    for one in Path("/proc").glob("[0-9]*"):
        with suppress(OSError):
            if os.fsencode(room) in (one / "environ").read_bytes() or (one / "cwd").readlink().is_relative_to(room):  # fmt: skip
                os.kill(int(one.name), signal.SIGKILL)


def _both(config: paths.HarnessPaths, root: Path, *names: str) -> list[str]:
    """The numbers of both ends. What only another machine has comes here first."""
    found = [ways.commit_of(root, one) for one in names]
    if all(names) and not all(found):
        words = shared_get.words_of(config, names)
        listed = who_has.listing(config, root, words)
        shared_get.ask(config, root, listed, words, True)
        found = [ways.commit_of(root, one) for one in names]
    if not all(found):
        raise HarnessError("ways_no_commit")
    return found


def _git(root: Path, commit: str, line: str, to: Path) -> None:
    """Many programs ask Git where they are. It comes only after the build, which can refuse to run in a checkout. What is published there is the
    version before."""
    env, clone = calm_git.environment(root), to.with_suffix(".git")
    repository.git(root, "clone", "-q", "--shared", "--no-checkout", str(root), str(clone), env=env)  # fmt: skip
    if (to / ".git").exists():
        ways.remove(to / ".git")
    (clone / ".git").rename(to / ".git")
    clone.rmdir()
    for words in (("symbolic-ref", "HEAD", "refs/heads/main"), ("reset", "-q", commit), ("update-ref", "refs/remotes/origin/main", line)):  # fmt: skip
        repository.git(to, *words, env=env)


def _own(at: Path, name: str, gone: ways_go.Gone, env: dict[str, str]) -> dict[str, str]:  # fmt: skip
    """The environment of a version, with the home of the first copy that went and all that this one has left there. A program that has to be
    started gets an empty one, as it does each time in `ways`."""
    first = gone.trips[name == "new"][0] if gone.trips else None
    home = at / f"{name}-home"
    if first and first.port:
        env = env | {"PORT": str(first.port), "AT": f"http://127.0.0.1:{first.port}"}  # fmt: skip
    elif first and first.ways:
        home = first.folder / "own" / next(iter(first.ways))
    places = {one: home / one.lower() for one in ("HOME", "DATA", "TMPDIR")}
    for one in places.values():
        one.mkdir(parents=True, exist_ok=True)
    programs = (places["HOME"] / ".local/bin", at / "bin", at / name / ".venv/bin", at / name / "node_modules/.bin")  # fmt: skip
    path = ":".join([*map(str, programs), env["PATH"]])
    return env | {name: str(one) for name, one in places.items()} | {"PATH": path}


def _text(at: Path, plans: dict[str, ways_go.Plan], commits: dict[str, str], gone: ways_go.Gone, took: float) -> str:  # fmt: skip
    plan, has = plans["new"], [name for name in plans if REAL in plans[name].ways]
    rows = [
        f"Both versions are ready ({took:.0f} s), and stay until nobody has used them for an hour:",
        f"  {at}/use old COMMAND ...    {commits['old'][:12]}, the version before",
        f"  {at}/use new COMMAND ...    {commits['new'][:12]}",
        f"  {at}/use after COMMAND ...  the new one, on what the old one has left",
        'COMMAND is anything, also `sh -c "..."`. It begins in the code of its version. `~` is a home of its own'
        + (", with a copy of what is really there" if has else "")
        + (f" (only for `{has[0]}`, the other one has no way `{REAL}`)." if len(has) == 1 else "."),  # fmt: skip
        "Nothing that you start with it can change anything outside of this folder. It has no sign-in and no way to another machine, only the open web, so you can also use what deletes, lands or sends."
        if _ways_use.can()
        else "This system can't keep a program inside of a folder, so use nothing there that deletes, lands or sends elsewhere.",
    ]  # fmt: skip
    if plan.start and gone.trips:
        rows.append(f"The program itself doesn't run now. To start it: use new sh -c {shlex.quote(plan.start)}. It then answers at $AT. End it when you are done.")  # fmt: skip
    if not gone.ways:
        rows += ["", "This project names no main ways, so nothing was compared for you."]  # fmt: skip
    elif not gone.trips:
        rows += ["", f"The program can't run on this machine, so nothing was compared for you: {gone.ways[0].said}"]  # fmt: skip
    for way in gone.ways if gone.trips else ():
        its = [one.line() for one in way.differences]
        what = f"gets {len(its)} other answers from the new one" if its else way.state
        rows += ["", f"{way.name}: {what}{f' ({way.said})' if way.said else ''}"]
        rows += [f"  {one}" for one in its[:SHOWN]]
        rows += [f"  and {len(its) - SHOWN} more"] if len(its) > SHOWN else []
        rows += [f"  ({one})" for one in way.notes]
    return "\n".join(rows)
