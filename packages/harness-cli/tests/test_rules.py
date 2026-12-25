"""Exercise the public rules commands against isolated, disposable homes only."""

import json
import os
import signal
import stat
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import files, rules, skills
from harness_core.errors import HarnessError
from harness_core.rules.publish import publish_bytes, staging
from harness_core.skills import swap, tree

PERSONAL = "This private sentence belongs to the example author."
BEGIN = b"<!-- BEGIN agent-harness"
END = b"<!-- END agent-harness -->"


def team(number: int, text: str = "Check your work.") -> bytes:
    data = f"<!-- Team rules, version {number} -->\n{text}\n".encode()
    Path("team/agents.md").write_bytes(data)
    return data


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "home"
    base.mkdir()
    for key in os.environ.copy():
        if key.startswith(("XDG_", "GIT_")) or key in (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "T3CODE_HOME",
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setenv("PATH", str(base))
    root = tmp_path / "checkout"
    for folder in (
        "packages/harness-cli",
        "packages/harness-core",
        "team",
        "skills/example",
    ):
        (root / folder).mkdir(parents=True)
    monkeypatch.chdir(root)
    Path("pyproject.toml").touch()
    Path("skills/example/SKILL.md").write_text(
        "---\nname: example\ndescription: Check an example.\n---\n# Example\n"
    )
    Path("skills/manifest.json").write_bytes(
        skills.build_manifest(root, harness_version=version("harness-core"))
    )
    team(1)
    return base


def call(capsys: pytest.CaptureFixture[str], *args: str, expected: int = 0) -> str:
    status = harness_cli.main(list(args))
    out, err = capsys.readouterr()
    assert PERSONAL not in out + err
    assert status == expected, (out, err)
    return out + err


def report(
    capsys: pytest.CaptureFixture[str], command: str, expected: int = 0
) -> dict[str, Any]:
    out = call(capsys, command, "--json", expected=expected)
    assert str(Path.home()) not in out
    return json.loads(out)


def snapshot(path: Path) -> tuple[int, int, int, bytes]:
    info = path.lstat()
    return info.st_ino, info.st_mtime_ns, stat.S_IMODE(info.st_mode), path.read_bytes()


def profile(home: Path) -> Path:
    folder = home / ".t3/userdata/providers/antigravity/example"
    folder.mkdir(parents=True)
    return folder / "GEMINI.md"


def test_short_preview(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    claude = home / ".claude/CLAUDE.md"
    codex = home / ".codex/AGENTS.md"
    gemini = home / ".gemini/GEMINI.md"
    for path in (claude, codex, gemini):
        path.parent.mkdir()
    claude.write_bytes(PERSONAL.encode() + b"\r\n")
    codex.write_text(PERSONAL)
    paths = (claude, codex, gemini, profile(home))
    before = [snapshot(p) if p.exists() else None for p in paths]
    text = "\n".join(f"Example rule {i}." for i in range(50))
    team(1, text)
    preview = call(capsys, "rules", "show")
    assert preview.count("Example rule 49.") == 1
    assert (
        text in preview
        and BEGIN.decode() not in preview
        and END.decode() not in preview
    )
    assert preview == call(capsys, "rules", "add", "--dry-run")
    assert preview.count("20,000 tokens") == 2 and "rules show" not in preview
    assert preview.count("will be created") == 2
    assert "at the end" in preview and "new line break" in preview
    for path in paths:
        assert preview.count(str(path.relative_to(home))) == 1
    assert before == [snapshot(p) if p.exists() else None for p in paths]
    call(capsys, "rules", "add")
    for path, old in zip(paths, before, strict=True):
        assert (
            f"{len(old[3]) if old else 0} bytes before, {path.stat().st_size} bytes after"
            in preview
        )
    current = call(capsys, "rules", "show")
    assert current.count("in place") == 4 and BEGIN.decode() not in current
    team(2)
    update = call(capsys, "rules", "show")
    assert update.count("replaced") == 4 and BEGIN.decode() not in update
    assert update == call(capsys, "rules", "add", "--dry-run")


def test_preview_preserves_removal_and_pending_advice(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    before = snapshot(path)
    removal = call(capsys, "rules", "remove", "--dry-run")
    assert "are absent" in removal and "will be added" not in removal
    staging(path).mkdir()
    text = call(capsys, "rules", "show")
    assert staging(path).name in text and "will be added" not in text
    assert text == call(capsys, "rules", "add", "--dry-run", expected=3)
    assert snapshot(path) == before and staging(path).is_dir()


def test_same_manual_block_once(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for path in (profile(home), home / ".codex/AGENTS.md"):
        path.parent.mkdir(exist_ok=True)
        path.write_text(PERSONAL)
        path.chmod(0o444)
    text = call(capsys, "rules", "show")
    assert text.count("Check your work.") == 1
    assert text.count("block 1 above") == 2
    assert "v1 join " in text


@pytest.mark.parametrize("reason", ["read-only", "edited", "repository"])
def test_manual_preview(
    home: Path, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    path = profile(home)
    path.write_bytes(PERSONAL.encode() + b"\r\n")
    if reason == "edited":
        call(capsys, "rules", "add")
        path.write_bytes(
            path.read_bytes().replace(b"Check your work.", b"Example change.")
        )
    elif reason == "repository":
        (path.parent / ".git").mkdir()
    else:
        path.chmod(0o444)
    (home / ".codex").mkdir()
    before = snapshot(path)
    text = call(capsys, "rules", "show")
    assert text.count("Check your work.") == 1
    assert text.count(BEGIN.decode()) == 1 and text.count(END.decode()) == 1
    assert text.count("20,000 tokens") == 1
    assert (
        rules.Team.parse(Path("team/agents.md").read_bytes())
        .block(b"file", b"\r\n")
        .decode()
        in text
    )
    assert "manual" in text.lower() and "Example change." not in text
    assert text == call(capsys, "rules", "add", "--dry-run", expected=3)
    assert snapshot(path) == before and not (home / ".codex/AGENTS.md").exists()


@pytest.mark.parametrize(
    "data",
    [
        None,
        b"",
        b"\n",
        pytest.param(PERSONAL.encode(), id="no-final-line-break"),
        b"\xef\xbb\xbf",
        b"\xef\xbb\xbfexample\r\n",
        b"a\r\nb\nc\r\n",
        b"example\n\n",
    ],
)
def test_round_trip(
    home: Path, capsys: pytest.CaptureFixture[str], data: bytes | None
) -> None:
    path = profile(home)
    if data is not None:
        path.write_bytes(data)
        path.chmod(0o640)
    preview = call(capsys, "rules", "show")
    assert BEGIN.decode() not in preview and END.decode() not in preview
    assert "GEMINI.md" in preview
    assert "harness onboard" in preview and "harness rules remove" in preview
    dry = call(capsys, "rules", "add", "--dry-run")
    assert "Check your work." in dry
    assert not call(capsys, "rules", "status").count("updated to")
    initial = report(capsys, "onboard")
    assert "rules show" in json.dumps(initial) and "rules add" in json.dumps(initial)
    assert path.exists() == (data is not None)
    if data is not None:
        assert path.read_bytes() == data
    call(capsys, "rules", "add")
    before = snapshot(path)
    assert before[2] == (0o600 if data is None else 0o640)
    assert before[3].startswith(data or b"") and before[3].count(BEGIN) == 1
    assert "no changes" in call(capsys, "rules", "add").lower()
    assert not report(capsys, "onboard")["changes"]
    team(3, "Check the result.")
    doctor = report(capsys, "doctor", 3)
    assert any(
        x["section"] == "rules" and x["state"] == "fix" for x in doctor["checks"]
    )
    call(capsys, "rules", "status", expected=3)
    assert snapshot(path) == before
    updated = report(capsys, "onboard")
    assert updated["changes"] == [
        "Team rules updated to version 3 in T3 Antigravity 1."
    ]
    assert (
        path.read_bytes().startswith(data or b"")
        and b"Check the result." in path.read_bytes()
    )
    assert snapshot(path)[2] == before[2]
    after = snapshot(path)
    call(capsys, "rules", "remove", "--dry-run")
    assert snapshot(path) == after
    call(capsys, "rules", "remove")
    if data is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == data and snapshot(path)[2] == 0o640
    call(capsys, "rules", "remove")


def test_quiet_without_source(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    call(capsys, "rules", "add")
    Path("team/agents.md").unlink()
    for action in ("status", "show", "add"):
        assert (
            call(capsys, "rules", action).strip()
            == "This repository has no team rules yet."
        )
    for command, code in (("doctor", 3), ("onboard", 0)):
        assert all(
            x["section"] != "rules" for x in report(capsys, command, code)["checks"]
        )
    call(capsys, "rules", "remove")
    assert not path.exists()


def test_preserve_edits(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    report(capsys, "onboard")
    call(capsys, "rules", "add")
    path.write_text(path.read_text().replace("Check your work.", PERSONAL))
    before = snapshot(path)
    team(2)
    for command in ("doctor", "onboard"):
        checks = report(capsys, command)["checks"]
        assert any(
            c["section"] == "rules"
            and c["note"]
            and "hand" in c["message"]
            and "show" in c["next"]
            for c in checks
        )
    assert "line" in call(capsys, "rules", "show").lower()
    call(capsys, "rules", "status")
    for action in ("add", "remove"):
        call(capsys, "rules", action, expected=3)
    assert snapshot(path) == before


# Append the new version and SHA-256 here in the same commit as team/agents.md.
TEAM_VERSIONS: dict[int, str] = {
    1: "7b08326441d4aa0a5bbb63dc3388318fb8d83a9c11eccea4ff35b0bd870ec714",
    2: "854b59d30661b97819c5a9d025ee5e84f066776b5b7a5eec8389a0c47f81efc2",
    3: "42ed17c8fe502297635a9a93f1c329bbb0f73371424aa863147c5b636d2fb862",
    4: "ba3d8a500cdb6def25e473ea1ef0c89c291d49fcde27ee875762979c6ab09d30",
    5: "185bc107f06afebb1756dda0e858b01765274efb5a8f4d3a3140861933030d77",
    6: "3f7a3236ee01f88d1fa579cecbe1e9940820341767dde9b38063cf8485bc45e2",
    7: "aea5f40346b872ef86be0099c9d6e9575a8469349216f0b49c29d3863bbf1689",
    8: "b02527abc07baeb8b24e67f4465d13a7efc55d91fe08905e1c154b7dd1cc2c57",
}


def verify_version(source: rules.Team, pins: dict[int, str]) -> None:
    assert source.version == max(pins, default=0) and pins.get(
        source.version
    ) == rules.digest(source.body), (
        "Bump the team rules version on the first line of team/agents.md and append "
        "the new version and SHA-256 to TEAM_VERSIONS in test_rules.py."
    )


def test_shipped_version() -> None:
    source = rules.source(Path(__file__).resolve().parents[3])
    if source is None:
        assert not TEAM_VERSIONS, "Restore team/agents.md"
    else:
        verify_version(source, TEAM_VERSIONS)


def test_digest_guard(home: Path) -> None:
    pins = {1: rules.digest(team(1))}
    verify_version(rules.Team.parse(team(1)), pins)
    with pytest.raises(AssertionError, match="Bump"):
        verify_version(rules.Team.parse(team(1, "Other.")), pins)
    pins[2] = rules.digest(team(2))
    verify_version(rules.Team.parse(team(2)), pins)
    with pytest.raises(AssertionError, match="Bump"):
        verify_version(rules.Team.parse(team(1)), pins)


@pytest.mark.parametrize(
    "kind",
    [
        "two",
        "half",
        "end-only",
        "bad-header",
        "nested",
        "newer",
        "other",
        "read-only",
        "git",
        "invalid",
        "source-import",
    ],
)
def test_blocked(home: Path, capsys: pytest.CaptureFixture[str], kind: str) -> None:
    path = profile(home)
    report(capsys, "onboard")
    data = rules.Team.parse(team(2)).block()
    team(3)
    if kind == "two":
        data *= 2
    if kind == "half":
        data = data.split(END)[0]
    if kind == "end-only":
        data = END + b"\n"
    if kind == "bad-header":
        data = data.replace(b"v1 ", b"v2 ")
    if kind == "nested":
        data = data.replace(END, data + END)
    if kind == "newer":
        team(1)
    if kind == "other":
        team(2, "Other.")
    if kind == "git":
        (path.parent / ".git").touch()
    if kind == "invalid":
        data += b"\xff"
    if kind == "source-import":
        data = b"@[example](other)\n" + data
    path.write_bytes(PERSONAL.encode() + b"\n" + data)
    if kind == "read-only":
        path.chmod(0o400)
    before = snapshot(path)
    for command in ("doctor", "onboard"):
        result = report(capsys, command, 3)
        assert not result["changes"]
        assert any(
            c["section"] == "rules" and not c["note"] and c["state"] == "you"
            for c in result["checks"]
        )
        if kind == "newer":
            assert "git pull" in json.dumps(result)
        if kind == "other":
            assert "another copy" in json.dumps(result)
    call(capsys, "rules", "status", expected=3)
    call(capsys, "rules", "add", expected=3)
    assert snapshot(path) == before


@pytest.mark.parametrize(
    "kind", ["hard", "foreign-name", "broken", "dir", "owned", "repository"]
)
def test_manual(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = profile(home)
    report(capsys, "onboard")
    other = home / ("other" if kind == "foreign-name" else "AGENTS.md")
    if kind != "broken":
        other.write_bytes(rules.Team.parse(team(1)).block())
    if kind == "dir":
        other.unlink()
        other.mkdir()
    if kind == "hard":
        os.link(other, path)
    elif kind == "repository":
        (path.parent / ".git").mkdir()
        path.write_bytes(other.read_bytes())
    else:
        path.symlink_to(other)
    original = tree.read
    opened: list[Path] = []

    def record(
        target: Path, info: os.stat_result | None = None, *, digest: bool = False
    ) -> bytes:
        opened.append(target)
        return original(target, info, digest=digest)

    monkeypatch.setattr(tree, "read", record)
    checked = kind in ("owned", "repository")
    out = call(capsys, "rules", "status")
    assert ("in place" if checked else "link") in out
    if not checked:
        assert other not in opened and path not in opened
    before = path.lstat()
    team(2)
    result = report(capsys, "onboard", 3 if checked else 0)
    assert not result["changes"]
    call(capsys, "rules", "add", expected=3)
    call(capsys, "rules", "remove", expected=3)
    assert (
        path.lstat().st_ino == before.st_ino
        and path.lstat().st_mtime_ns == before.st_mtime_ns
    )


def test_overrides(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable, subdir in (
        ("T3CODE_HOME", "custom"),
        ("CLAUDE_CONFIG_DIR", "one"),
        ("CODEX_HOME", "two"),
    ):
        (home / subdir).mkdir()
        monkeypatch.setenv(variable, "~/" + subdir)
    selected = [home / "one/CLAUDE.md", home / "two/AGENTS.md"]
    for key in ("acme", "example"):
        p = home / "custom/userdata/providers/antigravity" / key / "GEMINI.md"
        p.parent.mkdir(parents=True)
        selected.append(p)
    default = profile(home)
    call(capsys, "rules", "add")
    assert all(p.is_file() for p in selected) and not default.exists()
    assert not (home / ".agents").exists()
    hidden = selected[1].with_name("AGENTS.override.md")
    hidden.write_text(PERSONAL)
    team(2)
    before = snapshot(selected[1])
    out = report(capsys, "onboard", 3)
    assert "AGENTS.override.md" in json.dumps(out)
    assert snapshot(selected[1]) == before
    hidden.write_text(" \n")
    assert report(capsys, "onboard")["changes"] == [
        "Team rules updated to version 2 in Codex."
    ]
    monkeypatch.setenv("T3CODE_HOME", "relative")
    assert "full path" in call(capsys, "rules", "add", expected=1)


@pytest.mark.parametrize(
    ("folder", "file", "size"),
    [(".claude", "CLAUDE.md", 4 * 1024 * 1024), (".gemini", "GEMINI.md", 24_000)],
)
def test_whole_file_budget(
    home: Path, capsys: pytest.CaptureFixture[str], folder: str, file: str, size: int
) -> None:
    path = home / folder / file
    path.parent.mkdir()
    length = size - len(rules.Team.parse(team(1)).block())
    original = b"\xef\xbb\xbf" + "é".encode() + b"x" * (length - 6) + b"\n"
    path.write_bytes(original + b"\n")
    before = snapshot(path)
    assert str(size + 1) in call(capsys, "rules", "add", expected=3)
    assert snapshot(path) == before
    path.write_bytes(original)
    call(capsys, "rules", "add")
    assert path.stat().st_size == size
    before = snapshot(path)
    team(2, "Check your work.!")
    call(capsys, "rules", "status", expected=3)
    assert snapshot(path) == before
    call(capsys, "rules", "remove")
    assert path.read_bytes() == original


def test_large_global_and_import(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home_c = home / ".codex"
    home_c.mkdir()
    path = home_c / "AGENTS.md"
    path.write_bytes(b"x" * 131072 + b"\n")
    claude = home / ".claude/CLAUDE.md"
    claude.parent.mkdir()
    claude.write_text("@../.codex/AGENTS.md\n")
    before = snapshot(claude)
    assert "project" in call(capsys, "rules", "add", expected=3)
    assert snapshot(claude) == before and path.read_bytes().endswith(END + b"\n")


def start_child(code: str, *args: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-B", "-c", code, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def finish_child(child: subprocess.Popen[bytes]) -> int:
    try:
        out, err = child.communicate(timeout=20)
        assert PERSONAL.encode() not in out + err
        return child.returncode
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.communicate()


INTERRUPT = """
import os, signal, sys
from harness_core import files
from harness_core.skills import swap
import harness_cli

at,action=sys.argv[1:]
def kill():
    os.kill(os.getpid(),signal.SIGKILL)
write=files.write_all
def writing(fd,data):
    if at=='partial':
        write(fd,data[:5])
        kill()
    write(fd,data)
    if at=='written':kill()
files.write_all=writing
move=swap.move_at
def moving(*args,**kwargs):
    if at=='before':kill()
    move(*args,**kwargs)
    if at=='after':kill()
swap.move_at=moving
rmdir=os.rmdir
def cleaning(*args,**kwargs):
    if at=='cleaning':kill()
    rmdir(*args,**kwargs)
os.rmdir=cleaning
raise SystemExit(harness_cli.main(['rules',action]))
"""


@pytest.mark.parametrize(
    ("at", "action"),
    [(s, "add") for s in ("partial", "written", "before", "after", "cleaning")]
    + [("before", "remove"), ("after", "remove"), ("cleaning", "remove")],
)
def test_interrupted(
    home: Path, capsys: pytest.CaptureFixture[str], at: str, action: str
) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    path.chmod(0o640)
    if action == "remove":
        call(capsys, "rules", "add")
    old = snapshot(path)
    proposed = rules.inspect(
        path, rules.Team.parse(team(1)), remove=action == "remove"
    ).after
    assert finish_child(start_child(INTERRUPT, at, action)) == -signal.SIGKILL
    assert path.read_bytes() == (proposed if at in ("after", "cleaning") else old[3])
    assert snapshot(path)[2] == old[2]
    assert stat.S_IMODE(staging(path).stat().st_mode) == 0o700
    assert all(PERSONAL not in x.name for x in home.rglob("*"))
    call(capsys, "rules", action)
    assert path.read_bytes() == proposed and not staging(path).exists()


@pytest.mark.parametrize("operation", ["add", "remove"])
def test_concurrent(
    home: Path, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    if operation == "remove":
        call(capsys, "rules", "add")
        team(2)
    command = "import sys,harness_cli;raise SystemExit(harness_cli.main(['rules',sys.argv[1]]))"
    children = [start_child(command, op) for op in ("add", operation)]
    codes = [finish_child(c) for c in children]
    assert 0 in codes and set(codes) <= {0, 3}
    assert path.read_text().startswith(PERSONAL)
    assert path.read_bytes().count(BEGIN) <= 1
    call(capsys, "rules", "add")
    assert path.read_bytes().count(BEGIN) == 1
    call(capsys, "rules", "remove")
    assert path.read_text() == PERSONAL


@pytest.mark.parametrize("name", ["CLAUDE.md", "settings.json"])
@pytest.mark.parametrize("when", ["recheck", "create", "rollback", "remove"])
def test_retry_after_editor_save(
    home: Path, capsys: pytest.CaptureFixture[str], name: str, when: str
) -> None:
    path = home / ".claude" / name
    path.parent.mkdir()
    before = None if when == "create" else b"ORIGINAL_A\n"
    after = None if when == "remove" else b"CANDIDATE_B\n"
    if before:
        path.write_bytes(before)
    calls = 0

    def recheck() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            path.write_bytes(b"EDITOR_INPLACE_C\n")
            if when == "recheck":
                raise ValueError

    error = {"create": FileExistsError, "recheck": ValueError}.get(when, HarnessError)
    with pytest.raises(error):
        publish_bytes(
            path,
            before,
            after,
            path.stat() if before else None,
            write=True,
            recheck=recheck,
            on_success=lambda: pytest.fail("lost race"),
        )
    assert calls == 2 and path.read_bytes() == b"EDITOR_INPLACE_C\n"
    assert not staging(path).exists()
    if name == "CLAUDE.md":
        call(capsys, "rules", "status")
        call(capsys, "rules", "add")
        call(capsys, "rules", "remove")
        assert path.read_bytes() == b"EDITOR_INPLACE_C\n"
    else:
        publish_bytes(
            path,
            path.read_bytes(),
            b"RETRY\n",
            path.stat(),
            write=True,
            recheck=lambda: None,
        )
        assert path.read_bytes() == b"RETRY\n"


def test_unexpected_staged_edit_survives_abort(home: Path) -> None:
    path = profile(home)
    path.write_bytes(b"original")
    folder = staging(path)

    def recheck() -> None:
        if folder.exists():
            path.write_bytes(b"new")
            next(folder.iterdir()).write_bytes(b"unrecognized")
            raise ValueError

    with pytest.raises(ValueError):
        publish_bytes(
            path,
            path.read_bytes(),
            b"candidate",
            path.stat(),
            write=True,
            recheck=recheck,
        )
    assert path.read_bytes() == b"new"
    assert next(folder.iterdir()).read_bytes() == b"unrecognized"


@pytest.mark.parametrize("when", ["before", "exchange", "after"])
def test_editor_wins(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    path = profile(home)
    path.write_text("Old.")
    original = files.write_all
    move = swap.move_at

    def save():
        copy = path.with_suffix(".example")
        copy.write_text(PERSONAL)
        copy.replace(path)

    def write(fd: int, data: bytes) -> None:
        original(fd, data)
        if when == "before":
            save()

    def exchange(*args: Any, **kwargs: Any) -> None:
        if when == "exchange":
            save()
        move(*args, **kwargs)
        if when == "after":
            save()

    monkeypatch.setattr(files, "write_all", write)
    monkeypatch.setattr(swap, "move_at", exchange)
    out = call(capsys, "rules", "add", expected=3)
    assert path.read_text() == PERSONAL and staging(path).name in out
    assert "added to version" not in out


def test_unrecognized_stage(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    before = snapshot(path)
    folder = staging(path)
    folder.mkdir(mode=0o700)
    file = folder / "example"
    file.write_text("Keep.")
    assert folder.name in call(capsys, "rules", "add", expected=3)
    assert snapshot(path) == before and file.read_text() == "Keep."


def test_invalid_source_and_usage(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = profile(home)
    for data in (b"", b"\xff", b"example", b"<!-- Team rules, version 1 -->\n" + BEGIN):
        Path("team/agents.md").write_bytes(data)
        call(capsys, "rules", "add", expected=1)
        assert not path.exists()
    for args in ([], ["bad"], ["status", "--dry-run"], ["add", "--force"]):
        call(capsys, "rules", *args, expected=2)
    call(capsys, "rules", "--help")


def test_hand_placed(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    (path.parent / ".git").mkdir()
    text = call(capsys, "rules", "show")
    block = text[text.index(BEGIN.decode()) : text.index(END.decode()) + len(END)]
    path.write_text(block)
    before = snapshot(path)
    assert "in place" in call(capsys, "rules", "status")
    team(2)
    assert "version control" in call(capsys, "rules", "status", expected=3)
    assert snapshot(path) == before


def test_block_in_middle(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    call(capsys, "rules", "add")
    data = path.read_bytes() + b"Trailing text.\n"
    path.write_bytes(data)
    team(2)
    call(capsys, "rules", "add")
    assert path.read_bytes().startswith(PERSONAL.encode() + b"\n")
    call(capsys, "rules", "remove")
    assert path.read_bytes() == PERSONAL.encode() + b"\nTrailing text.\n"


def test_recovery_diagnosis(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    assert finish_child(start_child(INTERRUPT, "before", "add")) == -signal.SIGKILL
    path.write_bytes(BEGIN + b"\n")
    before = snapshot(path)
    for action in ("status", "add"):
        assert staging(path).name in call(capsys, "rules", action, expected=3)
    assert snapshot(path) == before and staging(path).is_dir()


def test_extra_global_rules(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    other = path.with_name("AGENTS.md")
    other.write_bytes(rules.Team.parse(team(1)).block())
    assert "already" in call(capsys, "rules", "add", expected=3)
    assert not path.exists()


@pytest.mark.parametrize(
    "relative",
    ["AGENTS.override.md", "AGENTS.md", "config/AGENTS.md", "config/GEMINI.md"],
)
@pytest.mark.parametrize(
    "kind", ["link", "linked-rules", "unreadable", "broken", "encoding"]
)
def test_related_instruction(
    home: Path, capsys: pytest.CaptureFixture[str], relative: str, kind: str
) -> None:
    override = relative == "AGENTS.override.md"
    path = home / (".codex/AGENTS.md" if override else ".gemini/GEMINI.md")
    other = path.parent / relative
    other.parent.mkdir(parents=True)
    path.write_text(PERSONAL)
    target = home / "example" / other.name
    target.parent.mkdir()
    if kind in ("link", "linked-rules", "broken"):
        other.symlink_to(target)
        if kind == "link":
            target.write_text(" \n" if override else PERSONAL)
        elif kind == "linked-rules":
            target.write_bytes(rules.Team.parse(team(1)).block())
    elif kind == "encoding":
        other.write_bytes(b"\xff")
    else:
        other.write_text(PERSONAL)
        other.chmod(0)
    before = snapshot(path)
    inode = other.lstat().st_ino
    original = snapshot(target) if target.exists() else None
    if kind == "link":
        call(capsys, "rules", "status")
        call(capsys, "rules", "add")
        assert BEGIN in path.read_bytes()
        call(capsys, "rules", "remove")
        assert path.read_text() == PERSONAL
    else:
        for action in ("status", "add"):
            out = call(capsys, "rules", action, expected=3)
            assert relative in out
            if kind == "linked-rules":
                assert ("hides" if override else "already") in out
            else:
                assert "[unknown]" in out and "read" in out
        assert snapshot(path) == before
    assert other.lstat().st_ino == inode
    assert (snapshot(target) if target.exists() else None) == original


def test_related_instruction_in_setup(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = profile(home)
    other = path.parent / "config/AGENTS.md"
    other.parent.mkdir()
    other.symlink_to(home / "example/AGENTS.md")
    for action in ("doctor", "onboard"):
        checks = report(capsys, action, 3)["checks"]
        row = next(c for c in checks if c["section"] == "rules")
        assert row["state"] == "unknown" and "config/AGENTS.md" in row["message"]
        assert not path.exists()


def test_source_changed_before_publish(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    before = snapshot(path)
    original = files.write_all

    def write(fd: int, data: bytes) -> None:
        original(fd, data)
        team(3)

    monkeypatch.setattr(files, "write_all", write)
    call(capsys, "rules", "add", expected=3)
    assert snapshot(path) == before


@pytest.mark.parametrize("count", [1, 1000])
def test_one_batch(home: Path, capsys: pytest.CaptureFixture[str], count: int) -> None:
    from unittest.mock import patch

    folder = home / ".t3/userdata/providers/antigravity"
    for i in range(count):
        (folder / str(i)).mkdir(parents=True)
    with (
        patch.object(subprocess, "Popen", side_effect=AssertionError),
        patch.object(rules, "source", wraps=rules.source) as source,
    ):
        text = call(capsys, "rules", "status")
        assert text.count("T3 Antigravity") == count and source.call_count == 1


@pytest.mark.parametrize("mode", [0o664, 0o666, 0o4644, 0o2644, 0o1644, 0o464])
def test_owner_mode(home: Path, capsys: pytest.CaptureFixture[str], mode: int) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    path.chmod(mode)
    before = snapshot(path)
    if mode in (0o664, 0o666):
        call(capsys, "rules", "add")
        assert snapshot(path)[2] == mode and BEGIN in path.read_bytes()
        team(2)
        report(capsys, "onboard")
        assert snapshot(path)[2] == mode and b"version 2" in path.read_bytes()
        call(capsys, "rules", "remove")
        assert snapshot(path)[2:] == before[2:]
    else:
        call(capsys, "rules", "add", expected=3)
        assert snapshot(path) == before


@pytest.mark.parametrize("system", [True, False])
def test_file_attributes(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    system: bool,
) -> None:
    path = profile(home)
    path.write_text(PERSONAL)
    attrs = ["security.selinux"] if system else ["security.selinux", "user.example"]

    def attributes(*args: object, **kwargs: object) -> list[str]:
        return attrs

    monkeypatch.setattr(os, "listxattr", attributes, raising=False)
    before = snapshot(path)
    call(capsys, "rules", "add", expected=0 if system else 3)
    if system:
        assert BEGIN in path.read_bytes()
    else:
        assert snapshot(path) == before


@pytest.mark.parametrize(
    "content",
    [
        "@my-notes.md",
        "Ask @example before you deploy.",
        "Use @types/node here.",
        """~~~python
@app.route('/')
@marked.md
~~~""",
        "See `@marked.md`.",
        "@unresolved.md",
        "@~/missing.md",
        "@missing/AGENTS.md",
        "\n    @marked.md",
        "@example.json",
    ],
)
def test_ordinary_references(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    content: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = home / ".claude/CLAUDE.md"
    path.parent.mkdir()
    path.write_text(content + "\n" + PERSONAL)
    path.with_name("my-notes.md").write_text(PERSONAL)
    path.with_name("marked.md").write_bytes(rules.Team.parse(team(1)).block())
    path.with_name("example.json").touch()
    reader = tree.read

    def read(
        target: Path, info: os.stat_result | None = None, *, digest: bool = False
    ) -> bytes:
        assert target.name not in ("example.json", "marked.md")
        return reader(target, info, digest=digest)

    monkeypatch.setattr(tree, "read", read)
    before = snapshot(path)
    call(capsys, "rules", "add")
    assert BEGIN in path.read_bytes()
    call(capsys, "rules", "remove")
    assert snapshot(path)[2:] == before[2:]


@pytest.mark.parametrize(
    "kind", ["relative", "home", "absolute", "space", "codex", "profile"]
)
def test_rules_import(
    home: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    path = home / ".claude/CLAUDE.md"
    path.parent.mkdir()
    target = home / ("some notes.md" if kind == "space" else "notes.md")
    if kind == "codex":
        target = home / ".codex/AGENTS.md"
        target.parent.mkdir()
    elif kind == "profile":
        target = profile(home)
    else:
        target.write_bytes(rules.Team.parse(team(1)).block())
    ref = {"home": "~/notes.md", "absolute": str(target)}.get(
        kind, os.path.relpath(target, path.parent)
    )
    path.write_text("Read @" + ref.replace(" ", "\\ ") + "\n" + PERSONAL)
    before = snapshot(path)
    assert "import" in call(capsys, "rules", "add", expected=3).lower()
    assert snapshot(path) == before and BEGIN in target.read_bytes()


@pytest.mark.parametrize("kind", ["current", "empty", "hard", "broken", "other"])
def test_linked_folder(
    home: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    target = home / "example/AGENTS.md"
    (home / ".codex").symlink_to(target.parent)
    if kind != "broken":
        target.parent.mkdir()
    if kind == "other":
        target.symlink_to(home / "other")
        (home / "other").write_text(PERSONAL)
    if kind in ("current", "hard"):
        target.write_bytes(rules.Team.parse(team(1)).block())
        if kind == "hard":
            os.link(target, home / "other")
    before = snapshot(target) if target.exists() else None
    status = call(capsys, "rules", "status")
    if kind == "current":
        assert "in place" in status
        team(2)
        assert "link" in call(capsys, "rules", "status", expected=3)
    else:
        assert "link" in status
    for action in ("add", "remove"):
        call(capsys, "rules", action, expected=3)
    assert (snapshot(target) if target.exists() else None) == before


@pytest.mark.parametrize(
    "args",
    [
        ("show",),
        ("status",),
        ("add",),
        ("add", "--dry-run"),
        ("remove",),
        ("remove", "--dry-run"),
    ],
)
def test_no_agent_homes(
    home: Path, capsys: pytest.CaptureFixture[str], args: tuple[str, ...]
) -> None:
    out = call(capsys, "rules", *args, expected=3 if args[0] == "add" else 0)
    assert out.count("Not set up here: Claude Code, Codex, Antigravity.") == 1
    assert out.count("No changes.") == 1
    if args[0] == "add":
        assert "Open" in out and "once" in out and "rules add" in out
    if args in (("show",), ("add", "--dry-run")):
        assert "Check your work." in out
    assert not list(home.iterdir())


def test_partial_agent_homes(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = profile(home)
    for action in ("show", "add", "status", "remove"):
        out = call(capsys, "rules", action)
        assert out.count("Not set up here: Claude Code, Codex, Antigravity.") == 1
        assert "T3 Antigravity 1" in out and "No changes." not in out
        assert path.exists() == (action in ("add", "status"))


def test_unused_agents(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    profile(home)
    status = call(capsys, "rules", "status")
    assert status.count("Not set up here: Claude Code, Codex, Antigravity.") == 1
    assert "T3 Antigravity 1 team rules" in status
    for command, code in (("doctor", 3), ("onboard", 0)):
        rows = [
            c
            for c in report(capsys, command, code)["checks"]
            if c["section"] == "rules"
        ]
        assert len(rows) == 1 and rows[0]["code"] == "rules.missing"


def test_wrong_checkout(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)
    assert "Open the agent-harness folder and try again." in call(
        capsys, "rules", "status", expected=1
    )
