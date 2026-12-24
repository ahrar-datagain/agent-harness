"""Sealed inputs and observations referenced by the single decision history."""

import hashlib
import hmac
import json
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from harness_core import decisions as d
from harness_core import files, leak
from harness_core.decisions.model import Fact, canonical
from harness_core.errors import HarnessError
from harness_core.project import identifier, regular


def digest(*values: object) -> str:
    return hashlib.sha256(canonical(values).encode()).hexdigest()


def require(condition: bool, code: str = "check_unverified") -> None:
    if not condition:
        raise HarnessError(code)


@dataclass
class Archives:
    store: d.DecisionStore
    _key: bytes | None = field(default=None, repr=False)
    recovered: bool = field(default=False, init=False)
    recovery_warning: bool = field(default=False, init=False)

    @property
    def key_path(self) -> Path:
        return self.store.paths.evidence_key(self.store.root.name)

    def path(self, tag: str) -> Path:
        return self.store.paths.evidence_dir(self.store.root.name) / identifier(tag)

    def _command(self, tag: str) -> Path:
        return self.store.paths.check_config_dir(self.store.root.name) / identifier(tag)

    def key(self, *, create: bool = False) -> bytes:
        if self._key is None:
            path = self.key_path
            if create:
                files.ensure_private_dir(path.parent, base=self.store.paths.config)
                if regular(path, private=True) is None:
                    files.atomic_write(path, secrets.token_bytes(32), replace=False)
            data = regular(path, private=True)
            if data is None or len(data.raw) != 32:
                raise HarnessError("check_key")
            self._key = data.raw
        return self._key

    def _tag(self, kind: str, raw: bytes) -> str:
        return hmac.digest(self.key(), kind.encode() + b"\0" + raw, "sha256").hex()

    def case(self, name: str) -> str:
        return self._tag("case", name.encode(errors="surrogatepass"))

    def _put(self, path: Path, raw: bytes, base: Path) -> None:
        files.ensure_private_dir(path.parent, base=base)
        if not files.atomic_write(path, raw, replace=False):
            prior = regular(path, private=True)
            require(prior is not None and prior.raw == raw)

    def save_command(
        self,
        argv: tuple[str, ...],
        names: tuple[str, ...],
        sources: tuple[str, ...] = (),
    ) -> str:
        # Private launch configuration is never included in an evidence document.
        raw = canonical([argv, names, sources]).encode()
        require(
            leak.scan_fields(self.store.rules, list(argv[1:])).ok, "project_private"
        )
        tag = self._tag("command", raw)
        self._put(self._command(tag), raw, self.store.paths.config)
        return tag

    def command(
        self, tag: str
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        data = regular(self._command(tag), private=True)
        if data is None or self._tag("command", data.raw) != tag:
            raise HarnessError("project_recipe_changed")
        recipe = json.loads(data.raw)
        if len(recipe) == 2:
            recipe.append([])
        argv, names, sources = recipe
        require(
            type(argv) is list
            and bool(argv)
            and type(names) is list
            and type(sources) is list
            and all(type(v) is str and v for v in (*argv, *names, *sources))
        )
        return tuple(argv), tuple(names), tuple(sources)

    def _encoded(self, value: Fact) -> tuple[bytes, str]:
        doc = {"shape": 1, "meaning": 1, "facts": value.to_dict()}
        raw = canonical(doc).encode()
        require(
            leak.scan_fields(self.store.rules, json.loads(raw)).ok, "project_private"
        )
        tag = self._tag(type(value).__name__ + "/1", raw)
        return raw, tag

    @contextmanager
    def optional_reference(self) -> Generator[None]:
        # A broken recovery hint is never authority and cannot invalidate a
        # committed receipt. Its absence matters if expiry prevents a save.
        try:
            yield
        except OSError, ValueError, HarnessError:
            self.recovery_warning = True

    def _prior_path(self, start: d.VersionRef) -> Path:
        return self.path(digest("prior-finish", start.to_dict()))

    def remember(self, start: d.VersionRef, prior: d.VersionRef) -> None:
        # A temporary recovery reference for one admission, never an index of
        # results. Its target must be authenticated again by the decision store.
        raw = canonical([start.to_dict(), prior.to_dict()]).encode()
        self._put(
            self._prior_path(start),
            raw + b"\n" + self._tag("prior", raw).encode(),
            self.store.paths.state,
        )

    def prior(self, start: d.VersionRef) -> d.VersionRef | None:
        content = regular(self._prior_path(start), private=True)
        if content is None:
            return None
        raw, _, mac = content.raw.rpartition(b"\n")
        require(hmac.compare_digest(self._tag("prior", raw).encode(), mac))
        current, prior = json.loads(raw)
        require(current == start.to_dict())
        return d.VersionRef.from_dict(prior)

    def forget(self, start: d.VersionRef) -> None:
        # harness: allow-private-unlink Prior admission pointer keyed by the start version under private evidence state.
        self._prior_path(start).unlink(missing_ok=True)

    def save(self, value: Fact) -> str:
        raw, tag = self._encoded(value)
        self._put(self.path(tag), raw, self.store.paths.state)
        return tag

    @contextmanager
    def publishing(self, value: Fact, family: d.Family) -> Generator[str]:
        """One crash marker per project, never a scan of earlier evidence.

        Each terminal has a unique invocation and family. Reap only a sealed
        object with a positively absent family, under the same writer lock.
        """
        raw, tag = self._encoded(value)
        folder = files.ensure_private_dir(
            self.path(tag).parent, base=self.store.paths.state
        )
        marker = folder / "pending"
        with files.exclusive_lock(folder / "publish.lock"):
            saved = b""
            previous = regular(marker, private=True)
            if previous is not None:
                saved, sep, signature = previous.raw.rpartition(b"\n")
                if not sep or not hmac.compare_digest(
                    self._tag("pending", saved).encode(), signature
                ):
                    # Never act on an unauthenticated reference. Keep the original
                    # bytes private for inspection, without blocking future saves.
                    marker.rename(folder / ("damaged-" + secrets.token_hex(16)))
                    self.recovered = True
                    previous = None
            if previous is not None:
                ref, old = json.loads(saved)
                prior = d.Family.from_dict(ref)
                require(prior.action == "test" and prior.kind == "observation")
                (view,) = self.store.check_many((prior,))
                require(not view.gaps, "check_store")
                if view.status == "missing":
                    orphan = self.path(old)
                    content = regular(orphan, private=True)
                    if content is not None:
                        require(
                            self._tag(type(value).__name__ + "/1", content.raw) == old
                        )
                        # harness: allow-private-unlink Sealed orphan in private evidence state under the publish lock.
                        orphan.unlink()
            record = canonical([family.to_dict(), tag]).encode()
            files.atomic_write(
                marker, record + b"\n" + self._tag("pending", record).encode()
            )
            self._put(self.path(tag), raw, self.store.paths.state)
            yield tag
            # harness: allow-private-unlink Pending marker in private evidence state under the publish lock.
            marker.unlink()

    def load[T: Fact](self, tag: str, cls: type[T]) -> T:
        data = regular(self.path(tag), private=True)
        if data is None or self._tag(cls.__name__ + "/1", data.raw) != tag:
            raise HarnessError("check_artifact")
        try:
            document = json.loads(data.raw)
            require(canonical(document).encode() == data.raw, "check_shape")
            if "shape" in document:
                require(
                    set(document) == {"shape", "meaning", "facts"}
                    and type(document["shape"]) is int
                    and type(document["meaning"]) is int
                    and document["shape"] == document["meaning"] == 1,
                    "check_shape",
                )
                document = document["facts"]
            elif (
                cls.__name__ == "Measurement"
                and "left_count" not in document
                and "remaining" not in document
            ):
                # The initial local format has a cleanup flag only. A missing
                # count must not turn into a reported count of zero.
                document.update(left_count=0, remaining=0, cleanup=False)
            # Old signed records can still be displayed. Missing inventories
            # cannot be treated as an approval of an empty hook list.
            if cls.__name__ == "Plan" and "hook_files" not in document:
                document.update(hook_files=None, approved_commit=None)
            elif cls.__name__ == "Measurement" and "hook_files" not in document:
                document.update(hook_files=None)
            return cls.from_dict(document)
        except ValueError, TypeError, HarnessError, RecursionError:
            raise HarnessError("check_shape") from None
