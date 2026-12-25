"""The one vault, asked over HTTP: a server of OpenBao, to which every machine signs in for itself.

This knows the server, and nothing of who may have what (`vault_list`). Nothing of an entry stays here: no copy, no list, no
key. If the server doesn't answer, nobody gets anything, and that is said.

Each entry lies at `open/NAME`. Its fields are the value, and `_about` beside them says what it is, for whom, and where it may
be typed. Both are written at once and only if nobody else was faster (`Clash`). The server keeps the versions of before. The
same words stand in the entry's metadata once more (`Held.notes`), so that a list opens no value.
"""

import hmac
import ipaddress
import json
import secrets
import ssl
import time
from collections.abc import Collection, Mapping
from contextlib import suppress
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import Final, NamedTuple, Self, cast
from urllib.parse import quote, urlencode, urlsplit

from harness_core import files, paths, vault_rules
from harness_core.errors import HarnessError
from harness_core.vault_rules import KINDS, Row, Who, no

ANSWER_S: Final = 8.0
START_S: Final = 4.0
"""A server that has just been started says for a moment that it isn't open yet."""
SAID: Final = "said: "
"""So begins what a request is for if nobody uses the value: it is looked at to change something."""
ABOUT: Final = "_about"
BROKEN: Final = "broken."
"""So begins a line of the metadata for a value that a site has refused, with the time behind it."""
_BROKEN_MOST: Final = 10
OUT: Final = "_out"
"""Here lies what was taken out. No entry can be called that."""
_OUT_MOST: Final = 500
_NOTE: Final = 512
"""So many bytes the server takes for one line of metadata."""
_TEXTS: Final = ("kind", "what", "id", "mark")
"""What stands in the metadata as it is. Everything else is JSON."""
_SHAPES: Final[dict[str, type]] = {
    **dict.fromkeys(_TEXTS, str),
    **dict.fromkeys(("projects", "pages", "shut", "was", "by"), list),
    **{"fields": dict, "trusts": bool, "chat": bool, "refused": bool, "at": int},
}
"""What is said of an entry (`vault_list`). Any other line in the metadata is a person's own, and stays as it is."""
_NEAR: Final = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)
"""The addresses of Tailscale, which encrypts everything between two machines by itself."""


def near(peer: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether nobody else can listen on the way there, so that it needs no encryption of ours."""
    return peer.is_loopback or any(peer in net for net in _NEAR)


class Clash(Exception):
    """Somebody else has changed it in between. Look again and decide anew."""


class Held(NamedTuple):
    """An entry as it lies there. Without ``about`` there is none, or nobody of us has put it in."""

    name: str
    version: int
    """What the next change has to name. 0 if nothing was ever there."""
    about: Row
    values: dict[str, str]
    """Empty if only the metadata was asked for."""
    notes: dict[str, str]

    @property
    def broken(self) -> bool:
        """Each word is about one value, and each value has a line of its own for it. So one can come late, for an older value,
        and changes nothing for the one that is there. A value that was refused before it came here says it itself."""
        return bool(self.about) and (self.about["refused"] or f"{BROKEN}{self.about['id']}" in self.notes)  # fmt: skip

    @property
    def worked_at(self) -> int:
        id_, _, at = self.notes.get("worked", "").partition(" ")
        return int(at) if self.about and id_ == self.about["id"] else 0


def _signs_in(conf: paths.HarnessPaths) -> Row:
    """What `harness vault up` has written down on this machine."""
    path = vault_rules.sign_in_file(conf)
    if not path.exists():
        raise no("nowhere")
    if path.lstat().st_mode & 0o7777 != files.FILE_MODE or path.is_symlink():
        raise no("sign_in_file")
    try:
        said = cast(object, json.loads(path.read_text()))
    except ValueError:
        said = None
    row = cast(Row, said) if isinstance(said, dict) else {}
    if not all(isinstance(row.get(one), str) for one in ("address", "role", "secret")):
        raise no("sign_in_file")
    return row


class Server:
    """One sign-in and one line, for as long as somebody needs it."""

    def __init__(self, conf: paths.HarnessPaths, me: Who) -> None:
        self._to = _signs_in(conf)
        self._me = me
        self._line: HTTPConnection | None = None
        self._token = ""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._close()

    def _close(self) -> None:
        if self._line:
            self._line.close()
        self._line = None

    def _open(self) -> HTTPConnection:
        """Without any proxy of the environment, and without encryption only where nobody else can listen."""
        at = urlsplit(str(self._to["address"]))
        host, port = at.hostname or "", at.port or 8200
        if at.scheme == "https":
            own = ssl.create_default_context(cadata=self._to.get("ca") or None)
            line: HTTPConnection = HTTPSConnection(host, port, timeout=ANSWER_S, context=own)  # fmt: skip
            line.connect()
        elif at.scheme == "http":
            line = HTTPConnection(host, port, timeout=ANSWER_S)
            line.connect()
            peer = ipaddress.ip_address(line.sock.getpeername()[0].partition("%")[0])
            peer = getattr(peer, "ipv4_mapped", None) or peer
            if not near(peer):
                line.close()
                raise no("open_line")
        else:
            raise no("sign_in_file")
        return line

    def _send(self, method: str, path: str, body: Row | None, why: str) -> tuple[int, Row]:  # fmt: skip
        who = {"agent": self._me.agent, "thread": self._me.thread, "project": self._me.project.partition("#")[0], "for": why}  # fmt: skip
        head = {"X-Harness-Who": urlencode(who)}
        if self._token:
            head["X-Vault-Token"] = self._token
        if method == "PATCH":
            head["Content-Type"] = "application/merge-patch+json"
        data = None if body is None else json.dumps(body).encode()
        over = time.monotonic() + START_S
        try:
            while True:
                self._line = self._line or self._open()
                self._line.request(method, f"/v1/{path}", data, head)
                got = self._line.getresponse()
                text = got.read()
                if got.status != 503 or time.monotonic() > over:
                    break
                time.sleep(0.3)
        except OSError, HTTPException:
            self._close()
            raise no("silent") from None
        try:
            said = cast(object, json.loads(text or b"{}"))
        except ValueError:
            said = None
        return got.status, cast(Row, said) if isinstance(said, dict) else {}

    def _sign_in(self) -> None:
        self._token = ""
        mine = {"role_id": self._to["role"], "secret_id": self._to["secret"]}
        status, said = self._send("POST", "auth/approle/login", mine, f"{SAID}sign in")
        if status in (400, 403):
            raise no("machine_shut")
        if status != 200:
            raise no("silent")
        self._token = str(said["auth"]["client_token"])

    def _ask(self, method: str, path: str, body: Row | None = None, *, why: str) -> Row | None:  # fmt: skip
        """The answer, or None if nothing is there. An entry whose newest version was deleted in the server's own page is
        nothing too, and only `Held.version` still counts."""
        if not self._token:
            self._sign_in()
        status, said = self._send(method, path, body, why)
        if status == 403:
            # The sign-in counts for an hour.
            self._sign_in()
            status, said = self._send(method, path, body, why)
        if status in (200, 204):
            return said
        if status == 404:
            return said if said.get("data") else None
        errors = " ".join(map(str, cast(list[object], said.get("errors") or [])))
        if status == 400 and "check-and-set" in errors:
            raise Clash
        if status in (400, 403, 405, 413):
            raise no("machine_shut" if status == 403 else "refused", why=errors[:200])
        raise no("silent")

    # ---- Entries ---------------------------------------------------------------------------------------------------------

    def get(self, name: str, *, why: str, version: int = 0) -> Held:
        """With its values. ``why`` stands in the server's log, and without `SAID` in front it counts as a use."""
        asked = f"?version={version}" if version else ""
        said = self._ask("GET", f"vault/data/open/{quote(name)}{asked}", why=why)
        if said is None:
            return Held(name, 0, {}, {}, {})
        data, more = cast(Row, said["data"]), cast(Row, said["data"]["metadata"])
        values = dict(cast(Row, data.get("data") or {}))
        # What somebody has put in by hand has no `_about`, so nobody knows for whom it is.
        about, notes = _sound(values.pop(ABOUT, None)), cast(Row, more.get("custom_metadata") or {})  # fmt: skip
        if about:
            values = {one: it if isinstance(it, str) else json.dumps(it) for one, it in values.items()}  # fmt: skip
            # A field that a person has added in the server's own page is hidden, because nobody has said that it may be read.
            about = about | {"fields": {one: about["fields"].get(one, True) for one in values}}  # fmt: skip
        return Held(name, int(more["version"]), about, values, notes)

    def look(self, name: str) -> Held:
        """Without its values."""
        said = self._ask("GET", f"vault/metadata/open/{quote(name)}", why=f"{SAID}look")
        return self._held(name, said["data"]) if said else Held(name, 0, {}, {}, {})

    def all(self) -> list[Held]:
        """Every entry without its values, in one request."""
        said = self._ask("LIST", "vault/detailed-metadata/open/", why=f"{SAID}list")
        info = cast(dict[str, Row], said["data"].get("key_info") or {}) if said else {}
        return [self._each(name, info[name]) for name in sorted(info) if name != OUT]

    def _each(self, name: str, info: Row) -> Held:
        """One that the server takes no word for must not stop the others. It counts as one that nobody can read."""
        try:
            return self._held(name, info)
        except HarnessError as exc:
            if exc.code != "vault_refused":
                raise
            return Held(name, int(info["current_version"]), {}, {}, {})

    def _held(self, name: str, info: Row) -> Held:
        version = int(info["current_version"])
        notes = cast(dict[str, str], info.get("custom_metadata") or {})
        versions = cast(dict[str, Row], info["versions"])
        now = versions.get(str(version), {"destroyed": True})
        if now.get("deletion_time") or now.get("destroyed"):
            return Held(name, version, {}, {}, notes)
        if notes.get("of") == str(version) and (about := _about(notes)):
            return Held(name, version, about, {}, notes)
        # Whoever wrote the value was cut off before the metadata, or a person has changed it in the server's own page.
        held = self.get(name, why=f"{SAID}look")
        if held.about:
            shown = [one for one, hidden in held.about["fields"].items() if not hidden]
            if (mark := self.mark(held.values, shown)) != held.about["mark"]:
                # There a new password keeps the number of the one before, and would count as refused with it.
                held = held._replace(about=held.about | {"id": secrets.token_hex(12), "mark": mark, "refused": False})  # fmt: skip
                self.put(held)
                return held._replace(version=version + 1, values={})
            self._note(held)
        return held._replace(values={})

    def mark(self, values: Mapping[str, str], shown: Collection[str]) -> str:
        """The same for the same hidden values, and of no use to anybody without the key that the server has for it. What is
        hidden is never the same as something that everybody may read."""
        hidden = [value for one, value in values.items() if one not in shown]
        said = json.dumps([bool(hidden), *sorted(hidden or values.values())])
        if not (key := self.log("mark").get("key")):
            raise no("not_set_up")
        return hmac.new(bytes.fromhex(str(key)), said.encode(), "sha256").hexdigest()

    def put(self, held: Held) -> None:
        """A new version, if nobody was faster than ``held.version``. If the answer gets lost, it is looked whether it is
        there."""
        body = {"options": {"cas": held.version}, "data": {**held.values, ABOUT: held.about}}  # fmt: skip
        path = f"vault/data/open/{quote(held.name)}"
        try:
            said = self._ask("POST", path, body, why=f"{SAID}write")
            assert said
            version = int(said["data"]["version"])
        except HarnessError as exc:
            if exc.code != "vault_silent":
                raise
            now = self.get(held.name, why=f"{SAID}look")
            if (now.values, now.about) != (held.values, held.about):
                raise
            version = now.version
        self._note(held._replace(version=version))

    def _note(self, held: Held) -> None:
        new: dict[str, str | None] = {**_notes(held.about), "of": str(held.version)}
        # What there was of an older one goes. The words about a value stay, they name the one that they mean.
        before = {one for one in held.notes if one.partition(".")[0] in _SHAPES}
        broken = [one for one in held.notes if one.startswith(BROKEN)]
        newest = sorted(broken, key=lambda one: held.notes[one], reverse=True)
        new |= dict.fromkeys({*before, *newest[_BROKEN_MOST:]} - new.keys())
        self.say(held.name, new)

    def say(self, name: str, notes: Mapping[str, str | None]) -> bool:
        """Into the metadata of an entry. Says whether there is one."""
        body: Row = {"custom_metadata": dict(notes)}
        path = f"vault/metadata/open/{quote(name)}"
        return self._ask("PATCH", path, body, why=f"{SAID}note") is not None

    def gone(self, name: str) -> None:
        """With every version."""
        self._ask("DELETE", f"vault/metadata/open/{quote(name)}", why=f"{SAID}taken out")  # fmt: skip

    def note_out(self, names: list[str], ids: list[str]) -> None:
        """Written down before something is taken out, because after that nobody can tell it from what was never there."""
        now = self.get(OUT, why=f"{SAID}look")
        rows = [{"names": names, "ids": ids, "at": int(time.time()), "by": [*self._me[:3]]}, *self._outs(now)]  # fmt: skip
        body = {"options": {"cas": now.version}, "data": {"out": rows[:_OUT_MOST]}}
        self._ask("POST", f"vault/data/open/{OUT}", body, why=f"{SAID}taken out")

    def out(self) -> list[Row]:
        """What was taken out, the newest first: under which names, which values, when and by whom."""
        return self._outs(self.get(OUT, why=f"{SAID}look"))

    def _outs(self, held: Held) -> list[Row]:
        return cast(list[Row], cast(Row, held.values).get("out") or [])

    # ---- What the server has beside them ---------------------------------------------------------------------------------

    def log(self, name: str) -> Row:
        said = self._ask("GET", f"vault/data/log/{name}", why=f"{SAID}look")
        return cast(Row, said["data"].get("data") or {}) if said else {}


def _notes(about: Row) -> dict[str, str | None]:
    """A line of metadata has room for 512 bytes, and none may be empty. What is longer goes on in the next one."""
    lines: dict[str, str | None] = {}
    for key, value in about.items():
        text = value if key in _TEXTS else json.dumps(value, ensure_ascii=False)
        part, n = "", 0
        for sign in str(text):
            if len((part + sign).encode()) > _NOTE:
                lines[f"{key}.{n}" if n else key], part, n = part, "", n + 1
            part += sign
        if part:
            lines[f"{key}.{n}" if n else key] = part
    return lines


def _about(notes: Mapping[str, str]) -> Row:
    about: Row = {}
    for key in _SHAPES:
        text = line = notes.get(key, "")
        n = 1
        # A line goes on only if it is full. Else the next one is left from a longer text, by somebody who wrote at the same time.
        while (more := notes.get(f"{key}.{n}")) and len((line + more[0]).encode()) > _NOTE:  # fmt: skip
            text, line, n = text + more, more, n + 1
        with suppress(ValueError):
            about[key] = text if key in _TEXTS else json.loads(text)
    return _sound(about)


def _sound(said: object) -> Row:
    """What is said of an entry, or nothing if it isn't whole. A person can have typed something else there in the server's own
    page, and one entry must not stop all the others."""
    row = cast(Row, said) if isinstance(said, dict) else {}
    if not all(isinstance(row.get(one), shape) for one, shape in _SHAPES.items()):
        return {}
    texts = [it for one, shape in _SHAPES.items() if shape is list for it in row[one]]
    good = row["kind"] in KINDS and len(row["by"]) == 3
    good = good and all(isinstance(it, str) for it in texts)
    good = good and all(isinstance(it, bool) for it in row["fields"].values())
    return {one: row[one] for one in _SHAPES} if good else {}
