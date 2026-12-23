"""A walk is finished only when every byte came back from the service and the door was tried from outside.

The stand-in service below follows Colophon as read and measured on 2026-12-23: it writes its own tags into
every page, a new site that names no access is open to anyone with the link, and a closed site answers every
signed-out request with its gate.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

import harness_cli
from harness_core import creds, files, gc, paths, receipts, walks

KEY = "colo_test_" + "k" * 24
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452") + bytes(40)
MP4 = b"\0\0\0\x20ftypisom" + bytes(60)
WEBM = b"\x1aE\xdf\xa3" + b"\x42\x82\x84webm" + bytes(60)
PAGE = (
    '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>An invented walk</title>\n'
    '<link rel="stylesheet" href="walk.css">\n</head>\n<body>\n<img src="pictures/01_garden_1440.png">\n'
    '<img src="./02%20garden.png"><a href="https://example.com/">out</a>\n'
    '<video src="walk.mp4"></video>\n</body>\n</html>\n'
)
PROGRAM = """#!{python}
import base64, json, os, sys, urllib.request
from pathlib import Path
def post(path, data):
    url = os.environ["COLOPHON_API"] + path
    with urllib.request.urlopen(urllib.request.Request(url, json.dumps(data).encode())) as answer:
        return json.load(answer)
above = Path(f"/proc/{{os.getppid()}}/cmdline")
post("/ran", {{"args": sys.argv[1:], "key": os.environ.get("COLOPHON_TOKEN"), "tmp": os.environ["TMPDIR"],
              "above": above.read_bytes().decode() if above.exists() else ""}})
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
        self.door: dict[str, Any] = {}
        self.busy = 0

    def store(self, slug: str, name: str, access: str, sent: dict[str, bytes]) -> None:
        site = self.sites.setdefault(
            slug,
            {
                "id": str(uuid.uuid4()),
                "slug": slug,
                "visibility": access or "unlisted",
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
        made = {
            "id": version,
            "status": self.status,
            "created_at": "2026-12-23T06:00:00.000Z",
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

    def reply(self, status: int, body: bytes, **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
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
        if self.path != "/publish":
            return self.other()
        colophon.at("before the publish is stored")
        flags = dict(zip(data["args"][::2], data["args"][1::2], strict=True))
        if not colophon.answer.get("refused"):
            sent = {
                name: base64.b64decode(text) for name, text in data["files"].items()
            }
            access = flags.get("--visibility", "")
            colophon.store(flags["--slug"], flags["--name"], access, sent)
        colophon.at("after the publish is stored")
        answer = {"out": "https://…", "err": "", "exit": 0} | colophon.answer
        self.reply(200, json.dumps(answer).encode())

    def do_GET(self) -> None:
        colophon, at = self.server, urlsplit(self.path)
        key = self.headers.get("Authorization", "")
        colophon.calls.append(("GET", self.path, key))
        path = unquote(at.path)
        colophon.at(f"GET {path}")
        if not path.startswith("/api/v1/"):
            return self.reader(path)
        if colophon.busy:
            colophon.busy -= 1
            return self.reply(429, b"{}", Retry_After="0")
        if key != f"Bearer {KEY}":
            return self.reply(401, b"{}")
        parts = path.removeprefix("/api/v1/").split("/", 3)
        if parts == ["whoami"]:
            return self.json({"tenant": {"id": "w1", "subdomain": "garden"}})
        everything = list(colophon.sites.values())
        if parts == ["sites"]:
            # One site a page: whoever reads only the first page misses the rest.
            start = int(parse_qs(at.query).get("cursor", ["0"])[0])
            more = str(start + 1) if start + 1 < len(everything) else None
            return self.json(
                {"sites": everything[start : start + 1], "next_cursor": more}
            )
        site = next(one for one in everything if one["id"] == parts[1])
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
        slug, _, name = path.lstrip("/").partition("/")
        site = self.server.sites[slug]
        if self.server.door:
            return self.reply(**self.server.door)
        if site["visibility"] == "private":
            return self.reply(302, b"", Location="https://app.example/gate?next=x")
        data = self.server.live(slug)[name or "index.html"]
        if not name:
            # What stands in front of Colophon adds a script of its own to an open page, new every time.
            data = data.replace(
                b"</body>", f"<script>{uuid.uuid4()}</script></body>".encode()
            )
        self.reply(200, data, X_Robots_Tag="noindex, nofollow")


class Here:
    """One project, one walk folder and the stand-ins, and the command run against them."""

    def __init__(self, root: Path, colophon: Colophon, capfd: Any) -> None:
        self.colophon, self.capfd, self.key = colophon, capfd, KEY
        self.workspace, self.folder = root / "project", root / "walk"
        self.workspace.mkdir()
        subprocess.run(["git", "init", "-q", str(self.workspace)], check=True)
        (self.folder / "pictures").mkdir(parents=True)
        for name, data in {
            "index.html": PAGE.encode(),
            "walk.css": b"img{max-width:100%}\n",
            "02 garden.png": PNG + b"2",
            "pictures/01_garden_1440.png": PNG + b"1",
            "walk.mp4": MP4,
            "walk.webm": WEBM,
        }.items():
            (self.folder / name).write_bytes(data)

    def command(self, *more: str, subject: str = "walk-garden") -> list[str]:
        at = ["--workspace", str(self.workspace)]
        return ["ui", "publish", str(self.folder), *at, "--subject", subject, *more]

    def run(self, *more: str, subject: str = "walk-garden") -> tuple[int, str]:
        os.environ["COLOPHON_TOKEN"] = self.key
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


def _no_wait(seconds: float) -> None:
    pass


@pytest.fixture
def here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> Generator[Here]:
    colophon = Colophon()
    threading.Thread(target=colophon.serve_forever, daemon=True).start()
    program = tmp_path / "colophon"
    program.write_text(PROGRAM.format(python=sys.executable))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(program))
    monkeypatch.setenv("COLOPHON_API", colophon.address)
    monkeypatch.setenv("COLOPHON_TOKEN", KEY)
    monkeypatch.setattr("time.sleep", _no_wait)
    yield Here(tmp_path, colophon, capfd)
    colophon.shutdown()
    colophon.server_close()
    # Whatever a test did: the key can delete and open sites, and nothing but this ever went out.
    allowed = (
        r"/api/v1/(whoami|sites\?limit=200(&cursor=\w+)?|sites/[\w-]+(/files(/.+)?)?)"
    )
    for method, path, key in colophon.calls:
        assert method == "GET"
        assert bool(key) == path.startswith("/api/")
        assert not key or re.fullmatch(allowed, path), path
    for ran in colophon.ran:
        assert ran["args"][0] == "publish"
        assert set(ran["args"][2::2]) <= {"--slug", "--name", "--visibility"}
        assert KEY not in "".join(ran["args"]) + ran["above"]


def test_every_file_comes_back_before_one_may_be_deleted(here: Here) -> None:
    before = here.local()
    code, said = here.run()
    assert code == 0, said
    assert here.arrived() and here.local() == before
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"
    assert here.colophon.sites["walk-garden"]["name"] == "An invented walk"
    for part in (
        "Not checked: what the pictures show.",
        "Sent: version 1, 12/23/2026",
        "Read back: 6 of 6 files are there, unchanged.",
        "Signed out: index.html, 02 garden.png, walk.mp4 refused.",
        "May be deleted here: 6 of 6 files",
        "Nothing was deleted.",
    ):
        assert part in said
    assert all(f"  {here.folder / name}\n" in said for name in before)
    shown = harness_cli.main(
        [
            "ui",
            "status",
            "--workspace",
            str(here.workspace),
            "--receipt",
            "walk-walk-garden",
        ]
    )
    assert shown == 0 and here.capfd.readouterr().out == said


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
    (here.folder / "walk.css").write_bytes(b"img{max-width:98.%}\n")
    (here.folder / "03.png").write_bytes(PNG)
    code, said = here.run("--check")
    assert code == 0 and len(here.colophon.ran) == 1
    assert "Changes against version 1: 1 added, 1 changed, 1 removed" in said
    assert "  + 03.png\n  ~ walk.css\n  - walk.webm\n" in said
    code, said = here.run()
    assert code == 0 and "Sent: version 2" in said and here.arrived()
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"


@pytest.mark.parametrize(
    "moment",
    [
        "GET /api/v1/whoami",
        "before the publish is stored",
        "after the publish is stored",
        "/files/walk.css",
        "GET /walk-garden/walk.mp4",
    ],
)
def test_a_run_killed_anywhere_is_finished_by_the_same_command(
    here: Here, moment: str
) -> None:
    started: list[subprocess.Popen[str]] = []
    ready = threading.Event()

    def kill(now: str) -> None:
        if now.endswith(moment) and started and started[0].poll() is None:
            ready.wait(5)
            os.killpg(started[0].pid, signal.SIGKILL)

    here.colophon.at = kill
    command = [sys.executable, "-m", "harness_cli", *here.command()]
    started.append(
        subprocess.Popen(
            command, stdout=subprocess.PIPE, text=True, start_new_session=True
        )
    )
    ready.set()
    said = started[0].communicate(timeout=60)[0]
    assert started[0].returncode == -signal.SIGKILL and "May be deleted" not in said
    here.colophon.at = lambda now: None
    sent = len(here.colophon.sites)
    code, said = here.run()
    assert code == 0, said
    assert here.arrived() and list(here.colophon.sites) == ["walk-garden"]
    assert len(here.colophon.sites["walk-garden"]["versions"]) == 1
    assert len(here.colophon.ran) == (1 if sent else 1 + (moment[:6] == "before"))
    assert "May be deleted here: 6 of 6" in said
    assert [one.name for one in _state().iterdir() if one.is_dir()] == []


def _state() -> Path:
    return paths.resolve().state / "walks"


def test_a_first_send_that_was_cut_off_is_recognised_after_the_folder_changed(
    here: Here,
) -> None:
    record = {"site_id": "", "files": dict.fromkeys(here.local(), (0, ""))}
    receipts.save_walk(paths.resolve(), here.workspace, "walk-garden", record)
    here.colophon.store("walk-garden", "An invented walk", "private", here.local())
    (here.folder / "walk.css").write_bytes(b"p{}")
    code, said = here.run()
    assert code == 0 and "Sent: version 2" in said and here.arrived()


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


def _big_recordings(folder: Path) -> None:
    for one in range(11):
        with (folder / f"{one}.webm").open("wb") as file:
            file.truncate(99 * 1024**2)


def _many_files(folder: Path) -> None:
    for one in range(2000):
        (folder / f"{one}.css").touch()


SECRET = "".join(["AK", "IA", "98765432", "10ABCDEF"])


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
    (_write("a.css", SECRET.encode()), "a.css line 1: a secret or a private name"),
    (_write(f"{SECRET}.png", PNG), "a secret or a private name"),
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
    (_on("walk.mp4", _grow), "walk.mp4: has 131 MB"),
    (_big_recordings, "The limit is 2,000 files and 1 GB a walk"),
    (_many_files, "2006 files with 0 MB are too much"),
]


@pytest.mark.parametrize(("change", "says"), UNCLEAN)
def test_nothing_leaves_a_folder_that_is_not_a_clean_walk(
    here: Here, change: Callable[[Path], object], says: str
) -> None:
    change(here.folder)
    code, said = here.run()
    assert code == 3 and "NOT SENT. " in said and says in said
    assert not here.colophon.calls and not here.colophon.ran
    assert SECRET not in said


@pytest.mark.parametrize(
    "subject",
    [
        *("walk-1126", "walk-2026-12-23", "walk-20261223", "walk-12-23", "walk-23-dec"),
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
    "subject", ["form1120", "walk-v2", "mayor-walk", "step-1-to-3x"]
)
def test_a_number_that_is_no_date_is_fine(subject: str) -> None:
    assert not walks._DATE.search(subject)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("walk.css", b"img{max-width:10.%}\n"),
        ("02 garden.png", PNG),
        ("walk.webm", None),
        ("index.html", PAGE.encode()),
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
        (PAGE.encode(), False),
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
    assert walks.unchanged_page(PAGE.encode(), theirs, SITE) is same


def test_a_tag_of_ours_is_never_taken_for_one_of_colophons() -> None:
    ours = PAGE.encode().replace(b'"utf-8">', b'"utf-8">' + CARD)
    assert not walks.unchanged_page(ours, GOOD, SITE)
    assert not walks.unchanged_page(GOOD, GOOD, SITE)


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
            "index.html is not the page of this walk.",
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
    assert "cannot be taken back singly" in said and "Not checked: what the pic" in said
    assert "Signed out: index.html, 02 garden.png, walk.mp4 open." in said
    assert (
        "data of: nobody, all invented. Every one looked at by: the gardener." in said
    )
    record = receipts.latest_walk(paths.resolve(), here.workspace, "walk-garden")
    assert record and record["statement"] == {
        "pictures_show_data_of": "nobody, all invented",
        "every_picture_looked_at_by": "the gardener",
    }


@pytest.mark.parametrize("given", [OPEN[:1], OPEN[:3], (*OPEN[:4], " ")])
def test_an_open_walk_needs_the_whole_statement(
    here: Here, given: tuple[str, ...]
) -> None:
    code, said = here.run(*given)
    assert code == 3 and "Say whose data the pictures show" in said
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
    assert code == 3 and "has not published it: Somebody's page, private" in said
    assert not here.colophon.ran


def test_a_site_deleted_while_we_look_does_not_come_back_open(here: Here) -> None:
    here.run()
    (here.folder / "walk.css").write_bytes(b"p{}")

    def delete(now: str) -> None:
        if now.startswith("before"):
            del here.colophon.sites["walk-garden"]

    here.colophon.at = delete
    code, said = here.run()
    assert code == 0 and "Sent: version 1" in said, said
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"


def test_a_version_colophon_holds_back_is_not_finished(here: Here) -> None:
    here.colophon.status = "held"
    here.colophon.answer = {"out": "held for review — flagged"}
    code, said = here.run()
    assert (
        code == 3 and "NOT FINISHED. Colophon holds the new version back (held)" in said
    )


def test_what_counts_is_what_is_there_not_what_the_program_said(here: Here) -> None:
    here.colophon.answer = {"exit": 1, "err": "error: could not reach the service"}
    code, said = here.run()
    assert code == 0 and here.arrived() and "Read back: 6 of 6" in said


def test_a_refused_publish_says_why(here: Here) -> None:
    said_so = {"exit": 1, "err": "error: 20 publishes a minute", "refused": True}
    here.colophon.answer = said_so
    code, said = here.run()
    assert code == 3 and "NOT SENT. Colophon said: 20 publishes a minute" in said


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
    here.colophon.busy = 3
    assert here.run()[0] == 0


@pytest.mark.parametrize("key", ["", "wrong"])
def test_without_a_working_key_nothing_leaves(here: Here, key: str) -> None:
    here.key = key
    code, said = here.run()
    assert code == 3 and "colophon create-token --name harness-walks" in said
    assert ("Colophon answers 401 to the key" in said) == bool(key)
    assert "2>/dev/null" in said and not here.colophon.ran


def test_the_key_comes_from_the_vault_and_stays_in_one_process(
    here: Here, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COLOPHON_TOKEN")
    config = paths.resolve()
    creds.put(config, walks.KEY, scope="colophon", label="x", secret_bytes=KEY.encode())
    assert harness_cli.main(here.command()) == 0
    said = here.capfd.readouterr()
    assert "Read back: 6 of 6" in said.out and here.arrived()
    assert here.colophon.ran[0]["key"] == KEY
    assert Path(here.colophon.ran[0]["tmp"]).is_relative_to(config.state)
    kept = b"".join(
        one.read_bytes() for one in config.state.rglob("*") if one.is_file()
    )
    assert KEY not in said.out + said.err and KEY.encode() not in kept
