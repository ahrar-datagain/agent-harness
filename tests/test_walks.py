"""A walk is finished only when every byte came back from the service and the door was tried from outside.

The stand-in service below follows Colophon as read and measured on 2026-12-23: it writes its own tags into
every page, a new site that names no access is open to anyone with the link, and a closed site answers every
signed-out request with its gate.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import http.server
import itertools
import json
import linecache
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from gc import collect
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

import harness_cli
from harness_core import (
    colophon_tickets,
    creds,
    files,
    fs,
    gc,
    paths,
    receipts,
    walk_due,
    walk_folder,
    walks,
)
from harness_core.errors import HarnessError
from harness_core.stopping import Stopping

KEY = "colo_test_" + "k" * 24


def _chunk(name: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(name + data)
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", crc)


def png(shade: int = 0, *more: bytes, end: bytes = b"") -> bytes:
    """A real picture of one pixel, with more blocks before its end or something behind it."""
    head = _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
    pixel = _chunk(b"IDAT", zlib.compress(bytes([0, shade])))
    blocks = [b"\x89PNG\r\n\x1a\n", head, *more, pixel, _chunk(b"IEND", b""), end]
    return b"".join(blocks)


def jpg(*blocks: tuple[int, bytes], end: bytes = b"") -> bytes:
    marks = [struct.pack(">HH", m, len(d) + 2) + d for m, d in blocks]
    scan = b"\xff\xda\x00\x03\x01pixels\xff\x00pixels\xff\xd9"
    return b"\xff\xd8" + b"".join(marks) + scan + end


def webp(*blocks: tuple[bytes, bytes], end: bytes = b"") -> bytes:
    data = b"".join(
        name + struct.pack("<I", len(d)) + d + b"\0" * (len(d) % 2)
        for name, d in ((b"VP8 ", b"pixels"), *blocks)
    )
    return b"RIFF" + struct.pack("<I", len(data) + 4) + b"WEBP" + data + end


PNG = png()
COLOURS = [b"sRGB", b"gAMA", b"cHRM", b"iCCP", b"pHYs", b"tIME", b"bKGD", b"sBIT"]
ADOBE = b"Adobe\0\x64\0\0\0\0\1"
JFIF = b"JFIF\0\1\2\0\0\1\0\1\0\0"
MP4 = b"\0\0\0\x20ftypisom" + bytes(60)
WEBM = b"\x1aE\xdf\xa3" + b"\x42\x82\x84webm" + bytes(60)
PAGE = (
    '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>An invented walk</title>\n'
    '<link rel="stylesheet" href="walk.css">\n</head>\n<body>\n<img src="pictures/01_garden_1440.png">\n'
    '<img src="./02-garden.png"><a href="https://example.com/">out</a>\n'
    '<video src="walk.mp4"></video><a href="walk.webm">the other form</a>\n</body>\n</html>\n'
)
PROGRAM = """#!{python}
import base64, json, os, sys, urllib.request
from pathlib import Path
def post(path, data):
    url = os.environ["COLOPHON_API"] + path
    with urllib.request.urlopen(urllib.request.Request(url, json.dumps(data).encode())) as answer:
        return json.load(answer)
above = Path(f"/proc/{{os.getppid()}}/cmdline")
post("/ran", {{"args": sys.argv[1:], "key": os.environ.get("COLOPHON_TOKEN"), "tmp": os.environ.get("TMPDIR"), "pid": os.getpid(),
              "above": above.read_bytes().decode() if above.exists() else ""}})
if sys.argv[1] == "storage":
    path = Path(sys.argv[3]) if sys.argv[2] == "add" else None
    file = {{"name": path.name, "data": base64.b64encode(path.read_bytes()).decode()}} if path else {{}}
    answer = post("/storage", {{"args": sys.argv[2:]}} | file)
    print(answer["out"])
    print(answer["err"], file=sys.stderr)
    sys.exit(answer["exit"])
folder = Path(sys.argv[2])
sent = {{p.relative_to(folder).as_posix(): base64.b64encode(p.read_bytes()).decode()
        for p in folder.rglob("*") if p.is_file()}}
answer = post("/publish", {{"args": sys.argv[3:], "files": sent}})
print(answer["out"])
print(answer["err"], file=sys.stderr)
sys.exit(answer["exit"])
"""


def dressed(page: bytes, site: str) -> bytes:
    """A page as Colophon stores it."""
    previews = (
        b'<meta property="og:title" content="An invented walk" data-colophon-card>'
        b'<meta property="og:image" content="https://app.example/og/1.png" data-colophon-card>'
        b'<meta name="twitter:card" content="summary_large_image" data-colophon-card>'
    )
    counter = f'<script defer src="/colophon.js" data-site="{site}"></script>'.encode()
    top = page.index(b'<meta charset="utf-8">') + len(b'<meta charset="utf-8">')
    end = page.index(b"</head>")
    return page[:top] + previews + page[top:end] + counter + page[end:]


def cloudflare() -> bytes:
    """What stands in front of Colophon writes this into every open page, new each time (shortened)."""
    ray = uuid.uuid4().hex[:16]
    return (
        "<script>(function(){function c(){var b=a.contentDocument;if(b){var d=b.createElement('script');"
        f"d.innerHTML=\"window.__CF$cv$params={{r:'{ray}',t:'MTc5ODAwOTM1Nw=='}};"
        f"var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray={ray}';\"}}}}}})();</script>"
    ).encode()


class Colophon(http.server.ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server_port}"
        self.sites: dict[str, dict[str, Any]] = {}
        self.stored: dict[str, dict[str, bytes]] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.ran: list[dict[str, Any]] = []
        self.at: Callable[[str], None] = lambda moment: None
        self.answer: dict[str, Any] = {}
        self.status = "active"
        self.unnamed = "unlisted"
        self.door: dict[str, Any] = {}
        self.busy = 0
        self.ending = "length"  # Or "chunked" or "closed": how whoever reads an answer learns that it is whole.
        self.replies: dict[str, tuple[int, bytes]] = {}
        self.bucket: dict[str, dict[str, Any]] = {}
        self.connections = [
            {"id": "c1", "name": "Media", "yours": True, "uploading": True}
        ]
        self.adding: dict[str, Any] = {}
        self.later = timedelta()  # How far its clock is ahead of this machine's.

    def now(self) -> datetime:
        return datetime.now(UTC) + self.later

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exception(), ConnectionError):  # Its caller was killed.
            super().handle_error(request, client_address)

    def store(self, slug: str, name: str, access: str, sent: dict[str, bytes]) -> None:
        site = self.sites.setdefault(
            slug,
            {
                "id": str(uuid.uuid4()),
                "slug": slug,
                "visibility": access or self.unnamed,
                "url": f"{self.address}/{slug}/",
                "versions": [],
                "live_version_id": None,
                "expires_at": None,
            },
        )
        site["name"], site["visibility"] = name, access or site["visibility"]
        version = str(uuid.uuid4())
        self.stored[version] = {
            path: dressed(data, site["id"]) if path.endswith(".html") else data
            for path, data in sent.items()
        }
        made: dict[str, Any] = {
            "id": version,
            "status": self.status,
            "created_at": self.now().isoformat(),
            "changes": None,
        }
        if site["versions"]:
            now, old = self.stored[version], self.stored[site["versions"][0]["id"]]
            made["changes"] = {
                "added": len(now.keys() - old.keys()),
                "removed": len(old.keys() - now.keys()),
                "changed": sum(now[one] != old[one] for one in now.keys() & old.keys()),
            }
        site["versions"].insert(0, made)
        if self.status == "active":
            site["live_version_id"] = version

    def live(self, slug: str) -> dict[str, bytes]:
        return self.stored[self.sites[slug]["live_version_id"]]


class Handler(http.server.BaseHTTPRequestHandler):
    server: Colophon  # pyright: ignore[reportIncompatibleVariableOverride]

    def log_message(self, format: str, *args: object) -> None:
        pass

    def date_time_string(self, timestamp: float | None = None) -> str:
        return format_datetime(self.server.now(), usegmt=True)

    def reply(self, status: int, body: bytes, **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        ending = self.server.ending if self.command == "GET" else "length"
        if ending == "length":
            self.send_header("Content-Length", str(len(body)))
        elif ending == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
            some = b"%x\r\n%b\r\n" % (len(body), body) if body else b""
            body = some + b"0\r\n\r\n"
        self.end_headers()
        self.wfile.write(body)

    def other(self) -> None:
        self.server.calls.append((self.command, self.path, ""))
        self.reply(405, b"{}")

    do_DELETE = do_PATCH = do_PUT = other

    def do_POST(self) -> None:
        colophon = self.server
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/ran":
            colophon.ran.append(data)
            return self.reply(200, b"{}")
        if self.path == "/storage":
            return self.storage(data)
        if self.path != "/publish":
            return self.other()
        colophon.at("before the publish is stored")
        if self.gone():
            return None  # Whoever was sending is gone, so nothing arrived whole.
        args = [
            part
            for arg in data["args"]
            for part in (arg.split("=", 1) if arg.startswith("--name=") else [arg])
        ]
        flags = dict(zip(args[::2], args[1::2], strict=True))
        if not colophon.answer.get("refused"):
            sent = {
                name: base64.b64decode(text) for name, text in data["files"].items()
            }
            access = flags.get("--visibility", "")
            colophon.store(flags["--slug"], flags["--name"], access, sent)
        colophon.at("after the publish is stored")
        answer = {"out": "https://…", "err": "", "exit": 0} | colophon.answer
        self.reply(200, json.dumps(answer).encode())

    def gone(self) -> bool:
        waiting = select.select([self.connection], [], [], 0)[0]
        return bool(waiting) and not self.connection.recv(1, socket.MSG_PEEK)

    def storage(self, data: dict[str, Any]) -> None:
        """`colophon storage list` and `colophon storage add`, as pull request 359 of Colophon has them."""
        colophon, (action, *args) = self.server, data["args"]
        done: dict[str, Any] = {"out": "", "err": "", "exit": 0}
        if action == "list":
            out = {"connections": colophon.connections, "files": []}
            done |= {"out": json.dumps(out)} | colophon.answer.get("list", {})
            return self.reply(200, json.dumps(done).encode())
        colophon.at("before a recording is stored")
        if self.gone():
            return None
        flags = dict(arg[2:].split("=") for arg in args[1:] if "=" in arg)
        number = flags["request-id"]
        if number in colophon.bucket:
            done |= {"exit": 1, "err": f"error: request id {number} is taken"}
        elif not colophon.adding.get("refused"):
            body = base64.b64decode(data["data"])
            stem, _, end = data["name"].rpartition(".")
            path = f"_media/{number}/{re.sub('[^a-z0-9]+', '-', stem.lower())}.{end}"
            colophon.store(
                *(f"media-{number}", data["name"], flags["visibility"]),
                {"index.html": PAGE.encode(), path: body},
            )
            site = colophon.sites[f"media-{number}"]
            colophon.bucket[number] = {
                "path": path,
                "file": {
                    **{"id": number, "site_id": site["id"], "etag": '"1"'},
                    **{"version_id": site["live_version_id"], "size": len(body)},
                    **{"sha256": hashlib.sha256(body).hexdigest(), "state": "live"},
                    **{"slug": site["slug"], "url": site["url"] + path},
                    **{"created_at": colophon.now().isoformat()},
                },
            }
        colophon.at("after a recording is stored")
        self.reply(200, json.dumps(done | colophon.adding).encode())

    def in_bucket(self, parts: list[str], query: dict[str, list[str]]) -> None:
        """The files of the storage, as our key may read them: one a page, one by its number, its bytes."""
        colophon = self.server
        if self.headers.get("Colophon-Workspace-Id") != "w1":
            return self.reply(400, b"{}")

        def shown(kept: dict[str, Any]) -> dict[str, Any]:
            site = colophon.sites.get(kept["file"]["slug"], {"visibility": "private"})
            return kept["file"] | {"visibility": site["visibility"]}

        if len(parts) == 2:
            rows = list(reversed(colophon.bucket.values()))
            at = int(query.get("cursor", ["0"])[0])
            more = str(at + 1) if at + 1 < len(rows) else None
            return self.json(
                {"files": [shown(o) for o in rows[at : at + 1]], "next": more}
            )
        kept = colophon.bucket.get(parts[2])
        if not kept or [kept["file"]["version_id"]] != query["version_id"]:
            return self.reply(404, b"{}")
        if len(parts) == 3:
            return self.json({"file": shown(kept)})
        self.reply(200, colophon.stored[kept["file"]["version_id"]][kept["path"]])

    def do_GET(self) -> None:
        colophon, at = self.server, urlsplit(self.path)
        key = self.headers.get("Authorization", "")
        colophon.calls.append(("GET", self.path, key))
        path = unquote(at.path)
        colophon.at(f"GET {path}")
        if not path.startswith("/api/v1/"):
            return self.reader(at.path)
        for end, (status, body) in colophon.replies.items():
            if path.endswith(end):
                return self.reply(status, body)
        if colophon.busy:
            colophon.busy -= 1
            return self.reply(429, b"{}", Retry_After="0")
        if key != f"Bearer {KEY}":
            return self.reply(401, b"{}")
        parts = path.removeprefix("/api/v1/").split("/", 3)
        if parts == ["whoami"]:
            return self.json({"tenant": {"id": "w1", "subdomain": "garden"}})
        if parts[0] == "storage":
            return self.in_bucket(
                path.removeprefix("/api/v1/").split("/"), parse_qs(at.query)
            )
        everything = list(colophon.sites.values())
        if parts == ["sites"]:
            # One site a page: whoever reads only the first page misses the rest.
            start = int(parse_qs(at.query).get("cursor", ["0"])[0])
            more = str(start + 1) if start + 1 < len(everything) else None
            return self.json(
                {"sites": everything[start : start + 1], "next_cursor": more}
            )
        site = next((one for one in everything if one["id"] == parts[1]), None)
        if site is None:
            return self.reply(404, b"{}")
        if len(parts) == 2:
            return self.json(site)
        if site["live_version_id"] is None:
            return self.reply(404, b"{}")
        stored = colophon.stored[site["live_version_id"]]
        if len(parts) == 3:
            listed = [
                {"path": name, "size": len(data)} for name, data in stored.items()
            ]
            return self.json({"version_id": site["live_version_id"], "files": listed})
        self.reply(200, stored[parts[3]])

    def json(self, data: object) -> None:
        self.reply(200, json.dumps(data).encode())

    def reader(self, path: str) -> None:
        """What a browser gets. Unlike the API, Colophon looks up the address here as it was sent, `%20` and all."""
        slug, _, name = path.lstrip("/").partition("/")
        site = self.server.sites[slug]
        if self.server.door:
            return self.reply(**self.server.door)
        if site["visibility"] != "unlisted":
            return self.reply(302, b"", Location="https://app.example/gate?next=x")
        files = self.server.live(slug)
        if name not in files and "_redirects" in files:
            for line in files["_redirects"].decode().splitlines():
                source, target, status = line.split()
                if source == f"/{name}":
                    query = urlsplit(self.path).query
                    return self.reply(int(status), b"", Location=f"{target}?{query}")
        data = files.get(name or "index.html")
        if data is None:
            return self.reply(404, b"")
        if not name:
            data = data.replace(b"</body>", cloudflare() + b"</body>")
        self.reply(200, data, X_Robots_Tag="noindex, nofollow")


class Here:
    """One project, one walk folder and the stand-ins, and the command run against them."""

    def __init__(self, root: Path, colophon: Colophon, capfd: Any) -> None:
        self.colophon, self.capfd = colophon, capfd
        self.workspace, self.folder = root / "project", root / "walk"
        self.workspace.mkdir()
        subprocess.run(["git", "init", "-q", str(self.workspace)], check=True)
        (self.folder / "pictures").mkdir(parents=True)
        for name, data in {
            "index.html": PAGE.encode(),
            "walk.css": b"img{max-width:100%}\n",
            "02-garden.png": png(2),
            "pictures/01_garden_1440.png": png(1),
            "walk.mp4": MP4,
            "walk.webm": WEBM,
        }.items():
            (self.folder / name).write_bytes(data)

    def command(self, *more: str, subject: str = "walk-garden") -> list[str]:
        at = ["--workspace", str(self.workspace)]
        return ["ui", "publish", str(self.folder), *at, "--subject", subject, *more]

    def run(self, *more: str, subject: str = "walk-garden") -> tuple[int, str]:
        code = harness_cli.main(self.command(*more, subject=subject))
        said = self.capfd.readouterr()
        return code, said.out + said.err

    def local(self) -> dict[str, bytes]:
        found = (one for one in self.folder.rglob("*") if one.is_file())
        return {
            one.relative_to(self.folder).as_posix(): one.read_bytes() for one in found
        }

    def arrived(self, subject: str = "walk-garden") -> bool:
        """Whether the live version is this folder, by a comparison of the test's own."""
        live = dict(self.colophon.live(subject))
        ours = self.local()
        page = dressed(ours.pop("index.html"), self.colophon.sites[subject]["id"])
        return live.pop("index.html") == page and live == ours


OPEN = (
    *(
        "--anyone-with-the-link-can-open-it",
        "--pictures-show-data-of",
        "nobody, all invented",
    ),
    *("--every-picture-looked-at-by", "the gardener"),
)


def _no_wait(service: walks.Service, seconds: float) -> None:
    pass


def keep(secret: bytes) -> None:
    creds.put(
        *(paths.resolve(), walks.KEY),
        scope="colophon",
        label="x",
        secret_bytes=secret,
        backend="openssl-sealed",
    )


@pytest.fixture
def here(
    no_state_of_this_machine: None,  # Below, a key and a list of names go into the home folder.
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> Generator[Here]:
    colophon = Colophon()
    threading.Thread(target=colophon.serve_forever, daemon=True).start()
    program = tmp_path / "colophon"
    program.write_text(PROGRAM.format(python=sys.executable))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(program))
    monkeypatch.setenv("COLOPHON_API", colophon.address)
    # One of another workspace, left in the shell. The key of a walk is the one in the vault.
    monkeypatch.setenv("COLOPHON_TOKEN", "colo_test_of_the_shell")
    monkeypatch.setattr(walks.Service, "pause", _no_wait)
    keep(KEY.encode())
    listed = paths.resolve().leak_denylist
    listed.parent.mkdir(parents=True, exist_ok=True)
    listed.write_text("WillowMeadow\n")
    yield Here(tmp_path, colophon, capfd)
    colophon.shutdown()
    colophon.server_close()
    # Whatever a test did: the key can delete and open sites, and nothing but this ever went out.
    allowed = (
        r"/api/v1/(whoami|sites\?limit=200(&cursor=\w+)?|sites/[\w-]+(/files(/.+)?)?"
        r"|storage/files\?limit=200(&cursor=\w+)?"
        r"|storage/files/[\w-]+(/content)?\?version_id=[\w-]+)"
    )
    for method, path, key in colophon.calls:
        assert method == "GET"
        assert bool(key) == path.startswith("/api/")
        assert not key or re.fullmatch(allowed, path), path
    for ran in colophon.ran:
        if ran["args"][0] == "storage":
            # As the person who is signed in, never with the key, and only these two.
            assert ran["args"][1] in ("list", "add") and ran["key"] is None
            assert KEY not in "".join(ran["args"]) + ran["above"]
            continue
        assert ran["args"][0] == "publish"
        flags = {arg.partition("=")[0] for arg in ran["args"][2:] if arg[:2] == "--"}
        assert flags <= {"--slug", "--name", "--visibility"}
        assert KEY not in "".join(ran["args"]) + ran["above"] and ran["key"] == KEY


def test_every_file_comes_back_before_one_may_be_deleted(here: Here) -> None:
    before = here.local()
    code, said = here.run()
    assert code == 0, said
    assert here.arrived() and here.local() == before
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"
    assert here.colophon.sites["walk-garden"]["name"] == "An invented walk"
    for part in (
        "No secret or private name in the text.",
        "Not checked: what pictures and recordings show, what is said in them",
        "Sent: version 1, ",
        "Read back: 6 of 6 files are there, unchanged.",
        "Signed out: index.html, 02-garden.png, walk.mp4 refused.",
        "May be deleted here: 6 of 6 files",
        "Nothing was deleted.",
    ):
        assert part in said
    assert all(f"  {here.folder / name}\n" in said for name in before)


def _status(here: Here) -> str:
    at = ["--workspace", str(here.workspace), "--receipt", "walk-walk-garden"]
    assert harness_cli.main(["ui", "status", *at]) == 0
    return here.capfd.readouterr().out


def test_the_status_never_repeats_an_old_list_of_what_may_be_deleted(
    here: Here,
) -> None:
    code, said = here.run()
    (here.folder / "02-garden.png").write_bytes(png(9))
    (here.folder / "walk.mp4").unlink()
    shown = _status(here)
    assert code == 0 and "May be deleted here: 6 of 6" in said
    assert "May be deleted" not in shown and str(here.folder) not in shown
    for part in (
        "Sent: version 1, ",
        "Read back: 6 of 6",
        "Link: http",
        f"Proven on {datetime.now().astimezone():%m/%d/%Y} ",
        "The same command compares all files anew and lists what may be deleted here now.",
    ):
        assert part in shown
    record = receipts.latest_walk(paths.resolve(), here.workspace, "walk-garden")
    assert record and str(here.folder) not in json.dumps(record)


def test_the_same_folder_is_never_sent_twice(here: Here) -> None:
    here.run()
    code, said = here.run()
    assert code == 0 and "0 added, 0 changed, 0 removed" in said
    assert "Already there: version 1" in said and "Sent:" not in said
    assert len(here.colophon.ran) == 1 and "May be deleted here: 6 of 6" in said


def test_a_new_walk_is_a_new_version_and_shows_what_changes(here: Here) -> None:
    here.colophon.store("another", "Another", "private", {})
    here.run()
    (here.folder / "walk.webm").unlink()
    _page("walk.webm", "03.png")(here.folder)
    (here.folder / "walk.css").write_bytes(b"img{max-width:98.%}\n")
    (here.folder / "03.png").write_bytes(PNG)
    code, said = here.run("--check")
    assert code == 0 and len(here.colophon.ran) == 1
    assert "Changes against version 1: 1 added, 2 changed, 1 removed" in said
    assert "  + 03.png\n  ~ index.html\n  ~ walk.css\n  - walk.webm\n" in said
    code, said = here.run()
    assert code == 0 and "Sent: version 2" in said and here.arrived()
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"


def _alive(pid: int) -> bool:
    try:
        return (
            Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
        )
    except FileNotFoundError, ProcessLookupError:
        return False


def _stopped(
    here: Here, moment: str, stop: Callable[[int], None], *given: str
) -> tuple[int, str]:
    """Run the command as a person does, and stop it when the service sees ``moment``."""
    started: list[subprocess.Popen[str]] = []
    late: list[str] = []
    ready = threading.Event()

    def act(now: str) -> None:
        if now.endswith(moment) and ready.wait(5) and started[0].poll() is None:
            stop(started[0].pid)
            # Nothing goes on here before the run has ended, so one that waits for this answer first is too late.
            try:
                started[0].wait(20)
            except subprocess.TimeoutExpired:
                late.append(now)

    here.colophon.at = act
    command = [sys.executable, "-m", "harness_cli", *here.command(*given)]
    # As in a terminal. A script that starts the tests with `&` leaves these two ignored, and a child inherits that.
    keys = {
        one: signal.signal(one, signal.default_int_handler)
        for one in (signal.SIGINT, signal.SIGQUIT)
    }
    try:
        started.append(
            subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
        )
    finally:
        for one, was in keys.items():
            signal.signal(one, was)
    ready.set()
    said = started[0].communicate(timeout=60)[0]
    here.colophon.at = lambda now: None
    assert not late, said
    # A killed group is gone in a moment. That nothing arrived is checked by what the service stored.
    until = time.monotonic() + 5
    while any(_alive(ran["pid"]) for ran in here.colophon.ran):
        assert time.monotonic() < until
        time.sleep(0.05)
    return started[0].returncode, said


MOMENTS = [
    "GET /api/v1/whoami",
    "before the publish is stored",
    "after the publish is stored",
    "/files/walk.css",
    "GET /walk-garden/walk.mp4",
]


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_run_killed_anywhere_is_finished_by_the_same_command(
    here: Here, moment: str
) -> None:
    code, said = _stopped(here, moment, lambda pid: os.killpg(pid, signal.SIGKILL))
    assert code == -signal.SIGKILL and "May be deleted" not in said
    sent = len(here.colophon.sites)
    code, said = here.run()
    assert code == 0, said
    assert here.arrived() and list(here.colophon.sites) == ["walk-garden"]
    assert len(here.colophon.sites["walk-garden"]["versions"]) == 1
    assert len(here.colophon.ran) == (1 if sent else 1 + (moment[:6] == "before"))
    assert "May be deleted here: 6 of 6" in said
    assert _copies() == []


SIGNS = [signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT]
BUCKET = '[walks]\nrecordings = "bucket"\n'


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("sign", SIGNS)
def test_a_run_that_is_told_to_stop_ends_its_upload_and_clears_its_copy(
    here: Here, moment: str, sign: signal.Signals
) -> None:
    # To this one process, as `timeout` and a task manager do it, not to all that it started.
    code, said = _stopped(here, moment, lambda pid: os.kill(pid, sign))
    assert code == 3 and _copies() == [], said
    assert "May be deleted" not in said and "Traceback" not in said, said
    left = "NOT SENT" if moment == MOMENTS[0] else "NOT FINISHED"
    assert f"{left}. It was stopped." in said, said
    if moment in MOMENTS[:2]:
        time.sleep(0.3)
        assert not here.colophon.sites


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_signal_that_wakes_nobody_ends_the_run_all_the_same(
    here: Here, moment: str
) -> None:
    """One that comes just before a wait does not end the wait, as if another thread had got it: so that is sent here."""
    struck: list[float] = []
    over = threading.Event()

    def strike(now: str) -> None:
        if now.endswith(moment) and not struck:
            struck.append(time.monotonic())
            signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
            over.wait(10)

    here.colophon.at = strike
    code, said = here.run()
    assert time.monotonic() - struck[0] < 5, said
    over.set()
    assert code == 3 and "It was stopped." in said and _copies() == [], said


@pytest.mark.parametrize(
    ("ending", "bucket"),
    [("length", ""), ("chunked", ""), ("closed", ""), ("closed", BUCKET)],
)
def test_an_answer_that_a_signal_cuts_short_is_never_judged(
    here: Here, ending: str, bucket: str
) -> None:
    """A signal with each request of an open walk, one run after the other, and the answer right behind it."""
    (here.workspace / ".harness.toml").write_text(bucket)
    here.colophon.ending = ending
    hit, numbers = 0, itertools.count(1)
    struck: list[str] = []

    def strike(now: str) -> None:
        if now.startswith("GET ") and next(numbers) == hit:
            struck.append(now)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.02)

    here.colophon.at = strike
    # The first time from nothing. Then with everything there, so each run makes the same requests up to the last.
    for _ in range(2):
        hit = 0
        while True:
            hit, numbers, before = hit + 1, itertools.count(1), len(struck)
            code, said = here.run(*OPEN)
            if len(struck) == before:
                break
            if code == 0:
                assert "Older versions were not looked at." in said, said
                continue
            assert code == 3 and _copies() == [], said
            why = [line for line in said.splitlines() if line.startswith("NOT ")]
            assert len(why) == 1 and why[0].endswith(". It was stopped."), (
                f"{struck[-1]}: {said}"
            )
            assert " changed, " not in said or " 0 changed, 0 removed" in said, said
        assert code == 0 and "May be deleted here: 6 of 6" in said, said
    assert len(here.colophon.sites["walk-garden"]["versions"]) == 1
    # Each kind of answer was among them: a list, a file read back, and what a stranger gets.
    # Which file it was differs, because they are read at the same time.
    for kind in (r"/files$", r"/files/.", r"^GET /walk-garden/$"):
        assert any(re.search(kind, one) for one in struck), struck


@pytest.mark.parametrize("sign", SIGNS)
def test_a_second_signal_cuts_neither_the_clean_up_nor_the_last_words(
    here: Here, sign: signal.Signals
) -> None:
    def stop(pid: int) -> None:
        for one in (sign, *SIGNS, *SIGNS):
            os.kill(pid, one)
            time.sleep(0.01)

    code, said = _stopped(here, "after the publish is stored", stop)
    # Once the last word is said, the command is over. A signal then ends the process as it ends any other.
    assert code in (3, 130, *(-one for one in SIGNS)) and _copies() == [], said
    assert "NOT FINISHED. It was stopped." in said, said
    assert "run the same command again.\n" in said, said


type Step = tuple[str, str, str]


@dataclass
class Strikes:
    """Sends this process a signal at exact steps of its main thread, one after the other.

    A step is a file, a function in it, and its "call", its "return" or one of its lines.
    """

    steps: list[Step]
    sign: signal.Signals
    missed: int = 0  # Signals that the command had left to whoever started it.

    def __call__(self, frame: FrameType, event: str, arg: object) -> Any:
        if self.steps:
            file, function, moment = self.steps[0]
            code = frame.f_code
            if code.co_name == function and code.co_filename.endswith(f"/{file}"):
                line = linecache.getline(code.co_filename, frame.f_lineno).strip()
                if moment in (event, line if event == "line" else ""):
                    step = self.steps.pop(0)
                    if step not in BEFORE:
                        signal.raise_signal(self.sign)
        return self


# What has to come first. No signal is sent there.
SENDS: Step = ("walks.py", "_send", "call")
FETCHES: Step = ("walks.py", "live", "call")
PROVEN: Step = ("walks.py", "_run", "return")
BEFORE = [SENDS, FETCHES, PROVEN]
# The program that uploads runs, and nothing here knows its number yet.
STARTED: Step = ("subprocess.py", "_execute_child", "return")
# A lock of Python's own is given back for a moment. An exception there breaks it: "cannot release un-acquired lock".
LET_GO: Step = ("threading.py", "wait", "gotit = False")
CLEARS: Step = ("fs.py", "remove_tree", "call")
SAYS: Step = ("walks.py", "_reason", "return")
OLD_ONES: Step = ("walk_due.py", "look", "call")


@pytest.mark.parametrize("sign", SIGNS)
@pytest.mark.parametrize(
    ("steps", "code", "says"),
    [
        ([SENDS, STARTED], 3, "NOT FINISHED. It was stopped."),
        ([FETCHES, LET_GO], 3, "NOT FINISHED. It was stopped."),
        ([FETCHES, LET_GO, CLEARS], 3, "NOT FINISHED. It was stopped."),
        ([FETCHES, LET_GO, SAYS], 3, "NOT FINISHED. It was stopped."),
        ([PROVEN, CLEARS], 0, "May be deleted here: 6 of 6 files"),
        ([PROVEN, OLD_ONES], 0, "Older versions were not looked at. Later:"),
    ],
)
def test_a_signal_strikes_no_step_in_the_middle(
    here: Here, steps: list[Step], code: int, says: str, sign: signal.Signals
) -> None:
    strikes = Strikes([*steps], sign)

    def outside(number: int, frame: object) -> None:
        strikes.missed += 1

    # Slow enough that the main thread has to wait for what the others fetch.
    here.colophon.at = lambda now: time.sleep(0.2 if "/files" in now else 0)
    before = {one: signal.signal(one, outside) for one in SIGNS}
    sys.settrace(strikes)
    try:
        got, said = here.run()
    finally:
        sys.settrace(None)
        for one, handler in before.items():
            signal.signal(one, handler)
    left = Path(f"/proc/self/task/{threading.get_native_id()}/children").read_text()
    assert not [pid for pid in left.split() if _alive(int(pid))], said
    assert not strikes.steps and not strikes.missed, said
    assert got == code and says in said and _copies() == [], said
    assert ("NOT " in said) == (code == 3), said


def test_a_signal_after_the_end_of_the_walk_cuts_off_no_json(here: Here) -> None:
    strikes = Strikes([PROVEN, ("json/__init__.py", "dumps", "call")], signal.SIGTERM)
    sys.settrace(strikes)
    try:
        code, said = here.run("--json")
    finally:
        sys.settrace(None)
    assert not strikes.steps and code == 0 and json.loads(said)["state"] == "proven"


def test_a_private_copy_that_stays_is_named_and_the_walk_is_finished_all_the_same(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = fs.owned_tree
    calls: list[Path] = []

    def owned_tree(path: Path, *, root: Path) -> None:
        calls.append(path)
        if len(calls) == 2:
            raise OSError(errno.EIO, "x")
        real(path, root=root)

    monkeypatch.setattr(fs, "owned_tree", owned_tree)
    code, said = here.run()
    assert code == 0 and "May be deleted here: 6 of 6" in said and "NOT " not in said
    kept = paths.resolve().state / "walks" / "walk-garden"
    assert f"The private copy of this walk stays in {kept}. " in said
    assert "errno=EIO" in said
    monkeypatch.undo()


def test_a_run_that_was_told_to_ignore_a_closed_terminal_goes_on(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # As `nohup` starts it.
    here.colophon.at = lambda now: (
        os.kill(os.getpid(), signal.SIGHUP) if now.startswith("after") else None
    )
    try:
        assert here.run()[0] == 0
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


def _copies() -> list[str]:
    return [one.name for one in _state().iterdir() if one.is_dir()]


def _state() -> Path:
    return paths.resolve().state / "walks"


def _cut_off(here: Here, sent: dict[str, bytes], workspace: str = "w1") -> None:
    """The record a first send leaves when it is killed before the site's id is known."""
    record = {
        "site_id": "",
        "workspace": workspace,
        "files": {n: (len(d), hashlib.sha256(d).hexdigest()) for n, d in sent.items()},
    }
    receipts.save_walk(paths.resolve(), here.workspace, "walk-garden", record)


def test_a_first_send_that_was_cut_off_is_recognised_after_the_folder_changed(
    here: Here,
) -> None:
    _cut_off(here, here.local())
    here.colophon.store("walk-garden", "An invented walk", "private", here.local())
    (here.folder / "walk.css").write_bytes(b"p{}")
    code, said = here.run()
    assert code == 0 and "Sent: version 2" in said and here.arrived()


@pytest.mark.parametrize("versions", [1, 3])
@pytest.mark.parametrize("held", [False, True])
def test_a_site_of_somebody_else_with_the_same_names_is_never_taken_for_ours(
    here: Here, versions: int, held: bool
) -> None:
    ours = here.local()
    _cut_off(here, ours)
    if held:
        here.colophon.status = "held"
    theirs = ours if held else ours | {"walk.css": b"b{}"}
    for _ in range(versions - 1):
        here.colophon.store("walk-garden", "Theirs", "private", theirs)
    if versions > 1:
        theirs = ours  # Ours came last, onto a page that is theirs.
    here.colophon.store("walk-garden", "Theirs", "private", theirs)
    code, said = here.run()
    assert code == 3 and not here.colophon.ran
    assert "nothing shows that this project published it: Theirs, private" in said
    assert f"{versions} versions, the newest {here.colophon.status}." in said


def test_a_refused_first_send_leaves_no_record_that_could_claim_a_site(
    here: Here,
) -> None:
    here.colophon.answer = {"exit": 1, "err": "error: too many", "refused": True}
    code, said = here.run()
    assert code == 3 and "NOT SENT. Colophon said: too many" in said
    here.colophon.answer = {}
    assert not receipts.latest_walk(paths.resolve(), here.workspace, "walk-garden")
    here.colophon.store("walk-garden", "Theirs", "private", here.local())
    assert here.run()[0] == 3 and not here.colophon.ran[1:]


@pytest.mark.parametrize("known", [True, False])
def test_a_site_made_anew_under_us_stops_the_run_and_is_not_adopted(
    here: Here, known: bool
) -> None:
    if known:
        here.run()
    (here.folder / "walk.css").write_bytes(b"p{}")

    def swap(now: str) -> None:
        if now.startswith("before"):
            here.colophon.sites.clear()
            here.colophon.store("walk-garden", "Theirs", "private", {"a.css": b""})

    here.colophon.at = swap
    code, said = here.run()
    assert code == 3 and "NOT FINISHED. Somebody made this address anew" in said
    here.colophon.at = lambda now: None
    code, said = here.run()
    assert code == 3 and "nothing shows that this project published it" in said
    assert len(here.colophon.ran) == 1 + known


def _write(name: str, data: bytes) -> Callable[[Path], object]:
    def change(folder: Path) -> None:
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_bytes(data)

    return change


def _page(old: str, new: str) -> Callable[[Path], object]:
    return _write("index.html", PAGE.replace(old, new).encode())


def _on(name: str, act: Callable[[Path], object]) -> Callable[[Path], object]:
    return lambda folder: act(folder / name)


def _grow(path: Path) -> None:
    os.truncate(path, 131 * 1024**2)


def _both(*acts: Callable[[Path], object]) -> Callable[[Path], object]:
    def change(folder: Path) -> None:
        for act in acts:
            act(folder)

    return change


def _body(more: str) -> Callable[[Path], object]:
    return _page("</body>", more + "</body>")


def _style(text: str) -> Callable[[Path], object]:
    return _write("walk.css", text.encode())


def _as_picture(kind: str, data: bytes) -> Callable[[Path], object]:
    return _both(_write(f"a.{kind}", data), _body(f'<img src="a.{kind}">'))


def _big_recordings(folder: Path) -> None:
    for one in range(11):
        with (folder / f"{one}.webm").open("wb") as file:
            file.truncate(99 * 1024**2)


def _many_files(folder: Path) -> None:
    for one in range(2000):
        (folder / f"{one}.css").touch()


SECRET = "".join(["AK", "IA", "98765432", "10ABCDEF"])
_LEFTOVER = _both(
    _write("old.png", PNG),
    _write("old.html", b"<head></head><a href='old.html'>x</a><img src='old.png'>"),
    _write("one.html", b"<head></head><a href='two.html'>x</a>"),
    _write("two.html", b"<head></head><a href='one.html'>x</a>"),
)


UNCLEAN: list[tuple[Callable[[Path], object], str]] = [
    (_write("trace.har", b"{}"), "trace.har: this kind never goes out"),
    (_write("login.js", b"1"), "login.js: this kind never goes out"),
    (_write("notes", b"1"), "notes: this kind never goes out"),
    (_write(".env", b"A=1"), ".env: a file or folder of this name"),
    (_on("pictures", lambda path: path.chmod(0)), "pictures: cannot be read"),
    (_write(".auth/a.png", PNG), ".auth: a file or folder of this name"),
    (_write("node_modules/a.png", PNG), "node_modules: a file or folder"),
    (
        _write("cookies.png", b'{"cookies": []}'),
        "cookies.png: what is inside is not",
    ),
    (_write("db.css", b"SQLite format 3\0"), "db.css: what is inside is not css"),
    (_style(SECRET), "walk.css line 1: a secret or a private name"),
    (
        _both(_write(f"{SECRET}.png", PNG), _body(f'<img src="{SECRET}.png">')),
        "title and names line 3: a secret or a private name",
    ),
    (_body(f"&#65;{SECRET[1:]}"), "index.html line 12: a secret or a private name"),
    (_on("a.png", lambda path: path.symlink_to("/etc/hosts")), "a.png: is a link"),
    (_on("more", lambda path: path.symlink_to("/etc")), "more: is a link"),
    (_on("a.png", os.mkfifo), "a.png: this kind never goes out"),
    (_on("index.html", Path.unlink), "The folder has no page"),
    (_on("walk.mp4", Path.unlink), "names walk.mp4, which is not in"),
    (_on(".", shutil.rmtree), "The folder has no page"),
    (_page("</head>", ""), "index.html: has no complete <head>"),
    (
        _page(
            "</head>",
            '<script defer src="/colophon.js" data-site="x"></script></head>',
        ),
        "index.html: was saved from Colophon",
    ),
    (_on("walk.mp4", _grow), "walk.mp4: has more than 100 MB"),
    (_big_recordings, "The limit is 2,000 files and 1 GB a walk"),
    (_many_files, "2006 files with 0 MB are too much"),
    (_on("walk.css", lambda path: path.chmod(0)), "walk.css: cannot be read"),
    # What no page shows is a leftover until somebody says otherwise.
    (
        _write("oops.png", PNG),
        "oops.png: nobody gets to this file from index.html. Show it",
    ),
    (_body("<!-- <img src='walk.css'> --><img data-src='a.png' src='b.png'>"), "b.png"),
    # Leftover pages that only name themselves or each other. Nobody gets to them from the start.
    (_LEFTOVER, "old.html: nobody gets to this file from index.html"),
    (_LEFTOVER, "old.png: nobody gets to this file from index.html"),
    (_LEFTOVER, "one.html: nobody gets to this file from index.html"),
    (_LEFTOVER, "two.html: nobody gets to this file from index.html"),
    # A page that runs, sends or loads something.
    (_body("<script>1</script>"), "index.html: holds <script>, which never"),
    (_body("<form action='/x'></form>"), "holds <form>"),
    (_page("<title>", "<base href='https://a.example/'><title>"), "holds <base>"),
    (_body("<iframe src='walk.css'></iframe>"), "holds <iframe>"),
    (_body("<object data='walk.css'></object>"), "holds <object>"),
    (_body("<embed src='walk.css'>"), "holds <embed>"),
    (_body("<p onclick='go()'>x</p>"), "runs a script (onclick)"),
    (
        _page("<title>", "<meta http-equiv=Refresh content='0;url=x'><title>"),
        "calls an",
    ),
    (_body("<a href='javascript:go()'>x</a>"), "links to javascript:"),
    (_body("<a href='http://localhost:3000/a'>x</a>"), "links to localhost"),
    (_body("<a href='file:///tmp/a.png'>x</a>"), "links to file:"),
    (_body("<img src='http://localhost:3000/a.png'>"), "something from localhost"),
    (_body("<img src='//cdn.example/a.png?key=1'>"), "something from cdn.example. A"),
    (_body("<img srcset='walk.css 1x, https://a.example/b.png 2x'>"), "from a.example"),
    (
        _body("<video poster='data:image/png;base64,AA=='></video>"),
        "holds a file inside",
    ),
    (_style("p{background:url(data:image/png;base64,AA==)}"), "text (data:), which"),
    (_body("<p style='background:url(https://a.example/b.png)'>"), "from a.example"),
    (_body("<style>p{background:url(b.png)}</style>"), "index.html: names b.png"),
    (
        _style('@import "https://fonts.example/a.css";'),
        "walk.css: loads something from",
    ),
    (_style("p{background:image-set('https://a.example/b.png' 1x)}"), "from a.example"),
    (_style('p{background:-webkit-image-set( "b.png" 1x )}'), "walk.css: names b.png"),
    (
        _style("p{background:image-set(url(c.png) 1x, 'b.png' 2x)}"),
        "names b.png, which",
    ),
    (
        _style("p{background:image-set('b.png' type('image/png'))}"),
        "names b.png, which",
    ),
    (_body("<p style='background:src(\"//a.example/b\")'>"), "from a.example"),
    (_body("<img srcset='02-garden.png\n1x,\tb.png 2x'>"), "names b.png, which is"),
    (_style("p{background:url( 'b.png' )}"), "walk.css: names b.png, which is not in"),
    # A picture goes out with its pixels, their colours, its size and time, and nothing else.
    *(
        (
            _as_picture(kind, data),
            f"a.{kind}: holds more than the picture one sees ({of})",
        )
        for kind, data, of in (
            ("png", png(0, _chunk(b"tEXt", b"by\0" + SECRET.encode())), "tEXt"),
            ("png", png(0, _chunk(b"zTXt", b"by\0\0x")), "zTXt"),
            ("png", png(0, _chunk(b"iTXt", b"by\0\1\0en\0\0x")), "iTXt"),
            ("png", png(0, _chunk(b"eXIf", b"II*\0")), "eXIf"),
            ("png", png(0, _chunk(b"prVt", PNG)), "prVt"),
            ("png", png(0, _chunk(b"fdAT", b"another picture")), "fdAT"),
            ("png", png(0, _chunk(b"\x1b[2J", b"")), "\\x1b[2J"),
            ("png", png(end=PNG), "something behind its end"),
            ("png", png(end=bytes(1 << 20) + PNG), "something behind its end"),
            ("jpg", jpg((0xFFFE, SECRET.encode())), "FFFE"),
            ("jpg", jpg((0xFFE1, b"Exif\0\0II*\0")), "FFE1"),
            ("jpg", jpg((0xFFED, b"Photoshop 3.0\x008BIM\x04\x0c")), "FFED"),
            ("jpg", jpg((0xFFE0, JFIF[:-2] + b"\1\1RGB")), "FFE0"),
            ("jpg", jpg((0xFFE0, b"JFXX\0\x10" + jpg())), "FFE0"),
            ("jpg", jpg((0xFFE2, b"MPF\0" + jpg())), "FFE2"),
            ("jpg", b"\xff\xd8\xff" + jpg((0xFFE1, b"Exif\0\0"))[2:], "FFFF"),
            ("jpg", jpg(end=MP4), "something behind its end"),
            ("jpg", jpg(end=bytes(1 << 20) + MP4), "something behind its end"),
            ("webp", webp((b"XMP ", b"x")), "XMP "),
            ("webp", webp((b"EXIF", b"II*\0")), "EXIF"),
            ("webp", webp((b"ANMF", b"another picture")), "ANMF"),
            ("webp", webp(end=PNG), "something behind its end"),
        )
    ),
    (
        _as_picture("jpg", jpg((0xFFFE, b"x"))),
        "(FFFE). Take that out with ImageMagick (on a Mac: brew install imagemagick): mogrify -strip",
    ),
    *(
        (_as_picture(kind, data), f"a.{kind}: is damaged or cut off. Save it again.")
        for kind, data in (
            ("png", PNG[:-20]),
            ("png", PNG[:-2]),
            ("jpg", jpg()[:-3]),
            ("webp", webp()[:-3]),
            ("webp", webp().replace(b"VP8 \6", b"VP8 \7")),
        )
    ),
    # A link that only this machine or its network can open.
    (_body("<a href='http://buildbox:3000/a'>x</a>"), "links to buildbox. A"),
    (_body("<a href='http://192.0.2.7:3000/'>x</a>"), "links to 192.0.2.7"),
    (_body("<a href='http://[::1]:3000/'>x</a>"), "links to ::1"),
    (_body("<a href='https://qa.internal/x'>x</a>"), "links to qa.internal"),
    (_body("<a href='http://box.lan/x'>x</a>"), "links to box.lan"),
]


@pytest.mark.parametrize(("change", "says"), UNCLEAN)
def test_nothing_leaves_a_folder_that_is_not_a_clean_walk(
    here: Here, change: Callable[[Path], object], says: str
) -> None:
    change(here.folder)
    code, said = here.run()
    assert code == 3 and "NOT SENT. " in said and says in said
    assert not here.colophon.calls and not here.colophon.ran
    assert SECRET not in said and _copies() == []


@pytest.mark.parametrize("where", ["page", "bucket"])
@pytest.mark.parametrize(
    ("name", "good"),
    [
        ("My Garden.png", "My-Garden.png"),
        ("Garden walk 14 Dec — Café [QA].mp4", "Garden-walk-14-Dec-Cafe-QA.mp4"),
        ("a(1).webm", "a-1.webm"),
        ("a%20b.png", "a-20b.png"),
        ("a#b?.png", "a-b.png"),
        ("a\\b.png", "a-b.png"),
        ("a\nb.png", "a-b.png"),
        ("Сад.png", "file.png"),
        (os.fsdecode(b"a\xffb.png"), "a-b.png"),
        ("my pictures/a.png", "my-pictures"),
        ("v1.2 final/a.png", "v1.2-final"),
    ],
)
def test_a_name_that_a_browser_would_change_gets_another_one_that_shows(
    here: Here, where: str, name: str, good: str
) -> None:
    """Colophon looks for `a%20b.png` where the file is `a b.png`: 404, seen there on 12/23/2026."""
    if where == "bucket":
        (here.workspace / ".harness.toml").write_text(BUCKET)
    data = {"png": PNG, "mp4": MP4, "webm": WEBM}[name.rpartition(".")[2]]
    _write(name, data)(here.folder)
    code, said = here.run(*OPEN)
    first = name.partition("/")[0]
    shown = first if first.isprintable() else ascii(first)
    assert code == 3 and f"NOT SENT. {shown}: would not show on the page" in said
    assert f"Call it {good}, also where a page names it." in said
    assert not here.colophon.calls and not here.colophon.ran
    (here.folder / first).rename(here.folder / good)
    _body(f'<a href="{"/".join([good, *name.split("/")[1:]])}">x</a>')(here.folder)
    code, said = here.run(*OPEN)
    assert code == 0 and "May be deleted here: 7 of 7 files" in said, said


def test_no_two_files_get_the_same_name_and_none_that_another_one_has(
    here: Here,
) -> None:
    for name in ("a b.png", "a—b.png", "a-b.png", "a-b-2.png"):
        _write(name, PNG)(here.folder)
    said = here.run()[1]
    assert re.findall(r"Call it (\S+),", said) == ["a-b-3.png", "a-b-4.png"]


def test_names_that_differ_in_large_letters_only_are_one_name_on_a_mac(
    here: Here,
) -> None:
    for name in ("Photo 1.png", "photo+1.png", "PHOTO-1-2.png", "_media /a.png"):
        _write(name, PNG)(here.folder)
    said = here.run()[1]
    assert re.findall(r"Call it (\S+),", said) == [
        *("Photo-1.png", "_media-2", "photo-1-3.png")
    ]


def _steps(folder: Path, link: str, back: str) -> None:
    """A second page in a folder of its own, with a picture beside it."""
    page = f"<head></head><img src='a.png'><a href='{back}'>back</a>"
    _write("steps/index.html", page.encode())(folder)
    _write("steps/a.png", PNG)(folder)
    _body(f"<a href='{link}'>steps</a>")(folder)


@pytest.mark.parametrize(
    ("link", "back"),
    [
        *(("steps/", ".."), ("steps/#a", "../"), ("./steps/?a=1", "../index.html")),
        *(("steps/index.html", "."), ("steps/.", "./"), (".", "../steps/")),
        *(("./", "../steps/.."),),
    ],
)
def test_a_link_to_a_folder_that_a_browser_follows_goes_out(
    here: Here, link: str, back: str
) -> None:
    _steps(here.folder, link, back)
    if link in (".", "./"):
        _body(f"<a href='{link}'>top</a> <a href='steps/'>steps</a>")(here.folder)
    code, said = here.run("--check")
    assert code == 0, said


@pytest.mark.parametrize(
    ("link", "back", "says"),
    [
        ("steps", "../", "index.html: names steps, which is a folder. Write steps/"),
        ("./steps#a", "../", "index.html: names ./steps, which is a folder. Write"),
        ("steps/", "../steps", "steps/index.html: names ../steps, which is a folder"),
        ("steps/index.html/", "..", "names steps/index.html/, which is not in the"),
        ("steps/", "../..", "steps/index.html: names ../.., which is not in the"),
        ("..", "../", "index.html: names .., which is not in the folder"),
    ],
)
def test_a_link_to_a_folder_needs_the_slash_at_its_end(
    here: Here, link: str, back: str, says: str
) -> None:
    """Without it Colophon shows the page all the same, and the browser looks for its pictures one folder up."""
    _steps(here.folder, link, back)
    code, said = here.run()
    assert code == 3 and says in said, said
    if "which is a folder" in says:
        assert said.count("NOT SENT") == 1  # Its page and picture are no leftovers.
    assert not here.colophon.ran


@pytest.mark.parametrize("named", ["./02%2Dgarden.png", ".//02-garden.png"])
def test_a_page_names_a_file_as_it_is_called(here: Here, named: str) -> None:
    _page("./02-garden.png", named)(here.folder)
    code, said = here.run()
    assert code == 3 and f"names {named}, which is not in" in said


def test_the_line_that_mends_a_picture_works_from_where_one_stands(here: Here) -> None:
    _write("pictures/a.jpg", jpg((0xFFFE, b"x")))(here.folder)
    _body('<img src="pictures/a.jpg">')(here.folder)
    way = shlex.join(["mogrify", "-strip", str(here.folder / "pictures/a.jpg")])
    assert here.run()[1].count(f"): {way}\n") == 1


@pytest.mark.parametrize(
    "change",
    [
        _body("<code>&lt;img src=&quot;other.png&quot;&gt;</code>"),
        _body("<!-- <img src='old.png'> <script></script> -->"),
        _body("<img data-src='lazy.png' src='02-garden.png'>"),
        _body("<a href='#top'>up</a> <a href='?a=1'>x</a> <a href='walk.css#a'>x</a>"),
        _body("<a href='https://a.example/b?c'>x</a> <a href='tel:1'>x</a>"),
        _body("<a href='mailto:a@example.com'>a@example.com</a>"),
        _both(
            _write(
                "more/index.html",
                re.sub('(src|href)="(?!h)', r'\1="../', PAGE).encode(),
            ),
            _body("<a href='more/'>more</a>"),
        ),
        _style("FORM { display: block; }"),
        _style(
            "p::after{content:'https://a.example/b.png'} p{width:calc(1px * (2 + 3))}"
        ),
        _style("p{background:image-set('02-garden.png' type('image/png') 1x)}"),
        _body("<img srcset='02-garden.png\n2x,\n  pictures/01_garden_1440.png\t3x'>"),
        _body("<img srcset='02-garden.png, pictures/01_garden_1440.png 2x,'>"),
        _style("/* url(old.png) */ p{background:url('02-garden.png')}"),
        _as_picture("png", png(0, *(_chunk(k, b"x") for k in COLOURS))),
        _as_picture(
            "jpg", jpg((0xFFE0, JFIF), (0xFFE2, b"ICC_PROFILE\0x"), (0xFFEE, ADOBE))
        ),
        _as_picture("jpg", jpg()[:-2] + jpg((0xFFC4, b"x"))[2:]),  # Pixels in two runs.
        _as_picture("webp", webp((b"ICCP", b"x"), (b"ALPH", b"x"))),
        _body(
            "<a href='https://lan.example/'>x</a> <a href='https://a.example.internal.org/'>x</a>"
        ),
    ],
)
def test_an_honest_walk_goes_out(here: Here, change: Callable[[Path], object]) -> None:
    change(here.folder)
    code, said = here.run()
    assert code == 0, said


@pytest.mark.parametrize(
    "subject",
    [
        *("walk-1126", "walk-2026-12-23", "walk-20261223", "walk-12-23", "walk-23-dec"),
        *("walk-23122026", "walk-261223", "walk-202612", "march-2", "sept-2026-walk"),
        *(
            "walk-dec23",
            "2026-walk",
            "walk-december-2026",
            "Walk",
            "a--b",
            "abc",
            "w" * 49,
        ),
    ],
)
def test_an_address_holds_no_date_and_nothing_colophon_would_change(
    here: Here, subject: str
) -> None:
    assert here.run(subject=subject)[0] == 3 and not here.colophon.calls


@pytest.mark.parametrize(
    "subject",
    [
        *(
            "form1120",
            "walk-v2",
            "mayor-walk",
            "step-1-to-3x",
            "decision-1",
            "form-1040",
        ),
        *("decimal-2-places", "markdown-2", "market-1", "separate-2", "mayor-1"),
        *("phase-1-2", "sync-24-7", "case-987654", "maybe-3", "novel-4"),
    ],
)
def test_a_number_that_is_no_date_is_fine(subject: str) -> None:
    assert not walks._DATE.search(subject)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("walk.css", b"img{max-width:10.%}\n"),
        ("02-garden.png", png(3)),
        ("walk.webm", None),
        ("index.html", PAGE.encode() + b" "),
    ],
)
def test_one_byte_that_did_not_come_back_leaves_everything_here(
    here: Here, name: str, stored: bytes | None
) -> None:
    def spoil(now: str) -> None:
        if now.startswith("after"):
            live = here.colophon.live("walk-garden")
            live.pop(name)
            if stored is not None:
                live[name] = stored

    here.colophon.at = spoil
    code, said = here.run()
    assert code == 3 and f"NOT FINISHED. Not the same as here: {name}" in said
    assert "May be deleted" not in said and "Link:" not in said
    here.colophon.at = lambda now: None
    code, said = here.run()
    assert code == 0 and "Sent: version 2" in said


SITE = "0df18196-4326-4575-b74d-9b7b0e573eda"
GOOD = dressed(PAGE.encode(), SITE)
COUNTER = f'<script defer src="/colophon.js" data-site="{SITE}"></script>'.encode()
CARD = b'<meta property="og:title" content="An invented walk" data-colophon-card>'


@pytest.mark.parametrize(
    ("theirs", "same"),
    [
        (GOOD, True),
        (PAGE.encode().replace(b"</head>", COUNTER + b"</head>"), True),
        (PAGE.encode(), True),
        (GOOD.replace(b"</h", b"</H", 1), False),
        (GOOD.replace(SITE.encode(), SITE[::-1].encode()), False),
        (GOOD.replace(b"summary_large_image", b"summary<img>"), False),
        (GOOD.replace(COUNTER, b"").replace(b"</body>", COUNTER + b"</body>"), False),
        (GOOD.replace(COUNTER, COUNTER * 2), False),
        (GOOD.replace(CARD, b"").replace(b"</title>", b"</title>" + CARD), False),
        (GOOD.replace(CARD, CARD + b"<b>"), False),
        (GOOD.replace(CARD, CARD.replace(b"og:title", b"og:other")), False),
        (GOOD + b"\n", False),
        (GOOD[:-1], False),
        (b"", False),
    ],
)
def test_only_colophons_own_tags_in_their_own_places_are_overlooked(
    theirs: bytes, same: bool
) -> None:
    assert (walk_folder.page_as_sent(theirs, SITE) == PAGE.encode()) is same


def test_the_previews_of_a_page_without_a_charset_are_overlooked_too() -> None:
    ours = PAGE.encode().replace(b'<meta charset="utf-8">\n', b"")
    odd = CARD.replace(b"An invented walk", b"a charset=x")
    theirs = ours.replace(b"<head>", b"<head>" + CARD + odd)
    assert walk_folder.page_as_sent(theirs, SITE) == ours


def test_a_door_that_is_open_is_said_and_nothing_is_finished(here: Here) -> None:
    def unlock(now: str) -> None:
        if now == "GET /walk-garden/walk.mp4":
            here.colophon.sites["walk-garden"]["visibility"] = "unlisted"

    here.colophon.at = unlock
    code, said = here.run()
    assert code == 3 and "May be deleted" not in said
    assert "Signed out, walk.mp4 answers 200 and does not ask to sign in" in said


GATE = "https://app.example/gate"


@pytest.mark.parametrize(
    ("given", "door", "says"),
    [
        ((), {"status": 403, "body": b"no"}, "answers 403 and does not ask"),
        ((), {"status": 404, "body": b""}, "answers 404 and does not ask"),
        ((), {"status": 302, "body": b"PNG", "Location": GATE}, "answers 302 and does"),
        ((), {"status": 302, "body": b"", "Location": "/gate"}, "answers 302 and does"),
        (OPEN, {"status": 403, "body": b"no"}, "index.html answers 403."),
        (
            OPEN,
            {"status": 302, "body": b"", "Location": GATE},
            "index.html answers 302.",
        ),
        (
            OPEN,
            {"status": 200, "body": b"x"},
            "index.html does not keep search engines",
        ),
        (
            OPEN,
            {"status": 200, "body": b"Just a moment", "X_Robots_Tag": "noindex"},
            "index.html is not the file that was sent.",
        ),
    ],
)
def test_the_door_says_what_was_seen_there_and_blames_no_key(
    here: Here, given: tuple[str, ...], door: dict[str, Any], says: str
) -> None:
    here.colophon.door = door
    code, said = here.run(*given)
    assert code == 3 and "NOT FINISHED. Signed out, index.html" in said and says in said
    assert "create-token" not in said and "May be deleted" not in said


def test_a_walk_for_stakeholders_opens_for_everyone_and_says_who_looked(
    here: Here,
) -> None:
    code, said = here.run(*OPEN)
    assert code == 0, said
    assert here.colophon.sites["walk-garden"]["visibility"] == "unlisted"
    assert "cannot be taken back singly" in said and "Not checked: what pictu" in said
    assert "Signed out: index.html, 02-garden.png, walk.mp4 open." in said
    assert (
        "data of: nobody, all invented. Every one looked at by: the gardener." in said
    )
    record = receipts.latest_walk(paths.resolve(), here.workspace, "walk-garden")
    assert record and record["pictures_show_data_of"] == "nobody, all invented"
    assert record["looked_at_by"] == "the gardener"


@pytest.mark.parametrize("given", [OPEN[:1], OPEN[:3], (*OPEN[:4], " ")])
def test_an_open_walk_needs_the_whole_statement(
    here: Here, given: tuple[str, ...]
) -> None:
    code, said = here.run(*given)
    assert code == 3 and "Say whose data the pictures and recordings show" in said
    assert not here.colophon.calls


@pytest.mark.parametrize("first", [(), OPEN])
def test_the_walk_of_the_team_and_the_one_of_stakeholders_never_mix(
    here: Here, first: tuple[str, ...]
) -> None:
    here.run(*first)
    access = here.colophon.sites["walk-garden"]["visibility"]
    code, said = here.run(*(() if first else OPEN))
    assert code == 3 and f"NOT SENT. This address is {access} and stays so" in said
    assert here.colophon.sites["walk-garden"]["visibility"] == access
    assert len(here.colophon.ran) == 1


def test_an_address_of_somebody_else_is_left_alone(here: Here) -> None:
    here.colophon.store("walk-garden", "Somebody's page", "private", {"a.css": b""})
    code, said = here.run()
    assert (
        code == 3
        and "nothing shows that this project published it: Somebody's page, private"
        in said
    )
    assert not here.colophon.ran


def test_an_upload_that_arrives_late_is_recognised_by_the_next_run(here: Here) -> None:
    _cut_off(here, here.local())

    def arrive(now: str) -> None:
        if now.startswith("before") and not here.colophon.sites:
            here.colophon.store("walk-garden", "", "private", here.local())

    here.colophon.at = arrive
    code, said = here.run()
    assert code == 3 and "Somebody made this address anew while the walk" in said
    assert "May be deleted" not in said
    code, said = here.run()
    assert code == 0 and "Already there: version 2" in said and here.arrived(), said
    assert len(here.colophon.sites["walk-garden"]["versions"]) == 2


@pytest.mark.parametrize("state", ["first run", "another site", "refused"])
def test_nobody_is_told_to_delete_a_page_that_can_be_somebody_elses(
    there: Here, state: str
) -> None:
    def team(now: str) -> None:
        if now == "before the publish is stored" or not now:
            theirs = {"index.html": PAGE.encode(), "a.css": b""}
            there.colophon.store("walk-garden", "Team", "private", theirs)

    if state == "first run":
        there.colophon.at = team
        way = "of a page of theirs. Have this address checked now.\n"
    else:
        if state == "refused":
            there.colophon.answer = {"exit": 1, "err": "error: no", "refused": True}
        there.run()
        there.colophon.answer = {}
        there.colophon.sites.pop("walk-garden", None)
        team("")
        way = "the newest active. Take another subject.\n"
    for _ in range(2):
        code, said = there.run()
        assert code == 3 and way in said, said
        assert "delete the site" not in said and "May be deleted" not in said
        there.colophon.at = lambda now: None
        way = "the newest active. Take another subject.\n"


def test_a_site_deleted_while_we_look_does_not_come_back_open(here: Here) -> None:
    here.run()
    (here.folder / "walk.css").write_bytes(b"p{}")

    def delete(now: str) -> None:
        if now.startswith("before"):
            del here.colophon.sites["walk-garden"]

    here.colophon.at = delete
    code, said = here.run()
    assert code == 3 and "Somebody made this address anew" in said
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"
    here.colophon.at = lambda now: None
    code, said = here.run()  # It is ours: one version, and all of it is what was sent.
    assert code == 0 and "Already there: version 1" in said, said


def test_a_version_colophon_holds_back_is_not_finished_and_not_sent_again(
    here: Here,
) -> None:
    here.run()
    (here.folder / "walk.css").write_bytes(b"p{}")
    here.colophon.status = "held"
    here.colophon.answer = {"out": "held for review — flagged"}
    for start in ("NOT FINISHED", "NOT SENT"):
        code, said = here.run()
        assert code == 3 and "May be deleted" not in said
        assert (
            f"{start}. Colophon holds version 2 back (held). Live is version 1." in said
        )
    assert len(here.colophon.ran) == 2


def test_what_counts_is_what_is_there_not_what_the_program_said(here: Here) -> None:
    here.colophon.answer = {"exit": 1, "err": "error: could not reach the service"}
    code, said = here.run()
    assert code == 0 and here.arrived() and "Read back: 6 of 6" in said


def test_a_refused_publish_says_why(here: Here) -> None:
    said_so = {"exit": 1, "err": "error: 20 publishes a minute", "refused": True}
    here.colophon.answer = said_so
    code, said = here.run()
    assert code == 3 and "NOT SENT. Colophon said: 20 publishes a minute" in said
    assert "arrive" not in said


@pytest.mark.parametrize(
    "err",
    ["error: could not reach https://a — x", "error: 502", "error: publish failed", ""],
)
def test_after_an_unclear_answer_nobody_is_told_that_nothing_left(
    here: Here, err: str
) -> None:
    ours = here.local()
    here.colophon.answer = {"exit": 1, "err": err, "refused": True}
    code, said = here.run(*OPEN)
    assert (
        code == 3 and "NOT FINISHED. Colophon said: " in said and "NOT SENT" not in said
    )
    assert "still arrive. It was meant for anyone with the link" in said
    # It arrives late, and the same command knows it.
    here.colophon.answer = {}
    here.colophon.store("walk-garden", "An invented walk", "unlisted", ours)
    code, said = here.run(*OPEN)
    assert (
        code == 0 and "Already there: version 1" in said and not here.colophon.ran[1:]
    )


def test_a_publish_that_takes_too_long_may_still_arrive(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    def late(*args: object, **more: object) -> None:
        raise HarnessError("colophon_timeout")

    monkeypatch.setattr(colophon_tickets, "publish_folder", late)
    code, said = here.run()
    assert (
        code == 3
        and "NOT FINISHED. The program colophon failed: error code=colophon_timeout"
        in said
    )


def test_two_runs_of_one_walk_do_not_meet(here: Here) -> None:
    base = paths.resolve().ensure_state_dir(_state())
    with files.exclusive_lock(base / "walk-garden.lock"):
        run = subprocess.run(
            [sys.executable, "-m", "harness_cli", *here.command()],
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert run.returncode == 3 and "Another run of this walk is going on" in run.stdout
    assert not here.colophon.calls


def test_gc_names_the_copy_of_a_walk_cut_off_and_removes_it_after_14_days(
    here: Here,
) -> None:
    config = paths.resolve()
    copy = config.ensure_state_dir(_state() / "walk-garden")
    (copy / "a.png").write_bytes(PNG)

    def look(days: float, **how: bool) -> dict[str, Any]:
        now = copy.stat().st_mtime + days * 86_400
        shm = here.workspace.parent
        return gc.run_gc(config, here.workspace, shm_root=shm, now=now, **how)

    with files.exclusive_lock(_state() / "walk-garden.lock"):
        assert look(20, apply=True, scratch=True)["scratch_items"] == []
    assert str(copy) in gc.format_gc_text(look(1))
    for days, how in ((13.9, {"apply": True, "scratch": True}), (15, {"apply": True})):
        kept = look(days, **how)["scratch_items"]
        assert [one["removed"] for one in kept] == [False] and copy.is_dir()
    done = look(14.1, apply=True, scratch=True)
    assert not copy.exists() and done["scratch_items"][0]["removed"]
    assert any(str(copy) in line for line in done["cleaned"])


def test_a_folder_that_changes_meanwhile_is_sent_as_it_was_checked(here: Here) -> None:
    was = (here.folder / "walk.css").read_bytes()

    def change(now: str) -> None:
        if now.endswith("whoami"):
            (here.folder / "walk.css").write_bytes(b"p{}")
            (here.folder / "trace.har").write_bytes(b"{}")

    here.colophon.at = change
    code, said = here.run()
    live = here.colophon.live("walk-garden")
    assert code == 0 and live["walk.css"] == was and "trace.har" not in live
    assert "May be deleted here: 5 of 6" in said
    assert f"  {here.folder / 'walk.css'}\n" not in said


def test_an_address_with_an_end_date_frees_nothing(here: Here) -> None:
    here.run()
    here.colophon.sites["walk-garden"]["expires_at"] = "2027-01-06T00:00:00.000Z"
    code, said = here.run()
    assert (
        code == 0
        and "May be deleted here: nothing, the address ends 01/06/2027" in said
    )


def test_a_busy_service_is_waited_for(here: Here) -> None:
    here.colophon.busy = 25
    assert here.run()[0] == 0


@pytest.mark.parametrize(("status", "pauses"), [(429, 30), (503, 4)])
def test_a_service_that_never_answers_is_given_up_without_a_last_wait(
    here: Here, monkeypatch: pytest.MonkeyPatch, status: int, pauses: int
) -> None:
    waited: list[float] = []

    def pause(service: walks.Service, seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(walks.Service, "pause", pause)
    here.colophon.replies = {"/whoami": (status, b"")}
    code, said = here.run()
    assert code == 3 and "NOT SENT. Colophon does not answer." in said
    assert len(waited) == pauses and not here.colophon.ran
    assert len(here.colophon.calls) == len(waited) + 1


@pytest.mark.parametrize(
    ("end", "answer", "says"),
    [
        ("/whoami", (404, b"{}"), "NOT SENT. Something here or at Colophon is not as"),
        ("/whoami", (200, b"<html>"), "NOT SENT. Something here or at Colophon is not"),
        ("/whoami", (400, b"{}"), "NOT SENT. Colophon answers 400 to whoami."),
        ("/sites", (200, b"[]"), "NOT SENT. Something here or at Colophon is not as"),
    ],
)
def test_an_answer_in_a_form_that_is_new_to_us_ends_in_a_sentence(
    here: Here, end: str, answer: tuple[int, bytes], says: str
) -> None:
    here.colophon.replies = {end: answer}
    code, said = here.run()
    assert code == 3 and says in said and "Delete nothing here." in said
    collect()  # An answer that was left open would be complained about here.


def test_a_site_that_goes_away_while_it_is_read_is_not_finished(here: Here) -> None:
    def drop(now: str) -> None:
        if now.startswith("after"):
            here.colophon.sites.clear()

    here.colophon.at = drop
    code, said = here.run()
    assert code == 3 and "NOT FINISHED. " in said and "May be deleted" not in said


@pytest.mark.parametrize("secret", [None, b"\n", b"two words", b"\xff\xfe"])
def test_without_a_usable_key_nothing_leaves_and_nothing_is_asked(
    here: Here, secret: bytes | None
) -> None:
    creds.delete(paths.resolve(), walks.KEY)
    if secret:
        keep(secret)
    code, said = here.run("--json")
    lines = json.loads(said)["lines"]
    assert code == 3 and not here.colophon.calls and _copies() == []
    assert any(
        "NOT SENT. There is no key to read a walk back with." in x for x in lines
    )
    assert (
        "colophon create-token --name harness-walks" in said and "2>/dev/null" in said
    )


def test_a_key_that_is_kept_elsewhere_is_no_key(here: Here) -> None:
    creds.delete(paths.resolve(), walks.KEY)
    creds.put(*(paths.resolve(), walks.KEY), scope="c", label="x", ref="op://a/b/c")
    code, said = here.run()
    assert code == 3 and "NOT SENT. There is no key" in said


def test_a_key_that_no_longer_holds_is_said(here: Here) -> None:
    keep(b"old")
    code, said = here.run()
    assert code == 3 and "NOT SENT. Colophon answers 401 to the key" in said
    collect()  # An answer that was left open would be complained about here.
    here.colophon.ran.clear()


def test_the_key_goes_to_the_program_and_is_kept_and_shown_nowhere(here: Here) -> None:
    here.colophon.answer = {"exit": 1, "err": f"error: no such key {KEY}"}
    here.colophon.answer["refused"] = True
    code, said = here.run("--json")
    assert code == 3 and "no such key (not shown)" in said and KEY not in said
    config = paths.resolve()
    assert Path(here.colophon.ran[0]["tmp"]).is_relative_to(config.state)
    kept = b"".join(
        one.read_bytes() for one in config.state.rglob("*") if one.is_file()
    )
    assert KEY.encode() not in kept
    users = {
        one.name
        for one in Path(creds.__file__).parents[2].rglob("*.py")
        if re.search(r"creds\.reveal|import reveal", one.read_text())
    }
    # The vault gives what it keeps to one command, and takes it out of what that prints.
    assert users == {"vault.py", "walks.py"}


def test_the_key_is_asked_for_last_of_all(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*args: object) -> bytes:
        raise AssertionError("the key was asked for")

    monkeypatch.setattr(creds, "reveal", never)
    assert "holds a date" in here.run(subject="walk-1126")[1]
    assert "Say whose data" in here.run(*OPEN[:1])[1]
    monkeypatch.setenv("COLOPHON_API", "https://elsewhere.example")
    assert "colophon_address_refused" in here.run()[1]
    _style(SECRET)(here.folder)
    assert "a secret or a private name" in here.run()[1]
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", "")
    assert "The program colophon, which sends a walk, is not inst" in here.run()[1]
    assert not here.colophon.calls


@pytest.mark.parametrize(
    ("address", "installed", "used"),
    [
        ("http://127.0.0.1:81", False, "http://127.0.0.1:81"),
        ("http://127.0.0.1:81", True, None),
        ("https://127.0.0.1:81", False, None),
        ("http://127.0.0.1:81" + "@a.example", False, None),
        ("http://localhost:81", False, None),
        ("https://a.example", False, None),
        ("", True, "https://api.usercontent.colophon.fyi"),
        ("https://api.usercontent.colophon.fyi/", True, None),
    ],
)
def test_the_key_goes_to_colophon_or_to_a_stand_in_of_a_checkout(
    monkeypatch: pytest.MonkeyPatch, address: str, installed: bool, used: str | None
) -> None:
    monkeypatch.setenv("COLOPHON_API", address)
    monkeypatch.setattr(colophon_tickets, "_is_installed_release", lambda: installed)
    if address.endswith("fyi/"):
        used = address[:-1]
    if used:
        assert colophon_tickets.service_address() == used
    else:
        with pytest.raises(HarnessError, match="colophon_address_refused"):
            colophon_tickets.service_address()


def test_a_key_of_another_workspace_moves_no_walk(here: Here) -> None:
    here.run()
    moved = {"tenant": {"id": "w2", "subdomain": "orchard"}}
    here.colophon.replies = {"/whoami": (200, json.dumps(moved).encode())}
    (here.folder / "walk.css").write_bytes(b"p{}")
    code, said = here.run()
    assert code == 3 and "NOT SENT. The last version of this walk is in another" in said
    assert len(here.colophon.ran) == 1


def _names(here: Here, *names: str, allow: bool) -> None:
    listed = paths.resolve().leak_denylist
    listed.parent.mkdir(parents=True, exist_ok=True)
    listed.write_text("\n".join(names) + "\n")
    mode = "allow" if allow else "block"
    policy = f'[leak]\nprivate_names = "{mode}"\n'
    (here.workspace / ".harness.toml").write_text(policy)


@pytest.mark.parametrize("where", ["index.html", "walk.css", "entity"])
def test_what_a_workspace_allows_never_counts_for_an_open_walk(
    here: Here, where: str
) -> None:
    _names(here, "AcornGardens", allow=True)
    {
        "index.html": _body("AcornGardens"),
        "walk.css": _style("/* AcornGardens */"),
        "entity": _body("Acorn&#71;ardens"),
    }[where](here.folder)
    code, said = here.run(*OPEN)
    assert code == 3 and "a secret or a private name (denylist:L1)" in said
    assert not here.colophon.calls and "AcornGardens" not in said
    code, said = here.run()
    assert code == 0 and "No secret in the text." in said and "or private" not in said
    assert "Private names: not checked, this workspace allows them." in said


def test_an_open_walk_may_name_those_whose_data_it_shows_and_nobody_else(
    here: Here,
) -> None:
    _names(here, "AcornGardens", "BirchFarm", allow=False)
    _body("AcornGardens")(here.folder)
    said_so = [*OPEN[:2], "AcornGardens, invented", *OPEN[3:]]
    code, said = here.run(*said_so)
    assert code == 0 and "Private names: only those that --pictures-show-data" in said
    _body("AcornGardens BirchFarm")(here.folder)
    code, said = here.run(*said_so)
    assert code == 3 and "(denylist:L2)" in said and "(denylist:L1)" not in said
    assert here.run(subject="private-walk")[0] == 3


@pytest.mark.parametrize("subject", ["acorngardens-start", "for-acorn-gardens"])
def test_a_private_name_in_the_address_stops_a_walk(here: Here, subject: str) -> None:
    _names(here, "AcornGardens", allow=False)
    for given in ((), OPEN):
        code, said = here.run(*given, subject=subject)
        assert code == 3 and "NOT SENT. The subject holds a secret or a private" in said
        assert (
            "It is part of the address, which anybody sees who gets the link." in said
        )
        assert not here.colophon.calls
    assert here.run(*OPEN[:2], "AcornGardens", *OPEN[3:], subject=subject)[0] == 0


def test_without_a_list_of_names_no_open_walk_leaves_this_machine(here: Here) -> None:
    paths.resolve().leak_denylist.unlink()
    code, said = here.run(*OPEN)
    assert code == 3 and "NOT SENT. This machine has no list of private names" in said
    assert str(paths.resolve().leak_denylist) in said and not here.colophon.calls
    code, said = here.run()
    assert code == 0 and "No secret in the text." in said and "or private" not in said
    assert "Private names: not checked, this machine has no list." in said


VTT = "WEBVTT\n\n1\n00:00.000 --> 00:02.000\nThis is Acorn\n\n2\n00:02.000 --> 00:04.000\n"


@pytest.mark.parametrize(
    "change",
    [
        _body("<p>Acorn\n   Gardens pays</p>"),
        _body("<p><b>Acorn</b> Gardens</p>"),
        _body("<p>Acorn<b>Gardens</b></p>"),
        _body("<p>Acorn&#10;<!-- x -->Gardens</p>"),
        _body("<img src='02-garden.png' alt='Acorn\nGardens'>"),
        _page("An invented walk", "Acorn\nGardens"),
        _style("p::after{content:'Acorn'\n'Gardens'}\n/* Acorn\n   Gardens */"),
        _both(_write("a.vtt", f"{VTT}Gardens".encode()), _body("<track src='a.vtt'>")),
        _both(
            _write("a.vtt", b"WEBVTT\n\n<i>Acorn</i>\nGardens"),
            _body("<track src='a.vtt'>"),
        ),
    ],
)
def test_a_name_that_a_reader_sees_whole_is_found_in_pieces(
    here: Here, change: Callable[[Path], object]
) -> None:
    _names(here, "Acorn Gardens", allow=False)
    change(here.folder)
    code, said = here.run(*OPEN)
    assert code == 3 and "a secret or a private name (denylist:L1)" in said
    assert not here.colophon.calls


def test_a_name_found_whole_is_said_once_with_its_line(here: Here) -> None:
    _names(here, "AcornGardens", allow=False)
    _body("AcornGardens")(here.folder)
    code, said = here.run(*OPEN)
    assert code == 3 and said.count("denylist:L1") == 1
    assert "index.html line 12: a secret or a private name (denylist:L1)." in said


def test_naming_one_client_never_lets_a_whole_pattern_through(here: Here) -> None:
    _names(here, r"re:Acorn\w+", "BirchFarm", allow=False)
    _body("AcornBakery pays AcornGardens and BirchFarm")(here.folder)
    code, said = here.run(*OPEN[:2], "AcornGardens, BirchFarm", *OPEN[3:])
    assert code == 3 and "(denylist:L1)" in said and "(denylist:L2)" not in said
    assert "L1 is a pattern. --pictures-show-data-of allows plain names only." in said


def test_an_open_walk_opens_no_page_that_the_team_made_meanwhile(here: Here) -> None:
    def team(now: str) -> None:
        if now.startswith("before"):
            here.colophon.store("walk-garden", "Team", "private", {"a.css": b""})

    here.colophon.at = team
    code, said = here.run(*OPEN)
    assert code == 3 and "NOT FINISHED. Somebody made this address anew" in said
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"


def test_an_access_that_is_not_what_was_asked_for_stops_before_anything_is_read(
    here: Here,
) -> None:
    here.colophon.unnamed = "private"  # This workspace shares nothing with everyone.
    code, said = here.run(*OPEN)
    assert (
        code == 3 and "NOT FINISHED. This address is private now, and this walk" in said
    )
    assert "limits who its pages can be shared with" in said and "Read back" not in said
    assert not any("/files" in path for _, path, _ in here.colophon.calls)


def test_a_version_colophon_rejects_is_not_sent_again_until_the_walk_changes(
    here: Here,
) -> None:
    here.run()
    (here.folder / "walk.css").write_bytes(b"p{}")
    here.colophon.status = "failed"
    for start in ("NOT FINISHED", "NOT SENT"):
        code, said = here.run()
        assert code == 3 and len(here.colophon.ran) == 2
        assert f"{start}. Colophon has rejected version 2 for good. Live is ver" in said
    here.colophon.status = "active"
    (here.folder / "walk.css").write_bytes(b"b{}")
    code, said = here.run()
    assert code == 0 and "Sent: version 3" in said


def test_nothing_says_that_nothing_left_after_a_run_that_was_cut_off(
    here: Here,
) -> None:
    here.colophon.replies = {"/files": (500, b"")}
    assert "NOT FINISHED" in here.run(*OPEN)[1]
    here.colophon.replies = {}
    (here.folder / "oops.png").write_bytes(PNG)
    code, said = here.run(*OPEN)
    assert code == 3 and "NOT SENT. oops.png" in said
    assert "An earlier run was not finished, so the walk can be at Colophon all" in said
    (here.folder / "oops.png").unlink()
    assert here.run(*OPEN)[0] == 0
    (here.folder / "oops.png").write_bytes(PNG)
    assert "An earlier run" not in here.run(*OPEN)[1]


def test_after_a_refused_send_nothing_says_that_the_walk_can_be_there(
    there: Here,
) -> None:
    there.colophon.answer = {"exit": 1, "err": "error: too many", "refused": True}
    assert "Colophon said: too many" in there.run()[1]
    assert there.colophon.bucket and "walk-garden" not in there.colophon.sites
    (there.folder / "oops.png").write_bytes(PNG)
    code, said = there.run()
    assert code == 3 and "NOT SENT. oops.png" in said
    assert "An earlier run" not in said and "Delete nothing here." in said


def test_a_program_that_cannot_start_has_not_said_anything(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(here.folder / "walk.css"))
    code, said = here.run()
    assert code == 3 and "Colophon said" not in said
    assert "NOT SENT. The program colophon failed: error code=colophon_exec" in said


def test_an_own_first_send_that_is_held_is_told_from_a_foreign_page(here: Here) -> None:
    _cut_off(here, here.local())
    here.colophon.status = "held"
    here.colophon.store("walk-garden", "An invented walk", "private", here.local())
    code, said = here.run()
    assert (
        code == 3 and "If that is your own first send, somebody has to let it" in said
    )


def test_the_key_is_hidden_with_a_colour_code_in_it() -> None:
    said = f"error: no such key {KEY[:9]}\x1b[31m{KEY[9:]}"
    assert KEY not in colophon_tickets.ticket_reason(said, hide=(KEY,))


def test_an_open_page_shows_no_address_that_is_rewritten_on_its_way(here: Here) -> None:
    for more in ("write to a@example.com", "<a href='mailto:a@example.com'>x</a>"):
        _body(more)(here.folder)
        code, said = here.run(*OPEN)
        assert code == 3 and "index.html: shows an e-mail address." in said
    _body("<img src='02-garden.png' alt='a@2x.png'>")(here.folder)
    assert here.run(*OPEN)[0] == 0


@pytest.mark.parametrize("access", ["restricted", "password", "unlisted"])
@pytest.mark.parametrize("moment", ["after the publish is stored", "/walk.mp4"])
def test_an_address_that_is_opened_wider_meanwhile_is_never_called_private(
    here: Here, access: str, moment: str
) -> None:
    def widen(now: str) -> None:
        if now.endswith(moment) and "walk-garden" in here.colophon.sites:
            here.colophon.sites["walk-garden"]["visibility"] = access

    here.colophon.at = widen
    code, said = here.run()
    assert code == 3 and "NOT FINISHED. " in said and "May be deleted" not in said
    assert "Have this address checked now." in said and "Link:" not in said
    assert "open for the workspace" not in said


def test_a_version_or_an_end_that_comes_meanwhile_frees_nothing(here: Here) -> None:
    site: dict[str, Any] = {}

    def end(now: str) -> None:
        if now == "GET /walk-garden/walk.mp4":
            here.colophon.sites["walk-garden"].update(site)

    here.run()
    here.colophon.at = end
    site["expires_at"] = "2027-01-06T00:00:00.000Z"
    code, said = here.run()
    assert code == 0 and "May be deleted here: nothing, the address ends 01/0" in said
    site["live_version_id"] = str(uuid.uuid4())
    code, said = here.run()
    assert code == 3 and "NOT FINISHED. This address was changed in the meant" in said


@pytest.mark.parametrize("other", ["an older version", "a script of somebody else"])
def test_the_open_door_shows_this_very_version(here: Here, other: str) -> None:
    here.run(*OPEN)
    site = here.colophon.sites["walk-garden"]["id"]
    page = dressed(PAGE.encode(), site)
    if other == "an older version":
        _body("<p>new</p>")(here.folder)
    else:
        page = page.replace(b"</body>", b"<script>(function(){})();</script></body>")
    here.colophon.door = {"status": 200, "body": page, "X_Robots_Tag": "noindex"}
    code, said = here.run(*OPEN)
    assert code == 3 and "Signed out, index.html is not the file that was sent" in said


def test_the_door_is_never_tried_twice_at_the_same_address(here: Here) -> None:
    for _ in range(2):
        here.run(*OPEN)
    asked = [path for _, path, key in here.colophon.calls if not key]
    assert len(asked) == 6 == len(set(asked))


def test_the_statement_is_needed_from_code_too_and_no_flag_is_cut_short(
    here: Here,
) -> None:
    asked = (paths.resolve(), here.workspace, here.folder, "walk-garden")
    for whose, who in (("", ""), ("x", ""), ("", "x"), (" ", "x")):
        call = walks.Call(*asked, everyone=True, whose=whose, who=who)
        assert walks.publish(call)["state"] == "not_sent"
    assert walks.publish(walks.Call(*asked, whose="x"))["state"] == "not_sent"
    code, said = here.run("--anyone", "--pictures", "x", "--every", "y")
    assert code == 2 and "unrecognized arguments: --anyone --pictures" in said
    assert not here.colophon.calls


@pytest.mark.parametrize(
    ("title", "name"), [("  ", "walk-garden"), ("--check a &amp; b", "--check a & b")]
)
def test_a_walk_is_called_as_its_page_is(here: Here, title: str, name: str) -> None:
    _page("An invented walk", title)(here.folder)
    assert here.run()[0] == 0
    assert here.colophon.sites["walk-garden"]["name"] == name


def test_a_full_disk_ends_in_a_sentence_and_calls_nothing_deletable(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: object, **more: object) -> None:
        raise OSError(errno.ENOSPC, "x")

    real = receipts.save_walk

    def full_at_last(*args: Any, **more: Any) -> int:
        if args[3]["state"] == "proven":
            full()
        return real(*args, **more)

    with monkeypatch.context() as patch:
        patch.setattr(receipts, "save_walk", full_at_last)
        code, said = here.run()
        assert code == 3 and "NOT FINISHED. " in said and "ENOSPC" in said
        assert "May be deleted" not in said
    monkeypatch.setattr(walk_folder, "_copy", full)
    code, said = here.run()
    assert code == 3 and "NOT SENT. " in said and "ENOSPC" in said and _copies() == []


@pytest.mark.parametrize("what", ["a pipe", "a longer file"])
def test_a_file_that_turns_into_something_else_is_not_waited_for(
    here: Here, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    real = walk_folder._copy  # pyright: ignore[reportPrivateUsage]

    def turn(source: Path, target: Path, look: Callable[[], None]) -> object:
        if source.name == "walk.mp4" and what == "a pipe":
            source.unlink()
            os.mkfifo(source)
        elif source.name == "walk.mp4":
            _grow(source)
        return real(source, target, look)

    monkeypatch.setattr(walk_folder, "_copy", turn)
    code, said = here.run()
    assert code == 3 and "NOT SENT. " in said and not here.colophon.calls
    assert ("class=OSError" if what == "a pipe" else "more than 100 MB") in said


def test_what_became_a_link_meanwhile_is_not_ours_to_call_deletable(here: Here) -> None:
    def swap(now: str) -> None:
        if now.startswith("after"):
            (here.folder / "pictures").rename(here.folder.parent / "elsewhere")
            (here.folder / "pictures").symlink_to(here.folder.parent / "elsewhere")

    here.colophon.at = swap
    code, said = here.run()
    assert code == 0 and "May be deleted here: 5 of 6" in said
    assert "01_garden_1440.png" not in said


# Recordings in the bucket of the owner ------------------------------------------------------------------


@pytest.fixture
def there(here: Here) -> Here:
    """The same project, which keeps the recordings of its walks in the owner's bucket."""
    (here.workspace / ".harness.toml").write_text(BUCKET)
    return here


def _ran(here: Here, *what: str) -> list[list[str]]:
    size = len(what)
    return [ran["args"] for ran in here.colophon.ran if ran["args"][:size] == [*what]]


def _recordings(here: Here) -> dict[str, dict[str, Any]]:
    walk = receipts.latest_walk(paths.resolve(), here.workspace, "walk-garden")
    return walk["recordings"] if walk else {}


@pytest.mark.parametrize("given", [(), OPEN])
def test_recordings_go_into_the_bucket_and_the_page_stays_as_it_is(
    there: Here, given: tuple[str, ...]
) -> None:
    before = there.local()
    code, said = there.run(*given)
    assert code == 0, said
    access = "unlisted" if given else "private"
    kept = there.colophon.bucket
    sites = there.colophon.sites
    assert {sites[one["file"]["slug"]]["visibility"] for one in kept.values()} == {
        access
    }
    live = dict(there.colophon.live("walk-garden"))
    lines = live.pop("_redirects").decode()
    page = dressed(before["index.html"], sites["walk-garden"]["id"])
    assert live.pop("index.html") == page
    assert live == {n: d for n, d in before.items() if n[-4:] in (".png", ".css")}
    record = _recordings(there)
    assert set(record) == {"walk.mp4", "walk.webm"}
    for name, one in record.items():
        assert f"/{name} {one['url']} 302\n" in lines and one["site_id"] and one["etag"]
        assert one["url"].startswith(sites[f"media-{one['id']}"]["url"])
    for part in (
        "walk-garden (new). Recordings: into your bucket.",
        "Changes: 6 added, 0 changed, 0 removed",
        "Read back: 6 of 6 files are there, unchanged.",
        "Signed out: index.html, 02-garden.png, walk.mp4, walk.webm "
        + ("open." if given else "refused."),
        "May be deleted here: 6 of 6 files",
    ):
        assert part in said
    assert "The only copy of these recordings is then the one in your bucket" in said
    assert there.local() == before and _copies() == []
    code, said = there.run(*given)
    assert code == 0 and "Already there: version 1" in said and "0 added, 0 ch" in said
    assert "May be deleted here: 6 of 6" in said
    assert len(_ran(there, "storage", "add")) == 2 and len(_ran(there, "publish")) == 1


def test_without_the_setting_recordings_stay_with_the_page(here: Here) -> None:
    code, said = here.run()
    assert code == 0 and "(new). Recordings: to Colophon, with the page." in said
    assert "The only copy" not in said
    assert here.arrived() and not here.colophon.bucket and not _ran(here, "storage")


def test_a_walk_that_moves_its_recordings_keeps_them_in_its_older_versions(
    here: Here,
) -> None:
    here.run()
    first = here.colophon.sites["walk-garden"]["live_version_id"]
    policy = here.workspace / ".harness.toml"
    policy.write_text('[walks]\nrecordings = "bucket"\n')
    code, said = here.run()
    assert code == 0 and "0 added, 2 changed, 0 removed" in said, said
    assert "  ~ walk.mp4\n  ~ walk.webm\n" in said and "Sent: version 2" in said
    assert here.colophon.stored[first]["walk.mp4"] == MP4
    assert "walk.mp4" not in here.colophon.live("walk-garden")
    # And back: the lines go, the recordings are with the page again.
    policy.write_text('[walks]\nrecordings = "colophon"\n')
    code, said = here.run()
    assert code == 0 and "0 added, 2 changed, 0 removed" in said and here.arrived()


def test_one_new_recording_is_the_only_one_that_is_sent(there: Here) -> None:
    there.run()
    old = _recordings(there)
    first = there.colophon.sites["walk-garden"]["live_version_id"]
    (there.folder / "walk.mp4").write_bytes(MP4 + b"more")
    code, said = there.run()
    assert (
        code == 0 and "0 added, 1 changed, 0 removed" in said and "~ walk.mp4" in said
    )
    new = _recordings(there)
    assert new["walk.webm"] == old["walk.webm"] and new["walk.mp4"] != old["walk.mp4"]
    assert len(there.colophon.bucket) == 3 and len(_ran(there, "storage", "add")) == 3
    lines = there.colophon.stored[first]["_redirects"].decode()
    assert old["walk.mp4"]["url"] in lines and new["walk.mp4"]["url"] not in lines


def test_the_newest_record_names_every_recording_the_walk_ever_had(
    there: Here,
) -> None:
    for number in range(3):
        (there.folder / "walk.mp4").write_bytes(MP4 + bytes([number]))
        if number == 2:  # A version that never got a page has left its recordings too.
            there.colophon.answer = {"exit": 1, "err": "error: no", "refused": True}
        there.run()
    there.colophon.answer = {}
    (there.workspace / ".harness.toml").write_text("")
    code, said = there.run()
    assert code == 0, said
    walk = receipts.latest_walk(paths.resolve(), there.workspace, "walk-garden")
    assert walk and walk["recordings"] == {}
    earlier = walk["earlier_recordings"]
    assert set(earlier) == set(there.colophon.bucket) and len(earlier) == 4
    for number, one in earlier.items():
        file = there.colophon.bucket[number]["file"]
        assert (one["site_id"], one["url"]) == (file["site_id"], file["url"])
        assert one["name"] in ("walk.mp4", "walk.webm")


def test_a_full_storage_is_read_once_and_not_again_for_every_recording(
    there: Here,
) -> None:
    there.run(subject="another-walk")
    for number in range(30):
        kept = next(iter(there.colophon.bucket.values()))
        there.colophon.bucket[f"old-{number}"] = {
            "path": "",
            "file": kept["file"] | {"id": f"old-{number}"},
        }
    before = len(there.colophon.calls)
    assert there.run()[0] == 0
    pages = [
        path
        for _, path, _ in there.colophon.calls[before:]
        if path.startswith("/api/v1/storage/files?")
    ]
    assert (
        len(pages) == 32 + 2
    )  # All of it once, one file a page here. Then one page a recording.


def test_a_private_and_an_open_walk_never_share_a_recording(there: Here) -> None:
    there.run()
    there.run(*OPEN, subject="walk-for-all")
    there.run(subject="another-walk")
    assert len(there.colophon.bucket) == 6
    # The same subject too: its private walk was deleted, and its recordings were not.
    del there.colophon.sites["walk-garden"]
    code, said = there.run(*OPEN)
    assert code == 0 and len(there.colophon.bucket) == 8, said


OFF = {"id": "c1", "name": "Media", "yours": True, "uploading": False}


@pytest.mark.parametrize(
    ("connections", "answer", "says"),
    [
        ([OFF], {}, "uploads to it are off. Press Enable uploads at https://app"),
        ([], {}, "none of yours is connected. Press Connect a bucket at https://"),
        ([OFF | {"yours": False, "uploading": True}], {}, "none of yours is connected"),
        (
            [OFF | {"uploading": True}, OFF | {"name": "Old", "uploading": True}],
            {},
            "more than one takes uploads: Media, Old.",
        ),
        (
            [],
            {
                "exit": 1,
                "err": "error: --workspace-id is for ticket and project commands",
            },
            "Colophon said: this version of the program knows no bucket yet",
        ),
        (
            [],
            {"exit": 1, "err": "error: not signed in. Run `colophon login`"},
            "Colophon said: not signed in. Run `colophon login`",
        ),
    ],
)
@pytest.mark.parametrize("given", [(), ("--check",)])
def test_without_a_bucket_that_takes_uploads_nothing_is_sent(
    there: Here,
    connections: list[dict[str, Any]],
    answer: dict[str, Any],
    says: str,
    given: tuple[str, ...],
) -> None:
    there.colophon.connections = connections
    there.colophon.answer = {"list": answer}
    code, said = there.run(*given)
    assert code == 3 and "NOT SENT. A recording goes into your bucket" in said
    assert says in said and not there.colophon.sites and not _recordings(there)
    assert len(there.colophon.ran) == 1


STOPS = [
    "before a recording is stored",
    "after a recording is stored",
    "/content",
    "before the publish is stored",
    "after the publish is stored",
]


@pytest.mark.parametrize("moment", STOPS)
@pytest.mark.parametrize("sign", [signal.SIGKILL, signal.SIGTERM])
def test_a_run_cut_off_leaves_no_recording_more_open_and_is_finished_later(
    there: Here, moment: str, sign: signal.Signals
) -> None:
    code, said = _stopped(there, moment, lambda pid: os.killpg(pid, sign))
    assert code == (3 if sign == signal.SIGTERM else -sign) and "May be del" not in said
    sites = there.colophon.sites
    assert {one["visibility"] for one in sites.values()} <= {"private"}
    assert "without a page" not in said
    # What was planned has its numbers in the record, whatever was cut off.
    assert {one["id"] for one in _recordings(there).values()} >= set(
        there.colophon.bucket
    )
    code, said = there.run()
    assert code == 0 and "May be deleted here: 6 of 6" in said, said
    assert len(there.colophon.bucket) == 2 and _copies() == []
    assert len(sites["walk-garden"]["versions"]) == 1


def test_the_last_words_name_each_recording_that_is_open_without_a_page(
    there: Here,
) -> None:
    there.colophon.answer = {"exit": 1, "err": "error: too many", "refused": True}
    code, said = there.run(*OPEN)
    assert code == 3 and "NOT FINISHED. Colophon said: too many" in said
    record = _recordings(there)
    for name in ("walk.mp4", "walk.webm"):
        url = record[name]["url"]
        assert (
            f"Open already for anyone with its address, without a page: {name}, {url}."
            in said
        )
    assert "The same command finishes it." in said
    there.colophon.answer = {}
    code, said = there.run(*OPEN)
    assert code == 0 and "without a page" not in said
    assert len(_ran(there, "storage", "add")) == 2


def test_whoever_stops_an_open_walk_hears_what_is_open_already(there: Here) -> None:
    def end(pid: int) -> None:
        os.kill(pid, signal.SIGTERM)

    code, said = _stopped(there, "/content", end, *OPEN)
    assert code == 3 and "NOT FINISHED. It was stopped." in said
    for one in _recordings(there).values():
        assert there.colophon.bucket[one["id"]]["file"]["url"] in said
    assert "The same command finishes it." in said


def test_a_recording_on_another_host_than_its_walk_finishes_nothing(
    there: Here,
) -> None:
    there.run()
    other = Colophon()
    other.sites, other.stored = there.colophon.sites, there.colophon.stored
    threading.Thread(target=other.serve_forever, daemon=True).start()
    try:
        there.colophon.sites["walk-garden"]["url"] = f"{other.address}/walk-garden/"
        code, said = there.run()
    finally:
        other.shutdown()
        other.server_close()
    assert code == 3 and "walk.mp4 is at another host than its walk." in said
    assert "May be deleted" not in said


def test_a_rejected_walk_goes_out_again_when_only_a_recording_changed(
    there: Here,
) -> None:
    there.run()
    (there.folder / "walk.css").write_bytes(b"p{}")
    there.colophon.status = "failed"
    assert "NOT FINISHED. Colophon has rejected version 2" in there.run()[1]
    there.colophon.status = "active"
    assert "NOT SENT. Colophon has rejected version 2" in there.run()[1]
    (there.folder / "walk.mp4").write_bytes(MP4 + b"cut")
    code, said = there.run()
    assert code == 0 and "Sent: version 3" in said, said


def test_a_recording_that_was_under_way_is_named_too(there: Here) -> None:
    there.colophon.adding = {
        **{"refused": True, "exit": 1},
        "err": "error: no answer that can be trusted. The file may have been added all the same.",
    }
    code, said = there.run(*OPEN)
    assert code == 3 and "NOT FINISHED. walk.mp4: Colophon said: no answer that" in said
    number = _recordings(there)["walk.mp4"]["id"]
    assert f"without a page: walk.mp4 perhaps, as media-{number}." in said


def test_a_recording_that_is_refused_first_leaves_nothing(there: Here) -> None:
    there.colophon.adding = {"refused": True, "exit": 1, "err": "error: quota exceeded"}
    code, said = there.run()
    assert code == 3 and "NOT SENT. walk.mp4: Colophon said: quota exceeded" in said
    assert not _recordings(there) and not there.colophon.sites
    err = (
        "error: request id 1 belongs to a file that was deleted since, or the saved key"
    )
    there.colophon.adding["err"] = err
    assert "Another name in the folder gives the recording a new id." in there.run()[1]


def test_what_counts_is_the_recording_that_is_there(there: Here) -> None:
    there.colophon.adding = {"exit": 1, "err": "error: could not reach the service"}
    code, said = there.run()
    assert code == 0 and "May be deleted here: 6 of 6" in said


@pytest.mark.parametrize("access", ["restricted", "password", "unlisted", "public"])
@pytest.mark.parametrize("moment", ["after a recording is stored", "/_redirects"])
def test_a_recording_that_is_more_open_than_its_walk_finishes_nothing(
    there: Here, access: str, moment: str
) -> None:
    def widen(now: str) -> None:
        if now.endswith(moment):
            for slug, site in there.colophon.sites.items():
                if slug.startswith("media-"):
                    site["visibility"] = access

    there.colophon.at = widen
    code, said = there.run()
    assert (
        code == 3 and "NOT FINISHED. walk.mp4 is " in said and "May be del" not in said
    )
    assert "and its walk is private. Have this address checked now: http" in said
    # Before the page went out, or with a page that was not called finished.
    assert ("walk-garden" in there.colophon.sites) == (moment == "/_redirects")


@pytest.mark.parametrize("what", ["the bytes", "an end", "its site", "the line"])
def test_nothing_is_deletable_before_every_recording_is_proven(
    there: Here, what: str
) -> None:
    given = OPEN if what == "the line" else ()
    there.run(*given)
    kept = next(iter(there.colophon.bucket.values()))
    site = there.colophon.sites[kept["file"]["slug"]]
    if what == "the bytes":
        there.colophon.stored[kept["file"]["version_id"]][kept["path"]] = WEBM[:-1]
    elif what == "an end":
        site["expires_at"] = "2027-01-06T00:00:00.000Z"
    elif what == "its site":
        del there.colophon.sites[kept["file"]["slug"]]
    else:
        there.colophon.replies = {}
        other = {"status": 302, "body": b"", "Location": "https://a.example/x.mp4"}

        def turn(now: str) -> None:
            is_line = now == "GET /walk-garden/walk.mp4"
            there.colophon.door = other if is_line else {}

        there.colophon.at = turn
    code, said = there.run(*given)
    if what == "an end":
        assert (
            code == 0 and "May be deleted here: nothing, the address ends 01/" in said
        )
        return
    assert code == 3 and "May be deleted" not in said
    assert {
        "the bytes": "Not the same as here: walk.mp4",
        "its site": "walk.mp4 is gone or private (live), and its walk is private.",
        "the line": "walk.mp4 of this walk does not lead to its recording",
    }[what] in said


def test_a_wrong_setting_stops_with_its_name(here: Here) -> None:
    policy = here.workspace / ".harness.toml"
    for text, says in (
        (
            'recordings = "s3"',
            "key=walks.recordings reason=expected_colophon_or_bucket",
        ),
        ('pictures = "bucket"', "key=walks.pictures reason=unknown_key"),
    ):
        policy.write_text(f"[walks]\n{text}\n")
        code, said = here.run()
        assert code != 0 and says in said and not here.colophon.calls


def test_a_slow_answer_of_the_storage_is_waited_for_and_said(
    there: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    run: Callable[..., Any] = Stopping.run
    waited: dict[str, float] = {}

    def look(stopping: Stopping, args: list[str], **more: Any) -> Any:
        if "storage" in args:
            waited[args[args.index("storage") + 1]] = more["timeout"]
        return run(stopping, args, **more)

    monkeypatch.setattr(Stopping, "run", look)
    code, said = there.run()
    assert code == 0 and waited["list"] >= 300 and waited["add"] >= 300, waited
    asked = said.index("Asking Colophon for your bucket. It is slow to answer")
    assert asked < said.index("Sending walk.mp4, 0.0 MB, into your bucket.")
    # It is about this moment, so whoever looks later doesn't read it.
    assert "Asking" not in _status(there) and "Sending" not in _status(there)


# What is due ---------------------------------------------------------------------------------------------


def _due(here: Here, *more: str) -> tuple[int, str]:
    code = harness_cli.main(
        ["ui", "publish", "--due", "--workspace", str(here.workspace), *more]
    )
    said = here.capfd.readouterr()
    return code, said.out + said.err


def _named(here: Here) -> dict[str, tuple[list[int], list[str]]]:
    """The versions and recordings that are called due, by subject."""
    code, said = _due(here, "--json")
    answer = json.loads(said)
    assert code == 0 and answer["state"] == "looked"
    for one in answer["due"]:
        ids = [
            v["id"] for v in reversed(here.colophon.sites[one["subject"]]["versions"])
        ]
        assert [ids.index(v["id"]) + 1 for v in one["versions"]] == [
            v["number"] for v in one["versions"]
        ]
        assert all(r["id"] in here.colophon.bucket for r in one["recordings"])
    return {
        one["subject"]: (
            [version["number"] for version in one["versions"]],
            [recording["name"] for recording in one["recordings"]],
        )
        for one in answer["due"]
    }


def _walk(here: Here, day: float, text: str, *more: str, **how: str) -> str:
    """Publish the walk again on this day, changed. Returns what was said."""
    here.colophon.later = timedelta(days=day)
    (here.folder / "walk.css").write_text(f"p{{content:'{text}'}}")
    code, said = here.run(*more, **how)
    assert code == 0, said
    return said


def test_a_version_is_due_after_14_days_if_a_newer_walk_is_live(here: Here) -> None:
    _walk(here, 0, "one")
    here.colophon.later = timedelta(days=400)
    assert _named(here) == {"walk-garden": ([], [])}  # The newest is never due.
    _walk(here, 10, "two")
    here.colophon.later = timedelta(days=13.99)
    assert _named(here) == {"walk-garden": ([], [])}
    assert _due(here) == (0, "walk-garden: nothing is due.\n")
    here.colophon.later = timedelta(days=14.01)
    assert _named(here) == {"walk-garden": ([1], [])}
    _walk(here, 20, "three")
    here.colophon.later = timedelta(days=24.01)
    before, sent = dict(here.colophon.sites), len(here.colophon.ran)
    code, said = _due(here)
    first, second = reversed(here.colophon.sites["walk-garden"]["versions"][1:])
    assert code == 0 and "due at Colophon. Live is version 3." in said
    assert said.index(f"version 1, {_on_day(first)}, {first['id']}") < said.index(
        f"version 2, {_on_day(second)}, {second['id']}"
    )
    assert "Nothing was deleted." in said
    assert here.colophon.sites == before and len(here.colophon.ran) == sent


def _on_day(version: dict[str, str]) -> str:
    at = datetime.fromisoformat(version["created_at"]).astimezone()
    return at.strftime("%m/%d/%Y") + at.strftime(" %H:%M %Z")


def test_after_a_rollback_nothing_newer_than_the_live_version_is_due(
    here: Here,
) -> None:
    for number in range(4):
        _walk(here, number, str(number))
    site = here.colophon.sites["walk-garden"]
    site["live_version_id"] = site["versions"][1]["id"]  # Version 3 of 4.
    here.colophon.later = timedelta(days=40)
    assert _named(here) == {"walk-garden": ([1, 2], [])}


def test_nothing_is_due_beside_a_live_version_that_was_not_proven_here(
    here: Here,
) -> None:
    _walk(here, 0, "one")
    here.colophon.later = timedelta(days=20)
    here.colophon.store("walk-garden", "x", "private", {"index.html": PAGE.encode()})
    here.colophon.later = timedelta(days=40)
    code, said = _due(here)
    assert code == 0 and "walk-garden: The live version is not one that was" in said
    assert "Nothing was deleted" not in said and "version 1" not in said


def test_the_same_subject_is_the_same_site_and_never_the_same_name(here: Here) -> None:
    _walk(here, 0, "one")
    _walk(here, 1, "two")
    # Somebody else made the address anew. Our old one is gone, and theirs is none of ours.
    del here.colophon.sites["walk-garden"]
    for _ in range(2):
        here.colophon.store(
            "walk-garden", "x", "private", {"index.html": PAGE.encode()}
        )
    here.colophon.later = timedelta(days=40)
    code, said = _due(here)
    assert code == 0 and said == (
        "walk-garden: Its page is not in this workspace at Colophon.\n"
    )


def test_a_newer_walk_of_the_team_makes_none_of_the_stakeholders_due(
    here: Here,
) -> None:
    _walk(here, 0, "one", *OPEN, subject="walk-for-all")
    _walk(here, 0, "one")
    _walk(here, 1, "two")
    here.colophon.later = timedelta(days=40)
    assert _named(here) == {"walk-for-all": ([], []), "walk-garden": ([1], [])}


def test_a_recording_is_due_when_no_version_that_stays_shows_it(there: Here) -> None:
    _walk(there, 0, "one")
    first = _recordings(there)
    (there.folder / "walk.mp4").write_bytes(MP4 + b"new")
    _walk(there, 10, "two")
    second = _recordings(there)
    there.colophon.later = timedelta(days=13)
    assert _named(there) == {"walk-garden": ([], [])}
    there.colophon.later = timedelta(days=15)
    code, said = _due(there)
    assert code == 0 and "recording walk.mp4, " in said
    assert f"its site is media-{first['walk.mp4']['id']}\n" in said
    assert second["walk.mp4"]["id"] not in said
    assert first["walk.webm"]["id"] not in said  # Version 2 shows the same one.
    # Version 3 shows the first one again. It is the same recording, so it stays.
    (there.folder / "walk.mp4").write_bytes(MP4)
    _walk(there, 16, "three")
    assert _recordings(there)["walk.mp4"] == first["walk.mp4"]
    there.colophon.later = timedelta(days=17)
    assert _named(there) == {"walk-garden": ([1], [])}
    there.colophon.later = timedelta(days=25)
    assert _named(there) == {"walk-garden": ([1, 2], ["walk.mp4"])}
    # What somebody deleted already is not named again.
    del there.colophon.bucket[second["walk.mp4"]["id"]]
    del there.colophon.sites["walk-garden"]["versions"][1:]
    assert _named(there) == {"walk-garden": ([], [])}


def test_a_recording_that_a_younger_version_still_shows_is_not_due(there: Here) -> None:
    _walk(there, 0, "one")
    old = _recordings(there)["walk.mp4"]["id"]
    _walk(there, 10, "two")  # The same recording, now 10 days old.
    (there.folder / "walk.mp4").write_bytes(MP4 + b"new")
    _walk(there, 16, "three")
    there.colophon.later = timedelta(days=17)
    # Version 2 stays for another week, and whoever opens it plays the old recording.
    assert _named(there) == {"walk-garden": ([1], [])}
    there.colophon.later = timedelta(days=25)
    code, said = _due(there)
    assert code == 0 and "  version 2, " in said and f"{old}" in said


def test_a_recording_that_never_got_a_page_is_due_too_but_not_the_newest_run(
    there: Here,
) -> None:
    _walk(there, 0, "one")
    (there.folder / "walk.mp4").write_bytes(MP4 + b"lost")
    there.colophon.answer = {"exit": 1, "err": "error: no", "refused": True}
    assert there.run()[0] == 3
    there.colophon.answer = {}
    lost = _recordings(there)["walk.mp4"]["id"]
    there.colophon.later = timedelta(days=30)
    # The newest run may be going on right now, and its page may come any moment.
    assert _named(there) == {"walk-garden": ([], [])}
    (there.folder / "walk.mp4").write_bytes(MP4)
    said = _walk(there, 31, "two")
    assert lost in said
    assert _named(there) == {"walk-garden": ([1], ["walk.mp4"])}


def test_no_recording_is_due_while_a_version_that_stays_is_unknown_here(
    there: Here,
) -> None:
    _walk(there, 0, "one")
    (there.folder / "walk.mp4").write_bytes(MP4 + b"new")
    _walk(there, 20, "two")
    site = there.colophon.sites["walk-garden"]
    live = site["live_version_id"]
    there.colophon.later = timedelta(days=21)
    there.colophon.store("walk-garden", "x", "private", {"index.html": PAGE.encode()})
    site["live_version_id"] = live  # Sent from elsewhere, and put back since.
    code, said = _due(there)
    assert code == 0 and "  version 1, " in said and "  recording" not in said
    assert "  What version 3 shows is not recorded here, so no recording is" in said


def test_the_stored_files_are_read_once_for_all_subjects(there: Here) -> None:
    subjects = ("walk-one", "walk-two", "walk-three")
    for subject in subjects:
        (there.folder / "walk.mp4").write_bytes(MP4)
        _walk(there, 0, "one", subject=subject)
        (there.folder / "walk.mp4").write_bytes(MP4 + b"new")
        _walk(there, 1, "two", subject=subject)
    there.colophon.later = timedelta(days=40)
    before = len(there.colophon.calls)
    assert _named(there) == {one: ([1], ["walk.mp4"]) for one in subjects}
    asked = [path for _, path, _ in there.colophon.calls[before:]]
    # One file a page here, and the oldest is one of those that were asked for.
    pages = [path for path in asked if "/storage/files?" in path]
    assert len(pages) == len(set(pages)) == len(there.colophon.bucket)
    assert len(asked) == 1 + len(subjects) + len(pages)


def test_a_finished_run_says_what_is_due_and_no_fault_there_undoes_it(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "due" not in _walk(here, 0, "one")
    assert "due" not in _walk(here, 1, "two")
    said = _walk(here, 20, "three")
    assert "walk-garden: due at Colophon. Live is version 3.\n  version 1, " in said
    assert "  version 2, " in said and said.index("May be deleted here") < said.index(
        "due at Colophon"
    )
    for fault in (
        walk_folder.Stop("x"),
        KeyboardInterrupt(),
        OSError(5, "x"),
        KeyError("x"),
    ):

        def fail(*args: object, fault: BaseException = fault) -> None:
            raise fault

        monkeypatch.setattr(walk_due, "look", fail)
        code, said = here.run()
        assert code == 0 and "May be deleted here: 6 of 6" in said, said
        assert "Older versions were not looked at. Later: harness ui publish" in said
        assert "NOT " not in said


def test_what_is_due_needs_a_walk_a_key_and_an_answer(here: Here) -> None:
    assert _due(here) == (
        0,
        "No walk was published from this project on this machine.\n",
    )
    assert not here.colophon.calls
    _walk(here, 0, "one")
    here.colophon.replies["whoami"] = (500, b"")
    code, said = _due(here)
    assert code == 3 and "NOT LOOKED. Colophon does not answer." in said
    here.colophon.replies = {"whoami": (200, b'{"tenant":{"id":"w2"}}')}
    code, said = _due(here)
    assert code == 0 and "Its page is not in this workspace at Colophon." in said
    here.colophon.replies = {}
    creds.delete(paths.resolve(), walks.KEY)
    code, said = _due(here)
    assert code == 3 and "NOT LOOKED. There is no key" in said


@pytest.mark.parametrize(
    "more",
    [
        ["--due", "--subject", "walk-garden"],
        ["--due", "--check"],
        ["--due", "FOLDER"],
        ["--due", *OPEN],
        ["--subject", "walk-garden"],
        ["FOLDER"],
        [],
    ],
)
def test_due_stands_alone_and_a_walk_needs_its_folder_and_subject(
    here: Here, more: list[str]
) -> None:
    given = [str(here.folder) if one == "FOLDER" else one for one in more]
    at = ["--workspace", str(here.workspace)]
    code = harness_cli.main(["ui", "publish", *at, *given])
    said = here.capfd.readouterr().err
    assert code == 2 and not here.colophon.calls
    assert ("--due stands alone" if "--due" in more else "a walk needs FOLDER") in said


def test_gc_points_to_the_old_walks_of_a_project_that_has_some(here: Here) -> None:
    def look() -> str:
        config, shm = paths.resolve(), here.workspace.parent
        return gc.format_gc_text(gc.run_gc(config, here.workspace, shm_root=shm))

    assert "Walks at Colophon" not in look()
    _walk(here, 0, "one")
    _walk(here, 1, "two")
    before = len(here.colophon.calls)
    assert "  Walks at Colophon: 1 published from here. Which old ones may" in look()
    assert "harness ui publish --due" in look()
    assert len(here.colophon.calls) == before
