"""What a work item can still show of its close, without reading conversations or asking a ticket service.

A close names the independent review it counted, but need not have one and need not
have run tests. Count only where both can be checked against the same committed
trees. Neither says whether the result went live or helped the person who asked.
"""

import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from harness_core import (
    colophon_tickets,
    migration_view,
    parity,
    paths,
    proof_plan,
    radar,
    readings,
    receipts,
    verify,
    verify_policy,
    work,
    work_scope,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID

type Row = dict[str, Any]
type Trees = dict[str, str]
type Pair = tuple[str, str]


def _id(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def identity(
    workspace: str,
    work_id: str,
    created_at: int,
    colophon_workspace_id: str,
    project_key: str,
    colophon_key: str,
) -> tuple[str, str, bool]:
    """Ticket scope, stable work record and whether the ticket was identified.

    workspace is radar.workspace_id(root). The work record keeps its ID when
    an offline create gets a ticket, somebody takes it over or it opens again.
    """
    occurrence = _id("work", workspace, work_id, str(created_at))
    space, project = colophon_workspace_id.strip(), project_key.strip().upper()
    key = colophon_key.strip().upper()
    if (
        space
        and colophon_tickets.ISSUE_KEY_RE.fullmatch(key)
        and key.partition("-")[0] == project
    ):
        return _id("ticket", space, project, key), occurrence, True
    return _id("unbound", occurrence), occurrence, False


def _object(value: object) -> Row:
    return cast(Row, value) if isinstance(value, dict) else {}


def _names(raw: str | None) -> list[str]:
    values: object = json.loads(raw or "null")
    if isinstance(values, list) and all(
        isinstance(v, str) and v for v in cast(list[object], values)
    ):
        return cast(list[str], values)
    return []


def _oids(value: object) -> Trees:
    given = _object(value)
    return (
        given
        if all(isinstance(v, str) and OID.fullmatch(v) for v in given.values())
        else {}
    )


@dataclass
class _Item:
    row: Row
    at: int
    history: list[tuple[int, _Item]] = field(default_factory=list[tuple[int, "_Item"]])
    kind: str = ""
    opened: int = 0
    again: bool = False
    failed: int = 0
    run: str = ""
    tree: str = ""
    submitted: Row | None = None
    basis: Row = field(default_factory=dict[str, Any])
    old: set[str] = field(default_factory=set[str])
    producers: list[sqlite3.Row] = field(default_factory=list[sqlite3.Row])

    @property
    def review(self) -> str:
        evaluation = _object(self.basis.get("evaluation"))
        if (
            evaluation.get("kind") == "review"
            and evaluation.get("identity_source") == "self_declared"
        ):
            return str(evaluation.get("id") or "")
        return ""

    def see(self, kind: str, at: int, meta: Row) -> None:
        # A start of an open item is a handover. Only opening it again ends the
        # previous proof. last_receipt_id itself survives even that.
        if kind in ("start", "contract_updated"):
            closed = self.kind in (
                "land",
                "done",
                "closed_unverified",
                "certification_gone",
            )
            if closed or meta.get("opened_again") or kind == "contract_updated":
                if closed or meta.get("opened_again"):
                    # Save the previous close before resetting its proof. The
                    # current item row now names the new run, not the old one.
                    prior = replace(
                        self,
                        old=self.old.intersection((self.run, self.review)),
                        history=[],
                    )
                    prior.row = dict(
                        self.row,
                        status="landed",
                        last_receipt_id=self.run,
                        last_tree_sha=receipts.tree_subject(self.trees())[1]
                        if self.trees()
                        else "",
                    )
                    self.history.append((at, prior))
                self.again = self.again or closed or bool(meta.get("opened_again"))
                self.old.update((self.run, self.review))
                self.run = self.tree = ""
                self.submitted = None
                self.failed = 0
                self.opened = at
            elif not self.opened:
                self.opened = at
        elif kind in ("verify", "submit"):
            if kind == "submit":
                self.submitted = meta
            if kind == "verify" or meta.get("receipt_id"):
                self.run = str(meta.get("receipt_id") or "")
                self.tree = str(meta.get("tree_sha") or "") if kind == "verify" else ""
                self.failed = at if kind == "verify" and meta.get("ok") is False else 0
        elif kind == "attempt":
            if meta.get("outcome") == "returned":
                self.failed = at
        elif kind in ("land", "closed_unverified", "close_taken_back", "done"):
            self.basis = _object(meta.get("basis"))
        self.kind, self.at = kind, at

    def trees(self) -> Trees:
        # CloseSubject.judged includes a synthetic member for the whole when
        # several repositories were judged. It is never itself a repository.
        trees = _oids(self.basis.get("trees"))
        if len(trees) <= 1:
            return trees
        whole = max(trees, key=len)
        members = {k: v for k, v in trees.items() if k != whole}
        return (
            members if receipts.tree_subject(members) == (whole, trees[whole]) else {}
        )


def _items(db: sqlite3.Connection, first: int, end: int) -> list[_Item]:
    items = {
        r["id"]: _Item(dict(r), r["created_at"])
        for r in db.execute(
            """SELECT id, colophon_key, colophon_workspace_id, project_key, created_at,
                      status, thread_id, title, active_contract_gen, files_json, scope_json, last_receipt_id, last_tree_sha, judged_version
                 FROM work_items WHERE created_at < ? AND
                   (created_at >= ? OR id IN (SELECT work_id FROM work_events
                     WHERE created_at >= ? AND created_at < ?))""",
            (end, first, first, end),
        )
    }
    if not items:
        return []
    ids = json.dumps(list(items))
    # Work events have an order even when several were recorded in one second.
    for wid, kind, at, raw in db.execute(
        """SELECT e.work_id,e.kind,e.created_at,e.meta_json
             FROM json_each(?) j CROSS JOIN work_events e ON e.work_id=j.value
            WHERE e.created_at < ? AND e.kind IN ('start','contract_updated','verify','attempt','submit','land','done',
                  'closed_unverified','certification_gone','close_taken_back')
            ORDER BY e.id""",
        (ids, end),
    ):
        items[wid].see(kind, at, _object(json.loads(raw)))
    for producer in db.execute(
        """SELECT p.* FROM json_each(?) j CROSS JOIN work_producers p ON p.work_id=j.value""",
        (ids,),
    ):
        items[producer["work_id"]].producers.append(producer)
    return [item for item in items.values() if first <= item.at < end]


def _revisions(
    root: Path, repos: Mapping[str, Path], items: list[_Item]
) -> dict[Pair, Pair]:
    """Check the commit itself and its tree in one local Git read per repository."""
    wanted: dict[str, set[str]] = defaultdict(set)
    for item in items:
        for member, commit in _oids(item.basis.get("commits")).items():
            wanted[member].add(commit)
    found: dict[Pair, Pair] = {}
    for repo_id, repo in repos.items():
        member = receipts.canonical_repo_key(repo, root)
        if not OID.fullmatch(repo_id) or not (
            commits := sorted(wanted.get(member, ()))
        ):
            continue
        names = "".join(f"{commit}\n{commit}^{{tree}}\n" for commit in commits)
        # harness: allow-loop-io one batch of all the commits in this repository
        lines = (
            parity.read(
                repo,
                "cat-file",
                "--batch-check=%(objectname) %(objecttype)",
                data=names.encode(),
            )
            .decode("ascii")
            .splitlines()
        )
        for commit, kind, answer in zip(commits, lines[::2], lines[1::2], strict=True):
            tree, _, what = answer.partition(" ")
            if kind == f"{commit} commit" and what == "tree":
                found[member, commit] = repo_id, tree
    return found


@dataclass
class _Evidence:
    runs: dict[str, Row] = field(default_factory=dict[str, Row])
    refused: dict[tuple[str, bool], str] = field(
        default_factory=dict[tuple[str, bool], str]
    )
    failed: dict[str, int] = field(default_factory=dict[str, int])
    reviews: dict[str, sqlite3.Row] = field(default_factory=dict[str, sqlite3.Row])
    rejected: dict[Pair, tuple[int, int]] = field(
        default_factory=dict[Pair, tuple[int, int]]
    )
    captures: dict[Pair, int] = field(default_factory=dict[Pair, int])
    without_suite: set[str] = field(default_factory=set[str])


def evidence(
    config: paths.HarnessPaths,
    root: Path,
    items: list[_Item],
    *,
    run_ids: list[str] | None = None,
) -> _Evidence:
    """Recheck runs and later failures for both work closes and ordinary hand-ins."""
    evidence = _Evidence()
    closed = [item for item in items if item.kind == "land"]
    if not closed and not run_ids:
        return evidence
    with receipts.open_db(config, root) as db:
        if db is None:
            return evidence
        before = db.execute("PRAGMA data_version").fetchone()[0]
        # get_receipts also cancels earlier passes after an overlapping failed
        # run, by insertion order, even across repositories and clock changes.
        runs = receipts.get_receipts(
            config, root, [i.run for i in closed if i.run] + (run_ids or [])
        )
        evidence.runs = runs
        failures = [r["failed_later"] for r in runs.values() if r["failed_later"]]
        evidence.failed = dict(
            db.execute(
                "SELECT receipt_id,created_at FROM receipts WHERE receipt_id IN (SELECT value FROM json_each(?))",
                (json.dumps(failures),),
            )
        )
        evidence.reviews = (
            {
                r["review_id"]: r
                for r in db.execute(
                    """SELECT r.rowid AS n,r.review_id,r.created_at,r.targets_json,r.reviewer_thread,r.repo,r.tree_sha,
                          d.target_provider,d.target_model,d.reviewer_ids_json,
                          json_group_object(t.repo,t.tree_sha) AS trees
                     FROM json_each(?) j JOIN review_receipts r ON r.review_id=j.value
                     JOIN review_dispatches d ON d.dispatch_id=r.dispatch_id
                     JOIN review_trees t ON t.review_id=r.review_id
                    WHERE r.authenticated=1 AND r.cross_provider=1 AND r.verdict='pass'
                      AND d.state='completed' AND d.verdict='pass' AND d.kind='review'
                      AND d.evaluator_identity_source='self_declared'
                      AND d.repo=r.repo AND d.tree_sha=r.tree_sha
                      AND d.reviewer_thread=r.reviewer_thread AND d.reviewer_run_id=r.reviewer_run_id
                      AND d.reviewer_run_id<>'' AND d.reviewer_provider=r.reviewer_provider
                      AND d.target_model=r.reviewer_model AND d.completed_at=r.created_at
                      AND t.verdict='pass' AND t.cross_provider=1 AND t.created_at=r.created_at
                    GROUP BY r.review_id""",
                    (json.dumps(sorted({i.review for i in closed if i.review})),),
                )
            }
            if closed
            else {}
        )
        # A code rejection holds each member tree, even when it was given
        # other paths. Older reviews name their trees only as a whole.
        for name, tree, n, at in db.execute(
            """SELECT coalesce(t.repo,r.repo),coalesce(t.tree_sha,r.tree_sha),r.rowid,r.created_at
                 FROM review_receipts r LEFT JOIN review_trees t ON t.review_id=r.review_id
                WHERE r.verdict IN ('fail','changes_requested') ORDER BY r.rowid"""
        ):
            evidence.rejected[name, tree] = n, at
        for name, tree, at in db.execute(
            """SELECT c.repo,c.tree_sha,max(coalesce(d.completed_at,v.updated_at,w.updated_at,0))
                 FROM capture_verdicts c
                 LEFT JOIN review_dispatches d ON d.dispatch_id=c.dispatch_id
                 LEFT JOIN visual_receipts v ON v.visual_id=c.receipt_id
                 LEFT JOIN walkthrough_receipts w ON w.walkthrough_id=c.receipt_id
                WHERE c.review_verdict='fail' GROUP BY c.repo,c.tree_sha"""
        ):
            evidence.captures[name, tree] = at
        if before != db.execute("PRAGMA data_version").fetchone()[0]:
            raise HarnessError("numbers_receipts_changed")
    evidence.refused = verify.proof_refusals(
        root, [(r, r["run_tests"]) for r in runs.values() if r["ok"]]
    )
    evidence.without_suite = _without_suite(root, evidence)
    return evidence


def _without_suite(root: Path, evidence: _Evidence) -> set[str]:
    """A scoped, successful check with no applicable test may await ways.

    Replay selection against the checked tree, never against files currently
    on disk. An omitted mapped test must not be replaced by an unrelated way.
    """
    pending = defaultdict[str, list[Row]](list)
    for rid, run in evidence.runs.items():
        if (
            evidence.refused.get((rid, False)) == ""
            and not run["failed_later"]
            and not run["unselected_importers"]
            and run["targets"]
            and run["targets_hash"] == receipts.targets_hash_for(run["targets"])
            and run["steps"]
            and all(
                s.get("ok") is True
                and s.get("status") == "passed"
                and s.get("name")
                in {"ruff-check", "ruff-format", "pyright", "oxlint", "eslint"}
                for s in run["steps"]
            )
        ):
            pending[run["repo"]].append(run)
    if not pending:
        return set()
    policy = verify_policy.load(root)
    repos = {
        receipts.canonical_repo_key(r, root): r for r in radar.discover_repos(root)
    }
    approved = proof_plan.approved_settings(
        root, [repos[key] for key in pending if key in repos]
    )
    eligible: set[str] = set()
    for member, runs in pending.items():
        if member not in repos:
            continue
        repo = repos[member]
        authority = approved[repo]
        if authority.issue:
            continue
        prefix = "" if repo == root else repo.relative_to(root).as_posix() + "/"
        requests = defaultdict[str, set[str]](set)
        for run in runs:
            for path in run["targets"]:
                name = path.removeprefix(prefix)
                requests[run["tree_sha"]].update((name, *verify.test_candidates(name)))
        # harness: allow-loop-io one Git inventory for the repository, across all its runs and revisions
        inventory = proof_plan._inventory(repo, requests)  # pyright: ignore[reportPrivateUsage]
        for run in runs:
            files = inventory.get(run["tree_sha"], {})
            if all(
                path.startswith(prefix)
                and path.removeprefix(prefix) in files
                and not policy.mappings.get(path)
                and not (authority.policy and authority.policy.mappings.get(path))
                and files.keys().isdisjoint(
                    verify.test_candidates(path.removeprefix(prefix))
                )
                for path in run["targets"]
            ):
                eligible.add(run["receipt_id"])
    return eligible


def _independent(
    item: _Item, review: sqlite3.Row, files: list[str], trees: Trees
) -> bool:
    # The close already judged this assignment against the item's producers.
    # Recheck the saved identities only. No model or conversation lookup here.
    who = receipts.item_producers(item.producers, runs={})
    reader = review["reviewer_thread"]
    ids = frozenset(_names(review["reviewer_ids_json"]))
    families = receipts.resolve_model_families(
        review["target_provider"], model=review["target_model"]
    )
    held = _oids(json.loads(review["trees"]))
    return (
        item.opened <= review["created_at"] <= item.at
        and item.row["thread_id"] in who.threads
        and reader in ids
        and not who.conflict(ids, families)
        and receipts.tree_subject(held) == (review["repo"], review["tree_sha"])
        and trees.items() <= held.items()
        and receipts.covers_files(files)(_names(review["targets_json"]))
    )


def _row(
    item: _Item, workspace: str, checked: dict[Pair, Pair], evidence: _Evidence
) -> Row:
    w = item.row
    scope, occurrence, identified = identity(
        workspace,
        w["id"],
        w["created_at"],
        w["colophon_workspace_id"],
        w["project_key"],
        w["colophon_key"],
    )
    trees = item.trees()
    commits = _oids(item.basis.get("commits"))
    revisions: Trees = {}
    for member, tree in (trees | _oids(item.basis.get("above"))).items():
        repo, actual = checked.get((member, commits.get(member, "")), ("", ""))
        if tree != actual:
            revisions.clear()
            break
        revisions[repo] = commits[member]

    def result(state: str, reason: str, at: int = 0) -> Row:
        return {
            "scope": scope,
            "id": occurrence,
            "start": w["created_at"],
            "at": at or item.at,
            "state": state,
            "reason": reason,
            "revisions": revisions,
            "serious": False,
        }

    if not identified:
        return result("unknown", "scope")
    if item.kind in ("close_taken_back", "certification_gone"):
        return result("withdrawn", "withdrawn")
    if item.kind == "closed_unverified" or w["status"] == "closed_unverified":
        return result("unknown", "unverified")
    if item.failed:
        return result("failed", "tests", item.failed)
    if w["status"] not in ("done", "landed"):
        if item.again or item.kind == "land":
            return result(
                "reopened", "reopened", item.history[-1][0] if item.history else item.at
            )
        return result("open", "open")
    if item.kind != "land" or not w["judged_version"] or not 0 < item.opened <= item.at:
        return result("unknown", "close")
    if (
        not trees
        or not revisions
        or len(revisions) != len(commits)
        or not trees.keys() <= work_scope.decode(w["scope_json"]).keys()
    ):
        return result("unknown", "revision")

    files = _names(w["files_json"])
    subject = receipts.tree_subject(trees)
    run = evidence.runs.get(item.run)
    review = evidence.reviews.get(item.review)
    rejected = 0
    for pair in (_oids(item.basis["trees"]) | _oids(item.basis.get("above"))).items():
        n, at = evidence.rejected.get(pair, (0, 0))
        if n and (n > review["n"] if review else at >= item.at):
            rejected = max(rejected, at)
        if pair in evidence.captures:
            when = evidence.captures[pair]
            if not when or when >= item.at:
                rejected = max(rejected, when or item.at)
    if rejected:
        return result("failed", "rejected", rejected)
    if not run or item.run in item.old or item.run != w["last_receipt_id"]:
        return result("unknown", "receipt")
    if (
        not item.opened <= run["created_at"] <= item.at
        or (run["repo"], run["tree_sha"]) != subject
        or w["last_tree_sha"] != subject[1]
        or (item.tree and item.tree != subject[1])
        or (item.submitted is not None and item.submitted.get("trees") != trees)
        or not receipts.covers_files(files)(run["targets"])
    ):
        return result("unknown", "receipt")
    if not run["ok"] or run["failed_later"]:
        return result("failed", "tests", evidence.failed.get(run["failed_later"], 0))
    needs_ways = item.run in evidence.without_suite and set(files) == set(
        run["targets"]
    )
    if not needs_ways and (
        not receipts.receipt_has_executed_tests(run)
        or evidence.refused.get((item.run, True)) != ""
    ):
        return result("unknown", "tests")
    if (
        not review
        or item.review in item.old
        or not _independent(item, review, files, trees)
    ):
        return result("unknown", "review")
    if needs_ways:
        return result("unknown", "ways") | {"since": item.opened}
    return result("accepted", "ok")


def _blockers(state: Path, rows: list[Row]) -> None:
    """A verdict's found array holds only blockers, separate from older and same-day findings."""
    revisions = {pair for row in rows for pair in row["revisions"].items()}
    if not revisions:
        return
    with migration_view.opened(readings.store(state)) as db:
        if db is None:
            return
        ask = """SELECT r.repo,r.tip,r.ended,r.found FROM json_each(?) j
                 CROSS JOIN readings r INDEXED BY readings_once
                   ON r.tip=j.value->>1 AND r.repo=j.value->>0 AND r.state<>'void'
                 WHERE r.state=? AND r.ended>0"""
        stops = {
            (repo, tip): int(ended)
            for repo, tip, ended, found in db.execute(
                ask, (json.dumps(sorted(revisions)), readings.FIX)
            )
            if any(
                line.partition(" ")[0] in readings.WEIGHTS
                and line.partition(" ")[2].strip()
                for line in _names(found)
            )
        }
    for row in rows:
        at = max((stops.get(pair, 0) for pair in row["revisions"].items()), default=0)
        if at:
            row["serious"] = True
            if (
                row["state"] not in ("reopened", "withdrawn")
                and row["reason"] != "scope"
            ):
                row.pop("since", None)
                row.update(state="failed", reason="rejected", at=max(row["at"], at))


def collect(
    config: paths.HarnessPaths,
    root: Path,
    repos: Mapping[str, Path],
    first: int,
    end: int,
) -> list[Row]:
    """One current observation per work record in [first, end). Only opaque keys leave this machine."""
    try:
        with work.open_db(config, root) as db:
            if db is None:
                return []
            before = db.execute("PRAGMA data_version").fetchone()[0]
            items = _items(db, first, end)
            if not items:
                return []
            all_items = items + [
                prior for item in items for at, prior in item.history if first <= at
            ]
            seen = evidence(config, root, all_items)
            checked = _revisions(root, repos, all_items)
            if before != db.execute("PRAGMA data_version").fetchone()[0]:
                raise HarnessError("numbers_work_changed")
        workspace = radar.workspace_id(root)
        rows = [_row(item, workspace, checked, seen) for item in all_items]
        by_item = {id(item): row for item, row in zip(all_items, rows, strict=True)}
        # Resolve repository names once per workspace. Relative file keys
        # identify the same scope after a move without publishing any paths.
        by_member = {
            receipts.canonical_repo_key(repo, root): key for key, repo in repos.items()
        }
        members = {name: repos[key] for name, key in by_member.items()}
        from .result_rows import file_key

        for item, row in zip(all_items, rows, strict=True):
            files = _names(item.row["files_json"])
            if files:
                groups = work_scope._grouped(root, members, files)  # pyright: ignore[reportPrivateUsage]
                if groups.keys() <= by_member.keys():
                    row["files"] = {
                        by_member[m]: sorted(
                            file_key(by_member[m], path) for path in names
                        )
                        for m, names in groups.items()
                    }
                    row["order"] = _id(
                        item.row["title"], str(item.row["active_contract_gen"])
                    )
        _blockers(config.state, rows)
        for item in items:
            row = by_item[id(item)]
            for at, prior in item.history:
                if first <= at < end:
                    previous = by_item[id(prior)]
                    event: Row = {"at": at, "revisions": {}}
                    if previous["state"] == "accepted" or previous["reason"] == "ways":
                        event["revisions"] = previous["revisions"]
                        if "since" in previous:
                            event["since"] = previous["since"]
                    row.setdefault("reopens", []).append(event)
        return [r for r in rows[: len(items)] if first <= r["at"] < end]
    except sqlite3.Error, ValueError, TypeError, RecursionError, OverflowError:
        raise HarnessError("numbers_proof_unreadable") from None
