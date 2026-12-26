"""A program from the network that has to be, to the bit, the one that was tried here: the one place that fetches such a file."""

import hashlib
import shutil
import urllib.request
from pathlib import Path


def genuine(address: str, to: Path, kind: str, digest: str) -> bool:
    """Whether what came is that file. An `OSError` if nothing came. Nobody may open it before the answer."""
    with urllib.request.urlopen(address, timeout=60) as answer, to.open("wb") as file:
        shutil.copyfileobj(answer, file)
    with to.open("rb") as raw:
        return hashlib.file_digest(raw, kind).hexdigest() == digest
