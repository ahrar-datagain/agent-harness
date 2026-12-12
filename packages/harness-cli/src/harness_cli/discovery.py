"""Find existing agent skill directories without reading agent settings."""

import os
from pathlib import Path

from harness_core import skills


def discover(home: Path) -> list[skills.Home]:
    agents: list[skills.Home] = []
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    if claude.is_dir():
        agents.append(skills.Home("Claude Code", claude / "skills"))
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    shared = home / ".agents/skills"
    if codex.is_dir() or shared.is_dir():
        agents.append(skills.Home("Codex", shared))
    gemini = home / ".gemini"
    if gemini.is_dir():
        agents.append(skills.Home("Antigravity", gemini / "config/skills"))
    profiles = home / ".t3/userdata/providers/antigravity"
    if profiles.is_dir():
        for i, folder in enumerate(
            sorted(p for p in profiles.iterdir() if p.is_dir()), 1
        ):
            agents.append(skills.Home(f"T3 Antigravity {i}", folder / "config/skills"))
    return agents
