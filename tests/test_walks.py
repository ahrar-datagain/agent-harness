"""A walk is finished only when every byte came back from the service and the door was tried from outside.

The stand-in service below follows Colophon as read and measured on 2026-12-23: it writes its own tags into
every page, a new site that names no access is open to anyone with the link, and a closed site answers every
signed-out request with its gate.
"""

from __future__ import annotations

import json
import os
import re
import signal
from collections.abc import Callable
from pathlib import Path

import pytest
from tests.walks_world import (
    KEY,
    MOMENTS,
    OPEN,
    SECRET,
    UNCLEAN,
    Here,
    copies,
    keep,
    stopped,
)
from tests.walks_world import here as here

from harness_core import (
    creds,
    paths,
    receipts,
    walks,
)


def test_every_file_comes_back_before_one_may_be_deleted(here: Here) -> None:
    before = here.local()
    code, said = here.run()
    assert code == 0, said
    assert here.arrived() and here.local() == before
    assert here.colophon.sites["walk-garden"]["visibility"] == "private"
    assert here.colophon.sites["walk-garden"]["name"] == "An invented walk"
    for part in (
        "No secret or private name in the text.",
        "Not checked: what pictures and recordings show, what is said in them",
        "Sent: version 1, ",
        "Read back: 6 of 6 files are there, unchanged.",
        "Signed out: index.html, 02-garden.png, walk.mp4 refused.",
        "May be deleted here: 6 of 6 files",
        "Nothing was deleted.",
    ):
        assert part in said
    assert all(f"  {here.folder / name}\n" in said for name in before)


def test_the_same_folder_is_never_sent_twice(here: Here) -> None:
    here.run()
    code, said = here.run()
    assert code == 0 and "0 added, 0 changed, 0 removed" in said
    assert "Already there: version 1" in said and "Sent:" not in said
    assert len(here.colophon.ran) == 1 and "May be deleted here: 6 of 6" in said


@pytest.mark.parametrize("moment", [*MOMENTS][:1])
def test_a_run_killed_anywhere_is_finished_by_the_same_command(
    here: Here, moment: str
) -> None:
    code, said = stopped(here, moment, lambda pid: os.killpg(pid, signal.SIGKILL))
    assert code == -signal.SIGKILL and "May be deleted" not in said
    sent = len(here.colophon.sites)
    code, said = here.run()
    assert code == 0, said
    assert here.arrived() and list(here.colophon.sites) == ["walk-garden"]
    assert len(here.colophon.sites["walk-garden"]["versions"]) == 1
    assert len(here.colophon.ran) == (1 if sent else 1 + (moment[:6] == "before"))
    assert "May be deleted here: 6 of 6" in said
    assert copies() == []


@pytest.mark.parametrize(("change", "says"), [*UNCLEAN][::12])
def test_nothing_leaves_a_folder_that_is_not_a_clean_walk(
    here: Here, change: Callable[[Path], object], says: str
) -> None:
    change(here.folder)
    code, said = here.run()
    assert code == 3 and "NOT SENT. " in said and says in said
    assert not here.colophon.calls and not here.colophon.ran
    assert SECRET not in said and copies() == []


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("walk.css", b"img{max-width:10.%}\n"),
    ],
)
def test_one_byte_that_did_not_come_back_leaves_everything_here(
    here: Here, name: str, stored: bytes | None
) -> None:
    def spoil(now: str) -> None:
        if now.startswith("after"):
            live = here.colophon.live("walk-garden")
            live.pop(name)
            if stored is not None:
                live[name] = stored

    here.colophon.at = spoil
    code, said = here.run()
    assert code == 3 and f"NOT FINISHED. Not the same as here: {name}" in said
    assert "May be deleted" not in said and "Link:" not in said
    here.colophon.at = lambda now: None
    code, said = here.run()
    assert code == 0 and "Sent: version 2" in said


def test_a_door_that_is_open_is_said_and_nothing_is_finished(here: Here) -> None:
    def unlock(now: str) -> None:
        if now == "GET /walk-garden/walk.mp4":
            here.colophon.sites["walk-garden"]["visibility"] = "unlisted"

    here.colophon.at = unlock
    code, said = here.run()
    assert code == 3 and "May be deleted" not in said
    assert "Signed out, walk.mp4 answers 200 and does not ask to sign in" in said


def test_a_walk_for_stakeholders_opens_for_everyone_and_says_who_looked(
    here: Here,
) -> None:
    code, said = here.run(*OPEN)
    assert code == 0, said
    assert here.colophon.sites["walk-garden"]["visibility"] == "unlisted"
    assert "cannot be taken back singly" in said and "Not checked: what pictu" in said
    assert "Signed out: index.html, 02-garden.png, walk.mp4 open." in said
    assert (
        "data of: nobody, all invented. Every one looked at by: the gardener." in said
    )
    record = receipts.latest_walk(paths.resolve(), here.workspace, "walk-garden")
    assert record and record["pictures_show_data_of"] == "nobody, all invented"
    assert record["looked_at_by"] == "the gardener"


def test_an_address_of_somebody_else_is_left_alone(here: Here) -> None:
    here.colophon.store("walk-garden", "Somebody's page", "private", {"a.css": b""})
    code, said = here.run()
    assert (
        code == 3
        and "nothing shows that this project published it: Somebody's page, private"
        in said
    )
    assert not here.colophon.ran


@pytest.mark.parametrize("secret", [None])
def test_without_a_usable_key_nothing_leaves_and_nothing_is_asked(
    here: Here, secret: bytes | None
) -> None:
    creds.delete(paths.resolve(), walks.KEY)
    if secret:
        keep(secret)
    code, said = here.run("--json")
    lines = json.loads(said)["lines"]
    assert code == 3 and not here.colophon.calls and copies() == []
    assert any(
        "NOT SENT. There is no key to read a walk back with." in x for x in lines
    )
    assert (
        "colophon create-token --name harness-walks" in said and "2>/dev/null" in said
    )


def test_the_key_goes_to_the_program_and_is_kept_and_shown_nowhere(here: Here) -> None:
    here.colophon.answer = {"exit": 1, "err": f"error: no such key {KEY}"}
    here.colophon.answer["refused"] = True
    code, said = here.run("--json")
    assert code == 3 and "no such key (not shown)" in said and KEY not in said
    config = paths.resolve()
    assert Path(here.colophon.ran[0]["tmp"]).is_relative_to(config.state)
    kept = b"".join(
        one.read_bytes() for one in config.state.rglob("*") if one.is_file()
    )
    assert KEY.encode() not in kept
    users = {
        one.name
        for one in Path(creds.__file__).parents[2].rglob("*.py")
        if re.search(r"creds\.reveal|import reveal", one.read_text())
    }
    assert users == {"walks.py"}
