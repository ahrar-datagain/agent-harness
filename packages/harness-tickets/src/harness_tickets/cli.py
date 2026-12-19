"""One request per invocation. A separate local worker owns the service connection."""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import uuid
from collections.abc import Sequence
from contextlib import suppress
from typing import Any, Never, cast

PROJECT = r"[A-Z][A-Z0-9]{1,9}"
ISSUE = PROJECT + r"-[1-9][0-9]*"
LOCAL_KEY = rf"({PROJECT})-LOCAL-([a-f0-9]{{32}})-([1-9][0-9]*)"
WRITES = {"setup", "create", "edit", "move", "comment", "link"}
PAGES = {"projects", "list", "mine", "comments", "history", "links"}
PROJECT_COMMANDS = {"project", "list", "mine", "create", "init", "setup", "config"}


class Usage(ValueError):
    """The CLI never echoes invalid arguments or document contents."""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise Usage


def parser() -> Parser:
    p = Parser(
        prog="harness tk",
        allow_abbrev=False,
        description="Work with your team's ticket service. Output is JSON.",
        epilog="Use harness tk coverage PROJECT for proof gaps and scoped references, tk inbox PROJECT --kind milestones for milestones, tk deadlines PROJECT for dates, tk brief ISSUE for current work, tk investigation ISSUE for authorized metadata, tk artifacts ISSUE to find a file, tk handoff ISSUE to share context and tk progress ISSUE for selected steps. In enrolled workspaces use tk refresh ISSUE to select a live issue, or tk current to display the last local receipt.",
    )
    sub = p.add_subparsers(dest="action", required=True)
    for name, description in (
        ("probe", "check a server without a key"),
        ("doctor", "verify configuration, workspace and permissions"),
        ("projects", "list accessible projects"),
        ("project", "read project details"),
        ("init", "print the server's project preset for review"),
        ("setup", "preview a versioned project configuration from JSON on stdin"),
        ("config", "read the current project configuration"),
        ("list", "list project issues, or saved text records with --local"),
        ("mine", "list project issues assigned to you"),
        ("view", "read an issue and its version"),
        ("history", "read issue history"),
        ("comments", "read issue comments"),
        ("links", "read issue links"),
        ("transitions", "read available transitions"),
        ("create", "create from JSON on stdin, saving locally if the service is down"),
        ("edit", "change fields from JSON on stdin"),
        ("move", "apply a transition"),
        ("comment", "add a comment from text on stdin"),
        ("link", "link two issues"),
    ):
        cmd = sub.add_parser(name, help=description, allow_abbrev=False)
        if name == "probe":
            cmd.add_argument("origin", metavar="HTTPS_ORIGIN")
        elif name not in ("doctor", "projects"):
            cmd.add_argument(
                "key", metavar="PROJECT" if name in PROJECT_COMMANDS else "ISSUE"
            )
        if name in PAGES:
            cmd.add_argument("--cursor", help="the previous page's next value")
            cmd.add_argument(
                "--page-size", type=int, default=200, help="1 to 200 rows per request"
            )
        if name in ("list", "view", "projects"):
            cmd.add_argument(
                "--local",
                nargs="?",
                const="current",
                choices=("current", "offline"),
                help="read saved text only. Use --local offline for records made before connecting",
            )
        if name == "list":
            cmd.add_argument(
                "--date",
                metavar="YYYY-MM-DD",
                help="local tickets created on this calendar date",
            )
            cmd.add_argument(
                "--zone",
                metavar="IANA_ZONE",
                help="time zone for --date (default: system)",
            )
        if name == "create":
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument(
                "--local",
                action="store_true",
                help="save a private text record without contacting the service",
            )
            mode.add_argument(
                "--require-service",
                action="store_true",
                help="require a remote result, without local fallback",
            )
        if name == "init":
            cmd.add_argument("--name")
            cmd.add_argument("--preset", default="lanes@1")
        if name in ("setup", "edit", "move"):
            cmd.add_argument(
                "--version",
                required=True,
                type=int,
                help="version you read, 0 only for a new project",
            )
        if name == "setup":
            cmd.add_argument(
                "--apply", action="store_true", help="apply the reviewed configuration"
            )
        if name == "move":
            cmd.add_argument("transition")
            cmd.add_argument(
                "--details",
                action="store_true",
                help="read comment and fields as one JSON object from stdin",
            )
        if name == "link":
            cmd.add_argument("relation")
            cmd.add_argument("to", metavar="ISSUE")
        if name == "comment":
            cmd.add_argument("--kind")
        if name in WRITES:
            cmd.add_argument(
                "--request-id",
                type=uuid.UUID,
                help="repeat this operation with the same UUID after a transport failure",
            )
    return p


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Usage
    return obj


def request(argv: Sequence[str]) -> dict[str, Any]:
    flags = [x.partition("=")[0] for x in argv if x.startswith("--")]
    if len(flags) != len(set(flags)):
        raise Usage
    data = vars(parser().parse_args(argv))
    name = data["action"]
    if any(isinstance(v, str) and not v.strip() for v in data.values()):
        raise Usage
    if name in PAGES and not 1 <= data["page_size"] <= 200:
        raise Usage
    if "key" in data:
        pattern = PROJECT if name in PROJECT_COMMANDS else ISSUE
        if name == "view" and re.fullmatch(LOCAL_KEY, data["key"]):
            data["local"] = data["local"] or "current"
        elif not re.fullmatch(pattern, data["key"]) or name == "view" and data["local"]:
            raise Usage
    if name == "list" and (
        data["date"] and not data["local"] or data["zone"] and not data["date"]
    ):
        raise Usage
    if name == "link" and not re.fullmatch(ISSUE, data["to"]):
        raise Usage
    if "version" in data and data["version"] < (0 if name == "setup" else 1):
        raise Usage
    if name == "init" and not re.fullmatch(
        r"[a-z][a-z0-9_-]*(@[1-9][0-9]*)?", data["preset"]
    ):
        raise Usage
    if name in WRITES:
        data["request_id"] = str(data["request_id"] or uuid.uuid4())
    if name in ("setup", "create", "edit", "comment") or data.get("details"):
        if sys.stdin.isatty():
            raise Usage
        raw = sys.stdin.read()
        if not raw.strip():
            raise Usage
        if name == "comment":
            data["body"] = {
                "body": raw,
                **({"kind": data["kind"]} if data["kind"] else {}),
            }
        else:
            body: Any = json.loads(raw, object_pairs_hook=unique)
            if type(body) is not dict or not body:
                raise Usage
            doc = cast(dict[str, Any], body)
            if name == "create" and (
                "project" in doc or "issues" in doc and set(doc) != {"issues"}
            ):
                raise Usage
            if name == "create" and "issues" in doc:
                issues: list[Any] = doc["issues"]
                if (
                    type(issues) is not list
                    or not issues
                    or any(type(row) is not dict or "project" in row for row in issues)
                ):
                    raise Usage
            if name == "move" and set(doc) - {"comment", "fields"}:
                raise Usage
            if name == "setup" and (
                not isinstance(doc.get("project"), dict)
                or doc["project"].get("key") != data["key"]
            ):
                raise Usage
            data["body"] = doc
    return data


def run(argv: Sequence[str]) -> int:
    try:
        job = request(argv)
        payload = json.dumps(job, allow_nan=False).encode()
    except ValueError, RecursionError:
        print(
            "Invalid ticket arguments or input. Run harness tk --help or harness tk <command> --help.",
            file=sys.stderr,
        )
        return 2
    # Forward only location and actor markers. A key, user code and arbitrary
    # interpreter configuration never need to be passed to the worker.
    env = {
        k: os.environ[k]
        for k in (
            "HOME",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "T3CODE_THREAD_ID",
            "CODEX_THREAD_ID",
            "ANTIGRAVITY_CONVERSATION_ID",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDECODE",
        )
        if k in os.environ
    }
    if "request_id" in job:
        print("Request ID", job["request_id"], file=sys.stderr, flush=True)
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-m", "harness_guardd.tickets"],
        stdin=subprocess.PIPE,
        start_new_session=True,
        env=env,
    ) as worker:
        try:
            worker.communicate(payload, timeout=120)
            return worker.returncode if worker.returncode in (0, 1, 2, 3) else 1
        except subprocess.TimeoutExpired:
            print(
                "Ticket service timed out. Check the result before retrying with the same request ID.",
                file=sys.stderr,
            )
            return 3
        finally:
            if worker.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(worker.pid, signal.SIGKILL)
                worker.wait(timeout=5)
