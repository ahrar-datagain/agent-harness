"""Every text of ours that goes into a conversation: its name, what should go differently because of it, and what shows that it did.

`improve` counts them by these names, and leaves one at a time out for half of the threads. Only a text that `shows` something in the
next steps can be tried, and none that says why it is `never` left out. A text without a line here is counted under the part that says
it, and never tried. So a new one that nobody has named costs words, and nothing else can happen to it.

A name stands for one wording. Whoever writes a text anew gives it a new name: then it is tried anew."""

import re
from collections.abc import Iterator
from functools import cache
from typing import Final, NamedTuple

GRAVE: Final = "it guards against something rare and grave: "
WORDS: Final = "somebody has written it, or waits for it: "


class Text(NamedTuple):
    part: str
    """Of the listener (`listener_work.PARTS`)."""
    begins: str
    """How its first line begins. Empty for all else that this part says."""
    what_for: str
    """What goes differently because of it."""
    shows: str = ""
    """What stands in the calls of the next ten steps if that is so."""
    less: bool = False
    """It should be there less often, not more."""
    whole: bool = False
    """The lines after its first one belong to it, up to the next one with a name."""
    never: str = ""


_CHECKS: Final = (
    r"\bruff (?:check|format)|pyright|pyrefly|\bmypy\b|\btsc\b|typecheck|eslint|oxlint|biome (?:check|lint)|prettier|clippy|go vet"
    r"|verify-changed"
)

SEARCH: Final = r"^(?:Grep|Glob) |(?:\\n|[\s;&|(`'\"])(?:rg|grep|git grep|ag|fd|find) "

TEXTS: Final[dict[str, Text]] = {
    "clock": Text("clock", "", "Nobody asks the machine how late it is", r"(?:^|[\s;&|(`'\"])date(?: |$|;|\)|\")", less=True),
    "checks: clean": Text("checks", r"Clean: |Nothing new found", "Nobody starts by hand the checks that ran by themselves", _CHECKS, less=True),
    "checks: a fault": Text("checks", "", "It is repaired while whoever has written it is still there", never=WORDS + "the result of a check"),
    "messages": Text("waiting", "", "What others write is read between two steps", never=WORDS + "a message"),
    "what came back": Text("notices", "", "What was handed out goes on in the same step", never=WORDS + "a result"),
    "message kept": Text("kept", "", "Nobody believes that a message has arrived which hasn't", never=WORDS + "a message"),
    "message queued": Text("sent", "", "Nobody asks after a message that waits, or sends it again", r"t3_queue|t3_thread_read", less=True),
    "reader": Text("reader", "", "The agent goes on where it would have stopped too early", never=WORDS + "it stands in for the person's answer"),
    "left running": Text("leftovers", "", "Nobody waits for a program that was stopped", never=WORDS + "a program that was stopped"),
    "same file": Text("same file", "", "Two don't write over each other", never=GRAVE + "somebody's unsaved work"),
    "instruction size": Text("rules", r"`.*` has [\d,]+ (lines|bytes), over the limit", "Writers shorten instructions before a provider loses the end", never=WORDS + "the result of a check"),
    "written by a program": Text("rules", "", "A change goes where it stays", never=GRAVE + "a change that is lost with the next writing"),
    "migrations": Text("migrations", "", "Two don't take the same number", r"alembic|harness migration|/versions/|/migrations?/"),
    "captains": Text("captains", "", "The project lead sends the owner's wish to the captain who handles it", never=WORDS + "the addresses for reaching the captains"),
    "picture": Text("picture", "", "Whoever works in the code finds the place without searching all of it", SEARCH, less=True, never="`harness numbers` holds the days before against those after"),
    "named in the message": Text("where", "Named in this message", "Whoever is asked about a file or a name goes straight to it", SEARCH, less=True, whole=True, never="few messages name a place, and what it says is no guess"),
    "where to begin": Text("where", "", "Whoever gets a wish finds the place for it without searching half of the project", SEARCH, less=True),
    "same place": Text("others", "Same place, another thread", "The two talk about it before Git has a clash", r"t3_thread_(?:send|read)", whole=True),
    "others": Text("others", "", "Who works beside whom is known"),
    "slow with much data": Text("scale", "", "What becomes slow with much data is seen while it is written"),
    "what a command cost": Text("commands", "", "Heavy commands run where there is room", r"harness (?:run|handed)\b|\bssh "),
    "time for a summary": Text("compact", "", "A long conversation is summed up after a finished piece"),
    "where a ticket belongs": Text("tickets", "", "One ticket for one subject", r"harness work add"),
    "rules for leads": Text("leads", "", "Whoever starts others does it as the person wants it"),
    "lessons": Text("lessons", "", "What was learned once isn't learned again"),
    "start: where you are": Text("begins", "Harness brief", "Nobody works in the wrong folder or on the wrong branch", r"\bgit\b[^\n]{0,60}\b(?:status|branch|log)\b", less=True),
    "start: ask first": Text("begins", "Known here: ", "Notes and what was said are asked before the person is", r"harness (?:memory|history)\b"),
    "start: the owner's words": Text("begins", "What the owner has said: ", "A question for what is open gets the whole list", r"harness desk (?:open|words|note)"),
    "start: how it is tested": Text("begins", r"[^\n]* (?:is|are) (?:tested|checked|built) (?:with `|as [^\n]+ says)|Nothing here says how this project", "Whoever changes something tests it as this project is tested, and looks for nothing", r"\b(?:test|tests|rspec|vet|check|lint)\b"),
    "start: the year": Text("begins", "In a web search", "Searches find what is new", r"(?:earch|brave)[^\n]*\b20\d\d\b"),
    "start: not settled": Text("begins", "Not settled yet", "Two that change the same place still talk about it", r"t3_thread_(?:send|read)|harness radar"),
    "start: your own files": Text("begins", r"Uncommitted in|Committed by|Edits recorded|No uncommitted files|Missing here: your|Checkout unknown", "After a summary nobody searches for their own work", whole=True),
    "start: who you are": Text("begins", r"You are \"|Thread |Lead: ", "Messages go to the right thread", never="nothing else says it to them: who they are, and who leads them"),
    "start: a warning": Text("begins", "", "What can hurt this agent's work now is known", never=GRAVE + "lost commits, a full disk, somebody's unsaved files"),
}  # fmt: skip
"""By name. What can be `never` left out says why."""


@cache
def _of(part: str) -> tuple[str, tuple[tuple[re.Pattern[str], str], ...]]:
    """The name for all that a part says, and those that begin in their own way."""
    own = [(name, one) for name, one in TEXTS.items() if one.part == part]
    rest = next((name for name, one in own if not one.begins), part)
    return rest, tuple((re.compile(one.begins), name) for name, one in own if one.begins)  # fmt: skip


def named(part: str, text: str) -> Iterator[tuple[str, str]]:
    """What a part says, in pieces with a name. A line that begins like none of ours never goes along with one that does, unless that
    one takes `whole` what follows it: what warns somebody may stand right below a line that is being tried."""
    rest, own = _of(part)
    if not own:
        yield rest, text
        return
    name, lines = "", list[str]()
    for line in text.split("\n"):
        new = next((of for begins, of in own if begins.match(line)), "")
        goes_on = not line.strip() or (name in TEXTS and TEXTS[name].whole)
        new = new or (goes_on and name) or rest
        if new != name and lines:
            yield name, "\n".join(lines)
            lines = []
        name = new
        lines.append(line)
    yield name or rest, "\n".join(lines)


def can_be_tried(name: str) -> bool:
    return bool((one := TEXTS.get(name)) and one.shows and not one.never)
