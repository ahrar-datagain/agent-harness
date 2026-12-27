"""The general rules on every machine: what each provider reads there is written from the one source, and nobody has to bring it.

The machine that has the source sends it to all machines of host.toml as soon as it has changed (the listener looks every two
seconds). There the same program writes the files, so each machine knows its own accounts and its own part. What else has to be the
same everywhere goes along: the list of `everywhere`, and each file that a row of it calls `same = true`. A machine that didn't get
it is asked again by itself, and `harness doctor` names it.

A file that somebody has changed by hand is written over, because its rules hold on one machine only. What was in it is kept first
and named. docs/shared-rules.md has the whole."""

import hashlib
import json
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
    machines,
    paths,
    rules_look,
    rules_source,
    shared,
)
from harness_core.errors import HarnessError, render
from harness_core.late import day
from harness_core.processes import finish_group
from harness_core.rules_source import LEADS, Source, Wrong
from harness_core.trip import Machine

from .discovery import locations
from .probes import Check

type Row = dict[str, Any]

LIMIT_S: Final = 60
YOUNG_S: Final = 600
"""A program that was changed so lately waits: somebody may still be at it."""
TRIES_S: Final = 3600
AWAY: Final = shared.ended(255)
ANTIGRAVITY_READS: Final = 24_000
TOLD_S: Final = 3 * 86_400
_KINDS: Final = {"Claude Code": "claude", "Codex": "codex"}
_PROBLEMS: Final = (HarnessError, OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError)  # fmt: skip
_NOBODY: Final = f"# No agent works on this machine, so nothing of the list has to hold here.\n{everywhere.END}\n"  # fmt: skip


def _folder(config: paths.HarnessPaths) -> Path:
    return config.state / "rules"


def _note(config: paths.HarnessPaths, name: str, said: Row) -> None:
    config.ensure_state_dir(_folder(config))
    files.atomic_write(_folder(config) / f"{name}.json", json.dumps(said, indent=1).encode())  # fmt: skip


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


# ---- On this machine -----------------------------------------------------------------------------------------------------


def source(config: paths.HarnessPaths) -> tuple[Source, str] | None:
    """The rules for this machine, and what it is called in them. From the source itself or from the last copy that came. Where
    the source once was and is no more, a copy that nobody has sent counts for nothing: somebody has ended it."""
    if one := rules_source.load(config):
        return one, rules_source.me(config)
    here = rules_source.said(config, "here")
    if here.get("from") and (raw := host.read(_folder(config) / rules_source.NAME)):
        return rules_source.read(raw.decode()), here.get("name", "")
    return None


def leads_shown(config: paths.HarnessPaths) -> Path:
    file = rules_source.leads_file(config)
    return Path("~") / file.relative_to(config.home) if file.is_relative_to(config.home) else file  # fmt: skip


def comes_from(config: paths.HarnessPaths) -> str:
    """The machine that has the source, where it isn't this one."""
    return rules_source.said(config, "here").get("from", "")


def targets(config: paths.HarnessPaths, one: Source, name: str) -> dict[Path, str]:
    """Each file that an agent of this machine reads, and what stands in it. Only for providers that are set up here."""
    shown = leads_shown(config)
    out = {
        rules_source.leads_file(config): rules_source.written(one, LEADS, name, shown)
    }
    for agent in locations(config.home):
        if agent.instructions.parent.is_dir():
            of = _KINDS.get(agent.provider, rules_source.ANTIGRAVITY)
            out[agent.instructions] = rules_source.written(one, of, name, shown)
    return {file: text for file, text in out.items() if text}


def write(config: paths.HarnessPaths) -> list[str]:
    """Write what differs, and say which files. Once an hour each machine does it by itself, also for an account that is new."""
    if not (found := source(config)):
        return []
    one, name = found
    if rules_source.load(config):
        _taken(config, one)
    of_rules = targets(config, one, name)
    changed = _puts(config, of_rules, of_rules)
    return changed + _skills(config)


def _taken(config: paths.HarnessPaths, one: Source) -> None:
    """Whatever somebody took out of the source by hand since the last time lies in the archive too."""
    copy = _folder(config) / rules_source.NAME
    if raw := host.read(copy):
        with suppress(Wrong):
            rules_source.vanished(config, rules_source.read(raw.decode()), one)
    if raw != one.raw.encode():
        config.ensure_state_dir(copy.parent)
        files.atomic_write(copy, one.raw.encode())


def _puts(config: paths.HarnessPaths, want: Mapping[Path, str], of_rules: Mapping[Path, str]) -> list[str]:  # fmt: skip
    rules = sorted(map(str, of_rules))
    here, changed = rules_source.said(config, "here"), list[str]()
    wrote: Row = {**here.get("wrote", {})}
    kept, wrong = here.get("kept", {}), dict[str, str]()
    # What stood there before the first writing, for whoever wants it back. Empty if there was nothing.
    first: Row = {**here.get("first", {})}
    for file, text in want.items():
        at = str(file)
        if file.is_symlink():
            wrong[at] = "it is a link, and whoever made it may keep the file somewhere else"  # fmt: skip
            continue
        old, new = host.read(file) or b"", text.encode()
        if old != new:
            copy = ""
            if old.strip() and wrote.get(at) != _sha(old):
                # The first time everything there is somebody's own. Afterwards only what was changed by hand.
                copy = str(_keeps(config, file))
                kept[at] = [copy, time.time(), at in wrote]
            if at not in wrote:
                first[at] = copy
            mode = file.stat().st_mode & 0o777 if file.exists() else 0o755 if text.startswith("#!") else 0o644  # fmt: skip
            file.parent.mkdir(parents=True, exist_ok=True)
            files.atomic_write(file, new, mode=mode)
            changed.append(at)
        wrote[at] = _sha(new)
    if (
        changed
        or here.get("wrong", {}) != wrong
        or here.get("wrote") != wrote
        or here.get("rules") != rules
    ):
        _note(config, "here", {**rules_source.said(config, "here"), "wrote": wrote, "rules": rules, "kept": kept, "first": first, "wrong": wrong})  # fmt: skip
    return changed


def _unread(want: Mapping[Path, str]) -> dict[str, str]:
    """Written as it should be, and all the same not read as a whole."""
    out = dict[str, str]()
    for file, text in want.items():
        over = file.with_name("AGENTS.override.md")
        if file.name == "AGENTS.md" and (host.read(over) or b"").strip():
            out[str(file)] = f"isn't read by Codex, because {over} takes its place"
        if file.name == "GEMINI.md" and (size := len(text.encode())) > ANTIGRAVITY_READS:  # fmt: skip
            out[str(file)] = f"has {size:,} bytes, and Antigravity reads only the first {ANTIGRAVITY_READS:,}"  # fmt: skip
    return out


def _keeps(config: paths.HarnessPaths, file: Path) -> Path:
    """The content is a part of the name, so that two of one second don't write over each other."""
    folder, data = config.ensure_state_dir(_folder(config) / "kept"), file.read_bytes()
    of = hashlib.sha256(str(file).encode() + data).hexdigest()[:8]
    copy = folder / f"{time.strftime('%m%d-%H%M%S')}-{of}-{file.name}"
    files.atomic_write(copy, data)
    return copy


def _skills(config: paths.HarnessPaths) -> list[str]:
    """Antigravity reads no skill through a link, so a person's own skills lie there as copies. Those of the harness have their
    own way (`harness skills`)."""
    shelf, ours = config.home / ".agents/skills", config.data
    out = list[str]()
    for agent in locations(config.home):
        if "Antigravity" not in agent.provider or not agent.instructions.parent.is_dir():  # fmt: skip
            continue
        for skill in sorted(shelf.iterdir()) if shelf.is_dir() else ():
            real, copy = skill.resolve(), agent.skills_dir / skill.name
            if real.is_relative_to(ours) or not (real / "SKILL.md").is_file():
                continue
            if copy.is_symlink() or _tree(copy) != _tree(real):
                _copies(real, copy)
                out.append(str(copy))
    return out


def _tree(folder: Path) -> dict[str, bytes]:
    return {str(one.relative_to(folder)): one.read_bytes() for one in folder.rglob("*") if one.is_file() and not one.is_symlink()}  # fmt: skip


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


# ---- To the others -------------------------------------------------------------------------------------------------------


class Goal(NamedTuple):
    there: Machine
    # No agent works there, or it keeps the person's own rules.
    empty: bool
    own: bool


def goals(config: paths.HarnessPaths) -> dict[str, Goal]:
    """Every other machine of host.toml, each once. One that only takes runs has no agents, so of the list nothing holds there."""
    known, me = machines.load(config), rules_source.me(config)
    out = {name: Goal(machines.reach(row), bool(row.get(machines.NO_AGENTS)), bool(row.get(machines.OWN_RULES))) for name, row in known.items() if name != me}  # fmt: skip
    there = {_address(row) for row in known.values()}
    for name, row in machines.load(config, "helpers").items():
        if _address(row) not in there:
            there.add(_address(row))
            out[name] = Goal(machines.reach(row), True, False)
    return out


def _address(row: Mapping[str, Any]) -> str:
    return str(row["ssh"]).rpartition("@")[2]


class Along(NamedTuple):
    """What has to be the same on every machine beside the rules."""

    # By the place below the home folder: the text, and the row that names it.
    files: dict[str, tuple[str, everywhere.Row]]
    # Why some of it doesn't go.
    trouble: str
    # When each of it was changed last, also of the rules and the settings. The listener compares only this.
    stamps: dict[str, float]


def _along(config: paths.HarnessPaths) -> Along:
    """Programs belong together: if one of them can't be read by its language, none goes, and it is said why.

    The times come first. What is changed while this reads is newer than its time then, and goes the next time."""
    of_ours = [rules_source.place(config), config.config / everywhere.NAME, config.host_toml]  # fmt: skip
    stamps = {str(one): one.stat().st_mtime for one in of_ours if one.exists()}
    out, wrong, young = dict[str, tuple[str, everywhere.Row]](), list[str](), False
    try:
        rows = (everywhere.rows(config) or ([],))[0]
    except _PROBLEMS as exc:
        # `harness doctor` says it with the list itself.
        return Along({}, f"the list of what holds on every machine can't be used ({exc})", stamps)  # fmt: skip
    for row in rows:
        if not row.get(everywhere.SAME):
            continue
        name = str(row["file"])
        try:
            file = host.place(config, name)
            at = file.stat().st_mtime
            text = file.read_text("utf-8")
        except (OSError, ValueError) as exc:
            wrong.append(f"{name} can't be read ({type(exc).__name__})")
            continue
        out[name], stamps[str(file)] = (text, row), at
        if text.startswith("#!"):
            if time.time() - at < YOUNG_S:
                # So the listener comes again until it is old enough.
                young, stamps[str(file)] = True, 0
            if why := _broken(file, text):
                wrong.append(f"{file.name}: {why}")
    if wrong or young:
        out = {name: one for name, one in out.items() if not one[0].startswith("#!")}
    return Along(out, "; ".join(wrong), stamps)


def _broken(file: Path, text: str) -> str:
    """Why the program that would run it can't read it. The Python of the system runs these on every machine, not ours."""
    first = text.split("\n", 1)[0]
    if "python" in first:
        argv = ["/usr/bin/python3", "-S", "-c", "import sys; compile(sys.stdin.read(), sys.argv[1], 'exec')", file.name]  # fmt: skip
    elif "sh" in first:
        argv = ["bash", "-n"]
    else:
        return ""
    try:
        done = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=20)  # fmt: skip
    except OSError, subprocess.TimeoutExpired:
        return "nothing here could look at it"
    return "" if not done.returncode else (done.stderr.strip().splitlines() or ["it can't be read"])[-1]  # fmt: skip


def _load(config: paths.HarnessPaths, one: Source, name: str, goal: Goal, along: Mapping[str, tuple[str, everywhere.Row]]) -> Row:  # fmt: skip
    """All that goes to one machine."""
    given = {path: text for path, (text, row) in along.items() if everywhere.here(row, name)}  # fmt: skip
    if raw := host.read(config.config / everywhere.NAME):
        given[f"list:{everywhere.NAME}"] = _NOBODY if goal.empty else raw.decode()
    said: Row = {"you": name, "from": rules_source.me(config), "home": str(config.home), "files": given, "rules": None if goal.own else one.raw}  # fmt: skip
    return {**said, "has": _sha(json.dumps(said, sort_keys=True).encode())}


def bring(config: paths.HarnessPaths, only: list[str] | None = None, *, due: bool = False) -> dict[str, str]:  # fmt: skip
    """To every machine that doesn't have the rules of now. Empty for one that has them, otherwise why not."""
    along, trouble, stamps = _along(config)
    one = rules_source.load(config)
    if one is None:
        raise Wrong("the source of the rules isn't on this machine")
    known = goals(config)
    if odd := {*(only or ())} - known.keys():
        raise Wrong(f"no machine is called {min(odd)}. There are: {', '.join(known)}")
    kept, now = rules_source.said(config, "brought"), time.time()
    rows: Row = {name: row for name, row in kept.get("to", {}).items() if name in known}
    loads = {name: _load(config, one, name, known[name], along) for name in only or known}  # fmt: skip
    if due:
        loads = {name: load for name, load in loads.items() if _is_due(rows.get(name, {}), load["has"], now)}  # fmt: skip

    def sends(name: str) -> tuple[Row, str]:
        return ask(known[name].there, loads[name])

    if loads:
        with ThreadPoolExecutor(len(loads)) as pool:
            answers = dict(zip(loads, pool.map(sends, loads), strict=True))  # fmt: skip
        for name, (answer, why) in answers.items():
            was: Row = rows.get(name, {})
            why = why or str(answer.get("why") or "")
            # An hour counts from when it answered again, not from when it fell asleep.
            since = (
                (was.get("since") or now)
                if (was.get("why") == AWAY) == (why == AWAY)
                else now
            )
            rows[name] = {"has": loads[name]["has"], "at": now, "why": "", "tries": 0, "since": 0} if not why else {"has": was.get("has", ""), "at": now, "why": why, "tries": was.get("tries", 0) + 1, "since": since}  # fmt: skip
    _note(config, "brought", {"to": rows, "stamps": stamps, "trouble": trouble, "at": now})  # fmt: skip
    return {name: rows[name]["why"] for name in loads}


def _is_due(row: Row, has: str, now: float) -> bool:
    return rules_source.again(row, now) if row.get("why") else row.get("has") != has


def ask(there: Machine, said: Row) -> tuple[Row, str]:
    """One question to the harness of another machine, and why there was no answer."""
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
    """The other end, started over ssh: what comes is written here. Also a word of the person that somebody heard elsewhere."""
    config = paths.resolve()
    try:
        said = shared.hear(0)
        answer = _hears(config, said) if said.get("say") else _takes(config, said)
    except _PROBLEMS as exc:
        answer = {"why": render(exc) if isinstance(exc, HarnessError) else f"{type(exc).__name__}: {exc}"}  # fmt: skip
    shared.say(1, answer)
    return 0


def _hears(config: paths.HarnessPaths, said: Row) -> Row:
    from . import rules

    code, text = rules.quiet(cast(list[str], said["say"]), said.get("typed", ""))
    return {"code": code, "text": text}


def _takes(config: paths.HarnessPaths, said: Row) -> Row:
    if rules_source.load(config):
        return {"why": "it has a source of its own, so nothing was changed there"}
    of_rules = dict[Path, str]()
    raw = said.get("rules")
    if raw:
        # Read before anything is written: one that this harness can't read changes nothing here.
        one = rules_source.read(raw)
        config.ensure_state_dir(_folder(config))
        files.atomic_write(_folder(config) / rules_source.NAME, raw.encode())
        of_rules = targets(config, one, said["you"])
    _note(config, "here", {**rules_source.said(config, "here"), "name": said["you"], "from": said["from"], "at": time.time()})  # fmt: skip
    want = {**of_rules}
    for name, text in said["files"].items():
        mine = config.config / everywhere.NAME if name.startswith("list:") else host.place(config, name)  # fmt: skip
        want[mine] = text.replace(f"{said['home']}/", f"{config.home}/")
    done = _puts(config, want, of_rules)
    wrong = rules_source.said(config, "here").get("wrong", {})
    return {"wrote": done + _skills(config), "why": "; ".join(f"{Path(one).name}: {why}" for one, why in wrong.items())}  # fmt: skip


# ---- By itself -----------------------------------------------------------------------------------------------------------


def due() -> None:
    """Started by the listener after a change of the source, and as long as a machine lacks it. The second waits for the first:
    that one may have read the source before the last change."""
    config = paths.resolve()
    config.ensure_state_dir(_folder(config))
    try:
        with files.exclusive_lock(
            _folder(config) / "bring.lock", timeout_s=2 * LIMIT_S
        ):
            write(config)
            bring(config, due=True)
    except _PROBLEMS:
        return  # The doctor reads the same source and says what is wrong with it.


def put_right(config: paths.HarnessPaths) -> None:
    """Once an hour, on every machine: a file that was changed by hand, an account that is new, a skill that is older."""
    with suppress(*_PROBLEMS):
        write(config)


def checks(config: paths.HarnessPaths) -> list[Check]:
    """How the rules stand here, and where the source is also on all other machines. Nothing where nobody uses them."""

    def one(code: str, message: str, step: str, *, note: bool = False) -> Check:
        return Check("rules", f"rules.{code}", "you", message, step, note)

    here, now = rules_source.said(config, "here"), time.time()
    try:
        found = source(config)
    except _PROBLEMS as exc:
        where = rules_source.place(config)
        return [one("source", f"The source of the general rules can't be used, so nothing is written from it: {exc}.", f"Correct {where}.")]  # fmt: skip
    if not found:
        return []
    unread = _unread(targets(config, *found))
    out = [one("unread", f"{Path(at).name} {why}.", f"Look at {at}.") for at, why in unread.items()]  # fmt: skip
    out += [one("link", f"{Path(at).name} isn't written from the rules: {why}.", f"Look at {at}.") for at, why in here.get("wrong", {}).items()]  # fmt: skip
    for at, (copy, when, known) in here.get("kept", {}).items():
        if known and now - when < TOLD_S:
            out.append(one(f"hand.{_sha(at.encode())[:6]}", f"{Path(at).name} was changed by hand, and on {day(when)} it was written anew from the one source. What stood in it lies in {copy}.", 'Say what is missing: harness rules say "…"'))  # fmt: skip
    if not rules_source.load(config):
        return out or [Check("rules", "rules.here", "ok", f"The general rules here are those that came on {day(here.get('at', 0))}, and nobody has changed them.")]  # fmt: skip
    to = rules_source.said(config, "brought")
    try:
        known = goals(config)
    except HarnessError as exc:
        return [*out, one("machines", f"The general rules go to no other machine, because host.toml can't be used: {render(exc)}.", f"Correct {config.host_toml}.")]  # fmt: skip
    for name in known:
        row = to.get("to", {}).get(name, {})
        if row and not row.get("why"):
            continue
        # One that can't be reached gets it as soon as it answers, and a laptop can sleep for days. Nobody has to do anything about that.
        soon = bool(row) and (row["why"] == AWAY or now - row["since"] < TRIES_S)
        why = f"{row['why']}, since {day(row['since'])}" if row else "nobody has sent them yet"  # fmt: skip
        out.append(one(f"machine.{name}", f"{name} doesn't have the general rules of now ({why}).", f"It is tried again by itself. At once: harness rules bring {name}", note=soon))  # fmt: skip
    if to.get("trouble"):
        out.append(one("along", f"What goes along with the rules doesn't go: {to['trouble']}.", "Put it right on this machine."))  # fmt: skip
    out += [one(code, text, step) for code, text, step in rules_look.said(config)]
    own = [name for name, goal in known.items() if goal.own]
    if own:
        out.append(one("own", f"{', '.join(own)} keeps rules of its own (own_rules in host.toml).", "", note=True))  # fmt: skip
    if not [item for item in out if not item.note or item.code.startswith("rules.machine.")]:  # fmt: skip
        out.insert(0, Check("rules", "rules.same", "ok", f"All {len(known) + 1 - len(own)} machines have the same general rules, those of {day(rules_source.place(config).stat().st_mtime)}."))  # fmt: skip
    return out


if __name__ == "__main__":
    sys.exit(serve())
