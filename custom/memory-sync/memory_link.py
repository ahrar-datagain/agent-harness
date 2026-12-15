"""Point Claude Code at the shared ~/agent-memory, and drain notes still written to old folders.

usage: memory_link.py link  <key>=<project dir> ...   # seed if new, set autoMemoryDirectory,
                                                       # link CLAUDE.md, drain
       memory_link.py drain <key>=<project dir> ...   # only copy newer notes from old folders

Old folders (~/.claude/projects/<slug>/memory) are never deleted or changed. A note there that
is newer than the shared copy, or missing from it, is copied in. MEMORY.md is never overwritten
after seeding; notes that no index lists are added to merged-index.md.
"""

import json
import os
import re
import shutil
import socket
import sys
import time
from pathlib import Path

HOME = Path.home()
SHARED = HOME / "agent-memory"
BACKUP = HOME / "agent-memory-backup"
HOST = socket.gethostname().split(".")[0]
LINK = re.compile(r"\]\(([^)\s]+\.md)\)")
POINTER = "- [More notes merged from other machines](merged-index.md) — notes not listed here\n"


def slug(p: Path) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "-", str(p))


def old_dir(project: Path) -> Path:
    return HOME / ".claude" / "projects" / slug(project) / "memory"


def front(p: Path) -> tuple[str, str]:
    text = p.read_text(errors="replace")[:1500]
    name = re.search(r"^name:\s*(.+)$", text, re.M)
    desc = re.search(r"^description:\s*(.+)$", text, re.M)
    return (
        name.group(1).strip().strip('"') if name else p.stem,
        desc.group(1).strip().strip('"') if desc else "",
    )


def linked(p: Path) -> set[str]:
    return set(LINK.findall(p.read_text(errors="replace"))) if p.exists() else set()


def add_pointer(memory_md: Path) -> None:
    lines = (
        memory_md.read_text().splitlines(keepends=True) if memory_md.exists() else []
    )
    if not any("(merged-index.md)" in x for x in lines):
        memory_md.write_text("".join(lines[:1] + [POINTER] + lines[1:]))


def drain(key: str, project: Path) -> int:
    old, dst = old_dir(project), SHARED / "projects" / key
    if not old.is_dir() or old.is_symlink() or not dst.is_dir():
        return 0
    # Notes copied but not yet indexed survive a failed run in this pending list.
    pending_file = BACKUP / f"pending-{key}.json"
    pending: set[str] = (
        set(json.loads(pending_file.read_text())) if pending_file.exists() else set()
    )
    copied = 0
    for p in old.rglob("*"):
        rel = p.relative_to(old).as_posix()
        if not p.is_file() or rel == "MEMORY.md" or p.name == ".DS_Store":
            continue
        q = dst / rel
        if q.exists() and q.stat().st_mtime >= p.stat().st_mtime:
            continue
        if not q.exists() and rel.endswith(".md"):
            pending.add(rel)
            BACKUP.mkdir(parents=True, exist_ok=True)
            pending_file.write_text(json.dumps(sorted(pending)))
        q.parent.mkdir(parents=True, exist_ok=True)
        tmp = q.with_name(f".{q.name}.memsync-tmp")
        shutil.copy2(p, tmp)
        os.replace(tmp, q)
        copied += 1
    idx, mem = dst / "merged-index.md", dst / "MEMORY.md"
    known = linked(mem) | linked(idx)
    rows = []
    for rel in sorted(pending):
        if rel in known or not (dst / rel).exists():
            continue
        name, desc = front(dst / rel)
        rows.append(
            f"- [{name}]({rel})"
            + (f" — {desc}" if desc else "")
            + f" ({HOST}, {time.strftime('%Y-%m-%d')})"
        )
    if rows:
        head = (
            idx.read_text()
            if idx.exists()
            else "# Notes merged from other machines\n\n"
        )
        idx.write_text(head.rstrip("\n") + "\n" + "\n".join(rows) + "\n")
        add_pointer(mem)
    if pending_file.exists():
        pending_file.unlink()
    return copied


def link(key: str, project: Path) -> None:
    target = SHARED / "projects" / key
    old = old_dir(project)
    if not target.exists() or not any(target.iterdir()):
        target.mkdir(parents=True, exist_ok=True)
        if old.is_dir():
            shutil.copytree(old, target, dirs_exist_ok=True)
            print(f"  {key}: seeded shared memory from {old}")
    settings = project / ".claude" / "settings.local.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    raw = settings.read_text() if settings.exists() else ""
    data = json.loads(raw) if raw.strip() else {}
    if data.get("autoMemoryDirectory") != str(target):
        if settings.exists():
            shutil.copy2(
                settings, settings.with_name("settings.local.json.bak-memsync")
            )
        data["autoMemoryDirectory"] = str(target)
        settings.write_text(json.dumps(data, indent=2) + "\n")
    print(f"  {key}: {settings} -> {target}")


def link_claude_md() -> None:
    live, shared = HOME / ".claude" / "CLAUDE.md", SHARED / "CLAUDE.md"
    if not shared.exists():
        print("  CLAUDE.md: shared copy missing, skipped")
        return
    if not (live.is_symlink() and os.readlink(live) == str(shared)):
        if live.exists() or live.is_symlink():
            BACKUP.mkdir(parents=True, exist_ok=True)
            shutil.copy2(
                live,
                BACKUP / f"CLAUDE.md.{HOST}.{time.strftime('%Y%m%d%H%M%S')}",
                follow_symlinks=True,
            )
            live.unlink()
        live.parent.mkdir(parents=True, exist_ok=True)
        live.symlink_to(shared)
    print(f"  CLAUDE.md -> {shared}")
    # Extra Claude accounts (~/.claude-<name>) read their own CLAUDE.md.
    for prof in sorted(HOME.glob(".claude-*")):
        if not (prof.is_dir() and (prof / ".claude.json").exists()):
            continue
        pc = prof / "CLAUDE.md"
        if pc.is_symlink() and Path(os.path.realpath(pc)) == shared.resolve():
            continue
        if pc.exists() or pc.is_symlink():
            print(
                f"  WARNING {pc} is its own file or points elsewhere; left as is, merge it by hand"
            )
            continue
        pc.symlink_to(live)


def main() -> None:
    mode, pairs = sys.argv[1], [a.split("=", 1) for a in sys.argv[2:]]
    if mode not in ("link", "drain"):
        sys.exit(__doc__)
    for key, proj in pairs:
        project = Path(os.path.expanduser(proj))
        if mode == "link":
            link(key, project)
        n = drain(key, project)
        if n or mode == "link":
            print(f"  {key}: drained {n} notes from the old folder")
    if mode == "link":
        link_claude_md()


if __name__ == "__main__":
    main()
