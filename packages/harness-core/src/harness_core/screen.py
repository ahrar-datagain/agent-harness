import os
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, LiteralString, cast

HIDDEN: Final = "(a name that can hold a secret)"
MOST: Final = 1000

_CODE: Final = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b[\]PX^_]|[\x9d\x90\x98\x9e\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?|\x1b[ -/]*[0-~]"
)
_LONG_GAP: Final = re.compile(r"[^\S\n]{2,}")
_QUOTES: Final = str.maketrans('`"', "''")


def _spelled(one: str) -> str:
    code = ord(one)
    if 0xDC80 <= code <= 0xDCFF:
        return f"\\x{code - 0xDC00:02x}"
    if one in '`"' or one == " ":
        return f"\\x{code:02x}"
    return one.encode("unicode_escape", "surrogatepass").decode("ascii")


def _half(one: str) -> bool:
    return "\ud800" <= one <= "\udfff"


def _whole(text: str) -> str:
    if text.isascii():
        return text
    return "".join(_spelled(c) if _half(c) else c for c in text)


def _bare(text: str) -> str:
    text = _CODE.sub("", text)
    if text.isprintable():
        return text
    return "".join(c for c in text if c.isprintable() or c.isspace())


def _clean(text: str) -> str:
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
    said = _clean(text)
    for seen in (_bare(said), _LONG_GAP.sub(" ", _bare(said))):
        if seen != said and (safe := _clean(seen)) != seen:
            return _without_secrets(safe)
    return said


def line(text: object, most: int = 300) -> str:
    return _line("" if text is None else str(text), most)


@lru_cache(1 << 14)
def _line(text: str, most: int) -> str:
    said = _without_secrets(text)
    signs = (
        c for c in _CODE.sub("", said) if c.isprintable() or c.isspace() or _half(c)
    )
    flat = " ".join("".join(" " if c.isspace() else c for c in signs).split())
    if flat != said:
        said = _without_secrets(flat)
    said = "".join(c for c in _whole(said) if c.isprintable()).translate(_QUOTES)
    return said if len(said) <= most else said[: most - 1] + "…"


def rows(text: str) -> list[str]:
    plain = _CODE.sub("", text).expandtabs().strip("\r\n")
    return ["".join(filter(str.isprintable, one)).rstrip() for one in plain.splitlines()]  # fmt: skip


def _secret(text: str) -> bool:
    from harness_core import copies_allowed

    bare = _bare(text)
    return any(map(copies_allowed.in_words, {text, bare, " ".join(bare.split())}))


def name(text: str | bytes | Path) -> str:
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


def command(words: LiteralString, *given: Given | Sequence[Given]) -> str:
    own = words.split("{}")
    if len(own) != len(given) + 1:
        raise TypeError(f"{len(own) - 1} places for {len(given)} values")
    said = own[0]
    options = " -- " not in said
    for after, one in zip(own[1:], given, strict=True):
        some = [one] if isinstance(one, (str, bytes, Path, int)) else one
        texts = [os.fsdecode(w) if isinstance(w, bytes) else str(w) for w in some]
        begins = not said or said.endswith(" ")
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
