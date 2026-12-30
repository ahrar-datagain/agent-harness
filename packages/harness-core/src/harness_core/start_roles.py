import hashlib
import re
import time
import tomllib
from pathlib import Path
from typing import Any, cast

from harness_core import (
    desk,
    goes_on,
    host,
    limits_read,
    machine_table,
    machines,
    migration_view,
    neighbours,
    neighbours_list,
    neighbours_place,
    own_changes,
    paths,
    places,
    places_files,
    places_linked,
    places_trip,
    shared,
    start_provider,
    threads,
)
from harness_core.catalog import EFFORT_IDS, valid_selector
from harness_core.neighbours import Row
from harness_core.places_files import Stays


def _require(ok: object) -> None:
    if not ok:
        raise Stays("the research start could not be confirmed")


def _digest(value: object) -> str:
    return hashlib.sha256(neighbours_list.text(value).encode()).hexdigest()


def _rules(config: paths.HarnessPaths, wish: start_provider.Preference) -> dict[tuple[str, ...], tuple[str, str]]:
    _require(wish.all_projects and wish.required and wish.until)
    data = tomllib.loads((host.read(config.config / "start-roles.toml") or b"").decode())
    _require(data.keys() == {"allow"} and isinstance(data["allow"], list))
    found: dict[tuple[str, ...], tuple[str, str]] = {}
    for rule in cast(list[Row], data["allow"]):
        _require(rule.keys() == {"repos", "role", "provider", "model"} and rule["role"] == "research")
        roots, provider, model = cast(list[str], rule["repos"]), rule["provider"], rule["model"]
        _require(type(rule["repos"]) is list and roots and all(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", root) for root in roots))
        key = tuple(sorted(roots))
        _require(
            len(set(key)) == len(key)
            and key not in found
            and provider in limits_read.PROVIDERS
            and provider != wish.provider
            and valid_selector(provider, model)
        )
        found[key] = provider, model
    return found


def _roots(offer: Row, project: str) -> tuple[str, ...]:
    projects = offer["projects"]
    (roots,) = [tuple(sorted(p["repos"])) for p in projects if p["id"] == project]
    _require(roots and len(set(roots)) == len(roots) and sum(tuple(sorted(p["repos"])) == roots for p in projects) == 1)
    return roots


def _local(project: str, roots: tuple[str, ...], thread: str = "") -> dict[str, Path]:
    projects, _ = threads.for_work()
    (folder,) = [Path(path) for id_, path in projects if id_ == project]
    if thread:
        _require(threads.about(thread)[0] == project and not goes_on.never(thread, str(folder)))
    repos = own_changes.around(folder)
    stores = {own_changes.identity(repo): store for repo, store in repos}
    _require(len(stores) == len(repos) and tuple(sorted(stores)) == roots)
    return stores


def _lead(config: paths.HarnessPaths, here: str, issuer: threads.Address, roots: tuple[str, ...]) -> None:
    world = desk.world(config.state, here)
    _require(desk.state_of(world, issuer) in desk.WORKS and (issuer[0] != here or world.fresh))
    _require(not world.trouble and issuer not in world.done and issuer not in world.moving and issuer not in world.queue_held)
    if issuer[0] != here:
        _require(tuple(sorted(world.repos.get(issuer, ()))) == roots)
    _require(all(world.now((desk.PART, root)) == issuer for root in roots))


def _check_call(call: Row, helper: bool) -> None:
    request, title = call["clientRequestId"], call.get("title", "")
    task = call["task" if helper else "message"]
    _require(isinstance(request, str) and request.strip() == request and request and not request.startswith(("delegate:", "review-")))
    _require(isinstance(task, str) and task.strip() and isinstance(title, str))
    if helper:
        _require(call["role"] == "research" and call.get("isolation", "shared") == "shared")
        _require(not call.keys() - {"role", "target", "mode", "task", "clientRequestId", "title", "isolation", "timeoutMs", "interactionMode", "runtimeMode"})
        _require(not call["target"].keys() - {"model", "providerInstanceId", "options", "environmentId", "projectId"})
    else:
        _require(title.strip() and call["notifyOnCompletion"] is True and call.get("workspaceStrategy", {"type": "root"}) == {"type": "root"})
        _require(
            not call.keys()
            - {
                "clientRequestId",
                "title",
                "message",
                "notifyOnCompletion",
                "projectId",
                "environmentId",
                "modelSelection",
                "workspaceStrategy",
                "interactionMode",
                "runtimeMode",
            }
        )
        _require(not call["modelSelection"].keys() - {"instanceId", "model", "options"})
    _require(not goes_on.reads(title) and not goes_on.stays(title) and not title.lower().startswith("second opinion"))
    _require(not task.lstrip().startswith(("[reading ", "# Review Brief", "# Second Opinion Brief")) and not goes_on.reads(task.partition("\n")[0]))


def _remember(db: Any, proof: Row, now: float) -> None:
    rows = migration_view.kept(db, "research_received").get("research_received", ())
    young = [one for one in rows if now - one["at"] < places.KEPT_S]
    for one in young:
        if _key(one) == _key(proof):
            _require(one == proof | {"at": one["at"]})
            return
    neighbours_list.keep(db, now, research_received=[*young, proof | {"at": now}][-places.KEPT :])


def _world(config: paths.HarnessPaths) -> tuple[str, neighbours_list.World, dict[str, str]]:
    with neighbours.opened(config.state) as db:
        if not db:
            raise Stays("no placement data")
        here = migration_view.kept(db, "here")["here"]["id"]
        _require(here and here == threads.machine())
        ways = {id_: name for id_, name in db.execute("SELECT id, name FROM lines WHERE problem = ''")}
        return here, neighbours_list.placement(db), ways


def _scope(config: paths.HarnessPaths, wish: start_provider.Preference, here: str, world: neighbours_list.World, proof: Row) -> None:
    rules = _rules(config, wish)
    origin, name = proof["issuer"]
    _require(isinstance(origin, str) and isinstance(name, str) and origin and name)
    issuer = (origin, name)
    dest, project = proof["destination"], proof["project"]
    roots = _roots(world.offers[origin], proof["source"])
    there = _roots(world.offers[dest], project)
    model = proof["target"]
    _require(model["providerInstanceId"] not in goes_on.reserved_for_readers())
    _require(proof["role"] == "research" and proof["tool"] in (places.LAUNCH, places.DELEGATE))
    _require(proof["fallback"] == wish.provider and wish.until and proof["until"] == wish.until.timestamp())
    _require(proof["repos"] == list(roots) and proof["there"] == list(there))
    _require(rules[roots] == rules[there] == (model["providerInstanceId"], model["model"]))
    _require(set(there) <= set(roots) and (origin != dest or proof["source"] == project))
    _require(here in (origin, dest) and 0 <= time.time() - world.machines[origin][2] <= neighbours_place.FRESH_S)
    _lead(config, here, issuer, roots)


def _key(row: Row) -> str:
    return _digest([row["issuer"], row["tool"], row["request"]])


def _orders(db: Any, now: float) -> dict[str, Row]:
    saved = migration_view.kept(db, "research_orders").get("research_orders", {})
    return {key: row for key, row in saved.items() if now - row["at"] < places.KEPT_S}


def _save(config: paths.HarnessPaths, before: Row, row: Row, now: float) -> None:
    with neighbours.writing(config.state, 1) as db:
        key = _key(row)
        orders = _orders(db, now)
        _require(orders.get(key, {}) == before)
        previous = migration_view.kept(db, "placed").get("placed", ())
        _require(
            not any(
                old.get("asked") == row["request"] and old["thread"] == row["issuer"][1] and old.get("tool", places.LAUNCH) == row["tool"] for old in previous
            )
        )
        orders[key] = row
        neighbours_list.keep(db, now, research_orders=dict(sorted(orders.items(), key=lambda pair: pair[1]["at"])[-places.KEPT :]))
        if row.get("selected") == row["target"] and row["destination"] == row["issuer"][0]:
            _remember(db, _proof(row), now)


def _proof(row: Row) -> Row:
    return {
        k: row[k] for k in ("issuer", "source", "destination", "project", "repos", "there", "role", "tool", "request", "target", "fallback", "until", "message")
    }


def _order(config: paths.HarnessPaths, key: str, now: float) -> Row:
    with neighbours.opened(config.state) as db:
        return _orders(db, now).get(key, {}) if db else {}


def _new(config: paths.HarnessPaths, call: Row, thread: str, helper: bool, now: float, wish: start_provider.Preference) -> tuple[Row, Row]:
    _check_call(call, helper)
    here, world, ways = _world(config)
    source = threads.about(thread)[0]
    roots = _roots(world.offers[here], source)
    stores = _local(source, roots, thread)
    requested = start_provider.requested(call, helper)
    destination = call["target"] if helper else call
    machine = destination.get("environmentId", here)
    project = destination.get("projectId", source)
    _require(thread and source and machine and project and requested["model"] and requested["providerInstanceId"])
    rules = _rules(config, wish)
    _require(rules[roots] == (requested["providerInstanceId"], requested["model"]))
    effort: Row = destination["options"] if helper else call["modelSelection"]["options"]
    _require(type(effort) is dict and len(effort) == 1 and all(k in EFFORT_IDS and isinstance(v, str) and v for k, v in effort.items()))
    _require(project == source if machine in (here, machines.AUTO) else "projectId" in destination)
    task = call["task" if helper else "message"]
    _require(not places_files.has_secret("\n".join((task, call.get("title", ""), call["clientRequestId"])).encode()))
    world.offers[here] |= places.local_limits(config, writers=True)
    ratings = machine_table.by_destination(world.offers, now)
    with neighbours.opened(config.state) as db:
        _require(db)
        pending = places.promises(ratings, places.reservations(db, now).values())
    runs = places.processor_counts(world, now, ratings, places.running(world)) + pending
    peers = places_linked.routes(config, world, ways)
    options: list[tuple[places.Rank, str, str, Row]] = []
    for where, said in world.offers.items():
        if (
            machine not in (machines.AUTO, where)
            or neighbours_place.resources(world, where, now)
            or places.room(said, ratings[where], runs[where], pending[where])
        ):
            continue
        if where != here:
            peer = peers.get(ways.get(where, ""))
            if not peer or not said.get("takes") or said.get("native") or said.get("physical") or where not in world.offers[here]["links"]:
                continue
            shut = machines.exclusions(config, peer)
            if not all(machines.permits(shut, store) for store in stores.values()):
                continue
        ids = [project]
        if machine == machines.AUTO and where != here:
            ids = [p["id"] for p in said["projects"] if tuple(sorted(p["repos"])) == roots]
            if not ids:
                ids = [p["id"] for p in said["projects"] if set(p["repos"]) < set(roots) and rules.get(tuple(sorted(p["repos"]))) == rules[roots]]
        if len(ids) != 1:
            continue
        (id_,) = ids
        there = _roots(said, id_)
        if rules.get(there) != rules[roots] or not set(there) <= set(roots):
            continue
        default = places.writer(said, wish.provider, now, required=True)
        named = places.offers_exact(said, requested, now)
        if not default and not named:
            continue
        target = requested if named else default
        amount = places.used(said, target["providerInstanceId"], target["model"], now)
        if amount is None:
            continue
        rank = places.rank(said, runs[where], amount, rating=ratings[where], pending=pending[where], owner=named, nearby=where == here)
        options.append((rank, where, id_, target))
    _require(options)
    _, dest, project, _ = min(options)
    if dest != here:
        places_linked.check(dest)
    said = world.offers[dest]
    proof: Row = {
        "at": now,
        "source": source,
        "issuer": [here, thread],
        "role": "research",
        "tool": places.DELEGATE if helper else places.LAUNCH,
        "destination": dest,
        "project": project,
        "request": call["clientRequestId"],
        "target": requested,
        "repos": list(roots),
        "there": list(_roots(said, project)),
        "fallback": wish.provider,
        "until": wish.until.timestamp() if wish.until else 0,
        "message": hashlib.sha256(task.encode()).hexdigest(),
        "original": _digest(call),
    }
    _scope(config, wish, here, world, proof)
    carrier = call
    if not helper:
        default = next((t for t in said["fresh"]["writer"] if t["providerInstanceId"] == wish.provider), dict[str, Any]())
        carrier = call | {"projectId": project, "environmentId": machines.AUTO}
        carrier.pop("modelSelection", None)
        if default:
            carrier["modelSelection"] = start_provider.model(default)
    return proof | {"carrier": _digest(carrier)}, carrier


def prepare(config: paths.HarnessPaths, call: Row, thread: str, now: float) -> Row:
    try:
        wish = start_provider.read(config, now)
        row, carrier = _new(config, call, thread, False, now, wish)
        previous = _order(config, _key(row), now)
        if previous:
            _require(
                previous
                == row
                | {
                    "at": previous["at"],
                }
                and 0 <= now - previous["at"] < places.FRESH_S
            )
        else:
            _save(config, {}, row, now)
        return carrier
    except (AttributeError, LookupError, TypeError, OverflowError, *neighbours.broken()):
        raise Stays("could not verify the research order") from None


def receive(config: paths.HarnessPaths, wish: start_provider.Preference, here: str, world: neighbours_list.World, proof: Row) -> None:
    try:
        _require(proof["destination"] == here == threads.machine() and proof["issuer"][0] != here and proof["request"])
        _require(0 <= time.time() - proof["issued"] < places.FRESH_S)
        _require(re.fullmatch(r"[0-9a-f]{64}", proof["message"]) and proof == _proof(proof) | {"issued": proof["issued"]})
        _scope(config, wish, here, world, proof)
        _local(proof["project"], tuple(proof["there"]))
    except (AttributeError, LookupError, TypeError, OverflowError, *neighbours.broken()):
        raise Stays("the destination could not verify this research request") from None


def record(config: paths.HarnessPaths, proof: Row, now: float) -> None:
    with neighbours.writing(config.state, 1) as db:
        _remember(db, proof, now)


def _send(config: paths.HarnessPaths, row: Row, peer: Row, name: str, key: str, deadline: float) -> None:
    dest = row["destination"]
    places_linked.check(dest)
    asked: Row = {
        "v": places_trip.ROOT,
        "project": row["project"],
        "destination": dest,
        "target": row["selected"],
        "helper": row["tool"] == places.DELEGATE,
        "repos": row["there"],
        "start": {},
        "branch": "",
        "key": key,
        "reservation": key,
    }
    asked["research"] = _proof(row) | {"issued": row["at"]}
    remaining = min(places_trip.TRIP_S, deadline - time.monotonic())
    _require(remaining > 0)
    reply = places_trip.go(config, name, machines.reach(peer), asked, {}, places_files.Parcel([], [], [], {}), remaining)
    selected: Row = reply.get("research") or {}
    _require(reply.get("ready") and (selected == row["selected"] or selected.get("providerInstanceId") == row["fallback"] and selected.get("model")))
    row["selected"] = selected
    places_linked.check(dest)


def _select(
    config: paths.HarnessPaths, row: Row, call: Row, thread: str, helper: bool, now: float, deadline: float, wish: start_provider.Preference
) -> tuple[Row, str]:
    _require(row["carrier"] == _digest(call) and row["tool"] == (places.DELEGATE if helper else places.LAUNCH))
    _require(0 <= now - row["at"] < places.FRESH_S and not row.get("selected"))
    here, world, ways = _world(config)
    _require(row["issuer"] == [here, thread])
    stores = _local(row["source"], tuple(row["repos"]), thread)
    _scope(config, wish, here, world, row)
    dest = row["destination"]
    _require(not neighbours_place.resources(world, dest, now))
    if dest == here:
        world.offers[here] |= places.local_limits(config, writers=True)
    said = world.offers[dest]
    _require(machine_table.by_destination(world.offers, now)[dest]["state"] != "full")
    target = row["target"]
    if not places.offers_exact(said, target, now):
        target = places.writer(said, wish.provider, now, required=True)
    _require(target)
    chosen = row | {"selected": target}
    key = places_trip.key(now)
    places.reserve_research(config, world, chosen, now, key)
    try:
        if dest != here:
            peers = places_linked.routes(config, world, ways)
            name = ways[dest]
            peer = peers[name]
            _require(said.get("takes") and not said.get("native") and not said.get("physical") and dest in world.offers[here]["links"])
            shut = machines.exclusions(config, peer)
            _require(all(machines.permits(shut, store) for store in stores.values()))
            _send(config, chosen, dict(peer), name, key, deadline)
        _scope(config, wish, here, world, row)
        latest = time.time()
        _require(time.monotonic() < deadline and 0 <= latest - row["at"] < places.FRESH_S and start_provider.read(config, latest) == wish)
        _save(config, row, chosen, latest)
    except BaseException:
        places.release(config, key)
        raise
    target = chosen["selected"]
    output = start_provider.apply(call, target, helper)
    destination = {"projectId": row["project"], "environmentId": dest}
    warning = ""
    if target != row["target"]:
        warning = f"The requested research model is unavailable. Using {target['providerInstanceId']}/{target['model']} for the same request."
    return output | ({"target": output["target"] | destination} if helper else destination), warning


def choose(
    config: paths.HarnessPaths, call: Row, thread: str, helper: bool, now: float, deadline: float, wish: start_provider.Preference
) -> tuple[Row, str] | None:
    request = call["clientRequestId"]
    if not isinstance(request, str) or (helper and call.get("role") != "research") or (not helper and call.get("environmentId") != machines.AUTO):
        return None
    row: Row = {}
    try:
        key = _digest([[threads.machine(), thread], places.DELEGATE if helper else places.LAUNCH, request])
        row = _order(config, key, now)
        if row and row.get("carrier") != _digest(call):
            if helper or start_provider.requested(call, False).get("providerInstanceId", wish.provider) != wish.provider:
                return None
            raise Stays("changed research request")
        if not row:
            if not helper or not wish.all_projects or not (config.config / "start-roles.toml").exists():
                return None
            row, _ = _new(config, call, thread, True, now, wish)
            before = {}
        else:
            _require(not row.get("taken"))
            before = row
        row = row | {"taken": True}
        _save(config, before, row, now)
        return _select(config, row, call, thread, helper, now, deadline, wish)
    except (Stays, AttributeError, LookupError, TypeError, OverflowError, RecursionError, shared.No, *neighbours.broken()):
        if row and (not helper or row.get("taken")):
            raise Stays("check the original research request before retrying") from None
        return None
