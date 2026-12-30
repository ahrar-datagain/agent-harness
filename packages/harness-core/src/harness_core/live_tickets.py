from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import batched
from pathlib import Path
from typing import NamedTuple, cast

from harness_core import calm_git, desk, files, live, live_pair, live_release, neighbours, older, older_git, threads, ticket_writer
from harness_core.leak.repository import OID
from harness_core.neighbours import Row

_BROKEN = (*neighbours.broken(), *ticket_writer.BROKEN, RecursionError)
_UNKNOWN = "Tickets:    No verified release range. Ticket coverage is unknown."


class _Range(NamedTuple):
    root: Path
    repo: str
    old: str
    new: str
    landed: Row | None


def report(state: Path, root: Path, repo: str, runs: Sequence[live.Run], seen: live.Seen, landed: Row, changed: bool) -> list[str]:
    if changed:
        return ["Tickets:    Release records changed during observation. Check again."]
    try:
        observed, primary = set(seen.places.values()), seen.commit
        releases = [r for r in reversed(runs) if r.state in (live.LIVE, live.BACK, live.NO_WAY) or r.state == live.WATCHED and r.new in observed]
        if not releases:
            return [_UNKNOWN]
        one = min(releases, key=lambda r: (r.new != primary, r.new not in observed))
        if not OID.fullmatch(one.new):
            return [_UNKNOWN]
        heading = _targets(one, seen, one is releases[0])
        return [heading, *_tickets(state, [_Range(root, repo, one.old, one.new, landed)], one.seen_at)]
    except _BROKEN:
        return [_UNKNOWN]


def _targets(one: live.Run, seen: live.Seen, latest: bool) -> str:
    known = set(seen.places).union(
        seen.away, one.was, one.places, one.had, one.away, one.outstanding, one.missed, one.installations, one.attempts, one.diverged
    )
    missing = known - seen.places.keys() - seen.away.keys()
    matched = sum(at == one.new and name not in seen.away for name, at in seen.places.items())
    gaps: list[str] = []
    if other := len(known) - matched - len(missing) - len(seen.away):
        gaps.append(f"{other} different")
    if seen.away:
        gaps.append(f"{len(seen.away)} away")
    if missing:
        gaps.append(f"{len(missing)} missing")
    if one.state != live.LIVE:
        gaps.append(f"recorded as {one.state}")
    if not matched:
        gaps.append("recorded release only, current coverage unverified")
    elif not latest:
        gaps.append("an earlier release")
    if not one.seen_at or one.unsure:
        gaps.append("release verification incomplete")
    heading = f"Tickets:    {matched} of {len(known)} known targets report {one.new[:9]}" if known else f"Tickets:    No target confirmed for {one.new[:9]}"
    if gaps:
        heading += f" ({', '.join(gaps)})"
    return heading + "."


def production(project: live_release.Project, view: Row) -> list[str]:
    try:
        saved: Row = view["staging"]
        latest, before = saved["history"][:2]
        current = live_release.release(view["production"], project.count)
        if (
            tuple(saved["repositories"]) != project.ids
            or saved["policy"] != project.settings
            or latest["operation"] != view["operation"]
            or live_release.release(latest["release"], project.count) != current
        ):
            return ["Tickets:    Stored release history does not match production. Ticket coverage is unverified."]
        bases = live_release.release(before["release"], project.count).commits
        parts = zip(project.roots, project.ids, bases, current.commits, strict=True)
        ranges = [_Range(root, repo, old, new, None) for root, repo, old, new in parts if old != new]
        pending: Row = saved.get("pending") or {}
        proven = latest.get("proven") is True and not (pending.get("target") == "production" or saved.get("alert") or saved.get("returning"))
        heading = "Tickets:    Production reports the recorded release." + ("" if proven else " Release verification is incomplete.")
        return [heading, *_tickets(project.config.state, ranges, latest["at"])]
    except _BROKEN:
        return [_UNKNOWN]


def _commits(part: _Range) -> dict[str, str]:
    root, _, old, new, _ = part
    if not (OID.fullmatch(old) and OID.fullmatch(new)) or calm_git.look(root, "merge-base", old, new).decode().strip() != old:
        raise ValueError
    raw = calm_git.look(root, "log", "-z", "--no-notes", "--format=%H%x00%B", f"{old}..{new}", "--")
    commits = dict(batched(raw.decode(errors="replace").split("\0")[:-1], 2, strict=True))
    if new not in commits:
        raise ValueError
    return commits


@dataclass
class _Ticket:
    repos: set[str] = field(default_factory=set[str])
    known: set[str] = field(default_factory=set[str])
    outside: set[str] = field(default_factory=set[str])
    linked: bool = False
    conflict: bool = False
    back: bool = False


def _tickets(state: Path, parts: Sequence[_Range], at: float) -> list[str]:
    lines: list[str] = []
    tips: defaultdict[str, set[str]] = defaultdict(set)
    by_tip: dict[str, str] = {}
    tickets: defaultdict[str, _Ticket] = defaultdict(_Ticket)
    mentions: set[str] = set()
    reverts: set[str] = set()
    for part in parts:
        try:
            commits = _commits(part)
            project = older.project(part.root)
            for tip, message in commits.items():
                tips[tip].add(part.repo)
                first, _, body = message.partition("\n")
                subject = {k for k in threads.TICKET.findall(first) if not k.startswith("LIVE-")}
                matching = {k for k in subject if not project or k.startswith(project + "-")}
                if len(subject) == 1 and matching:
                    by_tip[tip] = key = subject.pop()
                    tickets[key].repos.add(part.repo)
                mentions.update(matching)
                if project and project != "LIVE":
                    mentions.update(k for k in threads.TICKET.findall(body) if k.startswith(project + "-"))
                reverts.update(older_git.reverts(message))
            landed = part.landed if part.landed is not None else cast(Row, files.read_state(state / "live" / part.repo[:16] / "landing.json"))
            for tip, commit in live_pair.squashes(part.root, landed.get("came_as", {}), commits.keys()).items():
                tips[tip].add(part.repo)
                if commit in by_tip:
                    by_tip[tip] = by_tip[commit]
        except _BROKEN:
            lines.append("  A repository's release evidence is incomplete. Its ticket coverage is unverified.")
    if not tips:
        return lines or ["  No changed repository commits in the recorded release."]
    try:
        world = desk.world(state, threads.machine())
        for line in world.lines:
            key = line.ticket
            if not line.ready or not threads.TICKET.fullmatch(key) or key.startswith("LIVE-"):
                continue
            repo = desk.repo_of(world, line)
            ticket = tickets[key]
            places = world.repos.get(threads.follow(world.moves, line.sender), ())
            ticket.known.update(places)
            if repo:
                ticket.known.add(repo)
            match = tips.get(line.tip, set())
            if scope := (repo,) if repo else places:
                match = match.intersection(scope)
            if not match:
                ticket.outside.add(line.tip)
                continue
            if (prior := by_tip.setdefault(line.tip, key)) != key:
                tickets[prior].conflict = ticket.conflict = True
            ticket.linked = True
            ticket.repos.update(match)
            if world.became(line) == desk.BACK:
                ticket.back = True
        if world.trouble or world.unread or world.unseen or world.lost or any(world.machines.values()):
            lines.append("  Some hand-in records may be stale or missing.")
    except _BROKEN:
        lines.append("  Hand-in records unavailable.")
    if reverts:
        lines.append("  The release includes a revert. Some changes may no longer be in effect.")
        for tip in reverts & by_tip.keys():
            tickets[by_tip[tip]].back = True
    named = {key: ticket for key, ticket in tickets.items() if ticket.repos}
    if others := mentions - named.keys():
        lines.append(f"  Ambiguous or incidental references only: {', '.join(sorted(others))}.")
    if not named:
        return [*lines, "  No clear ticket links in the available records."]
    lines.append("  Local records only. Current ticket completion is unverified.")
    try:
        kept = ticket_writer.kept(state, *named, *(f"{ticket_writer.FAULTS} {key}" for key in named))
    except _BROKEN:
        kept = {}
        lines.append("  Local ticket records unavailable.")
    for key, ticket in sorted(named.items()):
        saved = kept.get(key, {})
        try:
            issues = _checklist(saved, kept.get(f"{ticket_writer.FAULTS} {key}", {}), at)
            ticket.known.update(saved.get("repos", ()))
            handed: Row = saved.get("handed") or {}
            if (tip := handed.get("tip")) and tip not in tips:
                ticket.outside.add(tip)
                if saved.get("live"):
                    issues.append("saved deployment refers to a different hand-in")
        except _BROKEN:
            issues = ["local ticket records incomplete"]
        if other := len(ticket.known - ticket.repos):
            issues.append(f"{other} other {'repository' if other == 1 else 'repositories'} unverified")
        elif not ticket.known:
            issues.append("repository coverage unknown")
        if count := len(ticket.outside):
            issues.append(f"{count} hand-in{'s' if count != 1 else ''} unverified in this release")
        if ticket.back:
            issues.append("reversal recorded")
        source = "conflicting ticket links" if ticket.conflict else "matching hand-in" if ticket.linked else "commit title only"
        lines.append(f"  {key} ({source}) — {', '.join(issues)}.")
    return lines


def _checklist(saved: Row, snapshot: Row, at: float) -> list[str]:
    issues: list[str] = []
    if saved.get("open") is True:
        issues.append("recorded open")
    if saved.get("failed") or saved.get("gone") or saved.get("sending") or saved and saved.get("at", 0) < at:
        issues.append("ticket record stale or incomplete")
    elif at and saved.get("at", 0) > at:
        issues.append("ticket record from after deployment")
    items: list[Row] = snapshot.get("items", [])
    points: list[Row] = [p for p in saved.get("points", {}).values() if not p.get("off")]
    if items:
        issues.append(f"{_outstanding(items)} on the saved checklist (possibly stale)")
        states = {item.get("id"): item.get("state") for item in items}
        if any(p.get("state") != states.get(p.get("id")) for p in points):
            issues.append(f"local records disagree with the partial checklist ({_outstanding(points)})")
    elif points:
        issues.append(f"{_outstanding(points)} on a partial checklist")
    else:
        issues.append("checklist unavailable")
    return issues


def _outstanding(items: Sequence[Row]) -> str:
    counts = Counter(str(item.get("state")) for item in items if item.get("state") not in ("done", "met"))
    known = ("open", "in_progress", "blocked", "failed")
    reasons = [f"{counts[state]} {state.replace('_', ' ')}" for state in known if counts[state]]
    parts: list[str] = []
    if total := sum(counts[state] for state in known):
        parts.append(f"{total} outstanding ({', '.join(reasons)})")
    if unknown := counts.total() - total:
        parts.append(f"{unknown} unverified")
    return ", ".join(parts) or "all items marked done or met"
