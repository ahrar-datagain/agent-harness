"""Install a reviewed, locally built client for a single workspace. Never send a notice."""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
from pathlib import Path

from harness_core import files, paths


def probe(command: list[str], payload: bytes = b"") -> bytes:
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            output, _ = child.communicate(payload, timeout=30)
        except BaseException:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            raise
        if child.returncode:
            raise SystemExit("Local client probe failed. No activation.")
        return output.strip()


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
    parser.add_argument(
        "--apply-sha256", help="Reviewed bundle digest, required to activate"
    )
    args = parser.parse_args()
    root = args.workspace.resolve(strict=True)
    if not root.is_dir() or root in (Path.home(), Path("/")):
        parser.error("Choose a project folder.")
    bundle = args.bundle.read_bytes()
    digest = hashlib.sha256(bundle).hexdigest()
    if args.apply_sha256 is None:
        print(
            f"Preview only. Review the build, then apply with --apply-sha256 {digest}"
        )
        return
    if args.apply_sha256 != digest or not bundle:
        parser.error("Client bytes differ from the approved digest.")
    version = args.version
    if (
        not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        or probe(["t3", "--version"]) != f"t3 v{version}".encode()
    ):
        parser.error("Build for the installed T3 release.")
    p = paths.resolve()
    target = files.ensure_private_dir(p.data / "t3-client" / digest, base=p.data)
    files.atomic_write(target / "LICENSE", args.license.read_bytes())
    executable = target / "deliver.mjs"
    files.atomic_write(executable, bundle)
    request = {
        "threadId": args.thread_id,
        "projectId": args.project_id,
        "inspect": True,
    }
    result = json.loads(
        probe(["node", "--no-warnings", str(executable)], json.dumps(request).encode())
    )
    if result != {"verified": True, "status": "running"}:
        parser.error("The destination could not be verified. No activation.")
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
