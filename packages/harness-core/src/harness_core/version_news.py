"""What the rule changed about the model versions in use, and nobody has answered yet.

Nothing is sent, and nothing is kept about who heard of it. A line is there while the last
change of the rule about a model line is younger than seven days and no person has decided
anything about that line since. So the way back and the switch answer it by themselves.
`noted` answers it without a decision. That is no step, because it changes nothing, and if
it is lost the line comes back for the rest of its days.

What happened is said of the step that did it (`line_versions.Event`). What is in use now
is asked of the one function that everybody asks. So the two never contradict each other.
"""

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple, cast

from harness_core import files, line_versions, paths, version_trials
from harness_core.errors import HarnessError
from harness_core.line_versions import Event, Key, State, about, counted
from harness_core.version_trials import Look

_FILE: Final = "model-versions-noted.json"
_KEPT: Final = 7 * 86400  # how long a line is said, in seconds
_WHERE: Final = "\0"  # stands for the providers until it is known how many say the same


class _News(NamedTuple):
    key: Key
    event: Event
    state: State

    @property
    def id(self) -> str:
        return self.event.step["id"]

    @property
    def target(self) -> str:
        return f"{self.key[0]}/{about(self.event.step)}"


def _news(look: Look) -> list[_News]:
    """What the rule did and nobody has answered. What it only would do now is none."""
    oldest = line_versions.now().timestamp() - _KEPT
    noted = _noted()
    found = [
        _News(key, event, state)
        for key, state in sorted(look.recorded.lines.items())
        if key in look.plan.lines and not state.paused
        for event in (state.moved, state.ready)
        if event and event.step["at"] > oldest and event.step["n"] > state.answered
    ]
    return [news for news in found if news.id not in noted and _holds(news, look)]


def _holds(news: _News, look: Look) -> bool:
    """One that waits for a person is said only while it can be used, or nobody can tell."""
    listed = look.snapshot.listed(*news.key)
    if news.event is not news.state.ready or listed is None:
        return True
    if news.state.trial(listed) != news.state.waits:
        return False  # a newer one is tried in its place
    return version_trials.ready(news.key, news.state, look) is not False


def _passed(facts: Mapping[str, Any]) -> str:
    """How a version did on trial, in half a sentence."""
    clean, back = facts.get("clean_count", 0), facts.get("returned_count", 0)
    return (
        f"passed its trial ({round(facts.get('hours', 0))} hours, "
        f"{counted(facts.get('finished_count', 0), 'finished run')}, "
        f"{clean} of {clean + back} hand-ins clean)"
    )


def _now(news: _News, look: Look) -> str:
    listed = look.snapshot.listed(*news.key)
    current, chosen = news.state.current(listed), news.state.chosen
    if current is None:
        return "No version is in use now."
    if listed and chosen and chosen.model not in listed:
        return f"In use now: {current}, until T3 offers {chosen.model} again."
    return f"In use now: {current}."


def _said(news: _News, look: Look) -> tuple[str, str]:
    """What changed and why, with a place for the providers, and what a person can do."""
    step, before, after = news.event
    facts = cast(dict[str, Any], step["facts"])
    model, kind = f"{about(step)} ({_WHERE})", step["step"]
    day = f"{datetime.fromtimestamp(step['at'], UTC):%d %B}".lstrip("0")
    ways: list[tuple[str, str]] = []
    if kind == "use":
        ways = [("To go back", look.command("back", news.target))]
        what = (
            f"Model version changed on {day}: {model} replaced {before}, because it {_passed(facts)}."
            if after != before
            else f"Model version decided on {day}: {model} had only stood in, and it {_passed(facts)}. It stays when an older one is offered again."
        )
    elif kind == "ready":
        held = news.state.held
        by, chosen = (held.by, held.model) if held else ("", "")
        what = f"A newer model version was ready on {day}: {model} {_passed(facts)}. Nothing changed, because the {by} chose {chosen}."
        if version_trials.ready(news.key, news.state, look):
            ways = [
                ("To use it", look.command("use", news.target)),
                ("To let the rule decide", look.command("release", "/".join(news.key))),
            ]
        else:
            what += f" Nobody can judge now whether it still is. {version_trials.hindrance(news.key, look)}"
    elif kind == "back":
        broke = f"it broke the rule {facts.get('rule')} in two threads"
        why = "it does not start here" if step["reason"] == "does_not_start" else broke
        was = "It had been in use." if after != before else "It was only on trial."
        what = f"Model version sent back on {day}: {model}, because {why}. {was}"
        ways = [
            ("To use it all the same", look.command("use", news.target)),
            ("To try it once more", look.command("allow", news.target)),
        ]
    elif step["reason"] == "listed_again":
        what = (
            f"T3 offered {model} again on {day}, so it came back in place of {before}."
        )
    elif step["reason"] == "sent_back":
        what = f"{model} came into use on {day}, because {before} had been sent back."
    else:
        what = f"{model} came into use on {day}, because T3 no longer offered {before}."
    return f"{what} {_now(news, look)} Tell your user.", version_trials.offer(ways)


def lines(look: Look) -> list[str]:
    """One line for each change, whatever the number of providers that it is about."""
    found: dict[str, dict[str, tuple[str, str]]] = {}
    for news in _news(look):
        what, ways = _said(news, look)
        found.setdefault(what, {})[news.key[0]] = (ways, news.id)
    said: list[str] = []
    for what, by_name in found.items():
        ways = {name: text for name, (text, _) in by_name.items() if text}
        shown = " ".join(
            text if len(by_name) == 1 else f"{name}: {text}"
            for name, text in ways.items()
        )
        marks = " ".join(mark for _, mark in by_name.values())
        away = f"To take this line away: harness roster noted {marks}."
        where = what.replace(_WHERE, ", ".join(by_name))
        said.append(" ".join(filter(None, (where, shown, away))))
    return said


def _noted() -> dict[str, float]:
    """The changes that a person has taken note of, and when. What is lost is said again."""
    try:
        found = files.read_state(paths.resolve().state / _FILE)
    except HarnessError:
        return {}
    marks = found.items() if isinstance(found, dict) else ()
    return {mark: at for mark, at in marks if isinstance(at, (int, float))}


def note(look: Look, marks: Iterable[str]) -> list[str]:
    """Take the lines about these changes away. Nothing about the versions changes.

    An old mark takes no newer line away, because every change has one of its own."""
    found = sorted({news.id for news in _news(look)} & {*marks})
    if not found:
        raise HarnessError("version_news_none")
    path, now = paths.resolve().state / _FILE, line_versions.now().timestamp()
    if not files.may_write(path):
        raise HarnessError("line_versions_readonly")
    with files.exclusive_lock(path.with_suffix(".lock"), timeout_s=2):
        # A line is over seven days after its change, so its mark is needed no longer.
        kept = {mark: at for mark, at in _noted().items() if at > now - _KEPT}
        data = json.dumps(kept | dict.fromkeys(found, now))
        files.atomic_write(path, data.encode())
    return found
