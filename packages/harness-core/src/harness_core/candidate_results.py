"""GitHub attempts are evidence about exact commit vectors. The label is descriptive."""

import json
import sqlite3
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from secrets import token_hex

from harness_core import candidate_github as github
from harness_core import parity, work
from harness_core.candidate_store import Row, Store
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan


def _tables(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS candidate_requests(
        request TEXT PRIMARY KEY, label TEXT NOT NULL, pins TEXT NOT NULL, created INTEGER NOT NULL
    ) STRICT""")
    db.execute("""CREATE TABLE IF NOT EXISTS candidate_runs(
        subject TEXT NOT NULL, repo TEXT NOT NULL, run INTEGER NOT NULL, attempt INTEGER NOT NULL,
        started TEXT NOT NULL, scope TEXT NOT NULL, state TEXT NOT NULL, evidence TEXT NOT NULL, recorded INTEGER NOT NULL,
        PRIMARY KEY(subject,repo,run,attempt)
    ) STRICT""")
    db.execute(
        """CREATE INDEX IF NOT EXISTS candidate_latest ON candidate_runs(subject,repo,started,run,attempt)"""
    )
    db.execute("""CREATE INDEX IF NOT EXISTS candidate_passes ON candidate_runs(scope,started,run,attempt)
                  WHERE state='passed'""")
    db.execute("""CREATE TABLE IF NOT EXISTS candidate_known(
        scope TEXT NOT NULL, failure TEXT NOT NULL, owner TEXT NOT NULL, until TEXT NOT NULL,
        started TEXT NOT NULL, run INTEGER NOT NULL, attempt INTEGER NOT NULL, PRIMARY KEY(scope,failure)
    ) STRICT""")


def _pins(record: Row, label: str) -> Row:
    return {"lines": record["lines"], "tips": record[label]}


def begin(store: Store, record: Row, label: str) -> Row:
    request = token_hex(12)
    pins = _pins(record, label)
    with work.open_db(store.config, store.workspace, write=True) as db:
        _tables(db)
        db.execute(
            "INSERT INTO candidate_requests VALUES(?,?,?,?)",
            (request, label, json.dumps(pins), int(time.time())),
        )
    return {"ok": True, "request": request, "label": label, **pins}


def _request(db: sqlite3.Connection | None, request: str) -> Row:
    if (
        db is not None
        and db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='candidate_requests'"
        ).fetchone()
    ):
        row = db.execute(
            "SELECT pins FROM candidate_requests WHERE request=?", (request,)
        ).fetchone()
        if row:
            return json.loads(row[0])
    raise HarnessError("candidate_unknown_request")


def _member(pins: Row, name: str) -> str:
    if not name and len(pins["tips"]) == 1:
        return next(iter(pins["tips"]))
    if name not in pins["tips"]:
        raise work.LocalRefusal(
            "candidate_repo_required",
            "Use --repo with a repository named by this request.",
        )
    return name


def _settings(repo: Path, tip: str) -> str:
    # The tip binds all tracked inputs. This narrower comparison only groups
    # known failures across commits that share the same verification settings.
    files = parity.read(
        repo,
        "ls-tree",
        "-z",
        tip,
        "--",
        ".harness.toml",
        ".github/workflows",
        "pyproject.toml",
        "pytest.ini",
        "uv.lock",
        "package.json",
        "package-lock.json",
    )
    return github.digest(files.hex())


def record(
    store: Store, request: str, repo: str, run: int | None, attempt: int | None
) -> Row:
    with work.open_db(store.config, store.workspace) as db:
        pins = _request(db, request)
        name = _member(pins, repo)
        subject = github.digest(pins)
        if run is None and attempt is None:
            row = db.execute(
                """SELECT run,attempt FROM candidate_runs WHERE subject=? AND repo=?
                ORDER BY started DESC,run DESC,attempt DESC LIMIT 1""",
                (subject, name),
            ).fetchone()
            if row:
                run, attempt = row
    if not run or not attempt:
        raise work.LocalRefusal(
            "candidate_run_required", "Supply --github RUN_ID and --attempt NUMBER."
        )
    if name not in store.repos:
        raise HarnessError("candidate_repositories_changed")
    folder = store.repos[name]
    tip = pins["tips"][name]
    # No SQLite transaction or candidate lock over GitHub or Git.
    result = github.read(
        folder,
        pins["lines"][name],
        tip,
        run,
        attempt,
        WorkspaceScan(store.config).ruleset(store.workspace),
    )
    result["settings"] = _settings(folder, tip)
    result["request"] = request
    scope = github.digest(
        [result[k] for k in ("repository", "workflow", "settings", "checks")]
    )
    ids = (subject, name, run, attempt)
    with work.open_db(store.config, store.workspace, write=True) as db:
        prior = db.execute(
            "SELECT evidence FROM candidate_runs WHERE subject=? AND repo=? AND run=? AND attempt=?",
            ids,
        ).fetchone()
        if prior:
            seen: Row = json.loads(prior[0])
            if seen["terminal"]:
                if any(
                    seen[field] != result[field]
                    for field in (
                        "state",
                        "jobs",
                        "repository",
                        "workflow",
                        "checks",
                        "policy",
                    )
                ):
                    raise HarnessError("candidate_conflicting_result")
                result = seen
        db.execute(
            """INSERT INTO candidate_runs VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(subject,repo,run,attempt) DO UPDATE SET
            started=excluded.started,scope=excluded.scope,state=excluded.state,evidence=excluded.evidence,recorded=excluded.recorded
            WHERE json_extract(candidate_runs.evidence,'$.terminal')=0""",
            (
                *ids,
                result["started"],
                scope,
                result["state"],
                json.dumps(result),
                int(time.time()),
            ),
        )
        newest = db.execute(
            """SELECT run,attempt FROM candidate_runs WHERE subject=? AND repo=?
                           ORDER BY started DESC,run DESC,attempt DESC LIMIT 1""",
            (subject, name),
        ).fetchone()
    return dict(
        result,
        request=request,
        repo=name,
        latest=tuple(newest) == (run, attempt),
        ok=result["state"] == "passed" and tuple(newest) == (run, attempt),
    )


def known(
    store: Store, request: str, repo: str, failure: str, owner: str, until: str
) -> Row:
    today = datetime.now(UTC).date()
    try:
        expiry = date.fromisoformat(until)
    except ValueError:
        raise HarnessError("candidate_invalid_expiry") from None
    if (
        not owner.strip()
        or not owner.isprintable()
        or not today < expiry <= today + timedelta(days=7)
    ):
        raise work.LocalRefusal(
            "candidate_invalid_known",
            "Name the owner and an expiry date within the next seven days (UTC).",
        )
    with work.open_db(store.config, store.workspace, write=True) as db:
        pins = _request(db, request)
        name = _member(pins, repo)
        row = db.execute(
            """SELECT scope,started,run,attempt,evidence,state FROM candidate_runs
            WHERE subject=? AND repo=? ORDER BY started DESC,run DESC,attempt DESC LIMIT 1""",
            (github.digest(pins), name),
        ).fetchone()
        if (
            not row
            or row[5] != "failed"
            or not any(f["id"] == failure for f in json.loads(row[4])["failures"])
        ):
            raise HarnessError("candidate_failure_unproven")
        if db.execute(
            """SELECT 1 FROM candidate_runs WHERE scope=? AND state='passed'
            AND (started,run,attempt)>(?,?,?) LIMIT 1""",
            tuple(row[:4]),
        ).fetchone():
            raise HarnessError("candidate_failure_resolved")
        db.execute(
            """INSERT INTO candidate_known VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(scope,failure) DO UPDATE SET owner=excluded.owner,until=excluded.until,
                started=excluded.started,run=excluded.run,attempt=excluded.attempt""",
            (row[0], failure, owner, expiry.isoformat(), row[1], row[2], row[3]),
        )
    return dict(ok=True, owner=owner, until=expiry.isoformat(), failure=failure)


def overall(checks: Row, tips: Row) -> str:
    states = {checks.get(name, {}).get("state", "incomplete") for name in tips}
    if states == {"passed"}:
        return "passed"
    for state in ("failed", "stale", "running"):
        if state in states:
            return state
    return "incomplete"


def status(store: Store, record: Row) -> Row:
    subjects = {
        label: github.digest(_pins(record, label)) for label in ("release", "testing")
    }
    with work.open_db(store.config, store.workspace) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='candidate_runs'"
            ).fetchone()
        ):
            return {}
        names = db.execute(
            """SELECT r.value FROM json_each(?) r WHERE EXISTS(
                 SELECT 1 FROM candidate_runs WHERE subject IN (SELECT value FROM json_each(?))
                 AND repo=r.value)""",
            (
                json.dumps(sorted(store.repos)),
                json.dumps(sorted(set(subjects.values()))),
            ),
        ).fetchall()
    if not names:
        return {}
    # Revalidate the live branch rules before taking the final snapshot.
    # A newer result may arrive while GitHub answers. Keep no DB transaction open.
    policies: dict[str, tuple[str, str, bool]] = {}
    for (name,) in names:
        folder = store.repos[name]
        line = record["lines"][name]
        slug = github.repository(folder, line)
        required = github.required(folder, slug, line)
        policies[name] = (slug, github.digest(required or []), required is None)
    with work.open_db(store.config, store.workspace) as db:
        if db is None:
            raise HarnessError("candidate_changed")
        db.execute("BEGIN")
        # One indexed latest-attempt lookup per requested subject in a single query.
        rows = db.execute(
            """WITH wanted AS (
          SELECT s.value AS subject,r.value AS repo FROM json_each(?) s CROSS JOIN json_each(?) r
        )
        SELECT c.subject,c.repo,c.scope,c.evidence FROM wanted w JOIN candidate_runs c
        ON c.rowid=(SELECT x.rowid FROM candidate_runs x WHERE x.subject=w.subject AND x.repo=w.repo
                    ORDER BY x.started DESC,x.run DESC,x.attempt DESC LIMIT 1)""",
            (
                json.dumps(sorted(set(subjects.values()))),
                json.dumps(sorted(policies)),
            ),
        ).fetchall()
        if not rows:
            return {}
        labels = {
            (r[0], r[1]): dict(owner=r[2], until=r[3])
            for r in db.execute(
                """
            SELECT k.scope,k.failure,k.owner,k.until FROM candidate_known k
            WHERE k.scope IN (SELECT value FROM json_each(?)) AND k.until>?
            AND NOT EXISTS(SELECT 1 FROM candidate_runs p WHERE p.scope=k.scope AND p.state='passed'
                AND (p.started,p.run,p.attempt)>(k.started,k.run,k.attempt))""",
                (
                    json.dumps([r[2] for r in rows]),
                    datetime.now(UTC).date().isoformat(),
                ),
            )
        }
    by_subject: dict[str, Row] = {}
    for subject, name, scope, raw in rows:
        result: Row = json.loads(raw)
        slug, policy, result["plan_limited"] = policies[name]
        if (slug, policy) != (result["repository"], result["policy"]):
            result["state"] = "stale"
        for failure in result["failures"]:
            failure["known"] = labels.get((scope, failure["id"]))
        by_subject.setdefault(subject, {})[name] = result
    return {label: by_subject.get(subject, {}) for label, subject in subjects.items()}
