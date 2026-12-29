'use strict';
/** One sign-in in a browser of its own, for `sign_in.py` alone. One line of JSON in, one out. */
const fs = require('fs');
const net = require('net');
const path = require('path');

const POLL = 250;
/** A busy machine takes long to close a browser. `sign_in.py` waits a little longer than this. */
const CLOSE_MS = 10000;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

/** The end of the way: an answer that nothing in here can change any more. */
class Stop extends Error {
  constructor(kind, more = {}) {
    super(kind);
    this.kind = kind;
    this.more = more;
  }
}

let given = {};
let browser = null;
let ending = false;
/** Whoever waits for the next answer, and the answer that holds until something changes. */
const asking = [];
let standing = null;
let server = null;
let clock = null;

/** What is known about the password on its way. */
const way = {
  typed: false,
  maybeSent: false,
  letThrough: false,
  requestsSince: 0,
  stopped: null,
  status: 0,
  unanswered: false,
  codeSent: false,
  passwordSeen: false,
  sentTo: new Set(),
  keptBack: new Set(),
  typedOn: new Set(),
  toldToRemember: false,
};
let code = '';


function facts() {
  const typedOn = [...way.typedOn].map((origin) => given.pages.find((page) => originOf(page) === origin));
  const trusts = Boolean(given.trusts);
  return {
    tried: way.maybeSent,
    sent_to: [...way.sentTo],
    kept_back: [...way.keptBack],
    typed_on: typedOn,
    trusted: way.toldToRemember && trusts,
    ticked: way.toldToRemember && !trusts,
  };
}

/** If a person has finished it and the agent isn't back yet, the last answer waits for them. */
function tell(said, last) {
  const whole = { ...facts(), ...said };
  standing = { whole, last };
  if (last && !asking.length) limit(given.wait_s * 1000, 'over');
  for (const reply of asking.splice(0)) reply(whole, last);
}

/** A code or a text to go by can change the answer, so whoever brings one waits for the next. */
function ask(message, reply) {
  if (message.close) {
    reply({ kind: 'closed' }, true);
    return;
  }
  if (standing && !standing.last) {
    const takes = message.code && standing.whole.kind === 'code';
    if (takes) code = message.code;
    if (message.proof) given.proof = message.proof;
    if (takes || message.proof) standing = null;
  }
  if (standing) reply(standing.whole, standing.last);
  else asking.push(reply);
}

/** The folder goes last: a browser that is just closing writes files anew, maybe with a session. */
function leave() {
  process.on('exit', () => {
    if (given.folder) fs.rmSync(given.folder, { recursive: true, force: true, maxRetries: 5 });
  });
  process.exit(0);
}

async function end() {
  if (ending) return;
  ending = true;
  setTimeout(leave, CLOSE_MS);
  if (server) server.close();
  if (browser) await browser.close().catch(() => {});
  leave();
}

/** Nothing goes on for ever, neither a page that never settles nor a wait for a person. */
function limit(ms, kind) {
  clearTimeout(clock);
  clock = setTimeout(() => {
    if (standing) end();
    else tell({ kind }, true);
  }, ms);
}

function serve() {
  if (server) return;
  server = net.createServer({ allowHalfOpen: true }, (line) => {
    let text = '';
    line.on('error', () => {});
    line.setEncoding('utf8');
    line.on('data', (part) => {
      text += part;
    });
    line.on('end', () => {
      let message;
      try {
        message = JSON.parse(text);
      } catch (_) {
        line.end();
        return;
      }
      ask(message, (whole, last) => line.end(`${JSON.stringify(whole)}\n`, () => last && end()));
    });
  });
  server.on('error', () => {});
  server.listen(path.join(given.folder, 's'));
}

/** The browser stays until a person has done it. A code or a yes on the phone needs no window. */
async function need(kind, more, done) {
  if (!['code', 'approval'].includes(kind) && !given.headed) throw new Stop(kind, more);
  const until = Date.now() + given.wait_s * 1000;
  serve();
  limit(given.wait_s * 1000, 'over');
  const said = { kind, ...more, waits: true, until: Math.floor(until / 1000) };
  tell(said, false);
  while (!(await done())) {
    if (asking.length && !code) tell(said, false);
    await sleep(2 * POLL);
  }
  standing = null;
  limit(given.run_s * 1000, 'slow');
}


/** Runs inside the page: what is there, one field or button (`find`), or the boxes (`box`). */
function look({ proof, find, want, press, origins }) {
  if (find && ![location.origin, ...Array.from(location.ancestorOrigins)].every((one) => origins.includes(one))) return null;
  const tidy = (text) => (text || '').replace(/\s+/g, ' ').trim();
  const all = (selector, root = document) => {
    const found = [...root.querySelectorAll(selector)];
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) found.push(...all(selector, el.shadowRoot));
    return found;
  };
  const shown = (el) => {
    const box = el.getBoundingClientRect();
    return box.width > 1 && box.height > 1 && el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
  };
  const said = (el) =>
    tidy(
      [el.name, el.id, el.autocomplete, el.placeholder, el.getAttribute('aria-label'), ...[...(el.labels || [])].map((l) => l.innerText)].join(' '),
    ).toLowerCase();

  const inputs = all('input').filter((el) => shown(el) && !el.disabled && !el.readOnly);
  const strong =
    /\b(otp|totp|2fa|mfa|passcode)\b|one.?time|verif|authenticat|(security|access|sms|log.?in|sign.?in|confirmation|sicherheits|einmal|best[äa]tigungs).?code|c[óo]digo de (segur|acces|confirm)|code de (s[ée]cur|connex|confirm)/;
  const single = inputs.filter((el) => el.maxLength === 1 && ['text', 'tel', 'number', 'password'].includes(el.type));
  const typing = inputs.filter((el) => ['text', 'email', 'tel', 'number'].includes(el.type) && !/captcha/.test(said(el)));
  const word = (el) => el.type === 'password' && /pass.?wor[dt]|kennwort|contrase|mot de passe|senha/.test(said(el)) && !/one.?time|\b(otp|2fa|mfa)\b|einmal/.test(said(el));
  const named = inputs.filter((el) => ['text', 'tel', 'number', 'password'].includes(el.type) && strong.test(said(el)) && !word(el));
  const onlyForSignIn = inputs.length <= 3;
  let codes = single.length >= 4 ? single : named.filter((el) => el.autocomplete === 'one-time-code' || onlyForSignIn);
  const passwords = inputs.filter((el) => el.type === 'password' && !codes.includes(el));

  const names = (el) => [tidy(el.innerText || el.value), tidy(el.getAttribute('aria-label')), tidy(el.title)];
  const leave =
    /^((sign|log)[ -]?(out|off)|abmelden|ausloggen|cerrar sesi[oó]n|(se )?d[ée]connecter|d[ée]connexion|esci|disconnetti|sair|terminar sess[aã]o|uitloggen|afmelden|logga ut|log ud|logg ut|wyloguj|odhl[aá]sit|выйти|çıkış)\b/i;
  const leaveAt = /[/_=-](sign|log)[-_]?(out|off)\b/i;
  const out =
    all('a, button, [role="button"], [role="menuitem"], input[type="submit"]').some(
      (el) => shown(el) && names(el).some((name) => name.length <= 60 && leave.test(name)),
    ) ||
    all('a[href]').some((el) => leaveAt.test(el.getAttribute('href'))) ||
    all('form[action]').some((el) => leaveAt.test(el.getAttribute('action')));

  const other = /coupon|promo|voucher|gift|discount|zip|post|country|area|product|item|invit|referr|search|filter/;
  if (!codes.length && !passwords.length && typing.length === 1 && /\bcode\b/.test(said(typing[0])) && !other.test(said(typing[0]))) codes = [typing[0]];

  const form = passwords[0] && passwords[0].form;
  let users = typing.filter((el) => !codes.includes(el) && !/search|subscri|newsletter/.test(said(el)) && (!form || el.form === form));
  if (passwords[0]) users = users.filter((el) => el.compareDocumentPosition(passwords[0]) & Node.DOCUMENT_POSITION_FOLLOWING);
  const likely = (el) =>
    /\b(username|email)\b/.test(el.autocomplete) ? 3 : el.type === 'email' ? 2 : /user|e-?mail|login|account|sign.?in|benutzer|usuario|utilisateur|\bid\b/.test(said(el)) ? 1 : 0;
  const best = users.reduce((a, b) => (a && likely(a) >= likely(b) ? a : b), null);
  const user = best && (likely(best) || passwords[0]) ? best : null;

  if (find === 'box') {
    const keeps =
      /(trust|remember|recogni[sz]e|(don.?t|do not) (ask|challenge|prompt|require)).*(device|browser|computer|machine|again|days)|(vertrau|merken).*(ger[äa]t|browser|computer)|(ger[äa]t|browser|computer).*(vertrau|merken)|nicht (mehr|erneut|wieder) (nach)?frag|confiar en este|no volver a (preguntar|pedir)|faire confiance|ne plus (me |le )*demander|remember me|(keep|stay|remain)( me)? (signed|logged).?(in|on)|(angemeldet|eingeloggt) bleiben|recordarme|recu[ée]rdame|mantener la sesi[óo]n|se souvenir|rester connect|ricordami|resta (connesso|collegato)|lembrar|manter.{0,12} (conectad|sess)|onthoud|(ingelogd|aangemeld) blijven/i;
    const near = (el) => tidy(el.parentElement ? el.parentElement.innerText : '');
    const about = (el) => [...(el.labels || [])].map((l) => l.innerText).join(' ') || el.getAttribute('aria-label') || (near(el).length <= 120 ? near(el) : '');
    const ticked = (el) => (el.type === 'checkbox' ? el.checked : el.getAttribute('aria-checked') === 'true');
    const labels = (el) => [...(el.labels || [])];
    const visible = (el) => shown(el) || labels(el).some(shown) || (!labels(el).length && Boolean(el.parentElement) && shown(el.parentElement));
    const those = all('input[type="checkbox"], [role="checkbox"], [role="switch"]').filter((el) => !el.disabled && keeps.test(tidy(about(el))));
    const counts = those.filter((el) => !want || visible(el));
    if (press) for (const el of counts) if (ticked(el) !== want) el.click();
    return { boxes: those.filter(visible).length, ticked: counts.filter(ticked).length };
  }
  const question = () => {
    const asks =
      /(trust|remember|save) (this|your) (device|browser|computer)|is this your (device|computer)|stay signed in|keep (you|me) signed in|(diesem|dieses|diesen) (ger[äa]t|browser|computer) (vertrauen|merken)|angemeldet bleiben|mantener la sesi[óo]n|rester connect/i;
    if (codes.length || passwords.length || typing.length || !asks.test(tidy(document.body && document.body.innerText))) return null;
    const buttons = all('button, input[type="submit"], input[type="button"], [role="button"]').filter(shown);
    const first = (words) => buttons.find((el) => words.test(names(el)[0] || names(el)[1]));
    const yes = first(/^(yes|trust|remember|ja|s[íi]|oui|vertrauen)(?=$|[\s,.!])/i);
    const no = first(/^(no|not now|don.?t|do not|never|skip|nein|nicht|non|ahora no|plus tard)(?=$|[\s,.!])/i);
    return yes && no ? { yes, no } : null;
  };
  if (find === 'answer') {
    const both = question();
    return both && (want ? both.yes : both.no);
  }
  if (find === 'user') return user;
  if (find === 'password') return passwords[0] || null;
  if (find === 'code') return codes[0] || null;
  if (find) return typing.find((el) => el !== user && said(el).includes(find)) || null;

  const boxes = all(
    'iframe[src*="/recaptcha/"], iframe[src*="hcaptcha.com"], iframe[src*="challenges.cloudflare.com"], iframe[src*="arkoselabs.com"], iframe[src*="funcaptcha.com"]',
  ).filter((el) => shown(el) && !/[?&#]size=invisible/.test(el.src) && !el.closest('.grecaptcha-badge'));
  const tokens = all('[name="g-recaptcha-response"], [name="h-captcha-response"], [name="cf-turnstile-response"]');
  const captcha =
    (boxes.length > 0 && !tokens.some((el) => el.value)) ||
    tokens.some((el) => el.name === 'cf-turnstile-response' && !el.value) ||
    inputs.some((el) => /captcha/.test(said(el)) && !el.value);

  const texts = [document.title, document.body ? document.body.innerText : ''];
  for (const el of all('*')) if (el.shadowRoot) for (const part of el.shadowRoot.children) texts.push(part.innerText || '');
  const lines = [];
  for (const line of texts.join('\n').split('\n')) if (tidy(line) && lines.length < 400) lines.push(tidy(line).slice(0, 200));
  let there = false;
  if (proof) {
    const wanted = tidy(proof).toLowerCase();
    const marks = all('[aria-label], [title], img[alt]').filter(shown);
    there =
      tidy(texts.join(' ')).toLowerCase().includes(wanted) ||
      marks.some((el) => [el.getAttribute('aria-label'), el.title, el.alt].some((name) => tidy(name).toLowerCase().includes(wanted)));
  }
  return {
    origins: [location.origin, ...Array.from(location.ancestorOrigins)],
    password: passwords.length,
    chosen: passwords.length >= 2 || passwords.some((el) => el.autocomplete === 'new-password'),
    user: Boolean(user),
    code: codes.length > 0,
    captcha,
    out,
    question: Boolean(question()),
    proof: there,
    lines,
  };
}

/** Is this one of the addresses that a person has given? Exactly: scheme, host and port. */
const ours = (origin) => given.origins.includes(origin);

/** All frames as one. A field counts only if its frame and all around it are the person's. */
async function view(page) {
  if (page.isClosed()) throw new Stop('closed_by_hand');
  const seen = { password: 0, chosen: false, user: false, code: false, captcha: false, out: false, question: false, proof: false, lines: [], foreign: '', again: false, begins: '', strange: [] };
  const at = originOf(page.url());
  for (const frame of page.frames()) {
    const one = await frame.evaluate(look, { proof: given.proof }).catch(() => null);
    if (!one) continue;
    seen.captcha = seen.captcha || one.captcha;
    seen.out = seen.out || one.out;
    seen.question = seen.question || one.question;
    seen.proof = seen.proof || one.proof;
    seen.lines.push(...one.lines);
    const other = one.origins.find((origin) => !ours(origin));
    if (other) seen.strange.push({ to: other, lines: one.lines, captcha: one.captcha && frame === page.mainFrame(), question: one.question });
    if (!other) {
      seen.password += one.password;
      seen.chosen = seen.chosen || one.chosen;
      seen.user = seen.user || one.user;
      seen.code = seen.code || one.code;
    } else if (one.password || one.code) {
      seen.foreign = other;
      seen.again = seen.again || Boolean(one.password);
    } else if (one.user && frame === page.mainFrame()) {
      seen.begins = other;
    }
  }
  seen.at = at;
  return seen;
}

/** Looks again until it fits. A page that is just changing has no answer, but the next look has. */
async function until(page, test, ms) {
  const over = Date.now() + ms;
  for (;;) {
    const seen = await view(page);
    if (way.stopped || test(seen) || Date.now() > over) return seen;
    await sleep(POLL);
  }
}

/** Signed in, as the page shows it. One that still wants something isn't, even with a way out. */
function isIn(seen, control) {
  if (seen.password || seen.code || seen.captcha || seen.foreign || seen.question) return false;
  if (!given.proof) return seen.out && !control.out && !(seen.lines.length <= 40 && PHONE.test(seen.lines.join('\n')));
  const before = control.lines.join(' ').toLowerCase();
  return seen.proof && !before.includes(given.proof.replace(/\s+/g, ' ').trim().toLowerCase());
}

function originOf(url) {
  try {
    return new URL(url).origin;
  } catch (_) {
    return '';
  }
}

/** An address for people. What stands behind the `?` can be a secret of its own. */
function plain(url) {
  try {
    const at = new URL(url);
    return at.origin === 'null' ? '' : at.origin + at.pathname;
  } catch (_) {
    return '';
  }
}


function decoded(text) {
  try {
    return decodeURIComponent(text.replace(/\+/g, ' '));
  } catch (_) {
    return text;
  }
}

/** Has it the password in it? A short one is an ordinary word, so that has to be a whole value. */
function carries(text) {
  const { password, user } = given;
  if (!text || !password) return false;
  for (const part of text.split('&')) if (decoded(part.slice(part.indexOf('=') + 1)) === password) return true;
  const inside = JSON.stringify(password);
  const forms = [inside, `\r\n\r\n${password}\r\n`, Buffer.from(`${user}:${password}`).toString('base64')];
  if (password.length >= 8) forms.push(password, encodeURIComponent(password), inside.slice(1, -1));
  return forms.some((form) => text.includes(form));
}

/** A kept session is looked at without our password, so there any one in the address counts. */
function addressCarries(url) {
  try {
    const at = new URL(url);
    if (!given.password) return at.password !== '';
    return at.password !== '' || carries(at.search.slice(1)) || (given.password.length >= 8 && carries(at.pathname));
  } catch (_) {
    return true;
  }
}

/** A page's address as it may be noted. Its script can put anything in, also without a request. */
function writable(url) {
  if (!addressCarries(url) && !carries(new URL(url).hash.slice(1))) return url;
  const bare = plain(url);
  return !bare || addressCarries(bare) ? given.page : bare;
}

/** May this leave? Not with the password in a page's address, nor sent on to another address. */
function verdict(event) {
  if (!way.typed) return true;
  const { request } = event;
  const to = originOf(request.url);
  const body = request.postData || (request.postDataEntries || []).map((one) => Buffer.from(one.bytes || '', 'base64').toString()).join('');
  const unread = Boolean(request.hasPostData) && !body;
  const other = !ours(to);
  if (code && (body.includes(code) || request.url.includes(code))) way.codeSent = true;
  const forward = Boolean(event.redirectedRequestId);
  const page = event.resourceType === 'Document';
  if (request.method !== 'GET' || page) way.requestsSince += 1;
  const stop = (kind) => {
    way.stopped = way.stopped || { kind, to };
    return false;
  };
  if (addressCarries(request.url)) {
    if (page || (forward && other)) return stop('in_address');
    if (other) {
      way.keptBack.add(to);
      return false;
    }
  }
  if (other && (carries(body) || ((page || forward) && unread))) {
    if (page || forward) return stop('sent_on');
    if (given.origins.some((one) => one.startsWith('https:')) && !to.startsWith('https:')) {
      way.keptBack.add(to);
      return false;
    }
    way.sentTo.add(to);
  }
  if (carries(body) || addressCarries(request.url)) way.letThrough = true;
  return true;
}

/** Leaves the page where it is. Any other reason would put an error page in its place. */
const STAY_ON_PAGE = 'Aborted';

/** Looks at every request of the browser, also of a second window and of frames on their own. */
async function guard() {
  const wire = await browser.newBrowserCDPSession();
  wire.on('Fetch.requestPaused', (event) => {
    let may = false;
    try {
      may = verdict(event);
    } catch (_) {
      way.stopped = way.stopped || { kind: 'broke', to: '' };
    }
    const { requestId } = event;
    const said = may ? wire.send('Fetch.continueRequest', { requestId }) : wire.send('Fetch.failRequest', { requestId, errorReason: STAY_ON_PAGE });
    said.catch(() => {});
  });
  await wire.send('Fetch.enable', { patterns: [{ urlPattern: '*', requestStage: 'Request' }] });
}

/** An open line can't be stopped. What goes over it counts as sent, and the answer says where. */
function overLine(url, payload) {
  if (!way.typed) return;
  way.requestsSince += 1;
  if (code && String(payload).includes(code)) way.codeSent = true;
  if (!carries(String(payload))) return;
  way.letThrough = true;
  const to = originOf(url.replace(/^ws/, 'http'));
  if (!ours(to)) way.sentTo.add(to);
}

/** What the site answers. If a page encrypts the password, the first thing that is sent counts. */
function listen(page) {
  const had = (request) => {
    if (!way.typed || !way.requestsSince) return false;
    const body = request.postData();
    if (carries(body)) way.passwordSeen = true;
    else if (way.passwordSeen || way.status || body === null || !ours(originOf(request.url()))) return false;
    return true;
  };
  page.on('response', (response) => {
    if (had(response.request())) way.status = response.status();
  });
  page.on('requestfailed', (request) => {
    if (had(request) && !way.stopped) way.unanswered = true;
  });
  page.on('websocket', (line) => line.on('framesent', ({ payload }) => overLine(line.url(), payload)));
}


/** Runs inside the page. Check and typing are one step, so that no other page can come between. */
function fill(el, { origins, value, hidden }) {
  const view = el.ownerDocument.defaultView;
  if (!view || !el.isConnected) return '';
  const { origin, ancestorOrigins } = view.location;
  if (![origin, ...Array.from(ancestorOrigins)].every((one) => origins.includes(one))) return '';
  if (hidden && el.type !== 'password') return '';
  if (value === undefined) return origin;
  el.focus();
  Object.getOwnPropertyDescriptor(view.HTMLInputElement.prototype, 'value').set.call(el, value);
  el.dispatchEvent(new view.InputEvent('input', { bubbles: true, composed: true, inputType: 'insertText' }));
  el.dispatchEvent(new view.Event('change', { bubbles: true }));
  return origin;
}

/** Runs inside the page. Leaves the field first, because some pages open the button only then. */
function press(el) {
  el.blur();
  const shown = (one) => one.getBoundingClientRect().width > 1 && one.checkVisibility({ visibilityProperty: true });
  const said = (one) => `${one.innerText || one.value || ''} ${one.getAttribute('aria-label') || ''}`.trim();
  const on = /^((sign|log) ?(in|on)|next|continue|submit|verify|confirm|go|ok|proceed|anmelden|einloggen|weiter|iniciar|entrar|acceder|continuar|siguiente|se connecter|connexion|continuer|suivant|accedi|avanti)\b/i;
  const not = /google|microsoft|apple|facebook|github|linkedin|\bsso\b|forgot|lost|reset|show|hide|regist|sign ?up|create|back|cancel|resend/i;
  const root = el.form || el.getRootNode();
  const all = [...root.querySelectorAll('button, input[type="submit"], input[type="image"], [role="button"]')].filter((one) => shown(one) && !not.test(said(one)));
  const sending = el.form ? all.filter((one) => one.type === 'submit' || one.type === 'image') : [];
  const button = sending.find((one) => on.test(said(one))) || sending[0] || all.find((one) => on.test(said(one)));
  if (!button) return 'none';
  if (button.disabled || button.getAttribute('aria-disabled') === 'true') return 'closed';
  button.click();
  return 'pressed';
}

async function field(page, find, want) {
  for (const frame of page.frames()) {
    if (!ours(originOf(frame.url()))) continue;
    const handle = await frame.evaluateHandle(look, { find, want, origins: given.origins }).catch(() => null);
    const el = handle && handle.asElement();
    if (el) return el;
  }
  return null;
}

/** First without the value: what a page is given it can read, even if our check then says no. */
async function put(el, value, hidden) {
  const { origins } = given;
  if (!(await el.evaluate(fill, { origins, hidden }).catch(() => ''))) return false;
  const on = await el.evaluate(fill, { origins, value, hidden }).catch(() => '');
  if (on && hidden) way.typedOn.add(on);
  return Boolean(on);
}

/** Sets each box as the person decided. One that nobody sees can count too, but gets no tick. */
async function boxes(page, press) {
  const sum = { boxes: 0, ticked: 0 };
  for (const frame of page.frames()) {
    if (!ours(originOf(frame.url()))) continue;
    const one = await frame.evaluate(look, { find: 'box', want: Boolean(given.trusts), press, origins: given.origins }).catch(() => null);
    if (!one) continue;
    sum.boxes += one.boxes;
    sum.ticked += one.ticked;
  }
  return sum;
}

/** Some boxes don't let go of their tick, so they are looked at once more. */
async function setBoxes(page) {
  await boxes(page, true);
  if ((await boxes(page, false)).ticked) way.toldToRemember = true;
}

/** The same where the site asks it on a page of its own. */
async function answer(page) {
  const el = await field(page, 'answer', Boolean(given.trusts));
  if (!el) return false;
  await el.evaluate((one) => one.click()).catch(() => {});
  if (given.trusts) way.toldToRemember = true;
  return true;
}

async function enter(page, find, value, hidden) {
  const el = await field(page, find);
  return el && (await put(el, value, hidden)) ? el : null;
}

async function send(el) {
  for (let i = 0; i < 12; i += 1) {
    const how = await el.evaluate(press);
    if (how === 'pressed') return;
    if (how === 'none') break;
    await sleep(POLL);
  }
  await el.press('Enter', { timeout: 3000 });
}

/** The page is there and its scripts have run, as far as anybody can know that. */
async function settled(page) {
  await page.waitForLoadState('load', { timeout: 10000 }).catch(() => {});
  await page.waitForLoadState('networkidle', { timeout: 3000 }).catch(() => {});
}

/** Without a window Chrome has no box to ask in, so a page that wants one fails instead. */
async function go(page, url) {
  let response = null;
  try {
    response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
  } catch (error) {
    const said = String(error);
    if (/ERR_\w+_AUTH_(CREDENTIALS|SCHEME)/.test(said)) throw new Stop('browser_box');
    throw new Stop(/ERR_CERT|ERR_SSL/.test(said) ? 'certificate' : 'unreachable', { to: originOf(url) });
  }
  if (response) {
    if (response.status() === 401 && /^(basic|digest|negotiate|ntlm)/i.test(response.headers()['www-authenticate'] || '')) throw new Stop('browser_box');
    if (response.status() >= 500) throw new Stop('down', { status: response.status() });
  }
  await settled(page);
}

async function open(state, tab) {
  const options = { acceptDownloads: false, serviceWorkers: 'block' };
  if (given.headed) options.viewport = null;
  if (state) options.storageState = state;
  const context = await browser.newContext(options);
  if (tab) await context.addInitScript(tab);
  return context.newPage();
}


const LOCKED = /\b(locked|blocked|suspended|disabled|deactivated)\b|lockout|too many|try again (later|in)|gesperrt|zu viele|bloquead|bloqu[ée]|verrouill|demasiad|trop de/i;
/** "3 tries left before your account is locked" is said about a wrong password. */
const NOT_YET = /[^.!\n]*\b(before|will be|left|remaining|bevor|antes de|avant)\b[^.!\n]*/gi;
const REFUSED =
  /incorrect|invalid|wrong|not (recogni[sz]ed|valid|match|correct|found)|(does|do|did)(n.t| not) (match|exist|recogni[sz]e)|(couldn.t|could not|can.t|cannot) find|no (such )?(account|user)|bad credentials|(login|log.?in|sign.?in|authentication) failed|falsch|ung[üu]ltig|inv[áa]lid|incorrect[ao]|errat[ao]|non valid|onjuist|verkeerd/i;

/** It waits for a yes on the phone. Looked for only if the page wants nothing that can be typed. */
const APPROVE =
  /\b(approve|confirm)\b.{0,80}\b(app|phone|device|request|sign.?in|log.?in)\b|\b(sent|check|open|respond)\b.{0,60}\b(phone|device|authenticator|push|mobile app)\b|(genehmig|best[äa]tig).{0,80}\b(app|handy|smartphone|ger[äa]t)|(aprueb|aprob|confirm|approuv|approv).{0,80}(tel[ée]fono|m[óo]vil|t[ée]l[ée]phone|dispositi|appareil|celular)/i;

/** Beside a way to sign out, where an app has requests too, it must be the sign-in or the phone. */
const PHONE =
  /\b(approve|confirm)\b.{0,80}\b(phone(?! ?(number|no\b))|authenticator|sign.?in|log.?in)\b|\b(sent|check|open|respond)\b.{0,60}\b(phone(?! ?(number|no\b))|authenticator|push|mobile app)\b|\bsent\b.{0,60}\b(notification|device|mobile)\b|(genehmig|best[äa]tig).{0,80}\b(handy|smartphone|anmeld)|(aprueb|aprob|confirm|approuv|approv).{0,80}(tel[ée]fono|m[óo]vil|t[ée]l[ée]phone|celular)/i;

const some = (lines, had) => lines.filter((line) => !had.has(line)).slice(0, 12);

/** Asked twice, because the way out can be there before the page says what it still wants. */
const staysIn = async (page, control) => {
  await settled(page);
  return isIn(await view(page), control);
};

/** A clock on the page, or "send again in 29 seconds", is no change. */
const withoutNumbers = (text) => text.replace(/\d+/g, '');

/** Without the words on a captcha: a refused password has to be seen first, or it's typed again. */
const notOnCaptcha = (words) => words.filter((line) => !/captcha|robot|human/i.test(line)).join('\n');

/** What came of it: `in`, or what a person has to do. Everything else ends the way with a Stop. */
async function outcome(page, control, before, stage) {
  const over = Date.now() + 30000;
  const had = new Set(before.lines);
  let last = '';
  let still = 0;
  let asked = 0;
  for (;;) {
    if (way.stopped) throw new Stop(way.stopped.kind, { to: way.stopped.to });
    const seen = await view(page);
    if (isIn(seen, control)) {
      if (await staysIn(page, control)) return 'in';
      continue;
    }
    const now = withoutNumbers(JSON.stringify([page.url(), seen]));
    still = now === last ? still + 1 : 0;
    last = now;
    const late = Date.now() > over;
    const answered = way.status > 0 || way.unanswered;
    const words = some(seen.lines, had);
    const approves = (lines) => APPROVE.test(some(lines, had).join('\n'));
    const stranger = !seen.password && still >= 8 && (seen.strange.find((one) => approves(one.lines)) || seen.strange.find((one) => one.captcha || one.question));
    if (late || (still >= 4 && (answered || still >= 24))) {
      if (way.unanswered || way.status >= 500) throw new Stop('down', { words, status: way.status });
      const about = notOnCaptcha(words);
      const refused = REFUSED.test(about) || (way.status === 401 && !seen.captcha);
      if (!seen.code && (LOCKED.test(about.replace(NOT_YET, '')) || way.status === 429)) throw new Stop('locked', { words });
      if (stage === 'password' && seen.password && !seen.chosen && refused) throw new Stop('refused', { words });
      if (seen.captcha && ours(seen.at)) return 'captcha';
      if (seen.code) return 'code';
      if (seen.chosen) return 'new_password';
      if (!way.requestsSince && !words.length) {
        way.maybeSent = false;
        throw new Stop('stuck');
      }
      const to = seen.foreign || (stranger && stranger.to);
      if (to && !seen.password && still >= 8) {
        const mayHaveRefused = seen.again || (stranger && stranger.captcha);
        if (mayHaveRefused) throw new Stop('unclear', { to, words, at: plain(page.url()), ...(await taken(page)) });
        way.maybeSent = false;
        throw new Stop('asks_elsewhere', { to, words });
      }
      if (asked < 3 && (await answer(page))) {
        asked += 1;
        still = 0;
        continue;
      }
      if (!seen.password && still >= 8 && approves(seen.lines)) return 'approval';
      if (late || still >= 24) throw new Stop('unclear', { words, at: plain(page.url()), ...(await taken(page)) });
    }
    await sleep(POLL);
  }
}

/** Some captchas solve themselves, so a person is asked only after this. */
const CAPTCHA_ALONE_MS = 8000;

/** A form whose script isn't there yet puts the password into the address, and nothing has left. */
const sentTooEarly = () => way.stopped && way.stopped.kind === 'in_address' && !way.letThrough;

/** Up to the password that was sent. The name can have its own page, at another address too. */
async function typeIt(page, control) {
  const wants = (seen) => seen.password || seen.user || seen.captcha || seen.foreign || seen.begins;
  let seen = await until(page, wants, 15000);
  const elsewhere = (one) => {
    if (way.stopped) throw new Stop(way.stopped.kind, { to: way.stopped.to });
    if (one.foreign || one.begins) throw new Stop('other_address', { to: one.foreign || one.begins });
    if (!ours(one.at)) throw new Stop('other_address', { to: one.at });
  };
  const person = async () => {
    seen = await until(page, (one) => !one.captcha, CAPTCHA_ALONE_MS);
    if (!seen.captcha) return;
    await need('captcha', { at: plain(page.url()) }, async () => !(await view(page)).captcha);
    seen = await view(page);
  };
  const others = {};
  const extra = async () => {
    for (const [name, value] of Object.entries(given.others)) if (!others[name] && (await enter(page, name, value, false))) others[name] = true;
  };
  for (let step = 0; ; step += 1) {
    if (seen.captcha && ours(seen.at)) await person();
    elsewhere(seen);
    if (step && seen.code) return seen;
    if (!step && !seen.password && !seen.user) throw new Stop('no_form', { at: plain(page.url()), words: seen.lines.slice(0, 12) });
    await extra();
    const el = given.user && seen.user ? await enter(page, 'user', given.user, false) : null;
    if (seen.user && given.user && !el) elsewhere(await view(page));
    if (seen.password) break;
    const from = await view(page);
    const cameMeanwhile = from.password || (from.captcha && step < 3);
    if (cameMeanwhile) {
      seen = from;
      continue;
    }
    const goesOn = (one) => one.password || one.captcha || one.code || one.foreign || one.begins || (one.user && one.at !== from.at);
    if (el && step < 3) {
      await setBoxes(page);
      await send(el);
      seen = await until(page, goesOn, 15000);
    }
    if (!el || step === 3 || !goesOn(seen)) {
      elsewhere(seen);
      throw new Stop('no_password_field', { at: plain(page.url()), words: some(seen.lines, new Set(from.lines)) });
    }
    await settled(page);
    const notOnlyTheName = (one) => goesOn(one) && (one.password || !one.user);
    seen = await until(page, notOnlyTheName, 3000);
  }
  given.unused = Object.keys(given.others).filter((name) => !others[name]);

  for (let again = 0; ; again += 1) {
    let before = await view(page);
    if (before.captcha && ours(before.at)) {
      await person();
      before = await view(page);
    }
    way.typed = true;
    const el = await enter(page, 'password', given.password, true);
    if (!el) {
      elsewhere(await view(page));
      throw new Stop('stuck');
    }
    await setBoxes(page);
    way.maybeSent = true;
    await send(el).catch(() => {});
    const over = Date.now() + 1500;
    while (Date.now() < over && !way.stopped && !way.letThrough) await sleep(50);
    if (!way.letThrough && way.stopped) way.maybeSent = false;
    if (sentTooEarly() && !again) {
      way.stopped = null;
      way.requestsSince = 0;
      await sleep(2000);
      continue;
    }
    return before;
  }
}

/** Begins with what the site knows of this device, so that it doesn't ask for a code again. */
async function signIn() {
  await guard();
  const page = await open(given.trusts ? { cookies: given.device, origins: [] } : null, '');
  listen(page);
  await go(page, given.start || given.page);
  const control = await view(page);
  if (given.proof && control.proof) throw new Stop('proof_before');
  let before = await typeIt(page, control);
  let stage = 'password';
  let typedAgain = false;
  for (;;) {
    const came = await outcome(page, control, before, stage);
    if (came === 'in') return carry(page, control);
    const passwordWasRight = came !== 'captcha';
    if (passwordWasRight) way.maybeSent = false;
    if (came === 'approval') {
      const had = new Set(before.lines);
      const { lines } = await view(page);
      await setBoxes(page);
      await need('approval', { words: some(lines, had) }, async () => {
        const seen = await view(page);
        return isIn(seen, control) || !APPROVE.test(seen.lines.join('\n'));
      });
      before = await view(page);
      Object.assign(way, { status: 0, passwordSeen: false, unanswered: false });
      stage = 'approval';
      continue;
    }
    if (came === 'code') {
      const wrong = stage === 'code';
      const offers = (await boxes(page, false)).boxes > 0;
      await need('code', { wrong, offers }, async () => code || !(await view(page)).code);
      before = await view(page);
      Object.assign(way, { status: 0, passwordSeen: false, unanswered: false, requestsSince: 0, codeSent: false });
      if (code) await enterCode(page);
      code = '';
      stage = 'code';
      continue;
    }
    const wants = came === 'captcha' ? 'captcha' : 'chosen';
    await need(came, { at: plain(page.url()) }, async () => !(await view(page))[wants]);
    before = await view(page);
    Object.assign(way, { status: 0, passwordSeen: false, unanswered: false, requestsSince: 0 });
    const passwordNotLookedAt = came === 'captcha' && before.password;
    if (passwordNotLookedAt && !typedAgain) {
      typedAgain = true;
      before = await typeIt(page, control);
    }
  }
}

/** Many pages send it themselves with the last sign. Its field is gone then: nothing is pressed. */
async function enterCode(page) {
  const el = await field(page, 'code');
  if (!el) return;
  const oneForEachSign = await el.evaluate((one) => one.maxLength === 1);
  await setBoxes(page);
  if (oneForEachSign) {
    await el.focus();
    if (ours(originOf(page.url()))) await page.keyboard.type(code, { delay: 40 });
  } else if (!(await put(el, code, false))) {
    return;
  }
  await sleep(600);
  if (!way.codeSent) await send(el).catch(() => {});
}


/** Some sites keep the sign-in in a database. If that can't be copied, the rest has to do. */
async function stateOf(context) {
  return context.storageState({ indexedDB: true }).catch(() => context.storageState());
}

async function tabOf(page) {
  const found = {};
  for (const frame of page.frames()) {
    const one = await frame.evaluate(() => [location.origin, Object.entries(sessionStorage)]).catch(() => null);
    if (one && one[1].length) found[one[0]] = one[1];
  }
  return found;
}

/** A script that puts back what a site keeps in one tab only. Nothing in it is written over. */
function tabScript(kept) {
  if (!Object.keys(kept).length) return '';
  const data = JSON.stringify(kept).replace(/</g, '\\u003c').replace(/[\u2028\u2029]/g, (sign) => `\\u${sign.charCodeAt(0).toString(16)}`);
  return `(() => { const kept = ${data}[location.origin] || []; for (const [name, value] of kept) if (sessionStorage.getItem(name) === null) sessionStorage.setItem(name, value); })();`;
}

/** Without the password, if a site was careless enough to keep it. */
function scrubbed(state, kept) {
  const clean = (text) => !carries(String(text));
  state.cookies = state.cookies.filter((one) => clean(decoded(one.value)));
  for (const origin of state.origins || []) {
    origin.localStorage = (origin.localStorage || []).filter((one) => clean(one.value));
    if (origin.indexedDB) origin.indexedDB = origin.indexedDB.filter((one) => clean(JSON.stringify(one)));
  }
  for (const origin of Object.keys(kept)) kept[origin] = kept[origin].filter(([, value]) => clean(value));
}

async function taken(page) {
  const state = await stateOf(page.context());
  const kept = await tabOf(page);
  scrubbed(state, kept);
  return { state, tab: tabScript(kept), home: writable(page.url()), proof: given.proof };
}

/** Tries what is handed on, and gives the newest: some sites change the key at every visit. */
async function carry(page, control) {
  const first = await taken(page);
  const here = writable(page.url());
  const places = [...new Set([here.split('?')[0], here, given.start, given.page].filter(Boolean))];
  const next = await open(first.state, first.tab);
  for (const place of places) {
    const there = await go(next, place).then(
      () => true,
      () => false,
    );
    if (there && isIn(await until(next, (seen) => isIn(seen, control), 6000), control)) {
      return { kind: 'signed_in', ...(await taken(next)), home: place, at: plain(place) };
    }
  }
  return { kind: 'stays_there', at: plain(here) };
}

/** Some pages show their sign-in for a moment before they find the session. */
const MOMENT_MS = 3000;

/** Does a kept session still work? `dead` only if the site was there and showed something else. */
async function check() {
  const page = await open(given.state, given.tab);
  await go(page, given.home);
  const none = { out: false, lines: [] };
  let asks = 0;
  const seen = await until(
    page,
    (one) => {
      asks = one.password ? asks || Date.now() : 0;
      return isIn(one, none) || (asks > 0 && Date.now() - asks > MOMENT_MS);
    },
    10000,
  );
  if (!isIn(seen, none)) return { kind: 'dead', words: seen.lines.slice(0, 12) };
  if (given.control) {
    const empty = await open(null, '');
    await go(empty, given.home);
    if ((await until(empty, (one) => one.proof, 3000)).proof) return { kind: 'proof_before' };
  }
  return { kind: 'kept', ...(await taken(page)), home: given.home, at: plain(given.home) };
}

/** Never passes on the text of an error, because Playwright's errors repeat what was typed. */
async function run() {
  given.page = given.pages[0];
  given.origins = given.pages.map(originOf).filter((origin) => origin && origin !== 'null');
  given.others = given.others || {};
  limit(given.run_s * 1000, 'slow');
  try {
    const { chromium } = require(given.playwright);
    browser = await chromium.launch({
      headless: !given.headed,
      executablePath: given.chrome,
      chromiumSandbox: !given.no_sandbox,
      args: ['--disable-dev-shm-usage'],
      timeout: 30000,
    });
  } catch (_) {
    tell({ kind: 'no_browser' }, true);
    return;
  }
  browser.on('disconnected', () => {
    const hasItsAnswer = standing && standing.last;
    if (!ending && !hasItsAnswer) tell({ kind: 'closed_by_hand' }, true);
  });
  try {
    const said = given.do === 'check' ? await check() : await signIn();
    tell({ unused: given.unused || [], ...said }, true);
  } catch (error) {
    if (error instanceof Stop) tell({ kind: error.kind, unused: given.unused || [], ...error.more }, true);
    else tell({ kind: way.stopped ? way.stopped.kind : 'broke' }, true);
  }
}


if (require.main === module) {
  process.on('uncaughtException', () => tell({ kind: 'broke' }, true));
  process.on('unhandledRejection', () => tell({ kind: 'broke' }, true));
  for (const sign of ['SIGTERM', 'SIGINT', 'SIGHUP']) process.on(sign, end);
  process.stdout.on('error', () => {});

  let text = '';
  let begun = false;
  asking.push((whole, last) => {
    process.stdout.write(`${JSON.stringify(whole)}\n`, () => last && end());
    begun = 'told';
  });
  process.stdin.setEncoding('utf8');
  process.stdin.on('data', (part) => {
    if (begun) return;
    text += part;
    const cut = text.indexOf('\n');
    if (cut < 0) return;
    begun = 'runs';
    try {
      given = JSON.parse(text.slice(0, cut));
    } catch (_) {
      tell({ kind: 'broke' }, true);
      return;
    }
    text = '';
    run();
  });
  const starterIsGone = () => begun === 'told' || end();
  process.stdin.on('end', starterIsGone);
} else {
  module.exports = { LOCKED, NOT_YET, REFUSED, APPROVE, PHONE, carries, isIn, overLine, scrubbed, tabScript, verdict, writable, way, set: (value) => (given = value) };
}
