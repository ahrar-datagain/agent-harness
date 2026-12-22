"""One work-store row owns the current combination and any refs still to retire."""

from __future__ import annotations

import json
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from secrets import token_hex
from typing import Any, cast

from harness_core import locks, parity, paths, radar, work
from harness_core.errors import HarnessError
from harness_core.leak.repository import oid

_KEY = "candidate"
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


@dataclass(frozen=True)
class Candidate:
    generation: str
    lines: dict[str, str]
    base: dict[str, str]
    members: list[Member]

    def tips(self, *, release: bool = False) -> dict[str, str]:
        result = self.base.copy()
        for member in self.members:
            if not (release and member.hold):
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
        sources = {k: Source(**s) for k, s in raw["sources"].items()}
        raw["sources"] = sources
        member = Member(**raw)
        if not (
            member.unit.strip()
            and member.owner.strip()
            and sources
            and sources.keys() <= data["base"].keys()
            and type(member.rechain) is bool
            and bool(member.hold.strip()) == bool(member.held_by.strip())
        ):
            raise ValueError
        for s in sources.values():
            if (
                not s.commits
                or s.commits[-1] != s.tip
                or not _strings(s.files)
                or not _strings(s.commits)
            ):
                raise ValueError
            for value in (s.parent, s.testing, s.release, *s.commits):
                oid(value)
        members.append(member)
    data["members"] = members
    candidate = Candidate(**data)
    if (
        not re.fullmatch("[0-9a-f]{32}", candidate.generation)
        or not candidate.base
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
    def writing(self, actor: radar.Actor) -> Generator[None]:
        # A concurrent command in the very same thread must not renew this lock.
        owner = radar.Actor(f"{actor.thread_id}/{token_hex(8)}", actor.provider, False)
        result = locks.acquire_lock(self.config, self.workspace, owner, _KEY)
        if not result["ok"]:
            holder = result["holder"]["owner_thread"]
            raise work.LocalRefusal(
                "candidate_busy", f"Candidate in use by {holder}. Retry later."
            )
        try:
            yield
        finally:
            locks.release_lock(self.config, self.workspace, owner, _KEY)

    def read(self) -> tuple[str, Candidate | None, Candidate | None]:
        with work.open_db(self.config, self.workspace) as db:
            if db is None:
                return "", None, None
            if not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='candidate'"
            ).fetchone():
                return "", None, None
            row = db.execute("SELECT value FROM candidate WHERE id=1").fetchone()
        if row is None:
            return "", None, None
        try:
            raw = str(row[0])
            data: Row = json.loads(raw)
            if type(data["version"]) is not int or data["version"] != 1:
                raise HarnessError("candidate_version_unknown")
            current = _decode(data["current"]) if data["current"] is not None else None
            discard = _decode(data["discard"]) if data["discard"] is not None else None
            if not current and not discard:
                raise ValueError
            if discard and current and discard.generation == current.generation:
                raise ValueError
            for record in (current, discard):
                if record and record.base.keys() != self.repos.keys():
                    raise HarnessError("candidate_repositories_changed")
            return raw, current, discard
        except ValueError, KeyError, TypeError, AttributeError, IndexError:
            raise HarnessError("candidate_corrupt") from None

    def save(
        self, expected: str, current: Candidate | None, discard: Candidate | None
    ) -> str:
        value = json.dumps(
            {
                "version": 1,
                "current": asdict(current) if current else None,
                "discard": asdict(discard) if discard else None,
            }
        )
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
        return value

    def refs(self, record: Candidate, action: str) -> None:
        """One atomic Git transaction per repository. Never delete an unexpected ref."""
        prefix = f"refs/harness/candidates/{radar.workspace_id(self.workspace)}/{record.generation}/"
        for key, repo in self.repos.items():
            wanted = {prefix + value: value for value in record.roots(key)}
            listed = parity.read(
                repo,
                "for-each-ref",
                "--format=%(refname) %(objectname) %(symref)",
                prefix,
            )
            present: dict[str, str] = {}
            for row in listed.decode("ascii").splitlines():
                ref, value, sym = row.split(" ", 2)
                if sym or wanted.get(ref) != value:
                    raise HarnessError("candidate_ref_changed")
                present[ref] = value
            if action == "check":
                if wanted != present:
                    raise HarnessError("candidate_ref_missing")
                continue
            targets = wanted if action == "create" else present
            if targets:
                parity.read(
                    repo,
                    "-c",
                    "core.hooksPath=/dev/null",
                    "update-ref",
                    "--no-deref",
                    "--stdin",
                    data="".join(
                        f"{action} {name} {value}\n" for name, value in targets.items()
                    ).encode("ascii"),
                )

    def recover(
        self, expected: str, current: Candidate | None, discard: Candidate
    ) -> str:
        self.refs(discard, "delete")
        return self.save(expected, current, None)

    def swap(self, expected: str, current: Candidate | None, new: Candidate) -> None:
        # A crash on either side of the pointer swap leaves the inactive generation
        # named in the same row. The next writer drops just those refs, even if a
        # previous process died between two sibling repositories.
        intent = self.save(expected, current, new)
        self.refs(new, "create")
        saved = self.save(intent, new, current)
        if current:
            self.recover(saved, new, current)
