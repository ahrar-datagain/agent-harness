"""The server of the vault: OpenBao on one machine, set up by `harness vault up`, with a sign-in for each of the others.

There is one vault, and nothing of a value lies anywhere else. It gets a user of its own where `sudo` needs no password, and is
a service of whoever set it up elsewhere. It opens itself after a start, with a key that only its user can read. Once a day and
after each change a copy of it goes to one machine, and the key lies on another one: neither is of any use alone.

What the vault holds, and who may have it, is said in `vault_list` and `vault_rules`. This knows only machines."""

import base64
import getpass
import gzip
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Collection, Generator, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, suppress
from functools import partial
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import parse_qs

from harness_core import (  # fmt: skip
    fetched,
    files,
    machines,
    neighbours,
    paths,
    user_timer,
    vault_ask,
    vault_rules,
    waits,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.vault_rules import no

type Row = dict[str, Any]

VERSION: Final = "2.7.4"
SUMS: Final = {
    ("Linux", "x86_64"): "07da74902ea02b35acf06dd5e446e02fd8dd982f82ca06a0ae6c4e27a38d0cd4",
    ("Linux", "aarch64"): "983ce6e4c9bc431d2f8767f72286bb4989859c3526ecc30c529d2c36a7c098b8",
}  # fmt: skip
"""Of the archives of this version. Their signature was checked when these were written here: key 66D1 5FDD 8728 7219 C8E1 5478
D200 CD70 2853 E6D0. So nobody needs a program for that when they set it up."""
_FROM: Final = "https://github.com/openbao/openbao/releases/download/v{0}/openbao_{0}_linux_{1}.tar.gz"
PORT: Final = 8200
MOST: Final = 2_000
"""So many uses are kept to be asked for."""
_STRINGS: Final = MOST * 20
"""The server refuses a request with more pieces of text, and by itself already one with a thousand. A use has thirteen."""
ENTRY_MOST: Final = 900_000
"""The server takes no entry of more than a megabyte."""
UNIT: Final = "harness-vault-server"
COPIES: Final = 14
"""Of so many days. A later one of the same day takes the place of the one before."""
LATE_S: Final = 2 * 86_400
SILENT_S: Final = 3600
"""If it was not looked after for so long, whoever leads the harness hears of it."""
LOG_MOST: Final = 50 << 20
TIMER: Final = user_timer.Timer("vault", "# Written by `harness vault up`. A change here is overwritten.")  # fmt: skip
_SIGN_IN: Final = ".config/agent-harness/keys/vault-server.json"
_KEY: Final = ".config/agent-harness/keys/vault-key.json"
_COPIED: Final = ".local/share/harness-vault-copies"
_WHOSE: Final = ".config/agent-harness/keys/vault-whose"
"""On the machine with the copies and on the one with the key: since when there is the present vault, and where. Only that one may
answer. So the server isn't started with the machine but by `tend`, which reads this first."""

_MACHINE: Final = """
path "vault/data/open/*" { capabilities = ["create", "read", "update", "patch"] }
path "vault/metadata/open/*" { capabilities = ["create", "read", "update", "patch", "list", "delete"] }
path "vault/detailed-metadata/open/*" { capabilities = ["list"] }
path "vault/data/log/*" { capabilities = ["read"] }
"""
_RULES: Final = {
    "_admin": 'path "*" { capabilities = ["create", "read", "update", "patch", "delete", "list", "sudo"] }',
    "_tend": 'path "sys/storage/raft/snapshot" { capabilities = ["read"] }\n'
    'path "vault/data/log/uses" { capabilities = ["create", "read", "update"] }\n'
    'path "vault/data/log/copy" { capabilities = ["create", "read", "update"] }',
    "_owner": 'path "vault/*" { capabilities = ["create", "read", "update", "patch", "delete", "list"] }\n'
    'path "sys/internal/ui/*" { capabilities = ["read"] }',
}
"""What isn't a machine's has a line in front, and no machine can be called so. All others get `_MACHINE`."""
_NEAR_ONLY: Final = {"secret_id_bound_cidrs": ["127.0.0.1/32"], "token_bound_cidrs": ["127.0.0.1/32"]}  # fmt: skip
"""These two are of use on the machine of the server alone. One of them lies beside the key on another."""

# The log has no whole path, because that goes along in each copy, and a server that can't write its log opens for nobody.
_CONFIG: Final = """ui = true
api_addr = "http://127.0.0.1:{port}"
cluster_addr = "http://127.0.0.1:{cluster}"
storage "raft" {{
  path = "{at}/raft"
  node_id = "vault"
}}
{listeners}
seal "static" {{
  current_key_id = "1"
  current_key = "file://{at}/key"
}}
audit "file" "local" {{
  options {{
    file_path = "log/audit.log"
    mode = "0640"
  }}
}}
initialize "first" {{
  request "rule" {{
    operation = "update"
    path = "sys/policies/acl/_admin"
    data = {{ policy = {admin} }}
  }}
  request "way" {{
    operation = "update"
    path = "sys/auth/approle"
    data = {{ type = "approle" }}
  }}
  request "role" {{
    operation = "update"
    path = "auth/approle/role/_admin"
    data = {{ token_policies = ["_admin"], secret_id_bound_cidrs = ["127.0.0.1/32"], token_bound_cidrs = ["127.0.0.1/32"] }}
  }}
  request "name" {{
    operation = "update"
    path = "auth/approle/role/_admin/role-id"
    data = {{ role_id = "_admin" }}
  }}
  request "secret" {{
    operation = "update"
    path = "auth/approle/role/_admin/custom-secret-id"
    data = {{ secret_id = {{ eval_type = "string", eval_source = "file", path = "{at}/admin" }} }}
  }}
}}
"""
_LISTENER: Final = """listener "tcp" {{
  address = "{0}:{1}"
  cluster_address = "127.0.0.1:{2}"
  max_request_json_strings = {3}
  tls_disable = true
}}"""

_UNIT: Final = """[Unit]
Description=Harness: the vault (OpenBao)
After=network-online.target tailscaled.service
Wants=network-online.target
RequiresMountsFor={at}
StartLimitIntervalSec=0

[Service]
{user}WorkingDirectory={at}
ExecStart={at}/bao-{version} server -config={at}/bao.hcl
ExecReload=/bin/sh -c 'mv -f {at}/log/audit.log {at}/log/audit.log.1 && kill -HUP $$MAINPID'
Restart=always
RestartSec=2
LimitCORE=0
NoNewPrivileges=yes
"""
_ALONE: Final = """User=harness-vault
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths={at}/raft {at}/log
MemorySwapMax=0
"""

# It runs as root, or as whoever keeps the vault without. The key and the way in for later come on its input, if it is a vault
# that comes back, and are made here otherwise. So they stand in no command and in no output.
_SET_UP: Final = """set -eu; umask 077
# The mark lies on the disk, so that the server gets its new settings also if this is cut off before it starts again.
put() { cat >"$1.new"; chmod "$2" "$1.new"; if cmp -s "$1.new" "$1"; then rm "$1.new"; else : 2>/dev/null >"$AT/changed" || :; mv "$1.new" "$1"; fi; }
own() { [ "$ROOT" = 0 ] || chown "$@"; }
if [ "$ROOT" = 1 ]; then
  id harness-vault >/dev/null 2>&1 || useradd --system --user-group --no-create-home --home-dir "$AT" --shell /usr/sbin/nologin harness-vault
  ctl="systemctl"; space="$(systemd-escape -p --suffix=mount "$AT")"
  put "/etc/systemd/system/$space" 644 < <(printf '[Unit]\\nDescription=Harness: the space of the vault\\n[Mount]\\nWhat=%s\\nWhere=%s\\nType=ext4\\nOptions=loop,nodev,nosuid,nofail\\n[Install]\\nWantedBy=multi-user.target\\n' "$AT.img" "$AT")
  # A gigabyte of its own, really written: it gives nothing that it can't write down, so a disk that others fill mustn't stop it.
  if ! mountpoint -q "$AT"; then
    trap 'rm -f "$AT.img.new"' EXIT
    [ -e "$AT.img" ] || { dd if=/dev/zero of="$AT.img.new" bs=1M count=1024 conv=fsync status=none; mkfs.ext4 -q -F -m 0 -E nodiscard "$AT.img.new"; mv "$AT.img.new" "$AT.img"; }
    mkdir -p "$AT"; systemctl daemon-reload; systemctl enable -q --now "$space"
  fi
else ctl="systemctl --user"; fi
loginctl enable-linger "$WHO" 2>/dev/null || echo "The vault runs only while you are signed in, because this machine doesn't allow more."
mkdir -p "$AT" "$(dirname "$UNIT")"; chmod 755 "$AT"
[ -e "$AT/ready" ] || { $ctl stop harness-vault-server 2>/dev/null || :; rm -rf "$AT/raft" "$AT/log" "$AT/key" "$AT/admin"; }
mkdir -p "$AT/raft" "$AT/log"; own harness-vault: "$AT/raft"; own "harness-vault:$GROUP" "$AT/log"; chmod 2750 "$AT/log"
read -r key admin || :
for one in key admin; do
  [ "$one" = key ] && given="${key:-}" || given="${admin:-}"
  [ -s "$AT/$one" ] || printf %s "${given:-$(openssl rand -hex 32)}" >"$AT/$one"
  own harness-vault: "$AT/$one"; chmod 400 "$AT/$one"
done
[ -x "$AT/bao-$VERSION" ] || { cp "$PROGRAM" "$AT/bao.new"; chmod 755 "$AT/bao.new"; mv "$AT/bao.new" "$AT/bao-$VERSION"; }
put "$AT/bao.hcl" 644 < <(printf %s "$CONFIG")
put "$UNIT" 644 < <(printf %s "$TEXT")
ls -t "$AT"/bao-* | tail -n +3 | while read -r one; do rm -- "$one"; done
$ctl daemon-reload
if [ -e "$AT/changed" ]; then $ctl restart harness-vault-server; rm "$AT/changed"; else $ctl start harness-vault-server; fi
"""


# ---- On this machine and on others -----------------------------------------------------------------------------------


class Kept(NamedTuple):
    """Where the vault of this machine lies, and whose it is."""

    at: Path
    root: bool

    @property
    def ctl(self) -> list[str]:
        return ["systemctl", *([] if self.root else ["--user"])]

    @property
    def since(self) -> int:
        """Since when this is the present vault. Whatever lies here without that isn't ready."""
        try:
            return int((self.at / "ready").read_text() or 0)
        except OSError, ValueError:
            return 0

    def do(self, *call_: str) -> str:
        """With the rights that it was set up with. What goes wrong is said by its last words."""
        first = ["sudo", "-n"] if self.root else []
        try:
            ran = subprocess.run([*first, *call_], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)  # fmt: skip
        except subprocess.TimeoutExpired:
            raise no("server_set_up", step=call_[0]) from None
        if ran.returncode:
            raise no("server_set_up", step=_last(ran.stderr))
        return ran.stdout


def _last(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]+", "-", text.strip()[-60:])


def _kept(conf: paths.HarnessPaths) -> Kept:
    """As it was set up. Before that: with a user of its own where `sudo` asks for no password."""
    alone, mine = Path("/var/lib/harness-vault"), conf.home / ".local/share/harness-vault"  # fmt: skip
    if alone.exists() or mine.exists():
        return Kept(alone, True) if alone.exists() else Kept(mine, False)
    ask = ["sudo", "-n", "true"]
    root = bool(shutil.which("sudo")) and not subprocess.run(ask, capture_output=True, timeout=20).returncode  # fmt: skip
    return Kept(alone, True) if root else Kept(mine, False)


def _on(conf: paths.HarnessPaths, name: str, script: str) -> str:
    """Run this on a machine, or here if it is this one. A value goes in with it and stands in no command."""
    call = ["sh", "-s"]
    if name and name != neighbours.name_here(conf.state):
        known = machines.load(conf)
        if name not in known:
            raise no("server_machine_silent", machine=name)
        there = machines.reach(known[name])
        call = [*there.reach, there.shell or "sh -s"]
    try:
        ran = subprocess.run(call, input=f"cd\n{script}\n", capture_output=True, text=True, timeout=60)  # fmt: skip
    except subprocess.TimeoutExpired:
        raise no("server_machine_silent", machine=name) from None
    if ran.returncode:
        raise no("server_machine_silent", machine=name)
    return ran.stdout.replace("\r", "")


def _put(conf: paths.HarnessPaths, name: str, at: str, data: bytes, more: str = "") -> None:  # fmt: skip
    """A file on a machine that only its user can read. It is there whole, or as it was."""
    said = f"""umask 077; mkdir -p "$(dirname '{at}')"; openssl base64 -d >'{at}.new' <<'END'
{base64.encodebytes(data).decode()}END
[ "$(openssl dgst -sha256 <'{at}.new' | sed 's/.* //')" = {hashlib.sha256(data).hexdigest()} ] && mv '{at}.new' '{at}' && echo arrived
{more}"""
    if "arrived" not in _on(conf, name, said):
        raise no("server_machine_silent", machine=name)


# ---- What the server is asked ----------------------------------------------------------------------------------------


class Way(NamedTuple):
    """A sign-in: what the file of a machine says."""

    address: str
    role: str
    secret: str


def call(address: str, method: str, path: str, data: object = None, token: str = "", seconds: float = 30) -> Any:  # fmt: skip
    body = data if isinstance(data, bytes) else None if data is None else json.dumps(data).encode()  # fmt: skip
    ask = urllib.request.Request(f"{address}/v1/{path}", body, {"X-Vault-Token": token}, method=method)  # fmt: skip
    try:
        # A proxy that is set for the web has nothing to do with this.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ask, timeout=seconds) as answer:  # fmt: skip
            raw = answer.read()
    except urllib.error.HTTPError as exc:
        raise no(
            "server_refused", status=exc.code, asked=path.replace("/", ".")
        ) from None
    except OSError:
        raise no("server_silent") from None
    return json.loads(raw) if raw[:1] == b"{" else raw


def sign_in(way: Way) -> str:
    said = {"role_id": way.role, "secret_id": way.secret}
    return call(way.address, "POST", "auth/approle/login", said)["auth"]["client_token"]


def _way(text: str) -> Way | None:
    try:
        said = json.loads(text[text.index("{") : text.rindex("}") + 1])
        return Way(said["address"], said["role"], said["secret"])
    except ValueError, KeyError, TypeError:
        return None


def _rule(role: str) -> str:
    return role if role in _RULES else f"machine-{role}"


def _role(address: str, token: str, role: str) -> None:
    """What a sign-in may do. Written again with each `up`, or a better rule would never arrive."""
    rules = _RULES.get(role, _MACHINE)
    call(address, "POST", f"sys/policies/acl/{_rule(role)}", {"policy": rules}, token)
    more = {"token_policies": [_rule(role)], "token_ttl": "1h", "token_no_default_policy": True}  # fmt: skip
    more |= _NEAR_ONLY if role in _RULES else {}
    call(address, "POST", f"auth/approle/role/{role}", more, token)


def _new_way(address: str, token: str, role: str) -> Way:
    """A sign-in of its own. An older one is worth nothing from now on."""
    where = f"auth/approle/role/{role}"
    call(address, "DELETE", where, None, token)
    _role(address, token, role)
    call(address, "POST", f"{where}/role-id", {"role_id": role}, token)
    made = call(address, "POST", f"{where}/secret-id", {}, token)
    return Way(address, role, made["data"]["secret_id"])


# ---- What lies where, and whether it may go on -----------------------------------------------------------------------


class Lies(NamedTuple):
    """What a machine has of a vault."""

    key: str
    """A hash of the file with the key. Empty if there is none."""
    way: Way | None
    copies: list[str]
    whose: tuple[int, str] = (0, "")
    """What stands in `_WHOSE`. If a vault is brought back while the machine of the old one is only gone for some hours, there are two,
    and the one that began later counts."""
    runs: bool = False


_LOOK: Final = f"""echo "key $(openssl dgst -sha256 2>/dev/null <{_KEY} | sed 's/.* //')"
printf 'way %s\\n' "$(cat {_SIGN_IN} 2>/dev/null)"
for one in {_COPIED}/*.snap; do [ ! -e "$one" ] || echo "copy ${{one##*/}}"; done
export XDG_RUNTIME_DIR="${{XDG_RUNTIME_DIR:-/run/user/$(id -u)}}"
{{ systemctl is-active -q {UNIT} || systemctl --user is-active -q {UNIT}; }} 2>/dev/null && echo "runs yes"
echo "whose $(cat {_WHOSE} 2>/dev/null)\""""


def _look(conf: paths.HarnessPaths, name: str) -> Lies | None:
    """None if it doesn't answer."""
    try:
        said = [line.partition(" ") for line in _on(conf, name, _LOOK).splitlines()]
    except HarnessError:
        return None
    rows = {key: [rest for one, _, rest in said if one == key] for key in ("key", "way", "copy", "whose", "runs")}  # fmt: skip
    since, _, on = "".join(rows["whose"]).partition(" ")
    whose = (int(since), on) if since.isdigit() else (0, "")
    return Lies("".join(rows["key"]), _way("".join(rows["way"])), rows["copy"], whose, bool(rows["runs"]))  # fmt: skip


def may_go_on(ours: str, back: bool, copies: str, key: str, lying: Mapping[str, Lies | None]) -> None:  # fmt: skip
    """There are three ways: a new vault where nobody has anything of one, the same one again, and one that comes back to where
    none is. All else changes nothing. The key of a new vault would take the place of the old one, and no copy could ever be
    opened again. ``ours`` is the hash of the key here, and empty if no vault is ready here."""
    there = {name: one for name, one in lying.items() if one}
    keys = {name: one.key for name, one in there.items() if one.key}
    copied = {name: (one.whose, max(one.copies)) for name, one in there.items() if one.copies}  # fmt: skip
    newest = max(copied, key=lambda name: copied[name], default="nobody")
    if silent := [one for one in (copies, key) if one and lying[one] is None]:
        raise no("server_machine_silent", machine=silent[0])
    if back and ours:
        raise no("server_is_there")
    if back and not (key in keys and copies in copied):
        raise no("server_nothing_there", key=key, copies=copies)
    if back and copied[copies][0] < (last := max(one.whose for one in there.values())):
        newer = newest if copied[newest][0] == last else "a-machine-that-is-silent"
        raise no("server_newer_copies", copies=copies, machine=newer, key=key)
    if not back and not ours and (keys or copied):
        raise no("server_elsewhere", key=min(keys, default="nobody"), copies=newest)  # fmt: skip
    if ours and keys.get(key, ours) != ours:
        raise no("server_other_key", machine=key)
    if key in copied or not back and keys.get(copies, ours) != ours:
        raise no("server_together", machine=key if key in copied else copies)


# ---- Setting it up ---------------------------------------------------------------------------------------------------


def up(conf: paths.HarnessPaths, copies: str, key: str, let_in: str = "", *, back: bool = False) -> Iterator[str]:  # fmt: skip
    """Set all of it up, and say each step. Again changes only what is not as it should be. With ``back`` it begins with the
    newest copy instead of nothing. It looks at all machines before it changes anything on one (`may_go_on`)."""
    kept, known = _kept(conf), machines.load(conf)
    me = neighbours.name_here(conf.state) or "here"
    mine = conf.keys_dir / "vault-tend.json"
    before = cast(Row, files.read_state(mine, default={}))
    copies, key = copies or before.get("copies", ""), key or before.get("key", "")
    may = {one for one, row in known.items() if one != me and not row.get(machines.NO_VAULT)}  # fmt: skip
    if wrong := {copies, key} - {"", *may} or {copies} & {key} - {""}:
        raise no("server_which_machine", machine=min(wrong))
    if bool(copies) != bool(key) or back and not key:
        raise no("server_back_from_where")
    if kept.root and not kept.at.is_mount():
        if Path(f"{kept.at}.img").exists():
            kept.do("systemctl", "start", str(kept.at))
        elif kept.at.exists() and any(kept.at.iterdir()):
            raise no("server_not_empty")
    all_ = dict.fromkeys((me, *known))
    with ThreadPoolExecutor(len(all_)) as pool:
        asked = {one: pool.submit(_look, conf, one if one in known else "") for one in all_}  # fmt: skip
        lying = {one: said.result() for one, said in asked.items()}
    ours = _key(kept) if (kept.at / "ready").exists() else b""
    begun, on = max((one.whose for one in lying.values() if one), default=(0, ""))
    here, since = f"http://127.0.0.1:{PORT}", kept.since
    # An older one, or one that doesn't open any more, makes room for one that comes back.
    aside = bool(ours) and (begun > since or back and not _opens(kept, here))
    if aside and not back:
        raise no("server_older", machine=on)
    ours = b"" if aside else ours
    may_go_on(_hash(ours), back, copies, key, lying)
    if not ours and (runs := [x for x, one in lying.items() if x != me and one and one.runs]):  # fmt: skip
        raise no("server_runs_there", machine=runs[0])
    was = before.get("copies", copies)
    if not ours or copies != was:
        since = max(int(time.time()), begun + 1)
    if ours and before:
        try:
            # What it holds now is safe before anything changes, and stays beside the copies of another version of the server.
            tend(conf, before="" if (kept.at / f"bao-{VERSION}").exists() else VERSION)
        except HarnessError as exc:
            if exc.code not in ("vault_server_silent", "vault_server_not_sure", "vault_server_machine_silent", "vault_server_refused"):  # fmt: skip
                raise
            yield "It did not run." if exc.code == "vault_server_silent" else "No copy could be made before this."  # fmt: skip
    private = _private() if known else ""
    if back:
        there = lying[copies]
        token = yield from _brought(conf, kept, private, key, copies, there.copies if there else [], aside)  # fmt: skip
    else:
        if said := _set_up(conf, kept, private, ""):
            yield said
        token = _opened(kept, here)
    kept.do("sh", "-c", 'echo "$1" >"$0/ready.new"; mv "$0/ready.new" "$0/ready"', str(kept.at), str(since))  # fmt: skip
    # Only now, or the present vault would close for one that never opened. And before the first sign-in goes out, so that nobody
    # asks this one while another still answers after a start.
    _names(conf, (copies, key), since, vault_rules.here(conf))
    # Nobody would know of a second place with all values.
    kept.do("rm", "-rf", *(f"{kept.at}/before{one}" for one in ("/key", "/admin", "")))
    ours = _key(kept)
    yield f"OpenBao {VERSION} runs and is open."
    _inside(here, token)
    out = _out(here, token, let_in, out=False)
    if bad := {copies, key} & {*out}:
        raise no("server_holder_out", machine=min(bad))
    allowed = {me, *may} - {*out}
    if over := {one for one in _keys(here, token, "auth/approle/role") if one[0] != "_"} - allowed:  # fmt: skip
        _over(here, token, over)
        token = _opened(kept, here)
    yield from (f"{one} is no more in host.toml, so its sign-in is over." for one in sorted(over - {me, *known, *out}))  # fmt: skip
    files.ensure_private_dir(mine.parent)
    with _alone(conf):
        # `tend` can have written there meanwhile.
        before = {} if back else cast(Row, files.read_state(mine, default={}))
        if not before or not _good(_way(json.dumps(before))):
            before |= _new_way(here, token, "_tend")._asdict()
        else:
            _role(here, token, "_tend")
        files.atomic_write(mine, json.dumps({**before, "copies": copies, "key": key}).encode())  # fmt: skip
    if key:
        if (there := lying[key]) and there.key != _hash(ours):
            _put(conf, key, _KEY, ours)
        yield f"Its key is kept on {key} as well."
    for name, there in lying.items():
        if key and there and name != key and there.key == _hash(ours):
            # harness: allow-loop-io only the one that had it before
            _on(conf, name if name in known else "", f"rm -f {_KEY}")
            yield f"{name} has its key no more."
    harness = user_timer.quoted(str(conf.home / ".local/bin/harness"))
    TIMER.apply(
        {
            TIMER.service: f"{TIMER.mark}\n[Unit]\nDescription=Harness: copy the vault, and note who used it\n\n[Service]\n"
            f"Type=oneshot\nExecStart={harness} vault tend\nTimeoutStartSec=600\n{user_timer.environment()}",
            TIMER.timer: f"{TIMER.mark}\n[Unit]\nDescription=Harness: the vault, every five minutes\n\n[Timer]\n"
            "OnBootSec=5s\nOnUnitActiveSec=5min\nAccuracySec=1s\n\n[Install]\nWantedBy=timers.target\n",
        }
    )
    for name, there in lying.items():
        if name not in allowed:
            yield f"{name} gets no sign-in: " + (
                "somebody has shut it out."
                if name in out
                else f"`{machines.NO_VAULT}` in host.toml."
            )
            continue
        address = here if name == me else f"http://{private}:{PORT}"
        try:
            if there is None:
                raise no("server_machine_silent", machine=name)
            old = there.way
            if old and old.address == address and old.role == name and _good(old._replace(address=here)):  # fmt: skip
                _role(here, token, name)
                yield f"{name} has its sign-in."
                continue
            way = _new_way(here, token, name)._replace(address=address)
            # harness: allow-loop-io once for each machine
            _put(conf, name if name in known else "", _SIGN_IN, json.dumps(way._asdict()).encode())  # fmt: skip
            yield f"{name} has a new sign-in."
        except HarnessError as exc:
            if exc.code != "vault_server_machine_silent":
                raise
            yield f"{name} DID NOT ANSWER, and has no new sign-in. Do the same again once it is there."
    tend(conf, copy=True)
    yield (
        f"A copy lies on {copies}."
        if copies
        else "THERE IS NO COPY on another machine: --copies NAME --key NAME."
    )
    if was != copies and lying.get(was):
        # Else somebody takes the older ones one day.
        _on(conf, was, f"rm -f {_COPIED}/*.snap")
        yield f"{was} has its older copies no more."
    yield f"In the browser: http://{private or '127.0.0.1'}:{PORT}/ui"
    if back:
        yield "What was given after that copy has to be given again. If another machine had the vault until now: next time first run `harness vault tend` there, so that the newest is in the copy."


def _names(
    conf: paths.HarnessPaths, where: Collection[str], since: int, on: str
) -> None:
    """Say on these machines which vault is the present one (`_WHOSE`)."""
    for name in filter(None, where):
        # harness: allow-loop-io two machines
        _on(conf, name, f"umask 077; mkdir -p \"$(dirname {_WHOSE})\"; echo '{since} {on}' >{_WHOSE}.new && mv {_WHOSE}.new {_WHOSE}")  # fmt: skip


def _opens(kept: Kept, here: str) -> bool:
    with suppress(HarnessError):
        kept.do(*kept.ctl, "start", UNIT)
        return bool(_opened(kept, here, 20))
    return False


def _key(kept: Kept) -> bytes:
    """What has to lie on another machine, or no copy can be opened there."""
    return json.dumps({one: kept.do("cat", str(kept.at / one)) for one in ("key", "admin")}).encode()  # fmt: skip


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest() if data else ""


# Whoever is cut off here has the older vault as a whole, in its place or in `before`.
_ASIDE: Final = """set -eu; cd "$0"; rm -rf before.new; mkdir -m 700 before.new; cp -al raft log key admin ready before.new
rm -rf before/key before/admin before; mv before.new before; rm ready"""
_AS_IT_WAS: Final = """set -eu; cd "$0"; [ -d before ] || exit 0; rm -rf raft log key admin
cp -al before/raft before/log before/key before/admin .; cp -al before/ready .; rm -rf before/key before/admin before"""


def _brought(conf: paths.HarnessPaths, kept: Kept, private: str, key: str, copies: str, names: Collection[str], aside: bool) -> Generator[str, None, str]:  # fmt: skip
    """The newest copy that can be opened with this key. One that is damaged or of another vault doesn't stop those before it. What
    lies here goes ``aside`` for so long, and is back in its place if none can be opened."""
    timer = Kept(kept.at, False)
    here = f"http://127.0.0.1:{PORT}"
    try:
        said = json.loads(_on(conf, key, f"cat {_KEY}"))
        given = f"{said['key']} {said['admin']}\n"
    except ValueError, KeyError, TypeError:
        raise no("server_key_unreadable", machine=key) from None
    with suppress(HarnessError):
        # It would see a later vault in the middle of this, and stop the server.
        timer.do("systemctl", "--user", "stop", TIMER.timer, TIMER.service)
    if aside:
        kept.do(*kept.ctl, "stop", UNIT)
        kept.do("sh", "-c", _ASIDE, str(kept.at))
    try:
        for name in sorted(names, reverse=True):
            # harness: allow-loop-io fourteen copies at most, and mostly the first one is it
            copy = base64.b64decode(_on(conf, copies, f"openssl base64 <{_COPIED}/{name}"))  # fmt: skip
            _set_up(conf, kept, private, given)
            token = _opened(kept, here)
            try:
                gzip.decompress(copy)
                call(here, "POST", "sys/storage/raft/snapshot-force", copy, token, 300)
                token = _opened(kept, here, 20, whole=True)
            except HarnessError, OSError, EOFError, zlib.error:
                yield f"The copy {name} is damaged, or can't be opened with the key on {key}."
                continue
            yield f"The copy {name} is in it. What came later is not."
            return token
        raise no("server_no_copy_opens", key=key, copies=copies)
    except HarnessError:
        with suppress(HarnessError):
            kept.do(*kept.ctl, "stop", UNIT)
        kept.do("sh", "-c", _AS_IT_WAS, str(kept.at))
        with suppress(HarnessError):
            timer.do("systemctl", "--user", "start", TIMER.timer)
        raise


def _private() -> str:
    """The address in Tailscale. That network encrypts by itself, and nothing else may be used without a certificate."""
    with suppress(OSError, IndexError, ValueError, subprocess.SubprocessError):
        ran = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=20, check=True)  # fmt: skip
        if vault_ask.near(ip_address(ran.stdout.split()[0])):
            return ran.stdout.split()[0]
    raise no("server_no_private_network")


def _program(kept: Kept, folder: Path) -> Path:
    """The program of this version, if it isn't there yet: fetched, and refused if one bit of it is another."""
    if (kept.at / f"bao-{VERSION}").exists():
        return folder
    kind = platform.system(), platform.machine()
    if kind not in SUMS or not shutil.which("systemctl"):
        raise no("server_not_here")
    address = _FROM.format(VERSION, {"x86_64": "amd64", "aarch64": "arm64"}[kind[1]])
    archive = folder / "bao.tar.gz"
    try:
        good = fetched.genuine(address, archive, "sha256", SUMS[kind])
    except OSError:
        raise no("server_no_download") from None
    if not good:
        raise no("server_not_genuine")
    with tarfile.open(archive) as packed:
        packed.extract("bao", folder, filter="data")
    archive.unlink()
    return folder / "bao"


def _set_up(conf: paths.HarnessPaths, kept: Kept, private: str, given: str) -> str:
    at, root = str(kept.at), kept.root
    # Without a word on it, each address opens another port for more servers of the same vault. So they stay on this machine.
    ways = [_LISTENER.format(one, PORT, PORT + n, _STRINGS) for n, one in enumerate(("127.0.0.1", private), 1) if one]  # fmt: skip
    unit = Path("/etc/systemd/system") if root else user_timer.folder()
    text = _UNIT.format(at=at, version=VERSION, user=_ALONE.format(at=at) if root else "")  # fmt: skip
    config = _CONFIG.format(at=at, port=PORT, cluster=PORT + 1, listeners="\n".join(ways), admin=json.dumps(_RULES["_admin"]))  # fmt: skip
    folder = conf.ensure_state_dir(conf.state / "vault" / f"set-up-{secrets.token_hex(4)}")  # fmt: skip
    try:
        words = {"ROOT": str(int(root)), "AT": at, "UNIT": str(unit / "harness-vault-server.service"), "GROUP": str(os.getgid()), "WHO": getpass.getuser()}  # fmt: skip
        words |= {"VERSION": VERSION, "PROGRAM": str(_program(kept, folder)), "CONFIG": config, "TEXT": text}  # fmt: skip
        env = [f"{name}={value}" for name, value in words.items()]
        ran = subprocess.run([*(["sudo", "-n"] if root else []), "env", *env, "bash", "-c", _SET_UP], input=given or "\n", capture_output=True, text=True, timeout=600)  # fmt: skip
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if ran.returncode:
        raise no("server_set_up", step=_last(ran.stderr))
    return ran.stdout.strip()


def _opened(kept: Kept, here: str, seconds: float = 90, *, whole: bool = False) -> str:
    """Wait until it is open, and sign in with the way that is kept for this. ``whole``: until what a copy brings is in it."""
    way = Way(here, "_admin", kept.do("cat", str(kept.at / "admin")))
    until = time.monotonic() + seconds
    while True:
        with suppress(HarnessError):
            token = sign_in(way)
            if not whole or _keys(here, token, "vault/metadata/log"):
                return token
        if time.monotonic() > until:
            raise no("server_not_open")
        time.sleep(0.5)


def _good(way: Way | None) -> bool:
    try:
        return bool(way and sign_in(way))
    except HarnessError:
        return False


def _inside(here: str, token: str) -> None:
    """Where the values lie, the two lists beside them, and what the server writes down of each question."""

    def ask(method: str, path: str, data: object = None) -> Any:
        return call(here, method, path, data, token)

    def ready() -> bool:
        """A new one turns itself into the second version first, and refuses every question until then."""
        try:
            ask("POST", "vault/config", {"max_versions": 20, "cas_required": True})
        except HarnessError as exc:
            if exc.detail.get("status") != 400:
                raise
            return False
        return True

    there = ask("GET", "sys/mounts")["data"]
    if "vault/" not in there:
        ask("POST", "sys/mounts/vault", {"type": "kv", "options": {"version": "2"}})
    if not waits.until(ready, 30):
        raise no("server_refused", status=400, asked="vault.config")
    lists: Row = {"mark": {"key": secrets.token_hex(32)}, "uses": {"uses": [], "at": time.time()}, "copy": {"at": 0, "on": ""}, "out": {"names": []}}  # fmt: skip
    lying = _keys(here, token, "vault/metadata/log")
    for name, row in lists.items():
        if name not in lying:
            ask("POST", f"vault/data/log/{name}", {"options": {"cas": 0}, "data": row})
            ask("POST", f"vault/metadata/log/{name}", {"max_versions": 1})
    ask("POST", "sys/config/auditing/request-headers/X-Harness-Who", {"hmac": False})
    ask("POST", "sys/policies/acl/_owner", {"policy": _RULES["_owner"]})
    _role(here, token, "_admin")
    if "userpass/" not in ask("GET", "sys/auth")["data"]:
        ask("POST", "sys/auth/userpass", {"type": "userpass"})


def _keys(here: str, token: str, path: str) -> list[str]:
    try:
        return call(here, "LIST", path, None, token)["data"]["keys"]
    except HarnessError as exc:
        if exc.detail.get("status") != 404:
            raise
        return []


def _out(here: str, token: str, name: str = "", *, out: bool = True) -> list[str]:
    """The machines that are shut out. With a name that one is, or is no more."""
    lying: Row = call(here, "GET", "vault/data/log/out", None, token)["data"]
    names = sorted({*lying["data"]["names"]} - {name} | ({name} if out and name else set()))  # fmt: skip
    if names != lying["data"]["names"]:
        _write(here, token, "out", lying["metadata"]["version"], {"names": names})
    return names


def shut_out(conf: paths.HarnessPaths, name: str) -> None:
    """At once, and for good: `up` gives it nothing before somebody lets it in. Also if it never had a sign-in."""
    said = cast(Row, files.read_state(conf.keys_dir / "vault-tend.json", default={}))
    if name in (said.get("copies"), said.get("key")):
        raise no("server_holds", machine=name)
    here = f"http://127.0.0.1:{PORT}"
    token = _opened(_kept(conf), here)
    if name[:1] == "_" or name not in {*machines.load(conf), *_keys(here, token, "auth/approle/role")}:  # fmt: skip
        raise no("server_which_machine", machine=name)
    _out(here, token, name)
    _over(here, token, [name])
    with suppress(HarnessError):
        # Or a vault that comes back in these minutes would let it in again. If the other machine is silent, it is due.
        tend(conf, copy=True)


def _over(here: str, token: str, names: Collection[str]) -> None:
    """The sign-ins of these machines, and with them everything that is signed in now, or one of them could go on for an hour.
    The others sign in again by themselves."""
    for name in names:
        for path in (f"sys/policies/acl/{_rule(name)}", f"auth/approle/role/{name}"):
            # harness: allow-loop-io two questions for each
            call(here, "DELETE", path, None, token)
    call(here, "POST", "sys/leases/revoke-prefix/auth/approle/login", {}, token)


def owner(conf: paths.HarnessPaths, name: str, password: str) -> None:
    """A person's own way in, for the page in the browser."""
    here = f"http://127.0.0.1:{PORT}"
    said = {"password": password, "token_policies": ["_owner"], "token_ttl": "12h"}
    call(here, "POST", f"auth/userpass/users/{name}", said, _opened(_kept(conf), here))


# ---- Every five minutes ----------------------------------------------------------------------------------------------


def tend(conf: paths.HarnessPaths, *, copy: bool = False, before: str = "") -> None:
    """Note who has used what, and send a copy away if something has changed, and once a day. One from ``before`` another version
    of the server stays beside the others of its day."""
    mine = conf.keys_dir / "vault-tend.json"
    if not mine.exists():
        raise no("server_no_server")
    kept = _kept(conf)
    log = kept.at / "log/audit.log"
    on = ""
    with _alone(conf):
        try:
            # Before anything is written at home. If that disk is full, the log alone would go on growing in the space of the vault.
            if log.exists() and log.stat().st_size > LOG_MOST:
                kept.do(*kept.ctl, "reload", UNIT)
            said = cast(Row, files.read_state(mine, default={}))
            runs = not subprocess.run([*kept.ctl, "is-active", "-q", UNIT]).returncode
            on, sure = _present(conf, said, kept, tries=1 if runs else 12)
            if on:
                kept.do(*kept.ctl, "stop", UNIT)
                raise no("server_older", machine=on)
            if not runs:
                # Another machine may have taken over while this one was away, so it has to be sure. One that runs goes on, also if
                # it can't ask for a while.
                if not sure:
                    on = "?"
                    raise no("server_not_sure")
                kept.do(*kept.ctl, "start", UNIT)
                _answers(said["address"])
            _tend(conf, mine, log, copy, before)
        finally:
            _heard(conf, mine, on)


def _alone(conf: paths.HarnessPaths) -> AbstractContextManager[None]:
    """The timer and somebody who sets it up again can come at the same moment."""
    folder = conf.ensure_state_dir(conf.state / "vault")
    return files.exclusive_lock(folder / "tend.lock", timeout_s=300)


def _present(conf: paths.HarnessPaths, said: Row, kept: Kept, tries: int) -> tuple[str, bool]:  # fmt: skip
    """Where a later vault is, if there is one, and whether another machine says that this is the present one."""
    where = [one for one in (said["copies"], said["key"]) if one]
    for n in range(tries):
        # After a start the network can come later than this, and so can the space of the vault, without which nobody knows its age.
        time.sleep(5 * bool(n))
        since = kept.since
        there = [one.whose for one in map(partial(_look, conf), where) if one]
        begun, on = max(there, default=(0, ""))
        if begun > since > 0:
            return on, False
        if begun == since > 0 or not where:
            return "", True
        if there and since:
            break
    return "", False


def _answers(address: str) -> None:
    for _ in range(60):
        with suppress(HarnessError):
            call(address, "GET", "sys/health", None, "", 5)
            return
        time.sleep(0.5)


def _tend(conf: paths.HarnessPaths, mine: Path, log: Path, copy: bool, before: str) -> None:  # fmt: skip
    said = cast(Row, files.read_state(mine, default={}))
    here, now, trouble = said["address"], time.time(), None
    token = sign_in(Way(here, said["role"], said["secret"]))
    lying: Row = call(here, "GET", "vault/data/log/uses", None, token)["data"]
    found, changed, until = _read(log, lying["data"]["at"])
    if changed and not said.get("due"):
        # Until a copy has arrived it is due, also if the other machine is silent for a while.
        said["due"] = True
        files.atomic_write(mine, json.dumps(said).encode())
    if found or changed:
        uses = [*reversed(found), *lying["data"]["uses"]][:MOST]
        while len(json.dumps(uses)) > ENTRY_MOST:
            uses = uses[: len(uses) * 9 // 10]
        try:
            _write(here, token, "uses", lying["metadata"]["version"], {"uses": uses, "at": until})  # fmt: skip
        except HarnessError as exc:
            trouble = exc  # Whatever is wrong with the list, the copy goes.
    if not trouble:
        os.utime(mine)  # So far it has worked now (`_heard`).
    last: Row = call(here, "GET", "vault/data/log/copy", None, token)["data"]
    old = now - last["data"]["at"] > 86_400
    if said["copies"] and (copy or before or said.get("due") or old):
        _copy(conf, mine, said, token, last, before)
    if trouble:
        raise trouble


def _copy(conf: paths.HarnessPaths, mine: Path, said: Row, token: str, last: Row, before: str) -> None:  # fmt: skip
    here, now = said["address"], time.time()
    data = call(here, "GET", "sys/storage/raft/snapshot", None, token, 300)
    gzip.decompress(data)
    name = time.strftime("%Y%m%d", time.gmtime(now)) + f"-before-{before}" * bool(before)  # fmt: skip
    rest = f"cd {_COPIED} && ls *.snap | sort -r | tail -n +{COPIES + 1} | while read -r one; do rm -- \"$one\"; done"  # fmt: skip
    _put(conf, said["copies"], f"{_COPIED}/{name}.snap", data, rest)
    _write(here, token, "copy", last["metadata"]["version"], {"at": now, "on": said["copies"]})  # fmt: skip
    files.atomic_write(mine, json.dumps({**said, "due": False, "copied": now}).encode())


def _heard(conf: paths.HarnessPaths, mine: Path, on: str) -> None:
    """Whoever leads the harness hears of it without looking, also if the server is what fails. So it goes by this file alone:
    when it was last looked after, and when the last copy arrived. ``on``: where a later vault is."""
    now, why = time.time(), ""
    said = cast(Row, files.read_state(mine, default={}))
    at = neighbours.name_here(conf.state) or os.uname().nodename
    if on == "?":
        why = f"The vault on {at} stays closed after a start, because no other machine says that it is the present one. Nobody gets a password. If it is: on {at}, `harness vault up`."
    elif on:
        way = None
        with suppress(OSError):
            way = _way(vault_rules.sign_in_file(conf).read_text())
        if way and not way.address.startswith("http://127."):
            # The agents here ask the other one by now, so there is nothing left to do.
            with suppress(HarnessError):
                Kept(mine, False).do("systemctl", "--user", "disable", "--now", TIMER.timer)  # fmt: skip
        else:
            why = f"The vault is on {on} now. The one on {at} is older and has stopped itself, so nobody on {at} gets a password. On {on}, `harness vault up` gives {at} its sign-in."
    elif now - mine.stat().st_mtime > SILENT_S:
        why = f"The vault on {at} has not answered for an hour, or could not be looked after. Maybe nobody gets a password. On {at}, `harness vault tend` says why."
    elif said.get("copies") and now - said.get("copied", 0) > 86_400 + SILENT_S:
        why = f"For more than a day no copy of the vault on {at} has arrived on another machine. On {at}, `harness vault tend` says why."
    with suppress(HarnessError, OSError, sqlite3.Error):
        who_hears.matter(conf.state, "harness-vault", "THE VAULT", why)


def _write(address: str, token: str, name: str, version: int, data: Row) -> None:
    said = {"options": {"cas": version}, "data": data}
    call(address, "POST", f"vault/data/log/{name}", said, token)


def _read(log: Path, since: float) -> tuple[list[Row], bool, float]:
    """From what the server has written down since then: who has read which value, whether anything has changed, and until
    when that was."""
    found, changed, until = list[Row](), False, since
    for file in (log.with_name("audit.log.1"), log):
        if not file.exists() or file.stat().st_mtime < since:
            continue
        with file.open(errors="replace") as lines:
            for line in lines:
                # Whoever isn't signed in makes lines too, of any form. One that can't be read costs only itself. The last one
                # can be half there, and is whole the next time.
                with suppress(ValueError, KeyError, TypeError, AttributeError, IndexError):  # fmt: skip
                    row = json.loads(line)
                    if row["type"] != "response" or row.get("error"):
                        continue
                    if (at := time_of(row["time"])) <= since:
                        continue
                    path, does = row["request"]["path"], row["request"]["operation"]
                    if does in ("create", "update", "patch", "delete"):
                        changed |= not path.startswith(("vault/data/log/", "auth/approle/login"))  # fmt: skip
                    elif does == "read" and path.startswith("vault/data/open/"):
                        name = path.removeprefix("vault/data/open/")[:200]
                        found += [_use(row, name, at)] * (name != vault_ask.OUT)
                    until = max(until, at)
    return found, changed, until


def time_of(text: str) -> float:
    """Nine digits behind the point are more than Python takes."""
    whole, _, part = text.removesuffix("Z").partition(".")
    return time_at(whole) + float(f"0.{part or 0}")


def time_at(whole: str) -> float:
    import calendar

    return calendar.timegm(time.strptime(whole, "%Y-%m-%dT%H:%M:%S"))


def _use(row: Row, name: str, at: float) -> Row:
    """Every reading. That it only looks at the value a machine says itself, so that decides only how it is shown."""
    heads: Mapping[str, list[str]] = row["request"].get("headers") or {}
    said = parse_qs(next((v[0] for k, v in heads.items() if k.lower() == "x-harness-who"), ""))  # fmt: skip
    use = {key: said.get(key, [""])[0][:200] for key in ("agent", "thread", "project", "for")}  # fmt: skip
    machine = row["auth"].get("metadata", {}).get("role_name") or row["auth"].get("display_name", "")  # fmt: skip
    return {"name": name, "machine": machine, **use, "at": at}


# ---- How it stands ---------------------------------------------------------------------------------------------------


def health(conf: paths.HarnessPaths) -> tuple[bool, str] | None:
    """One line for `harness doctor`. None where there is no vault for this machine."""
    if not vault_rules.sign_in_file(conf).exists():
        return None
    me = vault_rules.Who("shell", "doctor", vault_rules.here(conf), "")
    try:
        with vault_ask.Server(conf, me) as v:
            last = v.log("copy")
    except HarnessError as exc:
        why = {"vault_silent": "does not answer", "vault_machine_shut": "is not open for this machine"}  # fmt: skip
        return (
            False,
            f"The vault {why.get(exc.code, 'can not be asked with the sign-in of this machine')}.",
        )
    if not last.get("at"):
        return (
            False,
            "The vault answers and is open, but there is no copy of it on another machine.",
        )
    age = time.time() - last["at"]
    text = f"The vault answers and is open. Its last copy went to {last['on']} {neighbours.since(age)} ago."
    return age < LATE_S, text
