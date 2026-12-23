"""Assemble the lead's ordered hand-ins without using a checkout for integration."""

from __future__ import annotations

import os
import shlex
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

from harness_core import (
    candidate_results,
    land,
    landings,
    merge_preview,
    parity,
    paths,
    radar,
    receipts,
    work,
    workspace_policy,
)
from harness_core.candidate_store import (
    Candidate,
    Claim,
    History,
    Member,
    Row,
    Source,
    Store,
    surviving,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git, oid


class Clash(work.LocalRefusal):
    def __init__(
        self,
        repo: str,
        units: list[str],
        plan: land.Incoming,
        *,
        published: bool = False,
    ) -> None:
        self.published = published
        commit = plan.clashing or plan.source
        self.report = dict(repo=repo, units=units, paths=plan.conflicts, commit=commit)
        super().__init__(
            "candidate_conflict",
            f"{repo} · {' + '.join(units)} · {commit[:12]} · {', '.join(map(repr, plan.conflicts))}. "
            "Resolve on the writer's branch and submit the corrected source.",
        )


def _published(
    ws: Path, repos: dict[str, Path]
) -> tuple[dict[str, str], dict[str, str]]:
    """Check the remote itself. Never fetch over a user's tracking ref."""
    policy = parity.policy(ws)
    lines: dict[str, str] = {}
    bases: dict[str, str] = {}
    for key, repo in repos.items():
        parity.checked_checkout(repo)
        refs, upstreams = parity.ref_inventory(repo)
        branch = parity.read(repo, "symbolic-ref", "-q", "HEAD", missing=True)
        line, _ = parity.resolve_line(
            refs,
            upstreams,
            os.fsdecode(branch.strip()),
            parity.line_override(policy, key),
        )
        if not line or line not in refs or parity.history_cut(repo):
            raise work.LocalRefusal(
                "candidate_base_missing", f"Fetch the full published line in {key}."
            )
        remote, _, name = line.removeprefix("refs/remotes/").partition("/")
        if not remote or remote.startswith("-") or not name:
            raise HarnessError("candidate_invalid_line")
        ref = f"refs/heads/{name}"
        env = parity.git_environment(repo)
        if "GIT_ALLOW_PROTOCOL" in os.environ:
            env["GIT_ALLOW_PROTOCOL"] = os.environ["GIT_ALLOW_PROTOCOL"]
        else:
            env.pop("GIT_ALLOW_PROTOCOL")
        try:
            answer = git(repo, "ls-remote", "--refs", remote, ref, env=env)
        except HarnessError:
            raise work.LocalRefusal(
                "candidate_remote_unavailable", f"Could not read {line} in {key}."
            ) from None
        if answer != os.fsencode(f"{refs[line]}\t{ref}\n"):
            raise work.LocalRefusal(
                "candidate_fetch_required",
                f"Fetch {line} in {key}, then run harness candidate refresh.",
            )
        lines[key], bases[key] = line, refs[line]
    return lines, bases


@contextmanager
def _preview(repo: Path) -> Generator[Path]:
    """Git sees the shared objects, but writes even intermediate trees privately."""
    objects = parity.checked_path(repo / ".git" / "objects")
    if "\n" in str(objects):
        raise HarnessError("candidate_object_path")
    fmt = parity.read(repo, "rev-parse", "--show-object-format").decode().strip()
    with TemporaryDirectory(prefix="harness-candidate-") as directory:
        bare = Path(directory)
        parity.read(bare, "init", "--bare", "--template=", f"--object-format={fmt}")
        (bare / "objects/info/alternates").write_bytes(os.fsencode(objects) + b"\n")
        parity.read(bare, "config", "user.name", "Candidate preview")
        parity.read(bare, "config", "user.email", "preview@example.invalid")
        yield bare


def _resolve(repos: dict[str, Path], sources: Sequence[str]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for spec in sources:
        name, sep, ref = spec.partition("=")
        if not sep and len(repos) == 1:
            name, ref = next(iter(repos)), spec
        if name not in repos or name in resolved or not ref.strip():
            raise work.LocalRefusal(
                "candidate_source", "Name each repository once with --source REPO=REF."
            )
        if ref == "BRANCH":
            raise work.LocalRefusal(
                "candidate_source",
                f"In {name}, put the name of the corrected branch in place of BRANCH.",
            )
        parity.checked_checkout(repos[name])
        tip = (
            receipts.git_commit_by_id if OID.fullmatch(ref) else receipts.git_commit_id
        )(repos[name], ref)
        if not tip:
            raise work.LocalRefusal(
                "candidate_source", f"No commit for {ref!r} in {name}."
            )
        resolved[name] = oid(tip)
    return resolved


def _conflict(
    repo: Path,
    key: str,
    member: Member,
    previous: list[Member],
    published: str,
    plan: land.Incoming,
    *,
    release: bool,
) -> Clash:
    """Compare the clashing change against every prefix in a single Git call."""
    line = [(f"base {published[:12]}", published)]
    for m in previous:
        if key in m.sources:
            s = m.sources[key]
            tip = s.testing
            if tip != line[-1][1]:
                line.append((m.unit, tip))
    commit = plan.clashing or plan.source
    data = "".join(f"{plan.base} -- {tip} {commit}\n" for _, tip in line)
    raw = parity.read(
        repo,
        "merge-tree",
        "--stdin",
        "--write-tree",
        "--name-only",
        "--no-messages",
        "-z",
        data=data.encode("ascii"),
    )
    try:
        replies = merge_preview.parse_previews(raw, len(line))
    except ValueError:
        raise HarnessError("land_merge_unreadable") from None
    if release:
        # The test line accepts this source. Which omitted change made
        # the conflict disappear? Another unrelated hold is not the reason.
        held = {m.unit for m in previous if m.hold or m.needs}
        for index in range(len(line) - 1, 0, -1):
            name = line[index][0]
            if name in held and replies[index - 1].conflicts and replies[index].tree:
                return Clash(key, [name, member.unit], plan)
        return Clash(
            key,
            [
                next(
                    m.unit
                    for m in reversed(previous)
                    if m.unit in held and key in m.sources
                ),
                member.unit,
            ],
            plan,
        )
    for (name, tip), reply in zip(line, replies, strict=True):
        if reply.conflicts:
            return Clash(
                key,
                [name, member.unit],
                replace(plan, conflicts=list(reply.conflicts)),
                published=tip == published,
            )
    raise HarnessError("land_merge_unreadable")


def _piece(
    repo: Path,
    key: str,
    target: str,
    member: Member,
    source: Source,
    previous: list[Member],
    published: str,
    landed: Sequence[landings.Landing | landings.Published],
    *,
    release: bool,
) -> Source:
    try:
        comes = land.plan(repo, target, source.tip, base=source.parent, landed=landed)
    except land.Refused as exc:
        if exc.code == "invalid_base":
            raise work.LocalRefusal(
                exc.code,
                f"Git could not verify the pinned parent of {member.unit} in {key}. Check the history and retry.",
            ) from None
        raise work.LocalRefusal(
            exc.code, f"{key} · {member.unit} · {exc.said}"
        ) from None
    if not comes.linear:
        raise work.LocalRefusal(
            "candidate_not_linear",
            f"{member.unit} has a merge commit in {key}. In the writer's checkout run "
            f"`git rebase {target}` to use the Build on commit and hand in again.",
        )
    if comes.conflicts or comes.clashing:
        raise _conflict(repo, key, member, previous, published, comes, release=release)
    if comes.error:
        raise HarnessError("candidate_merge_failed")
    if comes.migrations["rechain_needed"] and not member.rechain:
        raise work.LocalRefusal(
            "candidate_rechain_required",
            f"{key} · {member.unit} needs --rechain-migrations or a corrected source.",
        )
    if not comes.fresh and not source.commits and source.parent != source.tip:
        raise work.LocalRefusal(
            "candidate_no_change",
            f"No new commits for {member.unit} in {key}. Name a branch with changes above the published line.",
        )
    tip = land.prepare(repo, comes)[0] if comes.fresh else target
    if release:
        return replace(source, release=tip)
    commits = [c for c, _ in comes.commits]
    if not source.commits and comes.base in commits:
        commits = commits[commits.index(comes.base) + 1 :]
    return Source(
        source.parent if source.commits or source.parent == source.tip else comes.base,
        source.tip,
        source.commits or commits,
        comes.files,
        tip,
        tip,
    )


def _owned(source: Source, owners: dict[str, str]) -> Source:
    """Only the earliest unit in acceptance order can own a shared prefix."""
    if not source.commits and source.tip in owners and not source.testing:
        raise work.LocalRefusal(
            "candidate_no_change", f"These commits came in with {owners[source.tip]}."
        )
    index = 0
    while index < len(source.commits) and source.commits[index] in owners:
        index += 1
    if index:
        return replace(
            source, parent=source.commits[index - 1], commits=source.commits[index:]
        )
    return source


def _dependency(exc: HarnessError) -> bool:
    # Only a replay refusal can imply a dependency. Missing objects, timeouts
    # and failed Git calls must stop the write.
    return isinstance(exc, Clash) or exc.code in {
        "candidate_rechain_required",
        "land_non_linear_migrations",
    }


def _undo_dependency(
    previous: list[Member], changes: dict[str, Source], testing: dict[str, str]
) -> str:
    affected = {k: set(s.files) for k, s in changes.items() if s.testing != testing[k]}
    held = [
        m
        for m in reversed(previous)
        if (m.hold or m.needs) and affected.keys() & m.sources.keys()
    ]
    if not held:
        raise HarnessError("candidate_release_mismatch")
    for member in held:
        if any(
            affected[k].intersection(member.sources[k].files)
            for k in affected.keys() & member.sources.keys()
        ):
            return member.unit
    return held[0].unit


def _assemble(
    repos: dict[str, Path],
    old: Candidate,
    proposed: Candidate,
    history: dict[str, list[landings.Landing | landings.Published]],
    withdrawn: str = "",
    *,
    preview: bool = False,
) -> Candidate:
    """Keep the original IDs of unchanged prefixes. Move a whole unit or none of it."""
    testing, release = proposed.base.copy(), proposed.base.copy()
    prior_test, prior_release = old.base.copy(), old.base.copy()
    known: dict[tuple[str, str], tuple[Source, str, str]] = {}
    for m in old.members:
        for key, s in m.sources.items():
            known[m.unit, key] = (s, prior_test[key], prior_release[key])
            prior_test[key], prior_release[key] = s.testing, s.release
    listed = {m.unit for m in old.members}
    built: list[Member] = []
    owners: dict[str, dict[str, str]] = {k: {} for k in repos}
    for member in proposed.members:
        prepared: dict[str, Source] = {}
        needs = clash = clash_repo = ""
        problems: dict[str, HarnessError] = {}
        for key, original in member.sources.items():
            source = _owned(original, owners[key])
            before, onto, _ = known.get((member.unit, key), (source, "", ""))
            if source != before or testing[key] != onto or member.blocked:
                try:
                    source = _piece(
                        repos[key],
                        key,
                        testing[key],
                        member,
                        source,
                        built,
                        proposed.base[key],
                        history[key],
                        release=False,
                    )
                except HarnessError as exc:
                    if not _dependency(exc):
                        raise
                    problems[key] = exc
                    continue
            prepared[key] = _owned(source, owners[key])

        blocked = bool(problems)
        if blocked:
            key, problem = next(iter(problems.items()))
            moved = any(proposed.base[k] != old.base.get(k) for k in problems)
            can_wait = all(s.testing for s in member.sources.values()) and (
                bool(withdrawn) or member.blocked or moved
            )
            issues: list[str] = []
            for name, issue in problems.items():
                if isinstance(issue, Clash):
                    paths_text = ", ".join(map(repr, issue.report["paths"]))
                    issues.append(
                        f"{name} clashes with {issue.report['units'][0]} in {paths_text}"
                    )
                elif isinstance(issue, work.LocalRefusal):
                    issues.append(issue.said)
                else:
                    issues.append(f"Migration history no longer fits {name}.")
            clash = " · ".join(issues)
            if len(problems) > 1 or (not can_wait and len(member.sources) > 1):
                generation = (
                    proposed.generation if can_wait and not preview else old.generation
                )
                tips = {
                    k: "BRANCH" if k in problems else s.tip
                    for k, s in member.sources.items()
                }
                command = _accept_command(
                    member.unit,
                    member.owner,
                    tips,
                    member.rechain,
                    generation if member.unit in listed else "",
                )
                clash += f". Put the name of each corrected branch in place of BRANCH and submit all sources together with `{command}`."
                if not can_wait:
                    if not isinstance(problem, work.LocalRefusal):
                        raise work.LocalRefusal(problem.code, clash)
                    problem.said = f"{member.unit} · {clash}"
            elif isinstance(problem, Clash) and problem.published:
                clash_repo = key
            if not can_wait:
                raise problem
            if (member.blocked and member.needs) or (not moved and not member.clash):
                needs = member.needs or withdrawn
                clash = clash_repo = ""
            prepared = {
                key: replace(_owned(s, owners[key]), testing=testing[key])
                for key, s in member.sources.items()
            }
        elif not member.hold:
            for key, source in prepared.items():
                before, _, out = known.get((member.unit, key), (source, "", ""))
                if testing[key] == release[key]:
                    source = replace(source, release=source.testing)
                elif (
                    out == release[key]
                    and before.release != out
                    and before.tip == source.tip
                    and before.parent == source.parent
                ):
                    source = replace(source, release=before.release)
                else:
                    try:
                        source = _piece(
                            repos[key],
                            key,
                            release[key],
                            member,
                            source,
                            built,
                            proposed.base[key],
                            history[key],
                            release=True,
                        )
                    except HarnessError as exc:
                        if not _dependency(exc):
                            raise
                        if isinstance(exc, Clash):
                            needs = exc.report["units"][0]
                        else:
                            needs = next(
                                (
                                    m.unit
                                    for m in reversed(built)
                                    if (m.hold or m.needs) and key in m.sources
                                ),
                                "",
                            )
                            if not needs:
                                raise
                        break
                prepared[key] = source

        empty = not blocked and all(
            s.testing == testing[k] for k, s in prepared.items()
        )
        if not (needs or blocked or member.hold or empty) and all(
            s.release == release[k] for k, s in prepared.items()
        ):
            # For example, an undo of a held addition is empty on Release.
            # It must survive publication so the undo can follow the addition.
            needs = _undo_dependency(built, prepared, testing)
        for key, source in prepared.items():
            if needs or member.hold or blocked:
                source = prepared[key] = replace(source, release=release[key])
            testing[key], release[key] = source.testing, source.release
            owners[key].update(dict.fromkeys(source.commits, member.unit))
        built.append(
            replace(
                member,
                sources=prepared,
                needs=needs,
                blocked=blocked,
                adds_nothing=empty,
                clash=clash,
                clash_repo=clash_repo,
            )
        )
    # The current ranges already identify their prefixes. Preserve an old
    # end even if the same unit has since grown past it.
    past = {
        k: {
            c: claim
            for c, claim in rows.items()
            if c not in owners.get(k, {})
            or (owners[k][c] == claim.unit and claim.end is not False)
        }
        for k, rows in proposed.previous.items()
    }
    return replace(proposed, members=built, previous=surviving(built, past))


def _remaining(
    repos: dict[str, Path],
    old: Candidate,
    lines: dict[str, str],
    bases: dict[str, str],
) -> tuple[list[Member], dict[str, list[landings.Published]]]:
    """Only retire a member when its actual release commit is published in every sibling."""
    reached: dict[str, set[str]] = {}
    for key, repo in repos.items():
        commits = {
            m.sources[key].release
            for m in old.members
            if key in m.sources
            and not (m.hold or m.needs or m.blocked or m.adds_nothing)
        }
        reached[key] = parity.reached(repo, bases[key], commits | {old.base[key]})
        if lines[key] != old.lines[key] or old.base[key] not in reached[key]:
            raise HarnessError("candidate_base_rewritten")
    # Walk the *old* release, even if a later commit edited the same files.
    # An unchanged OID is still evidence. An unchanged prefix adds nothing.
    onto = old.base.copy()
    pairs: dict[str, list[landings.Published]] = {}
    for member in old.members:
        if member.hold or member.needs or member.blocked or member.adds_nothing:
            continue
        for key, source in member.sources.items():
            commit = source.release
            if commit != onto[key] and commit in reached[key]:
                pairs.setdefault(key, []).append(
                    landings.Published(source.tip, commit, onto[key], lines[key])
                )
            onto[key] = commit
    return [
        m
        for m in old.members
        if m.hold
        or m.needs
        or m.adds_nothing
        or m.blocked
        or any(s.release not in reached[key] for key, s in m.sources.items())
    ], pairs


def _ownership(old: Candidate, retired: set[str]) -> History:
    """Remember superseded sources, including deleted work in an amended commit.

    A prefix reused by a blocked member is still the earlier unit's tip.
    Only name an integrated tip when this unit advanced it.
    """
    owners = {
        k: {c: claim for c, claim in rows.items() if claim.unit not in retired}
        for k, rows in old.previous.items()
    }
    testing, release = old.base.copy(), old.base.copy()
    for member in old.members:
        for key, source in member.sources.items():
            if member.unit not in retired:
                own = owners.setdefault(key, {})
                end = Claim(member.unit, True)
                for commit in source.commits[:-1]:
                    own.setdefault(commit, Claim(member.unit, False))
                if source.commits:
                    own[source.tip] = end
                if source.testing != testing[key]:
                    own[source.testing] = end
                if source.release != release[key]:
                    own[source.release] = end
            testing[key], release[key] = source.testing, source.release
    return {k: rows for k, rows in owners.items() if rows}


def _start(
    repo: Path, current: Candidate, key: str, tip: str, unit: str, pos: int
) -> tuple[Source, set[str]]:
    """Return the boundary and only the incoming commits beyond it."""
    incoming: set[str] = set()
    prior = (
        current.members[pos].sources.get(key)
        if pos < len(current.members) and current.members[pos].unit == unit
        else None
    )
    owners = current.previous.get(key, {})
    later = {
        m.unit for m in current.members[pos:] if key in m.sources and m.unit != unit
    }
    parent = ""
    if owners or prior:
        chain = (
            parity.read(
                repo, "rev-list", "--topo-order", tip, "^" + current.base[key], "--"
            )
            .decode("ascii")
            .splitlines()
        )
        for commit in chain:
            claim = owners.get(commit)
            owner = claim.unit if claim else ""
            if claim and owner in later:
                if claim.end is False:
                    continue
                if claim.end is None:
                    raise work.LocalRefusal(
                        "candidate_unknown_boundary",
                        f"The older record cannot tell whether {commit[:12]} ended {owner} in {key}. "
                        f"Check the changes with {owner} before replacing {unit}.",
                    )
                onto = (
                    prior.tip
                    if prior and not current.members[pos].blocked
                    else current.base[key]
                )
                raise work.LocalRefusal(
                    "candidate_takes_unit",
                    f"{unit} includes {owner} ({commit[:12]}), which comes after it in {key}. "
                    f"Run `git rebase --onto {onto} {commit}` on the writer's branch and hand in again.",
                )
            if (owner and owner != unit) or (prior and commit == prior.parent):
                if commit == tip:
                    raise work.LocalRefusal(
                        "candidate_no_change",
                        f"These commits came in with {owner or unit}.",
                    )
                parent = commit
                break
            incoming.add(commit)
    return Source(parent, tip, [], [], "", ""), incoming


def _renamed_parent_position(
    current: Candidate, sources: dict[str, Source], incoming: dict[str, set[str]]
) -> int | None:
    """Infer a renamed parent only when every pinned ID singles out one waiter."""
    positions = {m.unit: i for i, m in enumerate(current.members)}
    matches = [
        i
        for i, m in enumerate(current.members)
        if m.blocked
        and m.needs
        and m.needs not in positions
        and all(k in incoming and s.parent in incoming[k] for k, s in m.sources.items())
    ]
    if len(matches) != 1:
        return None
    # In another repository the incoming unit may itself depend on a later unit.
    for key, source in sources.items():
        owner = current.previous.get(key, {}).get(source.parent)
        if owner and positions[owner.unit] >= matches[0]:
            return None
    return matches[0]


def _accept_command(
    unit: str, owner: str, tips: dict[str, str], rechain: bool, generation: str = ""
) -> str:
    command = ["harness", "candidate", "accept", unit, "--owner", owner]
    for key, tip in tips.items():
        command.extend(["--source", f"{key}={tip}"])
    if rechain:
        command.append("--rechain-migrations")
    if generation:
        command.extend(["--expect", generation, "--again"])
    return shlex.join(command)


def _place_retry(members: list[Member], pos: int, history: History) -> None:
    """Keep the waiter's dependants behind it, even across repositories."""

    def parents(member: Member) -> set[str]:
        return {member.needs} | {
            claim.unit
            for key, source in member.sources.items()
            if (claim := history.get(key, {}).get(source.parent))
        }

    required = parents(members[pos])
    last = max((i for i, m in enumerate(members) if m.unit in required), default=pos)
    if last <= pos:
        return
    moving = {members[pos].unit}
    earlier: list[Member] = []
    following = [members[pos]]
    for member in members[pos + 1 : last + 1]:
        if parents(member) & moving:
            if member.unit in required:
                raise work.LocalRefusal(
                    "candidate_cycle",
                    f"{member.unit} already depends on {members[pos].unit}. Correct the source to remove the cycle.",
                )
            moving.add(member.unit)
            following.append(member)
        else:
            earlier.append(member)
    members[pos : last + 1] = earlier + following


def _members(
    repos: dict[str, Path],
    current: Candidate,
    action: str,
    unit: str,
    owner: str,
    tips: dict[str, str],
    reason: str,
    again: bool,
    rechain: bool,
    actor: radar.Actor,
    pinned: bool,
) -> tuple[list[Member], Row]:
    notes: Row = {}
    members = current.members.copy()
    pos = next((i for i, m in enumerate(members) if m.unit == unit), len(members))
    found = members[pos] if pos < len(members) else None
    if action in ("accept", "preview"):
        named = owner or (found.owner if found else actor.thread_id)
        if not tips or not unit.strip() or not named.strip():
            raise HarnessError("candidate_input_missing")
        retry = bool(
            found
            and found.blocked
            and found.needs
            and not any(m.unit == found.needs for m in members)
            and (again or action == "preview")
        )
        if found:
            old = {key: s.tip for key, s in found.sources.items()}
            # A correction changes only the named repositories. Withdrawal
            # is the explicit way to remove part of a unit and start again.
            if again and (kept := sorted(old.keys() - tips.keys())):
                notes["kept"] = kept
            updated = old | tips
            if (
                not retry
                and old == updated
                and found.owner == named
                and found.rechain == rechain
            ):
                return members, notes
            if action == "accept" and (not again or (retry and not pinned)):
                command = _accept_command(
                    unit, named, tips, rechain, current.generation
                )
                raise work.LocalRefusal(
                    "candidate_changed_source",
                    f"{unit} · {found.owner} {old} → {named} {updated}. To replace it run {command}.",
                )
            tips = updated
        elif again:
            raise HarnessError("candidate_unknown_unit")
        if not found:
            pos = next(
                (i for i, m in enumerate(members) if m.blocked and m.needs == unit),
                len(members),
            )
        sources: dict[str, Source] = {}
        incoming: dict[str, set[str]] = {}
        for key, tip in tips.items():
            source = found.sources.get(key) if found and not retry else None
            if not source or source.tip != tip:
                source, incoming[key] = _start(
                    repos[key], current, key, tip, unit, len(members) if retry else pos
                )
            elif found and (found.blocked or found.rechain != rechain):
                # Replay from the pinned parent. A sibling may already be
                # published, and a blocked unit's stored tips omit its work.
                source = replace(source, testing="", release="")
            sources[key] = source
        if found:
            members[pos] = replace(
                found,
                owner=named,
                sources=sources,
                rechain=rechain,
                needs="",
                blocked=False,
                clash="",
                clash_repo="",
            )
            if retry:
                _place_retry(members, pos, current.previous)
        else:
            if pos == len(members):
                match = _renamed_parent_position(current, sources, incoming)
                if match is not None:
                    pos = match
                    notes["inserted_before"] = members[pos].unit
            members.insert(pos, Member(unit, named, sources, rechain=rechain))
    elif action != "refresh":
        if not found:
            raise HarnessError("candidate_unknown_unit")
        if action == "withdraw":
            if found.hold:
                notes["ended_hold"] = dict(
                    unit=unit, by=found.held_by, reason=found.hold
                )
            members.pop(pos)
        elif action == "hold" and reason.strip():
            members[pos] = replace(found, hold=reason, held_by=actor.thread_id)
        elif action == "include":
            members[pos] = replace(found, hold="", held_by="")
        else:
            raise HarnessError("candidate_invalid_action")
    return members, notes


def _answer(record: Candidate, *, preview: bool = False) -> Row:
    units = {m.unit for m in record.members}

    def reason(m: Member) -> str:
        if not m.needs:
            return " · ".join(filter(None, (m.hold, m.clash)))
        suffix = "" if m.needs in units else ", which was withdrawn"
        return m.hold or f"needs {m.needs}{suffix}"

    def recovery(m: Member) -> list[str]:
        if preview or not m.blocked or not m.needs or m.needs in units:
            return []
        tips = {k: s.tip for k, s in m.sources.items()}
        return [_accept_command(m.unit, m.owner, tips, m.rechain, record.generation)]

    return {
        "ok": True,
        "generation": record.generation,
        "retained": not preview,
        "state": "preview" if preview else "prepared",
        "lines": record.lines,
        "base": record.base,
        "testing": record.tips(),
        "release": record.tips(release=True),
        "members": [
            {
                "unit": m.unit,
                "owner": m.owner,
                "hold": reason(m),
                "needs": m.needs,
                "blocked": m.blocked,
                "clash": m.clash,
                "clash_repo": m.clash_repo,
                "adds_nothing": m.adds_nothing,
                "recovery": recovery(m),
                "held_by": m.held_by,
                "rechain": m.rechain,
                "sources": {
                    k: {"tip": s.tip, "parent": s.parent, "commits": s.commits}
                    for k, s in m.sources.items()
                },
            }
            for m in record.members
        ],
    }


def locate(
    config: paths.HarnessPaths, workspace: Path
) -> tuple[Store, dict[str, Path]]:
    here = parity.checked_workspace(workspace, children=False)
    ws = parity.checked_workspace(radar.canonical_workspace(here), children=False)
    workspace_policy.validate(ws)
    roots = parity.members(ws)
    repos = {receipts.canonical_repo_key(repo, ws): repo for repo in roots}
    if not repos or len(repos) != len(roots):
        raise HarnessError("candidate_repository_ambiguous")
    # Resolve HEAD in the writer's actual registration, not the lead's root.
    local = (
        repos
        if here == ws
        else {
            receipts.canonical_repo_key(repo, here): repo
            for repo in parity.members(here)
        }
    )
    if any(
        key not in repos or radar.canonical_workspace(repo) != repos[key]
        for key, repo in local.items()
    ):
        raise HarnessError("candidate_repository_ambiguous")
    return Store(config, ws, repos), local


def run(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    action: str,
    *,
    unit: str = "",
    owner: str = "",
    sources: Sequence[str] = (),
    reason: str = "",
    again: bool = False,
    rechain: bool = False,
    expected: str = "",
    timeout: float = candidate_results.DEFAULT_TIMEOUT,
) -> Row:
    writing = action not in ("status", "preview", "check")
    if writing and not landings.CANDIDATE_READY:
        raise work.LocalRefusal(
            "candidate_not_ready",
            "Candidate changes are not ready in this version, so nothing was changed.",
        )
    store, local = locate(config, workspace)
    ws = store.workspace
    raw, current = store.read()
    tips = _resolve(local, sources)
    existing = current.members if current else []
    enrolled = {key for m in existing for key in m.sources}
    single = len(store.repos) == 1 and ws in store.repos.values()
    keys = set(store.repos) if single else enrolled | tips.keys()
    if not keys <= store.repos.keys():
        raise HarnessError("candidate_repositories_changed")
    repos = {k: store.repos[k] for k in sorted(keys)}
    # A cached candidate remains useful during a remote outage. Check the
    # published SHA through the same bounded branch read as classic protection.
    if not writing and action != "preview" and current and existing:
        lines = {k: current.lines[k] for k in repos}
        bases = {k: current.base[k] for k in repos}
        moved_here = any(
            parity.ref_inventory(repo)[0].get(lines[k]) != bases[k]
            for k, repo in repos.items()
        )
    else:
        lines, bases = _published(ws, repos)
        moved_here = False
    old = current or Candidate("", lines, bases, [])
    if current:
        store.refs(current, "check")
    if expected and expected != old.generation:
        raise HarnessError("candidate_changed")
    moved = any(lines[k] != old.lines[k] or bases[k] != old.base[k] for k in enrolled)
    if (
        moved
        and action != "refresh"
        and (not expected or action in ("status", "check"))
    ):
        raise work.LocalRefusal(
            "candidate_base_moved",
            "The published line moved. Run harness candidate refresh. "
            f"If it conflicts, correct the source and retry with --expect {old.generation}.",
        )
    if action in ("status", "check"):
        visible = replace(old, lines=lines, base=bases)
        answer = _answer(visible)
        if not existing:
            if action == "check":
                raise work.LocalRefusal(
                    "candidate_empty", "Accept a source before requesting checks."
                )
            return answer
        if moved_here:
            return dict(
                answer,
                ok=False,
                code="candidate_base_moved",
                message="The cached line moved. Run harness candidate refresh.",
                release_state="unconfirmed",
                testing_state="unconfirmed",
            )
        answer.update(candidate_results.status(store, answer, timeout))
        if store.read()[0] != raw:
            raise HarnessError("candidate_changed")
        if action == "check":
            answer["ok"] = answer[unit + "_state"] == "passed"
        return answer

    pairs: dict[str, list[landings.Published]] = {}
    if moved:
        existing, pairs = _remaining({k: repos[k] for k in enrolled}, old, lines, bases)
        if writing and pairs:
            store.publish(raw, pairs)
    retired = {m.unit for m in old.members} - {m.unit for m in existing}
    previous = _ownership(old, retired)
    members, notes = _members(
        repos,
        replace(old, members=existing, base=bases, previous=previous),
        action,
        unit,
        owner,
        tips,
        reason,
        again,
        rechain,
        actor,
        bool(expected),
    )
    active = set(repos) if single else {k for m in members for k in m.sources}
    proposed = Candidate(
        token_hex(16),
        {k: lines[k] for k in sorted(active)},
        {k: bases[k] for k in sorted(active)},
        members,
        previous,
    )
    if (
        members == old.members
        and proposed.base == old.base
        and not (action == "refresh" and any(m.needs or m.blocked for m in members))
    ):
        if writing:
            with store.writing():
                if store.read()[0] != raw:
                    raise HarnessError("candidate_changed")
                store.refs(old, "prune")
        return _answer(old, preview=not writing) | notes
    with radar.open_db(config, ws) as db:
        records = landings.read(db, sorted(active)) if db is not None else {}
    history = {key: records[key].known if key in records else [] for key in active}
    if not writing:
        for key, rows in pairs.items():
            if key in history:
                history[key].extend(rows)
    with ExitStack() as stack:
        targets: dict[str, Path] = {}
        for key in proposed.base:
            repo = repos[key]
            if merge_preview.GitControls(repo).external_driver:
                raise HarnessError("candidate_external_merge_driver")
            targets[key] = repo if writing else stack.enter_context(_preview(repo))
        prepared = _assemble(
            targets,
            old,
            proposed,
            history,
            unit if action == "withdraw" else "",
            preview=not writing,
        )
    if _published(ws, repos) != (lines, bases) or _resolve(local, sources) != tips:
        raise HarnessError("candidate_inputs_changed")
    if writing:
        store.swap(raw, prepared)
    elif store.read()[0] != raw:
        raise HarnessError("candidate_changed")
    answer = _answer(prepared, preview=not writing) | notes
    aside = {m.unit for m in existing if m.blocked}
    if restored := [
        m.unit for m in prepared.members if m.unit in aside and not m.blocked
    ]:
        answer["restored"] = restored
    if waiting := notes.get("inserted_before"):
        if not any(m.unit == waiting and m.blocked for m in prepared.members):
            prior = next(m.needs for m in existing if m.unit == waiting)
            answer["resumed"] = (
                f"{waiting} now builds on {unit}, which carries the same commits as {prior}."
            )
    if action in ("accept", "preview"):
        for member in prepared.members:
            if member.unit == unit:
                transfers = {
                    c: previous[k][c].unit
                    for k, s in member.sources.items()
                    for c in s.commits
                    if c in previous.get(k, {}) and previous[k][c].unit != unit
                }
                if transfers:
                    answer["reassigned"] = transfers
    return answer
