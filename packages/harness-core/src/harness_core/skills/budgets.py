"""Packaged guidance. Only a deployment's configured budget is enforced."""

import tomllib
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Self

from harness_core.errors import HarnessError


@dataclass(frozen=True)
class Budgets:
    total_bytes: int
    entry_bytes: int
    entry_lines: int
    resume_bytes: int
    enforce: bool = True

    @classmethod
    def load(cls, config: Path | None = None) -> Self:
        try:
            defaults = tomllib.loads(
                files(__package__).joinpath("budgets.toml").read_text(encoding="utf-8")
            )
            if config is not None:
                custom = tomllib.loads(config.read_text(encoding="utf-8"))
                if not custom or any(v > defaults[k] for k, v in custom.items()):
                    raise ValueError
                defaults.update(custom)
            if any(type(n) is not int or n <= 0 for n in defaults.values()):
                raise ValueError
            return cls(**defaults, enforce=config is not None)
        except OSError, TypeError, KeyError, ValueError:
            raise HarnessError("skill_budget_invalid") from None

    def check(self, total: int, entry: bytes) -> dict[str, tuple[int, int]]:
        measures = {
            "total_bytes": (total, self.total_bytes),
            "entry_bytes": (len(entry), self.entry_bytes),
            "resume_bytes": (len(entry), self.resume_bytes),
            "entry_lines": (len(entry.splitlines()), self.entry_lines),
        }
        over = {name: size for name, (size, limit) in measures.items() if size >= limit}
        if not self.enforce:
            return {k: measures[k] for k in over}
        if over:
            raise HarnessError(
                "skill_over_budget",
                detail={
                    **over,
                    **{name + "_limit": measures[name][1] for name in over},
                    "hint": "shorten_entry_or_split_skill",
                },
            )
        return {
            k: (n, limit) for k, (n, limit) in measures.items() if n * 5 >= limit * 4
        }
