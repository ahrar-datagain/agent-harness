"""Git objects through one ``git cat-file --batch`` process, the 2-statement scan cache, and the configured-identity
rule for commit metadata. Every repository is made in ``tmp_path``; every name is random."""

import os
import random
import secrets
import sqlite3
import string
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from harness_core.leak import (
    PRODUCT,
    STRICT,
    AllowBinary,
    BlobRef,
    Denylist,
    Ruleset,
    Salt,
    ScanCache,
    ScanResult,
    SealedDenylist,
    scan_git,
    scan_identity,
)
from harness_core.leak.cache import LOOKUP

R = random.Random(secrets.randbits(64))


def word(n: int = 8) -> str:
    return "".join(R.choice(string.ascii_lowercase) for _ in range(n))


def token() -> str:
    return (
        "gh"
        + "p_"
        + "".join(R.choice(string.ascii_letters + string.digits) for _ in range(36))
    )


def git_env(home: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    env.update(extra)
    return env


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root.parent / "home"
        self.home.mkdir(exist_ok=True)
        root.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, stdin: str | None = None, **env: str) -> str:
        done = subprocess.run(
            ["git", *args],
            cwd=self.root,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
            env=git_env(self.home, **env),
        )
        return done.stdout.strip()

    def blobs(self, contents: list[bytes]) -> list[str]:
        folder = self.root.parent / "blobs"
        folder.mkdir(exist_ok=True)
        paths: list[str] = []
        for i, data in enumerate(contents):
            p = folder / f"b{i}"
            p.write_bytes(data)
            paths.append(str(p))
        return self.git(
            "hash-object", "-w", "--stdin-paths", stdin="\n".join(paths) + "\n"
        ).splitlines()

    def commit(
        self,
        message: str,
        author: tuple[str, str],
        committer: tuple[str, str] | None = None,
    ) -> str:
        committer = committer or author
        (self.root / f"f{word(4)}.txt").write_text("x\n")
        self.git("add", "-A")
        self.git(
            "commit",
            "-q",
            "-m",
            message,
            GIT_AUTHOR_NAME=author[0],
            GIT_AUTHOR_EMAIL=author[1],
            GIT_COMMITTER_NAME=committer[0],
            GIT_COMMITTER_EMAIL=committer[1],
        )
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


@pytest.fixture
def popen_count(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    count = [0]
    real = subprocess.Popen

    def counting(*args: Any, **kwargs: Any) -> Any:
        count[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", counting)  # the module the scanner calls
    yield count


def ids(result: ScanResult) -> set[tuple[str, int, int, str]]:
    return {(h.path, h.line, h.col, h.pattern_id) for h in result.hits}


def test_blobs_paths_and_binary_rule_per_path(repo: Repo) -> None:
    secret = token()
    text_sha, bin_sha = repo.blobs(
        [f"a\n  {secret}\n".encode(), b"\x89PNG\x00\x00\x00"]
    )
    rs = Ruleset.local(allow_binary=AllowBinary.parse("assets/*.png the logo\n"))
    result = scan_git(
        rs,
        repo.root,
        blobs=[
            BlobRef("src/app.py", text_sha),
            BlobRef("src/copy.py", text_sha),
            BlobRef("assets/logo.png", bin_sha),
            BlobRef("img/other.png", bin_sha),
            BlobRef(".env", text_sha),
        ],
    )
    assert ids(result) == {
        ("src/app.py", 2, 3, "token.github"),
        ("src/copy.py", 2, 3, "token.github"),
        (".env", 2, 3, "token.github"),
        (".env", 0, 0, "file.env"),
        ("img/other.png", 0, 0, "binary.not_allowed"),
    }


def test_missing_object_is_a_finding(repo: Repo) -> None:
    missing = secrets.token_hex(20)
    result = scan_git(Ruleset.local(), repo.root, blobs=[BlobRef("a.txt", missing)])
    assert ids(result) == {("a.txt", 0, 0, "scan.object_missing")}


@pytest.mark.parametrize("n", [1, 1000])
@pytest.mark.parametrize("sealed", [False, True])
def test_one_process_and_two_statements_at_1_and_1000(
    repo: Repo, tmp_path: Path, popen_count: list[int], n: int, sealed: bool
) -> None:
    shas = repo.blobs([f"clean file {i} {word()}\n".encode() for i in range(n)])
    blobs = [BlobRef(f"f/{i}.txt", sha) for i, sha in enumerate(shas)]
    plain = Denylist.parse(word() + "\n")
    salt = Salt(secrets.token_bytes(32))
    rs = (
        Ruleset.ci(SealedDenylist.parse(plain.seal(salt)), salt)
        if sealed
        else Ruleset.local(plain)
    )
    with ScanCache.open(tmp_path / "seen.sqlite") as cache:
        statements: list[str] = []
        cache.connection.set_trace_callback(statements.append)
        popen_count[0] = 0  # count only the scan's own processes
        assert scan_git(rs, repo.root, blobs=blobs, cache=cache).ok
        assert len(statements) == 2 and popen_count[0] == 1
        statements.clear()
        assert scan_git(rs, repo.root, blobs=blobs, cache=cache).ok
        assert (
            len(statements) == 1 and popen_count[0] == 1
        )  # all seen: no record, no process


def test_cache_records_only_clean_text_and_keys_by_ruleset(
    repo: Repo, tmp_path: Path
) -> None:
    clean, dirty, binary = repo.blobs(
        [b"fine\n", f"x {token()}\n".encode(), b"\x00\x01"]
    )
    blobs = [BlobRef("a", clean), BlobRef("b", dirty), BlobRef("c.bin", binary)]
    rs = Ruleset.local()
    with ScanCache.open(tmp_path / "seen.sqlite") as cache:
        first = scan_git(rs, repo.root, blobs=blobs, cache=cache)
        assert cache.unseen([clean, dirty, binary], rs.hash) == [dirty, binary]
        assert ids(scan_git(rs, repo.root, blobs=blobs, cache=cache)) == ids(first)
        other = Ruleset.local(Denylist.parse(word() + "\n"))
        assert cache.unseen([clean], other.hash) == [clean]
        assert cache.prune_other_rulesets(other.hash) == 1
    mode = (tmp_path / "seen.sqlite").stat().st_mode & 0o777
    assert mode == 0o600


def test_cache_lookup_uses_the_primary_key(tmp_path: Path) -> None:
    with ScanCache.open(tmp_path / "seen.sqlite") as cache:
        plan = cache.connection.execute(
            "EXPLAIN QUERY PLAN " + LOOKUP, ('["a"]', "h")
        ).fetchall()
    details = " | ".join(str(row[3]) for row in plan)
    assert "SEARCH seen USING PRIMARY KEY (ruleset_hash=? AND blob_sha=?)" in details, (
        details
    )


def test_cache_unavailable(tmp_path: Path) -> None:
    from harness_core.leak import LeakError

    with pytest.raises(LeakError) as err:
        ScanCache.open(tmp_path / "absent-dir" / "seen.sqlite")
    assert err.value.code == "leak_cache_unavailable"
    bad = tmp_path / "corrupt.sqlite"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(LeakError) as err:
        ScanCache.open(bad)
    assert err.value.code == "leak_cache_unavailable"
    sqlite3.connect(":memory:").close()


def test_commit_tag_and_ref_metadata(repo: Repo) -> None:
    name = word(9)
    rs = Ruleset.local(Denylist.parse(name + "\n"))
    commit = repo.commit(
        f"subject\n\nbody mentions {name}\n", ("Dev One", "dev@example.com")
    )
    repo.git(
        "tag",
        "-a",
        f"v1-{name}",
        "-m",
        "release " + token(),
        GIT_COMMITTER_NAME="T",
        GIT_COMMITTER_EMAIL="t@example.com",
    )
    tag = repo.git("rev-parse", f"v1-{name}")
    result = scan_git(
        rs,
        repo.root,
        commits=[commit],
        tags=[tag],
        refs=[f"refs/heads/feature/{name}-x"],
    )
    assert ids(result) == {
        (f"commit:{commit[:12]}:message", 3, 15, "denylist:L1"),
        (f"tag:{tag[:12]}:name", 1, 4, "denylist:L1"),
        (f"tag:{tag[:12]}:message", 1, 9, "token.github"),
        ("ref:refs/heads/feature/<redacted>", 1, 20, "denylist:L1"),
    }


def _identity_setup(repo: Repo) -> tuple[Ruleset, tuple[str, str], str, str]:
    first, last, handle = word(6).capitalize(), word(7).capitalize(), word(8)
    name = f"{first} {last}"
    email = f"{R.randint(10**6, 10**8)}+{handle}@users.noreply.github.com"
    rs = Ruleset.local(Denylist.parse(f"{name}\n{handle}\n"), classes=PRODUCT)
    return rs, (name, email), name, handle


def test_identity_a_own_commit_passes_and_calibrates_red_without_it(repo: Repo) -> None:
    rs, identity, _, _ = _identity_setup(repo)
    commit = repo.commit("fix the parser\n", identity)
    assert scan_git(rs, repo.root, commits=[commit], identity=identity).ok
    red = scan_git(rs, repo.root, commits=[commit])  # calibration: no identity given
    assert {h.path.rsplit(":", 1)[1] for h in red.hits} == {
        "author-name",
        "author-email",
        "committer-name",
        "committer-email",
    }


def test_identity_b_own_name_in_the_message_is_a_hit(repo: Repo) -> None:
    rs, identity, name, _ = _identity_setup(repo)
    commit = repo.commit(f"thanks {name}\n", identity)
    result = scan_git(rs, repo.root, commits=[commit], identity=identity)
    assert ids(result) == {(f"commit:{commit[:12]}:message", 1, 8, "denylist:L1")}


def test_identity_c_a_foreign_author_with_a_listed_name_is_a_hit(repo: Repo) -> None:
    rs, identity, _, handle = _identity_setup(repo)
    foreign = (f"{handle.capitalize()} Smith", f"{word()}@example.com")
    commit = repo.commit("rebased\n", foreign, committer=identity)
    result = scan_git(rs, repo.root, commits=[commit], identity=identity)
    assert ids(result) == {(f"commit:{commit[:12]}:author-name", 1, 1, "denylist:L2")}


def test_identity_d_strict_refuses_a_real_email_even_as_identity(repo: Repo) -> None:
    rs_product, identity, name, handle = _identity_setup(repo)
    del rs_product
    strict = Ruleset.local(Denylist.parse(f"{name}\n{handle}\n"), classes=STRICT)
    real = (name, f"{word(6)}@{word(8)}.io")
    commit = repo.commit("work\n", real)
    result = scan_git(strict, repo.root, commits=[commit], identity=real)
    assert {h.path.rsplit(":", 1)[1] for h in result.hits} == {
        "author-email",
        "committer-email",
    }
    assert {h.pattern_id for h in result.hits} == {"person.email"}
    noreply = repo.commit("more\n", identity)
    assert scan_git(strict, repo.root, commits=[noreply], identity=identity).ok
    assert scan_identity(strict, *identity, identity=identity).ok
    assert not scan_identity(strict, *real, identity=real).ok


def test_bad_object_ids_are_refused(repo: Repo) -> None:
    from harness_core.leak import LeakError

    with pytest.raises(LeakError) as err:
        scan_git(Ruleset.local(), repo.root, commits=["HEAD"])
    assert err.value.code == "leak_bad_object_id"


def test_ci_windows_only_for_changed_blobs(repo: Repo) -> None:
    a, b = word(6), word(6)
    salt = Salt(secrets.token_bytes(32))
    ci = Ruleset.ci(SealedDenylist.parse(Denylist.parse(a + b + "\n").seal(salt)), salt)
    (glued,) = repo.blobs([f"x q{a}{b}q y\n".encode()])
    unchanged = scan_git(
        ci, repo.root, blobs=[BlobRef("old.txt", glued, changed=False)]
    )
    changed = scan_git(ci, repo.root, blobs=[BlobRef("new.txt", glued, changed=True)])
    assert unchanged.ok
    assert {(h.path, h.line, h.col) for h in changed.hits} == {("new.txt", 1, 4)}


def test_ci_cache_requires_full_scan_across_reopens(repo: Repo, tmp_path: Path) -> None:
    name = word(12)
    salt = Salt(secrets.token_bytes(32))
    ci = Ruleset.ci(SealedDenylist.parse(Denylist.parse(name).seal(salt)), salt)
    dirty, clean = repo.blobs([f"x{name}x\n".encode(), b"ok\n"])
    partial = [BlobRef("old", dirty, changed=False)]
    full = [BlobRef("new", dirty), BlobRef("ok", clean)]
    expected = scan_git(ci, repo.root, blobs=full)
    assert ids(expected) == {("new", 1, 2, "denylist:S1")}
    path = tmp_path / "seen.sqlite"
    with ScanCache.open(path) as cache:
        assert scan_git(ci, repo.root, blobs=partial, cache=cache).ok
    with ScanCache.open(path) as cache:
        assert scan_git(ci, repo.root, blobs=full, cache=cache) == expected
        assert cache.unseen([dirty, clean], ci.hash) == [dirty]
        both = scan_git(ci, repo.root, blobs=partial + full, cache=cache)
        assert {h.path for h in both.hits} == {"new", "old"}


def test_cache_narrows_existing_mode(tmp_path: Path) -> None:
    path = tmp_path / "seen.sqlite"
    path.touch()
    path.chmod(0o644)
    with ScanCache.open(path):
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "kind", ["hardlink", "fifo", "symlink", "wide_parent", "linked_parent", "changed"]
)
def test_cache_rejects_unsafe_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from harness_core.leak import LeakError

    folder = tmp_path / "state"
    folder.mkdir(mode=0o700)
    path = folder / "seen.sqlite"
    other = tmp_path / "other"
    other.touch(mode=0o600)
    if kind == "hardlink":
        path.hardlink_to(other)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "symlink":
        path.symlink_to(other)
    elif kind == "wide_parent":
        folder.chmod(0o755)
    elif kind == "linked_parent":
        (tmp_path / "link").symlink_to(folder)
        path = tmp_path / "link" / path.name
    elif kind == "changed":
        connect = sqlite3.connect

        def replace_at_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            other.replace(path)
            return connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", replace_at_connect)
    with pytest.raises(LeakError) as err, ScanCache.open(path):
        pass
    assert err.value.code == "leak_cache_unavailable"
    if kind == "changed":
        assert path.stat().st_size == 0
    else:
        assert other.stat().st_size == 0
