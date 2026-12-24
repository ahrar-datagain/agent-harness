"""Certified is proof, an independent evaluation of the item's files and, where asked, a deployment. Less has its own name."""

import ast
import dataclasses
import functools
import hashlib
import inspect
import itertools
import json
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    colophon_tickets,
    consult,
    context_pack,
    gc,
    land,
    landings,
    leak,
    locks,
    parity,
    paths,
    radar,
    receipts,
    t3_runs,
    ticket_marks,
    ui_proof,
    verify,
    work,
    work_scope,
)
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

WRITER = radar.Actor("writer", "codex", True)
EVALUATOR = radar.Actor("evaluator", "claude", True)
LEAD = radar.Actor("lead", "claude", True)
MODEL = "claude-test-1"
TARGET = ["api/a.txt"]


def _ask(wid: str) -> str:
    """The command that asks for a review of one item, whichever others are open."""
    return f" Ask for a code review of its files: `harness consult --work-id {wid}`."


def _no_evaluation(wid: str) -> str:
    return (
        "evaluation_missing: no independent evaluator has passed this item's tree."
        + _ask(wid)
    )


APP = "https://app.example.org"


@pytest.fixture
def cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(repo.parent),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.test",
        },
    ).stdout.strip()


def _settings(group: Path, more: str = "") -> None:
    """The container's settings: the test the source requires, and how it is run."""
    (group / ".harness.toml").write_text(
        '[verify.mappings]\n"api/a.txt" = ["api/common.py"]\n[verify.commands.api]\n'
        'pytest = [".venv/bin/python", "-m", "pytest", "-q"]\n' + more
    )


def _pushed(repo: Path) -> None:
    """Advance the local tracking ref as a successful push of HEAD would."""
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")


def _deployed_in_stage(
    group: Path, url: str = "", more: str = "", repos: str = ""
) -> None:
    """The settings require what lands on the line of these repositories to be deployed in `stage`."""
    for repo in radar.discover_repos(group):
        _pushed(repo)
    _settings(
        group,
        f'{more}[land.environments.stage]\nbase_url = "{url or APP}"\n'
        f'require_deployed_on = ["origin/main"]\n{repos}',
    )


@pytest.fixture
def group(tmp_path: Path) -> Path:
    """A plain container folder with the settings file and one repository in it."""
    root = tmp_path / "group"
    api = root / "api"
    api.mkdir(parents=True)
    _settings(root)
    _git(api, "init", "-q", "-b", "main")
    (api / "a.txt").write_text("content")
    # A file whose name is the start of another's, to tell a path from a prefix.
    (api / "a").write_text("content")
    (api / "common.py").write_text("def test_local():\n    assert True\n")
    # A run of the test leaves nothing behind in the repository.
    (api / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n")
    _git(api, "add", "--", "a.txt", "a", "common.py", "pytest.ini")
    _git(api, "commit", "-qm", "base")
    # The runner is this interpreter's environment, kept out of the tree.
    (api / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (api / ".git/info/exclude").write_text(".venv\n")
    return root


def _proved(
    cfg: paths.HarnessPaths,
    group: Path,
    now: int,
    *,
    owner: radar.Actor = WRITER,
    files: list[str] | None = None,
    criteria: list[dict[str, Any]] | None = None,
    contract_by: radar.Actor | None = None,
    ticket: str = "",
) -> str:
    """An item whose test criterion rests on its owner's own verification receipt.

    With `ticket` the item is the one bound to that ticket: `owner` takes it over if
    somebody else started it.
    """
    named = TARGET if files is None else files
    wid = work.start_work(
        cfg,
        group,
        owner,
        title=f"Example {now} {owner.thread_id}",
        ticket_key=ticket,
        offline=True,
        raw_files=named,
        now=now,
    )["item"]["id"]
    work.define_contract(
        cfg,
        group,
        contract_by or owner,
        work_id=wid,
        criteria=criteria
        or [{"code": "AC-1", "text": "Checks pass", "proof_class": "test"}],
        allow_cross_thread=contract_by is not None,
        now=now,
    )
    # A real run of the mapped test, as `harness verify` makes it: the proof matcher
    # reads what the run recorded about the tree and the tests it read. It is given
    # every file of the item, and no folder: a run is proof of single files.
    given = sorted({*TARGET, *(name for name in named if not (group / name).is_dir())})
    ran = verify.verify_changed(
        cfg, group, owner, given, use_cache=False, retry_flaky=False
    )["receipt"]
    assert ran["ok"] and ran["run_tests"], ran["steps"]
    work.record_proof_attempt(
        cfg,
        group,
        owner,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=ran["receipt_id"],
        ok=True,
        now=now,
    )
    return wid


def _review(
    cfg: paths.HarnessPaths,
    group: Path,
    given: list[str],
    now: int,
    *,
    verdict: str = "pass",
    says_paths: bool = True,
    reviewer: radar.Actor = EVALUATOR,
    host: str = "claudeAgent",
    model: str = MODEL,
) -> dict[str, Any]:
    """An assigned code review of these paths on the live tree, by the evaluator."""
    # The paths as the command that asks for a review takes them.
    named = sorted({path for raw in given for path in receipts.paths_given(group, raw)})
    fp = receipts.compute_tree_fingerprint(group, named)
    assignment = receipts.create_review_dispatch(
        cfg,
        group,
        WRITER,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        kind="review",
        author_provider="codex",
        target_provider=host,
        target_model=model,
        manifest_sha=receipts.review_manifest_sha(fp),
        now=now,
    )
    who: dict[str, Any] = dict(
        reviewer_provider=host,
        reviewer_model=model,
        reviewer_thread=reviewer.thread_id,
        reviewer_run_id=f"run-{now}",
        dispatch_id=assignment["dispatch_id"],
        require_independent=True,
        verdict=verdict,
        now=now,
    )
    if says_paths:
        # The way the command records it: the paths go in with the verdict.
        return consult.record_review_outcome(
            cfg, group, reviewer, raw_paths=given, **who
        )
    # A caller that does not say which paths the review was given.
    return receipts.save_review_receipt(
        cfg, group, reviewer, fingerprint=fp, author_provider="", **who
    )


BOTH = ["api/a.txt", "web/b.txt"]


def _second_member(group: Path) -> None:
    """Another repository beside the first, with one file of its own."""
    web = group / "web"
    web.mkdir()
    _git(web, "init", "-q", "-b", "main")
    (web / "b.txt").write_text("content")
    _git(web, "add", "--", "b.txt")
    _git(web, "commit", "-qm", "base")


def _decide(
    cfg: paths.HarnessPaths,
    group: Path,
    wid: str,
    now: int,
    actor: radar.Actor = WRITER,
    **flags: Any,
) -> dict[str, Any]:
    return work.evaluate_completion_decision(
        cfg, group, actor, work_id=wid, now=now, **flags
    )


def _landed(group: Path, commit: str = "") -> work.CloseSubject:
    """The first repository alone, at the tree of its commit, under this commit's name."""
    tree = receipts.git_tree_sha_for_commit(group / "api")
    assert tree
    named = {"api": commit or _head(group)}
    return work.CloseSubject("api", tree, {"api": tree}, named, ("api",))


def _state(decided: dict[str, Any]) -> str:
    """The named state. The flag an older reader takes says the same, always."""
    state = decided["certification"]["state"]
    assert decided["certified_eligible"] == (state == "certified")
    assert (state == "unverified") == (not decided["ok"])
    return state


def _why(decided: dict[str, Any]) -> list[str]:
    return decided["certification"]["reasons"]


def _evaluation(decided: dict[str, Any]) -> dict[str, str]:
    return decided["certification"]["basis"]["evaluation"]


def test_a_close_on_the_writers_own_test_run_is_verified_not_certified(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    decided = _decide(cfg, group, wid, 1010)
    # Every criterion is proved and nothing blocks the close.
    assert decided["ok"] and decided["satisfied_count"] == 1
    # Nobody independent has looked: that is verified, and the line says what to ask for.
    assert _state(decided) == "verified"
    assert _why(decided) == [_no_evaluation(wid)]
    assert decided["certification"]["basis"] == {
        "proof": {"machine": 1, "manual": 0, "waived": 0, "not_counted_waivers": 0},
        "evaluation": {"kind": "", "id": "", "identity_source": "none"},
        "deployment": {
            "required": "not_asked",
            "environment": "",
            "matches": {},
            "shown": False,
        },
        "trees": {"api": tree.tree_sha},
    }
    assert decided["evaluator_identity_source"] == "none"
    # The close itself, not only the decision.
    closed = work.done_work(cfg, group, WRITER, work_id=wid, now=1011)
    assert closed["ok"] and closed["status"] == "done" and not closed["certified"]
    assert _state(closed["decision"]) == "verified"
    assert closed["evaluator_identity_source"] == "none"


@pytest.mark.parametrize(
    "given", [["api/a.txt"], ["api"], ["api/common.py", "api/a.txt"]]
)
def test_an_independent_review_that_covers_the_items_files_certifies(
    cfg: paths.HarnessPaths, group: Path, given: list[str]
) -> None:
    wid = _proved(cfg, group, 1000)
    review = _review(cfg, group, given, 1005)
    # The paths are stored as the review was given them, relative to the workspace.
    assert review["targets"] == sorted(given)
    decided = _decide(cfg, group, wid, 1010)
    assert _state(decided) == "certified" and _why(decided) == []
    assert _evaluation(decided) == {
        "kind": "review",
        "id": review["review_id"],
        "identity_source": "self_declared",
    }
    assert decided["evaluator_identity_source"] == "self_declared"
    closed = work.done_work(cfg, group, WRITER, work_id=wid, now=1011)
    assert closed["ok"] and closed["certified"]
    assert closed["evaluator_identity_source"] == "self_declared"


@pytest.mark.parametrize("given", [["api/common.py"], ["api/a"]])
def test_a_review_of_other_paths_on_the_same_tree_does_not_certify(
    cfg: paths.HarnessPaths, group: Path, given: list[str]
) -> None:
    wid = _proved(cfg, group, 1000)
    other = _review(cfg, group, given, 1005)
    # It is an independent pass on this very tree.
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    assert (other["repo"], other["tree_sha"]) == (tree.repo, tree.tree_sha)
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [
        f"evaluation_does_not_cover: code review {other['review_id']} passed this"
        " tree, but the paths it was given do not include every file of this item."
        + _ask(wid)
    ]
    assert _evaluation(decided)["id"] == ""


def test_two_narrow_reviews_do_not_add_up_to_one_that_covers(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    both = ["api/a", "api/a.txt"]
    wid = _proved(cfg, group, 1000, files=both)
    _review(cfg, group, ["api/a.txt"], 1005)
    second = _review(cfg, group, ["api/a"], 1006)
    decided = _decide(cfg, group, wid, 1010)
    assert _state(decided) == "verified"
    assert _why(decided) == [
        f"evaluation_does_not_cover: code review {second['review_id']} passed this"
        " tree, but the paths it was given do not include every file of this item."
        + _ask(wid)
    ]
    whole = _review(cfg, group, both, 1007)
    certified = _decide(cfg, group, wid, 1011)
    assert _state(certified) == "certified"
    assert _evaluation(certified)["id"] == whole["review_id"]


def test_a_review_that_does_not_record_its_paths_never_certifies(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    unsaid = _review(cfg, group, TARGET, 1005, says_paths=False)
    assert unsaid["targets"] is None
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [
        f"evaluation_scope_unrecorded: code review {unsaid['review_id']} passed this"
        " tree, but it does not record which paths it was given, so it cannot be shown"
        " to cover this item." + _ask(wid)
    ]

    def read() -> receipts.TreeVerdict:
        return receipts.tree_verdicts(
            cfg,
            group,
            {tree.repo: tree.tree_sha},
            files=receipts.files_by_repository(group, TARGET),
        )["review", tree.repo]

    # As a verdict on the tree it counts like any other pass.
    assert read().passed_id == unsaid["review_id"] and not read().passed_scoped
    assert read().evaluated_id == ""
    # A review that records its paths certifies, and goes on doing so when a newer
    # pass on the tree does not record them.
    said = _review(cfg, group, TARGET, 1011)
    assert _state(_decide(cfg, group, wid, 1012)) == "certified"
    later = _review(cfg, group, TARGET, 1013, says_paths=False)
    again = _decide(cfg, group, wid, 1014)
    assert _state(again) == "certified"
    assert _evaluation(again)["id"] == said["review_id"]
    assert read().passed_id == later["review_id"]
    assert read().evaluated_id == said["review_id"]


def test_a_covering_pass_older_than_a_rejection_is_no_evaluation(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    _review(cfg, group, TARGET, 1005)
    assert _state(_decide(cfg, group, wid, 1006)) == "certified"
    _review(cfg, group, ["api/common.py"], 1010, verdict="changes_requested")
    blocked = _decide(cfg, group, wid, 1011)
    assert not blocked["ok"] and _state(blocked) == "unverified"
    assert _why(blocked) == ["close_blocked: 1 reason blocks the close."]
    # A newer pass of the rejected paths themselves frees an item on them, and not this
    # one: nobody has looked at this item's file since the tree was rejected.
    theirs = _proved(cfg, group, 1012, files=["api/common.py"])
    _review(cfg, group, ["api/common.py"], 1015)
    assert _state(_decide(cfg, group, theirs, 1016)) == "certified"
    still = _decide(cfg, group, wid, 1016)
    assert still["reasons"] == blocked["reasons"] and _state(still) == "unverified"
    # A covering review newer than the rejection frees it, and certifies it again.
    whole = _review(cfg, group, TARGET, 1020)
    certified = _decide(cfg, group, wid, 1021)
    assert _state(certified) == "certified"
    assert _evaluation(certified)["id"] == whole["review_id"]


def test_who_checks_an_item_from_the_cache_has_a_hand_in_it_too(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = work.start_work(
        cfg, group, WRITER, title="Cached", offline=True, raw_files=[], now=1000
    )["item"]["id"]
    ran = verify.verify_changed(
        cfg, group, WRITER, TARGET, use_cache=False, retry_flaky=False
    )
    # The second thread gives the item its file. The run is the first one's.
    checked = work.verify_work(
        cfg, group, EVALUATOR, work_id=wid, raw_paths=TARGET, allow_cross_thread=True
    )
    assert checked["verify"]["cached"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=TESTED)
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=ran["receipt_id"],
        ok=True,
    )
    now = int(time.time())
    _review(cfg, group, TARGET, now)
    decided = _decide(cfg, group, wid, now + 1)
    assert decided["ok"] and _state(decided) == "verified", decided["reasons"]
    with pytest.raises(HarnessError) as refused:
        work.grant_waiver(
            cfg, group, EVALUATOR, work_id=wid, criterion_code="AC-1", reason="Mine"
        )
    assert refused.value.code == "self_waiver_rejected"
    assert refused.value.detail["caller_roles"] == "verifier"
    # Somebody who had no hand in it is a judge all the same.
    judge = radar.Actor("another-evaluator", "claude", True)
    _review(cfg, group, TARGET, now + 2, reviewer=judge)
    assert _state(_decide(cfg, group, wid, now + 3)) == "certified"


@pytest.mark.parametrize("shown", ["\u200b", "jud\u200bge"])
def test_nobody_whose_id_cannot_be_read_asks_for_a_review_or_passes_one(
    cfg: paths.HarnessPaths, group: Path, review_catalog: Path, shown: str
) -> None:
    assert review_catalog.is_dir()
    wid = _open_item(cfg, group, "Who was it")
    _checked(cfg, group, wid)
    with pytest.raises(HarnessError) as refused:
        consult.build_consult_packet(
            cfg,
            group,
            radar.Actor(shown, "codex", True),
            raw_paths=TARGET,
            author_provider="codex",
            author_model=GPT,
            work_id=wid,
        )
    assert refused.value.code == "work_caller_unidentified"
    with receipts.open_db(cfg, group) as db:
        assert db and not db.execute("SELECT 1 FROM review_dispatches").fetchone()
    # Somebody asked for it who can be told. Whoever answers has to be told as well.
    now, judge = int(time.time()), radar.Actor(shown, "claude", True)
    with pytest.raises(HarnessError) as unknown:
        _review(cfg, group, TARGET, now, reviewer=judge)
    assert unknown.value.code == "review_caller_unidentified"
    assert not _evaluation(_decide(cfg, group, wid, now))["id"]
    # A rejection stands whoever gives it.
    _review(cfg, group, TARGET, now + 1, reviewer=judge, verdict="fail")
    held = _decide(cfg, group, wid, now + 2)
    assert any(r.startswith("evaluation_rejected:") for r in held["reasons"])


def test_a_review_by_someone_with_a_hand_in_the_item_is_no_evaluation(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    theirs = _proved(cfg, group, 1000)
    mine = _proved(cfg, group, 1001, owner=EVALUATOR)
    _review(cfg, group, TARGET, 1005)
    # For the writer's item the evaluator is independent.
    assert _state(_decide(cfg, group, theirs, 1010)) == "certified"
    # For the item the evaluator owns, its own review is nobody's evaluation.
    own = _decide(cfg, group, mine, 1010, actor=EVALUATOR)
    assert own["ok"] and _state(own) == "verified"
    assert _why(own) == [_no_evaluation(mine)]


def test_a_waived_or_hand_proved_criterion_is_verified_whoever_reviewed(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(
        cfg,
        group,
        1000,
        criteria=[
            {"code": "AC-1", "text": "Checks pass", "proof_class": "test"},
            {"code": "AC-2", "text": "Read by a person", "proof_class": "manual"},
            {"code": "AC-3", "text": "Load holds", "proof_class": "test"},
        ],
    )
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-2"],
        evidence_kind="manual",
        candidate_sha=tree.tree_sha,
        note="Read the output",
        ok=True,
        now=1001,
    )
    work.grant_waiver(
        cfg,
        group,
        LEAD,
        work_id=wid,
        criterion_code="AC-3",
        reason="Load test rig is down",
        now=1002,
    )
    _review(cfg, group, TARGET, 1005)
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and decided["satisfied_count"] == 3
    assert _state(decided) == "verified"
    assert _why(decided) == [
        "proof_waived: AC-3 is waived, not proved.",
        "proof_by_hand: AC-2 rests on an entry made by hand, not on machine evidence.",
    ]
    assert decided["certification"]["basis"]["proof"] == {
        "machine": 1,
        "manual": 1,
        "waived": 1,
        "not_counted_waivers": 0,
    }
    # The evaluation is there. It does not stand in for proof.
    assert _evaluation(decided)["kind"] == "review"


def test_an_item_without_a_contract_is_never_certified(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = work.start_work(
        cfg, group, WRITER, title="Loose", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    _review(cfg, group, TARGET, 1005)
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [
        "no_machine_proof: this item has no contract, so nothing is proved by machine"
        f' evidence. Write one: `harness work spec {wid} --ac "AC-1|test|..."`.'
    ]


def test_an_item_that_names_no_files_is_covered_by_no_review(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000, files=[])
    whole = _review(cfg, group, ["api"], 1005)
    decided = _decide(cfg, group, wid, 1010)
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    assert (whole["repo"], whole["tree_sha"]) == (tree.repo, tree.tree_sha)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [
        "evaluation_does_not_cover: this item names no files, so no code review can be"
        f" shown to cover it. Record them with `harness work verify {wid} --files"
        " <paths>`, then ask for a code review of them: `harness consult --work-id"
        f" {wid} -- <paths>`."
    ]


@pytest.fixture(autouse=True)
def _nobody_else_has_a_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ticket is reached in each close here. What is read there: test_ticket_marks.py."""

    def look(*_: object) -> ticket_marks.Look:
        return ticket_marks.Look({}, held={})

    monkeypatch.setattr(work, "look_at_ticket", look)


def _at_the_command_line(monkeypatch: pytest.MonkeyPatch, group: Path) -> list[str]:
    """The writer's own terminal in this workspace. No ticket program can be reached from it."""
    monkeypatch.chdir(group)
    monkeypatch.setenv("HOME", str(group.parent))
    monkeypatch.setenv("XDG_STATE_HOME", str(group.parent / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(group.parent / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(group.parent / "no-ticket-program"))
    return ["--workspace", str(group)]


def test_the_commands_an_item_without_files_is_told_are_ones_it_can_run(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    now = int(time.time())
    work.start_work(cfg, group, WRITER, ticket_key="DEMO-1", offline=True, now=now)
    work.define_contract(cfg, group, WRITER, work_id="DEMO-1", criteria=TESTED)
    # Open: the printed command, with the item's path in place of <paths>.
    assert (
        harness_cli.main(["work", "verify", "DEMO-1", "--files", *TARGET, *here]) == 0
    )
    named = work.get_contract_spec(cfg, group, WRITER, work_id="DEMO-1")["item"]
    assert named["files"] == TARGET
    # Closed, with no files: no command records them there, and the line says so.
    bare = work.start_work(
        cfg, group, WRITER, ticket_key="DEMO-2", offline=True, now=now
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=bare, criteria=TESTED)
    _checked(cfg, group, bare, TARGET)
    with work.open_db(cfg, group, write=True) as db:
        db.execute("UPDATE work_items SET files_json = '[]' WHERE id = ?", (bare,))
    landed = work.land_work(
        cfg,
        group,
        WRITER,
        work_id=bare,
        landed_sha=_head(group),
        release_resources=False,
    )
    assert landed["ok"], landed["reasons"]
    assert _why(landed["decision"]) == [
        "evaluation_does_not_cover: this item names no files, so no code review can be"
        " shown to cover it. The item is closed, and files are recorded on an open one."
        " To work on it again: `harness work start --ticket DEMO-2`, which reopens it"
        " and makes you its owner."
    ]
    capsys.readouterr()
    assert harness_cli.main(["work", "verify", bare, "--files", *TARGET, *here]) == 1
    assert "error code=work_item_closed" in capsys.readouterr().err
    # The printed way on, run as printed.
    assert harness_cli.main(["work", "start", "--ticket", "DEMO-2", *here]) == 0
    assert harness_cli.main(["work", "verify", bare, "--files", *TARGET, *here]) == 0
    # An item with no ticket is told that there is none.
    local = _open_item(cfg, group, "No ticket")
    _checked(cfg, group, local)
    with work.open_db(cfg, group, write=True) as db:
        db.execute("UPDATE work_items SET files_json = '[]' WHERE id = ?", (local,))
    closed = work.done_work(cfg, group, WRITER, work_id=local, release_resources=False)
    assert _why(work.done_work(cfg, group, WRITER, work_id=local)["decision"])[
        0
    ].endswith(
        "The item is closed, and files are recorded on an open one. It has no ticket to"
        " reopen it from."
    ), closed["reasons"]


def _picture(group: Path) -> dict[str, Any]:
    """One screenshot on disk, as a capture or a walkthrough names it."""
    # A two-pixel-square RGB screenshot, so the on-disk check has a real file.
    png = group.parent / "shot.png"
    png.write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000002000000020802000000fdd49a73"
            "0000000b49444154789c6360400600000e0001a99173b10000000049454e44ae426082"
        )
    )
    return {
        "path": str(png),
        "sha256": hashlib.sha256(png.read_bytes()).hexdigest(),
        "kind": "fold",
        "viewport": "2x2",
    }


def _walked(
    cfg: paths.HarnessPaths,
    group: Path,
    wid: str,
    commit: str,
    now: int,
    given: list[str] = TARGET,
    by: radar.Actor = WRITER,
    environment: str = "",
    **reported: Any,
) -> dict[str, Any]:
    """A passing walkthrough of the item against the deployment of this commit.

    It is recorded for the files `given`. `reported` is what else that deployment says
    of itself. It ran in `stage` where the settings have one, unless another is named.
    """
    shot = _picture(group)
    settings = group / ".harness.toml"
    told = settings.read_text() if settings.is_file() else ""
    staged = "[land.environments.stage]" in told
    started = receipts.save_walkthrough_receipt(
        cfg,
        group,
        by,
        fingerprint=receipts.compute_tree_fingerprint(group, given),
        base_url=APP,
        routes=["/"],
        work_id=wid,
        contract_gen=1 if wid else 0,
        environment=environment or ("stage" if staged else "test"),
        deployed_frontend_sha=commit,
        now=now,
        **reported,
    )
    return receipts.finalize_walkthrough_receipt(
        cfg,
        group,
        walkthrough_id=started["walkthrough_id"],
        steps=[{"route": "/", "ok": True, "screenshots": [shot]}],
        observations=[],
        assertions=[{"id": "total", "ok": True}],
        ok=True,
        now=now,
    )


def _evaluated(
    cfg: paths.HarnessPaths,
    group: Path,
    walked: dict[str, Any],
    now: int,
    verdict: str = "pass",
) -> dict[str, Any]:
    """The evaluator's assigned verdict on a walkthrough: a pass unless said otherwise."""
    assignment = receipts.create_review_dispatch(
        cfg,
        group,
        WRITER,
        repo=walked["repo"],
        tree_sha=walked["tree_sha"],
        kind="evaluate",
        author_provider="codex",
        target_provider="claudeAgent",
        target_model=MODEL,
        work_id=walked["work_id"],
        contract_gen=walked["contract_gen"],
        receipt_id=walked["walkthrough_id"],
        manifest_sha=walked["manifest_sha"],
        now=now,
    )
    return receipts.record_walkthrough_review(
        cfg,
        group,
        walkthrough_id=walked["walkthrough_id"],
        reviewer_provider="claudeAgent",
        reviewer_model=MODEL,
        reviewer_thread=EVALUATOR.thread_id,
        reviewer_run_id=f"run-{now}",
        caller_thread=EVALUATOR.thread_id,
        caller_provider="claude",
        dispatch_id=assignment["dispatch_id"],
        require_independent=True,
        verdict=verdict,
        now=now,
    )


def test_a_required_walkthrough_is_the_only_evaluation_and_needs_its_evaluators_pass(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    commit = _git(group / "api", "rev-parse", "HEAD")
    wid = _proved(cfg, group, 1000)
    # A covering code review is on the tree. With a walkthrough required it plays no part.
    _review(cfg, group, TARGET, 1005)
    assert _state(_decide(cfg, group, wid, 1006)) == "certified"
    landed: dict[str, Any] = dict(require_walkthrough=True)
    none = _decide(cfg, group, wid, 1007, **landed)
    assert not none["ok"] and _state(none) == "unverified"
    assert _evaluation(none) == {"kind": "", "id": "", "identity_source": "none"}
    # The walkthrough is captured against the deployment and nobody has evaluated it.
    walked = _walked(cfg, group, wid, commit, 1010)
    unjudged = _decide(cfg, group, wid, 1011, **landed)
    assert unjudged["ok"], unjudged["reasons"]
    assert _state(unjudged) == "verified"
    assert _why(unjudged) == [
        f"evaluation_missing: walkthrough {walked['walkthrough_id']} has no independent"
        " evaluator's pass. Ask for its evaluation: `harness consult --mode evaluate"
        f" --work-id {wid} --walkthrough-receipt {walked['walkthrough_id']}`."
    ]
    deployment = unjudged["certification"]["basis"]["deployment"]
    assert deployment["required"] == "by_walkthrough_gate"
    assert deployment["matches"]["frontend"]["landed_commit"] == commit
    # Asking for the evaluator makes its absence block. It makes nothing hold.
    asked = _decide(cfg, group, wid, 1012, require_evaluator=True, **landed)
    assert not asked["ok"] and _state(asked) == "unverified"
    # The evaluator's pass of that walkthrough certifies.
    _evaluated(cfg, group, walked, 1015)
    for evaluator_asked in (False, True):
        judged = _decide(
            cfg, group, wid, 1016, require_evaluator=evaluator_asked, **landed
        )
        assert judged["ok"], judged["reasons"]
        assert _state(judged) == "certified"
        assert _evaluation(judged) == {
            "kind": "walkthrough",
            "id": walked["walkthrough_id"],
            "identity_source": "self_declared",
        }
        assert judged["evaluator_identity_source"] == "self_declared"


def test_a_deployment_the_settings_require_is_proved_or_the_close_is_refused(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    commit = _git(group / "api", "rev-parse", "HEAD")
    wid = _proved(cfg, group, 1000)
    _review(cfg, group, TARGET, 1005)
    # Nobody asked: certified, and the result says that nobody asked.
    plain = _decide(cfg, group, wid, 1006)
    assert _state(plain) == "certified"
    assert plain["certification"]["basis"]["deployment"] == {
        "required": "not_asked",
        "environment": "",
        "matches": {},
        "shown": False,
    }
    unproven = (
        "deployment_unproven: api: a deployment is required in stage and no walkthrough"
        " of this item shows the commit being closed running there. Capture one against"
        f" the deployment: `harness ui walkthrough --work {wid} --env stage --flow"
        " <flow.json>`. If a later commit runs there, close the item by that one."
    )
    # The settings say that the line requires a deployment. The close reads which commit
    # the repository is on. Nothing shows that commit deployed.
    _deployed_in_stage(group)
    bare = _decide(cfg, group, wid, 1007)
    assert not bare["ok"] and _state(bare) == "unverified"
    assert bare["reasons"][0] == unproven
    assert bare["certification"]["basis"]["deployment"]["required"] == "by_settings"
    # A walkthrough of another commit's deployment is a mismatch, said as one.
    other = _walked(cfg, group, wid, "f" * 40, 1010)
    wrong = _decide(cfg, group, wid, 1011)
    assert not wrong["ok"] and wrong["reasons"][0] == unproven
    assert [r for r in wrong["reasons"] if r.startswith("deployment_revision_mismatch")]
    assert other["walkthrough_id"]
    # A walkthrough of this commit's deployment proves it. The code review saw the code
    # and not what is deployed: only the evaluation of that walkthrough certifies.
    walked = _walked(cfg, group, wid, commit, 1015)
    proved = _decide(cfg, group, wid, 1016)
    assert proved["ok"], proved["reasons"]
    assert _state(proved) == "verified"
    assert _why(proved) == [
        f"evaluation_missing: walkthrough {walked['walkthrough_id']} has no independent"
        " evaluator's pass. Ask for its evaluation: `harness consult --mode evaluate"
        f" --work-id {wid} --walkthrough-receipt {walked['walkthrough_id']}`."
    ]
    _evaluated(cfg, group, walked, 1017)
    judged = _decide(cfg, group, wid, 1018)
    assert _state(judged) == "certified", _why(judged)
    deployment = judged["certification"]["basis"]["deployment"]
    assert deployment["required"] == "by_settings"
    assert deployment["environment"] == "stage" and deployment["shown"]
    assert deployment["matches"]["frontend"]["landed_commit"] == commit
    assert _evaluation(judged)["id"] == walked["walkthrough_id"]


@pytest.mark.parametrize(
    ("files", "typed", "recorded"),
    [
        (["api/a.txt"], {}, "api"),
        (["web/b.txt"], {}, "web"),
        (["api/a.txt", "web/b.txt"], {}, "web"),
        (["api/a.txt", "web/b.txt"], {"raw_paths": ["api/a.txt"]}, "api"),
        (["api/a.txt", "web/b.txt"], {"repo_filter": "api"}, "api"),
        ([], {}, "web"),
    ],
    ids=["api", "web", "both", "a path", "a repository", "no files"],
)
def test_a_walkthrough_of_an_item_is_recorded_for_a_repository_of_that_item(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: list[str],
    typed: dict[str, Any],
    recorded: str,
) -> None:
    """The printed command names the item and no repository. Only `web` has a frontend.

    The browser stops: the attempt is recorded before it starts, for the tree it is of.
    """
    _second_member(group)
    (group / "web/package.json").write_text("{}\n")
    _git(group / "web", "add", "--", "package.json")
    _git(group / "web", "commit", "-qm", "a frontend")
    wid = work.start_work(
        cfg, group, WRITER, title="Walked", offline=True, raw_files=files
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED)

    def ready(*_given: Any, **_named: Any) -> dict[str, Any]:
        found = dict.fromkeys(("playwright_module", "chrome_executable", "node"), "")
        return {**found, "ready": True}

    def stops(*_given: Any) -> tuple[int, str, str]:
        raise subprocess.TimeoutExpired("browser", 1)

    monkeypatch.setattr(ui_proof, "probe_browser_runtime", ready)
    monkeypatch.setattr(ui_proof, "_run_capture", stops)
    with pytest.raises(HarnessError):
        ui_proof.capture_walkthrough_proof(
            cfg, group, WRITER, base_url=APP, routes_list=["/"], work_id=wid, **typed
        )
    walked = receipts.latest_walkthrough_receipt(cfg, group, work_id=wid)
    assert walked and walked["repo"] == recorded
    # That is a tree the close judges.
    assert work.close_subject(cfg, group, {"files": files}, {}).other_tree(walked) == ""


def test_a_walkthrough_is_judged_by_the_address_it_was_captured_at(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # Two addresses, and nothing here requires a deployment.
    _settings(
        group,
        '[ui]\nbase_url = "https://elsewhere.example.org"\n'
        f'[land.environments.test]\nbase_url = "{APP}"\n',
    )
    commit = _head(group)
    wid = work.start_work(
        cfg, group, WRITER, title="Named", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    _evaluated(cfg, group, _attached(cfg, group, wid, commit, 1001), 1002)
    asked: dict[str, Any] = {"require_walkthrough": True}
    named = _decide(cfg, group, wid, 1003, expected_environment="test", **asked)
    assert _state(named) == "certified", _why(named)
    # Without the name the workspace's own address is the one it had to be captured at.
    plain = _decide(cfg, group, wid, 1003, **asked)
    assert _state(plain) == "verified"
    assert "deployment_base_mismatch" in " ".join(_why(plain))


def test_a_repository_that_is_never_deployed_is_worth_what_its_walkthrough_shows(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _settings(
        group,
        f'[ui]\nbase_url = "{APP}"\n[land.environments.test]\nbase_url = "{APP}"\n'
        "[land.environments.test.repos]\napi = []\n",
    )
    commit = _head(group)
    wid = work.start_work(
        cfg, group, WRITER, title="Never", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    for at, runs, state in ((1001, commit, "certified"), (1003, "f" * 40, "verified")):
        _evaluated(cfg, group, _attached(cfg, group, wid, runs, at), at + 1)
        decided = _decide(cfg, group, wid, at + 1, require_walkthrough=True)
        # It is not required, so nothing is refused. It is said where it is not shown.
        assert decided["ok"] and _state(decided) == state, decided
        assert ("deployment_revision_mismatch" in " ".join(_why(decided))) == (
            state == "verified"
        )


def test_the_environment_the_settings_require_is_the_one_a_command_may_name(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _deployed_in_stage(group)
    line = _a_branch_to_land(group)
    _git(group / "api", "checkout", "-q", "feat")
    wid = _open_item(cfg, group, "Other name")
    _checked(cfg, group, wid)
    _git(group / "api", "checkout", "-q", "main")

    def types(status: int, *typed: str) -> str:
        capsys.readouterr()
        assert harness_cli.main([*typed, *here]) == status, capsys.readouterr()
        return capsys.readouterr().out

    conflict = (
        "deployment_environment_conflict: the settings require api to be deployed in"
        " stage, and this command names other. Name stage (`--env stage`) or leave the"
        " option out."
    )
    asked = ("land", "feat", "--repo", "api", "--work", wid, "--apply", "--keep")
    # Nothing is applied under the wrong name.
    assert conflict in types(3, *asked, "--env", "other")
    assert _head(group) == line
    assert conflict in types(3, "work", "done", wid, "--env", "other")
    # Under the right one, and under none, the way on names the required environment.
    said = types(3, *asked, "--env", "Stage")
    assert _head(group) != line and " --env stage --flow" in said
    assert conflict.split(":")[0] not in said


def test_every_service_of_a_repository_that_must_be_deployed_has_to_run_its_commit(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    both = '[ui]\nfrontend_repo = "api"\nbackend_repo = "api"\n'
    _deployed_in_stage(group, more=both)
    commit = _head(group)
    wid = work.start_work(
        cfg, group, WRITER, title="Two services", offline=True, raw_files=TARGET, now=1
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    # One service runs the commit. What the other one runs is part of the answer.
    for at, backend, code in (
        (1001, "f" * 40, "deployment_revision_mismatch: deployed backend revision"),
        (1002, commit[:12], "deployment_revision_short: the deployed backend of api"),
        (1003, "", "deployment_revision_missing: no observed backend revision for api"),
        (1004, commit, ""),
    ):
        _attached(cfg, group, wid, commit, at, deployed_backend_sha=backend)
        decided = _decide(cfg, group, wid, at)
        assert decided["ok"] == (not code), decided["reasons"]
        assert code in " ".join(decided["reasons"])
        shown = decided["certification"]["basis"]["deployment"]["shown"]
        assert shown == (not code)


@pytest.mark.parametrize(
    "settings",
    [
        "",
        f'[ui]\nbase_url = "{APP}"\n',
        f'[land.environments.stage]\nbase_url = "{APP}"\n',
        f'[land.environments.stage]\nbase_url = "{APP}"\n'
        '[land.environments.stage.repos]\nweb = ["origin/main"]\n',
    ],
    ids=["nothing", "an address", "an environment", "lines of another repository"],
)
def test_a_repository_no_line_is_named_for_is_asked_nothing_whatever_is_checked_out(
    cfg: paths.HarnessPaths, group: Path, settings: str
) -> None:
    _second_member(group)
    _git(group / "web", "update-ref", "refs/remotes/origin/main", "HEAD")
    _settings(group, settings)
    # No remote, no branch that follows a line, and then no branch at all.
    for at in (1000, 1001):
        wid = work.start_work(
            cfg, group, WRITER, title="Plain", offline=True, raw_files=TARGET, now=at
        )["item"]["id"]
        closed = work.done_work(cfg, group, WRITER, work_id=wid, now=at)
        assert closed["ok"], closed["reasons"]
        assert "deployment" not in json.dumps(
            closed["decision"]["certification"]["reasons"]
        )
        _git(group / "api", "checkout", "-q", "--detach")


def test_a_landed_item_is_held_to_the_line_it_went_to_whatever_the_root_checks_out(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    api, stage = group / "api", "refs/remotes/origin/stage"
    # The line is known from the branch that is checked out, and from nothing else.
    _git(api, "remote", "add", "origin", str(group.parent / "no-such-remote"))
    _git(api, "update-ref", stage, "HEAD")
    _git(api, "branch", "-q", "--set-upstream-to=origin/stage", "main")
    asks = f'[land.environments.stage]\nbase_url = "{APP}"\n'
    asks += 'require_deployed_on = ["origin/stage"]\n'
    _settings(group, asks)
    _a_branch_to_land(group)
    _git(api, "checkout", "-q", "feat")
    wid = _open_item(cfg, group, "Landed on stage")
    _checked(cfg, group, wid)
    _git(api, "checkout", "-q", "main")

    def types(status: int, *typed: str) -> str:
        capsys.readouterr()
        assert harness_cli.main([*typed, *here]) == status, capsys.readouterr()
        return capsys.readouterr().out

    types(3, "land", "feat", "--repo", "api", "--work", wid, "--apply", "--keep")
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["status"] == "awaiting_deployment"
    assert item["landed_on"] == {"api": stage}
    # It is pushed, and then the root is on the same commit and on no branch.
    _git(api, "update-ref", stage, "main")
    _git(api, "checkout", "-q", "--detach")
    close = ("work", "land", wid, "--sha", _head(group))
    assert "  - deployment_unproven: api:" in types(3, *close)
    # The commit on the root is that one, so an item that is judged there goes there too.
    # Of a commit that nobody landed nothing says where it goes. That is no exemption.
    (api / "a").write_text("not landed")
    _git(api, "commit", "-qam", "not landed")
    other = work.start_work(
        cfg, group, WRITER, title="Elsewhere", offline=True, raw_files=TARGET
    )["item"]["id"]
    said = types(3, "work", "done", other)
    assert (
        "  - deployment_line_unknown: the settings require origin/stage to be deployed,"
        " and nothing says whether api lands there: its root checkout is on no branch"
        " that follows a line. Name its line in the settings, under `[parity.repos]`,"
        " or check its branch out."
    ) in said
    # Handed in it is all the same: a hand-in comes before that.
    types(0, "work", "submit", other, "--no-comment")
    _settings(group, asks + '[parity.repos]\napi = "origin/stage"\n')
    assert "  - deployment_unproven: api:" in types(3, "work", "done", other)
    # Settings that require nothing any more hold nobody to what was kept.
    _settings(group)
    types(0, *close)


def _follows(repo: Path, branch: str, line: str) -> str:
    """This branch of the repository follows this line, which stands where the root is. Returns the line."""
    if not _git(repo, "remote"):
        _git(repo, "remote", "add", "origin", str(repo.parent / "no-such-remote"))
    _git(repo, "update-ref", f"refs/remotes/origin/{line}", "HEAD")
    if not _git(repo, "branch", "--list", branch):
        _git(repo, "branch", "-q", branch)
    _git(repo, "branch", "-q", f"--set-upstream-to=origin/{line}", branch)
    return f"refs/remotes/origin/{line}"


def test_a_landing_that_was_cut_short_still_says_which_line_its_commit_went_to(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    api = group / "api"
    stage = _follows(api, "main", "stage")
    asks = f'[land.environments.stage]\nbase_url = "{APP}"\n'
    _settings(group, asks + 'require_deployed_on = ["origin/stage"]\n')
    _a_branch_to_land(group)
    _git(api, "checkout", "-q", "feat")
    wid = _open_item(cfg, group, "Cut short")
    _checked(cfg, group, wid)
    _git(api, "checkout", "-q", "main")

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    # The root moves, and whoever landed is stopped before anything is said on the item.
    made = land.land_branch(
        cfg,
        group,
        WRITER,
        "feat",
        repo_rel="api",
        apply=True,
        cleanup=False,
        work_id=wid,
    )
    assert made["applied"], made["reasons"]
    assert not item()["landed_on"] and item()["status"] != "awaiting_deployment"
    commit = _head(group)
    _git(api, "update-ref", stage, commit)
    # Then the root is put on a branch of another line, at the same commit.
    _follows(api, "dev", "dev")
    _git(api, "checkout", "-q", "dev")
    now = int(time.time())
    for decided in (
        _decide(cfg, group, wid, now),
        _decide(cfg, group, wid, now, landed={"api": commit}),
        _closed_on_screen(cfg, group, wid, commit),
    ):
        assert not decided["ok"], decided
        assert any(
            r.startswith("deployment_unproven: api:") for r in decided["reasons"]
        )
    # The same landing once more finds it landed, and the item waits for that line.
    capsys.readouterr()
    typed = ["land", "feat", "--repo", "api", "--work", wid, "--apply", "--keep"]
    assert harness_cli.main([*typed, *here]) == 3, capsys.readouterr()
    assert item()["status"] == "awaiting_deployment"
    assert item()["landed_on"] == {"api": stage}


def test_somebody_elses_landing_of_the_same_commit_does_not_say_where_an_item_went(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    dev, stage = (_follows(group / "api", "main", line) for line in ("dev", "stage"))
    asks = f'[land.environments.stage]\nbase_url = "{APP}"\n'
    _settings(group, asks + 'require_deployed_on = ["origin/stage"]\n')
    commit, now = _head(group), int(time.time())

    def lands(line: str, wid: str) -> None:
        _landing_row(cfg, group, commit, line, wid)

    def still_asked(wid: str) -> None:
        for decided in (
            _decide(cfg, group, wid, now),
            _decide(cfg, group, wid, now, landed={"api": commit}),
            _closed_on_screen(cfg, group, wid, commit),
        ):
            assert "deployment_unproven: api:" in " ".join(decided["reasons"])

    # It went to stage and waits there. Then the same commit is landed for another item.
    wid = _item_of(cfg, group, TARGET)
    _checked(cfg, group, wid)
    _review(cfg, group, TARGET, now)
    lands(stage, wid)
    work.await_deployment(
        cfg,
        group,
        WRITER,
        work_id=wid,
        landed_sha=commit,
        landed_repo="api",
        environment="stage",
    )
    lands(dev, "LOCAL-another")
    still_asked(wid)
    # The root has the commit, on a branch that follows stage.
    bare = work.start_work(
        cfg, group, WRITER, title="Bare", offline=True, raw_files=TARGET
    )["item"]["id"]
    still_asked(bare)
    # A commit that went to both lines is held to the one that has to be deployed.
    asked = ui_proof.deployments_asked(
        group, ["api"], purpose="inspect", landed_on={"api": [dev, stage]}
    )
    assert asked.lines == {"api": stage} and asked.environments == {"api": "stage"}


def _landing_row(
    cfg: paths.HarnessPaths,
    group: Path,
    commit: str,
    line: str,
    wid: str = "",
    *,
    applied: bool = True,
    source: str = "",
    root_branch: str = "",
) -> None:
    """What a landing of this commit writes down. Not applied: it was refused, or killed before it could say more."""
    with radar.open_db(cfg, group, write=True) as db:
        landings.remember(
            db,
            "api",
            landings.Landing(
                "feat",
                commit,
                source or commit,
                ["feat"],
                line=line,
                work_id=wid,
                applied=applied,
                root_branch=root_branch,
            ),
        )


@pytest.mark.parametrize(
    "case, required",
    [
        ("dev was tried, and stage has it", True),
        ("landed on dev, and since then on stage", True),
        ("landed on dev, and pushed to stage by hand", True),
        ("landed on stage, and was killed before it wrote that down", True),
        ("stage was tried, and only dev has it", False),
        ("stage was tried, and its branch never got it", False),
        ("landed on dev, and the root is on no branch", False),
        ("landed on dev, and the root has another branch without it", False),
    ],
)
def test_a_commit_is_held_to_every_line_that_really_has_it(
    cfg: paths.HarnessPaths, group: Path, case: str, required: bool
) -> None:
    api = group / "api"
    dev, stage = _follows(api, "main", "dev"), _follows(api, "other", "stage")
    asks = f'[land.environments.stage]\nbase_url = "{APP}"\n'
    _settings(group, asks + 'require_deployed_on = ["origin/stage"]\n')
    wid = _item_of(cfg, group, TARGET)
    commit = _head(group)
    # A branch that never had the item's commit, for the line that does not have it.
    empty = _git(api, "commit-tree", "HEAD^{tree}", "-m", "without it")

    def without(line: str, branch: str = "") -> None:
        _git(api, "update-ref", line, empty)
        if branch:
            _git(api, "branch", "-qf", branch, empty)

    if case == "dev was tried, and stage has it":
        without(dev)
        _landing_row(cfg, group, commit, dev, applied=False)
    elif case == "landed on dev, and since then on stage":
        without(stage)
        _landing_row(cfg, group, commit, dev, wid, source=empty)
        _landing_row(cfg, group, commit, stage)
    elif case == "landed on dev, and pushed to stage by hand":
        _landing_row(cfg, group, commit, dev, wid)
    elif case == "landed on stage, and was killed before it wrote that down":
        without(stage)
        _landing_row(cfg, group, commit, stage, applied=False, root_branch="other")
    elif case == "stage was tried, and its branch never got it":
        without(stage, "other")
        _landing_row(cfg, group, commit, stage, applied=False, root_branch="other")
    elif case == "stage was tried, and only dev has it":
        without(stage)
        _landing_row(cfg, group, commit, stage, applied=False)
    else:
        without(stage, "other")
        _landing_row(cfg, group, commit, dev, wid)
        end = ["--detach"] if "no branch" in case else ["other"]
        _git(api, "checkout", "-q", *end)
    _checked(cfg, group, wid)
    decided = _decide(cfg, group, wid, int(time.time()), landed={"api": commit})
    lines = [r for r in decided["reasons"] if "deployment" in r]
    assert [r.split(":")[0] for r in lines] == ["deployment_unproven"] * required
    # The landing that is about to happen counts as well, and says so before it does.
    before = _decide(
        cfg,
        group,
        wid,
        int(time.time()),
        landed={"api": commit},
        lands_on={"api": stage},
        before_deployment=True,
    )
    assert "deployment_pending" in json.dumps(before["certification"]["reasons"])


@pytest.mark.parametrize(
    "case",
    [
        "a landing made another commit of it on stage",
        "the item waits for stage",
        "the root is on stage",
    ],
)
def test_what_a_landing_made_of_a_commit_adds_its_line_and_takes_none_away(
    cfg: paths.HarnessPaths, group: Path, case: str
) -> None:
    api = group / "api"
    dev, stage = _follows(api, "main", "dev"), _follows(api, "other", "stage")
    asks = f'[land.environments.stage]\nbase_url = "{APP}"\n'
    _settings(group, asks + 'require_deployed_on = ["origin/stage"]\n')
    wid = _item_of(cfg, group, TARGET)
    commit = _head(group)
    # The commit that is judged is on no line that has to be deployed.
    made = _git(api, "commit-tree", "HEAD^{tree}", "-m", "what the landing made")
    _git(api, "update-ref", stage, made)
    _git(api, "branch", "-qf", "other", made)
    here = case == "a landing made another commit of it on stage"
    if not here:
        _git(api, "update-ref", dev, made)
        _git(api, "checkout", "-q", "--detach")
        _git(api, "branch", "-qf", "main", made)
    if case == "the item waits for stage":
        with work.open_db(cfg, group, write=True) as db:
            kept = json.dumps({"api": stage})
            db.execute("UPDATE work_items SET landed_on_json=?", (kept,))
    elif not here:
        _git(api, "checkout", "-q", "other")
    _landing_row(cfg, group, made, stage if here else dev, source=commit)
    _checked(cfg, group, wid)
    decided = _decide(cfg, group, wid, int(time.time()), landed={"api": commit})
    (said,) = [r for r in decided["reasons"] if "deployment" in r]
    assert said.startswith(
        "deployment_unproven: api: a deployment is required in stage"
    )
    # What runs there is the other commit, so that is the one to close by.
    way = f"origin/stage has what a landing made of it, {made}. Close the item by that one"
    assert (way in said) is here
    assert (f"--sha={made} --repo=api" in said) is here


def test_a_hand_in_says_which_deployment_its_commit_still_waits_for(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    _follows(api, "main", "dev")
    stage = _follows(api, "other", "stage")
    asks = f'[land.environments.stage]\nbase_url = "{APP}"\n'
    _settings(group, asks + 'require_deployed_on = ["origin/stage"]\n')
    wid = _item_of(cfg, group, TARGET)
    _checked(cfg, group, wid)

    def waits() -> str:
        handed = work.submit_work(
            cfg, group, WRITER, work_id=wid, raw_paths=TARGET, publish_comment=False
        )
        assert handed["ok"], handed
        return str(handed.get("deployment_pending", ""))

    # The root is on dev, which is deployed nowhere. The commit is on stage as well.
    assert "require api to be deployed in stage" in waits()
    empty = _git(api, "commit-tree", "HEAD^{tree}", "-m", "without it")
    _git(api, "update-ref", stage, empty)
    assert not waits()


def test_only_the_repository_that_was_landed_in_waits_for_its_deployment(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = tmp_path / "twins"
    commit = _twins(root)
    # Both have both lines, and each follows another one.
    for member, lines in (("api", ("dev", "stage")), ("docs", ("stage", "dev"))):
        for line in lines:
            _follows(root / member, "main", line)
    (root / ".harness.toml").write_text(
        "".join(
            f'[land.environments.{name}]\nbase_url = "{APP}/{name}"\n'
            f"[land.environments.{name}.repos]\n"
            f'api = ["origin/{line}"]\ndocs = ["origin/{line}"]\n'
            for name, line in (("stage", "stage"), ("test", "dev"))
        )
    )
    files = ["api/a.txt", "docs/a.txt"]
    wid = work.start_work(
        cfg, root, WRITER, title="Twins", offline=True, raw_files=files
    )["item"]["id"]
    work.await_deployment(
        cfg,
        root,
        WRITER,
        work_id=wid,
        landed_sha=commit,
        landed_repo="api",
        environment="stage",
    )
    item = work.get_contract_spec(cfg, root, WRITER, work_id=wid)["item"]
    assert item["landed_on"] == {"api": "refs/remotes/origin/stage"}


VERSION = f"{APP}/stage/version"


@pytest.mark.parametrize("required", [False, True], ids=["asked", "required"])
@pytest.mark.parametrize(
    "named, read, says",
    [
        (VERSION, VERSION, ""),
        (VERSION, f"{APP}/test/version", "deployment_source_mismatch"),
        (f"{VERSION};env=a", f"{VERSION};env=b", "deployment_source_mismatch"),
        (VERSION, "", "deployment_source_mismatch"),
        (VERSION, None, "deployment_source_unrecorded"),
        ("", "", ""),
        ("", VERSION, "deployment_source_unnamed"),
        ("", None, "deployment_source_unrecorded"),
    ],
    ids=["same", "other", "matrix", "pages", "old", "neither", "typed", "old_neither"],
)
def test_a_revision_counts_only_from_the_address_the_settings_name_for_it(
    cfg: paths.HarnessPaths,
    group: Path,
    named: str,
    read: str | None,
    says: str,
    required: bool,
) -> None:
    # Two deployments can have the application's address and differ in this one alone.
    address = f'version_url = "{named}"\n' if named else ""
    if required:
        _deployed_in_stage(group, repos=address)
    else:
        _settings(group, f'[ui]\nbase_url = "{APP}"\n{address}')
    wid = work.start_work(
        cfg, group, WRITER, title="Walked", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    reported = {"version_url": read} if read else {}
    walked = _attached(cfg, group, wid, _head(group), 1001, **reported)
    if read is None:
        # An older build has no place for it.
        with receipts.open_db(cfg, group, write=True) as db:
            db.execute("UPDATE walkthrough_receipts SET version_url = NULL")
    _evaluated(cfg, group, walked, 1002)
    decided = _decide(cfg, group, wid, 1003, require_walkthrough=True)
    lines = decided["reasons"] if required else _why(decided)
    if not says:
        assert _state(decided) == "certified", lines
        return
    assert _state(decided) == ("unverified" if required else "verified")
    (line,) = {one.removeprefix("AC-1: ") for one in lines if says in one}
    # What is missing is said by the setting's name, and never with an address.
    assert "://" not in line
    table = "[land.environments.stage]" if required else "[ui]"
    assert (f"{table}.version_url" in line) == (read is not None)


def test_a_walkthrough_of_another_environment_shows_no_required_deployment(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    """Two environments can have one address. Which of them was walked is said by its name."""
    test = f'[land.environments.test]\nbase_url = "{APP}"\n'
    _deployed_in_stage(group, more=test)
    commit = _head(group)
    wid = _open_item(cfg, group, "Walked", WALKED)
    _evaluated(
        cfg, group, _attached(cfg, group, wid, commit, 1000, environment="test"), 1001
    )
    # Nobody has to name the environment for that: the settings require it.
    for named in ("", "stage"):
        refused = _decide(cfg, group, wid, 1002, expected_environment=named)
        assert not refused["ok"]
        assert "got 'test', expected 'stage'" in "\n".join(refused["reasons"])
        (line,) = [r for r in refused["reasons"] if r.startswith("deployment_unproven")]
        assert f"`harness ui walkthrough --work {wid} --env stage --flow" in line
    _evaluated(cfg, group, _attached(cfg, group, wid, commit, 1003), 1004)
    shown = _decide(cfg, group, wid, 1005)
    assert _state(shown) == "certified"
    basis = shown["certification"]["basis"]["deployment"]
    assert basis["shown"] and basis["environment"] == "stage"


def test_an_item_waits_for_its_deployment_and_closes_once_that_is_shown(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    monkeypatch.setenv("CODEX_THREAD_ID", "writer-native")
    _deployed_in_stage(group)
    line = _a_branch_to_land(group)
    # It begins at the line, before the work on its file.
    wid = _open_item(cfg, group, "Deployed")
    _git(group / "api", "checkout", "-q", "feat")
    _checked(cfg, group, wid)

    def types(status: int, *typed: str) -> list[str]:
        capsys.readouterr()
        assert harness_cli.main([*typed]) == status, capsys.readouterr()
        return capsys.readouterr().out.splitlines()

    def stored() -> str:
        item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
        return str(item["status"])

    waits = (
        "deployment_pending: the settings require api to be deployed in stage, so this"
        " item closes once a walkthrough shows the commit being closed running there."
    )
    # Handing it in and landing it come before anything can be deployed.
    said = types(0, "work", "submit", wid, "--no-comment", *here)
    assert f"  - {waits}" in said and stored() == "submitted"
    # Closing it before it has landed is no way around that.
    refused = types(3, "work", "done", wid, *here)
    assert [x for x in refused if x.startswith("  - deployment_unproven: api:")]
    _git(group / "api", "checkout", "-q", "main")
    asked = ["land", "feat", "--repo", "api", "--work", wid, *here]
    ready = json.loads("\n".join(types(0, *asked, "--json")))
    judged = ready["completion_decision"]
    assert judged["ok"] and _state(judged) == "verified" and waits in _why(judged)
    assert judged["certification"]["basis"]["deployment"]["required"] == "at_the_close"
    said = types(3, *asked, "--apply")
    landed = _head(group)
    walk = shlex.join(["harness", "ui", "walkthrough", "--work", wid, *here])
    close = shlex.join(
        ["harness", "work", "land", wid, f"--sha={landed}", "--repo=api"]
        + ["--allow-cross-thread"]
    )
    assert landed != line and said[:4] == [
        f"APPLIED, do not re-apply: commit {landed} is on the root checkout of api.",
        f"Work {wid} is still open: {waits.split(': ', 1)[1]}",
        "Push what landed and have it deployed. Then walk it there:"
        f" `{walk} --env stage --flow <flow.json>`.",
        f"After that, close it: `{close}`.",
    ]
    # The landing is finished, and the item waits. The same landing again says both.
    again = f"ALREADY {said[0]}"
    assert types(3, *asked, "--apply")[:4] == [again, *said[1:4]]
    # Everything that lists open items lists it, with what it waits for.
    assert stored() == "awaiting_deployment"
    assert [
        x for x in types(0, "work", "status", *here) if wid in x and "awaiting" in x
    ]
    board = types(0, "radar", "units", "--json", *here)
    held = [
        row for unit in json.loads("\n".join(board))["units"] for row in unit["work"]
    ]
    assert {row["status"] for row in held if row["id"] == wid} == {
        "awaiting_deployment"
    }
    gaps = "\n".join(types(0, "work", "context", "--work", wid, *here))
    assert "deployment_unproven: api: a deployment is required in stage" in gaps
    _pushed(group / "api")
    # Both commands are ones the item takes now. The close is refused until the walk.
    asked_of: list[dict[str, Any]] = []

    def browser(*_given: Any, **named: Any) -> dict[str, Any]:
        asked_of.append(named)
        return {"ok": True, "receipt": None}

    flow = group.parent / "flow.json"
    flow.write_text("{}")
    with monkeypatch.context() as patch:
        patch.setattr(ui_proof, "capture_walkthrough_proof", browser)
        types(
            0, *shlex.split(said[2].split("`")[1].replace("<flow.json>", str(flow)))[1:]
        )
    assert [(x["work_id"], x["environment"]) for x in asked_of] == [(wid, "stage")]
    assert types(3, *shlex.split(close)[1:])[0] == f"work land ({wid}): BLOCKED"
    assert stored() == "awaiting_deployment"
    now = int(time.time())
    _evaluated(cfg, group, _walked(cfg, group, wid, landed, now), now)
    closed = types(0, *shlex.split(close)[1:])
    assert closed[0].startswith(f"work land ({wid}): OK [CERTIFIED]")
    assert (
        "  - deployment_shown: the walkthrough it rests on saw this running: api at"
        f" {landed[:12]}."
    ) in closed
    # Closed is closed: another try of the landing does not make it wait again.
    assert types(0, *asked, "--apply")[:2] == [
        again,
        "Its work item is closed already (landed).",
    ]
    assert stored() == "landed"


def test_an_item_deployed_with_a_later_commit_closes_at_that_commit(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _deployed_in_stage(group)
    wid = _open_item(cfg, group, "Landed first")
    _checked(cfg, group, wid)
    mine = _landed(group)
    # Another commit lands before the deployment, and that is the one that runs.
    (group / "api/common.py").write_text("def test_local():\n    assert not False\n")
    _git(group / "api", "commit", "-qam", "somebody's, after it")
    _pushed(group / "api")
    deployed, now = _head(group), int(time.time())
    _evaluated(cfg, group, _walked(cfg, group, wid, deployed, now), now)
    # It holds the item's commit. That does not show the item's tree running.
    refused = _decide(cfg, group, wid, now, subject=mine)
    assert not refused["ok"]
    assert refused["reasons"][0].endswith(
        "If a later commit runs there, close the item by that one."
    )
    # At the deployed commit its tests have to have run too.
    untested = _decide(cfg, group, wid, now)
    assert not untested["ok"] and not [
        r for r in untested["reasons"] if "deployment_" in r
    ]
    _checked(cfg, group, wid)
    closed = work.land_work(cfg, group, WRITER, work_id=wid, landed_sha=deployed)
    assert closed["ok"] and _state(closed["decision"]) == "certified"


def test_an_item_that_waits_for_its_deployment_can_be_closed_with_a_reason(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _deployed_in_stage(group)
    wid = _by_hand(cfg, group, TARGET, int(time.time()))
    # An item that changes no more than a text waits like any other.
    assert harness_cli.main(["work", "done", wid, *here]) == 3
    given = ["--unverified-close", "--reason", "nothing of it is deployed"]
    capsys.readouterr()
    assert harness_cli.main(["work", "done", wid, *given, *here]) == 0
    said = capsys.readouterr().out
    assert f"work done ({wid}): OK [CLOSED-UNVERIFIED]" in said
    assert "  - deployment_unproven: api:" in said


def test_a_closed_item_is_not_opened_again_by_a_landing_that_waits_for_its_deployment(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    def rows() -> list[tuple[Any, ...]]:
        """The item, what happened to it and who acted on it, as stored."""
        with work.open_db(cfg, group) as db:
            return [
                tuple(row)
                for table in ("work_items", "work_events", "work_producers")
                for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]

    wid = _proved(cfg, group, 1000)
    assert work.done_work(
        cfg, group, WRITER, work_id=wid, release_resources=False, now=1001
    )["ok"]
    closed = rows()
    with pytest.raises(HarnessError) as refused:
        work.await_deployment(
            cfg,
            group,
            LEAD,
            work_id=wid,
            landed_sha=_head(group),
            landed_repo="api",
            environment="stage",
            now=1002,
        )
    assert refused.value.code == "work_item_closed"
    assert refused.value.detail["status"] == "done"
    assert rows() == closed


# What the settings ask of an item in two repositories, and what a walkthrough that saw
# only the first one's commit is then worth.
ROLES = f'[ui]\nbase_url = "{APP}"\nfrontend_repo = "api"\nbackend_repo = "web"\n'
ONLY = "[land.environments.stage.repos]\n"
ASKED = {
    "both": (ROLES, f'{ONLY}api = ["origin/main"]\nweb = ["origin/main"]\n', ""),
    "one is never deployed": (
        "",
        f'{ONLY}api = ["origin/main"]\nweb = []\n',
        "certified",
    ),
    "nothing is said of one": (ROLES, f'{ONLY}api = ["origin/main"]\n', "verified"),
    "each in its own": (
        ROLES,
        f'{ONLY}api = ["origin/main"]\n[land.environments.live]\n'
        'base_url = "https://live.example.org"\n[land.environments.live.repos]\n'
        'web = ["origin/main"]\n',
        "",
    ),
}


@pytest.mark.parametrize("case", ASKED)
def test_a_deployment_is_asked_of_the_repositories_the_settings_name(
    cfg: paths.HarnessPaths, group: Path, case: str
) -> None:
    _second_member(group)
    more, repos, worth = ASKED[case]
    _deployed_in_stage(group, more=more, repos=repos)
    wid = work.start_work(
        cfg, group, WRITER, title="Both", offline=True, raw_files=BOTH, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    api, web = _head(group), _head(group, "web")
    _evaluated(cfg, group, _attached(cfg, group, wid, api, 1001), 1002)
    decided = _decide(cfg, group, wid, 1003)
    assert decided["ok"] == bool(worth), decided["reasons"]
    said = [*decided["reasons"], *_why(decided)]
    if worth:
        assert _state(decided) == worth, said
    if case == "one is never deployed":
        assert not [text for text in said if "web" in text]
    if case == "nothing is said of one":
        assert _why(decided) == [
            "deployment_not_shown: deployment_revision_missing: no observed backend"
            " revision for web. For a separate API, list its trusted origin in"
            " [land.environments.stage].allowed_origins. Run the walkthrough against a"
            " deployment that reports the revision it runs."
        ]
    if case == "both":
        assert [r for r in said if "revision_missing: no observed backend" in r]
        # One walkthrough that saw both commits running shows both.
        both = _attached(cfg, group, wid, api, 1004, deployed_backend_sha=web)
        _evaluated(cfg, group, both, 1005)
        assert _state(_decide(cfg, group, wid, 1006)) == "certified"
    if case == "each in its own":
        assert decided["reasons"][0] == (
            "deployment_in_two_environments: the repositories of this item have to be"
            " deployed in live and stage, and one walkthrough shows one of them. Make"
            " each repository's part an item of its own. To close the item as it is:"
            f" `harness work done {wid} --unverified-close --reason ...`."
        )
        # That is so before anything is applied, and it is said there.
        before = _decide(cfg, group, wid, 1004, before_deployment=True)
        assert before["reasons"] == decided["reasons"][:1]


def test_without_the_setting_only_publication_needs_the_line_at_close(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def asked(*_given: Any, **_named: Any) -> Any:
        raise AssertionError("nothing says that a line has to be deployed")

    # An environment that is only an address asks for nothing either.
    for more in ("", f'[land.environments.stage]\nbase_url = "{APP}"\n'):
        _settings(group, more)
        api = group / "api"
        _pushed(api)
        (api / "a.txt").write_text(f"change {len(more)}")
        wid = _by_hand(cfg, group, TARGET, 1000 + len(more))
        # Since the start of the item, so this is certainly its work.
        _git(api, "commit", "-qam", "local")
        with monkeypatch.context() as patch:
            # Which lines have the commit, and what each of them asks for.
            patch.setattr(parity, "refs_with", asked)
            patch.setattr(ui_proof, "deployment_environment", asked)
            assert _decide(cfg, group, wid, 2000)["ok"]
            assert _decide(cfg, group, wid, 2000, closing=True)["ok"]
        # The actual close also checks publication, independently of deployment.
        local = work.done_work(cfg, group, WRITER, work_id=wid, now=2001)
        assert not local["ok"]
        (issue,) = local["decision"]["parity"]["issues"]
        assert issue["code"] == "parity_ahead" and issue["repo"] == "api"
        _pushed(api)
        assert work.done_work(cfg, group, WRITER, work_id=wid, now=2002)["ok"]


def test_a_commit_from_before_the_start_is_named_and_does_not_hold_the_close(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    """It can be somebody else's, so nobody is stopped. Nobody said so, so nothing is certified."""
    api = group / "api"
    _pushed(api)
    (api / "a.txt").write_text("from before")
    _git(api, "commit", "-qam", "local")
    wid = _by_hand(cfg, group, TARGET, 1000)
    closed = work.done_work(cfg, group, WRITER, work_id=wid, now=2000)
    assert closed["ok"] and not closed["certified"]
    said = closed["decision"]["parity"]["warnings"]
    (named,) = [w for w in said if w["code"] == "parity_work_elsewhere"]
    assert named["repo"] == "api" and "'a.txt'" in named["message"]
    (lacks,) = [w for w in _why(closed["decision"]) if w.startswith("work_elsewhere")]
    assert f"not published are in main of api at commit {_head(group)[:12]}" in lacks
    # Once it is published, that is no reason any more.
    _pushed(api)
    closed = work.done_work(cfg, group, WRITER, work_id=wid, now=2001)
    assert closed["ok"] and "work_elsewhere" not in "".join(_why(closed["decision"]))


def test_the_environment_is_a_known_name_and_one_value(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _settings(
        group,
        '[land.environments.test]\nbase_url = "https://test.example.org"\n'
        '[land.environments.live]\nbase_url = "https://live.example.org"\n',
    )
    wid = _proved(cfg, group, 1000)

    def named(**flags: Any) -> str:
        decided = _decide(cfg, group, wid, 1010, **flags)
        return decided["certification"]["basis"]["deployment"]["environment"]

    assert named() == ""
    assert named(environment="test") == "test"
    # The older keyword is the same value under another name.
    assert named(expected_environment="live") == "live"
    assert named(environment="live", expected_environment="live") == "live"
    with pytest.raises(HarnessError) as unknown:
        named(environment="missing")
    assert unknown.value.code == "workspace_policy_invalid"
    assert unknown.value.detail["key"] == "land.environments.missing"
    with pytest.raises(HarnessError) as both:
        named(environment="test", expected_environment="live")
    assert both.value.code == "environment_conflict"
    assert both.value.detail == {"environment": "test", "expected_environment": "live"}


def test_a_caller_takes_certification_away_by_code_and_the_flag_follows(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    _review(cfg, group, TARGET, 1005)
    decided = _decide(cfg, group, wid, 1010)
    assert _state(decided) == "certified"
    # Nothing to take it away for: nothing changes.
    assert work.without_certification(decided, []) is decided
    assert _state(decided) == "certified"
    codes = ["publication_missing: api", "parity_enforcement_disabled"]
    assert work.without_certification(decided, codes) is decided
    assert _state(decided) == "verified" and _why(decided) == codes
    # A decision that already blocks stays unverified and keeps its own reason first.
    _review(cfg, group, TARGET, 1011, verdict="changes_requested")
    blocked = work.without_certification(_decide(cfg, group, wid, 1012), codes)
    assert _state(blocked) == "unverified"
    assert _why(blocked) == ["close_blocked: 1 reason blocks the close.", *codes]
    # A result that carries only the flag gets the state the flag can no longer claim.
    bare = work.without_certification({"ok": True, "certified_eligible": True}, codes)
    assert bare == {
        "ok": True,
        "certified_eligible": False,
        "certification": {"state": "verified", "reasons": codes, "basis": {}},
    }


def test_a_result_made_without_a_decision_carries_a_state_too(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # No item has ever been opened here: nothing to decide from.
    nothing = _decide(cfg, group, "", 1000)
    assert nothing["ok"] and _state(nothing) == "verified"
    assert _why(nothing)[0].startswith("no_machine_proof:")
    asked = _decide(cfg, group, "", 1000, require_proof=True)
    assert not asked["ok"] and _state(asked) == "unverified"
    assert _why(asked) == ["close_blocked: 1 reason blocks the close."]


@pytest.mark.parametrize("state", ["certified", "verified", "unverified"])
def test_the_close_prints_the_state_and_what_is_missing(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
) -> None:
    monkeypatch.chdir(group)
    monkeypatch.setenv("HOME", str(group.parent))
    monkeypatch.setenv("XDG_STATE_HOME", str(group.parent / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(group.parent / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    monkeypatch.setenv("CODEX_THREAD_ID", "writer-native")
    # Two items on the same file: one closed for a script, one for a person.
    caller = radar.current_actor()
    scripted = _proved(cfg, group, 1000, owner=caller)
    wid = _proved(cfg, group, 1001, owner=caller)
    extra: list[str] = ["--workspace", str(group)]
    rejected: dict[str, Any] = {}
    if state == "certified":
        _review(cfg, group, TARGET, 1005)
    if state == "unverified":
        rejected = _review(cfg, group, TARGET, 1005, verdict="changes_requested")
        assert harness_cli.main(["work", "done", wid, *extra]) == 3
        assert f"work done ({wid}): BLOCKED" in capsys.readouterr().out
        extra += ["--unverified-close", "--reason", "Superseded by the next item"]
    assert harness_cli.main(["work", "done", scripted, *extra, "--json"]) == 0
    told = json.loads(capsys.readouterr().out)
    assert told["decision"]["certification"]["state"] == state
    assert told["certified"] == (state == "certified")
    assert harness_cli.main(["work", "done", wid, *extra]) == 0
    said = capsys.readouterr().out.splitlines()
    released = "[released: claims=0, locks=0, migrations=0]"
    unchanged = f"  [warning] parity_item_unchanged: api has the same item files as at the start ({_head(group)})."
    if state == "certified":
        assert said == [
            f"work done ({wid}): OK [CERTIFIED]"
            f" evaluator_identity_source=self_declared {released}",
            unchanged,
            # A code review saw the code. It says nothing of what is deployed.
            "  - deployment_not_checked: this certifies the code. Whether it is deployed"
            " was not checked.",
        ]
    elif state == "verified":
        assert said == [
            f"work done ({wid}): OK [VERIFIED, not certified: evaluation_missing]"
            f" evaluator_identity_source=none {released}",
            unchanged,
            f"  - {_no_evaluation(wid)}",
        ]
    else:
        assert said == [
            f"work done ({wid}): OK [CLOSED-UNVERIFIED]"
            f" evaluator_identity_source=none {released}",
            # What stands against it is said, and not to close it once more.
            f"  - evaluation_rejected: code review {rejected['review_id']} on api was"
            " rejected by claudeAgent. It stands until that tree changes or a newer"
            " independent code review passes this item's files there. Ask for a code"
            f" review of its files: `harness consult --work-id {wid}`.",
            # What it was given and who asked is for the person at the screen only.
            f"    {rejected['review_id']} was given api/a.txt. Asked for by thread"
            " writer.",
        ]


def _review_columns(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("PRAGMA table_info(review_receipts)").fetchall()


def test_a_store_from_before_the_paths_were_recorded_is_read_and_then_upgraded_in_place(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    review = _review(cfg, group, TARGET, 1005)
    assert _state(_decide(cfg, group, wid, 1006)) == "certified"
    store = receipts.db_path(cfg, group)
    # The store as an older build left it: the same rows, without the column.
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("ALTER TABLE review_receipts DROP COLUMN targets_json")
        before = db.execute("SELECT * FROM review_receipts").fetchall()
    # A read never changes a store, and reads this one: the pass counts as a verdict
    # and certifies nothing.
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided)[0].startswith(
        f"evaluation_scope_unrecorded: code review {review['review_id']} passed"
    )
    with closing(sqlite3.connect(store)) as db:
        db.row_factory = sqlite3.Row
        assert "targets_json" not in [c["name"] for c in _review_columns(db)]
    # The first write adds the column at the end, empty, and rewrites no row.
    said = _review(cfg, group, TARGET, 1011)
    with closing(sqlite3.connect(store)) as db, db:
        db.row_factory = sqlite3.Row
        added = _review_columns(db)[-1]
        assert (added["name"], added["type"]) == ("targets_json", "TEXT")
        assert not added["notnull"] and added["dflt_value"] is None
        rows = db.execute("SELECT * FROM review_receipts ORDER BY rowid").fetchall()
        assert [tuple(r)[:-1] for r in rows[: len(before)]] == before
        assert [r["targets_json"] for r in rows] == [None, json.dumps(TARGET)]
        # An older build writes with its own list of columns and reads by name.
        db.execute(
            """INSERT INTO review_receipts(review_id, repo, tree_sha, targets_hash,
                 author_provider, reviewer_provider, reviewer_model, cross_provider,
                 verdict, summary, thread_id, created_at, author_thread,
                 reviewer_thread, reviewer_run_id, dispatch_id, authenticated)
               SELECT 'rev-older-build', repo, tree_sha, targets_hash, author_provider,
                 reviewer_provider, reviewer_model, 0, 'pass', '', thread_id,
                 created_at + 1, '', '', '', '', 0
               FROM review_receipts WHERE review_id = ?""",
            (said["review_id"],),
        )
        older = db.execute(
            "SELECT verdict, targets_json FROM review_receipts"
            " WHERE review_id = 'rev-older-build'"
        ).fetchone()
        assert tuple(older) == ("pass", None)
    certified = _decide(cfg, group, wid, 1012)
    assert _state(certified) == "certified"
    assert _evaluation(certified)["id"] == said["review_id"]


def test_the_missing_part_is_shown_before_the_close(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)

    def gaps() -> list[str]:
        pack = context_pack.build_work_context(
            cfg, group, WRITER, work_id=wid, now=1010
        )
        return pack["evidence"]["gaps"]

    assert (
        f"A close now would be verified, not certified: {_no_evaluation(wid)}" in gaps()
    )
    _review(cfg, group, TARGET, 1011)
    assert not [gap for gap in gaps() if "not certified" in gap]


@pytest.mark.parametrize(
    "given",
    [
        ["/etc/passwd"],
        ["../outside.txt"],
        ["api/../x"],
        ["./api/a.txt"],
        ["api/"],
        ["api/a.txt", ""],
    ],
)
def test_a_review_records_only_paths_in_the_form_the_workspace_keeps_them(
    cfg: paths.HarnessPaths, group: Path, given: list[str]
) -> None:
    fp = receipts.compute_tree_fingerprint(group, TARGET)
    with pytest.raises(HarnessError) as refused:
        receipts.save_review_receipt(
            cfg,
            group,
            EVALUATOR,
            fingerprint=fp,
            author_provider="codex",
            reviewer_provider="claudeAgent",
            targets=given,
            now=1000,
        )
    assert refused.value.code == "review_targets_invalid"
    with receipts.open_db(cfg, group) as db:
        assert db is None or not db.execute("SELECT 1 FROM review_receipts").fetchall()


def _assigned(
    cfg: paths.HarnessPaths, group: Path, tree: list[str], now: int
) -> tuple[receipts.TreeFingerprint, dict[str, Any]]:
    """An assignment to review the tree these paths make, and what its reviewer reports."""
    fp = receipts.compute_tree_fingerprint(group, tree)
    assignment = receipts.create_review_dispatch(
        cfg,
        group,
        WRITER,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        kind="review",
        author_provider="codex",
        target_provider="claudeAgent",
        target_model=MODEL,
        manifest_sha=receipts.review_manifest_sha(fp),
        now=now,
    )
    return fp, dict(
        fingerprint=fp,
        author_provider="",
        reviewer_provider="claudeAgent",
        reviewer_model=MODEL,
        reviewer_thread=EVALUATOR.thread_id,
        reviewer_run_id=f"run-{now}",
        dispatch_id=assignment["dispatch_id"],
        require_independent=True,
        now=now,
    )


@pytest.mark.parametrize(
    "tree, recorded",
    [
        # More than was reviewed: a file of another repository, and one of the same.
        (["api/a.txt"], ["api/a.txt", "web/b.txt"]),
        (["api/a.txt"], ["api/a.txt", "api/common.py"]),
        (["api/a.txt"], ["api"]),
        # Less than was reviewed, and something else altogether.
        (["api/a.txt", "api/common.py"], ["api/a.txt"]),
        (["api/a.txt"], ["api/common.py"]),
        (["api/a.txt"], []),
    ],
)
def test_a_review_records_only_the_paths_its_tree_was_made_from(
    cfg: paths.HarnessPaths, group: Path, tree: list[str], recorded: list[str]
) -> None:
    _second_member(group)
    _, report = _assigned(cfg, group, tree, 1000)
    with pytest.raises(HarnessError) as refused:
        receipts.save_review_receipt(cfg, group, EVALUATOR, targets=recorded, **report)
    assert refused.value.code == "review_targets_mismatch"
    with receipts.open_db(cfg, group) as db:
        assert db is not None
        assert not db.execute("SELECT 1 FROM review_receipts").fetchall()
    # The refusal used nothing up: the assignment is answered with its own paths.
    kept = receipts.save_review_receipt(cfg, group, EVALUATOR, targets=tree, **report)
    assert kept["authenticated"] and kept["targets"] == sorted(tree)


def test_the_same_files_named_another_way_are_the_same_paths(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # The tree was made from the folder; the report names each file in it.
    files = ["api/a", "api/a.txt", "api/common.py", "api/pytest.ini"]
    _, report = _assigned(cfg, group, ["api"], 1000)
    kept = receipts.save_review_receipt(
        cfg, group, EVALUATOR, targets=[*files, "api/a"], **report
    )
    assert kept["targets"] == files


def test_a_review_of_one_repository_does_not_certify_an_item_in_two(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    wid = _proved(cfg, group, 1000, files=BOTH)
    narrow = _proved(cfg, group, 1001)
    one = _review(cfg, group, TARGET, 1005)
    assert one["repo"] == "api"
    # It evaluates the item that lies in that repository alone.
    assert _state(_decide(cfg, group, narrow, 1006)) == "certified"
    # The item with a file in the other repository is asked about both trees together,
    live = _decide(cfg, group, wid, 1006)
    assert live["ok"] and _state(live) == "verified"
    assert _why(live) == [_no_evaluation(wid)]
    # and so it is when a landing asks with the one repository's commit.
    asked = _decide(cfg, group, wid, 1007, landed={"api": _head(group)})
    assert asked["ok"] and _state(asked) == "verified"
    assert _why(asked) == _why(live)


def test_a_review_of_both_repositories_certifies_an_item_in_two(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    wid = _proved(cfg, group, 1000, files=BOTH)
    whole = _review(cfg, group, BOTH, 1005)
    assert whole["repo"] == "api,web" and whole["targets"] == BOTH
    decided = _decide(cfg, group, wid, 1006)
    assert _state(decided) == "certified"
    assert _evaluation(decided)["id"] == whole["review_id"]
    assert sorted(decided["certification"]["basis"]["trees"]) == [
        "api",
        "api,web",
        "web",
    ]


def test_one_repositorys_review_cannot_be_recorded_as_covering_two(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    wid = _proved(cfg, group, 1000, files=BOTH)
    # The tree is the first repository's; the report claims the other's file too.
    _, report = _assigned(cfg, group, TARGET, 1005)
    with pytest.raises(HarnessError) as refused:
        receipts.save_review_receipt(cfg, group, EVALUATOR, targets=BOTH, **report)
    assert refused.value.code == "review_targets_mismatch"
    # So a landing that names the first repository's commit finds nothing that
    # evaluates the item, and closes it verified.
    head = _head(group)
    asked = _decide(cfg, group, wid, 1006, landed={"api": head})
    assert _state(asked) == "verified" and _evaluation(asked)["id"] == ""
    landed = work.land_work(
        cfg,
        group,
        WRITER,
        work_id=wid,
        landed_sha=head,
        release_resources=False,
        now=1007,
    )
    assert landed["ok"] and not landed["certified"]
    assert _state(landed["decision"]) == "verified"


def _damage(cfg: paths.HarnessPaths, group: Path, review_id: str, stored: str) -> None:
    with receipts.open_db(cfg, group, write=True) as db:
        assert db is not None
        db.execute(
            "UPDATE review_receipts SET targets_json = ? WHERE review_id = ?",
            (stored, review_id),
        )


UNREADABLE = [
    '{"api/a.txt": 1}',
    "not json",
    '["api/a.txt", ["api"]]',
    "7",
    '"api"',
]


@pytest.mark.parametrize("stored", UNREADABLE)
def test_a_stored_path_list_that_cannot_be_read_is_named_and_stops_nothing(
    cfg: paths.HarnessPaths, group: Path, stored: str
) -> None:
    wid = _proved(cfg, group, 1000)
    review = _review(cfg, group, TARGET, 1005)
    _damage(cfg, group, review["review_id"], stored)
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    read = receipts.tree_verdicts(
        cfg,
        group,
        {"api": tree.tree_sha},
        files=receipts.files_by_repository(group, TARGET),
    )
    assert read[("review", "api")].unreadable_id == review["review_id"]
    assert read[("review", "api")].evaluated_id == ""
    # The item still closes. The damaged review evaluates nothing, and is named.
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [
        f"evaluation_paths_unreadable: code review {review['review_id']} stores a"
        " path list that cannot be read, so it does not count as this item's"
        " evaluation." + _ask(wid)
    ]
    # A rejection on that tree is still found,
    rejected = _review(cfg, group, TARGET, 1011, verdict="fail")
    refused = _decide(cfg, group, wid, 1012)
    assert not refused["ok"]
    assert any(rejected["review_id"] in line for line in refused["reasons"])
    # and a readable review after it certifies with the damaged row still there.
    later = _review(cfg, group, TARGET, 1013)
    again = _decide(cfg, group, wid, 1014)
    assert _state(again) == "certified" and _why(again) == []
    assert _evaluation(again)["id"] == later["review_id"]


@pytest.mark.parametrize("stored", UNREADABLE)
def test_a_damaged_row_does_not_hide_an_older_review_that_covers(
    cfg: paths.HarnessPaths, group: Path, stored: str
) -> None:
    wid = _proved(cfg, group, 1000)
    good = _review(cfg, group, TARGET, 1005)
    newer = _review(cfg, group, TARGET, 1006)
    _damage(cfg, group, newer["review_id"], stored)
    decided = _decide(cfg, group, wid, 1010)
    assert _state(decided) == "certified" and _why(decided) == []
    assert _evaluation(decided)["id"] == good["review_id"]


@pytest.mark.parametrize("indexed", [True, False])
def test_a_damaged_row_older_than_the_review_that_covers_is_not_mentioned(
    cfg: paths.HarnessPaths, group: Path, indexed: bool
) -> None:
    wid = _proved(cfg, group, 1000)
    older = _review(cfg, group, TARGET, 1005)
    good = _review(cfg, group, TARGET, 1006)
    _damage(cfg, group, older["review_id"], "not json")
    if not indexed:
        # A store an older build wrote: the same statement scans every pass on the tree.
        with receipts.open_db(cfg, group, write=True) as db:
            assert db is not None
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
                " AND tbl_name='review_receipts' AND sql IS NOT NULL"
            ).fetchall():
                db.execute(f'DROP INDEX "{name}"')
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    read = receipts.tree_verdicts(
        cfg,
        group,
        {"api": tree.tree_sha},
        files=receipts.files_by_repository(group, TARGET),
    )
    assert read[("review", "api")].evaluated_id == good["review_id"]
    assert read[("review", "api")].unreadable_id == ""
    assert _state(_decide(cfg, group, wid, 1010)) == "certified"


def test_a_damaged_row_is_named_before_a_newer_review_that_does_not_cover(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    damaged = _review(cfg, group, TARGET, 1005)
    _review(cfg, group, ["api/common.py"], 1006)
    _damage(cfg, group, damaged["review_id"], "not json")
    # Nothing covers the item. The row that might have is the one to look at.
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [
        f"evaluation_paths_unreadable: code review {damaged['review_id']} stores a"
        " path list that cannot be read, so it does not count as this item's"
        " evaluation." + _ask(wid)
    ]


SIBLING = radar.Actor("sibling", "codex", True)
MIXED = radar.Actor("mixed", "antigravity", True)
GPT = "gpt-test-1"
WALKED = [
    {"code": "AC-1", "text": "The page shows the total", "proof_class": "walkthrough"}
]


def _sibling_review(
    cfg: paths.HarnessPaths,
    group: Path,
    given: list[str],
    now: int,
    verdict: str = "pass",
) -> dict[str, Any]:
    """A code review the lead assigns to another thread of the writer's own model family."""
    fp = receipts.compute_tree_fingerprint(group, given)
    assignment = receipts.create_review_dispatch(
        cfg,
        group,
        LEAD,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        kind="review",
        author_provider="claudeAgent",
        author_model=MODEL,
        target_provider="codex",
        target_model=GPT,
        manifest_sha=receipts.review_manifest_sha(fp),
        now=now,
    )
    return consult.record_review_outcome(
        cfg,
        group,
        SIBLING,
        raw_paths=given,
        reviewer_provider="codex",
        reviewer_model=GPT,
        reviewer_thread=SIBLING.thread_id,
        reviewer_run_id=f"run-{now}",
        dispatch_id=assignment["dispatch_id"],
        require_independent=True,
        verdict=verdict,
        now=now,
    )


def test_a_review_by_the_writers_own_model_family_evaluates_nothing(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    theirs = _proved(cfg, group, 1001, owner=LEAD)
    same = _sibling_review(cfg, group, TARGET, 1005)
    # For the lead that asked, it is an independent review, and it is recorded as one.
    assert same["authenticated"] and same["targets"] == TARGET
    lead_item = _decide(cfg, group, theirs, 1006, actor=LEAD)
    assert _state(lead_item) == "certified"
    assert _evaluation(lead_item)["id"] == same["review_id"]
    # For the item of a writer of the reviewer's own family it is nobody's evaluation.
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [_no_evaluation(wid)]
    # A reviewer of another family evaluates the writer's item.
    other = _review(cfg, group, TARGET, 1011)
    certified = _decide(cfg, group, wid, 1012)
    assert _state(certified) == "certified"
    assert _evaluation(certified)["id"] == other["review_id"]
    # And that one is of the lead's family: for the lead's item the older review still is.
    assert (
        _evaluation(_decide(cfg, group, theirs, 1013, actor=LEAD))["id"]
        == (same["review_id"])
    )


def test_a_pass_by_the_writers_own_model_family_clears_no_rejection_for_its_item(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    theirs = _proved(cfg, group, 1001, owner=LEAD)
    rejected = _sibling_review(cfg, group, TARGET, 1005, verdict="changes_requested")
    assert not _decide(cfg, group, wid, 1006)["ok"]
    assert not _decide(cfg, group, theirs, 1006, actor=LEAD)["ok"]
    _sibling_review(cfg, group, TARGET, 1007)
    # The pass clears the rejection for the lead's item, which it is independent of,
    assert _decide(cfg, group, theirs, 1008, actor=LEAD)["ok"]
    # and clears nothing for the item of a writer of its own family.
    blocked = _decide(cfg, group, wid, 1008)
    assert not blocked["ok"]
    assert [r for r in blocked["reasons"] if rejected["review_id"] in r]
    # A reviewer of another family clears it for the writer too.
    _review(cfg, group, TARGET, 1009)
    assert _decide(cfg, group, wid, 1010)["ok"]


def test_a_family_is_barred_by_owning_or_handing_in_and_not_by_writing_the_contract(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # A thread of the reviewer's family wrote the item's contract and did nothing else.
    wid = _proved(cfg, group, 1000, contract_by=LEAD)
    assert ("lead", "contract") in {
        (party["thread_id"], party["role"])
        for party in work.producer_history(cfg, group, wid, 1)
    }
    # Another thread of that family is independent of the item: its family is not barred.
    review = _review(cfg, group, TARGET, 1005)
    decided = _decide(cfg, group, wid, 1010)
    assert _state(decided) == "certified"
    assert _evaluation(decided)["id"] == review["review_id"]


THIRD = radar.Actor("third", "antigravity", True)
GEMINI = "gemini-test-1"


def test_an_owner_that_gave_the_item_up_is_still_one_of_its_parties(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # The lead starts the item. A writer of another family takes it over and does the work.
    work.start_work(
        cfg, group, LEAD, ticket_key="DEMO-1", offline=True, raw_files=TARGET, now=999
    )
    wid = _proved(cfg, group, 1000, ticket="DEMO-1")
    assert wid == "DEMO-1"
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["thread_id"] == WRITER.thread_id
    hands = {
        (party["thread_id"], party["role"])
        for party in work.producer_history(cfg, group, wid, 1)
    }
    assert {("lead", "owner"), ("writer", "owner")} <= hands
    # A reviewer of either owner's family is no independent judge of it,
    _review(cfg, group, TARGET, 1005)
    _sibling_review(cfg, group, TARGET, 1006)
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [_no_evaluation(wid)]
    # and neither clears a rejection for it.
    rejected = _review(cfg, group, TARGET, 1011, verdict="fail")
    _sibling_review(cfg, group, TARGET, 1012)
    _review(cfg, group, TARGET, 1013)
    blocked = _decide(cfg, group, wid, 1014)
    assert [r for r in blocked["reasons"] if rejected["review_id"] in r]
    # Only a third family is left to judge it.
    third = _review(
        cfg, group, TARGET, 1015, reviewer=THIRD, host="antigravity", model=GEMINI
    )
    certified = _decide(cfg, group, wid, 1016)
    assert _state(certified) == "certified"
    assert _evaluation(certified)["id"] == third["review_id"]


def _routed(
    cfg: paths.HarnessPaths, group: Path, wid: str = "", **more: Any
) -> dict[str, Any]:
    """What `harness consult api/a.txt` gives the writer, and what it says about the item."""
    packet = consult.build_consult_packet(
        cfg,
        group,
        WRITER,
        raw_paths=TARGET,
        author_provider="codex",
        author_model=GPT,
        work_id=wid,
        **more,
    )
    assert packet["ok"] and packet["dispatch_id"], packet
    said = packet["item_evaluation"]
    picked = receipts.resolve_model_families(
        packet["selection"]["reviewer_provider"],
        model=packet["selection"]["reviewer_model"],
    )
    # Never a reviewer of a family that was to be left out without saying so.
    if said["can_count"]:
        assert picked and picked.isdisjoint(said["excluded_families"])
        assert (said["code"], said["note"]) == ("", "")
    else:
        assert said["code"] and said["note"].startswith(
            f"This review will not count as the evaluation of work item {wid}: "
        )
    return packet


def _taken_over(cfg: paths.HarnessPaths, group: Path) -> str:
    """An item the lead started and a writer of another family took over and proved."""
    work.start_work(
        cfg, group, LEAD, ticket_key="DEMO-1", offline=True, raw_files=TARGET, now=999
    )
    return _proved(cfg, group, 1000, ticket="DEMO-1")


def test_a_review_is_routed_to_a_reviewer_whose_pass_can_evaluate_the_callers_item(
    cfg: paths.HarnessPaths, group: Path, review_catalog: Path
) -> None:
    assert review_catalog.is_dir()
    wid = _taken_over(cfg, group)
    # With no item in sight the writer's review goes to the first other family.
    assert consult.pick_reviewer_target(
        group, author_provider="codex", author_model=GPT
    )["reviewer_provider"] == ("claudeAgent")
    # For the item, a reviewer of the lead's family would evaluate nothing: the
    # router asks who produced the item and goes to a family outside all of them.
    packet = _routed(cfg, group, wid)
    assert packet["selection"]["target"]["providerInstanceId"] == "antigravity"
    assert packet["selection"]["reviewer_model"] == GEMINI
    assert packet["item_evaluation"] == {
        "work_id": wid,
        "can_count": True,
        "code": "",
        "excluded_families": ["anthropic", "openai"],
        "family_unknown": "",
        "note": "",
    }
    assert packet["dispatch"]["target_provider"] == "antigravity"
    # The item is found without being named, as the caller's open one.
    assert _routed(cfg, group)["item_evaluation"] == packet["item_evaluation"]
    # A second opinion evaluates no item and is routed as before.
    second = consult.build_consult_packet(
        cfg,
        group,
        WRITER,
        raw_paths=TARGET,
        author_provider="codex",
        author_model=GPT,
        work_id=wid,
        mode="second-opinion",
        topic="Is this the right shape?",
    )
    assert second["item_evaluation"] is None
    assert second["selection"]["reviewer_provider"] == "claudeAgent"


ONLY_TWO = (
    '[[review.allowed_models]]\nproviderInstanceId = "claudeAgent"\nline = "default"\n'
    '[[review.allowed_models]]\nproviderInstanceId = "codex"\nline = "default"\n'
)


def test_a_review_that_cannot_count_for_the_item_is_still_sent_and_says_so(
    cfg: paths.HarnessPaths,
    group: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert review_catalog.is_dir()
    wid = _taken_over(cfg, group)
    lead = "This review will not count as the evaluation of work item DEMO-1: "
    # The reviewer the caller asks for by name is of a family that produced the item.
    asked = _routed(cfg, group, wid, prefer_provider="claudeAgent")
    assert asked["selection"]["reviewer_provider"] == "claudeAgent"
    assert asked["item_evaluation"] == {
        "work_id": wid,
        "can_count": False,
        "code": "preferred_reviewer_in_producer_family",
        "excluded_families": ["anthropic", "openai"],
        "family_unknown": "",
        "note": lead + "the reviewer asked for with --prefer-provider is of a model"
        " family that produced the item (anthropic, openai). It is still a review of"
        " the code. Without --prefer-provider the router picks a reviewer whose pass"
        " can count.",
    }
    # A reviewer asked for by name that is outside those families is simply taken.
    assert _routed(cfg, group, wid, prefer_provider="antigravity")["item_evaluation"][
        "can_count"
    ]
    # The workspace allows no reviewer outside the families that produced the item.
    _settings(group, ONLY_TWO)
    none = _routed(cfg, group, wid)
    assert none["selection"]["reviewer_provider"] == "claudeAgent"
    assert none["item_evaluation"] == {
        "work_id": wid,
        "can_count": False,
        "code": "no_reviewer_outside_producer_families",
        "excluded_families": ["anthropic", "openai"],
        "family_unknown": "",
        "note": lead + "the item was produced by the anthropic and openai model"
        " families, and the workspace allows no reviewer outside them for these paths."
        " It is still a review of the code. To get one that counts, allow a reviewer"
        " of another family in `[[review.allowed_models]]`.",
    }
    # The command prints the line, and gives the same as data.
    monkeypatch.setenv("HOME", str(group.parent))
    monkeypatch.setenv("XDG_STATE_HOME", str(group.parent / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(group.parent / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    typed = ["consult", *TARGET, "--workspace", str(group), "--work-id", wid]
    typed += ["--author-provider", "codex", "--author-model", GPT]
    capsys.readouterr()
    assert harness_cli.main(typed) == 0
    assert (
        f"  [evaluation] {none['item_evaluation']['note']}" in capsys.readouterr().out
    )
    assert harness_cli.main([*typed, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["item_evaluation"]
    assert shown == none["item_evaluation"]


def test_a_review_for_an_item_whose_producers_family_is_unknown_says_nobody_can_count(
    cfg: paths.HarnessPaths, group: Path, review_catalog: Path
) -> None:
    assert review_catalog.is_dir()
    wid = _proved(cfg, group, 1000, owner=ROUTED)
    packet = _routed(cfg, group, wid)
    assert packet["item_evaluation"] == {
        "work_id": wid,
        "can_count": False,
        "code": "producer_family_unknown",
        "excluded_families": [],
        "family_unknown": "owner",
        "note": f"This review will not count as the evaluation of work item {wid}:"
        f" {UNKNOWN_OWNER}, so no review can be shown to be independent of that item."
        " It is still a review of the code.",
    }
    assert packet["selection"]["reviewer_provider"] == "claudeAgent"


def _answered(
    cfg: paths.HarnessPaths, group: Path, packet: dict[str, Any], given: list[str]
) -> None:
    """The reviewer the router picked passes the paths under the assignment, if there is one."""
    if not packet["dispatch_id"]:
        return
    picked = packet["selection"]
    host = str(picked["reviewer_provider"])
    reviewer = {
        "antigravity": THIRD,
        "claudeAgent": EVALUATOR,
        "codex": radar.Actor("another", "codex", True),
    }[host]
    recorded = consult.record_review_outcome(
        cfg,
        group,
        reviewer,
        raw_paths=given,
        reviewer_provider=host,
        reviewer_model=picked["reviewer_model"],
        reviewer_thread=reviewer.thread_id,
        reviewer_run_id="run-routed",
        dispatch_id=packet["dispatch_id"],
        require_independent=True,
        verdict="pass",
    )
    assert recorded["authenticated"]


# The item's files and the paths the review is given, where they are not one file.
PATHS: dict[str, tuple[list[str], list[str]]] = {
    "a folder with a file that says too much": (TARGET, ["api"]),
    "other paths": (TARGET, ["api/a"]),
    "a file of another repository too": (TARGET, BOTH),
    "a file in no repository too": (TARGET, [*TARGET, "notes.md"]),
    "a folder that holds an ignored file": (TARGET, ["api"]),
    "one file under two spellings": (TARGET, [*TARGET, "./api//a.txt"]),
    "an item in two repositories": (BOTH, BOTH),
    "an item in two repositories, one given": (BOTH, TARGET),
    "somebody else's file in one of two repositories": (BOTH, BOTH),
    "somebody else's files in two repositories": (BOTH, BOTH),
    "an item that names the folder": (["api"], ["api"]),
    "an old item with a file in no repository": (
        [*TARGET, "notes.md"],
        [*TARGET, "notes.md"],
    ),
}


@pytest.mark.parametrize(
    "case, code",
    [
        ("the item's files", ""),
        ("a folder with a file that says too much", "no_assignment"),
        ("other paths", "paths_do_not_cover_item"),
        ("screenshots", "screenshot_review"),
        ("a walkthrough is required", "walkthrough_required"),
        ("no files on the item", "item_names_no_files"),
        ("a closed item", "item_closed"),
        ("a caller with no model", "no_assignment"),
        ("a caller with no model that names it", ""),
        ("a caller of the only family left", "only_the_callers_family_is_left"),
        ("a caller of the only family allowed", "no_assignment"),
        ("a file of another repository too", ""),
        ("a file in no repository too", ""),
        ("a folder that holds an ignored file", "paths_reach_beyond_item"),
        ("somebody else's uncommitted file", "other_files_uncommitted"),
        ("somebody else's file in one of two repositories", "other_files_uncommitted"),
        (
            "somebody else's files in two repositories",
            "other_files_in_several_repositories",
        ),
        ("one file under two spellings", ""),
        ("an item in two repositories", ""),
        ("an item in two repositories, one given", "paths_do_not_cover_item"),
        ("an item that names the folder", ""),
        ("an old item with a file in no repository", "item_file_in_no_repository"),
    ],
)
def test_what_the_router_says_of_a_pass_is_what_the_close_makes_of_it(
    cfg: paths.HarnessPaths,
    group: Path,
    review_catalog: Path,
    case: str,
    code: str,
) -> None:
    assert review_catalog.is_dir()
    files, given = PATHS.get(case, (TARGET, TARGET))
    if "web/b.txt" in [*files, *given]:
        _second_member(group)
    if case == "a caller of the only family left":
        wid = _taken_over(cfg, group)
    elif files in (BOTH, ["api"]):
        wid = _proved(cfg, group, 1000, files=files)
    else:
        wid = _open_item(cfg, group, "Routed")
        _checked(cfg, group, wid)
    more = dict[str, Any]()
    actor, host, model = WRITER, "codex", GPT
    if case.startswith("a caller"):
        actor, host = MIXED, "antigravity"
        model = "" if case == "a caller with no model" else GEMINI
    if case == "a caller of the only family allowed":
        only = 'providerInstanceId = "antigravity"\nline = "default"\n'
        _settings(group, f"[[review.allowed_models]]\n{only}")
    if case == "a folder with a file that says too much":
        # An ignored file in it holds the shape of a token: the leak screen stops the brief.
        (group / "api/notes").write_text("gh" + "p_" + "aB3" * 12)
        with (group / "api/.git/info/exclude").open("a") as ignored:
            ignored.write("notes\n")
    elif given == ["api"]:
        # The link to this interpreter can say too much as well, by where it lies.
        (group / "api/.venv").unlink()
        if case == "a folder that holds an ignored file":
            (group / "api/kept.log").write_text("what a run left behind\n")
            with (group / "api/.git/info/exclude").open("a") as ignored:
                ignored.write("kept.log\n")
    elif case.startswith("somebody else's file"):
        (group / "web/note.txt").write_text("somebody else's note\n")
        if case == "somebody else's files in two repositories":
            _others_note(group)
    elif case == "somebody else's uncommitted file":
        _others_note(group)
    elif "notes.md" in given:
        (group / "notes.md").write_text("beside the repositories\n")
        if "notes.md" in files:
            # An item of today cannot be given such a file. An older build's could.
            with work.open_db(cfg, group, write=True) as db:
                db.execute(
                    "UPDATE work_items SET files_json = ? WHERE id = ?",
                    (json.dumps(files), wid),
                )
    elif case == "screenshots":
        more["force_visual"] = True
    elif case == "a walkthrough is required":
        _settings(group, "[ui]\nrequire_walkthrough = true\n")
    elif case == "no files on the item":
        with work.open_db(cfg, group, write=True) as db:
            db.execute("UPDATE work_items SET files_json = '[]' WHERE id = ?", (wid,))
    elif case == "a closed item":
        closed = work.done_work(
            cfg, group, WRITER, work_id=wid, release_resources=False
        )
        assert closed["ok"] and not closed["certified"]
    packet = consult.build_consult_packet(
        cfg,
        group,
        actor,
        raw_paths=given,
        author_provider=host,
        author_model=model,
        work_id=wid,
        **more,
    )
    said = packet["item_evaluation"]
    assert said["work_id"] == wid and said["code"] == code, said
    assert bool(said["note"]) == bool(code)
    # Never a reviewer of a family that produced the item: one outside is allowed.
    picked = receipts.resolve_model_families(
        packet["selection"]["reviewer_provider"],
        model=packet["selection"]["reviewer_model"],
    )
    outside = picked and picked.isdisjoint(said["excluded_families"])
    if code == "only_the_callers_family_is_left":
        # The item never costs the review its assignment.
        assert packet["dispatch_id"] and not outside
    else:
        assert outside
    # The reviewer passes it, the item is closed, or closed again: the close counts
    # the pass exactly where the router said that it can.
    _answered(cfg, group, packet, given)
    closed = work.done_work(cfg, group, WRITER, work_id=wid, release_resources=False)

    def landed(member: str) -> bool:
        """Whether a close by this repository's commit certifies the item."""
        return work.land_work(
            cfg,
            group,
            WRITER,
            work_id=wid,
            landed_sha=_head(group, member),
            release_resources=False,
        )["certified"]

    if code == "other_files_uncommitted":
        # It counts at the close by commit that the line names, and at no other.
        at, other = ("web", "api") if files == BOTH else ("api", "")
        assert f"a commit of {at}," in said["note"] and said["can_count"]
        assert not closed["certified"] and not (other and landed(other))
        assert landed(at)
        return
    # The router speaks of the pass. An item that names a folder has it counted and is
    # verified all the same, because no run is proof of a folder.
    counted = bool(_evaluation(closed["decision"])["id"])
    assert (counted if files == ["api"] else closed["certified"]) == said["can_count"]
    if code == "other_files_in_several_repositories":
        # One commit leaves the other repository as it lies. With one of them clean the
        # same pass counts, as the line says.
        assert not landed("api") and not landed("web")
        (group / "web/note.txt").unlink()
        assert landed("api")


def test_no_review_is_said_to_count_for_an_item_outside_every_repository(
    cfg: paths.HarnessPaths, tmp_path: Path, review_catalog: Path
) -> None:
    assert review_catalog.is_dir()
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("content")
    wid = _by_hand(cfg, plain, ["a.txt"], int(time.time()))
    packet = consult.build_consult_packet(
        cfg,
        plain,
        WRITER,
        raw_paths=["a.txt"],
        author_provider="codex",
        author_model=GPT,
        work_id=wid,
    )
    said = packet["item_evaluation"]
    assert packet["dispatch_id"] and not said["can_count"]
    assert said["code"] == "item_file_in_no_repository", said


@pytest.mark.parametrize(
    "asked", ["--visual", "--visual-receipt", "both", "a page of these files"]
)
def test_a_review_of_screenshots_is_routed_as_if_no_item_were_named(
    cfg: paths.HarnessPaths,
    group: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    asked: str,
) -> None:
    assert review_catalog.is_dir()
    # A codex thread owns the item, a claude thread took the pictures, and the workspace
    # allows no third family. The pictures can go to codex: they evaluate no item.
    _settings(group, ONLY_TWO)
    wid = _open_item(cfg, group, "A page")
    url = "http://127.0.0.1:4173"
    seen = receipts.save_visual_receipt(
        cfg,
        group,
        LEAD,
        fingerprint=receipts.compute_tree_fingerprint(group, TARGET),
        base_url=url,
        routes=["/"],
        captures=[
            {
                "route": "/",
                "viewport": "2x2",
                "requested_url": f"{url}/",
                "final_url": f"{url}/",
                "status_code": 200,
                "ok": True,
                "screenshots": [_picture(group)],
                "source": "browser",
            }
        ],
        ok=True,
    )["visual_id"]
    how: dict[str, Any] = {}
    if asked in ("--visual", "both"):
        how["force_visual"] = True
    if asked in ("--visual-receipt", "both"):
        how["visual_receipt_id"] = seen
    if asked == "a page of these files":
        # Nobody asks for pictures: the files make a page, and its capture is there.
        found: Any = ui_proof.analyze_ui_impact

        def with_a_page(*given: Any, **named: Any) -> dict[str, Any]:
            page = {"affected_routes": [{"route": "/", "dynamic": False}]}
            return {**found(*given, **named), **page}

        monkeypatch.setattr(ui_proof, "analyze_ui_impact", with_a_page)

    def packet(wid: str = "") -> dict[str, Any]:
        return consult.build_consult_packet(
            cfg,
            group,
            LEAD,
            raw_paths=TARGET,
            author_provider="claude",
            author_model=MODEL,
            work_id=wid,
            **how,
        )

    named = packet(wid)
    assert named["selection"]["target"] == packet()["selection"]["target"]
    assert named["selection"]["reviewer_provider"] == "codex"
    assert named["dispatch"]["kind"] == "visual"
    said = named["item_evaluation"]
    assert not said["can_count"]
    # Where nobody asked for pictures, what is said is why the reviewer is this one.
    assert said["code"] == (
        "only_the_callers_family_is_left" if not how else "screenshot_review"
    )
    # What the command prints for the reviewer records the verdict.
    recorded = receipts.record_visual_review(
        cfg,
        group,
        visual_id=seen,
        verdict="pass",
        reviewer_provider="codex",
        reviewer_model=named["selection"]["reviewer_model"],
        author_provider="claude",
        reviewer_thread="fresh",
        reviewer_run_id="run-pictures",
        caller_thread="fresh",
        caller_provider="codex",
        dispatch_id=named["dispatch_id"],
        summary="It looks right",
        require_independent=True,
    )
    assert recorded["review_verdict"] == "pass"


def test_a_review_with_several_open_items_is_for_the_one_its_paths_belong_to(
    cfg: paths.HarnessPaths, group: Path, review_catalog: Path
) -> None:
    assert review_catalog.is_dir()

    def asked(given: list[str], wid: str = "") -> dict[str, Any]:
        """The packet for these paths. Its brief and its statement are of one item."""
        packet = consult.build_consult_packet(
            cfg,
            group,
            WRITER,
            raw_paths=given,
            author_provider="codex",
            author_model=GPT,
            work_id=wid,
        )
        about = packet["item_evaluation"]["work_id"]
        contracts = re.findall(r"Immutable Work Contract \(`([^`]+)`", packet["brief"])
        in_hand = re.findall(r"Active Work Item: `([^`]+)`", packet["brief"])
        assert packet["dispatch_id"] and set(contracts) <= {about}
        assert in_hand == ([about] if about else [])
        return {**packet["item_evaluation"], "contracts": contracts, "packet": packet}

    # An older item two families produced, and the caller's newer one on another file.
    older = _taken_over(cfg, group)
    newer = _proved(cfg, group, 1010, files=["api/a"])
    # Not named: the paths say which. The reviewer is outside both of its families, and
    # the brief carries its contract and not the newest item's.
    said = asked(TARGET)
    assert (said["work_id"], said["contracts"]) == (older, [older])
    assert said["packet"]["selection"]["reviewer_provider"] == "antigravity"
    # The paths of both items, or of neither, do not tell. Nothing is claimed.
    both = ["api/a", "api/a.txt"]
    for given, how_many in ((both, "more than one"), (["api/common.py"], "none")):
        assert asked(given)["packet"]["item_evaluation"] == {
            "work_id": "",
            "can_count": False,
            "code": "item_unclear",
            "excluded_families": [],
            "family_unknown": "",
            "note": "This review is routed for no work item: the caller has 2 open"
            f" items, and the paths given belong to {how_many} of them. So the brief"
            " carries no item's contract, and nothing is said about whether a pass can"
            " count as an item's evaluation. Name the item: `--work-id <ID>`.",
        }
    # A part of one item's files, or a file in a folder it names, is that item's too.
    wide = work.start_work(
        cfg,
        group,
        WRITER,
        title="Wide",
        offline=True,
        raw_files=["api/b.txt", "api/web"],
    )["item"]["id"]
    work.start_work(cfg, group, WRITER, title="Also open", offline=True)
    for given in (["api/b.txt"], ["api/web/page.txt"]):
        said = asked(given)
        assert (said["work_id"], said["code"]) == (wide, "paths_do_not_cover_item")
    # Every file of one and a part of another: the one that is whole.
    assert asked([*TARGET, "api/b.txt"])["work_id"] == older
    # More open items than are read: which one is meant cannot be told from a part.
    for n in range(20):
        work.start_work(cfg, group, WRITER, title=f"Also open {n}", offline=True)
    many = asked(TARGET)
    assert (many["work_id"], many["code"]) == ("", "item_unclear")
    assert "has more open items than can be told apart here" in many["note"]
    # Named, it is that item, whatever the paths are.
    named = asked(both, newer)
    assert (named["work_id"], named["contracts"]) == (newer, [newer])
    assert named["can_count"]


@pytest.mark.parametrize("closed", ["before", "after"])
def test_a_close_while_a_review_is_asked_for_leaves_it_about_one_item(
    cfg: paths.HarnessPaths,
    group: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    closed: str,
) -> None:
    """The newest item is closed as the caller's open items are read, or right after.

    The caller's paths are the older item's. With the newest item read on its own, the
    first case took the closed one: the rest of the caller's items were only one.
    """
    assert review_catalog.is_dir()
    older = _proved(cfg, group, 1000)
    newest = _proved(cfg, group, 1010, files=["api/a"])
    read = work.open_items_for_thread
    seen: list[list[str]] = []

    def close_the_newest() -> None:
        with work.open_db(cfg, group, write=True) as conn:
            conn.execute(
                "UPDATE work_items SET status='closed_unverified' WHERE id=?", (newest,)
            )

    def reading(*args: Any) -> list[dict[str, Any]]:
        if closed == "before":
            close_the_newest()
        found = read(*args)
        seen.append([item["id"] for item in found])
        close_the_newest()
        return found

    monkeypatch.setattr(work, "open_items_for_thread", reading)
    packet = consult.build_consult_packet(
        cfg,
        group,
        WRITER,
        raw_paths=TARGET,
        author_provider="codex",
        author_model=GPT,
    )
    assert seen == [[older] if closed == "before" else [newest, older]]
    assert packet["item_evaluation"]["work_id"] == older
    assert re.findall(r"Active Work Item: `([^`]+)`", packet["brief"]) == [older]


def test_an_evaluation_without_paths_is_of_its_items_own_files(
    cfg: paths.HarnessPaths, group: Path, review_catalog: Path
) -> None:
    """What the caller holds, and what is newest, is another item's all the way through."""
    assert review_catalog.is_dir()
    _second_member(group)
    (group / "web/pages").mkdir()
    (group / "web/pages/one.txt").write_text("content")
    _git(group / "web", "add", "--", "pages/one.txt")
    _git(group / "web", "commit", "-qm", "a page")

    # One second apart, so that the last is the newest.
    seconds = itertools.count(int(time.time()) - 10)

    def item(title: str, given: list[str]) -> str:
        at = next(seconds)
        wid = work.start_work(
            cfg, group, WRITER, title=title, offline=True, raw_files=given, now=at
        )["item"]["id"]
        work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=at)
        return wid

    def walked(wid: str, given: list[str]) -> str:
        at = int(time.time())
        return _walked(cfg, group, wid, _head(group, "web"), at, given)[
            "walkthrough_id"
        ]

    def asked(mode: str = "evaluate", **named: Any) -> dict[str, Any]:
        """The packet, and that its brief is about one item or about none."""
        packet = consult.build_consult_packet(
            cfg,
            group,
            WRITER,
            mode=mode,
            author_provider="codex",
            author_model=GPT,
            **named,
        )
        about = {
            *re.findall(r"Immutable Work Contract \(`([^`]+)`", packet["brief"]),
            *re.findall(r"Active Work Item: `([^`]+)`", packet["brief"]),
        }
        assert packet["dispatch_id"] and len(about) < 2, about
        return {**packet, "about": "".join(about)}

    page = item("Page", ["web/b.txt"])
    folder = item("Folder", ["web/pages"])
    several = item("Several", BOTH)
    without = item("Names no file", [])
    newest = item("Newest", TARGET)
    # A start claims the item's files, so this is what the caller holds.
    held = [*BOTH, "web/pages"]
    alone = walked("", ["web/b.txt"])
    of_page = walked(page, ["web/b.txt"])
    # Named, with its walkthrough or without, or by its walkthrough alone.
    for named in (
        {"work_id": page, "walkthrough_receipt_id": of_page},
        {"work_id": page},
        {"walkthrough_receipt_id": of_page},
    ):
        packet = asked(**named)
        assert (packet["about"], packet["targets"]) == (page, ["web/b.txt"]), named
        assert packet["walkthrough_receipt_id"] == of_page
    # An item that names a folder, and one in two repositories, walked in one of them.
    for wid, given, walk in (
        (folder, ["web/pages"], ["web/pages/one.txt"]),
        (several, BOTH, ["web/b.txt"]),
    ):
        shown = walked(wid, walk)
        packet = asked(work_id=wid)
        assert (packet["about"], packet["targets"]) == (wid, given)
        assert packet["walkthrough_receipt_id"] == shown
    # With no item named it is the newest one, and what the caller holds of others is not
    # asked about. An item that names no file has only what the caller holds.
    of_newest = walked(newest, TARGET)
    packet = asked()
    assert (packet["about"], packet["targets"]) == (newest, TARGET)
    assert packet["walkthrough_receipt_id"] == of_newest
    of_none = walked(without, ["web/b.txt"])
    packet = asked(work_id=without)
    assert (packet["about"], packet["targets"]) == (without, held)
    assert packet["walkthrough_receipt_id"] == of_none
    # A walkthrough that is of no item is judged as that, whatever else is open.
    packet = asked(walkthrough_receipt_id=alone)
    assert (packet["about"], packet["targets"]) == ("", held)
    # A closed item is asked about like an open one.
    with work.open_db(cfg, group, write=True) as conn:
        conn.execute(
            "UPDATE work_items SET status='closed_unverified' WHERE id=?", (page,)
        )
    assert asked(work_id=page)["targets"] == ["web/b.txt"]
    # Paths that are typed still win, also where the walkthrough is then of other files.
    with pytest.raises(HarnessError, match="walkthrough_scope_mismatch"):
        asked(work_id=page, walkthrough_receipt_id=of_page, raw_paths=TARGET)
    # A code review of a named item is of its files too, so its pass can count.
    packet = asked("review", work_id=page)
    assert (packet["about"], packet["targets"]) == (page, ["web/b.txt"])
    assert packet["item_evaluation"]["can_count"]


def test_an_evaluation_is_asked_for_the_walkthrough_that_a_close_would_look_for(
    cfg: paths.HarnessPaths, group: Path, review_catalog: Path
) -> None:
    assert review_catalog.is_dir()
    now = int(time.time())
    wid, commit, earlier = _walked_item(cfg, group, now - 5)
    # Somebody else's file changes in the same repository, and the item is walked again.
    # A capture is of everything that lies there.
    (group / "api/a").write_text("somebody else's")
    latest = _walked(cfg, group, wid, commit, now, [*TARGET, "api/a"])

    def asked(**named: Any) -> str:
        packet = consult.build_consult_packet(
            cfg,
            group,
            WRITER,
            mode="evaluate",
            author_provider="codex",
            author_model=GPT,
            work_id=wid,
            **named,
        )
        assert packet["targets"] == TARGET
        return packet["walkthrough_receipt_id"]

    assert asked() == latest["walkthrough_id"]
    # The item's own paths, typed, ask for the same.
    assert asked(raw_paths=TARGET) == latest["walkthrough_id"]
    named = latest["walkthrough_id"]
    assert asked(walkthrough_receipt_id=named, raw_paths=TARGET) == named
    assert asked(walkthrough_receipt_id=named) == named
    with pytest.raises(HarnessError, match="walkthrough_scope_mismatch"):
        asked(walkthrough_receipt_id=earlier["walkthrough_id"])


def test_the_router_reads_the_items_producers_once_however_many_there_are(
    cfg: paths.HarnessPaths,
    group: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert review_catalog.is_dir()
    wid = _taken_over(cfg, group)
    connect = sqlite3.connect

    def measure() -> tuple[dict[str, Any], tuple[int, int, int]]:
        opened: list[int] = []
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            packet = _routed(cfg, group, wid)
        asked = [text for text in statements if "FROM work_producers" in text]
        return packet["item_evaluation"], (len(opened), len(statements), len(asked))

    one = measure()
    # A thousand more parties: threads that verified the item and never owned it.
    with work.open_db(cfg, group, write=True) as db:
        db.execute(
            """INSERT INTO work_producers(work_id,thread_id,provider,model,role)
               SELECT ?, 'verifier-' || n.value, 'codex', ?, 'verifier'
               FROM json_each(?) n""",
            (wid, GPT, json.dumps(list(range(1000)))),
        )
    many = measure()
    assert many == one and one[0]["can_count"]
    print("router connections, statements and party reads at 3 and 1,003:", one[1])


# A host that can run any vendor's models.
ROUTED = radar.Actor("routed", "acpRegistry_github_copilot", True)
UNKNOWN_OWNER = (
    "nothing recorded for this item's owner says which vendors' models it can have run"
    " on"
)
FRESH = (
    "start a fresh item from a thread on a recognised host, such as codex or claude."
)


@pytest.mark.parametrize("made_by", ["this build", "the installed build"])
def test_an_item_whose_owner_showed_no_model_is_judged_by_a_third_family(
    cfg: paths.HarnessPaths, group: Path, made_by: str
) -> None:
    # The owner is on a host that offers two vendors' models and saved none.
    wid = _proved(cfg, group, 1000, owner=MIXED)
    if made_by == "the installed build":
        _as_the_installed_build_left_it(cfg, group)
        # That build's runs are no proof any more. The owner makes a new one.
        _checked(cfg, group, wid, by=MIXED)
    rejected = _review(cfg, group, TARGET, 1005, verdict="fail")
    # It can have run on either of them, so neither family clears or evaluates anything.
    _review(cfg, group, TARGET, 1006)
    _review(cfg, group, TARGET, 1007, reviewer=THIRD, host="antigravity", model=GEMINI)
    held = _decide(cfg, group, wid, 1010, actor=MIXED)
    assert [r for r in held["reasons"] if rejected["review_id"] in r]
    assert _evaluation(held)["id"] == ""
    # A reviewer of a family that host does not offer does both.
    third = _sibling_review(cfg, group, TARGET, 1011)
    decided = _decide(cfg, group, wid, 1012, actor=MIXED)
    assert decided["ok"], decided["reasons"]
    assert _evaluation(decided)["id"] == third["review_id"]
    assert _state(decided) == "certified"


def test_an_item_whose_owners_family_cannot_be_known_is_evaluated_and_cleared_by_nobody(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000, owner=ROUTED)
    passed = _review(cfg, group, TARGET, 1005)
    assert passed["authenticated"]
    decided = _decide(cfg, group, wid, 1010, actor=ROUTED)
    assert decided["ok"] and _state(decided) == "verified"
    # The line names the producer and every way forward. Another review is not one.
    assert _why(decided) == [
        f"evaluation_family_unknown: {UNKNOWN_OWNER}, so no review can be shown to be"
        f" independent of this item. It closes as verified. To have the work certified, {FRESH}"
    ]
    assert "consult" not in _why(decided)[0]
    rejected = _review(cfg, group, TARGET, 1011, verdict="fail")
    _review(cfg, group, TARGET, 1012)
    _sibling_review(cfg, group, TARGET, 1013)
    blocked = _decide(cfg, group, wid, 1014, actor=ROUTED)
    assert not blocked["ok"]
    assert blocked["reasons"] == [
        f"evaluation_rejected: code review {rejected['review_id']} on api was rejected"
        f" by claudeAgent. No pass can clear it for this item: {UNKNOWN_OWNER}. It"
        f" stands until that tree changes. Or {FRESH} To close the item as it is: `harness work done"
        f" {wid} --unverified-close --reason ...`."
    ]
    # For an item whose owner is known the same passes count.
    known = _proved(cfg, group, 1015)
    assert _decide(cfg, group, known, 1016)["ok"]


# The steps of a tested run as the installed build writes them: no plan, no record of
# what the run read.
INSTALLED_STEPS = [
    {
        "name": "pytest-mapped",
        "repo": "api",
        "ok": True,
        "duration_ms": 1.0,
        "command": [".venv/bin/python", "-m", "pytest", "-q", "common.py"],
    }
]


def _as_the_installed_build_left_it(cfg: paths.HarnessPaths, group: Path) -> None:
    """Both stores in the shape the installed build writes them.

    The difference was taken from a store its own runtime made: these indexes,
    columns and this table are what it does not have. Its tested runs carry its own
    steps: a row with this build's steps and no plan is no older row, and no proof.
    """
    with closing(sqlite3.connect(receipts.db_path(cfg, group))) as db:
        db.execute(
            "UPDATE receipts SET steps_json = ? WHERE run_tests = 1",
            (json.dumps(INSTALLED_STEPS),),
        )
        db.commit()
    shapes = (
        (
            receipts.db_path(cfg, group),
            (
                "receipts_source_attempt",
                "review_verdicts",
                "visual_rejected",
                "visual_verdicts",
                "walkthrough_rejected",
                "walkthrough_scope",
                "walkthrough_verdicts",
            ),
            {
                "receipts": (
                    "unselected_importers",
                    "author_model",
                    "author_ids_json",
                    "proof_plan_json",
                    "trees_json",
                ),
                "review_dispatches": (
                    "issuer_thread",
                    "issuer_provider",
                    "issuer_model",
                    "evaluator_identity_source",
                    "issuer_ids_json",
                    "reviewer_ids_json",
                ),
                "review_receipts": ("targets_json",),
                "visual_receipts": (
                    "author_model",
                    "author_ids_json",
                    "host_model",
                    "host_model_at",
                ),
                "walkthrough_receipts": (
                    "host_model",
                    "host_model_at",
                    "evaluator_identity_source",
                    "author_model",
                    "author_ids_json",
                    "version_url",
                ),
            },
            (),
        ),
        (
            work.db_path(cfg, group),
            (
                "proof_attempts_latest",
                "proof_waivers_live",
                "work_events_lifecycle",
                "work_unattributed",
            ),
            {
                "work_events": ("producers_recorded",),
                "work_items": (
                    "scope_json",
                    "landed_on_json",
                    "judged_version",
                    "verify_start_digest",
                ),
            },
            ("work_producers",),
        ),
    )
    for path, indexes, columns, tables in shapes:
        with closing(sqlite3.connect(path)) as db:
            # First, because a rule can name a column that goes.
            receipts.take_rules_out(db, [*receipts.RULES, *work.RULES])
            for index in indexes:
                db.execute(f"DROP INDEX {index}")
            for table, names in columns.items():
                for name in names:
                    db.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
            for table in tables:
                db.execute(f"DROP TABLE {table}")
            db.commit()


@pytest.mark.parametrize("owner, known", [(WRITER, True), (ROUTED, False)])
def test_an_item_the_installed_build_made_is_judged_by_what_its_store_says(
    cfg: paths.HarnessPaths, group: Path, owner: radar.Actor, known: bool
) -> None:
    wid = _proved(cfg, group, 1000, owner=owner)
    _as_the_installed_build_left_it(cfg, group)
    # Nothing says who produced it but the item's own row: its owner and the host it ran on.
    rejected = _review(cfg, group, TARGET, 1005, verdict="fail")
    assert not _decide(cfg, group, wid, 1006, actor=owner)["ok"]
    passed = _review(cfg, group, TARGET, 1007)
    decided = _decide(cfg, group, wid, 1010, actor=owner)
    # Its run is of the older kind and no proof any more, whoever the owner is.
    [older] = [r for r in decided["reasons"] if r.startswith("AC-1: ")]
    assert "recorded before runs said" in older
    decided["reasons"].remove(older)
    if known:
        # A host of one vendor names the family: a reviewer of another clears and evaluates.
        assert decided["reasons"] == []
        assert _evaluation(decided) == {
            "kind": "review",
            "id": passed["review_id"],
            "identity_source": "self_declared",
        }
        # One of the owner's own family does neither.
        again = _sibling_review(cfg, group, TARGET, 1011, verdict="fail")
        _sibling_review(cfg, group, TARGET, 1012)
        blocked = _decide(cfg, group, wid, 1013, actor=owner)
        assert [r for r in blocked["reasons"] if again["review_id"] in r]
    else:
        # A host that routes to any vendor does not: nothing clears and nothing evaluates.
        assert [r for r in decided["reasons"] if rejected["review_id"] in r]
        assert all(UNKNOWN_OWNER in r for r in decided["reasons"])
        assert _evaluation(decided)["id"] == ""


def _walked_item(
    cfg: paths.HarnessPaths, group: Path, now: int, **reported: Any
) -> tuple[str, str, dict[str, Any]]:
    """An item whose one criterion is a walkthrough, walked against this commit's deployment."""
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    commit = _git(group / "api", "rev-parse", "HEAD")
    wid = work.start_work(
        cfg, group, WRITER, title="Walked", offline=True, raw_files=TARGET, now=now
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=now)
    return wid, commit, _attached(cfg, group, wid, commit, now + 1, **reported)


def _attached(
    cfg: paths.HarnessPaths,
    group: Path,
    wid: str,
    commit: str,
    now: int,
    **reported: Any,
) -> dict[str, Any]:
    walked = _walked(cfg, group, wid, commit, now, **reported)
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="walkthrough",
        evidence_ref=walked["walkthrough_id"],
        candidate_sha=walked["tree_sha"],
        deployed_frontend_sha=commit,
        environment=walked["environment"],
        ok=True,
        now=now,
    )
    return walked


def test_an_item_the_installed_build_made_keeps_its_owner_when_it_is_taken_over(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # The lead started and proved it on a build that kept no record of producers.
    wid = _proved(cfg, group, 1000, owner=LEAD, ticket="DEMO-1")
    _as_the_installed_build_left_it(cfg, group)
    # Nothing names the lead but the item's own row, and a takeover writes over that.
    work.start_work(cfg, group, WRITER, ticket_key="DEMO-1", offline=True, now=1001)
    hands = {
        (party["thread_id"], party["role"], party["provider"])
        for party in work.producer_history(cfg, group, wid, 1)
    }
    assert {("lead", "owner", "claude"), ("writer", "owner", "codex")} <= hands
    # A reviewer of the earlier owner's family is no independent judge of the item. Its
    # run is of the older kind, so it is verified once more.
    _checked(cfg, group, wid)
    _review(cfg, group, TARGET, 1005)
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [_no_evaluation(wid)]
    # The same owner starting it again writes nothing about an earlier one.
    work.start_work(cfg, group, WRITER, ticket_key="DEMO-1", offline=True, now=1011)
    again = [
        (party["thread_id"], party["role"])
        for party in work.producer_history(cfg, group, wid, 1)
        if party["role"] == "owner"
    ]
    assert sorted(again) == [("lead", "owner"), ("writer", "owner")]


RUNNER = radar.Actor("runner", "claude", True)


@pytest.mark.parametrize("then", ["hand_in", "verify"])
def test_a_reviewer_who_runs_the_checks_has_no_hand_in_the_item(
    cfg: paths.HarnessPaths, group: Path, then: str
) -> None:
    wid = _item_of(cfg, group, TARGET)
    _checked(cfg, group, wid)
    now = int(time.time())
    _review(cfg, group, TARGET, now)
    before = work.item_hands(cfg, group, wid)
    # `harness verify --work <ID> --no-cache`, to see for themselves. It is the newest run now.
    own = work.files_to_run(cfg, group, EVALUATOR, wid)
    seen = verify.verify_changed(
        cfg, group, EVALUATOR, own, use_cache=False, retry_flaky=False
    )
    assert seen["ok"] and not seen["cached"]
    if then == "hand_in":
        assert work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=TARGET)["ok"]
    else:
        checked = work.verify_work(cfg, group, WRITER, work_id=wid)
        assert checked["verify"]["cached"]
        assert checked["verify"]["receipt_id"] != seen["receipt_id"]
    assert work.item_hands(cfg, group, wid) == before
    assert _state(_decide(cfg, group, wid, now + 5)) == "certified"


def test_a_run_of_somebody_else_is_taken_where_the_items_own_does_not_count(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _item_of(cfg, group, TARGET)
    _checked(cfg, group, wid)
    verify.verify_changed(cfg, group, RUNNER, TARGET, use_cache=False)
    # The item's own run is followed by a failure, and that by the run of somebody else.
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE receipts SET ok=0 WHERE rowid=(SELECT MAX(rowid) FROM receipts)"
        )
    ran = verify.verify_changed(cfg, group, RUNNER, TARGET, use_cache=False)
    checked = work.verify_work(cfg, group, WRITER, work_id=wid)
    assert checked["verify"]["receipt_id"] == ran["receipt_id"]
    # The item rests on it now, so whoever made it is no judge of the item.
    assert "runner" in work.item_hands(cfg, group, wid)


def test_a_landing_that_only_looks_changes_nothing_on_the_item(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    (api / ".harness.toml").write_text(
        (group / ".harness.toml").read_text().replace("api/", "")
    )
    _git(api, "add", "--", ".harness.toml")
    _git(api, "commit", "-qm", "settings")
    _git(api, "remote", "add", "origin", str(group / "never"))
    _git(api, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(api, "branch", "-q", "--set-upstream-to=origin/main", "main")
    _git(api, "checkout", "-qb", "topic")
    (api / "a.txt").write_text("changed")
    _git(api, "commit", "-qam", "changed")
    wid = _item_of(cfg, api, ["a.txt"])
    _checked(cfg, api, wid)
    verify.verify_changed(cfg, api, EVALUATOR, ["a.txt"], use_cache=False)
    _git(api, "checkout", "-q", "main")

    def item() -> tuple[int, frozenset[str]]:
        spec = work.get_contract_spec(cfg, api, WRITER, work_id=wid)
        return spec["item"]["version"], work.item_hands(cfg, api, wid)

    before = item()
    looked = land.land_branch(
        cfg, api, LEAD, "topic", apply=False, run_tests=True, work_id=wid
    )
    assert looked["ok"], looked
    assert item() == before


@pytest.mark.parametrize("kind", ["receipt", "walkthrough"])
def test_whoever_made_evidence_on_an_older_build_has_a_hand_in_the_item(
    cfg: paths.HarnessPaths, group: Path, kind: str
) -> None:
    if kind == "receipt":
        wid = _open_item(cfg, group, "Older evidence")
        made = verify.verify_changed(
            cfg, group, RUNNER, TARGET, run_tests=False, use_cache=False
        )["receipt"]
        ref = made["receipt_id"]
    else:
        wid, _, made = _walked_item(cfg, group, 1000)
        ref = made["walkthrough_id"]
        with receipts.open_db(cfg, group, write=True) as db:
            db.execute(
                "UPDATE walkthrough_receipts SET author_thread='runner',"
                " thread_id='runner', author_provider='claude'"
            )
    # That build wrote the thread and the host, and neither its other IDs nor a model.
    _as_the_installed_build_left_it(cfg, group)
    record = (
        receipts.get_receipt(cfg, group, ref)
        if kind == "receipt"
        else receipts.latest_walkthrough_receipt(cfg, group, walkthrough_id=ref)
    )
    assert record is not None and record["author_model"] is None
    assert record["author_ids"] == [] and record["thread_id"] == "runner"
    # Nothing on the item names the one who made it until the evidence is used for it.
    assert "runner" not in work.item_hands(cfg, group, wid)
    for _ in range(2):
        work.note_evidence_producer(cfg, group, wid, record)
    noted = [
        tuple(party)[:4]
        for party in work.producer_history(cfg, group, wid, 1)
        if party["role"] == "verifier"
    ]
    assert noted == [("runner", "verifier", "claude", "")]
    with pytest.raises(HarnessError) as refused:
        work.grant_waiver(
            cfg, group, RUNNER, work_id=wid, criterion_code="AC-1", reason="Seen it"
        )
    assert refused.value.detail["caller_was"] == "recorded_on_this_item"
    assert refused.value.detail["caller_roles"] == "verifier"


def test_a_pass_reads_the_same_everywhere_once_the_host_forgets_the_captures_run(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def host_shows(model: str) -> None:
        run = t3_runs.ModelAt("antigravity", model, "executed") if model else None

        def models_at(asked: list[tuple[str, float]]) -> dict[Any, Any]:
            return dict.fromkeys(asked, run)

        monkeypatch.setattr(t3_runs, "models_at", models_at)

    commit = _head(group)
    wid = _proved(cfg, group, 1000)
    host_shows(GEMINI)
    # The item is walked twice on the two-vendor host: rejected first, passed after that.
    for now, verdict in ((1010, "fail"), (1020, "pass")):
        walked = _walked(cfg, group, wid, commit, now, by=MIXED)
        _evaluated(cfg, group, walked, now + 1, verdict)

    def lets_through() -> tuple[bool, bool, bool]:
        """The decision, the walkthrough check of an item, and the one without an item."""
        where: dict[str, Any] = dict(repo_key="api", tree_sha=walked["tree_sha"])
        return (
            _decide(cfg, group, wid, 1040)["ok"],
            ui_proof.evaluate_walkthrough_gate(cfg, group, **where, work_id=wid)["ok"],
            ui_proof.evaluate_walkthrough_gate(cfg, group, **where)["ok"],
        )

    assert lets_through() == (True, True, True)
    host_shows("")
    assert lets_through() == (True, True, True)
    # A newer capture without a verdict changes nothing about the one that was judged.
    _walked(cfg, group, wid, commit, 1030, by=MIXED)
    assert lets_through() == (True, True, True)


def _barred(cfg: paths.HarnessPaths, group: Path, wid: str) -> set[str]:
    """The model families that cannot judge the item. Its producers are all known."""
    producers = work.item_producers(cfg, group, wid)
    assert producers is not None and not producers.unknown
    return set(producers.families)


@pytest.mark.parametrize("made_by", ["this build", "the installed build"])
def test_an_owner_that_moves_to_another_host_is_known_by_both(
    cfg: paths.HarnessPaths, group: Path, made_by: str
) -> None:
    wid = _proved(cfg, group, 1000, ticket="DEMO-1")
    if made_by == "the installed build":
        _as_the_installed_build_left_it(cfg, group)
    # The same thread takes its item up again on another host, and once more there.
    moved = radar.Actor(WRITER.thread_id, "claude", True)
    for now in (1001, 1002):
        work.start_work(cfg, group, moved, ticket_key="DEMO-1", offline=True, now=now)
        assert _barred(cfg, group, wid) == {"openai", "anthropic"}
    # It still owns the item, under either host.
    for owner in (moved, WRITER):
        assert _decide(cfg, group, wid, 1003, actor=owner)["work_id"] == wid
    # A reviewer of the first host's family is no independent judge of the item.
    _sibling_review(cfg, group, TARGET, 1005)
    assert _evaluation(_decide(cfg, group, wid, 1006))["id"] == ""


def test_a_host_an_older_build_wrote_on_the_items_row_counts_beside_the_recorded_one(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _proved(cfg, group, 1000)
    assert _barred(cfg, group, wid) == {"openai"}
    # An older build takes the item up again on another host. It writes that row alone.
    with work.open_db(cfg, group, write=True) as db:
        db.execute("UPDATE work_items SET provider='claude' WHERE id=?", (wid,))
    assert _barred(cfg, group, wid) == {"openai", "anthropic"}


@pytest.mark.parametrize("blank", ["", "  ", "\t", "\n", " \t\r\n "])
def test_a_stored_owner_that_is_only_blank_space_is_no_owner_to_keep(
    cfg: paths.HarnessPaths, group: Path, blank: str
) -> None:
    wid = _proved(cfg, group, 1000, owner=LEAD, ticket="DEMO-1")
    _as_the_installed_build_left_it(cfg, group)
    with closing(sqlite3.connect(work.db_path(cfg, group))) as db:
        db.execute("UPDATE work_items SET thread_id = ? WHERE id = ?", (blank, wid))
        db.commit()
    work.start_work(cfg, group, WRITER, ticket_key="DEMO-1", offline=True, now=1001)
    owners = [
        party["thread_id"]
        for party in work.producer_history(cfg, group, wid, 1)
        if party["role"] == "owner"
    ]
    # Nobody is named by blank space: the takeover keeps no owner that was never one.
    assert owners == [WRITER.thread_id]


def test_an_item_walked_and_passed_on_the_installed_build_still_closes(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid, _, walked = _walked_item(cfg, group, 1000)
    _evaluated(cfg, group, walked, 1002)
    # On the build that made it the item closes certified.
    assert (
        _state(
            _decide(
                cfg,
                group,
                wid,
                1003,
                require_walkthrough=True,
            )
        )
        == "certified"
    )
    _as_the_installed_build_left_it(cfg, group)
    # Read as that build left it: the walkthrough still proves its criterion. The pass
    # it carries was given before a reviewer's identity was recorded, so it is nobody's
    # evaluation, and the item closes verified.
    decided = _decide(cfg, group, wid, 1010)
    assert decided["ok"], decided["reasons"]
    assert decided["satisfied_count"] == 1 and _state(decided) == "verified"
    assert _why(decided) == [_no_evaluation(wid)]
    said = [*decided["reasons"], *_why(decided)]
    assert not [r for r in said if "missing." in r or "fresh item" in r]
    closed = work.done_work(cfg, group, WRITER, work_id=wid, now=1011)
    assert closed["ok"] and closed["status"] == "done" and not closed["certified"]
    assert _state(closed["decision"]) == "verified"


def test_an_old_items_way_to_certified_is_a_new_walkthrough_and_its_evaluation(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid, commit, old = _walked_item(cfg, group, 1000)
    _evaluated(cfg, group, old, 1002)
    _as_the_installed_build_left_it(cfg, group)
    required: dict[str, Any] = dict(require_evaluator=True)
    # With the evaluator required the old pass is refused, and the line names the way:
    # once for the criterion that rests on the walkthrough and once for the gate.
    refused = _decide(cfg, group, wid, 1010, **required)
    assert not refused["ok"]
    line = (
        f"evaluation_not_counted: walkthrough {old['walkthrough_id']} was passed"
        " before a reviewer's identity was recorded, so its pass does not count."
        f" Capture a new walkthrough of this item (`harness ui walkthrough --work {wid}"
        " --url <url> --flow <flow.json>`) and ask for its evaluation (`harness consult --mode"
        f" evaluate --work-id {wid} --walkthrough-receipt <its id>`)."
    )
    assert refused["reasons"] == [f"AC-1: {line}", line]
    # Walked to the end on this old item: a new walkthrough, attached, and its evaluation.
    new = _attached(cfg, group, wid, commit, 1020)
    unjudged = _decide(cfg, group, wid, 1021, **required)
    assert not unjudged["ok"]
    _evaluated(cfg, group, new, 1022)
    certified = _decide(cfg, group, wid, 1023, **required)
    assert certified["ok"], certified["reasons"]
    assert _state(certified) == "certified" and _why(certified) == []
    assert _evaluation(certified) == {
        "kind": "walkthrough",
        "id": new["walkthrough_id"],
        "identity_source": "self_declared",
    }


def _head(group: Path, member: str = "api") -> str:
    return _git(group / member, "rev-parse", "HEAD")


def test_a_close_that_requires_a_walkthrough_reads_each_repositorys_commit_itself(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid, commit, _ = _walked_item(cfg, group, 1000)
    # Nobody passes a commit. The close reads which commit the item's repository is on.
    decided = _decide(cfg, group, wid, 1005, require_walkthrough=True)
    assert decided["ok"], decided["reasons"]
    deployment = decided["certification"]["basis"]["deployment"]
    assert deployment["matches"]["frontend"]["landed_commit"] == commit
    # Nobody has evaluated the walkthrough: that is verified, not a refusal.
    assert _state(decided) == "verified"
    closed = work.done_work(
        cfg, group, WRITER, work_id=wid, require_walkthrough=True, now=1006
    )
    assert closed["ok"] and closed["status"] == "done"


def test_a_landing_that_requires_a_walkthrough_uses_the_commit_it_names(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid, commit, _ = _walked_item(cfg, group, 1000)
    landed = work.land_work(
        cfg,
        group,
        WRITER,
        work_id=wid,
        # Named the way a person types it: the close resolves it to the full ID.
        landed_sha=commit[:12],
        require_walkthrough=True,
        release_resources=False,
        now=1005,
    )
    assert landed["ok"], landed["reasons"]
    matches = landed["decision"]["certification"]["basis"]["deployment"]["matches"]
    assert matches["frontend"]["landed_commit"] == commit


def test_an_item_walked_on_the_installed_build_closes_where_a_walkthrough_is_required(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid, _, _ = _walked_item(cfg, group, 1000)
    _as_the_installed_build_left_it(cfg, group)
    closed = work.done_work(
        cfg, group, WRITER, work_id=wid, require_walkthrough=True, now=1010
    )
    assert closed["ok"], closed["reasons"]
    assert _state(closed["decision"]) == "verified"


def test_a_staged_change_that_the_file_no_longer_shows_is_still_uncommitted(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api, file = group / "api", group / "api/a.txt"
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    wid = work.start_work(
        cfg, group, WRITER, title="Staged", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    walked = _attached(cfg, group, wid, _head(group), 1001, environment="stage")
    _evaluated(cfg, group, walked, 1002)
    assert _state(_decide(cfg, group, wid, 1002, require_walkthrough=True)) == (
        "certified"
    )
    file.write_text("changed")
    _git(api, "add", "--", "a.txt")
    file.write_text("content")
    assert _git(api, "status", "--short") == "MM a.txt"
    # The files are those of the commit and the next commit is not: no commit names it.
    lies = work.close_subject(cfg, group, {"files": TARGET})
    assert lies.trees["api"] == receipts.git_tree_sha_for_commit(api)
    assert not lies.commits
    passed = _decide(cfg, group, wid, 1003, require_walkthrough=True)
    assert passed["ok"] and _state(passed) == "verified", passed["reasons"]
    assert "api has uncommitted changes" in _why(passed)[-1]
    _deployed_in_stage(group)
    refused = _decide(cfg, group, wid, 1004)
    assert "deployment_commit_missing: api has uncommitted" in refused["reasons"][0]
    # Closed by the commit that was walked, what is staged since does not matter.
    by_commit = work.close_subject(cfg, group, {"files": TARGET}, _head(group))
    decided = _decide(cfg, group, wid, 1005, subject=by_commit)
    assert decided["ok"], decided["reasons"]


def test_uncommitted_changes_have_no_commit_to_show_deployed_and_the_line_says_what_to_do(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(group.parent))
    monkeypatch.setenv("XDG_STATE_HOME", str(group.parent / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(group.parent / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    (group / "api/a.txt").write_text("changed")
    wid = work.start_work(
        cfg,
        group,
        radar.current_actor(),
        title="Uncommitted",
        offline=True,
        raw_files=TARGET,
        now=1000,
    )["item"]["id"]
    work.define_contract(
        cfg, group, radar.current_actor(), work_id=wid, criteria=WALKED, now=1000
    )
    # A walkthrough of the tree as it lies there, against the deployment of the old commit.
    _attached(cfg, group, wid, _head(group), 1001)
    # A required walkthrough is no required deployment. The close passes, and says
    # what keeps it from being certified.
    passed = _decide(cfg, group, wid, 1005, require_walkthrough=True)
    assert passed["ok"], passed["reasons"]
    assert _state(passed) == "verified"
    assert _why(passed)[-1] == (
        "deployment_not_shown: api has uncommitted changes, so no commit names the tree"
        " being closed. Commit the item's own files, run the walkthrough against a"
        " deployment of that commit, and close by it: `harness work land"
        f" {wid} --sha <commit> --require-walkthrough`."
    )
    # Where the settings require a deployment, the same checkout is refused.
    _deployed_in_stage(group)
    refused = _decide(cfg, group, wid, 1005)
    assert not refused["ok"]
    assert refused["reasons"][0] == (
        "deployment_commit_missing: api has uncommitted changes, so no commit names the"
        " tree being closed. Commit the item's own files, run the walkthrough against a"
        " deployment of that commit, and close by it: `harness work land"
        f" {wid} --sha <commit>`."
    )
    assert not [r for r in refused["reasons"] if "supply" in r]
    # The printed way out, run as printed: commit, walk that commit's deployment, close.
    _git(group / "api", "add", "--", "a.txt")
    _git(group / "api", "commit", "-qm", "change")
    commit = _head(group)
    _pushed(group / "api")
    # The command reads the clock itself, so this walkthrough is made now.
    _attached(cfg, group, wid, commit, int(time.time()))
    told = ["work", "land", wid, "--sha", commit, "--require-walkthrough"]
    assert harness_cli.main([*told, "--workspace", str(group), "--keep-resources"]) == 0
    assert f"work land ({wid}): OK [VERIFIED" in capsys.readouterr().out


def test_a_landing_judges_every_repository_the_item_touches(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    wid = _proved(cfg, group, 1000, files=BOTH)
    # A rejection stands on the other repository's tree.
    rejected = _review(cfg, group, ["web/b.txt"], 1005, verdict="fail")

    def landing(now: int) -> dict[str, Any]:
        return work.land_work(
            cfg,
            group,
            WRITER,
            work_id=wid,
            landed_sha=_head(group),
            release_resources=False,
            now=now,
        )

    blocked = landing(1010)
    assert not blocked["ok"]
    assert [r for r in blocked["reasons"] if rejected["review_id"] in r]
    _review(cfg, group, ["web/b.txt"], 1011)
    landed = landing(1012)
    assert landed["ok"], landed["reasons"]
    # The named commit's tree, the other repository's tree, and the item as a whole.
    assert sorted(landed["decision"]["certification"]["basis"]["trees"]) == [
        "api",
        "api,web",
        "web",
    ]


def test_the_other_repository_of_an_item_is_read_and_the_named_one_is_not(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    commit = _head(group)
    # Somebody's file appears in the repository the landing names. It names a commit there.
    (group / "api/note.txt").write_text("somebody else's note")
    named = work.close_subject(cfg, group, {"files": BOTH}, {"api": commit})
    assert named.commits == {"api": commit, "web": _head(group, "web")}
    assert named.trees["api"] == receipts.git_tree_sha_for_commit(group / "api", commit)
    assert named.repo == "api,web"
    # In the other repository the item is judged as it lies there: a change there counts,
    (group / "web/b.txt").write_text("changed")
    live = work.close_subject(cfg, group, {"files": BOTH}, {"api": commit})
    assert live.trees["web"] != named.trees["web"] and "web" not in live.commits
    # and a close without a landing reads both.
    both = work.close_subject(cfg, group, {"files": BOTH})
    assert both.commits == {} and both.trees["api"] != named.trees["api"]
    # Leaving nothing unread is the default, and it is what every caller had.
    assert receipts.workspace_live_repo_trees(group, BOTH) == (
        both.repo,
        both.tree_sha,
        both.trees,
    )
    assert receipts.workspace_live_repo_trees(group, BOTH, skip=()) == (
        receipts.workspace_live_repo_trees(group, BOTH)
    )
    assert receipts.workspace_live_repo_trees(group, BOTH, skip={"api"})[2] == {
        "web": both.trees["web"]
    }


def test_a_landing_by_branch_that_requires_a_walkthrough_names_the_branchs_commit(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    api = group / "api"
    _git(api, "checkout", "-q", "-b", "feat")
    (api / "a.txt").write_text("feature")
    _git(api, "commit", "-qam", "feature")
    tip = _head(group)
    # The landing reads the clock itself, so this walkthrough is made now.
    now = int(time.time())
    wid = work.start_work(
        cfg, group, WRITER, title="Branch", offline=True, raw_files=TARGET, now=now
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=now)
    # Walked while the branch is checked out: its tree, and the deployment of its commit.
    _attached(cfg, group, wid, tip, now)
    _git(api, "checkout", "-q", "main")
    result = land.land_branch(
        cfg,
        group,
        WRITER,
        "feat",
        into_ref="main",
        repo_rel="api",
        work_id=wid,
        require_walkthrough=True,
    )
    assert result["walkthrough_proof"]["ok"], result["walkthrough_proof"]["reasons"]
    assert not [r for r in result["reasons"] if "deployment_" in r], result["reasons"]
    assert result["verdict"] != "BLOCKED", result["reasons"]


def test_a_landing_for_an_item_shows_a_review_by_its_own_producers_for_what_it_is(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    _git(api, "checkout", "-q", "-b", "feat")
    (api / "a.txt").write_text("feature")
    _git(api, "commit", "-qam", "feature")
    wid = _proved(cfg, group, int(time.time()), ticket="DEMO-1")
    # Another thread of the owner's model family passes the branch's tree.
    passed = _sibling_review(cfg, group, TARGET, int(time.time()))
    _git(api, "checkout", "-q", "main")

    def shown(work_id: str) -> tuple[bool, list[str]]:
        result = land.land_branch(
            cfg,
            group,
            WRITER,
            "feat",
            into_ref="main",
            repo_rel="api",
            work_id=work_id,
        )
        seen = result["review_receipt"]
        assert seen["review_id"] == passed["review_id"]
        about = [w for w in result["warnings"] if passed["review_id"] in w]
        return seen["cross_provider"], about

    # Landed for nobody's item it is an independent review of the code.
    assert shown("") == (True, [])
    said = (
        f"Review {passed['review_id']} cannot be shown to be independent of this work"
        " (self_review_rejected): request a new review via `harness consult`."
    )
    for named in (wid, "DEMO-1"):
        assert shown(named) == (False, [said])


@pytest.mark.parametrize("commit", ["HEAD", "another"])
def test_the_commit_that_names_the_tree_binds_only_a_deployment_the_settings_require(
    cfg: paths.HarnessPaths, group: Path, commit: str
) -> None:
    wid, deployed, _ = _walked_item(cfg, group, 1000, environment="stage")
    # One with the same tree, which nobody deployed and no line has.
    other = _git(group / "api", "commit-tree", "HEAD^{tree}", "-m", "another")
    named = {"api": deployed if commit == "HEAD" else other}
    tree = receipts.git_tree_sha_for_commit(group / "api")
    judged = _landed(group, named["api"])
    # The settings require a deployment: it is one of the commit that names the tree.
    settings = (group / ".harness.toml").read_text()
    _deployed_in_stage(group)
    by_tree = _decide(cfg, group, wid, 1005, subject=judged)
    assert by_tree["ok"] == (commit == "HEAD"), by_tree["reasons"]
    assert bool(by_tree["deployment_matches"]) == (commit == "HEAD")
    (group / ".harness.toml").write_text(settings)
    # The caller requires a walkthrough and no deployment: the same commit refuses
    # nothing. It decides only what the close is worth.
    walked = _decide(cfg, group, wid, 1005, subject=judged, require_walkthrough=True)
    assert walked["ok"], walked["reasons"]
    assert not [r for r in walked["reasons"] if "deployment_" in r]
    assert bool([r for r in _why(walked) if r.startswith("deployment_not_shown")]) == (
        commit != "HEAD"
    )
    # The gate a landing asks: where a deployment is required it refuses a walkthrough
    # of another commit's. Elsewhere it refuses nothing and says the fact.
    gate: dict[str, Any] = dict(
        repo_key="api", tree_sha=tree or "", work_id=wid, require_walkthrough=True
    )
    told = ui_proof.evaluate_walkthrough_gate(
        cfg, group, tree_commits=named, now=1005, **gate
    )
    bound = ui_proof.evaluate_walkthrough_gate(
        cfg, group, tree_commits=named, require_deployed=["api"], now=1005, **gate
    )
    assert told["ok"] and not told["reasons"]
    assert bound["ok"] == (commit == "HEAD")
    assert bool(told["deployment"]["not_shown"]) == (commit != "HEAD")
    assert bool(told["deployment"]["matches"]) == (commit == "HEAD")


def test_a_rejection_that_stands_gains_no_deployment_line_where_none_is_required(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid, _, _ = _walked_item(cfg, group, 1000)
    # A newer walkthrough, of another commit's deployment, is rejected by the evaluator.
    other = _attached(cfg, group, wid, "f" * 40, 1005)
    _evaluated(cfg, group, other, 1006, verdict="fail")
    tree = receipts.git_tree_sha_for_commit(group / "api")
    gate: dict[str, Any] = dict(repo_key="api", tree_sha=tree or "", work_id=wid)
    plain = ui_proof.evaluate_walkthrough_gate(cfg, group, now=1010, **gate)
    told = ui_proof.evaluate_walkthrough_gate(
        cfg, group, tree_commits={"api": _head(group)}, now=1010, **gate
    )
    # Nobody requires a walkthrough: the rejection blocks, and that is all it says.
    assert not plain["ok"] and not plain["required"]
    assert told == plain
    assert not [r for r in told["reasons"] if "deployment_" in r], told["reasons"]
    # Where one is required, the same rejection comes with the deployment's mismatch.
    bound = ui_proof.evaluate_walkthrough_gate(
        cfg,
        group,
        tree_commits={"api": _head(group)},
        require_deployed=["api"],
        now=1010,
        **gate,
    )
    assert [r for r in bound["reasons"] if "deployment_" in r]


@pytest.mark.parametrize("by_commit", [False, True])
def test_a_close_that_requires_no_walkthrough_binds_no_deployment(
    cfg: paths.HarnessPaths, group: Path, by_commit: bool
) -> None:
    wid = work.start_work(
        cfg, group, WRITER, title="Walked", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    # Walked on a developer's machine: no application address is set, and what it
    # ran against is not this commit's deployment.
    _attached(cfg, group, wid, "f" * 40, 1001)
    closed = work.land_work(
        cfg,
        group,
        WRITER,
        work_id=wid,
        landed_sha=_head(group) if by_commit else "",
        target_status="landed" if by_commit else "done",
        release_resources=False,
        now=1005,
    )
    # The close knows its commit either way. Nobody asked for a deployment.
    assert closed["ok"], closed["reasons"]
    assert closed["decision"]["certification"]["basis"]["deployment"] == {
        "required": "not_asked",
        "environment": "",
        "matches": {},
        "shown": False,
    }


def test_a_landing_by_branch_that_requires_no_walkthrough_binds_no_deployment(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    _git(api, "checkout", "-q", "-b", "feat")
    (api / "a.txt").write_text("feature")
    _git(api, "commit", "-qam", "feature")
    now = int(time.time())
    wid = work.start_work(
        cfg, group, WRITER, title="Branch", offline=True, raw_files=TARGET, now=now
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=now)
    # Walked on a developer's machine: no application address is set, and what it
    # ran against is not this commit's deployment.
    _attached(cfg, group, wid, "f" * 40, now)
    _git(api, "checkout", "-q", "main")
    result = land.land_branch(
        cfg, group, WRITER, "feat", into_ref="main", repo_rel="api", work_id=wid
    )
    # The walkthrough proves its criterion on that tree, as it did before a landing
    # knew its commit. Nobody asked for a deployment, so none is looked for.
    decided = result["completion_decision"]
    assert decided["ok"], decided["reasons"]
    assert not [r for r in result["reasons"] if "deployment_" in r], result["reasons"]


def test_a_folder_that_is_no_repository_has_no_commit_and_the_line_says_so(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("content")
    wid = _by_hand(cfg, plain, ["a.txt"], 1000)
    # A walkthrough that is only required asks for no deployment.
    walk_only = _decide(cfg, plain, wid, 1005, require_walkthrough=True)
    assert not [r for r in walk_only["reasons"] if "deployment_" in r]
    # Settings that require one say of no repository here where it has to be. A reader
    # goes on, and no close passes them over.
    (plain / ".harness.toml").write_text(
        f'[land.environments.stage]\nbase_url = "{APP}"\n'
        'require_deployed_on = ["origin/main"]\n'
    )
    assert _decide(cfg, plain, wid, 1005)["ok"]
    with pytest.raises(HarnessError) as unscoped:
        work.done_work(cfg, plain, WRITER, work_id=wid, now=1005)
    assert unscoped.value.detail["reason"] == "missing_repository_scope"
    (plain / ".harness.toml").unlink()
    # No tree shows a change there: the entry made by hand still counts after one, and a
    # code review of the file certifies nothing.
    (plain / "a.txt").write_text("changed since")
    _review(cfg, plain, ["a.txt"], 1006)
    kept = _decide(cfg, plain, wid, 1007)
    assert kept["ok"] and _state(kept) == "verified"
    # What a run recorded there is for no tree the item could be closed at.
    fp = receipts.compute_tree_fingerprint(plain, ["a.txt"])
    assert work.close_subject(cfg, plain, {"files": ["a.txt"]}).other_tree(
        {"repo": fp.repo, "tree_sha": fp.tree_sha}
    )
    # The printed way out, run as printed.
    told = ["work", "done", wid, "--unverified-close", "--reason", "nothing deployed"]
    here = ["--require-walkthrough", "--workspace", str(plain), "--keep-resources"]
    assert harness_cli.main([*told, *here]) == 0
    assert f"work done ({wid}): OK [CLOSED-UNVERIFIED]" in capsys.readouterr().out


def _twins(root: Path) -> str:
    """Two repositories whose first commits are the same bytes, and so the same commit ID."""
    for member in ("api", "docs"):
        repo = root / member
        repo.mkdir(parents=True)
        _git(repo, "init", "-q", "-b", "main")
        (repo / "a.txt").write_text("content")
        _git(repo, "add", "--", "a.txt")
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-qm", "base"],
            check=True,
            capture_output=True,
            timeout=60,
            env={
                "PATH": "/usr/bin:/bin:/usr/local/bin",
                "HOME": str(root.parent),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.test",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.test",
                "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
                "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
            },
        )
    commit = _head(root, "docs")
    assert commit == _head(root, "api")
    return commit


def _a_branch_to_land(group: Path) -> str:
    """A branch `feat` of the first repository, one commit ahead of its line. Returns the line's commit."""
    api = group / "api"
    _git(api, "checkout", "-q", "-b", "feat")
    (api / "a.txt").write_text("changed on the branch")
    _git(api, "commit", "-qam", "change")
    _git(api, "checkout", "-q", "main")
    return _head(group)


def test_a_landing_is_refused_before_it_applies_where_its_commit_cannot_close_the_item(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    line = _a_branch_to_land(group)
    # The item's files lie in the other repository only.
    wid = work.start_work(
        cfg, group, WRITER, title="Elsewhere", offline=True, raw_files=["web/b.txt"]
    )["item"]["id"]
    result = land.land_branch(
        cfg,
        group,
        WRITER,
        "feat",
        into_ref="main",
        repo_rel="api",
        work_id=wid,
        apply=True,
    )
    assert result["verdict"] == "BLOCKED" and not result["applied"]
    # Nothing was applied: the line is where it was.
    assert _head(group) == line
    assert result["reasons"] == [
        "landing_repository_unrelated: this item's files lie in web, and the commit"
        " being judged is of api, so it cannot close the item. Land it without"
        f" `--work {wid}`, or record the files it changes on the item first: `harness"
        f" work verify {wid} --files <paths>`."
    ]
    # An item with a file in each repository, and one that names no files, are judged
    # as before: this is no reason for either.
    for files in (BOTH, []):
        other = work.start_work(
            cfg, group, LEAD, title=f"Other {len(files)}", offline=True, raw_files=files
        )["item"]["id"]
        asked = land.land_branch(
            cfg, group, LEAD, "feat", into_ref="main", repo_rel="api", work_id=other
        )
        assert not [r for r in asked["reasons"] if "landing_repository" in r]


@pytest.mark.parametrize(
    "stored",
    [
        ["old_api/a.txt", "web/b.txt"],
        ["a.txt", "web/b.txt"],
        ["api/later", "web/b.txt"],
        [".", "web/b.txt"],
    ],
    ids=["a renamed repository", "a bare path", "an empty folder", "the whole folder"],
)
def test_a_landing_is_not_refused_where_a_path_of_the_item_cannot_be_placed(
    cfg: paths.HarnessPaths, group: Path, stored: list[str]
) -> None:
    _second_member(group)
    _a_branch_to_land(group)
    (group / "api/later").mkdir()
    wid = work.start_work(cfg, group, WRITER, title="Older", offline=True)["item"]["id"]
    with work.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE work_items SET files_json = ? WHERE id = ?",
            (json.dumps(stored), wid),
        )
    # One path lies in the other repository. Where the first one lies is not known, or
    # it is the one being landed: nothing says that this commit cannot close the item.
    asked = land.land_branch(
        cfg, group, WRITER, "feat", into_ref="main", repo_rel="api", work_id=wid
    )
    assert not [r for r in asked["reasons"] if "landing_repository" in r]
    assert asked["verdict"] == "READY", asked["reasons"]


def test_a_landing_that_replaces_a_link_by_a_file_is_not_refused(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    # The item names the file. On the line it is a link into the other repository, and
    # the branch makes it a file again.
    wid = work.start_work(
        cfg, group, WRITER, title="No more link", offline=True, raw_files=TARGET
    )["item"]["id"]
    api, path = group / "api", group / "api/a.txt"
    path.unlink()
    path.symlink_to("../web/b.txt")
    _git(api, "commit", "-qm", "a link", "--", "a.txt")
    _git(api, "checkout", "-qb", "feat")
    path.unlink()
    path.write_text("content of its own")
    _git(api, "commit", "-qm", "a file", "--", "a.txt")
    _git(api, "checkout", "-q", "main")
    asked = land.land_branch(
        cfg, group, WRITER, "feat", into_ref="main", repo_rel="api", work_id=wid
    )
    assert not [r for r in asked["reasons"] if "landing_repository" in r]
    assert asked["verdict"] == "READY", asked["reasons"]
    # A path lies where its name does and where a link in it leads. Neither is guessed.
    assert set(receipts.files_by_repository(group, TARGET)) == {"api", "web"}


@pytest.mark.parametrize("on_a_line", [True, False])
def test_a_folder_stands_for_what_git_tracks_in_it_whatever_it_is_called(
    group: Path, monkeypatch: pytest.MonkeyPatch, on_a_line: bool
) -> None:
    api = group / "api"
    if not on_a_line:
        monkeypatch.setattr(receipts, "_FOLDERS_ON_A_LINE", 0)
    for name in ("[id]/gone.txt", "[id]/ kept ", "i/other.txt", "deep/er/x.txt"):
        (api / name).parent.mkdir(parents=True, exist_ok=True)
        (api / name).write_text("content")
    _git(api, "add", "--", "deep", "i")
    _git(api, "--literal-pathspecs", "add", "--", "[id]")
    _git(api, "commit", "-qm", "folders")
    (api / "[id]/gone.txt").unlink()

    def stands_for(*folders: str) -> list[str]:
        found = receipts._expand_target_paths(  # pyright: ignore[reportPrivateUsage]
            group, folders, radar.discover_repos(group)
        )
        return [path.removeprefix("api/") for path in found]

    # A file that is gone still counts, and `[id]` is no pattern for the folder `i`.
    assert stands_for("api/[id]") == ["[id]/ kept ", "[id]/gone.txt"]
    assert stands_for("api/deep", "api/i") == ["deep/er/x.txt", "i/other.txt"]
    assert {"a.txt", "i/other.txt"} <= set(stands_for("api"))


def test_where_an_items_paths_lie_is_looked_up_once_however_many_there_are(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _second_member(group)
    find: Any = radar.discover_repos
    run: Any = subprocess.run

    def looks(files: list[str]) -> tuple[int, int]:
        wid = work.start_work(
            cfg, group, WRITER, title=f"Of {len(files)}", offline=True, raw_files=files
        )["item"]["id"]
        found: list[int] = []
        ran: list[int] = []

        def counted_find(*given: Any, **named: Any) -> Any:
            found.append(1)
            return find(*given, **named)

        def counted_run(*given: Any, **named: Any) -> Any:
            ran.append(1)
            return run(*given, **named)

        with monkeypatch.context() as patch:
            patch.setattr(radar, "discover_repos", counted_find)
            patch.setattr(subprocess, "run", counted_run)
            # As a landing asks it: it names its commit, and the rest is worked out here.
            refused = _decide(
                cfg, group, wid, int(time.time()), landed={"api": _head(group)}
            )
        assert "landing_repository_unrelated" in refused["reasons"][0]
        return len(found), len(ran)

    one = looks(["web/b.txt"])
    many = looks([f"web/new-{n}.txt" for n in range(1000)])
    assert many == one
    # Folders are asked about together as well, on one command line or on none.
    for length in (4, 200):
        name = "n" * length
        for n in range(1000):
            (group / f"web/{name}{n}").mkdir()
        a_folder = looks([f"web/{name}0"])
        assert a_folder == (one[0], one[1] + 1)
        assert looks([f"web/{name}{n}" for n in range(1000)]) == a_folder
    print("looks for repositories and commands run at 1 and 1,000 paths:", one)


# What keeps an item open after its commit was applied: the code, and why, as the person
# reads it. Each is made to happen below, by the real thing where a test can.
STILL_OPEN = {
    "the commit is of two repositories": (
        "ambiguous_landed_sha",
        "More than one of this item's repositories has this commit (api, docs), and"
        " nothing says in which one it landed. The item can also be closed without a commit: `harness"
        " work done {wid} --allow-cross-thread`.",
    ),
    "the commit is of none": (
        "invalid_landed_sha",
        "No repository this item touches (docs) has exactly one commit with this ID. Name"
        " a commit of one of them by its full ID. The item can also be closed without a commit: `harness"
        " work done {wid} --allow-cross-thread`.",
    ),
    "Colophon refuses a call": (
        "issue_move_failed",
        "Colophon refused a call. That status is not allowed here.",
    ),
    "the store is locked": (
        "internal_error",
        "the close stopped with `error code=internal_error class=OperationalError`.",
    ),
    "a rejection in the other repository": (
        "close_refused",
        "the close refused it, for the reasons below.",
    ),
    "the commit is not pushed": (
        "parity_ahead",
        "landed here, not pushed yet.",
    ),
    "the source is not cleaned up": (
        "landing_not_finished",
        "the landing is not finished. Applied locally. The source is still here:"
        " 'feat' is at another commit now, which is not in this landing. To finish this one"
        " without it, name its own commit {source} as the source, with --keep.",
    ),
}


# The landing looks at what was left once more, and closes the item then.
LANDS_AGAIN = ("parity_ahead", "landing_not_finished")


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("case", STILL_OPEN)
def test_a_landing_says_first_that_the_commit_is_applied_whatever_keeps_the_item_open(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    as_json: bool,
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _second_member(group)
    line = _a_branch_to_land(group)
    wid = work.start_work(
        cfg, group, WRITER, title="Landed", offline=True, raw_files=BOTH
    )["item"]["id"]
    code, why = STILL_OPEN[case]
    source = _git(group / "api", "rev-parse", "feat").strip()
    why = why.format(wid=wid, source=source)
    stopped = {
        "ambiguous_landed_sha": work.LocalRefusal(code, why),
        "invalid_landed_sha": work.LocalRefusal(code, why),
        "issue_move_failed": colophon_tickets.TicketCallError(
            code,
            uncut="That status is not allowed here.",
            hints=("Move it by hand first.",),
        ),
        # Its text can say anything, so it is on no screen.
        "internal_error": sqlite3.OperationalError("locked by another-agents-draft"),
    }.get(code)
    with monkeypatch.context() as for_now:
        if stopped is not None:

            def stop(*_: object, **__: object) -> dict[str, Any]:
                raise stopped

            for_now.setattr(work, "land_work", stop)
        elif code == "parity_ahead":
            _git(group / "api", "remote", "add", "origin", str(group / "offline"))
            _git(group / "api", "update-ref", "refs/remotes/origin/main", "main")
        else:
            clean = gc.cleanup_worktrees_and_branches

            def held(*given: Any, **named: Any) -> dict[str, Any]:
                # What somebody else does while the landing is at work.
                if code == "close_refused":
                    _review(cfg, group, ["web/b.txt"], int(time.time()), verdict="fail")
                else:
                    _git(group / "api", "update-ref", "refs/heads/feat", "main~1")
                return clean(*given, **named)

            for_now.setattr(gc, "cleanup_worktrees_and_branches", held)
        capsys.readouterr()
        asked = ["land", "feat", "--repo", "api", "--apply", "--work", wid, *here]
        assert harness_cli.main([*asked, *(["--json"] if as_json else [])]) == 3
        said = capsys.readouterr()
    # The commit is on the root checkout. No error escaped, and nobody else's text did.
    landed = _head(group)
    assert landed != line and "error" not in said.err
    assert "another-agents-draft" not in said.out + said.err
    first = f"APPLIED, do not re-apply: commit {landed} is on the root checkout of api."
    second = f"Work {wid} is still open: {why}"
    if as_json:
        told = json.loads(said.out)
        assert told["ok"] is False and told["applied"] is True
        update = told["work_update"]
        assert (update["ok"], update["code"]) == (False, code)
        assert update["not_closed"][:2] == [first, second]
        lines, close = update["not_closed"], update["next_command"]
        assert set(update["reasons"]) <= set(told["reasons"]) and update["reasons"]
    else:
        lines = said.out.splitlines()
        assert lines[:2] == [first, second] and lines.count(first) == 1
        start = "`harness land " if code in LANDS_AGAIN else "`harness work land "
        close = next(x for x in lines if start in x).split("`")[-2]
    assert any(text.endswith(f"`{close}`.") for text in lines)
    assert ("Move it by hand first." in lines) == (code == "issue_move_failed")
    if code == "close_refused":
        assert "evaluation_rejected: code review" in said.out
    # Once that is settled, the command it names closes the item by this commit.
    if code == "close_refused":
        _review(cfg, group, ["web/b.txt"], int(time.time()) + 1)
    typed = shlex.split(close)
    if code in LANDS_AGAIN:
        # By its commit: the name of the source can mean another one by then.
        again = ["harness", "land", source, "--apply", *(["--json"] if as_json else [])]
        again += [f"--work={wid}", "--repo=api", f"--workspace={group}"]
        assert typed == again
    if code == "parity_ahead":
        assert "push origin" in lines[3]
        _git(group / "api", "update-ref", "refs/remotes/origin/main", landed)
    if code not in LANDS_AGAIN:
        assert typed[:5] == ["harness", "work", "land", wid, f"--sha={landed}"]
    assert harness_cli.main(typed[1:]) == 0, capsys.readouterr()
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["status"] == "landed"


def test_a_landing_that_closes_its_item_and_one_without_an_item_say_the_same_first(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    for with_item in (True, False):
        _a_branch_to_land(group)
        wid = work.start_work(
            cfg, group, WRITER, title="Landed", offline=True, raw_files=TARGET
        )["item"]["id"]
        named = ["--work", wid] if with_item else []
        capsys.readouterr()
        assert (
            harness_cli.main(
                ["land", "feat", "--repo", "api", "--apply", *named, *here]
            )
            == 0
        )
        said = capsys.readouterr().out.splitlines()
        assert said[0] == (
            f"APPLIED, do not re-apply: commit {_head(group)} is on the root checkout"
            " of api."
        )
        assert said[1].startswith("land (api): APPLIED_LOCALLY")
        assert "still open" not in str(said)
        # What the close of its item is worth, as a close by hand prints it.
        closed = [line for line in said if line.startswith(f"work land ({wid}): OK [")]
        assert len(closed) == int(with_item)
        (group / "api/a.txt").write_text("content")
        _git(group / "api", "commit", "-qam", "back")


GIT_SILENT = (
    "live_tree_resolution_failed: Git did not answer in time for {repo}, so the commit"
    " that names its tree could not be read. Nothing was decided. Run the command"
    " again."
)


def _git_never_answers(
    monkeypatch: pytest.MonkeyPatch, where: Path | None = None, *, trees: bool = False
) -> None:
    """Git runs out of time whenever it is asked which commit a name is, here or everywhere.

    With `trees` it does so for every question about a commit or a tree.
    """
    run: Any = subprocess.run

    def silent(*given: Any, **named: Any) -> Any:
        command: Any = given[0] if given else named["args"]
        asked = "rev-parse" in command and str(command[-1]).endswith("^{commit}")
        asked |= trees and not {"rev-parse", "read-tree", "write-tree"}.isdisjoint(
            command
        )
        if asked and (where is None or str(where) in command):
            raise subprocess.TimeoutExpired(command, 5)
        return run(*given, **named)

    monkeypatch.setattr(subprocess, "run", silent)


# How the repository a landing does not change holds its item, and what the line says of it.
ELSEWHERE = {
    "rejected": "a rejection stands there",
    "silent": "Git did not answer there",
    "dirty": "the item has to be ready there too, as it lies with uncommitted changes",
    "moved on": "the item has to be ready there too, as it lies at commit {web}",
}


@pytest.mark.parametrize("state", ELSEWHERE)
def test_a_landing_is_refused_before_it_applies_where_the_other_repository_holds_the_item(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _second_member(group)
    line = _a_branch_to_land(group)
    _git(group / "api", "checkout", "-q", "feat")
    now = int(time.time())
    # Checked by hand with the branch checked out: the item is about both repositories.
    wid = _by_hand(cfg, group, BOTH, now)
    _git(group / "api", "checkout", "-q", "main")
    asked = ["land", "feat", "--repo", "api", "--work", wid, *here]
    assert harness_cli.main([*asked, "--require-proof"]) == 0, capsys.readouterr()
    if state == "rejected":
        _review(cfg, group, ["web/b.txt"], now + 1, verdict="fail")
    elif state != "silent":
        (group / "web/b.txt").write_text("somebody works here")
    if state == "moved on":
        _git(group / "web", "commit", "-qam", "somebody's commit")
    said: list[str] = []
    with monkeypatch.context() as patch:
        if state == "silent":
            _git_never_answers(patch, group / "web")
        for more in (
            ["--require-proof"],
            [f"--work={wid}", "--require-proof", "--apply"],
        ):
            capsys.readouterr()
            typed = [*asked[:4], *more, *(asked[4:] if len(more) == 1 else here)]
            assert harness_cli.main([*typed, "--json"]) == 3
            told = json.loads(capsys.readouterr().out)
            assert told["verdict"] == "BLOCKED" and not told["applied"]
            assert _head(group) == line
            said.append(told["reasons"][-1])
    alone = shlex.join(["harness", *asked[:4], *here, "--json"])
    look = shlex.join(["harness", "work", "context", "--work", wid, *here])
    why = ELSEWHERE[state].format(web=_head(group, "web")[:12])
    assert said[0] == (
        f"item_judged_elsewhere: the close of {wid} also judges web, which this landing"
        f" does not change: web: {why}. To land this commit and leave the item open:"
        f" `{alone}`. To see what the item still needs: `{look}`."
    )
    # A dry run and a landing say the same. The way on is the one that was typed.
    assert said[1] == said[0].replace(
        alone, alone.replace(" --workspace", " --apply --workspace")
    )
    # Both commands, run as printed.
    assert harness_cli.main(shlex.split(look)[1:]) == 0
    shown = capsys.readouterr().out
    expected = {"rejected": "evaluation_rejected", "silent": ""}
    assert expected.get(state, "does not match target tree") in shown
    first, last = (shlex.split(text.split("`")[1]) for text in said)
    assert harness_cli.main(first[1:]) == 0 and _head(group) == line
    capsys.readouterr()
    # Without the item nothing is asked of the other repository, silent or not.
    with monkeypatch.context() as patch:
        _git_never_answers(patch, group / "web", trees=True)
        assert harness_cli.main(last[1:]) == 0, capsys.readouterr()
    assert _head(group) != line
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["status"] not in ("landed", "done")


def _onto_the_line(group: Path) -> tuple[str, str]:
    """`feat` changes a file, and the line went on in another. Both together, for a moment."""
    _a_branch_to_land(group)
    api = group / "api"
    # A replay is committed by whoever lands it.
    _git(api, "config", "user.name", "Lead")
    _git(api, "config", "user.email", "lead@example.org")
    (api / "other.txt").write_text("the line went on")
    _git(api, "add", "other.txt")
    _git(api, "commit", "-qm", "another file")
    line = _head(group)
    _git(api, "checkout", "-q", "--detach")
    _git(api, "merge", "-q", "--no-edit", "feat")
    return line, receipts.git_tree_sha_for_commit(api, "HEAD") or ""


def test_a_landing_refused_for_its_source_is_not_called_certified(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    line, _ = _onto_the_line(group)
    api, now = group / "api", int(time.time())
    # The two together are proved and passed. The source alone is rejected.
    wid = _proved(cfg, group, now)
    _review(cfg, group, TARGET, now + 1)
    assert _state(_decide(cfg, group, wid, now + 2)) == "certified"
    _git(api, "checkout", "-q", "feat")
    _review(cfg, group, TARGET, now + 3, verdict="fail")
    _git(api, "checkout", "-q", "main")
    for apply in (False, True):
        report = land.land_branch(
            cfg, group, WRITER, "feat", repo_rel="api", work_id=wid, apply=apply
        )
        assert report["verdict"] == "BLOCKED" and _head(group) == line
        decided = report["completion_decision"]
        assert not decided["ok"] and not decided["certified_eligible"]
        assert _state(decided) == "unverified"
        assert _why(decided)[-1] == (
            "source_refused: the source itself cannot close the item."
        )


@pytest.mark.parametrize("rejected", ["the result", "the source", "neither"])
def test_a_landing_is_judged_for_the_tree_it_puts_on_the_root(
    cfg: paths.HarnessPaths, group: Path, rejected: str
) -> None:
    line, combined = _onto_the_line(group)
    api, now = group / "api", int(time.time())
    if rejected == "the source":
        _git(api, "checkout", "-q", "feat")
    if rejected != "neither":
        _review(cfg, group, TARGET, now, verdict="fail")
    _git(api, "checkout", "-q", "main")
    wid = work.start_work(
        cfg, group, WRITER, title="Together", offline=True, raw_files=TARGET
    )["item"]["id"]
    for apply in (False, True):
        report = land.land_branch(
            cfg,
            group,
            WRITER,
            "feat",
            repo_rel="api",
            work_id=wid,
            apply=apply,
            cleanup=False,
        )
        judged = report["completion_decision"]["certification"]["basis"]["trees"]
        assert judged == {"api": combined}
        if rejected == "neither":
            assert report["ok"], report["reasons"]
            continue
        # Refused before the root moves, by the preview and by the landing.
        assert report["verdict"] == "BLOCKED" and not report["applied"], report
        assert [r for r in report["reasons"] if r.startswith("evaluation_rejected")]
        assert _head(group) == line
    if rejected == "neither":
        assert report["applied"] and report["landed_tree_sha"] == combined


def test_a_rejection_of_the_re_chained_result_refuses_before_the_root_moves(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api, folder = group / "api", "alembic/versions"
    (api / folder).mkdir(parents=True)
    for name, below in (("0001", None), ("0002", "0001"), ("0003", "0001")):
        if name == "0002":
            _git(api, "branch", "feat")
        elif name == "0003":
            _git(api, "checkout", "-q", "feat")
        path = f"{folder}/{name}.py"
        (api / path).write_text(f"revision={name!r}\ndown_revision={below!r}\n")
        _git(api, "add", path)
        _git(api, "commit", "-qm", name)
    _git(api, "checkout", "-q", "main")
    _git(api, "config", "user.name", "Lead")
    _git(api, "config", "user.email", "lead@example.org")
    files = [f"api/{folder}/0003.py"]
    wid = work.start_work(
        cfg, group, WRITER, title="Migration", offline=True, raw_files=files
    )["item"]["id"]
    line = _head(group)

    def lands(**asked: Any) -> dict[str, Any]:
        return land.land_branch(
            cfg,
            group,
            WRITER,
            "feat",
            repo_rel="api",
            work_id=wid,
            cleanup=False,
            **asked,
        )

    # The preview cannot know the files that re-chaining will write, and says so.
    preview = lands()
    assert preview["verdict"] == "NEEDS_RECHAIN", preview["reasons"]
    (unknown,) = [w for w in preview["warnings"] if w.startswith("Re-chaining")]
    assert (
        f"Whether work {wid} can be closed by it is judged before the root" in unknown
    )
    assert f"git rebase {line}" in unknown
    # What it makes was reviewed and rejected before, and is what a landing makes again.
    made = lands(apply=True, rechain_migrations=True)
    assert made["applied"], made
    _review(cfg, group, files, int(time.time()), verdict="fail")
    _git(api, "reset", "-q", "--hard", line)
    refused = lands(apply=True, rechain_migrations=True)
    assert (refused["verdict"], refused["applied"]) == ("BLOCKED", False), refused
    assert refused["apply_error"].startswith(
        "The item cannot be closed by the re-chained result: evaluation_rejected"
    )
    basis = refused["completion_decision"]["certification"]["basis"]
    assert basis["trees"] == {"api": made["landed_tree_sha"]}
    assert _head(group) == line


@pytest.mark.parametrize(
    ("case", "status", "stopped"),
    [
        ("deployment required", "done", ""),
        ("push needed", "done", ""),
        ("not finished", "done", "the landing is not finished. Applied locally."),
        ("refused", "done", "the close refused it, for the reasons below."),
        ("error after the close", "landed", "Colophon refused a call. Not allowed."),
        ("not readable", "", "Colophon refused a call. Not allowed."),
    ],
)
def test_a_landing_reads_its_item_before_it_calls_it_open(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    status: str,
    stopped: str,
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    if case == "deployment required":
        _deployed_in_stage(group)
    _a_branch_to_land(group)
    if case == "push needed":
        _git(group / "api", "remote", "add", "origin", str(group / "offline"))
        _git(group / "api", "update-ref", "refs/remotes/origin/main", "main")
    wid = work.start_work(
        cfg, group, WRITER, title="Said", offline=True, raw_files=TARGET
    )["item"]["id"]
    if status == "done":
        # As this version writes a close. One that was not judged is stopped by the store.
        done = "UPDATE work_items SET status='done', judged_version=version WHERE id=?"
        with work.open_db(cfg, group, write=True) as db:
            db.execute(done, (wid,))
    close, read = work.land_work, work.get_contract_spec

    def closes(*given: Any, **named: Any) -> dict[str, Any]:
        if case == "refused":
            _review(cfg, group, TARGET, int(time.time()), verdict="fail")
        if case != "not readable":
            done = close(*given, **named)
            if case == "refused":
                return done
        raise colophon_tickets.TicketCallError(
            "issue_move_failed", uncut="Not allowed."
        )

    def fails(*given: Any, **named: Any) -> Any:
        raise sqlite3.OperationalError("locked by another-agents-draft")

    typed = ["land", "feat", "--repo", "api", "--apply", "--keep", "--work", wid, *here]
    capsys.readouterr()
    with monkeypatch.context() as patch:
        if status != "done" or case == "refused":
            patch.setattr(work, "land_work", closes)
        if case == "not finished":
            patch.setattr(locks, "close_migration_slots", fails)
        if case == "not readable":
            patch.setattr(work, "get_contract_spec", fails)
        assert harness_cli.main(typed) == (3 if stopped else 0)
    said = capsys.readouterr()
    lines = said.out.splitlines()
    first = f"APPLIED, do not re-apply: commit {_head(group)} is on the root checkout"
    assert lines[0] == f"{first} of api."
    assert "another-agents-draft" not in said.out + said.err
    # What is not so, or not known, is not said.
    assert "still open" not in said.out
    if not status:
        look = shlex.join(["harness", "work", "context", "--work", wid, *here])
        assert lines[1] == (
            f"Whether work {wid} is closed is not known: {stopped} See it with `{look}`."
        )
        assert lines[2].startswith("If it is open, close it once that is settled: `")
        assert harness_cli.main(shlex.split(look)[1:]) == 0
        return
    assert read(cfg, group, WRITER, work_id=wid)["item"]["status"] == status
    assert lines[1] == f"Work {wid} is closed ({status})."
    if stopped:
        assert lines[2].startswith(f"The close of this landing stopped: {stopped}")
    # No command to close it is offered.
    assert "harness work land" not in said.out


def test_the_close_that_a_landing_prints_names_the_repository_it_landed_in(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _second_member(group)
    _a_branch_to_land(group)
    api, web = group / "api", group / "web"
    _git(api, "remote", "add", "origin", str(group / "offline"))
    _git(api, "update-ref", "refs/remotes/origin/main", "main")
    wid = work.start_work(
        cfg, group, WRITER, title="Both", offline=True, raw_files=BOTH
    )["item"]["id"]
    capsys.readouterr()
    source = _git(api, "rev-parse", "feat").strip()
    typed = ["land", "feat", "--repo", "api", "--apply", "--work", wid, *here, "--json"]
    assert harness_cli.main(typed) == 3
    waiting = json.loads(capsys.readouterr().out)["work_update"]
    retry = shlex.split(waiting["next_command"])
    assert waiting["code"] == "parity_ahead"
    assert retry[:5] == ["harness", "land", source, "--apply", "--json"]
    assert retry[5:] == [f"--work={wid}", "--repo=api", f"--workspace={group}"]
    landed = _head(group)
    # It is pushed, and the other repository has fetched the same commit.
    _pushed(api)
    _git(web, "fetch", "-q", str(api), "main")

    # The retry still names the source. If the close itself stops, the next
    # command must name the applied commit and its repository instead.
    def locked(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("locked")

    with monkeypatch.context() as for_now:
        for_now.setattr(work, "land_work", locked)
        assert harness_cli.main(retry[1:]) == 3
    stopped = json.loads(capsys.readouterr().out)
    assert (
        stopped["already_applied"]
        and stopped["work_update"]["code"] == "internal_error"
    )
    close = stopped["work_update"]["next_command"]
    words = shlex.split(close)[1:]
    at = words.index("--repo=api")

    def refused(*changed: str) -> str:
        assert harness_cli.main([*words[:at], *changed, *words[at + 1 :]]) == 1
        return capsys.readouterr().out

    # Without the name nothing is picked, and each way on is a command it takes.
    assert "Name it: `--repo=api` or `--repo=web`." in refused()
    unknown = refused("--repo", "docs")
    assert "This folder has no repository docs. It has api, web." in unknown
    # A repository named does not make a branch's name an ID.
    words[words.index(f"--sha={landed}")] = "--sha=main"
    assert f"`--sha {landed}` (api)" in refused("--repo", "api")
    # The command as it was printed.
    assert harness_cli.main(shlex.split(close)[1:]) == 0, capsys.readouterr()
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert (item["status"], item["landed_sha"]) == ("landed", landed)


def test_a_repository_named_without_a_commit_closes_nothing(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    wid = work.start_work(
        cfg, group, WRITER, title="Named", offline=True, raw_files=TARGET
    )["item"]["id"]

    def kept() -> tuple[list[Any], list[Any]]:
        with work.open_db(cfg, group) as items, radar.open_db(cfg, group) as claims:
            assert items is not None and claims is not None
            return (
                [tuple(row) for row in items.execute("SELECT * FROM work_items")],
                [tuple(row) for row in claims.execute("SELECT * FROM claims")],
            )

    before = kept()
    assert len(before[0]) == len(before[1]) == 1
    close = ["work", "land", wid, *here]
    for typed, code, said in (
        (["--repo", "missing"], "landed_repository_without_sha", "given for missing."),
        (["--repo=api", "--sha= "], "landed_repository_without_sha", "with `--sha`."),
        (["--repo="], "landed_repository_unnamed", "`--repo` needs the name"),
        (
            ["--repo", " ", "--sha", _head(group)],
            "landed_repository_unnamed",
            "`--repo` needs the name",
        ),
    ):
        capsys.readouterr()
        assert harness_cli.main([*close, *typed]) == 1, typed
        shown = capsys.readouterr()
        assert f"error code={code}" in shown.err and said in shown.out
        assert kept() == before
    assert harness_cli.main([*close, "--repo=api", "--sha", _head(group)]) == 0
    assert kept() != before


def test_the_close_that_a_landing_prints_works_for_a_name_with_a_dash(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _a_branch_to_land(group)
    dashed = (group / "api").rename(group / "-api")
    _git(dashed, "remote", "add", "origin", str(group / "offline"))
    _git(dashed, "update-ref", "refs/remotes/origin/main", "main")
    wid = work.start_work(
        cfg, group, WRITER, title="Dash", offline=True, raw_files=["-api/a.txt"]
    )["item"]["id"]
    typed = ["land", "feat", "--repo=-api", "--apply", "--work", wid, *here, "--json"]
    capsys.readouterr()
    assert harness_cli.main(typed) == 3
    close = json.loads(capsys.readouterr().out)["work_update"]["next_command"]
    _git(dashed, "update-ref", "refs/remotes/origin/main", "main")
    assert harness_cli.main(shlex.split(close)[1:]) == 0, capsys.readouterr()
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert (item["status"], item["landed_sha"]) == ("landed", _head(group, "-api"))
    # Where two repositories have the commit, each name is one word as well.
    _git(group, "clone", "-q", str(dashed), "two words")
    with pytest.raises(work.LocalRefusal) as unclear:
        work.close_subject(
            cfg,
            group,
            {"files": ["-api/a.txt", "two words/a.txt"]},
            _head(group, "-api"),
        )
    assert "`--repo=-api` or `'--repo=two words'`." in unclear.value.said


def test_a_landing_finds_the_walkthrough_of_an_item_in_two_repositories(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    _a_branch_to_land(group)
    _git(group / "api", "checkout", "-q", "feat")
    now = int(time.time())
    wid = work.start_work(
        cfg, group, WRITER, title="Both", offline=True, raw_files=BOTH, now=now
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=now)
    # Walked for the files of the other repository: that is where it is recorded.
    _attached(cfg, group, wid, _head(group, "web"), now, given=["web/b.txt"])
    _git(group / "api", "checkout", "-q", "main")
    result = land.land_branch(
        cfg,
        group,
        WRITER,
        "feat",
        into_ref="main",
        repo_rel="api",
        work_id=wid,
        require_walkthrough=True,
    )
    assert result["walkthrough_proof"]["ok"], result["reasons"]
    assert result["verdict"] == "READY", result["reasons"]
    assert "walkthrough_gate" not in result["completion_decision"]


@pytest.mark.parametrize("walkthrough", [False, True])
def test_git_that_does_not_answer_refuses_the_close_and_is_never_read_as_no_commit(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    walkthrough: bool,
) -> None:
    # A clean repository: its checked-out commit names its tree.
    wid = _proved(cfg, group, 1000)
    assert _decide(cfg, group, wid, 1005)["ok"]
    with monkeypatch.context() as patch:
        _git_never_answers(patch)
        refused = _decide(cfg, group, wid, 1006, require_walkthrough=walkthrough)
        closed = work.done_work(
            cfg, group, WRITER, work_id=wid, release_resources=False, now=1007
        )
    # Nothing is decided on a guess: not "no commit", not "uncommitted changes".
    assert not refused["ok"] and refused["reasons"] == [GIT_SILENT.format(repo="api")]
    assert not closed["ok"] and closed["status"] != "done"
    assert closed["reasons"] == [GIT_SILENT.format(repo="api")]
    # Asked again when Git answers, the same item closes.
    assert _decide(cfg, group, wid, 1008)["ok"]


@pytest.mark.parametrize("contract", [False, True], ids=["no_contract", "contract"])
def test_nothing_is_handed_in_while_git_does_not_answer(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract: bool,
) -> None:
    if contract:
        wid = _by_hand(cfg, group, TARGET, 1000)
    else:
        wid = work.start_work(
            cfg, group, WRITER, title="Bare", offline=True, raw_files=TARGET, now=1000
        )["item"]["id"]

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    def hand_in(now: int) -> dict[str, Any]:
        return work.submit_work(
            cfg, group, WRITER, work_id=wid, raw_paths=TARGET, now=now
        )

    before = item()
    with monkeypatch.context() as patch:
        _git_never_answers(patch)
        refused = hand_in(1001)
    assert not refused["ok"] and not refused["comment_posted"]
    assert refused["decision"]["reasons"] == [GIT_SILENT.format(repo="api")]
    assert item() == before
    # Asked again when Git answers, the same hand-in is taken.
    assert hand_in(1002)["ok"] and item()["status"] == "submitted"


def test_an_item_without_files_is_not_closed_on_a_tree_nobody_could_read(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # It names no file, so it is about everything here, and everything is committed.
    wid = work.start_work(cfg, group, WRITER, title="Bare", offline=True, now=1000)[
        "item"
    ]["id"]

    def close(now: int) -> dict[str, Any]:
        return work.done_work(
            cfg, group, WRITER, work_id=wid, release_resources=False, now=now
        )

    with monkeypatch.context() as patch:
        _git_never_answers(patch, trees=True)
        refused = close(1001)
    assert not refused["ok"] and refused["status"] != "done"
    assert refused["reasons"] == [GIT_SILENT.format(repo="api")]
    # A repository that has no commit yet does answer: it has nothing to judge.
    empty = group / "new"
    empty.mkdir()
    _git(empty, "init", "-q", "-b", "main")
    closed = close(1002)
    assert closed["ok"] and closed["status"] == "done"
    assert "api" in closed["decision"]["certification"]["basis"]["trees"]


def test_a_landed_commit_is_never_placed_in_one_repository_because_another_did_not_answer(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "twins"
    commit = _twins(root)
    both = ["api/a.txt", "docs/a.txt"]
    # Each repository moves on, so neither has the shared commit checked out.
    for member in ("api", "docs"):
        (root / member / "a.txt").write_text(f"changed in {member}")
        _git(root / member, "commit", "-qam", "ahead")
    wid = _by_hand(cfg, root, both, 1000)
    # Git answers: nothing says which repository was meant.
    with pytest.raises(HarnessError) as unclear:
        work.land_work(cfg, root, WRITER, work_id=wid, landed_sha=commit, now=1005)
    assert unclear.value.code == "ambiguous_landed_sha"
    # One of the two does not answer: the close is refused, and no repository is picked.
    with monkeypatch.context() as patch:
        _git_never_answers(patch, root / "docs")
        refused = work.land_work(
            cfg, root, WRITER, work_id=wid, landed_sha=commit, now=1006
        )
    assert not refused["ok"] and refused["status"] != "landed"
    assert refused["reasons"] == [GIT_SILENT.format(repo="docs")]


@pytest.mark.parametrize("command", ["done", "land"])
@pytest.mark.parametrize("moment", ["close_subject", "evaluate_completion_decision"])
def test_a_close_does_nothing_when_its_item_changed_while_it_was_judged(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    moment: str,
    command: str,
) -> None:
    here = _at_the_command_line(monkeypatch, group)[:2]
    _second_member(group)
    now = int(time.time())
    wid = _by_hand(cfg, group, TARGET, now)
    radar.claim_paths(cfg, group, WRITER, TARGET)
    judge = getattr(work, moment)

    def then_somebody_changes_it(*given: Any, **named: Any) -> Any:
        """The item gets a file that was not looked at, or a criterion nobody has proved."""
        found = judge(*given, **named)
        monkeypatch.setattr(work, moment, judge)
        if moment == "close_subject":
            work.verify_work(
                cfg, group, WRITER, work_id=wid, raw_paths=BOTH, run_tests=False
            )
        else:
            more = [{"code": "AC-2", "text": "Checks pass", "proof_class": "test"}]
            work.define_contract(cfg, group, WRITER, work_id=wid, criteria=more)
        return found

    def close() -> tuple[int, str]:
        capsys.readouterr()
        sha = ["--sha", _head(group)] if command == "land" else []
        code = harness_cli.main(["work", command, wid, *here, *sha])
        return code, capsys.readouterr().out

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    monkeypatch.setattr(work, moment, then_somebody_changes_it)
    before = item()
    code, said = close()
    options = f" --sha={_head(group)}" if command == "land" else ""
    assert code == 1 and said.strip() == (
        f"Another command changed {wid} while this one was judging it, so nothing was"
        " closed, sent or released. Run the same command again: `harness work"
        f" {command} {wid}{options}`."
    )
    after = item()
    assert after["version"] > before["version"] and not work.is_closed(after)
    assert after["pending_sync"] == before["pending_sync"]
    held, _ = radar.active_claims(cfg, group, now=now)
    assert {claim.path for claim in held} == set(TARGET)
    # Run again, it judges the item as it is now.
    if moment == "close_subject":
        assert after["files"] == BOTH
    else:
        code, said = close()
        assert code == 3 and "AC-2" in said and not work.is_closed(item())


def _part_of(group: Path, folder: Path) -> Path:
    """A task folder of the same workspace, with a linked checkout of api and nothing else."""
    folder.mkdir()
    _git(group / "api", "worktree", "add", "-q", "--detach", str(folder / "api"))
    return folder


@pytest.mark.parametrize("command", ["done", "land"])
def test_an_item_closes_only_in_a_folder_that_has_every_repository_of_it(
    cfg: paths.HarnessPaths,
    group: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    whole = _at_the_command_line(monkeypatch, group)
    _second_member(group)
    part = _part_of(group, tmp_path / "task")
    now = int(time.time())
    wid = work.start_work(
        cfg, group, WRITER, title="Both", offline=True, raw_files=BOTH, now=now
    )["item"]["id"]
    # What stands against the item is in the repository this folder does not have.
    _review(cfg, group, ["web/b.txt"], now, verdict="fail")
    radar.claim_paths(cfg, group, WRITER, BOTH)

    def close(where: list[str], *more: str) -> tuple[int, str]:
        typed = ["work", command, wid, *where, *more]
        typed += ["--sha", _head(group)] if command == "land" else []
        code = harness_cli.main(typed)
        return code, capsys.readouterr().out

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    before, here = item(), ["--workspace", str(part)]
    capsys.readouterr()
    code, said = close(here)
    assert (
        code == 3
        and (
            "  - repository_not_here: this item also has files in web, and this folder has no"
            " checkout of it (web: web/b.txt). A close judges every repository of the item,"
            " so nothing was decided here. Close it from the workspace's main folder, which"
            " has them all."
        )
        in said
    )
    # The command to run is on this screen, and the folder is in nothing that is kept.
    run = shlex.split(said.split("    Run: `")[1].split("`")[0])
    assert run[-1] == f"--workspace={group}"
    kept = _decide(cfg, part, wid, now + 1)
    assert [r.split(":")[0] for r in kept["reasons"]] == ["repository_not_here"]
    assert str(group) not in json.dumps(kept)
    # Nothing was changed and nothing was released.
    assert item() == before
    held, _ = radar.active_claims(cfg, group, now=now)
    assert {claim.path for claim in held} == set(BOTH)
    # There the rejection is seen, and once it is answered the item closes.
    code, said = close(whole)
    assert code == 3 and "evaluation_rejected: code review" in said
    _review(cfg, group, ["web/b.txt"], now + 2)
    assert harness_cli.main(run[1:]) == 0, capsys.readouterr()
    assert work.is_closed(item())


def test_the_close_named_for_the_main_folder_is_about_the_work_that_was_done_here(
    cfg: paths.HarnessPaths,
    group: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _at_the_command_line(monkeypatch, group)
    _second_member(group)
    part = _part_of(group, tmp_path / "task")
    wid = work.start_work(
        cfg, group, WRITER, title="Here", offline=True, raw_files=BOTH
    )["item"]["id"]
    # A commit that the main folder has not checked out, and more that is in no commit.
    (part / "api/a.txt").write_text("done here")
    _git(part / "api", "commit", "-qam", "done here")
    commit = _git(part / "api", "rev-parse", "HEAD")
    (part / "api/a.txt").write_text("and more")
    note = "-- `it` is done"
    typed = ["work", "done", wid, "--workspace", str(part), f"--note={note}"]
    capsys.readouterr()
    assert harness_cli.main(typed) == 3
    said = capsys.readouterr().out
    assert "Work in api here is in no commit, and that close does not see it." in said
    assert harness_cli.main([*typed, "--json"]) == 3
    told = json.loads(capsys.readouterr().out)
    run = shlex.split(told["next_command"])
    assert run[1:4] == ["work", "land", wid]
    assert {f"--sha={commit}", f"--note={note}"} <= set(run)
    assert harness_cli.main(run[1:]) == 0, capsys.readouterr()
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["status"] == "landed" and item["landed_sha"] == commit


def test_a_hand_in_judges_what_its_folder_has_and_says_what_is_left_for_the_close(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path
) -> None:
    _second_member(group)
    part = _part_of(group, tmp_path / "task")
    wid = work.start_work(
        cfg, group, WRITER, title="Both", offline=True, raw_files=BOTH, now=1000
    )["item"]["id"]
    handed = work.submit_work(
        cfg, part, WRITER, work_id=wid, raw_paths=TARGET, allow_cross_thread=True
    )
    assert handed["ok"]
    assert handed["not_judged_here"].startswith(
        "not_judged_here: this folder has no checkout of web, where"
    )


@pytest.mark.parametrize(
    "meanwhile, says",
    [
        ("a commit", "What lies in api changed"),
        ("an edit", "What lies in api changed"),
        ("a rejection", "The evidence or the settings changed"),
        ("a failed run", "The evidence or the settings changed"),
        (
            "a commit on its other branch",
            "What lies in the item's other places changed",
        ),
        ("another pass", ""),
        ("another repository", ""),
    ],
)
def test_a_close_is_written_only_for_what_it_was_judged_by(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    meanwhile: str,
    says: str,
) -> None:
    _second_member(group)
    wid = _item_of(cfg, group, TARGET)
    now, api = int(time.time()), group / "api"
    if meanwhile == "a commit on its other branch":
        # It was worked on there too, and nothing of that is missing here yet.
        _git(api, "checkout", "-qb", "side")
        _checked(cfg, group, wid)
        _git(api, "checkout", "-q", "main")
    ran = _checked(cfg, group, wid)
    _review(cfg, group, TARGET, now)
    trees = {"api": receipts.git_tree_sha_for_commit(api)}
    judge = radar.Actor("another-evaluator", "claude", True)
    asked, changed = ui_proof.deployments_required, list[str]()

    def then_it_changes(*given: Any, **named: Any) -> bool:
        # A command begins with this question too, and nothing is judged by then. It is
        # asked strictly once, after the decision and before anything is written.
        if named["purpose"] != "land":
            return asked(*given, **named)
        assert not changed
        changed.append(meanwhile)
        if meanwhile in ("a commit", "an edit"):
            (api / "a.txt").write_text("changed meanwhile")
        if meanwhile == "a commit":
            _git(api, "commit", "-qam", "meanwhile")
        if meanwhile == "a commit on its other branch":
            _git(api, "checkout", "-q", "side")
            (api / "a.txt").write_text("changed meanwhile")
            _git(api, "commit", "-qam", "meanwhile")
            _git(api, "checkout", "-q", "main")
        if meanwhile == "a rejection":
            _review(cfg, group, TARGET, now + 1, reviewer=judge, verdict="fail")
        if meanwhile == "another pass":
            _review(cfg, group, TARGET, now + 1, reviewer=judge)
        if meanwhile == "another repository":
            (group / "web/b.txt").write_text("changed meanwhile")
        if meanwhile == "a failed run":
            receipts.save_receipt(
                cfg,
                group,
                judge,
                fingerprint=receipts.compute_tree_fingerprint(group, TARGET),
                targets=TARGET,
                sensor_findings=[],
                steps=[],
                ok=False,
                duration_ms=1.0,
            )
        return asked(*given, **named)

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    before = item()
    monkeypatch.setattr(ui_proof, "deployments_required", then_it_changes)
    if says:
        with pytest.raises(work.LocalRefusal) as refused:
            work.done_work(cfg, group, WRITER, work_id=wid)
        assert refused.value.code == "close_changed_meanwhile"
        assert refused.value.said == (
            f"{says} while {wid} was being judged, so nothing was closed, sent or"
            f" released. Run the same command again: `harness work done {wid}`."
        )
        assert item() == before and changed
        return
    closed = work.done_work(cfg, group, WRITER, work_id=wid)
    assert changed and closed["ok"] and closed["certified"], closed["reasons"]
    # What it was closed for stays with it, whatever is changed later.
    with work.open_db(cfg, group) as db:
        (kept,) = db.execute(
            "SELECT meta_json FROM work_events WHERE work_id=? AND kind='land'", (wid,)
        ).fetchone()
    basis = json.loads(kept)["basis"]
    assert basis["trees"] == trees and basis["commits"] == {"api": _head(group)}
    assert basis["proof"] == {"AC-1": ran["receipt_id"]}
    assert basis["evaluation"]["id"]


def test_a_close_is_undone_where_its_landing_says_last_of_all_that_it_does_not_hold(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _item_of(cfg, group, TARGET)
    _checked(cfg, group, wid)
    radar.claim_paths(cfg, group, WRITER, TARGET)

    def close(says: str) -> dict[str, Any]:
        def still() -> str:
            # Nobody else sees the close yet, and nobody can write in between.
            assert item() == before
            return says

        return work.land_work(
            cfg, group, WRITER, work_id=wid, landed_sha=_head(group), still=still
        )

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    before = item()
    with pytest.raises(work.LocalRefusal) as refused:
        close("The root has left it.")
    assert refused.value.code == "root_left_landing"
    assert refused.value.said == "The root has left it."
    assert item() == before
    held, _ = radar.active_claims(cfg, group)
    assert {claim.path for claim in held} == set(TARGET)
    assert close("")["ok"]


@pytest.mark.parametrize("judged", [False, True], ids=["no_contract", "contract"])
def test_a_hand_in_is_written_only_for_the_item_it_was_judged_as(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch, judged: bool
) -> None:
    if judged:
        wid = _item_of(cfg, group, TARGET)
    else:
        wid = work.start_work(
            cfg, group, WRITER, title="Bare", offline=True, raw_files=TARGET
        )["item"]["id"]
    _checked(cfg, group, wid)
    read = work.close_subject

    def then_it_grows(*given: Any, **named: Any) -> work.CloseSubject:
        found = read(*given, **named)
        monkeypatch.setattr(work, "close_subject", read)
        work.verify_work(cfg, group, WRITER, work_id=wid, raw_paths=["api/a"])
        return found

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    monkeypatch.setattr(work, "close_subject", then_it_grows)
    with pytest.raises(work.LocalRefusal) as refused:
        work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=TARGET)
    assert refused.value.code == "work_item_changed"
    assert "is not handed in and nothing was sent" in refused.value.said
    assert item()["files"] == ["api/a", "api/a.txt"]
    assert item()["status"] == "in_progress"
    # The same command again is about the item as it is now. No test ran for its new file,
    # which a contract asks for.
    again = work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=TARGET)
    assert again["ok"] != judged
    if judged:
        assert "files_not_tested" in again["decision"]["reasons"][-1]


def _handed_in(cfg: paths.HarnessPaths, group: Path, files: list[str]) -> str:
    """An item with a run, a pass by an independent reviewer and a hand-in, all of the commits checked out."""
    wid = _item_of(cfg, group, files)
    _checked(cfg, group, wid)
    assert work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=files)["ok"]
    _review(cfg, group, files, int(time.time()))
    return wid


@pytest.mark.parametrize("since", ["api/a", "api/a.txt", "uncommitted"])
def test_an_item_is_judged_as_it_was_handed_in_and_not_with_what_came_after(
    cfg: paths.HarnessPaths,
    group: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    since: str,
) -> None:
    assert review_catalog.is_dir()
    here = _at_the_command_line(monkeypatch, group)
    wid = _handed_in(cfg, group, TARGET)
    commit = _head(group)
    trees = {"api": receipts.git_tree_sha_for_commit(group / "api", commit)}
    assert _state(_decide(cfg, group, wid, int(time.time()))) == "certified"
    # Somebody goes on in the same checkout.
    named = "api/a.txt" if since == "uncommitted" else since
    (group / named).write_text("later")
    if since != "uncommitted":
        _git(group / "api", "commit", "-qam", "later")
    page = _decide(cfg, group, wid, int(time.time()))
    assert _state(page) == "certified", page["reasons"]
    assert page["certification"]["basis"]["trees"] == trees
    about = f"judged_as_handed_in: this is about api at commit {commit[:12]}, which"
    assert page["judged_at"].startswith(about)
    assert (
        f"hand the item in again (`harness work submit {wid}`), or"
        in (page["judged_at"])
    )
    # A review of what lies here now is told which close counts it.
    packet = consult.build_consult_packet(
        cfg,
        group,
        WRITER,
        raw_paths=TARGET,
        author_provider="codex",
        author_model=GPT,
        work_id=wid,
    )
    said = packet["item_evaluation"]
    assert (said["code"], said["can_count"]) == ("judged_as_handed_in", True), said
    assert f"that one judges api at commit {commit[:12]}, which" in said["note"]
    # The close is what the page said, and says so to whoever closes it.
    capsys.readouterr()
    assert harness_cli.main(["work", "done", wid, *here]) == 0, capsys.readouterr()
    printed = capsys.readouterr().out
    assert "[CERTIFIED]" in printed and f"  - {about}" in printed
    # It is closed by then, and nothing is handed in for a closed item.
    assert "harness work submit" not in printed
    assert f"name its commit: `harness work land {wid} --sha <commit>`" in printed


def test_a_second_round_does_not_rest_on_what_the_first_one_showed(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    at = int(time.time())
    wid = _proved(cfg, group, at, ticket="DEMO-1")
    assert work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=TARGET)["ok"]
    _review(cfg, group, TARGET, at)
    assert work.done_work(cfg, group, WRITER, work_id=wid)["certified"]
    # It is opened again for a fix. Nobody runs a test of it or looks at it.
    work.start_work(cfg, group, WRITER, ticket_key="DEMO-1", offline=True)
    (group / "api/a.txt").write_text("the fix")
    _git(group / "api", "commit", "-qam", "the fix")
    _pushed(group / "api")
    closed = work.done_work(cfg, group, WRITER, work_id=wid)
    assert not closed["certified"] and not closed["ok"], closed["status"]
    assert closed["decision"]["satisfied_count"] == 0


@pytest.mark.parametrize("pulled", [False, True])
def test_a_checkout_from_before_the_work_is_not_handed_in_for_it(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, pulled: bool
) -> None:
    """The work is published from a task folder. The root is behind until somebody pulls."""
    api, task = group / "api", tmp_path / "task"
    (api / "a.txt").write_text("somebody else's")
    _git(api, "commit", "-qam", "somebody else's")
    _pushed(api)
    _git(api, "reset", "-q", "--hard", "HEAD^")
    line = "refs/remotes/origin/main"
    _git(api, "worktree", "add", "-qb", "topic", str(task / "api"), line)
    (task / "api/.venv").symlink_to(sys.prefix, target_is_directory=True)
    wid = work.start_work(
        cfg, task, WRITER, title="Linked", offline=True, raw_files=TARGET
    )["item"]["id"]
    work.define_contract(cfg, task, WRITER, work_id=wid, criteria=TESTED)
    (task / "api/a.txt").write_text("the work")
    _git(task / "api", "commit", "-qam", "the work")
    _pushed(task / "api")
    if pulled:
        _git(api, "merge", "-q", "--ff-only", line)
    folder = group
    # The tests pass in the root either way, and a review can too.
    assert work.verify_work(cfg, group, WRITER, work_id=wid, use_cache=False)["ok"]
    try:
        assert work.submit_work(cfg, group, WRITER, work_id=wid)["ok"]
    except work.LocalRefusal as refused:
        assert not pulled and f"--workspace {task}`" in refused.said
        folder = task
        assert work.verify_work(cfg, task, WRITER, work_id=wid, use_cache=False)["ok"]
        assert work.submit_work(cfg, task, WRITER, work_id=wid)["ok"]
    _review(cfg, folder, TARGET, int(time.time()))
    closed = work.done_work(cfg, folder, WRITER, work_id=wid)
    assert closed["ok"] and closed["certified"], closed["reasons"]
    with work.open_db(cfg, group) as db:
        (wrote,) = db.execute(
            "SELECT meta_json FROM work_events WHERE work_id=? AND kind='land'", (wid,)
        ).fetchone()
    assert json.loads(wrote)["basis"]["commits"] == {"api": _head(task)}


ORIGIN = "refs/remotes/origin/main"


def _write(repo: Path, line: int, said: str) -> str:
    """Commit one of the nine lines of the item's file. Two people can each have their own."""
    rows = (repo / "a.txt").read_text().splitlines()
    rows = rows if len(rows) == 9 else [str(n) for n in range(9)]
    rows[line] = said
    (repo / "a.txt").write_text("\n".join(rows) + "\n")
    _git(repo, "commit", "-qam", said)
    return _git(repo, "rev-parse", "HEAD")


def _merged_at_the_forge(repo: Path, tip: str, *more: str) -> str:
    """One new commit on the line, with what the merge gives. A squash, unless `more` names the tip as well."""
    line = _git(repo, "rev-parse", ORIGIN)
    tree = _git(repo, "merge-tree", "--write-tree", line, tip).splitlines()[0]
    above = [word for parent in (line, *more) for word in ("-p", parent)]
    made = _git(repo, "commit-tree", tree, *above, "-m", "merged")
    _git(repo, "update-ref", ORIGIN, made)
    return made


def _tested_and_reviewed(
    cfg: paths.HarnessPaths, folder: Path, wid: str, commit: str
) -> None:
    _git(folder / "api", "checkout", "-q", "--detach", commit)
    ran = work.verify_work(cfg, folder, WRITER, work_id=wid, use_cache=False)
    assert ran["ok"]
    _review(cfg, folder, TARGET, int(time.time()))


@pytest.mark.parametrize("older", ["squash", "merge", "somebody else's", "first round"])
def test_what_was_published_before_the_work_does_not_stand_for_it(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, older: str
) -> None:
    """The line had this commit when the item was started or opened again. Its tests pass, and it was reviewed."""
    api, aside = group / "api", tmp_path / "aside"
    first = _write(api, 1, "nine lines")
    _pushed(api)
    _git(api, "worktree", "add", "-q", "--detach", str(aside / "api"))
    (aside / "api/.venv").symlink_to(sys.prefix, target_is_directory=True)
    named = ""
    if older in ("squash", "merge"):
        tip = _write(api, 0, "published before the start")
        named = _merged_at_the_forge(api, tip, *([tip] if older == "merge" else []))
        _write(api, 4, "not published")
    elif older == "somebody else's":
        # The folder is behind the line, and nobody pulls.
        named = _write(api, 0, "somebody else's")
        _pushed(api)
        _git(api, "reset", "-q", "--hard", first)

    def started() -> str:
        return work.start_work(
            cfg, group, WRITER, ticket_key="DEMO-1", offline=True, raw_files=TARGET
        )["item"]["id"]

    def closed_by(commit: str) -> dict[str, Any]:
        return work.land_work(
            cfg, group, WRITER, work_id=wid, landed_sha=commit, landed_repo="api"
        )

    wid = started()
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=TESTED)
    if older == "first round":
        named = _write(api, 0, "the first round")
        _pushed(api)
        _tested_and_reviewed(cfg, aside, wid, named)
        assert closed_by(named)["certified"]
        assert started() == wid
    line = _merged_at_the_forge(api, _write(api, 8, "the work"))
    _tested_and_reviewed(cfg, aside, wid, named)
    refused = closed_by(named)
    assert not refused["ok"] and not refused["certified"], refused["status"]
    (why,) = [r for r in refused["reasons"] if "parity_item_unpublished" in r]
    assert "brings changes outside this result" in why and f"--sha {line}" in why
    with pytest.raises(work.LocalRefusal, match="item_source_unclear"):
        work.submit_work(cfg, aside, WRITER, work_id=wid)
    # The commit that the refusal names has the work, also where it is on top of the other one.
    _tested_and_reviewed(cfg, aside, wid, line)
    closed = closed_by(line)
    assert closed["ok"] and closed["certified"], closed["reasons"]


@pytest.mark.parametrize("by", ["hand-in", "commit"])
@pytest.mark.parametrize("first", ["published", "no remote", "given up"])
def test_a_second_round_is_not_closed_by_the_checkout_of_the_first(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, first: str, by: str
) -> None:
    """The fix lies in a task folder. The root still has the first round, with its run and its review."""
    api, task = group / "api", tmp_path / "task"

    def published(repo: Path) -> None:
        if first != "no remote":
            _pushed(repo)

    def started(folder: Path) -> str:
        return work.start_work(
            cfg, folder, WRITER, ticket_key="DEMO-1", offline=True, raw_files=TARGET
        )["item"]["id"]

    def closed(**how: Any) -> dict[str, Any]:
        return work.done_work(cfg, group, WRITER, work_id=wid, **how)

    _write(api, 1, "nine lines")
    published(api)
    wid = started(group)
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=TESTED)
    old = _write(api, 0, "the first round")
    assert work.verify_work(cfg, group, WRITER, work_id=wid, use_cache=False)["ok"]
    _review(cfg, group, TARGET, int(time.time()))
    if first == "given up":
        given_up = closed(unverified_close=True, unverified_reason="not now")
        assert given_up["status"] == "closed_unverified"
    else:
        published(api)
        assert closed()["certified"]
    assert started(group) == wid
    _git(api, "worktree", "add", "-q", "-b", "fix", str(task / "api"))
    assert started(task) == wid
    fix = _write(task / "api", 8, "the fix")
    published(task / "api")
    if by == "hand-in":
        with pytest.raises(work.LocalRefusal, match="item_source_unclear"):
            work.submit_work(cfg, group, WRITER, work_id=wid)
    else:
        named = work.land_work(
            cfg, group, WRITER, work_id=wid, landed_sha=old, landed_repo="api"
        )
        assert not named["ok"] and not named["certified"], named["status"]
    # Once the root has the fix as well, both go through there.
    _git(api, "merge", "-q", "--ff-only", "fix")
    assert work.verify_work(cfg, group, WRITER, work_id=wid, use_cache=False)["ok"]
    _review(cfg, group, TARGET, int(time.time()))
    if by == "hand-in":
        assert work.submit_work(cfg, group, WRITER, work_id=wid)["ok"]
        done = closed()
    else:
        done = work.land_work(
            cfg, group, WRITER, work_id=wid, landed_sha=fix, landed_repo="api"
        )
    assert done["ok"] and done["certified"], done["reasons"]


def test_a_first_round_that_nobody_published_holds_the_second_one(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    _write(api, 1, "nine lines")
    _pushed(api)
    wid = ""
    for _ in "first", "second":
        wid = work.start_work(
            cfg, group, WRITER, ticket_key="DEMO-1", offline=True, raw_files=TARGET
        )["item"]["id"]
        if _head(group) == _git(api, "rev-parse", ORIGIN):
            _write(api, 0, "not published")
        held = work.done_work(cfg, group, WRITER, work_id=wid)
        assert not held["ok"] and "parity_ahead" in "".join(held["reasons"])
        work.done_work(
            cfg,
            group,
            WRITER,
            work_id=wid,
            unverified_close=True,
            unverified_reason="-",
        )


class _Day:
    """An item that is worked on in a task folder. The root is on the published line."""

    def __init__(self, cfg: paths.HarnessPaths, root: Path, task: Path) -> None:
        self.cfg, self.root, self.task, self.wid = cfg, root, task, ""
        _write(root / "api", 1, "nine lines")
        _pushed(root / "api")
        _git(root / "api", "worktree", "add", "-q", "-b", "topic", str(task / "api"))
        (task / "api/.venv").symlink_to(sys.prefix, target_is_directory=True)

    def begins(self, folder: Path) -> None:
        self.wid = work.start_work(
            self.cfg,
            folder,
            WRITER,
            ticket_key="DEMO-1",
            offline=True,
            raw_files=TARGET,
        )["item"]["id"]
        work.define_contract(
            self.cfg, folder, WRITER, work_id=self.wid, criteria=TESTED
        )

    def edits(self, line: int, said: str) -> str:
        return _write(self.task / "api", line, said)

    def changes(self, line: int, said: str) -> None:
        """Somebody else, on the line."""
        _write(self.root / "api", line, said)
        _pushed(self.root / "api")

    def publishes(self, tip: str, how: str = "squash") -> None:
        api = self.root / "api"
        if how == "copies":
            _git(api, "cherry-pick", "--no-commit", tip)
            _git(api, "commit", "-qm", "a copy")
            _pushed(api)
            return
        _merged_at_the_forge(api, tip, *([tip] if how == "merge" else []))
        _git(api, "merge", "-q", "--ff-only", ORIGIN)

    def proves(self, folder: Path) -> None:
        ran = work.verify_work(
            self.cfg, folder, WRITER, work_id=self.wid, use_cache=False
        )
        assert ran["ok"]
        _review(self.cfg, folder, TARGET, int(time.time()))

    def hands_in(self) -> None:
        self.proves(self.task)
        assert work.submit_work(self.cfg, self.task, WRITER, work_id=self.wid)["ok"]

    def closes(self, commit: str = "") -> dict[str, Any]:
        if not commit:
            return work.done_work(self.cfg, self.root, WRITER, work_id=self.wid)
        return work.land_work(
            self.cfg,
            self.root,
            WRITER,
            work_id=self.wid,
            landed_sha=commit,
            landed_repo="api",
        )


@pytest.mark.parametrize(
    "way, by",
    [
        ("squash", "done"),
        ("squash, then another line", "done"),
        ("squash", "hand-in"),
        ("squash", "commit"),
        ("merge", "done"),
        ("merge", "commit"),
        ("copies", "done"),
        ("a newer branch", "done"),
        ("a folder used before", "done"),
        ("a second round", "done"),
        ("a second round", "commit"),
    ],
)
def test_published_work_stays_published_when_the_same_line_changes_again(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, way: str, by: str
) -> None:
    """Git cannot merge the two any more. The task folder and its branch are still there."""
    day = _Day(cfg, group, tmp_path / "task")
    if way == "a folder used before":
        day.publishes(day.edits(0, "of another item"))
        day.changes(0, "changed again")
    day.begins(day.task)
    if way == "a folder used before":
        _git(day.task / "api", "switch", "-qc", "topic-2", ORIGIN)
    tip = day.edits(4, "the work")
    if way == "copies":
        day.publishes(tip, way)
        tip = day.edits(7, "more of it")
    elif way == "a newer branch":
        _git(day.task / "api", "switch", "-qc", "topic-2")
        day.begins(day.task)
        tip = day.edits(4, "the work, better")
    if by == "hand-in" or (by == "commit" and way != "a second round"):
        day.hands_in()
    day.publishes(tip, way)
    if way == "a second round":
        day.proves(group)
        assert day.closes()["certified"]
        day.begins(group)
    if way != "a newer branch":
        day.changes(1 if "another" in way else 4, "changed again")
    if by != "hand-in":
        day.proves(group)
    closed = day.closes(_head(group) if by == "commit" else "")
    assert closed["ok"] and closed["certified"], closed["reasons"]


@pytest.mark.parametrize(
    "way, by",
    [
        ("only a part", "done"),
        ("only a part", "commit"),
        ("taken back in the folder", "done"),
        ("taken back on the line", "done"),
        ("a state from before the start", "done"),
        ("a neighbour in the same file", "commit"),
    ],
)
def test_what_git_cannot_merge_holds_the_close_and_the_command_leads_to_the_certificate(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, way: str, by: str
) -> None:
    """Nothing shows that the line has had the latest state of the folder's file."""
    day = _Day(cfg, group, tmp_path / "task")
    api, wanted = day.task / "api", "changed again"
    if way == "a state from before the start":
        day.changes(4, "good")
        day.changes(4, "bad")
    day.begins(day.task)
    if way == "a neighbour in the same file":
        day.changes(7, "a neighbour's")
    tip = day.edits(4, "good" if "before" in way else "the work")
    if "before" in way:
        # Within one second it would be the very commit that the line has.
        _git(api, "commit", "-q", "--amend", "-m", "restored")
    if way == "only a part":
        day.publishes(tip)
        day.edits(7, "more of it")
    elif way == "taken back in the folder":
        day.publishes(tip, "copies")
        day.publishes(day.edits(4, "changed again"), "copies")
        day.edits(4, "the work")
        wanted = "the work"
    elif way == "a state from before the start":
        wanted = "good"
    if by == "commit":
        day.hands_in()
    if way in ("taken back on the line", "a neighbour in the same file"):
        day.publishes(tip)
    if way == "taken back on the line":
        day.changes(4, "4")
    if way in ("only a part", "taken back on the line", "a neighbour in the same file"):
        day.changes(4, "changed again")
    line = _head(group)
    day.proves(group)
    held = day.closes(line if by == "commit" else "")
    assert not held["ok"] and not held["certified"]
    [issue] = held["decision"]["parity"]["issues"]
    assert issue["code"] == "parity_item_unpublished"
    assert shlex.split(issue["next_command"]) == ["git", "-C", str(api), "merge", line]
    # Followed as it says: the merge, what belongs there, the hand-in and the close.
    rows = (group / "api/a.txt").read_text().splitlines()
    rows[4] = wanted
    rows[7] = "more of it" if way == "only a part" else rows[7]
    _joined(api, line, "\n".join(rows) + "\n")
    day.hands_in()
    *close, last = re.findall("close with `([^`]*)`", issue["message"])
    assert last == "harness work done"
    # A line from before the start cannot have had the work.
    assert len(close) == ("before" not in way)
    assert all(c.startswith("harness work land DEMO-1 ") and line in c for c in close)
    news = (api / "a.txt").read_text() != (group / "api/a.txt").read_text()
    if news:
        assert not day.closes(line)["ok"]
        _pushed(api)
    closed = day.closes("" if news else line)
    assert closed["ok"] and closed["certified"], closed["reasons"]


@pytest.mark.parametrize("by", ["the published commit", "the line"])
def test_a_hand_in_that_the_line_has_had_is_closed_by_its_own_commit(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, by: str
) -> None:
    """The line took it back and changed the same lines. A merge there puts that over the work."""
    day = _Day(cfg, group, tmp_path / "task")
    api = day.task / "api"
    day.begins(day.task)
    tip = day.edits(4, "the work")
    day.hands_in()
    day.publishes(tip, "merge")
    day.changes(4, "4")
    day.changes(4, "changed again")
    line = _head(group)
    day.proves(group)
    held = day.closes(line)
    assert not held["ok"]
    [issue] = held["decision"]["parity"]["issues"]
    assert "could not merge" not in issue["message"]
    assert f"{line} has had {tip}, and took it back" in issue["message"]
    assert f"--sha {tip}" in issue["next_command"]
    [merge] = re.findall("`(git [^`]*)` puts the version of", issue["message"])
    assert shlex.split(merge) == ["git", "-C", str(api), "merge", line]
    if by == "the line":
        _git(api, *shlex.split(merge)[3:])
        assert _head(day.task) == line
        day.hands_in()
    else:
        # The last run was on the line, so the close asks for one on this commit.
        asked = f"with api at {tip[:12]} checked out"
        assert asked in str(day.closes(tip)["reasons"])
        day.proves(day.task)
    closed = day.closes(line if by == "the line" else tip)
    assert closed["ok"] and closed["certified"], closed["reasons"]


def _joined(repo: Path, line: str, text: str) -> None:
    """A merge that stops at a conflict, and is finished by somebody who knows both sides."""
    with pytest.raises(subprocess.CalledProcessError) as stopped:
        _git(repo, "merge", line)
    assert stopped.value.returncode == 1 and "CONFLICT" in stopped.value.stdout
    (repo / "a.txt").write_text(text)
    _git(repo, "commit", "-qam", "joined")
    assert _git(repo, "rev-parse", "HEAD^2") == line


def test_the_printed_merge_leads_to_the_close_by_the_commit_that_is_deployed(
    cfg: paths.HarnessPaths,
    group: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The line had the work already. The merge is in no line, and is deployed nowhere."""
    here = _at_the_command_line(monkeypatch, group)
    _deployed_in_stage(group)
    day = _Day(cfg, group, tmp_path / "task")
    day.begins(day.task)
    day.changes(7, "a neighbour's")
    tip = day.edits(4, "the work")
    day.hands_in()
    day.publishes(tip)
    day.changes(4, "changed again")
    line, now = _head(group), int(time.time())
    day.proves(group)
    _evaluated(cfg, group, _walked(cfg, group, day.wid, line, now), now)
    asked = ["work", "land", day.wid, "--sha", line, "--repo", "api", *here]
    assert harness_cli.main(asked) == 3
    said = capsys.readouterr().out
    assert f"git -C {day.task / 'api'} merge {line}" in said
    [close] = set(re.findall("close with `(harness work land [^`]*)`", said))
    _joined(day.task / "api", line, (group / "api/a.txt").read_text())
    day.hands_in()
    # A close that names nothing means the merge.
    assert "deployment_" in str(day.closes()["reasons"])
    capsys.readouterr()
    assert harness_cli.main(shlex.split(close)[1:]) == 0
    assert "OK [CERTIFIED]" in capsys.readouterr().out


def _second_round(day: _Day, *, fixed_in: Path, fixed_first: bool = False) -> str:
    """The first round is certified in the root. The item is opened again for a fix, or after it."""
    day.begins(day.root)
    day.changes(4, "the first round")
    day.proves(day.root)
    assert day.closes()["certified"]
    first = _head(day.root)
    _git(day.task / "api", "merge", "-q", "--ff-only", first)
    if fixed_first:
        _write(fixed_in / "api", 4, "the fix")
    day.begins(day.root)
    if fixed_in == day.task:
        day.begins(day.task)
    if not fixed_first:
        _write(fixed_in / "api", 4, "the fix")
    return first


def _tidied(day: _Day) -> None:
    _git(day.root / "api", "worktree", "remove", "--force", str(day.task / "api"))
    _git(day.root / "api", "branch", "-q", "-D", "topic")


@pytest.mark.parametrize("by", ["done", "hand-in", "commit"])
def test_a_second_round_that_is_tidied_up_is_not_certified_by_the_commit_of_the_first(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, by: str
) -> None:
    """The fix is published, its folder and its branch are gone, and the root was not updated."""
    day = _Day(cfg, group, tmp_path / "task")
    first = _second_round(day, fixed_in=day.task)
    _pushed(day.task / "api")
    fix = _git(group / "api", "rev-parse", ORIGIN)
    _tidied(day)
    if by == "hand-in":
        assert work.submit_work(cfg, group, WRITER, work_id=day.wid)["ok"]
    closed = day.closes(first if by == "commit" else "")
    assert closed["ok"] and not closed["certified"]
    newer = f"work_elsewhere: {ORIGIN} of api at commit {fix[:12]} has newer changes"
    [why] = [said for said in _why(closed["decision"]) if said.startswith(newer)]
    # A closed item takes no new run, so the way on begins with opening it.
    assert re.findall("`([^`]*)`", why) == ["harness work start --ticket DEMO-1"]
    [said] = [
        w["message"]
        for w in closed["decision"]["parity"]["warnings"]
        if "has newer changes" in w["message"]
    ]
    [update] = [shlex.split(way) for way in re.findall("`([^`]*)`", said)]
    day.begins(group)
    assert update[:3] == ["git", "-C", str(group / "api")]
    _git(group / "api", *update[3:])
    day.proves(group)
    assert work.submit_work(cfg, group, WRITER, work_id=day.wid)["ok"]
    done = day.closes()
    assert done["ok"] and done["certified"], done["reasons"]


def test_a_third_round_is_not_certified_by_the_commit_of_the_first(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path
) -> None:
    """Nobody ever updated the root. Its tests ran again, and its review of the first round still stands."""
    day = _Day(cfg, group, tmp_path / "task")
    _second_round(day, fixed_in=day.task)
    _pushed(day.task / "api")
    day.hands_in()
    assert day.closes()["certified"]
    day.begins(day.root)
    day.begins(day.task)
    day.edits(4, "the next fix")
    _pushed(day.task / "api")
    _tidied(day)
    ran = work.verify_work(cfg, group, WRITER, work_id=day.wid, use_cache=False)
    assert ran["ok"]
    closed = day.closes()
    assert closed["ok"] and not closed["certified"]
    [why, *_] = [w for w in _why(closed["decision"]) if "has newer changes" in w]
    assert _git(group / "api", "rev-parse", "--short=12", ORIGIN) in why


@pytest.mark.parametrize("later", [False, True], ids=["alone", "a peer went on"])
@pytest.mark.parametrize("first", ["the ticket", "the fix"])
def test_a_second_round_in_the_root_is_certified_whoever_goes_on_with_the_file(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, later: bool, first: str
) -> None:
    """What was tested and reviewed is of this round. What comes after it is as good or bad as in the first.

    M-39: often the fix comes first, and then the ticket. So the opening finds it there.
    """
    day = _Day(cfg, group, tmp_path / "task")
    _second_round(day, fixed_in=group, fixed_first=first == "the fix")
    _pushed(group / "api")
    day.proves(group)
    if later:
        _git(day.task / "api", "merge", "-q", "--ff-only", ORIGIN)
        day.edits(4, "somebody else's")
        _pushed(day.task / "api")
    _tidied(day)
    closed = day.closes()
    assert closed["ok"] and closed["certified"], _why(closed["decision"])


@pytest.mark.parametrize("later", [False, True], ids=["left alone", "a peer went on"])
def test_a_repository_that_the_second_round_does_not_touch_is_as_old_as_the_first(
    cfg: paths.HarnessPaths, group: Path, later: bool
) -> None:
    """The fix is in one of the item's two repositories. Nobody says whose the newer change in the other is."""
    _second_member(group)
    api, web, at = group / "api", group / "web", int(time.time())

    def proved() -> str:
        wid = _proved(cfg, group, at, files=BOTH, ticket="DEMO-1")
        _review(cfg, group, BOTH, at)
        return wid

    for repo in api, web:
        _pushed(repo)
    wid = proved()
    assert work.done_work(cfg, group, WRITER, work_id=wid)["certified"]
    work.start_work(
        cfg, group, WRITER, ticket_key="DEMO-1", offline=True, raw_files=BOTH
    )
    (api / "a.txt").write_text("the fix")
    _git(api, "commit", "-qam", "the fix")
    _pushed(api)
    if later:
        _git(web, "switch", "-q", "--detach")
        (web / "b.txt").write_text("a peer's")
        _git(web, "commit", "-qam", "a peer's")
        _pushed(web)
        _git(web, "switch", "-q", "main")
    assert proved() == wid
    closed = work.done_work(cfg, group, WRITER, work_id=wid)
    assert closed["ok"] and closed["certified"] is not later, _why(closed["decision"])
    assert not later or f"{ORIGIN} of web at commit" in _why(closed["decision"])[0]


@pytest.mark.parametrize("round_", ["the second", "the first, given up"])
def test_a_round_that_nobody_published_holds_the_close_where_the_line_has_more(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path, round_: str
) -> None:
    day = _Day(cfg, group, tmp_path / "task")
    if round_ == "the second":
        _second_round(day, fixed_in=group)
    else:
        day.begins(group)
        _write(group / "api", 4, "given up")
        work.done_work(
            cfg,
            group,
            WRITER,
            work_id=day.wid,
            unverified_close=True,
            unverified_reason="not now",
        )
        day.begins(group)
    day.edits(7, "a peer's")
    _pushed(day.task / "api")
    _tidied(day)
    day.proves(group)
    held = day.closes()
    assert not held["ok"], _why(held["decision"])
    assert "parity_item_unpublished" in "".join(held["reasons"])


def test_work_from_behind_the_line_is_certified_once_it_joined_it(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    first = _write(api, 1, "nine lines")
    _write(api, 0, "somebody else's")
    _pushed(api)
    _git(api, "reset", "-q", "--hard", first)
    wid = work.start_work(
        cfg, group, WRITER, title="Behind", offline=True, raw_files=TARGET
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=TESTED)
    _write(api, 8, "the work")
    _git(api, "merge", "-q", "--no-edit", ORIGIN)
    _pushed(api)
    _tested_and_reviewed(cfg, group, wid, published := _head(group))
    closed = work.land_work(
        cfg, group, WRITER, work_id=wid, landed_sha=published, landed_repo="api"
    )
    assert closed["ok"] and closed["certified"], closed["reasons"]


def test_an_item_that_is_started_after_its_work_was_published_is_certified(
    cfg: paths.HarnessPaths, group: Path, tmp_path: Path
) -> None:
    """The folder is behind, and nothing was done since. So nothing else can be meant."""
    api, aside = group / "api", tmp_path / "aside"
    first = _write(api, 1, "nine lines")
    published = _write(api, 8, "the work")
    _pushed(api)
    _git(api, "reset", "-q", "--hard", first)
    _git(api, "worktree", "add", "-q", "--detach", str(aside / "api"))
    (aside / "api/.venv").symlink_to(sys.prefix, target_is_directory=True)
    wid = work.start_work(
        cfg, group, WRITER, title="Late", offline=True, raw_files=TARGET
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=TESTED)
    _tested_and_reviewed(cfg, aside, wid, published)
    closed = work.land_work(
        cfg, group, WRITER, work_id=wid, landed_sha=published, landed_repo="api"
    )
    assert closed["ok"] and closed["certified"], closed["reasons"]


def test_a_start_writes_down_the_line_of_each_repository_that_has_one(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)

    def written() -> dict[str, Any]:
        work.start_work(
            cfg, group, WRITER, ticket_key="DEMO-1", offline=True, raw_files=BOTH
        )
        with work.open_db(cfg, group) as db:
            (wrote,) = db.execute(
                "SELECT meta_json FROM work_events WHERE kind='start' ORDER BY id DESC"
            ).fetchone()
        return json.loads(wrote)

    # Neither of them has a remote.
    assert written()["lines"] == {}
    # An open item that is started once more goes on with the same work.
    _pushed(group / "api")
    assert "lines" not in written()
    with work.open_db(cfg, group) as db:
        (wid,) = db.execute("SELECT id FROM work_items").fetchone()
    work.done_work(cfg, group, WRITER, work_id=wid)
    before = _head(group)
    _git(group / "api", "commit", "-q", "--allow-empty", "-m", "not published")
    again = written()
    assert again["lines"] == {"api": before}
    assert again["heads"]["api"] == [_head(group)]


def test_a_repository_that_is_left_out_of_a_second_round_keeps_the_line_of_the_first(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both folders are behind their line, and only one of the two gets another commit there."""
    _second_member(group)
    was = {name: _head(group, name) for name in ("api", "web")}

    def published(name: str) -> str:
        _git(group / name, "commit", "-q", "--allow-empty", "-m", "published")
        _pushed(group / name)
        return _head(group, name)

    def started(files: list[str]) -> str:
        return work.start_work(
            cfg, group, WRITER, ticket_key="DEMO-1", offline=True, raw_files=files
        )["item"]["id"]

    line = {name: published(name) for name in was}
    for name, head in was.items():
        _git(group / name, "reset", "-q", "--hard", head)
    wid = started(BOTH)
    assert work.done_work(cfg, group, WRITER, work_id=wid)["ok"]
    newer = published("api")
    assert started(["api/a.txt"]) == wid
    judge, before = work_scope.close_projection, list[work_scope.StartHeads]()

    def watched(*args: Any, **kwargs: Any) -> dict[str, Any]:
        before.append(kwargs["starts"])
        return judge(*args, **kwargs)

    monkeypatch.setattr(work_scope, "close_projection", watched)
    work.done_work(cfg, group, WRITER, work_id=wid)
    assert before[0] == {"api": [was["api"], newer], "web": [was["web"], line["web"]]}


@pytest.mark.parametrize("again", [False, True], ids=["first round", "second round"])
def test_newer_changes_on_the_line_count_for_an_item_that_was_opened_again(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    again: bool,
) -> None:
    here, api = _at_the_command_line(monkeypatch, group), group / "api"
    at = int(time.time())
    wid = _proved(cfg, group, at, ticket="DEMO-1")
    _review(cfg, group, TARGET, at)
    _pushed(api)
    if again:
        assert work.done_work(cfg, group, WRITER, work_id=wid)["certified"]
        work.start_work(cfg, group, WRITER, ticket_key="DEMO-1", offline=True)
    # The fix comes from a folder that nobody told the harness about.
    other = group.parent / "other"
    _git(api, "worktree", "add", "-qb", "other", str(other))
    (other / "a.txt").write_text("the fix")
    _git(other, "commit", "-qam", "the fix")
    _pushed(other)
    closed = work.done_work(cfg, group, WRITER, work_id=wid)
    assert closed["ok"] and closed["certified"] is not again, closed["reasons"]
    if not again:
        # A peer went on with the file. What was done here is as good as before.
        return
    [why] = _why(closed["decision"])
    newer = (
        f"refs/remotes/origin/main of api at commit {_head(other.parent, 'other')[:12]}"
    )
    assert why.startswith(f"work_elsewhere: {newer} has newer changes")
    [said] = [
        w["message"]
        for w in closed["decision"]["parity"]["warnings"]
        if w["code"] == "parity_work_elsewhere"
    ]
    assert "'a.txt'" in said
    # Once the folder has the fix, the run of the first round says nothing of it.
    [update] = [shlex.split(way) for way in re.findall("`([^`]*)`", said)]
    assert update[:3] == ["git", "-C", str(api)]
    _git(api, *update[3:])
    assert harness_cli.main(["work", "done", wid, *here]) == 3
    assert "is for another tree of api" in capsys.readouterr().out


def _worked_elsewhere(
    patch: pytest.MonkeyPatch,
    *places: work_scope.WorkElsewhere,
    at_the_close: bool = False,
) -> None:
    """These places of the item's work are not shown to be in what a close judges that nobody named a commit for.

    `at_the_close`: only once it is known which line the item goes to.
    """
    # Another call takes the place of an earlier one.
    projection = inspect.unwrap(work_scope.close_projection)

    @functools.wraps(projection)
    def checked(*given: Any, **named: Any) -> dict[str, Any]:
        answer = projection(*given, **named)
        named_commit = named.get("landed") or named.get("chosen")
        if not named_commit and (named.get("by_commit") or not at_the_close):
            answer["work_elsewhere"] = list(places)
        return answer

    patch.setattr(work_scope, "close_projection", checked)


WORKED_IN = {
    "published": (
        work_scope.WorkElsewhere("api", "published", "1a2b3c4d5e6f" + "0" * 28, "feat"),
        "work_elsewhere: more of this item's work is in feat of api at commit 1a2b3c4d5e6f.",
    ),
    "unpublished": (
        work_scope.WorkElsewhere("api", "unpublished", "2b" * 20, "side"),
        "work_elsewhere: changes that are not published are in side of api at commit"
        " 2b2b2b2b2b2b. Nobody said whether they are this item's work.",
    ),
    "gone": (
        work_scope.WorkElsewhere("api", "gone", "", ""),
        "source_gone: the item was also worked on in a checkout of api, gone since.",
    ),
}


@pytest.mark.parametrize("at_the_close", [False, True])
@pytest.mark.parametrize("why", [*WORKED_IN])
def test_work_that_is_not_shown_to_be_in_what_is_judged_certifies_nothing(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    why: str,
    at_the_close: bool,
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    now = int(time.time())
    wid = _proved(cfg, group, now)
    _review(cfg, group, TARGET, now)
    assert _state(_decide(cfg, group, wid, now)) == "certified"
    place, begins = WORKED_IN[why]
    _worked_elsewhere(monkeypatch, place)
    # Everything else holds, so this is the only thing it lacks.
    page = _decide(cfg, group, wid, now)
    assert _state(page) == "verified"
    [line] = _why(page)
    # What is not published stays so whichever commit is named.
    publish = why == "unpublished"
    named = f"`harness work land {wid} --sha <commit>`."
    ends = f"all of it: `harness work submit {wid}`."
    assert line.startswith(begins)
    assert line.endswith(ends if publish else f"name its commit: {named}")
    assert ("publish what belongs to the item, then hand it in" in line) == publish
    assert (f"hand the item in from it (`harness work submit {wid}`), or" in line) == (
        not publish
    )
    # Several places are one line, and every cause is told.
    many = [place._replace(branch=f"b{n}") for n in range(1000)]
    _worked_elsewhere(monkeypatch, *many, *(p for p, _ in WORKED_IN.values()))
    lines = _why(_decide(cfg, group, wid, now))
    codes = ["work_elsewhere", "work_elsewhere", "source_gone"]
    assert [x.split(":")[0] for x in lines] == codes
    assert (
        re.search(r" and 99[56] more", " ".join(lines)) and max(map(len, lines)) < 900
    )
    # Somebody who names the commit has said which work is meant.
    by_name = _decide(cfg, group, wid, now, landed={"api": _head(group)})
    assert _state(by_name) == "certified"
    # Also where only the close itself sees it, which knows the line the item goes to.
    _worked_elsewhere(monkeypatch, place, at_the_close=at_the_close)
    assert (_state(_decide(cfg, group, wid, now)) == "certified") == at_the_close
    capsys.readouterr()
    assert harness_cli.main(["work", "done", wid, *here]) == 0, capsys.readouterr()
    printed = capsys.readouterr().out
    assert "VERIFIED, not certified" in printed and begins in printed
    # It is closed by then, and nothing is handed in for a closed item.
    again = f"then close it again: `harness work done {wid}`."
    assert "harness work submit" not in printed
    assert (again if publish else named) in printed
    with work.open_db(cfg, group) as db:
        row = db.execute("SELECT status, certified FROM work_items WHERE id=?", (wid,))
        assert tuple(row.fetchone()) == ("done", 0)


@pytest.mark.parametrize(
    ("older", "says"),
    [
        ("only its branch, gone", "source_gone: "),
        ("its submodule, landed since", "work_elsewhere: more of this item's work"),
    ],
)
def test_an_item_of_an_older_version_closes_and_says_what_is_not_shown(
    cfg: paths.HarnessPaths, tmp_path: Path, older: str, says: str
) -> None:
    root, sub = tmp_path / "root", tmp_path / "comp"
    for repo in (sub, root):
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        (repo / "a.txt").write_text("content")
        _git(repo, "add", "--", "a.txt")
        _git(repo, "commit", "-qm", "base")
    local = ("-c", "protocol.file.allow=always")
    _git(root, *local, "submodule", "add", "-q", str(sub), "comp")
    _git(root, "commit", "-qm", "with a submodule")
    _pushed(root)
    file, wrote = "a.txt", ("{}", "wt", "topic")
    if "submodule" in older:
        # Worked on in a task, and published. The root has not fetched it.
        task = tmp_path / "task"
        _git(root, "worktree", "add", "-q", "-b", "topic", str(task))
        (sub / "a.txt").write_text("the work")
        _git(sub, "commit", "-qam", "work")
        pointer = f"160000,{_git(sub, 'rev-parse', 'HEAD')},comp"
        _git(task, "update-index", "--cacheinfo", pointer)
        _git(task, "commit", "-qm", "work")
        _pushed(task)
        at = {"checkout": str(task / "comp"), "branch": "topic", "commit": ""}
        file, wrote = "comp/a.txt", (json.dumps({"comp": [at]}), "root", "")
    wid = work.start_work(
        cfg, root, WRITER, title="Older", offline=True, raw_files=[file]
    )["item"]["id"]
    # As that version wrote it, and at the start it wrote down neither commits nor a line.
    with work.open_db(cfg, root, write=True) as db:
        db.execute(
            "UPDATE work_items SET scope_json=?, checkout=?, branch=? WHERE id=?",
            (*wrote, wid),
        )
        db.execute(
            "UPDATE work_events SET meta_json=json_remove(meta_json, '$.heads', '$.lines')"
            " WHERE work_id=? AND kind='start'",
            (wid,),
        )
    page = _decide(cfg, root, wid, int(time.time()))
    closed = work.done_work(cfg, root, WRITER, work_id=wid)
    assert closed["ok"] and not closed["certified"], closed["reasons"]
    # The page said the same before.
    for said in (page, closed["decision"]):
        assert [x for x in _why(said) if x.startswith(says)], _why(said)


def test_a_fix_after_a_rejected_hand_in_is_judged_once_it_is_handed_in(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _item_of(cfg, group, TARGET)
    _checked(cfg, group, wid)
    first = _head(group)
    assert work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=TARGET)["ok"]
    now = int(time.time())
    _review(cfg, group, TARGET, now, verdict="fail")
    (group / "api/a.txt").write_text("the fix")
    _git(group / "api", "commit", "-qam", "the fix")
    _checked(cfg, group, wid)
    refused = _decide(cfg, group, wid, now)
    about, *rest = refused["reasons"]
    assert about.startswith("judged_as_handed_in: ") and first[:12] in about
    assert any(line.startswith("evaluation_rejected: ") for line in rest)
    # A close that names the fix is about the fix, and so is one after a new hand-in.
    by_name = _decide(cfg, group, wid, now, landed={"api": _head(group)})
    assert by_name["ok"] and not by_name["judged_at"], by_name["reasons"]
    assert f"`harness work submit {wid}`" in about
    assert work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=TARGET)["ok"]
    again = _decide(cfg, group, wid, now)
    assert again["ok"] and not again["judged_at"], again["reasons"]


def test_each_repository_of_an_item_is_judged_as_it_was_handed_in(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    wid = _handed_in(cfg, group, BOTH)
    at = {member: _head(group, member) for member in ("api", "web")}
    for name in BOTH:
        (group / name).write_text("later")
        _git((group / name).parent, "commit", "-qam", "later")
    page = _decide(cfg, group, wid, int(time.time()))
    assert page["ok"], page["reasons"]
    both = " and ".join(f"{member} at commit {at[member][:12]}" for member in at)
    assert both in page["judged_at"]
    # A landing names the commit of one, and is told what the other is judged by.
    held = _decide(
        cfg, group, wid, int(time.time()), landed={"api": _head(group, "api")}
    )
    assert held["elsewhere"] == {
        "web": "the item has to be ready there too, as it was handed in or landed at"
        f" commit {at['web'][:12]}"
    }
    assert (
        at["web"][:12] in held["judged_at"]
        and at["api"][:12] not in (held["judged_at"])
    )


def test_a_hand_in_of_one_repository_hands_in_the_others_as_they_are_too(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    wid = _handed_in(cfg, group, BOTH)
    (group / "web/b.txt").write_text("the second part")
    _git(group / "web", "commit", "-qam", "the second part")
    _checked(cfg, group, wid)
    # Only the first one is named. The hand-in judges the whole item all the same.
    assert work.submit_work(cfg, group, WRITER, work_id=wid, raw_paths=TARGET)["ok"]
    now = int(time.time())
    _review(cfg, group, ["web/b.txt"], now, verdict="fail")
    decided = _decide(cfg, group, wid, now + 1)
    tree = receipts.git_tree_sha_for_commit(group / "web")
    assert decided["certification"]["basis"]["trees"]["web"] == tree
    assert not decided["judged_at"]
    assert any(r.startswith("evaluation_rejected:") for r in decided["reasons"])


@pytest.mark.parametrize("deployed", [False, True], ids=["plain", "deployed"])
def test_nothing_is_decided_where_the_commit_that_was_handed_in_is_gone(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    deployed: bool,
) -> None:
    api = group / "api"
    base = _head(group)
    (api / "a.txt").write_text("handed in")
    _git(api, "commit", "-qam", "handed in")
    wid, lost = _handed_in(cfg, group, TARGET), _head(group)
    now = int(time.time())
    with monkeypatch.context() as patch:

        def unread(*_: object) -> dict[str, str]:
            raise HarnessError("parity_scan_failed")

        patch.setattr(work_scope, "results", unread)
        assert _decide(cfg, group, wid, now)["reasons"] == [
            "live_tree_resolution_failed: which commit this item was handed in or landed"
            " with could not be read (parity_scan_failed). Nothing was decided. Run the"
            " command again."
        ]
    _git(api, "reset", "-q", "--soft", base)
    _git(api, "commit", "-qm", "the same, made again")
    (api / ".git/objects" / lost[:2] / lost[2:]).unlink()
    if deployed:
        # Which lines have a commit is asked only of one that is here.
        _follows(api, "main", "stage")
        asks = f'[land.environments.stage]\nbase_url = "{APP}"\n'
        _settings(group, asks + 'require_deployed_on = ["origin/stage"]\n')
        with pytest.raises(work.LocalRefusal) as refused:
            _closed_on_screen(cfg, group, wid, lost)
        assert refused.value.code == "invalid_landed_sha"
    for decided, kept in (
        (_decide(cfg, group, wid, now), ""),
        (_closed_on_screen(cfg, group, wid), " --keep-resources"),
    ):
        assert not decided["ok"]
        assert decided["reasons"] == [
            f"handed_in_commit_gone: this item was handed in with commit {lost[:12]} of"
            " api, and Git does not have it any more, so nothing was decided. Close the"
            f" item by the commit that has the work: `harness work land {wid} --sha"
            f" <commit>{kept}`."
        ]
    closed = _closed_on_screen(cfg, group, wid, _head(group))
    assert [r.split(":")[0] for r in closed["reasons"][:1]] == (
        ["deployment_unproven"] if deployed else []
    )
    assert closed["ok"] != deployed


@pytest.mark.parametrize("what", ["a file more", "the reviewer's own hand-in"])
def test_a_hand_in_is_judged_as_the_item_it_will_leave(
    cfg: paths.HarnessPaths, group: Path, what: str
) -> None:
    now = int(time.time())
    wid = _by_hand(cfg, group, TARGET, now)
    _review(cfg, group, TARGET, now + 1, verdict="fail")
    _review(cfg, group, TARGET, now + 2)
    assert _decide(cfg, group, wid, now + 3)["ok"]
    # The pass was given one file, by somebody who had no hand in the item.
    more = [*TARGET, "api/a"] if what == "a file more" else TARGET
    who = WRITER if what == "a file more" else EVALUATOR
    radar.release_paths(cfg, group, WRITER.thread_id, None)

    def hand_in(at: int) -> dict[str, Any]:
        return work.submit_work(
            cfg,
            group,
            who,
            work_id=wid,
            raw_paths=more,
            allow_cross_thread=who is EVALUATOR,
            now=at,
        )

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]

    before = item()
    refused = hand_in(now + 4)
    assert not refused["ok"]
    assert "evaluation_rejected" in refused["decision"]["reasons"][0]
    assert item() == before
    # A pass that covers what is handed in, by a third party, is what it takes.
    judge = radar.Actor("another-evaluator", "claude", True)
    _review(cfg, group, more, now + 5, reviewer=judge)
    if who is WRITER:
        assert hand_in(now + 6)["ok"] and item()["files"] == sorted(more)
        assert _decide(cfg, group, wid, now + 7)["ok"]


def test_a_link_is_judged_where_it_lies_and_where_it_leads(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    api, web, path = group / "api", group / "web", group / "api/a.txt"
    # The file it will lead to has a test of its own.
    for name in ("common.py", "pytest.ini"):
        (web / name).write_bytes((api / name).read_bytes())
    _git(web, "add", "--", "common.py", "pytest.ini")
    _git(web, "commit", "-qm", "a test")
    settings = group / ".harness.toml"
    settings.write_text(
        settings.read_text()
        .replace("mappings]\n", 'mappings]\n"web/b.txt" = ["web/common.py"]\n')
        .replace("[verify.commands.api]", "[verify.commands.web]")
        + "[verify.commands.api]\n"
        + settings.read_text().split("[verify.commands.api]\n")[1]
    )
    (web / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (web / ".git/info/exclude").write_text(".venv\n")
    now = int(time.time())
    wid = _proved(cfg, group, now)
    assert _decide(cfg, group, wid, now)["ok"]
    path.unlink()
    path.symlink_to("../web/b.txt")
    _git(api, "commit", "-qm", "a link", "--", "a.txt")
    # Somebody rejects the tree that has the link, for another file in it.
    _review(cfg, group, ["api/common.py"], now + 1, verdict="fail")
    refused = _decide(cfg, group, wid, now + 2)
    assert "evaluation_rejected" in " ".join(refused["reasons"])
    assert set(refused["certification"]["basis"]["trees"]) == {"api", "web", "api,web"}
    # The item can still be proved: a run of the file records where the link leads.
    ran = verify.verify_changed(
        cfg, group, WRITER, TARGET, use_cache=False, retry_flaky=False
    )["receipt"]
    assert ran["ok"] and ran["targets"] == ["web/b.txt"], ran["steps"]
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=ran["receipt_id"],
        ok=True,
        now=now + 3,
    )
    _review(cfg, group, TARGET, now + 4)
    closed = _decide(cfg, group, wid, now + 5)
    assert closed["ok"] and _state(closed) == "certified", closed["reasons"]


def test_a_commit_that_landed_closes_nothing_while_the_other_repository_is_unreadable(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _second_member(group)
    wid = _by_hand(cfg, group, BOTH, int(time.time()))
    commit = _head(group)
    # Git finds the commit in one repository and then cannot read the other checkout.
    index = group / "web/.git/index"
    index.write_bytes(b"not an index")

    def close(*more: str) -> tuple[int, str, str]:
        capsys.readouterr()
        asked = ["work", "land", wid, "--sha", commit[:12], *more, *here]
        code = harness_cli.main(asked)
        item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
        return code, item["status"], item["landed_sha"]

    code, status, landed = close()
    said = capsys.readouterr()
    assert (code, landed) == (3, "") and not work.is_closed({"status": status})
    assert "live_tree_resolution_failed: {'repo': 'web'" in said.out
    assert "error" not in said.err
    # Closed without proof it records the commit by its full ID, as every other close.
    assert close("--unverified-close", "--reason", "read by hand") == (
        0,
        "closed_unverified",
        commit,
    )


@pytest.mark.parametrize(
    "typed",
    ["{id}", "{id:.12}", "{ID:.12}", " {id:.7} "],
    ids=["full", "short", "in capitals", "with spaces around it"],
)
def test_a_landed_commit_is_recorded_by_its_full_id(
    cfg: paths.HarnessPaths, group: Path, typed: str
) -> None:
    wid = _by_hand(cfg, group, TARGET, 1000)
    commit = _head(group)
    landed = work.land_work(
        cfg,
        group,
        WRITER,
        work_id=wid,
        landed_sha=typed.format(id=commit, ID=commit.upper()),
        now=1005,
    )
    assert landed["ok"] and landed["landed_sha"] == commit
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["landed_sha"] == commit


@pytest.mark.parametrize(
    "name",
    [
        "main",
        "HEAD",
        "@",
        "v1",
        "v2",
        "main~0",
        "{id}~1",
        "v1-1-g{id}",
        "{own}",
        "{id:.1}",
        "{id:.3}",
    ],
)
def test_a_name_for_a_commit_is_refused_with_the_id_to_use(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    _second_member(group)
    api = group / "api"
    first = _head(group)
    _git(api, "tag", "v1")
    (api / "a.txt").write_text("a second commit")
    _git(api, "commit", "-qam", "second")
    _git(
        api,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.test",
        "tag",
        "-am",
        "2",
        "v2",
    )
    commit = _head(group)
    # A branch called like the short ID of a commit, and on another one.
    _git(api, "branch", first[:8], commit)
    # A branch called like the start of its own commit's ID, too short to be one.
    if name in ("{id:.1}", "{id:.3}"):
        _git(api, "branch", name.format(id=commit), commit)
    name = name.format(id=commit[:8], own=first[:8])
    meant = first if name in ("v1", f"{commit[:8]}~1") else commit
    wid = _by_hand(cfg, group, BOTH, int(time.time()))
    capsys.readouterr()
    assert harness_cli.main(["work", "land", wid, "--sha", name, *here]) == 1
    said = capsys.readouterr()
    assert "error code=landed_sha_is_a_name" in said.err
    ways = f"`--sha {meant}` (api)"
    if name in ("main", "HEAD", "@", "main~0"):
        # The other repository has the same name, on a commit of its own.
        ways += f", or `--sha {_head(group, 'web')}` (web)"
    assert said.out.strip() == (
        "This is a name and not a commit's ID, and what a name means can change. Give"
        f" the ID: {ways}. The item can also be closed without a commit: `harness work done {wid}`."
    )
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["status"] != "landed" and not item["landed_sha"]


def test_a_short_id_that_begins_more_than_one_commit_places_none(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    who = "committer t <t@example.test> {} +0000\n"
    history = "".join(
        f"commit refs/heads/many\n{who.format(1000 + n)}data 0\n\n" for n in range(900)
    )
    subprocess.run(
        ["git", "-C", str(api), "fast-import", "--quiet"],
        input=history.encode(),
        check=True,
        timeout=60,
    )
    seen: dict[str, str] = {}
    pair: tuple[str, str] | None = None
    for commit in _git(api, "rev-list", "many").splitlines():
        if commit[:4] in seen:
            pair = (seen[commit[:4]], commit)
            break
        seen[commit[:4]] = commit
    assert pair is not None
    wid = _by_hand(cfg, group, TARGET, 1000)
    with pytest.raises(work.LocalRefusal) as unclear:
        work.land_work(
            cfg, group, WRITER, work_id=wid, landed_sha=pair[0][:4], now=1005
        )
    assert unclear.value.code == "invalid_landed_sha"
    assert "exactly one commit with this ID" in unclear.value.said
    # A branch of that name makes Git choose one of them. The ID still names both.
    _git(api, "branch", pair[0][:4], pair[0])
    with pytest.raises(work.LocalRefusal) as named:
        work.land_work(
            cfg, group, WRITER, work_id=wid, landed_sha=pair[0][:4], now=1006
        )
    assert named.value.code == "landed_sha_is_a_name"
    assert f"`--sha {pair[0]}` (api)" in named.value.said


def test_a_landed_commit_whose_tree_is_gone_is_refused_with_the_items_id(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    wid = _by_hand(cfg, group, TARGET, int(time.time()))
    commit = _head(group)

    # Git names the commit, and a moment later has no tree for it.
    def gone(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(receipts, "git_tree_sha_for_commit", gone)
    capsys.readouterr()
    assert harness_cli.main(["work", "land", wid, "--sha", commit, *here]) == 1
    said = capsys.readouterr()
    assert "error code=invalid_landed_sha" in said.err and f"work_id={wid}" in said.err
    assert f"closed without a commit: `harness work done {wid}`." in said.out


def _by_hand(cfg: paths.HarnessPaths, root: Path, files: list[str], now: int) -> str:
    """An item whose one criterion is met by an entry made by hand."""
    wid = work.start_work(
        cfg,
        root,
        WRITER,
        title=f"By hand {now}",
        offline=True,
        raw_files=files,
        now=now,
    )["item"]["id"]
    work.define_contract(
        cfg,
        root,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Looked at", "proof_class": "manual"}],
        now=now,
    )
    work.record_proof_attempt(
        cfg,
        root,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        note="Read it through",
        # An entry by hand says which tree it was made for: the item's, as it lies there.
        candidate_sha=receipts.workspace_live_repo_trees(root, files)[1],
        ok=True,
        now=now,
    )
    return wid


def test_a_commit_that_two_repositories_both_have_is_judged_in_the_items_own(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "twins"
    commit = _twins(root)
    # The item lies in the second repository. The first one has the same commit.
    wid = _by_hand(cfg, root, ["docs/a.txt"], 1000)
    landed = work.land_work(
        cfg,
        root,
        WRITER,
        work_id=wid,
        landed_sha=commit,
        release_resources=False,
        now=1001,
    )
    assert landed["ok"], landed["reasons"]
    assert sorted(landed["decision"]["certification"]["basis"]["trees"]) == ["docs"]
    # An item in both: nothing says in which one it landed, also while each is on it.
    both = _by_hand(cfg, root, ["api/a.txt", "docs/a.txt"], 1002)
    for landed_sha in (commit, commit[:12]):
        with pytest.raises(HarnessError) as unclear:
            work.land_work(
                cfg, root, WRITER, work_id=both, landed_sha=landed_sha, now=1003
            )
        assert unclear.value.code == "ambiguous_landed_sha"
    # Who landed it knows where.
    whole = work.land_work(
        cfg,
        root,
        WRITER,
        work_id=both,
        landed_sha=commit,
        landed_repo="docs",
        release_resources=False,
        now=1003,
    )
    assert whole["ok"], whole["reasons"]
    assert sorted(whole["decision"]["certification"]["basis"]["trees"]) == [
        "api",
        "api,docs",
        "docs",
    ]
    # A commit that lies in neither of the item's repositories is refused by name,
    other = _by_hand(cfg, root, ["docs/a.txt"], 1004)
    (root / "api/a.txt").write_text("moved on")
    _git(root / "api", "commit", "-qam", "only here")
    with pytest.raises(HarnessError) as outside:
        work.land_work(
            cfg, root, WRITER, work_id=other, landed_sha=_head(root), now=1005
        )
    assert outside.value.code == "invalid_landed_sha"
    # A name that starts like an option is read as a name, and names no commit.
    with pytest.raises(HarnessError) as optionlike:
        work.land_work(cfg, root, WRITER, work_id=other, landed_sha="--all", now=1005)
    assert optionlike.value.code == "invalid_landed_sha"
    # and one that both have cannot be told apart, on it or not.
    (root / "docs/a.txt").write_text("moved on too")
    _git(root / "docs", "commit", "-qam", "and here")
    pair = _by_hand(cfg, root, ["api/a.txt", "docs/a.txt"], 1006)
    with pytest.raises(HarnessError) as unclear:
        work.land_work(cfg, root, WRITER, work_id=pair, landed_sha=commit, now=1007)
    assert unclear.value.code == "ambiguous_landed_sha"
    # At the command line each refusal says what to do, and that is a command it takes.
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    here = ["--workspace", str(root), "--keep-resources"]
    capsys.readouterr()
    assert harness_cli.main(["work", "land", other, "--sha", _head(root), *here]) == 1
    said = capsys.readouterr()
    assert "error code=invalid_landed_sha" in said.err
    assert said.out.strip() == (
        "No repository this item touches (docs) has exactly one commit with this ID."
        " Name a commit of one of them by its full ID. The item can also be closed without a commit:"
        f" `harness work done {other} --keep-resources`."
    )
    assert harness_cli.main(["work", "land", pair, "--sha", commit, *here]) == 1
    said = capsys.readouterr()
    assert "error code=ambiguous_landed_sha" in said.err
    unclear_said = (
        "More than one of this item's repositories has this commit (api, docs), and"
        " nothing says in which one it landed. Name it: `--repo=api` or `--repo=docs`."
        " The item can also be closed without a commit:"
        f" `harness work done {pair} --keep-resources`."
    )
    assert said.out.strip() == unclear_said
    # Asked for as data, everything the command prints for a reader of it is one object.
    # A value that only looks like the option does not turn it on.
    typed = ["work", "land", pair, "--sha", commit, "--note=--json", *here]
    unclear_said = unclear_said.replace("--keep", "--note ... --keep")
    assert harness_cli.main(typed) == 1
    assert capsys.readouterr().out.strip() == unclear_said
    assert harness_cli.main([*typed, "--json"]) == 1
    said = capsys.readouterr()
    assert json.loads(said.out) == {
        "ok": False,
        "code": "ambiguous_landed_sha",
        "hint": unclear_said,
    }
    assert "error code=ambiguous_landed_sha" in said.err
    assert harness_cli.main(["work", "done", pair, *here]) == 0
    assert f"work done ({pair}): OK [VERIFIED" in capsys.readouterr().out


TESTED = [{"code": "AC-1", "text": "Checks pass", "proof_class": "test"}]


def _open_item(
    cfg: paths.HarnessPaths,
    group: Path,
    title: str,
    criteria: list[dict[str, Any]] | None = None,
) -> str:
    wid = work.start_work(
        cfg, group, WRITER, title=title, offline=True, raw_files=TARGET
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=criteria or TESTED)
    return wid


def _checked(
    cfg: paths.HarnessPaths,
    group: Path,
    wid: str,
    files: list[str] | None = None,
    by: radar.Actor = WRITER,
) -> dict[str, Any]:
    """What `harness work verify` does: a real run of the mapped test, attached to the item."""
    done = work.verify_work(
        cfg, group, by, work_id=wid, raw_paths=files or (), use_cache=False
    )
    assert done["ok"] and done["verify"]["receipt"]["run_tests"], done["verify"]
    return done["verify"]["receipt"]


PAIR = ["api/a", "api/a.txt"]


def _item_of(
    cfg: paths.HarnessPaths,
    group: Path,
    files: list[str],
    criteria: list[dict[str, Any]] | None = None,
) -> str:
    """An open item with these files and one `test` criterion, unless others are given."""
    asked = criteria or TESTED
    title = f"Of {files} by {[c['proof_class'] for c in asked]}"
    wid = work.start_work(
        cfg, group, WRITER, title=title, offline=True, raw_files=files
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=asked)
    return wid


def _rests_on_a_run_of(
    cfg: paths.HarnessPaths, group: Path, wid: str, code: str, given: list[str]
) -> dict[str, Any]:
    """A real run of these files, attached to one criterion of the item."""
    ran = verify.verify_changed(
        cfg, group, WRITER, given, use_cache=False, retry_flaky=False
    )["receipt"]
    assert ran["ok"] and ran["run_tests"], ran["steps"]
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=[code],
        evidence_kind="receipt",
        evidence_ref=ran["receipt_id"],
        ok=True,
    )
    return ran


def _left_out(
    wid: str, files: str, of: int, codes: str = "AC-1", again: str = ""
) -> str:
    one = "," not in files
    return (
        f"files_not_tested: {codes} rest{'' if ',' in codes else 's'} on a passing run,"
        f" and no such run was given {files} ({files.count(',') + 1} of this item's"
        f" {of} files), so nothing shows that {'it is' if one else 'they are'} tested."
        " Run all of the item's files once:"
        f" {again or f'`harness work verify {wid} --no-cache`'}."
    )


def test_an_item_closes_once_its_runs_were_given_every_file_of_it(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    wid = _item_of(cfg, group, PAIR)
    _review(cfg, group, PAIR, int(time.time()))
    # One of its two files is tested. The run says at once what the close will say.
    narrow = ["work", "verify", wid, "--files", "api/a.txt", "--no-cache"]
    assert harness_cli.main([*narrow, *here]) == 0
    line = _left_out(wid, "api/a", 2)
    assert f"  {line}\n" in capsys.readouterr().out
    refused = work.done_work(cfg, group, WRITER, work_id=wid, release_resources=False)
    assert not refused["ok"] and refused["status"] == "in_progress"
    # The line is complete: the file, the command, and that this is all.
    assert refused["reasons"] == [f"{line} Nothing else keeps the item open."]
    assert refused["decision"]["files_not_tested"] == ["api/a"]
    assert refused["decision"]["satisfied_count"] == 1
    # The command it names, run as printed, is all it takes.
    printed = refused["reasons"][0].split("`")[1].split()
    assert printed[0] == "harness" and harness_cli.main([*printed[1:], *here]) == 0
    assert "files_not_tested" not in capsys.readouterr().out
    closed = work.done_work(cfg, group, WRITER, work_id=wid, release_resources=False)
    assert closed["ok"] and _state(closed["decision"]) == "certified"
    assert closed["decision"]["files_not_tested"] == []


def test_the_runs_of_an_item_cover_its_files_together(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    each = [
        {"code": code, "text": "Checks pass", "proof_class": "test"}
        for code in ("AC-1", "AC-2")
    ]
    # Two files of one repository, and one file in each of two.
    for files in (PAIR, ["api/a.txt", "api/common.py"]):
        wid = _item_of(cfg, group, files, each)
        _rests_on_a_run_of(cfg, group, wid, "AC-1", ["api/a.txt"])
        open_one = _decide(cfg, group, wid, int(time.time()))
        # With a criterion still open the line does not say that it is alone.
        assert open_one["reasons"] == [
            "AC-2 (test): no proof recorded for contract v1.",
            _left_out(wid, next(f for f in files if f != "api/a.txt"), 2),
        ]
        # A run of more than the item is a run of the item.
        _rests_on_a_run_of(cfg, group, wid, "AC-2", [*PAIR, "api/common.py"])
        assert _decide(cfg, group, wid, int(time.time()))["ok"]
        # Both runs were given one file, and the same one.
        _rests_on_a_run_of(cfg, group, wid, "AC-2", ["api/a.txt"])
        assert _decide(cfg, group, wid, int(time.time()))["reasons"] == [
            _left_out(wid, next(f for f in files if f != "api/a.txt"), 2, "AC-1, AC-2")
            + " Nothing else keeps the item open."
        ]


def test_a_run_over_both_repositories_is_what_an_item_in_two_needs(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    wid = _item_of(cfg, group, BOTH)
    _rests_on_a_run_of(cfg, group, wid, "AC-1", TARGET)
    line = _left_out(wid, "web/b.txt", 2) + " Nothing else keeps the item open."
    assert _decide(cfg, group, wid, int(time.time()))["reasons"] == [line]
    # A landing of the one repository is told so before anything is applied.
    asked = _decide(cfg, group, wid, int(time.time()), landed={"api": _head(group)})
    assert asked["reasons"] == [line]
    assert _checked(cfg, group, wid)["targets"] == BOTH
    assert _decide(cfg, group, wid, int(time.time()))["ok"]


@pytest.mark.parametrize(
    ("stored", "counts"),
    [
        ("writer", False),
        ("writer ", False),
        ("\twriter :Lead", False),
        ("writer\u200b", False),
        ("lead", True),
        (" lead :Lead", True),
    ],
)
def test_the_approver_of_a_stored_waiver_is_read_as_a_caller_is(
    cfg: paths.HarnessPaths, group: Path, stored: str, counts: bool
) -> None:
    wid = work.start_work(
        cfg, group, WRITER, title="Waived", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=TESTED, now=1000)
    work.grant_waiver(
        cfg,
        group,
        LEAD,
        work_id=wid,
        criterion_code="AC-1",
        reason="Not here",
        now=1001,
    )
    # The way an older build wrote it: the ID as it was given, and no list of IDs.
    with work.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE proof_waivers SET approved_by=?, approver_ids_json=NULL", (stored,)
        )
    decided = _decide(cfg, group, wid, 1002)
    assert decided["ok"] == counts, decided["reasons"]
    assert bool(decided["waivers_not_counted"]) == (not counts)


def test_a_waiver_or_a_persons_word_is_not_undone_by_a_file_without_a_run(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    waived = _item_of(
        cfg,
        group,
        PAIR,
        [*TESTED, {"code": "AC-2", "text": "Load holds", "proof_class": "test"}],
    )
    _rests_on_a_run_of(cfg, group, waived, "AC-1", ["api/a.txt"])
    work.grant_waiver(
        cfg, group, LEAD, work_id=waived, criterion_code="AC-2", reason="No test rig"
    )
    vouched = _item_of(
        cfg,
        group,
        PAIR,
        [{"code": "AC-1", "text": "Read by a person", "proof_class": "manual"}],
    )
    _rests_on_a_run_of(cfg, group, vouched, "AC-1", ["api/a.txt"])
    _review(cfg, group, PAIR, int(time.time()))
    lines = {
        waived: [
            "proof_waived: AC-2 is waived, not proved.",
            _left_out(waived, "api/a", 2),
        ],
        # A run under a criterion of another class is attached by a second command.
        vouched: [
            _left_out(
                vouched,
                "api/a",
                2,
                again=f"`harness work verify {vouched} --no-cache`, then `harness work"
                f" prove {vouched} --criterion=AC-1 --receipt <its receipt>`",
            )
        ],
    }
    for wid, said in lines.items():
        decided = _decide(cfg, group, wid, int(time.time()))
        assert decided["ok"] and _state(decided) == "verified"
        assert _why(decided) == said


def test_what_no_run_is_proof_of_leaves_the_item_verified(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    (group / "api/notes").mkdir()
    (group / "api/notes/one.txt").write_text("one\n")
    (group / "notes.md").write_text("beside the repositories\n")
    _git(group / "api", "add", "--", "notes/one.txt")
    _git(group / "api", "commit", "-qm", "notes")

    def said(names: str) -> str:
        return (
            f"proof_not_by_file: a run is proof of single files, and {names} no file in"
            " a repository, so nothing shows that everything there was tested. The item"
            " closes as verified. To have the work certified, start a fresh item that"
            " names its files one by one."
        )

    # A folder. A run that was given it is no proof, so the item rests on one without it.
    folder = _item_of(cfg, group, ["api/a.txt", "api/notes"])
    with pytest.raises(HarnessError) as unusable:
        work.verify_work(cfg, group, WRITER, work_id=folder, use_cache=False)
    assert unusable.value.detail["cause"] == "verification_receipt_invalid"
    _rests_on_a_run_of(cfg, group, folder, "AC-1", ["api/a.txt"])
    _review(cfg, group, ["api/a.txt", "api/notes"], int(time.time()))
    decided = _decide(cfg, group, folder, int(time.time()))
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [said("api/notes is")]
    # Its files named one by one are files like any other.
    _checked(cfg, group, folder, ["api/notes/one.txt", "api/a.txt"])
    assert _why(_decide(cfg, group, folder, int(time.time()))) == [said("api/notes is")]
    _checked(cfg, group, folder, ["api/a.txt"])
    assert _decide(cfg, group, folder, int(time.time()))["files_not_tested"] == [
        "api/notes/one.txt"
    ]
    # An item of today cannot be given a file outside every repository. An older one has it.
    beside = _item_of(cfg, group, TARGET)
    _checked(cfg, group, beside)
    with work.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE work_items SET files_json=? WHERE id=?",
            (json.dumps([*TARGET, "notes.md"]), beside),
        )
    decided = _decide(cfg, group, beside, int(time.time()))
    assert decided["ok"] and said("notes.md is") in _why(decided)


def test_a_deleted_file_is_covered_by_the_run_that_was_given_it(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _item_of(cfg, group, PAIR)
    (group / "api/a").unlink()
    ran = _checked(cfg, group, wid)
    assert ran["targets"] == PAIR
    assert _decide(cfg, group, wid, int(time.time()))["ok"]


def _others_note(group: Path) -> Path:
    """A file of another agent in the same checkout: untracked, and no path of the item."""
    note = group / "api/note.txt"
    note.write_text("somebody else's note\n")
    return note


def _grade(decided: dict[str, Any], code: str = "AC-1") -> str | None:
    """What the proof of one criterion is worth, as the matcher grades its run.

    It is in what a decision holds for the screen, so the decision was asked for that.
    """
    return decided["verification_proof"][code]["grade"]


def _closed_on_screen(
    cfg: paths.HarnessPaths, group: Path, wid: str, commit: str = ""
) -> dict[str, Any]:
    """A close as `harness work done` or `harness work land --sha` asks for it."""
    if not commit:
        return work.done_work(
            cfg, group, WRITER, work_id=wid, release_resources=False, on_screen=True
        )
    return work.land_work(
        cfg,
        group,
        WRITER,
        work_id=wid,
        landed_sha=commit,
        release_resources=False,
        on_screen=True,
    )


def test_a_clean_run_closes_and_is_machine_evidence_of_the_exact_tree(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _open_item(cfg, group, "Clean")
    ran = _checked(cfg, group, wid)
    # No write path of this build leaves a run without what the matcher reads.
    assert ran["proof_plan"]["version"] == 1 and ran["proof_plan"]["scope"] == "tree"
    closed = _closed_on_screen(cfg, group, wid)
    assert closed["ok"], closed["reasons"]
    decided = closed["decision"]
    assert _state(decided) == "verified" and _why(decided) == [_no_evaluation(wid)]
    assert decided["certification"]["basis"]["proof"]["machine"] == 1
    assert _grade(decided) == "exact_tree"


def test_a_close_by_commit_reads_nothing_of_what_lies_in_the_checkout(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    (api / "a.txt").write_text("changed")
    wid = _open_item(cfg, group, "By commit")
    _checked(cfg, group, wid)
    # The run was clean. Its path is committed as it was run.
    _git(api, "commit", "-qam", "change")
    # Then somebody else's file appears, and another agent edits a tracked file.
    _others_note(group)
    (api / "a").write_text("another agent's edit")
    landed = _closed_on_screen(cfg, group, wid, _head(group))
    assert landed["ok"], landed["reasons"]
    assert _grade(landed["decision"]) == "exact_tree"
    assert landed["decision"]["certification"]["basis"]["proof"]["machine"] == 1


def test_a_later_commit_to_the_test_file_does_not_stop_a_close_by_the_earlier_commit(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    first = _head(group)
    wid = _open_item(cfg, group, "Earlier commit")
    _checked(cfg, group, wid)
    # The next task lands before this item is closed, and it edits the test.
    (api / "common.py").write_text("# a comment\ndef test_local():\n    assert True\n")
    _git(api, "commit", "-qam", "next task")
    # The run is judged by the tree it recorded, and that tree holds the test it ran.
    landed = _closed_on_screen(cfg, group, wid, first)
    assert landed["ok"], landed["reasons"]
    assert _grade(landed["decision"]) == "exact_tree"


def test_a_run_made_in_a_linked_worktree_counts_from_the_root_checkout(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    # One repository that is its own workspace, with its settings committed.
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("X = 1\n")
    (root / "test_a.py").write_text("def test_ok():\n    assert True\n")
    (root / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n")
    (root / ".gitignore").write_text("__pycache__/\n.venv\n")
    (root / ".harness.toml").write_text(
        '[verify.mappings]\n"a.py" = ["test_a.py"]\n[verify.commands."."]\n'
        'pytest = [".venv/bin/python", "-m", "pytest", "-q"]\n'
    )
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    # A writer works in a linked worktree of it, on the same commit.
    linked = tmp_path / "writers-worktree"
    _git(root, "worktree", "add", "-q", "-b", "feature", str(linked))
    (linked / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    wid = work.start_work(
        cfg, linked, WRITER, title="Linked", offline=True, raw_files=["a.py"]
    )["item"]["id"]
    work.define_contract(cfg, linked, WRITER, work_id=wid, criteria=TESTED)
    ran = work.verify_work(cfg, linked, WRITER, work_id=wid, use_cache=False)
    assert ran["ok"] and len(ran["auto_proof_attempts"]) == 1
    assert work.evaluate_completion_decision(cfg, linked, WRITER, work_id=wid)["ok"]
    # The same tree, asked about from the root checkout.
    there = work.evaluate_completion_decision(
        cfg, root, WRITER, work_id=wid, on_screen=True
    )
    assert there["ok"], there["reasons"]
    assert _grade(there) == "exact_tree"


def test_a_run_made_among_other_uncommitted_files_counts_once_they_are_gone(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _open_item(cfg, group, "Surroundings")
    note = _others_note(group)
    # The run passes. It cannot be attached: the checkout holds somebody else's file.
    with pytest.raises(HarnessError) as unattached:
        work.verify_work(cfg, group, WRITER, work_id=wid, use_cache=False)
    assert unattached.value.code == "verification_proof_failed"
    assert unattached.value.detail["cause"] == "proof_binding_mismatch"
    spec = work.get_contract_spec(cfg, group, WRITER, work_id=wid)
    ran = str(spec["item"]["last_receipt_id"])
    refused = work.done_work(cfg, group, WRITER, work_id=wid, release_resources=False)
    assert not refused["ok"]
    assert refused["reasons"] == ["AC-1 (test): no proof recorded for contract v1."]
    # The file goes. The same run is attached, and it counts toward the close.
    note.unlink()
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=ran,
        ok=True,
    )
    closed = _closed_on_screen(cfg, group, wid)
    assert closed["ok"], closed["reasons"]
    decided = closed["decision"]
    # It is no run on the exact tree, so it never certifies, whoever reviews.
    assert _grade(decided) == "surroundings"
    assert _state(decided) == "verified"
    assert _why(decided)[0] == (
        "proof_surroundings_local: AC-1 rests on a run made while something it could"
        " read was in no commit or could not be read (another file of the checkout, or"
        " the settings that choose its tests), so no run on the exact tree proves it."
        f" To have the work certified, run `harness verify --no-cache --work {wid}`, then"
        f" `harness work prove {wid} --criterion=AC-1 --receipt <its receipt>`, then `harness"
        f" work done {wid} --keep-resources` once that is committed or gone."
    )
    # A later close has the original count, even after the files are gone.
    said = decided["verification_proof"]["AC-1"]
    assert said["code"] == "proof_surroundings_local"
    assert said["paths"] == [] and said["path_count"] == 1
    assert "note.txt" not in said["message"] and "1 other path" in said["message"]
    assert "note.txt" not in json.dumps([decided["reasons"], decided["certification"]])
    _review(cfg, group, TARGET, int(time.time()))
    again = _decide(cfg, group, wid, int(time.time()))
    assert _state(again) == "verified"
    assert [w.split(":")[0] for w in _why(again)] == ["proof_surroundings_local"]


def _as_the_installed_build_ran_it(
    cfg: paths.HarnessPaths, group: Path, receipt_id: str
) -> None:
    """The row of a tested run as the installed build writes it: its steps, and no plan."""
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE receipts SET proof_plan_json = NULL, steps_json = ? WHERE receipt_id = ?",
            (json.dumps(INSTALLED_STEPS), receipt_id),
        )


@pytest.mark.parametrize("proof_class", ["test", "manual"])
def test_a_run_from_before_runs_said_what_they_read_is_no_proof(
    cfg: paths.HarnessPaths, group: Path, proof_class: str
) -> None:
    """Whatever it recorded, a failed test step included, nothing shows which tree it ran on."""
    criteria = [{"code": "AC-1", "text": "Checks pass", "proof_class": proof_class}]
    wid = _open_item(cfg, group, "In flight", criteria)
    ran = _rests_on_a_run_of(cfg, group, wid, "AC-1", TARGET)
    _as_the_installed_build_ran_it(cfg, group, ran["receipt_id"])
    _as_the_installed_build_left_it(cfg, group)
    refused = _closed_on_screen(cfg, group, wid)
    attach = (
        f", then `harness work prove {wid} --criterion=AC-1 --receipt <its receipt>`"
    )
    line = (
        f"verification receipt {ran['receipt_id']} no longer counts: it was recorded"
        " before runs said which tree and tests they read, so nothing shows that it is"
        f" a run on this tree. Run `harness work verify {wid} --no-cache`"
        f"{'' if proof_class == 'test' else attach}."
    )
    assert not refused["ok"] and refused["reasons"] == [f"AC-1: {line}"]
    assert _grade(refused["decision"]) == "legacy"
    # It cannot be attached again either, and the refusal says the same.
    with pytest.raises(work.LocalRefusal) as unattached:
        work.record_proof_attempt(
            cfg,
            group,
            WRITER,
            work_id=wid,
            criterion_codes=["AC-1"],
            evidence_kind="receipt",
            evidence_ref=ran["receipt_id"],
            ok=True,
        )
    assert unattached.value.said.startswith(line)
    # The new run it asks for is all it takes.
    again = _checked(cfg, group, wid)
    if proof_class == "manual":
        _rests_on_a_run_of(cfg, group, wid, "AC-1", again["targets"])
    closed = _closed_on_screen(cfg, group, wid)
    assert closed["ok"], closed["reasons"]
    assert _why(closed["decision"]) == [_no_evaluation(wid)]


def test_somebody_elses_file_still_stops_an_attach_and_a_close_of_the_checkout(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # A clean run, attached. Then somebody else's file appears.
    wid = _open_item(cfg, group, "As it lies")
    _checked(cfg, group, wid)
    _others_note(group)
    (group / "api/second.txt").write_text("and another\n")
    refused = _closed_on_screen(cfg, group, wid)
    assert not refused["ok"]
    receipt_id = refused["decision"]["verification_proof"]["AC-1"]["receipt_id"]
    # The line says what is in the way and what to do. It names no file.
    assert refused["reasons"] == [
        f"AC-1: verification receipt {receipt_id} was made for the checkout as it lay"
        " then: 2 other paths in api are uncommitted now. Commit your own paths, then"
        f" close by commit: `harness work land {wid} --sha <commit> --keep-resources`."
    ]
    # The files are named where the person reads it.
    said = refused["decision"]["verification_proof"]["AC-1"]
    assert said["code"] == "proof_checkout_changed"
    assert said["paths"] == ["api/note.txt", "api/second.txt"]
    assert said["path_count"] == 2
    assert said["message"] == (
        "Uncommitted, and no path of this run: 'api/note.txt', 'api/second.txt'."
    )
    # The printed way out, taken: the item's own path is already committed here.
    landed = work.land_work(
        cfg,
        group,
        WRITER,
        work_id=wid,
        landed_sha=_head(group),
        release_resources=False,
    )
    assert landed["ok"], landed["reasons"]


def test_a_file_under_a_folder_the_run_names_is_not_somebody_elses(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # The item names a folder, and its own new file lies in it, uncommitted.
    docs = group / "api/docs"
    docs.mkdir()
    (docs / "own.txt").write_text("the item's own\n")
    wid = work.start_work(
        cfg, group, WRITER, title="Folder", offline=True, raw_files=["api/docs"]
    )["item"]["id"]
    work.define_contract(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Looked at", "proof_class": "manual"}],
    )
    ran = verify.verify_changed(
        cfg, group, WRITER, ["api/docs"], run_tests=False, use_cache=False
    )["receipt"]
    assert ran["ok"]
    # Somebody else's file appears beside the folder.
    _others_note(group)
    with pytest.raises(work.LocalRefusal) as refused:
        work.record_proof_attempt(
            cfg,
            group,
            WRITER,
            work_id=wid,
            criterion_codes=["AC-1"],
            evidence_kind="receipt",
            evidence_ref=ran["receipt_id"],
            ok=True,
        )
    # Only that file is counted and named: the item's own is a path of the run.
    assert refused.value.detail == {
        "receipt_id": ran["receipt_id"],
        "reason": "proof_checkout_changed",
        "others": 1,
    }
    assert "'api/note.txt'" in refused.value.said
    assert "own.txt" not in refused.value.said


def test_a_refused_close_reads_the_checkout_once_however_many_runs_are_attached(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def item(count: int) -> str:
        """An item whose criteria each rest on a run of their own, all of the same paths."""
        codes = [f"AC-{n}" for n in range(1, count + 1)]
        wid = _open_item(
            cfg,
            group,
            f"Runs {count}",
            [{"code": c, "text": "Looked at", "proof_class": "manual"} for c in codes],
        )
        for code in codes:
            ran = verify.verify_changed(
                cfg, group, WRITER, TARGET, run_tests=False, use_cache=False
            )["receipt"]
            work.record_proof_attempt(
                cfg,
                group,
                WRITER,
                work_id=wid,
                criterion_codes=[code],
                evidence_kind="receipt",
                evidence_ref=ran["receipt_id"],
                ok=True,
            )
        return wid

    one, many = item(1), item(4)
    # Somebody else's file appears: every one of those runs is now for another tree.
    _others_note(group)
    run: Any = subprocess.run

    def refused(wid: str) -> tuple[dict[str, Any], int]:
        git: list[int] = []

        def counted(*given: Any, **named: Any) -> Any:
            command: Any = given[0] if given else named["args"]
            if "git" in str(command[0]):
                git.append(1)
            return run(*given, **named)

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "run", counted)
            decided = _decide(cfg, group, wid, int(time.time()), on_screen=True)
        return decided, len(git)

    first, at_one = refused(one)
    several, at_four = refused(many)
    assert len(first["reasons"]) == 1 and len(several["reasons"]) == 4
    told = several["verification_proof"]
    assert len({row["receipt_id"] for row in told.values()}) == 4
    assert {row["code"] for row in told.values()} == {"proof_checkout_changed"}
    # What lies in the checkout is read once for the paths, not once for each run.
    assert at_four == at_one
    print("git commands of a refused close at 1 and at 4 attached runs:", at_one)


def test_a_printed_code_is_the_one_criterion_it_names(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Beside two criteria with a comma and a dash in their codes there are their halves."""
    here = _at_the_command_line(monkeypatch, group)
    needed, halves = ["PAY, SHIP", "-LATE"], ["PAY", "SHIP"]
    wid = _open_item(
        cfg,
        group,
        "Codes",
        [
            {
                "code": code,
                "text": f"Checked for {code}",
                "proof_class": "manual",
                "required": code in needed,
            }
            for code in (*needed, *halves)
        ],
    )

    def told() -> list[str]:
        capsys.readouterr()
        assert harness_cli.main(["work", "done", wid, "--keep-resources", *here]) == 3
        return capsys.readouterr().out.splitlines()

    def proved() -> list[tuple[str, str]]:
        with work.open_db(cfg, group) as db:
            rows = db.execute(
                "SELECT criterion_code, evidence_ref FROM proof_attempts ORDER BY rowid"
            )
            return [tuple(row) for row in rows]

    first = _rests_on_a_run_of(cfg, group, wid, needed[0], TARGET)["receipt_id"]
    _rests_on_a_run_of(cfg, group, wid, needed[1], TARGET)
    seen = receipts.compute_tree_fingerprint(group, TARGET)
    receipts.save_receipt(
        cfg,
        group,
        WRITER,
        fingerprint=seen,
        targets=TARGET,
        sensor_findings=[],
        steps=[],
        ok=False,
        duration_ms=1.0,
    )
    before = proved()
    for code in needed:
        (line,) = [line for line in told() if line.startswith(f"  - {code}:")]
        run, attach = re.findall(r"`(harness [^`]+)`", line)
        assert shlex.split(run)[1] == "work" and "verify" in run
        assert harness_cli.main([*shlex.split(run)[1:], *here]) == 0
        new = re.search(r"receipt=(rcpt-[0-9a-f]+)", capsys.readouterr().out)
        assert new and new.group(1) != first
        typed = shlex.split(attach.replace("<its receipt>", new.group(1)))
        assert harness_cli.main([*typed[1:], *here]) == 0
        before.append((code, new.group(1)))
        # The criterion the line is about got the run, and no other one did.
        assert proved() == before
    # A waiver names its criterion the same way.
    wid = _open_item(cfg, group, "Waived", [{**TESTED[0], "code": needed[0]}])
    with work.open_db(cfg, group, write=True) as db:
        db.execute(
            """INSERT INTO proof_waivers(waiver_id,work_id,generation,criterion_code,
               approved_by,reason,expires_at,created_at) VALUES('wv',?,1,?,?,'r',?,?)""",
            (wid, needed[0], WRITER.thread_id, int(time.time()) + 9999, 1),
        )
    (line,) = [line for line in told() if "waiver_not_counted" in line]
    grant = re.findall(r"`(harness work waive [^`]+)`", line)[-1]
    monkeypatch.setenv("T3CODE_THREAD_ID", EVALUATOR.thread_id)
    typed = shlex.split(grant.replace("--reason ...", "--reason 'Not here'"))
    assert harness_cli.main([*typed[1:], *here]) == 0
    with work.open_db(cfg, group) as db:
        rows = db.execute(
            "SELECT criterion_code FROM proof_waivers WHERE waiver_id!='wv'"
        )
        assert [row[0] for row in rows] == [needed[0]]


def test_a_run_that_cannot_be_attached_says_why_and_what_to_do(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    wid = _open_item(cfg, group, "Unattached")
    note = _others_note(group)
    capsys.readouterr()
    assert harness_cli.main(["work", "verify", wid, "--no-cache", *here]) == 1
    said = capsys.readouterr()
    ran = str(
        work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"][
            "last_receipt_id"
        ]
    )
    prove = f"harness work prove {wid} --criterion=AC-1 --receipt {ran}"
    sentence = (
        f"Verification receipt {ran} was not attached to {wid}: 1 other path in api is"
        " uncommitted, and proof is attached to the checkout as it lies. Uncommitted,"
        " and no path of this run: 'api/note.txt'. When it is committed or gone, attach"
        f" the receipt: `{prove}`, or make a new run: `harness work verify {wid}"
        " --no-cache`."
    )
    assert said.out.strip().splitlines()[-1] == sentence
    # The error itself carries tokens only: a code, the receipt, a count.
    assert "error code=verification_proof_failed" in said.err
    for token in (
        "cause=proof_binding_mismatch",
        f"receipt_id={ran}",
        "reason=proof_checkout_changed",
        "others=1",
    ):
        assert token in said.err
    assert "note.txt" not in said.err
    # Asked for as data it is one object.
    assert harness_cli.main(["work", "verify", wid, "--no-cache", "--json", *here]) == 1
    told = json.loads(capsys.readouterr().out)
    assert told["code"] == "verification_proof_failed" and "note.txt" in told["hint"]
    # The other file goes, and the printed command attaches that first run.
    note.unlink()
    assert harness_cli.main([*prove.split()[1:], *here]) == 0
    capsys.readouterr()
    assert harness_cli.main(["work", "done", wid, "--keep-resources", *here]) == 0
    out = capsys.readouterr().out
    assert (
        f"work done ({wid}): OK [VERIFIED, not certified: proof_surroundings_local]"
        in out
    )
    assert "1 other path" in out and "note.txt" not in out


def test_what_a_closed_item_is_told_to_run_for_new_proof_works_on_it(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    wid = _open_item(cfg, group, "Landed")
    ran = _checked(cfg, group, wid)
    landed = work.land_work(
        cfg,
        group,
        WRITER,
        work_id=wid,
        landed_sha=_head(group),
        release_resources=False,
    )
    assert landed["ok"] and landed["status"] == "landed"
    # The same tree and paths fail a later run, under other settings than the pass had.
    seen = receipts.compute_tree_fingerprint(group, TARGET)
    failed = receipts.save_receipt(
        cfg,
        group,
        WRITER,
        fingerprint=dataclasses.replace(seen, policy_hash="other-settings"),
        targets=TARGET,
        sensor_findings=[],
        steps=[],
        ok=False,
        duration_ms=1.0,
        # The clock had stepped back: the failure is later all the same.
        now=1,
    )
    capsys.readouterr()
    assert harness_cli.main(["work", "done", wid, "--keep-resources", *here]) == 3
    out = capsys.readouterr().out
    assert (
        f"  - AC-1: verification receipt {ran['receipt_id']} no longer counts: a later"
        " run that was given one of its files failed on the same tree"
        f" ({failed['receipt_id']}). Run `harness"
        f" verify --no-cache --work {wid}`, then `harness work prove {wid} --criterion=AC-1"
        " --receipt <its receipt>`."
    ) in out
    # `harness work verify` is not offered: a closed item does not take it.
    assert harness_cli.main(["work", "verify", wid, *here]) == 1
    assert "error code=work_item_closed" in capsys.readouterr().err
    # Both printed commands, run as printed.
    assert harness_cli.main(["verify", "--no-cache", *here, "--", "api/a.txt"]) == 0
    new = re.search(r"receipt=(rcpt-[0-9a-f]+)", capsys.readouterr().out)
    assert new and new.group(1) not in (ran["receipt_id"], failed["receipt_id"])
    typed = ["work", "prove", wid, "--ac", "AC-1", "--receipt", new.group(1)]
    assert harness_cli.main([*typed, *here]) == 0
    assert harness_cli.main(["work", "done", wid, "--keep-resources", *here]) == 0
    # That failure was recorded before the new pass: it cancels the old one only.
    newest = receipts.get_receipt(cfg, group, new.group(1))
    assert newest and newest["failed_later"] == ""
    oldest = receipts.get_receipt(cfg, group, ran["receipt_id"])
    assert oldest and oldest["failed_later"] == failed["receipt_id"]


@pytest.mark.parametrize("lying_there", ["nothing", "untracked", "staged", "restored"])
@pytest.mark.parametrize("require_proof", [False, True])
def test_a_landing_judges_the_branchs_commit_whatever_lies_in_the_checkout(
    cfg: paths.HarnessPaths, group: Path, lying_there: str, require_proof: bool
) -> None:
    api = group / "api"
    _git(api, "checkout", "-q", "-b", "feat")
    (api / "a.txt").write_text("feature")
    wid = _open_item(cfg, group, "Branch")
    _checked(cfg, group, wid)
    _git(api, "commit", "-qam", "feature")
    _git(api, "checkout", "-q", "main")
    # What lies in the checkout the landing runs in is no part of the branch's commit.
    if lying_there == "untracked":
        _others_note(group)
    elif lying_there == "staged":
        (api / "a").write_text("another agent's staged edit")
        _git(api, "add", "--", "a")
    elif lying_there == "restored":
        (api / "a").write_text("edited")
        (api / "a").write_text("content")
    result = land.land_branch(
        cfg,
        group,
        WRITER,
        "feat",
        into_ref="main",
        repo_rel="api",
        work_id=wid,
        require_proof=require_proof,
    )
    decided = result["completion_decision"]
    assert decided["ok"], decided["reasons"]
    # A run on the exact tree: machine evidence, and no line that says it is less.
    assert decided["certification"]["basis"]["proof"]["machine"] == 1
    assert not [why for why in _why(decided) if why.startswith("proof_")]
    # A landing's report is no screen of a close: it carries nothing meant for one.
    assert decided["verification_proof"] == {}


def test_a_run_without_tests_is_an_entry_by_hand_and_never_machine_evidence(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _open_item(
        cfg,
        group,
        "Looked at",
        [{"code": "AC-1", "text": "Looked at", "proof_class": "manual"}],
    )
    quick = verify.verify_changed(
        cfg, group, WRITER, TARGET, run_tests=False, use_cache=False
    )["receipt"]
    assert quick["ok"] and not quick["run_tests"]
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=quick["receipt_id"],
        ok=True,
    )
    now = int(time.time())
    _review(cfg, group, TARGET, now)
    decided = _decide(cfg, group, wid, now, on_screen=True)
    # The criterion is met, as one met by hand is. No test ran, so nothing certifies.
    assert decided["ok"] and _state(decided) == "verified"
    assert _why(decided) == [
        "proof_by_hand: AC-1 rests on an entry made by hand, not on machine evidence."
    ]
    assert decided["certification"]["basis"]["proof"] == {
        "machine": 0,
        "manual": 1,
        "waived": 0,
        "not_counted_waivers": 0,
    }
    assert _grade(decided) is None
    # The same criterion on a run that did run tests is machine evidence.
    tested = _open_item(
        cfg,
        group,
        "Tested",
        [{"code": "AC-1", "text": "Looked at", "proof_class": "manual"}],
    )
    ran = _checked(cfg, group, tested)
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=tested,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=ran["receipt_id"],
        ok=True,
    )
    assert _state(_decide(cfg, group, tested, now)) == "certified"
    # A test criterion never takes a run without tests.
    strict = _open_item(cfg, group, "Strict")
    with pytest.raises(HarnessError) as untested:
        work.record_proof_attempt(
            cfg,
            group,
            WRITER,
            work_id=strict,
            criterion_codes=["AC-1"],
            evidence_kind="receipt",
            evidence_ref=quick["receipt_id"],
            ok=True,
        )
    assert untested.value.code == "verification_receipt_invalid"
    assert untested.value.detail["reason"] == "no_executed_tests"


def _held(home: Path, checkout: Path, text: str) -> set[str]:
    """Every place outside the checkout that holds some text once the commands have run.

    Everything under the caller's home is read: each value of each table of each
    store, named `file:table.column`, and each other file whole. That takes in the
    work store with its queue for the ticket system, the run store, telemetry, the
    claims and every cache.
    """
    found: set[str] = set()
    for path in sorted(home.rglob("*")):
        if checkout in path.parents or path.is_symlink() or not path.is_file():
            continue
        # A store's own journal is read through the store.
        if path.name.endswith(("-wal", "-shm")):
            continue
        name = path.relative_to(home).as_posix()
        with path.open("rb") as raw:
            is_store = raw.read(16) == b"SQLite format 3\x00"
        if not is_store:
            if text in path.read_text(errors="replace"):
                found.add(name)
            continue
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            for (table,) in tables.fetchall():
                rows = db.execute(f'SELECT * FROM "{table}"')
                columns = [column[0] for column in rows.description]
                found.update(
                    f"{name}:{table}.{column}"
                    for row in rows
                    for column, value in zip(columns, row, strict=True)
                    if text in str(value)
                )
    return found


def _packed(capsys: pytest.CaptureFixture[str], wid: str, here: list[str]) -> list[str]:
    """What is packed of an item for another thread or session, as text and as data."""
    typed = (["work", "context", "--work", wid, *here], ["work", "handoff", wid, *here])
    capsys.readouterr()
    out: list[str] = []
    for command in typed:
        for form in ([], ["--json"]):
            assert harness_cli.main([*command, *form]) == 0, command
            out.append(capsys.readouterr().out)
    # Each is the real thing: the pack and the packet with the item's decision in it.
    assert json.loads(out[1])["contract"]["decision"]["work_id"] == wid
    assert json.loads(out[3])["context"]["contract"]["decision"]["work_id"] == wid
    return out


def test_what_lies_in_the_checkout_is_named_on_the_screen_and_in_no_record(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    wid = _open_item(cfg, group, "Names")
    ran = _checked(cfg, group, wid)["receipt_id"]
    (group / "api/another-agents-draft.txt").write_text("draft\n")
    done = ["work", "done", wid, "--keep-resources", *here]
    prove = ["work", "prove", wid, "--ac", "AC-1", "--receipt", ran, *here]
    capsys.readouterr()
    # A refused close and a refused attach name the file to whoever ran the command,
    # as text and as data: both are the output of the command that ran.
    for typed, status in ((done, 3), (prove, 1)):
        for form in ([], ["--json"]):
            assert harness_cli.main([*typed, *form]) == status
            said = capsys.readouterr()
            assert "another-agents-draft" in said.out, typed
            assert "another-agents-draft" not in said.err, typed
    assert harness_cli.main([*done, "--json"]) == 3
    refused = json.loads(capsys.readouterr().out)
    shown = refused["decision"]["verification_proof"]["AC-1"]
    assert shown["paths"] == ["api/another-agents-draft.txt"]
    # Not in the reasons, which are recorded and handed on.
    kept = json.dumps([refused["reasons"], refused["decision"]["reasons"]])
    assert "another-agents-draft" not in kept
    assert "another-agents-draft" not in json.dumps(
        refused["decision"]["certification"]
    )
    # Nothing that is kept holds the name: no value of any table of any store, the
    # queue for the ticket system among them, and no other file the commands wrote.
    assert _held(group.parent, group, "another-agents-draft") == set()
    # Nothing that is packed for another thread or session holds it either.
    for packed in _packed(capsys, wid, here):
        assert "another-agents-draft" not in packed
    # Whoever asks for a decision and prints no close gets nothing for the screen.
    for asked in (
        _decide(cfg, group, wid, int(time.time())),
        work.done_work(cfg, group, WRITER, work_id=wid, release_resources=False)[
            "decision"
        ],
    ):
        assert not asked["ok"]
        assert not any(asked[member] for member in work.FOR_THE_SCREEN)


def test_what_a_rejected_review_was_given_is_on_the_screen_and_in_no_record(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    # Somebody else's file, thread and words, in one review of the tree both work on.
    theirs = ["api/another-agents-part.txt"]
    (group / theirs[0]).write_text("theirs\n")
    _git(group / "api", "add", "--", "another-agents-part.txt")
    _git(group / "api", "commit", "-qm", "their part")
    work.start_work(
        cfg, group, WRITER, ticket_key="DEMO-1", offline=True, raw_files=TARGET
    )
    work.define_contract(cfg, group, WRITER, work_id="DEMO-1", criteria=TESTED)
    _checked(cfg, group, "DEMO-1")
    rejected = _review(
        cfg, group, theirs, int(time.time()), verdict="changes_requested"
    )["review_id"]
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE review_receipts SET summary=?, author_thread=? WHERE review_id=?",
            ("the reviewers-own-words", "another-agents-thread", rejected),
        )
    told = [theirs[0], "another-agents-thread", "reviewers-own-words"]

    def kept() -> list[set[str]]:
        return [_held(group.parent, group, text) for text in told]

    # The review's own row holds them. No command below adds a place.
    before = kept()
    assert {place.split(":")[1] for place in set[str]().union(*before)} == {
        "review_receipts.targets_json",
        "review_receipts.author_thread",
        "review_receipts.summary",
    }
    done = ["work", "done", "DEMO-1", "--keep-resources", *here]
    capsys.readouterr()
    for form in ([], ["--json"]):
        assert harness_cli.main([*done, *form]) == 3
        said = capsys.readouterr()
        assert all(text in said.out for text in told)
        assert not any(text in said.err for text in told)
    refused = json.loads(said.out)
    assert refused["decision"].pop("rejected_reviews") == {
        rejected: {
            "given": theirs,
            "asked_for_by": "another-agents-thread",
            "summary": "the reviewers-own-words",
        }
    }
    # In nothing else the command answers with: not in the reasons, which go on to others.
    assert rejected in str(refused["reasons"])
    assert not any(text in json.dumps(refused) for text in told)
    # Not in the pack or the hand-off, and not in the hand-in or the close that go to
    # the ticket: the item has one, and its comments wait in the store's queue.
    for packed in _packed(capsys, "DEMO-1", here):
        assert rejected in packed and not any(text in packed for text in told)
    for typed, status in (
        (["work", "submit", "DEMO-1", *here], 3),
        ([*done, "--unverified-close", "--reason", "known"], 0),
    ):
        assert harness_cli.main(typed) == status, capsys.readouterr()
    queued = work.get_contract_spec(cfg, group, WRITER, work_id="DEMO-1")["item"]
    assert queued["status"] == "closed_unverified" and queued["pending_sync"]
    assert kept() == before


def test_what_a_run_recorded_around_it_is_said_on_the_screen_and_in_no_record(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = _at_the_command_line(monkeypatch, group)
    wid = _open_item(cfg, group, "Replayed")
    # Once the file goes, even the person closing the item should see only a count.
    left = group / "api/left-by-someone.txt"
    left.write_text("somebody else's\n")
    assert harness_cli.main(["work", "verify", wid, "--no-cache", *here]) == 1
    spec = work.get_contract_spec(cfg, group, WRITER, work_id=wid)
    ran = str(spec["item"]["last_receipt_id"])
    left.unlink()
    prove = ["work", "prove", wid, "--ac", "AC-1", "--receipt", ran, *here]
    assert harness_cli.main(prove) == 0
    # The open item passes on that run. What is packed of it names no such file.
    for packed in _packed(capsys, wid, here):
        assert "left-by-someone" not in packed
    # The close says it to whoever closes, as data too.
    done = ["work", "done", wid, "--keep-resources", "--json", *here]
    assert harness_cli.main(done) == 0
    closed = json.loads(capsys.readouterr().out)
    shown = closed["decision"]["verification_proof"]["AC-1"]
    assert shown["code"] == "proof_surroundings_local"
    assert shown["paths"] == [] and shown["path_count"] == 1
    assert "left-by-someone" not in json.dumps(closed)
    for packed in _packed(capsys, wid, here):
        assert "left-by-someone" not in packed
    assert _held(group.parent, group, "left-by-someone") == set()


def test_a_hand_off_is_not_withheld_for_a_file_the_item_never_touched(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    wid = _open_item(cfg, group, "Handed on")
    _checked(cfg, group, wid)
    # Somebody else's file, with a name a leak screen stops. The name is put together
    # here, so that no such text stands in this file.
    name = "gh" + "p_" + hashlib.sha256(b"a draft").hexdigest()[:36] + ".txt"
    screen = leak.Ruleset.local()
    assert leak.scan_text(screen, name, path="name").hits
    (group / "api" / name).write_text("draft\n")
    handed = context_pack.build_work_handoff(
        cfg, group, WRITER, work_id=wid, ruleset=screen
    )
    assert handed["ok"] and handed["leak_hits"] == [], handed["leak_hits"]
    assert handed["markdown"] and name not in json.dumps(handed)
    # The item's decision is in the packet as before, with nothing for the screen.
    decision = handed["context"]["contract"]["decision"]
    assert not decision["ok"] and decision["reasons"]
    assert decision["verification_proof"] == {}
    # The close still names the file to the person who runs it.
    refused = _closed_on_screen(cfg, group, wid)
    assert refused["decision"]["verification_proof"]["AC-1"]["paths"] == [f"api/{name}"]


def test_only_the_command_that_prints_a_close_asks_for_what_is_for_the_screen() -> None:
    """A caller that does not ask gets nothing that names a path, and exactly one asks."""
    mentions: set[tuple[str, str]] = set()
    sets_it: list[tuple[str, str]] = []
    prints_it: set[tuple[str, str]] = set()
    for package in (work, harness_cli):
        root = Path(str(package.__file__)).parent
        for source in sorted(root.rglob("*.py")):
            where = f"{root.name}/{source.relative_to(root).as_posix()}"
            for top in ast.parse(source.read_text()).body:
                owners = top.body if isinstance(top, ast.ClassDef) else [top]
                for owner in owners:
                    at = (where, str(getattr(owner, "name", "<module>")))
                    for node in ast.walk(owner):
                        named = (
                            (isinstance(node, ast.keyword) and node.arg)
                            or (isinstance(node, ast.arg) and node.arg)
                            or (isinstance(node, ast.Name) and node.id)
                            or (isinstance(node, ast.Constant) and node.value)
                        )
                        if named == "on_screen":
                            mentions.add(at)
                        values: list[ast.expr | None] = []
                        if isinstance(node, ast.keyword) and node.arg == "on_screen":
                            values = [node.value]
                        elif isinstance(node, ast.Dict):
                            values = [
                                value
                                for key, value in zip(
                                    node.keys, node.values, strict=True
                                )
                                if isinstance(key, ast.Constant)
                                and key.value == "on_screen"
                            ]
                        sets_it += [
                            at
                            for value in values
                            if not (
                                isinstance(value, ast.Name) and value.id == "on_screen"
                            )
                        ]
                        if (
                            isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Name)
                            and node.func.id == "_print_proof"
                        ):
                            prints_it.add(at)
    # `harness work done` and `harness work land` are one block of this function.
    the_close = ("harness_cli/workflow.py", "_run_work")
    assert sets_it == [the_close], sets_it
    assert prints_it == {the_close}
    # The two closes hand on what their caller said. Nobody else knows the word.
    assert mentions == {
        the_close,
        ("harness_core/work.py", "evaluate_completion_decision"),
        ("harness_core/work.py", "land_work"),
        ("harness_core/work.py", "done_work"),
    }


class _Person:
    """Someone in this workspace who runs what a line tells them to, as it is printed.

    They have another open item, the newest one: a command that does not say which item
    it is for would act on that one. After every command it is as it was.
    """

    def __init__(
        self,
        cfg: paths.HarnessPaths,
        ws: Path,
        patch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        followed: list[str],
    ) -> None:
        self.cfg, self.ws, self.patch, self.capsys = cfg, ws, patch, capsys
        # Every line whose commands were all run, in every workspace.
        self.followed = followed
        self.runs = 0
        _at_the_command_line(patch, ws)
        # As a session of that host has it.
        patch.setenv("CODEX_SESSION_ID", "a-session")
        patch.setenv("HARNESS_AUTHOR_MODEL", GPT)
        self.decoy = work.start_work(
            cfg,
            ws,
            WRITER,
            title="The newest open item",
            offline=True,
            now=int(time.time()) + 10_000,
        )["item"]["id"]

    def item(
        self,
        files: list[str],
        *,
        ticket: str = "",
        criteria: list[dict[str, Any]] | None = None,
    ) -> str:
        self.runs += 1
        wid = work.start_work(
            self.cfg,
            self.ws,
            WRITER,
            title=f"Item {self.runs}",
            ticket_key=ticket,
            offline=True,
            raw_files=files,
        )["item"]["id"]
        if criteria != []:
            work.define_contract(
                self.cfg, self.ws, WRITER, work_id=wid, criteria=criteria or TESTED
            )
        return wid

    def prove(self, wid: str, receipt_id: str, codes: list[str] | None = None) -> None:
        work.record_proof_attempt(
            self.cfg,
            self.ws,
            WRITER,
            work_id=wid,
            criterion_codes=codes or ["AC-1"],
            evidence_kind="receipt",
            evidence_ref=receipt_id,
            ok=True,
        )

    def ran(self, targets: list[str]) -> str:
        """A run of these paths that is attached to nothing."""
        report = verify.verify_changed(
            self.cfg, self.ws, WRITER, targets, use_cache=False
        )
        assert report["ok"], report
        return str(report["receipt_id"])

    def fails_later(self, receipt_id: str) -> None:
        """The same paths on the same tree fail a run after this one."""
        passed = receipts.get_receipt(self.cfg, self.ws, receipt_id)
        assert passed and passed["ok"]
        seen = receipts.compute_tree_fingerprint(self.ws, passed["targets"])
        assert seen.tree_sha == passed["tree_sha"]
        receipts.save_receipt(
            self.cfg,
            self.ws,
            WRITER,
            fingerprint=seen,
            targets=passed["targets"],
            sensor_findings=[],
            steps=[],
            ok=False,
            duration_ms=1.0,
        )

    def types(self, status: int, *typed: str) -> list[str]:
        """The lines one command prints, typed here and ending with this exit status."""
        self.capsys.readouterr()
        ended = harness_cli.main(list(typed))
        said = self.capsys.readouterr()
        assert ended == status, (typed, said.out, said.err)
        return said.out.splitlines()

    def _others(self, wid: str) -> list[tuple[Any, ...]]:
        with work.open_db(self.cfg, self.ws, write=False) as db:
            rows = db.execute(
                "SELECT * FROM work_items WHERE id != ? ORDER BY id", (wid,)
            )
            return [tuple(row) for row in rows]

    def follow(self, line: str, wid: str, **filled: str) -> None:
        """Run every command a line prints, in order. Each works, and on this item alone."""
        commands = re.findall(r"`(harness [^`]+)`", line)
        # The matcher's own sentence ends with its command and no quotes around it.
        commands += re.findall(r"\bRun (harness [^`]+?)\.(?:$| )", line)
        assert commands, line
        receipt_id = ""
        for command in commands:
            typed = command
            for name, value in {"its receipt": receipt_id, **filled}.items():
                typed = typed.replace(f"<{name}>", value)
            typed = typed.replace("--reason ...", "--reason 'as it lies'")
            typed = typed.replace('|test|..."', '|test|Checks pass"')
            assert not re.search(r"<[^>]+>|\.\.\.", typed), (command, typed)
            before = self._others(wid)
            self.capsys.readouterr()
            status = harness_cli.main(shlex.split(typed)[1:])
            out = self.capsys.readouterr()
            assert status == 0, (typed, out.out, out.err)
            assert self._others(wid) == before, typed
            made = re.search(r"receipt=(rcpt-[0-9a-f]+)", out.out)
            receipt_id = made.group(1) if made else receipt_id
        self.followed.append(line)


def _one(lines: list[str], *holding: str) -> str:
    """The one line of these that holds all of this text."""
    found = [line for line in lines if all(text in line for text in holding)]
    assert len(found) == 1, (holding, lines)
    return found[0]


def _own_workspace(root: Path) -> None:
    """A repository that is its own workspace, with a name that starts like an option and a folder."""
    (root / "sub").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    names = ["-a.txt", "a.txt", "sub/b.txt", "sub/c.txt"]
    for name in names:
        (root / name).write_text("content")
    (root / "test_a.py").write_text("def test_ok():\n    assert True\n")
    (root / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n")
    (root / ".gitignore").write_text("__pycache__/\n.venv\n")
    (root / ".harness.toml").write_text(
        "[verify.mappings]\n"
        + "".join(f'"{name}" = ["test_a.py"]\n' for name in names)
        + '[verify.commands."."]\npytest = [".venv/bin/python", "-m", "pytest", "-q"]\n'
    )
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)


ODD = ["-a.txt", "sub"]
# The files under that folder, as `harness verify` and as `--files` takes them.
UNDER = {"files under sub": "sub/b.txt sub/c.txt"}
LISTED = {"files under sub": "sub/b.txt,sub/c.txt"}
# A code can hold a space. A command that names it says it as one word.
TWO = [
    {"code": "AC-1", "text": "Checks pass", "proof_class": "test"},
    {"code": "AC 2", "text": "Checks pass too", "proof_class": "test"},
]


def _follow_what_is_said_about_a_waiting_ticket(me: _Person) -> None:
    from unittest.mock import Mock

    # Sync is workspace-wide. The newer open item has nothing to send.
    work.complete_pending_create(
        me.cfg,
        me.ws,
        WRITER,
        work_id=me.decoy,
        ticket_key="DEMO-90",
        now=int(time.time()) + 10_000,
    )
    for ticket in ("DEMO-91", "DEMO-92"):
        wid = me.item(["a.txt"], ticket=ticket, criteria=[])
        lines = me.types(0, "work", "done", wid, "--keep-resources")
        notice = _one(lines, "waiting for the ticket service", ticket)
        if ticket == "DEMO-91":
            signed = colophon_tickets.ColophonStatus(True, True, True)
            with me.patch.context() as patch:
                patch.setattr(colophon_tickets, "whoami", Mock(return_value=signed))
                patch.setattr(colophon_tickets, "list_projects", Mock(return_value=[]))
                patch.setattr(colophon_tickets, "list_issues", Mock(return_value=[]))
                # Nobody could look at the ticket for the close, so this is done before it is sent.
                seen = Mock(return_value={"key": ticket})
                patch.setattr(colophon_tickets, "view_issue", seen)
                posted = Mock()
                patch.setattr(colophon_tickets, "comment_issue", posted)
                me.follow(notice, wid)
                assert posted.call_count == 1 and posted.call_args.args[0] == ticket
                assert seen.call_args_list[0].args == (ticket,)
        else:
            # Settlement is an alternative to delivery. Follow it on a separate close.
            settle = notice[notice.index("harness work sync --settle") :].removesuffix(
                "."
            )
            me.follow(f"`{settle}`", wid)
        item = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)["item"]
        assert work.is_closed(item) and not item["pending_sync"]
    # The third ticket has the contract of an item on another machine, and nobody could see that at the close.
    wid = me.item(["a.txt"], ticket="DEMO-93", criteria=[])
    me.types(0, "work", "done", wid, "--keep-resources")
    mark = {"body": ticket_marks.has("0123456789ab").replace("unknown", "env-b")}
    issue: dict[str, Any] = {"key": wid, "summary": "x", "status": "Open"}
    issue["version"] = 1
    issue |= {"comments": {"items": [mark], "next": None}}
    answers: dict[str, Any] = {
        "whoami": colophon_tickets.ColophonStatus(True, True, True),
        "list_projects": [],
        "list_issues": [],
        "view_issue": issue,
        "edit_issue": {},
    }
    with me.patch.context() as patch:
        for name, answer in answers.items():
            patch.setattr(colophon_tickets, name, Mock(return_value=answer))

        def comment(_: str, body: str, **__: object) -> dict[str, Any]:
            issue["comments"]["items"].insert(0, {"body": body})
            return {}

        patch.setattr(colophon_tickets, "comment_issue", comment)
        said = me.types(3, "work", "sync")
        me.follow(_one(said, "a contract that this item doesn't have", wid), wid)
        item = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)["item"]
        assert not work.is_closed(item)
        # It is the item for this ticket now, because it has said so, and its close goes out.
        assert len(issue["comments"]["items"]) == 2
        issue["transitions"] = [{"id": "1", "name": "Done", "to": {"category": "done"}}]
        me.types(0, "work", "done", wid, "--keep-resources")


def _follow_what_is_said_about_a_run(me: _Person) -> None:
    """Lines about a run that no longer counts, cannot be attached or never certifies."""
    note = me.ws / "somebody-elses.txt"
    head = _git(me.ws, "rev-parse", "HEAD")

    # Open, with a name that starts like an option and a folder. A run is proof of
    # single files, so the line says that the files under the folder are to be named.
    wid = me.item(ODD, criteria=TWO)
    first = me.ran([ODD[0], *UNDER["files under sub"].split()])
    me.prove(wid, first, ["AC-1", "AC 2"])
    me.fails_later(first)
    said = me.types(3, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "  - AC-1:", "no longer counts"), wid, **LISTED)
    # The item is closed now, and what the close lacks is said for a closed item.
    said = me.types(0, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "  - evaluation_missing"), wid)

    # Closed. Each criterion that rests on the run is told its own command.
    spec = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)
    me.fails_later(str(spec["item"]["last_receipt_id"]))
    for code, word in (("AC-1", "AC-1"), ("AC 2", "'AC 2'")):
        said = me.types(3, "work", "done", wid, "--keep-resources")
        line = _one(said, f"  - {code}:", "no longer counts")
        assert f"--criterion={word} --receipt" in line
        me.follow(line, wid, **UNDER)
    said = me.types(0, "work", "done", wid, "--keep-resources")

    # A run that cannot be attached for somebody else's file: to a closed item,
    other = me.ran(["sub/b.txt"])
    note.write_text("theirs\n")
    said = me.types(1, "work", "prove", wid, "--ac", "AC-1,AC 2", "--receipt", other)
    line = _one(said, "was not attached to")
    note.unlink()
    me.follow(line, wid, **UNDER)
    # and to an open one.
    wid = me.item(["a.txt"])
    note.write_text("theirs\n")
    said = me.types(1, "work", "verify", wid, "--no-cache")
    line = _one(said, "was not attached to")
    note.unlink()
    me.follow(line, wid)

    # Somebody else's file stops the close of the checkout. The close by commit is for
    # this item, though a newer one is open.
    note.write_text("theirs\n")
    said = me.types(3, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "Commit your own paths"), wid, commit=head)
    note.unlink()

    # The item's own file has changed since the run.
    wid = me.item(["a.txt"])
    me.types(0, "work", "verify", wid, "--no-cache")
    (me.ws / "a.txt").write_text("changed")
    said = me.types(3, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "is for another tree"), wid)
    _git(me.ws, "checkout", "--", "a.txt")

    # A close that passes on a run among others' files says how to have it certified.
    # The item is closed when that is read.
    wid = me.item(ODD, criteria=TWO)
    note.write_text("theirs\n")
    run = me.ran([ODD[0], *UNDER["files under sub"].split()])
    note.unlink()
    me.prove(wid, run, ["AC-1", "AC 2"])
    said = me.types(0, "work", "done", wid, "--keep-resources")
    line = _one(said, "  - proof_surroundings_local:")
    # The criteria are named in the order the contract keeps them, by their codes.
    assert "--criterion='AC 2' --criterion=AC-1 --receipt" in line
    # The last command closes it again, and what the line was about is then gone.
    again = f"harness work done {wid} --keep-resources"
    assert f", then `{again}` once that is committed" in line
    me.follow(line, wid, **UNDER)
    said = me.types(0, "work", "done", wid, "--keep-resources")
    assert not [line for line in said if "proof_surroundings_local" in line]

    # A run of the build from before runs said what they read.
    wid = me.item(ODD, criteria=TWO)
    run = me.ran([ODD[0], *UNDER["files under sub"].split()])
    me.prove(wid, run, ["AC-1", "AC 2"])
    _as_the_installed_build_ran_it(me.cfg, me.ws, run)
    said = me.types(3, "work", "done", wid, "--keep-resources")
    line = _one(said, "  - AC-1:", "recorded before runs said")
    # That says all of it, so the proof check's own sentence is not printed as well.
    assert not [line for line in said if line.startswith("    AC-")]
    me.follow(line, wid, **LISTED)
    me.types(0, "work", "done", wid, "--keep-resources")

    # Where only the proof check knows which file it is, it is still named, once.
    wid = me.item(["a.txt", "sub/b.txt"])
    run = me.ran(["a.txt", "sub/b.txt"])
    me.prove(wid, run)
    with receipts.open_db(me.cfg, me.ws, write=True) as db:
        unmatched = {"version": 1, "scope": "unbound", "reason": "mismatch"}
        db.execute(
            "UPDATE receipts SET proof_plan_json = ? WHERE receipt_id = ?",
            (json.dumps({**unmatched, "paths": ["sub/b.txt"], "path_count": 1}), run),
        )
    said = me.types(3, "work", "done", wid, "--keep-resources")
    line = _one(said, "    AC-1: ", "could not match 'sub/b.txt'", "Run harness")
    assert "sub/b.txt" not in _one(said, "  - AC-1:", "cannot be matched to the tree")
    me.follow(line, wid)
    said = me.types(1, "work", "prove", wid, "--ac", "AC-1", "--receipt", run)
    line = _one(said, "cannot be matched to the tree", "could not match 'sub/b.txt'")
    me.follow(line, wid)
    me.types(0, "work", "done", wid, "--keep-resources")

    # A run of one of the item's two files, said by that run and by the close.
    wid = me.item(["-a.txt", "a.txt"])
    said = me.types(0, "work", "verify", wid, "--no-cache", "--files=a.txt")
    me.follow(_one(said, "files_not_tested"), wid)
    me.types(0, "work", "verify", wid, "--no-cache", "--files=a.txt")
    said = me.types(3, "work", "done", wid, "--keep-resources")
    line = _one(said, "files_not_tested", "Nothing else keeps")
    assert "harness work done" not in line
    me.follow(line, wid)
    me.types(0, "work", "done", wid, "--keep-resources")

    # The same said by a close that passes: a person vouches for the criterion.
    by_a_person = {"code": "AC-1", "text": "Read by a person", "proof_class": "manual"}
    wid = me.item(["-a.txt", "a.txt"], criteria=[by_a_person])
    me.prove(wid, me.ran(["a.txt"]))
    said = me.types(0, "work", "done", wid, "--keep-resources")
    line = _one(said, "  - files_not_tested")
    assert line.endswith(f", then `harness work done {wid} --keep-resources`.")
    me.follow(line, wid)
    said = me.types(0, "work", "done", wid, "--keep-resources")
    assert not [line for line in said if "files_not_tested" in line]

    # Closed whatever the decision says. What was not verified is said as plainly as in
    # a refusal, in lines for the closed item that it is when this is read.
    wid = me.item(["a.txt"])
    run = me.ran(["a.txt"])
    me.prove(wid, run)
    me.fails_later(run)
    typed = ["work", "done", wid, "--unverified-close", "--reason", "known"]
    said = me.types(0, *typed, "--keep-resources")
    assert f"work done ({wid}): OK [CLOSED-UNVERIFIED]" in said[0]
    line = _one(said, "  - AC-1:", "no longer counts: a later run that was given")
    assert "harness work verify" not in "\n".join(said)
    assert not [line for line in said if line.startswith("    AC-")]
    me.follow(line, wid)
    # Attaching that run again is refused in one sentence.
    said = me.types(1, "work", "prove", wid, "--ac", "AC-1", "--receipt", run)
    line = _one(said, "no longer counts: a later run that was given")
    assert line.count("harness verify") == 1
    me.follow(line, wid)


def _follow_what_is_said_about_a_run_under_other_criteria(me: _Person) -> None:
    """`harness work verify` attaches its run to `test` criteria. Another class of
    criterion can rest on a run too, and its line says to attach the new one."""
    classes = {"AC-1": "test", "AC-2": "manual", "AC-3": "api_calc"}
    wid = me.item(
        ["a.txt"],
        criteria=[
            {"code": code, "text": f"Checked as {name}", "proof_class": name}
            for code, name in classes.items()
        ],
    )
    run = me.ran(["a.txt"])
    me.prove(wid, run, list(classes))
    me.fails_later(run)
    done = ["work", "done", wid, "--keep-resources"]
    # Each line is enough for its own criterion, and each is needed.
    for left in (["AC-1", "AC-2", "AC-3"], ["AC-2", "AC-3"], ["AC-3"]):
        said = me.types(3, *done)
        told = [line[4:8] for line in said if "no longer counts" in line]
        assert told == left
        line = _one(said, f"  - {left[0]}:", "no longer counts")
        assert ("work prove" in line) == (classes[left[0]] != "test")
        me.follow(line, wid)
    me.types(0, *done)


def _follow_what_is_said_of_a_change_while_a_close_is_judged(me: _Person) -> None:
    """Another command attaches a run between the decision and the closing write."""
    for command, options in (
        ("done", {}),
        ("land", {"--sha": _git(me.ws, "rev-parse", "HEAD")}),
    ):
        wid = me.item(["a.txt"])
        run = me.ran(["a.txt"])
        me.prove(wid, run)
        judge = work.evaluate_completion_decision

        def then_it_changes(
            *given: Any, wid: str = wid, run: str = run, **named: Any
        ) -> dict[str, Any]:
            found = judge(*given, **named)
            me.prove(wid, run)
            return found

        with me.patch.context() as meanwhile:
            meanwhile.setattr(work, "evaluate_completion_decision", then_it_changes)
            typed = ["work", command, wid, "--keep-resources"]
            typed += [f"{name}={value}" for name, value in options.items()]
            line = _one(me.types(1, *typed), "Another command changed")
        item = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)["item"]
        assert not work.is_closed(item)
        given = "".join(f" {name}={value}" for name, value in options.items())
        assert line.endswith(
            f" `harness work {command} {wid}{given} --keep-resources`."
        )
        me.follow(line, wid)
        item = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)["item"]
        assert work.is_closed(item)


def _follow_what_is_said_about_an_item_without_files(me: _Person) -> None:
    run = me.ran(["a.txt"])
    # Open: a new run is given the files, and they are recorded.
    wid = me.item([])
    me.prove(wid, run)
    open_line = _decide(me.cfg, me.ws, wid, int(time.time()))
    me.follow(_one(_why(open_line), "names no files"), wid, paths="a.txt")
    wid = me.item([])
    me.prove(wid, run)
    me.fails_later(run)
    said = me.types(3, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "  - AC-1:", "no longer counts"), wid, paths="a.txt")
    named = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)["item"]
    assert named["files"] == ["a.txt"]
    # Closed, with a ticket: the way back is through the ticket. Without one, no
    # command is offered, and the new run is made of the paths the person names.
    for ticket in ("DEMO-7", ""):
        wid = me.item([], ticket=ticket)
        run = me.ran(["a.txt"])
        me.prove(wid, run)
        said = me.types(0, "work", "done", wid, "--keep-resources")
        line = _one(said, "names no files")
        me.fails_later(run)
        said = me.types(3, "work", "done", wid, "--keep-resources")
        me.follow(_one(said, "  - AC-1:", "no longer counts"), wid, paths="a.txt")
        if ticket:
            me.follow(line, wid)
        else:
            assert "`harness" not in line


def _follow_what_is_said_about_the_contract(me: _Person) -> None:
    # No contract: the line writes one, for this item, open or closed.
    wid = me.item(["a.txt"], criteria=[])
    said = me.types(0, "work", "spec", wid)
    me.follow(_one(said, "none pinned yet"), wid)
    wid = me.item(["a.txt"], criteria=[])
    said = me.types(0, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "  - no_machine_proof"), wid)

    # A waiver by a thread that has worked on the item: take it back, and have a
    # thread that has not grant one.
    wid = me.item(["a.txt"], criteria=[{**TWO[1], "text": "Load holds"}])
    with work.open_db(me.cfg, me.ws, write=True) as db:
        db.execute(
            """INSERT INTO proof_waivers(waiver_id,work_id,generation,criterion_code,
               approved_by,reason,expires_at,created_at) VALUES(?,?,1,'AC 2',?,'r',?,?)""",
            (
                "wv-old",
                wid,
                WRITER.thread_id,
                int(time.time()) + 9999,
                int(time.time()),
            ),
        )
    said = me.types(3, "work", "done", wid, "--keep-resources")
    line = _one(said, "waiver_not_counted")
    with me.patch.context() as elsewhere:
        elsewhere.setenv("T3CODE_THREAD_ID", EVALUATOR.thread_id)
        elsewhere.delenv("CODEX_SESSION_ID")
        elsewhere.setenv("CLAUDE_CODE_SESSION_ID", "another-session")
        me.follow(line, wid)
    said = me.types(0, "work", "done", wid, "--keep-resources")


def _follow_what_is_said_about_a_verdict(me: _Person) -> None:
    """In the container: a rejected review, and a walkthrough at each step of its evaluation."""
    now = int(time.time())
    commit = _head(me.ws)
    wid = me.item(TARGET)
    me.prove(wid, me.ran(TARGET))
    _review(me.cfg, me.ws, TARGET, now, verdict="fail")
    said = me.types(3, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "evaluation_rejected"), wid)
    # Closed that way, it is told what stands against it and what clears it, and not to
    # close it again.
    typed = ["work", "done", wid, "--unverified-close", "--reason", "known"]
    line = _one(me.types(0, *typed, "--keep-resources"), "  - evaluation_rejected")
    assert "was rejected by claudeAgent" in line and "`harness work" not in line
    me.follow(line, wid)

    # No browser is opened: what is asked of it says which item the command is for.
    walked_for: list[str] = []

    def browser(*_given: Any, **named: Any) -> dict[str, Any]:
        walked_for.append(named["work_id"])
        return {"ok": True, "receipt": None}

    # The next tree is under no rejection.
    (me.ws / "api/a.txt").write_text("next")
    _git(me.ws / "api", "commit", "-qam", "next")
    commit = _head(me.ws)
    flow = me.ws.parent / "flow.json"
    flow.write_text("{}")
    walk = {"url": APP, "flow.json": str(flow)}
    _settings(me.ws, f'[ui]\nbase_url = "{APP}"\n')
    wid = me.item(TARGET, criteria=WALKED)
    _deployed_in_stage(me.ws, repos=f'{ONLY}api = ["origin/main"]\n')
    unwalked = _decide(me.cfg, me.ws, wid, now)
    walked = _attached(me.cfg, me.ws, wid, commit, now)
    with me.patch.context() as patch:
        patch.setattr(ui_proof, "capture_walkthrough_proof", browser)
        line = _one(unwalked["reasons"], "deployment_unproven")
        me.follow(line, wid, **{"flow.json": str(flow)})
    _settings(me.ws, f'[ui]\nbase_url = "{APP}"\n')
    said = me.types(0, "work", "done", wid, "--keep-resources", "--require-walkthrough")
    me.follow(_one(said, "evaluation_missing", "--mode evaluate"), wid)
    # A pass from before a reviewer's identity was recorded.
    _evaluated(me.cfg, me.ws, walked, now + 1)
    _as_the_installed_build_left_it(me.cfg, me.ws)
    said = me.types(0, "work", "done", wid, "--keep-resources", "--require-walkthrough")
    line = _one(said, "  - evaluation_not_counted")
    with me.patch.context() as patch:
        patch.setattr(ui_proof, "capture_walkthrough_proof", browser)
        # The new walkthrough the line asks for, and then the evaluation of that one.
        renewed = _attached(me.cfg, me.ws, wid, commit, now + 2)
        me.follow(line, wid, **walk, **{"its id": renewed["walkthrough_id"]})
    assert walked_for == [wid, wid]


def _follow_what_is_said_about_a_commit(me: _Person) -> None:
    """In the container: which commit names the tree being closed, and which repository it is of."""
    now = int(time.time())
    commit = _head(me.ws)
    # Uncommitted changes in the item's repository.
    wid = _by_hand(me.cfg, me.ws, TARGET, now)
    (me.ws / "api/a.txt").write_text("not committed")
    settings = (me.ws / ".harness.toml").read_text()
    _deployed_in_stage(me.ws, repos=f'{ONLY}api = ["origin/main"]\n')
    refused = _decide(me.cfg, me.ws, wid, now)
    line = _one(refused["reasons"], "api has uncommitted changes")
    _git(me.ws / "api", "checkout", "--", "a.txt")
    _walked(me.cfg, me.ws, wid, commit, now)
    me.follow(line, wid, commit=commit)
    (me.ws / ".harness.toml").write_text(settings)
    # A landing of another repository than the item's files lie in.
    _second_member(me.ws)
    wid = me.item(["web/b.txt"])
    refused = _decide(me.cfg, me.ws, wid, now, subject=_landed(me.ws))
    line = _one(refused["reasons"], "landing_repository_unrelated")
    me.follow(line, wid, paths="api/a.txt")
    named = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)["item"]
    assert named["files"] == ["api/a.txt", "web/b.txt"]
    # A closed item takes no more files, and neither does one that is being closed
    # whatever is said here. So that is not offered to them.
    wid = me.item(["web/b.txt"])
    landed = _landed(me.ws)
    closing = _decide(me.cfg, me.ws, wid, now, subject=landed, unverified_close=True)
    with work.open_db(me.cfg, me.ws, write=True) as db:
        db.execute(
            "UPDATE work_items SET status='closed_unverified' WHERE id=?", (wid,)
        )
    closed = _decide(me.cfg, me.ws, wid, now, subject=landed)
    for decided in (closing, closed):
        line = _one(decided["reasons"], "landing_repository_unrelated")
        assert line.endswith(f"cannot close the item. Land it without `--work {wid}`.")


def _follow_what_the_router_says(me: _Person) -> None:
    """In the container: what `harness consult` says of a review that cannot count yet."""

    def note(wid: str, *given: str) -> str:
        said = me.types(0, "consult", "--work-id", wid, "--", *given)
        return _one(said, "  [evaluation] ")

    if not (me.ws / "web").is_dir():
        _second_member(me.ws)
    wid = me.item(TARGET)
    me.follow(note(wid, "api/a"), wid)
    # The review that was given a file Git ignores, and the one beside somebody else's.
    with (me.ws / "api/.git/info/exclude").open("a") as ignored:
        ignored.write("kept.log\n")
    (me.ws / "api/kept.log").write_text("what a run left behind\n")
    me.follow(note(wid, *TARGET, "api/kept.log"), wid)
    me.prove(wid, me.ran(TARGET))
    others = _others_note(me.ws)
    line = note(wid, *TARGET)
    me.follow(line, wid, commit=_head(me.ws))
    others.unlink()
    wid = me.item(TARGET)
    me.prove(wid, me.ran(TARGET))
    me.types(0, "work", "done", wid, "--keep-resources")
    me.follow(note(wid, *TARGET), wid)
    wid = me.item([])
    me.follow(note(wid, *TARGET), wid, paths="api/a.txt")
    # Where a walkthrough is required: the capture, then its evaluation.
    settings = (me.ws / ".harness.toml").read_text()
    _settings(me.ws, f'[ui]\nbase_url = "{APP}"\nrequire_walkthrough = true\n')
    wid = me.item(TARGET, criteria=WALKED)
    line = note(wid, *TARGET)
    walked = _attached(me.cfg, me.ws, wid, _head(me.ws), int(time.time()))
    # The caller has work open in another repository too. That hides no walkthrough.
    me.item(["web/b.txt"])
    flow = me.ws.parent / "flow.json"
    flow.write_text("{}")

    def browser(*_given: Any, **named: Any) -> dict[str, Any]:
        assert named["work_id"] == wid
        return {"ok": True, "receipt": None}

    with me.patch.context() as patch:
        patch.setattr(ui_proof, "capture_walkthrough_proof", browser)
        filled = {
            "url": APP,
            "flow.json": str(flow),
            "its id": walked["walkthrough_id"],
        }
        me.follow(line, wid, **filled)
    (me.ws / ".harness.toml").write_text(settings)


def _follow_what_is_said_of_work_after_a_hand_in(me: _Person) -> None:
    """In the container: the item is judged as it was handed in, and the files went on since."""

    def went_on() -> str:
        wid = me.item(TARGET)
        me.prove(wid, me.ran(TARGET))
        me.types(0, "work", "submit", wid, "--no-comment")
        (me.ws / "api/a.txt").write_text(f"after {wid}")
        _git(me.ws / "api", "commit", "-qam", "went on")
        _pushed(me.ws / "api")
        # There is a run of what lies here now, so a close by its commit has its proof.
        me.prove(wid, me.ran(TARGET))
        return wid

    wid = went_on()
    page = me.types(0, "work", "context", "--work", wid)
    line = _one(page, "judged_as_handed_in", "harness work submit")
    me.follow(line, wid, commit=_head(me.ws))
    wid = went_on()
    said = me.types(0, "consult", "--work-id", wid, "--", *TARGET)
    me.follow(_one(said, "  [evaluation] ", wid), wid, commit=_head(me.ws))


def _follow_what_is_said_of_work_that_is_elsewhere(me: _Person) -> None:
    """In the container: work of the item is not shown to be in the checkout. The next step has brought it there."""
    for place, begins in WORKED_IN.values():
        wid = me.item(TARGET)
        me.prove(wid, me.ran(TARGET))
        with me.patch.context() as patch:
            _worked_elsewhere(patch, place)
            page = me.types(0, "work", "context", "--work", wid)
            me.follow(_one(page, begins), wid, commit=_head(me.ws))


def _follow_what_is_said_of_a_hand_in_that_names_no_commit(me: _Person) -> None:
    """In the container: a fix was handed in uncommitted and thrown away, then the item closed by its commit."""
    api = me.ws / "api"
    for ticket in ("DEMO-8", ""):
        wid = me.item(TARGET, ticket=ticket)
        (api / "a.txt").write_text(f"the work of {wid}")
        _git(api, "commit", "-qam", "work")
        _pushed(api)
        (api / "a.txt").write_text("a fix in no commit")
        me.prove(wid, me.ran(TARGET))
        me.types(0, "work", "submit", wid, "--no-comment")
        _git(api, "checkout", "--", "a.txt")
        me.prove(wid, me.ran(TARGET))
        _review(me.cfg, me.ws, TARGET, int(time.time()))
        close = ["work", "land", wid, "--sha", _head(me.ws), "--keep-resources"]
        said = me.types(0, *close)
        assert "[VERIFIED, not certified: work_elsewhere]" in said[0]
        line = _one(said, "  - work_elsewhere:", "handed in last")
        if not ticket:
            # Nothing opens it again, so no command is offered.
            assert "start a fresh item for its files" in line and "`harness" not in line
            continue
        me.follow(line, wid)
        item = work.get_contract_spec(me.cfg, me.ws, WRITER, work_id=wid)["item"]
        assert item["status"] == "in_progress"
        # The rest of that line: hand it in from here, which has the commit, and close it.
        me.types(0, "work", "submit", wid, "--no-comment")
        said = me.types(0, "work", "done", wid, "--keep-resources")
        assert "[CERTIFIED]" in said[0]


def _follow_what_is_said_of_the_repository_above_a_submodule(me: _Person) -> None:
    """The item has a file in the submodule alone, and the repository that names it is rejected."""
    # Not beside the workspace: the folder of two repositories is a workspace itself.
    source = me.ws.parent / "sources/part"
    source.mkdir(parents=True)
    _git(source, "init", "-q", "-b", "main")
    (source / "a.txt").write_text("content")
    _git(source, "add", "--", "a.txt")
    _git(source, "commit", "-qm", "base")
    allowed = ("-c", "protocol.file.allow=always")
    _git(me.ws, *allowed, "submodule", "add", "-q", str(source), "part")
    _git(me.ws, "commit", "-qm", "a part")
    wid = _by_hand(me.cfg, me.ws, ["part/a.txt"], int(time.time()))
    given = [".gitmodules", "part"]
    _review(me.cfg, me.ws, given, int(time.time()), verdict="fail")
    said = me.types(3, "work", "done", wid, "--keep-resources")
    me.follow(_one(said, "evaluation_rejected", "with the submodule"), wid)


def _follow_what_is_said_where_no_commit_can_be_placed(
    me: _Person, shared: str
) -> None:
    """Two repositories that share their first commit, each one commit further on."""
    for member in ("api", "docs"):
        (me.ws / member / "a.txt").write_text(f"moved on in {member}")
        _git(me.ws / member, "commit", "-qam", member)
    now = int(time.time())
    wid = _by_hand(me.cfg, me.ws, ["api/a.txt", "docs/a.txt"], now)
    said = me.types(1, "work", "land", wid, "--sha", shared, "--keep-resources")
    me.follow(_one(said, "More than one of this item's repositories"), wid)
    wid = _by_hand(me.cfg, me.ws, ["docs/a.txt"], now + 1)
    said = me.types(1, "work", "land", wid, "--sha", _head(me.ws))
    me.follow(_one(said, "No repository this item touches"), wid)


def test_every_command_a_line_names_works_on_the_item_as_the_person_finds_it(
    cfg: paths.HarnessPaths,
    group: Path,
    tmp_path: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    printed_lines: Callable[[str], dict[str, re.Pattern[str]]],
) -> None:
    """Each line a close, an attach or a landing can print, produced and then followed.

    The states: open and closed, with files and without, with a ticket and without, a
    name that starts like an option, a folder, and always a newer open item beside it.
    """
    assert review_catalog.is_dir()
    followed: list[str] = []
    alone, twins = tmp_path / "alone", tmp_path / "twins"
    _own_workspace(alone)
    me = _Person(cfg, alone, monkeypatch, capsys, followed)
    _follow_what_is_said_about_a_waiting_ticket(me)
    _follow_what_is_said_about_a_run(me)
    _follow_what_is_said_about_a_run_under_other_criteria(me)
    _follow_what_is_said_of_a_change_while_a_close_is_judged(me)
    _follow_what_is_said_about_an_item_without_files(me)
    _follow_what_is_said_about_the_contract(me)
    _follow_what_is_said_of_the_repository_above_a_submodule(me)
    me = _Person(cfg, group, monkeypatch, capsys, followed)
    _follow_what_is_said_about_a_commit(me)
    _follow_what_is_said_about_a_verdict(me)
    _follow_what_the_router_says(me)
    _follow_what_is_said_of_work_after_a_hand_in(me)
    _follow_what_is_said_of_work_that_is_elsewhere(me)
    _follow_what_is_said_of_a_hand_in_that_names_no_commit(me)
    shared = _twins(twins)
    me = _Person(cfg, twins, monkeypatch, capsys, followed)
    _follow_what_is_said_where_no_commit_can_be_placed(me, shared)
    # A line that names a command and that nobody followed here is not known to work.
    unread = [
        at
        for at, pattern in printed_lines("item").items()
        if not any(pattern.search(line) for line in followed)
    ]
    assert unread == []


@pytest.mark.parametrize("named", ["web/b.txt", "web"])
def test_an_item_does_not_close_while_a_repository_of_it_is_gone(
    cfg: paths.HarnessPaths,
    group: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    named: str,
) -> None:
    _second_member(group)
    me = _Person(cfg, group, monkeypatch, capsys, [])
    # A repository can be named by its folder as well as by a file in it.
    wid = me.item([*TARGET, named])
    _checked(cfg, group, wid, TARGET if named == "web" else None)
    now = int(time.time())
    _review(cfg, group, ["web/b.txt"], now, verdict="changes_requested")
    close = ["work", "done", wid, "--keep-resources"]
    assert _one(me.types(3, *close), "  - evaluation_rejected:")
    (group / "web").rename(tmp_path / "moved")
    line = _one(me.types(3, *close), "  - repository_gone:")
    assert (
        f"files in web, and the workspace does not have it any more (web: {named}"
        in line
    )
    # A landing of the other repository and the page about the item say the same.
    landed = _decide(cfg, group, wid, now + 1, landed={"api": _head(group)})
    assert landed["reasons"][0].split(" To close")[0] in line
    assert landed["elsewhere"] == {"web": "the workspace does not have it any more"}
    page = me.types(0, "work", "context", "--work", wid)
    assert _one(page, "repository_gone:")
    # So do a hand-in and a check, before anything runs.
    for command in ("submit", "verify"):
        said = me.types(1, "work", command, wid)
        assert len(said) == 1 and said[0].startswith("repository_gone:")
        assert "--unverified-close --reason ...`" in said[0]
    # Once it is back, what stood against it still does.
    (tmp_path / "moved").rename(group / "web")
    assert _one(me.types(3, *close), "  - evaluation_rejected:")
    # Gone for good, it closes as what it is.
    (group / "web").rename(tmp_path / "moved")
    me.follow(line, wid)
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["status"] == "closed_unverified"


@pytest.mark.parametrize("given_by", ["start", "verify", "submit"])
def test_an_item_that_is_given_a_link_has_the_repository_the_link_lies_in(
    cfg: paths.HarnessPaths, group: Path, given_by: str
) -> None:
    _second_member(group)
    web = group / "web"
    (web / "ref").symlink_to("../api/a.txt")
    _git(web, "add", "--", "ref")
    _git(web, "commit", "-qm", "link")
    now = int(time.time())
    rejected = _review(cfg, group, ["web/b.txt"], now, verdict="changes_requested")
    wid = _item_of(cfg, group, ["web/ref"] if given_by == "start" else [])
    if given_by == "submit":
        work.submit_work(
            cfg,
            group,
            WRITER,
            work_id=wid,
            raw_paths=["web/ref"],
            publish_comment=False,
        )
    _checked(cfg, group, wid, ["web/ref"])
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert item["files"] == ["api/a.txt", "web/ref"]
    assert sorted(item["scope"]) == ["api", "web"]
    _review(cfg, group, TARGET, now + 1)
    # A pass of the file it leads to says nothing about the repository with the link.
    held = _decide(cfg, group, wid, now + 2)
    (line,) = held["reasons"]
    assert line.startswith(
        f"evaluation_rejected: code review {rejected['review_id']} on"
    )
    _review(cfg, group, item["files"], now + 3)
    assert _decide(cfg, group, wid, now + 4)["certified_eligible"]


@pytest.mark.parametrize("lying_there", ["a link", "a folder", "nothing", "the file"])
def test_what_a_landed_path_is_is_for_the_commit_to_say_and_not_for_the_checkout(
    cfg: paths.HarnessPaths, group: Path, lying_there: str
) -> None:
    files = ["api/a.txt", "api/a"]
    wid = _item_of(cfg, group, files)
    _rests_on_a_run_of(cfg, group, wid, "AC-1", TARGET)
    commit, now = _head(group), int(time.time())
    _review(cfg, group, files, now)
    # The commit has two files. In the checkout one of them can be anything.
    here = group / "api/a"
    if lying_there != "the file":
        here.unlink()
    if lying_there == "a link":
        here.symlink_to("a.txt")
    if lying_there == "a folder":
        here.mkdir()
        (here / "b.txt").write_text("b")
    refused = _closed_on_screen(cfg, group, wid, commit)
    assert not refused["ok"]
    assert [r.split(":")[0] for r in refused["reasons"]] == ["files_not_tested"]
    assert (
        "no such run was given api/a (1 of this item's 2 files)"
        in refused["reasons"][0]
    )


def test_a_link_and_a_deleted_file_of_a_landed_commit_are_what_they_are_there(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    api = group / "api"
    (api / "gone.txt").write_text("gone")
    (api / "linked").symlink_to("a.txt")
    (api / "inside").mkdir()
    (api / "inside/up").symlink_to("..")
    _git(api, "add", "--", "gone.txt", "linked", "inside/up")
    _git(api, "commit", "-qm", "more")
    _git(api, "rm", "-q", "gone.txt")
    _git(api, "commit", "-qm", "less")
    commit = _head(group)
    files = ["api/gone.txt", "api/linked", "api/inside/up/a.txt", "api/inside"]
    tree = _git(api, "rev-parse", f"{commit}^{{tree}}")
    # The checkout goes on to other content for every one of them.
    _git(api, "checkout", "-q", "-B", "later", f"{commit}~2")
    (api / "linked").write_text("a file now")
    there = receipts.how_files_lie(group, files, {"api": tree})
    assert there.by_repo == {"api": files}
    assert there.leads_to == {
        "api/gone.txt": "api/gone.txt",
        "api/linked": "api/a.txt",
        "api/inside/up/a.txt": "api/a.txt",
        "api/inside": "api/inside",
    }
    assert there.folders == {"api/inside"}
    here = receipts.how_files_lie(group, files)
    assert here.leads_to["api/linked"] == "api/linked" and not here.folders


@pytest.mark.parametrize("command", ["done", "land"])
def test_a_close_that_is_named_again_is_the_one_that_was_asked_for(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """Its commit, environment and evaluator, and what it kept. One dropped is another close."""
    me = _Person(cfg, group, monkeypatch, capsys, [])
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    wid = me.item(TARGET, criteria=[{**TESTED[0], "code": "AC 1"}])
    # A commit without work of the item is not taken for it where there is later work.
    (group / "api/a.txt").write_text("the item's work")
    _git(group / "api", "commit", "-qam", "work")
    note = group / "api/note.txt"
    note.write_text("theirs\n")
    run = me.ran(TARGET)
    note.unlink()
    me.prove(wid, run, ["AC 1"])
    commit, now = _head(group), int(time.time())
    _evaluated(cfg, group, _walked(cfg, group, wid, commit, now), now)
    held = radar.active_claims(cfg, group)[0]
    given = ["--keep-resources", "--require-evaluator", "--env=test"]
    lacks = ["proof_surroundings_local"]
    if command == "land":
        # The repository has moved on since that commit, in the item's own file. That is
        # not published yet, which is a second reason beside the run.
        _pushed(group / "api")
        given.insert(0, f"--sha={commit}")
        lacks.insert(0, "work_elsewhere")
        (group / "api/a.txt").write_text("later")
        _git(group / "api", "commit", "-qam", "later")
    said = me.types(0, "work", command, wid, *given)
    # The first line has room for one reason. Each has its own line below, and its close.
    assert f"[VERIFIED, not certified: {lacks[0]}]" in said[0]
    lines = [line for line in said if line.startswith("  - ")]
    assert [line[4:].split(":")[0] for line in lines] == lacks
    again = f"`harness work {command} {wid} {' '.join(given)}`"
    assert all(again in line for line in lines), lines
    there = f" with api at {commit[:12]} checked out, then `harness work prove"
    assert (there in lines[-1]) == (command == "land")
    if command == "land":
        _pushed(group / "api")
        me.follow(lines[0], wid)
    _git(group / "api", "checkout", "-q", commit)
    me.follow(lines[-1], wid)
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert work.is_closed(item) and item["certified_cached"]
    assert held and radar.active_claims(cfg, group)[0] == held


def test_an_item_of_a_thousand_files_is_named_in_a_command_and_its_files_are_not(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    files = [*TARGET, *_a_thousand_files(group)]
    me = _Person(cfg, group, monkeypatch, capsys, [])
    wid = me.item(files)
    note = group / "api/note.txt"
    note.write_text("theirs\n")
    run = me.ran(files)
    note.unlink()
    me.prove(wid, run)
    said = me.types(0, "work", "done", wid, "--keep-resources")
    assert max(map(len, said)) < 700 and "api/src/" not in "\n".join(said)
    me.follow(_one(said, "  - proof_surroundings_local:"), wid)
    said = me.types(0, "work", "done", wid, "--keep-resources")
    assert not [line for line in said if "proof_surroundings_local" in line]
    # The review it asks for is given all of them as well.
    ask = _one(said, "  - evaluation_missing:")
    assert ask.endswith(f"`harness consult --work-id {wid}`.")


def test_a_command_printed_for_another_workspace_than_the_readers_names_it(
    cfg: paths.HarnessPaths,
    group: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    me = _Person(cfg, group, monkeypatch, capsys, [])
    _own_workspace(tmp_path / "theirs")
    monkeypatch.chdir(tmp_path / "theirs")
    here = f"--workspace={group}"

    def named(line: str) -> str:
        said = re.findall(r"`(harness [^`]+)`", line)
        said += re.findall(r"^    (harness .+)$|\b[Rr]un (harness [^`]+?)\. ", line)
        assert said and all(here in str(command) for command in said), line
        return line

    wid = me.item(PAIR)
    said = me.types(0, "work", "verify", wid, "--no-cache", "--files=api/a.txt", here)
    me.follow(named(_one(said, "files_not_tested")), wid)
    # A refusal, and the page about the item that shows the same reasons.
    note = group / "api/note.txt"
    note.write_text("theirs\n")
    said = me.types(3, "work", "done", wid, "--keep-resources", here)
    line = _one(said, "Commit your own paths")
    note.unlink()
    me.follow(named(line), wid, commit=_head(group))
    said = me.types(0, "work", "context", "--work", wid, here)
    named(_one(said, "harness consult", " --work-id"))
    # What a closed item says in place of the command it does not take.
    said = me.types(1, "work", "verify", wid, here)
    assert [named(line) for line in said if "harness " in line]
    # Read in that workspace, the same line has no need of it. It is stored without.
    monkeypatch.chdir(group)
    said = me.types(0, "work", "done", wid, "--keep-resources")
    assert "harness consult --work-id" in "\n".join(said)
    assert "--workspace" not in "\n".join(said)


def test_a_run_of_an_item_is_of_every_file_it_names_or_says_what_is_missing(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    me = _Person(cfg, group, monkeypatch, capsys, [])
    run = ["verify", "--no-cache", "--work"]
    (group / "api/sub").mkdir()
    (group / "api/sub/b.txt").write_text("b\n")
    wid = me.item(["api/a.txt", "api/sub"])
    assert me.types(2, *run, wid) == [
        f"{wid} names api/sub, and a run is proof of single files. Give the files you"
        " changed under it too."
    ]
    # A name that only begins like the folder's lies somewhere else.
    (group / "api/sub.txt").write_text("beside it\n")
    assert "names api/sub," in me.types(2, *run, wid, "--", "api/sub.txt")[0]
    out = json.loads("\n".join(me.types(0, *run, wid, "--json", "--", "api/sub/b.txt")))
    assert out["targets"] == ["api/a.txt", "api/sub/b.txt"]
    bare = me.item([])
    told = json.loads(me.types(2, *run, bare, "--json")[0])
    assert (told["ok"], told["status"]) == (False, "usage_error")
    assert told["hint"].startswith(
        f"{bare} names no files, so there is nothing to run."
    )
    # Nobody's item is changed by a run, so another thread's can be named.
    monkeypatch.setenv("T3CODE_THREAD_ID", LEAD.thread_id)
    monkeypatch.delenv("CODEX_SESSION_ID")
    own = me.item(TARGET)
    assert json.loads("\n".join(me.types(0, *run, own, "--json")))["targets"] == TARGET


@pytest.mark.parametrize("act", ["prove", "spec", "waive", "revoke"])
def test_an_act_on_a_closed_item_says_that_its_certification_is_gone(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    act: str,
) -> None:
    me = _Person(cfg, group, monkeypatch, capsys, [])
    spare = {"code": "AC-2", "text": "Nice to have", "proof_class": "manual"}
    wid = me.item(TARGET, criteria=[*TESTED, {**spare, "required": False}])
    run = me.ran(TARGET)
    me.prove(wid, run)
    _review(cfg, group, TARGET, int(time.time()))
    given = work.grant_waiver(
        cfg, group, LEAD, work_id=wid, criterion_code="AC-2", reason="Not needed"
    )
    assert given["closed_item"] == ""
    close = ["work", "done", wid, "--keep-resources"]
    assert "[CERTIFIED]" in me.types(0, *close)[0]
    typed = {
        "prove": ["prove", wid, "--ac", "AC-1", "--receipt", run],
        "spec": ["spec", wid, "--ac", "AC-3|manual|The page reads well", "--optional"],
        "waive": ["waive", wid, "--ac", "AC-2", "--reason", "Not needed"],
        "revoke": ["waive", "--revoke", given["waiver_id"]],
    }[act]
    if act == "waive":
        monkeypatch.setenv("T3CODE_THREAD_ID", LEAD.thread_id)
        monkeypatch.delenv("CODEX_SESSION_ID")
    line = _one(me.types(0, "work", *typed), "is closed and was certified.")
    assert line.endswith(f"Close it again: `harness {' '.join(close)}`.")
    item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
    assert work.is_closed(item) and not item["certified_cached"]
    with work.open_db(cfg, group, write=False) as db:
        gone = "SELECT summary FROM work_events WHERE kind = 'certification_gone'"
        (kept,) = [row[0] for row in db.execute(gone)]
    assert kept.endswith(
        "on a closed item: certified no longer until it is closed again"
    )
    if act == "prove":
        # What is gone once is not said to go again.
        said = me.types(0, "work", *typed)
        assert _one(said, "is closed. This counts once it is closed again.")
        me.follow(line, wid)
        item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
        assert item["certified_cached"]


@pytest.mark.parametrize(
    "since",
    ["nothing", "its review is gone", "the same files squashed", "another change"],
)
def test_a_certificate_does_not_go_because_the_folder_was_tidied_up(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    since: str,
) -> None:
    api, task = group / "api", group.parent / "task/api"
    _pushed(api)
    _git(api, "worktree", "add", "-q", "-b", "topic", str(task))
    me = _Person(cfg, group, monkeypatch, capsys, [])
    wid = me.item(TARGET, criteria=TESTED)
    # The item was worked on in the folder too.
    work.verify_work(cfg, task.parent, WRITER, work_id=wid, run_tests=False)
    me.prove(wid, me.ran(TARGET))
    review = _review(cfg, group, TARGET, int(time.time()))
    close = ["work", "done", wid, "--keep-resources"]
    assert "[CERTIFIED]" in me.types(0, *close)[0]
    _git(api, "worktree", "remove", "--force", str(task))
    _git(api, "branch", "-D", "topic")
    if since == "the same files squashed":
        squash = _git(api, "commit-tree", "HEAD^{tree}", "-m", "squash")
        _git(api, "reset", "-q", "--hard", squash)
        _pushed(api)
    if since == "its review is gone":
        with receipts.open_db(cfg, group, write=True) as db:
            db.execute(
                "DELETE FROM review_receipts WHERE review_id=?", (review["review_id"],)
            )
    if since == "another change":
        # The run and the review were of other files, so this is asked anew.
        (api / "a").write_text("later")
        _git(api, "commit", "-qam", "later")
        _pushed(api)
    for _ in range(2):
        said = me.types(3 if since == "another change" else 0, *close)
        if since == "another change":
            assert said[-1] == f"  - {wid} stays closed as it was: done."
        else:
            assert "[CERTIFIED]" in said[0], said
            line = _one(
                said, "source_gone: the item was also worked on in topic of api"
            )
            assert line.startswith("  - certificate_kept: ")
            assert ("evaluation_missing: " in line) == (since == "its review is gone")
            # The page says before the close what the close will say.
            page = "\n".join(me.types(0, "work", "context", "--work", wid))
            assert "A close now would be certified: certificate_kept: " in page
            assert "not certified" not in page
        item = work.get_contract_spec(cfg, group, WRITER, work_id=wid)["item"]
        assert item["status"] == "done" and item["certified_cached"]


@pytest.mark.parametrize("by", ["this version", "an older version"])
@pytest.mark.parametrize(
    "given", [TARGET, ["api/common.py"]], ids=["its file", "another"]
)
def test_a_rejection_of_a_certified_item_takes_the_certificate(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    given: list[str],
    by: str,
) -> None:
    """An older version records one and leaves the certificate. The next close takes it then."""
    me = _Person(cfg, group, monkeypatch, capsys, [])
    files = [*TARGET, "api/a"]
    wid = me.item(files)
    me.prove(wid, me.ran(files))
    now = int(time.time())
    _review(cfg, group, files, now)
    close = ["work", "done", wid, "--keep-resources"]
    assert "[CERTIFIED]" in me.types(0, *close)[0]

    def certified(item: str = wid) -> bool:
        spec = work.get_contract_spec(cfg, group, WRITER, work_id=item)
        return spec["item"]["certified_cached"]

    with monkeypatch.context() as patch:
        if by == "an older version":
            patch.setattr(receipts, "AGAINST", {})
        _review(cfg, group, given, now + 1, verdict="fail")
    # One of other files on this tree holds the close, and says nothing of this work.
    mine = given == TARGET
    assert certified() == (by == "an older version" or not mine)
    # Another item with that file. A pass of its files has cleared it for this one since.
    other = me.item(TARGET)
    me.prove(other, me.ran(TARGET))
    _review(cfg, group, TARGET, now + 1)
    assert "[CERTIFIED]" in me.types(0, "work", "done", other, "--keep-resources")[0]
    said = me.types(3, *close)
    assert _one(said, "evaluation_rejected: ")
    stays = f"  - {wid} stays closed as it was: done."
    if mine and by == "an older version":
        stays += " It was certified, and a rejection has taken that."
    assert _one(said, "stays closed as it was") == stays
    assert certified() == (not mine) and certified(other)
    # A pass of the item's files clears it, and the next close certifies again.
    _review(cfg, group, files, now + 2)
    assert "[CERTIFIED]" in me.types(0, *close)[0] and certified()


def test_who_acts_on_anothers_item_is_told_commands_that_say_so_again(
    cfg: paths.HarnessPaths,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    me = _Person(cfg, group, monkeypatch, capsys, [])
    by_a_person = {"code": "AC-1", "text": "Read by a person", "proof_class": "manual"}
    wid = me.item(TARGET, criteria=[by_a_person])
    run = me.ran(TARGET)
    me.prove(wid, run)
    _as_the_installed_build_ran_it(cfg, group, run)
    close = ["work", "done", wid, "--keep-resources"]
    own = _one(me.types(3, *close), "  - AC-1:", "recorded before runs said")
    assert "--allow-cross-thread" not in own
    monkeypatch.setenv("T3CODE_THREAD_ID", LEAD.thread_id)
    monkeypatch.delenv("CODEX_SESSION_ID")
    close.append("--allow-cross-thread")
    line = _one(me.types(3, *close), "  - AC-1:", "recorded before runs said")
    assert line.replace(f"{wid} --allow-cross-thread", wid) == own
    assert line.count("--allow-cross-thread") == 2
    me.follow(line, wid)
    me.types(0, *close)


def test_a_close_that_rests_on_a_walkthrough_is_certified_only_where_it_shows_the_deployment(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    commit = _head(group)
    wid = _proved(cfg, group, 1000)
    asked: dict[str, Any] = dict(require_walkthrough=True, require_evaluator=True)

    def closes(shows: str, now: int) -> dict[str, Any]:
        """An evaluated walkthrough against a deployment of that revision, and the decision."""
        _evaluated(cfg, group, _walked(cfg, group, wid, shows, now), now + 1)
        decided = _decide(cfg, group, wid, now + 2, **asked)
        # Whatever the walkthrough shows of the deployment, the close is not refused.
        assert decided["ok"], decided["reasons"]
        assert not [r for r in decided["reasons"] if "deployment_" in r]
        return decided

    # The workspace names no application address.
    nowhere = closes(commit, 1010)
    assert _state(nowhere) == "verified"
    assert _why(nowhere) == [
        "deployment_not_shown: deployment_base_missing: set [ui].base_url to the"
        " application address before certifying a deployment."
    ]
    # It names one. The walkthrough observed no revision there.
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    unobserved = closes("", 1020)
    assert _state(unobserved) == "verified"
    assert _why(unobserved) == [
        "deployment_not_shown: deployment_revision_missing: no revision observed. For a"
        " separate API, list its trusted origin in [ui].allowed_origins. Run the"
        " walkthrough against a deployment that reports the revision it runs."
    ]
    # It observed another commit running.
    other = closes("f" * 40, 1030)
    assert _state(other) == "verified"
    assert _why(other) == [
        "deployment_not_shown: deployment_revision_mismatch: deployed frontend revision"
        f" mismatch for api against landed commit {commit}. Run the walkthrough against"
        " a deployment of that commit."
    ]
    assert other["certification"]["basis"]["deployment"]["matches"] == {}
    # It observed the beginning of that commit's ID, which is not only that commit's.
    for length in (7, 39):
        short = closes(commit[:length], 1035 + length // 10)
        assert short["ok"] and _state(short) == "verified"
        assert _why(short) == [
            "deployment_not_shown: deployment_revision_short: the deployed frontend of"
            f" api reports {commit[:length]}, the first {length} characters of a commit"
            " ID. Another commit can begin with them. Have the deployment report the"
            " full ID, and run the walkthrough again."
        ]
        assert short["certification"]["basis"]["deployment"]["matches"] == {}
    # It observed the commit that names the tree: certified.
    shown = closes(commit, 1040)
    assert _state(shown) == "certified" and _why(shown) == []
    matched = shown["certification"]["basis"]["deployment"]["matches"]
    assert matched["frontend"]["landed_commit"] == commit
    assert shown["certification"]["basis"]["deployment"]["shown"]
    assert not other["certification"]["basis"]["deployment"]["shown"]
    assert work.deployment_said(shown["certification"]) == (
        "deployment_shown: the walkthrough it rests on saw this running: api at"
        f" {commit[:12]}."
    )
    assert shown["deployment_matches"] == matched


@pytest.mark.parametrize(
    "address, said",
    [
        ("", "deployment_base_missing: set [ui].base_url to the"),
        ("https://staging.example.org", "deployment_base_mismatch: capture the"),
    ],
)
@pytest.mark.parametrize(
    "option",
    ["expected_frontend_sha", "expected_backend_sha", "expected_deployment_id"],
)
def test_what_a_caller_names_is_compared_and_the_address_decides_only_the_grade(
    cfg: paths.HarnessPaths, group: Path, option: str, address: str, said: str
) -> None:
    _settings(group, f'[ui]\nbase_url = "{address}"\n' if address else "")
    commit = _head(group)
    wid = work.start_work(
        cfg, group, WRITER, title="Named", offline=True, raw_files=TARGET, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    walked = _attached(
        cfg,
        group,
        wid,
        commit,
        1001,
        deployed_backend_sha=commit,
        deployment_id="build-42",
        environment="stage",
    )
    _evaluated(cfg, group, walked, 1002)
    recorded = "build-42" if option == "expected_deployment_id" else commit
    required: dict[str, Any] = {"require_walkthrough": True, option: recorded}
    # The walkthrough recorded what the caller names: the address refuses nothing.
    passed = _decide(cfg, group, wid, 1003, **required)
    assert passed["ok"], passed["reasons"]
    assert _state(passed) == "verified"
    lines = _why(passed)
    assert len(lines) == 1 and lines[0].startswith(f"deployment_not_shown: {said}")
    # Anything else than it recorded is refused, and that is the only reason.
    other = "build-43" if option == "expected_deployment_id" else "f" * 40
    wrong: dict[str, Any] = {**required, option: other}
    refused = _decide(cfg, group, wid, 1003, **wrong)
    assert not refused["ok"]
    assert all("mismatch: got" in reason for reason in refused["reasons"])
    # Where a deployment is required, its own address refuses, whatever `[ui]` has.
    more = f'[ui]\nbase_url = "{address}"\n' if address else ""
    _deployed_in_stage(group, "https://elsewhere.example.org", more)
    strict = _decide(cfg, group, wid, 1003, **required)
    assert not strict["ok"]
    assert (
        "deployment_base_mismatch: capture the application at"
        " [land.environments.stage].base_url to certify this deployment."
        in strict["reasons"]
    )
    _deployed_in_stage(group, APP, more)
    assert _state(_decide(cfg, group, wid, 1003, **required)) == "certified"


def test_a_walkthrough_recorded_for_one_repository_can_show_the_deployment_of_two(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _second_member(group)
    _settings(
        group,
        f'[ui]\nbase_url = "{APP}"\nfrontend_repo = "web"\nbackend_repo = "api"\n',
    )
    api, web = _head(group), _head(group, "web")
    wid = work.start_work(
        cfg, group, WRITER, title="Both", offline=True, raw_files=BOTH, now=1000
    )["item"]["id"]
    work.define_contract(cfg, group, WRITER, work_id=wid, criteria=WALKED, now=1000)
    # Recorded for the files of one repository, it reports what both services run.
    walked = _attached(cfg, group, wid, web, 1001, deployed_backend_sha=api)
    assert walked["repo"] == "api"
    _evaluated(cfg, group, walked, 1002)
    shown = _decide(cfg, group, wid, 1003, require_walkthrough=True)
    assert shown["ok"], shown["reasons"]
    assert _state(shown) == "certified" and _why(shown) == []


def test_every_reason_a_deployment_is_not_shown_ends_with_what_to_do() -> None:
    api, web, docs = "a" * 40, "b" * 40, "c" * 40
    asked = work.Close("done", "DEMO-1")

    def lines(
        record: dict[str, str], commits: dict[str, str], **roles: str
    ) -> list[str]:
        _, lacking = receipts.deployment_shown(
            {"base_url": APP, "version_url": "", **record},
            commits,
            policy_base_url=APP,
            policy_version_url="",
            **roles,
        )
        trees = {member: f"tree of {member}" for member in commits}
        said = work.deployment_not_shown(
            lacking,
            record["repo"],
            work.CloseSubject("all", "t", trees, commits),
            asked,
        )
        assert all(line.startswith("deployment_not_shown: ") for line in said)
        return [line.removeprefix("deployment_not_shown: ") for line in said]

    both = {"deployed_frontend_sha": web, "deployed_backend_sha": api}
    mapped = {"frontend_repo": "web", "backend_repo": "api"}
    # One walkthrough for the files of two repositories carries their joined name.
    assert lines({"repo": "api,web", **both}, {"api": api, "web": web}, **mapped) == [
        "deployment_commit_missing: no commit names the tree of api,web being closed,"
        " so its walkthrough cannot be shown to run it. A walkthrough recorded for files"
        " of two repositories has no commit named for it: record it for the files of one"
        " of them."
    ]
    # Two repositories and no service named for either.
    assert lines({"repo": "api", **both}, {"api": api, "web": web}) == [
        "deployment_repo_mapping_required: set frontend_repo and backend_repo for the"
        " affected services."
    ]
    # A third repository that no service is mapped to.
    assert lines(
        {"repo": "api", **both}, {"api": api, "web": web, "docs": docs}, **mapped
    ) == [
        "deployment_repo_mapping_required: no service mapped to docs. Name it as"
        " `[ui].frontend_repo` or `[ui].backend_repo`, or say that it is never deployed:"
        " `<repository> = []` in `[land.environments.<name>.repos]`."
    ]
    # A repository no commit names, and a folder that is no repository at all.
    part = work.CloseSubject("api,web", "t", {"api": "t1", "web": "t2"}, {"api": api})
    assert work.deployment_not_shown([], "api", part, asked) == [
        "deployment_not_shown: web has uncommitted changes, so no commit names the tree"
        " being closed. Commit the item's own files, run the walkthrough against a"
        " deployment of that commit, and close by it: `harness work land DEMO-1 --sha"
        " <commit>`.",
    ]
    bare = work.CloseSubject("plain", "t")
    assert work.deployment_not_shown([], "", bare, asked) == [
        "deployment_not_shown: plain has no commit, because it is no git repository or"
        " an empty one. Only a commit can be shown deployed.",
    ]


def _a_thousand_files(group: Path) -> list[str]:
    """Committed files that no test is mapped to, so one run can be given them all."""
    source = group / "api/src"
    source.mkdir()
    for n in range(1000):
        (source / f"m{n:04}.txt").write_text(f"{n}\n")
    _git(group / "api", "add", "src")
    _git(group / "api", "commit", "-qm", "many")
    return sorted(f"api/src/{path.name}" for path in source.iterdir())


def test_whether_a_deployment_is_shown_is_asked_once_however_much_the_item_holds(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings(group, f'[ui]\nbase_url = "{APP}"\n')
    files = _a_thousand_files(group)
    wid = _proved(cfg, group, 1000)
    _evaluated(cfg, group, _walked(cfg, group, wid, _head(group), 1010), 1011)
    connect = sqlite3.connect
    matcher = receipts.deployment_matches

    def measure() -> tuple[dict[str, Any], tuple[int, int], int]:
        opened: list[int] = []
        statements: list[str] = []
        asked: list[int] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        def count(*args: Any, **kwargs: Any) -> Any:
            asked.append(1)
            return matcher(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            patch.setattr(receipts, "deployment_matches", count)
            decided = _decide(
                cfg, group, wid, 2000, require_walkthrough=True, require_evaluator=True
            )
        return decided, (len(opened), len(statements)), len(asked)

    one = measure()
    assert _state(one[0]) == "certified" and one[2] == 1
    # A thousand files on the item and on the run that proves it, a thousand more
    # parties to it, and a thousand later runs of its check in the store.
    ran = _checked(cfg, group, wid, [*TARGET, *files])
    numbers = json.dumps(list(range(1, 1001)))
    with work.open_db(cfg, group, write=True) as db:
        db.execute(
            """INSERT INTO work_producers(work_id, thread_id, provider, model, role)
               SELECT ?, 'helper-' || value, 'codex', 'gpt-test-1', 'helper'
               FROM json_each(?)""",
            (wid, numbers),
        )
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,
                 policy_hash,run_tests,ok,targets_json,steps_json,created_at)
               SELECT 'later-'||n.value,repo,tree_sha,targets_hash,files_digest,
                 policy_hash,0,1,targets_json,'[]',created_at+n.value
               FROM receipts, json_each(?) n WHERE receipt_id=?""",
            (numbers, ran["receipt_id"]),
        )
    # The item's tree is read from the working copy: keep that part as it was.
    live = receipts.workspace_live_repo_trees(group, TARGET)

    def unchanged(*_: object, **__: object) -> tuple[str, str, dict[str, str]]:
        return live

    monkeypatch.setattr(receipts, "workspace_live_repo_trees", unchanged)
    many = measure()
    assert _state(many[0]) == "certified"
    # The same connections and statements, and the deployment is still asked about once.
    assert many[1] == one[1] and many[2] == 1
    print(
        "connections, statements and deployment checks at 1 and at 1,000:",
        (*one[1], one[2]),
        (*many[1], many[2]),
    )


def test_the_decision_reads_the_same_however_many_paths_files_or_passes_there_are(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _a_thousand_files(group)
    wid = _proved(cfg, group, 1000)
    first = _review(cfg, group, TARGET, 1005)
    connect = sqlite3.connect

    def measure() -> tuple[dict[str, Any], tuple[int, int]]:
        opened: list[int] = []
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            decided = _decide(cfg, group, wid, 2000)
        return decided, (len(opened), len(statements))

    one = measure()
    assert _state(one[0]) == "certified"
    # A thousand files on the item and on the run that proves it, a thousand paths on
    # the review that covers them, and a thousand later passes on the tree that cover
    # none of them.
    _checked(cfg, group, wid, [*TARGET, *files])
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE review_receipts SET targets_json = ? WHERE review_id = ?",
            (json.dumps(sorted([*TARGET, *files])), first["review_id"]),
        )
        db.execute(
            """INSERT INTO review_receipts(review_id, repo, tree_sha, targets_hash,
                 author_provider, reviewer_provider, reviewer_model, cross_provider,
                 verdict, summary, thread_id, created_at, author_thread,
                 reviewer_thread, reviewer_run_id, dispatch_id, authenticated,
                 targets_json)
               SELECT 'rev-later-' || n.value, repo, tree_sha, targets_hash,
                 author_provider, reviewer_provider, reviewer_model, cross_provider,
                 verdict, summary, thread_id, created_at + n.value, author_thread,
                 reviewer_thread, reviewer_run_id, dispatch_id, authenticated,
                 '["api/elsewhere"]'
               FROM review_receipts, json_each(?) n WHERE review_id = ?""",
            (json.dumps(list(range(1, 1001))), first["review_id"]),
        )
    # The item's tree is read from the working copy: keep that part as it was.
    live = receipts.workspace_live_repo_trees(group, TARGET)

    def unchanged(*_: object, **__: object) -> tuple[str, str, dict[str, str]]:
        return live

    monkeypatch.setattr(receipts, "workspace_live_repo_trees", unchanged)
    many = measure()
    assert _state(many[0]) == "certified"
    assert _evaluation(many[0])["id"] == first["review_id"]
    assert many[1] == one[1]
    print("decision connections and statements at 1 and at 1,000:", one[1], many[1])


def test_pre_switch_review_cannot_certify_unpublished_work(
    cfg: paths.HarnessPaths,
    group: Path,
) -> None:
    repo = group / "api"
    _pushed(repo)
    wid = _proved(cfg, group, 1000)
    _review(cfg, group, TARGET, 1005)
    assert _state(_decide(cfg, group, wid, 1006)) == "certified"
    _git(repo, "switch", "-qc", "feature")
    (repo / "a.txt").write_text("unpublished")
    _git(repo, "commit", "-qam", "new work")
    closed = work.done_work(cfg, group, WRITER, work_id=wid, now=1010, on_screen=True)
    assert not closed["ok"] and not closed["certified"]
    assert (
        closed["decision"]["verification_proof"]["AC-1"]["code"] == "proof_other_tree"
    )
