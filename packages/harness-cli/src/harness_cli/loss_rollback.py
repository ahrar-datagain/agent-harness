"""Recognize a restored pre-loss wheel even when the receiver predates shell checks."""

import base64
import csv
import hashlib
import json
from pathlib import Path

from harness_core import files, installation, paths
from harness_core.skills import tree

# Part of the approved command. The active path does no inventory work. On
# rollback only the old wheel is available, and the probe's HOME can be a
# disposable one. Use the very same library and state paths as the command.
START = """import sys
sys.path.append(sys.argv[1])
try:
    from harness_core.loss import hook
except ModuleNotFoundError as error:
    if error.name != "harness_core.loss" or error.__traceback__.tb_next:
        raise
    from hashlib import sha256
    from pathlib import Path
    from harness_core import files, installation
    site = Path(sys.argv[1])
    state = Path(sys.argv[3])
    release = site.parents[2] / "release.json"
    revision = files.read_state(release)["installed_revision"]
    evidence = files.read_state(state / "rollback.json", base=state)[revision]
    if not isinstance(evidence, list):
        raise
    successor, proof = evidence
    if not installation.REVISION.fullmatch(successor) or revision == successor:
        raise
    [record] = site.glob("harness_core-*.dist-info/RECORD")
    inventory = files.read_bytes(record)
    if not inventory or b"harness_core/loss.py," in inventory:
        raise
    if proof != sha256(successor.encode() + files.read_bytes(release) + inventory).hexdigest():
        raise
    print("{}")
else:
    hook()"""


def _inventory(site: Path, *, loss: bool) -> bytes:
    """Only certify a complete installed core wheel, never a missing line or file."""
    [record] = site.glob("harness_core-*.dist-info/RECORD")
    raw = tree.read(record)
    folder = site / "harness_core"
    actual = tree.inventory(folder, checkout=True)
    if (
        not {"__init__.py", "installation.py", "files.py", "guard/shell.py"}
        <= actual.keys()
    ):
        raise ValueError("incomplete_core")
    for name in ("loss.py", "guard/discard.py", "guard/operation.py"):
        if (name in actual) != loss:
            raise ValueError("inconsistent_core")
    try:
        rows = list(csv.reader(raw.decode().splitlines(), strict=True))
    except csv.Error as exc:
        raise ValueError("invalid_record") from exc
    metadata = {
        f"{record.parent.name}/{name}" for name in ("RECORD", "METADATA", "WHEEL")
    }
    for path, digest, size in rows:
        metadata.discard(path)
        if not path.startswith("harness_core/"):
            continue
        name = path.removeprefix("harness_core/")
        info = actual.pop(name, None)
        if info is None or str(info.st_size) != size:
            raise ValueError("inconsistent_record")
        value = tree.read(folder / name, info, digest=True)
        if digest != "sha256=" + base64.urlsafe_b64encode(value).decode().rstrip("="):
            raise ValueError("inconsistent_record")
    if actual or metadata:
        raise ValueError("incomplete_record")
    return raw


def remember(config: paths.HarnessPaths, site: Path) -> None:
    """Before publishing a command, bind the wheel we displaced to its feature successor."""
    installed = installation.installed(config)
    prefix, revision, _ = installed
    if not revision or prefix is None or prefix != site.parents[2]:
        raise ValueError("release_unknown")
    release = files.read_state(prefix / "release.json", base=prefix.parent.parent)
    if not isinstance(release, dict) or release.get("installed_revision") != revision:
        raise ValueError("release_changed")
    previous = release.get("previous_revision")
    if previous == "":
        return
    if (
        not isinstance(previous, str)
        or not installation.REVISION.fullmatch(previous)
        or previous == revision
    ):
        raise ValueError("previous_release_unknown")
    data = prefix.parent.parent
    old = data / f"runtime-before-{previous[:8]}" / prefix.name
    state = config.ensure_state_dir(config.state / "loss") / "rollback.json"

    def keep(proofs: files.JSON) -> files.JSON:
        if not isinstance(proofs, dict):
            raise ValueError("invalid_rollback_record")
        # Once a target is retired it cannot be selected again. The feature
        # release that certified it, on the other hand, need not still exist.
        kept = {
            key: value
            for key, value in proofs.items()
            if installation.REVISION.fullmatch(key)
            and (data / f"runtime-before-{key[:8]}").is_dir()
        }
        earlier = old / site.relative_to(prefix)
        raw = tree.read(old / "release.json")
        record: files.JSON = json.loads(raw)
        if not isinstance(record, dict) or record.get("installed_revision") != previous:
            raise ValueError("previous_release_changed")
        [manifest] = earlier.glob("harness_core-*.dist-info/RECORD")
        inventory = tree.read(manifest)
        had_loss = b"harness_core/loss.py," in inventory
        if had_loss != (earlier / "harness_core/loss.py").is_file():
            raise ValueError("inconsistent_previous_wheel")
        if not had_loss:
            proof = hashlib.sha256(revision.encode() + raw + inventory).hexdigest()
            # Check the actual wheel contents once per transition, across
            # every provider, account and retry of the same installation.
            if kept.get(previous) != [revision, proof]:
                _inventory(site, loss=True)
                if _inventory(earlier, loss=False) != inventory:
                    raise ValueError("previous_wheel_changed")
                kept[previous] = [revision, proof]
        if installed != installation.installed(config):
            raise ValueError("release_changed")
        return kept

    files.update_state(state, keep)
