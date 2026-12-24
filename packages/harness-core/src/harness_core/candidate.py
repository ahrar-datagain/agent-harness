"""Assemble the lead's ordered hand-ins without using a checkout for integration."""

from __future__ import annotations

import os
import shlex
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from itertools import batched
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

from harness_core import (
    candidate_results,
    candidate_runs,
    land,
    landed_sources,
    landings,
    merge_preview,
    parity,
    paths,
    radar,
    receipts,
    work,
    workspace_policy,
)
from harness_core.candidate_store import Candidate, Member, Replay, Row, Source, Store
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git, oid
from harness_core.leak.repository import lines as git_lines

# Of each commit its ID, its parents, its title, and then what a copy of it keeps.
_COMMITS = "log --no-show-signature --topo-order --reverse -z --stdin".split()
_COMMITS.append("--format=%H%x00%P%x00%h %s%x00%an%x00%ae%x00%aI%x00%B")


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


def _merged(repo: Path, asks: Sequence[str], *how: str) -> list[merge_preview.Preview]:
    """Each `base -- ours theirs` in one Git call."""
    raw = parity.read(
        repo,
        *("merge-tree", "--stdin", "--write-tree", "--name-only", "--no-messages"),
        *("-z", *how),
        data="".join(ask + "\n" for ask in asks).encode("ascii"),
    )
    try:
        return merge_preview.parse_previews(raw, len(asks))
    except ValueError:
        raise HarnessError("land_merge_unreadable") from None


def _conflict(
    repo: Path,
    key: str,
    member: Member,
    earlier: list[Member],
    published: str,
    plan: land.Incoming,
    *,
    release: bool,
) -> Clash:
    """Compare the clashing change against every prefix in a single Git call."""
    line = [(f"base {published[:12]}", published)]
    for m in earlier:
        if key in m.sources:
            s = m.sources[key]
            tip = s.testing
            if tip != line[-1][1]:
                line.append((m.unit, tip))
    commit = plan.clashing or plan.source
    replies = _merged(repo, [f"{plan.base} -- {tip} {commit}" for _, tip in line])
    if release:
        # The test line accepts this source. Which omitted change made
        # the conflict disappear? Another unrelated hold is not the reason.
        held = {m.unit for m in earlier if m.hold or m.needs}
        for index in range(len(line) - 1, 0, -1):
            name = line[index][0]
            if name in held and replies[index - 1].conflicts and replies[index].tree:
                return Clash(key, [name, member.unit], plan)
        return Clash(
            key,
            [
                next(
                    m.unit
                    for m in reversed(earlier)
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
    earlier: list[Member],
    published: str,
    landed: Sequence[landings.Landing | landings.Published],
    *,
    release: bool,
) -> Source:
    try:
        comes = land.plan(repo, target, source.tip, base=source.boundary, landed=landed)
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
            f"`git rebase --reapply-cherry-picks {target}` to use the Build on commit and hand in again. "
            "That leaves out what was made in the merge commit itself.",
        )
    if comes.conflicts or comes.clashing:
        raise _conflict(repo, key, member, earlier, published, comes, release=release)
    if comes.error:
        raise HarnessError("candidate_merge_failed")
    if comes.migrations["rechain_needed"] and not member.rechain:
        raise work.LocalRefusal(
            "candidate_rechain_required",
            f"{key} · {member.unit} needs --rechain-migrations or a corrected source.",
        )
    if release and not set(source.there).isdisjoint(c for c, _ in comes.fresh):
        # A rebase can copy an earlier change under a different commit ID.
        # This replay would bring back work omitted between the two lines.
        raise HarnessError("candidate_held_copy")
    tip, tree = land.prepare(repo, comes) if comes.fresh else (target, "")
    proof = Replay(
        dict(comes.steps or ()),
        comes.there,
        tree if comes.migrations["rechain_needed"] else "",
    )
    if release:
        return replace(source, release=tip, on_release=proof)
    return replace(
        source,
        files=comes.files,
        testing=tip,
        release=tip,
        on_testing=proof,
        on_release=proof,
    )


def _replay_range(source: Source, owners: dict[str, str]) -> Source:
    """Derive the replay suffix anew, including when a supplier has left."""
    cut = 0
    while cut < len(source.commits) and source.commits[cut] in owners:
        cut += 1
    return replace(source, cut=cut)


def _dependency(exc: HarnessError) -> bool:
    # Only a replay refusal can imply a dependency. Missing objects, timeouts
    # and failed Git calls must stop the write.
    return isinstance(exc, Clash) or exc.code in {
        "candidate_rechain_required",
        "land_non_linear_migrations",
    }


type Commit = tuple[str, ...]
type Ask = tuple[str, Commit, str]


def _lacking(repo: Path, asks: list[Ask], *how: str) -> set[tuple[str, Commit]]:
    """The commits that add to a line, both alone and with what follows up to the end asked for."""
    if not asks:
        return set()
    lines = list(dict.fromkeys(on for on, _, _ in asks))
    merges = [f"{on} -- {on} {on}" for on in lines]
    merges += [f"{c[1].split()[0]} -- {on} {end}" for on, c, end in asks]
    # What they make is thrown away. The preview of a hand-in is such a place already.
    with _preview(repo) if (repo / ".git").exists() else nullcontext(repo) as area:
        trees = [reply.tree for reply in _merged(area, merges, *how)]
    own, made = dict(zip(lines, trees, strict=False)), trees[len(lines) :]
    same = {a[:2] for a, tree in zip(asks, made, strict=True) if tree == own[a[0]]}
    return {ask[:2] for ask in asks} - same


def _lost(repo: Path, record: Candidate, key: str, old: str, *kept: str) -> str | None:
    """Name what the line of this record lacks of the commits in `kept..old`, if there are any.

    Only the resulting line counts, never who has a commit. It has one that adds nothing to it,
    and a later version of one that it had, if that never since goes back in without a clash.
    """
    if merge_preview.GitControls(repo).external_driver:
        raise HarnessError("candidate_external_merge_driver")

    def commits(*ends: str) -> list[Commit]:
        said = os.fsdecode(parity.read(repo, *_COMMITS, data=git_lines(ends)))
        return list(batched(said.split("\0")[:-1], 7, strict=True))

    base, tip = record.base[key], record.tips()[key]
    gone = commits(old, *("^" + c for c in (base, *kept)))
    if not gone:
        return None
    fork = parity.read(repo, "merge-base", old, base).decode().strip()
    line = commits(tip, base, "^" + fork)
    copies = {row[3:]: at for at, row in enumerate(line)}
    # Whose each commit of the line is. A unit that adds none ends where the one before does.
    units = [m for m in reversed(record.members) if key in m.sources]
    ends = {m.sources[key].testing: m.unit for m in units}
    ends[base] = by = "the published line"
    whose = {on: (by := ends.get(on, by)) for on, *_ in reversed(line)}
    lacks = _lacking(repo, [(tip, c, end) for c in gone for end in {c[0], old}])
    missing = [c for c in gone if (tip, c) in lacks]
    undone = {c: "" for c in missing if c[3:] not in copies}
    # A change beside it can hide that it went, and a rename where. Ask at every commit since.
    asks: list[Ask] = []
    for c in missing:
        for at in range(copies.get(c[3:], len(line)), len(line)):
            end = [g[0] for g in gone if copies.get(g[3:], at + 1) <= at][-1]
            asks += [(line[at][0], c, one) for one in {c[0], end}]
    lacks = _lacking(repo, asks, "-Xours")
    suspects = {c for _, c in lacks}
    differs = _lacking(repo, [ask for ask in asks if ask[1] in suspects])
    for on, c, _ in asks:
        if (on, c) in lacks:
            undone.setdefault(c, whose[on])
        elif (on, c) not in differs:
            undone.pop(c, None)
    lost: dict[str, list[str]] = {}
    for c, by in undone.items():
        lost.setdefault(by, []).append(c[2][:60])
    return " ".join(
        f"The line in {key} no longer has {landed_sources.named(names)}, {by} undid it."
        if by
        else f"Nobody else brings {landed_sources.named(names)} to the line in {key}."
        for by, names in lost.items()
    )


def _way_out(
    repo: Path, record: Candidate, key: str, unit: str, old: str, new: str
) -> str:
    """The rebase of a unit's branch, or what the line would lack after it."""
    look = f" `git log --oneline {new}..{old}` shows all that this leaves out."
    if not (lost := _lost(repo, record, key, old, new)):
        return f"Run `git rebase --onto {new} {old}` on {unit}'s branch.{look}"
    return (
        f"{lost} So no rebase is printed. Take out on purpose what can go, keep the rest on"
        f" {unit}'s branch, and settle with the others what they undid.{look}"
    )


def _undo_dependency(
    earlier: list[Member], changes: dict[str, Source], testing: dict[str, str]
) -> str:
    affected = {k: set(s.files) for k, s in changes.items() if s.testing != testing[k]}
    held = [
        m
        for m in reversed(earlier)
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
    graphs: dict[str, Graph],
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
    owners: Owners = {
        k: dict.fromkeys(proposed.published.get(k, ()), "") for k in repos
    }
    protected: Owners = {k: {} for k in repos}
    for member in proposed.members:
        prepared = {k: _replay_range(s, owners[k]) for k, s in member.sources.items()}
        needs = ""
        clash = clash_repo = ""
        problems: dict[str, HarnessError] = {}
        for key, source in prepared.items():
            before, onto, _ = known.get((member.unit, key), (source, "", ""))
            if before.tip == source.tip and before.parent != source.parent:
                lost = set(before.commits).difference(source.commits, owners[key])
                if lost:
                    raise work.LocalRefusal(
                        "candidate_incomplete",
                        f"Moving the start of {member.unit} in {key} would leave {min(lost)} without a supplier. Nothing was changed.",
                    )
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
            prepared[key] = source

        blocked = bool(problems)
        if problems:
            key, problem = next(iter(problems.items()))
            moved = any(proposed.base[k] != old.base.get(k) for k in problems)
            can_wait = all(s.testing for s in member.sources.values()) and (
                bool(withdrawn) or member.blocked or moved
            )
            command = ""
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
                # The child fitted this same base and did not change. Only
                # report its parent when this request replaced that parent.
                parents: dict[str, tuple[Clash, Source]] = {}
                for k, issue in problems.items():
                    child = member.sources[k]
                    was = known.get((child.origin, k))
                    for m in built:
                        if (
                            isinstance(issue, Clash)
                            and m.unit == child.origin
                            and was
                            and (parent := m.sources.get(k))
                            and parent.tip != was[0].tip
                            and (member.unit, k) in known
                            and known[member.unit, k][0] == child
                            and child.parent
                            in (was[0].tip, was[0].testing, was[0].release)
                        ):
                            parents[k] = (issue, parent)
                if parents.keys() == problems.keys() and not (moved or member.blocked):
                    # The line with the correction. This unit is set aside there.
                    rest = _assemble(
                        *(repos, old, proposed, history, graphs, member.unit),
                        preview=preview,
                    )
                    origin = member.sources[key].origin
                    said = [f"{origin} was not changed. {member.unit} stands on it."]
                    for k, (issue, parent) in parents.items():
                        way = _way_out(
                            *(repos[k], rest, k, member.unit),
                            *(member.sources[k].parent, parent.tip),
                        )
                        said.append(
                            f"It clashes with the correction in {k} ({', '.join(map(repr, issue.report['paths']))}). {way}"
                        )
                    together = (
                        f" with `{command}`, all sources together and each corrected branch in place of BRANCH"
                        if command
                        else ""
                    )
                    said.append(
                        f"Resolve conflicts and submit {member.unit} first{together}. Then retry {origin}."
                    )
                    first, _ = parents[key]
                    first.report["units"] = [origin, member.unit]
                    first.said = " ".join(said)
                raise problem
            for k in problems:
                origin = prepared[k].origin
                if origin and prepared[k].parent not in owners[k]:
                    needs, clash, clash_repo = origin, "", ""
                    break
        if blocked:
            prepared = {
                k: replace(s, testing=testing[k], on_testing=Replay())
                for k, s in prepared.items()
            }
        else:
            needs = next(
                (
                    protected[k][c]
                    for k, s in prepared.items()
                    for c in s.commits
                    if c in protected[k]
                ),
                "",
            )
        if not (blocked or needs or member.hold):
            for key, source in prepared.items():
                before, _, out = known.get((member.unit, key), (source, "", ""))
                if testing[key] == release[key]:
                    source = replace(
                        source, release=source.testing, on_release=source.on_testing
                    )
                elif (
                    out == release[key]
                    and before.release != out
                    and before.tip == source.tip
                    and before.boundary == source.boundary
                    and before.there == source.there
                ):
                    source = replace(
                        source, release=before.release, on_release=before.on_release
                    )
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
                        if exc.code == "candidate_held_copy":
                            omitted = [
                                m.unit
                                for m in built
                                if key in m.sources
                                and not m.blocked
                                and (m.hold or m.needs)
                            ]
                            needs = (
                                omitted[0]
                                if len(omitted) == 1
                                else (
                                    f"review of copied changes in {key}. Rebase only this unit's own changes onto the published line and submit again"
                                )
                            )
                            break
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

        empty = not (blocked or needs) and all(
            s.testing == testing[k] for k, s in prepared.items()
        )
        if not (needs or blocked or member.hold or empty) and all(
            s.release == release[k] for k, s in prepared.items()
        ):
            # For example, an undo of a held addition is empty on Release.
            # It must survive publication so the undo can follow the addition.
            needs = _undo_dependency(built, prepared, testing)
        exposed: dict[str, list[str]] = {}
        for key, source in prepared.items():
            if needs or member.hold or blocked:
                source = prepared[key] = replace(
                    source, release=release[key], on_release=Replay()
                )
            shown = {source.tip, *member.ends.get(key, ())}
            if source.testing != testing[key]:
                shown.add(source.testing)
            if source.release != release[key]:
                shown.add(source.release)
            exposed[key] = sorted(shown)
            testing[key], release[key] = source.testing, source.release
            if not (blocked or empty):
                owners[key].update(dict.fromkeys(source.own, member.unit))
            if member.hold or (needs and not blocked):
                protected[key].update(dict.fromkeys(source.own, member.unit))
        built.append(
            replace(
                member,
                sources=prepared,
                ends=exposed,
                needs=needs,
                blocked=blocked,
                adds_nothing=empty,
                clash=clash,
                clash_repo=clash_repo,
            )
        )
    result = replace(proposed, members=built)
    _check_lines(result, graphs, repos)
    return result


def _check_lines(
    record: Candidate, graphs: dict[str, Graph], repos: dict[str, Path]
) -> None:
    """Check both physical histories against the replay steps before publishing any refs."""
    testing, release = record.tips(), record.tips(release=True)
    outputs: dict[str, dict[str, tuple[str, str]]] = {}
    for key, base in record.base.items():
        data = git_lines([testing[key], release[key], "^" + base])
        raw = parity.read(
            repos[key],
            "rev-list",
            "--stdin",
            "--no-commit-header",
            "--format=%H %T %P",
            data=data,
        )
        outputs[key] = {}
        for row in raw.decode("ascii").splitlines():
            fields = row.split()
            if len(fields) != 3:
                raise work.LocalRefusal(
                    "candidate_incomplete",
                    f"Cannot verify the output history in {key}. Check the published line.",
                )
            commit, tree, parent = fields
            outputs[key][commit] = (tree, parent)

    for line in ("testing", "release"):
        supplied = {k: set(record.published.get(k, ())) for k in record.base}
        prior = record.base.copy()
        for m in record.members:
            for key, source in m.sources.items():
                tip, proof = (
                    (source.testing, source.on_testing)
                    if line == "testing"
                    else (source.release, source.on_release)
                )
                before, prior[key] = prior[key], tip
                missing = work.LocalRefusal(
                    "candidate_incomplete",
                    f"Cannot verify {m.unit} at {source.tip} on {line} in {key}. Nothing was changed. Check its source.",
                )
                if m.blocked or (line == "release" and (m.hold or m.needs)):
                    if tip != before:
                        raise missing
                    continue
                # Consume the exact chain backwards. A re-chain adds one final commit.
                actual = outputs[key]
                if proof.migration:
                    tree, tip = actual.get(tip, ("", ""))
                    if tree != proof.migration:
                        raise missing
                unchanged = set(proof.there)
                for commit in reversed(source.own):
                    if (
                        commit in unchanged
                        or commit in supplied[key]
                        and commit not in proof.trees
                    ):
                        continue
                    tree, parent = actual.get(tip, ("", ""))
                    if not parent or (
                        tip != commit and proof.trees.get(commit) != tree
                    ):
                        raise missing
                    tip = parent
                if tip != before:
                    raise missing
                supplied[key].update(source.own)
                commit = source.tip
                while commit != source.parent:
                    if commit not in supplied[key]:
                        raise work.LocalRefusal(
                            "candidate_incomplete",
                            f"{m.unit} is missing {commit} on {line} in {key}. Nothing was changed. Check its source.",
                        )
                    if commit not in graphs[key]:
                        break
                    (commit,) = graphs[key][commit]


type Graph = dict[str, list[str]]


def _ancestry(
    repo: Path,
    base: str,
    heads: set[str],
    records: list[landings.Landing | landings.Published],
    results: set[str],
) -> tuple[Graph, set[str]]:
    """One walk over all live ranges. Never try to open an obsolete end."""
    # The next source can continue beyond a previously published unit.
    mapped = [
        r for r in records if r.source_oid in heads or isinstance(r, landings.Published)
    ]
    targets = (results | {oid(r.commit) for r in mapped}) - heads
    if targets:
        # Old ledger targets can have been garbage collected.
        found = parity.read(
            repo, "cat-file", "--batch-check", data=git_lines(sorted(targets))
        )
        heads.update(
            row.split()[0]
            for row in found.decode("ascii").splitlines()
            if " commit " in row
        )
    data = git_lines([*sorted(heads), "^" + base])
    rows = parity.read(repo, "rev-list", "--parents", "--stdin", data=data)
    graph: Graph = {}
    for row in rows.decode("ascii").splitlines():
        commit, *parents = row.split()
        graph[commit] = parents
    published = heads - graph.keys()
    published.update({r.source_oid for r in mapped if r.commit in published})
    return graph, published


def _remaining(
    old: Candidate,
    tracked: dict[str, str],
    graphs: dict[str, Graph],
    published: dict[str, set[str]],
) -> tuple[list[Member], dict[str, list[landings.Published]]]:
    """A confirmed release covers the units on that line, each by its exact IDs."""
    included = [
        m for m in old.members if not (m.hold or m.needs or m.blocked or m.adds_nothing)
    ]
    for key in old.base.keys() & graphs.keys():
        if tracked[key] != old.lines[key] or old.base[key] in graphs[key]:
            raise HarnessError("candidate_base_rewritten")
    covered: set[str] = set()
    previous = {k: set(ids) for k, ids in old.published.items()}
    contributions: dict[tuple[str, str], list[str]] = {}
    for member in reversed(included):
        for key, s in member.sources.items():
            if s.release not in graphs[key] or (
                s.release != s.tip and s.release in published[key]
            ):
                covered.add(key)
            if key in covered:
                contributions[member.unit, key] = [
                    c for c in s.own if c not in previous.get(key, ())
                ]
    onto = old.base.copy()
    pairs: dict[str, list[landings.Published]] = {}
    # The lead may already have selected a head before a new hold was set.
    # An actual advance of Build on can therefore be on the line as well.
    tested = old.base.copy()
    for member in old.members:
        for key, s in member.sources.items():
            prior = tested[key]
            tested[key] = s.testing
            if (
                s.testing != prior
                and s.testing != s.release
                and s.testing not in graphs[key]
            ):
                omitted = set(s.there).union(previous.get(key, ()))
                brought = [
                    landings.Published(c, s.testing, prior, tracked[key])
                    for c in s.own
                    if c not in omitted
                ]
                if brought:
                    pairs.setdefault(key, []).extend(brought)
                    published[key].update(landings.coverage(s.commits, brought))
    retired: set[str] = set()
    for member in included:
        for key, s in member.sources.items():
            rows = [
                landings.Published(c, s.release, onto[key], tracked[key])
                for c in contributions.get((member.unit, key), ())
            ]
            published[key].update(landings.coverage(s.commits, rows))
            if rows and s.release != onto[key] and s.release not in graphs[key]:
                pairs.setdefault(key, []).extend(rows)
            onto[key] = s.release
        if all(set(s.commits) <= published[k] for k, s in member.sources.items()):
            retired.add(member.unit)
    return [m for m in old.members if m.unit not in retired], pairs


type Owners = dict[str, dict[str, str]]


def _intake(members: list[Member]) -> tuple[Owners, Owners]:
    """Only intake uses previously exposed ends. They never decide assembly."""
    active: Owners = {}
    ends: Owners = {}
    for member in members:
        for key, source in member.sources.items():
            if not member.blocked:
                active.setdefault(key, {}).update(
                    dict.fromkeys(source.own, member.unit)
                )
            ends.setdefault(key, {}).update(
                dict.fromkeys(member.ends[key], member.unit)
            )
    return active, ends


def _start(
    repo: Path,
    graph: Graph,
    current: Candidate,
    key: str,
    tip: str,
    unit: str,
    pos: int,
    owners: dict[str, str],
    ends: dict[str, str],
) -> tuple[Source, set[str]]:
    """One walk to the true start. Interior overlap affects placement, never the saved range."""
    prior = (
        current.members[pos].sources.get(key)
        if pos < len(current.members) and current.members[pos].unit == unit
        else None
    )
    later = {m.unit for m in current.members[pos:] if m.unit != unit}
    parent = origin = ""
    commits: list[str] = []
    incoming: set[str] = set()
    shared = False
    published = set(current.published.get(key, ()))
    crossed_publication = False
    commit = tip
    while commit in graph:
        parents = graph[commit]
        owner = ends.get(commit, "")
        if owner in later:
            onto = (
                prior.tip
                if prior and not current.members[pos].blocked
                else current.base[key]
            )
            way = _way_out(repo, current, key, unit, commit, onto)
            raise work.LocalRefusal(
                "candidate_takes_unit",
                f"{unit} includes {owner} ({commit[:12]}), which comes after it in {key}. "
                f"{way} Then hand in again without {owner}.",
            )
        supplier = owners.get(commit, owner)
        if supplier and supplier != unit and supplier not in later:
            if commit == tip:
                raise work.LocalRefusal(
                    "candidate_no_change", f"These commits came in with {supplier}."
                )
            shared = True
        # A published descendant does not prove that the branch below it
        # shipped too. Keep this gap even if its supplier is still on hold.
        if commit in published:
            crossed_publication = True
        if owner and owner != unit and not crossed_publication:
            parent, origin = commit, owner
            break
        if prior and commit == prior.parent and not crossed_publication:
            parent, origin = commit, prior.origin
            break
        if not shared:
            incoming.add(commit)
        commits.append(commit)
        if len(parents) != 1:
            base = current.base[key]
            merge = (
                f" That leaves out what was made in the merge commit {commit[:12]} itself."
                f" `git log --merges --cc {base}..{tip}` shows it."
                if parents
                else ""
            )
            raise work.LocalRefusal(
                "candidate_not_linear",
                f"{unit} needs linear history in {key}. Run `git rebase --reapply-cherry-picks {base}` on the writer’s branch and hand in again.{merge}",
            )
        parent = commit = parents[0]
    if not commits:
        raise work.LocalRefusal(
            "candidate_no_change",
            f"No new commits for {unit} in {key}. Name a branch with changes above the published line.",
        )
    commits.reverse()
    return Source(parent, tip, commits, [], "", "", origin), incoming


def _return_position(
    current: Candidate, sources: dict[str, Source], incoming: dict[str, set[str]]
) -> int | None:
    """Insert before the first matching waiter. All later ones replay in order."""
    positions = {m.unit: i for i, m in enumerate(current.members)}
    matches = [
        i
        for i, m in enumerate(current.members)
        if m.blocked
        and m.needs
        and all(k in incoming and s.parent in incoming[k] for k, s in m.sources.items())
    ]
    if not matches:
        return None
    # In another repository the incoming unit may itself depend on a later unit.
    for source in sources.values():
        if source.origin and positions[source.origin] >= matches[0]:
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


def _place_retry(members: list[Member], pos: int, owners: Owners) -> None:
    """Keep the waiter's dependants behind it, even across repositories."""

    def parents(member: Member) -> set[str]:
        return {member.needs} | {
            owners.get(key, {}).get(source.boundary, source.origin)
            for key, source in member.sources.items()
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


def _start_after(member: Member, tips: dict[tuple[str, str], str]) -> dict[str, str]:
    """The same explicit dependency that offers a new start can accept it."""
    if member.blocked or not member.needs:
        return {}
    return {
        key: s.tip
        for key, s in member.sources.items()
        if 0 < s.cut < len(s.commits) and tips.get((key, s.boundary)) == member.needs
    }


def _members(
    repos: dict[str, Path],
    graphs: dict[str, Graph],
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
    owners: Owners,
    ends: Owners,
    notes: Row,
) -> list[Member]:
    members = current.members.copy()
    pos = next((i for i, m in enumerate(members) if m.unit == unit), len(members))
    found = members[pos] if pos < len(members) else None
    if action in ("accept", "preview"):
        named = owner or (found.owner if found else actor.thread_id)
        if not tips or not unit.strip() or not named.strip():
            raise HarnessError("candidate_input_missing")
        retry = bool(
            found and found.blocked and found.needs and (again or action == "preview")
        )
        adopt: set[str] = set()
        if found:
            old = {key: s.tip for key, s in found.sources.items()}
            # A correction changes only the named repositories. Withdrawal
            # is the explicit way to remove part of a unit and start again.
            if again and (kept := sorted(old.keys() - tips.keys())):
                notes["kept"] = kept
            updated = old | tips
            if (again or action == "preview") and pinned and updated == old:
                offered = _start_after(
                    found,
                    {
                        (k, s.tip): m.unit
                        for m in members[:pos]
                        for k, s in m.sources.items()
                    },
                )
                if (
                    tips == offered
                    and named == found.owner
                    and rechain == found.rechain
                ):
                    adopt = set(offered)
            if (
                not retry
                and not adopt
                and old == updated
                and found.owner == named
                and found.rechain == rechain
            ):
                return members
            if action == "accept" and (not again or (retry and not pinned)):
                command = _accept_command(
                    unit, named, tips, rechain, current.generation
                )
                # It is tried out all the same, to say what the line lacks then.
                notes["replace"] = [
                    f"{unit} · {found.owner} {old} → {named} {updated}.",
                    f"To replace it run {command}.",
                ]
                retry = bool(found.blocked and found.needs)
            tips = updated
        elif again:
            raise HarnessError("candidate_unknown_unit")
        sources: dict[str, Source] = {}
        incoming: dict[str, set[str]] = {}
        for key, tip in tips.items():
            source = found.sources.get(key) if found and not retry else None
            if not source or source.tip != tip or key in adopt:
                source, incoming[key] = _start(
                    repos[key],
                    graphs[key],
                    current,
                    key,
                    tip,
                    unit,
                    len(members) if retry else pos,
                    owners.get(key, {}),
                    ends.get(key, {}),
                )
            elif found and (found.blocked or found.rechain != rechain):
                # Replay from the pinned parent. A sibling may already be
                # published, and a blocked unit's stored tips omit its work.
                source = replace(source, testing="", release="")
            if key in adopt and found:
                boundary = found.sources[key].boundary
                if source.parent != boundary:
                    raise work.LocalRefusal(
                        "candidate_changed",
                        "The offered start changed. Run harness candidate status.",
                    )
                notes.setdefault("adopted", []).append(
                    dict(repo=key, commit=boundary, unit=found.needs)
                )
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
                _place_retry(members, pos, owners)
        else:
            match = _return_position(current, sources, incoming)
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
    return members


@contextmanager
def _tried(notes: Row) -> Generator[None]:
    """Without --again a replacement is only tried out. Its answer is the command, whatever comes of it."""
    try:
        yield
    except HarnessError as exc:
        if "replace" not in notes:
            raise
        why = exc.said if isinstance(exc, work.LocalRefusal) else exc.code
        if why:
            notes["replace"].insert(1, f"What goes could not be checked: {why}")
        raise work.LocalRefusal(
            "candidate_changed_source", " ".join(notes["replace"])
        ) from None


def _answer(record: Candidate, *, preview: bool = False) -> Row:
    units = {m.unit for m in record.members}
    on_line = {k: set(ids) for k, ids in record.published.items()}
    released = {
        (k, c): m.unit
        for m in record.members
        if not (m.hold or m.needs or m.blocked or m.adds_nothing)
        for k, s in m.sources.items()
        for c in s.own
    }

    tips = {(k, s.tip): m.unit for m in record.members for k, s in m.sources.items()}

    def advice(m: Member) -> Row:
        reason = " · ".join(filter(None, (m.hold, m.clash)))
        retry: list[str] = []
        shared: list[str] = []
        if m.needs:
            suffix = ""
            if m.blocked:
                suffix = (
                    ", missing pinned commit"
                    if m.needs in units
                    else ", which was withdrawn"
                )
            reason = reason or f"needs {m.needs}{suffix}"
            selected = (
                {k: s.tip for k, s in m.sources.items()}
                if m.blocked
                else _start_after(m, tips)
            )
            if selected and not preview:
                retry.append(
                    _accept_command(
                        m.unit, m.owner, selected, m.rechain, record.generation
                    )
                )
                if not m.blocked:
                    shared = [m.sources[k].boundary for k in selected]
        return dict(hold=reason, recovery=retry, start_after=shared)

    return {
        "ok": True,
        "generation": record.generation,
        "shared": [
            dict(held=m.unit, repo=k, commit=c, supplier=released[k, c])
            for m in record.members
            if m.hold
            for k, s in m.sources.items()
            for c in s.commits[: s.cut]
            if (k, c) in released
        ],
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
                **advice(m),
                "needs": m.needs,
                "blocked": m.blocked,
                "clash": m.clash,
                "clash_repo": m.clash_repo,
                "adds_nothing": m.adds_nothing,
                "held_published": bool(m.hold)
                and all(
                    set(s.commits) <= on_line.get(k, set())
                    for k, s in m.sources.items()
                ),
                "held_by": m.held_by,
                "rechain": m.rechain,
                "sources": {
                    k: {
                        "tip": s.tip,
                        "parent": s.boundary,
                        "commits": s.own,
                        "start": s.parent,
                        "shared": s.commits[: s.cut],
                    }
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
    workspace_policy.settled(ws)
    if (ws / ".git").exists():
        owner = radar.resolve_workspace(ws, config=config)
        independent = (ws / ".harness.toml").is_file() and not any(
            p.is_file()
            for p in (
                owner / ".harness.toml",
                owner / "t3.json",
                work.db_path(config, owner),
            )
        )
        if owner != ws and not independent and ws in parity.members(owner):
            raise work.LocalRefusal(
                "candidate_repository_ambiguous",
                f"{ws.name} belongs to {owner}. Run the same command with --workspace {shlex.quote(str(owner))}.",
            )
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
    # An explicit group selects its single shared store. HEAD of the writer's
    # member still belongs to the checkout where the command was issued.
    cwd = Path.cwd()
    checkout = next((p for p in (cwd, *cwd.parents) if (p / ".git").is_file()), None)
    if (
        checkout
        and here == ws
        and (root := radar.canonical_workspace(checkout)) in roots
    ):
        local = {**local, receipts.canonical_repo_key(root, ws): checkout}
    if any(
        key not in repos or radar.canonical_workspace(repo) != repos[key]
        for key, repo in local.items()
    ):
        if checkout:
            owner = radar.resolve_workspace(
                radar.canonical_workspace(checkout), config=config
            )
            raise work.LocalRefusal(
                "candidate_repository_ambiguous",
                f"Name the owning folder with --workspace {shlex.quote(str(owner))}.",
            )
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
    machine: str = "",
) -> Row:
    writing = action not in ("status", "preview", "check")
    if writing and not landings.CANDIDATE_READY:
        raise work.LocalRefusal(
            "candidate_not_ready",
            "Candidate changes are not ready in this version, so nothing was changed.",
        )
    store, local = locate(config, workspace)
    ws = store.workspace
    raw, current = store.snapshot(timeout)
    if action == "status" and not (current and current.members):
        return _answer(current or Candidate("", {}, {}, []))
    tips = _resolve(local, sources)
    existing = current.members if current else []
    enrolled = {key for m in existing for key in m.sources}
    single = len(store.repos) == 1 and ws in store.repos.values()
    keys = set(store.repos) if single else enrolled | tips.keys()
    if not keys <= store.repos.keys():
        raise HarnessError("candidate_repositories_changed")
    repos = {k: store.repos[k] for k in sorted(keys)}
    # Only status can use cached publication evidence.
    if action == "status" and current and existing:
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
    if expected and expected != old.generation:
        raise HarnessError("candidate_changed")
    moved = any(lines[k] != old.lines[k] or bases[k] != old.base[k] for k in enrolled)
    if (
        moved
        and action != "refresh"
        and (not expected or action in ("status", "check", "run"))
    ):
        raise work.LocalRefusal(
            "candidate_base_moved",
            "The published line moved. Run harness candidate refresh. "
            f"If it conflicts, correct the source and retry with --expect {old.generation}.",
        )
    if action in ("status", "check", "run"):
        visible = replace(old, lines=lines, base=bases)
        answer = _answer(visible)
        if not existing:
            if action != "status":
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
        if action == "run" and (
            not machine or machine == "any" or unit not in ("release", "testing")
        ):
            raise work.LocalRefusal(
                "candidate_invalid_machine",
                "Name one machine with --on or use --on here.",
            )

        def confirm() -> None:
            if _published(ws, repos) != (lines, bases):
                raise HarnessError("candidate_inputs_changed")
            if store.snapshot(timeout)[0] != raw:
                raise HarnessError("candidate_changed")

        request = (
            candidate_runs.Request(unit, machine, confirm) if action == "run" else None
        )
        answer.update(candidate_results.status(store, answer, request))
        if store.read()[0] != raw:
            raise HarnessError("candidate_changed")
        answer["ok"] = action == "status" or answer[unit + "_state"] == "passed"
        return answer

    with radar.open_db(config, ws) as db:
        records = landings.read(db, sorted(repos), sources={}) if db is not None else {}
        destinations = (
            landings.publication_heads(db, sorted(repos)) if db is not None else {}
        )
    history = {key: records[key].made if key in records else [] for key in repos}
    heads = {k: {old.base.get(k, base)} for k, base in bases.items()}
    for m in existing:
        for k, s in m.sources.items():
            heads[k].update([s.parent, s.testing, s.release, *s.commits])
    for key, tip in tips.items():
        heads[key].add(tip)
    graphs: dict[str, Graph] = {}
    published: dict[str, set[str]] = {}
    for k, repo in repos.items():
        graphs[k], published[k] = _ancestry(
            repo, bases[k], heads[k], history[k], destinations.get(k, set())
        )
        published[k].update(old.published.get(k, ()))
    if destinations:
        # The input walk has now identified the previously unknown ancestors
        # of every incoming tip. Read only their pairs and the listed sources.
        wanted = {k: heads[k] | graphs[k].keys() for k in destinations}
        with radar.open_db(config, ws) as db:
            if db is None:
                raise HarnessError("candidate_changed")
            pairs_by_repo = landings.publications(db, wanted)
        for k, matches in pairs_by_repo.items():
            history[k].extend(matches)
            published[k].update(
                {r.source_oid for r in matches if r.commit in published[k]}
            )
    if moved:
        existing, pairs = _remaining(old, lines, graphs, published)
        if writing and pairs:
            store.publish(raw, pairs)
        for key, rows in pairs.items():
            history[key].extend(rows)
    owners, ends = _intake(existing)
    notes: Row = {}
    current = replace(
        old,
        members=existing,
        base=bases,
        published={
            k: [
                p.source_oid
                for p in rows
                if isinstance(p, landings.Published) and p.commit in published[k]
            ]
            for k, rows in history.items()
        },
    )
    with _tried(notes):
        members = _members(
            *(repos, graphs, current, action, unit, owner, tips, reason, again),
            *(rechain, actor, bool(expected), owners, ends, notes),
        )
    writing = writing and "replace" not in notes
    active = set(repos) if single else {k for m in members for k in m.sources}
    proposed = Candidate(
        token_hex(16),
        {k: lines[k] for k in sorted(active)},
        {k: bases[k] for k in sorted(active)},
        members,
        {
            k: sorted(
                published[k].intersection(
                    c
                    for m in members
                    if k in m.sources
                    for c in (m.sources[k].parent, *m.sources[k].commits)
                )
            )
            for k in active
        },
    )
    if (
        members == old.members
        and proposed.base == old.base
        and proposed.published == old.published
        and not (action == "refresh" and any(m.needs or m.blocked for m in members))
    ):
        if writing:
            with store.writing():
                if store.read()[0] != raw:
                    raise HarnessError("candidate_changed")
                store.refs(old, "prune")
        return _answer(old, preview=not writing) | notes
    with _tried(notes), ExitStack() as stack:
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
            graphs,
            unit if action == "withdraw" else "",
            preview=not writing,
        )
        if "replace" in notes:
            (was,) = (m.sources for m in existing if m.unit == unit)
            for k in was.keys() & tips.keys():
                tip, s = tips[k], was[k]
                lost = _lost(targets[k], prepared, k, s.tip, tip, s.parent)
                if lost is not None:
                    look = f"`git log --oneline {tip}..{s.tip}` shows all that goes."
                    notes["replace"][1:1] = filter(None, [lost, look])
            raise work.LocalRefusal("candidate_changed_source", "")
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
    changed = [
        dict(repo=k, commit=c, unit=m.unit, former=owners[k][c])
        for m in prepared.members
        if not m.blocked
        for k, s in m.sources.items()
        for c in s.own
        if c in owners.get(k, {}) and owners[k][c] != m.unit
    ]
    names = {m.unit for m in existing}
    prior_copies = {
        (m.unit, k, s.tip): (set(s.there), m.needs if m.needs in names else "")
        for m in existing
        for k, s in m.sources.items()
        if s.there
    }
    for m in prepared.members:
        if m.blocked:
            continue
        for k, s in m.sources.items():
            previous = prior_copies.get((m.unit, k, s.tip))
            if previous:
                copies, supplier = previous
                for c in sorted(copies.intersection(s.own).difference(s.there)):
                    changed.append(
                        dict(
                            repo=k,
                            commit=c,
                            unit=m.unit,
                            former=supplier or "an earlier unit",
                        )
                    )
    if changed:
        answer["transfers"] = changed
    previously = {
        (m.unit, k): set(s.own) for m in existing for k, s in m.sources.items()
    }
    restored_ids = [
        dict(unit=m.unit, repo=k, commit=c)
        for m in prepared.members
        if not m.blocked
        for k, s in m.sources.items()
        for c in landings.gap(s.own, published[k])
        if c not in previously.get((m.unit, k), ())
    ]
    if restored_ids:
        answer["restored_commits"] = restored_ids
    return answer
