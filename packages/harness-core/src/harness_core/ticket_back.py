"""The way back: what a person writes, answers or decides in a ticket reaches whoever works on it, and what becomes of that.

Colophon tells of each change as it happens. Only what somebody did at the screen counts as a person's word: programs and agents write by
other ways. It goes as every message of the harness goes, so it follows a thread that has moved, and arrives once. If nobody works on
the ticket, or it can't arrive, it lies on the desk of whoever leads the project. So does a ticket that a person sets to start."""

import json
import subprocess
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    colophon_tickets,
    desk,
    kept_messages,
    migration_view,
    neighbours_list,
    older,
    threads,
    ticket_shows,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address

SCREEN: Final = "dashboard"
"""How Colophon calls a change that somebody made at the screen."""
WAITS_S: Final = 600
"""After so long a word that could not be handed over yet lies on the lead's desk as well. It still goes to the thread."""
OVER_S: Final = 14 * 86_400
APP: Final = "https://app.colophon.here"
_FIELDS: Final = {"summary": "the title", "description": "the text", "due": "the day by which it is due", "due_at": "the day by which it is due", "priority": "how urgent it is", "assignee": "who is responsible", "context": "how it stands", "work": "the list of steps and outcomes"}  # fmt: skip
_LETTERS: Final = 6000


def address(key: str) -> str:
    return f"{APP}/tickets/issue/{key}"


def follow(cursor: str) -> subprocess.Popen[str]:
    """Colophon's own program, which waits for the next change and asks again by itself. Without a cursor it begins now."""
    exe = colophon_tickets.resolve_binary()
    if not exe:
        raise HarnessError("colophon_not_installed")
    after = ["--after", cursor] if cursor else []
    return subprocess.Popen([exe, "changes", *after, "--follow", "--json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)  # fmt: skip


def by_a_person(page: Row) -> bool:
    """Whether somebody has done something at the screen that this page tells of. It can have a next step, so it isn't kept waiting."""
    return any(change.get("via") == SCREEN for change in page.get("changes") or ())


def _row(said: object) -> Row:
    """What stands there as a table, or an empty one."""
    return cast(Row, said) if isinstance(said, dict) else {}


def _quoted(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _LETTERS else f"{text[:_LETTERS]}… (the rest stands in the ticket)"  # fmt: skip


def _comment(change: Row) -> str:
    """The words themselves. The feed only says that there are some. The clock of the change and that of the comment are the
    same one, up to the end of one write."""
    row: Row = colophon_tickets.call(["issue", "view", change["issue"]["key"], "--json"])  # fmt: skip
    at = colophon_tickets.ticket_time(change["at"])
    rows: list[Row] = row.get("comments", {}).get("items", [])
    near = [(abs(colophon_tickets.ticket_time(str(one.get(name) or "")) - at), one) for one in rows for name in ("edited_at", "created_at") if one.get(name)]  # fmt: skip
    best = min(near, key=lambda one: one[0], default=None)
    return _quoted(str(best[1].get("body") or "")) if best and best[0] <= 5 else ""


def _answer(change: Row) -> str:
    key = change["issue"]["key"]
    found: Any = colophon_tickets.call(["decision", "list", "--issue", key, "--state", "answered", "--json"])  # fmt: skip
    rows = cast(
        list[Row],
        found if isinstance(found, list) else _row(found).get("decisions", []),
    )
    at = colophon_tickets.ticket_time(change["at"])
    rows = [one for one in rows if one.get("answered_at") and abs(colophon_tickets.ticket_time(one["answered_at"]) - at) <= 5] or rows[:1]  # fmt: skip
    return "\n".join(_quoted(f"Question: {one.get('question', '')}\nAnswer: {_said(one.get('answer'))}") for one in rows[:1])  # fmt: skip


def _said(answer: object) -> str:
    if isinstance(answer, Mapping):
        parts = [str(value) for value in answer.values() if value and not isinstance(value, (dict, list))]  # fmt: skip # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        return " · ".join(parts)
    return str(answer or "")


def _fields(change: Row) -> str:
    """What a person has changed in the ticket itself, as far as the feed says it."""
    out: list[str] = []
    changes = _row(change.get("changes"))
    for name in change.get("fields") or ():
        if name == "work":
            items: list[Row] = _row(changes.get("work")).get("items") or []
            for item in items:
                was, is_ = _row(item.get("from")), _row(item.get("to"))
                title = str(is_.get("title") or was.get("title") or "")
                if not is_:
                    out.append(f'took "{title}" off the list')
                elif not was:
                    out.append(f'added "{title}" to the list')
                elif was.get("state") != is_.get("state"):
                    out.append(f'set "{title}" to {str(is_["state"]).replace("_", " ")}')  # fmt: skip
                elif was.get("title") != is_.get("title"):
                    out.append(f'renamed "{was.get("title")}" to "{title}"')
        elif name in _FIELDS:
            out.append(f"changed {_FIELDS[name]}")
    if "context" in (change.get("fields") or ()):
        with suppress(HarnessError, LookupError, TypeError):
            out[-1:] = [out[-1], *_written(change)]
    return "\n".join(f"- {one}" for one in out)


def _written(change: Row) -> list[str]:
    """What is new in the fields that say how it stands."""
    page: Row = colophon_tickets.call(["context", "view", change["issue"]["key"], "--json"])  # fmt: skip
    past: list[Row] = page.get("history") or []
    rows = {int(one["issue_version"]): _row(one.get("context")) for one in past}
    here: Row = rows.get(change["version"], {})
    before: Row = rows.get(max((v for v in rows if v < change["version"]), default=-1), {})  # fmt: skip
    found: list[str] = []
    for name, text in here.items():
        if not isinstance(text, str) or name in ("updated_at", "contributor") or text == before.get(name):  # fmt: skip
            continue
        old = {*str(before.get(name) or "").splitlines()}
        new = [line for line in text.splitlines() if line.strip() and line not in old]
        if new and not all(ticket_shows.SIGN in line for line in new):
            found.append(f"wrote under {name.replace('_', ' ')}: {_quoted(' '.join(new))}")  # fmt: skip
    return found


def words(change: Row) -> str:
    """What a person has said with this change, or nothing if it says nothing to whoever works there."""
    kind = change["kind"]
    if kind in ("commented", "comment_edited"):
        return _comment(change)
    if kind == "decision_answered":
        return _answer(change)
    if kind == "transitioned":
        status = _row(_row(change.get("changes")).get("status"))
        return f"moved it from {_name(status.get('from'))} to {_name(status.get('to'))}"
    if kind == "updated":
        return _fields(change)
    if kind == "deleted":
        return "deleted this ticket"
    return ""


def _name(status: object) -> str:
    return str(status or "nowhere").replace("_", " ")


def starts(change: Row) -> bool:
    """Whether a person has set a ticket to start with this."""
    issue = _row(change.get("issue"))
    before = str(_row(_row(change.get("changes")).get("status")).get("from") or "")
    return change["kind"] == "transitioned" and issue.get("status_category") == "in_progress" and ("todo" in before or "to_do" in before or "backlog" in before)  # fmt: skip


def heard(change: Row, projects: Collection[str], user: str = "", *, late: bool = False) -> Row | None:  # fmt: skip
    """One word of a person, in the form in which it is kept until it has arrived. `user` is the one whose account this machine uses:
    their word counts like one in a conversation, and that of anybody else as a colleague's. If it is `late` and Colophon still doesn't
    show what it is, it says that."""
    issue = _row(change.get("issue"))
    if (
        change.get("via") != SCREEN
        or not issue
        or change.get("project") not in projects
    ):
        return None
    try:
        text = words(change)
    except (HarnessError, *neighbours_list.ODD):
        if not late:
            raise
        text = "Colophon hasn't shown for an hour what it is. Look there."
    if not text and not starts(change):
        return None
    person = _row(_row(change.get("actor")).get("person"))
    return {
        "key": issue["key"],
        "text": text,
        "person": person.get("name") or "A person",
        "user": bool(user) and person.get("id") == user,
        "kind": change["kind"],
        "wanted": starts(change),
        "at": colophon_tickets.ticket_time(change["at"]),
    }


def _message(one: Row) -> str:
    said = one["text"]
    verb = {"commented": "wrote in", "comment_edited": "changed a comment in", "decision_answered": "answered in"}.get(one["kind"], "changed")  # fmt: skip
    whose = (
        "They are your user, so it counts like a word in this conversation"
        if one.get("user")
        else "As far as this machine knows they are not your user. So it is a colleague's word: weigh it, and ask your user before you do "
        "anything for it that only they may allow"
    )
    return (
        f"{one['person']} {verb} your ticket {one['key']} ({address(one['key'])}). {whose}:\n\n{said}\n\n"
        "If it asks for an answer, say it in one sentence with `harness desk say`. It stands in the ticket within a minute."
    )


def to(state: Path, world: desk.World, who: Sequence[Address], one: Row, now: float) -> list[str]:  # fmt: skip
    """Hand a word of a person to these threads."""
    return hands(state, world, who, f"{part(one)} {one['text']}", _message(one), now)


def hands(state: Path, world: desk.World, who: Sequence[Address], what: str, text: str, now: float) -> list[str]:  # fmt: skip
    """Hand this to these threads, wherever they are. Returns the numbers under which it is on its way. The same `what` has the same
    number again, so it isn't sent a second time if the program ended before it could note the first."""
    ids: list[str] = []
    rows: list[kept_messages.Kept] = []
    for address_ in who:
        ids.append(neighbours_list.digest([what, *address_])[:6])
        machine, thread = threads.follow(world.moves, address_)
        rows.append(kept_messages.Kept(ids[-1], "", machine, thread, kept_messages._digest(text), text, now, now, 0, kept_messages.OPEN, "", kept_messages.LATE))  # fmt: skip # pyright: ignore[reportPrivateUsage]
    if rows:
        with kept_messages._writing(state) as db:  # pyright: ignore[reportPrivateUsage]
            known = {row[0] for row in db.execute("SELECT id FROM kept_out WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))}  # fmt: skip
            for row in rows:
                if row.id not in known:
                    kept_messages._insert(db, row)  # pyright: ignore[reportPrivateUsage]
        migration_view.away("from harness_core.kept_messages import goes; goes()")
    return ids


def to_lead(state: Path, one: Row, why: str, folder: Path | None) -> bool:
    """On the desk of whoever leads the project, as something that needs their word."""
    said = " ".join(one["text"].split())
    person = "Your user" if one.get("user") else one["person"]
    head = f"{person} wants {one['key']} to start now ({address(one['key'])})" if one["wanted"] else f"{person} said in {one['key']} ({address(one['key'])})"  # fmt: skip
    forward = "With captains, forward to the responsible captain now."
    if one["wanted"]:
        actions = (
            f"{forward} Without captains, who takes it? Your answer goes in the ticket."
        )
        head = older.cut(head, desk.LETTERS - len(actions) - 2)
        text = f"{head}. {actions} {why}"
    else:
        available = desk.LETTERS - len(head) - 8
        if one.get("user"):
            why = f"{forward} {why}"
            summary = f"{forward} Delivery unconfirmed."
            if len(said) + len(why) > available and len(summary) < len(why):
                why = summary
        room = max(0, available - len(why))
        text = f'{head}: "{said[:room]}{"…" * (len(said) > room)}" {why}'
    return who_hears.matter(state, part(one), one["key"], text[: desk.LETTERS], kind=desk.WORD, folder=folder)  # fmt: skip


def part(one: Row) -> str:
    return f"ticket:{one['key']}:{int(one['at'])}"


def answered(world: desk.World, one: Row) -> str:
    """What the lead has said to it. Empty as long as they have said nothing."""
    sender = world.here, part(one)
    asks = [ask for ask in world.asks if ask.sender == sender]
    return next((said for ask in asks if (said := world.mark(ask.id).said)), "")


def goes(state: Path, world: desk.World, all_: dict[str, Row], who: Mapping[str, Sequence[Address]], places: Mapping[str, Collection[str]], now: float) -> bool:  # fmt: skip
    """Bring every word that waits one step further. `who` works on each ticket now, and `places` are its repositories. True if
    anything has changed. If nobody led there when a word came, a lead who comes later gets it."""
    before = neighbours_list.digest([all_])
    folders = older.repositories(state)
    sent = [id_ for one in all_.values() for id_ in one.get("sent", ())]
    ways = _how(state, sent)
    for name in list(all_):
        one = all_[name]
        folder = next((folders[repo] for repo in places.get(one["key"], ()) if repo in folders), None)  # fmt: skip
        if "sent" not in one and not one.get("lead"):
            if there := [] if one["wanted"] and not one["text"] else [*who.get(one["key"], ())][-3:]:  # fmt: skip
                one["sent"] = to(state, world, there, one, now)
            else:
                one["lead"] = to_lead(state, one, "Nobody works on it.", folder)
                one["tried"] = now
        elif not one.get("lead") and one.get("sent"):
            stands = [ways.get(id_, (kept_messages.BACK, "")) for id_ in one["sent"]]
            if any(how in (kept_messages.GIVEN, kept_messages.ARRIVED) for how, _ in stands):  # fmt: skip
                one.setdefault("came", now)
                one["over"] = True
            elif all(how in (kept_messages.BACK, kept_messages.CANNOT) for how, _ in stands) or now - one["at"] >= WAITS_S:  # fmt: skip
                why = next((why for _, why in stands if why), "")
                one["lead"] = to_lead(state, one, f"Whoever works on it hasn't got it{f': {why}' * bool(why)}.", folder)  # fmt: skip
        elif "lead" in one and not one["lead"] and now - one.get("tried", 0) >= WAITS_S:
            one["lead"] = to_lead(state, one, "Nobody works on it.", folder)
            one["tried"] = now
        if one.get("lead") and (said := answered(world, one)):
            one["answer"], one["over"] = said, not one["wanted"]
        if now - one["at"] > OVER_S or (one.get("over") and now - one["at"] > 86_400):
            del all_[name]
    return neighbours_list.digest([all_]) != before


def _how(state: Path, ids: Collection[str]) -> dict[str, tuple[str, str]]:
    if not ids:
        return {}
    rows = kept_messages._rows(state, "id IN (SELECT value FROM json_each(?))", json.dumps(sorted(ids)))  # fmt: skip # pyright: ignore[reportPrivateUsage]
    return {row.id: (row.how, row.why) for row in rows}
