"""Offline preflight for a commit before it leaves the checkout."""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Never

from harness_core import leak, neighbours, neighbours_list, parity, paths, skills
from harness_core.errors import HarnessError
from harness_core.leak.registration import State
from harness_core.leak.repository import Repository, oid
from harness_core.leak.repository import export as export
from harness_core.leak.review import Review
from harness_core.skills import bundle

from . import private_list

# In the installed wheels, away from every checkout: each package loads from there, and the command answers.
WORKER = """import contextlib,io,json,sys
from importlib import import_module
from pathlib import Path
lib,names=Path(sys.argv[1]),sys.argv[2:]
sys.path[:0]=[str(lib)]
for name in names:
    origin=import_module(name).__file__
    assert origin and Path(origin).resolve()==lib/name/'__init__.py',f'{name} is not the installed one'
from harness_cli import main
from harness_core.decisions import database, model
with contextlib.redirect_stdout(io.StringIO()):
    assert main(['--help'])==0,'harness --help failed'
print(json.dumps(dict(packages=names,generation=(int(model.SCHEMA.rsplit("/",1)[1]),model.MEANING),marker=f'agent-harness/decision-sqlite/{database.FORMAT}')))
"""


STEP_S = 900
"""So long one step may take, only so that nothing hangs for ever. The same step takes 1 second on a machine with room and more than 60
on a busy one, and that says nothing about the commit."""


def resources_match(source: Path, installed: Path) -> bool:
    """Compare packaged data with the release tree."""

    def resource(root: Path) -> bytes:
        path = root / "skills/budgets.toml"
        if path.resolve() != path.absolute() or not path.is_file():
            raise ValueError
        return path.read_bytes()

    try:
        return resource(source) == resource(installed)
    except OSError, ValueError:
        return False


def late(exc: Exception) -> bool:
    """Whether it only says that something took too long. That is about whoever was busy then, and not about the commit."""
    return isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc, HarnessError) and exc.detail.get("reason") == "timeout"  # fmt: skip


def carry_skills(tree: Path, work: Path, candidate: str, pin: str) -> dict[str, Any]:
    """Publish the export's skills as an installation will, into the work folder only."""
    store = bundle.Store(work / "skill-releases", work / "skill-revisions")
    return bundle.emit(tree, store, revision=candidate, pin=pin).to_dict()


def scan_outputs(
    rules: leak.Ruleset, tree: Path, wheels: tuple[Path, ...]
) -> tuple[leak.Hit, ...]:
    hits = list(leak.scan_tree(rules, tree).hits)
    for wheel in wheels:
        hits.extend(leak.scan_archive(rules, wheel, path=wheel.name).hits)
    return tuple(hits)


def execute(
    command: Sequence[str], cwd: Path, env: dict[str, str], timeout: float = STEP_S
) -> bytes:
    """What it says. All that it started ends with it."""
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
            if process.returncode:
                raise subprocess.CalledProcessError(
                    process.returncode, Path(command[0]).name, stderr=stderr
                )
            return stdout
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError, PermissionError:
                if process.poll() is None:
                    process.kill()
            process.wait()


def build(
    tree: Path, work: Path, *, offline: bool = True
) -> tuple[tuple[Path, ...], Path]:
    """Build from the export and install alongside it, outside all source paths."""
    wheel_dir, environment = work / "wheels", work / "environment"
    env = {
        k: os.environ[k]
        for k in (
            "PATH",
            "HOME",
            "UV_CACHE_DIR",
            "XDG_CACHE_HOME",
            "UV_PYTHON_INSTALL_DIR",
            "TMPDIR",
        )
        if k in os.environ
    }
    env.update(UV_PYTHON_DOWNLOADS="never", UV_NO_PROGRESS="1")
    uv = ["uv", *["--offline"] * offline, "--no-config"]
    python = ["--python", sys.executable]
    execute(
        [
            *uv,
            "build",
            "--all-packages",
            "--wheel",
            "--out-dir",
            str(wheel_dir),
            *python,
        ],
        tree,
        env,
    )
    wheels = tuple(sorted(wheel_dir.glob("*.whl")))
    members = list((tree / "packages").glob("*/pyproject.toml"))
    if not wheels or len(wheels) != len(members):
        raise HarnessError("release_wheels_missing")
    # A frozen sync caches locked artifacts without the registry index
    # needed to resolve package names again. Reuse the lock in an empty env.
    execute(
        [
            *uv,
            "sync",
            "--frozen",
            "--no-install-workspace",
            "--link-mode",
            "copy",
            *python,
        ],
        tree,
        env | {"UV_PROJECT_ENVIRONMENT": str(environment)},
    )
    interpreter = ["--python", str(environment / "bin/python")]
    execute(
        [
            *uv,
            "pip",
            "install",
            "--no-deps",
            "--link-mode",
            "copy",
            *interpreter,
            *map(str, wheels),
        ],
        tree,
        env,
    )
    execute([*uv, "pip", "check", *interpreter], tree, env)
    (lib,) = (environment / "lib").glob("python*/site-packages")
    return wheels, lib


def observe(tree: Path, lib: Path, work: Path) -> dict[str, Any]:
    home = work / "home"
    home.mkdir()
    with TemporaryDirectory(
        dir="/dev/shm" if os.access("/dev/shm", os.W_OK | os.X_OK) else None
    ) as temp:
        env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "TMPDIR": temp,
            "PYTHONNOUSERSITE": "1",
        }
        packages = sorted(
            p.name
            for p in (tree / "packages").glob("*/src/*")
            if (p / "__init__.py").is_file()
        )
        # -I -S keeps user packages, editable installs and .pth files out.
        raw = execute(
            [sys.executable, "-ISB", "-c", WORKER, str(lib), *packages],
            home,
            env,
        )
        return json.loads(raw)


CORE = Path("packages/harness-core/src/harness_core")
SOURCE = Path("packages/harness-cli/src/harness_cli/release_check.py")


@dataclass(frozen=True)
class NewIdentity:
    commit: str
    role: str
    fingerprint: str


@dataclass(frozen=True)
class Changes:
    digest: str | None
    details: list[str]


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def changes(base: str, candidate: str, identities: tuple[NewIdentity, ...]) -> Changes:
    """What a person has to have seen before it leaves the house, bound to both commits."""
    rows = [(person.role, person.commit, person.fingerprint) for person in identities]
    details = [
        f"New {person.role} name and email. Inspect the first occurrence with "
        f"git show -s --format=raw --encoding=none --no-use-mailmap {person.commit}"
        for person in identities
    ]
    return Changes(
        digest(json.dumps([base, candidate, rows]).encode()) if rows else None, details
    )


def new_identities(
    repo: Repository, candidate: str, outgoing: Sequence[str]
) -> tuple[NewIdentity, ...]:
    """Read both sides in one walk. The range check proved the base is an ancestor."""
    # Raw headers keep the stored bytes. Pretty placeholders trim name whitespace.
    raw = repo.run(
        "rev-list",
        "--header",
        "--encoding=none",
        "--reverse",
        "--topo-order",
        candidate,
        "--",
    )
    pending = set(outgoing)
    public: set[bytes] = set()
    first: dict[bytes, tuple[str, str]] = {}
    for record in raw.removesuffix(b"\0").split(b"\0"):
        header = record.partition(b"\n\n")[0].split(b"\n")
        commit = oid(header[0].decode("ascii"))
        new = commit in pending
        pending.discard(commit)
        roles: set[bytes] = set()
        for line in header[1:]:
            role, _, value = line.partition(b" ")
            if role not in (b"author", b"committer"):
                continue
            pair, _, _ = value.rsplit(b" ", 2)
            if role in roles or b" <" not in pair or not pair.endswith(b">"):
                raise ValueError
            roles.add(role)
            if new:
                first.setdefault(pair, (commit, role.decode("ascii")))
            else:
                public.add(pair)
        if len(roles) != 2:
            raise ValueError
    if pending:
        raise ValueError
    # In a merge, an outgoing branch may precede the base in topological order.
    return tuple(
        NewIdentity(commit, role, digest(pair))
        for pair, (commit, role) in first.items()
        if pair not in public
    )


def history(
    repo: Repository, base: str, candidate: str, rules: leak.Ruleset
) -> tuple[list[str], tuple[NewIdentity, ...]]:
    """Strict range review without the daily hook's approvals, baseline or disk cache."""
    selection = repo.commit_range(f"{base}..{candidate}")
    identities = new_identities(repo, candidate, selection.commits)
    review = Review(repo, rules, State(strict=True), {}, None)
    proof = review.state.evidence()
    by_blob: dict[leak.BlobRef, str] = {}
    for commit, change in selection.changes.items():
        by_blob.update(dict.fromkeys(change.after, commit))
    leak.scan_git(
        rules,
        repo.root,
        blobs=list(by_blob),
        commits=selection.commits,
        paths_only=selection.gitlinks,
        evidence=proof,
    )
    # The pair review replaces private-list matching only for these commit
    # fields. A blob can have the same path. Built-in checks still apply.
    fields = {
        proof.token("path", f"commit:{role}-{field}")
        for role in ("author", "committer")
        for field in ("name", "email")
    }
    locations: dict[str, set[str]] = {}
    for item in review.filter(proof.matches):
        location = item.hit.render()
        if item.commit and item.path in fields:
            if item.hit.is_denylist:
                continue
            if item.hit.pattern_id == "person.email":
                location = (
                    "Set your Git email to a GitHub noreply address and rewrite the unpublished commits. "
                    + location
                )
        blob = leak.BlobRef(item.hit.path, item.source)
        commit = by_blob.get(blob, item.source)
        locations.setdefault(location, set()).add(commit[:12])
    return [
        f"{location} in {', '.join(sorted(commits))}"
        for location, commits in locations.items()
    ], identities


def resolve(repo: Repository, ref: str) -> str:
    return oid(
        repo.run("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        .decode()
        .strip()
    )


def checker_version(repo: Repository, base: str, candidate: str) -> str | None:
    """Identify a checkout or frozen export by the actual command and comparison code."""
    from harness_core import leak as scanner

    paths = {
        SOURCE: Path(__file__),
        CORE / "leak": Path(scanner.__file__).parent,
    }
    local = {p: q for p, q in paths.items() if q.is_file()}
    local.update({CORE / "leak" / p.name: p for p in paths[CORE / "leak"].glob("*.py")})
    for commit in dict.fromkeys((resolve(repo, "HEAD"), base, candidate)):
        objects = repo.run("ls-tree", "-r", "-z", commit, "--", *map(str, paths)).split(
            b"\0"
        )
        expected = {
            Path(os.fsdecode(path)): meta.split()[-1].decode()
            for row in objects
            if row
            for meta, path in [row.split(b"\t", 1)]
        }

        def matches(key: Path, path: Path) -> bool:
            raw = path.read_bytes()
            return hashlib.new(
                "sha1" if len(commit) == 40 else "sha256",
                f"blob {len(raw)}\0".encode() + raw,
            ).hexdigest() == expected.get(key)

        if all(matches(k, p) for k, p in local.items()):
            return commit
    return None


def binding(
    repo: Repository, commit: str, tree: Path, data: dict[str, Any], release: str | None
) -> dict[str, Any]:
    # The conservative reader floor starts at the last change of the record or storage reader.
    decisions = CORE / "decisions"
    floor = oid(
        repo.run(
            "log",
            "-1",
            "--format=%H",
            commit,
            "--",
            str(decisions / "*.py"),
        )
        .decode()
        .strip()
    )
    versions = {
        p.stem: digest(p.read_bytes())
        for p in sorted((tree / CORE / "checks").glob("*.py"))
        if p.stem != "__init__"
    }
    return dict(
        commit=commit,
        tree=oid(repo.run("rev-parse", commit + "^{tree}").decode().strip()),
        decision_format=data["generation"][0],
        decision_meaning=data["generation"][1],
        reads=[data["generation"]],
        writes=data["generation"],
        marker=data["marker"],
        skills=release,
        rules=versions,
        oldest_reader=floor,
    )


def check(args: argparse.Namespace, work: Path, report: dict[str, Any]) -> None:
    notes: list[str] = report["not_checked"]
    holds: list[str] = report["holds"]
    mark = time.monotonic()

    def stage(part: str) -> None:
        nonlocal mark
        report["seconds"][part] = round(time.monotonic() - mark, 3)
        mark = time.monotonic()

    repo = Repository.current()
    report["retry"] = (
        "Fetch origin main or supply --base with a full local commit. Check --candidate."
    )
    base = resolve(repo, args.base or "refs/remotes/origin/main")
    if args.base and base != args.base:
        raise ValueError
    candidate = resolve(repo, args.candidate)
    behind = len(parity.outside(repo.root, [base], [candidate]))
    checker = checker_version(repo, base, candidate)
    report.update(
        checker=checker,
        behind=behind,
        base=base,
        candidate=candidate,
        base_source="explicit" if args.base else "origin/main",
    )
    fetch = repo.gitdir / "FETCH_HEAD"
    report["fetch_age_seconds"] = (
        int(max(0, time.time() - fetch.stat().st_mtime)) if fetch.is_file() else None
    )
    if not args.base:
        notes.append(
            "This uses the last local fetch. Run git fetch origin main to refresh it before checking."
        )
    if behind:
        label = "Published main" if not args.base else "The selected base"
        noun = "commit" if behind == 1 else "commits"
        holds.append(
            f"{label} has {behind} {noun} the candidate lacks. Merge or rebase first, then run the check again."
        )
        return
    if base == candidate:
        report["message"] = (
            "Nothing to release. The candidate and base are the same commit."
        )
        return
    stage("range")
    if not checker:
        holds.append(
            "Checking code does not match the base, candidate or current checkout. Run from a clean approved export."
        )
    if checker == candidate:
        notes.append(
            f"Candidate checked itself. For an independent check, run the checker from the approved base with harness release check --base {base} --candidate {candidate}."
        )
    report["retry"] = "Check the private list and the local Git history, then retry."
    private, notice = private_list.read()
    policy = leak.Ruleset.local(private)
    if notice:
        notes.append("Private names were not checked. " + notice)
    findings, identities = history(repo, base, candidate, policy)
    report["findings"] = findings
    if findings:
        holds.append(
            "These commits are outside the approved base. Before pushing, ask the author or lead to rewrite the unpublished commits to remove each finding."
        )
    stage("history")

    tree = work / "candidate"
    report["retry"] = "Check the export of the candidate."
    export(repo, candidate, tree)
    delta = changes(base, candidate, identities)
    accepted = bool(delta.digest and args.accept == delta.digest)
    report.update(changes=delta.details, digest=delta.digest, accepted=accepted)
    if delta.digest and not accepted:
        holds.append(
            f"Review the listed changes, then rerun harness release check --base {base} --candidate {candidate} --accept {delta.digest}"
        )
    elif args.accept and not accepted:
        holds.append("There are no changes to accept. Remove --accept and rerun.")
    report["retry"] = (
        "Validate the candidate with harness skills validate and check the package version."
    )
    if args.source:
        findings.extend(hit.render() for hit in scan_outputs(policy, tree, ()))
        if findings and not holds:
            holds.append("Remove the flagged output and rebuild.")
        stage("outputs")
        return
    release = None
    try:
        version = tomllib.loads((tree / "pyproject.toml").read_text())["project"][
            "version"
        ]
        release = skills.validate(
            tree, harness_version=version, ruleset=policy
        ).release_id
    except HarnessError as exc:
        holds.append(
            f"Run harness skills validate in the export and correct {exc.code}."
        )
    if release is not None:
        report["retry"] = (
            "Check that the export's skills can be published with harness skills bundle."
        )
        try:
            report["skills_bundle"] = carry_skills(tree, work, candidate, release)
        except HarnessError as exc:
            holds.append(
                f"The export's skills could not be published as a bundle. Correct {exc.code} and rerun."
            )
    stage("skills")

    @contextmanager
    def diagnostics(phase: str) -> Generator[None]:
        try:
            yield
        except subprocess.CalledProcessError as exc:
            raw = exc.stderr or b""
            code = f"release_{phase}_failed"
            if phase == "build" and (
                b"wasn't found in the cache" in raw or b"not found in the cache" in raw
            ):
                code = "release_cache_missing"
                report["retry"] = (
                    "Run uv sync --frozen with network access in a trusted checkout "
                    "of this version, then rerun the release check."
                )
            # uv prints its error before hints. Python puts the exception last.
            lines = raw.decode("utf-8", "replace").strip().splitlines()
            if lines:
                line = next((s for s in lines if s.startswith("error: ")), lines[-1])
                report["diagnostic"] = (
                    line
                    if line.isprintable()
                    and "/" not in line
                    and "\\" not in line
                    and leak.scan_text(policy, line).ok
                    else "Diagnostic withheld by the privacy check."
                )
            raise HarnessError(code) from None

    report["retry"] = "Check the candidate's build and locked dependencies, then retry."
    with diagnostics("build"):
        wheels, lib = build(tree, work)
    report["wheels"] = [wheel.name for wheel in wheels]
    stage("build_install")
    report["retry"] = (
        "Check the exported files and built wheel archives with harness leak scan --tree."
    )
    output = scan_outputs(policy, tree, wheels)
    if output:
        findings.extend(hit.render() for hit in output)
        holds.append("Remove the flagged output and rebuild.")
    if not resources_match(tree / CORE, lib / "harness_core"):
        holds.append("Include the skills budgets in the core wheel, then rebuild.")
    stage("outputs")

    report["retry"] = (
        "Check the installed modules and dependencies in the candidate export."
    )
    with diagnostics("worker"):
        data = observe(tree, lib, work)
    stage("installed")
    report["retry"] = "Verify the decision and storage versions."
    report["binding"] = binding(repo, candidate, tree, data, release)


def unused(now: float) -> str:
    """The commands that nobody has called in two weeks, on whichever machine. Two names of the same command are one."""
    from harness_cli import _COMMANDS  # pyright: ignore[reportPrivateUsage]

    said: list[dict[str, float]] = []
    with suppress(*neighbours.broken()), neighbours.opened(paths.resolve().state) as db:
        said = [part.said.get("called", {}) for part in neighbours_list.parts(db) if part.name == neighbours_list.THREADS] if db else []  # fmt: skip
    if not (counts := [one for one in said if one]):
        return "not known here"
    used = {_COMMANDS.get(name) for one in counts for name, when in one.items() if when > now - 14 * 86_400}  # fmt: skip
    return f"{', '.join(sorted(name for name, to in _COMMANDS.items() if to not in used)) or 'none'} ({len(counts)} machines count, all since {time.strftime('%d %b', time.localtime(max(one.get('since', now) for one in counts)))}, and {len(said) - len(counts)} don't yet)"  # fmt: skip


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Use harness release check --help for usage.\n")


def run(argv: Sequence[str]) -> int:
    parser = Parser(prog="harness release", allow_abbrev=False)
    parser.add_argument("action", choices=["check"])
    parser.add_argument(
        "--base", help="approved full commit (default last fetched origin/main)"
    )
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--accept", metavar="DIGEST")
    parser.add_argument(
        "--source",
        action="store_true",
        help="only what needs the history and the private names, without building anything",
    )
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(str(exc.code))
    if args.base and not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", args.base):
        print("Use --base with a full commit ID.", file=sys.stderr)
        return 2
    report: dict[str, Any] = {
        "checker": None,
        "holds": [],
        "not_checked": [],
        "seconds": {},
        "retry": "Run inside the Git repository.",
    }
    start = time.monotonic()
    try:
        with TemporaryDirectory() as work:
            check(args, Path(work).resolve(), report)
    except Exception as exc:
        report["error"] = exc.code if isinstance(exc, HarnessError) else "unavailable"
        if late(exc):
            report["error"] = "late"
            report["retry"] = "A step came to no end in time, which says nothing about the commit. Try again."  # fmt: skip
        report["verdict"] = "unchecked"
        status = 1
    else:
        report.pop("retry")
        status = 3 if report["holds"] else 0
        report["verdict"] = (
            "hold" if status else "empty" if "message" in report else "pass"
        )
    report["seconds"]["total"] = round(time.monotonic() - start, 3)
    if args.json:
        print(json.dumps(report))
    else:
        print("Checker", report["checker"] or "unverified")
        if "base" in report:
            print(
                "Base",
                report["base"],
                report["base_source"],
                "last fetch age in seconds",
                report["fetch_age_seconds"],
            )
            print("Candidate", report["candidate"])
        for label in ("changes", "holds", "not_checked"):
            for message in report.get(label, ()):
                print(label.replace("_", " ").capitalize(), message)
        if "message" in report:
            print(report["message"])
        findings = report.get("findings", [])
        # Keep a terminal page readable. The machine report retains every finding.
        preview = 20
        for line in findings[:preview]:
            print("Finding", line)
        if len(findings) > preview:
            print(
                f"Showing {preview} of {len(findings)} findings. Rerun with --json to see all."
            )
        if report.get("accepted"):
            print("Caller accepted", report["digest"])
        if "skills_bundle" in report:
            print("Skills bundle", report["skills_bundle"]["release_id"])
        if "diagnostic" in report:
            print("Diagnostic", report["diagnostic"])
        print("Called by nobody:", unused(time.time()))
        print("Seconds", json.dumps(report["seconds"]))
        print(
            report["verdict"].upper(), report.get("error", ""), report.get("retry", "")
        )
    return status
