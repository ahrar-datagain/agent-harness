"""Console entry, safe parsing, release validation, reporting, and dispatch."""

import hashlib
import json
import secrets
import shutil
import sys
from importlib.metadata import distribution
from pathlib import Path

import pytest

import harness_cli
from harness_core import leak
from harness_core.skills import tree

ROOT = Path(__file__).resolve().parents[3]


def test_member_metadata() -> None:
    import tomllib

    member = tomllib.loads((ROOT / "packages/harness-cli/pyproject.toml").read_text())[
        "project"
    ]
    assert "harness-core" in member["dependencies"]
    assert member["scripts"]["harness"] == "harness_cli:main"


def test_installed_entry() -> None:
    assert any(
        e.name == "harness" and e.value == "harness_cli:main"
        for e in distribution("harness-cli").entry_points
    )


def test_cli_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    value = "acme" + secrets.token_hex(8)
    path = tmp_path / value
    args = [
        "skills",
        "validate",
        "--release-root",
        str(ROOT),
        "--harness-version",
        "0.0.0",
    ]
    assert harness_cli.main([*args, "--denylist", str(path)]) == 1
    assert harness_cli.main([*args, "--sealed-list", str(path)]) == 2
    assert harness_cli.main(["skills", value]) == 2
    assert harness_cli.main([value]) == 2
    out, err = capsys.readouterr()
    assert "leak_denylist_missing" in err
    assert value not in out + err and str(tmp_path) not in out + err
    path.write_text(value)
    assert harness_cli.main([*args, "--denylist", str(path)]) == 0
    key = secrets.token_hex(32)
    salt = tmp_path / "example"
    salt.write_text(key)
    path.write_text(leak.Denylist.parse(value).seal(leak.Salt.from_hex(key)))
    with salt.open() as handle:
        assert (
            harness_cli.main(
                [*args, "--sealed-list", str(path), "--salt-fd", str(handle.fileno())]
            )
            == 0
        )
    salt.write_text(secrets.token_hex(32))
    with salt.open() as handle:
        assert (
            harness_cli.main(
                [*args, "--sealed-list", str(path), "--salt-fd", str(handle.fileno())]
            )
            == 1
        )
    out, err = capsys.readouterr()
    assert "leak_sealed_salt_mismatch" in err
    assert key not in out + err and value not in out + err


@pytest.fixture
def shipped(tmp_path: Path) -> Path:
    """Pinned commands receive the shipped files, without local editor or Python state."""
    root = tmp_path / "shipped"

    def ignored(folder: str, names: list[str]) -> list[str]:
        return [
            name
            for name in names
            if tree.leftover(name, (Path(folder) / name).lstat().st_mode)
        ]

    shutil.copytree(ROOT / "skills", root / "skills", ignore=ignored, symlinks=True)
    return root


def test_repair_alias_and_read_only(
    shipped: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = hashlib.sha256((shipped / "skills/manifest.json").read_bytes()).hexdigest()
    args = [
        "--release-root",
        str(shipped),
        "--pin",
        pin,
        "--home",
        "example=" + str(tmp_path / "home"),
        "--state-dir",
        str(tmp_path / "state"),
        "--json",
    ]
    for verb, status, before, state in (
        ("check", 3, "missing", "missing"),
        ("repair", 0, "missing", "ok"),
        ("check", 0, "ok", "ok"),
    ):
        assert harness_cli.main(["skills", verb, *args]) == status
        out, err = capsys.readouterr()
        assert str(tmp_path) not in out + err
        row = json.loads(out)["rows"][0]
        assert row["before"] == before and row["state"] == state


def test_board_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "harness_core.publication", None)
    assert harness_cli.main(["board", "append", "example"]) == 1
    assert "board_unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("verb", [["repair"], ["check", "--repair"]])
def test_installed_repair_commands(
    shipped: Path, tmp_path: Path, verb: list[str]
) -> None:
    import os
    import signal
    import subprocess
    import sysconfig

    binary = Path(sysconfig.get_path("scripts")) / "harness"
    pin = hashlib.sha256((shipped / "skills/manifest.json").read_bytes()).hexdigest()
    target = tmp_path / "home"
    process = subprocess.Popen(
        [
            str(binary),
            "skills",
            *verb,
            "--release-root",
            str(shipped),
            "--pin",
            pin,
            "--home",
            "example=" + str(target),
            "--state-dir",
            str(tmp_path / "state"),
            "--json",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
        },
    )
    try:
        out, err = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=10)
    assert process.returncode == 0, err
    assert json.loads(out)["rows"][0]["before"] == "missing"
    assert (target / "centaur").resolve() == shipped / "skills/centaur"


def test_board_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    monkeypatch.setenv("HOME", str(tmp_path))
    body = "Example Δ\r\n".encode()
    board = tmp_path / "board.md"
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(body), encoding="utf-8")
    )
    assert harness_cli.main(["board", "append", str(board), "--zone", "UTC"]) == 0
    assert body in board.read_bytes()
    assert harness_cli.main(["board", "append"]) == 2


def test_check_exit_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [
        "skills",
        "check",
        "--release-root",
        str(tmp_path / "absent"),
        "--state-dir",
        str(tmp_path / "state"),
        "--home",
        "example=" + str(tmp_path / "home"),
        "--pin",
        "0" * 64,
        "--json",
    ]
    for action in ([], ["--repair"]):
        assert harness_cli.main([*args, *action]) == 3
        assert json.loads(capsys.readouterr().out)["issue"] == "unverifiable"
    assert harness_cli.main(["skills", "check", "--help"]) == 0
    assert "3" in capsys.readouterr().out
    assert harness_cli.main(["skills", "check"]) == 2


@pytest.mark.parametrize("pending", [False, True])
def test_link_upgrade_without_exchange(
    shipped: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pending: bool,
) -> None:
    import errno

    from harness_core.skills import placing, swap

    pin = hashlib.sha256((shipped / "skills/manifest.json").read_bytes()).hexdigest()
    new_root = tmp_path / "next"
    shutil.copytree(shipped / "skills", new_root / "skills")
    home = tmp_path / "home"

    def repair(root: Path, directory: Path) -> int:
        return harness_cli.main(
            [
                "skills",
                "check",
                "--repair",
                "--release-root",
                str(root),
                "--pin",
                pin,
                "--home",
                "example=" + str(directory),
                "--state-dir",
                str(tmp_path / "state"),
            ]
        )

    assert repair(shipped, home) == 0
    link = home / "centaur"
    inode = link.lstat().st_ino
    if pending:

        def stop(*_: object) -> None:
            raise OSError("interrupted before publication")

        def gone(*_: object) -> None:
            """A process that is gone takes nothing back."""

        with monkeypatch.context() as changes:
            changes.setattr(placing, "publish", stop)
            changes.setattr(placing, "_withdraw", gone)
            assert repair(new_root, home) == 3

    rename = getattr(swap, "_rename")

    def no_exchange(
        src: int, name: bytes, dst: int, target: bytes, exchange: bool
    ) -> None:
        if exchange:
            raise OSError(errno.EOPNOTSUPP, "exchange")
        rename(src, name, dst, target, exchange)

    monkeypatch.setattr(swap, "_CAPABILITIES", {})
    monkeypatch.setattr(swap, "_rename", no_exchange)
    assert repair(new_root, tmp_path / "fresh") == 0
    capsys.readouterr()
    assert repair(new_root, home) == 3
    out, err = capsys.readouterr()
    assert "reason=skill_link_upgrade_unsupported" in out
    assert "Preserve the existing link" in err
    assert link.lstat().st_ino == inode
    assert link.resolve() == shipped / "skills/centaur"


@pytest.mark.parametrize(
    ("text", "accepted"),
    [
        ("Use send_to_user to send the result.", False),
        ("Call functions.exec to read it.", False),
        ("Use functions.wait for completion.", False),
        ("Call tools.send_to_user()", False),
        ("Use `functions.exec()`.", False),
        ("Read the instructions. Write about exec and wait for feedback.", True),
        ("See functions.execute and send_to_user_guide.", True),
    ],
)
def test_cli_tool_inventory(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    text: str,
    accepted: bool,
) -> None:
    from harness_core import skills

    skill = tmp_path / "skills/example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: example\ndescription: Check\n---\n" + text
    )
    (skill.parent / "manifest.json").write_bytes(
        skills.build_manifest(tmp_path, harness_version="1.0.0")
    )
    denylist = tmp_path / "denylist"
    denylist.write_text("exampleplaceholderforvalidation")
    result = harness_cli.main(
        [
            "skills",
            "validate",
            "--release-root",
            str(tmp_path),
            "--harness-version",
            "1.0.0",
            "--denylist",
            str(denylist),
        ]
    )
    out, err = capsys.readouterr()
    assert result == 0 and out.strip() == "ok: 1 skill"
    assert ("skill_tool_reference" in err) == (not accepted)
    if not accepted:
        assert err.startswith("note: ")
        assert text not in err and str(tmp_path) not in err


def test_copy_required_cli(
    shipped: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = hashlib.sha256((shipped / "skills/manifest.json").read_bytes()).hexdigest()
    directory = tmp_path / "home"
    args = [
        "--release-root",
        str(shipped),
        "--pin",
        pin,
        "--home",
        "example=" + str(directory),
        "--state-dir",
        str(tmp_path / "state"),
        "--json",
    ]
    assert harness_cli.main(["skills", "repair", *args]) == 0
    capsys.readouterr()
    args.append("--copy")
    assert harness_cli.main(["skills", "check", *args]) == 3
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"]
    row = data["rows"][0]
    assert (row["state"], row["reason"]) == ("layout_mismatch", "skill_copy_required")
    assert row["observations"]["files_present"]["outcome"] == "failed"
    assert (directory / "centaur").is_symlink()
    status = harness_cli.main(["skills", "check", "--repair", *args])
    row = json.loads(capsys.readouterr().out)["rows"][0]
    if sys.platform == "darwin":
        assert status == 3
        assert (row["state"], row["reason"]) == (
            "unverifiable",
            "skill_darwin_copy_unsupported",
        )
        assert (directory / "centaur").is_symlink()
        assert (directory / "centaur").resolve() == shipped / "skills/centaur"
        return
    assert status == 0
    assert (row["before"], row["state"]) == ("layout_mismatch", "ok")
    assert not (directory / "centaur").is_symlink()
    assert harness_cli.main(["skills", "check", *args]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
