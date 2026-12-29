"""A finished walk on Colophon: check the folder, send it, read it back, try the door from outside.

A local file is called deletable only when its exact bytes were read back from the live version, at an
address whose door was tried signed out, in the same run. Everything before that is sent, never finished.

The program's sign-in cannot hand out a file's bytes, so a key of its own does it. It is taken from the
vault after everything here was checked, and only `colophon publish` gets it from us. A key belongs to one
workspace, so no `colophon switch` elsewhere can move a walk. It could also delete or open any site there:
this module sends GET requests and runs `colophon publish`, and nothing else.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import threading
import time
from bisect import bisect_left
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple
from urllib.parse import quote, urlsplit
from uuid import UUID

from harness_core import (
    calm_git,
    colophon_tickets,
    creds,
    files,
    fs,
    leak,
    neighbours_list,
    older_git,
    own_changes,
    paths,
    receipts,
    ticket_of,
    walk_due,
    where,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError, render
from harness_core.leak import media
from harness_core.leak.review import WorkspaceScan
from harness_core.leak.scan import regular_reader
from harness_core.neighbours import Row
from harness_core.stopping import Stopping
from harness_core.walk_due import day, number
from harness_core.walk_folder import (
    MIB,
    ONE_LINE,
    PICTURES,
    RECORDINGS,
    TEXTS,
    Refused,
    Stop,
    Walk,
    page_as_sent,
    take,
)
from harness_core.walk_recordings import LINES, Recordings, read_lines

KEY: Final = "colophon-walks"
NEW_KEY: Final = (
    "The owner makes one:\n"
    "  colophon create-token --name harness-walks --scopes publish 2>/dev/null"
    f" | harness creds put {KEY} --scope colophon"
    ' --label "Publish and read back walks" --from-stdin'
)
_MONTH: Final = (
    "(jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sept?(ember)?"
    "|oct(ober)?|nov(ember)?|dec(ember)?)"
)
_MM, _DD, _YEAR = "(0[1-9]|1[0-2])", r"(0[1-9]|[12]\d|3[01])", r"(19|20)\d\d"
_DATE: Final = re.compile(
    rf"(^|-)({_YEAR}{_MM}?|({_YEAR}|\d\d)?({_MM}-?{_DD}|{_DD}-?{_MM})({_YEAR}|\d\d)?"
    rf"|\d\d?-?{_MONTH}|{_MONTH}-?(\d\d?|\d{{4}}))(?=-|$)"
)
# Answers after which a walk may be there all the same. Any other refusal comes before it is stored.
_UNSURE: Final = re.compile(
    r"\d{3}\b|could not |publish failed|no answer|the answer|.*may have been added",
    re.I,
)
# What Cloudflare puts into every open page, new each time: one script, right before its end.
_CLOUDFLARE: Final = re.compile(
    rb"<script>\(function\(\)\{[^<]*window\.__CF\$cv\$params=[^<]*/cdn-cgi/challenge-platform/"
    rb"[^<]*</script>(?=\s*(</body\s*>|$))",
    re.I,
)

type Files = Mapping[str, tuple[int, str]]


@dataclass(frozen=True)
class Call:
    """What was asked for.

    ``everyone`` makes a walk that anyone with the link can open. It needs ``whose`` data its pictures show
    and ``who`` looked at every one of them. Without it, only members of the workspace can open the walk.
    """

    config: paths.HarnessPaths
    workspace: Path
    folder: Path
    subject: str
    check: bool = False
    everyone: bool = False
    whose: str = ""
    who: str = ""
    say: Callable[[str], None] = print
    stopping: Stopping = field(default_factory=Stopping)
    shows: tuple[str, ...] = ()
    ran: tuple[str, ...] = ()


def _key(config: paths.HarnessPaths) -> str:
    try:
        key = creds.reveal(config, KEY).decode().strip()
        if re.fullmatch(r"[!-~]+", key):
            return key
    except HarnessError, UnicodeDecodeError:
        pass
    raise Stop(f"There is no key to read a walk back with. {NEW_KEY}")


def _wrong_words(call: Call) -> str:
    """What is wrong with what was asked for, before anything is read or copied."""
    if not re.fullmatch(r"(?=.{4,48}$)[a-z0-9]+(-[a-z0-9]+)*", call.subject):
        return "A subject has 4 to 48 small letters, digits and single hyphens."
    if _DATE.search(call.subject):
        return (
            "The subject holds a date. A walk keeps one address, and its versions have "
            "the dates. A number that is no date is joined to a word: form1120."
        )
    said = [bool(text.strip()) for text in (call.whose, call.who)]
    if call.everyone and not all(said):
        return "Say whose data the pictures and recordings show and who looked at every one."
    if any(said) and not call.everyone:
        return "Whose data it is and who looked belongs to --anyone-with-the-link-can-open-it."
    for value in call.shows:
        key, colon, prefix = value.partition(":")
        if not colon or not colophon_tickets.ISSUE_KEY_RE.fullmatch(key):
            return "Use --shows KEY:OUTCOME, for example --shows SHOP-5:9bd6d814."
        # A prefix may end anywhere in the printed UUID, including at a dash.
        shape = re.sub(r"[0-9a-fA-F]", "0", prefix)
        if len(prefix) < 8 or not str(UUID(int=0)).startswith(shape):
            return (
                f"Use --shows {key}:OUTCOME with at least eight characters of the outcome ID.\n"
                f"Find the ID with colophon work list {key} --kind criterion --json"
            )
    if any(not older_git.COMMIT.fullmatch(s.lower()) for s in call.ran):
        return "--ran needs seven or more hexadecimal digits of a commit."
    if not call.check and not colophon_tickets.resolve_binary():
        return "The program colophon, which sends a walk, is not installed here."
    return ""


def _builds(call: Call, walk: Walk, repos: list[Path]) -> list[tuple[str, str]]:
    """Resolve object prefixes directly. A branch or tag with a hexadecimal name is no build."""
    requested = {name.lower() for name in call.ran}
    if not requested:
        return []
    # The first line includes the markup. Only the two readings of the page text count.
    words = walk.words["index.html" + ONE_LINE].partition("\n")[2]
    named = set(re.findall(r"\b[0-9a-f]{7,64}\b", words.lower()))
    # A shorter number printed on the page must itself identify this build.
    prefixes = requested | {
        n[:i] for n in requested for i in range(7, len(n)) if n[:i] in named
    }
    found: dict[str, list[tuple[Path, str]]] = {name: [] for name in prefixes}
    options = ["--disambiguate=" + n for n in prefixes]
    for repo in repos:
        # harness: allow-loop-io one batch of all requested builds per repository
        ids = calm_git.look(repo, "rev-parse", *options)
        if not ids:
            continue
        kinds = calm_git.look(repo, "cat-file", "--batch-check", data=ids)
        for line in set(kinds.decode().splitlines()):
            oid, kind, _ = line.split()
            if kind == "commit":
                for i in range(7, len(oid) + 1):
                    if (n := oid[:i]) in found:
                        found[n].append((repo, oid))
    builds: set[tuple[str, str]] = set()
    for name in sorted(requested):
        matches = found[name]
        if len(matches) != 1:
            raise Stop(
                f"--ran {name} must name exactly one commit in one repository of this program."
            )
        repo, oid = matches[0]
        printed = {oid[:i] for i in range(7, len(oid) + 1)} & named
        if not any(len(found.get(n, matches)) == 1 for n in printed):
            raise Stop(
                f"The page does not name {name}. Write down which build you walked, as the page itself says it."
            )
        builds.add((own_changes.identity(repo, oid), oid))
    return sorted(builds)


def _ticket_rows(
    key: str, workspace: str, version: int = 0
) -> tuple[Row, dict[str, Row]]:
    """Read all outcomes, or the pinned outputs at that same ticket revision."""
    pins = bool(version)
    what = "outputs" if pins else "outcomes"
    args = ["context", "view", key, "--limit", "200"] if pins else ["work", "list", key, "--kind", "criterion"]  # fmt: skip
    args += ["--workspace-id", workspace, "--json"]
    items: dict[str, Row] = {}
    seen, more = set[str](), list[str]()
    while True:
        at = ["--issue-version", str(version)] if version else []
        try:
            # harness: allow-loop-io Colophon gives one cursor at a time
            page = colophon_tickets.call([*args, *more, *at])
        except colophon_tickets.TicketCallError as exc:
            raise Stop(f"Could not read the {what} of {key}. {exc.reason}") from exc
        version = version or page["issue_version"]
        if type(version) is not int or version <= 0 or (page["key"], page["issue_version"]) != (key, version):  # fmt: skip
            raise Stop(f"Colophon did not give one version of {key}. Try again.")
        for item in page["artifacts" if pins else "items"]:
            id_ = item["id"]
            wrong = not pins and (item["kind"] != "criterion" or not item["title"])
            if wrong or str(UUID(str(id_))) != id_ or id_ in items:
                raise Stop(f"Colophon did not give the {what} of {key} in full.")
            items[id_] = item
        cursor = page["next"]
        count = page["summary"]["artifact_count"] if pins else page["work"]["criterion_count"]  # fmt: skip
        if not cursor and len(items) == count:
            return page, items
        if not cursor or cursor in seen:
            raise Stop(f"Colophon did not give the {what} of {key} in full.")
        seen.add(cursor)
        more = ["--cursor", cursor]


def _reuse_pins(
    workspace: str,
    site: str,
    prior: Mapping[tuple[str, str], dict[str, tuple[bool, int]]],
    shows: list[Row],
) -> None:
    """Choose pins for one ticket revision. Colophon hides removed links and never reuses
    their IDs. A repeat keeps its old ID. A different page renews a standing pin."""
    links: dict[str, Row] | None = None
    removed = 0
    for one in shows:
        key, outcome = one["ticket"], one["outcome"]
        known = prior.get((key, outcome), {})
        if not known:
            continue
        keep = [first for first, (same, _) in known.items() if same]
        if not keep:
            if links is None:
                # harness: allow-loop-io one paged snapshot per ticket for all its outcomes
                page, links = _ticket_rows(key, workspace, one["version"])
                # An absent link may still be in flight. No unlink since its first
                # declaration means both versions must use the same ID.
                history = page["history"]
                removed = next((h["issue_version"] for h in history if h["removed"]), 0)
                if not removed and page.get("history_next"):
                    removed = history[-1]["issue_version"]
            keep = [
                first
                for first in known
                if ticket_of.walk_id(key, site, outcome, first) in links
            ]
            if not keep:
                keep = [first for first, (_, at) in known.items() if at >= removed]
        if len(keep) > 1:
            raise Stop(
                f"More than one walk link for {key}:{outcome}. Check the ticket before publishing."
            )
        if keep:
            one["pin_version"] = keep[0]


class _Requested(NamedTuple):
    outcomes: dict[str, set[str]]
    builds: list[tuple[str, str]]
    workspaces: set[str]


def _local_proof(call: Call, walk: Walk) -> _Requested:
    """Check the project, commits and page text before reading the live walk."""
    if not call.shows and not call.ran:
        return _Requested({}, [], set())
    repos = [repo for repo, _ in where.repositories(call.workspace)]
    ran = _builds(call, walk, repos)
    asked: dict[str, set[str]] = {}
    workspaces: set[str] = set()
    if call.shows:
        projects: dict[Path, str] = {}
        for p in {call.workspace, *repos}:
            with work.open_db(call.config, p) as db:
                query = "SELECT key, value FROM meta WHERE key IN ('project_key','colophon_workspace_id')"
                # harness: allow-loop-io one settings store per repository, independent of the number of outcomes
                settings: dict[str, str] = dict(db.execute(query)) if db else {}
            if bound := settings.get("colophon_workspace_id"):
                workspaces.add(bound)
            projects[p] = colophon_tickets.discover_project(
                p, saved=settings.get("project_key", "")
            )[0]
        for value in call.shows:
            key, _, prefix = value.partition(":")
            asked.setdefault(key, set()).add(prefix.lower())
        configured = {projects[p] or projects[call.workspace] for p in repos}
        if projects[call.workspace]:
            configured.add(projects[call.workspace])
        if len(configured) != 1 or any(
            key.partition("-")[0] not in configured for key in asked
        ):
            raise Stop(
                'Name a ticket of the project of this folder, or write `[work] project = "KEY"` into its .harness.toml.'
            )
    return _Requested(asked, ran, workspaces)


def _proof(call: Call, request: _Requested, workspace: str, say: Callable[[str], None], site: str, unchanged: str) -> Row:  # fmt: skip
    if not request.outcomes and not request.builds:
        return {}
    shows: list[Row] = []
    if asked := request.outcomes:
        thread = os.environ.get("T3CODE_THREAD_ID", "")
        own = ticket_of.of(call.config.state, thread).ticket if thread else ""
        if own and own not in asked:
            say(f"This thread works on {own}. Only the named tickets get the walk.")
        prior = receipts.walk_pins(call.config, call.workspace, call.subject, workspace, site, unchanged) if site else {}  # fmt: skip
        for key, prefixes in asked.items():
            page, items = _ticket_rows(key, workspace)
            version = page["issue_version"]
            ids = sorted(items)
            chosen: set[str] = set()
            for prefix in sorted(prefixes):
                start = bisect_left(ids, prefix)
                matches = [i for i in ids[start : start + 2] if i.startswith(prefix)]
                if len(matches) != 1 or items[matches[0]].get("origin"):
                    choices = [f"{i}  {it['title']}" for i, it in items.items() if not it.get("origin")]  # fmt: skip
                    available = (
                        "\n".join(choices) or "There are no outcomes of its own."
                    )
                    raise Stop(
                        f"--shows {key}:{prefix} needs at least eight letters of exactly one current outcome of {key}.\n{available}"
                    )
                chosen.add(matches[0])
            # Read the links at this revision before looking at another ticket.
            selected = [
                dict(
                    ticket=key,
                    version=version,
                    outcome=i,
                    words=neighbours_list.digest(items[i]["title"]),
                )
                for i in sorted(chosen)
            ]
            _reuse_pins(workspace, site, prior, selected)
            for one in selected:
                outcome = one["outcome"]
                say(
                    f"Shows {key} at version {version}, {outcome} — {items[outcome]['title']}"
                )
            shows.extend(selected)
    return {"shows": shows, "ran": request.builds}


class Live(NamedTuple):
    """The live version against the folder. Nothing in the three lists means proven."""

    version: str
    added: list[str]
    changed: list[str]
    removed: list[str]


class Service:
    """The calls this command needs. Each is a GET, so none of them can change or delete anything."""

    def __init__(self, config: paths.HarnessPaths, stopping: Stopping, *, signed_out: bool = False) -> None:  # fmt: skip
        """Signed out it only sees what anybody sees, and needs no key."""
        self.stopping = stopping
        self._origin = colophon_tickets.service_address()
        self.key = "" if signed_out else _key(config)
        self.workspace, self.date = "", ""
        self._over = threading.Event()

    def pause(self, seconds: float) -> None:
        self.stopping.wait_for(partial(self._over.wait, seconds))

    def _go_on(self) -> None:
        """End here once nobody waits for this any more. A part of an answer says nothing about the whole."""
        if self._over.is_set() or self.stopping.asked:
            raise KeyboardInterrupt

    def get[T](
        self, url: str, use: Callable[[http.client.HTTPResponse], T], key: str = ""
    ) -> T:
        """GET one address, and never follow a redirect: the key goes nowhere but where it is sent. Colophon takes 120 requests
        a minute from one key, and says how long to wait then."""
        parts = urlsplit(url)
        connect = http.client.HTTPSConnection
        if parts.scheme != "https":
            if not url.startswith("http://127.0.0.1:"):
                raise Stop("Colophon's address is not https.")
            connect = http.client.HTTPConnection
        waits, busy = [1, 3, 9, 27], [60] * 30
        headers = {"Cache-Control": "no-cache"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
            if self.workspace:
                headers["Colophon-Workspace-Id"] = self.workspace

        def once() -> tuple[T] | list[int]:
            """What ``use`` made of the answer, or how long to wait before each further try. A line that broke is only spoken of
            when trying again does not help."""
            line = connect(parts.hostname or "", parts.port, timeout=60)
            try:
                line.request("GET", url.partition(parts.netloc)[2], headers=headers)
                with line.getresponse() as answer:
                    if answer.status == 429:
                        asked = answer.getheader("Retry-After") or ""
                        if busy and asked.isdigit():
                            busy[0] = min(int(asked), 60)
                        return busy
                    if key and answer.status in (401, 403):
                        raise Stop(
                            f"Colophon answers {answer.status} to the key. Does it still hold? {NEW_KEY}"
                        )
                    return waits if answer.status >= 500 else (use(answer),)
            except OSError, http.client.HTTPException:
                return waits
            finally:
                line.close()

        while True:
            self._go_on()
            got = self.stopping.wait_for(once)
            if isinstance(got, tuple):
                return got[0]
            if not got:
                raise Stop("Colophon does not answer.")
            self.pause(got.pop(0))

    def json(self, path: str) -> dict[str, Any]:
        """The answer, or nothing when there is no such thing."""

        def read(answer: http.client.HTTPResponse) -> dict[str, Any]:
            if answer.status == 404:
                return {}
            if answer.status != 200:
                raise Stop(f"Colophon answers {answer.status} to {path}.")
            self.date = answer.getheader("Date", "")
            return json.loads(answer.read())

        return self.get(f"{self._origin}/api/v1/{path}", read, self.key)

    def understood(
        self, done: subprocess.CompletedProcess[str], rules: leak.Ruleset
    ) -> tuple[str, bool]:
        """What the program said, and whether that is a clear no: nothing was kept."""
        answer = done.stderr or done.stdout
        said = colophon_tickets.ticket_reason(answer, rules, hide=(self.key,))
        errors = re.findall(r"^error: (.+)", done.stderr, re.M)
        return said, bool(done.returncode and errors and not _UNSURE.match(errors[-1]))

    def text(self, path: str) -> str:
        return self.get(
            f"{self._origin}/api/v1/{path}",
            lambda answer: answer.read().decode() if answer.status == 200 else "",
            self.key,
        )

    def site(self, subject: str) -> dict[str, Any] | None:
        """The site at this address, with its versions, the newest first."""
        cursor = ""
        while True:
            page = self.json(f"sites?limit=200{cursor}")
            for site in page["sites"]:
                if site["slug"] == subject:
                    return self.json(f"sites/{site['id']}") or None
            if not page["next_cursor"]:
                return None
            cursor = f"&cursor={quote(page['next_cursor'], safe='')}"

    def came_back(
        self,
        answer: http.client.HTTPResponse,
        name: str,
        sent: tuple[int, str],
        site_id: str,
        *,
        at_the_door: bool = False,
    ) -> bool:
        """Whether this answer holds the file as it was sent. Only a page is ever held in memory."""
        if answer.status != 200:
            return False
        is_page = media.suffix(name) == "html"
        digest, size, page = hashlib.sha256(), 0, bytearray()
        while piece := answer.read(MIB):
            self._go_on()
            digest.update(piece)
            size += len(piece)
            page += piece if is_page else b""
        if size != int(answer.getheader("Content-Length") or size):
            raise http.client.IncompleteRead(b"")
        if is_page:
            theirs = bytes(page)
            if at_the_door:
                theirs = _CLOUDFLARE.sub(b"", theirs, count=1)
            theirs = page_as_sent(theirs, site_id)
            digest, size = hashlib.sha256(theirs), len(theirs)
        return (size, digest.hexdigest()) == tuple(sent)

    def read(self, path: str, name: str, sent: tuple[int, str], site_id: str) -> bool:
        """Read one file back through Colophon, whoever may open it."""
        return self.get(
            f"{self._origin}/api/v1/{path}",
            lambda answer: self.came_back(answer, name, sent, site_id),
            self.key,
        )

    def door(
        self, url: str, name: str, sent: tuple[int, str], site_id: str, everyone: bool
    ) -> None:
        """Open one address signed out, and stop at anything that should not be seen there. The address is one that nobody asked
        for before, so no cache answers with an older one."""
        once = f"{url}?once={secrets.token_hex(6)}"
        home = urlsplit(url).netloc

        def wrong(answer: http.client.HTTPResponse) -> str:
            got = f"answers {answer.status}"
            if not everyone:
                gate = urlsplit(answer.getheader("Location", ""))
                away = gate.netloc not in ("", home)
                shut = away and gate.path == "/gate" and not answer.read(1)
                if answer.status == 302 and shut:
                    return ""
                return f"{got} and does not ask to sign in"
            if answer.status != 200:
                return got
            if "noindex" not in answer.getheader("X-Robots-Tag", ""):
                return "does not keep search engines away"
            is_ours = self.came_back(answer, name, sent, site_id, at_the_door=True)
            return "" if is_ours else "is not the file that was sent"

        if seen := self.get(once, wrong):
            raise Stop(f"Signed out, {name} {seen}. Have this address checked now.")

    def leads_to(self, url: str) -> str:
        """Where an address of an open walk sends whoever opens it."""
        once = f"?once={secrets.token_hex(6)}"
        return self.get(
            url + once,
            lambda answer: (
                answer.getheader("Location", "").removesuffix(once)
                if answer.status == 302
                else ""
            ),
        )

    def live(self, site: Mapping[str, Any], sent: Files) -> Live:
        """Read the live version back and compare every file, four at a time."""
        site_id = site["id"]

        def sizes() -> tuple[str, dict[str, int]]:
            found = self.json(f"sites/{site_id}/files")
            listed = {one["path"]: one["size"] for one in found.get("files", ())}
            return found.get("version_id", ""), listed

        def same(name: str) -> bool:
            if media.suffix(name) != "html" and there[name] != sent[name][0]:
                return False
            path = f"sites/{site_id}/files/{name}"
            return self.read(path, name, sent[name], site_id)

        def all_of_them() -> list[bool]:
            """No request goes on after a run that was stopped."""
            with ThreadPoolExecutor(4) as pool:
                try:
                    return list(pool.map(same, both))
                except BaseException:
                    self._over.set()
                    raise

        version, there = sizes()
        both = [name for name in sent if name in there]
        good = self.stopping.wait_for(all_of_them)
        if {version, sizes()[0]} != {site["live_version_id"]}:
            raise Stop("Somebody else published here in the meantime.")
        return Live(
            version,
            [name for name in sent if name not in there],
            [name for name, well in zip(both, good, strict=True) if not well],
            [name for name in there if name not in sent],
        )


# A full disk, a file that went away, or an answer of Colophon in a new form, beside our own.
_FAULTS: Final = (
    *(Stop, HarnessError, KeyboardInterrupt),
    *(OSError, sqlite3.Error, LookupError, TypeError, ValueError),
)


def _reason(error: BaseException) -> tuple[str, ...]:
    """What ended a run, in words for a person."""
    if isinstance(error, Stop):
        return error.lines
    if isinstance(error, KeyboardInterrupt):
        return ("It was stopped.",)
    if isinstance(error, HarnessError):
        busy = error.code == "state_lock_busy"
        return ("Another run of this walk is going on." if busy else render(error),)
    return (f"Something here or at Colophon is not as expected: {render(error)}",)


def due(
    config: paths.HarnessPaths,
    workspace: Path,
    say: Callable[[str], None],
    stopping: Stopping,
) -> dict[str, Any]:
    """Name every version and recording of this project's walks that may go at Colophon. Only reads."""
    result: dict[str, Any] = {"state": "not_looked", "due": []}
    try:
        if runs := receipts.walks(config, workspace):
            service = Service(config, stopping)
            service.workspace = service.json("whoami")["tenant"]["id"]
            result["due"] = walk_due.look(service, runs)
        else:
            say("No walk was published from this project on this machine.")
        result["state"] = "looked"
        for line in walk_due.lines(result["due"]):
            say(line)
    except _FAULTS as error:
        result["lines"] = _reason(error)
        for line in result["lines"]:
            say(f"NOT LOOKED. {line}")
    return result


def publish(call: Call) -> dict[str, Any]:
    """Check, send, read back, try the door. The same call goes on wherever an earlier one was cut off. What a run has left that
    was killed goes first. Once the walk is proven, no later fault changes that."""
    subject, lines = call.subject, list[str]()
    result: dict[str, Any] = {"state": "not_sent", "subject": subject, "lines": lines}
    result |= {"deletable": [], "open_alone": []}

    def say(line: str) -> None:
        lines.append(line)
        call.say(line)

    area = call.config.state / "walks" / subject
    said: tuple[str, ...] = ()
    last: dict[str, Any] | None = None
    service: Service | None = None
    try:
        if wrong := _wrong_words(call):
            raise Stop(wrong)
        base = call.config.ensure_state_dir(area.parent)
        lock = files.exclusive_lock(base / f"{subject}.lock", timeout_s=0)
        with lock:
            last = receipts.latest_walk(call.config, call.workspace, subject)
            fs.owned_tree(area, root=base)
            try:
                call.config.ensure_state_dir(area)
                walk = take(
                    *(call.folder, area / "site", call.everyone),
                    recordings_apart=workspace_policy.recordings_in_bucket(
                        call.workspace
                    ),
                    look=call.stopping.look,
                )
                service = _run(call, walk, last, result, say)
                if result["state"] == "proven":
                    _note(call, result, say)
            finally:
                fs.owned_tree(area, root=base)
    except _FAULTS as error:
        said = _reason(error)
    if service and result["state"] == "proven":
        try:
            runs = receipts.walks(call.config, call.workspace)[subject]
            found = walk_due.look(service, {subject: runs})
            if found[0]["versions"] or found[0]["recordings"]:
                result["due"] = found
                for line in walk_due.lines(found):
                    say(line)
        except _FAULTS:
            say("Older versions were not looked at. Later: harness ui publish --due")
    if said and result["state"] == "proven":
        say(
            f"The private copy of this walk stays in {area}. {said[0]}. harness gc names it."
        )
    elif said:
        sent = result["state"] == "not_finished"
        for line in said[:20]:
            say(f"{'NOT FINISHED' if sent else 'NOT SENT'}. {line}")
        if said[20:]:
            say(f"And {len(said) - 20} more like these.")
        if sent:
            whom = "anyone with the link" if call.everyone else "the workspace"
            say(
                f"It may be at Colophon already, or still arrive. It was meant for {whom}."
            )
        elif last and last.get("state") != "proven" and last.get("files"):
            say(
                "An earlier run was not finished, so the walk can be at Colophon all the same."
            )
        for one in result["open_alone"]:
            say(f"Open already for anyone with its address, without a page: {one}.")
        if result["open_alone"]:
            say("The same command finishes it.")
        say("Delete nothing here. After a cut or a fault, run the same command again.")
    return result


def _note(call: Call, result: dict[str, Any], say: Callable[[str], None]) -> None:
    """A missing thread or a failed handoff cannot undo a proven walk."""
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    shows = result.get("shows", [])
    if not (thread or shows or result.get("ran")):
        return
    when = time.time()
    try:
        manual = ticket_of.published(
            call.config.state, thread, result["link"], when, result
        )
        if manual:
            say(
                "No thread is known for "
                + ", ".join(sorted(manual))
                + ". Pin the page by hand."
            )
    except HarnessError, OSError, sqlite3.Error, ValueError:
        say(
            "The ticket handoff failed. Run the same command again or pin the page by hand."
        )
        manual = {s["ticket"] for s in shows}
    for key in sorted({s["ticket"] for s in shows} - manual):
        say(
            f"The ticket writer will link the walk on {key}. Check for refused links with harness tickets show {key} on the writing machine."
        )
    for key in sorted(manual):
        v = next(s["version"] for s in shows if s["ticket"] == key)
        pins = [
            ticket_of.walk_pin(
                key,
                result["site_id"],
                result["version_id"],
                s["outcome"],
                v,
                when,
                s.get("pin_version", ""),
                published_at=result.get("published_at"),
            )
            for s in shows
            if s["ticket"] == key
        ]
        body = shlex.quote(json.dumps({"artifacts": pins}))
        say(
            f"printf '%s\\n' {body} | colophon context update {key} --workspace-id {shlex.quote(result['workspace'])} --if-version {v} --file -"
        )


def _screen(call: Call, walk: Walk, say: Callable[[str], None]) -> leak.Ruleset:
    """Stop at a secret or a private name in anything that can be read as text, and say what was not read. What a workspace
    allows among its members never counts for a page that anyone can open. There only the names of those whose data the pictures
    show may stand, and somebody said those out loud. One name lets that name through. A pattern of the list would let every
    other name of it through too."""
    scan = WorkspaceScan(call.config)
    listed = bool(scan.private.literals() or scan.private.regexes())
    if call.everyone and not listed:
        raise Stop(
            f"This machine has no list of private names ({call.config.leak_denylist}), and an open walk "
            "needs it. The owner keeps it: copy it from a machine that has it."
        )
    allows = not call.everyone and workspace_policy.allow_private_names(call.workspace)
    rules = scan.ruleset(call.workspace) if allows else leak.Ruleset.local(scan.private)
    told = {
        hit.pattern_id
        for hit in leak.scan_text(rules, call.whose).hits
        if hit.is_denylist
    }
    named = told & {f"denylist:L{line}" for line, _ in scan.private.literals()}
    texts = [name for name in walk.files if media.suffix(name) in TEXTS]
    hits = list(leak.scan_tree(rules, walk.copy, paths=texts).hits)
    names = "\n".join([walk.title, *walk.files])
    parts = {"title and names": names, "The subject": call.subject, **walk.words}
    for name, text in parts.items():
        hits += leak.scan_text(rules, text, path=name).hits
    whole = {(hit.path + ONE_LINE, hit.pattern_id) for hit in hits}
    found: set[str] = set()
    for hit in hits:
        what = f"a secret or a private name ({hit.pattern_id})."
        if hit.pattern_id in told - named:
            line = hit.pattern_id.partition(":")[2]
            what += f" {line} is a pattern. --pictures-show-data-of allows plain names only."
        if hit.pattern_id in named or (hit.path, hit.pattern_id) in whole:
            continue
        if hit.path == "The subject":
            what = f"The subject holds {what} It is part of the address, which anybody sees who gets the link."
        elif hit.path.endswith(ONE_LINE):
            what = f"{hit.path}: {what}"
        else:
            what = f"{hit.path} line {hit.line}: {what}"
        found.add(what)
    if found:
        raise Stop(*sorted(found))
    size = sum(size for size, _ in walk.files.values())
    amount = f"Checked: {len(walk.files)} files, {size / 1e6:.1f} MB."
    if allows or not listed:
        why = "this workspace allows them" if allows else "this machine has no list"
        say(f"{amount} No secret in the text.")
        say(f"Private names: not checked, {why}.")
    else:
        say(f"{amount} No secret or private name in the text.")
    if any(hit.pattern_id in named for hit in hits):
        say("Private names: only those that --pictures-show-data-of says.")
    say(
        "Not checked: what pictures and recordings show, what is said in them, and what a recording's "
        "file says about itself. Only a person can see and hear that."
    )
    return rules


def _is_ours(
    service: Service, last: Mapping[str, Any], site: Mapping[str, Any]
) -> bool:
    """Whether this project published the site: by its id, or by the content of a send that was cut off. An upload that was cut
    off can still arrive beside the next one. Then there are several versions, and Colophon says of each what it changed against
    the one before: nothing."""
    if last["site_id"]:
        return last["site_id"] == site["id"]
    changes = [one["changes"] for one in site["versions"][:-1]]
    if any(one["added"] or one["removed"] or one["changed"] for one in changes):
        return False
    if not site["live_version_id"]:
        return False
    return not any(service.live(site, last["files"])[1:])


def _our_site(
    call: Call,
    service: Service,
    place: Mapping[str, Any],
    access: str,
    last: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """The site at this address if there is one, or a stop when this walk may not become a version of it."""
    if last and last["workspace"] != place["id"]:
        raise Stop(
            f"The last version of this walk is in another workspace than {place['subdomain']}, "
            "the one of the key. Has the key been changed?"
        )
    site = service.site(call.subject)
    if site is None:
        return None
    newest = site["versions"][0] if site["versions"] else {"status": "none"}
    if last is None or not _is_ours(service, last, site):
        way = "Take another subject."
        if last and newest["status"] in ("held", "draft"):
            way = "If that is your own first send, somebody has to let it through at Colophon first."
        raise Stop(
            f"This address exists, and nothing shows that this project published it: {site['name']}, "
            f"{site['visibility']}, {len(site['versions'])} versions, the newest {newest['status']}. {way}"
        )
    if site["visibility"] != access:
        raise Stop(
            f"This address is {site['visibility']} and stays so, with all its earlier versions. "
            f"This walk would be {access}: give it a subject of its own."
        )
    return site


def _try_doors(
    service: Service,
    site: Mapping[str, Any],
    pages: Files,
    recordings: Recordings,
    everyone: bool,
) -> list[str]:
    """Open the page, a picture and a recording signed out. Returns what was tried. Those in the bucket were tried at their own
    addresses. Here it is the way to them."""
    tried = ["index.html"]
    for kinds in (PICTURES, RECORDINGS):
        tried += [name for name in pages if media.suffix(name) in kinds][:1]
    for name in tried:
        url = f"{site['url']}{'' if name == 'index.html' else name}"
        service.door(url, name, pages[name], site["id"], everyone)
    home: str = site["url"]
    for name, file in recordings.known.items():
        url: str = file["url"]
        if urlsplit(url).netloc != urlsplit(home).netloc:
            raise Stop(
                f"{name} is at another host than its walk. Whoever signs in for the walk could not play it."
            )
        if everyone and service.leads_to(f"{home}{name}") != url:
            raise Stop(
                f"Signed out, {name} of this walk does not lead to its recording."
            )
    return [*tried, *recordings.known]


def _together(now: Live, recordings: tuple[list[str], list[str], list[str]]) -> Live:
    """What changes in the page and in its recordings. One that goes another way than before is a change."""
    added, changed, removed = (
        {*one, *other} - {LINES} for one, other in zip(now[1:], recordings, strict=True)
    )
    moved = added & removed
    lists = (added - moved, changed | moved, removed - moved)
    return Live(now.version, *(sorted(one) for one in lists))


def _run(
    call: Call,
    walk: Walk,
    last: Mapping[str, Any] | None,
    result: dict[str, Any],
    say: Callable[[str], None],
) -> Service:
    rules = _screen(call, walk, say)
    request = _local_proof(call, walk)
    service = Service(call.config, call.stopping)
    place = service.json("whoami")["tenant"]
    service.workspace = place["id"]
    if request.workspaces and request.workspaces != {service.workspace}:
        raise Stop("The tickets of this program belong to another Colophon workspace.")
    access = "unlisted" if call.everyone else "private"
    site = _our_site(call, service, place, access, last)
    recordings = Recordings(
        *(service, call.subject, access, walk, rules),
        in_bucket=workspace_policy.recordings_in_bucket(call.workspace),
        wait=call.say,
    )
    pages = {
        name: file for name, file in walk.files.items() if name not in recordings.sent
    }
    if site and last:
        sent = {name: tuple(file) for name, file in last["files"].items()}
        sent.pop(LINES, None)
        numbers = {one["id"] for one in last.get("recordings", {}).values()}
        is_same = sent == pages and numbers == set(recordings.numbers.values())
        _stop_if_held(site, is_changed=not is_same)
    now, there = Live("", list(pages), [], []), dict[str, str]()
    if site and site["live_version_id"]:
        now = service.live(site, pages)
        if LINES in now.removed:
            there = read_lines(service.text(f"sites/{site['id']}/files/{LINES}"))
    now = _together(now, recordings.against(there))
    # Comparing recordings can take minutes. Read the ticket only afterwards, before sending anything.
    counts = [len(now.added), len(now.changed), len(now.removed)]
    unchanged = "" if any(counts) else now.version
    proof = _proof(
        call, request, service.workspace, say, site["id"] if site else "", unchanged
    )
    where = "into your bucket" if recordings.sent else "to Colophon, with the page"
    has_some = any(media.suffix(name) in RECORDINGS for name in walk.files)
    say(
        f"Goes to: {place['subdomain']}, {site['url'] if site else call.subject + ' (new)'}"
        + (f". Recordings: {where}." if has_some else "")
    )
    say(
        "  unlisted: anyone with the link can open it, and every earlier version too. "
        "A picture that went out once cannot be taken back singly."
        if call.everyone
        else "  private: only members of the workspace can open it."
    )
    if call.everyone:
        say(
            f"  The pictures and recordings show data of: {call.whose}. "
            f"Every one looked at by: {call.who}."
        )
    if site and unchanged:
        previous = receipts.walk_builds(call.config, call.workspace, call.subject, service.workspace, site["id"], unchanged)  # fmt: skip
        if previous:
            proof["ran"] = sorted(previous.union(proof.get("ran", ())))
    if proof:
        for _, oid in proof["ran"]:
            say(f"Ran {oid}.")
        if not proof["ran"]:
            say("Which build ran is unknown.")
        elif call.everyone:
            say("Anyone with the link can read the build on this page.")
    old = (
        f" against version {number(site, now.version)}" if site and now.version else ""
    )
    say("Changes{}: {} added, {} changed, {} removed".format(old, *counts))
    # Of a walk that is new here, every file is an added one. That needs no list.
    for mark, some in (("+", now.added), ("~", now.changed), ("-", now.removed)):
        for name in some if now.version else ():
            say(f"  {mark} {name}")
    if call.check:
        result |= proof
        result["state"] = "checked"
        say("Nothing was sent. This was only the check.")
        return service

    record: dict[str, Any] = {"state": "sending", "workspace": place["id"]}
    record |= {"files": pages, "site_id": site["id"] if site else ""}
    record |= {"pictures_show_data_of": call.whose, "looked_at_by": call.who}
    record |= recordings.record(last)
    save = partial(receipts.save_walk, call.config, call.workspace, call.subject)
    row = save(record)
    done, before = "Already there", site
    # First every recording, whole and open to nobody else than its walk. Then the page that shows them.
    with recordings.open_alone(there, result["open_alone"]):
        try:
            if recordings.missing:
                result["state"] = "not_finished"
            recordings.send()
            recordings.prove()
            if site is None or any(now[1:]):
                done = "Sent"
                result["state"] = "not_finished"
                if recordings.sent:
                    pages[LINES] = recordings.write(walk.copy)
                save(record | recordings.record(last), row=row)
                site = _send(call, service, before, walk, rules)
        except Refused:
            if recordings.arrived:
                # Kept for whoever cleans up. Without files it can never claim an address.
                save(record | recordings.record(last) | {"files": {}}, row=row)
            else:
                result["state"] = "not_sent"
                receipts.forget_walk(call.config, call.workspace, row)
            raise
        record |= recordings.record(last)
        if done == "Sent":
            # An address that somebody made meanwhile is recognised next time only by what is in it.
            is_same = (
                site["id"] == before["id"] if before else len(site["versions"]) == 1
            )
            record["site_id"] = site["id"] if is_same else ""
            save(record, row=row)
            if not is_same:
                raise Stop(
                    "Somebody made this address anew while the walk was sent. The walk may now be a version "
                    "of a page of theirs. Have this address checked now."
                )
            if site["visibility"] != access:
                raise Stop(
                    f"This address is {site['visibility']} now, and this walk is {access}. Either this "
                    "workspace limits who its pages can be shared with, or somebody changed the address "
                    "meanwhile. Have this address checked now."
                )
            _stop_if_held(site)
    if done == "Sent":
        now = service.live(site, pages)
        if lost := [*now.added, *now.changed, *now.removed]:
            raise Stop("Not the same as here: " + ", ".join(lost[:20]))
    result["state"] = "not_finished"
    sent_as = number(site, now.version)
    created = site["versions"][-sent_as].get("created_at")
    try:
        published_at = colophon_tickets.ticket_time(created)
        date = day(created)
    except TypeError, ValueError, OverflowError, OSError:
        published_at, date = None, "publication time unknown"
    say(f"{done}: version {sent_as}, {date}.")
    say(
        f"Read back: {len(walk.files)} of {len(walk.files)} files are there, unchanged."
    )
    tried = _try_doors(service, site, pages, recordings, call.everyone)
    # Looked at once more: somebody can open, end or change an address while its files are read.
    before = site
    site = service.json(f"sites/{site['id']}")
    if (
        site.get("visibility") != access
        or site["live_version_id"] != now.version
        or not now.version
        or site["id"] != before["id"]
        or site["url"] != before["url"]
    ):
        raise Stop(
            f"This address was changed in the meantime. It is {site.get('visibility', 'deleted')}, and "
            f"this walk is {access}. Have this address checked now."
        )
    ended = [day for day in (site["expires_at"], recordings.ends()) if day]
    say(f"Signed out: {', '.join(tried)} {'open' if call.everyone else 'refused'}.")
    free = [] if ended else _still_same(call.folder, walk.files)
    link = f"Link: {site['url']}"
    told = [link]
    if ended:
        told.append(
            f"May be deleted here: nothing, the address ends {day(min(ended))}."
        )
    else:
        told.append(f"May be deleted here: {len(free)} of {len(walk.files)} files")
        told += [f"  {path}" for path in free]
        if recordings.sent and any(media.suffix(one) in RECORDINGS for one in free):
            told.append(
                "The only copy of these recordings is then the one in your bucket. After Disconnect at Colophon "
                "no walk plays them again."
            )
    told.append(
        f"Nothing was deleted. Record: harness ui status --receipt walk-{call.subject}"
    )
    # Kept before it is said. The list of files is not kept: it is true now, and not when it is read again.
    proven = f"Proven on {day(datetime.now().astimezone().isoformat())}."
    again = (
        "For a fresh list of files you may delete, run harness ui publish again without --shows or --ran. "
        "Repeating --shows can move a pin."
    )
    if call.shows:
        told.append(again)
    lines = [*result["lines"], link, f"{proven} {again}"]
    for one in proof.get("shows", []):
        one.setdefault("pin_version", now.version)
    report = {
        "state": "proven",
        "workspace": record["workspace"],
        "link": site["url"],
        "site_id": record["site_id"],
        "version": sent_as,
        "version_id": now.version,
        "published_at": published_at,
    } | proof
    save(record | report | {"lines": lines}, row=row)
    for line in told:
        say(line)
    result |= {"deletable": free} | report
    return service


def _stop_if_held(site: Mapping[str, Any], is_changed: bool = False) -> None:
    """Stop where the newest version is not live and sending the same again would only add another."""
    versions = site["versions"]
    status = versions[0]["status"] if versions else ""
    live = site["live_version_id"]
    lives = f"Live is {f'version {number(site, live)}' if live else 'nothing'}."
    if status in ("held", "draft"):
        raise Stop(
            f"Colophon holds version {len(versions)} back ({status}). {lives} Somebody has to let it through "
            "at Colophon first. Sending it again does not help."
        )
    if status == "failed" and not is_changed:
        raise Stop(
            f"Colophon has rejected version {len(versions)} for good. {lives} Only a changed walk can go out."
        )


def _send(
    call: Call,
    service: Service,
    site: dict[str, Any] | None,
    walk: Walk,
    rules: leak.Ruleset,
) -> dict[str, Any]:
    """One publish, then the site as it really is, whatever the program answered. A private walk always names its access: were
    the site deleted since we looked, Colophon would make a new one that anyone with the link can open. An open one never does.
    A new site is open without that, and a page that the team made at this address meanwhile must not be opened."""
    before = site["versions"][0]["id"] if site and site["versions"] else None
    access = "" if call.everyone else "private"
    try:
        done = colophon_tickets.publish_folder(
            walk.copy,
            call.subject,
            name=site["name"] if site else walk.title or call.subject,
            visibility=access,
            key=service.key,
            stopping=call.stopping,
            timeout=300 + sum(size for size, _ in walk.files.values()) // 1_000_000,
        )
        said, refused = service.understood(done, rules)
        said = f"Colophon said: {said}"
    except HarnessError as error:
        said = f"The program colophon failed: {render(error)}"
        refused = error.code != "colophon_timeout"
    after = service.site(call.subject)
    if after and after["versions"] and after["versions"][0]["id"] != before:
        return after
    if refused:
        raise Refused(said)
    raise Stop(f"{said}. Colophon does not have the walk so far.")


def _still_same(folder: Path, sent: Files) -> list[str]:
    """The files here that are still exactly what was read back, with no link anywhere on the way. What is gone or closed to us
    is not ours to call deletable."""
    same: list[str] = []
    top = folder.resolve()
    for name, (_, digest) in sent.items():
        try:
            if (top / name).resolve() != top / name:
                continue
            with open(top / name, "rb", opener=regular_reader) as file:
                if hashlib.file_digest(file, "sha256").hexdigest() == digest:
                    same.append(str(folder.absolute() / name))
        except OSError:
            continue
    return same
