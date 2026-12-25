"""Scoped credential vault and reference registry with 90-day inactivity auto-deletion.

What a person has given once for all machines is not here but in `vault`, which has a store of its own (`vault_store`).
Nothing here can list, run or delete that.

Strict privacy boundaries:
- Manages ONLY credentials explicitly saved into Harness's own namespace.
- Never scans, imports, harvests, or deletes unrelated personal credentials.
- Never accepts raw secret values in CLI arguments or prints secret bytes to output/logs.
- Enforces inactivity expiry (default 90 days) synchronously on every operation with zero
  background daemons, cron jobs, or unattended processes.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import time
from collections.abc import Collection, Generator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import clock, files, fs, masked, paths, stopping
from harness_core.errors import HarnessError
from harness_core.processes import finish_group

type Doc = dict[str, Any]

SERVICE = "agent-harness-vault"
DEFAULT_TTL_DAYS = 90
MIN_TTL_DAYS = 1
MAX_TTL_DAYS = 365
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_REF_RE = re.compile(r"^[a-z][a-z0-9+.-]{1,20}://[^\s\x00]{1,512}$")
_BACKENDS = ("auto", "macos-keychain", "secret-service", "openssl-sealed", "reference")


def _require(ok: object, code: str) -> None:
    if not ok:
        raise HarnessError("creds_" + code)


def _valid_name(name: str) -> str:
    _require(bool(_NAME_RE.fullmatch(name)), "name")
    return name


def _valid_label(text: str) -> str:
    _require(
        bool(text.strip()) and len(text) <= 256 and all(c.isprintable() for c in text),
        "label",
    )
    return text.strip()


def _valid_ref(uri: str) -> str:
    _require(bool(_REF_RE.fullmatch(uri)), "ref")
    return uri


def _creds_dir(conf: paths.HarnessPaths) -> Path:
    return conf.state / "creds"


def _index_path(conf: paths.HarnessPaths) -> Path:
    return _creds_dir(conf) / "index.json"


def _blobs_dir(conf: paths.HarnessPaths) -> Path:
    return _creds_dir(conf) / "blobs"


def _vault_key_path(conf: paths.HarnessPaths) -> Path:
    return conf.keys_dir / "creds-vault.key"


def _blob_path(conf: paths.HarnessPaths, name: str) -> Path:
    token = hashlib.sha256(f"{SERVICE}:{name}".encode()).hexdigest()
    return _blobs_dir(conf) / f"{token}.enc"


def _now_s(timer: clock.Clock | None = None) -> int:
    return (
        clock.read_ns(clock=clock.SYSTEM if timer is None else timer) // 1_000_000_000
    )


def _run_cmd(
    argv: list[str],
    *,
    input_bytes: bytes = b"",
    pass_secret: bytes | None = None,
    timeout: float = 10.0,
) -> subprocess.CompletedProcess[bytes]:
    r_fd: int | None = None
    pass_fds: tuple[int, ...] = ()
    actual_argv = list(argv)
    try:
        if pass_secret is not None:
            r_fd, w_fd = os.pipe()
            try:
                os.write(w_fd, pass_secret + b"\n")
            finally:
                os.close(w_fd)
            actual_argv = [
                f"fd:{r_fd}" if part == "{PASS_FD}" else part for part in actual_argv
            ]
            pass_fds = (r_fd,)
        with subprocess.Popen(
            actual_argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=pass_fds,
            start_new_session=True,
        ) as proc:
            try:
                out, err = proc.communicate(input_bytes, timeout=timeout)
            finally:
                finish_group(proc)
            return subprocess.CompletedProcess(actual_argv, proc.returncode, out, err)
    finally:
        if r_fd is not None:
            os.close(r_fd)


def _has_secret_service() -> bool:
    if not shutil.which("secret-tool"):
        return False
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return False
    return True


def detect_backend(requested: str = "auto") -> str:
    _require(requested in _BACKENDS, "backend")
    if requested != "auto":
        if requested == "macos-keychain":
            _require(
                paths.current_platform() == "darwin" and bool(shutil.which("security")),
                "backend_unavailable",
            )
        elif requested == "secret-service":
            _require(_has_secret_service(), "backend_unavailable")
        elif requested == "openssl-sealed":
            _require(bool(shutil.which("openssl")), "backend_unavailable")
        return requested
    if paths.current_platform() == "darwin" and shutil.which("security"):
        return "macos-keychain"
    if _has_secret_service():
        return "secret-service"
    if shutil.which("openssl"):
        return "openssl-sealed"
    raise HarnessError("creds_backend_unavailable")


def _load_or_create_key(conf: paths.HarnessPaths) -> bytes:
    key_path = _vault_key_path(conf)
    conf.ensure_config_dir(key_path.parent)
    if not os.path.lexists(key_path):
        raw = secrets.token_bytes(32)
        files.atomic_write(key_path, raw, mode=files.FILE_MODE, replace=False)
    info = key_path.lstat()
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == files.FILE_MODE
        and info.st_nlink == 1,
        "unsafe_key",
    )
    key = key_path.read_bytes()
    _require(len(key) == 32, "unsafe_key")
    return key


def _derive_keys(master: bytes, salt: bytes, name: str) -> tuple[bytes, bytes]:
    enc = hashlib.pbkdf2_hmac(
        "sha256", master, b"enc:" + salt + name.encode(), 100_000, dklen=32
    )
    mac = hashlib.pbkdf2_hmac(
        "sha256", master, b"mac:" + salt + name.encode(), 100_000, dklen=32
    )
    return enc, mac


def _sealed_put(conf: paths.HarnessPaths, name: str, secret: bytes) -> None:
    master = _load_or_create_key(conf)
    salt = secrets.token_bytes(8)
    enc_key, mac_key = _derive_keys(master, salt, name)
    res = _run_cmd(
        [
            "openssl",
            "enc",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "100000",
            "-S",
            salt.hex(),
            "-pass",
            "{PASS_FD}",
        ],
        input_bytes=secret,
        pass_secret=enc_key.hex().encode("ascii"),
    )
    _require(res.returncode == 0, "encrypt_failed")
    ct = res.stdout
    tag = hmac.new(mac_key, salt + ct + name.encode(), hashlib.sha256).hexdigest()
    envelope = json.dumps(
        {
            "v": 2,
            "salt": salt.hex(),
            "ct": base64.b64encode(ct).decode("ascii"),
            "mac": tag,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    conf.ensure_state_dir(_blobs_dir(conf))
    files.atomic_write(_blob_path(conf, name), envelope, mode=files.FILE_MODE)


def _sealed_get(conf: paths.HarnessPaths, name: str) -> bytes:
    blob = _blob_path(conf, name)
    _require(os.path.lexists(blob), "not_found")
    info = blob.lstat()
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == files.FILE_MODE
        and info.st_nlink == 1,
        "unsafe_vault",
    )
    raw_data: object = json.loads(blob.read_bytes().decode("utf-8"))
    if not isinstance(raw_data, dict):
        raise HarnessError("creds_corrupt")
    raw_dict = cast(dict[object, object], raw_data)
    data: dict[str, object] = {str(k): v for k, v in raw_dict.items()}
    _require(data.get("v") == 2, "corrupt")
    salt_raw = data.get("salt")
    ct_raw = data.get("ct")
    mac_raw = data.get("mac")
    if not (
        isinstance(salt_raw, str)
        and isinstance(ct_raw, str)
        and isinstance(mac_raw, str)
    ):
        raise HarnessError("creds_corrupt")
    salt = bytes.fromhex(salt_raw)
    ct = base64.b64decode(ct_raw)
    master = _load_or_create_key(conf)
    enc_key, mac_key = _derive_keys(master, salt, name)
    expected = hmac.new(mac_key, salt + ct + name.encode(), hashlib.sha256).hexdigest()
    _require(hmac.compare_digest(expected, mac_raw), "corrupt")
    res = _run_cmd(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "100000",
            "-S",
            salt.hex(),
            "-pass",
            "{PASS_FD}",
        ],
        input_bytes=ct,
        pass_secret=enc_key.hex().encode("ascii"),
    )
    _require(res.returncode == 0, "decrypt_failed")
    return res.stdout


def shred(path: Path, *, root: Path) -> None:
    """Remove a file in ``root``, and write over it first."""
    if not os.path.lexists(path):
        return
    with fs.SafeDir.open(path.parent, root=root) as parent:
        info = parent.info(path.name)
        if info is not None:
            parent.overwrite(path.name, info, b"\x00" * info.st_size)
            parent.remove_file(path.name, info)


def _backend_put(
    conf: paths.HarnessPaths, backend: str, name: str, secret: bytes
) -> None:
    if backend == "openssl-sealed":
        _sealed_put(conf, name, secret)
    elif backend == "macos-keychain":
        encoded = base64.b64encode(secret).decode("ascii")
        cmd_line = (
            f"add-generic-password -U -s {shlex.quote(SERVICE)} "
            f"-a {shlex.quote(name)} -w {shlex.quote(encoded)}\n"
        )
        res = _run_cmd(["security", "-i"], input_bytes=cmd_line.encode("utf-8"))
        _require(res.returncode == 0, "vault_write_failed")
    elif backend == "secret-service":
        res = _run_cmd(
            [
                "secret-tool",
                "store",
                "--label",
                f"{SERVICE}:{name}",
                "application",
                SERVICE,
                "harness_cred",
                name,
            ],
            input_bytes=secret,
        )
        _require(res.returncode == 0, "vault_write_failed")
    else:
        raise HarnessError("creds_backend")


def _backend_get(conf: paths.HarnessPaths, backend: str, name: str) -> bytes:
    if backend == "openssl-sealed":
        return _sealed_get(conf, name)
    if backend == "macos-keychain":
        res = _run_cmd(
            ["security", "find-generic-password", "-s", SERVICE, "-a", name, "-w"]
        )
        _require(res.returncode == 0, "not_found")
        return base64.b64decode(res.stdout.strip())
    if backend == "secret-service":
        res = _run_cmd(
            ["secret-tool", "lookup", "application", SERVICE, "harness_cred", name]
        )
        _require(res.returncode == 0 and bool(res.stdout), "not_found")
        return res.stdout
    raise HarnessError("creds_backend")


def _backend_delete(conf: paths.HarnessPaths, backend: str, name: str) -> None:
    if backend == "openssl-sealed":
        shred(_blob_path(conf, name), root=conf.state)
    elif backend == "macos-keychain" and shutil.which("security"):
        _run_cmd(["security", "delete-generic-password", "-s", SERVICE, "-a", name])
    elif backend == "secret-service" and shutil.which("secret-tool"):
        _run_cmd(["secret-tool", "clear", "application", SERVICE, "harness_cred", name])


def _normalize_index(raw: files.JSON) -> dict[str, Doc]:
    if not isinstance(raw, dict):
        return {}
    items = raw.get("items")
    if not isinstance(items, dict):
        return {}
    return {str(k): cast(Doc, v) for k, v in items.items() if isinstance(v, dict)}


def prune_expired(
    conf: paths.HarnessPaths, *, timer: clock.Clock | None = None
) -> list[str]:
    """Delete ONLY Harness-managed credentials inactive for >= ttl_days (default 90 days)."""
    sweep(conf)
    index_file = _index_path(conf)
    if not os.path.lexists(index_file):
        return []
    now = _now_s(timer)
    expired: list[tuple[str, str]] = []

    def mutate(raw: files.JSON) -> files.JSON:
        items = _normalize_index(raw)
        kept: dict[str, files.JSON] = {}
        for name, entry in items.items():
            ttl = int(entry.get("ttl_days", DEFAULT_TTL_DAYS))
            last_used = int(entry.get("last_used_at", entry.get("created_at", 0)))
            if now - last_used >= ttl * 86400:
                expired.append((name, str(entry.get("backend", ""))))
            else:
                kept[name] = cast(files.JSON, entry)
        return {"v": 1, "items": kept}

    files.update_state(index_file, mutate)
    for name, backend in expired:
        if backend != "reference":
            _backend_delete(conf, backend, name)
    return [name for name, _ in expired]


def _public_meta(name: str, entry: Doc, now: int) -> Doc:
    ttl = int(entry.get("ttl_days", DEFAULT_TTL_DAYS))
    last_used = int(entry.get("last_used_at", entry.get("created_at", now)))
    remaining_s = max(0, (last_used + ttl * 86400) - now)
    return {
        "name": name,
        "scope": entry.get("scope"),
        "label": entry.get("label"),
        "backend": entry.get("backend"),
        "ref": entry.get("ref"),
        "created_at": entry.get("created_at"),
        "last_used_at": last_used,
        "ttl_days": ttl,
        "days_remaining": remaining_s // 86400,
    }


def put(
    conf: paths.HarnessPaths,
    name: str,
    *,
    scope: str,
    label: str,
    secret_bytes: bytes | None = None,
    ref: str | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
    backend: str = "auto",
    timer: clock.Clock | None = None,
) -> Doc:
    _valid_name(name)
    scope = _valid_name(scope)
    label = _valid_label(label)
    _require(MIN_TTL_DAYS <= ttl_days <= MAX_TTL_DAYS, "ttl")
    _require((secret_bytes is not None) ^ (ref is not None), "input")
    prune_expired(conf, timer=timer)
    now = _now_s(timer)
    if ref is not None:
        chosen = "reference"
        validated_ref: str | None = _valid_ref(ref)
    else:
        assert secret_bytes is not None
        _require(len(secret_bytes) > 0 and len(secret_bytes) <= 65536, "size")
        chosen = detect_backend(backend)
        _require(chosen != "reference", "backend")
        _backend_put(conf, chosen, name, secret_bytes)
        validated_ref = None
    conf.ensure_state_dir(_creds_dir(conf))
    entry: Doc = {
        "scope": scope,
        "label": label,
        "backend": chosen,
        "ref": validated_ref,
        "created_at": now,
        "last_used_at": now,
        "ttl_days": ttl_days,
    }

    def save(raw: files.JSON) -> files.JSON:
        items = _normalize_index(raw)
        prior = items.get(name)
        if prior and prior.get("backend") not in (None, chosen, "reference"):
            _backend_delete(conf, str(prior["backend"]), name)
        if prior and isinstance(prior.get("created_at"), int):
            entry["created_at"] = prior["created_at"]
        items[name] = entry
        return {"v": 1, "items": cast(files.JSON, items)}

    files.update_state(_index_path(conf), save)
    return _public_meta(name, entry, now)


def has(
    conf: paths.HarnessPaths,
    name: str,
    *,
    scope: str | None = None,
    timer: clock.Clock | None = None,
) -> Doc:
    _valid_name(name)
    pruned = prune_expired(conf, timer=timer)
    now = _now_s(timer)
    items = _normalize_index(files.read_state(_index_path(conf)))
    entry = items.get(name)
    if not entry or (scope is not None and entry.get("scope") != scope):
        return {"exists": False, "name": name, "pruned_expired": len(pruned)}
    return {
        "exists": True,
        **_public_meta(name, entry, now),
        "pruned_expired": len(pruned),
    }


def list_all(
    conf: paths.HarnessPaths,
    *,
    scope: str | None = None,
    timer: clock.Clock | None = None,
) -> Doc:
    pruned = prune_expired(conf, timer=timer)
    now = _now_s(timer)
    items = _normalize_index(files.read_state(_index_path(conf)))
    out = [
        _public_meta(name, entry, now)
        for name, entry in sorted(items.items())
        if scope is None or entry.get("scope") == scope
    ]
    return {"credentials": out, "pruned_expired": pruned}


def delete(
    conf: paths.HarnessPaths, name: str, *, timer: clock.Clock | None = None
) -> Doc:
    _valid_name(name)
    prune_expired(conf, timer=timer)
    removed_backend: list[str] = []

    def drop(raw: files.JSON) -> files.JSON:
        items = _normalize_index(raw)
        entry = items.pop(name, None)
        if entry:
            removed_backend.append(str(entry.get("backend", "")))
        return {"v": 1, "items": cast(files.JSON, items)}

    if os.path.lexists(_index_path(conf)):
        files.update_state(_index_path(conf), drop)
    if removed_backend and removed_backend[0] != "reference":
        _backend_delete(conf, removed_backend[0], name)
    return {"deleted": bool(removed_backend), "name": name}


def reveal(
    conf: paths.HarnessPaths, name: str, *, timer: clock.Clock | None = None
) -> bytes:
    """The value of one active credential, for code of ours that sends it itself.

    No command prints it. Whoever calls this keeps it out of arguments, output, records and errors.
    """
    _valid_name(name)
    prune_expired(conf, timer=timer)
    now = _now_s(timer)
    items = _normalize_index(files.read_state(_index_path(conf)))
    entry = items.get(name)
    _require(entry is not None, "not_found")
    assert entry is not None
    backend = str(entry["backend"])
    _require(backend != "reference", "reference_only")
    secret = _backend_get(conf, backend, name)

    # Touch last_used_at to extend the 90-day inactivity clock.
    def touch(raw: files.JSON) -> files.JSON:
        cur = _normalize_index(raw)
        if name in cur:
            cur[name]["last_used_at"] = now
        return {"v": 1, "items": cast(files.JSON, cur)}

    files.update_state(_index_path(conf), touch)
    return secret


_GUARD = 'cat >/dev/null; rm -f -- "$0"'
"""Waits until nobody holds its input any more, which also happens when we are killed, and then removes the file."""
_FRESH_S = 60


@contextlib.contextmanager
def _private_file(conf: paths.HarnessPaths, secret: bytes) -> Generator[Path]:
    """A file that only this user can read, for as long as one command runs. It is gone afterwards, whatever ends us:
    after a signal by our own hand (`run_with`), after a kill by the guard, and after a power cut by the next `sweep`."""
    path = _tmp(conf) / f".cred-{secrets.token_hex(12)}"
    with subprocess.Popen(
        ["/bin/sh", "-c", _GUARD, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ):
        try:
            files.atomic_write(path, secret, mode=files.FILE_MODE, durable=False)
            # Whoever holds this lock is alive, however long the command takes.
            with path.open("rb") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                yield path
        finally:
            shred(path, root=conf.state)


def _tmp(conf: paths.HarnessPaths) -> Path:
    return conf.ensure_state_dir(_creds_dir(conf) / "tmp")


def sweep(conf: paths.HarnessPaths) -> None:
    """Remove the files of commands whose harness and guard are both gone, as after a power cut."""
    if not (_creds_dir(conf) / "tmp").exists():
        return
    old = time.time() - _FRESH_S
    for path in _tmp(conf).glob(".*"):
        with contextlib.suppress(OSError, HarnessError):
            if path.lstat().st_mtime > old:
                continue
            with path.open("rb") as left:
                fcntl.flock(left, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shred(path, root=conf.state)


def variable(name: str) -> str:
    _require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name), "env_var")
    return name


def run_with(
    conf: paths.HarnessPaths,
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    files_: Mapping[str, bytes],
    hide: Collection[str],
    limit: float,
) -> int:
    """Give values to one command: in variables, and in files whose paths stand in variables. What it prints is masked."""
    all_ = {**os.environ, **env}
    # Whoever asks us to end from here on, ends us only after the files are gone.
    with stopping.listening() as stop, contextlib.ExitStack() as open_:
        for name, value in files_.items():
            all_[name] = str(open_.enter_context(_private_file(conf, value)))
        return masked.run(command, env=all_, hide=hide, limit=limit, stop=stop)


def exec_with_credential(
    conf: paths.HarnessPaths,
    name: str,
    command: list[str],
    *,
    env_var: str | None = None,
    file_env: str = "HARNESS_CRED_FILE",
    timeout: float = 120.0,
    timer: clock.Clock | None = None,
) -> int:
    """Give one active credential to a single command, as a variable or a private file. What it prints is masked."""
    _valid_name(name)
    _require(bool(command), "command")
    place = variable(env_var or file_env)
    secret = reveal(conf, name, timer=timer)
    hide = [secret.decode("utf-8", "replace")]
    env = {place: secret.decode("utf-8").rstrip("\r\n")} if env_var else {}
    files_ = {} if env_var else {place: secret}
    return run_with(conf, command, env=env, files_=files_, hide=hide, limit=timeout)
