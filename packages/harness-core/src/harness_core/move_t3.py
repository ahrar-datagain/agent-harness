"""What the harness asks of T3's inner interface: move this thread, clear the notice of a move that failed, press Stop on a
thread that rests, let go of the messages that a Stop holds back, and take a message out of a queue without calling its task
cancelled. T3's own command has none of the five. It has the sixth, a message with which a thread begins anew, but needs 4 to 6
seconds for it. This way takes 2, and T3 waits only so long for a hook.

T3 promises nothing about this interface, so each use first asks the same of a thread that does not exist. Only the
answer we know shows that the request is still understood as we mean it. Anything else is `Changed`, and then a person
does it in T3. A card is never answered here, and no other request is ever sent.

The sign-in is T3's own for programs without a screen: two rights, ten minutes, and it is ended after each use.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import time
import urllib.request
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, cast
from urllib.parse import quote, urlsplit

from harness_core import paths
from harness_core.move_there import No, t3_program

START_S: Final = 900.0
_ANSWER_S: Final = 60.0
_READS_S: Final = 10.0
_LARGEST: Final = 1 << 26
_GUID: Final = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_NOBODY: Final = "harness:no-such-thread"

_ORDER: Final = "orchestration.dispatchCommand"
_LAUNCH: Final = "orchestration.launchThread"
_AGAIN: Final = "prepared-run.retry"
_NO_LAUNCH: Final = "OrchestrationV2ThreadLaunchError"
_BUSY: Final = "still running background agents or commands"

type Ask = Literal["threadHandoff.start", "threadHandoff.cancel", "orchestration.dispatchCommand", "orchestration.launchThread", "server.refreshProviders"]  # fmt: skip
type Order = Literal["thread.stop", "queue.resume", "queued-run.edit", "queued-run.cancel", "delegated_task.completion-delivery.dispose", "message.dispatch"]  # fmt: skip
type Give = Callable[[str, Mapping[str, object]], object]


class Changed(Exception):
    """T3 does not understand us as it did, or cannot be asked. Nothing has been moved. `why` is T3's own reason, if it gave one."""

    def __init__(self, said: str, why: str = "") -> None:
        super().__init__(said)
        self.why = why


class Busy(Changed):
    """T3 leaves a thread as it is, because something that it has started still runs in the background, as far as T3 knows."""


class Refused(Exception):
    """T3 understood and said no, in its own words."""


class Lost(Exception):
    """The line ended without an answer. Whether the thread goes, only T3's own state says."""


_COLOURS: Final = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_HEAD: Final = re.compile(
    r"(?:\[[\d:.]+\]\s*)?(?:ERRORS?|FATAL)\b\s*(?:\(#\d+\))?:?\s*"
)
"""How T3 begins an error. If it doesn't know a word, this stands on a line of its own, and the reason on the next one."""
_PLACE: Final = re.compile(r"at (?:.*:\d+:\d+\)?$|file://)")
"""A line that says where in T3's code something went wrong."""
_LONG: Final = re.compile(
    r"""(?<=[?&])[\w-]+=[^\s&]+
    | (?<![^\s/()"'`,;])(?!(?:t3@|v)?\d+\.\d+\.\d+-)(?=[^\s/]*\d)(?=[^\s/]*[A-Za-z])[^\s/()"'`,;]{32,}
    | (?<![\w+/=.~-])(?:(?!/)|(?=[\w/-]*[+=]))[\w+/=-]{32,}""",
    re.X,
)
"""What could be a sign-in, or the number of one: whatever an address hands over, and each long word. A version of T3 stays. A path
stays too, unless it has a letter that only a key has."""


def reason(said: str) -> str:
    """Why T3 said no, from its error output, for a line of ours. That goes to other machines and into threads, so whatever could be a
    sign-in stays here."""
    from harness_core import credential_text, threads

    text = _COLOURS.sub("", said)
    lines = [one for line in text.splitlines() if (one := line.strip()) and not _PLACE.match(one)]  # fmt: skip
    # A warning can stand in front of it.
    first = next((at for at, one in enumerate(lines) if _HEAD.match(one)), 0)
    said_ = [_HEAD.sub("", one, count=1) for one in lines[first:] + lines[:first]]
    if not (one := next(filter(None, said_), "")):
        return "it gave no reason"
    # As a whole, before it is cut: half a key would not look like one.
    if credential_text.find(text):
        return "what it said looks like a password, so it stays there"
    return threads.one_line(_LONG.sub("…", one), 200).rstrip(".")


def t3(*args: str, text: str | None = None, seconds: float = 60) -> str:
    """One of T3's own commands. Its output can hold a sign-in, so a failure shows only T3's reason, and none for a sign-in."""
    try:
        done = subprocess.run(
            [t3_program(), *args],
            input=text,
            stdin=subprocess.DEVNULL if text is None else None,
            capture_output=True,
            text=True,
            timeout=seconds,
        )
    except No as no:
        raise Changed(str(no)) from None
    except OSError, subprocess.SubprocessError:
        raise Changed(f"`t3 {args[0]}` does not answer") from None
    if done.returncode:
        if _BUSY in done.stdout + done.stderr:
            raise Busy(f"`t3 {' '.join(args[:2])}` would end something")
        why = "" if args[0] == "auth" else reason(done.stderr)
        raise Changed(f"`t3 {' '.join(args[:3])}` failed", why)
    return done.stdout


def _origin() -> tuple[str, int]:
    place = paths.t3_home() / "userdata/server-runtime.json"
    try:
        origin = urlsplit(str(json.loads(place.read_text())["origin"]))
        host, port = origin.hostname, origin.port
    except OSError, ValueError, LookupError, TypeError:
        raise Changed("T3 does not say where it can be reached") from None
    # Our sign-in goes to this machine only.
    if origin.scheme != "http" or host not in ("127.0.0.1", "localhost") or not port:
        raise Changed("T3 names an address that is not on this machine")
    return host, port


class _Line:
    """Messages of text over one WebSocket (RFC 6455), as much of it as we need."""

    def __init__(self, host: str, port: int, path: str) -> None:
        self.socket = socket.create_connection((host, port), timeout=_ANSWER_S)
        self.rest, self.until = b"", time.monotonic() + _ANSWER_S
        key = base64.b64encode(os.urandom(16)).decode()
        head = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.socket.sendall(head.encode())
        while b"\r\n\r\n" not in self.rest:
            self._more()
        top, _, self.rest = self.rest.partition(b"\r\n\r\n")
        lines = top.decode("latin-1").split("\r\n")
        proof = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        if " 101 " not in lines[0] or not any(
            one.lower().startswith("sec-websocket-accept:") and one.endswith(proof)
            for one in lines
        ):
            raise Changed("T3 does not open the line")

    def _more(self) -> None:
        # Whatever else T3 sends in the meantime, the wait for our answer ends.
        if (left := self.until - time.monotonic()) <= 0:
            raise Lost("no answer in time")
        self.socket.settimeout(left)
        try:
            block = self.socket.recv(1 << 16)
        except TimeoutError:
            raise Lost("no answer in time") from None
        except OSError:
            raise Lost("the line broke") from None
        if not block:
            raise Lost("the line was closed")
        self.rest += block

    def _take(self, size: int) -> bytes:
        while len(self.rest) < size:
            self._more()
        data, self.rest = self.rest[:size], self.rest[size:]
        return data

    def send(self, data: bytes, kind: int = 1) -> None:
        size = len(data)
        long = (
            bytes([0x80 | size])
            if size < 126
            else b"\xfe" + struct.pack(">H", size)
            if size < 1 << 16
            else b"\xff" + struct.pack(">Q", size)
        )
        mask = os.urandom(4)
        body = bytes(one ^ mask[at % 4] for at, one in enumerate(data))
        self.socket.sendall(bytes([0x80 | kind]) + long + mask + body)

    def receive(self, until: float) -> bytes:
        self.until, whole = until, b""
        while True:
            first, second = self._take(2)
            size = second & 0x7F
            if size > 125:
                form, count = (">H", 2) if size == 126 else (">Q", 8)
                size = struct.unpack(form, self._take(count))[0]
            if size > _LARGEST or second & 0x80:
                raise Lost("T3 sent something that is no message")
            body = self._take(size)
            kind = first & 0x0F
            if kind == 8:
                raise Lost("T3 closed the line")
            if kind == 9:
                self.send(body, 10)
            if kind < 3:
                whole += body
                if first & 0x80:
                    return whole


class _Session:
    def __init__(self, line: _Line) -> None:
        self.line, self.count = line, 0

    def ask(self, what: Ask, about: Mapping[str, object], seconds: float) -> Any:
        self.count += 1
        number, until = str(self.count), time.monotonic() + seconds
        message = {"_tag": "Request", "id": number, "tag": what}
        try:
            self.line.send(
                json.dumps(message | {"payload": dict(about), "headers": []}).encode()
            )
        except OSError:
            raise Lost("the line broke") from None
        while True:
            found = json.loads(self.line.receive(until))
            for one in cast(list[Any], found if isinstance(found, list) else [found]):
                kind = one.get("_tag")
                if kind == "Exit" and one.get("requestId") == number:
                    return _value(one["exit"])
                if kind in ("Defect", "ClientProtocolError"):
                    raise Changed("T3 does not understand the request")


def _value(end: Mapping[str, Any]) -> Any:
    if end["_tag"] == "Success":
        return end.get("value")
    for one in end["cause"]:
        if one["_tag"] == "Fail" and one["error"].get("_tag") == "ThreadHandoffError":
            raise Refused(one["error"]["reason"], one["error"]["message"])
        if one["_tag"] == "Fail" and "commandType" in one["error"]:
            raise Refused(one["error"]["commandType"], one["error"]["message"])
        if one["_tag"] == "Fail" and one["error"].get("_tag") == _NO_LAUNCH:
            raise Refused(_LAUNCH, one["error"]["message"])
    raise Changed("T3 does not understand the request")


@contextmanager
def _signed_in() -> Generator[_Session]:
    """A line that T3 has shown to understand us on."""
    host, port = _origin()
    rights = ("--scope", "orchestration:read", "--scope", "orchestration:operate")
    said = t3(
        *("auth", "session", "issue", *rights),
        *("--ttl", "10m", "--label", "harness move", "--json"),
    )
    session = ""
    try:
        issued = json.loads(said)
        session, token = issued["sessionId"], issued["token"]
        request = urllib.request.Request(
            f"http://{host}:{port}/api/auth/websocket-ticket",
            method="POST",
            headers={"authorization": f"Bearer {token}"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=_ANSWER_S) as answer:
            ticket = json.loads(answer.read())["ticket"]
        line = _Line(
            host, port, f"/ws?wsTicket={quote(ticket, safe='')}&orchestrationProtocol=2"
        )
        try:
            asked = _Session(line)
            _understood(asked)
            yield asked
        finally:
            line.socket.close()
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        raise Changed(f"T3 cannot be asked ({type(error).__name__})") from None
    finally:
        if session:
            with suppress(Changed):
                t3("auth", "session", "revoke", session)


def _understood(asked: _Session) -> None:
    about = {"threadId": _NOBODY, "environmentId": _NOBODY, "projectId": _NOBODY}
    try:
        asked.ask("threadHandoff.start", about, _ANSWER_S)
    except Refused as no:
        if no.args[0] == "not_found":
            return
    except Lost:
        pass
    raise Changed("T3 does not understand the request as it did")


def start(thread: str, environment: str, project: str) -> dict[str, Any]:
    """Move a thread that rests. Returns T3's own state of the move."""
    about = {"threadId": thread, "environmentId": environment, "projectId": project}
    with _signed_in() as asked:
        try:
            said = asked.ask("threadHandoff.start", about, START_S)
        except (OSError, ValueError, LookupError, TypeError, Changed) as error:
            # The request is out. From here on only T3's state can say what became of it.
            raise Lost(type(error).__name__) from None
    return cast(dict[str, Any], said) if isinstance(said, dict) else {}


def clear(thread: str, move: str) -> None:
    """Take the notice of a move that failed off the thread. T3 refuses if it is another move, or none."""
    with _signed_in() as asked, suppress(Refused, Lost):
        about = {"threadId": thread, "handoffId": move}
        asked.ask("threadHandoff.cancel", about, _ANSWER_S)


def read_limits(instances: Iterable[str]) -> None:
    """Let T3 read again how much of these accounts is used. It is the order that its own window gives."""
    with _signed_in() as asked:
        # harness: allow-loop-io three providers at most, over one line
        for one in instances:
            # If one can't be read now, the others can.
            with suppress(Changed, Lost):
                # T3 may otherwise reuse its five-minute result across a reset.
                asked.ask("server.refreshProviders", {"instanceId": one, "limitsOnly": True, "fresh": True}, _READS_S)  # fmt: skip


def order(thread: str, what: Order) -> None:
    """Press Stop, which ends what a thread still runs in the background and holds back the messages that wait for it, or let
    go of those messages. What it has delegated goes on in threads of its own."""
    with _orders(what, {"stopDelegatedTasks": False} if what == "thread.stop" else {}) as give:  # fmt: skip
        give(thread, {})


def stop(thread: str, why: str) -> None:
    """Press Stop on a thread for a person, with everything that it has begun, and leave the reason there."""
    with _orders("thread.stop", {"reason": why}) as give:
        give(thread, {})


@contextmanager
def _orders(what: Order, more: Mapping[str, object]) -> Generator[Give]:
    """Give T3 orders of one kind."""
    with _signed_in() as asked:
        yield _known(asked, what, more)


def _known(asked: _Session, what: Order, more: Mapping[str, object]) -> Give:
    """How to give an order of this kind, after T3 has shown with a thread that nobody has that it still knows it."""

    def give(whom: str, its: Mapping[str, object]) -> object:
        about = {"type": what, "threadId": whom, "commandId": f"harness:{secrets.token_hex(12)}"}  # fmt: skip
        return asked.ask(_ORDER, {**about, **more, **its}, _ANSWER_S)

    try:
        give(_NOBODY, {})
    except Refused as no:
        if no.args[0] == what:
            return give
    raise Changed("T3 does not understand the request as it did")


def drop(thread: str, run: str, parent: str, task: str, may: Callable[[Literal["go", "hush"]], bool]) -> None:  # fmt: skip
    """Take a message out of the queue of a thread that has read it, and have T3 say nothing of that to the `parent` that waits for
    this `task`, if there is one. T3 calls the task cancelled, and whoever reads that takes the helper for stopped.

    First the message goes. T3 tells the parent of it only after a moment: 90 ms at the least, 1.4 s on a busy machine. What it is to
    keep quiet about it never tells again, whatever becomes of the task. So if anything fails between the two, the parent hears too
    much and not too little. Right before each of them `may` looks whether it still holds. What came of it stands in T3's store."""
    with _signed_in() as asked:
        cancel = _known(asked, "queued-run.cancel", {"runId": _NOBODY})
        its = {"parentThreadId": _NOBODY, "taskId": _NOBODY}
        hush = _known(asked, "delegated_task.completion-delivery.dispose", its) if parent else None  # fmt: skip
        if may("go"):
            cancel(thread, {"runId": run})
            if hush and may("hush"):
                hush(thread, {"parentThreadId": parent, "taskId": task})


_MESSAGE: Final[Mapping[str, object]] = {
    **{"createdBy": "agent", "creationSource": "mcp", "attachments": [], "text": "", "messageId": _NOBODY},
    "dispatchMode": {"type": "queue_after_active"},
}  # fmt: skip


def says(thread: str, what: str, text: str, model: Mapping[str, object]) -> None:
    """Give a thread its next turn, with this model. It comes once, however often it is asked for: T3 keeps a receipt for each order, and
    `what` is the number of this one. So whoever gets `Lost` asks again."""
    with _orders("message.dispatch", _MESSAGE) as give:
        give(thread, {"commandId": what, "messageId": f"{what}:message", "text": text, "modelSelection": model})  # fmt: skip


@contextmanager
def begins_anew() -> Generator[Callable[[str, str], None]]:
    """Give threads a message with which each begins a new conversation. One that works gets it as its next turn. T3 writes a person's
    name on whatever comes this way, so the source says that it came from a program, as with its own command (`words.TYPED`)."""
    with _orders("message.dispatch", {**_MESSAGE, "freshContext": True}) as give:

        def send(thread: str, text: str) -> None:
            give(thread, {"text": text, "messageId": f"harness:{secrets.token_hex(12)}"})  # fmt: skip

        yield send


class New(NamedTuple):
    """A thread to begin, with a worktree of its own. Without a `base` it has none and begins in the folder of its project, for whoever
    only reads."""

    # Both are ours, and the same ones each time: by them T3 knows an order that it has had already.
    order: str
    thread: str
    project: str
    title: str
    text: str
    # In T3's own form.
    model: Mapping[str, object]
    base: str
    # Whether T3 has to fetch the base first.
    fetch: bool
    branch: str


def launch(new: New) -> bool:
    """Begin this thread. False if T3 had begun it already.

    It is begun once, however often it is asked for: T3 keeps a receipt for each order and answers a second one with the same thread. So
    whoever gets `Lost` asks again. If T3 itself was ended before the worktree was there, the thread lies still with a turn that never
    began, and T3 leaves it so. Then its worktree is made now, unless somebody has pressed Stop. T3 writes a person's name on what comes
    this way, so the source says that it came from a program (`words.TYPED`)."""
    about: dict[str, object] = {
        **{"commandId": new.order, "threadId": new.thread, "projectId": new.project, "title": new.title},
        **{"creationSource": "mcp", "modelSelection": new.model, "runtimeMode": "full-access", "interactionMode": "default"},
        "workspaceStrategy": {"type": "worktree", "baseRef": new.base, "startFromOrigin": new.fetch, "branch": new.branch} if new.base else {"type": "root"},
        "initialMessage": {"messageId": f"{new.order}:first", "text": new.text, "attachments": []},
    }  # fmt: skip
    with _signed_in() as asked:
        try:
            nobody = {"commandId": f"harness:{secrets.token_hex(12)}", "threadId": f"harness:{secrets.token_hex(12)}", "projectId": _NOBODY}  # fmt: skip
            asked.ask(_LAUNCH, about | nobody, _ANSWER_S)
        except Refused as no:
            if no.args[0] != _LAUNCH:
                raise Changed("T3 does not understand the request as it did") from None
        else:
            raise Changed("T3 does not understand the request as it did")
        said = asked.ask(_LAUNCH, about, _ANSWER_S)
        if not isinstance(said, dict) or said.get("threadId") != new.thread:  # pyright: ignore[reportUnknownMemberType]
            raise Changed("T3 does not say which thread it has begun")
        page = cast(dict[str, Any], said)
        if page.get("resumed") and (run := _stuck(page["projection"])):
            its = {"type": _AGAIN, "commandId": f"harness:{secrets.token_hex(12)}", "threadId": new.thread, "runId": run}  # fmt: skip
            asked.ask(_ORDER, its, _ANSWER_S)
    return not page.get("resumed")


def _stuck(page: Mapping[str, Any]) -> str:
    """The only turn of a thread, if it was interrupted before it began and nobody has pressed Stop."""
    runs: list[dict[str, Any]] = page["runs"]
    items: list[dict[str, Any]] = page["turnItems"]
    if len(runs) != 1 or runs[0]["status"] != "interrupted" or runs[0].get("startedAt"):  # fmt: skip
        return ""
    if any(one["type"] == "run_interrupt_request" for one in items):
        return ""
    return str(runs[0]["id"])


class Queued(NamedTuple):
    """A message that waits for a thread, and what it is to run with, in T3's own form."""

    thread: str
    run: str
    text: str
    model: Mapping[str, object]


def take_along(waiting: Collection[Queued], same: Callable[[Queued], bool]) -> None:
    """Let messages run with another provider than the one they came for. T3 does the same when somebody edits one. Its words, who
    sent it and what is attached to it stay. One that has begun or gone meanwhile is left as it is.

    T3 takes the words with it, and to sign in takes seconds. So `same` says right before each order whether they still stand there,
    or what somebody has changed in between would be written over."""
    with _orders("queued-run.edit", {"runId": _NOBODY, "text": "-"}) as give:
        for one in waiting:
            if not same(one):
                continue
            with suppress(Refused):
                give(one.thread, {"runId": one.run, "text": one.text, "modelSelection": one.model})  # fmt: skip


def environments() -> list[dict[str, Any]]:
    """The machines that T3 is linked with, and whether each answers now."""
    try:
        found = json.loads(t3("environment", "list", "--json"))
    except ValueError:
        raise Changed("T3's list of machines can't be read") from None
    return cast(list[dict[str, Any]], found) if isinstance(found, list) else []


def here() -> str:
    """The number of this machine with T3."""
    place: Path = paths.t3_home() / "userdata/environment-id"
    try:
        return place.read_text().strip()
    except OSError:
        return ""


def link(environment: str, thread: str) -> str:
    """The address that T3's own "Copy link" gives. In a message of T3 it is a thread to press, on a computer and on a
    phone. Anywhere else it still opens the app, which `t3-thread:` links do not."""
    return f"https://app.t3.codes/threads/{environment}/{quote(thread, safe='')}"
