"""Repair information belongs to an authorized ledger reader."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from harness_cli import team
from harness_core import paths
from harness_core.coordination import commands, engine
from harness_core.coordination.store import Store, actor_for_thread


@pytest.mark.parametrize("damage", ["cycle", "missing"])
def test_damage_names_the_graph_and_preserves_journal_reads(
    tmp_path: Path,
    damage: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    lead = actor_for_thread("lead")
    root = tmp_path / "workspace"
    root.mkdir()
    store = Store(paths.resolve(), root)
    commands.initialize(store, lead, name="sample")
    for name, parent in (("first", []), ("middle", ["first"]), ("last", ["middle"])):
        engine.execute(
            store,
            lead,
            dict(
                op="work",
                id=name,
                generation=1,
                request=name,
                owner=actor_for_thread(name),
                objective="inspect",
                done_when="checked",
                after=parent,
            ),
        )
    # Damage is impossible through the normal command path.
    with closing(sqlite3.connect(store.file)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "INSERT INTO requires VALUES ('first',?)",
            ("last" if damage == "cycle" else "absent",),
        )
        db.commit()

    def check_error(who: str) -> set[str]:
        monkeypatch.setenv("T3CODE_THREAD_ID", who)
        assert team.run(["--workspace", str(root), "board", "--json"]) == 3
        output = capsys.readouterr()
        assert not output.out
        error = json.loads(output.err)
        assert error["code"] == "team_graph_" + damage
        return set(error.get("task_ids", []))

    involved = {"first", "middle", "last"} if damage == "cycle" else {"first", "absent"}
    assert check_error("lead") == involved
    assert team.run(["--workspace", str(root), "changes", "--after", "0"]) == 0
    assert len(json.loads(capsys.readouterr().out)["events"]) == 4
    assert not check_error("last") - {"last"}
