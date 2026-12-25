"""The rules of the vault: what may be kept, for whom it is, and what becomes of an entry when somebody gives, sorts or takes it.

Every function here is one question or one change, asked of the server (`vault_ask`). A change begins with a look and is
written only if nobody else was faster. If somebody was, `changed` begins anew. So each function can run several times.

What an entry is stands in `about`, beside its value and with it in the same version:

``kind``, ``what`` for, ``projects``; ``fields``, each with whether it is hidden; ``pages`` where the password may be typed, the
first as a whole address; ``shut``, the addresses that somebody has taken away; ``trusts``; ``id``, which value it is; ``refused``,
if it had been refused before it was written here; ``mark``, the same for the same hidden value; ``at``, ``by`` and ``chat``, when, by whom and whether in a conversation it was given; and
``was``, the names that it had before.
"""

import ipaddress
import json
import re
import secrets
import time
import unicodedata
from collections.abc import Callable, Collection, Iterator, Mapping
from difflib import get_close_matches
from typing import Any, Final, NamedTuple, cast
from urllib.parse import urlsplit

from harness_core import vault_rules
from harness_core.errors import HarnessError
from harness_core.vault_ask import BROKEN, SAID, Clash, Held, Server
from harness_core.vault_rules import FIELD, KINDS, PERSON, Row, Who, no

SHORT: Final = 4
"""So many signs a hidden value has at least. A shorter one is a part of ordinary words, and nobody could take it out of
what a command prints without spoiling the rest."""
NAME: Final = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,58}[a-z0-9])?")
SIGN_IN: Final = "sign-in"
"""So begins a use that leaves a session on its machine."""
_LOOK: Final = f"{SAID}look"
_TRIES: Final = 6
_WAS: Final = 8


def changed[T](v: Server, do: Callable[[], T]) -> T:
    for _ in range(_TRIES):
        try:
            return do()
        except Clash:
            continue
    raise no("busy")


# ---- Which entry, and for whom ---------------------------------------------------------------------------------------


def _named(name: str) -> str:
    if not NAME.fullmatch(name):
        raise no("name")
    return name


def _mine(held: Held, me: Who) -> bool:
    bound, for_ = KINDS[held.about["kind"]].bound, held.about["projects"]
    return not bound or any(vault_rules.fits(one, me.project) for one in for_)


def _looked(v: Server, me: Who, held: Held, *, change: bool = False) -> Held:
    """This entry, if this project may have it. A person at a terminal may change it, wherever they stand."""
    if not held.about:
        if held.version:
            raise no("by_hand")
        raise no("unknown", **_near(v, me, held.name))
    if not (change and me.agent == PERSON) and not _mine(held, me):
        raise no("other_project", project=vault_rules.called(me.project))
    return held


def _near(v: Server, me: Who, name: str) -> dict[str, str]:
    mine = [one for one in v.all() if one.about and _mine(one, me)]
    # Whoever knows it by a name that it had before is led to the one that it has now.
    near = [one.name for one in mine if name in one.about["was"]]
    names = [one.name for one in mine]
    near += get_close_matches(name, names, 1, 0.6)
    near += [one for one in names if name in one or one in name]
    return {"near": one for one in near[:1]}


# ---- What may be kept ------------------------------------------------------------------------------------------------


class Whole(NamedTuple):
    """What may be kept, looked at once."""

    values: dict[str, str]
    shown: set[str]
    what: str
    page: str

    @property
    def fields(self) -> dict[str, bool]:
        return {one: one not in self.shown for one in sorted(self.values)}

    @property
    def says(self) -> dict[str, str]:
        """What may be read beside something hidden, such as the user."""
        some = len(self.shown) < len(self.values)
        return {one: self.values[one] for one in self.shown if some}


def checked_page(page: str) -> str:
    """An address where a password may be typed: encrypted, or on this machine. Its host comes out as a browser names it,
    so that a person who reads it sees which one it is: foreign letters can look like others."""
    if not page:
        return ""
    try:
        at = urlsplit(page)
        host, port = _host(at.hostname or ""), at.port
    except ValueError:
        raise no("page") from None
    near = host in ("localhost", "127.0.0.1", "[::1]")
    good = at.scheme == "https" or (at.scheme == "http" and near)
    good = good and at.username is None and port != 0
    if not good or not page.isprintable() or " " in page:
        raise no("page")
    usual = port in (None, 443 if at.scheme == "https" else 80)
    rest = page.split("//", 1)[1][len(at.netloc) :]
    return f"{at.scheme}://{host}" + (f":{port}" if not usual else "") + rest


def _host(name: str) -> str:
    if ":" in name and "%" not in name:
        return f"[{ipaddress.IPv6Address(name)}]"
    labels = unicodedata.normalize("NFKC", name.lower()).split(".")
    plain = [
        one if one.isascii() else "xn--" + one.encode("punycode").decode()
        for one in labels
    ]
    if not all(_LABEL.fullmatch(one) for one in plain):
        raise ValueError
    return ".".join(plain)


_LABEL: Final = re.compile(r"[a-z0-9-]{1,63}")


def origin(page: str) -> str:
    """Scheme, host and port of an address that was checked. A password may be typed at all of it, or at nothing of it."""
    at = urlsplit(page)
    return f"{at.scheme}://{at.netloc}"


def _hidden(values: Mapping[str, str], shown: Collection[str]) -> list[str]:
    return [value for one, value in values.items() if one not in shown]


def _whole(said: Mapping[str, Any]) -> Whole:
    kind = str(said["kind"])
    values, shown = cast(dict[str, str], said["fields"]), {*said["shown"]}
    if kind not in KINDS:
        raise no("kind")
    if not KINDS[kind].ready:
        raise no("not_ready", kind=kind)
    if not values or not all(FIELD.fullmatch(one) for one in values):
        raise no("field")
    if not all(value.strip() for value in values.values()):
        raise no("empty")
    if len(json.dumps(values).encode()) > 65_536:
        raise no("too_large")
    if shown - values.keys():
        raise no("field")
    if KINDS[kind].hidden == (shown == values.keys()):
        # A fact with something hidden in it is no fact, and a key of which all may be read is no key.
        raise no("hidden" if KINDS[kind].hidden else "fact_hidden")
    if any(len(value.strip()) < SHORT for value in _hidden(values, shown)):
        raise no("short", least=SHORT)
    what = " ".join(str(said["what"]).split())
    page = checked_page(str(said["page"] or ""))
    if not what or not what.isprintable() or len(what) > 200:
        raise no("what")
    if any(value in what or value in page for value in _hidden(values, shown)):
        raise no("value_in_words")
    return Whole(values, shown, what, page)


def _elsewhere(before: str, now: str) -> bool:
    """Whether a session that was signed in at the page of before is one that nobody would allow now."""
    return bool(before) and origin(before) != origin(now)


def _page(held: Held) -> str:
    return held.about["pages"][0] if held.about["pages"] else ""


def refused(v: Server, name: str, id_: str) -> bool:
    return v.say(name, {f"{BROKEN}{id_}": str(int(time.time()))})


def _older(v: Server, held: Held) -> Iterator[Held]:
    """The values that it had before this one, each once, the newest first."""
    seen = {held.about["id"]}
    for n in range(held.version - 1, 0, -1):
        # harness: allow-loop-io mostly there is none, and the server keeps twenty
        one = v.get(held.name, why=_LOOK, version=n)
        if not one.version:
            return
        if one.about and one.about["id"] not in seen:
            seen.add(one.about["id"])
            yield one


def _leave(v: Server, held: Held, dropped: Collection[str]) -> None:
    """Take away the name of before, unless somebody has given something new under it in this very moment."""
    if v.look(held.name).version != held.version:
        raise Clash
    if dropped:
        v.note_out([], [*dropped])
    v.gone(held.name)


def _given(
    v: Server, me: Who, said: Row, old: Held, before: Held | None = None, *, other: bool = False
) -> Row:  # fmt: skip
    """The new value under the name of ``old``, which is what lies there now, if anything does. ``before`` is the entry that it
    was until now: whoever sorts it has given nothing new, so it stays the same value, also one that a site has refused. With
    ``other`` it is for another account than it was, so it is a new one, and no session of before counts for it. Says in
    ``closes`` whether it is something else than it was, for others, for another account or for another site."""
    one = _whole(said)
    projects = sorted({*said["projects"]} or {me.project})
    closes, of = False, old if old.about else before
    if old.about:
        closes = other or _elsewhere(_page(old), one.page)
        closes |= (old.about["kind"], old.about["projects"]) != (said["kind"], projects)
    # What a person has allowed for this name stays with a new password.
    first, before_ = origin(one.page), cast(list[str], of.about["pages"]) if of else []
    more = [it for it in before_[1:] if it != first] if one.page else []
    pages = [one.page, *more] if one.page else []
    now: Row = {"at": int(time.time()), "by": [*me[:3]]}
    if before:
        now = {key: before.about[key] for key in now}
    was = list[str]()
    for held in (before, old):
        if held and held.about:
            was += [*held.about["was"], held.name]
    about: Row = {
        **{"kind": said["kind"], "what": one.what, "projects": projects},
        **{"fields": one.fields, "pages": pages, "trusts": bool(of and of.about["trusts"])},
        "shut": [it for it in cast(list[str], of.about["shut"] if of else []) if it not in map(origin, pages)],
        "id": (said.get("id") or secrets.token_hex(12)) if before is None or other else before.about["id"],
        # A value that a site has refused stays refused until somebody gives another one.
        "refused": bool(before and before.broken),
        **{"mark": v.mark(one.values, one.shown), **now, "chat": bool(said["chat"])},
        "was": [*dict.fromkeys(it for it in was if it != old.name)][-_WAS:],
    }  # fmt: skip
    v.put(old._replace(values=one.values, about=about))
    return {"name": old.name, "new": not old.about, "closes": closes}


def _again(v: Server, held: Held, **change: Any) -> Held:
    """The same value once more, with something else said of it."""
    new = held._replace(about=held.about | change)
    v.put(new)
    return new


# ---- Given by name ---------------------------------------------------------------------------------------------------


def give(v: Server, me: Who, said: Row) -> Row:
    old = v.get(_named(said["name"]), why=_LOOK)
    if old.about:
        if me.agent != PERSON and not _mine(old, me):
            raise no("name_taken")
        said = _renewed(old, me, said)
    elif old.values:
        raise no("by_hand")
    else:
        meant = [vault_rules.meant(one, [me.project]) for one in said["projects"]]
        mine = all(vault_rules.inside(one, [me.project]) for one in meant)
        if me.agent != PERSON and not mine:
            # A name alone would open it to every project that is called so.
            raise no("loosened")
        said = said | {"projects": meant}
    return _given(v, me, said, old)


def _opens(me: Who, before: Row, kind: str, projects: Collection[str]) -> bool:
    """Whether an agent would open to others what was given for its own projects alone. What has no kind yet has only just come
    from a card, and belongs to whatever name it is sorted under."""
    if (
        me.agent == PERSON
        or before["kind"] == "unsorted"
        or not KINDS[before["kind"]].bound
    ):
        return False  # fmt: skip
    mine = vault_rules.grown(before["projects"], me.project)
    return not (KINDS[kind].bound and all(vault_rules.inside(one, mine) for one in projects))  # fmt: skip


def _renewed(old: Held, me: Who, said: Row) -> Row:
    """What is given under a name that is there already: whatever it does not name stays as it was. Mostly somebody gives
    a new password, and says nothing of the user, the page and the projects."""
    said, before = dict(said), cast(dict[str, bool], old.about["fields"])
    missing = before.keys() - said["fields"].keys()
    if hidden := [one for one in sorted(missing) if before[one]]:
        raise no("missing", field=hidden[0])
    said["fields"] = said["fields"] | {one: old.values[one] for one in missing}
    said["shown"] = [*said["shown"], *missing]
    return _unsaid(old, me, said)


def _unsaid(old: Held, me: Who, said: Row) -> Row:
    """What an entry is, where nobody says it anew. And whether this one may say it."""
    about = old.about
    said, projects = dict(said), vault_rules.grown(about["projects"], me.project)
    for one in ("kind", "what"):
        said[one] = said[one] or about[one]
    page = _page(old) if said["page"] is None else checked_page(str(said["page"]))
    said["page"] = page
    # A person writes only the name of a project. That means the one that is there, and not every other of this name.
    here = [*projects, me.project]
    said["projects"] = [
        vault_rules.meant(one, here) for one in said["projects"]
    ] or projects
    if me.agent != PERSON:
        wider = not all(vault_rules.inside(one, projects) for one in said["projects"])
        other = said["kind"] != about["kind"] and about["kind"] != "unsorted"
        if other or (KINDS[about["kind"]].bound and wider):
            raise no("loosened")
        if _elsewhere(_page(old), page):
            raise no("only_a_person")
    return said


# ---- Given without a name --------------------------------------------------------------------------------------------


def _slug(label: str) -> str:
    plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return words[:50].strip("-") or "given"


def free(taken: Collection[str], name: str) -> str:
    """This name, or with a number behind it if somebody else has it."""
    free, count = name, 2
    while free in taken:
        free, count = _with(name, f"-{count}"), count + 1
    return free


def _with(name: str, tail: str) -> str:
    return name[: 60 - len(tail)].rstrip("-.") + tail


def _nth(found: str, name: str) -> bool:
    """Whether one is called this, or is the second or a later one under this name (`_free`)."""
    tail = re.search(r"-\d+\Z", found)
    return found == name or (tail is not None and found == _with(name, tail[0]))


def _says(v: Server, held: Held) -> dict[str, str]:
    """What may be read of an entry, such as the user."""
    if all(held.about["fields"].values()):
        return {}
    now = v.get(held.name, why=_LOOK)
    return {one: now.values[one] for one, hidden in now.about.get("fields", {}).items() if not hidden}  # fmt: skip


def _alike(v: Server, held: Held, name: str, one: Whole) -> bool:
    """Of something without a name of its own and an entry with the same hidden value: whether they are one. Many people have
    one password for several services, so the same page has to say it, or the same label, or that it is a key that nobody
    makes up twice. Whoever sorted it has named it anew, and the card has not."""
    page = _page(held)
    if page and one.page and page != one.page:
        return False
    if one.says:
        there = _says(v, held)
        # What is the user here can be the mail address there. But what has the same name in both has to say the same.
        named = one.says.items() <= (one.says | there).items()
        if not named or not {*one.says.values()} <= {*there.values()}:
            return False
    if page and one.page:
        return True
    if any(_nth(was, name) for was in (held.name, *held.about["was"])):
        return True
    hidden = _hidden(one.values, one.shown) or one.values.values()
    return not one.says and all(_KEY.fullmatch(value) for value in hidden)


_KEY: Final = re.compile(
    r"(?=.*[0-9])(?=.*[A-Za-z])[\w+/=.~-]{20,}|-----BEGIN .*", re.DOTALL
)


def _same_account(
    v: Server, all_: Collection[Held], me: Who, name: str, one: Whole
) -> Held | None:
    """The entry for which this is a new value. Nobody has said so, so it has to be sure: a wrong guess would put one
    account in the place of another."""
    for held in all_:
        page = _page(held)
        if not ((page and page == one.page) or held.name == name):
            continue
        if held.about["fields"] != one.fields or not _mine(held, me):
            continue
        if page and one.page and page != one.page:
            continue
        here = one.shown and page and one.page
        if (here or held.broken) and one.says == _says(v, held):
            return held
    return None


def loose(said: Row) -> tuple[Row, Whole]:
    """Something without a name and a kind, as it can be kept."""
    values, shown = cast(dict[str, str], said["fields"]), {*said["shown"]}
    said = said | {"kind": "unsorted" if _hidden(values, shown) else "fact"}
    try:
        said["page"] = checked_page(str(said["page"]))
    except HarnessError:
        # Whoever opened the card wrote something else there. The value is worth more than that.
        said["page"] = ""
    return said, _whole(said)


def take(v: Server, me: Who, said: Row, *, trusts: bool) -> Row:
    """What a person gave without a name for it. The same thing twice is one entry. ``trusts``: on the same card they said
    that the site may remember the browser."""
    said, one = loose(said)
    base, same, all_ = (
        _slug(str(said["label"])),
        v.mark(one.values, one.shown),
        v.all(),
    )
    ours = [held for held in all_ if held.about]
    allows: Row = {"trusts": True} if trusts else {}
    for held in ours:
        if held.about["mark"] != same or not _mine(held, me) or not _alike(v, held, base, one):  # fmt: skip
            continue
        change = allows if not held.about["trusts"] else {}
        if one.page and not held.about["pages"]:
            change = change | {"pages": [one.page]}
        if change:
            _again(v, v.get(held.name, why=_LOOK), **change)
        return {"name": held.name, "state": "broken" if held.broken else "known"}
    # What stands in a message has no label of its own. So the one before that did not work can be of another service.
    named = base if said.get("named", True) else ""
    if old := _same_account(v, ours, me, named, one):
        old = v.get(old.name, why=_LOOK)
        kept: Row = {"kind": "", "what": "", "projects": [], "page": one.page or None}
        _given(v, me, _renewed(old, me, said | kept), old)
        name, state = old.name, "renewed"
    else:
        name, state = free({held.name for held in all_}, base), "new"
        _given(v, me, said | {"projects": []}, Held(name, 0, {}, {}, {}))
    if trusts:
        _again(v, v.get(name, why=_LOOK), **allows)
    return {"name": name, "state": state}


def sort(v: Server, me: Who, said: Row) -> Row:
    """Its name, its kind and what it is for, from somebody who knows. Under a name that is there it is the new value."""
    name, to = _named(said["name"]), _named(said["to"])
    texts = cast(dict[str, str], said["fields"])
    row = _looked(v, me, v.get(name, why=_LOOK), change=True)
    old = row if to == name else v.get(to, why=_LOOK)
    if old.values and not old.about:
        raise no("by_hand")
    if old.about and to != name and old.about["id"] == row.about["id"]:
        # The same command was cut off before it had taken away the older name.
        if row.broken and not old.broken:
            refused(v, to, row.about["id"])
        _leave(v, row, ())
        return {"name": to, "new": False, "closes": True}
    fields = cast(dict[str, bool], row.about["fields"])
    hidden = [one for one, is_hidden in fields.items() if is_hidden]
    called = str(said["field"])
    if called and len(hidden) != 1:
        raise no("which_field")
    open_ = fields.keys() - {*hidden}
    hidden = [called] if called else hidden
    # A hidden value never comes under a name that may be read, and no text takes the place of a hidden value.
    if {*hidden} & (open_ | texts.keys()):
        raise no("field_taken", field=min({*hidden} & (open_ | texts.keys())))
    values = {called if called and fields[one] else one: value for one, value in row.values.items()}  # fmt: skip
    other = any(values.get(one, text) != text for one, text in texts.items())
    new = {
        **{"kind": said["kind"], "what": said["what"], "projects": said["projects"]},
        **{"fields": values | texts, "shown": [*open_ | texts.keys()]},
        **{"page": said["page"], "chat": row.about["chat"]},
    }
    if old.about and to != name:
        if me.agent != PERSON and not _mine(old, me):
            raise no("name_taken")
        if said["page"] is None:
            new["page"] = _page(old) or _page(row)
        new = _renewed(old, me, new)
        if _opens(me, row.about, new["kind"], new["projects"]):
            raise no("loosened")
        _same_site(me, row, old, new["page"])
    else:
        new = _unsaid(row, me, new)
    done = _given(v, me, new, old, row, other=other)
    if to != name:
        _leave(v, row, [one.about["id"] for one in _older(v, row)])
        done["closes"] = True
    return done


# ---- Where it may be typed -------------------------------------------------------------------------------------------


def _same_site(me: Who, row: Held, old: Held, page: str) -> None:
    """The value of ``row`` goes under the name of ``old``, for ``page``. Else an agent could lead a password to a site for
    which nobody gave it, by putting it under another name for which a person has allowed more. Only what has just come from
    a card and has no kind yet can go where more is allowed, because it is mostly the new password of that very name."""
    if me.agent == PERSON:
        return
    to = {*map(origin, old.about["pages"])} or {origin(page)} - {origin("")}
    here = {*map(origin, row.about["pages"])}
    if row.about["kind"] == "unsorted":
        wider = bool(here) and origin(_page(row)) not in to
    else:
        wider = (bool(here) and not to <= here) or old.about["trusts"] > row.about["trusts"]  # fmt: skip
    if wider:
        raise no("only_a_person")


def site(v: Server, me: Who, said: Row) -> Row:
    """One more address where its password may be typed, or one less, and whether the site may remember the browser. Only a
    person opens it to more: at a terminal, or on a card, which is ``person``. Without a change it says how it stands."""
    add, remove = (checked_page(str(said[one])) for one in ("add", "remove"))
    trusts, person = said["trusts"], me.agent == PERSON or bool(said["person"])
    name = _named(said["name"])
    if not (add or remove or trusts is not None):
        held = _looked(v, me, v.look(name), change=True)
        return {"pages": held.about["pages"], "trusts": held.about["trusts"], "id": held.about["id"]}  # fmt: skip
    held = _looked(v, me, v.get(name, why=_LOOK), change=True)
    about = held.about
    pages, trusted, shut = [*about["pages"]], bool(about["trusts"]), {*about["shut"]}
    if add and origin(add) not in map(origin, pages):
        if pages and not person:
            raise no("only_a_person")
        if any(held.values[one] in add for one, hidden in about["fields"].items() if hidden):  # fmt: skip
            raise no("value_in_words")
        pages.append(origin(add) if pages else add)
        shut.discard(origin(add))
    if remove:
        gone = [one for one in pages if origin(one) == origin(remove)]
        if not gone:
            raise no("page_not_there")
        if len(pages) == 1:
            # Without any, the next agent could name whichever it likes.
            raise no("only_page")
        pages.remove(gone[0])
        shut.add(origin(remove))
    if trusts and not trusted and not person:
        raise no("only_a_person")
    trusted = trusted if trusts is None else bool(trusts)
    if (pages, trusted) != (about["pages"], about["trusts"]):
        _again(v, held, pages=pages, trusts=trusted, shut=sorted(shut))
    return {"pages": pages, "trusts": trusted, "id": about["id"]}


# ---- Used ------------------------------------------------------------------------------------------------------------


def use(v: Server, me: Who, name: str, what: str) -> Held:
    """With its values. First only what it is, because every reading of a value stands in the server's log as a use."""
    _usable(_looked(v, me, v.look(_named(name))))
    held = v.get(name, why=" ".join(what.split())[:200])
    _usable(_looked(v, me, held))
    grown = vault_rules.grown(held.about["projects"], me.project)
    if grown != held.about["projects"]:
        try:
            _again(v, held, projects=grown)
        except Clash:
            # The next one who uses it says it.
            pass
    return held


def _usable(held: Held) -> None:
    if not KINDS[held.about["kind"]].ready:
        raise no("not_ready", kind=held.about["kind"])
    if held.broken:
        raise no("broken")
    if any(len(value.strip()) < SHORT for value in _hidden(held.values, [one for one, hidden in held.about["fields"].items() if not hidden])):  # fmt: skip
        # Typed in the server's own page. Nobody could take it out of what a command prints.
        raise no("short", least=SHORT)


def facts(v: Server, me: Who, name: str) -> dict[str, str]:
    """What may be read of an entry, also of one that has a password too."""
    held = _looked(v, me, v.get(_named(name), why=f"{SAID}read"))
    if all(held.about["fields"].values()):
        raise no("nothing_to_read")
    return {one: held.values[one] for one, hidden in held.about["fields"].items() if not hidden}  # fmt: skip


def worked(v: Server, name: str, id_: str, ok: bool, at: int = 0) -> bool:
    """Of the value that was used, wherever it lies now. Somebody may have given another one meanwhile, or sorted it. And only a
    new one repairs it: a yes that comes after a no is from a use that began before. ``at`` is when it was used, because a use
    from before there was a server has a number of its own, and none of the value. Says whether that value is the present one."""
    all_ = [one for one in v.all() if one.about]
    # Two only if somebody was cut off while they sorted it.
    those = [one for one in all_ if one.about["id"] == id_]
    if not those:
        named = [one for one in all_ if one.name == name]
        those = (named or [one for one in all_ if name in one.about["was"]])[:1]
        if (
            those
            and len(id_) != len(those[0].about["id"])
            and those[0].about["at"] <= at
        ):
            id_ = those[0].about["id"]
        elif not those or all(one.about["id"] != id_ for one in _older(v, those[0])):
            raise no("not_noted")
    now = {"worked": f"{id_} {int(time.time())}"}
    for held in those:
        # harness: allow-loop-io it is one
        if not (v.say(held.name, now) if ok else refused(v, held.name, id_)):
            raise no("unknown")
    return those[0].about["id"] == id_


def take_out(v: Server, me: Who, name: str) -> None:
    held = v.look(_named(name))
    if not held.about and held.version:
        # Somebody has put it in or deleted it in the server's own page.
        if me.agent != PERSON:
            raise no("by_hand")
    else:
        _looked(v, me, held, change=True)
    ids = [held.about["id"], *(one.about["id"] for one in _older(v, held))] if held.about else []  # fmt: skip
    v.note_out([name, *held.about.get("was", [])], ids)
    v.gone(name)


def back(v: Server, me: Who, name: str) -> Row:
    """The value that was the present one before this is it again. Twice is as before. What the entry is, for whom, and what a
    person has allowed or taken back since then stays as it is now."""
    held = _looked(v, me, v.get(_named(name), why=_LOOK), change=True)
    about, older = held.about, next(_older(v, held), None)
    if older is None:
        raise no("no_older")
    if _opens(me, older.about, about["kind"], about["projects"]):
        raise no("loosened")
    shut = {*about["shut"]}
    pages = [one for one in older.about["pages"] if origin(one) not in shut] or about["pages"]  # fmt: skip
    closes = {*map(origin, pages)} != {*map(origin, about["pages"])}
    new = older.about | {
        **{one: about[one] for one in ("kind", "what", "projects", "shut", "was")},
        **{"pages": pages, "trusts": about["trusts"] and not closes},
    }  # fmt: skip
    v.put(held._replace(values=older.values, about=new))
    return {"closes": closes}


# ---- Looked at -------------------------------------------------------------------------------------------------------


def _uses(v: Server) -> list[Row]:
    """Every reading of a value, the newest first, out of the server's own log. It brings the last minutes a little later. One
    that begins with `SAID` was only looked at to change something, and is no use."""
    return cast(list[Row], v.log("uses").get("uses") or [])


def entries(v: Server, me: Who) -> tuple[list[Row], int, list[str]]:
    """What this project may have, how many more there are, and the names of those that nobody can read. A person at a terminal
    sees all of it."""
    there, used = v.all(), dict[str, list[Row]]()
    all_ = [one for one in there if one.about]
    for one in _uses(v):
        if one["for"].startswith(SAID):
            continue
        used.setdefault(one["name"], []).append(one)
    rows: list[Row] = []
    for held in all_:
        if me.agent != PERSON and not _mine(held, me):
            continue
        about, uses = held.about, used.get(held.name, [])
        last: Row = uses[0] if uses else {}
        rows.append(
            {
                **{"name": held.name, "broken": held.broken, "worked_at": held.worked_at},
                **{one: about[one] for one in ("kind", "what", "fields", "pages", "trusts", "at", "chat")},
                "projects": [*map(vault_rules.called, about["projects"])],
                **dict(zip(("agent", "thread", "machine"), about["by"], strict=True)),
                **{"used_at": last.get("at", 0), "used_by": last.get("agent", ""), "used_on": last.get("machine", "")},
                **{"used_for": last.get("for", ""), "uses": len(uses)},
            }
        )  # fmt: skip
    return rows, len(all_) - len(rows), [one.name for one in there if not one.about]


def uses(v: Server, name: str, machine: str, most: int) -> tuple[list[Row], list[str]]:
    """The newest first. Of a machine each name once, also if it was only looked at there, for the day on which it is stolen. If
    it has read nothing, the names of those that have."""
    all_ = _uses(v)
    rows = [one for one in all_ if name in ("", one["name"]) and machine in ("", one["machine"])]  # fmt: skip
    if not machine:
        rows = [one for one in rows if not one["for"].startswith(SAID)]
    if machine:
        once: dict[str, Row] = {}
        for one in rows:
            seen = once.setdefault(one["name"], one | {"uses": 0})
            seen["uses"] += 1
        return [*once.values()], sorted({one["machine"] for one in all_}) if not once else []  # fmt: skip
    return rows[: max(1, most)], []
