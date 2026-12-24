"""Check and self-heal T3 delivery client bundles when T3 Code upgrades."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, cast

from harness_core import files, inbox, paths, t3_runs
from harness_core.coordination.delivery import compatible_version
from harness_core.errors import HarnessError

from . import skills as authoring
from .probes import Check

# With what follows the three numbers: a nightly has a tag and a source of its own.
_T3_VER_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)")
_CHANGES: Final = "effect_sql_migrations"


def installed_t3_version() -> tuple[str | None, str]:
    """Return (semver, raw_banner) from `t3 --version`, or (None, '')."""
    try:
        proc = subprocess.run(
            ["t3", "--version"],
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


def _last_change() -> bytes:
    """The name of the last change to T3's store. The client opens that store itself, and refuses one that has a change
    it doesn't know. Empty if it can't be read."""
    columns = {_CHANGES: {"migration_id": "INTEGER", "name": "VARCHAR(255)"}}
    newest = f"SELECT name FROM {_CHANGES} ORDER BY migration_id DESC LIMIT 1"
    try:
        with t3_runs.table_reader(columns, {}, functions=()) as db:
            row = db.execute(newest).fetchone()
    except HarnessError, OSError, sqlite3.Error:
        return b""
    return str(row[0]).encode() if row else b""


def inspect_bindings(
    config: paths.HarnessPaths,
    *,
    t3_banner: str | None = None,
) -> dict[str, Any]:
    """Inspect all saved delivery bindings against the installed T3 version and bundle digests."""
    if t3_banner is None:
        semver, banner = installed_t3_version()
    else:
        banner = t3_banner.strip()
        match = _T3_VER_RE.search(banner)
        semver = match.group(1) if match else None

    rows: list[dict[str, Any]] = []
    last = _last_change()
    for path in discover_bindings(config):
        raw = files.read_state(path)
        if not isinstance(raw, dict):
            rows.append(
                {
                    "binding": str(path),
                    "status": "invalid",
                    "workspace": "",
                    "version": "",
                }
            )
            continue
        rec = cast(dict[str, Any], raw)
        workspace = str(rec.get("workspace", ""))
        version = str(rec.get("version", ""))
        digest = str(rec.get("digest", ""))
        target = config.data / "t3-client" / digest / "deliver.mjs"
        status = "ok"
        if not digest or not target.is_file():
            status = "missing_bundle"
        else:
            try:
                client = inbox.read_source(target)
                if hashlib.sha256(client).hexdigest() != digest:
                    status = "corrupt_bundle"
                elif last not in client:
                    status = "older_than_store"
            except OSError, HarnessError:
                status = "corrupt_bundle"
        if status == "ok" and banner and not compatible_version(banner, version):
            status = "stale_version"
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
    for candidate in (
        t3_repo / "apps/server/node_modules/.bin/esbuild",
        t3_repo / "node_modules/.bin/esbuild",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    if found := shutil.which("esbuild"):
        return Path(found)
    # Only those packages of T3 that name it have it at hand. It is there for all of them.
    own = "node_modules/.pnpm/esbuild@*/node_modules/esbuild/bin/esbuild"
    if inside := sorted(t3_repo.glob(own)):
        return inside[-1]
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
            ["git", "-C", str(t3_repo), "fetch", remote, "tag", tag, "--no-tags"],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if fetched.returncode == 0:
            return
    raise HarnessError("t3_tag_missing")


_READS: Final = re.compile(rb'rawAsset\("([\w./-]+\.raw\.(?:html|js|mjs|cjs))"\)')


def _with_files(client: bytes, source: Path) -> bytes:
    """T3 reads files beside its source while it loads. Its own build puts them under this name, and so does this one."""
    named = sorted({one.decode() for one in _READS.findall(client)})
    if not named:
        return client
    # harness: allow-loop-io the few small files that this client names
    held = {name: (source / name).read_text() for name in named}
    return f"const __T3CODE_SERVER_ASSETS__ = {json.dumps(held)};\n".encode() + client


def _reaches_t3(client: Path) -> bool:
    """Whether the client loads, opens T3's store and is let in. It asks for nobody, and nothing is sent."""
    nobody: dict[str, object] = {
        "purpose": "roster",
        "inspect": True,
        "projectId": "-",
        "actors": [],
    }
    try:
        done = subprocess.run(
            ["node", "--no-warnings", str(client)],
            input=json.dumps(nobody).encode(),
            capture_output=True,
            timeout=60,
            check=False,
        )
        return done.returncode == 0 and json.loads(done.stdout) == {"states": {}}
    except OSError, subprocess.SubprocessError, ValueError:
        return False


def _lend_packages(t3_repo: Path, export: Path) -> None:
    """Give the exported source the installed packages of the checkout. T3's own parts come from the export itself, and
    each of them looks for packages in its own folder first."""
    own = [one for one in (export / "packages").glob("*") if one.is_dir()]
    for part in (export / "apps/server", *own):
        have = t3_repo / part.relative_to(export) / "node_modules"
        if not have.is_dir():
            continue
        lent = part / "node_modules"
        lent.mkdir(parents=True, exist_ok=True)
        for item in have.iterdir():
            if item.name != "@t3tools":
                (lent / item.name).symlink_to(item)
        (lent / "@t3tools").mkdir(exist_ok=True)
        for one in own:
            (lent / "@t3tools" / one.name).symlink_to(one)


def _build_bundle(
    t3_repo: Path,
    delivery_src: Path,
    version: str,
    esbuild: Path,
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
        banner = (
            'import {createRequire as __hRequire} from "node:module";'
            "const require=__hRequire(import.meta.url);"
        )
        build = subprocess.run(
            [
                str(esbuild),
                "--bundle",
                "--platform=node",
                "--target=node24",
                "--format=esm",
                "--external:*.node",
                f"--banner:js={banner}",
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
            client = _with_files(out_file.read_bytes(), export_dir / "apps/server/src")
        except OSError, ValueError:
            raise HarnessError("t3_bundle_failed") from None
        out_file.write_bytes(client)
        # The clients that are in use stay as they are, unless this one works with the T3 that runs here.
        if not _reaches_t3(out_file):
            raise HarnessError("t3_client_unusable")
        license_path = export_dir / "LICENSE"
        license_bytes = license_path.read_bytes() if license_path.is_file() else b""
        return client, license_bytes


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
    repo = _resolve_t3_repo(t3_repo, config)
    checkout_root = _resolve_harness_repo(harness_repo, config)
    delivery_src = checkout_root / "integrations/t3-delivery"
    if not (delivery_src / "route.mjs").is_file():
        raise HarnessError("t3_delivery_source_missing")
    esbuild = _find_esbuild(repo)
    bundle, license_bytes = _build_bundle(repo, delivery_src, semver, esbuild)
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
    for binding_path in discover_bindings(config):
        raw = files.read_state(binding_path)
        if not isinstance(raw, dict):
            continue
        rec = dict(cast(dict[str, Any], raw))
        rec["digest"] = digest
        rec["version"] = semver
        files.atomic_write(
            binding_path, (json.dumps(rec, sort_keys=True) + "\n").encode()
        )
        updated.append(str(binding_path))

    return {
        "installed_version": semver,
        "installed_banner": banner,
        "digest": digest,
        "t3_repo": str(repo),
        "updated_bindings": updated,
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
        return 0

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
            print(
                f"  [{row['status']}] ({kind}) {row['workspace']} "
                f"v{row['version']} ({str(row['digest'])[:12]})"
            )
        if not report["ok"]:
            print("Run `harness t3-sync --apply` to rebuild and sync all bindings.")
    return 0 if report["ok"] else 3
