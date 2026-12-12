"""Round trips never rewrite an existing setting, even in a concurrent edit."""

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from harness_core import files
from harness_core.guard.settings import EMPTY, Edited, plan
from harness_core.rules.publish import staging


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    return folder


OTHER = '{"matcher":"Bash","hooks":[{"type":"command","command":"echo example"}]}'
EXISTING = (
    '{\r\n  "hooks" : { "PreToolUse" : [ ' + OTHER + '   ] }, "key": "other" \r\n}\r\n'
)


@pytest.mark.parametrize("filename", ["settings.json", "hooks.json"])
@pytest.mark.parametrize(
    "before",
    [
        None,
        "",
        "  \r\n",
        "{}",
        '{ "acme": "é,]}", "x" : [null] }',
        '{"hooks": {}}',
        '{"hooks":{"PreToolUse":[\n]}}',
        EXISTING,
        '{"h\\u006foks":{"Other":[]}}',
    ],
)
def test_round_trip(state: Path, filename: str, before: str | None) -> None:
    path = state.parent / filename
    if before is not None:
        path.write_bytes(before.encode())
        path.chmod(0o664)
    change = plan(path, state)
    assert path.exists() == (before is not None)
    change.save()
    assert stat.S_IMODE(path.stat().st_mode) == (0o664 if before is not None else 0o600)
    assert plan(path, state).status == "current"
    inode = path.stat().st_ino
    plan(path, state).save()
    assert path.stat().st_ino == inode
    guards = json.loads(path.read_bytes())["hooks"]["PreToolUse"]
    if before == EXISTING:
        assert guards[0] == json.loads(OTHER)
    assert ("if" in guards[-1]["hooks"][0]) == (filename == "settings.json")
    plan(path, state, remove=True).save()
    assert (path.read_bytes() if path.exists() else None) == (
        before.encode() if before is not None else None
    )
    assert not staging(path).exists()
    assert not change.record.exists()


def test_preserve_later_groups_and_other_keys(state: Path) -> None:
    path = state.parent / "hooks.json"
    path.write_bytes(EXISTING.encode())
    plan(path, state).save()
    obj = json.loads(path.read_bytes())
    obj["hooks"]["PreToolUse"].append(json.loads(OTHER))
    obj["x"] = 1
    path.write_text(json.dumps(obj))
    plan(path, state, remove=True).save()
    new = json.loads(path.read_bytes())
    assert new["hooks"]["PreToolUse"] == [json.loads(OTHER), EMPTY, json.loads(OTHER)]
    assert new["x"] == 1
    plan(path, state).save()
    assert json.loads(path.read_bytes()) == obj


@pytest.mark.parametrize("filename", ["settings.json", "hooks.json"])
@pytest.mark.parametrize("later", [True, False])
def test_shifted_entry_and_neighbours(state: Path, filename: str, later: bool) -> None:
    path = state.parent / filename
    path.write_bytes(EXISTING.encode())
    added = plan(path, state)
    added.save()
    assert added.slot == 1
    original = path.read_bytes()
    first = OTHER.replace("example", "first").encode()
    last = OTHER.replace("example", "last").encode()
    moved = original.replace(OTHER.encode(), first + b"," + OTHER.encode())
    ours = added.inserted.removeprefix(",").encode()
    if later:
        moved = moved.replace(ours, ours + b"," + last)
    path.write_bytes(moved)
    check = plan(path, state)
    assert check.slot == 2 and check.before == check.after == moved
    assert check.status == ("moved" if filename == "hooks.json" else "current")
    plan(path, state, remove=True).save()
    if later and filename == "hooks.json":
        empty = json.dumps(EMPTY, separators=(",", ":"), sort_keys=True).encode()
        assert path.read_bytes() == moved.replace(ours, empty)
        assert json.loads(added.record.read_bytes())["slot"] == 2
        plan(path, state).save()
        assert path.read_bytes() == moved
        assert plan(path, state).status == "current"
    else:
        assert path.read_bytes() == moved.replace(b"," + ours, b"")
        assert not added.record.exists()


@pytest.mark.parametrize("filename", ["settings.json", "hooks.json"])
def test_shifted_but_unproven_entry(state: Path, filename: str) -> None:
    path = state.parent / filename
    added = plan(path, state)
    added.save()
    root = json.loads(path.read_bytes())
    groups = root["hooks"]["PreToolUse"]
    groups.insert(0, json.loads(OTHER))
    for mode in ("copied", "edited", "missing proof"):
        if mode == "copied":
            groups.append(groups[1])
        elif mode == "edited":
            groups.pop()
            groups[1]["hooks"][0]["timeout"] = 15
        else:
            groups[1]["hooks"][0]["timeout"] = 5
            added.record.unlink()
        before = json.dumps(root).encode()
        path.write_bytes(before)
        for remove in (True, False):
            with pytest.raises(Edited):
                plan(path, state, remove=remove)
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "other",
    [
        '{"hooks":null}',
        '{"hooks":{"PreToolUse":[3]}}',
        '{"hooks":{},"hooks":{}}',
        "[1]",
        "{",
        "NaN",
    ],
)
def test_malformed(state: Path, other: str) -> None:
    path = state.parent / "settings.json"
    path.write_text(other)
    with pytest.raises(ValueError):
        plan(path, state)
    assert path.read_text() == other


def test_dont_take_over(state: Path) -> None:
    path = state.parent / "settings.json"
    plan(path, state).save()
    path.write_text(path.read_text().replace('"timeout":5', '"timeout":15'))
    with pytest.raises(ValueError):
        plan(path, state, remove=True)
    with pytest.raises(ValueError):
        plan(path, state)


def test_refuse_unsafe(state: Path) -> None:
    path = state.parent / "settings.json"
    path.symlink_to(state / "other")
    with pytest.raises(PermissionError):
        plan(path, state)
    path.unlink()
    path.write_text("{}")
    path.chmod(0o444)
    with pytest.raises(PermissionError):
        plan(path, state)
    (state / "other").hardlink_to(path)
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        plan(path, state)


def test_recheck(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = state.parent / "settings.json"
    path.write_text("{}")
    first = plan(path, state)
    other = plan(path, state)
    first.save()
    with pytest.raises(ValueError):
        other.save()
    original = files.write_all

    def edit(fd: int, data: bytes) -> None:
        original(fd, data)
        path.write_text('{"saved":true}')

    with monkeypatch.context() as race:
        race.setattr(files, "write_all", edit)
        with pytest.raises(ValueError):
            plan(path, state, remove=True).save()
    assert json.loads(path.read_bytes()) == {"saved": True}
    assert not staging(path).exists()
    plan(path, state).save()
    plan(path, state, remove=True).save()
    assert path.read_bytes() == b'{"saved":true}'


def test_settings_edit_after_install(state: Path) -> None:
    path = state.parent / "settings.json"
    plan(path, state).save()
    doc: dict[str, Any] = json.loads(path.read_bytes())
    doc["other"] = "example"
    path.write_text(json.dumps(doc))
    plan(path, state, remove=True).save()
    assert json.loads(path.read_bytes()) == {"other": "example"}


def test_bom_depends_on_provider(state: Path) -> None:
    for name in ("settings.json", "hooks.json"):
        path = state.parent / name
        before = b"\xef\xbb\xbf{}"
        path.write_bytes(before)
        if name == "hooks.json":
            with pytest.raises(PermissionError, match="BOM"):
                plan(path, state)
        else:
            plan(path, state).save()
            plan(path, state, remove=True).save()
        assert path.read_bytes() == before


def test_lost_marker_is_not_a_free_slot(state: Path) -> None:
    path = state.parent / "hooks.json"
    plan(path, state).save()
    path.write_text('{"hooks":{"PreToolUse":[' + OTHER + "]}}")
    with pytest.raises(ValueError):
        plan(path, state)
    with pytest.raises(ValueError):
        plan(path, state, remove=True)
