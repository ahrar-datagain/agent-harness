"""Run a command that was given a secret, and take the secret out of what it prints.

A command can print a value by accident: with a flag that shows every request, in an error, or because somebody looks
whether it has arrived. What it prints is read here first, and every spelling of the value that this module knows is
replaced by a note, also where it comes in two halves.

This stops accidents and nobody who wants the value: a command can write it to a file, or turn it round. A spelling that
is not in `spellings` passes too.
"""

import base64
import html
import json
import os
import re
import select
import subprocess
import sys
import threading
import time
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from itertools import product
from typing import IO, Final
from urllib.parse import quote

from harness_core.credential_text import note
from harness_core.errors import HarnessError
from harness_core.processes import finish_group
from harness_core.stopping import Stopping

__all__ = ["NOTE", "Mask", "clean", "run", "spellings"]

NOTE: Final = note("vault value").encode()
_LINE: Final = 12
"""A key has many lines, and each of them says a part of it. A shorter line can be an ordinary word."""
_CHUNK: Final = 1 << 16
_LONG: Final = 16
"""So long a spelling is at least before it is also looked for across the ends of lines. `base64` breaks its lines, and so do
mails and narrow windows."""
_GAP: Final = re.compile(rb"\r?\n[ \t]*|\r\Z")
_PAUSE_S: Final = 0.3
"""So long the end of a line waits for the next one, if both together could be the value. Whoever reads the lines of a
program that has nothing more to say must not wait for ever."""
_BEAT: Final = 0.1


def _base64(value: bytes) -> Iterable[bytes]:
    """How it looks inside a longer text in base64, as in `user:password`. That depends on how many bytes stand before it,
    and its first and last sign also hold a part of the neighbours, so they are left out."""
    for before in range(3):
        whole = base64.b64encode(bytes(before) + value)
        first = (before * 8 + 5) // 6
        last = (before + len(value)) * 8 // 6
        inner = whole[first:last]
        if len(inner) >= 4:
            yield inner
            yield inner.replace(b"+", b"-").replace(b"/", b"_")


_SAFE: Final = (
    "",
    "/",
    "!~*'()",
    ";/?:@&=+$,#!~*'()",
    "!#$%&'()*+,/:;=?@[]~",
    "*",
    "()*~",
)
"""What programs leave as it is in an address: strict ones, Python, JavaScript's encodeURIComponent and encodeURI, requests,
and a form."""
_IN_HTML: Final = tuple(
    product(("'", "&#39;", "&#039;", "&#x27;", "&apos;"), ('"', "&#34;", "&quot;"))
)
_TAGS: Final = {"&": "\\u0026", "<": "\\u003c", ">": "\\u003e"}


def _written(one: str) -> Iterable[str]:
    """The ways in which programs write down a text inside of something else."""
    yield one
    json_ = {json.dumps(one)[1:-1], json.dumps(one, ensure_ascii=False)[1:-1]}
    json_ |= {text.replace("/", "\\/") for text in json_}
    json_ |= {text.translate(str.maketrans(_TAGS)) for text in json_}
    yield from json_
    yield from (json.dumps(text)[1:-1] for text in json_)
    plain = html.escape(one, quote=False)
    for single, double in _IN_HTML:
        yield plain.replace('"', double).replace("'", single)
    for safe in _SAFE:
        percent = quote(one, safe=safe)
        for text in {percent, percent.replace("%20", "+")}:
            for way in (text, text.replace("~", "%7E"), quote(text, safe="")):
                yield way
                yield re.sub(r"%[0-9A-F]{2}", lambda hit: hit[0].lower(), way)
    # Python, YAML and SQL, and three ways of a shell.
    yield from (repr(one)[1:-1], repr(one.encode())[2:-1], one.replace("'", "''"))
    yield from (one.replace("'", "'\\''"), one.replace("'", "'\"'\"'"))
    yield re.sub(r"[^\w@%+=:,./-]", r"\\\g<0>", one)


def spellings(value: str) -> set[bytes]:
    """Every form in which a value is looked for. None of a value that is only blanks."""
    found: set[bytes] = set()
    lines = [line for line in value.splitlines() if len(line.strip()) >= _LINE]
    for one in {value, value.strip(), *(line.strip() for line in lines)}:
        if not one.strip():
            continue
        found |= {text.encode() for text in _written(one)} | {*_base64(one.encode())}
        found |= {one.encode().hex().encode(), one.encode().hex().upper().encode()}
    return found


def clean(text: str, values: Iterable[str]) -> str:
    """A whole text without the values, for what a site or a service answers: it can say back what it was given."""
    mask = Mask(values)
    return (mask.feed(text.encode(errors="replace")) + mask.end()).decode()


class _Joined:
    """A text without its line ends, for whatever was broken into lines of one width, and the way back to the text."""

    def __init__(self, text: bytes) -> None:
        parts: list[bytes] = []
        self._gaps: list[tuple[int, int]] = [(0, 0)]
        end = out = 0
        for gap in _GAP.finditer(text):
            parts.append(text[end : gap.start()])
            out, end = out + len(parts[-1]), gap.end()
            self._gaps.append((out, end - out))
        self.text = b"".join([*parts, text[end:]])

    def back(self, at: int) -> int:
        """Where the sign with this number stood."""
        return at + self._gaps[bisect_right(self._gaps, (at, 1 << 62)) - 1][1]


class Mask:
    """Takes the values out of one stream, piece by piece. It holds back only what can still become one of them."""

    def __init__(self, values: Iterable[str]) -> None:
        self._words = {word for value in values for word in spellings(value)}
        joined = (_GAP.sub(b"", word) for word in self._words)
        self._long = {word for word in joined if len(word) >= _LONG}
        self._most = 2 * max(map(len, self._words), default=0) + _CHUNK
        self._left = b""
        self.line_waits = False

    def _held(self, text: bytes, words: Iterable[bytes]) -> int:
        """Where the end of ``text`` begins to look like one of the words, or its length."""
        first = len(text)
        for word in words:
            at = text.find(word[:1], max(0, len(text) - len(word) + 1))
            while 0 <= at < first:
                if word.startswith(text[at:]):
                    first = at
                    break
                at = text.find(word[:1], at + 1)
        return first

    def _hits(self, text: bytes, words: Iterable[bytes]) -> Iterable[tuple[int, int]]:
        for word in words:
            at = text.find(word)
            while at >= 0:
                yield at, at + len(word)
                at = text.find(word, at + 1)

    def feed(self, data: bytes) -> bytes:
        return self._masked(self._left + data)

    def line(self) -> bytes:
        """What waits only for the next line. Half a value on one line goes on waiting."""
        return self._masked(self._left, lines=False)

    def end(self) -> bytes:
        return self._masked(self._left, ended=True)

    def _masked(self, text: bytes, *, ended: bool = False, lines: bool = True) -> bytes:
        joined = _Joined(text)
        hits = [*self._hits(text, self._words)]
        for start, end in self._hits(joined.text, self._long):
            hits.append((joined.back(start), joined.back(end - 1) + 1))
        spans: list[tuple[int, int]] = []
        for start, end in sorted(hits):
            if spans and start < spans[-1][1]:
                start, last = spans.pop()
                end = max(end, last)
            spans.append((start, end))
        held = len(text)
        if not ended:
            held = self._held(text, self._words)
            again = self._held(joined.text, self._long) if lines else len(joined.text)
            if again < len(joined.text):
                held = min(held, joined.back(again))
            for start, end in reversed(spans):
                if start < held < end:
                    # What begins in the middle of a value may go on, so all of it waits. But not for ever.
                    held = start if len(text) - start < self._most else end
        self._left = text[held:]
        self.line_waits = lines and b"\n" in self._left
        out, at = b"", 0
        for start, end in spans:
            if end <= held:
                out += text[at:start] + NOTE
                at = end
        return out + text[at:held]


def _pass_on(source: IO[bytes], to: int, mask: Mask) -> None:
    """Until its end. If nobody reads any more, the rest is still taken in, or the command would stand still."""
    gone = False
    while True:
        if mask.line_waits and not select.select([source], [], [], _PAUSE_S)[0]:
            data, out = b"-", mask.line()
        else:
            data = os.read(source.fileno(), _CHUNK)
            out = mask.feed(data) if data else mask.end()
        while out and not gone:
            try:
                out = out[os.write(to, out) :]
            except OSError:
                gone = True
        if not data:
            return


def _ended(process: subprocess.Popen[bytes]) -> int | None:
    try:
        return process.wait(_BEAT)
    except subprocess.TimeoutExpired:
        return None


def run(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    hide: Iterable[str],
    limit: float,
    stop: Stopping,
) -> int:
    """The command's own exit code. It gets a session of its own, and nothing of it is left when this returns, also not when
    we are asked to stop."""
    values, until = [*hide], time.monotonic() + limit
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        process = subprocess.Popen(
            [*command],
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise HarnessError("command_not_found") from None
    except PermissionError:
        raise HarnessError("command_not_allowed") from None
    with process:
        assert process.stdout is not None and process.stderr is not None
        readers = [
            threading.Thread(target=_pass_on, args=(pipe, to, Mask(values)))
            for pipe, to in ((process.stdout, 1), (process.stderr, 2))
        ]
        for reader in readers:
            reader.start()
        try:
            while (code := _ended(process)) is None:
                stop.look()
                if time.monotonic() >= until:
                    detail = {"seconds": int(limit)}
                    raise HarnessError("command_took_too_long", detail=detail)
        finally:
            finish_group(process)
            for reader in readers:
                reader.join(5)
    return code if code >= 0 else 128 - code
