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
_CHUNK: Final = 1 << 16
_LONG: Final = 16
_GAP: Final = re.compile(rb"\r?\n[ \t]*|\r\Z")
_PAUSE_S: Final = 0.3
_BEAT: Final = 0.1


def _base64(value: bytes) -> Iterable[bytes]:
    for before in range(3):
        whole = base64.b64encode(bytes(before) + value)
        first = (before * 8 + 5) // 6
        last = (before + len(value)) * 8 // 6
        inner = whole[first:last]
        if len(inner) >= 4:
            yield inner
            yield inner.replace(b"+", b"-").replace(b"/", b"_")
            yield inner.replace(b"+", b"%2B").replace(b"/", b"%2F")
            yield inner.replace(b"+", b"%2b").replace(b"/", b"%2f")


def _in_base64(one: str) -> Iterable[bytes]:
    yield from _base64(one.encode())
    yield from _base64(base64.b64encode(one.encode()))
    yield from _base64(one.encode("utf-16-le"))


_SAFE: Final = (
    "",
    "/",
    "!~*'()",
    ";/?:@&=+$,#!~*'()",
    "!#$%&'()*+,/:;=?@[]~",
    "*",
    "()*~",
)
_IN_HTML: Final = tuple(
    product(
        ("'", "&#39;", "&#039;", "&#x27;", "&apos;"), ('"', "&#34;", "&#x22;", "&quot;")
    )
)
_NUMBERS: Final = ("&#{};", "&#x{:x};", "&#x{:X};", "&#X{:X};", "&#x{:04x};", "&#x{:04X};")  # fmt: skip
_IN_HTML_TOO: Final = ("/", "/`=", "+", "+=@`")
_IN_SCRIPT: Final = (
    "&<>",
    "&<>'",
    "&<>'\"",
    "&<>'\"+`",
    "&<>'\"=;`-\\",
    "'",
    "/",
    "'\"/",
)
_IN_SCRIPT_TOO: Final = ("\\u{:04x}", "\\u{:04X}", "\\x{:02x}", "\\x{:02X}")


def _numbers(text: str, signs: str, shape: str) -> str:
    return text.translate({ord(sign): shape.format(ord(sign)) for sign in signs})


def _in_html(one: str) -> Iterable[str]:
    plain = html.escape(one, quote=False)
    for single, double in _IN_HTML:
        text = plain.replace('"', double).replace("'", single)
        yield text
        for signs, shape in product(_IN_HTML_TOO, _NUMBERS):
            yield _numbers(text, signs, shape)
        yield html.escape(text, quote=False)
    for signs, shape in product(("", *_IN_HTML_TOO), _NUMBERS):
        yield _numbers(one, "&<>\"'" + signs, shape)


def _in_script(one: str) -> Iterable[str]:
    for signs, shape, plain in product(_IN_SCRIPT, _IN_SCRIPT_TOO, (True, False)):
        text = [
            shape.format(ord(sign))
            if sign in signs
            else json.dumps(sign, ensure_ascii=plain)[1:-1]
            for sign in one
        ]
        yield "".join(text)
        yield "".join('"' if it == '\\"' else it for it in text)


def _written(one: str) -> Iterable[str]:
    yield one
    json_ = {json.dumps(one)[1:-1], json.dumps(one, ensure_ascii=False)[1:-1]}
    json_ |= {text.replace("/", "\\/") for text in json_}
    json_ |= {*_in_script(one)}
    yield from json_
    yield from (json.dumps(text)[1:-1] for text in json_)
    yield from _in_html(one)
    for safe in _SAFE:
        percent = quote(one, safe=safe)
        for text in {percent, percent.replace("%20", "+")}:
            for way in (text, text.replace("~", "%7E"), quote(text, safe="")):
                yield way
                yield re.sub(r"%[0-9A-F]{2}", lambda hit: hit[0].lower(), way)
    yield from (repr(one)[1:-1], repr(one.encode())[2:-1], one.replace("'", "''"))
    yield from (one.replace("'", "'\\''"), one.replace("'", "'\"'\"'"))
    yield re.sub(r"[^\w@%+=:,./-]", r"\\\g<0>", one)


def spellings(value: str) -> set[bytes]:
    found: set[bytes] = set()
    lines = [line for line in value.splitlines() if len(line.strip()) >= _LINE]
    for one in {value, value.strip(), *(line.strip() for line in lines)}:
        if not one.strip():
            continue
        found |= {text.encode() for text in _written(one)} | {*_in_base64(one)}
        found |= {one.encode().hex().encode(), one.encode().hex().upper().encode()}
    return found


def clean(text: str, values: Iterable[str]) -> str:
    mask = Mask(values)
    return (mask.feed(text.encode(errors="replace")) + mask.end()).decode()


class _Joined:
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
        return at + self._gaps[bisect_right(self._gaps, (at, 1 << 62)) - 1][1]


class Mask:
    def __init__(self, values: Iterable[str]) -> None:
        self._words = {word for value in values for word in spellings(value)}
        joined = (_GAP.sub(b"", word) for word in self._words)
        self._long = {word for word in joined if len(word) >= _LONG}
        self._most = 2 * max(map(len, self._words), default=0) + _CHUNK
        self._left = b""
        self._told = 0
        self.line_waits = False

    def _held(self, text: bytes, words: Iterable[bytes]) -> int:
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
        out = self._out(self._left + data)
        self.line_waits = b"\n" in self._left[self._told :]
        return out

    def line(self) -> bytes:
        self.line_waits = False
        lines = self._left.rfind(b"\n") + 1
        return self._out(self._left, max(lines, self._held(self._left, self._words)))

    def end(self) -> bytes:
        out = self._out(self._left, len(self._left))
        self._left, self._told = b"", 0
        return out

    def _out(self, text: bytes, early: int = -1) -> bytes:
        joined = _Joined(text)
        hits = [*self._hits(text, self._words)]
        for start, end in self._hits(joined.text, self._long):
            hits.append((joined.back(start), joined.back(end - 1) + 1))
        again = self._held(joined.text, self._long)
        begins = joined.back(again) if again < len(joined.text) else len(text)
        held = min(begins, self._held(text, self._words))
        to = held if early < 0 else early
        if begins < to and len(joined.text) - again >= _LONG:
            hits.append((begins, len(text[:to].rstrip())))
        spans: list[tuple[int, int]] = []
        for start, end in sorted(hits):
            if spans and start < spans[-1][1]:
                start, last = spans.pop()
                end = max(end, last)
            spans.append((start, end))
        for start, end in reversed(spans):
            if start < to < end:
                to = start if len(text) - start < self._most else end
        out, at = b"", self._told
        for start, end in spans:
            if at < end <= to:
                out += text[at:start] + NOTE
                at = end
        out += text[at:to]
        held = min(held, to)
        self._left, self._told = text[held:], max(at, to) - held
        return out


def _pass_on(source: IO[bytes], to: int, mask: Mask) -> None:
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
