import json
import sqlite3
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import NamedTuple, cast

from harness_core import desk, migration_view, older_read, readings
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest, join


class CollectionOrder(NamedTuple):
    id: str
    writer: str
    reader: str
    project: str
    repo: str
    base: str
    tip: str
    form: str

    @classmethod
    def read(cls, raw: object) -> CollectionOrder | None:
        if not isinstance(raw, dict):
            return None
        fields = cast(Row, raw)
        if fields.keys() != set(cls._fields) or not all(isinstance(x, str) and x for x in fields.values()):
            return None
        order = cls(**fields)
        return order if order.form == readings.REPRODUCE_FORM else None

    def matches(self, one: readings.Reading) -> bool:
        return self == CollectionOrder(one.id, join(one.writer), join(one.reader), self.project, one.repo, one.base, one.tip, one.form)


def accept(db: sqlite3.Connection, here: str, ask: Row, now: float) -> None:
    new = ask["new"]
    order = CollectionOrder.read(ask["collector"])
    if (
        not order
        or not here
        or ask.get("successor")
        or order.writer != join(ask["lead"])
        or here == ask["lead"][0]
        or order.reader != join((here, new["thread"]))
        or (order.project, order.repo, order.tip) != (new["project"], ask["repo"], ask["tip"])
        or new["order"] != readings.OURS + order.id
        or readings.marked(ask["mark"]) != order.id
        or ask["mark"] != readings.mark(order.id)
        or not new["text"].startswith(ask["mark"] + " ")
    ):
        return
    db.execute("DELETE FROM kept WHERE name GLOB 'older-order:*' AND at < ?", (now - readings.KEPT_S,))
    db.execute(
        """INSERT OR IGNORE INTO kept(name,at,said)
           SELECT ?,?,? FROM desk_led WHERE thread=? AND lead=?""",
        ("older-order:" + order.id, now, json.dumps(ask["collector"]), new["thread"], order.writer),
    )


def received(state: Path, here: str, ids: Collection[str]) -> dict[str, CollectionOrder]:
    if not here or not ids:
        return {}
    with migration_view.opened(desk.store(state)) as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desk_led'").fetchone():
            return {}
        ask = """SELECT k.said FROM json_each(?2) x CROSS JOIN kept k ON k.name='older-order:' || x.value
                 CROSS JOIN desk_led l ON l.thread=substr(k.said ->> 'reader', length(?1)+2)
                 WHERE json_valid(k.said) AND k.said ->> 'id'=x.value AND k.said ->> 'writer'=l.lead
                   AND k.said ->> 'reader'=?1 || char(9) || l.thread AND l.at<=k.at"""
        return {order.id: order for (raw,) in db.execute(ask, (here, json.dumps([*ids]))) if (order := CollectionOrder.read(json.loads(raw)))}


def confirm(state: Path, here: str, requests: Collection[tuple[str, str]], found: Row) -> None:
    wanted = {readings.marked(mark): thread for thread, mark in requests if thread in found}
    for id_, order in received(state, here, wanted).items():
        if order.reader == join((here, wanted[id_])):
            found[wanted[id_]]["collector"] = digest(order._asdict())


def accepted(hand: readings.Hand, one: readings.Reading, stand: Row, world: desk.World) -> Row | None:
    if not stand.get("collector") or one.form != readings.REPRODUCE_FORM:
        return None
    recorded: Row = hand.about.get("order") or {}
    orders = recorded.get("collector")
    raw = cast(Row, orders).get(one.id) if isinstance(orders, dict) else None
    order = CollectionOrder.read(raw)
    if (
        not order
        or not order.matches(one)
        or one.replacement
        or not one.began
        or one.began != stand.get("began")
        or world.now(one.reader) != one.reader
        or world.now(one.writer) != one.writer
        or world.here != one.writer[0]
        or world.here == one.reader[0]
        or stand.get("collector") != digest(raw)
        or len(readings.verdict_lines(stand["answer"])[1]) != 1
    ):
        return None
    faults = [item for item in older_read.parse(stand["answer"], reading=one).faults if item.piece is None]
    return {"collector": raw, "began": one.began, "faults": faults} if faults else None


def stage(db: sqlite3.Connection, reports: Mapping[str, Row], changed: Collection[str], now: float) -> None:
    picked = [reports[key] for key in changed if key in reports]
    if not picked:
        return
    db.execute(
        f"""INSERT OR IGNORE INTO kept(name,at,said)
            SELECT 'older-report:' || r.id || ':' || f.key, ?2, json_object('collector',j.value -> 'collector','fault',f.value)
            FROM json_each(?1) j
            CROSS JOIN readings r ON r.id=j.value ->> '$.collector.id'
            CROSS JOIN reading_hands h ON h.thread=r.thread AND h.tip=r.tip
            CROSS JOIN json_each(j.value,'$.faults') f
            WHERE r.state IN ('go','fix') AND r.ended=?2 AND NOT r.halted AND r.began=j.value ->> 'began'
              AND r.reader=j.value ->> '$.collector.reader' AND r.tip=j.value ->> '$.collector.tip'
              AND r.repo=j.value ->> '$.collector.repo' AND r.base=j.value ->> '$.collector.base'
              AND h.unit=r.unit AND h.lead=r.lead AND h.began=r.began
              AND h.about ->> '$.piece.repo'=r.repo AND h.about ->> '$.piece.base'=r.base AND h.about ->> '$.piece.tip'=r.tip
              AND h.about -> ('$.order.collector.' || r.id)=j.value -> 'collector' AND ({readings.FORM_SQL})=?3""",
        (json.dumps(picked), now, readings.REPRODUCE_FORM),
    )


def pending(state: Path) -> list[tuple[str, float, Row]]:
    with migration_view.opened(readings.store(state)) as db:
        return [(key, at, json.loads(said)) for key, at, said in db.execute("SELECT name,at,said FROM kept WHERE name GLOB 'older-report:*'")] if db else []


def delivered(state: Path, keys: Collection[str]) -> None:
    if keys:
        with readings.writing(state) as db:
            db.execute("DELETE FROM kept WHERE name IN (SELECT value FROM json_each(?))", (json.dumps([*keys]),))
