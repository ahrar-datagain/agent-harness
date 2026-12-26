"""What an agent waits for, at the start of a session and after each step: as little work as possible, and never without an answer."""

import asyncio
import ctypes
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import (
    leftovers,
    listener,
    listener_checks,
    listener_cost,
    listener_service,
    listener_work,
    migration_map,
    migration_view,
    parity,
    paths,
    radar,
    sensors,
)
from harness_core.errors import HarnessError
from harness_core.leak import repository

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
SOURCE = Path(radar.__file__).parents[1]


def git(repo: Path, *args: str) -> str:
    own = ("-c", "user.name=t", "-c", "user.email=t@localhost")
    asked = ["git", *own, "-C", str(repo), *args]
    return subprocess.run(asked, check=True, capture_output=True, text=True).stdout


def migration(number: int, parent: str = "", after: str = "") -> str:
    down = repr(parent) if parent else "None"
    return f"revision = '{number:04}'\ndown_revision = {down}\n\n\ndef upgrade():\n    pass\n{after}"


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    """A repository with twenty migrations in one line."""
    repo = tmp_path / "home/Documents/shop"
    folder = repo / "alembic/versions"
    folder.mkdir(parents=True)
    git(repo, "init", "-qb", "main")
    for number in range(1, 21):
        parent = f"{number - 1:04}" if number > 1 else ""
        (folder / f"{number:04}_a.py").write_text(migration(number, parent))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    return repo


def kept(repo: Path) -> sensors.KnownHeaders:
    state = paths.resolve().state
    return lambda folder, oids: migration_view.headers(state, folder, oids)


def parsed(folder: Path, known: sensors.KnownHeaders | None) -> tuple[Any, list[str]]:
    seen: list[str] = []
    real = sensors.parse_alembic_source

    def counted(text: str, filename: str = "") -> Any:
        seen.append(filename)
        return real(text, filename)

    with patch.object(sensors, "parse_alembic_source", counted):
        return sensors.parse_alembic_dir(folder, known), seen


def new_one(folder: Path) -> None:
    (folder / "0021_new.py").write_text(migration(21, "0020"))


def changed(folder: Path) -> None:
    (folder / "0007_a.py").write_text(migration(7, "0005"))


def removed(folder: Path) -> None:
    (folder / "0020_a.py").unlink()


def nothing(_: Path) -> None:
    return


@pytest.mark.parametrize(
    ("state", "reads"),
    [
        (nothing, []),
        (new_one, ["0021_new.py"]),
        (changed, ["0007_a.py"]),
        (removed, []),
    ],
)
def test_only_what_nobody_has_read_is_parsed(
    shop: Path, state: Callable[[Path], None], reads: list[str]
) -> None:
    folder = shop / "alembic/versions"
    config = paths.resolve()
    migration_map.of_workspace(config, shop)
    state(folder)
    whole, every = parsed(folder, None)
    quick, seen = parsed(folder, kept(shop))
    assert quick == whole
    assert seen == reads
    assert len(every) >= 19


def test_without_a_map_or_with_one_of_other_rules_everything_is_parsed(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = shop / "alembic/versions"
    assert len(parsed(folder, kept(shop))[1]) == 20
    migration_map.of_workspace(paths.resolve(), shop)
    assert parsed(folder, kept(shop))[1] == []
    with monkeypatch.context() as other:
        other.setattr(migration_view, "READER", "0-0.0")
        assert len(parsed(folder, kept(shop))[1]) == 20
    at = migration_view.store(paths.resolve().state, shop / ".git")
    at.write_bytes(b"no database at all, but long enough to look like one" * 40)
    assert len(parsed(folder, kept(shop))[1]) == 20


def test_whoever_writes_the_map_holds_up_no_session(shop: Path) -> None:
    folder = shop / "alembic/versions"
    config = paths.resolve()
    migration_map.of_workspace(config, shop)
    at = migration_view.store(config.state, shop / ".git")
    with migration_view.writing(config.state, at) as db:
        db.execute("DELETE FROM facts")
        began = time.monotonic()
        whole, _ = parsed(folder, kept(shop))
        assert time.monotonic() - began < 2
    assert len(whole.revisions) == 20


def test_refresh_separates_map_keys_and_preserves_receipts(shop: Path) -> None:
    config = paths.resolve()
    at = migration_view.store(config.state, shop / ".git")
    layout = "SELECT wr FROM pragma_table_list WHERE schema='main' AND name='kept'"
    with migration_view.writing(config.state, at) as db:
        assert db.execute(layout).fetchone()[0] == 1
        db.executemany(
            "INSERT INTO kept VALUES(?,1,'{}')",
            [("seen:a",), ("asked",), ("giver",), ("at:old",)],
        )
    with pytest.raises(RuntimeError), migration_view.writing(config.state, at) as db:
        migration_view.replace_map(db)
        assert migration_view.kept(db, "seen:a", "giver", "asked", "at:old") == {
            "seen:a": {},
            "giver": {},
            "asked": {},
        }
        raise RuntimeError("interrupted")
    with migration_view.opened(at) as db:
        assert db and db.execute(layout).fetchone()[0] == 1
        assert "at:old" in migration_view.kept(db, "at:old")
    for _ in range(2):
        migration_map.of_workspace(config, shop)
        with migration_view.opened(at) as db:
            assert db and db.execute(layout).fetchone()[0] == 0
            assert set(
                migration_view.kept(db, "seen:a", "asked", "at:old", "reserved", "look")
            ) == {"seen:a", "asked", "reserved", "look"}


@pytest.mark.parametrize("trees", [1, 60])
def test_the_way_to_a_checkout_is_looked_at_once(tmp_path: Path, trees: int) -> None:
    repo = tmp_path / "shop"
    slots = repo / ".git/worktrees"
    slots.mkdir(parents=True)
    for number in range(trees):
        (slots / f"t{number}").mkdir()
    looked: list[str] = []
    real = os.lstat

    def counted(path: Any, **more: Any) -> os.stat_result:
        looked.append(str(path))
        return real(path, **more)

    with patch.object(os, "lstat", counted):
        parity.checked_checkout(repo, main=repo)
    # The slot itself and the three files in it. What leads there is the same for all.
    assert len([p for p in looked if p.startswith(f"{slots}/")]) == 4 * trees
    assert looked.count(str(tmp_path)) < 20


def test_a_checked_path_stays_a_checked_path(tmp_path: Path) -> None:
    real = tmp_path / "real/a/b"
    real.mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    assert parity.checked_path(real) == real
    assert parity.checked_path(real / "../b") == real
    assert parity.checked_path(real / "c", below=real, allow_missing=True) == real / "c"
    for path, below in (
        (tmp_path / "link/a", None),
        # It is looked at as it is written, before `..` is folded.
        (tmp_path / "link/../real", None),
        (tmp_path / "link/a", tmp_path),
        (tmp_path / "real/../link/a", tmp_path / "real"),
        (tmp_path / "real/none", tmp_path / "real"),
        # What is not in it at all gets the whole look.
        (tmp_path / "link/a", tmp_path / "real/a"),
    ):
        with pytest.raises(parity.UnsafeCheckout):
            parity.checked_path(path, below=below)


def start(cwd: Path, *before: str) -> tuple[str, list[str], str]:
    """A session start as a provider runs it, in a process of its own: what it says, and which of our modules it loaded."""
    code = (
        "import sys; sys.path.append(sys.argv[1]); from harness_core.radar import hook\n"
        + "\n".join(before)
        + "\nhook()\nprint('\\n' + ' '.join(sorted(m for m in sys.modules if m.startswith('harness'))))"
    )
    data = {"hook_event_name": "SessionStart", "session_id": "one", "cwd": str(cwd)}
    state = paths.resolve().state / "radar"
    argv = [sys.executable, "-I", "-S", "-B", "-c", code, str(SOURCE), "SessionStart"]
    done = subprocess.run(
        [*argv, str(state)],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    said, _, modules = done.stdout.strip().rpartition("\n")
    text = json.loads(said)["hookSpecificOutput"]["additionalContext"] if said else ""
    return text, modules.split(), done.stderr


def test_a_session_start_loads_what_it_uses(shop: Path) -> None:
    (shop / "alembic/versions/0021_new.py").write_text(migration(21, "0099"))
    (shop / ".harness.toml").write_text("[review]\n[ui]\n[verify]\n")
    text, modules, wrong = start(shop)
    assert not wrong
    assert "arch.alembic_multi_head" in text
    assert "harness_core.radar" in modules
    # Reviews, tickets, screens and releases have settings that are checked, and nothing else is needed of them.
    for unused in ("receipts", "work_scope", "candidate", "land", "routes"):
        assert f"harness_core.{unused}" not in modules


@pytest.mark.parametrize("somebody", [True])
def test_a_git_that_does_not_answer_costs_one_line_and_not_the_whole_brief(
    shop: Path, tmp_path: Path, somebody: bool
) -> None:
    if somebody:
        other = radar.Actor("two", "claude", True)
        radar.claim_paths(paths.resolve(), shop, other, ["a.py"])
    slow = tmp_path / "slow"
    slow.mkdir()
    (slow / "git").write_text("#!/bin/sh\nexec sleep 20\n")
    (slow / "git").chmod(0o755)
    began = time.monotonic()
    text, _, wrong = start(
        shop,
        "import os, harness_core.radar as r; r.START_S = 2",
        f"os.environ['PATH'] = {str(slow)!r} + ':' + os.environ['PATH']",
    )
    assert time.monotonic() - began < 15
    assert not wrong
    assert "Harness brief (shop): shop (not read)." in text
    assert "Git did not answer in time or failed for shop, so" in text
    assert "(0 dirty" not in text
    assert ("two (a.py)" in text) == somebody


def test_git_has_its_time_only_in_there(shop: Path) -> None:
    with repository.within(0):
        with pytest.raises(HarnessError) as refused:
            repository.git(shop, "status")
        assert refused.value.detail["reason"] == "timeout"
        with repository.within(60):
            assert repository.git(shop, "rev-parse", "HEAD")
        with pytest.raises(HarnessError):
            repository.git(shop, "status")
    assert repository.git(shop, "rev-parse", "HEAD")


# ---- The one program that answers all hooks (`listener`) ----------------------------------------------------------------


def test_only_the_latest_edit_can_speak_and_only_to_its_writer(shop: Path) -> None:
    started, cancelled = threading.Event(), threading.Event()

    def checker(
        repo: Path, cmd: list[str], memory: int, seconds: int, stop: threading.Event
    ) -> tuple[int, bytes]:
        assert cmd == ["/tool", "./a file.py"]
        assert memory == 1024 and seconds == 10
        rows: list[dict[str, Any]] = []
        for n, text in enumerate((repo / cmd[1]).read_text().splitlines(), 1):
            if text == "unfinished":
                started.set()
                if stop.wait(10):
                    cancelled.set()
            if text == "too much":
                return 2, b'{"tools": [], "findings": [], "unavailable": ["tool"]}'
            if text.startswith("bad"):
                rows.append(dict(path=cmd[1], rule="R", line=n, column=1, message=text))
        return int(bool(rows)), json.dumps(dict(tools=["tool"], findings=rows)).encode()

    source = shop / "a file.py"
    source.write_text("bad in the base\n")
    git(shop, "add", source.name)
    git(shop, "commit", "-qm", "base")
    source.write_text("bad in the base\nbad before the session\n")
    checks = listener_checks.Checks(listener_cost.Costs(shop.parent / "counts"))
    settings = {
        "checks": {str(shop): {"command": ["/tool"], "memory_mib": 1024, "seconds": 10}}
    }

    def step(cmd: str, who: str = "one") -> listener_checks.Work | None:
        payload = dict(
            cwd=str(shop),
            session_id=who,
            tool_name="exec_command",
            tool_input={"cmd": cmd},
        )
        event = "PostToolUse" if cmd else "SessionStart"
        ask = listener_work.Ask("codex", event, payload, shop.parent, 500, 0, [])
        (request,) = listener_checks.requests(ask, settings)
        return checks.offer(json.loads(json.dumps(request)))

    async def until(ready: Callable[[], bool]) -> None:
        async with asyncio.timeout(10):
            while not ready():
                await asyncio.sleep(0.01)

    async def exercise() -> None:
        step("")
        (work,) = checks.by_agent.values()
        await until(lambda: work.dirty is not None)
        source.write_text("unfinished\n")
        step("echo unfinished > 'a file.py'")
        await until(started.is_set)
        original = "bad in the base\nbad before the session\n"
        source.write_text(original + "bad now\nbad now\n")
        step("python write.py")
        await until(lambda: work.ready is not None)
        assert cancelled.is_set()
        assert step("pwd", "other") is None
        assert step("pwd") is work and await checks.valid(work)
        message = work.take()
        assert (
            message.count("bad now") == 2
            and "base" not in message
            and "before" not in message
        )
        assert not work.take()
        assert step("git commit -m done") is work
        assert (await checks.answer(work)).count("bad now") == 2
        assert step("harness land-check a.py") is None
        source.write_text(original + "\nbad now\nbad now\n")
        step("python write.py")
        await until(lambda: work.ready is not None)
        assert not work.take()
        source.write_text(original + "bad but already fixed by delivery\n")
        step("python write.py")
        await until(lambda: work.ready is not None)
        source.write_text(original)
        assert not await checks.valid(work)
        await until(lambda: work.ready is not None)
        assert work.ready and not work.visible and not work.ready.unavailable
        counts = checks.costs.hour()["checks"]
        assert counts["findings"] == counts["gone"] == 3
        assert counts["superseded"] == counts["stale"] == 1
        # Nobody knows whether a finding is still there if its tool could not run this time.
        assert work.take()
        for line, said in (("bad again", "bad again"), ("too much", "unavailable")):
            source.write_text(f"{original}{line}\n")
            step("python write.py")
            await until(lambda: work.ready is not None)
            assert said in work.take()
        assert step("git commit -m done") is None

    with (
        patch.dict(os.environ, {"T3CODE_THREAD_ID": ""}),
        patch.object(listener_service, "check", checker),
    ):
        try:
            asyncio.run(exercise())
        finally:
            checks.stop()


SLOW = """
import os, sys, time
sys.path[:] = {path!r}
from harness_core import listener, listener_work
def says(ask):
    said = ask.payload["say"]
    time.sleep(ask.payload.get("after", 0))
    return said and f"{{said}} {{os.environ.get('T3CODE_THREAD_ID', '')}}".strip()
tells = ("quick", says),
listener_work.PARTS = {{
    "claude": {{"PostToolBatch": tells, "SessionStart": tells, "PreCompact": tells}},
    "codex": {{"Stop": tells, "PostToolUse": tells}},
    "antigravity": {{"PreInvocation": tells}},
}}
# On a busy machine one more worker takes a while to begin.
tells = listener.Limit(soon=0.5, waits=1, hard=2, says=True, late=True)
listener.LIMITS = {{"PostToolBatch": tells}}
listener.ASKS = {{**listener.ASKS, "codex": {{"PostToolUse": tells}}, "antigravity": {{"PreInvocation": tells}}}}
listener.stay()
"""


@pytest.fixture
def ask(tmp_path: Path) -> Iterator[Callable[..., tuple[int, str, float]]]:
    """A listener with one part that says what it is told, after as long as it is told."""
    home = tmp_path / "home"
    prefix = home / "runtime"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "lib/python3.15/site-packages").mkdir(parents=True)
    (prefix / "release.json").write_text("{}")
    python = prefix / "bin/python"
    # What a new release starts is this same program, so that the test sees who answers.
    start = tmp_path / "start.py"
    start.write_text(SLOW.format(path=[*sys.path]))
    python.write_text(f'#!/bin/sh\ncase "$4" in *"import load"*) exit 0;; esac\nexec {sys.executable} {start}\n')  # fmt: skip
    python.chmod(0o755)
    (prefix / "bin/harness").write_text("")
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/bin/harness").symlink_to(prefix / "bin/harness")
    # Its workers outlive it for a moment. Nothing of them may write into the home of this run while that is cleared away.
    env = {**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    runs = subprocess.Popen([str(python)], env=env, start_new_session=True)
    until = time.monotonic() + 20

    def asks(say: str, key: str = "", who: str = "one", **more: Any) -> tuple[int, str, float]:  # fmt: skip
        at = listener.address(paths.resolve().state)
        assert at
        line = http.client.HTTPConnection("127.0.0.1", at.port, timeout=10)
        body = json.dumps({"session_id": who, "say": say, **more})
        began = time.monotonic()
        heads = {listener.KEY: key or at.key, listener.header("T3CODE_THREAD_ID"): who}
        line.request("POST", f"/{listener.MARK}/PostToolBatch", body, heads)
        got = line.getresponse()
        said = got.read()
        line.close()
        text = json.loads(said)["hookSpecificOutput"]["additionalContext"] if said else ""  # fmt: skip
        return got.status, text, time.monotonic() - began

    try:
        while not ((at := listener.address(paths.resolve().state)) and (its := listener.answers(at)) and its["idle"] == listener.WORKERS):  # fmt: skip
            assert time.monotonic() < until and runs.poll() is None
            time.sleep(0.05)
        yield asks
    finally:
        runs.terminate()
        runs.wait(10)
        with suppress(ProcessLookupError):
            os.killpg(runs.pid, signal.SIGKILL)


def test_a_slow_check_holds_up_nobody_and_is_not_lost(
    ask: Callable[..., tuple[int, str, float]],
) -> None:
    assert ask("", who="first")[:2] == (200, "")
    assert ask("hello")[:2] == (200, "hello one")
    assert ask("hello", key="0" * 48)[0] == 404
    # As many slow ones as there are workers, and one that never ends in time. Somebody else is answered at once.
    late = [threading.Thread(target=ask, args=("later",), kwargs={"who": f"slow-{n}", "after": 1}) for n in range(4)]  # fmt: skip
    late.append(threading.Thread(target=ask, args=("never",), kwargs={"who": "stuck", "after": 60}))  # fmt: skip
    for one in late:
        one.start()
    time.sleep(0.05)
    status, text, _ = ask("quick", who="other")
    assert (status, text) == (200, "quick other")
    for one in late:
        one.join()
    # Whoever was late is heard at the next step, and nobody else hears it.
    time.sleep(2)
    assert ask("", who="other")[1] == ""
    assert [ask("now", who=f"slow-{n}")[1] for n in range(4)] == [f"later slow-{n}\n\nnow slow-{n}" for n in range(4)]  # fmt: skip
    assert ask("", who="slow-1")[1] == ""
    assert ask("again", who="stuck")[1] == "again stuck"
    # Whoever gives up before the answer is there hasn't read it, so it comes with the next step.
    at = listener.address(paths.resolve().state)
    assert at
    line = http.client.HTTPConnection("127.0.0.1", at.port)
    line.request("POST", f"/{listener.MARK}/PostToolBatch", json.dumps({"session_id": "gone", "say": "unread", "after": 0.2}), {listener.KEY: at.key})  # fmt: skip
    line.close()
    time.sleep(1)
    assert ask("", who="gone")[1] == "unread"


def test_a_new_release_takes_over_and_nobody_is_turned_away(
    ask: Callable[..., tuple[int, str, float]], tmp_path: Path
) -> None:
    state = paths.resolve().state
    at = listener.address(state)
    assert at and (before := listener.answers(at))
    earlier = set(leftovers.children(before["pid"]))
    small = listener.client(state).stat().st_ino
    ask("kept", who="late", after=0.8)
    record = tmp_path / "home/runtime/release.json"
    record.write_text("{ }")
    asked, until = 0, time.monotonic() + 15
    while (now := listener.answers(at, 5)) and now["since"] == before["since"]:
        assert time.monotonic() < until
        status, text, _ = ask("here", who="busy")
        # At the moment of the change it can come one step later, but the connection is never refused.
        assert status == 200 and set(text.split("\n\n")) <= {"here busy", ""}
        asked += 1
        time.sleep(0.02)
    assert now and now["pid"] == before["pid"] and asked
    # Exec keeps the listener PID. Children of its previous image must be reaped
    # even when the new listener has checks running and no further version arrives.
    while earlier.intersection(leftovers.children(now["pid"])):
        assert time.monotonic() < until
        time.sleep(0.05)
    # What was still to be said has come along, and the settings still name the right place.
    assert ask("", who="late")[1] == "kept late"
    assert listener.address(state) == at
    assert listener.client(state).stat().st_ino == small
    with patch.object(listener, "answers", return_value=before):
        assert not listener_service.up()
    listener.client(state).unlink()
    assert listener_service.up(install=True) and listener.client(state).is_file()


def test_where_an_agent_can_only_start_a_program_a_small_one_asks(
    ask: Callable[..., tuple[int, str, float]],
) -> None:
    """The small client preserves each protocol through upgrades, bad responses and outages."""
    state = paths.resolve().state
    asks = listener.client(state)

    def small(provider: str, event: str, **says: Any) -> tuple[Any, float]:
        began = time.monotonic()
        env = {**os.environ, "T3CODE_THREAD_ID": "mine"}
        done = subprocess.run(["/bin/bash", str(asks), provider, event], input=json.dumps({"session_id": "s", **says}), env=env, capture_output=True, text=True, timeout=10)  # fmt: skip
        assert (done.returncode, done.stderr) == (0, "")
        if event == "PreCompact":
            return done.stdout, time.monotonic() - began
        return json.loads(done.stdout) if done.stdout else None, time.monotonic() - began  # fmt: skip

    def codex(text: str) -> dict[str, Any]:
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}  # fmt: skip

    # Any letters and any length, and nothing for whoever has nothing to hear.
    long = "ä€\n'\"$(x)\\" * 700
    assert small("codex", "PostToolUse", say=long)[0] == codex(f"{long} mine")
    assert small("codex", "PostToolUse", say="", output="x" * 3_000_000)[0] is None
    left, right = socket.socketpair()
    with left, right:
        left.sendall(b'{"session_id":"s","say":"socket"}')
        left.shutdown(socket.SHUT_WR)
        env = {**os.environ, "T3CODE_THREAD_ID": "mine"}
        heard = subprocess.check_output(
            ["/bin/bash", str(asks), "codex", "PostToolUse"],
            stdin=right.fileno(),
            env=env,
            timeout=5,
        )
        assert json.loads(heard) == codex("socket mine")
    assert small("codex", "SessionEnd", say="nobody hears it")[0] is None
    assert small("claude", "PreCompact", say="keep")[0] == "keep mine"
    brief = small("claude", "SessionStart", say="brief")[0]
    assert brief["hookSpecificOutput"] == {
        "hookEventName": "SessionStart",
        "additionalContext": "brief mine",
    }
    steps = [{"systemMessage": {"systemMessage": "hello mine"}}]
    assert small("antigravity", "PreInvocation", say="hello")[0] == {
        "injectSteps": steps
    }
    assert small("antigravity", "PreInvocation", say="")[0] == {}
    # Too late for this step, and said with the next one.
    assert small("codex", "PostToolUse", say="later", after=0.8)[0] is None
    time.sleep(1)
    assert small("codex", "PostToolUse", say="now")[0] == codex(
        "later mine\n\nnow mine"
    )
    at = listener.address(state)
    assert at
    asks.with_name("address").write_text(f"1 {at.key}\n")
    heard, took = small("codex", "PostToolUse", say="hello")
    assert heard is None and took < 1
    assert small("antigravity", "PreInvocation", say="hello")[0] == {}
    asks.with_name("address").unlink()
    assert small("codex", "PostToolUse", say="hello")[0] is None


AGENT = """
import os, subprocess, sys
tags = {**os.environ, "CLAUDE_CODE_SESSION_ID": "mine", "CLAUDE_PID": str(os.getpid())}
command = {**tags, "CLAUDE_CODE_EXECPATH": "/there"}
def shell(text, env):
    return subprocess.Popen(["bash", "-c", text], env=env, start_new_session=True, stdout=subprocess.DEVNULL)
shell("sleep 6001 & setsid sleep 6002 &", command).wait()
shell("sleep 6003 &", {**tags, "CLAUDE_PROJECT_DIR": "/project"}).wait()
runs = subprocess.Popen(
    ["bash", "-c", "(sleep 6004 &); read"], env=command, start_new_session=True, stdin=subprocess.PIPE)
print("ready", flush=True)
sys.stdin.readline()
runs.communicate(b"\\n")
print("ended", flush=True)
sys.stdin.readline()
"""


@pytest.mark.skipif(
    sys.platform != "linux", reason="Only Linux says who has adopted whom."
)
def test_only_what_an_ended_command_has_left_is_stopped() -> None:
    """A hook may leave something running, and so may a command that still goes on in the background. Of another session nothing
    is named at all."""
    adopts = 36  # PR_SET_CHILD_SUBREAPER, so that this test stands where the manager of the user does
    prctl = ctypes.CDLL(None).prctl
    assert prctl(adopts, 1, 0, 0, 0) == 0
    agent = subprocess.Popen([sys.executable, "-c", AGENT], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)  # fmt: skip
    assert agent.stdin and agent.stdout

    def left(session: str = "mine") -> set[str]:
        leftovers._others.clear()  # pyright: ignore[reportPrivateUsage]
        found = leftovers.found(session, [os.getpid()])
        return {Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[1].decode() for pid in found}  # fmt: skip

    try:
        assert agent.stdout.readline() == "ready\n"
        until = time.monotonic() + 5
        while left() != {"6001"} and time.monotonic() < until:
            time.sleep(0.02)
        # 6002 has left its command behind. As long as another one runs, nobody knows whose it is.
        assert left() == {"6001"} and not left("theirs")
        agent.stdin.write("\n")
        agent.stdin.flush()
        assert agent.stdout.readline() == "ended\n"
        # The adopting shell may have exited before its child has exec'd sleep.
        until = time.monotonic() + 5
        while "6004" not in left() and time.monotonic() < until:
            time.sleep(0.02)
        assert left() == {"6001", "6002", "6004"} and not left("theirs")
    finally:
        mine = [pid for pid in leftovers.children(os.getpid()) if pid != agent.pid]
        for pid in mine:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        agent.communicate("\n", timeout=10)
        prctl(adopts, 0, 0, 0, 0)
