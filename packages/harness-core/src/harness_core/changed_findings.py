"""Read-only, occurrence-based comparison for path checks, independent of release scans."""

import ast
import difflib
import hashlib
import json
import os
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from harness_core import parity, radar, receipts, sensors
from harness_core.errors import HarnessError
from harness_core.leak.git import object_batch, scan_git
from harness_core.leak.model import BlobRef, Match
from harness_core.leak.registration import State
from harness_core.leak.repository import Repository, git, oid
from harness_core.leak.review import Review
from harness_core.leak.rules import Ruleset
from harness_core.leak.scan import scan_tree
from harness_core.processes import finish_group

type Row = dict[str, Any]
type Occurrence = tuple[tuple[str, ...], Row]
type Tools = Callable[[Path, str], list[str] | None]


@dataclass
class Comparison:
    new: list[Row] = field(default_factory=list[Row])
    older: list[Row] = field(default_factory=list[Row])
    bases: list[str] = field(default_factory=list[str])
    errors: list[str] = field(default_factory=list[str])

    def add(self, before: Iterable[Occurrence], after: Iterable[Occurrence]) -> None:
        # Never serialize identity keys. An earlier occurrence can cover only one
        # current occurrence, even if a duplicate appeared on the very same line.
        available = Counter(key for key, _ in before)
        for key, row in after:
            if available[key]:
                available[key] -= 1
                self.older.append(row)
            else:
                self.new.append(row)

    def findings(self, category: str) -> list[Row]:
        return [r for r in self.new if r["category"] == category]

    def report(self) -> Row:
        return {
            "older_count": len(self.older),
            "older_findings": self.older,
            "format_findings": self.findings("format"),
            "lint_findings": self.findings("lint"),
            "leak_hits": self.findings("leak"),
            "comparison_errors": self.errors,
        }

    def fingerprint(self, fp: receipts.TreeFingerprint) -> receipts.TreeFingerprint:
        # Domain separation in both directions. A differential pass is never a
        # whole-tree pass, including for readers predating the comparison.
        payload = json.dumps(
            [fp.policy_hash, self.bases, self.new, self.older], sort_keys=True
        )
        return replace(
            fp, policy_hash="quick-v2-" + hashlib.sha256(payload.encode()).hexdigest()
        )


class CutHistory(ValueError):
    """The history here was fetched in part, and ends before the common commit."""

    def __str__(self) -> str:
        return (
            "its history is cut (a shallow clone), so the commit it shares with the"
            " root checkout cannot be found. Run `git fetch --unshallow` there and"
            " check again"
        )


def _base(repo: Path) -> str:
    if not (repo / ".git").exists():
        return ""
    head = git(
        repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing=True
    ).strip()
    if not head:
        # A genuinely unborn branch has no baseline. Missing history is an error.
        ref = git(repo, "symbolic-ref", "HEAD").decode().strip()
        if git(repo, "for-each-ref", "--format=%(refname)", ref):
            raise ValueError("unreadable HEAD")
        return ""
    canonical = radar.canonical_workspace(repo)
    if canonical != repo:
        target = oid(
            git(canonical, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        )
        # Match landing's choice of one best ancestor. Unrelated histories
        # have no old findings to subtract. Other Git failures still raise.
        base = git(repo, "merge-base", target, head.decode(), missing=True)
        if not base:
            # Git answers the same where the history ends before the common commit.
            if parity.history_cut(repo):
                raise CutHistory
            return ""
        head = base.strip()
    return oid(head.decode())


def _prior(repo: Path, base: str, selected: list[str]) -> dict[str, BlobRef]:
    if not base or not selected:
        return {}
    # Use a private index for identifying unstaged renames. A copy with its
    # original still present must not inherit the original's allowance.
    deleted = git(
        repo,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--ignore-submodules=none",
        "--diff-filter=D",
        "--name-only",
        "-z",
        base,
        "--",
    )
    missing = [os.fsdecode(p) for p in deleted.split(b"\0") if p]
    names = {p: p for p in selected}
    if missing:
        tree = receipts.compute_tree_fingerprint(
            repo, sorted(set(selected + missing))
        ).tree_sha
        if not tree:
            raise ValueError("missing candidate tree")
        raw = git(
            repo,
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--ignore-submodules=none",
            "-M",
            "--diff-filter=R",
            "--name-status",
            "-z",
            base,
            tree,
        )
        if raw:
            fields = iter(raw.rstrip(b"\0").split(b"\0"))
            for status, old, new in zip(fields, fields, fields, strict=True):
                if not status.startswith(b"R"):
                    raise ValueError("unexpected rename")
                if os.fsdecode(new) in names:
                    names[os.fsdecode(new)] = os.fsdecode(old)
    refs: dict[str, BlobRef] = {}
    raw = git(
        repo,
        "--literal-pathspecs",
        "ls-tree",
        "-rz",
        base,
        "--",
        *sorted(set(names.values())),
    )
    for row in raw.split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, kind, blob = header.split()
        if kind == b"blob" and mode.startswith(b"100"):
            path = os.fsdecode(name)
            refs[path] = BlobRef(path, oid(blob.decode()))
    return {path: refs[prior] for path, prior in names.items() if prior in refs}


def _stage(parent: Path, prior: dict[str, BlobRef], repo: Path) -> None:
    if not prior:
        return
    with object_batch(repo) as batch:
        for ref in prior.values():
            obj = batch.request(ref.sha)
            if not obj or obj[0] != "blob":
                raise ValueError("missing old blob")
            dest = parent / ref.path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(batch.whole(obj[1]))


def _sensor_rows(
    root: Path,
    files: list[str],
    cfg: sensors.SensorConfig,
    prefix: str,
    aliases: dict[str, str] | None = None,
) -> Iterable[Occurrence]:
    sources: dict[str, list[str]] = {}
    nodes: dict[str, dict[int, list[str]]] = {}
    for finding in sensors.scan_paths(root, files, config=cfg):
        path = finding.path
        if finding.rule.startswith("arch.alembic"):
            signature = finding.message
        else:
            if path not in sources:
                source = (root / path).read_text()
                sources[path] = source.splitlines()
                nodes[path] = {}
                if path.endswith(".py"):
                    stack: list[tuple[ast.AST, str]] = [(ast.parse(source), "")]
                    while stack:
                        node, scope = stack.pop()
                        if isinstance(
                            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                        ):
                            scope += "." + node.name
                        if isinstance(
                            node, (ast.Call, ast.ExceptHandler, ast.If, ast.Compare)
                        ):
                            body = node.test if isinstance(node, ast.If) else node
                            nodes[path].setdefault(node.lineno, []).append(
                                scope + ":" + ast.dump(body)
                            )
                        stack.extend(
                            (child, scope) for child in ast.iter_child_nodes(node)
                        )
            signature = json.dumps(
                nodes[path].get(finding.line) or sources[path][finding.line - 1].strip()
            )
        yield (
            ((aliases or {}).get(path, path), finding.rule, signature),
            {**finding.to_dict(), "path": prefix + path, "category": "sensor"},
        )


def _ruff(
    root: Path, files: list[str], tool: list[str], *, lint: bool = False
) -> list[Row]:
    if not files:
        return []
    cmd = [
        *tool,
        *(["check"] if lint else ["format", "--check"]),
        "--no-cache",
        "--output-format=json",
        "--",
        *files,
    ]
    with subprocess.Popen(
        cmd,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            stdout, _ = child.communicate(timeout=60)
        finally:
            finish_group(child)
    if child.returncode not in (0, 1):
        raise ValueError("formatter failed")
    rows: object = json.loads(stdout)
    if not isinstance(rows, list) or bool(cast(list[Row], rows)) != bool(
        child.returncode
    ):
        raise ValueError("incomplete formatter output")
    return cast(list[Row], rows)


def _lint_rows(
    root: Path,
    files: list[str],
    tool: list[str],
    prefix: str,
    aliases: dict[str, str] | None = None,
) -> Iterable[Occurrence]:
    allowed = set(files)
    sources: dict[str, list[str]] = {}
    for row in _ruff(root, files, tool, lint=True):
        rel = Path(row["filename"]).relative_to(root).as_posix()
        if rel not in allowed or not row.get("code"):
            raise ValueError("unexpected lint result")
        if rel not in sources:
            sources[rel] = (root / rel).read_text().splitlines()
        start = int(row["location"]["row"])
        stop = int(row["end_location"]["row"])
        source = "\n".join(sources[rel][start - 1 : stop]).strip()
        key = (
            (aliases or {}).get(rel, rel),
            str(row["code"]),
            str(row["message"]),
            source,
        )
        yield (
            key,
            {
                "category": "lint",
                "rule": row["code"],
                "path": prefix + rel,
                "line": start,
                "col": row["location"]["column"],
            },
        )


def _format_rows(
    root: Path,
    files: list[str],
    tool: list[str],
    prefix: str,
    aliases: dict[str, str] | None = None,
) -> Iterable[Occurrence]:
    allowed = set(files)
    for row in _ruff(root, files, tool):
        rel = Path(row["filename"]).relative_to(root).as_posix()
        if row.get("code") != "unformatted" or rel not in allowed:
            raise ValueError("unexpected formatter result")
        source = (root / rel).read_bytes().decode("utf-8")
        lines = source.splitlines(keepends=True)
        starts = [0]
        for line in lines:
            starts.append(starts[-1] + len(line))

        def offset(point: Row) -> int:
            return starts[int(point["row"]) - 1] + int(point["column"]) - 1

        # Ruff may report one replacement spanning many separate edit runs.
        formatted = source
        for edit in reversed(row["fix"]["edits"]):
            formatted = (
                formatted[: offset(edit["location"])]
                + edit["content"]
                + formatted[offset(edit["end_location"]) :]
            )
        if formatted == source:
            raise ValueError("missing formatter edits")
        target = formatted.splitlines(keepends=True)
        for tag, i, j, k, end in difflib.SequenceMatcher(
            None, lines, target
        ).get_opcodes():
            if tag != "equal":
                key = (
                    (aliases or {}).get(rel, rel),
                    "".join(lines[i:j]),
                    "".join(target[k:end]),
                )
                yield (
                    key,
                    {
                        "category": "format",
                        "path": prefix + rel,
                        "line": i + 1,
                        "rule": "ruff-format",
                    },
                )


def _configure(parent: Path, repo: Path, files: list[str]) -> None:
    # Preserve the selected files' configuration hierarchy on the prior side.
    directories = {d for f in files for d in Path(f).parents}
    for directory in directories:
        for config in ("pyproject.toml", "ruff.toml", ".ruff.toml"):
            path = directory / config
            if (repo / path).is_file():
                (parent / path).write_bytes((repo / path).read_bytes())


def _leaks(
    result: Comparison,
    repo: Path,
    prefix: str,
    files: list[str],
    prior: dict[str, BlobRef],
    review: Review,
) -> None:
    before, after = review.state.evidence(), review.state.evidence()
    scan_tree(review.rules, repo, paths=files, evidence=after)
    if not after.matches:
        return
    if prior:
        scan_git(review.rules, repo, blobs=list(prior.values()), evidence=before)
    rename = {
        after.token("path", path): before.token("path", ref.path)
        for path, ref in prior.items()
        if path != ref.path
    }

    def rows(matches: Sequence[Match], *, old: bool) -> Iterable[Occurrence]:
        for match in review.filter(matches):
            hit = match.hit
            if hit.pattern_id.startswith("scan."):
                raise ValueError("incomplete leak scan")
            path = match.path
            if not old and hit.line:
                path = rename.get(path, path)
            # A missing comparison token is never evidence for suppression.
            value = match.value or ("before" if old else "after")
            yield (
                (path, hit.pattern_id, value),
                {
                    "category": "leak",
                    "path": prefix + hit.path,
                    "line": hit.line,
                    "col": hit.col,
                    "pattern": hit.pattern_id,
                    "denylist": hit.is_denylist,
                },
            )

    result.add(rows(before.matches, old=True), rows(after.matches, old=False))


def compare(
    ws: Path,
    grouped: dict[Path, list[str]],
    tools: Tools,
    review_for: Callable[[Repository], Review],
    *,
    include_sensors: bool = True,
    ruleset: Ruleset | None = None,
    local_rules: Callable[[Path], Ruleset] | None = None,
) -> Comparison:
    result = Comparison()
    cfg = sensors.load_config(ws)
    for repo, files in sorted(grouped.items()):
        prefix = "" if repo == ws else repo.relative_to(ws).as_posix() + "/"
        try:
            base = _base(repo)
            result.bases.append(base)
            selected = [
                p for p in files if (repo / p).is_file() and not (repo / p).is_symlink()
            ]
            prior = _prior(repo, base, selected)
            if (repo / ".git").exists():
                review = review_for(Repository.at(repo))
                _leaks(result, repo, prefix, files, prior, review)
                if ruleset and ruleset.hash != review.rules.hash:
                    extra = Comparison()
                    _leaks(
                        extra,
                        repo,
                        prefix,
                        files,
                        prior,
                        Review(review.repo, ruleset, State(strict=True), {}, None),
                    )
                    # An explicitly stricter caller may add observations without
                    # duplicating the repository's existing findings.
                    for dest, observations in (
                        (result.new, extra.new),
                        (result.older, extra.older),
                    ):
                        seen = {json.dumps(r, sort_keys=True) for r in dest}
                        dest.extend(
                            r
                            for r in observations
                            if json.dumps(r, sort_keys=True) not in seen
                        )
            else:
                scan = scan_tree(
                    ruleset or (local_rules(repo) if local_rules else Ruleset.local()),
                    repo,
                    paths=files,
                )
                for hit in scan.hits:
                    result.new.append(
                        {
                            "category": "leak",
                            "path": prefix + hit.path,
                            "line": hit.line,
                            "col": hit.col,
                            "pattern": hit.pattern_id,
                            "denylist": hit.is_denylist,
                        }
                    )
            with tempfile.TemporaryDirectory(prefix="verify-parent-") as folder:
                parent = Path(folder).resolve()
                source_prior = {
                    name: ref
                    for name, ref in prior.items()
                    if name.endswith(
                        (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sh", ".bash")
                    )
                }
                _stage(parent, source_prior, repo)
                aliases = {ref.path: name for name, ref in source_prior.items()}
                if include_sensors:
                    result.add(
                        _sensor_rows(parent, list(aliases), cfg, prefix, aliases),
                        _sensor_rows(repo, selected, cfg, prefix),
                    )
                py = [p for p in selected if p.endswith(".py")]
                tool = tools(repo, "ruff") if py else None
                if tool:
                    old = [
                        prior[p].path
                        for p in py
                        if p in prior and prior[p].path.endswith(".py")
                    ]
                    _configure(parent, repo, old)
                    result.add(
                        _format_rows(parent, old, tool, prefix, aliases),
                        _format_rows(repo, py, tool, prefix),
                    )
                    result.add(
                        _lint_rows(parent, old, tool, prefix, aliases),
                        _lint_rows(repo, py, tool, prefix),
                    )
            if _base(repo) != base:
                raise ValueError("base changed")
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            HarnessError,
            subprocess.SubprocessError,
        ) as exc:
            why = f": {exc}." if isinstance(exc, CutHistory) else ""
            if isinstance(exc, HarnessError) and exc.code == "leak_git_failed":
                why = f": {parity.unreadable(repo)}"
            result.errors.append(
                f"Could not compare {prefix or repo.name} ({type(exc).__name__}){why}"
            )
    return result
