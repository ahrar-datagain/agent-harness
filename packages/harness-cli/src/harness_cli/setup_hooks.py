import os
import pwd
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from harness_core import host, listener_service, paths, user_timer
from harness_core import listener as service
from harness_core.errors import HarnessError
from harness_core.guard import settings

from . import hooks, listener, release_check, review_hooks

type Entry = tuple[Path, settings.Registration, bool]
_GATE = re.compile(rb"# (agent-harness-(team|ticket)-v1-([a-zA-Z0-9_-]+)-(PreToolUse|PostToolUse|SessionStart|Stop))\\n")


def _obsolete(config: paths.HarnessPaths, home: hooks.Destination, text: bytes) -> Iterator[Entry]:
    if b"agent-harness-guard-v1" in text:
        yield config.state / "guard", settings.Registration("PreToolUse", ("agent-harness-guard-v1",), {}), True
    for mark, feature, key, event in dict.fromkeys(_GATE.findall(text)):
        folder = config.state / (feature.decode() + "-gates") / key.decode() / "receipts" / event.decode()
        container = mark.decode() if home.provider == "antigravity" else "hooks"
        yield folder, settings.Registration(event.decode(), (mark.decode(),), {}, container), True


def _entries(config: paths.HarnessPaths, home: hooks.Destination, raw: bytes, prefix: Path, listening: bool) -> Iterator[Entry]:
    state = config.state / "waiting"
    acp = home.provider == "antigravity"
    codex = home.provider == "codex"
    for event in review_hooks.events_for("waiting", acp, codex):
        spec = review_hooks.entry("waiting", event, state, codex, acp)
        lib = prefix / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        yield state / event, review_hooks.bind(spec, (str(prefix / "bin/python"), str(lib))), False
    if listening:
        yield from listener.registrations(config, home)
    yield from _obsolete(config, home, raw)


def available(config: paths.HarnessPaths) -> bool:
    if config.home != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
        return False
    if config.platform == "darwin":
        return True
    try:
        user_timer.systemctl("show", "--property=Version", "--value")
        return user_timer.asks("enabled", listener_service.UNIT) not in ("disabled", "masked", "masked-runtime")
    except HarnessError:
        return False


def start(config: paths.HarnessPaths, prefix: Path) -> bool:
    try:
        release_check.execute(
            [str(prefix / "bin/python"), "-IB", "-c", "from harness_core import listener_service; listener_service.apply(keep_edits=True)"],
            config.home,
            dict(os.environ),
        )
        return listener_service.up()
    except OSError, subprocess.SubprocessError:
        return False


@dataclass(frozen=True)
class Profile:
    home: hooks.Destination
    before: bytes | None
    changes: tuple[str, ...]
    service_needed: bool
    pending: bool

    def apply(self, config: paths.HarnessPaths, prefix: Path, listening: bool) -> bool:
        registered = _plan(config, self.home, prefix, listening, apply=True, expected=self.before)
        return registered is not None and registered.pending


def _plan(config: paths.HarnessPaths, home: hooks.Destination, prefix: Path, listening: bool, *, apply: bool, expected: bytes | None = None) -> Profile | None:
    path = home.path
    before = host.read(path)
    codex = home.provider == "codex"
    if apply and before != expected:
        raise settings.Edited
    if review_hooks.shut_off(path):
        return None
    if codex:
        flags = tomllib.loads((host.read(path.parent / "config.toml") or b"").decode()).get("features", {})
        if not isinstance(flags, dict):
            raise settings.Invalid
        if any(cast(dict[str, object], flags).get(name) is False for name in ("hooks", "codex_hooks")):
            return None
    pending = False
    opted_out = False
    old = before
    actions: list[str] = []
    approval: review_hooks.CodexHooks | None = None
    current: list[str] = []
    for state, spec, remove in _entries(config, home, before or b"", prefix, listening):
        if remove and not any(mark.encode() in (before or b"") for mark in spec.markers):
            continue
        if codex:
            spec = replace(spec, append_only=True)
        try:
            change = settings.plan(path, state, registration=spec, remove=remove, keep_slot=codex)
        except settings.Edited:
            if remove:
                continue
            raise
        if change.before != old or change.disabled or change.status == "moved":
            raise settings.Edited
        if change.status == "missing" and change.record.exists() and not change.planned_stage:
            opted_out |= not remove
            continue
        if remove and (not change.existing or opted_out):
            continue
        if codex and not remove and change.status == "outdated":
            pending = True
            continue
        if codex and not remove and change.status == "current":
            current.append(review_hooks.place(change, spec))
        if codex and remove:
            if pending:
                continue
            if approval is None:
                with TemporaryDirectory() as temporary:
                    approval = review_hooks.ask_codex(replace(config, state=Path(temporary)), path.parent)
            at = review_hooks.place(change, spec)
            rows = approval.rows
            if approval.off or approval.why or not rows or any(rows.get(one) != ("", True) for one in (*current, at)):
                pending = True
                continue
        if change.before != change.after:
            actions.append(("retire " if remove else "register ") + spec.markers[0])
            if codex and not remove:
                pending = True
        if apply and (change.after != old or change.planned_stage):
            config.ensure_state_dir(state)
            change.save()
            old = change.after
    starting = listening and not service.address(config.state)
    if starting and home.provider == "claude":
        actions.append("connect the listener for " + ", ".join(service.LIMITS))
    return Profile(home, before, tuple(actions), starting, pending)


def inspect(config: paths.HarnessPaths, prefix: Path, listening: bool) -> tuple[list[Profile], list[str]]:
    profiles: list[Profile] = []
    notes: list[str] = []
    for home in review_hooks.active_homes(config):
        try:
            profile = _plan(config, home, prefix, listening, apply=False)
        except settings.PROBLEMS:
            notes.append(f"{home.name} {home.path.name} could not be safely updated. Check the file and its permissions.")
            continue
        if profile is None:
            notes.append(f"{home.name} hooks are switched off and will stay off.")
        else:
            profiles.append(profile)
            if profile.pending:
                notes.append("Review Agent Harness entries in Codex /hooks after setup. Disabled entries stay off. Run setup again after approval.")
            if profile.before:
                notes.append(f"{home.name} {home.path.name} keeps all unrecognized or edited hooks.")
    return profiles, notes
