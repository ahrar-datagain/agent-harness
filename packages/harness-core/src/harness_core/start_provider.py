import re
import tomllib
from collections.abc import Collection
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, cast

from harness_core import host, paths
from harness_core.errors import HarnessError
from harness_core.neighbours import Row


class Preference(NamedTuple):
    repos: frozenset[str] = frozenset()
    provider: str = ""
    warning: str = ""
    until: datetime | None = None
    project: str = ""
    required: bool = False
    all_projects: bool = False
    trouble: str = ""

    def covers(self, roots: Collection[str]) -> bool:
        return self.all_projects or (bool(roots) and self.repos.issuperset(roots))

    def at(self, folder: Path) -> str:
        if self.all_projects:
            return self.provider
        from harness_core import own_changes

        if self.repos:
            try:
                if own_changes.identity(folder) in self.repos:
                    return self.provider
            except HarnessError, OSError:
                return ""
        return ""


def read(config: paths.HarnessPaths, now: float) -> Preference:
    binding, key = True, ""
    try:
        file = config.config / "starts.toml"
        try:
            raw = host.read(file)
        except HarnessError as exc:
            if exc.detail.get("reason") != "not_a_plain_file":
                raise
            raw = host.read(file)
        if raw is None:
            return Preference()
        from harness_core import limits_read

        text = raw.decode()
        binding = bool(re.search(r"""(?m)^[ \t]*["']?all_projects["']?(?=\s|=|$)""", text))
        data = tomllib.loads(text)
        if not data:
            return Preference()
        projects = data.get("repos")
        binding = binding or "all_projects" in data or (isinstance(projects, dict) and "all_projects" in projects)
        if isinstance(projects, dict) and ("provider" in projects or "until" in projects):
            return Preference(
                warning="Ignoring invalid starts.toml. Put provider and until above [repos].",
                trouble=host.setting_error(file.name, "repos.provider" if "provider" in projects else "repos.until") if binding else "",
            )
        key = "provider"
        provider = data.pop(key)
        if provider not in limits_read.PROVIDERS:
            raise ValueError
        key = "until"
        until = data.pop(key)
        if not isinstance(until, datetime) or until.utcoffset() is None:
            raise ValueError
        if binding:
            if data.get("all_projects") is not True:
                key = "all_projects"
                raise ValueError
            if len(data) != 1:
                key = min(data.keys() - {"all_projects"})
                raise ValueError
            if now >= until.timestamp():
                return Preference()
            return Preference(provider=provider, until=until, project="all projects", required=True, all_projects=True)
        single = "repo" in data and "repos" not in data
        if single:
            root = data.pop("repo")
            data["repos"] = {root if isinstance(root, str) else "": data.pop("project", "")}
        projects = data.pop("repos")
        if data or not isinstance(projects, dict) or not projects:
            raise ValueError
        names: list[str] = []
        for number, (repo, label) in enumerate(cast(Row, projects).items(), 1):
            if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", repo) or not isinstance(label, str) or not label.isprintable() or label != label.strip():
                entry = "repo and the optional project name" if single else f"entry {number} in [repos]"
                return Preference(warning=f"Ignoring invalid starts.toml. Check {entry}. Use a full Git root ID and a plain display name.")
            names.append(label or repo)
        if now >= until.timestamp():
            return Preference()
        project = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
        return Preference(frozenset(cast(Row, projects)), provider, until=until, project=project)
    except (
        HarnessError,
        OSError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ) as exc:
        if isinstance(exc, tomllib.TOMLDecodeError):
            key = f"line.{exc.lineno}"
        reason = "not_readable" if isinstance(exc, (HarnessError, OSError, UnicodeDecodeError)) else ""
        return Preference(
            warning="Ignoring invalid starts.toml. Set provider and until with a UTC offset. Use all_projects = true, [repos] or a single repo with an optional project name.",
            trouble=host.setting_error("starts.toml", key, reason) if binding else "",
        )


def reads(call: Row) -> bool:
    from harness_core import goes_on

    title = str(call.get("title", ""))
    task = str(call.get("task") or call.get("message") or call.get("prompt") or "")
    return bool(
        call.get("reviewPullRequest")
        or call.get("role") == "review"
        or goes_on.reads(title)
        or title.lower().startswith("second opinion")
        or task.startswith(("# Review Brief", "# Second Opinion Brief"))
        or goes_on.reads(task.partition("\n")[0])
        or task.lstrip().startswith("[reading ")
    )


def for_call(wish: Preference, call: Row, inherited: str = "", *, pinned: bool = False) -> Preference:
    if pinned:
        return Preference()
    if not wish.provider or wish.all_projects:
        return wish
    from harness_core import goes_on

    title = str(call.get("title", ""))
    task = str(call.get("task") or call.get("message") or call.get("prompt") or "")
    if reads(call) or goes_on.stays(title):
        return Preference()
    for match in re.finditer(
        r"(?im)(?:^|(?<=[.!?])[ \t])[ \t]*(?:(?:[-*+•]|\d+[.)])[ \t]+)?"
        r"(?:provider reason:[ \t]*\S|(?:the )?(?:user|owner) (?:explicitly )?"
        r"(?:chose|requested|asked for|requires) (?P<choice>claude(?: code)?|codex|gemini)"
        r"(?: only| for this (?:task|thread|helper))?[ \t]*(?:[.!?](?=\s|$)|$))",
        title + "\n" + task,
    ):
        if (
            not match["choice"]
            or match["choice"].lower().removesuffix(" code") != goes_on.NAMES[wish.provider].lower()
            or requested(call, "target" in call, inherited).get("providerInstanceId") == wish.provider
        ):
            return Preference()
        wish = wish._replace(required=True)
    return wish


def model(target: Row) -> Row:
    return {
        "instanceId": target["providerInstanceId"],
        "model": target["model"],
        "options": target.get("options", {}),
    }


def requested(call: Row, helper: bool, inherited: str = "") -> Row:
    raw: Row = call.get("target" if helper else "modelSelection") or {}
    instance = raw.get("providerInstanceId" if helper else "instanceId") or raw.get("driverKind")
    if not instance and not raw.get("model") and not raw.get("options"):
        return {}
    options: object = raw.get("options") or {}
    if isinstance(options, list):
        options = {one["id"]: one["value"] for one in cast(list[Row], options)}
    return {
        "providerInstanceId": instance or inherited,
        "model": raw.get("model") or "",
        "options": options,
    }


def apply(call: Row, target: Row, helper: bool) -> Row:
    if requested(call, helper) == target:
        return call
    if not helper:
        return call | {"modelSelection": model(target)}
    destination = dict(call.get("target") or {})
    destination.pop("driverKind", None)
    return call | {"target": destination | {"options": {}} | target}
