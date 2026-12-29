import json
import re
import time
from collections.abc import Collection, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, NamedTuple, cast

from harness_core import calm_git, desk, files, landing, live, live_pair, live_setup, own_changes, ways, who_read, workspace_policy
from harness_core.promotion import Release, Version

type Row = dict[str, Any]


def require(ok: object, reason: str) -> None:
    if not ok:
        raise live.Unseen("live_release", reason)


def strings(row: Row, key: str, count: int) -> Version:
    values: list[str] = row.get(key, [])
    require(
        isinstance(row.get(key), (list, tuple)) and len(values) == count and all(type(x) is str and x for x in values), f"Expected {count} entries in {key}."
    )
    return tuple(values)


def document(text: str) -> Row:
    try:
        result = json.loads(text)
    except ValueError:
        result = None
    require(isinstance(result, dict), "Expected one JSON object.")
    return cast(Row, result)


def release(row: Row, count: int) -> Release:
    require(type(row.get("name")) is str, "The release has no name.")
    one = Release(row["name"], strings(row, "commits", count), strings(row, "artifacts", count))
    require(one.whole(), "Every part needs its full commit and artifact digest.")
    return one


def member(root: Path, how: live.Plan) -> tuple[Path, int]:
    primary = (root / how.via).resolve()
    project = live.plan(primary)
    roots = tuple((primary / x).resolve() for x in project.repositories)
    require(project.staging and root.resolve() in roots, "This repository does not belong to the staged release.")
    return primary, roots.index(root.resolve())


class Decision(NamedTuple):
    approved: bool
    held: bool
    refused: bool


class Project:
    def __init__(self, go: live.Go) -> None:
        self.go, self.how, self.config = go, go.how, go.config
        self.roots = tuple((go.root / x).resolve() for x in go.how.repositories)
        self.count = len(self.roots)
        self.tasks = ways.plan(workspace_policy.load_section(go.root, "ways"))
        self.log = go.folder / "staging.log"
        self.file = go.folder / "prepared.json"
        require(self.roots and self.roots[0] == go.root and len(set(self.roots)) == self.count, "List each repository once, starting with this one.")
        self.ids = tuple(map(own_changes.identity, self.roots))
        require(all(self.ids) and len(set(self.ids)) == self.count, "Every repository must have its own history.")
        require(self.tasks.build and self.tasks.ways and self.how.check, "Set check, build and the everyday ways.")
        require(live_setup.permitted(go.config, go.root, go.how), live_setup.WAIT)
        self.settings = self.policy()
        self.proposal = go.folder / "pair.json"

    def bind(self, bases: Version, used: Collection[str]) -> bool:
        if self.how.staging is not True:
            return True
        if self.proposal.exists():
            saved = document(self.proposal.read_text())
            if saved["name"] not in used and saved["policy"] == self.settings:
                require(strings(saved, "bases", self.count) == bases, "The approved release has a different production base.")
                return True
        match = live_pair.choose(self.config, self.roots, self.ids, bases, self.current(), used)
        if not match:
            return False
        name, commits, tips = match
        proposal = dict(name=name, commits=commits, tips=tips, policy=self.settings, bases=bases)
        files.atomic_write(self.proposal, json.dumps(proposal).encode())
        return True

    def manifest(self) -> tuple[str, Version, bool]:
        try:
            if self.how.staging is True:
                row = document(self.proposal.read_text())
                tips = strings(row, "tips", self.count)
                require(row.get("policy") == self.settings and row.get("name") == live_pair.key(dict(zip(self.ids, tips, strict=True))), "Invalid hand-in.")
            else:
                row = document((self.go.root / self.how.staging).read_text())
        except OSError as exc:
            raise live.Unseen("live_manifest", "Cannot read the staging release.") from exc
        name = row.get("name")
        pins = strings(row, "commits", self.count)
        require(type(name) is str and name.strip() and all(re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", x) for x in pins), "Name a release and its full commits.")
        return str(name), pins, row.get("reversible") is True

    def votes(self, its: landing.Said, bases: Version, pins: Version) -> Decision:
        state, now = self.config.state, time.time()
        approved, refused, held = True, False, bool(its.world.trouble or its.silent)
        for root, base, pin in zip(self.roots, bases, pins, strict=True):
            since = live.between(root, base, pin)
            lands = landing.Lands(self.config, root)
            lands.kept["watch"] = own_changes.identity(root)
            direct = set(calm_git.look(root, "rev-list", "--first-parent", pin, "--").decode().split())
            squashes = live_pair.squashes(root, lands.kept.get("came_as", {}), direct)
            words = its.verdicts(direct)
            prior = {x.ids[0] for x in words if not x.yes and x.ids[0] in direct} - since.keys() - {base}
            targets = [*dict.fromkeys([*since, base, *prior, *squashes])]
            answers = who_read.answers(state, root, targets, [], words, now, lets_in=True, answered=its.reads.answered())
            for source, commit in squashes.items():
                if commit in since and answers[commit].state == who_read.NOBODY and answers[source].state == who_read.YES:
                    answers[commit] = answers[source]
            live.joined(lands, its, pin, since, answers)
            refused |= any(x.state in (who_read.NO, who_read.LOOK) for x in answers.values())
            approved &= all(answers[x].state == who_read.YES or len(one.parents) == 2 and not one.files for x, one in since.items())
            lines = [x for x in its.world.lines if x.tip in answers and x.ready]
            held |= bool(lands.held(its, landing.Piece(pin, lines)))
            units = {word.unit for answer in answers.values() for word in answer.words}
            lead = its.world.now((desk.PART, lands.kept["watch"]))
            held |= any(
                ask.kind == desk.DONT
                and its.world.open(ask)
                and (ask.unit in units or ask.unit == "LIVE" and lead in (its.world.now(ask.sender), its.world.now(ask.lead)))
                for ask in its.world.asks
            )
        return Decision(approved and not refused, held, refused)

    def current(self) -> landing.Said:
        who_read.hears(self.config.state, time.time())
        return landing.said(self.config.state, time.time())

    def command(self, cmd: str, env: Mapping[str, str]) -> live.Said:
        return live.call(cmd, self.go.root, env, self.how.limit_s, self.log)

    def policy(self) -> str:
        return (self.go.folder / "allowed").read_text()

    def prepare(self, bases: Version) -> tuple[Release, bool]:
        name, pins, safe = self.manifest()
        decision = self.votes(self.current(), bases, pins)
        require(decision.approved and not decision.held, "Approval is missing, refused or on hold.")
        for root, base, pin in zip(self.roots, bases, pins, strict=True):
            how = live.plan(root)
            if root != self.go.root:
                require(how.via and (root / how.via).resolve() == self.go.root, "Each member must name this release repository in [live].via.")
            line = how.line
            require(calm_git.look(root, "merge-base", base, pin, missing=True).decode().strip() == base, "The release would remove a commit.")
            require(calm_git.look(root, "merge-base", pin, line, missing=True).decode().strip() == pin, "The commit has not landed.")
            wrong = live.first(root, how, base, pin, self.log, source_only=root != self.go.root)
            require(not wrong, " ".join(wrong))
            if root != self.go.root and how.check:
                require(live.names_commit(how.check), "The member check must use $COMMIT.")
                checked = live.call(how.check, root, {"COMMIT": pin, "LIVE": base}, how.limit_s, self.log)
                require(checked.code == 0, "A member check did not pass.")
        env = {"COMMITS": json.dumps(pins), "RELEASE": name}
        checked = self.command(self.how.check, env)
        require(checked.code == 0, "Required checks did not pass.")
        if self.how.staging is True:
            record = document(self.proposal.read_text())
            try:
                evidence = document(checked.text)
                safe = evidence.get("reversible") is True and evidence.get("name") == name and evidence.get("commits") == list(pins)
            except live.Unseen:
                safe = False
            files.atomic_write(self.proposal, json.dumps(record | {"reversible": safe}).encode())
        if self.file.exists():
            stored = document(self.file.read_text())
            old = release(stored, self.count)
            if old.name == name and stored.get("policy") == self.settings:
                require(old.commits == pins, "The same release name was used for different commits.")
                return old, safe
        built = self.command(self.tasks.build, env)
        require(built.code == 0, "The build failed.")
        full = release(document(built.text), self.count)
        require((full.name, full.commits) == (name, pins), "Build output belongs to another release.")
        files.atomic_write(self.file, json.dumps(asdict(full) | {"policy": self.settings}).encode())
        return full, safe

    def seen(self, target: str, operation: str = "") -> tuple[Release, str, str, str]:
        said = live.call(self.how.seen, self.go.root, {"TARGET": target, "OPERATION": operation}, live.SEEN_S, self.log)
        require(said.code == 0, f"Cannot see {target}.")
        row = document(said.text)
        require(row.get("target") == target and isinstance(row.get("release"), dict), f"Expected a full {target} observation.")
        require(all(type(row.get(k)) is str and row[k].strip() for k in ("operation", "status", "epoch")), "Missing operation, status or health period.")
        if row["status"] == "absent":
            require(operation and row.get("fenced") == operation, "The unstarted operation must be cancelled first.")
        return release(row["release"], self.count), row["operation"], row["status"], row["epoch"]

    def preview(self, build: bool) -> Row:
        observed, operation, status, _ = self.seen("production")
        require(status == "ok", "Production is not confirmed.")
        result: Row = {"production": asdict(observed), "operation": operation}
        if build:
            with files.exclusive_lock(self.go.folder / "one.lock", timeout_s=0):
                if self.how.staging is True:
                    state = cast(Row, files.read_state(self.go.folder / "stages.json"))
                    require(not state.get("pending") and not state.get("returning") and not state.get("alert"), "A previous release needs attention.")
                    used = {observed.name, *state.get("rejected", ()), *(item["release"]["name"] for item in state.get("history", ()))}
                    require(self.bind(observed.commits, used), "No complete approved hand-in has landed.")
                result["prepared"] = asdict(self.prepare(observed.commits)[0])
        return result
