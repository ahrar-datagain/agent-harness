"""The server of the vault: OpenBao on one machine, set up by `harness vault up`, with a sign-in for each of the others.

There is one vault, and nothing of a value lies anywhere else. It gets a user of its own where `sudo` needs no password, and is
a service of whoever set it up elsewhere. It opens itself after a start, with a key that only its user can read. Once a day and
after each change a copy of it goes to one machine, and the key lies on another one: neither is of any use alone.

What the vault holds, and who may have it, is said in `vault_list` and `vault_rules`. This knows only machines."""

import base64
import gzip
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import parse_qs

from harness_core import files, machines, neighbours, paths, user_timer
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
ENTRY_MOST: Final = 900_000
"""The server takes no entry of more than a megabyte."""
UNIT: Final = "harness-vault-server"
COPIES: Final = 14
"""Of so many days. A later one of the same day takes the place of the one before."""
LATE_S: Final = 2 * 86_400
LOG_MOST: Final = 50 << 20
TIMER: Final = user_timer.Timer("vault", "# Written by `harness vault up`. A change here is overwritten.")  # fmt: skip
_SIGN_IN: Final = ".config/agent-harness/keys/vault-server.json"
_KEY: Final = ".config/agent-harness/keys/vault-key.json"
_COPIED: Final = ".local/share/harness-vault-copies"

_MACHINE: Final = """
path "vault/data/open/*" { capabilities = ["create", "read", "update", "patch"] }
path "vault/metadata/open/*" { capabilities = ["create", "read", "update", "patch", "list", "delete"] }
path "vault/detailed-metadata/open/*" { capabilities = ["list"] }
path "vault/data/log/*" { capabilities = ["read"] }
"""
_RULES: Final = {
    "tend": 'path "sys/storage/raft/snapshot" { capabilities = ["read"] }\n'
    'path "vault/data/log/*" { capabilities = ["create", "read", "update"] }',
    "owner": 'path "vault/*" { capabilities = ["create", "read", "update", "patch", "delete", "list"] }\n'
    'path "sys/internal/ui/*" { capabilities = ["read"] }',
}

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
    path = "sys/policies/acl/admin"
    data = {{ policy = "path \\"*\\" {{ capabilities = [\\"create\\", \\"read\\", \\"update\\", \\"patch\\", \\"delete\\", \\"list\\", \\"sudo\\"] }}" }}
  }}
  request "way" {{
    operation = "update"
    path = "sys/auth/approle"
    data = {{ type = "approle" }}
  }}
  request "role" {{
    operation = "update"
    path = "auth/approle/role/_admin"
    data = {{ token_policies = ["admin"], token_ttl = "10m" }}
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

[Install]
WantedBy={target}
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
_SET_UP: Final = """set -eu; umask 077; changed=
put() { cat >"$1.new"; chmod "$2" "$1.new"; if cmp -s "$1.new" "$1"; then rm "$1.new"; else mv "$1.new" "$1"; changed=1; fi; }
own() { [ "$ROOT" = 0 ] || chown "$@"; }
if [ "$ROOT" = 1 ]; then
  id harness-vault >/dev/null 2>&1 || useradd --system --user-group --no-create-home --home-dir "$AT" --shell /usr/sbin/nologin harness-vault
  ctl="systemctl"
  # A gigabyte of its own, really written: it gives nothing that it can't write down, so a disk that others fill mustn't stop it.
  if ! mountpoint -q "$AT"; then
    [ -e "$AT.img" ] || { dd if=/dev/zero of="$AT.img.new" bs=1M count=1024 conv=fsync status=none; mkfs.ext4 -q -F -m 0 -E nodiscard "$AT.img.new"; mv "$AT.img.new" "$AT.img"; }
    mkdir -p "$AT"; space="$(systemd-escape -p --suffix=mount "$AT")"
    printf '[Unit]\\nDescription=Harness: the space of the vault\\n[Mount]\\nWhat=%s\\nWhere=%s\\nType=ext4\\nOptions=loop,nodev,nosuid\\n[Install]\\nWantedBy=multi-user.target\\n' "$AT.img" "$AT" >"/etc/systemd/system/$space"
    systemctl daemon-reload; systemctl enable -q --now "$space"
  fi
else ctl="systemctl --user"; loginctl enable-linger 2>/dev/null || echo "It starts only once you sign in, because this machine doesn't allow more."; fi
mkdir -p "$AT" "$(dirname "$UNIT")"; chmod 755 "$AT"
[ -e "$AT/ready" ] || { $ctl stop harness-vault-server 2>/dev/null || :; rm -rf "$AT/raft"; }
mkdir -p "$AT/raft" "$AT/log"; own harness-vault: "$AT/raft"; own "harness-vault:$GROUP" "$AT/log"; chmod 2750 "$AT/log"
read -r key admin || :
for one in key admin; do
  [ "$one" = key ] && given="${key:-}" || given="${admin:-}"
  [ -s "$AT/$one" ] || printf %s "${given:-$(openssl rand -hex 32)}" >"$AT/$one"
  own harness-vault: "$AT/$one"; chmod 400 "$AT/$one"
done
[ -x "$AT/bao-$VERSION" ] || { cp "$PROGRAM" "$AT/bao.new"; chmod 755 "$AT/bao.new"; mv "$AT/bao.new" "$AT/bao-$VERSION"; }
printf %s "$CONFIG" | put "$AT/bao.hcl" 644
printf %s "$TEXT" | put "$UNIT" 644
ls -t "$AT"/bao-* | tail -n +3 | while read -r one; do rm -- "$one"; done
$ctl daemon-reload; $ctl enable -q harness-vault-server
if [ -n "$changed" ]; then $ctl restart harness-vault-server; else $ctl start harness-vault-server; fi
"""


# ---- On this machine and on others -----------------------------------------------------------------------------------


class Kept(NamedTuple):
    """Where the vault of this machine lies, and whose it is."""

    at: Path
    root: bool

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
        there = machines.reach(machines.load(conf)[name])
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
            "server_refused", status=exc.code, path=path.replace("/", ".")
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


def _new_way(address: str, token: str, role: str, rules: str) -> Way:
    """A rule and a sign-in of its own. An older sign-in is worth nothing from now on."""
    call(address, "POST", f"sys/policies/acl/{role}", {"policy": rules}, token)
    where = f"auth/approle/role/{role}"
    call(address, "DELETE", where, None, token)
    more = {
        "token_policies": [role],
        "token_ttl": "1h",
        "token_no_default_policy": True,
    }
    call(address, "POST", where, more, token)
    call(address, "POST", f"{where}/role-id", {"role_id": role}, token)
    made = call(address, "POST", f"{where}/secret-id", {}, token)
    return Way(address, role, made["data"]["secret_id"])


# ---- Setting it up ---------------------------------------------------------------------------------------------------


def up(conf: paths.HarnessPaths, copies: str, key: str, let_in: str = "", *, back: bool = False) -> Iterator[str]:  # fmt: skip
    """Set all of it up, and say each step. Again changes only what is not as it should be. With ``back`` it begins with the
    newest copy instead of nothing."""
    kept, known = _kept(conf), machines.load(conf)
    mine = conf.keys_dir / "vault-tend.json"
    before = cast(Row, files.read_state(mine, default={}))
    copies, key = copies or before.get("copies", ""), key or before.get("key", "")
    if wrong := {copies, key} - {"", *known} or copies and {copies} & {key}:
        raise no("server_which_machine", machine=min(wrong))
    if back and (kept.at / "ready").exists():
        raise no("server_is_there")
    if back and not (copies and key):
        raise no("server_back_from_where")
    if before and not back:
        try:
            tend(conf)  # What it holds now is safe before anything changes.
        except HarnessError as exc:
            if exc.code != "vault_server_silent":
                raise
            yield "It did not run."
    private = _private() if known else ""
    given, copy = "", b""
    if back:
        said = json.loads(_on(conf, key, f"cat {_KEY}"))
        given = f"{said['key']} {said['admin']}\n"
        newest = _on(conf, copies, f"openssl base64 <\"$(ls {_COPIED}/*.snap | tail -n 1)\"")  # fmt: skip
        copy = base64.b64decode(newest)
        gzip.decompress(copy)
    _set_up(conf, kept, private, given)
    here = f"http://127.0.0.1:{PORT}"
    token = _opened(kept, here)
    if back:
        call(here, "POST", "sys/storage/raft/snapshot-force", copy, token, 300)
        token = _opened(kept, here)
        yield "The newest copy is in it."
    kept.do("touch", str(kept.at / "ready"))
    yield f"OpenBao {VERSION} runs and is open."
    _inside(here, token)
    out = _out(here, token, let_in, out=False)
    if bad := {copies, key} & {*out}:
        raise no("server_holder_out", machine=min(bad))
    me = neighbours.name_here(conf.state) or "here"
    if not before or back or not _good(_way(json.dumps(before))):
        before = _new_way(here, token, "_tend", _RULES["tend"])._asdict()
    files.ensure_private_dir(mine.parent)
    files.atomic_write(mine, json.dumps({**before, "copies": copies, "key": key}).encode())  # fmt: skip
    if key:
        _put(conf, key, _KEY, json.dumps({one: kept.do("cat", str(kept.at / one)) for one in ("key", "admin")}).encode())  # fmt: skip
        yield f"Its key is kept on {key} as well."
    for name in dict.fromkeys((me, *known)):
        if known.get(name, {}).get(machines.NO_VAULT) or name in out:
            if name in _keys(here, token, "auth/approle/role"):
                shut_out(conf, name)
            yield f"{name} gets no sign-in: " + (
                "somebody has shut it out."
                if name in out
                else f"`{machines.NO_VAULT}` in host.toml."
            )
            continue
        address = here if name == me else f"http://{private}:{PORT}"
        try:
            # harness: allow-loop-io once for each machine
            old = _way(_on(conf, name if name in known else "", f"cat {_SIGN_IN} 2>/dev/null || :"))  # fmt: skip
            if old and old.address == address and old.role == name and _good(old._replace(address=here)):  # fmt: skip
                yield f"{name} has its sign-in."
                continue
            way = _new_way(here, token, name, _MACHINE)._replace(address=address)
            _put(conf, name if name in known else "", _SIGN_IN, json.dumps(way._asdict()).encode())  # fmt: skip
            yield f"{name} has a new sign-in."
        except HarnessError as exc:
            if exc.code != "vault_server_machine_silent":
                raise
            yield f"{name} DID NOT ANSWER, and has no new sign-in. Do the same again once it is there."
    harness = user_timer.quoted(str(conf.home / ".local/bin/harness"))
    TIMER.apply(
        {
            TIMER.service: f"{TIMER.mark}\n[Unit]\nDescription=Harness: copy the vault, and note who used it\n\n[Service]\n"
            f"Type=oneshot\nExecStart={harness} vault tend\nTimeoutStartSec=600\n{user_timer.environment()}",
            TIMER.timer: f"{TIMER.mark}\n[Unit]\nDescription=Harness: the vault, every five minutes\n\n[Timer]\n"
            "OnBootSec=1min\nOnUnitActiveSec=5min\nAccuracySec=10s\n\n[Install]\nWantedBy=timers.target\n",
        }
    )
    tend(conf, copy=True)
    yield (
        f"A copy lies on {copies}."
        if copies
        else "THERE IS NO COPY on another machine: --copies NAME --key NAME."
    )
    yield f"In the browser: http://{private or '127.0.0.1'}:{PORT}/ui"


def _private() -> str:
    """The address in Tailscale. That network encrypts by itself, and nothing else may be used without a certificate."""
    try:
        ran = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=20)  # fmt: skip
        return ran.stdout.split()[0]
    except OSError, IndexError, subprocess.SubprocessError:
        raise no("server_no_private_network") from None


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
        with urllib.request.urlopen(address, timeout=60) as answer, archive.open("wb") as to:  # fmt: skip
            shutil.copyfileobj(answer, to)
    except OSError:
        raise no("server_no_download") from None
    with archive.open("rb") as raw:
        if hashlib.file_digest(raw, "sha256").hexdigest() != SUMS[kind]:
            raise no("server_not_genuine")
    with tarfile.open(archive) as packed:
        packed.extract("bao", folder, filter="data")
    archive.unlink()
    return folder / "bao"


def _set_up(conf: paths.HarnessPaths, kept: Kept, private: str, given: str) -> None:
    at, root = str(kept.at), kept.root
    ways = [_LISTENER.format(one, PORT, PORT + 1) for one in ("127.0.0.1", private) if one]  # fmt: skip
    unit = Path("/etc/systemd/system") if root else user_timer.folder()
    text = _UNIT.format(at=at, version=VERSION, user=_ALONE.format(at=at) if root else "", target="multi-user.target" if root else "default.target")  # fmt: skip
    config = _CONFIG.format(at=at, port=PORT, cluster=PORT + 1, listeners="\n".join(ways))  # fmt: skip
    folder = conf.ensure_state_dir(conf.state / "vault" / f"set-up-{secrets.token_hex(4)}")  # fmt: skip
    try:
        words = {"ROOT": str(int(root)), "AT": at, "UNIT": str(unit / "harness-vault-server.service"), "GROUP": str(os.getgid())}  # fmt: skip
        words |= {"VERSION": VERSION, "PROGRAM": str(_program(kept, folder)), "CONFIG": config, "TEXT": text}  # fmt: skip
        env = [f"{name}={value}" for name, value in words.items()]
        ran = subprocess.run([*(["sudo", "-n"] if root else []), "env", *env, "bash", "-c", _SET_UP], input=given or "\n", capture_output=True, text=True, timeout=120)  # fmt: skip
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if ran.returncode:
        raise no("server_set_up", step=_last(ran.stderr))


def _opened(kept: Kept, here: str) -> str:
    """Wait until it is open, and sign in with the way that is kept for this."""
    way = Way(here, "_admin", kept.do("cat", str(kept.at / "admin")))
    until = time.monotonic() + 90
    while True:
        try:
            return sign_in(way)
        except HarnessError:
            if time.monotonic() > until:
                raise no("server_not_open") from None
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

    there = ask("GET", "sys/mounts")["data"]
    if "vault/" not in there:
        ask("POST", "sys/mounts/vault", {"type": "kv", "options": {"version": "2"}})
        time.sleep(2)  # It turns itself into the second version just then.
    ask("POST", "vault/config", {"max_versions": 20, "cas_required": True})
    lists: Row = {"mark": {"key": secrets.token_hex(32)}, "uses": {"uses": [], "at": time.time()}, "copy": {"at": 0, "on": ""}, "out": {"names": []}}  # fmt: skip
    lying = _keys(here, token, "vault/metadata/log")
    for name, row in lists.items():
        if name not in lying:
            ask("POST", f"vault/metadata/log/{name}", {"max_versions": 1})
            ask("POST", f"vault/data/log/{name}", {"options": {"cas": 0}, "data": row})
    ask("POST", "sys/config/auditing/request-headers/X-Harness-Who", {"hmac": False})
    ask("POST", "sys/policies/acl/owner", {"policy": _RULES["owner"]})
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
    """At once, also for whoever is signed in there now, and for good: `up` gives it nothing before somebody lets it in."""
    here = f"http://127.0.0.1:{PORT}"
    token = _opened(_kept(conf), here)
    if name not in [x for x in _keys(here, token, "auth/approle/role") if x[0] != "_"]:
        raise no("server_which_machine", machine=name)
    for path in (f"sys/policies/acl/{name}", f"auth/approle/role/{name}"):
        # harness: allow-loop-io two questions
        call(here, "DELETE", path, None, token)
    _out(here, token, name)


def owner(conf: paths.HarnessPaths, name: str, password: str) -> None:
    """A person's own way in, for the page in the browser."""
    here = f"http://127.0.0.1:{PORT}"
    said = {"password": password, "token_policies": ["owner"], "token_ttl": "12h"}
    call(here, "POST", f"auth/userpass/users/{name}", said, _opened(_kept(conf), here))


# ---- Every five minutes ----------------------------------------------------------------------------------------------


def tend(conf: paths.HarnessPaths, *, copy: bool = False) -> None:
    """Note who has used what, and send a copy away if something has changed, and once a day."""
    mine = conf.keys_dir / "vault-tend.json"
    # The timer and somebody who sets it up again can come at the same moment.
    lock = conf.ensure_state_dir(conf.state / "vault") / "tend.lock"
    with files.exclusive_lock(lock, timeout_s=300):
        said = cast(Row, files.read_state(mine, default={}))
        if not said:
            raise no("server_no_server")
        kept, here, now = _kept(conf), said["address"], time.time()
        log = kept.at / "log/audit.log"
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
            _write(here, token, "uses", lying["metadata"]["version"], {"uses": uses, "at": until})  # fmt: skip
        if log.stat().st_size > LOG_MOST:
            kept.do("systemctl", *([] if kept.root else ["--user"]), "reload", UNIT)
        last: Row = call(here, "GET", "vault/data/log/copy", None, token)["data"]
        old = now - last["data"]["at"] > 86_400
        if not said["copies"] or not (copy or said.get("due") or old):
            return
        data = call(here, "GET", "sys/storage/raft/snapshot", None, token, 300)
        gzip.decompress(data)
        name = time.strftime("%Y%m%d", time.gmtime(now))
        rest = f"cd {_COPIED} && ls *.snap | sort -r | tail -n +{COPIES + 1} | while read -r one; do rm -- \"$one\"; done"  # fmt: skip
        _put(conf, said["copies"], f"{_COPIED}/{name}.snap", data, rest)
        _write(here, token, "copy", last["metadata"]["version"], {"at": now, "on": said["copies"]})  # fmt: skip
        files.atomic_write(mine, json.dumps({**said, "due": False}).encode())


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
        with file.open() as lines:
            for line in lines:
                if '"type":"response"' not in line or '"error":"' in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # The server is just writing it. The next time it is whole.
                at = time_of(row["time"])
                asked = row["request"]
                path, does = asked["path"], asked["operation"]
                if at <= since:
                    continue
                until = max(until, at)
                if does in ("create", "update", "patch", "delete"):
                    changed |= not path.startswith(("vault/data/log/", "auth/approle/login"))  # fmt: skip
                elif does == "read" and path.startswith("vault/data/open/"):
                    use = _use(row, path.removeprefix("vault/data/open/"), at)
                    found += [use] if use else []
    return found, changed, until


def time_of(text: str) -> float:
    """Nine digits behind the point are more than Python takes."""
    whole, _, part = text.removesuffix("Z").partition(".")
    return time_at(whole) + float(f"0.{part or 0}")


def time_at(whole: str) -> float:
    import calendar

    return calendar.timegm(time.strptime(whole, "%Y-%m-%dT%H:%M:%S"))


def _use(row: Row, name: str, at: float) -> Row | None:
    heads: Mapping[str, list[str]] = row["request"].get("headers") or {}
    said = parse_qs(next((v[0] for k, v in heads.items() if k.lower() == "x-harness-who"), ""))  # fmt: skip
    use = {key: said.get(key, [""])[0][:200] for key in ("agent", "thread", "project", "for")}  # fmt: skip
    if use["for"].startswith("said: "):
        return None
    machine = row["auth"].get("metadata", {}).get("role_name") or row["auth"].get("display_name", "")  # fmt: skip
    return {"name": name, "machine": machine, **use, "at": at}


# ---- How it stands ---------------------------------------------------------------------------------------------------


def health(conf: paths.HarnessPaths) -> tuple[bool, str] | None:
    """One line for `harness doctor`. None where there is no vault for this machine."""
    try:
        way = _way((conf.keys_dir / "vault-server.json").read_text())
    except OSError:
        return None
    if not way:
        return False, "The sign-in of this machine for the vault can't be read."
    try:
        last = call(way.address, "GET", "vault/data/log/copy", None, sign_in(way), 10)["data"]["data"]  # fmt: skip
    except HarnessError as exc:
        why = "does not answer" if exc.code == "vault_server_silent" else "is not open for this machine"  # fmt: skip
        return False, f"The vault at {way.address} {why}."
    if not last["at"]:
        return (
            False,
            "The vault answers and is open, but there is no copy of it on another machine.",
        )
    age = time.time() - last["at"]
    text = f"The vault answers and is open. Its last copy went to {last['on']} {neighbours.since(age)} ago."
    return age < LATE_S, text
