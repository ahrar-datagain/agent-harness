"""Keep only the latest started attempt per candidate line in the receipts store."""

import json
import shlex
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from types import FrameType
from typing import cast

from harness_core import receipts, results, work
from harness_core.candidate_store import Row, Store
from harness_core.errors import HarnessError


def latest(store: Store) -> Row:
    with receipts.open_db(store.config, store.workspace) as db:
        if (
            db is None
            or not db.execute("PRAGMA table_info(candidate_attempts)").fetchone()
        ):
            return {}
        return {
            key: json.loads(body)
            for key, body in db.execute("SELECT line,body FROM candidate_attempts")
        }


def _invoke(repo: Path, args: list[str]) -> int:
    # harness run owns the deadline, process tree and cancellation acknowledgement.
    with subprocess.Popen(
        args,
        cwd=repo,
        stdin=subprocess.DEVNULL,
        stdout=sys.stderr,
        start_new_session=True,
    ) as child:

        def cancel(_signum: int, _frame: FrameType | None) -> None:
            child.terminate()

        old = {
            s: signal.signal(s, cancel)
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }
        try:
            return child.wait()
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)


def _step(repo: Path, step: Row, target: Row, machine: str) -> Row:
    from harness_core import candidate_results as policy

    reader = getattr(results, "read_report", None)
    if not callable(reader):
        raise work.LocalRefusal(
            "candidate_reader_missing",
            "Install a harness with the machine report reader.",
        )
    with TemporaryDirectory() as folder:
        path = Path(folder) / "report"
        args = [
            sys.executable,
            "-I",
            "-m",
            "harness_cli",
            "run",
            "--on",
            machine,
            "--commit",
            target["commit"],
            "--for",
            "release",
            "--limit",
            f"{step.get('limit_s', 2700)}s",
            "--report",
            str(path),
        ]
        if step.get("scope", "command") != "command":
            args.append("--tests")
        if "parts" in step:
            args.extend(["--parts", str(step["parts"])])
        if "tool" in step:
            args.extend(["--tool", step["tool"]])
        if "prepare" in step:
            args.extend(["--prepare", shlex.join(step["prepare"])])
        code = _invoke(repo, [*args, "--", *policy.command(step)])
        try:
            report = cast(Row, reader(path))
        except HarnessError as exc:
            report = {"outcome": exc.code}
        return policy.judge(step, target, machine, code, report)


def execute(store: Store, identity: Row, plans: Row, machine: str) -> str:
    line, token = identity["line"], token_hex(16)
    jobs: Row = {}
    row = dict(
        identity=identity,
        attempt=token,
        machine=machine,
        started_at=datetime.now(UTC).isoformat(),
        jobs=jobs,
    )
    with receipts.open_db(store.config, store.workspace, write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS candidate_attempts(
            line TEXT PRIMARY KEY, attempt TEXT NOT NULL, body TEXT NOT NULL)""")
        db.execute(
            "INSERT OR REPLACE INTO candidate_attempts VALUES(?,?,?)",
            (line, token, json.dumps(row)),
        )
    for key, plan in plans.items():
        jobs[key] = []
        for step in plan:
            job = _step(
                store.repos[key],
                step,
                identity["targets"][key],
                step.get("on", machine),
            )
            jobs[key].append(job)
            if job["state"] != "passed":
                break
        if jobs[key][-1]["state"] != "passed":
            break
    row["finished_at"] = datetime.now(UTC).isoformat()
    with receipts.open_db(store.config, store.workspace, write=True) as db:
        if not db.execute(
            "UPDATE candidate_attempts SET body=? WHERE line=? AND attempt=?",
            (json.dumps(row), line, token),
        ).rowcount:
            raise HarnessError("candidate_changed")
    return token
