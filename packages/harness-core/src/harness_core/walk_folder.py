from __future__ import annotations

import hashlib
import html
import ipaddress
import os
import posixpath
import re
import shlex
import struct
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from harness_core import pictures
from harness_core.errors import HarnessError
from harness_core.leak import media
from harness_core.leak.scan import regular_reader

PICTURES: Final = ("png", "jpg", "jpeg", "webp")
RECORDINGS: Final = ("mp4", "webm")
TEXTS: Final = ("html", "css", "vtt")
KINDS: Final = (*PICTURES, *RECORDINGS, *TEXTS)
MIB: Final = 1024 * 1024
MAX_FILE, MAX_WALK, MAX_FILES = 100 * MIB, 1024 * MIB, 2000
MAX_RECORDINGS: Final = 100
_TOO_BIG: Final = "has more than 100 MB. Cut it into parts or encode it smaller."
_NAME: Final = re.compile(r"[A-Za-z0-9._-]+")
_NOT_THESE: Final = ("node_modules", "__pycache__", "_v", "_media")
_NEVER: Final = "script form base iframe frame object embed applet".split()
_ADDRESSES: Final = "src href poster background xlink:href".split()
_CSS: Final = re.compile(
    r"""(["'])(?P<text>(?:\\.|(?!\1)[^\\\n])*)\1|\burl\(\s*(?P<bare>[^()"'\s]+)\s*\)"""
    r"""|(?<![\w-])(?P<call>[\w-]*)\(|(?P<end>\))|(?P<word>@import\b|;)""",
    re.S | re.I,
)
_LOADS: Final = "url src image image-set -webkit-image-set cross-fade".split()
_MAIL: Final = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(\.[\w-]+)+")
ONE_LINE: Final = ", read as one line"
_CUES: Final = re.compile(r"^.*-->.*$|^\d+$|<[^<>]*>", re.M)
_JPEG_MARK: Final = re.compile(rb"\xff[^\x00\xff\xd0-\xd7]")
_PNG: Final = "IHDR PLTE IDAT IEND tRNS gAMA cHRM sRGB iCCP cICP sBIT bKGD pHYs tIME".split()
_WEBP: Final = ("VP8 ", "VP8L", "VP8X", "ALPH", "ICCP")
_JPEG_PIXELS: Final = 0xFFDA
_JPEG: Final = (*range(0xFFC0, 0xFFD0), _JPEG_PIXELS, 0xFFDB, 0xFFDD)
_JPEG_COLOURS: Final = re.compile(rb"\xff(\xe0JFIF\0.{9}|\xe2ICC_PROFILE\0.*|\xeeAdobe.{7})", re.S)
_PREVIEWS: Final = re.compile(
    rb'(<meta (property="og:(title|description|type|image|image:(width|height|alt))"'
    rb'|name="twitter:card") content="[^"<>]*" data-colophon-card>)+'
)


class Stop(HarnessError):
    def __init__(self, *lines: str) -> None:
        super().__init__("walk_stopped")
        self.lines = lines


class Refused(Stop):
    pass


@dataclass(frozen=True)
class Walk:
    copy: Path
    beside: Path
    title: str
    files: dict[str, tuple[int, str]]
    words: dict[str, str]


def _is_near(host: str) -> bool:
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        near = (".localhost", ".local", ".internal", ".lan")
        return bool(host) and ("." not in host or host.endswith(near))


class _Page(HTMLParser):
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
        if is_link and not _is_near(host) and parts.scheme in ("", "http", "https", "tel"):
            return
        if is_link and parts.scheme == "mailto":
            self.mail = text
            return
        if parts.scheme == "data":
            self.wrong.append(
                "holds a file inside its own text (data:), which nobody could check. Leave it out, or save it as a file of the walk and name that."
            )
            return
        where = host or f"{parts.scheme}:"
        self.wrong.append(f"{'links to' if is_link else 'loads something from'} {where}. A walk holds all it shows.")


def _beside(data: bytes) -> str:
    if data[:1] == b"\xff":
        at = 2
        while data[at : at + 2] != b"\xff\xd9":
            mark, size = struct.unpack_from(">HH", data, at)
            block = data[at : at + 2] + data[at + 4 : at + 2 + size]
            if mark not in _JPEG and not _JPEG_COLOURS.fullmatch(block):
                return f"{mark:X}"
            at += 2 + size
            if mark == _JPEG_PIXELS:
                if (following := _JPEG_MARK.search(data, at)) is None:
                    raise ValueError("cut off")
                at = following.start()
        at += 2
    else:
        png, name = data[:1] == b"\x89", ""
        at, end = (8, 0) if png else (12, 8 + struct.unpack_from("<I", data, 4)[0])
        while name != "IEND" if png else at < end:
            size, kind = struct.unpack_from(">I4s" if png else "<4sI", data, at)
            if not png:
                size, kind = kind, size
            if (name := kind.decode("latin-1")) not in (_PNG if png else _WEBP):
                return ascii(name)[1:-1]
            at += 8 + size + (4 if png else size % 2)
        if not png and at != end:
            raise ValueError("cut off")
    if at > len(data):
        raise ValueError("cut off")
    return "something behind its end" if at < len(data) else ""


def _picture(path: Path, data: bytes) -> str:
    try:
        beside = _beside(data)
    except struct.error, ValueError:
        return "is damaged or cut off. Save it again."
    way_out = f"Take that out with ImageMagick (on a Mac: brew install imagemagick): mogrify -strip {shlex.quote(str(path))}"
    return beside and f"holds more than the picture one sees ({beside}). {way_out}"


def _other_name(path: Path, taken: set[str]) -> str:
    end = "" if path.is_dir() else path.suffix
    signs = unicodedata.normalize("NFKD", path.name.removesuffix(end))
    words = "".join(sign for sign in signs if not unicodedata.combining(sign))
    stem = re.sub(r"[^A-Za-z0-9._]+", "-", words).strip("-.") or "file"
    other, number = path.with_name(stem + end), 1
    while str(other).lower() in taken or other.name in _NOT_THESE:
        number += 1
        other = path.with_name(f"{stem}-{number}{end}")
    taken.add(str(other).lower())
    return other.name


def _unfit(path: Path, name: str, taken: set[str]) -> str:
    if path.is_symlink():
        return "is a link. Put the file itself there."
    if any(part.startswith(".") or part in _NOT_THESE for part in name.split("/")):
        return "a file or folder of this name never goes out."
    is_folder = path.is_dir()
    if not is_folder and not (path.is_file() and media.suffix(name) in KINDS):
        return f"this kind never goes out. A walk holds {', '.join(KINDS)}."
    if not os.access(path, os.R_OK | (os.X_OK if is_folder else 0)):
        return "cannot be read."
    if not _NAME.fullmatch(path.name):
        return (
            "would not show on the page under this name. A name has only the letters a to z, digits and . _ - "
            f"in it. Call it {_other_name(path, taken)}, also where a page names it."
        )
    return "" if is_folder or path.stat().st_size <= MAX_FILE else _TOO_BIG


def _copy(source: Path, target: Path, look: Callable[[], None], kept: Path) -> tuple[tuple[int, str], str]:
    kind, digest, size, fits = media.suffix(target.name), hashlib.sha256(), 0, True
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(source, "rb", opener=regular_reader) as read, target.open("xb") as write:
        if kind not in TEXTS and pictures.restored(kept, source.resolve(), os.fstat(read.fileno())):
            raise Stop(f"{source.name} was restored for a thread while the folder was copied. Try again.")
        while size <= MAX_FILE and (piece := read.read(MIB)):
            look()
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


def take(
    folder: Path,
    copy: Path,
    everyone: bool,
    kept: Path,
    recordings_apart: bool = False,
    look: Callable[[], None] = lambda: None,
) -> Walk:
    names: list[str] = []
    wrong: list[str] = []
    paths = sorted(folder.rglob("*"))
    taken = {str(path).lower() for path in paths}
    for path in paths:
        name = path.relative_to(folder).as_posix()
        if pictures.MEDIA.search(name) and pictures.restored(kept, path.resolve(), path.lstat()):
            continue
        if why := _unfit(path, name, taken):
            wrong.append(f"{name if name.isprintable() else ascii(name)}: {why}")
        elif path.is_file():
            names.append(name)
    total = sum((folder / name).stat().st_size for name in names)
    if len(names) > MAX_FILES or total > MAX_WALK:
        wrong.append(
            f"{len(names)} files with {total // MIB} MB are too much. The limit is 2,000 files and 1 GB a walk. Make two walks of it, or encode it smaller."
        )
    apart = [name for name in names if recordings_apart and media.suffix(name) in RECORDINGS]
    if len(apart) > MAX_RECORDINGS:
        wrong.append(f"The limit is {MAX_RECORDINGS} recordings a walk. Make two walks of it.")
    if "index.html" not in names:
        wrong.append("The folder has no page. A walk needs an index.html.")
    if wrong:
        raise Stop(*wrong)
    walk, total = Walk(copy, copy.with_name("recordings"), "", {}, {}), 0
    for name in names:
        target = (walk.beside if name in apart else copy) / name
        walk.files[name], why = _copy(folder / name, target, look, kept)
        total += walk.files[name][0]
        if total > MAX_WALK:
            raise Stop("The folder grew over 1 GB while it was copied.")
        if not why and media.suffix(name) in PICTURES:
            why = _picture(folder / name, (copy / name).read_bytes())
        if why:
            wrong.append(f"{name}: {why}")
    pages = {name: _read(walk, name, everyone) for name in names if media.suffix(name) in TEXTS}
    for name, page in pages.items():
        wrong += [f"{name}: {why}" for why in dict.fromkeys(page.wrong)]
    shown, ahead = {"index.html"}, ["index.html"]
    while ahead:
        if page := pages.get(ahead.pop()):
            ahead += page.shown - shown
            shown |= page.shown
    wrong += [f"{name}: nobody gets to this file from index.html. Show it on a page, link to it, or take it out." for name in names if name not in shown]
    if wrong:
        raise Stop(*wrong)
    return replace(walk, title=pages["index.html"].title)


def _read(walk: Walk, name: str, everyone: bool) -> _Page:
    data = (walk.copy / name).read_bytes()
    page, text = _Page(), data.decode("utf-8", "replace")
    seen = [text]
    if media.suffix(name) == "css":
        page.css(text)
    elif media.suffix(name) == "vtt":
        seen = [_CUES.sub("", text)]
    else:
        page.feed(text)
        page.close()
        walk.words[name] = html.unescape(text)
        seen = [walk.words[name], "".join(page.said), " ".join(page.said)]
        if re.search(rb"data-colophon|/colophon\.js", data, re.I):
            page.wrong.append("was saved from Colophon. Take Colophon's tags out.")
        elif _head(data) is None:
            page.wrong.append("has no complete <head>.")
        if everyone and (page.mail or _MAIL.search(" ".join(page.said))):
            page.wrong.append(
                "shows an e-mail address. What stands before Colophon rewrites these on an open page, so nobody could say that the page arrived. Take it out."
            )
    walk.words[name + ONE_LINE] = "\n".join(" ".join(one.split()) for one in seen)
    for named in page.names:
        file = posixpath.normpath(posixpath.join(posixpath.dirname(name), named))
        there = set[str]() if "//" in named else walk.files.keys()
        start = posixpath.normpath(f"{file}/index.html")
        page.shown |= {file, start} & there
        is_folder = named.rpartition("/")[2] in ("", ".", "..")
        if (start if is_folder else file) in there:
            continue
        page.wrong.append(
            f"names {named}, which is a folder. Write {named}/ with a slash at its end, or its page shows no pictures."
            if start in there
            else f"names {named}, which is not in the folder."
        )
    return page


def _head(page: bytes) -> tuple[int, int, int] | None:
    head = re.search(rb"<head(?=[\s/>])[^>]*>", page, re.I)
    end = re.search(rb"</head\s*>", page, re.I)
    if not head or not end or end.start() < head.end():
        return None
    charset = rb"<meta\b[^>]*\s(?:charset\s*=|http-equiv\s*=\s*[\"']?content-type)[^>]*>"
    meta = re.search(charset, page[head.end() : end.start()], re.I)
    return head.end(), head.end() + (meta.end() if meta else 0), end.start()


def page_as_sent(theirs: bytes, site_id: str) -> bytes:
    if (places := _head(theirs)) is None:
        return theirs
    start, charset, end = places
    counter = f'<script defer src="/colophon.js" data-site="{site_id}"></script>'.encode()
    cut = end - len(counter) if theirs.endswith(counter, 0, end) else end
    cards = _PREVIEWS.match(theirs, start) or _PREVIEWS.match(theirs, charset)
    first, last = cards.span() if cards else (0, 0)
    return theirs[:first] + theirs[last:cut] + theirs[end:]
