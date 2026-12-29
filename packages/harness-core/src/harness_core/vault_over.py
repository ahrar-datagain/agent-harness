import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Collection, Iterable
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import creds, files, paths, vault_list
from harness_core.errors import HarnessError
from harness_core.vault_ask import SAID, Clash, Held, Server
from harness_core.vault_rules import Row, Who, no, who

_ID: Final = re.compile(r"[0-9a-f]{24}")
_LOOK: Final = f"{SAID}look"


class Over(NamedTuple):
    entries: int
    others: dict[str, str]
    typed: int
    lost: list[str]
    brought: list[str]


def _folder(conf: paths.HarnessPaths) -> Path:
    return conf.state / "vault"


def there(conf: paths.HarnessPaths) -> list[Path]:
    return [one for box in _BOXES for one in sorted(_folder(conf).glob(f"{box}.sqlite3*"))]  # fmt: skip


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
    master, values = (conf.keys_dir / "vault.key"), dict[str, Row]()
    for row in _rows(conf, box, "SELECT id, data FROM sealed"):
        id_, mark, body = str(row["id"]), row["data"][:32], row["data"][32:]
        seal, sign = (hmac.digest(master.read_bytes(), f"{one} {id_}".encode(), "sha256") for one in ("seal", "mark"))  # fmt: skip
        if hmac.compare_digest(hmac.digest(sign, body, "sha256"), mark):
            values[id_] = json.loads(_plain(body, seal))
    return values


def _plain(body: bytes, key: bytes) -> bytes:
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
    now, over = int(time.time()), Over(0, {}, 0, [], [])
    entries = _rows(conf, "vault", "SELECT * FROM entries ORDER BY name")
    given = _rows(conf, "vault", "SELECT * FROM given ORDER BY until = 0, until, n")
    sites = {row["name"]: row for row in _rows(conf, "vault", "SELECT * FROM sites")}
    waiting = [*_waiting(conf)]
    if not entries and not waiting:
        return over
    values = _opened(conf, "values")
    before = {row["id"]: row for row in _rows(conf, "here", "SELECT * FROM came")}
    n = typed = 0
    with Server(conf, who(conf)) as v:
        out = {id_ for one in v.out() for id_ in one.get("ids", [])}
        for entry in entries:
            all_ = [row for row in given if row["name"] == entry["name"] and not 0 < row["until"] <= now]  # fmt: skip
            good = [row for row in all_ if row["id"] in values]
            if len(good) < len(all_) or not good or good[-1]["until"]:
                over.lost.append(entry["name"])
            if not good:
                continue
            old = [_held(v, entry, row, sites.get(entry["name"], {}), values[row["id"]]) for row in good]  # fmt: skip
            came = before.get(good[-1]["id"])
            name = came["name"] if came else entry["name"]
            n += 1
            left = [one.values for one in old if one.about["id"] not in out]
            if left and not _is_there(v, name, left):
                name = vault_list.changed(v, lambda old=old: _entry(v, old))
                over.brought.append(entry["name"])
                _came(conf, good[-1]["id"], name)
            if name != entry["name"]:
                over.others[entry["name"]] = name
        for id_, said, by, at in waiting:
            came = before.get(id_)
            if said is None:
                over.lost.append(f"typed-{id_[-6:]}")
                continue
            typed += 1
            own = {"id": _own(id_)}
            if own["id"] in out or came and _is_there(v, came["name"], [said["fields"]]):  # fmt: skip
                continue
            name = _typed(v, conf, said | own, by, at)
            over.brought.append(name)
            _came(conf, id_, name)
    return over._replace(entries=n, typed=typed)


def _is_there(v: Server, name: str, all_: list[Row]) -> bool:
    held = next((one for one in v.all() if one.about and name in (one.name, *one.about["was"])), None)  # fmt: skip
    if held is None:
        return False
    left = [{*one.values()} for one in all_]
    for n in range(held.version, 0, -1):
        there_ = {*v.get(held.name, why=_LOOK, version=n).values.values()}
        left = [one for one in left if not one <= there_]
        if not left or not there_:
            break
    return not left


def _own(id_: str) -> str:
    return id_[10:] if _ID.fullmatch(id_[10:]) else hashlib.sha256(id_.encode()).hexdigest()[:24]  # fmt: skip


def _held(v: Server, entry: Row, row: Row, site: Row, values: Row) -> Held:
    fields, page = cast(dict[str, bool], json.loads(row["fields"])), str(row["page"])
    more = [one for one in json.loads(site.get("more", "[]")) if one != vault_list.origin(page)]  # fmt: skip
    shown = {one for one, hidden in fields.items() if not hidden}
    about: Row = {
        **{"kind": entry["kind"], "what": entry["what"], "projects": json.loads(entry["projects"])},
        **{"fields": fields, "pages": [page, *more] if page else [], "shut": [], "was": []},
        **{"trusts": bool(site.get("trusts")), "id": _own(row["id"]), "refused": bool(row["broken_at"]), "at": row["at"], "chat": bool(row["chat"])},
        "by": [row["agent"], row["thread"], row["machine"]],
        "mark": v.mark(values, shown),
    }  # fmt: skip
    return Held(entry["name"], 0, about, values, {})


def _came(conf: paths.HarnessPaths, id_: str, name: str) -> None:
    with closing(files.open_sqlite(_folder(conf) / "here.sqlite3", write=True, timeout=20)) as db:  # fmt: skip
        db.execute("CREATE TABLE IF NOT EXISTS came(id TEXT PRIMARY KEY, name TEXT NOT NULL, at INTEGER NOT NULL) STRICT")  # fmt: skip
        db.execute("INSERT OR REPLACE INTO came(id, name, at) VALUES(?, ?, ?)", (id_, name, int(time.time())))  # fmt: skip
        db.commit()


def _entry(v: Server, old: list[Held]) -> str:
    ours = {one.about["id"] for one in old}
    all_ = v.all()
    taken = {one.name for one in all_ if not (one.about and one.about["id"] in ours)}
    name = vault_list.free(taken, old[0].name)
    for one in old:
        now = v.get(name, why=_LOOK)
        if now.version and now.about.get("id") not in ours:
            raise Clash
        if now.about.get("id") != one.about["id"]:
            v.put(one._replace(name=name, version=now.version))
    if not _is_there(v, name, [one.values for one in old]):
        raise no("not_over", name=name)
    return name


def _waiting(conf: paths.HarnessPaths) -> Iterable[tuple[str, Row | None, Who, str]]:
    values = _opened(conf, "copies")
    for row in _rows(conf, "here", "SELECT row FROM later WHERE what = 'take' ORDER BY id"):  # fmt: skip
        id_, by, at = cast(list[Any], json.loads(row["row"]))[:3]
        yield id_, values.get(id_), Who(*by), at


def _typed(v: Server, conf: paths.HarnessPaths, said: Row, by: Who, at: str) -> str:
    said = said | {"named": said.get("named", not at)}
    name = vault_list.changed(v, lambda: vault_list.take(v, by, said, trusts=False))["name"]  # fmt: skip
    if at:
        with closing(files.open_sqlite(_folder(conf) / "here.sqlite3", write=True, timeout=20)) as db:  # fmt: skip
            db.execute("INSERT OR IGNORE INTO typed(thread, at, name) VALUES(?, ?, ?)", (by.thread, at, name))  # fmt: skip
            db.commit()
    return name


_BOXES: Final = ("vault", "values", "copies")
_OURS_HERE: Final = ("later", "copies", "copy_for", "seen", "came")


def _what_lies(conf: paths.HarnessPaths) -> list[list[Row]]:
    store = [_rows(conf, "vault", f"SELECT * FROM {one}") for one in ("entries", "given")]  # fmt: skip
    sealed = [_rows(conf, box, "SELECT id FROM sealed") for box in ("values", "copies")]
    return [*store, *sealed, _rows(conf, "here", "SELECT row FROM later")]


def delete(conf: paths.HarnessPaths) -> tuple[Over, bool]:
    before = _what_lies(conf)
    done = bring(conf)
    if done.lost or done.brought or not _emptied(conf, before):
        return done, False
    for file in there(conf):
        creds.shred(file, root=_folder(conf))
    return done, True


def _emptied(conf: paths.HarnessPaths, before: list[list[Row]]) -> bool:
    with ExitStack() as open_:
        boxes: list[tuple[sqlite3.Connection, Collection[str]]] = []
        for box in (*_BOXES, "here"):
            tables = _OURS_HERE if box == "here" else ()
            if (file := _folder(conf) / f"{box}.sqlite3").exists():
                db = open_.enter_context(closing(files.open_sqlite(file, write=True, timeout=20, isolation_level=None)))  # fmt: skip
                boxes.append((db, [one for one in _locked(db) if one in tables or not tables]))  # fmt: skip
        if _what_lies(conf) != before:
            return False
        for db, tables in boxes:
            for one in (*(f"DROP TABLE {name}" for name in tables), "COMMIT"):
                # harness: allow-loop-io the same four files, and a few tables in each
                db.execute(one)
    return True


def _locked(db: sqlite3.Connection) -> list[str]:
    db.execute("PRAGMA secure_delete=ON")
    db.execute("BEGIN IMMEDIATE")
    all_ = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    return [str(row[0]) for row in db.execute(all_)]
