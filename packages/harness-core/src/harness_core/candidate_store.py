"""One work-store row points to the exact objects kept for the current combination."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

from harness_core import files, landings, parity, paths, radar, work
from harness_core.errors import HarnessError
from harness_core.leak.repository import oid

type Row = dict[str, Any]

# Earlier readers accept formats 1–3, which lack the per-line replay evidence.
_FORMAT = 4


@dataclass(frozen=True)
class Replay:
    """Evidence produced by land.plan and the optional migration rewrite."""

    trees: dict[str, str] = field(default_factory=dict[str, str])
    there: list[str] = field(default_factory=list[str])
    migration: str = ""


@dataclass(frozen=True)
class Source:
    parent: str
    tip: str
    commits: list[str]
    files: list[str]
    testing: str
    release: str
    origin: str = ""
    # parent and commits are the whole submitted range. Only cut varies by assembly.
    cut: int = 0
    on_testing: Replay = field(default_factory=Replay)
    on_release: Replay = field(default_factory=Replay)

    @property
    def there(self) -> list[str]:
        return self.on_testing.there

    @property
    def boundary(self) -> str:
        return self.commits[self.cut - 1] if self.cut else self.parent

    @property
    def own(self) -> list[str]:
        return self.commits[self.cut :]


@dataclass(frozen=True)
class Member:
    unit: str
    owner: str
    sources: dict[str, Source]
    hold: str = ""
    held_by: str = ""
    rechain: bool = False
    needs: str = ""
    blocked: bool = False
    adds_nothing: bool = False
    clash: str = ""
    clash_repo: str = ""
    ends: dict[str, list[str]] = field(default_factory=dict[str, list[str]])


@dataclass(frozen=True)
class Candidate:
    generation: str
    lines: dict[str, str]
    base: dict[str, str]
    members: list[Member]
    published: dict[str, list[str]] = field(default_factory=dict[str, list[str]])

    def tips(self, *, release: bool = False) -> dict[str, str]:
        result = self.base.copy()
        for member in self.members:
            if not (release and (member.hold or member.needs or member.blocked)):
                for key, source in member.sources.items():
                    result[key] = source.release if release else source.testing
        return result

    def roots(self, key: str) -> set[str]:
        if not self.members:
            return set()
        return {
            self.base[key],
            self.tips()[key],
            self.tips(release=True)[key],
            *(m.sources[key].tip for m in self.members if key in m.sources),
        }


def _strings(value: object) -> bool:
    return type(value) is list and all(
        type(item) is str for item in cast(list[object], value)
    )


def _decode(data: Row) -> Candidate:
    members: list[Member] = []
    for raw in data["members"]:
        sources: dict[str, Source] = {}
        for key, source in raw["sources"].items():
            for side in ("on_testing", "on_release"):
                source[side] = Replay(**source[side])
            sources[key] = Source(**source)
        raw["sources"] = sources
        member = Member(**raw)
        if not (
            member.unit.strip()
            and member.owner.strip()
            and sources
            and sources.keys() <= data["base"].keys()
            and type(member.rechain) is bool
            and type(member.needs) is str
            and type(member.clash) is str
            and type(member.clash_repo) is str
            and (not member.clash_repo or member.clash_repo in sources)
            and type(member.blocked) is bool
            and type(member.adds_nothing) is bool
            and bool(member.hold.strip()) == bool(member.held_by.strip())
        ):
            raise ValueError
        if member.ends.keys() != sources.keys():
            raise ValueError
        for key, s in sources.items():
            if (
                not s.commits
                or s.commits[-1] != s.tip
                or type(s.cut) is not int
                or not 0 <= s.cut <= len(s.commits)
                or type(s.origin) is not str
                or not _strings(member.ends[key])
                or s.tip not in member.ends[key]
                or not _strings(s.files)
                or not _strings(s.commits)
            ):
                raise ValueError
            for plan in (s.on_testing, s.on_release):
                if not _strings(plan.there) or not set(plan.there).isdisjoint(
                    plan.trees
                ):
                    raise ValueError
                if not (set(plan.there) | plan.trees.keys()) <= set(s.own):
                    raise ValueError
                for tree in plan.trees.values():
                    oid(tree)
                if plan.migration:
                    oid(plan.migration)
            for value in (
                s.parent,
                s.testing,
                s.release,
                *s.commits,
                *member.ends[key],
            ):
                oid(value)
        members.append(member)
    data["members"] = members
    candidate = Candidate(**data)
    if (
        not re.fullmatch("[0-9a-f]{32}", candidate.generation)
        or (candidate.members and not candidate.base)
        or any(
            not name.startswith("refs/remotes/") for name in candidate.lines.values()
        )
        or candidate.lines.keys() != candidate.base.keys()
        or len({m.unit for m in members}) != len(members)
    ):
        raise ValueError
    for key, ids in candidate.published.items():
        if key not in candidate.base or not _strings(ids):
            raise ValueError
        for commit in ids:
            oid(commit)
    for value in candidate.base.values():
        oid(value)
    return candidate


@dataclass(frozen=True)
class Store:
    config: paths.HarnessPaths
    workspace: Path
    repos: dict[str, Path]

    @contextmanager
    def writing(self) -> Generator[None]:
        path = work.db_path(self.config, self.workspace).with_suffix(".candidate.lock")
        files.ensure_private_dir(path.parent, base=self.config.state)
        try:
            with files.exclusive_lock(path):
                yield
        except HarnessError as exc:
            if exc.code not in ("state_lock_busy", "state_lock_reentrant"):
                raise
            raise work.LocalRefusal(
                "candidate_busy",
                "Another lead is updating the candidate. Retry shortly.",
            ) from None

    def read(self) -> tuple[str, Candidate | None]:
        with work.open_db(self.config, self.workspace) as db:
            if db is None:
                return "", None
            if not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='candidate'"
            ).fetchone():
                return "", None
            row = db.execute("SELECT value FROM candidate WHERE id=1").fetchone()
        if row is None:
            return "", None
        raw = str(row[0])
        return raw, self._parse(raw)

    def snapshot(self, timeout: float) -> tuple[str, Candidate | None]:
        """A missing ref can be the generation that a concurrent writer just retired."""
        deadline = time.monotonic() + timeout
        raw, current = self.read()
        while current is not None:
            problem: HarnessError | None = None
            try:
                self.refs(current, "check")
            except HarnessError as exc:
                problem = exc
            latest = self.read()
            if latest[0] == raw:
                if problem:
                    raise problem
                break
            if time.monotonic() >= deadline:
                raise HarnessError("candidate_changed")
            raw, current = latest
        return raw, current

    @staticmethod
    def _parse(raw: str) -> Candidate | None:
        try:
            data: Row = json.loads(raw)
            if type(data["version"]) is not int or data["version"] != _FORMAT:
                raise HarnessError("candidate_version_unknown")
            return _decode(data["current"])
        except ValueError, KeyError, TypeError, AttributeError, IndexError:
            raise HarnessError("candidate_corrupt") from None

    def _save(self, expected: str, value: str) -> None:
        with work.open_db(self.config, self.workspace, write=True) as db:
            if expected:
                changed = db.execute(
                    "UPDATE candidate SET value=? WHERE id=1 AND value=?",
                    (value, expected),
                )
            else:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS candidate(id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL) STRICT"
                )
                changed = db.execute(
                    "INSERT OR IGNORE INTO candidate(id,value) VALUES(1,?)", (value,)
                )
            if changed.rowcount != 1:
                raise HarnessError("candidate_changed")

    def refs(self, record: Candidate, action: str) -> None:
        """Only retire well-formed refs of this workspace, with their expected OIDs."""
        namespace = f"refs/harness/candidates/{radar.workspace_id(self.workspace)}/"
        prefix = namespace + record.generation + "/"
        for key, repo in self.repos.items():
            if key not in record.base:
                if action != "prune" or not (repo / ".git" / namespace).is_dir():
                    continue
            wanted = (
                {prefix + value: value for value in record.roots(key)}
                if key in record.base
                else {}
            )
            edits: list[str] = []
            if action == "create":
                edits = [f"create {ref} {value}\n" for ref, value in wanted.items()]
            else:
                listed = parity.read(
                    repo,
                    "for-each-ref",
                    "--format=%(refname) %(objectname) %(symref)",
                    namespace if action == "prune" else prefix,
                )
                for row in listed.decode("ascii").splitlines():
                    ref, value, sym = row.split(" ", 2)
                    if sym or not re.fullmatch(
                        namespace + "[0-9a-f]{32}/" + oid(value), ref
                    ):
                        raise HarnessError("candidate_ref_changed")
                    if ref.startswith(prefix):
                        if wanted.pop(ref, None) != value:
                            raise HarnessError("candidate_ref_changed")
                    else:
                        edits.append(f"delete {ref} {value}\n")
                if wanted:
                    raise HarnessError("candidate_ref_missing")
            if edits:
                parity.read(
                    repo,
                    "-c",
                    "core.hooksPath=/dev/null",
                    "update-ref",
                    "--no-deref",
                    "--stdin",
                    data="".join(edits).encode("ascii"),
                )

    def publish(
        self, expected: str, pairs: dict[str, list[landings.Published]]
    ) -> None:
        """A confirmed publication counts even if building the next line fails."""
        with self.writing():
            if self.read()[0] != expected:
                raise HarnessError("candidate_changed")
            with radar.open_db(self.config, self.workspace, write=True) as db:
                for key, entries in pairs.items():
                    # harness: allow-loop-io one batch per repository, including all its units in order
                    landings.publish(db, key, entries)

    def swap(self, expected: str, new: Candidate) -> None:
        # Use the same bytes and reader as a subsequent status, before creating refs.
        try:
            value = json.dumps({"version": _FORMAT, "current": asdict(new)})
            if self._parse(value) != new:
                raise ValueError
        except HarnessError, ValueError, TypeError:
            raise work.LocalRefusal(
                "candidate_invalid_update",
                "The proposed candidate could not be read back. Nothing was stored.",
            ) from None
        # The row alone selects the live generation. A killed writer can leave
        # only inactive refs which the next refresh prunes on either side of save.
        with self.writing():
            if self.read()[0] != expected:
                raise HarnessError("candidate_changed")
            self.refs(new, "create")
            self._save(expected, value)
            self.refs(new, "prune")
