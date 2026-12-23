"""What the rule changed about the model versions in use, and nobody has answered yet.

Nothing is sent, and nothing is kept about who heard of it. A line is there while the last
change of the rule about a model line is younger than seven days and no person has decided
anything about that line since. So the way back and the switch answer it by themselves.
`noted` answers it without a decision. Its step changes nothing about the line.
"""

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, NamedTuple

from harness_core import line_versions, version_trials
from harness_core.errors import HarnessError
from harness_core.line_versions import PEOPLE, Key, State, Step, about
from harness_core.version_trials import WHERE, Look


class _News(NamedTuple):
    key: Key
    step: Step
    state: State


def counted(n: int, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _news(look: Look) -> list[_News]:
    """What the rule did and nobody has answered. What it only would do now is none."""
    noted = {
        mark
        for s in look.recorded.steps
        if s["step"] == "noted"
        for mark in s["facts"]["noted"]
    }
    last: dict[tuple[Key, str], Step] = {}
    for step in look.recorded.steps:
        key, kind = (step["instance"], step["line"]), step["step"]
        if step["by"] in PEOPLE and kind != "noted":
            last = {of: s for of, s in last.items() if of[0] != key}
        elif kind in ("use", "back", "ready"):
            # Of what everybody got only the outcome counts. The rest stands for itself.
            apart = kind == "back" and not step["facts"]["served"]
            last[key, kind if kind == "ready" else about(step) if apart else ""] = step
    return [
        _News(key, step, look.recorded.lines[key])
        for (key, _), step in sorted(last.items(), key=lambda x: (x[0][0], x[1]["n"]))
        if key in look.plan.lines
        and step["id"] not in noted
        and (step["step"] != "ready" or _waits(key, step, look))
    ]


def _waits(key: Key, step: Step, look: Look) -> bool:
    """One that waits for a person is said only while it can be used, or nobody can tell."""
    state, model = look.recorded.lines[key], step["model"]
    listed = look.snapshot.listed(*key)
    if state.ready != model or (listed and model not in state.tried(listed)):
        return False
    return version_trials.ready(key, state, model, look) is not False


def _passed(facts: Mapping[str, Any]) -> str:
    """How a version did on trial, in half a sentence."""
    clean, back = facts["clean_count"], facts["returned_count"]
    return (
        f"passed its trial ({round(facts['hours'])} hours, "
        f"{counted(facts['finished_count'], 'finished run')}, "
        f"{clean} of {clean + back} hand-ins clean)"
    )


def _said(news: _News, look: Look) -> tuple[str, str, str]:
    """What changed and why, with a place for the providers, and what a person can do."""
    key, step, state = news
    facts, before = step["facts"], step["before"]
    model, target = f"{about(step)} ({WHERE})", f"{key[0]}/{about(step)}"
    day = f"{datetime.fromtimestamp(step['at'], UTC):%d %B}".lstrip("0")
    use = look.command("use", target)
    if step["step"] == "use":
        ways = [("To go back", look.command("back", target))]
        what = (
            f"Model version changed on {day}: {model} replaced {before}, because it {_passed(facts)}."
            if before != step["model"]
            else f"Model version decided on {day}: {model} had only stood in, and it {_passed(facts)}. It stays when an older one is offered again."
        )
    elif step["step"] == "ready":
        what = f"A newer model version was ready on {day}: {model} {_passed(facts)}. Nothing changed, because the {state.by} chose {state.in_use}."
        release = look.command("release", "/".join(key))
        ways = [("To use it", use), ("To let the rule decide", release)]
        if why := version_trials.hindrance(key, look):
            what, ways = f"{what} Nobody can judge now whether it still is. {why}", []
    else:
        broke = f"it broke the rule {facts['rule']} in two threads"
        why = "it does not start here" if step["reason"] == "does_not_start" else broke
        was = "It had been in use." if facts["served"] else "It was not in use."
        what = f"Model version sent back on {day}: {model}, because {why}. {was}"
        ways = [
            ("To use it all the same", use),
            ("To try it once more", look.command("allow", target)),
        ]
    served = state.served(look.snapshot.listed(*key))
    until = f", until T3 lists {state.in_use} again" if served != state.in_use else ""
    now = f"In use now: {served}{until}." if served else "None is given out now."
    if line_versions.may_write():
        ways.append(("To take this line away", f"harness roster noted {step['id']}"))
    return f"{what} {now} Tell your user.", key[0], version_trials.offer(ways)


def lines(look: Look) -> list[str]:
    """One line for each change. Taking it away is a command like the others."""
    return version_trials.said_once(_said(news, look) for news in _news(look))


def note(look: Look, marks: Collection[str]) -> tuple[list[str], str]:
    """Take the lines about these changes away. Nothing about the versions changes.

    An old mark takes no newer line away, because every change has one of its own. The
    second text says what went wrong with the copy."""
    found: list[_News] = []

    def noted(record: line_versions.Record, _: object) -> list[Step]:
        look.recorded = record
        found.extend(news for news in _news(look) if news.step["id"] in marks)
        if not found:
            raise HarnessError("version_news_none")
        facts = [(n.key, {"noted": [n.step["id"]]}) for n in found]
        return [
            line_versions.row(k, "noted", "", "", "lead", "noted", f) for k, f in facts
        ]

    taken = line_versions.write(noted)
    return [news.step["id"] for news in found], taken.trouble
