"""Which ordinary desk hand-ins prove a result for a particular work item.

Only the writer can bind a hand to the work then open in that checkout. The
nightly count checks what actually ran and who read it, even after a retry.
Nothing in the author's or reader's prose identifies a ticket.
"""

import hashlib
import json
import os
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from harness_core import (
    consult,
    desk,
    fresh_readers,
    migration_view,
    neighbours,
    parity,
    paths,
    radar,
    readings,
    receipts,
    work,
    work_scope,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID

from . import proof

type Row = dict[str, Any]
type Project = tuple[Path, Mapping[str, Path], list[Row]]
type Pair = tuple[str, str]


_FIELDS = """w.id,w.created_at,w.colophon_workspace_id,w.project_key,w.colophon_key,
             w.thread_id,w.title,w.active_contract_gen,w.scope_json,w.files_json"""


_WORDS = ("text", "asked", "seen", "unchecked", "different", "file")


def _signature(piece: Row) -> str:
    return hashlib.sha256(
        json.dumps([piece.get(k) for k in (*_WORDS, "repo", "base", "tip")]).encode()
    ).hexdigest()


def _claim(
    workspace: str, row: sqlite3.Row, member: str, folder: str, branch: str, tip: str
) -> Row:
    """The same exact ticket, contract and paths at hand-in and at the nightly read."""
    scope, identity, known = proof.identity(
        workspace,
        row["id"],
        row["created_at"],
        row["colophon_workspace_id"],
        row["project_key"],
        row["colophon_key"],
    )
    if not known or not row["id"] or not branch:
        return {}
    bound = work_scope.decode(row["scope_json"])
    if bound.keys() != {member} or not any(
        s["checkout"] == folder and s["branch"] == branch and s["commit"] in ("", tip)
        for s in bound[member]
    ):
        return {}
    names: object = json.loads(row["files_json"])
    if (
        not isinstance(names, list)
        or not names
        or not all(
            isinstance(x, str)
            and x
            and "\0" not in x
            and not x.startswith("/")
            and ".." not in x.split("/")
            and Path(x).as_posix() == x
            and x != "."
            for x in cast(list[object], names)
        )
    ):
        return {}
    return {
        "scope": scope,
        "id": identity,
        "start": row["created_at"],
        "member": member,
        "files": names,
        "branch": branch,
        "contract": row["active_contract_gen"],
        "order": hashlib.sha256(row["title"].encode()).hexdigest(),
    }


def bind(state: Path, thread: str, unit: str, piece: readings.Piece, now: float) -> Row:
    """A private snapshot, before the readings write. Never wait for work or run Git here."""
    try:
        root = radar.resolve_workspace(piece.folder)
        store = work.db_path(paths.resolve(state_dir=str(state)), root)
        with migration_view.opened(store, wait=0) as db:
            if not db or not thread:
                return {}
            db.row_factory = sqlite3.Row
            # Same partial index as open_items_for_thread. A second item is
            # enough to rule out using the writer's current work as identity.
            rows = db.execute(
                f"""SELECT {_FIELDS},(SELECT max(id) FROM work_events) AS event
                      FROM work_items w WHERE w.thread_id=?
                       AND w.status NOT IN ('done','landed','closed_unverified')
                     ORDER BY w.updated_at DESC,w.id DESC LIMIT 2""",
                (thread,),
            ).fetchall()
        if len(rows) != 1 or not 0 < rows[0]["created_at"] <= now:
            return {}
        branch = parity.stands_on(piece.folder).removeprefix("refs/heads/")
        member = receipts.canonical_repo_key(piece.folder, root)
        claim = _claim(
            store.stem, rows[0], member, str(piece.folder), branch, piece.tip
        )
        if claim:
            claim.update(
                unit=unit,
                event=rows[0]["event"] or 0,
                signature=_signature(piece._asdict()),
            )
        return claim
    except (*readings.broken(), RecursionError, OverflowError):
        # Like a missing store, this is reported as unknown scope by augment.
        return {}


def _unchanged(
    config: paths.HarnessPaths, root: Path, hands: dict[str, Row]
) -> set[str]:
    """Check against the current work record, including a change and change back in one second."""
    if not hands:
        return set()
    workspace = radar.workspace_id(root)
    writers = sorted({hand["thread"] for hand in hands.values()})
    valid = set[str]()
    with work.open_db(config, root) as db:
        if not db:
            return valid
        rows = db.execute(
            f"""SELECT {_FIELDS}, max(e.id) AS event
                  FROM json_each(?) j CROSS JOIN work_items w ON w.thread_id=j.value
                  LEFT JOIN work_events e ON e.work_id=w.id AND e.kind IN ('start','contract_updated')
                 GROUP BY w.id""",
            (json.dumps(writers),),
        )
        for row in rows:
            _, wid, _ = proof.identity(
                workspace, row["id"], row["created_at"], "", "", ""
            )
            if not (hand := hands.get(wid)):
                continue
            saved = hand["binding"]
            if (row["event"] or 0) > saved.get("event", -1) or row["thread_id"] != hand[
                "thread"
            ]:
                continue
            current = _claim(
                workspace,
                row,
                saved["member"],
                hand["piece"]["folder"],
                saved["branch"],
                hand["tip"],
            )
            if current and saved == current | {
                "unit": hand["unit"],
                "event": saved["event"],
                "signature": _signature(hand["piece"]),
            }:
                valid.add(wid)
    return valid


def _object(value: object) -> Row:
    return cast(Row, value) if isinstance(value, dict) else {}


def _verdict(hand: Row, end: int) -> str:
    """An actual final reading of this hand. An allowed request alone proves nothing."""
    if hand["state"] not in (readings.GO, readings.FIX):
        return ""
    about = hand["about"]
    try:
        by, model = about["by"]
        machine, reader = neighbours.address(hand["reader"])
        target = readings.target_from(json.loads(hand["target"]))
        provider, ran = target["providerInstanceId"], target["model"]
        may = about["may"]
        wrote = set(about["wrote"])
        authors = wrote | set(about["perhaps"]) | set(about["helped"])
        hands = readings.hands([(provider, ran)])
        if not (
            hand["at"] <= hand["said"] < hand["asked"] <= hand["began"]
            and hand["began"] < hand["ended"] < end
            and hand["started"] in (0, hand["began"])
            and (not hand["over"] or hand["over"] >= hand["ended"])
            and not hand["halted"]
            and machine
            and reader
            and machine == target.get("environmentId", machine)
            and model.strip()
            and model.lower() != "unknown"
            and ran.lower() != "unknown"
            and by in wrote
            and hand["own"] == f"{by}/{model}"
            and hand["model"] == f"{provider}/{ran}"
            and hands
            and all(receipts.is_known_provider(who) for who in authors)
            and hands.isdisjoint(map(consult.normalize_provider, authors))
            and receipts.is_independent_reviewer_actor(
                author_provider=by,
                author_thread=hand["thread"],
                author_model=model,
                reviewer_provider=provider,
                reviewer_thread=reader,
                reviewer_model=ran,
            )
            and all(type(ok) is bool for _, _, _, ok in may)
            and fresh_readers.allows(may, target)
        ):
            return ""
        found = json.loads(hand["found"])
        if hand["state"] == readings.GO:
            return readings.GO if found == [] else ""
        if type(found) is list and any(
            isinstance(line, str)
            and line.partition(" ")[0] in readings.WEIGHTS
            and line.partition(" ")[2].strip()
            for line in cast(list[object], found)
        ):
            return readings.FIX
    except ValueError, TypeError, LookupError, AttributeError, RecursionError:
        return ""
    return ""


def _hands(state: Path, first: int, end: int) -> list[Row]:
    """Join the one non-void reading, without borrowing another writer's verdict on the same tip."""
    with migration_view.opened(readings.store(state)) as db:
        if (
            not db
            or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='reading_hands'"
            ).fetchone()
        ):
            return []
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """SELECT h.thread,h.tip,h.unit,h.at,h.about,h.began AS started,h.over,
                      r.at AS asked,r.state,r.began,r.ended,r.own,r.target,r.model,r.reader,r.found,r.halted
                 FROM reading_hands h LEFT JOIN readings r ON r.tip=h.tip AND r.state<>'void'
                  AND r.thread=h.thread AND r.unit=h.unit AND r.lead=h.lead
                  AND r.repo=json_extract(h.about,'$.piece.repo')
                  AND r.base=json_extract(h.about,'$.piece.base')
                WHERE h.at < ? AND (h.at >= ? OR json_extract(h.about,'$.said') >= ? OR r.ended >= ?)""",
            (end, first, first, first),
        )
        hands: list[Row] = []
        for row in rows:
            about = _object(json.loads(row["about"]))
            said = about.get("said", row["at"])
            if not 0 < said < end:
                continue
            piece = _object(about.get("piece"))
            hands.append(
                dict(row)
                | {
                    "about": about,
                    "said": said,
                    "piece": piece,
                    "repo": piece.get("repo", ""),
                    "binding": _object(about.get("work")),
                }
            )
    return hands


def _changes(
    repo: Path, root: Path, pairs: set[Pair]
) -> dict[Pair, tuple[str, list[str]]]:
    """The tree and all changed paths, including deletions. The reader's summary can be truncated."""
    from harness_core import own_changes

    here = set(own_changes.here(repo, {oid for pair in pairs for oid in pair}))
    wanted = [f"{tip} {base}\n" for tip, base in pairs if tip in here and base in here]
    if not wanted:
        return {}
    # With --stdin each line supplies the parent to compare against. A pair
    # of NULs separates records, a single NUL separates names within a record.
    raw = parity.read(
        repo,
        "diff-tree",
        "--stdin",
        "-r",
        "--no-renames",
        "--name-only",
        "-z",
        "--format=%x00%H%x00%T%x00%P",
        data="".join(wanted).encode(),
    )
    prefix = repo.relative_to(root)
    changed = dict[Pair, tuple[str, list[str]]]()
    for block in os.fsdecode(raw).strip("\0").split("\0\0") if raw else ():
        tip, tree, base, names = block.split("\0", 3)
        if (tip, base) in pairs and OID.fullmatch(tree):
            changed[tip, base] = (
                tree,
                [
                    (prefix / name).as_posix()
                    for name in names.removeprefix("\n").split("\0")
                ],
            )
    return changed


def _runs(config: paths.HarnessPaths, root: Path, hands: list[Row]) -> None:
    """Look for actual attempts by these writers, including those before a work submit."""
    if not hands:
        return
    wanted = {(h["member"], h["tree"], h["thread"]) for h in hands}
    # Seek each tree once. One writer can have a long history of runs and
    # several writers can have tested the same tree.
    trees = sorted({(repo, tree) for repo, tree, _ in wanted})
    with receipts.open_db(config, root) as db:
        if not db:
            return
        ids = [
            receipt
            for receipt, repo, tree, writer in db.execute(
                """SELECT r.receipt_id,r.repo,r.tree_sha,r.thread_id
                     FROM json_each(?) j CROSS JOIN receipts r
                       ON r.repo=j.value->>0 AND r.tree_sha=j.value->>1""",
                (json.dumps(trees),),
            )
            if (repo, tree, writer) in wanted
        ]
    seen = proof.evidence(config, root, [], run_ids=ids)
    runs = defaultdict[tuple[str, str, str], list[Row]](list)
    for run in seen.runs.values():
        runs[run["repo"], run["tree_sha"], run["thread_id"]].append(run)
    for hand in hands:
        row, member, tree = hand["row"], hand["member"], hand["tree"]
        rejected = seen.rejected.get((member, tree), (0, 0))[1]
        capture = seen.captures.get((member, tree), -1)
        judged = int(hand["ended"])
        if rejected >= judged or capture == 0 or capture >= judged:
            row.update(
                state="failed", reason="rejected", at=max(row["at"], rejected, capture)
            )
            continue
        covered = set[str]()
        needs_ways = False
        failure = 0
        touches = receipts.touching(hand["changed"])
        _, reader = neighbours.address(hand["reader"])
        for run in runs[member, tree, hand["thread"]]:
            if not (
                hand["since"] <= run["created_at"] <= hand["said"]
                and receipts.same_host(run["provider"], hand["about"]["by"][0])
                and reader not in run["author_ids"]
                and (not run["author_ids"] or hand["thread"] in run["author_ids"])
                and touches(run["targets"])
            ):
                continue
            row["reason"] = "tests"
            if not run["ok"]:
                failure = max(failure, int(run["created_at"]))
            elif run["failed_later"]:
                failure = max(
                    failure, seen.failed.get(run["failed_later"]) or int(row["at"])
                )
            elif run["receipt_id"] in seen.without_suite and set(run["targets"]) == set(
                hand["changed"]
            ):
                needs_ways = True
            elif (
                receipts.receipt_has_executed_tests(run)
                and seen.refused.get((run["receipt_id"], True)) == ""
            ):
                covered.update(run["targets"])
        if receipts.covers_files(hand["changed"])(covered):
            row.update(state="accepted", reason="handin")
        elif failure:
            row.update(state="failed", reason="tests", at=max(row["at"], failure))
        elif needs_ways:
            row.update(reason="ways_handin", since=hand["since"])


def _unknown(hand: Row) -> Row:
    """A scope of its own. A legacy hand cannot be joined to a ticket by tip."""
    key = json.dumps(["hand", hand["repo"], hand["thread"], hand["tip"]]).encode()
    return {
        "scope": hashlib.sha256(b"unbound" + key).hexdigest(),
        "id": hashlib.sha256(key).hexdigest(),
        "start": 0,
        "at": int(hand["said"]),
        "state": "unknown",
        "reason": "scope",
        "revisions": {},
        "serious": False,
    }


def _project(
    config: paths.HarnessPaths, project: Project, hands: list[Row], first: int, end: int
) -> list[Row]:
    root, repos, rows = project
    current = {row["id"]: dict(row) for row in rows}
    latest = dict[str, Row]()
    for hand in hands:
        bound = hand["binding"]
        row = current.get(bound.get("id", ""))
        if not (
            row
            and row["scope"] == bound.get("scope")
            and row["start"] == bound.get("start")
            and hand["unit"] == bound.get("unit")
            and hand["piece"].get("tip") == hand["tip"]
        ):
            missing = _unknown(hand)
            current[missing["id"]] = missing
            continue
        wid = row["id"]
        other = latest.get(wid)
        if other and other["said"] == hand["said"]:
            other["stale"] = True
        elif not other or other["said"] < hand["said"]:
            latest[wid] = hand

    unchanged = _unchanged(config, root, latest)
    grouped = defaultdict[str, list[Row]](list)
    for wid, hand in latest.items():
        row = current[wid]
        revisions = {hand["repo"]: hand["tip"]}
        reopened = row["state"] == "reopened"
        if row["serious"] or row["state"] in ("withdrawn", "failed", "accepted"):
            continue
        if reopened:
            if row["at"] >= int(hand["said"]) or row["revisions"] == revisions:
                continue
        elif row["revisions"] and row["revisions"] != revisions:
            continue
        elif row["state"] == "unknown":
            if (
                row["reason"] not in ("receipt", "review")
                or row["revisions"] != revisions
            ):
                continue
        elif row["state"] != "open" or row["at"] > hand["said"]:
            continue
        if wid not in unchanged:
            row.update(
                state="unknown", reason="scope", at=max(row["at"], int(hand["said"]))
            )
            continue
        hand["since"] = row["at"] + 1 if reopened else row["start"]
        hand["row"] = row
        row.update(
            at=max(row["at"], int(hand["said"])), state="unknown", reason="review"
        )
        if hand.get("stale") or not (verdict := _verdict(hand, end)):
            continue
        row.update(at=max(row["at"], int(hand["ended"])), reason="revision")
        hand["verdict"] = verdict
        hand["pair"] = hand["tip"], hand["piece"].get("base", "")
        if all(OID.fullmatch(oid) for oid in hand["pair"]):
            grouped[hand["repo"]].append(hand)

    pending = list[Row]()
    for repo, batch in grouped.items():
        # harness: allow-loop-io one Git batch per repository
        changes = _changes(repos[repo], root, {h["pair"] for h in batch})
        member = receipts.canonical_repo_key(repos[repo], root)
        for hand in batch:
            row = hand["row"]
            if hand["pair"] not in changes or member != hand["binding"]["member"]:
                continue
            tree, changed = changes[hand["pair"]]
            files = hand["binding"]["files"]
            if hand["verdict"] == readings.FIX:
                row.update(
                    state="failed",
                    reason="rejected",
                    serious=True,
                    revisions={repo: hand["tip"]},
                )
                continue
            if not files or not changed or set(files) != set(changed):
                row["reason"] = "scope"
                continue
            row.update(revisions={repo: hand["tip"]}, reason="receipt")
            # A reader's GO is a judgement on the patch, not a claim that
            # the entire order was delivered. Use the desk's explicit answer.
            answer = hand["piece"].get("unchecked")
            nothing = desk._NOTHING  # pyright: ignore[reportPrivateUsage]
            if not isinstance(answer, str) or not nothing.fullmatch(answer.strip()):
                row["reason"] = "scope"
                continue
            hand.update(member=member, tree=tree, changed=changed)
            pending.append(hand)
    _runs(config, root, pending)
    return [row for row in current.values() if first <= row["at"] < end]


def augment(
    config: paths.HarnessPaths, projects: Mapping[str, Project], first: int, end: int
) -> dict[str, list[Row]]:
    """Reconcile each workspace once. A newer hand replaces the old one even if it never gets a reader."""
    try:
        hands = _hands(config.state, first, end)
        latest = dict[Pair, Row]()
        owners = defaultdict[str, list[str]](list)
        for project, (_, repos, _) in projects.items():
            for repo in repos:
                owners[repo].append(project)
        groups = defaultdict[str, list[Row]](list)
        for hand in hands:
            key = hand["thread"], hand["unit"]
            if old := latest.get(key):
                if old["said"] >= hand["said"]:
                    hand["stale"] = True
                if old["said"] <= hand["said"]:
                    old["stale"] = True
            if not old or hand["said"] > old["said"]:
                latest[key] = hand
            project = hand["about"].get("project", "")
            known = owners[hand["repo"]]
            if project in known:
                groups[project].append(hand)
            elif len(known) == 1:
                hand["binding"] = {}
                groups[known[0]].append(hand)
        with migration_view.opened(desk.store(config.state)) as db:
            if db and latest:
                by_tip = {(h["thread"], h["tip"]): h for h in latest.values()}
                for writer, unit, at, ready, tip, *words in db.execute(
                    """SELECT d.thread,d.unit,d.at,d.ready,d.tip,d.text,d.asked,d.seen,d.unchecked,d.different,d.file
                         FROM json_each(?) j CROSS JOIN desk_lines d ON d.thread=j.value""",
                    (json.dumps(sorted({writer for writer, _ in latest})),),
                ):
                    if (
                        (same := by_tip.get((writer, tip)))
                        and at >= same["said"]
                        and unit != same["unit"]
                    ):
                        same["stale"] = True
                    if (
                        (hand := latest.get((writer, unit)))
                        and at >= hand["said"]
                        and (
                            not ready
                            or tip != hand["tip"]
                            or words != [hand["piece"].get(k) for k in _WORDS]
                        )
                    ):
                        hand["stale"] = True
        return {
            name: _project(config, details, groups[name], first, end)
            if groups[name]
            else details[2]
            for name, details in projects.items()
        }
    except (
        sqlite3.Error,
        ValueError,
        LookupError,
        TypeError,
        RecursionError,
        OverflowError,
    ) as exc:
        raise HarnessError("numbers_handins_unreadable") from exc
