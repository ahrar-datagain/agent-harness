"""Find existing agent skill directories without reading agent settings."""

import os
from pathlib import Path

from harness_core import skills
from harness_core.errors import HarnessError


class InvalidAgentHome(HarnessError):
    def __init__(self, variable: str) -> None:
        super().__init__("agent_home_relative")
        self.hint = f"Set {variable} to a full path."


def agent_home(home: Path, variable: str) -> Path:
    default = {"CLAUDE_CONFIG_DIR": ".claude", "CODEX_HOME": ".codex"}[variable]
    path = Path(os.environ.get(variable) or home / default)
    if path.parts and path.parts[0] == "~":
        return home.joinpath(*path.parts[1:])
    if not path.is_absolute():
        raise InvalidAgentHome(variable)
    return path


def discover(home: Path) -> list[skills.Home]:
    agents: list[skills.Home] = []
    claude = agent_home(home, "CLAUDE_CONFIG_DIR")
    if claude.is_dir():
        agents.append(skills.Home("Claude Code", claude / "skills"))
    codex = agent_home(home, "CODEX_HOME")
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
