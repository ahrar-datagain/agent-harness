"""What a look found out in the last seven days, and nobody has answered yet.

Nothing is sent. A line is there until a person says something about that model line, or takes
it away with `noted`. It says what was found, and what holds now. Whether a version had been in
use nobody can know from what is stored, so no line says that.
"""

from collections.abc import Collection, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import NamedTuple

from harness_core import line_versions, version_trials
from harness_core.catalog import is_newer, newest_of
from harness_core.errors import HarnessError
from harness_core.line_versions import Fact, Key, Line, Record
from harness_core.version_trials import WEEK, Look, mark


class _News(NamedTuple):
    key: Key
    line: Line
    model: str
    fact: Fact
    passed: bool

    @property
    def mark(self) -> str:
        return mark(self.key, self.model, self.fact.why, self.fact.at)


def _news(look: Look) -> Iterator[_News]:
    today = line_versions.now().timestamp()
    for key, line in look.lines():
        listed = look.snapshot.listed(*key)
        now, why = line.answer(listed)
        words = [word.at for word in line.words]
        # What was said by a clock that was ahead silences nothing.
        young = {
            m: (v, max(at for at in (today - WEEK, v.noted, *words) if at <= today))
            for m, v in line.versions.items()
            if m not in line.left
        }
        for m, (v, after) in young.items():
            # One that failed and is used all the same is said for as long as that lasts.
            if v.failed and v.failed.at > after and m != now:
                yield _News(key, line, m, v.failed, False)
        passed = {m: v.passed for m, (v, _) in young.items() if not v.failed}
        # Of all that passed only the outcome counts. Beside what a person chose it waits.
        beside = why == "chosen" and line.choice and line.choice.word == "use"
        names = line.names(listed)
        new = (m for m, fact in passed.items() if fact and m in names)
        best = newest_of(m for m in new if now and is_newer(m, now)) if beside else now
        fact = passed.get(best or "")
        if best and fact and fact.why == "trial" and fact.at > young[best][1]:
            yield _News(key, line, best, fact, True)


def _said(news: _News, look: Look) -> str:
    """What was found and why, what holds now, and what a person can do."""
    key, line, model, fact, passed = news
    listed = look.snapshot.listed(*key)
    now, why = line.answer(listed)
    day = f"{datetime.fromtimestamp(fact.at, UTC):%d %B}".lstrip("0")
    use = look.command(key, "use", model)
    if passed:
        what = f"Model version that passed its trial on {day}: {key[0]}/{model}."
        release = look.command(key, "release", "")
        ways = [("To go back", look.command(key, "back", model))]
        if model != now:
            ways = [("To use it", use), ("To let the rule decide", release)]
    else:
        what = f"Model version that failed on {day}: {key[0]}/{model}, because {version_trials.why_failed(fact)}."
        ways = [
            ("To use it all the same", use),
            ("To try it once more", look.command(key, "allow", model)),
        ]
    chose = line.choice.by if line.choice else ""
    known = {
        "chosen": f", because the {chose} chose it",
        "untried": ", which has not passed a trial here",
        "failed": ", which failed too",
    }
    used = f"In use now: {now}{known.get(why, '')}." if now else "None is used now."
    if line_versions.may_write():
        ways.append(("To take this line away", f"harness roster noted {news.mark}"))
    return f"{what} {used} Tell your user. {version_trials.offer(ways)}".strip()


def found(look: Look) -> dict[str, str]:
    """Each finding by what it says of which version: two machines that find the same have the same name for it."""
    return {f"{'passed' if one.passed else 'failed'}.{one.key[0]}/{one.model}": _said(one, look) for one in _news(look)}  # fmt: skip


def lines(look: Look) -> list[str]:
    """One line for each finding. Taking it away is a command like the others."""
    return [*found(look).values()]


def note(look: Look, marks: Collection[str]) -> list[str]:
    """Take these lines away. Nothing about the versions changes. What lasts comes back after
    a week."""
    found: list[str] = []

    def change(record: Record) -> Record:
        look.record = record
        shown = [(news.key, news.model, news.mark) for news in _news(look)]
        for key, line in look.lines():
            if (this := version_trials.lasting(key, line, look)) and this.mark:
                shown.append((key, this.model, this.mark))
        noted = {of[:2]: of[2] for of in shown if of[2] in marks}
        if not noted:
            raise HarnessError("version_news_none")
        found.extend(noted.values())
        now, lines = line_versions.now().timestamp(), dict(record.lines)
        for key, model in noted:
            versions = dict(lines[key].versions)
            versions[model] = replace(versions[model], noted=now)
            lines[key] = Line(versions, lines[key].words)
        return replace(record, lines=lines)

    line_versions.write(change)
    return found
