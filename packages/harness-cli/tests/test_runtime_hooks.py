"""The active wheel runtime owns registrations, independently of the caller."""

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_cli import always, onboarding, probes, review_hooks
from harness_cli import listener as asks
from harness_core import installation, listener, listener_service, paths, waiting
from harness_core.errors import HarnessError
from harness_core.guard import codex, settings
from harness_core.guard.publish import publish_bytes, staging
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


@pytest.mark.parametrize("damage", ["interpreter"])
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
    # The radar, and what belongs where it is: the waiting messages, and the end of a turn.
    assert not changes and [check.state for check in checks] == ["fix"] * 3
    assert all(check.next.endswith("doctor --fix") for check in checks)
    checks, changes = review_hooks.inspect_runtime_hooks(config, repair=True)
    assert len(changes) == 3 and [check.state for check in checks] == ["ok"] * 3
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
        "Codex waiting is not set up: PostToolUse. So Codex doesn't hear why a message that it has sent waits."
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


@pytest.mark.parametrize("upgrade", [False, True])
def test_codex_listener_keeps_send_approval_and_matches_each_call_once(
    home: Path, says: Codex, upgrade: bool
) -> None:
    from dataclasses import replace

    from harness_cli import hooks

    config = paths.resolve()
    path = home / ".codex/hooks.json"
    path.parent.mkdir(exist_ok=True)
    here = hooks.Destination("codex", path, "Codex")
    state = config.ensure_state_dir(config.state / "listener")
    (state / "address.json").write_text(
        json.dumps(listener.Address(20001, "0" * 48)._asdict())
    )
    event = "PreToolUse"
    group = asks.small("codex", event, config.state)
    old = replace(group, entry=group.entry | {"matcher": listener.SEND_ONLY})
    if upgrade:
        config.ensure_state_dir(state / event)
        settings.plan(path, state / event, registration=old).save()
    assert asks.enter(config, here) == ""
    previous = path.read_bytes()
    assert asks.enter(config, here) == "" and path.read_bytes() == previous
    groups = json.loads(previous)["hooks"][event]
    assert len(groups) == 1 + upgrade
    if upgrade:
        assert groups[0] == old.entry
    for tool in (
        "t3_thread_launch",
        "delegate_task",
        "t3_thread_send",
        "t3_thread_send_attachments",
        "create_threads",
        "tool_call",
        "tool_call_extra",
    ):
        for prefix in ("mcp__t3-code__", "mcp__t3_code__"):
            assert sum(
                bool(re.fullmatch(g["matcher"], prefix + tool)) for g in groups
            ) == (tool != "tool_call_extra")


def _put(config: paths.HarnessPaths) -> list[str]:
    """What an installation enters, with a listener that answers. Nothing is started."""
    config.ensure_state_dir(config.state / "listener")
    at = json.dumps(listener.Address(20_001, "0" * 48)._asdict())
    (config.state / "listener/address.json").write_text(at)
    said = [*always._hooks(config)]  # pyright: ignore[reportPrivateUsage]
    homes = review_hooks.active_homes(config)
    return said + [why for home in homes if (why := asks.enter(config, home))]


_GUARD = "import sys; sys.path.append(sys.argv[1]); from guard.hook import run; run()"


def _with_guards(config: paths.HarnessPaths, claude: Path, antigravity: Path) -> None:
    """Two guards as they were entered. Their words are in the settings of machines that nobody can reach now, and without an
    answer the second one prints a refusal at each step."""
    library = str(Path(settings.__file__).resolve().parents[1])
    git = ["-I", "-S", "-B", "-c", _GUARD, library, "state"]
    ticket = ["-IB", "-m", "harness_guardd.ticket_gate", "x.json", "0"]
    team = ["-IB", "-m", "harness_guardd.team_gate", "--dispatch"]
    for argv, says in (
        (git, b""),
        ([*ticket, "claude", "PreToolUse"], b""),
        ([*ticket, "codex", "SessionStart"], b""),
        ([*ticket, "antigravity", "PreToolUse"], b"{}\n"),
        ([*team, "claude", "PreToolUse"], b""),
        ([*team, "antigravity", "PreToolUse"], b"{}\n"),
    ):
        asked = subprocess.run([sys.executable, *argv], input=b"git add -A", capture_output=True, timeout=20)  # fmt: skip
        assert (asked.returncode, asked.stdout, asked.stderr) == (0, says, b"")
    mark = f"agent-harness-ticket-v1-{'a' * 64}-PreToolUse"
    receipts = f"ticket-gates/{'a' * 64}/receipts/PreToolUse"
    for file, folder, name, container in (
        (claude, "guard", "agent-harness-guard-v1", "hooks"),
        (claude, receipts, mark, "hooks"),
        (antigravity, receipts, mark, mark),
    ):
        entry = {"type": "command", "command": f"# {name}\n…", "timeout": 5}
        group = {"matcher": "^Bash$", "hooks": [entry]}
        was = settings.Registration("PreToolUse", (name,), group, container)
        state = config.ensure_state_dir(config.state / folder)
        settings.plan(file, state, registration=was).save()


def test_session_hooks_replace_older_commands_only_in_managed_profiles(
    home: Path,
) -> None:
    config = paths.resolve()
    profile = home / ".t3/userdata/providers/antigravity/one/config/hooks.json"
    standalone = home / ".gemini/config/hooks.json"
    for path in (standalone, profile):
        path.parent.mkdir(parents=True)
    standalone.write_text("{}")
    for agent in ("claude", "antigravity"):
        for command in (["radar", "hooks"], ["scale"]):
            assert harness_cli.main([*command, "add", "--agent", agent]) == 0
    assert harness_cli.main(["compact", "add"]) == 0
    claude = home / ".claude/settings.json"
    assert "agent-harness-compact-" in claude.read_text()
    assert "agent-harness-radar-" in profile.read_text()
    _with_guards(config, claude, profile)
    before = [json.loads(one.read_text()) for one in (claude, profile)]
    assert _put(config) == []
    # No installation takes out what is left of a guard, or moves it. The doctor names the file.
    after = [json.loads(one.read_text()) for one in (claude, profile)]
    assert after[0]["hooks"]["PreToolUse"][:2] == before[0]["hooks"]["PreToolUse"]
    (left,) = [name for name in before[1] if "-ticket-v1-" in name]
    assert after[1][left] == before[1][left]
    checks, _ = review_hooks.inspect_runtime_hooks(config)
    named = {one.code: one.message for one in checks if ".guard." in one.code}
    assert [*named] == ["hooks.guard.claude", "hooks.guard.antigravity"]
    assert str(claude) in named["hooks.guard.claude"]
    for path in (profile, claude):
        content = path.read_text()
        for old in ("compact", "scale", "radar", "handed"):
            assert f"agent-harness-{old}-" not in content
    entries = json.loads(profile.read_text())
    for event, limit in listener.ASKS["antigravity"].items():
        (group,) = entries[f"{listener.MARK}-{event}"][event]
        if limit.tools:
            assert group["matcher"] == limit.tools
            (group,) = group["hooks"]
        assert group["command"].endswith(f" antigravity {event}")
        assert group["timeout"] == limit.waits
    there = profile.read_bytes(), claude.read_bytes()
    assert harness_cli.main(["compact", "add", "--soft", "210000"]) == 0
    assert (
        json.loads((config.state / "compact/config.json").read_text())["soft"] == 210000
    )
    assert _put(config) == []
    assert (profile.read_bytes(), claude.read_bytes()) == there
    assert standalone.read_text() == "{}"


def test_all_of_it_is_on_and_what_a_person_has_approved_stays_where_it_is(
    home: Path, approved: Path, says: Codex
) -> None:
    """Codex knows an entry by its place and its words. So what is new comes after all that is there, and what was there before goes
    only once a person has approved the new ones."""
    config, claude = paths.resolve(), home / ".claude/settings.json"
    before = json.loads(approved.read_text())["hooks"]
    new = [f"listener-v1-{event}" for event in listener.ASKS["codex"]]
    says.trust = dict.fromkeys(new, "untrusted")
    assert _put(config) == []
    after = json.loads(approved.read_text())["hooks"]
    assert {event: after[event][: len(groups)] for event, groups in before.items()} == before  # fmt: skip
    text = approved.read_text()
    assert all(f"agent-harness-{one}\\nexec" in text for one in new)
    assert text.count("agent-harness-waiting-") == 1
    # No version and no place of one stands in what a person approves.
    ours = [one for groups in after.values() for one in groups if "listener-v1" in str(one)]  # fmt: skip
    assert len(ours) == len(new) and str(home / "first") not in str(ours)
    words = claude.read_text()
    assert all(
        f'"{event}"' in words for event in (*listener.LIMITS, *listener.ASKS["claude"])
    )
    assert words.count("agent-harness-waiting-") == 1
    for feature in ("radar", "scale", "compact"):
        assert f"agent-harness-{feature}-" not in words
    there = approved.read_bytes(), claude.read_bytes()
    assert _put(config) == []
    assert (approved.read_bytes(), claude.read_bytes()) == there
    # One is still missing, so all that was there before goes on.
    says.trust = {new[0]: "untrusted"}
    assert _put(config) == [] and approved.read_bytes() == there[0]
    with (
        patch.object(review_hooks, "runs_from_installed", return_value=True),
        patch.object(listener_service, "up", return_value=True),
    ):
        says.asked.clear()
        checks, _ = review_hooks.inspect_runtime_hooks(config)
        pending = next(
            one for one in checks if one.code == "hooks.listener.codex.entries"
        )
        assert (
            pending.state == "you" and pending.note and "PostToolUse" in pending.message
        )
        assert len(says.asked) == 1
    says.trust = {}
    says.off.add(new[1])
    assert _put(config) == [] and approved.read_bytes() == there[0]
    says.off.clear()
    says.unseen.add(new[2])
    assert _put(config) == [] and approved.read_bytes() == there[0]
    says.unseen.clear()
    # Now they are approved. The old ones leave an empty place, so that no other moves.
    assert _put(config) == []
    now = json.loads(approved.read_text())["hooks"]
    for event, groups in after.items():
        old = [n for n, one in enumerate(groups) if any(f"agent-harness-{x}-" in str(one) for x in ("radar", "scale"))]  # fmt: skip
        assert [one for n, one in enumerate(now[event]) if n not in old] == [one for n, one in enumerate(groups) if n not in old]  # fmt: skip
        assert not [now[event][n] for n in old if now[event][n] != settings.EMPTY]
    there = approved.read_bytes(), claude.read_bytes()
    assert _put(config) == []
    assert (approved.read_bytes(), claude.read_bytes()) == there
    # The commands from before bring no second way back, and none of them says that something is missing.
    asks_us = [[*one, who] for one in (["scale"], ["handed", "hooks"]) for who in ("claude", "codex")]  # fmt: skip
    for *command, who in (*asks_us, ["radar", "hooks", "claude"], ["compact", "claude"]):  # fmt: skip
        for action in ("add", "status"):
            assert harness_cli.main([*command, action, "--agent", who]) == 0
    assert approved.read_bytes() == there[0]
    assert claude.read_bytes() == there[1]
    # Settings that were copied from another machine have no record here, or an old one. They are the same entries.
    for old in (config.state / "listener").glob("*/registration-*.json"):
        old.write_text(old.read_text().replace('"digest":"', '"digest":"0'))
    assert _put(config) == []
    assert (approved.read_bytes(), claude.read_bytes()) == there
    # A program that stands behind ours in two lists puts itself there again each time. So ours goes before it, and nothing moves
    # later. One that somebody has put there once keeps its place, and with it the approval.
    book = json.loads(approved.read_text())["hooks"]
    for event in ("SessionStart", "PostToolUse"):
        book[event].append({"hooks": [{"type": "command", "command": f"python3 /x/clean.py {event}"}]})  # fmt: skip
    clean, theirs = ({"hooks": [{"type": "command", "command": one}]} for one in ("python3 /x/clean.py Stop", "sh /x/theirs.sh"))  # fmt: skip
    for others, place in (([theirs, clean], 1), ([clean, theirs], 2)):
        approved.write_text(json.dumps({"hooks": {**book, "Stop": others}}, indent=2))
        shutil.rmtree(config.state / "listener/Stop")
        assert _put(config) == []
        after = json.loads(approved.read_text())["hooks"]
        ours = after["Stop"].pop(place)
        assert after == {**book, "Stop": others} and "listener-v1-Stop" in str(ours)
    # Two that only share a last word, or a Python, are two programs. Nobody loses an approval because of that.
    for words in ("sh /x/{}.sh 2>/dev/null", "/usr/bin/python3 -m {} Stop", "{} || /bin/true"):  # fmt: skip
        book = {event: [one for one in groups if "agent-harness" in str(one)] for event, groups in book.items()}  # fmt: skip
        for event, name in (("SessionStart", "one"), ("PostToolUse", "two")):
            book[event].append({"hooks": [{"type": "command", "command": words.format(name)}]})  # fmt: skip
        theirs = {"hooks": [{"type": "command", "command": words.format("three")}]}
        approved.write_text(json.dumps({"hooks": {**book, "Stop": [theirs]}}))
        shutil.rmtree(config.state / "listener")
        assert _put(config) == []
        assert json.loads(approved.read_text())["hooks"]["Stop"][0] == theirs
    # When Claude sums up is the owner's choice, and one that somebody has made stays.
    assert json.loads(claude.read_text())["autoCompactWindow"] == 500_000
    claude.write_text(claude.read_text().replace("500000", "300000"))
    assert _put(config) == []
    assert json.loads(claude.read_text())["autoCompactWindow"] == 300_000
    # Whoever has switched off all hooks of an agent hears of no fault, and nothing changes there.
    off = json.dumps({"disableAllHooks": True, "autoCompactWindow": 1})
    kept, _ = claude.read_bytes(), claude.write_text(off)
    assert [*always._hooks(config)] == [] and claude.read_text() == off  # pyright: ignore[reportPrivateUsage]
    claude.write_bytes(kept)
    checks, _ = review_hooks.inspect_runtime_hooks(config)
    assert {one.state for one in checks if ".claude." in one.code} == {"ok"}
    # A checkout or a test is not the installed harness, and puts nothing anywhere.
    assert always.put(config) is None and not installation.finished(config).exists()


@pytest.mark.parametrize(
    "text", ["", " \n", "\ufeff{}", '{"a": 1}', '{\n  "a": [1, 2]\n}\n']
)
def test_one_value_is_written_once_and_a_cut_off_change_stops_nobody(
    home: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    file, state = home / ".claude/settings.json", home / "state"
    state.mkdir(0o700)
    file.write_text(text)
    file.chmod(0o600)

    def stop(*_: object, **__: object) -> None:
        raise RuntimeError("cut off")

    with monkeypatch.context() as patched, pytest.raises(RuntimeError):
        patched.setattr(swap, "move_at", stop)
        settings.fill_in(file, state, "window", 7)
    assert file.read_text() == text and staging(file).is_dir()
    assert settings.fill_in(file, state, "window", 7)
    said = json.loads(file.read_text("utf-8-sig"))
    assert said == {**json.loads(text.strip("\ufeff \n") or "{}"), "window": 7}
    assert not settings.fill_in(file, state, "window", 8)
    # Nothing of ours is left, neither beside the settings nor in our own folder.
    assert not staging(file).exists() and [*state.iterdir()] == []
    assert not [*file.parent.glob("registration-*")]


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize(
    ("command", "position", "family", "event"),
    [
        (["scale"], 1, "scale", "SessionStart"),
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


@pytest.fixture
def current(home: Path, approved: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """All entries as this version writes them, in the file of Codex."""
    with monkeypatch.context() as patched:
        patched.setattr(codex, "listing", _nothing)
        for family in (["radar", "hooks"], ["scale"]):
            harness_cli.main([*family, "add", "--agent", "codex"])
    return approved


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


# --- the end of a turn -----------------------------------------------------------------------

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


# --- the settings of somebody ----------------------------------------------------------------

_OURS = settings.Registration(
    "PreToolUse",
    ("example-mark",),
    {"hooks": [{"type": "command", "command": "# example-mark"}]},
)


@pytest.fixture
def state(home: Path) -> Path:
    paths.resolve().ensure_state_dir(folder := paths.resolve().state / "example")
    return folder


@pytest.mark.parametrize("name", [".claude/settings.json", ".codex/hooks.json"])
def test_a_neighbour_that_came_later_stays_as_it_is(
    home: Path, state: Path, name: str
) -> None:
    path = home / name
    path.parent.mkdir(exist_ok=True)
    settings.plan(path, state, registration=_OURS).save()
    neighbour = {"hooks": [{"type": "command", "command": "echo example"}]}
    root = json.loads(path.read_bytes())
    root["hooks"]["PreToolUse"].insert(0, neighbour)
    path.write_text(json.dumps(root))
    settings.plan(path, state, remove=True, registration=_OURS).save()
    assert json.loads(path.read_bytes())["hooks"]["PreToolUse"] == [neighbour]


@pytest.mark.parametrize("name", [".claude/settings.json", ".codex/hooks.json"])
@pytest.mark.parametrize("at", ["first", "exchange"])
def test_what_somebody_writes_while_ours_is_entered_stays(
    home: Path, state: Path, monkeypatch: pytest.MonkeyPatch, name: str, at: str
) -> None:
    path = home / name
    path.parent.mkdir(exist_ok=True)
    other = b'{"matcher":"Bash", "hooks":[{"type":"command","command":"echo example"}]}'
    original = b'{"hooks": {"PreToolUse":[\r\n ' + other + b" ]}}\r\n"
    second = b",\r\n  " + other.replace(b"example", b"second")
    edited = original.replace(b" ]", second + b" ]")
    path.write_bytes(original)
    change, move = settings.plan(path, state, registration=_OURS), swap.move_at

    def publish(*args: Any, **kwargs: Any) -> None:
        check = kwargs["recheck"]

        def recheck() -> None:
            if at == "first":
                path.write_bytes(edited)
            check()

        publish_bytes(*args, **{**kwargs, "recheck": recheck})

    def exchanging(*args: Any, **kwargs: Any) -> None:
        if at == "exchange" and args[3] == path.name and path.read_bytes() == original:
            path.write_bytes(edited)
        move(*args, **kwargs)

    with monkeypatch.context() as race:
        race.setattr(settings, "publish_bytes", publish)
        race.setattr(swap, "move_at", exchanging)
        with pytest.raises(HarnessError if at == "exchange" else ValueError):
            change.save()
    assert not staging(path).exists() and path.read_bytes() == edited
    for remove in (False, True):
        settings.plan(path, state, remove=remove, registration=_OURS).save()
        assert (b"example-mark" in path.read_bytes()) is not remove
    assert path.read_bytes() == edited and not [*state.iterdir()]


def test_why_nothing_is_written_there(home: Path, state: Path) -> None:
    path = home / ".claude/settings.json"

    def why() -> str:
        with pytest.raises((OSError, ValueError)) as said:
            settings.plan(path, state, registration=_OURS)
        return str(said.value)

    path.write_text("{")
    assert why()
    path.write_text("{}")
    path.chmod(0o444)
    assert "read-only" in why()
    path.chmod(0o600)
    (home / ".git").mkdir()
    assert "version control" in why()
    (home / ".git").rmdir()
    path.unlink()
    path.symlink_to(home / "example")
    assert "link" in why() and not (home / "example").exists()
    path.unlink()
    settings.plan(path, state, registration=_OURS).save()
    path.write_text(path.read_text().replace("example-mark", "example-mark more"))
    with pytest.raises(settings.Edited):
        settings.plan(path, state, remove=True, registration=_OURS)


# --- Codex is asked, and nothing of it stays -------------------------------------------------


@pytest.fixture
def program(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PATH", str(home))
    monkeypatch.chdir(home)
    (home / ".codex").mkdir()
    (home / "codex").touch(0o700)
    return home / "codex"


def test_codex_is_asked_without_a_network_and_ended_if_it_stays(
    home: Path, program: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals: list[int] = []
    killpg = os.killpg

    def record(pid: int, sig: int) -> None:
        killpg(pid, sig)
        signals.append(sig)

    monkeypatch.setattr(os, "killpg", record)
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import sys,json,signal,os
assert os.environ["GIT_ALLOW_PROTOCOL"] == ""
assert os.environ["GIT_NO_LAZY_FETCH"] == "1"
assert os.environ["GIT_TERMINAL_PROMPT"] == "0"
assert os.environ["GIT_OPTIONAL_LOCKS"] == "0"
for line in sys.stdin:
    call=json.loads(line)
    if "id" not in call:continue
    reply={"initialize":{},"hooks/list":{"data":[{"hooks":[]}]},"experimentalFeature/list":{"data":[{"name":"hooks","enabled":False}]}}[call["method"]]
    print(json.dumps({"id":call["id"],"result":reply}),flush=True)
with open("finished", "w") as f:
    f.write("eof")
signal.pause()
"""
    )
    assert codex.listing(home / ".codex")["disabled"]
    assert (home / "finished").read_text() == "eof"
    assert signals == [signal.SIGTERM]
    assert not (home / ".codex/hooks.json").exists()


def test_a_helper_that_codex_leaves_running_is_ended(home: Path, program: Path) -> None:
    # A launcher can exit cleanly while its helper closed all three pipes.
    # The helper inherits the file lock, so this also detects a still-live child.
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import fcntl, json, os, signal, subprocess, sys
f = open("held", "w")
fcntl.flock(f, fcntl.LOCK_EX)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
    pass_fds=(f.fileno(),), stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open("group", "w") as g:
    g.write(str(os.getpgrp()))
for line in sys.stdin:
    call = json.loads(line)
    if "id" not in call: continue
    result = {"data": [{"hooks": [{}]}]}
    print(json.dumps({"id": call["id"], "result": result}), flush=True)
"""
    )
    try:
        assert codex.listing(home / ".codex")["hooks"]
        end = time.monotonic() + 2
        with (home / "held").open() as marker:
            while True:
                try:
                    fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    assert time.monotonic() < end, "provider helper still running"
                    time.sleep(0.01)
    finally:
        if (home / "group").is_file():
            group = int((home / "group").read_text())
            assert group != os.getpgrp()
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass
