"""The other machines this one may use, for which checkouts, and how the trips there have ended.

The settings stay on this machine. What another machine gives to runs is in its own `[room]`.
"""

import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import IO, Any, Final, cast

from harness_core import content, files, host, paths, telemetry
from harness_core.actor import current_actor
from harness_core.errors import HarnessError
from harness_core.run_service import Outcome
from harness_core.trip import Machine

NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
HERE: Final = "here"
ANY: Final = "any"  # The setting: work may come there unasked.
AUTO: Final = "auto"
ALL: Final = "all"
SHELL: Final = "shell"
CLICK: Final = "move_without_click"
NUMBERS: Final = "numbers"  # It gives the numbers of migrations, for all others.
NOT_HERE: Final = "not_here"  # The projects of which it gets no commit.
COMMITS: Final = "commits"  # The commits of all others lie there too.
COPY: Final = "copy"  # What was made here goes there as well, and nothing else.
NO_VAULT: Final = "no_vault"  # The vault of this machine gives nothing to it and takes nothing from it.
NO_AGENTS: Final = "no_agents"  # No agent works there, so nothing of the list for all machines has to hold.
OWN_RULES: Final = (
    "own_rules"  # Its general rules are the person's own, and nobody writes over them.
)
_TEXTS: Final = ("ssh", "folder", "python", "uv")
_ONLY_OURS: Final = {CLICK, NUMBERS, COMMITS, COPY, NO_VAULT, NO_AGENTS, OWN_RULES}
_WORDS: Final = {*_TEXTS, "checkouts", ANY, SHELL, NOT_HERE, *_ONLY_OURS}
_ALONE: Final = "-oControlPath=none"
# No question for a password, nothing of this machine lent to the other one, and a dead line is noticed.
_SSH: Final = (
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oConnectTimeout=15",
    "-oServerAliveInterval=10",
    "-oServerAliveCountMax=3",
    "-oForwardAgent=no",
    "-oForwardX11=no",
    "-oClearAllForwardings=yes",
    "-oPermitLocalCommand=no",
    _ALONE,
    "--",
)


def keeper(known: Mapping[str, Mapping[str, Any]]) -> str:
    """The one of these machines that is set to keep the commits of all, and the notes. Empty if none is."""
    return next((name for name, row in known.items() if row.get(COMMITS)), "")


def load(
    config: paths.HarnessPaths, table: str = "machines"
) -> dict[str, Mapping[str, Any]]:
    """Read every `[machines.NAME]` in host.toml. A wrong one is refused by name.

    A word that nobody here knows costs only itself: a newer harness may have it on another machine, and the file is mostly
    the same on all of them. `unknown` names it."""
    return _rows_for(host.settings(config), table)


def _rows_for(settings: Mapping[str, Any], table: str) -> dict[str, Mapping[str, Any]]:
    found = settings.get(table, {})
    if not isinstance(found, dict):
        raise HarnessError("machine_settings_invalid", detail={"key": table})
    machines = cast(dict[str, Any], found)
    for name, row in machines.items():
        named = NAME.fullmatch(name) and name not in (HERE, ANY, AUTO, ALL)
        if not named or not isinstance(row, dict):
            raise HarnessError("machine_settings_invalid", detail={"key": "name"})
        values = cast(dict[str, Any], row)
        for word in values.keys() - _WORDS:
            del values[word]
        # They are of no use for a machine that only runs something. Whoever writes them there means something else.
        more = {*_ONLY_OURS, NOT_HERE} if table == "machines" else set[str]()
        may = {ANY, SHELL, *more}
        wrong = values.keys() - may ^ {*_TEXTS, "checkouts"}
        wrong |= {
            one
            for one in (ANY, *_ONLY_OURS)
            if type(values.get(one, False)) is not bool
        }
        wrong |= {
            key
            for key in (*_TEXTS, *(values.keys() & {SHELL}))
            if type(values.get(key)) is not str
            or not values[key]
            or not values[key].isprintable()
        }
        wrong |= {
            key
            for key, folders in (
                ("checkouts", values.get("checkouts")),
                (NOT_HERE, values.get(NOT_HERE, [])),
            )
            if not isinstance(folders, list)
            or not all(
                type(item) is str
                and item.startswith(("/", "~/"))
                and item.isprintable()
                for item in cast(list[object], folders)
            )
        }
        if wrong:
            raise HarnessError(
                "machine_settings_invalid", detail={"machine": name, "key": min(wrong)}
            )
    # `copy` is looked at only by what goes from here (`shared.goal`). Whatever is wrong with it, the others still arrive.
    for key in (NUMBERS, COMMITS):
        if sum(row.get(key, False) for row in machines.values()) > 1:
            raise HarnessError("machine_settings_invalid", detail={"key": key})
    return machines


def unknown(config: paths.HarnessPaths) -> list[str]:
    """A line for each word in the tables of the machines that nobody here knows, and for each project in `not_here` that is
    not there. It does nothing, and nobody should believe that it does."""
    found = host.settings(config)
    gone = [
        f"{item!r} in {NOT_HERE} of [machines.{name}] of host.toml is no folder here, so it keeps nothing away."
        for name, row in load(config).items()
        for item in row.get(NOT_HERE, ())
        if not host.place(config, item).is_dir()
    ]
    return gone + [
        f"{word!r} in [{table}.{name}] of host.toml does nothing here. It is misspelled, or this harness is too old for it."
        for table in ("machines", "helpers")
        for name, row in _rows(found.get(table)).items()
        for word in sorted(_rows(row).keys() - _WORDS)
    ]


def _rows(table: object) -> dict[str, Any]:
    return cast(dict[str, Any], table) if isinstance(table, dict) else {}


def only_helpers(config: paths.HarnessPaths) -> dict[str, Mapping[str, Any]]:
    """Machines outside the shared list. Another login on a known host is not another helper."""

    def host_name(row: Mapping[str, Any]) -> str:
        return str(row["ssh"]).rpartition("@")[2]

    normal, extra = _tables(host.settings(config))
    known = {host_name(row) for row in normal.values()}
    return {name: row for name, row in extra.items() if host_name(row) not in known}


def helpers(config: paths.HarnessPaths, repo: Path) -> dict[str, Mapping[str, Any]]:
    """The machines in `[helpers.NAME]` that may run work of this checkout. For any other one they do not exist.

    They stand in a table of their own, because whoever reads `[machines]` may use what is in it, for every project.
    """
    _, rows = _tables(host.settings(config))
    if not rows:
        return {}
    store = content.common(repo)
    return {name: row for name, row in rows.items() if _listed(config, row, store)}


def _tables(
    settings: Mapping[str, Any],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    known, rows = _rows_for(settings, "machines"), _rows_for(settings, "helpers")
    if twice := {*rows} & {*known}:
        raise HarnessError("machine_settings_invalid", detail={"machine": min(twice), "key": "name"})  # fmt: skip
    return known, rows


def may_have(config: paths.HarnessPaths, name: str, repo: Path) -> bool:
    """Whether a machine may have the commits of a repository. Whoever sends or gives them asks here.

    A machine in `[machines]` may, since those are the owner's own, unless its `not_here` names the project. Its `checkouts`
    say which runs may go there, and that is something else. A helper gets no commit of anybody, only those of the harness
    itself."""
    if name in load(config, "helpers"):
        own = _own(config)
        return bool(own) and own == content.common(repo)
    row = load(config).get(name)
    if row is None:
        return False
    return permits(exclusions(config, row), content.common(repo))


def permits(shut: tuple[Path, ...], store: Path | None) -> bool:
    """Resolve the exclusions once per machine and Git directories once per checkout."""
    return not shut or (
        store is not None and not any(store.is_relative_to(folder) for folder in shut)
    )


def exclusions(config: paths.HarnessPaths, row: Mapping[str, Any]) -> tuple[Path, ...]:
    """The resolved roots that a peer may not receive, including multi-repository projects."""
    return tuple(host.place(config, item).resolve() for item in row.get(NOT_HERE, ()))


def _own(config: paths.HarnessPaths) -> Path | None:
    """Where the harness itself is developed on this machine, if it is."""
    kept: object = files.read_state(config.state / "checkout.json", default={})
    path = cast(dict[str, Any], kept).get("path") if isinstance(kept, dict) else None
    with suppress(HarnessError):
        return content.common(Path(path)) if isinstance(path, str) else None
    return None


def _listed(config: paths.HarnessPaths, row: Mapping[str, Any], store: Path) -> bool:
    """A folder in `checkouts` is a checkout, or has several in it: a project of many repositories needs one line."""
    listed = [host.place(config, item).resolve() for item in row["checkouts"]]
    # A checkout can be a worktree itself, or keep its store somewhere else. Then only its own name says so.
    own = {(folder / ".git").resolve() for folder in listed}
    return store in own or any(store.is_relative_to(folder) for folder in listed)


def reach(row: Mapping[str, Any]) -> Machine:
    there, shell = (row["python"], row["uv"], row["folder"]), row.get(SHELL, "")
    return Machine((*_SSH, row["ssh"]), *there, shell=shell)


def _alone(lock: IO[str]) -> bool:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def kept(machine: Machine, most: float = 25) -> Machine:
    """The same machine over one connection that stays open for two minutes after its last use. A new one takes 1.7 seconds
    between our machines, and 5 to the one at home.

    A server takes ten at a time over one connection. For the eleventh, and wherever this doesn't work, ssh opens a new one
    by itself. So it is never an error, also not if it isn't open after `most` seconds."""
    until = time.monotonic() + most
    place = Path(f"/run/user/{os.getuid()}")
    if _ALONE not in machine.reach or not place.is_dir():
        return machine
    place /= "harness-ssh"
    name = hashlib.sha256("\0".join(machine.reach).encode()).hexdigest()[:16]
    over = tuple(f"-oControlPath={place / name}" if one == _ALONE else one for one in machine.reach)  # fmt: skip
    at = over.index("--")
    quiet: Mapping[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}  # fmt: skip
    try:
        place.mkdir(mode=0o700, exist_ok=True)
        with (place / f"{name}.lock").open("w") as lock:
            # Somebody else may be opening it.
            while not _alone(lock):
                if time.monotonic() > until:
                    return machine
                time.sleep(0.05)
            left = max(0.1, until - time.monotonic())
            if subprocess.call([*over[:at], "-Ocheck", *over[at:]], timeout=min(5, left), **quiet):  # fmt: skip
                start = ("-oControlMaster=yes", "-oControlPersist=120", "-fN")
                left = max(0.1, until - time.monotonic())
                if subprocess.call([*over[:at], *start, *over[at:]], timeout=min(20, left), **quiet):  # fmt: skip
                    return machine
    except OSError, subprocess.TimeoutExpired:
        return machine
    return replace(machine, reach=over)


def _here(config: paths.HarnessPaths) -> Machine:
    uv = shutil.which("uv") or "uv"
    # Not in the state folder. Our own tests refuse to touch anything there, and so they could not run.
    return Machine(("sh", "-c"), sys.executable, uv, str(config.cache / "trips"))


def _destinations(
    config: paths.HarnessPaths,
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    settings = host.settings(config)
    if "machines" not in settings:
        raise HarnessError("machines_not_set")
    return _tables(settings)


def observers(config: paths.HarnessPaths) -> list[Machine]:
    """Potential room probes only. Permission to send a checkout requires for_checkout on each trip."""
    known, extra = _destinations(config)
    return [
        _here(config),
        *(reach(row) for row in (known | extra).values() if row.get(ANY)),
    ]


def for_checkout(
    config: paths.HarnessPaths, name: str, repo: Path, *, unasked: bool = False
) -> Machine:
    """The machine of this name, if this checkout may go there now. All its worktrees may. `unasked` is with `--on auto`.

    It is known by its folder. The address of a remote is no proof: anyone can change it in a clone. What goes `here`
    does not leave this machine. But without a `[machines]` in the settings nothing goes anywhere, and not here either.
    """
    known, extra = _destinations(config)
    if name == HERE:
        return _here(config)
    row = known.get(name) or extra.get(name)
    if row is None:
        raise HarnessError("machine_unknown")
    if not _listed(config, row, content.common(repo)):
        if name in extra:
            raise HarnessError("machine_unknown")
        raise HarnessError("machine_not_for_this_checkout", detail={"machine": name})
    if unasked and not row.get(ANY):
        raise HarnessError("machine_only_by_name", detail={"machine": name})
    return reach(row)


def unasked(config: paths.HarnessPaths, repo: Path) -> dict[str, Machine]:
    """This machine, and all others to which this checkout may go without being sent there."""
    known, extra = _destinations(config)
    store = content.common(repo)
    found = {HERE: _here(config)}
    for name, row in (known | extra).items():
        if row.get(ANY) and _listed(config, row, store):
            found[name] = reach(row)
    return found


def note(config: paths.HarnessPaths, repo: Path, done: Outcome) -> None:
    """Count how a trip to another machine ended. The reasons say whether runs are lost often enough to do something about it."""
    how = f"{done.outcome}:{done.reason}" if done.reason else done.outcome
    good = done.outcome == "finished"
    telemetry.record(config, repo, current_actor(), "trip", ok=good, rule=how)


def ends(config: paths.HarnessPaths) -> dict[str, int]:
    """How the trips of the last 30 days ended, the most frequent first."""
    with telemetry.open_db(config) as conn:
        if conn is None:
            return {}
        rows = conn.execute(
            "SELECT rule, COUNT(*) FROM events WHERE kind = 'trip' GROUP BY rule ORDER BY 2 DESC, 1"
        ).fetchall()
    return {row[0]: row[1] for row in rows}
