import re
import sys
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from difflib import SequenceMatcher
from html import escape
from itertools import zip_longest
from pathlib import Path
from string import Template
from textwrap import wrap

from harness_core import board, leak, ticket_back, ways_go, wish_to_live, words
from harness_core.neighbours import Row

STYLE = Path(__file__).with_name("project_page")
_PAGE = Template((STYLE / "change.html").read_text())
_DIGIT = re.compile(r"(?<![\w.])[+-]?\d+(?:\.\d+)?(?!\w)")
_EMPTY = "Nobody has shown what is different."
type Pair = tuple[str, str]


def date(at: float, form: str = "%-d %B, %H:%M") -> str:
    return datetime.fromtimestamp(at, words.zone()).strftime(form)


def _duration(seconds: float) -> str:
    n, unit = (round(seconds / 3600), "hour") if seconds >= 3600 else (round(seconds / 60), "minute")
    return f"{n} {unit}{'s' if n != 1 else ''}" if n else "less than a minute"


def _timeline(ticket: Row, version: str) -> str:
    start = ticket["wish"]["at"]
    parts = ticket["parts"]
    end = next((i for i, p in enumerate(parts) if p["version"] == version), None)
    if not start or end is None or start >= parts[end]["live"]:
        return ""
    part, at = parts[end], parts[end]["live"]
    times = [p["live"] for p in parts[:end] if start <= p["live"] < at]
    title = f"{_duration(at - start)} from the wish to this part."
    if times:
        title += f" The first was live after {_duration(times[0] - start)}. This is part {end + 1}."
    scale = 100 / (at - start)
    line = key = ""
    for a, b, what in (
        (part["handed"], part["began"], "for somebody to check it"),
        (part["ready"], at, "to go live"),
    ):
        if a and b and start <= a < b <= at and (b - a >= 3600 or (b - a) * scale >= 2):
            line += f'<div class="wait" style="left:{(a - start) * scale:.3f}%;width:{(b - a) * scale:.3f}%"></div>'
            key += f'<p class="key"><i aria-hidden="true"></i><span>This part waited {_duration(b - a)} {what}.</span></p>'
    line += '<div class="axis"></div><div class="word" style="left:0"></div>'
    line += "".join(f'<div class="at{" first" if i == 0 else ""}" style="left:{(t - start) * scale:.3f}%"></div>' for i, t in enumerate(times))
    label = ", ".join(map(date, [*times, at]))
    return f"""<section class="time"><h2>{title}</h2>
<div class="line" role="img" aria-label="Parts went live on {label}">{line}<div class="at this" style="left:100%"></div></div>
<div class="marks"><span>Asked for<em>{date(start)}</em></span><span>This part is live<em>{date(at)}</em></span></div>{key}</section>"""


def _ways(rows: Row, tip: str) -> str:
    if not rows:
        return ""
    same = sum(row["state"] == ways_go.SAME for row in rows.values())
    descriptions = {
        "own": "This way shows this change.",
        "other": "This way shows another change in the same version.",
        "new": "This way is new, so there was nothing to compare it with.",
        "unknown": "This difference isn’t explained yet.",
    }
    items, counts = "", Counter[str]()
    for name, row in rows.items():
        text = ""
        if row["state"] != ways_go.SAME:
            by = row.get("by", set())
            kind = "new" if row["state"] == ways_go.NEW else "own" if tip in by else "other" if by and "" not in by and not row.get("left_out") else "unknown"
            text = f" <strong>{descriptions[kind]}</strong>"
            counts[kind] += 1
        items += f"<li>{escape(row.get('about') or name)}{text}</li>"
    reasons = {
        "own": "because of this change",
        "other": "because of " + ("another change" if counts["other"] == 1 else "other changes") + " in the same version",
        "new": ("is" if counts["new"] == 1 else "are") + " new with no earlier result to compare",
        "unknown": ("is" if counts["unknown"] == 1 else "are") + " not explained yet",
    }
    n = len(rows) - same
    other = "the other one" if n == 1 else f"the other {n}"
    verb = "differs" if n == 1 else "differ"
    why = ""
    if n and counts["new"] == n:
        why = f"<p>{other.capitalize()} {'is' if n == 1 else 'are'} new, so there was nothing to compare {'it' if n == 1 else 'them'} with.</p>"
    elif n and counts["unknown"] == n:
        why = f"<p>{other.capitalize()} {verb}, and that isn’t explained yet.</p>"
    elif n:
        reasons_here = [f"{counts[k]} {v}" for k, v in reasons.items() if counts[k]]
        text = " " + reasons[next(iter(counts))] if len(counts) == 1 else ": " + ", ".join(reasons_here)
        why = f"<p>{other.capitalize()} {verb}{text}.</p>"
    return f'<section class="ways"><h2>{same} of {len(rows)} main ways came out as before</h2>{why}<details><summary>What the {len(rows)} ways do</summary><ul>{items}</ul></details></section>'


def _number(value: str, side: str) -> str:
    count = int(value) if value.isdecimal() and len(value) <= 2 else 0
    dots = '<div class="dots" aria-hidden="true">' + "<i></i>" * count + "</div>" if 0 < count <= 20 else ""
    return f'<td><div class="n {side}{" zero" if value == "0" else ""}"><b>{escape(value)}</b>{dots}</div></td>'


def _numbers(a: str, b: str) -> str:
    if _DIGIT.split(a) != _DIGIT.split(b):
        return ""
    rows = ""
    fields = re.split(r", +| {2,}| *[|] *", a.strip())
    if len(fields) > 1 and all(len(_DIGIT.findall(x)) == 1 for x in fields):
        return "".join(_numbers(x, y) for x, y in zip(fields, re.split(r", +| {2,}| *[|] *", b.strip()), strict=True) if x != y)
    for old, new in zip(_DIGIT.finditer(a), _DIGIT.finditer(b), strict=True):
        if old[0] != new[0]:
            label = (a[: old.start()] + a[old.end() :]).strip(" :=")
            if rows:
                return ""
            rows += f'<tr><th scope="row">{escape(" ".join(label.split()))}</th>{_number(old[0], "was")}{_number(new[0], "now")}</tr>'
    return rows


def _texts(before: str, now: str, own: list[Pair]) -> str:
    if before and now:
        a, b = ([] if x == board.NOTHING else x.splitlines() for x in (before, now))
        blocks, heading = "", ""
        for how, i, j, k, end in SequenceMatcher(None, a, b).get_opcodes():
            if how == "equal":
                heading = a[i] if not i or j < len(a) and end < len(b) and _numbers(a[j], b[end]) else ""
            else:
                blocks += _block(heading, zip_longest(a[i:j], b[k:end], fillvalue=""))
                heading = ""
        if blocks:
            return blocks
    if own:
        return _block("", own)
    return f"<h2>{escape(now if not before and now else _EMPTY)}</h2>"


def _terminal(line: str) -> str:
    line = re.sub(
        r"\b(?:at [0-9a-f]{7,64}|(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,64})\b",
        "",
        line.strip(),
    )
    return escape(re.sub(r"\s{2,}", ", ", line.strip()))


def _words(label: str, a: str, b: str) -> str:
    return f'<tr class="words"><th scope="row">{_terminal(label)}</th><td>{_terminal(a)}</td><td>{_terminal(b)}</td></tr>'


def _table(rows: str) -> str:
    return f'<table><thead><tr><td></td><th scope="col">Before</th><th scope="col">Now</th></tr></thead><tbody>{rows}</tbody></table>'


def _block(heading: str, pairs: Iterable[Pair]) -> str:
    rows = ""
    left, right = list[str](), list[str]()
    for old, new in pairs:
        label, colon, a = old.partition(":")
        other, _, b = new.partition(":")
        if row := _numbers(old, new):
            rows += row
        elif colon and label.strip() == other.strip() and a and b:
            rows += _words(label, a, b)
        else:
            if old.strip():
                left.append(_terminal(old))
            if new.strip():
                right.append(_terminal(new))
    head = f"<h2>{_terminal(heading)}</h2>" if heading else ""
    if rows:
        head += _table(rows)
    if left or right:

        def column(lines: list[str]) -> str:
            return "".join(f"<p>{line}</p>" for line in lines)

        old_list, new_list = column(left) or "New", column(right) or "Gone"
        head += f'<div class="lines"><h3>Before</h3><h3>Now</h3><div>{old_list}</div><div>{new_list}</div></div>'
    return f"<div>{head}</div>"


def _screen(shots: Row) -> str:
    figures = ""
    for kind, caption in (("before", "Before"), ("fold", "Now")):
        images = shots[kind]
        sources = "".join(
            f'<source media="(max-width:{min(max(480, width), following - 1)}px)" srcset="{src}">'
            for (width, src), (following, _) in zip(images, images[1:], strict=False)
        )
        mark = ""
        if kind == "fold" and "focus" in shots:
            y, h, small_y, small_h = shots["focus"]
            mark = f'<span class="new" style="--top:{y}%;--height:{h}%;--small-top:{small_y}%;--small-height:{small_h}%"></span>'
        figures += f'<figure class="{"now" if kind == "fold" else ""}"><figcaption>{caption}</figcaption><div class="frame"><picture>{sources}<img src="{images[-1][1]}" alt="{escape(shots["route"])} {caption.lower()}"></picture>{mark}</div></figure>'
    note = '<p class="note">Cut to the part that changed.</p>' if shots.get("cut") else ""
    return f'<section class="shots-section"><h2>{escape(shots["route"])}</h2><div class="shots">{figures}</div>{note}</section>'


def mask(names: re.Pattern[str], aliases: dict[str, str], value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        return aliases.setdefault(match[0].casefold(), "machine " + chr(65 + len(aliases)))

    return names.sub(replace, value)


def omitted(row: Row, why: str) -> None:
    if why not in row.get("omitted", ""):
        row["omitted"] = (row.get("omitted", "") + " " + why).strip()
        print(f"{row['tip'][:12]}: {why}", file=sys.stderr)


def _flowchart(source: str) -> str:
    flow = re.fullmatch(r'flowchart TD\n  given\["([\w ,.-]+)"\] --> answer\["([\w ,.-]+)"\]', source)
    if not flow:
        return ""
    top = 1
    body = ""
    for n, label in enumerate(flow.groups()):
        if n:
            body += f'<path d="M130 {top}v22m-5 -5 5 5 5 -5" stroke="currentColor" fill="none" stroke-width="1.5"/>'
            top += 23
        lines = [line for part in label.split(", ") for line in wrap(part, width=27)]
        height = 18 * len(lines) + 16
        fill = "var(--primary-soft)" if n else "var(--surface)"
        body += f'<rect x="1" y="{top}" width="258" height="{height}" rx="4" fill="{fill}" stroke="var(--border-strong)"/>'
        for i, line in enumerate(lines):
            body += f'<text x="130" y="{top + 22 + i * 18}" fill="currentColor">{escape(line)}</text>'
        top += height
    alt = escape(f"{flow[1]}. {flow[2]}.")
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 260 {top + 1}" style="display:block;width:100%;max-width:20rem" font-size="14" text-anchor="middle" role="img" aria-label="{alt}" data-mermaid="{escape(source)}">{body}</svg>'


def _models(row: Row, rules: leak.Ruleset, names: re.Pattern[str]) -> str:
    result = ""
    for model in row.get("models", ()):
        text = "\n".join(model)
        if names.search(text) or leak.scan_text(rules, text).hits:
            row["private_model"] = True
            continue
        before, now = (_flowchart(f'flowchart TD\n  given["{model.given}"] --> answer["{answer}"]') for answer in (model.before, model.now))
        if before and now:
            result += f"""<section class="shots-section" data-model>
<h2>{escape(model.question)}</h2>
<p class="note">{escape(model.promise)}</p>
<div class="shots" style="grid-template-columns:repeat(auto-fit,minmax(min(100%,18rem),1fr))">
<figure><figcaption>Before</figcaption>{before}</figure>
<figure class="now"><figcaption>Now</figcaption>{now}</figure></div>
<p class="note">Both diagrams show what the model predicts.</p></section>"""
    return result


def draw(row: Row, rules: leak.Ruleset, names: re.Pattern[str]) -> str:
    aliases: dict[str, str] = {}

    def clean(value: str, part: str = "comparison") -> str:
        value = mask(names, aliases, value)
        if value and leak.scan_text(rules, value).hits:
            omitted(row, f"Private text in the {part} was left out.")
            return ""
        return value.replace("'", "’")

    title = clean(row["shown"].people, "title").strip()
    if not title.endswith("..."):
        title = title.removesuffix(".")
    if board.unnoticed(title):
        return ""
    wish = back = time = key = ""
    if ticket := row["ticket"]:
        asked = ticket["wish"]
        quote = clean(asked["words"], "owner’s request") if asked["from"] == wish_to_live.WORDS else ""
        name = clean(ticket["name"], "ticket title")
        key = ticket["ticket"]
        if not re.match(r"Known faults that nobody has sorted yet, part \d+", name, re.I):
            if quote or name:
                caption = f"<figcaption>Asked for on {date(asked['at'])}</figcaption>" if asked["at"] else ""
                text = f"“{quote}”" if quote else name
                wish = f'<figure class="wish"><blockquote>{escape(text)}</blockquote>{caption}</figure>'
            time = _timeline(ticket, row["version"])
        back = f'<p class="back">Not what you meant? <a href="{ticket_back.address(key)}">Write it in {key}</a>, and whoever works on it reads it.</p>'
    shown = row["shown"]
    rows = getattr(shown, "rows", ())
    before, now = clean(shown.before), clean(shown.now)
    long = max(len(shown.before.splitlines()), len(shown.now.splitlines())) > 4
    if long and ((shown.before and not before) or (shown.now and not now)):
        row["hide_text"] = True
    comparison = f"<h2>{_EMPTY}</h2>"
    if row.get("shots"):
        example = "".join(_screen(shots) for shots in row["shots"])
    else:
        if rows:
            body = ""
            for label, old, new in rows[:4]:
                label, old, new = map(clean, (label, old, new))
                if label and old and new:
                    if old.isdecimal() and new.isdecimal():
                        body += f'<tr><th scope="row">{escape(label)}</th>{_number(old, "was")}{_number(new, "now")}</tr>'
                    else:
                        body += _words(label, old, new)
            if body:
                comparison = _table(body)
        elif not long:
            if (before or not shown.before) and (now or not shown.now):
                own = [(clean(x), clean(y)) for x, y in row["own"][:4] if clean(x + "\n" + y)]
                comparison = _texts(before, now, own)
        else:
            comparison = "<h2>There’s no short comparison for this change.</h2>"
            if ticket and not row.get("hide_text"):
                comparison += f'<p class="note">See the full comparison in <a href="{ticket_back.address(key)}">{key}</a>.</p>'
        example = "<section>" + comparison + "</section>"
    if models := _models(row, rules, names):
        if example == f"<section><h2>{_EMPTY}</h2></section>":
            example = ""
        example += models
    more = (
        _ways(
            {
                clean(k, "main way"): dict(
                    v,
                    about=clean(v.get("about", ""), "main way"),
                    state=clean(v["state"], "main way"),
                )
                for k, v in row["ways"].items()
            },
            row["tip"],
        )
        + time
    )
    where = row["where"]
    return _PAGE.substitute(
        title=escape(title),
        where=escape(where),
        when=date(row["at"]),
        wish=wish,
        example=example,
        more=f'<div class="pair">{more}</div>' if more else "",
        back=back,
    )
