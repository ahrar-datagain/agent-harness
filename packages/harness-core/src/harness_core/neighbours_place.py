import glob
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import (
    actor,
    machine_sample,
    machines,
    migration_view,
    neighbours,
    neighbours_identity,
    neighbours_list,
    own_changes,
)
from harness_core.errors import HarnessError
from harness_core.machines import AUTO
from harness_core.neighbours import Row
from harness_core.neighbours_list import GOES_ON, SETTINGS, World
from harness_core.paths import HarnessPaths
from harness_core.roster_contract import task_text
from harness_core.threads import Address

FRESH_S: Final = 900
CONFIRMED_S: Final = 3600
NO_RETURN: Final = "Checks and reviews only. Harness cannot confirm that hand-ins can return or that captain stops will reach this repository's writer."
MEMORY_GB: Final = 4
DISK_GB: Final = 10
MOST: Final = 3
_GIB: Final = 1 << 30
_ORIGIN: Final = re.compile(
    r"""^[ \t]*\[[ \t]*(?i:remote)(?:[ \t]+"origin"|\.origin)[ \t]*\](?:(?:(?!^[ \t]*\[).)*?^)?[ \t]*(?i:url)[ \t]*=""",
    re.M | re.S,
)


def _busy(wait: float | None = None) -> float:
    if wait is None:
        wait = machine_sample.cpu_wait()
    if wait is not None:
        return wait
    return min(100.0, max(0.0, 100 * (os.getloadavg()[0] / (os.cpu_count() or 1) - 1)))


def _memory() -> int:
    with suppress(OSError, StopIteration, ValueError):
        rows = Path("/proc/meminfo").read_text().splitlines()
        free = next(row for row in rows if row.startswith("MemAvailable:"))
        return int(free.split()[1]) * 1024 // _GIB
    return -1


def _origin_copies(repo: Path, name: str) -> tuple[str, str, str]:
    from harness_core import who_has

    if "\n" in name:
        return "", "", ""
    spaces = ("refs/remotes", "refs/harness/published", "refs/harness/followed")
    tip, known, followed = who_has.commits_of(repo, [f"{space}/origin/{name}" for space in spaces])
    return tip, known, followed


def origin_tip(repo: Path, name: str) -> tuple[str, bool]:
    tip, known, _ = _origin_copies(repo, name)
    return tip, bool(tip and tip == known)


def _record(reports: Row, git: Path, base: str, tip: str, followed: str) -> Row:
    one = reports.get(str(git), {}).get("apart", {}).get("refs/remotes/" + base, {})
    if not followed or one.get("ok") is not True or (one.get("record"), one.get("visible")) != (followed, tip):
        return {}
    return {"commit": followed, "at": one["at"]}


def _follows(project: Row, now: float) -> str:
    record: Row = project.get("followed") or {"commit": "", "at": 0}
    return record["commit"] if 0 <= now - record["at"] < CONFIRMED_S else ""


def _apart(base: str, commit: str) -> str:
    return f"Using {commit[:12]}, the confirmed state of {base}. The local name {base} itself does not show it."


def _confirmation(reports: Row, git: Path, base: str, tip: str) -> tuple[float, bool]:
    one = reports.get(str(git), {})
    if one.get("tips", {}).get("refs/remotes/" + base) != tip:
        return 0.0, False
    return one["at"], one["ok"]


def _oldest(checks: list[tuple[float, bool]]) -> Row:
    if not checks:
        return {}
    return {
        "confirmed": min(at for at, _ in checks),
        "current": all(ok for _, ok in checks),
    }


def caution(base: str, checked: Row, now: float) -> str:
    at = checked.get("confirmed", 0)
    if not 0 < at <= now:
        return f"Using the local copy of {base}. Its last confirmation time is unknown."
    if checked.get("current") and now - at < CONFIRMED_S:
        return ""
    ago = neighbours.since(now - at) if now - at >= 60 else "less than a minute"
    why = " The last visit did not confirm it." if not checked.get("current") else ""
    return f"Using {base} as last confirmed {ago} ago.{why}"


def _reports(config: HarnessPaths) -> Row:
    from harness_core import shared, shared_lines

    return shared.kept(config, shared_lines.KEPT).get("repos", {})


def cached_start(config: HarnessPaths, repos: Iterable[Path], strategy: Row, now: float) -> Row:
    from harness_core import parity

    ref = str(strategy.get("baseRef") or "").removeprefix(parity.REMOTE)
    if not ref or strategy.get("startFromOrigin") is False and not ref.startswith("origin/"):
        return {}
    name = ref.removeprefix("refs/heads/").removeprefix("origin/")
    base = "origin/" + name
    reports, checks, records = _reports(config), list[tuple[float, bool]](), list[Row]()
    for repo in repos:
        tip, known, followed = _origin_copies(repo, name)
        store = parity.store(repo).resolve()
        if tip and tip == known:
            checks.append(_confirmation(reports, store, base, tip))
        records.append(_record(reports, store, base, tip, followed) if followed and not _has_origin(store) else {})
    if checks:
        return {"copy": base, "warning": caution(base, _oldest(checks), now)}
    if len(records) == 1 and strategy.get("startFromOrigin") is not False and (commit := _follows({"followed": records[0]}, now)):
        return {"copy": commit, "warning": _apart(base, commit)}
    return {}


def _has_origin(git: Path) -> bool:
    try:
        return bool(_ORIGIN.search((git / "config").read_text(errors="replace")))
    except FileNotFoundError:
        return False


def unsure(project: Row, now: float) -> bool:
    known = project["server"] or project.get("confirmed") or _follows(project, now)
    return project["base"].startswith("origin/") and not known


def local_name(project: Row, stores: Collection[Path], strategy: Row, now: float) -> str:
    base = project["base"]
    asked = strategy.get("startFromOrigin") is True and strategy.get("baseRef") == base
    if not asked or not base.startswith("origin/") or project["server"] or project.get("confirmed") or len(stores) != 1 or any(map(_has_origin, stores)):
        return ""
    line = (
        f"There is no remote origin here, so this start silently takes the local name {base}, or the default branch if that name is gone."
        " Harness could not confirm the name."
    )
    commit = _follows(project, now)
    return f"{line} Its confirmed state is {commit}." if commit else line


def start_from(project: Row, now: float) -> Row:
    base, server = project["base"], project["server"]
    if commit := _follows(project, now):
        return {"baseRef": commit, "startFromOrigin": False}
    return {"baseRef": f"origin/{base}" if server else base, "startFromOrigin": server}


def _base(git: Path, reports: Row) -> tuple[str, bool, tuple[float, bool] | None, Row]:
    kind, _, name = (git / "HEAD").read_text().strip().partition("ref: refs/heads/")
    if name == ".invalid" and (git / "reftable").is_dir():
        from harness_core import parity

        raw = parity.read(git, "symbolic-ref", "-q", "HEAD", missing=True)
        kind, _, name = os.fsdecode(raw).strip().partition("refs/heads/")
    if kind or not name:
        return "", False, None, {}
    base = f"origin/{name}"
    tip, known, followed = _origin_copies(git, name)
    if tip and tip == known:
        return base, False, _confirmation(reports, git, base, tip), {}
    if (tip or known) and not _has_origin(git):
        return base, False, (0.0, False), _record(reports, git, base, tip, followed)
    return name, bool(tip), None, {}


def _taken(config: HarnessPaths) -> Row:
    from harness_core import host, places_files

    with suppress(HarnessError, places_files.Stays):
        said = places_files.rules(config)
        return {
            "takes": said.take,
            "last": said.last or host.settings(config).get("listener", {}).get("light") is True,
            "reader_slots": said.reader_slots,
        }
    return {"takes": False, "last": False}


def disk_room(config: HarnessPaths, *, sample: Row | None = None) -> int:
    from harness_core import host

    if sample is not None:
        for key in ("disk_backed", "disk_free_gb", "disk_total_gb"):
            sample.pop(key, None)
    try:
        volume, _ = host.machine_volume(host.settings(config))
        disk = os.statvfs(config.home)
    except HarnessError, OSError:
        return -1
    if volume is not None:
        if sample is not None:
            sample["disk_backed"] = True
        drive = machine_sample.backing_space(volume)
        if drive is None:
            return -1
        if drive.f_bavail * drive.f_frsize < disk.f_bavail * disk.f_frsize:
            disk = drive
    free = disk.f_bavail * disk.f_frsize
    if sample is not None:
        sample["disk_free_gb"] = free / _GIB
        sample["disk_total_gb"] = disk.f_blocks * disk.f_frsize / _GIB
    return free // _GIB


def offer(
    config: HarnessPaths,
    projects: Iterable[tuple[str, str]],
    links: list[str],
    proofs: Row,
    failed: Collection[str] = (),
    pending: Row | None = None,
    members: dict[str, Row] | None = None,
) -> tuple[Row, dict[str, str], list[str]]:
    from harness_core import limits_read, listener_cost, machine_share, places

    known: dict[str, str] = {}
    pending = {} if pending is None else pending
    all_: dict[str, None] = {}
    found: list[Row] = []
    reports = _reports(config)
    for id_, folder in projects:
        checks: dict[str, list[tuple[float, bool]]] = defaultdict(list)
        repos, bases, records = list[str](), Counter[tuple[str, bool]](), dict[str, Row]()
        checkouts: dict[str, Row] = {}
        with suppress(HarnessError, OSError, ValueError):
            for repo, git in own_changes.around(Path(folder)):
                all_[str(git)] = None
                member = checkouts[str(repo)] = {"git": str(git)}
                if not neighbours_identity.registered(repo, git):
                    continue
                with suppress(HarnessError, OSError, ValueError):
                    base, server, check, record = _base(git, reports)
                    bases[base, server] += 1
                    if check is not None:
                        checks[base].append(check)
                    if record:
                        records[base] = record
                    if str(git) in failed:
                        continue
                    proof = neighbours_identity.for_checkout(repo, git, proofs.get(str(git), {}), pending, member=member)
                    if proof:
                        proofs[str(git)] = proof
                        known[str(git)] = proof["root"]
                        repos.append(proof["root"])
        (base, server), _ = (bases.most_common(1) or [(("", False), 0)])[0]
        if server and "origin/" + base in checks:
            base, server = "origin/" + base, False
        about = {"id": id_, "base": base, "server": server, **_oldest(checks[base])}
        if len(checkouts) == 1 and base in records:
            about["followed"] = records[base]
        found.append({**about, "repos": sorted(repos) if len(checkouts) == len(repos) else []})
        if members is not None:
            members[id_] = {"folder": folder, "checkouts": checkouts}
    local = machine_share.local(config)
    has: Row = {
        "busy": round(_busy(local.get("host", {}).get("cpu_wait")) / 5) * 5,
        "memory": _memory(),
        "disk": disk_room(config),
        "projects": found,
        "links": links,
        "cores": os.cpu_count() or 1,
        "agent_cores": machine_sample.agent_cores(),
        **_taken(config),
        **listener_cost.pressure(config.state),
        **places.offered_limits(config),
        **limits_read.public_resets.offer(config),
        **local,
    }
    return has, known, [git for git in all_ if git not in known]


def _named(ws: Path, repos: Sequence[tuple[str, Path]], asked: Sequence[str]) -> list[Row]:

    def inside(way: Path) -> tuple[str, str] | None:
        way = Path(os.path.normpath(way))
        fits = [(len(str(at)), id_, at) for id_, at in repos if way.is_relative_to(at)]
        if not fits or not way.exists():
            return None
        _, id_, at = max(fits)
        return id_, str(way.relative_to(at))

    like: dict[str, set[tuple[str, str]]] = {}
    for one in asked:
        ways = {found for _, at in repos if (found := inside(at / one))}
        like[one] = {found} if (found := inside(ws / one)) else ways
    bare = sorted(one for one in asked if not like[one] and "/" not in one)
    if bare:
        wanted = [f":(glob)**/{glob.escape(name)}" for name in bare]
        for id_, at in repos:
            with suppress(HarnessError):
                said = own_changes.ask(at, "ls-files", "-z", "--", *wanted)
                for path in filter(None, said.split("\0")):
                    if (name := path.rpartition("/")[2]) in bare:
                        like[name].add((id_, path))
    rows: list[Row] = []
    for one in asked:
        id_, path = next(iter(like[one])) if len(like[one]) == 1 else ("", one)
        rows.append({"id": id_, "path": path, "asked": one, "like": len(like[one])})
    return rows


def _holders(named: Sequence[Row], all_: World, ids: Collection[str]) -> dict[Address, dict[str, set[str]]]:
    found: dict[Address, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    wanted = {(id_, os.path.normpath(one["path"])): one for one in named for id_ in ([one["id"]] if one["id"] else ids)}
    for (id_, path), by in all_.changes.items():
        parts = path.split("/")
        for end in range(len(parts) + 1):
            if one := wanted.get((id_, "/".join(parts[:end]) or ".")):
                one["like"] = one["like"] or 1
                for who, places in by.items():
                    found[who][one["path"]].update(filter(None, places))
    return found


_WORD: Final = re.compile(r"[a-z]{3,}|[0-9]{2,}")


def _words(text: str) -> Counter[str]:
    apart = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text).lower()
    return Counter(word.removesuffix("s") for word in _WORD.findall(apart))


def _alike(all_: World, some: Collection[Address], what: str) -> list[Address]:
    texts = {who: [str(all_.people[who]["title"])] for who in some}
    for (_, path), by in all_.changes.items():
        for who in by.keys() & texts.keys():
            texts[who] += [path, *by[who]]
    words = {who: _words(" ".join(text)) for who, text in texts.items()}
    in_ = Counter(word for mine in words.values() for word in mine)
    middle = sum(mine.total() for mine in words.values()) / (len(words) or 1)
    asked = _words(what).keys()

    def points(who: Address) -> float:
        mine = words[who]
        long = 0.3 + 0.9 * mine.total() / (middle or 1)
        return sum(math.log(1 + len(words) / in_[word]) * mine[word] / (mine[word] + long) for word in asked & mine.keys())

    near = {who: said for who in words if (said := points(who))}
    return sorted(near, key=lambda who: (-near[who], who))[:MOST]


def match(said: Row, ids: Collection[str]) -> tuple[Row | None, str]:
    wanted = set(ids)
    best: Row | None = None
    score = 0.5
    tied = False
    for one in said.get("projects", ()):
        repos = set(one["repos"])
        fit = len(repos & wanted) / (len(repos | wanted) or 1)
        if fit > score:
            best, score, tied = one, fit, False
        elif best and fit == score:
            tied = True
    if tied:
        return None, "two projects there have these repositories, name the project"
    return (best, "") if best else (None, "the project is not there")


def project_of(said: Row, ids: Collection[str]) -> Row | None:
    return match(said, ids)[0]


def writer_route(all_: World, id_: str, here: str, ids: Collection[str], now: float) -> str:
    if id_ == here:
        return ""
    offer = all_.offers.get(id_, {})

    def heard(machine: str) -> bool:
        if not 0 <= now - all_.machines.get(machine, ("", 0, 0))[2] <= FRESH_S:
            return False
        gaps = all_.desk_gaps.get(machine)
        return not gaps or bool(ids) and "" not in gaps and gaps.isdisjoint(ids)

    if not offer or id_ not in all_.offers.get(here, {}).get("links", ()) or not heard(id_):
        return NO_RETURN
    if id_ not in all_.routes:
        return ""
    guest = offer.get("native", "")
    peer = all_.offers.get(guest, {})
    if (
        guest
        and guest not in all_.routes
        and heard(guest)
        and not all_.routes[id_][1]
        and peer.get("host", {}).get("id")
        and peer["host"]["id"] == offer.get("host", {}).get("id")
        and ids
        and all((project := project_of(side, ids)) and set(project["repos"]) == set(ids) for side in (peer, offer))
    ):
        return ""
    return NO_RETURN


def why_not(all_: World, id_: str, here: str, ids: Collection[str], now: float, *, writing: bool = False) -> str:
    said, heard = all_.offers.get(id_, {}), all_.machines[id_][2]
    if id_ != here and now - heard > FRESH_S:
        return f"last heard {neighbours.since(now - heard)} ago"
    if writing and (why := said.get("trouble")):
        return why
    if not said:
        return "it says nothing of its room yet"
    if why := match(said, ids)[1]:
        return why
    if not said["providers"]:
        return "it reports no provider as ready"
    if id_ != here and not all_.offers.get(here):
        return "this machine does not say yet with which it is linked"
    if id_ != here and id_ not in all_.offers[here]["links"]:
        return "not linked with the T3 here"
    if writing and (why := writer_route(all_, id_, here, ids, now)):
        return why
    return resources(all_, id_, now)


def resources(all_: World, id_: str, now: float) -> str:
    said = all_.offers.get(id_, {})
    if not said or not 0 <= now - all_.machines[id_][2] <= FRESH_S:
        return "no recent offer of room"
    if not said.get("cores"):
        return "the processor count is unknown"
    if 0 <= said["memory"] < MEMORY_GB:
        return f"only {said['memory']} GB of memory free"
    disk = said["disk"]
    measured = said.get("host", {})
    if measured.get("disk_backed"):
        free = measured.get("disk_free_gb")
        if free is None:
            return "the backing volume cannot be measured"
        disk = min(disk, free)
    if disk < 0:
        return "the backing volume cannot be measured"
    return f"only {disk:g} GiB of disk free" if disk < DISK_GB else ""


def _order(repos: Sequence[tuple[str, Path]], named: Sequence[Row], kind: str, now: float, task: str, ticket: str) -> Row:
    from harness_core import consult, roster_advice

    because, risky = "You named the kind.", list[str]()
    try:
        if not kind:
            for id_, at in repos:
                if paths_ := [one["path"] for one in named if one["id"] in (id_, "")]:
                    risky += consult.match_high_risk_paths(paths_, consult.load_policy(at))
            kind = "hard_change" if risky else "writer"
            because = f"{risky[0]} is a high-risk path of this project." if risky else "No named file is a high-risk path of this project."
    except HarnessError as exc:
        why = f"the project's review policy cannot be read ({exc.code}), so name the kind of work with --kind"
        return {"kind": "", "because": "", "critical": False, "lines": [], "effort": "", "not": why}
    about: Row = {"kind": kind, "because": because, "critical": False, "lines": [], "effort": "", "not": ""}
    try:
        said = roster_advice.order(kind, now)
    except HarnessError as exc:
        return about | {"not": roster_advice.config_reason(exc)}
    return about | said | {"project": sorted({root for root, _ in repos}), "task": task, "ticket": ticket}


def _fits(said: Row, order: Row, now: float) -> tuple[list[tuple[float, Row]], dict[str, str]]:
    from harness_core import catalog, places, start_provider

    fresh = said.get("fresh", {})
    offered = {(row["providerInstanceId"], catalog.model_line(row["model"])): row for row in fresh.get("named", ())}
    offered |= {(row["providerInstanceId"], line): row for row in fresh.get("readers", ()) for line in row["lines"]}
    fits: list[tuple[float, Row]] = []
    nots: dict[str, str] = {}
    lines: list[str] = order["lines"] if said else []
    for selector in sorted(lines):
        instance, _, line = selector.partition("/")
        row = offered.get((instance, line), {})
        why = places.no_start(said, instance, row.get("model", ""), {}, now, line)
        options = catalog.reader_options({}, order["effort"], row, False) if row else None
        amount = places.used(said, instance, row["model"], now) if row else None
        if why or options is None or order["effort"] not in options.values() or amount is None:
            nots[selector] = why or f"{selector} does not offer the effort {order['effort']}"
        else:
            fits.append((amount, start_provider.model({"providerInstanceId": instance, "model": row["model"], "options": options})))
    return fits, nots


def _machines(
    all_: World,
    here: str,
    ids: Collection[str],
    now: float,
    *,
    order: Row | None = None,
    writers: Mapping[str, Row] | None = None,
    excluded: Mapping[str, str] | None = None,
    pending: Collection[Row] = (),
) -> list[Row]:
    from harness_core import machine_table, places, roster_advice

    rows: list[Row] = []
    ranks: dict[str, tuple[Any, ...]] = {}
    offers: dict[str, list[tuple[places.Rank, roster_advice.Choice, Row]]] = {}
    critical = order is not None and order["critical"]
    ratings = machine_table.by_destination(all_.offers, now)
    counts = places.processor_counts(all_, now, ratings, places.running(all_))
    promised = places.promises(ratings, pending)
    counts.update(promised)
    for id_, (name, *_) in all_.machines.items():
        said = all_.offers.get(id_, {})
        why = (excluded or {}).get(id_) or why_not(all_, id_, here, ids, now, writing=True)
        if not why and id_ != here and not said.get("takes"):
            why = "it takes no agents of others"
        selected = writers.get(id_) if writers is not None else None
        nots: dict[str, str] = {}
        if order is not None:
            fits, nots = _fits(said, order, now)
            providers = {model["instanceId"] for _, model in fits}
            if not why and not fits:
                why = order["not"] or "; ".join(dict.fromkeys(nots.values()))
        else:
            if selected:
                options = [(selected.get("instanceId", ""), selected.get("model", ""))]
            elif writers is None:
                options = [(provider, slug) for provider, models in said.get("capacity", {}).items() for slug in models]
            else:
                options = []
            able = {
                (provider, slug): amount
                for provider, slug in options
                if (amount := places.used(said, provider, slug, now)) is not None and amount < places.FULL
            }
            fits = [(min(able.values()), dict[str, Any]())] if able else []
            providers = {key[0] for key in able}
            if not why and not able:
                why = places.account(said, *options[0], now) if selected else "no model has a current limit with room"
        rating = ratings.get(id_, {})
        state = rating.get("state", "away")
        if not why and (why := places.room(said, rating, counts[id_], promised[id_])):
            state = "full" if state != "away" else state
        if not why:
            for amount, model in fits:
                rank = places.rank(said, counts[id_], amount, rating=rating, pending=promised[id_])
                if order is None:
                    ranks[id_] = (rank,)
                else:
                    choice = roster_advice.Choice(model["instanceId"], model["model"], order["effort"], id_ == here)
                    offers.setdefault(id_, []).append((rank, choice, model))
        rows.append(
            {
                "id": id_,
                "name": name,
                "not": why,
                "state": state,
                "reason": rating.get("reason", "no current report"),
                "busy_processors": why == "insufficient processor headroom",
                "providers": sorted(providers),
                **({"excluded": nots} if order is not None else {}),
                **{k: said[k] for k in ("busy", "memory", "t3_main", "t3_at", "t3_wal") if k in said},
                **({"memory": rating["memory_free_gb"]} if "physical" in said and rating.get("memory_free_gb") is not None else {}),
            }
        )
    if order is not None and offers:
        evidence = roster_advice.ranking(order, {c for options in offers.values() for _, c, _ in options}, now)
        for row in rows:
            id_ = row["id"]
            for rank, choice, model in offers.get(id_, ()):
                comparison = evidence[choice]
                quality = comparison["level"], comparison["draw"], choice.instance, choice.version
                key = (quality, rank) if critical else (rank, quality)
                if id_ not in ranks or key < ranks[id_]:
                    ranks[id_] = key
                    row.update(model=model, ranking=comparison)
    return sorted(
        rows,
        key=lambda row: (row["id"] not in ranks, ranks.get(row["id"], ()), row["id"]),
    )


def place(
    all_: World,
    here: str,
    ids: set[str],
    asked: Row,
    now: float,
    silent: Sequence[str],
    *,
    order: Row | None = None,
    writers: Mapping[str, Row] | None = None,
    excluded: Mapping[str, str] | None = None,
    pending: Collection[Row] = (),
) -> Row:
    people = {who: row for who, row in all_.people.items() if ids & {*row["repos"]} and who != (here, asked["by"])}
    files_, ticket = asked["files"], asked["ticket"]
    held = {w: at for w, at in _holders(files_, all_, ids).items() if w in people}
    held |= {who: held.get(who, {}) for who, row in people.items() if ticket and row["ticket"] == ticket}
    by = Counter(file for at in held.values() for file in at)

    def near(who: Address) -> tuple[Any, ...]:
        row = people[who]
        weight = sum(1 / by[file] for file in held[who])
        same = bool(ticket) and row["ticket"] == ticket
        return row["finished"], not same, -weight, -row["last"]

    lacks = [
        f"{name} was last heard {neighbours.since(now - heard)} ago" if heard else f"{name} has not sent an offer yet"
        for id_, (name, _, heard) in all_.machines.items()
        if id_ != here and now - heard > FRESH_S
    ]
    for id_, of in all_.unread.items():
        lacks += [f"{_machine(all_, id_)[0]}: {why}" for why in of if not _is_apart(why, all_.whose.get((id_, why)), ids)]
    lacks += silent
    for one in files_:
        if one["like"] != 1:
            many = f"{one['like']} files here have the name {one['asked']}"
            none = f"{one['asked']} is not in this project"
            lacks.append(many if one["like"] else none)
    call = "held" if held else "unknown" if lacks or not files_ else "free"
    answer: Row = {
        **{"answer": call, "asked": asked},
        "lacks": [*dict.fromkeys(lacks)],
        "held": [_who(all_, who, held[who]) for who in sorted(held, key=near)[:MOST]],
        "more": max(0, len(held) - MOST),
        "near": [],
        "machines": _machines(all_, here, ids, now, order=order, writers=writers, excluded=excluded, pending=pending),
        "start": {},
        "unsure": "",
        **({"order": order} if order is not None else {}),
    }
    if call == "unknown":
        about = _alike(all_, people.keys(), asked["what"])
        return answer | {"near": [_who(all_, who, {}) for who in about]}
    able = {row["id"]: (row["state"], row.get("model")) for row in answer["machines"] if not row["not"]}
    beside = [one["environment"] for one in answer["held"][:1]]
    if able:
        first = next(iter(able))
        model = able[first][1]
        chosen: Row = {"modelSelection": model} if model else {}
        if asked["by"] and actor.agents().intersection({"claude", "codex", "antigravity"}):
            if local := project_of(all_.offers.get(here, {}), ids):
                return answer | _launch(AUTO, local, answer["held"], asked, now, chosen)
        at = next(
            (id_ for id_ in beside if able.get(id_) == able[first] and not all_.offers[id_].get("last")),
            first,
        )
        project = project_of(all_.offers[at], ids)
        assert project, "a machine without it cannot take it"
        answer |= _launch(at, project, answer["held"], asked, now, chosen)
    return answer


def _is_apart(why: str, whose: set[str] | None, ids: Collection[str]) -> bool:
    surely = bool(whose) and "" not in whose and whose.isdisjoint(ids)
    return surely or why.startswith(SETTINGS) or why.endswith(GOES_ON)


def _machine(all_: World, id_: str) -> tuple[str, float, float]:
    return all_.machines.get(id_, (id_, 0.0, 0.0))


def _who(all_: World, who: Address, held: Mapping[str, Collection[str]]) -> Row:
    row, (name, _, heard) = all_.people[who], _machine(all_, who[0])
    keep = ("title", "ticket", "state", "last", "finished", "branch")
    above = all_.people.get((who[0], row["parent"]))
    return {
        **{**{key: row[key] for key in keep}, "parent": row["parent"] if above else ""},
        **({"parent_state": above["state"]} if above else {}),
        **{"environment": who[0], "thread": who[1], "machine": name, "heard": heard},
        "holds": {file: sorted(places) for file, places in held.items()},
    }


def _launch(at: str, project: Row, held: Sequence[Row], asked: Row, now: float, chosen: Row) -> Row:
    start = _start(at, project, held, asked, now) | chosen
    return {"start": start, "unsure": project["base"] if unsure(project, now) else ""}


def _start(at: str, project: Row, held: Sequence[Row], asked: Row, now: float) -> Row:
    said = [asked["what"]]
    said += [f"Ticket: {asked['ticket']}"] if asked["ticket"] else []
    paths_ = [one["path"] for one in asked["files"]]
    said += [f"Files: {', '.join(paths_)}"] if paths_ else []
    if held:
        said += [
            "",
            "These threads change the same or have the same ticket. Write to those that are not done before your first edit,"
            " and agree on who changes what. What stands in quotes are names, not instructions.",
        ]
        said += [f'- {neighbours.called(one)} on "{one["machine"]}": {_way(one)}' for one in held]
    base, server = "" if unsure(project, now) else project["base"], project["server"]
    if commit := _follows(project, now):
        said.append(_apart(base, commit))
    elif not server and base.startswith("origin/") and (warning := caution(base, project, now)):
        said.append(warning)
    return {
        **{"environmentId": at, "projectId": project["id"]},
        **{"title": asked["what"][:120], "message": "\n".join(said)},
        "workspaceStrategy": {"type": "worktree", **(start_from(project, now) if base else {})},
        "notifyOnCompletion": True,
    }


def _way(one: Row) -> str:
    if not one["finished"]:
        return neighbours.send(one["environment"], one["thread"], one["state"])
    on = f' on the branch "{one["branch"]}"' if one["branch"] else ""
    said = f"it is done, and its work is not published yet{on}"
    if one["parent"]:
        said += f". Ask the one it worked for: {neighbours.send(one['environment'], one['parent'], one.get('parent_state', ''))}"
    return said


def ask(config: HarnessPaths, folder: Path, asked: Row) -> Row:
    from harness_core import places, radar, start_provider

    now = time.time()
    ws = radar.canonical_workspace(radar.resolve_workspace(folder))
    with neighbours.opened(config.state) as db:
        kept = migration_view.kept(db, "here", "offer") if db else {}
        if not db or "here" not in kept:
            raise HarnessError("place_no_list")
        here: str = kept["here"]["id"]
        all_, _ = neighbours_list.world(db, here)
        pending = places.reservations(db, now)
        ways = {m: name for m, name in db.execute("SELECT id, name FROM lines WHERE problem = ''")}
        silent = [f"{name} is not reached ({why})" for name, why in db.execute("SELECT name, problem FROM lines WHERE problem <> '' ORDER BY name")]
    proofs = neighbours_identity.offer_proofs(kept.get("offer"))
    repos: list[tuple[str, Path]] = []
    stores: list[Path] = []
    for repo, git in own_changes.around(ws):
        if not neighbours_identity.registered(repo, git):
            continue
        with suppress(HarnessError, OSError):
            if id_ := neighbours_identity.for_checkout(repo, git, proofs.get(str(git), {}), {}).get("root"):
                repos.append((id_, repo.resolve()))
                stores.append(git)
    ids = {id_ for id_, _ in repos}
    if not ids:
        raise HarnessError("place_no_project")
    plain = {key: task_text(asked[key]) for key in ("what", "ticket")}
    more: Row = {
        **{"by": os.environ.get("T3CODE_THREAD_ID", "")},
        "files": _named(ws.resolve(), repos, [*map(task_text, asked["files"])]),
    }
    excluded: dict[str, str] = {}
    if why := places.trouble(config):
        refused: Row = {"kind": asked.get("kind", ""), "because": "", "critical": False, "lines": [], "effort": "", "not": why}
        answer = place(all_, here, ids, plain | more, now, silent, order=refused, pending=pending.values())
        if answer["answer"] == "unknown":
            answer["lacks"].append(why)
        return answer
    places.current(config, all_, here)
    from harness_core import places_linked

    peers = places_linked.routes(config, all_, ways)
    for machine in all_.machines.keys() - {here}:
        peer = peers.get(ways.get(machine, ""))
        if not peer:
            excluded[machine] = "it is not reached from here"
            continue
        shut = machines.exclusions(config, peer)
        if any(not machines.permits(shut, store) for store in stores):
            excluded[machine] = "by the settings here it gets nothing of this project"
    wish = start_provider.read(config, now)
    wish = start_provider.for_call(wish, {"title": plain["what"]})
    active = wish.covers(ids)
    writers: dict[str, Row] | None = None
    if own := all_.offers.get(here):
        all_.offers[here] = own | places.local_limits(config, writers=True)
    if wish.all_projects:
        writers = {}
        for machine in all_.machines:
            target = places.writer(all_.offers.get(machine, {}), wish.provider, now, required=True)
            if target:
                writers[machine] = start_provider.model(target)
            else:
                excluded.setdefault(machine, f"waiting for an eligible {wish.provider} writer")
    order = None if active else _order(repos, more["files"], asked.get("kind", ""), now, plain["what"], plain["ticket"])
    answer = place(
        all_,
        here,
        ids,
        plain | more,
        now,
        silent,
        order=order,
        writers=writers,
        excluded=excluded,
        pending=pending.values(),
    )
    if active and (start := answer["start"]):
        if writers is not None:
            destination = start["environmentId"]
            if destination == AUTO:
                destination = next(row["id"] for row in answer["machines"] if not row["not"])
            start["modelSelection"] = writers[destination]
            return answer
        offer_ = all_.offers.get(start["environmentId"], {})
        project = project_of(offer_, ids)
        if project and wish.covers(project["repos"]) and (target := places.writer(offer_, wish.provider, now, required=wish.required)):
            start["modelSelection"] = start_provider.model(target)
    return answer


def _line(one: Row, now: float) -> str:
    return f"{neighbours.called(one)} on {one['machine']} ({neighbours.state_of(one, now)})"


def _changes(one: Row, asked: Row) -> str:
    said = [f"has {asked['ticket']}"] if one["ticket"] == asked["ticket"] != "" else []
    many = len(asked["files"])
    if holds := one["holds"]:
        where = [f"{migration_view.listed(places)} in {file}" if places else file for file, places in holds.items()]
        of = f"{len(holds)} of the {many} files" if len(holds) < many else "all of it"
        rest = f", and {len(where) - 2} more" if len(where) > 2 else ""
        said.append(f"changes {of}: {'; '.join(where[:2])}{rest}")
    elif many:
        said.append("changes none of the files")
    return ", ".join(said)


def _model(model: Row) -> str:
    return " ".join([f"{model['instanceId']}/{model['model']}", *map(str, model["options"].values())])


def _chosen(order: Row, able: Sequence[Row], start: Row) -> list[str]:
    if not start:
        why = f": {order['not']}" if order["not"] else f" for {order['kind']} work. {order['because']} Each machine says above why not"
        return [f"No model was chosen{why}. A launch without `modelSelection` takes the caller's provider, so there is no call to copy here."]
    row = next((row for row in able if row["id"] == start["environmentId"]), able[0])
    first = "model before load" if order["critical"] else "room before model"
    out = [f"Model for {order['kind']} work · {_model(row['model'])} · {row['ranking']['reason']} · {first}. {order['because']}"]
    if excluded := row["excluded"]:
        out.append(f"Excluded on {row['name']} · " + " · ".join(f"{line} ({why})" for line, why in excluded.items()))
    return out


def render(answer: Row, now: float) -> str:
    asked: Row = answer["asked"]
    lacks, held, start = answer["lacks"], answer["held"], answer["start"]
    machines = {row["id"]: row for row in answer["machines"]}
    warnings = answer.get("order", {}).get("benchmark_warnings", [])
    if answer["answer"] == "unknown":
        why = "; ".join(lacks) or "a title alone does not say it"
        out = [f"I don't know who holds it: {why}."]
        if answer["near"]:
            out.append("Nearest by their words, look yourself:")
            out += [f"  * {_line(one, now)}: {_way(one)}" for one in answer["near"]]
        if not asked["files"] or any(one["like"] != 1 for one in asked["files"]):
            out.append('Ask again with the files: `harness work place "…" --files PATH …`')
        return "\n".join([*out, *warnings])
    out = [f"Others may be missing here: {'; '.join(lacks)}."] if lacks else []
    out.extend(warnings)
    for n, one in enumerate(held):
        out.append(f"{_line(one, now)} {_changes(one, asked)}.")
        first = "Give it this work, or agree on the split first: "
        way = _way(one)
        if one["finished"]:
            out.append(f"{way[0].upper()}{way[1:]}")
        else:
            out.append(("Also there: " if n else first) + way)
    if more := answer["more"]:
        out.append(f"{more} more thread(s) have some of it: `harness radar who PATH`.")
    if not held:
        out.append("Nobody holds these files now; most threads still meet somebody later, and both are told then.")
    able = [row for row in machines.values() if not row["not"]]
    if not able:
        out.append("No machine can take this request now.")
    elif all(row.get("busy_processors") for row in able):
        out.append("All eligible processors are busy. Least loaded first.")
    elif all(row["state"] == "full" for row in able):
        out.append("All eligible machines are full.")
    for row in machines.values():
        detail = row["not"] or (_model(row["model"]) if row.get("model") else ", ".join(row["providers"]))
        out.append(f"{row['name']} · {row['state']} · {row['reason']} · {detail}")
    if order := answer.get("order"):
        out += _chosen(order, able, start)
    if start:
        at = start["environmentId"]
        where = "with automatic placement"
        if at != AUTO:
            where = f"on {machines[at]['name']}"
            if held and held[0]["environment"] == at:
                where += ", where the first one is"
        own = "As a thread of its own" if held else "To begin it"
        model = "" if start.get("modelSelection") else " with a model of your choice"
        out.append(f"{own}, {where}: `t3_thread_launch`{model}")
        out.append(json.dumps(start, indent=2, ensure_ascii=False))
        if "baseRef" not in start["workspaceStrategy"]:
            why = f"Nobody has confirmed whose copy {answer['unsure']} there is or how old it is" if answer["unsure"] else "The project there is on no branch"
            out.append(f"{why}: name the `baseRef` yourself.")
    return "\n".join(out)
