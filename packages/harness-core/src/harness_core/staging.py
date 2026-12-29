import time
from secrets import token_hex

from harness_core import calm_git, landing, live, promotion, who_hears
from harness_core.live_release import Row, release, require
from harness_core.live_rollout import PRODUCTION, STAGE, Rollout
from harness_core.promotion import Release, Version


class Stages(Rollout):
    def correct(self) -> tuple[Version, ...]:
        return tuple(tuple(x) for x in self.data["correct"])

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
            pins = {tip for piece in joins for tip in piece.tips} | set(direct)
            bad = landing.refusals(self.config.state, root, line, facts, pins & tips, self.ids[index])
            if not bad:
                continue
            by_commit = {x.commit: x for x in joins if x.tips.intersection(bad)}
            taken = {x.back: x.commit for x in by_commit.values() if x.back}
            blocked, active = set[str](), set[str]()
            for commit in reversed(direct):
                if commit in by_commit or commit in bad:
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
        except live.Unseen as exc:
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

    def work(self, requested: str = "") -> Row:
        if self.data.get("alert"):
            self.alert(self.data["alert"])
        if not self.data:
            require(not requested, "No staging visit is ready.")
            self.baseline()
        require(self.settings == self.data["policy"], "Settings changed. The prior operation needs review.")
        if self.data.get("pending"):
            self.reconcile()
        self.monitor()
        if requested:
            require(self.data.get("visit") and self.visit().id == requested, "This staging visit is no longer current.")
        name, pins, safe = self.manifest()
        if pins == self.running().commits:
            require(not requested, "Already running.")
            self.save(visit=None, prediction="")
            return self.data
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
            if requested:
                self.promote(requested)
            elif self.data.get("prediction") != visit.id:
                self.save(prediction=visit.id if self.how.promotion != "manual" else "manual")
                who_hears.matter(
                    self.config.state,
                    self.part,
                    "LIVE",
                    f"{name} passed staging. To promote this visit run `harness live promote {visit.id}`.",
                    folder=self.go.root,
                )
        else:
            require(not requested, "Wait for this staging visit to pass all checks and 15 quiet minutes.")
        return self.data
