import json
import re
import zlib
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, cast

from harness_core.ways_read import LARGEST

if TYPE_CHECKING:
    from harness_core.ways_go import Way

SCRIPT = r"""
import {createHash} from "node:crypto"
import {writeFile} from "node:fs/promises"

const save = (name, value) => writeFile(new URL(name, import.meta.url), value)
const seen = new Set()
let seconds = 0

async function ready(page, url) {
  return page.url() === url && await page.evaluate(async () => {
    if (document.readyState !== "complete") return false
    await document.fonts.ready
    const loading = 'progress, [role="progressbar"], [aria-busy="true"], [data-loading="true"], .loading'
    return ![...document.querySelectorAll(loading)].some(el => el.getClientRects().length)
      && [...document.images].every(img => img.complete)
  })
}

export async function picture(page, step, uses) {
  const start = performance.now()
  try {
    const url = page.url()
    const {origin, pathname, search, hash} = new URL(url)
    if (origin !== process.env.AT || !await ready(page, url)) return
    const identity = [step, pathname, search, hash, page.viewportSize(), await page.evaluate(() => devicePixelRatio)]
    const id = createHash("sha256").update(JSON.stringify(identity)).digest("hex")
    if (seen.has(id)) return await save(id + ".json", "null")
    seen.add(id)
    const png = await page.screenshot({type: "png", animations: "disabled", caret: "hide",
      style: "time, [data-volatile], [data-dynamic-id], [role=timer] {visibility:hidden!important}"})
    if (!await ready(page, url)) return
    await save(id + ".png", png)
    await save(id + ".json", JSON.stringify({step, uses: [...new Set(uses)].sort()}))
  } catch {
    await save("failed", "").catch(() => {})
  } finally {
    seconds += (performance.now() - start) / 1000
    await save("seconds", String(seconds)).catch(() => {})
  }
}
"""


def _read(file: Path) -> bytes:
    if not file.is_file(follow_symlinks=False) or file.stat().st_size > LARGEST:
        raise ValueError
    return file.read_bytes()


def _pixels(png: bytes) -> bytes:
    if not png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or png[24:29] not in (b"\x08\x02\0\0\0", b"\x08\x06\0\0\0"):
        raise ValueError
    pos, stream = 8, zlib.decompressobj()
    width, height = int.from_bytes(png[16:20]), int.from_bytes(png[20:24])
    left = (1 + width * (3 if png[25] == 2 else 4)) * height
    if not width or not height or left > 4 * LARGEST:
        raise ValueError
    digest = sha256(png[16:29])
    while pos + 12 <= len(png):
        end = pos + 8 + int.from_bytes(png[pos : pos + 4])
        kind = png[pos + 4 : pos + 8]
        if end + 4 > len(png) or zlib.crc32(png[pos + 4 : end]) != int.from_bytes(png[end : end + 4]):
            raise ValueError
        if kind == b"IDAT":
            block = stream.decompress(png[pos + 8 : end], left + 1)
            left -= len(block)
            if left < 0 or stream.unused_data:
                raise ValueError
            digest.update(block)
        if kind == b"IEND" and end + 4 == len(png) and stream.eof and not left:
            return digest.digest()
        pos = end + 4
    raise ValueError


def _pair(dirs: list[Path], index: int, name: str) -> tuple[str, list[str], bytes, bytes] | None:
    descriptions = [_read(d / name) for d in dirs]
    if len(set(descriptions)) != 1 or not (meta := json.loads(descriptions[0])):
        return None
    step, uses = meta["step"], meta["uses"]
    if (
        not isinstance(step, str)
        or not step.strip()
        or not isinstance(uses, list)
        or not uses
        or not all(isinstance(p, str) and p for p in cast(list[object], uses))
    ):
        return None
    files = [(d / name).with_suffix(".png") for d in dirs]
    before, now = _read(files[0]), _read(files[index])
    if before == now or before[16:20] != now[16:20]:
        return None
    if any(_read(path) != (before if i < index else now) for i, path in enumerate(files) if i not in (0, index)):
        return None
    if _pixels(before) == _pixels(now):
        return None
    return step, cast(list[str], uses), before, now


def compare(back: Path, way: Way, dirs: list[Path], index: int, left: int) -> None:
    omitted = 0
    try:
        if any(d.is_symlink() or d.parent.is_symlink() for d in dirs):
            raise ValueError
        steps = [{p.name for p in d.glob("*.json") if re.fullmatch(r"[0-9a-f]{64}\.json", p.name)} for d in dirs]
        common = steps[0].intersection(*steps[1:])
        if not common or any(s != common for s in steps) or any((d / "failed").exists() for d in dirs):
            way.notes.append("Some browser steps had no matching pictures.")
        for name in sorted(common):
            if not (pair := _pair(dirs, index, name)):
                continue
            if len(way.pictures) >= left:
                omitted += 1
                continue
            step, uses, before, now = pair
            back.mkdir(exist_ok=True)
            keys: list[str] = []
            for png in (before, now):
                key = sha256(png).hexdigest()
                (back / f"{key}.png").write_bytes(png)
                keys.append(key)
            way.pictures.append(dict(step=step, uses=uses, keys=keys))
    except OSError, ValueError, KeyError, TypeError, zlib.error:
        way.notes.append("Could not read the pictures of a browser step.")
    if omitted:
        way.notes.append(f"Skipped {omitted} changed picture {'pair' if omitted == 1 else 'pairs'} at the transfer limit.")


def image(folder: Path, key: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError
    png = _read(folder / f"{key}.png")
    if sha256(png).hexdigest() != key:
        raise ValueError
    return png


def keep(back: Path, state: Path, folder: Path, ways: Sequence[Way]) -> None:
    from harness_core import files
    from harness_core.errors import HarnessError

    try:
        dest = files.ensure_private_dir(folder, base=state)
        for key in {k for w in ways for pair in w.pictures for k in pair["keys"]}:
            files.atomic_write(dest / f"{key}.png", image(back, key), replace=False)
    except HarnessError, OSError, ValueError, KeyError, TypeError:
        for way in ways:
            if way.pictures:
                way.pictures.clear()
                way.notes.append("Could not keep the browser pictures.")
