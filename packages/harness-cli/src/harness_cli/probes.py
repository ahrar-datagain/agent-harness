"""Local observations for setup. Never capture sign-in output, even on failure."""

import os
import re
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, NamedTuple

from harness_core import git_packs, git_version
from harness_core.processes import finish_group
from harness_core.skills import Home

from .discovery import agent_home

TIMEOUT = 5.0
PROVIDERS = "Open T3 Settings → Providers"
WELCOME = "Open T3 Settings → About → Welcome page → Open"


@dataclass(frozen=True)
class Check:
    section: str
    code: str
    state: Literal["ok", "fix", "you", "unknown"]
    message: str
    next: str = ""
    note: bool = False


class Result(NamedTuple):
    status: int | None
    output: bytes = b""
    reason: str = ""


def run(
    *argv: str,
    capture: bool = False,
    cwd: Path | None = None,
    overrides: dict[str, str] | None = None,
) -> Result:
    """Only versions and Git status need stdout. A probe cannot prompt the person."""
    env = os.environ.copy()
    if overrides:
        env.update(overrides)
    if argv[0] == "git":
        # No index refresh, lazy network fetches or helper transports.
        env.update(
            GIT_OPTIONAL_LOCKS="0",
            GIT_NO_LAZY_FETCH="1",
            GIT_ALLOW_PROTOCOL="",
            GIT_TERMINAL_PROMPT="0",
        )
        if cwd is not None:
            env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent)
    elif argv[0] == "claude":
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return Result(None, reason="could not start")
    try:
        output, _ = process.communicate(timeout=TIMEOUT)
        return Result(process.returncode, output or b"")
    except subprocess.TimeoutExpired:
        return Result(None, reason="timed out")
    finally:
        try:
            finish_group(process, timeout=TIMEOUT)
        finally:
            if process.stdout:
                process.stdout.close()


def git_version_check() -> Check:
    if old := git_version.too_old():
        return Check("checkout", "git.version", "you", old, "Then run harness doctor.")
    if not (version := git_version.here()):
        return Check(
            "checkout",
            "git.version",
            "unknown",
            f"No version of Git found. The harness needs {git_version.NEEDED} or newer.",
            git_version.how_to_get(),
            True,
        )
    return Check(
        "checkout",
        "git.version",
        "ok",
        f"Git {version} has all that the harness uses (from {git_version.NEEDED} on).",
    )


def git_packs_check(changes: list[str] | None = None) -> Check | None:
    """Git's setting against the loss of commits. Only a repair writes it, which has a list for what it changes, and only
    where nobody has set it."""
    if not git_version.here():
        return None
    name = git_packs.SETTING

    def said(
        state: Literal["ok", "fix", "you"], what: str, way: str = "", note: bool = False
    ) -> Check:
        return Check("checkout", "git.kept_packs", state, what, way, note)

    now = git_packs.setting()
    danger = "Git can lose a commit that several fetches bring at the same moment"
    if now.trouble:
        return said(
            "you",
            f"Git can't say whether {name} is set ({now.trouble}).",
            "Correct your Git settings. Then run harness doctor.",
        )
    if now.value is False:
        return said(
            "you",
            f"{danger}: {name} is false in {now.where}.",
            "Somebody has set it there, so the harness leaves it.",
            note=True,
        )
    if now.value is None:
        if changes is None:
            why = git_packs.hindrance()
            way = (
                f"The harness can't set it for you: {why} Run `{git_packs.SET}`, or set it where you keep it."
                if why
                else f"Run harness doctor --fix, or yourself `{git_packs.SET}`."
            )
            return said("you" if why else "fix", f"{danger}: {name} is not set.", way)
        if trouble := git_packs.write():
            return said(
                "you",
                f"{danger}: {name} is not set, and nothing was written. {trouble}",
                f"Run `{git_packs.SET}`, or set it where you keep it.",
            )
        now = git_packs.setting()
        changes.append(
            f"Set {name} = true in {now.where}, so that Git keeps commits with a name when several fetches bring them at once."
            f" To take it back: `{git_packs.BACK}`."
        )
    return said(
        "ok",
        f"Git keeps commits with a name when several fetches bring them at once ({name} in {now.where}).",
    )


def git_checks(root: Path) -> Iterator[Check]:
    status = run(
        "git",
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain",
        "--ignore-submodules=all",
        capture=True,
        cwd=root,
    )
    if status.status != 0:
        yield Check(
            "checkout",
            "checkout.status",
            "unknown",
            f"Git status {status.reason or 'failed'}.",
            "Run git status in this checkout.",
            True,
        )
    elif status.output:
        yield Check(
            "checkout",
            "checkout.dirty",
            "you",
            "You have local changes.",
            "Review them with git status before updating.",
            True,
        )
    else:
        yield Check("checkout", "checkout.status", "ok", "No local changes.")
    behind = run(
        "git",
        "merge-base",
        "--is-ancestor",
        "refs/remotes/origin/main",
        "HEAD",
        cwd=root,
    )
    if behind.status == 0:
        yield Check(
            "checkout",
            "checkout.current",
            "ok",
            "Includes the last fetched origin/main.",
        )
    elif behind.status == 1:
        yield Check(
            "checkout",
            "checkout.behind",
            "you",
            "This checkout is behind the last fetched origin/main.",
            "When ready, run git pull --ff-only on main with a clean checkout.",
            True,
        )
    else:
        yield Check(
            "checkout",
            "checkout.history",
            "unknown",
            f"Comparison with the last fetched origin/main {behind.reason or 'failed'}.",
            "Run git fetch origin, then uv run harness doctor.",
            True,
        )


# https://code.claude.com/docs/en/cli-reference (auth status)
# https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/cli/src/login.rs#L598-L605
# Codex uses 1 both for missing sign-in and for errors reading its status.
def sign_in(binary: str, label: str, overrides: dict[str, str] | None) -> Check:
    # Only probe existing agent homes. The vendor may refresh temporary
    # files there, and probing a fresh home would initialize it.
    if binary == "claude":
        result = run(binary, "auth", "status", overrides=overrides)
    else:
        result = run(
            binary,
            "-c",
            "analytics.enabled=false",
            "-c",
            "check_for_update_on_startup=false",
            "login",
            "status",
            overrides=overrides,
        )
    code = binary + ".sign_in"
    if result.status == 0:
        return Check("agents", code, "ok", f"{label} reports that you're signed in.")
    step = f"{PROVIDERS} → {label} and sign in if needed."
    if result.status == 1:
        message = (
            "Claude Code reports that you're signed out."
            if binary == "claude"
            else "Check your Codex sign-in."
        )
        return Check("agents", code, "you", message, step)
    return Check(
        "agents",
        code,
        "unknown",
        f"The {label} sign-in check {result.reason or 'failed'}.",
        step,
    )


def version_check(key: str, label: str, binary: str) -> Check:
    if key == "codex":
        # Even --version creates temporary files under CODEX_HOME.
        with TemporaryDirectory() as scratch:
            result = run(
                binary, "--version", capture=True, overrides={"CODEX_HOME": scratch}
            )
    else:
        result = run(binary, "--version", capture=True)
    # Only a version token can cross this boundary, never the surrounding text.
    match = re.search(
        rb"(?<![\w.@])v?([0-9]+\.[0-9]+\.[0-9]+)(?![\w.@])", result.output
    )
    section = "t3" if key == "t3" else "agents"
    code = key + ".version"
    if result.status == 0 and match:
        return Check(
            section, code, "ok", f"{label} {match[1].decode('ascii')} is installed."
        )
    return Check(
        section,
        code,
        "unknown",
        f"The {label} version check {result.reason or 'returned no usable version'}.",
        f"Run {binary} --version in a terminal.",
        key == "t3",
    )


def agent_checks(homes: Sequence[Home], home: Path) -> Iterator[Check]:
    managed = any(h.provider.startswith("T3 Antigravity ") for h in homes)
    found = managed
    if managed:
        yield Check("agents", "antigravity.t3", "ok", "Found Antigravity in T3 Code.")
    for key, label in (
        ("claude", "Claude Code"),
        ("codex", "Codex"),
        ("antigravity", "Antigravity"),
    ):
        overrides = None
        if key == "antigravity":
            configured = managed or any(h.provider == label for h in homes)
        else:
            # The shared .agents/skills folder alone does not establish a Codex home.
            variable = "CLAUDE_CONFIG_DIR" if key == "claude" else "CODEX_HOME"
            directory = agent_home(home, variable)
            configured = directory.is_dir()
            if os.environ.get(variable):
                overrides = {variable: str(directory)}
        binary = "agy" if key == "antigravity" and shutil.which("agy") else key
        installed = shutil.which(binary) is not None
        if installed:
            found = True
            yield version_check(key, label, binary)
        elif key != "antigravity" or not managed:
            yield Check(
                "agents",
                key + ".missing",
                "unknown" if configured else "you",
                f"{label} is not on PATH.",
                f"{PROVIDERS} to check or set up {label}.",
                True,
            )
        if installed and not configured:
            yield Check(
                "agents",
                key + ".setup",
                "you",
                f"No setup folder was found for {label}.",
                f"Open {label} once, then run uv run harness onboard.",
            )
        if key == "antigravity" and (installed or configured):
            # https://antigravity.google/docs/cli/reference/ has no login status check.
            yield Check(
                "agents",
                "antigravity.sign_in",
                "unknown",
                "Antigravity has no documented sign-in check.",
                f"{PROVIDERS} and confirm the Antigravity sign-in.",
                True,
            )
        elif installed and configured:
            yield sign_in(key, label, overrides)
    if not found:
        yield Check(
            "agents",
            "agents.none",
            "you",
            "No agent command was found.",
            f"{WELCOME} and set up one agent or put its command on PATH.",
        )


def t3_check() -> Check:
    if shutil.which("t3"):
        return version_check("t3", "T3 Code", "t3")
    return Check(
        "t3",
        "t3.missing",
        "you",
        "The T3 Code command is not on PATH.",
        "Install T3 Code if you want to use it.",
        True,
    )
