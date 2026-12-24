"""Our own open pull requests, asked of GitHub once a day, and which of them somebody has forgotten.

Asked is with plain `gh` from inside each checkout that is known here. It uses the account that belongs to that checkout:
nothing here chooses one, reads a token or keeps the name of an account. Each account is asked once, and only for the open
pull requests that it has opened itself. Nothing is ever written there."""

import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Final

from harness_core import migration_view, neighbours, own_changes, paths, pulls
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.neighbours_list import keep

DAY_S: Final = 86_400
UNKNOWN_S: Final = 300
"""GitHub works out whether there are conflicts only once somebody asks. So it is asked a second time, and no third."""
ANSWER_S: Final = 20
ALL_S: Final = 75
"""How long GitHub may take for one question, and for all of one day."""
OFTEN_S: Final = 60
PAGES: Final = 4
LARGEST: Final = 32 << 20
# A thread can have a sign-in of its own in its environment, and it is the one that has started this process. Without these
# the checkout decides again. Nobody looks at what is in them.
_ITS_OWN: Final = frozenset(
    "GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN GH_CONFIG_DIR GH_HOST GH_REPO".split()
)
_CALM: Final = {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
_OPEN: Final = """query($after: String) { viewer { login
  pullRequests(states: OPEN, first: 50, after: $after, orderBy: {field: CREATED_AT, direction: ASC}) {
    totalCount pageInfo { hasNextPage endCursor }
    nodes {
      number url title body isDraft createdAt mergeable reviewDecision headRefName
      repository { nameWithOwner viewerPermission } headRepository { nameWithOwner }
      labels(first: 20) { nodes { name } } reviewRequests { totalCount }
      commits(last: 10) { nodes { commit { committedDate author { user { login } } } } }
      comments(last: 20) { totalCount nodes { createdAt viewerDidAuthor } }
      reviews(last: 20) { totalCount nodes { createdAt viewerDidAuthor } }
      statusCheckRollup { state contexts(first: 50) { totalCount
        nodes { __typename ... on CheckRun { conclusion } ... on StatusContext { state } } } }
    } } } }"""
# How a repository is called on GitHub, from the address of a remote. With several accounts the host can have an alias.
_REMOTE: Final = re.compile(
    r"(?:[a-z+]+://)?(?:[^@/]+@)?[\w.-]*github[\w.-]*(?::\d+/|[:/])/*([\w.-]+/[\w.-]+?)(?:\.git)?/?",
    re.IGNORECASE,
)
_RED: Final = frozenset(("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"))
_HOLD: Final = re.compile(r"\bon[ -]hold until\b[\s:*_`]*(\S*)", re.IGNORECASE)
_LABELS: Final = frozenset(("on hold", "on-hold"))
_WRITES: Final = frozenset(("ADMIN", "MAINTAIN", "WRITE"))


class _Cannot(Exception):
    """This checkout cannot be asked for, today or tomorrow, until a person does something."""


class _Silent(Exception):
    """GitHub has not answered, or not with what was asked."""


def _gh(at: Path, query: str, *more: str) -> Row:
    """One question, from inside a checkout. What `gh` says of a failure is shown to nobody: it can name an account."""
    env = {name: said for name, said in os.environ.items() if name not in _ITS_OWN}
    try:
        with subprocess.Popen(
            ["gh", "api", "graphql", "-f", f"query={query}", *more],
            cwd=at,
            env=env | _CALM,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc:
            try:
                out, _ = proc.communicate(timeout=ANSWER_S)
            except BaseException:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                raise
    except FileNotFoundError:
        if at.is_dir():
            raise _Cannot("there is no gh") from None
        raise _Silent from None
    except OSError, subprocess.TimeoutExpired:
        raise _Silent from None
    if proc.returncode == 4:
        raise _Cannot("gh is not signed in for it")
    try:
        if len(out) > LARGEST:
            raise ValueError
        said: Row = json.loads(out)["data"]
        # For a part that it may not say, a repository for example, `gh` fails and prints all the others.
        if not said["viewer"]["login"]:
            raise ValueError
    except ValueError, KeyError, TypeError:
        raise _Silent from None
    return said


def _who(at: Path, its: Collection[str]) -> tuple[str, set[str]]:
    """The account that belongs here, and what GitHub calls the repositories today. One that has moved to another owner is
    still found by the old name, which is the one that a checkout has."""
    parts = (name.split("/") for name in sorted(its))
    asked = " ".join(
        f'r{n}: repository(owner: "{owner}", name: "{name}") {{ nameWithOwner }}'
        for n, (owner, name) in enumerate(parts)
    )
    said = _gh(at, f"query {{ viewer {{ login }} {asked} }}")
    now = {
        str(one["nameWithOwner"]).lower()
        for key, one in said.items()
        if key != "viewer" and one
    }
    return str(said["viewer"]["login"]), now


def _all(at: Path) -> tuple[list[Row], int]:
    """The open pull requests of the account that belongs here, and how many more there are than anybody looks at."""
    found: list[Row] = []
    after = list[str]()
    said: Row = {}
    for _ in range(PAGES):
        said = _gh(at, _OPEN, *after)["viewer"]["pullRequests"]
        found += filter(None, said["nodes"])
        if not said["pageInfo"]["hasNextPage"]:
            return found, 0
        after = ["-f", f"after={said['pageInfo']['endCursor']}"]
    return found, max(0, said["totalCount"] - len(found))


def names(at: Path) -> set[str]:
    """What a repository is called on GitHub, by its remotes. None if it is not there."""
    try:
        raw = own_changes.ask(at, "config", "--get-regexp", r"^remote\..*\.url$")
    except HarnessError:
        return set()
    urls = (line.partition(" ")[2] for line in raw.splitlines())
    return {name[1].lower() for url in urls if (name := _REMOTE.fullmatch(url))}


def _when(text: object) -> float:
    return datetime.fromisoformat(str(text)).timestamp()


def _ours(node: Row, login: str) -> float:
    """When we did something about it last: a commit, a comment or a review. What others do, a label for example, does not
    count, and GitHub's own time of the last change counts that as well."""
    times = [_when(node["createdAt"])]
    for one in node["commits"]["nodes"]:
        author: Row = one["commit"]["author"] or {}
        user: Row = author.get("user") or {"login": login}
        # A commit without an account is by whoever has pushed, and that is most often one of us.
        if user["login"] == login:
            times.append(_when(one["commit"]["committedDate"]))
    for kind in ("comments", "reviews"):
        said = node[kind]["nodes"]
        mine = [_when(one["createdAt"]) for one in said if one["viewerDidAuthor"]]
        if not mine and node[kind]["totalCount"] > len(said):
            # Ours may stand before the ones that were read. Then nobody says more than what is certain.
            mine = [min(_when(one["createdAt"]) for one in said)]
        times += mine
    return max(times)


def hold(text: str, labels: Iterable[str]) -> tuple[float, bool]:
    """Until when a pull request is meant to lie, by what it says itself, and whether a date in it cannot be read. That one
    counts for nothing, or a typing mistake would hide it for ever."""
    if any(label.strip().lower() in _LABELS for label in labels):
        return float("inf"), False
    ends, wrong = 0.0, False
    for said in _HOLD.findall(text):
        try:
            day = date.fromisoformat(said.rstrip(".,;:!)*_`"))
            # To the end of that day, where this machine is.
            end = datetime.combine(day + timedelta(1), datetime.min.time())
            ends = max(ends, end.timestamp())
        except ValueError, OverflowError, OSError:
            wrong = True
    return ends, wrong and not ends


def _red(node: Row) -> bool:
    """Whether a check has failed. One that a maintainer has to release first has not, and none that was skipped."""
    if not (said := node["statusCheckRollup"]):
        return False
    of = said["contexts"]
    if any((one.get("conclusion") or one.get("state")) in _RED for one in of["nodes"]):
        return True
    return said["state"] in _RED and of["totalCount"] > len(of["nodes"])


def judge(node: Row, login: str, rule: Row, now: float) -> tuple[Row | None, bool]:
    """What is to be said of an open pull request of ours, if anything, and whether it is on hold."""
    until, wrong = hold(node["body"], [one["name"] for one in node["labels"]["nodes"]])
    if until > now:
        return None, True
    since = max(_ours(node, login), until)
    why: list[str] = []
    if node["mergeable"] == "CONFLICTING":
        why.append("conflicts")
    if _red(node):
        why.append("red")
    limit = rule["trouble_hours"] * 3600
    if not why:
        others = (
            node["reviewDecision"] == "REVIEW_REQUIRED"
            or node["reviewRequests"]["totalCount"]
            or node["repository"]["viewerPermission"] not in _WRITES
        )
        if node["isDraft"]:
            why = ["draft"]
        elif node["reviewDecision"] == "CHANGES_REQUESTED":
            why = ["changes"]
        else:
            why = ["review" if others else "ready"]
        limit = rule["review_days" if why == ["review"] else "quiet_days"] * DAY_S
    if now - since < limit:
        return None, False
    return {
        **{"url": node["url"], "repo": node["repository"]["nameWithOwner"]},
        **{"title": node["title"], "branch": node["headRefName"]},
        **{"why": why, "since": since, "asked": now, "date": wrong},
    }, False


def _rule(at: Path) -> Row:
    """The settings of a project. While they cannot be read, the usual ones hold."""
    from harness_core import workspace_policy

    with suppress(HarnessError, OSError, ValueError), workspace_policy.only_shows():
        return pulls.validate(workspace_policy.load_section(at, pulls.SECTION))
    return pulls.validate({})


def ask(gits: Mapping[str, str], last: Row, now: float) -> tuple[Row, bool]:
    """What is to be known of all of them. `gits` has the repositories of the projects here with what they are called in the
    list. And whether GitHub is still working out something."""
    ends = time.monotonic() + ALL_S
    known: dict[str, tuple[str, Path]] = {}
    asked: dict[str, float] = {}
    lacks: dict[str, str] = {}
    open_: list[tuple[Row, str]] = []
    accounts, more, silent = set[str](), 0, 0
    for git, id_ in sorted(gits.items()):
        at = Path(git).parent
        if Path(git).name != ".git" or not id_ or not (its := names(at)):
            continue
        known |= {name: (id_, at) for name in its - known.keys()}
        # Whoever is cut off or refused twice is not going to be answered today.
        if silent > 1 or time.monotonic() > ends:
            lacks.setdefault(id_, "GitHub has not answered")
            continue
        try:
            login, now_ = _who(at, its)
            known |= {name: (id_, at) for name in now_ - known.keys()}
            if login not in accounts:
                nodes, left = _all(at)
                accounts.add(login)
                open_ += [(node, login) for node in nodes]
                more += left
            asked[id_] = now
        except _Cannot as exc:
            lacks.setdefault(id_, str(exc))
        except _Silent, KeyError, TypeError:
            silent += 1
            lacks.setdefault(id_, "GitHub has not answered")
    found: list[Row] = []
    holds: dict[str, int] = {}
    rules: dict[Path, Row] = {}
    unknown = False
    for node, login in open_:
        with suppress(KeyError, TypeError, ValueError, AttributeError):
            unknown |= node["mergeable"] == "UNKNOWN"
            ways: list[Row] = [node["repository"], node["headRepository"] or {}]
            its = (known.get(str(one.get("nameWithOwner")).lower()) for one in ways)
            id_, at = next(filter(None, its), ("", Path()))
            if id_ and at not in rules:
                rules[at] = _rule(at)
            row, held = judge(node, login, rules.get(at) or pulls.validate({}), now)
            if held:
                holds[id_] = holds.get(id_, 0) + 1
            if row:
                found.append({**row, "id": id_})
    if silent:
        # What was known of those goes on, with the time at which it was seen.
        new = {row["url"] for row in found}
        found += [
            row
            for row in last.get("of", ())
            if row["id"] not in asked and row["url"] not in new
        ]
        holds = {**last.get("holds", {}), **holds}
        asked = {**last.get("covered", {}), **asked}
    lacks = {id_: why for id_, why in lacks.items() if id_ not in asked}
    said: Row = {"of": found, "holds": holds, "covered": asked, "lacks": lacks}
    return {**said, "more": more}, unknown


class Asker:
    """Asks beside the looks, so that none of them waits for GitHub."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.state = config.state
        self.pool = ThreadPoolExecutor(1)
        self.now: Future[None] | None = None
        self.next = 0.0

    def goes(self) -> None:
        """Begin if a day is over. That is written down first, so that whoever is ended meanwhile asks no more today."""
        if time.monotonic() < self.next or (self.now and not self.now.done()):
            return
        self.next = time.monotonic() + OFTEN_S
        now = time.time()
        with neighbours.writing(self.state) as db:
            kept = migration_view.kept(db, "offer", "pulls")
            gits: dict[str, str] = kept.get("offer", {}).get("ids", {})
            last: Row = kept.get("pulls", {})
            if not gits or not (second := due(last, now)):
                return
            keep(db, now, pulls={**last, "tried": now, "again": 0})
        self.now = self.pool.submit(self._asks, gits, last, now, second == "again")

    def _asks(
        self, gits: Mapping[str, str], last: Row, now: float, second: bool
    ) -> None:
        said, unknown = ask(gits, last, now)
        again = now + UNKNOWN_S if unknown and not second else 0
        tried = last["tried"] if second else now
        with neighbours.writing(self.state) as db:
            keep(db, time.time(), pulls={**said, "tried": tried, "again": again})
        # The next look says it to the others and to the threads here.
        neighbours.notes(self.state, str(Path.home()))

    def ends(self) -> None:
        self.pool.shutdown()


def due(last: Row, now: float) -> str:
    """Whether somebody is to ask now: for the day, or `again` for what was not worked out."""
    tried = last.get("tried", 0.0)
    if not 0 <= now - tried < DAY_S:
        return "day"
    return "again" if last.get("again") and now >= last["again"] else ""


def said(last: Row) -> Row:
    """What the other machines hear of it."""
    keys: Sequence[str] = ("of", "holds", "covered", "lacks", "more")
    return {key: last[key] for key in keys if key in last}


__all__ = ["Asker", "ask", "due", "hold", "judge", "names", "said"]
