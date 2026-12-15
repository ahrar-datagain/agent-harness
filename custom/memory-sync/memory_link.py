"""Link an approved project or drain notes written by pre-migration sessions."""

import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from memory_files import (
    INDEX,
    PRIMARY,
    component,
    digest,
    directory,
    index_notes,
    lock,
    notes,
    preserve,
    publish,
    regular,
    revision,
    write,
)

HOME = Path.home().resolve()
SHARED = HOME / "agent-memory"
BACKUP = HOME / "agent-memory-backup"
PLAN = HOME / ".config/agent-memory/projects.json"


def old_dir(project: Path) -> Path:
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(project))
    return HOME / ".claude" / "projects" / slug / "memory"


def settings_for(project: Path) -> tuple[Path, dict, str | None]:
    folder = project / ".claude"
    if os.path.lexists(folder):
        directory(folder)
    path = folder / "settings.local.json"
    initial = revision(path)
    raw = path.read_text() if initial else ""
    data = json.loads(raw) if raw.strip() else {}
    if not isinstance(data, dict):
        raise ValueError(f"expected a settings object in {path}")
    return path, data, initial


def drain(key: str, project: Path) -> int:
    """Commit a checkpoint once, after publishing the notes, index and pointer.

    A retry before that point can rebuild any missing links from the same
    input. A later delete on a peer must not resurrect an unchanged old note.
    """
    old = old_dir(project)
    target = SHARED / "projects" / component(key)
    if not os.path.lexists(old) or not os.path.lexists(target):
        return 0
    directory(target)
    checkpoint = BACKUP / f"drain-{key}.json"
    previous = json.loads(checkpoint.read_text()) if regular(checkpoint) else {}
    if not isinstance(previous, dict):
        raise ValueError(f"invalid checkpoint {checkpoint}")
    # Older installs could have an interrupted pending list. Only paths
    # actually found under the old project are eligible for indexing.
    legacy = BACKUP / f"pending-{key}.json"
    seen = {}
    changed = set()
    copied = 0
    for rel, src in notes(old):
        if rel in (PRIMARY, INDEX):
            continue
        st = src.stat()
        stamp = [st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino]
        last = previous.get(rel)
        if last and last[:-1] == stamp:
            seen[rel] = last
            continue
        content = digest(src)
        seen[rel] = [*stamp, content]
        if last and last[-1] == content:
            continue
        dst = target / rel
        directory(dst.parent, create=True)
        changed.add(rel)
        initial = revision(dst)
        if initial:
            if dst.stat().st_mtime_ns >= st.st_mtime_ns or initial == content:
                continue
            preserve(BACKUP / "conflicts" / key / "before-drain" / rel, dst)
        write(dst, src, expected=initial)
        copied += 1
    if changed or regular(legacy):
        index_notes(target, changed)
    if previous != seen:
        write(checkpoint, json.dumps(seen, sort_keys=True))
    if regular(legacy):
        legacy.unlink()
    return copied


def link(key: str, project: Path) -> None:
    target = SHARED / "projects" / component(key)
    settings, data, initial = settings_for(project)
    old = old_dir(project)
    # An empty project after a successful import may reflect a peer's deletion.
    if not os.path.lexists(target) or not any(directory(target).iterdir()):
        directory(target.parent, create=True)
        if os.path.lexists(old) and not regular(BACKUP / f"drain-{key}.json"):
            with tempfile.TemporaryDirectory(dir=target.parent) as stage:
                seed = Path(stage) / key
                seed.mkdir(mode=0o700)
                for rel, source in notes(old):
                    write(seed / rel, source)
                os.replace(seed, target)
        else:
            directory(target, create=True)
    drain(key, project)
    if data.get("autoMemoryDirectory") != str(target):
        if regular(settings):
            preserve(BACKUP / "settings" / key / "settings.local.json", settings)
        data["autoMemoryDirectory"] = str(target)
        write(settings, json.dumps(data, indent=2) + "\n", expected=initial)
    print(f"{key}: {settings} -> {target}")


def link_claude_md(*, check_only: bool = False) -> None:
    live, shared = HOME / ".claude" / "CLAUDE.md", SHARED / "CLAUDE.md"
    if not regular(shared):
        if not check_only:
            print("CLAUDE.md: shared copy missing, skipped")
        return
    directory(live.parent, create=True)
    if live.is_symlink() and live.resolve() != shared:
        raise ValueError(f"{live} points elsewhere, review it before linking")
    if check_only:
        if not live.is_symlink():
            regular(live)
        return
    if not live.is_symlink():
        initial = revision(live)
        if initial:
            preserve(BACKUP / "CLAUDE.md", live)
        # Replacing a regular file must not leave the live rules absent on error.
        fd, name = tempfile.mkstemp(dir=live.parent, suffix=".tmp")
        os.close(fd)
        tmp = Path(name)
        tmp.unlink()
        tmp.symlink_to(shared)
        try:
            publish(tmp, live, initial)
        except RuntimeError:
            raise
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        tmp.unlink()
    for profile in sorted(HOME.glob(".claude-*")):
        if profile.is_symlink() or not (profile / ".claude.json").is_file():
            continue
        extra = profile / "CLAUDE.md"
        if extra.is_symlink() and extra.resolve() == shared:
            continue
        if os.path.lexists(extra):
            print(
                f"WARNING {extra} points elsewhere or has its own instructions, left unchanged"
            )
        else:
            extra.symlink_to(live)


def projects(args: list[str], *, scheduled: bool = False) -> dict[str, Path]:
    result = {}
    used = set()
    for arg in args:
        key, _, name = arg.partition("=")
        if not name or component(key) in result:
            raise ValueError("use distinct KEY=PROJECT arguments")
        project = Path(name) if scheduled else directory(Path(name))
        if old_dir(project) in used:
            raise ValueError("two projects would share a legacy memory directory")
        if any(
            project.is_relative_to(p) or p.is_relative_to(project)
            for p in (SHARED, BACKUP)
        ):
            raise ValueError("keep the memory and backup folders outside projects")
        result[key] = project
        used.add(old_dir(project))
    return result


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("link", "drain", "plan", "scheduled"):
        raise ValueError("usage: memory_link.py link|drain KEY=PROJECT ...")
    mode, args = sys.argv[1], sys.argv[2:]
    if mode == "scheduled":
        if args or not regular(PLAN):
            raise ValueError("expected a local drain plan")
        args = json.loads(PLAN.read_bytes())
        if not isinstance(args, list) or not all(isinstance(s, str) for s in args):
            raise ValueError("invalid drain plan")
    if not args and mode not in ("plan", "scheduled"):
        raise ValueError("supply at least one KEY=PROJECT")
    mapping = projects(args, scheduled=mode == "scheduled")
    if mode == "plan":
        write(PLAN, json.dumps([f"{k}={p}" for k, p in mapping.items()]))
        return
    failures = []
    with lock(BACKUP):
        if mode == "link":
            link_claude_md(check_only=True)
            for key, project in mapping.items():
                settings_for(project)
                if os.path.lexists(old_dir(project)):
                    # Validate all sources before changing settings for the first project.
                    for _ in notes(old_dir(project)):
                        pass
        for key, project in mapping.items():
            if mode == "link":
                link(key, project)
                continue
            try:
                if mode == "scheduled":
                    directory(project)
                    _, settings, _ = settings_for(project)
                    if settings.get("autoMemoryDirectory") != str(
                        SHARED / "projects" / key
                    ):
                        continue
                count = drain(key, project)
                if count:
                    print(f"{key}: drained {count} notes")
            except (OSError, ValueError, RuntimeError) as error:
                failures.append(f"{key}: {error}")
        if mode == "link":
            link_claude_md()
    if failures:
        raise ValueError("\n".join(failures))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
