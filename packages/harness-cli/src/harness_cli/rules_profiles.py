import json
import os
import secrets
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from harness_core import files, host, listener, paths, places_native, radar_windows, rules_source, threads
from harness_core.errors import HarnessError
from harness_core.processes import finish_group

from . import rules_windows
from .discovery import Agent, locations
from .probes import Check

type Row = dict[str, Any]
_DRIVERS = {"Codex": "codex", "Claude Code": "claudeAgent"}
_ERRORS = (HarnessError, OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError)


def _windows(config: paths.HarnessPaths, rule: str, write: bool, prior: Row) -> Row:
    def keep(record: Row) -> None:
        nonlocal prior
        if write and record != prior:
            files.atomic_write(config.state / "rules/windows.json", json.dumps(record).encode())
            prior = record

    volume, _ = host.machine_volume(host.settings(config))
    if not volume or not volume.is_mount():
        raise ValueError
    home = volume / "Users" / config.home.name
    native, command = radar_windows.paired_python(home)
    identity = places_native.environment(home / ".t3")
    wsl = threads.machine()
    if not identity or not wsl or identity == wsl or prior and prior.get("environment") != identity:
        raise ValueError
    receipts, own, pending = prior.get("receipts", {}), prior.get("own") or secrets.token_hex(16), prior.get("pending", False)
    args = native, identity, rule, receipts, own, pending, write, rules_source.ANTIGRAVITY_READS
    script = Path(rules_windows.__file__).read_bytes() + f"\nrun{ascii(args)}\n".encode("ascii")
    with subprocess.Popen(
        command, cwd=Path(command[0]).parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True
    ) as process:
        try:
            keep({"environment": identity, "own": own, "receipts": receipts, "pending": True})
            raw, _ = process.communicate(script, timeout=10)
        finally:
            finish_group(process)
    if process.returncode:
        raise ValueError
    result: Row = json.loads(raw)
    receipts, pending = result["receipts"], result["pending"]
    keep({"environment": identity, "own": own, "receipts": receipts, "pending": pending} if rule or receipts or pending else {})
    return result


def windows(config: paths.HarnessPaths, rule: str, *, write: bool) -> Row:
    if "microsoft" not in os.uname().release.lower():
        return {}
    try:
        prior = files.read_state(config.state / "rules/windows.json")
        if not isinstance(prior, dict):
            raise ValueError
        if rule or prior:
            return _windows(config, rule, write, prior)
    except _ERRORS:
        return {"issues": {"peer": "unreachable or unable to verify the paired native account, T3 environment and profiles"}}
    return {}


def _hooks(agent: Agent) -> bool:
    root = agent.instructions.parent
    if agent.provider == "Codex":
        flags = tomllib.loads((host.read(root / "config.toml") or b"").decode()).get("features", {})
        if any(flags.get(key) is False for key in ("hooks", "codex_hooks")):
            return False
        path = root / "hooks.json"
    else:
        path = root / ("settings.json" if agent.provider == "Claude Code" else "config/hooks.json")
    hooks: Row = json.loads((host.read(path) or b"{}").decode("utf-8-sig"))
    mark = f"{listener.MARK}-SessionStart"
    group = hooks.get("hooks", {}) if agent.provider in ("Claude Code", "Codex") else hooks.get(mark, {})
    return not hooks.get("disableAllHooks", False) and mark in json.dumps(group.get("SessionStart", []))


def checks(config: paths.HarnessPaths, rule: str, wanted: dict[Path, str]) -> list[Check]:
    out: list[Check] = []

    def report(label: str, reason: str = "") -> None:
        if reason:
            out.append(Check("rules", "rules.startup", "unknown", f"{label} startup guidance: {reason}.", "Check the profile and its instructions."))
        else:
            out.append(Check("rules", "rules.startup", "ok", f"{label} startup guidance verified on disk. Agent receipt is unverified."))

    def unused(label: str) -> None:
        out.append(Check("rules", "rules.startup", "ok", f"{label} has no standalone profile folder here, so nothing is needed there."))

    native = windows(config, rule, write=False)
    for name in native.get("installed", []):
        report(f"Windows {name}")
    for name in native.get("unused", []) if rule else ():
        unused(f"Windows {name}")
    for name, why in native.get("issues", {}).items():
        report(f"Windows {name}", why)
    if not rule:
        return out
    expected = set[str]()
    try:
        data = paths.t3_home(home=config.home) / "userdata"
        if (raw := host.read(data / "settings.json")) is not None:
            roles, uncertain = rules_windows.profiles(config.home, raw)
            expected = {*roles.values()}
            for name in uncertain:
                report(f"T3 {name}", "alternate or conflicting home")
            for name, driver in roles.items():
                if driver == "antigravity" and rules_windows.antigravity(data, name) / "GEMINI.md" not in wanted:
                    report(f"T3 {name}", "profile not installed or unverified")
        elif data.is_dir():
            report("T3", "no provider settings to verify")
    except _ERRORS:
        report("T3", "unverifiable profile settings")
    managed = rules_source.said(config, "here").get("wrote", {})
    usual = [config.home / name for name in (".claude", ".codex", ".gemini")]
    for agent in locations(config.home):
        path, label = agent.instructions, agent.provider
        try:
            if not path.parent.is_dir():
                optional = path.parent in usual and _DRIVERS.get(label) not in expected and str(path) not in managed
                if optional and rules_windows.absent(path.parent):
                    unused(label)
                else:
                    report(label, "expected profile is missing or unreachable")
            elif path.parent.is_symlink() or path not in wanted or host.read(path) != wanted[path].encode():
                report(label, "missing, edited or stale instructions")
            elif path.name == "AGENTS.md" and (host.read(path.with_name("AGENTS.override.md")) or b"").strip():
                report(label, "AGENTS.override.md takes precedence")
            elif path.name == "GEMINI.md" and len(wanted[path].encode()) > rules_source.ANTIGRAVITY_READS:
                report(label, "instructions too long")
            elif not _hooks(agent):
                report(label, "file verified but startup hook missing or disabled")
            else:
                report(label)
        except (*_ERRORS, AttributeError):
            report(label, "unverifiable instructions or hook settings")
    return out
