"""harness listener: the one program that answers the hooks of all agents on this machine, and what our own checks cost.

Every installation puts it there and enters it in the settings of Claude. `stay` is what its service runs."""

import argparse
import json
import os
import sys
import time
from collections.abc import Iterator, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Final

from harness_core import listener, listener_cost, listener_cpu, listener_service, paths
from harness_core.guard import settings

from . import hooks, review_hooks
from .guard import PROBLEMS
from .probes import Check

GONE: Final[tuple[tuple[str, str], ...]] = (
    ("compact", "PostToolUse"),
    ("compact", "PostCompact"),
    ("waiting", "PostToolBatch"),
    ("radar", "PostToolUse"),
    ("radar", "SessionEnd"),
    ("scale", "PostToolUse"),
    ("scale", "UserPromptSubmit"),
    ("places", "PreToolUse"),
    ("handed", "Stop"),
    ("handed", "StopFailure"),
)
"""Hooks from before that started a program for the same thing. They go once the listener answers."""


def entry(event: str, at: listener.Address) -> settings.Registration:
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


def _old(feature: str, event: str) -> settings.Registration:
    """Enough of an entry from before to find it. Whether it is ours says the record of whoever has written it."""
    marker = f"agent-harness-{feature}-v1-{event}"
    return settings.Registration(event, (marker,), {"hooks": []})


def enter(config: paths.HarnessPaths, path: Path) -> str:
    """Have this Claude ask the listener, and take out what started a program for the same. Returns what is wrong, if anything."""
    at = listener.address(config.state)
    if not at:
        return "the listener has no address yet"
    root = config.state / "listener"

    def save(change: settings.Change) -> None:
        if change.before != change.after or change.planned_stage or change.receipt or change.forget:  # fmt: skip
            config.ensure_state_dir(change.state)
            change.save()

    for event in listener.LIMITS:
        change = settings.plan(path, root / event, registration=entry(event, at))
        if change.disabled or change.status == "moved":
            return "hooks are switched off or were moved there"
        save(change)
    for feature, event in GONE:
        of = config.state / feature / event
        save(settings.plan(path, of, remove=True, registration=_old(feature, event)))  # fmt: skip
    return ""


def put(config: paths.HarnessPaths) -> Iterator[str]:
    """Start the listener, and once it answers enter it in the settings of each Claude here. Says what could not be done."""
    listener_service.apply()
    for home in hooks.destinations(config):
        if home.provider == "claude" and not review_hooks.shut_off(home.path):
            try:
                why = enter(config, home.path)
            except PROBLEMS as exc:
                why = review_hooks.why(exc)
            if why:
                yield f"hooks of {home.name}, listener: {why}"


def check(config: paths.HarnessPaths, home: hooks.Destination, repair: bool) -> Check:
    """For the doctor: whether somebody answers, and whether this Claude asks there and starts nothing for the same any more."""
    say = partial(Check, "agents", "hooks.listener.claude")
    fix = '"$HOME/.local/bin/harness" doctor --fix'
    if review_hooks.shut_off(home.path):
        return say("you", f"{home.name} has all hooks switched off.", "Whoever wants them switches them on.")  # fmt: skip
    try:
        if repair and (wrong := [*put(config)]):
            return say("you", f"{'. '.join(wrong)}.", "Review these settings.")
        if not listener_service.up():
            return say("fix", "The listener does not answer, so agents go on without what it tells them.", fix)  # fmt: skip
        at = listener.address(config.state)
        root = config.state / "listener"
        new = [ev for ev in listener.LIMITS if at and settings.plan(home.path, root / ev, registration=entry(ev, at)).status != "current"]  # fmt: skip
        old = [f"{one} {ev}" for one, ev in GONE if settings.plan(home.path, config.state / one / ev, remove=True, registration=_old(one, ev)).existing]  # fmt: skip
    except PROBLEMS as exc:
        return say("you", f"{home.name} listener: {review_hooks.why(exc)}.", "Review these settings.")  # fmt: skip
    if new or old:
        text = [f"does not ask it at {', '.join(new)}"] * bool(new)
        text += [f"still starts {', '.join(old)}"] * bool(old)
        return say("fix", f"{home.name} {' and '.join(text)}.", fix)
    return say("ok", listener_cost.said(config.state) or "The listener answers.")


def follow() -> None:
    """The port was taken by somebody else, and the listener has another one now."""
    if listener_service.up(listener_service.READY_S):
        for one in put(paths.resolve()):
            print(one, file=sys.stderr)


def _show(config: paths.HarnessPaths) -> int:
    at = listener.address(config.state)
    its = listener.answers(at) if at else None
    if its:
        since = time.strftime("%d %b %H:%M", time.localtime(its["since"]))
        print(f"The listener answers. This release runs since {since}.")
    else:
        print("The listener does not answer. Agents go on without it: harness skills install brings it back.")  # fmt: skip
    rows = [*listener_cost.cost(config.state).values()][-24:]
    print(listener_cost.said(config.state) or "No agent has asked it yet.")
    parts: dict[str, list[float]] = {}
    for row in rows:
        for name, counts in row["parts"].items():
            parts[name] = [a + b for a, b in zip(parts.get(name, [0, 0, 0]), counts)]
    for name, (n, ms, late) in sorted(parts.items(), key=lambda one: -one[1][1]):
        too_late = f", {late:,.0f} times said one step later" if late else ""
        print(f"  {name:<10} {ms / n:6.2f} ms each time, {n:,.0f} times{too_late}")
    if sys.platform == "linux":
        print("Heaviest threads in the last hour. " + listener_cpu.COVERAGE)
        biggest = listener_cpu.top(config.state, time.time())
        if not biggest:
            print("  No completed commands measured.")
        for row in biggest:
            print(f"  {row['seconds']:8.2f} CPU seconds  {row['name']}")
    return 0 if its else 1


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="harness listener", description=__doc__)
    parser.add_argument("do", nargs="?", choices=("status", "stay"), default="status")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    config = paths.resolve()
    if args.do == "stay":
        # Without all that a command loads. This program stays for weeks.
        library = str(Path(listener.__file__).resolve().parents[1])
        os.execv(sys.executable, [sys.executable, "-I", "-S", "-c", listener.STAYS, library])  # fmt: skip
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
