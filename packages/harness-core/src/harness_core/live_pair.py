import hashlib
import json
import re
from collections.abc import Collection, Mapping
from pathlib import Path

from harness_core import calm_git, desk, landing, live, parity, paths, readings
from harness_core.promotion import Version

PREFIX = "live.pair."
_PART = re.compile(r"([a-f0-9]{64})\.([a-f0-9]{40}|[a-f0-9]{64})\.([a-f0-9]{40}|[a-f0-9]{64})")


def squashes(root: Path, recorded: Mapping[str, str], reachable: Collection[str]) -> dict[str, str]:
    pairs = {tip: commit for tip, commit in recorded.items() if commit in reachable and re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip)}
    if not pairs:
        return {}
    ids = {*pairs, *pairs.values()}
    query = "".join(f"{oid}^{{tree}}\n" for oid in ids)
    raw = parity.read(root, "cat-file", "--batch-check=%(objecttype) %(objectname)", data=query.encode())
    trees = dict(zip(ids, raw.splitlines(), strict=True))
    return {tip: commit for tip, commit in pairs.items() if trees[tip].startswith(b"tree ") and trees[tip] == trees[commit]}


def key(parts: Mapping[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(parts.items())).encode()).hexdigest()


def record(state: Path, parts: Mapping[str, str], now: float) -> None:
    name = key(parts)
    desk.note(state, [f"{PREFIX}{name}.{repo}.{tip}" for repo, tip in parts.items()], now)
    desk.spread(state, now)


def select(
    repos: Version,
    name: str,
    parts: Mapping[str, str],
    landed: Mapping[str, Mapping[str, str]],
    approved: Collection[str],
    used: Collection[str],
) -> Version | None:
    if not repos or len(set(repos)) != len(repos) or set(repos) != set(parts) or name in used or key(parts) != name:
        return None
    if not all(parts[repo] in approved for repo in repos):
        return None
    commits = tuple(landed.get(repo, {}).get(parts[repo], "") for repo in repos)
    return commits if all(commits) else None


def groups(world: desk.World, repos: Version) -> dict[str, dict[str, str]]:
    sets: dict[str, dict[str, str]] = {}
    when: dict[str, float] = {}
    for token, mark in world.marks.items():
        if token.startswith(PREFIX) and (match := _PART.fullmatch(token[len(PREFIX) :])):
            name, repo, tip = match.groups()
            sets.setdefault(name, {})[repo] = tip
            when[name] = mark.first
    scope = set(repos)
    return {name: sets[name] for name in sorted(sets, key=when.__getitem__) if set(sets[name]) == scope and key(sets[name]) == name}


def since(root: Path, how: live.Plan, ids: Mapping[Path, str], world: desk.World, now: float) -> float:
    primary = (root / how.via).resolve()
    project = live.plan(primary) if how.via else how
    if project.staging is not True:
        return now
    repos = tuple(ids.get((primary / path).resolve(), "") for path in project.repositories)
    tips = {parts[ids[root]] for parts in groups(world, repos).values() if ids[root] in parts}
    return min((line.when for line in world.latest() if line.ready and line.tip in tips and not world.dealt(line)), default=now)


def landed(config: paths.HarnessPaths, root: Path, base: str) -> dict[str, str]:
    lands = landing.of(config, root)
    line = lands.line()
    if not line or line == base:
        return {}
    lands.kept["watch"] = base
    if isinstance(lands, landing.Pulls):
        direct = set(calm_git.look(root, "rev-list", "--first-parent", f"{base}..{line}", "--").decode().split())
        return squashes(root, lands.kept.get("came_as", {}), direct)
    return {x.tip: x.commit for x in lands.joins(line) if not x.back}


def choose(
    config: paths.HarnessPaths, roots: tuple[Path, ...], repos: Version, bases: Version, facts: landing.Said, used: Collection[str]
) -> tuple[str, Version, Version] | None:
    candidates = groups(facts.world, repos)
    if not candidates.keys() - set(used):
        return None
    mapped = {repo: landed(config, root, base) for repo, root, base in zip(repos, roots, bases, strict=True)}
    for name, parts in candidates.items():
        approved = {tip for repo, tip in parts.items() if (r := facts.reads.of(tip)) and r.state == readings.GO and r.repo == repo}
        if commits := select(repos, name, parts, mapped, approved, used):
            return name, commits, tuple(parts[repo] for repo in repos)
    return None
