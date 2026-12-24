"""Private ticket storage under synthetic user homes, with no external service."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import clock, files, paths
from harness_core.errors import HarnessError
from harness_guardd.tickets import execute
from harness_tickets.contract import Document, Problem


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "synthetic-thread-id")
    return tmp_path / "state/agent-harness/tickets"


def create(
    *, project: str = "EX", request: str | None = None, **fields: object
) -> Document:
    return {
        "action": "create",
        "key": project,
        "body": fields,
        "request_id": request or str(uuid.uuid4()),
    }


def page(project: str = "EX", **options: object) -> Document:
    return execute({"action": "list", "key": project, "local": "current", **options})


def test_list_does_not_create_storage(home: Path) -> None:
    result = page()
    assert (
        result["storage"] == "local"
        and result["issues"] == []
        and result["next"] is None
    )
    assert not home.exists()


def test_local_calendar_and_paging(home: Path) -> None:
    stamps = [
        "2026-12-14T18:29:59.999Z",
        "2026-12-14T18:30:00.000Z",
        "2026-12-15T00:00:00.000Z",
        "2026-12-15T18:29:59.999Z",
        "2026-12-15T18:30:00.000Z",
    ]
    jobs = [create(summary=f"Boundary {i}") for i in range(len(stamps))]
    with patch.object(
        clock, "read_ns", side_effect=[clock.parse_utc_stamp(s) for s in stamps]
    ):
        saved = [execute(job) for job in jobs]
    assert len(list(home.rglob("*.txt"))) == 5
    # Retrying the next day must not change the ticket's original day or ID.
    replay = execute(jobs[1])
    assert (
        replay["replayed"]
        and replay["created_at"] == stamps[1]
        and replay["path"] == saved[1]["path"]
    )
    first = page(date="2026-12-15", zone="Asia/Kolkata", page_size=2)
    assert [r["summary"] for r in first["issues"]] == ["Boundary 3", "Boundary 2"]
    tail = page(
        date="2026-12-15", zone="Asia/Kolkata", page_size=2, cursor=first["next"]
    )
    assert [r["key"] for r in tail["issues"]] == [saved[1]["issue"]["key"]] and tail[
        "next"
    ] is None
    assert [r["summary"] for r in page(date="2026-12-15", zone="UTC")["issues"]] == [
        "Boundary 4",
        "Boundary 3",
        "Boundary 2",
    ]
    assert page("XX")["issues"] == []
    with pytest.raises(Problem, match="bad_cursor"):
        page("XX", cursor=first["next"])


@pytest.mark.parametrize("size", [1, 1000])
def test_one_batch_one_text_document_and_bounded_io(home: Path, size: int) -> None:
    rows = [
        {"summary": f"Example {i}", "description": f"Step {i}"} for i in range(size)
    ]
    job = create(issues=rows)
    with patch.object(files, "atomic_write", wraps=files.atomic_write) as write:
        made = execute(job)
    assert write.call_count == 2
    assert len(list(home.rglob("*.txt"))) == 1
    assert len(made["issues"]) == len({r["key"] for r in made["issues"]}) == size
    cursor = None
    listed: list[str] = []
    while True:
        result = page(cursor=cursor, page_size=200)
        listed.extend(row["key"] for row in result["issues"])
        cursor = result["next"]
        if cursor is None:
            break
        assert len(listed) < size
    assert listed == [row["key"] for row in made["issues"]]
    detail = execute({"action": "view", "key": listed[-1], "local": "current"})
    assert detail["issue"]["details"] == rows[-1]


def test_simultaneous_replays_share_one_id(home: Path) -> None:
    job = create(summary="Shared request")
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(execute, [job] * 4))
    assert sum(not row["replayed"] for row in answers) == 1
    assert len({row["issue"]["key"] for row in answers}) == 1
    assert len(list(home.rglob("*.txt"))) == 1


def test_recover_after_interrupted_save(home: Path) -> None:
    job = create(summary="New task", description="all original details")
    write = files.atomic_write
    with patch.object(files, "atomic_write") as writer:

        def interrupt(path: Path, data: bytes, *, replace: bool = True) -> bool:
            if path.suffix == ".txt":
                raise HarnessError("file_no_space")
            return write(path, data, replace=replace)

        writer.side_effect = interrupt
        with pytest.raises(Problem, match="local_storage"):
            execute(job)
    assert not list(home.rglob("*.txt"))
    with pytest.raises(Problem, match="request_changed"):
        execute({**job, "body": {"summary": "different"}})
    saved = execute(job)
    assert Path(saved["path"]).is_file()
    assert len(page()["issues"]) == 1


def test_corrupt_text_is_never_returned_as_a_ticket(home: Path) -> None:
    saved = execute(create(summary="Original"))
    path = Path(saved["path"])
    path.write_text(path.read_text().replace("Original", "Modified"))
    with pytest.raises(Problem, match="local_storage"):
        execute({"action": "view", "key": saved["issue"]["key"], "local": "current"})
    with pytest.raises(Problem, match="local_storage"):
        page()


def test_unsafe_destination_refused(home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "other"
    outside.mkdir()
    home.parent.mkdir(parents=True, mode=0o700)
    home.symlink_to(outside, target_is_directory=True)
    with pytest.raises(Problem, match="local_storage"):
        execute(create(summary="No write"))
    assert not list(outside.iterdir())


def test_workspace_and_project_isolation(home: Path) -> None:
    config = paths.resolve().user_toml
    config.parent.mkdir(parents=True, mode=0o700)

    def switch(name: str) -> None:
        config.write_text(
            f'[tickets]\nbackend="service"\nbase_url="https://example.invalid"\nworkspace="{name}"\nagent_header="Example-Agent"\n'
        )
        config.chmod(0o600)

    job = create(summary="Kept before setup")
    saved = execute(job)
    switch("first")
    assert page()["issues"] == []
    assert page(local="offline")["issues"][0]["key"] == saved["issue"]["key"]
    first = execute({**job, "local": True})
    assert first["path"] != saved["path"]
    switch("second")
    assert page()["issues"] == []
    with pytest.raises(Problem, match="local_missing"):
        execute({"action": "view", "key": first["issue"]["key"], "local": "current"})
    switch("first")
    assert page()["issues"][0]["path"] == first["path"]


def test_local_input_is_screened_even_without_service(home: Path) -> None:
    private = paths.resolve().leak_denylist
    private.parent.mkdir(parents=True, mode=0o700)
    private.write_text("example confidential\n")
    for job in [
        create(summary="example confidential"),
        create(summary="blocked", fields={"extra": "person" + "@" + "sample.net"}),
    ]:
        with pytest.raises(Problem, match="private_data"):
            execute(job)
    for job in [
        create(description="Missing"),
        create(summary=" "),
        create(issues=[{"summary": "Valid"}, {"summary": None}]),
    ]:
        with pytest.raises(Problem, match="invalid_input"):
            execute(job)
    assert not home.exists()


def test_connection_loss_before_submission(home: Path) -> None:
    from harness_guardd import tickets
    from harness_host.accounts.proc import HttpResult

    cfg = {
        "backend": "service",
        "base_url": "https://example.invalid",
        "workspace": "demo",
        "agent_header": "Example-Agent",
    }
    with (
        patch.object(tickets, "settings", return_value=cfg),
        patch.object(tickets, "read_key") as key,
        patch.object(
            tickets, "http_request", return_value=HttpResult(None, b"", "deadline")
        ) as http,
    ):
        record = execute(create(summary="Disconnected"))
        assert (
            record["reason"] == "tickets_unreachable"
            and record["delivery"] == "not_sent"
        )
        assert http.call_count == 1 and key.call_count == 0
        assert len(list(home.rglob("*.txt"))) == 1


def test_no_local_success_on_corrupt_config(home: Path) -> None:
    config = paths.resolve().user_toml
    config.parent.mkdir(parents=True, mode=0o700)
    config.write_text('[tickets]\nbackend="disabled"\n')
    config.chmod(0o600)
    with pytest.raises(Problem, match="invalid_settings"):
        execute(create(summary="Do not override configuration"))
    assert not home.exists()


def test_calendar_skips_records_outside_the_day_before_opening(home: Path) -> None:
    from harness_core import project

    with patch.object(
        clock, "read_ns", return_value=clock.parse_utc_stamp("2026-12-14T18:29:59.999Z")
    ):
        execute(create(issues=[{"summary": f"Old {i}"} for i in range(1000)]))
    with patch.object(
        clock, "read_ns", return_value=clock.parse_utc_stamp("2026-12-14T18:30:00.000Z")
    ):
        execute(create(summary="First new task"))
    with patch.object(project, "regular", wraps=project.regular) as read:
        result = page(date="2026-12-15", zone="Asia/Kolkata")
    assert [row["summary"] for row in result["issues"]] == ["First new task"]
    assert sum(c.args[0].suffix == ".txt" for c in read.call_args_list) == 1
