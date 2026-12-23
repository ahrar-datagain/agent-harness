"""One work-store row points to the exact objects kept for the current combination."""

from __future__ import annotations

import json
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

from harness_core import files, landings, parity, paths, radar, work
from harness_core.errors import HarnessError
from harness_core.leak.repository import oid

type Row = dict[str, Any]


@dataclass(frozen=True)
class Source:
    parent: str
    tip: str
    commits: list[str]
    files: list[str]
    testing: str
    release: str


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


@dataclass(frozen=True)
class Claim:
    unit: str
    # True if this ID ever ended the unit. Older records did not say.
    end: bool | None


type History = dict[str, dict[str, Claim]]


def surviving(members: list[Member], previous: History) -> History:
    """An ID belongs to one membership in one repository. A current tip is explicit."""
    tips = {(key, m.unit): s.tip for m in members for key, s in m.sources.items()}
    kept: History = {}
    for key, rows in previous.items():
        for commit, claim in rows.items():
            if (tip := tips.get((key, claim.unit))) and commit != tip:
                kept.setdefault(key, {})[commit] = claim
    return kept


@dataclass(frozen=True)
class Candidate:
    generation: str
    lines: dict[str, str]
    base: dict[str, str]
    members: list[Member]
    # Superseded commits still delimit the work of writers who branched
    # before an amendment. These IDs do not keep Git objects or refs alive.
    previous: History = field(default_factory=dict[str, dict[str, Claim]])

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


def _decode(data: Row, version: int) -> Candidate:
    members: list[Member] = []
    for raw in data["members"]:
        sources = {k: Source(**s) for k, s in raw["sources"].items()}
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
        for s in sources.values():
            if (
                (s.commits[-1] if s.commits else s.parent) != s.tip
                or not _strings(s.files)
                or not _strings(s.commits)
            ):
                raise ValueError
            for value in (s.parent, s.testing, s.release, *s.commits):
                oid(value)
        members.append(member)
    data["members"] = members
    previous: History = {}
    for repo, entries in data.pop("previous", {}).items():
        if not repo:
            raise ValueError
        for commit, value in entries.items():
            claim = Claim(value, None) if version < 4 else Claim(**value)
            if not claim.unit.strip() or (
                claim.end is not None and type(claim.end) is not bool
            ):
                raise ValueError
            previous.setdefault(repo, {})[oid(commit)] = claim
    candidate = Candidate(**data, previous=surviving(members, previous))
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

    @staticmethod
    def _parse(raw: str) -> Candidate | None:
        try:
            data: Row = json.loads(raw)
            if type(data["version"]) is not int or data["version"] not in (1, 2, 3, 4):
                raise HarnessError("candidate_version_unknown")
            # An interrupted first write by v1 may have only a pending generation.
            if data["current"] is None:
                if data["version"] == 1 and data.get("discard"):
                    return None
                raise ValueError
            return _decode(data["current"], data["version"])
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
            value = json.dumps({"version": 4, "current": asdict(new)})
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
