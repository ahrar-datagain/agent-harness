import json
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import asdict
from secrets import token_hex
from typing import Final

from harness_core import desk, files, landing, live, live_setup, migration_view, neighbours, promotion, readings, who_hears, who_read, workspace_policy
from harness_core.live_release import Project, Row, document, release, require
from harness_core.promotion import Release, Visit

STAGE, PRODUCTION = "staging", "production"
type Check = Callable[[landing.Said], None]
_STATE: Final = "stages.json"


class Regression(live.Unseen):
    pass


class Rollout(Project):
    def __init__(self, go: live.Go) -> None:
        super().__init__(go)
        self.path = go.folder / _STATE
        self.data: Row = document(self.path.read_text()) if self.path.exists() else {}
        self.part = f"live.staging.{go.folder.name}"

    def save(self, **values: object) -> None:
        self.data.update(values)
        files.atomic_write(self.path, json.dumps(self.data, allow_nan=False).encode())

    def alert(self, reason: str) -> None:
        self.save(alert=reason)
        who_hears.matter(self.config.state, self.part, "LIVE", reason, folder=self.go.root)
        raise live.Unseen("live_stopped", reason)

    def visit(self) -> Visit:
        row = self.data["visit"]
        require(type(row.get("id")) is str and row["id"], "Missing visit identity.")
        return Visit(row["id"], release(row["release"], self.count), row["checked"], row["put"], row["seen"], row["ways_at"], row["healthy"])

    def running(self) -> Release:
        return release(self.data["history"][0]["release"], self.count)

    def observe(self, target: str, wanted: Release, operation: str) -> str:
        observed, actual, status, epoch = self.seen(target)
        require((observed, actual, status) == (wanted, operation, "ok"), f"{target} does not report this exact operation and release.")
        return epoch

    def healthy(self, target: str, wanted: Release, operation: str, *, tasks: bool = False) -> str:
        epoch = self.observe(target, wanted, operation)
        env = {"RELEASE": json.dumps(asdict(wanted)), "TARGET": target, "OPERATION": operation}
        if tasks:
            for name, cmd in self.tasks.ways.items():
                done = self.command(cmd, env | {"WAY": name})
                if done.code == 1:
                    raise Regression("live_way", f"{target} failed {name}.")
                require(done.code == 0 and document(done.text) == {"operation": operation, "passed": name}, f"{target} did not pass {name}.")
        looked = live.call(self.how.look, self.go.root, env, live.LOOK_S, self.log)
        if looked.code == 1:
            raise Regression("live_health", f"{target} health check failed.")
        require(looked.code == 0 and not looked.text.strip(), f"Cannot confirm {target} health.")
        require(self.observe(target, wanted, operation) == epoch, f"{target} changed during the checks.")
        return epoch

    @contextmanager
    def start(self, check: Check, intent: Row) -> Generator[None]:
        state, facts = self.config.state, self.current()
        check(facts)
        with readings.writing(state), migration_view.writing(state, who_read.store(state)), desk.writing(state), neighbours.writing(state):
            require(landing.said(state, time.time()).facts() == facts.facts(), "The reviews or holds changed. Check again.")
            with workspace_policy.command_scope():
                root = self.go.root
                require(live.plan(root) == self.how and live_setup.permitted(self.config, root, self.how, facts.world), live_setup.WAIT)
                require(self.settings == self.policy() and live.mine(self.config, self.how), "Deployment settings changed.")
            if self.data.get("visit") and not intent["back"]:
                visit = self.visit()
                require(self.manifest() == (visit.release.name, visit.release.commits, self.data["safe"]), "Release changed at start.")
            self.save(pending=intent)
            yield

    def send(self, target: str, wanted: Release, operation: str, expect: str, check: Check, *, back: bool = False) -> None:
        intent = dict(target=target, wanted=asdict(wanted), operation=operation, back=back, expect=expect, result="unknown")
        env = {
            "RELEASE": json.dumps(asdict(wanted)),
            "OPERATION": operation,
            "EXPECT": expect,
            "TARGET": target,
            "VISIT": "" if back else self.visit().id,
            "EPOCH": self.data.get("epoch", ""),
        }
        command = self.how.back if back else self.how.put
        said = live.call(command, self.go.root, env, self.how.limit_s, self.log, starting=self.start(check, intent))
        intent["result"] = "ok" if said.code == 0 else "failed" if said.code is not None else "unknown"
        self.save(pending=intent)
        self.reconcile()

    def reconcile(self) -> None:
        intent = self.data["pending"]
        target, operation = intent["target"], intent["operation"]
        wanted = release(intent["wanted"], self.count)
        observed, actual, status, epoch = self.seen(target, operation)
        if status == "absent" and actual == intent["expect"]:
            if intent["back"]:
                self.save(pending=None)
            else:
                self.save(pending=None, visit=None, prediction="")
            raise live.Unseen("live_cancelled", "The unused operation was cancelled. A new start requires fresh checks.")
        result = promotion.recover(
            wanted,
            observed,
            operation=operation,
            observed_operation=actual,
            complete=status == "ok" and actual == operation,
            failed=intent["result"] == "failed" or status == "failed" and actual == operation,
        )
        if result == "stop":
            if target == PRODUCTION and not intent["back"] and actual == operation and wanted == observed and status == "ok":
                self.arrived(intent, failed=True)
                return
            self.alert(f"{target} command {operation} failed. Check the running release before continuing.")
        require(result == "watch", f"Awaiting a definitive observation of {target} operation {operation}.")
        if target == STAGE and intent["back"]:
            self.save(pending=None, visit=None, prediction="", withdraw=None, remove_stage=None, verify_stage=intent)
            self.verify_stage()
        elif target == STAGE:
            visit = self.visit()
            require((visit.release, visit.id) == (wanted, operation), "Stale staging operation.")
            self.save(pending=None, epoch=epoch, visit=asdict(Visit(operation, wanted, True, True, True)))
        else:
            self.arrived(intent)

    def arrived(self, intent: Row, *, failed: bool = False) -> None:
        history: list[Row] = self.data["history"]
        wanted = release(intent["wanted"], self.count)
        if intent["back"]:
            if not self.data.get("remove_stage"):
                self.data["remove_stage"] = history[0]
            at = next(n for n, item in enumerate(history) if release(item["release"], self.count) == wanted)
            history = history[at:]
            history[0] = {**history[0], "proven": False, "operation": intent["operation"], "at": time.time(), "prediction": False}
        else:
            visit = self.visit()
            require(visit.release == wanted, "The sent release is missing.")
            item = dict(
                release=asdict(wanted),
                operation=intent["operation"],
                at=time.time(),
                safe=self.data["safe"],
                proven=False,
                prediction=self.data.get("prediction") == visit.id,
            )
            history = [item, *history]
        self.save(history=history, visit=None, pending=None, prediction="", returning="Production put failed." if failed else "")

    def baseline(self) -> None:
        current, operation, status, _ = self.seen(PRODUCTION)
        require(status == "ok", "Production is not confirmed.")
        self.healthy(PRODUCTION, current, operation, tasks=True)
        item = dict(release=asdict(current), operation=operation, at=time.time(), safe=False, proven=True, prediction=False)
        self.save(history=[item], policy=self.settings, correct=[], rejected=[], repositories=self.ids, mode=self.how.promotion)

    def stage(self) -> None:
        old = self.running()
        full, safe = self.prepare(old.commits)
        require(full.commits != old.commits, "That version already runs in production.")
        _, previous, status, _ = self.seen(STAGE)
        require(status == "ok", "Another staging operation has not finished.")
        visit = Visit(token_hex(16), full, True)
        self.save(visit=asdict(visit), safe=safe, epoch="", prediction="")

        def check(facts: landing.Said) -> None:
            require(self.manifest() == (full.name, full.commits, safe), "The proposed release changed.")
            decision = self.votes(facts, old.commits, full.commits)
            require(decision.approved and not decision.held, "Approval is missing, refused or on hold.")

        self.send(STAGE, full, visit.id, previous, check)

    def verify_stage(self) -> None:
        intent = self.data["verify_stage"]
        wanted = release(intent["wanted"], self.count)
        try:
            self.healthy(STAGE, wanted, intent["operation"], tasks=True)
        except Regression as exc:
            self.alert(f"Staging failed after the return to {wanted.name}. Decide now. {exc.said}")
        self.save(verify_stage=None)

    def restore_stage(self) -> None:
        removed = self.data["remove_stage"]
        rejected = release(removed["release"], self.count)
        observed, actual, status, _ = self.seen(STAGE)
        require(status == "ok", "Staging has not confirmed the running release.")
        if rejected != observed:
            self.save(remove_stage=None)
            return
        self.back_on_stage(rejected, actual)

    def back_on_stage(self, rejected: Release, operation: str) -> None:
        wanted = self.running()

        def check(facts: landing.Said) -> None:
            decision = self.votes(facts, wanted.commits, wanted.commits)
            require(decision.approved and not decision.held, "The production release cannot be restored to staging.")
            self.observe(STAGE, rejected, operation)
            self.observe(PRODUCTION, wanted, self.data["history"][0]["operation"])

        self.send(STAGE, wanted, token_hex(16), operation, check, back=True)

    def withdraw(self, why: str) -> None:
        visit, wanted = self.visit(), self.running()
        self.save(withdraw=why, prediction="", rejected=list(dict.fromkeys([*self.data["rejected"], visit.release.name])))
        if self.data["safe"] is not True:
            self.alert(f"Cannot reverse the data changes on staging. Decide now. {why}")
        self.back_on_stage(visit.release, visit.id)
        raise live.Unseen("live_withdrawn", f"Staging returned to {wanted.name}. {why}")

    def watch(self) -> None:
        visit = self.visit()
        require(visit.checked and visit.put and visit.seen, "Staging is incomplete.")
        try:
            epoch = self.healthy(STAGE, visit.release, visit.id, tasks=not visit.ways_at)
            require(epoch == self.data["epoch"], "This staging visit was interrupted.")
            decision = self.votes(self.current(), self.running().commits, visit.release.commits)
            if decision.refused:
                raise Regression("live_refused", "A reader refused the staged release.")
            require(decision.approved and not decision.held, "A hold or missing verdict invalidated the visit.")
        except Regression as exc:
            self.withdraw(exc.said)
            return
        observed = Visit(visit.id, visit.release, True, True, True, visit.ways_at or time.time(), True)
        if not visit.ways_at:
            neighbours.wakes_at(self.config.state, observed.ways_at + promotion.QUIET)
        self.save(visit=asdict(observed), started=self.data["started"] if visit.ways_at else self.go.clock())
