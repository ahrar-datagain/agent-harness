import contextlib
import fcntl
import hashlib
import io
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, BinaryIO, cast

HOME = Path(os.path.expanduser("~"))
ACCOUNT = Path(pwd.getpwuid(os.getuid()).pw_dir)
NOWHERE = "0" * 40
KEPT = 5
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
REAL = {("brief",), ("radar",)}
SLOWER, SLOWER_S = 1.5, 2.0
ONE_S = 40
UV_S = 360


def data(home: Path = HOME) -> Path:
    return home / ".local/share/agent-harness"


def state(home: Path = HOME) -> Path:
    return home / ".local/state/agent-harness"


def folder(base: Path) -> Path:
    [found] = [one for one in base.iterdir() if (one / "release.json").is_file()]
    return found


def has(base: Path) -> str:
    with contextlib.suppress(OSError, ValueError, KeyError):
        return json.loads((folder(base) / "release.json").read_text())["installed_revision"]
    return ""


def clean(home: Path = HOME) -> dict[str, str]:
    ours = ("T3", "CLAUDE", "CODEX", "ANTIGRAVITY", "HARNESS", "XDG_", "VIRTUAL_ENV", "PYTHON")
    env = {k: v for k, v in os.environ.items() if not k.startswith(ours)}
    path = f"{home}/.local/bin:{HOME}/.local/bin:/opt/homebrew/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"
    more = {"HOME": str(home), "PATH": path}
    if home == ACCOUNT:
        more["XDG_RUNTIME_DIR"] = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    else:
        more |= {"HARNESS_COLOPHON_BIN": "/nonexistent/none", "PYTHONDONTWRITEBYTECODE": "1"}
    return env | more


def run(call: list[str], at: Path, home: Path = HOME, limit: float = ONE_S, text: str = "") -> tuple[int, str, float]:
    began = time.monotonic()
    its = subprocess.Popen(call, cwd=at, env=clean(home), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, code = its.communicate(text.encode(), limit)[0], its.returncode
    except subprocess.TimeoutExpired:
        out, code = b"", 124
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(its.pid, signal.SIGKILL)
    return code, out.decode(errors="replace"), time.monotonic() - began


def lists(there: Path, its: Path, all_: bool) -> None:
    for one in there.iterdir():
        found = list[Path]()
        size = 0
        for file in [one] if one.is_file() else one.rglob("*"):
            if one.name in SECRET or size > MOST:
                break
            with contextlib.suppress(FileNotFoundError):
                if file.is_file() and not file.is_symlink() and not file.name.endswith(("-wal", "-shm", ".lock", ".turn")):
                    size += file.stat().st_size
                    found.append(file)
        if size > MOST or not all_ and sum(file.suffix == ".sqlite3" for file in found) > 4:
            continue
        for file in found:
            to = its / file.relative_to(there)
            to.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with contextlib.suppress(OSError, sqlite3.Error):
                if file.suffix != ".sqlite3":
                    shutil.copy(file, to)
                    continue
                with (
                    contextlib.closing(sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True, timeout=5)) as db,
                    contextlib.closing(sqlite3.connect(to)) as copy,
                ):
                    db.backup(copy)
                to.chmod(0o600)


def threads(real: Path, to: Path, project: str) -> None:
    with contextlib.closing(sqlite3.connect(to, uri=True, isolation_level=None)) as db:
        until = time.monotonic() + ONE_S / 2
        db.set_progress_handler(lambda: time.monotonic() > until, 10_000)
        db.execute("ATTACH ? AS t3", (f"{real.as_uri()}?mode=ro",))
        shape = db.execute("""
            SELECT name, tbl_name, sql, (SELECT group_concat('"' || name || '"') FROM pragma_table_info(m.name, 't3')),
                EXISTS (SELECT 1 FROM pragma_index_list(m.name, 't3') l JOIN pragma_index_info(l.name, 't3') i WHERE i.seqno = 0 AND i.name = 'thread_id')
            FROM t3.sqlite_master m WHERE type IN ('table', 'index') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type <> 'table'""").fetchall()
        words = tuple(name for name, _, sql, *_ in shape if sql.startswith("CREATE VIRTUAL"))
        db.execute(
            f"CREATE TEMP TABLE kept AS SELECT thread_id its FROM t3.{T3}threads WHERE project_id IN (SELECT project_id FROM t3.projection_projects WHERE workspace_root = ?) ORDER BY created_at DESC LIMIT 200",
            (project,),
        )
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
            steps.append(f"INSERT INTO main.{name}({columns}) SELECT {columns} FROM {part}")
        db.executescript(";\n".join([*steps, "COMMIT"]))


def pretend(home: Path, real: Path = HOME, all_: bool = False) -> Path:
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
    (settings / "host.toml").write_text(f'[machines.there]\nssh = "there"\nfolder = "~/trips"\npython = "{python}"\nuv = "{uv}"\ncheckouts = []\n')
    for name in (".gitconfig", ".config/git"):
        if (real / name).exists():
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).symlink_to(real / name)
    shop = home / "Documents/shop"
    shop.mkdir(parents=True)
    (shop / "prices.py").write_text("def price(n: int) -> int:\n    return n * 3\n")
    (shop / ".harness.toml").write_text('[live]\nput = "true $COMMIT"\nseen = "git rev-parse HEAD"\nback = "true"\n')
    program = data(home) / "runtime/program"
    program.mkdir(parents=True)
    (program / "release.json").write_text(json.dumps({"installed_revision": NOWHERE, "previous_revision": ""}))
    git = ["git", "-c", "user.name=a", "-c", "user.email=a@example.org", "-c", "maintenance.auto=false"]
    for words in (["init", "-qb", "main"], ["add", "."], ["commit", "-qm", "First"]):
        run([*git, *words], shop, home)
    return shop


type Said = tuple[int, str, float]


def checkout(real: Path = HOME) -> Path | None:
    known = [state(real) / "checkout.json"]
    with contextlib.suppress(OSError, ValueError, KeyError):
        known.append(Path(json.loads(known[0].read_text())["path"]))
    known.append(real / "Documents/agent-harness")
    return next((one for one in known if (one / ".git").exists()), None)


def ask(python: str, home: Path, at: Path, asked: tuple[str, ...]) -> Said:
    return run([python, "-I", "-m", "harness_cli", *asked], at, home)


def worse(name: str, old: Said, new: Said, must: bool = False) -> str:
    last = next((x.strip()[:160] for x in reversed(new[1].splitlines()) if x.strip()), "it says nothing")
    if new[0] == 124 != old[0]:
        return f"`{name}` doesn't end, and took {old[2]:.0f} s before"
    if new[0] and (must or new[0] != old[0]):
        return f"`{name}` ends with {new[0]}: {last}"
    if "Traceback (most recent call last)" in new[1] and "Traceback (most" not in old[1]:
        return f"`{name}` breaks off: {last}"
    if len(old[1].split()) > 5 and not new[1].strip():
        return f"`{name}` says nothing any more"
    if new[0] == old[0] and new[2] > old[2] * SLOWER and new[2] > old[2] + SLOWER_S:
        return f"`{name}` takes {new[2]:.0f} s and took {old[2]:.0f} s before"
    return ""


def compare(old: str, new: str, real: Path = HOME, questions: tuple[tuple[str, ...], ...] = QUESTIONS + WAY_BACK) -> list[str]:
    base = real / ".cache"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="harness-look-", dir=base, ignore_cleanup_errors=True) as at:
        homes = [Path(at) / one for one in ("old", "new")]
        shop = pretend(homes[0], real).relative_to(homes[0])
        shutil.copytree(homes[0], homes[1], symlinks=True)

        real_one = checkout(real)

        def both(asked: tuple[str, ...]) -> str:
            at = real_one if asked in REAL else None
            with ThreadPoolExecutor(2) as two:
                both_ = [two.submit(ask, python, home, at or home / shop, asked) for python, home in zip((old, new), homes, strict=True)]
            was, now = (one.result() for one in both_)
            return worse(f"harness {' '.join(asked)}", was, now, asked in WAY_BACK)

        with ThreadPoolExecutor(2) as some:
            found = [*some.map(both, questions)]
        return [again for asked, bad in zip(questions, found, strict=True) if bad and (again := both(asked))]


def doctor(python: str, *, skipped: list[str] | None = None) -> dict[str, dict[str, Any]]:
    _, said, _ = run([python, "-I", "-m", "harness_cli", "doctor", "--json"], HOME, limit=DOCTOR_S)
    with contextlib.suppress(ValueError, KeyError):
        rows = json.loads(said[said.index("{") :])["checks"]
        about = ("hooks.", "skills.", "everywhere.", "t3.delivery", "t3.run_sync")
        found: dict[str, dict[str, Any]] = {}
        for one in rows:
            if skipped is not None and one["code"].startswith("hooks.loss.") and one.get("note") and one["state"] == "unknown":
                skipped.append(f"{one['message']} {one.get('next', '')}".strip())
            if one["code"].startswith(about) and not one.get("note") and one["state"] != "ok":
                found[f"{one['code']} {re.sub(r'[0-9]+', '#', one['message'])[:80]}"] = one
        return found
    return {"doctor": {"code": "doctor", "state": "fix", "message": f"The doctor gives no answer: {said.strip()[-120:]}"}}


def hooks(shop: Path, *, skipped: list[str] | None = None) -> list[str]:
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
        for flag, off in (("disableAllHooks", True), ("disabled", True), ("enabled", False)):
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
        except (ValueError, RecursionError):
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
            if event not in ("SessionStart", "PreToolUse", "PostToolUse", "UserPromptSubmit"):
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
                    if not isinstance(call, str) or not call.strip() or re.search(r"[\x00\ud800-\udfff]", call):
                        unavailable(where, "invalid handler command")
                        continue
                    if "agent-harness" in call:
                        yield event, call

    bad = list[str]()
    (HOME / ".cache").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="harness-look-", dir=HOME / ".cache", ignore_cleanup_errors=True) as own:
        for file in (HOME / ".claude/settings.json", HOME / ".codex/hooks.json"):
            for event, call in commands(file):
                given = {
                    "session_id": "after-install-probe",
                    "cwd": str(shop),
                    "hook_event_name": event,
                    "prompt": "hello",
                    "source": "startup",
                    "transcript_path": "",
                }
                given |= {"tool_name": "Bash", "tool_input": {"command": "true"}} if "Tool" in event else {}
                try:
                    code, said, _ = run(["bash", "-c", call], shop, Path(own), text=json.dumps(given))
                except (OSError, ValueError):
                    unavailable(f"{file.relative_to(HOME)} {event}", "cannot start the hook")
                    continue
                if code or "Traceback" in said or '"deny"' in said or '"block"' in said:
                    bad.append(
                        f"the hook for {event} in {file.parent.name} {'stops an agent' if not code else f'ends with {code}'}: {' '.join(said.split())[-120:]}"
                    )
    for reason, count in missing.items():
        message = reason if count == 1 else f"{reason} ({count} times)"
        if skipped is None:
            print(message, file=sys.stderr)
        else:
            skipped.append(message)
    return bad


def stopped(now: float) -> list[str]:
    try:
        late = now - (state() / "listener/hour").stat().st_mtime
    except FileNotFoundError:
        return []
    return [f"the hourly look ran last {late / 60:.0f} minutes ago"] if late > 1.4 * HOUR_S else []


def summed(since: float, now: float) -> list[str]:
    file = HOME / ".t3/userdata/statev2.sqlite"
    runs, items = "orchestration_v2_projection_runs", "orchestration_v2_projection_turn_items"
    when = "unixepoch(json_extract(payload_json, '$.{}'))".format
    counts = {True: 0, False: 0}
    hours = {True: 0.0, False: 0.0}
    with contextlib.suppress(OSError, sqlite3.Error), contextlib.closing(sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute(
            f"SELECT thread_id, {when('startedAt')}, {when('completedAt')} FROM {runs} WHERE {when('startedAt')} > ?", (since - 86_400,)
        ).fetchall()
        for _, began, ended in rows:
            end = min(ended or now, now)
            hours[True] += max(0, end - max(began, since)) / HOUR_S
            hours[False] += max(0, min(end, since) - began) / HOUR_S
        its = json.dumps([*{one[0] for one in rows}])
        for (at,) in db.execute(
            f"SELECT unixepoch(updated_at) FROM {items} WHERE thread_id IN (SELECT value FROM json_each(?)) AND type = 'compaction'", (its,)
        ):
            if since - 86_400 < at <= now:
                counts[at > since] += 1
    if counts[True] < 8 or not hours[False] or not hours[True]:
        return []
    now_, was = counts[True] / hours[True], counts[False] / hours[False]
    return [f"agents are summed up {now_:.1f} times for each hour of their work, and were {was:.1f} times before"] if now_ > 2.5 * was else []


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
        if came["old"] and has(aside) == came["old"] and time.time() - came["at"] > AGAIN_S:
            bad += compare(str(folder(aside) / "bin/python"), program)
        for key, one in doctor(program, skipped=skipped).items():
            approves = one["state"] == "you" and one["code"].startswith("hooks.") and ".codex" in one["code"]
            if key not in came.get("doctor", {}) and not approves:
                text = f"{one['message']} {one.get('next', '')}".strip()
                (open_ if one["state"] == "you" else bad).append(text)
        if (now_ := time.time()) - came["at"] > HOUR_S / 2.2:
            bad += [*stopped(now_), *summed(came["at"], now_)]
        came["open"] = open_
        write(came)
    open_ = came.get("open", open_)
    return bad, list(dict.fromkeys([*open_, *skipped]))


def need(at: Path, *words: str) -> str:
    code, said, _ = run(list(words), at, limit=120)
    if code:
        raise (TimeoutError if code == 124 else OSError)(f"{words[0]} {words[1]}: {' '.join(said.split())[-300:]}")
    return said.strip()


def tools(pin: dict[str, str], *, check: bool = False, base: Path = data(), fetch: Callable[..., object] = need) -> dict[str, str]:
    base.mkdir(parents=True, exist_ok=True)
    version, uv = pin["python"], base / f"uv-{pin['uv']}/bin/uv"
    if not uv.is_file():
        with tempfile.TemporaryDirectory(dir=base) as temp:
            fetch(base, "uv", "--no-config", "pip", "install", "--target", temp, f"uv=={pin['uv']}")
            uv.parent.mkdir(parents=True, exist_ok=True)
            Path(temp, "bin/uv").replace(uv)
    install, pattern = base / "python", f"cpython-{version}-*/bin/python3"
    if not any(install.glob(pattern)):
        fetch(base, str(uv), "--no-config", "python", "install", "--no-bin", "--install-dir", str(install), version)
    python = str(next(install.glob(pattern), install / "missing").resolve(strict=True))
    found = {"python": python, "uv": str(uv)}
    if check:
        return found
    agent = base / f"agent-python-{version}-{hashlib.sha256(pin['agents'].encode()).hexdigest()[:12]}"
    if not agent.exists():
        with tempfile.TemporaryDirectory(dir=base) as temp:
            env = Path(temp, "env")
            need(base, str(uv), "venv", "--relocatable", "--python", python, str(env))
            need(base, str(uv), "pip", "install", "--python", str(env), "--only-binary=:all:", *pin["agents"].split())
            need(base, str(env / "bin/python3"), "-Ic", "import requests, yaml, cryptography, sqlite3")
            env.rename(agent)
    found["python3"] = str(agent / "bin/python3")
    return found


def sqlite(python: str) -> str:
    base = data()
    query = 'import sqlite3;print(sqlite3.sqlite_version,sqlite3.connect(":memory:").execute("select sqlite_source_id()").fetchone()[0][:4])'
    sql, year = need(base, python, "-Ic", query).split()
    cli = base / f"sqlite3-{sql}"
    if not cli.exists():
        code = int("".join(f"{int(x):02}" for x in sql.split("."))) * 100
        with tempfile.TemporaryDirectory(dir=base) as temp:
            need(Path(temp), "curl", "-fsSL", f"https://www.sqlite.org/{year}/sqlite-tools-linux-x64-{code}.zip", "-o", "sql.zip")
            binary = Path(zipfile.ZipFile(Path(temp, "sql.zip")).extract("sqlite3", temp))
            binary.chmod(0o755)
            if need(base, str(binary), "--version").split()[0] != sql:
                raise OSError("SQLite versions differ")
            binary.rename(cli)
    return str(cli)


def managed(entry: Path, receipt: Path) -> bool:
    if receipt.is_symlink():
        return False
    if not os.path.lexists(entry):
        return not os.path.lexists(receipt)
    if entry.name != "python3":
        return entry.is_symlink() and receipt.is_file() and os.readlink(entry) == receipt.read_text()
    info = entry.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o755:
        return False
    if receipt.is_file():
        expected = receipt.read_bytes()
    elif sys.platform == "linux" and not receipt.exists():
        expected = (
            "#!/bin/sh\n# Python for agents, newest, with the packages Ubuntu's own has. Ubuntu's own is /usr/bin/python3\n"
            f'p={data()}/agent-python/bin/python3\n[ -x "$p" ] || p=/usr/bin/python3\nexec "$p" "$@"\n'
        ).encode()
    else:
        return False
    return info.st_size == len(expected) and entry.read_bytes() == expected


def declaration(text: str) -> str:
    doc = tomllib.loads(text)
    if not text.rstrip().endswith("\n[end]") or doc.keys() != {"row", "end"} or doc["end"] != {} or not isinstance(doc["row"], list):
        return ""
    rows = [r for r in cast(list[dict[str, Any]], doc["row"]) if r.get("id") == "programs.agent-python"]
    if len(rows) != 1 or rows[0].keys() != {"id", "what", "program"} or rows[0]["program"] != ["python3"]:
        return ""
    what = rows[0]["what"]
    if not isinstance(what, str) or not what.strip():
        return ""
    return f'[[row]]\nid = "programs.agent-python"\nwhat = {json.dumps(what, ensure_ascii=False)}\nprogram = ["python3"]\n[end]\n'


def select(program: Path) -> None:
    file = HOME / ".config/agent-harness/everywhere.toml"
    if file.is_symlink() or not file.is_file() or (program / "pending").is_dir():
        return
    try:
        text = file.read_bytes().decode()
        if not declaration(text):
            return
        record = json.loads((program / "release.json").read_text())
        pin = record.get("tools")
        if not pin and (root := checkout()):
            pin = json.loads(need(root, "git", "show", f"{record['installed_revision']}:runtime.json"))
        if not pin:
            return
        bin_ = HOME / ".local/bin"
        bin_.mkdir(parents=True, exist_ok=True)
        commands = ("python3", "uv", "sqlite3") if sys.platform == "linux" else ("python3",)
        markers = {name: data() / f".selected-{name}" for name in commands}
        wanted = {name: os.path.lexists(bin_ / name) for name, marker in markers.items() if managed(bin_ / name, marker)}
        if not wanted:
            return
        chosen = tools(pin, check="python3" not in wanted)
        for name, replacing in wanted.items():
            if file.is_symlink() or file.read_bytes() != text.encode():
                return
            target = sqlite(chosen["python"]) if name == "sqlite3" else chosen[name]
            entry, marker = bin_ / name, markers[name]
            saved = f'#!/bin/sh\nexec {shlex.quote(target)} "$@"\n' if name == "python3" else target
            if marker.is_file() and marker.read_bytes() == saved.encode():
                continue
            with tempfile.TemporaryDirectory(dir=bin_) as temp:
                fresh = Path(temp, name)
                if name == "python3":
                    fresh.write_text(saved)
                    fresh.chmod(0o755)
                else:
                    fresh.symlink_to(target)
                if file.is_symlink() or file.read_bytes() != text.encode() or not managed(entry, marker) or os.path.lexists(entry) != replacing:
                    continue
                if replacing:
                    fresh.replace(entry)
                else:
                    os.link(fresh, entry, follow_symlinks=False)
                with tempfile.TemporaryDirectory(dir=marker.parent) as stage:
                    new = Path(stage, name)
                    new.write_text(saved)
                    new.replace(marker)
    except (OSError, ValueError, AttributeError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        print(f"Could not finish selecting agent programs: {exc}", file=sys.stderr)


def build(new: Path, python: str) -> Path:
    mine, info = data() / "runtime", json.loads((new / "package.json").read_text())
    program = new / "runtime" / (folder(mine).name if has(mine) else "program")
    selected = dict[str, str]()
    if "tools" in info:
        try:
            selected = tools(info["tools"], check=True)
        except OSError as exc:
            if not python:
                raise
            python = str((folder(mine) / "bin/python").resolve()) if has(mine) else python
            print(f"Keeping the installed tools until the next hour: {exc}", file=sys.stderr)

    def does(*words: str) -> None:
        need(new, selected.get("uv", "uv"), "--no-config", *words)

    does("venv", "-q", "--python", selected.get("python", python), str(program))
    into = ("--python", str(program / "bin/python"))
    does("pip", "install", "-q", "--no-deps", "--require-hashes", "--link-mode", "copy", *into, "-r", "needs.txt")
    wheels = sorted((new / "wheels").glob("*.whl"))
    does("--no-cache", "pip", "install", "-q", "--offline", "--no-deps", "--reinstall", "--link-mode", "copy", *into, *map(str, wheels))
    [site] = program.glob("lib/python*/site-packages")
    does("pip", "check", "-q", *into)
    for one in wheels:
        with zipfile.ZipFile(one) as packed:
            for file in packed.namelist():
                if ".dist-info/" not in file and not file.endswith("/") and (site / file).read_bytes() != packed.read(file):
                    raise OSError(f"{file} isn't what came")
    for one in (program / "bin").iterdir():
        if one.is_file() and not one.is_symlink() and one.stat().st_size < 100_000:
            text, mode = one.read_text(), one.stat().st_mode
            if str(new) in text:
                one.write_text(text.replace(f"{new}/runtime", str(mine)))
                one.chmod(mode)
    if "tools" in info and not selected:
        pending = program / "pending"
        pending.mkdir()
        for item in ("wheels", "package.json", "needs.txt"):
            (new / item).rename(pending / item)
    record = {"installed_revision": info["commit"], "previous_revision": has(mine), "tools": info.get("tools")}
    (program / "release.json").write_text(json.dumps(record, indent=2) + "\n")
    (program / "release.json").chmod(0o600)
    return program


def gone(at: Path) -> None:
    if at.exists():
        subprocess.run(["chmod", "-R", "u+w", str(at)], check=False)
        shutil.rmtree(at, ignore_errors=True)


def skills(python: str) -> str:
    code, said, _ = run([python, "-I", "-m", "harness_cli", "skills", "install"], HOME, limit=UV_S)
    return "" if code in (0, 3) else f"the skills could not be placed: {said.strip()[-160:]}"


def take(
    commit: str,
    python: str,
    package: BinaryIO,
    *,
    prepared: Path | None = None,
    confirm: Callable[[], bool] | None = None,
    still: Callable[[], bool] | None = None,
    batch: str = "",
) -> tuple[str, list[str], list[str]]:
    base, new = data(), prepared or data() / ".new"
    base.mkdir(parents=True, exist_ok=True)
    was = has(base / "runtime")
    if was == commit:
        return "has it", *looks(all_=True)
    gone(new)
    new.mkdir()
    try:
        with tarfile.open(fileobj=package, mode="r|gz") as tar:
            tar.extractall(new, filter="data")
        if confirm and json.loads((new / "package.json").read_bytes())["commit"] != commit:
            raise ValueError("The package is for another version.")
        program = build(new, python)
        code, said, _ = run([str(program / "bin/python"), "-I", "-c", "import harness_core.neighbours, harness_core.move, harness_cli"], HOME)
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
    if confirm and not confirm():
        return "not taken", ["The installation or permission to switch changed."], []
    for kind in ("skill-revisions", "skill-releases"):
        (base / kind).mkdir(exist_ok=True)
        for one in (new / kind).iterdir():
            if not (base / kind / one.name).exists():
                one.rename(base / kind / one.name)
    aside = base / f"runtime-before-{was[:8]}"
    if was:
        gone(aside)
    if still and not still():
        return "not taken", ["The installation or permission to switch changed."], []
    came: dict[str, Any] = {"commit": commit, "old": was, "at": time.time(), "doctor": before}
    if batch:
        came["catch_up"] = batch
    write(came)
    if was:
        (base / "runtime").rename(aside)
    (new / "runtime").rename(base / "runtime")
    gone(new)
    launcher = HOME / ".local/bin/harness"
    if not launcher.exists():
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.unlink(missing_ok=True)
        launcher.symlink_to(folder(base / "runtime") / "bin/harness")
    here = str(folder(base / "runtime") / "bin/python")
    select(folder(base / "runtime"))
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
    kept = sorted(base.glob("runtime-before-*"), key=lambda one: one.stat().st_ctime, reverse=True)
    for one in kept[KEPT:]:
        gone(one)
    return "took it", [], open_


def back(commit: str, batch: str = "") -> str:
    base = data()
    now = has(base / "runtime")
    if batch and (came := note()).get("catch_up") == batch and came.get("commit") == now:
        commit = came["old"]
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
    select(folder(base / "runtime"))
    skills(str(folder(base / "runtime") / "bin/python"))
    write({"commit": has(base / "runtime"), "old": now, "at": time.time(), "doctor": {}})
    return has(base / "runtime")


def forward(checkout: Path, commit: str) -> None:

    def git(*words: str) -> str | None:
        code, said, _ = run(["git", *words], checkout, limit=60)
        return None if code else said.strip()

    if not (checkout / ".git").is_dir() or git("symbolic-ref", "--short", "HEAD") != "main" or git("status", "--porcelain", "--untracked-files=no") != "":
        return
    for one in (git("remote") or "").split():
        if git("cat-file", "-e", f"{commit}^{{commit}}") is not None:
            break
        git("fetch", "-q", one, f"+refs/heads/main:refs/remotes/{one}/main")
    git("merge", "-q", "--ff-only", commit)


def refused(commit: str, why: str) -> None:
    folder_ = state() / "pair-updater"
    folder_.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps({"hold": True, "old": has(data() / "runtime"), "rev": commit, "reason": why[:300]})
    new = folder_ / ".release.new"
    new.write_text(text)
    new.replace(folder_ / "release.last.json")


def retry() -> None:
    base = data()
    with (base / ".taking").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        program = folder(base / "runtime")
        pending = program / "pending"
        if pending.is_dir():
            new = base / ".new"
            gone(new)
            ready = build(shutil.copytree(pending, new), "")
            shutil.copy2(program / "release.json", ready / "release.json")
            need(new, str(ready / "bin/python"), "-Ic", "import harness_core.neighbours, harness_cli")
            program.rename(new / "before")
            ready.rename(program)
            gone(new)
        select(program)


def _identity() -> list[int]:
    runtime = data() / "runtime"
    installed = (folder(runtime) / "release.json").stat()
    return [runtime.stat().st_ctime_ns, installed.st_ino, installed.st_ctime_ns]


def _invalidate() -> None:
    came = note()
    if "stamp" in came or "pending" in came:
        came.pop("stamp", None)
        came.pop("pending", None)
        write(came)


def _catch_up(more: list[str], stream: BinaryIO) -> tuple[str, list[str], list[str]]:
    expected, stamp, batch, revisions, size, commit, _, *checkouts = more
    skipped = revisions.split(",")
    no = "not taken", ["The installation or permission to switch changed."], list[str]()
    if not batch or not stamp or not expected or expected in skipped or len(skipped) < 2 or skipped[0] != commit:
        return no
    with (data() / ".taking").open("a") as lock:

        def matches(field: str) -> bool:
            came = note()
            return (
                has(data() / "runtime") == expected
                and came.get("commit") == expected
                and came.get(field) == stamp
                and came.get("identity") == _identity()
                and not held(expected, commit, skipped)
            )

        def confirm() -> bool:
            print("HARNESS PREPARED", flush=True)
            signal.alarm(60)
            try:
                if stream.readline(32) != b"switch\n":
                    return False
            finally:
                signal.alarm(0)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return matches("pending")

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not matches("stamp"):
            return no
        came = note()
        came["pending"] = came.pop("stamp")
        write(came)
        fcntl.flock(lock, fcntl.LOCK_UN)
        print("HARNESS MATCH", flush=True)
        signal.alarm(120)
        try:
            content = stream.read(int(size))
        finally:
            signal.alarm(0)
        if len(content) != int(size):
            return no
        with tempfile.TemporaryDirectory(dir=data()) as work:
            word, bad, steps = take(
                commit, sys.executable, io.BytesIO(content), prepared=Path(work) / "new", confirm=confirm, still=lambda: matches("pending"), batch=batch
            )
        fcntl.flock(lock, fcntl.LOCK_UN)
        if word == "took it":
            for checkout in {HOME / one for one in checkouts}:
                forward(checkout, commit)
        return word, bad, steps


def _receipt() -> dict[str, str]:
    came = note()
    commit = has(data() / "runtime")
    stamp = came.get("stamp", "")
    if (
        not re.fullmatch("[a-f0-9]{40}", commit)
        or came.get("commit") != commit
        or not re.fullmatch("[a-f0-9]{32}", stamp)
        or came.get("pending")
        or came.get("identity") != _identity()
    ):
        raise ValueError("Installation receipt changed.")
    parent = data().stat()
    seed = came.get("seed", stamp)
    if not re.fullmatch("[a-f0-9]{32}", seed) or ("seed" in came and (seed == stamp or not re.fullmatch("[a-f0-9]{64}", came.get("operation", "")))):
        raise ValueError("Invalid installation lineage.")
    site = hashlib.sha256(json.dumps([parent.st_dev, parent.st_ino, seed]).encode()).hexdigest()
    return dict(has=commit, stamp=stamp, site=site, operation=came.get("operation", ""))


def _receive(more: list[str], stream: BinaryIO) -> bool:
    old, digest, site, operation, size, content_digest, commit, *checkouts = more
    if not re.fullmatch("[a-f0-9]{64}", operation) or old == commit or not re.fullmatch("[a-f0-9]{40}", commit):
        return False
    with (data() / ".taking").open("a") as lock:

        def matches() -> bool:
            prior = _receipt()
            return prior["has"] == old and prior["site"] == site and hashlib.sha256(prior["stamp"].encode()).hexdigest() == digest and not held(old, commit)

        def confirm() -> bool:
            print("HARNESS PREPARED", flush=True)
            signal.alarm(60)
            try:
                if stream.readline(32) != b"switch\n":
                    return False
            finally:
                signal.alarm(0)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return matches()

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not matches():
            return False
        before = note()
        fcntl.flock(lock, fcntl.LOCK_UN)
        print("HARNESS MATCH", flush=True)
        signal.alarm(120)
        try:
            content = stream.read(int(size))
        finally:
            signal.alarm(0)
        if len(content) != int(size) or hashlib.sha256(content).hexdigest() != content_digest:
            return False
        with tempfile.TemporaryDirectory(dir=data()) as work:
            word, bad, _ = take(commit, sys.executable, io.BytesIO(content), prepared=Path(work) / "new", confirm=confirm, still=matches)
        if word != "took it" or bad or has(data() / "runtime") != commit or (came := note()).get("commit") != commit:
            return False
        stamp = os.urandom(16).hex()
        if stamp in (before["stamp"], before.get("seed")):
            return False
        write(came | dict(seed=before.get("seed", before["stamp"]), stamp=stamp, operation=operation, identity=_identity()))
        fcntl.flock(lock, fcntl.LOCK_UN)
    for checkout in {HOME / one for one in checkouts}:
        forward(checkout, commit)
    return True


def main(words: list[str], package: BinaryIO) -> int:
    for one in (signal.SIGHUP, signal.SIGPIPE):
        signal.signal(one, signal.SIG_IGN)
    what, *more = words
    base = data()
    if what == "check":
        os.environ.pop("UV_PYTHON_DOWNLOADS", None)
        try:
            chosen = tools(json.loads(Path("runtime.json").read_text()), check=True)
        except OSError as exc:
            print(exc, file=sys.stderr)
            return os.EX_TEMPFAIL
        os.environ.update(UV_PYTHON=chosen["python"], PATH=f"{Path(chosen['uv']).parent}:{os.environ['PATH']}")
        os.execvp(more[0], more)
    if what in ("receipt", "receive"):
        try:
            if what == "receipt" and (len(more) != 1 or not re.fullmatch("[a-f0-9]{32}", more[0])):
                return 1
            if what == "receive" and not _receive(more, package):
                return 1
            with (base / ".taking").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                proof = _receipt()
            word = "receipt " + more[0] if what == "receipt" else "took it"
            print(json.dumps(dict(word=word, bad=[], steps=[], **proof)), flush=True)
            return 0
        except (OSError, ValueError, TypeError, KeyError):
            return 1
    if what == "has":
        print(has(base / "runtime"))
        return 0
    base.mkdir(parents=True, exist_ok=True)
    if what == "take-after":
        word, bad, open_ = _catch_up(more, package)
        print(json.dumps({"word": word, "has": has(base / "runtime"), "bad": bad, "steps": open_}), flush=True)
        return 1 if bad else 0
    if what == "look" and not has(base / "runtime"):
        print(json.dumps({"word": "looked", "has": "", "bad": [], "steps": []}))
        return 0
    word, bad, open_, stamp = "looked", list[str](), list[str](), ""
    with (base / ".taking").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if what in ("take", "take-if", "back"):
            _invalidate()
        for one in (HOME / ".cache").glob("harness-look-*"):
            gone(one)
        if what in ("take", "take-if"):
            expected = more.pop(0) if what == "take-if" else None
            current = has(base / "runtime") if expected is not None else ""
            if expected is not None and current == more[0]:
                word = "has it"
            elif expected is not None and (not expected or current != expected or held(expected, more[0])):
                word, bad = "not taken", ["The installed version changed or a hold prevents this retry."]
            else:
                word, bad, open_ = take(more[0], "".join(more[1:2]) or sys.executable, package)
                if bad:
                    refused(more[0], bad[0])
                else:
                    if word == "took it" and (came := note()).get("commit") == more[0]:
                        stamp = os.urandom(16).hex()
                        write(came | {"stamp": stamp, "identity": _identity()})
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
        print(json.dumps({"word": word, "has": has(base / "runtime"), "bad": bad, "steps": open_, "stamp": stamp}), flush=True)
    return 1 if bad else 0


def held(old: str, commit: str, skipped: list[str] | None = None) -> bool:
    folder_ = state() / "pair-updater"
    try:
        versions = set(skipped or [commit])
        if {f"runtime-before-{x[:8]}" for x in versions}.intersection(os.listdir(data())):
            return True
        try:
            came: dict[str, Any] = json.loads(_note().read_bytes())
        except FileNotFoundError:
            came = {}
        if type(came) is not dict or came.get("commit", old) != old or came.get("old") in versions:
            return True
        try:
            notes = os.listdir(folder_)
        except FileNotFoundError:
            return False
        sources = versions | {old} if skipped else {old}
        for name in notes:
            if name.endswith(".last.json"):
                note: dict[str, Any] = json.loads((folder_ / name).read_bytes())
                if type(note) is not dict or type(note.get("hold")) is not bool:
                    return True
                if note["hold"] and (note.get("old", old) in sources or note.get("rev", commit) in versions):
                    return True
    except (OSError, ValueError, TypeError):
        return True
    return False


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.buffer))
