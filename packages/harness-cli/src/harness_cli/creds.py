"""CLI for the scoped Harness credential vault with 90-day inactivity auto-deletion."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from harness_core import creds, paths
from harness_core.errors import HarnessError


def parser(command: str = argparse.REMAINDER) -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="harness creds",
        description="Manage Harness-scoped credentials and vault references with 90-day inactivity expiry. Never prints secrets.",
        allow_abbrev=False,
    )
    sub = root.add_subparsers(dest="action", required=True)

    p_put = sub.add_parser(
        "put",
        help="Save a credential from a file/stdin or store an external vault reference.",
        allow_abbrev=False,
    )
    p_put.add_argument("name")
    p_put.add_argument("--scope", required=True)
    p_put.add_argument("--label", required=True)
    src = p_put.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--from-file",
        type=Path,
        help="Read secret bytes from a private file (e.g., from T3 request_secret delivery=file).",
    )
    src.add_argument(
        "--from-stdin",
        action="store_true",
        help="Read secret bytes from stdin.",
    )
    src.add_argument(
        "--ref",
        help="Store an external vault reference URI only (zero secret bytes stored).",
    )
    p_put.add_argument("--ttl-days", type=int, default=creds.DEFAULT_TTL_DAYS)
    p_put.add_argument(
        "--backend",
        choices=(
            "auto",
            "macos-keychain",
            "secret-service",
            "openssl-sealed",
            "reference",
        ),
        default="auto",
    )

    p_has = sub.add_parser(
        "has",
        help="Check whether an active credential exists (prunes 90-day inactive entries first).",
        allow_abbrev=False,
    )
    p_has.add_argument("name")
    p_has.add_argument("--scope")

    p_list = sub.add_parser(
        "list",
        help="List active Harness-managed credential metadata (never secret values).",
        allow_abbrev=False,
    )
    p_list.add_argument("--scope")

    p_status = sub.add_parser(
        "status",
        help="Show available vault backend and active Harness-managed credential counts.",
        allow_abbrev=False,
    )
    p_status.add_argument("--scope")

    p_del = sub.add_parser(
        "delete",
        help="Delete one named Harness-managed credential.",
        allow_abbrev=False,
    )
    p_del.add_argument("name")

    sub.add_parser(
        "prune",
        help="Delete Harness-managed credentials inactive for >= their TTL (default 90 days).",
        allow_abbrev=False,
    )

    p_exec = sub.add_parser(
        "exec",
        help="Run a command with an active credential injected via ephemeral 0600 file or env var.",
        allow_abbrev=False,
    )
    p_exec.add_argument("name")
    mode = p_exec.add_mutually_exclusive_group()
    mode.add_argument("--env", dest="env_var", help="Expose secret in this env var.")
    mode.add_argument(
        "--file-env",
        default="HARNESS_CRED_FILE",
        help="Env var holding path to ephemeral 0600 secret file (default: HARNESS_CRED_FILE).",
    )
    p_exec.add_argument("--timeout", type=float, default=120.0)
    p_exec.add_argument("command", nargs=command)

    return root


def split(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """What is for us, and the command behind the first ``--``."""
    said = [*argv]
    at = said.index("--") if "--" in said else len(said)
    return said[:at], said[at + 1 :]


def run(argv: Sequence[str]) -> int:
    """Options behind the name are ours too if a `--` ends them. Without one they belong to the command."""
    args = parser().parse_args(argv)
    if args.action == "exec":
        ours, command = split(argv)
        said, strange = parser("*").parse_known_args(ours)
        if command and not strange and not said.command:
            args = said
            args.command = command
        elif args.command[:1] == ["--"]:
            args.command = args.command[1:]
    conf = paths.resolve()
    try:
        if args.action == "put":
            secret_bytes: bytes | None = None
            if args.from_file is not None:
                secret_bytes = args.from_file.read_bytes()
            elif args.from_stdin:
                secret_bytes = sys.stdin.buffer.read()
            result = creds.put(
                conf,
                args.name,
                scope=args.scope,
                label=args.label,
                secret_bytes=secret_bytes,
                ref=args.ref,
                ttl_days=args.ttl_days,
                backend=args.backend,
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.action == "has":
            result = creds.has(conf, args.name, scope=args.scope)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["exists"] else 3
        if args.action == "list":
            result = creds.list_all(conf, scope=args.scope)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.action == "status":
            listed = creds.list_all(conf, scope=args.scope)
            try:
                backend = creds.detect_backend("auto")
            except HarnessError:
                backend = "reference-only"
            print(
                json.dumps(
                    {
                        "default_backend": backend,
                        "default_ttl_days": creds.DEFAULT_TTL_DAYS,
                        "active_count": len(listed["credentials"]),
                        "pruned_expired": len(listed["pruned_expired"]),
                    },
                    sort_keys=True,
                )
            )
            return 0
        if args.action == "delete":
            result = creds.delete(conf, args.name)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.action == "prune":
            pruned = creds.prune_expired(conf)
            print(json.dumps({"pruned": pruned, "count": len(pruned)}, sort_keys=True))
            return 0
        if args.action == "exec":
            return creds.exec_with_credential(
                conf,
                args.name,
                list(args.command),
                env_var=args.env_var,
                file_env=args.file_env,
                timeout=args.timeout,
            )
        return 2
    except (HarnessError, OSError, ValueError) as exc:
        code = exc.code if isinstance(exc, HarnessError) else "creds_error"
        print(json.dumps({"code": code}), file=sys.stderr)
        return 3
