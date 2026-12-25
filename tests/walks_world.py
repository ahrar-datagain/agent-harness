"""A walk is finished only when every byte came back from the service and the door was tried from outside.

The stand-in service below follows Colophon as read and measured on 2026-12-23: it writes its own tags into
every page, a new site that names no access is open to anyone with the link, and a closed site answers every
signed-out request with its gate.

This is what its tests stand on. They are in `test_walks.py`."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import select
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
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

import harness_cli
from harness_core import (
    creds,
    paths,
    walks,
)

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


def _alive(pid: int) -> bool:
    try:
        return (
            Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
        )
    except FileNotFoundError, ProcessLookupError:
        return False


def stopped(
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


def copies() -> list[str]:
    return [one.name for one in _state().iterdir() if one.is_dir()]


def _state() -> Path:
    return paths.resolve().state / "walks"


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
