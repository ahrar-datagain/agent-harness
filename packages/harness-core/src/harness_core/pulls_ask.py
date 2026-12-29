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
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Final

from harness_core import migration_view, neighbours, own_changes, paths, pulls
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.neighbours import Row
from harness_core.neighbours_list import keep

DAY_S: Final = 86_400
UNKNOWN_S: Final = 300
"""GitHub works out whether there are conflicts only once somebody asks. So it is asked a second time, and no third."""
ANSWER_S: Final = 20
ALL_S: Final = 120
"""How long GitHub may take for one question, and for all of one day. On a busy machine 29 questions, one after the other,
took between 42 seconds and more than 50."""
AT_ONCE: Final = 4
GOES_ON_S: Final = 7 * DAY_S
OFTEN_S: Final = 60
PAGES: Final = 4
LARGEST: Final = 32 << 20
_ITS_OWN: Final = frozenset(
    "GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN GH_CONFIG_DIR GH_HOST GH_REPO".split()
)
"""A thread's own sign-in, which nobody reads here. Without these the checkout decides again."""
_CALM: Final = {
    "GH_PROMPT_DISABLED": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GH_NO_UPDATE_NOTIFIER": "1",
}
_OPEN: Final = """query($after: String) { viewer { login
  pullRequests(states: OPEN, first: 50, after: $after, orderBy: {field: CREATED_AT, direction: ASC}) {
    totalCount pageInfo { hasNextPage endCursor }
    nodes {
      number url title body isDraft createdAt mergeable reviewDecision headRefName
      repository { nameWithOwner viewerPermission } headRepository { nameWithOwner }
      labels(first: 20) { nodes { name } } reviewRequests { totalCount }
      commits(last: 20) { totalCount
        nodes { commit { committedDate author { user { login } } committer { user { login } } } } }
      comments(last: 20) { totalCount nodes { createdAt viewerDidAuthor } }
      reviews(last: 20) { totalCount nodes { createdAt viewerDidAuthor } }
      statusCheckRollup { contexts(first: 100) {
        nodes { __typename ... on CheckRun { conclusion } ... on StatusContext { state } } } }
    } } } }"""
_REMOTE: Final = re.compile(
    r"(?:[a-z+]+://)?(?:[^@/]+@)?(?:[\w-]*github[\w-]*|(?:www\.|ssh\.)?github\.com(?:[-_][\w.-]*)?)(?::\d+/|[:/])/*([\w.-]+/[\w.-]+?)(?:\.git)?/?",
    re.IGNORECASE,
)
"""A repository's name in a remote. The host can have an alias. A company's GitHub is another one."""
_GREEN: Final = frozenset(("SUCCESS", "NEUTRAL", "SKIPPED"))
_AT_WORK: Final = frozenset(("", "PENDING", "EXPECTED"))
_RED: Final = frozenset(("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"))
_HOLD: Final = re.compile(r"\bon[ -]hold until\b[\s:*_`]*(\S*)", re.IGNORECASE)
_LABELS: Final = frozenset(("on hold", "on-hold"))
_WRITES: Final = frozenset(("ADMIN", "MAINTAIN", "WRITE"))


_NOTHING: Final = "GitHub has not answered"


class _Cannot(Exception):
    """This checkout cannot be asked for, today or tomorrow, until a person does something."""


class _Silent(Exception):
    """GitHub has not answered, or not with what was asked."""


def _surroundings() -> dict[str, str]:
    """Those of `gh` for the account that belongs to a checkout. A service has no `~/.local/bin` in its path, and what chooses it is there."""
    env = {name: said for name, said in os.environ.items() if name not in _ITS_OWN}
    return env | _CALM | {"PATH": f"{Path.home() / '.local/bin'}:{env.get('PATH', '')}"}


def _says(at: Path, *words: str) -> str | None:
    """What a program answers there, or None if it fails or takes too long. Why that was is shown to nobody: it can name an account."""
    with suppress(OSError, subprocess.SubprocessError):
        done = subprocess.run(words, cwd=at, env=_surroundings(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=ALL_S)  # fmt: skip
        return None if done.returncode else done.stdout
    return None


def fetched(at: Path, branch: str) -> bool:
    """Bring the newest of a branch from GitHub."""
    return _says(at, "git", "fetch", "-q", "--no-tags", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}") is not None  # fmt: skip


def into(at: Path, branch: str) -> dict[str, Row] | None:
    """Our last pull requests into this branch by the commit they end with, or None if GitHub doesn't answer."""
    said = _says(at, "gh", "pr", "list", "--state", "all", "--author", "@me", "--base", branch, "--json", "number,state,headRefOid,mergeable,mergeCommit,statusCheckRollup")  # fmt: skip
    return None if said is None else {one["headRefOid"]: one for one in reversed(json.loads(said))}  # fmt: skip


def checks(at: Path, pull: Row) -> tuple[list[str], bool]:
    """Which checks don't say yes, and whether all have spoken. The jobs of GitHub Actions can begin some seconds after another check is
    done, and before that only their suite is there. Other programs can have one that never begins."""
    said = {one.get("name") or one["context"]: one.get("conclusion") or one.get("state") or "" for one in pull["statusCheckRollup"]}  # fmt: skip
    red = [name for name, its in said.items() if its not in (*_GREEN, *_AT_WORK)]
    if red or not said or not _GREEN.issuperset(said.values()):
        return red, False
    ask = '[.check_suites[] | select(.app.slug == "github-actions") | .status == "completed"] | all'
    return [], (_says(at, "gh", "api", f"repos/{{owner}}/{{repo}}/commits/{pull['headRefOid']}/check-suites", "--jq", ask) or "").strip() == "true"  # fmt: skip


def squash(at: Path, pull: Row) -> bool:
    """Merge it as a single commit, if it still ends with the same one. False if GitHub doesn't, or doesn't say so in time."""
    return _says(at, "gh", "pr", "merge", str(pull["number"]), "--squash", "--match-head-commit", pull["headRefOid"]) is not None  # fmt: skip


def _gh(at: Path, query: str, *more: str) -> Row:
    """One question, from inside a checkout. What `gh` says of a failure is shown to nobody: it can name an account. For a part
    that it may not say, a repository for example, it fails and prints all the others."""
    try:
        with subprocess.Popen(
            ["gh", "api", "graphql", "-f", f"query={query}", *more],
            cwd=at,
            env=_surroundings(),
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
    """What a repository is called on GitHub, by its remotes. None if it is not there. That Git could not say it is something
    else, and is no answer."""
    asked = "config", "--get-regexp", r"^remote\..*\.url$"
    raw = os.fsdecode(repository.git(at, *asked, missing=True))
    urls = (line.partition(" ")[2] for line in raw.splitlines())
    return {name[1].lower() for url in urls if (name := _REMOTE.fullmatch(url))}


def _when(text: object) -> float:
    return datetime.fromisoformat(str(text)).timestamp()


def _nodes(node: Row, kind: str) -> list[Row]:
    """GitHub may leave out any of them, or all."""
    of: Row = node.get(kind) or {}
    many: list[Row | None] = of.get("nodes") or []
    return [one for one in many if one]


def _ours(node: Row, login: str) -> float:
    """When we did something about it last: a commit, a comment or a review. What others do, a label for example, does not
    count, and GitHub's own time of the last change counts that as well. If ours may stand before the ones that were read,
    nobody says more than what is certain."""

    def made(commit: Row) -> bool:
        """Whoever puts the commit of somebody else on the branch has done it as well. One without an account is by whoever
        has pushed, and that is most often one of us."""
        by: list[Row] = [commit["author"] or {}, commit["committer"] or {}]
        users: list[Row] = [one["user"] for one in by if one.get("user")]
        return not users or login.lower() in [
            str(one["login"]).lower() for one in users
        ]

    commits: list[Row] = [one["commit"] for one in _nodes(node, "commits")]
    all_ = {
        "commits": [(_when(one["committedDate"]), made(one)) for one in commits],
        **{
            kind: [
                (_when(one["createdAt"]), bool(one["viewerDidAuthor"]))
                for one in _nodes(node, kind)
            ]
            for kind in ("comments", "reviews")
        },
    }
    times = [_when(node["createdAt"])]
    for kind, said in all_.items():
        mine = [when for when, ours in said if ours]
        if not mine and said and node[kind]["totalCount"] > len(said):
            mine = [min(when for when, _ in said)]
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
            ends = max(ends, pulls.end_of(said.rstrip(".,;:!)*_`")))
        except ValueError:
            wrong = True
    return ends, wrong and not ends


def _red(node: Row) -> bool:
    """Whether a check has failed. One that a maintainer has to release first has not, and none that was skipped. GitHub
    calls all of them together failed for one that was only called off, so each is looked at for itself."""
    checks = _nodes(node["statusCheckRollup"] or {}, "contexts")
    return any((one.get("conclusion") or one.get("state")) in _RED for one in checks)


def judge(node: Row, login: str, rule: Row, now: float) -> tuple[Row | None, bool]:
    """What is to be said of an open pull request of ours, if anything, and whether it is on hold."""
    labels = [one["name"] for one in _nodes(node, "labels")]
    until, wrong = hold(node["body"] or "", labels)
    reviews: Row = node["reviewRequests"] or {}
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
            or reviews.get("totalCount")
            or node["repository"]["viewerPermission"] not in _WRITES
        )
        if node["isDraft"]:
            why = ["draft"]
        elif node["reviewDecision"] == "CHANGES_REQUESTED":
            why = ["changes"]
        elif others:
            why = ["approved" if node["reviewDecision"] == "APPROVED" else "review"]
        else:
            why = ["ready"]
        waits = why[0] in pulls.OTHERS
        limit = rule["review_days" if waits else "quiet_days"] * DAY_S
    if now - since < limit:
        return None, False
    return {
        **{"url": node["url"], "repo": node["repository"]["nameWithOwner"]},
        **{"title": node["title"], "branch": node["headRefName"]},
        **{"why": why, "since": since, "asked": now, "date": wrong},
        "old": rule["old_days"] if now - since >= rule["old_days"] * DAY_S else 0,
    }, False


def _rule(at: Path) -> Row:
    """The settings of a project. While they cannot be read, the usual ones hold."""
    from harness_core import workspace_policy

    with suppress(HarnessError, OSError, ValueError), workspace_policy.only_shows():
        return pulls.validate(workspace_policy.load_section(at, pulls.SECTION))
    return pulls.validate({})


def ask(
    gits: Mapping[str, str], last: Row, now: float, off: Collection[str] = ()
) -> tuple[Row, bool]:
    """What is to be known of all of them. `gits` has the repositories of the projects here with what they are called in the
    list, and `off` the folders of those that somebody has switched off. And whether GitHub is still working out something.
    Those without a name on GitHub are named too, so nobody has to wonder where they are. The account of one that is switched
    off may be asked for another project, so its names are hidden. One that can't be read holds up none of the others: nothing
    of it is known, so nothing of it is said. Each account is asked once, from the first checkout that it belongs to. Of a form
    that nobody has thought of only the number is said."""
    ends = time.monotonic() + ALL_S
    known: dict[str, tuple[str, Path]] = {}
    places: list[tuple[str, Path, set[str]]] = []
    lacks: dict[str, str] = {}
    only_here: list[str] = []
    for git, id_ in sorted(gits.items()):
        at = Path(git).parent
        if Path(git).name != ".git" or not id_:
            continue
        try:
            its = names(at)
        except HarnessError:
            lacks[id_] = "Git could not read its remotes"
            continue
        if its:
            places.append((id_, at, its))
            known |= {name: (id_, at) for name in its - known.keys()}
        else:
            only_here.append(git)
    hidden = set[str]()
    for folder in off:
        with suppress(HarnessError, OSError, ValueError):
            for at, _ in own_changes.around(Path(folder)):
                with suppress(HarnessError):
                    hidden |= names(at) - known.keys()
    silent: list[object] = []

    def tries[T](question: Callable[[], T]) -> T | str:
        """What GitHub says, or why it says nothing. Whoever is cut off or refused twice is not going to be answered today."""
        if len(silent) > 1 or time.monotonic() > ends:
            silent.append(1)
            return _NOTHING
        try:
            return question()
        except _Cannot as exc:
            return str(exc)
        except _Silent, KeyError, TypeError:
            silent.append(1)
            return _NOTHING

    asked: dict[str, float] = {}
    of: dict[str, list[tuple[str, Path]]] = defaultdict(list)
    open_: list[tuple[Row, str]] = []
    more = 0
    with ThreadPoolExecutor(AT_ONCE) as pool:
        whose = [pool.submit(tries, partial(_who, at, its)) for _, at, its in places]
        for (id_, at, _), one in zip(places, whose, strict=True):
            if isinstance(who := one.result(), str):
                lacks.setdefault(id_, who)
                continue
            login, now_ = who
            of[login].append((id_, at))
            known |= {name: (id_, at) for name in now_ - known.keys()}
        all_ = [pool.submit(tries, partial(_all, its[0][1])) for its in of.values()]
        for (login, its), one in zip(of.items(), all_, strict=True):
            if isinstance(what := one.result(), str):
                lacks |= {id_: what for id_, _ in its}
                continue
            nodes, left = what
            asked |= {id_: now for id_, _ in its}
            open_ += [(node, login) for node in nodes]
            more += left
    found: list[Row] = []
    holds: dict[str, int] = {}
    rules: dict[Path, Row] = {}
    unknown = False
    for node, login in open_:
        try:
            unknown |= node["mergeable"] == "UNKNOWN"
            ways: list[Row] = [node["repository"], node["headRepository"] or {}]
            both = [str(one.get("nameWithOwner")).lower() for one in ways]
            if not hidden.isdisjoint(both):
                continue
            its = (known.get(name) for name in both)
            id_, at = next(filter(None, its), ("", Path()))
            if id_ and at not in rules:
                rules[at] = _rule(at)
            row, held = judge(node, login, rules.get(at) or pulls.validate({}), now)
            if held:
                holds[id_] = holds.get(id_, 0) + 1
            if row:
                found.append({**row, "id": id_})
        except KeyError, TypeError, ValueError, AttributeError:
            more += 1
    lacks = {id_: why for id_, why in lacks.items() if id_ not in asked}
    said: Row = {"of": found, "holds": holds, "covered": asked, "lacks": lacks}
    said |= {"more": more, "only_here": only_here}
    return _goes_on(said, last, now, bool(silent)), unknown


def _goes_on(said: Row, last: Row, now: float, silent: bool) -> Row:
    """What was known of those that cannot be asked for today goes on for a while, with the time at which it was seen. When each
    was seen last says whether anybody has to know that it can't be seen today."""
    lacks: dict[str, str] = said["lacks"]
    new = {row["url"] for row in said["of"]}
    found = [
        row
        for row in last.get("of", ())
        if (row["id"] in lacks or silent and not row["id"])
        and row["url"] not in new
        and now - row["asked"] < GOES_ON_S
    ]
    covered = {id_: at for id_, at in last.get("covered", {}).items() if id_ in lacks}
    holds = {
        id_: n
        for id_, n in last.get("holds", {}).items()
        if id_ in covered and now - covered[id_] < GOES_ON_S
    }
    return {
        **{**said, "of": [*said["of"], *found]},
        **{"holds": holds | said["holds"], "covered": covered | said["covered"]},
    }


class Asker:
    """Asks beside the looks, so that none of them waits for GitHub."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.state = config.state
        self.pool = ThreadPoolExecutor(1)
        self.now: Future[None] | None = None
        self.next = 0.0

    def goes(self) -> None:
        """Begin if a day is over. That is written down first, so that whoever is ended meanwhile asks no more today."""
        if time.monotonic() < self.next or self.busy():
            return
        self.next = time.monotonic() + OFTEN_S
        now = time.time()
        with neighbours.writing(self.state) as db:
            kept = migration_view.kept(db, "offer", "pulls")
            offer: Row = kept.get("offer", {})
            gits: dict[str, str] = offer.get("ids", {})
            last: Row = kept.get("pulls", {})
            if not gits or not (second := due(last, now)):
                return
            keep(db, now, pulls={**last, "tried": now, "again": 0})
        off: list[str] = offer.get("off", [])
        again = second == "again"
        self.now = self.pool.submit(self._asks, gits, off, last, now, again)

    def _asks(
        self,
        gits: Mapping[str, str],
        off: Collection[str],
        last: Row,
        now: float,
        second: bool,
    ) -> None:
        """Nobody waits for this, so nobody would see an error. It is named like any other reason, and the rest goes on."""
        try:
            said, unknown = ask(gits, last, now, off)
        except Exception as exc:
            why = f"it went wrong ({type(exc).__name__})"
            lacks = {id_: why for id_ in gits.values() if id_}
            none: Row = {"of": [], "holds": {}, "covered": {}, "lacks": lacks}
            said = _goes_on({**none, "more": 0, "only_here": []}, last, now, True)
            unknown = False
        again = now + UNKNOWN_S if unknown and not second else 0
        tried = last["tried"] if second else now
        with neighbours.writing(self.state) as db:
            keep(db, time.time(), pulls={**said, "tried": tried, "again": again})
        neighbours.notes(self.state, str(Path.home()))

    def busy(self) -> bool:
        """Whoever stays goes on looking until GitHub has answered. Nobody else could look meanwhile."""
        return bool(self.now and not self.now.done())

    def ends(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


def due(last: Row, now: float) -> str:
    """Whether somebody is to ask now: for the day, or `again` for what was not worked out. A clock that was set back a little
    is no new day."""
    tried = last.get("tried", 0.0)
    if abs(now - tried) >= DAY_S:
        return "day"
    return "again" if last.get("again") and now >= last["again"] else ""


def said(last: Row) -> Row:
    """What the other machines hear of it."""
    keys: Sequence[str] = ("of", "holds", "covered", "lacks", "more")
    return {key: last[key] for key in keys if key in last}


__all__ = ["Asker", "ask", "due", "hold", "judge", "names", "said"]
