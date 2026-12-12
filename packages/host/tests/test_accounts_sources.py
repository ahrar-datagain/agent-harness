"""Sources, the usage key, counts, the dry-run runner and the CLI, on fakes built here (no real accounts or tools)."""

import datetime as dt
import json
import os
import pickle
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from harness_core.files import exclusive_lock
from harness_host.accounts.__main__ import main
from harness_host.accounts.planner import OUTSIDE, InUse, plan
from harness_host.accounts.policy import (
    MAX_POLICY_BYTES,
    PolicyKeeper,
    ProviderPolicy,
    load_policy,
)
from harness_host.accounts.proc import HttpResult, ProcResult, http_request, run
from harness_host.accounts.readings import HISTORY, Reading, ReadingBook, Status
from harness_host.accounts.runner import (
    Env,
    State,
    assemble,
    check,
    collect,
    restore,
    run_dry,
)
from harness_host.accounts.sources.t3cache import parse_snapshot, read_snapshot
from harness_host.accounts.sources.usage_cache import (
    UsageKey,
    fetch_usage_doc,
    read_key,
)
from harness_host.accounts.sources.usage_command import run_usage_command
from harness_host.accounts.sources.usage_doc import (
    MAX_DOCUMENT_BYTES,
    DocProblem,
    UsageDoc,
    parse_usage_doc,
)

NOW = 1_900_000_000.0
KEY = "planted-test-key-" + "k" * 24
TOOL = "/opt/usage-tool/bin/usage-tool"


def iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.UTC).isoformat().replace("+00:00", "Z")


def email(n: str) -> str:
    return f"{n}@example.invalid"


def snapshot_json(
    who: str | None, weekly: float, *, age: float = 30, signed_in: bool = True
) -> dict[str, object]:
    auth: dict[str, object] = {
        "status": "authenticated" if signed_in else "unauthenticated",
        "type": "t",
    }
    if who is not None:
        auth["email"] = who
    window = {
        "id": "seven_day",
        "kind": "weekly",
        "label": "W",
        "windowDurationMins": 10080,
        "usedPercent": weekly,
        "resetsAt": iso(NOW + 86400),
    }
    scoped = dict(window, id="seven_day_model", usedPercent=0)
    return {
        "version": "0.0.0-test",
        "instanceId": "inst",
        "checkedAt": iso(NOW - age),
        "auth": auth,
        "usageLimits": {"checkedAt": iso(NOW - age), "windows": [window, scoped]},
    }


def entry(
    who: str,
    status: str = "ok",
    *,
    weekly: float | None = 10,
    in_use: bool = False,
    asked: bool = True,
    cause: str | None = None,
    retry: float | None = None,
) -> dict[str, object]:
    windows = [
        {
            "kind": "weekly",
            "used_pct": weekly,
            "resets_at": iso(NOW + 86400),
            "scope": None,
        }
    ]
    return {
        "account": who,
        "in_use": in_use,
        "status": status,
        "asked": asked,
        "cause": cause,
        "read_at": iso(NOW - 60),
        "retry_after_s": retry,
        "limit_reached": False,
        "windows": windows if status == "ok" and weekly is not None else [],
    }


def doc_bytes(*entries: dict[str, object]) -> bytes:
    return json.dumps(
        {
            "schema": "agent-harness/usage/1",
            "read_at": iso(NOW - 5),
            "accounts": list(entries),
        }
    ).encode()


def doc_of(*entries: dict[str, object]) -> UsageDoc:
    parsed = parse_usage_doc(doc_bytes(*entries))
    assert isinstance(parsed, UsageDoc)
    return parsed


def provider(text: str, name: str = "claude") -> ProviderPolicy:
    p = load_policy(text).provider(name)
    assert p is not None
    return p


def policy_text(
    claude: Sequence[str],
    codex: Sequence[str] = (),
    anti: Sequence[str] = (),
    *,
    claude_sources: str = 'in_use = "t3"\nusage_url = "http://127.0.0.1:9/usage"\n',
    codex_sources: str = f'in_use = "usage"\nusage_command = ["{TOOL}", "--json"]\n',
) -> str:
    out = 'schema = "agent-harness/accounts/1"\ntimezone = "UTC"\n[claude]\nmode = "switch"\n'
    if claude_sources:
        out += "[claude.sources]\n" + claude_sources
    out += "".join(
        f'[[claude.accounts]]\naccount = "{a}"\nreserve_pct = 10\n' for a in claude
    )
    if codex:
        out += '[codex]\nmode = "swap"\n' + (
            "[codex.sources]\n" + codex_sources if codex_sources else ""
        )
        out += "".join(f'[[codex.accounts]]\naccount = "{a}"\n' for a in codex)
    if anti:
        out += '[antigravity]\nmode = "report"\n' + "".join(
            f'[[antigravity.accounts]]\naccount = "{a}"\n' for a in anti
        )
    return out


def t3_home(tmp: Path, claude_in_use: str, codex_in_use: str | None = None) -> Path:
    home = tmp / "t3"
    (home / "caches").mkdir(parents=True)
    (home / "caches" / "claudeAgent.json").write_text(
        json.dumps(snapshot_json(claude_in_use, 40))
    )
    if codex_in_use:
        (home / "caches" / "codex.json").write_text(
            json.dumps(snapshot_json(codex_in_use, 10))
        )
    return home


def key_file(tmp: Path, mode: int = 0o600) -> Path:
    f = tmp / "usage-key"
    f.write_text(KEY + "\n")
    f.chmod(mode)
    return f


class FakeHttp:
    """Counts calls; answers every GET with `body`."""

    def __init__(self, body: bytes, status: int = 200, key: bool = False) -> None:
        self.body, self.status, self.key = body, status, key
        self.calls: list[tuple[str, str]] = []

    def __call__(
        self,
        host: str,
        port: int,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        deadline: float,
        **_: object,
    ) -> HttpResult:
        self.calls.append((method, path))
        assert host in ("127.0.0.1", "localhost", "::1")
        if self.key:
            assert headers["Authorization"] == "Bearer " + KEY
        return HttpResult(self.status, self.body if self.status == 200 else b"{}")


class FakeRunner:
    def __init__(self, stdout: bytes = b"", code: int = 0) -> None:
        self.stdout, self.code = stdout, code
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float,
        env: Mapping[str, str] | None = None,
    ) -> ProcResult:
        self.calls.append(tuple(argv))
        assert timeout_s > 0
        return ProcResult(self.code, self.stdout)


class FakeClock:
    """Wall time that moves only when the runner waits."""

    def __init__(self) -> None:
        self.now = NOW

    def time(self) -> float:
        return self.now

    def wait(self, stop: threading.Event, seconds: float) -> bool:
        self.now += seconds
        return stop.is_set()


def env_for(home: Path, http: FakeHttp, runner: FakeRunner | None = None) -> Env:
    clock = FakeClock()
    return Env(
        t3_home=home,
        clock=clock.time,
        wait=clock.wait,
        runner=runner or FakeRunner(),
        http=http,
    )


def _mono() -> float:
    return time.monotonic()


# ---- T3's snapshot ----


def test_t3_snapshot_and_its_shape_guard(tmp_path: Path) -> None:
    snap = parse_snapshot("claude", snapshot_json(email("a"), 40))
    assert snap.identity == email("a") and snap.signed_in and snap.problem is None
    assert [(w.kind, w.used_pct, w.scope) for w in snap.windows] == [
        ("weekly", 40, None),
        ("weekly", 0, "seven_day_model"),
    ]
    assert email("a") not in repr(snap)
    bad = parse_snapshot("claude", {"auth": "nope", "other": email("b")})
    assert (
        bad.problem == "t3_cache_shape"
        and bad.shape is not None
        and email("b") not in bad.shape
    )
    assert read_snapshot("claude", tmp_path).problem == "t3_cache_missing"


# ---- the usage document ----


def test_usage_document_parse_and_refusals() -> None:
    doc = doc_of(
        entry(email("a"), in_use=True),
        entry(email("b"), "rate_limited", retry=30),
        entry(email("c"), "no_reading", asked=False, cause="nothing_cached"),
    )
    a, b, c = doc.accounts
    assert (
        a.in_use
        and a.status is Status.OK
        and a.windows[0].kind == "weekly"
        and a.read_at == NOW - 60
    )
    assert b.status is Status.RATE_LIMITED and b.retry_after_s == 30
    assert c.asked is False and c.cause == "nothing_cached"
    assert email("a") not in repr(a)
    loose = doc_of(entry(email("d"), "auth_broken", cause=f"refused for {email('d')}"))
    assert loose.accounts[0].cause == "<redacted>"  # a cause is a code, never a value
    wrong = [
        b"not json",
        json.dumps({"schema": "other/1", "read_at": iso(NOW), "accounts": []}).encode(),
        doc_bytes(entry(email("e"), "sideways")),
        doc_bytes(
            dict(entry(email("f")), windows=[{"kind": "weekly", "used_pct": 150}])
        ),
        doc_bytes(
            dict(entry(email("g")), windows=[{"kind": "monthly", "used_pct": 1}])
        ),
    ]
    codes = [p.code for p in map(parse_usage_doc, wrong) if isinstance(p, DocProblem)]
    assert codes == ["usage_document_not_json"] + ["usage_document_shape"] * 4
    shaped = parse_usage_doc(wrong[2])
    assert (
        isinstance(shaped, DocProblem)
        and shaped.shape is not None
        and email("e") not in shaped.shape
    )
    big = parse_usage_doc(b" " * (1024 * 1024 + 1))
    assert isinstance(big, DocProblem) and big.code == "usage_document_too_large"


# ---- the usage key ----


def test_usage_key_rules(tmp_path: Path) -> None:
    good = read_key(key_file(tmp_path))
    assert isinstance(good, UsageKey)
    assert (
        KEY not in repr(good) and KEY not in str(good) and KEY not in f"{good!r} {good}"
    )
    with pytest.raises(TypeError):
        pickle.dumps(good)
    assert read_key(tmp_path / "missing") == "usage_key_missing"
    loose = tmp_path / "loose"
    loose.write_text(KEY)
    loose.chmod(0o644)
    assert read_key(loose) == "usage_key_unsafe"
    link = tmp_path / "link"
    link.symlink_to(key_file(tmp_path))
    assert read_key(link) == "usage_key_unsafe"
    assert read_key(tmp_path) == "usage_key_unsafe"


def test_the_key_goes_only_in_the_header_of_a_real_request(tmp_path: Path) -> None:
    seen: list[str] = []
    status = [200]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(f"{self.path} {self.headers.get('Authorization')}")
            body = doc_bytes(entry(email("b")))
            self.send_response(status[0])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/usage/doc?all=1"
        doc = fetch_usage_doc(
            url, str(key_file(tmp_path)), deadline=_mono() + 10, http=http_request
        )
        assert isinstance(doc, UsageDoc) and doc.accounts[0].identity == email("b")
        assert seen == [f"/usage/doc?all=1 Bearer {KEY}"]
        status[0] = 401
        rejected = fetch_usage_doc(url, str(key_file(tmp_path)), deadline=_mono() + 10)
        assert (
            isinstance(rejected, DocProblem) and rejected.code == "usage_key_rejected"
        )
        down = fetch_usage_doc("http://127.0.0.1:9/usage", None, deadline=_mono() + 5)
        assert isinstance(down, DocProblem) and down.code == "usage_source_unreachable"
    finally:
        server.shutdown()
        server.server_close()


# ---- the usage command ----


def test_a_usage_command_runs_without_a_shell_and_is_checked() -> None:
    script = "import sys; sys.stdout.write(sys.argv[1])"
    doc = run_usage_command(
        [sys.executable, "-I", "-c", script, doc_bytes(entry(email("a"))).decode()],
        deadline=_mono() + 30,
        now_monotonic=_mono,
        runner=run,
    )
    assert isinstance(doc, UsageDoc) and doc.accounts[0].identity == email("a")
    failed = run_usage_command(
        [TOOL],
        deadline=_mono() + 30,
        now_monotonic=_mono,
        runner=FakeRunner(b"", code=3),
    )
    assert isinstance(failed, DocProblem) and failed.code == "usage_command_failed"
    slow = run_usage_command(
        [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
        deadline=_mono() + 6.5,
        now_monotonic=_mono,
        runner=run,
    )
    assert isinstance(slow, DocProblem) and slow.code == "usage_command_timed_out"


# ---- assembling one provider ----


def test_assemble_statuses_and_the_in_use_cross_check() -> None:
    names = ["acct-a", "acct-b", "acct-c", "acct-d", "acct-e", "acct-f", "acct-g"]
    p = provider(policy_text(names))
    snap = parse_snapshot("claude", snapshot_json("acct-a", 40, age=10))
    doc = doc_of(
        entry("acct-b", weekly=10),
        entry("acct-c", "auth_broken", cause="usage_401"),
        entry("acct-d", "unknown_outcome", cause="refresh_outcome_unknown"),
        entry("acct-e", "rate_limited", retry=100),
        entry("acct-f", "no_reading", asked=False, cause="nothing_cached"),
    )
    readings, in_use = assemble(p, snap, doc, NOW, 660)
    by = {r.account: r for r in readings}
    assert in_use.account == "acct-a" and in_use.certain
    assert by["acct-a"].status is Status.OK and by["acct-a"].source == "t3"
    assert by["acct-b"].status is Status.OK and by["acct-b"].observed_at == NOW - 60
    assert (
        by["acct-c"].status is Status.AUTH_BROKEN
        and by["acct-d"].status is Status.UNKNOWN_OUTCOME
    )
    assert (
        by["acct-e"].status is Status.RATE_LIMITED and by["acct-e"].retry_after_s == 100
    )
    assert (
        by["acct-f"].status is Status.NO_READING and not by["acct-f"].counts_as_failure
    )
    assert by["acct-g"].cause == "unknown_to_tools"
    listed = doc_of(
        entry("acct-a"), entry("acct-b")
    )  # the tool lists T3's account as one not in use
    _, disagree = assemble(p, snap, listed, NOW, 660)
    assert not disagree.certain and disagree.cause == "t3_and_usage_disagree"
    stale = parse_snapshot("claude", snapshot_json("acct-a", 40, age=2000))
    assert assemble(p, stale, doc, NOW, 660)[1].cause == "t3_identity_stale"
    outside = parse_snapshot("claude", snapshot_json(email("someone"), 40, age=10))
    r_out, iu_out = assemble(p, outside, doc, NOW, 660)
    assert iu_out.account == OUTSIDE and all(
        email("someone") not in json.dumps(r.to_json()) for r in r_out
    )
    failed = assemble(p, snap, DocProblem("usage_source_unreachable"), NOW, 660)[0]
    assert {r.cause for r in failed if r.account != "acct-a"} == {"source_failed"}


def test_the_in_use_account_from_the_usage_document() -> None:
    p = provider(policy_text([], ["acct-x", "acct-y", "acct-z"]), "codex")
    doc = doc_of(
        entry("acct-x", in_use=True),
        entry("acct-y", "in_use_unreadable", cause="token_expired"),
        entry("acct-z", "no_reading", asked=False, cause="token_expired"),
    )
    snap = parse_snapshot("codex", snapshot_json("acct-x", 10, age=10))
    readings, in_use = assemble(p, snap, doc, NOW, 660)
    by = {r.account: r for r in readings}
    assert in_use.account == "acct-x" and in_use.certain and in_use.source == "usage"
    assert by["acct-x"].source == "usage" and by["acct-x"].status is Status.OK
    assert (
        by["acct-y"].status is Status.NO_READING and not by["acct-y"].counts_as_failure
    )
    other = parse_snapshot("codex", snapshot_json("acct-y", 10, age=10))
    assert not assemble(p, other, doc, NOW, 660)[1].certain
    idle = doc_of(
        entry("acct-x", "in_use_unreadable", in_use=True, cause="token_expired")
    )
    assert {r.account: r.status for r in assemble(p, snap, idle, NOW, 660)[0]}[
        "acct-x"
    ] is Status.IN_USE_UNREADABLE


def test_no_source_configured_is_loud(tmp_path: Path) -> None:
    f = tmp_path / "accounts.toml"
    f.write_text(policy_text(["acct-a", "acct-b"], claude_sources=""))
    log = tmp_path / "log.jsonl"
    http = FakeHttp(b"")
    assert run_dry(f, log, env_for(tmp_path, http), max_checks=1) == 0
    rec = json.loads(log.read_bytes())
    assert {r["cause"] for r in rec["readings"]} == {"no_source_configured"}
    assert any(a["cause"] == "no_source_configured" for a in rec["alerts_new"])
    assert rec["decisions"][0]["action"] == "alert" and http.calls == []


# ---- counts, at 1 account and at 12 ----


def test_counts_at_1_and_12_accounts(tmp_path: Path) -> None:
    one = load_policy(policy_text(["acct-a"]))
    (tmp_path / "1").mkdir()
    http1, run1 = FakeHttp(doc_bytes()), FakeRunner()
    env1 = env_for(t3_home(tmp_path / "1", "acct-a"), http1, run1)
    c1 = collect(one, env1, NOW, _mono() + 60)
    assert len(c1.readings) == 1 and env1.calls == {
        "t3_snapshot_read": 1,
        "usage_url": 1,
    }
    assert http1.calls == [("GET", "/usage")] and run1.calls == []

    claude = [f"acct-a{i}" for i in range(6)]
    codex = [f"acct-c{i}" for i in range(3)]
    anti = [f"acct-g{i}" for i in range(3)]
    twelve = load_policy(policy_text(claude, codex, anti))
    http12 = FakeHttp(
        doc_bytes(*(entry(a, weekly=10 * i) for i, a in enumerate(claude[1:])))
    )
    run12 = FakeRunner(
        doc_bytes(*(entry(c, in_use=(i == 0)) for i, c in enumerate(codex)))
    )
    (tmp_path / "12").mkdir()
    env12 = env_for(t3_home(tmp_path / "12", claude[0], codex[0]), http12, run12)
    c12 = collect(twelve, env12, NOW, _mono() + 60)
    assert len(c12.readings) == 12  # one reading per account per check
    assert env12.calls == {"t3_snapshot_read": 2, "usage_url": 1, "usage_command": 1}
    assert http12.calls == [("GET", "/usage")]  # one document for all six accounts
    assert run12.calls == [(TOOL, "--json")]


# ---- the runner ----


def test_run_once_logs_one_line_and_never_the_key(tmp_path: Path) -> None:
    sources = f'in_use = "t3"\nusage_url = "http://127.0.0.1:9/usage"\nusage_key_file = "{key_file(tmp_path)}"\n'
    policy = tmp_path / "accounts.toml"
    policy.write_text(policy_text(["acct-a", "acct-b"], claude_sources=sources))
    log = tmp_path / "state" / "dry-run.jsonl"
    env = env_for(
        t3_home(tmp_path, "acct-a"), FakeHttp(doc_bytes(entry("acct-b")), key=True)
    )
    assert run_dry(policy, log, env, max_checks=1) == 0
    raw = log.read_bytes()
    assert raw.count(b"\n") == 1 and KEY.encode() not in raw
    rec = json.loads(raw)
    assert rec["dry_run"] is True and rec["outside_calls_by_runner"] == 0
    assert {r["account"]: r["status"] for r in rec["readings"]} == {
        "acct-a": "ok",
        "acct-b": "ok",
    }
    assert (
        rec["decisions"][0]["action"] == "stay" and rec["next_wake_epoch"] == NOW + 300
    )
    assert (
        oct(log.stat().st_mode & 0o777) == "0o600"
        and oct(log.parent.stat().st_mode & 0o777) == "0o700"
    )
    (tmp_path / "r").mkdir()
    rejected = env_for(t3_home(tmp_path / "r", "acct-a"), FakeHttp(b"", status=401))
    assert run_dry(policy, log, rejected, max_checks=1) == 0
    second = json.loads(log.read_bytes().splitlines()[-1])
    assert any(a["cause"] == "usage_key_rejected" for a in second["alerts_new"])
    assert KEY.encode() not in log.read_bytes()


def test_restart_reads_the_state_back_and_one_runner_per_log(tmp_path: Path) -> None:
    policy = tmp_path / "accounts.toml"
    policy.write_text(policy_text(["acct-a", "acct-b"]))
    log = tmp_path / "dry-run.jsonl"
    env = env_for(
        t3_home(tmp_path, "acct-a"),
        FakeHttp(doc_bytes(entry("acct-b", "auth_broken", cause="dead"))),
    )
    run_dry(policy, log, env, max_checks=2)
    state = restore(log)
    assert state.checks == 2 and len(state.book.series("claude", "acct-a")) == 2
    assert any(k.endswith("/auth_broken") for k in state.alerts_active)
    run_dry(policy, log, env, max_checks=1)
    third = json.loads(log.read_bytes().splitlines()[-1])
    assert (
        third["check"] == 3 and third["alerts_new"] == []
    )  # deduplicated across a restart
    with exclusive_lock(log.with_name(log.name + ".lock")):
        assert run_dry(policy, log, env, max_checks=1) == 75


def test_cli_refuses_anything_but_a_dry_run_and_checks_policies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f = tmp_path / "accounts.toml"
    f.write_text(policy_text(["acct-a"]))
    assert main(["run", "--policy", str(f), "--log", str(tmp_path / "l")]) == 64
    assert not (tmp_path / "l").exists()
    assert main(["plan", "--check", str(f)]) == 0
    f.write_text(policy_text(["acct-a", "acct-a"]))
    assert main(["plan", "--check", str(f)]) == 1
    assert "account_duplicate" in capsys.readouterr().out


def test_a_subprocess_is_killed_whole_at_its_limit(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild-alive"
    result = run(["sh", "-c", f"sleep 5 & echo $! > {marker}; wait"], timeout_s=0.5)
    assert result.timed_out
    pid = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        threading.Event().wait(0.02)
    else:
        raise AssertionError("the grandchild outlived the limit")


def test_malformed_documents_never_log_private_object_keys(tmp_path: Path) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"]))
    home = t3_home(tmp_path, "acct-a")
    planted = [email("private"), "sk" + "-ant-api03-" + "Az7x" * 12, "opaqueIdentifier"]
    data = {"accounts": {k: {"used_pct": 12} for k in planted}}
    (home / "caches" / "claudeAgent.json").write_text(json.dumps(data))
    http = FakeHttp(json.dumps(dict(data, schema="agent-harness/usage/1")).encode())
    log = tmp_path / "accounts.jsonl"
    assert run_dry(policy, log, env_for(home, http), max_checks=1) == 0
    raw = log.read_text()
    note = json.loads(raw)["notes"]["claude"]
    for shape in (note["t3"]["shape"], note["usage_shape"]):
        assert "accounts" in shape
        assert all(secret not in shape for secret in planted)
    assert all(secret not in raw for secret in planted)


def test_policy_diagnostics_never_echo_unknown_key_names(tmp_path: Path) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"]))
    keeper = PolicyKeeper(policy)
    env = env_for(tmp_path, FakeHttp(doc_bytes()))
    _, state, _ = check(keeper, env, State())
    private = email("unconfigured")
    policy.write_text(policy_text(["acct-a"]) + f'"{private}" = 1\n')
    record, _, _ = check(keeper, env, state)
    assert "unknown_key" in json.dumps(record)
    assert private not in json.dumps(record)


def test_invalid_alert_stays_active_until_repaired(tmp_path: Path) -> None:
    policy = tmp_path / "policy"
    valid = policy_text(["acct-a"])
    policy.write_text(valid)
    keeper = PolicyKeeper(policy)
    env = env_for(t3_home(tmp_path, "acct-a"), FakeHttp(doc_bytes()))
    _, state, _ = check(keeper, env, State())
    saved = keeper.policy
    policy.write_text("invalid")
    first, state, _ = check(keeper, env, state)
    (key,) = state.alerts_active
    assert key.startswith("policy//policy_invalid:") and first["alerts_new"]
    again, state, _ = check(keeper, env, state)
    assert keeper.policy is saved
    assert again["alerts_active"] == first["alerts_active"]
    assert again["alerts_new"] == again["alerts_cleared"] == []
    assert "toml_syntax" in json.dumps(again["policy"])
    policy.write_text("still invalid")
    edited, state, _ = check(keeper, env, state)
    assert edited["alerts_cleared"] == [key] and edited["alerts_new"]
    policy.unlink()
    missing, state, _ = check(keeper, env, state)
    assert (
        list(state.alerts_active) == ["policy//policy_missing"]
        and missing["alerts_cleared"]
    )
    policy.write_text("still invalid")
    _, state, _ = check(keeper, env, state)
    (last,) = state.alerts_active
    assert last.startswith("policy//policy_invalid:")
    policy.write_text(valid)
    repaired, state, _ = check(keeper, env, state)
    assert repaired["alerts_cleared"] == [last] and not state.alerts_active


def test_future_snapshot_ages_never_go_negative(tmp_path: Path) -> None:
    home = t3_home(tmp_path, "acct-a")
    (home / "caches" / "claudeAgent.json").write_text(
        json.dumps(snapshot_json("acct-a", 40, age=-300))
    )
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"]))
    log = tmp_path / "accounts.jsonl"
    assert run_dry(policy, log, env_for(home, FakeHttp(doc_bytes())), max_checks=1) == 0
    row = json.loads(log.read_bytes())
    assert row["views"][0]["age_s"] == 0
    assert row["notes"]["claude"]["t3"]["usage_age_s"] == 0
    assert row["notes"]["claude"]["t3"]["clock_skew"] is True


def test_restore_ignores_a_torn_final_line_and_restarts(tmp_path: Path) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"]))
    log = tmp_path / "accounts.jsonl"
    env = env_for(t3_home(tmp_path, "acct-a"), FakeHttp(doc_bytes()))
    assert run_dry(policy, log, env, max_checks=1) == 0
    with log.open("ab") as stream:
        stream.write(b'{"schema":')
    assert restore(log).checks == 1
    assert run_dry(policy, log, env, max_checks=1) == 0
    assert restore(log).checks == 2


def test_check_budget_exhaustion_skips_sources_and_is_logged(tmp_path: Path) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"]))
    env = env_for(tmp_path, FakeHttp(doc_bytes()))
    ticks = iter((0.0, env.budget_s + 1, env.budget_s + 2))
    env.monotonic = lambda: next(ticks)
    record, state, _ = check(PolicyKeeper(policy), env, State())
    reading = state.book.latest("claude", "acct-a")
    assert record["budget_exceeded"] is True and not env.calls
    assert reading is not None and not reading.asked and reading.cause == "check_budget"


def test_command_output_is_bounded_and_oversize_is_explicit() -> None:
    def command(n: int) -> list[str]:
        return [
            sys.executable,
            "-I",
            "-c",
            f"import sys; sys.stdout.buffer.write(b'x' * {n})",
        ]

    exact = run(command(MAX_DOCUMENT_BYTES), timeout_s=10)
    assert exact.returncode == 0 and len(exact.stdout) == MAX_DOCUMENT_BYTES
    large = run(command(5_000_000), timeout_s=10)
    assert len(large.stdout) == 0
    assert large.error == "oversize" and not large.timed_out
    doc = run_usage_command(
        command(MAX_DOCUMENT_BYTES + 1), deadline=_mono() + 20, now_monotonic=_mono
    )
    assert isinstance(doc, DocProblem) and doc.code == "usage_document_too_large"


def test_timeout_never_drains_an_inherited_pipe_without_a_deadline() -> None:
    from unittest.mock import patch

    original = subprocess.Popen[bytes].communicate

    def bounded(
        child: subprocess.Popen[bytes], *, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        if timeout is None:
            child.wait(timeout=2)
            if child.stdout is not None:
                child.stdout.close()
            pytest.fail("unbounded drain after killing the process group")
        return original(child, timeout=timeout)

    with patch.object(subprocess.Popen, "communicate", bounded):
        assert run(
            [sys.executable, "-c", "import time; time.sleep(3)"], timeout_s=0.1
        ).timed_out


def test_cli_policy_read_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "policy"
    path.write_bytes(b" " * (MAX_POLICY_BYTES + 1))

    def unbounded(_: Path) -> bytes:
        pytest.fail("unbounded read of the policy")

    monkeypatch.setattr(Path, "read_bytes", unbounded)
    assert main(["plan", "--check", str(path)]) == 1
    assert "policy_too_large" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["fifo", "symlink", "hardlink"])
@pytest.mark.parametrize("reader", ["policy", "key", "snapshot", "check", "log"])
def test_inputs_refuse_non_regular_or_linked_files(
    tmp_path: Path, kind: str, reader: str
) -> None:
    data = {
        "policy": policy_text(["acct-a"]),
        "key": KEY,
        "snapshot": json.dumps(snapshot_json("acct-a", 5)),
    }
    source = tmp_path / "ordinary"
    source.write_text(data.get(reader, data["policy"]))
    source.chmod(0o600)
    (tmp_path / "caches").mkdir()
    path = tmp_path / "caches" / "claudeAgent.json"
    if kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "symlink":
        path.symlink_to(source)
    else:
        path.hardlink_to(source)

    def blocked(*_: object) -> None:
        pytest.fail("blocked on FIFO")

    previous = signal.signal(signal.SIGALRM, blocked)
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        if reader == "policy":
            assert PolicyKeeper(path).reload().policy is None
        elif reader == "key":
            assert read_key(path) == "usage_key_unsafe"
        elif reader == "snapshot":
            assert read_snapshot("claude", tmp_path).problem is not None
        elif reader == "log":
            valid = tmp_path / "policy"
            valid.write_text(policy_text(["acct-a"]))
            assert main(["plan", "--policy", str(valid), "--log", str(path)]) == 2
        else:
            assert main(["plan", "--check", str(path)]) == 2
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("target", ["directory", "log", "lock"])
def test_runner_secures_existing_modes(tmp_path: Path, target: str) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"]))
    directory = tmp_path / "state"
    directory.mkdir()
    log = directory / "log"
    lock = directory / "log.lock"
    log.touch()
    lock.touch()
    path = {"directory": directory, "log": log, "lock": lock}[target]
    path.chmod(0o755 if target == "directory" else 0o644)
    assert (
        run_dry(policy, log, env_for(tmp_path, FakeHttp(doc_bytes())), max_checks=1)
        == 0
    )
    assert path.stat().st_mode & 0o777 == (0o700 if target == "directory" else 0o600)


@pytest.mark.parametrize("target", ["directory", "log", "lock"])
def test_runner_refuses_linked_log_targets(tmp_path: Path, target: str) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"]))
    directory = tmp_path / "state"
    other = tmp_path / "other"
    if target == "directory":
        other.mkdir()
        directory.symlink_to(other)
    else:
        directory.mkdir()
        other.write_text("unchanged")
        (directory / ("log" if target == "log" else "log.lock")).hardlink_to(other)
    assert (
        run_dry(
            policy,
            directory / "log",
            env_for(tmp_path, FakeHttp(doc_bytes())),
            max_checks=1,
        )
        == 2
    )
    if target == "directory":
        assert not list(other.iterdir())
    else:
        assert other.read_text() == "unchanged"


def test_free_form_source_metadata_cannot_carry_secrets(tmp_path: Path) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a", "acct-b"]))
    home = t3_home(tmp_path, "acct-a")
    token = "sk" + "-ant-api03-" + "Az7x" * 12
    data = dict(snapshot_json("acct-a", 5), version=token)
    (home / "caches" / "claudeAgent.json").write_text(json.dumps(data))
    scope = email("unconfigured")
    http = FakeHttp(
        doc_bytes(
            dict(
                entry("acct-b"),
                windows=[{"kind": "weekly", "used_pct": 10, "scope": scope}],
            )
        )
    )
    record, state, _ = check(PolicyKeeper(policy), env_for(home, http), State())
    assert token not in json.dumps(record) and scope not in json.dumps(record)
    reading = state.book.latest("claude", "acct-b")
    assert reading is not None and reading.windows[0].scope is not None


def test_thousand_account_check_uses_one_batch_and_restores_large_records(
    tmp_path: Path,
) -> None:
    labels = [f"acct-{i}" for i in range(1000)]
    policy = tmp_path / "policy"
    policy.write_text(policy_text(labels))
    http = FakeHttp(doc_bytes(*(entry(label) for label in labels[1:])))
    env = env_for(t3_home(tmp_path, labels[0]), http)
    log = tmp_path / "accounts.jsonl"
    assert run_dry(policy, log, env, max_checks=2) == 0
    assert http.calls == [("GET", "/usage")] * 2
    assert env.calls == {"t3_snapshot_read": 1, "usage_url": 1}
    state = restore(log)
    assert state.checks == 2 and len(state.book.history) == len(labels)
    assert len(state.book.series("claude", labels[-1])) == 2


@pytest.mark.parametrize("hours", ["0", "-1", "inf", "nan"])
def test_invalid_projection_hours_fail_before_collection(
    tmp_path: Path, hours: str
) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"], claude_sources=""))
    assert main(["plan", "--policy", str(policy), "--hours", hours]) == 64


def test_log_pages_preserve_split_records_and_ignore_partial_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_host.accounts import runner

    log = tmp_path / "log"
    records = [{"schema": runner.LOG_SCHEMA, "check": i} for i in range(20)]
    data = b"".join(json.dumps(row).encode() + b"\n" for row in records)
    log.write_bytes(data + b'{"partial":' + b"x" * 256)
    for size in (1, 13, len(data) // 2, len(data), len(data) + 1):
        monkeypatch.setattr(runner, "TAIL_BYTES", size)
        assert runner.log_records(log) == records[-HISTORY:]


def test_rejected_directory_does_not_leak_a_descriptor(tmp_path: Path) -> None:
    import errno
    from contextlib import suppress
    from unittest.mock import patch

    # Exercise a real directory descriptor. Constructing a buffered reader
    # on it fails before the reader takes responsibility for closing it.
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        with patch.object(os, "open", return_value=fd):
            assert read_key(tmp_path) == "usage_key_unsafe"
        with pytest.raises(OSError) as exc:
            os.fstat(fd)
        assert exc.value.errno == errno.EBADF
    finally:
        with suppress(OSError):
            os.close(fd)


def metadata_samples() -> dict[str, str]:
    import base64
    import hmac

    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = encode(json.dumps({"sub": "acct-a"}).encode())
    data = f"{header}.{body}"
    signature = hmac.digest(b"fixture" * 5, data.encode(), "sha256")
    return {
        "jwt": f"{data}.{encode(signature)}",
        "bearer": "Bearer " + "abc123" * 5,
        "message": "upstream returned " + "Bearer " + "xy7" * 8,
        "basic": "Basic " + base64.b64encode(b"acct-a:fixture").decode(),
        "hex": "a9b0" * 10,
        "opaque": base64.b64encode(bytes(range(32))).decode(),
        "client": "client-example-enterprise-tier",
        "domain": "internal.example.invalid",
        "name": "example_user",
        "organization": "org_" + "01j" * 6,
    }


@pytest.mark.parametrize("source", ["snapshot", "usage"])
@pytest.mark.parametrize("sample", metadata_samples())
def test_log_rejects_unknown_metadata(tmp_path: Path, source: str, sample: str) -> None:
    value = metadata_samples()[sample]
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a", "acct-b"]))
    home = t3_home(tmp_path, "acct-a")
    item = entry("acct-b")
    if source == "snapshot":
        data = dict(
            snapshot_json("acct-a", 5),
            version=value,
            usageLimits={
                "checkedAt": iso(NOW),
                "windows": [{"id": value, "usedPercent": 90}],
            },
        )
        (home / "caches" / "claudeAgent.json").write_text(json.dumps(data))
    else:
        item.update(
            cause=value, windows=[{"kind": "weekly", "scope": value, "used_pct": 90}]
        )
    log = tmp_path / "accounts.jsonl"
    assert (
        run_dry(policy, log, env_for(home, FakeHttp(doc_bytes(item))), max_checks=1)
        == 0
    )
    line = log.read_text()
    assert value not in line
    record = json.loads(line)
    target = "acct-a" if source == "snapshot" else "acct-b"
    row = next(r for r in record["readings"] if r["account"] == target)
    assert row["windows"][0]["scope"] == "<redacted>"
    if source == "snapshot":
        assert record["notes"]["claude"]["t3"]["version"] == "<redacted>"
    else:
        assert row["cause"] == "<redacted>"


def test_metadata_is_field_specific_and_version_is_strict() -> None:
    for version in ("0.0.0", "1.20.300"):
        assert (
            parse_snapshot(
                "claude", dict(snapshot_json(None, 0), version=version)
            ).version
            == version
        )
    for invalid in (
        "1.2",
        "1.2.3\n",
        "1.02.3",
        "１.2.3",
        "1.2.3-dev",
        "usage_401",
        "1.2." + "9" * 40,
    ):
        assert (
            parse_snapshot(
                "claude", dict(snapshot_json(None, 0), version=invalid)
            ).version
            == "<redacted>"
        )
    for code in ("seven_day_model", "1.2.3", "other_failure"):
        assert doc_of(entry("acct-a", cause=code)).accounts[0].cause == "<redacted>"
    for scope in ("usage_401", "1.2.3", ""):
        item = dict(
            entry("acct-b"),
            windows=[{"kind": "weekly", "scope": scope, "used_pct": 20}],
        )
        assert doc_of(item).accounts[0].windows[0].scope == "<redacted>"


def test_restored_last_ok_cannot_republish_old_metadata() -> None:
    from harness_host.accounts.runner import state_from_records

    raw = {
        "provider": "claude",
        "account": "acct-b",
        "source": "usage",
        "status": "ok",
        "observed_at": NOW,
        "cause": "example_user",
        "windows": [
            {"kind": "weekly", "used_pct": 10, "scope": "internal.example.invalid"}
        ],
    }
    restored = state_from_records([{"last_ok": [raw]}])
    reading = restored.book.last_ok_of("claude", "acct-b")
    assert reading is not None
    assert reading.cause == reading.windows[0].scope == "<redacted>"


def test_log_retries_short_writes_under_the_runner_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "log"
    log.write_bytes(b'{"partial":')
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"], claude_sources=""))
    write = os.write

    def short(fd: int, data: bytes) -> int:
        return write(fd, data[:7])

    monkeypatch.setattr(os, "write", short)
    assert (
        run_dry(policy, log, env_for(tmp_path, FakeHttp(doc_bytes())), max_checks=2)
        == 0
    )
    torn, first, second = log.read_bytes().splitlines()
    assert torn == b'{"partial":'
    assert [json.loads(row)["check"] for row in (first, second)] == [1, 2]
    assert restore(log).checks == 2


def test_log_rejects_zero_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"], claude_sources=""))
    log = tmp_path / "log"

    def stalled(fd: int, data: bytes) -> int:
        return 0

    monkeypatch.setattr(os, "write", stalled)
    assert (
        run_dry(policy, log, env_for(tmp_path, FakeHttp(doc_bytes())), max_checks=1)
        == 2
    )
    assert log.read_bytes() == b""


def test_recovery_budget_reports_and_refuses_partial_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_host.accounts import runner

    monkeypatch.setattr(runner, "MAX_HISTORY_BYTES", 100)
    policy = tmp_path / "policy"
    policy.write_text(policy_text(["acct-a"], claude_sources=""))
    log = tmp_path / "log"
    log.write_bytes(b"x" * 80)
    assert runner.log_records(log) == []
    assert "accounts_history_near_limit bytes_read=80" in capsys.readouterr().err
    log.write_bytes(b"x" * 101)
    assert main(["plan", "--policy", str(policy), "--log", str(log)]) == 2
    assert "accounts_history_too_large" in capsys.readouterr().err
    assert (
        run_dry(policy, log, env_for(tmp_path, FakeHttp(doc_bytes())), max_checks=1)
        == 2
    )
    assert "accounts_history_too_large" in capsys.readouterr().err
    assert log.read_bytes() == b"x" * 101


@pytest.mark.parametrize("line", [b'{"schema":"other"}\n', b"x", b"x\n"])
def test_log_recovery_has_a_total_byte_budget(
    line: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_host.accounts import runner

    log = tmp_path / "log"
    payload = line * 31 + b"\n"
    monkeypatch.setattr(runner, "TAIL_BYTES", 13)
    monkeypatch.setattr(runner, "MAX_HISTORY_BYTES", len(payload))
    log.write_bytes(payload)
    assert runner.log_records(log) == []
    log.write_bytes(b"x" + payload)
    with pytest.raises(OSError, match="history"):
        runner.log_records(log)
    log.write_bytes(b"x" * (len(payload) + 1))
    with pytest.raises(OSError, match="history"):
        runner.log_records(log)
    # Once enough good checks have been read, the older file size does not matter.
    valid = (json.dumps({"schema": runner.LOG_SCHEMA}) + "\n").encode() * HISTORY
    monkeypatch.setattr(runner, "MAX_HISTORY_BYTES", len(valid) + 1)
    log.write_bytes(payload * 64 + valid)
    assert len(runner.log_records(log)) == HISTORY


# Keep this inventory independent of the production allowlist. It includes
# codes understood by the planner even when the runner only emits them as detail.
_SOURCE_PROBLEMS = (
    "usage_source_unreachable",
    "usage_key_missing",
    "usage_key_unsafe",
    "usage_key_rejected",
    "usage_command_failed",
    "usage_command_timed_out",
    "usage_document_shape",
    "usage_document_not_json",
    "usage_document_too_large",
)


@pytest.mark.parametrize(
    "cause",
    [
        "no_source",
        "no_source_configured",
        "source_failed",
        "check_budget",
        "in_use_uncertain",
        "unknown_to_tools",
        "t3_cache_missing",
        "t3_cache_shape",
        "t3_no_windows",
        "t3_usage_stale",
        "no_in_use_reading",
        *_SOURCE_PROBLEMS,
    ],
)
def test_reading_causes_survive_restart(cause: str) -> None:
    unreadable = cause in {"t3_no_windows", "t3_usage_stale", "no_in_use_reading"}
    status = Status.IN_USE_UNREADABLE if unreadable else Status.NO_READING
    original = Reading("claude", "acct-a", status, NOW, "runner", cause=cause)
    restored = Reading.from_json(json.loads(json.dumps(original.to_json())))
    assert restored is not None and restored == original
    assert not restored.counts_as_failure
    if cause in {"no_source", "unknown_to_tools"}:
        policy = load_policy(policy_text(["acct-a"]))
        result = plan(
            policy,
            ReadingBook().add([restored]),
            {"claude": InUse(None, True, "test")},
            NOW,
        )
        assert any(a.account == "acct-a" and a.cause == cause for a in result.alerts)
        if cause == "unknown_to_tools":
            assert result.views[0].skip == cause


@pytest.mark.parametrize("problem", [*_SOURCE_PROBLEMS, "usage_source_http_503"])
def test_document_problems_remain_detail_on_restart(problem: str) -> None:
    p = provider(policy_text(["acct-a"], ["acct-b"]), "codex")
    readings, iu = assemble(p, None, DocProblem(problem), NOW, 660)
    assert iu.cause == problem and not iu.certain
    restored = Reading.from_json(readings[0].to_json())
    assert restored is not None
    assert restored.cause == "source_failed" and restored.detail == problem
    assert not restored.counts_as_failure
