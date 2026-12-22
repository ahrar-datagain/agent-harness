"""Assemble the lead's ordered hand-ins without using a checkout for integration."""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

from harness_core import (
    candidate_results,
    land,
    merge_preview,
    parity,
    paths,
    radar,
    receipts,
    work,
    workspace_policy,
)
from harness_core.candidate_store import Candidate, Member, Row, Source, Store
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git, oid


class Clash(work.LocalRefusal):
    def __init__(self, repo: str, units: list[str], plan: land.Incoming) -> None:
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
        tip = (
            receipts.git_commit_by_id if OID.fullmatch(ref) else receipts.git_commit_id
        )(repos[name], ref)
        if not tip:
            raise work.LocalRefusal(
                "candidate_source", f"No commit for {ref!r} in {name}."
            )
        resolved[name] = oid(tip)
    return resolved


def _piece(
    repo: Path,
    key: str,
    target: str,
    member: Member,
    previous: list[Member],
    *,
    release: bool,
    base: str,
) -> Source:
    source = member.sources[key]
    try:
        comes = land.plan(repo, target, source.tip, base=base)
    except land.Refused as exc:
        raise work.LocalRefusal(
            exc.code, f"{key} · {member.unit} · {exc.said}"
        ) from None
    if comes.conflicts or comes.clashing:
        owners = [
            m.unit
            for m in previous
            if key in m.sources
            and not (release and m.hold)
            and set(comes.conflicts).intersection(m.sources[key].files)
        ]
        raise Clash(key, [*(owners or [f"base {target[:12]}"]), member.unit], comes)
    if comes.error:
        raise HarnessError("candidate_merge_failed")
    if comes.migrations["rechain_needed"] and not member.rechain:
        raise work.LocalRefusal(
            "candidate_rechain_required",
            f"{key} · {member.unit} needs --rechain-migrations or a corrected source.",
        )
    if not comes.fresh:
        if not source.commits:
            raise work.LocalRefusal(
                "candidate_no_change", f"No new commits for {member.unit} in {key}."
            )
        tip = target
    else:
        tip, _ = land.prepare(repo, comes)
    if release:
        return replace(source, release=tip)
    # Already-applied leading commits belong to the prefix, not to this unit.
    commits = [c for c, _ in comes.commits]
    if not source.commits and comes.base in commits:
        commits = commits[commits.index(comes.base) + 1 :]
    return Source(
        base if source.commits else comes.base,
        source.tip,
        source.commits or commits,
        comes.files,
        tip,
        tip,
    )


def _assemble(repos: dict[str, Path], old: Candidate, proposed: Candidate) -> Candidate:
    """Reuse a prefix only while the actual input and target IDs still match."""
    testing, release = proposed.base.copy(), proposed.base.copy()
    prior_test, prior_release = old.base.copy(), old.base.copy()
    known: dict[tuple[str, str], tuple[Source, str, str]] = {}
    for m in old.members:
        for key, s in m.sources.items():
            known[m.unit, key] = (s, prior_test[key], prior_release[key])
            prior_test[key], prior_release[key] = s.testing, s.release
    built: list[Member] = []
    for member in proposed.members:
        prepared: dict[str, Source] = {}
        for key, source in member.sources.items():
            repo = repos[key]
            before, onto, out = known.get((member.unit, key), (source, "", ""))
            same = source == before and bool(source.parent)
            if not same or onto != testing[key]:
                source = _piece(
                    repo,
                    key,
                    testing[key],
                    member,
                    built,
                    release=False,
                    base=source.parent,
                )
            if member.hold:
                source = replace(source, release=release[key])
            elif testing[key] == release[key]:
                source = replace(source, release=source.testing)
            elif not same or out != release[key] or before.release == out:
                source = _piece(
                    repo,
                    key,
                    release[key],
                    replace(member, sources={key: source}),
                    built,
                    release=True,
                    base=source.parent,
                )
            else:
                source = replace(source, release=before.release)
            testing[key], release[key] = source.testing, source.release
            prepared[key] = source
        built.append(replace(member, sources=prepared))
    return replace(proposed, members=built)


def _remaining(
    repos: dict[str, Path],
    old: Candidate,
    lines: dict[str, str],
    bases: dict[str, str],
) -> list[Member]:
    """Only retire a member when its actual release commit is published in every sibling."""
    reached: dict[str, set[str]] = {}
    for key, repo in repos.items():
        commits = {
            m.sources[key].release
            for m in old.members
            if key in m.sources and not m.hold
        }
        reached[key] = parity.reached(repo, bases[key], commits | {old.base[key]})
        if lines[key] != old.lines[key] or old.base[key] not in reached[key]:
            raise HarnessError("candidate_base_rewritten")
    return [
        m
        for m in old.members
        if m.hold or any(s.release not in reached[key] for key, s in m.sources.items())
    ]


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
) -> list[Member]:
    members = current.members.copy()
    pos = next((i for i, m in enumerate(members) if m.unit == unit), len(members))
    found = members[pos] if pos < len(members) else None
    if action in ("accept", "preview"):
        named = owner or (found.owner if found else actor.thread_id)
        if not tips or not unit.strip() or not named.strip():
            raise HarnessError("candidate_input_missing")
        if found:
            old = {key: s.tip for key, s in found.sources.items()}
            if old == tips and found.owner == named and found.rechain == rechain:
                return members
            if not again and action == "accept":
                command = [
                    "harness",
                    "candidate",
                    "accept",
                    unit,
                    "--owner",
                    named,
                    "--expect",
                    current.generation,
                ]
                for key, tip in tips.items():
                    command.extend(["--source", f"{key}={tip}"])
                if rechain:
                    command.append("--rechain-migrations")
                raise work.LocalRefusal(
                    "candidate_changed_source",
                    f"{unit} · {found.owner} {old} → {named} {tips}. To replace it run {shlex.join([*command, '--again'])}.",
                )
        elif again:
            raise HarnessError("candidate_unknown_unit")
        sources = {key: Source("", tip, [], [], "", "") for key, tip in tips.items()}
        if found:
            for key, item in sources.items():
                previous = found.sources.get(key)
                if previous:
                    # An appended fix on the original branch still starts AFTER
                    # the original parent, even if it has since been withdrawn.
                    present = parity.reached(repos[key], item.tip, {previous.parent})
                    if previous.parent in present:
                        sources[key] = replace(item, parent=previous.parent)
            members[pos] = replace(found, owner=named, sources=sources, rechain=rechain)
        else:
            members.append(Member(unit, named, sources, rechain=rechain))
    elif action != "refresh":
        if not found:
            raise HarnessError("candidate_unknown_unit")
        if action == "withdraw":
            members.pop(pos)
        elif action == "hold" and reason.strip():
            members[pos] = replace(found, hold=reason, held_by=actor.thread_id)
        elif action == "include":
            members[pos] = replace(found, hold="", held_by="")
        else:
            raise HarnessError("candidate_invalid_action")
    return members


def _answer(record: Candidate, *, preview: bool = False) -> Row:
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
                "hold": m.hold,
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
    here = parity.checked_workspace(workspace)
    ws = parity.checked_workspace(radar.canonical_workspace(here))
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
    before_replace: Callable[[str], None] | None = None,
) -> Row:
    store, local = locate(config, workspace)
    ws, repos = store.workspace, store.repos
    writing = action not in ("status", "preview", "check")
    with store.writing(actor) if writing else nullcontext():
        raw, current, discard = store.read()
        if discard:
            if not writing:
                raise work.LocalRefusal(
                    "candidate_interrupted",
                    "Run harness candidate refresh to reconcile interrupted ref updates.",
                )
            raw = store.recover(raw, current, discard)
        lines, bases = _published(ws, repos)
        old = current or Candidate("", lines, bases, [])
        if current:
            store.refs(current, "check")
        if expected and expected != old.generation:
            raise HarnessError("candidate_changed")
        moved = lines != old.lines or bases != old.base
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
        if action == "check":
            return candidate_results.begin(store, _answer(old), unit)
        if action == "status":
            answer = _answer(old)
            if checks := candidate_results.status(store, answer):
                if store.read()[0] != raw:
                    raise HarnessError("candidate_changed")
                answer["checks"] = checks
                for label, results in checks.items():
                    answer[label + "_state"] = candidate_results.overall(
                        results, answer[label]
                    )
            return answer
        # A writer must be able to fix a conflict caused by the new base. Require
        # the previous generation explicitly before combining a change and refresh.
        active = (
            replace(old, members=_remaining(repos, old, lines, bases)) if moved else old
        )
        tips = _resolve(local, sources)
        members = _members(
            repos, active, action, unit, owner, tips, reason, again, rechain, actor
        )
        if members == old.members and bases == old.base:
            return _answer(old, preview=not writing)
        proposed = Candidate(token_hex(16), lines, bases, members)
        with ExitStack() as stack:
            targets: dict[str, Path] = {}
            for key, repo in repos.items():
                controls = merge_preview.GitControls(repo)
                if controls.external_driver:
                    raise HarnessError("candidate_external_merge_driver")
                targets[key] = repo if writing else stack.enter_context(_preview(repo))
            prepared = _assemble(targets, old, proposed)
        if again and before_replace:
            prior = next(m for m in old.members if m.unit == unit)
            prior_tips = {k: s.tip for k, s in prior.sources.items()}
            before_replace(
                f"Replacing {unit} · {prior.owner} {prior_tips} → {owner} {tips}"
            )
        if _published(ws, repos) != (lines, bases) or _resolve(local, sources) != tips:
            raise HarnessError("candidate_inputs_changed")
        if writing:
            store.swap(raw, current, prepared)
        elif store.read()[0] != raw:
            raise HarnessError("candidate_changed")
        return _answer(prepared, preview=not writing)
