"""Text, field, tree and archive scanners, across the data states the engine meets. Values are planted at test time."""

import gzip
import hashlib
import io
import os
import random
import secrets
import signal
import stat
import string
import tarfile
import tempfile
import zipfile
from pathlib import Path

import pytest

from harness_core.leak import (
    AllowBinary,
    ArchiveLimits,
    Denylist,
    LeakError,
    Ruleset,
    ScanResult,
    scan_archive,
    scan_fields,
    scan_json_text,
    scan_text,
    scan_tree,
)
from harness_core.leak.archive import ArchiveRun
from harness_core.leak.scan import Scanner, Sink
from harness_core.leak.text import OVERLAP_BYTES, SEGMENT_BYTES

R = random.Random(secrets.randbits(64))
H = "/" + "home"


def word(n: int = 8) -> str:
    return "".join(R.choice(string.ascii_lowercase) for _ in range(n))


def token() -> str:
    return (
        "gh"
        + "p_"
        + "".join(R.choice(string.ascii_letters + string.digits) for _ in range(36))
    )


def ids(result: ScanResult) -> set[tuple[str, int, int, str]]:
    return {(h.path, h.line, h.col, h.pattern_id) for h in result.hits}


# --- text --------------------------------------------------------------------------------------------------------------


def test_long_line_windows_keep_columns_and_lose_nothing_at_a_seam() -> None:
    secret = token()
    for offset in (
        SEGMENT_BYTES - 10,
        SEGMENT_BYTES - OVERLAP_BYTES + 5,
        3 * SEGMENT_BYTES // 2,
    ):
        text = "a" * offset + " " + secret + " " + "b" * 100 + "\n"
        hits = ids(scan_text(Ruleset.local(), text, path="t"))
        assert ("t", 1, offset + 2, "token.github") in hits, offset


def test_many_lines_keep_line_numbers_across_segments() -> None:
    secret = token()
    lines = ["x" * 70] * 40000
    lines[30000] = "  " + secret
    hits = ids(scan_text(Ruleset.local(), "\n".join(lines) + "\n", path="t"))
    assert hits == {("t", 30001, 3, "token.github")}


def test_non_utf8_text_is_decoded_not_skipped() -> None:
    name = word(6)
    rs = Ruleset.local(Denylist.parse(name + "é\n"))
    data = b"caf\xe9 " + name.encode() + b"\xe9 end\n"  # latin-1, not UTF-8
    assert [h.pattern_id for h in scan_text(rs, data).hits] == ["denylist:L1"]


def test_utf16_with_bom_is_text() -> None:
    secret = token()
    data = ("line\n" + secret + "\n").encode("utf-16")
    assert {(h.line, h.pattern_id) for h in scan_text(Ruleset.local(), data).hits} == {
        (2, "token.github")
    }


def test_binary_strings_are_scanned_with_byte_offsets() -> None:
    secret = token().encode()
    data = b"\x00\x01\x02" * 100 + secret + b"\x00\xff" * 50
    hits = scan_text(Ruleset.local(), data, path="blob").hits
    assert {(h.line, h.col, h.pattern_id) for h in hits} == {(0, 301, "token.github")}


def test_sqlite_store_refused_even_when_allowed(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "icon.png").write_bytes(
        b"SQLite format 3\x00" + b"\x00" * 100
    )
    rs = Ruleset.local(
        allow_binary=AllowBinary.parse("assets/*.png icons for the docs\n")
    )
    assert {h.pattern_id for h in scan_tree(rs, tmp_path).hits} == {"binary.store"}


# --- fields ------------------------------------------------------------------------------------------------------------


def test_fields_point_at_the_field_and_its_line() -> None:
    secret = token()
    doc = {
        "summary": "ok",
        "description": "line one\nline two " + secret,
        "labels": ["a", "b", secret],
        "custom": {"n": 3, "flag": True, "none": None},
    }
    hits = ids(scan_fields(Ruleset.local(), doc, path="ticket"))
    assert hits == {
        ("ticket/description", 2, 10, "token.github"),
        ("ticket/labels/2", 1, 1, "token.github"),
    }


def test_fields_keys_are_scanned_and_redacted_in_the_location() -> None:
    name = word(9)
    rs = Ruleset.local(Denylist.parse(name + "\n"))
    hits = scan_fields(rs, {"custom": {f"{name}-field": "v"}}, path="ticket").hits
    assert {(h.path, h.pattern_id) for h in hits} == {
        ("ticket/custom/<redacted>#key", "denylist:L1")
    }


def test_fields_refuse_what_they_cannot_read() -> None:
    with pytest.raises(LeakError) as err:
        scan_fields(Ruleset.local(), {"x": object()})  # pyright: ignore[reportArgumentType]
    assert err.value.code == "leak_fields_bad_type"
    with pytest.raises(LeakError) as err:
        scan_json_text(Ruleset.local(), "{not json " + token())
    assert err.value.code == "leak_fields_not_json"
    assert token()[:6] not in str(err.value)


# --- tree --------------------------------------------------------------------------------------------------------------


def test_tree_paths_links_specials_and_binaries(tmp_path: Path) -> None:
    name = word(8)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(token())  # .git is never scanned
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("ok = 1\n" + "key = 2\n")
    (tmp_path / "src" / "b.py").write_text(f"see {H}/{name}/notes\n")
    (tmp_path / ".env").write_text("X=1\n")
    os.symlink(f"{H}/{name}/target", tmp_path / "link")
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "img.png").write_bytes(b"\x89PNG\x00\x00" + b"\x00" * 50)
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "logo.png").write_bytes(b"\x89PNG\x00\x00" + b"\x00" * 50)
    rs = Ruleset.local(allow_binary=AllowBinary.parse("assets/*.png the logo\n"))
    assert ids(scan_tree(rs, tmp_path)) == {
        (".env", 0, 0, "file.env"),
        ("img.png", 0, 0, "binary.not_allowed"),
        ("link", 1, 1, "path.home"),
        ("pipe", 0, 0, "scan.not_regular"),
        ("src/b.py", 1, 5, "path.home"),
    }
    assert ids(scan_tree(rs, tmp_path, paths=["src", "img.png"])) == {
        ("img.png", 0, 0, "binary.not_allowed"),
        ("src/b.py", 1, 5, "path.home"),
    }
    with pytest.raises(LeakError):
        scan_tree(rs, tmp_path, paths=["../outside"])


def test_tree_unreadable_file_is_a_finding(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    f = tmp_path / "locked.txt"
    f.write_text("x")
    f.chmod(0)
    try:
        assert ids(scan_tree(Ruleset.local(), tmp_path)) == {
            ("locked.txt", 0, 0, "scan.unreadable")
        }
    finally:
        f.chmod(0o600)


@pytest.mark.parametrize(
    "line",
    [
        "*.png no path",
        "assets/* no extension",
        "assets/*.png",
        "/abs/x.png why",
        "a/../x.png why",
        "a/x.p?g why",
    ],
)
def test_allow_binary_bad_lines(line: str) -> None:
    with pytest.raises(LeakError) as err:
        AllowBinary.parse("# header\n" + line + "\n")
    assert (
        err.value.code == "leak_allow_binary_bad_line"
        and err.value.detail.get("line") == 2
    )


# --- archives ----------------------------------------------------------------------------------------------------------


def tar_bytes(
    members: dict[str, bytes], *, uname: str = "", compress: bool = True
) -> bytes:
    buf = io.BytesIO()
    tf = (
        tarfile.open(fileobj=buf, mode="w:gz")
        if compress
        else tarfile.open(fileobj=buf, mode="w")
    )
    with tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.uname = uname
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def zip_bytes(members: dict[str, bytes], *, comment: bytes = b"") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
        zf.comment = comment
    return buf.getvalue()


def test_nested_archives_metadata_and_locations(tmp_path: Path) -> None:
    name = word(9)
    rs = Ruleset.local(Denylist.parse(name + "\n"))
    inner = zip_bytes(
        {"pkg/secret.txt": b"x " + token().encode() + b"\n"},
        comment=f"by {name}".encode(),
    )
    outer = tar_bytes({"dist/inner.zip": inner, "dist/ok.txt": b"fine\n"}, uname=name)
    gz = gzip.compress(b"plain text " + token().encode() + b"\n")
    path = tmp_path / "bundle.tar.gz"
    path.write_bytes(outer)
    hits = ids(scan_archive(rs, path, path="bundle.tar.gz"))
    assert ("bundle.tar.gz!dist/inner.zip!pkg/secret.txt", 1, 3, "token.github") in hits
    assert ("bundle.tar.gz!dist/inner.zip#comment", 1, 4, "denylist:L1") in hits
    assert ("bundle.tar.gz!dist/inner.zip#uname", 1, 1, "denylist:L1") in hits
    assert ("bundle.tar.gz!dist/ok.txt#uname", 1, 1, "denylist:L1") in hits
    assert ids(scan_archive(rs, gz, path="notes.gz")) == {
        ("notes.gz", 1, 12, "token.github")
    }


def test_gzip_header_name_is_scanned() -> None:
    name = word(9)
    rs = Ruleset.local(Denylist.parse(name + "\n"))
    buf = io.BytesIO()
    with gzip.GzipFile(filename=f"{name}.txt", mode="wb", fileobj=buf) as g:
        g.write(b"hello\n")
    assert ids(scan_archive(rs, buf.getvalue(), path="a.gz")) == {
        ("a.gz#gzip-name", 1, 1, "denylist:L1")
    }


def test_encrypted_and_unsupported_members_are_refused() -> None:
    data = bytearray(zip_bytes({"a.txt": b"hello"}))
    # Set the "encrypted" flag bit in the local and central headers.
    data[6] |= 1
    central = data.rfind(b"PK\x01\x02")
    data[central + 8] |= 1
    assert {
        h.pattern_id for h in scan_archive(Ruleset.local(), bytes(data), path="z").hits
    } == {"scan.encrypted"}
    odd = bytearray(zip_bytes({"a.txt": b"hello"}))
    odd[8] = 99  # an unknown compression method
    odd[odd.rfind(b"PK\x01\x02") + 10] = 99
    assert {
        h.pattern_id for h in scan_archive(Ruleset.local(), bytes(odd), path="z").hits
    } == {"scan.unsupported"}
    broken = zip_bytes({"a.txt": b"hello" * 100})[:60]
    assert {
        h.pattern_id for h in scan_archive(Ruleset.local(), broken, path="z").hits
    } == {"scan.unreadable"}


def test_a_non_archive_binary_given_as_an_archive_is_unsupported() -> None:
    hits = scan_archive(Ruleset.local(), b"\x00\x01binary\x00", path="x.bin").hits
    assert {h.pattern_id for h in hits} == {"scan.unsupported"}


def test_cycles_and_identical_siblings() -> None:
    sc = Scanner(Ruleset.local())
    run = ArchiveRun(sc, ArchiveLimits(), substring=True)
    data = zip_bytes({"a.txt": b"x"})
    sha = hashlib.sha256(data).hexdigest()
    sink = Sink()
    run.push(sink, "self!again", data, io.BytesIO(b"").read, frozenset({sha}))
    assert sink.items == [("self!again", 0, 0, "scan.archive_cycle")]
    secret = token().encode()
    inner = zip_bytes({"s.txt": secret})
    outer = zip_bytes({"one.zip": inner, "two.zip": inner})
    hits = ids(scan_archive(Ruleset.local(), outer, path="o.zip"))
    assert hits == {("o.zip!one.zip!s.txt", 1, 1, "token.github")}


def test_bomb_guard_at_and_over_the_cap() -> None:
    size = 200_000
    data = zip_bytes({"zeros.txt": b"0" * size})
    at_cap = ArchiveLimits(
        max_expanded_bytes=size, ratio_floor_bytes=size, max_ratio=1e9
    )
    assert scan_archive(Ruleset.local(), data, path="z", limits=at_cap).ok
    over = ArchiveLimits(
        max_expanded_bytes=size - 1, ratio_floor_bytes=size, max_ratio=1e9
    )
    assert {
        h.pattern_id
        for h in scan_archive(Ruleset.local(), data, path="z", limits=over).hits
    } == {"scan.archive_bomb"}
    ratio_ok = ArchiveLimits(ratio_floor_bytes=1, max_ratio=size / len(data))
    assert scan_archive(Ruleset.local(), data, path="z", limits=ratio_ok).ok
    ratio_over = ArchiveLimits(ratio_floor_bytes=1, max_ratio=size / len(data) - 1)
    assert {
        h.pattern_id
        for h in scan_archive(Ruleset.local(), data, path="z", limits=ratio_over).hits
    } == {"scan.archive_bomb"}
    result = scan_archive(Ruleset.local(), data, path="z")
    assert result.stat("archive_expanded_bytes") == size
    assert result.stat("archive_expanded_limit") == ArchiveLimits().max_expanded_bytes


def test_large_nested_archives_spill_to_a_private_file_that_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spill_parent = tmp_path / "cache"
    spill_parent.mkdir(mode=0o700)
    modes: list[tuple[str, int]] = []
    real_mkdtemp = tempfile.mkdtemp
    real_mkstemp = tempfile.mkstemp

    def mkdtemp(prefix: str | None = None, dir: Path | None = None) -> str:  # noqa: A002
        made = real_mkdtemp(prefix=prefix, dir=dir)
        modes.append(("dir", stat.S_IMODE(os.stat(made).st_mode)))
        return made

    def mkstemp(dir: str | None = None) -> tuple[int, str]:  # noqa: A002
        fd, name = real_mkstemp(dir=dir)
        modes.append(("file", stat.S_IMODE(os.stat(name).st_mode)))
        return fd, name

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    secret = token().encode()
    inner = zip_bytes(
        {"big.txt": os.urandom(4096).hex().encode() + b"\n" + secret + b"\n"}
    )
    outer = tar_bytes({"inner.zip": inner}, compress=False)
    limits = ArchiveLimits(memory_bytes=1024, spill_dir=spill_parent)
    hits = ids(scan_archive(Ruleset.local(), outer, path="o.tar", limits=limits))
    assert hits == {("o.tar!inner.zip!big.txt", 2, 1, "token.github")}
    assert ("dir", 0o700) in modes and ("file", 0o600) in modes
    assert list(spill_parent.iterdir()) == []


def test_archive_in_a_tree_is_binary_and_scanned(tmp_path: Path) -> None:
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "a.zip").write_bytes(zip_bytes({"x.txt": token().encode()}))
    assert {
        (h.path, h.pattern_id) for h in scan_tree(Ruleset.local(), tmp_path).hits
    } == {
        ("dist/a.zip", "binary.not_allowed"),
        ("dist/a.zip!x.txt", "token.github"),
    }


@pytest.mark.parametrize("kind", ["home", "literal"])
def test_pointer_redacts_raw_key_and_all_descendants(kind: str) -> None:
    import json

    from harness_core.leak import Salt, SealedDenylist

    first, last = word(), word()
    name = word()
    key = "/" + f"Users/{name}/x" if kind == "home" else f"{first}/{last}"
    plain = Denylist.parse(f"{first} {last}\n")
    salt = Salt(secrets.token_bytes(32))
    doc = {"ok~/": {key: [{"child": token()}]}}
    for rs in (
        Ruleset.local(plain),
        Ruleset.ci(SealedDenylist.parse(plain.seal(salt)), salt),
    ):
        for result in (scan_fields(rs, doc), scan_json_text(rs, json.dumps(doc))):
            shown = repr(result) + "".join(h.render() for h in result.hits)
            safe = all(part not in shown for part in (name, first, last))
            assert safe, "a raw pointer component was disclosed"
            assert {h.path for h in result.hits} == {
                "fields/ok~0~1/<redacted>#key",
                "fields/ok~0~1/<redacted>/0/child",
            }


@pytest.mark.parametrize("kind", ["gzip", "zip", "tar", "nested"])
def test_opaque_members_are_refused(kind: str) -> None:
    data = b"\0\x01" + secrets.token_bytes(32)
    members = {"data.bin": data}
    payload = {
        "gzip": gzip.compress(data),
        "zip": zip_bytes(members),
        "tar": tar_bytes(members),
        "nested": zip_bytes({"inner.tar": tar_bytes(members)}),
    }[kind]
    result = scan_archive(Ruleset.local(), payload, path="bundle")
    suffix = {"gzip": "", "nested": "!inner.tar!data.bin"}.get(kind, "!data.bin")
    assert ids(result) == {("bundle" + suffix, 0, 0, "scan.unsupported")}


def test_member_allowance_is_specific_and_still_scans_strings() -> None:
    rs = Ruleset.local(allow_binary=AllowBinary.parse("assets/*.png icons\n"))
    data = b"\0" + token().encode()
    archive = zip_bytes({"assets/x.png": data, "other.png": data})
    assert ids(scan_archive(rs, archive, path="bundle")) == {
        ("bundle!assets/x.png", 0, 2, "token.github"),
        ("bundle!other.png", 0, 2, "token.github"),
        ("bundle!other.png", 0, 0, "scan.unsupported"),
    }


def test_default_depth_guard_stops_deep_zip() -> None:
    data = b"ok"
    for _ in range(1000):
        data = zip_bytes({"z": data})
    result = scan_archive(Ruleset.local(), data, path="z")
    assert {h.pattern_id for h in result.hits} == {"scan.archive_bomb"}


def test_depth_guard_at_limit_over_and_repeated_subtree(tmp_path: Path) -> None:
    rs = Ruleset.local()
    with pytest.raises(LeakError):
        ArchiveLimits(max_depth=0)
    limits = ArchiveLimits(max_depth=3, memory_bytes=1, spill_dir=tmp_path)
    leaf = zip_bytes({"t": b"ok"})
    middle = gzip.compress(leaf)
    parent = tar_bytes({"m.gz": middle})
    at = scan_archive(rs, parent, path="p", limits=limits)
    assert at.ok and at.stat("archive_depth") == at.stat("archive_depth_limit") == 3
    for members in (
        {"p": parent},
        {"m": middle, "p": parent},
        {"p": parent, "m": middle},
    ):
        over = scan_archive(rs, zip_bytes(members), path="z", limits=limits)
        assert {h.pattern_id for h in over.hits} == {"scan.archive_bomb"}
        assert over.stat("archive_depth") == 4
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["link", "fifo"])
def test_archive_input_refuses_special_files(tmp_path: Path, kind: str) -> None:
    source = tmp_path / "input"
    if kind == "link":
        target = tmp_path / "archive"
        target.write_bytes(zip_bytes({"data": b"ok"}))
        source.symlink_to(target)
    else:
        os.mkfifo(source)

    def fail_if_blocked(*_: object) -> None:
        pytest.fail("reader blocked on a special file")

    saved = signal.signal(signal.SIGALRM, fail_if_blocked)
    try:
        signal.alarm(3)
        with pytest.raises(LeakError) as err:
            scan_archive(Ruleset.local(), source, path="bundle")
        assert err.value.code == "leak_input_unreadable"
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, saved)
