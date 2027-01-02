import hmac
import os
import re
import secrets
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
    bound: bool
    ready: bool = True


KINDS: Final[dict[str, Kind]] = {
    "fact": Kind("something to know, such as an address", False, True),
    "test-account": Kind("a sign-in to a site for tests", True, False),
    "service-key": Kind("a key or a sign-in for a service", True, True),
    "unsorted": Kind("from a card without a name, until somebody sorts it", True, True),
    "live-sign-in": Kind("a sign-in to a live site", True, True, ready=False),
    "release-key": Kind("a key that only a release may use", True, True, ready=False),
}
USERS: Final = ("claude", "antigravity", "codex", "shell")
TAKES: Final = ("card", "chat")
PERSON: Final = "shell"
FIELD: Final = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def no(code: str, **detail: int | str) -> HarnessError:
    return HarnessError(f"vault_{code}", detail=detail)


class Who(NamedTuple):
    agent: str
    thread: str
    machine: str
    project: str


def who(conf: paths.HarnessPaths) -> Who:
    from harness_core.actor import current_actor
    from harness_core.memory import stores

    me = current_actor()
    thread = me.thread_id if me.provider != "shell" else f"terminal {os.getsid(0)}"
    return Who(stores.caller(), thread, here(conf), project(conf))


def here(conf: paths.HarnessPaths) -> str:
    from harness_core import machines, neighbours

    if name := neighbours.name_here(conf.state):
        return name
    return _named_itself(conf) if machines.load(conf) else os.uname().nodename


def _named_itself(conf: paths.HarnessPaths) -> str:
    return f"{os.uname().nodename}-{_own_key(conf, 'machine').hex()[:4]}"


def _own_key(conf: paths.HarnessPaths, use: str) -> bytes:
    from harness_core import files

    path = conf.keys_dir / "vault.key"
    conf.ensure_config_dir(path.parent)
    if not os.path.lexists(path):
        files.atomic_write(path, secrets.token_bytes(32), replace=False)
    return hmac.digest(path.read_bytes(), use.encode(), "sha256")


def project(conf: paths.HarnessPaths) -> str:
    from contextvars import Context

    from harness_core import vault_origin, workspace_policy

    proof = vault_origin.Proof(conf)
    try:
        selection = Context().run(_selection, conf)
        ws, repos = selection
        identities = proof.repositories([ws] if repos is None else repos)
        if selection != Context().run(_selection, conf):
            raise no("repository_unverified", reason="changed")
    except OSError, ValueError, workspace_policy.InDoubt:
        raise no("repository_unverified", reason="incomplete") from None
    proof.remaining()
    if repos is None:
        return f"{_repository(ws, identities[0])}~{_place(conf, ws)}"
    of = sorted({_repository(repo, identity) for repo, identity in zip(repos, identities, strict=True)})
    return "|".join([f"{_plain(ws.name)}#~{_place(conf, ws)}", *of])


def _selection(conf: paths.HarnessPaths) -> tuple[Path, list[Path] | None]:
    from harness_core import radar

    here_ = Path.cwd()
    with radar.one_look():
        above = (here_, *here_.parents)
        if inside := next((one for one in above if radar.is_there(one / ".git")), None):
            home = radar.canonical_workspace(inside)
            alone = radar.is_there(home / ".git")
            around = home.parent if alone else home
            if _marked(conf, around):
                repos = radar.discover_repos(around)
                if (home if alone else inside) not in repos:
                    raise no("repository_unverified", reason="incomplete")
                return around, repos
            return (home if alone else inside), None
        for home in map(radar.canonical_workspace, above):
            if _marked(conf, home):
                return home, radar.discover_repos(home)
    return here_, []


def _marked(conf: paths.HarnessPaths, folder: Path) -> bool:
    from harness_core import radar

    alone = folder == conf.home or (folder / ".git").exists()
    return not alone and radar.is_workspace(folder)


def _repository(ws: Path, identity: tuple[str, str, str]) -> str:
    name, first, source = identity
    return f"{_plain(name) or _plain(ws.name)}#{first}@{source}"


def _place(conf: paths.HarnessPaths, folder: Path) -> str:
    key = _own_key(conf, "folders")
    return hmac.digest(key, os.fsencode(folder), "sha256").hex()[:12]


def _plain(name: str) -> str:
    return "".join(one for one in name if one.isprintable() and one not in "#|")[:100]


def as_typed(value: str) -> str:
    if "\n" not in value.strip():
        return value.strip("\r\n")
    key = value.lstrip().startswith("-----BEGIN ") and not value.endswith("\n")
    return value + "\n" * key


class _Part(NamedTuple):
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
    parts = _parts(project_)
    repos = parts[1:] or parts
    return {one.source for one in repos} if all(one.source for one in repos) else set()


def _same_place(was: str, is_: str) -> bool:
    if not (_parts(was)[0].place == _parts(is_)[0].place != ""):
        return False
    were, are = ([part for part in _parts(of) if part.first] for of in (was, is_))
    return not were or any(old.first == new.first and (old.source == new.source or not _address(old)) for old in were for new in are)


def _address(part: _Part) -> bool:
    return part.source[:1] not in ("", "=")


def known(project_: str) -> str:
    return "|".join(sorted(_all_of(project_))) or project_


def fits(given: str, asker: str) -> bool:
    if "#" not in given:
        return given in {one.name for one in _parts(asker)}
    these, those = _all_of(given), _all_of(asker)
    if (these and these <= _sources(asker)) or (those and those <= _sources(given)):
        return True
    return _same_place(given, asker)


def grown(projects: Collection[str], asker: str) -> list[str]:
    new = _sources(asker)
    return [asker if "#" in one and "|" not in one and new - _sources(one) and _same_place(one, asker) else one for one in projects]


def meant(one: str, projects: Iterable[str]) -> str:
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
    these = _all_of(one)
    return one in projects or any(these and these == _all_of(of) for of in projects)


class Settings(NamedTuple):
    users: tuple[str, ...]
    never: tuple[str, ...]
    take: tuple[str, ...]


_LISTS: Final[dict[str, tuple[frozenset[str], tuple[str, ...]]]] = {
    "users": (policy.READERS, USERS),
    "never": (policy.READERS - {"any", PERSON}, ()),
    "take": (frozenset(TAKES), TAKES),
}


def _said(conf: paths.HarnessPaths) -> Row:
    try:
        return tomllib.loads((host.read(conf.vault_toml) or b"").decode())
    except HarnessError, ValueError:
        raise no("settings", key="the_file") from None


def sign_in_file(conf: paths.HarnessPaths) -> Path:
    return conf.keys_dir / "vault-server.json"


def takes(conf: paths.HarnessPaths, what: str) -> bool:
    return what in lists(conf)["take"] and sign_in_file(conf).exists()


def lists(conf: paths.HarnessPaths) -> dict[str, tuple[str, ...]]:
    return _lists(_said(conf))


def settings(conf: paths.HarnessPaths) -> Settings:
    said = _said(conf)
    if unknown := said.keys() - {"keeper", *_LISTS}:
        raise no("settings", key=min(unknown))
    return Settings(**_lists(said))


def _lists(said: Row) -> dict[str, tuple[str, ...]]:
    lists: dict[str, tuple[str, ...]] = {}
    for key, (known, unsaid) in _LISTS.items():
        value = said.get(key, unsaid)
        if not isinstance(value, list | tuple) or not known.issuperset(cast(Sequence[Any], value)):
            raise no("settings", key=key)
        lists[key] = tuple(cast(Sequence[str], value))
    return lists


def may(conf: paths.HarnessPaths, agent: str) -> bool:
    said = settings(conf)
    return agent not in said.never and ("any" in said.users or agent in said.users)


def allow(conf: paths.HarnessPaths, me: Who) -> None:
    if not may(conf, me.agent):
        raise no("not_for_you", agent=me.agent)
