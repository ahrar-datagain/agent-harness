"""Where a repository comes from, the same for all its clones on all machines.

That is the host and the path of its origin. Neither its name nor its first commit will do: two customers can each have a
fork of one template, under the same name. A clone can also come from another folder, or straight from one of our own
machines. Then it is what that one is, so we follow it there. A repository that comes from nowhere is the source itself.

Nothing is guessed. If a machine does not answer, it is not known where the clone comes from, and it counts as itself.
"""

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import quote, unquote

from harness_core import files, machines, paths, vault_rules
from harness_core.errors import HarnessError

HOPS: Final = 4
ASK_S: Final = 12.0
KEEP_S: Final = 86_400
AGAIN_S: Final = 600
"""How long an answer of another machine counts, and how long nobody asks again after none."""
MOST: Final = 200
_URL: Final = re.compile(r"([a-z][a-z0-9+.-]*)://([^/]*)(/.*)?", re.IGNORECASE)
_SCP: Final = re.compile(r"(?:[^@/:\s]+@)?(\[[^\]]+\]|[^/:\s]+):(.+)")
_USUAL: Final = {"http": "80", "https": "443", "git": "9418"}
_FIRST: Final = ("rev-list", "--first-parent", "--max-parents=0", "HEAD")
_ASK: Final = (
    "git ls-remote --get-url origin; git rev-parse --path-format=absolute --git-common-dir;"
    f' echo "$(git {" ".join(_FIRST)} | tail -n 1)."'
)


class Leads(NamedTuple):
    machine: str
    """One of our own, or nothing."""
    path: str
    host: str = ""
    """Somebody else's, or nothing. Without both it is a folder of this machine."""


def git(repo: Path, *args: str) -> str:
    """What Git says of this repository, or nothing. A hook of Git names another one in its environment."""
    return _run(["git", "-C", str(repo), *args], 10)


def _run(call: Sequence[str], seconds: float, text: str | None = None) -> str:
    """Empty too if the answer is no text, or an address has a sign that no command takes."""
    env = {key: value for key, value in os.environ.items() if key[:4] != "GIT_"}
    more: dict[str, Any] = {"stdin": subprocess.DEVNULL} if text is None else {"input": text}  # fmt: skip
    try:
        done = subprocess.run(call, capture_output=True, text=True, env=env, timeout=seconds, **more)  # fmt: skip
    except OSError, subprocess.SubprocessError, ValueError:
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def first(repo: Path) -> str:
    """Its first commit, or nothing before that."""
    return git(repo, *_FIRST).split("\n")[-1][:12]


def of(conf: paths.HarnessPaths, repo: Path) -> tuple[str, str]:
    """What people call it, which is the last part of the address or its folder, and where it comes from, or nothing if that
    cannot be said now."""
    url = _origin(repo)
    name = re.split(r"[/:]", _bare(url))[-1] or repo.name
    for _ in range(HOPS):
        found = _leads(conf, url, repo) if url else _elsewhere(conf, repo)
        if found is None:
            folder = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")  # fmt: skip
            return name, _root(vault_rules.here(conf), folder, first(repo))
        if found.host:
            return name, f"{found.host}/{found.path}"
        if found.machine:
            return name, _there(conf, found)
        repo = Path(found.path)
        url = _origin(repo)
    return name, ""


def _bare(url: str) -> str:
    """Without the ending that everybody may leave out."""
    return re.sub(r"\.git\Z", "", url.rstrip("/"), flags=re.IGNORECASE).rstrip("/")


def _origin(repo: Path) -> str:
    url = git(repo, "ls-remote", "--get-url", "origin")
    return _said(url)


def _said(url: str) -> str:
    """Git says the name itself if there is no origin."""
    return "" if url == "origin" else url


def _elsewhere(conf: paths.HarnessPaths, repo: Path) -> Leads | None:
    """Without an origin: another one of our machines that it has as a remote. A stranger's says nothing, it can be the one
    that this was forked from. Git says each as it goes to it, so `insteadOf` counts."""
    urls = re.findall(r"^\S+\t(.+) \(fetch\)", git(repo, "remote", "-v"), re.MULTILINE)
    all_ = (_leads(conf, one, repo) for one in urls)
    return next((one for one in all_ if one.machine), None)


def _root(machine: str, folder: str, first_: str) -> str:
    """A repository that comes from nowhere: this one in this folder, and not another one that comes there later. Nobody else
    learns the path."""
    if not folder or not first_:
        return ""
    said = f"{machine}\n{folder}\n{first_}".encode()
    return "=" + hashlib.sha256(said).hexdigest()[:16]


def _leads(conf: paths.HarnessPaths, url: str, repo: Path) -> Leads:
    """Where an address leads. The same one is written in several ways: over ssh and https, with a user, the usual port, or an
    ending. With another port it can be another server. It is read as Git and the site do it, so a slash that is written as a
    number parts no folders. What comes out has none of the signs that part one project from the next."""
    scheme = port = ""
    if found := _URL.fullmatch(url):
        scheme, host, path = found[1].lower(), found[2], found[3] or ""
        host = host.rpartition("@")[2]
        if at := re.search(r":(\d*)\Z", host):
            host, port = host[: at.start()], at[1]
        path = unquote(re.sub("%2f", "%252F", path, flags=re.IGNORECASE), errors="surrogateescape")  # fmt: skip
        if scheme == "file":
            return Leads("", path)
        path = path[1:] if path.startswith("/~") else path
        ssh = "ssh" in scheme
    elif found := _SCP.fullmatch(url):
        host, path, ssh = found[1], found[2], True
    else:
        return Leads("", str(repo / url))
    host = host.lower()
    if ssh and (machine := _ours(conf, host)):
        return Leads(machine, path)
    if ssh:
        host = _behind(host, port)
    elif port and port != _USUAL.get(scheme):
        host += f":{port}"
    plain = quote(_bare(path.strip("/")).lower(), safe="/:@+", errors="surrogateescape")
    return Leads("", plain.replace("~", "%7E"), quote(host, safe=":[]"))


def _behind(host: str, port: str) -> str:
    """The host that a name out of the settings of ssh stands for, as people have it who use two accounts on one site. Two
    names can lead through one gate to two servers, and then the port parts them. And one name can mean another server in
    each net, so the way into it counts too: rather two projects too many than the key of one for the other. A site can have
    another address for ssh and stays the same one. Whoever signs in on the way says nothing of where it is."""
    said = _run(["ssh", "-G", *["-p", port] * bool(port), "--", host], 5)
    ask = r"^(hostname|port|proxyjump|proxycommand) (.+)"
    all_ = dict(re.findall(ask, said, re.MULTILINE))
    real = str(all_.get("hostname", host)).lower()
    if real == host or ("." in host and real.endswith(f".{host}")):
        real = host
    else:
        port = all_.get("port", port)
    parts = [real] + [port] * (port not in ("", "22"))
    ways = [re.sub(r"[^\s,@/]+@", "", all_.get(one, "none")) for one in ("proxyjump", "proxycommand")]  # fmt: skip
    if {*ways} != {"none"}:
        way = hashlib.sha256("\n".join(ways).encode()).hexdigest()
        parts.append(f"way-{way[:12]}")
    return ":".join(parts)


def _ours(conf: paths.HarnessPaths, host: str) -> str:
    for one, row in machines.load(conf).items():
        if host in (one.lower(), str(row["ssh"]).rpartition("@")[2].lower()):
            return one
    return ""


def _there(conf: paths.HarnessPaths, at: Leads) -> str:
    """Of a repository on another machine: what its origin is. Asked once a day, because this runs at each use. It is what it
    was, until that machine says otherwise."""
    file, key, now = conf.state / "vault" / "origins.json", f"{at.machine}:{at.path}", time.time()  # fmt: skip
    kept: dict[str, list[Any]] = {}
    with suppress(HarnessError):
        kept = cast(dict[str, list[Any]], files.read_state(file))
    if (old := kept.get(key)) and now < old[1]:
        return str(old[0])
    if found := _asked(conf, at):
        kept[key] = [found, now + KEEP_S]
    else:
        kept[key] = [old[0] if old else "", now + AGAIN_S]
    newest = sorted(kept.items(), key=lambda one: one[1][1])[-MOST:]
    conf.ensure_state_dir(file.parent)
    files.atomic_write(file, json.dumps(dict(newest)).encode())
    return str(kept[key][0])


def _asked(conf: paths.HarnessPaths, at: Leads) -> str:
    """Empty too if that one leads to a folder or a machine again: only it could say to which."""
    row: Mapping[str, Any] = machines.load(conf)[at.machine]
    there = machines.reach(row)
    home = "~/" if at.path.startswith("~/") else ""
    command = f"cd {home}{shlex.quote(at.path.removeprefix('~/'))} && {{ {_ASK}; }}"
    out = _run([*there.reach, there.shell or command], ASK_S, f"{command}\nexit\n" if there.shell else None)  # fmt: skip
    lines = out.splitlines()[-3:]
    if len(lines) < 3 or not lines[1].startswith("/") or lines[2][-1:] != ".":
        return ""
    url, folder, first_ = _said(lines[0]), lines[1], lines[2][:-1][:12]
    if not url:
        return _root(at.machine, folder, first_)
    found = _leads(conf, url, Path(folder))
    return f"{found.host}/{found.path}" if found.host else ""
