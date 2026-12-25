"""The board as a part of a page that people read.

A project can have a page of its own, a folder with `index.html`. The board then takes the place between two marks, and nothing
else of that page is touched. Without one the board is a small page by itself.

All words here are for people who have never seen a commit."""

import html
import posixpath
import re
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import board
from harness_core.board import Board, Piece, Settings
from harness_core.desk import No

BEGIN: Final = "<!-- harness board -->"
END: Final = "<!-- /harness board -->"
OLD_S: Final = 3 * 3600
"""A page that is older than this says so itself, in red. Quiet times don't count."""
_MOST: Final = 8 << 20
NEWEST: Final = 6
"""So many of the pieces that are out stand there at once. The others are folded up below them."""

# What a piece is called at each step, what that means, and the colour of its mark.
WORDS: Final[dict[str, tuple[str, str, str]]] = {
    board.OUT: ("Out", "On the machines, in the last 24 hours.", "done"),
    board.GREEN: ("Goes out next", "", "wait"),
    board.RED: ("Held up by the full check", "A test was red in its version. That need not be this piece's fault.", "hold"),
    board.CHECK: ("In the full check", "Every test runs on the version that would go out.", "work"),
    board.READ: ("Read, waits for the full check", "", "wait"),
    board.BACK: ("Came back from its reader", "The writer repairs what the reader has found.", "hold"),
    board.BEING_READ: ("Being read", "Somebody else tries to break it.", "work"),
    board.WAITS: ("Finished, waits for a reader", "", "wait"),
    board.RESTS: ("Nobody is on it right now", "Its writer has stopped, and it isn't finished.", "hold"),
    board.BUILT: ("Being built", "", "work"),
}  # fmt: skip
# Five steps for the line at the top, and what is held up in one of them.
_STEPS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("Out", (board.OUT,)),
    ("Goes out next", (board.GREEN,)),
    ("At the full check", (board.RED, board.CHECK, board.READ)),
    ("With a reader", (board.BACK, board.BEING_READ, board.WAITS)),
    ("Being built", (board.RESTS, board.BUILT)),
)
_HELD: Final = {
    board.RED: "{} held up",
    board.BACK: "{} came back",
    board.RESTS: "{} without anybody",
}

# Every colour is one of the page around it if that has one of this name.
_STYLE: Final = """
.hb { --hb-ink: var(--ink, light-dark(#161a22, #eceff5)); --hb-soft: var(--soft, light-dark(#5a6271, #a5adbc)); --hb-line: var(--line, light-dark(#d5dae4, #39404d)); --hb-card: var(--card, light-dark(#f4f6fa, #20242c)); --hb-blue: var(--blue, light-dark(#2354d1, #7ba0ff)); --hb-green: var(--green, light-dark(#0f7f56, #46c795)); --hb-amber: var(--amber, light-dark(#a85f00, #eda94a)); --hb-red: var(--red, light-dark(#bd2f2a, #f3827b)); --hb-red-wash: var(--red-wash, light-dark(#fcebea, #45201f)); }
.hb-when { color: var(--hb-soft); }
.hb-when.hb-old { color: var(--hb-red); background: var(--hb-red-wash); padding: 10px 14px; border-radius: 8px; width: fit-content; }
.hb-way { list-style: none; margin: 20px 0 32px; padding: 0; display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); }
.hb-way li { border-top: 3px solid var(--hb-line); padding: 10px 14px 0 0; line-height: 1.35; }
.hb-way li.hb-some { border-color: var(--hb-blue); }
.hb-way b { display: block; font-size: 21px; font-weight: 660; font-variant-numeric: tabular-nums; }
.hb-way li:not(.hb-some) { color: var(--hb-soft); }
.hb-way a { color: inherit; text-decoration: none; }
.hb-way a:hover { text-decoration: underline; text-underline-offset: 3px; }
.hb-way a:focus-visible { outline: 3px solid var(--hb-blue); outline-offset: 3px; border-radius: 4px; }
.hb-step { scroll-margin-top: 64px; }
.hb-way span { display: block; font-size: 15px; font-weight: 580; }
.hb-step { display: grid; grid-template-columns: 250px minmax(0, 1fr); gap: 4px 36px; padding: 18px 0 20px; border-top: 1px solid var(--hb-line); }
.hb-step h3 { margin: 0; display: flex; gap: 10px; align-items: baseline; font-size: 17px; line-height: 1.4; font-weight: 650; }
.hb-step h3 svg { flex: none; width: 12px; height: 12px; align-self: flex-start; margin-top: 6px; }
.hb-step .hb-means { margin: 4px 0 0 22px; font-size: 15px; line-height: 1.45; color: var(--hb-soft); }
.hb-step ul { list-style: none; margin: 0; padding: 0; display: grid; gap: 16px; align-content: start; }
.hb-step li { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 2px 24px; align-items: baseline; }
.hb-step li b { font-weight: 640; overflow-wrap: anywhere; }
.hb-step li p { margin: 0; grid-column: 1; max-width: 68ch; overflow-wrap: anywhere; }
.hb-step li span { color: var(--hb-soft); font-size: 15px; font-variant-numeric: tabular-nums; text-align: right; }
.hb-step summary { cursor: pointer; width: fit-content; margin-top: 12px; padding: 8px 0; color: var(--hb-blue); font-weight: 580; }
.hb-step summary:hover { text-decoration: underline; text-underline-offset: 3px; }
.hb-step summary:focus-visible { outline: 3px solid var(--hb-blue); outline-offset: 3px; border-radius: 4px; }
.hb-step details ul { margin-top: 12px; }
.hb-more { color: var(--hb-soft); margin: 0 0 8px; max-width: none; }
.hb-step + .hb-more { padding-top: 18px; border-top: 1px solid var(--hb-line); }
.hb-work { color: var(--hb-blue); } .hb-wait { color: var(--hb-soft); } .hb-hold { color: var(--hb-amber); } .hb-done { color: var(--hb-green); }
@media (max-width: 860px) {
  .hb-way { grid-template-columns: minmax(0, 1fr); margin-bottom: 24px; }
  .hb-way li { border-top-width: 1px; padding: 0; }
  .hb-way li a, .hb-way li:not(.hb-some) { display: flex; gap: 12px; align-items: baseline; padding: 9px 0; }
  .hb-way li.hb-some { border-color: var(--hb-line); }
  .hb-way b { min-width: 2ch; font-size: 17px; }
  .hb-way span { margin-left: auto; }
  .hb-step { grid-template-columns: minmax(0, 1fr); gap: 12px; }
  .hb-step li { grid-template-columns: minmax(0, 1fr); }
  .hb-step li span { text-align: left; grid-row: 3; }
}
"""

# Four marks that differ without colour too: half full, empty, a bar, full.
_MARKS: Final = {
    "work": '<circle cx="6" cy="6" r="5" fill="none" stroke="currentColor" stroke-width="2"/><path d="M6 1a5 5 0 0 1 0 10z" fill="currentColor"/>',
    "wait": '<circle cx="6" cy="6" r="5" fill="none" stroke="currentColor" stroke-width="2"/>',
    "hold": '<path d="M2.5 1h2.6v10H2.5zM6.9 1h2.6v10H6.9z" fill="currentColor"/>',
    "done": '<circle cx="6" cy="6" r="6" fill="currentColor"/>',
}

# The page tells by itself how old it is, and brings a newer board into its place without moving what somebody reads.
_SCRIPT: Final = """
(() => {
  const box = () => document.getElementById("harness-board");
  const hours = ms => { const h = Math.floor(ms / 36e5); return h < 48 ? `${h} hours` : `${Math.floor(h / 24)} days`; };
  function age() {
    const b = box(), made = Date.parse(b.dataset.made), now = Date.now(), line = b.querySelector(".hb-when");
    const quiet = JSON.parse(b.dataset.quiet);
    const missed = quiet.reduce((sum, [from, to]) => sum + Math.max(0, Math.min(now, to) - Math.max(made, from)), 0);
    const is = quiet.find(([from, to]) => from <= now && now < to), late = now - made - missed > +b.dataset.old;
    line.classList.toggle("hb-old", late && !is);
    const more = line.querySelector(".hb-late");
    const says = is ? ` Quiet until ${is[2]}: nothing new comes before that.`
      : late ? ` This is ${hours(now - made)} old. Something holds up the news, so it may no longer be true.` : "";
    if (more.textContent !== says) more.textContent = says;
  }
  async function renew() {
    if (document.hidden) return;
    try {
      const got = await fetch(location.pathname, { cache: "no-store", redirect: "error" });
      const next = got.ok && new DOMParser().parseFromString(await got.text(), "text/html").getElementById("harness-board");
      if (next && Date.parse(next.dataset.made) > Date.parse(box().dataset.made)) {
        // Whoever has unfolded something keeps it so.
        next.querySelectorAll("details").forEach((one, n) => { one.open = !!box().querySelectorAll("details")[n]?.open; });
        // The section itself stays, because the page around it may watch where it is.
        for (const { name, value } of next.attributes) box().setAttribute(name, value);
        box().replaceChildren(...next.childNodes);
      }
    } catch { /* No connection, or signed out: the board says by itself how old it is. */ }
    age();
  }
  age(); setInterval(age, 60e3); setInterval(renew, 5 * 60e3); document.addEventListener("visibilitychange", renew);
})();
"""

_ALONE: Final = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>TITLE</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ margin: 0; color: light-dark(#161a22, #eceff5); background: light-dark(#ffffff, #171a20); font: 16px/1.55 ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }}
main {{ max-width: 1120px; margin: 0 auto; padding: 0 24px 80px; }}
h1 {{ font-size: 32px; line-height: 1.15; font-weight: 680; letter-spacing: -0.018em; margin: 44px 0 12px; text-wrap: balance; }}
#harness-board h2 {{ position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }}
@media (max-width: 860px) {{ main {{ padding: 0 16px 64px; }} h1 {{ font-size: 27px; }} }}
</style>
</head>
<body>
<main>
<h1>TITLE</h1>
{BEGIN}{END}
</main>
</body>
</html>
"""


def _text(said: str) -> str:
    return html.escape(said, quote=True)


class _Clock(NamedTuple):
    """Times as people write them, all in the zone of the settings."""

    chosen: Settings
    at: float

    def __call__(self, when: float) -> str:
        then = datetime.fromtimestamp(when, self.chosen.zone)
        # Without a moment of its own a page is compared with another one, and then the day always stands there.
        today = self.at and datetime.fromtimestamp(self.at, self.chosen.zone).date()
        said = f"{then:%H:%M}" if then.date() == today else f"{then.day} {then:%b %H:%M}"  # fmt: skip
        return f'<time datetime="{then.isoformat(timespec="minutes")}">{said}</time>'


def moment(chosen: Settings, when: float) -> str:
    """A time for a line at a shell."""
    then = datetime.fromtimestamp(when, chosen.zone)
    return f"{then.day} {then:%b %H:%M %Z}"


def _more(one: Piece, held: float, clock: _Clock) -> str:
    """What stands beside a piece: since when, and what people can do with it. Never what a version is called: that says
    nothing to them."""
    when = clock(one.since) if one.since else ""
    if one.state == board.OUT:
        return when
    if one.state == board.GREEN:
        passed = f"{one.tests:,} tests passed, " if one.tests else ""
        return f"{passed}goes out {f'after {clock(held)}' if held else 'soon'}"
    if one.state in (board.BUILT, board.RESTS):
        return f"last word {when}"
    said = [f"round {one.round}"] if one.round else []
    if one.found:
        said.append(f"{one.found} finding{'s' if one.found > 1 else ''}")
    return ", ".join([*said, *([f"since {when}"] if when else [])])


def _list(rows: list[str]) -> str:
    return "\n".join(["<ul>", *rows, "</ul>"]) if rows else ""


def _step(state: str, its: list[Piece], held: float, clock: _Clock) -> str:
    name, means, mark = WORDS[state]
    notes = [_more(one, held, clock) for one in its]
    if state == board.GREEN and len({*notes}) == 1:
        # All of them go out together. Then it is said once.
        means, notes = f"{notes[0][:1].upper()}{notes[0][1:]}.", [""] * len(its)
    rows = [
        f"<li><b>{_text(one.name)}</b><span>{note}</span>{f'<p>{_text(one.says)}</p>' if one.says else ''}</li>"
        for one, note in zip(its, notes, strict=True)
    ]  # fmt: skip
    first = NEWEST if state == board.OUT else len(rows)
    more = _list(rows[first:])
    if more:
        # What comes next is to be seen without a long way down. This works without a script.
        more = f"\n<details><summary>{len(rows) - first} more in the last 24 hours</summary>\n{more}</details>"  # fmt: skip
    means = f'<p class="hb-means">{means}</p>' if means else ""
    sign = f'<svg class="hb-{mark}" viewBox="0 0 12 12" aria-hidden="true">{_MARKS[mark]}</svg>'  # fmt: skip
    return f'<div class="hb-step" id="hb-{state}"><div><h3>{sign}{name}</h3>{means}</div>\n<div>{_list(rows[:first])}{more}</div></div>'


def _left(found: Board, clock: _Clock) -> str:
    """What isn't shown, in numbers."""
    said: list[str] = []
    if names := found.working:
        said.append(f"Also at work, without a word yet on how far: {_text(', '.join(names))}.")  # fmt: skip
    if n := found.more:
        said.append(f"{n} more piece{'s that nobody has' if n > 1 else ' that nobody has'} described in plain words yet.")  # fmt: skip
    if n := found.earlier:
        said.append(f"{n} more {'have' if n > 1 else 'has'} gone out in the days before.")  # fmt: skip
    if found.unheard:
        said.append(f"One of the machines was last heard at {clock(found.unheard)}. What has moved there since isn't here yet.")  # fmt: skip
    return "\n".join(f'<p class="hb-more">{one}</p>' for one in said)


def _step_of_way(name: str, states: tuple[str, ...], counts: dict[str, int]) -> str:
    """How many pieces are at this step, and what is held up there."""
    n = sum(counts[state] for state in states)
    held = "".join(
        f'<span class="hb-hold">{_HELD[state].format(counts[state])}</span>'
        for state in states
        if state in _HELD and counts[state]
    )
    if not n:
        return f"<li><b>0</b>{name}</li>"
    first = next(state for state in states if counts[state])
    return f'<li class="hb-some"><a href="#hb-{first}"><b>{n}</b>{name}{held}</a></li>'


def draw(chosen: Settings, found: Board) -> str:
    """The board, to be put between the two marks."""
    clock = _Clock(chosen, found.at)
    made = datetime.fromtimestamp(found.at, chosen.zone)
    counts = {state: 0 for state in board.WAY}
    for one in found.pieces:
        counts[one.state] += 1
    way = "".join(_step_of_way(name, states, counts) for name, states in _STEPS)
    steps = [
        _step(state, [*its], found.held, clock)
        for state, its in groupby(found.pieces, key=lambda one: one.state)
    ]
    if not steps:
        steps = ['<p class="hb-more">Nothing is being worked on right now that somebody has described.</p>']  # fmt: skip
    # The moment stands in the zone of the settings, and so does the end of a quiet time. A browser may be anywhere.
    quiet = ",".join(
        f'[{begin * 1000:.0f},{end * 1000:.0f},"{ends.day} {ends:%b %H:%M}"]'
        for begin, end, _ in found.quiet
        for ends in [datetime.fromtimestamp(end, chosen.zone)]
    )
    when = f'As of <time datetime="{made.isoformat(timespec="seconds")}">{made.day} {made:%b %H:%M %Z}</time>. It renews itself when something has moved, every ten minutes at most.<span class="hb-late"></span>'  # fmt: skip
    return "\n".join(
        [
            BEGIN,
            f'<section class="hb" id="harness-board" aria-label="{_text(chosen.title)}" data-made="{made.isoformat(timespec="seconds")}" data-old="{OLD_S * 1000}" data-quiet="{_text(f"[{quiet}]")}">',
            f"<style>{_STYLE}</style>",
            f"<h2>{_text(chosen.title)}</h2>",
            f'<p class="hb-when" aria-live="polite">{when}</p>',
            f'<ul class="hb-way" aria-label="How many pieces are where">{way}</ul>',
            *steps,
            _left(found, clock),
            "</section>",
            f"<script>{_SCRIPT}</script>",
            END,
        ]
    )


_NAMED: Final = re.compile(r"""\b(?:src|href)\s*=\s*["']([^"'#?]+)""", re.I)


def _beside(folder: Path, page: str) -> dict[str, bytes]:
    """The files that the page names in its own folder. Nothing else that lies there goes out."""
    found: dict[str, bytes] = {}
    for name in dict.fromkeys(_NAMED.findall(page)):
        if re.match(r"[a-z][a-z0-9+.-]*:|/|\$\{", name, re.I):
            continue
        # Colophon lists it under its plain name, whatever way there the page writes.
        name = posixpath.normpath(html.unescape(name))
        at = folder / name
        inside = at.resolve().is_relative_to(folder.resolve())
        if not inside or at.is_symlink() or not at.is_file():
            raise No("board_page_wrong", f"The page names {name}, and that is no file in {folder}.")  # fmt: skip
        found[name] = at.read_bytes()
    return found


def files(chosen: Settings, found: Board) -> dict[str, bytes]:
    """All that goes out, by name: the page with the board in it, and what it needs beside it."""
    page, beside = _ALONE.replace("TITLE", _text(chosen.title)), dict[str, bytes]()
    if chosen.page:
        try:
            page = (chosen.page / "index.html").read_bytes().decode()
        except (OSError, ValueError) as exc:
            raise No("board_page_wrong", f"{chosen.page}/index.html can't be read ({type(exc).__name__}).") from None  # fmt: skip
    if (page.count(BEGIN), page.count(END)) != (1, 1) or page.index(BEGIN) > page.index(END):  # fmt: skip
        raise No("board_page_wrong", f"The page needs a place for the board: {BEGIN} and right after it {END}, each once.")  # fmt: skip
    before, after = page[: page.index(BEGIN)], page[page.index(END) + len(END) :]
    if chosen.page:
        beside = _beside(chosen.page, before + after)
    sent = {**beside, "index.html": f"{before}{draw(chosen, found)}{after}".encode()}
    if sum(map(len, sent.values())) > _MOST:
        raise No("board_page_wrong", f"The page and what it names are larger than {_MOST >> 20} MB.")  # fmt: skip
    return sent
