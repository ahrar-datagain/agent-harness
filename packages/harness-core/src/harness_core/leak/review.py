"""Local-only comparisons over the value-free leak engine."""

from collections import defaultdict
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path

from harness_core import files, paths
from harness_core.errors import HarnessError

from . import registration
from .allow import AllowBinary
from .builtins import PRODUCT, STRICT
from .cache import ScanCache
from .denylist import Denylist
from .git import Identity, object_batch, scan_git
from .model import BlobRef, Evidence, Hit, LeakError, Match
from .registration import State
from .repository import Repository, Selection, oid
from .rules import Ruleset


def entries(denylist: Denylist, ev: Evidence, *, strict: bool) -> dict[str, str]:
    # Old product baselines could exempt a name found only inside another
    # word. Recompute it at the next protect, never from uncommitted text.
    kind = "literal" if strict else "word"
    result = {
        f"denylist:L{line}": ev.token(kind, normal, *sorted(profile))
        for (line, normal), profile in zip(
            denylist.literals(), denylist.profiles(), strict=True
        )
    }
    for line, rx in denylist.regexes():
        result[f"denylist:L{line}"] = ev.token("pattern", rx.pattern, str(rx.flags))
    return result


def cache_for(stack: ExitStack) -> ScanCache | None:
    try:
        db = paths.resolve().leak_seen_db
        files.ensure_private_dir(db.parent)
        return stack.enter_context(ScanCache.open(db))
    except OSError, HarnessError:
        return None


@dataclass
class Review:
    repo: Repository
    rules: Ruleset
    state: State
    terms: dict[str, str]
    identity: Identity | None

    def baseline(self, *, preview: bool) -> dict[str, int]:
        if not self.terms:
            return {}
        records = self.state.evidence()
        with ExitStack() as stack:
            scan_git(
                self.rules,
                self.repo.root,
                blobs=self.repo.tracked(),
                evidence=records,
                cache=None if preview else cache_for(stack),
            )
        found: dict[str, set[str]] = defaultdict(set)
        for match in records.matches:
            if match.hit.pattern_id in self.terms:
                found[match.hit.pattern_id].add(match.path)
        return {key: len(value) for key, value in found.items()}

    def signature(self, match: Match) -> str:
        rule = match.hit.pattern_id
        if not match.value or rule.startswith("scan."):
            return ""
        return self.state.evidence().token(
            "approval", self.terms.get(rule, rule), match.path, match.value
        )

    def filter(self, matches: Sequence[Match]) -> list[Match]:
        approvals = {a.signature for a in self.state.approvals.values() if a.approved}
        terms = set(self.state.terms)
        return [
            m
            for m in matches
            if self.terms.get(m.hit.pattern_id) not in terms
            and (not approvals or self.signature(m) not in approvals)
        ]

    def inspect(self, selection: Selection, *, use_cache: bool = True) -> list[Match]:
        with ExitStack() as stack:
            batch = stack.enter_context(object_batch(self.repo.root))
            cache = cache_for(stack) if use_cache else None
            changes = selection.changes
            after = list(selection.direct)
            for change in changes.values():
                after.extend(change.after)
            records = self.state.evidence()
            scan_git(
                self.rules,
                self.repo.root,
                blobs=list(dict.fromkeys(after)),
                commits=selection.commits,
                tags=selection.tags,
                refs=selection.refs,
                identity=self.identity,
                paths_only=selection.gitlinks,
                batch=batch,
                cache=cache,
                evidence=records,
            )
            new = self.filter(records.matches)
            if not new or not changes:
                return new

            # Equal object IDs at different paths or in different commits
            # must be compared to the appropriate set of old versions.
            sources = {m.source for m in new if m.value}
            owners: dict[tuple[str, str], list[str]] = defaultdict(list)
            for commit, change in changes.items():
                for ref in change.after:
                    if ref.sha in sources:
                        owners[ref.sha, records.token("path", ref.path)].append(commit)
            required = {
                commit
                for m in new
                if m.value
                for commit in owners.get((m.source, m.path), ())
            }
            older = [changes[commit].before for commit in required]
            older += [refs for commit in required for refs in changes[commit].also]
            old = list(dict.fromkeys(ref for refs in older for ref in refs))
            prior = self.state.evidence()
            scan_git(
                self.rules,
                self.repo.root,
                blobs=old,
                batch=batch,
                cache=cache,
                evidence=prior,
            )
            old_values: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
            # Partial reads cannot establish prior exemptions. A present
            # but unreadable archive must not hide a new finding either.
            incomplete: set[str] = set()
            for m in prior.matches:
                if m.hit.pattern_id == "scan.object_missing":
                    raise LeakError("leak_missing_history", rule="G.2")
                if m.hit.pattern_id.startswith("scan."):
                    incomplete.add(m.source)
            for m in prior.matches:
                if m.value and m.source not in incomplete:
                    old_values[m.source, m.path].add((m.hit.pattern_id, m.value))

            def files(refs: list[BlobRef]) -> dict[str, set[tuple[str, str]]]:
                """What was in each file, by its path."""
                found = defaultdict[str, set[tuple[str, str]]](set)
                for ref in refs:
                    path = records.token("path", ref.path)
                    found[path] |= old_values.get((ref.sha, path), set())
                return found

            known = {commit: files(changes[commit].before) for commit in required}
            also = {
                commit: [files(refs) for refs in changes[commit].also]
                for commit in required
            }
            findings: list[Match] = []
            for match in new:
                affected = owners.get((match.source, match.path))
                if not affected:
                    findings.append(match)
                    continue
                value = match.hit.pattern_id, match.value
                for commit in reversed(affected):
                    was = known[commit]
                    if value not in was[match.path] and all(
                        value in had[match.path] for had in also[commit]
                    ):
                        back = bool(also[commit])
                        findings.append(
                            replace(
                                match,
                                commit=commit[:12],
                                brought_back=back,
                                moved=any(value in values for values in was.values()),
                            )
                        )
                        break
            return findings


PRODUCT_NOTES = {
    "path.home": "your home path",
    "path.uid_runtime": "a user-specific runtime path",
    "addr.ipv4_tailnet": "a private network address",
    "addr.tailnet_host": "a private network host",
    "ref.t3": "a T3 reference",
}


@dataclass(slots=True)
class Group:
    first: Match
    note: bool
    places: int = 1
    # Only commit notes collapse different files into a single line.
    files: set[str] | None = None

    def priority(self) -> int:
        hit = self.first.hit
        if hit.is_denylist or hit.pattern_id.startswith("token."):
            return 0
        return 2 if self.note else 1


def group_findings(findings: list[Match], strict: bool, hook: str) -> list[Group]:
    groups: dict[tuple[str, str, str], Group] = {}
    for m in findings:
        rule = m.hit.pattern_id
        note = not strict and rule in PRODUCT_NOTES
        if note and hook == "pre-push":
            continue
        summary = note and hook == "commit-msg"
        # Use the private path and value digests. Two distinct files may
        # have the very same redacted display path.
        key = ("", rule, "") if summary else (m.path, rule, m.value)
        if group := groups.get(key):
            group.places += 1
            if group.files is not None:
                group.files.add(m.path)
        else:
            groups[key] = Group(m, note, files={m.path} if summary else None)
    return sorted(groups.values(), key=Group.priority)


class WorkspaceScan:
    """One local policy decision and match counter per CLI invocation."""

    def __init__(self, config: paths.HarnessPaths | None = None) -> None:
        self.config = config
        self.allowed_matches: int | None = None

    @cached_property
    def private(self) -> Denylist:
        return (
            Denylist.load_optional((self.config or paths.resolve()).leak_denylist)
            or Denylist.empty()
        )

    def _count(self) -> None:
        assert self.allowed_matches is not None
        self.allowed_matches += 1

    def ruleset(
        self,
        workspace: Path,
        *,
        classes: frozenset[str] = STRICT,
    ) -> Ruleset:
        from harness_core import workspace_policy

        allow = workspace_policy.allow_private_names(workspace)
        if allow and self.allowed_matches is None:
            self.allowed_matches = 0
        return Ruleset.local(
            self.private,
            classes=classes,
            on_allowed_literal=self._count if allow else None,
        )

    def review(self, repo: Repository) -> Review:
        """Validate explicit scans even if Git protection forbids all exceptions."""
        from harness_core import workspace_policy

        with workspace_policy.reader_scope():
            workspace_policy.validate(repo.root)
            state = registration.load(repo)
            protected = state is not None or registration.included(repo)
            return repository_review(
                repo, state or State(), self.private, scan=None if protected else self
            )

    def range_hits(
        self, repo: Repository, expr: str, *, ruleset: Ruleset | None = None
    ) -> list[Hit]:
        """Use the range CLI's effective policy and approvals, without writing state."""
        check = self.review(repo)
        selected = repo.commit_range(expr)
        findings = check.inspect(selected, use_cache=False)
        hits = [
            group.first.hit
            for group in group_findings(findings, check.state.strict, "")
            if not group.note
        ]
        # A caller-supplied policy may impose additional checks, never
        # substitute for the repository's own protections.
        if ruleset is not None and ruleset.hash != check.rules.hash:
            extra = Review(repo, ruleset, State(strict=True), {}, None)
            hits.extend(m.hit for m in extra.inspect(selected, use_cache=False))
        return hits


def repository_review(
    repo: Repository,
    state: State,
    private: Denylist,
    *,
    record: bool = False,
    scan: WorkspaceScan | None = None,
) -> Review:
    """Resolve the same profile, binary policy, identity and private term baselines for all Git readers."""
    state.strict = state.strict or repo.strict()
    if scan is not None and not state.strict:
        rules = scan.ruleset(repo.root, classes=PRODUCT)
    else:
        rules = Ruleset.local(
            private,
            classes=STRICT if state.strict else PRODUCT,
            allow_binary=AllowBinary.parse(repo.committed_policy())
            if state.strict
            else None,
        )
    current = repo.identity()
    token = state.identity_token(current)
    if record:
        state.identity = token
    return Review(
        repo,
        rules,
        state,
        entries(private, state.evidence(), strict=state.strict),
        current if state.identity == token else None,
    )


def push_selection(
    repo: Repository,
    remote: str,
    raw: bytes,
    known: bool,
    state: State,
    *,
    shared: bool,
) -> Selection:
    """Use only the supplied ref input and this receiver's tracking namespace."""
    refs: list[str] = []
    positive: list[str] = []
    negative: list[str] = []
    for line in raw.splitlines():
        fields = line.split(b" ")
        if len(fields) != 4:
            raise LeakError("leak_push_input", rule="G.2")
        local, tip, dest, previous = map(
            lambda b: b.decode("utf-8", "surrogateescape"), fields
        )
        if not local or not dest or len(oid(tip)) != len(oid(previous)):
            raise LeakError("leak_push_input", rule="G.2")
        if not tip.strip("0"):
            continue
        positive.append(tip)
        refs.extend([local, dest])
        if known:
            negative.append(previous)
    return repo.revisions(
        list(dict.fromkeys(positive)),
        list(dict.fromkeys(negative)),
        list(dict.fromkeys(refs)),
        tracking=state.exclusions(repo, remote)
        if shared and remote and negative
        else (),
    )
