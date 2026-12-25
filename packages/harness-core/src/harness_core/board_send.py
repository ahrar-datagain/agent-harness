"""The board on Colophon: look first, send, read it back.

One machine publishes, the one whose settings have the address. Before each send it looks: the workspace is the one in the
settings, the page is private, and the version that is live is the one that this machine sent last. If any of that isn't so,
nothing goes out and the lead is told. It never opens a page to more people, never rolls back and never deletes anything.

Between that look and the moment the new version is live lies about a second. Colophon can't be told which version a publish is
to replace, so whoever publishes in that second is replaced. That is noticed right after, and said. Their version stays there."""

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    board,
    board_page,
    colophon_tickets,
    desk,
    files,
    fs,
    leak,
    paths,
    threads,
    walks,
)
from harness_core.board import Board, Settings
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.stopping import Stopping
from harness_core.walk_due import number
from harness_core.walk_folder import Refused, Stop

LEAST_S: Final = 600
"""So often at most a version goes out by itself, and only if something has changed."""
ALIVE_S: Final = 2 * 3600
"""After so long one goes out all the same, as a sign of life."""
LONGEST_S: Final = 3600
"""So long at most until the next try, and so long nobody is told of what may pass by itself."""
_SLACK_S: Final = 60
_LIMIT_S: Final = 120
WHOLE_S: Final = 240
"""So long a run may take. Colophon can make it wait, and it has to be over before a quiet time that is `AHEAD_S` away."""
PRIVATE: Final = "private"


class Held(Stop):
    """Nothing goes out until a person has looked."""


@dataclass
class Call:
    """`due` is a run that nobody has asked for: it sends only what is new and only when it is time. `replaces` is the number of
    the live version, from somebody who knows that the board may take its place."""

    config: paths.HarnessPaths
    chosen: Settings
    now: float
    due: bool = False
    replaces: int = 0
    stopping: Stopping = field(default_factory=Stopping)


def _area(config: paths.HarnessPaths) -> Path:
    return config.state / "board"


def _record(call: Call) -> Path:
    return board.note(call.config, call.chosen)


def last(config: paths.HarnessPaths, chosen: Settings) -> Row:
    """What is noted of this page. One that can't be read isn't taken for none."""
    at = board.note(config, chosen)
    try:
        return cast(Row, files.read_state(at))
    except (HarnessError, OSError) as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        raise desk.No("board_note_lost", f"{at} can't be read ({name}), so nobody knows whose the live version is, and nothing goes out. Move it away, and then say once which version may be replaced: `harness desk board publish --replaces VERSION`.") from None  # fmt: skip


def _save(call: Call, kept: Row) -> None:
    files.atomic_write(_record(call), json.dumps(kept).encode())


def _digest(sent: Mapping[str, bytes]) -> str:
    rows = sorted((name, hashlib.sha256(data).hexdigest()) for name, data in sent.items())  # fmt: skip
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


# ---- What may go there --------------------------------------------------------------------------------------------------


def screen(config: paths.HarnessPaths, found: Board) -> tuple[Board, dict[str, str], leak.Ruleset]:  # fmt: skip
    """The board without the pieces in whose words a private name or a key stands. They are counted like all that nobody has
    described, and the lead is told which rule each has met. So one sentence never holds up all others."""
    private = leak.Denylist.load_optional(config.leak_denylist)
    if private is None or not (private.literals() or private.regexes()):
        raise Held("This machine has no list of private names, so nobody can say what may not go out. Publish from the one that has it.")  # fmt: skip
    rules = leak.Ruleset.local(private)
    good, bad, words = list[board.Piece](), dict[str, str](), set[str]()
    for one in found.pieces:
        text = f"{one.name}\n{one.says}"
        if hits := leak.scan_text(rules, text, path=one.unit).hits:
            bad[one.unit] = hits[0].pattern_id
            words.add(one.says)
        else:
            good.append(one)
    names = [name for name in found.working if not leak.scan_text(rules, name).hits]
    # What is out keeps its words, but not these. The ones that its writer says instead count, however late they come.
    out: dict[str, list[Any]] = {}
    for one, (since, said, anew) in found.out.items():
        lost = [key for key, says in said.items() if says in words]
        kept = {key: says for key, says in said.items() if key not in lost}
        out[one] = [since, kept, sorted({*anew, *lost})]
    more = found.more + len(found.pieces) - len(good)
    return found._replace(pieces=good, more=more, working=names, out=out), bad, rules


def _clean(rules: leak.Ruleset, sent: Mapping[str, bytes]) -> None:
    """The finished page once more, as a whole: also what somebody has written there by hand."""
    for name, data in sent.items():
        text = f"{name}\n{data.decode(errors='replace')}"
        if hits := leak.scan_text(rules, text, path=name).hits:
            raise Held(f"{name} line {hits[0].line - 1} has a private name or a key in it ({hits[0].pattern_id}), so nothing goes out.")  # fmt: skip


# ---- Whose the live version is ------------------------------------------------------------------------------------------


def _may(call: Call, service: walks.Service, site: Row | None, kept: Row) -> None:
    """Whether the board may take the place of what is live. It ends here if nobody can say that."""
    at = call.chosen.address
    if site is None:
        if kept.get("site"):
            raise Held(f"The page {at} is no longer there. If a new one is to be made: remove {_record(call)}.")  # fmt: skip
        return
    if site["visibility"] != PRIVATE:
        raise Held(f"The page {at} is {site['visibility']} now, and the board only goes to a private one.")  # fmt: skip
    versions: list[Row] = site["versions"]
    live: str = site["live_version_id"] or ""
    if kept.get("site") == site["id"] and live and live == kept.get("version"):
        return
    sending: Row = kept.get("sending") or {}
    if live and sending and sending.get("before") != live:
        # The answer to the last send never came. What it has brought is known by its content.
        sent = {name: (size, digest) for name, (size, digest) in sending["files"].items()}  # fmt: skip
        if not any(service.live(site, sent)[1:]):
            _arrived(kept, site)
            return
    if versions and versions[0]["status"] == "held":
        raise Held(f"Colophon holds version {len(versions)} of {at} back until somebody approves it.")  # fmt: skip
    its = number(site, live) if live else len(versions)
    if not versions or call.replaces == its:
        return
    is_ = f"version {its}" if live else "nothing"
    raise Held(
        f"Live at {at} is {is_}, and this board didn't send it. Nothing was sent. If the board may take its place: "
        f"`harness desk board publish --replaces {its}`."
    )


def _arrived(kept: Row, site: Row) -> None:
    """What was sent is live. From now on that is the version whose place the board may take."""
    sending = kept.pop("sending")
    kept |= {"site": site["id"], "version": site["live_version_id"], "url": site["url"]}
    kept |= {"number": number(site, site["live_version_id"])}
    kept |= {"what": sending["what"], "sent": sending["at"]}


def _shut(service: walks.Service, kept: Row) -> None:
    """Open the page signed out. That has to be refused."""
    try:
        service.door(kept["url"], "index.html", (0, ""), kept["site"], everyone=False)
    except Stop as exc:
        # The next run sends it anew and tries the door again, or this would be forgotten.
        kept.pop("what", None)
        raise (Held if exc.lines[0].startswith("Signed out") else Stop)(*exc.lines) from None  # fmt: skip


def _send(call: Call, service: walks.Service, site: Row | None, kept: Row, sent: Mapping[str, bytes], what: str, rules: leak.Ruleset) -> None:  # fmt: skip
    """One publish, and then the page as it really is, whatever the program has answered."""
    at, area = call.chosen.address, _area(call.config)
    copy, before = area / "site", site["versions"][0]["id"] if site and site["versions"] else ""  # fmt: skip
    sizes = {name: (len(data), hashlib.sha256(data).hexdigest()) for name, data in sent.items()}  # fmt: skip
    kept["sending"] = {"files": sizes, "what": what, "at": call.now, "before": site["live_version_id"] if site else ""}  # fmt: skip
    _save(call, kept)
    fs.owned_tree(copy, root=area)
    try:
        for name, data in sent.items():
            files.ensure_private_dir((copy / name).parent, base=area)
            files.atomic_write(copy / name, data, durable=False)
        try:
            # Always with its access: if somebody deletes the page right now, Colophon would make one that is open.
            done = colophon_tickets.publish_folder(
                *(copy, at),
                name=site["name"] if site else call.chosen.title,
                visibility=PRIVATE,
                key=service.key,
                timeout=_LIMIT_S,
                stopping=call.stopping,
            )
            said, refused = service.understood(done, rules)
        except HarnessError as exc:
            said, refused = exc.code, exc.code != "colophon_timeout"
    finally:
        fs.owned_tree(copy, root=area)
    now = service.site(at)
    versions: list[Row] = now["versions"] if now else []
    if not now or not versions or versions[0]["id"] == before:
        if refused:
            kept.pop("sending")
            raise Refused(f"Colophon has refused it: {said}")
        raise Stop(f"Colophon doesn't have it so far: {said}")
    if now["visibility"] != PRIVATE:
        raise Held(f"The page {at} is {now['visibility']} since a moment ago. Have it closed now.")  # fmt: skip
    if versions[0]["status"] == "held":
        raise Held(f"Colophon holds version {len(versions)} of {at} back until somebody approves it.")  # fmt: skip
    if not now["live_version_id"] or any(service.live(now, sizes)[1:]):
        raise Held(f"What is live at {at} isn't what was just sent. Somebody else may have published at the same moment.")  # fmt: skip
    _arrived(kept, now)
    _shut(service, kept)
    others = [one["id"] for one in versions[1:]]
    if others and others[0] != before:
        # It is said for a day, whatever else there is to say.
        kept["lost"] = f"Somebody published at {at} in the same second, and the board has taken its place. Their version {len(others)} is still there.", call.now  # fmt: skip


# ---- One run ------------------------------------------------------------------------------------------------------------


def _run(call: Call, kept: Row) -> tuple[str, list[str]]:
    """What came of it, and what the lead has to know."""
    found = board.look(call.config, call.chosen, kept.get("out", {}), call.now)
    if found.blind:
        # The page stays as it is and says of when it is. What was noted stays as well.
        raise (Stop if found.passes else Held)("Nobody can say how all pieces stand, so nothing goes out.", *found.blind)  # fmt: skip
    found, bad, rules = screen(call.config, found)
    kept |= {
        "out": found.out,
        "asks": {"units": sorted({*found.asks, *bad}), "at": call.now},
    }
    sent = board_page.files(call.chosen, found)
    _clean(rules, sent)
    # The moment stands on every page, and whoever builds something says a new word every few minutes. Neither is a reason
    # for a new version.
    still = [one._replace(since=0.0) if one.state == board.BUILT else one for one in found.pieces]  # fmt: skip
    what = _digest(board_page.files(call.chosen, found._replace(at=0, pieces=still)))
    news = [f"The words for {unit} have a private name or a key in them ({rule}), so {unit} is only counted on the page. Its writer says it anew with `harness desk say --people`." for unit, rule in bad.items()]  # fmt: skip
    news += found.trouble

    def early() -> str:
        """Why nothing has to go out now, if that is so."""
        same = what == kept.get("what") and not kept.get("sending")
        wait = (ALIVE_S if same else LEAST_S) - _SLACK_S
        sends = not call.due or call.now - kept.get("sent", 0.0) >= wait
        return "" if sends else "same" if same else "soon"

    # If the last run has failed, only a look at Colophon can say that all is well again.
    if (state := early()) and not kept.get("failed"):
        return state, news + _lost(call, kept)
    service = walks.Service(call.config, call.stopping)
    place = service.json("whoami")["tenant"]
    if place["subdomain"] != call.chosen.workspace:
        raise Held(f"The key belongs to the workspace {threads.one_line(place['subdomain'], 60)}, and the board goes to {call.chosen.workspace}.")  # fmt: skip
    service.workspace = place["id"]
    site = service.site(call.chosen.address)
    _may(call, service, site, kept)
    if state := early():
        # Also if it is the last send that has arrived after all.
        _shut(service, kept)
    else:
        _send(call, service, site, kept, sent, what, rules)
    return state or "sent", news + _lost(call, kept)


def _lost(call: Call, kept: Row) -> list[str]:
    """Whose version the board has replaced in the last day."""
    text, at = kept.get("lost", ("", 0.0))
    return [text] if text and call.now - at < board.SHOWN_S else []


_FAULTS: Final = (HarnessError, OSError, sqlite3.Error, LookupError, TypeError, ValueError, KeyboardInterrupt)  # fmt: skip


@contextmanager
def _in_time(stopping: Stopping) -> Generator[None]:
    """After `WHOLE_S` the run ends as if somebody had stopped it: where nothing is half done."""

    def over() -> None:
        stopping.asked = True

    clock = threading.Timer(WHOLE_S, over)
    clock.daemon = True
    clock.start()
    try:
        yield
    finally:
        clock.cancel()


_WELL: Final = "The page renews itself again."


def _why(exc: BaseException) -> str:
    if isinstance(exc, KeyboardInterrupt):
        return "It was stopped, or took longer than four minutes."
    if isinstance(exc, Stop):
        return " ".join(exc.lines)
    if isinstance(exc, desk.No):
        return exc.said
    name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    return f"Something here or at Colophon isn't as expected ({name})."


def _tell(call: Call, news: list[str]) -> None:
    """One line on the lead's desk, and once for each thing: what lies there already isn't said again. When all is well again,
    that is said too."""
    state, mine = call.config.state, (threads.machine(), board.SENDER)
    if not mine[0]:
        return
    with suppress(sqlite3.Error, OSError, HarnessError):
        there = [one.text for one in desk.world(state, mine[0]).lines if one.sender == mine]  # fmt: skip
        if not news and (not there or there[0] == _WELL):
            return
        text = threads.one_line(" ".join(news), desk.LETTERS) if news else _WELL
        if text not in there:
            desk.say(state, mine, call.chosen.lead, board.UNIT, call.now, text=text)
            desk.spread(state, call.now)


def publish(call: Call, say: Callable[[str], None] = print) -> Row:
    """One run. The same call goes on wherever an earlier one was cut off."""
    chosen, now = call.chosen, call.now
    try:
        times = board.quiet(chosen)
    except desk.No as exc:
        # Nobody knows whether it is quiet now, so nothing is touched, not even the lead's desk.
        say(exc.said)
        return {"ok": False, "state": "held", "why": exc.said}
    if until := board.is_quiet(board.silent(times), now):
        clock = board_page.moment(chosen, until)
        say(f"Quiet until {clock}. Nothing goes out before that.")
        return {"ok": True, "state": "quiet", "until": until}
    area = call.config.ensure_state_dir(_area(call.config))
    with files.exclusive_lock(area / f"{chosen.address}.lock", timeout_s=0):
        try:
            kept = last(call.config, chosen)
        except desk.No as exc:
            _tell(call, [exc.said])
            say(f"NOT SENT. {exc.said}")
            return {"ok": False, "state": "held", "why": exc.said}
        if call.due and now < kept.get("next", 0.0) - _SLACK_S:
            return {"ok": True, "state": "waits", "until": kept["next"]}
        try:
            with _in_time(call.stopping):
                state, news = _run(call, kept)
        except _FAULTS as exc:
            why, since = _why(exc), kept.get("failed") or now
            tries = kept.get("tries", 0) + 1
            wait = min(LEAST_S * 2 ** min(tries - 1, 6), LONGEST_S)
            kept |= {"failed": since, "tries": tries, "next": now + wait}
            # What needs a person is said at once. The rest may pass by itself.
            if isinstance(exc, (Held, desk.No)) or now - since >= LONGEST_S - _SLACK_S:
                _tell(call, [why])
            _save(call, kept)
            say(f"NOT SENT. {why}")
            return {"ok": False, "state": "held" if isinstance(exc, Held) else "failed", "why": why}  # fmt: skip
        for name in ("failed", "tries", "next"):
            kept.pop(name, None)
        _tell(call, news)
        _save(call, kept)
    said = {
        "sent": f"Sent, version {kept.get('number')}: {kept.get('url')}",
        "same": "Nothing has moved since the last version.",
        "soon": "Something has moved. It goes out ten minutes after the last version.",
    }
    say(said[state])
    for one in news:
        say(one)
    return {"ok": True, "state": state, "url": kept.get("url", ""), "version": kept.get("number", 0), "news": news}  # fmt: skip


def preview(config: paths.HarnessPaths, chosen: Settings, now: float) -> tuple[Board, Path, dict[str, str]]:  # fmt: skip
    """The page as it would go out, in a folder here. Colophon isn't asked for anything."""
    found = board.look(config, chosen, last(config, chosen).get("out", {}), now)
    found, bad, rules = screen(config, found)
    sent = board_page.files(chosen, found)
    _clean(rules, sent)
    area = config.ensure_state_dir(_area(config))
    copy = area / "preview"
    fs.owned_tree(copy, root=area)
    for name, data in sent.items():
        files.ensure_private_dir((copy / name).parent, base=area)
        files.atomic_write(copy / name, data, durable=False)
    return found, copy / "index.html", bad
