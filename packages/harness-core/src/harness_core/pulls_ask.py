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
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Final, cast

from harness_core import calm_git, migration_view, neighbours, own_changes, paths, pulls, threads
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.leak.review import WorkspaceScan
from harness_core.neighbours import Row
from harness_core.neighbours_list import keep

DAY_S: Final = 86_400
UNKNOWN_S: Final = 300
ANSWER_S: Final = 20
ALL_S: Final = 120
AT_ONCE: Final = 4
GOES_ON_S: Final = 7 * DAY_S
OFTEN_S: Final = 60
PAGES: Final = 4
LARGEST: Final = 32 << 20
_ITS_OWN: Final = frozenset("GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN GH_CONFIG_DIR GH_HOST GH_REPO".split())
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
_GREEN: Final = frozenset(("SUCCESS", "NEUTRAL", "SKIPPED"))
_AT_WORK: Final = frozenset(("", "PENDING", "EXPECTED"))
_RED: Final = frozenset(("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"))
_HOLD: Final = re.compile(r"\bon[ -]hold until\b[\s:*_`]*(\S*)", re.IGNORECASE)
_LABELS: Final = frozenset(("on hold", "on-hold"))
_WRITES: Final = frozenset(("ADMIN", "MAINTAIN", "WRITE"))


_NOTHING: Final = "GitHub has not answered"
_VERSION: Final = """query($owner: String!, $name: String!, $head: String!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    pullRequests(first: 2, headRefName: $head) {
      nodes { viewerDidAuthor headRepository { nameWithOwner } headRefName headRefOid baseRefName state mergeCommit { oid } }
    }
  }
}"""


class _Cannot(Exception):
    pass


class _Silent(Exception):
    pass


def _surroundings() -> dict[str, str]:
    env = {name: said for name, said in os.environ.items() if name not in _ITS_OWN}
    return env | _CALM | {"PATH": f"{Path.home() / '.local/bin'}:{env.get('PATH', '')}"}


def _says(at: Path, *words: str, limit_s: int = ALL_S) -> str | None:
    with suppress(OSError, subprocess.SubprocessError, UnicodeError):
        done = subprocess.run(words, cwd=at, env=_surroundings(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=limit_s)
        return None if done.returncode else done.stdout
    return None


def fetched(at: Path, branch: str) -> bool:
    return _says(at, "git", "fetch", "-q", "--no-tags", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}") is not None


def into(at: Path, branch: str, expected: Iterable[str] = ()) -> dict[str, Row] | None:
    page = 30
    fields = "number,state,headRefOid,headRefName,isCrossRepository,mergeable,mergeCommit,statusCheckRollup"

    def listed(state: str, *extra: str) -> list[Row]:
        said = _says(at, "gh", "pr", "list", "--state", state, "--author", "@me", "--base", branch, "--json", fields, "--limit", str(page), *extra)
        if not said or not isinstance(rows := json.loads(said), list):
            raise ValueError
        return cast(list[Row], rows)

    with suppress(ValueError, TypeError, KeyError):
        rows = listed("all")
        if len(rows) == page:
            seen = {one.get("headRefName") for one in rows}
            head = next((name for name in expected if name not in seen), "")
            rows = (listed("all", "--head", head) if head else listed("open")) + rows
        return {one["headRefOid"]: one for one in reversed(rows)}
    return None


def _origin(at: Path) -> str:
    url = (_says(at, "git", "remote", "get-url", "--push", "--all", "origin", limit_s=ANSWER_S) or "").strip()
    return match[1].lower() if (match := _REMOTE.fullmatch(url)) else ""


@dataclass
class VersionPull:
    attempt: Path
    branch: str
    repo: str = ""
    created: bool = False

    def reserve(self, at: Path) -> bool:
        if repo := _origin(at):
            with suppress(OSError):
                with self.attempt.open("x") as record:
                    record.write(repo)
                self.repo = repo
                return True
        return False

    def same_origin(self, at: Path) -> bool:
        if not self.repo:
            with suppress(OSError, UnicodeError):
                self.repo = self.attempt.read_text()
        return bool(self.repo) and self.repo == _origin(at)

    def state(self, at: Path, commit: str) -> str:
        if not self.same_origin(at):
            return ""
        owner, name = self.repo.split("/")
        args = ["gh", "api", "graphql", "-f", f"query={_VERSION}", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"head={self.branch}"]
        with suppress(ValueError, KeyError, TypeError, AttributeError):
            answer = json.loads(_says(at, *args, limit_s=ANSWER_S) or "")
            repo = answer["data"]["repository"]
            if answer.get("errors") or repo["nameWithOwner"].lower() != self.repo:
                return ""
            rows = repo["pullRequests"]["nodes"]
            if rows == []:
                return "MISSING"
            (row,) = rows
            if row["viewerDidAuthor"] is not True or row["headRepository"]["nameWithOwner"].lower() != self.repo:
                return ""
            if (row["baseRefName"], row["headRefName"], row["headRefOid"]) != ("main", self.branch, commit):
                return ""
            if row["state"] == "MERGED" and row["mergeCommit"]["oid"] == commit:
                return "MERGED"
            if row["state"] in ("OPEN", "CLOSED"):
                return str(row["state"])
        return ""


def publish(
    at: Path,
    live: str,
    commit: str,
    base: str,
    branch: str,
    previous: str = "",
    approved: Callable[[], bool] | None = None,
    *,
    version: VersionPull | None = None,
) -> tuple[str, bool]:
    span = f"{live}..{commit}"
    if hits := WorkspaceScan().range_hits(repository.Repository.at(at), span):
        return f"the leak scan found {hits[0].render()}", True
    if previous and calm_git.look(at, "merge-base", previous, commit, missing=True).decode().strip() != previous:
        return "its pull request can only move forward", False
    log = calm_git.look(at, "log", "--reverse", "--no-merges", "--format=%s%x00%b%x01", span)
    if not log:
        log = calm_git.look(at, "log", "-1", "--format=%s%x00%b%x01", commit)
    its = [one.strip("\n").partition("\0") for one in log.decode(errors="replace").split("\1") if one.strip()]
    title = its[-1][0] + (f", and {len(its) - 1} more" if len(its) > 1 else "") if its else commit[:12]
    text = "\n\n".join(f"### {title_}\n\n{body.strip()}" for title_, _, body in its)
    if approved and not approved():
        return "its approval has changed", False
    ref = f"refs/heads/{branch}"
    if version and not version.reserve(at):
        return "couldn't start a new version pull request", False
    push = ["git", "push", "--porcelain" if version else "-q", "--no-follow-tags", "--recurse-submodules=no", f"--force-with-lease={ref}:{previous}"]
    sent = _says(at, *push, "origin", f"{commit}:{ref}")
    if sent is None:
        return "Git didn't push the pull request branch", False
    if version:
        version.created = any(line.startswith(f"*\t{commit}:{ref}\t") for line in sent.splitlines())
        if not version.created:
            return "Git didn't create a new version branch", False
    if previous:
        return "", False
    opens = ["gh", "pr", "create", "--base", base, "--head", branch, "--title", title[:250], "--body", text[:60_000]]
    if version:
        opens.extend(["--repo", version.repo])
    try:
        done = subprocess.run(opens, cwd=at, env=_surroundings(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if done.returncode and "already exists" not in done.stderr:
            return threads.one_line((done.stderr or done.stdout).strip().split("\n")[-1], 200) or "GitHub doesn't answer", False
    except OSError, subprocess.SubprocessError, UnicodeError:
        return "GitHub doesn't answer", False
    return "", False


def checks(at: Path, pull: Row) -> tuple[list[str], bool]:
    rows = pull["statusCheckRollup"]
    green, red = bool(rows), dict[str, None]()
    for one in rows:
        name = one.get("name") or one.get("context")
        result = one.get("conclusion") or one.get("state") or ""
        if not name or result not in _GREEN or one.get("status", "COMPLETED") != "COMPLETED":
            green = False
        if result not in _GREEN and result not in _AT_WORK:
            red[name or "unnamed check"] = None
    if not green:
        return list(red), False
    ask = '[.check_suites[] | select(.app.slug == "github-actions") | .status == "completed"] | all'
    return [], (_says(at, "gh", "api", f"repos/{{owner}}/{{repo}}/commits/{pull['headRefOid']}/check-suites", "--jq", ask) or "").strip() == "true"


def squash(at: Path, pull: Row) -> bool:
    return _says(at, "gh", "pr", "merge", str(pull["number"]), "--squash", "--match-head-commit", pull["headRefOid"]) is not None


def _gh(at: Path, query: str, *more: str) -> Row:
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
    parts = (name.split("/") for name in sorted(its))
    asked = " ".join(f'r{n}: repository(owner: "{owner}", name: "{name}") {{ nameWithOwner }}' for n, (owner, name) in enumerate(parts))
    said = _gh(at, f"query {{ viewer {{ login }} {asked} }}")
    now = {str(one["nameWithOwner"]).lower() for key, one in said.items() if key != "viewer" and one}
    return str(said["viewer"]["login"]), now


def _all(at: Path) -> tuple[list[Row], int]:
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
    asked = "config", "--get-regexp", r"^remote\..*\.url$"
    raw = os.fsdecode(repository.git(at, *asked, missing=True))
    urls = (line.partition(" ")[2] for line in raw.splitlines())
    return {name[1].lower() for url in urls if (name := _REMOTE.fullmatch(url))}


def _when(text: object) -> float:
    return datetime.fromisoformat(str(text)).timestamp()


def _nodes(node: Row, kind: str) -> list[Row]:
    of: Row = node.get(kind) or {}
    many: list[Row | None] = of.get("nodes") or []
    return [one for one in many if one]


def _ours(node: Row, login: str) -> float:

    def made(commit: Row) -> bool:
        by: list[Row] = [commit["author"] or {}, commit["committer"] or {}]
        users: list[Row] = [one["user"] for one in by if one.get("user")]
        return not users or login.lower() in [str(one["login"]).lower() for one in users]

    commits: list[Row] = [one["commit"] for one in _nodes(node, "commits")]
    all_ = {
        "commits": [(_when(one["committedDate"]), made(one)) for one in commits],
        **{kind: [(_when(one["createdAt"]), bool(one["viewerDidAuthor"])) for one in _nodes(node, kind)] for kind in ("comments", "reviews")},
    }
    times = [_when(node["createdAt"])]
    for kind, said in all_.items():
        mine = [when for when, ours in said if ours]
        if not mine and said and node[kind]["totalCount"] > len(said):
            mine = [min(when for when, _ in said)]
        times += mine
    return max(times)


def hold(text: str, labels: Iterable[str]) -> tuple[float, bool]:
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
    checks = _nodes(node["statusCheckRollup"] or {}, "contexts")
    return any((one.get("conclusion") or one.get("state")) in _RED for one in checks)


def judge(node: Row, login: str, rule: Row, now: float) -> tuple[Row | None, bool]:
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
        others = node["reviewDecision"] == "REVIEW_REQUIRED" or reviews.get("totalCount") or node["repository"]["viewerPermission"] not in _WRITES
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
    from harness_core import workspace_policy

    with suppress(HarnessError, OSError, ValueError), workspace_policy.only_shows():
        return pulls.validate(workspace_policy.load_section(at, pulls.SECTION))
    return pulls.validate({})


def ask(gits: Mapping[str, str], last: Row, now: float, off: Collection[str] = ()) -> tuple[Row, bool]:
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
    lacks: dict[str, str] = said["lacks"]
    new = {row["url"] for row in said["of"]}
    found = [row for row in last.get("of", ()) if (row["id"] in lacks or silent and not row["id"]) and row["url"] not in new and now - row["asked"] < GOES_ON_S]
    covered = {id_: at for id_, at in last.get("covered", {}).items() if id_ in lacks}
    holds = {id_: n for id_, n in last.get("holds", {}).items() if id_ in covered and now - covered[id_] < GOES_ON_S}
    return {
        **{**said, "of": [*said["of"], *found]},
        **{"holds": holds | said["holds"], "covered": covered | said["covered"]},
    }


class Asker:
    def __init__(self, config: paths.HarnessPaths) -> None:
        self.state = config.state
        self.pool = ThreadPoolExecutor(1)
        self.now: Future[None] | None = None
        self.next = 0.0

    def goes(self) -> None:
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
        return bool(self.now and not self.now.done())

    def ends(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


def due(last: Row, now: float) -> str:
    tried = last.get("tried", 0.0)
    if abs(now - tried) >= DAY_S:
        return "day"
    return "again" if last.get("again") and now >= last["again"] else ""


def said(last: Row) -> Row:
    keys: Sequence[str] = ("of", "holds", "covered", "lacks", "more")
    return {key: last[key] for key in keys if key in last}


__all__ = ["Asker", "ask", "due", "hold", "judge", "names", "said"]
