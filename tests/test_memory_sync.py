"""Run the optional sync tools in disposable homes, with no network or user services."""

import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "custom/memory-sync"
LINK = "memory_link.py"
SEED = "merge_seed.py"
SERVER = "st_server.sh"
CONFIG = "st_config.py"
A = "-".join(["AAAAAAA"] * 8)
B = "-".join(["BBBBBBB"] * 8)
# Derive test-only addresses from the documented network ranges.
IPV4 = ipaddress.ip_network("100.64.0.0/10")
IPV6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def put(path: Path, text: str, *, when: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if when:
        os.utime(path, (when, when))
    return path


def invoke(home: Path, script: str, *args: str | Path, fails: bool = False) -> str:
    command = ["/bin/bash"] if script == SERVER else [sys.executable, "-IB"]
    env = {"HOME": str(home), "PATH": f"{home}/.local/bin:{os.defpath}"}
    with subprocess.Popen(
        [*command, TOOLS / script, *args],
        cwd=home,
        env=env,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)
            raise
    assert (proc.returncode != 0) == fails, (stdout, stderr)
    assert "private fixture" not in stdout + stderr and "Traceback" not in stderr
    return stdout


def paths(home: Path) -> tuple[Path, Path, Path]:
    project = home / "my $workspace 100% = here"
    project.mkdir()
    slug = re.sub("[^a-zA-Z0-9]", "-", str(project))
    old = home / ".claude/projects" / slug / "memory"
    shared = home / "agent-memory/projects/demo"
    old.mkdir(parents=True)
    return project, old, shared


@pytest.mark.parametrize("names", ("abc", "cba", "bac"))
def test_seed_keeps_base_and_conflicts(tmp_path: Path, names: str) -> None:
    home = tmp_path.resolve()
    for i, name in enumerate("abc"):
        put(home / name / "MEMORY.md", f"# {name}")
        put(home / name / "nested/a note.md", name, when=100 + i)
        put(home / name / "unique.md", name, when=101)
    out, backup = home / "output", home / "backup"
    args = (out, backup, "demo", *(f"{name}={home / name}" for name in names))
    invoke(home, SEED, *args)
    result = out / "demo"
    assert (result / "nested/a note.md").read_text() == "c"
    assert (result / "unique.md").read_text() == "c"
    assert (result / "MEMORY.md").read_text().splitlines()[0] == "# " + names[0]
    assert "(merged-index.md)" in (result / "MEMORY.md").read_text().splitlines()[1]
    assert "(nested/a%20note.md)" in (result / "merged-index.md").read_text()
    for name in "ab":
        assert (
            backup / "conflicts/demo" / name / "nested/a note.md"
        ).read_text() == name
    invoke(home, SEED, *args, fails=True)
    assert (home / "a/MEMORY.md").read_text() == "# a"


def test_seed_validates_every_source_before_publishing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    put(home / "source/note.md", "unchanged")
    args = (home / "out", home / "backup", "demo", f"first={home / 'source'}")
    for extra in ("bad=missing", "first=source", "../host=source"):
        invoke(home, SEED, *args, extra, fails=True)
        assert not (home / "out/demo").exists()
    (home / "source/link.md").symlink_to(home / "source/note.md")
    invoke(home, SEED, *args, fails=True)
    assert not (home / "out/demo").exists()
    invoke(home, SEED, home / "source/output", *args[1:], fails=True)
    assert not (home / "source/output").exists()


@pytest.mark.parametrize("key", ["..", "../sibling", "nested/key", "", "absolute"])
def test_keys_are_single_components(tmp_path: Path, key: str) -> None:
    home = tmp_path.resolve()
    project, _, _ = paths(home)
    if key == "absolute":
        key = str(home / "outside")
    invoke(home, LINK, "link", f"{key}={project}", fails=True)
    assert not (project / ".claude").exists()


def test_link_preserves_settings_rules_and_prior_backup(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, shared = paths(home)
    put(old / "MEMORY.md", "# first")
    put(old / "topic.md", "hello")
    live = put(home / ".claude/CLAUDE.md", "local rules")
    put(home / "agent-memory/CLAUDE.md", "shared rules")
    setting = put(project / ".claude/settings.local.json", '{"keep": 1}')
    pair = f"demo={project}"
    invoke(home, LINK, "link", pair)
    assert (shared / "topic.md").read_text() == "hello"
    assert live.is_symlink() and live.read_text() == "shared rules"
    assert json.loads(setting.read_text()) == {
        "keep": 1,
        "autoMemoryDirectory": str(shared),
    }
    assert (home / "agent-memory-backup/CLAUDE.md").read_text() == "local rules"
    backup = home / "agent-memory-backup/settings/demo/settings.local.json"
    assert backup.read_text() == '{"keep": 1}'
    setting.write_text('{"keep": 2}')
    invoke(home, LINK, "link", pair)
    assert backup.read_text() == '{"keep": 1}'
    assert json.loads(setting.read_text())["keep"] == 2
    assert not (project / ".claude/settings.local.json.bak-memsync").exists()
    assert not setting.stat().st_mode & 0o077


def test_recover_index_preserve_deletions_and_newer_edits(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    pair = f"demo={project}"
    put(old / "MEMORY.md", "stale")
    put(old / "merged-index.md", "stale index", when=200)
    put(old / "topic.md", "first", when=100)
    put(dest / "MEMORY.md", "# heading")
    idx = put(dest / "merged-index.md", "# manual", when=90)
    invoke(home, LINK, "drain", pair)
    assert idx.read_text().startswith("# manual")
    assert (
        (dest / "MEMORY.md").read_text().splitlines()[1].endswith("(merged-index.md)")
    )
    (dest / "topic.md").unlink()
    invoke(home, LINK, "drain", pair)
    assert not (dest / "topic.md").exists()
    put(old / "topic.md", "next", when=300)
    invoke(home, LINK, "drain", pair)
    assert (dest / "topic.md").read_text() == "next" and idx.read_text().count(
        "(topic.md)"
    ) == 1
    put(dest / "topic.md", "remote", when=500)
    put(old / "topic.md", "late", when=400)
    invoke(home, LINK, "drain", pair)
    assert (dest / "topic.md").read_text() == "remote"
    put(old / "topic.md", "fresh", when=600)
    invoke(home, LINK, "drain", pair)
    assert (dest / "topic.md").read_text() == "fresh"
    assert (
        home / "agent-memory-backup/conflicts/demo/before-drain/topic.md"
    ).read_text() == "remote"


def test_interrupted_pointer_and_index_writes(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    put(old / "note.md", "body")
    put(dest / "note.md", "body")
    idx = put(dest / "merged-index.md", "- [topic](note.md)\n")
    put(home / "agent-memory-backup/pending-demo.json", '["note.md"]')
    put(dest / "MEMORY.md", "# title\n" + "x\n" * 202)
    invoke(home, LINK, "drain", f"demo={project}")
    assert idx.read_text().count("(note.md)") == 1
    assert "(merged-index.md)" in (dest / "MEMORY.md").read_text().splitlines()[1]
    assert not (home / "agent-memory-backup/pending-demo.json").exists()


def test_concurrent_drains_do_not_duplicate_or_cross_projects(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    dest.mkdir(parents=True)
    put(home / "agent-memory/projects/other/MEMORY.md", "other")
    for i in range(50):
        put(old / f"{i}.md", f"record {i}")

    def run(_: int) -> str:
        return invoke(home, LINK, "drain", f"demo={project}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        messages = list(pool.map(run, range(4)))
    assert sum("drained 50 notes" in result for result in messages) == 1
    body = (dest / "merged-index.md").read_text()
    assert all(body.count(f"]({i}.md)") == 1 for i in range(50))
    assert (home / "agent-memory/projects/other/MEMORY.md").read_text() == "other"


@pytest.mark.parametrize("where", ["source", "destination", "settings", "project"])
def test_links_are_never_followed(tmp_path: Path, where: str) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    outside = put(home / "other/note.md", "private fixture")
    put(old / "note.md", "local")
    dest.parent.mkdir(parents=True)
    if where == "source":
        (old / "link.md").symlink_to(outside)
    elif where == "destination":
        dest.symlink_to(outside.parent)
    elif where == "settings":
        (project / ".claude").mkdir()
        (project / ".claude/settings.local.json").symlink_to(outside)
    else:
        (home / "alias").symlink_to(project)
        project = home / "alias"
    invoke(home, LINK, "link", f"demo={project}", fails=True)
    assert outside.read_text() == "private fixture"
    assert not (dest / "link.md").exists()


def setup(home: Path) -> tuple[Path, Path, Path]:
    devices = put(
        home / ".config/agent-memory/devices.json",
        json.dumps(
            {
                "first": {"id": A, "address": str(IPV4[1])},
                "second": {"id": B, "address": str(IPV4[2])},
            }
        ),
    )
    path = put(
        home / ".local/state/agent-memory/syncthing/config.xml",
        f'<configuration><device id="{A}"/><options><listenAddress>default</listenAddress></options><gui><user>demo</user><password>placeholder</password><address>old</address></gui></configuration>',
    )
    folder = home / "agent-memory"
    folder.mkdir()
    put(
        home / ".local/bin/syncthing",
        f"""#!/bin/sh
case "$1" in
device-id) echo {A} ;;
generate) case "$*" in *--gui-password=-*) read -r ignored ;; *) exit 20 ;; esac ;;
*) exit 22 ;;
esac
""",
    ).chmod(0o700)
    put(
        home / ".local/bin/systemctl",
        """#!/bin/sh
case "$*" in *"is-active --quiet"*) exit 3 ;; esac
echo "$*" >> "$HOME/calls"
""",
    ).chmod(0o700)
    return path, devices, folder


@pytest.mark.parametrize(
    "case",
    [
        "folder",
        "device",
        "wrong_identity",
        "wrong_address",
        "duplicate_id",
        "no_gui_password",
    ],
)
def test_config_refuses_mismatches_without_mutation(tmp_path: Path, case: str) -> None:
    home = tmp_path.resolve()
    path, devices, folder = setup(home)
    tree = ET.parse(path)
    if case in ("folder", "device"):
        ET.SubElement(tree.getroot(), case, id="unrelated")
    if case == "wrong_address":
        devices.write_text(devices.read_text().replace(str(IPV4[2]), "192.0.2.1"))
    if case == "duplicate_id":
        devices.write_text(devices.read_text().replace(B, A))
    if case == "no_gui_password":
        tree.getroot().findall("gui/password")[0].text = None
    tree.write(path)
    before = path.read_bytes()
    invoke(
        home,
        CONFIG,
        path,
        devices,
        "second" if case == "wrong_identity" else "first",
        folder,
        fails=True,
    )
    assert before == path.read_bytes()


def test_config_add_peer_and_rerun(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path, devices, folder = setup(home)
    args = (path, devices, "first", folder)
    invoke(home, CONFIG, *args)
    data = json.loads(devices.read_bytes())
    data["third"] = {"id": "-".join(["CCCCCCC"] * 8), "address": str(IPV6[3])}
    devices.write_text(json.dumps(data))
    invoke(home, CONFIG, *args)
    invoke(home, CONFIG, *args)
    root = ET.parse(path).getroot()
    assert len(root.findall("folder")) == 1
    assert len(root.findall("device")) == len(root.findall("folder/device")) == 3
    assert root.findtext("options/listenAddress") == f"tcp://{IPV4[1]}:22000"
    assert root.findtext("gui/address") == "127.0.0.1:8384"
    assert root.findtext("device[@name='third']/address") == f"tcp://[{IPV6[3]}]:22000"
    assert root.findall("folder/versioning/param")[0].get("val") == "2592000"
    assert not path.stat().st_mode & 0o077


@pytest.mark.skipif(sys.platform != "linux", reason="Linux user units")
def test_installed_timer_skips_projects_until_linked(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    _, _, memory = setup(home)
    project, old, dest = paths(home)
    put(old / "local.md", "local")
    unit = put(home / ".config/systemd/user/syncthing.service", "unrelated")
    pair = f"demo={project}"
    invoke(home, SERVER, "first", pair)
    assert unit.read_text() == "unrelated"
    assert not (home / ".config/agent-memory/gui-password").stat().st_mode & 0o077
    service = (unit.parent / "agent-memory-drain.service").read_text()
    assert str(project) not in service and " scheduled" in service
    assert json.loads((home / ".config/agent-memory/projects.json").read_text()) == [
        pair
    ]
    assert "agent-memory-drain.timer" in (home / "calls").read_text()
    put(dest / "MEMORY.md", "# remote")
    installed = home / ".local/share/agent-memory/memory_link.py"
    invoke(home, str(installed), "scheduled")
    assert not (dest / "local.md").exists()
    invoke(home, str(installed), "link", pair)
    put(old / "next.md", "next")
    invoke(home, str(installed), "scheduled")
    assert (dest / "next.md").read_text() == "next"
    assert not (memory / ".stignore").is_symlink()
    invoke(home, SERVER, "first", pair, fails=True)


def test_relink_does_not_restore_deleted_shared_notes(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    put(old / "old.md", "removed")
    pair = f"demo={project}"
    invoke(home, LINK, "link", pair)
    for note in dest.iterdir():
        note.unlink()
    invoke(home, LINK, "link", pair)
    assert not list(dest.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux user units")
def test_first_machine_only_when_explicit_and_prepared(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    _, _, memory = setup(home)
    put(memory / "projects/demo/note.md", "kept")
    invoke(home, SERVER, "first", fails=True)
    invoke(home, SERVER, "--seeded", "first", fails=True)
    put(memory / "CLAUDE.md", "reviewed")
    invoke(home, SERVER, "--seeded", "first")
    assert (memory / "projects/demo/note.md").read_text() == "kept"
    assert "agent-memory-drain.timer" not in (home / "calls").read_text()


def test_publication_keeps_an_edit_racing_the_final_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpy

    module = runpy.run_path(str(TOOLS / "memory_files.py"))
    path = put(tmp_path / "note.md", "earlier")
    original = module["exchange"]
    calls = 0

    def race(left: Path, right: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            right.write_text("saved by another writer")
        original(left, right)

    monkeypatch.setitem(module["write"].__globals__, "exchange", race)
    with pytest.raises(ValueError, match="changed"):
        module["write"](path, "import")
    assert path.read_text() == "saved by another writer"
    assert calls == 2


def test_bad_global_link_cannot_activate_a_scheduled_job(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    put(home / "agent-memory/CLAUDE.md", "shared")
    put(dest / "MEMORY.md", "shared index")
    (home / ".claude/CLAUDE.md").symlink_to(put(home / "separate", "manual"))
    invoke(home, LINK, "plan", f"demo={project}")
    invoke(home, LINK, "link", f"demo={project}", fails=True)
    put(old / "from-local.md", "new")
    invoke(home, LINK, "scheduled")
    assert not (project / ".claude/settings.local.json").exists()
    assert not (dest / "from-local.md").exists()


def test_scheduled_failure_does_not_skip_other_projects(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    moved = home / "moved"
    moved.mkdir()
    invoke(home, LINK, "plan", f"first={moved}", f"demo={project}")
    invoke(home, LINK, "link", f"demo={project}")
    moved.rename(home / "new-name")
    put(old / "from-local.md", "new")
    invoke(home, LINK, "scheduled", fails=True)
    assert (dest / "from-local.md").read_text() == "new"


def test_legacy_mode_change_is_not_a_new_note(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    project, old, dest = paths(home)
    original = put(old / "topic.md", "read once")
    invoke(home, LINK, "link", f"demo={project}")
    (dest / "topic.md").unlink()
    original.chmod(0o400)
    invoke(home, LINK, "drain", f"demo={project}")
    assert not (dest / "topic.md").exists()
