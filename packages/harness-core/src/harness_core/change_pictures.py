import base64
import json
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from harness_core import machines, own_changes, parity, paths, receipts
from harness_core.errors import HarnessError
from harness_core.neighbours import Row

if TYPE_CHECKING:
    from harness_core import live

_READ = r"""
import base64, json, sys
from pathlib import Path
from harness_core import older, paths, receipts
config = paths.resolve()
repo, trees, local = json.load(sys.stdin)
root = Path(local) if local else older.repositories(config.state).get(repo)
if root is None: sys.exit("Repository unknown")
with receipts.open_db(config, root) as db:
    if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='visual_receipts'").fetchone():
        sys.exit()
    rows = db.execute('''
        SELECT tree_sha, visual_id, thread_id, captures_json FROM visual_receipts
        WHERE rowid IN (
            SELECT id FROM (
                SELECT rowid AS id, row_number() OVER (
                    PARTITION BY tree_sha, thread_id ORDER BY created_at DESC, rowid DESC
                ) AS position FROM visual_receipts
                WHERE (tree_sha, thread_id) IN (SELECT value ->> 0, value ->> 1 FROM json_each(?))
            ) WHERE position = 1
        )''', (json.dumps(trees),)).fetchall()
store = receipts.visual_proof_dir(config, root)
for tree, vid, writer, captures in rows:
    folder = store / vid
    pairs = []
    for capture in json.loads(captures):
        images = {x["kind"]:Path(x["path"]) for x in capture["screenshots"]}
        if not {"fold","before"} <= images.keys(): continue
        try:
            pair = images["before"], images["fold"]
            if folder.parent != store or any(image.resolve().parent != folder or image.suffix != ".png" for image in pair):
                raise ValueError("unexpected picture path")
            pairs.append([capture["route"], *[base64.b64encode(image.read_bytes()).decode() for image in pair]])
        except (OSError, ValueError):
            pairs.append(None)
    print(json.dumps([tree,vid,writer,pairs]))
"""


def match(history: Sequence[Row], runs: Sequence[live.Run], commits: Row, versions: dict[str, tuple[str, float]], hands: Collection[str]) -> dict[str, Row]:
    trials = [x for x in history if x.get("attempt") and x.get("pictures")]
    if not trials:
        return {}
    from harness_core import live

    releases = {(r.old, r.new, r.id, r.at): (r.new, r.seen_at) for r in runs if r.state == live.LIVE and r.seen_at}
    tips = {c: c for c in hands}
    changed = defaultdict[tuple[tuple[str, float], str], set[str]](set)
    for c in reversed(commits):
        version = versions.get(c)
        if not version:
            continue
        for file in commits[c].files:
            changed[version, file].add(tips.get(c, ""))
        if c in tips:
            for parent in commits[c].parents:
                if parent not in hands and versions.get(parent) == version and tips.setdefault(parent, tips[c]) != tips[c]:
                    tips[parent] = ""
    found: dict[str, Row] = {}
    for trial in trials:
        version = releases.get((trial["old"], trial["new"], *trial["attempt"]))
        if not version or trial["at"] > version[1]:
            continue
        for way, pairs in trial["pictures"].items():
            for pair in pairs:
                owners = {tip for file in pair["uses"] for tip in changed.get((version, file), ())}
                if len(owners) == 1 and (tip := next(iter(owners))):
                    found.setdefault(tip, dict(pair, way=way, version=version))
    return found


def _automatic(root: Path, pages: dict[str, Row], assets: dict[str, bytes]) -> None:
    if not any(row.get("picture") for row in pages.values()):
        return
    from harness_core import ways, ways_pictures

    try:
        allowed = ways.named(root).pictures
        folder = ways.picture_store(paths.resolve(), root)
    except OSError, HarnessError:
        return
    for c, row in pages.items():
        pair = row.get("picture")
        if not pair or pair["way"] not in allowed or pair["version"] != (row["version"], row["at"]) or row.get("expired"):
            continue
        try:
            old, new = (ways_pictures.image(folder, key) for key in pair["keys"])
        except OSError, ValueError:
            continue
        width, _ = receipts.png_size(old) or (0, 0)
        if not width or width != (receipts.png_size(new) or (0, 0))[0] or old == new:
            continue
        receipt = "way-" + "-".join(pair["keys"])
        earlier = row.get("earlier", {})
        if receipt == earlier.get("replaced") or (receipt == earlier.get("receipt") and earlier.get("words") != row.get("words")):
            continue
        before, fold = (f"{c[:12]}-{width}-{k}.png" for k in ("before", "fold"))
        row.update(receipt=receipt, shots=[dict(route=pair["step"], before=[(width, before)], fold=[(width, fold)])])
        assets[before], assets[fold] = old, new


def _attached(tip: str, row: Row, pairs: list[list[str] | None], assets: dict[str, bytes]) -> None:
    screens: dict[tuple[str, int], Row] = {}
    counts = Counter[tuple[str, int]]()
    for index, pair in enumerate(pairs):
        if not pair:
            row["unreadable"] = True
            continue
        route, before, fold = pair
        old, new = (base64.b64decode(encoded, validate=True) for encoded in (before, fold))
        width, _ = receipts.png_size(new) or (0, 0)
        if not width or not receipts.png_size(old):
            row["unreadable"] = True
            continue
        key = route, counts[route, width]
        counts[route, width] += 1
        shots = screens.setdefault(key, dict(route=route, before=[], fold=[]))
        for kind, picture in (("before", old), ("fold", new)):
            file = f"{tip[:12]}-{index}-{width}-{kind}.png"
            assets[file] = picture
            shots[kind].append((width, file))
    for shots in screens.values():
        shots["before"].sort()
        shots["fold"].sort()
    row["shots"] = list(screens.values())


def pictures(root: Path, pages: dict[str, Row]) -> dict[str, bytes]:
    if not pages:
        return {}
    config = paths.resolve()
    hosts = machines.load(config)
    repo = own_changes.identity(root)
    raw = parity.read(
        root,
        "cat-file",
        "--batch-check=%(objectname)",
        data="".join(f"{c}^{{tree}}\n" for c in pages).encode(),
    )
    assets: dict[str, bytes] = {}
    _automatic(root, pages, assets)
    batches = defaultdict[str, dict[tuple[str, str], str]](dict)
    for c, tree in zip(pages, raw.decode().splitlines(), strict=True):
        if tree.endswith(" missing"):
            pages[c]["missing"] = True
            continue
        if not pages[c].get("shots") and (writer := pages[c].get("writer")):
            batch = batches[pages[c]["machine"]]
            key = tree, writer[1]
            batch[key] = "" if key in batch else c
    for name, trees in batches.items():
        if name and name not in hosts:
            print(
                "No route to the machine with the pictures.",
                file=sys.stderr,
            )
            continue
        command = [sys.executable, "-I", "-B", "-c", _READ]
        if name:
            import shlex

            command = [
                *machines.reach(hosts[name]).reach,
                'export PATH=$HOME/.local/bin:$PATH; timeout -k 3 15 "$(dirname "$(readlink -f ~/.local/bin/harness)")/python" -I -B -c ' + shlex.quote(_READ),
            ]
        try:
            got = subprocess.run(
                command,
                input=json.dumps([repo, list(trees), "" if name else str(root)]),
                capture_output=True,
                text=True,
                timeout=25,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(
                f"Could not fetch pictures ({type(exc).__name__}).",
                file=sys.stderr,
            )
            continue
        for part in got.stdout.splitlines():
            tree, receipt, writer, pairs = json.loads(part)
            if not (c := trees[tree, writer]):
                continue
            pages[c]["receipt"] = receipt
            _attached(c, pages[c], pairs, assets)
    return assets
