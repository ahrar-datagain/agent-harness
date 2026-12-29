"""Before and after a changed step in a way with invented data. Pictures never go into the verdict."""

import json
import re
import shutil
import time
from collections.abc import Iterable, Mapping
from contextlib import suppress
from heapq import nlargest
from pathlib import Path
from secrets import token_hex
from typing import Any, NamedTuple

from harness_core import files, paths, ways_go
from harness_core.errors import HarnessError

KEPT_S = 3 * 86400
type Row = dict[str, Any]


class Pair(NamedTuple):
    name: str
    before: Path
    now: Path
    before_rows: tuple[int, int]
    now_rows: tuple[int, int]


def keep(back: Path, store: Path, record: Row) -> None:
    """Across retries, only ways without a pair of successful old runs are asked again."""
    try:
        offered = json.loads((back / "pictures.json").read_text())
        counts = record.setdefault("counts", {})
        counts.update(offered["counts"])
        items, added = record.setdefault("items", []), offered["items"]
        if not added:
            return
        key = record.setdefault("id", token_hex(12))
        dest = files.ensure_private_dir(store.parent / "pictures" / f"{store.stem}-{key}", base=store.parent)  # fmt: skip
        best = nlargest(ways_go.PAIRS, items + added, key=ways_go.rank)
        for row in added:
            if row in best:
                for name in ways_go.picture_names(row):
                    (back / name).rename(dest / name)
                (dest / f"{row['id']}.json").write_text(json.dumps(row.pop("rows")))
        record.update(items=best, left_out=sum(counts.values()) - len(best))
        for row in items:
            if row not in best:
                for name in ways_go.picture_names(row):
                    (dest / name).unlink(missing_ok=True)
                (dest / f"{row['id']}.json").unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError, HarnessError) as exc:
        record["error"] = f"could not keep pictures ({type(exc).__name__})"


def expire(config: paths.HarnessPaths, now: float) -> None:
    for folder in (config.state / "ways" / "pictures").glob("*/"):
        if re.fullmatch("[0-9a-f]{64}-[0-9a-f]{24}", folder.name):
            with suppress(FileNotFoundError):
                if folder.stat().st_mtime <= now - KEPT_S:
                    shutil.rmtree(folder)


def pairs(root: Path, run: Row, changes: Mapping[str, Iterable[str]], *, record: bool = True) -> dict[str, list[Pair]]:  # fmt: skip
    """All changes of this version, keyed by their tips, with their repository-relative files."""
    from harness_core import ways

    result: dict[str, list[Pair]] = {}
    data: Row = run.get("pictures", {})
    if not data.get("items") or time.time() - run["at"] >= KEPT_S:
        return result
    store = ways.record_path(paths.resolve(), root)
    folder = store.parent / "pictures" / f"{store.stem}-{paths.safe_name(data['id'], what='run')}"  # fmt: skip
    owners = {key: set(value) for key, value in changes.items()}
    previous = [one.get("owner") for one in data["items"]]
    for source in data["items"]:
        one = source if record else source.copy()
        hits = [key for key, used in owners.items() if len(owners) == 1 or not used.isdisjoint(one["uses"])]  # fmt: skip
        if len(hits) != 1:
            one["owner"] = "several changes" if hits else "no change matched"
            continue
        one["owner"] = hits[0]
        before, now = (folder / n for n in ways_go.picture_names(one))
        if before.is_file() and now.is_file():
            pair = Pair(one["name"], before, now, tuple(one["before_rows"]), tuple(one["now_rows"]))  # fmt: skip
            result.setdefault(hits[0], []).append(pair)
    if record and previous != [one["owner"] for one in data["items"]]:

        def note(state: Any) -> Any:
            for entry in reversed(state.get("runs", [])):
                if entry.get("pictures", {}).get("id") == data["id"]:
                    entry["pictures"]["items"] = data["items"]
                    break
            return state

        files.update_state(store, note)
    return result
