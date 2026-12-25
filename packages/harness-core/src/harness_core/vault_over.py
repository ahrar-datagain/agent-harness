"""What lay in our own store goes to the server, once, on each machine that has something. Goes itself with the next version.

`bring` can run as often as somebody likes: each value has a number that goes along, and what is there already is only
compared. What somebody has taken out there since then does not come back. `delete` first brings and compares everything once more, and takes nothing away unless all of it is there.
"""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import creds, files, paths, vault_list
from harness_core.errors import HarnessError
from harness_core.vault_ask import SAID, Held, Server
from harness_core.vault_rules import Row, Who, no, who

_ID: Final = re.compile(r"[0-9a-f]{24}")
_LOOK: Final = f"{SAID}look"


class Over(NamedTuple):
    entries: int
    others: dict[str, str]
    """Those that have another name there, because somebody else had theirs."""
    typed: int
    """What a person had typed here and the vault had not taken yet."""
    lost: list[str]
    """What can't be opened here any more. It has to be given anew."""


def _folder(conf: paths.HarnessPaths) -> Path:
    return conf.state / "vault"


def there(conf: paths.HarnessPaths) -> list[Path]:
    """What is left of the store on this machine."""
    boxes = ("vault", "values", "copies")
    return [one for box in boxes for one in sorted(_folder(conf).glob(f"{box}.sqlite3*"))]  # fmt: skip


def _rows(conf: paths.HarnessPaths, box: str, ask: str) -> list[Row]:
    file = _folder(conf) / f"{box}.sqlite3"
    if not file.exists():
        return []
    with closing(files.open_sqlite(file, write=True, timeout=20)) as db:
        db.row_factory = sqlite3.Row
        table = re.search(r"FROM (\w+)", ask)
        known = "SELECT 1 FROM sqlite_master WHERE name = ?"
        if table and not db.execute(known, (table[1],)).fetchone():
            return []
        return [dict(row) for row in db.execute(ask)]


def _opened(conf: paths.HarnessPaths, box: str) -> dict[str, Row]:
    """Each value of the store by its id, as far as it can be opened. Whoever changed one byte of it has made it none."""
    master, values = (conf.keys_dir / "vault.key"), dict[str, Row]()
    for row in _rows(conf, box, "SELECT id, data FROM sealed"):
        id_, mark, body = str(row["id"]), row["data"][:32], row["data"][32:]
        seal, sign = (hmac.digest(master.read_bytes(), f"{one} {id_}".encode(), "sha256") for one in ("seal", "mark"))  # fmt: skip
        if hmac.compare_digest(hmac.digest(sign, body, "sha256"), mark):
            # harness: allow-loop-io once in the life of a machine, and each value has a key of its own
            values[id_] = json.loads(_plain(body, seal))
    return values


def _plain(body: bytes, key: bytes) -> bytes:
    """The key goes through a pipe, because every program of the machine can read the arguments."""
    take, give = os.pipe()
    try:
        with open(give, "wb") as pipe:
            pipe.write(key.hex().encode() + b"\n")
        call = ["openssl", "enc", "-aes-256-cbc", "-md", "sha256", "-pass", f"fd:{take}", "-d"]  # fmt: skip
        return subprocess.run(call, input=body, capture_output=True, pass_fds=(take,), timeout=30, check=True).stdout  # fmt: skip
    except FileNotFoundError:
        raise HarnessError("sealed_no_openssl") from None
    finally:
        os.close(take)


def bring(conf: paths.HarnessPaths) -> Over:
    me, now, others, lost = who(conf), int(time.time()), dict[str, str](), list[str]()
    entries = _rows(conf, "vault", "SELECT * FROM entries ORDER BY name")
    given = _rows(conf, "vault", "SELECT * FROM given ORDER BY until = 0, until, n")
    sites = {row["name"]: row for row in _rows(conf, "vault", "SELECT * FROM sites")}
    values = _opened(conf, "values")
    known = {row["id"] for row in _rows(conf, "here", "SELECT id FROM over_there")}
    with Server(conf, me) as v:
        for entry in entries:
            all_ = [row for row in given if row["name"] == entry["name"] and not 0 < row["until"] <= now]  # fmt: skip
            good = [row for row in all_ if row["id"] in values]
            if not good or good[-1]["until"]:
                lost.append(entry["name"])
                continue
            old = [_held(v, entry, row, sites.get(entry["name"], {}), values[row["id"]]) for row in good]  # fmt: skip
            once = good[-1]["id"] in known
            # harness: allow-loop-io each entry is written and compared by itself
            name = vault_list.changed(v, lambda old=old, once=once: _entry(v, old, good[-1], once))  # fmt: skip
            if name != entry["name"]:
                others[entry["name"]] = name
            _brought(conf, good[-1]["id"])
        typed = [_typed(v, conf, *one) for one in _waiting(conf, known)]
    return Over(len(entries) - len(lost), others, len(typed), lost)


def _held(v: Server, entry: Row, row: Row, site: Row, values: Row) -> Held:
    fields, page = cast(dict[str, bool], json.loads(row["fields"])), str(row["page"])
    own = row["id"][10:]
    own = own if _ID.fullmatch(own) else hashlib.sha256(row["id"].encode()).hexdigest()[:24]  # fmt: skip
    more = [one for one in json.loads(site.get("more", "[]")) if one != vault_list.origin(page)]  # fmt: skip
    shown = {one for one, hidden in fields.items() if not hidden}
    about: Row = {
        **{"kind": entry["kind"], "what": entry["what"], "projects": json.loads(entry["projects"])},
        **{"fields": fields, "pages": [page, *more] if page else [], "shut": [], "was": []},
        **{"trusts": bool(site.get("trusts")), "id": own, "at": row["at"], "chat": bool(row["chat"])},
        "by": [row["agent"], row["thread"], row["machine"]],
        "mark": vault_list.mark(v, values, shown),
    }  # fmt: skip
    return Held(entry["name"], 0, about, values, {})


def _brought(conf: paths.HarnessPaths, id_: str) -> None:
    file = _folder(conf) / "here.sqlite3"
    with closing(files.open_sqlite(file, write=True, timeout=20)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS over_there(id TEXT PRIMARY KEY) STRICT")
        db.execute("INSERT OR IGNORE INTO over_there VALUES(?)", (id_,))
        db.commit()


def _entry(v: Server, old: list[Held], row: Row, once: bool) -> str:
    """Under its name, or with a number behind it if that is somebody else's. The older value goes first. Then each is read
    again and compared."""
    all_, new = v.all(), old[-1]
    ours = [one for one in all_ if one.about and one.about["id"] == new.about["id"]]
    if ours:
        name = ours[0].name
    elif once:
        # Taken out since, or it has another value by now.
        return new.name
    else:
        taken = {one.name for one in all_ if not (one.about and one.about["id"] in {it.about["id"] for it in old})}  # fmt: skip
        name = vault_list.free(taken, new.name)
        for one in old:
            there_ = v.get(name, why=_LOOK)
            if there_.about.get("id") == one.about["id"]:
                continue
            v.put(one._replace(name=name, version=there_.version))
            if v.get(name, why=_LOOK).values != one.values:
                raise no("not_over", name=name)
    now = v.get(name, why=_LOOK)
    if now.about["id"] == new.about["id"] and now.values != new.values:
        raise no("not_over", name=name)
    if row["broken_at"]:
        v.say(name, {"broken": new.about["id"]})
    return name


def _waiting(conf: paths.HarnessPaths, known: set[str]) -> Iterable[tuple[str, Row, Who, str]]:  # fmt: skip
    values = _opened(conf, "copies")
    for row in _rows(conf, "here", "SELECT row FROM later WHERE what = 'take' ORDER BY id"):  # fmt: skip
        id_, by, at = cast(list[Any], json.loads(row["row"]))[:3]
        if id_ in values and id_ not in known:
            yield id_, values[id_], Who(*by), at


def _typed(v: Server, conf: paths.HarnessPaths, id_: str, said: Row, by: Who, at: str) -> str:  # fmt: skip
    said = said | {"named": said.get("named", not at)}
    name = vault_list.changed(v, lambda: vault_list.take(v, by, said, trusts=False))["name"]  # fmt: skip
    if at:
        with closing(files.open_sqlite(_folder(conf) / "here.sqlite3", write=True, timeout=20)) as db:  # fmt: skip
            db.execute("INSERT OR IGNORE INTO typed VALUES(?, ?, ?)", (by.thread, at, name))  # fmt: skip
            db.commit()
    _brought(conf, id_)
    return name


def delete(conf: paths.HarnessPaths) -> Over:
    """Everything that held a value here: the store, the copies, and what waited."""
    done = bring(conf)
    if done.lost:
        raise no("not_over", name=done.lost[0])
    for file in there(conf):
        creds.shred(file, root=_folder(conf))
    here = _folder(conf) / "here.sqlite3"
    if here.exists():
        with closing(files.open_sqlite(here, write=True, timeout=20)) as db:
            db.execute("PRAGMA secure_delete=ON")
            for table in ("later", "copies", "copy_for", "seen", "over_there"):
                # harness: allow-loop-io five tables, once in the life of a machine
                db.execute(f"DROP TABLE IF EXISTS {table}")
            db.commit()
    return done
