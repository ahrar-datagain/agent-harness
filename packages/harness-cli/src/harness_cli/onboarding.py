"""One report for doctor and onboard, with no persistent setup state.

JSON v1: {schema: 1, command, exit_code, checks: [Check], changes: [string]}.
Each Check has section, code, state, message, next and note. New sections and
codes may be added. A note is optional even when its state is unknown. Checks
describe the last observation, changes only the work of this invocation.
"""

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from importlib import util
from importlib.metadata import version
from pathlib import Path
from typing import Any, cast

from harness_core import (
    catalog,
    clash_left,
    colophon_tickets,
    gc,
    git_packs,
    git_version,
    host,
    parity,
    paths,
    proof_plan,
    radar,
    read_budget,
    selection,
    skills,
    t3_runs,
    ui_proof,
    version_news,
    version_trials,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.scan import Scanner
from harness_core.skills import bundle, manifest, tree, validation
from harness_core.skills.snapshot import Visit

from . import hooks, review_hooks, roster_runs, rules, t3_sync
from . import skills as authoring
from .discovery import Agent, InvalidAgentHome, locations, skill_homes
from .probes import (
    Check,
    agent_checks,
    git_checks,
    git_packs_check,
    git_version_check,
    t3_check,
)

VALIDATE = "Run uv run harness skills validate for details."
RETRY = "Run uv run harness onboard."
RELEASE_RETRY = "Run harness doctor --fix."


@dataclass
class Links:
    """The placements of one source: the checkout, or the installed release on a managed machine."""

    root: Path | None
    release: skills.Manifest
    homes: list[skills.Home]
    state: Path
    scanner: Scanner
    found: bundle.Reference | None = None
    store: bundle.Store | None = None
    retired: list[str] = field(default_factory=list[str])
    # True where this repair took the write permission from the release's bundle.
    shut: bool = False

    def rows(
        self, *, repair: bool
    ) -> Iterator[tuple[Path, str, skills.Row, authoring.Refusal | None]]:
        notes: dict[tuple[int, int], authoring.Refusal] = {}
        self.retired = []
        if self.found is not None and self.store is not None:
            report = authoring.release_homes(
                self.found,
                self.store,
                self.homes,
                repair=repair,
                display=self.scanner.display,
            )
            if report.found.manifest is None:
                raise HarnessError(report.found.reason or "skill_source_invalid")
            names, rows, notes = report.names, report.rows, report.notes
            self.shut = report.found.closed
            self.retired = [
                f"{self.homes[home].provider} / {self.scanner.display(name)}"
                for home, name in report.retired
            ]
        else:
            if self.root is None:
                raise HarnessError("skill_checkout_missing")
            issue, names, rows = authoring.check_homes(
                self.root,
                self.release,
                self.homes,
                state_dir=self.state,
                repair=repair,
            )
            if issue:
                raise HarnessError(issue)
        for row in rows:
            home = self.homes[row.home]
            name = names[row.skill]
            label = f"{home.provider} / {self.scanner.display(name)}"
            yield home.skills_dir / name, label, row, notes.get((row.home, row.skill))


@dataclass
class Inspection:
    checks: list[Check] = field(default_factory=list[Check])
    links: Links | None = None
    root: Path | None = None
    agents: list[Agent] = field(default_factory=list[Agent])
    failed: bool = False

    def status(self) -> int:
        if self.failed:
            return 1
        return 3 if any(c.state != "ok" and not c.note for c in self.checks) else 0


def first_problem(
    root: Path, problems: list[validation.Problem], scanner: Scanner
) -> str:
    # A content error tells the author more than the accompanying stale manifest.
    problem = next(
        (p for p in problems if p.code != "skill_manifest_mismatch"), problems[0]
    )
    if problem.code == "skill_manifest_mismatch":
        try:
            old = manifest.decode(tree.read(root / "skills/manifest.json")).skills
            current = manifest.decode(
                skills.build_manifest(root, harness_version=version("harness-core"))
            ).skills
            changed = next(
                (
                    name
                    for name in sorted(old.keys() | current.keys())
                    if old.get(name) != current.get(name)
                ),
                None,
            )
            if changed:
                problem = replace(problem, path=changed)
        except OSError, HarnessError:
            # The validation finding still holds if the old inventory can't be decoded.
            pass
    return authoring.message(problem, scanner)


def _scanner() -> Scanner:
    """What hides private names, where no checkout was validated with it."""
    return Scanner(authoring.rules(argparse.Namespace(action="install"), quiet=True)[0])


def validate(result: Inspection, root: Path) -> tuple[skills.Manifest, Scanner] | None:
    rules, notice = authoring.rules(argparse.Namespace(action="install"), quiet=True)
    if notice:
        result.checks.append(
            Check(
                "checkout",
                "checkout.private_names",
                "unknown",
                "Private names were not checked.",
                notice,
                True,
            )
        )
    scanner = Scanner(rules)
    review = validation.review(
        root, harness_version=version("harness-core"), ruleset=rules
    )
    if review.problems:
        result.checks.append(
            Check(
                "checkout",
                "checkout.validation",
                "you",
                first_problem(root, review.problems, scanner),
                VALIDATE,
            )
        )
        return None
    if review.release is None:
        raise HarnessError("skill_source_invalid")
    count = len(review.release.skills)
    result.checks.append(
        Check(
            "checkout",
            "checkout.validation",
            "ok",
            f"Validated {count} skill{'s' if count != 1 else ''}.",
        )
    )
    return review.release, scanner


def _matches_release_copy(
    dest_path: Path, expected_entries: tuple[manifest.Entry, ...]
) -> bool:
    """Whether an unrecorded folder, or a link to one, holds exactly the checkout's files.

    Read-only and bounded: the walk stops at the first entry the skill does not
    have, and a file is read only when its size already matches.
    """
    if not expected_entries:
        return False
    try:
        # The system says where it leads. What is compared is that very folder,
        # reached again without following a link and read through its handle.
        seen = os.stat(dest_path)
        real = Path(os.path.realpath(dest_path, strict=True))
        with tree.directory(real, owned=True) as at:
            found = os.fstat(at)
            if (found.st_dev, found.st_ino) != (seen.st_dev, seen.st_ino):
                return False
            issue = Visit().compare(real, "", expected_entries, bounded=True, at=at)
    except OSError, HarnessError:
        return False
    return issue is None


def link_check(
    label: str,
    row: skills.Row,
    *,
    path: Path | None = None,
    release_entries: tuple[manifest.Entry, ...] | None = None,
    note: authoring.Refusal | None = None,
    release: bool = False,
) -> Check:
    """``release``: the row is judged against the installed release, not a checkout."""
    if note is not None and row.state != "ok":
        whose = "fix" if note.repair else "you"
        return Check("skills", "skills.link", whose, f"{label}  {note.what}", note.fix)
    retry = RELEASE_RETRY if release else RETRY
    action = authoring.link_action(row.action)
    if action and row.action.startswith("would_"):
        return Check("skills", "skills.link", "fix", f"{label}  {action}.", retry)
    if row.state == "ok":
        if row.action == "kept" and action:
            return Check("skills", "skills.link", "ok", f"{label}  {action}", note=True)
        if release:
            return Check(
                "skills",
                "skills.link",
                "ok",
                f"{label} comes from the installed release.",
            )
        return Check("skills", "skills.link", "ok", f"{label} is linked.")
    if (
        row.state == "foreign"
        and row.reason == "skill_path_occupied"
        and path is not None
        and release_entries is not None
        and _matches_release_copy(path, release_entries)
    ):
        return Check(
            "skills",
            "skills.link",
            "ok",
            f"{label} matches checkout (synced copy).",
        )
    if (
        row.state
        in ("missing", "stale_link", "broken_link", "layout_mismatch", "drifted")
        or row.reason == "skill_pending"
    ):
        reason = "missing" if row.state == "missing" else "in need of repair"
        words = (
            f"{label} is {reason}." if release else f"The link for {label} is {reason}."
        )
        return Check("skills", "skills.link", "fix", words, retry)
    what, fix, code = authoring.link_refusal(
        row.reason, row.receipt_key, release=release
    )
    needs_user = row.state == "foreign" or code in (
        "skill_darwin_copy_unsupported",
        "skill_identity_unsupported",
        "skill_existing_copy",
        "skill_generation_conflict",
        "skill_receipt_invalid",
        "skill_receipt_folder_invalid",
    )
    if not needs_user:
        what += f" [{code}]"
    return Check(
        "skills",
        "skills.link",
        "you" if needs_user else "unknown",
        f"{label}  {what}",
        fix,
    )


def _notes_checks(ws: Path, config: paths.HarnessPaths) -> list[Check]:
    """The notes of this workspace, only where there are any."""
    from harness_core.memory import notice, stores

    try:
        found = notice.health(config, ws, stores.caller())
    except HarnessError as exc:
        found = notice.Health(False, str(exc), "Correct the policy, then run doctor.")
    if found is None:
        return []
    state = "ok" if found.good else "you"
    return [
        Check("workspace", "workspace.notes", state, found.message, found.next, True)
    ]


def _history_checks() -> list[Check]:
    """The daily text and its timer, only where they are set up."""
    from harness_core import history_night

    found = history_night.health()
    if found.state == "off":
        return []
    text = Check(
        "workspace",
        "workspace.history",
        "unknown" if found.state == "unknown" else "fix" if found.bad else "ok",
        found.what or "The daily text of what was said is kept up.",
        ""
        if found.state in ("good", "running", "stopped", "new")
        else "Run harness history status.",
    )
    # On a Mac something else starts the nightly run. If it does not come, the text itself says so.
    if sys.platform == "darwin":
        return [text]
    try:
        timer = history_night.timer()
    except HarnessError as exc:
        timer = exc.code
    if timer == "ok":
        return [text]
    words = {
        "none": "The daily text has no nightly run.",
        "old": "The timer of the daily text is not as this version writes it.",
        "off": "The timer of the daily text is switched off or does not run.",
        "elsewhere": "The timer of the daily text looks in other folders than this session does.",
    }
    message = words.get(timer, f"The timer of the daily text: {timer}.")
    step = "Run harness history nightly --apply."
    return [text, Check("workspace", "workspace.history_timer", "you", message, step)]


def _copies_checks(config: paths.HarnessPaths) -> list[Check]:
    """The nightly copy of unfinished work, where an installation has put its timer. How late it is stands with all that runs
    regularly (`late`)."""
    from harness_core import copies_night, installation

    if sys.platform != "linux" or not installation.finished(config).exists():
        return []
    try:
        timer = copies_night.timer()
    except HarnessError as exc:
        timer = exc.code
    if timer == "ok":
        said = (
            copies_night.last(config)
            or "The first copy of the unfinished work here comes next night."
        )
        return [Check("workspace", "workspace.copies", "ok", said)]
    words = {
        "none": "The unfinished work here is copied by nobody: the nightly run is missing.",
        "old": "The timer that copies the unfinished work is not as this version writes it.",
        "off": "The timer that copies the unfinished work is switched off or does not run.",
        "elsewhere": "The timer that copies the unfinished work looks in other folders than this session does.",
    }
    message = words.get(timer, f"The timer that copies the unfinished work: {timer}.")
    step = "Run harness skills install."
    return [Check("workspace", "workspace.copies", "you", message, step)]


def _vault_checks(config: paths.HarnessPaths) -> list[Check]:
    """Whether the vault answers, is open and has a copy, only where this machine has a sign-in for it."""
    from harness_core import vault_server

    if not (found := vault_server.health(config)):
        return []
    good, message = found
    step = "" if good else "Run harness vault up on the machine that keeps it."
    return [Check("t3", "t3.vault", "ok" if good else "you", message, step)]


def _late_checks(config: paths.HarnessPaths) -> list[Check]:
    """What of ours runs regularly and is late. What isn't to be said now is a note."""
    from harness_core import late

    if found := late.found(config):
        return [Check("regular", one.code, "you", one.message, one.step, not one.now) for one in found]  # fmt: skip
    return [Check("regular", "late.none", "ok", "All that runs regularly has done its work.")]  # fmt: skip


def _everywhere_checks(config: paths.HarnessPaths) -> list[Check]:
    """What holds on every machine and not on this one, only where there is a list of it. What comes by itself is a note."""
    from harness_core import everywhere

    found, rest = everywhere.found(config)
    checks = [Check("everywhere", one.code, "you", one.message, one.step, not one.now) for one in found]  # fmt: skip
    return [*checks, *([Check("everywhere", "everywhere.rest", "ok", rest)] if rest else [])]  # fmt: skip


def _limits_checks() -> list[Check]:
    """Whether T3 lets a thread go on whose account was empty. Nothing without T3."""
    from harness_core import goes_on

    if (on := goes_on.resumes()) is None:
        return []
    does = "lets" if on else "doesn't let"
    message = f"T3 {does} a thread go on by itself once its account has room again."
    step = "" if on else "In T3's settings, switch on: Resume after usage limits."
    return [Check("t3", "t3.limits", "ok" if on else "you", message, step)]


def _index_checks() -> list[Check]:
    """Whether T3 still has each index that our code names. Without one the question that names it fails, and mostly where nobody
    hears of it. Nothing without T3."""
    named = set[str]()
    ours = Path(t3_runs.__file__).parent, Path(__file__).parent
    for file in (file for one in ours for file in one.rglob("*.py")):
        text = file.read_text()
        tables = dict(re.findall(r'^ *(\w+)(?:: \w+)? = "(orchestration_\w+)"$', text, re.MULTILINE))  # fmt: skip
        parts = re.findall(r"\{(\w+)\}(_\w+_idx)\b", text) + re.findall(r'(\w+) \+ "(_\w+_idx)"', text)  # fmt: skip
        named |= {tables[one] + rest for one, rest in parts if one in tables}
        named |= {*re.findall(r"INDEXED BY (idx_orch_\w+)", text)}
    try:
        lost = sorted(named - t3_runs.indexes())
    except OSError, sqlite3.Error, HarnessError:
        return []
    message = f"T3 has dropped what our code reads by, so all that needs it fails: {', '.join(lost)}." if lost else f"T3 has all {len(named)} indexes that our code names."  # fmt: skip
    return [Check("t3", "t3.indexes", "you" if lost else "ok", message, "In our code each one stands behind `INDEXED BY`. Name another that this T3 has." if lost else "")]  # fmt: skip


def _disk_checks() -> list[Check]:
    """The hourly run that watches the disk, only where it is set up."""
    from harness_core import disk_night

    try:
        timer = disk_night.timer()
    except HarnessError as exc:
        timer = exc.code
    if timer in ("none", "ok"):
        return []
    words = {
        "old": "The timer that watches the disk is not as this version writes it.",
        "off": "The timer that watches the disk is switched off or does not run.",
        "elsewhere": "The timer that watches the disk looks in other folders than this session does.",
    }
    message = words.get(timer, f"The timer that watches the disk: {timer}.")
    step = "Run harness disk hourly --apply."
    if timer not in words:
        step = "Run harness disk hourly. It says which file to look at."
    return [Check("workspace", "workspace.disk_timer", "you", message, step)]


def _worktree_check(
    ws: Path, config: paths.HarnessPaths, project: dict[str, Any]
) -> Check:
    code = "workspace.worktree_support"
    scripts = project.get("scripts", [])
    if not isinstance(scripts, list):
        return Check(
            "workspace",
            code,
            "you",
            "Invalid t3.json scripts.",
            "Check t3.json scripts.",
        )
    for script in cast(list[Any], scripts):
        if not isinstance(script, dict) or not cast(dict[str, Any], script).get(
            "runOnWorktreeCreate"
        ):
            continue
        command = cast(dict[str, Any], script).get("command")
        try:
            words = shlex.split(command) if isinstance(command, str) else []
        except ValueError:
            words = []
        if not words:
            return Check(
                "workspace",
                code,
                "you",
                "Invalid worktree setup command.",
                "Check t3.json scripts.",
            )
        executable = words[0]
        if "/" in executable:
            file = ws / executable
            if not file.is_file() or not os.access(file, os.X_OK):
                return Check(
                    "workspace",
                    code,
                    "you",
                    f"Worktree setup script {executable!r} missing or not executable.",
                    shlex.join(["ls", "-l", "--", executable]),
                )
        elif (
            executable in ("bash", "sh", "python", "python3", "node")
            and len(words) > 1
            and not words[1].startswith("-")
            and not (ws / words[1]).is_file()
        ):
            return Check(
                "workspace",
                code,
                "you",
                "Worktree setup script missing.",
                shlex.join(["ls", "-l", "--", words[1]]),
            )
    with radar.open_db(config, ws) as conn:
        row = (
            conn.execute(
                "SELECT value FROM meta WHERE key='linked_observation'"
            ).fetchone()
            if conn
            else None
        )
    if row:
        observed = json.loads(row["value"])
        when = datetime.fromtimestamp(observed["time"], UTC).date()
        return Check(
            "workspace",
            code,
            "ok",
            f"T3 linked checkout observed by Radar on {when} UTC. Version {observed.get('version') or 'unknown'}.",
        )
    return Check(
        "workspace",
        code,
        "unknown",
        "No T3 linked checkout observed by Radar.",
        "Start a read-only T3 child with isolation=worktree and record a Radar claim.",
        True,
    )


def run_names_check() -> Check:
    """Fail when recorded runs are filed under a name that no advice looks up."""
    code = "t3.run_names"
    try:
        found = selection.unread_names(catalog.Catalog())
    except HarnessError as exc:
        return Check(
            "t3",
            code,
            "unknown",
            f"Names of recorded runs were not checked ({exc.code}).",
            "Run harness roster sync.",
            note=True,
        )
    if found["lines"]:
        names = ", ".join(
            f"{row['instance']}/{row['line']} ({row['runs']} runs asked for as {row['asked']})"
            for row in found["lines"]
        )
        return Check(
            "t3",
            code,
            "you",
            f"No advice reads these runs: {names}.",
            "Run harness roster sync. If they remain, teach catalog.credited the new form of the name.",
        )
    if found["unchecked"]:
        return Check(
            "t3",
            code,
            "unknown",
            f"Names of {found['unchecked']} recorded runs were not checked, because T3's model list is unavailable.",
            "Refresh the provider status in T3.",
            note=True,
        )
    return Check(
        "t3", code, "ok", "Recorded runs use the names that advice reads.", note=True
    )


def run_sync_check() -> Check:
    """Tell of a sync that failed or refused a run. Nobody reads its output later."""
    code = "t3.run_sync"
    try:
        last = selection.last_sync()
        refused = selection.refused_runs()
    except HarnessError as exc:
        return Check(
            "t3",
            code,
            "unknown",
            f"The record of model runs could not be read ({exc.code}).",
            "Run harness roster sync.",
            note=True,
        )
    if last is None:
        return Check(
            "t3",
            code,
            "unknown",
            "No model runs are recorded.",
            "Run harness roster sync.",
            note=True,
        )
    age = roster_runs.age(last["age_seconds"])
    if last["error"]:
        return Check(
            "t3",
            code,
            "you",
            f"The last sync of model runs failed ({last['error']}). The last good one was {age} ago.",
            "Run harness roster sync and correct what it reports.",
        )
    if refused["count"]:
        named = "; ".join(map(roster_runs.refusal, refused["runs"]))
        return Check(
            "t3",
            code,
            "you",
            f"T3 no longer shows {refused['count']} recorded runs as they were recorded: {named}.",
            "Run harness roster sync. If they remain, find out what changed them in T3.",
        )
    return Check(
        "t3", code, "ok", f"The last sync of model runs was {age} ago.", note=True
    )


def line_versions_check() -> Check | None:
    """Tell when a person has to look after the model versions."""
    code = "t3.line_versions"
    if wrong := host.trouble(paths.resolve()):
        return Check("t3", "machine.settings", "you", wrong)
    snapshot = catalog.Catalog()
    try:
        look = version_trials.view(snapshot)
    except HarnessError as exc:
        what = f"Model versions were not judged ({exc.code})."
        return Check("t3", code, "you", what, "harness roster versions says why.")
    wrong = look.record.notes()
    for key, line in look.lines():
        if lasts := version_trials.lasting(key, line, look):
            wrong.append(f"{lasts.text} {version_trials.offer(lasts.ways)}".strip())
    wrong += version_trials.unread(look)
    if said := [*wrong, *version_news.lines(look)]:
        # One line with trouble does not keep the news about another one back.
        return Check("t3", code, "you", " ".join(said), note=not wrong)
    tried = sum(len(line.tried(snapshot.listed(*key))) for key, line in look.lines())
    return Check(
        "t3",
        code,
        "ok",
        f"{len(look.lines())} model lines are followed, {tried} new versions on trial.",
        note=True,
    )


@workspace_policy.only_shows()
def reviewer_check(workspace: Path) -> Check:
    """Show the actual configured targets without echoing arbitrary provider options."""
    from harness_core import consult

    try:
        policy = consult.load_policy(workspace)
    except HarnessError as exc:
        return Check(
            "agents",
            "workspace.review_policy",
            "you",
            str(exc),
            "Correct the review policy and run doctor again.",
        )
    source = (
        "default"
        if policy.allowed_models is consult.DEFAULT_ALLOWED_MODELS
        else policy.source
    )
    labels: list[str] = []
    for model in policy.allowed_models:
        label = f"{model.providerInstanceId}/{model.line or model.model}"
        options = {"effort": model.effort.lower()} if model.effort else model.options
        for key in ("reasoningEffort", "thought_level", "effort"):
            if key in options:
                level = options[key]
                if level not in (
                    "none",
                    "minimal",
                    "low",
                    "medium",
                    "high",
                    "xhigh",
                    "max",
                ):
                    level = "configured"
                label += f" {key}={level}"
        labels.append(label)
    return Check(
        "agents",
        "workspace.review_policy",
        "ok",
        f"Reviewers source={source} " + ", ".join(labels),
    )


def ui_policy_check(workspace: Path) -> Check:
    """Report effective requirements without exposing URLs, storage or assertion values."""
    try:
        policy = ui_proof.load_ui_policy(workspace)
    except HarnessError as exc:
        return Check(
            "workspace",
            "workspace.ui_policy",
            "you",
            str(exc),
            "Correct the UI policy and run doctor again.",
        )
    version = (
        "joined"
        if policy.version_url_joined
        else "absolute"
        if policy.version_url
        else "unset"
    )
    proof = policy.require_visual_proof or policy.require_visual_review
    unread = (
        f". Nothing reads {', '.join(policy.unread)} any more: a walk goes out with `harness ui publish`"
        if policy.unread
        else ""
    )
    return Check(
        "workspace",
        "workspace.ui_policy",
        "ok",
        f"UI source={Path(policy.source).name} visual={str(proof).lower()} "
        f"review={str(policy.require_visual_review).lower()} "
        f"evaluator={str(policy.require_evaluator).lower()} version={version}{unread}",
    )


def session_budget_check(workspace: Path, config: paths.HarnessPaths) -> Check:
    code = "workspace.session_budget"
    try:
        team = radar.measure_session(config, parity.checked_workspace(workspace))
    except OSError, sqlite3.Error, HarnessError, ValueError, KeyError:
        return Check(
            "workspace",
            code,
            "unknown",
            "Session read cost unavailable.",
            "Run harness brief to check this workspace.",
            note=True,
        )
    warning = team.used * 5 >= team.limit * 4

    def usage(meter: read_budget.Budget) -> str:
        return (
            f"{meter.steps} sampled SQLite steps and "
            f"{meter.fetched_bytes} fetched bytes ({meter.used / meter.limit:.2%} of {meter.limit})"
        )

    return Check(
        "workspace",
        code,
        "you" if warning else "ok",
        f"Team board uses {usage(team)}.",
        "Review the workload and harness radar config --session-step-budget."
        if warning
        else "",
        note=True,
    )


@workspace_policy.only_shows()
def workspace_checks(workspace: Path, config: paths.HarnessPaths) -> list[Check]:
    """Read-only workspace readiness audit (nested .git, t3.json, bloat, stale worktrees, checks, Colophon)."""
    try:
        ws = parity.checked_workspace(workspace)
    except parity.UnsafeCheckout as exc:
        issue = exc.issue()
        return [
            Check(
                "workspace",
                "workspace.leftovers",
                "you",
                parity.describe(issue),
                issue["next_command"],
            )
        ]
    checks: list[Check] = []
    repos = radar.discover_repos(ws)
    has_root_git = (ws / ".git").exists()
    child_repos = [r for r in repos if r != ws]
    shadowed = workspace_policy.shadowed_members(ws, child_repos)
    if shadowed:
        checks.append(
            Check(
                "workspace",
                "workspace.policy_shadowed",
                "you",
                workspace_policy.shadow_warning(shadowed),
                "Keep workspace policy in the owning container.",
                True,
            )
        )

    policy_file = workspace_policy.location(ws).path
    if (
        policy_file
        and (
            child_repos
            or (has_root_git and policy_file.parent != radar.canonical_workspace(ws))
        )
        and workspace_policy.table_as_written(ws, "verify") is not None
    ):
        source = proof_plan.approved_settings(ws, [ws])[ws]
        if (
            source.owner == policy_file.parent
            and not source.revision
            and not source.issue
        ):
            checks.append(
                Check(
                    "workspace",
                    "workspace.unversioned_test_settings",
                    "ok",
                    f"The test settings in {policy_file.parent.name + '/' + policy_file.name!r} are outside Git. "
                    "Changes have no history and no approval from a landing line. "
                    "Keep the settings in a repository or accept that limitation.",
                    note=True,
                )
            )

    for repo in repos:
        with contextlib.suppress(HarnessError):  # Said below, with all else.
            # harness: allow-loop-io one question for each repository
            if gone := git_packs.lost(repo):
                code = "workspace.lost_commits"
                checks.append(Check("workspace", code, "you", str(gone), gone.way))
    checks.extend(
        Check("workspace", "workspace.clash_memory", "you", said, clash_left.PAGE)
        for said in clash_left.memories(repos)
    )

    # 1. Nested .git trap. A submodule is a part of the root and no trap.
    unread = ""
    own = child_repos
    if has_root_git and child_repos:
        try:
            own = [r for r in parity.members(ws) if r != ws]
        except HarnessError as exc:
            unread = exc.code
    if unread:
        checks.append(
            Check(
                "workspace",
                "workspace.nested_git",
                "you",
                f"Git could not say which repositories in {ws.name} are submodules of it"
                f" ({unread}).",
                "Look at it with checkout-audit.",
            )
        )
    elif has_root_git and own:
        names = ", ".join(r.name for r in own[:4])
        checks.append(
            Check(
                "workspace",
                "workspace.nested_git",
                "you",
                f"Nested .git trap: {ws.name} has .git AND child git repo(s) ({names}).",
                "Keep multi-repo workspaces as a plain non-git container folder (sibling git repos only).",
            )
        )
    else:
        layout = (
            f"{len(child_repos)} sibling repo(s) in plain container"
            if child_repos
            else ("single git repo" if has_root_git else "non-git folder")
        )
        if has_root_git and child_repos:
            layout = f"one git repo with {len(child_repos)} submodule(s)"
        checks.append(
            Check(
                "workspace",
                "workspace.nested_git",
                "ok",
                f"Workspace repo layout clean ({layout}).",
            )
        )

    # 2. t3.json / worktree bootstrap config
    project: dict[str, Any] = {}
    t3_file = ws / "t3.json"
    if t3_file.is_file():
        try:
            parsed = json.loads(t3_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                project = cast(dict[str, Any], parsed)
                checks.append(
                    Check(
                        "workspace",
                        "workspace.t3_config",
                        "ok",
                        "t3.json is present and valid JSON.",
                    )
                )
            else:
                checks.append(
                    Check(
                        "workspace",
                        "workspace.t3_config",
                        "you",
                        "t3.json is not a JSON object.",
                        "Fix t3.json formatting so T3 worktree creation works cleanly.",
                    )
                )
        except OSError, ValueError:
            checks.append(
                Check(
                    "workspace",
                    "workspace.t3_config",
                    "you",
                    "t3.json could not be parsed as valid JSON.",
                    "Fix syntax errors in t3.json.",
                )
            )
    elif len(child_repos) >= 2 and radar.merely_holds(ws):
        checks.append(
            Check(
                "workspace",
                "workspace.t3_config",
                "ok",
                f"{ws.name} only holds projects beside each other. Each of them is a workspace of its own.",
                note=True,
            )
        )
    elif len(child_repos) >= 2:
        checks.append(
            Check(
                "workspace",
                "workspace.t3_config",
                "you",
                "Multi-repo workspace has no t3.json worktree config.",
                "Add t3.json (e.g. ignoreRepositories / worktree setup) to streamline T3 worktrees.",
                True,
            )
        )

    # 3. Rule-file bloat (AGENTS.md / CLAUDE.md >250 lines or >20 KB)
    bloated = gc.scan_rule_bloat(ws)
    if bloated:
        top = bloated[0]
        checks.append(
            Check(
                "workspace",
                "workspace.rules_bloat",
                "you",
                f"Rule-file bloat detected in {top['path']} ({top['lines']} lines, {top['bytes'] // 1024} KB).",
                "Trim root AGENTS.md/CLAUDE.md to a concise ~100-line map and move deep specs into docs/.",
                True,
            )
        )
    else:
        checks.append(
            Check(
                "workspace",
                "workspace.rules_bloat",
                "ok",
                "Workspace AGENTS.md / CLAUDE.md files are within size budget.",
            )
        )

    # 4. Stale/merged linked worktrees
    checks.append(_worktree_check(ws, config, project))
    inventory = parity.leftovers_snapshot(config, ws)
    parity.require_workspace(inventory)
    for repo in inventory["repos"]:
        if repo.get("line_source") == "no_remote":
            checks.append(
                Check(
                    "workspace",
                    "workspace.remote_line",
                    "ok",
                    f"{repo['repo']} {repo['line_source']}. No cached line to compare.",
                )
            )
    if inventory["ready"]:
        checks.append(
            Check(
                "workspace",
                "workspace.leftovers",
                "ok",
                "No unowned leftovers against cached remote lines.",
            )
        )
    for issue in inventory["issues"]:
        checks.append(
            Check(
                "workspace",
                "workspace.leftovers",
                "you",
                parity.describe(issue),
                issue["next_command"],
            )
        )
    stale_wt = parity.stale(inventory)
    if stale_wt:
        sample = ", ".join(
            f"{w['repo']}:{w['branch'] or Path(str(w['path'])).name} ({w['reason']})"
            for w in stale_wt[:3]
        )
        checks.append(
            Check(
                "workspace",
                "workspace.stale_worktrees",
                "you",
                f"{len(stale_wt)} stale or already-merged worktree(s) found ({sample}).",
                "Inspect with harness gc --worktrees --branches.",
                True,
            )
        )
    else:
        checks.append(
            Check(
                "workspace",
                "workspace.stale_worktrees",
                "ok",
                "No stale or merged linked worktrees detected.",
            )
        )

    checks.append(ui_policy_check(ws))
    checks.extend(_history_checks())
    checks.extend(_disk_checks())
    checks.extend(_copies_checks(config))
    checks.extend(_notes_checks(ws, config))

    # 5. Verification tooling / check setup
    found_tools: list[str] = []
    for repo in repos or [ws]:
        if (repo / "pyproject.toml").is_file() or (repo / "requirements.txt").is_file():
            if "python" not in found_tools:
                found_tools.append("python")
        if (repo / "package.json").is_file():
            if "node" not in found_tools:
                found_tools.append("node")
    avail_bins = [
        b for b in ("ruff", "pyright", "pytest") if shutil.which(b) is not None
    ]
    if found_tools or avail_bins:
        desc = ", ".join(found_tools + avail_bins)
        checks.append(
            Check(
                "workspace",
                "workspace.check_setup",
                "ok",
                f"Verification ready for `harness verify` ({desc}).",
            )
        )
    else:
        checks.append(
            Check(
                "workspace",
                "workspace.check_setup",
                "you",
                "No language tooling detected for automatic verification.",
                "Add pyproject.toml/package.json or pass explicit paths to `harness verify`.",
                True,
            )
        )

    # 6. Colophon work-item connectivity & project discovery (read-only)
    cstatus = colophon_tickets.whoami()
    if cstatus.authenticated and cstatus.tickets_enabled:
        list_refused = ""
        try:
            projs = colophon_tickets.list_projects()
        except colophon_tickets.TicketCallError as exc:
            projs = []
            # The doctor is given no rules. The answer is shown only after the rules every command loads
            # for this workspace have read all of it; the code always stands beside it.
            said = colophon_tickets.workspace_reason(exc, ws, config)
            list_refused = f"{exc.code}: {said}" if said else exc.code
        pkey, psrc = colophon_tickets.discover_project(ws, projects=projs)
        if pkey:
            checks.append(
                Check(
                    "workspace",
                    "workspace.colophon",
                    "ok",
                    f"Colophon tickets ready (project {pkey} via {psrc}).",
                )
            )
        else:
            checks.append(
                Check(
                    "workspace",
                    "workspace.colophon",
                    "you",
                    f"Colophon signed in, but its project list could not be read ({list_refused})."
                    if list_refused
                    else "Colophon signed in, but no project key mapped for this workspace.",
                    'Add `[work] project = "KEY"` to .harness.toml or run `harness work config --project KEY`.',
                    True,
                )
            )
    else:
        checks.append(
            Check(
                "workspace",
                "workspace.colophon",
                "you",
                f"Colophon tickets offline ({cstatus.reason or 'not signed in'}); local fallback active.",
                # A build that is not the installed release has a program only when one is named.
                colophon_tickets.NAME_THE_PROGRAM
                if cstatus.reason == colophon_tickets.PROGRAM_NOT_NAMED
                else "Run `colophon login` to enable Colophon ticket sync.",
                True,
            )
        )

    # 7. The browser that signs in for `harness vault sign-in`
    br = ui_proof.probe_browser_runtime()
    if br["ready"]:
        chrome_tag = (
            Path(str(br["chrome_executable"])).name
            if br["chrome_executable"]
            else "playwright-chromium"
        )
        checks.append(
            Check(
                "workspace",
                "workspace.browser",
                "ok",
                f"A browser for `harness vault sign-in` is here ({chrome_tag}).",
            )
        )
    else:
        checks.append(
            Check(
                "workspace",
                "workspace.browser",
                "you",
                "No browser for `harness vault sign-in` here. Only that command needs it.",
                str(br["reason"]),
                True,
            )
        )

    return checks


def inspect(
    failures: dict[Path, Check] | None = None,
    *,
    checkout_path: Path | None = None,
) -> Inspection:
    result = Inspection()
    result.checks.append(git_version_check())
    if git_version.here():
        result.checks.append(git_packs_check())
    verified = None
    root = None
    try:
        root = result.root = authoring.checkout(checkout_path)
        result.checks.append(
            Check("checkout", "checkout.found", "ok", "Found the harness checkout.")
        )
        result.checks.extend(git_checks(root))
        verified = validate(result, root)
    except (OSError, HarnessError) as error:
        if isinstance(error, HarnessError) and error.code == "skill_checkout_missing":
            result.checks.append(
                Check(
                    "checkout",
                    "checkout.missing",
                    "you",
                    "No harness checkout found.",
                    "Open the agent-harness folder and try again.",
                )
            )
        else:
            result.failed = True
            result.checks.append(
                Check(
                    "checkout",
                    "checkout.validation",
                    "unknown",
                    "Could not finish validating the skills.",
                    VALIDATE,
                )
            )
    if util.find_spec("harness_cli.leak") is not None:
        result.checks.append(
            Check(
                "checkout",
                "checkout.protect",
                "you",
                "To check commits and pushes in a project,",
                "follow docs/protect-a-repository.md.",
                True,
            )
        )
    try:
        config = paths.resolve()
        result.agents = locations(config.home)
        homes = skill_homes(result.agents)
    except InvalidAgentHome as error:
        result.failed = True
        result.checks.extend(
            [
                Check(
                    "agents",
                    error.code,
                    "you",
                    "An agent folder uses a relative path.",
                    error.hint,
                ),
                Check(
                    "skills",
                    "skills.discovery",
                    "unknown",
                    "Cannot check links until the folder is corrected.",
                    RETRY,
                ),
                t3_check(),
            ]
        )
        return result
    except OSError, HarnessError:
        result.failed = True
        step = "Check your home directory and the permissions on agent folders, then run uv run harness doctor."
        result.checks.extend(
            [
                Check(
                    "agents",
                    "agents.discovery",
                    "unknown",
                    "Could not read the agent folders.",
                    step,
                ),
                Check(
                    "skills",
                    "skills.discovery",
                    "unknown",
                    "Cannot check links without agent folders.",
                    step,
                ),
                t3_check(),
            ]
        )
        return result
    result.checks.extend(agent_checks(homes, config.home))
    # The machine decides where skills come from. A managed one never uses a checkout.
    found, store = bundle.source(config)
    managed = found.state != "unmanaged"
    scanner = verified[1] if verified is not None else None
    # Places with a line of their own, which a repair settles.
    covered: set[Path | None] = set()
    if managed and found.manifest is None:
        refusal = authoring.release_blocked(found)
        result.checks.append(
            Check("skills", "skills.no_bundle", "you", refusal.what, refusal.fix)
        )
    elif not managed and (verified is None or root is None):
        result.checks.append(
            Check(
                "skills",
                "skills.skipped",
                "unknown",
                "Cannot check links without a validated checkout.",
                "Resolve the checkout problem first. " + RETRY,
            )
        )
    elif not homes:
        result.checks.append(
            Check(
                "skills",
                "skills.no_home",
                "you",
                "No agent skills folder was found.",
                "Open an agent once. " + RETRY,
            )
        )
    else:
        if managed and found.manifest is not None:
            scanner = scanner or _scanner()
            result.links = Links(
                root,
                found.manifest,
                homes,
                config.skill_release_records_dir,
                scanner,
                found,
                store,
            )
        else:
            assert verified is not None
            result.links = Links(
                root, verified[0], homes, config.skills_dir, verified[1]
            )
        links = result.links
        try:
            for path, label, row, note in links.rows(repair=False):
                item = link_check(
                    label,
                    row,
                    path=path,
                    release_entries=None
                    if managed
                    else links.release.skills.get(path.name),
                    note=note,
                    release=managed,
                )
                # A failed write can look like a missing link again. Show the
                # installer diagnosis only while the same link still needs work.
                if failures and item.state == "fix":
                    item = failures.get(path, item)
                if (
                    not managed
                    and root is not None
                    and item.state == "ok"
                    and path.is_symlink()
                    and path.resolve().is_relative_to(root / "skills")
                ):
                    item = replace(
                        item,
                        message=item.message
                        + " This link points into the checkout. Saved edits are immediately live.",
                    )
                if item.state != "ok":
                    covered.add(path.parent.resolve() / path.name)
                result.checks.append(item)
            for label in links.retired:
                note = authoring.RETIRED
                result.checks.append(
                    Check(
                        "skills",
                        "skills.retired",
                        "you",
                        f"{label}  {note.what}",
                        note.fix,
                    )
                )
        except OSError, HarnessError:
            result.failed = True
            result.checks.append(
                Check(
                    "skills",
                    "skills.failed",
                    "unknown",
                    "The installer could not verify the skill locations.",
                    "Run uv run harness skills install --dry-run to check the folders.",
                )
            )
    # Whatever the machine has or lacks: what is kept is somebody's.
    everywhere = skill_homes(result.agents, absent=True)
    try:
        display = (scanner or _scanner()).display
    except OSError, HarnessError:
        result.failed = True
        result.checks.append(
            Check(
                "skills",
                "skills.kept",
                "unknown",
                "What is kept was not looked at, because the list of private names cannot be read.",
                "Run harness skills inventory --kept. It says what is wrong with that list.",
            )
        )
    else:
        result.checks.extend(
            Check("skills", "skills.kept", "you", item.what, item.fix)
            for item in authoring.kept_issues(
                authoring.kept_now(everywhere), everywhere, display, covered
            )
        )
    result.checks.append(t3_check())
    bridge = t3_sync.doctor_check(config)
    if bridge is not None:
        result.checks.append(bridge)
    return result


def onboard(
    result: Inspection,
    changes: list[str],
    *,
    checkout_path: Path | None = None,
) -> Inspection:
    links = result.links
    if result.failed or not links or not any(c.state == "fix" for c in result.checks):
        return result
    failures: dict[Path, Check] = {}
    try:
        release = links.found is not None
        for path, label, row, note in links.rows(repair=True):
            kept = authoring.kept_words(row.backups, links.scanner.display)
            if row.action == "failed":
                failures[path] = link_check(
                    label,
                    row,
                    path=path,
                    release_entries=None
                    if release
                    else links.release.skills.get(path.name),
                    note=note,
                    release=release,
                )
            elif row.action not in ("none", "kept") and row.state == "ok":
                action = authoring.link_action(row.action)
                changes.append(
                    (f"{label}  {action}." if action else f"Linked {label}.") + kept
                )
                kept = ""
            if kept:
                changes.append(f"{label} {kept}")
        if links.shut:
            changes.append(authoring.SHUT)
    except (OSError, HarnessError) as failure:
        code = failure.code if isinstance(failure, HarnessError) else ""
        what, step = {
            "state_lock_busy": (
                "Another skills move or repair is running.",
                "Wait for it to finish and run harness doctor --fix again.",
            ),
            "skill_bundle_writable": authoring.said("skill_bundle_writable"),
        }.get(
            code,
            (
                "The installer could not finish.",
                "Run uv run harness skills install --dry-run.",
            ),
        )
        name = "skills.busy" if code == "state_lock_busy" else "skills.failed"
        result = inspect(checkout_path=checkout_path)
        result.failed = True
        result.checks.append(Check("skills", name, "unknown", what, step))
        return result
    return inspect(failures, checkout_path=checkout_path)


def line(item: Check) -> str:
    note = " (optional)" if item.note and item.state != "ok" else ""
    if note and item.state == "you" and item.code.startswith("hooks.") and (item.code.endswith(".codex.runtime") or item.code.startswith("hooks.handed.")):  # fmt: skip
        # It holds up nothing here, but something is missing until somebody has approved it or switched it on.
        note = " (waits for a person)"
    return f"[{item.state}]{note} {item.message} {item.next}".rstrip()


def run(command: str, argv: Sequence[str]) -> int:
    usage = (
        f"Usage: uv run harness {command} [--json] [--checkout PATH] [--workspace PATH] [--pin-checkout]"
        + (" [--fix]" if command == "doctor" else "")
    )
    args = list(argv)
    if args in (["--help"], ["-h"]):
        print(usage)
        print(
            "Check this checkout, agents, skill links, T3 Code, and optional workspace readiness."
            if command == "doctor"
            else "Link validated skills, audit optional workspace readiness, and update accepted team rules."
        )
        return 0
    json_mode = False
    pin_checkout = False
    fix_mode = False
    checkout_path: Path | None = None
    workspace_path: Path | None = None
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--json":
            json_mode = True
            idx += 1
        elif tok == "--pin-checkout":
            pin_checkout = True
            idx += 1
        elif tok == "--fix" and command == "doctor":
            fix_mode = True
            idx += 1
        elif tok == "--checkout" and idx + 1 < len(args):
            checkout_path = Path(args[idx + 1])
            idx += 2
        elif tok == "--workspace" and idx + 1 < len(args):
            workspace_path = Path(args[idx + 1])
            idx += 2
        else:
            print(usage, file=sys.stderr)
            return 2
    changes: list[str] = []
    policy_check: Check | None = None
    doubt: workspace_policy.InDoubt | None = None
    if command == "doctor":
        try:
            warning = workspace_policy.validate(workspace_path or Path.cwd())
            if folder := workspace_policy.doubt(workspace_path or Path.cwd()):
                doubt = workspace_policy.InDoubt(folder)
                policy_check = Check(
                    "agents",
                    "workspace.policy_in_doubt",
                    "you",
                    doubt.said,
                    f"Look at {doubt.name}.",
                )
            elif warning:
                unknown = warning.startswith("workspace_policy_unknown_table")
                policy_check = Check(
                    "agents",
                    "workspace.policy_unknown_table"
                    if unknown
                    else "workspace.deployment_warning",
                    "you",
                    warning,
                    "Check the table name and installed harness version."
                    if unknown
                    else "Check the selected member repositories and cached deployment lines before landing.",
                    True,
                )
        except HarnessError as exc:
            policy_check = Check(
                "agents",
                "workspace.policy",
                "you",
                str(exc),
                "Correct the workspace policy before running doctor --fix.",
            )
            fix_mode = False
    result = inspect(checkout_path=checkout_path)
    effective_repair = command == "onboard" or fix_mode
    if effective_repair:
        result = onboard(result, changes, checkout_path=checkout_path)
    if (pin_checkout or fix_mode) and result.root is not None:
        if pin_checkout or not (paths.resolve().state / "checkout.json").is_file():
            authoring.remember_checkout(result.root)
            changes.append(
                "Pinned the harness checkout path for cross-folder doctor checks."
            )
    if result.root and result.agents:
        checks = rules.checks(
            result.root,
            result.agents,
            "onboard" if effective_repair else command,
            changes,
        )
        result.checks.extend(checks)
        result.failed |= any(c.code == "rules.failed" for c in checks)
    cfg = paths.resolve()
    # Never install or repair blocking PreToolUse hooks (the inbox) during doctor --fix or onboard.
    inbox_checks, repaired = hooks.inspect(
        cfg,
        repair=False,
    )
    result.checks.extend(inbox_checks)
    changes.extend(repaired)
    if command == "doctor":
        if policy_check:
            result.checks.append(policy_check)
        result.checks.append(reviewer_check(workspace_path or Path.cwd()))
        source = t3_runs.status()
        result.checks.append(
            Check(
                "t3",
                "t3.runs",
                "ok" if source == "ok" else "unknown",
                f"Local run projection is {source}.",
                ""
                if source == "ok"
                else "Check the local T3 installation and run harness roster sync.",
                note=True,
            )
        )
        result.checks.extend(_index_checks())
        result.checks.append(run_sync_check())
        result.checks.append(run_names_check())
        result.checks.extend(_vault_checks(cfg))
        result.checks.extend(_limits_checks())
        result.checks.extend(_late_checks(cfg))
        result.checks.extend(_everywhere_checks(cfg))
        if versions := line_versions_check():
            result.checks.append(versions)
        runtime_checks, runtime_changes = review_hooks.inspect_runtime_hooks(
            cfg, repair=fix_mode
        )
        result.checks.extend(runtime_checks)
        changes.extend(runtime_changes)
    if workspace_path is not None and (not policy_check or policy_check.note or doubt):
        if fix_mode:
            gc_rep = gc.cleanup_worktrees_and_branches(
                workspace_path, config=cfg, apply=True
            )
            for refusal in gc_rep.get("issues", []):
                result.checks.append(
                    Check(
                        "workspace",
                        "workspace.cleanup",
                        "you",
                        parity.describe(refusal),
                        refusal["next_command"],
                    )
                )
            for name in ("removed_worktrees", "deleted_branches", "removed_folders"):
                if gc_rep[name]:
                    changes.append(f"Workspace {name}={len(gc_rep[name])}.")
            for folder in gc_rep["skipped_folders"]:
                result.checks.append(
                    Check(
                        "workspace",
                        "workspace.leftovers",
                        "you",
                        "Task folder contains other files. Review with checkout-audit.",
                        shlex.join(["ls", "-la", "--", folder]),
                    )
                )
        # The doubt has its own line already.
        result.checks.extend(
            item
            for item in workspace_checks(workspace_path, cfg)
            if not doubt or doubt.said.removesuffix(".") not in item.message
        )
        if command == "doctor":
            result.checks.append(session_budget_check(workspace_path, cfg))
    status = result.status()
    if json_mode:
        print(
            json.dumps(
                {
                    "schema": 1,
                    "command": command,
                    "exit_code": status,
                    "checks": [asdict(c) for c in result.checks],
                    "changes": changes,
                }
            )
        )
    elif command == "doctor":
        section = ""
        for item in result.checks:
            if section != item.section:
                section = item.section
                print(section)
            print("  " + line(item))
        if fix_mode and changes:
            print("fixed")
            for change in changes:
                print("  " + change)
    else:
        print("What changed")
        for change in changes or ["No changes."]:
            print("  " + change)
        print("What's left")
        if not status:
            print("  No required steps.")
        for item in result.checks:
            if item.state != "ok" and not item.note:
                print("  " + line(item))
        for item in result.checks:
            if item.note:
                print("  " + line(item))
    return status


def doctor_main(argv: Sequence[str]) -> int:
    return run("doctor", argv)


def onboard_main(argv: Sequence[str]) -> int:
    return run("onboard", argv)
