"""Per-occurrence evidence for local decisions. All inputs are synthetic."""

import hashlib
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from harness_core import leak
from harness_core.leak import model


def png(note: bytes = b"") -> bytes:
    def chunk(name: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + name
            + data
            + struct.pack(">I", zlib.crc32(name + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + (chunk(b"tEXt", b"Comment\0" + note) if note else b"")
        + chunk(b"IDAT", zlib.compress(b"\0\xff\xff\xff"))
        + chunk(b"IEND", b"")
    )


def evidence(key: bytes = b"x") -> model.Evidence:
    return model.Evidence(hashlib.sha256(key).digest())


def test_match_is_private_and_tracks_value_across_edits() -> None:
    rule = leak.Ruleset.local(leak.Denylist.parse("re:example[0-9]+"))

    def digest(text: str, key: bytes = b"x") -> str:
        records = evidence(key)
        result = leak.scan_text(rule, text, evidence=records)
        assert len(records.matches) == len(result.hits) == 1
        match = records.matches[0]
        assert match.hit == result.hits[0]
        assert "example" not in repr(records) + repr(match)
        assert match.value not in repr(match) + repr(result)
        return match.value

    a = digest("example42")
    assert a == digest("other\nexample42 edited\n")
    assert a != digest("example43") and a != digest("example42", b"y")


@pytest.mark.parametrize(
    ("path", "data", "allowed"),
    [
        ("example.PNG", png(), True),
        ("example.jpg", png(), False),
        ("example.pdf", b"%PDF-1.6\n%%EOF\n", False),
        ("example.txt", b"%PDF-1.6\n%%EOF\n", False),
        ("example.exe", b"MZ\0\0", False),
        ("example.png", b"plain text", False),
        ("example.png", b"\x89PNG\r\n\x1a\n", False),
        ("example.png", b"SQLite format 3\0" + bytes(256), False),
        ("example.gif", b"GIF89a" + bytes(16), True),
        ("example.ico", b"\0\0\1\0\1\0" + bytes(18), True),
        ("example.woff2", b"wOF2" + bytes(50), True),
        ("example.flac", b"fLaC" + bytes(44), True),
        ("example.webm", b"\x1aE\xdf\xa3\0webm" + bytes(32), True),
        ("example.mp4", b"\0\0\0\x18ftypisom" + bytes(32), True),
        ("example.zip", b"PK\5\6" + bytes(18), False),
    ],
    ids=lambda v: "data" if isinstance(v, bytes) else str(v),
)
def test_media_policy(path: str, data: bytes, allowed: bool, tmp_path: Path) -> None:
    (tmp_path / path).write_bytes(data)
    rs = leak.Ruleset.local(classes=leak.PRODUCT)
    records = evidence()
    assert leak.scan_tree(rs, tmp_path, evidence=records).ok == allowed
    if allowed:
        assert not leak.scan_tree(leak.Ruleset.local(), tmp_path).ok


def test_binary_approval_requires_all_bytes_and_metadata_stays_checked(
    tmp_path: Path,
) -> None:
    rule = leak.Ruleset.local(
        leak.Denylist.parse("acme & example"), classes=leak.PRODUCT
    )
    values: set[str] = set()
    for note in (b"acme & example", b"acme & example more"):
        (tmp_path / "example.png").write_bytes(png(note))
        records = evidence()
        result = leak.scan_tree(rule, tmp_path, evidence=records)
        assert [item.pattern_id for item in result.hits] == ["denylist:L1"]
        values.add(records.matches[0].value)
    assert len(values) == 2


def test_compiled_header_and_ordinary_text(tmp_path: Path) -> None:
    rs = leak.Ruleset.local(classes=leak.PRODUCT)
    item = tmp_path / "example.txt"
    item.write_bytes(b"\x7fELF" + b"example" * 10)
    assert not leak.scan_tree(rs, tmp_path, evidence=evidence()).ok
    item.write_text("BMP format is a picture format")
    assert leak.scan_tree(rs, tmp_path, evidence=evidence()).ok


@pytest.mark.parametrize("operation", ["unseen", "record"])
def test_failed_optional_cache_still_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from harness_core.leak.cache import ScanCache
    from harness_core.leak.repository import git

    tmp_path.chmod(0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    git(
        tmp_path,
        "init",
        "-q",
        env={
            "HOME": str(tmp_path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TEMPLATE_DIR": str(tmp_path / "empty"),
        },
    )
    digest = (
        git(tmp_path, "hash-object", "-w", "--stdin", data=b"example").decode().strip()
    )

    def unavailable(*args: object) -> None:
        raise leak.LeakError("leak_cache_unavailable", rule="G.2")

    monkeypatch.setattr(ScanCache, operation, unavailable)
    with ScanCache.open(tmp_path / "cache") as cache:
        for literal in ("other", "example"):
            rs = leak.Ruleset.local(leak.Denylist.parse(literal))
            result = leak.scan_git(
                rs,
                tmp_path,
                blobs=[leak.BlobRef("one", digest)],
                cache=cache,
                evidence=evidence(),
            )
            assert result.ok == (literal == "other")


def test_product_media_cache_requires_clean_content_and_matching_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.leak.cache import ScanCache
    from harness_core.leak.repository import git
    from harness_core.leak.scan import Scanner

    tmp_path.chmod(0o700)
    for k, v in (
        ("HOME", str(tmp_path)),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_CONFIG_GLOBAL", "/dev/null"),
        ("GIT_TEMPLATE_DIR", str(tmp_path / "empty")),
    ):
        monkeypatch.setenv(k, v)
    git(tmp_path, "init", "-q")
    data = png(b"acme & example")
    sha = git(tmp_path, "hash-object", "-w", "--stdin", data=data).decode().strip()
    plain = (
        git(tmp_path, "hash-object", "-w", "--stdin", data=b"notes").decode().strip()
    )
    rule = leak.Ruleset.local(classes=leak.PRODUCT)
    listed = leak.Ruleset.local(
        leak.Denylist.parse("acme & example"), classes=leak.PRODUCT
    )
    reads: list[int] = []
    original = Scanner.object_content

    def recorded(scanner: Scanner, *args: Any, **kwargs: Any) -> str:
        reads.append(1)
        return original(scanner, *args, **kwargs)

    monkeypatch.setattr(Scanner, "object_content", recorded)
    with ScanCache.open(tmp_path / "seen") as cache:
        sql: list[str] = []
        cache.connection.set_trace_callback(sql.append)

        def inspect(
            paths: list[str], rs: leak.Ruleset = rule, object_id: str = sha
        ) -> set[str]:
            refs = [leak.BlobRef(name, object_id) for name in paths]
            sql.clear()
            reads.clear()
            result = leak.scan_git(
                rs, tmp_path, blobs=refs, cache=cache, evidence=evidence()
            )
            return {hit.pattern_id for hit in result.hits}

        assert not inspect(["example.png"]) and len(reads) == 1 and len(sql) == 2
        assert not inspect(["other.PNG"]) and not reads and len(sql) == 1
        assert (
            inspect(["copy.png", "wrong.jpg", "noextension"]) == {"binary.not_allowed"}
            and len(reads) == 1
        )
        assert inspect([".env.png"]) == {"file.env"} and not reads
        for _ in range(2):
            assert (
                inspect(["example.png"], listed) == {"denylist:L1"} and len(reads) == 1
            )
        assert not inspect(["example.txt"], object_id=plain)
        assert inspect(["example.png"], object_id=plain) == {"binary.not_allowed"}
