"""GitHub outcomes belong to the exact candidate, independent of the requested label."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import harness_cli

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


def ask(
    repo: Path, cap: pytest.CaptureFixture[str], *args: str, ok: bool = True
) -> dict[str, Any]:
    code = harness_cli.main(["candidate", *args, "--workspace", str(repo), "--json"])
    out = cap.readouterr()
    assert code == (0 if ok else 3), out
    return json.loads(out.out)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "repo"
    folder.mkdir()
    for args in (
        ["init", "-qb", "main"],
        ["config", "user.name", "Writer"],
        ["config", "user.email", "writer@example.test"],
        ["commit", "-qm", "base", "--allow-empty"],
        ["remote", "add", "origin", str(folder)],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
        ["switch", "-qc", "feature"],
        ["commit", "-qm", "change", "--allow-empty"],
        ["switch", "-q", "main"],
    ):
        subprocess.run(
            ["git", "-C", str(folder), *args],
            capture_output=True,
            check=True,
            timeout=10,
        )
    return folder


def test_begin_does_not_change_the_candidate_or_hold_the_lock(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import locks, paths

    before = ask(
        repo, capsys, "accept", "tax", "--source", "feature", "--owner", "writer"
    )
    request = ask(repo, capsys, "check", "testing")
    assert request["tips"] == before["release"]
    assert request["request"]
    assert locks.list_locks(paths.resolve(), repo) == []
    assert ask(repo, capsys, "status")["generation"] == before["generation"]


class GitHub:
    """Synthetic attempt API, including separate pages and a disposable logs archive."""

    def __init__(self, head: str):
        self.head = head
        self.required = ["lint", "tests"]
        self.checks = {"lint": "success", "tests": "success", "optional": "skipped"}
        self.total: int | None = None
        self.done = True
        self.log = "FAILED tests/test_names.py::test_order - AssertionError: reversed"
        self.available = True
        self.calls: list[str] = []
        self.job_attempt: int | None = None
        self.app = 17
        self.rule_app = 0
        self.slug = "org/repo"

    def api(
        self, repo: Path, endpoint: str, *, pages: bool = False, output: Any = None
    ) -> bytes:
        import zipfile

        self.calls.append(endpoint)
        if "/rules/branches/" in endpoint:
            assert pages
            return json.dumps(
                [
                    [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [
                                    {"context": key, "integration_id": self.rule_app}
                                    for key in self.required
                                ]
                            },
                        }
                    ]
                ]
            ).encode()
        if "/check-suites/" in endpoint:
            return json.dumps(
                {"id": 29, "head_sha": self.head, "app": {"id": self.app}}
            ).encode()
        _, _, _, _, _, ident, _, number, *_ = endpoint.split("/")
        run, attempt = int(ident), int(number)
        if endpoint.endswith("/logs"):
            from harness_core.errors import HarnessError

            if not self.available:
                raise HarnessError("candidate_github_unavailable")
            with zipfile.ZipFile(output, "w") as archive:
                archive.writestr("part.txt", self.log)
            return b""
        if "/jobs?" in endpoint:
            assert pages
            return json.dumps(
                [
                    {
                        "total_count": self.total or len(self.checks),
                        "jobs": [
                            dict(
                                id=i,
                                run_id=run,
                                run_attempt=self.job_attempt or attempt,
                                head_sha=self.head,
                                name=job,
                                status="in_progress"
                                if outcome == "running"
                                else "completed",
                                conclusion=None if outcome == "running" else outcome,
                            )
                        ],
                    }
                    for i, (job, outcome) in enumerate(self.checks.items(), 1)
                ]
            ).encode()
        return json.dumps(
            dict(
                id=run,
                run_attempt=attempt,
                head_sha=self.head,
                repository={"full_name": self.slug},
                head_repository={"full_name": self.slug},
                status="completed" if self.done else "in_progress",
                check_suite_id=29,
                conclusion="failure"
                if "failure" in self.checks.values()
                else "success",
                workflow_id=7,
                run_started_at="2026-12-22T13:13:00Z",
            )
        ).encode()


@pytest.fixture
def bench(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[GitHub, str]:
    from harness_core import candidate_github as github

    current = ask(
        repo, capsys, "accept", "tax", "--source", "feature", "--owner", "writer"
    )
    trial = GitHub(current["release"]["repo"])

    def slug(_repo: Path, _line: str) -> str:
        return "org/repo"

    monkeypatch.setattr(github, "repository", slug)
    monkeypatch.setattr(github, "api", trial.api)
    request = ask(repo, capsys, "check", "testing")["request"]
    return trial, request


def test_same_subject_shares_a_pass_and_drift_removes_it(
    repo: Path, bench: tuple[GitHub, str], capsys: pytest.CaptureFixture[str]
) -> None:
    trial, key = bench
    answer = ask(repo, capsys, "record", key, "--github", "11", "--attempt", "1")
    assert answer["state"] == "passed" and answer["latest"]
    status = ask(repo, capsys, "status")
    assert status["checks"]["testing"] == status["checks"]["release"]
    assert status["checks"]["release"]["repo"]["state"] == "passed"
    assert all(not path.endswith("/logs") for path in trial.calls)
    assert ask(repo, capsys, "record", key) == answer
    trial.required.append("extra")
    assert ask(repo, capsys, "status")["checks"]["release"]["repo"]["state"] == "stale"
    trial.required.pop()
    ask(repo, capsys, "hold", "tax", "--reason", "review H")
    result = ask(repo, capsys, "status")
    assert result["checks"]["release"] == {}
    assert result["checks"]["testing"]["repo"]["state"] == "passed"


def test_unreadable_rules_cannot_create_or_confirm_a_pass(
    repo: Path,
    bench: tuple[GitHub, str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import candidate_github as github
    from harness_core.errors import HarnessError

    trial, key = bench
    trial.required = []
    args = ["record", key, "--github", "11", "--attempt"]
    ask(repo, capsys, *args, "1")

    def outage(
        folder: Path, endpoint: str, *, pages: bool = False, output: Any = None
    ) -> bytes:
        if "/rules/" in endpoint:
            raise HarnessError("candidate_github_unavailable")
        return trial.api(folder, endpoint, pages=pages, output=output)

    with monkeypatch.context() as patch:
        patch.setattr(github, "api", outage)
        assert (
            ask(repo, capsys, *args, "2", ok=False)["code"]
            == "candidate_github_unavailable"
        )
        assert (
            ask(repo, capsys, "status", ok=False)["code"]
            == "candidate_github_unavailable"
        )

    assert ask(repo, capsys, "status")["checks"]["release"]["repo"]["attempt"] == 1
    assert ask(repo, capsys, *args, "2")["state"] == "passed"


def test_reject_mismatched_repository_tip_attempt_and_missing_page(
    repo: Path, bench: tuple[GitHub, str], capsys: pytest.CaptureFixture[str]
) -> None:
    trial, key = bench
    args = ["record", key, "--github", "55", "--attempt", "2"]
    for field, wrong in (
        ("slug", "org/other"),
        ("head", "0" * 40),
        ("job_attempt", 1),
        ("total", 4),
    ):
        old = getattr(trial, field)
        setattr(trial, field, wrong)
        result = ask(repo, capsys, *args, ok=False)
        assert result["code"] in ("candidate_wrong_run", "candidate_github_invalid")
        setattr(trial, field, old)
    assert "checks" not in ask(repo, capsys, "status")


def test_required_and_fallback_skip_rules(
    repo: Path, bench: tuple[GitHub, str], capsys: pytest.CaptureFixture[str]
) -> None:
    trial, key = bench
    trial.checks["tests"] = "skipped"
    for attempt in range(1, 7):
        match attempt:
            case 2:
                trial.required = []
            case 3:
                trial.checks["lint"] = "skipped"
            case 4:
                trial.checks = {"lint": "success", "tests": "cancelled"}
            case 5:
                trial.checks["tests"] = "success"
                trial.required = ["tests"]
                trial.rule_app = 18
            case 6:
                trial.rule_app = trial.app
            case _:
                pass
        expected = attempt in (2, 6)
        result = ask(
            repo,
            capsys,
            "record",
            key,
            "--github",
            "3",
            "--attempt",
            str(attempt),
            ok=expected,
        )
        assert (result["state"] == "passed") == expected
        if attempt == 2:
            assert {j["name"] for j in result["jobs"] if j["result"] == "skipped"} == {
                "optional",
                "tests",
            }


def test_running_red_and_late_pass_are_distinct(
    repo: Path, bench: tuple[GitHub, str], capsys: pytest.CaptureFixture[str]
) -> None:
    trial, key = bench
    trial.done = False
    trial.checks["tests"] = "running"
    args = ["record", key, "--github", "50", "--attempt", "2"]
    assert ask(repo, capsys, *args, ok=False)["state"] == "running"
    assert harness_cli.main(["candidate", "status", "--workspace", str(repo)]) == 0
    assert "1 of 2 checks passed, 1 running" in capsys.readouterr().out.splitlines()[0]
    trial.done = True
    trial.checks["tests"] = "failure"
    trial.available = False
    failed = ask(repo, capsys, "record", key, ok=False)
    assert failed["logs"] == "unavailable" and failed["state"] == "failed"
    trial.checks["tests"] = "success"
    assert ask(repo, capsys, *args, ok=False)["code"] == "candidate_conflicting_result"
    early = ask(repo, capsys, *args[:-1], "1", ok=False)
    assert not early["latest"]
    assert ask(repo, capsys, "status")["checks"]["release"]["repo"]["state"] == "failed"


def test_known_failure_expires_and_cannot_waive_the_result(
    repo: Path, bench: tuple[GitHub, str], capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC, datetime, timedelta

    from harness_core import paths, work

    trial, key = bench
    trial.checks["tests"] = "failure"
    today = datetime.now(UTC).date()

    def days(n: int) -> str:
        return (today + timedelta(days=n)).isoformat()

    failed = ask(
        repo, capsys, "record", key, "--github", "17", "--attempt", "1", ok=False
    )
    assert failed["logs"] == "available" and len(failed["failures"]) == 1
    failure = failed["failures"][0]
    assert failure["test"] == "tests/test_names.py::test_order"
    cmd = ["known", failure["id"], "--owner", "writer-a", "--from", key, "--until"]
    for end in (days(0), days(8), "never"):
        assert not ask(repo, capsys, *cmd, end, ok=False)["ok"]
    ask(repo, capsys, *cmd, days(7))

    def current() -> dict[str, Any]:
        return ask(repo, capsys, "status")["checks"]["release"]["repo"]

    labeled = current()
    assert labeled["state"] == "failed"
    assert labeled["failures"][0]["known"] == {"owner": "writer-a", "until": days(7)}
    with work.open_db(paths.resolve(), repo, write=True) as db:
        db.execute("UPDATE candidate_known SET until=?", (days(0),))
    assert current()["failures"][0]["known"] is None
    ask(repo, capsys, *cmd, days(3))
    trial.checks["tests"] = "success"
    ask(repo, capsys, "record", key, "--github", "18", "--attempt", "1")
    trial.checks["tests"] = "failure"
    ask(repo, capsys, "record", key, "--github", "19", "--attempt", "1", ok=False)
    assert current()["failures"][0]["known"] is None


def test_github_program_reads_the_configured_remote_and_all_pages(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import sys

    from harness_core import candidate_github as github
    from harness_core import leak

    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "set-url",
            "origin",
            "git@github.com:Org/Example.git",
        ],
        timeout=10,
        check=True,
    )
    gh = repo.parent / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        + r"""
import sys,json
assert sys.argv[1:6]==['api','--hostname','github.com','--method','GET']
assert '--include' in sys.argv
path=sys.argv[-1]
assert path.startswith('repos/org/example/')
def page(body, headers=''):
    print('HTTP/2.0 200 OK\n' + headers + '\r\n' + json.dumps(body))
if '/rules/' in path:
    assert path.endswith('/rules/branches/release%2Fstable?per_page=100')
    page([])
elif '/jobs?' in path:
    assert '--paginate' in sys.argv
    for i,name,state in [(3,'run','success'),(4,'conditional','skipped')]:
        page({'total_count':2,'jobs':[dict(id=i,run_id=11,head_sha='a'*40,name=name,status='completed',conclusion=state)]},
             'Link: <next>; rel="next"\r\n' if i == 3 else '')
else:
    assert path.endswith('/runs/11/attempts/2')
    project={'full_name':'org/example'}
    page(dict(id=11,run_attempt=2,head_sha='a'*40,status='completed',conclusion='success',workflow_id=2,run_started_at='2026-12-22T13:13:00Z',
              repository=project,head_repository=project))
"""
    )
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(repo.parent) + os.pathsep + os.environ["PATH"])
    result = github.read(
        repo,
        "refs/remotes/origin/release/stable",
        "a" * 40,
        11,
        2,
        leak.Ruleset.local(),
    )
    assert (
        result["state"] == "passed" and result["fallback"] and len(result["jobs"]) == 2
    )


_UPGRADE = {
    "message": "Upgrade to GitHub Pro or make this repository public to enable this feature.",
    "documentation_url": "https://docs.github.com/rest/repos/rules#get-rules-for-a-branch",
    "status": "403",
}


def test_only_the_observed_plan_refusal_allows_fallback(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import sys

    from harness_core import candidate_github as github

    def slug(_repo: Path, _line: str) -> str:
        return "org/repo"

    monkeypatch.setattr(github, "repository", slug)
    req = ask(repo, capsys, "check", "release")
    trial = GitHub(req["tips"]["repo"])
    get = github.api

    def routed(
        folder: Path, endpoint: str, *, pages: bool = False, output: Any = None
    ) -> bytes:
        if "/rules/" in endpoint:
            return get(folder, endpoint, pages=pages)
        return trial.api(folder, endpoint, pages=pages, output=output)

    monkeypatch.setattr(github, "api", routed)
    gh = repo.parent / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport os,sys\nprint(os.environ['ANSWER'])\nsys.exit(1)\n"
    )
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(repo.parent) + os.pathsep + os.environ["PATH"])
    args = ["record", req["request"], "--github", "11", "--attempt", "1"]
    body = json.dumps(_UPGRADE)
    for response in (
        "HTTP/2.0 403 Forbidden\n\n"
        + json.dumps({**_UPGRADE, "message": "Access denied"}),
        "HTTP/2.0 403 Forbidden\n\n"
        + json.dumps({**_UPGRADE, "documentation_url": "elsewhere"}),
        "HTTP/2.0 500 Error\n\n" + body,
        "HTTP/2.0 403 Forbidden\nX-RateLimit-Remaining: 0\r\n\r\n" + body,
        'HTTP/2.0 200 OK\nLink: <next>; rel="next"\n\n[]\nHTTP/2.0 403 Forbidden\n\n'
        + body,
    ):
        monkeypatch.setenv("ANSWER", response)
        assert not ask(repo, capsys, *args, ok=False)["ok"]
    monkeypatch.setenv("ANSWER", "HTTP/2.0 403 Forbidden\n\n" + body)
    result = ask(repo, capsys, *args)
    assert result["fallback"] and result["plan_limited"]
    assert harness_cli.main(["candidate", "status", "--workspace", str(repo)]) == 0
    assert "plan has no branch rules" in capsys.readouterr().out


def test_github_errors_keep_only_the_status_and_a_safe_reason(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    import sys

    from harness_core import candidate_github as github

    def slug(_repo: Path, _line: str) -> str:
        return "org/repo"

    monkeypatch.setattr(github, "repository", slug)
    gh = repo.parent / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        + r"""
import os,sys
with open('../calls', 'a') as calls:
    print(sys.argv[-1],file=calls)
code=os.environ["CODE"]
if sys.argv[-1]=='repos/org/repo' and os.environ["VISIBLE"]=='yes':
    print('HTTP/2.0 200 OK\n\n{"full_name":"org/repo"}')
    sys.exit(0)
if code:
    print('HTTP/2.0 '+code+' Error\n\n{"message":"sensitive content"}')
print('sensitive diagnostic',file=sys.stderr)
sys.exit(1)
"""
    )
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(repo.parent) + os.pathsep + os.environ["PATH"])
    req = ask(repo, capsys, "check", "release")
    calls = repo.parent / "calls"
    for code, visible, expected in (
        ("404", "no", "cannot access org/repo"),
        ("404", "yes", "run 11, attempt 2"),
        ("401", "no", "sign in"),
        ("403", "no", "permission"),
        ("429", "no", "rate limit"),
        ("503", "no", "unavailable"),
        ("", "no", "network"),
    ):
        calls.write_text("")
        monkeypatch.setenv("CODE", code)
        monkeypatch.setenv("VISIBLE", visible)
        answer = ask(
            repo,
            capsys,
            "record",
            req["request"],
            "--github",
            "11",
            "--attempt",
            "2",
            ok=False,
        )
        assert expected in answer["message"].lower()
        assert answer.get("http_status") == (int(code) if code else None)
        assert "sensitive" not in json.dumps(answer)
        assert calls.read_text().splitlines().count("repos/org/repo") == int(
            code == "404"
        )


def test_a_failure_needs_no_logs_and_private_parameters_are_withheld(
    repo: Path, bench: tuple[GitHub, str], capsys: pytest.CaptureFixture[str]
) -> None:
    trial, key = bench
    trial.checks["lint"] = "failure"
    trial.log = "2026-12-22T01:23:45Z ERROR tests/test_total.py::test_total[one] - unsafe\u001b text"
    data = ask(repo, capsys, "record", key, "--github", "9", "--attempt", "1", ok=False)
    assert data["state"] == "failed" and data["failures"][0]["reason"] == "[withheld]"
    assert "unsafe" not in json.dumps(data)
    trial.available = False
    assert ask(repo, capsys, "record", key, ok=False)["failures"] == data["failures"]


def test_duplicate_job_name_and_inconsistent_app_rules_cannot_pass(
    repo: Path,
    bench: tuple[GitHub, str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import candidate_github as github

    trial, key = bench
    args = ["record", key, "--github", "17", "--attempt", "1"]

    def doubled(
        folder: Path, endpoint: str, *, pages: bool = False, output: Any = None
    ) -> bytes:
        if "/rules/" in endpoint:
            return json.dumps(
                [
                    [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [
                                    {"context": "tests", "integration_id": 12},
                                    {"context": "tests", "integration_id": 17},
                                ]
                            },
                        }
                    ]
                ]
            ).encode()
        return trial.api(folder, endpoint, pages=pages, output=output)

    monkeypatch.setattr(github, "api", doubled)
    assert not ask(repo, capsys, *args, ok=False)["ok"]


def test_one_green_sibling_cannot_approve_the_vector(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import candidate_github as github

    group = repo.parent / "siblings"
    group.mkdir()
    api, web = group / "api", group / "web"
    for folder in (api, web):
        folder.mkdir()
        for args in (
            ["init", "-qb", "main"],
            [
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.test",
                "commit",
                "-qm",
                folder.name,
                "--allow-empty",
            ],
            ["remote", "add", "origin", str(folder)],
            ["update-ref", "refs/remotes/origin/main", "HEAD"],
            ["switch", "-qc", "unit"],
            [
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.test",
                "commit",
                "-qm",
                "unit",
                "--allow-empty",
            ],
            ["switch", "-q", "main"],
        ):
            subprocess.run(
                ["git", "-C", str(folder), *args],
                capture_output=True,
                check=True,
                timeout=10,
            )
    ask(
        group,
        capsys,
        "accept",
        "both",
        "--owner",
        "writer",
        "--source",
        "api=unit",
        "--source",
        "web=unit",
    )
    req = ask(group, capsys, "check", "release")
    trial = GitHub(req["tips"]["api"])

    def slug(folder: Path, line: str) -> str:
        return "org/" + folder.name

    monkeypatch.setattr(github, "repository", slug)
    monkeypatch.setattr(github, "api", trial.api)
    trial.slug = "org/api"
    ask(
        group,
        capsys,
        "record",
        req["request"],
        "--repo",
        "api",
        "--github",
        "9",
        "--attempt",
        "1",
    )
    status = ask(group, capsys, "status")
    assert status["release_state"] == "incomplete"
    assert harness_cli.main(["candidate", "status", "--workspace", str(group)]) == 0
    assert "1 of 2 repositories" in capsys.readouterr().out.splitlines()[0]
    trial.slug = "org/web"
    trial.head = req["tips"]["web"]
    ask(
        group,
        capsys,
        "record",
        req["request"],
        "--repo",
        "web",
        "--github",
        "10",
        "--attempt",
        "1",
    )
    assert ask(group, capsys, "status")["release_state"] == "passed"


def test_new_failure_while_status_reads_rules_cannot_leave_a_green(
    repo: Path,
    bench: tuple[GitHub, str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import candidate_github as github

    trial, key = bench
    ask(repo, capsys, "record", key, "--github", "11", "--attempt", "1")
    fetch = github.required

    def during(folder: Path, slug: str, line: str) -> github.Rules:
        with monkeypatch.context() as patch:
            patch.setattr(github, "required", fetch)
            trial.checks["tests"] = "failure"
            ask(
                repo,
                capsys,
                "record",
                key,
                "--github",
                "11",
                "--attempt",
                "2",
                ok=False,
            )
        return fetch(folder, slug, line)

    monkeypatch.setattr(github, "required", during)
    assert ask(repo, capsys, "status")["release_state"] == "failed"


def test_a_later_rerun_of_an_older_run_wins_by_start_time(
    repo: Path,
    bench: tuple[GitHub, str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import candidate_github as github

    trial, key = bench

    def timestamp(
        folder: Path, endpoint: str, *, pages: bool = False, output: Any = None
    ) -> bytes:
        raw = trial.api(folder, endpoint, pages=pages, output=output)
        if not pages and not output:
            row = json.loads(raw)
            row["run_started_at"] = (
                "2026-12-22T13:00:00Z" if row["id"] == 20 else "2026-12-22T14:00:00Z"
            )
            return json.dumps(row).encode()
        return raw

    monkeypatch.setattr(github, "api", timestamp)
    trial.checks["tests"] = "failure"
    ask(repo, capsys, "record", key, "--github", "11", "--attempt", "2", ok=False)
    trial.checks["tests"] = "success"
    assert not ask(
        repo, capsys, "record", key, "--github", "20", "--attempt", "1", ok=False
    )["latest"]
    assert ask(repo, capsys, "status")["release_state"] == "failed"
