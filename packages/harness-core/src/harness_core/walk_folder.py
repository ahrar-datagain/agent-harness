"""What may go out as a walk: only files that a page shows, that load nothing from elsewhere and say nothing
about themselves that nobody has looked at.

`take` copies the folder and checks the copy, so what was checked is what leaves. It never changes a file:
it says what is wrong and how to put it right.
"""

from __future__ import annotations

import hashlib
import html
import os
import posixpath
import re
import shlex
import struct
import zlib
from collections.abc import Generator, Iterable
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlsplit

from harness_core.errors import HarnessError
from harness_core.leak import media
from harness_core.leak.scan import regular_reader

PICTURES: Final = ("png", "jpg", "jpeg", "webp")
RECORDINGS: Final = ("mp4", "webm")
TEXTS: Final = ("html", "css", "vtt")
KINDS: Final = (*PICTURES, *RECORDINGS, *TEXTS)
# Colophon's limits on our plan, read on 2026-12-23. Its server refuses what is over them as well.
MIB: Final = 1024 * 1024
MAX_FILE, MAX_WALK, MAX_FILES = 100 * MIB, 1024 * MIB, 2000
_TOO_BIG: Final = "has more than 100 MB. Cut it into parts or encode it smaller."
_NEVER: Final = "script form base iframe frame object embed applet".split()
_ADDRESSES: Final = "src href poster background xlink:href".split()
# What a style sheet is read by: a string, a bare url(...), the start and end of a function, and @import.
# Nothing in it looks further than the next sign of its kind, so a large file takes no longer than its size.
_CSS: Final = re.compile(
    r"""(["'])(?P<text>(?:\\.|(?!\1)[^\\\n])*)\1|\burl\(\s*(?P<bare>[^()"'\s]+)\s*\)"""
    r"""|(?<![\w-])(?P<call>[\w-]*)\(|(?P<end>\))|(?P<word>@import\b|;)""",
    re.S | re.I,
)
_LOADS: Final = "url src image image-set -webkit-image-set cross-fade".split()
_MAIL: Final = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(\.[\w-]+)+")
_JPEG_MARK: Final = re.compile(rb"\xff[^\x00\xff\xd0-\xd7]")
_PIXELS: Final = (
    *(b"IHDR", b"PLTE", b"IDAT", b"iCCP", b"fcTL", b"fdAT"),
    *(b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"),
)
_SECOND: Final = b"a second picture"
# What Colophon writes into every page it stores: link previews, and its counter (`page_as_sent`).
_PREVIEWS: Final = re.compile(
    rb'(<meta (property="og:(title|description|type|image|image:(width|height|alt))"'
    rb'|name="twitter:card") content="[^"<>]*" data-colophon-card>)+'
)


class Stop(HarnessError):
    """Why a walk was not sent, or is not finished, in sentences for whoever ran the command."""

    def __init__(self, *lines: str) -> None:
        super().__init__("walk_stopped")
        self.lines = lines


@dataclass(frozen=True)
class Walk:
    """The private copy of a checked folder.

    ``files`` has the size and SHA-256 of each, ``words`` what a reader can find beyond the text files as
    they stand: a page with its character references resolved, and what a picture says about itself.
    """

    copy: Path
    title: str
    files: dict[str, tuple[int, str]]
    words: dict[str, str]


class _Page(HTMLParser):
    """Which files a page or a style sheet names, and what in it does not belong in a walk."""

    def __init__(self) -> None:
        super().__init__()
        self.names: list[str] = []
        self.wrong: list[str] = []
        self.said: list[str] = []
        self.shown: set[str] = set()
        self.title = self.mail = self.inside = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.inside = tag
        if tag in _NEVER:
            self.wrong.append(f"holds <{tag}>, which never goes out.")
        for name, found in attrs:
            value = (found or "").strip()
            if name.startswith("on"):
                self.wrong.append(f"runs a script ({name}), which never goes out.")
            elif name == "ping" or (name, value.lower()) == ("http-equiv", "refresh"):
                self.wrong.append(f"calls another page by itself ({value[:40]}).")
            elif name == "style":
                self.css(value)
            elif name in ("srcset", "imagesrcset"):
                self.srcset(value)
            elif name in _ADDRESSES:
                self.address(value, name == "href" and tag in ("a", "area"))

    def handle_endtag(self, tag: str) -> None:
        self.inside = ""

    def handle_data(self, data: str) -> None:
        if self.inside == "style":
            return self.css(data)
        if self.inside == "title":
            self.title = self.title or " ".join(data.split())[:100]
        self.said.append(data)

    def srcset(self, text: str) -> None:
        """An address up to any white space, then its size up to the comma, then the next address."""
        is_size = False
        for word in text.split():
            if is_size:
                _, comma, word = word.partition(",")
                is_size = not comma
            if not is_size and (address := word.strip(",")):
                self.address(address, False)
                is_size = not word.endswith(",")

    def css(self, text: str) -> None:
        calls: list[str] = []
        imports = False
        for found in _CSS.finditer(re.sub(r"/\*.*?\*/", "", text, flags=re.S)):
            if found["bare"]:
                self.address(found["bare"].strip(), False)
            elif found["call"] is not None:
                calls.append(found["call"].lower())
            elif found["end"]:
                del calls[-1:]
            elif found["word"]:
                imports = found["word"] != ";"
            elif calls[-1] in _LOADS if calls else imports:
                self.address(found["text"].strip(), False)

    def address(self, text: str, is_link: bool) -> None:
        try:
            parts = urlsplit(text)
            host = parts.hostname or ""
        except ValueError:
            self.wrong.append("names an address that cannot be read.")
            return
        if not parts.scheme and not parts.netloc:
            self.names.extend([parts.path] if parts.path else [])
            return
        here = host.endswith("localhost") or host in ("127.0.0.1", "0.0.0.0", "::1")
        if is_link and not here and parts.scheme in ("", "http", "https", "tel"):
            return
        if is_link and parts.scheme == "mailto":
            self.mail = text
            return
        # The host is enough to find it. A whole address can hold a sign-in.
        where = host or f"{parts.scheme}:"
        self.wrong.append(
            f"{'links to' if is_link else 'loads something from'} {where}. A walk holds all it shows."
        )


def _packed(data: bytes) -> bytes:
    unpack = zlib.decompressobj()
    text = unpack.decompress(data, MIB)
    if unpack.unconsumed_tail:
        raise ValueError("more text than a picture has")
    return text


def _blocks(data: bytes) -> Generator[bytes]:
    """The parts of a picture's file that are not its pixels, unpacked."""
    if data[:1] == b"\xff":
        at = 2
        while data[at : at + 2] != b"\xff\xd9":
            mark, size = struct.unpack_from(">HH", data, at)
            if mark < 0xFFC0:
                raise ValueError("no picture")
            if 0xFFE0 <= mark <= 0xFFEF or mark == 0xFFFE:
                yield data[at + 4 : at + 2 + size]
            at += 2 + size
            if mark == 0xFFDA:  # Pixels, up to the next mark.
                if (following := _JPEG_MARK.search(data, at)) is None:
                    raise ValueError("cut off")
                at = following.start()
        yield from _behind(data, at + 2)
        return
    png = data[:1] == b"\x89"
    at, name = 8 if png else 12, b""
    while name != b"IEND" and (png or at < len(data)):
        if png:
            size, name = struct.unpack_from(">I4s", data, at)
        else:
            name, size = struct.unpack_from("<4sI", data, at)
        block = data[at + 8 : at + 8 + size]
        at += 8 + size + (4 if png else size % 2)
        if name in (b"zTXt", b"iTXt"):
            key, _, rest = block.partition(b"\0")
            if name == b"zTXt" or rest[:1] == b"\1":
                text = rest[1:] if name == b"zTXt" else rest[2:].split(b"\0", 2)[2]
                block = key + b"\0" + _packed(text)
        if name not in _PIXELS:
            yield block
    yield from _behind(data, at)


def _behind(data: bytes, end: int) -> Generator[bytes]:
    """What stands behind the end of a picture: what an editor cut off, or a recording of a phone."""
    if data[end : end + MIB].strip(b"\0\r\n"):
        yield _SECOND


def _about(block: bytes) -> str:
    """What a block says that never goes out: where a picture was taken, or a second picture inside it."""
    exif = block.removeprefix(b"Exif\0\0")
    tags: Iterable[int] = ()
    second = block is _SECOND
    if (order := {b"II*\0": "<", b"MM\0*": ">"}.get(exif[:4])) is not None:
        at = struct.unpack_from(f"{order}I", exif, 4)[0]
        count = struct.unpack_from(f"{order}H", exif, at)[0]
        entries = exif[at + 2 : at + 2 + 12 * count]
        tags = [tag for tag, *_ in struct.iter_unpack(f"{order}HHII", entries)]
        second = bool(exif[at + 2 + 12 * count :][:4].strip(b"\0"))
    if b"Raw profile type" in block:
        raise ValueError("a block written in hex")
    if 0x8825 in tags or b"GPSLatitude" in block:
        return "says where it was taken (GPS)"
    return "holds more than the picture one sees" if second else ""


def way_out(name: str) -> str:
    return f"Take that out: mogrify -strip {shlex.quote(name)}"


def _picture(path: Path) -> tuple[str, str]:
    """What a picture says about itself in words, and why that keeps it here."""
    words: list[str] = []
    try:
        for block in _blocks(path.read_bytes()):
            if why := _about(block):
                return "", why
            # Text of two bytes a character reads as plain text without its zeros.
            for zero in (b"\n", b""):
                words.append(block.replace(b"\0", zero).decode("utf-8", "replace"))
    except struct.error, zlib.error, ValueError, IndexError:
        return "", "is damaged, or holds something that cannot be read"
    return re.sub(r"[^ -~\xa0-\ud7ff\ue000-\ufffc]+", "\n", "\n".join(words)), ""


def _unfit(path: Path, name: str) -> str:
    """Why this entry of the folder does not go out, or an empty string."""
    if path.is_symlink():
        return "is a link. Put the file itself there."
    # Colophon's program leaves some of these out without a word, and its server never shows others.
    never = ("node_modules", "__pycache__", "_v", "_media")
    if (
        any(part.startswith(".") or part in never for part in name.split("/"))
        or not name.isprintable()
        or "\\" in name
    ):
        return "a file or folder of this name never goes out."
    if path.is_dir():
        return "" if os.access(path, os.R_OK | os.X_OK) else "cannot be read."
    if not path.is_file() or media.suffix(name) not in KINDS:
        return f"this kind never goes out. A walk holds {', '.join(KINDS)}."
    if not os.access(path, os.R_OK):
        return "cannot be read."
    return _TOO_BIG if path.stat().st_size > MAX_FILE else ""


def _copy(source: Path, target: Path) -> tuple[tuple[int, str], str]:
    """Copy one file. Returns its size and SHA-256, and what is wrong with what is inside."""
    kind, digest, size, fits = media.suffix(target.name), hashlib.sha256(), 0, True
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A file can still grow or turn into something else after it was looked at.
    with open(source, "rb", opener=regular_reader) as read, target.open("xb") as write:
        while size <= MAX_FILE and (piece := read.read(MIB)):
            if kind in TEXTS:
                fits = fits and b"\0" not in piece
            elif not size:
                fits = kind in media.signature(piece).split()
            digest.update(piece)
            size += write.write(piece)
    if size > MAX_FILE:
        return (size, ""), _TOO_BIG
    fits = fits and bool(size or kind in TEXTS)
    return (size, digest.hexdigest()), "" if fits else f"what is inside is not {kind}."


def take(folder: Path, copy: Path, everyone: bool) -> Walk:
    """Copy a folder that may go out, or stop with everything that is wrong with it."""
    names: list[str] = []
    wrong: list[str] = []
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if why := _unfit(path, name):
            wrong.append(f"{name}: {why}")
        elif path.is_file():
            names.append(name)
    total = sum((folder / name).stat().st_size for name in names)
    if len(names) > MAX_FILES or total > MAX_WALK:
        wrong.append(
            f"{len(names)} files with {total // MIB} MB are too much. The limit is 2,000 "
            "files and 1 GB a walk. Make two walks of it, or encode it smaller."
        )
    if "index.html" not in names:
        wrong.append("The folder has no page. A walk needs an index.html.")
    if wrong:
        raise Stop(*wrong)
    walk, total = Walk(copy, "", {}, {}), 0
    for name in names:
        walk.files[name], why = _copy(folder / name, copy / name)
        total += walk.files[name][0]
        if total > MAX_WALK:
            raise Stop("The folder grew over 1 GB while it was copied.")
        if not why and media.suffix(name) in PICTURES:
            walk.words[name], why = _picture(copy / name)
            why = why and f"{why}. {way_out(name)}"
        if why:
            wrong.append(f"{name}: {why}")
    pages = {
        name: _read(walk, name, everyone)
        for name in names
        if media.suffix(name) in ("html", "css")
    }
    for name, page in pages.items():
        wrong += [f"{name}: {why}" for why in dict.fromkeys(page.wrong)]
    # Along the links from the start, as a reader goes. Pages that only name each other are leftovers.
    shown, ahead = {"index.html"}, ["index.html"]
    while ahead:
        if page := pages.get(ahead.pop()):
            ahead += page.shown - shown
            shown |= page.shown
    wrong += [
        f"{name}: nobody gets to this file from index.html. Show it on a page, link to it, or take it out."
        for name in names
        if name not in shown
    ]
    if wrong:
        raise Stop(*wrong)
    return replace(walk, title=pages["index.html"].title)


def _read(walk: Walk, name: str, everyone: bool) -> _Page:
    """Read one page or style sheet: which files of the walk it shows, and what is wrong with it."""
    data = (walk.copy / name).read_bytes()
    page, text = _Page(), data.decode("utf-8", "replace")
    if media.suffix(name) == "css":
        page.css(text)
    else:
        page.feed(text)
        page.close()
        walk.words[name] = html.unescape(text)
        if re.search(rb"data-colophon|/colophon\.js", data, re.I):
            page.wrong.append("was saved from Colophon. Take Colophon's tags out.")
        elif _head(data) is None:
            page.wrong.append("has no complete <head>.")
        if everyone and (page.mail or _MAIL.search(" ".join(page.said))):
            page.wrong.append(
                "shows an e-mail address. What stands before Colophon rewrites these on an open page, "
                "so nobody could say that the page arrived. Take it out."
            )
    for named in page.names:
        file = posixpath.normpath(
            posixpath.join(posixpath.dirname(name), unquote(named))
        )
        found = {file, posixpath.normpath(f"{file}/index.html")} & walk.files.keys()
        page.shown |= found
        if not found:
            page.wrong.append(f"names {named}, which is not in the folder.")
    return page


def _head(page: bytes) -> tuple[int, int, int] | None:
    """Where a page's head starts, where its charset ends (or the same again), and where the head ends."""
    head = re.search(rb"<head(?=[\s/>])[^>]*>", page, re.I)
    end = re.search(rb"</head\s*>", page, re.I)
    if not head or not end or end.start() < head.end():
        return None
    charset = (
        rb"<meta\b[^>]*\s(?:charset\s*=|http-equiv\s*=\s*[\"']?content-type)[^>]*>"
    )
    meta = re.search(charset, page[head.end() : end.start()], re.I)
    return head.end(), head.end() + (meta.end() if meta else 0), end.start()


def page_as_sent(theirs: bytes, site_id: str) -> bytes:
    """A page that came back, without the tags Colophon writes into every page it stores.

    Only these go, each only in its exact form at its own place: one run of link previews after the charset
    or `<head>`, and the counter of this very site right before `</head>`. `take` sends no page that holds
    any of them, so what is left is the page as it was sent, or it differs from it.
    """
    if (places := _head(theirs)) is None:
        return theirs
    start, charset, end = places
    counter = (
        f'<script defer src="/colophon.js" data-site="{site_id}"></script>'.encode()
    )
    cut = end - len(counter) if theirs.endswith(counter, 0, end) else end
    cards = _PREVIEWS.match(theirs, start) or _PREVIEWS.match(theirs, charset)
    first, last = cards.span() if cards else (0, 0)
    return theirs[:first] + theirs[last:cut] + theirs[end:]
