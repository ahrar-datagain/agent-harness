"""Local-only comparisons over the value-free leak engine."""

from collections import defaultdict
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace

from harness_core import files, paths
from harness_core.errors import HarnessError

from .cache import ScanCache
from .denylist import Denylist
from .git import Identity, object_batch, scan_git
from .model import BlobRef, Evidence, LeakError, Match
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
            before: dict[str, list[BlobRef]] = {}
            after = list(selection.direct)
            for commit, change in selection.changes.items():
                before[commit] = change.before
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
            if not new or not before:
                return new

            # Equal object IDs at different paths or in different commits
            # must be compared to the appropriate set of old versions.
            sources = {m.source for m in new if m.value}
            owners: dict[tuple[str, str], list[str]] = defaultdict(list)
            for commit, change in selection.changes.items():
                for ref in change.after:
                    if ref.sha in sources:
                        owners[ref.sha, records.token("path", ref.path)].append(commit)
            required = {
                commit
                for m in new
                if m.value
                for commit in owners.get((m.source, m.path), ())
            }
            old = list(
                dict.fromkeys(ref for commit in required for ref in before[commit])
            )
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
            known: dict[str, set[tuple[str, str]]] = defaultdict(set)
            for commit in required:
                for ref in before[commit]:
                    known[commit].update(
                        old_values.get((ref.sha, records.token("path", ref.path)), ())
                    )
            findings: list[Match] = []
            for match in new:
                affected = owners.get((match.source, match.path))
                if not affected:
                    findings.append(match)
                    continue
                for commit in reversed(affected):
                    if (match.hit.pattern_id, match.value) not in known[commit]:
                        findings.append(replace(match, commit=commit[:12]))
                        break
            return findings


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
