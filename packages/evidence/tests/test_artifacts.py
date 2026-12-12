"""Tampering with either a grant artifact or its measurement removes support."""

from pathlib import Path

import pytest

from harness_core.errors import HarnessError

from .test_receipts import SNAP, approve, execution, recorder, report


@pytest.mark.parametrize("fault", ["byte", "missing", "key", "link", "mode"])
def test_modified_artifact(tmp_path: Path, fault: str) -> None:
    b = recorder(tmp_path)
    approve(b)
    done = b.finish(b.begin(SNAP), execution(report("passed", "passed")))
    path = b.archives.path(done.digest)
    assert b"example_0" not in path.read_bytes()
    if fault == "byte":
        path.write_bytes(path.read_bytes() + b" ")
    elif fault == "missing":
        path.unlink()
    elif fault == "key":
        b.archives.key_path.unlink()
    elif fault == "link":
        copy = tmp_path / "old"
        path.rename(copy)
        path.symlink_to(copy)
    else:
        path.chmod(0o644)
    with pytest.raises(HarnessError):
        recorder(tmp_path).latest()


def test_publication_fault_never_falls_back_to_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import files

    b = recorder(tmp_path)
    approve(b)
    b.finish(b.begin(SNAP), execution(report("passed", "passed")))
    second = b.begin(SNAP)

    def full(*_args: object, **_kwargs: object) -> bool:
        raise HarnessError("file_no_space")

    monkeypatch.setattr(files, "atomic_write", full)
    with pytest.raises(HarnessError, match="file_no_space"):
        b.finish(second, execution(report("passed", "failed")))
    assert b.latest().unfinished


def test_private_arguments_and_values_stay_out_of_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from .test_receipts import ARGV, EXPIRES

    b = recorder(tmp_path)
    var = "EXAMPLE_MODE"
    value = "volatile-application-setting"
    monkeypatch.setenv(var, value)
    b.approve(
        ARGV,
        SNAP,
        replace(report("passed"), attempts=()),
        timeout=20,
        expires=EXPIRES,
        names=(var,),
    )
    a = b.begin(SNAP)
    assert a.approval.names == (var,)
    result = b.finish(a, execution(report("passed")))
    for path in b.archives.path(result.digest).parent.glob("*"):
        if path.is_file():
            assert var.encode() not in path.read_bytes()
            assert value.encode() not in path.read_bytes()
    monkeypatch.delenv(var)
    with pytest.raises(HarnessError, match="check_env_missing"):
        b.begin(SNAP)


def test_recover_only_unreferenced_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    b = recorder(tmp_path)
    approve(b)
    first = b.finish(b.begin(SNAP), execution(report("passed", "passed")))
    second = b.begin(SNAP)
    directory = b.archives.path(first.digest).parent
    original = {p.name for p in directory.iterdir() if len(p.name) == 64}
    with monkeypatch.context() as patch:

        def lost(*a: Any, **kw: Any) -> None:
            raise HarnessError("state_lock_busy")

        patch.setattr(b.store, "append", lost)
        with pytest.raises(HarnessError):
            b.finish(second, execution(report("passed", "failed")))
    b = recorder(tmp_path)
    fresh = b.finish(b.begin(SNAP), execution(report("passed", "passed")))
    assert {p.name for p in directory.iterdir() if len(p.name) == 64} == original | {
        fresh.digest
    }
