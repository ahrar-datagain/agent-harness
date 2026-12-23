"""A finished walk on Colophon: check the folder, send it, read it back, try the door from outside.

A local file is called deletable only when its exact bytes were read back from the live version, at an
address whose door was tried signed out, in the same run. Everything before that is sent, never finished.

The program's sign-in cannot hand out a file's bytes, so a key of its own does it. `with_key` gives it to
one process, as `COLOPHON_TOKEN`. A key belongs to one workspace, so no `colophon switch` elsewhere can move
a walk. It could also delete or open any site there: this module sends GET requests and runs
`colophon publish`, and nothing else.
"""

from __future__ import annotations

import hashlib
import html
import http.client
import json
import os
import posixpath
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple
from urllib.parse import quote, unquote, urlsplit

from harness_core import colophon_tickets, creds, files, fs, leak, paths, receipts
from harness_core.errors import HarnessError, render
from harness_core.leak import media
from harness_core.leak.review import WorkspaceScan

KEY: Final = "colophon-walks"
API: Final = "https://api.usercontent.colophon.fyi"
PICTURES: Final = ("png", "jpg", "jpeg", "webp")
RECORDINGS: Final = ("mp4", "webm")
KINDS: Final = (*PICTURES, *RECORDINGS, "html", "css", "vtt")
# Colophon's limits on our plan, read on 2026-12-23. Its server refuses what is over them as well.
MIB: Final = 1024 * 1024
MAX_FILE, MAX_WALK, MAX_FILES = 100 * MIB, 1024 * MIB, 2000
RUN_LIMIT_S: Final = 2 * 3600
NEW_KEY: Final = (
    "The owner makes one:\n"
    "  colophon create-token --name harness-walks --scopes publish 2>/dev/null"
    f" | harness creds put {KEY} --scope colophon"
    ' --label "Publish and read back walks" --from-stdin'
)
_MONTH: Final = "(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_DATE: Final = re.compile(
    rf"(^|-)(\d{{4}}|\d{{6}}|\d{{8}}|\d\d?-\d\d?|\d\d?-?{_MONTH}|{_MONTH}-?\d+)(?=-|$)"
)
_NAMED: Final = re.compile(r"\b(?:src|href|poster)\s*=\s*[\"']([^\"'?#]+)", re.I)
# What Colophon writes into every page it stores: link previews, and its counter (`unchanged_page`).
_PREVIEWS: Final = re.compile(
    rb'(<meta (property="og:(title|description|type|image|image:(width|height|alt))"'
    rb'|name="twitter:card") content="[^"<>]*" data-colophon-card>)*'
)


class Stop(HarnessError):
    """Why a walk was not sent, or is not finished, in sentences for whoever ran the command."""

    def __init__(self, *lines: str) -> None:
        super().__init__("walk_stopped")
        self.lines = lines


@dataclass(frozen=True)
class Walk:
    """The private copy of a checked folder: what was checked is what leaves."""

    subject: str
    copy: Path
    files: dict[str, tuple[int, str]]
    everyone: bool


@dataclass(frozen=True)
class Call:
    """What was asked for.

    ``statement`` makes a walk that anyone with the link can open: whose data its pictures show, and who
    looked at every one of them. Without it, only members of the workspace can open the walk.
    """

    config: paths.HarnessPaths
    workspace: Path
    folder: Path
    subject: str
    key: str
    check: bool = False
    statement: Mapping[str, str] | None = None
    say: Callable[[str], None] = print


def with_key(config: paths.HarnessPaths, command: Sequence[str]) -> int:
    """Run this harness command again in one process that has the key, and in no other."""
    if not creds.has(config, KEY)["exists"]:
        print(f"NOT SENT. There is no key to read a walk back with. {NEW_KEY}")
        return 3
    again = [sys.executable, "-I", "-m", "harness_cli", *command]
    try:
        return creds.exec_with_credential(
            config, KEY, again, env_var="COLOPHON_TOKEN", timeout=RUN_LIMIT_S
        )
    except subprocess.TimeoutExpired:
        print("NOT FINISHED. Two hours were not enough. Run the same command again.")
        return 3


def _unfit(path: Path, name: str) -> str:
    """Why this entry of the folder does not go out, or an empty string."""
    if path.is_symlink():
        return "is a link. Put the file itself there."
    # Colophon's program leaves some of these out without a word, and its server never shows others.
    never = ("node_modules", "__pycache__", "_v", "_media")
    if (
        any(part.startswith(".") or part in never for part in name.split("/"))
        or not name.isprintable()
        or "\\" in name
    ):
        return "a file or folder of this name never goes out."
    if path.is_dir():
        return "" if os.access(path, os.R_OK | os.X_OK) else "cannot be read."
    if not path.is_file() or media.suffix(name) not in KINDS:
        return f"this kind never goes out. A walk holds {', '.join(KINDS)}."
    if (size := path.stat().st_size) > MAX_FILE:
        return f"has {size // MIB} MB, the limit is 100. Cut it into parts or encode it smaller."
    return ""


def _copy(source: Path, target: Path) -> tuple[tuple[int, str], str]:
    """Copy one file and say its size, its SHA-256 and which kinds its first bytes fit."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest, size, fits = hashlib.sha256(), 0, " ".join(KINDS[-3:])
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    with open(descriptor, "rb") as read, open(target, "xb") as write:
        while piece := read.read(MIB):
            if not size and (b"\0" in piece or media.signature(piece)):
                fits = media.signature(piece)
            digest.update(piece)
            size += write.write(piece)
    return (size, digest.hexdigest()), fits


def take(folder: Path, subject: str, copy: Path, everyone: bool) -> Walk:
    names: list[str] = []
    wrong: list[str] = []
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if why := _unfit(path, name):
            wrong.append(f"{name}: {why}")
        elif path.is_file():
            names.append(name)
    total = sum((folder / name).stat().st_size for name in names)
    if len(names) > MAX_FILES or total > MAX_WALK:
        wrong.append(
            f"{len(names)} files with {total // MIB} MB are too much. The limit is 2,000 "
            "files and 1 GB a walk. Make two walks of it, or encode it smaller."
        )
    if "index.html" not in names:
        wrong.append("The folder has no page. A walk needs an index.html.")
    if wrong:
        raise Stop(*wrong)
    walk = Walk(subject, copy, {}, everyone)
    for name in names:
        walk.files[name], fits = _copy(folder / name, copy / name)
        if media.suffix(name) not in fits.split():
            wrong.append(f"{name}: what is inside is not {media.suffix(name)}.")
    for name in (one for one in names if media.suffix(one) == "html"):
        page = (copy / name).read_bytes()
        if re.search(rb"data-colophon|/colophon\.js", page, re.I):
            wrong.append(f"{name}: was saved from Colophon. Take Colophon's tags out.")
        elif _places(page) is None:
            wrong.append(f"{name}: has no complete <head>.")
        for found in _NAMED.finditer(html.unescape(page.decode("utf-8", "replace"))):
            named = found[1].strip()
            parts = urlsplit(named)
            file = posixpath.normpath(
                posixpath.join(posixpath.dirname(name), unquote(parts.path))
            )
            wanted = {file, posixpath.normpath(f"{file}/index.html")}
            if not parts.scheme and not parts.netloc and not wanted & walk.files.keys():
                wrong.append(f"{name}: names {named}, which is not in the folder.")
    if wrong:
        raise Stop(*wrong)
    return walk


def _places(page: bytes) -> tuple[int, int] | None:
    """Where Colophon writes: after the charset, or else after `<head>`, and before `</head>`."""
    head = re.search(rb"<head(?=[\s/>])[^>]*>", page, re.I)
    end = re.search(rb"</head\s*>", page, re.I)
    if not head or not end or end.start() < head.end():
        return None
    charset = (
        rb"<meta\b[^>]*\s(?:charset\s*=|http-equiv\s*=\s*[\"']?content-type)[^>]*>"
    )
    meta = re.search(charset, page[head.end() : end.start()], re.I)
    return head.end() + (meta.end() if meta else 0), end.start()


def unchanged_page(ours: bytes, theirs: bytes, site_id: str) -> bool:
    """Whether a page came back as it was sent, apart from Colophon's own tags at their two places.

    Nothing is searched for or cut out. The page must be ours up to the first place, then link previews in
    their exact form or none, then ours up to `</head>`, then the counter of this very site, then ours.
    """
    if (places := _places(ours)) is None:
        return False
    top, end = places
    counter = f'<script defer src="/colophon.js" data-site="{site_id}"></script>'
    after = ours[top:end] + counter.encode() + ours[end:]
    previews = theirs[top : max(top, len(theirs) - len(after))]
    return theirs == ours[:top] + previews + after and bool(
        _PREVIEWS.fullmatch(previews)
    )


def _ask[T](url: str, use: Callable[[http.client.HTTPResponse], T], key: str = "") -> T:
    """GET one address, and never follow a redirect: the key goes nowhere but where it is sent."""
    parts = urlsplit(url)
    connect = http.client.HTTPSConnection
    if parts.scheme != "https":
        if parts.hostname != "127.0.0.1":
            raise Stop("Colophon's address is not https.")
        connect = http.client.HTTPConnection
    for wait in (1, 3, 9, 27, 0):
        line = connect(parts.hostname or "", parts.port, timeout=60)
        try:
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            line.request("GET", url.partition(parts.netloc)[2], headers=headers)
            answer = line.getresponse()
            if answer.status == 429:
                asked = answer.getheader("Retry-After") or ""
                wait = min(int(asked), 60) if asked.isdigit() else 60
            elif key and answer.status in (401, 403):
                raise Stop(
                    f"Colophon answers {answer.status} to the key. Does it still hold? {NEW_KEY}"
                )
            elif answer.status < 500:
                return use(answer)
        except OSError, http.client.HTTPException:
            pass  # Tried again, and said below when that does not help.
        finally:
            line.close()
        time.sleep(wait)
    raise Stop("Colophon does not answer.")


def _came_back(
    answer: http.client.HTTPResponse, walk: Walk, name: str, site_id: str
) -> bool:
    """Whether this answer holds the file as it was sent. Only a page is ever held in memory."""
    if answer.status != 200:
        return False
    is_page = media.suffix(name) == "html"
    digest, size, page = hashlib.sha256(), 0, bytearray()
    while piece := answer.read(MIB):
        digest.update(piece)
        size += len(piece)
        page += piece if is_page else b""
    if size != int(answer.getheader("Content-Length") or size):
        raise http.client.IncompleteRead(b"")
    if is_page:
        return unchanged_page((walk.copy / name).read_bytes(), bytes(page), site_id)
    return (size, digest.hexdigest()) == walk.files[name]


class Live(NamedTuple):
    """The live version against the folder. Nothing in the three lists means proven."""

    version: str
    added: list[str]
    changed: list[str]
    removed: list[str]


class Service:
    """The calls this command needs. Each is a GET, so none of them can change or delete anything."""

    def __init__(self, key: str) -> None:
        self._origin = os.environ.get("COLOPHON_API", "").rstrip("/") or API
        self.key = key

    def ask[T](self, path: str, use: Callable[[http.client.HTTPResponse], T]) -> T:
        return _ask(f"{self._origin}/api/v1/{path}", use, self.key)

    def json(self, path: str) -> dict[str, Any]:
        """The answer, or nothing when there is no such thing."""
        return self.ask(
            path,
            lambda answer: json.loads(answer.read()) if answer.status == 200 else {},
        )

    def site(self, subject: str) -> dict[str, Any] | None:
        """The site at this address, with its versions, the newest first."""
        cursor = ""
        while True:
            page = self.json(f"sites?limit=200{cursor}")
            for site in page["sites"]:
                if site["slug"] == subject:
                    return self.json(f"sites/{site['id']}")
            if not page["next_cursor"]:
                return None
            cursor = f"&cursor={quote(page['next_cursor'], safe='')}"

    def sizes(self, site_id: str) -> tuple[str, dict[str, int]]:
        """The live version and the size of each of its files, or nothing when none is live."""
        found = self.json(f"sites/{site_id}/files")
        sizes = {one["path"]: one["size"] for one in found.get("files", ())}
        return found.get("version_id", ""), sizes

    def live(self, site: Mapping[str, Any], walk: Walk) -> Live:
        """Read the live version back and compare every file, four at a time."""
        site_id = site["id"]
        version, sizes = self.sizes(site_id)

        def same(name: str) -> bool:
            if media.suffix(name) != "html" and sizes[name] != walk.files[name][0]:
                return False
            path = f"sites/{site_id}/files/{quote(name)}"
            return self.ask(path, lambda got: _came_back(got, walk, name, site_id))

        both = [name for name in walk.files if name in sizes]
        with ThreadPoolExecutor(4) as pool:
            good = list(pool.map(same, both))
        if {version, self.sizes(site_id)[0]} != {site["live_version_id"]}:
            raise Stop("Somebody else published here in the meantime.")
        return Live(
            version,
            [name for name in walk.files if name not in sizes],
            [name for name, well in zip(both, good, strict=True) if not well],
            [name for name in sizes if name not in walk.files],
        )


def _try_door(site: Mapping[str, Any], version: str, walk: Walk) -> str:
    """Open the page, a picture and a recording signed out. Returns what was tried."""
    home: str = site["url"]

    def wrong(answer: http.client.HTTPResponse, name: str) -> str:
        """What was seen that should not be, or an empty string."""
        got = f"answers {answer.status}"
        if not walk.everyone:
            gate = urlsplit(answer.getheader("Location", ""))
            away = gate.netloc not in ("", urlsplit(home).netloc)
            shut = away and gate.path == "/gate" and not answer.read(1)
            if answer.status == 302 and shut:
                return ""
            return f"{got} and does not ask to sign in"
        if answer.status != 200:
            return got
        if "noindex" not in answer.getheader("X-Robots-Tag", ""):
            return "does not keep search engines away"
        if name != "index.html":
            same = _came_back(answer, walk, name, site["id"])
            return "" if same else "is not the file that was sent"
        # Cloudflare adds a script to an open page, new every time. Its bytes were proven before; here it
        # only has to be the page of this site.
        mark = f'data-site="{site["id"]}"'.encode()
        return "" if mark in answer.read() else "is not the page of this walk"

    tried = ["index.html"]
    for kinds in (PICTURES, RECORDINGS):
        tried += [name for name in walk.files if media.suffix(name) in kinds][:1]
    for name in tried:
        # With the version in the address, no cache answers with an older one.
        url = f"{home}{'' if name == 'index.html' else quote(name)}?walk={version}"
        if seen := _ask(url, lambda answer, name=name: wrong(answer, name)):
            raise Stop(f"Signed out, {name} {seen}. Have this address checked now.")
    return ", ".join(tried)


def _day(moment: str) -> str:
    return datetime.fromisoformat(moment).astimezone().strftime("%m/%d/%Y %H:%M %Z")


def _number(site: Mapping[str, Any], version: str) -> int:
    ids = [one["id"] for one in reversed(site["versions"])]
    return ids.index(version) + 1


def publish(call: Call) -> dict[str, Any]:
    """Check, send, read back, try the door. The same call goes on wherever an earlier one was cut off."""
    subject, lines = call.subject, list[str]()
    result = {"state": "not_sent", "subject": subject, "deletable": [], "lines": lines}

    def say(line: str) -> None:
        lines.append(line)
        call.say(line)

    try:
        if not re.fullmatch(r"(?=.{4,48}$)[a-z0-9]+(-[a-z0-9]+)*", subject):
            raise Stop(
                "A subject has 4 to 48 small letters, digits and single hyphens."
            )
        if _DATE.search(subject):
            raise Stop(
                "The subject holds a date. A walk keeps one address, and its versions have "
                "the dates. A number that is no date is joined to a word: form1120."
            )
        if not all(text.strip() for text in (call.statement or {}).values()):
            raise Stop("Say whose data the pictures show and who looked at every one.")
        base = call.config.ensure_state_dir(call.config.state / "walks")
        with files.exclusive_lock(base / f"{subject}.lock", timeout_s=0):
            area = base / subject
            fs.owned_tree(area, root=base)  # Left by a run that was killed.
            try:
                call.config.ensure_state_dir(area)
                everyone = call.statement is not None
                walk = take(call.folder, subject, area / "site", everyone)
                _run(call, walk, Service(call.key), result, say)
            finally:
                fs.owned_tree(area, root=base)
    except HarnessError as stop:
        said = stop.lines if isinstance(stop, Stop) else [render(stop)]
        if stop.code == "state_lock_busy":
            said = ["Another run of this walk is going on."]
        sent = result["state"] == "not_finished"
        for line in said[:20]:
            say(f"{'NOT FINISHED' if sent else 'NOT SENT'}. {line}")
        say("Delete nothing here. After a cut or a fault, run the same command again.")
    return result


def _run(
    call: Call,
    walk: Walk,
    service: Service,
    result: dict[str, Any],
    say: Callable[[str], None],
) -> None:
    rules = WorkspaceScan(call.config).ruleset(call.workspace)
    save = partial(receipts.save_walk, call.config, call.workspace, walk.subject)
    page = (walk.copy / "index.html").read_text("utf-8", "replace")
    titled = re.search(r"<title[^>]*>([^<]+)</title>", page, re.I)
    title = " ".join(html.unescape(titled[1]).split())[:100] if titled else walk.subject
    texts = [name for name in walk.files if media.suffix(name) in KINDS[-3:]]
    names = leak.scan_text(
        rules, "\n".join([title, *walk.files]), path="title and names"
    )
    if hits := [*leak.scan_tree(rules, walk.copy, paths=texts).hits, *names.hits]:
        raise Stop(
            *(
                f"{hit.path} line {hit.line}: a secret or a private name ({hit.pattern_id})."
                for hit in hits
            )
        )
    amount = f"{len(walk.files)} files, {sum(s for s, _ in walk.files.values()) / 1e6:.1f} MB"
    say(f"Checked: {amount}. No secret or private name in the text.")
    say("Not checked: what the pictures show. Only a person can see that.")

    place = service.json("whoami")["tenant"]
    last = receipts.latest_walk(call.config, call.workspace, walk.subject)
    site = service.site(walk.subject)
    access = "unlisted" if walk.everyone else "private"
    now = Live("", list(walk.files), [], [])
    if site:
        # Ours by its id, or by the file names of a first send that was cut off before it had one.
        if last is None or (
            last["site_id"] != site["id"]
            if last["site_id"]
            else last["files"].keys() != service.sizes(site["id"])[1].keys()
        ):
            raise Stop(
                f"This address exists, and this project has not published it: {site['name']}, "
                f"{site['visibility']}, {len(site['versions'])} versions. Take another subject."
            )
        if site["visibility"] != access:
            raise Stop(
                f"This address is {site['visibility']} and stays so, with all its earlier versions. "
                f"This walk would be {access}: give it a subject of its own."
            )
        if site["live_version_id"]:
            now = service.live(site, walk)
    say(
        f"Goes to: {place['subdomain']}, {site['url'] if site else walk.subject + ' (new)'}"
    )
    say(
        "  unlisted: anyone with the link can open it, and every earlier version too. "
        "A picture that went out once cannot be taken back singly."
        if walk.everyone
        else "  private: only members of the workspace can open it."
    )
    if call.statement:
        whose, who = call.statement.values()
        say(f"  The pictures show data of: {whose}. Every one looked at by: {who}.")
    counts = [len(now.added), len(now.changed), len(now.removed)]
    old = (
        f" against version {_number(site, now.version)}" if site and now.version else ""
    )
    say("Changes{}: {} added, {} changed, {} removed".format(old, *counts))
    # Of a walk that is new here, every file is an added one. That needs no list.
    for mark, some in (("+", now.added), ("~", now.changed), ("-", now.removed)):
        for name in some if now.version else ():
            say(f"  {mark} {name}")
    if call.check:
        result["state"] = "checked"
        say("Nothing was sent. This was only the check.")
        return

    record: dict[str, Any] = {"state": "sending", "workspace": place["id"]}
    record |= {"statement": call.statement, "files": walk.files}
    record["site_id"] = site["id"] if site else ""
    row = save(record)
    done = "Already there"
    if site is None or any(now[1:]):
        done = "Sent"
        site, said = _send(service, site, title, walk, result, rules)
        record["site_id"] = site["id"]
        save(record, row=row)
        if site["live_version_id"] != site["versions"][0]["id"]:
            status = site["versions"][0]["status"]
            raise Stop(f"Colophon holds the new version back ({status}): {said}")
        now = service.live(site, walk)
        if lost := [*now.added, *now.changed, *now.removed]:
            raise Stop("Not the same as here: " + ", ".join(lost[:20]))
    result["state"] = "not_finished"
    number = _number(site, now.version)
    say(f"{done}: version {number}, {_day(site['versions'][-number]['created_at'])}.")
    say(
        f"Read back: {len(walk.files)} of {len(walk.files)} files are there, unchanged."
    )
    tried = _try_door(site, now.version, walk)
    say(f"Signed out: {tried} {'open' if walk.everyone else 'refused'}.")
    say(f"Link: {site['url']}")
    if site["expires_at"]:
        say(
            f"May be deleted here: nothing, the address ends {_day(site['expires_at'])}."
        )
    else:
        result["deletable"] = _still_same(call.folder.absolute(), walk)
        say(f"May be deleted here: {len(result['deletable'])} of {amount}")
        for path in result["deletable"]:
            say(f"  {path}")
    say(f"Nothing was deleted. Record: harness ui status --receipt walk-{walk.subject}")
    result |= {"state": "proven", "link": site["url"], "version": number}
    record |= {"site_id": site["id"], "version_id": now.version, **result}
    save(record, row=row)


def _send(
    service: Service,
    site: dict[str, Any] | None,
    title: str,
    walk: Walk,
    result: dict[str, Any],
    rules: leak.Ruleset,
) -> tuple[dict[str, Any], str]:
    """One publish, then the site as it really is, whatever the program answered."""
    before = site["versions"][0]["id"] if site and site["versions"] else None
    # A private walk always names its access: were the site deleted since we looked, Colophon would make a
    # new one that anyone with the link can open. An open one is named only when it is new.
    access = "private" if not walk.everyone else "" if site else "unlisted"
    result["state"] = "not_finished"
    try:
        done = colophon_tickets.publish_folder(
            walk.copy,
            walk.subject,
            name=site["name"] if site else title,
            visibility=access,
            key=service.key,
            timeout=300 + sum(size for size, _ in walk.files.values()) // 1_000_000,
        )
        said = colophon_tickets.ticket_reason(done.stderr or done.stdout, rules)
    except HarnessError as error:
        said = render(error)
    site = service.site(walk.subject)
    if site is None or not site["versions"] or site["versions"][0]["id"] == before:
        result["state"] = "not_sent"
        raise Stop(f"Colophon said: {said}")
    return site, said


def _still_same(folder: Path, walk: Walk) -> list[str]:
    """The files here that are still exactly what was read back."""
    same: list[str] = []
    for name, (_, digest) in walk.files.items():
        path = folder / name
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() == digest:
                    same.append(str(path))
    return same
