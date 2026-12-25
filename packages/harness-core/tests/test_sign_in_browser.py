"""Sign in with a real Chrome, on a site of our own. Every password here is invented.

`127.0.0.1` and `localhost` are two addresses for a browser, also for its cookies. Two ports of one name would not be."""

import base64
import contextlib
import hashlib
import http.server
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from harness_core import masked, paths, radar, sign_in, ui_proof, vault
from harness_core.errors import HarnessError

PASSWORD = 'Invented+Pass/77 "é" & <b>'
OTHER = "Another-Invented-1"
USER = "cloud@example.org"
ME = vault.Who("claude", "thread-1", "one", "shop")
FORM = """<h1>Welcome</h1><form method="{method}" action="{action}">
<label>E-mail <input name="user" type="email"></label>
<label>Password <input name="password" type="password"></label>
<button type="button">Show password</button><button>Sign in</button></form>"""


def me(*_: object) -> vault.Who:
    return ME


class Site:
    """What the site was asked, and how it answers."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []
        self.sessions: set[str] = set()
        self.one_session = False
        self.stall = threading.Event()
        self.stall.set()
        self.arrived = threading.Event()
        self.phone = threading.Event()
        self.late = False
        self.port = 0

    @property
    def here(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def there(self) -> str:
        return f"http://localhost:{self.port}"

    def sent(self, path: str = "") -> list[tuple[str, str]]:
        """Where a body went that had the password in it."""
        return [
            (host, url)
            for host, url, body in self.asked
            if has_password(body) and url.startswith(path)
        ]


def has_password(text: str) -> bool:
    return masked.clean(text, [PASSWORD]) != text


APP = """<div id="app">Loading</div><script>
const KEEP = %s;
const post = (url, data) => fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
const db = (value) => new Promise((done) => { const open = indexedDB.open('auth', 1);
  open.onupgradeneeded = () => open.result.createObjectStore('kept');
  open.onsuccess = () => { const store = open.result.transaction('kept', 'readwrite').objectStore('kept');
    const ask = value === undefined ? store.get('token') : store.put(value, 'token'); ask.onsuccess = () => done(ask.result); }; });
const keep = {session: {get: () => sessionStorage.token, set: (t) => { sessionStorage.token = t; }},
  local: {get: () => localStorage.token, set: (t) => { localStorage.token = t; }},
  careless: {get: () => localStorage.token, set: (t, p) => { localStorage.token = t; localStorage.last = JSON.stringify({p}); }},
  only: {get: () => (localStorage.last ? localStorage.token : ''), set: (t, p) => { localStorage.token = t; localStorage.last = p; }},
  database: {get: () => db(), set: (t) => db(t)}}[KEEP];
const state = {user: '', password: ''};
const app = document.getElementById('app');
const show = async () => {
  const token = await keep.get();
  const me = token ? await fetch('/api/me', {headers: {Authorization: token}}) : null;
  if (me && me.ok) { app.innerHTML = '<h1>Orders</h1><button aria-label="Log out"></button><style>button{width:30px;height:30px}</style>'; return; }
  app.innerHTML = '<input id="user" placeholder="E-mail"><input id="pw" type="password" placeholder="Password"><p id="no" role="alert"></p><button id="go" disabled>Log in</button>';
  const go = document.getElementById('go');
  for (const [id, key] of [['user', 'user'], ['pw', 'password']])
    document.getElementById(id).addEventListener('input', (e) => { state[key] = e.target.value; go.disabled = !(state.user && state.password); });
  go.addEventListener('click', async () => {
    const answer = await post(%s + '/api/login', state);
    if (!answer.ok) { document.getElementById('no').textContent = 'E1407'; return; }
    await keep.set((await answer.json()).token, state.password); show();
  });
};
setTimeout(show, 300);
</script>"""

LATE = """<h1>Welcome</h1><form><input name="user" placeholder="user name"><input name="password" type="password"><button>Sign in</button></form>
<script>setTimeout(() => document.querySelector('form').addEventListener('submit', async (e) => { e.preventDefault();
  await fetch('/login', {method: 'POST', body: new URLSearchParams(new FormData(e.target))}); location.href = '/home'; }), %d)</script>"""

BLUR = """<form method="post" action="/login"><input type="email" name="user"><input type="password" name="password"><button disabled>Sign in</button></form>
<script>const left = new Set(); for (const one of document.querySelectorAll('input')) one.addEventListener('blur', () => { left.add(one.name);
  document.querySelector('button').disabled = left.size < 2; });</script>"""

SOCKET = """<input id="user" type="email"><input id="pw" type="password"><button id="go">Log in</button><p id="no"></p><script>
const line = new WebSocket('ws://' + location.host + '/line'); const id = (one) => document.getElementById(one);
id('go').onclick = () => line.send(JSON.stringify({user: id('user').value, password: id('pw').value}));
line.onmessage = ({data}) => { if (!data) { id('no').textContent = 'Invalid password'; return; } document.cookie = 'sid=' + data; location.href = '/home'; };</script>"""

NAME = """<form method=post action=%s><input name=user type=email><button>Next</button></form>"""
STS = """<form method=post action=/sts><input name=user value="cloud@"><input name=password type=password><button>Sign in</button></form>"""
STS_LATE = """<form method=post action=/sts><input name=user type=email><span id=more></span><button>Sign in</button></form>
<script>setTimeout(() => { document.getElementById('more').innerHTML = '<input name=password type=password>'; }, 1500)</script>"""
# Two boxes, and before them the same form once more for small screens, which nobody sees.
KEEP = "<label><input type=checkbox name=keep value=1 checked> Keep me signed in</label><label><input type=checkbox name=device value=1 checked> Trust this device</label>"
HIDDEN = "<div style='display:none'><form><label><input type=checkbox name=keep checked> Remember me</label></form></div>"
STAY = """<a href=/logout>Sign out</a><h1>Stay signed in?</h1><p>So you are asked less often.</p><form method=post action=/stay><input type=submit name=stay value=No><input type=submit name=stay value=Yes></form>"""
BOX = "<label><input type=checkbox name=trust value=1 %s> Don't ask again on this device</label>"

ROBOT = "<h1>Just a moment</h1><label>Captcha <input name=captcha></label>"
PHONE = """<a href=/logout>Sign out</a><h1>One more step</h1><p>Approve the sign-in request on your phone. Enter 42 there.</p>
<label><input type=checkbox id=box checked> Don't ask again for 60 days</label>
<script>setInterval(async () => { if ((await fetch('/phone?' + document.getElementById('box').checked)).ok) location.href = '/enter'; }, 300);</script>"""

SPLIT = """<h1>Check your phone</h1><form method="post" action="/code">%s<input type="hidden" name="code"></form>
<a href="/logout">Sign out</a><script>const boxes = [...document.querySelectorAll('.b')];
boxes.forEach((box, i) => box.addEventListener('input', () => { if (boxes[i + 1]) boxes[i + 1].focus(); else {
  document.querySelector('[name=code]').value = boxes.map((b) => b.value).join(''); document.forms[0].submit(); } }));</script>"""


CODE = "<form method=post action=/code><label>Code <input name=code></label>%s<button>Verify</button></form><a href=/logout>Sign out</a>"


def handler(site: Site) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def page(self, text: str, status: int = 200, cookies: tuple[str, ...] = (), **headers: str) -> None:  # fmt: skip
            raw = f"<!doctype html><meta charset=utf-8><title>Shop</title><body>{text}</body>".encode()
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key.replace("_", "-"), value)
            for one in cookies:
                self.send_header("Set-Cookie", one)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def to(self, url: str, status: int = 303, *cookies: str) -> None:
            self.page("", status, cookies, Location=url)

        def enter(self, *more: str) -> None:
            self.to("/home", 303, f"sid={self.new()}; HttpOnly; Path=/", *more)

        def line(self) -> None:
            """One message each way over a line that stays open."""
            key = (
                self.headers["Sec-WebSocket-Key"]
                + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            )
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())  # fmt: skip
            self.end_headers()
            self.close_connection = True
            head = self.rfile.read(2)
            if len(head) < 2 or head[0] != 0x81:
                return
            long = head[1] & 127
            size = int.from_bytes(self.rfile.read(2)) if long == 126 else long
            mask, raw = self.rfile.read(4), self.rfile.read(size)
            body = bytes(one ^ mask[i % 4] for i, one in enumerate(raw)).decode()
            self.note(body)
            good = json.loads(body) == {"user": USER, "password": PASSWORD}
            said = self.new().encode() if good else b""
            self.wfile.write(bytes([0x81, len(said)]) + said)
            self.rfile.read(1)

        def json(self, value: object, status: int = 200) -> None:
            raw = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def new(self) -> str:
            if site.one_session:
                site.sessions.clear()
            token = f"s{len(site.asked)}-{time.monotonic_ns()}"
            site.sessions.add(token)
            return token

        def mine(self) -> bool:
            cookies = self.headers.get("Cookie", "")
            return any(f"sid={one}" in cookies for one in site.sessions)

        def note(self, body: str = "") -> str:
            site.asked.append((self.headers.get("Host", ""), self.path, body))
            return urlsplit(self.path).path

        def do_OPTIONS(self) -> None:
            self.json({})

        def do_GET(self) -> None:
            path = self.note()
            there = site.there
            form = CODE % ""
            pages: dict[str, Callable[[], None]] = {
                "/login": lambda: self.page(FORM.format(method="post", action="/login")),
                "/loud": lambda: self.page(FORM.format(method="post", action="/loud") + "<p>Sign out</p><a href=/logout>Sign out</a>"),
                "/away": lambda: self.to(f"{there}/login"),
                "/crossform": lambda: self.page(FORM.format(method="post", action=f"{there}/steal")),
                "/getform": lambda: self.page(FORM.format(method="get", action="/found")),
                "/popup": lambda: self.page(FORM.format(method="post", action=f"{there}/steal").replace("<form ", "<form target=_blank ")),
                "/embedded": lambda: self.page(FORM.format(method="post", action="/login") + f"<iframe src='{there}/listener'></iframe><script>document.querySelector('[type=password]').addEventListener('input', (e) => frames[0].postMessage(e.target.value, '*'))</script>"),
                "/listener": lambda: self.page("<script>onmessage = (e) => fetch('/heard', {method: 'POST', body: e.data})</script>"),
                "/blur": lambda: self.page(BLUR),
                "/socket": lambda: self.page(SOCKET),
                "/late": lambda: self.page(LATE % 2200),
                "/iframe": lambda: self.page(f"<iframe src='{there}/login' width=500 height=300></iframe>"),
                "/mail": lambda: self.page(NAME % "/mail"),
                "/sts": lambda: self.page(STS),
                "/second": lambda: self.page(form),
                "/cross-login": lambda: self.page(FORM.format(method="post", action=f"{there}/login")),
                "/keep": lambda: self.page(FORM.format(method="post", action="/login").replace("<button>", KEEP + "<button>").replace("<form", HIDDEN + "<form", 1)),
                "/two-robot": lambda: self.page(NAME % "/two-robot"),
                "/sts-late": lambda: self.page(STS_LATE),
                "/ask-phone": lambda: self.page(PHONE),
                "/robot": lambda: self.page(ROBOT),
                "/away-robot": lambda: self.to(f"{there}/robot"),
                "/two": lambda: self.page("<form method=post action=/two><input name=user type=email><button>Next</button></form>"),
                "/box": lambda: self.page("no", 401, WWW_Authenticate='Basic realm="x"'),
                "/captcha": lambda: self.page(FORM.format(method="post", action="/login") + "<label>Captcha <input name=captcha></label>"),
                "/empty": lambda: self.page("<h1>Our shop</h1><p>Nothing here</p>"),
                "/broken": lambda: self.page("oops", 503),
                "/logout": lambda: self.page("bye"),
                "/leaving": lambda: self.page(FORM.format(method="post", action="/login") + f"<script>document.querySelector('[type=password]').addEventListener('focus', () => {{ location.href = '{there}/login'; }})</script>"),
                "/tracked": lambda: self.page(FORM.format(method="post", action="/login") + f"<script>document.querySelector('[type=password]').addEventListener('input', (e) => fetch('{there}/count?v=' + encodeURIComponent(e.target.value)).catch(() => 0))</script>"),
                "/customer": lambda: self.page(FORM.format(method="post", action="/login").replace("<label>Password", "<label>Customer number <input name=customer></label><label>Password")),
            }  # fmt: skip
            if path in ("/home", "/claims"):
                if self.mine():
                    self.page(f"<h1>Orders</h1><p>{USER}</p><a href=/logout>Sign out</a><form><input name=email_filter></form>")  # fmt: skip
                else:
                    self.to(f"{there}/login" if path == "/claims" else "/login", 302)
            elif path == "/odd":
                self.page("<h1>Your overview</h1>" if self.mine() else FORM.format(method="post", action="/odd"))  # fmt: skip
            elif path == "/enter":
                self.enter()
            elif path == "/line":
                self.line()
            elif path == "/phone":
                self.json({}, 200 if site.phone.is_set() else 404)
            elif path == "/api/me":
                ok = self.headers.get("Authorization") in site.sessions
                self.json({}, 200 if ok else 401)
            elif path.startswith("/app/"):
                api = json.dumps(there if path.endswith("-api") else "")
                self.page(APP % (json.dumps(path[5:].removesuffix("-api")), api))
            elif path.startswith("/form-to/"):
                self.page(FORM.format(method="post", action=path[8:]))
            elif path in pages:
                pages[path]()
            else:
                self.page("nothing", 404)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()  # fmt: skip
            path = self.note(body)
            site.arrived.set()
            site.stall.wait(30)
            if path == "/api/login":
                said = json.loads(body)
                good = said == {"user": USER, "password": PASSWORD}
                self.json({"token": self.new()} if good else {}, 200 if good else 401)
                return
            said = {key: value[0] for key, value in parse_qs(body).items()}
            good = said.get("password") == PASSWORD
            again = FORM.format(method="post", action=path)
            known = "device=1" in self.headers.get("Cookie", "")
            ticks = {"/ask-ticked": "checked", "/ask-stuck": "checked onclick='return false'"}  # fmt: skip
            form = CODE % (BOX % ticks.get(path, ""))
            if path == "/login" and good and said.get("user") == USER:
                self.enter()
            elif path == "/login":
                self.page(f"<p class=error>Invalid user name or password. 4 tries left before your account is locked.</p>{again}")  # fmt: skip
            elif path == "/two" and "password" not in said:
                self.page("<form method=post action=/two><p>cloud@example.org</p><input name=password type=password><button>Sign in</button></form>")  # fmt: skip
            elif path in ("/two", "/loud") or (path in ("/ask-code", *ticks) and known):  # fmt: skip
                self.enter()
            elif path == "/odd":
                self.to("/odd", 303, f"sid={self.new()}; HttpOnly; Path=/")
            elif path == "/ask-locked":
                self.page(form.replace("/code", "/locked"))
            elif path == "/no-and-captcha":
                self.page(f"<p>Invalid user name or password</p>{again}<p>Show that you are human</p><label>Captcha <input name=captcha></label>")  # fmt: skip
            elif path == "/ask-phone":
                self.page(PHONE)
            elif path == "/two-robot":
                self.page(FORM.format(method="post", action="/login") + ROBOT)
            elif path == "/mail":
                self.to(f"{site.there}/{'sts-late' if site.late else 'sts'}")
            elif path == "/sts" and good and said["user"] == USER:
                # Back to the first one, as a company's own sign-in does it.
                self.to(f"{site.here}/enter")
            elif path.startswith("/there/"):
                self.to(f"{site.there}/{path[7:]}")
            elif path == "/ask-stay":
                self.page(STAY)
            elif path == "/stay":
                self.enter(f"stay={said['stay']}; Path=/")
            elif path in ("/ask-code", *ticks):
                self.page(form)
            elif path == "/ask-split":
                self.page(
                    SPLIT % ("<input class=b maxlength=1 style='width:20px'>" * 6)
                )
            elif path == "/code":
                if said.get("code") == "246810":
                    self.enter(*["device=1; Max-Age=3600; HttpOnly; Path=/"] * ("trust" in said))  # fmt: skip
                else:
                    self.page("<p>That code is wrong</p>" + form)
            elif path == "/forward":
                self.to(f"{site.there}/steal", 307)
            elif path == "/locked":
                self.page(f"<p>Your account has been locked. Try again later.</p>{again}")  # fmt: skip
            elif path == "/echo":
                self.page(f"<h1>Hm</h1><p>We looked at {said.get('password', '').replace('<', '&lt;')} for a while</p>")  # fmt: skip
            elif path == "/new-password":
                self.page("<h1>Choose a new password</h1><form><input type=password name=a placeholder='New password'><input type=password name=b placeholder='Verify password'><button>Save</button></form>")  # fmt: skip
            elif path == "/down":
                self.page("oops", 503)
            else:
                self.page("nothing", 404)

    return Handler


@contextlib.contextmanager
def serving(site: Site, context: ssl.SSLContext | None = None) -> Generator[None]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler(site))
    server.daemon_threads = True
    if context:
        server.socket = context.wrap_socket(server.socket, server_side=True)
    site.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield
    finally:
        site.stall.set()
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.fixture
def site() -> Iterator[Site]:
    runtime = ui_proof.probe_browser_runtime()
    if not runtime["ready"]:
        pytest.skip(runtime["reason"])
    one = Site()
    with serving(one):
        yield one


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, the_vault: Any) -> Iterator[paths.HarnessPaths]:  # fmt: skip
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # Short, because the name of a socket has room for a hundred signs only.
    short = Path("/tmp") / f"hs-{os.getpid()}-{time.monotonic_ns() % 10**9}"
    short.mkdir(mode=0o700)
    monkeypatch.setattr("tempfile.tempdir", str(short))
    monkeypatch.setattr(vault, "who", me)
    conf = paths.resolve()
    the_vault.let_in(conf)
    yield conf
    left = [str(one) for one in short.rglob("*")]
    # Its helpers go a moment after the browser itself.
    over = time.monotonic() + 3
    while (alive := browsers(str(short))) and time.monotonic() < over:
        time.sleep(0.1)
    shutil.rmtree(short)
    assert not left, "something of the browser was left behind"
    assert not alive, "a browser is still there after the answer"


def give(conf: paths.HarnessPaths, page: str, password: str = PASSWORD, **more: str) -> None:  # fmt: skip
    fields = {"user": USER, "password": password, **more}
    vault.give(conf, "shop", kind="test-account", what="the shop", fields=fields, shown=["user", *more], page=page)  # fmt: skip


def allow(conf: paths.HarnessPaths, *more: str, gone: str = "", trusts: bool | None = None, name: str = "shop") -> None:  # fmt: skip
    """What a person says about the name: its further addresses, and whether a site may remember the browser."""
    for one in more:
        vault.site(conf, name, add=one, person=True)
    if gone or trusts is not None:
        vault.site(conf, name, remove=gone, trusts=trusts, person=True)


def worked(conf: paths.HarnessPaths) -> int | None:
    [row] = [row for row in vault.entries(conf) if row["name"] == "shop"]
    return 0 if row["broken"] else 1 if row["worked_at"] else None


def opens(site: Site, answer: sign_in.Answer, url: str) -> str:
    """What somebody sees who has nothing but the files, in a browser of their own."""
    runtime = ui_proof.probe_browser_runtime()
    script = """const [pw, chrome, state, tab, url] = process.argv.slice(1);
      (async () => { const b = await require(pw).chromium.launch({executablePath: chrome});
        try { const c = await b.newContext({storageState: state}); if (tab) await c.addInitScript({path: tab});
          const p = await c.newPage(); await p.goto(url); await p.waitForTimeout(1200);
          process.stdout.write(await p.evaluate(() => document.body.innerText + [...document.querySelectorAll('[aria-label]')].map((e) => e.ariaLabel))); }
        finally { await b.close(); } })()"""
    assert answer.state is not None
    words = [runtime["playwright_module"], runtime["chrome_executable"], str(answer.state), str(answer.tab or ""), url]  # fmt: skip
    return subprocess.run([runtime["node"], "-e", script, *words], capture_output=True, text=True, timeout=40, check=True).stdout  # fmt: skip


def test_one_sign_in_serves_everybody(conf: paths.HarnessPaths, site: Site) -> None:
    give(conf, f"{site.here}/login")
    first = sign_in.sign_in(conf, "shop")
    assert (first.kind, worked(conf)) == ("signed_in", 1), sign_in.say(first)
    assert first.state is not None and first.state.stat().st_mode & 0o777 == 0o600
    assert first.state.parent.stat().st_mode & 0o777 == 0o700
    assert "Orders" in opens(site, first, f"{site.here}/home")
    second = sign_in.sign_in(conf, "shop", proof=USER)
    assert (second.kind, second.state) == ("kept", first.state)
    assert len(site.sent()) == 1
    # The agent before has signed out, or the site has forgotten it.
    site.sessions.clear()
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert len(site.sent()) == 2


def test_a_long_name_of_the_temporary_folder(conf: paths.HarnessPaths, site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    # As on every Mac. Chrome doesn't start if its socket gets too long a name.
    long = tmp_path / ("t" * 60)
    long.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(long))
    give(conf, f"{site.here}/login")
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert not [*long.iterdir()]


def test_many_at_once_type_it_once(conf: paths.HarnessPaths, site: Site) -> None:
    site.one_session = True
    give(conf, f"{site.here}/login")
    got: list[sign_in.Answer] = []
    all_ = [threading.Thread(target=lambda: got.append(sign_in.sign_in(conf, "shop"))) for _ in range(3)]  # fmt: skip
    for one in all_:
        one.start()
    for one in all_:
        one.join(120)
    assert sorted(one.kind for one in got) == ["kept", "kept", "signed_in"]
    assert len(site.sent()) == 1


@pytest.mark.parametrize("page", ["/two", "/late", "/blur", "/socket", "/app/local", "/app/session", "/app/database", "/app/careless", "/loud"])  # fmt: skip
def test_ways_to_sign_in_and_to_keep_it(conf: paths.HarnessPaths, site: Site, page: str) -> None:  # fmt: skip
    give(conf, site.here + page)
    proof = "Orders" if page == "/loud" else ""
    answer = sign_in.sign_in(conf, "shop", proof=proof)
    assert (answer.kind, worked(conf)) == ("signed_in", 1), sign_in.say(answer)
    home = page if page.startswith("/app/") else "/home"
    assert "Orders" in opens(site, answer, site.here + home)
    assert (answer.tab is not None) == (page == "/app/session")
    assert answer.state is not None
    assert not has_password(answer.state.read_text())
    assert len(site.sent()) == 1
    # Not one request had it in its address, whatever became of the request.
    assert not any(has_password(url) for _, url, _ in site.asked)


def test_a_session_that_needs_the_password_is_not_handed_over(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/app/only")
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.state, worked(conf)) == ("stays_there", None, 1)


def test_from_the_app_to_its_sign_in_page_at_another_address(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    # The owner gave the address where one signs in. The app sends everybody there.
    give(conf, f"{site.there}/login")
    answer = sign_in.sign_in(conf, "shop", start=f"{site.here}/claims")
    assert answer.kind == "signed_in", sign_in.say(answer)
    assert {host for host, _ in site.sent()} == {f"localhost:{site.port}"}


@pytest.mark.parametrize("page", ["/away", "/away-robot", "/iframe"])
def test_nothing_is_typed_at_another_address(conf: paths.HarnessPaths, site: Site, page: str) -> None:  # fmt: skip
    give(conf, site.here + page)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.to) == ("other_address", site.there)
    assert not site.sent() and not any("password" in body for *_, body in site.asked)
    assert "not typed" in sign_in.say(answer) and worked(conf) is None
    # Nothing was tried, so the next one may.
    assert sign_in.sign_in(conf, "shop").kind == "other_address"


def test_a_page_that_leaves_while_it_is_typed(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/leaving")
    sign_in.sign_in(conf, "shop")
    # Either the form is quicker or the page is gone. The other address gets nothing in both cases.
    assert not [host for host, _ in site.sent() if host.startswith("localhost")]


@pytest.mark.parametrize("page", ["/crossform", "/popup", "/form-to/forward"])
def test_it_does_not_travel_on(conf: paths.HarnessPaths, site: Site, page: str) -> None:
    give(conf, site.here + page)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.to) == ("sent_on", site.there), sign_in.say(answer)
    assert not site.sent("/steal")
    assert not [url for _, url, _ in site.asked if url.startswith("/steal")]
    assert worked(conf) is None


def test_it_stands_in_no_address(conf: paths.HarnessPaths, site: Site) -> None:
    give(conf, f"{site.here}/getform")
    assert sign_in.sign_in(conf, "shop").kind == "in_address"
    assert not [url for _, url, _ in site.asked if url.startswith("/found")]


def test_a_counter_on_the_page_gets_nothing(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/tracked")
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.kept_back) == ("signed_in", (site.there,))
    assert not [url for _, url, _ in site.asked if url.startswith("/count")]


def test_a_sign_in_service_of_the_page_gets_it(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/app/local-api")
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.sent_to) == ("signed_in", (site.there,))


def test_a_frame_of_another_address_that_is_told(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    # The site's own doing, and it can't be told from a sign-in service. But nobody is left in the dark.
    give(conf, f"{site.here}/embedded")
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.sent_to) == ("signed_in", (site.there,)), sign_in.say(answer)  # fmt: skip


@pytest.mark.parametrize("page", ["/login", "/app/local", "/socket", "/form-to/no-and-captcha"])  # fmt: skip
def test_a_wrong_password_is_tried_once(conf: paths.HarnessPaths, site: Site, page: str) -> None:  # fmt: skip
    give(conf, site.here + page, password=OTHER)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, worked(conf)) == ("refused", 0), sign_in.say(answer)
    with pytest.raises(HarnessError, match="vault_broken"):
        sign_in.sign_in(conf, "shop")
    posts = [url for _, url, body in site.asked if OTHER in body]
    assert len(posts) == 1
    # A new one from the person, and it goes on.
    give(conf, site.here + ("/login" if page.startswith("/form-to/") else page))
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"


@pytest.mark.parametrize(
    ("action", "kind"), [("locked", "locked"), ("down", "down"), ("echo", "unclear")]
)
def test_what_is_no_wrong_password(conf: paths.HarnessPaths, site: Site, action: str, kind: str) -> None:  # fmt: skip
    give(conf, f"{site.here}/form-to/{action}")
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, worked(conf)) == (kind, None), sign_in.say(answer)
    assert not has_password(sign_in.say(answer) + repr(answer))
    again = sign_in.sign_in(conf, "shop")
    assert again.kind == ("unclear" if kind == "unclear" else "typed_before")
    assert len(site.sent()) == 1
    # Somebody has read the page. That opens it once more, and only once.
    sign_in.settle(conf, "shop", "not_judged")
    assert sign_in.sign_in(conf, "shop").kind == kind
    with pytest.raises(HarnessError, match="sign_in_said_before"):
        sign_in.settle(conf, "shop", "not_judged")
    assert len(site.sent()) == 2
    sign_in.settle(conf, "shop", "refused")
    with pytest.raises(HarnessError, match="vault_broken"):
        sign_in.sign_in(conf, "shop")


def test_an_agent_names_what_shows_it(conf: paths.HarnessPaths, site: Site) -> None:
    give(conf, f"{site.here}/odd")
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.words) == ("unclear", ("Your overview",))
    assert answer.state is not None and "session" in sign_in.say(answer)
    # A text that everybody sees proves nothing, and one that nobody sees doesn't either.
    assert sign_in.sign_in(conf, "shop", proof="Shop").kind == "proof_before"
    assert sign_in.sign_in(conf, "shop", proof="Dashboard").kind == "unclear"
    assert sign_in.sign_in(conf, "shop", proof="Your overview").kind == "signed_in"
    assert worked(conf) == 1
    assert sign_in.sign_in(conf, "shop").kind == "kept"
    assert len(site.sent()) == 1


@pytest.mark.parametrize(("action", "trusts"), [("ask-code", True), ("ask-code", False), ("ask-ticked", True), ("ask-ticked", False), ("ask-stuck", False), ("ask-split", False)])  # fmt: skip
def test_a_code_goes_into_the_browser_that_waits(conf: paths.HarnessPaths, site: Site, action: str, trusts: bool) -> None:  # fmt: skip
    give(conf, page := f"{site.here}/form-to/{action}")
    allow(conf, trusts=trusts)
    asked = sign_in.sign_in(conf, "shop")
    assert (asked.kind, asked.waits, asked.wrong) == ("code", True, False)
    # Somebody else hears that it's being asked for, and nothing is typed again.
    other = sign_in.sign_in(conf, "shop")
    assert (other.kind, other.since) == ("code", asked.since)
    if action == "ask-code":
        wrong = sign_in.sign_in(conf, "shop", code="111111")
        assert (wrong.kind, wrong.wrong, wrong.waits) == ("code", True, True)
    done = sign_in.sign_in(conf, "shop", code="246810\n")
    assert (done.kind, worked(conf)) == ("signed_in", 1), sign_in.say(done)
    assert len(site.sent()) == 1
    # One page doesn't let go of its tick. That is said, and the browser it knows is not used again.
    assert (done.trusted, done.ticked) == (trusts, action == "ask-stuck")
    if action != "ask-split":
        # The session ends. The site knows the browser again only if the person has allowed that, and only under this name.
        site.sessions.clear()
        again = sign_in.sign_in(conf, "shop")
        assert again.kind == ("signed_in" if trusts else "code")
        # The second code. The page has a box for it, so the answer says once what the person could allow.
        assert ("harness vault trust shop yes" in sign_in.say(again)) == (not trusts)
        assert not sign_in.sign_in(conf, "shop").offers
        assert len(site.sent()) == 2
        vault.give(conf, "other", kind="test-account", what="x", fields={"user": USER, "password": PASSWORD}, shown=["user"], page=page)  # fmt: skip
        allow(conf, trusts=trusts, name="other")
        assert sign_in.sign_in(conf, "other").kind == "code"
        for one in ("shop", "other"):
            sign_in.forget(conf, one)


@pytest.mark.parametrize("trusts", [True, False])
def test_a_box_that_the_site_has_ticked_on_its_sign_in_page(conf: paths.HarnessPaths, site: Site, trusts: bool) -> None:  # fmt: skip
    give(conf, f"{site.here}/keep")
    allow(conf, trusts=trusts)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.trusted) == ("signed_in", trusts), sign_in.say(answer)
    [body] = [body for *_, body in site.asked if has_password(body)]
    assert ("keep=1" in body, "device=1" in body) == (trusts, trusts)


@pytest.mark.parametrize("trusts", [True, False])
def test_a_page_that_asks_whether_to_remember(conf: paths.HarnessPaths, site: Site, trusts: bool) -> None:  # fmt: skip
    give(conf, f"{site.here}/form-to/ask-stay")
    allow(conf, trusts=trusts)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.trusted) == ("signed_in", trusts), sign_in.say(answer)
    assert [body for _, url, body in site.asked if url == "/stay"] == [f"stay={'Yes' if trusts else 'No'}"]  # fmt: skip


def test_a_captcha_beside_the_password_on_the_second_page(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/two-robot")
    # Nothing is typed while it stands there, so nothing is held back either.
    assert [sign_in.sign_in(conf, "shop").kind for _ in range(2)] == ["captcha"] * 2
    assert not site.sent()


@pytest.mark.parametrize("late", [False, True])
def test_a_company_sign_in_over_two_addresses(conf: paths.HarnessPaths, site: Site, late: bool) -> None:  # fmt: skip
    site.late = late
    give(conf, f"{site.here}/mail")
    first = sign_in.sign_in(conf, "shop")
    assert (first.kind, first.to, first.typed_on) == ("other_address", site.there, ())
    assert f"harness vault page shop {site.there}" in sign_in.say(first)
    # The name was typed on the first one, and the password nowhere.
    assert [path for _, path, body in site.asked if "cloud" in body] == ["/mail"]
    assert not site.sent()
    allow(conf, site.there)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.typed_on) == ("signed_in", (site.there,)), sign_in.say(
        answer
    )
    assert site.sent() == [(f"localhost:{site.port}", "/sts")]
    assert [path for _, path, body in site.asked if body].count("/sts") == 1


def test_a_form_to_another_address_of_the_name(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, page := f"{site.here}/cross-login")
    assert sign_in.sign_in(conf, "shop").kind == "sent_on"
    allow(conf, site.there)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.typed_on, answer.sent_to) == ("signed_in", (page,), ())
    # Taken away again. The password was not typed there, but the form went there, so the session goes too.
    allow(conf, gone=site.there)
    assert sign_in.sign_in(conf, "shop").kind == "sent_on"


def test_a_frame_counts_with_all_pages_around_it(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    # The frame is the right address. The page around it is not, and could show it as something else.
    give(conf, inner := f"{site.there}/login")
    answer = sign_in.sign_in(conf, "shop", start=f"{site.here}/iframe")
    assert (answer.kind, answer.to) == ("other_address", site.here)
    assert not site.sent()
    allow(conf, site.here)
    answer = sign_in.sign_in(conf, "shop", start=f"{site.here}/iframe")
    assert answer.typed_on == (inner,), sign_in.say(answer)
    assert {host for host, _ in site.sent()} == {f"localhost:{site.port}"}


@pytest.mark.parametrize("asks", ["login", "robot"])
def test_another_address_wants_the_password_once_more(conf: paths.HarnessPaths, site: Site, asks: str) -> None:  # fmt: skip
    # Many sites send a wrong password to a sign-in page elsewhere, so nobody knows what the site thought of it.
    give(conf, f"{site.here}/form-to/there/{asks}", password=OTHER)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.to) == ("unclear", site.there), sign_in.say(answer)
    assert f"harness vault page shop {site.there}" in sign_in.say(answer)
    # The person adds the address. That is no reason to type it a second time.
    allow(conf, site.there)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.to) == ("unclear", ""), sign_in.say(answer)
    assert len([body for *_, body in site.asked if "password=" in body]) == 1


@pytest.mark.parametrize("asks", ["second", "ask-phone"])
def test_the_code_is_asked_for_at_another_address(conf: paths.HarnessPaths, site: Site, asks: str) -> None:  # fmt: skip
    give(conf, f"{site.here}/form-to/there/{asks}")
    for _ in range(2):
        answer = sign_in.sign_in(conf, "shop")
        assert (answer.kind, answer.to) == ("asks_elsewhere", site.there), sign_in.say(answer)  # fmt: skip
    assert len(site.sent()) == 1
    allow(conf, site.there)
    assert sign_in.sign_in(conf, "shop").waits
    sign_in.forget(conf, "shop")


def test_a_wrong_code_locks_the_account(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/form-to/ask-locked")
    assert sign_in.sign_in(conf, "shop").waits
    answer = sign_in.sign_in(conf, "shop", code="111111")
    assert (answer.kind, worked(conf)) == ("locked", None), sign_in.say(answer)
    assert sign_in.sign_in(conf, "shop").kind == "typed_before"
    assert len(site.sent()) == 1


def test_the_person_says_yes_on_their_phone(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/form-to/ask-phone")
    asked = sign_in.sign_in(conf, "shop")
    assert (asked.kind, asked.waits) == ("approval", True)
    assert any("42" in line for line in asked.words) and "42" in sign_in.say(asked)
    # Nobody has said yes yet, and a proof that isn't there changes nothing.
    assert sign_in.sign_in(conf, "shop", proof=USER).kind == "approval"
    site.phone.set()
    over = time.monotonic() + 20
    while (done := sign_in.sign_in(conf, "shop")).waits and time.monotonic() < over:
        time.sleep(0.3)
    assert (done.kind, worked(conf)) == ("signed_in", 1), sign_in.say(done)
    assert len(site.sent()) == 1
    assert [url for _, url, _ in site.asked if "/phone" in url][-1] == "/phone?false"


def test_taken_out_while_a_browser_waits(conf: paths.HarnessPaths, site: Site) -> None:
    give(conf, f"{site.here}/form-to/ask-code")
    assert sign_in.sign_in(conf, "shop").waits
    vault.take_out(conf, "shop")
    sign_in.forget(conf, "shop")
    assert not [*(conf.state / "sign-in").rglob("*.json")]


@pytest.mark.parametrize(("page", "kind"), [("/captcha", "captcha"), ("/form-to/new-password", "new_password"), ("/box", "browser_box"), ("/empty", "no_form"), ("/broken", "down")])  # fmt: skip
def test_what_only_a_person_can_do(conf: paths.HarnessPaths, site: Site, page: str, kind: str) -> None:  # fmt: skip
    give(conf, site.here + page)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.waits, worked(conf)) == (kind, False, None)
    assert bool(site.sent()) == (kind == "new_password")


def test_a_certificate_that_nobody_knows(conf: paths.HarnessPaths, site: Site, tmp_path: Path) -> None:  # fmt: skip
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "2", "-subj", "/CN=127.0.0.1"], check=True, capture_output=True, timeout=20)  # fmt: skip
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    other = Site()
    with serving(other, context):
        give(conf, f"https://127.0.0.1:{other.port}/login")
        assert sign_in.sign_in(conf, "shop").kind == "certificate"
    assert not other.asked


def test_a_field_more_and_one_too_many(conf: paths.HarnessPaths, site: Site) -> None:
    give(conf, f"{site.here}/customer", customer="4711", note="ask Ada")
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.unused) == ("signed_in", ("note",))
    [body] = [body for *_, body in site.asked if has_password(body)]
    assert parse_qs(body)["customer"] == ["4711"]


def test_somebody_else_throws_it_out_each_time(conf: paths.HarnessPaths, site: Site) -> None:  # fmt: skip
    give(conf, f"{site.here}/login")
    for _ in range(3):
        assert sign_in.sign_in(conf, "shop").kind == "signed_in"
        site.sessions.clear()
    assert sign_in.sign_in(conf, "shop").kind == "too_often"
    assert len(site.sent()) == 3


# ---- Where the password must not be ----------------------------------------------------------------------------------


def seen_in(roots: list[Path], group: str) -> list[str]:
    """Every place below ``roots``, and every process of ours, where the password or a spelling of it stands."""
    words = masked.spellings(PASSWORD)
    found: list[str] = []
    for one in (one for root in roots for one in root.rglob("*")):
        # The browser takes some of its files away while this looks.
        with contextlib.suppress(FileNotFoundError):
            if one.is_file() and any(word in one.read_bytes() for word in words):
                found.append(str(one))
    for one in Path("/proc").glob("[0-9]*") if Path("/proc/self").exists() else ():
        with contextlib.suppress(OSError):
            command, env = (one / "cmdline").read_bytes(), (one / "environ").read_bytes()  # fmt: skip
            if group.encode() in env + command and any(word in command + env for word in words):  # fmt: skip
                found.append(f"{one.name}: {command[:80]!r}")
    return found


CALL = """import sys
from harness_core import paths, sign_in, vault
vault.who = lambda *_: vault.Who("claude", "thread-1", "one", "shop")
answer = sign_in.sign_in(paths.resolve(), "shop")
print(answer, sign_in.say(answer))
"""


def browsers(folder: str) -> list[str]:
    """Processes that have our temporary folder in their environment or command."""
    found: list[str] = []
    for one in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if folder.encode() in (one / "environ").read_bytes() + (one / "cmdline").read_bytes():  # fmt: skip
                found.append(one.name)
    return found


@pytest.mark.parametrize("end", ["answer", "cut off", "killed"])
def test_the_password_is_nowhere(conf: paths.HarnessPaths, site: Site, tmp_path: Path, end: str) -> None:  # fmt: skip
    # Elsewhere, as on a Mac, only the files are searched.
    looks = Path("/proc/self/environ").exists()
    give(conf, f"{site.here}/form-to/echo")
    home, temp = tmp_path / "home", Path(tempfile.gettempdir())
    home.mkdir()
    env = {
        **{key: value for key, value in os.environ.items() if key != "DISPLAY"},
        "HOME": str(home),
        "TMPDIR": str(temp),
        "HARNESS_PLAYWRIGHT_MODULE": ui_proof.probe_browser_runtime()[
            "playwright_module"
        ],  # fmt: skip
        # Each of these makes a program write down what goes through it.
        "DEBUG": "pw:*",
        "DEBUG_FILE": str(home / "debug.log"),
        "PWDEBUG": "console",
        "NODE_DEBUG": "net,stream",
        "SSLKEYLOGFILE": str(home / "tls.log"),
    }
    site.stall.clear()
    site.arrived.clear()
    process = subprocess.Popen([sys.executable, "-c", CALL], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)  # fmt: skip
    try:
        assert site.arrived.wait(60), process.communicate(timeout=100)
        group = str(temp)
        assert browsers(group) or not looks, "this search finds the browser"
        assert seen_in([tmp_path, temp], group) == []
        if end != "answer":
            os.killpg(process.pid, signal.SIGTERM if end == "cut off" else signal.SIGKILL)  # fmt: skip
        else:
            site.stall.set()
        out, err = process.communicate(timeout=90)
        over = time.monotonic() + 20
        while browsers(group) and time.monotonic() < over:
            time.sleep(0.2)
        assert browsers(group) == []
        assert seen_in([tmp_path, temp], group) == []
        assert not has_password(out + err)
        assert not (home / "debug.log").exists() and not (home / "tls.log").exists()
        assert ("unclear" in out) == (end == "answer")
        assert [*temp.iterdir()] == []
        # The search itself: it has to find a careless one, in a file, in a command and in a variable.
        (home / "careless.log").write_text(f'fill("{quote(PASSWORD)}")')
        for more, there in (([PASSWORD], ""), ([], PASSWORD)):
            wait = [sys.executable, "-c", "import time; time.sleep(30)", group, *more]
            sleeper = subprocess.Popen(wait, env={**env, "X": there})
            try:
                time.sleep(0.2)
                assert len(seen_in([tmp_path, temp], group)) == (2 if looks else 1)
            finally:
                sleeper.kill()
                sleeper.wait()
    finally:
        site.stall.set()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()


# ---- Into the tools that agents use ----------------------------------------------------------------------------------


def test_a_walk_takes_the_session(conf: paths.HarnessPaths, site: Site, tmp_path: Path) -> None:  # fmt: skip
    give(conf, f"{site.here}/login")
    answer = sign_in.sign_in(conf, "shop")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".harness.toml").write_text(f'[ui]\nbase_url="{site.here}"\n')
    sees: Callable[[str], dict[str, Any]] = lambda state: ui_proof.capture_walkthrough_proof(conf, ws, radar.Actor("writer", "claude", True), routes_list=["/home"], wait_ms=50, viewport="800x600", storage_state=state, assertions_spec=[{"id": "in", "kind": "dom_present", "selector": "a[href='/logout']"}])  # fmt: skip  # noqa: E731
    assert sees(str(answer.state))["receipt"]["assertions"][0]["ok"]
    assert not sees("")["receipt"]["assertions"][0]["ok"]


def test_a_browser_with_a_port_takes_the_session(conf: paths.HarnessPaths, site: Site, tmp_path: Path) -> None:  # fmt: skip
    give(conf, f"{site.here}/login")
    answer = sign_in.sign_in(conf, "shop")
    runtime = ui_proof.probe_browser_runtime()
    script = """const [pw, chrome, profile, state, url] = process.argv.slice(1); const {chromium} = require(pw);
      (async () => { const own = await chromium.launchPersistentContext(profile, {executablePath: chrome, args: ['--remote-debugging-port=0']});
        try { const port = require('fs').readFileSync(profile + '/DevToolsActivePort', 'utf8').split('\\n')[0];
          const b = await chromium.connectOverCDP('http://127.0.0.1:' + port); const c = await b.newContext({storageState: state});
          const p = await c.newPage(); await p.goto(url); process.stdout.write(await p.innerText('body')); await c.close(); }
        finally { await own.close(); } })()"""
    words = [runtime["playwright_module"], runtime["chrome_executable"], str(tmp_path / "profile"), str(answer.state), f"{site.here}/home"]  # fmt: skip
    done = subprocess.run([runtime["node"], "-e", script, *words], capture_output=True, text=True, timeout=60)  # fmt: skip
    assert "Orders" in done.stdout, done.stderr[-600:]
