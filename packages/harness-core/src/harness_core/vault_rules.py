"""Who asks the vault, from which project, and what the kinds and the settings allow.

A hook reads the settings between two steps of an agent (`vault_take`), so what only the rest needs is loaded there."""

import os
import re
import subprocess
import tomllib
from collections.abc import Collection, Sequence
from functools import cache
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import host, paths
from harness_core.errors import HarnessError
from harness_core.memory import policy

type Row = dict[str, Any]


class Kind(NamedTuple):
    means: str
    hidden: bool
    """Whether it has something to hide. Of the others an agent may read everything."""
    bound: bool
    """Only for the projects it was given for."""
    copy_s: int = 0
    """How long after its last use a machine can go on with it while the keeper does not answer. So long somebody who has
    been shut out can still use it, too."""
    ready: bool = True
    """Whether this vault is safe enough to hold it."""


KINDS: Final[dict[str, Kind]] = {
    "fact": Kind("something to know, such as an address or a customer number", False, True, 86_400),
    "test-account": Kind("a sign-in to a site for tests", True, False, 86_400),
    "service-key": Kind("a key or a sign-in for a service", True, True),
    "unsorted": Kind("from a card without a name, until somebody sorts it", True, True),
    "live-sign-in": Kind("a sign-in to a site that customers use", True, True, ready=False),
    "release-key": Kind("a key that only a release may use", True, True, ready=False),
}  # fmt: skip
"""The one place that says what each kind allows."""
USERS: Final = policy.KEEPERS
"""Who may use the vault if `users` in vault.toml does not name others."""
TAKES: Final = ("card", "chat")
PERSON: Final = "shell"
FIELD: Final = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def no(code: str, **detail: int | str) -> HarnessError:
    return HarnessError(f"vault_{code}", detail=detail)


# ---- Who asks --------------------------------------------------------------------------------------------------------


class Who(NamedTuple):
    agent: str
    """The provider, or ``shell`` for a person at a terminal."""
    thread: str
    """Of T3, of the agent itself, or the terminal."""
    machine: str
    project: str
    """Its name, and behind a # the first commit of it (`project`)."""


def who(conf: paths.HarnessPaths) -> Who:
    from harness_core.actor import current_actor
    from harness_core.memory import stores

    me = current_actor()
    thread = me.thread_id if me.provider != "shell" else f"terminal {os.getsid(0)}"
    return Who(stores.caller(), thread, here(conf), project(conf))


def here(conf: paths.HarnessPaths) -> str:
    """This machine by the name that people and the others know, because somebody looks for it when a machine is gone."""
    from harness_core import neighbours

    return neighbours.name_here(conf.state) or os.uname().nodename


def project(conf: paths.HarnessPaths) -> str:
    """The project of this folder, the same in all its subfolders, worktrees and clones on every machine.

    A clone can have another folder, so its name is that of the repository it comes from. Two repositories can have one
    name, so the first commit of the history stands behind it. Several repositories in a marked workspace are one project."""
    from harness_core import radar

    here_ = Path.cwd()
    inside = (one for one in (here_, *here_.parents) if (one / ".git").exists())
    home = radar.canonical_workspace(next(inside, here_))
    return _named(home.parent if radar.is_workspace(home.parent, conf.state) else home)


@cache
def _named(ws: Path) -> str:
    if not (ws / ".git").exists():
        return _plain(ws.name)
    url = _git(ws, "config", "--get", "remote.origin.url")
    name = re.split(r"[/:]", url.rstrip("/").removesuffix(".git"))[-1]
    first = ""
    # Of a shallow clone the first commit is another one, so there the name has to do.
    if _git(ws, "rev-parse", "--is-shallow-repository") == "false":
        roots = _git(ws, "rev-list", "--first-parent", "--max-parents=0", "HEAD")
        first = roots.split("\n")[-1][:12]
    return "#".join(filter(None, (_plain(name) or _plain(ws.name), first)))


def _plain(name: str) -> str:
    return "".join(sign for sign in name if sign.isprintable() and sign != "#")[:100]


def _git(ws: Path, *args: str) -> str:
    """What Git says of this repository, or nothing. A hook of Git names another one in its environment."""
    env = {key: value for key, value in os.environ.items() if key[:4] != "GIT_"}
    call = ["git", "-C", str(ws), *args]
    try:
        done = subprocess.run(call, capture_output=True, text=True, env=env, timeout=10)
    except OSError, subprocess.SubprocessError:
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def as_typed(value: str) -> str:
    """Whoever types or pastes one line ends it with a line end that is no part of it. A key of several lines needs its
    own, and no program reads one without it."""
    if "\n" not in value.strip():
        return value.strip("\r\n")
    key = value.lstrip().startswith("-----BEGIN ") and not value.endswith("\n")
    return value + "\n" * key


def fits(one: str, other: str) -> bool:
    """Whether two names mean one project. Where one of them has no first commit, as a person writes it, the name has to
    do."""
    (name, _, first), (name_2, _, first_2) = one.partition("#"), other.partition("#")
    return name == name_2 and (not first or not first_2 or first == first_2)


def within(projects: Collection[str], others: Collection[str]) -> bool:
    return all(any(fits(one, other) for other in others) for one in projects)


def called(project_: str) -> str:
    return project_.partition("#")[0]


# ---- What the settings say -------------------------------------------------------------------------------------------


class Settings(NamedTuple):
    keeper: str
    users: tuple[str, ...]
    never: tuple[str, ...]
    """Who gets no value at all, also not from a card of its own."""
    take: tuple[str, ...]
    """From where something goes in by itself: what is typed into a ``card``, and into the ``chat``."""


_LISTS: Final[dict[str, tuple[frozenset[str], tuple[str, ...]]]] = {
    "users": (policy.READERS, USERS),
    "never": (policy.READERS - {"any", PERSON}, ()),
    "take": (frozenset(TAKES), TAKES),
}
"""What each list may name, and what counts if it is not there."""


def _said(conf: paths.HarnessPaths) -> Row:
    """vault.toml in the harness's folder for settings. A file of its own, because an older harness refuses all of host.toml
    for one part that it does not know."""
    try:
        return tomllib.loads((host.read(conf.vault_toml) or b"").decode())
    except HarnessError, ValueError:
        raise no("settings", key="the_file") from None


def takes(conf: paths.HarnessPaths, what: str) -> bool:
    """Whether this goes in by itself. The least that a hook has to know."""
    return what in _lists(_said(conf))["take"]


def settings(conf: paths.HarnessPaths) -> Settings:
    return checked(conf, _said(conf))


def checked(conf: paths.HarnessPaths, said: Row) -> Settings:
    if unknown := said.keys() - {"keeper", *_LISTS}:
        raise no("settings", key=min(unknown))
    keeper = said.get("keeper", "")
    if keeper:
        from harness_core import machines

        if not isinstance(keeper, str) or keeper not in machines.load(conf):
            raise no("settings", key="keeper")
    return Settings(keeper, **_lists(said))


def _lists(said: Row) -> dict[str, tuple[str, ...]]:
    lists: dict[str, tuple[str, ...]] = {}
    for key, (known, unsaid) in _LISTS.items():
        value = said.get(key, unsaid)
        if not isinstance(value, list | tuple) or not known.issuperset(
            cast(Sequence[Any], value)
        ):
            raise no("settings", key=key)
        lists[key] = tuple(cast(Sequence[str], value))
    return lists


def may(conf: paths.HarnessPaths, agent: str) -> bool:
    said = settings(conf)
    return agent not in said.never and ("any" in said.users or agent in said.users)


def allow(conf: paths.HarnessPaths, me: Who, do: str) -> None:
    """Whoever asks for something. What a person gives goes in, whichever agent has opened the card. What a machine has to
    tell of its uses is heard from everybody, and so is that a copy has to go."""
    if do not in ("take", "later", "forget") and not may(conf, me.agent):
        raise no("not_for_you", agent=me.agent)
