"""Isolated workspace hook adapter and shared hook response emission."""

import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any, cast

EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "PreToolUse")
ACP_EVENTS = ("SessionStart", "PreInvocation", "PreToolUse")
STALE = "Workspace hook needs review. Run harness hooks status in the workspace."
# Read exactly the bytes reviewed, including for Python hooks that depend on __file__.
# Never import from the workspace or run a command found in an event or settings.
RUN = """import hashlib,sys
from pathlib import Path
path,expected,*rest=sys.argv[1:]
source=Path(path).read_bytes()
if hashlib.sha256(source).hexdigest()!=expected: sys.exit(3)
sys.argv=[path,*rest]
exec(compile(source,path,'exec'),{'__file__':path,'__name__':'__main__'})
"""

type Object = dict[str, Any]


def native_session(session: object) -> str:
    from harness_core.actor import native_markers

    if isinstance(session, str) and session.strip():
        return session.strip()
    return next((value for _, value in native_markers()), "")


def emit(hook: str, payload: Any, reply: Object | str) -> None:
    """Count only text actually emitted, including plain PreCompact instructions."""
    print(reply if isinstance(reply, str) else json.dumps(reply), flush=True)
    record_hook(hook, payload, reply)


def record_hook(
    hook: str, payload: Any, reply: Object | str = "", *, skipped_busy: bool = False
) -> None:
    if not reply and not skipped_busy:
        return
    try:
        if isinstance(reply, str):
            size = len(reply)
        else:
            size = len(reply.get("hookSpecificOutput", {}).get("additionalContext", ""))
            size += len(reply.get("systemMessage", ""))
            for step in reply.get("injectSteps", []):
                size += len(step.get("systemMessage", {}).get("systemMessage", ""))
        if not size and not skipped_busy:
            return
        record_texts(payload, [(hook, size)], skipped_busy)
    except Exception:
        print("Harness hook text count unavailable.", file=sys.stderr)


def record_texts(
    payload: Any, sizes: list[tuple[str, int]], skipped_busy: bool = False
) -> None:
    """All texts of one answer share the same workspace and transaction."""
    try:
        from harness_core import paths, radar, telemetry

        data = cast(Object, payload) if isinstance(payload, dict) else {}
        sid = native_session(data.get("conversationId") or data.get("session_id"))
        label = hashlib.sha256(sid.encode()).hexdigest() if sid else "unattributed"
        config = paths.resolve()
        workspace = radar.resolve_workspace(Path(data.get("cwd") or os.getcwd()))
        actor = radar.Actor(label, "hook", False)
        kind = "hook_busy" if skipped_busy else "hook_text"
        # The clock speaks after every step. As events of their own its words were three quarters of all telemetry, so it has one a day.
        rows = [dict(kind=kind, rule=hook, count=size, one=hook == "clock") for hook, size in sizes]  # fmt: skip
        telemetry.record_many(config, workspace, actor, rows, strict=True)
    except Exception:
        print("Harness hook text count unavailable.", file=sys.stderr)


def identity(path: Path) -> str:
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def read_source(path: Path) -> bytes:
    st = path.lstat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.geteuid()
        or path != path.resolve(strict=True)
    ):
        raise ValueError
    return path.read_bytes()


def owner(cwd: Path, roots: list[str]) -> Path | None:
    """Stop at the first project boundary, including an unapproved nested checkout."""
    if not cwd.is_absolute():
        return None
    cwd = cwd.resolve()
    allowed = set(roots)
    for folder in (cwd, *cwd.parents):
        if str(folder) in allowed:
            return folder
        if os.path.lexists(folder / ".git"):
            break
    return None


def context(event: str, acp: bool, message: str) -> Object:
    if not message:
        return {}
    if acp:
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    return {
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": message}
    }


def deny(acp: bool, message: str) -> Object:
    if acp:
        return {"decision": "deny", "reason": message}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        }
    }


def guard_input(data: Object, acp: bool, cwd: Path) -> Object:
    if acp:
        call: Object = data["toolCall"]
        name = call["name"]
        fields: Object = call["args"]
        if name in ("run_command", "run_shell_command", "execute_command"):
            name = "Bash"
            fields = {
                "command": fields.get("CommandLine")
                or fields.get("command")
                or fields.get("cmd"),
                "cwd": fields.get("Cwd") or fields.get("cwd") or fields.get("workdir"),
            }
            if not fields["command"]:
                raise ValueError
        elif name in (
            "write_file",
            "edit_file",
            "write_to_file",
            "replace_file_content",
            "multi_replace_file_content",
        ):
            name = "Write"
            fields = {
                "file_path": fields.get("Path")
                or fields.get("TargetFile")
                or fields.get("file_path")
                or fields.get("path")
            }
            if not fields["file_path"]:
                raise ValueError
    else:
        name = data["tool_name"]
        if not isinstance(data["tool_input"], dict):
            raise ValueError
        fields = cast(Object, data["tool_input"])
    if not isinstance(name, str):
        raise ValueError
    # Forward only fields needed by a path/command guard, never a document or its contents.
    keep = (
        "file_path",
        "notebook_path",
        "path",
        "cwd",
        "workdir",
        "command",
        "cmd",
        "input",
        "patch",
    )
    return {
        "hook_event_name": "PreToolUse",
        "cwd": str(cwd),
        "tool_name": name,
        "tool_input": {k: fields[k] for k in keep if k in fields},
    }


def execute(entry: Object, event: Object, cwd: Path) -> Object:
    import signal
    import subprocess

    path = Path(entry["path"])
    if path != path.resolve(strict=True) or not path.is_file():
        raise ValueError
    env = {
        k: os.environ[k]
        for k in (
            "HOME",
            "LANG",
            "LC_ALL",
            "T3CODE_THREAD_ID",
            "T3CODE_HOME",
            "XDG_STATE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
        )
        if k in os.environ
    }
    env["PATH"] = os.defpath
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", RUN, str(path), entry["sha256"]],
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            # Leave time in the provider's 10 s hook budget for translation and teardown.
            stdout, _ = child.communicate(json.dumps(event).encode(), timeout=8)
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
    if child.returncode:
        raise ValueError
    output = json.loads(stdout or b"{}")
    if not isinstance(output, dict):
        raise ValueError
    return cast(Object, output)


def record(base: Path, folder: Path, provider: str, event: str, result: str) -> None:
    # No thread, tool, message, arguments or project path. Coalesce successful calls
    # so a busy agent does not rewrite a health file on every tool invocation.
    target = base / "seen" / f"{provider}-{identity(folder)}-{event}"
    temp = None
    created = None
    try:
        try:
            if (
                time.time() - target.stat().st_mtime < 60
                and target.read_text() == result
            ):
                return
        except FileNotFoundError:
            pass
        # Match the owned-temp sweep on hook sync. A dead writer's PID can recur.
        temp = target.with_name(f".{target.name}.{os.urandom(8).hex()}.tmp")
        with temp.open("x") as f:
            created = os.fstat(f.fileno())
            f.write(result)
        if not os.path.samestat(created, temp.lstat()):
            raise OSError("inbox staging changed")
        os.replace(temp, target)
    except OSError as exc:
        print(
            f"warning inbox health write failed ({type(exc).__name__})", file=sys.stderr
        )
        if created is not None and temp is not None:
            try:
                if os.path.samestat(created, temp.lstat()):
                    # harness: allow-private-unlink Exclusive staging file under the private inbox/seen state, checked by inode.
                    temp.unlink()
            except FileNotFoundError:
                return
            except OSError as cleanup:
                print(
                    f"warning inbox health cleanup failed ({type(cleanup).__name__})",
                    file=sys.stderr,
                )


def handle(
    base: Path, policy: Object, provider: str, event: str, data: Object, profile: str
) -> Object:
    acp = provider == "antigravity"
    if (
        event not in (ACP_EVENTS if acp else EVENTS)
        or data.get("hookEventName" if acp else "hook_event_name") != event
    ):
        return {}
    raw = data.get("cwd")
    if not isinstance(raw, str) or not os.path.isabs(raw):
        return {}
    cwd = Path(raw).resolve()
    folder = owner(cwd, policy["roots"])
    if folder is None:
        return {}
    if acp:
        spaces: list[str] = data.get("workspacePaths") or []
        if spaces and not any(
            owner(Path(p), policy["roots"]) == folder for p in spaces
        ):
            return {}
    elif owner(Path.cwd(), policy["roots"]) != folder:
        return {}
    import subprocess

    check = event == "PreToolUse"
    try:
        if event in policy["native"].get(str(folder), {}).get(provider, []):
            record(base, folder, profile, event, "native")
            return {}
        if check:
            request = guard_input(data, acp, cwd)
        else:
            if (
                not os.environ.get("T3CODE_THREAD_ID", "").strip()
                or data.get("agent_id")
                or acp
                and data.get("rootConversationId")
                and data.get("rootConversationId") != data.get("conversationId")
            ):
                return {}
            translated = event
            if event == "PreInvocation":
                translated = (
                    "UserPromptSubmit"
                    if data.get("invocationNum") == 0
                    else "PostToolUse"
                )
            request = {"hook_event_name": translated}
        output = execute(policy["guard" if check else "inbox"], request, cwd)
        body: Object = output.get("hookSpecificOutput", {})
        if output and (
            not body or body.get("hookEventName") != request["hook_event_name"]
        ):
            raise ValueError
        if check:
            if not body:
                reply = {}
            elif body.get("permissionDecision") == "deny":
                reply = deny(acp, body.get("permissionDecisionReason") or STALE)
            else:
                raise ValueError
        else:
            content = body.get("additionalContext", "")
            if not isinstance(content, str):
                raise ValueError
            reply = context(event, acp, content)
        record(base, folder, profile, event, "observed")
        return reply
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        record(base, folder, profile, event, "failed")
        return deny(acp, STALE) if check else context(event, acp, STALE)


def main() -> None:
    _, base_name, expected, provider, event, profile = sys.argv
    base = Path(base_name)
    acp = provider == "antigravity"
    reply: Object = {}
    payload: object = None
    try:
        raw = read_source(base / "approval.json")
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError
        policy = json.loads(raw)
        payload = json.load(sys.stdin.buffer)
        if isinstance(payload, dict):
            reply = handle(
                base, policy, provider, event, cast(Object, payload), profile
            )
        if reply and event != "PreToolUse" and "library" in policy:
            # Only the approved adapter can load telemetry after reader execution.
            sys.path.append(policy["library"])
    except OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError:
        # The launcher already scoped this invocation to the reviewed workspace.
        reply = (
            deny(acp, STALE) if event == "PreToolUse" else context(event, acp, STALE)
        )
    if acp or reply:
        emit("inbox", payload, reply)


if __name__ == "__main__":
    main()
