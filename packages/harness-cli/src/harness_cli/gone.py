"""What somebody hears who types a command that is gone: one sentence, with the command that does its job now."""

from collections.abc import Iterator, Sequence
from typing import Final

# By the words of the command. `harness land check` is no landing: it is the check that is still there.
_GONE: Final[dict[tuple[str, ...], str]] = {
    ("ux",): "`harness ux` is gone: walk the page as the `walkthrough` skill says, and put the walk on Colophon with "
    "`harness ui publish FOLDER`.",
    ("land",): "`harness land` is gone: check the change with `harness land-check PATHS`, bring it onto the line with "
    "`git merge --ff-only`, and close its item with `harness work done ITEM --sha COMMIT`.",
    ("work", "land"): "`harness work land` is gone: `harness work done ITEM --sha COMMIT` closes an item by the commit "
    "that has landed.",
    ("work", "handoff"): "`harness work handoff` is gone: whoever leads in another thread's place runs `harness desk "
    "take-over THREAD` there once, and a helper gets what it needs with its next piece by itself.",
    ("hooks", "team"): "`harness hooks team` is gone: who else changes the same place comes by itself, and "
    "`harness radar` shows it when asked.",
    ("hooks", "ticket"): "`harness hooks ticket` is gone: `harness work` acts on a ticket and says itself what is "
    "missing.",
    ("ui", "capture"): "`harness ui capture` is gone: take the pictures in the browser of your walk and hand them in "
    "with `harness ui attach --route ROUTE --image PNG`.",
    ("ui", "walkthrough"): "`harness ui walkthrough` is gone: walk the page as the `walkthrough` skill says, and put "
    "the walk on Colophon with `harness ui publish FOLDER`.",
    ("ui", "record-walkthrough"): "`harness ui record-walkthrough` is gone: the reader's verdict on a change goes in "
    "with `harness consult --record-verdict`.",
    ("older", "give"): "`harness older give` is gone: whoever works on a ticket has its faults. Start one agent for the ticket, "
    "and `harness older KEY` shows its lines.",
    ("older", "back"): "`harness older back` is gone: tell your lead that you don't take them. If they belong elsewhere: "
    "`harness older group ID --to KEY`.",
    ("older", "mender"): "`harness older mender` is gone: whoever works on a ticket has its faults.",
    ("older", "ticket"): "`harness older ticket` is gone: `harness older group ID --to KEY` puts a fault into a ticket.",
    ("ui", "specs"): "`harness ui specs` is gone: `harness ui routes --specs` names the design pages of what a change "
    "touches.",
}  # fmt: skip
FIRST: Final = frozenset(words[0] for words in _GONE)
# The options that can stand before the second word and take the next one with them.
_TAKES: Final = frozenset({"--workspace", "--repo", "--project"})


def _words(argv: Sequence[str]) -> Iterator[str]:
    rest = iter(argv)
    for word in rest:
        if word in _TAKES:
            next(rest, None)
        elif not word.startswith("-"):
            yield word


def said(argv: Sequence[str]) -> str:
    """Empty for a command that is there. It holds with `--help` too: nobody has to learn a command that is gone."""
    words = tuple(_words(argv))[:2]
    return _GONE.get(words[:1]) or _GONE.get(words, "")
