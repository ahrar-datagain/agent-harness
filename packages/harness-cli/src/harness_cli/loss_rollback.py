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
    artifact: bytes

    def legacy(self, issuer: str) -> tuple[str, str]:
        """The first reader requires the raw RECORD. The next accepts either."""
        prefix = issuer.encode() + self.release
        return (
            hashlib.sha256(prefix + self.inventory).hexdigest(),
            hashlib.sha256(prefix + self.stable).hexdigest(),
        )

    def seal(self, issuer: str, digest: str) -> str:
        """Bind the frozen reader's pair to the artifact in the same atomic write."""
        return hashlib.sha256(
            issuer.encode() + digest.encode() + self.artifact
        ).hexdigest()


def _unique(items: list[tuple[str, files.JSON]]) -> dict[str, files.JSON]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate_field")
    return fields


def _row(name: str, content: bytes) -> bytes:
    value = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
    return name.encode() + b",sha256=" + value + f",{len(content)}\n".encode()


def _wheel(site: Path) -> _Wheel:
    """The stable prefix can name a different release after either move."""
    raw = tree.read(site.parents[2] / "release.json")
    release: files.JSON = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(release, dict):
        raise ValueError("invalid_release")
    revision = release.get("installed_revision")
    previous = release.pop("previous_revision", None)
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
    name = f"{record.parent.name}/uv_cache.json"
    if name.encode() + b"," in inventory:
        raw_cache = tree.read(record.parent / "uv_cache.json")
        row = _row(name, raw_cache)
        if inventory.splitlines(keepends=True).count(row) != 1:
            raise ValueError("invalid_cache_record")
        cache: files.JSON = json.loads(raw_cache, object_pairs_hook=_unique)
        if not isinstance(cache, dict):
            raise ValueError("invalid_cache")
        cache.pop("timestamp", None)
        stable = inventory.replace(
            row,
            name.encode()
            + b","
            + json.dumps(cache, sort_keys=True, allow_nan=False).encode()
            + b"\n",
        )
    feature = b"harness_core/loss.py," in inventory
    for name in ("loss.py", "guard/discard.py", "guard/operation.py"):
        module = site / "harness_core" / name
        if module.is_file() != feature:
            raise ValueError("inconsistent_core")
        if (
            feature
            and inventory.count(_row(f"harness_core/{name}", tree.read(module))) != 1
        ):
            raise ValueError("inconsistent_core")
    # The receiver writes previous_revision at take time. Everything else
    # in the release record, including the full installed ID, belongs to the build.
    identity = json.dumps(release, sort_keys=True, allow_nan=False).encode()
    artifact = hashlib.sha256(identity + stable).digest()
    return _Wheel(revision, previous, feature, raw, inventory, stable, artifact)


def _verify(site: Path, wheel: _Wheel) -> None:
    if _inventory(site, loss=wheel.feature) != wheel.inventory or _wheel(site) != wheel:
        raise ValueError("wheel_changed")


def _before(site: Path, revision: str) -> Path:
    data = site.parents[4]
    return data / f"runtime-before-{revision[:8]}" / site.relative_to(data / "runtime")


def _certify(
    proofs: dict[str, files.JSON],
    site: Path,
    wheel: _Wheel,
    issuer: str = "",
    *,
    active: bool = False,
    cached_only: bool = False,
) -> bool:
    """Upgrade only exact legacy evidence. A changed pair needs a proven retake."""
    revision = wheel.revision
    key = f"artifact:{revision}"
    digest = None
    if revision in proofs:
        pair = proofs[revision]
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not isinstance(pair[0], str)
            or not isinstance(pair[1], str)
        ):
            raise ValueError("invalid_proof")
        issuer, digest = pair[0], pair[1]
        if key in proofs and proofs[key] != wheel.seal(issuer, digest):
            raise ValueError("wheel_changed")
    elif key in proofs:
        raise ValueError("missing_proof")
    elif not issuer:
        return False
    if (
        not installation.REVISION.fullmatch(issuer)
        or (issuer == revision) != wheel.feature
    ):
        raise ValueError("wrong_release")
    raw, stable = wheel.legacy(issuer)
    if key in proofs and digest in (raw, stable):
        return True
    if cached_only:
        return False
    retake = digest is not None and digest not in (raw, stable)
    if retake and not active:
        raise ValueError("wheel_changed")
    if active and (retake or digest is None):
        # take leaves the previous copy of this same ID beside runtime.
        # A legacy digest cannot be normalized after the fact. Match it
        # against that actual copy, never a guessed predecessor or time.
        shadow = _before(site, revision)
        if (retake and key not in proofs) or shadow.parents[3].exists():
            earlier = _wheel(shadow)
            if earlier.artifact != wheel.artifact:
                raise ValueError("wheel_changed")
            if digest is None and earlier.previous != wheel.previous:
                raise ValueError("missing_proof")
            if retake and key not in proofs and digest not in earlier.legacy(issuer):
                raise ValueError("wheel_changed")
            _verify(shadow, earlier)
    _verify(site, wheel)
    if retake:
        _transition(proofs, site, wheel)
    digest = stable if wheel.feature else raw
    proofs[revision] = [issuer, digest]
    proofs[key] = wheel.seal(issuer, digest)
    return True


def _retained(data: Path, active: str, proofs: files.JSON) -> dict[str, files.JSON]:
    if not isinstance(proofs, dict):
        raise ValueError("invalid_rollback_record")
    kept: dict[str, files.JSON] = {}
    for key, value in proofs.items():
        revision = key.removeprefix("artifact:")
        if not installation.REVISION.fullmatch(revision):
            raise ValueError("invalid_rollback_record")
        if revision == active or (data / f"runtime-before-{revision[:8]}").is_dir():
            kept[key] = value
    return kept


def _transition(proofs: dict[str, files.JSON], site: Path, target: _Wheel) -> None:
    """Require the receiver's actual edge and an intact chain back to a known wheel."""
    data = site.parents[4]

    def check() -> None:
        came = files.read_state(data / ".came.json", base=data)
        if (
            not target.previous
            or not isinstance(came, dict)
            or came.get("commit") != target.revision
            or came.get("old") != target.previous
            or _wheel(site) != target
        ):
            raise ValueError("unverified_transition")

    check()
    # An intervening no-loss release may never have received a shell call.
    pending: dict[str, tuple[Path, _Wheel]] = {}
    parent = target.previous
    while parent and parent != target.revision and parent not in pending:
        old = _before(site, parent)
        wheel = _wheel(old)
        if wheel.revision != parent:
            raise ValueError("wrong_predecessor")
        if _certify(proofs, old, wheel):
            _verify(old, wheel)
            break
        if wheel.feature:
            raise ValueError("unverified_feature")
        pending[parent] = old, wheel
        parent = wheel.previous
    else:
        raise ValueError("unknown_predecessor")
    for folder, wheel in reversed(pending.values()):
        _certify(proofs, folder, wheel, parent)
    if target.revision not in proofs:
        _certify(proofs, site, target, parent, active=True)
    check()


def _restored(site: Path, state: Path) -> None:
    """Old receivers do not know the hook, but record each transition."""
    target = _wheel(site)
    revision = target.revision
    if target.feature:
        raise ValueError("missing_active_module")
    path = state / "rollback.json"
    proofs = files.read_state(path, base=state)
    if isinstance(proofs, dict) and _certify(proofs, site, target, cached_only=True):
        return

    def advance(current: files.JSON) -> files.JSON:
        kept = _retained(site.parents[4], revision, current)
        if _wheel(site) != target:
            raise ValueError("release_changed")
        if not _certify(kept, site, target, active=True):
            _transition(kept, site, target)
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
        for fn in (
            _inventory,
            _Wheel,
            _unique,
            _row,
            _wheel,
            _verify,
            _before,
            _certify,
            _retained,
            _transition,
            _restored,
        )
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

        def certify(
            folder: Path, wheel: _Wheel, issuer: str, *, current: bool = False
        ) -> bool:
            # Installed files can change while RECORD still matches. The
            # frozen verifier already checks every file on a cache miss.
            if _certify(kept, folder, wheel, cached_only=True):
                _verify(folder, wheel)
                return True
            return _certify(
                kept, folder, wheel, "" if inspect_only else issuer, active=current
            )

        try:
            if not certify(site, active, revision, current=True):
                raise ValueError("missing_active_proof")
        except ValueError as exc:
            if str(exc) in ("incomplete_core", "incomplete_record", "invalid_record"):
                raise ValueError("inconsistent_record") from exc
            raise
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
                if old == revision:
                    # A retake leaves this shadow until the next swap. It
                    # cannot be selected by back or supersede the active proof.
                    if wheel.artifact != active.artifact:
                        raise ValueError("wrong_target")
                    _verify(earlier, wheel)
                    continue
                found |= old == previous
                issuer = old if wheel.feature else revision
                if not certify(earlier, wheel, issuer):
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
