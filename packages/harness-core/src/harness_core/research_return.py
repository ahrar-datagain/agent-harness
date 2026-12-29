import hashlib
import json
import re
import sqlite3
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import migration_view, neighbours, neighbours_list, start_provider, t3_runs, threads
from harness_core.neighbours import Row

_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "project_id", "created_at", "updated_at", "payload_json"), "TEXT"),
    _RUNS: {**dict.fromkeys(("run_id", "thread_id", "requested_at", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
    _MESSAGES: dict.fromkeys(("thread_id", "message_id", "run_id", "role", "payload_json"), "TEXT"),
}
_INDEXES: Final = {_THREADS + "_project_updated_idx": ("project_id", "updated_at"), _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal")}
_FIRST: Final = f"""
    SELECT t.thread_id, t.project_id, t.created_at, r.run_id, r.requested_at,
           json_extract(r.payload_json, '$.modelSelection'), json_extract(m.payload_json, '$.text'),
           json_extract(m.payload_json, '$.senderThreadId', '$.linkedSender.environmentId', '$.linkedSender.threadId')
      FROM json_each(?) k CROSS JOIN {_THREADS} t INDEXED BY {_THREADS}_project_updated_idx
        ON t.project_id=json_extract(k.value, '$[0]') AND t.updated_at >= json_extract(k.value, '$[1]')
       AND t.created_at >= json_extract(k.value, '$[1]') AND t.created_at < json_extract(k.value, '$[2]')
      CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id=t.thread_id AND r.ordinal=1
      CROSS JOIN {_MESSAGES} m ON m.message_id=json_extract(r.payload_json, '$.userMessageId') AND m.thread_id=t.thread_id
     WHERE t.thread_id GLOB 'mcp:launch:*' AND json_valid(t.payload_json) AND json_valid(r.payload_json) AND json_valid(m.payload_json)
       AND json_extract(t.payload_json, '$.delegatedFrom') IS NULL AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
       AND json_extract(r.payload_json, '$.delegatedTaskId') IS NULL AND json_extract(r.payload_json, '$.manualContinuationOfRunId') IS NULL
       AND json_extract(m.payload_json, '$.attachments[0]') IS NULL AND json_extract(m.payload_json, '$.scheduledTaskId') IS NULL
       AND json_extract(r.payload_json, '$.providerInstanceId')=json_extract(r.payload_json, '$.modelSelection.instanceId')
       AND m.role='user' AND (m.run_id IS NULL OR m.run_id=r.run_id) AND json_extract(m.payload_json, '$.createdBy')='agent'
"""
_TAG: Final = "\tresearch:"


class Return(NamedTuple):
    provider: str
    project: str
    at: float
    until: float
    identity: str
    request: str
    caller: str

    def receipt(self) -> str:
        return _TAG + neighbours_list.text(self)


def saved(reason: str) -> Return | None:
    raw = reason.partition(_TAG)[2]
    return Return(*json.loads(raw)) if raw else None


def accepted(state: Path, now: float) -> list[Row]:
    from harness_core import places

    with neighbours.opened(state) as db:
        rows = migration_view.kept(db, "research_received").get("research_received", ()) if db else ()
    valid = (cast(Row, one) for one in rows if isinstance(one, dict))
    return [one for one in valid if isinstance(one.get("at"), (float, int)) and 0 <= now - one["at"] < places.KEPT_S]


def _key(*values: object) -> str:
    return hashlib.sha256(neighbours_list.text(values).encode()).hexdigest()


def _order(row: Row, here: str) -> Return | None:
    from harness_core import limits_read, places

    if row.get("tool") != places.LAUNCH or row.get("role") != "research" or row.get("destination") != here:
        return None
    try:
        issuer, target, by, at = row["issuer"], row["target"], row["fallback"], row["at"]
        if (
            not here
            or not row["request"]
            or not row["project"]
            or not row["source"]
            or not row["there"]
            or not row["repos"]
            or len(issuer) != 2
            or not all(neighbours.ADDRESS.fullmatch(name) for name in issuer)
            or (issuer[0] == here and row["project"] != row["source"])
            or not set(row["there"]) <= set(row["repos"])
            or not re.fullmatch("[a-f0-9]{64}", row["message"])
            or by not in limits_read.PROVIDERS
            or target["providerInstanceId"] not in limits_read.PROVIDERS
            or by == target["providerInstanceId"]
            or not target["model"]
            or not isinstance(target["options"], dict)
            or at >= row["until"]
        ):
            return None
        key = _key(here, row["project"], issuer, row["message"], target)
        return Return(by, row["project"], at, min(at + places.FRESH_S, row["until"]), key, _key(issuer, row["request"]), "\t".join(issuer))
    except LookupError, TypeError, ValueError:
        return None


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()[:19]


def _matches(here: str, orders: Collection[Return]) -> dict[str, list[tuple[str, str]]]:
    projects = defaultdict[str, list[Return]](list)
    by_key = defaultdict[str, list[Return]](list)
    for order in orders:
        projects[order.project].append(order)
        by_key[order.identity].append(order)
    spans = [(project, _iso(min(o.at for o in group)), _iso(max(o.until for o in group) + 1)) for project, group in projects.items()]
    found = defaultdict[str, list[tuple[str, str]]](list)
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_extract", "json_valid", "glob")) as db:
        for name, project, created, run, requested, model, text, sender in db.execute(_FIRST, (json.dumps(spans),)):
            local, remote, linked = json.loads(sender)
            if not isinstance(text, str) or not text or not model or not (local and not (remote or linked) or remote and linked and not local):
                continue
            try:
                target = start_provider.requested({"modelSelection": json.loads(model)}, False)
                first, when = (datetime.fromisoformat(v).timestamp() for v in (created, requested))
            except AttributeError, LookupError, TypeError, ValueError, OverflowError:
                continue
            identity = _key(here, project, [remote or here, linked or local], hashlib.sha256(text.encode()).hexdigest(), target)
            for order in by_key.get(identity, ()):
                if order.at <= first <= when < order.until:
                    found[order.request].append((name, run))
    return found


def returns(state: Path, runs: Mapping[str, tuple[str, str]], kept: Collection[sqlite3.Row], now: float) -> tuple[dict[str, Return], set[str]]:
    if not runs:
        return {}, set()
    here = threads.machine()
    result = {r["run"]: one for r in kept if r["run"] in runs and runs[r["run"]][0] == r["thread"] and (one := saved(r["why"]))}
    uncertain = set(result)
    times = defaultdict[str, list[float]](list)
    for _, first in runs.values():
        project, at = json.loads(first)
        times[project].append(datetime.fromisoformat(at).timestamp())
    for when in times.values():
        when.sort()
    orders: list[Return] = []
    for row in accepted(state, now):
        if (order := _order(row, here)) and (asked := times.get(order.project)):
            i = bisect_left(asked, order.at)
            if i < len(asked) and asked[i] < order.until:
                orders.append(order)
    orders.extend(set(result.values()) - set(orders))
    if not orders:
        return {}, set()
    matches = _matches(here, orders)
    counts = Counter(key for values in matches.values() for key in values)
    issued = Counter(order.request for order in orders)
    for order in orders:
        for thread, run in matches[order.request]:
            if run in runs and runs[run][0] == thread:
                if issued[order.request] == len(matches[order.request]) == counts[thread, run] == 1 and result.get(run, order) == order:
                    result[run] = order
                    uncertain.discard(run)
                else:
                    uncertain.add(run)
    return result, uncertain


def completed(rows: Collection[sqlite3.Row]) -> dict[str, str]:
    pending = {row["run"]: order for row in rows if (order := saved(row["why"]))}
    if not pending:
        return {}
    query = f"""
        SELECT r.run_id, json_extract(x.payload_json, '$.providerInstanceId')
          FROM json_each(?) k CROSS JOIN {_RUNS} r ON r.run_id = k.value
          CROSS JOIN {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx ON x.thread_id = r.thread_id AND x.ordinal = (
              SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx WHERE y.thread_id = r.thread_id
                AND {threads.began("y")} ORDER BY y.ordinal DESC LIMIT 1)
         WHERE x.status = 'completed' AND x.ordinal > r.ordinal
           AND json_extract(x.payload_json, '$.userMessageId') = 'harness:limit:' || r.run_id || ':message'
    """
    with t3_runs.table_reader(
        {_RUNS: {**_COLUMNS[_RUNS], "status": "TEXT"}}, {_RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal")}, functions=("json_extract", "json_valid")
    ) as db:
        return {run: pending[run].caller for run, provider in db.execute(query, (json.dumps([*pending]),)) if provider == pending[run].provider}
