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

    def save_command(self, argv: tuple[str, ...], names: tuple[str, ...]) -> str:
        # Private launch configuration is never included in an evidence document.
        raw = canonical([argv, names]).encode()
        require(
            leak.scan_fields(self.store.rules, list(argv[1:])).ok, "project_private"
        )
        tag = self._tag("command", raw)
        self._put(self._command(tag), raw, self.store.paths.config)
        return tag

    def command(self, tag: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        data = regular(self._command(tag), private=True)
        if data is None or self._tag("command", data.raw) != tag:
            raise HarnessError("project_recipe_changed")
        argv, names = json.loads(data.raw)
        require(
            type(argv) is list
            and bool(argv)
            and type(names) is list
            and all(type(v) is str and v for v in (*argv, *names))
        )
        return tuple(argv), tuple(names)

    def _encoded(self, value: Fact) -> tuple[bytes, str]:
        doc = {"shape": 1, "meaning": 1, "facts": value.to_dict()}
        raw = canonical(doc).encode()
        require(
            leak.scan_fields(self.store.rules, json.loads(raw)).ok, "project_private"
        )
        tag = self._tag(type(value).__name__ + "/1", raw)
        return raw, tag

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
            previous = regular(marker, private=True)
            if previous is not None:
                saved, signature = previous.raw.rsplit(b"\n", 1)
                require(
                    hmac.compare_digest(self._tag("pending", saved).encode(), signature)
                )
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
                        orphan.unlink()
            record = canonical([family.to_dict(), tag]).encode()
            files.atomic_write(
                marker, record + b"\n" + self._tag("pending", record).encode()
            )
            self._put(self.path(tag), raw, self.store.paths.state)
            yield tag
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
            return cls.from_dict(document)
        except ValueError, TypeError, HarnessError, RecursionError:
            raise HarnessError("check_shape") from None
