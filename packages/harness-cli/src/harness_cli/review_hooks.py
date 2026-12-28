"""Install owned workflow hooks while preserving unrelated handlers and provider trust."""

import argparse
import errno
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stdout, suppress
from functools import cache, partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, Literal, NamedTuple, cast

from harness_core import compact as compact_core
from harness_core import (
    files,
    handed,
    listener,
    loss,
    paths,
    radar,
    scale,
    vault_rules,
    vault_take,
    waiting,
)
from harness_core.errors import HarnessError, render
from harness_core.guard import codex, settings
from harness_core.guard.settings import PROBLEMS, recovery_order
from harness_core.installation import runs_from_installed
from harness_core.processes import finish_group
from harness_core.skills import tree

from . import hooks, loss_rollback
from .discovery import agent_home, locations
from .probes import Check

Feature = Literal["scale", "radar", "waiting", "handed", "loss"]
Builder = Callable[[str, Path, bool, bool], settings.Registration]
_MODULES: dict[Feature, str] = {
    "scale": "harness_core.scale",
    "radar": "harness_core.radar",
    "waiting": "harness_core.waiting",
    "handed": "harness_core.handed",
    "loss": "harness_core.loss",
}
_AGENTS: Final = (
    ("Claude Code", "CLAUDE_CONFIG_DIR", "settings.json", "claude"),
    ("Codex", "CODEX_HOME", "hooks.json", "codex"),
)
_BESIDE: Final = ("waiting", "handed")
_GUARDS: Final = (
    "agent-harness-guard-v1",
    "agent-harness-ticket-v1-",
    "agent-harness-team-v1-",
)
"""The marks of three guards that are gone: one judged Git commands, one asked for a ticket before each edit, one belonged to the Team."""
ASKS_A_PERSON: Final = frozenset(("codex",))
"""These providers run an entry only once a person has approved it, and ask again when a word of it has changed. So no repair
writes there. Only a command does that somebody has typed for it."""


def why(exc: BaseException) -> str:
    """Without the path of a file or a name, because it goes to the desk of a lead on another machine."""
    if isinstance(exc, settings.Edited):
        return "somebody has changed an entry of ours there, or put it there twice"
    return str(exc) if isinstance(exc, settings.Unsafe) else render(exc)


def shut_off(file: Path) -> bool:
    """Whether a person has switched off all hooks in these settings. That stays, and nothing is missing then."""
    with suppress(OSError, ValueError, AttributeError):
        return json.loads(file.read_text("utf-8-sig")).get("disableAllHooks") is True
    return False


def marker_name(feature: Feature) -> str:
    return f"agent-harness-{feature}-v1"


def by_listener(file: Path, feature: str) -> bool:
    """Whether the listener answers for this in these settings. An entry of its own would be a second way for the same."""
    if feature not in ("radar", "scale", "handed", "compact"):
        return False
    with suppress(OSError, ValueError):
        return f"{listener.MARK}-SessionStart" in file.read_text("utf-8-sig")
    return False


def limit(event: str) -> int:
    """After how many seconds a provider ends a hook. Only the start of a session has more to say than fits in five."""
    return radar.START_S if event == "SessionStart" else 5


def native(event: str) -> str:
    """What the provider calls it."""
    return "PostToolUse" if event == waiting.STEP else event


def _command(argv: list[str]) -> str:
    # Only the fixed bootstrap may contain newlines, never a path or option.
    for i, word in enumerate(argv):
        if not word.isprintable() and not (i == 5 and word == loss_rollback.start()):
            raise ValueError
    return shlex.join(argv)


def entry(
    feature: Feature, event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    marker = f"{marker_name(feature)}-{event}"
    module = _MODULES[feature]
    load = f"from {module} import hook"
    start = f"import sys; sys.path.append(sys.argv[1]); {load}; hook()"
    if feature == "loss":
        start = loss_rollback.start()
    argv = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        start,
        str(Path(scale.__file__).resolve().parents[1]),
        event,
        str(root),
    ]
    if acp:
        argv.append("acp")
    provider = "antigravity" if acp else "codex" if is_codex else "claude"
    if feature == "loss":
        if event != loss.EVENT:
            raise ValueError
        argv.extend((loss.VERSION, provider))
    if feature == "waiting" and event == "PostToolUse":
        # Whose hook it is. It takes the file of a card away from whoever is to get no value, and nothing else tells it who
        # that is: Codex gives its hooks no sign of itself.
        argv.append(provider)
    # Whatever runs after every step ends in the shell nearly always, before Python starts.
    gate = waiting.gate(root) if event in ("PostToolBatch", waiting.STEP) else ""
    command = f"# {marker}\n{gate}exec " + _command(argv)
    handler: dict[str, Any] = {
        "type": "command",
        "command": command,
        "timeout": limit(event),
    }
    if is_codex and feature == "radar":
        handler["statusMessage"] = f"Agent Harness radar ({event})"
    # ACP uses direct command arrays for lifecycle events, matcher groups for tools.
    spec: dict[str, Any] = (
        handler
        if acp and event not in ("PreToolUse", "PostToolUse")
        else {"hooks": [handler]}
    )
    if event in ("PreToolUse", "PostToolUse"):
        spec["matcher"] = "^apply_patch$" if is_codex else "^(Edit|MultiEdit|Write)$"
        if acp:
            spec["matcher"] = "^(write_file|edit_file)$"
        if feature == "loss":
            spec["matcher"] = f"^{loss.TOOLS[provider]}$"
        if feature == "waiting":
            # Each provider puts something of its own before the name of T3's tool.
            sends = waiting.SENDS if acp or is_codex else ()
            tools = (*sends, waiting.CARD, waiting.CALLS)
            spec["matcher"] = f"^.*({'|'.join(tools)})$"
    return settings.Registration(
        native(event),
        # Codex has two of these for one event, so each is known by the whole of its name.
        (marker,) if feature == "waiting" else (marker_name(feature), load),
        spec,
        marker if acp else "hooks",
        append_only=feature == "loss",
    )


def installed_runtime(home: Path, family: str) -> tuple[str, str]:
    """The stable user launcher selects the venv. Keep its lexical Python path."""
    launcher = (home / ".local/bin/harness").resolve(strict=True)
    python = launcher.with_name("python")
    if (
        not launcher.is_file()
        or not os.access(launcher, os.X_OK)
        or not python.is_file()
        or not os.access(python, os.X_OK)
    ):
        raise ValueError("interpreter_missing")
    prefix = launcher.parent.parent
    libraries = list((prefix / "lib").glob("python*/site-packages"))
    if len(libraries) != 1:
        raise ValueError("runtime_unavailable")
    library = libraries[0]
    module = library / "harness_core" / (family + ".py")
    if (
        not module.is_file()
        or module.resolve() != module
        or not os.access(module, os.R_OK)
    ):
        raise ValueError("module_missing")
    return str(python), str(library)


def bind(
    spec: settings.Registration, runtime: tuple[str, str] | None
) -> settings.Registration:
    """Bind the installer's freshly built template. Never interpret a stored command."""
    if runtime:
        group = spec.entry
        handler = group["hooks"][0] if "hooks" in group else group
        header, body = handler["command"].split("\nexec ", 1)
        argv = shlex.split(body)
        argv[0], argv[6] = runtime
        handler["command"] = header + "\nexec " + _command(argv)
    return spec


def events_for(feature: Feature, acp: bool, is_codex: bool = False) -> tuple[str, ...]:
    if feature == "loss":
        return (loss.EVENT,)
    if not acp and not is_codex and feature in ("scale", "radar", "handed"):
        # Claude asks the listener for all else (`harness_cli.listener`).
        return () if feature == "handed" else ("SessionStart",)
    if feature == "waiting":
        if is_codex:
            return waiting.CODEX_EVENTS
        return waiting.ACP_EVENTS if acp else waiting.EVENTS
    if feature == "handed":
        return handed.OTHER_EVENTS if acp or is_codex else handed.EVENTS
    if feature == "radar":
        return radar.ACP_EVENTS if acp else radar.EVENTS
    return scale.ACP_EVENTS if acp else scale.EVENTS


def _rollback(config: paths.HarnessPaths, library: str, *, inspect_only: bool) -> str:
    """Report a fixed reason without exposing a path, settings or exception text."""
    try:
        return loss_rollback.remember(config, Path(library), inspect_only=inspect_only)
    except ValueError as exc:
        reasons = {
            "wheel_changed": "The installed wheel differs from its rollback receipt.",
            "inconsistent_core": "The installed shell check differs from its inventory.",
            "inconsistent_record": "The installed wheel fails its inventory check.",
            "unverified_transition": "The release transition cannot be verified.",
            "missing_active_proof": "The active release has no rollback receipt.",
            "missing_proof": "A rollback receipt is incomplete.",
            "invalid_proof": "A rollback receipt is invalid.",
        }
        reason = reasons.get(str(exc), "The release or rollback evidence is invalid.")
    except OSError, HarnessError, RecursionError:
        reason = "The release or rollback evidence is inaccessible."
    raise _RollbackError(reason) from None


class _RollbackError(ValueError):
    """A value-free registration or inspection failure."""


def for_home(
    feature: Feature,
    build: Builder,
    config: paths.HarnessPaths,
    path: Path,
    action: str,
    dry: bool,
    *,
    acp: bool = False,
    approved_stay: bool = False,
) -> bool:
    """`approved_stay`: what a person has approved in Codex keeps its words, and Codex isn't asked. Only what isn't there yet
    comes, behind all that is."""
    if action != "remove" and by_listener(path, feature):
        print("The listener answers for it, see harness listener. Nothing else is entered here.")  # fmt: skip
        return True
    root = config.state / feature
    is_codex = not acp and path.name == "hooks.json"
    remove = action == "remove"
    if feature == "loss" and not remove and shut_off(path):
        print("Hooks disabled. No shell check was registered.")
        return False
    preview = action == "show" or dry
    events = events_for(feature, acp, is_codex)
    runtime = None if remove else installed_runtime(config.home, feature)
    order = tuple(reversed(events)) if remove else events

    def plan(event: str) -> settings.Change:
        spec = bind(build(event, root, is_codex, acp), runtime)
        return settings.plan(path, root / event, remove=remove, registration=spec)

    # Refuse a foreign edit in any group before making the first change.
    changes = {ev: plan(ev) for ev in order}
    order = recovery_order(path, changes)
    if not remove and any(c.disabled or c.status == "moved" for c in changes.values()):
        print("Hooks disabled or moved. Review these settings before continuing.")
        return False
    if preview:
        for ev, change in changes.items():
            label = (
                ("would remove" if remove else "would register")
                if change.before != change.after
                else "unchanged"
            )
            if label == "unchanged" and change.receipt and not change.planned_stage:
                label = "would refresh ownership receipt only"
            print(ev, label)
            if not remove:
                spec = bind(build(ev, root, is_codex, acp), runtime)
                print(settings.compact({spec.container: {spec.event: [spec.entry]}}))
        return True
    if approved_stay and is_codex:
        order = tuple(ev for ev in order if changes[ev].status != "outdated")
    if feature == "loss" and action == "add" and order and runtime:
        try:
            if gap := _rollback(config, runtime[1], inspect_only=False):
                print(gap)
        except _RollbackError as exc:
            print(exc)
            return False
    if action in ("add", "remove"):
        for ev in order:
            # Loss has one event. Keep the preflight snapshot across receipt
            # preparation, including any disable or personal edit in between.
            change = changes[ev] if feature == "loss" else plan(ev)
            if (
                change.before != change.after
                or change.planned_stage
                or change.receipt
                or change.forget
            ):
                config.ensure_state_dir(change.state)
                change.save()
    if remove:
        print("Removed or absent.")
        return True
    if feature == "loss":
        if approved_stay:
            # The installer reads back our entry here. The final inspection
            # checks neighbours, the adapter and approval in their own right.
            if _registered(plan(events[0])) and not shut_off(path):
                return True
            print("Shell check missing, disabled, interrupted or from another version.")
            return False
        provider = "antigravity" if acp else "codex" if is_codex else "claude"
        check = loss_check(
            config,
            hooks.Destination(provider, path, provider),
            partial(ask_codex, config, path.parent),
        )
        print(check.message, check.next)
        return check.state == "ok"
    if any((c := plan(ev)).status != "current" or c.planned_stage for ev in order):
        print(
            f"Missing, changed or interrupted. Inspect harness {feature}{' hooks' if feature in ('radar', 'handed') else ''} show."
        )
        return False
    if not is_codex or approved_stay:
        print(
            f"{len(order)} entries registered. Requires a session loading these user settings."
        )
        return True
    listing = codex.listing(path.parent)
    if listing.get("errors") or listing.get("disabled"):
        print("Codex reported a configuration error or disabled hooks.")
        return False
    rows = [
        row
        for row in listing["hooks"]
        if marker_name(feature) in (row.get("command") or "")
    ]
    ready = len(rows) == len(order)
    for ev in order:
        spec = bind(build(ev, root, True, False), runtime).entry
        matches = [
            row for row in rows if row.get("command") == spec["hooks"][0]["command"]
        ]
        valid = False
        if len(matches) == 1:
            row = matches[0]
            valid = (
                row.get("source") == "user"
                and path.samefile(row["sourcePath"])
                and row.get("handlerType") == "command"
                and row.get("async") is False
                and row.get("enabled") is True
                and row.get("eventName") == native(ev)[0].lower() + native(ev)[1:]
                and (row.get("matcher") or "") == spec.get("matcher", "")
                and row.get("trustStatus") == "trusted"
            )
        ready &= valid
        status = "not verified"
        if valid:
            status = "enabled and trusted"
        elif len(matches) == 1 and matches[0].get("trustStatus") in (
            "untrusted",
            "modified",
        ):
            status = "requires trust review"
        print(ev, status)
    if not ready:
        print(
            f"Inspect only agent-harness-{feature} entries in Codex /hooks. Trust is never granted by setup."
        )
    return ready


def manage(
    feature: Feature,
    build: Builder,
    opts: argparse.Namespace,
    config: paths.HarnessPaths,
) -> int:
    good = True
    visited = False
    for name, var, file, binary in _AGENTS:
        if opts.agent and opts.agent != binary:
            continue
        print(name)
        try:
            path = agent_home(config.home, var) / file
            if not os.path.lexists(path.parent):
                print("No agent home.")
                continue
            visited = True
            good &= for_home(
                feature,
                build,
                config,
                path,
                opts.action,
                getattr(opts, "dry_run", False),
            )
        except codex.NotHere as exc:
            print(f"Nobody can say whether they are approved: {exc}. {PUT_IT_THERE}")
            good = False
        except PROBLEMS:
            print(
                "Incomplete. Check agent settings, ownership, previous edits and the provider CLI."
            )
            good = False
    if opts.agent in (None, "antigravity"):
        try:
            for profile in locations(config.home):
                if not profile.provider.startswith("T3 Antigravity "):
                    continue
                dest = profile.skills_dir.parent / "hooks.json"
                if dest.parent.is_dir():
                    visited = True
                    print(profile.provider)
                    good &= for_home(
                        feature,
                        build,
                        config,
                        dest,
                        opts.action,
                        getattr(opts, "dry_run", False),
                        acp=True,
                    )
        except PROBLEMS:
            print(
                "Incomplete. Check T3 Antigravity profile ownership and named hook entries."
            )
            good = False
    return 0 if good and visited else 3


def _argv(command: str) -> list[str]:
    return shlex.split(command.split("\nexec ", 1)[1])


def _starts(command: str, family: str) -> bool:
    """Whether what an entry of ours starts is still there. Only for one that is proven to be written by the harness."""
    try:
        argv = _argv(command)
        python, module = Path(argv[0]), Path(argv[6], "harness_core", f"{family}.py")
    except IndexError, ValueError:
        return False
    return (
        python.is_file()
        and os.access(python, os.X_OK)
        and module.is_file()
        and os.access(module, os.R_OK)
    )


ANSWER_S: Final = 10.0
UNHEARD: Final[Mapping[tuple[str, str], str]] = {
    ("radar", "SessionStart"): "what it should know when a session begins",
    ("radar", "PostToolUse"): "that somebody else changes the same file",
    (
        "waiting",
        "AfterStep",
    ): "what the owner says and which messages wait, while it works",  # fmt: skip
    ("waiting", "PostToolUse"): "why a message that it has sent waits",
    ("scale", "SessionStart"): "after a summary what it was told before",
    ("scale", "UserPromptSubmit"): "which migrations of others concern it",
    ("scale", "PostToolUse"): "that an edit can become slow with much data",
}
"""What does not reach an agent without this entry."""
ENDS: Final = ("radar", "SessionEnd")
LATER: Final = "Whoever began a thread hears ten minutes later that its turn has ended, and without its last words."  # fmt: skip
"""What is lost without `handed`. It tells the agent itself nothing, so this is no line of `UNHEARD`."""
_TRUST: Final = {"trusted": "", "managed": "", "untrusted": "new", "modified": "new"}


PUT_IT_THERE: Final = "Install Codex there, or put its program in ~/.local/bin."


class CodexHooks(NamedTuple):
    """What Codex itself says of the entries in its file. `rows` is None where nobody knows, and `why` says why it reads none
    of them."""

    rows: Mapping[str, tuple[str, bool]] | None = None
    """For each place, such as `post_tool_use:0:0`, whether a person has to approve it, and whether it is switched on."""
    off: bool = False
    why: str = ""
    gone: str = ""
    """Set where there is no Codex to be asked. It won't answer later either."""
    shell: tuple[tuple[str, str, str], ...] = ()
    """Exact user commands Codex would run synchronously before a shell tool."""


def ask_codex(config: paths.HarnessPaths, home: Path) -> CodexHooks:
    """Only Codex knows what a person has approved. It is asked about a copy, so nothing there is touched."""
    try:
        said = codex.of_a_copy(home, config.state / "codex-asked", timeout=ANSWER_S)
        rows = dict[str, tuple[str, bool]]()
        shell: list[tuple[str, str, str]] = []
        listed: object = said["hooks"]
        if not isinstance(listed, list):
            raise ValueError
        for row in cast(list[dict[str, Any]], listed):
            _, at, place = str(row["key"]).rpartition("hooks.json:")
            if not at or not isinstance(row["enabled"], bool):
                raise ValueError
            rows[place] = _TRUST[row["trustStatus"]], row["enabled"]
            if (
                row.get("eventName") == "preToolUse"
                and row.get("source") == "user"
                and row.get("handlerType") == "command"
                and row.get("async") is False
                and row.get("timeoutSec") == limit(loss.EVENT)
                and row["enabled"]
                and row["trustStatus"] == "trusted"
                and row.get("key") == f"{row.get('sourcePath')}:{place}"
            ):
                shell.append((place, str(row.get("matcher")), str(row.get("command"))))
        # Whatever is wrong with one entry, also one of somebody else, it then reads none of the file.
        wrong = [str(x) for x in said.get("warnings", []) if "failed to parse" in str(x)]  # fmt: skip
        wrong += [str(x["message"]) for x in said.get("errors", [])]
    except codex.NotHere as exc:
        return CodexHooks(gone=str(exc))
    except (*PROBLEMS, KeyError, TypeError, AttributeError):
        return CodexHooks()
    return CodexHooks(
        rows, bool(said.get("disabled")), wrong[0] if wrong else "", shell=tuple(shell)
    )


def _checkout(home: Path, env: dict[str, str]) -> Path:
    """One untracked edit in a private project. The hook reads only this Git and T3 state."""
    from harness_core.leak import repository

    folder = home / "project"
    folder.mkdir()
    with repository.within(loss.BUDGET):
        repository.git(folder, "init", "-q", "--template=", "-b", "main", env=env)
        repository.git(folder, "commit", "-qm", "First", "--allow-empty", env=env)
    (folder / "draft").write_text("unsaved\n")
    store = home / ".t3/userdata/statev2.sqlite"
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.executescript("""
            CREATE TABLE projection_projects (
                project_id TEXT, workspace_root TEXT, archived_at TEXT,
                deleted_at TEXT, tracked_folders_json TEXT);
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT, project_id TEXT, payload_json TEXT,
                archived_at TEXT, deleted_at TEXT);
        """)
        db.execute("INSERT INTO projection_projects VALUES ('probe', ?, NULL, NULL, '[]')", (str(folder),))  # fmt: skip
    return folder


class _RepeatedTimeout(TimeoutError):
    """Neither attempt at the same checkout reached a decision."""


def _answers(spec: settings.Registration, acp: bool) -> bool | None:
    """Require the exact refusal for an invented loss. Only a successful retry proves slowness."""
    from harness_core import content, inbox
    from harness_core.guard import discard

    command = "git clean -f -- draft"
    payload: dict[str, Any] = (
        {
            "hookEventName": loss.EVENT,
            "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
        }
        if acp
        else {
            "hook_event_name": loss.EVENT,
            "tool_name": "Bash",
            "tool_input": {"command": command},
        }
    )
    late = (
        {"reason": loss.TIMED_OUT}
        if acp
        else inbox.context(loss.EVENT, False, loss.TIMED_OUT)
    )
    handler = spec.entry["hooks"][0]
    with TemporaryDirectory(prefix="harness-loss-") as temp:
        home = Path(temp).resolve()
        env = content.ENV | {"HOME": str(home)}
        folder = _checkout(home, env)
        expected = discard.Look(folder, False, 0)
        expected.losses["untracked"].append("draft")
        given = json.dumps(payload | {"cwd": str(folder)}).encode()
        argv = _argv(handler["command"])
        for attempt, limit_s in enumerate((handler["timeout"], ANSWER_S)):
            if attempt:
                # The provider's three-second alarm would cut the longer
                # diagnostic short too. Only this private child gets more time.
                argv[5] = (
                    "import sys; sys.path.append(sys.argv[1]); "
                    "from harness_core import loss; "
                    f"loss.BUDGET = {ANSWER_S!r}; loss.hook()"
                )
            with subprocess.Popen(
                argv,
                cwd=folder,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as proc:
                try:
                    raw, _ = proc.communicate(given, timeout=limit_s)
                except subprocess.TimeoutExpired:
                    continue
                finally:
                    finish_group(proc)
            if proc.returncode != 0:
                return False
            reply = json.loads(raw)
            if reply == late:
                continue
            if reply != inbox.deny(acp, expected.report()):
                return False
            return None if attempt else True
    raise _RepeatedTimeout


def _reaches_shell(group: dict[str, Any], provider: str) -> bool:
    """Only exclude provably unrelated tool names. Unfamiliar matchers still need inspection."""
    pattern = group.get("matcher")
    if not isinstance(pattern, str) or not pattern:
        return True
    # Provider regex dialects differ. Literal alternatives with optional
    # grouping, anchors or a trailing .* are common to all three.
    if not re.fullmatch(
        r"\^?(?:\((?:\?:)?)?(?:[\w-]+(?:\.\*)?\|)*[\w-]+(?:\.\*)?\)?\$?", pattern
    ):
        return True
    try:
        return bool(re.search(pattern, loss.TOOLS[provider]))
    except re.error:
        return True


def _registered(change: settings.Change) -> bool:
    return (
        change.status == "current"
        and not change.disabled
        and not change.planned_stage
        and not change.leaving
    )


def _unavailable(exc: settings.Invalid | OSError) -> str:
    """An old registration receipt cannot establish that the file is readable today."""
    if isinstance(exc, settings.Invalid):
        return "The settings are invalid."
    if isinstance(exc, settings.Unsafe):
        return str(exc)
    if exc.errno in (errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EPERM):
        return "The settings directory or file is inaccessible."
    return ""


def _identity(path: Path) -> tuple[int, ...] | int | None:
    """Detect a replacement even if we couldn't parse the initial file."""
    try:
        return tree.key(path.lstat())
    except OSError as exc:
        return exc.errno


def loss_check(
    config: paths.HarnessPaths,
    target: hooks.Destination,
    says: Callable[[], CodexHooks],
) -> Check:
    """The only blocking exception. Neither a marker, an old command nor a trusted neighbour proves coverage."""
    from . import listener as routes

    provider, path, label = target
    check = partial(Check, "agents", f"hooks.loss.{provider}.runtime")
    show = f"Review harness hooks loss show --agent {provider}."
    acp, code = provider == "antigravity", provider == "codex"
    state, event = config.state / "loss", loss.EVENT
    try:
        runtime = installed_runtime(config.home, "loss")
        spec = bind(entry("loss", event, state, code, acp), runtime)
        module = Path(runtime[1], "harness_core/loss.py")
        initial = _identity(path), _identity(module)

        def verify_adapter() -> bool:
            answered = _answers(spec, acp)
            if (
                answered is False
                or runtime != installed_runtime(config.home, "loss")
                or initial != (_identity(path), _identity(module))
            ):
                raise settings.Edited
            return answered is True

        try:
            found = settings.plan(path, state / event, registration=spec)
        except (settings.Invalid, OSError) as exc:
            if not (reason := _unavailable(exc)):
                raise
            if not verify_adapter():
                reason += " The adapter also timed out."
            return check(
                "unknown",
                f"{label} shell check cannot be verified. {reason}",
                show,
                note=True,
            )
        if not _registered(found) or shut_off(path):
            return check(
                "you",
                f"{label} shell check missing, disabled, interrupted or from another version.",
                show,
            )
        # Accept exactly the existing advisory T3 routes, including the split
        # Codex form. Never rewrite them or infer safety from a comment.
        allowed: list[dict[str, Any]] = []
        if provider == "claude":
            if address := listener.address(config.state):
                allowed.append(routes.entry(event, address).entry)
        else:
            current = routes.small(provider, event, config.state).entry
            allowed.append(current)
            if code:
                allowed.extend(
                    [
                        current | {"matcher": listener.SEND_ONLY},
                        routes.small(provider, event, config.state, extra=True).entry,
                    ]
                )
        doc: dict[str, files.JSON] = json.loads(found.before or b"{}")
        containers = doc if acp else {"hooks": doc["hooks"]}
        neighbour = malformed = False
        for key, container in containers.items():
            if acp and (
                (key == "$schema" and isinstance(container, str))
                or (key == "disableAllHooks" and isinstance(container, bool))
            ):
                continue
            if not isinstance(container, dict):
                malformed = True
                continue
            if container.get("enabled") is False or container.get("disabled") is True:
                continue
            groups = container.get(event, [])
            if not isinstance(groups, list):
                malformed = True
                continue
            for group in groups:
                if not settings.valid_group(group, event, key):
                    malformed = True
                    continue
                if key == spec.container and group == spec.entry:
                    continue
                if (
                    group not in allowed
                    and group.get("hooks")
                    and _reaches_shell(group, provider)
                ):
                    neighbour = True
        answer = says() if code else None
        answered = verify_adapter()
        coverage = _rollback(config, runtime[1], inspect_only=True)
        found.check_unchanged()
        if answer is not None:
            if answer.off:
                return check(
                    "you", f"{label} hooks are disabled.", "Review /hooks in Codex."
                )
            if answer.why:
                return check(
                    "unknown",
                    f"{label} cannot read its hook settings.",
                    "Correct hooks.json and run harness doctor again.",
                    note=True,
                )
            if answer.rows is None:
                return check(
                    "unknown",
                    f"{label} did not confirm shell hook approval.",
                    PUT_IT_THERE if answer.gone else "Check /hooks in Codex.",
                    note=True,
                )
            at = place(found, spec)
            expected = (at, spec.entry["matcher"], found.existing)
            if answer.rows.get(at) != ("", True) or answer.shell.count(expected) != 1:
                return check(
                    "you",
                    f"{label} shell check disabled, unseen or awaiting approval.",
                    "Review /hooks in Codex.",
                )
        notes: list[str] = []
        if not answered:
            notes.append("The adapter timed out and answered on retry.")
        if coverage:
            notes.append(coverage)
        if malformed:
            notes.append("Another hook entry is malformed.")
        if neighbour:
            notes.append("There is an unverified pre-tool registration.")
        if notes:
            return check(
                "unknown",
                f"{label} shell check registered. {' '.join(notes)}",
                "Review its scope and blocking behavior." if neighbour else show,
                note=True,
            )
    except _RepeatedTimeout:
        return check("unknown", f"{label} shell check adapter timed out twice.", show)
    except _RollbackError as exc:
        return check("unknown", f"{label} shell check cannot be verified. {exc}", show)
    except (*PROBLEMS, TypeError, KeyError, AttributeError, sqlite3.Error):
        return check("unknown", f"{label} shell check cannot be verified.", show)
    return check(
        "ok",
        f"{label} shell registration verified and adapter answered. Running sessions and provider delivery are unchecked.",
    )


def _unheard(family: str, events: Sequence[str]) -> str:
    """What Codex misses without these entries, as a sentence."""
    said = [UNHEARD[family, ev] for ev in events if (family, ev) in UNHEARD]
    out = f" So Codex doesn't hear {', or '.join(said)}." if said else ""
    if any((family, ev) == ENDS for ev in events):
        out += " What a session has claimed stays claimed after its end."
    if family == "handed" and events:
        out += f" {LATER}"
    return out


def place(change: settings.Change, wanted: settings.Registration) -> str:
    event = "".join(f"_{x.lower()}" if x.isupper() else x for x in wanted.event)
    return f"{event.removeprefix('_')}:{change.slot}:0"


def _group(change: settings.Change, wanted: settings.Registration) -> dict[str, Any]:
    raw = json.loads((change.before or b"").decode("utf-8-sig"))
    return raw[wanted.container][wanted.event][change.slot]


def _differs(change: settings.Change, wanted: settings.Registration) -> str:
    """How an entry of ours that is there differs from what this version would write."""
    group = _group(change, wanted)
    old: dict[str, Any] = group["hooks"][0]
    new: dict[str, Any] = wanted.entry["hooks"][0]
    limit = old.get("timeout")
    how = {
        f"may take {limit} seconds instead of {new.get('timeout')}"
        if limit
        else "has no time limit": limit != new.get("timeout"),
        "is for other tools": group.get("matcher") != wanted.entry.get("matcher"),
        "starts another command": old["command"] != new["command"],
        "shows other words": old.get("statusMessage") != new.get("statusMessage"),
        "is in the middle of a change": change.planned_stage is not None,
    }
    return " and ".join(text for text, is_so in how.items() if is_so)


def _for_a_person(
    code: str,
    name: str,
    family: str,
    command: str,
    entries: Mapping[str, tuple[settings.Change, settings.Registration]],
    says: CodexHooks,
) -> Check:
    """All entries of one family where a person has to approve each: what stands there, whether it runs, and what an agent
    misses if it doesn't. It can wait only for what a person alone can change. What is broken counts."""
    gone = [ev for ev, (change, _) in entries.items() if not change.existing]
    there = {ev: pair for ev, pair in entries.items() if ev not in gone}
    cut = [ev for ev, (change, _) in entries.items() if change.planned_stage]
    differ = {ev: _differs(*pair) or "is written in another way" for ev, pair in there.items() if pair[0].status != "current" or pair[0].planned_stage}  # fmt: skip
    dead = [ev for ev, (change, wanted) in there.items() if change.existing != wanted.entry["hooks"][0]["command"] and not _starts(change.existing or "", family)]  # fmt: skip
    never_there = not there and not cut
    rows: Mapping[str, tuple[str, bool]] | None = says.rows if there else {}
    seen = {ev: (rows or {}).get(place(*pair)) for ev, pair in there.items()}
    # All that follows is about those that would start.
    asks = rows is not None and not says.off and not says.why
    unseen = [ev for ev in there if asks and not seen[ev] and ev not in dead]
    new = [ev for ev, row in seen.items() if asks and row and row[0] and ev not in dead]
    off = [ev for ev, row in seen.items() if asks and row and not row[0] and not row[1] and ev not in dead]  # fmt: skip
    text: list[str] = []
    if never_there:
        text.append(f"{name} is not set up: {', '.join(gone)}.")
    elif differ or gone:
        said = [f"{ev} {how}" for ev, how in differ.items()] + [f"{ev} is not there" for ev in gone]  # fmt: skip
        text.append(f"{name} is not what this version would write: {', '.join(said)}.")
    else:
        text.append(f"{name} has its {len(there)} entries.")
    if cut:
        text.append("A change was cut off, and until it is finished no other entry of the harness can be changed there.")  # fmt: skip
    if dead:
        text.append(f"{', '.join(dead)} no longer starts.")
    silent = [*gone, *dead]
    if says.why and there:
        text.append(f"Codex can't read its file and runs none of them: {says.why.split('hooks.json: ')[-1]}.")  # fmt: skip
    elif says.off and there:
        text.append("All hooks are switched off in Codex.")
    elif rows is None:
        text.append(f"Nobody can say whether they are approved: {says.gone}." if says.gone else "Codex didn't say whether they are approved.")  # fmt: skip
    if (says.why or says.off) and there:
        silent = [*entries]
    if unseen:
        text.append(f"Codex doesn't see {', '.join(unseen)}.")
    if new:
        text.append(f"Not approved in Codex yet: {', '.join(new)}.")
    if off:
        text.append(f"A person has switched off {', '.join(off)} in Codex, and that stays so.")  # fmt: skip
    silent += [ev for ev in (*unseen, *new, *off) if ev not in silent]
    if silent:
        text[-1] += _unheard(family, [ev for ev in entries if ev in silent])
    if not cut and asks:
        text += _until_then({ev: there[ev] for ev in differ if ev not in silent})
    broken = bool(cut or dead or unseen or (gone and not never_there) or (says.why and there))  # fmt: skip
    waits = bool(differ or gone or new or (says.off and there))
    if not broken and not waits:
        if rows is None:
            return Check("agents", code, "unknown", " ".join(text), PUT_IT_THERE if says.gone else "See it in Codex under /hooks.", note=True)  # fmt: skip
        if not off:
            text.append("All of them are approved in Codex.")
        return Check("agents", code, "ok", " ".join(text))
    step = "A person approves each one in Codex under /hooks."
    if says.why and there:
        step = "Correct hooks.json of Codex, then run harness doctor again."
    elif differ or gone:
        step = (
            f"Codex asks you to approve each entry, so no repair changes one. To {'finish' if cut else 'change'} them, run "
            f"{command}, then approve them in Codex under /hooks."
        )
    elif says.off:
        step = "Whoever wants them switches hooks on in Codex."
    elif unseen:
        step = "See in Codex under /hooks what it says of them."
    return Check("agents", code, "you", " ".join(text), step, note=not broken)


def _until_then(
    entries: Mapping[str, tuple[settings.Change, settings.Registration]],
) -> list[str]:
    """What does not work as long as these stay as they are, although Codex runs each of them."""
    other: list[str] = []
    short: list[str] = []
    for ev, (change, wanted) in entries.items():
        new: dict[str, Any] = wanted.entry["hooks"][0]
        limit = _group(change, wanted)["hooks"][0].get("timeout")
        if change.existing != new["command"]:
            other.append(ev)
        elif limit and limit < new["timeout"]:
            short.append(f"{ev} after {limit} seconds")
    text: list[str] = []
    if other:
        text.append(f"{', '.join(other)} starts another version than the installed one, so Codex hears nothing of what is new since.")  # fmt: skip
    if short:
        text.append(f"Codex ends {', '.join(short)}, and hears nothing of it if that is too short.")  # fmt: skip
    return text


def _runtime_check(
    config: paths.HarnessPaths,
    target: hooks.Destination,
    family: Literal["radar", "scale", "compact", "waiting", "handed"],
    repair: bool,
    says: Callable[[], CodexHooks],
) -> tuple[Check, bool]:
    from . import compact

    binary, path, label = target
    acp = binary == "antigravity"
    root = config.state / family
    code = f"hooks.{family}.{binary}.runtime"
    name = f"{label} {family}"
    cli = '"$HOME/.local/bin/harness" '
    # The waiting messages come and go with the radar.
    of = {"waiting": "radar hooks", "radar": "radar hooks", "handed": "handed hooks"}
    command = cli + of.get(family, family)
    fix = cli + "doctor --fix" if acp else command + " add --agent " + binary
    show = command + " show --agent " + binary
    changed = False

    try:
        runtime = installed_runtime(config.home, family)
    except (OSError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) else "launcher_missing"
        return Check(
            "agents",
            code,
            "unknown",
            f"{name} {reason}.",
            "Restore the installed runtime, then run " + fix,
        ), False
    try:
        conf = compact.load(root) if family == "compact" else {}
        events = (
            compact_core.EVENTS
            if family == "compact"
            else events_for(family, acp, binary == "codex")
        )

        def wanted(event: str) -> settings.Registration:
            if family == "compact":
                spec = compact.entry(
                    event, root, conf, (path.parent / "projects").resolve()
                )
            else:
                spec = entry(family, event, root, binary == "codex", acp)
            return bind(spec, runtime)

        def plan(event: str) -> settings.Change:
            return settings.plan(path, root / event, registration=wanted(event))

        plans = {ev: plan(ev) for ev in events}
        absent = not any(c.existing or c.planned_stage for c in plans.values())
        # Only these can be new where the radar is. An entry of theirs somewhere else is no new one.
        astray = family in _BESIDE and marker_name(family).encode() in (
            plans[events[0]].before or b""
        )
        if absent and (family not in _BESIDE or astray):
            return Check(
                "agents", code, "you", f"{name} unexpected registration location.", show
            ), False
        leaving = any(c.leaving for c in plans.values())
        gone = [ev for ev, c in plans.items() if not c.existing]
        if family == "handed" and leaving:
            # Somebody was taking it out, and a repair would bring it back.
            text = f"{name}: taking it out was cut off."
            if gone:
                text += f" Not there: {', '.join(gone)}."
            if any(c.planned_stage for c in plans.values()):
                text += " Until it is finished no other entry of the harness can be changed there."
            step = f"Run {command} remove --agent {binary}. No repair does that."
            return Check("agents", code, "you", text, step), False
        if any(c.disabled or c.status == "moved" for c in plans.values()) or (
            family == "compact" and (root / "disabled").exists()
        ):
            return Check(
                "agents", code, "you", f"{name} disabled or moved.", show
            ), False
        if binary in ASKS_A_PERSON:
            entries = {ev: (change, wanted(ev)) for ev, change in plans.items()}
            return _for_a_person(code, name, family, fix, entries, says()), False
        problems = [
            ev for ev, c in plans.items() if c.status != "current" or c.planned_stage
        ]
        # Of an entry that somebody has copied from another machine only our own record is missing.
        if repair and any(problems or (c.receipt for c in plans.values())):
            with redirect_stdout(io.StringIO()):
                if family == "compact":
                    good = compact.for_home(config, path, "add", False, conf)
                else:

                    def build(
                        ev: str, state: Path, is_codex: bool, acp: bool
                    ) -> settings.Registration:
                        return entry(family, ev, state, is_codex, acp)

                    good = for_home(family, build, config, path, "add", False, acp=acp)
            plans = {ev: plan(ev) for ev in events}
            changed = any(plans[ev].status == "current" for ev in problems)
            if not good or runtime != installed_runtime(config.home, family):
                return Check(
                    "agents",
                    code,
                    "you",
                    f"{name} re-registration or provider verification incomplete.",
                    command + " status --agent " + binary,
                ), changed
            problems = [
                ev
                for ev, c in plans.items()
                if c.status != "current" or c.planned_stage
            ]
        if problems:
            return Check(
                "agents",
                code,
                "fix",
                f"{name} missing, interrupted or wrong installed interpreter/module for {', '.join(problems)}.",
                fix,
            ), changed
        return Check(
            "agents",
            code,
            "ok",
            f"{name} {len(events)} installed runtime entries verified.",
        ), changed
    except PROBLEMS:
        return Check(
            "agents",
            code,
            "you",
            f"{name} edited, duplicated or ownership unverified.",
            show,
        ), changed


def _knows_whose(command: str, wanted: settings.Registration) -> bool:
    """Whether an entry of ours says whose hook it is, and starts a version that goes by it. An older one asks what is around
    it, and around a hook of Codex nothing says that it is Codex. Nobody changes an entry there without a person."""
    argv, new = _argv(command), _argv(wanted.entry["hooks"][0]["command"])
    module = Path(argv[6], "harness_core", "vault_take.py")
    return argv[7:] == new[7:] and vault_take.KNOWS_WHOSE.encode() in module.read_bytes()  # fmt: skip


def _codex_elsewhere(config: paths.HarnessPaths, looked: Path) -> list[str]:
    """What else runs Codex here, in a folder that nobody has looked into. T3 can give each account one of its own, and an
    approval counts only for the path of the file that it was given for."""

    def same(folder: str) -> bool:
        path = Path(folder)
        path = config.home.joinpath(*path.parts[1:]) if path.parts[:1] == ("~",) else path  # fmt: skip
        return path.resolve() == looked.resolve()

    usual = config.home / ".codex"
    out = ["~/.codex"] if usual.is_dir() and not same(str(usual)) else []
    file = agent_home(config.home, "T3CODE_HOME") / "userdata/settings.json"
    if not os.path.lexists(file):
        return out
    try:
        said = cast(dict[str, dict[str, Any]], json.loads(file.read_text("utf-8")))
        # How T3 wrote it before it knew more than one account.
        rows = {name: {"driver": name, "config": row} for name, row in said.get("providers", {}).items()}  # fmt: skip
        # A project can switch on an account that is off for all others.
        again = {name for one in said.get("projectSettingsOverrides", {}).values() for name, row in one.get("providerInstances", {}).items() if row.get("enabled")}  # fmt: skip
        for name, row in [*rows.items(), *said.get("providerInstances", {}).items()]:
            conf = cast(dict[str, Any], row.get("config") or {})
            off = False in (row.get("enabled"), conf.get("enabled")) and name not in again  # fmt: skip
            if row.get("driver") != "codex" or off:
                continue
            apart = conf.get("shadowHomePath") or "CODEX_HOME" in json.dumps(row.get("environment"))  # fmt: skip
            apart = apart or (conf.get("setupMode") == "managed" and name != "codex")
            if apart or not same(str(conf.get("homePath") or usual)):
                out.append(f'"{name}" of T3')
    except (*PROBLEMS, AttributeError, TypeError):
        out.append("T3, whose settings can't be read")
    return out


def _card_stays(
    config: paths.HarnessPaths,
    target: hooks.Destination,
    says: Callable[[], CodexHooks],
) -> str | None:
    """Why the file of a card is not taken away from the agent that opened it. Empty if it is, None if nobody can say."""
    acp, event = target.provider == "antigravity", "PostToolUse"
    root = config.state / "waiting"
    wanted = entry("waiting", event, root, target.provider == "codex", acp)
    try:
        change = settings.plan(target.path, root / event, registration=wanted)
    except PROBLEMS:
        return "the hook for it was edited, or its file can't be read"
    if not change.existing:
        return "the hook for it is not set up"
    if not _starts(change.existing, "vault_take"):
        return "the hook for it starts a version that is gone, or one that doesn't know the vault yet"
    if not _knows_whose(change.existing, wanted):
        return "the hook for it is an older one that can't tell whose it is"
    matcher = _group(change, wanted).get("matcher", ".*")
    named = [f"mcp__t3-code__{tool}" for tool in (waiting.CARD, waiting.CALLS)]
    if not all(re.search(matcher, name) for name in named):
        return "the hook for it is an older one that doesn't run after each card"
    if change.disabled:
        return "all hooks are switched off"
    if target.provider not in ASKS_A_PERSON:
        return ""
    codex_says = says()
    if codex_says.rows is None:
        return None
    if codex_says.off or codex_says.why:
        return "it runs no hooks at all"
    if (row := codex_says.rows.get(place(change, wanted))) is None:
        return "it doesn't see the hook for it"
    if row[0]:
        return "nobody has approved the hook for it"
    return "" if row[1] else "a person has switched off the hook for it"


def _cards(
    config: paths.HarnessPaths,
    target: hooks.Destination,
    says: Callable[[], CodexHooks],
) -> Check:
    """Whether an agent in `never` of vault.toml really gets no value out of a card that it opens. A person has said so, and
    only one hook sees to it. So this counts, also where only a person can put it right. Of Codex it says that all is well
    only if Codex itself has said so, for each folder in which it can run here."""
    # Several profiles of T3 can have Antigravity, and each has a line of its own.
    which = [target.provider, *target.name.split("T3 Antigravity ")[1:]]
    check = partial(Check, "agents", f"vault.never.{'.'.join(which)}")
    why, name = _card_stays(config, target, says), target.name
    others = _codex_elsewhere(config, target.path.parent) if target.provider == "codex" else []  # fmt: skip
    if why == "" and not others:
        text = f"{name} gets no value out of a card that it opens."
        if target.provider in ASKS_A_PERSON:
            text += " That counts for threads begun since the hook was approved: one that was open before runs without it until Codex starts anew."  # fmt: skip
        return check("ok", text)
    apart = f" Nobody has looked into the folder of {' and '.join(others)}." if others else ""  # fmt: skip
    if why == "":
        text = f"Nobody knows whether {name} can read what a person types into a card that it opens. In {target.path.parent} it can't.{apart}"  # fmt: skip
        return check("unknown", text, "Type no password into a card of Codex there.")  # fmt: skip
    add = f'"$HOME/.local/bin/harness" radar hooks add --agent {target.provider}'
    if target.provider in ASKS_A_PERSON:
        add += ", then approve them in Codex under /hooks"
    if why is None:
        because = says().gone
        text = f"Nobody knows whether {name} can read what a person types into a card that it opens: {because or "it didn't say whether the hook for it is approved"}.{apart}"  # fmt: skip
        return check("unknown", text, PUT_IT_THERE if because else "See it in Codex under /hooks.")  # fmt: skip
    text = f"{name} CAN READ what a person types into a card that it opens, although it is to get no value (never in vault.toml): {why}.{apart}"  # fmt: skip
    return check("you", text, f"Type no password there until this is put right. Run {add}.")  # fmt: skip


def _nowhere(config: paths.HarnessPaths, provider: str) -> Check:
    """The same for one that has no folder where the doctor looks. Nothing holds it back once it runs here."""
    binary = {"antigravity": "agy"}.get(provider, provider)
    others = _codex_elsewhere(config, agent_home(config.home, "CODEX_HOME")) if provider == "codex" else []  # fmt: skip
    text = f"Nobody knows whether {provider} can read what a person types into a card that it opens (never in vault.toml): it has no folder where the doctor looks."  # fmt: skip
    if others:
        text += f" There is {' and '.join(others)}."
    step = f'Once it runs here, run "$HOME/.local/bin/harness" radar hooks add --agent {provider} before anybody types a password into its cards.'  # fmt: skip
    return Check("agents", f"vault.never.{provider}", "unknown", text, step, note=not (others or shutil.which(binary)))  # fmt: skip


def active_homes(config: paths.HarnessPaths) -> list[hooks.Destination]:
    """The installer and the doctor cover Claude, Codex and only the Antigravity profiles managed by T3."""
    return [one for one in hooks.destinations(config) if one.provider != "antigravity" or one.name.startswith("T3 Antigravity ")]  # fmt: skip


def inspect_runtime_hooks(
    config: paths.HarnessPaths,
    *,
    repair: bool = False,
    probe: Callable[[Path], CodexHooks] | None = None,
) -> tuple[list[Check], list[str]]:
    """Inspect opted-in homes only. Registration verification does not grant provider trust.

    A repair changes nothing where a person has to approve it (`ASKS_A_PERSON`). There it says what differs, and which
    command changes that."""
    checks: list[Check] = []
    changes: list[str] = []
    try:
        homes = active_homes(config)
    except PROBLEMS:
        return [
            Check(
                "agents",
                "hooks.discovery",
                "unknown",
                "Cannot inspect hook homes.",
                "Check the configured provider directories.",
            )
        ], []
    # Asked at most once for each home, and only if something of ours stands there.
    ask = cache(probe or partial(ask_codex, config))
    for target in homes:
        says = partial(ask, target.path.parent)
        installed = runs_from_installed(config, Path(__file__))
        if installed:
            checks.append(loss_check(config, target, says))
        if not os.path.lexists(target.path):
            continue
        try:
            if target.path.is_symlink() or not target.path.is_file():
                raise ValueError
            text = target.path.read_text(encoding="utf-8-sig")
        except PROBLEMS:
            checks.append(
                Check(
                    "agents",
                    "hooks.settings",
                    "unknown",
                    f"{target.name} settings unreadable.",
                    "Review the provider settings file.",
                )
            )
            continue
        if any(mark in text for mark in _GUARDS):
            # Only said. Nothing here moves an entry, because in Codex its place decides what a person has approved.
            checks.append(Check("agents", f"hooks.guard.{target.provider}", "you", f"{target.name} still has an entry of a guard that is gone: {target.path}", "Take it out by hand, and in Codex leave an empty group in its place.", note=True))  # fmt: skip
        if not installed and marker_name("loss") in text:
            checks.append(loss_check(config, target, says))
        for family in ("radar", "waiting", "scale", "compact", "handed"):
            if family == "compact" and target.provider != "claude":
                continue
            if family == "handed" and target.provider == "claude":
                continue
            if family != "waiting" and f"{listener.MARK}-SessionStart" in text:
                continue
            there = {one for one in ("radar", "listener", family) if f"agent-harness-{one}-" in text or f"from harness_core.{one} import hook" in text}  # fmt: skip
            # These two belong where the radar is. Without it, entries of theirs can be left.
            if not there or (family not in _BESIDE and family not in there):  # fmt: skip
                continue
            check, changed = _runtime_check(config, target, family, repair, says)
            checks.append(check)
            if changed:
                changes.append(
                    f"Re-registered {target.name} {family} hooks with the installed runtime."
                )
        if installed:
            from .listener import check as asks

            checks.append(asks(config, target, repair, says))
    try:
        never = vault_rules.lists(config)["never"]
    except HarnessError:
        text = "Nobody knows which agents are to get no value: vault.toml can't be read, or has something in it that isn't known."  # fmt: skip
        checks.append(Check("agents", "vault.never", "you", text, f"Correct {config.vault_toml}."))  # fmt: skip
        never = ()
    for target in homes:
        if target.provider in never:
            checks.append(_cards(config, target, partial(ask, target.path.parent)))
    seen = {target.provider for target in homes}
    checks += [_nowhere(config, one) for one in ("claude", "codex", "antigravity") if one in never and one not in seen]  # fmt: skip
    return checks, changes
