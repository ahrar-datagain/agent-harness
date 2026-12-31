from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path
from typing import NamedTuple, Protocol, cast

from harness_core import (
    board,
    content,
    desk,
    goes_on,
    migration_view,
    neighbours_list,
    own_changes,
    parity,
    paths,
    readings,
    return_range,
    review_evidence,
    review_repairs,
    shared,
    t3_runs,
    threads,
    who_hears,
    who_read,
)
from harness_core.leak.repository import git, oid
from harness_core.neighbours import Row
from harness_core.threads import Address
from harness_core.trip import Machine

WAIT = "The original comparison, its assignment, review or current permission could not be confirmed."


def _stamp(value: object) -> str:
    return hashlib.sha256(neighbours_list.text(value).encode()).hexdigest()


def require(ok: object) -> None:
    if not ok:
        raise desk.No("return_unconfirmed", WAIT)


class Nomination(NamedTuple):
    repo: str
    writer: Address
    captain: Address
    lead: Address
    unit: str
    ticket: str
    key: str
    at: float
    branch: str
    scope: return_range.Range

    @property
    def actors(self) -> tuple[Address, ...]:
        return self.writer, self.captain, self.lead

    @property
    def tip(self) -> str:
        return self.scope.tip

    @property
    def name(self) -> str:
        return "comparison." + self.key

    def fields(self) -> Row:
        return {**self._asdict(), "scope": self.scope._asdict()}


def _address(value: object) -> Address:
    require(type(value) in (tuple, list))
    machine, thread = cast(tuple[str, str], value)
    require(all(type(s) is str and re.fullmatch(r"[\w.:%@=+/-]{1,300}", s, re.ASCII) for s in (machine, thread)))
    return machine, thread


def nominated(row: Row) -> Nomination:
    require(row.keys() == set(Nomination._fields))
    require(type(row["scope"]) is dict)
    scope = return_range.Range(**row["scope"])
    require(type(scope.commits) in (tuple, list))
    scope = scope._replace(commits=tuple(scope.commits))
    scope.check()
    names = {key: _address(row[key]) for key in ("writer", "captain", "lead")}
    n = Nomination(row["repo"], names["writer"], names["captain"], names["lead"], row["unit"], row["ticket"], row["key"], row["at"], row["branch"], scope)
    require(all(desk.is_thread(who) for who in n.actors))
    require(len({x[0] for x in n.actors}) == 3 and len({x[1] for x in n.actors}) == 3)
    require(len(oid(n.repo)) == len(n.tip) and type(n.at) is float and math.isfinite(n.at) and n.at > 0)
    require(all(type(x) is str and x and x.isprintable() and x == x.strip() for x in (n.unit, n.ticket, n.branch)))
    require(n.key == desk.key(n.writer[1], n.unit) and threads.TICKET.fullmatch(n.ticket))
    return n


def _active(world: desk.World, who: Address, repo: str) -> None:
    require(world.now(who) == who and who not in world.queue_held | world.done | world.moving | world.children)
    require(world.states.get(who) in desk.WORKS | desk.ENDED and repo in world.repos.get(who, ()))
    require(not world.machines.get(who[0], "unknown") and who[0] not in world.unread | world.unseen | world.lost.keys())


def _opposed(n: Nomination, its: readings.Known, words: list[who_read.Word]) -> None:
    world = its.world
    require(not world.trouble and not world.dealt(_line(n, "")))
    require(not any(its.stopped(actor, n.unit) for actor in n.actors))
    require(all(actor not in world.done and world.states.get(actor) not in threads.BY_HAND for actor in n.actors))
    require(all(world.now(actor) == actor and actor not in world.queue_held | world.moving for actor in n.actors))
    require(not any(x.kind == desk.DONT and world.open(x) and (x.unit == n.unit or x.sender in n.actors or x.lead in n.actors) for x in world.asks))
    plan = its.plan(n.captain, n.unit)
    require(not plan or plan.target == readings.ANY and not plan.joined)
    commits = set(n.scope.commits)
    require(not commits.intersection(its.successors))
    require(not any(x.state in (readings.FIX, readings.VOID) and (x.tip in commits or (x.repo, x.unit) == (n.repo, n.unit)) for x in its.readings))
    require(not any(x != world.newest.get((n.writer, n.unit)) and x.tip in commits for x in world.lines))
    require(not any(x.tip in commits or (x.repo, x.unit) == (n.repo, n.unit) for x in its.with_history(words).retained))
    active = {r.id for r in its.readings if r.tip == n.tip and r.writer == n.writer and r.unit == n.unit}
    require(
        not any(
            (x.unit == n.unit or any(name.rpartition("..")[2] in commits for name in x.ids)) and (not x.yes or not x.order or x.order.id not in active)
            for x in words
        )
    )
    require(not any(x.sender != n.writer and x.ready and x.unit == n.unit and desk.repo_of(world, x) == n.repo for x in world.lines))


def _known(state: Path, n: Nomination) -> readings.Known:
    world = desk.world(state, threads.machine())
    require(who_hears.fresh(world, also=[who[1] for who in n.actors if who[0] == world.here]))
    its = readings.known(state, world, world.at, n.scope.commits)
    with migration_view.opened(desk.store(state)) as db:
        if db and (stored := migration_view.kept(db, n.name).get(n.name)):
            require(nominated(stored["scope"]) == n)
    with migration_view.opened(readings.store(state)) as db:
        if not db:
            raise desk.No("return_unknown", WAIT)
        names = json.dumps(["", *(who[1] for who in n.actors if who[0] == world.here)])
        stops = """SELECT who,unit,stops,at FROM json_each(?) j CROSS JOIN reading_stops s ON s.who=j.value AND s.unit IN('',?)"""
        its.stops.extend(readings.Stop((world.here, who), unit, bool(stop), at) for who, unit, stop, at in db.execute(stops, (names, n.unit)))
    words, missing = who_read.heard(state, world.at)
    require(not any(x.itself or x.machine for x in missing))
    _opposed(n, its, words)
    return its


def _line(n: Nomination, text: str) -> desk.Line:
    return desk.Line(n.writer, n.unit, n.captain, True, text, "", n.branch, n.tip, "", n.at, n.at, route=desk.FOLLOW, said=n.at, ticket=n.ticket)


def _shown(state: Path, n: Nomination) -> tuple[board.Shown, float]:
    with migration_view.opened(desk.store(state)) as db:
        if not db:
            raise desk.No("return_unknown", WAIT)
        sql = """SELECT s.people, s.before, s.now, e.rows, s.at, e.at FROM desk_handed h
                 JOIN desk_shown s USING (thread,unit,tip)
                 LEFT JOIN desk_examples e USING (thread,unit,tip)
                 WHERE h.thread=? AND h.unit=? AND h.tip=? AND h.at=? AND s.at>=h.at"""
        row = db.execute(sql, (n.writer[1], n.unit, n.tip[: board.SHORT], n.at)).fetchone()
        require(row and row[0] and row[1] and row[2])
        rows = tuple(tuple(item) for item in json.loads(row[3] or "[]"))
        shown = board.Shown(row[0], row[1], row[2], rows)
        require(len(shown.rows) <= board.COMPARISONS and all(len(item) == 3 for item in shown.rows))
        require(all(board.fits(text) == text for text in [shown.people, *(cell for item in shown.rows for cell in item)]))
        require(
            all(
                len(text.splitlines()) <= board.ROWS + 1 and all(line.isprintable() and len(line) <= board.WIDTH for line in text.splitlines())
                for text in shown[1:3]
            )
        )
        return shown, row[4] if row[4] == row[5] else 0.0


def _decisions(state: Path, n: Nomination, its: readings.Known, hand: readings.Hand) -> Row:
    commits = set(n.scope.commits)
    decisions = [r for r in its.readings if r.tip in commits or (r.repo, r.unit) == (n.repo, n.unit)]
    sql = """SELECT id, halted, own FROM readings WHERE thread=? AND unit=?
             UNION SELECT r.id,r.halted,r.own FROM json_each(?) j CROSS JOIN readings r INDEXED BY readings_once
                   ON r.tip=j.value AND r.state <> 'void'"""
    with migration_view.opened(readings.store(state)) as db:
        if not db:
            raise desk.No("return_unknown", WAIT)
        orders = db.execute(sql, (n.writer[1], n.unit, json.dumps(n.scope.commits))).fetchall()
    require(len(decisions) <= 1 and orders == [(r.id, 0, "") for r in decisions])
    require(not hand.ends and not hand.avoid and not hand.causes)
    require(not hand.next or not decisions and not hand.began and not hand.over)
    if not decisions:
        require(not hand.over and not hand.began and not hand.about.get("order"))
        return {}
    review = decisions[0]
    require(
        (review.writer, review.unit, review.lead, review.repo, review.ticket, review.base, review.tip, review.handed)
        == (n.writer, n.unit, n.captain, n.repo, n.ticket, n.scope.base, n.tip, n.at)
    )
    require(review.state in (readings.OPEN, readings.GO) and review.round == review.attempt == 1 and not review.also and not review.replacement)
    require(review.began == hand.began and n.at <= review.at <= review.began <= its.world.at)
    require(
        review.state == readings.OPEN
        and not review.ended
        and not hand.over
        or review.state == readings.GO
        and review.began <= review.ended <= hand.over <= its.world.at
    )
    require(re.fullmatch("[a-f0-9]{8}", review.id) and review.reader[1] == readings.OURS + review.id and review.reader not in n.actors)
    require(review.form in (readings.ORDINARY_FORM, readings.REPRODUCE_FORM) and hand.about["order"].get(review.id) == [])
    target = review.target
    require(review.model == f"{target['providerInstanceId']}/{target['model']}" and target.get("environmentId", review.reader[0]) == review.reader[0])
    require(not (required := goes_on.required()) or required == target["providerInstanceId"])
    require(its.world.now(review.reader) == review.reader)
    from harness_core import fresh_readers

    task = fresh_readers.issued_task(state, hand, review)
    return {key: getattr(review, key) for key in ("id", "state", "reader", "model", "at", "began", "ended", "form")} | {
        "findings": _stamp(review.found),
        "task": _stamp(task),
        "project": target.get("projectId", ""),
        "options": _stamp(target.get("options", {})),
        "target": _stamp(target),
    }


def _source(config: paths.HarnessPaths, project: str, n: Nomination) -> tuple[Path, Row, readings.Hand]:
    from harness_core import fresh_readers

    state = config.state
    its = _known(state, n)
    world = its.world
    _active(world, n.writer, n.repo)
    writer = n.writer[1]
    title, assigned = desk.begun([writer])[writer]
    require(world.here == n.writer[0] and assigned == n.captain and title.partition(" · ")[0].casefold() == "writer")
    require(world.led.get(n.writer) == n.captain and 0 < world.noted.get(n.writer, 0) <= n.at)
    hand = fresh_readers.original(state, writer, n.tip)
    require(review_repairs.submitted(its, hand))
    line = world.newest[n.writer, n.unit]
    require(not line.original and line.route == desk.FOLLOW and line.branch == n.branch and line.key == n.key)
    require((line.sender, line.lead, line.tip, line.ticket) == (n.writer, n.captain, n.tip, n.ticket))
    own = world.mark(f"own:{line.key}.{n.tip}")
    require(not own.over and n.at <= line.at <= world.at and own.seen == line.said == n.at == hand.at == hand.about["said"])
    about, piece = hand.about, hand.about["piece"]
    require((hand.unit, hand.lead, about["project"], about["ticket"]) == (n.unit, n.captain, project, n.ticket))
    require(not about.get("retired") and not about.get("sharing") and not about.get("integration") and not about.get("merged"))
    require((piece["repo"], piece["base"], piece["tip"], piece["older"]) == (n.repo, n.scope.base, n.tip, sorted(n.scope.commits[:-1])))
    require(all(piece[k] == getattr(line, k) for k in ("text", "unchecked", "file", "asked", "seen", "different")))
    require(review_evidence.rooted(piece["folder"]))
    root = Path(piece["folder"])
    require((writer, project, str(root)) in review_evidence.writer_projects([writer], time.monotonic() + 1))
    require(root.resolve() == root and t3_runs.working_in([str(root)]).get(str(root)) == [writer])
    require(git(root, "rev-parse", "--show-toplevel", "HEAD", "--abbrev-ref", "HEAD", env=content.ENV).decode().splitlines() == [str(root), n.tip, n.branch])
    base, commits, made = own_changes.began(root, n.branch, n.tip)
    require(made and own_changes.identity(root) == n.repo and base == n.scope.base and commits == set(n.scope.commits))
    made_here = own_changes.read_log(parity.ref_moves(root, "HEAD")).made
    require(all(key in made_here and made_here[key] <= n.at for key in commits))
    mends = review_repairs.from_commits(root, n.repo, [hand])[writer, n.tip]
    require(not any(mends.values()) and piece.get("mends") == mends)
    review = _decisions(state, n, its, hand)
    shown, recorded = _shown(state, n)
    if review.get("state") == readings.GO and recorded == review["ended"]:
        review["example"] = _stamp([shown.people, shown.rows])
    return (
        root,
        {
            "shown": shown,
            "review": review,
            "record": _stamp([line._replace(at=n.at, when=n.at), own, about["piece"], about["models"], world.noted[n.writer], shown.before, shown.now]),
        },
        hand,
    )


def _captain(state: Path, n: Nomination) -> None:
    world = _known(state, n).world
    _active(world, n.captain, n.repo)
    require(world.here == n.captain[0] and who_hears.leads(world, n.captain) == n.lead)
    require(world.now((desk.PART, n.repo)) == n.lead and n.captain in who_hears.subjects(world, n.lead, [n.repo]))
    launch = world.launches.get(n.writer)
    require(launch and launch[0] == n.captain and 0 < launch[1] <= n.at)
    require(world.now(n.writer) == n.writer and not who_hears.disputes(world).keys() & set(n.actors))


def _review(state: Path, project: str, n: Nomination, vote: Row) -> str:
    reader = _address(vote["reader"])
    require(reader[0] == threads.machine() and reader not in n.actors and reader[1] == readings.OURS + vote["id"])
    its = _known(state, n)
    world = its.world
    _active(world, reader, n.repo)
    require(not its.stopped(reader, n.unit))
    require(not any(x.kind == desk.DONT and world.open(x) and reader in (x.sender, x.lead) for x in world.asks))
    (turn,) = review_evidence.returned({reader[1]})
    name, owner, _, _, _, run, ordinal, status, began, asked, prompt, _, answer, raw, _, _, completed = turn
    require(name == reader[1] and owner == project and vote["project"] in ("", project) and ordinal == 1 and run and asked == run)
    require(readings.seconds(began) == vote["began"] and _stamp(prompt) == vote["task"])
    execution = json.loads(raw)
    model = execution["modelSelection"]
    require(execution.get("executedModel") in (None, model["model"]) and execution.get("providerInstanceId", model["instanceId"]) == model["instanceId"])
    require(vote["model"] == f"{model['instanceId']}/{model['model']}")
    options: list[Row] = model.get("options", [])
    require(type(options) is list and _stamp({item["id"]: item["value"] for item in options}) == vote["options"])
    required = goes_on.required()
    require(not required or model["instanceId"] == required)
    if vote["state"] == readings.OPEN:
        require(status in desk.WORKS and world.states.get(reader) in desk.WORKS and not completed and not answer)
        return ""
    require(status == world.states.get(reader) == "completed" and vote["began"] <= readings.seconds(completed) <= vote["ended"] <= time.time())
    outcome = readings.verdict(answer, vote["id"], n.tip, vote["form"], complete=True, base=n.scope.base)
    require(outcome.state == readings.GO and _stamp(outcome.found) == vote["findings"])
    require(vote.get("example") == (_stamp([outcome.shown.people, outcome.shown.rows]) if outcome.shown.people else None))
    order = review_evidence.Order(name, n.tip, n.scope.base, readings.GO, vote["began"], n.ticket, n.unit, project, "")
    require(review_evidence.marked(prompt, vote["id"], order))
    require(re.findall(r"VERDICT ([a-f0-9]{8}) (GO|FIX) ([0-9a-f]{40,64})", answer.replace("*", "").replace("`", "")) == [(vote["id"], "GO", n.tip)])
    return _stamp([name, run, prompt, answer, raw, completed])


class _Endpoint(Protocol):
    environment: str
    repo: str
    project: str
    repos: tuple[str, ...]
    head: str

    host: str
    checkout: str


class _Route(Protocol):
    stamp: str
    limited: bool
    machine: Machine


class _Authority(Protocol):
    lead: Address
    epoch: str


class Project(Protocol):
    root: Path
    local: _Endpoint
    scope: str
    resources: str
    part: Row

    def peer(self, key: str) -> _Route: ...

    def fresh(self) -> object: ...
    def authority(self) -> _Authority: ...


def _project(config: paths.HarnessPaths, repo: str) -> Project:
    return cast(Project, import_module("harness_core.live_route").Project(config, repo))


def _policy(project: Project) -> str:
    from harness_core import workspace_policy

    with workspace_policy.command_scope():
        return _stamp([project.part["agreement"], *(workspace_policy.load_section(project.root, name) for name in ("live", "ways"))])


def _endpoint(project: Project) -> Row:
    local = project.local
    return dict(
        environment=local.environment,
        host=local.host,
        project=local.project,
        repos=list(local.repos),
        repo=local.repo,
        checkout=local.checkout,
        head=local.head,
    )


def _gate(config: paths.HarnessPaths, project: Project, n: Nomination) -> str:
    from harness_core import live, live_setup

    authority = project.authority()
    require(authority.lead == n.lead and authority.epoch and project.local.environment == n.lead[0])
    how = live.plan(project.root)
    require(how.line and not how.line.startswith(live.REMOTE) and not how.staging and not how.via and live.mine(config, how))
    require(git(project.root, "symbolic-ref", "HEAD", env=content.ENV).decode().strip() == "refs/heads/" + how.line)
    require(return_range.on_line(project.root, n.scope.base, project.local.head))
    its = _known(config.state, n)
    _active(its.world, n.lead, n.repo)
    require(its.world.now((desk.PART, n.repo)) == n.lead and live_setup.permitted(config, project.root, how, its.world))
    commits = set(n.scope.commits)
    require(not any(x.tip in commits or (x.unit, x.repo) == (n.unit, n.repo) for x in its.readings))
    require(not any(x.key == n.key or x.tip in commits for x in its.world.lines))
    return str(authority.epoch)


def _route(config: paths.HarnessPaths, project: Project, env: str, remote: Row | None = None) -> _Route:
    api = import_module("harness_core.live_route")
    route = project.peer(env)
    if remote is not None:
        peer = api.Endpoint(**{**remote, "repos": tuple(remote["repos"])})
        require(peer.environment == env and peer.repo == project.local.repo and peer.repos == project.local.repos)
        api.confirm(config, project.local, peer, route)
    return route


def _call(config: paths.HarnessPaths, project: Project, env: str, request: Row) -> tuple[Row, bytes]:
    from threading import Timer

    from harness_core.processes import finish_group

    route = _route(config, project, env)
    require(len(json.dumps(request)) < shared.LARGEST - 1024)
    line = shared.begin(route.machine, "return --peer", of="desk")
    exchanges = 4 if request.get("action") == "source" else 2 if request.get("dispatch") else 1
    timer = Timer(exchanges * shared.ANSWER_S, finish_group, (line,))
    timer.start()
    try:
        assert line.stdin and line.stdout
        with line.stdin, line.stdout:
            shared.say(line.stdin.fileno(), request)
            line.stdin.close()
            answer = shared.hear(line.stdout.fileno())
            require(answer.get("v") == 1 and answer.get("request") == _stamp(request))
            size = answer["bytes"]
            require(type(size) is int and 0 <= size <= shared.LARGEST)
            data = shared.exactly(line.stdout.fileno(), size)
            require(not line.stdout.read(1) and line.wait(timeout=shared.ANSWER_S) == 0)
    finally:
        timer.cancel()
        finish_group(line)
        timer.join()
    require(_route(config, project, env, answer["endpoint"]) == route)
    return answer, data


def _challenge(state: Path, token: str) -> Path:
    require(re.fullmatch("[0-9a-f]{64}", token))
    return state / "desk" / "requests" / token


def _ask(config: paths.HarnessPaths, project: Project, n: Nomination, epoch: str, who: Address, action: str, **fields: object) -> tuple[Row, bytes]:
    from secrets import token_hex

    from harness_core import files

    token = token_hex(32)
    path = _challenge(config.state, token)
    request = {
        "v": 1,
        "policy": _policy(project),
        "token": token,
        "gate": _endpoint(project),
        "scope": n.fields(),
        "action": action,
        "to": who[0],
        "args": fields,
    }
    files.ensure_private_dir(path.parent, base=config.state)
    proof = [_stamp(request), epoch, time.time(), who[0], project.peer(who[0]).stamp, project.resources, os.getpid()]
    files.atomic_write(path, json.dumps(proof).encode())
    try:
        return _call(config, project, who[0], request)
    finally:
        path.unlink(missing_ok=True)


def _confirm(config: paths.HarnessPaths, project: Project, n: Nomination, request: Row) -> Row:
    path = _challenge(config.state, request["token"])
    from harness_core import processes

    digest, epoch, at, peer, stamp, resources, pid = json.loads(path.read_bytes())
    require(peer == request["endpoint"]["environment"] and project.resources == resources and processes.alive(pid))
    require(project.peer(peer).stamp == stamp)
    dispatch = request.get("dispatch") is True
    require(request["check"] == digest and 0 <= time.time() - at < (2 if dispatch else 1) * shared.ANSWER_S)
    require(_gate(config, project, n) == epoch)
    _route(config, project, request["endpoint"]["environment"], request["endpoint"])
    if dispatch:
        require(peer == n.writer[0])
        _ask(config, project, n, epoch, n.captain, "captain")
        require(_gate(config, project, n) == epoch and project.peer(peer).stamp == stamp)
    require(path.is_file())
    return {"check": digest}


def _respond(config: paths.HarnessPaths, project: Project, n: Nomination, request: Row) -> tuple[Row, bytes]:
    require(request["policy"] == _policy(project))
    if "check" in request:
        return _confirm(config, project, n, request), b""
    action, values = request["action"], request["args"]
    here = request["to"]
    require(here == project.local.environment and request["gate"]["environment"] == n.lead[0])
    check = _stamp(request)
    back = {"v": 1, "policy": _policy(project), "scope": n.fields(), "token": request["token"], "check": check, "endpoint": _endpoint(project)}
    confirmed, empty = _call(config, project, n.lead[0], back)
    require(not empty and confirmed["endpoint"] == request["gate"] and confirmed["check"] == check)
    if action == "captain" and here == n.captain[0]:
        _captain(config.state, n)
        if values:
            _remember(config.state, n, values)
        return {}, b""
    if action == "review":
        return {"result": _review(config.state, project.local.project, n, values["vote"])}, b""
    require(action in ("source", "again") and here == n.writer[0])
    with migration_view.opened(desk.store(config.state)) as db:
        sql = "SELECT ready,tip,said FROM desk_lines WHERE thread=? AND unit=?"
        current = db.execute(sql, (n.writer[1], n.unit)).fetchone() if db else None
    if current and current[2] >= n.at and current != (1, n.tip, n.at):
        return {"ended": True}, b""
    root, result, hand = _source(config, project.local.project, n)
    require(content.common(root) == content.common(project.root))
    if values:
        require(values["source"] == _stamp([_endpoint(project), result["record"]]))
        require(values["shown"] == _stamp(result["shown"]) or result["review"].get("example"))
        require(not values["issued"] or result["review"].get("id") == values["issued"])
    raw = return_range.pack(root, n.scope) if action == "source" else b""
    if not result["review"] and action == "source":
        from harness_core import fresh_readers

        def confirm() -> None:
            checked, _ = _call(config, project, n.lead[0], {**back, "dispatch": True})
            require(checked["check"] == check and checked["endpoint"] == request["gate"])
            project.fresh()
            current = _known(config.state, n)
            _active(current.world, n.writer, n.repo)
            require(review_repairs.submitted(current, hand) and current.world.newest[n.writer, n.unit].said == n.at)
            require(git(root, "rev-parse", "HEAD", "--abbrev-ref", "HEAD", env=content.ENV).decode().splitlines() == [n.tip, n.branch])

        def still_current() -> None:
            project.fresh()
            _, current, _ = _source(config, project.local.project, n)
            require(current == result)

        fresh_readers.comparison(config, hand, confirm, still_current)
        _, result, _ = _source(config, project.local.project, n)
    vote = result["review"]
    if vote and _address(vote["reader"])[0] == here:
        result["proof"] = _review(config.state, project.local.project, n, vote)
    return {"result": result}, raw if result["review"].get("state") == readings.GO else b""


def serve() -> None:
    config = paths.resolve()
    request = shared.hear(0)
    require(type(request["v"]) is int and request["v"] == 1)
    n = nominated(request["scope"])
    project = _project(config, n.repo)
    result, raw = _respond(config, project, n, request)
    project.fresh()
    shared.say(1, {"v": 1, "request": _stamp(request), "endpoint": _endpoint(project), "bytes": len(raw), **result})
    view = memoryview(raw)
    while view:
        view = view[os.write(1, view) :]


def _remember(state: Path, n: Nomination, evidence: Row) -> None:
    from harness_core import files

    shown, review = evidence["shown"], evidence["review"]
    if "example" in review:
        require(evidence["proof"] and review["state"] == readings.GO and review["example"] == _stamp([shown[0], shown[3]]))
    files.ensure_private_dir(state / "desk" / "requests", base=state)
    with desk.writing(state) as db:
        records = migration_view.kept(db, n.name)
        new = {"scope": n.fields(), "evidence": evidence}
        if old := records.get(n.name):
            require(nominated(old["scope"]) == n)
            last = old["evidence"]
            require(
                last["request"] == evidence["request"]
                and last["identity"] == evidence["identity"]
                and (not last["proof"] or last["proof"] == evidence["proof"])
            )
            if prior := last["review"]:
                require(review and all(review[k] == v for k, v in prior.items() if k not in ("ended", "state", "findings")))
                require(prior["state"] == readings.OPEN or prior == review)
            if last == evidence:
                return
            if last["shown"] != shown:
                require("example" in review and not last["proof"] and last["shown"][1:3] == shown[1:3])
                new["writer"] = last["shown"]
        neighbours_list.keep_all(db, time.time(), {n.name: new})


def visible(state: Path, world: desk.World, who: Address) -> Iterator[desk.Line]:
    if not (state / "desk" / "requests").is_dir():
        return
    with migration_view.opened(desk.store(state)) as db:
        if not db:
            return
        rows = db.execute("SELECT said FROM kept WHERE name GLOB 'comparison.*' AND at>?", (world.at - desk.KEPT_S,)).fetchall()
    for (raw,) in rows:
        saved = json.loads(raw)
        n = nominated(saved["scope"])
        if who not in (n.captain, n.lead) or world.now(who) != who or world.now((desk.PART, n.repo)) != n.lead:
            continue
        entry = saved["evidence"]
        people, before, now, examples = entry["shown"]
        status = entry["review"].get("state", "waiting")
        item = dict(thread=n.writer[1], unit=n.unit, tip=n.tip[: board.SHORT], at=n.at, people=people, before=before, now=now, rows=examples)
        if n.writer[0] not in world.machines:
            world.boards.setdefault(n.writer[0], (0, {"handed": []}))[1]["handed"].append(item)
        yield _line(n, f"{people} · review {status} · {n.key} at {n.at}")


class Checked(NamedTuple):
    nomination: Nomination
    epoch: str
    evidence: Row
    project: Project
    before: float

    def line(self) -> desk.Line:
        return _line(self.nomination, self.evidence["shown"][0])

    def add(self, world: desk.World) -> None:
        n = self.nomination
        require(world.here == n.lead[0] and n.writer[0] not in world.machines and n.writer[0] not in world.readings)
        require(not any(x.key == n.key or x.tip == n.tip for x in world.lines))
        vote = self.evidence["review"]
        require(vote["state"] == readings.GO)
        line = self.line()
        world.lines.append(line)
        world.marks[f"own:{line.key}.{line.tip}"] = desk.Mark(line.at, 0, n.repo, line.at)
        world.repos[n.writer] = (n.repo,)
        world.led[n.writer] = n.captain
        row = dict(
            id=vote["id"],
            thread=n.writer[1],
            lead=neighbours_list.join(n.captain),
            unit=n.unit,
            repo=n.repo,
            base=n.scope.base,
            tip=n.tip,
            reader=neighbours_list.join(_address(vote["reader"])),
            model=vote["model"],
            state=readings.GO,
            round=1,
            attempt=1,
            at=vote["at"],
            began=vote["began"],
            ended=vote["ended"],
            handed=n.at,
            ticket=n.ticket,
            form=vote["form"],
            found=[],
            why="",
            until=0,
        )
        world.readings[n.writer[0]] = 0, {"readings": [row]}

    def current(self, config: paths.HarnessPaths, *, saved: bool = True) -> None:
        require(_gate(config, self.project, self.nomination) == self.epoch)
        if saved:
            n = self.nomination
            job = _pending(n.repo) + n.key
            with migration_view.opened(desk.store(config.state)) as db:
                current = migration_view.kept(db, n.name, job) if db else {}
                require(current[n.name]["evidence"] == self.evidence and current[job]["line"] == self.project.local.head)
        require(0 <= time.monotonic() - self.before < shared.ANSWER_S)


def collect(config: paths.HarnessPaths, n: Nomination, *, again: Checked | None = None, resuming: bool = False) -> tuple[Checked, bytes]:
    project = _project(config, n.repo)
    epoch = _gate(config, project, n)
    gate = _endpoint(project)
    line = gate.pop("head")
    grant = _stamp([n, gate, epoch, _policy(project), project.resources])
    job = _pending(n.repo) + n.key
    with migration_view.opened(desk.store(config.state)) as db:
        saved = migration_view.kept(db, n.name, job) if db else {}
    old, pending = saved.get(n.name), saved.get(job)
    if old:
        require(pending and old["evidence"]["request"] == grant)
    if again:
        require(again.nomination == n and epoch == again.epoch and project.scope == again.project.scope and line == again.project.local.head)
        require(pending and pending["line"] == line and old and old["evidence"] == again.evidence)
    else:
        require(resuming or project.root == Path.cwd())
        if pending:
            require(pending["request"] == grant and nominated(pending["scope"]) == n)
            require(return_range.on_line(project.root, pending["line"], line))
        else:
            require(not resuming)
        _reserve(config.state, n, grant, line, pending)
    require(_route(config, project, n.writer[0]).limited)
    captain, _ = _ask(config, project, n, epoch, n.captain, "captain")
    prior: Row = {}
    if old:
        last = old["evidence"]
        require(last["identity"] == _stamp([grant, captain["endpoint"], last["source"]]))
        prior = {"source": last["source"], "shown": _stamp(last["shown"]), "issued": last["review"].get("id", "")}
    source, data = _ask(config, project, n, epoch, n.writer, "again" if again else "source", **prior)
    before = time.monotonic()
    if source.get("ended") is True and not data:
        with desk.writing(config.state) as db:
            consume(db, n, grant, line=line)
        raise desk.No("return_ended", WAIT)
    report = source["result"]
    shown, vote = report["shown"], report["review"]
    origin = _stamp([source["endpoint"], report["record"]])
    identity = _stamp([grant, captain["endpoint"], origin])
    proof = ""
    if vote:
        reader = _address(vote["reader"])
        if reader[0] == n.writer[0]:
            proof = report["proof"]
        elif reader[0] == project.local.environment:
            proof = _review(config.state, project.local.project, n, vote)
        else:
            answer, _ = _ask(config, project, n, epoch, reader, "review", vote=vote)
            proof = _stamp([answer["endpoint"], answer["result"]]) if answer["result"] else ""
    evidence = {"source": origin, "identity": identity, "shown": shown, "review": vote, "proof": proof, "request": grant}
    checked = Checked(n, epoch, evidence, project, before)
    if again:
        require(evidence == again.evidence and not data and proof)
        checked.current(config)
        return checked, data
    if vote.get("state") == readings.GO:
        require(proof)
        return_range.verify(project.root, n.scope, data)
    else:
        require(not data)
    posted, _ = _ask(config, project, n, epoch, n.captain, "captain", **evidence)
    require(posted["endpoint"] == captain["endpoint"])
    checked.current(config, saved=False)
    _remember(config.state, n, evidence)
    return checked, data


def request(config: paths.HarnessPaths, mine: Address, fields: Row) -> Row:
    n = nominated(fields)
    require(mine == n.lead and desk.me() == n.lead)
    return _finish(config, n)


def _finish(config: paths.HarnessPaths, n: Nomination, *, resuming: bool = False) -> Row:
    from harness_core import landing

    checked, data = collect(config, n, resuming=resuming)
    state = checked.evidence["review"].get("state", "waiting")
    if state == readings.GO:
        checked.current(config)
        git(checked.project.root, "index-pack", "--stdin", "--strict", "--threads=1", data=data, env=content.ENV)
        landing.Lands(config, checked.project.root).comparison(config, checked)
    return {"ok": True, "key": n.key, "at": n.at, "tip": n.tip, "state": state}


def _pending(repo: str) -> str:
    return f"awaiting-comparison.{oid(repo)}."


def _reserve(state: Path, n: Nomination, grant: str, line: str, prior: Row | None) -> None:
    from harness_core import files, live

    files.ensure_private_dir(state / "desk" / "requests", base=state)
    name = _pending(n.repo) + n.key
    value = {"scope": n.fields(), "request": grant, "line": line}
    with desk.writing(state) as db:
        require(migration_view.kept(db, name).get(name) == prior)
        neighbours_list.keep_all(db, time.time() + live.AWAY_S, {name: value})


def consume(db: sqlite3.Connection, n: Nomination, grant: str, *, line: str = "") -> None:
    name = _pending(n.repo) + n.key
    previous = migration_view.kept(db, name).get(name)
    require(previous and previous["request"] == grant and nominated(previous["scope"]) == n and (not line or previous["line"] == line))
    db.execute("DELETE FROM kept WHERE name=?", (name,))


def pending(state: Path, repo: str, now: float) -> str:
    if not (state / "desk" / "requests").is_dir():
        return ""
    with migration_view.opened(desk.store(state)) as db:
        if not db:
            return ""
        sql = "SELECT name FROM kept WHERE name GLOB ? AND at<=? ORDER BY at,name LIMIT 1"
        result = db.execute(sql, (_pending(repo) + "*", now)).fetchone()
        return result[0] if result else ""


def follow(config: paths.HarnessPaths, root: Path, name: str) -> None:
    from harness_core import live

    now = time.time()
    with desk.writing(config.state) as db:
        job = db.execute("UPDATE kept SET at=? WHERE name=? AND at<=? RETURNING said", (now + live.AWAY_S, name, now)).fetchone()
        if not job:
            return
        prior = json.loads(job[0])
        n = nominated(prior["scope"])
        if n.at <= now - desk.KEPT_S:
            consume(db, n, prior["request"])
            return
    require(n.lead[0] == threads.machine() and name == _pending(n.repo) + n.key)
    require(_project(config, n.repo).root == root and n.at <= now)
    _finish(config, n, resuming=True)
