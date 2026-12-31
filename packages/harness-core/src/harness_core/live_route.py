import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex
from typing import NamedTuple, cast

from harness_core import (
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
    readings,
    shared,
    stays,
    threads,
    waits,
    who_hears,
    who_read,
    words,
    workspace_policy,
)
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


def routes(config: HarnessPaths, local: Endpoint) -> dict[str, Route]:
    with neighbours.opened(config.state) as db:
        if not db:
            return {}
        view = neighbours_list.placement(db)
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


_VERSION = 2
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


def _exchange(route: Route, request: Row, limit: float) -> Row:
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


type Targets = Callable[[HarnessPaths], list[str]]


class Project:
    def __init__(self, config: HarnessPaths, repo: str, root: Path | None = None, *, targets: Targets | None = None) -> None:
        self.targets = targets
        self.config = config
        self.local, self.root = _local(config, repo)
        _require(root is None or root.resolve() == self.root, _UNREAD)
        self.folder = live.store(config, self.root).parent
        self.file = self.folder / "decision.json"
        self.lock = self.folder / "decision.lock"
        self.private = config.config / "live" / f"{repo}.json"
        self.part = _read(self.private)
        with workspace_policy.command_scope():
            self.how = live.plan(self.root)
            self.tip = places_trip.resolve_ref(self.root, self.how.line)
            _require(
                self.part.get("project") == self.local.project
                and workspace_policy.load_section(self.root, "live").get("coordination") == "required"
                and self.part.get("line") == self.how.line
                and self.tip
                and (self.tip == self.local.head or all(live.names_commit(x) for x in (self.how.put, self.how.check) if x))
                and live_setup.permitted(config, self.root, self.how),
                _UNREAD,
            )
            self.scope = _stamp([repo, self.tip, self.how, workspace_policy.load_section(self.root, "ways")])
            self.resources = _stamp([self.part, machines.load(config), machines.load(config, "helpers")])

    def remember(self) -> None:
        mark = self.folder / "coordinated"
        if not mark.is_file():
            files.atomic_write(mark, self.local.repo.encode(), replace=False)
        _require(files.read_bytes(mark) == self.local.repo.encode(), _UNREAD)

    def fresh(self) -> None:
        now = Project(self.config, self.local.repo, self.root)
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
            self._matches(record)
            and "retired" not in record
            and "incoming" not in record
            and lead[0] == self.local.environment
            and record["lead"] == list(lead),
            _NO_LEAD,
        )
        return Authority(lead, record["epoch"])

    def _idle(self) -> None:
        _require(
            not live.busy(self.folder / "one.lock")
            and not live.busy(self.folder / "next.lock")
            and not any(x.state in live.OPEN | live.NEXT for x in live.runs(self.config, self.root)),
            "An earlier release or check still needs attention.",
        )

    def drained(self, source: Endpoint) -> Row:
        self.fresh()
        self._idle()
        _require(
            live.committed_guard(self.root, self.local.head)
            and not self.file.exists()
            and not self.private.with_suffix(".spent").exists()
            and (source == self.local or not self.private.with_suffix(".first").exists()),
            "A previous writer or another commission is still possible.",
        )
        return {"idle": True, "executor": self.part.get("execute") is True}

    def commission(self) -> None:
        lead = self.lead()
        _require(lead == desk.me() and lead[0] == self.local.environment, _NO_LEAD)
        first = self.private.with_suffix(".first")
        spent = first.with_suffix(".spent")
        grant = _read(first)
        publishers = set[str](grant.get("publishers", ()))
        _require(
            publishers and grant == {"lead": list(lead), "project": self.local.project, "line": self.how.line, "publishers": sorted(publishers)},
            "The complete prior publisher inventory and first designation are required.",
        )
        local = self.local.environment
        peers = routes(self.config, self.local)
        known = machines.load(self.config)
        check = {
            key
            for key, route in peers.items()
            if not route.limited
            and route.name in known
            and machines.permits(machines.exclusions(self.config, known[route.name]), self.root / ".git")
            and (not self.how.on or self.how.on == route.name)
        }
        check |= publishers - {local}
        _require(check <= peers.keys(), "A previous release machine cannot confirm it has drained.")

        def idle(key: str) -> bool:
            reply = self.send(key, "drain", {"previous": key in publishers})
            return reply.get("idle") is True and (key in publishers or reply.get("executor") is False)

        with ThreadPoolExecutor(max_workers=4) as pool:
            _require(all(pool.map(idle, check)), "A release machine is absent from the commissioning inventory.")
        with files.exclusive_lock(self.lock):
            _require(not self.drained(self.local)["executor"] or local in publishers, "This executor is not in the inventory.")
            _require(self.lead() == lead and _read(first) == grant, _NO_LEAD)
            first.rename(spent)
            _save(self.file, self._owner(lead))

    def _owner(self, lead: threads.Address) -> Row:
        return {"repo": self.local.repo, "line": self.how.line, "lead": list(lead), "epoch": token_hex(16)}

    def _matches(self, data: Row) -> bool:
        return (data.get("repo"), data.get("line")) == (self.local.repo, self.how.line) and bool(data.get("epoch"))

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
        if key == self.local.environment:
            return self.act(action, data, self.local, {})
        route = self.peer(key)
        nonce = token_hex(16)
        ask = dict(v=_VERSION, source=self.local._asdict(), target=key, scope=self.scope, nonce=nonce, action=action, data=data)
        proof = {"nonce": nonce, "digest": _stamp(ask)}
        record = self._request(nonce)
        limit = processes.APART_S if action in ("go", "execute") else shared.ANSWER_S
        if action != "prove":
            _save(
                record,
                dict(
                    proof=proof,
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
            confirm(self.config, self.local, remote, route)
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
                and record["private"] == self.resources
                and record["scope"] == self.scope
                and record["peer"] == source.environment
                and record["stamp"] == self.peer(source.environment).stamp
                and _stamp(record["local"]) == _stamp(self.local)
                and time.time() < record["until"]
                and processes.alive(record["pid"]),
                "The originating request is no longer current.",
            )
            if record["once"]:
                self._request(data["nonce"]).unlink()
            return {"valid": True}
        self.prove(source, proof)
        if action == "drain":
            if self.part.get("execute") is False and data.get("previous") is False:
                return {"idle": True, "executor": False}
            return self.drained(source)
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
            list(lead) == data["lead"] and source.environment == lead[0] and self._matches(data) and set(data) == {"repo", "line", "lead", "epoch"},
            _NO_LEAD,
        )
        with files.exclusive_lock(self.lock):
            record = _read(self.file)
            _require(self._matches(record) and not record.get("job") and self.lead() == lead, _NO_LEAD)
            if "retired" not in record:
                self._idle()
                _require(record["lead"][0] == self.local.environment, _NO_LEAD)
                record["retired"] = data
                _save(self.file, record)
            _require(record["retired"] == data, "A different successor was already confirmed.")
            return {"retired": data, "last": record.get("last")}

    def holder(self, lead: threads.Address) -> Row:
        _require(lead[0] == self.local.environment, _NO_LEAD)
        with files.exclusive_lock(self.lock):
            record = _read(self.file)
            if self._matches(record) and "retired" not in record:
                if record["lead"] != list(lead):
                    _require(record["lead"][0] == lead[0] and not record.get("job") and self.lead() == lead, _NO_LEAD)
                    self._idle()
                    record.update(self._owner(lead))
                    _save(self.file, record)
                return record
            _require(not record or self._matches(record) or "incoming" in record, _NO_LEAD)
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
                proposed = dict(owner=self._owner(lead), previous=next(iter(previous)))
                record["incoming"] = proposed
                _save(self.file, record)
        new: Row = proposed["owner"]
        _require(new["lead"] == list(lead) and self._matches(new), _NO_LEAD)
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
        return min(eligible, key=lambda result: _stamp([self.scope, result[0]]))

    def publication(self) -> str:
        if not self.how.packaged:
            return ""
        _require(self.part.get("origin") and self.part.get("targets"), "The approved origin or destination set is unknown.")
        return _stamp([self.part["origin"], self.part["targets"]])

    def can_execute(self) -> bool:
        if self.part.get("execute") is not True or (self.how.on and self.how.on != neighbours.name_here(self.config.state)):
            return False
        if self.how.packaged:
            from harness_core import pulls_ask

            return bool(
                self.targets
                and self.part.get("targets")
                and sorted(self.targets(self.config)) == self.part["targets"]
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
                choice, capability = self._executor(lead)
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
        with files.exclusive_lock(self.lock):
            _require(_read(self.file) == record and record["lead"] == list(self.lead()), _NO_LEAD)
            if step == "start":
                _require(record["phase"] == "reserved", "That release has already started.")
                record.update(old=old, run=run)
            else:
                _require((record["old"], record["run"]) == (old, run) and record["phase"] == {"publish": "start", "distribute": "publish"}[step], _UNKNOWN)
            record["phase"] = step
            _save(self.file, record)
        return {"permitted": step}

    def check(self, old: str, job: Row) -> tuple[live.Ready, landing.Said]:
        state = self.config.state
        _require(OID.fullmatch(old) and self.scope == job["scope"], _UNREAD)
        who_read.hears(state, now := time.time())
        commits = live.between(self.root, old, self.tip)
        facts = landing.said(state, now, commits)
        ready = live.ready(self.config, self.root, self.how, old, now, tip=self.tip, facts=facts)
        _require(ready.commit == self.tip, "The complete candidate is not approved.")
        world = facts.world
        lines = [x for x in world.lines if x.tip in commits and not x.note]
        units = {w.unit for w in facts.words if any(key.rpartition("..")[2] in commits for key in w.ids)}
        lead = self.lead(world)
        _require(
            list(lead) == job["lead"]
            and live_setup.permitted(self.config, self.root, self.how, world)
            and not facts.missing_returns.intersection(commits)
            and all(x.ready and not world.dropped(x) and (not world.dealt(x) or world.mark(x.key).said in (desk.LANDED, desk.LIVE)) for x in lines)
            and not landing.Lands(self.config, self.root).held(facts, landing.Piece(self.tip, lines))
            and not any(
                a.kind == desk.DONT and world.open(a) and (a.unit in units or a.unit == "LIVE" and lead in (world.now(a.sender), world.now(a.lead)))
                for a in world.asks
            ),
            "The release has a hold or changed authority.",
        )
        return ready, facts

    def execute(self, source: Endpoint, data: Row) -> Row:
        _require(
            data["lead"] == list(self.lead())
            and data["lead"][0] == source.environment
            and data["executor"] == self.local.environment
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
        _save(self.folder / "result.json", result)
        return result


def serve(targets: Targets) -> int:
    try:
        ask = shared.hear(0)
        _require(ask["v"] == _VERSION and ask["target"] == threads.machine(), _UNREAD)
        source = _point(ask["source"])
        project = Project(paths.resolve(), source.repo, targets=targets)
        _require(ask["scope"] == project.scope and source.environment != project.local.environment, _UNREAD)
        route = project.peer(source.environment)
        _require(source.repos == project.local.repos and (source.host, source.project) == (route.host, route.project), _UNREAD)
        proof = {"nonce": ask["nonce"], "digest": _stamp(ask)}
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


def publishing(root: Path, commit: str, step: str, targets: list[str]) -> None:
    request = os.environ.get("HARNESS_LIVE_JOB")
    if not request and not live.coordinated(root):
        return
    p = Project(paths.resolve(), own_changes.identity(root), root, targets=lambda _: targets)
    record = _read(p.folder / "publishing.json")
    _require(
        request
        and record.get("job", {}).get("id") == request
        and record["resources"] == p.resources
        and _stamp(record["local"]) == _stamp(p.local)
        and p.how.packaged
        and p.tip == commit
        and sorted(targets) == p.part.get("targets"),
        _UNREAD,
    )
    job = Job(p, record["job"])
    p.check(record["old"], job.data)
    job.allow(record["old"], record["run"], step)


def run(config: HarnessPaths, root: Path, *, commission: bool, as_json: bool, targets: Targets, scheduled: bool = False) -> int:
    import sys

    try:
        project = Project(config, own_changes.identity(root), root, targets=targets)
        project.remember()
        if commission:
            project.commission()
            print(json.dumps({"commissioned": True}) if as_json else "The verified lead now coordinates this project's releases.")
            return 0
        result = project.go(scheduled)
        _require(result["new"] == project.tip and result["executor"] and result["operation"] and result["id"], _UNKNOWN)
        if as_json:
            print(json.dumps([{key: result[key] for key in ("operation", "id", "old", "new", "state", "executor")}]))
        else:
            print(f"LIVE-{result['id']} {result['new'][:12]} on {result['executor']}: {result['state']}.")
        return 0 if result["state"] == live.LIVE else 1
    except _BAD as exc:
        reason = exc.said if isinstance(exc, live.Unseen) else _UNKNOWN
        if as_json:
            print(json.dumps({"deferred": True, "why": reason}))
        else:
            print(reason, file=sys.stderr)
        return 1
