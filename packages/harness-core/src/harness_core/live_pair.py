import re
from collections.abc import Collection, Mapping
from pathlib import Path

from harness_core import parity


def squashes(root: Path, recorded: Mapping[str, str], reachable: Collection[str]) -> dict[str, str]:
    pairs = {tip: commit for tip, commit in recorded.items() if commit in reachable and re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip)}
    if not pairs:
        return {}
    ids = {*pairs, *pairs.values()}
    query = "".join(f"{oid}^{{tree}}\n" for oid in ids)
    raw = parity.read(root, "cat-file", "--batch-check=%(objecttype) %(objectname)", data=query.encode())
    trees = dict(zip(ids, raw.splitlines(), strict=True))
    return {tip: commit for tip, commit in pairs.items() if trees[tip].startswith(b"tree ") and trees[tip] == trees[commit]}
