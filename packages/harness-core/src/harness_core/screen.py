"""Text from outside: the one place where it is made fit for a line that people and agents read, for a command that
somebody pastes, and for `--json`.

Somebody else chooses the name of a branch, a file or a machine, the title of a commit or a thread, and all that another
machine answers. In it can be a line that looks like one of ours, a colour code that hides or paints something, half a
character on which printing fails, a password, or words that a shell runs. Whoever prints such a text takes one of these
four. None of them raises, whatever it gets.

The rules for secrets take a moment to load, so only the first text loads them: hooks import this module as well.

`line` is for words, and changes what doesn't fit into a line. `name` is for what somebody has to find again, so nothing
of it gets lost. `command` gives nothing at all rather than a command that does something else.
"""

import os
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, LiteralString, cast

HIDDEN: Final = "(a name that can hold a secret)"
MOST: Final = 1000
"""No name that Git or a file system takes is longer than a few hundred characters. Another machine can send any."""

# A colour, a move of the cursor, a title of the window, a link or a message to the terminal: with all that belongs to it.
_CODE: Final = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b[\]PX^_]|[\x9d\x90\x98\x9e\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?|\x1b[ -/]*[0-~]"
)
_LONG_GAP: Final = re.compile(r"[^\S\n]{2,}")
# These end the quotes that stand around a text of ours.
_QUOTES: Final = str.maketrans('`"', "''")


def _spelled(one: str) -> str:
    """A sign that nobody sees, or on which printing fails, as somebody would type it. Python keeps a byte that is no
    UTF-8 as half a character."""
    code = ord(one)
    if 0xDC80 <= code <= 0xDCFF:
        return f"\\x{code - 0xDC00:02x}"
    if one in '`"' or one == " ":
        return f"\\x{code:02x}"
    return one.encode("unicode_escape", "surrogatepass").decode("ascii")


def _half(one: str) -> bool:
    return "\ud800" <= one <= "\udfff"


def _whole(text: str) -> str:
    """Without half characters. What is left can be printed and written everywhere."""
    if text.isascii():
        return text
    return "".join(_spelled(c) if _half(c) else c for c in text)


def _bare(text: str) -> str:
    """A text without the signs that nobody sees. They leave no gap."""
    text = _CODE.sub("", text)
    if text.isprintable():
        return text
    return "".join(c for c in text if c.isprintable() or c.isspace())


def _clean(text: str) -> str:
    """Each secret replaced that is one as it stands there, also behind a `_`, which joins the words of a name."""
    from harness_core import copies_allowed, credential_text
    from harness_core.history_known import Redactor

    said = Redactor()(text)
    sure = (
        [one for one in copies_allowed.in_words(said) if one.sure]
        if "_" in said
        else []
    )
    return credential_text.without(said, credential_text.joined(sure))


def _without_secrets(text: str) -> str:
    """Each secret replaced. A sign that nobody sees can cut one in two, and whoever copies it from the screen has it whole
    again. A long gap can hide which word a password belongs to. Only then the text is given without them.

    A line end stays one: without it, the number of a commit below its label looks like a password."""
    said = _clean(text)
    for seen in (_bare(said), _LONG_GAP.sub(" ", _bare(said))):
        if seen != said and (safe := _clean(seen)) != seen:
            return _without_secrets(safe)
    return said


def line(text: object, most: int = 300) -> str:
    """Words of somebody else for a line of ours: a title, a state, what another machine has said. Nothing in them can end
    the line or the quotes around them. A secret is replaced first, and only then the rest is cut."""
    return _line("" if text is None else str(text), most)


@lru_cache(1 << 14)
def _line(text: str, most: int) -> str:
    """The same titles come again at each look."""
    said = _without_secrets(text)
    # Without codes and signs that nobody sees, and with one gap at a time. Then a secret can be there that was none before.
    signs = (
        c for c in _CODE.sub("", said) if c.isprintable() or c.isspace() or _half(c)
    )
    flat = " ".join("".join(" " if c.isspace() else c for c in signs).split())
    if flat != said:
        said = _without_secrets(flat)
    # Half characters go last. Spelled out, one ends in a letter, and a secret beside it would look like a longer word.
    said = "".join(c for c in _whole(said) if c.isprintable()).translate(_QUOTES)
    return said if len(said) <= most else said[: most - 1] + "…"


def rows(text: str) -> list[str]:
    """What a program has printed, row by row and with its gaps, without the codes and signs that nobody sees. A secret stays in it."""
    plain = _CODE.sub("", text).expandtabs().strip("\r\n")
    return ["".join(filter(str.isprintable, one)).rstrip() for one in plain.splitlines()]  # fmt: skip


def _secret(text: str) -> bool:
    from harness_core import copies_allowed

    # In a name nobody writes about passwords, so also what only looks like one counts.
    bare = _bare(text)
    return any(map(copies_allowed.in_words, {text, bare, " ".join(bare.split())}))


def name(text: str | bytes | Path) -> str:
    """The name of a branch, a file, a folder or a machine, for a line of ours. It stays as it is, and what nobody would see
    in it is spelled out: two names that differ never look the same because of that."""
    text = os.fsdecode(text)
    if _secret(text):
        return HIDDEN
    plain = text.isprintable() and not {*text} & {"`", '"'} and text == text.strip()
    if not plain:
        inner = text.strip(" ")
        before = len(text) - len(text.lstrip(" "))
        ends = "\\x20" * before, "\\x20" * (len(text) - len(inner) - before)
        words = (c if c.isprintable() and c not in '`"' else _spelled(c) for c in inner)
        text = "".join((ends[0], *words, ends[1]))
    return text if len(text) <= MOST else text[: MOST - 1] + "…"


type Given = str | bytes | Path | int
"""What goes into a command. Several words can come as a sequence, each a word of its own."""


def command(words: LiteralString, *given: Given | Sequence[Given]) -> str:
    """A command that somebody can paste as it stands: `command("git -C {} show {}:{}", repo, ref, path)`.

    Its own words are written in the program. Everything else goes through a `{}` and is quoted there. Empty if no quoting
    makes it safe: there is something in it that nobody sees, a secret, a backtick, which would end the quotes around the
    command, a word that would be taken for an option, or no word at all. Whoever gets nothing says it without a command."""
    own = words.split("{}")
    if len(own) != len(given) + 1:
        raise TypeError(f"{len(own) - 1} places for {len(given)} values")
    said = own[0]
    # Only our own words can say that no option comes any more. A folder can be called `a -- b`.
    options = " -- " not in said
    for after, one in zip(own[1:], given, strict=True):
        some = [one] if isinstance(one, (str, bytes, Path, int)) else one
        texts = [os.fsdecode(w) if isinstance(w, bytes) else str(w) for w in some]
        begins = not said or said.endswith(" ")
        # Words of their own need a gap on both sides, and without any the command would be another one.
        if len(texts) != 1 and not (texts and begins and after[:1] in ("", " ")):
            return ""
        for n, text in enumerate(texts):
            option = text.startswith("-") and (n or begins) and options
            if option or not text.isprintable() or "`" in text or _secret(text):
                return ""
        said += shlex.join(texts) + after
        options = options and " -- " not in after
    return said


def data(value: Any) -> Any:
    """The same value for `--json`: without a secret, and without half characters, which no other program reads. All else
    stays exact. `json.dumps` writes a line break and a colour code so that a terminal does nothing with them."""
    if isinstance(value, str):
        return _whole(_without_secrets(value))
    if isinstance(value, Mapping):
        row = cast(Mapping[Any, Any], value)
        return {data(key): data(one) for key, one in row.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [data(one) for one in cast(Iterable[Any], value)]
    return data(str(value)) if isinstance(value, Path) else value


def few(shown: Sequence[str]) -> str:
    more = f" and {len(shown) - 5} more" if len(shown) > 5 else ""
    return ", ".join(shown[:5]) + more


def named(names: Sequence[str]) -> str:
    return few([repr(name) for name in names])
