"""A thread goes from one machine to another, with stand-ins for ssh and for T3, and with real Git on both sides.

Each machine is a home folder of its own. The stand-in for T3 speaks T3's line, keeps its store, and moves a folder the
way T3 does: it refuses what T3 refuses, and makes the folder and the thread on the other side.

This is what its tests stand on. They are in `test_move.py`."""

import base64
import hashlib
import json
import os
import runpy
import shutil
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
from typing import Any

import pytest
from tests import t3_tables

from harness_core import (
    move,
    move_there,
    neighbours,
    paths,
    radar,
)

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


def claimed(world: World, folder: Path) -> list[Any]:
    with radar.open_db(world.config, folder, write=False) as db:
        return db.execute("SELECT * FROM claims").fetchall() if db else []


def names_everything(kind: str) -> list[str]:
    """What the tests of the list itself hold for a secret (`HOLDS`) or not (`SHOWN`), so that a new name counts here too."""
    known = runpy.run_path(str(Path(__file__).with_name("test_secret_files.py")))
    return known[kind].split()


def put(folder: Path, names: Iterable[str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text("nothing in it tells")


def lies_there(folder: Path) -> set[str]:
    return {one.name for one in folder.iterdir()} if folder.is_dir() else set()


def from_afar(world: World) -> None:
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


def switched_off(world: World) -> None:
    file = world.home() / ".config/agent-harness/host.toml"
    file.write_text(file.read_text().replace("move_without_click = true\n", ""))


def click(world: World, project: str) -> None:
    said = world.t3(
        "a",
        "threadHandoff.start",
        {"threadId": "t1", "environmentId": "env-b", "projectId": project},
    )
    assert said["_tag"] == "Success"


def commit_all(folder: Path) -> None:
    git(folder, "add", "--all")
    git(folder, "commit", "-qm", "new in all")


def begin_session(world: World, folder: Path) -> str:
    data = {"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(folder)}
    return radar.context(
        "SessionStart", data, world.config.state / "radar", config=world.config
    )


def new_project(world: World) -> Path:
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
