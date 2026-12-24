"""Git can lose a commit that several fetches bring at once (docs/git-packs.md). All of it with the real Git."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import harness_cli
from harness_core import git_packs, land, paths, radar
from harness_core.errors import HarnessError
from harness_core.leak import repository

REAL = shutil.which("git") or "git"


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A person with Git settings of their own, and none of the machine's."""
    folder = tmp_path / "home"
    folder.mkdir()
    for name in [one for one in os.environ if one.startswith(("GIT_", "XDG_", "T3"))]:
        monkeypatch.delenv(name)
    for name, value in {
        "HOME": str(folder),
        "GIT_CONFIG_NOSYSTEM": "1",
        "HARNESS_COLOPHON_BIN": "/nonexistent/x",
        **{f"GIT_{a}_NAME": "x" for a in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{a}_EMAIL": "x@example.invalid" for a in ("AUTHOR", "COMMITTER")},
    }.items():
        monkeypatch.setenv(name, value)
    return folder


def git(repo: Path, *args: str, ok: bool = True) -> str:
    done = subprocess.run(
        [REAL, "-C", str(repo), *args], capture_output=True, text=True
    )
    assert not ok or not done.returncode, done.stderr
    return done.stdout.strip() if ok else done.stderr


def commit(repo: Path, name: str) -> str:
    for n in range(6):
        (repo / f"f{n}").write_text(f"{name} {n}\n" * 50)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


def packs(repo: Path) -> set[Path]:
    return {*(repo / ".git/objects/pack").glob("pack-*")}


@pytest.fixture
def two(tmp_path: Path) -> tuple[Path, Path]:
    """A repository, and one that fetches from it. Each fetch leaves a pack of its own."""
    source, shop = tmp_path / "source", tmp_path / "work/shop"
    for repo in (source, shop):
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
    commit(source, "one")
    git(shop, "config", "fetch.unpackLimit", "1")
    git(shop, "config", "maintenance.auto", "false")
    git(shop, "remote", "add", "origin", str(source))
    git(shop, "fetch", "-q")
    git(shop, "switch", "-q", "main")
    return source, shop


def lose(source: Path, shop: Path, *branches: str) -> list[str]:
    """New branches, fetched, and their pack is gone. Their names stand."""
    new: list[str] = []
    for branch in branches:
        git(source, "switch", "-qc", branch, "main")
        new.append(commit(source, branch))
    before = packs(shop)
    git(shop, "fetch", "-q", "origin")
    for file in packs(shop) - before:
        file.unlink()
    return new


# --- what Git does --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["maintenance run --auto --quiet", "gc -q"])
@pytest.mark.parametrize("protected", [False, True])
def test_the_setting_keeps_a_commit_that_is_fetched_again_while_git_packs(
    two: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    protected: bool,
) -> None:
    """The exact moment, and no luck: the mark of the second fetch comes after Git has listed the packs.

    If this fails without the setting (`protected` is False), Git has mended it. Then the setting can go.
    """
    source, shop = two
    for name in ("two", "three"):
        commit(source, name)
        git(shop, "fetch", "-q")
    before = packs(shop)
    new = commit(source, "four")
    git(shop, "fetch", "-q")
    (mark,) = (
        x.with_suffix(".keep") for x in packs(shop) - before if x.suffix == ".pack"
    )
    if protected:
        assert git_packs.write() is None
    wrap = tmp_path / "exec"
    wrap.mkdir()
    for file in Path(git(shop, "--exec-path")).iterdir():
        if file.name != "git":
            (wrap / file.name).symlink_to(file)
    (wrap / "git").write_text(
        f'#!/bin/sh\ncase "$1" in pack-objects) : > "{mark}";; esac\nexec "{REAL}" "$@"\n'
    )
    (wrap / "git").chmod(0o755)
    with monkeypatch.context() as during:
        during.setenv("GIT_EXEC_PATH", str(wrap))
        git(shop, "config", "maintenance.autoDetach", "false")
        git(shop, *command.split())
    assert mark.exists() is False
    assert (git_packs.lost(shop) is None) is protected
    listed = git(shop, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    assert (new in listed) is protected


# --- the setting of the machine --------------------------------------------------------------------------------------------


def doctor(
    capsys: pytest.CaptureFixture[str], *words: str
) -> tuple[dict[str, str], str]:
    capsys.readouterr()
    harness_cli.main([*words, "--json"])
    said = json.loads(capsys.readouterr().out)
    (found,) = (x for x in said["checks"] if x["code"] == "git.kept_packs")
    return found, " ".join(x for x in said["changes"] if git_packs.SETTING in x)


def test_only_onboard_and_a_repair_write_the_setting_and_once(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = home / ".gitconfig"
    file.write_text("[user]\n\tname = Somebody\n")
    found, changed = doctor(capsys, "doctor")
    assert found["state"] == "fix" and git_packs.SET in found["next"] and not changed
    assert file.read_text() == "[user]\n\tname = Somebody\n"
    found, changed = doctor(capsys, "doctor", "--fix")
    assert found["state"] == "ok" and "commits with a name" in found["message"]
    assert str(file) in changed and git_packs.BACK in changed
    now = file.read_text()
    assert (
        now.startswith("[user]\n\tname = Somebody\n")
        and "packKeptObjects = true" in now
    )
    for words in (["onboard"], ["doctor", "--fix"], ["doctor"]):
        found, changed = doctor(capsys, *words)
        assert found["state"] == "ok" and not changed and file.read_text() == now
    subprocess.run(git_packs.BACK.split(), check=True)
    assert doctor(capsys, "onboard")[1] and git_packs.setting().value


@pytest.mark.parametrize("value", ["false", "0", "no", "true", "yes"])
@pytest.mark.parametrize("place", ["own", "include", "xdg"])
def test_what_somebody_has_set_stays(
    home: Path, capsys: pytest.CaptureFixture[str], value: str, place: str
) -> None:
    text = f"[repack]\n\tpackKeptObjects = {value}\n"
    file = (
        home
        / {"own": ".gitconfig", "include": "more", "xdg": ".config/git/config"}[place]
    )
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    if place == "include":
        (home / ".gitconfig").write_text("[include]\n\tpath = more\n")
    before = {x: x.read_bytes() for x in home.rglob("*config") if x.is_file()}
    found, changed = doctor(capsys, "doctor", "--fix")
    assert not changed and file.read_text() == text
    assert {x: x.read_bytes() for x in before} == before
    assert (found["state"] == "ok") is (value in ("true", "yes"))
    assert str(file) in found["message"]
    # Somebody's own decision is named, and is no task.
    assert found["note"] or found["state"] == "ok"


@pytest.mark.parametrize(
    "how", ["file", "folder", "gone", "named", "config", "xdg", "named folder", "far"]
)
def test_settings_behind_a_link_are_left_and_said(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    kept = tmp_path / "dotfiles"
    (kept / "git").mkdir(parents=True)
    for file in (kept / "config", kept / "git/config"):
        file.write_text("[user]\n\tname = x\n")
    if how in ("config", "xdg"):
        # Everything of this person's `.config` is kept elsewhere.
        link = home / (".config" if how == "config" else "mine")
        link.symlink_to(kept)
        if how == "xdg":
            monkeypatch.setenv("XDG_CONFIG_HOME", str(link))
    elif how in ("named folder", "far"):
        link = (home if how == "named folder" else tmp_path) / "linked"
        link.symlink_to(kept)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(link / "config"))
    elif how == "folder":
        (home / ".config").mkdir()
        (home / ".config/git").symlink_to(kept)
    elif how == "named":
        (home / "elsewhere").symlink_to(kept / "config")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "elsewhere"))
    else:
        (home / ".gitconfig").symlink_to(kept / ("config" if how == "file" else "none"))
    for words in (["doctor"], ["onboard"], ["doctor", "--fix"]):
        found, changed = doctor(capsys, *words)
        assert found["state"] == "you" and not changed
        assert "is a link to" in found["message"] + found["next"]
        assert git_packs.SET in found["next"]
    for file in (kept / "config", kept / "git/config"):
        assert file.read_text() == "[user]\n\tname = x\n"
    assert not (kept / "none").exists()


def test_a_relative_folder_for_settings_is_nobodys(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is another one for each folder that Git runs in, so it can't hide what the home has."""
    (tmp_path / "here/git").mkdir(parents=True)
    (tmp_path / "here/git/config").write_text("[user]\n\tname = x\n")
    (home / ".gitconfig").symlink_to(tmp_path / "none")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", "here")
    hindered = git_packs.write()
    assert hindered and str(home / ".gitconfig") in hindered.why
    assert not (tmp_path / "none").exists()


def test_a_home_that_is_a_link_itself_is_no_reason(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "way").symlink_to(home)
    monkeypatch.setenv("HOME", str(tmp_path / "way"))
    assert git_packs.write() is None and (home / ".gitconfig").is_file()


def test_settings_that_a_variable_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "mine")
    Path("mine").write_text("[repack]\n\tpackKeptObjects = false\n")
    assert git_packs.setting() == git_packs.Setting(False, str(tmp_path / "mine"))
    Path("mine").write_text("")
    assert git_packs.write() is None and git_packs.setting().value
    assert "packKeptObjects = true" in Path("mine").read_text()
    # An empty one switches the person's settings off.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "")
    for words in (["doctor"], ["doctor", "--fix"]):
        found, changed = doctor(capsys, *words)
        assert found["state"] == "you" and not changed
        assert "GIT_CONFIG_GLOBAL is empty" in found["message"] + found["next"]


@pytest.mark.parametrize("value", ["false", "true", "", "maybe"])
def test_a_value_for_some_folders_is_not_overridden(
    home: Path,
    two: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    _, shop = two
    file = home / ".gitconfig"
    text = f'[includeIf "gitdir:{shop.parent}/"]\n\tpath = work\n'
    file.write_text(text)
    lines = f"[repack]\n\tpackKeptObjects = {value}\n" if value else "[user]\n"
    (home / "work").write_text(lines)
    for words in (["doctor"], ["doctor", "--fix"]):
        found, changed = doctor(capsys, *words)
        if value in ("true", ""):
            continue
        assert found["state"] == "you" and not changed and file.read_text() == text
        assert "above the `includeIf`" in found["next"]
        assert str(home / "work") in found["next"]
    if value in ("true", ""):
        assert changed and git_packs.setting().value and git_packs.setting(shop).value
    if value == "false":
        assert git_packs.setting(shop).value is False


def test_the_harness_writes_only_what_nobody_has_set(home: Path) -> None:
    file = home / ".gitconfig"
    file.write_text("[repack]\n\tpackKeptObjects = false\n")
    assert git_packs.write() == git_packs.Hindrance(f"It is false in {file}.")
    assert file.read_text() == "[repack]\n\tpackKeptObjects = false\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
@pytest.mark.parametrize("closed", ["file", "folder"])
def test_settings_that_cannot_be_written_are_left_and_said(
    home: Path, capsys: pytest.CaptureFixture[str], closed: str
) -> None:
    file = home / ".gitconfig"
    file.write_text("[user]\n\tname = x\n")
    # Everything else the command keeps goes elsewhere, as nothing can be made in this home.
    (home / ".local").mkdir()
    (home / ".config").mkdir()
    file.chmod(0o400)
    if closed == "folder":
        file.chmod(0o600)
        home.chmod(0o500)
    try:
        found, changed = doctor(capsys, "doctor", "--fix")
    finally:
        home.chmod(0o700)
    assert found["state"] == "you" and "can't be written" in found["message"]
    assert not changed and file.read_text() == "[user]\n\tname = x\n"


def test_what_git_refuses_is_said(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = home / ".gitconfig.lock"
    lock.touch()
    found, changed = doctor(capsys, "doctor", "--fix")
    assert found["state"] == "you" and "could not lock config file" in found["message"]
    assert not changed
    lock.unlink()
    for text in ("[repack]\n\tpackKeptObjects = maybe\n", "[repack\n"):
        (home / ".gitconfig").write_text(text)
        found, changed = doctor(capsys, "doctor", "--fix")
        assert found["state"] == "you" and "Git can't say" in found["message"]
        assert not changed and (home / ".gitconfig").read_text() == text


def test_what_one_command_got_says_nothing_about_the_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", git_packs.SETTING)
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    assert git_packs.setting() == git_packs.Setting(None)


# --- a name whose commit is missing ---------------------------------------------------------------------------------------


def test_a_missing_commit_is_told_and_the_way_brings_it_back(
    two: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    source, shop = two
    assert git_packs.lost(shop) is None
    new = lose(source, shop, "side", "team/other")
    assert "bad object" in git(shop, "fetch", "origin", "main:refs/heads/x", ok=False)
    gone = git_packs.lost(shop)
    assert gone and gone.remote == "origin"
    line = f"{gone} {gone.way}"
    assert line == (
        f"shop: the commit of refs/remotes/origin/side ({new[0][:12]}), refs/remotes/origin/team/other"
        f" ({new[1][:12]}) is missing, so Git refuses to fetch there."
        f" `git -C {shop} fetch origin` brings it back."
        " If origin has dropped it, see docs/git-packs.md."
    )
    text, _ = radar.build_brief(paths.resolve(), shop, quiet_if_clean=True)
    assert line in text.splitlines()
    assert f"MISSING COMMIT {line}" in radar.format_radar_text(
        radar.snapshot(paths.resolve(), shop)
    )
    harness_cli.main(["doctor", "--workspace", str(shop), "--json"])
    said = json.loads(capsys.readouterr().out)["checks"]
    assert [x["message"] for x in said if x["code"] == "workspace.lost_commits"] == [
        str(gone)
    ]
    subprocess.run(gone.way.split("`")[1].split(), check=True)
    assert git_packs.lost(shop) is None
    git(shop, "rev-list", "--objects", "--quiet", "--all")


GONE = "12345678" * 5


@pytest.mark.parametrize(
    "ref", ["refs/remotes/origin/main", "refs/heads/main", "refs/stash", "HEAD"]
)
def test_it_is_told_also_where_the_repository_cannot_be_read_for_it(
    two: tuple[Path, Path], ref: str
) -> None:
    """Ahead and behind can't be counted without these. Then "not read" would be all that anybody hears."""
    _, shop = two
    (shop / ".git" / ref).write_text(GONE + "\n")
    assert "bad object" in git(shop, "fetch", "origin", "main:refs/heads/x", ok=False)
    gone = git_packs.lost(shop)
    assert gone and [(one.ref, one.oid) for one in gone.names] == [(ref, GONE)]
    text, data = radar.build_brief(paths.resolve(), shop, quiet_if_clean=True)
    assert data["lost_commits"] == [f"{gone} {gone.way}"]
    assert data["lost_commits"][0] in text.splitlines()
    assert f"MISSING COMMIT {gone}" in radar.format_radar_text(data)


@pytest.mark.parametrize("folder", ["there", "gone"])
def test_the_head_of_another_worktree_counts(
    two: tuple[Path, Path], tmp_path: Path, folder: str
) -> None:
    _, shop = two
    other = tmp_path / "other"
    git(shop, "worktree", "add", "-q", "--detach", str(other))
    assert git_packs.lost(shop) is None
    (shop / ".git/worktrees/other/HEAD").write_text(GONE + "\n")
    if folder == "gone":
        shutil.rmtree(other)
    gone = git_packs.lost(shop)
    assert gone and str(gone).startswith(f"shop: the commit of HEAD of {other} (")
    last = gone.way.split("`")[3].replace("BRANCH", "-c next main")
    assert ("worktree prune" in last) is (folder == "gone")
    subprocess.run(last.split(), check=True, cwd="/")
    assert git_packs.lost(shop) is None
    git(shop, "fetch", "-q", "origin")


def test_a_branch_that_is_checked_out_is_left_before_its_name_goes(
    two: tuple[Path, Path],
) -> None:
    """Else the next commit on it would begin a history of its own."""
    _, shop = two
    git(shop, "switch", "-qc", "mine")
    (shop / ".git/refs/heads/mine").write_text(GONE + "\n")
    gone = git_packs.lost(shop)
    assert gone
    _, fetch, _, switch, _, take, _ = gone.way.split("`")
    assert fetch == f"git -C {shop} fetch ADDRESS +{GONE}:refs/keep/{GONE[:12]}"
    # From any folder, as everybody reads it where they are.
    for command in (switch.replace("BRANCH", "main"), take):
        subprocess.run(command.split(), check=True, cwd="/", capture_output=True)
    assert git_packs.lost(shop) is None
    assert git(shop, "status", "--short") == ""


@pytest.mark.parametrize(
    ("refspec", "ref", "remote"),
    [
        ("+refs/heads/*:refs/remotes/origin/*", "refs/remotes/origin/a", "origin"),
        (
            "+refs/heads/main:refs/remotes/origin/main",
            "refs/remotes/origin/main",
            "origin",
        ),
        ("+refs/heads/main:refs/remotes/origin/main", "refs/remotes/origin/main2", ""),
        (
            "+refs/heads/x*y:refs/remotes/origin/x*y",
            "refs/remotes/origin/x1y",
            "origin",
        ),
        ("+refs/heads/x*y:refs/remotes/origin/x*y", "refs/remotes/origin/x1", ""),
        ("+refs/heads/special:", "refs/heads/mine", ""),
        ("refs/heads/special", "refs/heads/mine", ""),
        ("^refs/heads/special", "refs/heads/mine", ""),
    ],
)
def test_a_remote_brings_back_only_what_it_fills(
    two: tuple[Path, Path], refspec: str, ref: str, remote: str
) -> None:
    _, shop = two
    git(shop, "config", "remote.origin.fetch", refspec)
    (shop / ".git" / ref).write_text(GONE + "\n")
    gone = git_packs.lost(shop)
    assert gone and gone.remote == remote


@pytest.mark.parametrize(
    ("line", "told"),
    [
        *(
            (f"promisor = {no}", True)
            for no in ("false", "False", "no", "off", "0", "")
        ),
        *((f"promisor{yes}", False) for yes in (" = true", " = yes", " = 1", "")),
    ],
)
def test_only_a_remote_that_promises_is_silent(
    two: tuple[Path, Path], line: str, told: bool
) -> None:
    _, shop = two
    with (shop / ".git/config").open("a") as file:
        file.write(f'[remote "origin"]\n\t{line}\n')
    (shop / ".git/refs/heads/mine").write_text(GONE + "\n")
    assert (git_packs.lost(shop) is not None) is told


def test_a_name_that_its_remote_has_dropped_goes_as_the_page_says(
    two: tuple[Path, Path],
) -> None:
    source, shop = two
    (new,) = lose(source, shop, "side")
    git(source, "switch", "-q", "main")
    git(source, "branch", "-qD", "side")
    commit(source, "two")
    assert "bad object" in git(shop, "fetch", "origin", ok=False)
    assert git_packs.lost(shop)
    git(shop, "update-ref", "-d", "refs/remotes/origin/side", new)
    git(shop, "fetch", "-q", "origin")
    assert git_packs.lost(shop) is None


def test_a_commit_that_no_single_remote_has_is_fetched_under_a_name(
    two: tuple[Path, Path], tmp_path: Path
) -> None:
    source, shop = two
    (new,) = lose(source, shop, "side")
    git(shop, "symbolic-ref", "HEAD", "refs/heads/mine")
    (shop / ".git/refs/heads/mine").write_text(new + "\n")
    gone = git_packs.lost(shop)
    assert gone and not gone.remote and len(gone.names) == 2
    way = gone.way.split("`")[1].replace("ADDRESS", str(source))
    assert f"+{new}:refs/keep/{new[:12]}" in way
    subprocess.run(way.split(), check=True)
    assert git_packs.lost(shop) is None


def test_many_names_are_counted_and_cost_three_questions(
    two: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, shop = two
    lose(source, shop, "side")
    ref = (shop / ".git/refs/remotes/origin/side").read_text()
    for n in range(300):
        (shop / f".git/refs/remotes/origin/s{n}").write_text(ref)
    asked: list[str] = []
    real = repository.git

    def counted(repo: Path, *args: str, **more: object) -> bytes:
        asked.append(args[0])
        return real(repo, *args, **more)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(git_packs, "git", counted)
    gone = git_packs.lost(shop)
    assert gone and len(gone.names) == 301 and "and 298 more is missing" in str(gone)
    assert asked == ["for-each-ref", "worktree", "cat-file", "config"]
    git(shop, "fetch", "-q")
    asked.clear()
    assert git_packs.lost(shop) is None
    assert asked == ["for-each-ref", "worktree", "cat-file"]


@pytest.mark.parametrize("kind", ["--depth=1", "--filter=blob:none", "--filter=tree:0"])
def test_a_clone_without_everything_has_lost_nothing(
    two: tuple[Path, Path], tmp_path: Path, kind: str
) -> None:
    source, _ = two
    git(source, "config", "uploadpack.allowFilter", "true")
    commit(source, "two")
    git(tmp_path, "clone", "-q", "--no-checkout", kind, f"file://{source}", "part")
    assert git_packs.lost(tmp_path / "part") is None
    if kind != "--depth=1":
        # Git fetches this one by itself as soon as somebody needs it.
        promised = tmp_path / "part/.git/refs/heads/promised"
        promised.write_text(commit(source, "three") + "\n")
        assert git_packs.lost(tmp_path / "part") is None


def test_an_empty_repository_and_none_at_all(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "new")
    assert git_packs.lost(tmp_path / "new") is None
    assert git_packs.said([tmp_path / "new", tmp_path / "none"]) == []
    with pytest.raises(HarnessError):
        git_packs.lost(tmp_path)


def test_a_repository_that_turns_it_off_is_named_and_left(
    home: Path, two: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, shop = two
    assert git_packs.write() is None

    def notes() -> list[dict[str, str]]:
        harness_cli.main(["doctor", "--fix", "--workspace", str(shop), "--json"])
        said = json.loads(capsys.readouterr().out)["checks"]
        return [x for x in said if x["code"] == "workspace.kept_packs"]

    assert notes() == []
    git(shop, "config", git_packs.SETTING, "false")
    (note,) = notes()
    assert note["message"].startswith("shop: ") and note["note"]
    assert git(shop, "config", "--local", git_packs.SETTING) == "false"
    git(shop, "config", "--unset", git_packs.SETTING)
    # The person's own settings can turn it off for some folders.
    more = home / "work"
    more.write_text("[repack]\n\tpackKeptObjects = false\n")
    only = f"includeIf.gitdir:{shop.parent}/.path"
    subprocess.run(["git", "config", "--global", only, str(more)], check=True)
    (note,) = notes()
    assert str(more) in note["message"]
    # What is false everywhere is said once, for the machine.
    git(shop, "config", "--global", git_packs.SETTING, "false")
    assert notes() == []


def test_the_pages_say_what_the_harness_does() -> None:
    root = Path(__file__).parents[1]
    page = (root / "docs/git-packs.md").read_text()
    assert git_packs.SET in page and git_packs.BACK in page
    assert git_packs.SET in (root / "README.md").read_text()
    assert git_packs.SETTING in (root / "docs/setup-prompt.txt").read_text()


# --- our own fetches ------------------------------------------------------------------------------------------------------


def test_a_landing_fetches_a_submodule_commit_with_a_name_and_keeps_one(
    two: tuple[Path, Path],
) -> None:
    source, shop = two
    names = ("for-each-ref", "--format=%(refname:lstrip=3)", "refs/harness/landing")
    for step in ("two", "three", "four"):
        new = commit(source, step)
        lacking = land.Lacking("libs/shop", new, shop, source)
        assert land._bring(lacking) == ""  # pyright: ignore[reportPrivateUsage]
        assert git(shop, *names) == new
    # Another line keeps its own.
    git(source, "switch", "-qc", "side", "main~2")
    other = commit(source, "side")
    lacking = land.Lacking("libs/shop", other, shop, source)
    assert land._bring(lacking) == ""  # pyright: ignore[reportPrivateUsage]
    assert {*git(shop, *names).split()} == {new, other}
