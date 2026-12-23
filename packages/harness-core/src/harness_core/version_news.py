"""What the rule changed about the model versions in use, and nobody has answered yet.

Nothing is sent, and nothing is kept about who heard of it. A line is there while the last
thing that the rule did about a model line is younger than seven days and no person has
decided anything about that line since. So the way back and the switch answer it by
themselves. `noted` answers it without a decision. That is no step, because it changes
nothing, and if it is lost the line comes back for the rest of its days.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple, cast

from harness_core import files, line_versions, paths, version_trials
from harness_core.catalog import version_key
from harness_core.errors import HarnessError
from harness_core.line_versions import PEOPLE, Key, counted
from harness_core.version_files import Step
from harness_core.version_trials import Look

_FILE: Final = "model-versions-noted.json"
_DAYS: Final = 7
_WHERE: Final = "\0"  # stands for the providers until it is known how many say the same
# The steps after which another version can be in effect.
_MOVES: Final = ("start", "use", "pin", "back", "release", "stand_in")


class _News(NamedTuple):
    key: Key
    step: Step
    moved: bool  # another version is in effect since then

    @property
    def model(self) -> str:
        """The version that it is about."""
        name = "before" if self.step["step"] == "back" else "model"
        return self.step[name] or ""

    @property
    def target(self) -> str:
        return f"{self.key[0]}/{self.model}"


def _news(look: Look) -> list[_News]:
    """The last thing that the rule did about each line, if it still has to be said."""
    due = {step["id"] for step in look.due}
    serving: dict[Key, str] = {}
    found: dict[Key, _News] = {}
    for step in look.record.steps:
        key, kind = (step["instance"], step["line"]), step["step"]
        if step["id"] in due or not step["model"]:
            continue  # not recorded by this session, or about the record itself
        before = serving.get(key)
        if kind in _MOVES:
            serving[key] = step["model"]
        if step["by"] in PEOPLE:
            found.pop(key, None)
        elif kind == "use" and step["model"] == before:
            found.pop(key, None)  # it stood in, and now it is decided on
        elif kind in ("use", "back", "stand_in"):
            found[key] = _News(key, step, step["model"] != before)
        elif kind == "ready" and step["model"] != step["before"]:
            found[key] = _News(key, step, False)
    oldest = line_versions.now().timestamp() - _DAYS * 86400
    noted = _noted()
    return [
        news
        for key, news in sorted(found.items())
        if key in look.plan.lines
        and news.step["at"] > oldest
        and news.step["id"] not in noted
        and not look.record.lines[key].paused
        and (news.step["step"] != "ready" or _still_ready(news, look))
    ]


def _still_ready(news: _News, look: Look) -> bool:
    """A mark that was taken back takes this back too. The step itself never changes."""
    state = look.record.lines[news.key]
    if state.held is None or state.trial(look.snapshot.listed(*news.key)) != news.model:
        return False
    return version_trials.ready(news.key, state, look) is not False


def _passed(facts: Mapping[str, Any]) -> str:
    """How a version did on trial, in half a sentence."""
    clean, back = facts.get("clean_count", 0), facts.get("returned_count", 0)
    return (
        f"it passed its trial ({round(facts.get('hours', 0))} hours, "
        f"{counted(facts.get('finished_count', 0), 'finished run')}, "
        f"{clean} of {clean + back} hand-ins clean)"
    )


def _said(news: _News, look: Look) -> tuple[str, str]:
    """What changed and why, with a place for the providers, and what a person can do."""
    step, facts = news.step, cast(dict[str, Any], news.step["facts"])
    model, before, kind = step["model"], step["before"], step["step"]
    day = f"{datetime.fromtimestamp(step['at'], UTC):%d %B}".lstrip("0")
    if kind == "use":
        what = f"Model version changed on {day}: {model} ({_WHERE}) is in use in place of {before}, because {_passed(facts)}."
        ways = [("To go back", look.command("back", news.target))]
    elif kind == "ready":
        held = look.record.lines[news.key].held
        by, chosen = (held.by, held.model) if held else ("", "")
        what = f"A newer model version is ready since {day}: {model} ({_WHERE}), because {_passed(facts)}. Nothing changed, because the {by} chose {chosen}."
        ways = [
            ("To use it", look.command("use", news.target)),
            ("To let the rule decide", look.command("release", "/".join(news.key))),
        ]
    elif kind == "back":
        broke = f"it broke the rule {facts.get('rule')} in two threads"
        why = "it does not start here" if step["reason"] == "does_not_start" else broke
        now = f"{model} is in use again" if news.moved else f"{model} stays in use"
        what = f"Model version sent back on {day}: {before} ({_WHERE}), because {why}. {now}."
        ways = [
            ("To use it all the same", look.command("use", news.target)),
            ("To try it once more", look.command("allow", news.target)),
        ]
    elif step["reason"] == "sent_back":
        what = f"{before} ({_WHERE}) was sent back. {model} is in use in its place since {day}."
        ways = []
    elif step["reason"] == "listed_again":
        what = f"T3 offers {model} ({_WHERE}) again since {day}. It is in use again in place of {before}."
        ways = []
    else:
        choice = look.record.lines[news.key].chosen
        chosen = choice.model if choice else before
        what = f"T3 no longer offers {before} ({_WHERE}) since {day}. {model} is in use in its place, until T3 offers {chosen} again."
        ways = []
    away = ("To take this line away", f"harness roster noted {news.target}")
    return f"{what} Tell your user.", version_trials.offer([*ways, away])


def lines(look: Look) -> list[str]:
    """One line for each change, whatever the number of providers that it is about."""
    if look.record.health == "unreadable":
        return []
    found: dict[str, dict[str, str]] = {}
    for news in _news(look):
        what, ways = _said(news, look)
        found.setdefault(what, {})[news.key[0]] = ways
    return [
        f"{what.replace(_WHERE, ', '.join(ways))} "
        + (
            next(iter(ways.values()))
            if len(ways) == 1
            else " ".join(f"{name}: {text}" for name, text in ways.items())
        )
        for what, ways in found.items()
    ]


def _noted() -> set[str]:
    """The steps that a person has taken note of. Whatever is lost here is only said again."""
    try:
        found = files.read_state(paths.resolve().state / _FILE, default=[])
    except HarnessError, OSError:
        return set()
    return (
        {x for x in found if isinstance(x, str)} if isinstance(found, list) else set()
    )


def note(look: Look, target: str) -> list[str]:
    """Take the line about a version away. Nothing about the version changes."""
    open_news = _news(look)
    instance, _, name = target.partition("/")
    model = version_key(name)
    found = [n for n in open_news if (n.key[0], n.model) == (instance, model)]
    if not found:
        raise HarnessError("version_news_none")
    path = paths.resolve().state / _FILE
    if not files.may_write(path):
        raise HarnessError("line_versions_readonly")
    # Those that nobody would say any more are left out, so the file does not grow.
    recorded = {step["id"]: step["at"] for step in look.record.steps}
    oldest = line_versions.now().timestamp() - _DAYS * 86400
    kept = {x for x in _noted() if recorded.get(x, 0) > oldest}
    ids = [news.step["id"] for news in found]
    files.atomic_write(path, json.dumps(sorted({*kept, *ids})).encode())
    return ids
