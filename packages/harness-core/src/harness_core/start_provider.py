"""The owner's time-limited provider preference for new work in one repository."""

import re
import tomllib
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from harness_core import host, paths
from harness_core.errors import HarnessError
from harness_core.neighbours import Row


class Preference(NamedTuple):
    repo: str = ""
    provider: str = ""
    warning: str = ""
    until: datetime | None = None
    project: str = ""

    def at(self, folder: Path) -> str:
        from harness_core import own_changes

        if self.repo:
            try:
                if own_changes.identity(folder) == self.repo:
                    return self.provider
            except HarnessError, OSError:
                return ""
        return ""


def read(config: paths.HarnessPaths, now: float) -> Preference:
    try:
        raw = host.read(config.config / "starts.toml")
        if raw is None:
            return Preference()
        from harness_core import limits_read

        data = tomllib.loads(raw.decode())
        repo, provider, until = data["repo"], data["provider"], data["until"]
        project = data.get("project", "")
        if (
            data.keys() - {"repo", "provider", "until", "project"}
            or not isinstance(project, str)
            or not project.isprintable()
            or project != project.strip()
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", repo)
            or provider not in limits_read.PROVIDERS
            or not isinstance(until, datetime)
            or until.utcoffset() is None
        ):
            raise ValueError
        return (
            Preference(repo, provider, until=until, project=project)
            if now < until.timestamp()
            else Preference()
        )
    except (
        HarnessError,
        OSError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        return Preference(
            warning="Ignoring invalid starts.toml. Supply repo, provider and an offset date-time for until."
        )


def fixed(call: Row) -> bool:
    from harness_core import goes_on

    title = str(call.get("title", ""))
    task = str(call.get("task") or call.get("message") or call.get("prompt") or "")
    return bool(
        call.get("reviewPullRequest")
        or call.get("role") == "review"
        or goes_on.stays(title)
        or title.lower().startswith("second opinion")
        or task.startswith("# Cross-Provider ")
        or goes_on.reads(task.partition("\n")[0])
        or task.lstrip().startswith("[reading ")
        or re.search(r"(?im)^\s*provider reason:[ \t]*\S", task)
        or re.search(
            r"(?i)\b(?:user|owner) (?:explicitly )?(?:chose|requested|asked for|requires) (?:claude|codex|gemini)\b",
            title + " " + task,
        )
    )


def model(target: Row) -> Row:
    return {
        "instanceId": target["providerInstanceId"],
        "model": target["model"],
        "options": target.get("options", {}),
    }


def apply(call: Row, target: Row, helper: bool) -> Row:
    if not helper:
        return call | {"modelSelection": model(target)}
    destination = dict(call.get("target") or {})
    destination.pop("driverKind", None)
    return call | {"target": destination | {"options": {}} | target}
