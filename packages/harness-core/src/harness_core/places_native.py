import json
import re
import subprocess
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Final

from harness_core import catalog, files, limits_read, machine_table, neighbours, paths, processes, roster_advice
from harness_core.leak.repository import OID
from harness_core.neighbours import Row
from harness_core.places_files import Stays
from harness_core.trip import Machine


def environment(home: Path) -> str:
    if home.is_absolute():
        try:
            raw = files.read_bytes(home / "userdata/environment-id")
            if raw and re.fullmatch(rb"[\w-]{1,64}", raw.strip()):
                return raw.strip().decode("ascii")
        except neighbours.broken():
            pass
    return ""


def models(home: Path, now: float) -> Row:
    if not (machine := environment(home)):
        return {}
    try:
        snapshot = catalog.Catalog(home=home, now=datetime.fromtimestamp(now, UTC), max_age_hours=catalog.DEFAULT_MAX_AGE_HOURS)
        ready = snapshot.ready()
        fresh = roster_advice.placement_targets(snapshot)
        limits = limits_read.said(snapshot, ready, state=paths.resolve().state / "native" / machine)
        if snapshot.record.broken or machine != environment(home):
            return {}
        return {"environmentId": machine, "providers": ready, "fresh": fresh | {"review": [], "readers": []}, **limits}
    except neighbours.broken():
        return {}


_COMMAND: Final = "python.exe -I -S -B -X utf8 -"
_PROBE: Final = r"""
import ctypes as ct, json, os, sqlite3, subprocess, threading, time
from contextlib import closing
from pathlib import Path

def ticks():
    idle, kernel, user = (ct.c_uint64() for _ in range(3))
    if not ct.windll.kernel32.GetSystemTimes(ct.byref(idle), ct.byref(kernel), ct.byref(user)):
        raise OSError("processor measurement unavailable")
    return idle.value, kernel.value + user.value

def capacity(before, running):
    time.sleep(max(0, .2 - (time.monotonic() - before[2])))
    memory = (ct.c_uint64 * 8)(64)
    if not ct.windll.kernel32.GlobalMemoryStatusEx(ct.byref(memory)):
        raise OSError("memory measurement unavailable")
    idle, total = ticks()
    elapsed = total - before[1]
    if not 0 <= idle - before[0] <= elapsed or not elapsed:
        raise OSError("processor measurement unavailable")
    return [round(100 * (1 - (idle - before[0]) / elapsed), 2), memory[2] / (1 << 30), running, memory[1] / (1 << 30), time.time()]

def probe(machine, repos, project, base, branch, seconds):
    end = time.monotonic() + seconds
    stop = threading.Timer(seconds, os._exit, (1,))
    stop.daemon = True
    stop.start()
    data = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3") / "userdata"
    if (data / "environment-id").read_text().strip() != machine:
        return
    before = (*ticks(), time.monotonic())
    with closing(sqlite3.connect((data / "statev2.sqlite").as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        running, = db.execute('''SELECT count(DISTINCT thread_id) FROM orchestration_v2_projection_runs
                                WHERE status IN ('starting','preparing','running')''').fetchone()
        db.create_function("leaf", 1, lambda path: Path(path).name.casefold())
        rows = db.execute('''
            SELECT project_id, workspace_root FROM projection_projects
            WHERE deleted_at IS NULL AND archived_at IS NULL AND tracked_folders_json = '[]'
              AND (?1 = '' OR project_id = ?1)
              AND leaf(workspace_root) IN (SELECT value FROM json_each(?2))
        ''', (project, json.dumps([name.casefold() for name in repos.values()]))).fetchall()

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CEILING_DIRECTORIES=str(data.parent))
    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                              timeout=max(0, end-time.monotonic()-.2)).stdout.decode("utf-8").splitlines()

    roots = {key: Path(path) for key, path in rows}
    folders = [path for path in dict.fromkeys(roots.values()) if path.is_absolute()
               and not path.drive.startswith("\\") and (path / ".git").is_dir()]
    if not folders:
        return [machine, base, [], capacity(before, running)]
    args = [part for path in folders for part in ("-c", "harness.native=" + str(path))]
    ids = git(data, *args, "for-each-repo", "--config=harness.native", "--", "rev-list", "--max-parents=0", "--first-parent", "HEAD")
    if len(ids) != len(folders):
        return
    identity = dict(zip(folders, ids))
    found = []
    for key, path in roots.items():
        repo = identity.get(path)
        if repo in repos and repos[repo].casefold() == path.name.casefold():
            found.append([key, repo])
    if base or branch:
        if len(found) != 1:
            return [machine, base, [], capacity(before, running)]
        at = roots[found[0][0]]
        if base and git(at, "rev-parse", "--verify", "--end-of-options", base + "^{commit}") != [base]:
            return [machine, base, [], capacity(before, running)]
        if branch:
            if git(at, "check-ref-format", "--branch", branch) != [branch]:
                return [machine, base, [], capacity(before, running)]
            name = branch.casefold() + "/"
            for ref in git(at, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/"):
                other = ref.casefold() + "/"
                if name.startswith(other) or other.startswith(name):
                    return [machine, base, [], capacity(before, running)]
    if (data / "environment-id").read_text().strip() == machine:
        return [machine, base, found, capacity(before, running)]

print(json.dumps(probe(*json.loads(REQUEST))))
"""


def _query(way: Machine, machine: str, repos: Mapping[str, str], project: str, base: str, branch: str, timeout: float) -> tuple[list[Row], list[float]]:
    if not way.shell or not re.fullmatch(r"[\w-]{1,64}", machine, re.ASCII) or not 0 < timeout < float("inf"):
        raise Stays("no configured Windows route")
    wanted = {k: v for k, v in repos.items() if OID.fullmatch(k) and v and PureWindowsPath(v).name == v}
    if not wanted:
        raise Stays("no approved Windows repositories")
    request = json.dumps([machine, wanted, project, base, branch, timeout])
    code = f"REQUEST = {request!r}\n" + _PROBE
    try:
        with subprocess.Popen(
            [*way.reach, _COMMAND], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True
        ) as process:
            try:
                raw, _ = process.communicate(code.encode("ascii"), timeout=timeout)
            finally:
                processes.finish_group(process)
        if process.returncode:
            raise Stays("Windows could not verify its T3 project")
        there, checked, found, physical = json.loads(raw)
        if not machine_table.physical(physical, time.time()):
            raise Stays("Windows did not confirm its capacity")
        if there != machine or checked != base:
            raise Stays("Windows did not confirm the requested server and base")
        rows: list[Row] = []
        for key, repo in found:
            if not neighbours.ADDRESS.fullmatch(key) or (project and key != project) or repo not in wanted:
                raise Stays("Windows returned an unexpected project")
            rows.append({"id": key, "repos": [repo], "base": checked, "server": False})
        return rows, physical
    except OSError, ValueError, TypeError, subprocess.SubprocessError:
        raise Stays("Windows did not confirm the project and commit") from None


def projects(way: Machine, environment: str, repos: Mapping[str, str], *, timeout: float = 4) -> tuple[list[Row], list[float]]:
    return _query(way, environment, repos, "", "", "", timeout)


def project(way: Machine, environment: str, repo: str, name: str, *, project: str = "", base: str = "", branch: str = "", timeout: float = 4) -> Row:
    if not OID.fullmatch(base):
        raise Stays("native worktrees require an exact starting commit")
    found, physical = _query(way, environment, {repo: name}, project, base, branch, timeout)
    if len(found) != 1:
        raise Stays("Windows needs one matching project, an existing commit and a free branch")
    return found[0] | {"physical": physical}
