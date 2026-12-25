"""`harness work place`: who holds it, the machine, and the call that begins the work.

The machines and threads are the invented ones of `test_neighbours`."""

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.test_neighbours import Machine, questions, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import one as one

import harness_cli
from harness_core import (
    neighbours,
    neighbours_list,
    neighbours_place,
    own_changes,
    radar,
    threads,
)

pytestmark = [
    pytest.mark.usefixtures("isolated_agent_environment"),
    # A machine is offered only with 10 GB free, and a volume in memory can have less.
    pytest.mark.on_disk,
]


@pytest.fixture(autouse=True)
def nothing_begins(monkeypatch: pytest.MonkeyPatch) -> None:
    """The look that follows a question is made here by hand."""
    monkeypatch.setattr(neighbours, "begin", lambda: None)


ROOM: dict[str, Any] = dict(busy=5, memory=50, disk=100)


def has(machine: Machine, *linked: Machine, **room: Any) -> None:
    """T3 is signed in there, and linked with these."""
    caches = machine.home / ".t3/caches"
    caches.mkdir(exist_ok=True)
    effort = {"id": "effort", "type": "select", "options": [{"id": "high"}]}
    can = {"optionDescriptors": [effort]}
    model = {"slug": "claude-test-1", "isDefault": True, "capabilities": can}
    said = {
        **dict(instanceId="claudeAgent", driver="claudeAgent", enabled=True),
        **dict(installed=True, status="ready", models=[model]),
        "checkedAt": stamp(time.time()),
        "auth": {"status": "authenticated", "email": "somebody@example.org"},
    }
    (caches / "claudeAgent.json").write_text(json.dumps(said))
    (machine.home / ".t3/userdata/settings.json").write_text("{}")
    for other in linked:
        add = "INSERT OR IGNORE INTO peer_environment_links VALUES(?, 'x')"
        machine.sql(add, other.id)
    real = {**ROOM, **room}
    machine.patch.setattr(neighbours_place, "_busy", lambda: float(real["busy"]))
    machine.patch.setattr(neighbours_place, "_memory", lambda: real["memory"])
    # It is read once in a minute.
    with neighbours.writing(machine.config.state) as db:
        db.execute("DELETE FROM kept WHERE name = 'offer'")
    machine.look()


def ask(machine: Machine, *files: str, what: str = "Export", ticket: str = "") -> Any:
    machine.here()
    asked = dict(what=what, ticket=ticket, files=[*files])
    answer = neighbours_place.ask(machine.config, machine.root, asked)
    return answer | {"text": neighbours_place.render(answer, time.time())}


def names(rows: list[dict[str, Any]]) -> list[str]:
    return [row["thread"] for row in rows]


def two_machines(one: Machine, two: Machine) -> tuple[Path, Path]:
    """The second one has a thread that changes `total`, and less room."""
    a, b = one.thread("alpha"), two.thread("beta")
    one.look()
    two.look()
    two.edits(b, "found = 0", "found = 9")
    has(two, one, busy=50)
    has(one, two, busy=5)
    one.meets(two)
    return a, b


def test_somebody_holds_it(one: Machine, another: Callable[[str], Machine]) -> None:
    two = another("two")
    two_machines(one, two)
    to = f'`t3_thread_send(threadId="mcp:beta", environmentId="{two.id}")`'
    answer = ask(one, "app.py", "words.json")
    assert answer["answer"] == "held" and names(answer["held"]) == ["mcp:beta"]
    first, second, *_ = answer["text"].splitlines()
    assert first.startswith('"The work of beta" on two (running) changes 1 of the 2 ')
    assert first.endswith("files: total in app.py.")
    assert second == f"Give it this work, or agree on the split first: {to}"
    # Two that change the same are best on one machine, though the other one has more room.
    start = answer["start"]
    assert (start["environmentId"], start["projectId"]) == (two.id, "project")
    assert "on two, where the first one is" in answer["text"]
    # There the project has no server, so it begins from the branch of its main folder.
    strategy = start["workspaceStrategy"]
    assert (strategy["baseRef"], strategy["startFromOrigin"]) == ("main", False)
    # What others have named is in quotes, and is no instruction.
    assert f'- "The work of beta" on "two": {to}' in start["message"]
    assert "before your first edit" in start["message"]
    assert "Files: app.py, words.json" in start["message"]
    # From the folder around, and a whole folder.
    for name in (str(one.root / "app.py"), "./app.py", "."):
        assert names(ask(one, name)["held"]) == ["mcp:beta"], name
    # Where that machine cannot take it, another one can.
    has(two, one, memory=1)
    one.meets(two)
    answer = ask(one, "app.py")
    assert answer["start"]["environmentId"] == one.id
    assert "Not two: only 1 GB of memory free." in answer["text"]


def test_nobody_holds_it(one: Machine, another: Callable[[str], Machine]) -> None:
    two = another("two")
    two_machines(one, two)
    answer = ask(one, "words.json", what="Words \x1b[31min\none list")
    assert answer["answer"] == "free" and not answer["held"]
    assert answer["text"].startswith("Nobody holds these files now; most threads still")
    here = answer["machines"][0]["name"]
    assert (
        f"Room for it: {here} (claudeAgent), then two (claudeAgent)." in answer["text"]
    )
    start = answer["start"]
    assert (
        start["environmentId"] == one.id and start["title"] == "Words [31min one list"
    )
    strategy = start["workspaceStrategy"]
    assert (strategy["baseRef"], strategy["startFromOrigin"]) == ("origin/main", True)
    assert "t3_thread_send" not in start["message"]


def test_who_holds_it_is_not_known(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    two_machines(one, two)
    for name in ("a/twice.py", "b/twice.py", "b/once.py"):
        (one.root / name).parent.mkdir(exist_ok=True)
        (one.root / name).write_text("x")
        one.git("add", name)

    def unknown(why: str, *files: str, what: str = "Export") -> Any:
        answer = ask(one, *files, what=what)
        assert answer["answer"] == "unknown" and not answer["start"]
        first = answer["text"].splitlines()[0]
        assert first.startswith("I don't know who holds it: ") and why in first
        assert "t3_thread_launch" not in answer["text"]
        return answer

    # A title alone says little. The nearest by its words are only shown.
    answer = unknown("a title alone does not say it", what="The work of beta, again")
    assert names(answer["near"])[0] == "mcp:beta"
    assert f'environmentId="{two.id}"' in answer["text"]
    unknown("wrods.json is not in this project", "wrods.json")
    unknown("no/such.py is not in this project", "words.json", "no/such.py")
    # A name alone is enough where there is only one such file.
    unknown("2 files here have the name twice.py", "twice.py")
    found = ask(one, "once.py")
    assert found["answer"] == "free"
    assert "Files: b/once.py" in found["start"]["message"]
    with neighbours.writing(one.config.state) as db:
        problem = "INSERT INTO lines VALUES('three', 0, 0, '', 'timeout', '')"
        db.execute(problem)
    unknown("three is not reached (timeout)", "words.json")
    # Whoever is known to hold it is named all the same, after what may be missing.
    answer = ask(one, "app.py")
    assert answer["answer"] == "held"
    assert answer["text"].startswith("Others may be missing here: three is not reached")
    with neighbours.writing(one.config.state) as db:
        db.execute("DELETE FROM lines")
        db.execute("UPDATE machines SET heard = heard - 1500 WHERE id = ?", (two.id,))
    answer_ = unknown("two was last heard 25 min ago", "words.json")
    assert "Ask again with the files" not in answer_["text"], "they were named"
    with neighbours.writing(one.config.state) as db:
        db.execute("UPDATE machines SET heard = heard + 1500 WHERE id = ?", (two.id,))
    one.sql("DROP TABLE orchestration_v2_projection_threads")
    one.look()
    unknown(answer["machines"][0]["name"], "words.json")


def test_a_file_that_somebody_is_just_making_is_held(one: Machine) -> None:
    a = one.thread("alpha")
    has(one)
    (a / "new.py").write_text("def f():\n    pass\n")
    one.ask(a)
    one.look()
    answer = ask(one, "new.py")
    assert answer["answer"] == "held" and names(answer["held"]) == ["mcp:alpha"]
    assert "not in this project" not in answer["text"]


@pytest.mark.parametrize("chief", ["open", "settled", "none"])
def test_nobody_is_sent_to_a_child_that_is_done(one: Machine, chief: str) -> None:
    """A message would give it a new task. Its branch is named, and the one it worked for if that one is still there."""
    if chief != "none":
        one.thread("chief", own=False)
    lineage = {"parentThreadId": "mcp:chief", "relationshipToParent": "subagent"}
    child = one.thread("child", state="completed", lineage=lineage)
    one.look()
    one.edits(child, "found = 0", "found = 9")
    if chief == "settled":
        one.sql(
            "DELETE FROM orchestration_v2_projection_threads WHERE thread_id = 'mcp:chief'"
        )
    has(one)
    answer = ask(one, "app.py")
    assert names(answer["held"]) == ["mcp:child"]
    for text in (answer["text"], answer["start"]["message"]):
        assert 'its work is not published yet on the branch "child"' in text
        assert "mcp:child" not in text
        assert ('threadId="mcp:chief"' in text) == (chief == "open")
    # Also where it is only one of the nearest by its words.
    text = ask(one, what="The work of child, again")["text"]
    assert "it is done" in text and "mcp:child" not in text


def test_a_name_that_several_repositories_have_is_not_taken_for_one(
    one: Machine,
) -> None:
    box = one.home / "Documents/box"
    for name in ("api", "backend-of-it"):
        at = box / name
        (at / "src").mkdir(parents=True)
        (at / "src/app.py").write_text("def total():\n    return 1\n")
        (at / "src/[id].tsx").write_text("x")
        (at / f"{name}.md").write_text("x")
        one.git("init", "-q", "-b", "main", at=at)
        one.git("add", "-A", at=at)
        one.git("commit", "-qm", name, at=at)
    one.git("init", "-q", "-b", "main", str(box / "without-a-commit"))
    one.sql("UPDATE projection_projects SET workspace_root = ?", str(box))
    one.thread("alpha", own=False)
    one.root = box
    has(one)
    for name in ("src/app.py", "app.py", "[id].tsx"):
        answer = ask(one, name)
        assert answer["answer"] == "unknown" and not answer["start"], name
        assert f"2 files here have the name {name}." in answer["text"]
        # Whoever has one of the two is shown, whichever it is.
        assert answer["asked"]["files"][0]["id"] == ""
    for name in ("api/src/app.py", str(box / "api/src/app.py"), "api.md"):
        answer = ask(one, name)
        assert answer["answer"] == "free", answer["text"]
    # One that has lost its branch is something else than one that never had a commit.
    lost = box / "without-a-commit"
    one.git("commit", "-qm", "x", "--allow-empty", at=lost)
    (lost / ".git/refs/heads/main").unlink()
    has(one)
    answer = ask(one, "api.md")
    assert answer["answer"] == "unknown"
    assert "could not read without-a-commit" in answer["text"]
    assert not answer["machines"][0]["not"]


def test_the_room_asks_no_repository_that_has_just_failed(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that hangs would hold up each look. What the others are called is still known."""
    monkeypatch.setattr(neighbours_place, "_busy", lambda: 0.0)
    asked: list[str] = []

    def identity(repo: Path) -> str:
        asked.append(repo.name)
        return "id"

    monkeypatch.setattr(own_changes, "identity", identity)
    git, project = str(one.root / ".git"), [("p", str(one.root))]
    for ids, failed, repos in (({}, [git], []), ({git: "x"}, [git], ["x"])):
        said, _, unread = neighbours_place.offer(project, [], ids, failed)
        assert said["projects"][0]["repos"] == repos and not asked
        assert unread == ([] if ids else [git])
    said, _, unread = neighbours_place.offer(project, [], {}, [])
    assert said["projects"][0]["repos"] == ["id"] and asked == [one.root.name]
    assert not unread


def test_the_room_names_a_repository_that_has_lost_its_head(one: Machine) -> None:
    """The others of the project count, whichever comes first."""
    top = one.home / "several"
    top.mkdir()
    for name in ("a", "b", "c"):
        one.git("clone", "-q", str(one.root), str(top / name))
    (top / "a/.git/HEAD").unlink()
    (top / "b/.git/HEAD").write_bytes(b"\xff")
    said, ids, unread = neighbours_place.offer([("p", str(top))], [], {}, [])
    assert [*ids] == [str(top / "c/.git")] and said["projects"][0]["repos"]
    assert said["projects"][0]["base"] == "main"
    assert unread == [str(top / name / ".git") for name in ("a", "b")]


def test_a_line_that_does_not_say_whose_it_is_counts_everywhere(one: Machine) -> None:
    """Another harness may send fewer of them than lines."""
    one.thread("alpha", own=False)
    has(one)
    with neighbours.writing(one.config.state) as db:
        name = neighbours_list.THREADS
        [(_, said)] = [
            of for part, of in neighbours_list.own(db, one.id).items() if part == name
        ]
        line = "could not read other (leak_git_failed)"
        said = {**said, "unread": [line, line], "whose": ["other"]}
        neighbours_list.say(db, one.id, {name: said}, time.time())
        neighbours_list.keep(db, time.time())
        all_, _ = neighbours_list.world(db, one.id)
    assert all_.whose == {(one.id, line): {"other", ""}}


def test_a_repository_is_told_apart_from_another_one_of_its_name(one: Machine) -> None:
    """One of them fails, and each project asks."""
    one.thread("alpha", own=False)
    other = one.home / "other/project"
    other.mkdir(parents=True)
    (other / "app.py").write_text("def total():\n    return 1\n")
    one.git("init", "-q", "-b", "main", at=other)
    one.git("add", "-A", at=other)
    one.git("commit", "-qm", "another", at=other)
    one.thread("beta", folder=other)
    has(one)
    mine = one.root
    assert mine.name == other.name
    for at in (mine, other):
        one.root = at
        assert ask(one, "app.py")["answer"] == "free", at
    (other / ".git/config").write_text("[")
    one.ask(other)
    has(one)
    why = "could not read project (leak_git_failed)"
    for at, lacks in ((mine, []), (other, [why])):
        one.root = at
        said = ask(one, "app.py")["lacks"]
        assert [line.partition(": ")[2] for line in said] == lacks, at


def test_what_cannot_be_read_elsewhere_is_no_matter_here() -> None:
    """Two projects can each have a repository of one name, so the name says nothing."""
    all_ = neighbours_list.World({"here": ("here", 0.0, 9.0)})
    all_.names = {"s": "backend"}
    named = dict(asked="a.py", path="a.py", id="r", like=1)
    asked = dict(what="x", ticket="", files=[named], by="")

    def answer(why: str, *whose: str) -> str:
        all_.unread, all_.whose = {"here": [why]}, {}
        if whose:
            all_.whose["here", why] = {*whose}
        found = neighbours_place.place(all_, "here", {"r"}, asked, 9.0, [])
        assert bool(found["lacks"]) == (found["answer"] == "unknown")
        return found["answer"]

    failed = "could not read backend (leak_git_failed)"
    broken = "could not read the settings of backend (toml), the last ones go on"
    assert answer(failed, "s") == answer(broken, "") == answer(broken) == "free"
    # The list cuts a long line at its end, and the folder of a thread has a long name.
    long = (
        f"the settings of t3-{'x' * 60} could not be read (workspace_policy_unreadable)"
    )
    cut = threads.one_line(f"{long}, the last ones go on", most=120)
    assert not cut.endswith("go on") and answer(cut) == "free"
    # A worktree can have any name.
    assert answer("could not read the settings of backend (OSError)") == "unknown"
    # Of this one, of both, of one that nobody has ever read, and from a harness that does not say it.
    for whose in (["r"], ["r", "s"], ["s", ""], [""], []):
        assert answer(failed, *whose) == "unknown", whose
    assert answer("T3 could not be read") == "unknown"


def test_the_ticket_counts_before_the_files_and_live_work_before_what_is_done(
    one: Machine,
) -> None:
    change = (
        "UPDATE orchestration_v2_projection_threads SET title = ? WHERE thread_id = ?"
    )
    folders = {name: one.thread(name) for name in ("alpha", "beta", "gamma", "delta")}
    one.sql(change, "PROJ-7 · Words", "mcp:gamma")
    # A helper that is done: whoever writes to it would give it a new task.
    lineage = {"parentThreadId": "mcp:alpha", "relationshipToParent": "subagent"}
    about = {"lineage": lineage, "worktreePath": str(folders["delta"]), "branch": "d"}
    done = "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?"
    one.sql(done, json.dumps(about), "mcp:delta")
    one.runs("delta", "completed", ago=-9)
    one.look()
    for name in ("alpha", "beta", "delta"):
        one.edits(folders[name], "found = 0", f"found = {len(name)}")
    for name in ("beta", "delta"):
        one.edits(folders[name], "{}", "[]", "words.json")
    has(one)
    answer = ask(one, "app.py", "words.json", ticket="  PROJ-7 ")
    assert names(answer["held"]) == ["mcp:gamma", "mcp:beta", "mcp:alpha"]
    assert "has PROJ-7, changes none of the files." in answer["text"]
    assert "1 more thread(s) have some of it" in answer["text"]
    assert "Ticket: PROJ-7" in answer["start"]["message"]
    # Whoever asks is no neighbour of what it begins.
    for name in ("alpha", "beta"):
        one.sql(
            "DELETE FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            f"mcp:{name}",
        )
    one.look()
    one.patch.setenv("T3CODE_THREAD_ID", "mcp:gamma")
    answer = ask(one, "app.py", ticket="PROJ-7")
    assert names(answer["held"]) == ["mcp:delta"]
    assert "It is done, and its work is not published yet" in answer["text"]
    said = answer["text"] + answer["start"]["message"]
    assert "mcp:alpha" not in said and "mcp:delta" not in said


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"projects": []}, "the project is not there"),
        ({"memory": 3}, "only 3 GB of memory free"),
        ({"disk": 9}, "only 9 GB of disk free"),
        ({"providers": []}, "no provider is signed in"),
        ({"links": None}, "not linked with the T3 here"),
        ({"heard": 1500}, "last heard 25 min ago"),
        (None, "it says nothing of its room yet"),
    ],
)
def test_a_machine_that_cannot_take_it_gets_no_call(
    change: dict[str, Any] | None, why: str
) -> None:
    project = dict(id="p", base="main", server=False, repos=["r"])
    offer = dict(ROOM, projects=[project], providers=["codex"], links=["there"])
    offers = {"here": {**offer, "busy": 90}, "there": {**offer}}
    now, heard = 10_000.0, 10_000.0 - (change or {}).get("heard", 0)
    if change is None:
        offers["there"] = {}
    elif "links" in change:
        offers["here"]["links"] = []
    else:
        offers["there"] |= change
    who = dict(
        title="T", ticket="", state="running", last=now, finished=False, branch="b"
    )
    people = {("there", "mcp:x"): {**who, "parent": "", "repos": ["r"]}}
    machines = {"here": ("here", 0.0, now), "there": ("there", 0.0, heard)}
    all_ = neighbours_list.World(machines, people=people, offers=offers)
    all_.changes = {("r", "a.py"): {("there", "mcp:x"): {"f": now}}}
    named = dict(asked="a.py", path="a.py", id="r", like=1)
    asked = dict(what="x", ticket="", files=[named], by="")
    found = neighbours_place.place(all_, "here", {"r"}, asked, now, [])
    assert found["answer"] == "held" and found["start"]["environmentId"] == "here"
    assert [row["not"] for row in found["machines"]] == ["", why]
    assert f"Not there: {why}." in neighbours_place.render(found, now)
    # The threads of a machine can be known before it is.
    del machines["there"]
    all_.unread = {"there": ["no list"]}
    found = neighbours_place.place(all_, "here", {"r"}, asked, now, [])
    assert found["held"][0]["machine"] == "there" and found["lacks"] == [
        "there: no list"
    ]
    # Right after an installation a machine does not know yet which ones it is linked with.
    machines |= {"there": ("there", 0.0, now), "new": ("new", 0.0, now)}
    all_.machines, offers["there"] = machines, {**offer}
    found = neighbours_place.place(all_, "new", {"r"}, asked, now, [])
    why_ = {row["id"]: row["not"] for row in found["machines"]}
    assert "does not say yet with which it is linked" in why_["there"]
    del machines["there"], machines["new"]
    # And if there is no other one, there is no call at all.
    offers["here"]["disk"] = 1
    found = neighbours_place.place(all_, "here", {"r"}, asked, now, [])
    assert not found["start"]
    assert "No machine says that it has room." in neighbours_place.render(found, now)


def test_nothing_of_the_account_leaves_the_machine_nor_of_a_project_switched_off(
    one: Machine,
) -> None:
    one.thread("alpha")

    def said() -> tuple[str, Any]:
        has(one)
        with neighbours.opened(one.config.state) as db:
            assert db
            kept = str(db.execute("SELECT * FROM kept").fetchall())
            parts = str([row.said for row in neighbours_list.parts(db)])
            return parts + kept, neighbours_list.world(db, one.id)[0].offers[one.id]

    text, offer = said()
    assert offer["providers"] == ["claudeAgent"] and offer["projects"]
    assert "example.org" not in text
    radar.configure(one.config, one.root, enabled=False)
    assert said()[1]["projects"] == []


@pytest.mark.parametrize("form", [None, 7, "x", [1], {"busy": 1}, {"links": {"a": 1}}])
def test_the_room_in_another_form_hides_no_thread(one: Machine, form: object) -> None:
    """Another machine may have a newer or an older harness."""
    a = one.thread("alpha")
    one.edits(a, "found = 0", "found = 7")
    has(one)
    with neighbours.opened(one.config.state) as db:
        assert db
        (said,) = [x.said for x in neighbours_list.parts(db) if x.name == "threads"]
    was = neighbours_list.plain("threads", {**said, "offer": said["offer"]})
    assert was["offer"]["providers"] == ["claudeAgent"]
    now = neighbours_list.plain("threads", {**said, "offer": form})
    assert now["offer"] == {} and now["threads"] == was["threads"] != {}


def test_a_room_that_cannot_be_read_stops_no_look(one: Machine) -> None:
    a, b = one.thread("alpha"), one.thread("beta")
    has(one)

    def broken(*_: object) -> Any:
        raise OSError("no disk")

    one.patch.setattr(neighbours_place, "offer", broken)
    with neighbours.writing(one.config.state) as db:
        db.execute("DELETE FROM kept WHERE name = 'offer'")
    for at, new in ((a, "found = 7"), (b, "found = 8")):
        one.edits(at, "found = 0", new)
    one.look()
    assert "Settle it directly" in one.told("alpha")
    assert "it says nothing of its room yet" in ask(one, "app.py")["text"]


def test_the_command_starts_nothing_and_says_what_is_missing(
    one: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(one.root)
    argv = ["work", "place", "Export by batch", "--files", "app.py,words.json"]
    assert harness_cli.main(argv) == 2
    assert "is not there yet" in capsys.readouterr().out
    one.thread("alpha")
    has(one)
    # The options that all of `harness work` has may stand before it.
    before = ["work", "--workspace", str(one.root), "--json", *argv[1:]]
    for these in ([*argv, "--json"], before):
        assert harness_cli.main(these) == 0
        answer = json.loads(capsys.readouterr().out)
        assert answer["answer"] == "free" and answer["start"]["title"] == argv[2]
    assert harness_cli.main(argv) == 0
    assert "`t3_thread_launch`" in capsys.readouterr().out
    neighbours.store(one.config.state).write_bytes(b"no list" * 1000)
    assert harness_cli.main([*argv, "--json"]) == 2
    assert "cannot be read" in json.loads(capsys.readouterr().out)["message"]


def test_a_thousand_threads_cost_no_more_questions(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.thread("alpha")
    has(one)
    counts: list[int] = []
    for size in (1, 1000):
        thread = dict(title="T", project="p", branch="b", parent="", ticket="")
        thread |= dict(finished=False, state="running", last=1.0, folder="/x", own=True)
        with neighbours.opened(one.config.state) as db:
            assert db
            parts = [row.said for row in neighbours_list.parts(db)]
        (id_,) = {said["id"] for said in parts if "name" in said}
        rows = {f"mcp:{n}": {**thread, "repos": [id_]} for n in range(size)}
        said = dict(threads=rows, moved={}, heard={}, lines={}, unread=[], trouble="")
        loose = {"app.py": {"total": 1.0}}
        people = {f"far\tmcp:{n}": {"keys": {}, "loose": loose} for n in range(size)}
        repo = dict(id=id_, name="project", published=[], people=people)
        now = time.time()
        with neighbours.writing(one.config.state) as db:
            at = "INSERT OR REPLACE INTO machines VALUES('far', 'far', ?, ?)"
            db.execute(at, (now, now))
            new = {"threads": said, "repo:x": repo}
            assert neighbours_list.say(db, "far", new, now)
        asked = questions(monkeypatch)
        began = time.process_time()
        answer = ask(one, "app.py", *(f"no{n}.py" for n in range(1 + size // 100)))
        assert time.process_time() - began < 3
        assert len(answer["held"]) == min(size, 3)
        assert answer["more"] == size - len(answer["held"])
        counts.append(len(asked))
    assert counts[0] == counts[1]


def test_whoever_has_claimed_a_folder_has_what_is_in_it(
    one: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (one.root / "src").mkdir()
    (one.root / "src/a.py").write_text("")
    actor = radar.Actor("mcp:alpha", "claude", True)
    radar.claim_paths(one.config, one.root, actor, ["src"])
    monkeypatch.chdir(one.root)
    assert harness_cli.main(["radar", "who", "src/a.py", "app.py"]) == 0
    first, second = capsys.readouterr().out.splitlines()
    assert "src/a.py: mcp:alpha (claude, has src/)" in first
    assert "app.py: unclaimed" in second
    assert os.path.isdir("src")
