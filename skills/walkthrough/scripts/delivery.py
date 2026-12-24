"""Build a walk title or check a fresh remote inventory. No network calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def label(raw: object) -> str:
    if (
        not isinstance(raw, str)
        or not raw.isprintable()
        or not raw.strip()
        or re.search(r'[\\/:*?"<>|]', raw)
    ):
        raise ValueError("invalid label")
    return " ".join(raw.split())


def title(
    workflow: str, environment: str, roles: list[str], started: datetime, zone: str
) -> str:
    if started.tzinfo is None or not roles or isinstance(roles, str):
        raise ValueError("need a time zone and roles")
    local = started.astimezone(ZoneInfo(zone))
    stamp = f"{local.day:02} {MONTHS[local.month - 1]} {local:%Y %H-%M-%S %Z}"
    names = " + ".join(dict.fromkeys(label(name) for name in roles))
    return f"{label(workflow)} walk {stamp} — {names} [{label(environment)}]"


def file_name(title: str, end: str = ".mp4") -> str:
    """A name for a file with this title. Every page can link to it: letters a to z, digits and `-` only."""
    signs = unicodedata.normalize("NFKD", title.lower())
    words = "".join(sign for sign in signs if not unicodedata.combining(sign))
    return re.sub(r"[^a-z0-9]+", "-", words).strip("-") + end


def file_record(path: Path) -> dict[str, Any]:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_size <= 0
        or path.suffix.lower() not in {".mp4", ".webm", ".jpg", ".jpeg", ".png"}
    ):
        raise ValueError("expected a nonempty video or screenshot")
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    after = path.lstat()
    if (after.st_ino, after.st_size, after.st_mtime_ns) != (
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
    ):
        raise ValueError("file changed")
    return {"name": path.name, "bytes": info.st_size, "sha256": digest}


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate key")
    return values


def mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("invalid listing")
    return cast(dict[str, Any], value)


def verify(
    paths: list[Path], listing: object, account: str, folder: str
) -> dict[str, Any]:
    receipt = mapping(listing)
    required = {"account", "folder", "listing_complete", "files"}
    if set(receipt) != required or not isinstance(receipt["files"], list):
        raise ValueError("invalid listing")
    if not account.strip() or not folder.strip() or not paths:
        raise ValueError("missing destination or files")
    if (
        receipt["account"] != account
        or receipt["folder"] != folder
        or receipt["listing_complete"] is not True
    ):
        raise ValueError("check the actual account, parent and all listing pages")
    expected = {p.name: file_record(p) for p in paths}
    if len(expected) != len(paths) or not any(
        p.suffix.lower() in {".mp4", ".webm"} for p in paths
    ):
        raise ValueError("use distinct filenames and include a video")
    ids: set[str] = set()
    seen: set[str] = set()
    hashed = 0
    for item in cast(list[object], receipt["files"]):
        remote = mapping(item)
        if set(remote) - {
            "id",
            "name",
            "bytes",
            "sha256",
            "parent",
            "trashed",
        }:
            raise ValueError("unexpected file fields")
        name = remote.get("name")
        key = remote.get("id")
        length = remote.get("bytes")
        if not isinstance(name, str) or name in seen or name not in expected:
            raise ValueError("unexpected or repeated file")
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in ids
            or remote.get("trashed") is not False
        ):
            raise ValueError("invalid file identity or unavailable file")
        if (
            remote.get("parent") != folder
            or type(length) is not int
            or expected[name]["bytes"] != length
        ):
            raise ValueError("folder or size mismatch")
        if "sha256" in remote:
            if remote["sha256"] != expected[name]["sha256"]:
                raise ValueError("checksum mismatch")
            hashed += 1
        ids.add(key)
        seen.add(name)
    if seen != expected.keys():
        raise ValueError("missing file")
    return {
        "matched_files": len(seen),
        "sha256_verified": hashed,
        "metadata_only": len(seen) - hashed,
    }


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="action", required=True)
    name = modes.add_parser("title")
    name.add_argument("--workflow", required=True)
    name.add_argument("--environment", required=True)
    name.add_argument("--role", action="append", required=True)
    name.add_argument("--zone", required=True)
    name.add_argument("--started", required=True, help="timestamp with UTC offset")
    check = modes.add_parser("verify")
    check.add_argument("--account", required=True)
    check.add_argument("--folder", required=True)
    check.add_argument("files", type=Path, nargs="+")
    args = cli.parse_args()
    try:
        if args.action == "title":
            started = datetime.fromisoformat(args.started)
            text = title(args.workflow, args.environment, args.role, started, args.zone)
            print(f"Title on the page: {text}")
            print(f"Name of the file: {file_name(text)}")
        else:
            listing = json.load(sys.stdin, object_pairs_hook=unique)
            print(json.dumps(verify(args.files, listing, args.account, args.folder)))
        return 0
    except (
        ValueError,
        OSError,
        TypeError,
        OverflowError,
        ZoneInfoNotFoundError,
        RecursionError,
    ):
        print(
            "Unverified. Check labels, timestamps, account, folder, count, IDs, names, sizes and checksums. Retain the originals.",
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
