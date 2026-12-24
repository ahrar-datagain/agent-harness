"""The delivery client is built from T3's own source, and opens T3's store itself. So it has to fit the T3 that runs."""

import hashlib
import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from harness_cli import t3_sync
from harness_core import paths
from harness_core.coordination.delivery import compatible_version
from harness_core.errors import HarnessError

NIGHTLY = "0.1.18-nightly.20261224.6720"
SOURCE = Path(__file__).parents[3]

# As T3 0.1.18 has it: the source reads a file beside itself, and its own build puts that file under a fixed name.
CLIENT = """import { readFileSync } from "node:fs";
const assets = typeof __T3CODE_SERVER_ASSETS__ === "undefined" ? undefined : __T3CODE_SERVER_ASSETS__;
function rawAsset(path) { return assets ? assets[path] : readFileSync(new URL(path, import.meta.url), "utf8"); }
var worker = rawAsset("persistence/snapshot.raw.cjs");
// [164,"Old"],[181,"New"]
const asked = JSON.parse(readFileSync(0, "utf8"));
if (worker !== "work\\n" || asked.actors.length) process.exit(4);
console.log(JSON.stringify(ANSWER));
"""
ESBUILD = """#!/bin/sh
for one in "$@"; do case $one in --outfile=*) out=${one#--outfile=};; esac; done
[ "$1" = --version ] && exit 0
# Each part of T3 finds the packages, and T3's other parts as the export has them.
for part in . ../../packages/shared; do
  [ "$(cat $part/node_modules/effect/name)" = effect ] || exit 1
  [ "$(cat $part/node_modules/@t3tools/shared/src/a.ts)" = "of the tag" ] || exit 1
done
cp CLIENT_FILE "$out"
"""


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("STATE", "CONFIG", "DATA", "CACHE"):
        monkeypatch.delenv(f"XDG_{name}_HOME", raising=False)
    for name in ("T3CODE_HOME", "HARNESS_T3_REPO"):
        monkeypatch.delenv(name, raising=False)
    return paths.resolve()


def _store(home: Path, *changes: str) -> None:
    """T3's store, with the changes it has gone through."""
    data = home / ".t3/userdata"
    data.mkdir(parents=True)
    for one in (data.parent, data):
        one.chmod(0o700)
    with closing(sqlite3.connect(data / "statev2.sqlite")) as db, db:
        db.execute(
            "CREATE TABLE effect_sql_migrations(migration_id integer PRIMARY KEY NOT NULL,"
            " created_at datetime NOT NULL DEFAULT current_timestamp, name VARCHAR(255) NOT NULL)"
        )
        for number, name in enumerate(changes, 164):
            db.execute(
                "INSERT INTO effect_sql_migrations(migration_id, name) VALUES(?, ?)",
                (number, name),
            )


def _bound(config: paths.HarnessPaths, client: bytes) -> Path:
    digest = hashlib.sha256(client).hexdigest()
    place = config.data / "t3-client" / digest
    folder = config.config / "delivery"
    for one in (place, folder):
        one.mkdir(parents=True, mode=0o700)
    for one in (config.data, config.config, place.parent):
        one.chmod(0o700)
    (place / "deliver.mjs").write_bytes(client)
    (place / "deliver.mjs").chmod(0o600)
    row = {"workspace": "/w", "projectId": "p", "digest": digest, "version": "0.1.17"}
    (folder / "one.json").write_text(json.dumps(row))
    (folder / "one.json").chmod(0o600)
    return folder / "one.json"


def _git(repo: Path, *args: str) -> None:
    own = ("-c", "user.name=x", "-c", "user.email=x@example.invalid")
    subprocess.run(["git", "-C", str(repo), *own, *args], check=True)


def _t3(home: Path, answer: str) -> Path:
    """T3's source at the tag of the nightly, with its packages installed as pnpm does it."""
    repo = home / "Documents/t3code"
    texts = {
        "apps/server/src/persistence/snapshot.raw.cjs": "work\n",
        "packages/shared/src/a.ts": "of the tag",
        ".gitignore": "node_modules\n",
    }
    for name, text in texts.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "source")
    _git(repo, "tag", f"v{NIGHTLY}")
    (repo / "packages/shared/src/a.ts").write_text("newer than the tag")
    for part in ("apps/server", "packages/shared"):
        for name in ("effect", "@t3tools/shared/src"):
            (repo / part / "node_modules" / name).mkdir(parents=True)
        (repo / part / "node_modules/effect/name").write_text("effect")
    client = home / "client.mjs"
    client.write_text(CLIENT.replace("ANSWER", answer))
    program = (
        repo / "node_modules/.pnpm/esbuild@0.28.2/node_modules/esbuild/bin/esbuild"
    )
    program.parent.mkdir(parents=True)
    program.write_text(ESBUILD.replace("CLIENT_FILE", str(client)))
    program.chmod(0o755)
    return repo


@pytest.mark.parametrize(
    ("installed", "built_for", "fits"),
    [
        (f"t3 v{NIGHTLY}\n", NIGHTLY, True),
        (f"t3 v{NIGHTLY}", "0.1.17", True),
        ("t3 v0.1.18-nightly.20261225.6800", NIGHTLY, True),
        ("t3 v0.2.0-nightly.20270101.1", NIGHTLY, False),
        ("t3 v0.1.17", "", False),
        ("t3 v0.1.17", "0.1", False),
    ],
)
def test_a_nightly_is_compared_like_a_release(
    installed: str, built_for: str, fits: bool
) -> None:
    assert compatible_version(installed, built_for) is fits


@pytest.mark.parametrize(
    ("changes", "status"),
    [(("Old",), "ok"), (("Old", "New"), "older_than_store"), ((), "ok")],
)
def test_a_client_that_does_not_know_the_store_is_no_match(
    config: paths.HarnessPaths, tmp_path: Path, changes: tuple[str, ...], status: str
) -> None:
    """The first two parts of the version are the same, and T3 refuses the client all the same."""
    _store(tmp_path, *changes)
    _bound(config, b'// [164,"Old"]\n')
    report = t3_sync.inspect_bindings(config, t3_banner=f"t3 v{NIGHTLY}")
    assert report["installed_version"] == NIGHTLY
    assert [row["status"] for row in report["bindings"]] == [status]
    check = t3_sync.doctor_check(config)
    assert check and (check.state == "ok") is (status == "ok")


def test_without_a_store_only_the_version_counts(config: paths.HarnessPaths) -> None:
    _bound(config, b"// a client\n")
    report = t3_sync.inspect_bindings(config, t3_banner="t3 v0.1.17")
    assert report["ok"]


def _apply(
    config: paths.HarnessPaths, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    monkeypatch.setattr(
        t3_sync, "installed_t3_version", lambda: (NIGHTLY, f"t3 v{NIGHTLY}")
    )
    real = shutil.which

    def source(*_: object) -> Path:
        return SOURCE

    def which(name: str) -> str | None:
        return None if name == "esbuild" else real(name)

    monkeypatch.setattr(t3_sync, "_resolve_harness_repo", source)
    monkeypatch.setattr(shutil, "which", which)
    return t3_sync.sync_apply(config, t3_repo=repo)


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_client_for_a_nightly_is_built_from_its_tag_and_then_used(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path, "Old", "New")
    binding = _bound(config, b'// [164,"Old"]\n')
    done = _apply(config, _t3(tmp_path, "{states: {}}"), monkeypatch)
    row = json.loads(binding.read_text())
    assert (row["version"], row["digest"]) == (NIGHTLY, done["digest"])
    client = config.data / "t3-client" / done["digest"] / "deliver.mjs"
    assert client.read_text().startswith("const __T3CODE_SERVER_ASSETS__ = {")
    assert t3_sync.inspect_bindings(config, t3_banner=f"t3 v{NIGHTLY}")["ok"]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("answer", ["{error: 1}", "null.x"])
def test_a_client_that_does_not_reach_t3_replaces_nothing(
    config: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    binding = _bound(config, b"// a client\n")
    before = binding.read_bytes()
    with pytest.raises(HarnessError, match="t3_client_unusable"):
        _apply(config, _t3(tmp_path, answer), monkeypatch)
    assert binding.read_bytes() == before
    assert len(list((config.data / "t3-client").iterdir())) == 1


def test_a_client_that_reads_nothing_beside_itself_stays_as_it_was(
    tmp_path: Path,
) -> None:
    assert t3_sync._with_files(b"// nothing", tmp_path) == b"// nothing"  # pyright: ignore[reportPrivateUsage]
