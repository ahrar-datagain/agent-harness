"""Find agent homes without reading agent settings."""

import os
import sys
from pathlib import Path
from typing import Literal, NamedTuple

from harness_core import paths, skills
from harness_core.errors import HarnessError


class InvalidAgentHome(HarnessError):
    def __init__(self, variable: str) -> None:
        super().__init__("agent_home_relative")
        self.hint = f"Set {variable} to a full path."


def agent_home(home: Path, variable: str) -> Path:
    default = {
        "CLAUDE_CONFIG_DIR": ".claude",
        "CODEX_HOME": ".codex",
        "T3CODE_HOME": ".t3",
    }[variable]
    path = Path(os.environ.get(variable) or home / default)
    if variable == "T3CODE_HOME":
        path = paths.t3_home(home=home)
    if path.parts and path.parts[0] == "~":
        return home.joinpath(*path.parts[1:])
    if not path.is_absolute():
        raise InvalidAgentHome(variable)
    return path


class Agent(NamedTuple):
    provider: str
    instructions: Path
    skills_dir: Path


def locations(home: Path) -> list[Agent]:
    """Codex shares its skills directory, but instructions belong to its own home."""
    claude = agent_home(home, "CLAUDE_CONFIG_DIR")
    codex = agent_home(home, "CODEX_HOME")
    gemini = home / ".gemini"
    agents = [
        Agent("Claude Code", claude / "CLAUDE.md", claude / "skills"),
        Agent("Codex", codex / "AGENTS.md", home / ".agents/skills"),
        Agent("Antigravity", gemini / "GEMINI.md", gemini / "config/skills"),
    ]
    profiles = agent_home(home, "T3CODE_HOME") / "userdata/providers/antigravity"
    if profiles.is_dir():
        for i, folder in enumerate(
            sorted(p for p in profiles.iterdir() if p.is_dir()), 1
        ):
            agents.append(
                Agent(
                    f"T3 Antigravity {i}",
                    folder / "GEMINI.md",
                    folder / "config/skills",
                )
            )
    return agents


def _default_skill_mode(provider: str) -> Literal["link", "copy"]:
    # Antigravity's read_file blocks symlinks whose realpath leaves config/skills/.
    # Use verified physical copies on Linux where copy identity handles are supported.
    if sys.platform == "linux" and (
        provider == "Antigravity" or provider.startswith("T3 Antigravity ")
    ):
        return "copy"
    return "link"


def skill_homes(agents: list[Agent], *, absent: bool = False) -> list[skills.Home]:
    """Homes of the agents that are set up. ``absent`` also returns the others, for a listing."""
    return [
        skills.Home(a.provider, a.skills_dir, _default_skill_mode(a.provider))
        for a in agents
        if absent
        or a.instructions.parent.is_dir()
        or (a.provider == "Codex" and a.skills_dir.is_dir())
    ]


def discover(home: Path) -> list[skills.Home]:
    return skill_homes(locations(home))
