"""Product binary decisions. A suffix alone never grants an exception."""

from pathlib import PurePosixPath

_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "jpg jpeg jpe jfif"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"BM", "bmp"),
    (b"II*\x00", "tiff tif"),
    (b"MM\x00*", "tiff tif"),
    (b"\x00\x00\x01\x00", "ico"),
    (b"\x00\x00\x02\x00", "cur"),
    (b"icns", "icns"),
    (b"wOFF", "woff"),
    (b"wOF2", "woff2"),
    (b"OTTO", "otf"),
    (b"\0\1\0\0", "ttf"),
    (b"ttcf", "ttc"),
    (b"fLaC", "flac"),
    (b"ID3", "mp3"),
    (b"OggS", "ogg oga opus ogv"),
    (b"FORM", "aif aiff"),
    (b"MThd", "mid midi"),
)
_MEDIA = frozenset(" ".join(s for _, s in _MAGIC).split()) | frozenset(
    "png apng avif heic heif webp wav avi mp4 mov m4v m4a webm mkv aac".split()
)


def signature(head: bytes) -> str:
    """Return possible suffixes, or an empty string for other formats."""
    if len(head) < 12:
        return ""
    if head.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") and len(head) >= 33:
        return "png apng"
    if head.startswith(b"RIFF"):
        return {b"WEBP": "webp", b"WAVE": "wav", b"AVI ": "avi"}.get(head[8:12], "")
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"hevc"):
            return "heic heif"
        if brand in (b"M4A ", b"M4B "):
            return "m4a"
        if brand == b"qt  ":
            return "mov"
        if brand.startswith((b"iso", b"mp4", b"M4V", b"avc", b"dash")):
            return "mp4 m4v"
        return ""
    if head.startswith(b"\x1aE\xdf\xa3"):
        return (
            "webm"
            if b"webm" in head[:256]
            else "mkv"
            if b"matroska" in head[:256]
            else ""
        )
    if head[0] == 255 and head[1] & 0xE0 == 0xE0:
        return "aac" if head[1] & 0xF6 == 0xF0 else "mp3" if head[1] & 6 == 2 else ""
    return next((suffix for magic, suffix in _MAGIC if head.startswith(magic)), "")


def binary_path(path: str) -> bool:
    return suffix(path) in _MEDIA or suffix(path) in {
        "pdf",
        "zip",
        "rar",
        "7z",
        "tar",
        "gz",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "ppt",
        "pptx",
        "odt",
        "ods",
        "exe",
        "dll",
        "o",
        "so",
        "dylib",
        "class",
        "wasm",
        "db",
        "sqlite",
        "sqlite3",
        "dump",
    }


def suffix(path: str) -> str:
    return PurePosixPath(path).suffix[1:].lower()
