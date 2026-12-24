"""Keep only the latest started attempt per candidate line in the receipts store."""

import json
import shlex
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from types import FrameType
from typing import NamedTuple, cast

from harness_core import receipts, results, work
from harness_core.candidate_store import Row, Store
from harness_core.errors import HarnessError


class Request(NamedTuple):
    line: str
    machine: str
    confirm: Callable[[], None]


def latest(store: Store) -> Row:
    with receipts.open_db(store.config, store.workspace) as db:
        if (
            db is None
            or not db.execute("PRAGMA table_info(candidate_attempts)").fetchone()
        ):
            return {}
        rows = db.execute("SELECT line,body FROM candidate_attempts")
        try:
            return {key: json.loads(body) for key, body in rows}
        except ValueError, TypeError:
            raise HarnessError("candidate_corrupt") from None


class _Runs:
    """The runs of one attempt, all at the same time. A signal to this process ends each of them, and none starts later."""

    def __init__(self) -> None:
        # A signal handler runs in the main thread, which may hold it just then.
        self.lock = threading.RLock()
        self.open: set[subprocess.Popen[bytes]] = set()
        self.cancelled = False

    def cancel(self, _signum: int = 0, _frame: FrameType | None = None) -> None:
        with self.lock:
            self.cancelled = True
            for child in self.open:
                child.terminate()

    @contextmanager
    def by_signal(self) -> Generator[None]:
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        old = {s: signal.signal(s, self.cancel) for s in signals}
        try:
            yield
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)


def _invoke(repo: Path, args: list[str], runs: _Runs) -> int:
    # harness run owns the deadline, process tree and cancellation acknowledgement.
    with runs.lock:
        if runs.cancelled:
            return 130
        child = subprocess.Popen(
            args,
            cwd=repo,
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
            start_new_session=True,
        )
        runs.open.add(child)
    with child:
        try:
            code = child.wait()
        finally:
            with runs.lock:
                runs.open.remove(child)
    return 130 if runs.cancelled else code


def _step(repo: Path, step: Row, target: Row, machine: str, runs: _Runs) -> Row:
    from harness_core import candidate_results as policy

    reader = getattr(results, "read_report", None)
    if not callable(reader):
        raise work.LocalRefusal(
            "candidate_reader_missing",
            "Install a harness with the machine report reader.",
        )
    with TemporaryDirectory() as folder:
        path = Path(folder) / "report"
        args = [sys.executable, "-I", "-m", "harness_cli", "run", "--on", machine]
        args.extend(["--commit", target["commit"], "--for", "release"])
        args.extend(["--limit", f"{step.get('limit_s', 2700)}s", "--report", str(path)])
        if step.get("scope", "command") != "command":
            args.append("--tests")
        if "parts" in step:
            args.extend(["--parts", str(step["parts"])])
        if "tool" in step:
            args.extend(["--tool", step["tool"]])
        if "prepare" in step:
            args.extend(["--prepare", shlex.join(step["prepare"])])
        code = _invoke(repo, [*args, "--", *policy.command(step)], runs)
        try:
            report = cast(Row, reader(path))
        except HarnessError as exc:
            report = {"outcome": exc.code, "reason": exc.detail.get("reason")}
        job = policy.judge(step, target, machine, code, report)
        if report.get("reason") in ("prepare_failed", "prepare_timed_out"):
            job["advice"] = step.get("prepare_hint", "Preparation failed.")
        return job


def _all(store: Store, identity: Row, plans: Row, machine: str) -> Row:
    """Every step at once, in the order of the plan. Each one waits for room by itself, and says how it ended.

    None waits for another. So a check of a few seconds is not in front of the tests, and whoever has to mend something
    sees all of it after one attempt.
    """
    # A lock of its own for what is said. Whoever cancels must never wait for a terminal that has stalled.
    runs, turn = _Runs(), threading.Lock()

    def one(key: str, step: Row) -> Row:
        on, target = step.get("on", machine), identity["targets"][key]
        try:
            job = _step(store.repos[key], step, target, on, runs)
        except BaseException:
            # Here and at once. Below, somebody may still wait for a step that comes before this one in the plan.
            runs.cancel()
            raise
        why = f": {job['message']}" if job["message"] else ""
        with turn:
            print(f"{key} · {step['name']} · {job['state']}{why}", file=sys.stderr)
        return job

    # An empty plan never gets here (`candidate_results.status`).
    with runs.by_signal(), ThreadPoolExecutor(sum(map(len, plans.values()))) as pool:
        begun = {key: [pool.submit(one, key, step) for step in plan] for key, plan in plans.items()}  # fmt: skip
        try:
            return {key: [job.result() for job in jobs] for key, jobs in begun.items()}
        except BaseException:
            runs.cancel()
            raise


def execute(store: Store, identity: Row, plans: Row, request: Request) -> str:
    machine = request.machine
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
    for key, ended in _all(store, identity, plans, machine).items():
        jobs[key] = ended
    request.confirm()
    row["finished_at"] = datetime.now(UTC).isoformat()
    with receipts.open_db(store.config, store.workspace, write=True) as db:
        if not db.execute(
            "UPDATE candidate_attempts SET body=? WHERE line=? AND attempt=?",
            (json.dumps(row), line, token),
        ).rowcount:
            raise HarnessError("candidate_changed")
    return token
