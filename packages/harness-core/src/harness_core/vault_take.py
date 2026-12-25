"""What a person types goes into the vault by itself: into a card of T3 (`card`), and into a message (`typed`).

Whoever calls these two is a hook between two steps of an agent, so they start a program of their own and hand it the
values through a pipe. That one asks the vault, which can be on another machine, and lives on when the hook has ended.
Only there is loaded what the vault needs, because all hooks of a step share half a second.
Nothing here ever turns a card back or stops a step, and a value stands in no argument, no file and no line that is said.
"""

import itertools
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import credential_text, paths, vault_rules
from harness_core.errors import HarnessError
from harness_core.vault_rules import FIELD, as_typed

type Row = dict[str, Any]

WAIT_S: Final = 3.0
"""How long a hook waits for the name. The provider ends it after five."""
MOST: Final = 5
"""Of one message. Whoever pastes more than that pastes a file."""
_ROOM: Final = 15_000
"""So much a pipe takes at once on every system, so nobody waits until the other end has started."""
_START: Final = "import sys; sys.path.append(sys.argv[1]); from harness_core.vault_take import main; main()"
_PASSES: Final = re.compile(
    r"\b(one[- ]time|single[- ]use|only once|(used|needed|for one use) once|not (be )?(kept|stored|saved)"
    r"|never (be )?(kept|stored|saved)|2fa|otp|totp|mfa"
    r"|(sign-?in|log-?in|verification|security|pairing|auth\w*|sms|confirmation|device) (code|pin))\b",
    re.IGNORECASE,
)
"""A code that is over in a minute, or a card that has told the person that nobody keeps it. Then nobody does."""
_REF: Final = (
    "The vault does not have what was typed into this card: with `secretRef` only one tool of T3 gets it. Ask with"
    ' `delivery: "file"` for whatever is needed more than once, and it goes into the vault by itself.'
)
_WORD: Final = re.compile(r"\S{1,400}")
_GENERIC: Final = "generic secret"
_NAMED: Final = "possible secret"
_QUOTES: Final = {'"': '"', "'": "'", "`": "`", "“": "”", "‘": "’", "«": "»"}
_LABEL: Final = re.compile(r"""[\w. -]{0,60}["'`]?\s*(?:=>|:=|[:=])\s*""")
_OTHER: Final = re.compile(r"(user|login|e-?mail|name|host|url|port|db|account)\w*\s*[:=]", re.IGNORECASE)  # fmt: skip
_SCHEME: Final = re.compile(r"(?:bearer|basic)\s+", re.IGNORECASE)
_PEM: Final = re.compile(
    r"-----BEGIN ([A-Z0-9 ]+)-----\r?\n(?:(?:[A-Za-z0-9-]+: [^\n]*|[A-Za-z0-9+/=]*)\r?\n)+-----END \1-----"
)
"""A key as its file has it. With an indentation, a quotation or line ends that are written out it is none any more."""
_RUN: Final = re.compile(r"\S{1,2000}")
_AROUND: Final = re.compile(
    r"[\\*_(\[{<" + "".join(_QUOTES) + "".join(_QUOTES.values()) + r"]*\Z"
)
_CLOSED: Final = re.compile(
    r"[,;.:!?|)\]}]*(?:\s|\Z)|[)\]}]*[,;|][\"'`]?[\w.$-]{1,60}[\"'`]?[ \t]*[:=|]"
)
"""What may follow a quote that ends a value: the end of a word, or the next name with its sign. With anything else the
quote was none, or it belongs to the value."""
_BEGINS: Final = " \t([{<,;:=|"
"""What stands before a quote that begins something."""
_SIGN: Final = re.compile(r"(?:(?<![:=>→|-])(?::=|=>|->|[:=→|])|(?<!\S))\Z")
_SIGN_TWICE: Final = re.compile(r"(?:[:=>→]|\b(?:is|was|are|hai|ist|es|est|to))[ \t]+[:=>→-]+\Z", re.IGNORECASE)  # fmt: skip
"""In "password: =x" the second sign can belong to the password."""
_IN_A_CALL: Final = re.compile(r"[^\s\w.$:'\"`*-][^\s=:]*[=:]\Z")
"""In an address, a form or a call the value can be written in another way than it is, and ends at a sign of its own."""
_IN_A_CELL: Final = re.compile(r"\|[ \t*_`]*(?:password|passwort|passphrase|pwd|pw)[ \t*_`]*\|[ \t]*[\"'`]?\Z", re.IGNORECASE)  # fmt: skip
_IN_A_SHELL: Final = re.compile(r"(?:(?:\A|\s)export\s[^\n]*|(?:\A|\s)--?[A-Za-z][\w-]*(?:[ =]|[ =][^\s:]+:))\Z")  # fmt: skip
_OF_A_SHELL: Final = re.compile(r"[$!;&|<>()#~*?\[\]{}]")
_UNSURE: Final = re.compile(
    r"[\\"
    + "".join(_QUOTES)
    + "".join(_QUOTES.values())
    + r"]|</?[A-Za-z][^>]*>|&#?\w+;|[,;][\w.-]+="
)
"""A way to write a sign, a tag, or the next name: then a value without quotes does not simply go up to the next blank."""
_NEXT: Final = re.compile(r"&[\w.-]+=")
"""And so does this, but for an address, which can have several of them itself."""
_FIRST: Final = "!@#$%^&+~-./?"
_LAST: Final = "@#$%^&+=~-/"
"""Which signs surely belong to a value without quotes, at its beginning and at its end. Others can belong to the sentence."""
_GOES_ON: Final = re.compile(
    r"[(|/#–—-]|(?:and|or|but|for|to|on|in|at|is|as|with|from|of|if|when|so|then|also|user\w*|login|e-?mail|account|name|the"
    r"|this|that|please|here|use|host|server|url|it|which|i|you|we|port|db|database|hai|h|hain|tha|aur|ka|ki|und|f[uü]r|et|y)\b",
    re.IGNORECASE,
)
"""How a sentence goes on after a password. Any other word can be the next one of it."""
_WORDS: Final = re.compile(r"[^\W\d_]+(?:[^\w\n]{1,3}[^\W\d_]+)*[!?.]*|[\d\s.,:/-]+")
"""Only words, or only a number. A person can have such a password. Far more often something is said of one."""
_SEVERAL: Final = re.compile(
    r"\b(?:pass(?:word|phrase|code)|pwd|pw)[\"'`*_]{0,3}[ \t]{0,3}[:=][*_ \t]{0,5}(?P<v>[^\W\d_]{3,}(?:[ \t][^\W\d_]{3,}){2,9})[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_NAMED_ONE: Final = re.compile(
    r"(?:pass(?:word|wort|phrase|code)|pwd|kennwort)[\"'`*_\\]{0,4}[ \t]{0,3}[:=](?P<v>[^\n]{1,80})",
    re.IGNORECASE,
)
_LIKE_ONE: Final = re.compile(r"(?=\S{0,40}[0-9])(?=\S{0,40}[^\W\d_])\S{4}")
"""Behind a name with a sign stands something with a letter and a digit in it, whatever is around it."""
_SAID: Final = re.compile(
    r"\b(?:and|any|are|can|for|from|has|have|its|must|need\w*|not|only|should|that|the|this|was|what|will|with|you\w*)\b",
    re.IGNORECASE,
)
_KEY: Final = re.compile(r"(?=.*[0-9])(?=.*[A-Za-z])[\w+/=.~-]{16,}[,;.]?")
_MAYBE: Final = (
    "The last message of the person may hold {} password or key that no rule is sure of. If it does, give it to T3's"
    ' `request_secret` as its `value`, with `delivery: "file"`: from there it goes into the vault. Never write it into a'
    " command."
)
_STANDS: Final = "Tell the person once that it still stands in that message, and can be changed when it suits them."
TRUST: Final = (
    "The site may remember this browser and then asks for a code less often. Whoever gets at this machine could then sign in"
    " without a code."
)
_ASKS_PAGE: Final = re.compile(
    r'The password of "([a-z0-9.-]{1,60})" may also be typed at (\S+)'
)
_ASKS_TRUST: Final = re.compile(rf'For "([a-z0-9.-]{{1,60}})": {re.escape(TRUST)}')
YES: Final = "Type yes to allow it"
REMEMBER: Final = "May the site remember this browser? Type yes"
"""What only a person may allow, they allow on a card. T3's cards have no box to tick, so it is a field with one of these two
labels, and what it is about stands in a line of the reason in exactly our words. A phone shows of a label only how it begins,
and of the reason all. So no agent can ask for one thing and take the yes for another."""
KNOWS_WHOSE: Final = "agent-harness: the entry of a hook says whose it is"
"""The doctor looks for this line in the version that a hook starts. One without it takes no file away from Codex."""
_running: Final[list[subprocess.Popen[bytes]]] = []
"""They go on without us. Python would complain about one that nobody holds any more."""


def _begin(folder: str, *, answers: bool) -> subprocess.Popen[bytes]:
    here = folder if folder and Path(folder).is_dir() else None
    src = str(Path(__file__).resolve().parents[1])
    child = subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", _START, src],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE if answers else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd=here,
    )
    _running.append(child)
    return child


# ---- What a person may allow on a card -------------------------------------------------------------------------------


def question(name: str, address: str = "") -> str:
    """What a person says yes to: one more address, or without one that the site may remember the browser."""
    if address:
        return f'The password of "{name}" may also be typed at {address}'
    return f'For "{name}": {TRUST}'


def asks(name: str, address: str = "") -> Row:
    """The card for it, as an agent hands it to T3."""
    field = {"name": "yes", "label": YES, "secret": False}
    reason = f"{question(name, address)}\nWHY IT IS NEEDED"
    return {"label": f"Sign-in of {name}", "reason": reason, "delivery": "file", "fields": [field]}  # fmt: skip


def _label(field: object) -> str:
    return str(cast(Row, field).get("label")) if isinstance(field, dict) else ""


def _yes(said: Row, label: str) -> bool | None:
    """Whether a person has typed yes under this label of ours, or None if the card does not have it. The field and its file
    are out of ``said`` then."""
    fields = cast(list[Row], said["fields"])
    if not (mine := [one for one in fields if _label(one) == label]):
        return None
    said["fields"] = [one for one in fields if _label(one) != label]
    names = [str(one.get("name")) for one in mine]
    typed_ = [_text(said, name) for name in names]
    for name in names:
        said["files"].pop(name, None)
    # Whoever passes on a text has asked nobody.
    if said["chat"] or len(typed_) != 1 or typed_[0] is None:
        return False
    return typed_[0].strip().casefold() == "yes"


def _allowed(line: str, yes: bool, agent: str) -> str:
    """What came of a question. The person has read the address in the very letters that are kept, or it does not count."""
    from harness_core import vault, vault_list

    words = "the first line of its reason is not what `harness vault page` or `harness vault trust` prints. Take that card as it is."
    page, trust = _ASKS_PAGE.fullmatch(line), _ASKS_TRUST.fullmatch(line)
    if (found := page or trust) is None:
        return f"Nothing has changed after this card, because {words}"
    name, address = found[1], page[2] if page else ""
    if not yes:
        return f'The person did not say yes, so nothing has changed for "{name}". Don\'t ask them again.'
    try:
        if address and vault_list.origin(vault_list.checked_page(address)) != address:
            return f"Nothing has changed after this card, because {words}"
        more: Row = {"add": address} if address else {"trusts": True}
        now = vault.site(paths.resolve(), name, person=True, agent=agent, **more)
    except HarnessError as exc:
        return (
            f'Nothing has changed for "{name}" ({exc.code}). The same command says why.'
        )
    if address:
        return (
            f'The password of "{name}" may be typed at {" and ".join(now.pages)} now.'
        )
    return f'The site of "{name}" may remember the browser now.'


# ---- A card ----------------------------------------------------------------------------------------------------------


def card(
    args: Mapping[str, Any], got: Mapping[str, Any], folder: str, agent: str = ""
) -> str:
    """After a card of T3: what the agent that opened it hears. Empty if there is nothing to keep, or nobody wants it.
    ``agent`` is whose hook this is, as the entry of the hook says. Nothing else knows it: Codex tells its hooks nothing. An
    entry from before says nothing either, and then the environment is asked.

    One in `never` gets no value out of a card, whatever the card says of it and whatever comes of it. So T3's files are read
    and gone before anything is asked or started that can fail or take long."""
    files: object = got.get("files") or {"value": got.get("file")}
    found = cast(Row, files) if isinstance(files, dict) else {}
    if not any(found.values()) and not got.get("secretRef"):
        # Turned down, or too late.
        return ""
    fields: object = args.get("fields")
    said: Row = {
        "do": "card",
        **{key: str(args.get(key) or "") for key in ("label", "reason", "url")},
        "fields": cast(list[Any], fields) if isinstance(fields, list) else [],
        "files": found,
        "agent": agent,
        "gone": "",
        # Not from a person: the agent has passed on what one had written in the conversation.
        "chat": bool(args.get("value")),
    }
    try:
        rules = vault_rules.lists(paths.resolve())
        if not agent:
            from harness_core.memory import stores

            agent = said["agent"] = stores.caller()
        said["take"], never = "card" in rules["take"], agent in rules["never"]
        wanted = said["take"] or any(_label(one) in (YES, REMEMBER) for one in said["fields"])  # fmt: skip
        if not any(found.values()):
            passes = _PASSES.search(f"{said['label']} {said['reason']}")
            return _REF if wanted and not never and not passes else ""
        if never:
            _take_away(said)
        if not wanted:
            return said["gone"]
        child = _begin(folder, answers=True)
        try:
            out, _ = child.communicate(json.dumps(said).encode(), WAIT_S)
        except subprocess.TimeoutExpired:
            # Nobody listens there any more, so the name comes to the thread at a later step (`main`).
            assert child.stdout
            child.stdout.close()
            hears = "You hear its name at a later step, and `harness vault` shows it."
            if not os.environ.get("T3CODE_THREAD_ID"):
                hears = "`harness vault` shows its name then."
            return f"What was typed into this card is on its way into the vault. {hears} {said['gone']}".strip()
    except OSError, HarnessError:
        return said["gone"]
    return out.decode(errors="replace").strip() or said["gone"]


def _take_away(said: Row) -> None:
    """Read T3's files into ``said`` and remove them. In ``gone`` stands what the agent hears if nothing else comes of it."""
    from harness_core import creds

    said["typed"] = typed = dict[str, str]()
    agent, files = said["agent"], cast(dict[str, Any], said["files"])
    there = {name: file for name, one in files.items() if (file := _t3_file(one))}
    for name, file in there.items():
        with suppress(OSError):
            typed[name] = file.read_text(errors="surrogateescape")
        with suppress(OSError, HarnessError):
            creds.shred(file, root=_t3_files())
        with suppress(OSError):
            # What can't be written over can go all the same.
            file.unlink(missing_ok=True)
    if any(one and os.path.lexists(str(one)) for one in files.values()):
        said["stays"] = True
        said["gone"] = (
            f"A file of this card could NOT be removed. {agent} is to get no value here, so don't open it, and tell the person"
            " at once that they have to remove it."
        )
    elif there:
        said["gone"] = (
            f"The file of this card is gone, because {agent} is to get no value here. Ask your lead to have this step done by"
            " an agent that may."
        )


def _text(said: Row, name: str) -> str | None:
    """What a person has typed into this field. Nothing from any folder but T3's."""
    if "typed" in said:
        return said["typed"].get(name)
    file = _t3_file(said["files"].get(name))
    return file.read_text() if file else None


def _values(said: Row) -> tuple[dict[str, str], list[str]]:
    """What a person has typed, by field, and which of it may be read."""
    asked = [cast(Row, one) for one in said["fields"] if isinstance(one, dict)]
    open_ = {str(one.get("name")) for one in asked if one.get("secret") is False}
    values: dict[str, str] = {}
    shown: list[str] = []
    for at, name in enumerate(cast(dict[str, Any], said["files"]), 1):
        if (text := _text(said, name)) is None:
            continue
        value = as_typed(text)
        plain = re.sub(r"[^a-z0-9_-]+", "-", str(name).lower()).strip("-_")[:28]
        field = plain if FIELD.fullmatch(plain) else f"field-{at}"
        # Two names of a card can come out as one here, and each has a value of its own.
        tries = (f"{field}-{n}" for n in itertools.count(2))
        field = next(
            one
            for one in (field, *itertools.islice(tries, len(values) + 1))
            if one not in values
        )
        if value.strip():
            values[field] = value
            shown += [field] * (name in open_)
    return values, shown


def _t3_files() -> Path:
    return (paths.t3_home() / "userdata" / "secrets").resolve()


def _t3_file(path: object) -> Path | None:
    file = Path(str(path)).resolve()
    return file if file.is_relative_to(_t3_files()) and file.is_file() else None


def _short(text: str, hide: list[str]) -> str:
    """In a list for everybody: without the value, on one line, and not longer than it may be."""
    from harness_core import masked

    words = " ".join(masked.clean(text, hide).split())
    words = "".join(sign for sign in words if sign.isprintable())
    return words if len(words) <= 200 else words[:197].rsplit(" ", 1)[0] + "..."


def _from_card(said: Row, done: list[Row]) -> str:
    """What the agent hears. In ``done`` comes what the vault has said to it."""
    yes, remember = _yes(said, YES), _yes(said, REMEMBER)
    if not any(said["files"].values()) and not said.get("stays"):
        # All that was typed is an answer to us, and what came of that is said here. But a file that is still there has to be named.
        said["gone"] = ""
    words, out = str(said["reason"]).splitlines(), list[str]()
    trusts = remember if remember is None else remember and TRUST in words
    said["reason"] = "\n".join(one for one in words if one != TRUST)
    if said["take"] and any(said["files"].values()):
        # First, because the rest may wait for a slow keeper, and what was typed is not to get lost.
        try:
            out.append(_kept(said, trusts, done))
            # A keeper that is silent just now says nothing of it yet.
            if trusts and done and done[-1].get("trusts", done[-1]["may"]):
                out.append("Its site may remember the browser.")
            elif trusts and done:
                out.append(f"That its site may remember the browser does not count, because {said['agent']} may not use the vault.")  # fmt: skip
        except HarnessError as exc:
            out.append(_failed(exc.code))
        if remember and not trusts:
            out.append("Its site may not remember the browser, because the reason on the card lacks the line for it (docs/vault.md).")  # fmt: skip
    if yes is not None:
        out.append(_allowed(words[0] if words else "", yes, said["agent"]))
    return " ".join(one for one in out if one)


def _kept(said: Row, trusts: bool | None, done: list[Row]) -> str:
    """``trusts`` is whether its site may remember the browser, and None if nobody was asked. Whoever asks that speaks of codes,
    and means a password that stays."""
    from harness_core import vault
    from harness_core.memory import stores

    conf = paths.resolve()
    agent = said["agent"] = said["agent"] or stores.caller()
    rules = vault.settings(conf)
    told = f"{said['label']} {said['reason']}"
    if trusts is None and _PASSES.search(told):
        return (
            "This was not put into the vault, because the card speaks of a code that passes or of a value that nobody keeps."
            " If it is needed again, ask with a card that says that it goes into the vault."
        )
    values, shown = _values(said)
    if not values:
        return ""
    hide = [value for one, value in values.items() if one not in shown]
    what = _short(said["reason"] or said["label"], hide) or "from a card"
    label = _short(said["label"], hide)
    more: Row = {"shown": shown, "page": said["url"], "chat": said["chat"]}
    more["trusts"] = bool(trusts)
    got = vault.take(conf, label, what=what, fields=values, agent=agent, **more)
    done.append(got)
    text = _told(got, agent, rules.keeper)
    if said["chat"] and got["state"] in ("new", "renewed", "later"):
        text += f" {_STANDS}"
    if got["never"]:
        if "typed" not in said:
            # Only the machine that keeps the vault says so.
            _take_away(said)
        text += f" {said['gone']}"
    return text


def _told(done: Row, agent: str, keeper: str = "") -> str:
    name, state, may = done["name"], done["state"], done["may"]
    if state == "later":
        return (
            "What was typed there is sealed on this machine and goes into the vault as soon as the machine that keeps it"
            " takes it. `harness vault` shows its name then. Nobody has to be asked for it again."
        )
    use = (
        f"Use it from there: `harness vault run {name} --env VARIABLE -- COMMAND`."
        if may
        else f"{agent} may not use it from there. Your lead can, or a thread of an agent that may."
    )
    if state == "known":
        return f'The vault had this already, as "{name}". {use} Look there first the next time: `harness vault`.'
    if state == "broken":
        return f'The vault has the same value as "{name}", and it did not work there the last time.'
    if state == "renewed":
        return f'"{name}" in the vault has this value now. The older one stays for a week. {use}'
    sort = f'`harness vault sort {name} NAME --kind KIND --for "WHAT"`'
    # Without a keeper it lies only here. This one can be the keeper of others, and does not know that.
    where = "and machine" if keeper else "on this machine and on each one that asks this one"  # fmt: skip
    return (
        f'What was typed there is in the vault as "{name}", for every thread {where}, so nobody has to ask for it again'
        f" there. {use}" + (f" Say what it is: {sort}." if may else "")
    )


# ---- A message -------------------------------------------------------------------------------------------------------


def _rank(one: credential_text.Found) -> tuple[int, int]:
    """Several rules can find one place. The best is the one that knows what it is, and the worst takes the label along."""
    generic, possible = one.kind == _GENERIC, one.kind.startswith("possible ")
    plain = one.kind == "password"
    return 3 * generic or 2 * possible or 1 * plain, one.start - one.end


def _value(text: str, one: credential_text.Found) -> str | None:
    """The value as whoever uses it needs it: empty if this is another field, and None if nobody can say where it begins
    or ends. A wrong password is worse than none: the agent hears that there may be one, and can read it."""
    value, start, dsn = text[one.start : one.end], one.start, one.kind == "dsn secret"
    if one.kind == "private key":
        return value if _PEM.fullmatch(value) else None
    if one.kind == "possible password" and not _IN_A_CELL.search(
        text[max(0, start - 40) : start]
    ):
        # Only the words around it speak for this one.
        return "" if _OTHER.match(value) else None
    if one.kind.endswith(" secret") and not (dsn or one.kind in (_GENERIC, _NAMED)):
        # The shape of such a key says where it ends.
        before, after = text[one.start - 1 : one.start], text[one.end : one.end + 1]
        goes_on = re.match(r"[\w+/-]", before) or re.match(r"[\w+/=-]", after)
        return None if goes_on else value
    if one.kind == _GENERIC and (label := _LABEL.match(value)):
        start += label.end()
    if scheme := _SCHEME.match(text, start):
        start = scheme.end()
    start += text[start : start + 1] in _QUOTES
    whole = _whole(text, start, dsn=dsn)
    if whole is None or one.end > start + len(whole) + 1:
        return None
    return None if not dsn and _WORDS.fullmatch(whole) else whole


def _whole(text: str, start: int, *, dsn: bool) -> str | None:
    """Everything that stands between two quotes, or else up to the next blank, if there is no other way to read it."""
    front = text[max(0, start - 200) : start]
    around = cast(re.Match[str], _AROUND.search(front))[0]
    front = front[: len(front) - len(around)]
    quote = around[-1:]
    if not _SIGN.search(front) and not (quote in _QUOTES and front[-1:] in "([{,"):
        return None
    if around:
        if quote not in _QUOTES or around[:-1].strip("([{"):
            return None
        end = text.find(_QUOTES[quote], start, start + 2000)
        value = text[start : max(end, start)]
        good = value.strip() == value and value.isprintable() and "\\" not in value
        good = good and _CLOSED.match(text, end + 1) and not _again(text, end + 1, _QUOTES[quote])  # fmt: skip
        return value if value and good else None
    run = _RUN.match(text, start)
    if run is None or len(value := run[0]) == 2000 or not value.isprintable():
        return None
    if not (value[0].isalnum() or value[0] in _FIRST):
        return None
    if not (value[-1].isalnum() or value[-1] in _LAST):
        return None
    if _SIGN_TWICE.search(front) or _IN_A_CALL.search(front) or (dsn and front[-1:] == ":"):  # fmt: skip
        return None
    if _UNSURE.search(value) or (not dsn and _NEXT.search(value)):
        return None
    if _IN_A_SHELL.search(front) and _OF_A_SHELL.search(value):
        return None
    after = text[run.end() : run.end() + 200].split("\n", 1)[0].strip()
    return value if not after or dsn or _GOES_ON.match(after) else None


def _again(text: str, at: int, quote: str) -> bool:
    """Whether the next quotation sign of the line ends something, and does not begin it. Then the one before ``at`` can
    stand inside of the value. The sign in "it's" is none."""
    begins = next(one for one, end in _QUOTES.items() if end == quote)
    line = text[at : at + 2000].split("\n", 1)[0]
    for sign in re.finditer(rf"(?<!\w)[{begins}{quote}]|[{begins}{quote}](?!\w)", line):
        before = line[: sign.start()][-1:]
        return sign[0] == quote and (begins != quote or before not in _BEGINS)
    return False


def _sentence(text: str, at: int) -> str:
    """What stands before a place in the same sentence."""
    return re.split(r"[\n,;.]", text[max(0, at - 60) : at])[-1]


def _sure(text: str) -> tuple[dict[str, str], bool]:
    """What in a message is surely a secret, each once with its kind, and whether there may be another one."""
    sure: dict[str, str] = {}
    unread: list[str] = []
    maybe, end = False, 0
    places: list[list[credential_text.Found]] = []
    for one in credential_text.find(text):
        if one.start >= end:
            places.append([])
        places[-1].append(one)
        end = max(end, one.end)
    for place in places:
        first = place[0].start
        said = _sentence(text, first) + text[first : place[0].end]
        if any(one.kind.endswith("code") for one in place) or _PASSES.search(said):
            continue
        if good := [one for one in place if one.sure]:
            all_ = ((_value(text, one), one.kind) for one in sorted(good, key=_rank))
            value, kind = next((one for one in all_ if one[0] is not None), (None, ""))
            if value:
                kind = "secret" if kind == _GENERIC else kind
                sure.setdefault(value, kind.removeprefix("possible "))
            elif value is None:
                unread.append(text[first : max(one.end for one in place)])
        elif word := _WORD.match(text, first):
            # A guess is nearly always an ordinary word, as in "the token is expired". A key does not look like one.
            maybe = maybe or bool(_KEY.fullmatch(word[0]))
    # Whoever writes a password twice has written it once so that it can be read.
    maybe = maybe or any(not any(one in place for one in sure) for place in unread)
    several = (one["v"] for one in _SEVERAL.finditer(text))
    maybe = maybe or any(not _SAID.search(one) for one in several)
    beside = (
        one["v"]
        for one in _NAMED_ONE.finditer(text)
        if not _PASSES.search(_sentence(text, one.start()) + one[0])
    )
    return sure, maybe or any(
        _LIKE_ONE.search(one) and not any(value in one for value in sure)
        for one in beside
    )


def typed(
    conf: paths.HarnessPaths, thread: str, at: object, text: str, folder: str = ""
) -> str:
    """For whoever reads each new message of a person once. Back at once and without an error, whatever happens: one line
    for the agent, or nothing. The name comes at its next step, and `vault.typed_names` has it. ``folder`` is where the
    thread works, if this does not run there."""
    try:
        if not vault_rules.takes(conf, "chat"):
            return ""
        sure, maybe = _sure(text)
        if not sure:
            return _MAYBE.format("a") if maybe else ""
        values = [*sure.items()][:MOST]
        said = {"do": "typed", "thread": thread, "at": str(at), "values": values}
        data = json.dumps(said).encode()
        if len(data) > _ROOM:
            return ""
        child = _begin(folder, answers=False)
        assert child.stdin
        with child.stdin as pipe:
            pipe.write(data)
    except Exception:
        return ""
    return (
        "The last message of the person holds a password or a key. It goes into the vault now, and you hear its name at your"
        " next step. Don't repeat it, and don't write it anywhere."
    ) + (" " + _MAYBE.format("another")) * maybe


def _from_message(said: Row, all_: list[Row]) -> str:
    from harness_core import vault

    conf = paths.resolve()
    lines: list[str] = []
    for value, kind in cast(list[list[str]], said["values"]):
        fields = {"value": as_typed(value)}
        more: Row = {"at": said["at"], "thread": said["thread"]}
        more |= {"what": f"{kind} that a person typed into a message"}
        try:
            # harness: allow-loop-io at most five, and nearly always one
            done = vault.take(conf, f"chat {kind}", fields=fields, **more)
            all_.append(done)
        except HarnessError as exc:
            lines.append(_failed(exc.code))
            continue
        name, state = done["name"], done["state"]
        if state in ("known", "broken"):
            bad = ", and it did not work the last time" * (state == "broken")
            lines.append(f'The {kind} in the message is "{name}" in the vault{bad}.')
        elif state == "later":
            lines.append(_told(done, ""))
        else:
            lines.append(f'The {kind} in the message is in the vault as "{name}".')
            if done["may"]:
                sort = f'harness vault sort {name} NAME --kind KIND --for "WHAT"'
                lines.append(
                    f"Say what it is: `{sort}`, with `--field password --text user=NAME` for a sign-in. If it is no secret:"
                    f" `harness vault take-out {name}`."
                )
            lines.append(_STANDS)
    return " ".join(lines)


def _failed(why: str) -> str:
    return f"What the person typed was not put into the vault ({why}). `harness vault give` does it by hand."


def main() -> None:
    """The program that `_begin` starts. What a card brings is said on its output, or to its thread if nobody listens there
    any more. Whatever goes wrong is said too, without a word of what was typed. Last of all the machines with a copy of an
    older value hear of it. That can take longer than anybody waits for a card, so it is a program of its own again."""
    text = thread = ""
    card = False
    said: Row = {}
    done: list[Row] = []
    try:
        said = cast(Row, json.load(sys.stdin.buffer))
        if said["do"] == "tell":
            _tell(said["done"])
            return
        card = said["do"] == "card"
        thread = str(said.get("thread") or os.environ.get("T3CODE_THREAD_ID", ""))
        text = _from_card(said, done) if card else _from_message(said, done)
    except HarnessError as exc:
        text = _failed(exc.code)
    except Exception as exc:
        text = _failed(type(exc).__name__)
    if (gone := said.get("gone")) and not done:
        text = f"{text} {gone}".strip()
    if card:
        try:
            os.write(1, text.encode())
            text = ""
        except BrokenPipeError:
            pass
    if text and thread:
        from harness_core import waiting

        waiting.tell(paths.resolve().state, thread, text)
    # A keeper of an older harness says nothing of sessions.
    old: list[Row] = [
        {key: one.get(key, []) for key in ("names", "copies", "sessions")}
        for one in done
        if one.get("copies") or one.get("sessions")
    ]
    if old and card:
        child = _begin("", answers=False)
        assert child.stdin
        with child.stdin as pipe:
            pipe.write(json.dumps({"do": "tell", "done": old}).encode())
    elif old:
        _tell(old)


def _tell(done: list[Row]) -> None:
    from harness_core import vault

    for one in done:
        # harness: allow-loop-io at most five, and nearly always none
        vault.tell(paths.resolve(), one)


if __name__ == "__main__":
    main()
