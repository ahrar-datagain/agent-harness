"""Create a self-contained HTML retrospective from anonymous notes on stdin."""

import argparse
import json
import os
import re
import sys
from collections import Counter
from fractions import Fraction
from html import escape
from pathlib import Path
from typing import NamedTuple, cast

OUTCOMES = {
    "fully": "Fully met",
    "mostly": "Mostly met",
    "partial": "Partly met",
    "missed": "Missed",
    "unclear": "Unclear",
}


def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def fields(value: object, allowed: str = "") -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    obj = cast(dict[str, object], value)
    if allowed and obj.keys() - set(allowed.split()):
        raise ValueError(f"expected only these fields: {allowed}")
    return obj


def items(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return cast(list[object], value)


def text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a nonempty string")
    return value.strip()


def count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("counts must be nonnegative integers")
    return value


def counts(value: object) -> dict[str, int]:
    return {k: count(v) for k, v in labels(value).items()}


def labels(value: object) -> dict[str, object]:
    return unique([(text(k), v) for k, v in fields(value).items()])


class Coverage(NamedTuple):
    total: int | None
    ratings: dict[str, int]
    assessed: int
    affected: dict[str, int]
    per_session: bool

    def rate(self, issue: str) -> Fraction | None:
        if not self.assessed or (not self.per_session and issue not in self.affected):
            return None
        return Fraction(self.affected.get(issue, 0), self.assessed)


def summarize(value: object, charts: dict[str, dict[str, int]]) -> Coverage:
    if not isinstance(value, list):
        data = fields(value, "total outcomes friction")
        total = count(data["total"]) if "total" in data else None
        ratings = counts(data["outcomes"]) if "outcomes" in data else {}
        if "outcomes" in data and ratings.keys() != OUTCOMES.keys():
            raise ValueError("provide all five outcome counts or omit outcomes")
        if total is None and not ratings:
            raise ValueError("missing session coverage")
        if total is not None and sum(ratings.values()) > total:
            raise ValueError("more ratings than sessions")
        measured = fields(data.get("friction", {}), "assessed counts")
        assessed = count(measured.get("assessed")) if "friction" in data else 0
        affected = counts(measured.get("counts")) if "friction" in data else {}
        if (total is not None and assessed > total) or any(
            n > assessed for n in affected.values()
        ):
            raise ValueError("friction exceeds session coverage")
        if affected:
            if "Friction by session" in charts:
                raise ValueError("duplicate chart")
            charts["Friction by session"] = affected
        return Coverage(total, ratings, assessed, affected, False)

    seen: set[str] = set()
    outcomes: Counter[str] = Counter()
    goals: Counter[str] = Counter()
    friction: Counter[str] = Counter()
    assessed = 0
    for entry in cast(list[object], value):
        row = fields(entry, "id goal outcome friction")
        label = text(row.get("id"))
        if not re.fullmatch(r"S[1-9][0-9]*", label) or label in seen:
            raise ValueError("use distinct session labels S1, S2 and so on")
        seen.add(label)
        if "goal" in row:
            goals[text(row["goal"])] += 1
        if "outcome" in row:
            outcome = text(row["outcome"])
            if outcome not in OUTCOMES:
                raise ValueError("unknown outcome")
            outcomes[outcome] += 1
        if "friction" in row:
            assessed += 1
            tags = dict.fromkeys(text(v) for v in items(row["friction"]))
            friction.update(tags.keys())
    for name, group in (("Goals by session", goals), ("Friction by session", friction)):
        if group:
            if name in charts:
                raise ValueError("duplicate chart")
            charts[name] = dict(group.most_common())
    return Coverage(len(seen), dict(outcomes), assessed, dict(friction), True)


def bar(label: str, proportion: float, value: str) -> str:
    return (
        f'<div class="bar"><dt>{escape(label)}</dt>'
        f'<dd><span aria-hidden="true"><i style="width:{proportion:.3%}"></i></span>'
        f"<b>{escape(value)}</b></dd></div>"
    )


def chart(name: str, values: dict[str, int]) -> str:
    if not values:
        raise ValueError("a chart needs at least one count")
    largest = max(1, max(values.values()))
    bars = "".join(bar(label, n / largest, f"{n:,}") for label, n in values.items())
    return f'<section class="chart"><h3>{escape(name)}</h3><dl>{bars}</dl></section>'


def points(title: str, entries: object) -> str:
    bullets = "".join(f"<li>{escape(text(v))}</li>" for v in items(entries))
    return f"<section><h2>{title}</h2><ul>{bullets}</ul></section>" if bullets else ""


def action(entry: object) -> str:
    data = fields(entry, "finding change check prompt")
    heading = escape(text(data.get("change")))
    finding = escape(text(data.get("finding")))
    check = escape(text(data.get("check")))
    prompt = ""
    if "prompt" in data:
        prompt = (
            "<details><summary>Prompt for next time</summary>"
            f"<blockquote>{escape(text(data['prompt']))}</blockquote></details>"
        )
    return (
        f"<article><h3>{heading}</h3><p>{finding}</p>"
        f'<p class="check"><strong>How to tell</strong> {check}</p>{prompt}</article>'
    )


REPORT_FIELDS = "scope summary sessions stats charts keep actions limits comparison"


def comparison(value: object, current: Coverage) -> tuple[str, set[str]]:
    config = fields(value, "earlier comparable basis track")
    prior = fields(config.get("earlier"), REPORT_FIELDS)
    earlier = summarize(prior.get("sessions"), {})
    comparable = config.get("comparable")
    tracked = items(config.get("track"))
    if type(comparable) is not bool or not tracked:
        raise ValueError("comparison needs a comparability decision and tracked issues")
    seen: set[tuple[str, str]] = set()
    results: list[str] = []
    for item in tracked:
        row = fields(item, "skill issue use_verified")
        skill, issue = text(row.get("skill")), text(row.get("issue"))
        verified = row.get("use_verified")
        if type(verified) is not bool or (skill, issue) in seen:
            raise ValueError("give each skill and issue pair one use verification")
        seen.add((skill, issue))
        rates = [sample.rate(issue) for sample in (earlier, current)]
        counts = [
            f"{sample.affected.get(issue, 0):,} of {sample.assessed:,}"
            if rate is not None
            else "unknown"
            for sample, rate in zip((earlier, current), rates)
        ]
        before, after = rates
        if not comparable:
            conclusion = "Different conditions. Change withheld."
        elif before is None or after is None:
            conclusion = "Missing assessment. Change withheld."
        elif not verified:
            conclusion = "Skill use unverified. Change withheld."
        elif after == before:
            conclusion = "Same rate."
        else:
            delta = abs(after - before) * 100
            magnitude = (
                f"{float(delta):.1f}" if delta >= Fraction(1, 10) else "less than 0.1"
            )
            direction = "Lower" if after < before else "Higher"
            conclusion = f"{direction} by {magnitude} percentage points."
        if comparable and verified and before is not None and after is not None:
            earlier_bar = bar(
                f"Earlier · {counts[0]}", float(before), f"{float(before):.1%}"
            )
            later_bar = bar(f"Now · {counts[1]}", float(after), f"{float(after):.1%}")
            evidence = f"<dl>{earlier_bar}{later_bar}</dl>"
        else:
            evidence = f"<p>Earlier {counts[0]}, now {counts[1]} assessed sessions.</p>"
        results.append(
            f'<article class="chart"><h3>{escape(issue)} ({escape(skill)})</h3>'
            f"{evidence}<p>{conclusion}</p></article>"
        )
    panel = (
        "<section><h2>Changes since the last review</h2>"
        f"<p>Earlier review covered {escape(text(prior.get('scope')))}</p>"
        f"<p>{escape(text(config.get('basis')))}</p>"
        f"{''.join(results)}"
        '<p class="caption">Shares use assessed sessions. Observed changes alone cannot establish what caused them.</p></section>'
    )
    return panel, {issue for _, issue in seen}


def render(raw: str) -> str:
    doc = fields(
        json.loads(raw, object_pairs_hook=unique),
        REPORT_FIELDS,
    )
    scope = escape(text(doc.get("scope")))
    summary = escape(text(doc.get("summary")))
    stats = counts(doc.get("stats", {}))
    charts = {k: counts(v) for k, v in labels(doc.get("charts", {})).items()}
    coverage = summarize(doc.get("sessions"), charts)
    total, ratings = coverage.total, coverage.ratings
    rated = sum(ratings.values())
    metrics: dict[str, str] = {}
    if total is not None and not ratings:
        metrics["Sessions"] = f"{total:,}"
    if ratings:
        metrics["Rated sessions"] = f"{rated:,}" + (
            f" of {total:,}" if total is not None else ""
        )
        if rated:
            met = ratings.get("fully", 0) + ratings.get("mostly", 0)
            metrics["Fully or mostly met"] = f"{met:,} of {rated:,} rated"
            title = "Outcomes by session"
            if title in charts:
                raise ValueError("duplicate chart")
            charts = {
                title: {label: ratings.get(key, 0) for key, label in OUTCOMES.items()},
                **charts,
            }
    if stats.keys() & {"Sessions", "Rated sessions", "Fully or mostly met"}:
        raise ValueError("duplicate metric")
    metrics.update({k: f"{v:,}" for k, v in stats.items()})
    tiles = "".join(
        f"<div><dt>{escape(label)}</dt><dd>{value}</dd></div>"
        for label, value in metrics.items()
    )
    sections = [
        f"<header><h1>{summary}</h1><p>{scope}</p></header>",
        f'<dl class="stats">{tiles}</dl>',
    ]
    if "comparison" in doc:
        panel, tracked = comparison(doc["comparison"], coverage)
        sections.append(panel)
        if coverage.affected:
            rest = {k: n for k, n in coverage.affected.items() if k not in tracked}
            if rest:
                charts["Friction by session"] = rest
            else:
                charts.pop("Friction by session")
    if charts:
        plots = "".join(chart(k, v) for k, v in charts.items())
        sections.append(
            "<section><h2>What the counts show</h2>"
            '<p class="caption">Bars are relative to the largest count in each chart.</p>'
            f'<div class="charts">{plots}</div></section>'
        )
    sections.append(points("What to keep", doc.get("keep", [])))
    actions = items(doc.get("actions", []))
    if actions:
        cards = "".join(action(entry) for entry in actions)
        sections.append(f"<section><h2>What to try next</h2>{cards}</section>")
    sections.append(points("Limits of this review", doc.get("limits", [])))
    style = (Path(__file__).resolve().parents[1] / "assets" / "report.css").read_text(
        encoding="utf-8"
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Session Retro</title>"
        f"<style>{style}</style></head><body><main>{''.join(sections)}</main></body></html>"
    )


def write(target: Path, raw: str) -> None:
    if target.suffix.lower() != ".html":
        raise ValueError("choose a new .html file")
    page = render(raw).encode("utf-8")
    with open(
        target, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)
    ) as stream:
        stream.write(page)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    try:
        write(parser.parse_args().output, sys.stdin.buffer.read().decode("utf-8"))
    except FileExistsError:
        parser.error("output already exists, choose another name")
    except OSError:
        parser.error("cannot read the style sheet or write the report")
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        parser.error(
            f"expected a UTF-8 JSON report on standard input ({type(error).__name__})"
        )
    except ValueError as exc:
        parser.error(str(exc))
