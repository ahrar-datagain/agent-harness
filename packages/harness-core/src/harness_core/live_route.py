import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import NamedTuple, cast

from harness_core import (
    calm_git,
    desk,
    files,
    landing,
    linked_places,
    live,
    live_setup,
    machine_sample,
    machine_table,
    machines,
    neighbours,
    neighbours_identity,
    neighbours_list,
    own_changes,
    paths,
    places_linked,
    places_trip,
    processes,
    pulls_ask,
    readings,
    shared,
    stays,
    threads,
    version_there,
    waits,
    who_hears,
    who_read,
    words,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID
from harness_core.neighbours import Row
from harness_core.paths import HarnessPaths
from harness_core.trip import Machine


class Endpoint(NamedTuple):
    environment: str
    host: str
    project: str
    repos: tuple[str, ...]
    repo: str
    checkout: str
    head: str


class Authority(NamedTuple):
    lead: threads.Address
    epoch: str


class Route(NamedTuple):
    name: str
    machine: Machine
    project: str
    host: str
    stamp: str
    limited: bool


def _require(ok: object, why: str) -> None:
    if not ok:
        raise live.Unseen("live_route", why)


def _stamp(value: object) -> str:
    return hashlib.sha256(neighbours_list.text(value).encode()).hexdigest()


def _held(world: desk.World, lead: threads.Address, units: set[str] | None = None) -> bool:
    return any(
        a.kind == desk.DONT and world.open(a) and ((units and a.unit in units) or a.unit == "LIVE" and lead in (world.now(a.sender), world.now(a.lead)))
        for a in world.asks
    )


def _directory(path: Path) -> str:
    info = path.lstat()
    born = neighbours_identity.generation(path) or getattr(info, "st_birthtime", None)
    _require(born and path.is_dir() and not path.is_symlink(), "Cannot confirm the checkout generation.")
    return f"{info.st_dev}:{info.st_ino}:{born}"


def _local(config: HarnessPaths, repo: str) -> tuple[Endpoint, Path]:
    _require(OID.fullmatch(repo), "A full repository identity is required.")
    here = threads.machine()
    with neighbours.opened(config.state) as db:
        if not db:
            raise live.Unseen("live_route", "No project registration is available.")
        kept = neighbours_identity.kept(db, "here", "offer")
    _require(here and kept.get("here", {}).get("id") == here, "The current environment is unknown.")
    registered = dict(threads.for_work()[0])
    offer = kept.get("offer", {})
    choices = [p for p in offer.get("said", {}).get("projects", ()) if repo in p["repos"]]
    _require(len(choices) == 1, "No unique registered project owns this repository.")
    project = choices[0]["id"]
    member = offer["members"][project]
    _require(registered.get(project) == member["folder"], "The registered project moved.")
    matches = [(Path(at), entry) for at, entry in member["checkouts"].items() if entry["proof"]["root"] == repo]
    _require(len(matches) == 1, "No unique registered checkout matches.")
    root, entry = matches[0]
    git = root / ".git"
    _require(root.resolve() == root and entry["git"] == str(git) and entry["registration"] == "main", "The project needs its registered main checkout.")
    stamp = _stamp([str(root), _directory(root), _directory(git)])
    proof = entry["proof"]
    _require(neighbours_identity.current(git, proof, repo) and places_trip.resolve_ref(root, "HEAD") == proof["tip"], "The checkout changed.")
    sample = machine_sample.cached(config) or machine_sample.report(config)
    _require(sample.get("id") and machine_table.current_at(sample, time.time()), "The current host cannot be verified.")
    return Endpoint(here, sample["id"], project, tuple(sorted(choices[0]["repos"])), repo, stamp, proof["tip"]), root


def endpoint(config: HarnessPaths, repo: str, *, root: Path | None = None) -> Endpoint:
    local, registered = _local(config, repo)
    _require(root is None or root.resolve() == registered, "This is not the registered checkout.")
    return local


def routes(config: HarnessPaths, local: Endpoint, *, native: dict[str, str] | None = None) -> dict[str, Route]:
    with neighbours.opened(config.state) as db:
        if not db:
            return {}
        view = neighbours_list.placement(db)
        aliases: dict[str, Row] = neighbours_identity.kept(db, "connected").get("connected", {}) if native is not None else {}
        direct = {key: name for key, name in db.execute("SELECT id, name FROM lines WHERE problem = '' GROUP BY id HAVING count(*) = 1")}
    peers = places_linked.routes(config, view, direct)
    links = linked_places.current(routes=any(auto for _, auto, _ in view.routes.values()))
    now = time.time()
    found: dict[str, Route] = {}
    for key, name in direct.items():
        peer, link = peers.get(name), links.get(key)
        offer = view.offers.get(key, {})
        host = offer.get("host", {})
        if (
            key == local.environment
            or not peer
            or not link
            or link.access != "full-access"
            or offer.get("native")
            or key in view.unread
            or not host.get("id")
            or not machine_table.current_at(host, now)
            or not 0 <= now - view.machines.get(key, ("", 0, 0))[2] < neighbours.SILENT_S
        ):
            continue
        if peer.get("discovered"):
            address = peer.get("address")
            if not link.host or (address not in link.addresses if address else link.host != name) or link.windows != bool(peer.get("shell")):
                continue
        matches = [p for p in offer["projects"] if tuple(sorted(p["repos"])) == local.repos]
        if len(matches) != 1:
            continue
        found[key] = Route(
            name, machines.reach(peer), matches[0]["id"], host["id"], _stamp([key, name, peer, matches[0]["id"], host["id"]]), bool(peer.get("limited"))
        )
    for alias, saved in aliases.items():
        offer = saved.get("offer", {})
        guest = offer.get("native")
        if not guest:
            continue
        projects = [p for p in offer.get("projects", ()) if local.repo in p["repos"]]
        if not projects:
            continue
        primary = found.get(guest)
        if primary is None:
            raise live.Unseen("live_route", "The native alias has no current project endpoint.")
        _require(
            len(projects) == 1
            and tuple(sorted(projects[0]["repos"])) == local.repos
            and view.offers.get(alias, {}).get("native") == guest
            and primary.host == offer["host"]["id"]
            and primary.name == saved["name"]
            and direct.get(alias) == primary.name
            and alias not in found,
            "The native alias disagrees with the project endpoint.",
        )
        if native is not None:
            native["native:" + alias] = _stamp([guest, primary.stamp, saved["route"], projects[0]["id"]])
    return found


def confirm(config: HarnessPaths, local: Endpoint, remote: Endpoint, route: Route) -> None:
    current, root = _local(config, local.repo)
    _require(
        current == local
        and remote.repo == local.repo
        and remote.repos == local.repos
        and (remote.host, remote.project) == (route.host, route.project)
        and routes(config, current).get(remote.environment) == route,
        "The endpoint, link or project changed.",
    )
    _permitted(config, root, route)


def _permitted(config: HarnessPaths, root: Path, route: Route) -> None:
    row = machines.load(config).get(route.name) or machines.only_helpers(config).get(route.name)
    if row:
        _require(machines.permits(machines.exclusions(config, row), root / ".git"), "The project is excluded on this route.")
        if route.limited:
            _require(machines.helpers(config, root).get(route.name) == row, "This helper does not cover the checkout.")
        else:
            _require(machines.for_checkout(config, route.name, root) == route.machine, "This route does not cover the checkout.")
    else:
        _require(route.limited, "No current route to this project.")


_VERSION = 4
_SETUP = {"inventory", "prepare", "activate"}
_UNREAD = "The project, candidate or participation changed."
_UNKNOWN = "No confirmed release result. Check the same request again."
_NO_LEAD = "The active project lead could not be confirmed."
_BAD = (*neighbours.broken(), LookupError, TypeError, AttributeError, subprocess.SubprocessError)


def _read(file: Path) -> Row:
    return cast(Row, files.read_state(file))


def _save(file: Path, value: Row) -> None:
    files.atomic_write(file, neighbours_list.text(value).encode())


def _point(row: Row) -> Endpoint:
    return Endpoint(row["environment"], row["host"], row["project"], tuple(row["repos"]), row["repo"], row["checkout"], row["head"])


def _exchange(route: Route | None, request: Row, limit: float) -> Row:
    if route is None:
        process = subprocess.Popen(
            [Path.home() / ".local/bin/harness", "live", "--project-request"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True
        )
    else:
        process = shared.begin(route.machine, "--project-request", of="live")
    timer = threading.Timer(limit, processes.finish_group, (process,))
    timer.start()
    try:
        with process:
            assert process.stdin and process.stdout
            shared.say(process.stdin.fileno(), request)
            process.stdin.close()
            answer = shared.hear(process.stdout.fileno())
            _require(process.wait(timeout=5) == 0 and answer.get("reply") == _stamp(request) and answer.get("v") == _VERSION, _UNKNOWN)
            return answer
    finally:
        timer.cancel()
        timer.join()
        processes.finish_group(process)


class Receipt(NamedTuple):
    commit: str
    stamp: str
    site: str
    operation: str

    @property
    def delivery(self) -> str:
        return _stamp([self.commit, self.stamp])


class Delivery(NamedTuple):
    routes: dict[str, str]
    labels: dict[str, str]
    observe: Callable[[], dict[str, Receipt]]


type Targets = Callable[[HarnessPaths], Delivery]


class Project:
    def __init__(
        self,
        config: HarnessPaths,
        repo: str,
        root: Path | None = None,
        *,
        targets: Targets | None = None,
        preparing: bool = False,
        candidate: str = "",
        transfer: bool = False,
    ) -> None:
        self.preparing = preparing
        self.targets = targets
        self.config = config
        if root is None:
            self.local, self.root = _local(config, repo)
        else:
            self.local, self.root = endpoint(config, repo, root=root), root.resolve()
        self.folder = live.store(config, self.root).parent
        self.file = self.folder / "decision.json"
        self.lock = self.folder / "decision.lock"
        self.private = config.config / "live" / f"{repo}.json"
        self.joined = self.folder / "participation.json"
        self.limits = _read(self.private)
        self.part = {} if preparing else _read(self.joined)
        self.guard: Row = self.part.get("guard", {}) if transfer and not self.part.get("active") else {}
        with workspace_policy.command_scope():
            self.how = live.plan(self.root)
            self.line = places_trip.resolve_ref(self.root, self.how.line)
            self.tip = (candidate if preparing else self.guard.get("new")) or self.line
            guarded = workspace_policy.load_section(self.root, "live").get("coordination") == "required"
            if self.line != self.tip:
                _require(
                    not guarded and self.line == self.local.head and OID.fullmatch(self.tip) and (preparing or self.guard.get("old") == self.line), _UNREAD
                )
                live.guard_change(self.root, self.line, self.tip)
            else:
                _require(guarded, _UNREAD)
            if preparing or self.guard:
                _require(
                    self.line == self.local.head
                    and calm_git.look(self.root, "show", f"{self.line}:.harness.toml") == files.read_bytes(self.root / ".harness.toml"),
                    _UNREAD,
                )
            _require(
                (not self.private.exists() or self.limits.get("project") == self.local.project and self.limits.get("line") == self.how.line)
                and self.tip
                and (self.line == self.local.head or all(live.names_commit(x) for x in (self.how.put, self.how.check) if x))
                and live_setup.permitted(config, self.root, self.how),
                _UNREAD,
            )
            self.installation = _stamp([self.local.environment, _directory(config.home), _directory(config.state)])
            self.binding = _stamp([repo, self.how.line, self.installation, self.local.project, self.local.repos, self.limits])
            if not preparing:
                _require((self.part.get("active") is True or self.guard) and self.part["binding"] == self.binding and self.part["agreement"], _UNREAD)
            self.scope = _stamp([repo, self.tip, self.how, workspace_policy.load_section(self.root, "ways"), self.part.get("agreement")])
            self.setup = _stamp([self.binding, machines.load(config), machines.load(config, "helpers")])
            self.resources = _stamp([self.setup, self.part])

    def remember(self) -> None:
        mark = self.folder / "coordinated"
        if not mark.is_file():
            files.atomic_write(mark, self.local.repo.encode(), replace=False)
        _require(files.read_bytes(mark) == self.local.repo.encode(), _UNREAD)

    def fresh(self) -> None:
        now = Project(self.config, self.local.repo, self.root, preparing=self.preparing, candidate=self.tip, transfer=bool(self.guard))
        _require((now.scope, now.resources, now.local) == (self.scope, self.resources, self.local) and not stays.touched(), _UNREAD)

    def lead(self, world: desk.World | None = None) -> threads.Address:
        world = world or desk.world(self.config.state, self.local.environment)
        who = world.now((desk.PART, self.local.repo))
        _require(desk.is_thread(who) and not world.trouble and who not in world.moving and who not in world.queue_held, _NO_LEAD)
        if who[0] == self.local.environment:
            _require(who_hears.fresh(world, also=[who[1]]) and who == world.now((desk.PART, self.local.repo)), _NO_LEAD)
            place = words.places_of([who[1]], desk.HOOK_S).get(who[1])
            _require(
                place
                and not place.gone
                and not place.left
                and not place.child
                and place.project == self.local.project
                and place.folder == place.root
                and self.local.repo in world.repos.get(who, ())
                and world.states.get(who) in desk.WORKS | desk.ENDED
                and who not in world.moving
                and who not in world.queue_held,
                _NO_LEAD,
            )
        return who

    def authority(self) -> Authority:
        self.fresh()
        lead = self.lead()
        record = _read(self.file)
        _require(
            self.matches(record)
            and "retired" not in record
            and "incoming" not in record
            and lead[0] == self.local.environment
            and record["lead"] == list(lead),
            _NO_LEAD,
        )
        return Authority(lead, record["epoch"])

    def idle(self) -> list[live.Run]:
        runs = live.runs(self.config, self.root)
        _require(
            not (self.folder / "direct.json").exists()
            and not live.busy(self.folder / "one.lock")
            and not live.busy(self.folder / "next.lock")
            and not any(x.state in live.OPEN | live.NEXT for x in runs),
            "An earlier release or check still needs attention.",
        )
        return runs

    def destinations(self) -> tuple[Delivery, dict[str, list[str]]]:
        _require(self.targets and self.how.packaged, _UNREAD)
        assert self.targets
        delivery = self.targets(self.config)
        here = neighbours.name_here(self.config.state)
        fingerprints = delivery.routes
        _require(here and here in fingerprints, _UNREAD)
        native: dict[str, str] = {}
        peers = routes(self.config, self.local, native=native)
        delivery = delivery._replace(labels=delivery.labels | native)
        by_name = {one.name: (key, one) for key, one in peers.items()}
        sites = {here: [self.local.environment, self.local.host]}
        helpers = machines.load(self.config, "helpers")
        for name in fingerprints.keys() - {here}:
            if name not in by_name:
                _require(name in helpers, f"Cannot prove release destination {name}.")
                sites[name] = ["", ""]
                continue
            key, route = by_name[name]
            _permitted(self.config, self.root, route)
            sites[name] = [key, route.host]
        return delivery, sites

    def owner(self, lead: threads.Address, agreement: str = "") -> Row:
        return dict(repo=self.local.repo, line=self.how.line, lead=list(lead), epoch=token_hex(16), agreement=agreement or self.part["agreement"])

    def matches(self, data: Row) -> bool:
        return (
            (data.get("repo"), data.get("line")) == (self.local.repo, self.how.line)
            and bool(data.get("epoch"))
            and data.get("agreement") == self.part["agreement"]
        )

    def peer(self, key: str) -> Route:
        peer = routes(self.config, self.local).get(key)
        if not peer:
            raise live.Unseen("live_unreachable", "No current project route to the required environment.")
        _permitted(self.config, self.root, peer)
        return peer

    def _request(self, nonce: str) -> Path:
        _require(re.fullmatch("[0-9a-f]{32}", nonce), _UNREAD)
        return self.folder / f"request-{nonce}.json"

    def send(self, key: str, action: str, data: Row) -> Row:
        if key == self.local.environment and action != "inventory":
            return self.act(action, data, self.local, {})
        route = self.peer(key) if key != self.local.environment else None
        nonce = token_hex(16)
        ask = dict(
            v=_VERSION,
            source=self.local._asdict(),
            target=key,
            scope=self.scope,
            nonce=nonce,
            action=action,
            data=data,
            preparing=self.preparing,
            candidate=self.tip,
        )
        proof = {"nonce": nonce, "digest": _stamp(ask)}
        record = self._request(nonce)
        limit = processes.APART_S if action in ("go", "execute") else shared.ANSWER_S
        if action != "prove" and route:
            _save(
                record,
                dict(
                    proof=proof,
                    preparing=self.preparing,
                    approval=[action, data["lead"], data.get("agreement", "")] if self.preparing else None,
                    witness=data if action == "witness" else None,
                    peer=key,
                    stamp=route.stamp,
                    scope=self.scope,
                    local=self.local,
                    pid=os.getpid(),
                    until=time.time() + limit,
                    once=action == "execute",
                    private=self.resources,
                ),
            )
        try:
            reply = _exchange(route, ask, limit)
            remote = _point(reply["source"])
            _require(remote.environment == key and reply["scope"] == self.scope, _UNREAD)
            if route:
                confirm(self.config, self.local, remote, route)
            else:
                _require(remote == self.local, _UNREAD)
            return cast(Row, reply["result"])
        finally:
            if action != "prove":
                record.unlink(missing_ok=True)

    def prove(self, origin: Endpoint, proof: Row) -> None:
        if origin != self.local:
            _require(self.send(origin.environment, "prove", proof) == {"valid": True}, "The origin no longer confirms its request.")

    def act(self, action: str, data: Row, source: Endpoint, proof: Row) -> Row:
        if action == "prove":
            record = _read(self._request(data["nonce"]))
            _require(
                record
                and record["proof"] == data
                and record["preparing"] == self.preparing
                and record["private"] == self.resources
                and record["scope"] == self.scope
                and record["peer"] == source.environment
                and record["stamp"] == self.peer(source.environment).stamp
                and _stamp(record["local"]) == _stamp(self.local)
                and time.time() < record["until"]
                and processes.alive(record["pid"]),
                "The originating request is no longer current.",
            )
            if self.preparing:
                action, lead, digest = record["approval"]
                world = desk.world(self.config.state, self.local.environment)
                who = self.lead(world)
                _require(who[0] == self.local.environment and list(who) == lead and world.states.get(who) in desk.WORKS, _NO_LEAD)
                if action != "inventory":
                    _require(_read(self.file) == dict(forming=digest, phase=action, lead=lead) and world.mark("live.coordinate." + digest).seen, _NO_LEAD)
            if record.get("witness"):
                Transition(self).authorized(record["witness"])
            if record["once"]:
                self._request(data["nonce"]).unlink()
            return {"valid": True}
        self.prove(source, proof)
        if self.preparing:
            _require(action in _SETUP and (source != self.local or action == "inventory" or desk.me() == self.lead()), _NO_LEAD)
            try:
                return Commission(self).respond(action, source, data)
            except live.Unseen as exc:
                if action != "inventory":
                    raise
                return {"blocked": exc.said}
        if action == "witness":
            if source == self.local:
                Transition(self).authorized(data)
            return Transition(self).witness(source, data)
        if self.guard:
            _require(
                action in ("identify", "receipt", "execute", "permit", "capability")
                and source.environment == (self.guard["publisher"] if action == "permit" or action == "identify" else self.part["lead"][0]),
                _NO_LEAD,
            )
        if action == "identify":
            return {"installation": self.installation}
        if action == "retire":
            return self.retire(source, data)
        if action == "where":
            return {"authority": self.lead()[0]}
        if action == "capability":
            lead = self.lead()
            _require(source.environment == lead[0] and list(lead) == data["lead"], _NO_LEAD)
            return {"capability": self.capability(data["publication"])}
        if action == "go":
            return self.decide(source, proof, scheduled=data.get("scheduled") is True)
        if action == "permit":
            return self.permit(source, data)
        if action == "receipt":
            result = _read(self.folder / "result.json")
            _require(data["lead"][0] == source.environment and result.get("operation") == data["id"], _UNKNOWN)
            return result
        if action == "execute":
            return self.execute(source, data)
        raise live.Unseen("live_request", "Unsupported release request.")

    def go(self, scheduled: bool = False) -> Row:
        if self.guard:
            return Transition(self).go(scheduled)
        world = desk.world(self.config.state, self.local.environment)
        leader = world.now((desk.PART, self.local.repo))
        if desk.is_thread(leader):
            return self.send(self.lead(world)[0], "go", {"scheduled": scheduled})
        _require(leader == (desk.PART, self.local.repo) and not world.trouble, _NO_LEAD)
        choices = routes(self.config, self.local)
        _require(choices, _NO_LEAD)
        target = next(iter(choices))
        if len(choices) > 1:
            target = self.send(target, "where", {})["authority"]
            _require(target in choices, _NO_LEAD)
        return self.send(target, "go", {})

    def retire(self, source: Endpoint, data: Row) -> Row:
        lead = self.lead()
        _require(
            list(lead) == data["lead"] and source.environment == lead[0] and self.matches(data) and set(data) == {"repo", "line", "lead", "epoch", "agreement"},
            _NO_LEAD,
        )
        with files.exclusive_lock(self.lock):
            record = _read(self.file)
            _require(self.matches(record) and not record.get("job") and self.lead() == lead, _NO_LEAD)
            if "retired" not in record:
                self.idle()
                _require(record["lead"][0] == self.local.environment, _NO_LEAD)
                record["retired"] = data
                _save(self.file, record)
            _require(record["retired"] == data, "A different successor was already confirmed.")
            return {"retired": data, "last": record.get("last")}

    def holder(self, lead: threads.Address) -> Row:
        _require(lead[0] == self.local.environment, _NO_LEAD)
        with files.exclusive_lock(self.lock):
            record = _read(self.file)
            if self.matches(record) and "retired" not in record:
                if record["lead"] != list(lead):
                    _require(record["lead"][0] == lead[0] and not record.get("job") and self.lead() == lead, _NO_LEAD)
                    self.idle()
                    record.update(self.owner(lead))
                    _save(self.file, record)
                return record
            _require(not record or self.matches(record) or "incoming" in record, _NO_LEAD)
            proposed: Row = record.get("incoming") or {}
            if not proposed:
                world = desk.world(self.config.state, self.local.environment)
                previous = {old[0] for old, new in world.moves.items() if new == lead}
                prior = [(at, who[0]) for at, part, who in world.heirs if part == (desk.PART, self.local.repo) and who[0] != lead[0]]
                if prior and not previous:
                    latest = max(at for at, _ in prior)
                    previous.update(name for at, name in prior if at == latest)
                if not previous and record.get("retired"):
                    previous.add(record["retired"]["lead"][0])
                previous.discard(lead[0])
                _require(len(previous) == 1, "No unique prior authority. The authorized lead must commission once after draining.")
                proposed = dict(owner=self.owner(lead), previous=next(iter(previous)))
                record["incoming"] = proposed
                _save(self.file, record)
        new: Row = proposed["owner"]
        _require(new["lead"] == list(lead) and self.matches(new), _NO_LEAD)
        answer = self.send(proposed["previous"], "retire", new)
        with files.exclusive_lock(self.lock):
            now = _read(self.file)
            if now.get("epoch") == new["epoch"] and "retired" not in now:
                return now
            _require(answer["retired"] == new and now == record and self.lead() == lead, _NO_LEAD)
            new = {**new, "last": answer["last"]}
            _save(self.file, new)
            return new

    def capability(self, publication: str) -> str:
        if not self.can_execute() or self.publication() != publication:
            return ""
        return _stamp([self.local, self.resources, self.scope])

    def _executor(self, lead: threads.Address, required: str = "") -> tuple[str, str]:
        pin, publication = self.how.on, self.publication()
        if not required or required == self.local.environment:
            if proof := self.capability(publication):
                return self.local.environment, proof
        peers = routes(self.config, self.local)
        known = machines.load(self.config)
        candidates = [
            key
            for key, route in peers.items()
            if (not required or required == key) and (route.name == pin if pin else not route.limited and known.get(route.name, {}).get(machines.ANY))
        ]
        if pin:
            _require(len(candidates) == 1, "Cannot confirm the pinned release executor.")

        def probe(key: str) -> tuple[str, str]:
            try:
                reply = self.send(key, "capability", {"lead": list(lead), "publication": publication})
                proof = reply["capability"]
                if isinstance(proof, str) and re.fullmatch("[0-9a-f]{64}", proof):
                    return key, proof
            except _BAD:
                pass
            return key, ""

        with ThreadPoolExecutor(max_workers=4) as pool:
            eligible = [result for result in pool.map(probe, candidates) if result[1]]
        _require(eligible, "Cannot confirm a permitted executor with the required resources.")
        return min(eligible, key=lambda result: (_stamp([self.scope, peers[result[0]].host]), result[0]))

    def publication(self) -> str:
        if not self.how.packaged:
            return ""
        _require(self.part.get("publication"), "The approved publication is unknown.")
        return str(self.part["publication"])

    def same_destinations(self) -> bool:
        delivery, sites = self.destinations()
        return (
            delivery.routes == self.part["routes"]
            and delivery.labels == self.part["labels"]
            and {name: v[0] for name, v in sites.items()} == self.part["targets"]
            and self.publication() == _stamp([self.part["origin"], self.part["targets"], self.part["installations"], self.part["receivers"]])
        )

    def can_execute(self) -> bool:
        if (
            (self.guard and self.guard["publisher"] != self.local.environment)
            or self.part.get("execute") is not True
            or (self.how.on and self.how.on != neighbours.name_here(self.config.state))
        ):
            return False
        if self.how.packaged:
            return bool(
                self.targets
                and self.part.get("targets")
                and self.part.get("routes")
                and self.same_destinations()
                and self.config.leak_denylist.is_file()
                and self.part.get("origin")
                and pulls_ask.VersionPull(self.file, "", repo=self.part["origin"]).same_origin(self.root)
                and shutil.which("gh")
                and places_trip.resolve_ref(self.root, "refs/remotes/origin/main")
            )
        return self.how.available(self.root)

    def decide(self, origin: Endpoint, proof: Row, *, scheduled: bool) -> Row:
        self.fresh()
        lead = self.lead()
        owner = self.holder(lead)
        job: Row = {}
        last = owner.get("last")
        choice, capability = "", ""
        if not owner.get("job"):
            if not last or last["new"] != self.tip:
                choice, capability = self._executor(lead, self.guard.get("publisher", ""))
            elif scheduled and last["state"] == live.LIVE and 0 < last.get("due", 0) <= time.time():
                choice, capability = self._executor(lead, last["executor"])
        self.fresh()
        with files.exclusive_lock(self.lock):
            record = _read(self.file)
            _require(record.get("epoch") == owner["epoch"] and "retired" not in record and list(lead) == record["lead"], _NO_LEAD)
            last = record.get("last")
            follow = last if last and last["new"] == self.tip else None
            if last and not follow and 0 < last.get("due", 0) <= time.time() and last["executor"] != choice and not record.get("job"):
                raise live.Unseen("live_follow", "The recorded executor must complete the overdue checks before changing executors.")
            if follow:
                if not scheduled or follow["state"] != live.LIVE or not 0 < follow.get("due", 0) <= time.time():
                    return cast(Row, follow)
                _require(record.get("job") or choice == follow["executor"], "The recorded executor must complete the outstanding follow-up.")
            running = record.get("job")
            if running:
                _require(running["scope"] == self.scope, "Another candidate is already reserved on this line.")
            else:
                _require(choice and self.lead() == lead, _NO_LEAD)
                job = dict(id=token_hex(16), scope=self.scope, epoch=owner["epoch"], lead=list(lead), executor=choice, publication=self.publication())
                job.update(capability=capability, authority=_stamp([self.local, self.resources]))
                if follow:
                    job.update(follow=follow)
                elif self.how.packaged and last:
                    _require(last["state"] == live.LIVE and last.get("delivery"), "The last delivery is unresolved.")
                    job["previous"] = last["delivery"]
                record.update(pid=os.getpid(), job=job, origin=origin._asdict(), proof=proof, phase="reserved")
                _save(self.file, record)
        if running:
            return self.wait(running)
        try:
            result = self.send(job["executor"], "execute", job)
        except _BAD:
            with files.exclusive_lock(self.lock):
                record = _read(self.file)
                if record.get("job") == job:
                    if record["phase"] == "reserved":
                        self.finish(record, None)
                    else:
                        _save(self.file, record | {"interrupted": True})
            raise
        return self.accept(job, result)

    def finish(self, record: Row, result: Row | None) -> None:
        for field in ("pid", "interrupted", "job", "origin", "proof", "phase", "old", "run"):
            record.pop(field, None)
        if result:
            record["last"] = result
        _save(self.file, record)

    def accept(self, job: Row, result: Row) -> Row:
        with files.exclusive_lock(self.lock):
            record = _read(self.file)
            _require(result["operation"] == job["id"] and result["new"] == self.tip and job["executor"] == result["executor"], _UNKNOWN)
            if record.get("completed") == job["id"]:
                return cast(Row, record["last"])
            _require(record.get("job") == job, _UNKNOWN)
            if record["phase"] == "reserved":
                _require(result["state"] != live.LIVE, _UNKNOWN)
            else:
                _require((record["old"], record["run"]) == (result["old"], result["id"]), _UNKNOWN)
                if job.get("follow"):
                    result = {**result, "operation": job["follow"]["operation"]}
            record["completed"] = job["id"]
            self.finish(record, result)
            return result

    def wait(self, job: Row) -> Row:
        def outcome() -> Row | None:
            record = _read(self.file)
            if (last := record.get("last")) and record.get("completed") == job["id"]:
                return cast(Row, last)
            _require(record.get("job") == job, _UNKNOWN)
            if record.get("interrupted") or not processes.alive(record["pid"]):
                _require(record["phase"] != "reserved", _UNKNOWN)
                return self.accept(job, self.send(job["executor"], "receipt", job))
            return None

        found = waits.until(outcome, min(processes.APART_S, self.how.limit_s + live.QUICK_S), pause=1)
        if not found:
            raise live.Unseen("live_request", _UNKNOWN)
        return found

    def permit(self, source: Endpoint, data: Row) -> Row:
        job, old, run, step = data["job"], data["old"], data["run"], data["step"]
        record = _read(self.file)
        _require(
            record.get("job") == job
            and job["executor"] == source.environment
            and job["scope"] == self.scope
            and record["lead"] == job["lead"]
            and job["authority"] == _stamp([self.local, self.resources])
            and record["epoch"] == job["epoch"]
            and self.publication() == job["publication"]
            and "retired" not in record,
            _NO_LEAD,
        )
        self.prove(_point(record["origin"]), record["proof"])
        _require(self.authority() == Authority(tuple(job["lead"]), job["epoch"]), _NO_LEAD)
        if source != self.local:
            self.check(old, job)
        if self.guard:
            _require(list(self.lead()) == self.part["lead"] and job["executor"] == self.guard["publisher"] and old == self.guard["old"], _NO_LEAD)
            if step != "switch":
                Transition(self).verify(step, run=run)
            self.check(old, job)
        with files.exclusive_lock(self.lock):
            _require(_read(self.file) == record and record["lead"] == list(self.lead()), _NO_LEAD)
            if step == "start":
                _require(record["phase"] == "reserved", "That release has already started.")
                record.update(old=old, run=run)
            else:
                expected = {"publish": "start", "distribute": "publish", "switch": "distribute"}
                _require((record["old"], record["run"]) == (old, run) and record["phase"] == expected[step], _UNKNOWN)
                if step == "switch":
                    return {"permitted": step}
            record["phase"] = step
            _save(self.file, record)
        return {"permitted": step}

    def check(self, old: str, job: Row, *, reviewed: str = "") -> tuple[live.Ready, landing.Said]:
        state = self.config.state
        _require(OID.fullmatch(old) and self.scope == job["scope"], _UNREAD)
        who_read.hears(state, now := time.time())
        commits = live.between(self.root, old, self.tip)
        facts = landing.said(state, now, commits)
        if self.guard:
            _require(old == self.guard["old"], "The earlier published revision has changed.")
            reviewed = self.guard["reviewed"]
        ready = live.ready(self.config, self.root, self.how, old, now, tip=self.tip, facts=facts, guard=reviewed)
        _require(ready.commit == self.tip, "The complete candidate is not approved.")
        world = facts.world
        lines = [x for x in world.lines if x.tip in commits and not x.note]
        units = {w.unit for w in facts.words if any(key.rpartition("..")[2] in commits for key in w.ids)}
        lead = self.lead(world)
        if reviewed:
            approval = guard_review(self, facts, old, reviewed)
            _require(not self.guard or self.guard["review"] == approval, "The guard reading changed.")
        _require(
            list(lead) == job["lead"]
            and live_setup.permitted(self.config, self.root, self.how, world)
            and not facts.missing_returns.intersection(commits)
            and all(x.ready and not world.dropped(x) and (not world.dealt(x) or world.mark(x.key).said in (desk.LANDED, desk.LIVE)) for x in lines)
            and not landing.Lands(self.config, self.root).held(facts, landing.Piece(self.tip, lines))
            and not _held(world, lead, units),
            "The release has a hold or changed authority.",
        )
        return ready, facts

    def execute(self, source: Endpoint, data: Row) -> Row:
        _require(
            data["lead"] == list(self.lead())
            and data["lead"][0] == source.environment
            and data["executor"] == self.local.environment
            and (not self.guard or (self.local.environment == self.guard["publisher"] and self.part["lead"] == data["lead"] and not data.get("follow")))
            and data["scope"] == self.scope
            and data["capability"]
            and data["capability"] == self.capability(data["publication"]),
            _NO_LEAD,
        )
        stays.load("harness_core", "harness_cli")
        go = live.Go(self.root, "by itself")
        job = go.job = Job(self, data)
        if prior := data.get("follow"):
            _require(prior.get("policy") == self.scope, "The earlier release used a different policy.")
            self.check(prior["old"], data)
            done = [go.follow(prior)]
        else:
            done = go.all()
        _require(len(done) == 1, "No approved release started.")
        one = done[0]
        result = dict(operation=data["id"], id=one.id, old=one.old, new=one.new, state=one.state, executor=self.local.environment, policy=self.scope)
        if one.state == live.LIVE:
            later = one.seen_at + live.LATER_S[one.later] if self.how.look and one.later < len(live.LATER_S) else 0
            retry = max(one.ended, one.retry_at) + live.AWAY_S if one.missed or one.outstanding else 0
            result["due"] = min(filter(None, (later, retry)), default=0)
        if not prior and one.state == live.LIVE and job.code != 0:
            result["state"] = live.NOT_OUT
        if result["state"] == live.LIVE and self.how.packaged:
            _require(one.installations.keys() == self.part["targets"].keys() and all(r[0] == one.new for r in one.installations.values()), _UNKNOWN)
            batch = _read(self.config.state / "releases" / "last.json")
            _require(batch["batch"] == one.batch and batch["commit"] == one.new and not batch.get("trouble"), _UNKNOWN)
            result["delivery"] = _stamp(
                {k: Receipt(r[0], r[2], self.part["receivers"][k], batch["said"][k]["operation"]) for k, r in one.installations.items()}
            )
        _save(self.folder / "result.json", result)
        return result


def guard_review(p: Project, facts: landing.Said, old: str, reviewed: str) -> str:
    verdict = facts.reads.of(reviewed)
    _require(
        verdict
        and verdict.state == readings.GO
        and verdict.repo == p.local.repo
        and verdict.base == old
        and verdict.tip == reviewed
        and desk.is_thread(verdict.reader)
        and verdict.writer != verdict.reader
        and not facts.reads.stopped(facts.world.now(verdict.lead), verdict.unit),
        "An independent approval of this exact policy is required.",
    )
    assert verdict
    matching = [x for x in facts.world.lines if x.sender == verdict.writer and x.unit == verdict.unit and x.tip == reviewed and x.ready]
    _require(
        matching and not landing.Lands(p.config, p.root).held(facts, landing.Piece(reviewed, matching)), "The reviewed guard is held or its hand is missing."
    )
    return _stamp([verdict.id, verdict.reader, verdict.writer, verdict.unit, verdict.base, verdict.tip, verdict.round])


def completed(p: Project, one: live.Run) -> bool:
    if not (
        one.state == live.LIVE
        and 0 < one.at <= one.seen_at <= one.ended <= one.since
        and one.had
        and one.places
        and set(one.places.values()) == {one.new}
        and not (one.unsure or one.outstanding or one.missed or one.diverged or one.away or one.why)
    ):
        return False
    if p.how.packaged:
        receipt = _read(p.config.state / "releases" / "last.json")
        if not (
            one.batch
            and receipt.get("batch") == one.batch
            and receipt.get("commit") == one.new
            and receipt.get("was") == one.old
            and not receipt.get("trouble")
            and set(one.installations) == set(one.places) == receipt["said"].keys()
            and all(one.installations[k] == [one.new, v["target"], v["stamp"]] for k, v in receipt["said"].items())
        ):
            return False
    file = p.folder / f"guard-{token_hex(8)}.log"
    try:
        return live.places(p.root, p.how, file) == live.Seen(one.places, {})
    finally:
        file.unlink(missing_ok=True)


def installation_evidence(config: HarnessPaths) -> tuple[str, str]:
    runtime = version_there.data(config.home)
    installed = version_there.has(runtime / "runtime")
    note = _read(runtime / ".came.json")
    _require(not note.get("pending") and not live.busy(runtime / ".taking"), "Installation still in progress.")
    if note.get("stamp"):
        folder = runtime / "runtime"
        file = (version_there.folder(folder) / "release.json").stat()
        _require(
            note.get("commit") == installed and note.get("identity") == [folder.stat().st_ctime_ns, file.st_ino, file.st_ctime_ns],
            "The locally recorded installation changed.",
        )
    return installed, _stamp([installed, note.get("stamp")])


class Transition:
    def __init__(self, p: Project) -> None:
        self.p = p
        self.guard: Row = p.part["guard"]
        self.here = p.local.environment

    def authorized(self, request: Row) -> None:
        p = self.p
        record = _read(p.file)
        world = desk.world(p.config.state, self.here)
        who = p.lead(world)
        _require(
            p.guard
            and p.matches(record)
            and "retired" not in record
            and who[0] == self.here
            and list(who) == record["lead"] == p.part["lead"]
            and not _held(world, who)
            and world.mark("live.coordinate." + p.part["agreement"]).seen,
            _NO_LEAD,
        )
        stage = request["stage"]
        if stage in ("ack", "adopt"):
            _require(
                record.get("last") == request["result"] and record["completed"] == request["result"]["operation"] and request["result"]["state"] == live.LIVE,
                _UNKNOWN,
            )
        else:
            _require(
                record.get("phase") == {"start": "reserved", "publish": "start", "distribute": "publish"}[stage]
                and record["job"]["executor"] == self.guard["publisher"],
                _NO_LEAD,
            )

    def witness(self, source: Endpoint, request: Row) -> Row:
        p = self.p
        part = p.part
        stage = request["stage"]
        lead = part["lead"]
        _require(
            lead[0] == source.environment and request["agreement"] == part["agreement"] and stage in ("start", "publish", "distribute", "ack", "adopt"),
            _NO_LEAD,
        )
        world = desk.world(p.config.state, self.here)
        if source == p.local or not p.peer(source.environment).limited or desk.is_thread(world.now((desk.PART, p.local.repo))):
            who = p.lead(world)
            _require(list(who) == lead and not _held(world, who), _NO_LEAD)
        after = stage in ("ack", "adopt")
        expected = p.tip if after else part["previous"]
        _require(p.tip == self.guard["new"] and p.line == p.local.head == expected and (after or p.guard), "Waiting for the registered policy revision.")
        peers = routes(p.config, p.local)
        current = _stamp([p.local.host, p.local.checkout, p.setup, _stamp({k: r.stamp for k, r in peers.items()})])
        _require(part["identity"] == current and not world.trouble and not (p.folder / "direct.json").exists(), _UNREAD)
        publisher = self.guard["publisher"] == self.here
        proof: Row = {"installation": p.installation}
        if p.how.packaged:
            _, receipt = installation_evidence(p.config)
            if after:
                proof["delivery"] = receipt
            else:
                _require(receipt == part["delivery"], "A previous installation changed during preparation.")
                if publisher:
                    _require(part["prior_batch"] == _stamp(_read(p.config.state / "releases" / "last.json")), "The preceding batch changed.")
        runs = live.runs(p.config, p.root)
        if publisher:
            _require(live.mine(p.config, p.how) and p.can_execute(), "The previous publisher is no longer authorized.")
            if after:
                result = _read(p.folder / "result.json")
                one = runs[-1]
                _require(
                    result == request["result"] and one.id == result["id"] and one.new == p.tip and one.old == self.guard["old"] and completed(p, one), _UNKNOWN
                )
                if p.how.packaged:
                    delivery, _ = p.destinations()
                    seen = delivery.observe()
                    sent = _read(p.config.state / "releases" / "last.json")["said"]
                    _require(
                        set(seen) == set(one.installations)
                        and _stamp(seen) == result["delivery"]
                        and all(
                            r.commit == p.tip
                            and r.site == part["receivers"][name]
                            and r.stamp == one.installations[name][2]
                            and r.delivery != part["observed"][name]
                            and r.operation
                            and r.operation == sent[name]["operation"]
                            for name, r in seen.items()
                        ),
                        "The receiver has not confirmed the approved operation.",
                    )
                    proof.update(receipts={k: r.delivery for k, r in seen.items()})
            else:
                _require(
                    runs and runs[-1].id == request["run"] and runs[-1].new == p.tip and runs[-1].old == self.guard["old"] and runs[-1].state == live.GOES,
                    _UNKNOWN,
                )
                runs = runs[:-1]
                _require(runs and _stamp(vars(runs[-1])) == self.guard["receipt"]["proof"] and completed(p, runs[-1]), "The previous release evidence changed.")
                if p.how.packaged:
                    _require(places_trip.resolve_ref(p.root, "refs/remotes/origin/main") == (p.tip if stage == "distribute" else self.guard["old"]), _UNREAD)
        if not after or not publisher:
            _require(_stamp([vars(r) for r in runs]) == part["history"], "Release history changed during preparation.")
        if after:
            _require(
                live.committed_guard(p.root, p.tip) and calm_git.look(p.root, "show", f"{p.tip}:.harness.toml") == files.read_bytes(p.root / ".harness.toml"),
                _UNREAD,
            )
            if stage == "adopt":
                with files.exclusive_lock(p.lock):
                    p.fresh()
                    _require(_read(p.joined) == part, _UNREAD)
                    _save(p.joined, part | {"active": True})
        return proof

    def verify(self, stage: str, *, run: str = "", result: Row | None = None) -> None:
        p = self.p
        proposal = _read(p.folder / "proposal.json")
        digest = p.part["agreement"]
        _require(_stamp(proposal) == digest and proposal["facts"]["guard"] == self.guard, _UNREAD)
        facts = proposal["facts"]
        world = desk.world(p.config.state, self.here)
        who = p.lead(world)
        _require(who[0] == self.here and list(who) == facts["lead"] and not _held(world, who) and world.mark("live.coordinate." + digest).seen, _NO_LEAD)
        keys = sorted(key for key in facts["members"] if stage != "adopt" or key != self.here)
        data = dict(stage=stage, run=run, result=result, agreement=digest)

        def one(key: str) -> Row:
            return p.send(key, "witness", data)

        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = dict(zip(keys, pool.map(one, keys), strict=True))
        _require(all(r["installation"] == facts["members"][key]["installation"] for key, r in rows.items()), _UNREAD)
        if p.how.packaged and stage not in ("ack", "adopt"):
            _require(all(r.get("delivery") == facts["members"][k].get("delivery") for k, r in rows.items() if facts["members"][k].get("observer")), _UNREAD)
        if stage == "adopt":
            _require(_read(p.file).get("last") == result and self.p.lead() == who, _NO_LEAD)
            one(self.here)
        if stage == "ack" and p.how.packaged:
            receipts = rows[self.guard["publisher"]]["receipts"]
            _require(
                receipts.keys() == facts["targets"].keys()
                and all(rows[target[0]]["delivery"] == receipts[name] for name, target in facts["targets"].items() if target[0]),
                "Every installation must acknowledge the published policy.",
            )

    def go(self, scheduled: bool) -> Row:
        p = self.p
        lead = Commission(p).current()
        _require(not scheduled and list(lead) == p.part["lead"] and p.line == p.tip, _NO_LEAD)
        record = _read(p.file)
        _require(p.matches(record) and record["lead"] == list(lead) and "retired" not in record, _NO_LEAD)
        result = p.decide(p.local, {}, scheduled=False)
        _require(
            result["state"] == live.LIVE and result["old"] == self.guard["old"] and result["new"] == p.tip and result["executor"] == self.guard["publisher"],
            _UNKNOWN,
        )
        p.check(result["old"], dict(lead=list(lead), scope=p.scope))
        try:
            self.verify("ack", result=result)
            self.verify("adopt", result=result)
        except _BAD:
            raise live.Unseen(
                "live_guard_wait",
                "The publisher recorded the policy. Waiting for every installation and checkout to confirm it. Repeat live go to check the same release.",
            ) from None
        return result


class Commission:
    def __init__(self, project: Project) -> None:
        self.p = project
        self.here = project.local.environment
        self.preview = project.folder / "proposal.json"

    def current(self) -> threads.Address:
        p = self.p
        world = desk.world(p.config.state, self.here)
        lead = p.lead(world)
        _require(lead == desk.me() and lead[0] == self.here and world.states.get(lead) in desk.WORKS, _NO_LEAD)
        _require(not _held(world, lead), "The lead has a release hold.")
        return lead

    def evidence(self, source: Endpoint, lead: list[str]) -> Row:
        p = self.p
        here, root, config = self.here, p.root, p.config
        world = desk.world(config.state, here)
        limited = source != p.local and p.peer(source.environment).limited
        part = (desk.PART, p.local.repo)
        _require(lead[0] == source.environment and not world.trouble, _NO_LEAD)
        if not limited or desk.is_thread(world.now(part)):
            who = p.lead(world)
            _require(list(who) == lead and not _held(world, who), _NO_LEAD)
        else:
            _require(world.now(part) == part, _NO_LEAD)
        _require(p.line == p.local.head and live.committed_guard(root, p.tip), "The reviewed guard revision is unavailable.")
        runs = p.idle()
        pending = _read(p.file)
        _require(
            (not p.file.exists() or here == lead[0] and "forming" in pending)
            and not any(
                os.path.lexists(path)
                for path in (
                    p.folder / "publishing.json",
                    p.folder / "result.json",
                )
            ),
            "An earlier release or designation must be reconciled.",
        )
        _require(not any(r.unsure or r.outstanding or r.missed for r in runs[-1:]), "A previous delivery is unresolved.")
        name = neighbours.name_here(config.state)
        _require(name, "This installation's identity is unknown.")
        required = {who[0] for _, key, who in world.heirs if key == part}
        required |= {old[0] for old, new in world.moves.items() if list(new) == lead and desk.is_thread(old)}
        authorities = set(required)
        with neighbours.opened(config.state) as db:
            _require(db, _UNREAD)
            view = neighbours_list.placement(db, connected=False)
        required.update(key for key, offer in view.offers.items() if any(p.local.repo in row["repos"] for row in offer.get("projects", ())))
        peers = routes(config, p.local)
        known = machines.load(config)
        named = {one.name: key for key, one in peers.items()}
        for alias, settings in known.items():
            if alias == name or not machines.permits(machines.exclusions(config, settings), root / ".git"):
                continue
            try:
                machines.for_checkout(config, alias, root)
            except HarnessError:
                continue
            _require(alias in named, f"Cannot verify configured publisher {alias}.")
            required.add(named[alias])
        published = places_trip.resolve_ref(root, "refs/remotes/origin/main") or ""
        pins, unpinned, policies = live.previous_publishers(root, p.tip, published)
        if p.how.on:
            pins = sorted({*pins, p.how.on})
        for pin in pins:
            _require(pin == name or pin in named, f"Unknown historical release machine {pin}.")
            required.add(here if pin == name else named[pin])
            authorities.add(here if pin == name else named[pin])
        permitted = not limited and (not p.how.on or p.how.on == name) and (not p.limits or p.limits.get("execute") is True)
        row: Row = dict(
            name=name,
            host=p.local.host,
            installation=p.installation,
            endpoint=_stamp(p.local),
            checkout=p.local.checkout,
            at=p.line,
            scope=p.scope,
            setup=p.setup,
            routes=_stamp({key: route.stamp for key, route in peers.items()}),
            required=sorted(required),
            authorities=sorted(authorities),
            policies=policies,
            pins=pins,
            unpinned=unpinned,
            runs=len(runs),
            history=_stamp([vars(r) for r in runs]),
            limited=limited,
            execute=permitted,
            available=permitted and p.how.available(root),
            published=published,
        )
        if p.how.packaged:
            self.delivery(row, runs)
        if runs:
            previous = runs[-1]
            previous_run: Row = dict(id=previous.id, old=previous.old, new=previous.new, state=previous.state, proof=_stamp(vars(previous)))
            row["prior_run"] = previous_run
            if previous.new != p.tip and not live.committed_guard(root, previous.new):
                if permitted and row["available"] and live.mine(config, p.how):
                    previous_run["verified"] = completed(p, previous)
        return row

    def delivery(self, row: Row, runs: list[live.Run]) -> None:
        p = self.p
        config, root = p.config, p.root
        published, permitted = row["published"], row["execute"]
        row["installed"], row["delivery"] = installation_evidence(config)
        last = _read(config.state / "releases" / "last.json")
        previous = {name: record for run in runs for name, record in run.installations.items()}
        ready = permitted and config.leak_denylist.is_file() and bool(shutil.which("gh"))
        row.update(available=ready)
        if last or previous or ready:
            with TemporaryDirectory(dir=p.folder) as temp:
                remote = pulls_ask.VersionPull(Path(temp) / "origin", "")
                _require(remote.reserve(root), "Cannot identify the approved publication origin.")
                origin = remote.repo
            _require(origin and published and (not p.limits or p.limits.get("origin", origin) == origin), "Unconfirmed publisher origin.")
            delivery, sites = p.destinations()
            fingerprints = delivery.routes
            _require((not p.limits or p.limits.get("targets", sorted(sites)) == sorted(sites)), "The local destination approval differs.")
            _require(all(fingerprints.get(k) == v[1] for k, v in previous.items()), "Earlier installation routes are unresolved.")
            row["prior"] = {name: _stamp([record[0], record[2]]) for name, record in previous.items()}
            if last:
                _require(
                    last.get("commit") == published
                    and not last.get("trouble")
                    and re.fullmatch("[0-9a-f]{32}", last.get("batch", ""))
                    and {k: v["target"] for k, v in last["said"].items()} == fingerprints
                    and all(v["has"] == published and not v["bad"] and re.fullmatch("[0-9a-f]{32}", v.get("stamp", "")) for v in last["said"].values())
                    and len({v["stamp"] for v in last["said"].values()}) == len(fingerprints),
                    "The previous delivery destinations are unresolved.",
                )
                row.update(receipt=_stamp(last), delivered={k: _stamp([v["has"], v.get("stamp")]) for k, v in last["said"].items()})
            observed = delivery.observe()
            _require(all(r.commit == published for r in observed.values()), "A destination has a different published version.")
            row.update(
                origin=origin,
                targets=sites,
                fingerprints=fingerprints,
                labels=delivery.labels,
                receivers={k: r.site for k, r in observed.items()},
                observed={k: r.delivery for k, r in observed.items()},
            )

    def respond(self, action: str, source: Endpoint, data: Row) -> Row:
        p = self.p
        info = self.evidence(source, data["lead"])
        if action == "inventory":
            if p.joined.exists() or os.path.lexists(p.folder / "coordinated"):
                prior = _read(p.joined)
                _require(
                    data["resume"] and prior.get("agreement") == data["resume"] and prior["lead"] == data["lead"] and prior["proof"] == _stamp(info),
                    "Existing participation belongs to a different decision.",
                )
            return info
        _require(_stamp(info) == data["proof"], "The prepared endpoint changed.")
        term = data["agreement"]
        _require(re.fullmatch("[0-9a-f]{64}", term), _UNREAD)
        fact = dict(agreement=term, binding=p.binding, lead=data["lead"], proof=data["proof"], execute=info["execute"], active=False)
        if guard := data.get("guard"):
            _require(guard["new"] == p.tip and p.line in (guard["old"], guard["new"]), _UNREAD)
            _require(live.guard_change(p.root, guard["old"], p.tip) == {k: guard[k] for k in ("old", "new", "reviewed", "trees", "policies")}, _UNREAD)
            fact.update(
                guard=guard, previous=info["at"], identity=_stamp([info["host"], info["checkout"], info["setup"], info["routes"]]), history=info["history"]
            )
            if guard["publisher"] == self.here:
                _require(info["prior_run"] == guard["receipt"] and info["prior_run"].get("verified"), "Previous publisher changed.")
                p.check(guard["old"], dict(lead=data["lead"], scope=p.scope), reviewed=guard["reviewed"])
        if p.how.packaged:
            if guard:
                fact.update(delivery=info["delivery"], prior_batch=info.get("receipt"))
            fact.update(publication=data["publication"])
            if info.get("targets"):
                targets = {name: target[0] for name, target in info["targets"].items()}
                _require(data["publication"] == _stamp([info["origin"], targets, data["installations"], info["receivers"]]), _UNREAD)
                fact.update(
                    origin=info["origin"],
                    targets=targets,
                    installations=data["installations"],
                    routes=info["fingerprints"],
                    labels=info["labels"],
                    receivers=info["receivers"],
                    observed=info["observed"],
                )
        with files.exclusive_lock(p.lock):
            old = _read(p.joined)
            p.idle()
            p.fresh()
            _require(not p.joined.exists() or old | {"active": False} == fact, "Another proposal is already prepared.")
            if action == "prepare" and not old:
                with files.exclusive_lock(p.folder / "one.lock", timeout_s=0), files.exclusive_lock(p.folder / "next.lock", timeout_s=0):
                    _require(_stamp([vars(r) for r in live.runs(p.config, p.root)]) == info["history"] and not (p.folder / "direct.json").exists(), _UNREAD)
                    _save(p.joined, fact)
            if action == "activate":
                _require(old and old["agreement"] == term, _UNREAD)
                _save(p.joined, fact | {"active": True})
        return {"agreement": term, "phase": action}

    def inventory(self, lead: threads.Address, resume: str) -> Row:
        p = self.p
        peers = routes(p.config, p.local)
        keys = sorted({self.here, *peers})

        def one(key: str) -> Row:
            try:
                return p.send(key, "inventory", {"lead": list(lead), "resume": resume})
            except _BAD as exc:
                name = peers[key].name if key in peers else "the local installation"
                raise live.Unseen(
                    "live_inventory", f"Cannot verify {name}. Confirm the installed version, project, return route and idle release history."
                ) from exc

        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = dict(zip(keys, pool.map(one, keys), strict=True))
        blocked = [f"{peers[key].name if key in peers else 'Local installation'}: {row['blocked']}" for key, row in rows.items() if "blocked" in row]
        _require(not blocked, " ".join(blocked))
        names = {row["name"]: key for key, row in rows.items()}
        _require(len(names) == len(rows), "Conflicting installation names.")
        publishers = set[str]()
        for key, row in rows.items():
            if key != self.here:
                route = peers[key]
                _require((route.name, route.host, route.limited) == (row["name"], row["host"], row["limited"]), _UNREAD)
            missing = set(row["required"]) - rows.keys()
            _require(not missing, "A known earlier publisher or handover is missing from the verified project.")
            if not row.get("observer") and (not row["limited"] or row["runs"] or row.get("receipt")):
                publishers.add(key)
        inactive = {k for k, r in rows.items() if r.get("observer")}
        _require(not any(set(row.get("authorities", [])) & inactive for row in rows.values()), "An earlier publisher is no longer participating.")
        _require(any(r["available"] for r in rows.values()), "No capable authorized publisher is confirmed.")
        result: Row = dict(
            lead=list(lead),
            scope=p.scope,
            line=p.how.line,
            repo=p.local.repo,
            candidate=p.tip,
            publishers=sorted(publishers),
            members=rows,
            physical_hosts=len({r["host"] for r in rows.values()}),
            sources=[
                "registered checkout",
                "installed launcher",
                "permitted project routes",
                "desk successors",
                "committed release policies",
                "release runs and receipts",
            ],
        )
        copies = [r for r in rows.values() if r.get("targets")]
        if p.how.packaged:
            _require(
                copies and len({_stamp([r["origin"], r["targets"], r["published"], r["receivers"], r["observed"]]) for r in copies}) == 1,
                "The publishers disagree on destination identities or published origin.",
            )
            source = copies[0]
            targets = source["targets"]
            _require(
                all(
                    (not v[0] and k not in names)
                    or (names.get(k) == v[0] and rows[v[0]]["host"] == v[1] and rows[v[0]].get("delivery") == source["observed"][k])
                    for k, v in targets.items()
                ),
                "An intended installation could not confirm its identity.",
            )
            known = source["observed"]
            for copy in copies:
                records = copy["prior"] | copy.get("delivered", {})
                _require(all(known.get(k) == receipt for k, receipt in records.items()), "A recorded installation differs from its destination.")
            if any(r["unpinned"] or r["runs"] for r in rows.values()) or any(not v[0] or v[0] in inactive for v in targets.values()):
                _require(any(r.get("receipt") for r in copies), "There is no verified earlier packaged delivery.")
            result.update(
                origin=source["origin"],
                targets=targets,
                receivers=source["receivers"],
                installations={k: rows[v[0]]["installation"] for k, v in targets.items() if v[0] and v[0] not in inactive},
            )
        earlier = {r["at"] for r in rows.values() if not r.get("observer")} - {p.tip}
        if previous_line := live.unguarded_parent(p.root, p.tip):
            earlier.add(previous_line)
        if p.how.packaged:
            earlier.update(r["published"] for r in copies if r["published"] != p.tip and r["published"] and not live.committed_guard(p.root, r["published"]))
        for r in rows.values():
            if (prior := r.get("prior_run")) and prior["new"] != p.tip and not live.committed_guard(p.root, prior["new"]):
                earlier.add(prior["new"])
        if earlier:
            _require(len(earlier) == 1, "The previous release revisions disagree.")
            old = next(iter(earlier))
            delta = live.guard_change(p.root, old, p.tip)
            previous = [k for k, row in rows.items() if row.get("prior_run", {}).get("verified") and row["prior_run"]["new"] == old]
            _require(len(previous) == 1, "A single authorized previous publisher must confirm its completed release.")
            publisher = previous[0]
            prior = rows[publisher]["prior_run"]
            if p.how.packaged:
                _require(rows[publisher].get("receipt") and rows[publisher]["published"] == old, "No matching previous publication receipt.")
            _, facts = p.check(old, dict(lead=list(lead), scope=p.scope), reviewed=delta["reviewed"])
            result["guard"] = delta | dict(publisher=publisher, receipt=prior, review=guard_review(p, facts, old, delta["reviewed"]))
        return result

    def run(self, confirm: str, as_json: bool) -> int:
        p = self.p
        self.current()
        file = p.folder / "confirming.json"
        claim = dict(pid=os.getpid(), request=token_hex(16))
        with files.exclusive_lock(p.lock):
            prior = _read(file)
            _require(not prior or not processes.alive(prior["pid"]), "The lead already has a commissioning request in progress.")
            _save(file, claim)
        try:
            return self.review(confirm, as_json)
        finally:
            with files.exclusive_lock(p.lock):
                if _read(file) == claim:
                    file.unlink()

    def review(self, confirm: str, as_json: bool) -> int:
        p = self.p
        lead = self.current()
        existing = _read(p.file)
        _require(not p.file.exists() or "forming" in existing, "This project already has a release authority.")
        expected = _read(self.preview)
        if confirm:
            _require(expected and confirm == _stamp(expected), "Review the current inventory and confirm its exact proposal digest.")
        try:
            facts = self.inventory(lead, existing.get("forming", ""))
            _require(self.current() == lead, _NO_LEAD)
            if confirm:
                _require(expected.get("facts") == facts, "The proposal changed. Review the current inventory again.")
        except _BAD:
            with files.exclusive_lock(p.lock):
                if not p.file.exists() and _read(self.preview) == expected:
                    self.preview.unlink(missing_ok=True)
            raise
        with files.exclusive_lock(p.lock):
            current = _read(p.file)
            before = _read(self.preview)
            if not confirm and not current:
                before = dict(facts=facts, challenge=token_hex(16))
                _save(self.preview, before)
            _require(before.get("facts") == facts, "The proposal changed. Review the current inventory again.")
            digest = _stamp(before)
            _require(not current or current.get("forming") == digest, "A different release decision already exists.")
        if not confirm:
            message = (
                "By confirming this exact inventory I attest that it covers all previous publishers, "
                "that older unguarded release paths no longer have access, and that the intended destinations are correct. "
                "If any of these facts cannot be verified, leave this pending."
            )
            if facts.get("guard"):
                message += " I authorize only the reviewed guard addition through the named previous publisher. Every other publisher is excluded and drained."
            result = dict(
                proposal=digest,
                commissioned=False,
                inventory=facts,
                decision=message,
                missing=["Affirmation of complete publisher coverage and effective exclusion of obsolete release access."],
            )
            print(json.dumps(result, indent=None if as_json else 2), flush=True)
            if as_json or not sys.stdin.isatty():
                return 1
            try:
                confirm = input("Type the proposal digest to confirm, or press Enter to decline. ").strip()
            except EOFError, KeyboardInterrupt:
                confirm = ""
            if not confirm:
                with files.exclusive_lock(p.lock):
                    if not p.file.exists() and _read(self.preview) == before:
                        self.preview.unlink(missing_ok=True)
                return 1
            return self.review(confirm, as_json)
        _require(digest == confirm, "The exact preview digest is required.")
        mark = "live.coordinate." + digest
        with files.exclusive_lock(p.lock):
            _require(_read(self.preview) == before and self.current() == lead and _read(p.file) == current, _NO_LEAD)
            if not current:
                _require(not p.joined.exists(), "This installation was already commissioned.")
                desk.note(p.config.state, [mark], time.time())
                _save(p.file, dict(forming=digest, phase="prepare", lead=list(lead)))

        def one(key: str) -> None:
            info = facts["members"][key]
            request = dict(common, proof=_stamp(info))
            if info.get("targets"):
                request.update(installations=facts["installations"])
            reply = p.send(key, phase, request)
            _require(reply == {"phase": phase, "agreement": digest}, _UNREAD)

        common: Row = dict(agreement=digest, lead=list(lead))
        if facts.get("guard"):
            common.update(guard=facts["guard"])
        if p.how.packaged:
            common["publication"] = _stamp([facts["origin"], {k: v[0] for k, v in facts["targets"].items()}, facts["installations"], facts["receivers"]])
        for phase in ("prepare", "activate"):
            record = _read(p.file)
            _require(record.get("forming") == digest and self.current() == lead, _NO_LEAD)
            if phase == "prepare" and record["phase"] == "activate":
                continue
            _require(record["phase"] == phase and desk.world(p.config.state, self.here).mark(mark).seen, _NO_LEAD)
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(one, facts["members"]))
            p.fresh()
            with files.exclusive_lock(p.lock):
                _require(_read(p.file) == record and self.current() == lead, _NO_LEAD)
                if phase == "prepare" and facts.get("guard"):
                    _save(p.file, p.owner(lead, digest))
                    print(
                        json.dumps({"commissioned": False, "guard_ready": True, "proposal": digest})
                        if as_json
                        else "Only the approved initial policy is ready. Run harness live go as the verified lead."
                    )
                    return 0
                if phase == "prepare":
                    _save(p.file, record | {"phase": "activate"})
                else:
                    _save(p.file, p.owner(lead, digest))
        print(json.dumps({"commissioned": True, "proposal": digest}) if as_json else "The verified lead now coordinates this project's releases.")
        return 0


def _observe(config: HarnessPaths, source: Endpoint, ask: Row) -> Row | None:
    if source.environment == ask["target"] or ask["action"] not in (*_SETUP, "witness"):
        return None
    action, data = ask["action"], ask["data"]
    local, root = _local(config, source.repo)
    how = live.plan(root)
    peer = routes(config, local).get(source.environment)
    if not peer or how.staging or how.via or how.on or (how.put and not (peer.limited and how.packaged)):
        return None
    published = places_trip.resolve_ref(root, "refs/remotes/origin/main")
    line = places_trip.resolve_ref(root, how.line) if how.line else ""
    if how.put and (published or line == ask["candidate"] or b"origin" in calm_git.look(root, "remote").splitlines()):
        return None
    confirm(config, local, source, peer)
    proof = dict(nonce=ask["nonce"], digest=_stamp(ask))
    back = dict(ask, action="prove", target=source.environment, source=local._asdict(), nonce=token_hex(16), data=proof)
    response = _exchange(peer, back, shared.ANSWER_S)
    _require(response["result"] == {"valid": True} and _point(response["source"]) == source and response["scope"] == ask["scope"], _UNREAD)
    confirm(config, local, source, peer)
    part = (desk.PART, local.repo)
    world = desk.world(config.state, local.environment)
    lead = world.now(part)
    _require(
        not world.trouble
        and (
            (peer.limited and lead == part)
            or (lead[0] == source.environment and desk.is_thread(lead) and not _held(world, lead) and (action == "witness" or list(lead) == data["lead"]))
        ),
        _NO_LEAD,
    )
    folder = config.state / "live" / local.repo[:16]
    _require(
        not any(
            os.path.lexists(f)
            for f in (
                config.config / "live" / f"{local.repo}.json",
                config.state / "releases" / "last.json",
                *(
                    folder / name
                    for name in ("runs.json", "coordinated", "decision.json", "participation.json", "publishing.json", "result.json", "direct.json", "allowed")
                ),
            )
        )
        and not any(live.busy(folder / name) for name in ("one.lock", "next.lock") if (folder / name).exists())
        and not any(key == part and who[0] == local.environment for _, key, who in world.heirs)
        and not any(old[0] == local.environment and new == lead for old, new in world.moves.items()),
        _UNREAD,
    )
    policy = calm_git.look(root, "show", f"{local.head}:.harness.toml")
    _require(policy == files.read_bytes(root / ".harness.toml") and how == live.plan(root), _UNREAD)
    pins, unpinned, policies = live.previous_publishers(root, local.head, published or "")
    name = neighbours.name_here(config.state)
    _require(name and not pins, "An earlier publishing role needs verification.")
    row = dict(
        observer=True,
        name=name,
        host=local.host,
        limited=peer.limited,
        installation=_stamp([local, _stamp(how), peer.stamp, line, published, hashlib.sha256(policy).hexdigest()]),
        required=[],
        runs=0,
        available=False,
        execute=False,
        pins=pins,
        unpinned=unpinned,
        policies=policies,
    )
    if (version_there.data(config.home) / ".came.json").is_file():
        row["installed"], row["delivery"] = installation_evidence(config)
    if action == "inventory":
        result = row
    elif action == "witness":
        result = dict(installation=row["installation"], delivery=row.get("delivery"))
    else:
        _require(_stamp(row) == data["proof"], _UNREAD)
        result = dict(agreement=data["agreement"], phase=action)
    return dict(source=local._asdict(), scope=ask["scope"], result=result)


def serve(targets: Targets) -> int:
    try:
        ask = shared.hear(0)
        _require(ask["v"] == _VERSION and ask["target"] == threads.machine(), _UNREAD)
        source = _point(ask["source"])
        preparing = ask["preparing"] is True
        config = paths.resolve()
        if (preparing or ask["action"] == "witness") and (seen := _observe(config, source, ask)):
            shared.say(1, dict(v=_VERSION, reply=_stamp(ask), **seen))
            return 0
        project = Project(config, source.repo, targets=targets, preparing=preparing, candidate=ask["candidate"], transfer=True)
        _require(ask["scope"] == project.scope and project.tip == ask["candidate"], _UNREAD)
        if source.environment == project.local.environment:
            _require(preparing and ask["action"] == "inventory" and source == project.local, _UNREAD)
        else:
            route = project.peer(source.environment)
            _require(source.repos == project.local.repos and (source.host, source.project) == (route.host, route.project), _UNREAD)
        proof = {"nonce": ask["nonce"], "digest": _stamp(ask)}
        if not preparing:
            project.remember()
        result = project.act(ask["action"], ask["data"], source, proof)
        reply = dict(source=project.local._asdict(), scope=project.scope, result=result)
    except _BAD:
        return 1
    shared.say(1, dict(v=_VERSION, reply=_stamp(ask), **reply))
    return 0


class Job:
    def __init__(self, project: Project, data: Row) -> None:
        self.project, self.data = project, data
        self.code: int | None = None
        self.before: live.Seen | None = None

    def check(self, seen: live.Seen) -> live.Ready:
        self.before = seen
        return self.project.check(seen.commit, self.data)[0]

    def allow(self, old: str, run: str, step: str) -> None:
        p = self.project
        p.fresh()
        _require(self.data["capability"] and self.data["capability"] == p.capability(self.data["publication"]), "The executor or release resources changed.")
        answer = p.send(self.data["lead"][0], "permit", dict(job=self.data, old=old, run=run, step=step))
        _require(answer == {"permitted": step}, _NO_LEAD)

    @contextmanager
    def start(self, one: live.Run, env: dict[str, str]) -> Generator[None]:
        from harness_core import migration_view

        p = self.project
        state = p.config.state
        _require(self.before and self.before.commit == one.old and one.new == p.tip, _UNREAD)
        _require(live.places(p.root, p.how, p.folder / "seen.log") == self.before, "The running version changed.")
        self.allow(one.old, one.id, "start")
        _, facts = p.check(one.old, self.data)
        if p.how.packaged:
            env["HARNESS_LIVE_JOB"] = self.data["id"]
            _save(p.folder / "publishing.json", dict(job=self.data, old=one.old, run=one.id, local=p.local, resources=p.resources))
        with readings.writing(state), migration_view.writing(state, who_read.store(state)), desk.writing(state), neighbours.writing(state):
            p.fresh()
            _require(landing.said(state, time.time()).facts() == facts.facts() and p.lead() == tuple(self.data["lead"]), _NO_LEAD)
            yield


def publishing(root: Path, commit: str, step: str, targets: Delivery) -> tuple[dict[str, Receipt], set[str]]:
    request = os.environ.get("HARNESS_LIVE_JOB")
    p = Project(paths.resolve(), own_changes.identity(root), root, targets=lambda _: targets, transfer=True)
    record = _read(p.folder / "publishing.json")
    _require(
        request
        and record.get("job", {}).get("id") == request
        and record["resources"] == p.resources
        and _stamp(record["local"]) == _stamp(p.local)
        and p.how.packaged
        and p.tip == commit
        and p.same_destinations(),
        _UNREAD,
    )

    def verify(name: str) -> None:
        key = p.part["targets"][name]
        _require(p.send(key, "identify", {})["installation"] == p.part["installations"][name], "A delivery installation has changed.")

    members = set(p.part["installations"])
    seen: dict[str, Receipt] = {}
    if step != "switch":
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(verify, members))
        seen = targets.observe()
        last = _read(p.config.state / "releases" / "last.json")
        previous = record["job"].get("previous")
        expected = previous or _stamp(p.part["observed"])
        if last:
            _require(not last.get("trouble"), _UNREAD)
            if last.get("commit") == record["old"]:
                recent = {
                    k: Receipt(r["has"], r["stamp"], r["site"], r["operation"]) if previous else _stamp([r["has"], r["stamp"]])
                    for k, r in last["said"].items()
                    if r["target"] == targets.routes[k] and not r["bad"]
                }
                _require(_stamp(recent) == expected, _UNREAD)
            else:
                _require(
                    previous
                    and not p.guard
                    and places_trip.resolve_ref(root, last["commit"]) == last["commit"]
                    and calm_git.look(root, "merge-base", last["commit"], record["old"]).decode().strip() == last["commit"],
                    _UNREAD,
                )
        _require(
            _stamp(seen if previous else {k: v.delivery for k, v in seen.items()}) == expected
            and all(r.commit == record["old"] and r.site == p.part["receivers"][k] for k, r in seen.items()),
            "A previous delivery receipt changed.",
        )
    job = Job(p, record["job"])
    p.check(record["old"], job.data)
    job.allow(record["old"], record["run"], step)
    return seen, members


def run(config: HarnessPaths, root: Path, *, commission: bool, as_json: bool, targets: Targets, scheduled: bool = False, confirm: str = "") -> int:
    try:
        project = Project(config, own_changes.identity(root), root, targets=targets, preparing=commission, transfer=not commission)
        if commission:
            return Commission(project).run(confirm, as_json)
        project.remember()
        result = project.go(scheduled)
        _require(result["new"] == project.tip and result["executor"] and result["operation"] and result["id"], _UNKNOWN)
        if as_json:
            print(json.dumps([{key: result[key] for key in ("operation", "id", "old", "new", "state", "executor")}]))
        else:
            print(f"LIVE-{result['id']} {result['new'][:12]} on {result['executor']}: {result['state']}.")
        return 0 if result["state"] == live.LIVE else 1
    except _BAD as exc:
        reason = exc.said if isinstance(exc, live.Unseen) else "No verified commissioning result. Check the same proposal again." if commission else _UNKNOWN
        if as_json:
            print(json.dumps({"deferred": True, "why": reason} | ({"commissioned": False, "missing": [reason]} if commission else {})))
        else:
            print(reason, file=sys.stderr)
        return 1
