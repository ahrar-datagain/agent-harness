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

from harness_core import files, paths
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

type Ask = Literal[
    "threadHandoff.start",
    "threadHandoff.cancel",
    "orchestration.dispatchCommand",
    "orchestration.launchThread",
    "server.refreshProviders",
    "server.updateSettings",
]
type ListOrder = Literal["thread.group.set", "thread.pin", "thread.pin.reorder", "thread.unpin"]
type Order = (
    ListOrder
    | Literal[
        "run.interrupt", "thread.stop", "queue.resume", "queued-run.edit", "queued-run.cancel", "delegated_task.completion-delivery.dispose", "message.dispatch"
    ]
)
type Give = Callable[[str, Mapping[str, object]], object]


class Changed(Exception):
    def __init__(self, said: str, why: str = "") -> None:
        super().__init__(said)
        self.why = why


class Busy(Changed):
    pass


class Deferred(Changed):
    pass


class Refused(Exception):
    pass


class Lost(Exception):
    pass


_COLOURS: Final = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_HEAD: Final = re.compile(r"(?:\[[\d:.]+\]\s*)?(?:ERRORS?|FATAL)\b\s*(?:\(#\d+\))?:?\s*")
_PLACE: Final = re.compile(r"at (?:.*:\d+:\d+\)?$|file://)")
_LONG: Final = re.compile(
    r"""(?<=[?&])[\w-]+=[^\s&]+
    | (?<![^\s/()"'`,;])(?!(?:t3@|v)?\d+\.\d+\.\d+-)(?=[^\s/]*\d)(?=[^\s/]*[A-Za-z])[^\s/()"'`,;]{32,}
    | (?<![\w+/=.~-])(?:(?!/)|(?=[\w/-]*[+=]))[\w+/=-]{32,}""",
    re.X,
)


def reason(said: str) -> str:
    from harness_core import credential_text, threads

    text = _COLOURS.sub("", said)
    lines = [one for line in text.splitlines() if (one := line.strip()) and not _PLACE.match(one)]
    first = next((at for at, one in enumerate(lines) if _HEAD.match(one)), 0)
    said_ = [_HEAD.sub("", one, count=1) for one in lines[first:] + lines[:first]]
    if not (one := next(filter(None, said_), "")):
        return "it gave no reason"
    if credential_text.find(text):
        return "what it said looks like a password, so it stays there"
    return threads.one_line(_LONG.sub("…", one), 200).rstrip(".")


def t3(*args: str, text: str | None = None, seconds: float = 60) -> str:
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
    if origin.scheme != "http" or host not in ("127.0.0.1", "localhost") or not port:
        raise Changed("T3 names an address that is not on this machine")
    return host, port


class _Line:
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
        if " 101 " not in lines[0] or not any(one.lower().startswith("sec-websocket-accept:") and one.endswith(proof) for one in lines):
            raise Changed("T3 does not open the line")

    def _more(self) -> None:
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
        long = bytes([0x80 | size]) if size < 126 else b"\xfe" + struct.pack(">H", size) if size < 1 << 16 else b"\xff" + struct.pack(">Q", size)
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
            self.line.send(json.dumps(message | {"payload": dict(about), "headers": []}).encode())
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
def _signed_in(*, settings: bool = False) -> Generator[_Session]:
    host, port = _origin()
    rights = ["--scope", "orchestration:read", "--scope", "orchestration:operate"]
    if settings:
        rights.extend(("--scope", "settings:write"))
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
        line = _Line(host, port, f"/ws?wsTicket={quote(ticket, safe='')}&orchestrationProtocol=2")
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
    about = {"threadId": thread, "environmentId": environment, "projectId": project}
    with _signed_in() as asked:
        try:
            said = asked.ask("threadHandoff.start", about, START_S)
        except (OSError, ValueError, LookupError, TypeError, Changed) as error:
            raise Lost(type(error).__name__) from None
    return cast(dict[str, Any], said) if isinstance(said, dict) else {}


def clear(thread: str, move: str) -> None:
    with _signed_in() as asked, suppress(Refused, Lost):
        about = {"threadId": thread, "handoffId": move}
        asked.ask("threadHandoff.cancel", about, _ANSWER_S)


def read_limits(instances: Iterable[str]) -> None:
    with _signed_in() as asked:
        for one in instances:
            with suppress(Changed, Lost):
                asked.ask("server.refreshProviders", {"instanceId": one, "limitsOnly": True, "fresh": True}, _READS_S)


def order(thread: str, what: Order, may: Callable[[], bool] | None = None) -> bool:
    with _orders(what, {"stopDelegatedTasks": False} if what == "thread.stop" else {}) as give:
        if may is not None and not may():
            return False
        give(thread, {})
        return True


def stop(thread: str, why: str) -> None:
    with _orders("thread.stop", {"reason": why}) as give:
        give(thread, {})


@contextmanager
def _orders(what: Order, more: Mapping[str, object]) -> Generator[Give]:
    with _signed_in() as asked:
        yield _known(asked, what, more)


def _known(asked: _Session, what: Order, more: Mapping[str, object]) -> Give:

    def give(whom: str, its: Mapping[str, object]) -> object:
        about = {"type": what, "threadId": whom, "commandId": f"harness:{secrets.token_hex(12)}"}
        return asked.ask(_ORDER, {**about, **more, **its}, _ANSWER_S)

    try:
        give(_NOBODY, {})
    except Refused as no:
        if no.args[0] == what:
            return give
    raise Changed("T3 does not understand the request as it did")


def groups_enabled() -> bool | None:
    settings = files.read_state(paths.t3_home() / "userdata/settings.json")
    if not isinstance(settings, dict):
        raise Changed("T3's settings cannot be read")
    if "threadGroupsEnabled" not in settings:
        return None
    return settings["threadGroupsEnabled"] is True


def enable_groups() -> None:
    with _signed_in(settings=True) as asked:
        if groups_enabled() is None:
            what = {"patch": {"threadGroupsEnabled": True}, "sparseResult": True}
            asked.ask("server.updateSettings", what, 15)


@contextmanager
def list_orders(kinds: Collection[ListOrder]) -> Generator[dict[ListOrder, Give]]:
    probes: dict[ListOrder, Mapping[str, object]] = {
        "thread.group.set": {"group": None},
        "thread.unpin": {},
    }
    with _signed_in() as asked:
        yield {kind: _known(asked, kind, probes.get(kind, {"orderKey": "m"})) for kind in kinds}


def drop(thread: str, run: str, parent: str, task: str, may: Callable[[Literal["go", "hush"]], bool]) -> None:
    with _signed_in() as asked:
        cancel = _known(asked, "queued-run.cancel", {"runId": _NOBODY})
        its = {"parentThreadId": _NOBODY, "taskId": _NOBODY}
        hush = _known(asked, "delegated_task.completion-delivery.dispose", its) if parent else None
        if may("go"):
            cancel(thread, {"runId": run})
            if hush and may("hush"):
                hush(thread, {"parentThreadId": parent, "taskId": task})


_MESSAGE: Final[Mapping[str, object]] = {
    **{"createdBy": "agent", "creationSource": "mcp", "attachments": [], "text": "", "messageId": _NOBODY},
    "dispatchMode": {"type": "queue_after_active"},
}


def _provider(model: Mapping[str, object], required: str) -> str:
    from harness_core import goes_on

    local = goes_on.required()
    if (local and model.get("instanceId") != local) or (required and model.get("instanceId") != required):
        raise Deferred("waiting for the required provider")
    return local or required


def check_return(thread: str, *, auto_settled: bool, completed: bool = True, required: str = "", review_return: bool = False) -> Mapping[str, object] | None:
    from harness_core import goes_on

    if not required and not review_return:
        try:
            if goes_on.open_thread(thread):
                return None
        except goes_on.ODD:
            raise Deferred("cannot verify whether the thread is settled") from None
    current = goes_on.selections([thread], auto_settled=auto_settled, completed=completed, review_return=review_return).get(thread)
    if not current:
        raise Deferred("waiting for the original thread to be eligible to return")
    return current


def says(
    thread: str,
    what: str,
    text: str,
    model: Mapping[str, object],
    anew: str = "",
    *,
    required: str = "",
    auto_settled: bool = True,
    completed: bool = True,
    exact: bool = False,
    review_return: bool = False,
) -> None:
    text, fresh = (f"{text}\n\n{anew}", {"freshContext": True}) if anew else (text, {})
    with _orders("message.dispatch", {**_MESSAGE, **fresh}) as give:
        current = check_return(thread, auto_settled=auto_settled, completed=completed, required=_provider(model, required), review_return=review_return)
        if current and (current.get("instanceId") != model.get("instanceId") or current.get("model") != model.get("model") or (exact and current != model)):
            raise Deferred("waiting for the original thread on the required provider")
        give(thread, {"commandId": what, "messageId": f"{what}:message", "text": text, "modelSelection": model})


class New(NamedTuple):
    order: str
    thread: str
    project: str
    title: str
    text: str
    model: Mapping[str, object]
    base: str
    fetch: bool
    branch: str


def launch(new: New, *, required: str = "") -> bool:
    about: dict[str, object] = {
        **{"commandId": new.order, "threadId": new.thread, "projectId": new.project, "title": new.title},
        **{"creationSource": "mcp", "modelSelection": new.model, "runtimeMode": "full-access", "interactionMode": "default"},
        "workspaceStrategy": {"type": "worktree", "baseRef": new.base, "startFromOrigin": new.fetch, "branch": new.branch} if new.base else {"type": "root"},
        "initialMessage": {"messageId": f"{new.order}:first", "text": new.text, "attachments": []},
    }
    with _signed_in() as asked:
        try:
            nobody = {"commandId": f"harness:{secrets.token_hex(12)}", "threadId": f"harness:{secrets.token_hex(12)}", "projectId": _NOBODY}
            asked.ask(_LAUNCH, about | nobody, _ANSWER_S)
        except Refused as no:
            if no.args[0] != _LAUNCH:
                raise Changed("T3 does not understand the request as it did") from None
        else:
            raise Changed("T3 does not understand the request as it did")
        _provider(new.model, required)
        said = asked.ask(_LAUNCH, about, _ANSWER_S)
        if not isinstance(said, dict) or said.get("threadId") != new.thread:  # pyright: ignore[reportUnknownMemberType]
            raise Changed("T3 does not say which thread it has begun")
        page = cast(dict[str, Any], said)
        if page.get("resumed") and (run := _stuck(page["projection"])):
            if provider := _provider(new.model, required):
                from harness_core import goes_on

                saved = page["projection"]["runs"][0]
                selection: Mapping[str, object] = saved.get("modelSelection") or {}
                current = goes_on.selections([new.thread], prepared=True).get(new.thread)
                if (
                    not current
                    or saved.get("providerInstanceId", provider) != provider
                    or selection.get("instanceId") != provider
                    or current.get("instanceId") != provider
                    or selection.get("model") != current.get("model")
                ):
                    raise Deferred("waiting to retry the original run on its provider")
            its = {"type": _AGAIN, "commandId": f"harness:{secrets.token_hex(12)}", "threadId": new.thread, "runId": run}
            asked.ask(_ORDER, its, _ANSWER_S)
    return not page.get("resumed")


def _stuck(page: Mapping[str, Any]) -> str:
    runs: list[dict[str, Any]] = page["runs"]
    items: list[dict[str, Any]] = page["turnItems"]
    if len(runs) != 1 or runs[0]["status"] != "interrupted" or runs[0].get("startedAt"):
        return ""
    if any(one["type"] == "run_interrupt_request" for one in items):
        return ""
    return str(runs[0]["id"])


def resume(thread: str, run: str, model: Mapping[str, object], notice: str, may: Callable[[], bool | str], pause: str = "") -> bool:
    key = f"harness:resume:{run}" if pause else f"harness:limit:{run}"
    source = {"text": notice} if notice else {"manualContinuationOfRunId": run}
    with _signed_in() as asked:
        interrupt = _known(asked, "run.interrupt", {"runId": _NOBODY}) if pause else None
        give = _known(asked, "message.dispatch", _MESSAGE)
        if interrupt and may() == "starting":
            interrupt(thread, {"commandId": key + ":pause", "runId": run, "reason": pause, "holdQueue": True})
        if may() != ("interrupted" if pause else True):
            return False
        give(thread, {"commandId": key, "messageId": f"{key}:message", "modelSelection": model, "dispatchMode": {"type": "start_immediately"}, **source})
    return True


class Queued(NamedTuple):
    thread: str
    run: str
    text: str
    model: Mapping[str, object]


def take_along(waiting: Collection[Queued], same: Callable[[Queued], bool]) -> None:
    with _orders("queued-run.edit", {"runId": _NOBODY, "text": "-"}) as give:
        for one in waiting:
            if not same(one):
                continue
            with suppress(Refused):
                give(one.thread, {"runId": one.run, "text": one.text, "modelSelection": one.model})


def environments() -> list[dict[str, Any]]:
    try:
        found = json.loads(t3("environment", "list", "--json"))
    except ValueError:
        raise Changed("T3's list of machines can't be read") from None
    return cast(list[dict[str, Any]], found) if isinstance(found, list) else []


def here() -> str:
    place: Path = paths.t3_home() / "userdata/environment-id"
    try:
        return place.read_text().strip()
    except OSError:
        return ""


def link(environment: str, thread: str) -> str:
    return f"https://app.t3.codes/threads/{environment}/{quote(thread, safe='')}"
