"""Read only the paired pictures of these Git trees on each writer's machine, in one visit."""

import base64
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from harness_core import machines, own_changes, parity, paths, receipts
from harness_core.neighbours import Row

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
        SELECT tree_sha, visual_id, captures_json FROM visual_receipts
        WHERE tree_sha IN (SELECT value FROM json_each(?))
        ORDER BY created_at DESC, rowid DESC''', (json.dumps(trees),)).fetchall()
seen = set()
for tree, vid, captures in rows:
    if tree in seen: continue
    seen.add(tree)
    folder = receipts.visual_proof_dir(config, root) / vid
    for capture in json.loads(captures):
        images = {x["kind"]:Path(x["path"]) for x in capture["screenshots"]}
        if not {"fold","before"} <= images.keys(): continue
        for key in ("before","fold"):
            image = images[key]
            if image.resolve().parent != folder or image.suffix != ".png":
                raise ValueError("unexpected picture path")
            print(json.dumps([tree,vid,capture["route"],key,base64.b64encode(image.read_bytes()).decode()]))
"""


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
    batches = defaultdict[str, dict[str, str]](dict)
    for c, tree in zip(pages, raw.decode().splitlines(), strict=True):
        if tree.endswith(" missing"):
            pages[c]["missing"] = True
            continue
        batches[pages[c]["machine"]][tree] = c
    assets: dict[str, bytes] = {}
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
                'export PATH=$HOME/.local/bin:$PATH; timeout -k 3 15 "$(dirname "$(readlink -f ~/.local/bin/harness)")/python" -I -B -c '
                + shlex.quote(_READ),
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
            tree, receipt, route, kind, data = json.loads(part)
            c = trees[tree]
            pages[c]["receipt"] = receipt
            both = pages[c].setdefault("shots", dict(route=route, fold=[], before=[]))
            if route != both["route"]:
                continue
            png = base64.b64decode(data, validate=True)
            width, _ = receipts.png_size(png) or (0, 0)
            if not width or not re.fullmatch("fold|before", kind):
                raise ValueError("Invalid picture")
            file = f"{c[:12]}-{width}-{kind}.png"
            assets[file] = png
            both[kind].append((width, file))
            both[kind].sort()
    return assets
