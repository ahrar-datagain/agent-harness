import hmac
from dataclasses import dataclass, field

from harness_core.errors import HarnessError

from .builtins import fix_hint


class LeakError(HarnessError):
    pass


@dataclass(frozen=True, slots=True)
class Hit:
    path: str
    line: int
    col: int
    pattern_id: str

    @property
    def is_denylist(self) -> bool:
        return self.pattern_id.startswith("denylist:")

    def render(self) -> str:
        where = f"{self.path}:{self.line}:{self.col}"
        if self.is_denylist:
            return f"denylist hit at {where} ({self.pattern_id})"
        return f"{self.pattern_id} at {where}"

    def fix(self) -> str:
        return fix_hint(self.pattern_id)


@dataclass(frozen=True, slots=True)
class ScanResult:
    hits: tuple[Hit, ...]
    notes: tuple[str, ...] = ()
    stats: tuple[tuple[str, int], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.hits

    def stat(self, name: str) -> int:
        return dict(self.stats).get(name, 0)


@dataclass(frozen=True, slots=True)
class BlobRef:
    path: str
    sha: str
    changed: bool = True


@dataclass(frozen=True, slots=True)
class Match:
    hit: Hit
    source: str = field(repr=False)
    file: str = field(repr=False)
    path: str = field(repr=False)
    value: str = field(repr=False)
    commit: str = ""
    brought_back: bool = False
    moved: bool = False


class Evidence:
    def __init__(self, key: bytes):
        self._key = key
        self.matches: list[Match] = []

    def token(self, *parts: str) -> str:
        mac = hmac.new(self._key, digestmod="sha256")
        for part in parts:
            raw = part.encode("utf-8", "surrogatepass")
            mac.update(len(raw).to_bytes(8))
            mac.update(raw)
        return mac.hexdigest()
