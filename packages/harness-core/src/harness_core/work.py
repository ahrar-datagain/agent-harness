"""Unified work-item lifecycle backed by Colophon as single source of truth.

Lifecycle:
  harness work start   — create or bind a Colophon ticket, associate thread/worktree/branch
  harness work status  — show Colophon connectivity, local active work, and remote open issues
  harness work verify  — run Tree-SHA verified checks and attach receipt to active work item
  harness work submit  — run strict land-check, post leak-screened receipt + review ref to ticket
  harness work land    — record landed commit SHA + receipt on ticket, transition state, release claims/locks/migrations
  harness work done    — mark work item done and release Radar claims
  harness work sync    — flush offline-queued items/comments to Colophon and refresh remote statuses
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    colophon_tickets,
    files,
    git_version,
    landings,
    leak,
    locks,
    parity,
    paths,
    proof_plan,
    radar,
    receipts,
    telemetry,
    threads,
    ticket_marks,
    verify,
    verify_policy,
    work_scope,
    workspace_policy,
)
from harness_core.errors import HarnessError

_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")
_VALID_PROOF_CLASSES: Final[frozenset[str]] = frozenset(
    {"walkthrough", "visual", "api_calc", "test", "manual"}
)
_VALID_EVIDENCE_KINDS: Final[frozenset[str]] = frozenset(
    {"walkthrough", "visual", "receipt", "manual"}
)
_PROOF_CLASS_ALLOWED_EVIDENCE: Final[dict[str, frozenset[str]]] = {
    "walkthrough": frozenset({"walkthrough"}),
    "visual": frozenset({"visual", "walkthrough"}),
    "api_calc": frozenset({"walkthrough", "receipt"}),
    "test": frozenset({"receipt"}),
    "manual": frozenset({"manual", "receipt", "visual", "walkthrough"}),
}
_API_CALC_ASSERTION_KINDS: Final[frozenset[str]] = frozenset(
    {"partition", "sum", "equals", "ratio", "range", "independent_calc"}
)
_TERMINAL_STATUSES: Final[tuple[str, ...]] = ("done", "landed", "closed_unverified")


def _is_allowed_proof_class_transition(old_cls: str, new_cls: str) -> bool:
    """Only identical class, upgrade from `manual`, or `visual -> walkthrough` is allowed without a distinct approver."""
    return (
        new_cls == old_cls
        or old_cls == "manual"
        or (old_cls == "visual" and new_cls == "walkthrough")
    )


def _route_matches_spec(expected_route: str, actual_route: str) -> bool:
    from harness_core import ui_proof

    exp_n = ui_proof.normalize_route(expected_route)
    if "[" in exp_n:
        # Dynamic template check MUST run before literal equality so `/accounts/[id]` or
        # `/accounts/%5Bid%5D` never satisfies its own template!
        return receipts.dynamic_template_matches(exp_n, actual_route)
    act_n = ui_proof.normalize_route(actual_route)
    return act_n == exp_n


def _invariant_expected_digest(inv: Mapping[str, Any]) -> str:
    raw_spec = inv.get("spec")
    spec_map: Mapping[str, Any]
    if isinstance(raw_spec, Mapping):
        spec_map = cast(Mapping[str, Any], raw_spec)
    else:
        spec_json = str(inv.get("spec_json", "{}") or "{}")
        try:
            parsed = json.loads(spec_json)
            spec_map = (
                cast(Mapping[str, Any], parsed) if isinstance(parsed, Mapping) else {}
            )
        except ValueError:
            spec_map = {}
    return receipts.invariant_spec_digest(
        kind=str(inv.get("kind", "")),
        unit=str(inv.get("unit", "")),
        route=str(inv.get("route", "")),
        observation_key=str(inv.get("observation_key", "")),
        spec=spec_map,
    )


def _assertion_matches_contract_invariant(
    assertions: Sequence[Mapping[str, Any]],
    inv_id: str,
    inv_def: Mapping[str, Any] | None,
) -> bool:
    """True iff `inv_def` is defined on the contract AND `assertions` contains a passing entry matching ID, kind, unit, and spec digest."""
    if inv_def is None:
        return False
    target_id = inv_id.strip().upper()
    exp_kind = str(inv_def.get("kind", "")).strip().lower()
    exp_unit = str(inv_def.get("unit", "")).strip().lower()
    exp_dig = _invariant_expected_digest(inv_def)
    for a in assertions:
        if not a.get("ok"):
            continue
        if str(a.get("id", "")).strip().upper() != target_id:
            continue
        if str(a.get("kind", "")).strip().lower() != exp_kind:
            continue
        if exp_unit and str(a.get("unit", "")).strip().lower() != exp_unit:
            continue
        if str(a.get("contract_invariant_digest", "")).strip() != exp_dig:
            continue
        return True
    return False


def walkthrough_satisfies_criterion(
    wt: Mapping[str, Any],
    criterion: Mapping[str, Any],
    contract_invariants: Mapping[str, Mapping[str, Any]],
) -> tuple[bool, str]:
    """Verify a passing walkthrough actually proved the criterion's required invariant(s), math/API kind, and route."""
    pclass = str(criterion.get("proof_class", "")).strip().lower()
    req_inv = str(criterion.get("invariant_id", "")).strip().upper()
    req_route = str(criterion.get("route", "")).strip()
    assertions = cast(list[dict[str, Any]], wt.get("assertions", []))
    if req_inv:
        inv_def = contract_invariants.get(req_inv)
        if not _assertion_matches_contract_invariant(assertions, req_inv, inv_def):
            return (
                False,
                f"walkthrough {wt['walkthrough_id']} did not prove contract invariant `{req_inv}` with matching spec digest.",
            )
    if pclass == "api_calc":
        if not req_inv and contract_invariants:
            missing = [
                iid
                for iid, idef in sorted(contract_invariants.items())
                if not _assertion_matches_contract_invariant(assertions, iid, idef)
            ]
            if missing:
                return (
                    False,
                    f"walkthrough {wt['walkthrough_id']} is missing passing contract invariant(s) with matching spec digest: {', '.join(missing[:4])}.",
                )
        elif not req_inv:
            # Without explicit contract invariants, a DOM-only walkthrough CANNOT certify `api_calc`!
            has_calc = any(
                a.get("ok")
                and str(a.get("kind", "")).strip().lower() in _API_CALC_ASSERTION_KINDS
                for a in assertions
            )
            if not has_calc:
                return (
                    False,
                    f"walkthrough {wt['walkthrough_id']} contains no passing quantitative/API calculation assertion for `api_calc` criterion.",
                )
    if req_route:
        bare_required = not any(ch in req_route for ch in ("?", "#", ";"))
        wt_base = str(wt.get("base_url", ""))
        passing_steps = [
            eff_r
            for st in cast(list[dict[str, Any]], wt.get("steps", []))
            if st.get("ok")
            and (
                eff_r := receipts.verified_step_route(
                    st, base_url=wt_base, require_bare=bare_required
                )
            )
        ]
        if not any(_route_matches_spec(req_route, pr) for pr in passing_steps):
            return (
                False,
                f"walkthrough {wt['walkthrough_id']} did not visit required bare route `{req_route}`.",
            )
    return (True, "")


_walkthrough_satisfies_criterion = walkthrough_satisfies_criterion


def _visual_satisfies_criterion(
    vis: Mapping[str, Any],
    criterion: Mapping[str, Any],
) -> tuple[bool, str]:
    """Verify a passing visual receipt covers the criterion's required bare route when declared."""
    req_route = str(criterion.get("route", "")).strip()
    if not req_route:
        return (True, "")
    bare_required = not any(ch in req_route for ch in ("?", "#", ";"))
    vis_base = str(vis.get("base_url", ""))
    cap_routes = [
        eff_r
        for c in cast(list[dict[str, Any]], vis.get("captures", []))
        if c.get("ok")
        and (
            eff_r := receipts.verified_step_route(
                c,
                base_url=vis_base,
                require_bare=bare_required,
                allow_attached_relative=True,
            )
        )
    ]
    if not any(_route_matches_spec(req_route, cr) for cr in cap_routes):
        return (
            False,
            f"visual receipt {vis['visual_id']} did not capture required bare route `{req_route}`.",
        )
    return (True, "")


_DDL: Final = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS work_items(
  id TEXT PRIMARY KEY,
  colophon_key TEXT NOT NULL DEFAULT '',
  colophon_workspace_id TEXT NOT NULL DEFAULT '',
  project_key TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'in_progress',
  remote_status TEXT NOT NULL DEFAULT '',
  active_contract_gen INTEGER NOT NULL DEFAULT 0,
  certified INTEGER NOT NULL DEFAULT 0,
  thread_id TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  checkout TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',
  repo TEXT NOT NULL DEFAULT '',
  files_json TEXT NOT NULL DEFAULT '[]',
  scope_json TEXT NOT NULL DEFAULT '{}',
  landed_on_json TEXT NOT NULL DEFAULT '{}',
  judged_version INTEGER NOT NULL DEFAULT 0,
  ticket_mark TEXT NOT NULL DEFAULT '',
  last_receipt_id TEXT NOT NULL DEFAULT '',
  last_tree_sha TEXT NOT NULL DEFAULT '',
  last_review_ref TEXT NOT NULL DEFAULT '',
  landed_sha TEXT NOT NULL DEFAULT '',
  synced INTEGER NOT NULL DEFAULT 0,
  pending_sync_json TEXT NOT NULL DEFAULT '[]',
  version INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  verify_start_digest TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS work_items_thread ON work_items(thread_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS work_items_colophon ON work_items(colophon_key);
CREATE INDEX IF NOT EXISTS work_items_status ON work_items(status, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS work_active_thread
  ON work_items(thread_id, updated_at DESC, id DESC)
  WHERE status NOT IN ('done', 'landed', 'closed_unverified');
CREATE INDEX IF NOT EXISTS work_active_summary
  ON work_items(updated_at DESC, id DESC)
  WHERE status NOT IN ('done', 'landed', 'closed_unverified');
CREATE INDEX IF NOT EXISTS work_items_pending_queue
  ON work_items(updated_at ASC, id ASC)
  WHERE synced = 0 AND pending_sync_json != '[]';
CREATE INDEX IF NOT EXISTS work_items_active_refresh
  ON work_items(updated_at ASC, id ASC)
  WHERE status NOT IN ('done', 'landed', 'closed_unverified') AND colophon_key != '';

CREATE TABLE IF NOT EXISTS work_contracts(
  work_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  scope_digest TEXT NOT NULL DEFAULT '',
  policy_digest TEXT NOT NULL DEFAULT '',
  source_ref TEXT NOT NULL DEFAULT '',
  approved_by TEXT NOT NULL DEFAULT '',
  author_thread TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  created_at INTEGER NOT NULL,
  PRIMARY KEY(work_id, generation)
) STRICT;

CREATE TABLE IF NOT EXISTS work_criteria(
  work_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  code TEXT NOT NULL,
  text TEXT NOT NULL,
  proof_class TEXT NOT NULL DEFAULT 'test'
    CHECK (proof_class IN ('walkthrough', 'visual', 'api_calc', 'test', 'manual')),
  required INTEGER NOT NULL DEFAULT 1,
  route TEXT NOT NULL DEFAULT '',
  invariant_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  PRIMARY KEY(work_id, generation, code)
) STRICT;
CREATE INDEX IF NOT EXISTS work_criteria_lookup
  ON work_criteria(work_id, generation, required DESC, code ASC);

CREATE TABLE IF NOT EXISTS work_invariants(
  work_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  id TEXT NOT NULL,
  kind TEXT NOT NULL,
  label TEXT NOT NULL,
  unit TEXT NOT NULL DEFAULT '',
  spec_json TEXT NOT NULL DEFAULT '{}',
  route TEXT NOT NULL DEFAULT '',
  observation_key TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  PRIMARY KEY(work_id, generation, id)
) STRICT;

CREATE TABLE IF NOT EXISTS work_references(
  work_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  id TEXT NOT NULL,
  kind TEXT NOT NULL,
  label TEXT NOT NULL,
  uri TEXT NOT NULL,
  sha256 TEXT NOT NULL DEFAULT '',
  source_ref TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  PRIMARY KEY(work_id, generation, id)
) STRICT;

CREATE TABLE IF NOT EXISTS proof_attempts(
  attempt_id TEXT PRIMARY KEY,
  work_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  criterion_code TEXT NOT NULL,
  evidence_kind TEXT NOT NULL
    CHECK (evidence_kind IN ('walkthrough', 'visual', 'receipt', 'ux_release', 'manual')),
  evidence_ref TEXT NOT NULL DEFAULT '',
  candidate_sha TEXT NOT NULL DEFAULT '',
  deployed_frontend_sha TEXT NOT NULL DEFAULT '',
  deployed_backend_sha TEXT NOT NULL DEFAULT '',
  deployment_id TEXT NOT NULL DEFAULT '',
  environment TEXT NOT NULL DEFAULT '',
  manifest_sha TEXT NOT NULL DEFAULT '',
  ok INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  actor_thread TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS proof_attempts_lookup
  ON proof_attempts(work_id, generation, criterion_code, created_at DESC);
CREATE INDEX IF NOT EXISTS proof_attempts_latest
  ON proof_attempts(work_id, generation, criterion_code, created_at);
CREATE INDEX IF NOT EXISTS proof_attempts_ref
  ON proof_attempts(evidence_ref);

CREATE TABLE IF NOT EXISTS proof_waivers(
  waiver_id TEXT PRIMARY KEY,
  work_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  criterion_code TEXT NOT NULL,
  approved_by TEXT NOT NULL,
  reason TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  revoked_at INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  approver_ids_json TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS proof_waivers_live
  ON proof_waivers(work_id, generation, expires_at) WHERE revoked_at = 0;
CREATE INDEX IF NOT EXISTS proof_waivers_lookup
  ON proof_waivers(work_id, generation, criterion_code, created_at DESC);

CREATE TABLE IF NOT EXISTS work_producers(
  work_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  role TEXT NOT NULL,
  actor_thread TEXT NOT NULL DEFAULT '',
  seen_json TEXT NOT NULL DEFAULT '[]',
  displaced_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(work_id,thread_id,provider,model,role)
) STRICT;

CREATE TABLE IF NOT EXISTS work_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  work_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  meta_json TEXT NOT NULL DEFAULT '{}',
  created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS work_events_work ON work_events(work_id, created_at DESC);
CREATE INDEX IF NOT EXISTS work_events_lifecycle ON work_events(work_id, id DESC)
  WHERE kind IN ('verify','submit','land','done','closed_unverified');
"""


# The mark of a workspace whose settings require a deployment before an item closes.
_DEPLOYMENT_REQUIRED: Final = "deployment_required"
# What every program that writes to this store keeps to, whatever version it is
# (`receipts.RULES`). Where a deployment is required, an item is closed as done or landed
# only by a write that says it was judged: it sets `judged_version` to the version it
# makes. A version that does not know the requirement does not set it. Its close fails,
# and the item stays open.
RULES: Final = {
    "work_items_close_judged": f"""BEFORE UPDATE OF status ON work_items
      WHEN NEW.status IN ('done','landed') AND NEW.judged_version != NEW.version
        AND EXISTS (SELECT 1 FROM meta WHERE key='{_DEPLOYMENT_REQUIRED}')
      BEGIN SELECT RAISE(ABORT, 'a deployment is required here, and this version of the harness does not ask for it'); END"""
}


def db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "work" / (radar.workspace_id(workspace) + ".sqlite3")


def open_db(
    config: paths.HarnessPaths, workspace: Path, *, write: bool = False
) -> AbstractContextManager[Any]:
    return _open_store(config, db_path(config, workspace), write=write)


@contextmanager
def _open_store(
    config: paths.HarnessPaths, path: Path, *, write: bool = False
) -> Generator[Any]:
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    conn = files.open_sqlite(path, write=write, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if write:
            files.share_sqlite(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_DDL)
            conn.execute("BEGIN IMMEDIATE")
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(work_items)").fetchall()
            }
            if "scope_json" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN scope_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "landed_on_json" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN landed_on_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "judged_version" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN judged_version INTEGER NOT NULL DEFAULT 0"
                )
            # The number under which its ticket knows the item, once it was told of it (`ticket_marks`).
            if "ticket_mark" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN ticket_mark TEXT NOT NULL DEFAULT ''"
                )
            if "version" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
                )
            if "colophon_workspace_id" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN colophon_workspace_id TEXT NOT NULL DEFAULT ''"
                )
            if "remote_status" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN remote_status TEXT NOT NULL DEFAULT ''"
                )
            if "active_contract_gen" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN active_contract_gen INTEGER NOT NULL DEFAULT 0"
                )
            if "certified" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN certified INTEGER NOT NULL DEFAULT 0"
                )
            if "verify_start_digest" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN verify_start_digest TEXT"
                )
            if "producers_recorded" not in {
                r["name"] for r in conn.execute("PRAGMA table_info(work_events)")
            }:
                conn.execute(
                    "ALTER TABLE work_events ADD COLUMN producers_recorded INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute("""CREATE INDEX IF NOT EXISTS work_unattributed ON work_events(work_id)
                WHERE producers_recorded=0 AND kind IN ('start','contract_updated','verify','submit','proof_attempt')""")
            if "approver_ids_json" not in {
                r["name"] for r in conn.execute("PRAGMA table_info(proof_waivers)")
            }:
                conn.execute(
                    "ALTER TABLE proof_waivers ADD COLUMN approver_ids_json TEXT"
                )
            # Which thread acted, and when. A row from before these columns has
            # neither, and the model it did not save is never looked up.
            noted = {
                r["name"] for r in conn.execute("PRAGMA table_info(work_producers)")
            }
            if "actor_thread" not in noted:
                conn.execute(
                    "ALTER TABLE work_producers ADD COLUMN actor_thread TEXT NOT NULL DEFAULT ''"
                )
            if "seen_json" not in noted:
                conn.execute(
                    "ALTER TABLE work_producers ADD COLUMN seen_json TEXT NOT NULL DEFAULT '[]'"
                )
            # When another thread took the item over from this owner. Zero: it still owns.
            if "displaced_at" not in noted:
                conn.execute(
                    "ALTER TABLE work_producers ADD COLUMN displaced_at INTEGER NOT NULL DEFAULT 0"
                )
            # Remove legacy non-partial `work_items_synced` index so SQLite always seeks `work_items_pending_queue`.
            conn.execute("DROP INDEX IF EXISTS work_items_synced")
            receipts.put_rules_in(conn, RULES)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def items_around(
    config: paths.HarnessPaths, workspace: Path, limit: int = -1
) -> tuple[Path, list[sqlite3.Row]]:
    """The open items about this workspace that are kept for the folder around it, newest first, and that folder.

    They are only shown here. Their files, their contract and all that proves them are named from that folder, so whoever
    goes on with one does it there. An item without files can be about any of the repositories it was started for.
    """
    there = radar.around(workspace)
    if there is None or not there.shared:
        return workspace, []
    with _open_store(config, there.store(config, "work")) as conn:
        if conn is None:
            return there.folder, []
        rows = conn.execute(
            """SELECT * FROM work_items WHERE status NOT IN ('done', 'landed', 'closed_unverified')
               AND (files_json = '[]' OR EXISTS (
                     SELECT 1 FROM json_each(files_json) WHERE substr(value || '/', 1, length(?1)) = ?1))
               ORDER BY updated_at DESC, id DESC LIMIT ?2""",
            (there.below, limit),
        )
        return there.folder, rows.fetchall()


def drop_store_rules(config: paths.HarnessPaths, workspace: Path) -> list[str]:
    """Take the rules out of this workspace's stores before it goes back to an older version."""
    dropped = receipts.drop_store_rules(config, workspace)
    if db_path(config, workspace).is_file():
        with open_db(config, workspace, write=True) as conn:
            dropped += receipts.take_rules_out(conn, RULES)
    return dropped


def _mark_required(conn: sqlite3.Connection, required: bool) -> None:
    """Keep in the store whether this workspace's settings require a deployment (`RULES`)."""
    if required:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO NOTHING",
            (_DEPLOYMENT_REQUIRED,),
        )
    else:
        conn.execute("DELETE FROM meta WHERE key=?", (_DEPLOYMENT_REQUIRED,))


def _keep_required(config: paths.HarnessPaths, workspace: Path, required: bool) -> None:
    """The same in a write of its own, for what is refused here and an older version would close.

    A refusal needs no right to write. It is given all the same where there is none.
    """
    try:
        with open_db(config, workspace, write=True) as conn:
            _mark_required(conn, required)
    except (HarnessError, OSError, sqlite3.Error) as exc:
        if not _may_not_write(exc):
            raise


def acting(config: paths.HarnessPaths, workspace: Path) -> None:
    """Where everything that acts on an item begins, before anything can refuse it.

    From here on the store holds an older version to a deployment the settings require (`RULES`),
    however this command ends. The functions of the core come here themselves. A command that checks
    something of its own first comes here before that. What only looks does not.

    The mark is only ever set here. A close takes it away, with an answer by settings that ask for none.
    """
    from harness_core import ui_proof

    with open_db(config, workspace) as conn:
        if _DEPLOYMENT_REQUIRED in _read_meta(conn):
            return
    try:
        required = ui_proof.deployments_required(workspace, purpose="inspect")
    except HarnessError:
        # Nobody can say what these settings require. Whatever judges by them refuses with
        # what is wrong, and what needs no settings goes on as it did.
        return
    if required:
        _keep_required(config, workspace, True)


def _read_meta(conn: sqlite3.Connection | None) -> dict[str, str]:
    if conn is None:
        return {}
    try:
        return {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM meta")
        }
    except sqlite3.Error:
        return {}


def _named_project(given: str) -> str:
    """A project a person named, as a key; empty when none was. One that cannot be a key is refused.

    Checked before anything is read or stored: a create for such a project is refused by Colophon, and an
    item that carries it could not be given the right one afterwards.
    """
    key = given.strip().upper()
    if key and not colophon_tickets.PROJECT_KEY_RE.fullmatch(key):
        raise HarnessError("invalid_project_key", detail={"project": given})
    return key


def configure(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    project_key: str | None = None,
    land_transition: str | None = None,
    create_defaults: colophon_tickets.CreateFields | None = None,
    clear_create_defaults: bool = False,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
) -> dict[str, Any]:
    """Save workspace-level work settings: project key, default landing transition, and what a create in one
    project carries by default. Returns the settings as they may be shown (`_shown_settings`).

    Create defaults belong to a project, because a field of one project is unknown in another. With them,
    ``project_key`` names whose defaults change and leaves the workspace's own project as it is.

    They belong to one ticket workspace too: a parent, a field or a person of one is nothing in another.
    They are saved for the ticket workspace this store is bound to. A store bound to none yet is asked once
    which one is signed in, before the write opens. With neither they are saved with no workspace on them,
    which no create uses, and the result says so (`DEFAULTS_NOT_USED`). Any save for a project while a
    workspace is known takes along what that project had without one, and says once that it did
    (`DEFAULTS_MOVED`). Clearing removes all a project has here, whatever ticket workspace is on it: a
    default for a workspace this folder is not bound to could otherwise never be removed.
    """
    changing_defaults = create_defaults is not None or clear_create_defaults
    clean = ""
    if project_key is not None:
        clean = _named_project(project_key)
    if create_defaults is not None:
        _screen_create_fields(create_defaults, ruleset)
    pairs: list[tuple[str, str]] = []
    if project_key is not None and not changing_defaults:
        pairs.append(("project_key", clean))
    if land_transition is not None:
        pairs.append(("land_transition", land_transition.strip()))
    signed_in = ""
    if create_defaults is not None:
        with open_db(config, workspace, write=False) as ro_conn:
            bound = _read_meta(ro_conn).get("colophon_workspace_id", "").strip()
        if not bound:
            # Asked before the write opens: no lock is held across a call to the ticket program.
            status = colophon_tickets.whoami(binary=colophon_bin)
            if status.authenticated:
                signed_in = status.workspace_id.strip()
    moved: dict[str, str] = {}
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        if changing_defaults:
            meta = _read_meta(conn)
            target = (
                clean
                or colophon_tickets.discover_project(
                    workspace.resolve(), saved=meta.get("project_key", "")
                )[0]
            )
            if not target:
                raise HarnessError("work_defaults_need_project")
            there = meta.get("colophon_workspace_id", "").strip() or signed_in
            own, unplaced = _defaults_key(target, there), _defaults_key(target)
            # A save starts from what this project has for this ticket workspace, and beneath it what it
            # has with no workspace on it. Saving is the person's own act, so all of it is then this
            # workspace's, in one place: the setting without a workspace is not kept beside it. That holds
            # for a save of the values that are already there too.
            merged = (create_defaults or colophon_tickets.CreateFields()).over(
                colophon_tickets.CreateFields()
                if clear_create_defaults
                else _defaults_at(meta, own).over(_defaults_at(meta, unplaced))
            )
            gone = [unplaced]
            if clear_create_defaults:
                gone = [key for key in meta if _is_default_of(key, target)]
            conn.executemany("DELETE FROM meta WHERE key = ?", [(key,) for key in gone])
            if merged != colophon_tickets.CreateFields():
                pairs.append((own, json.dumps(merged.to_json(), sort_keys=True)))
                if unplaced in meta and own != unplaced and not clear_create_defaults:
                    moved = {target: there}
        if pairs:
            conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                pairs,
            )
        shown = _shown_settings(_read_meta(conn))
        if moved:
            shown[DEFAULTS_MOVED] = moved
        return shown


def _shown_settings(meta: Mapping[str, str]) -> dict[str, Any]:
    """Saved work settings as they leave the store: each project's create defaults readable, masked by `_shown`.

    Defaults with no ticket workspace on them are used by no create. Their projects are named under
    `DEFAULTS_NOT_USED`, each with the command that saves them for a workspace (`_save_again`).
    """
    shown: dict[str, Any] = {}
    unused: dict[str, str] = {}
    for key, value in meta.items():
        if key.startswith(_DEFAULTS_META_PREFIX):
            held = _defaults_at(meta, key)
            shown[key] = _shown(held.to_json())
            project = key.removeprefix(_DEFAULTS_META_PREFIX)
            if ":" not in project:
                unused[project] = _save_again(project, held)
        else:
            shown[key] = value
    if unused:
        shown[DEFAULTS_NOT_USED] = dict(sorted(unused.items()))
    return shown


def _current_git_context(workspace: Path) -> tuple[str, str]:
    repos = radar.discover_repos(workspace)
    if not repos:
        return "", ""
    st = radar.git_repo_status(repos[0], workspace)
    return st.name, st.branch


# An assignee is personal data: it is stored and sent, and every view of the store shows this instead.
# The text holds a space, which `create_fields` refuses in an assignee, so a view can never pass for a
# stored value: sending one or building a create from one fails by its own check.
ASSIGNEE_SHOWN: Final = "(set, not shown)"


def _shown(create: Mapping[str, Any], row: sqlite3.Row | None = None) -> dict[str, Any]:
    """A pending operation, or a project's create defaults, as it may leave the store for display."""
    if row is not None and create.get("op") in ("land", "land_v2"):
        ticket = row["colophon_key"] or row["id"]
        if row["status"] not in _TERMINAL_STATUSES:
            create = {**create, "state": "earlier close"}
        return {
            "op": create["op"],
            "ticket_delivery": _waiting(create, ticket, row["thread_id"]),
        }
    if create.get("assignee"):
        return {**create, "assignee": ASSIGNEE_SHOWN}
    return dict(create)


def _stored_ops(row: sqlite3.Row) -> list[dict[str, Any]]:
    """An item's pending operations exactly as stored, for the code that sends or rewrites them.

    Never hand these to a caller: `_row_to_item` is the view, and what it returns is already masked.
    """
    try:
        parsed: Any = json.loads(str(row["pending_sync_json"]))
    except ValueError:
        return []
    return cast(list[dict[str, Any]], parsed) if isinstance(parsed, list) else []


def _ops_json(ops: Sequence[Mapping[str, Any]]) -> str:
    """Pending operations as they are stored. Every write of them goes through here.

    It refuses a shown operation, so a view that reached a write by mistake stops loudly instead of
    replacing a stored assignee with the mask.
    """
    if any(op.get("assignee") == ASSIGNEE_SHOWN for op in ops):
        raise HarnessError("work_shown_operation_not_storable")
    return json.dumps(list(ops))


def _row_to_stored_item(row: sqlite3.Row) -> dict[str, Any]:
    """The item with its operations as stored. Only for code that sends or rewrites them, never for a result."""
    return {
        **_row_to_item(row),
        "pending_sync": _stored_ops(row),
        "judged_version": row["judged_version"]
        if "judged_version" in row.keys()
        else 0,
    }


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    """The item as it may be shown or returned: its pending operations are views (`_shown`)."""

    def _load_list(val: object) -> list[Any]:
        try:
            parsed = json.loads(str(val))
            return cast(list[Any], parsed) if isinstance(parsed, list) else []
        except ValueError:
            return []

    keys = set(row.keys())
    return {
        "id": str(row["id"]),
        "colophon_key": str(row["colophon_key"]),
        "colophon_workspace_id": (
            str(row["colophon_workspace_id"]) if "colophon_workspace_id" in keys else ""
        ),
        "project_key": str(row["project_key"]),
        "title": str(row["title"]),
        "status": str(row["status"]),
        "remote_status": str(row["remote_status"]) if "remote_status" in keys else "",
        "active_contract_gen": (
            int(row["active_contract_gen"]) if "active_contract_gen" in keys else 0
        ),
        "ticket_mark": str(row["ticket_mark"]) if "ticket_mark" in keys else "",
        "certified_cached": bool(row["certified"]) if "certified" in keys else False,
        "certification_revalidated": False,
        "thread_id": str(row["thread_id"]),
        "provider": str(row["provider"]),
        "checkout": str(row["checkout"]),
        "branch": str(row["branch"]),
        "repo": str(row["repo"]),
        "files": [str(f) for f in _load_list(row["files_json"])],
        "scope": work_scope.decode(str(row["scope_json"]))
        if "scope_json" in keys
        else {},
        # The line each repository was landed on while the item waited to be deployed.
        "landed_on": json.loads(row["landed_on_json"])
        if "landed_on_json" in keys
        else {},
        "last_receipt_id": str(row["last_receipt_id"]),
        "last_tree_sha": str(row["last_tree_sha"]),
        "last_review_ref": str(row["last_review_ref"]),
        "landed_sha": str(row["landed_sha"]),
        "synced": bool(row["synced"]),
        "pending_sync": [
            _shown(cast(dict[str, Any], op), row) if isinstance(op, dict) else op
            for op in _load_list(row["pending_sync_json"])
        ],
        "version": int(row["version"]) if "version" in row.keys() else 1,
        "verify_start_digest": row["verify_start_digest"]
        if "verify_start_digest" in keys
        else None,
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _slug_local_id(title: str, ts: int, *, thread_id: str = "") -> str:
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")[:24] or "item"
    nonce = os.urandom(4).hex()
    suffix = hashlib.sha256(f"{title}:{thread_id}:{ts}:{nonce}".encode()).hexdigest()[
        :8
    ]
    return f"LOCAL-{slug}-{suffix}"


def _assert_colophon_workspace_match(
    expected_ws_id: str,
    live_ws_id: str,
    *,
    work_id: str,
) -> None:
    """Fail-closed: reject cross-workspace delivery if bound workspace differs OR live workspace is unverified."""
    exp = expected_ws_id.strip()
    live = live_ws_id.strip()
    if exp and (not live or exp != live):
        raise HarnessError(
            "colophon_workspace_mismatch",
            detail={
                "work_id": work_id,
                "expected_workspace_id": exp,
                "authenticated_workspace_id": live or "(unverified)",
            },
        )


def _idempotency_key(seed: str) -> str:
    return "harness-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _ticket_failure(
    call: str, exc: HarnessError, ruleset: leak.Ruleset | None = None, **scope: str
) -> dict[str, str]:
    """A failed ticket call as data: what was called, the code, and Colophon's own reason when it gave one.

    The reason is screened again here with the workspace's rules, which a read does not have when it fails:
    all of the answer, before its cut, so a name the cut would break in two is seen whole.
    """
    reason = (
        colophon_tickets.ticket_reason(exc.uncut, ruleset)
        if isinstance(exc, colophon_tickets.TicketCallError)
        else ""
    )
    return {"call": call, **scope, "code": exc.code, "reason": reason}


_CREATE_OPS: Final = ("create", "create_v2")
_DEFAULTS_META_PREFIX: Final = "create_defaults:"
# Two members of the shown settings that are not settings. The projects whose create defaults have no ticket
# workspace on them, each with the command that saves them for one. And, from the one save that did it, the
# project whose defaults were taken along to a ticket workspace, with that workspace.
DEFAULTS_NOT_USED: Final = "create_defaults_not_used"
DEFAULTS_MOVED: Final = "create_defaults_moved"
# Replays stop a day before Colophon forgets a key, so a clock difference cannot turn a replay into a second create.
_KEY_REPLAY_WINDOW_S: Final = (colophon_tickets.IDEMPOTENCY_KEY_DAYS - 1) * 86400


def _create_never_sent(code: str) -> bool:
    """True for a create that failed before the ticket CLI ran: the harness's own checks, or a CLI that
    could not be started. Every other failure may have reached Colophon, including one of a kind nobody
    has classified, so the caller keeps the item and its key."""
    return code.startswith("work_") or code in (
        "colophon_not_installed",
        "colophon_exec_failed",
    )


# A caller owns item `w` when any of its IDs is the item's stored thread, or is recorded as its owner and
# no other thread has taken the item over from it since (`_move_ownership`). `?2` is the caller's IDs as a
# JSON list, so one statement compares all of them.
_CALLER_IS_STORED_THREAD: Final = "w.thread_id IN (SELECT value FROM json_each(?2))"
_CALLER_IS_RECORDED_OWNER: Final = (
    f"({_CALLER_IS_STORED_THREAD} OR EXISTS (SELECT 1 FROM work_producers p "
    "WHERE p.work_id = w.id AND p.role = 'owner'{still} "
    "AND p.thread_id IN (SELECT value FROM json_each(?2))))"
)
_CALLER_OWNS: Final = _CALLER_IS_RECORDED_OWNER.format(still=" AND p.displaced_at = 0")
# A store no build has written since before a takeover was marked: no owner in it has been displaced.
_CALLER_OWNS_UNMARKED: Final = _CALLER_IS_RECORDED_OWNER.format(still="")


def usable_id(text: str) -> str:
    """A thread ID in the form every comparison in this module reads, or empty when it cannot be one.

    Padding is not part of an ID. What is left has to be something a person can read and tell apart: an ID
    that holds a control or format character (a null, a bell, a zero-width space, a byte-order mark) can
    pass for another ID, or for none, wherever it is shown. This is the one place that decides, for every
    command that acts on an item as its caller: each reads the caller through `identified`, `_as_read` or
    `_ids_of`, and none strips or tests an ID itself.
    """
    clean = text.strip()
    return clean if clean.isprintable() else ""


def _as_read(actor: radar.Actor) -> radar.Actor:
    """The caller with each of its IDs in the usable form. Its thread ID is empty when it has none."""
    seen = actor.observed
    if seen is not None:
        seen = frozenset(one for one in map(usable_id, seen) if one)
    return dataclasses.replace(
        actor, thread_id=usable_id(actor.thread_id), observed=seen
    )


def _ids_of(actor: radar.Actor) -> frozenset[str]:
    """Every usable ID the caller is known under. None for a caller without a usable thread ID."""
    caller = _as_read(actor)
    if not caller.thread_id:
        return frozenset()
    return frozenset(one for one in map(usable_id, radar.actor_ids(caller)) if one)


def _stored_owner(stored: object) -> str:
    """An item's owner as it is compared: the stored thread exactly, or empty when the item has none.

    `_record_other_thread` reads it the same way in SQL (`trim(w.thread_id) != ''`, then the stored value
    itself), so the check that lets a caller in and the record of who came in cannot disagree. Every
    command stores an owner in its usable form. A row that code outside the commands left with padding or
    an unseen character is owned by an ID no caller has: it is reached with the override, and recorded.
    """
    owner = str(stored or "")
    return owner if owner.strip(" ") else ""


def _caller_ids(actor: radar.Actor) -> str:
    """Every ID the caller is known under, as the JSON list `_CALLER_OWNS` reads; empty for a caller without one."""
    return json.dumps(sorted(_ids_of(actor)))


def _caller_owns_sql(conn: sqlite3.Connection) -> str:
    """The ownership predicate this store can answer.

    A store that no build has written since before owners were recorded has no producer table, and a
    read-only open does not add one. It holds no other ID for an owner, so the stored thread is all there is.
    A store that has the table and no mark of a takeover holds no displaced owner: every owner row counts.
    One statement tells the three apart; a write open has always added what was missing before this runs.
    It is the plain listing: the same listing inside a SELECT (`pragma_table_info(...)`) runs a second
    statement of its own, and every command with an ownership test would then send one more.
    """
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(work_producers)")}
    if not columns:
        return _CALLER_IS_STORED_THREAD
    return _CALLER_OWNS if "displaced_at" in columns else _CALLER_OWNS_UNMARKED


def _move_ownership(
    conn: sqlite3.Connection, work_id: str, actor: radar.Actor, ts: int
) -> None:
    """Make the caller the item's only owner: every owner row of another party is marked as displaced.

    For a takeover alone, in the write that records it and replaces the stored owner. The rows stay
    `owner` rows, so every reader of an item's parties reads what it read before; only the ownership test
    (`_CALLER_OWNS`) leaves a marked row out. The caller's own rows are cleared: the ones under its IDs
    and the ones its thread wrote, so an owner that takes its item back owns it again under every ID it
    had. One statement over the rows of one item.
    """
    conn.execute(
        "UPDATE work_producers SET displaced_at = CASE "
        "WHEN thread_id IN (SELECT value FROM json_each(?2)) "
        "OR actor_thread IN (SELECT value FROM json_each(?2)) THEN 0 ELSE ?3 END "
        "WHERE work_id = ?1 AND role = 'owner'",
        (work_id, _caller_ids(actor), max(ts, 1)),
    )


def _caller_owns(conn: sqlite3.Connection, work_id: str, actor: radar.Actor) -> bool:
    """True when one of the caller's IDs owns the item, now or under an ID recorded for its owner earlier."""
    ids = _caller_ids(actor)
    if ids == "[]":
        return False
    return (
        conn.execute(
            f"SELECT 1 FROM work_items w WHERE w.id = ?1 AND {_caller_owns_sql(conn)}",
            (work_id, ids),
        ).fetchone()
        is not None
    )


def _saved_start(
    conn: sqlite3.Connection, actor: radar.Actor, title: str
) -> sqlite3.Row | None:
    """The caller's own item with this title that still waits for its ticket, or None.

    One statement compares every ID the caller is known under, so starting again under another of its IDs
    finds the same item instead of making a second one with a second key. It walks active items only
    (`work_active_summary`, newest first, stopping at the first match): finished work is never read, and
    the unary plus keeps the planner off the ticket-key index, where every item without a ticket sits.
    """
    ids = _caller_ids(actor)
    if ids == "[]":
        return None
    return conn.execute(
        f"""SELECT w.* FROM work_items w
            WHERE w.status NOT IN ('done', 'landed', 'closed_unverified')
              AND +w.colophon_key = '' AND w.title = ?1 AND {_caller_owns_sql(conn)}
            ORDER BY w.updated_at DESC, w.id DESC LIMIT 1""",
        (title, ids),
    ).fetchone()


def _defaults_key(project: str, col_ws: str = "") -> str:
    """The setting that holds one project's create defaults for one ticket workspace.

    With no workspace it is the setting for defaults saved while none was known, and the one a build from
    before defaults had a workspace wrote. No create reads it. A project key holds no colon, so the two
    forms cannot be mistaken for each other.
    """
    return _DEFAULTS_META_PREFIX + (f"{col_ws}:" if col_ws else "") + project


def _is_default_of(key: str, project: str) -> bool:
    """Whether a setting holds create defaults of ``project``, for a ticket workspace or for none."""
    return key.startswith(_DEFAULTS_META_PREFIX) and key.endswith(":" + project)


def _create_defaults(
    meta: Mapping[str, str], project: str, col_ws: str
) -> colophon_tickets.CreateFields:
    """The saved create defaults of one project in one ticket workspace.

    Another project's defaults are never read for it, and neither are another ticket workspace's. A create
    whose ticket workspace is not known takes none, and defaults with no workspace on them are used by no
    create: nothing guesses where a default was meant for.
    """
    name, there = project.strip().upper(), col_ws.strip()
    return _defaults_at(meta, _defaults_key(name, there) if name and there else "")


# harness: commands-about ticket
def _save_again(project: str, held: colophon_tickets.CreateFields) -> str:
    """The command that saves a project's defaults again: each option they hold, and none of the values.

    An assignee is a person's address and a value is the project's data, and the line this goes into can be
    pasted anywhere. A field's id is the option's own name for it.
    """
    options = [
        option
        for value, option in (
            (held.issue_type, "--default-type <name>"),
            (held.parent, "--default-parent <KEY>"),
            (held.assignee, "--default-assignee me|<email>"),
            (held.labels, "--default-labels a,b"),
        )
        if value
    ]
    options += [f"--default-field {field_id}=<value>" for field_id, _ in held.fields]
    return " ".join([f"harness work config --project {project}", *options])


def _defaults_not_applied(
    meta: Mapping[str, str], project: str, col_ws: str
) -> dict[str, str]:
    """What a start tells about defaults that are saved for its project and that its create does not get.

    Empty when there is nothing to tell. Defaults with no ticket workspace on them are used by no create:
    ``saved_without_workspace``, with the command that saves them for one. Defaults of another ticket
    workspace are not this create's: ``saved_for_another_workspace``. A start that does not know its
    create's ticket workspace says nothing about the defaults of one: they are applied when the create is
    sent there.
    """
    name, there = project.strip().upper(), col_ws.strip()
    if not name:
        return {}
    unplaced = _defaults_key(name)
    if unplaced in meta:
        return {
            "project": name,
            "reason": "saved_without_workspace",
            "command": _save_again(name, _defaults_at(meta, unplaced)),
        }
    if not there or _defaults_key(name, there) in meta:
        return {}
    elsewhere = any(_is_default_of(key, name) for key in meta)
    return (
        {"project": name, "reason": "saved_for_another_workspace"} if elsewhere else {}
    )


def _defaults_at(meta: Mapping[str, str], key: str) -> colophon_tickets.CreateFields:
    """The create defaults stored under one setting; none when the setting is absent or not named."""
    raw = meta.get(key, "") if key else ""
    if not raw:
        return colophon_tickets.CreateFields()
    try:
        doc: Any = json.loads(raw)
    except ValueError:
        raise HarnessError("work_defaults_invalid") from None
    if not isinstance(doc, dict):
        raise HarnessError("work_defaults_invalid")
    return colophon_tickets.CreateFields.from_json(cast(dict[str, Any], doc))


def _screen_create_fields(
    create: colophon_tickets.CreateFields, ruleset: leak.Ruleset | None
) -> None:
    """Everything a create carries passes the leak screen before it is stored or sent."""
    colophon_tickets.ensure_no_leaks(
        [
            ("type", create.issue_type),
            ("priority", create.priority),
            ("assignee", create.assignee),
            *[("labels", label) for label in create.labels],
            *[("field_id", name) for name, _ in create.fields],
            *[(f"field:{name}", value) for name, value in create.fields],
        ],
        ruleset=ruleset,
    )


def _pin_op_identity(op: dict[str, Any]) -> None:
    """Fix an operation's identity before its content changes, so its idempotency key cannot move with it."""
    op["op_id"] = _op_identity(op)


def _set_create_fields(
    op: dict[str, Any], create: colophon_tickets.CreateFields
) -> None:
    """Write what a create carries into its operation.

    A create with only a type and a priority keeps the format every build reads, so any of them can send it.
    One with more becomes `create_v2`: a build that does not know the extra members stops at it instead of
    creating the ticket without them. So does one that records the key of its online attempt: an older
    build would replay it under a key of its own making. A `create_v2` never goes back.
    """
    op["issue_type"] = create.issue_type
    op["priority"] = create.priority
    for name in ("parent", "assignee", "labels", "fields"):
        op.pop(name, None)
    extra = {
        name: value
        for name, value in create.to_json().items()
        if name not in ("issue_type", "priority")
    }
    op.update(extra)
    if extra or op.get("created_in") or op.get("idempotency_key"):
        op["op"] = "create_v2"


def _op_create_fields(op: Mapping[str, Any]) -> colophon_tickets.CreateFields:
    return colophon_tickets.CreateFields.from_json(op)


def _given_project(item: Mapping[str, Any] | sqlite3.Row, given: str) -> str:
    """The project a waiting item gets from one that was named for it: ``given`` when it has none.

    An item that has a project keeps it. The same one named again is no change (empty). Another one is
    refused by name: its create would then go somewhere else than the item says.
    """
    own = str(item["project_key"]).strip().upper()
    if given and own and given != own:
        raise HarnessError(
            "work_item_has_project",
            detail={"work_id": str(item["id"]), "project": own, "given": given},
        )
    return "" if own else given


def _change_stored_create(
    op: dict[str, Any],
    create: colophon_tickets.CreateFields,
    *,
    description: str = "",
    project: str = "",
) -> None:
    """Change what a stored create carries, in place, without moving its key or the age of its key.

    ``description`` replaces the one it holds and ``project`` is for a create that has none; an empty one
    changes nothing.

    The key stays because the operation's id is pinned first. The age stays because the first moment the
    create may have been sent is the same after the change as before it. That matters when a plain create
    becomes a `create_v2`: any build may have sent it without recording that, and a `create_v2` is believed
    unsent until it says otherwise. Without this, adding a field to an old create would restart the days a
    replay under its key is safe, and Colophon, having forgotten the key, would make a second ticket. Only
    a new key (`--new-ticket`) starts them again.
    """
    first = _first_possible_send(op)
    _pin_op_identity(op)
    _set_create_fields(op, create)
    if description:
        op["description"] = description
    if project:
        op["project_key"] = project
    if first and op.get("op") == "create_v2":
        op["attempted_at"] = first


def _first_possible_send(op: Mapping[str, Any]) -> int:
    """When this create may first have reached Colophon, or 0 when it cannot have.

    A `create_v2` is only sent by a build that records the moment before it sends. A plain `create` can also
    be sent by an older build that records nothing, so its own age is the only safe answer.
    """
    raw = op.get("attempted_at") if op.get("op") == "create_v2" else op.get("ts")
    return raw if isinstance(raw, int) and raw > 0 else 0


def _send_create(
    op: Mapping[str, Any],
    item_id: str,
    item_title: str,
    meta: Mapping[str, str],
    default_project: str,
    col_ws: str,
    *,
    ruleset: leak.Ruleset | None,
    colophon_bin: str | None,
) -> dict[str, Any]:
    """Send one create to Colophon. ``col_ws`` is the ticket workspace it is sent to.

    The online attempt of `work start` and every replay by `work sync` come through here. The key is the one
    the operation recorded at its online attempt; a create that was queued without one is sent under a key
    derived from the work item's id and the operation's id. Neither changes, so Colophon sees one request
    however often it is sent. The project's saved defaults for that ticket workspace fill what the operation
    leaves empty.
    """
    project = str(op.get("project_key") or default_project).upper()
    create = _op_create_fields(op).over(_create_defaults(meta, project, col_ws))
    extra: dict[str, Any] = {}
    if create.parent:
        extra["parent"] = create.parent
    if create.assignee:
        extra["assignee"] = create.assignee
    if create.labels:
        extra["labels"] = create.labels
    if create.fields:
        extra["fields"] = dict(create.fields)
    created_in = op.get("created_in")
    if isinstance(created_in, Mapping) and created_in:
        extra["conversation"] = dict(cast(Mapping[str, Any], created_in))
    return colophon_tickets.create_issue(
        project,
        str(op.get("summary") or item_title),
        issue_type=create.issue_type,
        priority=create.priority,
        description=str(op.get("description", "")),
        idempotency_key=str(op.get("idempotency_key") or "")
        or _idempotency_key(f"sync-create:{item_id}:{_op_identity(dict(op))}"),
        ruleset=ruleset,
        binary=colophon_bin,
        **extra,
    )


# harness: commands-about ticket
def _supply_hint(
    name: str,
    project: str,
    requirements: colophon_tickets.ProjectRequirements | None,
    ruleset: leak.Ruleset | None,
) -> str:
    """How to give a create one name its issue type requires: the flag, and the setting that makes it a default.

    The name and any option ids are the project's data, so they pass the same screen as a reason first.
    """
    if (
        not colophon_tickets.FIELD_ID_RE.fullmatch(name)
        or colophon_tickets.ticket_reason(name, ruleset) != name
    ):
        return (
            "a required field whose name is withheld: read it with "
            f"`colophon project export {project or '<KEY>'}`"
        )
    config = (
        f"harness work config --project {project}" if project else "harness work config"
    )
    if name in colophon_tickets.UNSENDABLE_ON_CREATE:
        return (
            f"{name}: `colophon issue create` has no option for it, so this type cannot be "
            "created from the command line"
        )
    if name == "parent":
        return f"parent: --parent <KEY> (default: {config} --default-parent <KEY>)"
    if name == "assignee":
        return f"assignee: --assignee me|<email> (default: {config} --default-assignee me|<email>)"
    if name == "labels":
        return f"labels: --labels a,b (default: {config} --default-labels a,b)"
    if name == "priority":
        return "priority: --priority <name>"
    if name == "description":
        return "description: --description <text>"
    hint = f"{name}: --field {name}=<value> (default: {config} --default-field {name}=<value>)"
    rule = requirements.field(name) if requirements is not None else None
    if rule is not None and rule.options:
        # Option ids are the project's data: show a bounded number, and only after the same screen as a reason.
        shown = [
            option
            for option in rule.options[: colophon_tickets.MAX_OPTIONS_SHOWN]
            if colophon_tickets.FIELD_ID_RE.fullmatch(option)
        ]
        more = len(rule.options) - len(shown)
        listed = ", ".join(shown) + (f" and {more} more" if more > 0 else "")
        if shown and colophon_tickets.ticket_reason(listed, ruleset) == listed:
            hint += f"; one of: {listed}"
    return hint


# harness: commands-about ticket
def _create_failure_hints(
    code: str,
    reason: str,
    *,
    work_id: str,
    project: str,
    requirements: colophon_tickets.ProjectRequirements | None,
    ruleset: leak.Ruleset | None,
    cross_thread: bool = False,
) -> list[str]:
    """What to do about a create that did not go through, as commands the caller can type as they are."""
    resume = f"harness work start --work {work_id}" + (
        " --allow-cross-thread" if cross_thread else ""
    )
    days = colophon_tickets.IDEMPOTENCY_KEY_DAYS
    if code == "work_create_key_expired":
        return [
            f"Not sent: this create is more than {days - 1} days old and may have reached Colophon "
            f"before. Colophon forgets a create's key after {days} days, so sending it again could "
            "make a second ticket.",
            f"If the ticket exists, bind it: {resume} --ticket <KEY>",
            f"If it does not, confirm a new create: {resume} --new-ticket",
        ]
    if colophon_tickets.key_was_reused(reason):
        return [
            "An earlier attempt probably created this ticket: Colophon already answered this key "
            "for a different request.",
            f"Find the ticket and bind it: {resume} --ticket <KEY>",
            # A start of the same title in the same project and minute shares its key, whoever made it.
            "If that ticket is other work that only shares this title, confirm a ticket of its own: "
            f"{resume} --new-ticket",
        ]
    names = colophon_tickets.required_names(reason)
    if names:
        return [
            f"Add what is missing, then run `harness work sync`: {resume} <flags>",
            *[_supply_hint(name, project, requirements, ruleset) for name in names],
        ]
    return []


def _read_requirements(
    project: str,
    binary: str,
    ruleset: leak.Ruleset | None,
    ticket_warnings: list[dict[str, str]],
) -> colophon_tickets.ProjectRequirements | None:
    """One read of what a project's issue types require, with the binary that answered sign-in.

    A read that fails is a warning, never a stop: Colophon decides what a create needs.
    """
    if not binary:
        return None
    try:
        return colophon_tickets.project_requirements(
            project, binary=binary, ruleset=ruleset
        )
    except HarnessError as exc:
        ticket_warnings.append(
            _ticket_failure("project_export", exc, ruleset, project=project)
        )
        return None


def _unsent_v2(ops: Sequence[Mapping[str, Any]]) -> bool:
    return any(op.get("op") == "create_v2" and not op.get("attempted_at") for op in ops)


def _record_first_sends(
    config: paths.HarnessPaths, ws: Path, rows: list[dict[str, Any]], ts: int
) -> None:
    """Before a page is sent, record on each `create_v2` never taken up before that it may reach Colophon now.

    The record comes before the send, so a process that stops between the two cannot leave a sent create
    looking unsent once Colophon has forgotten its key. One write for the page, and only when such a create
    is on it; a plain `create` is measured by its own age and costs nothing here. The rows are refreshed from
    what was stored, so the page sends what the store holds.
    """
    ids = [
        str(row["id"])
        for row in rows
        if _unsent_v2(cast(list[dict[str, Any]], row["pending_sync"]))
    ]
    if not ids:
        return
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        live = {
            str(r["id"]): _row_to_stored_item(r)
            for r in conn.execute(
                "SELECT * FROM work_items WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            ).fetchall()
        }
        updates: list[tuple[str, str]] = []
        for item_id, item in live.items():
            ops = cast(list[dict[str, Any]], item["pending_sync"])
            if item["colophon_key"] or not _unsent_v2(ops):
                continue
            for op in ops:
                if op.get("op") == "create_v2" and not op.get("attempted_at"):
                    _pin_op_identity(op)
                    op["attempted_at"] = ts
            updates.append((_ops_json(ops), item_id))
        if updates:
            conn.executemany(
                "UPDATE work_items SET pending_sync_json=?, version=version + 1 WHERE id=?",
                updates,
            )
    for row in rows:
        if str(row["id"]) in live:
            row.update(live[str(row["id"])])


def _conversation_ref(actor: radar.Actor) -> dict[str, str] | None:
    """The conversation a ticket is made in, or nothing where Colophon's client would not take it."""
    if actor.steerable:
        ref = {
            "kind": "t3",
            "environment_id": threads.machine(),
            "thread_id": actor.thread_id,
        }
    elif actor.provider in ("codex", "claude", "antigravity"):
        ref = {
            "kind": "native",
            "provider": actor.provider,
            "session_id": actor.thread_id,
        }
    else:
        return None
    return ref if colophon_tickets.takes_conversation(ref) else None


def _latest_active_row(
    conn: sqlite3.Connection,
    owners: frozenset[str] | None,
    *,
    contract_only: bool = False,
) -> sqlite3.Row | None:
    """Take one indexed candidate per alias before sorting the bounded set."""
    columns = "id, colophon_key, title, active_contract_gen" if contract_only else "*"
    active = "status NOT IN ('done', 'landed', 'closed_unverified')"
    if contract_only:
        active += " AND active_contract_gen > 0"
    order = "ORDER BY updated_at DESC, id DESC LIMIT 1"
    if owners is None:
        return conn.execute(
            f"SELECT {columns} FROM work_items WHERE {active} {order}"
        ).fetchone()
    return conn.execute(
        f"""SELECT {columns} FROM work_items WHERE id IN (
              SELECT (SELECT id FROM work_items WHERE thread_id=j.value AND {active} {order})
              FROM json_each(?) j
            ) {order}""",
        (json.dumps(sorted(owners)),),
    ).fetchone()


def identified(actor: radar.Actor) -> radar.Actor:
    """The caller as a command reads and stores it, or a refusal when it has no usable thread ID.

    A caller with no usable ID (`usable_id`) acts on no work item and starts none, with or without the
    override. Every command that acts on an item as someone passes here: the two starts, the check, the
    hand-in, the contract, the proof, the waiver, the assignment of a review and the two closes. Each goes on with the caller this returns, so an
    ID is never stored empty, padded or unreadable: not as an owner, a submitter, a contract's author or a
    prover, and not as the author of a receipt an item can later rest on. `sync_work` is not one of them:
    it sends what every owner queued and stores no caller. The code is its own: the override does not help
    this caller, so nothing may point it there. Only code that builds a caller by hand has no usable ID;
    a command's caller always has one.
    """
    caller = _as_read(actor)
    if not caller.thread_id:
        raise HarnessError("work_caller_unidentified")
    return caller


def _begin(
    config: paths.HarnessPaths, workspace: Path, actor: radar.Actor
) -> tuple[radar.Actor, Path]:
    """The first line of a command that acts on an item as someone: who, and in which workspace."""
    acting(config, workspace)
    return identified(actor), workspace.resolve()


def _resolve_active_item(
    conn: sqlite3.Connection,
    actor: radar.Actor,
    work_id: str = "",
    *,
    allow_cross_thread: bool = False,
    closed_items_too: bool = False,
) -> dict[str, Any]:
    """The work item a command acts on, and the one place that says whether this caller may.

    A named item with an owner is for its owner, or for a caller who passes the override. An owner is
    known under every ID recorded for it, not only the stored thread. A caller with no thread ID is
    nobody's owner.

    One state is kept as the installed build has it: a closed item is open to another thread. The command
    that completes a pending create asks for the owner there too (`closed_items_too`); the commands that
    close an item, change its contract or record proof for it do not yet, because that is the road from
    landed to done and its callers have no way to pass ownership on.

    `somebody_elses` says of the item that this caller is here by the override. The commands a line names
    for them carry it too (`_named`): without it each one is refused.
    """
    actor = _as_read(actor)
    somebody_elses = False
    if work_id.strip():
        key = work_id.strip()
        row = conn.execute(
            "SELECT * FROM work_items WHERE id = ? OR colophon_key = ? LIMIT 1",
            (key, key.upper()),
        ).fetchone()
        if row is not None:
            owner_thread = _stored_owner(row["thread_id"])
            open_to_all = (
                not closed_items_too and str(row["status"]) in _TERMINAL_STATUSES
            )
            somebody_elses = bool(owner_thread) and (
                not actor.thread_id
                or not (
                    open_to_all
                    or radar.owns_thread(actor, owner_thread)
                    or _caller_owns(conn, str(row["id"]), actor)
                )
            )
            if somebody_elses and not allow_cross_thread:
                raise HarnessError(
                    "work_item_thread_mismatch",
                    detail={
                        "work_id": str(row["id"]),
                        "owner_thread": owner_thread,
                        "actor_thread": actor.thread_id,
                        "hint": "Work item belongs to another active thread; pass allow_cross_thread=True explicitly to operate across threads.",
                    },
                )
    else:
        # Never silently hijack another thread's work item; require explicit `work_id` cross-thread!
        row = _latest_active_row(conn, radar.actor_ids(actor))
    if row is None:
        raise HarnessError(
            "work_item_not_found",
            detail={
                "work_id": work_id
                or f"(no active work for thread {actor.thread_id}; pass an explicit work_id to target another thread's item)"
            },
        )
    return {**_row_to_item(row), "somebody_elses": somebody_elses}


def _record_other_thread(
    conn: sqlite3.Connection,
    work_id: str,
    actor: radar.Actor,
    command: str,
    passed: bool,
    ts: int,
) -> bool:
    """Leave a record on the item when a caller who is not one of its owners changes it. True when it did.

    The record follows the fact, not the option. Another thread needs no option on a closed item in four
    commands, or to start an item again from its ticket, and is recorded all the same, with ``override``
    false. An owner who passes the option, as a lead's tooling always does, leaves none. An item with no
    owner has nobody whose item it would be, so it gets none either.

    Called in the command's own write, before anything there changes who owns the item. One statement.
    A record an earlier build wrote has no ``override`` member: that build wrote one only under the option.
    """
    done = conn.execute(
        "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) "
        "SELECT w.id, 'cross_thread', ?3, ?4, ?5 FROM work_items w "
        f"WHERE w.id = ?1 AND trim(w.thread_id) != '' AND NOT {_caller_owns_sql(conn)}",
        (
            work_id,
            _caller_ids(actor),
            f"{command} by a thread that is not an owner"
            + (", under the cross-thread override" if passed else ""),
            json.dumps({"command": command, "by": actor.thread_id, "override": passed}),
            ts,
        ),
    )
    return done.rowcount > 0


def _refuse_closed(item: Mapping[str, Any]) -> None:
    """A hand-in and a verification are for open work: at a closed item they end before anything runs."""
    if str(item["status"]) in _TERMINAL_STATUSES:
        detail: dict[str, Any] = {
            "work_id": str(item["id"]),
            "status": str(item["status"]),
            # What the ways on depend on: proof needs a criterion to be for, and an item whose create
            # still waits can be given the ticket it is started again from.
            "contract": int(item.get("active_contract_gen") or 0) > 0,
            "pending_create": any(
                isinstance(queued, dict)
                and cast(dict[str, Any], queued).get("op") in _CREATE_OPS
                for queued in cast(list[Any], item.get("pending_sync") or [])
            ),
        }
        if item["colophon_key"]:
            # The key the item is reopened from, for the command that says how to go on.
            detail["ticket"] = str(item["colophon_key"])
        raise HarnessError("work_item_closed", detail=detail)


def _match_transition(
    issue: dict[str, Any] | None, requested: str
) -> tuple[str | None, int | None, str]:
    """Match a requested transition id/name/target-state against live issue transitions."""
    if not issue or not requested.strip():
        return None, None, ""
    want = requested.strip().lower()
    raw_ver = issue.get("version")
    ver = raw_ver if type(raw_ver) is int and raw_ver > 0 else None
    transitions = cast(list[Any], issue.get("transitions") or [])
    for tr in transitions:
        if not isinstance(tr, dict):
            continue
        tr_dict = cast(dict[str, Any], tr)
        tid = str(tr_dict.get("id", "")).strip()
        name = str(tr_dict.get("name", "")).strip().lower()
        destination = tr_dict.get("to")
        to_state = destination.strip() if isinstance(destination, str) else ""
        to_cat = str(tr_dict.get("to_category", "")).strip().lower()
        if want in (tid.lower(), name, to_state.lower(), to_cat):
            return tid or str(tr_dict.get("name", "")), ver, to_state
    return None, ver, ""


def _author_model() -> str:
    """The caller's declared model. Read it before a store is opened for writing."""
    from harness_core import consult

    return consult.detect_author_model()


def _note_producer(
    conn: sqlite3.Connection,
    wid: str,
    role: str,
    *,
    actor: radar.Actor | None = None,
    model: str = "",
    seen_at: int = 0,
    source: Mapping[str, Any] | None = None,
) -> None:
    """Retain every observed identity and role, including aliases no longer in the environment.

    An actor's `model` and `seen_at` come from the caller, read before this transaction.
    Every row of an actor's note names the thread that acted and when. An owner or
    submitter that saved no model keeps the time of every later action too, so the host
    can be asked what that thread ran each time. A row an older build made keeps no time
    and gains none.

    A `source` is the record of a run or a capture, noted under the IDs of whoever made
    it. One of an older build names its thread and its host and no other ID.
    """
    thread, seen, unnamed = "", "[]", False
    if actor is not None:
        provider, ids = actor.provider, sorted(radar.actor_ids(actor))
        thread, seen = actor.thread_id, json.dumps([seen_at] if seen_at > 0 else [])
        unnamed = role in ("owner", "submitter") and model.strip().lower() in (
            "",
            "unknown",
        )
    elif source is not None:
        provider = str(source.get("provider") or source.get("author_provider") or "")
        model = str(source.get("author_model") or "")
        named = {str(source.get(key) or "") for key in ("author_thread", "thread_id")}
        ids = list(source.get("author_ids") or sorted(named - {""}))
    else:
        provider, model, ids = "", "", []
    conn.execute(
        """INSERT INTO work_producers(work_id,thread_id,provider,model,role,actor_thread,seen_json)
           SELECT ?1,value,?2,?3,?4,?5,?6 FROM json_each(?7) WHERE true
           ON CONFLICT(work_id,thread_id,provider,model,role) DO UPDATE
             SET seen_json=json_insert(seen_json,'$[#]',?8)
           WHERE ?9 AND actor_thread=?5 AND seen_json!='[]'
             AND NOT EXISTS(SELECT 1 FROM json_each(seen_json) WHERE value=?8)""",
        (
            wid,
            provider,
            model,
            role,
            thread,
            seen,
            json.dumps(ids or [""]),
            seen_at,
            unnamed and seen_at > 0,
        ),
    )


def note_evidence_producer(
    config: paths.HarnessPaths,
    ws: Path,
    wid: str,
    source: Mapping[str, Any],
    *,
    role: str = "verifier",
) -> None:
    """Note the party behind a piece of evidence that the item rests on."""
    with open_db(config, ws, write=True) as db:
        item = db.execute(
            "SELECT id FROM work_items WHERE id=? OR colophon_key=? LIMIT 1",
            (wid, wid.upper()),
        ).fetchone()
        if item is None:
            raise HarnessError("work_item_not_found")
        _note_producer(db, item["id"], role, source=source)
        if db.execute("SELECT changes()").fetchone()[0]:
            _take_certificates(
                db, {item["id"]: f"another party of it ({role})"}, int(time.time())
            )


def producer_history(
    config: paths.HarnessPaths, ws: Path, wid: str, generation: int
) -> list[sqlite3.Row]:
    """Everyone recorded on the item, for evidence of this contract generation.

    It is the item's parties (`_item_parties`), whatever build wrote them. An item from
    before producers were recorded has its stored owner, its contract authors and what
    its store says about them. Whether that is enough to show anyone independent of
    it is `receipts.item_producers`' answer, not a refusal here.
    """
    with open_db(config, ws) as conn:
        if conn is None:
            raise HarnessError("work_provenance_incomplete")
        conn.execute("BEGIN")
        item = conn.execute(
            "SELECT active_contract_gen FROM work_items WHERE id=?", (wid,)
        ).fetchone()
        if item is None or int(item["active_contract_gen"]) != generation:
            raise HarnessError("work_contract_changed")
        return _item_parties(conn, wid)


# harness: commands-about ticket
def _ticket_exists_now(
    row: sqlite3.Row,
    ticket: str,
    *,
    owned: bool,
    project_source: str,
    connected: bool,
) -> dict[str, Any]:
    """What a repeated start returns when it was given nothing and its item got its ticket a moment ago.

    Nothing was written, so nothing says that work was started. An item that another thread has taken over
    is not this caller's to go on with: the result is not ``ok`` and names the command that takes it back.
    """
    item = _row_to_item(row)
    said = (
        f"This work was already started as {item['id']}, and its ticket exists now: {ticket}. "
        "This start changed nothing."
    )
    if not owned:
        said += (
            " Another thread has taken the item over. To take it back: "
            f"harness work start --ticket {ticket}"
        )
    return {
        "ok": owned,
        "item": item,
        "project_key": item["project_key"],
        "project_source": project_source,
        "colophon_connected": connected,
        "warning": said,
        "resumed": True,
        "not_started": {
            "reason": "ticket_exists" if owned else "taken_over",
            "ticket": ticket,
        },
        "field_check": {"state": "not_needed"},
        "create_failure": None,
        "ticket_warnings": [],
        "radar_collisions": [],
    }


# --- The ticket knows which item has its contract (`ticket_marks`) ---


def _own_item(conn: sqlite3.Connection | None, ticket: str) -> dict[str, Any]:
    """This store's item for a ticket, with everybody who has ever owned it here (`owners`), or nothing."""
    if conn is None or not ticket:
        return {}
    row = conn.execute(
        "SELECT * FROM work_items WHERE id=?1 OR colophon_key=?1 LIMIT 1", (ticket,)
    ).fetchone()
    if row is None:
        return {}
    # A store that only an older version has written has no such table.
    noted = conn.execute("PRAGMA table_info(work_producers)").fetchall()
    rows = (
        conn.execute(
            "SELECT thread_id FROM work_producers WHERE work_id=? AND role='owner'",
            (row["id"],),
        )
        if noted
        else ()
    )
    owners = {str(row["thread_id"]), *(str(one[0]) for one in rows)}
    return _row_to_item(row) | {"owners": owners}


def _worker_ref(actor: radar.Actor) -> dict[str, str] | None:
    """The caller as the one who works on a ticket.

    Colophon's client refuses the number of a delegated T3 thread. That one is the session of its program instead.
    """
    ref = _conversation_ref(actor)
    if ref and ref["kind"] == "t3":
        return ref
    if actor.provider not in ("codex", "claude", "antigravity"):
        return None
    here = threads.machine()
    sessions = sorted(_ids_of(actor) - {actor.thread_id}) or [actor.thread_id]
    ref = {"kind": "native", "provider": actor.provider, "session_id": sessions[0]}
    ref |= {"device": here} if here else {}
    return ref if colophon_tickets.takes_conversation(ref) else None


def _is_own_lead(held: Mapping[str, str], actor: radar.Actor) -> bool:
    """Whether T3 says that the thread that holds a ticket has given the caller its work. If it can't be asked, no."""
    if not actor.steerable or held["kind"] != "t3":
        return False
    from harness_core import move

    try:
        lead = move.lead_of(actor.thread_id)
    except HarnessError, OSError, sqlite3.Error, LookupError, TypeError, ValueError:
        return False
    # The ticket can still name the place that its lead has moved away from.
    places = lead and [lead["first"], [lead["environment"], lead["thread"]]]
    return list(ticket_marks.address(held)) in (places or [])


# harness: commands-about ticket
def _may_start(
    config: paths.HarnessPaths,
    ticket: str,
    own: Mapping[str, Any],
    actor: radar.Actor,
    issue: Mapping[str, Any],
    status: colophon_tickets.ColophonStatus,
    older: ticket_marks.MoreComments | None,
    take_over: bool,
    ts: int,
) -> tuple[dict[str, str], str]:
    """The items this one goes on instead of, and what to say. Refuses to start beside somebody else's work.

    `own` is this store's item for the ticket. Who takes that one over does it here, as ever. Nothing speaks against going
    on with what one's own lead works on, only against leaving a contract behind.
    """
    against: list[tuple[str, str]] = []
    from_lead = ""
    others: dict[str, str] = {}
    warning = ""
    try:
        mark = str(own.get("ticket_mark", ""))
        others = ticket_marks.elsewhere(issue, ticket, mark, status, older)
    except HarnessError as exc:
        warning = (
            f"The comments of {ticket} could not be read to the end, so nobody can say whether another item has its"
            " contract."
        )
        if take_over:
            raise LocalRefusal(exc.code, f"{warning} Nothing was changed.") from None
        warning += " The close looks again."
    if others:
        named = ticket_marks.named(config.state, others)
        said = f"{ticket} already has a contract: {named}. A second item would close the ticket without it."
        against.append(("work_contract_elsewhere", said))
    held = ticket_marks.holder(issue)
    if held and not ticket_marks.is_one_of(held, _ids_of(actor)):
        # Whoever has owned this store's item gives it up here, as ever. The number of a machine alone doesn't say that,
        # as a machine without T3 has none.
        machine, number = ticket_marks.address(held)
        here = machine in ("", threads.machine()) and number in own.get("owners", ())
        if not here and (who := ticket_marks.who(config.state, held, ts)):
            if _is_own_lead(held, actor):
                from_lead = (
                    f"{who} works on {ticket}, and has given this thread its work."
                )
            else:
                against.append(("work_ticket_held", f"{who} works on {ticket}."))
    if not own.get("colophon_key") and issue.get("status_category") == "done":
        against.append(("work_ticket_done", f"{ticket} is done."))
    if against and not take_over:
        every = [said for _, said in against] + ([from_lead] if from_lead else [])
        raise LocalRefusal(
            against[0][0],
            " ".join(said[0].upper() + said[1:] for said in every)
            + " Go on there, or write to whoever has it. If that work is given up or finished, take the ticket over:"
            f" `harness work start --ticket {ticket} --take-over`. Nothing was started.",
        )
    if from_lead and not take_over:
        said = from_lead[0].upper() + from_lead[1:]
        warning = f"{said} So {ticket} goes on here. {warning}".strip()
    return others, warning


def _take_over_unread() -> LocalRefusal:
    return LocalRefusal(
        "work_take_over_unread",
        "To take a contract over, its ticket has to be read: name it with --ticket, while Colophon can be reached."
        " Nothing was changed.",
    )


def _say_holder(
    ticket: str,
    held: Mapping[str, str] | str,
    version: object,
    ruleset: leak.Ruleset | None,
    colophon_bin: str | None,
) -> dict[str, str] | None:
    """Write who works on a ticket, or `clear` it, for the version that was read. The answer is the failure, if any."""
    try:
        colophon_tickets.edit_issue(
            ticket,
            working_in=held,
            if_version=version if type(version) is int and version > 0 else None,
            ruleset=ruleset,
            binary=colophon_bin,
        )
    except HarnessError as exc:
        failure = _ticket_failure("issue_holder", exc, ruleset, ticket=ticket)
        changed = f"{ticket} changed since you read it (version "
        faster = isinstance(exc, colophon_tickets.TicketCallError)
        if faster and exc.reason.startswith(changed):
            failure["code"] = _FASTER
        return failure
    return None


_FASTER: Final = "work_ticket_changed"


def _enter(
    config: paths.HarnessPaths,
    ticket: str,
    own: Mapping[str, Any],
    actor: radar.Actor,
    issue: Mapping[str, Any],
    status: colophon_tickets.ColophonStatus,
    older: ticket_marks.MoreComments | None,
    take_over: bool,
    ruleset: leak.Ruleset | None,
    colophon_bin: str | None,
    ts: int,
) -> tuple[dict[str, str], str, list[dict[str, str]]]:
    """Look whether this start may go on, and say on the ticket who works on it now. All of it before anything is saved.

    Of two starts at the same moment one is faster. The other one reads the ticket again, and finds it held.
    """
    ref = _worker_ref(actor)
    failure: dict[str, str] | None = None
    for last in (False, True):
        replaces, warning = _may_start(
            config, ticket, own, actor, issue, status, older, take_over, ts
        )
        if ref is None or ticket_marks.is_one_of(
            ticket_marks.holder(issue), _ids_of(actor)
        ):
            return replaces, warning, []
        failure = _say_holder(ticket, ref, issue.get("version"), ruleset, colophon_bin)
        if failure is None or failure["code"] != _FASTER or last:
            break
        try:
            read = colophon_tickets.view_issue(ticket, binary=colophon_bin)
        except HarnessError:
            break
        issue = read if read is not None else issue
    return replaces, warning, [failure] if failure else []


def _leave(
    ticket: str,
    ids: Collection[str],
    held: Mapping[str, str] | None,
    ruleset: leak.Ruleset | None,
    colophon_bin: str | None,
) -> list[dict[str, str]]:
    """After a close: nobody works on the ticket any more, if it was the item's own thread. The answer is a failure.

    `held` is what the close has read of it, or None. It is read again before it is cleared, as the close changed it.
    """
    if held is not None and not ticket_marks.is_one_of(held, ids):
        return []
    try:
        issue = colophon_tickets.view_issue(ticket, binary=colophon_bin) or {}
    except HarnessError as exc:
        return [_ticket_failure("issue_view", exc, ruleset, ticket=ticket)]
    if not ticket_marks.is_one_of(ticket_marks.holder(issue), ids):
        return []
    failure = _say_holder(ticket, "clear", issue.get("version"), ruleset, colophon_bin)
    return [failure] if failure else []


def _queue_marks(
    conn: sqlite3.Connection,
    ts: int,
    *,
    work_id: str = "",
    again: bool = False,
    replaces: Iterable[str] = (),
    limit: int = 1,
) -> None:
    """Queue a mark for each item whose ticket doesn't know of its contract, in two statements for any number of them.

    It waits as an ordinary comment, which every version can send, before everything else that waits: nothing in the
    queue has to come first, and a close behind it needs it. Only the create of its ticket goes before. `again` is for
    one item that has said it before, or has no contract and takes one over. A closed item says only what it
    takes over. Nobody works on its own contract, and it is said when the item is opened again.
    """
    waits = """ AND json_valid(pending_sync_json) AND (colophon_key!='' OR EXISTS (
        SELECT 1 FROM json_each(CASE WHEN json_valid(pending_sync_json) THEN pending_sync_json ELSE '[]' END) j
         WHERE j.value->>'op' IN ('create','create_v2')))"""
    new = "ticket_mark='' AND active_contract_gen>0"
    # As `work_active_summary` has it, so that closed items are never read.
    is_open = "status NOT IN ('done', 'landed', 'closed_unverified')"
    if work_id:
        asked = f"SELECT * FROM work_items WHERE id=? AND (? OR {is_open}) AND (? OR ({new})){waits}"
        rows = conn.execute(asked, (work_id, bool(replaces), again)).fetchall()
    else:
        asked = (
            f"SELECT * FROM work_items WHERE {is_open} AND {new}{waits}"
            " ORDER BY updated_at DESC, id DESC LIMIT ?"
        )
        rows = conn.execute(asked, (limit,)).fetchall()
    queued: dict[str, tuple[str, str]] = {}
    for row in rows:
        number = str(row["ticket_mark"]) or secrets.token_hex(6)
        waiting = _stored_ops(row)
        # One that was never sent says less than the new one. What it took over is still to be said.
        others = {*replaces}
        for op in waiting:
            others |= set(op.get("replaces", ())) if op.get("mark") else set()
        rest = [op for op in waiting if not op.get("mark")]
        behind = [at for at, op in enumerate(rest, 1) if op.get("op") in _CREATE_OPS]
        mark = {
            # An item can say it again in the same second, once its ticket was closed and opened again.
            "op_id": _idempotency_key(
                f"op-mark:{number}:{row['version']}:{ts}:{','.join(sorted(others))}"
            ),
            "op": "comment",
            "colophon_workspace_id": str(row["colophon_workspace_id"]),
            "body": ticket_marks.takes_over(number, others)
            if others
            else ticket_marks.has(number),
            "ts": ts,
            "mark": number,
            "replaces": sorted(others),
        }
        rest.insert(max(behind, default=0), mark)
        queued[row["id"]] = number, _ops_json(rest)
    if queued:
        conn.execute(
            """UPDATE work_items AS w SET ticket_mark=j.value->>0, pending_sync_json=j.value->>1, synced=0,
                 version=version+1
               FROM json_each(?) j WHERE w.id=j.key""",
            (json.dumps(queued),),
        )


def _leave_mark(
    config: paths.HarnessPaths,
    ws: Path,
    work_id: str,
    ts: int,
    *,
    again: bool = False,
    replaces: Iterable[str] = (),
    ruleset: leak.Ruleset | None,
    colophon_bin: str | None,
) -> str:
    """Say on its ticket that this item has the contract. The answer is `left`, `waiting`, or empty: nothing to say.

    What can't be said now waits in the item's queue, and `harness work sync` says it. One that waited goes out here too,
    whatever else still waits.
    """
    with open_db(config, ws, write=True) as conn:
        _queue_marks(conn, ts, work_id=work_id, again=again, replaces=replaces)
        row = conn.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
    op = next(
        (one for one in (_stored_ops(row) if row else []) if one.get("mark")), None
    )
    if op is None:
        return ""
    ticket, bound = str(row["colophon_key"]), str(row["colophon_workspace_id"])
    if not ticket:
        return "waiting"
    status = colophon_tickets.whoami(binary=colophon_bin)
    if not (status.authenticated and status.tickets_enabled) or (
        bound and bound != status.workspace_id
    ):
        return "waiting"
    try:
        # The key that `harness work sync` would use, so that it is one comment whoever sends it.
        colophon_tickets.comment_issue(
            ticket,
            op["body"],
            idempotency_key=_idempotency_key(f"sync-comment:{ticket}:{op['op_id']}"),
            ruleset=ruleset,
            binary=colophon_bin,
        )
    except HarnessError:
        return "waiting"
    with open_db(config, ws, write=True) as conn:
        _drop_op(conn, work_id, op)
    return "left"


# harness: commands-about ticket
def _not_said_yet(ticket: str, take_over: bool) -> str:
    what = (
        "that this item goes on instead of the other one, so a close is still refused"
        if take_over
        else "that this item has its contract"
    )
    return f"{ticket} does not say yet {what}. `harness work sync` says it."


def look_at_ticket(
    item: Mapping[str, Any],
    older: ticket_marks.MoreComments | None,
    colophon_bin: str | None = None,
) -> ticket_marks.Look:
    return ticket_marks.look(
        item["colophon_key"],
        item["ticket_mark"],
        item["colophon_workspace_id"],
        older=older,
        binary=colophon_bin,
    )


def look_for(
    config: paths.HarnessPaths,
    ws: Path,
    work_id: str,
    older: ticket_marks.MoreComments | None,
) -> tuple[dict[str, Any], ticket_marks.Look | None]:
    """The item that a landing is about, and what its ticket says of contracts."""
    with open_db(config, ws) as conn:
        row = (
            conn
            and conn.execute(
                "SELECT * FROM work_items WHERE id=?", (work_id,)
            ).fetchone()
        )
    item = _row_to_item(row) if row else {"colophon_key": ""}
    return item, look_at_ticket(item, older) if item["colophon_key"] else None


# harness: commands-about ticket
def hold_for_ticket(
    config: paths.HarnessPaths,
    decision: dict[str, Any],
    item: Mapping[str, Any],
    looked: ticket_marks.Look | None,
) -> list[str]:
    """Refuse a decision, in place, where another item has the contract of its ticket. The answer is the code for it.

    Where the ticket can't be reached, a close goes on as ever and is not certified. Its message waits then, and
    whoever sends it looks before (`_freeze`).
    """
    ticket = item["colophon_key"]
    if looked is None:
        return []
    if looked.unreached:
        without_certification(
            decision,
            [
                f"contracts_not_looked_for: {ticket} could not be reached ({looked.unreached}), so nobody could look"
                " whether another item has its contract. `harness work sync` looks before it sends this close."
            ],
        )
        return []
    if looked.unread:
        code = "ticket_comments_unread"
        said = (
            f"the comments of {ticket} could not be read to the end, so nobody can say whether another item has its"
            " contract. Run this again."
        )
    elif looked.others:
        code = "contract_elsewhere"
        said = (
            f"{ticket} has a contract that this item doesn't have: {ticket_marks.named(config.state, looked.others)}."
            " Close the ticket there. If that work is given up, take it over:"
            f" `harness work start --ticket {ticket} --take-over`."
        )
    else:
        return []
    decision["ok"] = False
    decision["reasons"].append(f"{code}: {said}")
    without_certification(decision, [code])
    return [code]


def _nobody_elses(
    op: dict[str, Any],
    issue: Mapping[str, Any] | None,
    ticket: str,
    mine: ticket_marks.Unseen,
    status: colophon_tickets.ColophonStatus,
    older: ticket_marks.MoreComments | None,
) -> None:
    """Send no close for a ticket whose contract another item has."""
    if issue is None:
        raise HarnessError("work_ticket_unreadable")
    mine.held = ticket_marks.holder(issue)
    try:
        others = ticket_marks.elsewhere(issue, ticket, mine.mark, status, older)
    except HarnessError:
        op["state"] = (
            "closed here, nothing sent, its comments could not be read to the end and another item can have its contract"
        )
        raise
    if others:
        op.update(
            needs_decision=True,
            elsewhere=True,
            state="closed here, nothing sent, it has a contract that this item doesn't have: "
            + ticket_marks.named(mine.state, others),
        )
        raise HarnessError("work_contract_elsewhere")


# harness: commands-about ticket
def start_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    title: str = "",
    ticket_key: str = "",
    project_key: str = "",
    raw_files: Sequence[str] = (),
    issue_type: str = "",
    priority: str = "",
    description: str = "",
    parent: str = "",
    assignee: str = "",
    labels: Sequence[str] = (),
    fields: Sequence[tuple[str, str]] = (),
    offline: bool = False,
    take_over: bool = False,
    older: ticket_marks.MoreComments | None = None,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Start a work item by binding an existing Colophon ticket or creating one (with offline fallback).

    Once a create has been sent the work item is saved whatever the answer, because only the item's own
    idempotency key makes a retry safe. Before that (a bad flag, a leak, a missing required field) nothing is saved.

    A start that finds its saved item writes only while that item's create still waits. When the ticket was
    made since, a start that was given something is refused (`work_no_pending_create`), and one that was given
    nothing changes nothing and says so in ``not_started``.

    A ticket whose contract another item has, on this machine or on another one, is refused (`work_contract_elsewhere`):
    this item would close it without that contract. ``take_over`` says that the other work is given up.
    """
    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    clean_ticket = ticket_key.strip().upper()
    clean_title = " ".join(title.split()).strip()
    if not clean_ticket and not clean_title:
        raise HarnessError("work_title_or_ticket_required")
    # With a ticket the ticket decides the project, as in `complete_pending_create`.
    named_project = "" if clean_ticket else _named_project(project_key)

    start_digest, _ = _observe_settings(ws)
    norm_files = work_scope.normalized(ws, raw_files)
    start_heads: work_scope.StartHeads = {}
    start_lines: dict[str, str] = {}
    binding = work_scope.bind(ws, norm_files, starts=start_heads, lines=start_lines)
    repo_name, branch_name = _current_git_context(ws)
    checkout = radar.checkout_label(ws)

    saved_item: dict[str, Any] | None = None
    own: dict[str, Any] = {}
    replaces: dict[str, str] = {}
    with open_db(config, ws, write=False) as ro_conn:
        meta = _read_meta(ro_conn)
        own = _own_item(ro_conn, clean_ticket)
        if ro_conn is not None and not clean_ticket:
            # The same caller starting the same work again finds what its earlier start saved.
            saved_row = _saved_start(ro_conn, actor, clean_title)
            if saved_row is not None:
                candidate = _row_to_item(saved_row)
                if any(
                    queued.get("op") in _CREATE_OPS
                    for queued in cast(list[dict[str, Any]], candidate["pending_sync"])
                ):
                    saved_item = candidate
    saved_proj = meta.get("project_key", "")
    saved_col_ws = meta.get("colophon_workspace_id", "")

    status = (
        colophon_tickets.ColophonStatus(False, False, False, reason="offline requested")
        if offline
        else colophon_tickets.whoami(binary=colophon_bin)
    )
    online = status.authenticated and status.tickets_enabled
    item_col_ws = status.workspace_id.strip() if online else saved_col_ws
    ticket_warnings: list[dict[str, str]] = []
    resolved_proj, proj_source = colophon_tickets.discover_project(
        ws, explicit=project_key, saved=saved_proj
    )
    if not resolved_proj and online and not clean_ticket:
        # The list only serves to match a project to the folder's name, so a known key never costs this call.
        projects: list[dict[str, str]] = []
        try:
            projects = colophon_tickets.list_projects(binary=colophon_bin)
        except colophon_tickets.TicketCallError as exc:
            ticket_warnings.append(_ticket_failure("project_list", exc, ruleset))
        resolved_proj, proj_source = colophon_tickets.discover_project(
            ws, explicit=project_key, saved=saved_proj, projects=projects
        )

    colophon_key = clean_ticket
    synced = False
    pending_sync: list[dict[str, Any]] = []
    remote_status = "in_progress"
    warning = ""
    local_id = ""
    create_failure: dict[str, Any] | None = None
    interrupted: BaseException | None = None
    # What the pre-check of required fields did, so a check that did not run is never silent.
    field_check: dict[str, str] = {"state": "not_needed"}
    # Defaults that are saved for the project and that this start's create does not get: said, never silent.
    defaults_not_applied: dict[str, str] = {}
    # What this start gives to a create that is already waiting: fields, a description, a project.
    resumed_fields: colophon_tickets.CreateFields | None = None
    resumed_description = ""
    resumed_project = ""
    # Whether any of that changes the create, and whether this start was given anything at all (files too).
    changes_create = False
    gives_something = False

    viewed: dict[str, Any] | None = None
    if clean_ticket:
        if not resolved_proj and "-" in clean_ticket:
            resolved_proj = clean_ticket.split("-", 1)[0]
        if online:
            try:
                viewed = colophon_tickets.view_issue(clean_ticket, binary=colophon_bin)
            except colophon_tickets.TicketCallError as exc:
                ticket_warnings.append(
                    _ticket_failure("issue_view", exc, ruleset, ticket=clean_ticket)
                )
            if viewed is not None:
                clean_title = clean_title or str(viewed.get("summary", clean_ticket))
                remote_status = str(viewed.get("status", "in_progress"))
                resolved_proj = str(viewed.get("project", resolved_proj))
                synced = True
                bound = str(own.get("colophon_workspace_id") or "")
                # An item of another ticket workspace is refused below, where it is written.
                if not bound or bound == item_col_ws:
                    replaces, warning, failed = _enter(
                        config,
                        clean_ticket,
                        own,
                        actor,
                        viewed,
                        status,
                        older,
                        take_over,
                        ruleset,
                        colophon_bin,
                        ts,
                    )
                    ticket_warnings += failed
            else:
                clean_title = clean_title or clean_ticket
                warning = f"Could not fetch {clean_ticket} from Colophon; bound locally for later sync."
        else:
            clean_title = clean_title or clean_ticket
            # Offline bind has no outbound create/comment mutation yet; mark synced=True with empty queue
            # so empty-queue bound items never starve real outbound ops in `sync_work`!
            synced = True
            warning = (
                f"Colophon unavailable ({status.reason}); bound {clean_ticket} locally."
            )
    else:
        # Creating a new ticket: always leak-scan outbound title/description even in offline mode.
        colophon_tickets.ensure_no_leaks(
            [("summary", clean_title), ("description", description)],
            ruleset=ruleset,
        )
        explicit = colophon_tickets.create_fields(
            issue_type=issue_type,
            priority=priority,
            parent=parent,
            assignee=assignee,
            labels=labels,
            fields=fields,
        )
        _screen_create_fields(explicit, ruleset)
        item_proj = str(saved_item["project_key"]).upper() if saved_item else ""
        if resolved_proj and item_proj and resolved_proj != item_proj:
            saved_item = None  # the same title in another project is other work
        # A flag wins over the project's saved default; the result is written into the operation, so a build
        # that does not read defaults can never send this create without them.
        # The defaults are the ones of the ticket workspace this start knows: the one signed in, or offline
        # the one the store is bound to.
        create = explicit.over(_create_defaults(meta, resolved_proj, item_col_ws))
        defaults_not_applied = _defaults_not_applied(meta, resolved_proj, item_col_ws)
        sending = online and bool(resolved_proj) and saved_item is None
        local_id = (
            str(saved_item["id"])
            if saved_item is not None
            else _slug_local_id(clean_title, ts, thread_id=actor.thread_id)
        )
        op: dict[str, Any] = {
            "op_id": _idempotency_key(
                f"op-create:{resolved_proj}:{clean_title}:{actor.thread_id}:{ts}"
            ),
            "op": "create",
            "project_key": resolved_proj,
            "colophon_workspace_id": item_col_ws,
            "summary": clean_title,
            "issue_type": "",
            "priority": "",
            "description": description,
            "ts": ts,
        }
        created_in = _conversation_ref(actor) if sending else None
        if created_in:
            # Kept with the operation so a replay sends the same request the online attempt sent.
            op["created_in"] = created_in
        if sending:
            # Nothing is saved until Colophon has answered, so a start whose process ends first leaves no
            # item and no operation to resume. Its key is therefore one a repeated start arrives at again:
            # the project, the title and the minute, which is the key the installed build sends. Within
            # the minute Colophon answers the repeat with the first ticket. Kept with the operation, so
            # every replay sends under it too.
            op["idempotency_key"] = _idempotency_key(
                f"create:{resolved_proj}:{clean_title}:{ts // 60}"
            )
        _set_create_fields(op, create)
        if saved_item is not None:
            # Nothing is sent from here: the saved create has its own key, and only `work sync` replays it.
            if explicit != colophon_tickets.CreateFields():
                resumed_fields = explicit
            resumed_description = description if description.strip() else ""
            # Only a project that was named. One found for the folder is found again when the create is sent.
            resumed_project = _given_project(saved_item, named_project)
            changes_create = bool(
                resumed_fields is not None or resumed_description or resumed_project
            )
            gives_something = changes_create or bool(norm_files)
            warning = (
                f"This work was already started as {local_id} and is waiting for its ticket; no second "
                "work item was made. "
                + (
                    "Its pending create now carries what was given here. "
                    if changes_create
                    else ""
                )
                + f"Next: `harness work sync`. To add fields: harness work start --work {local_id} <flags>. "
                "For separate work, start it under a different title."
            )
        elif sending:
            requirements = _read_requirements(
                resolved_proj, status.binary, ruleset, ticket_warnings
            )
            lacking = (
                requirements.missing(create, has_description=bool(description.strip()))
                if requirements is not None
                else None
            )
            if not status.binary:
                field_check = {
                    "state": "skipped",
                    "reason": "no ticket CLI answered sign-in",
                }
            elif requirements is None:
                field_check = {
                    "state": "unreadable",
                    "reason": ticket_warnings[-1]["code"],
                }
            elif lacking is None:
                field_check = {
                    "state": "skipped",
                    "reason": "the issue type is not in the project's configuration",
                }
            else:
                field_check = {"state": "checked"}
            if requirements is not None and lacking:
                kind = requirements.type_named(create.issue_type)
                raise colophon_tickets.TicketCallError(
                    "work_fields_required",
                    colophon_tickets.ticket_reason(
                        f"{kind.name if kind else 'this type'} in {resolved_proj} needs "
                        + ", ".join(lacking),
                        ruleset,
                    ),
                    [
                        "Nothing was sent or saved. Run the command again with:",
                        *[
                            _supply_hint(name, resolved_proj, requirements, ruleset)
                            for name in lacking
                        ],
                    ],
                )
            try:
                created = _send_create(
                    op,
                    local_id,
                    clean_title,
                    meta,
                    resolved_proj,
                    item_col_ws,
                    ruleset=ruleset,
                    colophon_bin=colophon_bin,
                )
                colophon_key = str(created["key"]).upper()
                synced = True
                if ref := _worker_ref(actor):
                    failure = _say_holder(
                        colophon_key,
                        ref,
                        created.get("version"),
                        ruleset,
                        colophon_bin,
                    )
                    ticket_warnings += [failure] if failure else []
            except HarnessError as exc:
                if _create_never_sent(exc.code):
                    raise
                refused = _ticket_failure("create", exc, ruleset)["reason"]
                if colophon_tickets.key_was_reused(refused):
                    # Another start of this title in this project and minute reached Colophon first, and
                    # this one is a different request (another owner, or other flags). Colophon stores
                    # nothing for a refused write, so this start made no ticket and there is nothing to
                    # keep: it ends as it does on the installed build, and says what the other one made.
                    raise colophon_tickets.TicketCallError(
                        exc.code,
                        refused,
                        [
                            "Nothing was created or saved by this start. Another start of this title in "
                            f"{resolved_proj} within the same minute reached Colophon first and has "
                            "the ticket.",
                            "If it is the same work, bind that ticket: harness work start --ticket <KEY>",
                            "If it is separate work, run this start again in a minute.",
                        ],
                    ) from None
                # The request may have reached Colophon. Keep the item with its key, so the only way to
                # try again is a replay of the same request, never a second create under a new key.
                op["attempted_at"] = ts
                pending_sync.append(op)
                if exc.code == "colophon_create_failed":
                    failure = _ticket_failure("create", exc, ruleset)
                    create_failure = {
                        "code": exc.code,
                        "reason": failure["reason"],
                        "hints": _create_failure_hints(
                            exc.code,
                            failure["reason"],
                            work_id=local_id,
                            project=resolved_proj,
                            requirements=requirements,
                            ruleset=ruleset,
                        ),
                    }
                else:
                    warning = (
                        f"The create ended without a ticket key ({exc.code}); the ticket may already "
                        "exist. The work item is saved as pending and `harness work sync` settles it "
                        "with the same key."
                    )
            except BaseException as stop:
                # An interrupt, or a failure that is not the harness's own error: Colophon may already hold
                # the request. Keep the item, then let it through.
                op["attempted_at"] = ts
                pending_sync.append(op)
                interrupted = stop
        else:
            reason = (
                status.reason
                if not online
                else "the Colophon project list could not be read"
                if ticket_warnings
                else "no Colophon project key configured (.harness.toml or --project)"
            )
            warning = f"Created local work item (pending Colophon sync: {reason})."
            pending_sync.append(op)

    if take_over and viewed is None:
        raise _take_over_unread()
    work_id = colophon_key or local_id
    model = _author_model()
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        existing = conn.execute(
            "SELECT * FROM work_items WHERE id = ? OR (colophon_key != '' AND colophon_key = ?) LIMIT 1",
            (work_id, colophon_key),
        ).fetchone()
        again = existing is not None and existing["status"] in _TERMINAL_STATUSES
        live_pending: list[dict[str, Any]] = []
        queued: dict[str, Any] | None = None
        if saved_item is not None and existing is not None:
            live_pending = _stored_ops(existing)
            queued = next((q for q in live_pending if q.get("op") in _CREATE_OPS), None)
            if queued is None:
                # Its create went out since this start read it. Nothing below may run: it would write over
                # an item that has a ticket by now and may be another thread's.
                ticket = str(existing["colophon_key"])
                if gives_something or not ticket:
                    # What was given has nowhere to go. It is refused, not dropped.
                    raise HarnessError(
                        "work_no_pending_create",
                        detail={
                            "work_id": work_id,
                            **({"ticket": ticket} if ticket else {}),
                        },
                    )
                return _ticket_exists_now(
                    existing,
                    ticket,
                    owned=_caller_owns(conn, work_id, actor),
                    project_source=proj_source,
                    connected=online,
                )
        if item_col_ws:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('colophon_workspace_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=CASE WHEN meta.value='' THEN excluded.value ELSE meta.value END",
                (item_col_ws,),
            )
        if existing is not None:
            work_id = str(existing["id"])
            existing_ws = (
                str(existing["colophon_workspace_id"]).strip()
                if "colophon_workspace_id" in existing.keys()
                else ""
            )
            if existing_ws and item_col_ws and existing_ws != item_col_ws:
                raise HarnessError(
                    "colophon_workspace_mismatch",
                    detail={
                        "work_id": work_id,
                        "expected_workspace_id": existing_ws,
                        "authenticated_workspace_id": item_col_ws,
                    },
                )
            # Starting an item again is let through for a thread that has an ID. When that thread is not an
            # owner it takes the item over; the record is written before the owner below is replaced.
            taken_over = _record_other_thread(
                conn,
                work_id,
                actor,
                "start --ticket" if clean_ticket else "start",
                False,
                ts,
            )
            old_files = json.loads(str(existing["files_json"]))
            merged_files = sorted(
                set(
                    [str(f) for f in cast(list[Any], old_files)]
                    if isinstance(old_files, list)
                    else []
                )
                | set(norm_files)
            )
            # An owner that gives an item up stays one of its parties, and so does the
            # host an owner moves away from. Where only the item's own row names them
            # (`_item_parties` reads them from there), that row is about to be written
            # over, so they are kept as a producer first.
            conn.execute(
                """INSERT INTO work_producers(work_id,thread_id,provider,model,role,actor_thread,seen_json)
                   SELECT w.id, w.thread_id, w.provider, '', 'owner', '', '[]' FROM work_items w
                   WHERE w.id=?1 AND trim(w.thread_id, ' ' || char(9, 10, 13)) != ''
                     AND (w.thread_id != ?2 OR w.provider != ?3)
                     AND NOT EXISTS (SELECT 1 FROM work_producers kept WHERE kept.work_id=w.id
                                     AND kept.role='owner' AND kept.thread_id=w.thread_id
                                     AND kept.provider=w.provider)""",
                (work_id, actor.thread_id, actor.provider),
            )
            bound = work_scope.extend(existing["scope_json"], binding)
            if again:
                bound = work_scope.without_commits(bound)
            conn.execute(
                """UPDATE work_items
                   SET title=?, status='in_progress', certified=0, thread_id=?, provider=?,
                       checkout=?, branch=?, repo=?, files_json=?, scope_json=?,
                       landed_on_json=CASE WHEN ? THEN '{}' ELSE landed_on_json END,
                       landed_sha=CASE WHEN ? THEN '' ELSE landed_sha END,
                       colophon_workspace_id=CASE WHEN colophon_workspace_id='' THEN ? ELSE colophon_workspace_id END,
                       synced=CASE WHEN ? = 1 AND pending_sync_json = '[]' THEN 1 ELSE synced END,
                       version=version + 1,
                       updated_at=?
                   WHERE id=?""",
                (
                    clean_title or str(existing["title"]),
                    actor.thread_id,
                    actor.provider,
                    checkout,
                    branch_name,
                    repo_name,
                    json.dumps(merged_files),
                    bound,
                    again,
                    again,
                    item_col_ws,
                    1 if synced else 0,
                    ts,
                    work_id,
                ),
            )
            if taken_over:
                # After the owner is replaced, so every owner row there is by now is seen, whoever wrote it.
                _move_ownership(conn, work_id, actor, ts)
            if queued is not None and changes_create:
                # Read again: another command can have given the item a project since.
                resumed_project = _given_project(existing, resumed_project)
                _change_stored_create(
                    queued,
                    (resumed_fields or colophon_tickets.CreateFields()).over(
                        _op_create_fields(queued)
                    ),
                    description=resumed_description,
                    project=resumed_project,
                )
                conn.execute(
                    "UPDATE work_items SET pending_sync_json=?, synced=0, "
                    "project_key=CASE WHEN project_key='' THEN ? ELSE project_key END WHERE id=?",
                    (_ops_json(live_pending), resumed_project, work_id),
                )
        else:
            if saved_item is not None:
                # The saved item this start meant to continue is gone; never invent one without its create.
                raise HarnessError("work_item_not_found")
            conn.execute(
                """INSERT INTO work_items(
                     id, colophon_key, colophon_workspace_id, project_key, title, status, thread_id, provider,
                     checkout, branch, repo, files_json, scope_json, synced, pending_sync_json,
                     created_at, updated_at, verify_start_digest
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    work_id,
                    colophon_key,
                    item_col_ws,
                    resolved_proj,
                    clean_title,
                    remote_status or "in_progress",
                    actor.thread_id,
                    actor.provider,
                    checkout,
                    branch_name,
                    repo_name,
                    json.dumps(norm_files),
                    json.dumps(binding),
                    1 if synced else 0,
                    _ops_json(pending_sync),
                    ts,
                    ts,
                    start_digest,
                ),
            )
        _note_producer(conn, work_id, "owner", actor=actor, model=model, seen_at=ts)
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at, producers_recorded) VALUES(?, ?, ?, ?, ?,1)",
            (
                work_id,
                "start",
                f"Started {work_id} on {checkout} ({branch_name or 'no-branch'})",
                json.dumps(
                    {
                        "synced": synced,
                        "project_source": proj_source,
                        **(
                            {"heads": start_heads, "lines": start_lines}
                            if existing is None or again
                            else {}
                        ),
                        # What was said before of where its work is ends with this (`_said`).
                        **({"opened_again": True} if again else {}),
                    }
                ),
                ts,
            ),
        )
        row = conn.execute(
            "SELECT * FROM work_items WHERE id = ?", (work_id,)
        ).fetchone()
        assert row is not None
        item = _row_to_item(row)
    if interrupted is not None:
        # The command ends with the interrupt or the error and returns nothing, so this line is the only
        # place the caller learns that the item is kept and that a later sync sends its create.
        print(
            f"warning work_item_saved_before_stop id={work_id}: its create may have reached Colophon. "
            "`harness work sync` settles it under the same key.",
            file=sys.stderr,
        )
        raise interrupted

    # An item that is opened again had ended its mark with its close. One that only took a contract over has none to say.
    if replaces or item["active_contract_gen"] or item["ticket_mark"]:
        left = _leave_mark(
            config,
            ws,
            work_id,
            ts,
            again=bool(replaces) or (again and item["active_contract_gen"] > 0),
            replaces=replaces,
            ruleset=ruleset,
            colophon_bin=colophon_bin,
        )
        if left == "waiting" and colophon_key:
            warning = f"{warning} {_not_said_yet(colophon_key, bool(replaces))}".strip()
    collisions: list[dict[str, Any]] = []
    if norm_files:
        _, cols = radar.claim_paths(
            config,
            ws,
            actor,
            norm_files,
            goal=f"work:{work_id} {item['title']}",
            source="manual",
            now=ts,
        )
        collisions = [
            {"path": c.path, "thread_id": c.thread_id, "provider": c.provider}
            for c in cols
        ]

    telemetry.record(
        config,
        ws,
        actor,
        "work_started",
        ok=True,
        meta={
            "work_id": work_id,
            "colophon_key": colophon_key,
            "colophon_synced": synced,
        },
        now=ts,
    )
    return {
        "ok": create_failure is None,
        "item": item,
        "project_key": resolved_proj,
        "project_source": proj_source,
        "colophon_connected": online,
        "warning": warning,
        "resumed": saved_item is not None,
        "field_check": field_check,
        "create_failure": create_failure,
        "ticket_warnings": ticket_warnings,
        "radar_collisions": collisions,
        **(
            {"defaults_not_applied": defaults_not_applied}
            if defaults_not_applied
            else {}
        ),
    }


# harness: commands-about ticket
def complete_pending_create(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str,
    issue_type: str = "",
    priority: str = "",
    parent: str = "",
    assignee: str = "",
    labels: Sequence[str] = (),
    fields: Sequence[tuple[str, str]] = (),
    description: str = "",
    project_key: str = "",
    ticket_key: str = "",
    new_ticket: bool = False,
    take_over: bool = False,
    older: ticket_marks.MoreComments | None = None,
    allow_cross_thread: bool = False,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Change what a work item's pending create will send, bind the item to a ticket that already exists, or
    confirm that a new ticket should be made.

    It never makes a second work item. Adding a type, fields, a parent, an assignee, labels or a description
    rewrites the pending create in place: the operation's id stays, so the idempotency key stays. ``new_ticket``
    is the one deliberate exception: it gives the create a new id, for a create whose old key Colophon may have
    forgotten. ``project_key`` is for an item saved without a project; another one than the item has is refused.
    With ``ticket_key`` the ticket decides the project.

    Like every other item command it acts for the item's owner, under any of its IDs; anyone else passes
    ``allow_cross_thread`` on purpose. The event records who did it either way.
    """
    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    clean_id = work_id.strip()
    explicit = colophon_tickets.create_fields(
        issue_type=issue_type,
        priority=priority,
        parent=parent,
        assignee=assignee,
        labels=labels,
        fields=fields,
    )
    _screen_create_fields(explicit, ruleset)
    colophon_tickets.ensure_no_leaks([("description", description)], ruleset=ruleset)
    new_description = description if description.strip() else ""
    changes = explicit != colophon_tickets.CreateFields() or bool(new_description)
    clean_ticket = ticket_key.strip().upper()
    named_project = "" if clean_ticket else _named_project(project_key)
    if clean_ticket and not colophon_tickets.ISSUE_KEY_RE.fullmatch(clean_ticket):
        raise HarnessError(
            "work_ticket_invalid", detail={"reason": "expected_issue_key"}
        )
    if clean_ticket and (changes or new_ticket):
        # Binding uses the ticket as it is; fields for it are edited in Colophon, not through a create.
        raise HarnessError("work_bind_takes_no_fields")
    if not (clean_ticket or changes or new_ticket or named_project):
        raise HarnessError("work_nothing_to_change")

    with open_db(config, ws, write=False) as ro_conn:
        if ro_conn is None:
            raise HarnessError("work_item_not_found")
        # Checked before anything is read from Colophon, and again inside the write below.
        found = _resolve_active_item(
            ro_conn,
            actor,
            clean_id,
            allow_cross_thread=allow_cross_thread
            or _caller_owns(ro_conn, clean_id, actor),
            closed_items_too=True,
        )
        saved_col_ws = _read_meta(ro_conn).get("colophon_workspace_id", "")
    clean_id = str(found["id"])
    fills_project = bool(_given_project(found, named_project))
    if not (clean_ticket or changes or new_ticket or fills_project):
        raise HarnessError("work_nothing_to_change")

    warning = ""
    replaces: dict[str, str] = {}
    bound_title = ""
    bound_ws = ""
    bound_project = clean_ticket.split("-", 1)[0]
    if clean_ticket:
        # The ticket is read before the write transaction opens: no lock is held across a network call.
        status = colophon_tickets.whoami(binary=colophon_bin)
        if status.authenticated and status.tickets_enabled:
            expected_ws = str(found["colophon_workspace_id"] or saved_col_ws)
            _assert_colophon_workspace_match(
                expected_ws, status.workspace_id, work_id=clean_id
            )
            viewed = colophon_tickets.view_issue(clean_ticket, binary=colophon_bin)
            if viewed is None:
                raise HarnessError("work_ticket_unreadable")
            replaces, warning, failed = _enter(
                config,
                clean_ticket,
                {"ticket_mark": found["ticket_mark"]} if found["ticket_mark"] else {},
                actor,
                viewed,
                status,
                older,
                take_over,
                ruleset,
                colophon_bin,
                ts,
            )
            if failed:
                warning = f"{warning} {clean_ticket} does not say that this thread works on it ({failed[0]['code']}).".strip()
            bound_title = str(viewed.get("summary", ""))
            bound_ws = status.workspace_id.strip()
            bound_project = str(viewed.get("project") or bound_project).upper()
        elif take_over:
            raise _take_over_unread()
        else:
            warning = f"Colophon unavailable ({status.reason}); bound {clean_ticket} without reading it."

    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        owned = _caller_owns(conn, clean_id, actor)
        item = _resolve_active_item(
            conn,
            actor,
            clean_id,
            allow_cross_thread=allow_cross_thread or owned,
            closed_items_too=True,
        )
        if item["colophon_key"]:
            raise HarnessError("work_item_has_ticket")
        stored = conn.execute(
            "SELECT pending_sync_json FROM work_items WHERE id = ?", (clean_id,)
        ).fetchone()
        assert stored is not None
        pending = _stored_ops(stored)
        index = next(
            (i for i, queued in enumerate(pending) if queued.get("op") in _CREATE_OPS),
            -1,
        )
        if index < 0:
            raise HarnessError("work_no_pending_create")
        op = pending[index]
        if clean_ticket:
            taken = conn.execute(
                "SELECT 1 FROM work_items WHERE (id = ? OR colophon_key = ?) AND id != ? LIMIT 1",
                (clean_ticket, clean_ticket, clean_id),
            ).fetchone()
            if taken is not None:
                raise HarnessError("work_ticket_already_bound")
            pending.pop(index)
            conn.execute(
                """UPDATE work_items
                   SET colophon_key=?,
                       project_key=?,
                       colophon_workspace_id=CASE WHEN colophon_workspace_id='' THEN ? ELSE colophon_workspace_id END,
                       pending_sync_json=?, synced=?, version=version + 1, updated_at=?
                   WHERE id=?""",
                (
                    clean_ticket,
                    bound_project,  # the ticket decides the project, so the status refresh finds it
                    bound_ws,
                    _ops_json(pending),
                    0 if pending else 1,
                    ts,
                    clean_id,
                ),
            )
            action = "bound"
        else:
            _pin_op_identity(op)
            filled = _given_project(item, named_project)
            if changes or filled:
                _change_stored_create(
                    op,
                    explicit.over(_op_create_fields(op)),
                    description=new_description,
                    project=filled,
                )
            if new_ticket:
                op["op_id"] = _idempotency_key(
                    f"op-create-again:{clean_id}:{op['op_id']}:{ts}"
                )
                op["ts"] = ts
                op.pop("attempted_at", None)
                op.pop("idempotency_key", None)
            conn.execute(
                "UPDATE work_items SET pending_sync_json=?, synced=0, version=version + 1, updated_at=?, "
                "project_key=CASE WHEN project_key='' THEN ? ELSE project_key END WHERE id=?",
                (_ops_json(pending), ts, filled, clean_id),
            )
            action = "new_key" if new_ticket else "updated"
        _record_other_thread(
            conn, clean_id, actor, "start --work", allow_cross_thread, ts
        )
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) VALUES(?, ?, ?, ?, ?)",
            (
                clean_id,
                "pending_create",
                f"Pending create of {clean_id}: {action}",
                json.dumps(
                    {
                        "action": action,
                        "by": actor.thread_id,
                        "cross_thread": not owned,
                    }
                ),
                ts,
            ),
        )
        saved = conn.execute(
            "SELECT * FROM work_items WHERE id = ?", (clean_id,)
        ).fetchone()
        assert saved is not None
        result_item = _row_to_item(saved)
    if clean_ticket and (
        replaces or result_item["active_contract_gen"] or result_item["ticket_mark"]
    ):
        # A contract from before the item had a ticket is told now that it has one.
        left = _leave_mark(
            config,
            ws,
            clean_id,
            ts,
            again=bool(replaces),
            replaces=replaces,
            ruleset=ruleset,
            colophon_bin=colophon_bin,
        )
        if left == "waiting":
            warning = f"{warning} {_not_said_yet(clean_ticket, bool(replaces))}".strip()
        with open_db(config, ws, write=False) as conn:
            assert conn is not None
            result_item = _row_to_item(
                conn.execute(
                    "SELECT * FROM work_items WHERE id = ?", (clean_id,)
                ).fetchone()
            )

    return {
        "ok": True,
        "action": action,
        "item": result_item,
        "ticket": clean_ticket,
        "ticket_summary": bound_title,
        "warning": warning,
        "next": "" if result_item["synced"] else "harness work sync",
    }


def _who_goes_on(
    config: paths.HarnessPaths,
    items: Iterable[dict[str, Any]],
    actor: radar.Actor,
    workspace: str,
    ruleset: leak.Ruleset | None,
    colophon_bin: str | None,
) -> list[dict[str, str]]:
    """Add to the caller's own items which other thread works on their ticket now. The answer is what could not be read.

    A list of tickets doesn't say that, so each is read by itself, some at the same time.
    """
    ids = _ids_of(actor)
    own: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        here = item["colophon_workspace_id"] in ("", workspace)
        if item["colophon_key"] and item["thread_id"] in ids and here:
            own.setdefault(str(item["colophon_key"]), []).append(item)

    def read(key: str) -> dict[str, Any] | HarnessError:
        try:
            return colophon_tickets.view_issue(key, binary=colophon_bin) or {}
        except HarnessError as exc:
            return exc

    with ThreadPoolExecutor(_VIEWS_AT_ONCE) as pool:
        found = dict(zip(own, pool.map(read, own), strict=True))
    others = {
        key: held
        for key, issue in found.items()
        if not isinstance(issue, HarnessError)
        and (held := ticket_marks.holder(issue))
        and not ticket_marks.is_one_of(held, ids)
    }
    now = time.time()
    said = ticket_marks.open_threads(config.state, now) if others else {}
    for key, held in others.items():
        if who := ticket_marks.named_in(said, held, now):
            for item in own[key]:
                item["goes_on_with"] = who
    return [
        _ticket_failure("issue_view", issue, ruleset, ticket=key)
        for key, issue in found.items()
        if isinstance(issue, HarnessError)
    ]


_VIEWS_AT_ONCE: Final = 6


def status_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    project_key: str = "",
    include_remote: bool = True,
    limit: int = 25,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
) -> dict[str, Any]:
    """Read-only unified status: Colophon connectivity, local active work items, and remote issues."""
    ws = workspace.resolve()
    local_items: list[dict[str, Any]] = []
    closed_unverified: list[dict[str, Any]] = []
    waiting: list[str] = []
    saved_proj = ""
    with open_db(config, ws, write=False) as conn:
        if conn is not None:
            meta = _read_meta(conn)
            saved_proj = meta.get("project_key", "")
            rows = conn.execute(
                "SELECT * FROM work_items WHERE status NOT IN ('done', 'landed', 'closed_unverified') "
                "ORDER BY updated_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            local_items = [_row_to_item(r) for r in rows]
            waiting = waiting_tickets(conn, limit)
            closed_unverified = [
                dict(row)
                for row in conn.execute(
                    """WITH recent AS (
                         SELECT id, updated_at FROM work_items
                         WHERE status='closed_unverified'
                         ORDER BY updated_at DESC, id DESC LIMIT ?
                       ), last_event AS (
                         SELECT e.work_id, MAX(e.id) AS event_id
                         FROM recent r JOIN work_events e ON e.work_id=r.id
                         WHERE e.kind='closed_unverified' GROUP BY e.work_id
                       )
                       SELECT r.id, r.updated_at, COALESCE(json_extract(e.meta_json, '$.unverified_reason'), '') AS reason
                         FROM recent r
                         LEFT JOIN last_event x ON x.work_id=r.id
                         LEFT JOIN work_events e ON e.id=x.event_id
                         ORDER BY r.updated_at DESC, r.id DESC""",
                    (limit,),
                )
            ]

    folder, kept = items_around(config, ws, limit)
    local_items += [{**_row_to_item(row), "kept_for": str(folder)} for row in kept]

    status = colophon_tickets.whoami(binary=colophon_bin)
    online = status.authenticated and status.tickets_enabled
    ticket_warnings: list[dict[str, str]] = []
    projects: list[dict[str, str]] = []
    if online:
        try:
            projects = colophon_tickets.list_projects(binary=colophon_bin)
        except colophon_tickets.TicketCallError as exc:
            ticket_warnings.append(_ticket_failure("project_list", exc, ruleset))
    resolved_proj, proj_source = colophon_tickets.discover_project(
        ws, explicit=project_key, saved=saved_proj, projects=projects
    )

    if include_remote and online:
        ticket_warnings += _who_goes_on(
            config, local_items, actor, status.workspace_id, ruleset, colophon_bin
        )
    remote_issues: list[dict[str, Any]] = []
    if include_remote and online and resolved_proj:
        raw_issues: list[dict[str, Any]] = []
        try:
            raw_issues = colophon_tickets.list_issues(
                resolved_proj, limit=limit, binary=colophon_bin
            )
        except colophon_tickets.TicketCallError as exc:
            ticket_warnings.append(
                _ticket_failure("issue_list", exc, ruleset, project=resolved_proj)
            )
        for iss in raw_issues:
            cat = str(iss.get("status_category", "")).lower()
            if cat == "done":
                continue
            remote_issues.append(
                {
                    "key": str(iss.get("key", "")),
                    "summary": str(iss.get("summary", "")),
                    "status": str(iss.get("status", "")),
                    "status_category": cat,
                    "priority": str(iss.get("priority", "")),
                    "updated_at": str(iss.get("updated_at", "")),
                }
            )

    return {
        "ok": True,
        "workspace": str(ws),
        "canonical_workspace": str(radar.canonical_workspace(ws)),
        "actor": actor.thread_id,
        "colophon": status.to_dict(),
        "project_key": resolved_proj,
        "project_source": proj_source,
        "available_projects": projects,
        "local_items": local_items,
        "waiting_tickets": waiting,
        "closed_unverified": closed_unverified,
        "remote_open_issues": remote_issues,
        "ticket_warnings": ticket_warnings,
    }


def _extend_scope(
    conn: sqlite3.Connection,
    work_id: str,
    additions: Sequence[str],
    binding: work_scope.Scope,
    *,
    submitting: bool = False,
) -> tuple[dict[str, Any], str, str]:
    """Merge a captured binding with the latest files under the existing write transaction.

    The item it returns holds its operations as stored, because a caller appends to them and writes them back.
    """
    row = conn.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
    if row is None or row["status"] in _TERMINAL_STATUSES:
        raise HarnessError("work_item_changed")
    live = _row_to_stored_item(row)
    files = json.dumps(sorted(set(live["files"]) | set(additions)))
    return (
        live,
        files,
        work_scope.extend(row["scope_json"], binding, submitting=submitting),
    )


def _take_certificates(
    conn: sqlite3.Connection, why: Mapping[str, str], ts: int
) -> None:
    """Take the certificate of these items for what was recorded, and keep in their history that it went.

    The one place for it, in the write that records. An item that has none only gets a new version, so
    nobody closes it by what was judged before.
    """
    told = json.dumps(dict(why))
    conn.execute(
        """INSERT INTO work_events(work_id, kind, summary, meta_json, created_at)
           SELECT i.id, 'certification_gone',
                  w.value || ': certified no longer until it is closed again',
                  json_object('why', w.value), ?
             FROM json_each(?) w JOIN work_items i ON i.id=w.key WHERE i.certified=1""",
        (ts, told),
    )
    conn.execute(
        "UPDATE work_items SET certified=0, version=version+1"
        " WHERE id IN (SELECT key FROM json_each(?))",
        (told,),
    )


@contextmanager
def without_certificates(
    config: paths.HarnessPaths,
    workspace: Path,
    against: Sequence[receipts.Against],
    *,
    only: str = "",
) -> Generator[None]:
    """Take the certificates that these records speak against, once the body has written the records.

    An item is meant where a record is about one of its files on a tree that its last
    close judged. That close wrote the trees down, or an older version did not, and
    then the tree it was last verified on counts. Both sides are held as long as this
    lasts, so the body only commits. `only` is for a record from before: it can be
    cleared for every other item by now.
    """
    if not db_path(config, workspace).is_file():
        yield
        return
    trees = {tree for one in against for tree in one.trees.values()}
    named = {one.work_id for one in against} - {""}
    with open_db(config, workspace, write=True) as conn:
        rows = conn.execute(
            """SELECT i.id, i.files_json, i.certified, i.last_tree_sha, l.meta_json
                 FROM work_items i LEFT JOIN work_events l ON l.id=(
                      SELECT max(id) FROM work_events
                       WHERE work_id=i.id AND kind IN ('land','closed_unverified'))
                WHERE i.id IN (SELECT value FROM json_each(?))
                   OR i.certified=1 AND EXISTS (SELECT 1 FROM json_each(?) t
                        WHERE t.value=i.last_tree_sha OR instr(l.meta_json, t.value))""",
            (json.dumps(sorted(named)), json.dumps(sorted(trees))),
        ).fetchall()
        files_of: dict[str, list[str]] = {
            row["id"]: json.loads(row["files_json"]) for row in rows
        }

        def closed_on(row: sqlite3.Row, one: receipts.Against) -> bool:
            basis = json.loads(row["meta_json"] or "{}").get("basis", {})
            if "trees" not in basis:
                return row["last_tree_sha"] in one.trees.values()
            judged = {**basis["trees"], **basis.get("above", {})}
            return not judged.items().isdisjoint(one.trees.items())

        why: dict[str, str] = {}
        for one in against:
            given = files_of.get(one.work_id) if one.paths is None else one.paths
            about = receipts.touching(given or ())
            for row in rows:
                wid = str(row["id"])
                if closed_on(row, one) and (
                    wid == one.work_id
                    if one.alone
                    else given is None or about(files_of[wid])
                ):
                    why[wid] = one.said
        certified = {
            row["id"] for row in rows if row["certified"] and only in ("", row["id"])
        }
        _take_certificates(
            conn,
            {wid: said for wid, said in why.items() if wid in certified},
            int(time.time()),
        )
        yield


# harness: commands-about record
def verify_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    raw_paths: Sequence[str] = (),
    run_tests: bool = True,
    fix_format: bool = False,
    use_cache: bool = True,
    allow_cross_thread: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Run Tree-SHA verified checks and attach the verification receipt to the active work item."""
    # Also with no item to attach to: the receipt names its author, and a later hand-in can rest on it.
    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    item: dict[str, Any] | None = None
    with open_db(config, ws, write=False) as conn:
        if conn is not None:
            try:
                item = _resolve_active_item(
                    conn, actor, work_id, allow_cross_thread=allow_cross_thread
                )
            except HarnessError:
                if work_id.strip():
                    raise
                item = None
    if item is not None:
        _refuse_closed(item)
        _refuse_gone(ws, item)

    target_paths: list[str] = list(raw_paths)
    if not target_paths and item is not None:
        target_paths = list(cast(list[str], item["files"]))
    rep = verify.verify_changed(
        config,
        ws,
        actor,
        target_paths,
        run_tests=run_tests,
        fix_format=fix_format,
        use_cache=use_cache,
    )
    if item is not None and rep["cached"]:
        rep |= _own_run_first(config, ws, str(item["id"]), rep)
    auto_proof_attempts: list[dict[str, Any]] = []
    not_tested = ""
    model = _author_model()
    if item is not None and rep.get("receipt_id"):
        # A run names a link by the file it leads to. The item keeps the link as well.
        verified = work_scope.normalized(ws, target_paths or rep["targets"])
        binding = work_scope.bind(ws, verified)
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            live, files, scope = _extend_scope(conn, item["id"], verified, binding)
            conn.execute(
                "UPDATE work_items SET last_receipt_id=?, last_tree_sha=?, files_json=?, scope_json=?, updated_at=?, certified=0, version=version+1 WHERE id=?",
                (
                    str(rep["receipt_id"]),
                    str(rep.get("tree_sha") or ""),
                    files,
                    scope,
                    ts,
                    live["id"],
                ),
            )
            _note_producer(conn, item["id"], "verifier", source=rep.get("receipt"))
            # A run from the cache can be somebody else's. Whoever asks for it gives the
            # item its files all the same.
            _note_producer(
                conn, item["id"], "verifier", actor=actor, model=model, seen_at=ts
            )
            _record_other_thread(
                conn, item["id"], actor, "verify", allow_cross_thread, ts
            )
            conn.execute(
                "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at, producers_recorded) VALUES(?, ?, ?, ?, ?,1)",
                (
                    item["id"],
                    "verify",
                    f"verify={'OK' if rep['ok'] else 'FAIL'} receipt={rep['receipt_id']} cached={rep['cached']}",
                    json.dumps(
                        {
                            "ok": rep["ok"],
                            "receipt_id": rep["receipt_id"],
                            "tree_sha": rep.get("tree_sha"),
                            "cached": rep["cached"],
                        }
                    ),
                    ts,
                ),
            )
        # Auto-attach verification receipt attempts for `test` criteria on an active contract:
        # pass ONLY when tests actually executed (`receipt_has_executed_tests`); always record failures.
        active_gen = int(item.get("active_contract_gen", 0) or 0)
        if active_gen > 0:
            rcpt_obj = cast(dict[str, Any] | None, rep.get("receipt"))
            tests_executed = bool(
                rcpt_obj is not None and receipts.receipt_has_executed_tests(rcpt_obj)
            )
            should_record = (not bool(rep["ok"])) or tests_executed
            if should_record:
                try:
                    spec = get_contract_spec(config, ws, actor, work_id=item["id"])
                    test_codes = [
                        str(crit["code"])
                        for crit in cast(list[dict[str, Any]], spec.get("criteria", []))
                        if crit.get("proof_class") == "test"
                    ]
                    if test_codes:
                        att = record_proof_attempt(
                            config,
                            ws,
                            actor,
                            work_id=item["id"],
                            criterion_codes=test_codes,
                            evidence_kind="receipt",
                            evidence_ref=str(rep["receipt_id"]),
                            candidate_sha=str(rep.get("tree_sha") or ""),
                            ok=bool(rep["ok"]),
                            note="auto-attached by harness work verify",
                            allow_cross_thread=allow_cross_thread,
                            # The write above left this command's record, under its own name.
                            already_recorded=True,
                            now=ts,
                        )
                        auto_proof_attempts.append(att)
                        if rep["ok"] and rcpt_obj is not None:
                            # The item's tests rest on this run now. Said here, and not
                            # first at the close.
                            whole = cast(list[str], json.loads(files))
                            lies = receipts.how_files_lie(ws, whole)
                            left_out, _ = _not_tested(whole, lies, [rcpt_obj])
                            again = f"`{_verify_command(ws, {**item, 'files': whole})}`"
                            if left_out:
                                not_tested = _files_not_tested(
                                    test_codes, left_out, len(whole), again
                                )
                except LocalRefusal as exc:
                    # The run passed and its receipt is written. Say why it is not
                    # attached, in the words the attach found.
                    raise LocalRefusal(
                        "verification_proof_failed",
                        exc.said,
                        detail={
                            "cause": exc.code,
                            "receipt_id": str(rep["receipt_id"]),
                            **{
                                key: exc.detail[key]
                                for key in ("reason", "others")
                                if key in exc.detail
                            },
                        },
                    ) from exc
                except HarnessError as exc:
                    raise HarnessError(
                        "verification_proof_failed", detail={"cause": exc.code}
                    ) from exc
    return {
        "ok": bool(rep["ok"]),
        "work_id": item["id"] if item else "",
        "colophon_key": item["colophon_key"] if item else "",
        "verify": rep,
        "auto_proof_attempts": auto_proof_attempts,
        "not_tested": not_tested,
    }


def _own_run_first(
    config: paths.HarnessPaths,
    ws: Path,
    work_id: str,
    cached: Mapping[str, Any],
) -> dict[str, Any]:
    """Instead of the run from the cache one of somebody with a hand in the item, where it counts as well.

    A reviewer who runs the checks to see for themselves makes the newest run. If the
    item came to rest on that one, they could not judge it any more.
    """
    found = cast(dict[str, Any], cached["receipt"])
    hands = item_hands(config, ws, work_id)
    if found["thread_id"] in hands:
        return {}
    named = ("repo", "tree_sha", "targets_hash", "files_digest", "policy_hash")
    own = receipts.lookup_fresh_receipt(
        config,
        ws,
        fingerprint=receipts.TreeFingerprint(
            **{name: found[name] for name in named}, repo_trees={}
        ),
        require_tests=found["run_tests"],
        allow_local_steps=False,
        by=hands,
    )
    if own is None:
        return {}
    proof = proof_plan.recorded(own, cached["targets"])
    if proof and proof["code"] and not (cached["verification_proof"] or proof)["code"]:
        return {}
    return {
        "receipt": own,
        "receipt_id": own["receipt_id"],
        "steps": own["steps"],
        "sensor_findings": own["sensor_findings"],
        "flaky_warnings": own["flaky_warnings"],
        "verification_proof": proof,
    }


def _format_receipt_comment(
    *,
    action: str,
    item: dict[str, Any],
    receipt: dict[str, Any] | None,
    visual_receipt: dict[str, Any] | None = None,
    walkthrough_receipt: dict[str, Any] | None = None,
    review_ref: str = "",
    landed_sha: str = "",
    note: str = "",
) -> str:
    lines: list[str] = [f"**Harness {action}** (`{item['id']}`)"]
    if action != "submit" and item.get("ticket_mark"):
        # Before anything that somebody wrote, see `ticket_marks`.
        lines.append(ticket_marks.ends(item["ticket_mark"]))
    if landed_sha:
        lines.append(f"- Landed commit: `{landed_sha}`")
    if item.get("branch"):
        lines.append(
            f"- Branch/checkout: `{item['branch']}` ({item.get('checkout', 'root')})"
        )
    if receipt:
        lines.append(
            f"- Verification receipt: `{receipt.get('receipt_id', '')}` "
            f"(tree `{str(receipt.get('tree_sha', ''))[:12]}`, "
            f"tests={'yes' if receipt.get('run_tests') else 'no'}, "
            f"cached={'yes' if receipt.get('cached') else 'no'})"
        )
    if visual_receipt:
        v_routes = ", ".join(cast(list[str], visual_receipt.get("routes", []))[:6])
        v_rev = str(visual_receipt.get("review_verdict", "pending"))
        if visual_receipt.get("reviewer_provider"):
            v_rev = f"{v_rev} by {visual_receipt['reviewer_provider']}"
        lines.append(
            f"- Visual proof receipt: `{visual_receipt.get('visual_id', '')}` "
            f"(routes: {v_routes or 'none'}, capture={'OK' if visual_receipt.get('ok') else 'FAIL'}, "
            f"review={v_rev})"
        )
    if walkthrough_receipt:
        wt_asserts = cast(
            list[dict[str, Any]], walkthrough_receipt.get("assertions", [])
        )
        wt_passed = sum(1 for a in wt_asserts if a.get("ok"))
        wt_rev = str(walkthrough_receipt.get("review_verdict", "pending"))
        if walkthrough_receipt.get("reviewer_provider"):
            wt_rev = f"{wt_rev} by {walkthrough_receipt['reviewer_provider']}"
        lines.append(
            f"- Walkthrough receipt: `{walkthrough_receipt.get('walkthrough_id', '')}` "
            f"(env={walkthrough_receipt.get('environment', 'local')}, "
            f"assertions={wt_passed}/{len(wt_asserts)}, evaluator={wt_rev}, evaluator_identity_source={walkthrough_receipt['evaluator_identity_source']})"
        )
    if review_ref.strip():
        lines.append(f"- Review packet/ref: {review_ref.strip()}")
    if note.strip():
        lines.append(f"- Note: {note.strip()}")
    return "\n".join(lines)


def _tree_unread(error: HarnessError) -> str:
    """The line for a tree or a commit that could not be read. Nothing is decided on a guess."""
    if error.detail.get("reason") == "git_did_not_answer":
        named = str(error.detail.get("repo") or "")
        # Error text carries tokens only: a name that is not one does not survive in it.
        where = "a repository of this item" if named in ("", "redacted") else named
        return (
            f"live_tree_resolution_failed: Git did not answer in time for {where}, so"
            " the commit that names its tree could not be read. Nothing was decided."
            " Run the command again."
        )
    if error.detail.get("reason") == "hand_in_unread":
        return (
            "live_tree_resolution_failed: which commit this item was handed in or landed"
            f" with could not be read ({error.detail['cause']}). Nothing was decided."
            " Run the command again."
        )
    return f"live_tree_resolution_failed: {error.detail}"


class CloseSubject(NamedTuple):
    """What one close is about: a tree for every repository the item touches.

    `trees` has each repository's tree. `commits` has the commit that names that tree,
    where one does: the commit a landing names, the one the item was handed in or landed
    with, or the commit checked out where nothing is uncommitted. A repository with
    uncommitted changes has a tree and no commit.
    `repo` and `tree_sha` name the whole (`receipts.tree_subject`). `landed` are the
    repositories a landing named a commit for, and `chosen` those nobody named one for
    and that are judged as the item was handed in or landed there
    (`work_scope.results`). Where Git did not answer there is nothing
    to judge: `unread` is the line that says so, and `repo` the repository it is about.
    There are no trees then, and `commits` has only what a landing named. The same
    holds where this folder has no checkout of some of the item's repositories, which
    `absent` names, where the workspace has some of them no more, which `gone` names,
    and where Git has the commit of the `chosen` no more.
    `lies` is how the item's files lie in these trees. `lines` has the lines such a
    commit was landed on, where a landing wrote that down (`_landed_lines`), and
    `made_on` those that have another commit, which a landing made of it, each with that.
    `work_elsewhere` is what these trees are not shown to have of the item's work, and
    `stops` what keeps the item open because of where its work lies, as repository and
    code. Both are answers of `work_scope.close_projection`, which alone reads the places
    of an item.
    The commit of a repository names the commit of each submodule in it. `parts` are
    the submodules with files of the item that are judged and deployed by what such a
    commit names, and `lacking` has the commits they do not have here. `above` is the
    tree of that repository where the item has no file of its own in it, only
    `pointers`, the paths of those submodules. Nothing has to be proved there. But it is
    what is landed and deployed, and a rejection of it counts.
    """

    repo: str = ""
    tree_sha: str = ""
    trees: Mapping[str, str] = {}
    commits: Mapping[str, str] = {}
    landed: Collection[str] = ()
    unread: str = ""
    absent: Collection[str] = ()
    gone: Collection[str] = ()
    stops: Sequence[tuple[str, str]] = ()
    made_on: Mapping[str, Mapping[str, str]] = {}
    lies: receipts.Lying | None = None
    chosen: Collection[str] = ()
    lines: Mapping[str, Sequence[str]] = {}
    work_elsewhere: Sequence[work_scope.WorkElsewhere] = ()
    parts: frozenset[str] = frozenset()
    lacking: Mapping[str, str] = {}
    above: Mapping[str, str] = {}
    pointers: Sequence[str] = ()

    @property
    def lands_with(self) -> dict[str, str]:
        """The tree of every repository whose commit has the item's work, those above a submodule too."""
        return {**self.trees, **self.above}

    @property
    def deployed(self) -> set[str]:
        """The repositories that are deployed by their own commit. A submodule runs with the one above it."""
        return self.lands_with.keys() - self.parts

    @property
    def by_commit(self) -> set[str]:
        """The repositories judged by a commit, whatever is checked out there."""
        return {*self.landed, *self.chosen}

    @property
    def judged(self) -> dict[str, str]:
        """Every tree evidence for this close can be about: of the whole, and of each repository."""
        return {self.repo: self.tree_sha, **self.trees}

    def projection(
        self,
        config: paths.HarnessPaths,
        ws: Path,
        item: Mapping[str, Any],
        starts: work_scope.StartHeads,
        said: work_scope.Said,
        *,
        now: int | None = None,
        call: Close | None = None,
    ) -> dict[str, Any]:
        """Where the item's work lies beside these trees. A close asks once more, with the line it goes to."""
        suffix = " " + shlex.quote(f"--workspace={ws}")
        return work_scope.close_projection(
            config,
            ws,
            dict(item),
            now=now,
            commits=self.commits,
            chosen=self.chosen,
            starts=starts,
            landed=self.landed,
            said=said,
            can_publish=bool(call and not item["somebody_elses"]),
            escape=call.unverified() + suffix if call else "",
            by_commit=call.by_commit() + suffix if call else "",
        )

    def other_tree(self, record: Mapping[str, Any]) -> str:
        """Why this evidence is not about the trees being closed. Empty where it is."""
        repo, tree = str(record["repo"]).strip(), str(record["tree_sha"]).strip()
        if self.judged.get(repo) == tree:
            return ""
        return (
            f"receipt scope ({repo}@{tree[:12]}) != expected candidate"
            f" ({self.repo}@{self.tree_sha[:12]})."
        )

    def elsewhere(self, rejected: Collection[str] = ()) -> dict[str, str]:
        """Each repository of the item a landing does not change, and what the close asks of it there."""
        # A name that is no token does not survive in the error a silent Git raises.
        unnamed = {"", "redacted"} if self.unread else set[str]()
        return {
            member: "this folder has no checkout of it"
            if self.absent
            else "the workspace does not have it any more"
            if self.gone
            else "the item's source is unclear there"
            if self.unread.startswith("item_source_unclear:")
            else "Git did not answer there"
            if self.unread and not self.chosen
            else "Git has the commit it was handed in with no more"
            if self.unread
            else "a rejection stands there"
            if member in rejected
            else "the item has to be ready there too, as it was handed in or landed"
            f" at commit {self.commits[member][:12]}"
            if member in self.chosen
            else "the item has to be ready there too, as it lies"
            + (
                f" at commit {self.commits[member][:12]}"
                if member in self.commits
                else " with uncommitted changes"
            )
            for member in sorted(
                set(
                    self.absent or self.gone or self.trees or self.chosen or {self.repo}
                )
                - set(self.landed)
                - unnamed
            )
        }


def _gone(ws: Path, item: Mapping[str, Any]) -> dict[str, list[str]]:
    """The repositories an item was bound to that the workspace has no more, each with its files there.

    Its files alone would not say so: without the repository they lie in the folder
    around it, or in nothing.
    """
    scope = cast(work_scope.Scope, item.get("scope") or {})
    home = radar.canonical_workspace(ws)
    known = {receipts.canonical_repo_key(r, home) for r in radar.discover_repos(home)}
    if scope.keys() <= known:
        return {}
    _, lost = work_scope.read_scope(ws, scope)
    files = cast(list[str], item["files"])
    # A child with the name of its root is `./<name>`, and a file's path has no `./`. An
    # item can name the repository's own folder too, or one above it.
    under = {name: f"{name.removeprefix('./')}/" for name in lost}
    there = {
        name: [
            f
            for f in files
            if f == "." or f"{f}/".startswith(at) or at.startswith(f"{f}/")
        ]
        for name, at in under.items()
    }
    return {name: held for name, held in there.items() if held}


def _refuse_gone(ws: Path, item: Mapping[str, Any]) -> None:
    """Stop a check or a hand-in of an item that names a repository the workspace has no more."""
    if gone := _gone(ws, item):
        raise LocalRefusal(
            "repository_gone",
            f"{_not_there(gone)} `{Close('done', str(item['id'])).unverified()}` does that.",
            detail={"work_id": str(item["id"])},
        )


def _whose(repositories: Mapping[str, Sequence[str]]) -> str:
    return "; ".join(
        f"{repo}: {', '.join(files[:3])}" + (", ..." if len(files) > 3 else "")
        for repo, files in repositories.items()
    )


def _not_there(gone: Mapping[str, Sequence[str]]) -> str:
    """The line for repositories of an item that the workspace has no more."""
    one = len(gone) == 1
    return (
        f"repository_gone: this item also has files in {' and '.join(gone)}, and the"
        f" workspace does not have {'it' if one else 'them'} any more"
        f" ({_whose(gone)}). A close judges every repository of the item, and a"
        " rejection there would go unseen, so nothing was decided here. Put"
        f" {'it' if one else 'them'} back. If {'it is' if one else 'they are'} gone for"
        " good, start a fresh item for the files that are still here, and close this"
        " one as it is."
    )


def _not_here(absent: Mapping[str, Sequence[str]]) -> str:
    """The line for repositories of an item that this folder has no checkout of."""
    return (
        f"repository_not_here: this item also has files in {' and '.join(absent)}, and"
        f" this folder has no checkout of {'it' if len(absent) == 1 else 'them'}"
        f" ({_whose(absent)}). A close judges every repository of the item, so nothing was"
        " decided here. Close it from the workspace's main folder, which has them all."
    )


def _main_folder(ws: Path, files: Sequence[str]) -> dict[str, str]:
    """Where to close an item that this folder cannot, for the screen: the folder, and the work done here.

    With one repository of the item here, the commit checked out in it names that work
    also where the main folder does not have it checked out. `uncommitted` names the
    repository when there is work here that is in no commit.
    """
    told = {"path": str(radar.canonical_workspace(ws))}
    here = receipts.touched_repos(ws, files)
    own = receipts.files_by_repository(ws, files).keys() & here.keys()
    if len(own) != 1:
        return told
    member = own.pop()
    try:
        commit = receipts.git_commit_id(here[member])
        there = receipts.git_commit_id(radar.canonical_workspace(here[member]))
    except HarnessError as exc:
        if exc.code != "live_tree_resolution_failed":
            raise
        # The folder is said all the same. Without an answer no commit is named.
        return told
    if commit and commit != there:
        told["commit"] = commit
    if receipts.uncommitted_paths(here[member]) != []:
        told["uncommitted"] = member
    return told


def _left_for_the_close(absent: Iterable[str]) -> str:
    """What a hand-in says of the repositories it could not look at."""
    return (
        f"not_judged_here: this folder has no checkout of {' and '.join(absent)}, where"
        " this item has files too. The close judges them. Run it in a folder that has"
        " every repository of the item, as the workspace's main folder does."
    )


def close_subject(
    config: paths.HarnessPaths,
    workspace: Path,
    item: Mapping[str, Any],
    landed: Mapping[str, str] | str = "",
    *,
    repo: str | None = None,
    only_here: bool = False,
) -> CloseSubject:
    """The subject of a close of this item: of its `files`, and of the repositories its `scope` names.

    `landed` names a commit for some of the item's repositories, or is one commit whose
    repository is looked for among them, or in `repo` alone. Each repository with one is judged by that
    commit's tree, and nothing is read from its checkout. In every other repository of
    the item, what it was handed in or landed with there is judged the same way: work
    that was committed since is not what is being closed. Only where nothing says which
    commit that is, the repository is judged as it lies (HEAD and every uncommitted
    file), the way `receipts.workspace_live_repo_trees` reads it.

    A folder that lacks one of them judges nothing: a rejection or a required
    deployment there would go unseen. The same holds where the whole workspace lacks
    one. `only_here` is for a hand-in, which closes nothing: it takes what this folder
    has, as it lies, and the close judges the whole item.
    """
    ws = workspace.resolve()
    files = cast(list[str], item["files"])
    if repo is not None:
        # Without this the item would be closed as it lies, and the name not read at all.
        if not repo.strip():
            raise LocalRefusal(
                "landed_repository_unnamed", "`--repo` needs the name of a repository."
            )
        if not (landed.strip() if isinstance(landed, str) else landed):
            raise LocalRefusal(
                "landed_repository_without_sha",
                "`--repo` says in which repository a commit landed, and no commit is"
                f" given for {repo}. Name it with `--sha`.",
                detail={"repository": repo},
            )
    absent = {} if only_here else receipts.repositories_not_here(ws, files)
    gone = {} if only_here or absent else _gone(ws, item)
    if absent or gone:
        found = {} if isinstance(landed, str) else dict(landed)
        return CloseSubject(
            commits=found,
            landed=tuple(found),
            unread=_not_here(absent) if absent else _not_there(gone),
            absent=tuple(absent),
            gone=tuple(gone),
        )
    starts: work_scope.StartHeads = {}
    said = work_scope.NOTHING_SAID
    try:
        if isinstance(landed, str):
            landed = _landed_members(ws, files, landed, repo) if landed.strip() else {}
        if item.get("id") and not only_here:
            with open_db(config, ws, write=False) as db:
                if db is not None:
                    starts = _start_heads(db, str(item["id"]))
                    said = _said(config, ws, db, item)
        chosen = {} if only_here else _handed_in_with(config, ws, item, landed, said)
        subject = _read_subject(ws, files, landed, chosen)
        if only_here:
            return subject
        lines, made_on = _landed_lines(config, ws, item, subject.commits)
        subject = subject._replace(lines=lines, made_on=made_on)
        if subject.unread or not files:
            return subject
        projection = subject.projection(config, ws, item, starts, said)
        return subject._replace(
            work_elsewhere=sorted(projection["work_elsewhere"]),
            stops=sorted({(i["repo"], i["code"]) for i in projection["issues"]}),
        )
    except work_scope.UnclearSource as exc:
        return CloseSubject(repo=str(exc.detail["repo"]), unread=exc.why)
    except HarnessError as exc:
        if exc.code != "live_tree_resolution_failed":
            raise
        # The commits that were found before that are still the ones the close names.
        found = {} if isinstance(landed, str) else dict(landed)
        return CloseSubject(
            repo=str(exc.detail.get("repo") or ""),
            commits=found,
            landed=tuple(found),
            unread=_tree_unread(exc),
        )


def _handed_in_with(
    config: paths.HarnessPaths,
    ws: Path,
    item: Mapping[str, Any],
    landed: Mapping[str, str],
    said: work_scope.Said,
) -> dict[str, str]:
    """The commit the item was handed in or landed with, in each repository nobody named one for."""
    try:
        return work_scope.results(config, ws, item, landed, said)
    except work_scope.UnclearSource:
        raise
    except HarnessError as exc:
        # Without an answer it would be judged as it lies, which can be another state.
        raise HarnessError(
            "live_tree_resolution_failed",
            detail={"reason": "hand_in_unread", "cause": exc.code},
        ) from exc


def _landed_lines(
    config: paths.HarnessPaths,
    ws: Path,
    item: Mapping[str, Any],
    commits: Mapping[str, str],
) -> tuple[dict[str, list[str]], dict[str, dict[str, str]]]:
    """The lines that landings really put each of these commits on, and those that have what a landing made of it.

    The second ones each have that commit with them. In both, those for this item come
    first, then the latest.

    Which line that was cannot be read later: somebody can have another branch checked
    out by then, at the same commit. A landing that was killed on the way counts while the
    branch that it was about to move has the commit, and says nothing where it has not. A
    repository is left out where no landing says anything.
    """
    if not commits:
        return {}, {}
    with radar.open_db(config, radar.canonical_workspace(ws)) as db:
        history = landings.read(db, sorted(commits)) if db is not None else {}
    repos = {receipts.canonical_repo_key(r, ws): r for r in radar.discover_repos(ws)}
    lines: dict[str, list[str]] = {}
    made_on: dict[str, dict[str, str]] = {}
    for member, records in history.items():
        commit = commits[member]
        # Also what was only begun: the question is where this commit is.
        rows = [
            r for r in records.begun if commit in (r.commit, r.source_oid) and r.line
        ]
        try:
            landed = landings.went(repos.get(member, ws / member), rows)
        except parity.Damaged as exc:
            raise work_scope.unclear(member, exc.way) from exc
        except HarnessError as exc:
            raise HarnessError(
                "live_tree_resolution_failed",
                detail={"repo": member, "reason": "git_did_not_answer"},
            ) from exc
        went: list[landings.Landing | landings.Published] = [
            *landed,
            *(
                p
                for p in records.published
                if commit in (p.commit, p.source_oid) and p.line
            ),
        ]
        went.sort(key=lambda r: getattr(r, "work_id", "") != item["id"])
        for r in went:
            line = parity.REMOTE + r.line.removeprefix(parity.REMOTE)
            if r.commit != commit:
                made_on.setdefault(member, {}).setdefault(line, r.commit)
            elif line not in lines.setdefault(member, []):
                lines[member].append(line)
    return lines, made_on


def _lines_to_ask(
    subject: CloseSubject, item: Mapping[str, Any], lands_on: Mapping[str, str]
) -> dict[str, list[str]]:
    """The lines that are known for each repository of the item: where its commit is about to go, and where it went.

    The one the item kept while it waited can be of an earlier commit. It counts where
    nothing is known of this one.
    """
    lines = {member: [line] for member, line in item["landed_on"].items()}
    lines |= {member: list(named) for member, named in subject.lines.items()}
    for member, line in lands_on.items():
        lines[member] = [line, *subject.lines.get(member, ())]
    return lines


def _submodules_with(
    ws: Path,
    files: Sequence[str],
    repos: Mapping[str, Path],
    commits: Mapping[str, str],
) -> tuple[str, dict[str, str]]:
    """The repository of this folder, and which of these repositories are submodules in it that hold files: each with the commit it names for it.

    Its own commit says so where it is judged by one, and its index otherwise. One read
    of Git, and none where no repository lies in another.
    """
    root = next((key for key, repo in repos.items() if repo == ws), "")
    if not root or len(repos) == 1:
        return "", {}
    held = receipts.files_by_repository(ws, files).keys() - {"", root}
    inside = {repos[key].name: key for key in held}
    try:
        named = parity.submodules(ws, inside, commits.get(root, ""))
    except HarnessError as exc:
        raise HarnessError(
            "live_tree_resolution_failed",
            detail={"repo": root, "reason": "submodules_unread", "cause": exc.code},
        ) from exc
    return root, {inside[name]: commit for name, commit in named.items()}


def _read_subject(
    ws: Path,
    files: Sequence[str],
    landed: Mapping[str, str],
    chosen: Mapping[str, str],
) -> CloseSubject:
    repos = {receipts.canonical_repo_key(r, ws): r for r in radar.discover_repos(ws)}
    trees: dict[str, str] = {}
    commits: dict[str, str] = {}
    lost: dict[str, str] = {}
    # A folder that lacks a repository with files of the item was refused before this.
    chosen = {member: ref for member, ref in chosen.items() if member in repos}
    for member, ref in {**chosen, **landed}.items():
        repo = repos.get(member)
        if repo is None:
            raise HarnessError("unknown_landed_member", detail={"repository": member})
        commit = receipts.git_commit_id(repo, ref)
        tree = (
            receipts.git_tree_sha_for_commit(repo, commit, must_answer=True)
            if commit
            else None
        )
        if commit and tree:
            trees[member], commits[member] = tree, commit
        elif member in landed:
            raise _no_such_commit(ref, [member])
        else:
            lost[member] = ref
    if lost:
        return CloseSubject(
            commits=dict(landed),
            landed=tuple(landed),
            unread=_hand_in_gone(lost),
            chosen=tuple(lost),
        )
    root, named = _submodules_with(ws, files, repos, commits)
    lacking: dict[str, str] = {}
    if root in commits:
        for member, ref in named.items():
            # Whoever names a commit of it means that one, until the one above is named.
            if member in landed or (member in chosen and root not in landed):
                continue
            commit = receipts.git_commit_id(repos[member], ref)
            tree = commit and receipts.git_tree_sha_for_commit(
                repos[member], commit, must_answer=True
            )
            if commit and tree:
                trees[member], commits[member] = tree, commit
            else:
                lacking[member] = ref
    # In a repository that is judged by a commit, what a file is and where a link leads
    # is for that commit to say. It can lead to a repository the checkout does not name.
    lies = receipts.how_files_lie(ws, files, trees)
    own = lies.by_repo.keys() - {""}
    above: dict[str, str] = {}
    beside: list[str] = []
    if named and root not in own:
        if root in trees:
            above[root] = trees.pop(root)
        else:
            # A file of its own that every repository with a submodule has.
            beside.append(".gitmodules")
    if own:
        # Without a file of the item there, what was handed in says nothing about it.
        for member in trees.keys() - own - landed.keys():
            del trees[member], commits[member]
    uncommitted: set[str] = set()
    whole, whole_tree, live = receipts.workspace_live_repo_trees(
        ws,
        sorted({*files, *lies.leads_to.values(), *beside}),
        skip=trees.keys() | above.keys(),
        uncommitted=uncommitted,
    )
    if beside and root in live:
        above[root] = live[root]
    if own:
        others = live.keys() - own
        live = {member: tree for member, tree in live.items() if member in own}
        if others and live:
            whole, whole_tree = receipts.tree_subject(live)
    for member, tree in (live | above).items():
        if member in commits:
            continue
        # The checked-out commit names this tree only where nothing is uncommitted.
        clean = member in repos and member not in uncommitted
        head = receipts.git_commit_id(repos[member]) if clean else None
        if head and tree == receipts.git_tree_sha_for_commit(
            repos[member], head, must_answer=True
        ):
            commits[member] = head
    if trees:
        trees.update(live)
        whole, whole_tree = receipts.tree_subject(trees)
    return CloseSubject(
        whole,
        whole_tree,
        trees or live,
        commits,
        tuple(landed),
        lies=lies,
        chosen=tuple(
            sorted(
                (chosen.keys() & (trees.keys() | above.keys()))
                | (named.keys() & commits.keys() - live.keys() - landed.keys())
            )
        ),
        parts=frozenset(named.keys() - lacking.keys())
        if root in commits
        else frozenset(),
        lacking=lacking,
        above=above,
        pointers=tuple(sorted(repos[m].name for m in named)),
    )


def _hand_in_gone(lost: Mapping[str, str]) -> str:
    """The line for commits an item was handed in with that Git does not have any more."""
    at = " and ".join(f"{commit[:12]} of {member}" for member, commit in lost.items())
    return (
        f"handed_in_commit_gone: this item was handed in with commit {at}, and Git does"
        f" not have {'it' if len(lost) == 1 else 'them'} any more, so nothing was"
        " decided."
    )


def _no_such_commit(ref: str, repositories: Iterable[str]) -> LocalRefusal:
    where = ", ".join(sorted(repositories))
    return LocalRefusal(
        "invalid_landed_sha",
        f"No repository this item touches ({where}) has exactly one commit with this"
        " ID. Name a commit of one of them by its full ID.",
        detail={"landed_sha": ref},
    )


def _landed_members(
    ws: Path, files: Sequence[str], landed_sha: str, repo: str | None = None
) -> dict[str, str]:
    """The one repository of the item that has the commit with this ID, and its full ID.

    Only a repository the item touches is asked, or `repo` alone where one is named. A name is not an ID: it moves, and it
    can mean another commit in each repository. Git reads one all the same, so what it
    found counts only where the ID alone, with no name looked at, gives the same
    commit. A commit that several of them have is refused, because nothing says in
    which one it landed.
    """
    ref = landed_sha.strip()
    touched = receipts.touched_repos(ws, files)
    members = {receipts.canonical_repo_key(r, ws): r for r in radar.discover_repos(ws)}
    root, named = _submodules_with(ws, files, members, {})
    if named:
        touched[root] = members[root]
    if repo is not None:
        # Whether the item has a file there is judged with the item, in one place for
        # a landing and for its close (`landing_repository_unrelated`).
        if repo not in members:
            raise LocalRefusal(
                "unknown_landed_member",
                f"This folder has no repository {repo}. It has {', '.join(sorted(members))}.",
                detail={"repository": repo},
            )
        touched = {repo: members[repo]}
    read = {member: receipts.git_commit_id(at, ref) for member, at in touched.items()}
    found = {member: commit for member, commit in read.items() if commit}
    held = {
        member: commit
        for member, commit in found.items()
        if receipts.git_commit_by_id(touched[member], ref) == commit
    }
    if len(held) == 1:
        return held
    if held:
        raise LocalRefusal(
            "ambiguous_landed_sha",
            f"More than one of this item's repositories has this commit"
            f" ({', '.join(sorted(held))}), and nothing says in which one it landed."
            f" Name it: {' or '.join(f'`{shlex.quote(f"--repo={m}")}`' for m in sorted(held))}.",
            detail={"landed_sha": ref},
        )
    if not found:
        raise _no_such_commit(ref, touched)
    raise LocalRefusal(
        "landed_sha_is_a_name",
        "This is a name and not a commit's ID, and what a name means can change. Give"
        " the ID: "
        + ", or ".join(f"`--sha {found[m]}` ({m})" for m in sorted(found))
        + ".",
        detail={"landed_sha": ref},
    )


def _observe_settings(ws: Path, before: str | None = None) -> tuple[str | None, bool]:
    """Take a single, advisory observation before any write or external action."""
    try:
        current = proof_plan.settings_digest(verify_policy.load(ws))
        if before is None or before == current:
            return current, False
        # A committed policy already has its own comparison at the proof gate.
        source = proof_plan.approved_settings(ws, [ws])[ws]
        live = workspace_policy.location(ws).path
        return current, not (source.policy and live and live.parent == source.owner)
    except HarnessError, OSError, ValueError, RecursionError, OverflowError:
        # A failed observation is a null start or a warning. The independent
        # checks that require a readable policy keep their own refusal.
        return None, False


def _settings_warning(ws: Path, item: Mapping[str, Any], now: int) -> dict[str, str]:
    before = item.get("verify_start_digest")
    if not before:
        return {}
    current, changed = _observe_settings(ws, before)
    if current is None:
        return {"settings_warning": "Verification settings could not be read."}
    if not changed:
        return {}
    then = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(item["created_at"]))
    observed = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(now))
    return {
        "settings_warning": f"Verification settings changed from {before} at start ({then}) to {current} observed at {observed}."
    }


def _may_not_write(exc: Exception) -> bool:
    """This session may read the state and not write it, as in a sandbox."""
    if isinstance(exc, HarnessError):
        return exc.code == "file_permission_denied"
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        return code in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN)
    return isinstance(exc, PermissionError)


def hand_in_outcome(
    checked: Mapping[str, Any], *, complete: bool = True
) -> tuple[str, list[str]]:
    """What a hand-in says about the code, and why: accepted, returned or unknown.

    Returned is a fault of this code. What waits for somebody else, or could not be read, says nothing about it, and
    neither does a hand-in that went through without a test.
    """
    faults = [
        name
        for name, key in (
            ("format", "format_findings"),
            ("lint", "lint_findings"),
            ("leak", "leak_hits"),
            ("sensor", "sensor_findings"),
        )
        if checked.get(key)
    ]
    steps = cast(list[dict[str, Any]], checked.get("steps") or [])
    failed = [step for step in steps if not step.get("ok", True)]
    # A step that ran out of time or could not start has a status of its own.
    faults += [
        f"check:{step.get('name', 'step')}"
        for step in failed
        if step.get("status", "failed") == "failed"
    ]
    if faults:
        return "returned", sorted(set(faults))
    if checked["ok"]:
        if not complete:
            return "unknown", ["completion"]
        receipt = cast(dict[str, Any], checked.get("receipt") or {})
        tested = receipts.receipt_has_executed_tests({**receipt, "steps": steps})
        return ("accepted", []) if tested else ("unknown", ["no_tests"])
    visual = cast(dict[str, Any], checked.get("visual_proof") or {})
    why = [
        name
        for name, found in (
            ("held_path", checked.get("collisions")),
            ("missing_file", checked.get("missing")),
            ("unread_comparison", checked.get("comparison_errors")),
            ("visual_proof", visual and not visual.get("ok", True)),
            ("unfinished_check", failed),
        )
        if found
    ]
    return "unknown", why or ["incomplete_check"]


def _note_hand_in(
    config: paths.HarnessPaths,
    ws: Path,
    actor: radar.Actor,
    work_id: str,
    checked: Mapping[str, Any],
    ts: int,
    *,
    complete: bool = True,
) -> bool:
    """Record what came of a hand-in, a refused one too. Nothing else of the item changes. False if it could not be
    recorded: whoever hands in needs the answer more than we need the row, and a missing row counts as unknown.

    The item's own row says whether this was its first. Telemetry carries it to the evidence on models.
    """
    outcome, reasons = hand_in_outcome(checked, complete=complete)
    receipt = cast(dict[str, Any], checked.get("receipt") or {})
    tree = str(receipt.get("tree_sha", ""))
    if not tree:
        # It was refused before a check looked at the code. The row still names what was handed in.
        try:
            tree = receipts.compute_tree_fingerprint(ws, checked["targets"]).tree_sha
        except HarnessError, OSError, subprocess.SubprocessError:
            tree = ""
    facts = {
        "outcome": outcome,
        "reasons": reasons,
        "tree_sha": tree,
        "receipt_id": str(receipt.get("receipt_id", "")),
        "tests": bool(receipt.get("run_tests")),
    }
    try:
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            own = _caller_owns(conn, work_id, actor)
            first = (
                conn.execute(
                    "SELECT 1 FROM work_events WHERE work_id=? AND kind IN ('attempt','submit') LIMIT 1",
                    (work_id,),
                ).fetchone()
                is None
            )
            facts |= {"first": first, "own": own}
            conn.execute(
                "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) VALUES(?,'attempt',?,?,?)",
                (work_id, f"Hand-in {outcome}", json.dumps(facts), ts),
            )
    except (HarnessError, OSError, sqlite3.OperationalError) as exc:
        if isinstance(exc, HarnessError) and not _may_not_write(exc):
            raise
        return False
    unit = hashlib.sha256(f"{radar.workspace_id(ws)}:{work_id}".encode()).hexdigest()
    telemetry.record(
        config,
        ws,
        actor,
        "work_attempt",
        ok=outcome == "accepted",
        meta={"unit": unit, **facts},
        now=ts,
    )
    return True


def _start_heads(conn: sqlite3.Connection, wid: str) -> work_scope.StartHeads:
    """What was there before the work: the commits of the first start, and what was published.

    That is asked again each time the item is opened again, because what was published
    before a new round is not the work of that round. An old item has no comparison point.
    """
    rows = conn.execute(
        "SELECT meta_json FROM work_events WHERE work_id=? AND kind='start' ORDER BY id",
        (wid,),
    ).fetchall()
    if not rows:
        return {}
    try:
        events: list[dict[str, Any]] = [json.loads(row["meta_json"]) for row in rows]
        heads: work_scope.StartHeads = events[0].get("heads", {})
        lines: dict[str, str] = {}
        for event in events:
            # It can be opened again with the files of one of its repositories alone.
            lines |= event.get("lines", {})
        there = {
            name: list(dict.fromkeys([*found, lines.get(name, found[0])]))
            for name, found in heads.items()
            if found
        }
        known = all(
            re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit)
            for found in there.values()
            for commit in found
        )
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise HarnessError("parity_scope_unknown") from exc
    if not known:
        raise HarnessError("parity_scope_unknown")
    return there


def _said(
    config: paths.HarnessPaths,
    ws: Path,
    conn: sqlite3.Connection,
    item: Mapping[str, Any],
) -> work_scope.Said:
    """What was said last of where the item's work is, by whichever command.

    Opening a closed item again ends all of it. Starting an open one says nothing new.
    Verification can have been repeated on another tree since the hand-in, so only the
    hand-in itself says what was in it. An older version wrote down no trees, only the
    run it rested on, which has the tree of one repository. Where nothing says it, the
    tree is empty.
    """
    handed: dict[str, Any] = {}
    said, closed = work_scope.NOTHING_SAID, False
    scope = cast(work_scope.Scope, item.get("scope") or {})
    ended: dict[str, tuple[str, ...]] = {}
    for event in conn.execute(
        "SELECT kind, meta_json FROM work_events WHERE work_id=? AND kind IN"
        " ('start', 'submit', 'applied', 'land', 'closed_unverified') ORDER BY id",
        (item["id"],),
    ):
        if event["kind"] == "start" and not closed:
            continue
        meta = json.loads(event["meta_json"] or "{}")
        if event["kind"] == "start":
            handed, closed = {}, False
            said = work_scope.Said(
                again=True,
                older="opened_again" not in meta,
                there={**said.there, **meta.get("heads", {})},
                ended=ended,
            )
        elif event["kind"] in ("submit", "applied"):
            handed = meta if event["kind"] == "submit" else handed
            if "trees" in meta or "repo" in meta:
                # An older version writes neither, and leaves the old commit in the binding.
                said = said._replace(older=False)
        else:
            closed, basis = True, meta.get("basis", {})
            judged = basis.get("commits", {})
            ended = {k: (*ended.get(k, ()), judged.get(k, "")) for k in scope}
            said = said._replace(named=basis.get("named", {}))
    beside = _open_beside(conn, str(item["id"]), scope) if scope else {}
    said = said._replace(open=beside)
    if not handed:
        return said
    if (trees := handed.get("trees")) is None:
        run = receipts.get_receipt(config, ws, str(handed.get("receipt_id", ""))) or {}
        trees = {
            name: run["tree_sha"] if run.get("repo") == name else "" for name in scope
        }
    return said._replace(handed_in=trees)


def _open_beside(
    conn: sqlite3.Connection, wid: str, scope: work_scope.Scope
) -> dict[str, list[work_scope.Span]]:
    """When other items were open in a folder or branch of this one, in two reads for any number."""
    here: dict[str, set[str]] = {name: set() for name in scope}
    for other, raw in conn.execute(
        "SELECT id, scope_json FROM work_items WHERE id != ? AND json_valid(scope_json)",
        (wid,),
    ):
        for name, sources in json.loads(raw).items():
            if any(
                source["checkout"] == mine["checkout"]
                or source["branch"] == mine["branch"] != ""
                for mine in scope.get(name, ())
                for source in sources
            ):
                here[name].add(other)
    spans: dict[str, list[work_scope.Span]] = {}
    for other, kind, when in conn.execute(
        """SELECT work_id, kind, created_at FROM work_events
            WHERE work_id IN (SELECT value FROM json_each(?))
              AND kind IN ('start', 'land', 'closed_unverified') ORDER BY id""",
        (json.dumps(sorted(set[str]().union(*here.values()))),),
    ):
        times = spans.setdefault(other, [])
        still = bool(times) and times[-1][1] == math.inf
        if kind == "start" and not still:
            times.append((when, math.inf))
        elif kind != "start" and still:
            times[-1] = (times[-1][0], when)
    return {
        name: [span for other in items for span in spans.get(other, ())]
        for name, items in here.items()
    }


def _last_close(conn: sqlite3.Connection, work_id: str) -> dict[str, Any]:
    """What an item's last close wrote down about itself. An older version wrote less."""
    row = conn.execute(
        "SELECT meta_json FROM work_events WHERE work_id = ?"
        " AND kind IN ('land', 'closed_unverified') ORDER BY id DESC LIMIT 1",
        (work_id,),
    ).fetchone()
    return json.loads(row["meta_json"] or "{}") if row else {}


def _owners(conn: sqlite3.Connection, work_id: str) -> list[str]:
    return _owners_of(conn, [work_id])[work_id]


def _owners_of(
    conn: sqlite3.Connection, work_ids: Iterable[str]
) -> dict[str, list[str]]:
    """Each ID under which the owner of an item can have claimed something for it, in one question for all items.

    Whoever gave the item away is none of them. A store that no version has written since
    before that was marked knows the stored thread only.
    """
    noted = conn.execute("PRAGMA table_info(work_producers)").fetchall()
    recorded = (
        " UNION SELECT p.work_id, p.thread_id FROM json_each(?1) j JOIN work_producers p ON p.work_id=j.value"
        " WHERE p.role='owner' AND p.displaced_at=0"
        if "displaced_at" in {str(row["name"]) for row in noted}
        else ""
    )
    asked = (
        "SELECT w.id, w.thread_id FROM json_each(?1) j JOIN work_items w ON w.id=j.value"
        + recorded
    )
    found: dict[str, list[str]] = {one: [] for one in work_ids}
    for work_id, owner in conn.execute(asked, (json.dumps(list(found)),)):
        if owner := str(owner).strip():
            found[work_id].append(owner)
    return found


# harness: commands-about reviewer
def submit_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    raw_paths: Sequence[str] = (),
    review_ref: str = "",
    reviewer_provider: str = "",
    reviewer_model: str = "",
    note: str = "",
    strict: bool = False,
    require_proof: bool = False,
    require_walkthrough: bool = False,
    require_evaluator: bool = False,
    allow_cross_thread: bool = False,
    publish_comment: bool = True,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Run pre-landing check with Tree-SHA receipt reuse and attach receipt/review ref to Colophon.

    Never records an author-supplied review verdict before or during `submit_work`; only inspects
    already-authenticated independent review receipts after `land_check` passes!
    """
    from harness_core import ui_proof

    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            raise HarnessError("work_item_not_found")
        item = _resolve_active_item(
            conn, actor, work_id, allow_cross_thread=allow_cross_thread
        )
        start_heads = _start_heads(conn, item["id"])
        said = _said(config, ws, conn, item)
        owners = _owners(conn, item["id"]) if allow_cross_thread else []
    _refuse_closed(item)
    _refuse_gone(ws, item)

    try:
        flags = [
            option
            for option, active in (
                ("--allow-cross-thread", allow_cross_thread),
                ("--no-comment", not publish_comment),
                ("--require-proof", require_proof),
                ("--require-walkthrough", require_walkthrough),
                ("--require-evaluator", require_evaluator),
                ("--strict", strict),
            )
            if active
        ]
        flags.extend(f"--files={path}" for path in raw_paths)
        if review_ref:
            flags.append(f"--review-ref={review_ref}")
        if note:
            flags.append(f"--note={note}")
        checked = work_scope.check_submission(
            config, ws, item, flags, start_heads, said
        )
    except work_scope.UnclearSource as exc:
        raise LocalRefusal(exc.code, exc.why) from exc

    settings_warning = _settings_warning(ws, item, ts)
    target_paths = list(raw_paths) or list(cast(list[str], item["files"]))
    # Reject author-supplied review flags loudly instead of silently ignoring or self-certifying!
    if reviewer_provider.strip() or reviewer_model.strip():
        raise HarnessError(
            "self_review_rejected",
            detail={
                "hint": "submit_work cannot record reviewer verdicts; record reviews from the reviewer thread via `harness consult --record-verdict --dispatch-id ...`."
            },
        )
    if strict:
        # A submitted subset must not hide an untested declared source.
        target_paths = sorted(set(target_paths) | set(item["files"]))
    lc = radar.land_check(
        config,
        ws,
        actor,
        target_paths,
        ruleset=ruleset,
        include_sensors=True,
        strict=strict,
        submitting=strict,
        use_receipt=True,
        # A hand-in changes no file, so for the owner it can be done while they hold them.
        on_behalf_of=owners,
        now=ts,
    )
    # Whoever made a run that is only looked at here has no hand in the item: the item
    # rests on the runs that were attached to it.
    rcpt = cast(dict[str, Any] | None, lc.get("receipt"))
    if not lc["ok"]:
        return {
            "ok": False,
            "hand_in_recorded": _note_hand_in(
                config, ws, actor, str(item["id"]), lc, ts
            ),
            "work_id": item["id"],
            "colophon_key": item["colophon_key"],
            "land_check": lc,
            **settings_warning,
            "review_receipt": lc.get("review_receipt"),
            "consult_target": lc.get("consult_target"),
            "comment_posted": False,
        }

    def unchanged(row: sqlite3.Row | None) -> None:
        """Refuse to send or store the hand-in of an item that is another one by now."""
        if row is None or row["version"] != item["version"]:
            raise LocalRefusal(
                "work_item_changed",
                f"Another command changed {item['id']} while this one was judging it, so"
                " it is not handed in and nothing was sent. Run the same command again.",
                detail={"work_id": str(item["id"])},
            )

    # Always union submitted paths with all declared `item["files"]` so a subset `--files` flag
    # can never narrow away an edited declared file!
    submitted = work_scope.normalized(ws, target_paths)
    all_scope_paths = sorted(set(submitted) | set(cast(list[str], item["files"])))
    absent = receipts.repositories_not_here(ws, all_scope_paths)
    # The whole item is judged as it lies here, so all of it is what was handed in. What
    # an earlier hand-in left for a repository that is not named now would be another state.
    elsewhere = {file for files in absent.values() for file in files}
    subject = close_subject(config, ws, {"files": all_scope_paths}, only_here=True)
    binding = work_scope.bind(
        ws, [file for file in all_scope_paths if file not in elsewhere]
    )
    for member, offered in checked.items():
        if binding.get(member) != offered:
            source = offered[0]
            status = shlex.join(
                ["git", "-C", source["checkout"], "status", "--short", "--branch"]
            )
            raise LocalRefusal(
                "item_source_unclear",
                f"item_source_unclear: {member} left {source['branch'] or 'detached HEAD'} "
                f"during the check. Nothing was handed in. Check the branch with `{status}` "
                "and submit again from the folder with the work.",
            )
    # Only a committed hand-in can stand for a checkout that disappears.
    for member, sources in binding.items():
        if commit := subject.commits.get(member):
            for source in sources:
                source["commit"] = commit
    pending = deployment_pending(
        ui_proof.deployments_asked(
            ws,
            subject.deployed,
            purpose="inspect",
            landed_on=_lines_to_ask(subject, item, {}),
            commits=subject.commits,
        ).environments
    )
    # A tree that could not be read refuses every hand-in, with a contract or without.
    if (
        subject.unread
        or strict
        or require_proof
        or require_walkthrough
        or require_evaluator
        or int(item.get("active_contract_gen", 0)) > 0
    ):
        decision = evaluate_completion_decision(
            config,
            ws,
            actor,
            work_id=str(item["id"]),
            subject=subject,
            require_proof=require_proof,
            require_walkthrough=require_walkthrough,
            require_evaluator=require_evaluator,
            before_deployment=True,
            handing_in=all_scope_paths,
            allow_cross_thread=allow_cross_thread,
            now=ts,
        )
        if not decision["ok"]:
            noted = _note_hand_in(
                config, ws, actor, str(item["id"]), lc, ts, complete=False
            )
            return {
                "ok": False,
                "hand_in_recorded": noted,
                "work_id": item["id"],
                "colophon_key": item["colophon_key"],
                "land_check": lc,
                **settings_warning,
                "decision": decision,
                "review_receipt": lc.get("review_receipt"),
                "consult_target": lc.get("consult_target"),
                "comment_posted": False,
            }

    read_version = "SELECT version FROM work_items WHERE id = ?"
    with open_db(config, ws, write=False) as conn:
        assert conn is not None
        unchanged(conn.execute(read_version, (item["id"],)).fetchone())
    # Before anybody else hears of it. A ticket program that fails now loses nothing, and the repeat is no second first.
    noted = _note_hand_in(config, ws, actor, str(item["id"]), lc, ts)

    vis_gate = cast(dict[str, Any] | None, lc.get("visual_proof"))
    vis_rcpt = (
        cast(dict[str, Any] | None, vis_gate.get("visual_receipt"))
        if vis_gate is not None
        else None
    )
    if vis_rcpt is None:
        vis_rcpt = receipts.latest_visual_receipt(config, ws, tree_sha=subject.tree_sha)
    wt_rcpt = receipts.latest_walkthrough_receipt(
        config,
        ws,
        tree_sha=subject.tree_sha,
        work_id=str(item["id"]),
        contract_gen=int(item["active_contract_gen"]),
    )
    comment_body = _format_receipt_comment(
        action="submit",
        item=item,
        receipt=rcpt,
        visual_receipt=vis_rcpt,
        walkthrough_receipt=wt_rcpt,
        review_ref=review_ref,
        note=note,
    )
    # Always run outbound leak check before posting or queueing.
    colophon_tickets.ensure_no_leaks(
        [("submit_comment", comment_body)], ruleset=ruleset
    )

    comment_posted = False
    queued_sync = False
    new_pending_op: dict[str, Any] | None = None
    expected_col_ws = str(item.get("colophon_workspace_id") or "")
    if publish_comment:
        if item["colophon_key"]:
            status = colophon_tickets.whoami(binary=colophon_bin)
            if status.authenticated and status.tickets_enabled:
                _assert_colophon_workspace_match(
                    expected_col_ws, status.workspace_id, work_id=str(item["id"])
                )
                idem = _idempotency_key(
                    f"submit:{item['colophon_key']}:{rcpt['receipt_id'] if rcpt else ''}:{review_ref}:{ts // 60}"
                )
                colophon_tickets.comment_issue(
                    item["colophon_key"],
                    comment_body,
                    idempotency_key=idem,
                    ruleset=ruleset,
                    binary=colophon_bin,
                )
                comment_posted = True
            else:
                new_pending_op = {
                    "op_id": _idempotency_key(
                        f"op-comment:{item['id']}:{rcpt['receipt_id'] if rcpt else ''}:{review_ref}:{ts}"
                    ),
                    "op": "comment",
                    "colophon_workspace_id": expected_col_ws,
                    "body": comment_body,
                    "ts": ts,
                }
                queued_sync = True
        else:
            # Offline-created local work item without a remote key yet: ALWAYS queue outbound comment
            # against the stable local work ID so `work sync` replays it right after creating the issue!
            new_pending_op = {
                "op_id": _idempotency_key(
                    f"op-comment:{item['id']}:{rcpt['receipt_id'] if rcpt else ''}:{review_ref}:{ts}"
                ),
                "op": "comment",
                "colophon_workspace_id": expected_col_ws,
                "body": comment_body,
                "ts": ts,
            }
            queued_sync = True

    model = _author_model()
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        unchanged(conn.execute(read_version, (item["id"],)).fetchone())
        live, files, scope = _extend_scope(
            conn, item["id"], submitted, binding, submitting=True
        )
        cur_pending = live["pending_sync"]
        if new_pending_op is not None:
            cur_pending.append(new_pending_op)
        conn.execute(
            """UPDATE work_items
               SET status='submitted', certified=0, files_json=?, scope_json=?,
                   last_receipt_id=CASE WHEN ? != '' THEN ? ELSE last_receipt_id END,
                   last_tree_sha=CASE WHEN ? != '' THEN ? ELSE last_tree_sha END,
                   last_review_ref=CASE WHEN ? != '' THEN ? ELSE last_review_ref END,
                   pending_sync_json=?,
                   synced=CASE WHEN ? = 1 THEN 0 ELSE synced END,
                   version=version + 1,
                   updated_at=?
               WHERE id=?""",
            (
                files,
                scope,
                str(rcpt["receipt_id"]) if rcpt else "",
                str(rcpt["receipt_id"]) if rcpt else "",
                str(rcpt["tree_sha"]) if rcpt else "",
                str(rcpt["tree_sha"]) if rcpt else "",
                review_ref.strip(),
                review_ref.strip(),
                _ops_json(cur_pending),
                1 if queued_sync else 0,
                ts,
                item["id"],
            ),
        )
        _note_producer(
            conn, item["id"], "submitter", actor=actor, model=model, seen_at=ts
        )
        _record_other_thread(conn, item["id"], actor, "submit", allow_cross_thread, ts)
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at, producers_recorded) VALUES(?, ?, ?, ?, ?,1)",
            (
                item["id"],
                "submit",
                f"Submitted {item['id']} (posted={comment_posted}, queued={queued_sync})",
                json.dumps(
                    {
                        "receipt_id": rcpt["receipt_id"] if rcpt else "",
                        "trees": {
                            k: v for k, v in subject.lands_with.items() if k in binding
                        },
                        # For `who_has`. No close asks for it.
                        "commits": {
                            k: v for k, v in subject.commits.items() if k in binding
                        },
                        "review_ref": review_ref.strip(),
                    }
                ),
                ts,
            ),
        )

    telemetry.record(
        config,
        ws,
        actor,
        "work_submitted",
        ok=True,
        meta={
            "work_id": item["id"],
            "colophon_synced": comment_posted,
            "receipt_hit": bool(rcpt and rcpt.get("cached")),
        },
        now=ts,
    )
    if item["active_contract_gen"] and not item["ticket_mark"]:
        # Its contract is from before there were marks.
        _leave_mark(
            config, ws, item["id"], ts, ruleset=ruleset, colophon_bin=colophon_bin
        )
    return {
        "ok": True,
        "hand_in_recorded": noted,
        "work_id": item["id"],
        "colophon_key": item["colophon_key"],
        "land_check": lc,
        **settings_warning,
        "review_receipt": lc.get("review_receipt"),
        "consult_target": lc.get("consult_target"),
        "high_risk_paths": lc.get("high_risk_paths", []),
        "same_provider_review_warning": lc.get("same_provider_review_warning", ""),
        "comment_posted": comment_posted,
        "queued_sync": queued_sync,
        **({"deployment_pending": pending} if pending else {}),
        **({"not_judged_here": _left_for_the_close(absent)} if absent else {}),
    }


def _release_thread_resources(
    config: paths.HarnessPaths,
    workspace: Path,
    owner_thread_id: str,
    item_files: Sequence[str],
    *,
    repo: str = "",
    repos: Sequence[str] = (),
    now: int | None = None,
) -> dict[str, int]:
    """Set-based O(1) release of Radar claims, owned singleton locks, and repo-scoped migration slots for `owner_thread_id`."""
    owner_t = owner_thread_id.strip()
    if not owner_t:
        return {"radar_claims": 0, "locks": 0, "migrations": 0}
    # Both release APIs expand the stored owner through radar.owner_ids. A
    # cross-thread closer must never release the closer's own unrelated state.
    released_claims = radar.release_paths(
        config, workspace, owner_t, item_files or None
    )
    batch = locks.release_thread_resources_batch(
        config,
        workspace,
        owner_t,
        repo=repo,
        repos=repos,
        migration_status="landed",
        now=now,
    )
    return {
        "radar_claims": released_claims,
        "locks": batch["locks"],
        "migrations": batch["migrations"],
    }


def remember_integrated(
    config: paths.HarnessPaths,
    ws: Path,
    decision: Mapping[str, Any],
    *,
    repo: str,
    source: str,
    commit: str,
) -> bool:
    """An applied landing can outlive both its branch and its landing record.

    Pin only the exact result of this command to the item it judged. A retry
    can find it there after cleanup, even if another branch has since landed.
    """
    with radar.open_db(config, ws) as db:
        records = (
            landings.read(db, [repo])[repo] if db is not None else landings.Records()
        )
    applied = next((r for r in records.of([source]) if r.commit == commit), None)
    if not applied:
        raise HarnessError("parity_source_unknown")
    branch = next(
        (
            n.removeprefix("refs/heads/")
            for n in applied.names
            if n.startswith("refs/heads/")
        ),
        "",
    )
    root = ws if ws.name == repo else ws / repo
    # A task can be named by its parent folder as well as by the member.
    checkout = max(
        (n for n in applied.names if Path(n).is_absolute()), key=len, default=str(root)
    )
    binding: work_scope.Scope = {}
    work_scope.add_source(binding, repo, checkout, branch, commit)
    wid = decision["work_id"]
    with open_db(config, ws, write=True) as conn:
        row = conn.execute(
            "SELECT status, version, scope_json FROM work_items WHERE id=?", (wid,)
        ).fetchone()
        if row is None:
            raise HarnessError("work_item_not_found")
        if row["status"] in _TERMINAL_STATUSES:
            return False
        if row["version"] != decision["item_version"]:
            raise HarnessError("work_item_changed", detail={"work_id": wid})
        scope = work_scope.extend(row["scope_json"], binding)
        if scope != row["scope_json"]:
            updated = conn.execute(
                "UPDATE work_items SET scope_json=?, version=version+1 WHERE id=? AND version=?",
                (scope, wid, row["version"]),
            )
            if not updated.rowcount:
                raise HarnessError("work_item_changed", detail={"work_id": wid})
            conn.execute(
                "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at)"
                " VALUES(?, 'applied', ?, ?, ?)",
                (
                    wid,
                    f"applied sha={commit}",
                    json.dumps({"landed_sha": commit, "repo": repo}),
                    int(time.time()),
                ),
            )
        return True


def await_deployment(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str,
    landed_sha: str,
    landed_repo: str,
    environment: str,
    now: int | None = None,
) -> None:
    """Keep on an open item that its commit is applied and that it waits to be shown deployed.

    `awaiting_deployment` is an open status: everything that lists open items lists it,
    in an older build too, which knows the closed ones by name. The line the commit was
    landed on is kept with it, as the landing wrote it down: what the root has checked
    out later does not say that. Another repository of the item can have the same commit,
    and nothing was landed there.
    """
    from harness_core import ui_proof

    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            raise HarnessError("work_item_not_found")
        item = _resolve_active_item(conn, actor, work_id, allow_cross_thread=True)
    # Nothing is written down of a landing by an older build, or from a root that
    # followed no line then. The root is asked for those.
    lines, _ = _landed_lines(config, ws, item, {landed_repo: landed_sha})
    asked = ui_proof.deployments_asked(
        ws,
        [landed_repo],
        purpose="inspect",
        landed_on=lines,
        commits={landed_repo: landed_sha},
    )
    landed_on = item["landed_on"] | asked.lines
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        item = _resolve_active_item(conn, actor, work_id, allow_cross_thread=True)
        # An item is named by its ID here, so a closed one is found too, and somebody can
        # have closed it since the landing was judged. It stays closed.
        _refuse_closed(item)
        _record_other_thread(conn, item["id"], actor, "land", True, ts)
        conn.execute(
            "UPDATE work_items SET status='awaiting_deployment', certified=0,"
            " landed_on_json=?, version=version+1, updated_at=? WHERE id=?",
            (json.dumps(landed_on, sort_keys=True), ts, item["id"]),
        )
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at)"
            " VALUES(?, 'applied', ?, ?, ?)",
            (
                item["id"],
                f"applied sha={landed_sha}, waits for its deployment in {environment}",
                json.dumps({"landed_sha": landed_sha, "environment": environment}),
                ts,
            ),
        )


class _FillIn(str):
    """A word in a printed command for the person to replace. It is printed as it is."""


_COMMIT: Final = _FillIn("<commit>")
_TEXT: Final = _FillIn("...")


# harness: commands-about item
@dataclasses.dataclass(frozen=True)
class Close:
    """A close as it is asked for, for every line that says to ask for it again.

    The members are the options of `harness work done` and `harness work land`. A command
    that leaves one out asks for another close: of another commit, with other
    requirements, or one that releases what this one kept.
    """

    action: str
    work_id: str
    landed_sha: str = ""
    landed_repo: str | None = None
    transition: str = ""
    note: str = ""
    keep_resources: bool = False
    require_proof: bool = False
    require_walkthrough: bool = False
    require_evaluator: bool = False
    expected_environment: str = ""
    expected_frontend_sha: str = ""
    expected_backend_sha: str = ""
    expected_deployment_id: str = ""
    unverified_close: bool = False
    unverified_reason: str = ""
    allow_cross_thread: bool = False

    def command(self) -> str:
        """The command that asks for this close. Whatever was typed is one word of it."""
        named = {
            "landed_sha": "sha",
            "landed_repo": "repo",
            "expected_environment": "env",
            "unverified_reason": "reason",
        }
        words = ["harness", "work", self.action, shlex.quote(self.work_id)]
        for field in dataclasses.fields(self)[2:]:
            value = getattr(self, field.name)
            option = "--" + named.get(field.name, field.name.replace("_", "-"))
            if value is True:
                words.append(option)
            elif isinstance(value, _FillIn):
                words.append(f"{option} {value}")
            elif value:
                words.append(shlex.quote(f"{option}={value}"))
        return " ".join(words)

    def by_commit(self, commit: str = "", repo: str = "") -> str:
        """The same close by another commit, or by one that is still to be made.

        What has to be deployed is asked for as it was. Its revision is a new one too.
        """
        named = ("expected_frontend_sha", "expected_backend_sha")
        new = {name: _FillIn("<revision>") for name in named if getattr(self, name)}
        if self.expected_deployment_id:
            new["expected_deployment_id"] = _FillIn("<deployment id>")
        return dataclasses.replace(
            self,
            action="land",
            landed_sha=commit or _COMMIT,
            landed_repo=repo or None,
            **new,
        ).command()

    def without_commit(self) -> str:
        """The same close with no commit named: of what was handed in, or else of the checkout."""
        return dataclasses.replace(
            self, action="done", landed_sha="", landed_repo=None
        ).command()

    def unverified(self) -> str:
        """The same close whatever the decision says."""
        return dataclasses.replace(
            self, unverified_close=True, unverified_reason=_TEXT
        ).command()


def _to_close_again(
    conn: sqlite3.Connection, item: Mapping[str, Any], command: str, ts: int
) -> str:
    """What an act on a closed item does to its close, and the command that closes it again.

    What a closed item is worth is worked out when it is closed. New proof, a new
    contract or a waiver leaves it closed and takes its certification, so that is done
    here and said. Empty for an open item. Called in the act's write.
    """
    _take_certificates(conn, {str(item["id"]): f"{command} on a closed item"}, ts)
    if not is_closed(item):
        return ""
    wid = str(item["id"])
    # A close by an older build did not record how it was asked for.
    close = str(_last_close(conn, wid).get("close", ""))
    again = (
        f"Close it again: `{close}`."
        if close
        else f"Close it again, with the options it was closed with:"
        f" `{Close('done', wid).command()}`."
    )
    if not item["certified_cached"]:
        return f"{wid} is closed. This counts once it is closed again. {again}"
    return (
        f"{wid} is closed and was certified. That is gone now: what a closed item is"
        f" worth is worked out when it is closed. {again}"
    )


def _changed_meanwhile(
    work_id: str, again: str, what: Sequence[str] = ()
) -> LocalRefusal:
    """The refusal of a close while whose judging the item was changed, or `what` it rests on (`_rests_on`)."""
    said = " and ".join(what)
    return LocalRefusal(
        "close_changed_meanwhile" if what else "work_item_changed",
        (
            f"{said[0].upper()}{said[1:]} changed while {work_id} was being judged"
            if what
            else f"Another command changed {work_id} while this one was judging it"
        )
        + ", so nothing was closed, sent or released. Run the same command again:"
        f" `{again}`.",
        detail={"work_id": work_id},
    )


_EVIDENCE: Final = "the evidence or the settings"


def _rests_on(subject: CloseSubject, decision: Mapping[str, Any]) -> dict[str, Any]:
    """What a close is written for, by the name a person knows each part by.

    A pass or a run that leaves the decision as it was is no change of it.
    """
    walked = cast(dict[str, Any], decision["evaluator_receipt"] or {})
    return {
        **{
            f"what lies in {member}": (tree, subject.commits.get(member))
            for member, tree in subject.lands_with.items()
        },
        **{
            f"the line {member} was landed on": line
            for member, line in decision["lines"].items()
        },
        _EVIDENCE: (
            decision["ok"],
            decision["certified_eligible"],
            walked.get("walkthrough_id"),
        ),
    }


# harness: commands-about item
def _waiting(op: Mapping[str, Any], ticket: str = "", owner: str = "") -> str:
    name = op.get("ticket") or ticket or "pending ticket"
    action = op.get("transition") or "comment"
    state = op.get("state") or "closed here, waiting for the ticket service"
    ref = op.get("ref") or (op.get("op_id") if op.get("op") == "land" else ticket)
    next_step = (
        f"Close it there and settle here, or take it over: `harness work start --ticket {name} --take-over`."
        if op.get("elsewhere")
        else "Move the ticket by hand and settle, or settle then close again."
        if op.get("needs_decision")
        else "Run harness work sync."
    )
    return (
        f"{name} ({action}) · owner {owner or 'unassigned'} · {state}. {next_step} "
        f'After checking, stop retries with harness work sync --settle {ref or ticket} --note "reason".'
    )


def waiting_tickets(db: sqlite3.Connection, limit: int = 1) -> list[str]:
    # Unary + keeps the ordered pending index ahead of the much larger status index.
    return [
        _waiting(json.loads(op), ticket or wid, owner)
        for wid, ticket, owner, op in db.execute(
            """SELECT w.id,w.colophon_key,w.thread_id,j.value FROM work_items w
               CROSS JOIN json_each(w.pending_sync_json) j
               WHERE w.synced=0 AND w.pending_sync_json!='[]' AND json_valid(w.pending_sync_json)
               AND (w.colophon_key!='' OR j.value->>'colophon_workspace_id'!='') AND +w.status IN ('done','landed','closed_unverified')
               AND j.type='object' AND j.value->>'op' IN ('land','land_v2')
               ORDER BY w.updated_at,w.id LIMIT ?""",
            (limit,),
        )
    ]


def _mark_close(op: dict[str, Any]) -> None:
    body = (
        op["body"].removesuffix("\n\nRef " + op["ref"]) if op.get("ref") else op["body"]
    )
    ref = secrets.token_hex(6)
    op.update(
        op="land_v2",
        op_id="harness-" + secrets.token_hex(16),
        ref=ref,
        body=f"{body}\n\nRef {ref}",
    )


def _freeze(
    op: dict[str, Any],
    ticket: str,
    status: colophon_tickets.ColophonStatus,
    ts: int,
    current: bool | None = None,
    older: ticket_marks.MoreComments | None = None,
    mine: ticket_marks.Unseen | None = None,
) -> str:
    """Decide before reserving. Only a genuinely new request changes its key.

    `mine` is given for a close that nobody has compared with its ticket yet.
    """
    op.pop("needs_decision", None)
    op.pop("state", None)
    op.pop("elsewhere", None)
    old = op["op"] == "land"
    first = op.get("attempted_at", op.get("ts", ts) if old else None)
    if current is False and (first is None or op.get("stale")):
        return "superseded"
    binary = status.binary
    same = (
        status.replay_scope
        and op.get("scope") == status.replay_scope
        and op.get("ticket") == ticket
    )
    again = (
        current
        and same
        and first is not None
        and not op.get("stale")
        and 0 <= ts - first < 43200
    )
    if again and not mine:
        op["last_at"] = ts
        return "send"
    # A request fixed as a comment never becomes a move.
    target = op.get("transition") or ""
    if target:
        target = op.get("target") or target
    issue = (
        colophon_tickets.view_issue(ticket, binary=binary or None)
        if target or first is not None or mine
        else {}
    )
    if issue is None or issue.get("key", ticket) != ticket:
        raise HarnessError("work_ticket_unreadable")
    held: HarnessError | None = None
    if again and mine:
        # The same request once more. It may never have arrived, so it needs the look like a new one.
        try:
            _nobody_elses(op, issue, ticket, mine, status, older)
        except HarnessError as exc:
            held = exc  # Unless it has arrived already.
        else:
            op["last_at"] = ts
            return "send"
    if first is not None and not op.get("stale"):
        if not held:
            op["state"] = (
                f"waiting for the ticket service, ticket now {issue.get('status', 'unknown')}"
            )
        page: dict[str, Any] = issue.get("comments") or {}

        def comments() -> Iterable[dict[str, Any]]:
            yield from page["items"]
            if cursor := page.get("next"):
                if not older:
                    raise HarnessError("work_ticket_check_history")
                yield from older(status, ticket, cursor)

        try:
            for comment in comments():
                if comment["body"] == op["body"] and (
                    op.get("ref")
                    or colophon_tickets.ticket_time(comment["created_at"]) >= first
                ):
                    return "arrived"
                if (
                    page.get("next")
                    and colophon_tickets.ticket_time(comment["created_at"]) < first
                ):
                    break
        except TypeError, KeyError, ValueError, OverflowError, OSError:
            raise held or HarnessError("work_ticket_check_history") from None
        if not held and ts - op.get("last_at", first) < 900:
            raise HarnessError("work_ticket_check_history")
    if held:
        raise held
    if mine and current is not False:
        _nobody_elses(op, issue, ticket, mine, status, older)
    move, version, destination = _match_transition(issue, target)
    # A resolved destination is more specific than a category such as "done".
    # Once there, only the missing comment remains, even after a lost reply.
    previous = op.get("version") or 0
    present, wanted = issue.get("status"), op.get("destination")
    there = (
        present == wanted
        if wanted
        else target.lower() in (present, issue.get("status_category"))
    )
    if target and present and there and version and version > previous:
        move = None
    elif target and current is not False and (not move or not version):
        op.update(
            needs_decision=True,
            state=f"move unavailable, nothing sent, ticket now {issue.get('status', 'unknown')}",
        )
        raise HarnessError("work_transition_not_found")
    attempted = op["transition"] if previous and not op.get("stale") else ""
    if current is not None and (move or (attempted and current is False)):
        reason = (
            "destination changed or unknown"
            if move
            and (not destination or op.get("destination", destination) != destination)
            else colophon_tickets.late_move_obstacle(
                ticket,
                binary,
                version or 0,
                previous,
                op.get("ts", 0),
            )
        )
        if reason:
            op["needs_decision"] = reason != colophon_tickets.HISTORY_UNAVAILABLE
            op["state"] = (
                f"waiting, {reason}, ticket now {issue.get('status', 'unknown')}"
            )
            raise HarnessError("work_ticket_check_history")
    if current is False:
        return "superseded"
    if first is not None:
        _mark_close(op)
    op.pop("state", None)
    op.pop("stale", None)
    op.update(
        ticket=ticket,
        target=target,
        destination=destination,
        transition=move or "",
        version=version if move else None,
        scope=status.replay_scope,
        attempted_at=ts,
        last_at=ts,
        colophon_workspace_id=status.workspace_id,
    )
    return "send"


def _send_close(
    op: dict[str, Any], ruleset: leak.Ruleset | None, binary: str | None
) -> None:
    args: dict[str, Any] = dict(
        idempotency_key=op["op_id"], ruleset=ruleset, binary=binary
    )
    if op["transition"]:
        colophon_tickets.move_issue(
            op["ticket"],
            op["transition"],
            comment=op["body"],
            if_version=op["version"],
            **args,
        )
    else:
        colophon_tickets.comment_issue(op["ticket"], op["body"], closing=True, **args)


def _without_op(row: sqlite3.Row, op: Mapping[str, Any]) -> tuple[str, int]:
    """An item's queue without this operation, and whether the item is then in step with its ticket."""
    oid = _op_identity(dict(op))
    left = [o for o in _stored_ops(row) if _op_identity(o) != oid]
    return _ops_json(left), int(bool(row["colophon_key"]) and not left)


def _drop_op(conn: sqlite3.Connection, work_id: str, op: Mapping[str, Any]) -> None:
    """Take an operation that was carried out from the item's queue, whatever else changed on the item."""
    row = conn.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
    oid = _op_identity(dict(op))
    if row is not None and any(_op_identity(o) == oid for o in _stored_ops(row)):
        conn.execute(
            "UPDATE work_items SET pending_sync_json=?, synced=?, version=version+1"
            " WHERE id=?",
            (*_without_op(row, op), work_id),
        )


def _take_back_close(
    config: paths.HarnessPaths,
    ws: Path,
    item: Mapping[str, Any],
    op: dict[str, Any],
    error: colophon_tickets.TicketCallError,
    *,
    event: int | None,
    now: int,
) -> bool:
    """Put an item back as it was before its close was written, because the ticket call did not go through.

    Only while nobody has changed it since: then it stays closed, with the call in its
    queue for `harness work sync`. The event of the close becomes the record of this,
    since the last event of that kind says whether an item is closed.
    """
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        row = conn.execute(
            "SELECT * FROM work_items WHERE id=?", (item["id"],)
        ).fetchone()
        if row is None or op not in (pending := _stored_ops(row)):
            return False
        if row["version"] != item["version"] + 1:
            pending[pending.index(op)]["state"] = op["state"] = (
                "ticket service refused the request"
            )
            conn.execute(
                "UPDATE work_items SET pending_sync_json=?,version=version+1 WHERE id=?",
                (_ops_json(pending), item["id"]),
            )
            return False
        conn.execute(
            "UPDATE work_items SET status=?, certified=?, landed_sha=?,"
            " pending_sync_json=?, synced=?, version=version+1,"
            " judged_version=version+1, updated_at=? WHERE id=?",
            (
                item["status"],
                int(item["certified_cached"]),
                item["landed_sha"],
                *_without_op(row, op),
                now,
                item["id"],
            ),
        )
        conn.execute(
            "UPDATE work_events SET kind='close_taken_back', summary=? WHERE id=?",
            (f"the ticket call did not go through: {error.code}", event),
        )
        return True


# harness: commands-about item
@workspace_policy.reader_scope()
def land_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    landed_sha: str = "",
    landed_repo: str | None = None,
    note: str = "",
    transition: str = "",
    release_resources: bool = True,
    require_proof: bool = False,
    require_walkthrough: bool = False,
    require_evaluator: bool = False,
    expected_environment: str = "",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    unverified_close: bool = False,
    unverified_reason: str = "",
    allow_cross_thread: bool = False,
    target_status: str = "landed",
    on_screen: bool = False,
    still: Callable[[], str] | None = None,
    older: ticket_marks.MoreComments | None = None,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Record landed commit + receipt on Colophon ticket after passing the shared completion decision.

    `landed_repo` is the repository the commit landed in, from a caller that landed it.
    Where it is None the commit is looked for by its ID. `on_screen` is handed to the decision
    as it is: see `FOR_THE_SCREEN`. `still` is asked last of all, inside the write and before
    anybody can see it: why the landing this close is for does not hold any more, or nothing.
    """
    from harness_core import ui_proof

    actor, ws = _begin(config, workspace, actor)
    workspace_policy.validate(ws, purpose="environment")
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            raise HarnessError("work_item_not_found")
        meta = _read_meta(conn)
        item = _resolve_active_item(
            conn, actor, work_id, allow_cross_thread=allow_cross_thread
        )

        if any(op.get("mark") for op in item["pending_sync"]) and item["colophon_key"]:
            told = str(item["id"])
        else:
            told = ""
    if told:
        # What this item still has to say on its ticket goes first, or its own close could be refused for it.
        _leave_mark(config, ws, told, ts, ruleset=ruleset, colophon_bin=colophon_bin)
    with open_db(config, ws, write=False) as conn:
        assert conn is not None
        item = _resolve_active_item(
            conn, actor, work_id, allow_cross_thread=allow_cross_thread
        )
        start_heads = _start_heads(conn, item["id"])
        said = _said(config, ws, conn, item)
        last = _last_close(conn, item["id"])

    call = Close(
        "done" if target_status == "done" else "land",
        str(item["id"]),
        landed_sha=landed_sha,
        landed_repo=landed_repo,
        transition=transition,
        # What somebody wrote there is not repeated in a line that is kept or sent on.
        note=_TEXT if note else "",
        keep_resources=not release_resources,
        require_proof=require_proof,
        require_walkthrough=require_walkthrough,
        require_evaluator=require_evaluator,
        expected_environment=expected_environment,
        expected_frontend_sha=expected_frontend_sha,
        expected_backend_sha=expected_backend_sha,
        expected_deployment_id=expected_deployment_id,
        unverified_close=unverified_close,
        unverified_reason=_TEXT if unverified_reason else "",
        allow_cross_thread=allow_cross_thread,
    )
    settings_warning = _settings_warning(ws, item, ts)
    # The close is about every repository the item touches: the commit `--sha` gives the
    # ID of in the one that has it, and each other repository as it was handed in.
    given_sha = landed_sha

    def judge(at: int) -> tuple[CloseSubject, dict[str, Any]]:
        """What would be closed, and the single shared decision about it, as everything is now."""
        about = close_subject(config, ws, item, given_sha, repo=landed_repo)
        return about, evaluate_completion_decision(
            config,
            ws,
            actor,
            work_id=str(item["id"]),
            subject=about,
            expected_environment=expected_environment,
            expected_frontend_sha=expected_frontend_sha,
            expected_backend_sha=expected_backend_sha,
            expected_deployment_id=expected_deployment_id,
            require_proof=require_proof,
            require_walkthrough=require_walkthrough,
            require_evaluator=require_evaluator,
            closing=True,
            call=call,
            unverified_close=unverified_close,
            on_screen=on_screen,
            allow_cross_thread=allow_cross_thread,
            now=at,
        )

    # Evaluate the SINGLE shared authoritative completion decision BEFORE any remote mutation or resource release!
    try:
        subject, decision = judge(ts)
    except LocalRefusal as exc:
        raise LocalRefusal(
            exc.code,
            f"{exc.said} The item can also be closed without a commit:"
            f" `{call.without_commit()}`.",
            detail={**exc.detail, "work_id": str(item["id"])},
        ) from exc
    # What the comment and the release below name: the landed repository, else the whole.
    landed_repo_key = next(iter(subject.landed), subject.repo)
    # An unread subject has no tree for it. The decision below refuses that one.
    landed_tree_sha = {**subject.above, **subject.judged}.get(landed_repo_key, "")
    if subject.landed:
        # The full ID is what is recorded and commented, however much of it was typed.
        landed_sha = subject.commits.get(landed_repo_key, landed_sha)
    changed = _changed_meanwhile(str(item["id"]), call.command())
    # The subject was worked out from the first read, and the decision made its own.
    if decision["item_version"] != item["version"]:
        raise changed
    rests_on = _rests_on(subject, decision)
    parity_codes: list[str] = []
    mandatory = False
    if decision["ok"]:
        projection = subject.projection(
            config,
            ws,
            {**item, "landed_on": {**item["landed_on"], **decision["lines"]}},
            start_heads,
            said,
            now=ts,
            call=call,
        )
        mandatory = projection["mandatory"]
        # A terminal result can name this item's files. Other people's paths
        # and the full checkout inventory stay out of it and out of telemetry.
        decision["parity"] = {
            **projection,
            "warnings": [
                i
                for i in projection["warnings"]
                if i["code"]
                in {
                    "parity_source_retained",
                    "parity_item_changed_since",
                    "parity_item_unchanged",
                    "parity_work_elsewhere",
                }
            ],
        }
        if not projection["ok"]:
            decision["ok"] = False
            for issue in projection["issues"]:
                parity_codes.append(issue["code"])
                decision["reasons"].append(
                    f"{parity.describe(issue, full=True).rstrip('.')}."
                    f" Run `{issue['next_command']}`."
                )
            without_certification(decision, parity_codes)
        else:
            if not projection["enforce"]:
                without_certification(decision, ["parity_not_enforced"])
            # Which line the item has to be on is known only now, and what lacks with it.
            more = set(projection["work_elsewhere"]) - set(subject.work_elsewhere)
            only_now = subject._replace(work_elsewhere=sorted(more))
            as_closed = {**item, "status": target_status}
            without_certification(
                decision, _not_shown_to_be_in(only_now, as_closed, call)
            )
    # Last, so that a close which is refused anyway asks nobody. Also for `unverified_close`: with nothing against it,
    # that one closes like any other.
    looked = (
        look_at_ticket(item, older, colophon_bin)
        if decision["ok"] and item["colophon_key"]
        else None
    )
    parity_codes += hold_for_ticket(config, decision, item, looked)
    kept = _keep_certification(decision, item, last)
    if not decision["ok"]:
        if not unverified_close or mandatory:
            required = ui_proof.deployments_required(ws, purpose="land")
            _keep_required(config, ws, required)
            telemetry.record(
                config,
                ws,
                actor,
                "work_done_blocked",
                ok=False,
                meta={
                    "work_id": item["id"],
                    "reasons": (parity_codes or decision["reasons"])[:4],
                },
                now=ts,
            )
            stays = f"{item['id']} stays closed as it was: {item['status']}."
            if item["certified_cached"] and decision.get("rejections"):
                # An older version recorded one and left the certificate, or it came in
                # between the last look and the write of the close.
                against = receipts.recorded_against(config, ws, decision["rejections"])
                with without_certificates(config, ws, against, only=item["id"]):
                    pass
                with open_db(config, ws) as conn:
                    live = conn.execute(
                        "SELECT certified FROM work_items WHERE id=?", (item["id"],)
                    ).fetchone()
                if not live["certified"]:
                    stays += " It was certified, and a rejection has taken that."
            return {
                "ok": False,
                "certified": False,
                **settings_warning,
                "unverified_close": False,
                "status": item["status"],
                "work_id": item["id"],
                "colophon_key": item["colophon_key"],
                "decision": decision,
                "reasons": [
                    *cast(list[str], decision["reasons"]),
                    *([stays] if is_closed(item) else []),
                ],
                "comment_posted": False,
                "queued_sync": False,
                "released": {"radar_claims": 0, "locks": 0, "migrations": 0},
            }
        clean_reason = " ".join(unverified_reason.split()).strip()
        if not clean_reason:
            raise HarnessError(
                "unverified_close_reason_required",
                detail={"hint": "Provide a non-empty --reason for --unverified-close."},
            )
        final_status = "closed_unverified"
        is_certified = False
        effective_note = f"[CLOSED UNVERIFIED — NOT CERTIFIED: {clean_reason}]" + (
            f" {note.strip()}" if note.strip() else ""
        )
    else:
        final_status = target_status
        is_certified = bool(decision.get("certified_eligible", False))
        effective_note = note

    ws_cfg = colophon_tickets.read_workspace_config(ws)
    target_transition = (
        ""
        if final_status == "closed_unverified"
        else (
            transition.strip()
            or str(ws_cfg.get("land_transition", "")).strip()
            or meta.get("land_transition", "").strip()
        )
    )
    receipt_summary: dict[str, Any] | None = None
    if item["last_receipt_id"]:
        stored_rcpt = receipts.get_receipt(config, ws, str(item["last_receipt_id"]))
        if stored_rcpt is not None:
            receipt_summary = {
                "receipt_id": stored_rcpt["receipt_id"],
                "tree_sha": stored_rcpt["tree_sha"],
                "run_tests": bool(stored_rcpt["run_tests"]),
                "cached": False,
            }
        else:
            receipt_summary = {
                "receipt_id": item["last_receipt_id"],
                "tree_sha": item["last_tree_sha"],
                "run_tests": False,
                "cached": False,
            }
    vis_rcpt: dict[str, Any] | None = None
    wt_rcpt = cast(dict[str, Any] | None, decision.get("evaluator_receipt"))
    identity_source = str(decision["evaluator_identity_source"])
    if landed_tree_sha and landed_repo_key:
        vis_rcpt = receipts.latest_visual_receipt(
            config, ws, repo=landed_repo_key, tree_sha=landed_tree_sha
        )
    elif receipt_summary and receipt_summary.get("tree_sha"):
        vis_rcpt = receipts.latest_visual_receipt(
            config, ws, tree_sha=str(receipt_summary["tree_sha"])
        )
    comment_body = _format_receipt_comment(
        action="close-unverified" if final_status == "closed_unverified" else "land",
        item=item,
        receipt=receipt_summary,
        visual_receipt=vis_rcpt,
        walkthrough_receipt=wt_rcpt,
        review_ref=item["last_review_ref"],
        landed_sha=landed_sha,
        note=effective_note,
    )
    colophon_tickets.ensure_no_leaks([("land_comment", comment_body)], ruleset=ruleset)

    comment_posted = False
    transitioned_to = ""
    expected_col_ws = str(item.get("colophon_workspace_id") or "")
    ticket_warnings: list[dict[str, str]] = []
    op: dict[str, Any] = dict(
        ticket=item["colophon_key"],
        colophon_workspace_id=expected_col_ws,
        body=comment_body,
        transition=target_transition,
        ts=ts,
        close_version=item["version"] + 1,
    )
    _mark_close(op)
    unseen = (
        ticket_marks.Unseen(config.state, item["ticket_mark"])
        if looked and looked.unreached and final_status != "closed_unverified"
        else None
    )
    if item["colophon_key"] and not item["pending_sync"]:
        status = colophon_tickets.whoami(binary=colophon_bin)
        if status.authenticated and status.tickets_enabled:
            _assert_colophon_workspace_match(
                expected_col_ws, status.workspace_id, work_id=str(item["id"])
            )
            try:
                _freeze(
                    op,
                    item["colophon_key"],
                    status,
                    ts,
                    older=older,
                    mine=unseen,
                )
            except HarnessError as exc:
                ticket_warnings.append(
                    _ticket_failure(
                        "issue_view",
                        exc,
                        ruleset,
                        ticket=item["colophon_key"],
                        transition_not_applied=target_transition,
                    )
                )
    # Read strictly, so settings that require nothing any more take the mark away.
    required = ui_proof.deployments_required(ws, purpose="land")
    # What was judged can have changed since: a file, a verdict, a run, the settings.
    # So it is judged once more, last of all, and the close is written for that. Git and
    # this store share no lock: between this reading and the write a moment stays.
    closed, latest = judge(int(time.time()) if now is None else now)
    if latest["item_version"] != item["version"]:
        raise changed
    now_on = _rests_on(closed, latest)
    moved = [
        name
        for name in {**rests_on, **now_on}
        if rests_on.get(name) != now_on.get(name)
    ]
    # For other files the evidence is another one too. That follows, and is no cause.
    what = [name for name in moved if name != _EVIDENCE]
    # Asked the same way both times, so what is new in its other places came in between.
    # What is gone from there since keeps nothing open.
    if not what and (
        set(closed.stops) - set(subject.stops)
        or set(closed.work_elsewhere) - set(subject.work_elsewhere)
    ):
        what = ["what lies in the item's other places"]
    if what or moved:
        raise _changed_meanwhile(str(item["id"]), call.command(), what or moved)
    # The close is written first, and only for the version that was judged. The ticket
    # call is in the item's queue from then on. It is made, and the claims are released,
    # only after that: a close that lost a race has done nothing.
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        live_row = conn.execute(
            "SELECT * FROM work_items WHERE id = ? AND version = ?",
            (item["id"], item["version"]),
        ).fetchone()
        if live_row is None:
            raise changed
        pending = _stored_ops(live_row)
        for prior in pending:
            if prior.get("op") != "land_v2" or not is_closed(item):
                continue
            if "attempted_at" in prior and item["status"] == final_status:
                raise LocalRefusal(
                    "work_ticket_pending", _waiting(prior, owner=item["thread_id"])
                )
        _mark_required(conn, required)
        conn.execute(
            """UPDATE work_items
               SET status=?,
                   certified=?,
                   landed_sha=CASE WHEN ? != '' THEN ? ELSE landed_sha END,
                   pending_sync_json=?,
                   synced=0,
                   version=version + 1,
                   judged_version=version + 1,
                   updated_at=?
               WHERE id=?""",
            (
                final_status,
                1 if is_certified else 0,
                landed_sha.strip(),
                landed_sha.strip(),
                _ops_json([*pending, op]),
                ts,
                item["id"],
            ),
        )
        _record_other_thread(
            conn,
            item["id"],
            actor,
            "done" if target_status == "done" else "land",
            allow_cross_thread,
            ts,
        )
        event = conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) VALUES(?, ?, ?, ?, ?)",
            (
                item["id"],
                "closed_unverified" if final_status == "closed_unverified" else "land",
                f"{final_status} {item['id']} sha={landed_sha or 'n/a'} certified={is_certified} transition={target_transition or 'none'}",
                json.dumps(
                    {
                        "certified": is_certified,
                        "close": call.command(),
                        "basis": {
                            "trees": closed.judged,
                            **({"above": closed.above} if closed.above else {}),
                            "commits": closed.commits,
                            # What the next close means where it names none.
                            "named": {
                                member: commit
                                for member, commit in closed.commits.items()
                                if member in {*said.named, *closed.landed}
                            },
                            "lines": latest["lines"],
                            "evaluation": latest["certification"]["basis"].get(
                                "evaluation", {}
                            ),
                            "proof": latest["proof"],
                            # What a certificate that is kept rests on.
                            **{k: kept[k] for k in ("evaluation", "proof") if kept},
                        },
                        "deployment_matches": decision.get("deployment_matches", {}),
                        "evaluator_identity_source": identity_source,
                        "unverified_reason": unverified_reason.strip()
                        if final_status == "closed_unverified"
                        else "",
                    }
                ),
                ts,
            ),
        ).lastrowid
        # Whoever gave the item away keeps what is theirs, and so does whoever takes it
        # over while the ticket call runs.
        owners = _owners(conn, item["id"])
        if still is not None and (left := still()):
            # What was written above goes with it.
            raise LocalRefusal(
                "root_left_landing", left, detail={"work_id": str(item["id"])}
            )

    stop: BaseException | None = None
    if "attempted_at" in op:
        try:
            _send_close(op, ruleset, colophon_bin)
            with open_db(config, ws, write=True) as conn:
                _drop_op(conn, str(item["id"]), op)
            transitioned_to = op["transition"]
            comment_posted = True
            ids = {id_ for owner in owners for id_ in radar.owner_ids(owner)}
            held = unseen.held if unseen else looked.held if looked else None
            ticket_warnings += _leave(
                item["colophon_key"], ids, held, ruleset, colophon_bin
            )
        except colophon_tickets.TicketCallError as exc:
            if _take_back_close(config, ws, item, op, exc, event=event, now=ts):
                raise
            ticket_warnings.append(_ticket_failure("close", exc, ruleset))
        except HarnessError, OSError:
            ticket_warnings.append(
                dict(
                    call="close",
                    code="colophon_answer_unknown",
                    reason=_waiting(op, owner=item["thread_id"]),
                )
            )
        except BaseException as exc:
            stop = exc

    release_repos = sorted(
        subject.landed
        or subject.trees
        or {subject.repo or str(item.get("repo") or "").strip()} - {""}
    )
    released = {"radar_claims": 0, "locks": 0, "migrations": 0}
    if release_resources:
        for owner in owners:
            of_this_id = _release_thread_resources(
                config,
                ws,
                owner,
                cast(list[str], item["files"]),
                repos=release_repos,
                now=ts,
            )
            released = {kind: n + of_this_id[kind] for kind, n in released.items()}

    if stop is not None:
        raise stop
    telemetry.record(
        config,
        ws,
        actor,
        "work_closed_unverified"
        if final_status == "closed_unverified"
        else "work_landed",
        ok=(final_status != "closed_unverified"),
        meta={
            "work_id": item["id"],
            "colophon_synced": comment_posted,
            "transitioned": bool(transitioned_to),
            "certified": is_certified,
            "evaluator_identity_source": identity_source,
            "released": released,
        },
        now=ts,
    )
    return {
        "ok": True,
        "certified": is_certified,
        **settings_warning,
        "evaluator_identity_source": identity_source,
        "unverified_close": final_status == "closed_unverified",
        "status": final_status,
        "work_id": item["id"],
        "colophon_key": item["colophon_key"],
        "landed_sha": landed_sha,
        "decision": decision,
        "reasons": list(cast(list[str], decision.get("reasons", []))),
        "comment_posted": comment_posted,
        "transitioned_to": transitioned_to,
        "queued_sync": not comment_posted,
        "ticket_delivery": _waiting(
            op, item["id"], str(item.get("thread_id") or "").strip()
        )
        if (item["colophon_key"] or expected_col_ws) and not comment_posted
        else "",
        "released": released,
        "ticket_warnings": ticket_warnings,
    }


def done_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    note: str = "",
    transition: str = "",
    release_resources: bool = True,
    require_proof: bool = False,
    require_walkthrough: bool = False,
    require_evaluator: bool = False,
    expected_environment: str = "",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    unverified_close: bool = False,
    unverified_reason: str = "",
    allow_cross_thread: bool = False,
    on_screen: bool = False,
    older: ticket_marks.MoreComments | None = None,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Complete a work item through the single shared completion decision, releasing resources in O(1) SQL."""
    return land_work(
        config,
        workspace,
        actor,
        work_id=work_id,
        landed_sha="",
        note=note,
        transition=transition,
        release_resources=release_resources,
        require_proof=require_proof,
        require_walkthrough=require_walkthrough,
        require_evaluator=require_evaluator,
        expected_environment=expected_environment,
        expected_frontend_sha=expected_frontend_sha,
        expected_backend_sha=expected_backend_sha,
        expected_deployment_id=expected_deployment_id,
        unverified_close=unverified_close,
        unverified_reason=unverified_reason,
        allow_cross_thread=allow_cross_thread,
        target_status="done",
        on_screen=on_screen,
        older=older,
        ruleset=ruleset,
        colophon_bin=colophon_bin,
        now=now,
    )


def _op_identity(op: dict[str, Any]) -> str:
    """Stable identity for acknowledging a single queued outbox operation."""
    oid = str(op.get("op_id", "")).strip()
    if oid:
        return oid
    return _idempotency_key(json.dumps(op, sort_keys=True, separators=(",", ":")))


# harness: commands-about ticket
def sync_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    project_key: str = "",
    limit: int = 50,
    refresh_remote: bool = True,
    settle: str | None = None,
    allow_cross_thread: bool = False,
    note: str | None = None,
    older: ticket_marks.MoreComments | None = None,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Flush bounded offline-queued Colophon ops with versioned acknowledgements and batched remote refresh."""
    acting(config, workspace)
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    if allow_cross_thread or settle is not None or note is not None:
        ref, note = (settle or "").strip(), (note or "").strip()
        if not ref or not note or not actor.thread_id:
            raise HarnessError("work_settlement_requires_reference_and_note")
        colophon_tickets.ensure_no_leaks([("note", note)], ruleset=ruleset)
        with open_db(config, ws, write=True) as db:
            rows = db.execute(
                """SELECT w.*, j.value AS operation FROM work_items w
                CROSS JOIN json_each(w.pending_sync_json) j
                WHERE w.synced=0 AND w.pending_sync_json!='[]'
                AND j.value->>'op' IN ('land','land_v2')
                AND coalesce(j.value->>'ref',CASE WHEN j.value->>'op'='land' THEN j.value->>'op_id' END,nullif(w.colophon_key,''),w.id)=?
                LIMIT 2""",
                (ref,),
            ).fetchall()
            if len(rows) != 1:
                raise HarnessError("work_close_not_unique_or_owned")
            wid = rows[0]["id"]
            if not allow_cross_thread and not _caller_owns(db, wid, actor):
                command = shlex.join(
                    [
                        "harness",
                        "work",
                        "sync",
                        "--workspace",
                        str(ws),
                        "--settle",
                        ref,
                        f"--note={note}",
                        "--allow-cross-thread",
                    ]
                )
                raise LocalRefusal(
                    "work_close_owner",
                    f"Owner {rows[0]['thread_id'] or 'unassigned'}. To settle on their behalf, run {command}",
                )
            _record_other_thread(
                db, wid, actor, "sync --settle", allow_cross_thread, ts
            )
            _drop_op(db, wid, json.loads(rows[0]["operation"]))
            db.execute(
                "INSERT INTO work_events(work_id,kind,summary,meta_json,created_at) VALUES(?,'ticket_settled',?,?,?)",
                (wid, note, json.dumps(dict(ref=ref, actor=actor.thread_id)), ts),
            )
        return {"ok": True, "settled": ref}
    page_limit = max(1, min(200, limit))
    status = colophon_tickets.whoami(binary=colophon_bin)
    empty = dict(synced_items=0, refreshed=0)
    if not (status.authenticated and status.tickets_enabled):
        reason = status.reason or "colophon not authenticated"
        return dict(ok=False, connected=False, reason=reason, **empty)
    live_col_ws = status.workspace_id.strip()
    ticket_warnings: list[dict[str, str]] = []
    projects: list[dict[str, str]] = []
    try:
        projects = colophon_tickets.list_projects(binary=colophon_bin)
    except colophon_tickets.TicketCallError as exc:
        ticket_warnings.append(_ticket_failure("project_list", exc, ruleset))
    if db_path(config, ws).is_file():
        # Contracts from before there were marks.
        with open_db(config, ws, write=True) as conn:
            _queue_marks(conn, ts, limit=page_limit)
    with open_db(config, ws, write=False) as ro_conn:
        if ro_conn is None:
            return dict(
                ok=True, connected=True, ticket_warnings=ticket_warnings, **empty
            )
        meta = _read_meta(ro_conn)

        def page(cursor: str, where: str) -> list[sqlite3.Row]:
            # Seek in the matching partial index, wrapping only after its last row.
            after = (
                int(meta.get(cursor + "_cursor_ts", "0") or "0"),
                meta.get(cursor + "_cursor_id", ""),
            )
            query = "SELECT * FROM work_items WHERE " + where
            order = " ORDER BY updated_at,id LIMIT ?"
            rows = ro_conn.execute(
                query + " AND (updated_at,id)>(?,?)" + order, (*after, page_limit)
            ).fetchall()
            return rows or ro_conn.execute(query + order, (page_limit,)).fetchall()

        pending_rows = [
            _row_to_stored_item(r)
            for r in page("pending", "synced=0 AND pending_sync_json!='[]'")
        ]
        active = (
            "status NOT IN ('done','landed','closed_unverified') AND colophon_key!=''"
        )
        active_synced_rows = (
            [_row_to_item(r) for r in page("refresh", active)] if refresh_remote else []
        )

    default_proj, _ = colophon_tickets.discover_project(
        ws, explicit=project_key, saved=meta.get("project_key", ""), projects=projects
    )
    bound_ws_meta = meta.get("colophon_workspace_id", "").strip()
    _record_first_sends(config, ws, pending_rows, ts)

    synced_items = 0
    refreshed = 0
    errors: list[str] = []
    # One entry per `errors` line, in the same order, with Colophon's reason where a ticket call failed
    # and the commands that supply what it asked for.
    error_details: list[dict[str, Any]] = []
    # At most one configuration read per project per command, and only after Colophon named missing fields.
    requirements_seen: dict[str, colophon_tickets.ProjectRequirements | None] = {}
    own_ids = _ids_of(actor)

    def another_threads(item: Mapping[str, Any]) -> bool:
        """True when the printed command needs the cross-thread option: the item's stored thread is not the
        caller. Read from the page in memory; an owner known only by an earlier ID is told the option too,
        which it may always pass."""
        owner = _stored_owner(item.get("thread_id"))
        return bool(owner) and owner not in own_ids

    def fail(scope: str, code: str, **detail: Any) -> None:
        errors.append(f"{scope}: {code}")
        error_details.append(
            {"scope": scope, "code": code, "reason": "", "hints": [], **detail}
        )

    # Keep one acknowledgement set per item across the FIFO pass and the reserved sends.
    delivered: dict[str, tuple[str, str, set[str]]] = {}
    closes: dict[str, tuple[dict[str, Any], str, dict[str, str] | None]] = {}
    reservations: dict[str, list[Any]] = {}
    failures: dict[str, dict[str, Any]] = {}
    superseded: dict[str, str] = {}
    # 1. Deliver bounded pending operations in FIFO order (globally capped at `page_limit` total ops!).
    ops_budget = page_limit
    for item in pending_rows:
        if ops_budget <= 0:
            break
        wid = str(item["id"])
        ckey = item["colophon_key"]
        pkey = item["project_key"] or default_proj
        item_col_ws = str(item.get("colophon_workspace_id") or bound_ws_meta).strip()
        if item_col_ws and (not live_col_ws or item_col_ws != live_col_ws):
            fail(wid, "colophon_workspace_mismatch")
            continue
        pending = list(cast(list[dict[str, Any]], item["pending_sync"]))
        acked_ids: set[str] = set()

        for index, op in enumerate(pending):
            if ops_budget <= 0:
                break
            kind = str(op.get("op", ""))
            op_id = _op_identity(op)
            op_col_ws = str(op.get("colophon_workspace_id") or item_col_ws).strip()
            if op_col_ws and (not live_col_ws or op_col_ws != live_col_ws):
                fail(wid, "colophon_workspace_mismatch", op=kind)
                break
            ops_budget -= 1
            try:
                if kind in _CREATE_OPS:
                    if ckey:
                        acked_ids.add(op_id)
                        continue
                    target_proj = str(op.get("project_key") or pkey).upper()
                    if not target_proj:
                        fail(
                            wid,
                            "missing_project_key",
                            op=kind,
                            reason=(
                                "the Colophon project list could not be read, so no project "
                                "could be matched to this workspace"
                                if any(
                                    w["call"] == "project_list" for w in ticket_warnings
                                )
                                else ""
                            ),
                        )
                        break
                    first_send = _first_possible_send(op)
                    if first_send and ts - first_send > _KEY_REPLAY_WINDOW_S:
                        raise HarnessError("work_create_key_expired")
                    created = _send_create(
                        op,
                        wid,
                        str(item["title"]),
                        meta,
                        pkey,
                        live_col_ws,
                        ruleset=ruleset,
                        colophon_bin=colophon_bin,
                    )
                    ckey = str(created["key"]).upper()
                    pkey = target_proj
                    # The owner, not whoever sends the queue. Of somebody else this can't say what they are.
                    ref = None if another_threads(item) else _worker_ref(actor)
                    if ref:
                        failure = _say_holder(
                            ckey, ref, created.get("version"), ruleset, colophon_bin
                        )
                        ticket_warnings += [failure] if failure else []
                    item_col_ws = item_col_ws or live_col_ws
                    acked_ids.add(op_id)
                elif kind == "comment" and ckey:
                    colophon_tickets.comment_issue(
                        ckey,
                        str(op.get("body", "")),
                        idempotency_key=_idempotency_key(
                            f"sync-comment:{ckey}:{op_id}"
                        ),
                        ruleset=ruleset,
                        binary=colophon_bin,
                    )
                    acked_ids.add(op_id)
                elif kind in ("land", "land_v2") and ckey:
                    judged = item["judged_version"]
                    current = (
                        is_closed(item) and op.get("close_version", judged) == judged
                    )
                    if kind == "land" and any(
                        q.get("op") in ("land", "land_v2") for q in pending[index + 1 :]
                    ):
                        current = False
                    unseen = (
                        ticket_marks.Unseen(config.state, item["ticket_mark"])
                        if item["status"] != "closed_unverified"
                        else None
                    )
                    action = _freeze(op, ckey, status, ts, current, older, unseen)
                    if action != "send":
                        if action == "superseded":
                            superseded[wid] = op_id
                        acked_ids.add(op_id)
                        break
                    op["close_version"] = item["judged_version"]
                    # A request that is only sent again has not read who holds the ticket, and leaves it.
                    held = unseen.held or {} if unseen else None
                    closes[wid] = op, item["thread_id"], held
                    reservations[wid] = [
                        item["version"],
                        _ops_json(pending[index:]),
                        item["judged_version"],
                        ckey,
                        pkey,
                        live_col_ws,
                    ]
                    break
                else:
                    # Dependent operation cannot run until remote key exists; stop FIFO replay for this item.
                    break
            except HarnessError as exc:
                failure = _ticket_failure(kind, exc, ruleset)
                hints: list[str] = []
                if kind in _CREATE_OPS:
                    proj = str(op.get("project_key") or pkey).upper()
                    if (
                        colophon_tickets.required_names(failure["reason"])
                        and proj not in requirements_seen
                    ):
                        requirements_seen[proj] = _read_requirements(
                            proj, status.binary, ruleset, ticket_warnings
                        )
                    hints = _create_failure_hints(
                        exc.code,
                        failure["reason"],
                        work_id=wid,
                        project=proj,
                        requirements=requirements_seen.get(proj),
                        ruleset=ruleset,
                        cross_thread=another_threads(item),
                    )
                code = exc.code
                if kind in ("land", "land_v2"):
                    if code == "work_transition_not_found":
                        code = f"transition_not_found:{op['transition']}"
                    if op.get("op_id"):
                        failures[op_id] = dict(
                            state=op.get("state", ""),
                            needs_decision=bool(op.get("needs_decision")),
                            elsewhere=bool(op.get("elsewhere")),
                        )
                    hints = [_waiting(op, ckey, item["thread_id"])]
                    kind = "land"
                fail(wid, code, op=kind, reason=failure["reason"], hints=hints)
                break

        delivered[wid] = ckey, pkey, acked_ids

    if closes:
        # Freeze the page and acknowledge its earlier creates/comments together.
        # A reopened or newly closed item cannot send an earlier owner's move.
        with open_db(config, ws, write=True) as db:
            owners = _owners_of(db, closes)
            reserved = {
                r[0]
                for r in db.execute(
                    """UPDATE work_items AS w SET
                pending_sync_json=j.value->>1,version=version+1,
                colophon_key=j.value->>3,project_key=j.value->>4,colophon_workspace_id=j.value->>5
                FROM json_each(?) j
                WHERE w.id=j.key AND w.version=j.value->>0 AND w.judged_version=j.value->>2
                RETURNING id""",
                    (json.dumps(reservations),),
                )
            }
        for wid, (op, owner, held) in closes.items():
            if wid not in reserved:
                fail(
                    wid,
                    "work_item_changed",
                    op="land",
                    hints=[_waiting(op, owner=owner)],
                )
                continue
            try:
                _send_close(op, ruleset, colophon_bin)
            except HarnessError as exc:
                if isinstance(exc, colophon_tickets.TicketCallError):
                    op["state"] = "closed here, ticket service refused the request"
                    stale = exc.reason.startswith(
                        f"{op['ticket']} changed since you read it (version "
                    )
                    failures[op["op_id"]] = dict(state=op["state"], stale=stale)
                fail(
                    wid,
                    exc.code,
                    op="land",
                    reason=_ticket_failure("land", exc, ruleset)["reason"],
                    hints=[_waiting(op, owner=owner)],
                )
            else:
                delivered[wid][2].add(op["op_id"])
                ticket_warnings += _leave(
                    op["ticket"],
                    {id_ for one in owners[wid] for id_ in radar.owner_ids(one)},
                    held,
                    ruleset,
                    colophon_bin,
                )

    def advance(conn: sqlite3.Connection, prefix: str, last: dict[str, Any]) -> None:
        conn.executemany(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [
                (prefix + "_cursor_ts", str(last["updated_at"])),
                (prefix + "_cursor_id", last["id"]),
            ],
        )

    if pending_rows:
        # Merge against the live queues so a concurrent close or hand-in survives.
        with open_db(config, ws, write=True) as conn:
            updates: dict[str, list[Any]] = {}
            events: list[str] = []
            for row in conn.execute(
                "SELECT * FROM work_items WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(list(delivered)),),
            ):
                wid = row["id"]
                ckey, pkey, acked = delivered[wid]
                current_ops = _stored_ops(row)
                left: list[dict[str, Any]] = []
                for queued in current_ops:
                    oid = _op_identity(queued)
                    if oid == superseded.get(wid):
                        events.append(wid)
                    if oid not in acked:
                        left.append({**queued, **failures.get(oid, {})})
                if left != current_ops:
                    updates[wid] = [ckey, pkey, _ops_json(left)]
                synced_items += bool(acked)
            if events:
                conn.execute(
                    """INSERT INTO work_events(work_id,kind,summary,created_at)
                    SELECT value,'ticket_superseded','Earlier close was not sent',? FROM json_each(?)""",
                    (ts, json.dumps(events)),
                )
            if updates:
                conn.execute(
                    """UPDATE work_items AS w SET
                    colophon_key=coalesce(nullif(colophon_key,''),j.value->>0),
                    project_key=coalesce(nullif(project_key,''),j.value->>1),
                    colophon_workspace_id=coalesce(nullif(colophon_workspace_id,''),?),
                    synced=(j.value->>2='[]' AND (colophon_key!='' OR j.value->>0!='')),
                    pending_sync_json=j.value->>2,version=version+1,updated_at=MAX(updated_at,?)
                    FROM json_each(?) j WHERE w.id=j.key""",
                    (live_col_ws, ts, json.dumps(updates)),
                )
            advance(conn, "pending", pending_rows[-1])

    # 2. Batched remote status refresh with deterministic keyed pagination across active items only!
    if refresh_remote and active_synced_rows:
        by_project: dict[str, list[dict[str, Any]]] = {}
        for item in active_synced_rows:
            item_ws = str(item.get("colophon_workspace_id") or bound_ws_meta).strip()
            if item_ws and (not live_col_ws or item_ws != live_col_ws):
                continue
            pkey = str(item["project_key"] or default_proj).upper()
            if pkey:
                by_project.setdefault(pkey, []).append(item)
        status_updates: list[tuple[str, int, str, int]] = []
        for pkey, items in by_project.items():
            try:
                remote_issues = colophon_tickets.list_issues(
                    pkey, limit=100, binary=colophon_bin
                )
            except colophon_tickets.TicketCallError as exc:
                # A refused refresh was silent before; it stays out of `errors` so `ok` and the exit code hold.
                ticket_warnings.append(
                    _ticket_failure("issue_list", exc, ruleset, project=pkey)
                )
                continue
            except HarnessError as exc:
                fail(f"project:{pkey}", exc.code)
                continue
            by_key = {
                str(iss.get("key", "")).upper(): str(iss.get("status", ""))
                for iss in remote_issues
                if iss.get("key")
            }
            for item in items:
                live_st = by_key.get(str(item["colophon_key"]).upper())
                if live_st:
                    refreshed += 1
                    # Separate `remote_status` from verified local `status` so a remote Colophon
                    # status change can NEVER mark local work `done` or `landed` without proof!
                    if live_st != item.get("remote_status", ""):
                        status_updates.append(
                            (live_st, ts, item["id"], int(item["version"]))
                        )
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            if status_updates:
                conn.executemany(
                    """UPDATE work_items
                       SET remote_status=?, version=version + 1, updated_at=MAX(updated_at, ?)
                       WHERE id=? AND version=? AND status NOT IN ('done', 'landed', 'closed_unverified')""",
                    status_updates,
                )
            advance(conn, "refresh", active_synced_rows[-1])

    telemetry.record(
        config,
        ws,
        actor,
        "work_synced",
        ok=not errors,
        count=synced_items,
        meta={"refreshed": refreshed, "errors": len(errors)},
        now=ts,
    )
    return {
        "ok": not errors,
        "connected": True,
        "synced_items": synced_items,
        "refreshed": refreshed,
        "errors": errors,
        "error_details": error_details,
        "ticket_warnings": ticket_warnings,
    }


def read_summary(config: paths.HarnessPaths, workspace: Path) -> dict[str, Any] | None:
    """Fast read-only peek for `harness brief` (0ms when work DB does not exist)."""
    try:
        folder, kept = items_around(config, workspace, 5)
    except sqlite3.Error, OSError, HarnessError:
        folder, kept = workspace, []
    rows, waiting = _open_and_waiting(config, workspace)
    rows += kept
    if not rows:
        return {"waiting_tickets": waiting} if waiting else None
    unsynced = sum(1 for r in rows if int(r["synced"]) == 0)
    top = rows[0]
    return {
        "active_count": len(rows),
        "waiting_tickets": waiting,
        "unsynced": unsynced,
        "top_id": str(top["colophon_key"] or top["id"]),
        "top_title": str(top["title"])[:80],
        "top_status": str(top["status"]),
        "kept_for": str(folder) if kept else "",
        "kept_count": len(kept),
    }


def _open_and_waiting(
    config: paths.HarnessPaths, workspace: Path
) -> tuple[list[sqlite3.Row], list[str]]:
    path = db_path(config, workspace)
    if not path.is_file():
        return [], []
    try:
        conn = files.open_sqlite(path, timeout=1.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return [], []
    try:
        rows = conn.execute(
            "SELECT id, colophon_key, title, status, synced FROM work_items "
            "WHERE status NOT IN ('done', 'landed', 'closed_unverified') "
            "ORDER BY updated_at DESC, id DESC LIMIT 5"
        ).fetchall()
        return rows, waiting_tickets(conn)
    except sqlite3.Error:
        return [], []
    finally:
        conn.close()


# How many of a thread's open items are read to tell which one some paths belong to: ten
# times the most that any thread was seen to hold.
OPEN_ITEMS_READ: Final = 20


def open_items_for_thread(
    config: paths.HarnessPaths, workspace: Path, thread_id: str
) -> list[dict[str, Any]]:
    """The open work items one thread owns, newest first, in one read.

    The first is the item in hand. With more than `OPEN_ITEMS_READ` in the answer there
    can be others that are not in it, so nothing can be told from the rest.
    """
    if not thread_id:
        return []
    with open_db(config, workspace, write=False) as conn:
        rows = _open_rows(conn, radar.owner_ids(thread_id))
    return [_row_to_item(row) for row in rows]


def _open_rows(
    conn: sqlite3.Connection | None, threads: Iterable[str]
) -> list[sqlite3.Row]:
    if conn is None:
        return []
    # One look-up in `work_active_thread` for each ID of the thread, so that its closed
    # items are not walked. That index answers only where the statuses are written out
    # as it has them. Asked for all IDs in one list, SQLite takes `work_items_thread`
    # instead, which holds every item the thread ever had.
    return conn.execute(
        """SELECT w.* FROM json_each(?1) j CROSS JOIN work_items w ON w.id IN (
             SELECT id FROM work_items WHERE thread_id=j.value
               AND status NOT IN ('done', 'landed', 'closed_unverified')
             ORDER BY updated_at DESC, id DESC LIMIT ?2)
           ORDER BY w.updated_at DESC, w.id DESC LIMIT ?2""",
        (json.dumps(sorted(threads)), OPEN_ITEMS_READ + 1),
    ).fetchall()


def open_names(
    config: paths.HarnessPaths, store: Path, threads: Iterable[str]
) -> list[tuple[str, str, list[str]]]:
    """Key, title and files of the open items in one store that these threads own, newest first.

    Only to name them. So it reads a store of another version, or with a damaged row, as far as these three go.
    """
    with _open_store(config, store) as conn:
        rows = _open_rows(conn, threads)
    found: list[tuple[str, str, list[str]]] = []
    for row in rows:
        has = row.keys()
        key, title, files = (
            str((row[name] if name in has else "") or "")
            for name in ("colophon_key", "title", "files_json")
        )
        try:
            listed: object = json.loads(files)
        except ValueError:
            listed = []
        named = cast(list[object], listed) if isinstance(listed, list) else []
        title = " ".join(title.split())
        found.append((key or str(row["id"]), title, [str(one) for one in named]))
    return found


# ---------------------------------------------------------------------------
# Versioned Immutable Sprint Contracts, Derived Proof & Shared Completion Gate
# ---------------------------------------------------------------------------


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _validate_reference_uri(kind: str, uri: str) -> tuple[str, str]:
    """Validate an explicitly approved reference (local file or HTTP(S) URL) and return `(clean_uri, sha256)`."""
    from harness_core import ui_proof

    clean_uri = uri.strip()
    if not clean_uri:
        raise HarnessError("invalid_reference_uri", detail={"kind": kind})
    if kind in ("spec_url", "preview_url") or clean_uri.startswith(
        ("http://", "https://")
    ):
        validated = ui_proof.validate_http_url(clean_uri, field="reference_uri")
        return validated, ""
    if kind in ("screenshot", "doc", "attachment"):
        p = Path(clean_uri).expanduser()
        if p.is_symlink() or not p.is_file():
            raise HarnessError(
                "reference_file_not_found", detail={"path": clean_uri, "kind": kind}
            )
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        return str(p.resolve()), digest
    raise HarnessError("invalid_reference_kind", detail={"kind": kind})


# What an approver's refusal says. Error text carries tokens only: a script reads the
# token, and `approver_remedy` gives a person the sentence.
_APPROVER_REMEDY: Final = {
    "approver": "a_thread_that_has_not_worked_on_this_item_in_any_role",
    "qualifies": "a_reviewer_or_evaluator_that_only_judged_it_or_another_lead",
}


# What a refused change would have weakened: the token a script reads, the words a person reads.
_WEAKENING: Final = {
    "criterion_removed_or_made_optional": "removes it or makes it optional",
    "proof_class_weakened": "weakens or swaps its kind of proof",
    "criterion_text_rewritten": "rewrites its text",
    "criterion_invariant_changed": "drops or changes its invariant",
    "criterion_route_changed": "drops or changes its route",
    "invariant_removed_or_changed": "removes or changes it",
}


def _weakening(
    conflict: Mapping[str, str], weakening: str, **named: str
) -> HarnessError:
    """One refusal for every way to weaken a contract: what, on which criterion or invariant, and by whom."""
    return HarnessError(
        "contract_weakening_rejected",
        detail={**conflict, "weakening": weakening, **named},
    )


def approver_remedy(error: HarnessError) -> str:
    """The sentence for a refused approver: what the change would weaken, what the caller is recorded as, and who may approve."""
    detail = error.detail
    what = _WEAKENING.get(str(detail.get("weakening")), "")
    changed = ""
    if what:
        kind = "Required criterion" if "criterion" in detail else "Invariant"
        name = str(detail.get("criterion") or detail.get("invariant_id") or "")
        # A name that is not a plain token does not survive in error text.
        subject = kind if name in ("", "redacted") else f"{kind} {name}"
        classes = (
            f" ({detail['old_proof_class']} to {detail['new_proof_class']})"
            if "new_proof_class" in detail
            else ""
        )
        changed = f"{subject}: this change {what}{classes}. "
    roles = str(error.detail.get("caller_roles") or "")
    was = (
        "This caller is recorded on this item, now or earlier, under one of its IDs,"
        f" as: {roles.replace('.', ', ')}."
        if roles
        else ""
    )
    return (
        f"{changed}{was} A waiver or a weaker contract needs a thread that has not worked on this"
        " item in any role: the group's reviewer, an evaluator that only judged it, or"
        " another lead."
    ).strip()


def _item_parties(
    conn: sqlite3.Connection, wid: str, submitter: radar.Actor | None = None
) -> list[sqlite3.Row]:
    """Everyone with a hand in the item: each ID recorded for it, its role, and what it saved about itself.

    A party is every ID recorded for it on this item. Where producers were recorded
    their rows are read as they are. An item's stored owner and its contract authors
    count too, with the host the owner's row names and no model: for an item from
    before producer rows that is all that can be known. One read, inside the caller's
    transaction, however many IDs there are. A row can come back twice (a thread that
    wrote two contracts): every reader takes the rows as a set. `submitter` is who is
    handing the item in now, and is recorded for it once that is taken.
    """
    joins = (
        " UNION ALL SELECT value, 'submitter', ?2, ?3, ?4, '[]' FROM json_each(?5)"
        if submitter is not None
        else ""
    )
    named = (
        (
            submitter.provider,
            _author_model(),
            submitter.thread_id,
            json.dumps(sorted(radar.actor_ids(submitter))),
        )
        if submitter is not None
        else ()
    )
    columns = {
        str(r["name"]) for r in conn.execute("PRAGMA table_info(work_producers)")
    }
    # A producer table an older build made names neither who acted nor when.
    acted = "actor_thread" if "actor_thread" in columns else "''"
    seen = "seen_json" if "seen_json" in columns else "'[]'"
    produced, recorded = "", ""
    if columns:
        produced = (
            f"SELECT thread_id, role, provider, model, {acted} AS actor_thread,"
            f" {seen} AS seen_json FROM work_producers WHERE work_id=?1 UNION ALL "
        )
        recorded = (
            " AND NOT EXISTS (SELECT 1 FROM work_producers p WHERE p.work_id=?1"
            " AND p.role='owner' AND p.thread_id=w.thread_id AND p.provider=w.provider)"
        )
    return conn.execute(
        f"""{produced}SELECT author_thread AS thread_id, 'contract' AS role, '' AS provider,
                   '' AS model, '' AS actor_thread, '[]' AS seen_json
              FROM work_contracts WHERE work_id=?1
            UNION ALL SELECT w.thread_id, 'owner', w.provider, '', '', '[]'
              FROM work_items w WHERE w.id=?1{recorded}{joins}""",
        (wid, *named),
    ).fetchall()


def _hands(parties: Sequence[sqlite3.Row]) -> set[tuple[str, str]]:
    """Each ID with a hand in the item and the role it had."""
    return {(str(r["thread_id"]), str(r["role"])) for r in parties}


def item_hands(
    config: paths.HarnessPaths, workspace: Path, work_id: str
) -> frozenset[str]:
    """Every ID recorded for anyone with a hand in the item, whatever the role."""
    with open_db(config, workspace.resolve()) as conn:
        if conn is None:
            return frozenset()
        return frozenset(
            str(r["thread_id"]) for r in _item_parties(conn, work_id.strip())
        )


def item_producers(
    config: paths.HarnessPaths,
    workspace: Path,
    work_id: str,
    *,
    capture: Mapping[str, Any] | None = None,
) -> receipts.EvaluationProducers | None:
    """Who produced the item, as the one object a verdict is judged against. None when there is no such item.

    The item is named by its ID or its ticket. With `capture` its author counts too.
    """
    wid = work_id.strip()
    if not wid:
        return None
    with open_db(config, workspace.resolve()) as conn:
        if conn is None:
            return None
        conn.execute("BEGIN")
        found = conn.execute(
            "SELECT id FROM work_items WHERE id=? OR colophon_key=? LIMIT 1",
            (wid, wid.upper()),
        ).fetchone()
        if found is None:
            return None
        parties = _item_parties(conn, str(found["id"]))
    return receipts.item_producers(parties, capture=capture)


def _approver_conflict(
    conn: sqlite3.Connection, actor: radar.Actor, wid: str
) -> dict[str, str]:
    """Why this caller cannot approve a waiver or a weaker contract for the item. Empty when it can.

    The approver has had no hand in the item under any ID, in any role
    (`_item_parties`): the same set whose passes clear nothing for the item. Its IDs are
    read as every command reads them. A caller without one is refused.
    """
    ids = _ids_of(identified(actor))
    roles = sorted(
        {role for thread, role in _hands(_item_parties(conn, wid)) if thread in ids}
    )
    if not roles:
        return {}
    said = ".".join(roles)
    return {
        "caller_was": "recorded_on_this_item",
        # Error text carries tokens only. Roles are short names written by this module.
        "caller_roles": said if len(said) <= 64 else "several_roles",
        **_APPROVER_REMEDY,
    }


def define_contract(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    criteria: Sequence[Mapping[str, Any]] = (),
    invariants: Sequence[Mapping[str, Any]] = (),
    references: Sequence[Mapping[str, Any]] = (),
    approved_by: str = "",
    source_ref: str = "",
    replace: bool = False,
    allow_cross_thread: bool = False,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Create a new immutable contract generation (`active_contract_gen + 1`) using set-based SQL.

    Uses `INSERT ... SELECT FROM json_each(?)` so importing 1 or 1,000 criteria executes a
    constant number of SQL statements. Prevents an author from weakening or deleting required
    criteria from a previously approved contract generation without distinct re-approval.
    """
    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    clean_approver = approved_by.strip()

    model = _author_model()
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        item = _resolve_active_item(
            conn, actor, work_id, allow_cross_thread=allow_cross_thread
        )
        wid = str(item["id"])
        cur_gen = int(item.get("active_contract_gen", 0))
        next_gen = cur_gen + 1

        prev_contract = (
            conn.execute(
                "SELECT * FROM work_contracts WHERE work_id = ? AND generation = ?",
                (wid, cur_gen),
            ).fetchone()
            if cur_gen > 0
            else None
        )
        prev_criteria: list[dict[str, Any]] = []
        prev_invariants: list[dict[str, Any]] = []
        prev_references: list[dict[str, Any]] = []
        if cur_gen > 0:
            prev_criteria = [
                {
                    "code": str(r["code"]),
                    "text": str(r["text"]),
                    "proof_class": str(r["proof_class"]),
                    "required": bool(r["required"]),
                    "route": str(r["route"]),
                    "invariant_id": str(r["invariant_id"]),
                }
                for r in conn.execute(
                    "SELECT * FROM work_criteria WHERE work_id = ? AND generation = ? ORDER BY code ASC",
                    (wid, cur_gen),
                ).fetchall()
            ]
            prev_invariants = [
                {
                    "id": str(r["id"]),
                    "kind": str(r["kind"]),
                    "label": str(r["label"]),
                    "unit": str(r["unit"]),
                    "spec": json.loads(str(r["spec_json"])),
                    "route": str(r["route"]),
                    "observation_key": str(r["observation_key"]),
                }
                for r in conn.execute(
                    "SELECT * FROM work_invariants WHERE work_id = ? AND generation = ? ORDER BY id ASC",
                    (wid, cur_gen),
                ).fetchall()
            ]
            prev_references = [
                {
                    "id": str(r["id"]),
                    "kind": str(r["kind"]),
                    "label": str(r["label"]),
                    "uri": str(r["uri"]),
                    "sha256": str(r["sha256"]),
                    "source_ref": str(r["source_ref"]),
                }
                for r in conn.execute(
                    "SELECT * FROM work_references WHERE work_id = ? AND generation = ? ORDER BY id ASC",
                    (wid, cur_gen),
                ).fetchall()
            ]

        # Normalize & validate incoming criteria, invariants, and references.
        merged_crit_by_code: dict[str, dict[str, Any]] = (
            {} if replace else {c["code"]: dict(c) for c in prev_criteria}
        )
        next_ac_num = len(merged_crit_by_code) + 1
        existing_texts = {
            c["text"].strip().lower(): c["code"] for c in merged_crit_by_code.values()
        }
        for raw_c in criteria:
            text = " ".join(str(raw_c.get("text", "")).split()).strip()
            if len(text) < 5:
                raise HarnessError(
                    "trivial_acceptance_criterion",
                    detail={
                        "text": text,
                        "hint": "Acceptance criteria must be non-trivial (>=5 characters).",
                    },
                )
            pclass = str(raw_c.get("proof_class", "test")).strip().lower()
            if pclass not in _VALID_PROOF_CLASSES:
                raise HarnessError(
                    "invalid_proof_class",
                    detail={
                        "proof_class": pclass,
                        "expected": sorted(_VALID_PROOF_CLASSES),
                    },
                )
            req_flag = bool(raw_c.get("required", True))
            explicit_code = str(raw_c.get("code", "")).strip().upper()
            if not explicit_code:
                if text.lower() in existing_texts:
                    explicit_code = existing_texts[text.lower()]
                else:
                    while f"AC-{next_ac_num}" in merged_crit_by_code:
                        next_ac_num += 1
                    explicit_code = f"AC-{next_ac_num}"
                    next_ac_num += 1
            merged_crit_by_code[explicit_code] = {
                "code": explicit_code,
                "text": text,
                "proof_class": pclass,
                "required": req_flag,
                "route": str(raw_c.get("route", "")).strip(),
                "invariant_id": str(raw_c.get("invariant_id", "")).strip(),
            }
            existing_texts[text.lower()] = explicit_code

        merged_inv_by_id: dict[str, dict[str, Any]] = (
            {} if replace else {i["id"]: dict(i) for i in prev_invariants}
        )
        next_inv_num = len(merged_inv_by_id) + 1
        for raw_i in invariants:
            iid = str(raw_i.get("id", "")).strip().upper()
            if not iid:
                while f"INV-{next_inv_num}" in merged_inv_by_id:
                    next_inv_num += 1
                iid = f"INV-{next_inv_num}"
                next_inv_num += 1
            kind = str(raw_i.get("kind", "")).strip().lower()
            if not kind:
                raise HarnessError("invalid_invariant", detail={"id": iid})
            label = str(raw_i.get("label") or iid).strip()
            unit = str(raw_i.get("unit", "")).strip()
            spec_obj = (
                dict(cast(Mapping[str, Any], raw_i["spec"]))
                if isinstance(raw_i.get("spec"), Mapping)
                else {
                    k: v
                    for k, v in raw_i.items()
                    if k
                    not in ("id", "kind", "label", "unit", "route", "observation_key")
                }
            )
            merged_inv_by_id[iid] = {
                "id": iid,
                "kind": kind,
                "label": label,
                "unit": unit,
                "spec": spec_obj,
                "route": str(raw_i.get("route", "")).strip(),
                "observation_key": str(raw_i.get("observation_key", "")).strip(),
            }

        # Every criterion that declares `invariant_id` MUST reference an invariant actually defined
        # in this contract generation (never allow dangling invariant references)!
        for c_entry in merged_crit_by_code.values():
            ref_inv = str(c_entry.get("invariant_id", "")).strip().upper()
            if ref_inv:
                c_entry["invariant_id"] = ref_inv
                if ref_inv not in merged_inv_by_id:
                    raise HarnessError(
                        "invariant_not_found",
                        detail={
                            "code": c_entry["code"],
                            "invariant_id": ref_inv,
                            "available": sorted(merged_inv_by_id),
                        },
                    )

        # Anti-weakening guard (runtime-actor enforced!):
        # Whenever the previous generation has ANY required criteria or invariants, ONLY a distinct
        # runtime actor (never anyone with a hand in the item under any ID, in any role, and
        # never a free-text `--approved-by` string from the author's own thread!)
        # may remove, make optional, rewrite text, downgrade `proof_class`, or remove/alter invariants.
        conflict = _approver_conflict(conn, actor, wid)
        is_distinct_approver_actor = not conflict
        if not is_distinct_approver_actor:
            for old_c in prev_criteria:
                if not old_c["required"]:
                    continue
                new_c = merged_crit_by_code.get(old_c["code"])
                if new_c is None or not new_c["required"]:
                    raise _weakening(
                        conflict,
                        "criterion_removed_or_made_optional",
                        criterion=old_c["code"],
                    )
                if not _is_allowed_proof_class_transition(
                    old_c["proof_class"], new_c["proof_class"]
                ):
                    raise _weakening(
                        conflict,
                        "proof_class_weakened",
                        criterion=old_c["code"],
                        old_proof_class=old_c["proof_class"],
                        new_proof_class=new_c["proof_class"],
                    )
                if new_c["text"].strip() != old_c["text"].strip():
                    raise _weakening(
                        conflict, "criterion_text_rewritten", criterion=old_c["code"]
                    )
                if (
                    old_c.get("invariant_id")
                    and new_c.get("invariant_id", "") != old_c["invariant_id"]
                ):
                    raise _weakening(
                        conflict,
                        "criterion_invariant_changed",
                        criterion=old_c["code"],
                        invariant_id=old_c["invariant_id"],
                    )
                if old_c.get("route") and new_c.get("route", "") != old_c["route"]:
                    raise _weakening(
                        conflict, "criterion_route_changed", criterion=old_c["code"]
                    )
            for old_inv in prev_invariants:
                new_inv = merged_inv_by_id.get(old_inv["id"])
                if new_inv is None or (
                    new_inv["kind"],
                    new_inv["unit"],
                    new_inv["spec"],
                    new_inv["route"],
                    new_inv["observation_key"],
                ) != (
                    old_inv["kind"],
                    old_inv["unit"],
                    old_inv["spec"],
                    old_inv["route"],
                    old_inv["observation_key"],
                ):
                    raise _weakening(
                        conflict,
                        "invariant_removed_or_changed",
                        invariant_id=old_inv["id"],
                    )
        # Never persist a spoofed `approved_by` label from the authoring thread!
        effective_approved_by = (
            (
                f"{actor.thread_id}:{clean_approver}"
                if clean_approver
                else actor.thread_id
            )
            if is_distinct_approver_actor
            else ""
        )

        merged_ref_by_id: dict[str, dict[str, Any]] = (
            {} if replace else {r["id"]: dict(r) for r in prev_references}
        )
        next_ref_num = len(merged_ref_by_id) + 1
        for raw_r in references:
            rid = str(raw_r.get("id", "")).strip().upper()
            if not rid:
                while f"REF-{next_ref_num}" in merged_ref_by_id:
                    next_ref_num += 1
                rid = f"REF-{next_ref_num}"
                next_ref_num += 1
            kind = str(raw_r.get("kind", "spec_url")).strip().lower()
            label = str(raw_r.get("label") or rid).strip()
            clean_uri, file_sha = _validate_reference_uri(
                kind, str(raw_r.get("uri", ""))
            )
            merged_ref_by_id[rid] = {
                "id": rid,
                "kind": kind,
                "label": label,
                "uri": clean_uri,
                "sha256": file_sha,
                "source_ref": str(raw_r.get("source_ref", "")).strip(),
            }

        final_criteria = sorted(merged_crit_by_code.values(), key=lambda c: c["code"])
        final_invariants = sorted(merged_inv_by_id.values(), key=lambda i: i["id"])
        final_references = sorted(merged_ref_by_id.values(), key=lambda r: r["id"])

        scope_digest = _sha256_json(
            {
                "work_id": wid,
                "criteria": final_criteria,
                "invariants": final_invariants,
                "references": final_references,
                # Nothing was written, so a closed item is as it was.
                "closed_item": "",
            }
        )[:32]
        policy_digest = _sha256_json(
            {"files": item["files"], "branch": item["branch"], "repo": item["repo"]}
        )[:32]

        # Do not bump contract generation on a no-op call with identical criteria/invariants/references!
        if (
            cur_gen > 0
            and prev_contract is not None
            and final_criteria == prev_criteria
            and final_invariants == prev_invariants
            and final_references == prev_references
        ):
            return {
                "ok": True,
                "noop": True,
                "work_id": wid,
                "generation": cur_gen,
                "scope_digest": str(prev_contract["scope_digest"]),
                "criteria_count": len(final_criteria),
                "invariants_count": len(final_invariants),
                "references_count": len(final_references),
                "criteria": final_criteria,
                "invariants": final_invariants,
                "references": final_references,
                # Nothing was written, so a closed item is as it was.
                "closed_item": "",
            }

        if cur_gen > 0:
            conn.execute(
                "UPDATE work_contracts SET status='superseded' WHERE work_id = ? AND generation = ?",
                (wid, cur_gen),
            )
        conn.execute(
            """INSERT INTO work_contracts(
                 work_id, generation, scope_digest, policy_digest,
                 source_ref, approved_by, author_thread, status, created_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
            (
                wid,
                next_gen,
                scope_digest,
                policy_digest,
                source_ref.strip(),
                effective_approved_by,
                actor.thread_id,
                ts,
            ),
        )
        # Set-based `INSERT ... SELECT FROM json_each(?)`: strictly 1 SQL statement at 1 vs 1,000 items!
        if final_criteria:
            conn.execute(
                """INSERT INTO work_criteria(
                     work_id, generation, code, text, proof_class,
                     required, route, invariant_id, created_at
                   )
                   SELECT ?, ?,
                          json_extract(j.value, '$.code'),
                          json_extract(j.value, '$.text'),
                          json_extract(j.value, '$.proof_class'),
                          CASE WHEN json_extract(j.value, '$.required') THEN 1 ELSE 0 END,
                          COALESCE(json_extract(j.value, '$.route'), ''),
                          COALESCE(json_extract(j.value, '$.invariant_id'), ''),
                          ?
                   FROM json_each(?) AS j""",
                (wid, next_gen, ts, json.dumps(final_criteria, separators=(",", ":"))),
            )
        if final_invariants:
            inv_payload = [
                {
                    "id": i["id"],
                    "kind": i["kind"],
                    "label": i["label"],
                    "unit": i["unit"],
                    "spec_json": json.dumps(
                        i["spec"], sort_keys=True, separators=(",", ":")
                    ),
                    "route": i["route"],
                    "observation_key": i["observation_key"],
                }
                for i in final_invariants
            ]
            conn.execute(
                """INSERT INTO work_invariants(
                     work_id, generation, id, kind, label, unit,
                     spec_json, route, observation_key, created_at
                   )
                   SELECT ?, ?,
                          json_extract(j.value, '$.id'),
                          json_extract(j.value, '$.kind'),
                          json_extract(j.value, '$.label'),
                          COALESCE(json_extract(j.value, '$.unit'), ''),
                          COALESCE(json_extract(j.value, '$.spec_json'), '{}'),
                          COALESCE(json_extract(j.value, '$.route'), ''),
                          COALESCE(json_extract(j.value, '$.observation_key'), ''),
                          ?
                   FROM json_each(?) AS j""",
                (wid, next_gen, ts, json.dumps(inv_payload, separators=(",", ":"))),
            )
        if final_references:
            conn.execute(
                """INSERT INTO work_references(
                     work_id, generation, id, kind, label, uri,
                     sha256, source_ref, created_at
                   )
                   SELECT ?, ?,
                          json_extract(j.value, '$.id'),
                          json_extract(j.value, '$.kind'),
                          json_extract(j.value, '$.label'),
                          json_extract(j.value, '$.uri'),
                          COALESCE(json_extract(j.value, '$.sha256'), ''),
                          COALESCE(json_extract(j.value, '$.source_ref'), ''),
                          ?
                   FROM json_each(?) AS j""",
                (
                    wid,
                    next_gen,
                    ts,
                    json.dumps(final_references, separators=(",", ":")),
                ),
            )
        conn.execute(
            "UPDATE work_items SET active_contract_gen=?, updated_at=? WHERE id=?",
            (next_gen, ts, wid),
        )
        _note_producer(conn, wid, "contract", actor=actor, model=model, seen_at=ts)
        _record_other_thread(conn, wid, actor, "spec", allow_cross_thread, ts)
        closed_item = _to_close_again(conn, item, "spec", ts)
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at, producers_recorded) VALUES(?, ?, ?, ?, ?,1)",
            (
                wid,
                "contract_updated",
                f"Contract v{next_gen}: {len(final_criteria)} criteria, {len(final_invariants)} invariants, {len(final_references)} refs",
                json.dumps({"generation": next_gen, "scope_digest": scope_digest}),
                ts,
            ),
        )
    telemetry.record(
        config,
        ws,
        actor,
        "work_contract_updated",
        ok=True,
        count=len(final_criteria),
        meta={"work_id": wid, "generation": next_gen},
        now=ts,
    )
    return {
        "ok": True,
        "work_id": wid,
        # The first contract is always said: an item without one can have ended its mark with an earlier close.
        "ticket_mark": _leave_mark(
            config,
            ws,
            wid,
            ts,
            again=next_gen == 1,
            ruleset=ruleset,
            colophon_bin=colophon_bin,
        ),
        "generation": next_gen,
        "scope_digest": scope_digest,
        "criteria_count": len(final_criteria),
        "invariants_count": len(final_invariants),
        "references_count": len(final_references),
        "criteria": final_criteria,
        "invariants": final_invariants,
        "references": final_references,
        "closed_item": closed_item,
    }


def resolve_canonical_work_id(
    config: paths.HarnessPaths,
    workspace: Path,
    raw_work_id: str,
) -> tuple[str, int]:
    """Resolve a local work ID or Colophon ticket key to `(canonical_work_id, active_contract_gen)`."""
    clean = raw_work_id.strip()
    if not clean:
        return ("", 0)
    with open_db(config, workspace.resolve(), write=False) as conn:
        if conn is None:
            return (clean, 0)
        row = conn.execute(
            "SELECT id, active_contract_gen FROM work_items WHERE id = ? OR UPPER(colophon_key) = UPPER(?) LIMIT 1",
            (clean, clean),
        ).fetchone()
        if row is None:
            return (clean, 0)
        return (str(row["id"]), int(row["active_contract_gen"] or 0))


def record_proof_attempt(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    criterion_codes: Sequence[str] = (),
    evidence_kind: str,
    evidence_ref: str = "",
    candidate_sha: str = "",
    deployed_frontend_sha: str = "",
    deployed_backend_sha: str = "",
    deployment_id: str = "",
    environment: str = "",
    ok: bool = True,
    note: str = "",
    allow_cross_thread: bool = False,
    already_recorded: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Append an immutable proof attempt strictly bound to verified receipt metadata.

    For receipt-backed evidence (`walkthrough`, `visual`, `receipt`), binding fields
    (`candidate_sha`, `environment`, deployed SHAs, `deployment_id`, `manifest_sha`) are derived
    strictly from the verified receipt itself — author-typed overrides that disagree with the
    receipt are rejected loudly (`proof_binding_mismatch`).

    ``already_recorded`` is for `verify_work` alone, which attaches proof as part of a check: its own
    write has left the record of another thread's command, and one command leaves one record.
    """
    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    clean_kind = evidence_kind.strip().lower()
    if clean_kind not in _VALID_EVIDENCE_KINDS:
        raise HarnessError(
            "invalid_evidence_kind",
            detail={"kind": evidence_kind, "expected": sorted(_VALID_EVIDENCE_KINDS)},
        )
    clean_ref = evidence_ref.strip()
    typed_cand_sha = candidate_sha.strip()
    typed_fe_sha = deployed_frontend_sha.strip()
    typed_be_sha = deployed_backend_sha.strip()
    typed_dep_id = deployment_id.strip()
    typed_env = environment.strip()

    with open_db(config, ws, write=False) as ro_conn:
        if ro_conn is None:
            raise HarnessError("work_item_not_found")
        pre_item = _resolve_active_item(
            ro_conn, actor, work_id, allow_cross_thread=allow_cross_thread
        )
        pre_wid = str(pre_item["id"])
        pre_gen = int(pre_item.get("active_contract_gen", 0))
        if pre_gen <= 0:
            raise HarnessError("work_contract_missing", detail={"work_id": pre_wid})
        pre_crit = {
            str(r["code"]): dict(r)
            for r in ro_conn.execute(
                "SELECT * FROM work_criteria WHERE work_id = ? AND generation = ?",
                (pre_wid, pre_gen),
            ).fetchall()
        }
        pre_inv_map: dict[str, dict[str, Any]] = {
            str(r["id"]).strip().upper(): dict(r)
            for r in ro_conn.execute(
                "SELECT id, kind, unit, route, observation_key, spec_json FROM work_invariants WHERE work_id = ? AND generation = ?",
                (pre_wid, pre_gen),
            ).fetchall()
            if str(r["id"]).strip()
        }

    codes = [c.strip().upper() for c in criterion_codes if c.strip()]
    if not codes:
        raise HarnessError(
            "criterion_code_required", detail={"available": sorted(pre_crit)}
        )
    requires_executed_tests = False
    for code in codes:
        crow = pre_crit.get(code)
        if crow is None:
            raise HarnessError(
                "criterion_not_found",
                detail={"work_id": pre_wid, "generation": pre_gen, "code": code},
            )
        pclass = str(crow["proof_class"])
        if ok and clean_kind not in _PROOF_CLASS_ALLOWED_EVIDENCE[pclass]:
            raise HarnessError(
                "evidence_kind_insufficient",
                detail={
                    "code": code,
                    "proof_class": pclass,
                    "evidence_kind": clean_kind,
                    "allowed": sorted(_PROOF_CLASS_ALLOWED_EVIDENCE[pclass]),
                },
            )
        if pclass in ("test", "api_calc"):
            requires_executed_tests = True

    subject = CloseSubject(
        *receipts.workspace_live_repo_trees(
            ws, cast(list[str], pre_item.get("files") or [])
        )
    )

    eff_cand_sha = ""
    eff_fe_sha = ""
    eff_be_sha = ""
    eff_dep_id = ""
    eff_env = ""
    manifest_sha = ""
    proof_source: Mapping[str, Any] | None = None

    if clean_kind == "walkthrough":
        wt = receipts.latest_walkthrough_receipt(config, ws, walkthrough_id=clean_ref)
        if wt is None:
            raise HarnessError(
                "walkthrough_receipt_not_found", detail={"walkthrough_id": clean_ref}
            )
        wt_wid = str(wt.get("work_id") or "").strip()
        wt_gen = int(wt.get("contract_gen") or 0)
        if wt_wid != pre_wid or wt_gen != pre_gen:
            raise HarnessError(
                "proof_binding_mismatch",
                detail={
                    "walkthrough_id": clean_ref,
                    "expected_work_id": pre_wid,
                    "receipt_work_id": wt_wid,
                    "expected_generation": pre_gen,
                    "receipt_generation": wt_gen,
                },
            )
        if typed_cand_sha and typed_cand_sha != str(wt["tree_sha"]):
            raise HarnessError(
                "proof_binding_mismatch",
                detail={"field": "candidate_sha", "receipt": wt["tree_sha"]},
            )
        if typed_env and typed_env.lower() != str(wt["environment"]).lower():
            raise HarnessError(
                "proof_binding_mismatch",
                detail={"field": "environment", "receipt": wt["environment"]},
            )
        if typed_fe_sha and not receipts.sha_matches(
            str(wt["deployed_frontend_sha"]), typed_fe_sha
        ):
            raise HarnessError(
                "proof_binding_mismatch",
                detail={
                    "field": "deployed_frontend_sha",
                    "receipt": wt["deployed_frontend_sha"],
                },
            )
        if typed_be_sha and not receipts.sha_matches(
            str(wt["deployed_backend_sha"]), typed_be_sha
        ):
            raise HarnessError(
                "proof_binding_mismatch",
                detail={
                    "field": "deployed_backend_sha",
                    "receipt": wt["deployed_backend_sha"],
                },
            )
        if typed_dep_id and typed_dep_id != str(wt["deployment_id"]):
            raise HarnessError(
                "proof_binding_mismatch",
                detail={"field": "deployment_id", "receipt": wt["deployment_id"]},
            )
        if ok:
            if scope_err := subject.other_tree(wt):
                raise HarnessError(
                    "proof_binding_mismatch",
                    detail={"walkthrough_id": clean_ref, "reason": scope_err},
                )
            if wt["state"] != "captured" or not wt["ok"]:
                raise HarnessError(
                    "walkthrough_receipt_incomplete",
                    detail={"walkthrough_id": clean_ref, "state": wt["state"]},
                )
            if not wt["certified_eligible"]:
                raise HarnessError(
                    "walkthrough_not_certified_eligible",
                    detail={"walkthrough_id": clean_ref},
                )
            if wt["review_verdict"] == "fail":
                raise HarnessError(
                    "walkthrough_receipt_rejected",
                    detail={"walkthrough_id": clean_ref},
                )
            wt_asserts = cast(list[dict[str, Any]], wt.get("assertions", []))
            if not wt_asserts or any(not a.get("ok") for a in wt_asserts):
                raise HarnessError(
                    "walkthrough_assertions_failed",
                    detail={"walkthrough_id": clean_ref},
                )
            for code in codes:
                sat_ok, sat_err = walkthrough_satisfies_criterion(
                    wt, pre_crit[code], pre_inv_map
                )
                if not sat_ok:
                    raise HarnessError(
                        "walkthrough_assertions_failed",
                        detail={
                            "walkthrough_id": clean_ref,
                            "code": code,
                            "reason": sat_err,
                        },
                    )
            arts_ok, art_errs = receipts.verify_walkthrough_artifacts_on_disk(wt)
            if not arts_ok:
                raise HarnessError(
                    "walkthrough_receipt_incomplete",
                    detail={"walkthrough_id": clean_ref, "errors": art_errs[:3]},
                )
            latest_wt, wt_reasons = receipts.lookup_fresh_walkthrough_receipt(
                config,
                ws,
                repo=str(wt["repo"]),
                tree_sha=str(wt["tree_sha"]),
                work_id=pre_wid,
                contract_gen=pre_gen,
                require_assertions=True,
                require_certified_sandbox=True,
                now=ts,
            )
            if latest_wt is None or latest_wt["walkthrough_id"] != clean_ref:
                raise HarnessError(
                    "walkthrough_receipt_superseded",
                    detail={"walkthrough_id": clean_ref, "reasons": wt_reasons[:3]},
                )
        proof_source = wt
        eff_cand_sha = str(wt["tree_sha"])
        eff_fe_sha = str(wt["deployed_frontend_sha"])
        eff_be_sha = str(wt["deployed_backend_sha"])
        eff_dep_id = str(wt["deployment_id"])
        eff_env = str(wt["environment"])
        manifest_sha = str(wt["manifest_sha"])
    elif clean_kind == "visual":
        vis = receipts.latest_visual_receipt(config, ws, visual_id=clean_ref)
        if vis is None:
            raise HarnessError(
                "visual_receipt_not_found", detail={"visual_id": clean_ref}
            )
        if typed_cand_sha and typed_cand_sha != str(vis["tree_sha"]):
            raise HarnessError(
                "proof_binding_mismatch",
                detail={"field": "candidate_sha", "receipt": vis["tree_sha"]},
            )
        if typed_env or typed_fe_sha or typed_be_sha or typed_dep_id:
            raise HarnessError(
                "proof_binding_mismatch",
                detail={
                    "hint": "Visual receipts cannot be manually tagged with deployment environment/SHAs."
                },
            )
        if ok:
            if scope_err := subject.other_tree(vis):
                raise HarnessError(
                    "proof_binding_mismatch",
                    detail={"visual_id": clean_ref, "reason": scope_err},
                )
            if not vis["ok"] or vis["review_verdict"] == "fail":
                raise HarnessError(
                    "visual_receipt_incomplete",
                    detail={
                        "visual_id": clean_ref,
                        "review_verdict": vis["review_verdict"],
                    },
                )
            for code in codes:
                vis_ok, vis_err = _visual_satisfies_criterion(vis, pre_crit[code])
                if not vis_ok:
                    raise HarnessError(
                        "visual_receipt_incomplete",
                        detail={
                            "visual_id": clean_ref,
                            "code": code,
                            "reason": vis_err,
                        },
                    )
            arts_ok, art_errs = receipts.verify_capture_artifacts_on_disk(
                cast(list[dict[str, Any]], vis.get("captures", []))
            )
            if not arts_ok:
                raise HarnessError(
                    "visual_receipt_incomplete",
                    detail={"visual_id": clean_ref, "errors": art_errs[:3]},
                )
        proof_source = vis
        eff_cand_sha = str(vis["tree_sha"])
        manifest_sha = str(vis.get("manifest_sha", ""))
    elif clean_kind == "receipt":
        rc = receipts.get_receipt(config, ws, clean_ref)
        if rc is None:
            raise HarnessError(
                "verification_receipt_invalid", detail={"receipt_id": clean_ref}
            )
        if typed_cand_sha and typed_cand_sha != str(rc["tree_sha"]):
            raise HarnessError(
                "proof_binding_mismatch",
                detail={"field": "candidate_sha", "receipt": rc["tree_sha"]},
            )
        if typed_env or typed_fe_sha or typed_be_sha or typed_dep_id:
            raise HarnessError(
                "proof_binding_mismatch",
                detail={
                    "hint": "Verification receipts cannot be manually tagged with deployment environment/SHAs."
                },
            )
        if ok:
            run = _verify_command(ws, pre_item)
            classes = {code: str(pre_crit[code]["proof_class"]) for code in codes}
            again = _verify_again(run, pre_item, codes, classes)
            # Proof is attached to the checkout as it lies: its commit and every
            # uncommitted file. That comparison is the only one made with the checkout.
            if subject.other_tree(rc):
                call = Close(
                    "done", pre_wid, allow_cross_thread=pre_item["somebody_elses"]
                )
                line, shown = _other_tree(_Checkout(ws), again, rc, call, None)
                raise LocalRefusal(
                    "proof_binding_mismatch",
                    _unattached(again, line, shown, rc, pre_item, codes),
                    detail={
                        "receipt_id": clean_ref,
                        "reason": str(shown["code"]),
                        "others": int(shown["path_count"]),
                    },
                )
            # A receipt that would not count at the close is refused here, not later.
            reason = "failed"
            if rc["ok"]:
                reason = _proof_answers(ws, [(rc, requires_executed_tests)])[
                    clean_ref, requires_executed_tests
                ]
            if reason not in _PROOF_COUNTS:
                said = (
                    f"verification receipt {clean_ref} is a failed run. Run {again}."
                    if reason == "failed"
                    else f"{_no_proof(again, reason, rc)}"
                    f" {_proof_said(run, reason, rc)['message']}".rstrip()
                )
                raise LocalRefusal(
                    "verification_receipt_invalid",
                    said,
                    detail={"receipt_id": clean_ref, "reason": str(reason)},
                )
        proof_source = rc
        eff_cand_sha = str(rc["tree_sha"])
    else:
        eff_cand_sha = typed_cand_sha
        eff_env = typed_env

    model = _author_model()
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        item = _resolve_active_item(
            conn, actor, work_id, allow_cross_thread=allow_cross_thread
        )
        wid = str(item["id"])
        gen = int(item.get("active_contract_gen", 0))
        if wid != pre_wid or gen != pre_gen:
            raise HarnessError(
                "work_contract_changed",
                detail={"work_id": wid, "generation": gen},
            )
        rows_to_insert: list[dict[str, Any]] = []
        for code in codes:
            aid = (
                "att-"
                + hashlib.sha256(
                    f"{wid}:{gen}:{code}:{clean_kind}:{clean_ref}:{ts}:{secrets.token_hex(4)}".encode()
                ).hexdigest()[:16]
            )
            rows_to_insert.append(
                {
                    "attempt_id": aid,
                    "criterion_code": code,
                }
            )
        conn.execute(
            """INSERT INTO proof_attempts(
                 attempt_id, work_id, generation, criterion_code,
                 evidence_kind, evidence_ref, candidate_sha,
                 deployed_frontend_sha, deployed_backend_sha,
                 deployment_id, environment, manifest_sha,
                 ok, note, actor_thread, created_at
               )
               SELECT json_extract(j.value, '$.attempt_id'),
                      ?, ?, json_extract(j.value, '$.criterion_code'),
                      ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
               FROM json_each(?) AS j""",
            (
                wid,
                gen,
                clean_kind,
                clean_ref,
                eff_cand_sha,
                eff_fe_sha,
                eff_be_sha,
                eff_dep_id,
                eff_env,
                manifest_sha,
                1 if ok else 0,
                " ".join(note.split())[:300],
                actor.thread_id,
                ts,
                json.dumps(rows_to_insert, separators=(",", ":")),
            ),
        )
        if proof_source is not None:
            _note_producer(
                conn,
                wid,
                "verifier" if clean_kind == "receipt" else "capture",
                source=proof_source,
            )
        # Attaching evidence is taking part, whoever made the evidence.
        _note_producer(conn, wid, "prover", actor=actor, model=model, seen_at=ts)
        if not already_recorded:
            _record_other_thread(conn, wid, actor, "prove", allow_cross_thread, ts)
        closed_item = _to_close_again(conn, item, "prove", ts)
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at, producers_recorded) VALUES(?, ?, ?, ?, ?,1)",
            (
                wid,
                "proof_attempt",
                f"Proof attempt v{gen} ({','.join(codes)}): {clean_kind}={clean_ref or 'note'} ok={ok}",
                json.dumps({"generation": gen, "codes": codes, "ok": ok}),
                ts,
            ),
        )
    telemetry.record(
        config,
        ws,
        actor,
        "work_proof_attempt",
        ok=ok,
        count=len(codes),
        meta={"work_id": wid, "generation": gen, "evidence_kind": clean_kind},
        now=ts,
    )
    return {
        "ok": True,
        "work_id": wid,
        "generation": gen,
        "criterion_codes": codes,
        "attempts": rows_to_insert,
        "evidence_kind": clean_kind,
        "evidence_ref": clean_ref,
        "passed": ok,
        "closed_item": closed_item,
    }


def grant_waiver(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    criterion_code: str,
    approved_by: str = "",
    reason: str,
    ttl_seconds: int = 86_400,
    require_independent: bool = True,
    allow_cross_thread: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Record an expiring, revocable waiver executed by a DISTINCT runtime approver thread.

    Free-text `--approved-by` NEVER authorizes a waiver from a thread that has worked on the
    item in any role; waivers are also excluded from `certified=True` completion status.
    """
    actor, ws = _begin(config, workspace, actor)
    ts = int(time.time()) if now is None else now
    clean_label = approved_by.strip()
    clean_reason = " ".join(reason.split()).strip()
    if not clean_reason:
        raise HarnessError(
            "invalid_waiver",
            detail={"hint": "Waivers require a non-empty reason."},
        )
    expires_at = ts + max(60, min(30 * 86_400, int(ttl_seconds)))
    code = criterion_code.strip().upper()
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        item = _resolve_active_item(
            conn,
            actor,
            work_id,
            allow_cross_thread=(allow_cross_thread or require_independent),
        )
        wid = str(item["id"])
        gen = int(item.get("active_contract_gen", 0))
        if gen <= 0:
            raise HarnessError("work_contract_missing", detail={"work_id": wid})
        conflict = _approver_conflict(conn, actor, wid) if require_independent else {}
        if conflict:
            raise HarnessError("self_waiver_rejected", detail=conflict)
        recorded_approver = (
            f"{actor.thread_id}:{clean_label}"
            # harness: allow-raw-thread-equality Avoid repeating the name in the display label after approval.
            if (clean_label and clean_label != actor.thread_id)
            else actor.thread_id
        )
        crow = conn.execute(
            "SELECT code FROM work_criteria WHERE work_id = ? AND generation = ? AND code = ?",
            (wid, gen, code),
        ).fetchone()
        if crow is None:
            raise HarnessError(
                "criterion_not_found",
                detail={"work_id": wid, "generation": gen, "code": code},
            )
        waiver_id = (
            "waiv-"
            + hashlib.sha256(
                f"{wid}:{gen}:{code}:{recorded_approver}:{ts}:{secrets.token_hex(4)}".encode()
            ).hexdigest()[:16]
        )
        conn.execute(
            """INSERT INTO proof_waivers(
                 waiver_id, work_id, generation, criterion_code,
                 approved_by, reason, expires_at, revoked_at, created_at,
                 approver_ids_json
               ) VALUES(?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
            (
                waiver_id,
                wid,
                gen,
                code,
                recorded_approver,
                clean_reason,
                expires_at,
                ts,
                json.dumps(sorted(_ids_of(actor))),
            ),
        )
        closed_item = _to_close_again(conn, item, "waive", ts)
    return {
        "ok": True,
        "waiver_id": waiver_id,
        "work_id": wid,
        "generation": gen,
        "criterion_code": code,
        "approved_by": recorded_approver,
        "reason": clean_reason,
        "expires_at": expires_at,
        "closed_item": closed_item,
    }


def revoke_waiver(
    config: paths.HarnessPaths,
    workspace: Path,
    waiver_id: str,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    acting(config, workspace)
    ts = int(time.time()) if now is None else now
    closed_item = ""
    with open_db(config, workspace.resolve(), write=True) as conn:
        assert conn is not None
        cur = conn.execute(
            "UPDATE proof_waivers SET revoked_at = ? WHERE waiver_id = ? AND revoked_at = 0",
            (ts, waiver_id.strip()),
        )
        row = conn.execute(
            "SELECT * FROM work_items WHERE id=(SELECT work_id FROM proof_waivers WHERE waiver_id=?)",
            (waiver_id.strip(),),
        ).fetchone()
        if cur.rowcount and row is not None:
            closed_item = _to_close_again(conn, _row_to_item(row), "waive --revoke", ts)
    return {
        "ok": cur.rowcount > 0,
        "waiver_id": waiver_id.strip(),
        "revoked": cur.rowcount > 0,
        "closed_item": closed_item,
    }


# What of a decision is for the screen of the command that ran, and for nothing else.
# These members can name paths of the checkout that are no part of the item, such as
# somebody else's uncommitted files. A decision leaves `evaluate_completion_decision`
# with them empty unless its caller says it prints to the person who ran the command
# (`on_screen`). So whatever stores a decision, packs it, hands it on or sends it
# carries none of this without having to know of it.
FOR_THE_SCREEN: Final = ("verification_proof", "rejected_reviews", "main_folder")


class LocalRefusal(HarnessError):
    """A refusal with a sentence for the person at the command line.

    `said` can name paths of the checkout. It is printed where the command ran. It is
    never put into an error's detail, a ticket, telemetry or a hand-off.
    """

    def __init__(
        self, code: str, said: str, *, detail: Mapping[str, object] | None = None
    ) -> None:
        super().__init__(code, detail=detail)
        self.said = said


# A passing receipt counts toward a close under these answers of the proof matcher.
# Only the first is a run on the exact tree: the other never certifies.
_PROOF_COUNTS: Final = ("", proof_plan.LOCAL)
_FAILED_LATER: Final = "failed_later"


def _criteria(codes: Sequence[str]) -> str:
    """Criterion codes in a printed command, each on its own and exact.

    A code can hold a space or a comma, or start with a dash. `--ac` takes a list, so a
    code with a comma would be two others there.
    """
    return " ".join(f"--criterion={shlex.quote(code)}" for code in codes)


def is_closed(item: Mapping[str, Any]) -> bool:
    """Whether a work item is closed, verified or not."""
    return str(item.get("status", "")) in _TERMINAL_STATUSES


def _named(item: Mapping[str, Any]) -> str:
    """An item in a printed command that is for its owner, or for somebody who says so each time."""
    override = " --allow-cross-thread" if item.get("somebody_elses") else ""
    return f"{item['id']}{override}"


# harness: commands-about item
def _verify_command(ws: Path, item: Mapping[str, Any]) -> str:
    """The command that makes a new run of this item's paths, as the item is now.

    An open item is verified in place, and files named there are recorded on it. A
    closed one takes no `work verify`, so its files are run by its ID (`files_to_run`):
    an item can have a thousand. A run is proof of single files: a folder among the
    paths is said as the files under it, for the person to name. It looks at each path
    once, so a decision asks once for all of its lines.
    """
    files = cast(list[str], item.get("files") or [])
    folders = {name for name in files if (ws / name).is_dir()}
    single = [
        f"<files under {name}>" if name in folders else shlex.quote(name)
        for name in files
    ]
    if is_closed(item):
        under = " ".join(f"<files under {name}>" for name in files if name in folders)
        its = f" --work {item['id']}" if files else ""
        more = under if files else "<paths>"
        return f"harness verify --no-cache{its}" + (f" -- {more}" if more else "")
    verify_it = f"harness work verify {_named(item)} --no-cache"
    if files and not folders:
        return verify_it
    return " ".join([verify_it, *(f"--files={name}" for name in single or ["<paths>"])])


def files_to_run(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    work_id: str,
    given: Sequence[str] = (),
) -> list[str]:
    """The files for one run of a whole item, open or closed: its own, and those given with it.

    A run is proof of single files. For a folder the item names, the caller gives the
    files under it. One nothing is given for is refused: such a run would leave it out,
    and the person would take the item for tested. Reading an item needs no ownership.
    """
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            raise HarnessError("work_item_not_found")
        item = _resolve_active_item(conn, actor, work_id, allow_cross_thread=True)
    files = cast(list[str], item["files"])
    folders = {name for name in files if (workspace / name).is_dir()}
    if not files and not given:
        raise LocalRefusal(
            "work_item_names_no_files",
            f"{item['id']} names no files, so there is nothing to run. Give the paths too.",
        )
    if left := [f for f in folders if not any(g.startswith(f"{f}/") for g in given)]:
        raise LocalRefusal(
            "work_item_names_a_folder",
            f"{item['id']} names {_some(sorted(left))}, and a run is proof of single"
            f" files. Give the files you changed under {'it' if len(left) == 1 else 'each'} too.",
        )
    return sorted({*files, *given} - folders)


# harness: commands-about item
def _verify_again(
    run: str,
    item: Mapping[str, Any],
    codes: Sequence[str],
    classes: Mapping[str, str],
    *,
    at: str = "",
    close: str = "",
) -> str:
    """What to run so that a new run counts for these criteria of this item, as it is now.

    `run` is the item's `_verify_command`, and `classes` has the class of each
    criterion. `harness work verify` attaches its own run, to `test` criteria. For one
    of another class that rests on a run, and for a closed item, a second command
    attaches it. What a closed item is worth is worked out when it is closed, so it is
    closed once more after that, by `close`: the command that closed it. The caller names
    it where the item passes as it is: a close that something else refuses would refuse
    this one too. A close by commit judges that commit, whatever is checked out, so `at`
    says what has to be: a run sees only what lies there.
    """
    run = f"`{run}`" + (f" with {at} checked out" if at else "")
    if not is_closed(item) and all(classes[code] == "test" for code in codes):
        return run
    attach = (
        f"{run}, then `harness work prove {_named(item)} {_criteria(codes)}"
        " --receipt <its receipt>`"
    )
    return f"{attach}, then `{close}`" if is_closed(item) and close else attach


def _proof_answers(
    ws: Path, asks: Sequence[tuple[dict[str, Any], bool]]
) -> dict[tuple[str, bool], str]:
    """Why each passing receipt is or is not proof, for every ask in one batch.

    The answer is the proof matcher's (`verify.proof_refusals`): it judges the tree the
    run recorded against today's settings and reads nothing of what lies in the
    checkout now. A later failure (`receipts.get_receipts`) cancels a pass before the
    matcher is asked.
    """
    open_asks = [(rc, need) for rc, need in asks if not rc.get("failed_later")]
    matched = verify.proof_refusals(ws, open_asks) if open_asks else {}
    return {
        (str(rc["receipt_id"]), need): _FAILED_LATER
        if rc.get("failed_later")
        else matched[(str(rc["receipt_id"]), need)]
        for rc, need in asks
    }


def _not_tested(
    files: Sequence[str], lies: receipts.Lying, runs: Iterable[Mapping[str, Any]]
) -> tuple[list[str], list[str]]:
    """The item's files that none of these runs was given, and those no run is proof of.

    A run is proof of the single files it was given. One that was given a folder runs no
    test for what lies in it, and no tree has a file that lies in no repository. Those
    two stay without proof whatever ran. `lies` is how these files lie in what is
    judged. A run records a link by the file it leads to, so that one counts too.
    """
    given = {path for rc in runs for path in cast(list[str], rc["targets"])}
    tested = {f for f in files if given & {f, lies.leads_to.get(f)}}
    placed = {file for member, own in lies.by_repo.items() if member for file in own}
    never = {f for f in files if f not in placed or f in lies.folders}
    return sorted(set(files) - tested - never), sorted(never)


def _files_not_tested(
    codes: Sequence[str], left_out: Sequence[str], count: int, again: str
) -> str:
    """One line for the files of an item that no run it rests on was given."""
    return (
        f"files_not_tested: {_some(codes)}"
        f" rest{'s' if len(codes) == 1 else ''} on a passing run, and no such run was"
        f" given {_some(left_out)} ({len(left_out)} of this item's {count} files), so"
        " nothing shows that"
        f" {'it is' if len(left_out) == 1 else 'they are'} tested. Run all of the item's"
        f" files once: {again}."
    )


# The matcher's answers whose sentence names files that no reason names: what a run read
# or lay among, and not only the paths it was given.
_NAMES_WHAT_WAS_READ: Final = frozenset(
    {proof_plan.LOCAL, proof_plan.UNBOUND, proof_plan.GIT_UNAVAILABLE}
)


def _proof_said(run: str, answer: str, rc: Mapping[str, Any]) -> dict[str, Any]:
    """The matcher's own description of one receipt, for the person at the command line.

    It can name paths of the checkout, so it stays in what the command prints. Its
    sentence is there only where it names files that the reason (`_no_proof`) cannot
    name. For every other answer the reason says all of it already.
    """
    said = proof_plan.describe(answer, dict(rc), command=run)
    if answer in (proof_plan.POLICY_DIRTY, proof_plan.CHANGED):
        said["message"] = proof_plan.requirement_advice(answer, dict(rc))
    elif answer not in _NAMES_WHAT_WAS_READ:
        said["message"] = ""
    return {**said, "receipt_id": str(rc["receipt_id"])}


def _no_proof(again: str, answer: str, rc: Mapping[str, Any]) -> str:
    """One line for a receipt that is no proof, with what brings a new one (`_verify_again`)."""
    said = f"verification receipt {rc['receipt_id']}"
    if answer == proof_plan.NO_LINE:
        return f"{proof_plan.LINE_REMEDY} Run {again}."
    if answer == proof_plan.NO_TESTS:
        return f"{said} lacks executed tests. Run {again}."
    why = {
        _FAILED_LATER: "a later run that was given one of its files failed on the same"
        f" tree ({rc.get('failed_later', '')})",
        proof_plan.CHANGED: "the tests or the runner that today's settings require"
        " for its paths are not the ones it ran",
        proof_plan.POLICY_DIRTY: "the run does not meet the approved verification settings",
        proof_plan.UNBOUND: "what it read cannot be matched to the tree it names",
        proof_plan.LEGACY: "it was recorded before runs said which tree and tests they"
        " read, so nothing shows that it is a run on this tree",
        proof_plan.GIT_UNAVAILABLE: "Git could not read the tree it names",
    }.get(answer, f"the proof check answered {answer}")
    if answer == proof_plan.GIT_UNAVAILABLE and (old := git_version.too_old()):
        return f"{said} no longer counts: {why}. {old} Then run {again}."
    return f"{said} no longer counts: {why}. Run {again}."


# harness: commands-about item
def _unattached(
    again: str,
    line: str,
    shown: Mapping[str, Any],
    rc: Mapping[str, Any],
    item: Mapping[str, Any],
    codes: Sequence[str],
) -> str:
    """What to do with a passing run that could not be attached, as a person reads it. Local: it can name paths."""
    if shown["code"] != "proof_checkout_changed":
        return line
    count = int(shown["path_count"])
    them = "it is" if count == 1 else "they are"
    return (
        f"Verification receipt {rc['receipt_id']} was not attached to {item['id']}:"
        f" {count} other path{'' if count == 1 else 's'} in {rc['repo']}"
        f" {'is' if count == 1 else 'are'} uncommitted, and proof is attached to the"
        f" checkout as it lies. {shown['message']} When {them} committed or gone,"
        f" attach the receipt: `harness work prove {_named(item)} {_criteria(codes)}"
        f" --receipt {rc['receipt_id']}`, or make a new run: {again}."
    )


class _Checkout:
    """What lies in the checkout now, read once for each set of paths asked about.

    However many receipts of the same paths a decision finds to be for another tree,
    Git is asked once about those paths.
    """

    def __init__(self, ws: Path) -> None:
        self._ws = ws
        self._trees: dict[tuple[str, ...], str] = {}
        self._others: dict[tuple[str, ...], list[str]] = {}
        self._members: dict[tuple[str, ...], dict[str, Path]] = {}

    def lacks(self, subject: CloseSubject) -> str:
        """Each commit that is judged and not checked out, for the line that asks for a new run.

        A run sees what is checked out. Where Git does not say what that is, it is named.
        """
        if not subject.by_commit:
            return ""
        here = {
            receipts.canonical_repo_key(repo, self._ws): repo
            for repo in radar.discover_repos(self._ws)
        }
        apart: list[str] = []
        for member in sorted(here.keys() & subject.by_commit):
            commit = subject.commits[member]
            try:
                there = receipts.git_commit_id(here[member])
            except HarnessError as exc:
                if exc.code != "live_tree_resolution_failed":
                    raise
                there = ""
            if commit != there:
                apart.append(f"{member} at {commit[:12]}")
        return " and ".join(apart)

    def tree(self, targets: Sequence[str]) -> str:
        """The tree a run of these paths would be for now."""
        key = tuple(targets)
        if key not in self._trees:
            self._trees[key] = receipts.compute_tree_fingerprint(
                self._ws, targets
            ).tree_sha
        return self._trees[key]

    def members(self, targets: Sequence[str]) -> dict[str, Path]:
        """The repositories a run of these targets is about."""
        key = tuple(targets)
        if key not in self._members:
            self._members[key] = receipts.touched_repos(self._ws, targets)
        return self._members[key]

    def others(self, targets: Sequence[str]) -> list[str]:
        """Every uncommitted path of the run's repositories that is no path of a run of these targets."""
        key = tuple(targets)
        if key not in self._others:
            # A path of the run is one of its targets or lies under a folder among them.
            own = {target.rstrip("/") for target in targets}
            found: list[str] = []
            for repo in self.members(targets).values():
                # A key is no path: a child can have the name of its root.
                inner = repo.relative_to(self._ws).as_posix()
                prefix = "" if repo == self._ws else f"{inner}/"
                for name in receipts.uncommitted_paths(repo) or []:
                    parts = f"{prefix}{name}".split("/")
                    if own.isdisjoint(
                        "/".join(parts[:depth]) for depth in range(1, len(parts) + 1)
                    ):
                        found.append("/".join(parts))
            self._others[key] = sorted(found)
        return self._others[key]


# harness: commands-about item
def _as_handed_in(
    ws: Path,
    subject: CloseSubject,
    files: Sequence[str],
    item: Mapping[str, Any],
    call: Close,
) -> str:
    """That the item is judged by the commit it was handed in or landed with, where something else lies in the checkout.

    Whoever changed the files since would take the decision for one about their change.
    Empty where the same lies there, and where no such commit is judged.
    """
    if not subject.chosen:
        return ""
    here = receipts.compute_tree_fingerprint(ws, files).repo_trees
    apart = [
        member
        for member in sorted(subject.trees.keys() & subject.chosen)
        if here.get(member) != subject.trees[member]
    ]
    if not apart:
        return ""
    at = " and ".join(f"{m} at commit {subject.commits[m][:12]}" for m in apart)
    again = (
        ""
        if is_closed(item)
        else f"hand the item in again (`harness work submit {_named(item)}{' --allow-cross-thread' if call.allow_cross_thread else ''}`), or "
    )
    return (
        f"judged_as_handed_in: this is about {at}, which the item was handed in or"
        f" landed with, and not about what lies in this checkout. For that, {again}name"
        f" its commit: `{call.by_commit()}`."
    )


# harness: commands-about item
def _not_shown_to_be_in(
    subject: CloseSubject, item: Mapping[str, Any], call: Close
) -> list[str]:
    """What keeps a close from certifying because the item's work is not known to be all in it.

    One line for each cause. A hand-in or a named commit says which work is meant. What
    is not published can matter all the same, so there the way on is to publish it.
    """
    submit = f"`harness work submit {_named(item)}{' --allow-cross-thread' if call.allow_cross_thread else ''}`"
    closed = is_closed(item)
    together = (
        "bring all of it into one checkout, then"
        f" {'' if closed else f'hand the item in from it ({submit}), or '}name its"
        f" commit: `{call.by_commit()}`."
    )
    publish = "publish what belongs to the item, then " + (
        f"close it again: `{call.command()}`."
        if closed
        else f"hand it in from the checkout that has all of it: {submit}."
    )
    ticket = str(item.get("colophon_key") or "")
    once_more = (
        f"hand it in from a folder that has this commit ({submit}), and close it."
        if not closed
        else f"open it again (`harness work start --ticket {ticket}`), hand it in from a"
        " folder that has this commit, and close it."
        if ticket
        else "start a fresh item for its files, hand that in from a folder that has this"
        " commit, and close it."
    )
    said: list[str] = []
    for why, on, cause in (
        (
            "published",
            together,
            "work_elsewhere: more of this item's work is in {at}. That is published, so"
            " nothing is lost, and it is not in what is judged here.",
        ),
        (
            "newer",
            once_more,
            "work_elsewhere: {at} has newer changes of this item's files. The item was"
            " opened again, and nobody said whether they belong to it.",
        ),
        (
            "unpublished",
            publish,
            "work_elsewhere: changes that are not published are in {at}. Nobody said"
            " whether they are this item's work.",
        ),
        (
            "local",
            together,
            "work_elsewhere: {at} has changes that are not in what is judged here. Nobody"
            " said whether they are this item's work.",
        ),
        (
            "handed in",
            once_more,
            "work_elsewhere: nothing shows that what was handed in last, from {at}, is in"
            " what is judged here.",
        ),
        (
            "not named",
            "commit it in the repository above, have that published, then close by that"
            f" commit: `{call.by_commit()}`.",
            "work_elsewhere: {at} is not landed. The repository above names another commit"
            " for that submodule.",
        ),
        (
            "not pushed",
            f"have it pushed there, then close again: `{call.command()}`.",
            "work_elsewhere: {at} is on no remote branch that is known here, so nobody"
            " else gets it.",
        ),
        (
            "unreadable",
            f"do what the warning about it says, then close again: `{call.command()}`.",
            "work_elsewhere: nobody here can tell whether others get {at}, because Git"
            " cannot read a remote branch there.",
        ),
        (
            "unknown",
            "bring it here (`git submodule update --init --recursive` in the repository"
            f" above asks its remote), then close again: `{call.command()}`.",
            "work_elsewhere: nobody here can tell whether others get {at}, because no"
            " checkout here has the commit that is named for that submodule.",
        ),
        (
            "gone",
            together,
            "source_gone: the item was also worked on in {at}, gone since. Nobody can say"
            " whether that work is in what is judged here.",
        ),
    ):
        places = [
            f"{place.branch or 'a checkout'} of {place.repo}"
            + (f" at commit {place.commit[:12]}" if place.commit else "")
            for place in subject.work_elsewhere
            if place.why == why
        ]
        if places:
            said.append(
                f"{cause.format(at=_some(places))} To have the work certified, {on}"
            )
    return said


def _other_tree(
    checkout: _Checkout,
    again: str,
    rc: Mapping[str, Any],
    call: Close,
    as_it_lies: Collection[str] | None,
) -> tuple[str, dict[str, Any]]:
    """A passing receipt that is for another tree than the one judged: the line, and what to show beside it.

    Where the checkout itself is judged, for the repositories in `as_it_lies` or, where
    that is None, for all of them, the usual cause is somebody else's uncommitted file. The line then says how many there are and what to do; their
    names go only into what is shown locally.
    """
    said = f"verification receipt {rc['receipt_id']}"
    shown: dict[str, Any] = {
        "code": "proof_other_tree",
        "paths": [],
        "path_count": 0,
        "message": "",
        "grade": None,
        "receipt_id": str(rc["receipt_id"]),
    }
    targets = cast(list[str], rc.get("targets") or [])
    # Only a run whose own paths are as they were can have been stopped by others'.
    others: list[str] = []
    lies = as_it_lies is None or not checkout.members(targets).keys().isdisjoint(
        as_it_lies
    )
    if lies and checkout.tree(targets) == str(rc["tree_sha"]):
        others = checkout.others(targets)
    if others:
        count = len(others)
        shown.update(
            code="proof_checkout_changed",
            paths=others[:3],
            path_count=count,
            message="Uncommitted, and no path of this run: "
            + ", ".join(repr(name) for name in others[:3])
            + (f" and {count - 3} more." if count > 3 else "."),
        )
        return (
            f"{said} was made for the checkout as it lay then: {count} other"
            f" path{'' if count == 1 else 's'} in {rc['repo']}"
            f" {'is' if count == 1 else 'are'} uncommitted now. Commit your own paths,"
            f" then close by commit: `{call.by_commit()}`.",
            shown,
        )
    return (
        f"{said} is for another tree of {rc['repo']} than the one being closed:"
        f" its paths have changed since it ran. Run {again}.",
        shown,
    )


def _approver_roles(waiver: sqlite3.Row, roles: Mapping[str, set[str]]) -> list[str]:
    """The roles a waiver's approver has on the item. Empty while it has had no hand in it.

    A waiver stores every ID its approver was known by, and those are compared as they
    are. One of an older build has only the thread it was granted under, with an optional
    label after a colon. An ID can have a colon in it too, so everything before one is
    read as an ID there: the waiver is then not counted, which is the safe side. That
    build stored the ID as it was given, with a space around it too, so each is read the
    way a caller's own is. One that cannot be read at all could be anybody's, and counts
    for nobody.
    """
    kept = waiver["approver_ids_json"] if "approver_ids_json" in waiver.keys() else None
    if kept is None:
        text = str(waiver["approved_by"])
        ends = [at for at, char in enumerate(text) if char == ":"]
        given = [text[:end] for end in (*ends, len(text))]
    else:
        given = cast(list[str], json.loads(kept))
    named = {usable_id(one) for one in given} - {""}
    if not named:
        return ["an ID that cannot be read"]
    return sorted({role for one in named for role in roles.get(one, ())})


def _waivers_aside_text(rows: Sequence[Mapping[str, Any]]) -> str:
    """Why a criterion's waivers are not counted, naming the newest."""
    said = ", ".join(sorted({role for row in rows for role in row["approver_roles"]}))
    if len(rows) == 1:
        return (
            f"waiver {rows[0]['waiver_id']} is not counted: its approver is recorded"
            f" on this item as {said}."
        )
    return (
        f"waiver {rows[0]['waiver_id']} and {len(rows) - 1} more are not counted: their"
        f" approvers are recorded on this item as {said}."
    )


def _current_proof(
    conn: sqlite3.Connection,
    wid: str,
    gen: int,
    ts: int,
    parties: set[tuple[str, str]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
]:
    """Seek from current criteria, including the last insertion on timestamp ties.

    A waiver counts only while its approver has no hand in the item (`_item_parties`),
    whenever it was granted and whenever the approver took its role. The others come
    back apart, newest first, for each criterion that no counted waiver covers.
    """
    if gen <= 0:
        return {}, {}, {}
    attempts = conn.execute(
        """SELECT p.*, 1 AS rn FROM work_criteria c
           JOIN proof_attempts p ON p.rowid = (
               SELECT a.rowid FROM proof_attempts a
               WHERE a.work_id=c.work_id AND a.generation=c.generation
                 AND a.criterion_code=c.code
               ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1
           )
           WHERE c.work_id=? AND c.generation=?""",
        (wid, gen),
    )
    waivers = conn.execute(
        """SELECT * FROM proof_waivers
           WHERE work_id=? AND generation=? AND revoked_at=0 AND expires_at>?
           ORDER BY created_at DESC, rowid DESC""",
        (wid, gen, ts),
    )
    roles: dict[str, set[str]] = {}
    for thread, role in parties:
        if known := usable_id(thread):
            roles.setdefault(known, set()).add(role)
    counted: dict[str, dict[str, Any]] = {}
    aside: dict[str, list[dict[str, Any]]] = {}
    for r in waivers:
        code = str(r["criterion_code"])
        held = _approver_roles(r, roles)
        if held:
            aside.setdefault(code, []).append(
                {
                    "code": code,
                    "waiver_id": r["waiver_id"],
                    "approved_by": r["approved_by"],
                    "approver_roles": held,
                    "expires_at": r["expires_at"],
                }
            )
        else:
            counted[code] = dict(r)
    return (
        {str(r["criterion_code"]): dict(r) for r in attempts},
        counted,
        {code: rows for code, rows in aside.items() if code not in counted},
    )


def get_contract_spec(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Read-only view of the active work item's versioned contract and derived per-criterion status."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            raise HarnessError("work_item_not_found")
        item = _resolve_active_item(conn, actor, work_id, allow_cross_thread=True)
        wid = str(item["id"])
        gen = int(item.get("active_contract_gen", 0))
        contract_row = (
            conn.execute(
                "SELECT * FROM work_contracts WHERE work_id = ? AND generation = ?",
                (wid, gen),
            ).fetchone()
            if gen > 0
            else None
        )
        criteria_rows: list[Any] = (
            conn.execute(
                "SELECT * FROM work_criteria WHERE work_id = ? AND generation = ? ORDER BY required DESC, code ASC",
                (wid, gen),
            ).fetchall()
            if gen > 0
            else []
        )
        inv_rows: list[Any] = (
            conn.execute(
                "SELECT * FROM work_invariants WHERE work_id = ? AND generation = ? ORDER BY id ASC",
                (wid, gen),
            ).fetchall()
            if gen > 0
            else []
        )
        ref_rows: list[Any] = (
            conn.execute(
                "SELECT * FROM work_references WHERE work_id = ? AND generation = ? ORDER BY id ASC",
                (wid, gen),
            ).fetchall()
            if gen > 0
            else []
        )
        latest_attempts, active_waivers, waivers_aside = _current_proof(
            conn, wid, gen, ts, _hands(_item_parties(conn, wid))
        )

    criteria_out: list[dict[str, Any]] = []
    for r in criteria_rows:
        code = str(r["code"])
        att = latest_attempts.get(code)
        waiv = active_waivers.get(code)
        derived = "pending"
        if waiv is not None:
            derived = "waived"
        elif att is not None:
            derived = "proved" if bool(att["ok"]) else "failed"
        criteria_out.append(
            {
                "code": code,
                "text": str(r["text"]),
                "proof_class": str(r["proof_class"]),
                "required": bool(r["required"]),
                "route": str(r["route"]),
                "invariant_id": str(r["invariant_id"]),
                "derived_status": derived,
                "latest_attempt": att,
                "active_waiver": waiv,
                "waivers_not_counted": waivers_aside.get(code, []),
            }
        )
    return {
        "ok": True,
        "evaluator_identity_source": receipts.latest_evaluator_source(
            config, ws, wid, gen
        ),
        "item": item,
        "generation": gen,
        "contract": {k: contract_row[k] for k in contract_row.keys()}
        if contract_row is not None
        else None,
        "criteria": criteria_out,
        "invariants": [
            {
                "id": str(r["id"]),
                "kind": str(r["kind"]),
                "label": str(r["label"]),
                "unit": str(r["unit"]),
                "spec": json.loads(str(r["spec_json"])),
                "route": str(r["route"]),
                "observation_key": str(r["observation_key"]),
            }
            for r in inv_rows
        ],
        "references": [
            {
                "id": str(r["id"]),
                "kind": str(r["kind"]),
                "label": str(r["label"]),
                "uri": str(r["uri"]),
                "sha256": str(r["sha256"]),
                "source_ref": str(r["source_ref"]),
            }
            for r in ref_rows
        ],
    }


def _some(codes: Sequence[str]) -> str:
    """A few of them by name and the rest by number, so a line stays one line."""
    shown = ", ".join(codes[:5])
    return shown if len(codes) <= 5 else f"{shown} and {len(codes) - 5} more"


def _certification(
    ok: bool, blocking: int, missing: Sequence[str], basis: dict[str, Any]
) -> dict[str, Any]:
    """The named state of a close decision, and every part of certification it lacks.

    certified: the decision passes, every required criterion rests on machine evidence,
    an independent evaluator passed the item's files on that tree and, where the close
    rests on a walkthrough, that walkthrough shows the commit of every repository
    judged running. verified: the decision passes and a part is missing. unverified:
    the decision does not pass.
    """
    if not ok:
        said = "reason blocks" if blocking == 1 else "reasons block"
        return {
            "state": "unverified",
            "reasons": [f"close_blocked: {blocking} {said} the close."],
            "basis": basis,
        }
    return {
        "state": "verified" if missing else "certified",
        "reasons": list(missing),
        "basis": basis,
    }


def deployment_said(certification: Mapping[str, Any]) -> str:
    """What a certified close says about a deployment. One of the two is true of every one."""
    deployment = cast(dict[str, Any], certification["basis"]["deployment"])
    if not deployment["shown"]:
        return (
            "deployment_not_checked: this certifies the code. Whether it is deployed was"
            " not checked."
        )
    seen = {
        f"{match['repo']} at {match['landed_commit'][:12]}"
        for match in cast(dict[str, dict[str, Any]], deployment["matches"]).values()
    }
    return (
        "deployment_shown: the walkthrough it rests on saw this running:"
        f" {', '.join(sorted(seen))}."
    )


def _undecided(
    work_id: str,
    gen: int,
    reasons: Sequence[str],
    required: int = 0,
    version: int = 0,
) -> dict[str, Any]:
    """The result where there is nothing to decide from: no store, or no tree to judge."""
    ok = not reasons
    return {
        "ok": ok,
        "certified_eligible": False,
        "certification": _certification(
            ok,
            len(reasons),
            [
                "no_machine_proof: no work item or contract is recorded here, so"
                " nothing is proved by machine evidence."
            ],
            {},
        ),
        "evaluator_identity_source": "none",
        "work_id": work_id,
        "item_version": version,
        "contract_gen": gen,
        "required_count": required,
        "satisfied_count": 0,
        "unresolved": [],
        "waivers_used": [],
        "proof": {},
        "lines": {},
        "evaluator_receipt": None,
        "verification_proof": {},
        "rejected_reviews": {},
        "main_folder": {},
        "judged_at": "",
        "reasons": list(reasons),
    }


def without_certification(
    decision: dict[str, Any], codes: Sequence[str]
) -> dict[str, Any]:
    """Take certification from a decision for reasons found outside it, in place.

    For a caller that checks something the decision cannot see, such as whether the
    work is published. Each code becomes one reason, unchanged. The state and the flag
    move together: a decision that passes becomes verified, one that does not stays
    unverified. Without a code nothing changes.
    """
    if not codes:
        return decision
    held = cast(dict[str, Any] | None, decision.get("certification"))
    decision["certification"] = {
        "state": "verified" if decision.get("ok") else "unverified",
        "reasons": [*(held["reasons"] if held else []), *codes],
        "basis": held["basis"] if held else {},
    }
    decision["certified_eligible"] = False
    return decision


def _keep_certification(
    decision: dict[str, Any], item: Mapping[str, Any], last: Mapping[str, Any]
) -> dict[str, Any]:
    """Leave a closed item what its `last` close certified, where this one judged the same files.

    In place, and the answer is what that certificate rests on, or empty where none is
    kept. A squash keeps the files under another commit. A folder that was tidied up
    since makes the same files no worse, and neither does a review that is not kept any
    more. What this close misses is said. Whatever was recorded against the item since
    has taken the certificate in the step that recorded it (`_take_certificates`).
    """
    kept: dict[str, Any] = last.get("basis", {}) if item["certified_cached"] else {}
    held = cast(dict[str, Any], decision["certification"])
    if (
        not decision["ok"]
        or decision["certified_eligible"]
        or not kept
        or kept.get("trees") != held["basis"].get("trees")
    ):
        return {}
    missed = [why.partition(". ")[0].rstrip(".") for why in held["reasons"]]
    said = (
        "certificate_kept: the last close certified these same files, and that stays."
        f" This close alone would not have: {'; '.join(missed)}."
    )
    decision["certification"] = {**held, "state": "certified", "reasons": [said]}
    decision["certified_eligible"] = True
    return kept


_NAMES_NO_FILES: Final = (
    "item names no files, so no code review can be shown to cover it."
)


# harness: commands-about item
def _ask_for_review(files: Sequence[str], item: Mapping[str, Any]) -> str:
    """The command that asks for a code review of these files, or how to name some first."""
    if not files:
        if not is_closed(item):
            return (
                f" Record them with `harness work verify {_named(item)} --files"
                " <paths>`, then ask for a code review of them: `harness consult"
                f" --work-id {item['id']} -- <paths>`."
            )
        # No command records files on a closed item.
        ticket = str(item.get("colophon_key") or "")
        return " The item is closed, and files are recorded on an open one." + (
            f" To work on it again: `harness work start --ticket {ticket}`, which"
            " reopens it and makes you its owner."
            if ticket
            else " It has no ticket to reopen it from."
        )
    # By its ID the review is given every file of it, however many there are.
    return (
        " Ask for a code review of its files: `harness consult --work-id"
        f" {item['id']}`."
    )


# No tree holds such a file, so it can change after a review and nothing would show it.
FILE_IN_NO_REPOSITORY: Final = (
    "a file of the item lies in no repository, so nothing shows that it is still as a"
    " review saw it. The item closes as verified. To have the work certified, start a"
    " fresh item for its files that lie in a repository."
)


def _review_shortfall(
    review: receipts.TreeVerdict | None,
    files: Sequence[str],
    item: Mapping[str, Any],
    apart: Sequence[str],
) -> str:
    """Why no code review evaluates these files, and the command that asks for one.

    `apart` are the item's repositories where they are several and a pass covers its
    files in each: two reviews that together saw everything, and none that saw it whole.
    """
    ask = _ask_for_review(files, item)
    if not files:
        return f"evaluation_does_not_cover: this {_NAMES_NO_FILES}{ask}"
    if apart:
        return (
            f"evaluation_in_parts: this item's files in {' and in '.join(apart)} were"
            " passed by separate code reviews, and none of them judged the item as a"
            " whole. One review of all its files evaluates it." + ask
        )
    if review is not None and review.unreadable_id:
        return (
            f"evaluation_paths_unreadable: code review {review.unreadable_id} stores a"
            " path list that cannot be read, so it does not count as this item's"
            " evaluation." + ask
        )
    if review is None or not review.passed_id:
        return (
            "evaluation_missing: no independent evaluator has passed this item's tree."
            + ask
        )
    if not review.passed_scoped:
        return (
            f"evaluation_scope_unrecorded: code review {review.passed_id} passed this"
            " tree, but it does not record which paths it was given, so it cannot be"
            " shown to cover this item." + ask
        )
    return (
        f"evaluation_does_not_cover: code review {review.passed_id} passed this tree,"
        " but the paths it was given do not include every file of this item." + ask
    )


# harness: commands-about item
def _held_by(
    verdicts: Iterable[receipts.TreeVerdict],
    files: Sequence[str],
    item: Mapping[str, Any],
    subject: CloseSubject,
) -> list[tuple[str, receipts.TreeVerdict]]:
    """Each rejection that stands, once, with the line that says how this item gets past it.

    One code review can reject several of the item's repositories. What it was given can
    be somebody else's work, so the line says only that it was not this item's files.
    Of the repository above a submodule a pass has to have been given the submodule.
    """
    ask = _ask_for_review(files, item)
    ask_above = (
        " Ask for a code review of it with the submodule: `harness consult --work-id"
        f" {item['id']} -- .gitmodules {shlex.join(subject.pointers)}`."
    )
    found: dict[tuple[str, str], list[receipts.TreeVerdict]] = {}
    for verdict in verdicts:
        if verdict.stands:
            found.setdefault((verdict.kind, verdict.rejected_id), []).append(verdict)
    held: list[tuple[str, receipts.TreeVerdict]] = []
    for (kind, _), group in found.items():
        one = dataclasses.replace(group[0], repo=" and ".join(v.repo for v in group))
        if kind != "review" or one.no_judge:
            held.append((one.reason(), one))
            continue
        elsewhere = (
            " It was given other files than this item's, and it is a verdict on the"
            " whole tree."
            if all(v.rejected_elsewhere for v in group)
            else ""
        )
        said = one.reason("this item's files there") + elsewhere
        nothing = "" if files else f" This {_NAMES_NO_FILES}"
        higher = any(v.repo in subject.above for v in group)
        held.append((said + nothing + (ask_above if higher else ask), one))
    return held


def deployment_pending(asked: Mapping[str, str]) -> str:
    """What an item still waits for whose repositories have to be deployed (`ui_proof.deployments_asked`). Empty where none has."""
    stages = sorted({stage for stage in asked.values() if stage})
    if not stages:
        return ""
    where = ", ".join(sorted(member for member, stage in asked.items() if stage))
    return (
        f"deployment_pending: the settings require {where} to be deployed in"
        f" {' and '.join(stages)}, so this item closes once a walkthrough shows the"
        " commit being closed running there."
    )


def _no_commit(
    subject: CloseSubject, call: Close, never: Collection[str] = ()
) -> dict[str, str]:
    """Each repository being closed whose tree no commit names, why, and what to do about it.

    One that is `never` deployed is not missed: no deployment has to show its commit.
    """
    return {
        member: f"{member} has uncommitted changes, so no commit names the tree being"
        " closed. Commit the item's own files, run the walkthrough against a deployment"
        f" of that commit, and close by it: `{call.by_commit()}`."
        if member in subject.lands_with
        else f"{member} has no commit, because it is no git repository or an empty one."
        " Only a commit can be shown deployed."
        for member in sorted(
            set(subject.lands_with or {subject.repo})
            - set(subject.commits)
            - set(never)
        )
    }


# What a person does about a reason the deployment check gives, where its own sentence
# does not already say it.
_TO_SHOW_IT: Final = {
    "deployment_revision_missing": " Run the walkthrough against a deployment that"
    " reports the revision it runs.",
    "deployment_revision_mismatch": " Run the walkthrough against a deployment of that"
    " commit.",
    "deployment_revision_short": " Have the deployment report the full ID, and run the"
    " walkthrough again.",
    "deployment_commit_missing": " A walkthrough recorded for files of two"
    " repositories has no commit named for it: record it for the files of one of them.",
    "deployment_repo_mapping_required: no service": " Name it as `[ui].frontend_repo`"
    " or `[ui].backend_repo`, or say that it is never deployed: `<repository> = []` in"
    " `[land.environments.<name>.repos]`.",
}


def deployment_not_shown(
    lacking: Sequence[str],
    walked_repo: str,
    subject: CloseSubject,
    call: Close,
    never: Collection[str] = (),
) -> list[str]:
    """What a close that rests on a walkthrough lacks for certification, where that walkthrough does not show what is deployed.

    One line for each repository no commit names and for each reason the deployment
    check gives, each ending with what a person does about it. Nothing here refuses: a
    deployment is refused on only where a caller requires one.
    """
    unnamed = _no_commit(subject, call, never)
    lines = list(unnamed.values())
    for reason in lacking:
        token = reason.split(":", 1)[0]
        # Said above, with its cause, for a repository no commit names.
        if token == "deployment_commit_missing" and walked_repo in unnamed:
            continue
        lines.append(
            reason
            + next(
                (do for start, do in _TO_SHOW_IT.items() if reason.startswith(start)),
                "",
            )
        )
    return [f"deployment_not_shown: {line}" for line in lines]


# harness: commands-about item
def evaluate_completion_decision(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    subject: CloseSubject | None = None,
    landed: Mapping[str, str] | None = None,
    lands_on: Mapping[str, str] | None = None,
    expected_environment: str = "",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    environment: str = "",
    require_proof: bool = False,
    require_walkthrough: bool = False,
    require_evaluator: bool = False,
    before_deployment: bool = False,
    handing_in: Sequence[str] | None = None,
    closing: bool = False,
    call: Close | None = None,
    unverified_close: bool = False,
    on_screen: bool = False,
    allow_cross_thread: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Single shared authoritative completion decision consumed by `done`, `land`, `submit`, and `land_branch`.

    Derives criterion satisfaction strictly from the active contract generation, candidate repo/tree
    scope, latest attempts, contract invariants & routes, on-disk artifact integrity, deployment
    binding, active waivers, and authenticated independent evaluator verdicts. Uses a fixed number
    of batched reads regardless of the number of criteria or evidence references.

    The result names its state in `certification` (see `_certification`). A flag here
    decides only whether a missing part blocks the close; none makes a part hold.
    `environment` names the deployment by its profile; `expected_environment` is the
    same value under its older name.

    Whether a deployment is required is for the settings to say, by the line each
    repository lands on (`ui_proof.deployments_asked`). A close is then refused until a
    walkthrough shows the commit that names each of those trees running in that
    environment, at the environment's own address. `before_deployment` is for a caller
    that comes before anything can be deployed, a hand-in or a landing: nothing is
    refused for it there, and the result says that the item waits for it
    (`deployment_pending`).

    `subject` is what the close is about (`close_subject`): the caller's, or the item
    as it lies in the checkout when the caller names none. A landing by branch knows its
    commit and not the item: it names the commit in `landed`, and in `lands_on` the line
    it is about to go to. The result then says in
    `elsewhere` what the item's other repositories ask of it, and holds the
    `walkthrough_gate` it was judged by. A required walkthrough and a required
    deployment are two requirements: where only the first is there and the close rests
    on a walkthrough, whether that shows those commits running decides only whether the
    close is certified or verified (`deployment_not_shown`).

    Every command a line names is one the item takes when the person reads it.
    `closing` says that the caller closes the item when this decision passes, and
    `unverified_close` that it closes the item whatever this decision says. Lines about
    an item that is closed by then name the commands a closed item takes. `call` is the
    close it was asked for, and the lines that say to close the item repeat it. A reader
    asked for none: its lines name a close with the requirements it was given.

    `item_version` is the version of the item that was judged, for a caller that writes
    on the strength of it. `handing_in` are the files the item will have once `actor`
    has handed it in: it is judged with those, and with `actor` as one of its parties.
    `on_screen` says that the caller prints the decision to the person who ran the
    command and puts it nowhere else. Only then does the decision carry the members
    named in `FOR_THE_SCREEN`. For every other caller they are there and empty.
    """
    from harness_core import ui_proof

    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    policy = ui_proof.load_ui_policy(ws)
    eff_eval = bool(require_evaluator or policy.require_evaluator)
    eff_wt = bool(require_walkthrough or policy.require_walkthrough or eff_eval)
    if environment.strip():
        named = expected_environment.strip()
        if named and named.lower() != environment.strip().lower():
            raise HarnessError(
                "environment_conflict",
                detail={
                    "environment": environment.strip(),
                    "expected_environment": named,
                },
            )
        expected_environment, _ = ui_proof.resolve_environment(ws, environment.strip())
    if expected_environment.strip():
        # The address a walkthrough named for it was captured at, and so judged by.
        _, policy = ui_proof.policy_at(ws, expected_environment.strip())

    with open_db(config, ws, write=False) as conn:
        if conn is None:
            if require_proof or eff_wt:
                return _undecided(
                    work_id,
                    0,
                    [
                        "No active work item or contract found to satisfy required proof policy."
                    ],
                )
            return _undecided(work_id, 0, [])
        item = _resolve_active_item(
            conn, actor, work_id, allow_cross_thread=allow_cross_thread
        )
        if handing_in is not None:
            item["files"] = list(handing_in)
        wid = str(item["id"])
        call = call or Close(
            "done",
            wid,
            require_proof=require_proof,
            require_walkthrough=require_walkthrough,
            require_evaluator=require_evaluator,
            expected_environment=expected_environment.strip(),
            expected_frontend_sha=expected_frontend_sha,
            expected_backend_sha=expected_backend_sha,
            expected_deployment_id=expected_deployment_id,
            allow_cross_thread=item["somebody_elses"],
        )
        gen = int(item.get("active_contract_gen", 0))
        criteria_rows: list[Any] = (
            conn.execute(
                "SELECT * FROM work_criteria WHERE work_id = ? AND generation = ? ORDER BY code ASC",
                (wid, gen),
            ).fetchall()
            if gen > 0
            else []
        )
        contract_invs: dict[str, dict[str, Any]] = (
            {
                str(r["id"]).strip().upper(): dict(r)
                for r in conn.execute(
                    "SELECT id, kind, unit, route, observation_key, spec_json FROM work_invariants WHERE work_id = ? AND generation = ?",
                    (wid, gen),
                ).fetchall()
                if str(r["id"]).strip()
            }
            if gen > 0
            else {}
        )
        parties = _item_parties(conn, wid, actor if handing_in is not None else None)
        latest_attempts, active_waivers, waivers_aside = _current_proof(
            conn, wid, gen, ts, _hands(parties)
        )
        last = _last_close(conn, wid)

    req_criteria = [dict(r) for r in criteria_rows if int(r["required"]) == 1]
    reasons: list[str] = []
    unresolved: list[dict[str, Any]] = []
    waivers_used: list[dict[str, Any]] = []
    satisfied = 0

    files = cast(list[str], item.get("files") or [])
    if subject is None:
        subject = close_subject(config, ws, {**item, "files": files}, landed or {})
    # Not said to somebody who is closing it that way, nor of an item that is closed.
    close_it = (
        ""
        if unverified_close or is_closed(item)
        else f" To close the item as it is: `{call.unverified()}`."
    )
    if subject.unread:
        undecided = _undecided(
            wid,
            gen,
            [
                subject.unread
                + (close_it if subject.gone else "")
                + (
                    " Close the item by the commit that has the work:"
                    f" `{call.by_commit()}`."
                    if subject.chosen
                    else ""
                )
            ],
            len(req_criteria),
            item["version"],
        )
        if subject.absent and on_screen:
            undecided["main_folder"] = _main_folder(ws, files)
        return {**undecided, **({"elsewhere": subject.elsewhere()} if landed else {})}
    lies = subject.lies or receipts.how_files_lie(
        ws,
        files,
        {m: tree for m, tree in subject.trees.items() if m in subject.by_commit},
    )
    lies_in = lies.by_repo
    # The item as the lines about it find it. A refusal leaves it as it is, unless the
    # caller closes it all the same.
    closed_item = item if is_closed(item) else {**item, "status": "landed"}
    left = closed_item if unverified_close else item
    # A commit of a repository the item does not touch cannot close it, and a landing is
    # told so before anything is applied: afterwards the commit is on the line and the
    # item still is not closed. Where one path cannot be placed, nothing is said.
    if lies_in and "" not in lies_in:
        # Files are recorded on an open item only.
        record = (
            ""
            if is_closed(left)
            else ", or record the files it changes on the item first: `harness work"
            f" verify {_named(item)} --files <paths>`"
        )
        reasons.extend(
            f"landing_repository_unrelated: this item's files lie in"
            f" {', '.join(sorted(lies_in))}, and the commit being judged is of"
            f" {member}, so it cannot close the item. Land it without `--work"
            f" {wid}`{record}."
            for member in sorted(
                set(subject.landed) - set(lies_in) - set(subject.above)
            )
        )
    if not before_deployment:
        # Before that a landing can still bring it.
        reasons.extend(
            f"submodule_commit_missing: the commit being closed names commit"
            f" {commit[:12]} of {member}, and {member} does not have it here, so the"
            " item's files there cannot be judged. Bring it: `git submodule update"
            f" --init -- {member}`."
            for member, commit in subject.lacking.items()
        )

    # What the settings ask is read strictly where the item closes: a reader is warned.
    purpose = "land" if closing else "inspect"
    lines = _lines_to_ask(subject, item, lands_on or {})
    told = ui_proof.deployments_asked(
        ws,
        subject.deployed,
        purpose=purpose,
        landed_on=lines,
        commits=subject.commits,
        made_on=subject.made_on,
    )
    asked = told.environments
    if handing_in is None:
        reasons.extend(
            f"deployment_line_unknown: the settings require {' or '.join(lines)} to be"
            f" deployed, and nothing says whether {member} lands there: "
            + (
                f"{way}.{close_it}"
                if way
                else "its root checkout is on no branch that follows a line. Name its line in the"
                f" settings, under `[parity.repos]`, or check its branch out.{close_it}"
            )
            for member, (lines, way) in told.unplaced.items()
        )
    never = {member for member, stage in asked.items() if not stage}
    stages = sorted({stage for stage in asked.values() if stage})
    pending = deployment_pending(asked) if before_deployment else ""
    must = () if before_deployment else tuple(sorted(set(asked) - never))
    if must:
        _, policy = ui_proof.resolve_environment(ws, stages[0], purpose=purpose)
        reasons.extend(
            f"deployment_commit_missing: {why}"
            for member, why in _no_commit(subject, call).items()
            if member in must
        )
    if len(stages) > 1:
        # Said before a landing too: nothing that is applied could make it close.
        reasons.append(
            "deployment_in_two_environments: the repositories of this item have to be"
            f" deployed in {' and '.join(stages)}, and one walkthrough shows one of"
            f" them. Make each repository's part an item of its own.{close_it}"
        )
    named = expected_environment.strip()
    if len(stages) == 1 and named and named.lower() != stages[0].lower():
        # Said before a landing too: its walkthrough and its close would ask the wrong one.
        where = " and ".join(sorted(set(asked) - never))
        reasons.append(
            f"deployment_environment_conflict: the settings require {where} to be"
            f" deployed in {stages[0]}, and this command names {named}. Name"
            f" {stages[0]} (`--env {stages[0]}`) or leave the option out."
        )
    if must and len(stages) == 1 and not named:
        # The one the settings require, by its name: another one can have its address.
        expected_environment = stages[0]
    # A repository that is never deployed is not missed beside one that is. Where there
    # is no other, a walkthrough of it is worth what it shows, as without that setting.
    spared = never if subject.deployed - never else set[str]()
    to_show = {m: commit for m, commit in subject.commits.items() if m not in spared}
    # Until a deployment can be observed on its own, a walkthrough against it is the
    # only thing that shows one.
    gate_wt = eff_wt or bool(must)
    if require_proof and not req_criteria:
        reasons.append(
            f"empty_acceptance_inventory: work item {wid} has 0 required acceptance criteria."
        )

    # Cache receipt re-validations by `evidence_ref` so 1,000 criteria referencing 1 walkthrough
    # validate on disk exactly ONCE!
    wt_cache: dict[str, tuple[bool, list[str], dict[str, Any] | None]] = {}
    vis_cache: dict[str, tuple[bool, list[str], dict[str, Any] | None]] = {}
    checkout = _Checkout(ws)
    at = checkout.lacks(subject)
    machine_verified = 0
    by_hand: list[str] = []

    refs: dict[str, list[str]] = {"receipt": [], "visual": [], "walkthrough": []}
    for criterion in req_criteria:
        code = str(criterion["code"])
        attempt = latest_attempts.get(code)
        if not attempt or not attempt["ok"] or code in active_waivers:
            continue
        kind = str(attempt["evidence_kind"])
        if (
            kind in refs
            and kind in _PROOF_CLASS_ALLOWED_EVIDENCE[criterion["proof_class"]]
        ):
            refs[kind].append(str(attempt["evidence_ref"]))
    verified = receipts.get_receipts(config, ws, refs["receipt"])
    # Every receipt a criterion rests on is judged in one batch, under both questions:
    # does it count for this criterion, and did it run tests at all.
    asks: dict[tuple[str, bool], tuple[dict[str, Any], bool]] = {}
    for criterion in req_criteria:
        attempt = latest_attempts.get(str(criterion["code"]))
        if not attempt or attempt["evidence_kind"] != "receipt":
            continue
        rc = verified.get(str(attempt["evidence_ref"]))
        if rc is None or not rc["ok"]:
            continue
        for need in {criterion["proof_class"] in ("test", "api_calc"), True}:
            asks[str(rc["receipt_id"]), need] = (rc, need)
    proof_answers: dict[tuple[str, bool], str] = {}
    proof_unreadable = ""
    try:
        proof_answers = _proof_answers(ws, list(asks.values()))
    except HarnessError as exc:
        # Settings that cannot be read refuse the close. They never break a reader.
        proof_unreadable = exc.code
    # What the matcher says about each criterion's receipt, for the command line only.
    # What a criterion's receipt is: shown as it is, or the matcher's answer about it,
    # which is put in words once it is known whether this decision closes the item.
    receipt_said: dict[str, dict[str, Any] | tuple[str, dict[str, Any]]] = {}
    run_left = _verify_command(ws, left)
    classes = {str(c["code"]): str(c["proof_class"]) for c in req_criteria}
    local_runs: list[str] = []
    tested: dict[str, dict[str, Any]] = {}
    # A repository judged as it lies has no commit that names its tree.
    as_it_lies = set(subject.trees or {subject.repo}) - set(subject.commits)
    walkthroughs = receipts.get_capture_snapshots(
        config, ws, refs["walkthrough"], walkthrough=True
    )
    visuals = receipts.get_capture_snapshots(
        config, ws, refs["visual"], walkthrough=False
    )
    # Who produced the item is worked out once, with one read of the host for every
    # record here that saved no model. Every verdict below is judged against it: the
    # passes on the item's trees and the reviews of its own captures.
    runs = receipts.lineage_runs(
        (e.record for e in (*walkthroughs.values(), *visuals.values())), parties
    )
    producers = receipts.item_producers(parties, runs)
    # A rejection is evidence about a tree: read for every affected repository and
    # every kind of verdict, whatever this item's criteria or flags.
    judged = subject.judged
    verdicts = receipts.tree_verdicts(
        config, ws, judged, producers=producers, files=lies_in
    )
    if subject.above:
        verdicts |= receipts.tree_verdicts(
            config,
            ws,
            subject.above,
            producers=producers,
            files=dict.fromkeys(subject.above, subject.pointers),
        )

    for c in req_criteria:
        code = str(c["code"])
        pclass = str(c["proof_class"])
        waiv = active_waivers.get(code)
        if waiv is not None:
            satisfied += 1
            waivers_used.append(
                {
                    "code": code,
                    "waiver_id": waiv["waiver_id"],
                    "approved_by": waiv["approved_by"],
                    "expires_at": waiv["expires_at"],
                }
            )
            continue

        att = latest_attempts.get(code)
        if att is None:
            unresolved.append(
                {"code": code, "proof_class": pclass, "reason": "no_proof_attempt"}
            )
            reasons.append(f"{code} ({pclass}): no proof recorded for contract v{gen}.")
            continue
        if not bool(att["ok"]):
            unresolved.append(
                {"code": code, "proof_class": pclass, "reason": "latest_attempt_failed"}
            )
            reasons.append(f"{code} ({pclass}): latest proof attempt failed.")
            continue
        ev_kind = str(att["evidence_kind"])
        ev_ref = str(att["evidence_ref"])
        if ev_kind not in _PROOF_CLASS_ALLOWED_EVIDENCE[pclass]:
            unresolved.append(
                {
                    "code": code,
                    "proof_class": pclass,
                    "reason": "insufficient_evidence_kind",
                }
            )
            reasons.append(
                f"{code}: evidence_kind={ev_kind!r} cannot satisfy proof_class={pclass!r}."
            )
            continue

        # Re-verify backing receipt integrity, scope (`work_id`, `contract_gen`, `repo`, `tree_sha`),
        # contract invariants/routes, deployment expectations, and freshness DIRECTLY from the verified receipt!
        if ev_kind == "walkthrough":
            if ev_ref not in wt_cache:
                wt = walkthroughs[ev_ref].record if ev_ref in walkthroughs else None
                if wt is None:
                    wt_cache[ev_ref] = (
                        False,
                        [f"Walkthrough receipt {ev_ref} missing."],
                        None,
                    )
                else:
                    errs: list[str] = []
                    if str(wt.get("work_id", "")).strip() != wid:
                        errs.append(
                            f"Walkthrough {ev_ref} belongs to work_id={wt.get('work_id')!r} (expected {wid!r})."
                        )
                    if int(wt.get("contract_gen", 0)) != gen:
                        errs.append(
                            f"Walkthrough {ev_ref} belongs to contract v{wt.get('contract_gen', 0)} (expected v{gen})."
                        )
                    if sc_err := subject.other_tree(wt):
                        errs.append(f"Walkthrough {ev_ref}: {sc_err}")
                    if not errs:
                        fresh_wt, fresh_reasons = (
                            receipts.lookup_fresh_walkthrough_receipt(
                                config,
                                ws,
                                repo=str(wt["repo"]),
                                tree_sha=str(wt["tree_sha"]),
                                work_id=wid,
                                contract_gen=gen,
                                tree_commits=to_show,
                                require_deployed=must,
                                policy_base_url=policy.base_url,
                                policy_version_url=policy.version_url,
                                frontend_repo=policy.frontend_repo,
                                backend_repo=policy.backend_repo,
                                addresses=policy.addresses,
                                expected_environment=expected_environment,
                                expected_frontend_sha=expected_frontend_sha,
                                expected_backend_sha=expected_backend_sha,
                                expected_deployment_id=expected_deployment_id,
                                require_assertions=True,
                                require_certified_sandbox=True,
                                require_evaluator=eff_eval,
                                _snapshot=walkthroughs[ev_ref],
                                _history=parties,
                                _runs=runs,
                                _verdicts=verdicts,
                                now=ts,
                            )
                        )
                        if fresh_wt is None:
                            errs.extend(fresh_reasons)
                        elif fresh_wt["walkthrough_id"] != ev_ref:
                            errs.append(
                                f"Walkthrough {ev_ref} was superseded by newer walkthrough {fresh_wt['walkthrough_id']}."
                            )
                    wt_cache[ev_ref] = (len(errs) == 0, errs, wt)
            ok_wt, errs_wt, wt_obj = wt_cache[ev_ref]
            if not ok_wt or wt_obj is None:
                unresolved.append(
                    {
                        "code": code,
                        "proof_class": pclass,
                        "reason": "invalid_walkthrough_receipt",
                    }
                )
                reasons.append(f"{code}: {errs_wt[0]}")
                continue
            sat_ok, sat_err = walkthrough_satisfies_criterion(wt_obj, c, contract_invs)
            if not sat_ok:
                unresolved.append(
                    {
                        "code": code,
                        "proof_class": pclass,
                        "reason": "criterion_invariant_or_route_unproven",
                    }
                )
                reasons.append(f"{code}: {sat_err}")
                continue
            machine_verified += 1
        elif ev_kind == "visual":
            if ev_ref not in vis_cache:
                vis = visuals[ev_ref].record if ev_ref in visuals else None
                if vis is None:
                    vis_cache[ev_ref] = (
                        False,
                        [f"Visual receipt {ev_ref} missing."],
                        None,
                    )
                else:
                    errs_v: list[str] = []
                    if sc_err := subject.other_tree(vis):
                        errs_v.append(f"Visual receipt {ev_ref}: {sc_err}")
                    # A visual capture carries no item, so the item that uses it
                    # supplies its producers: none of them may be the reviewer.
                    vis_producers: receipts.EvaluationProducers | None = None
                    if vis["review_verdict"] == "pass" and vis["dispatch_id"]:
                        try:
                            vis_producers = receipts.evaluation_producers(
                                config,
                                ws,
                                vis,
                                parties,
                                work_id=wid,
                                generation=gen,
                                _runs=runs,
                            )
                        except HarnessError as exc:
                            if exc.code != "work_provenance_incomplete":
                                raise
                            if eff_eval:
                                errs_v.append(
                                    f"Visual receipt {ev_ref}: {exc.code}, its review cannot be shown to be independent of this item. {receipts.provenance_remedy(exc)}"
                                )
                    if not errs_v:
                        fresh_v, fresh_v_reasons = receipts.lookup_fresh_visual_receipt(
                            config,
                            ws,
                            repo=str(vis["repo"]),
                            tree_sha=str(vis["tree_sha"]),
                            require_review=eff_eval,
                            require_cross_provider=eff_eval,
                            _snapshot=visuals[ev_ref],
                            _producers=vis_producers,
                            _verdicts=verdicts,
                            now=ts,
                        )
                        if fresh_v is None:
                            errs_v.extend(fresh_v_reasons)
                        elif fresh_v["visual_id"] != ev_ref:
                            errs_v.append(
                                f"Visual receipt {ev_ref} was superseded by {fresh_v['visual_id']}."
                            )
                    vis_cache[ev_ref] = (len(errs_v) == 0, errs_v, vis)
            ok_v, errs_v, vis_obj = vis_cache[ev_ref]
            if not ok_v or vis_obj is None:
                unresolved.append(
                    {
                        "code": code,
                        "proof_class": pclass,
                        "reason": "invalid_visual_receipt",
                    }
                )
                reasons.append(f"{code}: {errs_v[0]}")
                continue
            vis_sat_ok, vis_sat_err = _visual_satisfies_criterion(vis_obj, c)
            if not vis_sat_ok:
                unresolved.append(
                    {
                        "code": code,
                        "proof_class": pclass,
                        "reason": "criterion_route_unproven",
                    }
                )
                reasons.append(f"{code}: {vis_sat_err}")
                continue
            machine_verified += 1
        elif ev_kind == "receipt":
            needs_tests = pclass in ("test", "api_calc")
            again = _verify_again(run_left, left, [code], classes, at=at)
            rc = verified.get(ev_ref)
            err_r, answer = "", ""
            if rc is None or not rc["ok"]:
                err_r = f"verification receipt {ev_ref} missing or failed."
            elif subject.other_tree(rc):
                err_r, receipt_said[code] = _other_tree(
                    checkout,
                    again,
                    rc,
                    call,
                    as_it_lies,
                )
            elif proof_unreadable:
                err_r = (
                    f"verification receipt {ev_ref} cannot be checked against today's"
                    f" settings ({proof_unreadable}). Fix the settings, then run {again}."
                )
            else:
                answer = proof_answers[ev_ref, needs_tests]
                receipt_said[code] = (answer, rc)
                if answer not in _PROOF_COUNTS:
                    err_r = _no_proof(again, answer, rc)
            if err_r or rc is None:
                unresolved.append(
                    {
                        "code": code,
                        "proof_class": pclass,
                        "reason": "invalid_verification_receipt",
                    }
                )
                reasons.append(f"{code}: {err_r}")
                continue
            if proof_answers[ev_ref, True] == proof_plan.NO_TESTS:
                # A run without tests shows that somebody looked. It is no machine evidence.
                by_hand.append(code)
            else:
                machine_verified += 1
                tested[code] = rc
                if answer == proof_plan.LOCAL:
                    local_runs.append(code)
        else:
            cand_s = str(att["candidate_sha"]).strip()
            if cand_s not in judged.values():
                unresolved.append(
                    {
                        "code": code,
                        "proof_class": pclass,
                        "reason": "stale_candidate_sha",
                    }
                )
                reasons.append(
                    f"{code}: manual proof candidate_sha ({cand_s[:12] or 'none'}) does not match target tree {subject.tree_sha[:12]}."
                )
                continue
            by_hand.append(code)

        satisfied += 1

    # A waiver whose approver has a hand in the item counts for nothing. Say so where
    # the criterion is still open, with the two ways forward.
    waivers_not_counted = [
        row for c in req_criteria for row in waivers_aside.get(str(c["code"]), [])
    ]
    still_open = {str(u["code"]) for u in unresolved}
    reasons.extend(
        f"waiver_not_counted: {code}: {_waivers_aside_text(rows)} Revoke"
        f" {'it' if len(rows) == 1 else 'each'} (`harness work waive --revoke"
        f" {rows[0]['waiver_id'] if len(rows) == 1 else '<waiver id>'}`), or have a"
        " thread that has not worked on this item grant a new one (`harness work waive"
        f" {wid} {_criteria([code])} --reason ...`)."
        for code, rows in waivers_aside.items()
        if code in still_open
    )

    evaluator_receipt: dict[str, Any] | None = None
    walked: dict[str, Any] | None = None
    wt_gate: dict[str, Any] = {}
    if gate_wt:
        gate_repo = subject.repo
        # A combined workspace tree has no capture of its own. Pin the gate to
        # the walkthrough's real member tree and check every service on its manifest.
        if len(subject.trees) > 1:
            current = receipts.latest_walkthrough_receipt(
                config, ws, work_id=wid, contract_gen=gen
            )
            if current and current["repo"] in subject.trees:
                gate_repo = str(current["repo"])
        wt_gate = ui_proof.evaluate_walkthrough_gate(
            config,
            ws,
            repo_key=gate_repo,
            tree_sha=judged[gate_repo],
            tree_commits=to_show,
            require_deployed=must,
            deployed_with_another=subject.parts,
            work_id=wid,
            contract_gen=gen if gen > 0 else None,
            require_walkthrough=gate_wt,
            require_evaluator=eff_eval,
            expected_environment=expected_environment,
            expected_frontend_sha=expected_frontend_sha,
            expected_backend_sha=expected_backend_sha,
            expected_deployment_id=expected_deployment_id,
            now=ts,
            _policy=policy,
            _verdicts=verdicts,
        )
        evaluator_receipt = cast(
            dict[str, Any] | None, wt_gate.get("walkthrough_receipt")
        )
        said = cast(list[str], wt_gate.get("reasons", []))
        elsewhere = ("deployment_", "Walkthrough environment mismatch")
        if must and (
            evaluator_receipt is None or any(r.startswith(elsewhere) for r in said)
        ):
            later = "If a later commit runs there, close the item by that one."
            for member in must:
                line, own = told.lines.get(member, ""), subject.lines.get(member, ())
                made = subject.made_on.get(member, {}).get(line)
                if made and line not in own:
                    # That one runs there, and never the commit that is judged.
                    later = (
                        f"{line.removeprefix(parity.REMOTE)} has what a landing made of"
                        f" it, {made}. Close the item by that one:"
                        f" `{call.by_commit(made, member)}`."
                    )
            reasons.append(
                f"deployment_unproven: {', '.join(must)}: a"
                f" deployment is required in {stages[0]} and no walkthrough of this item"
                " shows the commit being closed running there. Capture one against the"
                f" deployment: `harness ui walkthrough --work {wid} --env {stages[0]}"
                f" --flow <flow.json>`. {later}"
            )
        if not wt_gate["ok"]:
            reasons.extend(said)
        else:
            # Required and accepted: this is the receipt the gate validated.
            walked = evaluator_receipt

    held = _held_by(verdicts.values(), files, left, subject)
    reasons.extend(f"evaluation_rejected: {said}{close_it}" for said, _ in held)
    # The runs together have to have been given every file of the item. Where one of its
    # criteria is waived, the close says so already and a refusal would undo the waiver.
    # An entry a person vouches for is no claim that the item is tested.
    left_out, never_tested = (
        _not_tested(files, lies, tested.values()) if tested else ([], [])
    )
    if (
        left_out
        and not waivers_used
        and any(classes[code] in ("test", "api_calc") for code in tested)
    ):
        again = _verify_again(run_left, left, list(tested), classes, at=at)
        line = _files_not_tested(list(tested), left_out, len(files), again)
        only = "" if reasons or pending else " Nothing else keeps the item open."
        reasons.append(f"{line}{only}")
    ok = len(reasons) == 0

    # Certification has three parts. Each is worked out here, each time it is stated.
    # The item as the person finds it when reading these lines.
    after = closed_item if closing and ok else left
    judged_at = _as_handed_in(ws, subject, files, after, call)
    if judged_at and not ok:
        # What all the others are about, so it comes before them.
        reasons.insert(0, judged_at)
    run_after = run_left if after is left else _verify_command(ws, after)
    missing = _not_shown_to_be_in(subject, after, call)
    waived = [str(w["code"]) for w in waivers_used]
    if waived:
        missing.append(
            f"proof_waived: {_some(waived)} {'is' if len(waived) == 1 else 'are'}"
            " waived, not proved."
        )
    if by_hand:
        missing.append(
            f"proof_by_hand: {_some(by_hand)} rest{'s' if len(by_hand) == 1 else ''}"
            " on an entry made by hand, not on machine evidence."
        )
    if left_out and ok:
        again = _verify_again(
            run_after, after, list(tested), classes, at=at, close=call.command()
        )
        missing.append(_files_not_tested(list(tested), left_out, len(files), again))
    if never_tested:
        missing.append(
            f"proof_not_by_file: a run is proof of single files, and"
            f" {_some(never_tested)} {'is' if len(never_tested) == 1 else 'are'} no file"
            " in a repository, so nothing shows that everything there was tested. The"
            " item closes as verified. To have the work certified, start a fresh item"
            " that names its files one by one."
        )
    if local_runs:
        missing.append(
            f"{proof_plan.LOCAL}: {_some(local_runs)}"
            f" rest{'s' if len(local_runs) == 1 else ''} on a run made while something"
            " it could read was in no commit or could not be read (another file of the"
            " checkout, or the settings that choose its tests), so no run on the exact"
            " tree proves it. To have the work certified, run"
            f" {_verify_again(run_after, after, local_runs, classes, at=at, close=call.command() if ok else '')}"
            " once that is committed or gone."
        )
    if machine_verified == 0 and not (gate_wt or waived or by_hand):
        missing.append(
            "no_machine_proof: this item's contract requires nothing, so nothing is"
            " proved by machine evidence."
            if gen > 0
            else "no_machine_proof: this item has no contract, so nothing is proved by"
            f' machine evidence. Write one: `harness work spec {_named(after)} --ac "AC-1|test|..."`.'
        )
    # An evaluator's pass of the item's own walkthrough, or, where no walkthrough is
    # asked for, an independent code review that was given the item's files.
    review = None if gate_wt else verdicts.get(("review", subject.repo))
    outside = review is not None and bool(review.evaluated_id) and "" in lies_in
    evaluation = {"kind": "", "id": "", "identity_source": "none"}
    if walked is not None and walked.get("evaluation_counts"):
        evaluation = {
            "kind": "walkthrough",
            "id": str(walked["walkthrough_id"]),
            "identity_source": str(walked["evaluator_identity_source"]),
        }
    elif review is not None and review.evaluated_id and not outside:
        evaluation = {
            "kind": "review",
            "id": review.evaluated_id,
            "identity_source": "self_declared",
        }
    elif producers.unknown:
        # Another review could not help, so none is asked for.
        missing.append(
            f"evaluation_family_unknown: {receipts.unknown_producer(producers.unknown)},"
            " so no review can be shown to be independent of this item. It closes as"
            f" verified. To have the work certified, {receipts.FRESH_ITEM}."
        )
    elif walked is not None:
        missing.append(
            str(walked.get("evaluation_note") or "")
            or f"evaluation_missing: walkthrough {walked['walkthrough_id']} has no"
            " independent evaluator's pass. Ask for its evaluation: `harness consult"
            f" --mode evaluate --work-id {wid} --walkthrough-receipt"
            f" {walked['walkthrough_id']}`."
        )
    elif outside:
        missing.append(f"evaluation_does_not_cover: {FILE_IN_NO_REPOSITORY}")
    else:
        members = [m for m in judged if m != subject.repo]
        parts = [verdicts.get(("review", member)) for member in members]
        whole = bool(parts) and all(v is not None and v.evaluated_id for v in parts)
        missing.append(
            _review_shortfall(review, files, after, members if whole else ())
        )
    matches: dict[str, Any] = {}
    shown = False
    if walked is not None:
        # The close rests on a walkthrough. Whether that shows the deployment decides
        # what the close is worth: where one is required, it was not accepted without.
        fact = cast(dict[str, Any], wt_gate["deployment"])
        matches = cast(dict[str, Any], fact["matches"])
        not_shown = deployment_not_shown(
            cast(list[str], fact["not_shown"]),
            str(walked["repo"]),
            subject,
            call,
            spared,
        )
        missing.extend(not_shown)
        shown = not not_shown
    if pending:
        missing.append(pending)
    certification = _certification(
        ok,
        len(reasons),
        missing,
        {
            "proof": {
                "machine": machine_verified,
                "manual": len(by_hand),
                "waived": len(waived),
                "not_counted_waivers": len(waivers_not_counted),
            },
            "evaluation": evaluation,
            "deployment": {
                "required": "by_settings"
                if must
                else "at_the_close"
                if pending
                else "by_walkthrough_gate"
                if eff_wt
                else "not_asked",
                "environment": " and ".join(stages) or expected_environment.strip(),
                "matches": matches,
                "shown": shown,
            },
            "trees": judged,
        },
    )
    decision = {
        "ok": ok,
        "certified_eligible": certification["state"] == "certified",
        "certification": certification,
        "evaluator_identity_source": evaluation["identity_source"]
        if evaluation["kind"]
        else evaluator_receipt["evaluator_identity_source"]
        if evaluator_receipt
        else "none",
        "work_id": wid,
        "item_version": item["version"],
        "contract_gen": gen,
        "required_count": len(req_criteria),
        "satisfied_count": satisfied,
        "unresolved": unresolved,
        "waivers_used": waivers_used,
        "waivers_not_counted": waivers_not_counted,
        "evaluator_receipt": evaluator_receipt,
        "deployment_matches": matches,
        "proof": {
            code: str(attempt["evidence_ref"])
            for code, attempt in latest_attempts.items()
            if code in classes and code not in still_open and code not in active_waivers
        },
        # The one line that counts for each repository. Where nothing but the root says
        # it, it is not kept: the root can follow another one tomorrow.
        "lines": {
            member: told.lines.get(member) or named[0]
            for member, named in lines.items()
            if member in told.lines or "" not in named
        },
        "files_not_tested": left_out,
        "tested_item_files": bool(files and tested)
        and not (left_out or never_tested or local_runs),
        "verification_proof": {
            code: said if isinstance(said, dict) else _proof_said(run_after, *said)
            for code, said in receipt_said.items()
        },
        "rejected_reviews": {
            v.rejected_id: {
                "given": list(v.rejected_paths),
                "asked_for_by": v.rejected_for,
                "summary": v.rejected_summary,
            }
            for _, v in held
        },
        "rejections": sorted({v.rejected_id for _, v in held}),
        "main_folder": {},
        "judged_at": judged_at,
        "reasons": reasons,
    }
    if landed:
        stand = {v.repo for v in verdicts.values() if v.stands}
        decision.update(walkthrough_gate=wt_gate, elsewhere=subject.elsewhere(stand))
    if not on_screen:
        decision.update({member: {} for member in FOR_THE_SCREEN})
    if not closing and not subject.stops:
        # What the close says as well. It asks once more, with the line that the item goes to.
        _keep_certification(decision, item, last)
    return decision


def read_recovery_pointer(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str = "",
    *,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Fast O(1) pointer-only contract recovery summary for `SessionStart`/`harness brief` (ZERO raw prompt text!)."""
    path = db_path(config, workspace)
    if not path.is_file():
        return None
    ts = int(time.time()) if now is None else now
    try:
        conn = files.open_sqlite(path, timeout=1.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "work_criteria" not in tables:
            return None
        row = _latest_active_row(
            conn, radar.owner_ids(thread_id) if thread_id else None, contract_only=True
        )
        if row is None:
            return None
        wid = str(row["id"])
        gen = int(row["active_contract_gen"])
        counts = conn.execute(
            """WITH latest AS (
                 SELECT criterion_code, ok,
                        ROW_NUMBER() OVER (PARTITION BY criterion_code ORDER BY created_at DESC, rowid DESC) AS rn
                 FROM proof_attempts
                 WHERE work_id = ? AND generation = ?
               ),
               waived AS (
                 SELECT DISTINCT criterion_code
                 FROM proof_waivers
                 WHERE work_id = ? AND generation = ? AND revoked_at = 0 AND expires_at > ?
               )
               SELECT
                 COUNT(*) AS total_req,
                 SUM(CASE WHEN (l.ok = 1 OR w.criterion_code IS NOT NULL) THEN 1 ELSE 0 END) AS sat_req
               FROM work_criteria c
               LEFT JOIN latest l ON l.criterion_code = c.code AND l.rn = 1
               LEFT JOIN waived w ON w.criterion_code = c.code
               WHERE c.work_id = ? AND c.generation = ? AND c.required = 1""",
            (wid, gen, wid, gen, ts, wid, gen),
        ).fetchone()
        total_req = int(counts["total_req"] or 0) if counts is not None else 0
        sat_req = int(counts["sat_req"] or 0) if counts is not None else 0
        ref_row = conn.execute(
            "SELECT COUNT(*) FROM work_references WHERE work_id = ? AND generation = ?",
            (wid, gen),
        ).fetchone()
        ref_cnt = int(ref_row[0] or 0) if ref_row is not None else 0
        return {
            "work_id": str(row["colophon_key"] or wid),
            "internal_id": wid,
            "generation": gen,
            "required_count": total_req,
            "unresolved_count": max(0, total_req - sat_req),
            "reference_count": ref_cnt,
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# harness: commands-about item
def format_contract_spec_text(spec: Mapping[str, Any]) -> str:
    item = cast(dict[str, Any], spec["item"])
    gen = int(spec.get("generation", 0))
    lines = [
        f"Work Contract {item['id']} v{gen} [{item['status']}] — {item['title']}",
    ]
    lines.append("  Certification: cached only, not revalidated")
    lines.append(
        f"  Latest walkthrough evaluator_identity_source={spec['evaluator_identity_source']}"
    )
    if item.get("remote_status"):
        lines.append(f"  remote_status: {item['remote_status']}")
    criteria = cast(list[dict[str, Any]], spec.get("criteria", []))
    if criteria:
        lines.append(f"  Acceptance Criteria ({len(criteria)}):")
        for c in criteria:
            req_tag = "REQ" if c["required"] else "OPT"
            st = str(c["derived_status"]).upper()
            lines.append(
                f"    [{st}] {c['code']} ({req_tag}, proof={c['proof_class']}): {c['text']}"
            )
            aside = cast(list[dict[str, Any]], c.get("waivers_not_counted") or [])
            if aside:
                lines.append(f"      {_waivers_aside_text(aside)}")
    else:
        lines.append(
            "  Acceptance Criteria: none pinned yet"
            f' (`harness work spec {_named(item)} --ac "AC-1|test|..."`).'
        )
    invs = cast(list[dict[str, Any]], spec.get("invariants", []))
    if invs:
        lines.append(f"  Typed Invariants ({len(invs)}):")
        for inv in invs:
            u = f" unit={inv['unit']}" if inv.get("unit") else ""
            lines.append(f"    - {inv['id']} [{inv['kind']}{u}]: {inv['label']}")
    refs = cast(list[dict[str, Any]], spec.get("references", []))
    if refs:
        lines.append(f"  Approved References ({len(refs)}):")
        for r in refs:
            lines.append(f"    - {r['id']} ({r['kind']}) {r['label']}: {r['uri']}")
    return "\n".join(lines)
