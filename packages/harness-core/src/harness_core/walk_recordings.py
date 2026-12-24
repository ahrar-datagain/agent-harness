"""The recordings of a walk, in the owner's own bucket.

A recording is a site of its own beside the walk, made by `colophon storage add` as the person who is signed
in. The page never learns that: a `_redirects` file in the walk leads from the recording's place to it, so
the page goes out and comes back as it lies in the folder, and every version keeps its own recordings.

Two sites have two settings for who may open them. A recording is made with exactly the access of its walk,
and nothing is finished while one of them differs (`prove`, `ends`). That part goes away once Colophon can
attach a recording to the walk's own site. This module never changes an access and deletes nothing.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote

from harness_core import colophon_tickets, leak
from harness_core.errors import HarnessError, render
from harness_core.leak import media
from harness_core.walk_folder import RECORDINGS, Refused, Stop, Walk

if TYPE_CHECKING:
    from harness_core.walks import Service

LINES: Final = "_redirects"
_PRESS: Final = "https://app.colophon.here/storage"


class Recordings:
    """The recordings of one walk that go into the bucket, and which of them are there already."""

    def __init__(
        self,
        service: Service,
        subject: str,
        access: str,
        walk: Walk,
        rules: leak.Ruleset,
        in_bucket: bool,
        wait: Callable[[str], None],
    ) -> None:
        self.sent = {
            name: file
            for name, file in walk.files.items()
            if in_bucket and media.suffix(name) in RECORDINGS
        }
        self._service, self._access, self._rules = service, access, rules
        self._folder, self._wait = walk.beside, wait
        # The same recording of the same walk has the same number, however often it is sent. A walk of the
        # team and one that anyone can open never share one: a recording has a single access.
        self.numbers = {
            name: str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    "\n".join((service.workspace, subject, access, name, digest)),
                )
            )
            for name, (_, digest) in self.sent.items()
        }
        there = stored(service, set(self.numbers.values()))
        self.known = {
            name: there[number]
            for name, number in self.numbers.items()
            if number in there
        }
        self._to = self._connection() if self.missing else ""
        self._under_way = ""
        self.arrived = False

    @property
    def missing(self) -> list[str]:
        return [name for name in self.sent if name not in self.known]

    def _connection(self) -> str:
        """The one bucket of the person signed in that takes uploads, or what has to be pressed first."""
        self._wait(
            "Asking Colophon for your bucket. It is slow to answer, that can take a minute or more."
        )
        done = colophon_tickets.storage(
            ["list"], self._service.workspace, stopping=self._service.stopping
        )
        said, _ = self._service.understood(done, self._rules)
        if done.returncode:
            if "unknown command" in said or "--workspace-id is for" in said:
                said = "this version of the program knows no bucket yet"
            raise Stop(f"A recording goes into your bucket. Colophon said: {said}")
        own = [one for one in json.loads(done.stdout)["connections"] if one["yours"]]
        takes = [one for one in own if one["uploading"]]
        if len(takes) == 1:
            return takes[0]["id"]
        if takes:
            names = ", ".join(one["name"] for one in takes)
            raise Stop(
                f"A recording goes into your bucket, and more than one takes uploads: {names}. Leave "
                f"uploads on for one of them at {_PRESS}, Workspace connections."
            )
        raise Stop(
            f"A recording goes into your bucket, and uploads to it are off. Press Enable uploads at {_PRESS}, "
            f"Workspace connections, {own[0]['name']}."
            if own
            else "A recording goes into your bucket, and none of yours is connected. Press Connect a bucket at "
            f"{_PRESS}, Your connections, and then Enable uploads."
        )

    def send(self) -> None:
        """Add what is not there yet, one after the other, with the access of the walk from the start."""
        for name in self.missing:
            number, size = self.numbers[name], self.sent[name][0]
            self._under_way = name
            self._wait(f"Sending {name}, {size / 1e6:.1f} MB, into your bucket.")
            args = ["add", str(self._folder / name), f"--visibility={self._access}"]
            args += [f"--request-id={number}", f"--to={self._to}"]
            try:
                done = colophon_tickets.storage(
                    args,
                    self._service.workspace,
                    stopping=self._service.stopping,
                    timeout=300 + size // 1_000_000,
                )
                said, refused = self._service.understood(done, self._rules)
                said = f"Colophon said: {said}"
            except HarnessError as error:
                said = f"The program colophon failed: {render(error)}"
                refused = error.code != "colophon_timeout"
            # What counts is what is there, not what the program said.
            if (file := stored(self._service, {number}).get(number)) is None:
                way = " Another name in the folder gives the recording a new id."
                raise (Refused if refused else Stop)(
                    f"{name}: {said}{way if 'deleted since' in said else ''}"
                )
            self.known[name] = file
            self._under_way, self.arrived = "", True

    @contextmanager
    def open_alone(self, live: Mapping[str, str], said: list[str]) -> Generator[None]:
        """Name every recording that is open and has no page yet, should this end before the page is out."""
        try:
            yield
        except BaseException:
            if self._access == "unlisted":
                said += [
                    f"{name}, {file['url']}"
                    for name, file in self.known.items()
                    if file["url"] and live.get(name) != file["url"]
                ]
                if name := self._under_way:
                    said.append(f"{name} perhaps, as media-{self.numbers[name]}")
            raise

    def prove(self) -> None:
        """Read every recording back and try its address signed out."""
        self.ends()
        for name, file in self.known.items():
            path = f"storage/files/{file['id']}/content?version_id={file['version_id']}"
            sent, site = self.sent[name], file["site_id"]
            if not self._service.read(path, name, sent, site):
                raise Stop(f"Not the same as here: {name}")
            self._service.door(
                file["url"], name, sent, site, self._access == "unlisted"
            )

    def ends(self) -> str | None:
        """When the first of the recordings ends, if one does. Stops if one is not as its walk is."""
        ends: list[str] = []
        for name, file in self.known.items():
            path = f"storage/files/{file['id']}?version_id={file['version_id']}"
            now = self._service.json(path).get("file", {})
            site = self._service.json(f"sites/{file['site_id']}")
            found = [one["visibility"] if one else "gone" for one in (now, site)]
            seen: set[str] = set(found)
            if now.get("state") != "live" or seen != {self._access}:
                raise Stop(
                    f"{name} is {' or '.join(sorted(seen))} ({now.get('state', 'deleted')}), and its "
                    f"walk is {self._access}. Have this address checked now: {file['url'] or file['slug']}"
                )
            self.known[name] = now
            ends += [site["expires_at"]] if site["expires_at"] else []
        return min(ends, default=None)

    def write(self, copy: Path) -> tuple[int, str]:
        """Put what leads from the place of each recording to where it is into the walk's copy."""
        lines = "".join(
            f"/{name} {file['url']} 302\n" for name, file in sorted(self.known.items())
        ).encode()
        (copy / LINES).write_bytes(lines)
        return len(lines), hashlib.sha256(lines).hexdigest()

    def against(
        self, live: Mapping[str, str]
    ) -> tuple[list[str], list[str], list[str]]:
        """Which recordings are added, changed and removed against those of the live version."""
        urls = {name: file["url"] for name, file in self.known.items()}
        return (
            [name for name in self.sent if name not in live],
            [
                name
                for name in self.sent
                if name in live and live[name] != urls.get(name)
            ],
            [name for name in live if name not in self.sent],
        )

    def record(self, last: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
        """What a later clean-up has to know. Deleting the walk's own site leaves its recordings where they are.

        Those of earlier versions are carried on from the ``last`` record, so the newest one names them all.
        """
        keep = ("id", "site_id", "version_id", "url", "etag", "size", "sha256")
        now: dict[str, Any] = {
            name: {key: self.known.get(name, {"id": number}).get(key) for key in keep}
            for name, number in self.numbers.items()
        }
        before: dict[str, Any] = dict((last or {}).get("earlier_recordings", {}))
        for name, one in (last or {}).get("recordings", {}).items():
            before[one["id"]] = {"name": name, **one}
        for number in self.numbers.values():
            before.pop(number, None)
        return {"recordings": now, "earlier_recordings": before}


def stored(service: Service, numbers: set[str]) -> dict[str, dict[str, Any]]:
    """Those of these files that are in the storage of the workspace. The list has the newest first."""
    found: dict[str, dict[str, Any]] = {}
    cursor: str | None = ""
    while cursor is not None and found.keys() != numbers:
        page = service.json(f"storage/files?limit=200{cursor}")
        found |= {file["id"]: file for file in page["files"] if file["id"] in numbers}
        cursor = page["next"] and f"&cursor={quote(page['next'], safe='')}"
    return found


def read_lines(text: str) -> dict[str, str]:
    """The recordings a version of a walk leads to, by their place in it."""
    rows = [line.split() for line in text.splitlines()]
    return {row[0].lstrip("/"): row[1] for row in rows}
