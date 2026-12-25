"""The active wheel runtime owns registrations, independently of the caller."""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_cli import onboarding, probes, review_hooks
from harness_core import paths, waiting
from harness_core.guard import codex, settings
from harness_core.rules.publish import staging
from harness_core.skills import swap

from .conftest import activate


@pytest.fixture
def home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook_install: Callable[[Path, str], Path],
) -> Path:
    for key in list(os.environ):
        if key.startswith(("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    hook_install(tmp_path, "first")
    return tmp_path


def test_doctor_repairs_only_opted_in_hooks(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    hook_install: Callable[[Path, str], Path],
) -> None:
    assert harness_cli.main(["compact", "add", "--soft", "30000"]) == 0
    assert harness_cli.main(["scale", "add", "--agent", "claude"]) == 0
    active = hook_install(home, "current")
    (home / ".codex").mkdir()
    with patch.object(codex, "listing", return_value={"hooks": []}):
        assert harness_cli.main(["radar", "hooks", "add", "--agent", "codex"]) == 3
    codex_file = home / ".codex/hooks.json"
    before = codex_file.read_bytes(), codex_file.stat().st_ino
    capsys.readouterr()
    with patch.object(onboarding, "inspect", return_value=onboarding.Inspection()):
        rc = harness_cli.main(["doctor", "--json"])
        data = json.loads(capsys.readouterr().out)
        assert any(
            c["code"] == "hooks.compact.claude.runtime"
            and c["state"] == "fix"
            and "compact add" in c["next"]
            for c in data["checks"]
        ), data
        assert rc == 3
        assert harness_cli.main(["compact", "status"]) == 3
        capsys.readouterr()
        with patch.object(onboarding, "inspect", return_value=onboarding.Inspection()):
            rc = harness_cli.main(["doctor", "--fix", "--json"])
            report = json.loads(capsys.readouterr().out)
            assert rc == 0 and report["changes"], report
    settings = home / ".claude/settings.json"
    assert (codex_file.read_bytes(), codex_file.stat().st_ino) == before
    assert "agent-harness-radar" not in settings.read_text()
    assert str(active / "bin/python") in settings.read_text()
    assert (
        harness_cli.main(["compact", "status"]) == 0
        and "30,000" in capsys.readouterr().out
    )
    assert paths.resolve().home == home
    command = json.loads(settings.read_text())["hooks"]["PreCompact"][0]["hooks"][0][
        "command"
    ]
    result = subprocess.run(
        ["/bin/sh", "-c", command], input=b"{}", capture_output=True, timeout=6
    )
    assert result.returncode == 0 and not result.stderr


@pytest.mark.parametrize(
    "damage", ["interpreter", "module", "edited", "missing_launcher"]
)
def test_unrepairable_settings_are_preserved(home: Path, damage: str) -> None:
    assert harness_cli.main(["compact", "add"]) == 0
    file = home / ".claude/settings.json"
    if damage == "interpreter":
        (home / "first/bin/python").unlink()
    elif damage == "module":
        next(
            (home / "first/lib").glob("*/site-packages/harness_core/compact.py")
        ).unlink()
    elif damage == "edited":
        raw = json.loads(file.read_bytes())
        raw["hooks"]["PreCompact"][0]["hooks"][0]["command"] = (
            "echo foreign # agent-harness-compact-v1"
        )
        file.write_text(json.dumps(raw))
    else:
        (home / ".local/bin/harness").unlink()
    before = file.read_bytes()
    checks, changes = review_hooks.inspect_runtime_hooks(paths.resolve(), repair=True)
    assert not changes and file.read_bytes() == before
    assert len(checks) == 1 and checks[0].state in ("you", "unknown") and checks[0].next


def test_repair_does_not_enrol_other_profiles(
    home: Path, hook_install: Callable[[Path, str], Path]
) -> None:
    base = home / ".t3/userdata/providers/antigravity"
    first = base / "one/config"
    first.mkdir(parents=True)
    assert harness_cli.main(["radar", "hooks", "add", "--agent", "antigravity"]) == 0
    second = base / "two/config"
    second.mkdir(parents=True)
    hook_install(home, "second")
    config = paths.resolve()
    checks, changes = review_hooks.inspect_runtime_hooks(config)
    # The radar, and the waiting messages that come and go with it.
    assert not changes and [check.state for check in checks] == ["fix", "fix"]
    assert all(check.next.endswith("doctor --fix") for check in checks)
    checks, changes = review_hooks.inspect_runtime_hooks(config, repair=True)
    assert len(changes) == 2 and [check.state for check in checks] == ["ok", "ok"]
    assert not (second / "hooks.json").exists()
    contents = (first / "hooks.json").read_bytes()
    assert b"PreToolUse" not in contents and b"/second/bin/python" in contents
    assert review_hooks.inspect_runtime_hooks(config, repair=True)[1] == []
    assert contents == (first / "hooks.json").read_bytes()


def test_binding_preserves_installed_templates(home: Path) -> None:
    """Compare every bound definition to the original builder run inside the same venv."""
    from harness_cli import compact as cli_compact
    from harness_core import compact, scale

    cfg = paths.resolve()
    for family in ("radar", "scale"):
        runtime = review_hooks.installed_runtime(home, family)
        root = cfg.state / family
        for codex_home, acp in ((True, False), (False, False), (False, True)):
            for event in review_hooks.events_for(family, acp):
                spec = review_hooks.entry(family, event, root, codex_home, acp)
                with (
                    patch("sys.executable", runtime[0]),
                    patch.object(
                        scale,
                        "__file__",
                        str(Path(runtime[1]) / "harness_core/scale.py"),
                    ),
                ):
                    installed = review_hooks.entry(family, event, root, codex_home, acp)
                assert review_hooks.bind(spec, runtime) == installed
    runtime = review_hooks.installed_runtime(home, "compact")
    for event in compact.EVENTS:
        root = cfg.state / "compact"
        spec = cli_compact.entry(
            event, root, cli_compact.DEFAULTS, home / ".claude/projects"
        )
        with (
            patch("sys.executable", runtime[0]),
            patch.object(
                compact, "__file__", str(Path(runtime[1]) / "harness_core/compact.py")
            ),
        ):
            installed = cli_compact.entry(
                event, root, cli_compact.DEFAULTS, home / ".claude/projects"
            )
        assert review_hooks.bind(spec, runtime) == installed


def test_remove_refuses_replaced_checkpoint_directory(home: Path) -> None:
    assert harness_cli.main(["compact", "add"]) == 0
    state = paths.resolve().state / "compact"
    settings = home / ".claude/settings.json"
    before = settings.read_bytes()
    target = home / "foreign"
    target.mkdir()
    (target / "keep").write_text("protected")
    (state / "sessions").symlink_to(target)
    assert harness_cli.main(["compact", "remove"]) == 3
    assert settings.read_bytes() == before
    assert (target / "keep").read_text() == "protected"


# --- what a person has approved ------------------------------------------------------------------------------------------

SOMEBODY = {
    "SessionStart": 3,
    "PostToolUse": 2,
    "Stop": 1,
    "SessionEnd": 1,
    "UserPromptSubmit": 1,
}
"""How many entries of other programs stand there for each event."""


def _nothing(*_: object) -> dict[str, Any]:
    return {"hooks": []}


def _five(_: str) -> int:
    return 5


class Codex:
    """What Codex says of the entries in its file. A person has approved each of them, unless a test says something else."""

    def __init__(self, file: Path) -> None:
        self.file, self.asked = file, 0
        self.trust: dict[str, str] = {}
        self.off: set[str] = set()
        self.said: dict[str, Any] | Exception = {}

    def __call__(self, home: Path, **_: object) -> dict[str, Any]:
        self.asked += 1
        if isinstance(self.said, Exception):
            raise self.said
        raw = json.loads(self.file.read_text())["hooks"]
        commands = [h["command"] for gs in raw.values() for g in gs for h in g["hooks"]]
        rows = [
            {
                "command": command,
                "enabled": name not in self.off,
                "trustStatus": self.trust.get(name, "trusted"),
            }
            for command in commands
            for name in [command.split("\n")[0].removeprefix("# agent-harness-")]
        ]
        return {"hooks": rows, **self.said}


@pytest.fixture
def says(home: Path) -> Codex:
    return Codex(home / ".codex/hooks.json")


@pytest.fixture
def approved(home: Path, monkeypatch: pytest.MonkeyPatch, says: Codex) -> Path:
    """The entries of Codex as an earlier version has written them, between those of others. A person has approved each."""
    file = home / ".codex/hooks.json"
    file.parent.mkdir()
    others = {
        event: [
            {
                "hooks": [
                    {"type": "command", "command": f"other {event} {n}", "timeout": 5}
                ]
            }
            for n in range(number)
        ]
        for event, number in SOMEBODY.items()
    }
    file.write_text(json.dumps({"hooks": others}, indent=2))
    with monkeypatch.context() as earlier:
        earlier.setattr(review_hooks, "limit", _five)
        earlier.setattr(waiting, "CODEX_EVENTS", ())
        earlier.setattr(codex, "listing", _nothing)
        for family in (["radar", "hooks"], ["scale"]):
            harness_cli.main([*family, "add", "--agent", "codex"])
    assert file.read_text().count("agent-harness-") >= 6
    assert "agent-harness-waiting" not in file.read_text()
    monkeypatch.setattr(codex, "listing", says)
    return file


def _repair(
    capsys: pytest.CaptureFixture[str], *flags: str
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    capsys.readouterr()
    with patch.object(onboarding, "inspect", return_value=onboarding.Inspection()):
        harness_cli.main(["doctor", "--json", *flags])
    said = json.loads(capsys.readouterr().out)
    return {check["code"]: check for check in said["checks"]}, said["changes"]


def test_no_repair_rewrites_what_a_person_has_approved(
    home: Path, approved: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A day that happened: the next version gave the start of a session more time, and brought the waiting messages. The
    repair wrote both, and Codex would have asked again, or left out what was approved already."""
    claude = home / ".claude/settings.json"
    with patch.object(review_hooks, "limit", return_value=5):
        assert harness_cli.main(["scale", "add", "--agent", "claude"]) == 0
    before = approved.read_bytes(), approved.stat().st_ino
    rows, changes = _repair(capsys, "--fix")
    assert (approved.read_bytes(), approved.stat().st_ino) == before
    assert not any("Codex" in change for change in changes)
    # It goes on with the rest: nobody has to approve anything in Claude Code.
    assert any("Claude Code scale" in change for change in changes), changes
    assert '"timeout":15' in claude.read_text()
    scale, radar = (rows[f"hooks.{x}.codex.runtime"] for x in ("scale", "radar"))
    for row, family in ((scale, "scale"), (radar, "radar hooks")):
        assert (row["state"], row["note"]) == ("you", True)
        assert row["message"].endswith(
            "SessionStart may take 5 seconds instead of 15. Codex ends SessionStart after 5 seconds, and hears nothing of it "
            "if that is too short."
        )
        assert f"{family} add --agent codex, then approve" in row["next"]
    missing = rows["hooks.waiting.codex.runtime"]
    assert missing["message"] == (
        "Codex waiting is not set up: AfterStep, PostToolUse. Without them Codex doesn't hear what the owner has said and which "
        "messages wait for it while it works, or why a message that it has sent waits."
    )
    assert "radar hooks add --agent codex" in missing["next"] and missing["note"]
    # The same without --fix, and the command that is named does change them.
    assert _repair(capsys)[0]["hooks.scale.codex.runtime"] == scale
    # Nobody has to do anything at once, but it is no matter of taste either.
    assert onboarding.line(probes.Check(**missing)).startswith("[you] (waits for a person) Codex waiting")  # fmt: skip
    with patch.object(codex, "listing", return_value={"hooks": []}):
        harness_cli.main(["scale", "add", "--agent", "codex"])
    assert approved.read_bytes() != before[0]
    assert _repair(capsys)[0]["hooks.scale.codex.runtime"]["state"] == "ok"
    # Somebody puts the approved file back. That holds as well, and the command works again.
    approved.write_bytes(before[0])
    assert not _repair(capsys, "--fix")[1] and approved.read_bytes() == before[0]
    with patch.object(codex, "listing", return_value={"hooks": []}):
        harness_cli.main(["scale", "add", "--agent", "codex"])
    assert _repair(capsys)[0]["hooks.scale.codex.runtime"]["state"] == "ok"


@pytest.mark.parametrize(
    ("day", "said", "optional"),
    [
        ("a person has changed one", "edited, duplicated or ownership unverified", False),
        ("the version that it starts is gone", "UserPromptSubmit, PostToolUse, SessionStart no longer starts.", False),
        ("the version has lost this one module", "UserPromptSubmit, PostToolUse, SessionStart no longer starts.", False),
        ("the version has a folder for its Python", "UserPromptSubmit, PostToolUse, SessionStart no longer starts.", False),
        ("another version, and the old one is there", "SessionStart may take 5 seconds instead of 15 and starts another command", True),
        ("another version, and nobody has told", "SessionStart starts another version than the installed one, so Codex hears nothing of what is new since.", True),
        ("somebody has taken one out", "SessionStart is not there. Without its entry SessionStart never runs.", False),
        ("half of the file is written", "edited, duplicated or ownership unverified", False),
        ("no release is installed", "launcher_missing", False),
        ("only entries of others", "", False),
        ("Codex is not installed", "", False),
    ],
)  # fmt: skip
def test_the_days_on_which_a_repair_leaves_the_file_of_codex(
    home: Path,
    approved: Path,
    capsys: pytest.CaptureFixture[str],
    hook_install: Callable[[Path, str], Path],
    day: str,
    said: str,
    optional: bool,
) -> None:
    raw = json.loads(approved.read_text())
    if day == "a person has changed one":
        text = approved.read_text()
        at = text.index("agent-harness-scale-v1-SessionStart")
        approved.write_text(
            text[:at] + text[at:].replace('"timeout":5', '"timeout":60', 1)
        )
    elif day.startswith(("the version", "another version")):
        hook_install(home, "second")
        python = home / "first/bin/python"
        if day.endswith("is gone"):
            shutil.rmtree(home / "first")
        elif day.endswith("module"):
            next((home / "first").rglob("harness_core/scale.py")).unlink()
        elif day.endswith("its Python"):
            python.unlink()
            python.mkdir()
    elif day.startswith("half"):
        approved.write_bytes(approved.read_bytes()[:-20])
    elif day == "no release is installed":
        (home / ".local/bin/harness").unlink()
    elif day == "somebody has taken one out":
        # Without entries of others there, nothing says that one of ours has ever been there.
        raw["hooks"].pop("SessionStart")
        approved.write_text(json.dumps(raw))
    elif day == "only entries of others":
        raw["hooks"] = {
            event: [g for g in groups if "agent-harness" not in json.dumps(g)]
            for event, groups in raw["hooks"].items()
        }
        approved.write_text(json.dumps(raw))
    elif day == "Codex is not installed":
        approved.parent.rename(home / "gone")
    file = approved if approved.exists() else home / "gone/hooks.json"
    before = file.read_bytes(), file.stat().st_ino
    rows, changes = _repair(capsys, "--fix")
    assert (file.read_bytes(), file.stat().st_ino) == before and not changes
    assert approved.parent.exists() == (day != "Codex is not installed")
    row = rows.get("hooks.scale.codex.runtime")
    assert (row is not None) == bool(said), rows
    if row:
        assert said in row["message"] and row["note"] == optional
        assert row["state"] == ("unknown" if "launcher" in said else "you")


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize(
    ("command", "position", "family", "event"),
    [
        (["scale"], 1, "scale", "SessionStart"),
        (["radar", "hooks"], 1, "radar", "SessionStart"),
        (["radar", "hooks"], 2, "waiting", "AfterStep"),
        (["radar", "hooks"], 3, "waiting", "PostToolUse"),
    ],
)
def test_a_change_that_was_cut_off_is_said_and_the_command_that_is_named_finishes_it(
    home: Path,
    approved: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    position: int,
    family: str,
    event: str,
    after: bool,
) -> None:
    """Until then no other entry of ours can be changed in that file. So it is never something that can wait."""
    monkeypatch.setattr(codex, "listing", _nothing)
    move, moves = swap.move_at, 0

    def stop(src: int, name: str, dst: int, target: str, **kwargs: Any) -> None:
        nonlocal moves
        if approved.name in (name, target):
            moves += 1
            if moves == position:
                if after:
                    move(src, name, dst, target, **kwargs)
                raise RuntimeError("cut off")
        move(src, name, dst, target, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(swap, "move_at", stop)
        assert harness_cli.main([*command, "add", "--agent", "codex"]) != 0
    assert moves == position and staging(approved).is_dir()
    before = approved.read_bytes()
    rows, changes = _repair(capsys, "--fix")
    assert approved.read_bytes() == before and staging(approved).is_dir()
    assert not changes
    row = rows[f"hooks.{family}.codex.runtime"]
    assert (row["state"], row["note"]) == ("you", False)
    assert f"{event} " in row["message"] and "works as before" not in row["message"]
    assert "A change was cut off" in row["message"] and "To finish them" in row["next"]
    argv = row["next"].partition('harness" ')[2].partition(",")[0].split()
    # Codex has not been asked about the new ones, so the command ends with its question.
    assert harness_cli.main(argv) == 3 and not staging(approved).exists()
    monkeypatch.setattr(codex, "listing", Codex(approved))
    row = _repair(capsys)[0][f"hooks.{family}.codex.runtime"]
    assert row["state"] == "ok", row


def test_waiting_entries_without_the_radar_are_looked_at_as_well(
    home: Path,
    approved: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hook_install: Callable[[Path, str], Path],
) -> None:
    """Somebody takes out the entries of the radar by hand, and the version goes that the others start."""
    with monkeypatch.context() as asked:
        asked.setattr(codex, "listing", _nothing)
        harness_cli.main(["radar", "hooks", "add", "--agent", "codex"])
    raw = json.loads(approved.read_text())
    raw["hooks"] = {
        # An empty one in its place: Codex knows each entry by its position.
        event: [
            {"hooks": []} if "agent-harness-radar" in json.dumps(g) else g
            for g in groups
        ]
        for event, groups in raw["hooks"].items()
    }
    approved.write_text(json.dumps(raw, separators=(",", ":")))
    hook_install(home, "second")
    shutil.rmtree(home / "first")
    rows, changes = _repair(capsys, "--fix")
    assert "hooks.radar.codex.runtime" not in rows and not changes
    row = rows["hooks.waiting.codex.runtime"]
    assert "AfterStep, PostToolUse no longer starts." in row["message"]
    assert not row["note"]
    # One that stands under another event than it should is not a family that was never set up.
    hooks = json.loads(approved.read_text())["hooks"]
    ours = [g for groups in hooks.values() for g in groups if "agent-harness-waiting" in json.dumps(g)]  # fmt: skip
    approved.write_text(json.dumps({"hooks": {"Stop": ours[:1]}}))
    row = _repair(capsys, "--fix")[0]["hooks.waiting.codex.runtime"]
    assert "unexpected registration location" in row["message"] and not row["note"]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"timeout": None}, "SessionStart has no time limit."),
        ({"timeout": 5}, "SessionStart may take 5 seconds instead of 15."),
        ({"statusMessage": "Other words"}, "SessionStart shows other words."),
    ],
)
def test_each_way_in_which_an_entry_differs_has_its_words(
    home: Path,
    approved: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    said: str,
) -> None:
    """The entries of an earlier version, which wrote them in another way."""
    now = review_hooks.entry

    def earlier(feature: Any, event: str, *rest: Any) -> settings.Registration:
        spec = now(feature, event, *rest)
        if event == "SessionStart":
            handler: dict[str, Any] = spec.entry["hooks"][0]
            handler.update(change)
            if handler["timeout"] is None:
                del handler["timeout"]
        return spec

    with monkeypatch.context() as patched:
        patched.setattr(codex, "listing", _nothing)
        patched.setattr(review_hooks, "entry", earlier)
        harness_cli.main(["radar", "hooks", "add", "--agent", "codex"])
    row = _repair(capsys)[0]["hooks.radar.codex.runtime"]
    assert f"would write: {said}" in row["message"]
    assert ("Codex ends SessionStart after 5" in row["message"]) == ("5 seconds" in said)  # fmt: skip
    assert row["note"]


@pytest.fixture
def current(home: Path, approved: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """All entries as this version writes them, in the file of Codex."""
    with monkeypatch.context() as patched:
        patched.setattr(codex, "listing", _nothing)
        for family in (["radar", "hooks"], ["scale"]):
            harness_cli.main([*family, "add", "--agent", "codex"])
    return approved


STEP = "waiting-v1-AfterStep"


@pytest.mark.parametrize(
    ("day", "state", "said"),
    [
        ("all are approved", "ok", "Codex waiting 2 entries verified and approved in Codex."),
        ("nobody has approved it yet", "you", "Codex waiting is not approved in Codex yet: AfterStep. Without it Codex doesn't hear what the owner has said and which messages wait for it while it works."),
        ("a word of it has changed since", "you", "Codex waiting is not approved in Codex yet: AfterStep."),
        ("a person has switched it off", "ok", "A person has switched off AfterStep, and that stays so. Without it Codex doesn't hear what the owner has said"),
        ("Codex does not see it", "you", "Codex waiting is not approved in Codex yet: AfterStep, PostToolUse."),
        ("Codex runs no hooks at all", "you", "Codex waiting doesn't run: all hooks are switched off in Codex."),
        ("Codex does not answer", "unknown", "Codex didn't say whether they are approved."),
        ("Codex answers something else", "unknown", "Codex didn't say whether they are approved."),
        ("Codex is not there", "unknown", "Codex didn't say whether they are approved."),
    ],
)  # fmt: skip
def test_what_codex_does_not_run_is_said_with_what_it_misses(
    current: Path,
    says: Codex,
    capsys: pytest.CaptureFixture[str],
    day: str,
    state: str,
    said: str,
) -> None:
    """A day that happened: on four machines all entries stood in the file, doctor called them verified, and Codex ran none,
    because nobody had ever approved one."""
    if day.startswith("nobody"):
        says.trust[STEP] = "untrusted"
    elif day.startswith("a word"):
        says.trust[STEP] = "modified"
    elif day.startswith("a person"):
        says.off.add(STEP)
    elif "does not see" in day:
        says.said = {"hooks": []}
    elif "no hooks" in day:
        says.said = {"hooks": [], "disabled": True}
    elif "not answer" in day:
        says.said = TimeoutError()
    elif "something else" in day:
        says.said = {"hooks": None}
    elif "not there" in day:
        says.said = FileNotFoundError()
    before = current.read_bytes()
    rows, changes = _repair(capsys, "--fix")
    row = rows["hooks.waiting.codex.runtime"]
    assert said in row["message"], row
    # Nobody but a person can change it, so it never counts against whoever runs this.
    assert row["state"] == state and row["note"] == (state != "ok")
    assert current.read_bytes() == before and not changes
    # One question for all of them.
    assert says.asked == 1


def test_an_old_entry_that_nobody_approved_misses_all_of_it(
    approved: Path, says: Codex, capsys: pytest.CaptureFixture[str]
) -> None:
    says.trust["radar-v1-SessionStart"] = "untrusted"
    row = _repair(capsys)[0]["hooks.radar.codex.runtime"]
    assert "SessionStart is not approved in Codex either. Without it Codex doesn't hear what it should know when a session begins." in row["message"]  # fmt: skip


def test_an_entry_that_has_moved_is_named_and_the_commands_bring_it_back(
    approved: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A day that happened: somebody took out an entry of their own before ours, and doctor said "disabled or moved". So
    a lead went to look for a person who had switched it off."""
    raw = json.loads(approved.read_text())
    others = {k: [g for g in gs if "agent-harness" not in json.dumps(g)] for k, gs in raw["hooks"].items()}  # fmt: skip
    del raw["hooks"]["SessionStart"][0], others["SessionStart"][0]
    approved.write_text(json.dumps(raw))
    row = _repair(capsys, "--fix")[0]["hooks.radar.codex.runtime"]
    assert "stands at another place than the harness has noted: SessionStart." in row["message"]  # fmt: skip
    assert (row["state"], row["note"]) == ("you", False) and "disabled" not in row["message"]  # fmt: skip
    monkeypatch.setattr(codex, "listing", _nothing)
    ways = [part.partition('" ')[2].partition(",")[0].split() for part in row["next"].split("$HOME")[1:]]  # fmt: skip
    assert [way[2] for way in ways] == ["remove", "add"]
    for way in ways:
        harness_cli.main(way)
    monkeypatch.setattr(codex, "listing", Codex(approved))
    rows = _repair(capsys)[0]
    assert rows["hooks.radar.codex.runtime"]["state"] == "ok"
    now = json.loads(approved.read_text())["hooks"]
    for event, groups in others.items():
        assert now[event][: len(groups)] == groups


def test_a_repair_does_not_write_over_what_somebody_writes_at_that_moment(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where nobody has to approve anything it repairs. Then the change of the other one stays."""
    assert harness_cli.main(["scale", "add", "--agent", "claude"]) == 0
    (home / "first").rename(home / "older")
    activate(home, "second")
    file = home / ".claude/settings.json"
    save = settings.Change.save

    def late(change: settings.Change) -> None:
        file.write_text(file.read_text().replace("{", '{"theirs":1,', 1))
        monkeypatch.setattr(settings.Change, "save", save)
        save(change)

    monkeypatch.setattr(settings.Change, "save", late)
    rows, _ = _repair(capsys, "--fix")
    assert json.loads(file.read_text())["theirs"] == 1
    assert rows["hooks.scale.claude.runtime"]["state"] == "you"
    # The next one finds it as it is and repairs it.
    rows, changes = _repair(capsys, "--fix")
    assert rows["hooks.scale.claude.runtime"]["state"] == "ok" and changes
    assert json.loads(file.read_text())["theirs"] == 1
