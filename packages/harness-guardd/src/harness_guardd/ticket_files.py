"""Private, human-readable fallback for explicit ticket creation.

One immutable UTF-8 document per submission, including a batch. A small reservation
pins its UTC day, time and input fingerprint before publication. A retry can
finish an interrupted write without searching history or allocating another ID.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from harness_core import clock, files, paths, project
from harness_core.errors import HarnessError
from harness_core.skills import tree
from harness_tickets.cli import LOCAL_KEY, PROJECT, unique
from harness_tickets.contract import Document, Problem

_DAY = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_FILE = r"[0-9]{9}-[a-f0-9]{32}\.txt"


@contextmanager
def _storage() -> Generator[None]:
    try:
        yield
    except Problem:
        raise
    except (
        OSError,
        HarnessError,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        OverflowError,
        AttributeError,
    ):
        raise Problem("local_storage") from None


def _encode(record: Document) -> bytes:
    return (
        json.dumps(
            record, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2
        )
        + "\n"
    ).encode()


def _pack(record: Document) -> bytes:
    # Detect accidental edits or an incomplete copy before showing a saved ticket.
    return _encode({**record, "checksum": hashlib.sha256(_encode(record)).hexdigest()})


def _read(path: Path) -> Document | None:
    saved = project.regular(path, private=True)
    if saved is None:
        return None
    data: Document = json.loads(saved.raw, object_pairs_hook=unique)
    if type(data) is not dict or data.get("schema") != 1:
        raise Problem("local_storage")
    if data.pop("checksum", None) != hashlib.sha256(_encode(data)).hexdigest():
        raise Problem("local_storage")
    return data


def _names(folder: Path, pattern: str) -> list[str]:
    try:
        with tree.directory(folder, owned=True) as fd:
            if os.fstat(fd).st_mode & 0o077:
                raise Problem("local_storage")
            return sorted(
                (n for n in os.listdir(fd) if re.fullmatch(pattern, n)), reverse=True
            )
    except FileNotFoundError:
        return []


def _path(folder: Path, meta: Document) -> Path:
    at = meta["created_at"]
    clock.parse_utc_stamp(at)
    stamp = at[11:23].replace(":", "").replace(".", "")
    return folder / at[:10] / f"{stamp}-{uuid.UUID(meta['request_id']).hex}.txt"


def _info(path: Path, meta: Document) -> Document:
    return {
        "storage": "local",
        "path": str(path),
        **{
            k: meta[k]
            for k in (
                "project",
                "request_id",
                "created_at",
                "delivery",
                "reason",
                "confirmed_issues",
                "confirmed_keys",
            )
        },
    }


def _summary(row: Document) -> Document:
    return {"key": row["key"], "summary": row["details"]["summary"]}


def _rows(body: Document) -> list[Document]:
    rows: list[Document] = body.get("issues", [body])
    if not rows or any(
        type(row) is not dict
        or type(row.get("summary")) is not str
        or not row["summary"].strip()
        for row in rows
    ):
        raise Problem("invalid_input")
    return rows


class TicketFiles:
    def __init__(self, loc: paths.HarnessPaths, cfg: Document, job: Document):
        self.loc = loc
        self.job = job
        scope = "offline"
        if cfg and job.get("local") != "offline":
            namespace = json.dumps(
                [cfg["base_url"].rstrip("/").lower(), cfg["workspace"]]
            )
            scope = hashlib.sha256(namespace.encode()).hexdigest()
        self.root = loc.tickets_dir / scope
        self.key = job.get("key", "").partition("-")[0]
        if job["action"] != "projects" and not re.fullmatch(PROJECT, self.key):
            raise Problem("invalid_input")
        self.folder = self.root / self.key

    def projects(self) -> Document:
        with _storage():
            names = _names(self.root, PROJECT)
            names.reverse()
            cursor = self.job.get("cursor")
            if cursor is not None and cursor not in names:
                raise Problem("bad_cursor")
            start = names.index(cursor) if cursor else 0
            stop = start + self.job.get("page_size", 200)
            return {
                "storage": "local",
                "directory": str(self.root),
                "projects": [{"key": key} for key in names[start:stop]],
                "next": names[stop] if stop < len(names) else None,
            }

    @contextmanager
    def attempt(self) -> Generator[bool]:
        """Reserve a remote attempt before preflight. Never hold a lock across HTTP.

        An overlapping caller gets a pending result, not a second POST or
        contradictory local receipt. If a worker died before recording an
        outcome, keep the next retry local and mark delivery uncertain.
        """
        with _storage():
            request = str(uuid.UUID(self.job["request_id"]))
            token = hashlib.sha256(
                f"{self.root.name}/{self.key}/{request}".encode()
            ).hexdigest()
            folder = self.loc.ensure_state_dir(self.loc.state / "ticket-attempts")
            pending = folder / (token + ".json")
            fingerprint = hashlib.sha256(_encode(self.job["body"])).hexdigest()
            with files.exclusive_lock(folder / ".change.lock"):
                prior = _read(pending)
                if prior:
                    if prior["sha256"] != fingerprint:
                        raise Problem("request_changed")
                    if type(prior["pid"]) is not int or prior["pid"] < 1:
                        raise Problem("local_storage")
                    try:
                        os.kill(prior["pid"], 0)
                    except ProcessLookupError:
                        pass
                    else:
                        raise Problem("request_pending")
                files.atomic_write(
                    pending,
                    _pack({"schema": 1, "pid": os.getpid(), "sha256": fingerprint}),
                )
        try:
            yield prior is not None
        finally:
            with _storage():
                # harness: allow-private-unlink Request-specific private ticket-attempts marker reserved under .change.lock.
                pending.unlink()

    def _index(self, request: str) -> Path:
        return self.folder / ".requests" / (uuid.UUID(request).hex + ".json")

    def _reserve(
        self,
        index: Path,
        request: str,
        tag: str,
        fingerprint: str,
        reason: Problem | None,
        sent: bool,
    ) -> tuple[Document, bool]:
        meta = _read(index)
        replay = meta is not None
        if meta is None:
            if reason is None:
                raise Problem("local_storage")
            meta = {
                "schema": 1,
                "project": self.key,
                "scope": self.root.name,
                "request_id": request,
                "created_at": clock.utc_stamp(clock.read_ns()),
                "agent": tag,
                "sha256": fingerprint,
                "delivery": "unconfirmed" if sent else "not_sent",
                "reason": "tickets_" + reason.code,
                "confirmed_issues": reason.completed or 0,
                "confirmed_keys": reason.confirmed,
                "status": reason.status,
                "retry_after_seconds": reason.retry,
            }
            files.atomic_write(index, _pack(meta))
        if (
            meta["request_id"] != request
            or meta["project"] != self.key
            or meta["scope"] != self.root.name
        ):
            raise Problem("local_storage")
        if meta["sha256"] != fingerprint:
            raise Problem("request_changed")
        return meta, replay

    def create(
        self, tag: str, reason: Problem | None = None, *, sent: bool = False
    ) -> Document | None:
        """If no failure is supplied only return an existing local request."""
        with _storage():
            request = str(uuid.UUID(self.job["request_id"]))
            index = self._index(request)
            if reason is None and _read(index) is None:
                return None
            body: Document = self.job["body"]
            rows = _rows(body)
            fingerprint = hashlib.sha256(_encode(body)).hexdigest()
            self.loc.ensure_state_dir(index.parent)
            with files.exclusive_lock(self.folder / ".write.lock"):
                meta, replay = self._reserve(
                    index, request, tag, fingerprint, reason, sent
                )
                path = _path(self.folder, meta)
                start: int = meta["confirmed_issues"]
                if not 0 <= start < len(rows):
                    raise Problem("local_storage")
                prefix = f"{self.key}-LOCAL-{uuid.UUID(request).hex}-"
                items: list[Document] = [
                    {
                        "key": f"{prefix}{i + 1}",
                        "details": rows[i],
                    }
                    for i in range(start, len(rows))
                ]
                document = {**meta, "issues": items}
                self.loc.ensure_state_dir(path.parent)
                saved = project.regular(path, private=True)
                payload = _pack(document)
                if saved is None:
                    files.atomic_write(path, payload)
                elif saved.raw != payload:
                    raise Problem("local_storage")
            answer = {**_info(path, meta), "replayed": replay}
            if "issues" in body:
                answer["issues"] = [_summary(item) for item in items]
            else:
                answer["issue"] = _summary(items[0])
            if meta["delivery"] == "unconfirmed":
                error = Problem(
                    meta["reason"].removeprefix("tickets_"),
                    status=meta["status"],
                    retry=meta["retry_after_seconds"],
                )
                error.completed = start
                error.confirmed = meta["confirmed_keys"]
                error.local = answer
                raise error
            return answer

    def view(self) -> Document:
        key = self.job["key"]
        match = re.fullmatch(LOCAL_KEY, key)
        if not match:
            raise Problem("invalid_input")
        with _storage():
            request = str(uuid.UUID(match[2]))
            meta = _read(self._index(request))
            if meta is None:
                raise Problem("local_missing")
            path = _path(self.folder, meta)
            record = _read(path)
            if (
                record is None
                or meta["request_id"] != request
                or meta["project"] != self.key
                or meta["scope"] != self.root.name
                or any(record.get(k) != v for k, v in meta.items())
            ):
                raise Problem("local_storage")
            rows: list[Document] = record["issues"]
            i = int(match[3]) - 1 - int(meta["confirmed_issues"])
            if not 0 <= i < len(rows) or rows[i]["key"] != key:
                raise Problem("local_missing")
            return {
                **_info(path, meta),
                "issue": {**_summary(rows[i]), "details": rows[i]["details"]},
            }

    def listing(self) -> Document:
        """Page by UTC day, immutable file name and row. No scan of other dates for --date."""
        cursor = self.job.get("cursor")
        size = self.job.get("page_size", 200)
        if type(size) is not int or not 1 <= size <= 200:
            raise Problem("invalid_input")
        if cursor is not None and not re.fullmatch(
            _DAY + "/" + _FILE + r":[0-9]+", cursor
        ):
            raise Problem("bad_cursor")
        wanted = self.job.get("date")
        if wanted and not re.fullmatch(_DAY, wanted):
            raise Problem("invalid_input")
        try:
            tz = clock.zone(self.job.get("zone")) if wanted else dt.UTC
            date = dt.date.fromisoformat(wanted) if wanted else None
            days = (
                [(date + dt.timedelta(days=i)).isoformat() for i in (1, 0, -1)]
                if date
                else []
            )
        except ValueError, TypeError, OverflowError, HarnessError:
            raise Problem("invalid_input") from None
        with _storage():
            if date is None:
                days = _names(self.folder, _DAY)
            issues: list[Document] = []
            page: Document = {
                "storage": "local",
                "project": self.key,
                "directory": str(self.folder),
                "issues": issues,
                "next": None,
            }
            first, _, offset = (cursor or "").partition(":")
            for day in days:
                if first and day > first[:10]:
                    continue
                for file in _names(self.folder / day, _FILE):
                    pos = f"{day}/{file}"
                    if first and pos > first:
                        continue
                    if first and pos != first:
                        raise Problem("bad_cursor")
                    if date:
                        # The file name encodes UTC. Skip adjacent-day submissions
                        # before reading their bodies, including across a DST change.
                        stamp = f"{day}T{file[:2]}:{file[2:4]}:{file[4:6]}.{file[6:9]}Z"
                        if clock.local_date(clock.parse_utc_stamp(stamp), tz) != date:
                            continue
                    path = self.folder / day / file
                    data = _read(path)
                    if (
                        data is None
                        or _path(self.folder, data) != path
                        or data["project"] != self.key
                        or data["scope"] != self.root.name
                    ):
                        raise Problem("local_storage")
                    rows: list[Document] = data["issues"]
                    index = int(offset) if first else 0
                    if index >= len(rows):
                        raise Problem("bad_cursor")
                    first = ""
                    for i in range(index, len(rows)):
                        if len(issues) == size:
                            page["next"] = f"{pos}:{i}"
                            return page
                        issues.append(
                            {
                                **_summary(rows[i]),
                                "created_at": data["created_at"],
                                "delivery": data["delivery"],
                                "path": str(path),
                            }
                        )
            if first:
                raise Problem("bad_cursor")
            return page
