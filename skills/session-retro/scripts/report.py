"""Create a self-contained HTML retrospective from anonymous notes on stdin."""

import argparse
import json
import os
import re
import sys
from collections import Counter
from html import escape
from pathlib import Path
from typing import cast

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


def summarize(
    value: object, charts: dict[str, dict[str, int]]
) -> tuple[int | None, dict[str, int]]:
    if not isinstance(value, list):
        data = fields(value, "total outcomes")
        total = count(data["total"]) if "total" in data else None
        ratings = counts(data["outcomes"]) if "outcomes" in data else {}
        if "outcomes" in data and ratings.keys() != OUTCOMES.keys():
            raise ValueError("provide all five outcome counts or omit outcomes")
        if total is None and not ratings:
            raise ValueError("missing session coverage")
        if total is not None and sum(ratings.values()) > total:
            raise ValueError("more ratings than sessions")
        return total, ratings

    seen: set[str] = set()
    outcomes: Counter[str] = Counter()
    goals: Counter[str] = Counter()
    friction: Counter[str] = Counter()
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
        tags = dict.fromkeys(text(v) for v in items(row.get("friction", [])))
        friction.update(tags.keys())
    for name, group in (("Goals by session", goals), ("Friction by session", friction)):
        if group:
            if name in charts:
                raise ValueError("duplicate chart")
            charts[name] = dict(group.most_common())
    return len(seen), dict(outcomes)


def chart(name: str, values: dict[str, int]) -> str:
    if not values:
        raise ValueError("a chart needs at least one count")
    largest = max(1, max(values.values()))
    bars = "".join(
        f'<div class="bar"><dt>{escape(label)}</dt>'
        f'<dd><span aria-hidden="true"><i style="width:{n / largest:.3%}"></i></span>'
        f"<b>{n:,}</b></dd></div>"
        for label, n in values.items()
    )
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


def render(raw: str) -> str:
    doc = fields(
        json.loads(raw, object_pairs_hook=unique),
        "scope summary sessions stats charts keep actions limits",
    )
    scope = escape(text(doc.get("scope")))
    summary = escape(text(doc.get("summary")))
    stats = counts(doc.get("stats", {}))
    charts = {k: counts(v) for k, v in labels(doc.get("charts", {})).items()}
    total, ratings = summarize(doc.get("sessions"), charts)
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
