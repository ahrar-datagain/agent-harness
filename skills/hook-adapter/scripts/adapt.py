"""Translate one reviewed context reminder. No provider settings are read or written."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import sys
from pathlib import Path
from typing import Any

PROVIDERS = ("claude", "codex", "antigravity")
START = "SessionStart"
SUBMIT = "UserPromptSubmit"
AFTER = "PostToolUse"
BEFORE = "PreInvocation"
EDITS = {
    "claude": ("Edit", "MultiEdit", "Write"),
    "codex": ("apply_patch",),
    "antigravity": ("write_file", "edit_file"),
}


class Manual(Exception):
    """Fixed explanations only. Never copy input or command text into an error."""


def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def require(ok: object) -> None:
    if not ok:
        raise ValueError


def one(value: Any) -> Any:
    require(isinstance(value, (list, dict)) and len(value) == 1)
    return next(iter(value))


def text(value: Any) -> str:
    require(isinstance(value, str) and value.strip() and value.isprintable())
    return value


def matcher(provider: str) -> str:
    names = EDITS[provider]
    return "^" + (names[0] if len(names) == 1 else "(" + "|".join(names) + ")") + "$"


def source(provider: str, fragment: dict[str, Any]) -> tuple[str, int]:
    require(isinstance(fragment, dict))
    if provider == "antigravity":
        spec = fragment[one(fragment)]
    else:
        require(set(fragment) == {"hooks"})
        spec = fragment["hooks"]
    require(isinstance(spec, dict))
    if "enabled" in spec:
        if spec["enabled"] is not True:
            raise Manual("A disabled hook must stay disabled.")
        spec = {k: v for k, v in spec.items() if k != "enabled"}
    event = one(spec)
    groups = spec[event]
    require(isinstance(groups, list))
    group = one(groups)
    require(isinstance(group, dict))
    if event not in (START, SUBMIT, AFTER):
        raise Manual("This lifecycle event needs a provider-specific adapter.")
    if provider == "antigravity" and event == SUBMIT:
        raise ValueError
    if provider == "antigravity" and event == START:
        handler = group
    else:
        if set(group) - {"hooks", "matcher"}:
            raise Manual("Preserve the source filters in a custom adapter.")
        rule = group.get("matcher", "")
        if event == AFTER:
            if rule != matcher(provider):
                raise Manual(
                    "The edit matcher must be mapped explicitly without widening its scope."
                )
        elif rule:
            raise Manual(
                "A filtered lifecycle event cannot become an unfiltered event."
            )
        require(isinstance(group.get("hooks"), list))
        handler = one(group["hooks"])
    require(isinstance(handler, dict))
    if (
        set(handler) - {"type", "command", "timeout"}
        or handler.get("type") != "command"
    ):
        raise Manual(
            "Keep extra handler conditions, timing and side effects under manual review."
        )
    require(isinstance(handler.get("command"), str) and handler["command"].strip())
    timeout = handler.get("timeout")
    if type(timeout) is not int or timeout <= 0:
        raise Manual(
            "Supply the confirmed timeout in seconds. Provider defaults differ."
        )
    return event, timeout


def registration(
    name: str, provider: str, event: str, message: str, timeout: int, *, defer: bool
) -> dict[str, Any]:
    acp = provider == "antigravity"
    if acp and event == SUBMIT:
        raise Manual(
            "A model invocation is different from a user prompt. Agree on a trigger first."
        )
    if acp and event == AFTER and not defer:
        raise Manual(
            "This target can only deliver edit feedback at the next invocation. Review that delay first."
        )
    timing = "next_invocation" if acp and event == AFTER else "native"

    def handler(stage: str) -> dict[str, Any]:
        cmd = shlex.join(
            [
                str(Path(sys.executable).resolve()),
                "-I",
                "-S",
                "-B",
                str(Path(__file__).resolve()),
                "emit",
                provider,
                stage,
                name,
                "--message=" + message,
            ]
        )
        return {"type": "command", "command": cmd, "timeout": timeout}

    groups: dict[str, Any] = {}
    if event == AFTER:
        groups[AFTER] = [{"matcher": matcher(provider), "hooks": [handler(AFTER)]}]
        if acp:
            groups[BEFORE] = [handler(BEFORE)]
    else:
        groups[event] = [handler(event) if acp else {"hooks": [handler(event)]}]
    return {"timing": timing, "fragment": {name if acp else "hooks": groups}}


def preview(data: dict[str, Any], targets: list[str], defer: bool) -> dict[str, Any]:
    require(set(data) == {"name", "provider", "behavior", "message", "fragment"})
    provider = data["provider"]
    name = text(data["name"])
    require(provider in PROVIDERS and re.fullmatch(r"[a-z][a-z0-9_-]*", name))
    require(provider not in targets and len(set(targets)) == len(targets))
    if data["behavior"] != "fixed_reminder":
        raise Manual(
            "Only fixed context is portable here. Inspect the original logic and draft a custom handler."
        )
    message = text(data["message"])
    event, timeout = source(provider, data["fragment"])
    if provider == "antigravity" and event == AFTER:
        raise Manual(
            "An edit event alone cannot establish what the next invocation delivers."
        )
    drafts, manual = {}, {}
    for target in targets:
        try:
            drafts[target] = registration(
                name, target, event, message, timeout, defer=defer
            )
        except Manual as err:
            manual[target] = str(err)
    return {
        "source_event": event,
        "drafts": drafts,
        "manual": manual,
        "installed": False,
    }


def queued(name: str, message: str, session: object, put: bool) -> bool:
    """Coalesce edit reminders without retaining tool data, paths, prompts or raw IDs."""
    require(isinstance(session, str) and session.strip())
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    require(base.is_absolute())
    folder = base / "agent-harness" / "hook-adapter"
    if put:
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        key = hashlib.sha256(json.dumps([name, message, session]).encode()).hexdigest()
        if put:
            try:
                os.close(
                    os.open(
                        key,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=fd,
                    )
                )
            except FileExistsError:
                pass
            return False
        try:
            info = os.stat(key, dir_fd=fd, follow_symlinks=False)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_size == 0
                and info.st_nlink == 1
            )
            os.unlink(key, dir_fd=fd)
            return True
        except FileNotFoundError:
            return False
    finally:
        os.close(fd)


def emit(
    provider: str, event: str, name: str, message: str, data: dict[str, Any]
) -> dict[str, Any]:
    acp = provider == "antigravity"
    if data.get("hookEventName" if acp else "hook_event_name") != event:
        return {}
    if event == AFTER:
        tool = data.get("toolCall", {}).get("name") if acp else data.get("tool_name")
        if tool not in EDITS[provider] or data.get("error"):
            return {}
    if acp:
        if event in (AFTER, BEFORE):
            if not queued(name, message, data.get("conversationId"), event == AFTER):
                return {}
        elif event != START:
            return {}
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    if event not in (START, SUBMIT, AFTER):
        return {}
    return {
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": message}
    }


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="action", required=True)
    draft = modes.add_parser("preview")
    draft.add_argument("--target", choices=PROVIDERS, action="append", required=True)
    draft.add_argument("--allow-deferred", action="store_true")
    adapter = modes.add_parser("emit")
    adapter.add_argument("provider", choices=PROVIDERS)
    adapter.add_argument("event", choices=(START, SUBMIT, AFTER, BEFORE))
    adapter.add_argument("name")
    adapter.add_argument("--message", required=True)
    args = cli.parse_args()
    try:
        data = json.loads(sys.stdin.buffer.read().decode(), object_pairs_hook=unique)
        require(isinstance(data, dict))
        if args.action == "emit":
            result = emit(
                args.provider, args.event, text(args.name), text(args.message), data
            )
            print(json.dumps(result))
            return 0
        result = preview(data, args.target, args.allow_deferred)
        print(json.dumps(result, indent=2))
        return 3 if result["manual"] else 0
    except Manual as err:
        print(json.dumps({"installed": False, "manual": str(err), "drafts": {}}))
        return 3
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        RecursionError,
        OverflowError,
    ):
        print(
            "Invalid fragment, event or local state. No provider settings changed.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
