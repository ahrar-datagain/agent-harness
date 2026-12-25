"""A thread goes from one machine to another, with stand-ins for ssh and for T3, and with real Git on both sides.

Each machine is a home folder of its own. The stand-in for T3 speaks T3's line, keeps its store, and moves a folder the
way T3 does: it refuses what T3 refuses, and makes the folder and the thread on the other side.
"""

import base64
import errno
import hashlib
import json
import os
import re
import runpy
import shlex
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
from tests import t3_tables

from harness_cli import move as command
from harness_cli import review_hooks, workflow
from harness_core import (
    credential_text,
    desk,
    files,
    locks,
    migration_view,
    move,
    move_code,
    move_projects,
    move_t3,
    move_there,
    neighbours,
    paths,
    radar,
    t3_runs,
    work,
)
from harness_core.actor import Actor
from harness_core.errors import HarnessError
from harness_core.move_there import No

# It reads what we send like a line would, so it can break off before a job, in its middle, or before the answer.
SSH = """#!{python} -SI
import json, os, pathlib, subprocess, sys
base, args = pathlib.Path({base!r}), sys.argv[1:]
name, command = args[args.index("--") + 1:][:2]
home = base / name
if command == "true": sys.exit(255 if (base / "dark").exists() else 0)
if not home.is_dir() or (base / "dark").exists(): sys.exit("no such machine") if not home.is_dir() else sys.exit(255)
source = sys.stdin.buffer
size = source.readline(); code = source.read(int(size)); line = source.readline(); job = json.loads(line)["do"]
with (base / "asked").open("a") as log: log.write(job + "\\n")
cut, when = base / "cut", ""
if cut.exists() and cut.read_text().split()[0] == job: when = cut.read_text().split()[1]; cut.unlink()
if when == "before": sys.exit(255)
env = {{"HOME": str(home), "PATH": os.environ["PATH"]}}
run = subprocess.Popen(["sh", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=home)
try:
    run.stdin.write(size + code + line)
    if when == "middle": run.stdin.write(source.read(100))
    else:
        while block := source.read1(1 << 16): run.stdin.write(block)
    run.stdin.close()
except BrokenPipeError: pass
said = run.stdout.read(); run.wait()
if when: sys.exit(255)
sys.stdout.buffer.write(said)
"""

T3 = """#!{python} -SI
import json, os, pathlib, sqlite3, sys
home, args = pathlib.Path(os.environ["HOME"]), sys.argv[1:]
with (home / "t3.log").open("a") as log: log.write(" ".join(args[:3]) + "\\n")
if args[:2] == ["environment", "list"]: print((home / "links.json").read_text())
elif args[:3] == ["auth", "session", "issue"]: print(json.dumps({{"sessionId": "one", "token": "secret-token"}}))
elif args[:2] == ["thread", "send"]:
    if (home / "deaf").exists(): sys.exit(1)
    (home / "told").write_text(text := sys.stdin.read())
    with (home / "sent").open("a") as log: log.write(json.dumps([args[2], text]) + "\\n")
elif args[:2] == ["project", "add"]:
    db = sqlite3.connect(home / ".t3/userdata/statev2.sqlite"); root = args[2]
    db.execute("INSERT INTO projection_projects(project_id, workspace_root, title) VALUES(?, ?, ?)", (f"p:{{root}}", root, args[3].removeprefix("--title="))); db.commit()
"""

# The harness that is installed on a machine: this one, or one that knows nothing of moves.
HARNESS = """#!{python} -SI
import os, pathlib, sys
if (pathlib.Path(os.environ["HOME"]) / "old").exists(): sys.exit(2)
os.execv({python!r}, [{python!r}, "-m", "harness_cli", *sys.argv[1:]])
"""

GOOD = "2026-12-24T03:00:00.000Z"


def git(repo: Path, *args: str, **env: str) -> str:
    # Git's own clean-up would go on in the background, while a test copies the folder.
    still = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")
    own = ("-c", "user.name=t", "-c", "user.email=t@localhost", *still)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | env
    argv = ["git", *own, "-C", str(repo), *args]
    return subprocess.run(
        argv, env=clean, check=True, capture_output=True, text=True
    ).stdout.strip()


# T3 counts the turns of each thread, and refuses a number that is there.
_NEXT_RUN = (
    "(SELECT count(*) + 1 FROM orchestration_v2_projection_runs WHERE thread_id = ?1)"
)


class World:
    """Machines `a` and `b`. `here` is the one whose commands are run."""

    def __init__(self, base: Path, patch: pytest.MonkeyPatch) -> None:
        self.base, self.patch, self.count = base, patch, 0
        self.mode, self.one = "good", threading.Lock()
        self.before: Callable[[], None] = lambda: None
        self.asked: list[str] = []
        # What T3 has no number for in a conversation, as with a message that was taken back from the queue, and what
        # helpers reported to a thread.
        self.loose, self.reports = set[str](), list[str]()
        # Whether somebody deletes the old entry of a thread as soon as it has gone.
        self.tidy = False
        tools = base / "tools"
        tools.mkdir()
        for name, text in (("ssh", SSH), ("t3", T3), ("harness", HARNESS)):
            (tools / name).write_text(
                text.format(python=sys.executable, base=str(base))
            )
            (tools / name).chmod(0o700)
        patch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        patch.delenv("T3CODE_HOME", raising=False)
        self.servers = [self._machine(name, other) for name, other in ("ab", "ba")]
        # Folders that nobody may open until the test is over.
        self.shut: list[Path] = []
        patch.setattr(move, "LOOK_S", 0.05)
        # The real look would go on in the background, in a process of its own.
        patch.setattr(neighbours, "begin", lambda: None)
        patch.setattr(move_there, "_called", "")
        self.use("a")

    def _machine(self, name: str, other: str) -> ThreadingHTTPServer:
        home = self.base / name
        data = home / ".t3/userdata"
        data.mkdir(parents=True, mode=0o700)
        (home / ".t3").chmod(0o700)
        (home / ".t3/caches").mkdir()
        (home / ".config/agent-harness").mkdir(parents=True, mode=0o700)
        (home / ".local/state/agent-harness").mkdir(parents=True, mode=0o700)
        (home / ".config/agent-harness/host.toml").write_text(
            f'[machines.{other}]\nssh = "{other}"\nfolder = "~/room"\npython = "{sys.executable}"\nuv = "uv"\n'
            "checkouts = []\nmove_without_click = true\n"
        )
        (data / "environment-id").write_text(f"env-{name}")
        links = [
            {
                "environmentId": f"env-{other}",
                "access": "full-access",
                "status": "reachable",
            }
        ]
        (home / "links.json").write_text(json.dumps(links))
        account = {
            "enabled": True,
            "installed": True,
            "auth": {"status": "authenticated"},
        }
        (home / ".t3/caches/claudeAgent.json").write_text(
            json.dumps(account | {"models": [{"slug": "opus"}]})
        )
        with closing(sqlite3.connect(data / "statev2.sqlite")) as db:
            # As T3's own. Else a write keeps everybody from reading until it is on the disk.
            db.execute("PRAGMA journal_mode=WAL")
            t3_tables.make(db)
        world = self

        class Line(_Line):
            def answer(self, what: str, about: Mapping[str, str]) -> Any:
                return world.t3(name, what, about)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Line)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        (data / "server-runtime.json").write_text(
            json.dumps({"origin": f"http://127.0.0.1:{server.server_port}"})
        )
        return server

    def use(self, name: str) -> None:
        self.here = name
        self.patch.setenv("HOME", str(self.base / name))
        self.config = paths.resolve()

    def home(self, name: str = "") -> Path:
        return self.base / (name or self.here)

    # --- T3's store

    def ask(self, name: str, sql: str, *values: object) -> list[Any]:
        with closing(
            sqlite3.connect(self.home(name) / ".t3/userdata/statev2.sqlite")
        ) as db:
            rows = db.execute(sql, values).fetchall()
            db.commit()
            return rows

    def row(self, name: str, thread: str) -> dict[str, Any]:
        sql = "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?"
        found = self.ask(name, sql, thread)
        return json.loads(found[0][0]) if found else {}

    def set(self, name: str, thread: str, **fields: Any) -> None:
        value = json.dumps(self.row(name, thread) | fields)
        self.ask(
            name,
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?",
            value,
            thread,
        )

    def turn(self, thread: str, status: str = "running") -> None:
        runs = "orchestration_v2_projection_runs"
        if status != "running":
            # T3 has a row for each turn, and says in it how it goes.
            done = f"UPDATE {runs} SET status = ? WHERE thread_id = ? AND status = 'running' RETURNING 1"
            if self.ask(self.here, done, status, thread):
                return
        self.ask(
            self.here,
            f"INSERT INTO {runs}(thread_id, status, ordinal) VALUES(?1, ?2, {_NEXT_RUN})",
            thread,
            status,
        )

    def question(self, thread: str, name: str = "a", status: str = "pending") -> None:
        """One to a person. T3 calls the run of such a thread running all the while."""
        table = "orchestration_v2_projection_runtime_requests"
        self.ask(name, f"DELETE FROM {table} WHERE thread_id = ?", thread)
        self.ask(
            name,
            f"INSERT INTO {table}(thread_id, kind, status) VALUES(?, 'user_input', ?)",
            thread,
            status,
        )

    def task(self, thread: str, *tasks: Mapping[str, str]) -> None:
        self.ask(
            self.here,
            "INSERT INTO orchestration_v2_projection_provider_threads(thread_id, payload_json) VALUES(?, ?)",
            thread,
            json.dumps({"pendingBackgroundTasks": tasks}),
        )

    def say(
        self,
        thread: str,
        text: str,
        role: str = "assistant",
        at: str = GOOD,
        *,
        loose: bool = False,
        **more: object,
    ) -> None:
        self.count += 1
        if loose:
            self.loose.add(f"m{self.count}")
        if loose and role == "user":
            self.ask(
                self.here,
                "INSERT INTO orchestration_v2_projection_runs(thread_id, run_id, status, payload_json, ordinal)"
                f" VALUES(?1, ?2, 'cancelled', ?3, {_NEXT_RUN})",
                thread,
                f"r{self.count}",
                json.dumps({"startedAt": None}),
            )
        self.ask(
            self.here,
            "INSERT INTO orchestration_v2_projection_messages(message_id, run_id, thread_id, role, created_at, updated_at,"
            " payload_json, streaming) VALUES(?, ?, ?, ?, ?, ?, ?, 0)",
            f"m{self.count}",
            f"r{self.count}",
            thread,
            role,
            at,
            at,
            json.dumps({"text": text} | more),
        )

    def _enter(self, name: str, thread: str, project: str, folder: Path) -> None:
        about = {
            "worktreePath": str(folder),
            "lineage": {},
            "modelSelection": {"instanceId": "claudeAgent", "model": "opus"},
        }
        self.ask(
            name,
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, payload_json) VALUES(?, ?, ?, ?)",
            thread,
            project,
            f"title of {thread}",
            json.dumps(about),
        )

    # --- projects and threads

    def project(self, name: str, *repos: str) -> Path:
        """The same project on both machines. Without repositories it is one itself."""
        root = self.home("a") / "Documents" / name
        for repo in [root / one for one in repos] or [root]:
            repo.mkdir(parents=True)
            git(repo, "init", "-qb", "main")
            (repo / "a.txt").write_text("one\n")
            (repo / ".gitignore").write_text("ignored\n")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", f"first of {repo.name}")
        (root / "RULES.md").write_text("shared by all threads") if repos else None
        shutil.copytree(root, self.home("b") / "Documents" / name)
        for machine in "ab":
            for folder in (name, f"{name}_moved")[: 2 if repos else 1]:
                there = self.home(machine) / "Documents" / folder
                if not there.exists():
                    there.mkdir()
                    git(there, "init", "-qb", "moved")
                    (there / ".git/info/exclude").write_text("*\n")
                    git(there, "commit", "-q", "--allow-empty", "-m", "base")
                self.ask(
                    machine,
                    "INSERT INTO projection_projects(project_id, workspace_root, title) VALUES(?, ?, ?)",
                    f"p:{there}",
                    str(there),
                    folder,
                )
        return root

    def thread(self, project: Path, thread: str = "t1", branch: str = "fix/it") -> Path:
        """A thread with a folder of its own, as T3 lays it out, and with work in every state."""
        folder = self.home("a") / ".t3/worktrees" / project.name / thread
        repos = sorted(one for one in project.iterdir() if (one / ".git").is_dir())
        for repo in repos or [project]:
            own = folder / repo.name if repos else folder
            git(repo, "worktree", "add", "-qb", branch, str(own))
        if repos:
            (folder / "RULES.md").symlink_to(project / "RULES.md")
        first = folder / repos[0].name if repos else folder
        (first / "b.txt").write_text("committed\n")
        git(first, "add", "b.txt")
        git(first, "commit", "-qm", f"new in {thread}")
        (first / "s.txt").write_text("staged\n")
        git(first, "add", "s.txt")
        (first / "a.txt").write_text("one\nopen\n")
        (first / "n w.txt").write_text("new\n")
        (first / "ignored").write_text("stays\n")
        self._enter("a", thread, f"p:{project}", folder)
        return folder

    def go(
        self,
        thread: str = "t1",
        to: str = "b",
        wait: float = 20,
        notes: Sequence[Path] = (),
    ) -> move.Record:
        record = move.begin(self.config, to, thread, notes)
        return move.leave(
            self.config, record, time.monotonic() + wait, self.asked.append
        )

    def picture(self, name: str) -> dict[str, Any]:
        """Everything of a machine that a move could change, apart from what the harness writes down for itself."""
        home, found = self.home(name), dict[str, Any]()
        for root, below, names in home.walk():
            inside = root.relative_to(home)
            if ".git" in below:
                below.remove(".git")
            if str(inside) == ".local" or str(inside) == ".config":
                below.clear()
                continue
            for one in names:
                path = root / one
                # The store of T3, and what SQLite keeps beside it.
                store = (".sqlite", ".sqlite-shm", ".sqlite-wal")
                if one == ".git" or path.suffix in (".log", *store):
                    continue
                found[str(inside / one)] = (
                    os.readlink(path) if path.is_symlink() else path.read_bytes()
                )
            if (root / ".git").exists():
                found[f"{inside}:head"] = git(
                    root, "status", "--porcelain=v2", "--branch"
                )
            if (root / ".git").is_dir():
                found[f"{inside}:refs"] = git(root, "for-each-ref")
                found[f"{inside}:trees"] = sorted(
                    one.read_text() for one in root.glob(".git/worktrees/*/gitdir")
                )
        return found

    # --- what T3 does

    def t3(self, name: str, what: str, about: Mapping[str, str]) -> Any:
        if self.mode == "changed":
            return {
                "_tag": "Failure",
                "cause": [{"_tag": "Die", "defect": f"Unknown request tag: {what}"}],
            }
        thread = about["threadId"]
        now = self.row(name, thread)
        if not now:
            return _no("not_found", "The thread was not found.")
        if what == "threadHandoff.cancel":
            self.set(name, thread, handoff=None)
            return {"_tag": "Success", "value": {}}
        self.before()
        if self.mode == "early":
            return None
        if self.ask(
            name,
            "SELECT 1 FROM orchestration_v2_projection_runs WHERE thread_id = ? AND status = 'running'",
            thread,
        ):
            return _no(
                "refused", "The thread is running a turn. Stop it, then move it."
            )
        going = {
            "handoffId": "h1",
            "environmentId": about["environmentId"],
            "label": "other",
        }
        try:
            if self.mode == "refuse":
                raise ValueError("Not today.")
            self.set(name, thread, handoff=going | {"state": "departing"})
            with self.one:  # T3 locks a repository while it works on it.
                new = self._carry(
                    name, thread, Path(now["worktreePath"]), about["projectId"]
                )
        except ValueError as error:
            self.set(
                name,
                thread,
                handoff=going | {"state": "failed", "lastError": str(error)},
            )
            return _no("refused", str(error))
        done = going | {"state": "departed", "threadId": new}
        if self.mode == "slow":
            threading.Timer(1.5, lambda: self._gone(name, thread, done)).start()
            return None
        self._gone(name, thread, done)
        return None if self.mode == "late" else {"_tag": "Success", "value": done}

    def _gone(self, name: str, thread: str, done: Mapping[str, str]) -> None:
        self.set(name, thread, handoff=done)
        if self.tidy:
            self.clear(name, thread)

    def clear(self, name: str, thread: str) -> None:
        """Somebody deletes the old entry of a thread that has gone. T3 keeps the entry, and nothing of what was in it."""
        now = datetime.now(UTC).isoformat()
        self.set(name, thread, deletedAt=now)
        ask = "UPDATE orchestration_v2_projection_threads SET title = 'Deleted thread', deleted_at = ? WHERE thread_id = ?"
        self.ask(name, ask, now, thread)
        for what in ("messages", "runs", "turn_items"):
            ask = f"DELETE FROM orchestration_v2_projection_{what} WHERE thread_id = ?"
            self.ask(name, ask, thread)

    def _carry(self, name: str, thread: str, folder: Path, project: str) -> str:
        other = "b" if name == "a" else "a"
        if not (folder / ".git").exists():
            raise ValueError("not a git checkout")
        for one in folder.iterdir():
            if (one / ".git").exists() and git(one, "status", "--porcelain"):
                raise ValueError(
                    f"Tracked repository {one.name} has uncommitted changes"
                )
        root = Path(
            self.ask(
                other,
                "SELECT workspace_root FROM projection_projects WHERE project_id = ?",
                project,
            )[0][0]
        )
        branch, own = (
            git(folder, "branch", "--show-current"),
            self.base / f"pack-{thread}",
        )
        shutil.copy(git(folder, "rev-parse", "--absolute-git-dir") + "/index", own)
        staged = git(
            folder, "commit-tree", git(folder, "write-tree"), "-p", "HEAD", "-m", "s"
        )
        git(folder, "add", "--all", GIT_INDEX_FILE=str(own))
        tree = git(folder, "write-tree", GIT_INDEX_FILE=str(own))
        whole = git(folder, "commit-tree", tree, "-p", staged, "-p", "HEAD", "-m", "w")
        git(root, "fetch", "-q", "--no-tags", str(folder), "HEAD")
        git(folder, "update-ref", "refs/t3code/x", whole)
        git(root, "fetch", "-q", "--no-tags", str(folder), "refs/t3code/x")
        git(folder, "update-ref", "-d", "refs/t3code/x")
        there = (
            self.home(other)
            / ".t3/worktrees"
            / root.name
            / (branch.replace("/", "-") or "no-branch")
        )
        if there.exists():
            there = there.with_name(f"{there.name}-again")
        tip = git(folder, "rev-parse", "HEAD")
        used = f"branch refs/heads/{branch}" in git(
            root, "worktree", "list", "--porcelain"
        )
        if used or not branch:
            git(root, "worktree", "add", "-q", "--detach", str(there), tip)
        else:
            git(root, "update-ref", f"refs/heads/{branch}", tip)
            git(root, "worktree", "add", "-q", str(there), branch)
        git(there, "read-tree", "--reset", "-u", whole)
        git(there, "read-tree", staged)
        new = (
            "thread:import:"
            + hashlib.sha256(f"{thread}{time.time()}".encode()).hexdigest()[:32]
        )
        self._enter(other, new, project, there)
        self._tell(name, thread, other, new)
        return new

    def _tell(self, name: str, thread: str, other: str, new: str) -> None:
        """The conversation in the order in which T3 0.1.17 gives it on, with its own times."""
        said = self.ask(
            name,
            "SELECT message_id, role, created_at, payload_json FROM orchestration_v2_projection_messages"
            " WHERE thread_id = ? ORDER BY created_at, rowid",
            thread,
        )
        said.sort(key=lambda one: one[0] in self.loose)
        rows = [
            (role, at, json.loads(about)["text"])
            for _, role, at, about in said
            if "notification" not in json.loads(about)
        ]
        if self.reports:
            now = datetime.now(UTC).isoformat()
            last = {role: at for at, (role, _, _) in enumerate(rows)}
            rows[min(last.values(), default=0) : 0] = [
                # It adds them to a list that has the newest first, and turns that round.
                ("assistant", now, one)
                for one in reversed(self.reports)
            ]
        for number, (role, at, text) in enumerate(rows):
            # It cuts a text after 200,000 characters, as JavaScript counts them.
            text = text.encode("utf-16-le")[:400_000].decode("utf-16-le", "ignore")
            # So T3 enters them: as its own, with the old times, and without a picture.
            about: dict[str, Any] = {"text": text, "attachments": []}
            about |= {"createdBy": "user" if role == "user" else "agent", "creationSource": "server"}  # fmt: skip
            self.ask(
                other,
                "INSERT INTO orchestration_v2_projection_messages(message_id, thread_id, role, created_at, updated_at,"
                " payload_json, streaming) VALUES(?, ?, ?, ?, ?, ?, 0)",
                f"{new}:{number:06d}",
                new,
                role,
                at,
                at,
                json.dumps(about),
            )


def _no(reason: str, message: str) -> Any:
    error = {"_tag": "ThreadHandoffError", "reason": reason, "message": message}
    return {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": error}]}


class _Line(BaseHTTPRequestHandler):
    """As much of T3's server as a move needs: a ticket for a signed-in caller, and one WebSocket."""

    def answer(self, what: str, about: Mapping[str, str]) -> Any:
        raise NotImplementedError

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        right = self.headers["authorization"] == "Bearer secret-token"
        body = json.dumps({"ticket": "a/b+c"}).encode()
        self.send_response(200 if right else 401)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        assert "wsTicket=a%2Fb%2Bc" in self.path
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        proof = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        self.wfile.write(
            f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: {proof}\r\n\r\n".encode()
        )
        while head := self.rfile.read(2):
            size = head[1] & 0x7F
            if size == 126:
                size = struct.unpack(">H", self.rfile.read(2))[0]
            mask = self.rfile.read(4)
            body = bytes(x ^ mask[i % 4] for i, x in enumerate(self.rfile.read(size)))
            if head[0] & 0x0F != 1:
                continue
            asked = json.loads(body)
            end = self.answer(asked["tag"], asked["payload"])
            if end is None:
                break  # The line goes dead with the request in it.
            text = json.dumps([{"_tag": "Exit", "requestId": asked["id"], "exit": end}])
            # A sign of life first, then the answer in two pieces, one of them long.
            said = (text + " " * 200).encode()
            self.wfile.write(
                b"\x89\x02hi" + b"\x01\x7e" + struct.pack(">H", 150) + said[:150]
            )
            rest = said[150:]
            self.wfile.write(b"\x80\x7e" + struct.pack(">H", len(rest)) + rest)
        self.close_connection = True


@pytest.fixture
def world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_agent_environment: None
) -> Generator[World]:
    made = World(tmp_path, monkeypatch)
    yield made
    for server in made.servers:
        server.shutdown()
        server.server_close()
    for folder in made.shut:
        folder.chmod(0o700)


def works(folder: Path, branch: str = "fix/it") -> None:
    """The work of `World.thread`, in every state it had."""
    first = next(one for one in (folder / "api", folder) if (one / ".git").exists())
    assert git(first, "log", "-1", "--format=%s").startswith("new in ")
    assert git(first, "status", "--porcelain").splitlines() == [
        "M a.txt",
        "A  s.txt",
        '?? "n w.txt"',
    ]
    assert (first / "a.txt").read_text() == "one\nopen\n"
    assert (git(first, "branch", "--show-current")) == branch


# --- the whole way ------------------------------------------------------------------------------------------------------


def test_a_thread_arrives_with_all_its_work_and_leaves_its_folder_as_it_was(
    world: World,
) -> None:
    project = world.project("shop", "api", "web")
    folder = world.thread(project)
    (folder / "PLAN.md").write_text("lies beside the repositories")
    kept = git(
        project / "web", "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "kept aside"
    )
    git(project / "web", "update-ref", "refs/keep/one", kept)
    notes = world.base / "memory/notes"
    (notes / "sub").mkdir(parents=True)
    (notes / "sub/state.md").write_text(f"goes on from {kept[:9]}")
    (notes / ".env").write_text("KEY=1")
    (notes / ".netrc").write_text("nothing in it tells")
    (notes / ".kube").mkdir()
    (notes / ".kube/config").write_text("its folder tells")
    (notes / "secrets-plan.md").write_text("only a text about it")
    radar.claim_paths(
        world.config, folder / "api", Actor("t1", "claude", True), ["a.txt"]
    )
    files = {
        one: one.read_bytes()
        for one in folder.rglob("*")
        if one.is_file() and ".git" not in one.name
    }

    record = world.go(notes=[notes])

    there = Path(record["arrived"]["folder"])
    works(there)
    assert git(there / "web", "branch", "--show-current") == "fix/it"
    assert (there / "RULES.md").readlink() == world.home(
        "b"
    ) / "Documents/shop/RULES.md"
    assert (there / "PLAN.md").read_text() == "lies beside the repositories"
    assert not (there / "api/ignored").exists()
    assert (
        git(
            world.home("b") / "Documents/shop/web",
            "rev-parse",
            f"refs/keep/moved/{kept}",
        )
        == kept
    )
    assert all(one["right"] and not one["said"] for one in record["arrived"]["repos"])
    assert record["kept"] == {
        f"{notes}/{one}": "such files hold secrets"
        for one in (".env", ".netrc", ".kube/config")
    }
    assert move.address(record).split("\n    ") == [
        f"https://app.t3.codes/threads/env-b/{record['there'].replace(':', '%3A')}",
        f"environmentId env-b, threadId {record['there']}",
    ]
    # Here nothing is lost, and the branch is free for the way back.
    assert {one: one.read_bytes() for one in files} == files
    assert git(folder / "api", "status", "--porcelain").splitlines() == [
        "M a.txt",
        "A  s.txt",
        '?? "n w.txt"',
    ]
    assert (
        git(folder / "api", "branch", "--show-current")
        == ""
        == git(folder / "web", "branch", "--show-current")
    )
    assert not (folder / ".git").exists() and not (folder / ".harness-move").exists()
    assert not _claimed(world, folder / "api")
    for name in "ab":
        for repo in ("api", "web"):
            assert "harness-move" not in git(
                world.home(name) / "Documents/shop" / repo, "for-each-ref"
            )
    assert not list((world.home("b") / ".local/state/agent-harness/arriving").glob("*"))
    assert (world.home() / "t3.log").read_text().count("auth session issue") == 1
    assert (world.home() / "t3.log").read_text().count("auth session revoke") == 1


def _claimed(world: World, folder: Path) -> list[Any]:
    with radar.open_db(world.config, folder, write=False) as db:
        return db.execute("SELECT * FROM claims").fetchall() if db else []


def test_a_single_repository_is_moved_by_t3_itself_and_the_rest_comes_along(
    world: World,
) -> None:
    folder = world.thread(world.project("solo"))
    record = world.go()
    works(Path(record["arrived"]["folder"]))
    works(folder, branch="")
    assert [one["name"] for one in record["arrived"]["repos"]] == ["solo"]


@pytest.mark.parametrize("repos", [(), ("api", "web")])
def test_a_thread_comes_back_and_goes_again(
    world: World, repos: tuple[str, ...]
) -> None:
    world.thread(world.project("shop", *repos))
    record = world.go()
    folder = first = Path()
    for at, name in enumerate("bab", 1):
        world.use(name)
        folder = Path(record["arrived"]["folder"])
        first = folder / "api" if repos else folder
        (first / f"more{at}.txt").write_text("made here")
        git(first, "add", f"more{at}.txt")
        git(first, "commit", "-qm", f"new in stay {at}", "--", f"more{at}.txt")
        if at < 3:
            record = world.go(record["there"], to="a" if name == "b" else "b")
    works(folder)
    assert {"more1.txt", "more2.txt", "more3.txt"} <= {
        one.name for one in first.iterdir()
    }
    # A path from the first stay here, whose folder was left behind, and one that was only ever a link of ours.
    said = {one["path"]: one.get("why") for one in record["arrived"]["paths"]}
    assert len(said) == 3


def test_the_old_path_leads_to_the_new_folder_and_replaces_only_our_own_dead_link(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api"))
    new = world.base / "new"
    new.mkdir()
    home, old = str(world.base / "elsewhere"), world.base / "elsewhere/it"

    def lead(goal: Path, path: Path = old) -> dict[str, str]:
        one = {"path": str(path), "home": home}
        return move_there._lead_here(one, goal)  # pyright: ignore[reportPrivateUsage]

    assert lead(folder) == {"path": str(old), "home": home}
    assert old.readlink() == folder
    assert lead(new)["why"] == "something else is there"
    # Ours is what our own record says, once its folder is gone. A name that looks like ours says nothing.
    gone = world.base / "shop_moved/gone"
    old.unlink()
    old.symlink_to(gone)
    assert lead(new)["why"] == "something else is there"
    arrived = move_there.state() / "arrived"
    arrived.mkdir()
    row = {"path": str(old), "home": home}
    move_there.write(arrived / "one.json", {"folder": str(gone), "paths": [row]})
    assert "why" not in lead(new)
    assert old.readlink() == new
    # It still stands, and its thread has gone on to another machine since.
    move_there.write(arrived / "two.json", {"folder": str(new), "paths": [row]})
    assert lead(folder)["why"] == "something else is there"
    (move_there.state() / "moves").mkdir()
    left = {"folder": str(new), "stage": "done"}
    move_there.write(move_there.state() / "moves/two.json", left)
    assert "why" not in lead(folder)
    # The home folder can be a link, and then one folder has two names.
    (world.base / "alias").symlink_to(world.base)
    for one in ("arrived", "moves"):
        file = move_there.state() / one / "two.json"
        alias = {"folder": str(world.base / "alias/new")}
        move_there.write(file, move_there.read(file) | alias)
    old.unlink()
    old.symlink_to(new)
    assert "why" not in lead(folder)
    # Seen from where the link lies, not from where we stand.
    old.unlink()
    (world.base / "foo_moved").mkdir()
    old.symlink_to("../foo_moved")
    assert lead(folder)["why"] == "something else is there"
    old.unlink()
    # A home folder with another name here: the same place in our own one, which the thread may see under both names.
    home = "/proc/other"
    told = lead(folder, Path("/proc/other/.t3/worktrees/shop/it"))
    assert told["at"] == str(world.home() / ".t3/worktrees/shop/it")
    assert Path(told["at"]).readlink() == folder
    assert "leads to the new folder as" in move_there.old_paths([told])[0]


def test_two_threads_go_at_the_same_moment(world: World) -> None:
    project = world.project("shop", "api", "web")
    world.thread(project, "t1", "fix/one")
    world.thread(project, "t2", "fix/two")
    found: dict[str, move.Record] = {}

    def go(thread: str) -> None:
        found[thread] = world.go(thread)

    both = [threading.Thread(target=go, args=(t,)) for t in ("t1", "t2")]
    for one in both:
        one.start()
    for one in both:
        one.join(60)
    folders = {found[t]["arrived"]["folder"] for t in ("t1", "t2")}
    assert len(folders) == 2
    works(Path(found["t1"]["arrived"]["folder"]), "fix/one")
    works(Path(found["t2"]["arrived"]["folder"]), "fix/two")


def test_a_folder_that_somebody_just_makes_over_there_does_not_stop_it(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api"))
    other = world.home("b") / "Documents/shop/api"
    git(other, "worktree", "add", "-qb", "new", str(world.base / "new"))
    head = other / ".git/worktrees/new/HEAD"
    right = head.read_text()
    head.write_text("0" * 40 + "\n")  # As Git leaves it for a moment.

    def finish() -> None:
        asked = world.base / "asked"
        while not (asked.exists() and "prepare" in asked.read_text()):
            time.sleep(0.05)
        time.sleep(0.6)
        head.write_text(right)

    maker = threading.Thread(target=finish, daemon=True)
    maker.start()
    works(Path(world.go()["arrived"]["folder"]))
    maker.join(5)
    works(folder, branch="")


def test_a_thread_is_moved_once_however_often_somebody_asks(world: World) -> None:
    world.thread(world.project("shop", "api"))
    said: list[str] = []
    together, answered = threading.Barrier(4), threading.Event()

    def ask() -> None:
        together.wait()
        try:
            # As the command does it, which stays at it until the thread has gone.
            with move.at_it(world.config, "t1"):
                move.begin(world.config, "b", "t1", [])
                said.append("")
                answered.wait(20)
        except No as no:
            said.append(str(no))
        if len(said) == 4:
            answered.set()

    many = [threading.Thread(target=ask) for _ in range(4)]
    for one in many:
        one.start()
    for one in many:
        one.join(20)
    assert sorted(said) == ["", *["This thread is already being moved."] * 3]
    # Whoever asked is dead, so it can be asked again at once.
    (record,) = move.records(world.config)
    assert record["stage"] == "asked"
    works(Path(world.go()["arrived"]["folder"]))


def test_what_another_move_has_only_brought_is_not_there_yet(world: World) -> None:
    """Both threads name one commit. The first one is declined, and the commit still lies there for the second."""
    project = world.project("shop", "api")
    for one in ("t1", "t2"):
        world.thread(project, one, f"fix/{one}")
    kept = git(project / "api", "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "k")
    git(project / "api", "update-ref", "refs/keep/one", kept)
    for one in ("t1", "t2"):
        world.say(one, f"see {kept}")
    first = move.begin(world.config, "b", "t1", [])
    move.send(world.config, first, move.look(world.config, first))
    record = world.go("t2")
    move.back(world.config, first["move"])
    there = Path(record["arrived"]["folder"]) / "api"
    assert git(there, "rev-parse", f"refs/keep/moved/{kept}") == kept


def test_a_branch_is_given_to_one_folder_at_a_time(world: World) -> None:
    repo = world.project("shop", "api") / "api"
    inside, most = list[int](), list[int]()

    def give(*_: Any) -> str:
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.05)
        inside.pop()
        return ""

    world.patch.setattr(move_there, "_give_branch", give)
    row: dict[str, Any] = {"name": "api", "home": str(repo), "commit": "", "named": []}
    jobs = list[threading.Thread]()
    for at in range(3):
        folder = world.base / f"f{at}"
        git(repo, "worktree", "add", "-q", "--detach", str(folder / "api"))
        note = {"kind": "many", "move": f"{at}", "repos": [row]}
        work = (note, world.base / "none", folder, 0)
        jobs.append(threading.Thread(target=move_there._settle, args=work))  # pyright: ignore[reportPrivateUsage]
    for one in jobs:
        one.start()
    for one in jobs:
        one.join(20)
    assert most == [1, 1, 1]


def test_the_paths_before_are_those_of_this_thread_in_this_folder(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    (world.base / "alias").symlink_to(world.base)
    arrived = move_there.state() / "arrived"
    arrived.mkdir()
    same, home = str(world.base / "alias" / folder.relative_to(world.base)), "/x"
    for at, thread, place in (
        (1, "t1", same),
        (3, "t1", same),
        (2, "t1", same),
        (4, "t2", str(folder)),  # Its folder is gone, and T3 has given the name again.
        (5, "t1", str(world.base)),
    ):
        paths = [{"path": f"/x/{at}", "home": home}]
        told = {"at": at, "thread": thread, "folder": place, "paths": paths}
        move_there.write(arrived / f"{at}.json", told)
    record = move.begin(world.config, "b", "t1", [])
    move.look(world.config, record)
    assert [one["path"] for one in record["old"]] == ["/x/3", str(folder)]


def test_a_home_folder_that_is_a_link(world: World) -> None:
    """T3 writes the folder as it was started, Git as it really is, and we may be called with either."""
    folder = world.thread(world.project("shop", "api"))
    link = world.base / "users"
    link.symlink_to(world.home())
    world.set("a", "t1", worktreePath=str(link / folder.relative_to(world.home())))
    notes = link / "memory"
    notes.mkdir()
    (notes / "a.md").write_text("a")
    record = move.begin(world.config, "b", "t1", [notes])
    move.look(world.config, record)
    (row,), (old,) = record["repos"], record["old"]
    assert row["home"] == str(world.home("b") / "Documents/shop/api")
    assert (old["path"], old["home"]) == (record["folder"], str(link))
    assert old["real"] == str(folder)
    move.stays(world.config, record, "only looked")
    world.patch.setenv("HOME", str(link))
    world.config = paths.resolve()
    move.look(world.config, record)
    assert record["repos"][0]["home"] == str(world.home("b") / "Documents/shop/api")


def test_a_branch_without_anything_new_goes_too(world: World) -> None:
    project = world.project("shop", "api")
    folder = world.home() / ".t3/worktrees/shop/t9"
    git(project / "api", "worktree", "add", "-qb", "idle", str(folder / "api"))
    world._enter("a", "t9", f"p:{project}", folder)  # pyright: ignore[reportPrivateUsage]
    record = world.go("t9")
    assert record["arrived"]["repos"] == [
        {
            "name": "api",
            "branch": "idle",
            "commit": git(project / "api", "rev-parse", "main"),
            "open": 0,
            "right": True,
            "said": "",
        }
    ]


@pytest.mark.parametrize("when", ["before", "middle", "after"])
def test_a_line_that_breaks_while_the_thread_arrives_is_asked_again(
    world: World, when: str
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    (world.base / "cut").write_text(f"arrive {when}")
    works(Path(world.go()["arrived"]["folder"]))
    works(folder, branch="")
    assert not (world.base / "cut").exists()


def test_a_repository_that_is_only_read_is_linked_there_too(world: World) -> None:
    project = world.project("shop", "api", "web", "zoo")
    folder = world.thread(project)
    git(project / "zoo", "worktree", "remove", "--force", str(folder / "zoo"))
    (folder / "zoo").symlink_to(project / "zoo")
    there = Path(world.go()["arrived"]["folder"])
    assert (there / "zoo").readlink() == world.home("b") / "Documents/shop/zoo"
    assert (folder / "zoo").is_symlink()


def test_a_thread_that_arrived_works_in_its_project(world: World) -> None:
    world.thread(world.project("shop", "api", "web"))
    there = Path(world.go()["arrived"]["folder"])
    assert radar.canonical_workspace(there) == world.home("b") / "Documents/shop"
    assert radar.MOVED == move_there.MOVED == migration_view.MOVED


def test_a_move_can_be_called_off_while_the_thread_works(world: World) -> None:
    world.thread(world.project("solo"))
    world.turn("t1")
    record = move.begin(world.config, "b", "t1", [])
    threading.Timer(0.3, lambda: command.run(["back", record["move"]])).start()
    with pytest.raises(move.CalledOff):
        move.go(world.config, record["move"], 20, print)
    assert not (world.home() / "told").exists()
    assert (
        "about" not in (world.base / "asked").read_text()
        if (world.base / "asked").exists()
        else True
    )


# --- cut off ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cut",
    [
        "about before",
        "about after",
        "prepare before",
        "prepare middle",
        "prepare after",
    ],
)
def test_a_line_that_breaks_before_the_thread_leaves_changes_nothing(
    world: World, cut: str
) -> None:
    world.thread(world.project("shop", "api", "web"))
    before = world.picture("a"), world.picture("b")
    (world.base / "cut").write_text(cut)
    with pytest.raises(move.Unreached):
        world.go()
    assert (world.picture("a"), world.picture("b")) == before
    works(Path(world.go()["arrived"]["folder"]))


def test_what_could_not_be_taken_back_over_there_is_done_by_the_next_look(
    world: World,
) -> None:
    world.thread(world.project("shop", "api", "web"))
    before = world.picture("a"), world.picture("b")
    world.mode = "refuse"
    world.before = lambda: (
        None if (world.base / "cut").write_text("undo before") else None
    )
    with pytest.raises(No, match=r"everything is as before\. Not today\."):
        world.go()
    assert world.picture("a") == before[0]
    assert world.picture("b") != before[1] or list(
        (world.home("b") / ".local/state/agent-harness/arriving").iterdir()
    )
    assert move.records(world.config)[0]["stage"] == "back"
    move.bring_to_an_end(world.config)
    assert (world.picture("a"), world.picture("b")) == before
    assert move.records(world.config)[0]["stage"] == "stayed"


def _deaf(world: World, *jobs: str) -> list[str]:
    """The other machine does not hear these jobs, for as long as they stand in the list."""
    ask, deaf = move.ask, list(jobs)

    def asked(
        name: str, machine: Any, job: Mapping[str, Any], *args: Any, **more: Any
    ) -> Any:
        if job["do"] in deaf:
            raise move.Unreached("no line")
        return ask(name, machine, job, *args, **more)

    world.patch.setattr(move, "ask", asked)
    return deaf


def test_a_line_that_breaks_after_the_thread_has_left_is_mended_by_the_next_look(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    deaf = _deaf(world, "arrive")
    with pytest.raises(
        move.Incomplete, match="(?s)The thread is on b now: https.*harness move finish"
    ):
        world.go()
    assert move.records(world.config)[0]["stage"] == "gone"
    works(folder, branch="")
    assert "NOT complete" in _shown(capsys)
    deaf.clear()
    (record,) = move.bring_to_an_end(world.config)
    assert record["stage"] == "done"
    works(Path(record["arrived"]["folder"]))


@pytest.mark.parametrize("step", ["send", "_hold", "_start", "_went"])
def test_whoever_dies_in_the_middle_leaves_it_to_the_next_look(
    world: World, step: str
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    before = world.picture("a"), world.picture("b")
    real = getattr(move, step)

    def dies(*args: Any, **more: Any) -> Any:
        if step in ("_hold", "send"):
            real(*args, **more)
        raise KeyboardInterrupt

    world.patch.setattr(move, step, dies)
    with pytest.raises(KeyboardInterrupt):
        world.go()
    world.patch.setattr(move, step, real)
    (record,) = move.bring_to_an_end(world.config)
    if step == "_went":
        assert record["stage"] == "done"
        works(Path(record["arrived"]["folder"]))
        works(folder, branch="")
    else:
        assert (world.picture("a"), world.picture("b")) == before
        works(Path(world.go()["arrived"]["folder"]))


def _killed(at: int, work: Callable[[], object]) -> bool:
    """Do the work in a process of its own, which is gone before its n-th change, or with that file opened and still
    empty. Says whether it came to that."""
    if pid := os.fork():
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        assert code in (0, 9)
        return code == 9
    left = at

    def heard(event: str, args: tuple[Any, ...]) -> None:
        nonlocal left
        # A number is a pipe to Git, not a file.
        file = event == "open" and not isinstance(args[0], int)
        writes = file and args[1] in ("w", "wb")
        looks = {"rev-parse", "--quiet", "status"}
        runs = event == "subprocess.Popen" and not looks & set(args[1])
        if writes or runs or event in ("os.rename", "os.remove", "os.rmdir"):
            left -= 1
            if not left:
                if writes:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                    os.close(os.open(str(args[0]), flags, 0o666))
                os._exit(9)

    sys.addaudithook(heard)
    try:
        work()
        os._exit(0)
    finally:  # Whatever happens, the child may not come back into the tests.
        os._exit(1)


def _state(folder: Path) -> dict[str, object]:
    """Everything about the folder and its repository that holding still touches, leftovers included."""
    found: dict[str, object] = {"files": sorted(os.listdir(folder))}
    for one in (folder / "api", folder):
        if (one / ".git").exists():
            inside = Path(git(one, "rev-parse", "--absolute-git-dir"))
            found[f"{one}"] = (
                (inside / "HEAD").read_text(),
                git(one, "ls-files", "--stage"),
                git(one, "status", "--porcelain=v2"),
                git(one, "for-each-ref"),
                sorted(x for x in os.listdir(inside) if "harness" in x),
            )
    for one in (move_there.NOTE, ".git/info/exclude"):
        found[one] = move_code.read_text(folder / one)
    return found


@pytest.mark.parametrize("top", ["none", "ours", "somebody's"])
def test_killed_at_any_change_the_next_look_puts_everything_back(
    tmp_path: Path, top: str
) -> None:
    """The first move of a folder that stays after all, a later one, whose thread has left, and a folder on top of which
    somebody has a repository of their own."""
    moved = top == "ours"
    home, folder = tmp_path / "api", tmp_path / "t1"
    home.mkdir()
    git(home, "init", "-qb", "main")
    for name in ("both", "gone", "open", "staged"):
        (home / name).write_text("one\n")
    git(home, "add", ".")
    git(home, "commit", "-qm", "first")
    git(home, "worktree", "add", "-qb", "fix/it", str(folder / "api"))
    for name in ("both", "staged", "new"):
        (folder / "api" / name).write_text("staged\n")
        git(folder / "api", "add", name)
    for name in ("both", "open", "other"):
        (folder / "api" / name).write_text("open\n")
    (folder / "api/gone").unlink()
    if moved:
        move_code.cover(
            folder, {"move": "0", "label": "of/0"}, move_code.top_of(folder)
        )
    if top == "somebody's":
        git(folder, "init", "-qb", "own")
        git(folder, "commit", "-q", "--allow-empty", "-m", "own")
        (folder / ".git/info/exclude").write_text("*.log\n/api")
    row = move_code.describe(folder / "api", "many")
    note, before = {"move": "1", "label": "of/1"}, move_code.top_of(folder)
    first = _state(folder)

    def hold() -> None:
        move_code.freeze(row)
        move_code.cover(folder, note, before)

    def loosen(release: bool = moved) -> str:
        move_code.uncover(folder, note, before)
        return move_code.thaw(row, release=release)

    held = loosened = 0
    while _killed(held := held + 1, hold):
        assert (loosen(False), _state(folder)) == ("", first), (
            f"held up to change {held}"
        )
    assert _state(folder) != first
    while _killed(loosened := loosened + 1, loosen):
        assert loosen() == ""
        if moved:
            assert not git(folder / "api", "branch", "--show-current")
            git(folder / "api", "symbolic-ref", "HEAD", "refs/heads/fix/it")
        assert _state(folder) == first, f"loosened up to change {loosened}"
        hold()
    assert held > 10 and loosened > 6


@pytest.mark.filterwarnings("ignore:.*fork")
@pytest.mark.parametrize("disk", ["same", "another"])
def test_killed_at_any_change_the_next_try_completes_the_folder(
    world: World, disk: str
) -> None:
    """The folder as T3 has just made it, and everything that waits for its place: code, a commit that was
    named, things beside the code, and notes that partly lie there already."""
    folder = world.thread(world.project("shop", "api"))
    kept = git(folder / "api", "commit-tree", "HEAD^{tree}", "-m", "kept")
    git(folder / "api", "update-ref", "refs/keep/one", kept)
    world.say("t1", f"see {kept}")
    (folder / "own/deep").mkdir(parents=True)
    (folder / "own/deep/plan.md").write_text("beside")
    notes = world.home("b") / "memory"
    notes.mkdir()
    for name in ("same", "other", "new"):
        (notes / name).write_text("from here")
    record = move.begin(world.config, "b", "t1", [notes, notes / "new"])
    move.send(world.config, record, move.look(world.config, record))
    (notes / "new").unlink()
    (notes / "other").write_text("theirs")
    world.use("b")
    rename = Path.rename

    def moved(self: Path, target: Path) -> Path:
        if "/arriving/" in str(self) and "/arriving/" not in str(target):
            raise OSError(errno.EXDEV, "another disk")
        return rename(self, target)

    if disk == "another":
        world.patch.setattr(Path, "rename", moved)
    note, there = record["note"], world.home() / ".t3/worktrees/shop_moved/it"
    there.mkdir(parents=True)
    kept_as = world.base / "as it was"
    shutil.copytree(world.home(), kept_as, symlinks=True)

    def complete() -> dict[str, Any]:
        return move_there.complete(note, there, "thread:import:1")

    def ends() -> tuple[object, ...]:
        told = complete()
        assert not list((move_there.state() / "arriving").iterdir())
        return told["repos"], told["laid"], world.picture("b")

    whole = ends()
    assert (there / "own/deep/plan.md").read_text() == "beside"
    assert [one["other"] for one in whole[1]] == [1, 0]  # type: ignore[index]
    assert git(there / "api", "rev-parse", f"refs/keep/moved/{kept}") == kept
    at = 0
    while True:
        shutil.rmtree(world.home())
        shutil.copytree(kept_as, world.home(), symlinks=True)
        if not _killed(at := at + 1, complete):
            break
        assert ends() == whole, f"completed up to change {at}"
    assert at > 25


def test_what_somebody_staged_after_a_death_stays_staged(world: World) -> None:
    folder = world.thread(world.project("shop", "api", "web")) / "api"
    row = move_code.describe(folder, "many")
    inside = Path(git(folder, "rev-parse", "--absolute-git-dir"))
    shutil.copy2(inside / "index", inside / "harness-move-index")
    (folder / "later.txt").write_text("staged after it")
    git(folder, "add", "later.txt")
    assert move_code.thaw(row, release=False) == ""
    assert git(folder, "diff", "--cached", "--name-only").split() == [
        "later.txt",
        "s.txt",
    ]
    assert not (inside / "harness-move-index").exists()


def test_a_repository_that_cannot_be_sent_keeps_all_three_here(world: World) -> None:
    folder = world.thread(world.project("shop", "api", "docs", "web"))
    (folder / "web/big.txt").write_text("this one will be missing")
    git(folder / "web", "add", "big.txt")
    git(folder / "web", "commit", "-qm", "with a file that Git has lost")
    blob = git(folder / "web", "rev-parse", "HEAD:big.txt")
    git(folder / "web", "rm", "-q", "big.txt")
    git(folder / "web", "commit", "-qm", "and without it again")
    (world.home() / "Documents/shop/web/.git/objects" / blob[:2] / blob[2:]).unlink()
    before = world.picture("b")
    with pytest.raises(No, match="web: git"):
        world.go()
    assert world.picture("b") == before
    works(folder)
    assert "prepare" not in (world.base / "asked").read_text()
    assert "harness-move" not in git(folder / "web", "for-each-ref")


# --- what T3 says ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "said"),
    [
        ("refuse", "Not today"),
        ("changed", "T3 does not understand the request"),
        ("early", "T3 has not taken the move on"),
    ],
)
def test_if_t3_does_not_move_it_everything_is_as_before(
    world: World, mode: str, said: str
) -> None:
    world.thread(world.project("shop", "api", "web"))
    before = world.picture("a"), world.picture("b")
    world.mode = mode
    world.patch.setattr(move, "_NOTICE_S", 0.5)
    with pytest.raises(No, match=said):
        world.go()
    assert (world.picture("a"), world.picture("b")) == before
    assert not world.row("a", "t1").get("handoff")
    assert (world.home() / "t3.log").read_text().count("revoke") >= 1
    record = move.records(world.config)[0]
    assert (record["stage"], said in record["why"]) == ("stayed", True)


@pytest.mark.parametrize("mode", ["late", "slow"])
def test_t3s_own_state_counts_if_its_answer_is_lost(world: World, mode: str) -> None:
    world.thread(world.project("shop", "api", "web"))
    world.mode = mode
    works(Path(world.go()["arrived"]["folder"]))


def test_what_was_written_again_in_the_second_it_was_staged_is_seen(
    tmp_path: Path,
) -> None:
    """The size is the same too. Then only the time of its index tells Git to look into the file. A `git status` before the
    look would hide a fault here, as it puts the index in order."""
    git(tmp_path, "init", "-qb", "main")
    # The one time of a file that nobody can set.
    git(tmp_path, "config", "core.trustctime", "false")
    file, now = tmp_path / "a.txt", int(time.time()) - 5
    file.write_text("one\n")
    os.utime(file, (now, now))
    git(tmp_path, "add", "a.txt")
    os.utime(tmp_path / ".git/index", (now, now))
    file.write_text("two\n")
    os.utime(file, (now, now))
    assert git(tmp_path, "show", f"{move_there.work_tree(tmp_path)}:a.txt") == "two"


def test_a_message_in_the_last_second_goes_first(world: World) -> None:
    world.thread(world.project("shop", "api", "web"))

    def speak() -> None:
        world.before = lambda: None
        world.turn("t1")
        threading.Timer(1.2, lambda: world.turn("t1", "completed")).start()

    world.before = speak
    works(Path(world.go()["arrived"]["folder"]))
    assert "The thread got a message in the meantime. That goes first." in world.asked


def test_a_turn_that_is_over_at_once_goes_first_too(world: World) -> None:
    """T3 has refused because of it, and by the time somebody asks T3 again it has ended."""
    world.thread(world.project("shop", "api", "web"))
    start = move_t3.start

    def speaks(*asked: Any) -> Any:
        world.patch.setattr(move_t3, "start", start)
        world.turn("t1")
        try:
            return start(*asked)
        finally:
            world.turn("t1", "completed")

    world.patch.setattr(move_t3, "start", speaks)
    works(Path(world.go()["arrived"]["folder"]))
    assert "The thread got a message in the meantime. That goes first." in world.asked


def test_what_t3_refuses_without_a_new_turn_is_not_tried_again(world: World) -> None:
    world.thread(world.project("shop", "api", "web"))
    world.turn("t1", "completed")
    world.mode, asked = "refuse", list[int]()
    world.before = lambda: asked.append(1)
    with pytest.raises(No, match="Not today"):
        world.go()
    assert len(asked) == 1


def test_work_while_it_is_being_sent_starts_it_anew(world: World) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    send, times = move.send, list[int]()

    def slow(*args: Any) -> None:
        send(*args)
        times.append(1)
        if len(times) == 1:
            (folder / "web/late.txt").write_text("came late")

    world.patch.setattr(move, "send", slow)
    there = Path(world.go()["arrived"]["folder"])
    assert (there / "web/late.txt").read_text() == "came late"
    assert len(times) == 2


def test_it_waits_for_a_turn_and_for_a_command_but_not_for_ever(world: World) -> None:
    folder = world.thread(world.project("solo"))
    world.turn("t1")
    with pytest.raises(No, match="did not come to rest in time: it is still working"):
        world.go(wait=0)
    world.turn("t1", "completed")
    world.task("t1", {"kind": "command", "description": "pytest -q"})
    with pytest.raises(No, match=r"a command of it still runs \(pytest -q\)"):
        world.go(wait=0)
    works(folder)


# --- why a thread stays ------------------------------------------------------------------------------------------------------


def _child(world: World) -> None:
    lineage = {"relationshipToParent": "subagent", "parentThreadId": "t9"}
    world.set("a", "t1", lineage=lineage, creationSource="provider")


def _helper(world: World) -> None:
    world.task("t1", {"kind": "subagent", "description": "reads the docs"})


def _rootless(world: World) -> None:
    world.set("a", "t1", worktreePath=None)


def _fenced(world: World) -> None:
    world.set("a", "t1", linkOrigin={"access": "read-only"})


def _crowded(world: World) -> None:
    world._enter("a", "t2", "", Path(world.row("a", "t1")["worktreePath"]))  # pyright: ignore[reportPrivateUsage]
    world.turn("t2")


def _resting(world: World) -> None:
    folder = Path(world.row("a", "t1")["worktreePath"])
    for one in ("t2", "gone", "helper", "old", "older"):
        world._enter("a", one, "", folder)  # pyright: ignore[reportPrivateUsage]
    world.set("a", "gone", handoff={"state": "departed"})
    world.set("a", "helper", lineage={"relationshipToParent": "subagent"})
    world.set("a", "older", archivedAt="x")  # T3 keeps it in two places.
    threads = "orchestration_v2_projection_threads"
    world.ask("a", f"UPDATE {threads} SET archived_at = 'x' WHERE thread_id = 'old'")


def _archived(world: World) -> None:
    threads = "orchestration_v2_projection_threads"
    world.ask("a", f"UPDATE {threads} SET archived_at = 'x' WHERE thread_id = 't1'")


def _put_away(world: World) -> None:
    world.set("a", "t1", archivedAt="x")


def _at_home(world: World) -> None:
    """In the project's own folder, as others are. To archive those would not help."""
    root = world.home() / "Documents/shop"
    world._enter("a", "t2", "", root)  # pyright: ignore[reportPrivateUsage]
    world.set("a", "t1", worktreePath=str(root))


def _locked(world: World) -> None:
    folder = Path(world.row("a", "t1")["worktreePath"])
    locks.acquire_lock(world.config, folder, Actor("t1", "claude", True), "qa-deploy")


def _merging(world: World) -> None:
    repo = Path(world.row("a", "t1")["worktreePath"]) / "web"
    (Path(git(repo, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").write_text("x")


def _signed_out(world: World) -> None:
    (world.home("b") / ".t3/caches/claudeAgent.json").write_text(
        '{"enabled": true, "installed": true, "auth": {"status": "unauthenticated"}}'
    )


def _no_model(world: World) -> None:
    world.set("a", "t1", modelSelection={"instanceId": "claudeAgent", "model": "fable"})


def _no_account(world: World) -> None:
    (world.home("b") / ".t3/caches/claudeAgent.json").unlink()


def _limited(world: World) -> None:
    text = (world.home() / "links.json").read_text()
    (world.home() / "links.json").write_text(text.replace("full-access", "read-only"))


def _unlinked(world: World) -> None:
    (world.home() / "links.json").write_text("[]")


def _homeless(world: World) -> None:
    shutil.rmtree(world.home("b") / "Documents/shop/web")


def _other_work(world: World) -> None:
    repo = world.home("b") / "Documents/shop/web"
    git(repo, "switch", "-qc", "fix/it")
    git(repo, "commit", "-q", "--allow-empty", "-m", "of somebody else")
    git(repo, "switch", "-q", "main")


def _stranger(world: World) -> None:
    repo = world.home("b") / "Documents/shop/web"
    shutil.rmtree(repo)
    repo.mkdir()
    git(repo, "init", "-qb", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "another project")


def _full(world: World) -> None:
    world.patch.setattr(move, "SPARE", 1 << 60)


def _inner(world: World) -> None:
    inner = Path(world.row("a", "t1")["worktreePath"]) / "web/inner"
    inner.mkdir()
    git(inner, "init", "-q")
    git(inner, "commit", "-q", "--allow-empty", "-m", "x")


def _unborn(world: World) -> None:
    inner = Path(world.row("a", "t1")["worktreePath"]) / "web/inner"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "wip.txt").write_text("hours of work")


def _unpushed(world: World) -> None:
    """A submodule that is clean, with a commit that lies only in here."""
    repo = Path(world.row("a", "t1")["worktreePath"]) / "web"
    _submodule(world, repo)
    git(repo / "sub", "commit", "-q", "--allow-empty", "-m", "only here")
    git(repo, "add", "sub")
    git(repo, "commit", "-qm", "with it")


def _hidden(world: World) -> None:
    """Git leaves out the branch of the submodule that has it."""
    repo = Path(world.row("a", "t1")["worktreePath"]) / "web"
    _submodule(world, repo)
    sub = repo / "sub"
    lost = git(sub, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "only here")
    git(sub, "update-ref", "refs/heads/sub/shy", lost)
    names = Path(git(sub, "rev-parse", "--absolute-git-dir")) / "refs/heads/sub"
    (names / "shy").write_text("")


def _shut(world: World) -> None:
    """Of a folder of branches that nobody may open Git says nothing."""
    _hidden(world)
    repo = Path(world.row("a", "t1")["worktreePath"]) / "web"
    names = Path(git(repo / "sub", "rev-parse", "--absolute-git-dir"))
    world.shut.append(names / "refs/heads/sub")
    world.shut[-1].chmod(0)


def _submodule(world: World, repo: Path) -> None:
    source = world.base / "source"
    source.mkdir()
    git(source, "init", "-qb", "main")
    git(source, "commit", "-q", "--allow-empty", "-m", "x")
    file = ("-c", "protocol.file.allow=always")
    git(repo, *file, "submodule", "--quiet", "add", str(source), "sub")
    git(repo, "commit", "-qm", "a submodule")


def _taken_out(world: World) -> None:
    repo = Path(world.row("a", "t1")["worktreePath"]) / "web"
    _submodule(world, repo)
    git(repo, "rm", "-qf", "sub")


def _large(world: World) -> None:
    (Path(world.row("a", "t1")["worktreePath"]) / "web/.gitattributes").write_text(
        "*.bin filter=lfs\n"
    )


@pytest.mark.parametrize(
    ("spoil", "said"),
    [
        (_child, "runs inside its lead's own session"),
        (_helper, "still count as open in T3: reads the docs"),
        (_rootless, "`t3_worktree_handoff` first"),
        (_fenced, "over a limited link"),
        (_crowded, r"has the same folder: title of t2 \(at work\)"),
        (_resting, r"has the same folder: title of t2 \(at rest\)\. It would"),
        (_archived, "The thread is archived"),
        (_put_away, "The thread is archived"),
        (_at_home, "`t3_worktree_handoff` first"),
        (_locked, "holds the lock qa-deploy"),
        (_merging, "web is in the middle of a merge"),
        (_signed_out, "Nobody is signed in to claudeAgent on b"),
        (_no_model, "The model fable is not there"),
        (_no_account, "The account claudeAgent is not set up"),
        (_limited, "T3's link to b is limited"),
        (_unlinked, "T3 here is not linked with b"),
        (_homeless, r"not on b \(web\).*harness move project .*/shop --to b"),
        (_other_work, "web: the branch fix/it on .* holds other work"),
        (_stranger, "web over there is another repository"),
        (_full, "and one to spare"),
        (_inner, "web has another repository inside that can't go along: inner/"),
        (_unborn, "web has another repository inside that can't go along: inner/"),
        (_unpushed, "web: the submodule sub has commits that lie only here"),
        (_hidden, "web: the submodule sub can have .* cannot read the branch sub/shy"),
        (_shut, "web: the submodule sub can have .* cannot read every branch here"),
        (_taken_out, "web has another repository inside"),
        (_large, "web uses Git LFS"),
    ],
)
def test_it_stays_with_a_reason_and_nothing_has_changed(
    world: World, spoil: Callable[[World], None], said: str
) -> None:
    world.thread(world.project("shop", "api", "web"))
    spoil(world)
    before = world.picture("a"), world.picture("b")
    with pytest.raises(No, match=said):
        world.go()
    assert (world.picture("a"), world.picture("b")) == before
    assert not list(
        (world.home("b") / ".local/state/agent-harness").glob("arriv*/[!.]*")
    )


def test_what_stays_behind_is_named_before_the_thread_leaves(world: World) -> None:
    """Each kind is said once. What an earlier move brought for some thread is nobody's warning."""
    folder = world.thread(world.project("shop", "api", "web"))
    web = folder / "web"
    brought = git(web, "commit-tree", "HEAD^{tree}", "-m", "for somebody else")
    git(web, "update-ref", f"refs/keep/moved/{brought}", brought)
    git(web, "commit", "-q", "--allow-empty", "-m", "taken back")
    lost = git(web, "rev-parse", "--short", "HEAD")
    git(web, "reset", "-q", "--hard", "HEAD~1")
    kept = git(web, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "kept")
    # Two of them have the name of its branch. Other work of the project holds the others, and that is no warning.
    for name in "fix-it_saved", "fix/it", "fix/it2", "other":
        git(web, "update-ref", f"refs/keep/{name}", kept)
    # What other machines have sent, or somebody has fetched, is no work of this thread, whatever its branch is called.
    for area in "refs/shared/big/heads", "refs/harness/open":
        sent = git(web, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", area)
        git(web, "update-ref", f"{area}/fix/it", sent)
    _submodule(world, web)
    (web / ".env").write_text("KEY=1")
    (web / "client_secret.json").write_text("{}")
    (web / ".aws").mkdir()
    (web / ".aws/config").write_text("")
    (web / ".env.local.example").write_text("KEY=")
    (folder / "tools").symlink_to(world.base / "tools")
    record = world.go()
    there = Path(record["arrived"]["folder"])
    assert os.readlink(there / "tools") == str(world.base / "tools")
    assert record["left"] == [
        "web: the submodule sub comes there empty, until `git submodule update --init`",
        "web: 2 name(s) of your own work, such as refs/keep/fix/it, hold commits that neither the conversation nor the notes mention. They "
        "stay here",
        "web: 1 earlier state(s) that only the history of this folder (reflog) knows stay here, the newest is "
        f"{lost} “taken back”",
        "web/.aws/config goes along as open work, and such files hold secrets",
        "web/.env goes along as open work, and such files hold secrets",
        "web/client_secret.json goes along as open work, and such files hold secrets",
    ]


def _names(kind: str) -> list[str]:
    """What the tests of the list itself hold for a secret (`HOLDS`) or not (`SHOWN`), so that a new name counts here too."""
    known = runpy.run_path(str(Path(__file__).with_name("test_secret_files.py")))
    return known[kind].split()


def _put(folder: Path, names: Iterable[str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text("nothing in it tells")


def _lies(folder: Path) -> set[str]:
    return {one.name for one in folder.iterdir()} if folder.is_dir() else set()


def test_no_file_that_holds_secrets_by_its_name_goes_or_stays_in_silence(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    holds, shown = _names("HOLDS"), _names("SHOWN")
    folder = world.thread(world.project("shop", "api", "web"))
    notes, web = world.home() / "notes", folder / "web"
    (web / ".gitignore").write_text("/hidden/*\n!/hidden/.gitignore\n")
    places = notes, folder / "beside", web / "open", web / "hidden"
    for one in places:
        _put(one, holds + shown)
    _from_afar(world)
    words = ["thread", "--thread", "t1", "--to", "b", "--notes", str(notes)]
    assert command.run(words) == 0
    out = capsys.readouterr().out
    record = move.records(world.config)[-1]
    there = Path(record["arrived"]["folder"])
    why = "such files hold secrets"
    assert record["kept"] == {
        **{str(at / one): why for at in places[:2] for one in holds},
        **{str(web / "hidden" / one): f"Git ignores it, and {why}" for one in holds},
    }
    assert {one for one in record["left"] if "open work" in one} == {
        f"web/open/{one} goes along as open work, and {why}" for one in holds
    }
    # The first ones are printed, and all are noted.
    for path, reason in [*record["kept"].items()][:10]:
        assert f"- stays here: {path} ({reason})\n" in out
    for one in [one for one in record["left"] if "open work" in one][:10]:
        assert f"- {one}\n" in out
    assert "has to be brought over, by the thread or by a person" in out
    assert _lies(there / "beside") == {*shown} == _lies(world.home("b") / "notes")
    assert _lies(there / "web/open") == {*holds, *shown}
    assert not (there / "web/hidden").exists()
    # The thread hears the first ones, and where all of them are.
    world.use("b")
    told = _session(world, there)
    assert f"{next(iter(record['kept']))} ({why})" in told
    assert f"and {3 * len(holds) - 10} more, all in " in told
    assert "has to be brought over, by you or by a person." in told


def test_what_git_ignores_is_named_on_both_sides(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    web = folder / "web"
    (web / ".gitignore").write_text(".env\nnode_modules\ndata*\n*.log\n")
    # The settings of a person don't hide anything.
    git(web, "config", "status.showUntrackedFiles", "no")
    _put(web, [".env", "large.log"])
    _put(web / "new/deeper", [".env"])
    for one in "node_modules/a", "data", "data2", "data3", "data4", "sub/data5":
        _put(web / one, ["id_rsa"])
    (web / "sub/.env").symlink_to("/nowhere")
    _from_afar(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    record = move.records(world.config)[-1]
    why = "Git ignores it, and such files hold secrets"
    names = ".env", "new/deeper/.env", "sub/.env"
    assert record["kept"] == {str(web / one): why for one in names}
    where = record["note"]["from"]
    # What can be made again stands last.
    line = f"web: 6 folder(s) that Git ignores stay on {where} and were not looked into: data, data2, data3, data4, sub/data5 …"
    assert record["unseen"] == [line]
    assert f"- {line}\n" in capsys.readouterr().out
    world.use("b")
    there = Path(record["arrived"]["folder"])
    told = _session(world, there)
    assert f"{line}." in told and all(f"{web / one} ({why})" in told for one in names)
    assert not list(there.rglob("id_rsa")) and not list(there.rglob(".env"))
    assert (web / "data/id_rsa").exists() and (web / ".env").exists()


@pytest.mark.parametrize("repos", [("api", "web"), ()])
def test_a_change_that_git_was_told_not_to_show_is_named_on_both_sides(
    world: World, capsys: pytest.CaptureFixture[str], repos: tuple[str, ...]
) -> None:
    """People mark the settings of their own machine like that. Git is silent about them from then on."""
    project = world.project("shop", *repos)
    main = project / "web" if repos else project
    names = "local settings.toml", "assumed.toml", "touched.toml", "part.toml"
    for name in names:
        (main / name).write_text("as in the commit\n")
    git(main, "add", "--all")
    git(main, "commit", "-qm", "settings")
    folder = world.thread(project)
    web = folder / "web" if repos else folder
    git(web, "update-index", "--skip-worktree", names[0], names[3])
    git(web, "update-index", "--assume-unchanged", names[1], names[2])
    for name in names[:2]:
        (web / name).write_text("only for this machine\n")
    os.utime(web / names[2], (1, 1))
    # As in a folder that has only a part of the files.
    (web / names[3]).unlink()
    before = git(web, "ls-files", "-v")
    _from_afar(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    record = move.records(world.config)[-1]
    why = "Git was told not to look at it, so the version that Git knows went there"
    assert record["kept"] == {str(web / one): why for one in names[:2]}
    assert "local settings.toml" in capsys.readouterr().out
    # Here it stays as somebody has made it, and so does the mark.
    assert (web / names[0]).read_text() == "only for this machine\n"
    assert git(web, "ls-files", "-v") == before
    world.use("b")
    there = Path(record["arrived"]["folder"])
    told = _session(world, there)
    assert all(f"{web / one} ({why})" in told for one in names[:2])
    lies = there / "web" if repos else there
    assert (lies / names[0]).read_text() == "as in the commit\n"


def test_a_file_that_somebody_names_comes_along_although_git_does_not_show_it(
    world: World,
) -> None:
    """The command has said that it stays, and so it is asked for by its name. With a secret in it, it stays all the same."""
    project = world.project("solo")
    for name in "local.toml", "key.toml":
        (project / name).write_text("as in the commit\n")
    git(project, "add", "--all")
    git(project, "commit", "-qm", "settings")
    folder = world.thread(project)
    git(folder, "update-index", "--skip-worktree", "local.toml", "key.toml")
    (folder / "local.toml").write_text("only for this machine\n")
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    (folder / "key.toml").write_text(secret)
    _from_afar(world)
    named = [
        word for x in ("local", "key") for word in ("--notes", f"{folder}/{x}.toml")
    ]
    assert command.run(["thread", "--thread", "t1", "--to", "b", *named]) == 0
    record = move.records(world.config)[-1]
    assert record["kept"] == {
        f"{folder}/key.toml": "may hold a secret: github secret in line 1"
    }
    world.use("b")
    (laid,) = record["laid"]
    assert laid["other"] == 1
    [mine] = [one for one in Path(laid["beside"]).rglob("*") if one.is_file()]
    assert mine.read_text() == "only for this machine\n"
    told = _session(world, Path(record["arrived"]["folder"]))
    assert laid["beside"] in told and secret not in told


def test_no_name_breaks_a_line_or_an_output(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Linux takes any byte in a name, and a strict output takes only UTF-8."""
    folder = world.thread(world.project("shop", "api", "web"))
    web, notes = folder / "web", world.home() / "notes"
    (web / ".gitignore").write_text("/hidden/*\n!/hidden/.gitignore\n/data*\n")
    odd = os.fsdecode(b"\xff\x80.env"), "a\n- b\x1b[2J.env", "größe.env"
    for at in notes, folder / "beside", web / "open", web / "hidden":
        _put(at, odd)
    _put(web / os.fsdecode(b"data\xff\n"), ["x"])
    _put(web / "hidden", ["plain.txt"])
    _from_afar(world)
    words = ["thread", "--thread", "t1", "--to", "b", "--notes", str(notes)]
    assert command.run(words) == 0
    out = capsys.readouterr().out
    record = move.records(world.config)[-1]
    world.use("b")
    there = Path(record["arrived"]["folder"])
    told = _session(world, there)
    shown = r"\xff\x80.env", r"a\n- b\x1b[2J.env", "größe.env"
    for said in out, told:
        said.encode()
        assert "\x1b" not in said and "\n- b" not in said
    listed = [one for one in out.splitlines() if ".env" in one]
    for name in shown:
        assert len([one for one in listed if name in one]) == 4
        assert name in told
    assert len(listed) == 12 and r"looked into: data\xff\n" in out
    assert r"looked into: data\xff\n." in told
    # What is only said is noted like this too. A file that has to be found keeps its own name.
    for key in ("kept", "left", "unseen", "laid"):
        json.dumps(record[key], ensure_ascii=False).encode()
    assert {one.name for one in (there / "web/open").iterdir()} == {*odd}
    # A harness of before has noted them as they are.
    before: dict[str, Any] = {
        "from": "x",
        "thread": "t",
        "link": "https://x",
        "move": "m1",
        "paths": [],
    }
    before |= {"repos": [], "kept": {f"/n/{odd[0]}\n": "held"}}
    assert r"/n/\xff\x80.env\n (held)" in move_there.hello(before)


def test_a_long_list_is_cut_here_as_it_is_over_there(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api"))
    (folder / "api/.gitignore").write_text("/hidden/*\n")
    names = [f"{n}.env" for n in range(300)]
    _put(folder / "api/hidden", names)
    _put(folder / "api/open", names)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    record = move.records(world.config)[-1]
    whole = world.config.state / "moves" / f"{record['move']}.json"
    assert out.count("- stays here: ") == 10 == out.count(move.GOES_ALONG)
    assert out.count(f"- and 290 more of these, all in {whole}\n") == 2
    noted = json.loads(whole.read_text())
    assert len(noted["kept"]) == 300 == len(noted["left"])


def test_a_project_leaves_every_such_file_here_and_lists_it(world: World) -> None:
    root, holds, shown = _new_project(world), _names("HOLDS"), _names("SHOWN")
    _put(root / "api/open", holds + shown)
    told = move_projects.carry(world.config, root, "b")
    listed = {one for one in told["stays"] if one.startswith("api/open/")}
    assert listed == {f"api/open/{one}" for one in holds}
    assert _lies(world.home("b") / "Documents/new/api/open") == {*shown}


def test_a_place_in_a_row_is_no_name_of_a_thread(world: World) -> None:
    """Threads that were started at once have the same address, and 0, 1, 2 at its end."""
    folder = world.thread(world.project("shop", "api"), "thread:mcp:0a1b:2c3d:1")
    kept = git(folder / "api", "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "kept")
    for name in "other-phase-1", "thread-mcp-0a1b-2c3d-1":
        git(folder / "api", "update-ref", f"refs/keep/{name}", kept)
    said = [one for one in world.go("thread:mcp:0a1b:2c3d:1")["left"] if "own" in one]
    assert len(said) == 1
    assert "1 name(s) of your own work, such as refs/keep/thread-mcp-" in said[0]


def test_stashes_stay_and_the_thread_hears_of_them_before_and_after(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Everybody who works in a repository shares one list. So none is taken along, and no list changes."""

    def stash(repo: Path, text: str) -> str:
        (repo / "a.txt").write_text(text)
        git(repo, "stash", "push", "-qm", text)
        return git(repo, "rev-parse", "refs/stash")

    project = world.project("shop", "api")
    folder = world.thread(project)
    home, there = project / "api", world.home("b") / "Documents/shop/api"
    stash(folder / "api", "mine")
    _commit_all(folder / "api")
    git(home, "switch", "-q", "--detach")
    needed = stash(home, "on no branch")
    git(home, "switch", "-qc", "short")
    stash(home, "on a branch that is gone")
    git(home, "switch", "-q", "main")
    git(home, "branch", "-qD", "short")
    stash(there, "theirs")
    world.say("t1", f"needs {needed}")
    lists = [git(one, "stash", "list") for one in (home, there)]
    _off(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    here, out = move.here(world.config), capsys.readouterr().out
    said = [
        f"api: 1 stash(es) made on your branch stay on {here}: “On fix/it: mine”",
        f"api: 2 stash(es) of other branches stay on {here}",
    ]
    assert f"- {said[0]}\n- {said[1]}\nIf you need one of the stashes, apply" in out
    (record,) = move.records(world.config)
    _click(world, record["project_id"])
    world.use("b")
    ((new,),) = world.ask(
        "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
    )
    told = _session(world, Path(world.row("b", new)["worktreePath"]))
    assert f"{said[0]}. {said[1]}." in told and "before you move" not in told
    assert [git(one, "stash", "list") for one in (home, there)] == lists
    # One whose number was mentioned goes along like any other commit, and nothing else does.
    assert git(there, "for-each-ref", "--format=%(refname)", "refs/keep").split() == [
        f"refs/keep/moved/{needed}"
    ]
    # Without a branch none is the thread's own.
    row = {"name": "api", "path": str(home), "branch": ""}
    assert move_code.stashes(row, "x") == [
        "api: 3 stash(es) of other branches stay on x"
    ]


def test_for_one_repository_the_same_is_asked(world: World) -> None:
    folder = world.thread(world.project("solo"))
    git(folder, "stash", "push", "-qum", "mine")
    # A conflict that a stash left, which is no merge for Git.
    (folder / "a.txt").write_text("another line\n")
    git(folder, "commit", "-qam", "in its way")
    pop = ["git", "-C", str(folder), "stash", "pop"]
    assert subprocess.run(pop, capture_output=True).returncode
    with pytest.raises(No, match="has conflicts that nobody has resolved"):
        world.go()


def test_a_thread_whose_folder_is_not_complete_does_not_move_on(world: World) -> None:
    world.thread(world.project("shop", "api", "web"))
    lock = world.home("b") / "Documents/shop/web/.git/refs/heads/fix/it.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    with pytest.raises(move.Incomplete):
        world.go()
    (record,) = move.records(world.config)
    world.use("b")
    with pytest.raises(
        No, match=f"not complete yet. First: `harness move finish {record['move']}`"
    ):
        world.go(record["there"], to="a")
    lock.unlink()
    assert command.run(["finish", record["move"]]) == 0
    works(Path(world.go(record["there"], to="a")["arrived"]["folder"]))


def test_a_folder_that_git_could_not_finish_is_not_called_complete(
    world: World,
) -> None:
    world.thread(world.project("shop", "api", "web"))
    lock = world.home("b") / "Documents/shop/web/.git/refs/heads/fix/it.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    with pytest.raises(move.Incomplete, match="web: git update-ref failed"):
        world.go()
    lock.unlink()
    (record,) = move.bring_to_an_end(world.config)
    works(Path(record["arrived"]["folder"]))
    assert [one["branch"] for one in record["arrived"]["repos"]] == ["fix/it"] * 2


def test_a_branch_in_use_over_there_is_left_alone(world: World) -> None:
    world.thread(world.project("shop", "api", "web"))
    repo = world.home("b") / "Documents/shop/web"
    git(repo, "switch", "-qc", "fix/it")
    record = world.go()
    assert git(repo, "branch", "--show-current") == "fix/it"
    api, web = record["arrived"]["repos"]
    assert (api["branch"], web["branch"], web["right"]) == ("fix/it", "", True)
    assert "is in use in" in web["said"]
    assert record["used"]


# --- secrets, notes, and what stays behind ------------------------------------------------------------------------------------


def test_a_password_in_the_conversation_is_said_and_never_shown(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.thread(world.project("solo"))
    value = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    world.say("t1", f"take this one: {value}", "user")
    world.say("t1", "thanks")
    world.ask(
        "a",
        "INSERT INTO scheduled_tasks(thread_id, title, enabled) VALUES('t1', 'look every morning', 1)",
    )
    world.set(
        "a", "t1", pullRequests=[{"repository": "o/r", "number": 7, "watching": True}]
    )
    team = world.home() / ".local/state/agent-harness/teams/shop/work.sqlite3"
    team.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(team)) as db:
        db.execute("CREATE TABLE routes(actor TEXT PRIMARY KEY, thread TEXT)")
        db.execute("INSERT INTO routes VALUES('WRITER', 't1')")
        db.commit()
    team.chmod(0o600)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    assert "The conversation goes along with a " in out and "24 Dec" in out
    assert "the team ledger here still has its old address as WRITER" in out
    assert "“look every morning” stays here" in out and "o/r#7 stays here" in out
    everything = out + "".join(
        one.read_text()
        for one in world.base.rglob("*.json")
        if "agent-harness" in str(one)
    )
    assert value not in everything


def _from_afar(world: World) -> None:
    """Notes from the home folder of `a` name a path that can't be made on `b`, as between two real machines."""
    real = move._note  # pyright: ignore[reportPrivateUsage]

    def note(record: move.Record, here: str) -> dict[str, Any]:
        said, home = real(record, here), str(world.home("a"))
        far = [
            "/proc/a" + one.removeprefix(home)
            if Path(one).parent == Path(home)
            else one
            for one in said["notes"]
        ]
        return said | {"home": "/proc/a", "notes": far}

    world.patch.setattr(move, "_note", note)


def test_nothing_gets_its_place_before_t3_has_moved_the_thread(world: World) -> None:
    """Two threads bring the same notes. The one that is taken back takes none of them away from the other."""
    folder = world.thread(world.project("shop", "api"))
    notes = world.home() / "memory"
    notes.mkdir()
    (notes / "plan.md").write_text("of both")
    _from_afar(world)
    before = world.picture("b")
    move.send(
        world.config,
        record := move.begin(world.config, "b", "t1", [notes]),
        move.look(world.config, record),
    )
    now = world.picture("b")
    assert {one for one in now if now[one] != before.get(one)} == {
        "Documents/shop/api:refs",
        "Documents/shop/api:trees",
    }
    work = record["move"]
    world.use("b")
    stage = world.home() / f".local/state/agent-harness/arriving/{work}"
    assert (stage / "notes/0/plan.md").read_text() == "of both"
    lies = world.home() / "memory/plan.md"
    lies.parent.mkdir()
    lies.write_text("of both")
    move_there.undo({"move": work}, None)  # type: ignore[arg-type]
    assert lies.read_text() == "of both"
    assert (
        not stage.exists()
        and world.picture("b")["Documents/shop/api:refs"]
        == (before["Documents/shop/api:refs"])
    )
    works(folder)


def test_a_note_keeps_its_name_and_the_thread_hears_where_it_lies(world: World) -> None:
    """Files that are named one by one: one lies in the thread's own folder, one is there already and is different, and
    one is there already, the same, and can't be executed, as no note can."""
    folder = world.thread(world.project("shop", "api"))
    inside = folder / "api/ignored"
    one, two = world.home() / "one.md", world.home() / "two.md"
    for note in (one, two):
        note.write_text("from here")
    (world.home("b") / "one.md").write_text("theirs")
    (world.home("b") / "two.md").write_text("from here")
    (world.home("b") / "two.md").chmod(0o444)
    _from_afar(world)
    record = move.begin(world.config, "b", "t1", [inside, one, two])
    move.leave(world.config, record, time.monotonic() + 20, print)
    there = Path(record["arrived"]["folder"])
    first, second, third = record["laid"]
    assert (there / "api/ignored").read_text() == "stays\n"
    assert (first["to"], first["other"]) == (str(there / "api/ignored"), 0)
    beside = world.home("b") / f"moved-notes/{record['move']}/1"
    assert (second["other"], second["beside"]) == (1, str(beside))
    assert (beside / "one.md").read_text() == "from here"
    assert (third["to"], third["other"]) == (str(world.home("b") / "two.md"), 0)
    world.use("b")
    told = _session(world, there)
    assert f"/proc/a/one.md lie at {world.home() / 'one.md'}." in told
    assert (
        f"1 of these files were here already and are different. Yours lie in {beside}."
        in told
    )


def test_notes_never_replace_what_lies_there(world: World) -> None:
    world.thread(world.project("solo"))
    notes = world.base / "memory"
    notes.mkdir()
    (notes / "same.md").write_text("same")
    (notes / "mine.md").write_text("from here")
    (notes / "key.md").write_text("ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")
    record = move.begin(world.config, "b", "t1", [notes])
    # Both machines are this one here, so their file has to come between the packing and the laying.
    ask = move.ask

    def asked(
        name: str, machine: Any, job: Mapping[str, Any], *args: Any, **more: Any
    ) -> Any:
        if job["do"] == "prepare":
            (notes / "mine.md").write_text("theirs")
        return ask(name, machine, job, *args, **more)

    world.patch.setattr(move, "ask", asked)
    record = move.leave(world.config, record, time.monotonic() + 20, print)
    (laid,) = record["laid"]
    assert laid["other"] == 1
    assert (notes / "mine.md").read_text() == "theirs"
    assert (Path(laid["beside"]) / "mine.md").read_text() == "from here"
    assert record["kept"] == {
        str(notes / "key.md"): "may hold a secret: github secret in line 1"
    }


# --- a person's click -----------------------------------------------------------------------------------------------------------


def _off(world: World) -> None:
    file = world.home() / ".config/agent-harness/host.toml"
    file.write_text(file.read_text().replace("move_without_click = true\n", ""))


def _click(world: World, project: str) -> None:
    said = world.t3(
        "a",
        "threadHandoff.start",
        {"threadId": "t1", "environmentId": "env-b", "projectId": project},
    )
    assert said["_tag"] == "Success"


def _commit_all(folder: Path) -> None:
    git(folder, "add", "--all")
    git(folder, "commit", "-qm", "new in all")


def test_without_permission_a_person_confirms_and_the_thread_completes_its_folder(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    _off(world)
    with pytest.raises(No, match="There is open work in api"):
        move.card(world.config, move.begin(world.config, "b", "t1", []))
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    _commit_all(folder / "api")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    assert "A person confirms it" in out and 'environmentId "env-b"' in out
    assert "revoke" not in ((world.home() / "t3.log").read_text())
    record = move.records(world.config)[-1]
    assert (record["stage"], world.row("a", "t1").get("handoff")) == ("card", None)
    _click(world, record["project_id"])
    world.use("b")
    (new,) = [
        t
        for (t,) in world.ask(
            "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
        )
    ]
    there = Path(world.row("b", new)["worktreePath"])
    assert not (there / "api").exists()
    for name in ("harness_cli", "json"):
        (there / f"{name}.py").write_text("raise SystemExit('not ours')")
    told = _registered(world, there)
    assert told.startswith("You were moved from ")
    assert (
        "api on fix/it at " in told
        and f"https://app.t3.codes/threads/env-b/{new.replace(':', '%3A')} (environmentId env-b, threadId {new})."
        in told
    )
    assert (there / "api/n w.txt").exists() and (there / "RULES.md").is_symlink()
    assert "You were moved" not in _session(world, there)
    world.use("a")
    (done,) = [
        one for one in move.bring_to_an_end(world.config) if one["stage"] == "done"
    ]
    assert done["there"] == new
    assert not (folder / ".git").exists()


def test_the_owners_permission_counts_at_the_last_moment(world: World) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    before = world.picture("b")
    real = move._hold  # pyright: ignore[reportPrivateUsage]

    def hold(*args: Any) -> None:
        real(*args)
        _off(world)

    world.patch.setattr(move, "_hold", hold)
    with pytest.raises(No, match="has not allowed threads to go to b without a click"):
        world.go()
    world.patch.setattr(move, "_hold", real)
    # A card waits for a person, whoever calls the command that works in the background.
    _commit_all(folder / "api")
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    with pytest.raises(No, match="waits for a person"):
        move.go(world.config, record["move"], 5, print)
    assert not world.row("a", "t1").get("handoff")
    move.back(world.config, record["move"])
    assert world.picture("b") == before


def test_a_card_needs_a_harness_over_there_that_knows_what_to_do(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    _commit_all(folder / "api")
    old = world.base / "tools/harness"
    old.write_text("#!/bin/sh\necho usage; exit 2\n")
    old.chmod(0o700)
    before = world.picture("a"), world.picture("b")
    with pytest.raises(No, match="The harness on b is older than this command"):
        move.card(world.config, move.begin(world.config, "b", "t1", []))
    assert (world.picture("a"), world.picture("b")) == before


def test_the_address_is_where_the_person_sent_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The card names one machine, and in T3 a person can choose another."""
    _commit_all(world.thread(world.project("shop", "api", "web")) / "api")
    _off(world)
    move.card(world.config, move.begin(world.config, "b", "t1", []))
    dark = world.base / "dark"
    dark.touch()
    going = {"handoffId": "h1", "environmentId": "env-c", "label": "c"}
    gone = {"state": "departed", "threadId": "thread:import:77"}
    world.set("a", "t1", handoff=going | gone)
    (done,) = move.bring_to_an_end(world.config)
    assert (done["stage"], done["machine"]) == ("done", "c")
    assert (
        "is on c: https://app.t3.codes/threads/env-c/thread%3Aimport%3A77\n"
        "    environmentId env-c, threadId thread:import:77\n    old address t1\n"
        "    b can't be reached. Something of it still lies there"
    ) in _shown(capsys)
    # The machine that was made ready for nothing is cleared as soon as it answers.
    waits = world.home("b") / ".local/state/agent-harness/arriving"
    assert list(waits.glob("[!.]*"))
    dark.unlink()
    assert "can't be reached" not in _shown(capsys)
    assert not list(waits.glob("[!.]*"))
    # A record of an earlier version has only one environment.
    del done["there_environment"]
    assert "environmentId env-b, threadId" in move.address(done)


def _registered(world: World, folder: Path) -> str:
    """The session-start hook as an agent runs it: the command that the installer writes, in the thread's folder."""
    spec = review_hooks.entry(
        "radar", "SessionStart", world.config.state / "radar", False
    )
    data = {"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(folder)}
    done = subprocess.run(
        spec.entry["hooks"][0]["command"],
        shell=True,
        cwd=folder,
        env={"HOME": str(world.home()), "PATH": os.environ["PATH"]},
        input=json.dumps(data),
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stderr) == (0, "")
    return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


def _session(world: World, folder: Path) -> str:
    data = {"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(folder)}
    return radar.context(
        "SessionStart", data, world.config.state / "radar", config=world.config
    )


def test_a_folder_that_cannot_be_completed_stops_the_thread_loudly(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api"))
    _commit_all(folder / "api")
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    _click(world, record["project_id"])
    world.use("b")
    waiting = world.home() / ".local/state/agent-harness/arriving" / record["move"]
    (waiting / "code").rename(waiting / "hidden")
    (new,) = [
        t
        for (t,) in world.ask(
            "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
        )
    ]
    there = Path(world.row("b", new)["worktreePath"])
    assert (
        "STOP" in (told := _session(world, there))
        and f"harness move finish {record['move']}" in told
    )
    (waiting / "hidden").rename(waiting / "code")
    assert command.run(["finish", record["move"]]) == 0
    assert (there / "api/n w.txt").exists()


def test_a_session_start_never_waits_for_long_and_never_fails(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    _commit_all(folder / "api")
    _off(world)
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    _click(world, record["project_id"])
    world.use("b")
    ((new,),) = world.ask(
        "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
    )
    there = Path(world.row("b", new)["worktreePath"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(move_there, "_HOOK_S", 0.0)
        told = _session(world, there)
    finish = f"`harness move finish {record['move']}` before anything else"
    assert "is being completed right now" in told and finish in told
    # The work goes on without the session, and the command waits for it.
    assert command.run(["finish", record["move"]]) == 0
    assert "Complete: " in capsys.readouterr().out
    assert (there / "api/n w.txt").exists()
    # Whoever died after the last word but one has left the waiting folder. It counts for nothing.
    stage = move_there.state() / f"arriving/{record['move']}"
    stage.mkdir()
    (stage / "note.json").write_text(json.dumps(record["note"]))
    assert "NOT complete" not in _shown(capsys)
    assert command.run(["finish", record["move"]]) == 0
    assert not stage.exists()
    assert _session(world, there).startswith("You were moved from ")

    def slow(*_: Any, **__: Any) -> str:
        raise No("git took too long.")

    world.patch.setattr(move_there, "welcome", slow)
    assert "moved" not in _session(world, there)
    assert "warning moved thread No" in capsys.readouterr().err


def _clicked(world: World) -> tuple[move.Record, Path]:
    """A thread that has just arrived by a click. Its folder is still empty."""
    folder = world.thread(world.project("shop", "api"))
    _commit_all(folder / "api")
    _off(world)
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    _click(world, record["project_id"])
    world.use("b")
    ((new,),) = world.ask(
        "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
    )
    return record, Path(world.row("b", new)["worktreePath"])


def _spoiled(world: World) -> Path:
    """Then Git can't give the branch, so the folder can't be completed."""
    lock = world.home("b") / "Documents/shop/api/.git/refs/heads/fix/it.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    return lock


def test_why_a_folder_is_not_complete_is_kept_when_the_session_is_gone(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    record, there = _clicked(world)
    lock = _spoiled(world)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(move_there, "_HOOK_S", 0.0)
        assert "is being completed right now" in _session(world, there)
    # A second session start begins at once, and takes nothing away from the first.
    assert "NOT complete: api: git update-ref failed" in _session(world, there)
    stage, until = move_there.state() / f"arriving/{record['move']}", 20.0
    while not all(one.read_text() for one in stage.glob("why.*")) and until > 0:
        time.sleep(0.1)
        until -= 0.1
    whys = [one.read_text() for one in stage.glob("why.*")]
    assert len(whys) == 2 and all("api: git update-ref failed" in one for one in whys)
    lock.unlink()
    # Whoever is told to run the command hears all that a session start says.
    capsys.readouterr()
    assert command.run(["finish", record["move"]]) == 0
    told = _session(world, there)
    assert told.startswith("You were moved from ")
    assert capsys.readouterr().out == f"Complete: {there}\n{told}\n"


@pytest.mark.parametrize("how", ["open", "read_text"])
def test_without_a_reason_the_thread_is_still_stopped(world: World, how: str) -> None:
    _, there = _clicked(world)
    _spoiled(world)
    real = getattr(Path, how)

    def full(self: Path, *args: Any, **more: Any) -> Any:
        if self.name.startswith("why"):
            raise OSError(errno.ENOSPC, "no room")
        return real(self, *args, **more)

    world.patch.setattr(Path, how, full)
    told = _session(world, there)
    assert told.startswith("STOP: ") and "NOT complete: OSError. Nothing is" in told


def test_a_folder_that_another_process_has_completed_is_complete(world: World) -> None:
    _, there = _clicked(world)
    late = world.base / "tools/late"
    late.write_text(f'#!/bin/sh\n"{sys.executable}" "$@"; echo too late >&2; exit 1\n')
    late.chmod(0o700)
    world.patch.setattr(sys, "executable", str(late))
    assert _session(world, there).startswith("You were moved from ")


@pytest.mark.parametrize("name", ["checks", ""])
def test_machines_have_the_names_that_people_use(world: World, name: str) -> None:
    def name_here(state: Path) -> str:
        assert state == world.home("a") / ".local/state/agent-harness"
        return name

    # Only this one answer: others in the same process need the rest of it.
    world.patch.setattr(neighbours, "name_here", name_here)
    folder = world.thread(world.project("shop", "api"))
    there = Path(world.go()["arrived"]["folder"])
    world.use("b")
    own = name or socket.gethostname()
    assert _session(world, there).startswith(f"You were moved from {own} to b. Your")
    assert folder.exists()


def test_a_card_reaches_a_thread_below_a_home_folder_that_is_a_link(
    world: World,
) -> None:
    """T3 writes the folder as it was started, and Git as it really is."""
    record, there = _clicked(world)
    (world.base / "alias").symlink_to(world.base)
    ((new,),) = world.ask(
        "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
    )
    named = world.base / "alias" / there.relative_to(world.base)
    world.set("b", new, worktreePath=str(named))
    told = _session(world, named)
    assert told.startswith("You were moved from ") and f"threadId {new})" in told
    assert (there / "api/n w.txt").exists()
    assert command.run(["finish", record["move"]]) == 0


def _started(
    world: World,
    folder: Path,
    title: str,
    thread: str = "t1",
    at: int | None = None,
    files: Sequence[str] = ("b.txt",),
) -> str:
    who = Actor(thread, "claude", True)
    done = work.start_work(
        world.config,
        folder,
        who,
        title=title,
        project_key="EX",
        raw_files=files,
        offline=True,
        now=at,
    )
    return str(done["item"]["id"])


def _work_stores(world: World) -> dict[str, bytes]:
    return {
        str(store.relative_to(world.base)): store.read_bytes()
        for store in world.base.glob("*/.local/state/agent-harness/work/*.sqlite3")
    }


def _open(world: World, folder: Path) -> list[str]:
    return move.open_items(world.config, "t1", folder, move_code.find(folder)[1])[0]


def _closes(world: World, said: str, **words: str) -> None:
    """Run what a sentence names, in its order, as somebody who comes to that machine from outside."""
    world.patch.delenv("T3CODE_THREAD_ID", raising=False)
    for command_ in re.findall("`(harness work --[^`]*)`", said):
        for word, value in words.items():
            command_ = command_.replace(word, value)
        assert workflow.run_work(shlex.split(command_)[2:]) == 0


@pytest.mark.parametrize("repos", [(), ("api", "web")])
def test_open_work_items_stay_and_the_thread_hears_how_to_close_them(
    world: World, capsys: pytest.CaptureFixture[str], repos: tuple[str, ...]
) -> None:
    """The way that is named works: with the commit made over there, on the machine that has the item."""
    project = world.project("shop", *repos)
    folder = world.thread(project)
    file = "api/b.txt" if repos else "b.txt"
    item = _started(world, folder, "Totals per year", files=[file])
    _started(world, folder, "Of somebody else", "t9", files=[file])
    over = _started(world, folder, "Given up", files=[file])
    who = Actor("t1", "claude", True)
    work.done_work(
        world.config,
        folder,
        who,
        work_id=over,
        unverified_close=True,
        unverified_reason="not needed",
    )
    capsys.readouterr()
    before = _work_stores(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    here = move.here(world.config)
    out = capsys.readouterr().out
    said = (
        f"Work item {item} “Totals per year” stays open on {here}. To close it, first bring its new commits there. Then "
        f"run there, and not `harness work done`: `harness work --workspace={project} land {item} --sha=COMMIT "
        "--allow-cross-thread`"
    )
    assert f"- {said}\n" in out and out.count("Totals per year") == 1
    assert "somebody else" not in out and "Given up" not in out
    assert _work_stores(world) == before and all(one[0] == "a" for one in before)

    (record,) = move.records(world.config)
    there = Path(record["arrived"]["folder"])
    world.use("b")
    told = _session(world, there)
    assert "Your work is here" not in told and "Your code is here, complete" in told
    assert (
        "What is open in `harness work` did NOT come along, and it doesn't show here. Don't start it again here, or it "
        f"is open twice. {said}. `ssh {here}` leads there, if this machine knows that name."
    ) in told
    assert _work_stores(world) == before

    # What is said there is done now: the commit goes back, and the command closes the item.
    own, home = (there / "api", project / "api") if repos else (there, project)
    git(own, "commit", "-qm", "finished over there", "--allow-empty")
    git(home, "fetch", "-q", str(own), "HEAD:refs/heads/finished")
    world.use("a")
    _closes(world, said, COMMIT=git(own, "rev-parse", "HEAD"))
    assert not _open(world, folder)


def test_an_item_in_several_repositories_needs_all_its_new_commits_there(
    world: World,
) -> None:
    """`--sha` names one commit. The other repositories are judged as they lie there, and the sentence says so."""
    project = world.project("shop", "api", "web")
    folder = world.thread(project)
    item = _started(world, folder, "Totals", files=["api/b.txt", "web/a.txt"])
    (said,) = _open(world, folder)
    assert said.endswith(
        "That judges one repository by its commit, and the others as they lie there"
    )
    for name, file in ("api", "b.txt"), ("web", "a.txt"):
        repo = project / name
        git(repo, "merge", "-q", "--ff-only", "fix/it")
        (repo / file).write_text(f"made over there in {name}\n")
        git(repo, "add", file)
        git(repo, "commit", "-qm", "made over there")
    commit = git(project / "api", "rev-parse", "HEAD")
    _closes(world, said, COMMIT=commit)
    with work.open_db(world.config, project) as db:
        (row,) = db.execute("SELECT * FROM work_items WHERE id=?", (item,)).fetchall()
    assert row["status"] == "landed" and row["landed_sha"] == commit


@pytest.mark.parametrize(
    ("repos", "beside", "file"),
    [(("api", "web"), "shop/api", "b.txt"), ((), "", "shop/b.txt")],
)
def test_items_are_found_wherever_the_thread_started_them(
    world: World, repos: tuple[str, ...], beside: str, file: str
) -> None:
    """In the project, in one of its repositories, or in the folder around it. Each is closed from there."""
    project = world.project("shop", *repos)
    folder = world.thread(project)
    place = world.home() / "Documents" / beside
    _started(
        world,
        folder,
        "In the project",
        files=[f"{repos[0]}/b.txt" if repos else "b.txt"],
    )
    _started(world, folder / "api" if repos else place, "Elsewhere", files=[file])
    _started(
        world,
        folder / "api" if repos else place,
        "Of somebody else",
        "t9",
        files=[file],
    )
    own, other = _open(world, folder)
    assert "“In the project”" in own and f" --workspace={project} land " in own
    assert "“Elsewhere”" in other and f" --workspace={place} land " in other
    assert "somebody else" not in own + other


def test_several_open_items_are_named_in_one_sentence(world: World) -> None:
    folder = world.thread(world.project("shop"))
    items = [
        _started(world, folder, f"Part {at}", at=1_800_000_000 + at) for at in range(22)
    ]
    (one,) = _open(world, folder)
    assert one.startswith(f"Work items {items[-1]} “Part 21”, ")
    assert one.count("“Part ") == 20 and " and more stay open on " in one
    assert "To close one, " in one and " land ITEM --sha=COMMIT " in one


@pytest.mark.parametrize(
    ("harm", "said"),
    [
        ("ALTER TABLE work_items DROP COLUMN last_review_ref", "“Totals”"),
        ("UPDATE work_items SET landed_on_json='{', files_json='{'", "“Totals”"),
        ("ALTER TABLE work_items RENAME COLUMN title TO name", "“” stays open"),
        ("ALTER TABLE work_items RENAME TO other", "can't be read (OperationalError)"),
    ],
)
def test_a_store_of_another_version_or_with_damage_keeps_no_thread(
    world: World, harm: str, said: str
) -> None:
    """What can be read is named. What can't be read is said, and hides no other store."""
    project = world.project("shop", "api")
    folder = world.thread(project)
    _started(world, folder / "api", "In a repository")
    item = _started(world, folder, "Totals", files=["api/b.txt"])
    with closing(sqlite3.connect(work.db_path(world.config, folder))) as db, db:
        db.execute("PRAGMA legacy_alter_table=ON")
        db.executescript(
            "".join(
                f"DROP TRIGGER {name};"
                for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                )
            )
        )
        db.execute(harm)
    record = world.go()
    assert record["stage"] == "done"
    broken, whole = record["items"]
    assert said in broken and "“In a repository” stays open on" in whole
    assert (item in broken) == ("can't be read" not in said)


def test_items_that_cannot_be_read_do_not_keep_the_thread(world: World) -> None:
    folder = world.thread(world.project("shop"))
    _started(world, folder, "Totals")
    store = work.db_path(world.config, folder)
    store.write_bytes(b"no database, but long enough to look at" * 40)
    record = world.go()
    assert record["stage"] == "done"
    place, here = world.home() / "Documents/shop", move.here(world.config)
    assert record["items"] == [
        f"The work items of {place} can't be read (DatabaseError), so one of this thread can still be open on {here}"
    ]


def test_a_folder_that_is_completed_here_names_this_machine_too(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    record, _ = _clicked(world)
    repo = world.home() / "Documents/shop/api"
    git(repo, "switch", "-qc", "fix/it")
    git(repo, "commit", "-q", "--allow-empty", "-m", "of somebody else")
    git(repo, "switch", "-q", "main")
    assert command.run(["finish", record["move"]]) == 0
    assert "the branch fix/it on b holds other work" in capsys.readouterr().out


def test_a_note_that_was_held_back_is_named_with_the_reason_on_both_machines(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.thread(world.project("shop", "api"))
    held, plan = world.home() / "key.md", world.home() / "plan.md"
    held.write_text("first\nghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")
    plan.write_text("go on")
    _from_afar(world)
    why = f"{held} (may hold a secret: github secret in line 2)"
    notes = ["--notes", str(held), "--notes", str(plan)]
    assert command.run(["thread", "--thread", "t1", "--to", "b", *notes]) == 0
    assert f"- stays here: {why}" in capsys.readouterr().out
    record = move.records(world.config)[-1]
    assert [one["from"] for one in record["laid"]] == ["/proc/a/plan.md"]
    world.use("b")
    assert (world.home() / "plan.md").read_text() == "go on"
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "plan.md lie at" in told and "key.md lie at" not in told
    assert (
        f"These files did NOT come along and still lie on {record['note']['from']}: {why}."
        in told
    )
    assert "A1b2" not in told


def test_many_files_that_were_held_back_do_not_fill_the_greeting(world: World) -> None:
    kept = {f"/n/{at}.pem": "such files hold secrets" for at in range(300)}
    told: dict[str, Any] = {"from": "x", "thread": "t", "link": "https://x"}
    told |= {"repos": [], "paths": []}
    said = move_there.hello(told | {"kept": kept, "move": "m1"})
    assert "/n/9.pem" in said and "/n/10.pem" not in said
    assert f"and 290 more, all in {move_there.state()}/arrived/m1.json" in said


# --- helpers


def _led(world: World, *helpers: str, by: str = "lead") -> None:
    """These threads get a lead, with a folder of its own."""
    world.use("a")
    own = world.base / f"folder-of-{by}"
    own.mkdir()
    world._enter("a", by, "p", own)  # pyright: ignore[reportPrivateUsage]
    lineage = {"relationshipToParent": "subagent", "parentThreadId": by}
    for one in helpers or ("t1",):
        world.set("a", one, lineage=lineage, creationSource="mcp")


def _sent(world: World, name: str = "a") -> list[tuple[str, str]]:
    log = world.home(name) / "sent"
    rows = log.read_text().splitlines() if log.exists() else []
    return [(one[0], one[1]) for one in map(json.loads, rows)]


def test_a_helper_moves_as_it_is_and_both_sides_know_where_the_other_one_is(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api"))
    _led(world)
    world.say("t1", "I have found it.")
    world.say("lead", "my own work")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    record = move.records(world.config)[-1]
    # It is the thread itself that went, with its own conversation, and nothing was made or put away for that.
    assert world.row("a", "t1")["handoff"]["state"] == "departed"
    names = "SELECT thread_id FROM orchestration_v2_projection_threads"
    assert sorted(world.ask("a", names)) == [("lead",), ("t1",)]
    ((to, news),) = _sent(world)
    assert to == "lead"
    assert "- “title of t1” (here it was t1) is on b: https://app.t3.codes/" in news
    assert f"environmentId env-b, threadId {record['there']}" in news
    assert "`task_status` and `task_cancel` do not reach" in news
    assert "It knows its lead's address, and writes when it is finished" in news
    assert "It was a helper. `task_status`" in out and "NOT told" not in out
    world.use("b")
    there = Path(record["arrived"]["folder"])
    told = _session(world, there)
    assert (
        "Until now you were a helper. Your lead is “title of lead” (environmentId env-a, threadId lead)."
        in told
    )
    assert "So write to it yourself with `t3_thread_send`" in told
    assert "In your last answer you said:\n“I have found it.”" in told
    assert (there / "api/n w.txt").read_text() == "new\n"
    assert folder.is_dir()


def test_a_lead_that_moves_its_helper_reads_it_there_and_gets_no_message(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    world.patch.setenv("T3CODE_THREAD_ID", "lead")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    assert "It was a helper. `task_status`" in capsys.readouterr().out
    assert _sent(world) == []


def test_a_helper_that_moves_itself_tells_its_lead_once_it_is_there(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    record = move.begin(world.config, "b", "t1", [])
    move.save(world.config, record, "asked")
    move.go(world.config, record["move"], 20, world.asked.append)
    assert [to for to, _ in _sent(world)] == ["lead"]


@pytest.mark.parametrize("how", ["here", "over there"])
def test_a_lead_that_has_moved_is_told_where_it_is_now(world: World, how: str) -> None:
    """T3 gives the lead's new address. A lead that was always on another machine is named by its thread there."""
    world.thread(world.project("shop", "api"))
    _led(world)
    if how == "here":
        going = {"state": "departed", "environmentId": "env-b", "label": "b"}
        world.set("a", "lead", handoff=going | {"threadId": "lead-there"})
    else:
        lead = {"environmentId": "env-b", "threadId": "lead-there", "title": "Far"}
        world.set("a", "t1", lineage={}, delegatedFrom=lead)
    record = world.go()
    move.tell_leads(world.config, [record])
    assert _sent(world) == []
    ((to, news),) = _sent(world, "b")
    assert to == "lead-there" and "title of t1" in news
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "(environmentId env-b, threadId lead-there)" in told


def test_a_lead_that_cannot_be_told_keeps_nobody_here_and_is_told_later(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    (world.home() / "deaf").touch()
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    assert "The thread is on b: https://" in out
    assert (
        "- its lead “title of lead” was NOT told where it is now: T3 on " in out
        and "did not take a message for it. It is told as soon as that is possible"
        in out
    )
    (world.home() / "deaf").unlink()
    move.bring_to_an_end(world.config)
    move.bring_to_an_end(world.config)
    assert [to for to, _ in _sent(world)] == ["lead"]


@pytest.mark.parametrize(
    ("how", "why"),
    [("archived_at", "it is archived"), ("deleted_at", "it was deleted")],
)
def test_a_helper_hears_that_its_lead_is_gone(world: World, how: str, why: str) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    world.ask(
        "a",
        f"UPDATE orchestration_v2_projection_threads SET {how} = 'x' WHERE thread_id = 'lead'",
    )
    record = world.go()
    move.tell_leads(world.config, [record])
    assert record["untold"] == why and _sent(world) == []
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert f"Nobody can write to it: {why}." in told


def test_a_lead_that_has_left_is_never_called_a_deleted_thread(world: World) -> None:
    """T3 gives that title to each entry that somebody has deleted, and the helper would look for a thread of that name."""
    world.thread(world.project("shop", "api"))
    _led(world)
    there = {"state": "departed", "environmentId": "env-b", "threadId": "new"}
    world.set("a", "lead", handoff=there)
    known = move.lead_of("t1")
    assert known["title"] == "title of lead"
    world.clear("a", "lead")
    # Its number, where nobody has written down its name. Where somebody has, the name stays.
    lead = move.lead_of("t1")
    assert (lead["title"], lead["environment"], lead["thread"]) == ("lead", "env-b", "new")  # fmt: skip
    assert move.where_is(known)["title"] == "title of lead"


def test_a_lead_hears_if_nobody_tells_its_helper_who_it_is(world: World) -> None:
    """The greeting over there comes from the harness that is installed there."""
    world.thread(world.project("shop", "api"))
    _led(world)
    (world.home("b") / "old").touch()
    move.tell_leads(world.config, [world.go()])
    ((_, news),) = _sent(world)
    assert "The harness on b is older than this one" in news
    assert "Write to it first, with your own address" in news
    assert "It knows its lead's address" not in news


def test_a_move_is_done_whatever_happens_while_a_lead_is_told(world: World) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    record = world.go()

    def broken(*_: object) -> None:
        raise sqlite3.OperationalError

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(move, "where_is", broken)
        move.tell_leads(world.config, [record])
    assert record["untold"] and _sent(world) == []
    move.bring_to_an_end(world.config)
    assert [to for to, _ in _sent(world)] == ["lead"]


def test_a_helper_without_a_line_back_hears_that_it_cannot_write(world: World) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    (world.home("b") / "links.json").write_text("[]")
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "You can't write to it either, as T3 here is not linked" in told


def test_a_helper_that_has_to_stay_is_as_before_and_nobody_is_told(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api"))
    _led(world)
    before = world.picture("a")
    world.mode = "refuse"
    with pytest.raises(No, match="Not today"):
        world.go()
    after = world.picture("a")
    assert before == after and folder.is_dir()
    assert not move.records(world.config)[-1].get("untold")
    move.bring_to_an_end(world.config)
    assert _sent(world) == []
    world.mode = "good"
    world.go()


@pytest.mark.parametrize("repos", [(), ("api", "web")])
def test_a_helper_in_the_folder_of_its_lead_goes_once_its_lead_has_gone(
    world: World, repos: tuple[str, ...]
) -> None:
    """T3 gives no folder to a thread that has one, so `t3_worktree_handoff` would be refused."""
    folder = world.thread(world.project("shop", *repos))
    _led(world)
    world.set("a", "lead", worktreePath=str(folder))
    with pytest.raises(No, match="can go once the others have gone") as no:
        world.go()
    assert "t3_worktree_handoff" not in str(no.value)
    world.ask(
        "a",
        "UPDATE orchestration_v2_projection_threads SET project_id = (SELECT project_id FROM"
        " orchestration_v2_projection_threads WHERE thread_id = 't1') WHERE thread_id = 'lead'",
    )
    first = Path(world.go("lead")["arrived"]["folder"])
    record = world.go()
    move.tell_leads(world.config, [record])
    second = Path(record["arrived"]["folder"])
    assert first != second
    one = second / repos[0] if repos else second
    assert (one / "n w.txt").read_text() == "new\n"
    ((to, _),) = _sent(world, "b")
    assert to == world.row("a", "lead")["handoff"]["threadId"]


@pytest.mark.parametrize("where", ["a", "b"])
def test_a_question_to_a_person_is_not_answered_by_a_message_to_its_lead(
    world: World, where: str
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    if where == "b":
        far = {"environmentId": "env-b", "threadId": "lead", "title": "Far"}
        world.set("a", "t1", lineage={}, delegatedFrom=far)
    world.turn("lead")
    world.question("lead", where)
    record = world.go()
    move.tell_leads(world.config, [record])
    assert record["untold"] == "it waits for an answer from a person"
    move.bring_to_an_end(world.config)
    assert _sent(world, where) == []
    world.question("lead", where, "resolved")
    move.bring_to_an_end(world.config)
    ((to, news),) = _sent(world, where)
    assert to == "lead" and "this is not the answer: ask again" in news


def test_a_lead_is_not_told_as_long_as_nobody_can_say_if_it_asks_something(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    record = world.go()
    world.ask("a", "DROP TABLE orchestration_v2_projection_runtime_requests")
    move.tell_leads(world.config, [record])
    assert "list of open questions on" in record["untold"] and _sent(world) == []


def test_a_thread_that_asks_a_person_hears_after_that_that_it_stays(
    world: World,
) -> None:
    """The reason used to be sent at once, and T3 took it for the person's answer."""
    world.thread(world.project("shop", "api"))
    world.turn("t1")
    world.question("t1")
    record = move.begin(world.config, "b", "t1", [])
    seen = list[int]()

    def answered() -> None:
        seen.append(len(_sent(world)))
        world.question("t1", status="resolved")

    person = threading.Timer(1.5, answered)
    person.start()
    with pytest.raises(No, match="did not come to rest in time"):
        move.go(world.config, record["move"], 0.1, world.asked.append)
    person.join()
    ((to, said),) = _sent(world)
    assert seen == [0] and to == "t1" and "You are still here" in said


def test_a_folder_that_is_held_keeps_no_lead_from_hearing_once(world: World) -> None:
    root = world.project("shop", "api")
    folder = world.thread(root)
    world.thread(root, "t2", "fix/t2")
    _led(world, "t1")
    _led(world, "t2", by="other")
    done = [world.go(), world.go("t2")]
    # Another thread has come to work in the old folder, and is on its way right now.
    lock = move._lock(world.config, os.path.realpath(folder), "lock")  # pyright: ignore[reportPrivateUsage]
    with files.exclusive_lock(lock, timeout_s=1):
        move.tell_leads(world.config, done)
        move.bring_to_an_end(world.config)
    move.bring_to_an_end(world.config)
    assert sorted(to for to, _ in _sent(world)) == ["lead", "other"]


def test_a_lead_that_fails_keeps_no_other_one_from_hearing(world: World) -> None:
    root = world.project("shop", "api")
    for name, by in (("t1", "lead"), ("t2", "other")):
        world.thread(root, name, f"fix/{name}")
        _led(world, name, by=by)
    done = [world.go(), world.go("t2")]
    real = move.where_is

    def broken(lead: Mapping[str, Any]) -> dict[str, Any]:
        if lead["first"][1] == "lead":
            raise sqlite3.OperationalError
        return real(lead)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(move, "where_is", broken)
        move.tell_leads(world.config, done)
    assert [to for to, _ in _sent(world)] == ["other"]
    move.bring_to_an_end(world.config)
    assert [to for to, _ in _sent(world)] == ["other", "lead"]


def test_two_commands_that_complete_one_move_tell_its_lead_once(world: World) -> None:
    """The look can be faster than the command that has moved the thread."""
    world.thread(world.project("shop", "api"))
    _led(world)
    record = world.go()
    slower = json.loads(json.dumps(record)) | {"stage": "leaving"}
    move.tell_leads(world.config, [record])
    move.settle(world.config, slower)
    assert (slower["stage"], slower["untold"]) == ("done", "")
    move.bring_to_an_end(world.config)
    assert [to for to, _ in _sent(world)] == ["lead"]


def test_a_lead_that_makes_its_helper_ready_for_a_click_hears_where_it_went(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit_all(world.thread(world.project("shop", "api")) / "api")
    _led(world)
    world.patch.setenv("T3CODE_THREAD_ID", "lead")
    assert command.run(["thread", "--thread", "t1", "--to", "b", "--card"]) == 0
    assert "`harness move` shows its new address" in capsys.readouterr().out
    record = move.records(world.config)[-1]
    # It can take a person days to press it.
    move.save(world.config, record | {"at": time.time() - 200_000})
    _click(world, record["project_id"])
    move.bring_to_an_end(world.config)
    ((to, news),) = _sent(world)
    assert to == "lead" and "https://app.t3.codes/threads/env-b/" in news


def _noted(world: World) -> dict[str, tuple[str, str]]:
    """Who gave the threads of this machine their work, as the desk of a lead reads it here."""
    found = desk.world(world.config.state, "env-a").led
    return {thread: lead for (_, thread), lead in found.items()}


def _launched(world: World) -> None:
    """A thread that stands by itself. Who began it stands nowhere but in its first message."""
    world.say("t1", "Do it", "user", createdBy="agent", senderThreadId="lead")


def test_who_gave_a_thread_its_work_is_noted_before_t3_is_asked(world: World) -> None:
    world.thread(world.project("shop", "api"))
    _launched(world)
    then = list[dict[str, tuple[str, str]]]()
    world.before = lambda: then.append(_noted(world))
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    assert then == [{"t1": ("env-a", "lead")}]
    assert not any("could not be noted" in one for one in _left(world))


def test_who_gave_a_thread_its_work_is_noted_before_a_person_can_click(
    world: World,
) -> None:
    _commit_all(world.thread(world.project("shop", "api")) / "api")
    _launched(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b", "--card"]) == 0
    assert _noted(world) == {"t1": ("env-a", "lead")}


@pytest.mark.parametrize("what", ["T3", "the store"])
def test_a_thread_moves_although_nobody_can_note_who_gave_it_its_work(
    world: World, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    world.thread(world.project("shop", "api"))
    _launched(world)
    if what == "T3":
        sql = "DROP INDEX orchestration_v2_projection_messages_latest_user_idx"
        world.ask("a", sql)
    else:
        (world.config.state / "desk").write_text("somebody's own\n")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    assert world.row("a", "t1")["handoff"]["state"] == "departed"
    (said,) = [one for one in _left(world) if "could not be noted" in one]
    assert f"- {said}" in capsys.readouterr().out.splitlines()


def _left(world: World) -> list[str]:
    return cast(list[str], move.records(world.config)[-1]["left"])


def test_a_lead_whose_command_was_cut_off_hears_where_its_helper_went(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    world.patch.setenv("T3CODE_THREAD_ID", "lead")
    record = world.go()
    assert record["asked_by"] == "lead" and _sent(world) == []
    move.bring_to_an_end(world.config)
    assert [to for to, _ in _sent(world)] == ["lead"]


def test_several_say_who_is_there_and_not_complete_and_who_is_still_on_the_way(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    root = world.project("shop", "api")
    for name in ("t1", "t2"):
        world.thread(root, name, f"fix/{name}")
    _led(world, "t1", "t2")
    lock = _spoiled(world)
    lock.rename(lock.with_name("t1.lock"))
    named = ["thread", "--thread", "t1", "--thread", "t2", "--to", "b"]
    assert command.run(["--json", *named]) == 1
    said = json.loads(capsys.readouterr().out)
    assert [one["stage"] for one in said["moves"]] == ["gone", "done"]
    assert said["stayed"] == {} and "harness move finish" in said["incomplete"]["t1"]
    news = _sent(world)
    assert (
        len(news) == 1 and "t2" in news[0][1] and "(here it was t1)" not in news[0][1]
    )


def test_several_in_words(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    root = world.project("shop", "api")
    for name in ("t1", "t2"):
        world.thread(root, name, f"fix/{name}")
    lock = _spoiled(world)
    lock.rename(lock.with_name("t1.lock"))
    real = move.leave

    def slow(config: Any, record: move.Record, *rest: Any) -> move.Record:
        if record["thread"] == "t1":
            return real(config, record, *rest)
        move.look(config, record)
        move.save(config, record, "leaving")
        return record

    world.patch.setattr(move, "leave", slow)
    named = ["thread", "--thread", "t1", "--thread", "t2", "--to", "b"]
    assert command.run(named) == 1
    out = capsys.readouterr().out
    assert "1 of 2 are on b now." in out and "NOT moved" not in out
    assert "NOT complete: t1\nThe thread is on b now: https://" in out
    assert "“title of t2”:\nT3 is still moving it." in out
    assert "write your last answer" not in out


def test_the_machine_of_a_lead_is_named_as_host_toml_names_it(world: World) -> None:
    """A record can hold T3's own name for a machine, if a person chose another one than the card named."""
    world.thread(world.project("shop", "api"))
    _led(world)
    far = {"environmentId": "env-b", "threadId": "lead", "title": "Far"}
    world.set("a", "t1", lineage={}, delegatedFrom=far)
    record = world.go()
    other = record | {"move": "0" * 12, "machine": "Somebody's PC", "thread": "t0"}
    move.save(world.config, other | {"at": time.time() + 5, "untold": ""})
    move.tell_leads(world.config, [record])
    assert record["untold"] == "" and len(_sent(world, "b")) == 1


def test_a_lead_that_goes_hears_only_of_folders_whose_helpers_are_still_here(
    world: World,
) -> None:
    root = world.project("shop", "api")
    folders = {name: world.thread(root, name, f"fix/{name}") for name in ("t1", "t2")}
    world.thread(root, "lead", "fix/lead")
    lineage = {"relationshipToParent": "subagent", "parentThreadId": "lead"}
    for name in folders:
        world.set("a", name, lineage=lineage, creationSource="mcp")
    world.go("t1")
    left = [one for one in world.go("lead")["left"] if "of its helper" in one]
    assert left == [
        f"the folder of its helper “title of t2” stays here: {folders['t2']}"
    ]


def test_a_lead_that_was_deleted_is_named_and_not_tried_again(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    world.clear("a", "lead")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    # T3 has no name for it any more.
    assert "its lead “lead” was NOT told where it is now: it was deleted\n" in out
    record = move.records(world.config)[-1]
    file = world.config.state / "moves" / f"{record['move']}.json"
    before = file.stat().st_mtime_ns
    move.bring_to_an_end(world.config)
    assert file.stat().st_mtime_ns == before
    # One that has moved is there, also if its old entry here was deleted since.
    there = {"state": "departed", "environmentId": "env-b", "threadId": "lead-there"}
    world.set("a", "lead", handoff=there)
    lead = move.lead_of("t1")
    assert (lead["thread"], lead["why"]) == ("lead-there", "")


def test_a_helper_hears_no_address_that_lacks_the_number_of_the_machine(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    _led(world)
    (world.home() / ".t3/userdata/environment-id").unlink()
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "You can't write to it either" in told


@pytest.mark.parametrize(
    ("thread", "text"), [("--help", "[harness move] x"), ("lead", "do this")]
)
def test_only_news_of_a_move_can_be_told(world: World, thread: str, text: str) -> None:
    with pytest.raises(No, match="no message from the harness"):
        move_there.tell({"thread": thread, "text": text})
    assert _sent(world) == []


def test_several_helpers_go_one_after_the_other_and_the_lead_hears_once(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    root = world.project("shop", "api")
    for one in ("t1", "t2", "t3", "t4"):
        world.thread(root, one, f"fix/{one}")
    _led(world, "t1", "t2", "t3")
    _led(world, "t4", by="other")
    # T3 shows this one as a thread, and it runs inside its lead.
    world.set("a", "t2", creationSource="provider")
    world.turn("t1")
    ends = threading.Timer(1, lambda: world.turn("t1", "completed"))
    ends.start()
    named = [
        part
        for one in ("t1", "t2", "t3", "t4", "t9", "t3")
        for part in ("--thread", one)
    ]
    assert command.run(["thread", *named, "--to", "b"]) == 1
    ends.join()
    said = capsys.readouterr()
    # Whoever still works goes last.
    order = [said.err.index(f"{one}:\n") for one in ("t3", "t4", "t1")]
    assert order == sorted(order)
    assert "3 of 5 are on b now." in said.out
    assert said.out.count("https://app.t3.codes/threads/env-b/") == 3
    assert (
        "NOT moved: t2\n    This helper runs inside its lead's own session" in said.out
    )
    assert "NOT moved: t9\n    T3 on this machine knows no such thread" in said.out
    news = dict(_sent(world))
    assert len(_sent(world)) == 2
    assert "2 of your helpers have moved" in news["lead"]
    assert "(here it was t1)" in news["lead"] and "(here it was t3)" in news["lead"]
    assert "Your helper has moved" in news["other"] and "t4" in news["other"]


def test_ones_own_thread_does_not_go_with_others(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    root = world.project("shop", "api")
    world.thread(root)
    world.thread(root, "t2", "fix/t2")
    world.patch.setenv("T3CODE_THREAD_ID", "t1")
    assert command.run(["thread", "--thread", "t1", "--thread", "t2", "--to", "b"]) == 1
    assert "Move the others first" in capsys.readouterr().err
    assert move.records(world.config) == []


@pytest.mark.parametrize(
    ("ref", "own", "is_own"),
    [
        ("refs/keep/fix-it_saved", "fix/it", True),
        ("refs/keep/pre_fix-it", "fix/it", True),
        ("refs/keep/fix/it/2", "fix/it", True),
        ("refs/keep/sp-123_wip", "SP-123", True),
        ("refs/keep/mcp-launch-0a1b", "mcp:launch:0a1b", True),
        ("refs/keep/0a1b/tip", "0a1b", True),
        ("refs/keep/sp-1234", "SP-123", False),
        ("refs/keep/prefix-it", "fix/it", False),
        ("refs/keep/other", "", False),
    ],
)
def test_a_name_is_the_threads_own_however_its_signs_are_written(
    ref: str, own: str, is_own: bool
) -> None:
    assert move_code.is_named_after(ref, ["", own]) is is_own


SETTLE = "say so in one line, call `t3_thread_organize` with `action: settle`"


@pytest.mark.parametrize("late", ["", "asked", "answered"])
def test_a_thread_that_was_settled_is_asked_to_settle_again(
    world: World, late: str
) -> None:
    """T3 lets everybody who arrives begin a turn. Whoever was needed again since then stays open."""
    world.thread(world.project("shop", "api"))
    _led(world)
    world.set("a", "t1", settledOverride="settled")
    world.say("t1", "I am finished.")
    if late == "asked":
        world.say("t1", "one more thing", "user", "2026-12-24T04:00:00.000Z")

    def answers() -> None:
        """In the last moment, when T3 has been asked already."""
        world.say("t1", "one more", "user", "2026-12-24T04:00:00.000Z")
        world.say("t1", "Next I will do it.", at="2026-12-24T04:01:00.000Z")

    if late == "answered":
        world.before = answers
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert ("Something is OPEN" in told) is (late == "asked")
    assert (SETTLE in told, "action: settle" in told) == (not late, not late)
    assert "Next I will do it." in told or late != "answered"


def test_a_thread_that_is_taken_out_of_settled_while_it_is_sent_stays_open(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    world.set("a", "t1", settledOverride="settled")
    world.say("t1", "I am finished.")
    real = move.send

    def send(*args: Any) -> None:
        real(*args)
        world.set("a", "t1", settledOverride="active")

    world.patch.setattr(move, "send", send)
    record = world.go()
    assert any("taken it out of that" in one for one in world.asked)
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "I am finished." in told and "action: settle" not in told


def test_a_thread_that_came_by_a_click_is_not_asked_to_settle(world: World) -> None:
    """It can have got new work between the command and the click, and nobody here knows."""
    _commit_all(world.thread(world.project("shop", "api")) / "api")
    world.set("a", "t1", settledOverride="settled")
    _off(world)
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    world.set("a", "t1", settledOverride="active")
    _click(world, record["project_id"])
    world.use("b")
    ((new,),) = world.ask(
        "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
    )
    told = _session(world, Path(world.row("b", new)["worktreePath"]))
    assert "You were moved from" in told and "action: settle" not in told


def test_a_fork_is_told_what_stays_here(world: World) -> None:
    world.thread(world.project("shop", "api"))
    world.set(
        "a", "t1", lineage={"relationshipToParent": "fork", "parentThreadId": "x"}
    )
    record = world.go()
    assert any(
        "before this thread was forked stays here" in one for one in record["left"]
    )
    assert record["lead"] == {} and not record.get("untold")


# --- the conversation that arrives, which T3 doesn't order by time


def _long_ago(world: World) -> None:
    """A thread as it was in reality: taken back and cut off without a number, a steer, helpers, and a last answer."""
    old, now = "2026-12-23T12:{:02d}:00.000Z", "2026-12-24T11:{:02d}:00.000Z"
    world.say("t1", "build the tool", "user", old.format(0))
    for at in range(1, 4):
        world.say("t1", f"TAKEN BACK {at}", "user", old.format(at), loose=True)
    world.say("t1", "helper is done", "user", old.format(9), loose=True, notification=1)
    world.say("t1", "cut off by a rest", at="2026-12-24T05:35:00.000Z", loose=True)
    world.say("t1", "move to b", "user", now.format(5))
    world.say("t1", "I look around first.", at=now.format(6))
    world.say("t1", "STEER: be quick", "user", now.format(7))
    world.say(
        "t1", "Released. OPEN: the pull request. I wait for you.", at=now.format(8)
    )
    world.reports = [
        "Subagents this thread started before it moved stayed on the source machine.",
        "## A second part of the reports",
    ]


LAST = (
    "In your last answer you said:\n“Released. OPEN: the pull request. I wait for you.”"
)


def test_the_last_answer_is_said_whatever_t3_puts_behind_it(world: World) -> None:
    world.thread(world.project("shop", "api"))
    _long_ago(world)
    record = world.go()
    world.use("b")
    rows = world.ask(
        "b",
        "SELECT json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages ORDER BY message_id",
    )
    # This is what a session reads there: the end of it is old work.
    assert [text[:9] for (text,) in rows[-4:]] == [
        "## A seco",
        "Subagents",
        "TAKEN BAC",
        "cut off b",
    ]
    told = _session(world, Path(record["arrived"]["folder"]))
    assert LAST in told
    assert "entry 5 of 11 in your conversation" in told
    assert "T3 put 6 entries behind it that are OLDER, reports of your helpers" in told
    assert "OPEN: after" not in told and "TAKEN BACK" not in told


def test_a_thread_that_came_by_a_click_hears_what_it_said_after_it_was_made_ready(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api"))
    _commit_all(folder / "api")
    _off(world)
    world.say("t1", "I make it ready", at="2026-12-24T10:00:00.000Z")
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    _long_ago(world)
    _click(world, record["project_id"])
    world.use("b")
    ((new,),) = world.ask(
        "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
    )
    told = _session(world, Path(world.row("b", new)["worktreePath"]))
    assert LAST in told and "Subagents" not in told and "second part" not in told


def test_reports_of_an_earlier_move_are_no_answer(world: World) -> None:
    world.thread(world.project("shop", "api"))
    world.say("t1", "This is where I stand", at="2026-12-24T11:00:00.000Z")
    world.say("t1", f"{move_there._REPORTS} stayed", at="2026-12-24T11:05:00.000Z")  # pyright: ignore[reportPrivateUsage]
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "In your last answer you said:\n“This is where I stand”" in told


def test_what_nobody_answered_and_a_long_answer_are_said_in_short(world: World) -> None:
    world.thread(world.project("shop", "api"))
    world.say("t1", "a" * 5000 + "END", at="2026-12-24T11:08:00.000Z")
    for at in range(10, 15):
        world.say("t1", f"ask {at}" + "b" * 500, "user", f"2026-12-24T11:{at}:00.000Z")
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "OPEN: after your last answer you were written to 5 time(s)" in told
    assert "nobody has answered yet, the last 4: entry 3 of 24 Dec" in told
    assert "ask 10" not in told and told.count("[…6 more characters") == 4
    assert "OLDER" not in told and "END" not in told
    assert "[…1003 more characters stand in the conversation]" in told


def test_what_came_after_the_last_answer_is_open_and_never_called_old(
    world: World,
) -> None:
    """Also between old entries, and with the reports of helpers behind it. What was taken back is not open."""
    world.thread(world.project("shop", "api"))
    _long_ago(world)
    world.say("t1", "Which one is it?", "user", "2026-12-24T11:09:00.000Z")
    world.say("t1", "Do that", "user", "2026-12-24T11:10:00.000Z", loose=True)
    world.say("t1", "Please answer.", "user", "2026-12-24T11:11:00.000Z", loose=True)
    # Somebody gave this one to the running turn instead of taking it back.
    world.ask(
        "a",
        "INSERT INTO orchestration_v2_projection_turn_items(thread_id, type, payload_json) VALUES(?, ?, ?)",
        "t1",
        "user_message",
        json.dumps({"messageId": f"m{world.count}"}),
    )
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    # Of the 9 behind it, 4 are old, 2 are reports, and one was taken back.
    assert "entry 5 of 14 in your conversation. T3 put 7 entries behind it" in told
    old, _, still = told.partition("OPEN: after your last answer you were ")
    assert "written to 2 time(s), and nobody has answered yet: entry 6 of" in still
    assert "looks the same" not in told and "Do that" not in told
    assert "“Which one is it?”; entry 14 of" in still and "“Please answer.”" in still
    assert "Which one" not in old and "TAKEN BACK" not in told and LAST in old
    assert "Something is OPEN, see below." in old and "end the turn" not in told


def test_a_thread_that_answers_while_it_is_being_sent_is_sent_again(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    world.say("t1", "first", at="2026-12-24T11:00:00.000Z")
    send = move.send

    def late(*job: Any) -> None:
        send(*job)
        if not any("Once more" in one for one in world.asked):
            world.say("t1", "second", at="2026-12-24T11:01:00.000Z")

    world.patch.setattr(move, "send", late)
    record = world.go()
    assert (
        "Once more, because the thread has answered somebody in the meantime."
        in world.asked
    )
    world.use("b")
    assert "In your last answer you said:\n“second”" in _session(
        world, Path(record["arrived"]["folder"])
    )


def test_a_message_that_is_taken_back_while_it_is_being_sent_is_not_open(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    world.say("t1", "first", at="2026-12-24T11:00:00.000Z")
    send = move.send

    def late(*job: Any) -> None:
        send(*job)
        if not any("Once more" in one for one in world.asked):
            world.say("t1", "No, wait", "user", "2026-12-24T11:01:00.000Z", loose=True)

    world.patch.setattr(move, "send", late)
    record = world.go()
    assert (
        "Once more, because somebody has taken a message back in the meantime."
        in world.asked
    )
    world.use("b")
    assert "No, wait" not in _session(world, Path(record["arrived"]["folder"]))


def test_an_answer_in_the_very_last_moment_is_the_last_one(world: World) -> None:
    """After the machine it leaves has looked for the last time, and before T3 takes the thread."""
    world.thread(world.project("shop", "api"))
    world.say("t1", "first", at="2026-12-24T11:00:00.000Z")
    hold = move._hold  # pyright: ignore[reportPrivateUsage]

    def late(*job: Any) -> None:
        hold(*job)
        world.say("t1", "Is it red?", "user", "2026-12-24T11:01:00.000Z")
        world.say("t1", "It is blue.", at="2026-12-24T11:02:00.000Z")

    world.patch.setattr(move, "_hold", late)
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "In your last answer you said:\n“It is blue.”" in told
    assert "OPEN" not in told and "OLDER" not in told


# What arrived, as (role, minute, text), what the greeting says, and what it doesn't.
AT = "2026-12-24T11:{:02d}:00.000Z"
REPORT = "Subagents this thread started before it moved stayed"
STOOD: dict[str, tuple[list[tuple[str, int, str]], dict[str, Any], str, str]] = {
    "new work after an answer that was the end": (
        [("assistant", 1, "Finished."), ("user", 5, "Fix this too.")],
        {"last": AT.format(1)},
        "OPEN: after your last answer you were written to 1 time(s), and nobody has answered yet: entry 2 of",
        "end the turn",
    ),
    "a report with the time of the answer": (
        [("assistant", 1, "Mine."), ("user", 0, "x")]
        + [("assistant", 1, REPORT), ("assistant", 1, "Its second part")],
        {},
        "said:\n“Mine.”",
        "second part",
    ),
    "a report whose beginning stands behind its other parts": (
        [("assistant", 1, "Mine."), ("assistant", 6, "Its second part")]
        + [("assistant", 6, REPORT)],
        {"last": AT.format(1)},
        "said:\n“Mine.”",
        "second part",
    ),
    "an empty answer with the same time": (
        [("assistant", 1, "Mine."), ("assistant", 1, "  ")],
        {"last": AT.format(1)},
        "said:\n“Mine.”",
        "“”",
    ),
    "the last answer did not come along": (
        [("assistant", 1, "Old."), ("user", 9, "And now?")],
        {"last": AT.format(5)},
        "is NOT in your conversation here",
        "Old.",
    ),
    "what came after an answer that did not come along": (
        [("assistant", 1, "Old."), ("user", 9, "And now?")],
        {"last": AT.format(5)},
        "nobody has answered yet: entry 2 of",
        "you said",
    ),
    "nothing of the conversation came along": (
        [],
        {"last": AT.format(5)},
        "is NOT in your conversation here",
        "OPEN",
    ),
    "one was taken back in the moment of the last answer": (
        [("assistant", 5, "Mine."), ("user", 5, "Taken back")],
        {"last": AT.format(5), "withdrawn": [AT.format(5)]},
        "T3 put 1 entries behind it",
        "OPEN",
    ),
    "one was taken back, and one of the same time was not": (
        [("assistant", 1, "Mine."), ("user", 5, "Real"), ("user", 5, "Taken back")],
        {"last": AT.format(1), "withdrawn": [AT.format(5)]},
        "“Real”",
        "Taken back",
    ),
    "nobody has ever answered": (
        [("user", 1, "Begin.")],
        {},
        "OPEN: you were written to 1 time(s)",
        "last answer you",
    ),
}


def _arrived(world: World, rows: list[tuple[str, str, str]], **more: Any) -> str:
    """What the greeting says if these messages have arrived on `b`."""
    world.use("b")
    for number, (role, at, text) in enumerate(rows):
        world.ask(
            "b",
            "INSERT INTO orchestration_v2_projection_messages(message_id, thread_id, role, created_at, payload_json,"
            " streaming) VALUES(?, 'n', ?, ?, ?, 0)",
            f"n:{number:06d}",
            role,
            at,
            json.dumps({"text": text}),
        )
    told: dict[str, Any] = {"from": "a", "old_thread": "o", "thread": "n", "move": "m1"}
    told |= {"link": "", "repos": [], "paths": []}
    return move_there.hello(told | more)


@pytest.mark.parametrize("name", STOOD)
def test_where_a_thread_stood(world: World, name: str) -> None:
    rows, more, says, never = STOOD[name]
    told = _arrived(world, [(a, AT.format(b), c) for a, b, c in rows], **more)
    assert says in told
    assert never not in told


def test_a_time_that_cannot_be_read_costs_nobody_the_greeting_or_the_move(
    world: World,
) -> None:
    world.thread(world.project("shop", "api"))
    world.say("t1", "Mine.", at="2026-12-24T11:00:00.000Z")
    world.say("t1", "odd", at="yesterday")
    world.say("t1", "odd too", "user", at="yesterday", loose=True)
    record = world.go()
    world.use("b")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "In your last answer you said:\n“Mine.”" in told and "odd" not in told


def test_a_greeting_that_failed_is_said_the_next_time(world: World) -> None:
    world.thread(world.project("shop", "api"))
    folder = Path(world.go()["arrived"]["folder"])
    world.use("b")

    def broken(*_: object) -> None:
        raise ValueError

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(move_there, "_stood", broken)
        assert "You were moved" not in _session(world, folder)
    assert "You were moved" in _session(world, folder)
    assert "You were moved" not in _session(world, folder)


def test_a_greeting_with_very_much_to_say_still_has_the_answer_and_what_is_open(
    world: World,
) -> None:
    rows = [("assistant", AT.format(1), "I stand here. " + "a" * 6000)]
    rows += [("user", AT.format(at), f"ask {at} " + "b" * 900) for at in range(2, 9)]
    told = _arrived(
        world,
        rows,
        items=[f"item {at} " + "c" * 300 for at in range(20)],
        stashes=["d" * 300] * 9,
        kept={f"/n/{at}.pem": "such files hold secrets" for at in range(50)},
    )
    assert len(told) < 9000
    assert "I stand here." in told and "ask 8" in told and "item 0" in told
    assert (
        f"[…this list was cut. All of it: {move_there.state()}/arrived/m1.json" in told
    )
    # What is open stands last.
    assert told.rindex("OPEN: ") > told.index("I stand here.")


def test_a_conversation_that_cannot_be_read_there_is_said(world: World) -> None:
    world.thread(world.project("shop", "api"))
    world.say("t1", "first")
    record = world.go()
    world.use("b")
    world.ask("b", "DROP TABLE orchestration_v2_projection_messages")
    told = _session(world, Path(record["arrived"]["folder"]))
    assert "Your code is here, complete" in told
    assert "Go by the times in your conversation" in told


def test_a_move_that_waits_costs_other_sessions_no_git(world: World) -> None:
    repo = world.project("solo")
    other = world.base / "other"
    git(repo, "worktree", "add", "-qb", "own", str(other))
    for at in range(5):
        stage = move_there.state() / f"arriving/{at}"
        stage.mkdir(parents=True)
        row = {"home": str(repo), "commit": git(repo, "rev-parse", "HEAD")}
        note = {"move": f"{at}", "kind": "one", "repos": [row | {"branch": "own"}]}
        move_there.write(stage / "note.json", note)
    world.patch.setattr(move_there, "run_git", pytest.fail)
    for folder in (repo, other, world.base):
        assert move_there.welcome(folder) == ""


def test_a_word_of_welcome_from_an_earlier_version_is_read(world: World) -> None:
    folder = world.home()
    told: dict[str, Any] = {"from": "x", "thread": "t", "link": "https://x"}
    repo = {"name": "x", "branch": "", "commit": "1", "open": 0, "said": ""}
    told |= {
        "repos": [repo | {"stashes": 1, "stashed": [{"commit": "1"}]}],
        "paths": [],
    }
    arrived = move_there.state() / "arrived"
    arrived.mkdir()
    old = told | {"folder": str(folder), "new": True, "notes": ["/a"]}
    move_there.write(arrived / "one.json", old)
    assert "(environmentId env-a, threadId t)." in move_there.welcome(folder)


def test_a_single_repository_that_arrives_by_a_click_is_recognised(
    world: World,
) -> None:
    folder = world.thread(world.project("solo"))
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    world.use("b")
    # Somebody else works on the same commit over there. That is not the thread.
    other = world.home() / "other"
    git(
        world.home() / "Documents/solo",
        "worktree",
        "add",
        "-q",
        "--detach",
        str(other),
        git(folder, "rev-parse", "HEAD"),
    )
    assert "You were moved" not in _session(world, other)
    _click(world, record["project_id"])
    (new,) = [
        t
        for (t,) in world.ask(
            "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
        )
    ]
    there = Path(world.row("b", new)["worktreePath"])
    # Git can also write the way to the repository as seen from the folder.
    inside = git(there, "rev-parse", "--absolute-git-dir")
    (there / ".git").write_text(f"gitdir: {os.path.relpath(inside, there)}\n")
    assert "solo on fix/it at " in _session(world, there)
    works(there)


def test_a_card_for_a_thread_that_was_deleted_can_be_taken_back(world: World) -> None:
    folder = world.thread(world.project("solo"))
    before = world.picture("b")
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    world.ask("a", "DELETE FROM orchestration_v2_projection_threads")
    assert command.run(["back", record["move"]]) == 0
    assert world.picture("b") == before
    works(folder)


def test_something_unforeseen_is_taken_back_too(world: World) -> None:
    world.thread(world.project("shop", "api", "web"))
    before = world.picture("a"), world.picture("b")

    def breaks(*_: Any) -> None:
        raise OSError("no space left, and a value")

    world.patch.setattr(move_code, "cover", breaks)
    with pytest.raises(OSError):
        world.go()
    assert (world.picture("a"), world.picture("b")) == before
    (record,) = move.records(world.config)
    assert (record["stage"], record["why"]) == ("stayed", "OSError")


def test_a_card_for_another_thread_needs_that_one_to_rest(world: World) -> None:
    world.thread(world.project("solo"))
    world.turn("t1")
    before = world.picture("b")
    with pytest.raises(No, match="does not rest: it is still working"):
        move.card(world.config, move.begin(world.config, "b", "t1", []))
    assert world.picture("b") == before
    record = move.begin(world.config, "b", "t1", [])
    assert move.card(world.config, record, own=True)["stage"] == "card"


def test_a_declined_card_leaves_no_trace(world: World) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    _commit_all(folder / "api")
    before = world.picture("a"), world.picture("b")
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    assert world.picture("a") != before[0]
    with pytest.raises(No, match="already being moved"):
        move.begin(world.config, "b", "t1", [])
    assert command.run(["back", record["move"]]) == 0
    assert (world.picture("a"), world.picture("b")) == before
    with pytest.raises(No, match="already gone|is over there|no move"):
        move.back(world.config, "0" * 12)


# --- the command -------------------------------------------------------------------------------------------------------------------


def _shown(capsys: pytest.CaptureFixture[str]) -> str:
    assert command.run([]) == 0
    return capsys.readouterr().out


def test_a_thread_asks_for_itself_and_goes_once_its_turn_is_over(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    world.patch.setenv("T3CODE_THREAD_ID", "t1")
    world.turn("t1")
    started: list[move.Record] = []

    def later(_config: paths.HarnessPaths, record: move.Record, _wait: float) -> None:
        started.append(record)

    world.patch.setattr(move, "hand_over", later)
    assert command.run(["thread", "--to", "b"]) == 0
    assert "as soon as this turn is over" in capsys.readouterr().out
    world.turn("t1", "completed")
    works(
        Path(move.go(world.config, started[0]["move"], 20, print)["arrived"]["folder"])
    )
    works(folder, branch="")


def test_a_thread_that_cannot_go_in_the_background_is_told_why(world: World) -> None:
    world.thread(world.project("solo"))
    record = move.begin(world.config, "b", "t1", [])
    world.mode = "refuse"
    with pytest.raises(No):
        move.go(world.config, record["move"], 20, print)
    assert (
        "You are still here: The thread stays here, and everything is as before. Not today."
        in (world.home() / "told").read_text()
    )


def test_the_command_says_what_is_wrong(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.patch.delenv("T3CODE_THREAD_ID", raising=False)
    assert command.run(["thread", "--to", "b"]) == 1
    assert command.run(["thread", "--to", "mars", "--thread", "t1"]) == 1
    assert (
        command.run(
            ["thread", "--to", "b", "--thread", "t3-" + "thread://v2/env-a/nobody"]
        )
        == 1
    )
    assert command.run(["back", "../../x"]) == 1
    err = capsys.readouterr().err
    assert (
        "Which thread?" in err
        and "knows no machine mars (known: b)" in err
        and "no such thread" in err
    )
    assert "twelve letters and digits" in err


# --- projects -------------------------------------------------------------------------------------------------------------------------


def _new_project(world: World) -> Path:
    root = world.home() / "Documents/new"
    for name in ("api", "web"):
        repo = root / name
        repo.mkdir(parents=True)
        git(repo, "init", "-qb", "main")
        (repo / ".env").write_text("KEY=1")
        (repo / ".env.example").write_text("KEY=")
        (repo / "test.pem").write_text("in the history anyway")
        (repo / ".npmrc").write_text("in the history anyway")
        (repo / "a.txt").write_text("one\n")
        (repo / ".gitignore").write_text("ignored\n.env\nnode_modules\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", f"first of {name}")
        git(repo, "update-ref", "refs/keep/x", "HEAD")
        (repo / "node_modules").mkdir()
        (repo / "node_modules/large").write_text("x")
        git(repo, "worktree", "add", "-qb", "side", str(world.home() / f"side-{name}"))
    (root / "RULES.md").write_text("rules")
    return root


def test_a_project_is_set_up_over_there_and_a_second_time_does_no_harm(
    world: World,
) -> None:
    root = _new_project(world)
    (root / "api/pins.undo").write_text("1234")
    (root / "api/.docker").mkdir()
    (root / "api/.docker/config.json").write_text("{}")
    (root / "api/id_ed25519_sk").write_text("not in the history")
    (root / "api/id_ed25519_sk.pub").write_text("meant to be shown")
    (root / "api/ignored").write_text("large, and no secret")
    (root / "notes.txt").write_text("ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")
    (root / "outside").symlink_to(world.base / "tools")
    other = world.home("b") / "Documents/.arriving/new"
    other.mkdir(parents=True)
    (other / "of somebody").touch()
    # Only names count. What lies in 20 GB of files would take the better part of an hour to search.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(credential_text, "find", pytest.fail)
        told = move_projects.carry(world.config, root, "b")
    there = world.home("b") / "Documents/new"
    assert (told["stood"], told["many"], told["back"]) == (False, True, "ready")
    assert told["stays"] == [
        "api/.env",
        "api/id_ed25519_sk",
        "api/pins.undo",
        "api/.docker/config.json",
        "web/.env",
    ]
    assert (there / "notes.txt").read_bytes() == (root / "notes.txt").read_bytes()
    assert sorted(one.name for one in (there / "api").iterdir()) == [
        ".docker",
        ".env.example",
        ".git",
        ".gitignore",
        ".npmrc",
        "a.txt",
        "id_ed25519_sk.pub",
        "ignored",
        "test.pem",
    ]
    assert git(there / "api", "for-each-ref") == git(root / "api", "for-each-ref")
    assert git(there / "api", "worktree", "list").count("\n") == 0
    assert (there.parent / ".arriving/new/of somebody").exists()
    assert os.readlink(there / "outside") == str(world.base / "tools")
    assert sorted(one.name for one in there.parent.iterdir()) == [
        ".arriving",
        "new",
        "new_moved",
    ]
    (there / "RULES.md").write_text("changed there")
    again = move_projects.carry(world.config, root, "b")
    assert again["stood"] and (there / "RULES.md").read_text() == "changed there"
    assert len(world.ask("b", "SELECT 1 FROM projection_projects")) == 2
    folder = world.thread(root)
    works(Path(world.go()["arrived"]["folder"]))
    works(folder, branch="")


@pytest.mark.parametrize("how", ["cut", "changed"])
def test_a_project_that_does_not_arrive_whole_does_not_arrive(
    world: World, how: str
) -> None:
    root = _new_project(world)
    before = world.picture("b")
    if how == "cut":
        (world.base / "cut").write_text("project middle")
        ask, count = move.ask, list[int]()

        def asked(
            name: str, machine: Any, job: Mapping[str, Any], *args: Any, **more: Any
        ) -> Any:
            count.append(1)
            if len(count) == 2:
                (world.base / "cut").write_text("project middle")
            return ask(name, machine, job, *args, **more)

        (world.base / "cut").unlink()
        world.patch.setattr(move, "ask", asked)
    else:
        real = move_projects._packed  # pyright: ignore[reportPrivateUsage]

        def packed(*args: Any) -> Any:
            git(root / "api", "commit", "-q", "--allow-empty", "-m", "in the meantime")
            return real(*args)

        world.patch.setattr(move_projects, "_packed", packed)
    with pytest.raises(No, match="changed while they were copied|can't be reached"):
        move_projects.carry(world.config, root, "b")
    assert world.picture("b") == before


def test_a_folder_that_only_has_the_name_of_ours_is_left_alone(world: World) -> None:
    project = world.project("shop", "api")
    threads = world.home() / "Documents/shop_moved"
    shutil.rmtree(threads)
    threads.mkdir()
    (threads / "of somebody").touch()
    with pytest.raises(No, match="shop_moved on .* is something else than the empty"):
        move_there._threads_folder(project)  # pyright: ignore[reportPrivateUsage]
    assert [one.name for one in threads.iterdir()] == ["of somebody"]


def test_a_remote_and_a_folder_with_odd_names(world: World) -> None:
    repo = world.project("a #1?\nb")
    (_, *rest) = move_there.worktrees(repo)
    assert move_there.worktrees(repo)[0] == f"worktree {repo}"
    assert rest
    back = move_there._way_back(repo, "b", "/x/50% #1", False)  # pyright: ignore[reportPrivateUsage]
    assert back == "ready"
    assert git(repo, "remote", "get-url", "b") == "ssh://b/x/50%25%20%231"


def test_the_look_shows_what_stands_where(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.project("shop", "api")
    world.project("solo")
    _new_project(world)
    text = _shown(capsys)
    assert "project  here              b" in text
    assert "shop     yes, threads too  yes, threads too" in text
    (world.base / "dark").touch()
    assert "b: b can't be reached" in _shown(capsys)
    table = move_projects.table(world.config)
    assert table["projects"] == ["shop", "solo"]


def test_an_older_python_over_there_is_named(world: World) -> None:
    text = move._START.replace(">=(3,15)", ">=(9,9)")  # pyright: ignore[reportPrivateUsage]
    world.patch.setattr(move, "_START", text)
    machine, _ = move.target(world.config, "b")
    here = f"{sys.version_info[0]}.{sys.version_info[1]}"
    with pytest.raises(No, match=f"Python over there is {here}, and .*host.toml here"):
        move.ask("b", machine, {"do": "look"})


def test_the_wait_for_t3_ends_whatever_else_it_sends(world: World) -> None:
    ours, theirs = socket.socketpair()
    line = object.__new__(move_t3._Line)  # pyright: ignore[reportPrivateUsage]
    line.socket, line.rest = ours, b""
    over = threading.Event()

    def talk() -> None:
        while not over.wait(0.01):
            theirs.sendall(b"\x89\x02hi")

    talker = threading.Thread(target=talk)
    talker.start()
    began = time.monotonic()
    with pytest.raises(move_t3.Lost):
        line.receive(began + 0.4)
    assert time.monotonic() - began < 2
    over.set()
    talker.join(5)
    ours.close()
    theirs.close()


def test_a_store_that_t3_keeps_for_a_moment_is_asked_again(world: World) -> None:
    world.thread(world.project("shop", "api"))
    real, busy = t3_runs.table_reader, [1, 1, 1]

    def reader(*args: Any, **how: Any) -> Any:
        if busy and world.row("a", "t1").get("handoff"):
            busy.pop()
            raise HarnessError("t3_run_source_busy")
        return real(*args, **how)

    world.patch.setattr(t3_runs, "table_reader", reader)
    works(Path(world.go()["arrived"]["folder"]))
    assert not busy


def test_only_the_two_requests_for_a_move_are_ever_sent() -> None:
    source = Path(move_t3.__file__).read_text()
    assert set(move_t3.Ask.__value__.__args__) == {
        "threadHandoff.start",
        "threadHandoff.cancel",
    }
    assert "turnItemId" not in source  # That would answer a card.
    assert source.count('"--scope"') == 2


def test_the_number_of_questions_does_not_grow_with_the_conversation(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    counted: list[int] = []
    for many in (1, 1000):
        for at in range(many):
            world.say("t1", f"look at {at:07x} and {at:040x}")
        calls: list[str] = []
        real = subprocess.Popen

        class Counted(real):  # type: ignore[type-arg, misc]
            def __init__(self, *args: Any, **more: Any) -> None:
                calls.append(str(args[0][0]))
                super().__init__(*args, **more)

        world.patch.setattr(subprocess, "Popen", Counted)
        record = move.begin(world.config, "b", "t1", [])
        move.look(world.config, record)
        world.patch.setattr(subprocess, "Popen", real)
        move.stays(world.config, record, "only looked")
        counted.append(len(calls))
    assert counted[0] == counted[1]
    works(folder)
    assert move_code.ids_in(["abc1234 1234567 xyz"]) == {"1234567", "abc1234"}
