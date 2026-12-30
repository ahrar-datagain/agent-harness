import json
import os
import runpy
import sqlite3
import subprocess
import time
from contextlib import closing, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness_core import desk, goes_on, move_t3, paths, stopped, threads

MODEL, gives = ("Recovery.tla", "Recovery.cfg"), tuple
ANEW = (
    'java -Xmx512m -XX:ActiveProcessorCount=2 -cp "${TLA_JAR:-$HOME/.local/share/tla2tools.jar}" '
    'tlc2.TLC -workers 1 -noGenerateSpecTE -metadir "$AT" -config Recovery.cfg Recovery.tla'
)
TRIALS = "limit notice cancelled starting paused stop stay person later answer race slow old full refused missing lost lag queued".split()
HISTORIES = {trial: trial for trial in TRIALS} | {"codex": "limit", "running": "later"}
PASSES = (0, 30, 240, 480)
THREAD, RUN = "mcp:worker", "run-worker"
RUNS, ITEMS, MESSAGES, THREADS = ("orchestration_v2_projection_" + name for name in ("runs", "turn_items", "messages", "threads"))
CLAUDE = {"instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": [{"id": "effort", "value": "high"}]}
CODEX = {"instanceId": "codex", "model": "gpt-6.3-astra", "options": [{"id": "reasoningEffort", "value": "high"}]}


def complete(rows):
    keys = {(trial, step) for trial in TRIALS for step in range(1, len(PASSES) + 1)}
    return (
        isinstance(rows, list)
        and len(rows) == len(keys)
        and all(isinstance(r, list) and len(r) == 7 and r[0] in TRIALS and all(type(n) is int and n >= 0 for n in r[1:]) for r in rows)
        and {(r[0], r[1]) for r in rows} == keys
    )


def read(lines):
    rows = [json.loads(json.loads(line).replace("<<", "[").replace(">>", "]")) for line in lines if line.startswith('"<<')]
    return sorted(rows) if complete(rows) else []


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds")


def provider(instance, model, option, used):
    checked = stamp(time.time() - 2)
    choices = {"id": option, "type": "select", "options": [{"id": "high"}, {"id": "xhigh"}]}
    profile = dict(
        instanceId=instance,
        driver=instance,
        enabled=True,
        installed=True,
        status="ready",
        checkedAt=checked,
        models=[dict(slug=model, capabilities={"optionDescriptors": [choices]})],
        usageLimits=dict(checkedAt=checked, windows=[dict(kind="weekly", usedPercent=used)]),
    )
    (paths.t3_home() / "caches" / f"{instance}.json").write_text(json.dumps(profile))


class Restart(Exception):
    pass


class History:
    def __init__(self, trial, db, put):
        self.trial, self.db, self.put = trial, db, put
        self.now = int(time.time())
        self.pauses = self.attempts = self.accepted = 0
        self.pending = trial in ("starting", "paused", "race", "slow", "old")
        self.key = f"harness:{'resume' if self.pending else 'limit'}:{RUN}"
        self.message = self.key + ":message"
        self.delayed = None
        self.compete = trial == "limit"
        cfg = paths.resolve()
        self.state = cfg.state
        cfg.config.mkdir(parents=True)
        (cfg.config / "starts.toml").write_text(f'provider = "codex"\nuntil = {stamp(self.now + 86400)}\nall_projects = true\n')
        (paths.t3_home() / "userdata/settings.json").write_text("{}")
        (paths.t3_home() / "caches").mkdir()
        provider("claudeAgent", CLAUDE["model"], "effort", 10 if trial == "slow" else 100)
        self.room(90 if trial == "full" else 15)
        model = CODEX if trial in ("codex", "running") else CLAUDE
        end = self.now - (1500 if model == CODEX else 550)
        stop = {"runId": RUN, "autoResume": False} if trial == "stop" else None
        db.execute(
            f"UPDATE {THREADS} SET payload_json=json_set(payload_json,'$.providerInstanceId',?,'$.modelSelection',json(?),'$.limitRecovery',json(?))",
            (model["instanceId"], json.dumps(model), json.dumps(stop)),
        )
        run = dict(userMessageId="first-worker", modelSelection=model, providerInstanceId=model["instanceId"])
        if self.pending:
            status, asked, ended = "starting", self.now - (4000 if trial == "old" else 170), None
        else:
            status, asked, ended = "failed", end - 30, stamp(end)
            run["startedAt"] = stamp(asked)
            reset = end + (600 if model == CODEX else 9000)
            self.item(RUN, 1, "error", "failed", failure={"class": "usage_limit", "resetAt": stamp(reset)})
        db.execute(f"UPDATE {RUNS} SET status=?,requested_at=?,completed_at=?,payload_json=?", (status, stamp(asked), ended, json.dumps(run)))
        if trial in ("notice", "answer", "cancelled", "later"):
            notice = trial in ("notice", "answer")
            later = run | {"userMessageId": "event"}
            if trial == "cancelled":
                del later["startedAt"]
            else:
                later["startedAt"] = stamp(end + 426)
            self.turn("event", 2, "completed" if notice else "cancelled", later, stamp(end + 426))
            if notice:
                self.item("event", 1, "notification", "completed", source={"kind": "background_command", "commandCount": 1})
                self.item("event", 2, "checkpoint", "completed")
                if trial == "answer":
                    self.item("event", 3, "assistant_message", "completed", text="Done")
        if trial == "running":
            self.at = self.now - 60
            self.project(
                dict(threadId=THREAD, messageId=self.message, commandId=self.key, manualContinuationOfRunId=RUN, modelSelection=CODEX, createdBy="agent")
            )
        db.commit()

    def room(self, used):
        provider("codex", CODEX["model"], "reasoningEffort", used)

    def item(self, run, n, kind, status, **data):
        self.put(self.db, ITEMS, thread_id=THREAD, turn_item_id=f"{run}-{n}", run_id=run, ordinal=n, type=kind, status=status, payload_json=json.dumps(data))

    def turn(self, run, n, status, data, at):
        self.put(
            self.db,
            RUNS,
            thread_id=THREAD,
            run_id=run,
            ordinal=n,
            status=status,
            requested_at=at,
            completed_at=at if status in ("completed", "cancelled") else None,
            payload_json=json.dumps(data),
        )

    def project(self, order):
        model = order["modelSelection"]
        payload = dict(userMessageId=order["messageId"], providerInstanceId=model["instanceId"], modelSelection=model)
        if "manualContinuationOfRunId" in order:
            payload["manualContinuationOfRunId"] = order["manualContinuationOfRunId"]
        queued = self.trial == "queued"
        if not queued:
            payload["startedAt"] = stamp(self.at)
        self.put(self.db, MESSAGES, message_id=order["messageId"], thread_id=order["threadId"], role="user", payload_json=json.dumps(order))
        ordinal = 3 if self.trial in ("notice", "cancelled") else 2
        self.turn("continuation", ordinal, "queued" if queued else "running", payload, stamp(self.at))
        self.db.commit()

    def ask(self, method, order, seconds):
        kind = order["type"]
        if method != "orchestration.dispatchCommand" or kind not in ("run.interrupt", "message.dispatch"):
            raise AssertionError(order)
        if order["threadId"] == "harness:no-such-thread":
            if self.compete:
                self.compete = False
                self.look()
            if self.trial == "race" and kind == "message.dispatch":
                self.db.execute(f"UPDATE {RUNS} SET status='running',payload_json=json_set(payload_json,'$.startedAt',?)", (stamp(self.at),))
                self.db.commit()
            raise move_t3.Refused(kind)
        (claim,) = goes_on._rows(self.state, RUN)
        if (claim["how"], claim["at"], claim["goes"], order["threadId"]) != ("soon", self.at, "codex", THREAD):
            raise AssertionError((self.trial, dict(claim), order))
        if kind == "run.interrupt":
            if (order["commandId"], order["runId"], order["holdQueue"]) != (self.key + ":pause", RUN, True):
                raise AssertionError(order)
            self.pauses += 1
            self.db.execute(f"UPDATE {RUNS} SET status='interrupted',completed_at=? WHERE run_id=?", (stamp(self.at), RUN))
            self.item(RUN, 1, "run_interrupt_request", "completed", message=order["reason"])
            self.db.commit()
            if self.trial == "paused":
                raise Restart
            return {}
        self.attempts += 1
        if (order["commandId"], order["messageId"], order["modelSelection"], order["dispatchMode"]["type"]) != (
            self.key,
            self.message,
            CODEX,
            "start_immediately",
        ):
            raise AssertionError(order)
        if self.trial == "notice":
            if "Claude" not in order["text"] or "Codex" not in order["text"]:
                raise AssertionError(order)
        elif order.get("manualContinuationOfRunId") != RUN:
            raise AssertionError(order)
        if self.attempts == 1 and self.trial in ("missing", "refused"):
            raise move_t3.Lost() if self.trial == "missing" else move_t3.Refused(kind)
        self.accepted += 1
        if self.trial in ("lag", "lost"):
            self.delayed = order
            if self.trial == "lost":
                raise move_t3.Lost()
        else:
            self.project(order)
        return {}

    def look(self):
        seen = threads.look(self.at - 86400)
        if not seen or seen.trouble or len(seen.threads) != 1:
            raise AssertionError(seen)
        here = seen.machine
        world = desk.World(here, at=self.at, states={(here, THREAD): seen.threads[0].state}, led={(here, THREAD): (here, "mcp:lead")})
        with patch.object(desk, "world", return_value=world):
            desk._stops(world, here, {"stops": stopped.read(seen.threads, self.state, self.at)}, 0)
            goes_on.look(self.state, world, self.at)

    def sweep(self, step, delta):
        self.at = self.now + delta
        if step == 2 and self.trial == "full":
            self.room(15)
        if self.delayed and step == (2 if self.trial == "lost" else 4):
            self.project(self.delayed)
            self.delayed = None
        with suppress(Restart):
            self.look()
        (starts,) = self.db.execute(
            f"""SELECT count(*) FROM {RUNS} WHERE thread_id=? AND status='running'
                                  AND json_extract(payload_json, '$.userMessageId')=? AND json_extract(payload_json, '$.startedAt') IS NOT NULL""",
            (THREAD, self.message),
        ).fetchone()
        receipt = sum(row["how"] == "sent" for row in goes_on._rows(self.state, RUN))
        return [self.pauses, self.attempts, self.accepted, starts - int(self.trial == "running"), receipt]


def replay(trial):
    with TemporaryDirectory() as home, patch.dict(os.environ, dict(HOME=home, OUT=home, PATH=os.environ["PATH"]), clear=True):
        ways = runpy.run_path(str(Path(__file__).resolve().parents[2] / "ways/invented.py"))
        shop = ways["SHOP"]
        shop.mkdir(parents=True)
        if trial == "stay":
            (shop / ".harness.toml").write_text(f'[moves]\nstay = ["{THREAD}"]\n')
        store = ways["t3"](("worker", "WRITER · Orders", "" if trial == "person" else "lead"))
        with closing(sqlite3.connect(store)) as db:
            history = History(trial, db, ways["put"])
            with (
                patch.object(move_t3, "_signed_in", side_effect=lambda: nullcontext(history)),
                patch.object(move_t3, "t3", side_effect=AssertionError),
                patch.object(move_t3, "read_limits", side_effect=AssertionError),
                patch.object(desk, "spread"),
                patch.object(subprocess, "Popen", side_effect=AssertionError),
            ):
                return [history.sweep(step, delta) for step, delta in enumerate(PASSES, 1)]


def ask(rows):
    if not complete(rows):
        raise ValueError("Incomplete recovery histories")
    expected = {(trial, step): values for trial, step, *values in rows}
    for trial, pattern in HISTORIES.items():
        for step, actual in zip(range(1, len(PASSES) + 1), replay(trial), strict=True):
            yield f"{trial} pass {step}, pauses, dispatches, accepted, new starts, sent receipt?", expected[pattern, step], actual
