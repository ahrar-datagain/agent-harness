"""What a way has left behind, as something that can be compared place by place: text, JSON, tables, spreadsheets, documents, PDF.

Everything here needs only Python, and for a PDF `pdftotext` where the machine has it. What nobody can read as text becomes a `Blob`:
whether two of them are the same is known all the same, only not what is different."""

import csv
import gzip
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import zipfile
import zlib
from collections.abc import Callable
from typing import Any, Final, NamedTuple
from xml.etree import ElementTree

type Plain = Callable[[str], str]
"""Takes out what the harness itself has made different in each run, such as the folder and the port."""

LARGEST: Final = 30_000_000
"""Of a file that is larger only whether it is the same is looked at."""
_PDF_S: Final = 30


class Num(str):
    """A number as it was written: 1 and 1.0 are two answers."""

    __slots__ = ()


class Lines(list[str]):
    """The lines of a text. Another list has members."""


NO_PROGRAM: Final = "a PDF, and this machine has no pdftotext to read it"


class Blob(NamedTuple):
    """What can't be read as text. `why` says so to a person, `mark` tells one from another."""

    why: str
    mark: str


def read(data: bytes | Blob, name: str, plain: Plain) -> Any:
    """A tree of dicts, lists, `Lines`, strings, `Num`, bools and None, or a `Blob`."""
    if isinstance(data, Blob):
        return data
    try:
        return _read(data, name.lower(), plain)
    except (
        ValueError,
        KeyError,
        IndexError,
        OSError,
        EOFError,
        RecursionError,
        zipfile.BadZipFile,
        zlib.error,
        tarfile.TarError,
        ElementTree.ParseError,
        NotImplementedError,
        RuntimeError,
    ):
        return _blob(data, "nobody can read it here")


def _blob(data: bytes, why: str) -> Blob:
    return Blob(
        f"{why} ({len(data):,} bytes)",
        hashlib.sha256(data).hexdigest(),
    )


def _read(data: bytes, name: str, plain: Plain) -> Any:
    if len(data) > LARGEST:
        return _blob(data, "too large to be read")
    if data.startswith(b"PK\x03\x04"):
        return _archive(data, plain)
    if data.startswith(b"%PDF"):
        return _pdf(data, plain)
    if data.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as packed:
            inside = packed.read(LARGEST + 1)
        return _read(inside, name.removesuffix(".gz").replace(".tgz", ".tar"), plain)
    if name.endswith(".tar"):
        with tarfile.open(fileobj=io.BytesIO(data)) as packed:
            return {
                plain(one.name): _read(file.read(), one.name.lower(), plain)
                if (file := packed.extractfile(one))
                else f"link to {one.linkname}"
                for one in packed
                if not one.isdir()
            }
    text = _text(data)
    if text is None:
        return _blob(data, "it isn't text")
    return _of_text(plain(text), name)


def _text(data: bytes) -> str | None:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return None if "\0" in text else text


def _of_text(text: str, name: str) -> Any:
    """A page of HTML is often one line, so it is broken between its tags."""
    start = text.lstrip()[:1]
    if start in ("{", "["):
        try:
            return _json(text)
        except ValueError:
            rows = [line for line in text.splitlines() if line.strip()]
            if len(rows) > 1 and all(row.lstrip()[:1] in ("{", "[") for row in rows):
                try:
                    return [_json(row) for row in rows]
                except ValueError:
                    return Lines(text.splitlines())
    if name.endswith((".csv", ".tsv")):
        return _table(text, "\t" if name.endswith(".tsv") else "")
    if start == "<":
        text = re.sub(r">\s*<", ">\n<", text)
    return Lines(text.splitlines())


def _json(text: str) -> Any:
    return json.loads(text, parse_int=Num, parse_float=Num, parse_constant=Num)


def _table(text: str, by: str) -> Any:
    first = text.partition("\n")[0]
    by = by or max(",;\t|", key=first.count)
    rows = [
        row for row in csv.reader(io.StringIO(text, newline=""), delimiter=by) if row
    ]
    if not rows:
        return []
    names, body = rows[0], rows[1:]
    if (
        len(set(names)) < len(names)
        or not all(names)
        or any(len(row) != len(names) for row in body)
    ):
        return rows
    return {
        "columns": names,
        "rows": [dict(zip(names, row, strict=True)) for row in body],
    }


def _archive(data: bytes, plain: Plain) -> Any:
    with zipfile.ZipFile(io.BytesIO(data)) as packed:
        inside = {one.filename: one for one in packed.infolist() if not one.is_dir()}
        if sum(one.file_size for one in inside.values()) > 10 * LARGEST:
            return _blob(data, "too large to be read")
        if "xl/workbook.xml" in inside:
            return _sheets(packed, plain)
        for body in ("word/document.xml", "content.xml"):
            if body in inside and ("[Content_Types].xml" in inside or "mimetype" in inside):  # fmt: skip
                return Lines(plain("\n".join(_paragraphs(packed.read(body)))).splitlines())  # fmt: skip
        slides = sorted(
            (n for n in inside if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.sub(r"\D", "", n)),
        )
        if slides:
            return {
                f"slide {i}": Lines(
                    plain("\n".join(_paragraphs(packed.read(n)))).splitlines()
                )
                for i, n in enumerate(slides, 1)
            }
        return {
            plain(name): _read(packed.read(name), name.lower(), plain)
            for name in inside
        }


def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _paragraphs(xml: bytes) -> list[str]:
    """The text of a document, a line for each paragraph and heading."""
    every = ElementTree.fromstring(xml).iter()
    return ["".join(one.itertext()) for one in every if _local(one.tag) in ("p", "h")]


def _sheets(packed: zipfile.ZipFile, plain: Plain) -> dict[str, Any]:
    """Each sheet with its rows, each row with its cells by the letter of the column. Values and formulas, no looks."""
    names = set(packed.namelist())
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        for item in ElementTree.fromstring(packed.read("xl/sharedStrings.xml")):
            shared.append(
                "".join(t.text or "" for t in item.iter() if _local(t.tag) == "t")
            )
    links = {
        one.get("Id"): one.get("Target", "")
        for one in ElementTree.fromstring(packed.read("xl/_rels/workbook.xml.rels"))
    }
    sheets: dict[str, Any] = {}
    for one in ElementTree.fromstring(packed.read("xl/workbook.xml")).iter():
        if _local(one.tag) != "sheet":
            continue
        link = next((v for k, v in one.attrib.items() if _local(k) == "id"), "")
        target = links.get(link, "")
        file = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
        if file not in names:
            continue
        rows: list[dict[str, str]] = []
        for row in ElementTree.fromstring(packed.read(file)).iter():
            if _local(row.tag) != "row":
                continue
            cells: dict[str, str] = {}
            for at, cell in enumerate(row):
                column = re.sub(r"\d", "", cell.get("r", "")) or str(at)
                if (value := _cell(cell, shared)) != "":
                    cells[column] = plain(value)
            if cells:
                rows.append(cells)
        sheets[one.get("name", "")] = rows
    return sheets


def _cell(cell: ElementTree.Element, shared: list[str]) -> str:
    parts = {_local(part.tag): part for part in cell}
    value = parts["v"].text or "" if "v" in parts else ""
    kind = cell.get("t")
    if kind == "s" and value:
        value = shared[int(value)]
    elif kind == "inlineStr" and "is" in parts:
        value = "".join(t.text or "" for t in parts["is"].iter() if _local(t.tag) == "t")  # fmt: skip
    if "f" in parts and parts["f"].text:
        value = f"={parts['f'].text} → {value}"
    return value


def _pdf(data: bytes, plain: Plain) -> Any:
    """Without the program that reads it: is what stands on the pages the same? The date and the number that each file gets
    don't count."""
    program = shutil.which("pdftotext")
    if program:
        done = subprocess.run(
            [program, "-layout", "-enc", "UTF-8", "-", "-"],
            input=data,
            capture_output=True,
            timeout=_PDF_S,
            check=False,
        )
        if done.returncode == 0:
            text = done.stdout.decode(errors="replace")
            pages = text.removesuffix("\f").split("\f")
            return {
                f"page {i}": Lines(plain(page).rstrip().splitlines())
                for i, page in enumerate(pages, 1)
            }
    mark = hashlib.sha256()
    for part in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.DOTALL):
        try:
            mark.update(zlib.decompress(part[1]))
        except zlib.error:
            mark.update(part[1])
    return Blob(NO_PROGRAM, mark.hexdigest())
