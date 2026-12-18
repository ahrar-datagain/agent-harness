"""Install a reviewed, locally built client for a single workspace. Never send a notice."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from harness_core import files, paths
from harness_core.coordination.delivery import invoke_client
from harness_core.errors import HarnessError


def probe(command: list[str], payload: bytes = b"") -> bytes:
    try:
        return invoke_client(command, payload)
    except OSError, ValueError, subprocess.SubprocessError, HarnessError:
        raise SystemExit(
            "Local client probe failed. Check the exact release tag and the running T3 version. No activation."
        ) from None


def verify_bundle(executable: Path, thread: str, project: str) -> None:
    request = {"projectId": project, "threadId": thread, "inspect": True}
    page = {"projectId": project, "notices": [{"threadId": thread}], "inspect": True}
    ok = {"verified": True, "status": "running"}
    for packet, expected in (
        (request, ok),
        (page, {"items": [{"threadId": thread, **ok}]}),
        ({**page, "stream": True}, {"index": 0, "item": {"threadId": thread, **ok}}),
    ):
        raw = probe(
            ["node", "--no-warnings", str(executable)], json.dumps(packet).encode()
        )
        try:
            if json.loads(raw) == expected:
                continue
        except ValueError:
            pass
        raise SystemExit(
            "Cannot verify single and page delivery on the active target. No activation."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument(
        "--thread-id",
        required=True,
        help="An existing running thread for a read-only check",
    )
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--license", type=Path, required=True)
    parser.add_argument(
        "--version", required=True, help="Matching T3 version, for example 0.1.16"
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--verify-sha256",
        help="Verify this approved bundle without installing or sending",
    )
    actions.add_argument(
        "--apply-sha256", help="Reviewed bundle digest, required to activate"
    )
    args = parser.parse_args()
    root = args.workspace.resolve(strict=True)
    if not root.is_dir() or root in (Path.home(), Path("/")):
        parser.error("Choose a project folder.")
    bundle = args.bundle.read_bytes()
    digest = hashlib.sha256(bundle).hexdigest()
    reviewed = args.apply_sha256 or args.verify_sha256
    if reviewed is None:
        print(
            f"Preview only. Review the build, then apply with --apply-sha256 {digest}"
        )
        return
    if reviewed != digest or not bundle:
        parser.error("Client bytes differ from the approved digest.")
    version = args.version
    if (
        not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        or probe(["t3", "--version"]) != f"t3 v{version}".encode()
    ):
        parser.error("Build for the installed T3 release.")
    with TemporaryDirectory() as work:
        candidate = Path(work) / "deliver.mjs"
        files.atomic_write(candidate, bundle)
        verify_bundle(candidate, args.thread_id, args.project_id)
    if args.verify_sha256:
        print(
            "Verified single, page and streamed read-only delivery. No installation or message sent."
        )
        return
    p = paths.resolve()
    target = files.ensure_private_dir(p.data / "t3-client" / digest, base=p.data)
    files.atomic_write(target / "LICENSE", args.license.read_bytes())
    executable = target / "deliver.mjs"
    files.atomic_write(executable, bundle)
    binding = {
        "workspace": str(root),
        "projectId": args.project_id,
        "digest": digest,
        "version": version,
    }
    name = hashlib.sha256(os.fsencode(root)).hexdigest() + ".json"
    directory = p.ensure_config_dir(p.config / "delivery")
    files.atomic_write(
        directory / name, (json.dumps(binding, sort_keys=True) + "\n").encode()
    )
    print("Verified the live project and activated this workspace. No message sent.")


if __name__ == "__main__":
    main()
