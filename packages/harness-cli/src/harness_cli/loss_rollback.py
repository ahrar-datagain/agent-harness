"""Recognize a restored pre-loss wheel even when the receiver predates shell checks."""

import base64
import csv
import hashlib
import json
from functools import cache
from pathlib import Path
from typing import NamedTuple

from harness_core import files, installation, paths
from harness_core.errors import HarnessError
from harness_core.skills import tree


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


class _Wheel(NamedTuple):
    revision: str
    previous: str
    feature: bool
    release: bytes
    inventory: bytes
    stable: bytes


def _wheel(site: Path) -> _Wheel:
    """The stable prefix can name a different release after either move."""
    raw = tree.read(site.parents[2] / "release.json")
    release: files.JSON = json.loads(raw)
    if not isinstance(release, dict):
        raise ValueError("invalid_release")
    revision = release.get("installed_revision")
    previous = release.get("previous_revision")
    if (
        not isinstance(revision, str)
        or not installation.REVISION.fullmatch(revision)
        or not isinstance(previous, str)
        or (previous and not installation.REVISION.fullmatch(previous))
        or previous == revision
    ):
        raise ValueError("invalid_revision")
    [record] = site.glob("harness_core-*.dist-info/RECORD")
    inventory = tree.read(record)
    # Reinstalling the identical package after a failed swap gives uv's
    # cache a fresh timestamp. Verify its exact row before excluding the time.
    stable = inventory
    name = f"{record.parent.name}/uv_cache.json,"
    if name.encode() in inventory:
        raw_cache = tree.read(record.parent / "uv_cache.json")
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw_cache).digest()).rstrip(
            b"="
        )
        row = name.encode() + b"sha256=" + digest + f",{len(raw_cache)}\n".encode()
        if inventory.splitlines(keepends=True).count(row) != 1:
            raise ValueError("invalid_cache_record")
        cache: files.JSON = json.loads(raw_cache)
        if not isinstance(cache, dict):
            raise ValueError("invalid_cache")
        cache.pop("timestamp", None)
        stable = inventory.replace(
            row, name.encode() + json.dumps(cache, sort_keys=True).encode() + b"\n"
        )
    feature = b"harness_core/loss.py," in inventory
    for name in ("loss.py", "guard/discard.py", "guard/operation.py"):
        if (site / "harness_core" / name).is_file() != feature:
            raise ValueError("inconsistent_core")
    return _Wheel(revision, previous, feature, raw, inventory, stable)


def _certify(
    proofs: dict[str, files.JSON],
    site: Path,
    wheel: _Wheel,
    issuer: str = "",
) -> bool:
    """Only feature wheels certify themselves. Never replace a mismatched receipt."""
    revision = wheel.revision
    if revision in proofs:
        pair = proofs[revision]
        if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
            raise ValueError("invalid_proof")
        issuer = pair[0]
    elif not issuer:
        return False
    if (
        not installation.REVISION.fullmatch(issuer)
        or (issuer == revision) != wheel.feature
    ):
        raise ValueError("wrong_release")
    digest = hashlib.sha256(issuer.encode() + wheel.release + wheel.stable)
    proof: files.JSON = [issuer, digest.hexdigest()]
    if revision in proofs:
        # Earlier receipts bound the unmodified RECORD including that time.
        original = hashlib.sha256(issuer.encode() + wheel.release + wheel.inventory)
        if proofs[revision] not in (proof, [issuer, original.hexdigest()]):
            raise ValueError("wheel_changed")
    else:
        inventory = _inventory(site, loss=wheel.feature)
        if inventory != wheel.inventory or wheel != _wheel(site):
            raise ValueError("wheel_changed")
        proofs[revision] = proof
    return True


def _retained(data: Path, active: str, proofs: files.JSON) -> dict[str, files.JSON]:
    if not isinstance(proofs, dict):
        raise ValueError("invalid_rollback_record")
    return {
        key: value
        for key, value in proofs.items()
        if installation.REVISION.fullmatch(key)
        and (key == active or (data / f"runtime-before-{key[:8]}").is_dir())
    }


def _restored(site: Path, state: Path) -> None:
    """An old receiver knows nothing about this hook. It does record each transition."""
    target = _wheel(site)
    revision, previous = target.revision, target.previous
    if target.feature:
        raise ValueError("missing_active_module")
    path = state / "rollback.json"
    proofs = files.read_state(path, base=state)
    if isinstance(proofs, dict) and _certify(proofs, site, target):
        return

    # A forward revert has a new ID. It must follow a release we certified.
    # An intervening no-loss release may never have received a shell call.
    data = site.parents[4]

    def transition() -> None:
        came = files.read_state(data / ".came.json", base=data)
        if (
            not previous
            or not isinstance(came, dict)
            or came.get("commit") != revision
            or came.get("old") != previous
            or _wheel(site) != target
        ):
            raise ValueError("unverified_transition")

    def advance(current: files.JSON) -> files.JSON:
        transition()
        kept = _retained(data, revision, current)
        pending: dict[str, tuple[Path, _Wheel]] = {revision: (site, target)}
        parent = previous
        while parent and parent not in pending:
            old = (
                data
                / f"runtime-before-{parent[:8]}"
                / site.relative_to(data / "runtime")
            )
            wheel = _wheel(old)
            if wheel.revision != parent:
                raise ValueError("wrong_predecessor")
            if _certify(kept, old, wheel):
                break
            if wheel.feature:
                raise ValueError("unverified_feature")
            pending[parent] = old, wheel
            parent = wheel.previous
        else:
            raise ValueError("unknown_predecessor")
        for folder, wheel in reversed(pending.values()):
            _certify(kept, folder, wheel, parent)
        transition()
        return kept

    files.update_state(path, advance, timeout_s=3)


# These definitions are part of the approved command. Keep the verifier in
# one place, even when none of this CLI is installed after a rollback.
@cache
def start() -> str:
    from inspect import getsource
    from textwrap import indent

    verify = "\n".join(
        getsource(fn)
        for fn in (_inventory, _Wheel, _wheel, _certify, _retained, _restored)
    )
    return (
        """import sys
sys.path.append(sys.argv[1])
try:
    from harness_core.loss import hook
except ModuleNotFoundError as error:
    if error.name != "harness_core.loss" or error.__traceback__.tb_next:
        raise
    import base64, csv, hashlib, json
    from pathlib import Path
    from typing import NamedTuple
    from harness_core import files, installation
    from harness_core.skills import tree
"""
        + indent(verify, "    ")
        + """
    _restored(Path(sys.argv[1]), Path(sys.argv[3]))
    print("{}")
else:
    hook()"""
    )


def remember(
    config: paths.HarnessPaths, site: Path, *, inspect_only: bool = False
) -> str:
    """Cover all selectable releases. A damaged optional target cannot disable the active check."""
    installed = installation.installed(config)
    prefix, revision, _ = installed
    if not revision or prefix is None or prefix != site.parents[2]:
        raise ValueError("release_unknown")
    data = prefix.parent.parent
    state = config.state / "loss"
    path = state / "rollback.json"
    gap = ""

    def keep(proofs: files.JSON) -> files.JSON:
        nonlocal gap
        active = _wheel(site)
        if active.revision != revision or not active.feature:
            raise ValueError("release_changed")
        kept = _retained(data, revision, proofs)
        if not _certify(kept, site, active, "" if inspect_only else revision):
            raise ValueError("missing_active_proof")
        previous = active.previous
        found = False
        for folder in data.glob("runtime-before-????????"):
            earlier = folder / site.relative_to(data / "runtime")
            try:
                wheel = _wheel(earlier)
                old = wheel.revision
                if folder.name != f"runtime-before-{old[:8]}" or (
                    old[:8] == previous[:8] and old != previous
                ):
                    raise ValueError("wrong_target")
                found |= old == previous
                issuer = old if wheel.feature else revision
                if not _certify(kept, earlier, wheel, "" if inspect_only else issuer):
                    raise ValueError("missing_proof")
            except OSError, ValueError, HarnessError, RecursionError:
                gap = "A retained release is damaged or unverified. Shell compatibility on rollback is unknown."
        if previous and not found and not gap:
            gap = "The preceding release is no longer retained. Shell compatibility on rollback is unknown."
        if installed != installation.installed(config) or active != _wheel(site):
            raise ValueError("release_changed")
        return kept

    if inspect_only:
        keep(files.read_state(path, base=state))
    else:
        config.ensure_state_dir(state)
        files.update_state(path, keep)
    return gap
