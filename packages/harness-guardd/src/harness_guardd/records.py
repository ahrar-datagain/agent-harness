"""Private handoffs with immutable receipts and on-demand, version-pinned reads."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from harness_core import files, leak, paths
from harness_tickets.cli import ISSUE, PROJECT, unique
from harness_tickets.contract import Document, Problem, invalid_number

from .mcp import FRAME_BYTES, encode, obj
from .record_view import render

# The site reader exposes at most 200,000 UTF-8 bytes per call and never
# splits a code point. The writer is bounded by the separate MCP envelope.
READ_BYTES = 200_000
# Contract 1 limits exact lookup requests to 200 distinct pairs.
LOOKUP_BATCH = 200
SLUG = r"record-[a-f0-9]{32}"
DIGEST = r"[a-f0-9]{64}"
LABEL = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
INDEX = "record.json"
PAYLOAD = "content.txt"
MEDIA = frozenset(
    {"walkthrough", "image", "pdf", "captions", "history", "evidence", "attachment"}
)


class Connection(Protocol):
    def call(self, tool: str, **args: object) -> Document: ...


def check(condition: object, code: str = "invalid_record") -> None:
    if not condition:
        raise Problem(code)


def identifier(value: object) -> str:
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise Problem("invalid_record")
    return value


def digest(raw: bytes | bytearray) -> str:
    return hashlib.sha256(raw).hexdigest()


def decode(raw: bytes) -> Document:
    return obj(json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_number))


def file_bytes(path: Path, remaining: int = FRAME_BYTES) -> bytes:
    if path.resolve() != path.absolute() or not stat.S_ISREG(path.lstat().st_mode):
        raise Problem("unsafe_source")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        check(remaining >= 0, "request_too_large")
        raw = f.read(remaining + 1)
    check(len(raw) <= remaining, "request_too_large")
    return raw


def local_text(base: Path, name: Any, remaining: int) -> bytes:
    check(
        isinstance(name, str) and name and not Path(name).is_absolute(), "unsafe_source"
    )
    item = base / name
    check(
        item.suffix.lower() in (".md", ".txt", ".json", ".jsonl", ".log")
        and all(not part.startswith(".") for part in Path(name).parts),
        "unsafe_source",
    )
    raw = file_bytes(item, remaining)
    check(raw.strip() and b"\0" not in raw, "unsafe_source")
    # Temporary bearer links must never be embedded in a durable handoff.
    check(
        not re.search(
            rb"(?i)https?://[^\s]+[?&](?:x-amz-signature|x-goog-signature|signature|sig|access_token|token)=",
            raw,
        ),
        "private_data",
    )
    raw.decode("utf-8")
    return raw


@dataclass(frozen=True)
class Account:
    rpc: Connection
    tenant_id: str
    principal: str
    tools: frozenset[str]
    storage: frozenset[str]
    links: dict[tuple[str, str], str] = field(
        default_factory=dict[tuple[str, str], str], repr=False, compare=False
    )

    @classmethod
    def resolve(cls, rpc: Connection, tenant: str) -> Account:
        data = rpc.call("whoami")
        ws = obj(data["workspace"])
        check(tenant in (ws["id"], ws["subdomain"]), "workspace_mismatch")
        check(
            type(data["scopes"]) is list and "publish" in data["scopes"],
            "access_denied",
        )
        actor = obj(data.get("person") or data.get("key"))
        check(isinstance(actor["id"], str) and actor["id"], "access_denied")
        storage = obj(data.get("storage") or {})
        features: object = (
            storage.get("features") if storage.get("contract") == "1" else ()
        )
        tools: object = data["can_call"]
        check(
            isinstance(tools, list) and isinstance(features, (list, tuple)),
            "invalid_response",
        )
        return cls(
            rpc,
            identifier(ws["id"]),
            digest(encode(actor["id"])),
            frozenset(cast(list[str], tools)),
            frozenset(cast(list[str], features)),
        )

    def need(self, *names: str) -> None:
        check(self.tools.issuperset(names), "feature_unavailable")

    def storage_page(self, cursor: str | None = None) -> Document:
        self.need("list_storage_files")
        check("storage.files" in self.storage, "feature_unavailable")
        result = self.rpc.call(
            "list_storage_files", limit=200, **({"cursor": cursor} if cursor else {})
        )
        check(type(result["files"]) is list)
        return {
            "files": [
                {**self.asset(obj(item)), "name": item["name"]}
                for item in result["files"]
                if item.get("state") == "live"
            ],
            "unavailable": sum(item.get("state") != "live" for item in result["files"]),
            "next": result["next"],
        }

    def asset(self, raw: Document) -> Document:
        if "workspace_id" in raw:
            check(raw["workspace_id"] == self.tenant_id, "workspace_mismatch")
        check(raw["state"] == "live", "asset_unavailable")
        check(
            raw["visibility"]
            in ("private", "restricted", "password", "unlisted", "public")
        )
        check(type(raw["size"]) is int and raw["size"] >= 0)
        sha = raw["sha256"]
        check(sha is None or re.fullmatch(DIGEST, sha))
        check(isinstance(raw["etag"], str) and bool(raw["etag"]))
        check(isinstance(raw["content_type"], str) and raw["content_type"])
        # Only the service's exact private content URL belongs in the human view.
        # Never fetch it from the CLI or accept a link in the user's manifest.
        if raw["visibility"] == "private":
            link = raw.get("version_url")
            if not isinstance(link, str) or not link.isprintable():
                raise Problem("invalid_response")
            dest = urlsplit(link)
            check(
                dest.scheme == "https"
                and dest.hostname
                and not (dest.username or dest.password or dest.query or dest.fragment)
                and "\\" not in link
                and not any(ch.isspace() for ch in link),
                "invalid_response",
            )
            self.links[(identifier(raw["id"]), identifier(raw["version_id"]))] = link
        # Never persist a signed URL, bucket name, local filename or raw validator.
        return {
            "workspace_id": self.tenant_id,
            "id": identifier(raw["id"]),
            "version_id": identifier(raw["version_id"]),
            "size": raw["size"],
            "content_type": raw["content_type"],
            "visibility": raw["visibility"],
            "sha256": sha,
            "validator": digest(encode(raw["etag"])),
        }

    def get(self, file_id: str, version_id: str) -> Document:
        self.need("get_storage_file")
        check("storage.files" in self.storage, "feature_unavailable")
        reply = self.rpc.call(
            "get_storage_file",
            id=identifier(file_id),
            version_id=identifier(version_id),
        )
        row = self.asset(obj(reply["file"]))
        check((row["id"], row["version_id"]) == (file_id, version_id), "asset_changed")
        return row

    def lookup(
        self, requested: set[tuple[str, str]]
    ) -> dict[tuple[str, str], Document]:
        if not requested:
            return {}
        if len(requested) == 1:
            key = next(iter(requested))
            return {key: self.get(*key)}
        # Avoid scanning unrelated history when only specific files were requested.
        self.need("list_storage_files")
        check(
            {"storage.files", "storage.lookup"} <= self.storage, "feature_unavailable"
        )
        found: dict[tuple[str, str], Document] = {}
        for batch in itertools.batched(sorted(requested), LOOKUP_BATCH):
            page = self.rpc.call(
                "list_storage_files",
                refs=[{"id": a, "version_id": b} for a, b in batch],
            )
            rows = page["files"]
            check(
                page["next"] is None and type(rows) is list and len(rows) == len(batch),
                "asset_unavailable",
            )
            for key, raw in zip(batch, rows, strict=True):
                row = self.asset(obj(raw))
                check(key == (row["id"], row["version_id"]), "asset_changed")
                found[key] = row
        return found


def checksum(row: Document, source: object = None) -> str:
    """A trusted source digest remains distinct from service metadata."""
    reported = row["sha256"]
    if source is not None:
        check(
            isinstance(source, str) and re.fullmatch(DIGEST, source), "digest_mismatch"
        )
        check(reported is None or reported == source, "digest_mismatch")
    value = reported or source
    if not isinstance(value, str) or not re.fullmatch(DIGEST, value):
        raise Problem("digest_missing")
    return value


def position(spec: Document) -> Document:
    # Preserve the exact frame interval or page, never a transient player URL.
    allowed = {"id", "version_id", "kind"}
    if "source_sha256" in spec:
        check(
            isinstance(spec["source_sha256"], str)
            and re.fullmatch(DIGEST, spec["source_sha256"])
        )
        allowed.add("source_sha256")
    if "page" in spec:
        check(spec["kind"] == "pdf" and type(spec["page"]) is int and spec["page"] >= 1)
        allowed.add("page")
    if "start_ms" in spec or "end_ms" in spec:
        check(
            spec["kind"] == "walkthrough"
            and type(spec.get("start_ms")) is int
            and spec["start_ms"] >= 0
        )
        allowed.add("start_ms")
        if "end_ms" in spec:
            check(type(spec["end_ms"]) is int and spec["end_ms"] > spec["start_ms"])
            allowed.add("end_ms")
    check(set(spec) == allowed and spec["kind"] in MEDIA)
    return {name: spec[name] for name in allowed - {"id", "version_id"}}


def references(account: Account, items: Document) -> Document:
    lookup: dict[str, tuple[str, str]] = {}
    for name, value in items.items():
        check(re.fullmatch(LABEL, name))
        spec = obj(value)
        position(spec)
        lookup[name] = (identifier(spec["id"]), identifier(spec["version_id"]))
    rows = account.lookup(set(lookup.values()))
    result: Document = {}
    for name, key in lookup.items():
        row = rows[key]
        check(row["visibility"] == "private", "private_required")
        checksum(row, items[name].get("source_sha256"))
        mime = row["content_type"].split(";", 1)[0].lower()
        kind = items[name]["kind"]
        if kind in ("image", "walkthrough", "pdf", "captions"):
            prefix = {
                "image": "image/",
                "walkthrough": "video/",
                "pdf": "application/pdf",
                "captions": "text/vtt",
            }[kind]
            check(
                mime.startswith(prefix) if prefix.endswith("/") else mime == prefix,
                "asset_changed",
            )
        result[name] = {**position(items[name]), **row}
    return result


@dataclass(frozen=True)
class Prepared:
    record: Document
    payload: bytes
    approval: str
    landing: str = field(repr=False)

    def request(self, slug: str) -> Document:
        check(re.fullmatch(SLUG, slug))
        return {
            "name": f"Work record {self.record['issue'] or self.record['project']} at {self.record['revision']}",
            "slug": slug,
            "visibility": "private",
            "files": [
                {"path": "index.html", "content": self.landing},
                {"path": INDEX, "content": encode(self.record).decode()},
                {"path": PAYLOAD, "content": self.payload.decode()},
            ],
        }


def prepare(
    account: Account,
    spec_path: Path,
    *,
    include_history: bool,
    config: paths.HarnessPaths,
) -> Prepared:
    spec = decode(file_bytes(spec_path))
    check(
        not set(spec)
        - {"project", "issue", "revision", "summary", "history", "evidence", "assets"}
    )
    check(re.fullmatch(PROJECT, spec["project"]))
    issue = spec.get("issue")
    if issue is not None:
        check(re.fullmatch(ISSUE, issue) and issue.split("-")[0] == spec["project"])
    check(isinstance(spec["revision"], str) and re.fullmatch(LABEL, spec["revision"]))
    history = obj(spec.get("history", {}))
    assets = obj(spec.get("assets", {}))
    check(
        include_history
        or not (
            history
            or any(obj(item).get("kind") == "history" for item in assets.values())
        ),
        "history_not_selected",
    )
    inputs = {
        "summary": {"summary": spec["summary"]},
        "evidence": obj(spec.get("evidence", {})),
        "history": history,
    }
    refs = references(account, assets)
    body = bytearray()
    parts: Document = {}
    for kind, group in inputs.items():
        for label, name in sorted(group.items()):
            check(
                re.fullmatch(LABEL, label) and label not in parts and label not in refs
            )
            raw = local_text(spec_path.parent.absolute(), name, FRAME_BYTES - len(body))
            parts[label] = {
                "kind": kind,
                "start": len(body),
                "size": len(raw),
                "sha256": digest(raw),
            }
            body.extend(raw)
            # Leave room to request the last scalar of a short part even though
            # read_site accepts a minimum range of four bytes.
            body.extend(b"\n\n\n\n")
    record: Document = {
        "schema": 1,
        "workspace_id": account.tenant_id,
        "project": spec["project"],
        "issue": issue,
        "revision": spec["revision"],
        "parts": parts,
        "size": len(body),
        "sha256": digest(body),
        "assets": refs,
    }
    check(not config.leak_denylist.is_symlink(), "unsafe_source")
    private = (
        leak.Denylist.load(config.leak_denylist)
        if config.leak_denylist.exists()
        else None
    )
    rules = leak.Ruleset.local(private)
    check(
        leak.scan_text(rules, bytes(body)).ok
        and leak.scan_fields(
            rules, [spec["project"], spec["revision"], issue, *parts, *refs]
        ).ok,
        "private_data",
    )
    landing = render(record, body[: parts["summary"]["size"]].decode(), account.links)
    record["view_sha256"] = digest(landing.encode())
    approval = digest(
        encode(
            [
                account.principal,
                record,
                digest(encode(spec)),
                digest(os.fsencode(spec_path.absolute())),
            ]
        )
    )
    bundle = Prepared(record, bytes(body), approval, landing)
    envelope = {
        "method": "tools/call",
        "jsonrpc": "2.0",
        "id": 3,
        "params": {
            "name": "publish",
            "arguments": bundle.request("record-" + "0" * 32),
        },
    }
    check(len(encode(envelope)) <= FRAME_BYTES, "request_too_large")
    return bundle


def verify_identity(data: Document, receipt: Document) -> None:
    check(
        all(data[k] == receipt[k] for k in ("slug", "site_id", "version_id")),
        "version_mismatch",
    )


def read(
    account: Account,
    receipt: Document,
    path: str,
    start: int = 0,
    size: int | None = None,
) -> bytes:
    result = bytearray()
    total = None
    offset = start
    while True:
        limit = (
            READ_BYTES if size is None else min(READ_BYTES, max(4, size - len(result)))
        )
        block = account.rpc.call(
            "read_site",
            slug=receipt["slug"],
            version_id=receipt["version_id"],
            path=path,
            offset=offset,
            limit=limit,
        )
        verify_identity(block, receipt)
        check(block["path"] == path and block["offset"] == offset)
        count = block["total_bytes"]
        check(
            type(count) is int
            and 0 < count <= FRAME_BYTES
            and (total is None or total == count)
        )
        total = count
        part = block["text"].encode("utf-8")
        check(0 < len(part) <= limit and offset + len(part) <= count)
        offset += len(part)
        check(block["next_offset"] == (None if offset == count else offset))
        result.extend(part)
        if size is not None and len(result) >= size:
            check(bytes(result[size:]) == b"\n" * (len(result) - size))
            return bytes(result[:size])
        if offset == total:
            check(size is None)
            return bytes(result)


def verify_site(account: Account, receipt: Document) -> None:
    info = account.rpc.call("get_site", slug=receipt["slug"])
    check(
        info["slug"] == receipt["slug"]
        and info["visibility"] == "private"
        and info["live"] is True,
        "private_required",
    )
    expires = info.get("expires_at")
    if expires is not None:
        end = datetime.fromisoformat(expires)
        check(end.tzinfo is not None and end > datetime.now(UTC), "expired")
    check(
        any(
            v["id"] == receipt["version_id"] and v["status"] in ("active", "archived")
            for v in info["versions"]
        ),
        "version_mismatch",
    )


def validate_pin(expected: Document, workspace: str) -> Document:
    locator = {
        k: v
        for k, v in expected.items()
        if k
        in ("kind", "id", "version_id", "start_ms", "end_ms", "page", "source_sha256")
    }
    anchor = position(locator)
    identifier(expected["id"])
    identifier(expected["version_id"])
    check(
        set(expected)
        == set(locator)
        | {"workspace_id", "visibility", "content_type", "size", "sha256", "validator"}
    )
    check(
        expected["workspace_id"] == workspace and expected["visibility"] == "private",
        "private_required",
    )
    check(
        type(expected["size"]) is int
        and expected["size"] >= 0
        and type(expected["content_type"]) is str
        and expected["content_type"]
    )
    checksum(expected, locator.get("source_sha256"))
    check(re.fullmatch(DIGEST, expected["validator"]))
    return anchor


def open_record(account: Account, receipt: Document) -> Document:
    account.need("get_site", "read_site", "list_site_files")
    check(set(receipt) == {"workspace_id", "slug", "site_id", "version_id", "sha256"})
    check(receipt["workspace_id"] == account.tenant_id, "workspace_mismatch")
    check(
        re.fullmatch(SLUG, receipt["slug"]) and re.fullmatch(DIGEST, receipt["sha256"])
    )
    identifier(receipt["site_id"])
    identifier(receipt["version_id"])
    verify_site(account, receipt)
    found: dict[str, int] = {}
    cursor = None
    cursors: set[str] = set()
    while True:
        page = account.rpc.call(
            "list_site_files",
            slug=receipt["slug"],
            version_id=receipt["version_id"],
            limit=200,
            **({"cursor": cursor} if cursor else {}),
        )
        verify_identity(page, receipt)
        for row in page["files"]:
            check(row["path"] not in found and type(row["size"]) is int)
            found[row["path"]] = row["size"]
        cursor = page["next"]
        if cursor is None:
            break
        check(isinstance(cursor, str) and cursor and cursor not in cursors)
        cursors.add(cursor)
    raw = read(account, receipt, INDEX)
    check(
        len(raw) == found[INDEX] and digest(raw) == receipt["sha256"], "digest_mismatch"
    )
    manifest = decode(raw)
    check(manifest["workspace_id"] == account.tenant_id and manifest["schema"] == 1)
    check(
        re.fullmatch(PROJECT, manifest["project"])
        and re.fullmatch(LABEL, manifest["revision"])
    )
    check(
        manifest["issue"] is None
        or re.fullmatch(ISSUE, manifest["issue"])
        and manifest["issue"].startswith(manifest["project"] + "-")
    )
    check(
        set(manifest)
        == {
            "schema",
            "view_sha256",
            "workspace_id",
            "project",
            "issue",
            "revision",
            "size",
            "sha256",
            "parts",
            "assets",
        }
    )
    check(type(manifest["size"]) is int and re.fullmatch(DIGEST, manifest["sha256"]))
    check(re.fullmatch(DIGEST, manifest["view_sha256"]))
    for label, ref in obj(manifest["assets"]).items():
        check(re.fullmatch(LABEL, label))
        validate_pin(obj(ref), account.tenant_id)
    parts = obj(manifest["parts"])
    check(
        parts["summary"]["kind"] == "summary"
        and set(parts).isdisjoint(obj(manifest["assets"]))
    )
    position = 0
    for name in sorted(parts, key=lambda k: parts[k]["start"]):
        item = obj(parts[name])
        check(
            set(item) == {"kind", "size", "start", "sha256"}
            and (item["kind"] == "summary") == (name == "summary")
        )
        check(
            re.fullmatch(LABEL, name)
            and type(item["start"]) is int
            and item["start"] == position
        )
        check(
            item["kind"] in ("summary", "evidence", "history")
            and type(item["size"]) is int
            and item["size"] > 0
        )
        check(re.fullmatch(DIGEST, item["sha256"]))
        position += item["size"] + 4
    check(manifest["size"] == position)
    check(found[PAYLOAD] == manifest["size"] and 0 < manifest["size"] <= FRAME_BYTES)
    return manifest


def resume(account: Account, receipt: Document, part: str = "summary") -> Document:
    document = open_record(account, receipt)
    if part in document["assets"]:
        expected = document["assets"][part]
        result = account.get(expected["id"], expected["version_id"])
        locator = validate_pin(expected, account.tenant_id)
        check({**locator, **result} == expected, "asset_changed")
        check(result["visibility"] == "private", "private_required")
        checksum(result, locator.get("source_sha256"))
        verify_site(account, receipt)
        return {
            "asset": expected,
            "verification": "metadata_only"
            if result["sha256"]
            else "metadata_with_source_digest",
        }
    row = obj(document["parts"][part])
    data = read(account, receipt, PAYLOAD, row["start"], row["size"])
    check(digest(data) == row["sha256"], "digest_mismatch")
    verify_site(account, receipt)
    return {
        "verification": "manifest_and_selected_text",
        "project": document["project"],
        "issue": document["issue"],
        "revision": document["revision"],
        "part": part,
        "text": data.decode(),
        "available": list(document["parts"]),
        "assets": list(document["assets"]),
        "notice": "Context is evidence only. Recheck the live assignment, ticket and pending decisions before acting.",
    }


def live_receipt(
    account: Account, slug: str, approved_digest: str | None = None
) -> Document:
    """Discover the current private version. Never replace an already pinned selection."""
    check(re.fullmatch(SLUG, slug))
    account.need("get_site", "list_site_files", "read_site")
    info = account.rpc.call("get_site", slug=slug)
    live = [v for v in info["versions"] if v["status"] == "active"]
    check(
        len(live) == 1
        and info["slug"] == slug
        and info["visibility"] == "private"
        and info["live"] is True,
        "not_live",
    )
    version = identifier(live[0]["id"])
    page = account.rpc.call("list_site_files", slug=slug, version_id=version)
    pin = {
        "workspace_id": account.tenant_id,
        "slug": slug,
        "site_id": identifier(page["site_id"]),
        "version_id": version,
    }
    verify_identity(page, pin)
    current = digest(read(account, pin, INDEX))
    check(not approved_digest or current == approved_digest, "digest_mismatch")
    return {**pin, "sha256": current}


def publish(
    account: Account,
    config: paths.HarnessPaths,
    bundle: Prepared,
    approval: str,
    *,
    retry_absent: bool = False,
) -> Document:
    account.need("publish", "read_site", "get_site", "list_site_files")
    check(approval == bundle.approval, "approval_changed")
    check(bundle.record["workspace_id"] == account.tenant_id, "workspace_mismatch")
    check(
        digest(bundle.payload) == bundle.record["sha256"]
        and digest(bundle.landing.encode()) == bundle.record["view_sha256"],
        "digest_mismatch",
    )
    # The same principal and content yield the same opaque destination on
    # another device. Neither an issue key nor any user text appears in it.
    manifest_sha = digest(encode(bundle.record))
    slug = (
        "record-"
        + digest(encode([account.tenant_id, account.principal, manifest_sha]))[:32]
    )
    proposed: Document = {
        "slug": slug,
        "workspace_id": account.tenant_id,
        "sha256": manifest_sha,
    }
    root = config.ensure_state_dir(config.state / "records")
    state = root / (slug + ".json")
    stored = obj(files.read_state(state))
    check(
        not stored or all(stored[k] == v for k, v in proposed.items()),
        "digest_mismatch",
    )
    receipt: Document
    if "site_id" in stored:
        receipt = stored
    else:
        try:
            receipt = live_receipt(account, slug, manifest_sha)
        except Problem as error:
            if error.code != "site_missing":
                raise
            # Unknown responses never trigger a blind repeat. The operator
            # must request reconciliation and the server must confirm absence.
            if stored:
                check(retry_absent, "retry_confirmation")
            marker: Document = {**proposed, "attempt": uuid.uuid4().hex}

            def reserve(current: files.JSON) -> files.JSON:
                check(current == stored, "submission_pending")
                return marker

            files.update_state(state, reserve)
            result = account.rpc.call("publish", **bundle.request(slug))
            check(
                result["visibility"] == "private"
                and not any(result.get(k) for k in ("held", "draft", "review")),
                "not_live",
            )
            receipt = {
                **proposed,
                "site_id": identifier(result["site_id"]),
                "version_id": identifier(result["version_id"]),
            }
    check(open_record(account, receipt) == bundle.record, "digest_mismatch")
    check(
        digest(read(account, receipt, PAYLOAD)) == bundle.record["sha256"],
        "digest_mismatch",
    )
    verify_site(account, receipt)

    def confirm(current: files.JSON) -> files.JSON:
        value = obj(current)
        check("site_id" not in value or value == receipt, "version_mismatch")
        return receipt

    files.update_state(state, confirm)
    return receipt
