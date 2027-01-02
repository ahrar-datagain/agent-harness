import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from threading import Timer
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    everywhere,
    files,
    host,
    installation,
    machines,
    paths,
    rules_look,
    rules_source,
    shared,
    start_provider,
    t3_list,
    version_there,
)
from harness_core.errors import HarnessError, render
from harness_core.guard import settings
from harness_core.guard.publish import publish_bytes
from harness_core.late import day
from harness_core.processes import finish_group
from harness_core.rules_source import ANTIGRAVITY_READS, LEADS, Source, Wrong
from harness_core.rules_source import digest as _sha
from harness_core.rules_source import source as source
from harness_core.trip import Machine

from . import rules_profiles
from .discovery import locations
from .probes import Check

type Row = dict[str, Any]

LIMIT_S: Final = 60
YOUNG_S: Final = 600
TRIES_S: Final = 3600
AWAY: Final = shared.ended(255)
TOLD_S: Final = 3 * 86_400
_KINDS: Final = {"Claude Code": "claude", "Codex": "codex"}
_PROBLEMS: Final = (HarnessError, OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError)
_NOBODY: Final = f"# No agent works on this machine, so nothing of the list has to hold here.\n{everywhere.END}\n"


def _folder(config: paths.HarnessPaths) -> Path:
    return config.state / "rules"


def _note(config: paths.HarnessPaths, name: str, said: Row) -> None:
    config.ensure_state_dir(_folder(config))
    files.atomic_write(_folder(config) / f"{name}.json", json.dumps(said, indent=1).encode())


def leads_shown(config: paths.HarnessPaths) -> Path:
    file = rules_source.leads_file(config)
    return Path("~") / file.relative_to(config.home) if file.is_relative_to(config.home) else file


def guide_link(config: paths.HarnessPaths) -> bytes:
    return f"If you lead a project or start agents, read the Agent Harness role guide at `{leads_shown(config)}`.\n".encode()


def _installed_guide(config: paths.HarnessPaths, file: Path, raw: bytes) -> bool:
    if file != rules_source.leads_file(config):
        return raw == guide_link(config)
    prefix, data, _ = installation.launcher_prefix(config)
    if not prefix or not data:
        return False
    record = files.read_state(prefix / "release.json", base=data)
    return isinstance(record, dict) and record.get("role_guide") == hashlib.sha256(raw).hexdigest()


def comes_from(config: paths.HarnessPaths) -> str:
    return rules_source.said(config, "here").get("from", "")


def own(config: paths.HarnessPaths) -> bool:
    return bool(rules_source.said(config, "here").get("own"))


def targets(config: paths.HarnessPaths, one: Source, name: str) -> dict[Path, str]:
    shown = leads_shown(config)
    out = {rules_source.leads_file(config): rules_source.written(one, LEADS, name, shown)}
    for agent in locations(config.home):
        if agent.instructions.parent.is_dir():
            of = _KINDS.get(agent.provider, rules_source.ANTIGRAVITY)
            out[agent.instructions] = rules_source.written(one, of, name, shown)
    ours = rules_source.said(config, "here").get("rules", [])
    return {file: text for file, text in out.items() if text or str(file) in ours}


def write(config: paths.HarnessPaths) -> list[str]:
    if not (rules_source.place(config).exists() or (_folder(config) / rules_source.NAME).exists()):
        if (_folder(config) / "windows.json").exists() and own(config):
            with rules_source.turn(config):
                if own(config) and not source(config):
                    rules_profiles.windows(config, "", write=True)
        return []
    with rules_source.turn(config):
        if not (found := source(config)):
            return []
        if rules_source.load(config):
            _taken(config, found[0])
        changed = _puts(config, {}, found)
    return changed + _skills(config)


def _taken(config: paths.HarnessPaths, one: Source) -> None:
    copy = _folder(config) / rules_source.NAME
    if raw := host.read(copy):
        with suppress(Wrong):
            rules_source.vanished(config, rules_source.parse(raw.decode()), one)
    if raw != one.raw.encode():
        config.ensure_state_dir(copy.parent)
        files.atomic_write(copy, one.raw.encode())


def _puts(config: paths.HarnessPaths, along: Mapping[Path, str], found: tuple[Source, str] | None, wrong: Mapping[str, str] | None = None) -> list[str]:
    here, changed = rules_source.said(config, "here"), list[str]()
    was: Row = here.get("wrong", {})
    of_these = dict(was if wrong is None else wrong)
    seen = _Seen(config, here)

    def put(file: Path, text: str, *, guide: bool = False) -> None:
        at = str(file)
        if file.is_symlink() or guide and file.parent.is_symlink():
            of_these[at] = "it is a link, and whoever made it may keep the file somewhere else"
            return
        of_these.pop(at, None)
        before, new = host.read(file), text.encode()
        old = before or b""
        if old != new:
            if (
                guide
                and before is not None
                and (old or at in seen.wrote)
                and seen.wrote.get(at, seen.left.get(at)) != _sha(old)
                and not _installed_guide(config, file, old)
            ):
                of_these[at] = "personal or edited guidance was kept"
                return
            if seen.left.get(at) != _sha(old):
                seen.replaces(file, _sha(old) if old.strip() else "")
            file.parent.mkdir(parents=True, exist_ok=True)
            if guide:
                edit = settings.Change(file, _folder(config), file.lstat() if before is not None else None, before, new)
                publish_bytes(file, before, new, edit.info, write=True, recheck=edit.check_unchanged)
            else:
                mode = file.stat().st_mode & 0o777 if file.exists() else 0o755 if text.startswith("#!") else 0o644
                files.atomic_write(file, new, mode=mode)
            changed.append(at)
        seen.wrote[at] = _sha(new)
        seen.left.pop(at, None)

    for file, text in along.items():
        put(file, text)
    of_rules = targets(config, *found) if found else {}
    for file, text in of_rules.items():
        try:
            put(file, text, guide=True)
        except settings.PROBLEMS:
            of_these[str(file)] = "the instructions could not be verified or written"
    startup = found[0].startup(found[1]) if found else ""
    native = rules_profiles.windows(config, startup, write=True)
    changed.extend(f"Windows {name}" for name in native.get("changed", []))
    for key in list(of_these):
        if key.startswith("Windows/"):
            del of_these[key]
    of_these.update({f"Windows/{name}": why for name, why in native.get("issues", {}).items()})
    rules = sorted(map(str, of_rules))
    if changed or was != of_these or here.get("rules") != rules or seen.differs(here) or here.get("header_digest") != rules_source.HEADER_DIGEST:
        here = rules_source.said(config, "here")
        here.pop("has_start", None)
        here.pop("start_digest", None)
        _note(config, "here", {**here, **seen.all(), "rules": rules, "wrong": of_these, "header_digest": rules_source.HEADER_DIGEST})
    return changed


class _Seen:
    def __init__(self, config: paths.HarnessPaths, here: Row) -> None:
        self.config = config
        self.wrote: Row = {**here.get("wrote", {})}
        self.left: Row = {**here.get("left", {})}
        self.kept: Row = {**here.get("kept", {})}
        self.first: Row = {**here.get("first", {})}

    def replaces(self, place: Path, is_: str) -> None:
        at, copy = str(place), ""
        if is_ and self.wrote.get(at) != is_:
            copy = str(_keeps(self.config, place))
            self.kept[at] = [copy, time.time(), at in self.wrote]
        if at not in self.wrote:
            self.first[at] = copy

    def all(self) -> Row:
        return {"wrote": self.wrote, "kept": self.kept, "first": self.first, "left": self.left}

    def differs(self, here: Row) -> bool:
        return any(here.get(name, {}) != said for name, said in self.all().items())


def _unread(want: Mapping[Path, str]) -> dict[str, str]:
    out = dict[str, str]()
    for file, text in want.items():
        over = file.with_name("AGENTS.override.md")
        if file.name == "AGENTS.md":
            try:
                if (host.read(over) or b"").strip():
                    out[str(file)] = f"isn't read by Codex, because {over} takes its place"
            except HarnessError, OSError:
                out[str(file)] = "may be hidden by an unreadable AGENTS.override.md"
        if file.name == "GEMINI.md" and (size := len(text.encode())) > ANTIGRAVITY_READS:
            out[str(file)] = f"has {size:,} bytes, and Antigravity reads only the first {ANTIGRAVITY_READS:,}"
    return out


def _keeps(config: paths.HarnessPaths, place: Path) -> Path:
    folder = config.ensure_state_dir(_folder(config) / "kept")
    data = _mark(_tree(place)).encode() if place.is_dir() else place.read_bytes()
    of = hashlib.sha256(str(place).encode() + data).hexdigest()[:8]
    copy = folder / f"{time.strftime('%m%d-%H%M%S')}-{of}-{place.name}"
    if place.is_dir():
        shutil.copytree(place, copy, symlinks=True, dirs_exist_ok=True)
    else:
        files.atomic_write(copy, data)
    return copy


def _skills(config: paths.HarnessPaths) -> list[str]:
    shelf, ours = config.home / ".agents/skills", config.data
    out, here = list[str](), rules_source.said(config, "here")
    seen = _Seen(config, here)
    for agent in locations(config.home):
        if "Antigravity" not in agent.provider or not agent.instructions.parent.is_dir():
            continue
        for skill in sorted(shelf.iterdir()) if shelf.is_dir() else ():
            real, copy = skill.resolve(), agent.skills_dir / skill.name
            if real.is_relative_to(ours) or not (real / "SKILL.md").is_file():
                continue
            is_, wants = {} if copy.is_symlink() else _tree(copy), _tree(real)
            if copy.is_symlink() or is_ != wants:
                seen.replaces(copy, _mark(is_) if is_ else "")
                _copies(real, copy)
                out.append(str(copy))
            seen.wrote[str(copy)] = _mark(wants)
    if seen.differs(here):
        _note(config, "here", {**rules_source.said(config, "here"), **seen.all()})
    return out


def _tree(folder: Path) -> dict[str, bytes]:
    return {str(one.relative_to(folder)): one.read_bytes() for one in folder.rglob("*") if one.is_file() and not one.is_symlink()}


def _mark(tree: Mapping[str, bytes]) -> str:
    return _sha(json.dumps({name: _sha(data) for name, data in tree.items()}, sort_keys=True).encode())


def _copies(real: Path, copy: Path) -> None:
    copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new, old = copy.with_name(f".{copy.name}.new"), copy.with_name(f".{copy.name}.old")
    for one in (new, old):
        shutil.rmtree(one, ignore_errors=True)
    for name, data in _tree(real).items():
        (new / name).parent.mkdir(parents=True, exist_ok=True)
        (new / name).write_bytes(data)
    if copy.is_symlink():
        copy.unlink()
    elif copy.exists():
        copy.rename(old)
    new.rename(copy)
    shutil.rmtree(old, ignore_errors=True)


class Goal(NamedTuple):
    there: Machine
    empty: bool
    own: bool


def goals(config: paths.HarnessPaths) -> dict[str, Goal]:
    known, me = machines.load(config), rules_source.me(config)
    out = {name: Goal(machines.reach(row), bool(row.get(machines.NO_AGENTS)), bool(row.get(machines.OWN_RULES))) for name, row in known.items() if name != me}
    there = {_address(row) for row in known.values()}
    for name, row in machines.load(config, "helpers").items():
        if _address(row) not in there:
            there.add(_address(row))
            out[name] = Goal(machines.reach(row), True, False)
    return out


def _address(row: Mapping[str, Any]) -> str:
    return str(row["ssh"]).rpartition("@")[2]


class Along(NamedTuple):
    files: dict[str, tuple[str, everywhere.Row]]
    trouble: str
    stamps: dict[str, float | None]


def _along(config: paths.HarnessPaths) -> Along:
    of_ours = [rules_source.place(config), config.config / everywhere.NAME, config.host_toml]
    stamps = {str(one): one.stat().st_mtime if one.exists() else None for one in of_ours}
    out, wrong = dict[str, tuple[str, everywhere.Row]](), list[str]()
    try:
        rows = (everywhere.rows(config) or ([],))[0]
    except _PROBLEMS as exc:
        return Along({}, f"the list of what holds on every machine can't be used ({exc})", stamps)
    for row in rows:
        if not row.get(everywhere.SAME):
            continue
        name = str(row["file"])
        file = host.place(config, name)
        try:
            at = file.stat().st_mtime
            text = file.read_text("utf-8")
        except (OSError, ValueError) as exc:
            if isinstance(exc, FileNotFoundError):
                stamps[str(file)] = None
            wrong.append(f"{name} can't be read ({type(exc).__name__})")
            continue
        stamps[str(file)] = at
        if text.startswith("#!") and time.time() - at < YOUNG_S:
            stamps[str(file)] = 0
        elif why := _broken(config, file.name, text):
            wrong.append(f"{file.name}: {why}")
        else:
            out[name] = text, row
    return Along(out, "; ".join(wrong), stamps)


def _broken(config: paths.HarnessPaths, name: str, text: str) -> str:
    if not text.startswith("#!"):
        return ""
    words = [one for one in text.split("\n", 1)[0][2:].split() if one[:1] != "-"]
    of = next((one for one in map(os.path.basename, words) if one != "env"), "")
    reads = "/usr/bin/python3" if of in ("python", "python3") else shutil.which(of, path=everywhere.search_path(config))
    if re.fullmatch(r"python[\d.]*", of):
        rest = ("-S", "-c", "import sys; compile(sys.stdin.read(), sys.argv[1], 'exec')", name)
    elif of in ("sh", "bash", "dash", "zsh"):
        rest = ("-n",)
    else:
        return ""
    if not reads:
        return f"{of} isn't there"
    try:
        done = subprocess.run([reads, *rest], input=text, capture_output=True, text=True, timeout=20)
    except OSError, subprocess.TimeoutExpired:
        return f"{reads} couldn't look at it"
    said = done.stderr.strip().splitlines() or ["it can't be read"]
    return f"{reads} can't read it: {said[-1]}" if done.returncode else ""


def _lists(config: paths.HarnessPaths) -> tuple[str, bytes, str]:
    raw = host.read(config.config / everywhere.NAME) or b""
    limited = _NOBODY
    with suppress(*_PROBLEMS):
        if raw and not everywhere.parsed(raw)[1]:
            limited = version_there.declaration(raw.decode()) or _NOBODY
    return rules_source.me(config), raw, limited


def _load(
    config: paths.HarnessPaths, one: Source, name: str, goal: Goal, along: Mapping[str, tuple[str, everywhere.Row]], lists: tuple[str, bytes, str]
) -> Row:
    given = {path: text for path, (text, row) in along.items() if everywhere.here(row, name)}
    me, raw, limited = lists
    if raw:
        given[f"list:{everywhere.NAME}"] = raw.decode() if not goal.empty else _NOBODY if goal.own else limited
    said: Row = {"you": name, "from": me, "home": str(config.home), "files": given, "rules": None if goal.own else one.raw}
    return {**said, "has": _sha(json.dumps(said, sort_keys=True).encode())}


def bring(config: paths.HarnessPaths, only: list[str] | None = None, *, due: bool = False) -> dict[str, str]:
    along, trouble, stamps = _along(config)
    one = rules_source.load(config)
    if one is None:
        raise Wrong("the source of the rules isn't on this machine")
    known = goals(config)
    if odd := {*(only or ())} - known.keys():
        raise Wrong(f"no machine is called {min(odd)}. There are: {', '.join(known)}")
    kept, now = rules_source.said(config, "brought"), time.time()
    rows: Row = {name: row for name, row in kept.get("to", {}).items() if name in known}
    lists = _lists(config)
    loads = {name: _load(config, one, name, known[name], along, lists) for name in only or known}
    if due:
        loads = {name: load for name, load in loads.items() if _is_due(rows.get(name, {}), load["has"], now)}

    def sends(name: str) -> tuple[Row, str]:
        return ask(known[name].there, loads[name])

    if loads:
        with ThreadPoolExecutor(len(loads)) as pool:
            answers = dict(zip(loads, pool.map(sends, loads), strict=True))
        for name, (answer, why) in answers.items():
            was: Row = rows.get(name, {})
            why = why or str(answer.get("why") or "")
            as_before = (was.get("why") == AWAY) == (why == AWAY)
            since = (was.get("since") or now) if as_before else now
            rows[name] = (
                {"has": loads[name]["has"], "at": now, "why": "", "tries": 0, "since": 0}
                if not why
                else {
                    "has": was.get("has", ""),
                    "at": now,
                    "why": why,
                    "tries": was.get("tries", 0) + 1,
                    "since": since,
                    "rest": bool(answer.get("rest")),
                    "tried": loads[name]["has"],
                }
            )
    _note(config, "brought", {"to": rows, "stamps": stamps, "trouble": trouble, "at": now})
    return {name: rows[name]["why"] for name in loads}


def _is_due(row: Row, has: str, now: float) -> bool:
    if row.get("why"):
        return row.get("tried") != has or rules_source.again(row, now)
    return row.get("has") != has


def ask(there: Machine, said: Row) -> tuple[Row, str]:
    line = shared.begin(there, "", of="rules-there")
    late = Timer(LIMIT_S, line.kill)
    late.start()
    try:
        assert line.stdin and line.stdout
        shared.say(line.stdin.fileno(), said)
        return shared.hear(line.stdout.fileno()), ""
    except (OSError, ValueError) as exc:
        return {}, shared.broke(line, exc)
    finally:
        late.cancel()
        finish_group(line)


def serve(argv: object = ()) -> int:
    config = paths.resolve()
    try:
        said = shared.hear(0)
        answer = _hears(config, said) if said.get("say") else _takes(config, said)
    except _PROBLEMS as exc:
        answer = {"why": render(exc) if isinstance(exc, HarnessError) else f"{type(exc).__name__}: {exc}"}
    shared.say(1, answer)
    return 0


def _hears(config: paths.HarnessPaths, said: Row) -> Row:
    from . import rules

    code, text = rules.quiet(cast(list[str], said["say"]), said.get("typed", ""))
    return {"code": code, "text": text}


def _takes(config: paths.HarnessPaths, said: Row) -> Row:
    raw = said["rules"]
    if raw is not None and not isinstance(raw, str):
        raise Wrong("the rules must be text")
    found = (rules_source.read(raw), said["you"]) if raw is not None else None
    want, wrong = dict[Path, str](), dict[str, str]()
    for name, text in said["files"].items():
        mine = config.config / everywhere.NAME if name.startswith("list:") else host.place(config, name)
        text = text.replace(f"{said['home']}/", f"{config.home}/")
        if why := _broken(config, mine.name, text):
            wrong[str(mine)] = why
        else:
            want[mine] = text
    with rules_source.turn(config):
        if rules_source.load(config):
            return {"why": "it has a source of its own, so nothing was changed there"}
        if raw:
            files.atomic_write(_folder(config) / rules_source.NAME, raw.encode())
        else:
            _leaves(config)
        _note(config, "here", {**rules_source.said(config, "here"), "name": said["you"], "from": said["from"], "own": not raw, "at": time.time()})
        done = _puts(config, want, found, wrong)
        here = rules_source.said(config, "here")
    not_so: Row = here.get("wrong", {})
    return {
        "wrote": done + _skills(config),
        "why": "; ".join(f"{one if one.startswith('Windows/') else Path(one).name}: {why}" for one, why in not_so.items()),
        "rest": not not_so.keys() & set(here.get("rules", [])) and not any(at.startswith("Windows/") for at in not_so),
    }


def _leaves(config: paths.HarnessPaths) -> None:
    here = rules_source.said(config, "here")
    leads = rules_source.leads_file(config)
    startup = ""
    with suppress(*_PROBLEMS):
        startup = rules_source.startup(config)
    for at in here.get("rules", []):
        file, wrote = Path(at), here.get("wrote", {}).pop(at, "")
        before = host.read(Path(copy)) if (copy := here.get("first", {}).get(at)) else None
        if file.is_symlink() or (raw := host.read(file)) is None or _sha(raw) != wrote:
            continue
        if file == leads:
            file.unlink()
        elif before:
            files.atomic_write(file, before, mode=file.stat().st_mode & 0o777)
            del here["first"][at]
        else:
            plain = rules_source.current(None, raw.decode())
            if startup:
                plain = plain.replace(f"\n{startup}\n", "\n", 1)
            if plain.encode() != raw:
                files.atomic_write(file, plain.encode(), mode=file.stat().st_mode & 0o777)
            here.setdefault("left", {})[at] = _sha(plain.encode())
    if here:
        _note(config, "here", {**here, "rules": []})
    (_folder(config) / rules_source.NAME).unlink(missing_ok=True)


def due(*, local: bool = False) -> None:
    config = paths.resolve()
    config.ensure_state_dir(_folder(config))
    try:
        write(config)
        if local:
            return
        with files.exclusive_lock(_folder(config) / "bring.lock", timeout_s=2 * LIMIT_S):
            bring(config, due=True)
    except _PROBLEMS:
        return


def _since(copy: str) -> float:
    with suppress(OSError):
        return Path(copy).stat().st_ctime
    return 0


def _shown(config: paths.HarnessPaths, at: str) -> str:
    return at.replace(f"{config.home}/", "~/", 1)


def put_right(config: paths.HarnessPaths) -> None:
    with suppress(*_PROBLEMS):
        write(config)


def checks(config: paths.HarnessPaths, *, ever: bool = False) -> list[Check]:

    def one(code: str, message: str, step: str, *, note: bool = False) -> Check:
        return Check("rules", f"rules.{code}", "you", message, step, note)

    out: list[Check] = []
    if warning := t3_list.completed_hours(config)[1]:
        out.append(one("thread-list", warning, f"Correct {config.config / 'thread-list.toml'} at its source."))
    here, now = rules_source.said(config, "here"), time.time()
    try:
        found = source(config)
    except _PROBLEMS as exc:
        where = rules_source.place(config)
        return [*out, one("source", f"The source of the general rules can't be used, so nothing is written from it: {exc}.", f"Correct {where}.")]
    first = [
        one(
            "first",
            f"What stood in {_shown(config, at)} until {day(when)} lies in {_shown(config, copy)}{'' if here.get('own') else ', because since then it is written for all machines'}.",
            "",
            note=True,
        )
        for at, copy in here.get("first", {}).items()
        if copy and (when := _since(copy)) and (ever or now - when < TOLD_S)
    ]
    if not found:
        if here.get("own"):
            out += rules_profiles.checks(config, "", {})
        return out + (
            [
                Check(
                    "rules",
                    "rules.own",
                    "ok",
                    f"The general rules here are this machine's own, so nobody writes them ({machines.OWN_RULES} in host.toml on {here.get('from')}).",
                ),
                *first,
            ]
            if here.get("own")
            else []
        )
    wanted = targets(config, *found)
    unread = _unread(wanted)
    out += rules_profiles.checks(config, found[0].startup(found[1]), wanted)
    rules = here.get("rules", [])
    out.extend(one("unread", f"{Path(at).name} {why}.", f"Look at {at}.") for at, why in unread.items())
    if warning := start_provider.read(config, now).warning:
        out.append(one("starts", warning, f"Correct {config.config / 'starts.toml'}."))
    for at, why in here.get("wrong", {}).items():
        if at.startswith("Windows/"):
            continue
        is_ = "isn't written from the rules" if at in rules else f"didn't come from {here.get('from')}, and what was there stays"
        out.append(one("link", f"{Path(at).name} {is_}: {why}.", f"Look at {at}."))
    for at, (copy, when, known) in here.get("kept", {}).items():
        if known and now - when < TOLD_S:
            step = 'Say what is missing: harness rules say "…"' if at in rules else "Whatever is missing goes into the one from which it comes."
            out.append(
                one(
                    f"hand.{_sha(at.encode())[:6]}",
                    f"{Path(at).name} was changed by hand, and on {day(when)} it was written anew from the one source. What stood in it lies in {copy}.",
                    step,
                )
            )
    out += first
    if not rules_source.load(config):
        if all(item.note or item.state == "ok" for item in out):
            out.insert(
                0,
                Check(
                    "rules", "rules.here", "ok", f"The general rules here are those that came on {day(here.get('at', 0))}, and nobody has changed them since."
                ),
            )
        return out
    to = rules_source.said(config, "brought")
    try:
        known = goals(config)
    except HarnessError as exc:
        return [
            *out,
            one("machines", f"The general rules go to no other machine, because host.toml can't be used: {render(exc)}.", f"Correct {config.host_toml}."),
        ]
    for name in known:
        row = to.get("to", {}).get(name, {})
        if row and not row.get("why"):
            continue
        soon = bool(row) and (row["why"] == AWAY or now - row["since"] < TRIES_S)
        why = f"{row['why']}, since {day(row['since'])}" if row else "nobody has sent them yet"
        lacks = "has the general rules, and not all that goes along with them" if row.get("rest") else "doesn't have the general rules of now"
        out.append(one(f"machine.{name}", f"{name} {lacks} ({why}).", f"It is tried again by itself. At once: harness rules bring {name}", note=soon))
    if to.get("trouble"):
        out.append(
            one(
                "along",
                f"Not all that goes along with the rules goes: {to['trouble']}. Of that the machines keep what they have.",
                "Put it right on this machine.",
            )
        )
    out += [one(code, text, step) for code, text, step in rules_look.said(config)]
    own = [name for name, goal in known.items() if goal.own]
    if own:
        out.append(one("own", f"{', '.join(own)} keeps rules of its own (own_rules in host.toml).", "", note=True))
    if not [item for item in out if item.state != "ok" and (not item.note or item.code.startswith("rules.machine."))]:
        out.insert(
            0,
            Check(
                "rules",
                "rules.same",
                "ok",
                f"All {len(known) + 1 - len(own)} machines have the same general rules, those of {day(rules_source.place(config).stat().st_mtime)}.",
            ),
        )
    return out


if __name__ == "__main__":
    sys.exit(serve())
