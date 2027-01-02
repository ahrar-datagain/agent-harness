import json
import os
import pwd
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Final

from harness_core import neighbours, neighbours_list, paths, processes, radar, readings, t3_runs, threads, windows_projection
from harness_core.neighbours import Row

_SECONDS: Final = 3.0
_INSTALL: Final = re.compile(r"/mnt/[a-z]/Users/[^/]+/AppData/Local/Programs/Python/Python3(?:1[2-9]|[2-9]\d)")
_QUERY: Final = f"""
    WITH open AS MATERIALIZED (
        SELECT t.thread_id, t.project_id, t.title, t.updated_at,
               json_extract(t.payload_json, '$.worktreePath', '$.branch', '$.lineage.parentThreadId', '$.lineage.relationshipToParent') about
          FROM json_each(?) k CROSS JOIN orchestration_v2_projection_threads t
               INDEXED BY orchestration_v2_projection_threads_project_updated_idx ON t.project_id = k.value
         WHERE t.archived_at IS NULL AND t.deleted_at IS NULL AND json_valid(t.payload_json)
           AND {threads.OPEN_THREAD} AND NOT ({threads.DEPARTED})
           AND json_extract(t.payload_json, '$.settledAt') IS NULL
    )
    SELECT o.project_id, o.thread_id, o.title, o.about, o.updated_at,
           {threads.CURRENT_STATE}, r.requested_at, r.completed_at, {threads.asked("r")}
      FROM open o LEFT JOIN {threads.CURRENT_TURN}
"""


def _command(home: Path | None = None) -> tuple[str, ...] | None:
    if "microsoft" not in os.uname().release.lower() or not Path.home().samefile(pwd.getpwuid(os.getuid()).pw_dir):
        return None
    entries = os.get_exec_path() if home is None else sorted(map(str, (home / "AppData/Local/Programs/Python").glob("Python3*")), reverse=True)
    for entry in entries:
        base = entry.rstrip("/")
        if not _INSTALL.fullmatch(base) or "/../" in base or "/./" in base:
            continue
        exe = Path(base) / "python.exe"
        if exe.is_file() and exe.resolve(strict=True) == exe:
            with exe.open("rb") as binary:
                if binary.read(2) != b"MZ":
                    continue
            return str(exe), "-I", "-S", "-B", "-X", "utf8", "-"
    raise FileNotFoundError


def paired_python(home: Path) -> tuple[str, tuple[str, ...]]:
    native = _windows(home)
    if not native or home.name != Path.home().name or home.resolve(strict=True) != home or not (command := _command(home)):
        raise ValueError
    return str(native), command


def _windows(path: Path) -> PureWindowsPath | None:
    if len(path.parts) < 3 or path.parts[:2] != ("/", "mnt") or not re.fullmatch("[a-z]", path.parts[2]):
        return None
    if any("\\" in part or ":" in part for part in path.parts[3:]):
        return None
    return PureWindowsPath(path.parts[2].upper() + ":/", *path.parts[3:])


def _shared_in_wsl(ws: Path, repos: list[Path]) -> bool:
    data = paths.t3_home() / "userdata"
    try:
        data.lstat()
    except FileNotFoundError:
        return False
    if data.resolve().is_relative_to("/mnt"):
        raise ValueError
    columns: dict[str, dict[str, str]] = {"projection_projects": dict.fromkeys(("workspace_root", "tracked_folders_json", "archived_at", "deleted_at"), "TEXT")}
    query = """
        SELECT workspace_root, tracked_folders_json FROM projection_projects
         WHERE archived_at IS NULL AND deleted_at IS NULL AND (rtrim(workspace_root, '/') = ? OR tracked_folders_json <> '[]')
    """
    inside = set(repos)
    until = time.monotonic() + 0.5
    with t3_runs.table_reader(columns, {}, functions=("rtrim",), wait=0.1) as db, t3_runs.deadline(db, until):
        for root, tracked in db.execute(query, (str(ws),)):
            group = {Path(root), *map(Path, windows_projection.tracked_paths(tracked))}
            if ws in group or len(group & inside) > 1:
                return True
    return False


def _read(command: tuple[str, ...], workspace: str, repos: list[str], child: str) -> Any:
    script = Path(__file__).with_name("windows_projection.py").read_bytes()
    args = (_QUERY, workspace, repos, child, _SECONDS, neighbours_list.LARGEST)
    script += f"\nreport{ascii(args)}\n".encode("ascii")
    with subprocess.Popen(
        command,
        cwd=Path(command[0]).parent,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            raw, _ = process.communicate(script, timeout=_SECONDS + 1)
        finally:
            processes.finish_group(process)
    if process.returncode or len(raw) > neighbours_list.LARGEST + 2:
        raise ValueError
    return json.loads(raw)


@dataclass
class View:
    workspace: Path
    environment: str = ""
    projects: dict[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    rows: list[Row] = field(default_factory=list[Row])
    trouble: str = ""

    def brief(self, text: str, data: Row) -> str:
        if not self.projects and not self.trouble:
            return text
        data["windows"] = {
            "environment": self.environment,
            "projects": [{"id": k, "title": t, "root": p} for k, (t, p) in self.projects.items()],
            "threads": self.rows,
            "trouble": self.trouble,
        }
        if not text:
            return text
        if not self.projects:
            return f"{text}\n{self.trouble}"
        project = next(iter(self.projects)) if len(self.projects) == 1 else f"{len(self.projects)} projects"
        detail = f"{len(self.rows)} threads · harness radar threads"
        if len(self.rows) == 1:
            row = self.rows[0]
            detail = f"{neighbours.called(row)} · {row['thread']}"
        return "\n".join(filter(None, (text, f"Windows T3 · {self.environment} · {project} · {detail}", self.trouble)))

    def include(self, found: Row, now: float) -> None:
        if self.trouble:
            found["trouble"] = " ".join(filter(None, (found["trouble"], self.trouble)))
        if not self.rows:
            return
        machine = next((m for m in found["machines"] if m["id"] == self.environment), None)
        if not machine:
            machine = dict(id=self.environment, name="Windows", heard=now, unread=[])
            found["machines"].append(machine)
        rows: list[Row] = found["threads"]
        known = {(r["environment"], r["thread"]): r for r in rows}
        for row in self.rows:
            if other := known.get((self.environment, row["thread"])):
                other.update(source="windows", project_id=row["project_id"])
            else:
                rows.append(row | {"machine": machine["name"], "heard": now})
        rows.sort(key=lambda row: (row["machine"], -row["last"]))


def _row(environment: str, projects: dict[str, tuple[str, str]], row: list[Any], now: float) -> Row:
    project, key, title, about, updated, state, asked, ended, since = row
    if not neighbours.ADDRESS.fullmatch(key):
        raise ValueError
    name, root = projects[project]
    folder, branch, parent, kind = json.loads(about)
    state = threads.stands(state or "new", readings.seconds(since), now)
    return dict(
        source="windows",
        environment=environment,
        thread=key,
        project_id=project,
        project=name,
        title=threads.one_line(title),
        branch=threads.one_line(branch, 200),
        parent=threads.one_line(parent, 400),
        folder=folder or root,
        own=bool(folder),
        state=state,
        last=max(map(readings.seconds, (updated, asked, ended))),
        finished=kind == "subagent" and state in t3_runs.FINISHED,
        link=neighbours_list.thread_link(environment, key),
        ticket="",
        changes={},
        migrations=[],
    )


def _candidate(ws: Path, inside: list[Path]) -> tuple[Path | None, str]:
    if len(inside) < 2 or (ws / "t3.json").exists() or (ws / ".harness.toml").exists():
        return None, ""
    here = Path.cwd().resolve()
    child = next((repo for repo in inside if here.is_relative_to(repo)), None)
    try:
        if child and not _shared_in_wsl(ws, inside):
            return child, ""
    except (*neighbours.broken(), AttributeError, KeyError, TypeError, RecursionError):
        return None, "Could not check shared WSL projects. Kept the workspace together."
    return None, ""


def view(ws: Path, now: float, *, explicit: bool, all_projects: bool = False) -> View:
    try:
        root = None if all_projects else _windows(ws)
        if not all_projects and not root:
            return View(ws)
        command = _command()
        if not command:
            return View(ws)
        child = None
        repos: list[str] = []
        trouble = ""
        if root and not (ws / ".git").exists():
            inside = radar.discover_repos(ws)
            repos = [str(p) for repo in inside if (p := _windows(repo))]
            if not explicit:
                child, trouble = _candidate(ws, inside)
        environment, narrow, projects, raw = _read(command, str(root or ""), repos, str(_windows(child) or "") if child else "")
        if not re.fullmatch(r"[\w-]{1,64}", environment, re.ASCII) or environment == threads.machine():
            raise ValueError
        if not all(neighbours.ADDRESS.fullmatch(key) for key in projects):
            raise ValueError
        clean = {key: (threads.one_line(name, 80), path) for key, (name, path) in projects.items()}
        rows = [_row(environment, clean, row, now) for row in raw]
        return View(child if narrow and child else ws, environment, clean, rows, trouble)
    except OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError:
        return View(ws, trouble="Windows T3 could not be read. Its projects and threads may be missing.")
