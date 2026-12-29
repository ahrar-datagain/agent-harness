import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import Final, NamedTuple, cast
from urllib.parse import urlsplit

from harness_core import host, paths, t3_runs
from harness_core.errors import HarnessError

_TABLE: Final = "peer_environment_links"
_FIELDS: Final = ("environment_id", "label", "access", "expires_at")
_ACCESS: Final = ("read-only", "approval-required", "auto-accept-edits", "auto", "full-access")
_DNS_LABEL: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class Link(NamedTuple):
    label: str
    access: str
    addresses: tuple[str, ...] = ()
    host: str = ""


class _Peers(NamedTuple):
    by_name: dict[str, tuple[str, ...]]
    by_ip: dict[str, str]

    def unique_host(self, addresses: tuple[str, ...]) -> str:
        hosts = {self.by_ip.get(address, "") for address in addresses}
        if len(hosts) != 1:
            return ""
        host = hosts.pop()
        return host if self.by_name.get(host) else ""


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


def _tailscale() -> _Peers:
    found = _Peers({}, {})
    try:
        program = _tailscale_program()
        if not program:
            return found
        cwd = os.path.dirname(program) if program.endswith(".exe") else None
        result = subprocess.run([program, "status", "--json"], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=True)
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
        for ip in ips:
            found.by_ip[ip] = short if ip not in found.by_ip and not peer.get("Expired") else ""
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
            links[identity] = link._replace(addresses=addresses, host=peers.unique_host(addresses))
    return links
