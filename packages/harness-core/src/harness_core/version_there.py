"""What one machine does with a version of the harness that comes to it: it asks the old and the new one the same, takes the new one if it
is no worse, looks again, and puts the old one back by itself.

It goes there together with the package and stands alone: any Python runs it, also where no harness is or a broken one. It does all of
this without whoever sent it, so a line that breaks leaves no machine in between. The program folder is replaced in one move, and the
old one stays beside it, which makes going back a move as well.

    take COMMIT [PYTHON [CHECKOUT ...]] < PACKAGE    look    back COMMIT    has"""

import contextlib
import fcntl
import json
import os
import pwd
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, BinaryIO

HOME = Path(os.path.expanduser("~"))
ACCOUNT = Path(pwd.getpwuid(os.getuid()).pw_dir)
NOWHERE = "0" * 40
KEPT = 5
"""Program folders of before. Each has 60 MB."""
DOCTOR_S = 120
AGAIN_S = 150
HOUR_S = 3600
MOST = 100_000_000
SECRET = ("vault", "creds", "sign-in", "history-secrets")
T3 = "orchestration_v2_projection_"
SSH = """\
import os, sys
HOME = os.path.abspath(__file__).removesuffix(".local/bin/ssh") + "there"
words = sys.argv[1:]
while words and words[0].startswith("-"):
    if words.pop(0) in ("-p", "-o", "-i", "-l", "-F", "-J", "-S", "-b", "-c", "-E"):
        words.pop(0)
if words[:1] != ["there"]:
    sys.exit(f"ssh: {words[:1]}: only `there` can be reached from here")
os.chdir(HOME)
env = {k: v for k, v in os.environ.items() if k in ("LANG", "USER", "LOGNAME", "TZ", "TMPDIR")}
os.execve("/bin/sh", ["sh", "-c", " ".join(words[1:]) or "exec sh"], env | {"HOME": HOME, "PATH": "/usr/local/bin:/usr/bin:/bin"})
"""
"""Another machine, played on this one: what is asked of it runs here, in a second home that is empty."""
# What is asked most and only reads, all of it on a copy of what this machine has stored.
QUESTIONS = (
    ("brief",),
    ("desk",),
    ("radar",),
    ("radar", "threads"),
    ("older",),
    ("machines",),
    ("work", "status"),
    ("migration", "status"),
    ("memory", "find", "what was decided"),
    ("leak", "scan", "--range", "HEAD"),
)
WAY_BACK = (("live",), ("release", "seen"), ("release", "back", "--to", NOWHERE))
"""With these a version is taken back, through the program that is live then. One that can't do them is taken nowhere, whatever the
old one can. The invented home is on that version already, so nothing goes back."""
REAL = {("brief",), ("radar",)}
"""These are asked in a real project."""
SLOWER, SLOWER_S = 1.5, 2.0
"""More than half as long again, and more than two seconds longer."""
ONE_S = 40
UV_S = 360
"""One step of building it. On a busy machine it takes thirty times as long as on one with room."""


def data(home: Path = HOME) -> Path:
    return home / ".local/share/agent-harness"


def state(home: Path = HOME) -> Path:
    return home / ".local/state/agent-harness"


def folder(base: Path) -> Path:
    """The one program folder of an installation."""
    [found] = [one for one in base.iterdir() if (one / "release.json").is_file()]
    return found


def has(base: Path) -> str:
    """Which version lies there. Empty if none does."""
    with contextlib.suppress(OSError, ValueError, KeyError):
        return json.loads((folder(base) / "release.json").read_text())["installed_revision"]  # fmt: skip
    return ""


def clean(home: Path = HOME) -> dict[str, str]:
    """Without what says to which conversation this shell belongs, or a message could go out in its name. The doctor and the
    skills ask what this account runs by itself, so it keeps `XDG_RUNTIME_DIR`. A home for a trial must never change that. The
    real ticket program has a sign-in, so a trial gets none."""
    ours = ("T3", "CLAUDE", "CODEX", "ANTIGRAVITY", "HARNESS", "XDG_", "VIRTUAL_ENV", "PYTHON")  # fmt: skip
    env = {k: v for k, v in os.environ.items() if not k.startswith(ours)}
    path = f"{home}/.local/bin:{HOME}/.local/bin:/opt/homebrew/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"
    more = {"HOME": str(home), "PATH": path}
    if home == ACCOUNT:
        more["XDG_RUNTIME_DIR"] = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"  # fmt: skip
    else:
        more |= {"HARNESS_COLOPHON_BIN": "/nonexistent/none", "PYTHONDONTWRITEBYTECODE": "1"}  # fmt: skip
    return env | more


def run(call: list[str], at: Path, home: Path = HOME, limit: float = ONE_S, text: str = "") -> tuple[int, str, float]:  # fmt: skip
    """How it ended, what it said and how long it took. All that it started ends with it."""
    began = time.monotonic()
    its = subprocess.Popen(call, cwd=at, env=clean(home), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)  # fmt: skip
    try:
        out, code = its.communicate(text.encode(), limit)[0], its.returncode
    except subprocess.TimeoutExpired:
        out, code = b"", 124
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(its.pid, signal.SIGKILL)
    return code, out.decode(errors="replace"), time.monotonic() - began


def lists(there: Path, its: Path, all_: bool) -> None:
    """A copy of what the harness has written down here. What has secrets in it stays out, and what is larger than `MOST`, such as the copies of
    unfinished work. A folder with many stores has one for each project, which only somebody needs who asks in a real one. While this looks, others
    go on there: a try-out that nobody uses any more takes thousands of files with it."""
    for one in there.iterdir():
        found = list[Path]()
        size = 0
        for file in [one] if one.is_file() else one.rglob("*"):
            if one.name in SECRET or size > MOST:
                break
            with contextlib.suppress(FileNotFoundError):
                if file.is_file() and not file.is_symlink() and not file.name.endswith(("-wal", "-shm", ".lock", ".turn")):  # fmt: skip
                    size += file.stat().st_size
                    found.append(file)
        if size > MOST or not all_ and sum(file.suffix == ".sqlite3" for file in found) > 4:  # fmt: skip
            continue
        for file in found:
            to = its / file.relative_to(there)
            to.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with contextlib.suppress(OSError, sqlite3.Error):
                if file.suffix != ".sqlite3":
                    shutil.copy(file, to)
                    continue
                with contextlib.closing(sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True, timeout=5)) as db, contextlib.closing(sqlite3.connect(to)) as copy:  # fmt: skip
                    db.backup(copy)
                to.chmod(0o600)


def threads(real: Path, to: Path, project: str) -> None:
    """T3's list as this project needs it: all that it has of the last threads, and of each the last steps. A table that stays empty would look
    like a fault of the version. The harness takes no link to the real one, which is only read, by its indexes and for a few seconds."""
    with contextlib.closing(sqlite3.connect(to, uri=True, isolation_level=None)) as db:
        until = time.monotonic() + ONE_S / 2
        db.set_progress_handler(lambda: time.monotonic() > until, 10_000)
        db.execute("ATTACH ? AS t3", (f"{real.as_uri()}?mode=ro",))
        shape = db.execute("""
            SELECT name, tbl_name, sql, (SELECT group_concat('"' || name || '"') FROM pragma_table_info(m.name, 't3')),
                EXISTS (SELECT 1 FROM pragma_index_list(m.name, 't3') l JOIN pragma_index_info(l.name, 't3') i WHERE i.seqno = 0 AND i.name = 'thread_id')
            FROM t3.sqlite_master m WHERE type IN ('table', 'index') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type <> 'table'""").fetchall()  # fmt: skip
        words = tuple(name for name, _, sql, *_ in shape if sql.startswith("CREATE VIRTUAL"))  # fmt: skip
        db.execute(f"CREATE TEMP TABLE kept AS SELECT thread_id its FROM t3.{T3}threads WHERE project_id IN (SELECT project_id FROM t3.projection_projects WHERE workspace_root = ?) ORDER BY created_at DESC LIMIT 200", (project,))  # fmt: skip
        steps = ["BEGIN"]
        for name, table, sql, columns, led in shape:
            if table.startswith(words):
                continue
            steps.append(sql)
            if name in ("projection_projects", "effect_sql_migrations"):
                part = f"t3.{name}"
            elif led and name.startswith(T3):
                part = f"kept CROSS JOIN t3.{name} ON thread_id = its"
                if name == f"{T3}turn_items":
                    part += f" AND ordinal > (SELECT max(ordinal) - 20 FROM t3.{name} WHERE thread_id = its)"
            else:
                continue
            steps.append(f"INSERT INTO main.{name}({columns}) SELECT {columns} FROM {part}")  # fmt: skip
        db.executescript(";\n".join([*steps, "COMMIT"]))


def pretend(home: Path, real: Path = HOME, all_: bool = False) -> Path:
    """A home for one of the two, with a copy of what this machine has stored, a small project and another machine, which is played. It names no
    real one and has no sign-in, so nothing that is asked there reaches anybody. Git's rules come along: with others, a clean checkout looks
    as if somebody had changed it."""
    lists(state(real), state(home), all_)
    t3, at = real / ".t3/userdata", home / ".t3/userdata"
    if (t3 / "environment-id").is_file():
        at.mkdir(parents=True, mode=0o700)
        shutil.copy(t3 / "environment-id", at)
        with contextlib.nullcontext() if all_ else contextlib.suppress(sqlite3.Error):
            threads(t3 / "statev2.sqlite", at / "statev2.sqlite", str(checkout(real)))
        (at / "statev2.sqlite").chmod(0o600)
    programs, settings = home / ".local/bin", home / ".config/agent-harness"
    programs.mkdir(parents=True)
    settings.mkdir(parents=True)
    python = os.path.realpath(sys.executable)
    (programs / "ssh").write_text(f"#!{python}\n{SSH}")
    (programs / "ssh").chmod(0o755)
    (home / "there").mkdir()
    uv = shutil.which("uv", path=clean(home)["PATH"]) or "uv"
    (settings / "host.toml").write_text(f'[machines.there]\nssh = "there"\nfolder = "~/trips"\npython = "{python}"\nuv = "{uv}"\ncheckouts = []\n')  # fmt: skip
    for name in (".gitconfig", ".config/git"):
        if (real / name).exists():
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).symlink_to(real / name)
    shop = home / "Documents/shop"
    shop.mkdir(parents=True)
    (shop / "prices.py").write_text("def price(n: int) -> int:\n    return n * 3\n")
    (shop / ".harness.toml").write_text('[live]\nput = "true $COMMIT"\nseen = "git rev-parse HEAD"\nback = "true"\n')  # fmt: skip
    program = data(home) / "runtime/program"
    program.mkdir(parents=True)
    (program / "release.json").write_text(json.dumps({"installed_revision": NOWHERE, "previous_revision": ""}))  # fmt: skip
    git = ["git", "-c", "user.name=a", "-c", "user.email=a@example.org"]
    for words in (["init", "-qb", "main"], ["add", "."], ["commit", "-qm", "First"]):
        run([*git, *words], shop, home)
    return shop


type Said = tuple[int, str, float]


def checkout(real: Path = HOME) -> Path | None:
    """A real project of this machine. Some faults show only where there is a lot."""
    known = [state(real) / "checkout.json"]
    with contextlib.suppress(OSError, ValueError, KeyError):
        known.append(Path(json.loads(known[0].read_text())["path"]))
    known.append(real / "Documents/agent-harness")
    return next((one for one in known if (one / ".git").exists()), None)


def ask(python: str, home: Path, at: Path, asked: tuple[str, ...]) -> Said:
    return run([python, "-I", "-m", "harness_cli", *asked], at, home)


def worse(name: str, old: Said, new: Said, must: bool = False) -> str:
    """What is worse in the new answer, in a few words. Empty if nothing is. One that `must` work is no better for having failed
    before. Only two that ended the same way are compared by time: one that has only said that it doesn't know the command was
    quick."""
    last = next((x.strip()[:160] for x in reversed(new[1].splitlines()) if x.strip()), "it says nothing")  # fmt: skip
    if new[0] == 124 != old[0]:
        return f"`{name}` doesn't end, and took {old[2]:.0f} s before"
    if new[0] and (must or new[0] != old[0]):
        return f"`{name}` ends with {new[0]}: {last}"
    if "Traceback (most recent call last)" in new[1] and "Traceback (most" not in old[1]:  # fmt: skip
        return f"`{name}` breaks off: {last}"
    if len(old[1].split()) > 5 and not new[1].strip():
        return f"`{name}` says nothing any more"
    if new[0] == old[0] and new[2] > old[2] * SLOWER and new[2] > old[2] + SLOWER_S:
        return f"`{name}` takes {new[2]:.0f} s and took {old[2]:.0f} s before"
    return ""


def compare(old: str, new: str, real: Path = HOME, questions: tuple[tuple[str, ...], ...] = QUESTIONS + WAY_BACK) -> list[str]:  # fmt: skip
    """What the new one can't do that the old one can. Both get a home of their own, and each question goes to both at once, so a busy
    machine is the same for both. Only what is worse twice counts. Each home is its own, because an answer can also write
    something down. The second time they are asked one after the other."""
    base = real / ".cache"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="harness-look-", dir=base, ignore_cleanup_errors=True
    ) as at:
        homes = [Path(at) / one for one in ("old", "new")]
        shop = pretend(homes[0], real).relative_to(homes[0])
        shutil.copytree(homes[0], homes[1], symlinks=True)

        real_one = checkout(real)

        def both(asked: tuple[str, ...]) -> str:
            at = real_one if asked in REAL else None
            with ThreadPoolExecutor(2) as two:
                both_ = [two.submit(ask, python, home, at or home / shop, asked) for python, home in zip((old, new), homes, strict=True)]  # fmt: skip
            was, now = (one.result() for one in both_)
            return worse(f"harness {' '.join(asked)}", was, now, asked in WAY_BACK)

        with ThreadPoolExecutor(2) as some:
            found = [*some.map(both, questions)]
        return [again for asked, bad in zip(questions, found, strict=True) if bad and (again := both(asked))]  # fmt: skip


def doctor(
    python: str, *, skipped: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """What the doctor finds in the installation itself. What it says of projects, accounts and other machines isn't about a version."""
    _, said, _ = run([python, "-I", "-m", "harness_cli", "doctor", "--json"], HOME, limit=DOCTOR_S)  # fmt: skip
    with contextlib.suppress(ValueError, KeyError):
        rows = json.loads(said[said.index("{") :])["checks"]
        about = ("hooks.", "skills.", "everywhere.", "t3.delivery", "t3.run_sync")
        found: dict[str, dict[str, Any]] = {}
        for one in rows:
            if skipped is not None and one["code"].startswith("hooks.loss.") and one.get("note") and one["state"] == "unknown":  # fmt: skip
                skipped.append(f"{one['message']} {one.get('next', '')}".strip())
            if one["code"].startswith(about) and not one.get("note") and one["state"] != "ok":  # fmt: skip
                found[f"{one['code']} {re.sub(r'[0-9]+', '#', one['message'])[:80]}"] = one  # fmt: skip
        return found
    return {"doctor": {"code": "doctor", "state": "fix", "message": f"The doctor gives no answer: {said.strip()[-120:]}"}}  # fmt: skip


def hooks(shop: Path, *, skipped: list[str] | None = None) -> list[str]:
    """Whether every hook of ours answers as it is registered, for Claude and for Codex. The session is one that nobody has. A
    setting that can't be checked isn't evidence against the version. Of it only the file, a known event and the field are
    named."""
    from typing import cast

    missing: dict[str, int] = {}

    def unavailable(where: str, why: str) -> None:
        reason = f"Could not check all hooks in {where}: {why}"
        missing[reason] = missing.get(reason, 0) + 1

    def active(value: object, where: str) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            unavailable(where, "expected an object")
            return None
        entry = cast(dict[str, Any], value)
        for flag, off in (("disableAllHooks", True), ("disabled", True), ("enabled", False)):  # fmt: skip
            if flag in entry and not isinstance(entry[flag], bool):
                unavailable(where, f"{flag} must be a boolean")
                return None
            if entry.get(flag) is off:
                return None
        return entry

    def entries(rows: object, where: str, kind: str):
        if not isinstance(rows, list):
            unavailable(where, f"expected a list of {kind}s")
            return
        for row in cast(list[object], rows):
            if (entry := active(row, f"{where} {kind}")) is not None:
                yield entry

    def commands(file: Path):
        """A missing settings file is ordinary. A dangling link or a folder in its place isn't."""
        name = str(file.relative_to(HOME))
        try:
            if not file.is_file():
                try:
                    file.lstat()
                except FileNotFoundError:
                    return
                unavailable(name, "cannot read the file")
                return
            root = json.loads(file.read_text())
        except OSError:
            unavailable(name, "cannot read the file")
            return
        except (ValueError, RecursionError):  # fmt: skip
            unavailable(name, "cannot read the JSON")
            return
        settings = active(root, name)
        if settings is None or "hooks" not in settings:
            return
        events = settings["hooks"]
        if not isinstance(events, dict):
            unavailable(name, "hooks must be an object")
            return
        for event, groups in cast(dict[str, Any], events).items():
            if event not in ("SessionStart", "PreToolUse", "PostToolUse", "UserPromptSubmit"):  # fmt: skip
                continue
            where = f"{name} {event}"
            for group in entries(groups, where, "group"):
                if not isinstance(group.get("matcher", ""), str):
                    unavailable(where, "group matcher must be a string")
                    continue
                for handler in entries(group.get("hooks"), where, "handler"):
                    kind = handler.get("type", "command")
                    if not isinstance(kind, str) or not kind.strip():
                        unavailable(where, "invalid handler type")
                        continue
                    if kind != "command":
                        continue
                    call = handler.get("command")
                    if (
                        not isinstance(call, str)
                        or not call.strip()
                        or re.search(r"[\x00\ud800-\udfff]", call)
                    ):
                        unavailable(where, "invalid handler command")
                        continue
                    if "agent-harness" in call:
                        yield event, call

    bad = list[str]()
    (HOME / ".cache").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="harness-look-", dir=HOME / ".cache", ignore_cleanup_errors=True) as own:  # fmt: skip
        for file in (HOME / ".claude/settings.json", HOME / ".codex/hooks.json"):
            for event, call in commands(file):
                given = {"session_id": "after-install-probe", "cwd": str(shop), "hook_event_name": event, "prompt": "hello", "source": "startup", "transcript_path": ""}  # fmt: skip
                given |= {"tool_name": "Bash", "tool_input": {"command": "true"}} if "Tool" in event else {}  # fmt: skip
                try:
                    code, said, _ = run(["bash", "-c", call], shop, Path(own), text=json.dumps(given))  # fmt: skip
                except (OSError, ValueError):  # fmt: skip
                    unavailable(
                        f"{file.relative_to(HOME)} {event}", "cannot start the hook"
                    )
                    continue
                if code or "Traceback" in said or '"deny"' in said or '"block"' in said:  # fmt: skip
                    bad.append(f"the hook for {event} in {file.parent.name} {'stops an agent' if not code else f'ends with {code}'}: {' '.join(said.split())[-120:]}")  # fmt: skip
    for reason, count in missing.items():
        message = reason if count == 1 else f"{reason} ({count} times)"
        if skipped is None:
            print(message, file=sys.stderr)
        else:
            skipped.append(message)
    return bad


def stopped(now: float) -> list[str]:
    """Report a late hourly look even if the disk timer has run its part."""
    try:
        late = now - (state() / "listener/hour").stat().st_mtime
    except FileNotFoundError:
        return []
    return [f"the hourly look ran last {late / 60:.0f} minutes ago"] if late > 1.4 * HOUR_S else []  # fmt: skip


def summed(since: float, now: float) -> list[str]:
    """Whether agents are summed up much more often for each hour of their work than in the day before this version. In T3's own store."""
    file = HOME / ".t3/userdata/statev2.sqlite"
    runs, items = "orchestration_v2_projection_runs", "orchestration_v2_projection_turn_items"  # fmt: skip
    when = "unixepoch(json_extract(payload_json, '$.{}'))".format
    counts = {True: 0, False: 0}
    hours = {True: 0.0, False: 0.0}
    with contextlib.suppress(OSError, sqlite3.Error), contextlib.closing(sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True, timeout=5)) as db:  # fmt: skip
        rows = db.execute(f"SELECT thread_id, {when('startedAt')}, {when('completedAt')} FROM {runs} WHERE {when('startedAt')} > ?", (since - 86_400,)).fetchall()  # fmt: skip
        for _, began, ended in rows:
            end = min(ended or now, now)
            hours[True] += max(0, end - max(began, since)) / HOUR_S
            hours[False] += max(0, min(end, since) - began) / HOUR_S
        its = json.dumps([*{one[0] for one in rows}])
        for (at,) in db.execute(f"SELECT unixepoch(updated_at) FROM {items} WHERE thread_id IN (SELECT value FROM json_each(?)) AND type = 'compaction'", (its,)):  # fmt: skip
            if since - 86_400 < at <= now:
                counts[at > since] += 1
    if counts[True] < 8 or not hours[False] or not hours[True]:
        return []
    now_, was = counts[True] / hours[True], counts[False] / hours[False]
    return [f"agents are summed up {now_:.1f} times for each hour of their work, and were {was:.1f} times before"] if now_ > 2.5 * was else []  # fmt: skip


def _note() -> Path:
    return data() / ".came.json"


def note() -> dict[str, Any]:
    with contextlib.suppress(OSError, ValueError):
        return json.loads(_note().read_text())
    return {}


def write(what: dict[str, Any]) -> None:
    new = _note().with_suffix(".new")
    new.write_text(json.dumps(what))
    new.replace(_note())


def looks(*, all_: bool) -> tuple[list[str], list[str]]:
    """What is wrong now and wasn't before this version came, and what a person has to do. If nobody has written down how it was
    before, what is there now counts as known. What agents have done with it since can break what worked in the first minute,
    and some things show only after a while in use. What a person has to approve in Codex this machine says itself, once an hour
    until it is done. Twice is no help."""
    base = data()
    came: dict[str, Any] = note()
    program = str(folder(base / "runtime") / "bin/python")
    if came.get("commit") != (now := has(base / "runtime")):
        came = {"commit": now, "old": "", "at": time.time(), "doctor": doctor(program)}
        write(came)
    skipped: list[str] = []
    bad, open_ = hooks(HOME, skipped=skipped), list[str]()
    if all_:
        aside = base / f"runtime-before-{came['old'][:8]}"
        if came["old"] and has(aside) == came["old"] and time.time() - came["at"] > AGAIN_S:  # fmt: skip
            bad += compare(str(folder(aside) / "bin/python"), program)
        for key, one in doctor(program, skipped=skipped).items():
            approves = one["state"] == "you" and one["code"].startswith("hooks.") and ".codex" in one["code"]  # fmt: skip
            if key not in came.get("doctor", {}) and not approves:
                text = f"{one['message']} {one.get('next', '')}".strip()
                (open_ if one["state"] == "you" else bad).append(text)
        if (now_ := time.time()) - came["at"] > HOUR_S / 2.2:
            bad += [*stopped(now_), *summed(came["at"], now_)]
        came["open"] = open_
        write(came)
    open_ = came.get("open", open_)
    return bad, list(dict.fromkeys([*open_, *skipped]))


def build(new: Path, python: str) -> Path:
    """The new program folder, out of a copy of the one that runs and the packages that came. What it needs from others stays as it is,
    or comes by the checksums of the lock. The folder keeps its name, which hooks and approvals say. All of ours are called
    0.0.0, so nothing may come out of a store of downloads."""
    mine = data() / "runtime"
    uv = shutil.which("uv", path=clean()["PATH"]) or "uv"

    def does(*words: str) -> None:
        code, said, _ = run([uv, "--no-config", *words], new, limit=UV_S)
        if code == 124:
            raise TimeoutError(f"uv {words[0]} {words[1]} came to no end in {UV_S} s, so this machine was too busy")  # fmt: skip
        if code:
            raise OSError(f"uv {words[0]} {words[1]}: {' '.join(said.split())[-300:]}")

    if has(mine):
        was = folder(mine)
        program = new / "runtime" / was.name
        shutil.copytree(was, program, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))  # fmt: skip
    else:
        program = new / "runtime/program"
        does("venv", "-q", "--python", python, str(program))
    into = ("--python", str(program / "bin/python"))
    does("pip", "install", "-q", "--no-deps", "--require-hashes", "--link-mode", "copy", *into, "-r", "needs.txt")  # fmt: skip
    wheels = sorted((new / "wheels").glob("*.whl"))
    does("--no-cache", "pip", "install", "-q", "--offline", "--no-deps", "--reinstall", "--link-mode", "copy", *into, *map(str, wheels))  # fmt: skip
    [site] = program.glob("lib/python*/site-packages")
    ours = {one.name.partition("-")[0] for one in wheels}
    late = [one.name.partition("-")[0] for one in site.glob("harness_*.dist-info")]
    if left := [one.replace("_", "-") for one in late if one not in ours]:
        does("pip", "uninstall", "-q", *into, *left)
    does("pip", "check", "-q", *into)
    for one in wheels:
        with zipfile.ZipFile(one) as packed:
            for file in packed.namelist():
                if ".dist-info/" not in file and not file.endswith("/") and (site / file).read_bytes() != packed.read(file):  # fmt: skip
                    raise OSError(f"{file} isn't what came")
    for one in (program / "bin").iterdir():
        if one.is_file() and not one.is_symlink() and one.stat().st_size < 100_000:
            text, mode = one.read_text(), one.stat().st_mode
            if str(new) in text:
                one.write_text(text.replace(f"{new}/runtime", str(mine)))
                one.chmod(mode)
    commit = json.loads((new / "package.json").read_text())["commit"]
    record = {"installed_revision": commit, "previous_revision": has(mine)}
    (program / "release.json").write_text(json.dumps(record, indent=2) + "\n")
    (program / "release.json").chmod(0o600)
    return program


def gone(at: Path) -> None:
    if at.exists():
        subprocess.run(["chmod", "-R", "u+w", str(at)], check=False)
        shutil.rmtree(at, ignore_errors=True)


def skills(python: str) -> str:
    """Empty if they are placed, also if something that belongs to somebody else was left as it is. The command ends with 3 then."""
    code, said, _ = run([python, "-I", "-m", "harness_cli", "skills", "install"], HOME, limit=UV_S)  # fmt: skip
    return "" if code in (0, 3) else f"the skills could not be placed: {said.strip()[-160:]}"  # fmt: skip


def take(commit: str, python: str, package: BinaryIO) -> tuple[str, list[str], list[str]]:  # fmt: skip
    """The word for what has become of it, what is worse, and what a person still has to do. A machine that was busy just then
    gets a second look."""
    base, new = data(), data() / ".new"
    base.mkdir(parents=True, exist_ok=True)
    was = has(base / "runtime")
    if was == commit:
        return "has it", *looks(all_=True)
    gone(new)
    new.mkdir()
    try:
        with tarfile.open(fileobj=package, mode="r|gz") as tar:
            tar.extractall(new, filter="data")
        program = build(new, python)
        code, said, _ = run([str(program / "bin/python"), "-I", "-c", "import harness_core.neighbours, harness_core.move, harness_cli"], HOME)  # fmt: skip
        if code:
            raise OSError(f"it doesn't start: {' '.join(said.split())[-300:]}")
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        gone(new)
        return "late" if isinstance(exc, TimeoutError) else "not taken", [str(exc)], []
    before: dict[str, Any] = {}
    if was:
        old = str(folder(base / "runtime") / "bin/python")
        asks = threading.Thread(target=lambda: before.update(doctor(old)))
        asks.start()
        bad = compare(old, str(program / "bin/python"))
        asks.join()
        if bad:
            gone(new)
            return "not taken", bad, []
    for kind in ("skill-revisions", "skill-releases"):
        (base / kind).mkdir(exist_ok=True)
        for one in (new / kind).iterdir():
            if not (base / kind / one.name).exists():
                one.rename(base / kind / one.name)
    write({"commit": commit, "old": was, "at": time.time(), "doctor": before})  # fmt: skip
    aside = base / f"runtime-before-{was[:8]}"
    if was:
        gone(aside)
        (base / "runtime").rename(aside)
    (new / "runtime").rename(base / "runtime")
    gone(new)
    launcher = HOME / ".local/bin/harness"
    if not launcher.exists():
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.unlink(missing_ok=True)
        launcher.symlink_to(folder(base / "runtime") / "bin/harness")
    here = str(folder(base / "runtime") / "bin/python")
    wrong = skills(here)
    bad, open_ = looks(all_=True)
    bad += [wrong] if wrong else []
    if bad and was:
        time.sleep(5)
        again, open_ = looks(all_=True)
        again += [wrong] if wrong and (wrong := skills(here)) else []
        if bad := again:
            back(was)
            return "went back", bad, []
    kept = sorted(base.glob("runtime-before-*"), key=lambda one: one.stat().st_ctime, reverse=True)  # fmt: skip
    for one in kept[KEPT:]:
        gone(one)
    return "took it", [], open_


def back(commit: str) -> str:
    """The program of before in one move, and its skills. The one that was worse stays beside it for whoever looks into it. Eight
    letters of the commit are enough, for a person who types them."""
    base = data()
    now = has(base / "runtime")
    if len(commit) < 8:
        raise OSError("say at least eight letters of the commit")
    if now.startswith(commit):
        return now
    aside = base / f"runtime-before-{commit[:8]}"
    if not has(aside).startswith(commit):
        raise OSError(f"there is no {commit[:8] or 'version of before'} here")
    worse_ = base / f"runtime-before-{now[:8]}"
    gone(worse_)
    (base / "runtime").rename(worse_)
    aside.rename(base / "runtime")
    skills(str(folder(base / "runtime") / "bin/python"))
    write(
        {"commit": has(base / "runtime"), "old": now, "at": time.time(), "doctor": {}}
    )
    return has(base / "runtime")


def forward(checkout: Path, commit: str) -> None:
    """Whoever begins to write here begins on what is live. Where somebody has open changes, or is on another line, nothing moves."""

    def git(*words: str) -> str | None:
        code, said, _ = run(["git", *words], checkout, limit=60)
        return None if code else said.strip()

    if not (checkout / ".git").is_dir() or git("symbolic-ref", "--short", "HEAD") != "main" or git("status", "--porcelain", "--untracked-files=no") != "":  # fmt: skip
        return
    for one in (git("remote") or "").split():
        if git("cat-file", "-e", f"{commit}^{{commit}}") is not None:
            break
        git("fetch", "-q", one, f"+refs/heads/main:refs/remotes/{one}/main")
    git("merge", "-q", "--ff-only", commit)


def refused(commit: str, why: str) -> None:
    """For `harness machines`, which says it beside the version that this machine has, until it has another one."""
    folder_ = state() / "pair-updater"
    folder_.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps({"hold": True, "old": has(data() / "runtime"), "rev": commit, "reason": why[:300]})  # fmt: skip
    new = folder_ / ".release.new"
    new.write_text(text)
    new.replace(folder_ / "release.last.json")


def main(words: list[str], package: BinaryIO) -> int:
    """Whoever sent it can be gone. What has begun here comes to an end nevertheless.
    Only one is at work here, so a folder that a look has left is from one that was ended in the middle.
    A checkout lies in the same place of the home folder, or in the very same place."""
    for one in (signal.SIGHUP, signal.SIGPIPE):
        signal.signal(one, signal.SIG_IGN)
    what, *more = words
    base = data()
    if what == "has":
        print(has(base / "runtime"))
        return 0
    base.mkdir(parents=True, exist_ok=True)
    if what == "look" and not has(base / "runtime"):
        print(json.dumps({"word": "looked", "has": "", "bad": [], "steps": []}))
        return 0
    word, bad, open_ = "looked", list[str](), list[str]()
    with (base / ".taking").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for one in (HOME / ".cache").glob("harness-look-*"):
            gone(one)
        if what == "take":
            word, bad, open_ = take(more[0], "".join(more[1:2]) or sys.executable, package)  # fmt: skip
            if bad:
                refused(more[0], bad[0])
            else:
                for checkout in {HOME / one for one in more[2:]}:
                    forward(checkout, more[0])
        elif what == "look":
            bad, open_ = looks(all_=time.time() - note().get("at", 0) > AGAIN_S)
        elif what == "back":
            try:
                word = f"back on {back(*more)[:8]}"
            except OSError as exc:
                word, bad = "not back", [str(exc)]
        else:
            raise SystemExit(f"{what}: take, look, back or has")
    with contextlib.suppress(OSError):
        print(json.dumps({"word": word, "has": has(base / "runtime"), "bad": bad, "steps": open_}), flush=True)  # fmt: skip
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.buffer))
