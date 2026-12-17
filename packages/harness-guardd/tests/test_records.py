"""Private workspace protocol fixture. No live service or credential access."""

import copy
import hashlib
import json
import os
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths
from harness_guardd import records as r
from harness_guardd.mcp import FRAME_BYTES, encode
from harness_tickets.contract import Document, Problem


def uid(n: int) -> str:
    return str(uuid.UUID(int=n))


class Workspace:
    def __init__(self) -> None:
        self.workspace = uid(1)
        self.who: Document = {
            "workspace": {"id": self.workspace, "subdomain": "example"},
            "person": {"id": uid(1000)},
            "scopes": ["publish"],
            "can_call": [
                "list_sites",
                "publish",
                "get_site",
                "list_site_files",
                "read_site",
                "get_storage_file",
                "list_storage_files",
            ],
            "storage": {
                "contract": "1",
                "features": ["storage.files", "storage.ranges", "storage.lookup"],
            },
        }
        self.calls: Counter[str] = Counter()
        self.objects: list[Document] = []
        self.by_id: dict[tuple[str, str], Document] = {}
        self.batch_sizes: list[int] = []
        self.sites: dict[str, dict[str, bytes]] = {}
        self.visibility = "private"
        self.status = "active"
        self.drop = False
        self.partial = False
        self.wrong = False
        self.stuck = False
        self.reads: list[tuple[str, int, int]] = []

    def add(self, n: int = 1) -> Document:
        row: Document = {
            "id": uid(n + 2),
            "workspace_id": self.workspace,
            "version_id": uid(2),
            "name": "fixture.mp4",
            "site_id": uid(1),
            "slug": "fixture",
            "size": len(b"sample"),
            "content_type": "video/mp4",
            "provider": "host",
            "path": "fixture.mp4",
            "visibility": "private",
            "state": "live",
            "sha256": hashlib.sha256(b"sample").hexdigest(),
            "etag": "an-opaque-validator",
            "url": "https://example.org/ephemeral",
            "version_url": f"https://example.org/record/{uid(n + 2)}/v/{uid(2)}",
        }
        self.objects.append(row)
        self.by_id[row["id"], row["version_id"]] = row
        return {k: row[k] for k in ("id", "version_id")} | {"kind": "walkthrough"}

    def call(self, tool: str, **args: Any) -> Document:
        self.calls[tool] += 1
        if tool == "whoami":
            return copy.deepcopy(self.who)
        if tool == "get_storage_file":
            return {
                "file": self.by_id.get(
                    (args["id"], args["version_id"]), self.objects[0]
                )
            }
        if tool == "list_storage_files":
            if "refs" in args:
                assert set(args) == {"refs"} and 1 <= len(args["refs"]) <= 200
                self.batch_sizes.append(len(args["refs"]))
                pairs = [(p["id"], p["version_id"]) for p in args["refs"]]
                assert len(set(pairs)) == len(pairs)
                return {
                    "files": [self.by_id[k] for k in pairs if k in self.by_id],
                    "next": None,
                }
            start = int(args.get("cursor", "0"))
            page = self.objects[start : start + args["limit"]]
            end = start + len(page)
            return {
                "files": page,
                "next": str(end) if end < len(self.objects) else None,
            }
        slug = args["slug"]
        pin = {"site_id": uid(8), "version_id": uid(9), "slug": slug}
        if tool == "publish":
            assert args["visibility"] == "private" and slug not in self.sites
            self.sites[slug] = {
                file["path"]: file["content"].encode() for file in args["files"]
            }
            if self.drop:
                raise TimeoutError
            return {**pin, "visibility": "private", "draft": self.partial}
        if tool == "get_site" and slug not in self.sites:
            raise Problem("site_missing")
        assert slug in self.sites
        if tool == "get_site":
            return {
                "slug": slug,
                "visibility": self.visibility,
                "live": True,
                "versions": [{"id": pin["version_id"], "status": self.status}],
            }
        assert args["version_id"] == uid(9)
        files = self.sites[slug]
        if tool == "list_site_files":
            return {
                **pin,
                "files": [
                    {"path": key, "size": len(value)} for key, value in files.items()
                ],
                "next": None,
            }
        assert tool == "read_site"
        key = args["path"]
        source = files[key]
        start = args["offset"]
        size = min(
            args["limit"], 2111
        )  # force many responses, including split multibyte characters
        text = source[start : start + size].decode(errors="ignore")
        end = start + len(text.encode())
        self.reads.append((key, start, end))
        return {
            **pin,
            "path": key,
            "version_id": uid(7 if self.wrong else 9),
            "text": text,
            "offset": start,
            "next_offset": start
            if self.stuck
            else (end if end < len(source) else None),
            "total_bytes": len(source),
        }


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in list(os.environ):
        if name.startswith("XDG_"):
            monkeypatch.delenv(name)
    tmp_path = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "summary.txt").write_text("The approval was renewed.")
    return tmp_path


def prepared(
    home: Path, w: Workspace, *, include: bool = False, **other: Any
) -> tuple[r.Account, r.Prepared]:
    doc = {
        "project": "EX",
        "issue": "EX-42",
        "revision": "abcdef",
        "summary": "summary.txt",
        **other,
    }
    p = home / "scope.json"
    p.write_text(json.dumps(doc))
    account = r.Account.resolve(w, "example")
    return account, r.prepare(
        account, p, include_history=include, config=paths.resolve()
    )


def test_cross_device_summary_reads_only_the_requested_part(home: Path) -> None:
    w = Workspace()
    archive = "éβ 文 — record\n" * 2500
    (home / "history.txt").write_text(archive)
    (home / "proof.md").write_text("✓")
    a, b = prepared(
        home,
        w,
        include=True,
        history={"discussion": "history.txt"},
        evidence={"proof": "proof.md"},
    )
    assert not w.sites
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    assert (
        w.calls["publish"] == 1
        and r.publish(a, paths.resolve(), b, b.approval) == receipt
    )
    assert w.calls["publish"] == 1
    assert set(receipt) == {"site_id", "slug", "workspace_id", "version_id", "sha256"}
    assert "approval" not in str(receipt) and "history.txt" not in str(receipt)
    assert all(
        archive[:40] not in p.read_text()
        for p in (paths.resolve().state / "records").glob("*.json")
    )
    w.who["person"]["id"] = uid(33)
    second = r.Account.resolve(w, "example")
    w.reads.clear()
    result = r.resume(second, receipt)
    assert result["text"] == "The approval was renewed." and archive[:40] not in str(
        result
    )
    assert sum(stop - start for path, start, stop in w.reads if path == r.PAYLOAD) < 100
    assert r.resume(second, receipt, "discussion")["text"] == archive
    assert r.resume(second, receipt, "proof")["text"] == "✓"
    assert w.calls["publish"] == 1


def test_lost_publish_reconciles_exactly_once(home: Path) -> None:
    w = Workspace()
    a, b = prepared(home, w)
    w.drop = True
    with pytest.raises(TimeoutError):
        r.publish(a, paths.resolve(), b, b.approval)
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    assert w.calls["publish"] == 1 and r.resume(a, receipt)["revision"] == "abcdef"
    assert len(w.sites) == 1


@pytest.mark.parametrize(
    "change", ["version", "bytes", "visibility", "workspace", "held", "stalled"]
)
def test_unavailable_or_altered_data_refused(home: Path, change: str) -> None:
    w = Workspace()
    a, b = prepared(home, w)
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    if change == "version":
        w.wrong = True
    elif change == "visibility":
        w.visibility = "unlisted"
    elif change == "bytes":
        obj = w.sites[receipt["slug"]]
        obj[r.PAYLOAD] = b"X" + obj[r.PAYLOAD][1:]
    elif change == "held":
        w.status = "held"
    elif change == "stalled":
        w.stuck = True
    else:
        w.who["workspace"]["id"] = uid(22)
        a = r.Account.resolve(w, "example")
    with pytest.raises(Problem):
        r.resume(a, receipt)


def test_no_automatic_history_and_no_drift(home: Path) -> None:
    w = Workspace()
    (home / "note.txt").write_text("One")
    with pytest.raises(Problem, match="history_not_selected"):
        prepared(home, w, history={"meeting": "note.txt"})
    a, b = prepared(home, w)
    (home / "summary.txt").write_text("Changed")
    _, other = prepared(home, w)
    with pytest.raises(Problem, match="approval_changed"):
        r.publish(a, paths.resolve(), other, b.approval)
    with pytest.raises(Problem, match="workspace_mismatch"):
        r.Account.resolve(w, "other")
    assert not w.calls["publish"]


def test_local_source_validation_and_size(home: Path) -> None:
    w = Workspace()
    (home / "indirect.txt").symlink_to(home / "summary.txt")
    for path in ("../outside.txt", "indirect.txt", ".env", "movie.mp4"):
        with pytest.raises(Problem):
            prepared(home, w, evidence={"item": path})
    (home / "large.txt").write_bytes(b"x" * (FRAME_BYTES + 1))
    with pytest.raises(Problem, match="request_too_large"):
        prepared(home, w, evidence={"item": "large.txt"})
    config = paths.resolve()
    config.ensure_config_dir(config.config)
    config.leak_denylist.write_text("unshareable-example-code\n")
    (home / "summary.txt").write_text("A report of unshareable-example-code.")
    with pytest.raises(Problem, match="private_data"):
        prepared(home, w)
    assert not w.sites


def test_asset_metadata_is_pinned_and_urls_are_omitted(home: Path) -> None:
    w = Workspace()
    ref = w.add()
    a, b = prepared(home, w, assets={"walk": ref})
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    assert "ephemeral" not in str(w.sites) and "an-opaque-validator" not in str(w.sites)
    found = r.resume(a, receipt, "walk")
    assert (
        found["verification"] == "metadata_only"
        and found["asset"]["sha256"] == w.objects[0]["sha256"]
    )
    w.objects[0]["etag"] = "changed"
    with pytest.raises(Problem, match="asset_changed"):
        r.resume(a, receipt, "walk")
    w.objects[0]["state"] = "removed"
    with pytest.raises(Problem, match="asset_unavailable"):
        r.resume(a, receipt, "walk")


@pytest.mark.parametrize(
    "reason", ["unavailable", "missing_digest", "nonprivate", "foreign", "stale"]
)
def test_planned_storage_is_never_assumed(home: Path, reason: str) -> None:
    w = Workspace()
    ref = w.add()
    if reason == "unavailable":
        del w.who["storage"]
    elif reason == "missing_digest":
        w.objects[0]["sha256"] = None
    elif reason == "nonprivate":
        w.objects[0]["visibility"] = "public"
    elif reason == "foreign":
        w.objects[0]["workspace_id"] = uid(2026)
    else:
        w.objects[0]["version_id"] = uid(12)
    with pytest.raises(Problem):
        prepared(home, w, assets={"file": ref})
    assert not w.sites


def test_thousand_files_use_pages_and_summary_does_not_refetch(home: Path) -> None:
    w = Workspace()
    refs = {f"file{i}": w.add(i + 1) for i in range(1000)}
    a, b = prepared(home, w, assets=refs)
    assert w.calls["list_storage_files"] == 5 and not w.calls["get_storage_file"]
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    assert len(r.resume(a, receipt)["assets"]) == 1000
    assert w.calls["list_storage_files"] == 5 and not w.calls["get_storage_file"]


def test_recover_by_live_slug_then_pin_exact_version(home: Path) -> None:
    w = Workspace()
    a, b = prepared(home, w)
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    assert r.live_receipt(a, receipt["slug"]) == receipt
    w.visibility = "public"
    with pytest.raises(Problem, match="not_live"):
        r.live_receipt(a, receipt["slug"])


def test_refuse_temporary_link_and_preserve_pending_review(home: Path) -> None:
    w = Workspace()
    (home / "summary.txt").write_text("https://example.org/media?signature=temporary")
    with pytest.raises(Problem, match="private_data"):
        prepared(home, w)
    assert not w.calls["publish"]
    (home / "summary.txt").write_text("Ready for review")
    a, b = prepared(home, w)
    w.partial = True
    with pytest.raises(Problem, match="not_live"):
        r.publish(a, paths.resolve(), b, b.approval)
    w.status = "draft"
    with pytest.raises(Problem, match="not_live"):
        r.publish(a, paths.resolve(), b, b.approval)
    w.status = "active"
    assert r.publish(a, paths.resolve(), b, b.approval)["version_id"] == uid(9)
    assert w.calls["publish"] == 1


def test_hold_foreign_approval_and_never_treat_an_etag_as_a_digest(home: Path) -> None:
    w = Workspace()
    a, b = prepared(home, w)
    w.who["person"]["id"] = uid(56)
    other, different = prepared(home, w)
    assert a.principal != other.principal
    with pytest.raises(Problem, match="approval_changed"):
        r.publish(other, paths.resolve(), different, b.approval)
    assert not w.calls["publish"]
    ref = w.add()
    w.objects[0].update(sha256=None, etag="a" * 64)
    assert not a.get(ref["id"], ref["version_id"])["sha256"]
    with pytest.raises(Problem, match="digest_missing"):
        prepared(home, w, assets={"ref": ref})


def test_record_cli_uses_only_the_approved_client(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import shlex
    import sys

    from harness_cli import records

    source = home / "fixture.py"
    source.write_text("""import json,sys,os
assert sys.argv[1:]==["mcp","--workspace","example"]
assert "T3CODE_THREAD_ID" not in os.environ
for line in sys.stdin:
 msg=json.loads(line)
 if "id" not in msg:continue
 result={}
 if msg['method']=='tools/call':
  name=msg['params']['name']
  assert name=="whoami"
  result={"structuredContent":{"workspace":{"id":"00000000-0000-0000-0000-000000000001","subdomain":"example"},"person":{"id":"p"},"can_call":["list_site_files","get_site","read_site","publish"],"scopes":["publish"]}}
 print(json.dumps({"jsonrpc":"2.0","id":msg['id'],"result":result}),flush=True)
""")
    script = home / "reader"
    script.write_text(
        "#!/bin/sh\nexec "
        + shlex.join([sys.executable, "-IB", str(source)])
        + ' "$@"\n'
    )
    script.chmod(0o700)
    args = ["--tenant", "example", "--mcp-client", str(script)]
    assert records.run(["status", *args]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["private_records"] and not status["storage_files"]
    assert records.run(["files", *args]) == 3
    assert "feature_unavailable" in capsys.readouterr().err
    spec = home / "spec.json"
    spec.write_text(
        json.dumps({"project": "EX", "summary": "summary.txt", "revision": "r1"})
    )
    assert records.run(["save", *args, "--spec", str(spec)]) == 0
    assert json.loads(capsys.readouterr().out)["preview"] is True
    assert not (paths.resolve().state / "records").exists()
    from harness_core import files
    from harness_guardd import mcp, ticket_gate

    cfg = paths.resolve()
    root = home / "one"
    (root / ".git").mkdir(parents=True)
    spec = ticket_gate.policy_file(cfg, root)
    cfg.ensure_config_dir(spec.parent)
    saved = {
        "roots": [str(root)],
        "v": 1,
        "tenant": "example",
        "runtime": ticket_gate.runtime_stamp(),
        **mcp.selected(script),
    }
    from harness_guardd.ticket_reader import stamp

    files.atomic_write(spec, encode({"policy": saved, "sha256": stamp(saved)}))
    monkeypatch.setenv("T3CODE_THREAD_ID", "isolated")
    monkeypatch.chdir(root)
    assert records.run(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["private_records"]


@pytest.mark.parametrize(
    "count,expected",
    [(1, []), (2, [2]), (200, [200]), (201, [200, 1]), (1000, [200] * 5)],
)
def test_exact_batched_lookup_with_ten_thousand_unrelated_files(
    home: Path, count: int, expected: list[int]
) -> None:
    w = Workspace()
    for i in range(10000):
        w.add(i + 10000)
    refs = {f"media{i}": w.add(i) for i in range(count)}
    refs["specific-frame"] = {**refs["media0"], "start_ms": 4123, "end_ms": 4165}
    a = r.Account.resolve(w, "example")
    pins = r.references(a, refs)
    assert w.batch_sizes == expected and w.calls["get_storage_file"] == int(count == 1)
    assert (
        pins["specific-frame"]["start_ms"] == 4123
        and pins["specific-frame"]["end_ms"] == 4165
    )


def test_repeated_video_and_pdf_anchors(home: Path) -> None:
    w = Workspace()
    first = w.add(1)
    page = w.add(2)
    w.objects[1]["content_type"] = "application/pdf"
    a, b = prepared(
        home,
        w,
        assets={
            "start": {**first, "start_ms": 0},
            "correction": {**first, "start_ms": 505, "end_ms": 610},
            "support": {**page, "kind": "pdf", "page": 24},
        },
    )
    assert w.batch_sizes == [2]
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    assert r.resume(a, receipt, "correction")["asset"]["start_ms"] == 505
    with pytest.raises(Problem):
        r.references(a, {"wrong": {**first, "page": 10}})


def test_lookup_rejects_missing_stale_or_reordered_pairs_without_fallback(
    home: Path,
) -> None:
    w = Workspace()
    refs = {"a": w.add(1), "b": w.add(2)}
    w.who["storage"]["features"].remove("storage.lookup")
    with pytest.raises(Problem, match="feature_unavailable"):
        prepared(home, w, assets=refs)
    assert not w.calls["list_storage_files"] and not w.calls["get_storage_file"]
    w.who["storage"]["features"].append("storage.lookup")
    w.by_id.pop((refs["b"]["id"], refs["b"]["version_id"]))
    with pytest.raises(Problem, match="asset_unavailable"):
        prepared(home, w, assets=refs)
    w.by_id[refs["b"]["id"], refs["b"]["version_id"]] = w.objects[0]
    with pytest.raises(Problem, match="asset_changed"):
        prepared(home, w, assets=refs)
    assert not w.calls["publish"]


def test_retry_requires_explicit_absence_and_no_unknown_denial(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = Workspace()
    a, b = prepared(home, w)
    original = w.call
    refused: list[str] = []

    def transient(tool: str, **args: Any) -> Document:
        if tool == "publish" and not refused:
            refused.append(args["slug"])
            raise Problem("request_refused")
        return original(tool, **args)

    monkeypatch.setattr(w, "call", transient)
    with pytest.raises(Problem, match="request_refused"):
        r.publish(a, paths.resolve(), b, b.approval)
    with pytest.raises(Problem, match="retry_confirmation"):
        r.publish(a, paths.resolve(), b, b.approval)
    assert not w.sites
    receipt = r.publish(a, paths.resolve(), b, b.approval, retry_absent=True)
    assert receipt["slug"] == refused[0] and w.calls["publish"] == 1


def test_reconcile_lost_response_from_a_second_device(home: Path) -> None:
    w = Workspace()
    a, b = prepared(home, w)
    w.drop = True
    with pytest.raises(TimeoutError):
        r.publish(a, paths.resolve(), b, b.approval)
    second = paths.resolve(state_dir=str(home / "different-device"))
    receipt = r.publish(a, second, b, b.approval)
    assert w.calls["publish"] == 1 and receipt["slug"] in w.sites
    assert r.publish(a, paths.resolve(), b, b.approval) == receipt
    assert w.calls["publish"] == 1


@pytest.mark.parametrize("phase", ["publish", "resume"])
@pytest.mark.parametrize("change", ["expiry", "visibility"])
def test_verify_final_visibility_and_expiry(
    home: Path, monkeypatch: pytest.MonkeyPatch, phase: str, change: str
) -> None:
    w = Workspace()
    a, b = prepared(home, w)
    receipt = r.publish(a, paths.resolve(), b, b.approval) if phase == "resume" else {}
    altered = False
    real = w.call

    def race(tool: str, **args: Any) -> Document:
        nonlocal altered
        response = real(tool, **args)
        if tool == "read_site" and args["path"] == r.PAYLOAD:
            altered = True
        if altered and tool == "get_site":
            if change == "expiry":
                response["expires_at"] = "2000-01-01T00:00:00Z"
            else:
                response["visibility"] = "public"
        return response

    monkeypatch.setattr(w, "call", race)
    with pytest.raises(Problem, match="expired|private_required"):
        if phase == "resume":
            r.resume(a, receipt)
        else:
            r.publish(a, paths.resolve(), b, b.approval)
    assert altered and w.calls["publish"] == 1


@pytest.mark.parametrize("bad", ["sha256", "asset"])
def test_live_discovery_still_validates_the_whole_manifest(
    home: Path, bad: str
) -> None:
    w = Workspace()
    a, b = prepared(home, w, assets={"walk": w.add()})
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    contents = w.sites[receipt["slug"]]
    record = json.loads(contents[r.INDEX])
    if bad == "asset":
        record["assets"]["walk"]["validator"] = "invalid"
    else:
        record["sha256"] = "invalid"
    contents[r.INDEX] = encode(record)
    found = r.live_receipt(a, receipt["slug"])
    with pytest.raises(Problem):
        r.resume(a, found)


def test_private_landing_renders_the_summary_and_exact_returned_url(home: Path) -> None:
    w = Workspace()
    ref = w.add()
    summary = "Review the corrected scope. <script>bad()</script>"
    (home / "summary.txt").write_text(summary)
    (home / "notes.txt").write_text("Private discussion excerpt")
    _, b = prepared(
        home,
        w,
        include=True,
        history={"original": "notes.txt"},
        assets={"review": {**ref, "start_ms": 4123, "end_ms": 4165}},
    )
    assert "&lt;script&gt;" in b.landing and "<script>" not in b.landing
    assert "Private discussion excerpt" not in b.landing
    assert 'target="_blank"' in b.landing and 'rel="noopener noreferrer"' in b.landing
    assert (
        w.objects[0]["version_url"] in b.landing
        and w.objects[0]["url"] not in b.landing
    )
    assert "00:04.123" in b.landing and "00:04.165" in b.landing
    assert "https://" not in json.dumps(b.record)
    assert r.digest(b.landing.encode()) == b.record["view_sha256"]


@pytest.mark.parametrize(
    "target",
    [
        "https://example.org/a?signature=temp",
        "http://example.org/a",
        "https://example.org/a#other",
        "invalid",
    ],
)
def test_only_canonical_private_version_links_are_allowed(
    home: Path, target: str
) -> None:
    w = Workspace()
    ref = w.add()
    w.objects[0]["version_url"] = target
    with pytest.raises(Problem, match="invalid_response"):
        prepared(home, w, assets={"part": ref})
    assert not w.calls["publish"]


def test_external_source_checksum_never_becomes_a_provider_checksum(home: Path) -> None:
    w = Workspace()
    ref = w.add()
    expected = w.objects[0]["sha256"]
    w.objects[0]["sha256"] = None
    a, b = prepared(home, w, assets={"recording": {**ref, "source_sha256": expected}})
    assert b.record["assets"]["recording"]["sha256"] is None
    assert b.record["assets"]["recording"]["source_sha256"] == expected
    assert "Source checksum only" in b.landing
    receipt = r.publish(a, paths.resolve(), b, b.approval)
    assert (
        r.resume(a, receipt, "recording")["verification"]
        == "metadata_with_source_digest"
    )
    w.objects[0]["etag"] = "changed"
    with pytest.raises(Problem, match="asset_changed"):
        r.resume(a, receipt, "recording")
    w.objects[0]["sha256"] = "1" * 64
    with pytest.raises(Problem, match="digest_mismatch"):
        prepared(home, w, assets={"recording": {**ref, "source_sha256": expected}})
