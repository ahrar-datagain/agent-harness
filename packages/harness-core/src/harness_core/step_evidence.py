import hashlib
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    calm_git,
    colophon_tickets,
    older_git,
    own_changes,
    parity,
    paths,
    reach,
    screen,
    walks,
    where,
    where_shared,
    where_steps,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]

NO_LINK: Final = (
    "No verified link. Check the project's [work] setting and your ticket access. "
    "Declare the current outcome at the exact step on the main line. See harness where --help."
)
_MEETS: Final = re.compile(
    r"Meets:[ \t]+(-?)([A-Z][A-Z0-9]{1,15}-[1-9][0-9]*)(?:@([1-9][0-9]{0,18}))?[ \t]+"
    r"([a-fA-F0-9]{8}(?:-?[a-fA-F0-9]){0,24})(?:\+([a-f0-9]{64}))?[ \t]+(\S.*)"
)


class Declaration(NamedTuple):
    at: str
    outcome: str
    version: int
    commit: str
    binding: str = ""


class Match(NamedTuple):
    step: str
    claim: Declaration
    repository: str
    blob: str
    kind: str
    label: str


class Request(NamedTuple):
    at: str
    outcome: str
    artifact: str


def _unchanged(repo: Path, tip: str, onward: dict[str, str], wanted: list[Declaration], files: dict[str, str]) -> list[Declaration]:
    here = defaultdict[str, list[Declaration]](list)
    ancestors = defaultdict[str, list[str]](list)
    edges: dict[str, str] = {}
    for claim in wanted:
        oid = claim.commit
        here[oid].append(claim)
        while oid != tip and oid not in edges:
            edges[oid] = onward[oid]
            oid = onward[oid]
    if not edges:
        return wanted
    data = "".join(f"{child} {parent}\n" for parent, child in edges.items()).encode()
    raw = calm_git.look(repo, "diff-tree", "--stdin", "--always", "--format=%x00%H", "-r", "--name-only", "--no-renames", "-z", data=data)
    edits: dict[str, list[str]] = {tip: []}
    watched = set(files.values())
    for (parent, child), row in zip(edges.items(), os.fsdecode(raw).strip("\0").split("\0\0"), strict=True):
        oid, _, names = row.partition("\0")
        if oid != child:
            raise ValueError
        edits[parent] = [path for path in names.removeprefix("\n").split("\0") if path in watched]
        ancestors[child].append(parent)
    changed: Counter[str] = Counter()
    valid: list[Declaration] = []
    stack = [(tip, False)]
    while stack:
        oid, leaving = stack.pop()
        if leaving:
            changed.subtract(edits[oid])
        else:
            changed.update(edits[oid])
            valid.extend(item for item in here[oid] if not changed[files[item.at]])
            stack.append((oid, True))
            stack.extend((parent, False) for parent in ancestors[oid])
    return valid


def _declarations(repo: Path, tip: str, key: str, places: set[str]) -> tuple[list[Declaration], set[str]]:
    raw = calm_git.look(repo, "log", "--no-show-signature", "-z", "--format=%H %B", "--grep=^[[:blank:]]*Meets:", "--grep=^This reverts commit", tip)
    claims: list[Declaration] = []
    back: set[str] = set()
    for message in raw.decode("utf-8", "surrogateescape").split("\0"):
        oid, _, body = message.partition(" ")
        back.update(older_git.reverts(body))
        for line in body.split("\n"):
            match = _MEETS.fullmatch(line.strip())
            if not match or match[2] != key or match[6] not in places:
                continue
            version = int(match[3]) if match[3] and not match[1] and line == line.lstrip() else 0
            claims.append(Declaration(match[6], match[4].lower(), version, oid, match[5] or ""))
    return claims, back


def _current(repo: Path, tip: str, claims: list[Declaration], back: set[str], files: dict[str, str]) -> list[Declaration]:
    parents = parity.outside(repo, [tip], [])
    rank = {tip: 0}
    onward: dict[str, str] = {}
    current = tip
    while parents[current]:
        parent = parents[current][0]
        rank[parent] = rank[current] + 1
        onward[parent] = current
        current = parent
    for child, above in parents.items():
        for parent in above:
            if rank.get(parent, -1) < rank[child]:
                rank[parent] = rank[child]
                onward[parent] = child

    newest: dict[tuple[str, str], Declaration] = {}
    ambiguous: set[tuple[str, str]] = set()
    for item in sorted(claims, key=lambda c: rank[c.commit]):
        group = item.at, item.outcome[:8]
        prior = newest.setdefault(group, item)
        if prior != item and rank[prior.commit] == rank[item.commit]:
            ambiguous.add(group)
    lengths = {len(name) for name in back}
    reverted = {oid for oid in parents if any(oid[:n] in back for n in lengths)}
    reverted_merges = {rank[oid] for oid in reverted if len(parents[oid]) > 1}
    wanted = [
        item
        for group, item in newest.items()
        if item.version and group not in ambiguous and item.at in files and item.commit not in reverted and rank[item.commit] not in reverted_merges
    ]
    return _unchanged(repo, tip, onward, wanted, files)


def _entries(one: where.Map, places: dict[str, Row], requested: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    code = where_steps.load(one.db)
    doors = where_steps.doors_of(code, one.repo, one.commit)
    labels = defaultdict[str, list[tuple[str, str]]](list)
    entries: dict[str, tuple[str, str]] = {}
    for door in doors:
        path, name, *_ = code.places[door.place]
        address = f"{path}:{name or '@file'}"
        if address in requested:
            labels[address].append((door.kind, door.label))
            entries[address] = path, name
    files = {path for path, _ in entries.values()}
    blobs = one.db.execute("SELECT path, blob FROM files WHERE path IN (SELECT value FROM json_each(?))", (json.dumps(sorted(files)),)).fetchall()
    unique = {
        (path, place.name)
        for path, source in reach.texts(one.repo, blobs)
        for place, spans in reach.read(path, reach.uncommented(path, source)).places
        if len(spans) == 1
    }
    valid = {
        at: path
        for at, (path, name) in entries.items()
        if labels[at][0] == (places[at]["kind"], places[at]["label"]) and ((path, name) in unique if name else len(labels[at]) == 1)
    }
    return valid, dict(blobs)


def _steps(root: Path, kept: Row, key: str, program: where_shared.Program, request: Request | None) -> list[Match]:
    places = Counter(step["at"] for step in kept["steps"])
    used = {i for way in kept["ways"] for i in way["steps"]}
    steps = {s["at"]: s for s in kept["steps"] if places[s["at"]] == 1 and s["id"] in used}
    matched: list[Match] = []
    for first, (repo, git, tip) in program.repos.items():
        prefix = kept["prefixes"][first]
        by_place = {at.removeprefix(prefix) + ("@file" if at.endswith(":") else ""): s for at, s in steps.items() if at.startswith(prefix)}
        if not by_place or parity.history_cut(repo) or tip not in own_changes.published(repo, own_changes.lines_of(repo), ())[0]:
            continue
        if request:
            if not request.at.startswith(prefix) or (at := request.at.removeprefix(prefix)) not in by_place:
                continue
            claims, back = [Declaration(at, request.outcome, 0, tip)], set[str]()
        else:
            claims, back = _declarations(repo, tip, key, set(by_place))
        if not claims:
            continue
        with where.of_the_line(root, where.WAIT_S, pinned=[(repo, git, tip)]) as maps:
            files, blobs = _entries(maps[0], by_place, {claim.at for claim in claims})
        for claim in claims if request else _current(repo, tip, claims, back, files):
            if claim.at in files:
                step = by_place[claim.at]
                matched.append(Match(step["id"], claim, first, blobs[files[claim.at]], step["kind"], step["label"]))
    return matched


def _uuid(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", value))


def _binding(workspace: str, key: str, version: int, match: Match, item: Row, pin: Row) -> str:
    source = [match.repository, match.claim.at, match.blob, match.kind, match.label]
    criterion = [workspace, key, version, item["id"], item["title"]]
    artifact = [pin["id"], pin["site_id"], pin["version_id"], pin["path"]]
    return hashlib.sha256(json.dumps([source, criterion, artifact], separators=(",", ":")).encode()).hexdigest()


def _resolve(key: str, bound: set[str], claims: list[Match], request: Request | None) -> dict[str, list[Row]]:
    reader = colophon_tickets.whoami()
    workspace = reader.workspace_id
    if not reader.tickets_enabled or not reader.replay_scope or not _uuid(workspace) or bound and bound != {workspace}:
        return {}
    snapshots: dict[str, tuple[int, int | None, str | None]] = {}

    def check(page: Row) -> None:
        if type(page["issue_version"]) is not int or page.get("workspace_id", workspace) != workspace:
            raise ValueError
        if "artifacts" in page:
            summary = page["summary"]
            if summary["artifacts_visible"] is not True:
                raise ValueError
            name, count, visibility = "context", summary["artifact_count"], summary.get("visibility_hash", "")
            context_version = summary["issue_version"]
            if context_version is None:
                if count:
                    raise ValueError
            elif type(context_version) is not int or not 0 < context_version <= page["issue_version"]:
                raise ValueError
        else:
            name, count, visibility, context_version = "work", page["work"]["criterion_count"], "", None
        snapshot = count, context_version, visibility
        if type(count) is not int or snapshots.setdefault(name, snapshot) != snapshot:
            raise ValueError

    page, criteria = walks.ticket_rows(key, workspace, check=check)
    version = page["issue_version"]
    unique = Counter(i[:8] for i in criteria)
    current = {i[:8]: row for i, row in criteria.items() if unique[i[:8]] == 1 and row.get("origin") in (None, "")}
    selected = [
        (match, item)
        for match in claims
        if (request or match.claim.version == version or match.claim.binding and match.claim.version < version)
        and (item := current.get(match.claim.outcome[:8]))
        and item["id"].replace("-", "").startswith(match.claim.outcome.replace("-", ""))
    ]
    if not selected:
        return {}
    _, artifacts = walks.ticket_rows(key, workspace, version, check=check)
    pins = defaultdict[str, list[Row]](list)
    wanted = {item["id"] for _, item in selected}
    for pin in artifacts.values():
        if (
            pin.get("available") is True
            and pin.get("work_id") in wanted
            and _uuid(pin.get("version_id"))
            and _uuid(pin.get("site_id"))
            and isinstance(pin.get("path"), str)
            and pin["path"].strip()
        ):
            pins[pin["work_id"]].append(pin)
    final = colophon_tickets.whoami()
    if not final.tickets_enabled or final.replay_scope != reader.replay_scope:
        return {}
    return _results(key, workspace, version, selected, pins, request)


def _results(
    key: str, workspace: str, version: int, selected: list[tuple[Match, Row]], pins: dict[str, list[Row]], request: Request | None
) -> dict[str, list[Row]]:
    scope = f"--workspace-id {workspace} --issue-version {version}"
    found = defaultdict[str, list[Row]](list)
    for match, item in selected:
        step, claim = match.step, match.claim
        state = item["state"]
        if not isinstance(item["title"], str) or not item["title"].strip() or state not in ("open", "met", "failed"):
            continue
        if state == "met" and item.get("human_required") and not item.get("approved_by"):
            state = "awaiting approval"
        shown: list[Row] = []
        for pin in pins.get(item["id"], ()):
            if request:
                if pin["id"] == request.artifact:
                    digest = _binding(workspace, key, version, match, item, pin)
                    found[step].append({"line": f"Meets: {key}@{version} {item['id'][:8]}+{digest} {claim.at}"})
                continue
            if claim.binding and claim.binding != _binding(workspace, key, claim.version, match, item, pin):
                continue
            shown.append({"id": pin["id"], "version_id": pin["version_id"], "open": f"colophon context view {key} {scope} --artifact-id {pin['id']}"})
        if request or claim.binding and not shown:
            continue
        found[step].append(
            {
                "ticket": key,
                "version": version,
                "declared_version": claim.version,
                "declaration": claim.commit,
                "criterion": {"id": item["id"], "title": item["title"], "state": state},
                "artifacts": shown,
            }
        )
    return dict(found)


def lookup(root: Path, kept: Row, key: str, request: Request | None = None) -> dict[str, list[Row]]:
    if not kept["ways"] or not colophon_tickets.ISSUE_KEY_RE.fullmatch(key):
        return {}
    try:
        program = where_shared.program(root)
        if not program.matches(kept):
            return {}
        repos = [repo for repo, _ in where.repositories(root)]
        config = paths.resolve()
        configured, bound = walks.ticket_scope(config, root, repos, strict=True)
        if configured != {key.partition("-")[0]} or len(bound) > 1:
            return {}
        claims = _steps(root, kept, key, program, request)
        if claims:
            found = _resolve(key, bound, claims, request)
            if found and where_shared.program(root) == program and walks.ticket_scope(config, root, repos, strict=True) == (configured, bound):
                return found
    except HarnessError, OSError, ValueError, TypeError, LookupError, AttributeError, sqlite3.Error:
        return {}
    return {}


def line(root: Path, kept: Row, key: str, at: str, outcome: str, artifact: str) -> str:
    at += "@file" if at.endswith(":") else ""
    if not _uuid(artifact) or not _uuid(outcome) and not re.fullmatch("[a-f0-9]{8}", outcome) or screen.name(at) != at:
        return ""
    rows = [row for group in lookup(root, kept, key, Request(at, outcome, artifact)).values() for row in group]
    return str(rows[0]["line"]) if len(rows) == 1 else ""


def text(rows: list[Row]) -> str:
    out: list[str] = []
    for row in rows:
        item = row["criterion"]
        out += [
            f"     Declared in {row['declaration']} for {row['ticket']} at version {row['declared_version']}.",
            f"     Current outcome at version {row['version']} · {item['id']} ({item['state']}) — {screen.line(item['title'], len(item['title']))}",
        ]
        for pin in row["artifacts"]:
            out.append(f"     Pinned revision {pin['version_id']} · {pin['open']}")
        if not row["artifacts"]:
            out.append("     No verified page to open.")
    return "\n".join(out)
