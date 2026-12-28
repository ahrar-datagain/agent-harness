"""Sign in with a name of the vault, and hand the session over. The password is typed by us and seen by nobody.

`sign_in` asks the vault each time, also when it only hands out a session that is kept. Then it looks whether that session
still works, and signs in anew only if not. What it gives back is an `Answer`: a session that has been proven, or what is
missing. `say` puts it into words.

**One try.** Once a password was sent and nobody can tell what the site thought of it, it isn't typed again until somebody
has looked (`settle`) or a day is over. So no account is locked by agents that try it one after the other.

The browser itself is driven by `_sign_in.cjs`. It gets the password over a pipe. No picture, video or trace is made.

A name can have several addresses, and a person has given each of them. The password is typed on one of those or nowhere.

A session is a secret too: whoever has the file is signed in. It lies in the harness's state, for its own user only and for
this one name. It goes when the name is taken out of the vault or has a new value, when an address is taken away on which
the password was typed, and when the person no longer wants the site to remember this browser.
"""

import contextlib
import hashlib
import json
import os
import selectors
import shlex
import socket
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Generator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, cast
from urllib.parse import urlsplit

from harness_core import files, fs, host, masked, paths, ui_proof, vault, vault_list
from harness_core.errors import HarnessError
from harness_core.processes import finish_group

__all__ = ["ERRORS", "Answer", "Settings", "forget", "say", "settings", "settle", "sign_in"]  # fmt: skip

type Doc = dict[str, Any]

RUN_S: Final = 140
"""One run of the browser, from its start to an answer."""
WAIT_S: Final = 1800
"""How long a browser stays for a person."""
QUEUE_S: Final = 180
CLOSE_S: Final = 14
"""For a browser to close and to take its files along. It gives up at ten itself."""
DAY_S: Final = 86_400
SOON_S: Final = 900
"""After a site was down, or said that there were too many tries."""
OFTEN: Final = (3, 600)
"""So many sign-ins in so many seconds, and something throws the session out again and again."""
_FORM: Final = 1
_FOLDER: Final = "harness-sign-in-"
_RUNNER: Final = Path(__file__).with_name("_sign_in.cjs")
_USER: Final = ("user", "username", "email", "login")
# What the browser needs of our own environment. Everything else stays out, because one variable is enough to make
# Playwright, Node or Chrome write down all that is typed or sent.
_ENV: Final = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)


@dataclass(frozen=True)
class Answer:
    name: str
    kind: str
    """One of the keys of `_SAYS`."""
    state: Path | None = None
    """The session, as Playwright's `storageState` file."""
    tab: Path | None = None
    """A script for sites that keep a part of it in one tab only. Goes into `add_init_script` of the new context."""
    at: str = ""
    """The page where the proof was seen, or where it ended. Without what stands behind the `?`."""
    to: str = ""
    """The other address, where one was in the way."""
    words: tuple[str, ...] = ()
    """What the page said, without the values."""
    typed_on: tuple[str, ...] = ()
    """On which of the addresses of this name the password was typed just now."""
    trusted: bool = False
    """The site was told to remember this browser, because the person has said yes to that."""
    ticked: bool = False
    """The person hasn't said yes, but the page's box for it could not be cleared."""
    offers: bool = False
    """The site has asked for a code before, and would ask less often if the person allowed it to remember this browser."""
    sent_to: tuple[str, ...] = ()
    """Other addresses to which the page's own script sent the password."""
    kept_back: tuple[str, ...] = ()
    """Other addresses that would have got it and did not."""
    unused: tuple[str, ...] = ()
    """Fields of the entry for which the page has no place."""
    until: float = 0
    since: float = 0
    seen_at: str = ""
    """Where a person can see the browser from elsewhere."""
    wrong: bool = False

    @property
    def ok(self) -> bool:
        return self.kind in ("signed_in", "kept")

    @property
    def waits(self) -> bool:
        """A browser is open and goes on as soon as a person has done their part."""
        return self.kind in ("code", "approval", "captcha", "new_password") and self.until > 0  # fmt: skip


# ---- Settings ---------------------------------------------------------------------------------------------------------


class Settings(NamedTuple):
    screen: str = ""
    """An X display of this machine on which every sign-in may be seen, such as ``:99``."""
    seen_at: str = ""
    """The address where a person sees that screen from elsewhere."""


def settings(conf: paths.HarnessPaths) -> Settings:
    """A file of its own, because an older harness refuses the whole `host.toml` for one part that it does not know."""
    try:
        said = tomllib.loads((host.read(conf.sign_in_toml) or b"").decode())
    except HarnessError, ValueError:
        raise HarnessError("sign_in_settings") from None
    if not all(k in Settings._fields and isinstance(v, str) for k, v in said.items()):
        raise HarnessError("sign_in_settings")
    return Settings(**said)


def _has_screen(chosen: Settings) -> bool:
    if chosen.screen:
        return True
    if paths.current_platform() == "darwin":
        # Over ssh a window would open for nobody.
        return "SSH_CONNECTION" not in os.environ
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


# ---- What is kept for a name ------------------------------------------------------------------------------------------


class _Place:
    """The folder of one name. Whoever changes it holds its lock."""

    def __init__(self, conf: paths.HarnessPaths, name: str) -> None:
        self.name = name
        key = hashlib.sha256(name.encode()).hexdigest()[:24]
        self.path = conf.state / "sign-in" / key
        self.state, self.tab = self.path / "session.json", self.path / "tab.js"

    @contextlib.contextmanager
    def held(self, conf: paths.HarnessPaths, wait_s: float = 0) -> Generator[None]:
        conf.ensure_state_dir(self.path)
        try:
            wait_s = wait_s or QUEUE_S
            with files.exclusive_lock(self.path / "lock", timeout_s=wait_s):
                yield
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise
            raise HarnessError("sign_in_busy") from None

    def read(self) -> Doc:
        found = files.read_state(self.path / "kept.json")
        # Of another version of the harness: not ours to read, and a new sign-in is no harm.
        if not isinstance(found, dict) or found.get("form") != _FORM:
            return {}
        return cast(Doc, found)

    def write(self, kept: Doc) -> None:
        said = json.dumps({**kept, "form": _FORM, "name": self.name}, sort_keys=True)
        files.atomic_write(self.path / "kept.json", said.encode())

    def keep(self, got: Doc) -> None:
        files.atomic_write(self.state, json.dumps(got["state"]).encode())
        if got.get("tab"):
            files.atomic_write(self.tab, str(got["tab"]).encode())
        else:
            self._remove(self.tab)

    def drop_session(self) -> None:
        self._remove(self.state, self.tab)

    def empty(self) -> bool:
        """Everything but the lock, which others may be waiting for. Says whether there was a session."""
        had = self.state.exists()
        waits = self.read().get("waits")
        if waits:
            _close(waits)
        self._remove(self.state, self.tab, self.path / "kept.json")
        return had

    def _remove(self, *all_: Path) -> None:
        with fs.SafeDir.open(self.path, root=self.path) as folder:
            for one in all_:
                info = folder.info(one.name)
                if info is not None:
                    folder.remove_file(one.name, info)

    def drop_all_but_marks(self, kept: Doc) -> Doc:
        """What came of a sign-in goes. What is known about the password itself still holds."""
        self.empty()
        kept = {key: kept[key] for key in ("version", "typed", "ins", "codes") if key in kept}  # fmt: skip
        self.write(kept)
        return kept


def forget(conf: paths.HarnessPaths, name: str, *, wait_s: float = 0) -> bool:
    """The name is out of the vault, or means another account now. Says whether a session was here. ``wait_s`` is for whoever
    can't wait as long as a sign-in may take."""
    place = _Place(conf, name)
    if not place.path.exists():
        return False
    with place.held(conf, wait_s):
        return place.empty()


def look_again(conf: paths.HarnessPaths, name: str, *, wait_s: float = 0) -> bool:
    """An address or the yes was perhaps taken back. If so, its session goes and a browser that waits is closed. A sign-in
    that is running looks by itself at its end. Says whether something went."""
    place = _Place(conf, name)
    if not place.path.exists():
        return False
    with place.held(conf, wait_s):
        kept = place.read()
        if not kept:
            # Only the lock, or of another version of the harness: then no sign-in would hand it out.
            return place.empty()
        # If nobody says what holds now, the session goes too: the next sign-in brings another one.
        with contextlib.suppress(HarnessError):
            if not _taken_back(kept, vault.site(conf, name)):
                return False
        place.drop_all_but_marks(kept)
        return True


# ---- The browser ------------------------------------------------------------------------------------------------------


def _remove_folder(folder: Path) -> None:
    """One that `_start` has made. A browser that has just ended can still be writing its last files."""
    for _ in range(5):
        with contextlib.suppress(OSError, HarnessError):
            with fs.SafeDir.open(folder.parent, root=folder.parent) as above:
                info = above.info(folder.name, directory=True)
                if info is not None:
                    above.remove_tree(folder.name, info)
                return
        time.sleep(0.3)


def _temporary() -> Path:
    """Chrome puts a socket below it, and a Mac takes no more than 103 signs for the name of one. Its own temporary folder
    is too long for that already."""
    usual, short = Path(tempfile.gettempdir()), Path("/tmp")
    return short if len(str(usual)) > 32 and os.access(short, os.W_OK) else usual


def _sweep() -> None:
    """Of a machine that went off in the middle of a sign-in. The browser's files in there can hold a session."""
    for folder in _temporary().glob(f"{_FOLDER}*"):
        with contextlib.suppress(OSError):
            info = folder.lstat()
            if info.st_uid == os.getuid() and time.time() - info.st_mtime > 2 * WAIT_S:
                with socket.socket(socket.AF_UNIX) as line:
                    if line.connect_ex(str(folder / "s")):
                        _remove_folder(folder)


def _line(process: subprocess.Popen[bytes], seconds: float) -> Doc | None:
    """The first line it says. None if it ended or took too long without one."""
    assert process.stdout is not None
    out, text, over = process.stdout.fileno(), bytearray(), time.monotonic() + seconds
    with selectors.DefaultSelector() as ready:
        ready.register(out, selectors.EVENT_READ)
        while (left := over - time.monotonic()) > 0:
            if not ready.select(left):
                break
            part = os.read(out, 1 << 16)
            if not part:
                break
            text += part
            if b"\n" in part:
                return cast(Doc, json.loads(bytes(text).split(b"\n", 1)[0]))
    return None


def _environment(chosen: Settings, folder: Path) -> dict[str, str]:
    env = {key: os.environ[key] for key in _ENV if key in os.environ}
    if chosen.screen:
        env["DISPLAY"] = chosen.screen
        env.pop("WAYLAND_DISPLAY", None)
    return {**env, "TMPDIR": str(folder)}


def _start(chosen: Settings, what: Doc, *, window: bool) -> Doc:
    """One run. If its answer says that a person is needed, the browser is left open, and `folder` says where to find it."""
    found = ui_proof.probe_browser_runtime()
    if not found["ready"]:
        lacks = [
            word
            for word, key in (
                ("Node.js", "node"),
                ("Playwright", "playwright_module"),
                ("Chrome", "chrome_executable"),
            )
            if not found[key]
        ]
        raise HarnessError("sign_in_no_browser", detail={"lacks": "-".join(lacks)})
    _sweep()
    folder = Path(tempfile.mkdtemp(prefix=_FOLDER, dir=_temporary())).resolve()
    told = {
        **what,
        "playwright": found["playwright_module"],
        "chrome": found["chrome_executable"],
        "no_sandbox": os.environ.get("HARNESS_CHROME_NO_SANDBOX", "").strip() == "1",
        "headed": bool(chosen.screen) or window,
        "folder": str(folder),
        "run_s": RUN_S,
        "wait_s": WAIT_S,
    }
    # The shell starts it and is gone, so a browser that waits for a person is nobody's child here. No memory of it is
    # written to a disk if it breaks. A program in the background gets no input by itself, so it's handed over.
    script = 'ulimit -c 0; exec 3<&0; "$@" <&3 3<&- &'
    process = subprocess.Popen(
        ["/bin/sh", "-c", script, "sh", found["node"], str(_RUNNER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_environment(chosen, folder),
        cwd=folder,
        start_new_session=True,
    )
    got: Doc | None = None
    try:
        assert process.stdin is not None and process.stdout is not None
        with contextlib.suppress(BrokenPipeError):
            process.stdin.write(json.dumps(told).encode() + b"\n")
            process.stdin.flush()
        got = _line(process, RUN_S + 15)
        if got is None:
            # It ended without a word. Whether the password was on its way by then, nobody knows.
            got = {"kind": "broke", "tried": what["do"] == "sign-in"}
        if not got.get("waits"):
            _until_it_ends(process, CLOSE_S)
        return {**got, "folder": str(folder)}
    finally:
        for pipe in (process.stdin, process.stdout):
            with contextlib.suppress(OSError):
                cast(Any, pipe).close()
        if got is None or not got.get("waits"):
            finish_group(process)
            _remove_folder(folder)
        else:
            process.wait(5)


def _until_it_ends(process: subprocess.Popen[bytes], seconds: float) -> None:
    """It closes its browser first, which is why it isn't stopped at once."""
    assert process.stdout is not None
    over = time.monotonic() + seconds
    with selectors.DefaultSelector() as ready:
        ready.register(process.stdout, selectors.EVENT_READ)
        while (left := over - time.monotonic()) > 0 and ready.select(left):
            if not os.read(process.stdout.fileno(), 1 << 16):
                return


def _ask(waits: Doc, message: Doc, seconds: float) -> Doc | None:
    """The browser that waits for a person. None if it is gone."""
    with socket.socket(socket.AF_UNIX) as line:
        line.settimeout(seconds)
        try:
            line.connect(str(Path(waits["folder"]) / "s"))
            line.sendall(json.dumps(message).encode())
            line.shutdown(socket.SHUT_WR)
            text = b"".join(iter(lambda: line.recv(1 << 16), b""))
        except OSError:
            return None
    return cast(Doc, json.loads(text)) if text.endswith(b"\n") else None


def _close(waits: Doc) -> None:
    _ask(waits, {"close": True}, 5)
    folder = Path(waits["folder"])
    over = time.monotonic() + CLOSE_S
    while folder.exists() and time.monotonic() < over:
        time.sleep(0.1)
    if folder.exists():
        _remove_folder(folder)


# ---- Signing in -------------------------------------------------------------------------------------------------------


def _values(entry: vault.Entry) -> Doc:
    """What goes into which field. Of the hidden ones only the password is typed."""
    fields, hidden = entry.fields, entry.hidden
    secret = "password" if "password" in fields else "".join(hidden[:1])
    if not secret or (secret != "password" and len(hidden) != 1):
        raise HarnessError("sign_in_no_password")
    if not entry.pages:
        raise HarnessError("sign_in_no_page")
    user = next((one for one in _USER if one in fields and one != secret), "")
    others = {k: v for k, v in fields.items() if k not in (secret, user, *hidden)}
    return {
        "pages": [*entry.pages],
        "trusts": entry.trusts,
        "password": fields[secret],
        "user": fields.get(user, ""),
        "others": others,
    }


def sign_in(
    conf: paths.HarnessPaths,
    name: str,
    *,
    start: str = "",
    proof: str = "",
    code: str = "",
    window: bool = False,
) -> Answer:
    """A signed-in session for ``name``.

    ``start`` is where to begin, if the site sends one on to its sign-in page from there. ``proof`` is a text that only
    somebody sees who is signed in. Without it a way to sign out has to be there. ``code`` is for a browser that waits
    for one. ``window`` opens a window, for a person who sits at this machine."""
    if start:
        start = ui_proof.validate_http_url(start, field="start")
    place, code = _Place(conf, name), code.strip()
    # The vault is asked only when it's our turn. Whoever waited could otherwise go on with what no longer holds: a
    # password that was refused in the meantime, or an address that was taken back.
    with place.held(conf):
        try:
            with vault.using(conf, name, what=vault_list.SIGN_IN) as entry:
                told = {**_values(entry), "start": start, "proof": proof}
                hide = [entry.fields[one] for one in entry.hidden]
                kept = place.read()
                if kept and kept.get("version") != entry.version:
                    place.empty()
                    kept = {}
                elif _taken_back(kept, entry):
                    kept = place.drop_all_but_marks(kept)
                work = _Work(conf, place, entry, kept, window, hide + [code] * bool(code))  # fmt: skip
                answer = work.answer(told, code=code)
                if (answer.state or answer.waits) and _taken_back_since(conf, place):
                    place.drop_all_but_marks(place.read())
                    return Answer(name, "taken_back")
                return answer
        except HarnessError as exc:
            if exc.code == "vault_unknown":
                place.empty()
            raise


def _taken_back_since(conf: paths.HarnessPaths, place: _Place) -> bool:
    """Whoever takes something back waits only a moment for a sign-in that is running. So it is looked at once more while the
    folder is still ours, and after that they find it free."""
    try:
        return _taken_back(place.read(), vault.site(conf, place.name))
    except HarnessError as exc:
        if exc.code == "vault_unknown":
            raise
        return False


def _taken_back(kept: Doc, entry: vault.Entry | vault.Site) -> bool:
    """Whether a session is there, or a browser waits, that the person would not allow any more."""
    # Any of them, because the name, a code or a form can have gone to one where the password was not typed.
    gone = {*map(_origin, kept.get("pages", []))} - {*map(_origin, entry.pages)}
    trusts = kept.get("trusted", False) or kept.get("waits", {}).get("trusts", False)
    return bool(gone) or (trusts and not entry.trusts)


def _origin(page: str) -> tuple[str, str]:
    at = urlsplit(page)
    return at.scheme, at.netloc.lower()


@dataclass
class _Work:
    conf: paths.HarnessPaths
    place: _Place
    entry: vault.Entry
    kept: Doc
    window: bool
    hide: list[str] = field(repr=False)

    def answer(self, told: Doc, *, code: str) -> Answer:
        chosen = settings(self.conf)
        if self.window and not _has_screen(chosen):
            raise HarnessError("sign_in_no_screen")
        self.kept.setdefault("version", self.entry.version)
        if waits := self.kept.get("waits"):
            message = {"code": code, "proof": told["proof"]}
            got = _ask(waits, message, RUN_S + 15)
            if got is None or not got.get("waits"):
                _close(waits)
            if got is not None:
                return self._done(got, chosen, first=False)
            del self.kept["waits"]
        if code:
            self.place.write(self.kept)
            return Answer(self.place.name, "nobody_waits")
        if self.place.state.exists():
            still = self._kept_one(told, chosen) if "home" in self.kept else None
            if still is not None:
                return still
            self._remember_device()
            self.place.drop_session()
        now, typed = time.time(), self.kept.get("typed")
        if (more := self.kept.get("asks_elsewhere")) and more["until"] > now and [*map(_origin, more["pages"])] == [*map(_origin, told["pages"])]:  # fmt: skip
            # It would end in the same place, and each time the site could send the person a new code.
            return self._as(more, "asks_elsewhere")
        # With a captcha in the way the site has most likely not looked at it. A person with a window gets one more try.
        solves = self.window and typed and typed["why"] == "captcha" and not typed.get("window")  # fmt: skip
        if typed and self._held() and not solves:
            if typed["why"] == "refused":
                return Answer(self.place.name, "refused", words=tuple(typed["words"]))
            said: Doc = {"since": typed["at"], "until": typed["until"], "words": tuple(typed["words"])}  # fmt: skip
            return Answer(self.place.name, "typed_before", **said)
        often, seconds = OFTEN
        recent = [at for at in self.kept.get("ins", []) if now - at < seconds]
        if len(recent) >= often:
            return Answer(self.place.name, "too_often", since=recent[0], until=recent[0] + seconds)  # fmt: skip
        what = {**told, "do": "sign-in", "device": self.kept.get("device", [])}
        got = _start(chosen, what, window=self.window)
        self.kept["pages"] = told["pages"]
        return self._done(got, chosen)

    def _held(self) -> bool:
        return self.kept.get("typed", {}).get("until", 0) > time.time()

    def _remember_device(self) -> None:
        """The session is dead, but a site that was told to remember this browser doesn't ask for a code again. Only then,
        because what is left of an old session can also be in the way of a new one."""
        if self.kept.get("trusted"):
            state = json.loads(files.read_bytes(self.place.state) or b"{}")
            now, cookies = time.time(), state.get("cookies", [])
            self.kept["device"] = [one for one in cookies if one["expires"] > now] or self.kept.get("device", [])  # fmt: skip
            self.place.write(self.kept)

    def _kept_one(self, told: Doc, chosen: Settings) -> Answer | None:
        """The session that is there, if it works. None if a new one is needed."""
        kept, proven = self.kept, self.kept.get("proven", False)
        if not proven and not told["proof"]:
            return self._as(kept["unclear"], "unclear") if self._held() else None
        look = {
            "do": "check",
            "pages": told["pages"],
            "home": kept["home"],
            "proof": told["proof"] or kept["proof"],
            "state": json.loads(files.read_bytes(self.place.state) or b"{}"),
            "tab": (files.read_bytes(self.place.tab) or b"").decode(),
            # A text that also stands there without a session proves nothing.
            "control": not proven or told["proof"] not in ("", kept["proof"]),
        }
        got = _start(chosen, look, window=False)
        if got["kind"] == "kept":
            self.place.keep(got)
            kept["proof"] = look["proof"]
            if proven:
                self.place.write(kept)
            else:
                self._worked()
            return self._as(got, "kept" if proven else "signed_in")
        if got["kind"] != "dead":
            # The site or the browser is in trouble. That says nothing about the session.
            return self._as(got, got["kind"])
        if not proven:
            still = {**kept["unclear"], "words": got["words"]}
            return self._as(still, "unclear") if self._held() else None
        if told["proof"] not in ("", kept["proof"]):
            # Perhaps only the new text is wrong. Asked again with the one that has worked before.
            return self._kept_one({**told, "proof": ""}, chosen)
        return None

    def _worked(self) -> None:
        """Written down here first. The machine with the vault can be gone by now, and the session is there all the same."""
        self.kept.pop("typed", None)
        self.kept.pop("unclear", None)
        self.kept["proven"] = True
        self.kept["ins"] = [*self.kept.get("ins", []), time.time()][-10:]
        self.place.write(self.kept)
        with contextlib.suppress(HarnessError):
            self.entry.worked(True)

    def _sent(self, got: Doc, kind: str) -> None:
        """The password was typed, and what the site thought of it is open."""
        now, before = time.time(), self.kept.get("typed", {})
        again = before.get("again", 0) if now - before.get("at", 0) < DAY_S else 0
        self.kept["typed"] = {
            "at": now,
            "until": now + (SOON_S if kind in ("down", "locked") else DAY_S),
            "why": kind,
            "window": self.window,
            "again": again,
            "words": self._plain(got)["words"],
        }

    def _done(self, got: Doc, chosen: Settings, *, first: bool = True) -> Answer:
        """Writes down what came of a sign-in, for the vault and for whoever comes next."""
        kind, kept, now = str(got["kind"]), self.kept, time.time()
        kept["trusted"] = bool(got.get("trusted")) or kept.get("trusted", False)
        if got.get("waits"):
            if first:
                trusts = self.entry.trusts
                kept["waits"] = {"folder": got["folder"], "since": now, "trusts": trusts}  # fmt: skip
            # Said once, the second time. The person may not want it, and nobody should ask them each time.
            kept["codes"] = kept.get("codes", 0) + (first and kind == "code")
            offers = first and kept["codes"] == 2 and bool(got.get("offers")) and not self.entry.trusts  # fmt: skip
            if got.get("tried") and kind == "captcha":
                self._sent(got, kind)
            self.place.write(kept)
            answer = self._as(got, kind)
            return replace(answer, since=kept["waits"]["since"], seen_at=chosen.seen_at, offers=offers)  # fmt: skip
        kept.pop("waits", None)
        kept.pop("asks_elsewhere", None)
        if kind in ("signed_in", "unclear") and got.get("state"):
            self.place.keep(got)
            kept |= {"home": got["home"], "proven": False}
            kept["proof"] = str(got.get("proof", ""))
        if kind in ("signed_in", "stays_there"):
            self._worked()
            return self._as(got, kind)
        if kind == "unclear":
            kept["unclear"] = self._plain(got)
        # An account can also be locked by a wrong code, long after the password was taken.
        if got.get("tried") or kind in ("unclear", "locked"):
            self._sent(got, kind)
        if kind == "asks_elsewhere":
            pages = [*self.entry.pages]
            kept["asks_elsewhere"] = {**self._plain(got), "until": now + DAY_S, "pages": pages}  # fmt: skip
        if kind in ("no_form", "proof_before") and "device" in kept:
            # Perhaps the site takes what it still knows for a session, and never shows its sign-in.
            kept["device"] = []
        self.place.write(kept)
        if kind == "refused":
            # The mark that was just written stays: it also holds if the vault can't be told.
            self.entry.worked(False)
        return self._as(got, kind)

    def _plain(self, got: Doc) -> Doc:
        """Without the values, because a page can say back what was typed into it. And without signs that nobody sees: they
        could steer a terminal, or stand in the middle of a value."""

        def one(text: object) -> str:
            seen = "".join(sign for sign in str(text) if sign.isprintable())
            return masked.clean(seen, self.hide)

        plain: Doc = {key: one(got.get(key) or "") for key in ("at", "to")}
        for key in ("words", "typed_on", "sent_to", "kept_back", "unused"):
            plain[key] = [one(line) for line in got.get(key) or ()]
        return plain

    def _as(self, got: Mapping[str, Any], kind: str) -> Answer:
        said = self._plain(dict(got))
        there = kind in ("signed_in", "kept", "unclear") and self.place.state.exists()
        # The person may have added it since.
        added = _origin(said["to"]) in map(_origin, self.entry.pages)
        return Answer(
            self.place.name,
            kind if kind in _SAYS else "broke",
            state=self.place.state if there else None,
            tab=self.place.tab if there and self.place.tab.exists() else None,
            at=said["at"],
            to="" if kind == "unclear" and added else said["to"],
            words=tuple(said["words"]),
            typed_on=tuple(said["typed_on"]),
            trusted=bool(got.get("trusted")),
            ticked=bool(got.get("ticked")),
            sent_to=tuple(said["sent_to"]),
            kept_back=tuple(said["kept_back"]),
            unused=tuple(said["unused"]),
            until=float(got.get("until") or 0),
            wrong=bool(got.get("wrong")),
        )


def settle(
    conf: paths.HarnessPaths, name: str, verdict: Literal["refused", "not_judged"]
) -> None:
    """Somebody has read what the page said after a sign-in whose end we couldn't tell.

    ``refused``: the site said that it's wrong. Nobody gets it again until the person gives a new one.
    ``not_judged``: the site never looked at it, so it may be typed once more. That counts once a day."""
    place = _Place(conf, name)
    with place.held(conf):
        with vault.using(conf, name, what=f"{vault_list.SIGN_IN}, said what the page answered") as entry:  # fmt: skip
            kept = place.read()
            typed = kept.get("typed")
            if not typed or kept["version"] != entry.version:
                raise HarnessError("sign_in_nothing_open")
            if verdict == "refused":
                entry.worked(False)
                kept["typed"] = {**typed, "why": "refused", "until": time.time() + DAY_S}  # fmt: skip
                place.drop_all_but_marks(kept)
                return
            if typed["again"]:
                raise HarnessError("sign_in_said_before")
            place.drop_session()
            kept.pop("unclear", None)
            place.write({**kept, "typed": {**typed, "until": 0, "again": 1}})


# ---- In words ---------------------------------------------------------------------------------------------------------

ERRORS: Final[dict[str, str]] = {
    "sign_in_busy": "Somebody else is signing in with this name just now and has been for three minutes. Try again in a moment.",
    "sign_in_no_browser": "This machine lacks {lacks}, so nobody can sign in from here. Do it on a machine that has it.",
    "sign_in_no_page": "The vault has no address for this name, so nobody can know where the password belongs. It has to be given with its page.",
    "sign_in_no_password": "There is no password under this name, or there are several hidden values and none is called password.",
    "sign_in_no_screen": "This machine has no screen, so a window would open for nobody. Do it on a machine where somebody can see one.",
    "sign_in_nothing_open": "There is no sign-in of this name whose end is open.",
    "sign_in_said_before": "That was said once today already, and the site still gave no clear answer. The person who gave the password has to look.",
    "sign_in_settings": "The file sign-in.toml with the harness's settings is not right. It takes `screen` and `seen_at`, both as text.",
}  # fmt: skip
"""What the errors of this module mean, for whoever prints them."""

_UNTYPED: Final = "The password was not typed."
_ASK: Final = (
    "Only the person can say whether the site really signs in there: a page that only looks like the site leads there too."
    " This adds the address, and tells an agent how to ask them:"
)
_SAYS: Final[dict[str, str]] = {
    "signed_in": "Signed in as {name}. Seen at {at}.",
    "kept": "Signed in as {name}, with the session that was there. Seen at {at}.",
    "code": "The site asks for a code. Ask the person for it on a private card, and pass on the file. The password isn't needed again.",
    "approval": "The site waits until the person says yes to this sign-in on their phone. Tell them now, with the number if the page"
    " shows one. If the page shows that one is signed in already, name a text that proves it.",
    "captcha": "The site asks for proof that a person is there.",
    "new_password": "The site wants a new password before it goes on. The person has to choose one and give it to the vault.",
    "refused": "The site refused the password. Nobody gets it again until the person has given a new one. Tell them once.",
    "locked": "The site says that the account is locked, or that there were too many tries. That is no wrong password. Don't try it elsewhere either.",
    "unclear": "The password was typed, and nobody can tell from the page whether it worked. Look for yourself with the session. Then say"
    " which text shows that one is signed in, or that the page refused it, or that it never looked at it.",
    "typed_before": "This password was typed and the answer of the site is still open, so it isn't typed again. Somebody has to say"
    " what the page meant: refused, or not judged.",
    "too_often": "Three sign-ins in ten minutes, and the session was gone each time. Most likely somebody else signs in with the same"
    " account, and the site allows only one. Agree with them, or take another account.",
    "stays_there": "The password is right, but the site keeps the session in a way that can't be handed over.",
    "taken_back": "While this sign-in ran, a person took back an address or the yes to being remembered. So nothing of it was"
    " kept. Sign in again.",
    "other_address": f"The page leads to {{to}}, which is no address of this name. {_UNTYPED}",
    "asks_elsewhere": "The site took the password, and now {to} asks for more. That is no address of this name.",
    "sent_on": "The page would have sent the password on to {to}, which is not the address that the person gave. That was stopped.",
    "in_address": "The page would have put the password into the address, where logs keep it. That was stopped.",
    "no_form": f"There is nothing to sign in with at {{at}}. {_UNTYPED} Name the page where it is, with `start`.",
    "no_password_field": f"The page took the name and shows no field for a password. {_UNTYPED}",
    "proof_before": "That text stands there without signing in too, so it proves nothing. Take one that only somebody sees who is signed in.",
    "certificate": f"The certificate of {{to}} is not valid, so nobody knows whose page it is. {_UNTYPED}",
    "unreachable": f"{{to}} can't be reached. {_UNTYPED}",
    "down": "The site is there but in trouble. That says nothing about the password.",
    "browser_box": "The site asks in a box of the browser itself. A session can't hold that. Give the name to a command instead.",
    "stuck": "The page didn't react to the sign-in button, and nothing was sent.",
    "nobody_waits": "No browser waits for a code any more. Sign in again, and the site sends a new one.",
    "closed_by_hand": "The browser was closed before the end.",
    "over": "Nobody came in time, so the browser was closed.",
    "slow": "It took too long.",
    "no_browser": "Chrome didn't start.",
    "broke": "The sign-in broke off. What was typed is in no message.",
}  # fmt: skip


def _clock(at: float) -> str:
    from harness_core import words

    return words.told_at(at, "%H:%M")


def _can_be_added(to: str) -> bool:
    try:
        return bool(vault_list.checked_page(to))
    except HarnessError:
        return False


def say(answer: Answer) -> str:
    """For the agent: what it has, or what is missing and who can do it."""
    lines = [_SAYS[answer.kind].format(name=answer.name, at=answer.at, to=answer.to)]
    if answer.kind == "unclear" and answer.to:
        lines.append(f"It ended at {answer.to}, which is no address of this name and wants more there. Perhaps the password was wrong.")  # fmt: skip
    if answer.kind in ("other_address", "asks_elsewhere") or (answer.kind == "unclear" and answer.to):  # fmt: skip
        if _can_be_added(answer.to):
            # The page has chosen that name, and a name can hold signs that a shell would run.
            lines += [_ASK, f"  {shlex.join(['harness', 'vault', 'page', answer.name, answer.to])}"]  # fmt: skip
        else:
            lines.append("The vault takes only an address of its own with https, so that one can't be added.")  # fmt: skip
    if answer.kind == "code" and answer.wrong:
        lines[0] = "The site didn't take that code. Ask the person for a new one."
    if answer.waits:
        where = f" at {answer.seen_at}" if answer.seen_at else " on this machine"
        what = "waits for it" if answer.kind in ("code", "approval") else f"is open{where}"  # fmt: skip
        lines.append(f"The browser {what}, until {_clock(answer.until)} at the latest. If somebody else has asked the person since {_clock(answer.since)}, don't ask twice.")  # fmt: skip
        lines.append("When it's done, sign in with the same name again. It goes on from here.")  # fmt: skip
        if answer.offers:
            lines.append("The site would ask for a code less often if it could remember this browser. That is for the person to decide. This is said only once, and the command tells an agent how to ask them:")  # fmt: skip
            lines.append(f"  {shlex.join(['harness', 'vault', 'trust', answer.name, 'yes'])}")  # fmt: skip
    elif answer.kind in ("captcha", "new_password"):
        lines.append("Nobody can see this browser. Do it with a window, on a machine where a person sits.")  # fmt: skip
    elif answer.until:
        lines.append(f"That was at {_clock(answer.since)}. It ends by itself at {_clock(answer.until)}.")  # fmt: skip
    if answer.state:
        lines.append(f"Session: {answer.state}")
        lines.append("It is a secret like the password: use the file where it is, don't copy it, and don't sign out at the end.")  # fmt: skip
    if answer.tab:
        lines.append(f"The site keeps a part of it in the tab, so the new context also needs this script: {answer.tab}")  # fmt: skip
    if answer.words:
        lines += ["The page said:", *(f"  {line}" for line in answer.words)]
    if answer.typed_on:
        lines.append(f"The password was typed on {', '.join(answer.typed_on)}.")
    if answer.trusted:
        lines.append("The site was told to remember this browser, as the person has allowed.")  # fmt: skip
    if answer.ticked:
        lines.append("The page wants to remember this browser, and its tick couldn't be taken out. Nobody has allowed that, so nothing of it is used for the next sign-in.")  # fmt: skip
    if answer.sent_to:
        lines.append(f"The page's own script sent the password to {', '.join(answer.sent_to)}.")  # fmt: skip
    if answer.kept_back:
        lines.append(f"Kept from getting it: {', '.join(answer.kept_back)}.")
    if answer.unused:
        lines.append(f"The page has no field for: {', '.join(answer.unused)}.")
    return "\n".join(lines)
