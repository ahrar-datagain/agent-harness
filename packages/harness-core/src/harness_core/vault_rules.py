"""Who asks the vault, from which project, and what the kinds and the settings allow.

A hook reads the settings between two steps of an agent (`vault_take`), so what only the rest needs is loaded there."""

import hmac
import os
import re
import tomllib
from collections.abc import Callable, Collection, Iterable, Sequence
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
USERS: Final = ("claude", "antigravity", "codex", "shell")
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
    from harness_core import machines, neighbours

    if name := neighbours.name_here(conf.state):
        return name
    return _named_itself(conf) if machines.load(conf) else os.uname().nodename


def _named_itself(conf: paths.HarnessPaths) -> str:
    from harness_core import vault_store

    return f"{os.uname().nodename}-{vault_store.own_key(conf, 'machine').hex()[:4]}"


def called_here(conf: paths.HarnessPaths) -> set[str]:
    """Every name under which the keeper can have written down this machine: also the one from before the others met it."""
    return {here(conf), _named_itself(conf)}


def as_called_now(conf: paths.HarnessPaths) -> Callable[[str], str]:
    """For the machines that are written down in the vault that lies here. Before this one knew any others it was only what
    it calls itself, and another one can call itself the same. So that name goes no further than this machine."""
    own, now = {*called_here(conf), os.uname().nodename}, here(conf)
    return lambda machine: now if machine in own else machine


def project(conf: paths.HarnessPaths) -> str:
    """The project of this folder, the same in all its subfolders, worktrees and clones on every machine.

    A repository is known by where it comes from (`vault_origin`). Behind that stands which folder of which machine it is,
    and its first commit, so that it stays the same when only its address changes: ``app#1f3c@host/team/app~9b2e``. A marked
    workspace has its repositories behind its own name: ``shop#~77aa|back#1f3c@…|front#80d1@…``. Any other folder is only
    itself, whatever lies in it: that repositories lie side by side does not say that they belong together."""
    from harness_core import radar

    here_ = Path.cwd()
    with radar.one_look():
        above = (here_, *here_.parents)
        if inside := next((one for one in above if (one / ".git").exists()), None):
            home = radar.canonical_workspace(inside)
            alone = (home / ".git").exists()
            around = home.parent if alone else home
            if _marked(conf, around):
                return _folder(conf, around, radar.discover_repos(around))
            return _repository(conf, home if alone else inside)
        for home in map(radar.canonical_workspace, above):
            if _marked(conf, home):
                return _folder(conf, home, radar.discover_repos(home))
    return _folder(conf, here_, [])


def _marked(conf: paths.HarnessPaths, folder: Path) -> bool:
    """A repository around others is none: whoever keeps the settings of their home in Git has all of them in it."""
    from harness_core import radar

    alone = folder == conf.home or (folder / ".git").exists()
    return not alone and radar.is_workspace(folder, conf.state)


def _folder(conf: paths.HarnessPaths, ws: Path, repos: Sequence[Path]) -> str:
    of = sorted({_repository(conf, one).rpartition("~")[0] for one in repos})
    return "|".join([f"{_plain(ws.name)}#~{_place(conf, ws)}", *of])


def _repository(conf: paths.HarnessPaths, ws: Path) -> str:
    from harness_core import vault_origin

    first = vault_origin.first(ws)
    name, from_ = vault_origin.of(conf, ws)
    # Before its first commit it is only the folder: whatever comes there next can be something else.
    known_ = f"{first}@{from_}" if first else ""
    return f"{_plain(name) or _plain(ws.name)}#{known_}~{_place(conf, ws)}"


def _place(conf: paths.HarnessPaths, folder: Path) -> str:
    """A folder of this machine, of which nobody else learns the path."""
    from harness_core import vault_store

    key = vault_store.own_key(conf, "folders")
    return hmac.digest(key, os.fsencode(folder), "sha256").hex()[:12]


def _plain(name: str) -> str:
    return "".join(one for one in name if one.isprintable() and one not in "#|")[:100]


def as_typed(value: str) -> str:
    """Whoever types or pastes one line ends it with a line end that is no part of it. A key of several lines needs its
    own, and no program reads one without it."""
    if "\n" not in value.strip():
        return value.strip("\r\n")
    key = value.lstrip().startswith("-----BEGIN ") and not value.endswith("\n")
    return value + "\n" * key


class _Part(NamedTuple):
    """A repository or a folder in what `project` says."""

    name: str
    first: str
    source: str
    place: str
    said: str


def _parts(project_: str) -> list[_Part]:
    parts: list[_Part] = []
    for one in project_.split("|"):
        name, _, more = one.partition("#")
        what, _, place = more.partition("~")
        first, _, source = what.partition("@")
        parts.append(_Part(name, first, source, place, f"{name}#{what}"))
    return parts


def called(project_: str) -> str:
    return _parts(project_)[0].name


def _sources(project_: str) -> set[str]:
    return {one.source for one in _parts(project_)} - {""}


def _all_of(project_: str) -> set[str]:
    """Where its repositories come from, if that is known of each. Else nothing: with one that nobody knows, it can be
    another project that has the others in common with this one."""
    parts = _parts(project_)
    repos = parts[1:] or parts
    return {one.source for one in repos} if all(one.source for one in repos) else set()


def _same_place(was: str, is_: str) -> bool:
    """The same folder of the same machine, with something of what was there: a repository can come, go or get an address.
    Before there was any, it is the folder alone. One that had an address and has another one or none is somebody else's: a
    fork begins as the original does."""
    if not (_parts(was)[0].place == _parts(is_)[0].place != ""):
        return False
    were, are = ([part for part in _parts(of) if part.first] for of in (was, is_))
    return not were or any(
        old.first == new.first and (old.source == new.source or not _address(old))
        for old in were
        for new in are
    )


def _address(part: _Part) -> bool:
    """Whether it lies on a site, and not only on one of our machines."""
    return part.source[:1] not in ("", "=")


def known(project_: str) -> str:
    """The same for every clone, where something is known of it."""
    return "|".join(sorted(_all_of(project_))) or project_


def fits(given: str, asker: str) -> bool:
    """Whether something for the project ``given`` is for whoever asks from ``asker``.

    A workspace can be marked on one machine and not on another, and one of its repositories can lie alone there. So all
    repositories of one have to be in the other. A name alone is what a person wrote, and means each project and each
    repository of this name."""
    if "#" not in given:
        return given in {one.name for one in _parts(asker)}
    these, those = _all_of(given), _all_of(asker)
    if (these and these <= _sources(asker)) or (those and those <= _sources(given)):
        return True
    return _same_place(given, asker)


def grown(projects: Collection[str], asker: str) -> list[str]:
    """The same projects, where one was only a folder or had another address, and this folder says what it is now. From then
    on every clone has it."""
    new = _sources(asker)
    return [
        asker
        if "#" in one
        and "|" not in one
        and new - _sources(one)
        and _same_place(one, asker)
        else one
        for one in projects
    ]


def meant(one: str, projects: Iterable[str]) -> str:
    """The project of these that a person means by a name, or one of its repositories. Else what they wrote. The last of
    these is the one where they stand, and ``.`` means that."""
    projects = [*projects]
    if one == ".":
        return projects[-1]
    for project_ in projects:
        if one == called(project_):
            return project_
        for part in _parts(project_)[1:]:
            if one == part.name:
                return part.said
    return one


def inside(one: str, projects: Collection[str]) -> bool:
    """Whether this project opens nothing that these do not open already. One repository of a workspace alone would: others
    can have it in common with this one."""
    these = _all_of(one)
    return one in projects or any(these and these == _all_of(of) for of in projects)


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
    """Whether this goes in by itself."""
    return what in lists(conf)["take"]


def lists(conf: paths.HarnessPaths) -> dict[str, tuple[str, ...]]:
    """`users`, `never` and `take`, without a look at the machines. The least that a hook has to know."""
    return _lists(_said(conf))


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
