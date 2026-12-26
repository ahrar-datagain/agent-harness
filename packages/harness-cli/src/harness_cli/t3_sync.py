"""Check and self-heal T3 delivery client bundles when T3 Code upgrades."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Collection, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, cast

from harness_core import files, inbox, paths
from harness_core.coordination.delivery import ask_t3, compatible_version, t3_runs
from harness_core.errors import HarnessError
from harness_core.move_there import t3_program

from . import skills as authoring
from .probes import Check

# With what follows the three numbers: a nightly has a tag and a source of its own.
_T3_VER_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)")
# T3's own name for the files that its source reads beside itself, and the first line of each client.
_ASSETS: Final = "__T3CODE_SERVER_ASSETS__"
_BANNER: Final = (
    'import {createRequire as __hRequire} from "node:module";'
    "const require=__hRequire(import.meta.url);"
)


def installed_t3_version() -> tuple[str | None, str]:
    """Return (semver, raw_banner) from the `--version` of the T3 that runs here, or (None, '')."""
    try:
        proc = subprocess.run(
            [t3_program(), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None, ""
    if proc.returncode != 0:
        return None, ""
    raw = (proc.stdout or proc.stderr or "").strip()
    match = _T3_VER_RE.search(raw)
    return (match.group(1) if match else None), raw


def discover_bindings(config: paths.HarnessPaths) -> list[Path]:
    root = config.config / "delivery"
    if not root.is_dir():
        return []
    found: list[Path] = []
    for folder in (root, root / "teams"):
        if folder.is_dir():
            found.extend(sorted(folder.glob("*.json")))
    return found


def _read_bindings(config: paths.HarnessPaths) -> list[tuple[Path, dict[str, Any]]]:
    """Every binding. One that can't be read is empty, and says nothing about the others."""
    found: list[tuple[Path, dict[str, Any]]] = []
    for path in discover_bindings(config):
        try:
            raw = files.read_state(path)
        except HarnessError, OSError:
            raw = None
        found.append((path, dict(raw) if isinstance(raw, dict) else {}))
    return found


def _project(rec: dict[str, Any]) -> str:
    """The project of a binding, or empty if it names none."""
    named = rec.get("projectId")
    return named if isinstance(named, str) else ""


def _answers(client: Path, project: str) -> bool:
    """Whether T3 lets this client in, and lists the threads of the project for it. It is asked as a delivery asks, for
    a thread that nobody has, and nothing is sent.

    Only T3 can say that. The client opens T3's store itself, and T3 refuses one that is older or newer than the store.
    """
    nobody = [hashlib.sha256(b"nobody").hexdigest()] if project else []
    asked = {"purpose": "roster", "inspect": True, "projectId": project or "-"}
    try:
        said = ask_t3(client, json.dumps(asked | {"actors": nobody}).encode())
        return json.loads(said) == {"states": {}}
    except HarnessError, OSError, ValueError, subprocess.SubprocessError:
        return False


def inspect_bindings(
    config: paths.HarnessPaths,
    *,
    t3_banner: str | None = None,
) -> dict[str, Any]:
    """Inspect all saved delivery bindings: the bundle's digest, the installed T3 version, and whether T3 answers it."""
    if t3_banner is None:
        semver, banner = installed_t3_version()
    else:
        banner = t3_banner.strip()
        match = _T3_VER_RE.search(banner)
        semver = match.group(1) if match else None

    rows: list[dict[str, Any]] = []
    asked: dict[tuple[str, str], bool] = {}
    for path, rec in _read_bindings(config):
        if not rec:
            rows.append(
                {
                    "binding": str(path),
                    "status": "invalid",
                    "workspace": "",
                    "version": "",
                    "digest": "",
                    "team": path.parent.name == "teams",
                }
            )
            continue
        workspace = str(rec.get("workspace", ""))
        version = str(rec.get("version", ""))
        digest = str(rec.get("digest", ""))
        target = config.data / "t3-client" / digest / "deliver.mjs"
        status = "ok"
        if not digest or not target.is_file():
            status = "missing_bundle"
        else:
            try:
                actual = hashlib.sha256(inbox.read_source(target)).hexdigest()
                if actual != digest:
                    status = "corrupt_bundle"
            except OSError, ValueError, HarnessError:
                status = "corrupt_bundle"
        if status == "ok" and banner and not compatible_version(banner, version):
            status = "stale_version"
        if status == "ok":
            key = (digest, _project(rec))
            if key not in asked:
                # harness: allow-loop-io once for each client and project that is in use
                asked[key] = _answers(target, key[1])
            status = "ok" if asked[key] else "no_answer"
        rows.append(
            {
                "binding": str(path),
                "workspace": workspace,
                "version": version,
                "digest": digest,
                "team": path.parent.name == "teams",
                "status": status,
            }
        )
    return {
        "installed_version": semver,
        "installed_banner": banner,
        "bindings": rows,
        "ok": all(r["status"] == "ok" for r in rows),
    }


def doctor_check(config: paths.HarnessPaths) -> Check | None:
    """Emit a doctor Check in the 't3' section only when delivery bindings are configured."""
    if not discover_bindings(config):
        return None
    report = inspect_bindings(config)
    rows = cast(list[dict[str, Any]], report["bindings"])
    installed = report["installed_version"] or "unknown"
    bad = [r for r in rows if r["status"] != "ok"]
    if not bad:
        return Check(
            "t3",
            "t3.delivery_bridge",
            "ok",
            f"T3 delivery bridge matches t3 {installed} ({len(rows)} binding{'s' if len(rows) != 1 else ''}).",
        )
    return Check(
        "t3",
        "t3.delivery_bridge",
        "fix",
        f"T3 delivery bridge has {len(bad)} stale or invalid binding(s) against t3 {installed}.",
        "Run harness t3-sync --apply.",
    )


def _resolve_t3_repo(explicit: Path | None, config: paths.HarnessPaths) -> Path:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env_repo = os.environ.get("HARNESS_T3_REPO", "").strip()
    if env_repo:
        candidates.append(Path(env_repo))
    saved = files.read_state(config.state / "t3_repo.json")
    if isinstance(saved, dict) and isinstance(saved.get("path"), str):
        candidates.append(Path(str(saved["path"])))
    candidates.append(config.home / "Documents" / "t3code")
    for cand in candidates:
        resolved = cand.resolve(strict=False)
        if (resolved / ".git").exists() and (resolved / "apps/server").is_dir():
            return resolved
    raise HarnessError("t3_repo_missing")


def _find_esbuild(t3_repo: Path) -> Path:
    def age(path: Path) -> list[int]:
        return [int(one) for one in re.findall(r"\d+", path.parents[3].name)]

    # Only those packages of T3 that name it have it at hand. It is there for all of them.
    own = "node_modules/.pnpm/esbuild@*/node_modules/esbuild/bin/esbuild"
    for candidate in (
        t3_repo / "apps/server/node_modules/.bin/esbuild",
        t3_repo / "node_modules/.bin/esbuild",
        *sorted(t3_repo.glob(own), key=age, reverse=True),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    if found := shutil.which("esbuild"):
        return Path(found)
    raise HarnessError("esbuild_missing")


def _ensure_tag(t3_repo: Path, tag: str) -> None:
    check = subprocess.run(
        ["git", "-C", str(t3_repo), "rev-parse", "--verify", f"refs/tags/{tag}"],
        capture_output=True,
        check=False,
    )
    if check.returncode == 0:
        return
    for remote in ("upstream", "origin"):
        fetched = subprocess.run(
            [
                *("git", "-C", str(t3_repo), "fetch", "--no-auto-maintenance"),
                *(remote, "tag", tag, "--no-tags"),
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if fetched.returncode == 0:
            return
    raise HarnessError("t3_tag_missing")


def _with_files(client: str, source: Path) -> str:
    """T3 reads files beside its source while it loads. Its own build puts all of them under this name, and so does this
    one (`apps/server/vite.config.ts`). A link among them is left out, as it can lead anywhere."""
    if _ASSETS not in client:
        return client
    held = {
        one.relative_to(source).as_posix(): one.read_bytes().decode()
        for one in sorted(source.rglob("*.raw.*"))
        if one.name.endswith((".raw.html", ".raw.js", ".raw.mjs", ".raw.cjs"))
        and one.is_file()
        and not one.is_symlink()
    }
    if client.count(_BANNER) != 1:
        raise ValueError
    return client.replace(_BANNER, f"{_BANNER}const {_ASSETS} = {json.dumps(held)};")


def _lend_packages(t3_repo: Path, export: Path) -> None:
    """Give the exported source the installed packages of the checkout. T3's own parts come from the export itself, and
    each of them looks for packages in its own folder first."""
    checkout, server = t3_repo.resolve(), export / "apps/server"
    own = [one for one in (export / "packages").glob("*") if one.is_dir()]

    def lend(item: Path, place: Path) -> None:
        real = item.resolve()
        if real.parent == checkout / "packages":
            real = export / "packages" / real.name
        if real.exists():
            place.symlink_to(real)

    for part in (server, *own):
        have = checkout / part.relative_to(export) / "node_modules"
        if not have.is_dir():  # A part that is new at this tag.
            have = checkout / "apps/server/node_modules"
        lent = part / "node_modules"
        lent.mkdir(parents=True, exist_ok=True)
        for item in have.iterdir() if have.is_dir() else ():
            if item.name != "@t3tools":
                lend(item, lent / item.name)
        (lent / "@t3tools").mkdir(exist_ok=True)
        for one in own:
            (lent / "@t3tools" / one.name).symlink_to(one)


def _build_bundle(
    t3_repo: Path,
    delivery_src: Path,
    version: str,
    esbuild: Path,
    projects: Collection[str],
) -> tuple[bytes, bytes]:
    """Build deliver.mjs from a clean `git archive v<version>` export without touching t3_repo."""
    tag = f"v{version}"
    _ensure_tag(t3_repo, tag)
    # Run the JS route unit tests first.
    tests = subprocess.run(
        ["node", "--test", str(delivery_src / "route.test.mjs")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if tests.returncode != 0:
        raise HarnessError("t3_route_tests_failed")

    with TemporaryDirectory(prefix="harness-t3-sync-") as tmp:
        work = Path(tmp)
        export_dir = work / "t3"
        export_dir.mkdir()
        archive = subprocess.run(
            ["git", "-C", str(t3_repo), "archive", tag],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if archive.returncode != 0:
            raise HarnessError("t3_archive_failed")
        unpack = subprocess.run(
            ["tar", "-xf", "-", "-C", str(export_dir)],
            input=archive.stdout,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if unpack.returncode != 0:
            raise HarnessError("t3_archive_failed")

        _lend_packages(t3_repo, export_dir)

        out_file = work / "deliver.mjs"
        driver_bytes = (delivery_src / "driver.mjs").read_bytes()
        build = subprocess.run(
            [
                str(esbuild),
                "--bundle",
                "--platform=node",
                "--target=node24",
                "--format=esm",
                "--external:*.node",
                f"--banner:js={_BANNER}",
                f"--alias:harness-route={delivery_src / 'route.mjs'}",
                f"--outfile={out_file}",
            ],
            input=driver_bytes,
            cwd=export_dir / "apps/server",
            capture_output=True,
            timeout=60,
            check=False,
        )
        if build.returncode != 0 or not out_file.is_file():
            raise HarnessError("t3_bundle_failed")
        try:
            client = _with_files(
                out_file.read_bytes().decode(), export_dir / "apps/server/src"
            )
        except OSError, ValueError:
            raise HarnessError("t3_bundle_failed") from None
        out_file.write_bytes(client.encode())
        # The clients that are in use stay as they are, unless T3 answers this one. A binding can name a project that is
        # gone, so one project is enough.
        if not any(_answers(out_file, one) for one in projects or [""]):
            raise HarnessError("t3_client_unusable")
        license_path = export_dir / "LICENSE"
        license_bytes = license_path.read_bytes() if license_path.is_file() else b""
        return client.encode(), license_bytes


def _resolve_harness_repo(explicit: Path | None, config: paths.HarnessPaths) -> Path:
    try:
        return authoring.checkout(explicit)
    except HarnessError:
        fallback = config.home / "Documents" / "agent-harness"
        if (fallback / "integrations/t3-delivery/route.mjs").is_file():
            return fallback
        raise


def sync_apply(
    config: paths.HarnessPaths,
    *,
    t3_repo: Path | None = None,
    harness_repo: Path | None = None,
) -> dict[str, Any]:
    """Rebuild deliver.mjs for the installed T3 version and refresh all saved bindings."""
    semver, banner = installed_t3_version()
    if not semver:
        raise HarnessError("t3_not_installed")
    if not t3_runs():
        raise HarnessError("t3_not_running")
    repo = _resolve_t3_repo(t3_repo, config)
    checkout_root = _resolve_harness_repo(harness_repo, config)
    delivery_src = checkout_root / "integrations/t3-delivery"
    if not (delivery_src / "route.mjs").is_file():
        raise HarnessError("t3_delivery_source_missing")
    esbuild = _find_esbuild(repo)
    bindings = _read_bindings(config)
    # Without a project T3 is asked for no list, so that says less.
    projects = sorted({_project(rec) for _, rec in bindings} - {""})
    bundle, license_bytes = _build_bundle(repo, delivery_src, semver, esbuild, projects)
    digest = hashlib.sha256(bundle).hexdigest()

    target = files.ensure_private_dir(
        config.data / "t3-client" / digest, base=config.data
    )
    if license_bytes:
        files.atomic_write(target / "LICENSE", license_bytes)
    files.atomic_write(target / "deliver.mjs", bundle)

    config.ensure_state_dir(config.state)
    files.atomic_write(
        config.state / "t3_repo.json",
        (json.dumps({"path": str(repo)}) + "\n").encode(),
    )

    updated: list[str] = []
    skipped: list[str] = []
    for path, rec in bindings:
        try:
            if not rec:
                raise HarnessError("state_file_invalid")
            rec |= {"digest": digest, "version": semver}
            files.atomic_write(path, (json.dumps(rec, sort_keys=True) + "\n").encode())
            updated.append(str(path))
        except HarnessError, OSError:
            skipped.append(str(path))

    return {
        "installed_version": semver,
        "installed_banner": banner,
        "digest": digest,
        "t3_repo": str(repo),
        "updated_bindings": updated,
        "skipped_bindings": skipped,
    }


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness t3-sync",
        description="Verify or self-heal the T3 delivery bridge for the currently installed T3 version.",
    )
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Inspect delivery bindings against installed T3 version (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Rebuild deliver.mjs from the matching T3 release tag and refresh bindings.",
    )
    cli.add_argument("--t3-repo", type=Path, help="Path to local t3code git checkout.")
    cli.add_argument(
        "--harness-repo", type=Path, help="Path to local agent-harness checkout."
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    opts = cli.parse_args(list(argv))
    config = paths.resolve()

    if opts.apply:
        result = sync_apply(
            config,
            t3_repo=opts.t3_repo,
            harness_repo=opts.harness_repo,
        )
        if opts.json:
            print(json.dumps(result))
        else:
            print(
                f"Synced T3 delivery bridge for t3 {result['installed_version']} "
                f"(sha256={result['digest'][:12]}..., {len(result['updated_bindings'])} binding(s) updated)."
            )
            for path in result["skipped_bindings"]:
                print(f"NOT updated, as it can't be read or written: {path}")
        return 3 if result["skipped_bindings"] else 0

    report = inspect_bindings(config)
    if opts.json:
        print(json.dumps(report))
    else:
        rows = cast(list[dict[str, Any]], report["bindings"])
        print(
            f"Installed T3: {report['installed_version'] or 'not found'} "
            f"({len(rows)} binding(s))"
        )
        for row in rows:
            kind = "team" if row["team"] else "inbox"
            if row["status"] == "invalid":
                print(f"  [invalid] ({kind}) can't be read: {row['binding']}")
                continue
            print(
                f"  [{row['status']}] ({kind}) {row['workspace']} "
                f"v{row['version']} ({str(row['digest'])[:12]})"
            )
        if not report["ok"]:
            if any(row["status"] == "no_answer" for row in rows):
                print(
                    "T3 gives a client with [no_answer] nothing: T3 does not run, it has gone to another version, or the "
                    "project is gone. Messages wait until then."
                )
            print(
                "With T3 running: `harness t3-sync --apply` rebuilds and syncs all bindings."
            )
    return 0 if report["ok"] else 3
