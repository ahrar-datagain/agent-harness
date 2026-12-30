import json
import os
import subprocess
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    host,
    linked_places,
    machine_sample,
    machine_table,
    machines,
    migration_view,
    neighbours,
    neighbours_identity,
    neighbours_list,
    paths,
    threads,
)
from harness_core.neighbours import Row
from harness_core.places_files import Stays

_PROBE: Final = 'exec "$HOME/.local/bin/harness" neighbours --offer'
_ERRORS: Final = (*neighbours.broken(), subprocess.SubprocessError, Stays, LookupError, TypeError)


def native_models(config: paths.HarnessPaths) -> Row:
    from harness_core import places_native

    if "microsoft" in os.uname().release.lower():
        volume, _ = host.machine_volume(host.settings(config))
        if volume and volume.is_mount() and config.home.name:
            return places_native.models(volume / "Users" / config.home.name / ".t3", time.time())
    return {}


def constrained(offer: Row, physical: object, now: float) -> Row:
    incoming = machine_table.physical(physical, now)
    if not incoming:
        raise Stays("no verified host measurements")
    if machine_table.physical(offer.get("physical"), now).get("at", 0) > incoming["at"]:
        return offer
    return offer | {"physical": physical}


def answer(config: paths.HarnessPaths) -> Row:
    from harness_core import places

    with neighbours.opened(config.state) as db:
        if db is None:
            return {}
        here = threads.machine()
        world = neighbours_list.placement(db, connected=False)
    if here not in world.offers:
        return {}
    places.current(config, world, here)
    offer = world.offers[here] | places.local_limits(config, writers=True)
    now = time.time()
    for (provider, model), (at, reset) in offer.pop("limits", {}).items():
        windows = offer["capacity"].get(provider, {}).get(model)
        if windows is not None and 0 < at <= now < reset and at >= offer["read"].get(provider, 0):
            windows.append([100, reset])
    offer.pop("activity", None)
    offer.pop("helpers", None)
    offer["links"] = []
    offer["agent_cores"] = machine_sample.agent_cores()
    offer["projects"] = [{"id": p["id"], "repos": p["repos"], "base": "", "server": False} for p in offer.get("projects", ()) if p.get("repos")]
    return {
        "id": here,
        "at": now,
        "offer": offer,
        "running": places.running(world)[here],
        "readers": places.running(world, readers=True)[here],
        "native": native_models(config),
    }


def _probe(row: Mapping[str, Any]) -> Row:
    way = machines.reach(row)
    proc = subprocess.run(
        [*way.reach, way.shell or _PROBE],
        input=(_PROBE + "\n").encode() if way.shell else b"",
        capture_output=True,
        check=True,
        timeout=12,
    )
    if len(proc.stdout) > neighbours_list.LARGEST:
        raise ValueError("placement offer too large")
    return json.loads(proc.stdout)


def _limited(name: str, address: str = "", windows: bool = False) -> Row:
    if not machines.NAME.fullmatch(name):
        raise Stays("no verified host name")
    row: Row = {"ssh": name, "python": "", "uv": "", "folder": "", "checkouts": [], "limited": True, "discovered": True}
    if address:
        row["address"] = address
        if windows:
            row["shell"] = "wsl.exe -- bash -ls"
    return row


def _allowed(config: paths.HarnessPaths, peer: Mapping[str, Any], stores: Mapping[str, str]) -> dict[str, str]:
    from harness_core import desk

    roots = {folder for name in peer["checkouts"] for folder in [host.place(config, name).resolve()]}
    shut = machines.exclusions(config, peer)
    return {
        repo: path.parent.name
        for store, repo in stores.items()
        if (path := Path(store)).is_absolute()
        and machines.permits(shut, path)
        and (repo == desk.HARNESS[1] or any(path.is_relative_to(root) for root in roots))
    }


def _receive(config: paths.HarnessPaths, name: str, row: Mapping[str, Any], links: Mapping[str, linked_places.Link], stores: Mapping[str, str]) -> Row:
    result = _probe(row)
    allowed = _allowed(config, row, stores)
    native = row.get("shell") and result.get("native")
    found: Row = {}
    if not native or row.get("discovered"):
        found = _report(name, row, result, links, allowed, native=False)
        if not found:
            return {}
    if native:
        with suppress(*_ERRORS):
            found.update(_report(name, row, result, links, allowed, native=True))
    return found


def _report(name: str, row: Mapping[str, Any], result: Row, links: Mapping[str, linked_places.Link], allowed: Mapping[str, str], *, native: bool) -> Row:
    from harness_core import places_native

    target = result["native"]["environmentId"] if native else result["id"]
    if not (link := links.get(target)) or link.access != "full-access":
        return {}
    if row.get("discovered"):
        address = row.get("address")
        matches = address in link.addresses if address else link.host == name
        if not link.host or not matches or link.windows != bool(row.get("shell")):
            return {}
    info = result["offer"]
    physical: list[float] = []
    if native:
        if result["id"] == target or not allowed:
            return {}
        projects, physical = places_native.projects(machines.reach(row), target, allowed, timeout=12)
        info = info | result["native"] | {"projects": projects}
    else:
        info = info | {"projects": [p for p in info["projects"] if p["repos"] and allowed.keys() >= set(p["repos"])]}
    now = time.time()
    offer = neighbours_list.received_offer(info, now - result["at"])
    if not offer or not offer.get("host", {}).get("id") or not 0 <= now - offer["host"].get("at", 0) < machine_sample.STALE:
        return {}
    if native:
        offer = constrained(offer, physical, now)
        offer["running"], offer["readers"] = offer["physical"][2], 0
        offer["native"] = result["id"]
    else:
        offer["running"] = max(0, int(result["running"]))
        offer["readers"] = max(0, int(result["readers"]))
    if row.get("shell") and row.get("discovered"):
        offer["via_wsl"] = True
    return {target: {"offer": offer, "name": name, "at": now, "auto": bool(row.get("discovered")), "route": neighbours_list.digest(row)}}


def refresh(config: paths.HarnessPaths) -> None:
    links = linked_places.current()
    with neighbours.opened(config.state) as db:
        if db is None:
            return
        stores = neighbours_identity.kept(db, "offer").get("offer", {}).get("ids", {})
        normal = {row[0] for row in db.execute("SELECT id FROM lines WHERE problem = ''")}
    peers = machines.load(config)
    extra = machines.only_helpers(config)
    registered = {r["ssh"].rpartition("@")[2] for r in (*peers.values(), *extra.values())}
    known_hosts = {links[key].host for key in normal if key in links}
    missing = {key for key in links.keys() - normal if links[key].access == "full-access"}
    candidates = {name: row for name, row in peers.items() if row.get("shell") and missing}
    if missing:
        candidates.update(extra)
    aliases = linked_places.aliases(config.home) if missing else {}
    by_address: dict[str, set[str]] = {}
    for name, address in aliases.items():
        by_address.setdefault(address, set()).add(name)
    reserved = known_hosts | registered | peers.keys() | extra.keys()
    for key in missing:
        link = links[key]
        if not machines.NAME.fullmatch(link.host) or link.host in reserved:
            continue
        matches = {name for ip in link.addresses for name in by_address.get(ip, ())}
        if len(matches) > 1 or (link.windows and not matches):
            continue
        name = next(iter(matches), link.host)
        if name not in reserved and (matches or name not in aliases):
            candidates[name] = _limited(name, aliases.get(name, ""), link.windows)
    received: Row = {}
    denied: set[tuple[str, str]] = set()
    began = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = {name: pool.submit(_receive, config, name, row, links, stores) for name, row in candidates.items()}
        for name, result in replies.items():
            try:
                received.update(result.result())
            except subprocess.CalledProcessError as exc:
                if exc.returncode == os.EX_NOINPUT and exc.stdout and len(exc.stdout) <= neighbours_list.LARGEST:
                    with suppress(ValueError):
                        reason = json.loads(exc.stdout)
                        if isinstance(reason, dict) and cast(Row, reason).get("refused"):
                            denied.add((name, neighbours_list.digest(candidates[name])))
            except _ERRORS:
                pass
    with neighbours.writing(config.state) as db:
        for key, prior in migration_view.kept(db, "connected").get("connected", {}).items():
            native = prior.get("offer", {}).get("native") and prior.get("name") in candidates
            if key in missing and (native or (prior.get("name"), prior.get("route")) in denied):
                saved = prior | {"at": 0, "unavailable": prior.get("unavailable", prior["at"])}
                received.setdefault(key, saved if prior["at"] <= began else prior)
        neighbours_list.keep(db, time.time(), connected=received)


def expand(db: Any, world: neighbours_list.World) -> None:
    rows = migration_view.kept(db, "here", "connected")
    here = rows.get("here", {}).get("id")
    if not here or here not in world.offers:
        return
    links = linked_places.current(routes=False)
    world.offers[here] = world.offers[here] | {"links": [key for key, link in links.items() if link.access == "full-access"]}
    now = time.time()
    connected = rows.get("connected", {})
    for key, link in sorted(links.items(), key=lambda item: bool(connected.get(item[0], {}).get("offer", {}).get("native"))):
        if key == here:
            continue
        world.machines.setdefault(key, (link.label, 0, 0))
        if key in world.offers or link.access != "full-access":
            continue
        if not (row := connected.get(key)):
            continue
        fresh = "unavailable" not in row and 0 <= now - row["at"] < machine_sample.STALE
        offer = row["offer"]
        if guest := offer.get("native"):
            current = world.offers.get(guest)
            if offer.get("via_wsl") and not current:
                continue
            if current and current.get("host", {}).get("id") != offer["host"]["id"]:
                continue
            if current:
                world.offers[guest] = current | {"physical": offer.get("physical", []) if fresh else []}
            fresh = fresh and bool(machine_table.physical(offer.get("physical"), now))
        if "unavailable" in row:
            world.unread.setdefault(key, []).append("the machine could not read its local placement data")
        if fresh:
            world.machines[key] = link.label, row["at"], row["at"]
            world.offers[key] = offer
            world.routes[key] = row["name"], row["auto"], row["route"]


def routes(config: paths.HarnessPaths, world: neighbours_list.World, ways: dict[str, str]) -> dict[str, Mapping[str, Any]]:
    peers = machines.load(config)
    if world.routes:
        helpers = machines.only_helpers(config)
        aliases = linked_places.aliases(config.home) if any(auto for _, auto, _ in world.routes.values()) else {}
        configured = peers.keys() | helpers.keys()
        for key, (name, auto, route) in world.routes.items():
            if auto and name not in configured:
                peer = _limited(name)
                if neighbours_list.digest(peer) != route:
                    peer = _limited(name, aliases.get(name, ""), bool(world.offers[key].get("via_wsl")))
                peers[name] = peer
            elif world.offers[key].get("native"):
                if not peers.get(name, {}).get("shell"):
                    continue
            elif name not in peers and name in helpers:
                peers[name] = helpers[name]
            else:
                continue
            if neighbours_list.digest(peers[name]) == route:
                ways[key] = name
                if not world.offers[key].get("native"):
                    peers[name] = dict(peers[name]) | {"limited": True}
    return peers


def check(key: str) -> None:
    link = linked_places.current(routes=False).get(key)
    if not link or link.access != "full-access":
        raise Stays("the current T3 link no longer permits this start")


def measurements(config: paths.HarnessPaths, machine: str) -> Row:
    with neighbours.opened(config.state) as db:
        if not db:
            raise Stays("no current list of destinations")
        offer = neighbours_list.placement(db).offers.get(machine, {})
    return {"physical": offer["physical"]} if "physical" in offer else {}


def read(config: paths.HarnessPaths, machine: str, ask: Row) -> Row:
    from harness_core import handed, places_files, places_trip

    if ask["do"] not in ("reader-stands", "reader-begins", "reader-ends"):
        raise handed.No("reader_no_way", "This route only carries reviews.")
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                raise Stays("no current list of destinations")
            world = neighbours_list.placement(db)
            ids = neighbours_identity.kept(db, "offer").get("offer", {}).get("ids", {})
        ways: dict[str, str] = {}
        peers = routes(config, world, ways)
        name = ways.get(machine, "")
        peer = peers.get(name)
        if not peer or not peer.get("limited"):
            raise Stays("the destination has no current review route")
        if evidence := ask.get("evidence"):
            repo = evidence["repo"]
            if "archive" in evidence or evidence["machine"] != machine or not any(repo in p["repos"] for p in world.offers[machine]["projects"]):
                raise Stays("the review project has changed")
            if places_files.has_secret(json.dumps(evidence).encode()):
                raise Stays("the review includes private material")
        if ask["do"] == "reader-begins":
            if "physical" in world.offers[machine]:
                ask = ask | {"physical": world.offers[machine]["physical"]}
            repo, project = ask["repo"], ask["new"]["project"]
            if places_files.has_secret(ask["new"]["text"].encode()):
                raise Stays("the review includes private material")
            if not any(p["id"] == project and repo in p["repos"] for p in world.offers[machine]["projects"]):
                raise Stays("the review project has changed")
            stores = {k: Path(s) for s, k in ids.items() if k == repo}
            if repo not in stores:
                raise Stays("the review repository is unavailable")
            transfer = {
                "destination": machine,
                "project": project,
                "key": places_trip.key(time.time()),
                "reservation": ask["reservation"],
                "target": ask["target"],
                "reading": True,
                "start": {repo: ask["tip"]},
                "branch": "",
                "physical": world.offers[machine].get("physical"),
            }
            if ask.get("goes_on") and not ask.get("successor") and (prior := ask.get("prior")) and prior.get("thread") == ask["new"]["thread"]:
                transfer["prior"] = prior
            check(machine)
            places_trip.go(config, name, machines.reach(peer), transfer, stores, places_files.Parcel([], [], [], {}, {}), places_trip.TRIP_S)
        check(machine)
    except (*_ERRORS, AttributeError) as no:
        raise handed.No("reader_no_way", str(no) if isinstance(no, Stays) else "The review route could not be verified.") from None
    return handed.exchange(peer, name, ask)
