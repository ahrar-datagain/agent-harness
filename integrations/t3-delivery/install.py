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
from harness_core.coordination.delivery import (
    ask_t3,
    compatible_version,
    invoke_client,
    team_binding,
)
from harness_core.coordination.store import Doc, Store, actor_for_thread
from harness_core.coordination.threads import operator_allows
from harness_core.coordination.view import View
from harness_core.errors import HarnessError
from harness_core.move_there import t3_program


def probe(command: list[str] | Path, payload: bytes = b"") -> bytes:
    """Run a command, or ask T3 through a client."""
    try:
        if isinstance(command, Path):
            return ask_t3(command, payload)
        return invoke_client(command, payload)
    except OSError, ValueError, subprocess.SubprocessError, HarnessError:
        raise SystemExit(
            "Local client probe failed. Check the exact release tag and the running T3 version. No activation."
        ) from None


def verify_bundle(
    executable: Path, thread: str, project: str, *, project_threads: bool = False
) -> None:
    request = {"projectId": project, "threadId": thread, "inspect": True}
    page = {"projectId": project, "notices": [{"threadId": thread}], "inspect": True}
    ok = {"verified": True, "status": "running"}
    for packet, expected in (
        (request, ok),
        (page, {"items": [{"threadId": thread, **ok}]}),
        ({**page, "stream": True}, {"index": 0, "item": {"threadId": thread, **ok}}),
    ):
        raw = probe(executable, json.dumps(packet).encode())
        try:
            if json.loads(raw) == expected:
                continue
        except ValueError:
            pass
        raise SystemExit(
            "Cannot verify single and page delivery on the active target. No activation."
        )
    if project_threads:
        actor = actor_for_thread(thread)
        lead: Doc = json.loads(
            probe(executable, json.dumps({**request, "purpose": "lead"}).encode())
        )
        roster: Doc = json.loads(
            probe(
                executable,
                json.dumps(
                    {
                        "purpose": "roster",
                        "inspect": True,
                        "projectId": project,
                        "actors": [actor],
                    }
                ).encode(),
            )
        )
        if (
            type(lead) is not dict
            or type(roster) is not dict
            or lead.get("actor") != actor
            or lead.get("projectId") != project
            or not re.fullmatch(r"[a-f0-9]{64}", str(lead.get("run", "")))
            or not lead.get("provider")
            or not lead.get("model")
            or roster.get("states") != {actor: "running"}
        ):
            raise SystemExit("Active lead or project roster mismatch. No activation.")
        print(
            "Verified the active lead identity and filtered project roster. No thread launched."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument(
        "--project-threads",
        action="store_true",
        help="Approve scoped project thread routing by the active T3 lead with native tools. Requires --team.",
    )
    parser.add_argument(
        "--team",
        action="store_true",
        help="Verify and install the project coordination client separately from the workspace inbox",
    )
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
    p = paths.resolve()
    if args.project_threads and not args.team:
        parser.error("--project-threads requires --team.")
    instance = ""
    if args.team:
        store = Store(p, root)
        with store.open() as db:
            host, instance, lead = db.execute(
                "SELECT host_project,instance,lead FROM project"
            ).fetchone()
            if host != args.project_id:
                parser.error("The team has a different host project.")
            if args.project_threads and actor_for_thread(args.thread_id) != lead:
                parser.error("Check the enrolled lead before enabling project threads.")
            if args.project_threads and not operator_allows(View(store, db, lead)):
                parser.error(
                    "The operator explicitly selected manual routing. No change."
                )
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
    if not compatible_version(probe([t3_program(), "--version"]), version):
        parser.error("Build for a compatible T3 release.")
    with TemporaryDirectory() as work:
        candidate = Path(work) / "deliver.mjs"
        files.atomic_write(candidate, bundle)
        verify_bundle(
            candidate,
            args.thread_id,
            args.project_id,
            project_threads=args.project_threads,
        )
    if args.verify_sha256:
        print(
            "Verified single, page and streamed read-only delivery. No installation or message sent."
        )
        return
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
    if args.team:
        binding["protocol"] = "team-v1"
        if args.project_threads:
            binding["projectThreads"] = instance
        path = team_binding(Store(p, root))
    else:
        path = (
            p.config
            / "delivery"
            / (hashlib.sha256(os.fsencode(root)).hexdigest() + ".json")
        )
    p.ensure_config_dir(path.parent)
    files.atomic_write(path, (json.dumps(binding, sort_keys=True) + "\n").encode())
    if args.team:
        print(
            "Verified the team client. The workspace inbox and project policy are unchanged. No message sent."
        )
    else:
        print(
            "Verified the live project and activated this workspace. No message sent."
        )


if __name__ == "__main__":
    main()
