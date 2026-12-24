"""One authoritative policy per workspace across CLI and library readers."""

import json
import shutil
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import (
    colophon_tickets,
    consult,
    parity,
    radar,
    ui_proof,
    workspace_policy,
)
from harness_core.errors import HarnessError

POLICY = """
[consult]
high_risk_paths = ["specific/"]
[ui]
require_walkthrough = true
[tickets]
project_key = "GROUP"
[parity]
enforce = false
[parity.repos]
web = "origin/stable"
[leak]
private_names = "block"
[handoff]
age_minutes = 30
"""


@pytest.fixture
def group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in (
        "HOME",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.setenv(key, str(tmp_path / key))
    root = tmp_path / "group"
    for repo in ("api", "web"):
        (root / repo / ".git").mkdir(parents=True)
        (root / repo / "src" / "nested").mkdir(parents=True)
        child = tmp_path / "task" / repo
        child.mkdir(parents=True)
        (child / ".git").write_text(
            f"gitdir: {root / repo / '.git' / 'worktrees' / 'task'}\n"
        )
    (root / ".harness.toml").write_text(POLICY)
    return root


def test_all_readers_share_owner(group: Path) -> None:
    task = group.parent / "task"
    docs = group / "docs" / "nested"
    docs.mkdir(parents=True)
    for start in (
        group,
        docs,
        group / "api",
        group / "api/src/nested",
        task,
        task / "api",
    ):
        assert consult.load_policy(start).high_risk_paths == ("specific/",)
        assert ui_proof.load_ui_policy(start).require_walkthrough
        assert colophon_tickets.discover_project(start, saved="OTHER") == (
            "GROUP",
            "workspace_config",
        )
        assert parity.policy(start)["enforce"] is False
        assert workspace_policy.load_section(start, "handoff") == {"age_minutes": 30}
        assert not workspace_policy.allow_private_names(start)


@pytest.mark.parametrize("relative", ["task", "task/api"])
def test_linked_sources_cannot_supply_a_missing_owner_policy(
    group: Path, relative: str
) -> None:
    (group / ".harness.toml").unlink()
    linked = group.parent / relative
    for filename in (
        ".harness-review.json",
        ".harness-work.json",
        ".agent-harness/config.toml",
    ):
        path = linked / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text("invalid")
    (linked / ".harness.toml").write_text('[leak]\nprivate_names="allow"')
    assert workspace_policy.discover_policy(linked) is None
    assert not workspace_policy.allow_private_names(linked)
    assert workspace_policy.location(linked).shadowed == (linked / ".harness.toml",)
    assert consult.load_policy(linked).source == "default"
    assert ui_proof.load_ui_policy(linked).source == "default"
    assert colophon_tickets.read_workspace_config(linked) == {}
    if relative == "task":
        docs = linked / "docs"
        docs.mkdir()
        assert not workspace_policy.allow_private_names(docs)
    (group / "api/.harness.toml").write_text('[leak]\nprivate_names="allow"')
    assert workspace_policy.allow_private_names(group.parent / "task/api")


def test_container_shadows_whole_member_file_and_warns_once(
    group: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    member = group / "api"
    (member / ".harness.toml").write_text(
        '[leak]\nprivate_names="allow"\n[work]\nproject="MEMBER"\n'
    )
    (group / ".harness.toml").write_text("[review]\n")
    assert colophon_tickets.discover_project(member) == ("", "unconfigured")
    assert not workspace_policy.allow_private_names(member)
    with patch.object(tomllib, "load", wraps=tomllib.load) as parsed:
        assert (
            harness_cli.main(
                ["land-check", "--workspace", str(member), "--json", "missing.txt"]
            )
            == 0
        )
        out = capsys.readouterr()
        assert parsed.call_count == 1
        assert len(out.err.splitlines()) == 1
        assert "api/.harness.toml" in out.err and "shadowed" in out.err
        assert json.loads(out.out)["ok"]


def test_legacy_sources_and_aliases(group: Path) -> None:
    (group / ".harness.toml").unlink()
    (group / ".harness-review.json").write_text('{"cross_provider_review":false}')
    (group / ".harness-work.json").write_text('{"colophon_project":"legacy"}')
    legacy = group / ".agent-harness/config.toml"
    legacy.parent.mkdir()
    legacy.write_text("[ui]\nrequire_evaluator=true\n")
    child = group.parent / "task" / "api"
    assert consult.load_policy(child).cross_provider_review is False
    assert ui_proof.load_ui_policy(child).source == str(legacy)
    assert colophon_tickets.discover_project(child) == ("LEGACY", "workspace_config")
    assert colophon_tickets.discover_project(child, explicit="override") == (
        "OVERRIDE",
        "flag",
    )


def test_doctor_names_shadowed_file_for_both_scopes(group: Path) -> None:
    from harness_cli import onboarding
    from harness_core import paths

    child = group / "api"
    (child / ".harness.toml").write_text("[broken")
    with (
        patch.object(
            colophon_tickets,
            "whoami",
            return_value=colophon_tickets.ColophonStatus(False, False, False),
        ),
        patch.object(
            ui_proof,
            "probe_browser_runtime",
            return_value={"ready": False, "reason": "offline"},
        ),
    ):
        for start in (group, child):
            checks = onboarding.workspace_checks(start, paths.resolve())
            warnings = [c for c in checks if c.code == "workspace.policy_shadowed"]
            assert len(warnings) == 1
            assert warnings[0].note and "api/.harness.toml" in warnings[0].message
            assert not any("parity.repos.web" in c.message for c in checks)


def test_one_snapshot_per_command_and_no_stale_retry(group: Path) -> None:
    from harness_cli import private_list
    from harness_core import leak

    start = group / "api"
    with (
        workspace_policy.command_scope(),
        patch.object(tomllib, "load", wraps=tomllib.load) as parsed,
        patch.object(leak.Denylist, "load", wraps=leak.Denylist.load) as private,
    ):
        scan = private_list.WorkspaceScan()
        scan.ruleset(group)
        (group / ".harness.toml").write_text('[leak]\nprivate_names="allow"\n')
        scan.ruleset(start, classes=leak.PRODUCT)
        assert not workspace_policy.allow_private_names(start)
        assert ui_proof.load_ui_policy(start).require_walkthrough
        assert consult.load_policy(group).high_risk_paths == ("specific/",)
        assert parsed.call_count == private.call_count == 1
    assert workspace_policy.allow_private_names(start)
    assert not ui_proof.load_ui_policy(start).require_walkthrough


def moved_away(group: Path) -> Path:
    """The folder of a thread as `harness move` leaves it: an empty Git folder on top of the checkouts and of T3's links."""
    task = group.parent / "task"
    (task / ".git").mkdir()
    (task / ".harness.toml").symlink_to(group / ".harness.toml")
    return task


@pytest.mark.parametrize("name", [".harness.toml", ".harness-review.json"])
def test_the_link_of_a_thread_to_the_settings_of_its_project_is_read(
    group: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    task, theirs = moved_away(group), group / name
    if name != ".harness.toml":
        (task / ".harness.toml").unlink()
        (group / ".harness.toml").unlink()
        theirs.write_text('{"cross_provider_review": false}')
        (task / name).symlink_to(theirs)
    # Nor does a second one beside it change that, or one that has not all of the repositories.
    beside = task.with_name("beside")
    (beside / ".git").mkdir(parents=True)
    (task / "web").rename(beside / "web")
    (beside / name).symlink_to(theirs)
    for folder in (task, beside):
        with workspace_policy.command_scope():
            section, path = workspace_policy.section_with_source(folder, "review")
        assert section and path == theirs
        # What counts as its workspace is another matter.
        assert radar.canonical_workspace(folder) == folder
    # The project has none any more, and T3's link is still there.
    theirs.unlink()
    assert workspace_policy.section_with_source(task, "review") == ({}, None)
    assert not capsys.readouterr().err


def test_any_other_link_to_settings_is_refused_and_named(
    group: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Otherwise a folder could take over what the settings of another project allow."""
    task = moved_away(group)
    link, theirs = task / ".harness.toml", group / ".harness.toml"

    def refused(leads: Path) -> None:
        with (
            workspace_policy.command_scope(),
            pytest.raises(HarnessError) as error,
        ):
            workspace_policy.load_section(task, "leak")
        assert error.value.detail == {"file": ".harness.toml", "reason": "link"}
        assert f"{link} is a link to {leads}, " in capsys.readouterr().err

    def to(target: Path) -> None:
        link.unlink()
        link.symlink_to(target)

    assert workspace_policy.load_section(task, "leak")
    # To another file, also one of this project, and to nothing.
    other = group.parent / "other.toml"
    for target in (other, group / "api/.harness.toml", group / "nothing"):
        if target.name != "nothing":
            target.write_text(POLICY)
        to(target)
        refused(target)
    # The file of the project is a link itself.
    theirs.rename(group / "real.toml")
    theirs.symlink_to(group / "real.toml")
    to(theirs)
    refused(group / "real.toml")
    theirs.unlink()
    (group / "real.toml").rename(theirs)
    assert workspace_policy.load_section(task, "leak")
    # Something in the folder does not come from the project: a repository of its own, a checkout of another project, one
    # with another name, and one that nobody can look into.
    more = task / "more"
    main = group.parent / "elsewhere/more/.git/worktrees/task"
    for said in (None, f"{main}", f"{group}/api/.git/worktrees/more", "closed"):
        if said is None:
            (more / ".git").mkdir(parents=True)
        elif said == "closed":
            more.mkdir()
            more.chmod(0)
        else:
            more.mkdir()
            (more / ".git").write_text(f"gitdir: {said}\n")
        try:
            refused(theirs)
        finally:
            more.chmod(0o700)
            shutil.rmtree(more)
        assert workspace_policy.load_section(task, "leak")
    # Nothing in it says where it comes from.
    for name in ("api", "web"):
        shutil.rmtree(task / name)
    refused(theirs)


def test_task_policy_link_is_not_a_shadow(
    group: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task = group.parent / "task"
    mirror = task / ".harness.toml"
    mirror.symlink_to(group / ".harness.toml")
    with workspace_policy.command_scope():
        assert workspace_policy.location(task).shadowed == ()
        assert parity.policy(task)["enforce"] is False
    assert not capsys.readouterr().err
    mirror.unlink()
    other = group.parent / "other.toml"
    other.write_text("[do-not-parse")
    mirror.symlink_to(other)
    with workspace_policy.command_scope():
        assert workspace_policy.location(task).shadowed == (mirror,)
        assert parity.policy(task)["enforce"] is False
    assert (
        "workspace_policy_shadowed file=task/.harness.toml" in capsys.readouterr().err
    )


def test_doctor_explains_only_a_plain_containers_own_test_policy(group: Path) -> None:
    from harness_cli import onboarding
    from harness_core import paths

    def notices(folder: Path):
        return [
            c
            for c in onboarding.workspace_checks(folder, paths.resolve())
            if c.code == "workspace.unversioned_test_settings"
        ]

    child = group / "api"
    with (
        patch.object(
            colophon_tickets,
            "whoami",
            return_value=colophon_tickets.ColophonStatus(False, False, False),
        ),
        patch.object(
            ui_proof,
            "probe_browser_runtime",
            return_value={"ready": False, "reason": "offline"},
        ),
    ):
        assert not notices(group)
        (group / ".harness.toml").write_text(
            '[verify.mappings]\n"api/a.py" = ["api/test.py"]\n'
        )
        for folder in (group, child):
            (item,) = notices(folder)
            assert item.state == "ok" and item.note
            assert (
                "group/.harness.toml" in item.message and "no history" in item.message
            )
        (group / ".harness.toml").unlink()
        (child / ".harness.toml").write_text("[verify]\n")
        assert not notices(group) and not notices(child)
