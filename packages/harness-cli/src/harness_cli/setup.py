import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from harness_core import calm_git, files, host, installation, paths, rules_source, ways
from harness_core.guard import settings
from harness_core.guard.publish import digest, publish_bytes
from harness_core.skills import bundle, swap

from . import onboarding, probes, release_check, review_hooks, rules_bring, setup_hooks, skills
from .discovery import locations, skill_homes

_PREVIOUS_TEAM = "d010eda4ed32d8b01f0fcba7ce1efc3dcb5df4a16334e2c43cfcbc28f7619f72"
_PREVIOUS_LEAD = (
    b"The lead is the top-level session. A change of model leaves the role unchanged.\n"
    b"Only the lead may push with the owner's authorization. Delegates return the\n"
    b"commit and verification results to the lead. Keep project review rules in force."
)


class Stop(ValueError):
    pass


@dataclass
class Plan:
    current: installation.Installation
    prefix: Path
    changes: list[str] = field(default_factory=list[str])
    notes: list[str] = field(default_factory=list[str])
    originals: dict[Path, bytes] = field(default_factory=dict[Path, bytes], repr=False)
    expected: dict[Path, str] = field(default_factory=dict[Path, str])
    rules: list[settings.Change] = field(default_factory=list[settings.Change], repr=False, compare=False)
    profiles: list[setup_hooks.Profile] = field(default_factory=list[setup_hooks.Profile], repr=False)
    listening: bool = False
    skills: bool = False

    def archive(self, config: paths.HarnessPaths) -> None:
        if not self.originals:
            return
        folder = Path(mkdtemp(prefix="before-", dir=config.ensure_state_dir(config.state / "setup")))
        restore: dict[str, str] = {}
        for index, (path, raw) in enumerate(self.originals.items()):
            name = f"{index}-{path.name}"
            restore[name] = str(path)
            files.atomic_write(folder / name, raw)
        files.atomic_write(folder / "originals.json", json.dumps(restore, indent=2).encode())
        print(f"Originals saved in {folder}. To restore, copy each file back to the path in originals.json.", flush=True)


def _instructions(config: paths.HarnessPaths, source: Path, plan: Plan) -> None:
    guide = (source / "team/rules.md").read_bytes()
    leads = rules_source.leads_file(config)
    record = files.read_state(plan.prefix / "release.json") if plan.current.prefix else {}
    prior = record.get("role_guide") if isinstance(record, dict) else None
    shared = rules_bring.source(config)
    known = rules_source.said(config, "here").get("wrote", {})
    wanted = rules_bring.targets(config, *shared) if shared else {}
    link = f"If you lead a project or start agents, read the Agent Harness role guide at `{rules_bring.leads_shown(config)}`.\n".encode()
    agents = {agent.instructions: agent.provider for agent in locations(config.home) if agent.instructions.parent.is_dir()}
    for path, label in {leads: "Lead", **agents}.items():
        try:
            before = host.read(path)
            raw = before or b""
            raw.decode()
            info = path.lstat() if before is not None else None
            edit = settings.Change(path, config.state / "setup", info, before, before)
            if path.parent.exists():
                edit.check_unchanged()
        except settings.PROBLEMS:
            plan.notes.append(f"Keep {label} {path.name} unchanged. It is linked, protected or unreadable.")
            continue
        if path in wanted and (not raw or known.get(str(path)) == rules_source.digest(raw)):
            after = wanted[path].encode()
        elif raw and (digest(raw) == _PREVIOUS_TEAM or path == leads and digest(raw) == prior):
            after = guide if path == leads else link
        elif path == leads and not raw:
            after = guide
        else:
            parts = raw.split(b"\n\n")
            replacement = guide if path == leads else link
            after = b"\n\n".join(replacement.rstrip() if part.rstrip(b"\n") == _PREVIOUS_LEAD else part for part in parts)
            if path != leads and not shared and link.rstrip() not in after:
                after += (b"\n\n" if after else b"") + link
            if raw:
                plan.notes.append(f"Keep personal instructions in {label} {path.name}.")
        if after != raw:
            edit.after = after
            plan.expected[path] = digest(after)
            plan.rules.append(edit)
            action = "install role guidance"
            if raw:
                action = "replace the old Harness rules" if raw not in after else "append the role guide reference"
            plan.changes.append(f"{label} {path.name} — {action}.")
            if before is not None:
                plan.originals[path] = before


def _skills(config: paths.HarnessPaths, found: bundle.Reference, plan: Plan, *, apply: bool) -> None:
    homes = skill_homes(locations(config.home))
    if not homes:
        plan.notes.append("No agent home yet. Open an agent once, then run setup again.")
        return
    report = skills.release_homes(found, bundle.Store.of(config), homes, repair=apply)
    if report.found.manifest is None:
        raise Stop("The skill bundle could not be read. Check the installed release.")
    for row in report.rows:
        if row.state == "ok":
            continue
        label = f"{homes[row.home].provider} / {report.names[row.skill]}"
        words, left = skills.row_words(row, dry=not apply, note=report.notes.get((row.home, row.skill)), release=True)
        if left:
            if apply and row.action == "failed":
                raise Stop(f"Could not place {label}. {words}")
            plan.notes.append(f"{label} — {words.partition(' If ')[0]}")
        else:
            plan.skills = True
            plan.changes.append(f"{label} — {words}.")
    for home, name, _ in report.removed:
        plan.skills = True
        plan.changes.append(f"{homes[home].provider} — retire the previous release's skill {name}.")
    for home, name, _ in report.retired:
        plan.notes.append(f"{homes[home].provider} — keep unconfirmed skill {name}.")


def _plan(config: paths.HarnessPaths, source: Path, candidate: bundle.Reference) -> Plan:
    current = installation.installed(config)
    launcher = config.home / ".local/bin/harness"
    prefix = current.prefix or config.data / "runtime/program"
    if not current.revision and (os.path.lexists(launcher) or os.path.lexists(prefix)):
        raise Stop("The launcher or runtime has no verified installation record. Leave it in place and check who owns it.")
    plan = Plan(current, prefix)
    if current.revision != candidate.revision:
        plan.changes.append(
            "Install the committed program in ~/.local/bin/harness." if not current.revision else "Keep the previous runtime and replace its programs."
        )
    found, _ = bundle.source(config)
    if found.state != "ok" or found.revision != candidate.revision:
        if found.state != "ok" or found.release_id != candidate.release_id:
            found = candidate
        plan.changes.append("Install the release's verified skill bundle.")
    _skills(config, found, plan, apply=False)
    _instructions(config, source, plan)
    plan.listening = setup_hooks.available(config)
    plan.profiles, notes = setup_hooks.inspect(config, prefix, plan.listening)
    plan.notes.extend(notes)
    if plan.profiles:
        if not plan.listening:
            plan.notes.append("No account service in this home. Only standalone hooks can run.")
        elif current.revision != candidate.revision or any(p.service_needed for p in plan.profiles):
            plan.changes.append("Start the account listener and register its hooks for enabled providers.")
    for profile in plan.profiles:
        if profile.changes or profile.service_needed:
            for action in profile.changes:
                plan.changes.append(f"{profile.home.name} {profile.home.path.name} — {action}.")
            if profile.before is not None:
                plan.originals[profile.home.path] = profile.before
    return plan


def _build(config: paths.HarnessPaths, source: Path, revision: str, plan: Plan) -> Path:
    stage = Path(mkdtemp(prefix="setup-", dir=config.data))
    env = {key: os.environ[key] for key in ("PATH", "HOME", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "TMPDIR", "XDG_CACHE_HOME") if key in os.environ}
    env["UV_PROJECT_ENVIRONMENT"] = str(stage)
    try:
        release_check.execute(["uv", "--no-config", "venv", "--relocatable", "--python", sys.executable, str(stage)], source, env)
        release_check.execute(
            ["uv", "--no-config", "sync", "--frozen", "--no-editable", "--no-dev", "--link-mode", "copy", "--python", sys.executable], source, env
        )
        release_check.execute([str(stage / "bin/harness"), "--version"], source, env)
        record = {
            "installed_revision": revision,
            "previous_revision": plan.current.revision or "",
            "setup": True,
            "role_guide": digest((source / "team/rules.md").read_bytes()),
        }
        files.atomic_write(stage / "release.json", json.dumps(record).encode())
        return stage
    except BaseException:
        shutil.rmtree(stage)
        raise


def _activate(config: paths.HarnessPaths, stage: Path, plan: Plan) -> None:
    prefix = plan.prefix
    prefix.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if plan.current.prefix:
        print(f"Keeping the previous program in {stage}.", flush=True)
        swap.publish(stage, prefix, "copy", "copy")
    else:
        launcher = config.home / ".local/bin/harness"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        swap.publish(stage, prefix, "copy", None)
        try:
            launcher.symlink_to(prefix / "bin/harness")
        except BaseException:
            swap.publish(prefix, stage, "copy", None)
            raise


def _apply(config: paths.HarnessPaths, root: Path, source: Path, candidate: bundle.Reference, plan: Plan) -> int:
    revision, pin = candidate.revision, candidate.release_id
    assert revision and pin
    files.ensure_private_dir(config.data)
    stage = _build(config, source, revision, plan) if plan.current.revision != revision else None
    try:
        with files.exclusive_lock(config.data / ".taking"), rules_source.turn(config):
            if calm_git.look(root, "rev-parse", "HEAD").decode().strip() != revision or _plan(config, source, candidate) != plan:
                raise Stop("Something changed during the preview. Nothing was applied. Run setup again.")
            plan.archive(config)
            bundle.emit(source, bundle.Store.of(config), revision=revision, pin=pin)
            if stage:
                prepared, stage = stage, None
                _activate(config, prepared, plan)
            if installation.installed(config).revision != revision:
                raise Stop("The installed launcher does not match the requested revision.")
            if plan.skills:
                _skills(config, candidate, plan, apply=True)
            for edit in plan.rules:
                edit.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                publish_bytes(edit.path, edit.before, edit.after, edit.info, write=True, recheck=edit.check_unchanged)
            active = plan.listening and bool(plan.profiles) and setup_hooks.start(config, plan.prefix)
            pending = False
            for profile in plan.profiles:
                if profile.changes or profile.service_needed:
                    pending |= profile.apply(config, plan.prefix, active)
    finally:
        if stage:
            shutil.rmtree(stage)
    print(f"Installed {revision[:12]}. Start a new session to use the changes.")
    if pending and not any(p.pending for p in plan.profiles):
        print("Review the Agent Harness entries in Codex /hooks. Disabled entries stay off. Run setup again after approval.")
    if plan.profiles and plan.listening and not active:
        print("The listener could not start. Its old hooks are still in place. Check the account service and repeat setup.")
        return 3
    return 0


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness setup", description="Install or update this Git checkout for your account. Review changes before applying them."
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Show the plan only.")
    modes.add_argument("--yes", action="store_true", help="Apply a plan you have already authorized without prompting.")
    args = parser.parse_args(argv)
    try:
        check = probes.git_version_check()
        if check.state != "ok":
            raise Stop(check.message)
        config, root = paths.resolve(), skills.checkout(None)
        if not Path.cwd().is_relative_to(root):
            raise Stop("Run setup inside the Git checkout you want to install.")
        revision = calm_git.look(root, "rev-parse", "HEAD").decode().strip()
        with TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            ways.export(root, revision, source)
            inspection = onboarding.Inspection()
            result = onboarding.validate(inspection, source)
            if not result:
                raise Stop(inspection.checks[-1].message)
            spec, _ = result
            candidate = bundle.Reference("ok", None, revision, spec.release_id, source, spec)
            plan = _plan(config, source, candidate)
            print(f"Agent Harness {revision[:12]} from Git. Local checkout edits stay where they are.")
            for line in [*plan.changes, *plan.notes]:
                print(f"  {line}")
            if not plan.changes:
                print("Nothing to change.")
                return 0
            if plan.originals:
                print(f"Keep originals under {config.state / 'setup'} before replacing files.")
            if args.dry_run:
                return 0
            sys.stdout.flush()
            if not args.yes and input("Apply these changes? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Nothing changed.")
                return 0
            return _apply(config, root, source, candidate, plan)
    except EOFError:
        print("No confirmation received. Nothing changed.")
        return 3
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 3
    except subprocess.SubprocessError:
        print("Could not build the committed version. Check uv, its package cache and network access.", file=sys.stderr)
        return 1
    except settings.PROBLEMS as exc:
        print(f"Setup could not finish ({review_hooks.why(exc)}). Check the local files and run setup again.", file=sys.stderr)
        return 1
