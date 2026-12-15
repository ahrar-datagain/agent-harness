"""Build <out_root>/<key> from several machines' Claude memory folders, once, before sync starts.

The first source is the base and keeps its MEMORY.md. A file in another source is added when
new. For a same-name file with different bytes the newest copy wins, whatever the source order,
and every losing copy is kept under <backup_root>/conflicts/. Notes the base index does not
list go into merged-index.md, linked by one line near the top of MEMORY.md, so the pointer stays
inside Claude's 200-line / 25 KB load limit. Sources are never modified.

usage: merge_seed.py <out_root> <backup_root> <key> <base_host>=<dir> [<host>=<dir> ...]
"""

import hashlib
import re
import shutil
import sys
from pathlib import Path

LINK = re.compile(r"\]\(([^)\s]+\.md)\)")
POINTER = "- [More notes merged from other machines](merged-index.md) — {n} notes not listed here\n"
LIMIT_LINES, LIMIT_BYTES = 200, 25_000


def files(root: Path) -> dict[str, Path]:
    return {
        p.relative_to(root).as_posix(): p
        for p in root.rglob("*")
        if p.is_file() and p.name != ".DS_Store"
    }


def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def index_lines(memory_md: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if memory_md.exists():
        for line in memory_md.read_text(errors="replace").splitlines():
            for target in LINK.findall(line):
                out.setdefault(target, line.strip())
    return out


def front(p: Path) -> tuple[str, str]:
    text = p.read_text(errors="replace")[:1500]
    name = re.search(r"^name:\s*(.+)$", text, re.M)
    desc = re.search(r"^description:\s*(.+)$", text, re.M)
    return (
        name.group(1).strip().strip('"') if name else p.stem,
        desc.group(1).strip().strip('"') if desc else "",
    )


def add_pointer(memory_md: Path, line: str) -> None:
    """Put the pointer second, so it loads even when the index is near Claude's limit."""
    lines = (
        memory_md.read_text().splitlines(keepends=True) if memory_md.exists() else []
    )
    if any("(merged-index.md)" in x for x in lines):
        return
    memory_md.write_text("".join(lines[:1] + [line] + lines[1:]))


def main() -> None:
    out_root, backup_root, key = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    sources = [(s.split("=", 1)[0], Path(s.split("=", 1)[1])) for s in sys.argv[4:]]
    base_host, base_dir = sources[0]
    if not base_dir.is_dir():
        sys.exit(f"base source {base_dir} is missing; refusing to merge without it")
    out = out_root / key
    if out.exists() and any(out.iterdir()):
        sys.exit(f"{out} is not empty; refusing to overwrite")
    out.mkdir(parents=True, exist_ok=True)
    backup_root.mkdir(parents=True, exist_ok=True)

    candidates: dict[str, list[tuple[str, Path]]] = {}
    for host, d in sources:
        if not d.is_dir():
            print(f"{key}: source {host}={d} missing, skipped")
            continue
        for rel, p in files(d).items():
            if rel == "MEMORY.md" and host != base_host:
                continue
            candidates.setdefault(rel, []).append((host, p))

    base_files = set(files(base_dir))
    added: list[str] = []
    replaced: list[str] = []
    for rel, copies in candidates.items():
        host, winner = max(copies, key=lambda c: c[1].stat().st_mtime)
        if rel == "MEMORY.md":
            host, winner = next(c for c in copies if c[0] == base_host)
        win_hash = digest(winner)
        for lose_host, p in copies:
            if p is not winner and digest(p) != win_hash:
                dst = backup_root / "conflicts" / key / lose_host / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dst)
        if rel not in base_files:
            added.append(rel)
        elif host != base_host:
            replaced.append(f"{host}:{rel}")
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(winner, dst)

    base_index = index_lines(base_dir / "MEMORY.md")
    other_lines: dict[str, str] = {}
    for _, d in sources[1:]:
        for target, line in index_lines(d / "MEMORY.md").items():
            other_lines.setdefault(target, line)
    unlisted = sorted(r for r in added if r.endswith(".md") and r not in base_index)
    if unlisted:
        rows = []
        for rel in unlisted:
            line = other_lines.get(rel)
            if not line:
                name, desc = front(out / rel)
                line = f"- [{name}]({rel})" + (f" — {desc}" if desc else "")
            rows.append(line if line.startswith("-") else f"- {line}")
        (out / "merged-index.md").write_text(
            "# Notes merged from other machines\n\n"
            "These notes exist only in another machine's memory and are not listed in MEMORY.md.\n"
            "Read the ones that match the task. Move a note's line into MEMORY.md when it matters often.\n\n"
            + "\n".join(rows)
            + "\n"
        )
        add_pointer(out / "MEMORY.md", POINTER.format(n=len(unlisted)))

    mem = out / "MEMORY.md"
    size = mem.stat().st_size if mem.exists() else 0
    lines = len(mem.read_text().splitlines()) if size else 0
    (backup_root / f"report-{key}.txt").write_text(
        f"added {len(added)}\n  "
        + "\n  ".join(added)
        + f"\nnewer copy from another machine {len(replaced)}\n  "
        + "\n  ".join(replaced)
        + "\n"
    )
    print(
        f"{key}: files={len(candidates)} added={len(added)} replaced={len(replaced)} "
        f"unlisted={len(unlisted)} MEMORY.md={lines} lines/{size} bytes"
    )
    if lines > LIMIT_LINES or size > LIMIT_BYTES:
        print(
            f"WARNING {key}: MEMORY.md is over Claude's load limit; trim it before linking"
        )


if __name__ == "__main__":
    main()
