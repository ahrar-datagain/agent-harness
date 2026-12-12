"""Opt-in Git registration. Never replace a repository's hook directory."""

import json
import os
import re
import secrets
import shlex
import shutil
import stat
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from harness_core import files

from .model import Evidence, LeakError
from .repository import Repository, git, oid

INCLUDE = "harness-leak/hooks.config"
REMOVE = f"git config --local --fixed-value --unset-all include.path {INCLUDE}"
EVENTS = ("commit-msg", "pre-push")
OWNER = "agent-harness.leak.v1"


def _place(address: str) -> tuple[str, ...] | None:
    """Compare Git's effective endpoints, never their login credentials."""
    if not address or any(c in address for c in "\r\n\t"):
        return None
    if "://" not in address:
        if ":" not in address or address.index(":") > address.find("/") >= 0:
            return ("file", address)
        # Git's scp shorthand, including a login and an optional leading slash.
        alias, _, path = address.partition(":")
        if not alias or path.startswith(":"):
            return None
        address = "ssh://" + alias + "/" + path.removeprefix("/")
    try:
        parts = urlsplit(address)
        scheme = parts.scheme
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.query or parts.fragment or "%" in parts.path:
        return None
    if scheme == "file" and not parts.netloc:
        return ("file", parts.path)
    defaults = {
        "http": 80,
        "https": 443,
        "ssh": 22,
        "git+ssh": 22,
        "ssh+git": 22,
        "git": 9418,
    }
    if not host or scheme not in defaults or any(c.isspace() for c in host):
        return None
    path = parts.path.removeprefix("/").removesuffix("/").removesuffix(".git")
    if any(segment in ("", ".", "..") for segment in path.split("/")):
        return None
    service = "" if port is None or port == defaults[scheme] else f"{scheme}:{port}"
    return ("network", host.lower(), service, path)


def same_receiver(repo: Repository, name: str, destination: str) -> bool:
    """Recheck at push time. A fetch can add tips after the last protection run."""
    target = _place(destination)
    if target is None:
        return False
    fetches = [
        place
        for remote, place, kind in _endpoints(repo)
        if name == remote and kind == "fetch"
    ]
    return len(fetches) == 1 and _place(fetches[0]) == target


def probe(program: Path) -> bool:
    """A stored option or a zero exit from an ignored hook proves nothing."""
    with tempfile.TemporaryDirectory() as name:
        temp = Path(name)
        env = {
            "HOME": name,
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TEMPLATE_DIR": str(temp / "empty"),
            "LC_ALL": "C",
        }
        (temp / "empty").mkdir()
        try:
            git(temp, "init", "-q", executable=str(program), env=env)
            result = git(
                temp,
                "-c",
                "hook.example.event=commit-msg",
                "-c",
                "hook.example.command=printf checked >result",
                "hook",
                "run",
                "--ignore-missing",
                "commit-msg",
                executable=str(program),
                env=env,
            )
            return not result and (temp / "result").read_bytes() == b"checked"
        except OSError, LeakError:
            return False


def clients() -> list[tuple[Path, bool]]:
    primary = shutil.which("git")
    if not primary:
        raise LeakError("leak_git_failed", rule="G.2")
    programs = [
        Path(primary).absolute(),
        *(Path(d).absolute() / "git" for d in os.get_exec_path()),
        Path("/usr/bin/git"),
    ]
    seen: set[tuple[int, int]] = set()
    result: list[tuple[Path, bool]] = []
    for path in dict.fromkeys(programs):
        try:
            info = path.stat()
        except OSError:
            continue
        identity = info.st_dev, info.st_ino
        if (
            identity in seen
            or not stat.S_ISREG(info.st_mode)
            or not os.access(path, os.X_OK)
        ):
            continue
        seen.add(identity)
        result.append((path, probe(path)))
    return result


def command(event: str) -> str:
    # The fallback must live in Git's config so it also handles a missing script.
    if event == "commit-msg":
        fallback = (
            "echo 'Warning: harness unavailable. Commit not checked.' >&2; exit 0"
        )
    else:
        fallback = f"""echo 'Push not checked. Restore agent-harness if missing. In its current folder run' >&2
echo 'uv sync --frozen --reinstall-package harness-cli && export PATH="$PWD/.venv/bin:$PATH"' >&2
echo 'Then return to your project in the same terminal and run' >&2
echo 'harness leak protect' >&2
echo 'Retry the push. To remove protection instead, run in the project' >&2
echo '{REMOVE}' >&2
exit 1"""
    shell = f"""d=$(git rev-parse --git-common-dir) && test -f "$d/harness-leak/run" && sh "$d/harness-leak/run" {event} "$@" >&2 2>/dev/null
case $? in 42) exit 0;; 3|130) exit 1;; esac
{fallback}"""
    return "sh -c " + shlex.quote(shell) + " harness"


def config() -> bytes:
    return "".join(
        f'[hook "harness-{e}"]\n\tevent = {e}\n\tcommand = {json.dumps(command(e))}\n'
        for e in EVENTS
    ).encode()


def program() -> Path:
    """The stable console entry point regenerated by uv in the harness checkout."""
    return Path(sys.executable).absolute().with_name("harness")


def launcher() -> bytes:
    # Only the completed launcher signals success. A zero-byte or
    # truncated shell script can otherwise return zero without a check.
    return f"""#!/bin/sh
{shlex.quote(str(program()))} leak _hook "$@"
status=$?
test "$status" = 0 && exit 42
exit "$status"
""".encode()


@dataclass
class Approval:
    signature: str = field(repr=False)
    rule: str
    path: str
    line: int
    approved: bool = False


@dataclass(repr=False)
class State:
    owner: str = OWNER
    key: str = field(default_factory=lambda: secrets.token_hex(32))
    strict: bool = False
    identity: str = ""
    terms: list[str] = field(default_factory=list[str])
    remotes: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    stale: list[str] = field(default_factory=list[str])
    approvals: dict[str, Approval] = field(default_factory=dict[str, Approval])

    def evidence(self) -> Evidence:
        return Evidence(bytes.fromhex(self.key))

    def identity_token(self, person: tuple[str, str] | None) -> str:
        return self.evidence().token("identity", *person) if person else ""

    def remote(self, name: str, address: str) -> tuple[str, str]:
        evidence = self.evidence()
        return evidence.token("remote", name), evidence.token(
            "address", *(_place(address) or ("unknown", address))
        )

    def _tracking(self, repo: Repository) -> list[tuple[str, str, str]]:
        # set-url retains refs/remotes. A passed push (including a dry
        # run) establishes the new address, but proves nothing about those
        # old tips. Never use them as exclusions for the new receiver.
        evidence = self.evidence()
        result: list[tuple[str, str, str]] = []
        rows = repo.run(
            "for-each-ref",
            "--format=%(objectname) %(refname:strip=2)",
            "--",
            "refs/remotes/",
        )
        for row in rows.splitlines():
            raw, _, path = row.partition(b" ")
            name, slash, _ = path.partition(b"/")
            if slash:
                remote = evidence.token("remote", os.fsdecode(name))
                tip = oid(raw.decode("ascii"))
                result.append((remote, tip, evidence.token("tracking", remote, tip)))
        return result

    def remember(
        self, repo: Repository, current: list[tuple[str, str]], *, initial: bool = False
    ) -> None:
        changed: set[str] = set()
        for name, address in current:
            known = self.remotes.setdefault(name, [])
            if address not in known:
                known.append(address)
                changed.add(name)
        if changed and not initial:
            self.stale = sorted(
                set(self.stale).union(
                    fingerprint
                    for remote, _, fingerprint in self._tracking(repo)
                    if remote in changed
                )
            )

    def exclusions(self, repo: Repository, remote: str) -> list[str]:
        key = self.evidence().token("remote", remote)
        # Multiple receivers share a single tracking namespace. Even if
        # fetch now matches push, the tips may belong to another receiver.
        # Each receiver's own advertised previous tip is still authoritative.
        if len(self.remotes.get(key, ())) > 1:
            return []
        stale = set(self.stale)
        return [
            tip
            for name, tip, fingerprint in self._tracking(repo)
            if name == key and fingerprint not in stale
        ]


def private(repo: Repository) -> Path:
    return repo.common / "harness-leak"


def _text(value: files.JSON, pattern: str = "") -> str:
    if not isinstance(value, str) or (pattern and not re.fullmatch(pattern, value)):
        raise ValueError
    return value


def _flag(value: files.JSON) -> bool:
    if not isinstance(value, bool):
        raise ValueError
    return value


def _digest(value: files.JSON) -> str:
    return _text(value, "[0-9a-f]{64}")


def _decode(doc: files.JSON) -> State:
    if not isinstance(doc, dict) or doc["owner"] != OWNER:
        raise ValueError
    terms, remotes, approvals = doc["terms"], doc["remotes"], doc["approvals"]
    if (
        not isinstance(terms, list)
        or not isinstance(remotes, dict)
        or not isinstance(approvals, dict)
    ):
        raise ValueError
    stale = doc.get("stale", [])
    if not isinstance(stale, list):
        raise ValueError
    state = State(
        stale=[_digest(t) for t in stale],
        key=_digest(doc["key"]),
        strict=_flag(doc["strict"]),
        identity=_digest(doc["identity"]) if doc["identity"] != "" else "",
        terms=[_digest(t) for t in terms],
        # Earlier installations recorded only one address per name.
        remotes={
            _digest(k): [_digest(t) for t in v] if isinstance(v, list) else [_digest(v)]
            for k, v in remotes.items()
        },
    )
    for identifier, item in approvals.items():
        if not isinstance(item, dict):
            raise ValueError
        line = item["line"]
        if type(line) is not int or line < 0:
            raise ValueError
        state.approvals[_text(identifier, "[0-9a-f]{16}")] = Approval(
            _digest(item["signature"]),
            _text(item["rule"], "[a-z0-9.L_:-]+"),
            _text(item["path"]),
            line,
            _flag(item["approved"]),
        )
    return state


def load(repo: Repository) -> State | None:
    folder = private(repo)
    try:
        mode = folder.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISDIR(mode.st_mode)
        or mode.st_uid != os.geteuid()
        or mode.st_mode & 0o077
    ):
        raise LeakError("leak_state_invalid", rule="G.2")
    try:
        doc = files.read_state(folder / "state.json", default=False)
        if doc is False:
            if any(p.name not in ("lock", "lock.turn") for p in folder.iterdir()):
                raise ValueError
            return None
        return _decode(doc)
    except ValueError, TypeError, AttributeError, KeyError:
        raise LeakError("leak_state_invalid", rule="G.2") from None


def save(repo: Repository, state: State) -> None:
    files.atomic_write(
        private(repo) / "state.json",
        json.dumps(asdict(state), sort_keys=True).encode() + b"\n",
    )


def included(repo: Repository) -> bool:
    return INCLUDE.encode() in repo.run(
        "config", "--local", "-z", "--get-all", "include.path", missing=True
    ).split(b"\0")


def active(repo: Repository) -> bool:
    folder = private(repo)
    if not included(repo):
        return False
    try:
        for path, expected in [
            (folder / "hooks.config", config()),
            (folder / "run", launcher()),
        ]:
            if not stat.S_ISREG(path.lstat().st_mode) or path.read_bytes() != expected:
                return False
    except OSError:
        return False
    for event in EVENTS:
        name = "harness-" + event
        if (
            repo.run("hook", "list", "-z", event, missing=True)
            .split(b"\0")
            .count(name.encode())
            != 1
        ):
            return False
        for key, value in (("command", command(event)), ("event", event)):
            if (
                repo.run(
                    "config", "-z", "--get-all", f"hook.{name}.{key}", missing=True
                )
                != value.encode() + b"\0"
            ):
                return False
    return True


def register(repo: Repository, state: State) -> None:
    folder = private(repo)
    attached = included(repo)
    if not attached:
        for event in EVENTS:
            if repo.run(
                "config", "--get-regexp", rf"^hook\.harness-{event}\.", missing=True
            ):
                raise LeakError("leak_hook_conflict", rule="G.2")
    save(repo, state)
    files.atomic_write(folder / "run", launcher(), mode=0o700)
    files.atomic_write(folder / "hooks.config", config())
    if not attached:
        repo.run("config", "--local", "--add", "include.path", INCLUDE)
    if not active(repo):
        if not attached:
            remove(repo)
        raise LeakError("leak_hook_conflict", rule="G.2")


def remove(repo: Repository) -> None:
    if included(repo):
        repo.run(
            "config", "--local", "--fixed-value", "--unset-all", "include.path", INCLUDE
        )


def _endpoints(repo: Repository) -> list[tuple[str, str, str]]:
    # remote -v includes pushurl and Git's insteadOf/pushInsteadOf rewrites.
    result: list[tuple[str, str, str]] = []
    for line in os.fsdecode(repo.run("remote", "-v")).splitlines():
        name, _, rest = line.partition("\t")
        address, _, suffix = rest.rpartition(" ")
        if name and suffix in ("(push)", "(fetch)"):
            result.append((name, address, suffix[1:-1]))
    return result


def addresses(repo: Repository, state: State) -> list[tuple[str, str]]:
    return [
        state.remote(name, address)
        for name, address, kind in _endpoints(repo)
        if kind == "push"
    ]
