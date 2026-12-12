"""Preview, register and inspect the two opt-in Git guards."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from harness_core import files, paths, terminal
from harness_core.errors import HarnessError
from harness_core.guard import codex, hook, launcher, settings
from harness_core.guard.decision import RULES, repository
from harness_core.rules.publish import staging

from .discovery import agent_home
from .probes import Check
from .probes import run as probe

TRUST = (
    "In codex with this CODEX_HOME, open /hooks, select PreToolUse and press Enter. "
    "Verify the agent-harness-guard command and path, then press t on that entry only. "
    "Press Esc twice and run harness guard status. Restart existing agent sessions."
)
AGENTS = (
    ("Claude Code", "CLAUDE_CONFIG_DIR", "settings.json", "claude"),
    ("Codex", "CODEX_HOME", "hooks.json", "codex"),
)
PROBLEMS = (
    subprocess.SubprocessError,
    OSError,
    HarnessError,
    ValueError,
    RecursionError,
    IndexError,
)


def _check_launcher(state: Path) -> bool:
    shell = launcher.command(state)
    if probe("/bin/sh", "-n", "-c", shell).status != 0:
        return False
    # Exercise the exact isolated import path. The probe never runs a Git operation.
    script = (
        launcher.START.removesuffix("run()")
        + "from guard.hook import deny,decide; assert decide('git commit -m x -- a','/') is None; print(deny('example'))"
    )
    result = probe(
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        script,
        str(Path(launcher.__file__).resolve().parents[1]),
        str(state),
        capture=True,
    )
    return result.status == 0 and result.output.strip() == hook.deny("example").encode()


def _preview(change: settings.Change) -> None:
    if change.before == change.after:
        print("  No settings change.")
        return
    print(
        f"  At byte {change.start}, remove {len(change.removed.encode())} bytes and insert {len(change.inserted.encode())} bytes."
    )
    if change.removed:
        print("  - " + change.removed)
    if change.inserted:
        print("  + " + change.inserted)
    if change.after is None:
        print("  Remove the empty file created by guard.")
    if change.inserted == settings.compact(settings.EMPTY):
        print("  Keep this empty group to preserve later Codex trust positions.")


def _visit(
    config: paths.HarnessPaths,
    state: Path,
    path: Path,
    binary: str,
    action: str,
    dry: bool,
) -> tuple[str, bool]:
    remove = action == "remove"
    if not os.path.lexists(path.parent):
        return "not set up", True
    change = settings.plan(path, state, remove=remove)
    pending = os.path.lexists(staging(path))
    preview = action in ("show", "add", "remove")
    if preview:
        _preview(change)
    if pending and (dry or action not in ("add", "remove")):
        return (
            f"interrupted write, check {staging(path).name} beside the settings file",
            False,
        )
    if remove:
        if not dry and (change.before != change.after or pending):
            change.save()
        return (
            "would remove" if dry else "removed"
        ) if change.status != "missing" else "already absent", True
    if change.status == "missing" and action in ("note", "status"):
        return "missing", False
    if change.disabled:
        return "disabled by disableAllHooks, review the Claude settings", False
    if not shutil.which(binary):
        return "program missing, install or open the agent first", False
    is_codex = binary == "codex"
    trust = codex.trust(change) if is_codex else ""
    if trust in ("unknown", "disabled", "duplicate"):
        return {
            "unknown": "couldn't check Codex hooks, retry guard status",
            "duplicate": "duplicate guard source, review /hooks before adding",
            "disabled": "disabled, check Codex features and /hooks",
        }[trust], False
    if action == "add" and not dry:
        if not _check_launcher(state):
            return "hook check failed, check the checkout and interpreter", False
        config.ensure_state_dir(state)
        if change.before != change.after or pending:
            change.save()
            change = settings.plan(path, state)
            if is_codex:
                trust = codex.trust(change)
        fault = state / "fault"
        if fault.is_dir():
            fault.rmdir()
    if change.status == "missing":
        return "would add", True
    if change.status == "outdated":
        return (
            "different checkout or version, review harness guard add --dry-run",
            preview,
        )
    if is_codex:
        if trust != "trusted":
            return f"registered, {trust}", False
        return "registered, enabled and trusted", True
    return "registered for sessions that load user settings", True


def _report(action: str, dry: bool = False) -> tuple[list[str], bool]:
    config = paths.resolve()
    state = config.state / "guard"
    lines: list[str] = []
    good = True
    for name, variable, filename, binary in AGENTS:
        try:
            path = agent_home(config.home, variable) / filename
            if action != "note":
                print(f"{name}  {path}")
            result, ok = _visit(config, state, path, binary, action, dry)
        except PROBLEMS:
            result = f"couldn't check or save {filename}. Check {variable}, permissions, links, JSON and edited guard entries"
            ok = False
        line = f"{name} {result}"
        lines.append(line)
        good &= ok
        if action != "note":
            print("  " + result)
            if binary == "codex" and action != "remove" and result != "not set up":
                print("  " + TRUST)
                if action in ("show", "add"):
                    print(
                        "  Codex can remember trust for an identical registration in the same slot."
                    )
            if binary == "codex" and action == "remove":
                print("  Codex keeps its own trust record.")
    if (state / "fault").exists():
        lines.append(
            "a guard failed open, check the checkout and run harness guard add"
        )
        if action != "note":
            print(lines[-1])
        good = False
    if action != "note":
        print("Antigravity is not covered.")
        if action == "status":
            try:
                repo = repository(Path.cwd())
            except OSError, subprocess.SubprocessError:
                print(
                    "Could not check repository exceptions. Check Git and the current folder."
                )
                return lines, good
            if repo:
                rules = hook.exceptions(state, repo[2])
                print("Allowed in this repository  " + (", ".join(rules) or "none"))
            else:
                print("No shared repository here.")
    return lines, good


def note() -> Check:
    try:
        lines, _ = _report("note")
        summary = ", ".join(lines)
    except PROBLEMS:
        summary = "couldn't check the agent settings"
    return Check(
        "agents",
        "agents.guard",
        "ok",
        f"Optional Git guard — {summary}. Use harness guard show before harness guard add.",
        note=True,
    )


def _allow(action: str, rule: str) -> int:
    reason = terminal.refusal()
    if reason:
        print(reason)
        return 3
    repo = repository(Path.cwd())
    if not repo:
        print("Open a shared checkout outside temporary folders.")
        return 3
    config = paths.resolve()
    state = config.state / "guard"
    print(f"{action} {rule} in {repo[0]} for agent shells in this repository.")
    if input("Type yes to confirm. ") != "yes":
        print("No changes.")
        return 3
    config.ensure_state_dir(state)
    target = hook.allowance(state, repo[2])
    with files.exclusive_lock(state / "exceptions.lock"):
        if repo != repository(Path.cwd()) or target != hook.allowance(state, repo[2]):
            raise ValueError
        rules = set(hook.exceptions(state, repo[2]))
        if action == "allow":
            rules.add(rule)
        else:
            rules.discard(rule)
        files.atomic_write(target, json.dumps(sorted(rules)).encode())
    print("Allowed in this repository  " + (", ".join(sorted(rules)) or "none"))
    return 0


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="harness guard", allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("show", "status", "add", "remove", "allow", "revoke"):
        sub = actions.add_parser(action, allow_abbrev=False)
        if action in ("add", "remove"):
            sub.add_argument("--dry-run", action="store_true")
        if action in ("allow", "revoke"):
            sub.add_argument("rule", choices=RULES)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        if args.action in ("allow", "revoke"):
            return _allow(args.action, args.rule)
        _, ok = _report(args.action, getattr(args, "dry_run", False))
        return 0 if ok or args.action == "show" else 3
    except (*PROBLEMS, EOFError):
        print(
            "Could not verify the guard. Check the current repository, settings and private state."
        )
        return 3
