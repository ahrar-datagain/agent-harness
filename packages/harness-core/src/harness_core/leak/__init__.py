"""The leak engine (G.1-G.4): the check every exit runs before text leaves a dev's machine.

Build a `Ruleset` (`Ruleset.local` with the plaintext deny-list, or `Ruleset.ci` with the sealed one), then call a
scanner. A hit is ``{path, line, col, pattern_id}``; it never carries the matched text, and a deny-list hit is never
named, anywhere.

    rs = Ruleset.local(Denylist.load(denylist_path), allow_binary=AllowBinary.load(repo / "leak-allow-binary"))
    result = scan_text(rs, message, path="commit-msg")
    for hit in result.hits:
        print(hit.render(), "-", hit.fix())

Profiles: `STRICT` (every class; the default) and `PRODUCT` (a dev's product repositories), or any subset of
`ALL_CLASSES`. Every path is a parameter; `harness_core.paths` gives the defaults.
"""

from .allow import AllowBinary
from .archive import ArchiveLimits
from .builtins import (
    ALL_CLASSES,
    BUILTIN_DIGEST,
    NOREPLY_ROLE_ADDRESSES,
    PRODUCT,
    PROFILES,
    SCAN_IDS,
    STRICT,
    fix_hint,
)
from .cache import ScanCache
from .denylist import Denylist, Salt, SealedDenylist
from .git import scan_git, scan_identity
from .model import BlobRef, Hit, LeakError, ScanResult
from .rules import ENGINE_VERSION, Ruleset
from .scan import scan_archive, scan_fields, scan_json_text, scan_text, scan_tree

__all__ = [
    "ALL_CLASSES",
    "BUILTIN_DIGEST",
    "ENGINE_VERSION",
    "NOREPLY_ROLE_ADDRESSES",
    "PRODUCT",
    "PROFILES",
    "SCAN_IDS",
    "STRICT",
    "AllowBinary",
    "ArchiveLimits",
    "BlobRef",
    "Denylist",
    "Hit",
    "LeakError",
    "Ruleset",
    "Salt",
    "ScanCache",
    "ScanResult",
    "SealedDenylist",
    "fix_hint",
    "scan_archive",
    "scan_fields",
    "scan_git",
    "scan_identity",
    "scan_json_text",
    "scan_text",
    "scan_tree",
]
