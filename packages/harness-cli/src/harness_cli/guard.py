"""Preview, register and inspect the two opt-in Git guards."""

import argparse
import errno
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from harness_core import files, fs, paths, terminal
from harness_core.errors import HarnessError
from harness_core.guard import codex, hook, launcher, settings
from harness_core.guard.decision import VERBS, repository
from harness_core.rules.publish import check_staging, staging

from .discovery import InvalidAgentHome, agent_home
from .probes import Check
from .probes import run as probe

TRUST = """1. Open codex with the same CODEX_HOME and enter /hooks.
2. Select PreToolUse and press Enter. Select the agent-harness-guard command and check its path.
3. Press t on that entry only. Press Esc twice and restart existing agent sessions.
4. In the harness folder, run uv run harness guard status."""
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


def recovery_order(path: Path, changes: dict[str, settings.Change]) -> tuple[str, ...]:
    """Recover the event that owns an interrupted exchange before changing its neighbors."""
    if not os.path.lexists(staging(path)):
        return tuple(changes)
    for event, change in changes.items():
        if change.planned_stage:
            # check_staging derives the temporary directory from the live settings path.
            check_staging(path, change.planned_stage)
            return (event, *(other for other in changes if other != event))
    raise settings.Edited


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


def _description(change: settings.Change, remove: bool, preview: bool) -> str:
    if change.before == change.after:
        return "Already absent." if remove else "Already registered."
    if remove:
        verb = "Would remove" if preview else "Removed"
        if change.after is None:
            return f"{verb} the entry and the otherwise empty file created for it."
        if change.inserted == settings.compact(settings.EMPTY):
            return f"{verb} the command and keep an empty group to preserve later Codex trust positions."
        return f"{verb} one entry from hooks → PreToolUse. Nothing else changed."
    if change.status == "outdated":
        verb = "Would update" if preview else "Updated"
    else:
        verb = "Would add" if preview else "Added"
    return f"{verb} one entry in hooks → PreToolUse. Nothing else changed."


def _visit(
    config: paths.HarnessPaths,
    state: Path,
    path: Path,
    binary: str,
    action: str,
    dry: bool,
    scripts: set[str],
) -> tuple[str, bool]:
    remove = action == "remove"
    preview = action == "show" or dry
    if not os.path.lexists(path.parent):
        return "Not set up. Open this agent once to include it.", True
    change = settings.plan(path, state, remove=remove)
    pending = os.path.lexists(staging(path))
    if pending and (preview or action not in ("add", "remove")):
        if not change.planned_stage:
            return (
                f"Interrupted write. Check {staging(path).name} beside this file and retry the original command.",
                False,
            )
        check_staging(path, change.planned_stage)
    description = _description(change, remove, preview)
    needs_save = (
        change.before != change.after
        or pending
        or change.forget
        or bool(change.receipt)
    )
    if remove:
        if preview and change.existing:
            scripts.add(change.existing)
        if not preview and needs_save:
            change.save()
        return description, True
    if change.status == "missing" and action in ("note", "status"):
        return "No guard entry. Run uv run harness guard show.", False
    if change.status == "moved":
        return (
            "The Codex guard changed position. Preview with uv run harness guard remove --dry-run, "
            "then remove and add the guard again and review trust in /hooks.",
            False,
        )
    if change.disabled:
        return "Hooks are disabled. Review disableAllHooks in Claude Code.", False
    if not shutil.which(binary):
        return f"Program missing. Install {binary} or check your PATH.", False
    is_codex = binary == "codex"
    if preview:
        scripts.add(launcher.command(state))
        if is_codex:
            description += " Preview skips the Codex trust check. Run uv run harness guard status after adding."
        return description, True
    trust = ""
    if is_codex:
        if action != "note":
            print("Asking Codex …", flush=True)
        trust = codex.trust(change, timeout=5 if action == "note" else 15)
        if trust in ("unknown", "disabled", "duplicate"):
            return {
                "unknown": "Couldn't check Codex hooks. Try uv run harness guard status again.",
                "duplicate": "Found a duplicate guard. Review the sources in /hooks before adding one.",
                "disabled": "Hooks are disabled. Check Codex features and /hooks.",
            }[trust], False
    if change.status == "outdated" and action != "add":
        return (
            "The entry points to another checkout or version. Review uv run harness guard add --dry-run.",
            False,
        )
    if action == "add":
        if not _check_launcher(state):
            return (
                "The hook check failed. Check this checkout and its Python interpreter.",
                False,
            )
        config.ensure_state_dir(state)
        if needs_save:
            change.save()
            if is_codex:
                trust = codex.trust(settings.plan(path, state))
        with fs.SafeDir.open(state, root=config.state) as parent:
            if fault := parent.info("fault", directory=True):
                parent.remove_empty("fault", fault)
    if is_codex:
        if trust in ("untrusted", "modified"):
            message = "Codex won't run it until you trust it."
            if action == "note":
                return (
                    message + " Run uv run harness guard status for the steps.",
                    False,
                )
            return description + " " + message + "\n" + TRUST, False
        if trust != "trusted":
            return (
                f"{description} Codex reported {trust}. Check uv run harness guard status.",
                False,
            )
        if action in ("note", "status"):
            return "Guard registered, enabled and trusted.", True
    elif action in ("note", "status"):
        return "Guard registered for sessions that load user settings.", True
    return description, True


def _problem(exc: Exception, variable: str) -> str:
    if isinstance(exc, settings.Unsafe):
        return str(exc)
    if isinstance(exc, settings.Edited):
        return "The guard was edited or copied, or its registration record is missing. Review the entry by hand."
    if isinstance(exc, InvalidAgentHome):
        return exc.hint
    if isinstance(exc, (ValueError, RecursionError, IndexError)):
        return (
            "Check the UTF-8 JSON, duplicate keys and the hooks → PreToolUse structure."
        )
    if (
        isinstance(exc, NotADirectoryError)
        or isinstance(exc, OSError)
        and exc.errno == errno.ELOOP
    ):
        return f"Check {variable} for a link or a component that is not a directory."
    if isinstance(exc, HarnessError) and exc.code in ("rules_changed", "rules_stage"):
        return "The file changed during an update. Compare it with the staging folder beside it before retrying."
    return f"Could not read or save the settings safely. Check ownership and access to {variable} and private state."


def _report(action: str, dry: bool = False) -> tuple[list[str], bool]:
    config = paths.resolve()
    state = config.state / "guard"
    lines: list[str] = []
    scripts: set[str] = set()
    good = True
    for name, variable, filename, binary in AGENTS:
        location = variable
        try:
            path = agent_home(config.home, variable) / filename
            location = str(path)
            if path.is_relative_to(config.home):
                location = str(Path("~") / path.relative_to(config.home))
            result, ok = _visit(config, state, path, binary, action, dry, scripts)
        except PROBLEMS as exc:
            result = (
                "Check the agent folder above."
                if action == "note" and isinstance(exc, InvalidAgentHome)
                else _problem(exc, variable)
            )
            ok = False
        if not result.startswith("Not set up"):
            lines.append(f"{name} — {result}")
        good &= ok
        if action != "note":
            print(f"{name}  {location}  {result}")
    if scripts:
        print(
            "The ^Bash$ hook runs this command before a shell call, with a five-second timeout."
        )
        print("Claude Code also filters with Bash(*git*).")
        for script in sorted(scripts):
            print(script)
    if (state / "fault").exists() and action != "remove":
        lines.append(
            "The guard couldn't judge a command and let it pass. Check this checkout and run uv run harness guard add."
        )
        if action != "note":
            print(lines[-1])
        good = False
    if action == "status":
        print("Antigravity is not covered.")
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
        lines, good = _report("note")
    except PROBLEMS:
        lines, good = (
            ["Could not check the guard. Run uv run harness guard status."],
            False,
        )
    if not lines or all("No guard entry." in line for line in lines):
        message = (
            "To keep your agents from sweeping up or throwing away a colleague's work,"
        )
        step = "run uv run harness guard show."
        good = False
    elif good:
        agents = " and ".join(line.split(" — ")[0] for line in lines)
        message = f"Git guard registered for {agents}."
        step = ""
    else:
        message = " ".join(line for line in lines if "Guard registered" not in line)
        step = "Run uv run harness guard status."
        message = message.removesuffix(" " + step).removesuffix(
            " Run uv run harness guard status for the steps."
        )
    return Check(
        "agents", "agents.guard", "ok" if good else "you", message, step, note=True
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
    if rule == "switch":
        rule = "checkout"
    label = "checkout (including switch)" if rule == "checkout" else rule
    print(f"{action} {label} in {repo[0]} for agent shells in this repository.")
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
            sub.add_argument("rule", choices=VERBS)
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
