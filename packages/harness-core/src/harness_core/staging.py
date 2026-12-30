import json
import time
from pathlib import Path
from secrets import token_hex
from typing import cast

from harness_core import calm_git, files, landing, live, live_pair, neighbours, paths, promotion, who_hears, who_read
from harness_core.live_release import Row, release, require, strings
from harness_core.live_rollout import PRODUCTION, STAGE, Regression, Rollout
from harness_core.promotion import Release, Version


class Waiting(live.Unseen):
    pass


class Stages(Rollout):
    def shown(self, view: Row) -> str:
        lines = list[str]()
        if full := view.get("production"):
            lines.append(f"Production reports {full['name']} at {', '.join(full['commits'])}.")
        elif self.data.get("history"):
            one = self.running()
            lines.append(f"Production reported {one.name} at {', '.join(one.commits)}.")
        if full := view.get("prepared"):
            lines.append(f"Built {full['name']} at {', '.join(full['commits'])}. Nothing sent.")
        if why := self.data.get("alert") or self.data.get("returning"):
            lines.append(f"Stopped. {why}")
        if pending := self.data.get("pending"):
            lines.append(f"Waiting to see operation {pending['operation']} on {pending['target']}.")
        elif self.data.get("visit"):
            visit = self.visit()
            lines.append(f"Staging visit {visit.id} for {visit.release.name}.")
            if visit.healthy:
                left = max(0, int(visit.ways_at + promotion.QUIET - time.time() + 0.99))
                if left:
                    lines.append(f"At least {left} more seconds of healthy staging required.")
                else:
                    lines.append(f"To recheck and send, run `harness live promote {visit.id}`.")
        lines.append(f"Promotion mode {self.how.promotion}. Confirmed predictions for {len(self.correct()) if self.data else 0} distinct versions.")
        return "\n".join(lines)

    def correct(self) -> tuple[Version, ...]:
        return tuple(strings({"version": item}, "version", self.count) for item in self.data["correct"])

    def previous(self, facts: landing.Said) -> Release | None:
        history: list[Row] = self.data["history"]
        candidates: list[tuple[Release, bool, bool]] = []
        for newer, item in zip(history, history[1:]):
            older = release(item["release"], self.count)
            candidates.append((older, item["proven"], newer["safe"]))
            if not newer["safe"]:
                break
        refused = set[str]()
        tips = {x.ids[0] for x in facts.verdicts() if not x.yes}
        for index, root in enumerate(self.roots):
            line = self.running().commits[index]
            direct = calm_git.look(root, "rev-list", "--first-parent", line, "--").decode().split()
            lands = landing.Lands(self.config, root)
            lands.kept["watch"] = self.ids[index]
            joins = lands.joins(line)
            squashes = live_pair.squashes(root, lands.kept.get("came_as", {}), set(direct))
            pins = {tip for piece in joins for tip in piece.tips} | set(direct) | squashes.keys()
            bad = landing.refusals(self.config.state, root, line, facts, pins & tips, self.ids[index])
            if not bad:
                continue
            denied = {squashes[x] for x in bad if x in squashes}
            by_commit = {x.commit: x for x in joins if x.tips.intersection(bad)}
            taken = {x.back: x.commit for x in by_commit.values() if x.back}
            blocked, active = set[str](), set[str]()
            for commit in reversed(direct):
                if commit in by_commit or commit in bad or commit in denied:
                    active.add(commit)
                active.discard(taken.get(commit, ""))
                if active:
                    blocked.add(commit)
            refused.update(item.name for item, _, _ in candidates if item.commits[index] in blocked)
        return promotion.rollback(candidates, refused)

    def restore(self, why: str) -> None:
        running = self.running()
        self.save(
            returning=why,
            correct=promotion.predictions(self.correct(), running, matched=False),
            rejected=list(dict.fromkeys([*self.data["rejected"], running.name])),
        )
        if not (wanted := self.previous(self.current())):
            self.alert(f"{running.name} must come off. A migration or missing approval prevents a safe return. Decide now. {why}")
            return
        expect = self.data["history"][0]["operation"]

        def check(facts: landing.Said) -> None:
            decision = self.votes(facts, wanted.commits, wanted.commits)
            require(decision.approved and not decision.held and self.previous(facts) == wanted, "The approved return changed. Recheck before going back.")
            self.observe(PRODUCTION, running, expect)

        self.send(PRODUCTION, wanted, token_hex(16), expect, check, back=True)
        self.monitor()

    def monitor(self) -> None:
        if why := self.data.get("returning"):
            self.restore(why)
            return
        history: list[Row] = self.data["history"]
        latest = history[0]
        one, operation = self.running(), latest["operation"]
        self.observe(PRODUCTION, one, operation)
        facts = self.current()
        decision = self.votes(facts, one.commits, one.commits)
        if decision.refused:
            self.restore("The reader has refused work already running.")
            return
        try:
            self.healthy(PRODUCTION, one, operation, tasks=not latest["proven"])
        except Regression as exc:
            self.observe(PRODUCTION, one, operation)
            self.restore(exc.said)
            return
        if not latest["proven"]:
            decision = self.votes(self.current(), one.commits, one.commits)
            if decision.refused:
                self.restore("The reader refused this version during its checks.")
                return
        require(not decision.held, "Production checks are on hold.")
        if not latest["proven"]:
            latest["proven"] = True
            counted = promotion.predictions(self.correct(), one, matched=True) if latest["prediction"] else self.correct()
            self.save(history=history, correct=counted)
        if self.data.get("remove_stage"):
            self.restore_stage()

    def decision(self, facts: landing.Said, requested: str) -> bool:
        visit = self.visit()
        full = visit.release
        require(self.manifest() == (full.name, full.commits, self.data["safe"]), "The proposed release changed.")
        ruling = self.votes(facts, self.running().commits, full.commits)
        observed, actual, status, epoch = self.seen(STAGE)
        valid = ruling.approved and not ruling.held and status == "ok" and epoch == self.data["epoch"] and (observed, actual) == (full, visit.id)
        if not valid:
            self.save(visit=None, prediction="")
        return promotion.may_send(
            visit,
            requested,
            observed,
            time.time(),
            observed_visit=actual,
            approved=ruling.approved,
            held=not valid or self.go.clock() - self.data["started"] < promotion.QUIET,
        )

    def promote(self, requested: str) -> None:
        visit = self.visit()
        expected = self.data["history"][0]["operation"]

        def check(facts: landing.Said) -> None:
            self.observe(PRODUCTION, self.running(), expected)
            require(self.decision(facts, requested), "This visit is no longer ready.")

        self.send(PRODUCTION, visit.release, token_hex(16), expected, check)
        self.monitor()
        require(self.running() == visit.release, "Production went back after verification.")
        who_hears.matter(self.config.state, self.part, "", "")

    def work(self, requested: str = "", *, scheduled: str = "") -> Row:
        try:
            return self.advance(requested, scheduled)
        except Waiting:
            raise
        except live.Unseen, OSError:
            if not self.data.get("pending") and not self.data.get("withdraw") and self.data.get("visit") and not (requested and self.visit().id != requested):
                self.save(visit=None, prediction="")
            raise

    def advance(self, requested: str, scheduled: str) -> Row:
        if self.data.get("alert"):
            self.alert(self.data["alert"])
        if not self.data:
            require(not requested, "No staging visit is ready.")
            self.baseline()
        if self.settings != self.data["policy"]:
            require(not self.data.get("pending") and not self.data.get("returning"), "Finish the pending operation under the approved settings.")
            require(tuple(self.data["repositories"]) == self.ids, "The release belongs to different repositories.")
            self.save(policy=self.settings, visit=None, prediction="", mode=self.how.promotion)
        previous = self.running()
        if self.data.get("pending"):
            self.reconcile()
        if self.data.get("verify_stage"):
            self.verify_stage()
        if why := self.data.get("withdraw"):
            self.withdraw(why)
        self.monitor()
        if previous != self.running():
            require(not requested, "The running release changed.")
            return self.data
        if requested:
            require(self.data.get("visit") and self.visit().id == requested, "This staging visit is no longer current.")
        used = {*self.data["rejected"], *(item["release"]["name"] for item in self.data["history"])}
        if not self.bind(self.running().commits, used):
            require(not requested and not self.data.get("visit"), "The pair for this visit is unavailable.")
            return self.data
        name, pins, safe = self.manifest()
        if pins == self.running().commits:
            require(not requested, "Already running.")
            self.save(visit=None, prediction="")
            return self.data
        require(all(one["release"]["name"] != name for one in self.data["history"]), "Use a unique release name.")
        require(name not in self.data["rejected"], "This release went back. Supply a corrected release.")
        if (
            not self.data.get("visit")
            or not self.visit().put
            or (name, pins, safe) != (self.visit().release.name, self.visit().release.commits, self.data["safe"])
        ):
            require(not requested, "This staging visit was replaced.")
            self.stage()
        self.watch()
        visit = self.visit()
        if self.decision(self.current(), visit.id):
            auto = promotion.automatic(self.correct(), authorized=self.how.promotion == "automatic" and scheduled == visit.id)
            if requested or auto:
                if auto:
                    self.save(prediction="")
                self.promote(requested or scheduled)
            elif self.data.get("prediction") != visit.id:
                self.save(prediction=visit.id if self.how.promotion != "manual" else "manual")
                who_hears.matter(
                    self.config.state,
                    self.part,
                    "LIVE",
                    f"{name} passed staging. To promote this visit run `harness live promote {visit.id}`.",
                    folder=self.go.root,
                )
        elif requested:
            raise Waiting("live_wait", "Wait for this staging visit to pass all checks and 15 quiet minutes.")
        return self.data


def due(config: paths.HarnessPaths, root: Path, how: live.Plan, now: float) -> None:
    folder = live.store(config, root).parent
    last = folder / "stage-looked.json"
    before = cast(Row, files.read_state(last))
    data = cast(Row, files.read_state(folder / "stages.json"))
    visit: Row = data.get("visit") or {}
    until = visit.get("ways_at", 0) + promotion.QUIET
    delay = 30 if data.get("pending") or visit else 120
    manifest = folder / "pair.json" if how.staging is True else root / how.staging
    signs = [manifest.stat().st_mtime_ns if manifest.is_file() else 0, max((w.at for w in who_read.known(config.state, now)[0]), default=0)]
    at = before.get("at", 0)
    if before.get("signs") == signs and at <= now < at + delay and not at < until <= now:
        neighbours.wakes_at(config.state, min(at + delay, until) if until > now else at + delay)
        return
    if not live.busy(folder / "one.lock"):
        files.atomic_write(last, json.dumps({"signs": signs, "at": now}).encode())
        live.begin(root, visit=visit.get("id", ""))
    neighbours.wakes_at(config.state, now + delay)
