"""Our own pull requests that somebody has forgotten. GitHub is an invented `gh`, and so are the machines and threads."""

import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import one as one

import harness_cli
from harness_core import (
    migration_view,
    neighbours,
    neighbours_list,
    neighbours_look,
    pulls,
    pulls_ask,
    radar,
    workspace_policy,
)
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

NOW = 1_798_000_000.0
HOUR = 3600
DAY = 24 * HOUR
GH = """
import json, os, re, sys, time
here = os.path.dirname(os.path.abspath(sys.argv[0]))
said = json.load(open(here + "/said.json"))
query = next(a for a in sys.argv if a.startswith("query="))
kind = "open" if "pullRequests" in query else "who"
at = os.getcwd()
its = [n for n in os.environ if n.startswith(("GH_TOKEN", "GITHUB_", "GH_CONFIG", "GH_HOST", "GH_REPO"))]
with open(here + "/asked", "a") as log:
    log.write(json.dumps([os.path.basename(at), kind, its, sys.argv[1:3]]) + "\\n")
mine = said.get(at) or said.get("*")
if mine.get("code"):
    print("someone@example.org is not known", file=sys.stderr)
    sys.exit(mine["code"])
who = {"login": mine["login"]}
if kind == "open":
    all_, size = said["pulls"][mine["login"]], said.get("size", 50)
    begin = int(next((a[6:] for a in sys.argv if a.startswith("after=")), 0))
    page = {"hasNextPage": begin + size < len(all_), "endCursor": str(begin + size)}
    who["pullRequests"] = {"totalCount": len(all_), "pageInfo": page, "nodes": all_[begin : begin + size]}
data = {"viewer": who}
for key, owner, name in re.findall(r'(r\\d+): repository\\(owner: "(.*?)", name: "(.*?)"\\)', query):
    its = said.get("moved", {}).get(f"{owner}/{name}", f"{owner}/{name}")
    data[key] = its and {"nameWithOwner": its}
print(json.dumps({"data": data}))
sys.exit(None in data.values())
"""


def iso(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def commit(when: float, *by: str) -> dict[str, Any]:
    """By whom it was written, and who has put it on the branch."""
    people = [{"user": {"login": login}} for login in by] or [{"user": None}, None]
    about = {"author": people[0], "committer": people[-1]}
    return {"commit": {"committedDate": iso(when), **about}}


def commits(*of: dict[str, Any], more: int = 0) -> dict[str, Any]:
    return {"totalCount": len(of) + more, "nodes": [*of]}


def comments(*of: tuple[float, bool], more: int = 0) -> dict[str, Any]:
    nodes = [{"createdAt": iso(when), "viewerDidAuthor": mine} for when, mine in of]
    return {"totalCount": len(of) + more, "nodes": nodes}


def checks(state: str, *of: str, more: int = 0) -> dict[str, Any]:
    nodes = [{"__typename": "CheckRun", "conclusion": one} for one in of]
    contexts = {"totalCount": len(of) + more, "nodes": nodes}
    return {"state": state, "contexts": contexts}


def pull(
    n: int = 1, ago: float = 30 * HOUR, now: float = NOW, **more: Any
) -> dict[str, Any]:
    """An open pull request of ours in our own repository, with nothing wrong. The last thing that we did is `ago`."""
    repo = more.pop("repo", "ours/project")
    return {
        **dict(number=n, url=f"https://github.com/{repo}/pull/{n}", title=f"Part {n}"),
        **dict(body="", isDraft=False, createdAt=iso(now - 30 * DAY)),
        **dict(mergeable="MERGEABLE", reviewDecision=None, headRefName=f"part-{n}"),
        "repository": {"nameWithOwner": repo, "viewerPermission": "ADMIN"},
        "headRepository": {"nameWithOwner": repo},
        "labels": {"nodes": []},
        "reviewRequests": {"totalCount": 0},
        "commits": commits(commit(now - ago, "me")),
        **dict(comments=comments(), reviews=comments(), statusCheckRollup=None),
        **more,
    }


def why(node: Mapping[str, Any], **rule: int) -> Any:
    row, held = pulls_ask.judge({**node}, "me", pulls.validate(rule), NOW)
    return "held" if held else row and row["why"]


BAD: dict[str, Any] = {"mergeable": "CONFLICTING"}
THEIRS = {"nameWithOwner": "theirs/tool", "viewerPermission": "READ"}


@pytest.mark.parametrize(
    ("hours", "more", "said"),
    [
        (23, BAD, None),
        (25, BAD, ["conflicts"]),
        (25, {"statusCheckRollup": checks("FAILURE", "SUCCESS", "FAILURE")}, ["red"]),
        (25, {"statusCheckRollup": checks("ERROR", "TIMED_OUT")}, ["red"]),
        (25, {**BAD, "statusCheckRollup": checks("FAILURE", "FAILURE"), "isDraft": True}, ["conflicts", "red"]),
        # What has failed among more than were read may only have been called off.
        (71, {"statusCheckRollup": checks("FAILURE", "SUCCESS", more=60)}, None),
        # A maintainer has to release it first, or it was skipped or called off. Nothing of that has failed.
        (71, {"statusCheckRollup": checks("FAILURE", "ACTION_REQUIRED", "SKIPPED", "CANCELLED")}, None),
        # GitHub is still working it out.
        (71, {"mergeable": "UNKNOWN"}, None),
        (71, {}, None),
        (73, {}, ["ready"]),
        (73, {"isDraft": True}, ["draft"]),
        (73, {"reviewDecision": "CHANGES_REQUESTED"}, ["changes"]),
        (73, {"reviewDecision": "CHANGES_REQUESTED", "repository": THEIRS}, ["changes"]),
        # It waits for others.
        (7 * 24 - 1, {"reviewDecision": "REVIEW_REQUIRED"}, None),
        (7 * 24 - 1, {"reviewRequests": {"totalCount": 1}}, None),
        (7 * 24 - 1, {"repository": THEIRS}, None),
        (7 * 24 + 1, {"repository": THEIRS}, ["review"]),
        (7 * 24 + 1, {"repository": THEIRS, "reviewDecision": "APPROVED"}, ["approved"]),
        (73, {"reviewDecision": "APPROVED"}, ["ready"]),
        # GitHub may leave out any of these.
        (25, {**BAD, "labels": None, "reviews": None, "reviewRequests": None, "comments": {"totalCount": 5, "nodes": []}, "commits": {"totalCount": 1, "nodes": [None, commit(NOW - 25 * HOUR, "me")]}}, ["conflicts"]),
    ],
)  # fmt: skip
def test_what_counts_as_forgotten(
    hours: float, more: dict[str, Any], said: list[str] | None
) -> None:
    assert why(pull(ago=hours * HOUR, **more)) == said


@pytest.mark.parametrize(
    ("more", "said"),
    [
        # Somebody else has done something, and we have not.
        ({"commits": commits(commit(NOW - 40 * HOUR, "me"), commit(NOW - HOUR, "them"))}, True),
        ({"comments": comments((NOW - HOUR, False))}, True),
        ({"reviews": comments((NOW - HOUR, False))}, True),
        # We have, in each way there is. A commit without an account is one of ours.
        ({"commits": commits(commit(NOW - HOUR))}, False),
        # We have put the commit of somebody else on the branch, as a rebase does.
        ({"commits": commits(commit(NOW - HOUR, "them", "Me"))}, False),
        ({"commits": commits(commit(NOW - HOUR, "them"), more=20)}, False),
        ({"commits": commits(commit(NOW - 30 * HOUR, "them"), more=20)}, True),
        ({"comments": comments((NOW - 2 * HOUR, True), (NOW - HOUR, False))}, False),
        ({"reviews": comments((NOW - HOUR, True))}, False),
        ({"createdAt": iso(NOW - HOUR)}, False),
        # Ours may stand before those that were read.
        ({"comments": comments((NOW - 5 * HOUR, False), (NOW - HOUR, False), more=9)}, False),
        ({"comments": comments((NOW - 30 * HOUR, False), (NOW - HOUR, False), more=9)}, True),
    ],
)  # fmt: skip
def test_only_what_we_do_ourselves_starts_the_time_again(
    more: dict[str, Any], said: bool
) -> None:
    """GitHub's own time of the last change also counts a label that somebody else has put there."""
    assert bool(why(pull(ago=48 * HOUR, **BAD, **more))) is said


def test_a_pull_request_can_say_that_it_is_meant_to_lie() -> None:
    today = datetime.fromtimestamp(NOW, UTC).date()

    def body(day: object) -> dict[str, Any]:
        return pull(ago=90 * DAY, body=f"Text.\n**On hold until {day}**\n", **BAD)

    assert why(body(today)) == why(body(today + timedelta(30))) == "held"
    for name in ("on hold", "On-Hold"):
        assert why(pull(labels={"nodes": [{"name": name}]}, **BAD)) == "held"
    # From the end of that day on it counts again, and not from long before.
    assert why(body(today - timedelta(1))) is None
    assert why(body(today - timedelta(3))) == ["conflicts"]
    # A typing mistake hides nothing, and is named.
    for wrong in ("2027-13-45", "15.1.2027", "the release"):
        row, held = pulls_ask.judge(body(wrong), "me", pulls.validate({}), NOW)
        assert row and row["date"] and not held
        assert "cannot be read" in pulls.told([{**row, "how": "its thread"}], NOW)[0]
    both = pull(body=f"on hold until soon, on hold until {today + timedelta(9)}", **BAD)
    assert why(both) == "held"
    assert why(pull(body="It was on hold for a while.", **BAD)) == ["conflicts"]


def test_a_project_can_set_the_times(one: Machine) -> None:
    assert why(pull(ago=5 * HOUR, **BAD), trouble_hours=4) == ["conflicts"]
    assert why(pull(ago=30 * HOUR), quiet_days=1) == ["ready"]
    waits = pull(ago=30 * HOUR, repository=THEIRS)
    assert why(waits, review_days=1) == ["review"] and not why(waits, quiet_days=1)
    for wrong in ({"quiet_days": 0}, {"quiet_days": "3"}, {"quiet_days": True}, {"x": 1}, {"review_days": 9999}, {"old_days": 0}):  # fmt: skip
        with pytest.raises(HarnessError):
            pulls.validate(wrong)
    policy = one.root / ".harness.toml"
    policy.write_text("[pull_requests]\nquiet_days = 9\n")
    assert not workspace_policy.validate(one.root)
    policy.write_text("[pull_requests]\nquiet = 9\n")
    with pytest.raises(HarnessError):
        workspace_policy.validate(one.root)


# ---- Asking -------------------------------------------------------------------------------------------------------------


class Hub:
    """What GitHub says, by the folder that somebody asks from."""

    def __init__(self, at: Path, patch: pytest.MonkeyPatch) -> None:
        self.at = at
        at.mkdir()
        (at / "gh.py").write_text(GH)
        run = (
            f'exec {shlex.quote(sys.executable)} {shlex.quote(str(at / "gh.py"))} "$@"'
        )
        (at / "gh").write_text(f"#!/bin/sh\n{run}\n")
        (at / "gh").chmod(0o755)
        patch.setenv("PATH", f"{at}:{os.environ['PATH']}")
        self.said: dict[str, Any] = {"*": {"login": "me"}, "pulls": {"me": []}}
        self.says()

    def says(self, *nodes: dict[str, Any], **who: Any) -> None:
        self.said["pulls"]["me"] = [*nodes]
        self.said |= who
        (self.at / "said.json").write_text(json.dumps(self.said))

    def asked(self) -> list[list[Any]]:
        log = self.at / "asked"
        rows = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return [json.loads(row) for row in rows]


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hub:
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    return Hub(tmp_path / "hub", monkeypatch)


def asks(machine: Machine, now: float | None = None) -> None:
    """What the process that stays does once a day, and the look that follows."""
    machine.here()
    asker = pulls_ask.Asker(machine.config)
    asker.goes()
    asker.ends()
    if asker.now:
        asker.now.result()
    machine.look(now)


def on_github(machine: Machine, name: str = "ours/project") -> None:
    machine.git("remote", "add", "hub", f"git@github.com:{name}.git")


def kept(machine: Machine) -> Any:
    with neighbours.writing(machine.config.state) as db:
        return migration_view.kept(db, "pulls").get("pulls")


def links(*numbers: int, **more: Any) -> dict[str, Any]:
    """T3 knows that a thread belongs to these pull requests."""
    seen = {"state": "open", "syncedAt": stamp(time.time() - DAY), **more}
    urls = [f"https://github.com/ours/project/pull/{n}" for n in numbers]
    return {"pullRequests": [{"url": url, "snapshot": seen} for url in urls]}


def due(n: int = 1, **more: Any) -> dict[str, Any]:
    return pull(n, now=time.time(), **{**BAD, **more})


def raising(exc: Exception) -> Callable[..., Any]:
    def fails(*_: object, **__: object) -> Any:
        raise exc

    return fails


def listed(machine: Machine, at: Path | None = None) -> list[str]:
    """What `harness radar pulls` says."""
    found = pulls.of_project(machine.config.state, at or machine.root)
    return pulls.listing(found, time.time())


def shown(machine: Machine, at: Path | None = None) -> str:
    found = pulls.of_project(machine.config.state, at or machine.root)
    return "\n".join(pulls.render(found))


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("git@github.com:ours/project.git", "ours/project"),
        ("https://github.com/Ours/Project", "ours/project"),
        ("https://someone:@github.com/ours/project.git/", "ours/project"),
        ("ssh://git@github.com:22/ours/project.git", "ours/project"),
        # Whoever has several accounts gives the host other names.
        ("git@github.com-work:ours/a.b", "ours/a.b"),
        ("work-github:ours/project.git", "ours/project"),
        ("big:Documents/project", None),
        ("/srv/github/ours/project", None),
        ("https://gitlab.com/ours/project.git", None),
        ("ssh://git@ssh.github.com:443/ours/project.git", "ours/project"),
        # The GitHub of a company is another one.
        ("git@github.corp.example:ours/project.git", None),
    ],
)
def test_the_name_on_github_comes_from_the_remotes(
    one: Machine, url: str, name: str | None
) -> None:
    one.git("remote", "add", "x", url)
    assert pulls_ask.names(one.root) == ({name} if name else set())


def test_each_account_is_asked_once_from_a_checkout_that_it_belongs_to(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    gits: dict[str, str] = {}
    for name in ("a", "b", "c", "d", "elsewhere"):
        at = one.home / name
        one.git("clone", "-q", str(one.root), str(at))
        host = "example.org" if name == "elsewhere" else "github.com"
        one.git("remote", "add", "hub", f"git@{host}:ours/{name}.git", at=at)
        gits[str(at / ".git")] = f"id-{name}"
    hub.said["pulls"]["other"] = [due(3, repo="ours/c")]
    who = {str(one.home / "c"): {"login": "other"}, str(one.home / "d"): {"code": 4}}
    hub.says(due(1, repo="ours/a"), due(2, repo="ours/nowhere"), **who)
    # The thread that has started this process has a sign-in of its own, which is for nothing else.
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", "GH_REPO"):
        monkeypatch.setenv(name, "secret")
    one.here()
    said, unknown = pulls_ask.ask(gits, {}, time.time())
    asked = hub.asked()
    # Several at a time, and the accounts once all of them are known.
    assert sorted(row[0] for row in asked if row[1] == "who") == ["a", "b", "c", "d"]
    assert sorted(row[0] for row in asked[4:]) == ["a", "c"]
    assert all(row[2:] == [[], ["api", "graphql"]] for row in asked)
    assert {row["id"] for row in said["of"]} == {"id-a", "id-c", ""} and not unknown
    assert said["covered"].keys() == {"id-a", "id-b", "id-c"}
    assert said["lacks"] == {"id-d": "gh is not signed in for it"}
    assert not {"me", "other", "secret"} & set(json.dumps(said).split('"'))
    monkeypatch.setenv("PATH", os.environ["PATH"].partition(":")[2])
    monkeypatch.setattr(pulls_ask, "_ITS_OWN", frozenset({"PATH"}))
    monkeypatch.setattr(pulls_ask, "_CALM", {"PATH": "/nonexistent"})
    lacks = pulls_ask.ask(gits, {}, time.time())[0]["lacks"]
    assert {*lacks.values()} == {"there is no gh"}


def test_a_repository_that_has_moved_is_known_by_both_names(
    one: Machine, hub: Hub
) -> None:
    """A checkout goes on with the old one, and GitHub answers with the new one. One that it does not show stops nothing."""
    on_github(one, "Before/Project")
    one.git("remote", "add", "more", "git@github.com:hidden/fork.git")
    one.here()
    moved = {"before/project": "Ours/Project", "hidden/fork": None}
    hub.says(due(1), due(2, repo="before/project"), due(3, repo="x/y"), moved=moved)
    said, _ = pulls_ask.ask({str(one.root / ".git"): "id"}, {}, time.time())
    assert [row["id"] for row in said["of"]] == ["id", "id", ""]
    assert said["covered"].keys() == {"id"} and len(hub.asked()) == 2


def test_it_is_asked_once_a_day_whatever_comes_of_it(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    one.thread("alpha", **links(1))
    one.look()
    real, at = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + at[0])
    hub.says(due())
    asks(one)
    assert len(hub.asked()) == 2 and len(kept(one)["of"]) == 1
    asks(one)
    at[0] = 23 * HOUR
    asks(one)
    assert not hub.asked()
    # The next day GitHub refuses. Nobody tries again, what was known goes on, and it says how old it is.
    at[0] = 25 * HOUR
    hub.says(due(), **{"*": {"code": 1}})
    asks(one)
    asks(one)
    assert [row[1] for row in hub.asked()] == ["who"]
    assert "seen 25 h ago" in shown(one)
    at[0] = 50 * HOUR
    hub.says(**{"*": {"login": "me"}})
    asks(one)
    assert len(hub.asked()) == 2 and not kept(one)["of"] and not shown(one)


def test_whoever_is_ended_while_asking_asks_no_more_today(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    one.thread("alpha")
    one.look()

    def ended(*_: object) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(pulls_ask, "ask", ended)
        with pytest.raises(KeyboardInterrupt):
            asks(one)
    asks(one)
    assert not hub.asked() and not kept(one).get("of")


def test_what_cannot_be_asked_for_is_said_after_two_days(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also if it could be asked for once, and what was known goes on meanwhile."""
    on_github(one)
    one.thread("alpha")
    one.look()
    real, at = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + at[0])
    held = due(2, body="on hold until 2099-01-01")
    hub.says(due(1), held)
    asks(one)
    why = {1: "GitHub has not answered", 4: "gh is not signed in for it"}
    for day, code in ((1, 1), (2, 4), (3, 1), (8, 4)):
        at[0] = day * DAY + day * 60
        hub.says(**{"*": {"code": code}})
        asks(one)
        text = shown(one)
        assert (f"are not looked at: {why[code]}" in text) is (day > 1), day
        # For a week, and it says how old it is.
        assert ("/pull/1 " in text) is ("on hold: 1" in text and day < 7), day
        assert (f"seen {day * 24} h ago" in text or f"seen {day} days ago" in text) is (day < 7), day  # fmt: skip
        assert ("on hold" in text) is (day < 7), "it is no more certain than the others"


def test_a_clock_that_was_set_back_a_little_is_no_new_day() -> None:
    assert pulls_ask.due({"tried": NOW + 5}, NOW) == ""
    assert pulls_ask.due({"tried": NOW + 5, "again": NOW - 1}, NOW) == "again"
    for tried in (NOW - DAY, NOW + 400 * DAY):
        assert pulls_ask.due({"tried": tried}, NOW) == "day"


def test_what_github_works_out_is_asked_for_once_more(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    one.thread("alpha", **links(1))
    one.look()
    real, at = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + at[0])
    hub.says(due(mergeable="UNKNOWN"))
    asks(one)
    assert len(hub.asked()) == 2 and not kept(one)["of"]
    asks(one)
    assert not hub.asked(), "it needs a moment"
    at[0] = 6 * 60
    asks(one)
    assert len(hub.asked()) == 2
    at[0] = 60 * 60
    asks(one)
    assert not hub.asked(), "no third time, also if it is still not known"
    at[0] = DAY + 60
    hub.says(due())
    asks(one)
    assert len(hub.asked()) == 2 and kept(one)["of"], "a day after the first time"


def test_many_are_read_in_pages_and_no_more_than_a_few(one: Machine, hub: Hub) -> None:
    on_github(one)
    git = {str(one.root / ".git"): "id"}
    one.here()
    for many, size, found, more, times in ((1, 50, 1, 0, 2), (9, 3, 9, 0, 4), (20, 3, 12, 8, 5)):  # fmt: skip
        hub.says(*(due(n) for n in range(many)), size=size)
        said, _ = pulls_ask.ask(git, {}, time.time())
        assert (len(said["of"]), said["more"], len(hub.asked())) == (found, more, times)


def test_an_answer_in_another_form_stops_nothing(one: Machine, hub: Hub) -> None:
    on_github(one)
    git = {str(one.root / ".git"): "id"}
    one.here()
    hub.says({"url": "x"}, due(2, createdAt=None), due(3))
    said, _ = pulls_ask.ask(git, {}, time.time())
    assert [row["title"] for row in said["of"]] == ["Part 3"]
    assert said["more"] == 2, "that there are two more is said"
    (hub.at / "gh.py").write_text("print('[1, 2]')")
    said, _ = pulls_ask.ask(git, said, time.time())
    assert [row["title"] for row in said["of"]] == ["Part 3"]
    assert said["covered"] and said["lacks"] == {"id": "GitHub has not answered"}


# ---- Who hears of it ----------------------------------------------------------------------------------------------------


def test_the_thread_hears_it_once_a_day_and_the_lead_sees_it(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    one.thread("alpha", **links(1))
    one.thread("beta")
    one.look()
    hub.says(due())
    asks(one)
    said = one.told("alpha")
    assert said.startswith(
        'Your pull request https://github.com/ours/project/pull/1 "Part 1" has conflicts.'
    )
    assert "No commit or comment from us for 30 h" in said and "on hold until" in said
    one.compares()
    assert not one.told("alpha") and not one.told("beta")
    assert 'Its thread hears of it: "The work of alpha"' in shown(one)
    one.look(time.time() + 90)
    assert not one.told("alpha"), "today it was said"
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + DAY + 60)
    one.look()
    assert not one.told("alpha"), "nobody has looked since"
    hub.says(due())
    asks(one)
    assert "has conflicts" in one.told("alpha")
    one.compares()
    # What lies ready goes away if it is over before anybody has read it.
    monkeypatch.setattr(time, "time", lambda: real() + 2 * DAY + 120)
    hub.says(due())
    asks(one)
    state = one.config.state
    assert neighbours.lying(state)
    one.thread("alpha", folder=one.home / ".t3/worktrees/project/alpha", **links(1, state="merged", syncedAt=stamp(time.time() + 5)))  # fmt: skip
    one.look(time.time() + 90)
    assert not neighbours.lying(state) and not shown(one)


def test_if_the_thread_is_closed_another_one_hears_it_or_only_the_lead(
    one: Machine, hub: Hub
) -> None:
    on_github(one)
    closed: dict[str, Any] = {**links(1), "settledOverride": "settled"}
    one.thread("alpha", **closed)
    one.look()
    hub.says(due())
    asks(one)
    assert "Its thread is closed." in shown(one)
    # Whoever has given it the work.
    boss: dict[str, Any] = {"lineage": {"parentThreadId": "mcp:boss"}}
    at = one.home / ".t3/worktrees/project/alpha"
    one.thread("boss")
    one.thread("alpha", folder=at, **closed, **boss)
    one.look(time.time() + 90)
    assert "of a closed thread that worked for you" in one.told("boss")
    # Whoever goes on with the branch comes first.
    one.thread("heir", branch="part-1")
    one.look(time.time() + 180)
    assert "The pull request of your branch" in one.told("heir")
    # The same branch in the folder of the project says nothing: many work there.
    one.sql("DELETE FROM orchestration_v2_projection_threads WHERE thread_id = 'mcp:heir'")  # fmt: skip
    one.thread("guest", own=False, branch="part-1")
    one.runs("boss", "completed")
    one.thread("boss", folder=one.home / ".t3/worktrees/project/boss", settledOverride="settled")  # fmt: skip
    one.look(time.time() + 270)
    assert not one.told("guest") and "Its thread is closed." in shown(one)
    one.sql("DELETE FROM orchestration_v2_projection_threads WHERE thread_id = 'mcp:alpha'")  # fmt: skip
    one.look(time.time() + 360)
    assert "No thread has linked it." in shown(one)


def test_a_thread_on_another_machine_hears_it(
    one: Machine, hub: Hub, another: Callable[[str], Machine]
) -> None:
    """Only one of the two can ask, and the other one has the thread."""
    two = another("two")
    on_github(one)
    on_github(two)
    one.thread("alpha")
    gone = {"state": "departed", "environmentId": two.id, "threadId": "mcp:beta"}
    # It has left, and was closed here afterwards.
    away: dict[str, Any] = {"handoff": gone, "settledOverride": "settled"}
    one.thread("left", **links(2), **away)
    two.thread("beta", **links(1))
    one.look()
    two.look()
    hub.says(due(1), due(2), **{str(two.root): {"code": 4}})
    asks(two)
    alone = "Pull requests of project are not looked at: gh is not signed in for it on "
    assert alone in shown(two)
    asks(one)
    one.meets(two)
    two.look(time.time() + 90)
    said = two.told("beta")
    assert "/pull/1 " in said and "/pull/2 " in said
    assert "are not looked at" not in shown(two), "somebody else can"
    one.meets(two)
    one.look(time.time() + 90)
    for machine in (one, two):
        assert shown(machine).count('hears of it: "The work of beta"') == 2
    assert not one.told("alpha")
    assert not neighbours.lying(one.config.state), "it is told there and not here"


def test_which_of_many_threads_hears_it() -> None:
    row: dict[str, Any] = {"url": "u", "id": "repo", "branch": "part-1"}

    def person(last: float, **more: Any) -> dict[str, Any]:
        usual = dict(finished=False, own=True, branch="x", repos=["repo"], parent="")
        return {**usual, "last": last, **more}

    def hears(
        people: dict[str, dict[str, Any]], *ways: str, **moved: str
    ) -> tuple[str, str]:
        all_ = neighbours_list.World({})
        all_.people = {("m", id_): about for id_, about in people.items()}
        all_.moved = {("m", old): ("m", new) for old, new in moved.items()}
        all_.linked = {"u": [[f"m\t{id_}", "thread"] for id_ in ways]} if ways else {}
        who, how = pulls.hearer(all_, row)
        return (who[1] if who else ""), how

    a, b, c = person(1), person(2), person(3)
    assert hears({"a": a, "b": b, "c": c}, "a", "b") == ("b", "its thread")
    # It has moved twice, and only the machine in the middle knows the second time.
    assert hears({"c": c}, "a", a="b", b="c")[0] == "c"
    # A child that has done its task has no next turn, and the one that it worked for has.
    done = person(9, finished=True, parent="b")
    assert hears({"a": done, "b": b}, "a")[0] == "b"
    # That one can have moved as well.
    assert hears({"a": done, "c": c}, "a", b="c")[0] == "c"
    # The same branch counts only in the same repository, and in a worktree of one's own.
    assert hears({"a": person(1, branch="part-1")})[0] == "a"
    for other in ({"repos": ["another"]}, {"own": False}, {"finished": True}):
        assert hears({"a": person(1, branch="part-1", **other)})[0] == "", other


def test_whoever_has_the_checkout_knows_the_project(
    one: Machine, hub: Hub, another: Callable[[str], Machine]
) -> None:
    """Two machines have the same account, and the one that asks later has never seen the repository."""
    two = another("two")
    on_github(one)
    on_github(two, "ours/other")
    one.thread("alpha")
    one.thread("heir", branch="part-1")
    two.thread("beta")
    one.look()
    two.look()
    hub.says(due())
    asks(one)
    time.sleep(0.02)
    asks(two)
    assert not kept(two)["of"][0]["id"] and kept(two)["of"][0]["asked"] > kept(one)["of"][0]["asked"]  # fmt: skip
    one.meets(two)
    one.look(time.time() + 90)
    assert "/pull/1 " in shown(one) and "The pull request of your branch" in one.told("heir")  # fmt: skip


class Mark(type(Path())):
    """A mark with the time of the test, and not with that of the disk."""

    def touch(self, *_: Any, **__: Any) -> None:
        self.write_text("")
        os.utime(self, (time.time(), time.time()))


@pytest.mark.parametrize("hours", [1, 5, 14, 23])
def test_it_is_said_every_day_whenever_the_thread_reads_it(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch, hours: int
) -> None:
    """Most read it many hours after GitHub was asked. The day after it is said again, and never twice in one day."""
    on_github(one)
    one.thread("alpha", **links(1))
    one.look()
    real, later = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + later[0])

    def mark(state: Path, _: str) -> Path:
        return Mark(state / "mark")

    monkeypatch.setattr(neighbours, "_read", mark)
    reads = list[float]()
    for day in range(3):
        # GitHub is asked at the beginning of the day, and the thread works for one hour of it.
        for hour in (0.1, hours, hours + 0.9):
            later[0] = (24 * day + hour) * HOUR
            hub.says(due())
            asks(one)
            one.look()
            if hour > 0.1 and one.told("alpha"):
                reads.append(24 * day + hour)
    assert reads == [hours + 24 * day for day in range(3)]
    if hours == 23:
        # Whoever works through the night has read the one of yesterday an hour ago, and today's waits until evening.
        for hour, says in ((24 * 3 + 0.1, False), (24 * 3 + 20, True)):
            later[0] = hour * HOUR
            hub.says(due())
            asks(one)
            one.look()
            assert bool(one.told("alpha")) is says, hour


def test_a_project_that_is_switched_off_is_left_out_whoever_asks(
    one: Machine, hub: Hub
) -> None:
    """Another project has the same account."""
    on_github(one)
    off = one.home / "off"
    one.git("clone", "-q", str(one.root), str(off))
    one.git("remote", "add", "hub", "git@github.com:client/off.git", at=off)
    one.sql("INSERT INTO projection_projects VALUES('off', 'Off', ?, NULL, NULL)", str(off))  # fmt: skip
    one.here()
    assert not harness_cli.main(["radar", "--workspace", str(off), "config", "--disable"])  # fmt: skip
    one.thread("alpha")
    one.look()
    hub.says(due(1), due(2, repo="client/off"), due(3, repo="client/unknown"))
    asks(one)
    assert [row["title"] for row in kept(one)["of"]] == ["Part 1", "Part 3"]
    assert "of no project here: 1" in shown(one)
    assert listed(one, off)[:1] == ["GitHub is not asked for this project, because it is switched off."]  # fmt: skip


def test_a_project_that_nobody_can_read_holds_up_none_of_the_others(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    one.thread("alpha")
    one.look()
    broken = one.home / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nonexistent/x\n")
    hub.says(due(1), due(2, body="on hold until 2099-01-01"))
    with neighbours.writing(one.config.state) as db:
        gits = migration_view.kept(db, "offer")["offer"]["ids"]
    said, _ = pulls_ask.ask(gits, {}, time.time(), [str(broken)])
    assert [row["title"] for row in said["of"]] == ["Part 1"]
    # One of ours says why it is missing, and is not taken for one that has nothing there.
    with monkeypatch.context() as patch:
        patch.setattr(pulls_ask, "names", raising(HarnessError("leak_git_failed")))
        said, _ = pulls_ask.ask(gits, {}, time.time())
    assert [*said["lacks"].values()] == ["Git could not read its remotes"]
    assert not said["only_here"]
    asks(one)
    # Whatever nobody has thought of is named as well, and what was known goes on.
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3 * DAY)
    monkeypatch.setattr(pulls_ask, "ask", raising(ZeroDivisionError()))
    asks(one)
    text = shown(one)
    assert "are not looked at: it went wrong (ZeroDivisionError) on" in text
    assert "/pull/1 " in text and "seen 3 days ago" in text and "on hold: 1" in text


def test_a_thread_in_another_form_stops_nothing(one: Machine, hub: Hub) -> None:
    on_github(one)
    wrong: list[Any] = [None, 7, {"url": None}, {"url": 1, "snapshot": [1]}]
    url = "https://github.com/OURS/Project/pull/1"
    one.thread("alpha", pullRequests=[*wrong, {"url": url, "snapshot": "x"}], branchPullRequest=[1])  # fmt: skip
    one.look()
    hub.says(due())
    asks(one)
    assert "Your pull request" in one.told("alpha"), "big letters are the same"


def test_no_name_goes_to_another_project(one: Machine, hub: Hub) -> None:
    on_github(one)
    one.thread("alpha")
    one.look()
    hub.says(due(1), due(2, repo="client/secret"), due(3, repo="client/held", body="on hold until 2099-01-01"))  # fmt: skip
    asks(one)
    text = shown(one)
    assert "/pull/1 " in text and "client" not in text and "Part 2" not in text
    assert "in repositories of no project here: 1" in text and "on hold" not in text
    elsewhere = one.home / "elsewhere"
    one.git("clone", "-q", str(one.root), str(elsewhere))
    assert "Part" not in shown(one, elsewhere)
    assert "Part" not in json.dumps(one.seen("alpha"))


def test_the_brief_has_it_in_the_main_folder_and_once_a_day(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    at = one.thread("alpha", **links(1))
    one.look()
    hub.says(*(due(n) for n in range(1, 6)))
    asks(one)

    def brief(ws: Path, me: str, advisory: bool = True) -> str:
        return radar.build_brief(one.config, ws, self_thread=me, advisory=advisory)[0]

    first = brief(one.root, "mcp:lead")
    assert first.count("Forgotten pull request: ") == 3
    assert "2 more forgotten pull requests" in first
    second = brief(one.root, "mcp:lead")
    assert second.count("Forgotten pull request: ") == 2, "those that it lacked"
    assert "orgotten pull request" not in brief(one.root, "mcp:lead")
    assert "orgotten pull request" in brief(one.root, "mcp:other"), "of each thread"
    assert "orgotten pull request" not in brief(at, "mcp:beta"), "in a worktree"
    # Whoever asks for it always gets it.
    for _ in range(2):
        assert "orgotten pull request" in brief(one.root, "mcp:lead", advisory=False)
    # A thread in the main folder that hears of its own is not told twice.
    assert "/pull/1 " not in brief(one.root, "mcp:alpha")
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + DAY)
    assert "orgotten pull request" in brief(one.root, "mcp:lead")


def test_the_very_old_ones_stand_in_one_line(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the first day there can be many, and nobody does something about each of them."""
    on_github(one)
    one.thread("alpha", **links(1, 2, 3))
    one.look()
    made = iso(time.time() - 300 * DAY)
    days = {1: 7, 2: 64, 3: 269, 4: 167}
    hub.says(*(due(n, ago=ago * DAY, createdAt=made) for n, ago in days.items()))
    asks(one)
    all_ = "3 forgotten pull requests are older than 60 days: `harness radar pulls`."
    text = shown(one)
    assert "Forgotten pull requests: 1\n" in text and all_ in text
    assert "/pull/1 " in text and "/pull/3 " not in text
    first, second = one.told("alpha").splitlines()
    assert "/pull/1 " in first and second.startswith("2 forgotten pull requests of yours are older")  # fmt: skip

    def brief() -> str:
        me = "mcp:lead"
        return radar.build_brief(one.config, one.root, self_thread=me, advisory=True)[0]

    assert all_ in (said := brief()) and said.count("Forgotten pull request: ") == 1
    assert "orgotten pull request" not in brief(), "once a day, as the others"
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + DAY)
    assert all_ in brief()
    found = pulls.of_project(one.config.state, one.root)
    listing = "\n".join(pulls.listing(found, time.time()))
    assert all(f"/pull/{n} " in listing for n in days)
    old = pull(ago=20 * DAY, createdAt=iso(NOW - 90 * DAY), **BAD)
    for rule, said_ in (({}, 0), ({"old_days": 15}, 15)):
        row, _ = pulls_ask.judge(old, "me", pulls.validate(rule), NOW)
        assert row and row["old"] == said_


def test_somebody_can_say_once_to_leave_one_alone(
    one: Machine,
    hub: Hub,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It holds on all machines and is said to nobody else. GitHub never hears of it."""
    two = another("two")
    on_github(one)
    one.thread("alpha")
    two.thread("beta", **links(1, 2, 3))
    one.look()
    hub.says(due(1), due(2), due(3))
    asks(one)
    hub.asked()
    url = "https://github.com/ours/project/pull/"

    def run(*args: str) -> str:
        one.here()
        command = ["radar", "--workspace", str(one.root), "pulls", *args]
        assert not harness_cli.main(command)
        return capsys.readouterr().out

    assert run().count("  * ") == 3
    day = date.today() + timedelta(9)
    said = run("leave", f"{url}1", "--until", day.isoformat())
    # At once, also before anybody has looked again.
    assert f'{url}1 "Part 1" is left alone until {day}.' in said
    run("leave", f"{url}2", f"{url}3", "--for-good")
    assert "Forgotten pull requests" not in shown(one)
    assert "Pull requests left alone: 3" in shown(one)
    run("again", f"{url}3")
    one.look()
    one.meets(two)
    two.look(time.time() + 90)
    said = two.told("beta")
    assert "/pull/3 " in said and "/pull/1 " not in said and "/pull/2 " not in said
    assert not hub.asked()
    # Somebody on the other machine takes one back, and that is the last word on both.
    pulls.leave(two.config.state, [f"{url}2"], 0.0, time.time() + 1)
    two.look()
    one.meets(two)
    one.look(time.time() + 90)
    assert f"{url}2 " in shown(one) and "Pull requests left alone: 1" in shown(one)
    pulls.leave(one.config.state, [f"{url}2"], pulls.FOR_GOOD, time.time() + 2)
    # The list can be lost. What somebody has decided cannot be read anew from anywhere.
    neighbours.store(one.config.state).unlink()
    one.look()
    asks(one)
    assert "Pull requests left alone: 2" in shown(one)
    # The day is over for the one, and the other was for good.
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 11 * DAY)
    hub.says(due(1), due(2), due(3))
    asks(one)
    assert {row["url"][-1] for row in pulls.of_project(one.config.state, one.root)["rows"]} == {"1", "3"}  # fmt: skip


@pytest.mark.parametrize(
    "args",
    [
        ["leave", "https://github.com/ours/project/pull/9", "--for-good"],
        ["leave", "https://github.com/ours/project/pull/1", "--until", "soon"],
        ["leave", "https://github.com/ours/project/pull/1", "--until", "2026-01-01"],
        ["leave", "https://github.com/ours/project/pull/1", "--until", "4822-01-01"],
        ["leave", "https://github.com/ours/project/pull/1", "--until", "5200-01-01"],
        ["leave", "https://github.com/ours/project/pull/1", "--until", "9999-12-31"],
        ["leave", "https://github.com/ours/project/pull/1"],
        ["leave", "https://github.com/client/secret/pull/2", "--for-good"],
    ],
)
def test_what_cannot_be_meant_is_refused(
    one: Machine, hub: Hub, args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    on_github(one)
    one.thread("alpha")
    one.look()
    hub.says(due(1), due(2, repo="client/secret"))
    asks(one)
    command = ["radar", "--workspace", str(one.root), "pulls", *args]
    assert harness_cli.main(command) == 2
    assert "error: " in capsys.readouterr().err
    assert not pulls.left(one.config.state)


@pytest.mark.parametrize(
    "said", ["{", "[]", '{"x": 7}', '{"x": [1]}', '{"x": [NaN, 1]}', '{"x": [1, "2"]}']
)
def test_a_damaged_decision_is_named_and_nobody_writes_over_it(
    one: Machine, hub: Hub, said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    on_github(one)
    one.thread("alpha")
    state = one.config.state
    at = pulls.left_file(state)
    pulls.leave(state, ["x"], pulls.FOR_GOOD, time.time())
    at.write_text(said)
    one.look()
    hub.says(due())
    asks(one)
    [here] = one.seen("alpha")["machines"]
    assert "could not read which pull requests are to be left alone" in here["unread"]
    # Nothing is hidden because of it.
    assert "/pull/1 " in shown(one)
    assert f"Which ones are to be left alone cannot be read: {at}" in shown(one)
    one.here()
    url = "https://github.com/ours/project/pull/1"
    command = ["radar", "--workspace", str(one.root), "pulls", "leave", url]
    assert harness_cli.main([*command, "--for-good"]) == 2
    assert f"{at} is damaged" in capsys.readouterr().err and at.read_text() == said


def test_what_comes_back_is_there_at_once_and_is_told(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between two looks somebody takes it back, or the day is over."""
    on_github(one)
    one.thread("alpha", **links(1, 2))
    one.look()
    hub.says(due(1), due(2))
    asks(one)
    state, real = one.config.state, time.time
    urls = [f"https://github.com/ours/project/pull/{n}" for n in (1, 2)]

    def brief() -> str:
        me = "mcp:lead"
        return radar.build_brief(one.config, one.root, self_thread=me, advisory=False)[0]  # fmt: skip

    pulls.leave(state, urls, pulls.FOR_GOOD, time.time())
    one.look(time.time() + 45)
    assert not neighbours.lying(state), "what lay ready has gone away unread"
    pulls.leave(state, urls, 0.0, time.time())
    for text in (shown(one), brief(), "\n".join(listed(one))):
        assert text.count('Its thread hears of it: "The work of alpha"') == 2
    one.look(time.time() + 90)
    assert neighbours.lying(state), "and none of it was read"
    pulls.leave(state, urls[:1], time.time() + 3600, time.time())
    one.look(time.time() + 180)
    # Something else still lies ready for the same thread, and only that is read.
    assert "/pull/2 " in (said := one.told("alpha")) and "/pull/1 " not in said
    monkeypatch.setattr(time, "time", lambda: real() + 2 * 3600)
    assert brief().count("Its thread hears of it") == 2
    one.look()
    assert "/pull/1 " in (said := one.told("alpha")) and "/pull/2 " not in said


def test_a_day_is_the_same_one_in_every_country(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    one.thread("alpha")
    one.look()
    hub.says(due())
    asks(one)
    url = "https://github.com/ours/project/pull/1"
    try:
        for said, read in (
            ("UTC", "Asia/Kolkata"),
            ("Asia/Kolkata", "America/Lima"),
            ("America/Lima", "UTC"),
        ):
            monkeypatch.setenv("TZ", said)
            time.tzset()
            ends = pulls.end_of("2099-01-15")
            pulls.leave(one.config.state, [url], ends, time.time())
            monkeypatch.setenv("TZ", read)
            time.tzset()
            assert "is left alone until 2099-01-15." in "\n".join(listed(one))
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_slow_answer_of_github_holds_up_no_look(one: Machine, hub: Hub) -> None:
    """On a busy machine it takes most of a minute. Meanwhile, and at the end of its time, the process goes on looking."""
    at = one.thread("alpha")
    one.look()
    one.here()
    looks, answered = list[bool](), threading.Event()
    real = neighbours_look.look

    def look(*args: Any, **more: Any) -> bool:
        looks.append(answered.is_set())
        return real(*args, **more)

    def slow(*_: object) -> Any:
        # Somebody edits something, long after the process should have ended.
        time.sleep(0.8)
        neighbours.wants(one.config.state, str(at), time.time())
        until = time.monotonic() + 20
        while len(looks) < 2 and time.monotonic() < until:
            time.sleep(0.05)
        answered.set()
        return {"of": [], "holds": {}, "covered": {}, "lacks": {}, "more": 0}, False

    for name, value in (("STAYS_S", 0.2), ("LIFE_S", 0.5), ("PAUSE", 0), ("look", look)):  # fmt: skip
        one.patch.setattr(neighbours_look, name, value)
    one.patch.setattr(pulls_ask, "ask", slow)
    one.patch.setattr(os, "nice", int)
    neighbours.wants(one.config.state, str(at), time.time())
    neighbours_look.reader()
    # It would end whatever runs after this one.
    signal.alarm(0)
    assert looks[:2] == [False, False]


def test_the_command_shows_it(
    one: Machine, hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    on_github(one)
    one.thread("alpha")
    one.look()
    hub.says(due(1, title='A "title"\n`run this`'), due(2, body="on hold until 2099-01-01"))  # fmt: skip
    asks(one)
    assert not harness_cli.main(["radar", "--workspace", str(one.root)])
    text = capsys.readouterr().out
    assert "Forgotten pull requests: 1" in text and "Pull requests on hold: 1" in text
    assert "`run this`" not in text and "\"A 'title' 'run this'\"" in text
    assert not harness_cli.main(["radar", "--json", "--workspace", str(one.root)])
    assert json.loads(capsys.readouterr().out)["pull_requests"]["hold"] == 1


def test_none_of_the_repositories_is_missing_without_a_word(
    one: Machine, hub: Hub
) -> None:
    """In one project: two checkouts of the same one, one that is only here, one without a commit, one that is refused."""
    top = one.home / "several"
    top.mkdir()
    for name in ("app", "app-2", "mirror", "apart"):
        one.git("clone", "-q", str(one.root), str(top / name))
    for name in ("mirror", "apart"):
        one.git("commit", "-q", "--amend", "--allow-empty", "-m", name, at=top / name)
        one.git("checkout", "-q", "--orphan", "x", at=top / name)
        one.git("commit", "-q", "--allow-empty", "-m", name, at=top / name)
        one.git("branch", "-q", "-D", "main", at=top / name)
    one.git("init", "-q", str(top / "new"))
    for name in ("app", "app-2", "apart"):
        one.git("remote", "add", "hub", f"git@github.com:ours/{name[:3]}.git", at=top / name)  # fmt: skip
    one.sql("INSERT INTO projection_projects VALUES('s', 'Several', ?, NULL, NULL)", str(top))  # fmt: skip
    one.thread("alpha")
    one.look()
    hub.says(**{str(top / "apart"): {"code": 4}})
    # Nobody has asked, and what can be known without that is said.
    no_commit = "Not asked for, because there is no commit yet: new."
    assert listed(one, top) == [
        "GitHub has not been asked yet for apart, app (also in app-2), mirror.",
        no_commit,
    ]
    asks(one)
    first, *more, refused = listed(one, top)
    assert re.fullmatch(r"GitHub was asked .* ago for app \(also in app-2\)\.", first)
    assert more == [
        "Not asked for, because there was no remote on GitHub 0 min ago: mirror.",
        no_commit,
        "No pull request of ours is forgotten.",
    ]
    why = "Pull requests of apart are not looked at: gh is not signed in for it on "
    assert refused.startswith(why)
    # Nobody could look, so nobody says that all is well.
    assert listed(one, top / "mirror") == more[:1]
    # One that has only come since.
    one.git("init", "-q", str(top / "later"))
    one.git("commit", "-q", "--allow-empty", "-m", "later", at=top / "later")
    one.look(time.time() + 90)
    assert "GitHub has not been asked yet for later." in listed(one, top)
    assert "No repository of a project in T3 is known here." in listed(one, one.home / "elsewhere")  # fmt: skip


def test_what_was_so_yesterday_is_not_said_of_today(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reasons are those of the last question, and since then somebody has gone on."""
    fresh = one.home / "fresh"
    one.git("init", "-q", str(fresh))
    one.thread("alpha")
    for name, at in (("f", fresh), ("s", one.home / "several")):
        at.mkdir(exist_ok=True)
        one.sql("INSERT INTO projection_projects VALUES(?, ?, ?, NULL, NULL)", name, name, str(at))  # fmt: skip
    mirror = one.home / "several/mirror"
    one.git("clone", "-q", str(one.root), str(mirror))
    asks(one)
    asks(one)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 5 * HOUR)
    old = "Not asked for, because there was no remote on GitHub 5 h ago: mirror."
    assert listed(one, mirror.parent) == [old]
    assert "there is no commit yet: fresh" in listed(one, fresh)[0]
    one.git("commit", "-q", "--allow-empty", "-m", "first", at=fresh)
    one.git("clone", "-q", str(one.root), str(mirror.with_name("new")))
    one.look(time.time() + 90)
    assert listed(one, fresh) == ["GitHub has not been asked yet for fresh."]
    # One of the two can be asked for, as far as anybody knows.
    yet = "GitHub has not been asked yet for mirror (also in new)."
    assert listed(one, mirror.parent) == [yet]


def test_an_answer_without_anything_wrong_is_an_answer(one: Machine, hub: Hub) -> None:
    """On the first day, before any was ever forgotten or refused."""
    off = one.home / "off"
    one.git("clone", "-q", str(one.root), str(off))
    one.sql("INSERT INTO projection_projects VALUES('off', 'Off', ?, NULL, NULL)", str(off))  # fmt: skip
    one.here()
    assert not harness_cli.main(["radar", "--workspace", str(off), "config", "--disable"])  # fmt: skip
    one.thread("alpha")
    assert listed(one) == ["GitHub has not been asked yet."], "nobody has looked"
    one.look()
    switched = "GitHub is not asked for this project, because it is switched off."
    assert listed(one, off) == [switched]
    on_github(one)
    hub.says(*(due(n, body="on hold until 2099-01-01") for n in (1, 2)))
    asks(one)
    assert listed(one) == [
        "GitHub was asked 0 min ago for project.",
        "No pull request of ours is forgotten.",
        "Pull requests on hold: 2",
    ]
    assert shown(one) == "Pull requests on hold: 2" and listed(one, off) == [switched]


def test_a_repository_that_git_cannot_read_is_named(one: Machine, hub: Hub) -> None:
    on_github(one)
    one.thread("alpha")
    top = one.home / "several"
    top.mkdir()
    one.git("clone", "-q", str(one.root), str(top / "broken"))
    shutil.rmtree(top / "broken/.git/objects")
    (top / "broken/.git/objects").mkdir()
    one.sql("INSERT INTO projection_projects VALUES('s', 'Several', ?, NULL, NULL)", str(top))  # fmt: skip
    one.look()
    asks(one)
    assert listed(one, top) == ["Not asked for, because Git cannot read it: broken."]


def test_a_list_that_cannot_be_read_is_no_answer(
    one: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    one.thread("alpha")
    one.look()
    busy = sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(neighbours, "opened", raising(busy))
    [said] = listed(one)
    assert "is busy" in said and not shown(one)
    one.here()
    url = "https://github.com/ours/project/pull/1"
    command = ["radar", "--workspace", str(one.root), "pulls", "again", url]
    assert harness_cli.main(command) == 2 and "is busy" in capsys.readouterr().err


def test_what_comes_from_another_machine_goes_through_the_door() -> None:
    row = {
        **dict(url="https://github.com/a/b/pull/1", repo="a/b", title="x", branch="y"),
        **dict(id="i", why=["red"], since=1.0, asked=2.0, date=False, old=0),
    }
    whole: dict[str, Any] = {"of": [row], "more": 0}
    whole |= {"holds": {}, "covered": {}, "lacks": {}}
    keys = "threads moved heard lines offer whose pulls linked left".split()
    about: dict[str, Any] = {**{key: {} for key in keys}, "unread": [], "trouble": ""}

    def through(**more: Any) -> Any:
        return neighbours_list.plain("threads", {**about, **more})

    assert through(pulls=whole)["pulls"] == whole
    evil = 'https://github.com/a/b/pull/1" `run`', "javascript:x", None, 7
    others = "https://github.corp.example/a/b/pull/1"
    for wrong in (
        *({"url": url} for url in (*evil, others)),
        *({"why": why_} for why_ in ([], ["<b>"], None)),
        {"since": "x"},
    ):
        # That one goes, and all others stay.
        said = through(pulls={**whole, "of": [{**row, **wrong}, None, row]})
        assert said["pulls"] == whole, wrong
    newer = {**row, "why": ["from tomorrow", "red"], "more": 1}
    assert through(pulls={**whole, "of": [newer]})["pulls"] == whole
    assert through(pulls={**whole, "more": -1})["pulls"] == {}
    address = str(row["url"])
    ways = {address: [["m\tt", "thread"], ["m\tu", "?"]]}
    said = through(linked={"to": ways, "over": {}})["linked"]["to"]
    assert said[address] == [["m\tt", "thread"], ["m\tu", "parent"]]
    mixed = {"to": {"x": [], address: [["m\tt", "thread"], 5]}, "over": {"y": 1}}
    assert through(linked=mixed)["linked"] == {
        "to": {address: [["m\tt", "thread"]]},
        "over": {},
    }
    assert through(linked={"to": 1})["linked"] == {}
    assert through(left={address: [5, 1.0]})["left"] == {address: [5, 1.0]}
    other = f"{address}2"
    for wrong in ({"x": [1, 2]}, {other: [1]}, {other: "x"}, {other: [1e12, 1]}):
        assert through(left={**wrong, address: [5, 1]})["left"] == {address: [5, 1]}
    assert through(left=[1])["left"] == {}
    # A harness that does not know these yet says nothing of them.
    del about["pulls"], about["linked"], about["left"]
    assert through()["pulls"] == {}


def test_a_thousand_cost_no_more_questions_and_no_more_lines(
    one: Machine, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_github(one)
    one.thread("alpha", **links(*range(200)))
    one.look()
    counts: list[tuple[int, int]] = []
    real, at = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + at[0])
    for many in (4, 200):
        at[0] += DAY + 60
        hub.says(*(due(n) for n in range(many)), size=200)
        asks(one)
        asked: list[str] = []
        with neighbours.writing(one.config.state) as db:
            db.set_trace_callback(asked.append)
            neighbours_list.compare(db, one.config.state, one.id, time.time())
            db.set_trace_callback(None)
        # Rows are written with one statement for all of them.
        counts.append((len(hub.asked()), len({line.split("(")[0] for line in asked})))
        assert len(one.told("alpha").splitlines()) == pulls.MOST + 1
    assert counts[0] == counts[1]


def test_the_process_that_stays_asks_beside_its_looks(one: Machine, hub: Hub) -> None:
    on_github(one)
    at = one.thread("alpha", **links(1))
    one.look()
    hub.says(due())
    one.here()
    one.patch.setattr(neighbours_look, "STAYS_S", 0.5)
    one.patch.setattr(neighbours_look, "PAUSE", 0)

    def nothing(_: int) -> int:
        return 0

    one.patch.setattr(os, "nice", nothing)
    neighbours.wants(one.config.state, str(at), time.time())
    began: list[int] = []
    one.patch.setattr(neighbours, "begin", lambda: began.append(1))
    neighbours_look.reader()
    # It would end whatever runs after this one.
    signal.alarm(0)
    # Either it has still looked itself, or the next one begins and does.
    if began:
        one.look()
    assert len(hub.asked()) == 2 and "has conflicts" in one.told("alpha")
