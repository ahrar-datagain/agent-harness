"""The active wheel runtime owns registrations, independently of the caller."""

import json
import os
import re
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
    # The radar, the waiting messages that come and go with it, and what a person switches on.
    assert not changes and [check.state for check in checks] == ["fix", "fix", "you"]
    assert all(check.next.endswith("doctor --fix") for check in checks[:2])
    checks, changes = review_hooks.inspect_runtime_hooks(config, repair=True)
    assert len(changes) == 2
    assert [check.state for check in checks] == ["ok", "ok", "you"] and checks[2].note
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
    """What Codex says of the entries in a file. A person has approved each of them, unless a test says something else."""

    def __init__(self) -> None:
        self.asked: list[Path] = []
        self.trust: dict[str, str] = {}
        self.off: set[str] = set()
        self.unseen: set[str] = set()
        self.said: dict[str, Any] | Exception = {}

    def __call__(self, home: Path, roots: list[Path], **_: object) -> list[Any]:
        self.asked.append(home)
        if isinstance(self.said, Exception):
            raise self.said
        rows: list[dict[str, Any]] = []
        for event, groups in json.loads((home / "hooks.json").read_text())["hooks"].items():  # fmt: skip
            place = "".join(f"_{x.lower()}" if x.isupper() else x for x in event)[1:]
            for n, group in enumerate(groups):
                for hook in group["hooks"]:
                    name = hook["command"].split("\n")[0].removeprefix("# agent-harness-")  # fmt: skip
                    row = {
                        "key": f"{home / 'hooks.json'}:{place}:{n}:0",
                        "command": hook["command"],
                        "enabled": name not in self.off,
                        "trustStatus": self.trust.get(name, "trusted"),
                    }
                    rows += [row] * (name not in self.unseen)
        return [{"hooks": rows, "warnings": ["clamping something"], **self.said}]


@pytest.fixture
def says(monkeypatch: pytest.MonkeyPatch) -> Codex:
    says = Codex()
    monkeypatch.setattr(codex, "listings", says)
    return says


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
        "Codex waiting is not set up: AfterStep, PostToolUse. So Codex doesn't hear what the owner says and which messages "
        "wait, while it works, or why a message that it has sent waits."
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
        ("somebody has taken one out", "SessionStart is not there. So Codex doesn't hear after a summary what it was told before.", False),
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
        (["handed", "hooks"], 1, "handed", "Stop"),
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
MISSED = (
    "So Codex doesn't hear what the owner says and which messages wait, while it works."
)


@pytest.mark.parametrize(
    ("day", "state", "said"),
    [
        ("all are approved", "ok", "Codex waiting has its 2 entries. All of them are approved in Codex."),
        ("nobody has approved it yet", "you", f"Codex waiting has its 2 entries. Not approved in Codex yet: AfterStep. {MISSED}"),
        ("a word of it has changed since", "you", "Not approved in Codex yet: AfterStep."),
        ("a person has switched it off", "ok", f"A person has switched off AfterStep in Codex, and that stays so. {MISSED}"),
        ("Codex runs no hooks at all", "you", "All hooks are switched off in Codex. So Codex doesn't hear what the owner says"),
        ("Codex does not answer", "unknown", "Codex didn't say whether they are approved."),
        ("Codex answers something else", "unknown", "Codex didn't say whether they are approved."),
        ("Codex has a new word for it", "unknown", "Codex didn't say whether they are approved."),
        ("Codex lists something else", "unknown", "Codex didn't say whether they are approved."),
        ("Codex lists nothing that is a list", "unknown", "Codex didn't say whether they are approved."),
        ("Codex names them in another way", "unknown", "Codex didn't say whether they are approved."),
        ("Codex says yes and not true", "unknown", "Codex didn't say whether they are approved."),
        ("Codex is not there", "unknown", "Codex didn't say whether they are approved."),
        ("Codex does not see it", "broken", f"Codex doesn't see AfterStep. {MISSED}"),
        ("Codex cannot read the file", "broken", "Codex can't read its file and runs none of them: invalid type. So Codex doesn't hear what the owner says"),
    ],
)  # fmt: skip
@pytest.mark.parametrize("version", ["this version", "an earlier version"])
def test_what_codex_does_not_run_is_said_with_what_it_misses(
    current: Path,
    says: Codex,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    day: str,
    state: str,
    said: str,
) -> None:
    """A day that happened: on four machines all entries stood in the file, doctor called them verified, and Codex ran none,
    because nobody had ever approved one. That one of them is older hides nothing about the others."""
    if day.startswith("nobody"):
        says.trust[STEP] = "untrusted"
    elif day.startswith("a word"):
        says.trust[STEP] = "modified"
    elif day.startswith("a person"):
        says.off.add(STEP)
    elif "does not see" in day:
        says.unseen.add(STEP)
    elif "no hooks" in day:
        says.said = {"hooks": [], "disabled": True}
    elif "not answer" in day:
        says.said = TimeoutError()
    elif "something else" in day:
        says.said = {"hooks": None if "answers" in day else ["x"]}
    elif "nothing that is" in day:
        says.said = {"hooks": {}}
    elif "in another way" in day or "says yes" in day:
        row = {"key": "stop", "enabled": True, "trustStatus": "trusted"}
        if "says yes" in day:
            row |= {"key": "/x/hooks.json:stop:0:0", "enabled": "yes"}
        says.said = {"hooks": [row]}
    elif "new word" in day:
        says.trust[STEP] = "attested"
    elif "not there" in day:
        says.said = FileNotFoundError()
    elif "cannot read" in day:
        warning = "failed to parse hooks config /x/hooks.json: invalid type"
        says.said = {"hooks": [], "warnings": [warning]}
    if version == "an earlier version":
        entry = review_hooks.entry

        def later(feature: Any, event: str, *rest: Any) -> settings.Registration:
            spec = entry(feature, event, *rest)
            if feature == "waiting" and event == "PostToolUse":
                spec.entry["hooks"][0]["timeout"] += 5
            return spec

        monkeypatch.setattr(review_hooks, "entry", later)
        said = said.replace("Codex waiting has its 2 entries. ", "")
        said = said.replace("All of them are approved in Codex.", "Codex ends PostToolUse after 5 seconds")  # fmt: skip
        state = "broken" if state == "broken" else "you"
    before = current.read_bytes()
    rows, changes = _repair(capsys, "--fix")
    row = rows["hooks.waiting.codex.runtime"]
    assert said in row["message"], row
    if version == "an earlier version":
        assert "PostToolUse may take 5 seconds instead of 10." in row["message"]
        # Only of an entry that runs is it known when Codex ends it.
        assert ("Codex ends" in row["message"]) == day.startswith(("all", "nobody", "a ", "Codex does not see"))  # fmt: skip
    # What a person alone can change never counts against whoever runs this. What is broken does.
    assert row["state"] == state.replace("broken", "you")
    assert row["note"] == (state not in ("ok", "broken"))
    assert current.read_bytes() == before and not changes
    # One question for all of them.
    assert len(says.asked) == 1


def test_each_entry_that_does_not_run_is_named_with_what_is_lost(
    approved: Path, says: Codex, capsys: pytest.CaptureFixture[str]
) -> None:
    says.trust |= {f"radar-v1-{x}": "untrusted" for x in ("PostToolUse", "SessionEnd")}
    said = _repair(capsys)[0]["hooks.radar.codex.runtime"]["message"]
    assert "Not approved in Codex yet: PostToolUse, SessionEnd. So Codex doesn't hear that somebody else changes the same file. What a session has claimed stays claimed after its end." in said  # fmt: skip
    assert said.endswith("Codex ends SessionStart after 5 seconds, and hears nothing of it if that is too short.")  # fmt: skip


def test_each_entry_in_codex_has_words_for_what_is_lost_without_it() -> None:
    """Whoever adds one says here what Codex doesn't hear without it. Doctor would say nothing about it."""
    for family in ("radar", "waiting", "scale"):
        for event in review_hooks.events_for(family, False, True):
            entry = (family, event)
            assert entry in review_hooks.UNHEARD or entry == review_hooks.ENDS, entry


def test_when_codex_ends_an_entry_is_said_only_of_one_that_it_runs(
    approved: Path, says: Codex, capsys: pytest.CaptureFixture[str]
) -> None:
    says.trust["radar-v1-SessionStart"] = "untrusted"
    said = _repair(capsys)[0]["hooks.radar.codex.runtime"]["message"]
    assert "SessionStart may take 5 seconds instead of 15." in said
    assert said.endswith(
        "Not approved in Codex yet: SessionStart. So Codex doesn't hear what it should know when a session begins."
    )


@pytest.mark.parametrize("version", ["this version", "an earlier version"])
def test_an_entry_that_has_moved_is_followed_and_no_other_one_moves(
    approved: Path,
    current: Path,
    says: Codex,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    """A day that happened: somebody took out an entry of their own before ours. Doctor said "disabled or moved", a lead went
    to look for who had switched it off, and no command of ours wrote there any more. Taking all of ours out first and
    writing them again would have moved those that had not moved, and Codex would have asked about them again."""
    raw = json.loads(current.read_text())
    del raw["hooks"]["SessionStart"][0]
    current.write_text(json.dumps(raw))
    if version == "this version":
        row = _repair(capsys)[0]["hooks.radar.codex.runtime"]
        assert row["state"] == "ok", row
    entry = review_hooks.entry

    def later(feature: Any, event: str, *rest: Any) -> settings.Registration:
        spec = entry(feature, event, *rest)
        if event == "SessionStart":
            spec.entry["hooks"][0]["timeout"] += version == "an earlier version"
        return spec

    monkeypatch.setattr(review_hooks, "entry", later)
    row = _repair(capsys)[0]["hooks.radar.codex.runtime"]
    assert "disabled" not in row["message"] and "moved" not in row["message"]
    assert ("may take 15 seconds instead of 16" in row["message"]) == (version != "this version")  # fmt: skip
    monkeypatch.setattr(codex, "listing", _nothing)
    harness_cli.main(["radar", "hooks", "add", "--agent", "codex"])
    assert _repair(capsys)[0]["hooks.radar.codex.runtime"]["state"] == "ok"
    now = json.loads(current.read_text())["hooks"]
    for event, groups in raw["hooks"].items():
        for n, group in enumerate(groups):
            changed = "agent-harness-radar-v1-SessionStart" in json.dumps(group)
            assert now[event][n] == group or changed and version != "this version"
        assert len(now[event]) == len(groups)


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


# --- the end of a turn, which a person switches on -----------------------------------------------------------------------

BEFORE = {
    "claude": """radar-PostToolUse radar-SessionEnd radar-SessionStart scale-PostToolUse scale-SessionStart
        scale-UserPromptSubmit waiting-PostToolBatch waiting-PostToolUse""",
    "codex": """radar-PostToolUse radar-SessionEnd radar-SessionStart scale-PostToolUse scale-SessionStart
        scale-UserPromptSubmit waiting-AfterStep waiting-PostToolUse""",
    "antigravity": """radar-PostToolUse radar-PreInvocation radar-SessionStart scale-PostToolUse scale-PreInvocation
        scale-SessionStart waiting-PostToolUse""",
}
"""What the version before this one registers. Written out, so that nobody adds to it by accident."""


@pytest.fixture
def everywhere(
    home: Path, monkeypatch: pytest.MonkeyPatch, says: Codex
) -> dict[str, Path]:
    """All three providers with the entries of the version before, beside one of somebody else."""
    profile = home / ".t3/userdata/providers/antigravity/one/config"
    profile.mkdir(parents=True)
    (home / ".codex").mkdir()
    files = {
        "claude": home / ".claude/settings.json",
        "codex": home / ".codex/hooks.json",
        "antigravity": profile / "hooks.json",
    }
    other = {"hooks": [{"type": "command", "command": "other Stop", "timeout": 5}]}
    for name in ("claude", "codex"):
        files[name].write_text(json.dumps({"hooks": {"Stop": [other]}}))
    monkeypatch.setattr(codex, "listing", _nothing)
    for family in (["radar", "hooks"], ["scale"]):
        for agent in files:
            harness_cli.main([*family, "add", "--agent", agent])
    return files


def _entries(file: Path) -> list[str]:
    found = re.findall(r"# agent-harness-(\w+)-v1-(\w+)", file.read_text())
    return sorted("-".join(one) for one in found)


def _handed(rows: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {code.split(".")[2]: row for code, row in rows.items() if code.startswith("hooks.handed.")}  # fmt: skip


def test_no_repair_switches_on_what_runs_at_the_end_of_every_turn(
    home: Path,
    everywhere: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    hook_install: Callable[[Path, str], Path],
) -> None:
    """Whoever updates runs `doctor --fix`, and that would have brought `Stop` to every agent on the machine at once."""
    assert {name: _entries(file) for name, file in everywhere.items()} == {
        name: sorted(text.split()) for name, text in BEFORE.items()
    }
    before = {name: (file.read_bytes(), file.stat().st_ino) for name, file in everywhere.items()}  # fmt: skip
    for flags in ([], ["--fix"], ["--fix"]):
        rows, changes = _repair(capsys, *flags)
        assert not changes
        for name, row in _handed(rows).items():
            assert (row["state"], row["note"]) == ("you", True)
            assert "handed is not switched on yet." in row["message"]
            assert f"handed hooks add --agent {name}" in row["next"]
            assert ("/hooks" in row["next"]) == (name == "codex")
            assert onboarding.line(probes.Check(**row)).startswith("[you] (waits for a person) ")  # fmt: skip
        assert _handed(rows).keys() == everywhere.keys()
        others = [row["state"] for code, row in rows.items() if code.startswith("hooks.") and "handed" not in code]  # fmt: skip
        assert {*others} == {"ok"}
        assert before == {name: (file.read_bytes(), file.stat().st_ino) for name, file in everywhere.items()}  # fmt: skip
    # The next version lies in another folder. A repair names that one in the entries that are there, and nothing else.
    hook_install(home, "second")
    _, changes = _repair(capsys, "--fix")
    assert changes and not any("handed" in change for change in changes)
    for name, file in everywhere.items():
        first = before[name][0].decode()
        new = first if name == "codex" else first.replace(f"{home}/first/", f"{home}/second/")  # fmt: skip
        assert file.read_text() == new, name


def test_it_costs_doctor_nothing_that_it_is_off(
    home: Path, everywhere: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Neither the exit code nor another message about what is really wrong."""
    with patch.object(onboarding, "inspect", return_value=onboarding.Inspection()):
        assert harness_cli.main(["doctor"]) == 0
    capsys.readouterr()
    next((home / "first").rglob("harness_core/handed.py")).unlink()
    rows = _handed(_repair(capsys)[0])
    assert all("not switched on yet" in row["message"] for row in rows.values()), rows
    # Where nobody has the radar, nobody hears of it at all.
    for agent in everywhere:
        for family in (["radar", "hooks"], ["scale"]):
            harness_cli.main([*family, "remove", "--agent", agent])
    assert not _handed(_repair(capsys)[0])


def test_only_its_own_command_switches_it_on_and_off(
    home: Path,
    everywhere: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    hook_install: Callable[[Path, str], Path],
) -> None:
    before = {name: json.loads(file.read_text()) for name, file in everywhere.items()}
    for name, file in everywhere.items():
        was = file.read_bytes()
        harness_cli.main(["handed", "hooks", "add", "--agent", name, "--dry-run"])
        harness_cli.main(["handed", "hooks", "show", "--agent", name])
        assert file.read_bytes() == was
        harness_cli.main(["handed", "hooks", "add", "--agent", name])
        new = {*_entries(file)} - {*BEFORE[name].split()}
        assert new == {"handed-Stop"} | ({"handed-StopFailure"} if name == "claude" else set())  # fmt: skip
        assert len(_entries(file)) == len(BEFORE[name].split()) + len(new)
    for name in ("claude", "codex"):
        # What somebody else has there stays first, and Codex goes by the place.
        there = json.loads(everywhere[name].read_text())["hooks"]["Stop"]
        assert there[0] == before[name]["hooks"]["Stop"][0] and len(there) == 2
    [ends] = json.loads(everywhere["antigravity"].read_text())["agent-harness-handed-v1-Stop"]["Stop"]  # fmt: skip
    assert ends["type"] == "command" and "matcher" not in ends, "it belongs to no tool"
    rows = _handed(_repair(capsys, "--fix")[0])
    assert {row["state"] for row in rows.values()} == {"ok"}, rows
    # From now on it is repaired like all others, and in Codex a person does that.
    hook_install(home, "second")
    rows, changes = _repair(capsys, "--fix")
    assert sum("handed" in change for change in changes) == 2
    assert _handed(rows)["codex"]["state"] == "you"
    assert "handed hooks add --agent codex" in _handed(rows)["codex"]["next"]
    # The radar takes away only its own.
    harness_cli.main(["radar", "hooks", "remove", "--agent", "claude"])
    assert {"handed-Stop", "handed-StopFailure"} < {*_entries(everywhere["claude"])}
    assert _handed(_repair(capsys)[0])["claude"]["state"] == "ok"
    harness_cli.main(["radar", "hooks", "add", "--agent", "claude"])
    for name in everywhere:
        harness_cli.main(["handed", "hooks", "remove", "--agent", name])
        assert _entries(everywhere[name]) == sorted(BEFORE[name].split())
    said = _handed(_repair(capsys)[0])
    assert all("not switched on yet" in row["message"] for row in said.values())


def test_codex_says_what_is_lost_until_a_person_has_approved_it(
    everywhere: dict[str, Path], says: Codex, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_cli.main(["handed", "hooks", "add", "--agent", "codex"])
    says.trust["handed-v1-Stop"] = "untrusted"
    row = _handed(_repair(capsys)[0])["codex"]
    assert row["state"] == "you" and row["note"]
    assert row["message"].endswith(
        "Not approved in Codex yet: Stop. Whoever began a thread hears ten minutes later that its turn has ended, and without "
        "its last words."
    )


class Cut:
    """The machine goes off at one of the moves of the file into its place, before it or after it."""

    def __init__(self, patch: pytest.MonkeyPatch, file: Path) -> None:
        self.patch, self.file = patch, file

    def at(self, position: int, after: bool, *argv: str) -> None:
        move, moves = swap.move_at, 0

        def stop(src: int, name: str, dst: int, target: str, **kwargs: Any) -> None:
            nonlocal moves
            if self.file.name in (name, target):
                moves += 1
                if moves == position:
                    if after:
                        move(src, name, dst, target, **kwargs)
                    raise RuntimeError("cut off")
            move(src, name, dst, target, **kwargs)

        with self.patch.context() as patched:
            patched.setattr(swap, "move_at", stop)
            assert harness_cli.main([*argv]) != 0
        assert moves == position


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize(
    ("name", "position"),
    [("claude", 1), ("claude", 2), ("codex", 1), ("antigravity", 1)],
)
def test_what_somebody_was_taking_out_does_not_come_back_with_a_repair(
    everywhere: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    position: int,
    after: bool,
) -> None:
    file = everywhere[name]
    harness_cli.main(["handed", "hooks", "add", "--agent", name])
    argv = ["handed", "hooks", "remove", "--agent", name]
    Cut(monkeypatch, file).at(position, after, *argv)
    was = file.read_bytes()
    _repair(capsys, "--fix")
    rows, changes = _repair(capsys, "--fix")
    assert file.read_bytes() == was and not changes
    row = _handed(rows)[name]
    assert (row["state"], row["note"]) == ("you", False)
    assert "taking it out was cut off" in row["message"]
    assert "no other entry of the harness can be changed there" in row["message"]
    assert row["next"].partition('harness" ')[2].startswith(" ".join(argv) + ".")
    # The command that is named finishes it.
    harness_cli.main(argv)
    assert _entries(file) == sorted(BEFORE[name].split())
    assert "not switched on yet" in _handed(_repair(capsys, "--fix")[0])[name]["message"]  # fmt: skip


def test_a_machine_that_goes_off_between_two_entries_leaves_the_choice_to_a_person(
    everywhere: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """One of the two is out, and nothing says whether the other one was to follow or the first one was to come."""
    file = everywhere["claude"]
    harness_cli.main(["handed", "hooks", "add", "--agent", "claude"])
    raw = json.loads(file.read_text())
    config = paths.resolve()
    root = config.state / "handed"
    spec = review_hooks.bind(review_hooks.entry("handed", "StopFailure", root, False), review_hooks.installed_runtime(config.home, "handed"))  # fmt: skip
    settings.plan(file, root / "StopFailure", remove=True, registration=spec).save()
    assert len(_entries(file)) == len(BEFORE["claude"].split()) + 1
    was = file.read_bytes()
    row = _handed(_repair(capsys, "--fix")[0])["claude"]
    assert file.read_bytes() == was
    assert (row["state"], row["note"]) == ("you", False)
    assert "a change was cut off. Not there: StopFailure." in row["message"]
    assert "add --agent claude, or remove instead of add to take it out" in row["next"]
    harness_cli.main(["handed", "hooks", "add", "--agent", "claude"])
    assert json.loads(file.read_text()) == raw


@pytest.mark.parametrize("after", [False, True])
def test_a_switch_that_was_cut_off_is_said_and_the_command_finishes_it(
    everywhere: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    after: bool,
) -> None:
    file = everywhere["claude"]
    argv = ["handed", "hooks", "add", "--agent", "claude"]
    Cut(monkeypatch, file).at(1, after, *argv)
    was = file.read_bytes()
    row = _handed(_repair(capsys, "--fix")[0])["claude"]
    assert file.read_bytes() == was
    assert row["state"] == "you" and not row["note"], row
    assert "a change was cut off" in row["message"]
    assert harness_cli.main(argv) == 0
    assert {"handed-Stop", "handed-StopFailure"} < {*_entries(file)}
    assert _handed(_repair(capsys, "--fix")[0])["claude"]["state"] == "ok"


# --- who is to get no value out of a card --------------------------------------------------------------------------------

CARD = "waiting-v1-PostToolUse"


def _never(text: str = "never = ['codex']") -> None:
    config = paths.resolve()
    config.ensure_config_dir(config.vault_toml.parent)
    config.vault_toml.write_text(text)
    config.vault_toml.chmod(0o600)


@pytest.mark.parametrize(
    ("day", "state", "said"),
    [
        ("all is well", "ok", "Codex gets no value out of a card that it opens."),
        ("not approved", "you", "nobody has approved the hook for it"),
        ("switched off", "you", "a person has switched off the hook for it"),
        ("all switched off", "you", "it runs no hooks at all"),
        ("not seen", "you", "it doesn't see the hook for it"),
        ("no answer", "unknown", "it didn't say whether the hook for it is approved"),
        ("from before the vault", "you", "an older one that doesn't run after each card"),
        ("an old version", "you", "one that doesn't know the vault yet"),
        ("edited", "you", "the hook for it was edited"),
        ("never set up", "you", "the hook for it is not set up"),
    ],
)  # fmt: skip
def test_who_is_to_get_no_value_and_can_read_a_card_is_named(
    home: Path,
    says: Codex,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    day: str,
    state: str,
    said: str,
) -> None:
    """The fixed rule is that Codex gets no password. A hook of the version before was approved and ran, not after a card."""
    file = home / ".codex/hooks.json"
    file.parent.mkdir()
    _never()
    with monkeypatch.context() as patched:
        patched.setattr(codex, "listing", _nothing)
        if day == "from before the vault":
            patched.setattr(waiting, "CARD", waiting.SENDS[0])
        if day != "never set up":
            harness_cli.main(["radar", "hooks", "add", "--agent", "codex"])
    if day == "not approved":
        says.trust[CARD] = "untrusted"
    elif day == "switched off":
        says.off.add(CARD)
    elif day == "all switched off":
        says.said = {"hooks": [], "disabled": True}
    elif day == "not seen":
        says.unseen.add(CARD)
    elif day == "no answer":
        says.said = TimeoutError()
    elif day == "an old version":
        next((home / "first/lib").glob("*/site-packages/harness_core/vault_take.py")).unlink()  # fmt: skip
    elif day == "edited":
        file.write_text(file.read_text().replace("request_secret", "request"))
    before = file.read_bytes() if file.exists() else b""
    row = _repair(capsys, "--fix")[0]["vault.never.codex"]
    assert row["state"] == state and said in row["message"], row
    # It counts, whoever has to put it right.
    assert not row["note"] and ("CAN READ" in row["message"]) == (state == "you")
    assert ("Type no password there" in row["next"]) == (state == "you")
    assert (file.read_bytes() if file.exists() else b"") == before
    assert len(says.asked) <= 1


@pytest.mark.parametrize("rules", ["take = []", "take = ['card']"])
def test_what_the_doctor_calls_well_takes_the_file_of_a_card_from_codex(
    home: Path,
    says: Codex,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    rules: str,
) -> None:
    """The entry that the doctor has looked at runs as Codex starts it: nothing around it says that it is Codex, or which
    thread it is. The settings of the machine can't be read either, and still nobody finds a password there afterwards."""
    (home / ".codex").mkdir()
    _never(f"never = ['codex']\n{rules}")
    with monkeypatch.context() as patched:
        patched.setattr(codex, "listing", _nothing)
        harness_cli.main(["radar", "hooks", "add", "--agent", "codex"])
    assert _repair(capsys)[0]["vault.never.codex"]["state"] == "ok"
    (paths.resolve().vault_toml.parent / "host.toml").write_text("not = [toml")
    card = home / ".t3/userdata/secrets/files/a1"
    card.parent.mkdir(parents=True)
    card.write_text("Kite-Invented-77")
    text = json.dumps({"status": "saved", "file": str(card)})
    payload = {
        "cwd": str(home),
        "tool_name": "mcp__t3_code__request_secret",
        "tool_input": {"label": "Mail key", "reason": "To send mail"},
        "tool_response": {"content": [{"type": "text", "text": text}]},
    }
    entries = json.loads((home / ".codex/hooks.json").read_text())["hooks"]
    commands = [one["hooks"][0]["command"] for one in entries["PostToolUse"]]
    done = subprocess.run(
        ["/bin/sh", "-c", next(one for one in commands if CARD in one)],
        input=json.dumps(payload),
        env={"HOME": str(home), "CODEX_HOME": str(home / ".codex"), "PATH": os.defpath},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert not card.exists()
    assert "codex is to get no value here" in done.stdout and not done.stderr
    assert "Kite" not in done.stdout


def test_only_who_is_named_in_never_is_asked_about(
    everywhere: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    def rows(text: str) -> dict[str, str]:
        _never(text)
        found = _repair(capsys)[0]
        return {code: row["state"] for code, row in found.items() if "vault" in code}

    assert rows("take = []") == {}
    names = [*{*everywhere} - {"antigravity"}, "antigravity.1"]
    all_ = {f"vault.never.{name}": "ok" for name in names}
    assert rows(f"never = {[*everywhere]}") == all_
    assert rows("never = 'codex'") == {"vault.never": "you"}
    settings_ = everywhere["claude"]
    raw = json.loads(settings_.read_text())
    settings_.write_text(json.dumps(raw | {"disableAllHooks": True}))
    assert rows("never = ['claude']") == {"vault.never.claude": "you"}
