import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Final, NamedTuple, cast
from urllib.parse import urlsplit

from harness_core import files, host, paths, t3_runs
from harness_core.errors import HarnessError

_TABLE: Final = "peer_environment_links"
_FIELDS: Final = ("environment_id", "label", "access", "expires_at")
_ACCESS: Final = ("read-only", "approval-required", "auto-accept-edits", "auto", "full-access")
_DNS_LABEL: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SSH_FIELD: Final = re.compile(rb"\s*(include|host|hostname|match)(?:\s*=\s*|\s+|$)(.*)", re.I)
_STATUS_S: Final = 2


class Link(NamedTuple):
    label: str
    access: str
    addresses: tuple[str, ...] = ()
    host: str = ""
    windows: bool = False


class _Peers(NamedTuple):
    by_name: dict[str, tuple[str, ...]]
    by_ip: dict[str, tuple[str, bool]]

    def unique_host(self, addresses: tuple[str, ...]) -> tuple[str, bool]:
        hosts = {self.by_ip.get(address, ("", False)) for address in addresses}
        if len(hosts) == 1:
            name, windows = hosts.pop()
            if self.by_name.get(name):
                return name, windows
        return "", False


def _ip(value: str) -> str:
    if "%" in value:
        return ""
    try:
        address = ip_address(value)
    except ValueError:
        return ""
    if address.is_loopback or address.is_unspecified or address.is_link_local or address.is_multicast:
        return ""
    return str(address)


def _ssh_fields(home: Path, relative: str) -> Iterator[tuple[str, str]]:
    path = home / ".ssh" / relative
    with files.open_dir_below(path.parent, base=home) as folder:
        if folder is None:
            return
        info = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
        if info.st_nlink != 1 or info.st_mode & 0o002:
            return
        if info.st_mode & 0o020 and (relative == "config" or (home / ".ssh").lstat().st_mode & 0o077):
            return
        data = files.read_bytes(path.name, dir_fd=folder)
    for line in (data or b"").splitlines():
        if field := _SSH_FIELD.fullmatch(line):
            key = field[1].decode("ascii").lower()
            value = b"" if key == "match" else re.sub(rb"\s#.*", b"", field[2]).strip()
            yield key, value.decode("ascii")


def aliases(home: Path) -> dict[str, str]:
    from harness_core import machines, vault_ask

    found: dict[str, str | None] = {}
    try:
        if next(_ssh_fields(home, "config"), None) != ("include", "config.d/machines"):
            return {}
        name: str | None = None
        for field, value in _ssh_fields(home, "config.d/machines"):
            if field == "include":
                return {}
            if field == "match" or (field == "host" and re.search(r"""[\s*?!'"\\]""", value)):
                name = None
            elif field == "host":
                name = value.lower()
                if machines.NAME.fullmatch(name) and not name.isdecimal() and name != "localhost":
                    found[name] = "" if name in found else None
                else:
                    name = ""
            elif name is None:
                return {}
            elif name:
                found[name] = _ip(value) if found[name] is None else ""
    except OSError, HarnessError, UnicodeError:
        return {}
    counts = Counter(found.values())
    return {name: ip for name, ip in found.items() if ip and counts[ip] == 1 and vault_ask.near(ip_address(ip))}


def _strings(raw: object) -> list[str]:
    return [s for s in cast(list[object], raw) if isinstance(s, str)] if isinstance(raw, list) else []


def _mapping(raw: object) -> dict[str, object]:
    return cast(dict[str, object], raw) if isinstance(raw, dict) else {}


def _short_name(dns: str, suffix: object) -> str:
    short, _, domain = dns.partition(".")
    if not domain or not isinstance(suffix, str) or domain != suffix.lower().removesuffix("."):
        return ""
    if not _DNS_LABEL.fullmatch(short) or short.isdecimal() or short == "localhost":
        return ""
    return short


def _tailscale_program() -> str | None:
    if "microsoft" not in os.uname().release.lower() or shutil.which("tailscale", mode=os.F_OK):
        return "tailscale"
    volume, _ = host.machine_volume(host.settings(paths.resolve()))
    if volume and volume.is_mount():
        return shutil.which(volume / "Program Files/Tailscale/tailscale.exe")
    return None


def _status_command(program: str) -> tuple[list[str], str | None]:
    status = [program, "status", "--json"]
    if not program.endswith(".exe"):
        return status, None
    cwd = os.path.dirname(program)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    manager = shutil.which("systemd-run")
    if not manager or not runtime or not (Path(runtime) / "systemd/private").is_socket():
        return status, cwd
    launch = [manager, "--user", "--quiet", "--pipe", "--wait", "--collect", f"--property=RuntimeMaxSec={_STATUS_S}s"]
    return [*launch, f"--working-directory={cwd}", "--", *status], None


def _tailscale() -> _Peers:
    found = _Peers({}, {})
    try:
        program = _tailscale_program()
        if not program:
            return found
        command, cwd = _status_command(program)
        result = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=_STATUS_S, check=True)
        status = _mapping(json.loads(result.stdout))
    except OSError, subprocess.SubprocessError, ValueError, RecursionError, HarnessError:
        return found
    if status.get("BackendState") != "Running":
        return found
    for raw in _mapping(status.get("Peer")).values():
        peer = _mapping(raw)
        ips = tuple(ip for value in _strings(peer.get("TailscaleIPs")) if (ip := _ip(value)))
        dns, host = peer.get("DNSName"), peer.get("HostName")
        dns = dns.lower().removesuffix(".") if isinstance(dns, str) and dns.isascii() else ""
        short = _short_name(dns, status.get("MagicDNSSuffix"))
        names = {dns, dns.partition(".")[0]}
        if isinstance(host, str):
            names.add(host.lower())
        for name in names - {""}:
            found.by_name[name] = ips if name not in found.by_name else ()
        identity = short, peer.get("OS") == "windows"
        for ip in ips:
            found.by_ip[ip] = identity if ip not in found.by_ip and not peer.get("Expired") else ("", False)
    return found


def _candidate_ips(raw: object, peers: _Peers, label: str) -> tuple[str, ...]:
    try:
        urls = _strings(json.loads(raw)) if isinstance(raw, str) else []
    except ValueError, RecursionError:
        return ()
    direct: set[str] = set()
    relay = False
    for url in urls:
        try:
            endpoint = urlsplit(url)
            if endpoint.scheme not in ("https", "http") or endpoint.username is not None or endpoint.port == 0:
                continue
            host = (endpoint.hostname or "").rstrip(".")
        except ValueError:
            continue
        if host.endswith(".t3coderelay.com"):
            relay = True
        elif ip := _ip(host):
            direct.add(ip)
        else:
            direct.update(peers.by_name.get(host, ()))
    if relay and not direct:
        return peers.by_name.get(label, peers.by_name.get("-".join(label.split()), ())) if label else ()
    return tuple(sorted(direct))


def current(*, routes: bool = True) -> dict[str, Link]:
    fields = (*_FIELDS, "urls_json") if routes else _FIELDS
    columns: dict[str, dict[str, str]] = {_TABLE: dict.fromkeys(fields, "TEXT") | {"fenced": "INTEGER"}}
    statement = f"SELECT {', '.join(fields)} FROM {_TABLE} WHERE fenced = 1"
    until = time.monotonic() + 0.25
    try:
        with t3_runs.table_reader(columns, {}, functions=()) as db, t3_runs.deadline(db, until):
            rows = db.execute(statement).fetchall()
    except OSError, sqlite3.Error, HarnessError:
        return {}

    peers = _tailscale() if routes and rows else _Peers({}, {})
    now = datetime.now(UTC)
    links: dict[str, Link] = {}
    endpoints: dict[str, object] = {}
    for row in rows:
        identity, label, access, expires = row[:4]
        if not isinstance(identity, str) or not re.fullmatch(r"\w[\w-]{0,63}", identity):
            continue
        try:
            if datetime.fromisoformat(expires) <= now:
                continue
        except TypeError, ValueError:
            continue
        links[identity] = Link(label if isinstance(label, str) and label.isprintable() else "", access if access in _ACCESS else "")
        if routes:
            endpoints[identity] = row[4]
    if routes:
        labels = Counter(link.label.lower() for link in links.values())
        for identity, link in links.items():
            name = link.label.lower()
            addresses = _candidate_ips(endpoints[identity], peers, name if labels[name] == 1 else "")
            peer, windows = peers.unique_host(addresses)
            links[identity] = link._replace(addresses=addresses, host=peer, windows=windows)
    return links
