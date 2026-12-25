"""Shared fixtures: subprocesses that are always reaped, and the filesystem type the concurrency proofs ran on."""

import atexit
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Sequence
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest

from harness_core import paths, sign_in, vault, vault_ask

WORKER = Path(__file__).with_name("worker_procs.py")


def filesystem_type(path: Path) -> str:
    """The filesystem type under ``path``: ``stat -f -c %T`` on Linux, the mount table on macOS."""
    if sys.platform.startswith("linux"):
        result = subprocess.run(
            ["stat", "-f", "-c", "%T", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return result.stdout.strip()
    result = subprocess.run(
        ["mount"], capture_output=True, text=True, timeout=10, check=True
    )
    best, kind = "", "unknown"
    real = os.path.realpath(path)
    for line in result.stdout.splitlines():
        # "<device> on <mount point> (<type>, <options>)"
        if " on " not in line or " (" not in line:
            continue
        point = line.split(" on ", 1)[1].rsplit(" (", 1)[0]
        if (real == point or real.startswith(point.rstrip("/") + "/")) and len(
            point
        ) > len(best):
            best, kind = point, line.rsplit(" (", 1)[1].split(",", 1)[0].rstrip(")")
    return kind


def pytest_itemcollected(item: pytest.Item) -> None:
    """Whoever says on which filesystem something was shown wants to have shown it on one that real files lie on."""
    if "fs_type" in getattr(item, "fixturenames", ()):
        item.add_marker("on_disk")


@pytest.fixture
def fs_type(tmp_path: Path, request: pytest.FixtureRequest) -> str:
    """Record the filesystem of tmp_path in the test output: CI's runner may differ from a dev machine."""
    kind = filesystem_type(tmp_path)
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(f"[fs] {request.node.name}: tmp_path filesystem = {kind}")
    return kind


class Procs:
    """Start worker processes; every one still running is killed and reaped when the test ends."""

    def __init__(self) -> None:
        self.started: list[subprocess.Popen[str]] = []

    def start(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, str(WORKER), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        self.started.append(proc)
        return proc

    def run_all(
        self, commands: Sequence[Sequence[str]], *, timeout: float = 120
    ) -> list[str]:
        """Start every command at once, wait for all, and return their stdout. Any failure fails the test."""
        procs = [self.start(*command) for command in commands]
        outputs: list[str] = []
        for proc in procs:
            out, err = proc.communicate(timeout=timeout)
            assert proc.returncode == 0, err[-2000:]
            outputs.append(out)
        return outputs

    def close(self) -> None:
        for proc in self.started:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=30)


@pytest.fixture
def procs() -> Generator[Procs]:
    runner = Procs()
    try:
        yield runner
    finally:
        runner.close()


type Row = dict[str, Any]


class Vault:
    """The server of the vault, as far as `vault_ask` asks it. With HARNESS_TEST_BAO, the path of a real `bao`, that one answers,
    and this only stands before it. So every case can be tried on both."""

    running: tuple[subprocess.Popen[bytes], int, str] | None = None

    def __init__(self, folder: Path) -> None:
        self.off = self.shut = False
        self.slow = 0.0
        self.uses: list[Row] = []
        self.asked: list[str] = []
        self.entries: dict[str, Row] = {}
        self.mark = secrets.token_hex(32)
        self.lock = threading.Lock()
        self.real: tuple[subprocess.Popen[bytes], int] | None = None
        vault = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def answers(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                time.sleep(vault.slow)
                if vault.off:
                    self.close_connection = True
                    return
                status, said = vault.answer(self.command, self.path, dict(self.headers), json.loads(body or b"{}"))  # fmt: skip
                data = json.dumps(said).encode() if said is not None else b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_DELETE = do_LIST = answers

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(
            target=self.http.serve_forever, args=(0.02,), daemon=True
        ).start()
        if bao := os.environ.get("HARNESS_TEST_BAO"):
            self._start(bao, folder)

    def let_in(self, conf: paths.HarnessPaths, machine: str = "one") -> None:
        file = conf.keys_dir / "vault-server.json"
        conf.ensure_config_dir(file.parent)
        address = f"http://127.0.0.1:{self.http.server_port}"
        file.write_text(json.dumps({"address": address, "role": machine, "secret": "s"}))  # fmt: skip
        file.chmod(0o600)

    def answer(self, method: str, path: str, head: Row, body: Row) -> tuple[int, Row | None]:  # fmt: skip
        at = urlsplit(path)
        where, asked = unquote(at.path).removeprefix("/v1/"), dict(parse_qsl(at.query))
        token = head.get("X-Vault-Token", "")
        self.asked.append(f"{method} {where}")
        if where == "auth/approle/login":
            if self.shut:
                return 400, {"errors": ["invalid role or secret ID"]}
            return 200, {"auth": {"client_token": f"token {body['role_id']}"}}
        if not token or self.shut:
            return 403, {"errors": ["permission denied"]}
        who = dict(parse_qsl(head["X-Harness-Who"], keep_blank_values=True))
        name = where.rpartition("/")[2]
        with self.lock:
            if where == "vault/data/log/uses":
                return 200, {"data": {"data": {"uses": self.uses, "at": time.time()}}}
            if where == "vault/data/log/mark":
                return 200, {"data": {"data": {"key": self.mark}}}
            got = self._forward(method, path, head, body) if self.real else self._kv(method, where, name, asked, body)  # fmt: skip
            use = method == "GET" and where.startswith("vault/data/open/") and name != "_out"  # fmt: skip
            if use and got[0] == 200:
                more = {"name": name, "machine": token.partition(" ")[2], "at": time.time()}  # fmt: skip
                self.uses.insert(0, who | more)
            return got

    def _kv(self, method: str, where: str, name: str, asked: Row, body: Row) -> tuple[int, Row | None]:  # fmt: skip
        if method == "LIST":
            info = {one: self._info(row) for one, row in self.entries.items()}
            return (200, {"data": {"keys": [*info], "key_info": info}}) if info else (404, {"errors": []})  # fmt: skip
        row, data = self.entries.get(name), where.startswith("vault/data/")
        if method == "POST":
            now = row["now"] if row else 0
            if body["options"]["cas"] != now:
                return 400, {"errors": ["check-and-set parameter did not match the current version"]}  # fmt: skip
            row = self.entries.setdefault(name, {"now": 0, "versions": {}, "notes": {}})
            row["now"] = now + 1
            row["versions"][now + 1] = body["data"]
            row["versions"].pop(now - 19, None)
            return 200, {"data": {"version": now + 1}}
        if row is None:
            return 404, {"errors": []}
        if method == "DELETE":
            del self.entries[name]
            return 204, None
        if method == "PATCH":
            for key, value in body["custom_metadata"].items():
                assert value is None or 0 < len(value.encode()) <= 512, key
                row["notes"] = {k: v for k, v in (row["notes"] | {key: value}).items() if v is not None}  # fmt: skip
            assert len(row["notes"]) <= 64
            return 204, None
        if not data:
            return 200, {"data": self._info(row)}
        n = int(asked.get("version", 0)) or row["now"]
        if n not in row["versions"]:
            return 404, {"errors": []}
        return 200, {"data": {"data": row["versions"][n], "metadata": {"version": n, "custom_metadata": row["notes"] or None}}}  # fmt: skip

    def _info(self, row: Row) -> Row:
        versions = {str(n): {"deletion_time": "", "destroyed": False} for n in row["versions"]}  # fmt: skip
        return {"current_version": row["now"], "versions": versions, "custom_metadata": row["notes"] or None}  # fmt: skip

    # ---- The real one ----

    def _start(self, bao: str, folder: Path) -> None:
        """Once for all tests, because the first start takes ten seconds."""
        if Vault.running:
            self.real, self.root = Vault.running[:2], Vault.running[2]
            _, said = self._forward("LIST", "/v1/vault/metadata/open", {}, {})
            names = cast(list[str], said["data"]["keys"] if said and "data" in said else [])  # fmt: skip
            for name in names:
                self._forward("DELETE", f"/v1/vault/metadata/open/{name}", {}, {})
            return
        folder = Path(tempfile.mkdtemp(prefix="bao-", dir=folder.parent.parent))
        (folder / "raft").mkdir()
        (folder / "key").write_text(secrets.token_hex(32))
        with socket.create_server(("127.0.0.1", 0)) as one, socket.create_server(("127.0.0.1", 0)) as two:  # fmt: skip
            port, cluster = one.getsockname()[1], two.getsockname()[1]
        (folder / "c.hcl").write_text(
            f'''storage "raft" {{ path = "{folder}/raft" node_id = "n" }}
listener "tcp" {{ address = "127.0.0.1:{port}" cluster_address = "127.0.0.1:{cluster}" tls_disable = true }}
seal "static" {{ current_key_id = "k" current_key = "file://{folder}/key" }}
api_addr = "http://127.0.0.1:{port}"
cluster_addr = "http://127.0.0.1:{cluster}"
'''
        )
        with (folder / "log").open("wb") as out:
            program = subprocess.Popen([bao, "server", f"-config={folder}/c.hcl"], stdout=out, stderr=out, start_new_session=True)  # fmt: skip
        atexit.register(program.kill)
        self.real, self.root = (program, port), ""
        for _ in range(300):
            try:
                status, said = self._forward("PUT", "/v1/sys/init", {}, {"recovery_shares": 1, "recovery_threshold": 1})  # fmt: skip
            except OSError:
                time.sleep(0.1)
                continue
            if status == 200 and said:
                self.root = str(said["root_token"])
                break
        for _ in range(100):
            status, _ = self._forward("POST", "/v1/sys/mounts/vault", {}, {"type": "kv", "options": {"version": "2"}})  # fmt: skip
            if status == 204:
                break
            time.sleep(0.1)
        for _ in range(100):
            status, _ = self._forward("POST", "/v1/vault/config", {}, {"max_versions": 20, "cas_required": True})  # fmt: skip
            if status in (200, 204):
                Vault.running = program, port, self.root
                return
            time.sleep(0.1)
        raise AssertionError((folder / "log").read_text()[-2000:])

    def _forward(self, method: str, path: str, head: Row, body: Row) -> tuple[int, Row | None]:  # fmt: skip
        assert self.real
        line = HTTPConnection("127.0.0.1", self.real[1], timeout=60)
        kind = head.get("Content-Type", "application/json")
        own = {"X-Vault-Token": self.root, "Content-Type": kind}
        line.request(method, path, json.dumps(body).encode() if body else None, own)
        got = line.getresponse()
        text = got.read()
        line.close()
        return got.status, cast(Row, json.loads(text)) if text else None

    def end(self) -> None:
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def the_vault(tmp_path: Path) -> Generator[Vault]:
    vault = Vault(tmp_path / "bao")
    yield vault
    vault.end()


class Browser:
    """Stands in for the browser of `sign_in`: gives the answers it was told to, and remembers what it was asked. It knows one
    name of the vault, `shop`."""

    page = "http://127.0.0.1:9/login"
    typed = "Kite-Invented-77"

    def __init__(self) -> None:
        self.asked: list[Row] = []
        self.answers: list[Row] = []

    def __call__(self, chosen: object, what: Row, *, window: bool) -> Row:
        self.asked.append({**what, "window": window})
        return {"folder": "/nowhere", **self.answers.pop(0)}

    def did(self) -> list[str]:
        return [one["do"] for one in self.asked]

    def login(self, conf: paths.HarnessPaths, **more: Any) -> None:
        fields = {"user": "cloud@example.org", "password": self.typed}
        said: Row = {"kind": "test-account", "what": "the shop", "fields": fields}
        said |= {"shown": ["user"], "page": self.page} | more
        vault.give(conf, "shop", **said)

    def person(self, conf: paths.HarnessPaths, *more: str, gone: str = "", trusts: bool | None = None) -> None:  # fmt: skip
        """What a person says about the name: its further addresses, and whether a site may remember the browser."""
        for one in more:
            vault.site(conf, "shop", add=one, person=True)
        if gone or trusts is not None:
            vault.site(conf, "shop", remove=gone, trusts=trusts, person=True)

    def lies(self, conf: paths.HarnessPaths) -> list[str]:
        return sorted(one.name for one in (conf.state / "sign-in").glob("*/*.*") if "lock" not in one.name)  # fmt: skip

    def elsewhere(self, conf: paths.HarnessPaths, do: Callable[..., Any], *said: Any) -> Any:  # fmt: skip
        """Another machine does it, so nothing of this one hears of it."""
        me = vault.who(conf)
        with vault_ask.Server(conf, me) as v:
            return do(v, me, *said)


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> Browser:
    one = Browser()
    monkeypatch.setattr(sign_in, "_start", one)
    return one
