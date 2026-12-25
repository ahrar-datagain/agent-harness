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
import subprocess
import sys
import threading
from collections.abc import Iterable, Mapping, Sequence
from typing import IO, Final
from urllib.parse import quote, quote_plus

from harness_core.credential_text import note
from harness_core.errors import HarnessError
from harness_core.processes import finish_group

__all__ = ["NOTE", "Mask", "clean", "run", "spellings"]

NOTE: Final = note("vault value").encode()
_LINE: Final = 12
"""A key has many lines, and each of them says a part of it. A shorter line can be an ordinary word."""
_CHUNK: Final = 1 << 16


def _base64(value: bytes) -> Iterable[bytes]:
    """How it looks inside a longer text in base64, as in `user:password`. That depends on how many bytes stand before it,
    and its first and last sign also hold a part of the neighbours, so they are left out."""
    for before in range(3):
        whole = base64.b64encode(bytes(before) + value)
        first = (before * 8 + 5) // 6
        last = (before + len(value)) * 8 // 6
        inner = whole[first:last]
        if len(inner) >= 6:
            yield inner
            yield inner.replace(b"+", b"-").replace(b"/", b"_")


def spellings(value: str) -> set[bytes]:
    """Every form in which a value is looked for. None of a value that is only blanks."""
    found: set[bytes] = set()
    lines = [line for line in value.splitlines() if len(line.strip()) >= _LINE]
    for one in {value, value.strip(), *(line.strip() for line in lines)}:
        if not one.strip():
            continue
        plain = json.dumps(one)[1:-1], json.dumps(one, ensure_ascii=False)[1:-1]
        plain += html.escape(one), html.escape(one, quote=False)
        found |= {s.encode() for s in (one, *plain, quote(one, safe=""), quote(one))}
        found |= {quote_plus(one).encode(), *_base64(one.encode())}
        found |= {one.encode().hex().encode(), one.encode().hex().upper().encode()}
    return found


def clean(text: str, values: Iterable[str]) -> str:
    """A whole text without the values, for what a site or a service answers: it can say back what it was given."""
    mask = Mask(values)
    return (mask.feed(text.encode(errors="replace")) + mask.end()).decode()


class Mask:
    """Takes the values out of one stream, piece by piece. It holds back only what can still become one of them."""

    def __init__(self, values: Iterable[str]) -> None:
        words = {word for value in values for word in spellings(value)}
        self._words = sorted(words, key=len, reverse=True)
        self._any = re.compile(b"|".join(map(re.escape, self._words)) or rb"(?!)")
        self._left = b""

    def _begins(self, text: bytes) -> int:
        """Where the end of ``text`` begins to look like one of the words, or its length."""
        first = len(text)
        for word in self._words:
            at = text.find(word[:1], max(0, len(text) - len(word) + 1))
            while 0 <= at < first:
                if word.startswith(text[at:]):
                    first = at
                    break
                at = text.find(word[:1], at + 1)
        return first

    def feed(self, data: bytes) -> bytes:
        text, out = self._left + data, b""
        while True:
            held, hit = self._begins(text), self._any.search(text)
            if hit is None or hit.start() >= held:
                self._left = text[held:]
                return out + text[:held]
            out += text[: hit.start()] + NOTE
            text = text[hit.end() :]

    def end(self) -> bytes:
        text, self._left = self._left, b""
        return self._any.sub(NOTE, text)


def _pass_on(source: IO[bytes], to: int, mask: Mask) -> None:
    """Until its end. If nobody reads any more, the rest is still taken in, or the command would stand still."""
    gone = False
    while True:
        data = os.read(source.fileno(), _CHUNK)
        out = mask.feed(data) if data else mask.end()
        while out and not gone:
            try:
                out = out[os.write(to, out) :]
            except OSError:
                gone = True
        if not data:
            return


def run(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    hide: Iterable[str],
    limit: float,
) -> int:
    """The command's own exit code. It gets a session of its own, and nothing of it is left when this returns."""
    values = [*hide]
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
            code = process.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            raise HarnessError(
                "command_took_too_long", detail={"seconds": int(limit)}
            ) from None
        finally:
            finish_group(process)
            for reader in readers:
                reader.join(5)
    return code if code >= 0 else 128 - code
