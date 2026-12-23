"""Live GitHub evidence for a candidate. No sign-in or stored approval."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import harness_cli

pytestmark = pytest.mark.usefixtures("isolated_agent_environment", "candidate_enabled")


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


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        capture_output=True,
        timeout=10,
    ).stdout.strip()


def check(
    name: str, tip: str, conclusion: str = "success", *, ident: int = 1, app: int = 17
) -> dict[str, Any]:
    return dict(
        name=name,
        id=ident,
        app={"id": app},
        head_sha=tip,
        status="in_progress" if conclusion == "running" else "completed",
        conclusion=conclusion,
    )


class GitHub:
    def __init__(self, base: str, tip: str):
        self.base = base
        self.tip = tip
        self.calls: list[str] = []
        self.rules: list[dict[str, Any]] = [
            dict(
                type="required_status_checks",
                parameters=dict(
                    required_status_checks=[dict(context="tests", integration_id=17)]
                ),
            )
        ]
        self.branch: dict[str, Any] = {
            "commit": {"sha": base},
            "protection": {"required_status_checks": {"contexts": [], "checks": []}},
        }
        self.runs = [check("tests", tip)]
        self.count: int | None = None
        self.unavailable = ""

    def api(
        self, repo: Path, endpoint: str, *, deadline: float, pages: bool = False
    ) -> bytes:
        from harness_core import work

        self.calls.append(endpoint)
        if self.unavailable and self.unavailable in endpoint:
            raise work.LocalRefusal(
                "candidate_github_unavailable", "GitHub is unavailable."
            )
        if "/rules/" in endpoint:
            assert pages
            return json.dumps([self.rules]).encode()
        if "/branches/" in endpoint:
            return json.dumps(self.branch).encode()
        assert pages and endpoint.endswith("/check-runs?filter=latest")
        sha = endpoint.split("/commits/")[1].split("/")[0]
        rows = [r for r in self.runs if r["head_sha"] == sha]
        count = self.count if self.count is not None else len(rows)
        return json.dumps(
            [dict(total_count=count, check_runs=[row]) for row in rows]
            or [dict(total_count=count, check_runs=[])]
        ).encode()


@pytest.fixture
def bench(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> GitHub:
    from harness_core import candidate_github as github

    current = ask(
        repo, capsys, "accept", "tax", "--source", "feature", "--owner", "writer"
    )
    trial = GitHub(current["base"]["repo"], current["release"]["repo"])

    def slug(_folder: Path, _line: str) -> str:
        return "org/repo"

    monkeypatch.setattr(github, "repository", slug)
    monkeypatch.setattr(github, "api", trial.api)
    return trial


def test_live_checks_require_approved_names(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    bench.rules = []
    bench.runs = [check("labels", bench.tip)]
    (repo / ".harness.toml").write_text('[candidate]\nrequired_checks=["labels"]\n')
    result = ask(repo, capsys, "check", "release", ok=False)
    assert result["release_state"] == "unconfirmed"
    assert "required_checks" in result["checks"]["release"]["repo"]["message"]


def test_live_checks_refuse_required_workflows(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    for kind in (
        "workflows",
        "required_deployments",
        "code_scanning",
        "unknown_future_check",
    ):
        bench.rules = [{"type": kind}]
        row = ask(repo, capsys, "check", "testing", ok=False)
        assert kind in row["checks"]["testing"]["repo"]["message"]


def test_check_tracks_a_rerun(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import paths, work

    assert ask(repo, capsys, "check", "release")["release_state"] == "passed"
    assert len(bench.calls) == 3
    bench.runs.append(check("tests", bench.tip, "failure", ident=2))
    answer = ask(repo, capsys, "check", "release", ok=False)
    assert answer["release_state"] == answer["testing_state"] == "failed"
    assert len(bench.calls) == 6
    with work.open_db(paths.resolve(), repo) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('candidate_requests','candidate_runs','candidate_known')"
            ).fetchall()
            == []
        )


def test_status_keeps_local_hold_on_an_outage(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(repo, capsys, "hold", "tax", "--reason", "review H")
    bench.unavailable = "/rules/"
    shown = ask(repo, capsys, "status")
    assert shown["members"][0]["hold"] == "review H"
    assert (
        shown["testing"]["repo"] == bench.tip
        and shown["release_state"] == "unconfirmed"
    )
    assert harness_cli.main(["candidate", "status", "--workspace", str(repo)]) == 0
    text = capsys.readouterr().out
    assert (
        "not confirmed" in text.splitlines()[0]
        and "review H" in text
        and "Build on" in text
    )
    assert not bench.calls
    bench.unavailable = "org/repo/branches/main"
    assert (
        "classic branch protection"
        in ask(repo, capsys, "check", "release", ok=False)["checks"]["release"]["repo"][
            "message"
        ]
    )


def test_rule_names_are_combined_with_classic_protection_and_the_approved_file(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / ".harness.toml").write_text(
        '[candidate]\nrequired_checks=["tests","format"]\n'
    )
    git(repo, "add", "--", ".harness.toml")
    git(repo, "commit", "-qm", "approved checks")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = ask(repo, capsys, "refresh")
    bench.branch["commit"]["sha"] = result["base"]["repo"]
    bench.branch["protection"]["required_status_checks"] = {"contexts": ["classic"]}
    tip = result["release"]["repo"]
    bench.runs = [
        check("tests", tip, app=18),
        check("classic", tip, ident=2),
        check("format", tip, ident=3),
    ]
    result = ask(repo, capsys, "check", "release", ok=False)
    assert result["release_state"] == "incomplete"
    bench.runs[0] = check("tests", tip)
    assert ask(repo, capsys, "check", "release")["release_state"] == "passed"
    bench.runs.pop()
    assert (
        ask(repo, capsys, "check", "release", ok=False)["release_state"] == "incomplete"
    )
    bench.rules = []
    bench.branch["protection"] = {}
    result = ask(repo, capsys, "check", "release", ok=False)
    assert "classic branch protection" in result["checks"]["release"]["repo"]["message"]


def test_skips_reruns_pagination_and_optional_failures(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    bench.runs = [check("tests", bench.tip, "skipped")]
    assert (
        ask(repo, capsys, "check", "release", ok=False)["release_state"] == "incomplete"
    )
    bench.runs.append(check("tests", bench.tip, ident=2))
    bench.runs.append(check("extra", bench.tip, "failure", ident=3))
    assert (
        harness_cli.main(["candidate", "check", "release", "--workspace", str(repo)])
        == 0
    )
    shown = capsys.readouterr().out
    assert (
        "green" in shown.splitlines()[0]
        and "Not required" in shown
        and "extra" in shown
    )
    for result in ("failure", "cancelled", "running"):
        bench.runs[0] = check("tests", bench.tip, result)
        assert (
            harness_cli.main(
                ["candidate", "check", "release", "--workspace", str(repo)]
            )
            == 3
        )
        assert "/runs/1" in capsys.readouterr().out
    bench.count = 4
    assert ask(repo, capsys, "status")["release_state"] == "unconfirmed"
    bench.count = None
    bench.runs[0] = bench.runs[1]
    assert ask(repo, capsys, "status")["release_state"] == "unconfirmed"


# Shortened from two recorded filter=latest responses. The protections of
# the classic branch endpoint are supplied separately by the test.
RECORDED = {
    "12e46c156ad9682fc84e4377f9c1bcafab931b3a": [
        (
            157558136390,
            137872225663,
            "Mapped Node tests (${{ matrix.node }})",
            "skipped",
            15368,
        ),
        (
            157558136156,
            137872225663,
            "lock, lint, format, types, tests",
            "skipped",
            15368,
        ),
        (
            157558074131,
            137872225663,
            "Check for a verified pull request",
            "success",
            15368,
        ),
        (
            157536285243,
            137854785197,
            "Check for a verified pull request",
            "skipped",
            15368,
        ),
        (157536283219, 137854785197, "Mapped Node tests (26)", "success", 15368),
        (157536283183, 137854785197, "Mapped Node tests (22)", "success", 15368),
        (
            157536282999,
            137854785197,
            "lock, lint, format, types, tests",
            "success",
            15368,
        ),
        (157536282411, 137854785197, "Mapped Node tests (24)", "success", 15368),
    ],
    "cfa83a9d130c78166d31c56f52ca85f169f31456": [
        (157060543536, 137474758650, "Mapped Node tests (24)", "success", 15368),
        (157060543495, 137474758650, "Mapped Node tests (26)", "success", 15368),
        (
            157060543469,
            137474758650,
            "lock, lint, format, types, tests",
            "cancelled",
            15368,
        ),
        (157060543453, 137474758650, "Mapped Node tests (22)", "success", 15368),
        (
            157060472143,
            137474758650,
            "Check for a verified pull request",
            "success",
            15368,
        ),
    ],
}
RULES: list[dict[str, Any]] = [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {
        "type": "required_status_checks",
        "parameters": {
            "strict_required_status_checks_policy": False,
            "do_not_enforce_on_create": False,
            "required_status_checks": [
                {
                    "context": "lock, lint, format, types, tests",
                    "integration_id": 15368,
                },
                {"context": "Mapped Node tests (22)", "integration_id": 15368},
                {"context": "Mapped Node tests (24)", "integration_id": 15368},
                {"context": "Mapped Node tests (26)", "integration_id": 15368},
            ],
        },
    },
]


def test_recorded_latest_suites_confirm_the_published_tip_and_reject_the_cancelled_rerun(
    repo: Path, bench: GitHub
) -> None:
    import time

    from harness_core import candidate_github as github
    from harness_core import leak

    bench.rules = RULES
    rules = leak.Ruleset.local()
    deadline = time.monotonic() + 10
    required, _ = github.required(
        repo, "org/repo", "refs/remotes/origin/main", bench.base, [], rules, deadline
    )
    for sha, items in RECORDED.items():
        bench.runs = [
            dict(
                check(name, sha, outcome, ident=identifier, app=app),
                check_suite={"id": suite},
            )
            for identifier, suite, name, outcome, app in items
        ]
        result = github.read(repo, "org/repo", sha, required, rules, deadline)
        if sha.startswith("12e46c15"):
            assert result["state"] == "passed"
            assert len(result["jobs"]) == 4
        else:
            assert result["state"] == "failed"
            assert any(
                row["result"] == "cancelled"
                for job in result["jobs"]
                for row in job["runs"]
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
    req = ask(repo, capsys, "accept", "tax", "--source", "feature", "--owner", "writer")
    trial = GitHub(req["base"]["repo"], req["testing"]["repo"])
    get = github.api

    def routed(
        folder: Path, endpoint: str, *, deadline: float, pages: bool = False
    ) -> bytes:
        if "/rules/" in endpoint:
            return get(folder, endpoint, pages=pages, deadline=deadline)
        return trial.api(folder, endpoint, pages=pages, deadline=deadline)

    monkeypatch.setattr(github, "api", routed)
    gh = repo.parent / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport os,sys\nprint(os.environ['ANSWER'])\nsys.exit(1)\n"
    )
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(repo.parent) + os.pathsep + os.environ["PATH"])
    args = ["check", "release"]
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
    incomplete = ask(repo, capsys, *args, ok=False)
    assert (
        "plan has no branch rules" in incomplete["checks"]["release"]["repo"]["message"]
    )
    trial.branch["protection"]["required_status_checks"]["contexts"] = ["tests"]
    result = ask(repo, capsys, *args)
    assert result["checks"]["release"]["repo"]["plan_limited"]
    assert harness_cli.main(["candidate", *args, "--workspace", str(repo)]) == 0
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
    ask(repo, capsys, "accept", "tax", "--source", "feature", "--owner", "writer")
    calls = repo.parent / "calls"
    for code, visible, expected in (
        ("404", "no", "cannot access org/repo"),
        ("404", "yes", "branch rules"),
        ("401", "no", "sign in"),
        ("403", "no", "permission"),
        ("429", "no", "rate limit"),
        ("503", "no", "unavailable"),
        ("", "no", "network"),
    ):
        calls.write_text("")
        monkeypatch.setenv("CODE", code)
        monkeypatch.setenv("VISIBLE", visible)
        answer = ask(repo, capsys, "check", "release", ok=False)["checks"]["release"][
            "repo"
        ]
        assert expected in answer["message"].lower()
        assert answer.get("http_status") == (int(code) if code else None)
        assert "sensitive" not in json.dumps(answer)
        assert calls.read_text().splitlines().count("repos/org/repo") == int(
            code == "404"
        )


def test_live_github_program_checks_every_page_and_stops_at_one_deadline(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    import sys

    ask(repo, capsys, "accept", "tax", "--source", "feature", "--owner", "writer")
    initial = ask(repo, capsys, "hold", "tax", "--reason", "review H")
    git(repo, "remote", "set-url", "origin", "git@github.com:Org/Example.git")
    monkeypatch.setenv("BASE", initial["base"]["repo"])
    gh = repo.parent / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        + r"""
import os,json,sys,time
assert sys.argv[1:7]==['api','--hostname','github.com','--method','GET','--include']
path=sys.argv[-1]
assert path.startswith('repos/org/example/')
def page(body, headers=''):
    print('HTTP/2.0 200 OK\n' + headers + '\r\n' + json.dumps(body))
if '/rules/' in path:
    assert '--paginate' in sys.argv
    page([])
elif '/branches/' in path:
    if 'SLOW_BRANCH' in os.environ:
        time.sleep(30)
    page(dict(commit=dict(sha=os.environ["BASE"]),protection=dict(required_status_checks=dict(contexts=["lint"]))))
else:
    assert '--paginate' in sys.argv and path.endswith('check-runs?filter=latest&per_page=100')
    sha=path.split('/commits/')[1].split('/')[0]
    for i,state in [(3,'success'),(4,'cancelled')]:
        page({'total_count':2,'check_runs':[dict(id=i,head_sha=sha,name="lint",status="completed",conclusion=state)]},
             'Link: <next>; rel="next"\r\n' if i == 3 else '')
"""
    )
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(repo.parent) + os.pathsep + os.environ["PATH"])
    status = ask(repo, capsys, "check", "release", ok=False)
    assert status["release_state"] == status["testing_state"] == "failed"
    monkeypatch.setenv("SLOW_BRANCH", "yes")
    result = ask(repo, capsys, "check", "testing", "--timeout", "1", ok=False)
    assert result["testing_state"] == "unconfirmed" and result["github_seconds"] >= 1
    assert "Timed out" in result["checks"]["testing"]["repo"]["message"]
    assert (
        result["testing"] == initial["testing"]
        and result["members"] == initial["members"]
    )


def test_siblings_share_one_deadline_and_each_has_a_veto(
    repo: Path,
    bench: GitHub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import threading

    from harness_core import candidate_github as github
    from harness_core import candidate_results, paths
    from harness_core.candidate_store import Store

    store = Store(paths.resolve(), repo, {"api": repo, "web": repo})
    ready = threading.Barrier(2, timeout=5)
    limits: set[float] = set()

    def per_repo(
        folder: Path, endpoint: str, *, deadline: float, pages: bool = False
    ) -> bytes:
        limits.add(deadline)
        if "/rules/" in endpoint:
            ready.wait()
        if "/branches/web" in endpoint and "/rules/" not in endpoint:
            return b"{}"
        return bench.api(folder, endpoint, deadline=deadline, pages=pages)

    monkeypatch.setattr(github, "api", per_repo)
    names = list(store.repos)
    tips = dict.fromkeys(names, bench.tip)
    result = candidate_results.status(
        store,
        dict(
            lines={n: "refs/remotes/origin/" + n for n in names},
            base=dict.fromkeys(names, bench.base),
            testing=tips,
            release=tips,
        ),
        10,
    )
    assert len(limits) == 1
    assert result["checks"]["release"]["api"]["state"] == "passed"
    assert result["release_state"] == "unconfirmed"


def test_only_published_settings_name_checks(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    bench.rules = []
    (repo / ".harness.toml").write_text(
        '[candidate]\nrequired_checks=["tests","lint"]\n'
    )
    git(repo, "add", "--", ".harness.toml")
    git(repo, "commit", "-qm", "require tests")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = ask(repo, capsys, "refresh")
    bench.branch["commit"]["sha"] = result["base"]["repo"]
    tip = result["release"]["repo"]
    bench.runs = [check("tests", tip), check("lint", tip, ident=2)]
    cmd = ["candidate", "check", "release", "--workspace", str(repo)]
    assert harness_cli.main(cmd) == 0
    shown = capsys.readouterr().out
    assert (
        "only" in shown.lower()
        and ".harness.toml" in shown
        and "lint" in shown
        and "tests" in shown
    )
    # The same names may be required by GitHub as well. A set comparison loses that distinction.
    bench.branch["protection"]["required_status_checks"]["contexts"] = ["tests"]
    assert harness_cli.main(cmd) == 0
    assert "only" not in capsys.readouterr().out.lower()


def test_admission_rules_are_visible_but_unknown_requirements_still_block(
    repo: Path, bench: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    names = ["pull_request", "required_linear_history", "required_signatures"]
    bench.rules.extend({"type": name} for name in names)
    assert (
        harness_cli.main(["candidate", "check", "release", "--workspace", str(repo)])
        == 0
    )
    text = capsys.readouterr().out
    assert "not checked here" in text.lower() and all(name in text for name in names)
    bench.rules.append({"type": "new_requirement"})
    assert (
        ask(repo, capsys, "check", "release", ok=False)["release_state"]
        == "unconfirmed"
    )


def test_unpushed_commit_has_its_own_diagnosis(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import sys
    import time

    from harness_core import candidate_github as github
    from harness_core import work

    gh = repo.parent / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        + r"""
import os,json,sys
print('HTTP/2.0 422 Unprocessable Entity\n\n'+json.dumps({'message':os.environ['ANSWER']}))
sys.exit(1)
"""
    )
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(repo.parent) + os.pathsep + os.environ["PATH"])
    tip = "ad" * 20
    endpoint = f"repos/org/example/commits/{tip}/check-runs?filter=latest"
    monkeypatch.setenv("ANSWER", "No commit found for SHA: " + tip)
    with pytest.raises(work.LocalRefusal) as err:
        github.api(repo, endpoint, deadline=time.monotonic() + 10)
    assert tip[:12] in err.value.said and "not on GitHub yet" in err.value.said
    monkeypatch.setenv("ANSWER", "Validation failed")
    with pytest.raises(work.LocalRefusal) as other:
        github.api(repo, endpoint, deadline=time.monotonic() + 10)
    assert "not on GitHub yet" not in other.value.said


def test_repository_settings_preserve_every_required_github_name() -> None:
    import tomllib

    from harness_core import candidate_results

    doc = tomllib.loads(
        (Path(__file__).resolve().parents[1] / ".harness.toml").read_text()
    )
    required = {
        r["context"]
        for rule in RULES
        if rule["type"] == "required_status_checks"
        for r in rule["parameters"]["required_status_checks"]
    }
    assert set(candidate_results.validate(doc.get("candidate", {}))) == required
