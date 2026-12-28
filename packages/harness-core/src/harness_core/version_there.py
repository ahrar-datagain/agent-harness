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
KEPT = 5  # Program folders of before. Each has 60 MB.
FOLDER = "harness-before"
DOCTOR_S = 120
AGAIN_S = 150
HOUR_S = 3600
MOST_DB = 40_000_000
# What only reads, and what agents, leads and people ask most. All of it on a copy of what this machine has stored.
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
    """Without what says to which conversation this shell belongs, or a message could go out in its name."""
    ours = ("T3", "CLAUDE", "CODEX", "ANTIGRAVITY", "HARNESS", "XDG_", "VIRTUAL_ENV", "PYTHON")  # fmt: skip
    env = {k: v for k, v in os.environ.items() if not k.startswith(ours)}
    path = f"{home}/.local/bin:{HOME}/.local/bin:/opt/homebrew/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"
    more = {"HOME": str(home), "PATH": path}
    if home == ACCOUNT:
        # The doctor and the skills ask what this account runs by itself. A home for a trial must never change that.
        more["XDG_RUNTIME_DIR"] = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"  # fmt: skip
    else:
        # The real ticket program has a sign-in.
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


# --- the same questions to both, at the same moment -----------------------------------------------------------------


def pretend(home: Path, real: Path = HOME) -> Path:
    """A home for one of the two, with a copy of what this machine has stored, and a small project. It names no other machine and has
    no sign-in, so nothing that is asked there reaches anybody."""
    its, there = state(home), state(real)
    its.mkdir(parents=True, mode=0o700)
    # A folder with many has one for each project, and here is only an invented one.
    single = [one for at in there.iterdir() if at.is_dir() and at.name != "vault" and len(all_ := [*at.glob("*.sqlite3")]) < 5 for one in all_]  # fmt: skip
    for one in single:
        if one.stat().st_size > MOST_DB:
            continue
        to = its / one.relative_to(there)
        to.parent.mkdir(mode=0o700, exist_ok=True)
        with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(f"{one.as_uri()}?mode=ro", uri=True, timeout=5)) as db, contextlib.closing(sqlite3.connect(to)) as copy:  # fmt: skip
            db.backup(copy)
        if to.exists():
            to.chmod(0o600)
    for one in there.glob("*.json"):
        shutil.copy(one, its / one.name)
    t3, at = real / ".t3/userdata", home / ".t3/userdata"
    if (t3 / "environment-id").is_file():
        at.mkdir(parents=True, mode=0o700)
        shutil.copy(t3 / "environment-id", at)
        for name in ("statev2.sqlite", "statev2.sqlite-wal", "statev2.sqlite-shm"):
            (at / name).symlink_to(t3 / name)
    # With other rules for Git, a clean checkout looks as if somebody had changed it.
    for name in (".gitconfig", ".config/git"):
        if (real / name).exists():
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).symlink_to(real / name)
    shop = home / "Documents/shop"
    shop.mkdir(parents=True)
    (shop / "prices.py").write_text("def price(n: int) -> int:\n    return n * 3\n")
    (shop / ".harness.toml").write_text('[live]\nput = "true"\nseen = "git rev-parse HEAD"\nback = "true"\n')  # fmt: skip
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
    """What is worse in the new answer, in a few words. Empty if nothing is. One that `must` work is no better for having failed before."""
    last = next((x.strip()[:160] for x in reversed(new[1].splitlines()) if x.strip()), "it says nothing")  # fmt: skip
    if new[0] == 124 != old[0]:
        return f"`{name}` doesn't end, and took {old[2]:.0f} s before"
    if new[0] and (must or new[0] != old[0]):
        return f"`{name}` ends with {new[0]}: {last}"
    if "Traceback (most recent call last)" in new[1] and "Traceback (most" not in old[1]:  # fmt: skip
        return f"`{name}` breaks off: {last}"
    if len(old[1].split()) > 5 and not new[1].strip():
        return f"`{name}` says nothing any more"
    # One that has only said that it doesn't know the command was quick.
    if new[0] == old[0] and new[2] > old[2] * SLOWER and new[2] > old[2] + SLOWER_S:
        return f"`{name}` takes {new[2]:.0f} s and took {old[2]:.0f} s before"
    return ""


def compare(old: str, new: str, real: Path = HOME, questions: tuple[tuple[str, ...], ...] = QUESTIONS + WAY_BACK) -> list[str]:  # fmt: skip
    """What the new one can't do that the old one can. Both get a home of their own, and each question goes to both at once, so a busy
    machine is the same for both. Only what is worse twice counts."""
    base = real / ".cache"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="harness-look-", dir=base, ignore_cleanup_errors=True
    ) as at:
        homes = [Path(at) / one for one in ("old", "new")]
        shop = pretend(homes[0], real).relative_to(homes[0])
        # Each has its own, because an answer can also write something down.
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
        # One after the other, when nothing else is asked.
        return [again for asked, bad in zip(questions, found, strict=True) if bad and (again := both(asked))]  # fmt: skip


# --- the real installation ------------------------------------------------------------------------------------------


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
    """Whether every hook of ours answers as it is registered, for Claude and for Codex. The session is one that nobody has."""
    from typing import cast

    # A setting we couldn't check isn't evidence against the version. Name only the file, known event and field.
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
        name = str(file.relative_to(HOME))
        try:
            if not file.is_file():
                # A missing settings file is ordinary. A dangling link or directory isn't.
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
    """What runs here by itself once an hour, if it hasn't. The two files are of the listener and of a timer, and either will do."""
    last = [one.stat().st_mtime for one in (state() / "listener/hour", state() / "known.json") if one.exists()]  # fmt: skip
    late = now - max(last, default=now)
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
    """What is wrong now and wasn't before this version came, and what a person has to do."""
    base = data()
    came: dict[str, Any] = note()
    program = str(folder(base / "runtime") / "bin/python")
    if came.get("commit") != (now := has(base / "runtime")):
        # Nobody has written down how it was before, so what is there now counts as known.
        came = {"commit": now, "old": "", "at": time.time(), "doctor": doctor(program)}
        write(came)
    skipped: list[str] = []
    bad, open_ = hooks(HOME, skipped=skipped), list[str]()
    if all_:
        aside = base / f"runtime-before-{came['old'][:8]}"
        # What agents have done with it since can break what worked in the first minute. The old one still lies there to compare.
        if came["old"] and has(aside) == came["old"] and time.time() - came["at"] > AGAIN_S:  # fmt: skip
            bad += compare(str(folder(aside) / "bin/python"), program)
        for key, one in doctor(program, skipped=skipped).items():
            # What a person has to approve in Codex this machine says itself, once an hour until it is done. Twice is no help.
            approves = one["state"] == "you" and one["code"].startswith("hooks.") and ".codex" in one["code"]  # fmt: skip
            if key not in came.get("doctor", {}) and not approves:
                text = f"{one['message']} {one.get('next', '')}".strip()
                (open_ if one["state"] == "you" else bad).append(text)
        if (now_ := time.time()) - came["at"] > HOUR_S / 2.2:
            # Some things show only after a while in use.
            bad += [*stopped(now_), *summed(came["at"], now_)]
        came["open"] = open_
        write(came)
    open_ = came.get("open", open_)
    return bad, list(dict.fromkeys([*open_, *skipped]))


# --- take and back --------------------------------------------------------------------------------------------------


def build(new: Path, python: str) -> Path:
    """The new program folder, out of a copy of the one that runs and the packages that came. What it needs from others stays as it is,
    or comes by the checksums of the lock. The folder keeps its name, which hooks and approvals say."""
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
    # All of them are called 0.0.0, so nothing may come out of a store of downloads.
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
    code, said, _ = run([python, "-I", "-m", "harness_cli", "skills", "install"], HOME, limit=UV_S)  # fmt: skip
    # 3: something that belongs to somebody else was left as it is.
    return "" if code in (0, 3) else f"the skills could not be placed: {said.strip()[-160:]}"  # fmt: skip


def take(commit: str, python: str, package: BinaryIO) -> tuple[str, list[str], list[str]]:  # fmt: skip
    """The word for what has become of it, what is worse, and what a person still has to do."""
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
        # A machine that was busy just then gets a second look.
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
    # Whoever sent it can be gone. What has begun here comes to an end nevertheless.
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
        # Only one is at work here, so these are from one that was ended in the middle.
        for one in (HOME / ".cache").glob("harness-look-*"):
            gone(one)
        if what == "take":
            word, bad, open_ = take(more[0], "".join(more[1:2]) or sys.executable, package)  # fmt: skip
            if bad:
                refused(more[0], bad[0])
            else:
                # It lies in the same place of the home folder, or in the very same place.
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
