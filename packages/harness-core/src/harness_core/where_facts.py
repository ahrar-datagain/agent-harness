"""What each place of a program does with data, which services outside it calls, and whether somebody comes in there.

The map takes this in with every file (`where_map`), so nothing here opens one. It goes by how data is asked in the languages that
`reach` reads: SQL in a text, the usual packages in front of a database, files, and messages. What isn't said in the code itself, such
as a table whose name is put together, stays out: a missing step is a gap, an invented one is a lie.

A name with `=` before it is a name in the code, such as the class `Bill`. Which table that is, is said in another file (`is`), and
whoever reads the facts puts the two together (`where_steps`)."""

import re
from collections.abc import Iterable, Iterator
from typing import Final, NamedTuple

from harness_core import reach

READS, MAKES, CHANGES, REMOVES = "reads", "makes", "changes", "removes"
IS: Final = "is"
"""The class or value of this place stands for this table."""
PATH, PUTS, GETS = "path", "puts", "gets"
"""It names a file, and it writes or reads one. Often one place knows where a file lies and another one writes it."""
OUTSIDE, ASKS = "outside", "asks"
GIVES: Final = "gives"
"""The class of what a function gives back."""
"""A service or program elsewhere, and an address of a server that a screen or another program asks."""
SENDS, TAKES = "sends", "takes"
"""A message or a job by its name: who sends it, and who waits for it."""
STARTS: Final = "starts"
"""The code of a file that belongs to no function calls this: what happens when the file itself is started."""
AWAY: Final = "away"
"""It starts this function in a process of its own."""
COMES: Final = "comes"
"""Somebody or something comes in here. `more` says how: command, job, event or call."""


def _has(text: str, words: Iterable[str]) -> bool:
    """A plain look for a word costs a small part of what a pattern costs, and most places have none of them."""
    for word in words:  # noqa: SIM110 - a generator costs twice as much, and this runs a million times
        if word in text:
            return True
    return False


class Fact(NamedTuple):
    what: str
    name: str
    more: str = ""


# ---- Texts --------------------------------------------------------------------------------------------------------------

_JOINS: Final = re.compile(r"[\s+\\]*[fFrRbB]{0,2}\Z")
_SQL: Final = re.compile(
    r"\bSELECT\b[\s\S]{1,6000}?\bFROM\b|\b(?:INSERT|REPLACE)\s+(?:OR\s+\w+\s+)?INTO\b|\bUPDATE\s+[\w.\"]+(?:\s+(?:AS\s+)?\w+)?\s+SET\b"
    r"|\bDELETE\s+FROM\b|\bMERGE\s+INTO\b|\bCREATE\s+(?:\w+\s+)?TABLE\b|\b(?:LEFT|INNER|CROSS)?\s*JOIN\s+\w+\s+(?:\w+\s+)?ON\b"
)
_SQL_LOW: Final = re.compile(
    r"\s*(?:select\b[\s\S]{1,6000}?\bfrom\b|insert\s+into\b|update\s+[\w.\"]+(?:\s+(?:as\s+)?\w+)?\s+set\b|delete\s+from\b|create\s+table\b)"
)
_SQL_WORDS: Final = tuple("FROM from INTO into UPDATE update TABLE table JOIN".split())
_TABLE: Final = r"(?:\"?\w+\"?\.)?[\"`]?([A-Za-z_]\w*)[\"`]?"
_MAKES: Final = re.compile(rf"\b(?:INSERT|REPLACE)\s+(?:OR\s+\w+\s+)?INTO\s+{_TABLE}|\bMERGE\s+INTO\s+{_TABLE}|\bCOPY\s+{_TABLE}\s*(?:\([^)]*\)\s*)?FROM\b", re.I)  # fmt: skip
_CHANGES: Final = re.compile(rf"\bUPDATE\s+(?:ONLY\s+)?{_TABLE}(?:\s+(?:AS\s+)?\w+)?\s+SET\b", re.I)  # fmt: skip
_REMOVES: Final = re.compile(rf"\bDELETE\s+FROM\s+(?:ONLY\s+)?{_TABLE}|\bTRUNCATE\s+(?:TABLE\s+)?{_TABLE}", re.I)  # fmt: skip
_READS: Final = re.compile(rf"(?<!DISTINCT )(?<!DELETE )\b(?:FROM|JOIN)\s+(?:ONLY\s+|LATERAL\s+)?{_TABLE}(?!\w|\s*\(|\.)", re.I)  # fmt: skip
_DEFINES: Final = re.compile(rf"\bCREATE\s+(?:(TEMP\w*)\s+|\w+\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_TABLE}", re.I)  # fmt: skip
_WITH: Final = re.compile(r"(?:\bWITH\s+(?:RECURSIVE\s+)?|\)\s*,\s*)(\w+)\s*(?:\([^()]*\)\s*)?AS\s+(?:(?:NOT\s+)?MATERIALIZED\s*)?\(", re.I)  # fmt: skip
_NO_TABLE: Final = frozenset(
    "select unnest generate_series information_schema pg_catalog sqlite_master sqlite_schema lateral values dual set the a an this that where excluded"
    " only now new old all each every our your their its his her it them one two none any some".split()
)


def _without_remarks(path: str, text: str) -> tuple[str, list[tuple[int, int]]]:
    """The text with blanks for its remarks and for what a function says about itself, and where its texts stand."""
    texts: list[tuple[int, int]] = []
    kept: list[str] = []
    at = 0
    for found in reach.apart(path, text):
        a, b = found.span()
        said = found[0]
        if found.lastgroup:
            continue
        kept.append(text[at:a])
        about = said[:3] in ('"""', "'''") and text[:a].rstrip()[-1:] in (":", "") and not text[:a].rpartition("\n")[2].strip()  # fmt: skip
        if said[0] in "#/" or about:
            kept.append(re.sub(r"[^\n]", " ", said))
        else:
            kept.append(said)
            texts.append((a, b))
        at = b
    kept.append(text[at:])
    return "".join(kept), texts


def _said(text: str, spans: Iterable[tuple[int, int]]) -> Iterator[str]:
    """Each text. Several that stand one behind the other are one, as in a query over many lines."""
    now, end = "", -1
    for a, b in spans:
        if now and not _JOINS.match(text[end:a]):
            yield now
            now = ""
        now, end = f"{now} {text[a:b].strip('`')}" if now else text[a:b], b
    if now:
        yield now


_AWAY: Final = re.compile(r"\A[\"']from ([\w.]+) import (\w+)[^\n]*?;")


def _sql(said: str) -> Iterator[Fact]:
    body = said.strip("\"'` \n")
    if len(body) < 12 or not _has(body, _SQL_WORDS):
        return
    if not (_SQL.search(body) or _SQL_LOW.match(body)):
        return
    body = re.sub(r"--[^\n]*", "", body)
    own = {name.lower() for name in _WITH.findall(body)}

    def names(rule: re.Pattern[str]) -> Iterator[str]:
        for found in rule.finditer(body):
            name = next(filter(None, found.groups()), "").lower()
            if len(name) > 2 and name not in own and name not in _NO_TABLE and not name.startswith("pg_"):  # fmt: skip
                yield name

    for found in _DEFINES.finditer(body):
        if not found[1]:
            yield Fact(IS, found[2].lower())
    for what, rule in ((MAKES, _MAKES), (CHANGES, _CHANGES), (REMOVES, _REMOVES), (READS, _READS)):  # fmt: skip
        yield from (Fact(what, name) for name in names(rule))


# ---- Packages in front of a database ------------------------------------------------------------------------------------

_CLASS_TABLE: Final = re.compile(r"\b__tablename__\s*(?::[^=\n]+)?=\s*[\"'](\w+)[\"']|\bdb_table\s*=\s*[\"'](\w+)[\"']")  # fmt: skip
_DJANGO: Final = re.compile(r"\Aclass\s+(\w+)\((?:models\.)?Model\)")
_VALUE_TABLE: Final = re.compile(
    r"\b(?:(?:pg|mysql|sqlite)Table|(?:sa\.|sqlalchemy\.)?Table|(?:mongoose\.)?model|define|createTable|entity|Entity)(?:<[^>\n]*>)?\(\s*[\"'`]([\w.]+)[\"'`]"
)
_PY: Final = (
    (MAKES, re.compile(r"\b(?:\w*insert|bulk_insert_mappings|bulk_save_objects)\(\s*([A-Z]\w+)\b(?!\()|\badd(?:_all)?\(\s*\[?\s*([A-Z]\w+)\(|\b([A-Z]\w+)\.objects\.(?:\w*create)\(")),
    (CHANGES, re.compile(r"\bupdate\(\s*([A-Z]\w+)\b(?!\()|\b([A-Z]\w+)\.objects\.(?:[^\n]*\.)?(?:update|bulk_update)\(")),
    (REMOVES, re.compile(r"\bdelete\(\s*([A-Z]\w+)\b(?!\()|\b([A-Z]\w+)\.objects\.[^\n]*\.delete\(")),
    (READS, re.compile(r"\b(?:select|query|join|outerjoin|select_from|get|exists|aliased|with_for_update|scalars?|with_only_columns)\(\s*([A-Z]\w+)\b(?!\()|\b([A-Z]\w+)\.objects\.(?:get|filter|all|exclude|values\w*|count|first|last|order_by|annotate|select_related|in_bulk)\(")),
)  # fmt: skip
_PY_WORDS: Final = ("select", "insert", "update(", "delete(", "query", "join(", ".add", "get(", ".objects.", "scalar", "exists(", "aliased(", "bulk_")  # fmt: skip
_SCRIPT_WORDS: Final = (".insert", ".update", ".delete", ".from(", "oin(", ".query.", ".find", ".create", ".destroy", ".count", ".aggregate", ".bulk")  # fmt: skip
_PY_ASKS: Final = re.compile(r"\b(?:select|query|where|filter|join)\(")
_PY_COLUMN: Final = re.compile(r"(?<![\w.])([A-Z]\w+)\.[a-z_]\w*\b(?!\()")
_PY_ADDS: Final = re.compile(r"\.(?:add|add_all|merge|save|bulk_save_objects)\(")
_PY_SETS: Final = re.compile(r"^[ \t]*+(\w++)\.\w++\s*+[-+|]?=(?!=)", re.M)
_PY_DROPS: Final = re.compile(r"\.delete\(\s*(\w+)\s*\)")
_PY_HOLDS: Final = re.compile(r"^[ \t]*+(\w++)\s*+(?::[^=\n]{1,60})?=(?!=)[ \t]*+([^\n]*+(?:(?<=\()\n[^\n]*+){0,3})", re.M)  # fmt: skip
"""What a name holds: `page = await session.scalar(` and up to three lines more, as long as each ends with a bracket."""
_PY_TAKEN: Final = re.compile(r"\b(?:select|get|query)\(\s*([A-Z]\w+)\b")
_PY_CALL: Final = re.compile(r"\A(?:await\s+)?(?:\w+\.)?(\w+)\(")
_PY_GIVES: Final = re.compile(r"\A[^\n]*(?:\n(?![ \t]*[\"'])[^\n]*){0,14}?\)\s*->\s*[\"']?([A-Z]\w+)(?:\s*\|\s*None)?[\"']?\s*:")  # fmt: skip
_PY_NEW: Final = re.compile(r"(?<![\w.])([A-Z]\w+)\(\s*(?:\*\*|\w+\s*=)")
_SCRIPT: Final = (
    (MAKES, re.compile(r"\.insert\(\s*(?:schema\.)?([A-Za-z_]\w+)\s*\)|\b([A-Z]\w+)\.(?:create|insertMany|insertOne|bulkCreate)\(")),
    (CHANGES, re.compile(r"\.update\(\s*(?:schema\.)?([A-Za-z_]\w+)\s*\)|\b([A-Z]\w+)\.(?:updateOne|updateMany|findOneAndUpdate|findByIdAndUpdate)\(")),
    (REMOVES, re.compile(r"\.delete\(\s*(?:schema\.)?([A-Za-z_]\w+)\s*\)|\b([A-Z]\w+)\.(?:deleteOne|deleteMany|findByIdAndDelete|destroy)\(")),
    (READS, re.compile(r"\.(?:from|\w*[jJ]oin)\(\s*(?:schema\.)?([A-Za-z_]\w+)\b|\.query\.(\w+)\.find\w*\(|\b([A-Z]\w+)\.(?:find|findOne|findById|findAll|findByPk|countDocuments|aggregate)\(")),
)  # fmt: skip
_PRISMA: Final = re.compile(
    r"\b(?:\w*[pP]risma\w*|tx|trx|db|client|ctx\.db|this\.db)\.(\w+)\.(findMany|findUnique|findFirst|count|aggregate|groupBy|create|createMany|upsert|update|updateMany|delete|deleteMany)(?:OrThrow|AndReturn)?\("
)
_PRISMA_DOES: Final = {"create": MAKES, "createMany": MAKES, "upsert": MAKES, "update": CHANGES, "updateMany": CHANGES, "delete": REMOVES, "deleteMany": REMOVES}  # fmt: skip
_FROM_TEXT: Final = re.compile(
    r"(?:\.(?:from|table)|\b(?:knex|collection|Table))\(\s*[\"'`](\w+)[\"'`]\s*\)((?:\s*\.\w+\([^()]*\)|\s*\.\w+\(){0,3})|\bdb\[[\"'](\w+)[\"']\]((?:\s*\.\w+)?)"
)
_FROM_WORDS: Final = (".from(", ".table(", "knex(", "collection(", "Table(", "db[")
_FROM_DOES: Final = (
    (MAKES, re.compile(r"\.(?:insert\w*|upsert|add|create\w*|put_item)\b")),
    (CHANGES, re.compile(r"\.(?:update\w*|replace_?[oO]ne|set|findOneAndUpdate|find_one_and_update)\b")),
    (REMOVES, re.compile(r"\.(?:delete\w*|remove|del)\b")),
)  # fmt: skip


def _held(text: str) -> Iterator[Fact]:
    """What was taken out of a table, held by a name, and then changed or thrown away: `page.published = True`."""
    sets = set[str](_PY_SETS.findall(text))
    drops = set[str](_PY_DROPS.findall(text) if ".delete(" in text else ())
    if not sets | drops:
        return
    holds: dict[str, str] = {}
    for name, said in _PY_HOLDS.findall(text):
        if found := _PY_TAKEN.search(said):
            holds.setdefault(name, f"={found[1]}")
        elif some := [holds[one] for one in re.findall(r"\w+", said) if one in holds][
            :1
        ]:
            holds.setdefault(name, some[0])
        elif call := _PY_CALL.match(said):
            # Another place takes it out, and says what it gives.
            holds.setdefault(name, f"@{call[1]}")
    for what, some in ((CHANGES, sets), (REMOVES, drops)):
        yield from (Fact(what, holds[name]) for name in some if name in holds)


def _asked(path: str, text: str) -> Iterator[Fact]:
    """Through a package, by the name that the table has in the code."""
    python = path.endswith((".py", ".pyi"))
    for found in _CLASS_TABLE.finditer(text) if python and _has(text, ("__tablename__", "db_table")) else ():  # fmt: skip
        yield Fact(IS, (found[1] or found[2]).lower())
    if python and (found := _DJANGO.match(text)):
        yield Fact(IS, found[1].lower())
    for found in _VALUE_TABLE.finditer(text) if _has(text, ("Table(", "Table<", "model(", "model<", "define(", "ntity(")) else ():  # fmt: skip
        yield Fact(IS, found[1].rpartition(".")[2].lower())
    asks = _has(text, _PY_WORDS if python else _SCRIPT_WORDS)
    for what, rule in (_PY if python else _SCRIPT) if asks else ():
        for hit in rule.finditer(text):
            if name := next(filter(None, hit.groups()), ""):
                yield Fact(what, f"={name}")
    if python:
        if asks and _PY_ASKS.search(text):
            yield from (Fact(READS, f"={name}") for name in set(_PY_COLUMN.findall(text)))  # fmt: skip
        if found := _PY_GIVES.match(text):
            yield Fact(GIVES, f"={found[1]}")
        yield from _held(text)
        if _PY_ADDS.search(text):
            yield from (Fact(MAKES, f"={name}") for name in set(_PY_NEW.findall(text)))
    else:
        for name, verb in _PRISMA.findall(text) if asks or "upsert" in text else ():
            yield Fact(_PRISMA_DOES.get(verb, READS), name.lower())
    for one, after, other, behind in _FROM_TEXT.findall(text) if _has(text, _FROM_WORDS) else ():  # fmt: skip
        does = after or behind
        what = next((what for what, rule in _FROM_DOES if rule.search(does)), READS)
        yield Fact(what, (one or other).lower())


# ---- Files, messages, services ------------------------------------------------------------------------------------------

_PATH_PY: Final = re.compile(r"[\w)\]\"']\s*/\s*f?[\"']([^\"'\n]{2,80})[\"']")
_PATH_SCRIPT: Final = re.compile(r"\b(?:join|resolve)\(\s*[^()\n]{1,80}?((?:,\s*[\"'`][^\"'`\n]{2,60}[\"'`])+)\s*\)")  # fmt: skip
_PUTS_WORDS: Final = tuple(
    f"{word}(" for word in "atomic_write atomic_write_text write_text write_bytes update_state save_state write_json dump_json .to_csv .to_excel .to_parquet"
    " writeFile writeFileSync appendFile appendFileSync createWriteStream json.dump yaml.dump yaml.safe_dump pickle.dump toml.dump".split()
)  # fmt: skip
_GETS_WORDS: Final = tuple(
    f"{word}(" for word in "read_text read_bytes read_state read_csv read_excel read_json read_parquet readFile readFileSync createReadStream"
    " json.load yaml.load yaml.safe_load pickle.load tomllib.load toml.load".split()
)  # fmt: skip
_OPEN: Final = re.compile(r"(?<![\w])(os\.)?open\(([^\n]{0,300})")
_MODE: Final = re.compile(r"(?:,\s*(?:mode\s*=\s*)?|\A\s*)[\"']([rwaxbt+]{1,3})[\"']")
_SENDS: Final = re.compile(
    r"\b(?:enqueue\w*|send_task|publish|emit|dispatch|dispatchEvent|trigger|produce|send_event|sendEvent|notify|pg_notify|add_job|addJob|send|xadd|lpush|rpush)\(\s*(?:[\w.]+\s*,\s*)?(?:\{\s*(?:name|type|event)\s*:\s*)?[\"'`]([a-z][\w]*(?:[.:/-][\w]+|_[a-z]+)[\w.:/-]*)[\"'`]"
)
_TAKES: Final = re.compile(
    r"\b(?:on|once|subscribe|consume|listen|LISTEN|work|process|addEventListener|register_handler|handler_for|xreadgroup|blpop|brpop|Worker|createFunction)\(\s*(?:[\w.]+\s*,\s*)?(?:\{[^{}]*\bevent\s*:\s*)?[\"'`]([a-z][\w]*(?:[.:/-][\w]+|_[a-z]+)[\w.:/-]*)[\"'`]"
)
_SENDS_WORDS: Final = ("enqueue", "send", "publish(", "emit(", "dispatch", "trigger(", "produce(", "notify(", "add_job(", "addJob(", "xadd(", "push(")  # fmt: skip
_TAKES_WORDS: Final = ("on(", "once(", "subscribe(", "consume(", "isten", "LISTEN(", "work(", "process(", "handler", "xreadgroup(", "pop(", "Worker(", "createFunction(")  # fmt: skip
_WORLD: Final = re.compile(r"\b(?:fetch|request|requests|httpx|aiohttp|axios|got|urlopen|urllib|HTTPSConnection|http|https|post|get|client)\b")  # fmt: skip
_HOST: Final = re.compile(r"https?://((?:[a-z0-9-]+\.)+[a-z]{2,})(?=[/:?\"'`$]|\Z)")
_NO_HOST: Final = re.compile(r"(?:^|\.)(?:example\.(?:com|org|net)|localhost|[\w-]+\.(?:invalid|test|local|localhost)|w3\.org|schema\.org|json-schema\.org|schemas\.[\w.-]+|purl\.org|openxmlformats\.org|github\.com|mozilla\.org)$")  # fmt: skip
_PROGRAM: Final = re.compile(
    r"\b(?:subprocess\.\w+|Popen|check_output|check_call|create_subprocess_exec|execFile(?:Sync)?|spawn(?:Sync)?|execa|which)\(\s*[\[(]?\s*\*?\(?\s*[\"'`]([a-z][\w.-]*)[\"'`]"
)
_SMALL: Final = frozenset("sh bash zsh env true false echo cat cp mv rm ls ln chmod chown mkdir touch test stat kill ps du df find grep sed awk head tail sort tar gzip unzip sleep timeout nice which uname id whoami hostname date python python3 node sys".split())  # fmt: skip
"""Programs that every machine has. They are no service, and nobody misses them in a list."""
_RUNS: Final = ("subprocess", "Popen", "check_", "exec", "spawn", "which(")
_SERVICES: Final = {
    **dict.fromkeys(("stripe", "paddle", "braintree", "paypalrestsdk"), "payments"),
    **dict.fromkeys(("openai", "anthropic", "cohere", "mistralai", "litellm", "groq", "replicate", "genai", "generativeai", "langchain", "instructor", "sdk"), "a model"),
    **dict.fromkeys(("boto3", "aioboto3", "botocore", "client-s3", "lib-storage", "minio", "storage-blob"), "file storage"),
    **dict.fromkeys(("sendgrid", "resend", "nodemailer", "smtplib", "aiosmtplib", "mailgun", "postmark", "client-ses", "postmarker"), "mail"),
    **dict.fromkeys(("twilio", "vonage", "messagebird"), "text messages"),
    **dict.fromkeys(("slack_sdk", "slack_bolt", "web-api"), "Slack"),
    **dict.fromkeys(("playwright", "async_api", "sync_api", "puppeteer", "selenium", "webdriver", "patchright", "camoufox"), "a browser"),
    **dict.fromkeys(("googleapiclient", "googleapis"), "Google"),
    **dict.fromkeys(("textract", "tesseract", "pytesseract", "documentai"), "reading of documents"),
    **dict.fromkeys(("hubspot", "simple_salesforce", "jsforce"), "a customer system"),
}  # fmt: skip
"""Packages that lead to somebody else's service, by the last word of where they come from, and what people call that."""
_ADDRESS: Final = re.compile(
    r"\b\w*(?:[fF]etch\w*|[aA]xios|[rR]equest\w*|[aA]pi\w*|http|client|mutate|useSWR|upload\w*|EventSource|download\w*)(?:\s*\.\s*(get|post|put|patch|delete|request))?\s*(?:<[^()]{1,400}?>)?\(\s*(?:[\"'](GET|POST|PUT|PATCH|DELETE)[\"']\s*,\s*)?(?:\w+\(\s*)?[\"'`]((?:\$\{[\w.]+\})?/[^\"'`\s]{2,200})[\"'`]"
)
_ADDRESS_PREFIX: Final = re.compile(r"[\"'`](/api/[^\"'`\s]{2,200})[\"'`]")
_ADDRESS_WITH: Final = re.compile(
    r"[\"'`]((?:\$\{[\w.]+\})?/[^\"'`\s]{2,200})[\"'`]\s*,\s*\{[^{}]{0,200}?\bmethod\s*:"
)
_BEHIND: Final = 400
"""So many letters behind an address the method can stand, unless another address comes before it."""
_METHOD: Final = re.compile(
    r"\bmethod\s*:\s*[\"'](GET|POST|PUT|PATCH|DELETE)[\"']", re.I
)


def _elsewhere(
    path: str, text: str, brings: Iterable[tuple[str, str]]
) -> Iterator[Fact]:
    """Files, messages and services."""
    python = path.endswith((".py", ".pyi"))
    if python:
        for said in (
            _PATH_PY.findall(text) if _has(text, ('/ "', "/ '", "/ f", '/"')) else ()
        ):
            yield Fact(PATH, said)
    else:
        for some in (
            _PATH_SCRIPT.findall(text) if _has(text, ("join(", "resolve(")) else ()
        ):
            yield Fact(PATH, "/".join(re.findall(r"[\"'`]([^\"'`]+)[\"'`]", some)))
    opens = [mode[1] if (mode := _MODE.search(hit[2])) else "r" for hit in _OPEN.finditer(text) if not hit[1]] if "open(" in text else []  # fmt: skip
    if _has(text, _PUTS_WORDS) or any({*mode} & {*"wax+"} for mode in opens):
        yield Fact(PUTS, "")
    if _has(text, _GETS_WORDS) or any("r" in mode for mode in opens):
        yield Fact(GETS, "")
    if _has(text, _SENDS_WORDS):
        yield from (Fact(SENDS, name) for name in _SENDS.findall(text))
    if _has(text, _TAKES_WORDS):
        yield from (Fact(TAKES, name) for name in _TAKES.findall(text))
    if _has(text, _RUNS):
        yield from (
            Fact(OUTSIDE, name) for name in _PROGRAM.findall(text) if name not in _SMALL
        )
    if "http" in text and _WORLD.search(text):
        yield from (Fact(OUTSIDE, host) for host in _HOST.findall(text) if not _NO_HOST.search(host))  # fmt: skip
    for name, of in brings:
        service = _SERVICES.get(of) or _SERVICES.get(name) if of else None
        if service and re.search(rf"(?<![\w.]){re.escape(name)}\b", text):
            yield Fact(OUTSIDE, service)
        elif not of and name in _SERVICES and re.search(rf"(?<![\w.]){re.escape(name)}\.", text):  # fmt: skip
            yield Fact(OUTSIDE, _SERVICES[name])
    if not python:
        if not _has(text, ('"/', "'/", "`/", "}/")):
            return
        asked = {hit.start(3): (hit[3], (hit[1] or hit[2] or "").upper().replace("REQUEST", "")) for hit in _ADDRESS.finditer(text)}  # fmt: skip
        for some in (_ADDRESS_PREFIX, _ADDRESS_WITH):
            for hit in some.finditer(text):
                asked.setdefault(hit.start(1), (hit[1], ""))
        ends = [*sorted(asked), len(text)]
        for at, end in zip(ends, ends[1:], strict=False):
            address, verb = asked[at]
            behind = at + len(address)
            word = None if verb else _METHOD.search(text, behind, min(end, behind + _BEHIND))  # fmt: skip
            yield Fact(ASKS, address, word[1].upper() if word else verb)


# ---- Who comes in -------------------------------------------------------------------------------------------------------

_COMES_PY: Final = (
    ("command", re.compile(r"^@\w+(?:\.\w+)*\.command\(\s*(?:name\s*=\s*)?(?:[\"']([\w:-]+)[\"'])?", re.M)),
    ("job", re.compile(r"^@(?:\w+\.)*(?:shared_task|task|actor|periodic_task|scheduled_job|cron|job|workflow\.defn|flow|DBOS\.workflow|DBOS\.scheduled)\b(?:\(\s*(?:name\s*=\s*)?(?:[\"']([^\"'\n]+)[\"'])?)?", re.M)),
    ("event", re.compile(r"^@(?:\w+\.)*(?:on_event|event|listens_for|receiver|subscriber|subscribe|on_message|handler|event_handler|hook\w*|hookimpl)\b(?:\(\s*(?:[\"']([^\"'\n]+)[\"'])?)?", re.M)),
    ("call", re.compile(r"^@(?:\w+\.)*(?:mcp|server|tools?|app)\.(?:tool|resource|prompt)\b(?:\(\s*(?:name\s*=\s*)?(?:[\"']([\w:/.-]+)[\"'])?)?|^@(?:function_)?tool\b(?:\(\s*(?:[\"']([\w:/.-]+)[\"'])?)?", re.M)),
)  # fmt: skip
_NAMED: Final = (
    ("command", re.compile(r"\badd_parser\(\s*[\"']([\w:-]+)[\"']")),
    ("command", re.compile(r"\.command\(\s*[\"'`]([\w:-]+)[^\"'`\n]*[\"'`]")),
    ("call", re.compile(r"\b(?:registerTool|registerPrompt|server\.tool|mcp\.tool|addTool|tool)\(\s*(?:\w+\s*,\s*)?[\"'`]([a-z][\w:/.-]+)[\"'`]")),
    ("job", re.compile(r"\b(?:add_job|cron\.schedule|scheduleJob|new\s+CronJob|schedule\.every|add_periodic_task|setInterval)\(\s*(?:[\"'`][^\"'`\n]+[\"'`]\s*,\s*)?(?:async\s*)?(?:\(\)\s*=>\s*\{?\s*)?(?:void\s+|await\s+)?([A-Za-z_]\w+)")),
)  # fmt: skip
_NAMED_WORDS: Final = (
    "add_parser",
    ".command(",
    "ool(",
    "Prompt(",
    "add_job",
    "schedule",
    "cron",
    "Cron",
    "periodic",
    "setInterval",
)
_CASE: Final = re.compile(
    r"\bcase\s+[\"'`]([a-z][\w:-]+)[\"'`]\s*:\s*(?=((?:\{\s*)?[^\n]{0,200}))"
)
_ROW: Final = re.compile(r"^\s+[\"']([a-z][\w:-]*)[\"']\s*:\s*(?:\(\s*[\"']([\w.]+)[\"']\s*,\s*[\"'](\w+)[\"']\s*,?\s*\)|([A-Za-z_][\w.]*)\s*(?:,|$))", re.M)  # fmt: skip


def _comes(path: str, text: str) -> Iterator[Fact]:
    """Whoever is called from outside the program says so in front of the function, or where the names are given out. Then `more`
    has what is called behind the name."""
    python = path.endswith((".py", ".pyi"))
    for how, rule in _COMES_PY if python and text[:1] == "@" else ():
        for found in rule.finditer(text):
            yield Fact(COMES, next(filter(None, found.groups()), ""), how)
    for how, rule in _NAMED if _has(text, _NAMED_WORDS) else ():
        for found in rule.finditer(text):
            if how == "job":
                yield Fact(COMES, "", f"job>{found[1]}")
            else:
                yield Fact(COMES, found[1], how)
    for name, module, word, plain in _ROW.findall(text) if '": ' in text or "': " in text or '":' in text else ():  # fmt: skip
        goes = f"{module}.{word}" if module else plain
        yield Fact(COMES, name, f"row>{goes}")
    if not python and text.count("case ") > 3:
        for name, rest in _CASE.findall(text):
            if goes := re.search(r"\b([a-zA-Z_]\w+)\(", rest):
                yield Fact(COMES, name, f"case>{goes[1]}")


_CALLED: Final = re.compile(r"(?<![\w.])([A-Za-z_]\w{2,})\(")
_NO_CALL: Final = frozenset("if for while switch return await print require import catch function super len int str dict list set tuple isinstance".split())  # fmt: skip


_SERVER: Final = re.compile(r"^\s*[\"']use server[\"'];?\s*$", re.M)
ACTIONS: Final = frozenset({Fact(COMES, "", "actions")})
"""What this file gives to others runs on the server, and a screen starts it."""


def alone(path: str, text: str) -> frozenset[Fact]:
    """What the code of a file does that belongs to no place: it runs when somebody starts the file."""
    if "(" not in text:
        return ACTIONS if _SERVER.search(text) else frozenset()
    if _SERVER.search(text):
        return ACTIONS
    plain, _ = _without_remarks(path, text[:200_000])
    calls = {name for name in _CALLED.findall(plain) if name not in _NO_CALL}
    return frozenset((*(Fact(STARTS, name) for name in calls), *_comes(path, plain)))


def of(path: str, text: str, brings: Iterable[tuple[str, str]]) -> frozenset[Fact]:
    """All that the code of one place says of this."""
    text = text[:200_000]
    plain, spans = _without_remarks(path, text)
    said = list(_said(plain, spans))
    found = {fact for one in said for fact in _sql(one)}
    found.update(
        Fact(AWAY, f"{hit[1]}.{hit[2]}") for one in said if (hit := _AWAY.match(one))
    )
    found.update(
        _asked(path, plain), _elsewhere(path, plain, brings), _comes(path, plain)
    )
    return frozenset(found)
