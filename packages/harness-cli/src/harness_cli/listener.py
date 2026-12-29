import argparse
import json
import os
import shlex
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from functools import cache, partial
from pathlib import Path
from typing import Any, Final

from harness_core import (
    improve,
    listener,
    listener_checks,
    listener_cost,
    listener_cpu,
    listener_service,
    paths,
    words,
)
from harness_core.errors import HarnessError
from harness_core.guard import settings
from harness_core.guard.settings import PROBLEMS

from . import hooks, review_hooks
from .probes import Check

_RADAR: Final = (("radar", "PostToolUse"), ("radar", "SessionStart"))
_SCALE: Final = (("scale", "PostToolUse"), ("scale", "SessionStart"))
_TURN: Final = (("scale", "UserPromptSubmit"), ("radar", "SessionEnd"), ("handed", "Stop"))  # fmt: skip
GONE: Final[Mapping[str, tuple[tuple[str, str], ...]]] = {
    "claude": (
        *_RADAR,
        *_SCALE,
        *_TURN,
        ("places", "PreToolUse"),
        ("handed", "StopFailure"),
        ("waiting", "PostToolBatch"),
        *(
            ("compact", one)
            for one in ("PostToolUse", "PostCompact", "PreCompact", "SessionStart")
        ),
    ),
    "codex": (*_RADAR, *_SCALE, *_TURN, ("waiting", "AfterStep")),
    "antigravity": (
        *_RADAR,
        *_SCALE,
        ("radar", "PreInvocation"),
        ("scale", "PreInvocation"),
        ("handed", "Stop"),
    ),
}
"""Hooks from before that started a program for the same thing. They go once the listener answers, and in Codex once a person has
approved what takes their place."""


def entry(event: str, at: listener.Address) -> settings.Registration:
    """What Claude asks by itself."""
    heads = {listener.KEY: at.key}
    heads |= {listener.header(name): f"${name}" for name in listener.PASSES}
    handler: dict[str, Any] = {
        "type": "http",
        "url": f"http://127.0.0.1:{at.port}/{listener.MARK}/{event}",
        "timeout": listener.LIMITS[event].waits,
        "headers": heads,
        "allowedEnvVars": [*listener.PASSES],
    }
    spec: dict[str, Any] = {"hooks": [handler]}
    if tools := listener.LIMITS[event].tools:
        spec["matcher"] = tools
    return settings.Registration(event, (listener.MARK,), spec)


def small(
    provider: str, event: str, state: Path, *, extra: bool = False
) -> settings.Registration:
    """What has to be a program there: a few lines of shell that ask the listener. Nothing in it depends on a version, so a person
    approves it once."""
    limit, mark = listener.ASKS[provider][event], f"{listener.MARK}-{event}"
    if extra:
        mark = f"{listener.MARK}-extra-{event}"
    argv = ["/bin/bash", str(listener.client(state)), provider, event]
    handler: dict[str, Any] = {
        "type": "command",
        "command": f"# {mark}\nexec {shlex.join(argv)}",
        "timeout": int(limit.waits),
    }
    acp = provider == "antigravity"
    spec: dict[str, Any] = handler if acp and not limit.tools else {"hooks": [handler]}
    if limit.tools:
        spec["matcher"] = listener.OTHER_CALLS if extra else limit.tools
    return settings.Registration(
        event, (mark,), spec, mark if acp else "hooks", append_only=extra
    )


def _old(provider: str, feature: str, event: str) -> settings.Registration:
    """Enough of an entry from before to find it. Whether it is ours says the record of whoever has written it."""
    mark = f"agent-harness-{feature}-v1-{event}"
    native = review_hooks.native(event)
    return settings.Registration(native, (mark,), {"hooks": []}, mark if provider == "antigravity" else "hooks")  # fmt: skip


def _wanted(config: paths.HarnessPaths, home: hooks.Destination) -> dict[str, settings.Registration]:  # fmt: skip
    """Codex ties approval to the exact matcher and position as well as the command, so an entry that hears only what is sent
    stays as it is, also while its approval is pending. A copied entry for both may have no record here, and only an exact match
    of it is safe."""
    provider = home.provider
    at = listener.address(config.state)
    asks = {ev: small(provider, ev, config.state) for ev in listener.ASKS[provider]}
    if provider == "claude" and at:
        asks |= {ev: entry(ev, at) for ev in listener.LIMITS}
    if provider == "codex":
        event, more = "PreToolUse", "PreToolUse-extra"
        whole = asks[event]
        send = replace(whole, entry=whole.entry | {"matcher": listener.SEND_ONLY})
        extra = small(provider, event, config.state, extra=True)
        added = _change(config, home.path, "listener", more, extra)
        try:
            prior = _change(config, home.path, "listener", event, send)
        except settings.Edited:
            if (
                added.existing
                or _change(config, home.path, "listener", event, whole).status
                != "current"
            ):
                raise
        else:
            if prior.status == "current" or (
                added.existing and prior.status == "missing"
            ):
                asks[event], asks[more] = send, extra
            elif added.existing:
                raise settings.Edited
    return asks


def _change(config: paths.HarnessPaths, path: Path, feature: str, event: str, asks: settings.Registration, remove: bool = False) -> settings.Change:  # fmt: skip
    return settings.plan(path, config.state / feature / event, remove=remove, registration=asks)  # fmt: skip


def _save(config: paths.HarnessPaths, change: settings.Change) -> None:
    if change.before != change.after or change.planned_stage or change.receipt or change.forget:  # fmt: skip
        config.ensure_state_dir(change.state)
        change.save()


type Approval = Callable[[], review_hooks.CodexHooks]


def _not_approved(
    config: paths.HarnessPaths,
    path: Path,
    wanted: Mapping[str, settings.Registration],
    says: review_hooks.CodexHooks,
) -> list[str] | None:
    """Which of the new entries Codex would not run yet. None if it doesn't say so."""
    if says.rows is None or says.off or says.why:
        return None
    places = {ev: review_hooks.place(_change(config, path, "listener", ev, asks), asks) for ev, asks in wanted.items()}  # fmt: skip
    return [ev for ev, at in places.items() if says.rows.get(at) != ("", True)]


def enter(
    config: paths.HarnessPaths,
    home: hooks.Destination,
    approval: Approval | None = None,
) -> str | None:
    """Register the listener and retire its predecessors. None means Codex hasn't answered yet."""
    if not listener.address(config.state):
        return "the listener has no address yet"
    wanted = _wanted(config, home)
    for event, asks in wanted.items():
        change = _change(config, home.path, "listener", event, asks)
        if change.disabled or change.status == "moved":
            return "hooks are switched off or were moved there"
        if home.provider in review_hooks.ASKS_A_PERSON and change.status == "outdated":
            return f"{event} differs from the current command. Review it in Codex under /hooks"
        _save(config, change)
    if home.provider in review_hooks.ASKS_A_PERSON:
        # Until a person has approved the new ones the old ones go on, or nothing would be said meanwhile.
        says = (
            approval() if approval else review_hooks.ask_codex(config, home.path.parent)
        )
        if says.gone:
            return f"nobody can say which are approved, because {says.gone}"
        if says.why:
            return "Codex cannot read its hooks file"
        if says.off:
            return "all hooks are switched off in Codex"
        waits = _not_approved(config, home.path, wanted, says)
        if waits is None:
            return None
        if waits:
            return ""
    for feature, event in GONE[home.provider]:
        old = _old(home.provider, feature, event)
        _save(config, _change(config, home.path, feature, event, old, remove=True))
    return ""


def register(config: paths.HarnessPaths, home: hooks.Destination, approval: Approval | None = None) -> str | None:  # fmt: skip
    """Keep one home's error separate from an unanswered approval check."""
    try:
        why = enter(config, home, approval)
    except PROBLEMS as exc:
        why = review_hooks.why(exc)
    return f"hooks of {home.name}, listener: {why}" if why else why


def put(config: paths.HarnessPaths, pending: list[hooks.Destination] | None = None) -> Iterator[str]:  # fmt: skip
    """Start the listener, and once it answers enter it in the settings of each agent here. Says what could not be done."""
    listener_service.apply()
    for home in review_hooks.active_homes(config):
        if home.provider == "claude" and review_hooks.shut_off(home.path):
            continue
        why = register(config, home)
        if why is None:
            if pending is None:
                yield f"{home.name} did not say which listener hooks are approved"
            else:
                pending.append(home)
        elif why:
            yield why


def check(
    config: paths.HarnessPaths,
    home: hooks.Destination,
    repair: bool,
    approval: Approval,
) -> Check:
    """For the doctor: whether somebody answers, and whether this agent asks there and starts nothing for the same any more. A
    repair can add commands, so approval is read once more for the new positions. What a new entry takes the place of goes with
    the next installation, so nothing has to be run after a person has approved it."""
    say = partial(Check, "agents", f"hooks.listener.{home.provider}.entries")
    fix = '"$HOME/.local/bin/harness" doctor --fix'
    if home.provider == "claude" and review_hooks.shut_off(home.path):
        return say("you", f"{home.name} has all hooks switched off.", "Whoever wants them switches them on.")  # fmt: skip
    try:
        if repair:
            listener_service.apply()
            approval = cache(partial(review_hooks.ask_codex, config, home.path.parent))
            if wrong := enter(config, home, approval):
                return say("you", f"{home.name} listener: {wrong}.", "Review these settings.")  # fmt: skip
        if not listener_service.up():
            return say("fix", "The listener does not answer, so agents go on without what it tells them.", fix)  # fmt: skip
        wanted = _wanted(config, home)
        new = [ev for ev, asks in wanted.items() if _change(config, home.path, "listener", ev, asks).status != "current"]  # fmt: skip
        old = [f"{one} {ev}" for one, ev in GONE[home.provider] if _change(config, home.path, one, ev, _old(home.provider, one, ev), remove=True).existing]  # fmt: skip
        says = approval() if home.provider in review_hooks.ASKS_A_PERSON and not new else review_hooks.CodexHooks()  # fmt: skip
        waits = _not_approved(config, home.path, wanted, says) if home.provider in review_hooks.ASKS_A_PERSON and not new else []  # fmt: skip
    except (*PROBLEMS, HarnessError) as exc:
        return say("you", f"{home.name} listener: {review_hooks.why(exc)}.", "Review these settings.")  # fmt: skip
    if waits is None:
        if says.gone:
            return say("unknown", f"Nobody can say which hooks of {home.name} are approved: {says.gone}.", review_hooks.PUT_IT_THERE, note=True)  # fmt: skip
        return say("unknown", f"{home.name} doesn't say which hooks are approved.", "See it in Codex under /hooks.", note=True)  # fmt: skip
    if waits:
        text = f"{home.name} has a new entry of the harness for {', '.join(waits)} and runs it once a person has approved it."
        text += " Until then it goes on as before." if old else ""
        return say("you", text, "Start `codex` in a terminal there, type /hooks and approve it. Nothing else has to be run.", note=bool(old))  # fmt: skip
    if new or old:
        text = [f"does not ask it at {', '.join(new)}"] * bool(new)
        text += [f"still starts {', '.join(old)}"] * bool(old)
        return say("fix", f"{home.name} {' and '.join(text)}.", fix)
    return say("ok", home.provider == "claude" and listener_cost.said(config.state) or f"{home.name} asks the listener.")  # fmt: skip


def follow() -> None:
    """The port was taken by somebody else, and the listener has another one now."""
    if listener_service.up(listener_service.READY_S):
        for one in put(paths.resolve()):
            print(one, file=sys.stderr)


def _show(config: paths.HarnessPaths) -> int:
    at = listener.address(config.state)
    its = listener.answers(at) if at else None
    if its:
        since = words.told_at(its["since"])
        print(f"The listener answers. This release runs since {since}.")
    else:
        print("The listener does not answer. Agents go on without it: harness skills install brings it back.")  # fmt: skip
    hours = listener_cost.cost(config.state)
    rows = [*hours.values()][-24:]
    print(listener_cost.said(config.state) or "No agent has asked it yet.")
    parts: dict[str, list[float]] = {}
    for row in rows:
        for name, counts in row["parts"].items():
            parts[name] = [a + b for a, b in zip(parts.get(name, [0, 0, 0]), counts)]
    for name, (n, ms, late) in sorted(parts.items(), key=lambda one: -one[1][1]):
        too_late = f", {late:,.0f} times said one step later" if late else ""
        print(f"  {name:<10} {ms / n:6.2f} ms each time, {n:,.0f} times{too_late}")
    looks = [(hour, *listener_cost.looks(row)) for hour, row in list(hours.items())[-24:]]  # fmt: skip
    if cut := [one for one in looks if one[2]]:
        print("Looks between two steps that ran out of time. What had no turn in one comes first in the next:")  # fmt: skip
        for hour, n, at in cut:
            most = sorted(at.items(), key=lambda one: -one[1])
            print(f"  {hour} {sum(at.values()):,} of {n:,}, at: {', '.join(f'{name} {many:,}' for name, many in most)}")  # fmt: skip
    elif total := sum(n for _, n, _ in looks):
        print(f"None of {total:,} looks between two steps ran out of time.")
    for hour, row in list(hours.items())[-24:]:
        if counts := row.get("checks"):
            wait = counts.get("wait_ms", 0) / max(1, counts.get("started", 0))
            print(
                f"  {hour} local checks · {counts.get('completed', 0)} completed, "
                f"{counts.get('failed', 0)} incomplete, {counts.get('findings', 0)} findings, "
                f"{counts.get('gone', 0)} gone at recheck, "
                f"wait {wait:.0f} ms mean / {counts.get('max_wait_ms', 0)} max, "
                f"{counts.get('over_minute', 0)} over a minute, "
                f"{counts.get('over_two_minutes', 0)} replies waiting over two minutes since due."
            )
            for line in listener_checks.told(counts):
                print(f"    {line}")
            for provider, (n, total, longest) in sorted(
                counts.get("delivery", {}).items()
            ):
                print(
                    f"    {provider} · {n:,} message{'s' if n != 1 else ''} · edit to reply "
                    f"{total / n / 1000:.1f} s mean / {longest / 1000:.1f} s max"
                )
    if sys.platform == "linux":
        print("Heaviest threads in the last hour. " + listener_cpu.COVERAGE)
        biggest = listener_cpu.top(config.state, time.time())
        if not biggest:
            print("  No completed commands measured.")
        for row in biggest:
            print(f"  {row['seconds']:8.2f} CPU seconds  {row['name']}")
    return 0 if its else 1


def run(argv: Sequence[str]) -> int:
    """`stay` begins without all that a command loads, because it stays for weeks."""
    parser = argparse.ArgumentParser(
        prog="harness listener",
        description="harness listener: the one program that answers the hooks of all agents on this machine, and what our own checks cost.\n\nEvery installation puts it there and enters it in the settings of every agent. `stay` is what its service runs.",
    )
    parser.add_argument(
        "do", nargs="?", choices=("status", "texts", "stay"), default="status"
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--findings",
        metavar="ID",
        help="Show the full list while the checked files are unchanged.",
    )
    args = parser.parse_args(argv)
    config = paths.resolve()
    if args.findings:
        at = listener.address(config.state)
        reply = (
            listener.answers(at, findings=args.findings)
            if at and args.findings.isalnum()
            else None
        )
        if not reply or not reply.get("findings"):
            print(
                "These findings have expired or the listener is unavailable.",
                file=sys.stderr,
            )
            return 1
        print(json.dumps(reply) if args.json else "\n".join(reply["findings"]))
        return 0
    if args.do == "stay":
        library = str(Path(listener.__file__).resolve().parents[1])
        os.execv(sys.executable, [sys.executable, "-I", "-S", "-c", listener.STAYS, library])  # fmt: skip
    if args.do == "texts":
        print("\n".join(improve.shown(config, time.time())))
        return 0
    if args.json:
        at = listener.address(config.state)
        its = listener.answers(at) if at else None
        print(
            json.dumps(
                {
                    "schema": 1,
                    "listener": its,
                    "hours": listener_cost.cost(config.state),
                    "commands": listener_cpu.top(config.state, time.time()),
                    "coverage": listener_cpu.COVERAGE,
                }
            )
        )
        return 0 if its else 1
    return _show(config)
