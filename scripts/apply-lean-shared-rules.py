#!/usr/bin/env python3
"""Safely apply docs/lean-shared-rules-draft.md to the 4 synced sections of ~/.claude/CLAUDE.md.

- Touches ONLY the 4 sections synced by ~/.local/share/claude-rules/sync_shared_rules.py:
  1. 'One checkout per repository'
  2. 'Engineering'
  3. '"Present" is not "supported"'
  4. 'No new test databases'
- Preserves EVERY other section and line in ~/.claude/CLAUDE.md byte-for-byte.
- Creates a timestamped backup before writing, then runs sync_shared_rules.py.
- Supports --dry-run (preview size savings without writing) and --apply.
"""

from __future__ import annotations

import argparse
import datetime as dt
import subprocess
import sys
from pathlib import Path

SECTIONS = (
    "One checkout per repository",
    "Engineering",
    '"Present" is not "supported"',
    "No new test databases",
)


def parse_draft_sections(draft_text: str) -> dict[str, str]:
    """Extract the 4 ## sections from docs/lean-shared-rules-draft.md."""
    lines = draft_text.splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.startswith("## ")] + [len(lines)]
    found: dict[str, str] = {}
    for a, b in zip(starts, starts[1:], strict=False):
        heading = lines[a][3:].strip()
        for name in SECTIONS:
            if heading.startswith(name):
                found[name] = "\n".join(lines[a:b]).strip("\n")
    missing = [n for n in SECTIONS if n not in found]
    if missing:
        raise ValueError(f"Draft missing sections: {missing}")
    return found


def replace_sections(original: str, replacements: dict[str, str]) -> str:
    """Replace only the 4 matching ## sections in original, preserving everything else."""
    lines = original.splitlines()
    h2_indices = [i for i, ln in enumerate(lines) if ln.startswith("## ")]
    h2_indices.append(len(lines))

    out: list[str] = []
    cursor = 0
    replaced: set[str] = set()
    for a, b in zip(h2_indices[:-1], h2_indices[1:], strict=False):
        heading = lines[a][3:].strip()
        matched_name = next((n for n in SECTIONS if heading.startswith(n)), None)
        if matched_name is None:
            continue
        if matched_name in replaced:
            raise ValueError(f"Duplicate target section: {matched_name}")
        out.extend(lines[cursor:a])
        # Keep any trailing owner-date suffix on the original ## heading intact.
        new_lines = replacements[matched_name].splitlines()
        new_lines[0] = lines[a]
        out.extend(new_lines)
        out.append("")
        cursor = b
        replaced.add(matched_name)
    out.extend(lines[cursor:])
    missing = [n for n in SECTIONS if n not in replaced]
    if missing:
        raise ValueError(f"Target file missing expected sections: {missing}")
    return "\n".join(out).rstrip("\n") + "\n"


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--target",
        type=Path,
        default=Path.home() / ".claude" / "CLAUDE.md",
        help="Target CLAUDE.md path (default: ~/.claude/CLAUDE.md).",
    )
    cli.add_argument(
        "--draft",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "docs"
        / "lean-shared-rules-draft.md",
        help="Path to lean-shared-rules-draft.md.",
    )
    cli.add_argument(
        "--sync-script",
        type=Path,
        default=Path.home()
        / ".local"
        / "share"
        / "claude-rules"
        / "sync_shared_rules.py",
        help="Path to sync_shared_rules.py.",
    )
    cli.add_argument(
        "--no-sync",
        action="store_true",
        help="Skip running sync_shared_rules.py after --apply.",
    )
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview size reduction without writing (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Back up target, update the 4 sections, and run sync.",
    )
    opts = cli.parse_args(argv)

    original = opts.target.read_text(encoding="utf-8")
    replacements = parse_draft_sections(opts.draft.read_text(encoding="utf-8"))
    updated = replace_sections(original, replacements)

    before_b = len(original.encode("utf-8"))
    after_b = len(updated.encode("utf-8"))
    before_l = original.count("\n")
    after_l = updated.count("\n")
    saved_pct = (1.0 - after_b / before_b) * 100.0 if before_b else 0.0
    print(
        f"{opts.target}: {before_l} -> {after_l} lines, "
        f"{before_b:,} -> {after_b:,} bytes ({saved_pct:.1f}% smaller)"
    )

    if not opts.apply:
        print(
            "Dry-run only. Re-run with --apply to write backup, update, and sync all 3 providers."
        )
        return 0

    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = opts.target.with_name(f"{opts.target.name}.backup-{stamp}")
    backup.write_text(original, encoding="utf-8")
    tmp = opts.target.with_name(f"{opts.target.name}.new")
    tmp.write_text(updated, encoding="utf-8")
    tmp.replace(opts.target)
    print(f"Backup saved: {backup}")
    print(f"Updated: {opts.target}")

    if not opts.no_sync and opts.sync_script.is_file():
        proc = subprocess.run([sys.executable, str(opts.sync_script)], check=False)
        return proc.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
