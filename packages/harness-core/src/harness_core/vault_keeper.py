"""Which machine keeps the vault, said once for all of them (`harness vault keeper NAME`).

Each machine writes its own vault.toml, because only it can say whether it reaches the keeper under that name. First comes
the setting and then what the machine has kept until now (`vault.hand_in`). So nothing is given to it any more that nobody
hands over, and the same command goes on where it was cut off.

A name can lead to another machine on each of them. So the keeper says which vault it is, and every machine compares that.
"""

import json
import os
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Final

from harness_core import files, machines, neighbours, paths, vault
from harness_core.errors import HarnessError
from harness_core.vault import Row, Settings, Who

LISTS: Final = ("users", "never", "take")
HERE: Final = "here"
SET_S: Final = 600.0
"""How long one machine may take, with all that it hands over."""
_TOP: Final = "# Written by `harness vault keeper`. Change it if you like. A note of your own is gone after its next change.\n"


def _no(code: str, **detail: str) -> HarnessError:
    return HarnessError(f"vault_{code}", detail=detail)


def _write(conf: paths.HarnessPaths, now: Settings, new: Settings) -> None:
    if new == now:
        return
    unsaid = Settings("", vault.USERS, (), vault.TAKES)
    rows = [
        f"{key} = {json.dumps(value)}\n"
        for key, value in new._asdict().items()
        if value != getattr(unsaid, key)
    ]
    conf.ensure_config_dir(conf.vault_toml.parent)
    files.atomic_write(conf.vault_toml, "".join([_TOP, *rows]).encode())


def set_here(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """On this machine, for whoever asks here or from another one: the keeper called ``name``, which is the vault ``id``,
    and the lists that are named. Then all goes there that lies here."""
    now, name = vault.settings(conf), str(said["name"])
    lists: Row = {key: said[key] for key in LISTS if said.get(key) is not None}
    keeps = vault.hello(conf)["id"] == said["id"]
    if keeps and now.keeper:
        raise _no("keeper_has_one", machine=name, keeper=now.keeper)
    if not keeps:
        if name not in machines.load(conf):
            raise _no("keeper_unknown", machine=name)
        if now.keeper not in ("", name):
            raise _no("keeper_other", machine=now.keeper)
        there = vault.far(conf, me, name, "hello", {})
        if there["id"] != said["id"]:
            raise _no("keeper_differs", machine=name)
        lists["keeper"] = name
    new = vault.checked(conf, now._asdict() | lists)
    let_in = {*new.users} - {*now.users} or {*now.never} - {*new.never}
    if let_in and me.agent != "shell":
        raise _no("let_in", agent=min(let_in))
    _write(conf, now, new)
    return {"keeps": True} if keeps else vault.hand_in(conf, me, name)


def _try(conf: paths.HarnessPaths, me: Who, at: str, do: str, said: Row) -> Row:
    """What a machine answers, or why it did not."""
    try:
        if at == HERE:
            return set_here(conf, me, said) if do == "keeper" else vault.hello(conf)
        limit = SET_S if do == "keeper" else vault.ANSWER_S
        return vault.far(conf, me, at, do, said, limit)
    except HarnessError as exc:
        return {"no": exc.code, "detail": dict(exc.detail)}


def look(conf: paths.HarnessPaths, name: str = "") -> dict[str, Row]:
    """How each machine has it: whom it asks, and how many entries lie there. All are asked at once, also to which vault that
    ``name`` leads from there."""
    me = vault.who(conf)
    all_ = [HERE, *machines.load(conf)]

    def ask(at: str) -> Row:
        return _try(conf, me, at, "hello", {"name": name} if name else {})

    with ThreadPoolExecutor(len(all_)) as pool:
        return dict(zip(all_, pool.map(ask, all_), strict=True))


def everywhere(
    conf: paths.HarnessPaths,
    name: str,
    lists: Mapping[str, Sequence[str] | None],
    *,
    only_here: bool = False,
) -> dict[str, Row]:
    """The keeper called ``name``, on this machine and on all that it knows. The keeper comes first, and if that does not
    work, nothing is changed anywhere. The others follow one after the other, because each hands over to the same one."""
    me = vault.who(conf)
    # On the keeper itself nobody has written down its own name, and before the others have met it, it doesn't know it.
    self_ = name not in machines.load(conf)
    known = {neighbours.name_here(conf.state), os.uname().nodename}
    ask = self_ and name not in known
    all_ = look(conf, name if ask else "") if ask or not only_here else {}
    if ask and vault.hello(conf)["id"] not in (row.get("leads_to") for row in all_.values()):  # fmt: skip
        raise _no("keeper_nobody", machine=name)
    keeper = HERE if self_ else name
    first = all_.get(keeper) or _try(conf, me, keeper, "hello", {})
    if "no" in first:
        raise HarnessError(first["no"], detail=first["detail"])
    if first["keeper"]:
        raise _no("keeper_has_one", machine=name, keeper=first["keeper"])
    said: dict[str, Any] = {"name": name, "id": first["id"], **lists}
    if only_here:
        return {HERE: set_here(conf, me, said)}
    done = {keeper: _try(conf, me, keeper, "keeper", said)}
    if "no" in done[keeper]:
        raise HarnessError(done[keeper]["no"], detail=done[keeper]["detail"])
    for at, was in all_.items():
        if at != keeper:
            # harness: allow-loop-io each machine once
            done[at] = was if "no" in was else _try(conf, me, at, "keeper", said)
    return done
