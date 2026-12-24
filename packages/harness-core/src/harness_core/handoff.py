"""Local handoff evidence. Only safe_point decides whether a lead can transfer."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import subprocess
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from harness_core import (
    files,
    installation,
    locks,
    paths,
    radar,
    receipts,
    tasks,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import offline

type Row = dict[str, Any]
NOTES = {
    "decisions": "Owner decisions in this thread (exact words and dates)",
    "in_flight": "What is in flight and who holds it",
    "unverified": "What is unverified",
    "next_action": "Next safe action",
}
_KEEP = 8
_NAME = re.compile(r"[0-9]+-[0-9a-f]{24}-(draft|prepared)\.md")
_READ_ERRORS = (
    OSError,
    sqlite3.Error,
    HarnessError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
)


def parse_notes(text: str) -> dict[str, str]:
    """Keep decisions off the command line and reject duplicate fields."""

    def unique(pairs: list[tuple[str, Any]]) -> Row:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise HarnessError("handoff_invalid_notes")
        return result

    try:
        notes = json.loads(text, object_pairs_hook=unique)
    except ValueError, RecursionError:
        raise HarnessError("handoff_invalid_notes") from None
    if not isinstance(notes, dict) or not all(
        type(v) is str and v.strip() for v in cast(Row, notes).values()
    ):
        raise HarnessError("handoff_invalid_notes")
    return cast(dict[str, str], notes)


def validate_names(values: Sequence[str], known: set[str]) -> set[str]:
    names = set(values)
    if (
        len(names) != len(values)
        or not names <= known
        or any(not v or v.strip() != v for v in names)
    ):
        raise HarnessError("handoff_invalid_selection")
    return names


def safe_point(
    state: Mapping[str, Any],
    *,
    in_flight: Sequence[str] = (),
    carry: Sequence[str] = (),
) -> Row:
    """Evaluate the same collected snapshot for --check and --lead. No I/O.

    What lies in a linked checkout and is claimed by nobody is accounted for when one of
    its `holders` (`_show_holders`) is named as in flight. Otherwise it is a leftover, and
    the reason names that checkout. In the root, and in the checkout the command runs in,
    naming somebody accounts for nothing.
    """
    from harness_core.parity import full_inventory, require_workspace

    me = state["thread_id"]
    problems: set[tuple[str, str]] = {
        ("state_unavailable", key) for key in state["unavailable"]
    }
    if not me or me.startswith("shell:"):
        problems.add(("identity_unknown", "thread"))
    own_ids = set(state.get("actor_ids", [me]))
    peers = {row["thread_id"] for row in state["threads"]}
    waiting: dict[str, str] = {}
    for row in (*state["work"], *state.get("tasks", ())):
        if not row["thread_id"] or row["thread_id"] in own_ids:
            waiting[row["id"]] = (
                "work_between_verify_and_done" if row.get("between") else "work_open"
            )
        else:
            peers.add(row["thread_id"])
    for key in waiting.keys() - validate_names(carry, set(waiting)):
        problems.add((waiting[key], key))
    for row in state["locks"]:
        problems.add(("lock_held", row["name"]))
    for row in state["migrations"]:
        problems.add(("migration_reserved", f"{row['repo']}:{row['revision']}"))
    parity = state["parity"]
    require_workspace(parity)
    for repo in parity["repos"]:
        for checkout in repo.get("worktrees", []):
            peers.update(checkout["owners"])
            if (
                not own_ids.isdisjoint(checkout["owners"])
                and checkout.get("merge_kind") != "merged"
            ):
                problems.add(("self_worktree", repo["repo"]))
    peers.difference_update(own_ids)
    holders = {
        r["owner_thread"] for r in (*state["locks"], *state["migrations"])
    } - own_ids
    # A packet names a checkout by a label that starts again in each repository, so two
    # repositories can have one of the same name.
    areas: dict[tuple[str, str], Row] = {
        (repo["repo"], checkout["path"]): checkout
        for repo in parity["repos"]
        for checkout in repo.get("worktrees", [])
        if "holders" in checkout
    }
    shown = {thread for checkout in areas.values() for thread in checkout["holders"]}
    named = validate_names(in_flight, peers | holders | shown)
    problems.update(("peer_not_listed", t) for t in peers - named)
    # An empty workspace is legitimate. A failed discovery is not evidence of emptiness.
    issues = [
        i
        for i in parity["issues"]
        if i["code"] not in ("no_repositories", "parity_no_repositories")
    ]
    failures: list[Row] = []
    if parity["repos"] or issues:
        if not full_inventory(parity, require_patches=False):
            problems.add(("parity_unknown", "workspace"))
        if not parity["ready"] and not issues:
            failures.append(
                dict(
                    code="parity_not_ready",
                    subject="workspace",
                    cause="missing_readiness_evidence",
                    next_command="harness doctor --workspace .",
                )
            )
    for issue in issues:
        code = str(issue["code"]).removeprefix("parity_")
        repo = issue.get("repo") or "workspace"
        if code in ("unowned_dirty", "worktree_leftover", "branch_leftover"):
            # Judged below from the rows themselves, which say in which checkout.
            continue
        if code == "stash":
            problems.add(("unowned_leftover", repo))
        elif code in ("ahead", "behind"):
            problems.add((code, repo))
        else:
            failures.append(
                dict(
                    code="parity_not_ready",
                    subject=repo,
                    cause=issue["code"],
                    next_command=issue.get("next_command")
                    or "harness doctor --workspace .",
                )
            )
    for repo in parity["repos"]:
        key = repo["repo"]
        source = repo.get("line_source")
        if source == "line_unpublished":
            problems.add(("ahead", key))
        if source not in ("no_remote", "line_unpublished") and not all(
            repo.get(k) for k in ("head_oid", "line_oid", "line", "branch")
        ):
            problems.add(("parity_unknown", key))
        if (
            repo.get("head_oid") != repo.get("line_oid")
            and repo.get("ahead") == repo.get("behind") == 0
        ):
            problems.add(("state_changed", key))
        for field in ("ahead", "behind", "stash_count"):
            value = repo.get(field)
            if (
                field != "stash_count"
                and source in ("no_remote", "line_unpublished")
                and value is None
            ):
                continue
            if type(value) is not int or value < 0:
                problems.add(("parity_unknown", key))
            elif value:
                problems.add(
                    ("unowned_leftover" if field == "stash_count" else field, key)
                )
        unowned = [
            entry.get("checkout") for entry in repo["dirty"] if not entry["owners"]
        ]
        unowned += [
            row.get("path")
            for group in ("worktrees", "branches")
            for row in repo.get(group, [])
            if row.get("leftover") and not row["owners"]
        ]
        for folder in set(unowned):
            area = areas.get((key, folder or ""), {})
            if named.isdisjoint(area.get("holders", ())):
                at = "@" + (area["branch"] or Path(area["path"]).name) if area else ""
                problems.add(("unowned_leftover", key + at))
        for entry in repo["dirty"]:
            for owner in entry["owners"]:
                if owner in own_ids:
                    problems.add(("self_dirty", entry["path"]))
                elif owner not in peers:
                    problems.add(("state_changed", key))
    return {
        "safe": not problems and not failures,
        "reasons": [{"code": c, "subject": s} for c, s in sorted(problems)] + failures,
        "scope": "local",
        "remote": state.get("remote", []),
    }


def describe_verdict(verdict: Mapping[str, Any]) -> str:
    lines = [
        "Local checks passed."
        if verdict["safe"]
        else "Local checks failed. " + json.dumps(verdict["reasons"])
    ]
    for remote in verdict.get("remote", []):
        age = remote["last_fetch_age_s"]
        when = "last fetch unknown" if age is None else f"last fetched {age}s ago"
        lines.append(f"{json.dumps(remote['repo'])} remote state not verified, {when}.")
    lines.append("Check host jobs, CI and claimless children separately.")
    return "\n".join(lines)


def _remote(repo: Row, ts: int) -> Row:
    # FETCH_HEAD timestamps the last local fetch, never proves which ref is current.
    path = Path(repo["path"]) / ".git" / "FETCH_HEAD"
    age = None
    if path.is_file(follow_symlinks=False):
        age = ts - int(path.stat(follow_symlinks=False).st_mtime)
    return {
        "repo": repo["repo"],
        "verified": False,
        "last_fetch_age_s": age if age is not None and age >= 0 else None,
    }


def _tasks(cfg: paths.HarnessPaths, ws: Path) -> list[Row]:
    with tasks.open_db(cfg, ws) as db:
        if db is None:
            return []
        return [
            dict(row)
            for row in db.execute(
                f"""SELECT 'task:'||id AS id, owner_thread AS thread_id,status,title
               FROM ({tasks.open_tasks("id, owner_thread, status, title")}) ORDER BY id"""
            )
        ]


def _team_tasks(cfg: paths.HarnessPaths, ws: Path, actor: radar.Actor) -> list[Row]:
    from harness_core.coordination import focus
    from harness_core.coordination.store import Store, session
    from harness_core.coordination.view import View

    store = Store(cfg, ws)
    if not store.file.is_file():
        return []
    principal = session()
    with store.open() as db:
        view = View(store, db, principal)
        if not view.wide:
            raise HarnessError("handoff_team_scope_unavailable")
        keys, params = focus.open_tasks(view)
        # Use the team principal for authorization. Do not copy private notes or job payloads.
        return [
            {
                "id": "team:" + r["id"],
                "status": "active",
                "thread_id": actor.thread_id
                if r["owner"] == principal
                else "actor-" + r["owner"]
                if r["owner"]
                else "",
            }
            for r in db.execute(
                f"SELECT a.id,t.owner FROM ({keys}) a CROSS JOIN tasks t ON t.id=a.id ORDER BY a.created",
                params,
            )
        ]


def _work(cfg: paths.HarnessPaths, ws: Path, now: int, full: bool) -> list[Row]:
    """The open work of this workspace, and what is kept about it for the folder around it."""
    folder, kept = work.items_around(cfg, ws)
    rows = _open_work(cfg, ws, now, full)
    return rows + (
        _open_work(cfg, folder, now, full, {row["id"] for row in kept}) if kept else []
    )


def _open_work(
    cfg: paths.HarnessPaths,
    ws: Path,
    now: int,
    full: bool,
    only: Collection[str] | None = None,
) -> list[Row]:
    """Local status, including failed verifies. Reopening retains old receipt IDs."""
    with work.open_db(cfg, ws) as db:
        if db is None:
            return []
        db.execute("BEGIN")
        tables = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        columns = {r[1] for r in db.execute("PRAGMA table_info(work_items)")}
        generation = "active_contract_gen" if "active_contract_gen" in columns else "0"
        # start can also be a rebind. Only a terminal event ends a verification interval.
        lifecycle = (
            """(SELECT kind FROM work_events WHERE id=(
                    SELECT MAX(id) FROM work_events WHERE work_id=w.id
                    AND kind IN ('verify','submit','land','done','closed_unverified')))"""
            if "work_events" in tables
            else "NULL"
        )
        rows: list[Row] = [
            dict(r)
            for r in db.execute(
                f"""
            SELECT id, thread_id, title, status, synced, last_receipt_id, last_tree_sha,
                   {generation} AS generation, {lifecycle} AS lifecycle
            FROM work_items w WHERE status NOT IN ('done','landed','closed_unverified')
            AND (?1 IS NULL OR id IN (SELECT value FROM json_each(?1)))
            ORDER BY updated_at DESC,id DESC""",
                (None if only is None else json.dumps([*only]),),
            )
        ]
        for item in rows:
            if not item["thread_id"]:
                raise HarnessError("handoff_missing_owner")
            event = item.pop("lifecycle")
            item["between"] = (
                item["status"] in ("submitted", "verified")
                or event in ("verify", "submit")
                or (event is None and bool(item["last_receipt_id"]))
            )
            if event in ("land", "done", "closed_unverified"):
                item["last_receipt_id"] = item["last_tree_sha"] = ""
            if full:
                item.update(criteria=[], evaluation=None)
        if full and any(r["generation"] for r in rows):
            _contracts(db, rows, now)
        return rows


def _contracts(db: sqlite3.Connection, rows: list[Row], now: int) -> None:
    by_id = {r["id"]: r for r in rows if r["generation"]}
    # Indexed top-one lookups inside one statement keep old attempts out of memory.
    for result in db.execute(
        """
        SELECT w.id, k.scope_digest, k.status AS contract_status, c.code, c.text, c.required,
               c.proof_class, c.invariant_id, p.evidence_kind, p.evidence_ref, p.ok,
               a.expires_at AS waived_until
        FROM work_items w
        LEFT JOIN work_contracts k ON k.work_id=w.id AND k.generation=w.active_contract_gen
        LEFT JOIN work_criteria c ON c.work_id=k.work_id AND c.generation=k.generation
        LEFT JOIN proof_attempts p ON p.rowid=(
          SELECT rowid FROM proof_attempts WHERE work_id=c.work_id AND generation=c.generation
          AND criterion_code=c.code ORDER BY created_at DESC,rowid DESC LIMIT 1)
        LEFT JOIN proof_waivers a ON a.rowid=(
          -- Even after ANALYZE, seek this criterion's newest live group and break ties by rowid.
          SELECT MAX(rowid) FROM proof_waivers INDEXED BY proof_waivers_lookup
          WHERE work_id=c.work_id AND generation=c.generation
          AND criterion_code=c.code AND revoked_at=0 AND expires_at>?
          GROUP BY created_at ORDER BY created_at DESC LIMIT 1)
        WHERE w.status NOT IN ('done','landed','closed_unverified') AND w.active_contract_gen>0
        ORDER BY w.id,c.code""",
        (now,),
    ):
        row = dict(result)
        item = by_id[row.pop("id")]
        item["contract_status"] = row.pop("contract_status") or "missing"
        item["scope_digest"] = row.pop("scope_digest")
        if row["code"]:
            ok = row.pop("ok")
            row["proof"] = (
                "waived"
                if row["waived_until"]
                else ("pending" if ok is None else "proved" if ok else "failed")
            )
            item["criteria"].append(row)


def _evidence(
    cfg: paths.HarnessPaths, ws: Path, repos: list[Row], items: list[Row], ts: int
) -> list[Row]:
    # Use immutable HEAD OIDs captured by parity, never the dirty working tree.
    heads: list[Row] = []
    for repo in repos:
        root = Path(repo["path"])
        tree = (
            receipts.git_tree_sha_for_commit(root, repo["head_oid"])
            if repo["head_oid"]
            else None
        )
        heads.append(
            {
                "repo": receipts.canonical_repo_key(root, ws),
                "tree_sha": tree,
                "receipt": None,
            }
        )
    with receipts.open_db(cfg, ws) as db:
        if db is None:
            return heads
        db.execute("BEGIN")
        result = db.execute(
            """
            SELECT j.key, r.receipt_id, r.created_at, r.ok, r.targets_json, r.run_tests, r.steps_json
            FROM json_each(?) j JOIN receipts r ON r.rowid=(
              SELECT rowid FROM receipts WHERE repo=json_extract(j.value,'$.repo')
              AND tree_sha=json_extract(j.value,'$.tree_sha')
              ORDER BY created_at DESC,rowid DESC LIMIT 1)""",
            (json.dumps(heads),),
        )
        for record in result:
            row = dict(record)
            head = heads[int(row.pop("key"))]
            row["targets"] = json.loads(row.pop("targets_json"))
            row["tested"] = receipts.receipt_has_executed_tests(
                {
                    "run_tests": row["run_tests"],
                    "steps": json.loads(row.pop("steps_json")),
                }
            )
            row["age_seconds"] = ts - row["created_at"]
            row["expired"] = (
                not 0 <= row["age_seconds"] <= receipts.DEFAULT_RECEIPT_MAX_AGE_S
            )
            head["receipt"] = row
        active = {item["id"]: item for item in items if item["generation"]}
        if active:
            scope = {k: v["generation"] for k, v in active.items()}
            columns = {
                r["name"] for r in db.execute("PRAGMA table_info(walkthrough_receipts)")
            }
            source = (
                "w.evaluator_identity_source"
                if "evaluator_identity_source" in columns
                else "''"
            )
            for record in db.execute(
                f"""
                SELECT w.work_id,w.walkthrough_id,w.tree_sha,w.environment,w.state,w.ok,
                       w.review_verdict,{source} AS evaluator_identity_source,
                       w.cross_provider,w.certified_eligible,w.updated_at
                FROM json_each(?) j JOIN walkthrough_receipts w ON w.rowid=(
                  SELECT rowid FROM walkthrough_receipts WHERE work_id=j.key AND contract_gen=j.value
                  ORDER BY created_at DESC,attempt_seq DESC,rowid DESC LIMIT 1)""",
                (json.dumps(scope),),
            ):
                row = dict(record)
                row["evaluator_identity_source"] = receipts.identity_source(record)
                active[row.pop("work_id")]["evaluation"] = row
    return heads


def runtime_revision(config: paths.HarnessPaths, source: Path | None) -> Row:
    """Compare the managed launcher with harness source, independently of the caller's venv."""
    _, revision, reason = installation.installed(config)
    head = None
    if source and (source / ".git").exists():
        git = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            timeout=5,
            env=offline(),
            check=False,
            text=True,
        )
        if git.returncode == 0:
            head = git.stdout.strip()
    return {
        "installed": revision or "unknown",
        "unknown_reason": None if revision else reason,
        "source_head": head,
        "match": revision == head if revision and head else None,
    }


def _claims(claims: Sequence[radar.ClaimRecord], cutoff: int) -> list[Row]:
    owners: dict[str, Row] = {}
    for claim in claims:
        if claim.updated_at < cutoff:
            continue
        entry = owners.setdefault(
            claim.thread_id,
            {
                "thread_id": radar.actor_ref(claim.thread_id),
                "provider": claim.provider,
                "goal": claim.goal,
                "paths": [],
            },
        )
        entry["paths"].append(claim.path)
    return list(owners.values())


def _show_holders(
    facts: Row,
    here: Path,
    actor: radar.Actor,
    ids: Mapping[str, str],
) -> None:
    """Say for each linked checkout which other threads are shown to hold it (`holders`).

    Shown is a live claim of the thread on a path there, which the inventory has, or T3's
    own record that the thread works in that folder. `ids` has whom to ask T3 about, each
    with the ID the thread goes by here. That somebody once claimed a file there shows
    nothing. The checkout the command runs in is the caller's own: nobody else holds it.
    """
    from harness_core import t3_runs

    working: dict[str, set[str]] = {}
    for thread, folder in t3_runs.folders(ids).items():
        working.setdefault(folder, set()).add(ids[thread])
    own = radar.actor_ids(actor)
    for repo in facts["repos"]:
        nested = repo["path"] != facts["canonical_workspace"]
        for checkout in repo["worktrees"]:
            path = Path(checkout["path"])
            # Repositories of one workspace are checked out side by side in a task folder.
            places = {path, path.parent} if nested else {path}
            held = set(checkout["owners"]).union(
                *(working.get(str(place), ()) for place in places)
            )
            checkout["holders"] = [] if here in places else sorted(held - own)


def collect_state(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    full: bool,
    named: Sequence[str] = (),
    source: Path | None = None,
    now: int | None = None,
) -> Row:
    from harness_core import handoff_interval, history_night, migration_giver, parity

    ws = radar.canonical_workspace(workspace)
    ts = int(time.time()) if now is None else now
    problems: list[str] = []

    def read(label: str, action: Callable[[], Any], default: Any) -> Any:
        try:
            return action()
        except (*_READ_ERRORS, subprocess.SubprocessError):
            problems.append(label)
            return default

    read("policy", lambda: workspace_policy.validate(ws), None)
    claims, settings = read(
        "claims",
        lambda: radar.active_claims(config, ws, now=ts, include_expired=True),
        ([], {"lease_minutes": radar.DEFAULT_LEASE_MINUTES}),
    )
    lease = int(settings["lease_minutes"])
    facts = read(
        "repositories",
        lambda: parity.leftovers_snapshot(
            config, ws, now=ts, claims=claims, lease_minutes=lease, topics="ancestry"
        ),
        {"repos": [], "issues": [], "complete": False, "ready": False},
    )
    items = read("work", lambda: _work(config, ws, ts, full), [])
    open_tasks = read("tasks", lambda: _tasks(config, ws), [])
    open_tasks.extend(read("team", lambda: _team_tasks(config, ws, actor), []))
    remote = read(
        "fetch_metadata",
        lambda: [
            _remote(r, ts)
            for r in facts["repos"]
            if r.get("line_source") != "no_remote"
        ],
        [],
    )
    pairs = [(thread, thread) for thread in (*named, *(i["thread_id"] for i in items))]
    pairs += [(c.message_thread_id, c.thread_id) for c in claims]
    pairs += [(c.thread_id, c.thread_id) for c in claims]
    asked = {thread: here for thread, here in pairs if thread}
    _show_holders(facts, workspace.resolve(), actor, asked)
    state: Row = {
        "thread_id": radar.actor_ref(actor.thread_id),
        "actor_ids": sorted(radar.actor_ref(t) for t in radar.actor_ids(actor)),
        "provider": actor.provider,
        "observed_at": datetime.fromtimestamp(ts, UTC).isoformat(),
        "workspace": ws.name,
        "parity": facts,
        "no_repositories": not facts["repos"] and "repositories" not in problems,
        "work": items,
        "tasks": open_tasks,
        "remote": remote,
        "threads": _claims(claims, ts - lease * 60),
        "locks": read(
            "locks", lambda: locks.list_locks(config, ws, now=ts, strict=True), []
        ),
        "unavailable": problems,
        "history": read("history", history_night.line, ""),
    }
    numbers, state["numbers_read"] = read(
        "migrations",
        lambda: migration_giver.reserved(config, ws, strict=True),
        ([], ""),
    )
    # What a person has given out is written down for whoever comes next, and so is what other machines have asked for.
    # It is nothing to finish first.
    state["given"] = sum(bool(s["given_by"]) for s in numbers)
    taken = [s for s in numbers if not s["given_by"]]
    state["migrations"] = [s for s in taken if s["asked_here"]]
    state["migrations_far"] = [s for s in taken if not s["asked_here"]]
    # Only typed identifiers use aliases. Free text and every rendered field
    # still pass through the normal handoff screen.
    for item in (*items, *open_tasks):
        item["thread_id"] = radar.actor_ref(item["thread_id"])
    for resource in (*state["locks"], *taken):
        resource["owner_thread"] = radar.actor_ref(resource["owner_thread"])
    for repo in facts["repos"]:
        for key in ("dirty", "worktrees", "branches"):
            for entry in repo.get(key, []):
                for field in ("owners", "holders"):
                    if field in entry:
                        entry[field] = [radar.actor_ref(t) for t in entry[field]]
                if entry.get("last_owner"):
                    entry["last_owner"] = radar.actor_ref(entry["last_owner"])
    if full:
        state["runtime"] = read(
            "runtime", lambda: runtime_revision(config, source), None
        )
        state["observations"] = read(
            "observations",
            lambda: handoff_interval.status(config, actor.thread_id, now=ts),
            None,
        )
        state["verification"] = read(
            "receipts", lambda: _evidence(config, ws, facts["repos"], items, ts), []
        )
        # Outside checkout paths may contain personal home directories. Refer to a
        # linked checkout by a stable local label, never exempt arbitrary paths.
        facts.pop("workspace", None)
        facts.pop("canonical_workspace", None)
        facts["issues"] = [
            {k: i[k] for k in ("code", "repo", "count") if k in i}
            for i in facts["issues"]
        ]
        for repo in facts["repos"]:
            root = repo.pop("path")
            repo.pop("push_command", None)
            repo.pop("issues", None)
            labels: dict[str, str] = {root: "root"}
            for key in ("dirty", "worktrees", "branches"):
                for entry in repo.get(key, []):
                    entry.pop("repo_path", None)
                    field = "checkout" if key == "dirty" else "path"
                    if path := entry.get(field):
                        entry[field] = labels.setdefault(
                            path, f"worktree:{len(labels)}:{Path(path).name}"
                        )
    return state


def render(state: Row, verdict: Row, notes: Mapping[str, str] | None) -> str:
    """Quote machine fields as JSON data, keeping arbitrary line breaks out of headings."""
    rows = [
        "# Lead handoff",
        "Draft" if state["draft"] else "Prepared",
    ]

    def section(title: str, data: Any) -> None:
        rows.extend(("", "## " + title, ""))
        records = cast(list[Any], data) if isinstance(data, list) else [data]
        if not records:
            rows.append("None recorded.")
        for record in records:
            if record is None:
                rows.append("Unavailable.")
                continue
            fields = cast(Row, record)
            for key, value in fields.items():
                if (
                    isinstance(value, list)
                    and value
                    and isinstance(cast(list[Any], value)[0], dict)
                ):
                    rows.append("    " + key.replace("_", " "))
                    for child in cast(list[Row], value):
                        rows.append("      " + json.dumps(child, ensure_ascii=False))
                else:
                    rows.append(
                        "    "
                        + key.replace("_", " ")
                        + " = "
                        + json.dumps(value, ensure_ascii=False)
                    )
            rows.append("")

    section(
        "Workspace and observed events",
        {
            k: state[k]
            for k in (
                "workspace",
                "observed_at",
                "thread_id",
                "actor_ids",
                "provider",
                "observations",
                "unavailable",
                "no_repositories",
            )
        },
    )
    rows.append(
        "Counts cover observed Radar edits, confirmed Claude commits and outer command attempts "
        "(verify/verify-changed, work verify, work submit, land --apply, work land/done), including failures. "
        "Reported compactions are counted separately."
    )
    section("Repositories and leftovers", state["parity"]["repos"])
    for issue in state["parity"]["issues"]:
        rows.append("    " + json.dumps(issue, ensure_ascii=False))
    rows.append(
        "Parity compares local tracking refs. Confirm remote freshness before transfer."
    )
    section("Installed harness and source HEAD", state["runtime"])
    section(
        "Open work, contracts, proof and evaluation", [*state["work"], *state["tasks"]]
    )
    rows.append(
        "Recorded proof and evaluation are historical. Recheck current coverage before completion."
    )
    section("Live threads and claims", state["threads"])
    rows.append(
        "Match an alias to actor_ref in `harness radar --json` and check message_thread_id with the host. "
        "Presence is based on live claims. Reconcile claimless children and jobs with the host."
    )
    section(
        "Locks and migration slots",
        {
            "locks": state["locks"],
            "migrations": state["migrations"],
            "asked for on other machines": state["migrations_far"],
        },
    )
    rows.append(f"Numbers given out: {state['given']}, see `migration status --all`")
    if state["numbers_read"]:
        rows.append(
            f"Note: {state['numbers_read']}. `migration status` reads them again"
        )
    section("Latest verification for each HEAD", state["verification"])
    section("Safe point", verdict)
    rows.append(describe_verdict(verdict))
    if state["history"]:
        rows.extend(("", "## What was said before", "", state["history"]))
    for key, title in NOTES.items():
        rows.extend(("", "## " + title))
        if notes:
            rows.extend("> " + line for line in notes[key].splitlines())
    return "\n".join(rows) + "\n"


def _directory(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "handoffs" / radar.workspace_id(workspace)


def latest_packet(config: paths.HarnessPaths, workspace: Path) -> Path | None:
    root = _directory(config, workspace)
    pointer = root / "latest.json"
    if not pointer.exists() and not pointer.is_symlink():
        return None
    if root.is_symlink() or root.parent.is_symlink():
        raise HarnessError("handoff_pointer_invalid")
    meta = files.read_state(pointer)
    name = meta.get("name") if isinstance(meta, dict) else None
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise HarnessError("handoff_pointer_invalid")
    target = root / name
    if target.is_symlink() or not target.is_file():
        raise HarnessError("handoff_packet_missing")
    return target


def save_packet(
    config: paths.HarnessPaths, workspace: Path, packet: Mapping[str, Any]
) -> Path:
    """Serialize publication per workspace. A partial write cannot replace the last pointer."""
    if not packet["ok"] or packet["leak_hits"] or not packet["markdown"]:
        raise HarnessError("handoff_unscreened")
    root = _directory(config, workspace)
    for folder in (root, *root.parents):
        if (folder / ".git").exists() or (
            (folder / "HEAD").is_file() and (folder / "objects").is_dir()
        ):
            raise HarnessError("handoff_state_in_repository")
    config.ensure_state_dir(root)
    with files.exclusive_lock(root / ".publish.lock"):
        latest = latest_packet(config, workspace)
        previous = sorted(
            (p for p in root.iterdir() if _NAME.fullmatch(p.name)), reverse=True
        )
        version = int(previous[0].name.split("-")[0]) + 1 if previous else 1
        status = "draft" if packet["draft"] else "prepared"
        target = root / f"{version:020d}-{secrets.token_hex(12)}-{status}.md"
        if not files.atomic_write(target, packet["markdown"].encode(), replace=False):
            raise HarnessError("handoff_packet_exists")
        if packet["draft"] and latest and latest.name.endswith("-prepared.md"):
            previous.remove(latest)
            previous.insert(0, latest)
        else:
            files.atomic_write(
                root / "latest.json", json.dumps({"name": target.name}).encode()
            )
        for old in previous[_KEEP - 1 :]:
            # harness: allow-private-unlink Expired private handoffs packet selected under the workspace publication lock.
            old.unlink()
        return target
