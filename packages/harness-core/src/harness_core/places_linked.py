import json
import os
import subprocess
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import host, linked_places, machine_sample, machine_table, machines, migration_view, neighbours, neighbours_list, paths, threads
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


def constrained(offer: Row, physical: object) -> Row:
    if not physical:
        return offer
    data = cast(list[object], physical) if isinstance(physical, list) else []
    if len(data) != 3:
        raise Stays("no verified host measurements")
    cpu, memory, active = machine_table.number(data[0], 100), machine_table.number(data[1]), data[2]
    if cpu is None or memory is None or type(active) is not int or active < 0:
        raise Stays("invalid host measurements")
    sample = dict(offer["host"])
    sample["cpu_pct"] = max(sample.get("cpu_pct", 0), cpu)
    sample["memory_free_gb"] = min(sample.get("memory_free_gb", memory), memory)
    return offer | {"host": sample, "memory": min(memory, offer["memory"]) if offer["memory"] >= 0 else memory, "physical": data}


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


def _limited(name: str) -> Row:
    if not machines.NAME.fullmatch(name):
        raise Stays("no verified host name")
    return {"ssh": name, "python": "", "uv": "", "folder": "", "checkouts": [], "limited": True, "discovered": True}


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
    from harness_core import places_native

    result = _probe(row)
    native = bool(row.get("shell") and result.get("native"))
    target = result["native"]["environmentId"] if native else result["id"]
    link = links.get(target)
    if not link or link.access != "full-access" or (row.get("discovered") and link.host != name):
        return {}
    allowed = _allowed(config, row, stores)
    info = result["offer"]
    projects: list[Row] = []
    if native:
        if result["id"] == target or not allowed:
            return {}
        projects = places_native.projects(machines.reach(row), target, allowed, timeout=12)
        if not projects:
            return {}
        info = info | result["native"] | {"projects": projects}
    else:
        info["projects"] = [p for p in info["projects"] if p["repos"] and allowed.keys() >= set(p["repos"])]
    now = time.time()
    offer = neighbours_list.received_offer(info, now - result["at"])
    if not offer or not offer.get("host", {}).get("id") or not 0 <= now - offer["host"].get("at", 0) < machine_sample.STALE:
        return {}
    if native:
        offer = constrained(offer, projects[0]["physical"])
        offer["running"], offer["readers"] = offer["physical"][2], 0
        offer["native"] = result["id"]
    else:
        offer["running"] = max(0, int(result["running"]))
        offer["readers"] = max(0, int(result["readers"]))
    return {target: {"offer": offer, "name": name, "at": now, "auto": bool(row.get("discovered")), "route": neighbours_list.digest(row)}}


def refresh(config: paths.HarnessPaths) -> None:
    links = linked_places.current()
    with neighbours.opened(config.state) as db:
        if db is None:
            return
        stores = migration_view.kept(db, "offer").get("offer", {}).get("ids", {})
        normal = {row[0] for row in db.execute("SELECT id FROM lines WHERE problem = ''")}
    peers = machines.load(config)
    extra = machines.only_helpers(config)
    registered = {r["ssh"].rpartition("@")[2] for r in (*peers.values(), *extra.values())}
    known_hosts = {links[key].host for key in normal if key in links}
    missing = {key for key in links.keys() - normal if links[key].access == "full-access"}
    candidates = {name: row for name, row in peers.items() if row.get("shell") and missing}
    if missing:
        candidates.update(extra)
    for key in missing:
        link = links[key]
        if machines.NAME.fullmatch(link.host) and link.host not in known_hosts | registered and link.host not in peers and link.host not in extra:
            candidates[link.host] = _limited(link.host)
    received: Row = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = [pool.submit(_receive, config, name, row, links, stores) for name, row in candidates.items()]
        for result in replies:
            with suppress(*_ERRORS):
                received.update(result.result())
    with neighbours.writing(config.state) as db:
        neighbours_list.keep(db, time.time(), connected=received)


def expand(db: Any, world: neighbours_list.World) -> None:
    rows = migration_view.kept(db, "here", "connected")
    here = rows.get("here", {}).get("id")
    if not here or here not in world.offers:
        return
    links = linked_places.current(routes=False)
    world.offers[here] = world.offers[here] | {"links": [key for key, link in links.items() if link.access == "full-access"]}
    now = time.time()
    for key, link in links.items():
        if key == here:
            continue
        world.machines.setdefault(key, (link.label, 0, 0))
        if key in world.offers or link.access != "full-access":
            continue
        row = rows.get("connected", {}).get(key)
        if row and 0 <= now - row["at"] < machine_sample.STALE:
            offer = row["offer"]
            if guest := offer.get("native"):
                current = world.offers.get(guest)
                if current and current.get("host", {}).get("id") != offer["host"]["id"]:
                    continue
                if current:
                    world.offers[guest] = constrained(current, offer["physical"])
            world.machines[key] = link.label, row["at"], row["at"]
            world.offers[key] = offer
            world.routes[key] = row["name"], row["auto"], row["route"]


def routes(config: paths.HarnessPaths, world: neighbours_list.World, ways: dict[str, str]) -> dict[str, Mapping[str, Any]]:
    peers = machines.load(config)
    if world.routes:
        helpers = machines.only_helpers(config)
        for key, (name, auto, route) in world.routes.items():
            if world.offers[key].get("native"):
                if not peers.get(name, {}).get("shell"):
                    continue
            elif name not in peers and name in helpers:
                peers[name] = helpers[name]
            elif auto and name not in peers:
                peers[name] = _limited(name)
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


def read(config: paths.HarnessPaths, machine: str, ask: Row) -> Row:
    from harness_core import handed, places_files, places_trip

    if ask["do"] not in ("reader-stands", "reader-begins", "reader-ends"):
        raise handed.No("reader_no_way", "This route only carries reviews.")
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                raise Stays("no current list of destinations")
            world = neighbours_list.placement(db)
            ids = migration_view.kept(db, "offer").get("offer", {}).get("ids", {})
        ways: dict[str, str] = {}
        peers = routes(config, world, ways)
        name = ways.get(machine, "")
        peer = peers.get(name)
        if not peer or not peer.get("limited"):
            raise Stays("the destination has no current review route")
        if ask["do"] == "reader-begins":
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
                "allow_busy": True,
            }
            check(machine)
            places_trip.go(config, name, machines.reach(peer), transfer, stores, places_files.Parcel([], [], [], {}, {}), places_trip.TRIP_S)
        check(machine)
    except (*_ERRORS, AttributeError) as no:
        raise handed.No("reader_no_way", str(no) if isinstance(no, Stays) else "The review route could not be verified.") from None
    return handed.exchange(peer, name, ask)
