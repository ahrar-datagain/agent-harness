"""Who asks the vault, from which project, and what the kinds and the settings allow.

A hook reads the settings between two steps of an agent (`vault_take`), so what only the rest needs is loaded there."""

import hmac
import os
import re
import subprocess
import tomllib
from collections.abc import Collection, Iterable, Sequence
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
    """By what it is known (`project`). A person reads only its name (`called`)."""


def who(conf: paths.HarnessPaths) -> Who:
    from harness_core.actor import current_actor
    from harness_core.memory import stores

    me = current_actor()
    thread = me.thread_id if me.provider != "shell" else f"terminal {os.getsid(0)}"
    return Who(stores.caller(), thread, here(conf), project(conf))


def here(conf: paths.HarnessPaths) -> str:
    """This machine by the name that people and the others know, because somebody looks for it when a machine is gone. Until
    the others have said it, what it calls itself. Several can call themselves the same, so then it has an ending too."""
    from harness_core import machines, neighbours, vault_store

    if name := neighbours.name_here(conf.state):
        return name
    ending = vault_store.own_key(conf, "machine").hex()[:4]
    return os.uname().nodename + f"-{ending}" * bool(machines.load(conf))


def project(conf: paths.HarnessPaths) -> str:
    """The project of this folder, the same in all its subfolders, worktrees and clones on every machine.

    A clone can have another folder, and two repositories can have one name. So a repository is known by the name of where
    it comes from and the first commit of its history, and behind that stands which folder of which machine it is:
    ``app#1f3c~9b2e``. Without a commit there is only the folder. One with several repositories has them behind its own
    name: ``shop#~77aa|back#1f3c|front#80d1``."""
    from harness_core import radar

    here_ = Path.cwd()
    with radar.one_look():
        above = (here_, *here_.parents)
        if inside := next((one for one in above if (one / ".git").exists()), None):
            home = radar.canonical_workspace(inside)
            if not (home / ".git").exists():
                return _folder(conf, home, radar.discover_repos(home))
            if _marked(conf, home.parent):
                return _folder(conf, home.parent, radar.discover_repos(home.parent))
            return _repository(conf, home)
        for one in above:
            # Whoever stands in the folder of several works in all of them. One of them alone says nothing of the others.
            home = radar.canonical_workspace(one)
            together = radar.works_as_one(home, conf.state)
            repos = radar.discover_repos(home) if together else []
            if repos or _marked(conf, home):
                return _folder(conf, home, repos)
    return _folder(conf, here_, [])


def _marked(conf: paths.HarnessPaths, folder: Path) -> bool:
    """A repository around others is none: whoever keeps the settings of their home in Git has all of them in it."""
    from harness_core import radar

    alone = folder == conf.home or (folder / ".git").exists()
    return not alone and radar.is_workspace(folder, conf.state)


def _folder(conf: paths.HarnessPaths, ws: Path, repos: Sequence[Path]) -> str:
    known_ = {known(_repository(conf, one)) for one in repos}
    of = sorted(one for one in known_ if _ids(one))
    return "|".join([f"{_plain(ws.name)}#~{_place(conf, ws)}", *of])


def _repository(conf: paths.HarnessPaths, ws: Path) -> str:
    url = _git(ws, "config", "--get", "remote.origin.url")
    name = re.split(r"[/:]", url.rstrip("/").removesuffix(".git"))[-1]
    # Of a clone that was cut short this is the oldest commit that it has: the same only where it was cut at the same place.
    roots = _git(ws, "rev-list", "--first-parent", "--max-parents=0", "HEAD")
    first = roots.split("\n")[-1][:12]
    return f"{_plain(name) or _plain(ws.name)}#{first}~{_place(conf, ws)}"


def _place(conf: paths.HarnessPaths, folder: Path) -> str:
    """A folder of this machine, of which nobody else learns the path."""
    from harness_core import vault_store

    key = vault_store.own_key(conf, "folders")
    return hmac.digest(key, os.fsencode(folder), "sha256").hex()[:12]


def _plain(name: str) -> str:
    return "".join(one for one in name if one.isprintable() and one not in "#|")[:100]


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


def called(project_: str) -> str:
    return re.split(r"[#|]", project_, maxsplit=1)[0]


def _ids(project_: str) -> frozenset[str]:
    """The repositories of which the first commit is known."""
    head, *of = project_.split("|")
    first = head.partition("#")[2].partition("~")[0]
    return frozenset([*of, f"{called(head)}#{first}"] if first else of)


def _place_of(project_: str) -> str:
    return project_.split("|")[0].partition("~")[2]


def known(project_: str) -> str:
    """The same for every clone: without the folder, where something else is known of it."""
    head, *of = project_.split("|")
    return "|".join([head.partition("~")[0].rstrip("#") if of or _ids(head) else head, *of])  # fmt: skip


def fits(given: str, asker: str) -> bool:
    """Whether something for the project ``given`` is for whoever asks from ``asker``.

    The same folder with several repositories can be marked on one machine and not on another, and one of them can lie
    alone there. So all repositories of one have to be in the other. That two have one in common is enough only in the
    folder where it was given: there a repository has come or gone, or got another name. A name alone is what a person
    wrote, and means each project and each repository of this name."""
    if "#" not in given and "|" not in given:
        return given in (called(asker), *map(called, _ids(asker)))
    these, those = _ids(given), _ids(asker)
    if these and those and (these <= those or those <= these):
        return True
    commits = [{one.partition("#")[2] for one in of} for of in (these, those)]
    here = _place_of(given) == _place_of(asker) != ""
    return here and (not these or not commits[0].isdisjoint(commits[1]))


def grown(projects: Collection[str], asker: str) -> list[str]:
    """The same projects, where one was only a folder or had another name, and this folder says what it is now. From then
    on every clone has it."""
    ids, here = _ids(asker), _place_of(asker)
    return [
        asker
        if ids - _ids(one)
        and here == _place_of(one) != ""
        and "|" not in one
        and fits(one, asker)
        else one
        for one in projects
    ]


def meant(one: str, projects: Iterable[str]) -> str:
    """The project of these that a person means by a name, or one of its repositories. Else what they wrote."""
    for project_ in projects:
        if one == called(project_):
            return project_
        for of in sorted(_ids(project_)):
            if one == called(of):
                return of
    return one


def inside(one: str, projects: Collection[str]) -> bool:
    """Whether this project opens nothing that these do not open already."""
    ids = _ids(one)
    return one in projects or any(ids and ids <= _ids(other) for other in projects)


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
