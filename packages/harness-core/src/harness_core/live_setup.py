import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final, cast

from harness_core import desk, files, live, own_changes, paths, threads, ways, workspace_policy
from harness_core.errors import HarnessError
from harness_core.threads import Address

_PREFIX: Final = desk.NOTICED + "live.setup."
# Ours: the owner approves each deployment in person, so no release, landing or merge goes out from the harness.
WAIT: Final = "Nothing goes live from the harness. Each deployment needs the owner's explicit approval. Ask the owner."
type Notices = dict[str, tuple[str, float]]


def _record(state: Path) -> Path:
    return state / "live" / "setup.json"


def _notices(state: Path) -> Notices:
    return {repo: (unit, at) for repo, (unit, at) in cast(Notices, files.read_state(_record(state))).items()}


def _finished(world: desk.World) -> set[str]:
    found = set[str]()
    for line in world.latest():
        if line.ready and line.tip and (not world.dealt(line) or world.mark(line.key).said == desk.LANDED):
            repos = world.repos.get(world.now(line.sender), ())
            if repo := desk.repo_of(world, line) or (next(iter(repos)) if len(repos) == 1 else ""):
                found.add(repo)
    return found


def look(config: paths.HarnessPaths, world: desk.World, roots: Mapping[str, Path], now: float) -> None:
    return
    if not world.here or world.trouble or not live.mine(config, live.Plan()):
        return
    state, finished = config.state, _finished(world)
    groups: defaultdict[tuple[Address, float], set[str]] = defaultdict(set)
    for at, part, _ in world.heirs:
        if desk.is_project(part) and desk.is_thread(lead := world.now(part)):
            groups[lead, at].add(part[1])
    needed: dict[str, tuple[set[str], str]] = {}
    for repos in groups.values():
        if not (ready := repos & finished & roots.keys()):
            continue
        with suppress(HarnessError, OSError):
            if any((how := live.plan(roots[x])).put and how.seen and not how.staging for x in repos & roots.keys()):
                continue
            repo = min(repos)
            needed[repo] = (repos, roots[min(ready)].name)
    if not needed and not _record(state).exists():
        return
    file = _record(config.ensure_state_dir(state))
    files.ensure_private_dir(file.parent, base=state)
    with files.exclusive_lock(file.with_suffix(".lock")):
        before = _notices(state)
        notices = before.copy()
        for repo, (repos, name) in needed.items():
            notice = next((before[x] for x in sorted(repos) if x in before), (f"GO LIVE {name[:60]} {repo}", now))
            notices.update(dict.fromkeys(repos, notice))
        if notices != before:
            files.atomic_write(file, json.dumps(notices).encode())
    said: defaultdict[Address, dict[str, tuple[str, float]]] = defaultdict(dict)
    for repo, (unit, at) in notices.items():
        lead = world.now((desk.PART, repo))
        if desk.is_thread(lead):
            text = "Finished work awaits your setup. Which commands put it live, show what runs, check health and go back? Set put, seen, look and back in [live] and everyday tasks in [ways] in .harness.toml. Choose scope and timing, then run `harness live allow`. Until then nothing deploys automatically."
            said[lead][unit] = (text, at)
    desk.tell_each(state, world, now, _PREFIX, said)


def _approval(root: Path, how: live.Plan, repo: str, lead: Address, notice: tuple[str, float]) -> str:
    tasks = workspace_policy.load_section(root, "ways")
    if not all((how.put, how.seen, how.look, how.back)) or not ways.plan(tasks).ways:
        raise live.Unseen("live_incomplete", "Set put, seen, look and back in [live] and at least one everyday task in [ways].")
    members = tuple(own_changes.identity((root / x).resolve()) for x in how.repositories)
    if how.staging and (not ways.plan(tasks).build or not all(members) or len(set(members)) != len(members) or members[0] != repo):
        raise live.Unseen("live_scope", "Set a build and list each repository once, starting with this one.")
    data = json.dumps([repo, lead, notice, how, tasks, members], sort_keys=True).encode()
    return "live.allow." + hashlib.sha256(data).hexdigest()


def _notice(world: desk.World, repo: str) -> tuple[Address, tuple[str, float]] | None:
    lead = world.now((desk.PART, repo))
    times = {at for at, part, _ in world.heirs if part == (desk.PART, repo)}
    group = {part[1] for at, part, _ in world.heirs if at in times and desk.is_project(part) and world.now(part) == lead}
    for line in world.lines:
        if line.sender[1] == _PREFIX + desk.key(*lead) and world.now(line.lead) == lead and line.unit.split()[-1] in group:
            return lead, (line.unit, line.at)
    return None


def allow(config: paths.HarnessPaths, root: Path) -> None:
    raise live.Unseen("live_setup", WAIT)
    who = desk.me()
    world = desk.world(config.state, who[0])
    repo = own_changes.identity(root)
    found = _notice(world, repo)
    if not found:
        raise live.Unseen("live_unread", WAIT)
    lead, notice = found
    line = next(x for x in world.lines if x.unit == notice[0] and x.sender[1] == _PREFIX + desk.key(*lead))
    if world.mark(desk.read_by(line, lead)).seen < line.at:
        raise live.Unseen("live_unread", WAIT)
    if lead != who or world.trouble:
        raise live.Unseen("live_lead", "Only this project's lead can allow these settings.")
    how = live.plan(root)
    for item in how.repositories:
        member = (root / item).resolve()
        if world.now((desk.PART, own_changes.identity(member))) != lead:
            raise live.Unseen("live_scope", "The same lead must approve all repositories together.")
    mark = _approval(root, how, repo, lead, notice)
    desk.note(config.state, [mark], now := time.time())
    desk.spread(config.state, now)


def permitted(config: paths.HarnessPaths, root: Path, how: live.Plan, world: desk.World | None = None) -> bool:
    return False
    state = config.state
    if how.via:
        primary = (root / how.via).resolve()
        how = live.plan(primary)
        if not how.staging or root.resolve() not in {(primary / x).resolve() for x in how.repositories}:
            return False
        root = primary
    if not how.put and not how.seen or not _record(state).exists() and not how.on and not how.staging:
        return True
    repo = own_changes.identity(root)
    notice = _notices(state).get(repo)
    if not notice and not how.on and not how.staging:
        return True
    world = world or desk.world(state, threads.machine())
    if not notice:
        remote = _notice(world, repo)
        if not remote:
            return not world.trouble and not how.staging
        notice = remote[1]
    lead = world.now((desk.PART, repo))
    if world.trouble or not desk.is_thread(lead):
        return False
    try:
        key = _approval(root, how, repo, lead, notice)
    except live.Unseen:
        return False
    receipt = live.store(config, root).with_name("allowed")
    if receipt.is_file() and receipt.read_text() == key:
        return True
    if not world.mark(key).seen:
        return False
    files.atomic_write(receipt, key.encode())
    return True
