"""Read-only, occurrence-based comparison for path checks, independent of release scans."""

import ast
import difflib
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import warnings
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    clash_left,
    code_rules,
    comments,
    needs,
    parity,
    radar,
    receipts,
    sensors,
)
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
    notes: list[str] = field(default_factory=list[str])
    leaks_now: list[Row] = field(default_factory=list[Row])
    """What may not go out by the rules of its own repository, however old. Not what was accepted there."""
    unscanned: list[str] = field(default_factory=list[str])
    """The repositories in which nobody could look for that."""
    comments: dict[Path, dict[str, list[comments.Red]]] = field(
        default_factory=dict[Path, dict[str, list[comments.Red]]]
    )
    """What `--fix` may take out, by repository and file."""

    def add(self, before: Iterable[Occurrence], after: Iterable[Occurrence]) -> None:
        """The keys never go out. An earlier finding covers only one of now, even if a second one stands on the very same
        line."""
        available = Counter(key for key, _ in before)
        for key, row in after:
            if row.get("severity") == "warn":
                self.notes.append(f"{row['path']}: {row['message']} {row['fix']}")
            elif available[key]:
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
            "leaks_now": self.leaks_now,
            "unscanned": self.unscanned,
            "comparison_errors": self.errors,
            "comparison_notes": self.notes,
            "comments_can_go": sum(len(x[3]) for x in comments.can_go(self.comments)),
        }

    def fingerprint(self, fp: receipts.TreeFingerprint) -> receipts.TreeFingerprint:
        """A pass that compares never counts as one of the whole tree, nor the other way round, also for readers that are older
        than the comparison."""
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


class Unreadable(ValueError):
    """A program of this machine gave no answer that can be read here."""

    def __init__(self, tool: Sequence[str], root: Path, code: int) -> None:
        said = "answered something that this check cannot read"
        if code not in (0, 1):
            said = f"ended with {code}"
        if code == 2:
            said += ", as it does for a file or for settings that it cannot read"
        try:
            _, version = _run(root, [*tool, "--version"], 10)
        except OSError, subprocess.SubprocessError:
            version = b""
        known = re.match(rb"[\w-]+ \d[\w.+-]*", version)
        name = known[0].decode() if known else "a program of unknown version"
        place = shlex.join(tool).replace(str(Path.home()) + os.sep, "~/")
        super().__init__(f"{name} (`{place}`) {said}")


def _run(root: Path, cmd: Sequence[str], limit: int = 60) -> tuple[int, bytes]:
    """Somebody may force colors, for example in a pipeline. `NO_COLOR` goes first."""
    with subprocess.Popen(
        cmd,
        cwd=root,
        env=os.environ | {"NO_COLOR": "1"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            stdout, _ = child.communicate(timeout=limit)
        finally:
            finish_group(child)
    return child.returncode, stdout


def base_of(repo: Path) -> str:
    """The commit that counts as before: where the branch began, or in the main checkout its newest. A branch without a commit
    has none, but missing history is an error. Of several common ancestors the one counts that landing takes. Unrelated
    histories have no old findings to subtract, and Git answers the same where a cut history ends before the common commit."""
    if not (repo / ".git").exists():
        return ""
    head = git(
        repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing=True
    ).strip()
    if not head:
        ref = git(repo, "symbolic-ref", "HEAD").decode().strip()
        if git(repo, "for-each-ref", "--format=%(refname)", ref):
            raise ValueError("unreadable HEAD")
        return ""
    canonical = radar.canonical_workspace(repo)
    if canonical != repo:
        target = oid(
            git(canonical, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        )
        base = git(repo, "merge-base", target, head.decode(), missing=True)
        if not base:
            if parity.history_cut(repo):
                raise CutHistory
            return ""
        head = base.strip()
    return oid(head.decode())


def _prior(repo: Path, base: str, selected: list[str]) -> dict[str, BlobRef]:
    """A private index shows renames that nobody has staged. A copy beside its original doesn't inherit what that one is
    allowed."""
    if not base or not selected:
        return {}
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
    """A file with the marks of a clash need not be Python, nor text that can be read."""
    sources: dict[str, list[str]] = {}
    nodes: dict[str, dict[int, list[str]]] = {}
    marked: dict[str, dict[int, bytes]] = {}
    for finding in sensors.scan_paths(root, files, config=cfg):
        path = finding.path
        if finding.rule.startswith(("arch.alembic", sensors.STUMBLED)):
            signature = finding.message
        elif finding.rule == sensors.CLASH:
            if path not in marked:
                marked[path] = dict(clash_left.clashes((root / path).read_bytes()))
            signature = marked[path][finding.line].decode("latin-1")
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


def _bare(text: str) -> str:
    """Without line ends and indentation, so that it doesn't hang on how the lines were compared."""
    return "\n".join(line.strip() for line in text.split("\n"))


def _merge_sources(repo: Path, files: list[str]) -> list[dict[str, str]]:
    if not (repo / ".git").exists():
        return []
    merge = Repository.at(repo).gitdir / "MERGE_HEAD"
    if not merge.is_file():
        return []
    parents = [oid(line) for line in merge.read_text("ascii").splitlines()]
    sources: list[dict[str, str]] = []
    for commit in ("HEAD", *parents):
        refs = _prior(repo, commit, files)
        with tempfile.TemporaryDirectory(prefix="merge-") as folder:
            root = Path(folder)
            _stage(root, refs, repo)
            paths = {p: root / ref.path for p, ref in refs.items()}
            sources.append(
                {p: _bare(f.read_text("utf-8", "replace")) for p, f in paths.items()}
            )
    return sources


def _rule_rows(
    result: Comparison,
    repo: Path,
    prefix: str,
    found: dict[str, list[code_rules.Hit]],
    before: dict[str, Path],
    cfg: sensors.SensorConfig,
) -> None:
    parents = _merge_sources(repo, list(found)) if found else []
    for path, hits in sorted(found.items()):
        if cfg.ignores(path):
            continue
        data = (repo / path).read_bytes()
        text = data.decode("utf-8", "replace")
        was = before[path].read_bytes().decode("utf-8", "replace") if path in before else None  # fmt: skip
        where = code_rules.change(was, text)
        stood = _bare(was or "")
        said = [(one.first, one.text) for one in hits if one.rule == code_rules.PART + "comment"]  # fmt: skip
        for row in sensors.idle_marks(path, text, said, cfg):
            if where.at & {row.line, row.line + 1}:
                result.new.append({**row.to_dict(), "path": prefix + path, "category": "sensor"})  # fmt: skip
        scope, parts = where, hits
        sides = [side.get(path, "") + "\n" for side in parents]
        if sides:
            now = _bare(text) + "\n"
            changes = [code_rules.change(side, now).lines for side in sides]
            fresh = changes[0].intersection(*changes[1:])
            scope = code_rules.Change(fresh, fresh, {})
            parts = [h for h in hits if h.rule != code_rules.PART + "function"]
            parts = [
                h for h in parts if not fresh.isdisjoint(range(h.first, h.last + 1))
            ]
        strict = cfg.strict_python_comments and path.endswith((".py", ".pyi"))
        for hit in (
            *code_rules.faults(hits, where),
            *comments.faults(path, data, parts, scope, strict),
        ):
            if hit.rule in cfg.disabled_rules:
                continue
            if hit.rule == comments.RULE and any(
                _bare(hit.text) + "\n" in side for side in sides
            ):
                continue
            row = sensors.SensorFinding(
                hit.rule, prefix + path, hit.first, hit.says, hit.fix
            )
            result.new.append({**row.to_dict(), "category": "sensor"})
            if hit.rule == comments.RULE:
                old = _bare(hit.text) in stood
                some = result.comments.setdefault(repo, {}).setdefault(path, [])
                some.append(comments.Red(hit, old))


REAL: Final = ("--select=E9,F63,F7,F82",)
"""What of ruff's rules finds code that cannot run: no whole sentence, a name that is nowhere."""


def _ruff[T](
    root: Path,
    files: list[str],
    tool: list[str],
    ask: Sequence[str],
    read: Callable[[str], T],
) -> T:
    """What `read` makes of the answer to one call for all files.

    The program is the one of this machine, of any age. So nothing is asked for that it calls
    unstable, and an answer that is not understood is never taken for a good one.
    """
    code, answer = _run(root, [*tool, *ask, "--no-cache", "--", *files])
    try:
        if code not in (0, 1):
            raise ValueError("no whole answer")
        found = read(answer.decode())
        if bool(found) != bool(code):
            raise ValueError("the answer is not the one of this exit code")
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise Unreadable(tool, root, code) from exc
    return found


def _lint_rows(
    root: Path,
    files: list[str],
    tool: list[str],
    prefix: str,
    aliases: dict[str, str] | None = None,
    only: Sequence[str] = (),
) -> Iterable[Occurrence]:
    if not files:
        return
    allowed = set(files)

    def read(answer: str) -> list[tuple[str, str, str, int, int, int]]:
        found: list[tuple[str, str, str, int, int, int]] = []
        for row in cast(list[Row], json.loads(answer)):
            rel = Path(row["filename"]).relative_to(root).as_posix()
            if rel not in allowed or not row["code"]:
                raise ValueError("unexpected lint result")
            start, stop = row["location"], row["end_location"]
            place = int(start["row"]), int(stop["row"]), int(start["column"])
            found.append((rel, str(row["code"]), str(row["message"]), *place))
        return found

    sources: dict[str, list[str]] = {}
    ask = ("check", "--output-format=json", *only)
    for rel, code, message, start, stop, col in _ruff(root, files, tool, ask, read):
        if rel not in sources:
            sources[rel] = (root / rel).read_text().splitlines()
        source = "\n".join(sources[rel][start - 1 : stop]).strip()
        yield (
            ((aliases or {}).get(rel, rel), code, message, source),
            {
                "category": "lint",
                "rule": code,
                "path": prefix + rel,
                "line": start,
                "col": col,
            },
        )


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@\n")


def _lines(text: str) -> list[str]:
    """With their ends, and split only there. `splitlines` splits at a form feed too."""
    return list(io.StringIO(text, newline=""))


def _formatted(
    root: Path, files: set[str], answer: str
) -> dict[str, tuple[list[str], list[str]]]:
    """Each file that a diff of `ruff format --diff` changes: its lines now, and formatted.

    What the diff says of the lines now has to be what they are, or it was misread.
    A line that begins with a backslash says that the one before it has no line end. An empty line ends each file, and after a
    bare carriage return it looks like a part of it.
    """
    rows, at = _lines(answer), 0
    found: dict[str, tuple[list[str], list[str]]] = {}
    while at < len(rows):
        rel = rows[at].removeprefix("--- ").removesuffix("\n")
        if rel not in files or rel in found or rows[at + 1] != f"+++ {rel}\n":
            raise ValueError("not the diff of one of these files")
        at += 2
        hunks: list[tuple[int, list[list[str]]]] = []
        while at < len(rows) and (head := _HUNK.fullmatch(rows[at])):
            old, new = int(head[2] or 1), int(head[3] or 1)
            hunks.append((int(head[1]) - 1, part := []))
            at += 1
            while old > 0 or new > 0:
                mark, text = rows[at][0], rows[at][1:]
                at += 1
                if at < len(rows) and rows[at].startswith("\\"):
                    text = text.removesuffix("\n")
                    at += 1
                part.append([mark, text])
                old, new = old - (mark in " -"), new - (mark in " +")
                if mark not in " -+" or old < 0 or new < 0:
                    raise ValueError("not a line of a diff")
        if at < len(rows) and rows[at] == "\n":
            at += 1
        elif hunks and hunks[-1][1][-1][1].endswith("\r\n"):
            hunks[-1][1][-1][1] = hunks[-1][1][-1][1][:-1]
        else:
            raise ValueError("no end")
        lines = _lines((root / rel).read_bytes().decode("utf-8"))
        target: list[str] = []
        done = 0
        for start, part in hunks:
            stop = start + sum(mark in " -" for mark, _ in part)
            if start < done or lines[start:stop] != [t for m, t in part if m in " -"]:
                raise ValueError("a diff of something else")
            target += lines[done:start] + [t for m, t in part if m in " +"]
            done = stop
        found[rel] = lines, target + lines[done:]
        if lines == found[rel][1]:
            raise ValueError("a diff without a change")
    return found


def _parses(path: Path) -> bool:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse(path.read_bytes())
    except SyntaxError, ValueError:
        return False
    return True


def _format_rows(
    root: Path,
    files: list[str],
    tool: list[str],
    prefix: str,
    aliases: dict[str, str] | None = None,
) -> Iterable[Occurrence]:
    """From a diff, because one replacement of `--output-format=json` may span many separate edits, and older versions answer
    that unstable form in plain text."""
    if not files:
        return

    def read(answer: str) -> dict[str, tuple[list[str], list[str]]]:
        return _formatted(root, set(files), answer)

    changed = _ruff(root, files, tool, ("format", "--diff"), read)
    for rel, (lines, target) in changed.items():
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
    """The prior side gets the settings files that hold for these files, each in its folder."""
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
        """A match without a value to compare is never taken for one that was there before."""
        for match in review.filter(matches):
            hit = match.hit
            if hit.pattern_id.startswith("scan."):
                raise ValueError("incomplete leak scan")
            path = match.path
            if not old and hit.line:
                path = rename.get(path, path)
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
        scanned = False
        try:
            base = base_of(repo)
            result.bases.append(base)
            selected = [
                p for p in files if (repo / p).is_file() and not (repo / p).is_symlink()
            ]
            prior = _prior(repo, base, selected)
            if (repo / ".git").exists():
                review = review_for(Repository.at(repo))
                own = Comparison()
                _leaks(own, repo, prefix, files, prior, review)
                result.new += own.new
                result.older += own.older
                result.leaks_now += [*own.new, *own.older]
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
            scanned = True
            found = code_rules.scan(repo, selected) if include_sensors else {}
            if include_sensors:
                found = comments.unhidden(repo, selected, found)
            with tempfile.TemporaryDirectory(prefix="verify-parent-") as folder:
                parent = Path(folder).resolve()
                marked = {
                    p for p in selected if clash_left.clashes((repo / p).read_bytes())
                }
                source_prior = {
                    name: ref
                    for name, ref in prior.items()
                    if name in marked
                    or name in found
                    or name.endswith(
                        (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sh", ".bash")
                    )
                }
                _stage(parent, source_prior, repo)
                aliases = {ref.path: name for name, ref in source_prior.items()}
                broken = {
                    path
                    for path in aliases
                    if path.endswith(".py") and not _parses(parent / path)
                }
                if include_sensors:
                    result.add(
                        _sensor_rows(parent, list(aliases), cfg, prefix, aliases),
                        _sensor_rows(repo, selected, cfg, prefix),
                    )
                    before = {name: parent / ref.path for name, ref in source_prior.items()}  # fmt: skip
                    _rule_rows(result, repo, prefix, found, before, cfg)
                py = [p for p in selected if p.endswith(".py")]
                tool = tools(repo, "ruff") if py else None
                if tool:
                    old = [
                        prior[p].path
                        for p in py
                        if p in prior
                        and prior[p].path.endswith(".py")
                        and prior[p].path not in broken
                    ]
                    _configure(parent, repo, old)
                    only = () if needs.fits("ruff", repo) else REAL
                    if not only:
                        result.add(
                            _format_rows(parent, old, tool, prefix, aliases),
                            _format_rows(repo, py, tool, prefix),
                        )
                    result.add(
                        _lint_rows(parent, old, tool, prefix, aliases, only),
                        _lint_rows(repo, py, tool, prefix, only=only),
                    )
                result.notes += [
                    f"{prefix}{aliases[path]} could not be parsed before this change, "
                    "so what ruff and the code sensors find in it counts as new"
                    for path in sorted(broken)
                ]
            if base_of(repo) != base:
                raise ValueError("base changed")
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            RecursionError,
            HarnessError,
            subprocess.SubprocessError,
        ) as exc:
            why = (
                f": {exc}."
                if isinstance(exc, (CutHistory, Unreadable, code_rules.BrokenRule))
                else ""
            )
            if isinstance(exc, HarnessError) and exc.code == "leak_git_failed":
                why = f": {parity.unreadable(repo)}"
            if not scanned:
                result.unscanned.append(prefix or repo.name)
            result.errors.append(
                f"Could not compare {prefix or repo.name} ({type(exc).__name__}){why}"
            )
    return result


def tell_comments() -> None:
    """For the listener, in the form of a project's own check: which new comments of these files the rule refuses."""
    repo = Path.cwd()
    files = [one.removeprefix("./") for one in sys.argv[1:]]
    files = [p for p in files if (repo / p).is_file() and not (repo / p).is_symlink()]
    head = git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing=True)
    prior = _prior(repo, head.decode().strip(), files)
    found = code_rules.scan(repo, files, [code_rules.RULES / "parts.yml"])
    result = Comparison()
    rows: list[Row] = []
    with tempfile.TemporaryDirectory(prefix="comments-") as folder:
        before = {name: Path(folder) / ref.path for name, ref in prior.items()}
        _stage(Path(folder), prior, repo)
        cfg = sensors.load_config(radar.resolve_workspace(repo))
        _rule_rows(result, repo, "", comments.unhidden(repo, files, found), before, cfg)
        taken = {id(one) for *_, gone in comments.can_go(result.comments) for one in gone}  # fmt: skip
        for path, red in result.comments.get(repo, {}).items():
            stood = _bare(before[path].read_text("utf-8", "replace")) if path in before else ""  # fmt: skip
            text = (repo / path).read_text("utf-8", "replace")
            now, near = _bare(text), ["", *text.split("\n"), ""]
            for one in red:
                hit, bare = one.hit, _bare(one.hit.text)
                if now.count(bare) <= stood.count(bare):
                    continue
                lines = enumerate(hit.text.split("\n"), hit.first)
                line = next((n for n, words in lines if _bare(words) not in stood), hit.first)  # fmt: skip
                rule = hit.rule if id(one) in taken else comments.STAYS
                around = comments.flat(near[hit.first - 1 : hit.last + 2])
                rows.append(dict(path=path, line=line, column=1, rule=rule, message=hit.text, around=around))  # fmt: skip
    print(json.dumps({"tools": ["comments"], "findings": rows}))
    sys.exit(bool(rows))
