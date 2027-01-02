import hashlib
import os
import re
import shlex
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, NamedTuple
from urllib.parse import quote, unquote

from harness_core import machines, paths, processes, vault_rules
from harness_core.leak.repository import OID

HOPS: Final = 4
TOTAL_S: Final = 20.0
ASK_S: Final = 12.0
_URL: Final = re.compile(r"([a-z][a-z0-9+.-]*)://([^/]*)(/.*)?", re.IGNORECASE)
_SCP: Final = re.compile(r"(?:[^@/:\s]+@)?(\[[^\]]+\]|[^/:\s]+):(.+)")
_USUAL: Final = {"http": "80", "https": "443", "git": "9418"}
_WHERE: Final = ("rev-parse", "--path-format=absolute", "--git-common-dir", "--is-shallow-repository", "--show-prefix")
_ORIGIN: Final = ("ls-remote", "--get-url", "origin")
_FIRST: Final = ("rev-list", "--first-parent", "--max-parents=0")
_INPUTS: Final = f'git {" ".join(_WHERE)} && tip=$(git rev-parse --verify HEAD) && echo "$tip" && git {" ".join(_ORIGIN)} && git remote'
_ASK: Final = f'{_INPUTS} && GIT_NO_LAZY_FETCH=1 git {" ".join(_FIRST)} "$tip" && {_INPUTS} && echo .'


class Leads(NamedTuple):
    machine: str
    path: str
    host: str = ""


class _Inputs(NamedTuple):
    folder: str
    head: str
    origin: str
    others: tuple[str, ...] = ()


def _left(until: float) -> float:
    left = until - time.monotonic()
    if left <= 0:
        raise vault_rules.no("repository_unverified", reason="timeout")
    return left


def _run(call: Sequence[str], until: float, seconds: float | None = None, text: str | None = None) -> str:
    end = until if seconds is None else min(until, time.monotonic() + seconds)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    _left(end)
    with subprocess.Popen(
        call,
        env=env,
        stdin=subprocess.DEVNULL if text is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    ) as child:
        try:
            out, _ = child.communicate(text, timeout=_left(end))
        finally:
            processes.finish_group(child)
    _left(end)
    if child.returncode:
        raise vault_rules.no("repository_unverified", reason="git")
    if (out and not out.endswith("\n")) or "\0" in out:
        raise vault_rules.no("repository_unverified", reason="incomplete")
    return out.removesuffix("\n")


def _first(value: str, head: str) -> str:
    if not OID.fullmatch(value) or len(value) != len(head) or not value.strip("0"):
        raise vault_rules.no("repository_unverified", reason="incomplete")
    return value[:12]


def _inputs(lines: list[str]) -> _Inputs:
    if len(lines) != 5:
        raise vault_rules.no("repository_unverified", reason="incomplete")
    folder, shallow, prefix, head, url = lines
    if not Path(folder).is_absolute() or shallow != "false" or prefix or not url or url != url.strip() or not url.isprintable():
        raise vault_rules.no("repository_unverified", reason="incomplete")
    if not OID.fullmatch(head) or not head.strip("0"):
        raise vault_rules.no("repository_unverified", reason="incomplete")
    return _Inputs(folder, head, "" if url == "origin" else url)


def _read(repo: Path, until: float) -> _Inputs:
    git = ["git", "-C", str(repo)]
    where = _run([*git, *_WHERE, "--verify", "HEAD"], until)
    at = _inputs([*where.split("\n"), _run([*git, *_ORIGIN], until)])
    if at.origin:
        return at
    others: list[str] = []
    for line in _run([*git, "remote", "-v"], until).splitlines():
        row = re.fullmatch(r"(\S+)\t(.+) \((fetch|push)\)(?: \[.*\])?", line)
        if not row or row[1] == "origin":
            raise vault_rules.no("repository_unverified", reason="incomplete")
        if row[3] == "fetch":
            others.append(row[2])
    return at._replace(others=tuple(others))


@dataclass(frozen=True)
class Proof:
    conf: paths.HarnessPaths
    until: float = field(init=False, default_factory=lambda: time.monotonic() + TOTAL_S)

    def remaining(self) -> float:
        return _left(self.until)

    def repositories(self, repos: Sequence[Path]) -> list[tuple[str, str, str]]:
        requested = tuple(repos)
        try:
            members = list(dict.fromkeys(requested))
            check = _Check(self.conf, self.until, members)
            results = {repo: check.repository(repo) for repo in members}
            for repo, before in check.seen.items():
                if _read(repo, check.until) != before:
                    raise vault_rules.no("repository_unverified", reason="changed")
            self.remaining()
            return [results[repo] for repo in requested]
        except subprocess.TimeoutExpired:
            raise vault_rules.no("repository_unverified", reason="timeout") from None
        except OSError, subprocess.SubprocessError:
            raise vault_rules.no("repository_unverified", reason="git") from None
        except ValueError:
            raise vault_rules.no("repository_unverified", reason="incomplete") from None


class _Check:
    def __init__(self, conf: paths.HarnessPaths, until: float, members: Sequence[Path]):
        self.conf = conf
        self.until = until
        self.seen = {repo: _read(repo, until) for repo in members}
        self.roots: dict[tuple[str, str], str] = {}
        self.away: dict[Leads, str] = {}

    def first(self, repo: Path, at: _Inputs) -> str:
        key = at.folder, at.head
        if key not in self.roots:
            value = _run(["git", "-C", str(repo), *_FIRST, at.head], self.until)
            self.roots[key] = _first(value, at.head)
        return self.roots[key]

    def repository(self, repo: Path) -> tuple[str, str, str]:
        at = self.seen[repo]
        name = re.split(r"[/:]", _bare(at.origin))[-1] or repo.name
        first = self.first(repo, at)
        for _ in range(HOPS):
            if repo not in self.seen:
                self.seen[repo] = _read(repo, self.until)
            at = self.seen[repo]
            if at.origin:
                found = _leads(self.conf, at.origin, repo, self.until)
            else:
                others = (_leads(self.conf, url, repo, self.until) for url in at.others)
                found = next((one for one in others if one.machine), None)
            if found is None:
                return name, first, _root(vault_rules.here(self.conf), at.folder, self.first(repo, at))
            if found.host:
                return name, first, f"{found.host}/{found.path}"
            if found.machine:
                if found not in self.away:
                    self.away[found] = _asked(self.conf, found, self.until)
                return name, first, self.away[found]
            repo = Path(found.path)
        raise vault_rules.no("repository_unverified", reason="incomplete")


def _bare(url: str) -> str:
    return re.sub(r"\.git\Z", "", url.rstrip("/"), flags=re.IGNORECASE).rstrip("/")


def _root(machine: str, folder: str, first_: str) -> str:
    if not machine or not folder or not first_:
        raise vault_rules.no("repository_unverified", reason="incomplete")
    said = f"{machine}\n{folder}\n{first_}".encode()
    return "=" + hashlib.sha256(said).hexdigest()[:16]


def _leads(conf: paths.HarnessPaths, url: str, repo: Path, until: float) -> Leads:
    scheme = port = ""
    if found := _URL.fullmatch(url):
        scheme, host, path = found[1].lower(), found[2], found[3] or ""
        host = host.rpartition("@")[2]
        if at := re.search(r":(\d*)\Z", host):
            host, port = host[: at.start()], at[1]
        path = unquote(re.sub("%2f", "%252F", path, flags=re.IGNORECASE), errors="surrogateescape")
        if scheme == "file":
            if not path:
                raise vault_rules.no("repository_unverified", reason="incomplete")
            return Leads("", path)
        path = path[1:] if path.startswith("/~") else path
        ssh = "ssh" in scheme
    elif found := _SCP.fullmatch(url):
        host, path, ssh = found[1], found[2], True
    else:
        return Leads("", str(repo / url))
    if not host or not _bare(path.strip("/")) or any(one.isspace() for one in host):
        raise vault_rules.no("repository_unverified", reason="incomplete")
    host = host.lower()
    if ssh and (machine := _ours(conf, host)):
        return Leads(machine, path)
    if ssh:
        host = _behind(host, port, until)
    elif port and port != _USUAL.get(scheme):
        host += f":{port}"
    plain = quote(_bare(path.strip("/")).lower(), safe="/:@+", errors="surrogateescape")
    return Leads("", plain.replace("~", "%7E"), quote(host, safe=":[]"))


def _behind(host: str, port: str, until: float) -> str:
    said = _run(["ssh", "-G", *["-p", port] * bool(port), "--", host], until, 5)
    ask = r"^(hostname|port|proxyjump|proxycommand) (.+)"
    all_ = dict(re.findall(ask, said, re.MULTILINE))
    if "hostname" not in all_ or not all_.get("port", "").isdecimal():
        raise vault_rules.no("repository_unverified")
    real = all_["hostname"].lower()
    if real == host or ("." in host and real.endswith(f".{host}")):
        real = host
    else:
        port = all_.get("port", port)
    parts = [real] + [port] * (port not in ("", "22"))
    ways = [re.sub(r"[^\s,@/]+@", "", all_.get(one, "none")) for one in ("proxyjump", "proxycommand")]
    if {*ways} != {"none"}:
        way = hashlib.sha256("\n".join(ways).encode()).hexdigest()
        parts.append(f"way-{way[:12]}")
    return ":".join(parts)


def _ours(conf: paths.HarnessPaths, host: str) -> str:
    for one, row in machines.load(conf).items():
        if host in (one.lower(), str(row["ssh"]).rpartition("@")[2].lower()):
            return one
    return ""


def _asked(conf: paths.HarnessPaths, at: Leads, until: float) -> str:
    row = machines.load(conf).get(at.machine)
    if row is None:
        raise vault_rules.no("repository_unverified")
    there = machines.reach(row)
    home = "~/" if at.path.startswith("~/") else ""
    command = f"cd {home}{shlex.quote(at.path.removeprefix('~/'))} && {{ {_ASK}; }}"
    out = _run([*there.reach, there.shell or command], until, ASK_S, f"{command}\nexit\n" if there.shell else None)
    remote, first = _answer(out)
    if not remote.origin:
        return _root(at.machine, remote.folder, first)
    found = _leads(conf, remote.origin, Path(remote.folder), until)
    if not found.host:
        raise vault_rules.no("repository_unverified")
    return f"{found.host}/{found.path}"


def _answer(out: str) -> tuple[_Inputs, str]:
    lines = out.split("\n")
    if lines.pop() != ".":
        raise vault_rules.no("repository_unverified")
    middle = len(lines) // 2
    if middle < 5 or lines[:middle] != lines[middle + 1 :]:
        raise vault_rules.no("repository_unverified")
    remote = _inputs(lines[:5])
    if bool(remote.origin) != ("origin" in lines[5:middle]):
        raise vault_rules.no("repository_unverified")
    return remote, _first(lines[middle], remote.head)
