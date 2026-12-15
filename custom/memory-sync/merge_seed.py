"""Merge memory folders once. Run before starting synchronization."""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from memory_files import (
    INDEX,
    LIMIT_BYTES,
    LIMIT_LINES,
    PRIMARY,
    component,
    digest,
    directory,
    index_notes,
    links,
    lock,
    notes,
    preserve,
    regular,
    write,
)


def merge(out: Path, backup: Path, key: str, sources: dict[str, Path]) -> None:
    base = next(iter(sources))
    candidates: dict[str, list[tuple[str, Path]]] = {}
    hints: dict[str, str] = {}
    for host, folder in sources.items():
        for rel, path in notes(folder):
            candidates.setdefault(rel, []).append((host, path))
            if rel == PRIMARY and host != base:
                for line in path.read_text(errors="replace").splitlines():
                    for target in links(line):
                        hints.setdefault(target, line.strip())

    added, replaced = [], []
    for rel, copies in sorted(candidates.items()):
        # Preserve the base's index and use a stable tie break for equal timestamps.
        host, winner = max(
            copies, key=lambda pair: (pair[1].stat().st_mtime_ns, pair[0])
        )
        if rel in (PRIMARY, INDEX):
            host, winner = next(
                (pair for pair in copies if pair[0] == base), (host, winner)
            )
        if len(copies) > 1 or (rel == PRIMARY and host != base):
            win_hash = digest(winner)
            for other, source in copies:
                if (rel == PRIMARY and host != base) or (
                    other != host and digest(source) != win_hash
                ):
                    preserve(backup / "conflicts" / key / other / rel, source)
        if rel == PRIMARY and host != base:
            continue
        if not any(other == base for other, _ in copies):
            added.append(rel)
        elif host != base:
            replaced.append(f"{host}:{rel}")
        write(out / rel, winner)

    count = index_notes(out, set(candidates), hints)
    mem = out / PRIMARY
    size = mem.stat().st_size if regular(mem) else 0
    lines = len(mem.read_text().splitlines()) if size else 0
    write(
        backup / f"report-{key}.txt",
        f"added {len(added)}\n  "
        + "\n  ".join(added)
        + f"\nnewer copy from another machine {len(replaced)}\n  "
        + "\n  ".join(replaced)
        + "\n",
    )
    print(
        f"{key}: files={len(candidates)} added={len(added)} replaced={len(replaced)} "
        f"unlisted={count} MEMORY.md={lines} lines/{size} bytes"
    )
    if lines > LIMIT_LINES or size > LIMIT_BYTES:
        print(f"WARNING {key}: trim the oversized MEMORY.md before linking")


def main() -> None:
    if len(sys.argv) < 5:
        raise ValueError("usage: merge_seed.py OUT BACKUP KEY HOST=DIR [HOST=DIR ...]")
    out_root, backup_root = (Path(s).expanduser().absolute() for s in sys.argv[1:3])
    key = component(sys.argv[3])
    sources: dict[str, Path] = {}
    for pair in sys.argv[4:]:
        host, _, path = pair.partition("=")
        if not path or component(host) in sources:
            raise ValueError("use distinct HOST=DIR sources")
        sources[host] = directory(Path(path))
    out = out_root / key
    for folder in sources.values():
        for dest in (out, backup_root):
            if folder.is_relative_to(dest) or dest.is_relative_to(folder):
                raise ValueError("source and destination overlap")
    if backup_root.is_relative_to(out_root) or out_root.is_relative_to(backup_root):
        raise ValueError("keep backups outside the shared projects tree")
    directory(out_root, create=True)
    with lock(backup_root):
        if os.path.lexists(out) and any(directory(out).iterdir()):
            raise ValueError(f"{out} is not empty, refusing to overwrite")
        # A failed merge cannot leave a partial project for another machine to see.
        with tempfile.TemporaryDirectory(dir=out_root) as stage:
            project = Path(stage) / key
            project.mkdir(mode=0o700)
            merge(project, backup_root, key, sources)
            os.replace(project, out)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(str(error))
