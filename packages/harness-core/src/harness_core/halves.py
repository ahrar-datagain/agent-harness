from __future__ import annotations

import hashlib


def with_it(part: str, key: str) -> bool:
    return hashlib.sha256(f"{part}\n{key}".encode()).digest()[0] % 2 == 0
