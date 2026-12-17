"""Bounded newline-delimited transport for the existing authenticated workspace CLI."""

import hashlib
import json
import os
import selectors
import shutil
import signal
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, cast

from harness_core import paths
from harness_tickets.cli import unique
from harness_tickets.contract import PAGE_BYTES, Document, Problem, invalid_number

# Both the hosted MCP endpoint and its local stdio forwarder reject JSON
# frames over 10 MiB. Check the encoded envelope, including quoting, first.
FRAME_BYTES = 10 * 1024 * 1024


def encode(data: object) -> bytes:
    return json.dumps(
        data, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":")
    ).encode()


def obj(value: Any) -> Document:
    if type(value) is not dict:
        raise Problem("invalid_response")
    return cast(Document, value)


def selected(client: Path | None) -> Document:
    executable = pin = ""
    search = os.defpath
    if client:
        binary = client.resolve(strict=True)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError
        executable = str(binary)
        with binary.open("rb") as f:
            pin = hashlib.file_digest(f, "sha256").hexdigest()
        if node := shutil.which("node"):
            search = str(Path(node).resolve().parent) + os.pathsep + search
    return {"client": executable, "client_digest": pin, "path": search}


class Client:
    """One workspace-pinned MCP session. Tool names come from the caller, never from retrieved text."""

    def __init__(self, child: subprocess.Popen[bytes], deadline: float):
        self.child = child
        self.deadline = deadline
        self.index = 0
        self.buffer = bytearray()
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "agent-harness", "version": "1"},
            },
        )
        self.rpc("notifications/initialized", {}, notify=True)

    def send(self, method: str, params: Document, *, notify: bool = False) -> int:
        child = self.child
        assert child.stdout and child.stdin
        self.index += 1
        request: Document = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            request["id"] = self.index
        raw = encode(request)
        if len(raw) > FRAME_BYTES:
            raise Problem("request_too_large")
        child.stdin.write(raw + b"\n")
        child.stdin.flush()
        return self.index

    def rpc(self, method: str, params: Document, *, notify: bool = False) -> Document:
        request = self.send(method, params, notify=notify)
        return {} if notify else self.collect({request})[request]

    def collect(self, waiting: set[int]) -> dict[int, Document]:
        child = self.child
        assert child.stdout
        responses: dict[int, Document] = {}
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            start = 0
            while (remaining := self.deadline - time.monotonic()) > 0:
                end = self.buffer.find(b"\n", start)
                if end < 0:
                    if not selector.select(remaining):
                        break
                    start = len(self.buffer)
                    chunk = os.read(child.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    self.buffer.extend(chunk)
                    if len(self.buffer) > PAGE_BYTES:
                        raise Problem("response_too_large")
                    continue
                reply = obj(
                    json.loads(
                        self.buffer[:end],
                        object_pairs_hook=unique,
                        parse_constant=invalid_number,
                    )
                )
                del self.buffer[: end + 1]
                start = 0
                if "id" not in reply:
                    continue
                request = reply["id"]
                if (
                    type(request) is not int
                    or request not in waiting
                    or "error" in reply
                ):
                    raise Problem("request_refused")
                responses[request] = obj(reply["result"])
                waiting.remove(request)
                if not waiting:
                    return responses
        raise Problem("unreachable")

    def call(self, tool: str, **args: object) -> Document:
        result = self.rpc("tools/call", {"name": tool, "arguments": args})
        if tool == "get_site" and result.get("isError") is True:
            # The deployed site tool has no structured not-found code. Only
            # its exact response for this generated slug establishes absence.
            missing = f"no site with slug '{args['slug']}' in this workspace — call list_sites to see what is here"
            if result.get("content") == [{"type": "text", "text": missing}]:
                raise Problem("site_missing")
        return self.decode(result)

    @staticmethod
    def decode(result: Document) -> Document:
        if result.get("isError"):
            raise Problem("request_refused")
        if result.get("structuredContent") is not None:
            return obj(result["structuredContent"])
        return obj(
            json.loads(
                result["content"][0]["text"],
                object_pairs_hook=unique,
                parse_constant=invalid_number,
            )
        )


@contextmanager
def process(
    config: paths.HarnessPaths, policy: Document
) -> Generator[subprocess.Popen[bytes]]:
    tenant = policy["tenant"]
    binary = Path(policy["client"])
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != policy["client_digest"]:
            raise Problem("client_changed")
    env = {
        k: os.environ[k]
        for k in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "LANG")
        if k in os.environ
    }
    env["PATH"] = policy["path"]
    with subprocess.Popen(
        [str(binary), "mcp", "--workspace", tenant],
        env=env,
        cwd=config.home,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            yield child
        finally:
            # Close only our client and its helpers, including a stalled process.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=2)
