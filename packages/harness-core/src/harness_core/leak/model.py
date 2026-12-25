"""What a scan returns, and the leak engine's error type. Nothing here can carry a matched value."""

import hmac
from dataclasses import dataclass, field

from harness_core.errors import HarnessError

from .builtins import fix_hint


class LeakError(HarnessError):
    """A leak-engine error: a ``leak_*`` code, a rule id (``G.1``, ``G.2``, ``S10``) and integer or token detail.

    Leak errors carry no repository, tree or archive path: a folder can be named after a client.
    """


@dataclass(frozen=True, slots=True)
class Hit:
    """One finding. ``path`` is already display-safe: any path, member, ref or field segment that itself matches a
    pattern is shown as ``<redacted>``. ``line`` is 1-based; 0 means the finding is about the object itself (its path,
    a binary, an archive) and ``col`` is then a 1-based character column in the path, a 1-based byte offset in a
    binary, or 0. A deny-list hit's ``pattern_id`` is ``denylist:L<line>`` (local) or ``denylist:S<n>`` (CI): never the
    entry, never its hash."""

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
    """Hits sorted by (path, line, col, pattern id); notes are value-free sentences; stats are counters (for example the
    bytes an archive expanded to, against its limit, so the caller can alarm near the limit)."""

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
    """A git blob to scan at ``path``. ``changed`` turns on CI's substring windows for it (G.1: changed blobs only); the
    local matcher always runs its full pass."""

    path: str
    sha: str
    changed: bool = True


@dataclass(frozen=True, slots=True)
class Match:
    """One occurrence, before identical-looking redacted locations are merged."""

    hit: Hit
    source: str = field(repr=False)
    # The file, and the place in there. That is another one only for what lies in an archive.
    file: str = field(repr=False)
    path: str = field(repr=False)
    value: str = field(repr=False)
    commit: str = ""
    # That commit is a merge that has kept what one of its sides had taken out.
    brought_back: bool = False
    # The same commit found it in another file, where somebody can have approved it.
    moved: bool = False


class Evidence:
    """Private, per-scan comparison keys. Never serialize this alongside a report."""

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
