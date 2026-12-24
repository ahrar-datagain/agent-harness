"""The delivery client is built from T3's own source, and opens T3's store itself. So it has to fit the T3 that runs,
and only T3 can say whether it does."""

# pyright: reportPrivateUsage=false
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from harness_cli import t3_sync
from harness_core import files, paths
from harness_core.coordination.delivery import compatible_version
from harness_core.errors import HarnessError

NIGHTLY = "0.1.18-nightly.20261224.6720"
SOURCE = Path(__file__).parents[3]
needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node")

# What T3 lets in. It is asked as a delivery is sent: from "/", with few names of the environment, for a real list.
ASKED = """import { readFileSync } from "node:fs";
const asked = JSON.parse(readFileSync(0, "utf8"));
if (process.cwd() !== "/" || process.env.SOMETHING_ELSE || asked.purpose !== "roster" || !asked.inspect) process.exit(4);
if (asked.projectId === "gone" || (asked.projectId !== "-" && asked.actors.length !== 1)) process.exit(5);
"""
GOOD = ASKED + "console.log(JSON.stringify({ states: {} }));\n"
# As T3 0.1.18 has it: the source reads files beside itself, and its own build puts them under a fixed name.
CLIENT = (
    """const assets = typeof __T3CODE_SERVER_ASSETS__ === "undefined" ? undefined : __T3CODE_SERVER_ASSETS__;
function rawAsset(path) { return assets ? assets[path] : readFileSync(new URL(path, import.meta.url), "utf8"); }
// A comment may name rawAsset("../../../secret.raw.cjs") too.
var worker = rawAsset(
  "persistence/snapshot.raw.cjs",
);
"""
    + ASKED
    + """if (worker !== "work – ü\\r\\n" || Object.keys(assets).length !== 1) process.exit(6);
console.log(JSON.stringify(ANSWER));
"""
)
ESBUILD = """#!/bin/sh
for one in "$@"; do case $one in --outfile=*) out=${one#--outfile=};; --banner:js=*) top=${one#--banner:js=};; esac; done
# Each part of T3 finds the packages, and T3's other parts as the export has them.
for part in . ../../packages/shared ../../packages/new; do
  [ "$(cat $part/node_modules/effect/name)" = effect ] || exit 1
  [ "$(cat $part/node_modules/@t3tools/shared/src/a.ts)" = "of the tag" ] || exit 1
done
[ "$(cat node_modules/shared-by-name/src/a.ts)" = "of the tag" ] || exit 1
[ ! -e node_modules/later ] || exit 1
{ echo "$top"; cat CLIENT_FILE; } > "$out"
"""


@pytest.fixture
def config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[paths.HarnessPaths]:
    """A machine of its own, on which T3 runs."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SOMETHING_ELSE", "1")
    for name in ("STATE", "CONFIG", "DATA", "CACHE"):
        monkeypatch.delenv(f"XDG_{name}_HOME", raising=False)
    for name in ("T3CODE_HOME", "HARNESS_T3_REPO"):
        monkeypatch.delenv(name, raising=False)

    def installed() -> tuple[str, str]:
        return NIGHTLY, f"t3 v{NIGHTLY}"

    monkeypatch.setattr(t3_sync, "installed_t3_version", installed)
    place = tmp_path / ".t3/userdata"
    place.mkdir(parents=True)
    with (
        socket.create_server(("127.0.0.1", 0)) as t3,
        closing(sqlite3.connect(place / "server-owner.sqlite")) as lock,
    ):
        lock.execute("BEGIN EXCLUSIVE")
        origin = f"http://127.0.0.1:{t3.getsockname()[1]}"
        said = {"origin": origin, "pid": os.getpid()}
        (place / "server-runtime.json").write_text(json.dumps(said))
        yield paths.resolve()


def _bound(
    config: paths.HarnessPaths, client: str, name: str = "one", project: str = "p"
) -> Path:
    digest = hashlib.sha256(client.encode()).hexdigest()
    place = config.data / "t3-client" / digest
    folder = config.config / "delivery"
    for one in (place, folder):
        one.mkdir(parents=True, mode=0o700, exist_ok=True)
    for one in (config.data, config.config, place.parent):
        one.chmod(0o700)
    row = {"workspace": "/w", "projectId": project, "digest": digest}
    texts = {
        place / "deliver.mjs": client,
        folder / f"{name}.json": json.dumps(row | {"version": "0.1.17"}),
    }
    for path, text in texts.items():
        path.write_text(text)
        path.chmod(0o600)
    return folder / f"{name}.json"


def _git(repo: Path, *args: str) -> None:
    own = ("-c", "user.name=x", "-c", "user.email=x@example.invalid")
    subprocess.run(["git", "-C", str(repo), *own, *args], check=True)


def _t3(home: Path, answer: str = "{ states: {} }") -> Path:
    """T3's source at the tag of the nightly, with its packages installed as pnpm does it."""
    repo = home / "Documents/t3code"
    (home / "secret.raw.cjs").write_text("not T3's")
    texts = {
        "apps/server/src/persistence/snapshot.raw.cjs": "work – ü\r\n",
        "apps/server/src/persistence/notes.raw.txt": "of no use",
        "apps/server/src/persistence/old.raw.backup.js": "of no use",
        "packages/shared/src/a.ts": "of the tag",
        "packages/new/src/b.ts": "of the tag",
        ".gitignore": "node_modules\n",
    }
    for name, text in texts.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(text.encode())
    (repo / "apps/server/src/linked.raw.cjs").symlink_to(home / "secret.raw.cjs")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "source")
    _git(repo, "tag", f"v{NIGHTLY}")
    # The checkout has gone on since then.
    (repo / "packages/shared/src/a.ts").write_text("newer than the tag")
    (repo / "packages/later").mkdir()
    for part in ("apps/server", "packages/shared"):
        for name in ("effect", "@t3tools/shared/src"):
            (repo / part / "node_modules" / name).mkdir(parents=True)
        (repo / part / "node_modules/effect/name").write_text("effect")
    for name, part in {"shared-by-name": "shared", "later": "later"}.items():
        link = repo / "apps/server/node_modules" / name
        link.symlink_to(f"../../../packages/{part}")
    client = home / "client.mjs"
    client.write_text(CLIENT.replace("ANSWER", answer))
    _program(repo, "0.28.2", ESBUILD.replace("CLIENT_FILE", str(client)))
    return repo


def _program(repo: Path, version: str, text: str = "") -> Path:
    path = (
        repo / f"node_modules/.pnpm/esbuild@{version}/node_modules/esbuild/bin/esbuild"
    )
    path.parent.mkdir(parents=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def _apply(config: paths.HarnessPaths, repo: Path) -> dict[str, Any]:
    return t3_sync.sync_apply(config, t3_repo=repo, harness_repo=SOURCE)


def _states(config: paths.HarnessPaths) -> list[str]:
    return [row["status"] for row in t3_sync.inspect_bindings(config)["bindings"]]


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


@needs_node
@pytest.mark.parametrize(
    ("client", "project", "status"),
    [
        (GOOD, "p", "ok"),
        (GOOD, "", "ok"),
        (GOOD, "gone", "no_answer"),
        (GOOD + "process.exit(1);\n", "p", "no_answer"),
        (ASKED, "p", "no_answer"),
        (ASKED + "console.log('{\"error\":1}');\n", "p", "no_answer"),
        ('// [181,"New"]\nthrow new Error("ServerOwnsDatabase");\n', "p", "no_answer"),
    ],
)
def test_a_client_is_good_when_t3_answers_it(
    config: paths.HarnessPaths, client: str, project: str, status: str
) -> None:
    """The first two parts of the version are the same, and T3 can refuse the client all the same."""
    _bound(config, client, project=project)
    assert _states(config) == [status]
    check = t3_sync.doctor_check(config)
    assert check and (check.state == "ok") is (status == "ok")


@needs_node
@pytest.mark.parametrize(
    "left",
    [
        "no file",
        "",
        "[]",
        {"origin": 1},
        {"origin": "http://"},
        {"origin": "http://127.0.0.1:x"},
        {"pid": None},
        {"pid": "1"},
        {"pid": 0},
        {"pid": -1},
        {"pid": 2**80},
        "process gone",
        "port closed",
        "lock free",
        "no lock",
        "damaged lock",
    ],
)
def test_no_client_is_started_while_t3_is_stopped(
    config: paths.HarnessPaths, tmp_path: Path, left: str | dict[str, Any]
) -> None:
    """It would bring T3's store to its own version, and the T3 that is installed may be older. What a T3 that was killed
    said last is still there, and another program can have its port and its number."""
    said = tmp_path / ".t3/userdata/server-runtime.json"
    lock = said.with_name("server-owner.sqlite")
    now = json.loads(said.read_text())
    if isinstance(left, dict):
        said.write_text(json.dumps(now | left))
    elif left == "no file":
        said.unlink()
    elif left == "process gone":
        gone = subprocess.Popen(["true"])
        gone.wait()
        said.write_text(json.dumps(now | {"pid": gone.pid}))
    elif left == "port closed":
        with socket.create_server(("127.0.0.1", 0)) as closed:
            port = closed.getsockname()[1]
        said.write_text(json.dumps(now | {"origin": f"http://127.0.0.1:{port}"}))
    elif "lock" in left:
        # Another file in its place, so the lock that the running T3 of this test holds says nothing here.
        lock.unlink()
        if left != "no lock":
            lock.write_text("no database" * 99 if left == "damaged lock" else "")
    else:
        said.write_text(left)
    started = tmp_path / "started"
    touch = (
        f'import {{ writeFileSync }} from "node:fs"; writeFileSync("{started}", "");\n'
    )
    binding = _bound(config, touch + GOOD)
    before = binding.read_bytes()
    assert _states(config) == ["no_answer"]
    with pytest.raises(HarnessError, match="t3_not_running"):
        _apply(config, _t3(tmp_path))
    assert not started.exists() and binding.read_bytes() == before


def test_t3_is_asked_once_for_each_client_and_project(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def answers(_client: Path, project: str) -> bool:
        asked.append(project)
        return project == "p"

    monkeypatch.setattr(t3_sync, "_answers", answers)
    for name, project in {"a": "p", "b": "p", "c": "q", "d": "q"}.items():
        _bound(config, GOOD, name, project)
    assert _states(config) == ["ok", "ok", "no_answer", "no_answer"]
    assert asked == ["p", "q"]


@needs_node
def test_a_client_for_a_nightly_is_built_from_its_tag_and_then_used(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    binding = _bound(config, "throw 1;\n")
    _bound(config, "throw 1;\n", "two", "gone")
    assert _states(config) == ["no_answer", "no_answer"]
    done = _apply(config, _t3(tmp_path))
    row = json.loads(binding.read_text())
    assert (row["version"], row["digest"]) == (NIGHTLY, done["digest"])
    assert row["workspace"] == "/w" and row["projectId"] == "p"
    client = config.data / "t3-client" / done["digest"] / "deliver.mjs"
    assert client.read_text().startswith(
        t3_sync._BANNER + "const __T3CODE_SERVER_ASSETS__ = {"
    )
    assert "not T3's" not in client.read_text()
    # A project that is gone keeps nobody else from the new client, and is still told.
    assert _states(config) == ["ok", "no_answer"]


@needs_node
@pytest.mark.parametrize("answer", ["{ error: 1 }", "null.x"])
def test_a_client_that_t3_refuses_replaces_nothing(
    config: paths.HarnessPaths, tmp_path: Path, answer: str
) -> None:
    binding = _bound(config, GOOD)
    before = binding.read_bytes()
    with pytest.raises(HarnessError, match="t3_client_unusable"):
        _apply(config, _t3(tmp_path, answer))
    assert binding.read_bytes() == before
    assert len(list((config.data / "t3-client").iterdir())) == 1


@needs_node
@pytest.mark.parametrize("without", ["", None])
def test_a_binding_without_a_project_does_not_vouch_for_a_new_client(
    config: paths.HarnessPaths, tmp_path: Path, without: str | None
) -> None:
    """T3 is asked for no list there, so a client that can't get one would look good."""
    kept = [_bound(config, GOOD, "a"), _bound(config, GOOD, "b")]
    kept[0].write_text(
        json.dumps(json.loads(kept[0].read_text()) | {"projectId": without})
    )
    before = [one.read_bytes() for one in kept]
    lists_nothing = "asked.projectId === '-' ? { states: {} } : { error: 1 }"
    with pytest.raises(HarnessError, match="t3_client_unusable"):
        _apply(config, _t3(tmp_path, lists_nothing))
    assert [one.read_bytes() for one in kept] == before
    assert _states(config) == ["ok", "ok"]


@needs_node
def test_a_damaged_binding_keeps_no_other_from_the_new_client(
    config: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = [_bound(config, "throw 1;\n", name) for name in ("a", "d")]
    broken = _bound(config, "throw 1;\n", "b")
    broken.write_text('{"workspace"')
    linked = broken.with_name("c.json")
    linked.symlink_to(good[0])
    assert _states(config) == ["no_answer", "invalid", "invalid", "no_answer"]
    check = t3_sync.doctor_check(config)
    assert check and check.state == "fix"

    repo = _t3(tmp_path)
    args = ["--apply", "--t3-repo", str(repo), "--harness-repo", str(SOURCE)]
    assert t3_sync.run(args) == 3
    said = capsys.readouterr().out
    assert "2 binding(s) updated" in said
    for path in (broken, linked):
        assert f"NOT updated, as it can't be read or written: {path}" in said
    assert _states(config) == ["ok", "invalid", "invalid", "ok"]
    assert broken.read_text() == '{"workspace"' and linked.is_symlink()
    assert t3_sync.run(["--check"]) == 3
    assert f"[invalid] (inbox) can't be read: {broken}" in capsys.readouterr().out


def test_a_binding_that_cannot_be_written_is_told(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths_of = [_bound(config, GOOD, name) for name in ("a", "b", "c")]
    write = files.atomic_write

    def built(*_: object) -> tuple[bytes, bytes]:
        return b"new", b""

    def one_fails(path: Path, data: bytes) -> None:
        if path == paths_of[1]:
            raise OSError
        write(path, data)

    def here(*_: object) -> Path:
        return SOURCE

    monkeypatch.setattr(t3_sync, "_build_bundle", built)
    monkeypatch.setattr(t3_sync, "_resolve_t3_repo", here)
    monkeypatch.setattr(t3_sync, "_find_esbuild", here)
    monkeypatch.setattr(files, "atomic_write", one_fails)
    done = _apply(config, SOURCE)
    assert done["updated_bindings"] == [str(paths_of[0]), str(paths_of[2])]
    assert done["skipped_bindings"] == [str(paths_of[1])]


def test_files_go_only_into_a_client_that_reads_them(tmp_path: Path) -> None:
    assert t3_sync._with_files("// nothing", tmp_path) == "// nothing"
    for tops in ("", t3_sync._BANNER * 2):
        with pytest.raises(ValueError):
            t3_sync._with_files(tops + t3_sync._ASSETS, tmp_path)


def test_t3_brings_its_own_esbuild_and_the_newest_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def elsewhere(_name: str) -> str:
        return "/elsewhere/esbuild"

    monkeypatch.setattr(shutil, "which", elsewhere)
    assert t3_sync._find_esbuild(tmp_path) == Path("/elsewhere/esbuild")
    for version in ("0.9.7", "0.28.2", "0.27.10"):
        _program(tmp_path, version)
    _program(tmp_path, "0.30.0").chmod(0o600)
    assert "esbuild@0.28.2" in str(t3_sync._find_esbuild(tmp_path))
