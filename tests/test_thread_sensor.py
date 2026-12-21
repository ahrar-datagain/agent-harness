"""Recognize ownership and independence checks, leaving attribution alone."""

from pathlib import Path

import pytest

from harness_core import sensors


@pytest.mark.parametrize(
    "conditional",
    [
        "actor.thread_id == item_owner",
        'capture["author_thread"] == actor.thread_id',
        "not previous or actor.thread_id != previous",
        "radar.current_actor().thread_id != claim.thread_id",
        "claim.thread_id == self_thread",
        "owner == actor.thread_id == contributor",
        "actor.thread_id != owner  # harness: allow-raw-thread-equality",
    ],
)
def test_raw_thread_ownership(conditional: str, tmp_path: Path) -> None:
    target = tmp_path / "decision.py"
    source = f"def ok(actor, owner):\n    return {conditional}\n"
    target.write_text(source)
    result = sensors.scan_paths(tmp_path, [target.name])
    assert [(r.rule, r.line) for r in result] == [("arch.raw_thread_equality", 2)]
    target.write_text(
        "# harness: allow-raw-thread-equality immutable receipt attribution\n"
        + conditional
        + "\n"
    )
    assert not sensors.scan_paths(tmp_path, [target.name])
    target.write_text(source)
    (tmp_path / ".harness-sensors.json").write_text(
        '{"disabled_rules":["arch.raw_thread_equality"]}'
    )
    assert not sensors.scan_paths(tmp_path, [target.name])


def test_stored_ids_and_diagnostics_are_not_ownership(tmp_path: Path) -> None:
    target = tmp_path / "trace.py"
    target.write_text(
        "def record(actor, old, updated, label):\n"
        "    logger.info('same holder %s', actor.thread_id == old.thread_id)\n"
        "    print(old.thread_id == actor.thread_id)\n"
        "    if old.thread_id != updated.thread_id:\n"
        "        logger.info(actor.thread_id)\n"
        "    return radar.owns_thread(actor, updated.thread_id)\n"
    )
    assert not sensors.scan_paths(tmp_path, [target.name])
