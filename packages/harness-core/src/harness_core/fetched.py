import hashlib
import shutil
import urllib.request
from pathlib import Path


def genuine(address: str, to: Path, kind: str, digest: str) -> bool:
    with urllib.request.urlopen(address, timeout=60) as answer, to.open("wb") as file:
        shutil.copyfileobj(answer, file)
    with to.open("rb") as raw:
        return hashlib.file_digest(raw, kind).hexdigest() == digest
