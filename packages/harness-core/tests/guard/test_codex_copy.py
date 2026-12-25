"""Codex is asked about its hooks in a folder of ours, so that nothing in its own one is touched."""

import json
import os
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from harness_core.guard import codex

PROGRAM = """#!{python} -S
import json, os, sys
home = os.environ["CODEX_HOME"]
open(home + "/state.sqlite", "w").write("x")
os.makedirs(home + "/skills/.system")
seen = dict(argv=sys.argv[1:], env=dict(os.environ), cwd=os.getcwd(), files=sorted(os.listdir(home)))
for name in ("hooks.json", "config.toml"):
    seen[name] = open(home + "/" + name).read()
json.dump(seen, open({seen!r}, "w"))
for line in sys.stdin:
    asked = json.loads(line)
    if "id" not in asked: continue
    if asked["method"] == "hooks/list":
        print({before!r}, flush=True)
    result = dict(data=[dict(hooks=[dict(key=home + "/hooks.json:stop:0:0")])])
    print(json.dumps(dict(id=asked["id"], result=result)), flush=True)
"""
STATE = """model = "theirs"
[features]
plugins = true
hooks = true
[mcp_servers.theirs]
env = {{ TOKEN = "not for anybody" }}
[hooks.state."{home}/hooks.json:stop:0:0"]
trusted_hash = "sha256:1"
enabled = false
times = 3
[hooks.state."{home}/elsewhere/.codex/hooks.json:stop:0:0"]
trusted_hash = "sha256:2"
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    # Whatever a folder can be called.
    home = tmp_path / "re\U0001f600al\x7f/.codex"
    home.mkdir(parents=True)
    (home / "hooks.json").write_text('{"hooks": {"Stop": [{"hooks": []}]}}')
    (home / "config.toml").write_text(
        STATE.format(home=str(home).replace("\x7f", "\\u007f"))
    )
    (home / "auth.json").write_text("the sign-in")
    return home


def ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, before: str = "{}"
) -> tuple[dict[str, Any], dict[str, Any]]:
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    seen = tmp_path / "seen.json"
    program = tools / "codex"
    program.write_text(PROGRAM.format(python=sys.executable, seen=str(seen), before=before))  # fmt: skip
    program.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    said = codex.of_a_copy(home, state / "asked", timeout=10)
    return said, json.loads(seen.read_text())


def everything(home: Path) -> dict[str, tuple[bytes, int]]:
    files = [f for f in home.rglob("*") if f.is_file()]
    return {str(f): (f.read_bytes(), f.stat().st_mtime_ns) for f in files}


@pytest.mark.parametrize("linked", [False, True])
def test_codex_sees_only_its_hooks_and_what_a_person_has_decided_about_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, linked: bool
) -> None:
    at = home
    if linked:
        at = tmp_path / "link"
        at.symlink_to(home)
    left = tmp_path / "state/asked/codex-old"
    left.mkdir(parents=True)
    os.utime(left, (1, 1))
    monkeypatch.setenv("NO_PROXY", "*")
    before = everything(home)
    said, seen = ask(tmp_path, monkeypatch, at)
    assert everything(home) == before
    alone = Path(seen["env"]["CODEX_HOME"])
    assert alone.parent == tmp_path / "state/asked" and seen["env"]["HOME"] == str(alone)  # fmt: skip
    # In its folder there are no hooks of a project, and nothing leaves the machine.
    assert seen["cwd"] == str(alone)
    assert {seen["env"][x] for x in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY")} == {"http://127.0.0.1:9"}  # fmt: skip
    # No sign-in is there, and nothing else of its real folder.
    assert set(seen["files"]) == {"config.toml", "hooks.json", "skills", "state.sqlite"}
    assert seen["env"]["NO_PROXY"] == seen["env"]["no_proxy"] == ""
    assert seen["hooks.json"] == (home / "hooks.json").read_text()
    assert tomllib.loads(seen["config.toml"]) == {
        "features": {"hooks": True, "plugins": False, "apps": False},
        "hooks": {
            "state": {
                f"{alone}/hooks.json:stop:0:0": {
                    "trusted_hash": "sha256:1",
                    "enabled": False,
                    "times": 3,
                }  # fmt: skip
            }
        },
    }
    assert said["hooks"][0]["key"].endswith("hooks.json:stop:0:0")
    # Whatever Codex has made there is gone, and so is what an earlier one that was ended had left.
    assert not list((tmp_path / "state/asked").iterdir())


def test_two_that_ask_at_the_same_time_do_not_disturb_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    """The folder of the other one is gone between seeing it and looking at it."""
    there = tmp_path / "state/asked/codex-other"
    there.mkdir(parents=True)
    look = Path.lstat

    def gone(path: Path) -> os.stat_result:
        if path == there and path.exists():
            path.rmdir()
        return look(path)

    monkeypatch.setattr(Path, "lstat", gone)
    said, _ = ask(tmp_path, monkeypatch, home)
    assert said["hooks"] and not there.exists()


def test_without_any_decision_it_is_asked_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    (home / "config.toml").unlink()
    _, seen = ask(tmp_path, monkeypatch, home)
    assert "hooks" not in tomllib.loads(seen["config.toml"])
    assert not (home / "config.toml").exists()


@pytest.mark.parametrize("line", ["[]", "null", "7", '"x"', "no json"])
def test_an_answer_of_another_kind_is_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, line: str
) -> None:
    began = time.monotonic()
    with pytest.raises(ValueError):
        ask(tmp_path, monkeypatch, home, line)
    assert time.monotonic() - began < 8
    assert not list((tmp_path / "state/asked").iterdir())


@pytest.mark.parametrize("text", ["hooks = 3", "[hooks]\nstate = 3", "broken = ["])
def test_settings_that_nobody_can_read_are_not_guessed_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, text: str
) -> None:
    (home / "config.toml").write_text(text)
    with pytest.raises(ValueError):
        ask(tmp_path, monkeypatch, home)
