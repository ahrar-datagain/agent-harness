import json
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Final, NamedTuple
from urllib.parse import unquote

from harness_core import desk, goes_on, kept_messages, neighbours, readings, t3_runs, threads, who_hears, words
from harness_core.threads import Address

_BACK_S: Final = 2 * 86_400
SURE: Final = 3
HINT: Final = 5
_LEADS: Final = re.compile(r"\blead\b", re.I)
OFFERED, DOUBT, LEADS, READS = "offered", "doubt", "leads", "reads"


class One(NamedTuple):
    who: Address
    called: str
    lead: Address | None
    many: int
    last: float


def _fits(world: desk.World, names: Collection[str], called: Mapping[Address, str]) -> tuple[set[Address], Callable[[Address], bool]]:
    ids = defaultdict[str, set[Address]](set)
    for who in (*world.moves, *called):
        ids[who[1]].add(threads.follow(world.moves, who))
    exact, words = set[Address](), list[str]()
    for name in names:
        if name.startswith("t3-thread://"):
            machine, _, ident = name.rstrip("/").rpartition("/")
            exact.add(threads.follow(world.moves, (machine.rsplit("/", 1)[-1], unquote(ident))))
        elif name in ids:
            if len(ids[name]) > 1:
                raise desk.No(
                    "desk_ambiguous",
                    "That ID belongs to several machines. Use its T3 link.",
                )
            exact.update(ids[name])
        elif not name.startswith(("mcp:", "thread:")):
            words.append(name.casefold())

    def matches(who: Address) -> bool:
        return who in exact or any(word in called[who].casefold() for word in words)

    return exact, matches


def reads(who: Address, title: str) -> bool:
    return who[1].startswith(readings.OURS) or goes_on.reads(title)


class Assignment(NamedTuple):
    lead: Address
    captain: Address | None
    first: bool


def _owner(thread: str, *, launched: bool) -> bool:
    sessions = "orchestration_v2_projection_threads"
    messages = "orchestration_v2_projection_messages"
    columns: Mapping[str, Mapping[str, str]] = {
        sessions: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        messages: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT"),
    }
    index = messages + "_latest_user_idx"
    query = f"""SELECT 1 FROM {sessions} t JOIN {messages} m INDEXED BY {index} ON m.thread_id = t.thread_id
        WHERE t.thread_id = ? AND m.role = 'user' AND json_valid(t.payload_json) AND {words.TYPED}
          AND json_extract(m.payload_json, '$.createdBy') = 'user'
          AND json_extract(m.payload_json, '$.senderThreadId') IS NULL
          AND json_extract(m.payload_json, '$.linkedSender.threadId') IS NULL
          AND json_extract(m.payload_json, '$.delegatedCompletion') IS NULL
          AND (? = 0 OR (json_extract(t.payload_json, '$.createdBy') = 'agent' AND json_extract(t.payload_json, '$.creationSource') = 'mcp'))
          AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
          AND json_extract(t.payload_json, '$.delegatedFrom.threadId') IS NULL
          AND json_extract(t.payload_json, '$.snoozedUntil') IS NULL
        ORDER BY m.updated_at DESC, m.message_id DESC LIMIT 1"""
    with t3_runs.table_reader(columns, {index: ("thread_id", "updated_at", "message_id")}, functions=("json_valid", "json_extract", "coalesce", "glob")) as db:
        return db.execute(query, (thread, launched)).fetchone() == (1,)


def _introduced(world: desk.World, me: Address, project: str, sender: Address) -> bool:
    if sender[0] != world.here or who_hears.by_name(world, me) or desk.about(me)[1] != sender:
        return False
    source = words.places_of([sender[1]], desk.HOOK_S).get(sender[1])
    return bool(source and source.project and source.root and source.project != project)


def project(world: desk.World, me: Address, *, child: Address | None = None, prompt: bool = False) -> set[str]:
    from harness_core import paths, radar

    if not neighbours.switched_on() or me[0] != world.here:
        return set()
    if not (world.fresh if prompt else who_hears.fresh(world, also=[me[1]])) or me not in world.states:
        return set()
    names = {name for (here, name), (title, _) in world.titles.items() if here == world.here and title.casefold().startswith("captain · ")}
    names.update(who[1] for who, by in world.led.items() if who[0] == world.here and by == me and who not in world.titles)
    places = words.places_of(names | {me[1]}, desk.HOOK_S, captains_for=me[1] if prompt else "")
    own = places.get(me[1])
    if not own or own.gone or not own.project or not own.root:
        return set()
    root = Path(own.root)
    if not root.is_absolute() or not root.is_dir():
        return set()
    with radar.open_db(paths.resolve(), radar.canonical_workspace(root)) as db:
        if not radar.effective_settings(db)["enabled"]:
            return set()
    repos = set(world.repos.get(me, ()))
    if not repos:
        repos, unread = desk.project_repos(root)
        if unread:
            return set()
        if not repos:
            repos = {desk.before_git(world.here, own.project)}
        world.roots[str(root.resolve())] = repos
    same = {name for name, place in places.items() if place.project == own.project and not place.left}
    if child and (child[0] != me[0] or child[1] not in same or child in world.children):
        return set()
    missing = {name for name in same if (world.here, name) not in world.led}
    for name, (_, started) in (desk.begun(missing) if missing else {}).items():
        if started is not None:
            world.led[world.here, name] = started
    changed = bool(missing)
    for name in same:
        who = world.here, name
        if not world.repos.get(who):
            world.repos[who] = repos
            changed = True
        if who not in world.titles and places[name].gone:
            world.titles[who] = places[name].called, 0
            changed = True
    if changed or not prompt:
        world.known = None
    if who_hears.unsaid(world, me):
        sender = world.led.get(me, desk.NOBODY)
        if not _owner(me[1], launched=sender != desk.NOBODY):
            return set()
        if sender != desk.NOBODY and not _introduced(world, me, own.project, sender):
            return set()
        world.led[me] = desk.NOBODY
        world.known = None
    return repos


def assignment(world: desk.World, me: Address, repos: Collection[str], subject: str) -> Assignment | None:
    scope = set(repos)
    if not scope or scope != set(world.repos.get(me, ())) or me[0] != world.here or world.now(me) != me:
        return None
    if world.trouble or world.unread or world.lost or me in world.children or me in world.done or me in world.queue_held or me in world.moving:
        return None
    parts = {(desk.PART, repo) for repo in scope}
    if any(not part[1] or not desk.is_project(part) for part in parts):
        return None
    owners = {world.now(part) for part in parts}
    first = owners == parts
    if first:
        if world.led.get(me) != desk.NOBODY or who_hears.leads(world, me) or who_hears.uncertain(world, me, None):
            return None
        title = world.titles.get(me, ("", 0))[0]
        if (
            me[1].startswith((desk.MADE, desk.CAME, "thread:subagent:"))
            or reads(me, title)
            or title.partition(" · ")[0].casefold() in ("writer", "captain", "reviewer")
        ):
            return None
        if any(world.now(who) == me for _, who, _ in world.heirs if desk.is_project(who)):
            return None
        lead = me
        world = replace(world, heirs=[*world.heirs, *((world.at, part, me) for part in parts)], known=None)
    elif len(owners) == 1 and owners.isdisjoint(parts):
        lead = next(iter(owners))
    else:
        return None
    if lead != me:
        mine = who_hears.subjects(world, lead, scope).get(me)
        if not mine:
            return None
        subject = subject or mine
    captain = who_hears.for_subject(world, lead, scope, subject)
    if captain is None or lead != me and captain != me:
        return None
    return Assignment(lead, None if captain == desk.NOBODY else captain, first)


def record(state: Path, choice: Assignment, repos: Collection[str], now: float) -> bool:
    if not choice.first or not repos or choice.lead[0] != threads.machine() or not neighbours.switched_on():
        return False
    lead = "\t".join(choice.lead)
    parts = json.dumps([f"{desk.PART}\t{repo}" for repo in set(repos)])
    with desk.writing(state) as db:
        taken = """SELECT 1 FROM desk_heirs
                   WHERE old IN (SELECT value FROM json_each(?1)) OR old = ?2 OR new = ?2
                      OR (old GLOB ?3 AND substr(old, instr(old, char(9)) + 1) = ?2)
                   LIMIT 1"""
        if db.execute(taken, (parts, lead, desk.LED + "*")).fetchone():
            return False
        db.execute("INSERT INTO desk_heirs(old, new, at) SELECT value, ?, ? FROM json_each(?)", (lead, now, parts))
    return True


def reported(state: Path, who: Address, lead: Address, now: float) -> None:
    if not neighbours.switched_on() or who[0] != lead[0] or desk.me() != who:
        return
    title, by = desk.about(who)
    role, _, rest = title.partition(" · ")
    if role.casefold() != "captain" or by != lead or who[1].startswith(("thread:subagent:", desk.MADE, desk.CAME)):
        return
    world = desk.world(state, who[0])
    if world.repos.get(lead) and not who_hears.unsaid(world, lead):
        return
    repos = project(world, lead, child=who)
    if not repos or world.led.get(who) != lead or who_hears.leads(world, who) != lead:
        return
    subject = who_hears.subject_name(rest)
    choice = assignment(world, lead, repos, subject)
    if choice and choice.first and choice.captain == who:
        record(state, choice, repos, now)


def _confirmed(
    world: desk.World, me: Address, candidates: Collection[Address], exact: set[Address], pending: Mapping[Address, list[desk.Line]], wait: float
) -> set[Address]:
    place = who_hears._place  # pyright: ignore[reportPrivateUsage]
    recent = who_hears._recent  # pyright: ignore[reportPrivateUsage]
    mine = set(place(world, me)[1])
    confirmed, local = set[Address](), set[str]()
    for who in candidates:
        open_ = who in world.states and who not in world.done and who not in world.rested
        if open_ and who in exact:
            confirmed.add(who)
            continue
        repos = place(world, who)[1]
        if mine and repos and mine.isdisjoint(repos):
            continue
        if not open_ and (lines := pending.get(who)):
            hand_ins = {desk.repo_of(world, line) for line in lines}
            if mine and any(repo and repo not in mine for repo in hand_ins):
                continue
            if not repos and "" not in hand_ins and all(recent(world, line.sender) for line in lines):
                repos = hand_ins
        if who[0] == me[0] == world.here and (not open_ or not mine or not repos):
            local.add(who[1])
        elif mine and repos and (open_ or recent(world, who)):
            confirmed.add(who)
    if not local:
        return confirmed
    try:
        places = words.places_of(local | {me[1]}, wait)
    except neighbours.broken():
        return confirmed
    if (own := places.get(me[1])) and own.project and not own.left:
        confirmed.update((world.here, name) for name in local if (other := places.get(name)) and not other.left and other.project == own.project)
    return confirmed


def _writer_units(world: desk.World, latest: Collection[desk.Line], known: readings.Known) -> set[tuple[Address, str]]:
    handed = {
        (threads.follow(world.moves, line.sender), line.unit, line.tip)
        for line in latest
        if line.ready and line.tip and line.route != desk.ONCE and threads.TICKET.fullmatch(line.unit) and not world.dealt(line)
    }
    writers = set[tuple[Address, str]]()
    for one in known.readings:
        who = threads.follow(world.moves, one.writer)
        if one.state != readings.VOID and (who, one.unit, one.tip) in handed and who_hears.started_by(world, who) not in (None, desk.NOBODY):
            writers.add((who, one.unit))
    return writers


def found(
    world: desk.World, me: Address, names: Collection[str], but: Collection[str], *, state: Path | None = None, hinting: bool = False
) -> dict[str, list[One]]:
    if any(not name.strip() for name in (*names, *but)):
        raise desk.No("desk_empty", "Give a word of the title or a thread ID.")
    if hinting and world.now(me) != me:
        return {}
    wrote: dict[Address, tuple[int, float]] = {}
    for to, (many, last) in ({} if names else kept_messages.wrote_to(me, world.at - _BACK_S)).items():
        before = wrote.get(to := threads.follow(world.moves, to), (0, 0.0))
        wrote[to] = many + before[0], max(last, before[1])
    if hinting and sum(many >= SURE for many, _ in wrote.values()) < HINT:
        return {}
    left = world.unfinished() if names else {}
    called = {who: one.unit for who, one in left.items()} | {who: title for who, (title, _) in world.titles.items()}
    lead = {who: who_hears.leads(world, who) for who in world.states.keys() | world.rested.keys() | left.keys() if who in called}
    lead |= {who: world.now(one.lead) for who, one in left.items() if not lead[who] and one.lead[1]}
    leads = {by for who, by in lead.items() if not reads(who, called[who])}
    leads.update(who_hears._known(world).captains)  # pyright: ignore[reportPrivateUsage]
    above, up = {me}, who_hears.leads(world, me)
    exact, chosen = _fits(world, names, called)
    _, excluded = _fits(world, but, called)
    latest = world.latest()
    pending = defaultdict[Address, list[desk.Line]](list)
    for line in latest:
        if line.route == desk.ONCE or line.sender[1].startswith(desk.NOTICED) or world.dealt(line):
            continue
        if line.ready:
            pending[world.now(line.sender)].append(line)
        if line.route or line.ready or not who_hears.above(world, line.sender, line.lead):
            leads.add(world.now(line.lead))
    leads.update(
        world.now(ask.lead) for ask in world.asks if ask.route != desk.ONCE and ask.kind in desk.KINDS and desk.is_thread(ask.sender) and world.open(ask)
    )
    whole = {world.now(old) for _, old, _ in world.heirs if old[0] == desk.PART}
    leads.update(world.now(old) for _, old, _ in world.heirs)
    while up and up not in above:
        above.add(up)
        up = who_hears.leads(world, up)
    candidates: list[Address] = []
    for who in lead if names else wrote:
        if who in above or who in whole or lead.get(who, me) == me or who in world.done and who not in left:
            continue
        if who in world.moving or world.machines.get(who[0]) or world.now(who) != who:
            continue
        if (names and not chosen(who)) or excluded(who):
            continue
        candidates.append(who)
    wait = desk.HOOK_S if hinting else 1
    confirmed = _confirmed(world, me, candidates, exact, pending, wait)
    readers, writers = set[Address](), set[tuple[Address, str]]()
    if state and len(confirmed) >= (HINT if hinting else 1):
        its = readings.known(state, world, world.at, wait=wait)
        readers = {threads.follow(world.moves, one.reader) for one in its.readings if one.reader[1]}
        writers = _writer_units(world, latest, its)
    all_ = defaultdict[str, list[One]](list)
    for who in candidates:
        if who not in confirmed:
            continue
        title, (many, last) = called[who], wrote.get(who, (0, 0.0))
        unit, _, rest = title.partition(" · ")
        writer = (who, unit) in writers and not reads(who, rest)
        if who in readers or (not writer and reads(who, title)):
            kind = READS
        elif who in leads or (who not in exact and _LEADS.search(desk.unit_of(title))):
            kind = LEADS
        elif not lead[who]:
            continue
        else:
            kind = OFFERED if names or many >= SURE else DOUBT
        all_[kind].append(One(who, desk.unit_of(title), lead[who], many, last))
    for its in all_.values():
        its.sort(key=lambda one: (-one.many, one.called))
    return all_


def hint(state: Path, me: Address) -> str:
    world = desk.glimpse(state, me[0])
    if who_hears.subjects(world, me):
        return ""
    many = len(found(world, me, (), (), state=state, hinting=True).get(OFFERED, ()))
    if many < HINT:
        return ""
    return f"Others lead {many} of the threads that you write to, so their lines, hand-ins and stops go there. If they are yours now: `harness desk mine` shows them, and with `--yes` they are."
