"""Public preflight, independent case selection and the contents that leave the checkout."""

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from harness_cli import main
from harness_cli.release_check import build
from harness_core import leak, matrix, skills

from .test_leak_cli import Repo

ROOT = Path(__file__).resolve().parents[3]
MATRIX = ROOT / "packages/harness-core/src/harness_core/matrix"


@pytest.mark.parametrize("machine", [False, True])
def test_missing_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    machine: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert main(["release", "check", *(["--json"] if machine else [])]) == 1
    out, err = capsys.readouterr()
    assert "repository" in (out + err).lower() and str(tmp_path) not in out + err
    if machine:
        assert json.loads(out)["verdict"] == "unchecked"
    assert not list(tmp_path.iterdir())


def test_independent_root_and_default(tmp_path: Path) -> None:
    before = matrix.corpus()
    shutil.copytree(MATRIX, tmp_path / "other")
    (tmp_path / "other" / "inputs" / "2c-09.json").unlink()
    alternate = matrix.corpus(resource_root=tmp_path / "other")
    assert before != alternate and matrix.corpus() == before
    partial = matrix.run_matrix({9: lambda rows: ()}, resource_root=tmp_path / "other")
    assert ("09.g.resume", 9) in partial.pending and not partial.ready
    assert ("09.g.resume", 9) in matrix.run_matrix({9: lambda rows: ()}).missing


@pytest.mark.parametrize(
    "file", ["cases.json", "inventory.json", "inputs/2c-09.json", "pin"]
)
def test_acceptance_binds_changes_and_both_commits(file: str) -> None:
    from harness_cli.release_check import changes

    a, b, c = "1" * 40, "2" * 40, "3" * 40
    base = {
        k: (MATRIX / k).read_bytes()
        for k in ("cases.json", "inventory.json", "inputs/2c-09.json")
    }
    base["pin"] = b"first"
    assert not changes(a, b, base, base).digest
    candidate = base.copy()
    item = json.loads(base["cases.json"])["cases"][0]
    if file == "cases.json":
        data = json.loads(base[file])
        item = data["cases"][0]
        item["expected"][str(item["proposals"][0])]["verdict"] = (
            "hold" if item["kind"] == "positive" else "allow"
        )
        candidate[file] = json.dumps(data).encode()
    elif file == "pin":
        candidate[file] = b"other"
    else:
        candidate[file] += b"\n"
    report = changes(a, b, base, candidate)
    assert report.digest and report.details
    if file == "cases.json":
        assert item["id"] in str(report.details) and "allow" in str(report.details)
    assert (
        report.digest == changes(a, b, base, dict(reversed(candidate.items()))).digest
    )
    assert report.digest not in (
        changes(a, c, base, candidate).digest,
        changes(c, b, base, candidate).digest,
        changes(a, b, base, candidate | {"inputs/new-11.json": b"{}"}).digest,
    )


def test_scan_includes_wheel_and_reference(tmp_path: Path) -> None:
    from harness_cli.release_check import scan_outputs

    private = "example" + "-private-marker"
    rules = leak.Ruleset.local(leak.Denylist.parse(private))
    tree = tmp_path / "tree"
    tree.mkdir()
    wheel = tmp_path / "example.whl"
    ref = tree / "reference.md"
    for in_tree, in_wheel in ((False, False), (True, False), (False, True)):
        ref.write_text(private if in_tree else "example")
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("generated.md", private if in_wheel else "example")
        hits = scan_outputs(rules, tree, (wheel,))
        assert bool(hits) == (in_tree or in_wheel)
        assert private not in str(hits)


def test_isolated_wheels_and_resource_shadow(tmp_path: Path) -> None:
    from harness_cli.release_check import resources_match

    wheels, lib = build(ROOT, tmp_path)
    assert len(wheels) == len(list((ROOT / "packages").glob("*/pyproject.toml")))
    assert (lib / "yaml/__init__.py").is_file()
    assert (lib / "pytest/__init__.py").is_file()
    assert lib.is_relative_to(tmp_path)
    assert not list(lib.glob("*harness*.pth"))
    installed = lib / "harness_core"
    source = MATRIX.parent
    assert resources_match(source, installed)
    for name in (
        "skills/budgets.toml",
        "matrix/inventory.json",
        "matrix/inputs/2c-09.json",
    ):
        path = installed / name
        # The install may use hard links into the package cache.
        path.unlink()
        assert not resources_match(source, installed)
        path.symlink_to(source / name)
        assert not resources_match(source, installed)
        path.unlink()
        shutil.copyfile(source / name, path)
        assert resources_match(source, installed)


def test_receiver_compares_individual_observations() -> None:
    from dataclasses import asdict

    from harness_cli.release_check import compare

    rows: dict[str, list[dict[str, object]]] = {}
    for case in matrix.corpus():
        for proposal in case.proposals:
            rows.setdefault(str(proposal), []).append(asdict(case.expected[proposal]))
    data = {"observations": rows, "pass": True}

    def assess() -> matrix.MatrixReport:
        return compare(data, MATRIX, (MATRIX / "inventory.json").read_bytes())

    baseline = assess()
    assert baseline.ready and len(baseline.executed) == 320
    record = rows["1"].pop()
    pair = (str(record["id"]), 1)
    assert pair in assess().missing
    rows["1"].extend((record, record))
    assert pair in assess().duplicate
    rows["1"].pop()
    rows["1"][-1] = dict(
        record, verdict="report" if record["verdict"] != "report" else "allow"
    )
    assert pair in assess().failed
    rows["1"][-1] = dict(record, id="01.r.unlisted")
    assert ("01.r.unlisted", 1) in assess().unexpected
    rows["1"][-1] = dict(record, counts=[("called", False)])
    assert assess().issues


def test_history_includes_superseded_files_identities_and_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_cli.release_check import export, history
    from harness_core.leak.repository import Repository

    local = Repo(tmp_path)
    local.git("config", "user.email", "example@users.noreply.github.com")
    local.add("guide", "example")
    local.commit()
    base = local.git("rev-parse", "HEAD")
    term = "example" + "-private-marker"
    local.git("config", "user.name", term)
    local.add("guide", term)
    local.commit(term)
    flagged = local.git("rev-parse", "HEAD")
    local.git("config", "user.name", "Example")
    local.add("guide", "example")
    local.commit()
    tip = local.git("rev-parse", "HEAD")
    (local.root / "guide").write_text("uncommitted")
    monkeypatch.chdir(local.root)
    repo = Repository.current()
    export(repo, tip, tmp_path / "tree")
    assert (tmp_path / "tree/guide").read_text() == "example"
    policy = leak.Ruleset.local(leak.Denylist.parse(term))
    issues, identities = history(repo, base, tip, policy)
    (identity,) = identities
    assert identity.commit == flagged and identity.role == "author"
    assert len(issues) >= 2 and term not in str((issues, identities))
    assert "message" in str(issues)
    assert "guide" in str(issues) and flagged[:12] in str(issues)
    assert history(repo, flagged, tip, policy) == ([], ())


@pytest.mark.parametrize("extra", [False, True])
def test_worker_environment_does_not_inherit_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: bool
) -> None:
    import os
    import sys
    from collections.abc import Sequence

    from harness_cli import release_check
    from harness_cli.release_check import DRIVER, execute, observe

    if extra:
        # Model a platform that sets a variable even for a clean process.
        def platform_launch(
            command: Sequence[str], cwd: Path, env: dict[str, str], timeout: float
        ) -> bytes:
            return execute(command, cwd, env | {"EXAMPLE_SYSTEM": "system"}, timeout)

        monkeypatch.setattr(release_check, "execute", platform_launch)

    monkeypatch.setenv("PATH", "caller-path")
    monkeypatch.setenv("EXAMPLE_PRIVATE", "hidden")
    monkeypatch.setenv("SSH_AUTH_SOCK", "unused")
    tree = tmp_path / "tree"
    driver = tree / DRIVER
    driver.parent.mkdir(parents=True)
    driver.write_text(
        "import json,sys,os,pathlib\n"
        "print(json.dumps(dict(empty=not list(pathlib.Path.home().iterdir()),"
        "isolated=sys.flags.isolated,site=sys.flags.no_site,path=os.environ['PATH'],"
        "environment=sorted(os.environ))))\n"
    )
    out = observe(tree, tmp_path / "lib", tmp_path)
    assert out["empty"] and out["isolated"] and out["site"]
    assert out["path"] == os.defpath
    # Compare against a clean interpreter on this same platform. The OS
    # and Python may add variables to the four supplied by the worker.
    baseline = release_check.execute(
        [
            sys.executable,
            "-ISB",
            "-c",
            "import json,os,pathlib,runpy; print(json.dumps(sorted(os.environ)))",
        ],
        tmp_path,
        {
            "PATH": os.defpath,
            "HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "PYTHONNOUSERSITE": "1",
        },
        10,
    )
    keys = set(out["environment"])
    assert not keys.intersection({"EXAMPLE_PRIVATE", "SSH_AUTH_SOCK"})
    assert keys == set(json.loads(baseline))


def test_usage_never_echoes_a_value(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["release", "check", "--example-private"]) == 2
    assert "example-private" not in capsys.readouterr().err


def test_check_preserves_error_code_and_interruption(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import Mock

    from harness_cli import release_check
    from harness_core.errors import HarnessError

    for exc, code in (
        (HarnessError("release_missing"), "release_missing"),
        (RuntimeError("example-private"), "unavailable"),
    ):
        monkeypatch.setattr(release_check, "check", Mock(side_effect=exc))
        assert main(["release", "check", "--json"]) == 1
        output = capsys.readouterr().out
        assert json.loads(output)["error"] == code and "example-private" not in output
    monkeypatch.setattr(release_check, "check", Mock(side_effect=KeyboardInterrupt))
    assert main(["release", "check"]) == 130


def test_unpushable_or_empty_range_stops_before_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    from time import time
    from unittest.mock import Mock

    from harness_cli import release_check

    local = Repo(tmp_path)
    local.add("guide", "one")
    local.commit()
    start = local.git("rev-parse", "HEAD")
    local.add("guide", "two")
    local.commit()
    middle = local.git("rev-parse", "HEAD")
    local.add("guide", "three")
    local.commit()
    tip = local.git("rev-parse", "HEAD")
    branch = local.git("commit-tree", "HEAD^{tree}", "-p", start, "-m", "example")
    local.git("update-ref", "refs/remotes/origin/main", tip)
    fetch = local.root / ".git/FETCH_HEAD"
    fetch.touch()
    previous = time() - 3 * 86400
    os.utime(fetch, (previous, previous))
    monkeypatch.chdir(local.root)
    slow = Mock(side_effect=AssertionError)
    for name in ("history", "build", "export"):
        monkeypatch.setattr(release_check, name, slow)
    for sha, count in ((start, 2), (middle, 1), (branch, 2)):
        assert main(["release", "check", "--candidate", sha, "--json"]) == 3
        report = json.loads(capsys.readouterr().out)
        assert report["behind"] == count and report["fetch_age_seconds"] >= 3 * 86400
        assert report["verdict"] == "hold" and len(report["holds"]) == 1
        hint = report["holds"][0].lower()
        assert "merge" in hint and "rebase" in hint and str(count) in hint
        assert "matrix" not in report and not slow.called
    assert main(["release", "check"]) == 0
    text = capsys.readouterr().out.lower()
    assert "nothing to release" in text and "git fetch" in text
    assert not slow.called
    assert main(["release", "check", "--base", start, "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert (
        "too old" in str(report["holds"]).lower()
        and "catalog" in str(report["holds"]).lower()
    )
    assert not slow.called


@pytest.mark.parametrize("behind", [0, 9_999], ids=["right clock", "clock behind"])
def test_a_candidate_on_top_of_main_lacks_nothing_of_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    behind: int,
) -> None:
    """Whoever made it had a clock that was behind. No merge and no rebase would help against that."""
    local = Repo(tmp_path)
    local.add("guide", "one")
    local.commit()
    local.git("update-ref", "refs/remotes/origin/main", "HEAD")
    tip = local.git("rev-parse", "HEAD")
    made = int(local.git("log", "-1", "--format=%ct"))
    local.env["GIT_COMMITTER_DATE"] = f"@{made - behind} +0000"
    for step in range(9):
        said = ("-p", tip, "-m", f"step {step}")
        tip = local.git("commit-tree", "HEAD^{tree}", *said)
    monkeypatch.chdir(local.root)
    assert main(["release", "check", "--candidate", tip, "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["behind"] == 0 and "rebase" not in str(report["holds"])


@pytest.mark.parametrize("size", [20, 21, 75])
def test_human_findings_have_a_complete_json_view(
    size: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from typing import Any

    from harness_cli import release_check

    def findings(args: Any, work: Path, report: dict[str, Any]) -> None:
        report["holds"] = ["Review unpublished commits before pushing."]
        report["findings"] = [f"finding-{i:03d}" for i in range(size)]

    monkeypatch.setattr(release_check, "check", findings)
    assert main(["release", "check"]) == 3
    text = capsys.readouterr().out
    assert text.count("finding-") == 20 and "finding-019" in text
    if size > 20:
        assert str(size) in text and "--json" in text
    assert main(["release", "check", "--json"]) == 3
    assert len(json.loads(capsys.readouterr().out)["findings"]) == size


def test_reader_bound_includes_new_decision_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fnmatch import fnmatch

    from harness_cli.release_check import CORE, binding
    from harness_core.leak.repository import Repository

    def query(self: Repository, *args: str) -> bytes:
        if args[0] == "log":
            paths = args[args.index("--") + 1 :]
            assert all(
                any(fnmatch(str(CORE / "decisions" / module), p) for p in paths)
                for module in (
                    "model.py",
                    "store.py",
                    "storage.py",
                    "contract.py",
                    "database.py",
                    "history.py",
                    "audit.py",
                )
            )
        return b"a" * 40

    monkeypatch.setattr(Repository, "run", query)
    data = {"generation": [1, 4], "marker": "agent-harness/decision-sqlite/1"}
    result = binding(Repository(ROOT, ROOT, ROOT), "b" * 40, ROOT, data, None)
    assert result["oldest_reader"] == "a" * 40
    assert result["marker"] == data["marker"]


@pytest.fixture
def release_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """One real case, two real Git exports and a worker with one recorded observation."""
    from dataclasses import asdict
    from unittest.mock import Mock

    from harness_cli import release_check as release

    local = Repo(tmp_path)
    local.git("config", "user.email", "example@users.noreply.github.com")
    local.names("example" + "-private-marker")
    monkeypatch.chdir(local.root)
    monkeypatch.setenv("HOME", str(local.home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(local.home / ".config"))
    folder = release.CORE / "matrix"
    for path in (
        folder / "inputs",
        release.PIN.parent,
        release.DRIVER.parent,
        release.CORE / "skills",
    ):
        path.mkdir(parents=True)
    key = "09.g.resume"
    cases = json.loads((MATRIX / "cases.json").read_bytes())
    cases["cases"] = [c for c in cases["cases"] if c["id"] == key]
    inventory = json.loads((MATRIX / "inventory.json").read_bytes())
    inventory["cases"] = {key: inventory["cases"][key]}
    raw = json.dumps(inventory)
    inputs = "inputs/2c-09.json"
    local.add(str(folder / "cases.json"), json.dumps(cases))
    local.add(
        str(folder / inputs),
        json.dumps({key: json.loads((MATRIX / inputs).read_bytes())[key]}),
    )
    local.add(str(folder / "inventory.json"), raw)
    local.add(str(release.PIN), f'PIN = "{release.digest(raw.encode())}"\n')
    local.add(str(release.CORE / "skills/budgets.toml"), "")
    local.add("pyproject.toml", '[project]\nversion = "0.0.0"\n')
    (case,) = matrix.corpus(resource_root=folder)
    response = dict(
        observations={"9": [asdict(case.expected[9])]}, issues=[], errors=[]
    )
    local.add(str(release.DRIVER), f"print({json.dumps(response)!r})\n")
    local.commit()
    base = local.git("rev-parse", "HEAD")
    local.git("update-ref", "refs/remotes/origin/main", base)
    monkeypatch.setattr(release, "checker_version", Mock(return_value=base))
    monkeypatch.setattr(skills, "validate", Mock())
    monkeypatch.setattr(
        release, "carry_skills", Mock(return_value={"release_id": "0" * 64})
    )
    monkeypatch.setattr(release, "binding", Mock(return_value={}))

    def installed(tree: Path, work: Path) -> tuple[tuple[Path, ...], Path]:
        return (), tree / release.CORE.parent

    monkeypatch.setattr(release, "build", installed)
    return local


def test_new_private_pair_needs_one_acceptance_independent_of_config(
    release_repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    local = release_repo
    term = "example" + "-private-marker"
    local.git("config", "user.name", term)
    local.add("guide", "one")
    local.commit()
    first = local.git("rev-parse", "HEAD")
    local.add("guide", "two")
    local.commit()
    args = ["release", "check", "--json"]
    assert main(args) == 3
    out = capsys.readouterr().out
    report = json.loads(out)
    assert term not in out and "noreply" not in out
    (notice,) = report["changes"]
    assert "author" in notice and "git show" in notice and first in notice
    assert not report["findings"] and report["digest"]
    local.git("config", "user.name", "Example")
    assert main([*args, "--accept", report["digest"]]) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["accepted"] and accepted["changes"] == [notice]
    assert accepted["matrix"]["executed"] == 1
    local.add("commit:author-name", term)
    local.commit(term)
    assert main(args) == 3
    leaked = json.loads(capsys.readouterr().out)
    assert main([*args, "--accept", leaked["digest"]]) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["accepted"] and term not in str(result)
    assert "message" in str(result["findings"]) and "commit:author-name" in str(
        result["findings"]
    )


def test_inventory_must_match_pin_even_after_acceptance(
    release_repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_cli.release_check import PIN

    release_repo.add(str(PIN), 'PIN = "' + "0" * 64 + '"\n')
    release_repo.commit()
    args = ["release", "check", "--json"]
    assert main(args) == 3
    digest = json.loads(capsys.readouterr().out)["digest"]
    assert main([*args, "--accept", digest]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["accepted"] and report["matrix"]["executed"] == 1
    (hold,) = report["holds"]
    assert "inventory" in hold and "pin" in hold


def test_the_export_must_publish_its_skills_as_an_installation_will(
    release_repo: Repo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    from harness_cli import release_check
    from harness_core.errors import HarnessError

    release_repo.add("guide", "one")
    release_repo.commit()
    assert main(["release", "check"]) == 0
    assert "Skills bundle " + "0" * 64 in capsys.readouterr().out

    monkeypatch.undo()
    export, work = tmp_path / "export", tmp_path / "work"
    skill = export / "skills/example"
    skill.mkdir(parents=True)
    work.mkdir()
    (skill / "SKILL.md").write_text("---\nname: example\ndescription: Read\n---\n")
    raw = skills.build_manifest(export, harness_version="0.0.0")
    (export / "skills/manifest.json").write_bytes(raw)
    pin = hashlib.sha256(raw).hexdigest()
    carried = release_check.carry_skills(export, work, "c" * 40, pin)
    assert carried == {
        "revision": "c" * 40,
        "release_id": pin,
        "published": True,
        "recorded": True,
        "skills": 1,
        "files": 1,
        "closed": False,
    }
    published = work / "skill-releases" / pin / "skills/example/SKILL.md"
    assert published.read_bytes() == (skill / "SKILL.md").read_bytes()
    # A leftover in the export is not part of the release, so nothing is published for it.
    (skill / ".DS_Store").write_bytes(b"x")
    with pytest.raises(HarnessError) as refused:
        release_check.carry_skills(export, tmp_path, "d" * 40, pin)
    assert refused.value.code == "skill_file_extra"
    assert not (tmp_path / "skill-releases").exists()


def test_a_release_whose_skills_cannot_be_published_is_held(
    release_repo: Repo,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from harness_cli import release_check
    from harness_core.errors import HarnessError

    monkeypatch.setattr(
        release_check,
        "carry_skills",
        Mock(side_effect=HarnessError("skill_file_extra")),
    )
    release_repo.add("guide", "one")
    release_repo.commit()
    assert main(["release", "check", "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    (hold,) = report["holds"]
    assert "published as a bundle" in hold and "skill_file_extra" in hold
    assert "skills_bundle" not in report and report["verdict"] == "hold"


@pytest.mark.parametrize("target", ["candidate", "base", "neither"])
def test_worker_must_leave_both_catalogs_intact(
    release_repo: Repo, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    from harness_cli.release_check import CORE, DRIVER

    worker = DRIVER.read_text()
    if target != "neither":
        path = Path(target) / CORE / "matrix/inputs/2c-09.json"
        worker += (
            "from pathlib import Path\nimport sys\n"
            f"p = Path(sys.argv[1]).parent / {str(path)!r}\n"
            "p.write_bytes(p.read_bytes() + b'\\n')\n"
        )
    release_repo.add(str(DRIVER), worker + "\n")
    release_repo.commit()
    status = main(["release", "check", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert "installed_matrix" in report["seconds"] and not report["holds"]
    if target == "neither":
        assert status == 0 and report["matrix"]["executed"] == 1
    else:
        assert status == 1 and report["verdict"] == "unchecked"
        assert "matrix" not in report


def test_both_roles_use_exact_stored_pairs_across_the_whole_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_cli.release_check import changes, history
    from harness_core.leak.repository import Repository

    local = Repo(tmp_path)
    local.git("config", "user.email", "example@users.noreply.github.com")
    term = "example" + "-private-marker"
    local.env["GIT_AUTHOR_NAME"] = term
    other = "Example@users.noreply.github.com"
    local.env["GIT_COMMITTER_EMAIL"] = other
    local.add("guide", "one")
    local.commit()
    del local.env["GIT_AUTHOR_NAME"], local.env["GIT_COMMITTER_EMAIL"]
    local.add("guide", "two")
    local.commit()
    base = local.git("rev-parse", "HEAD")
    local.env["GIT_COMMITTER_NAME"] = term
    local.add("guide", "three")
    local.commit()
    public = local.git("rev-parse", "HEAD")
    monkeypatch.chdir(local.root)
    repo = Repository.current()
    policy = leak.Ruleset.local(leak.Denylist.parse(term))
    assert history(repo, base, public, policy) == ([], ())
    # Both halves were published, but never together.
    local.env["GIT_COMMITTER_EMAIL"] = other
    local.env["GIT_AUTHOR_NAME"] = term.upper()
    local.add("guide", "four")
    local.commit()
    first = local.git("rev-parse", "HEAD")
    local.add("guide", "five")
    local.commit()
    tip = local.git("rev-parse", "HEAD")
    issues, pairs = history(repo, base, tip, policy)
    assert not issues and len(pairs) == 2
    assert {p.role for p in pairs} == {"author", "committer"}
    assert all(p.commit == first for p in pairs)
    report = changes(base, tip, {}, {}, identities=pairs)
    assert len(report.details) == 2 and term not in str(report).lower()
    assert (
        changes(base, tip, {}, {"pin": b"new"}, identities=pairs).digest
        != report.digest
    )
    assert (
        report.digest
        and report.digest != changes(base, tip, {}, {}, identities=pairs[:1]).digest
    )


def test_stored_spaces_affect_acceptance_even_when_display_ignores_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from harness_cli.release_check import changes, history
    from harness_core.leak.repository import Repository

    local = Repo(tmp_path)
    local.add("guide", "example")
    local.commit()
    base = local.git("rev-parse", "HEAD")
    raw = local.git("cat-file", "commit", base)
    monkeypatch.chdir(local.root)
    repo = Repository.current()
    policy = leak.Ruleset.local(leak.Denylist.empty())
    results: set[str] = set()
    for spaces in ("  ", "   "):
        commit = raw.replace(
            "author Example <", f"parent {base}\nauthor Example{spaces}<"
        )
        _, output = local.call(
            ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
            data=commit.encode(),
        )
        tip = output.strip()
        assert local.git("show", "-s", "--format=%an", tip) == "Example"
        _, pairs = history(repo, base, tip, policy)
        (pair,) = pairs
        # Hold both IDs and the role constant to isolate the pair in the digest.
        report = changes(base, base, {}, {}, identities=(replace(pair, commit=base),))
        assert report.digest
        results.add(report.digest)
    assert len(results) == 2


@pytest.mark.parametrize("size", [1, 1000])
def test_one_history_walk_for_all_pairs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: int,
) -> None:
    from unittest.mock import patch

    from harness_cli.release_check import new_identities
    from harness_core.leak import repository

    local = Repo(tmp_path)
    local.call(
        ["git", "fast-import", "--quiet"],
        data=(
            b"commit refs/heads/main\ncommitter Example <example@users.noreply.github.com> 1000000000 +0000\ndata 7\nexample\n\n"
            * size
            + b"done\n"
        ),
    )
    assert int(local.git("rev-list", "--count", "HEAD")) == size
    local.git("config", "user.email", "acme@users.noreply.github.com")
    local.add("guide", "one")
    local.commit()
    tip = local.git("rev-parse", "HEAD")
    monkeypatch.chdir(local.root)
    repo = repository.Repository.current()
    with patch.object(repository, "git", wraps=repository.git) as call:
        (pair,) = new_identities(repo, tip, [tip])
    assert pair.commit == tip and call.call_count == 1
    with pytest.raises(ValueError):
        new_identities(repo, tip, [tip, "0" * 40])


def test_accepted_pair_cannot_publish_a_personal_email(
    release_repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    address = "example" + "@" + "example.acme"
    release_repo.git("config", "user.email", address)
    release_repo.add("guide", "example")
    release_repo.commit()
    args = ["release", "check", "--json"]
    assert main(args) == 3
    digest = json.loads(capsys.readouterr().out)["digest"]
    assert main([*args, "--accept", digest]) == 3
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["accepted"] and address not in out
    findings = report["findings"]
    assert len(findings) == 2 and all("person.email" in hit for hit in findings)
    assert all(
        "noreply" in hit and "rewrite the unpublished commits" in hit
        for hit in findings
    )


def test_empty_cache_explains_how_to_prepare_the_locked_dependencies(
    release_repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from harness_cli import release_check

    def real_build(tree: Path, work: Path) -> tuple[tuple[Path, ...], Path]:
        return build(ROOT, work)

    release_repo.add("guide", "example")
    release_repo.commit()
    monkeypatch.setattr(release_check, "build", real_build)
    monkeypatch.setenv("UV_CACHE_DIR", str(release_repo.home / "empty"))
    assert main(["release", "check", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["error"] == "release_cache_missing"
    assert "uv sync --frozen" in report["retry"] and "network" in report["retry"]
    assert report["verdict"] == "unchecked" and "matrix" not in report


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize("kind", ["plain", "private", "builtin", "path"])
def test_worker_failure_reports_screened_stderr(
    release_repo: Repo, capsys: pytest.CaptureFixture[str], as_json: bool, kind: str
) -> None:
    from harness_cli.release_check import DRIVER

    from .test_leak_cli import key

    message = {
        "private": "example" + "-private-marker",
        "plain": "missing example dependency",
        "builtin": key(),
        "path": "example/guide",
    }[kind]
    release_repo.add(
        str(DRIVER), f"import sys\nsys.exit({message[:6]!r} + {message[6:]!r})\n"
    )
    release_repo.commit()
    assert main(["release", "check", *(["--json"] if as_json else [])]) == 1
    out = capsys.readouterr().out
    assert (message in out) == (kind == "plain")
    assert "release_worker_failed" in out
    if as_json:
        result = json.loads(out)
        assert result["verdict"] == "unchecked" and result["diagnostic"]
        assert not result["findings"]
