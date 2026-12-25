"""Where the values of the vault lie on this machine: sealed, in one file of SQLite, each under an id that says nothing.

This is what another store can take the place of. It has to keep a value under an id, read it, let it go, and list its ids.
So it knows no name, no rule and no project, and nothing here is said to anybody.

Each value has two keys of its own, made of the machine's one key and its id: one for the seal, which `openssl` makes, and
one for the mark that shows any change. The key of the machine lies in a file of the same user (`_master`). So this keeps
values out of copies, logs and searches, and not from whoever may read all files of this user.

What the vault writes about its values lies in files of the same sort beside it (`table`). They are read while somebody
writes, and a change is whole or not there.
"""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import stat
import subprocess
import time
from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager
from typing import Final

from harness_core import files, paths
from harness_core.errors import HarnessError

BUSY_S: Final = 20.0
"""How long somebody waits for others who write just then. Each of them takes some milliseconds."""
_SEALED: Final = (
    "CREATE TABLE IF NOT EXISTS sealed(id TEXT PRIMARY KEY, data BLOB NOT NULL) STRICT"
)
_MARK: Final = 32
_CIPHER: Final = ("openssl", "enc", "-aes-256-cbc", "-md", "sha256", "-pass")
"""Without its slow way from a password to a key: the key is no password but 256 bits of chance, and what macOS brings along
does not know that way."""


@contextmanager
def table(
    conf: paths.HarnessPaths, name: str, tables: str, *, change: bool = False
) -> Generator[sqlite3.Connection]:
    """One look, or one change that is whole or not at all. A look waits for nobody and stops nobody. ``tables`` only ever gets
    more statements, each with IF NOT EXISTS: a file of an older harness gets those that it lacks, and an older one still
    reads the file."""
    path = conf.ensure_state_dir(conf.state / "vault") / f"{name}.sqlite3"
    db = files.open_sqlite(path, write=True, timeout=BUSY_S, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        statements = tables.split(";")
        if db.execute("PRAGMA user_version").fetchone()[0] < len(statements):
            os.chmod(path, files.FILE_MODE)
            files.share_sqlite(db)
            db.execute("BEGIN IMMEDIATE")
            for one in statements:
                # harness: allow-loop-io the few statements that make a new file
                db.execute(one)
            db.execute(f"PRAGMA user_version={len(statements)}")
            db.execute("COMMIT")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE" if change else "BEGIN")
        yield db
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")
        db.close()


# ---- Keep, read, let go, list ----------------------------------------------------------------------------------------


def new_id(like: str = "") -> str:
    """The time is in it, so whoever finds a value that no list names knows whether somebody is only about to. With ``like``
    the rest is as in that one (`own`)."""
    return f"{int(time.time()):010x}{like or secrets.token_hex(12)}"


def own(id_: str) -> str:
    """What a value takes along when it goes into the vault of another machine. No other value has it."""
    return id_[10:]


def anew(id_: str) -> str:
    """For the same value, written once more. It is never the id of before: what lies under that has to stay until the list
    names the new one."""
    return f"{max(int(time.time()), born(id_) + 1):010x}{own(id_)}"


def born(id_: str) -> int:
    return int(id_[:10], 16)


def keep(
    conf: paths.HarnessPaths, box: str, id_: str, values: Mapping[str, object]
) -> None:
    seal, mark = _keys(conf, id_)
    body = _openssl(json.dumps(values).encode(), seal)
    data = hmac.digest(mark, body, "sha256") + body
    with table(conf, box, _SEALED, change=True) as db:
        db.execute("INSERT OR REPLACE INTO sealed VALUES(?, ?)", (id_, data))


def read(conf: paths.HarnessPaths, box: str, id_: str) -> dict[str, str]:
    with table(conf, box, _SEALED) as db:
        row = db.execute("SELECT data FROM sealed WHERE id = ?", (id_,)).fetchone()
    if row is None:
        raise HarnessError("sealed_gone")
    seal, mark = _keys(conf, id_)
    body = row["data"][_MARK:]
    good = hmac.compare_digest(hmac.digest(mark, body, "sha256"), row["data"][:_MARK])
    if not good:
        raise HarnessError("sealed_changed")
    return json.loads(_openssl(body, seal, "-d"))


def gone(conf: paths.HarnessPaths, box: str, ids: Collection[str]) -> None:
    if not ids:
        return
    with table(conf, box, _SEALED, change=True) as db:
        some = "DELETE FROM sealed WHERE id IN (SELECT value FROM json_each(?))"
        db.execute(some, (json.dumps([*ids]),))


def ids(conf: paths.HarnessPaths, box: str) -> set[str]:
    with table(conf, box, _SEALED) as db:
        return {str(row["id"]) for row in db.execute("SELECT id FROM sealed")}


def left_over(conf: paths.HarnessPaths, box: str, listed: Collection[str]) -> None:
    """Let go what no list names. It was cut off between the value and the list, and that takes no hour."""
    old = time.time() - 3600
    gone(conf, box, [one for one in ids(conf, box) - {*listed} if born(one) < old])


# ---- The key of this machine -----------------------------------------------------------------------------------------


def own_key(conf: paths.HarnessPaths, use: str) -> bytes:
    return hmac.digest(_master(conf), use.encode(), "sha256")


def _keys(conf: paths.HarnessPaths, id_: str) -> tuple[bytes, bytes]:
    return own_key(conf, f"seal {id_}"), own_key(conf, f"mark {id_}")


def _master(conf: paths.HarnessPaths) -> bytes:
    path = conf.keys_dir / "vault.key"
    conf.ensure_config_dir(path.parent)
    if not os.path.lexists(path):
        # Of two who come first at the same moment, one is too late, and both read the same.
        files.atomic_write(path, secrets.token_bytes(32), replace=False)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != files.FILE_MODE
        or info.st_nlink != 1
        or len(key := path.read_bytes()) != hashlib.sha256().digest_size
    ):
        raise HarnessError("sealed_key_unsafe")
    return key


def _openssl(data: bytes, key: bytes, *way: str) -> bytes:
    """The key goes through a pipe, because every program of the machine can read the arguments."""
    take, give = os.pipe()
    try:
        with open(give, "wb") as pipe:
            pipe.write(key.hex().encode() + b"\n")
        call = [*_CIPHER, f"fd:{take}", *way]
        done = subprocess.run(
            call, input=data, capture_output=True, pass_fds=(take,), timeout=30
        )
    except FileNotFoundError:
        raise HarnessError("sealed_no_openssl") from None
    except subprocess.TimeoutExpired:
        raise HarnessError("sealed_too_slow") from None
    finally:
        os.close(take)
    if done.returncode:
        raise HarnessError("sealed_refused")
    return done.stdout
