// The work that is going on, drawn as routes over the land: every ticket is a strip of it, every piece a way from "begun" on the left coast to "live" on the right one.
// `lay` is numbers and words in, geometry out: no DOM, no clock, the same answer for the same question. `draw` puts it on the page.

export const STATIONS = ['Begun', 'Built', 'Read by another', 'Repaired', 'Going live', 'Live'];
const AT = { building: .1, reading: .4, repair: .6, ready: .7, 'going live': .8, live: 1 }; // where a piece stands between "begun" (0) and "live" (1)
const DOES = { waits: 'Not begun yet', building: 'Being built', reading: 'Being read by another', repair: 'Being repaired', ready: 'Ready to go live', 'going live': 'Going live', live: 'Live', stuck: 'Stuck' };
const THEN = { building: 'read by another', reading: 'going live, or repaired and read again', repair: 'read again', ready: 'going live', 'going live': 'live' };
const TIMES = ['', '', 'Second', 'Third', 'Fourth', 'Fifth', 'Sixth', 'Seventh', 'Eighth', 'Ninth', 'Tenth'];
const WORDS = ['No', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine', 'Ten'];
const word = n => WORDS[n] ?? String(n), low = s => s[0].toLowerCase() + s.slice(1), text = v => typeof v === 'string' ? v.trim() : typeof v === 'number' ? String(v) : '';
const list = a => a.length < 2 ? a.join('') : a.slice(0, -1).join(', ') + ' and ' + a.at(-1);
const CROWD = 14, ROOM = 36; // above so many open pieces what only waits is folded, and never more than so many moving ones are drawn at once

const calm = s => s.length > 1 && s === s.toUpperCase() && /\p{L}/u.test(s) && !/^[A-Z][A-Z0-9]*-\d+$/.test(s) ? s[0] + s.slice(1).toLowerCase() : s;
// A name that is still a thread's title ("STOPPED · one place decides (KEY-29) · Opus 5.6 max …") without its marks: "Stopped: one place decides". Any other name stays letter for letter.
function named(s, ticket) {
  if (!s.includes(' · ')) return s; const cut = s.split(/\s+·\s+/).map(x => x.replace(/\s*\([A-Z][A-Z0-9]*-\d+(, *[A-Z0-9-]+)*\)/g, '').replace(/\.\.\.$/, '…').trim()).filter((x, i) => x && !(i && /^(Claude|Opus|Sonnet|Haiku|Fable|Codex|Gemini|gpt)\b/i.test(x)));
  if (cut[0] === ticket) cut.shift(); const [a, ...b] = cut.map((x, i) => i && calm(x) !== x ? x.toLowerCase() : calm(x)); return (b.length ? `${a}: ${b.join(', ')}` : a ?? '').replace(/^./, c => c.toUpperCase());
}

/** The body as it came, made safe to draw: no field is trusted to be there, a second piece with the same id is left out and counted. */
export function read(data) {
  const units = new Map(), twice = [];
  for (const raw of Array.isArray(data?.units) ? data.units : []) {
    if (!raw || typeof raw !== 'object') continue;
    const id = text(raw.id) || 'piece ' + units.size; if (units.has(id)) { twice.push(id); continue; }
    const w = raw.who && typeof raw.who === 'object' ? raw.who : null, said = text(raw.state), state = said in DOES ? said : said ? 'odd' : 'none';
    const [first, ...rest] = text(w?.title).split(/\s+·\s+/), name = named(text(raw.name), text(raw.ticket)) || 'A piece without a name', same = first.length > 24 && name.startsWith(calm(first));
    const who = w ? { name: same ? '' : calm(first), says: rest.length ? named(['-', ...rest].join(' · '), '-') : '', state: ['alive', 'quiet', 'stuck'].includes(w.state) ? w.state : 'quiet', last: +w.last || 0, link: text(w.link), machine: text(w.machine) } : null;
    units.set(id, { id, name, says: text(raw.says), ticket: text(raw.ticket), state, said, since: +raw.since || 0, round: Math.max(1, Math.floor(+raw.round) || 1), next: text(raw.next).replace(/[.\s]+$/, ''), who,
      parts: Array.isArray(raw.parts) ? [...new Set(raw.parts.filter(Number.isInteger))] : [], stuck: state === 'stuck' || who?.state === 'stuck', needs: [], holds: [], beside: [], lost: [], self: false, asks: null, ring: null });
  }
  for (const l of Array.isArray(data?.links) ? data.links : []) {
    if (!l || typeof l !== 'object') continue;
    const a = units.get(text(l.from)), b = units.get(text(l.to)), why = text(l.why), kind = text(l.kind);
    if (kind === 'after' || kind === 'needs') { if (a && !b) a.lost.push(why); else if (a && a === b) a.self = true; else if (a && b && a !== b && !a.needs.some(n => n.id === b.id)) { a.needs.push({ id: b.id, why }); b.holds.push({ id: a.id, why }); } }
    else if (a && b && a !== b && (kind === 'same files' || kind === 'part of')) { a.beside.push({ id: b.id, kind, why }); b.beside.push({ id: a.id, kind: kind === 'part of' ? 'holds' : kind, why }); }
  }
  for (const u of units.values()) { u.open = u.needs.filter(n => units.get(n.id).state !== 'live'); }
  // A circle: a piece that comes back to itself over what it still waits for.
  const reach = id => { const seen = new Set(), todo = [id]; while (todo.length) for (const n of units.get(todo.pop()).open) if (!seen.has(n.id)) { seen.add(n.id); todo.push(n.id); } return seen; };
  const far = new Map(); for (const u of units.values()) if (u.open.length) far.set(u.id, reach(u.id));
  for (const [id, s] of far) if (s.has(id)) units.get(id).ring = [...s].filter(o => o !== id && far.get(o)?.has(id));
  const open = []; for (const w of Array.isArray(data?.waits) ? data.waits : []) { // a question belongs to a piece when its id or its link names one
    if (!w || typeof w !== 'object') continue; const id = text(w.id), link = text(w.link), names = u => u.id === id || link && (link === u.who?.link || link.split(/[/#?=&]/).includes(u.id));
    const u = [...units.values()].find(names); if (u) u.asks = { asks: text(w.asks), since: +w.since || 0 }; else open.push(w);
  }
  for (const u of units.values()) u.rank = u.state === 'live' ? 6 : u.asks ? 0 : u.stuck ? 1 : u.state === 'waits' ? 5 : u.state === 'ready' ? 4 : u.who?.state === 'alive' ? 2 : 3;
  return { units, twice, open };
}

const KIND = [['waits for you', 'wait for you'], ['is stuck', 'are stuck'], ['is moving', 'are moving'], ['is quiet', 'are quiet'], ['is ready to go live', 'are ready to go live'], ['waits to begin', 'wait to begin'], ['is live already', 'are live already']];
const tally = (us, more) => { const n = KIND.map((_, r) => us.filter(u => u.rank === r).length); return list(n.map((k, r) => k ? `${low(word(k))}${more ? ' more' : ''} ${KIND[r][k > 1 ? 1 : 0]}` : '').filter(Boolean)); };
const brief = us => [['wait', u => u.rank === 5 || u.rank === 0], ['ready', u => u.rank === 4], ['moving', u => u.rank < 4 && u.rank > 0], ['live', u => u.rank === 6]].map(([s, f]) => [us.filter(f).length, s]).filter(x => x[0]).map(([n, s]) => `${n} ${s === 'wait' && n === 1 ? 'waits' : s}`).join(', ');
export const place = u => u.state in AT ? AT[u.state] : u.state === 'stuck' ? u.round > 1 ? .4 : .1 : null; // null: before "begun"

const wave = (t, k) => 2.8 * Math.sin(t / 61 + k) + 2 * Math.sin(t / 27 + 2.1 * k) + 1.1 * Math.sin(t / 11 + 3 * k), f1 = v => v.toFixed(1), line = p => 'M' + p.map(([x, y]) => f1(x) + ' ' + f1(y)).join('L');

/** opt: width; sizes: { id: { name, words, wide, pill, high } }, heads: { ticket: height } and folds: { key: height } in px as measured (guessed when missing); unfolded: keys of opened folds; open: the chosen piece. */
export function lay(data, opt = {}) {
  const { units, twice } = read(data), all = [...units.values()], W = Math.max(280, opt.width ?? 1200), tall = W < 620, unfolded = new Set(opt.unfolded ?? []), chosen = units.get(opt.open);
  const live = all.filter(u => u.rank === 6), crowd = all.length - live.length > CROWD;
  const groups = new Map(); for (const u of all) { const key = u.ticket || ''; if (!groups.has(key)) groups.set(key, []); groups.get(key).push(u); }
  // The strips that need a look first, then those where most moves; pieces without a ticket stand last among equals.
  const score = us => [Math.min(...us.map(u => u.rank)), -us.filter(u => u.rank === 2).length], G = [...groups].map(([key, us], i) => ({ key, us, i, s: score(us) })).sort((a, b) => Math.max(a.s[0], 0) - Math.max(b.s[0], 0) || a.s[1] - b.s[1] || !a.key - !b.key || a.i - b.i);
  let room = ROOM; const shown = [], rest = [];
  for (const g of G) {
    // Who waits stands right below what it waits for, when both are in the same strip.
    const sorted = g.us.map((u, i) => ({ u, i })).sort((a, b) => a.u.rank - b.u.rank || a.i - b.i).map(x => x.u), order = [], put = u => { if (order.includes(u)) return; order.push(u); for (const h of u.holds) { const v = units.get(h.id); if (v.rank === 5 && sorted.includes(v)) put(v); } };
    sorted.forEach(put);
    const folds = u => u.rank === 6 || crowd && (u.rank === 5 || u.rank === 4 || u.rank > 1 && room-- <= 0), hide = order.filter(folds), keep = order.filter(u => !hide.includes(u)), wide = unfolded.has('ticket ' + g.key) || hide.includes(chosen);
    const it = { key: g.key, name: g.key || 'Without a ticket', rows: wide ? order : keep, folded: hide, wide };
    if (keep.length || !G.some(o => o !== g) && !crowd && wide) shown.push(it); else rest.push(it);
  }
  const restWide = unfolded.has('rest') || rest.some(g => g.folded.includes(chosen)); if (restWide) for (const g of rest) shown.push({ ...g, rows: g.folded, folded: [], wide: false });
  // Only between pieces that are drawn, and only while the one it waits for isn't live. One lane for everything that hangs on the same piece.
  const rowOf = new Map(); let k = 0; for (const g of shown) for (const u of g.rows) rowOf.set(u.id, k++);
  const from = new Map(); for (const u of all) if (rowOf.has(u.id) && u.state !== 'live') for (const n of u.open) if (rowOf.has(n.id)) { if (!from.has(n.id)) from.set(n.id, []); from.get(n.id).push(u.id); }
  const most = tall ? 3 : 7, lanes = [], hidden = [], trunks = [...from].map(([a, bs]) => { const r = [a, ...bs].map(i => rowOf.get(i)); return { a, bs, top: Math.min(...r), end: Math.max(...r) }; }).sort((a, b) => a.end - a.top - (b.end - b.top) || a.top - b.top);
  for (const t of trunks) { let l = lanes.findIndex(o => o.every(x => x.end < t.top || x.top > t.end)); if (l < 0) l = lanes.length; if (l >= most) { hidden.push(t); continue; } (lanes[l] ??= []).push(t); t.lane = l; }
  // Columns. The words of a piece on the left, the way on the right; on the phone the way lies under the name.
  const pad = tall ? 18 : W < 1000 ? 32 : 44, step = tall ? 8 : 11, gut = lanes.length ? tall ? lanes.length * step - 2 : lanes.length * step + 22 : 0, inner = W - 2 * pad, aside = crowd && !tall ? W < 1000 ? 108 : 118 : 0;
  const nameW = tall ? inner - gut : Math.round(Math.min(440, Math.max(210, inner * (aside ? .31 : .35)))), headX = tall ? pad + gut : pad, nameX = headX + aside;
  const start = tall ? pad + gut + 9 : nameX + nameW + 24 + gut, x0 = start + (tall ? 20 : 34), x1 = W - pad - (tall ? 8 : Math.min(96, inner * .08)), X = f => f === null ? start : x0 + f * (x1 - x0), right = W - pad, wordsW = tall ? nameW : Math.min(420, right - start + 6);
  const size = u => { const s = opt.sizes?.[u.id]; return s ?? { name: Math.ceil(u.name.length * 7.8 / nameW) * 21, words: 17, wide: Math.min(280, 40 + u.next.length * 6.2), pill: u.who ? 34 + u.who.name.length * 7 : 0, high: 22 }; };
  const rows = [], strips = [], gap = tall ? 22 : crowd ? 12 : 16; let y = 0;
  shown.forEach((g, i) => {
    const top = y, first = i === 0; y += first ? (tall ? 24 : 22) : aside ? 10 : 14; const headH = opt.heads?.[g.key] ?? 16, foldH = Math.max(tall ? 44 : 28, opt.folds?.['ticket ' + g.key] ?? 0), turns = u => u.state === 'repair' || u.round > 1 && (place(u) ?? 0) >= .4, headY = y + (aside ? 3 + (g.rows[0] && turns(g.rows[0]) ? 12 : 0) : 0); y += aside ? 0 : tall && crowd ? Math.max(34, headH + 8) : headH + 9; const body = y;
    g.rows.forEach((u, j) => {
      if (j) y += gap; const s = size(u), p = place(u), loop = turns(u), t = y, over = loop ? 12 : 0;
      const ly = tall ? t + s.name + 8 + over + 11 : t + over + 11, x = X(p), pillX = Math.max(nameX, Math.min(x - 12, right - s.pill)), wx = tall ? nameX : Math.max(start - 6, Math.min(x - 6, right - s.wide)), wy = ly - 11 + Math.max(22, s.high ?? 22) + (tall ? 5 : 4);
      const end = Math.max(tall ? 0 : t + over + s.name, wy + s.words); y = end;
      const back = loop ? { path: `M${f1(X(.6))} ${f1(ly - 13)}q0 -10 -12 -10H${f1(X(.4) + 12)}q-12 0 -12 8`, tip: `M${f1(X(.4))} ${f1(ly - 11)}l-4.6 -7.4h9.2Z`, done: u.state !== 'repair' } : null;
      // Read again after a repair: the line behind it goes as far as the repair did.
      const been = loop && p !== null ? Math.max(p, .6) : p;
      rows.push({ id: u.id, ticket: g.key, behind: u.state === 'live' ? 0 : u.holds.filter(h => !rowOf.has(h.id)).length, y: t, h: end - t, name: { x: nameX, y: tall ? t : t + over, w: nameW }, at: { x, y: ly }, pill: { x: pillX, y: ly - 11 }, words: { x: wx, y: wy, w: wordsW },
        done: p === null ? '' : `M${f1(x0)} ${f1(ly)}H${f1(X(been))}`, ahead: been === 1 ? '' : `M${f1(X(been))} ${f1(ly)}H${f1(x1)}`, back,
        marks: [0, .2, .4, .6, .8, 1].filter(f => f !== .6 || loop).map(f => ({ x: X(f), y: ly, done: p !== null && (f < p || f === 0 || loop && f <= .6 && f !== p), here: f === p })) });
    });
    let fold = null; if (g.folded.length) {
      const f = { key: 'ticket ' + g.key, wide: g.wide, tells: g.wide ? 'Fold it again' : tally(g.folded, g.rows.length > 0) };
      if (crowd) { fold = { ...f, says: g.wide ? 'Fold again' : brief(g.folded), x: headX, y: tall ? headY - 14 : headY + headH - 1, w: tall ? nameW : aside - 10, end: tall }; y = Math.max(y, aside ? headY + headH - 1 + foldH : body); }
      else { y += g.rows.length ? (tall ? 8 : 10) : 0; fold = { ...f, says: f.tells, x: headX, y, w: tall ? nameW : inner }; y += foldH; } }
    y += fold && !crowd ? 8 : aside ? 11 : 16; if (i === shown.length - 1 && !rest.length) y += tall ? 10 : 8;
    const n = g.rows.filter(u => u.who?.state === 'alive' && u.state !== 'live').length; strips.push({ key: g.key, name: g.name, x: headX, y: headY, w: aside ? aside - 10 : tall ? nameW : inner, top, end: y, heat: Math.min(4, n + 1), rows: g.rows.map(u => u.id), fold });
  });
  let more = null; if (rest.length) { const us = rest.flatMap(g => g.folded), n = rest.length, top = y; y += shown.length ? 10 : 22; more = { key: 'rest', x: headX, y, w: tall ? nameW : inner, wide: restWide, top, says: restWide ? 'Fold them again' : `${n === 1 ? rest[0].key ? `In ${rest[0].key}` : 'Without a ticket' : `In ${low(word(n))} ${shown.length ? 'more ' : ''}tickets`} ${tally(us)}` }; y += Math.max(tall ? 44 : 28, opt.folds?.rest ?? 0) + (tall ? 18 : 22); strips.push({ key: '\u0000rest', name: '', top, end: y, heat: 0, rows: [], fold: null }); }
  const H = y;
  // The coast: straight enough to write on, never quite straight.
  const rx = Math.min(tall ? 26 : 58, W / 8), ry = Math.min(tall ? 30 : 46, H / 2.3 || 1), bend = d => d >= ry ? 0 : rx * (1 - (1 - (1 - Math.max(0, d) / ry) ** 2.6) ** (1 / 2.6)), amp = tall ? .62 : 1, soft = (v, len) => Math.min(1, v / 40, (len - v) / 40);
  const L = v => bend(Math.min(v, H - v)) + amp * wave(v, 1) * soft(v, H), R = v => W - bend(Math.min(v, H - v)) + amp * wave(v, 5) * soft(v, H), T = (v, h, k, a = 1) => h + a * amp * wave(v, k) * Math.max(0, soft(v - rx, W - 2 * rx));
  const run = (a, b) => { const n = Math.max(1, Math.round(Math.abs(b - a) / 9)); return Array.from({ length: n + 1 }, (_, i) => a + (b - a) * i / n); };
  const across = (h, k, i) => i === 0 || i === strips.length ? run(L(h), R(h)).map(x => [x, T(x, h, k)]) : run(L(h), R(h)).map(x => [x, h + .8 * amp * wave(x, k) * soft(x - L(h), R(h) - L(h))]);
  const cuts = [...strips.map(s => s.top), H].map((h, i) => across(h, i + 7, i));
  const round = [.6, 1.6, 3.2, 5.5], side = (g, a, b) => { const up = b > a, [lo, hi] = up ? [a, b] : [b, a], v = [...lo === 0 ? round : [], ...run(lo, hi).slice(1, -1), ...hi === H ? round.map(d => H - d).reverse() : []]; return (up ? v : v.reverse()).map(v => [g(v), v]); };
  strips.forEach((s, i) => { s.d = line([...cuts[i], ...side(R, s.top, s.end), ...[...cuts[i + 1]].reverse(), ...side(L, s.end, s.top)]) + 'Z'; });
  const coast = strips.length ? line([...cuts[0], ...side(R, 0, H), ...[...cuts.at(-1)].reverse(), ...side(L, H, 0)]) + 'Z' : '', seams = cuts.slice(1, -1).map(line);
  const at = new Map(rows.map(r => [r.id, r])), arrows = [];
  for (const [l, ts] of lanes.entries()) for (const t of ts) { const A = at.get(t.a), lx = start - (tall ? 21 : 26) - l * step, busy = units.get(t.a).open.some(n => at.has(n.id)), ay = A.at.y + (busy ? 5 : 0), sx = (place(units.get(t.a)) === null ? start : x0) - (busy ? 4 : 7);
    for (const b of t.bs) { const by = at.get(b).at.y, ex = (place(units.get(b)) === null ? start : x0) - 9, r = Math.min(8, Math.abs(by - ay) / 2, step), s = by > ay ? 1 : -1; arrows.push({ from: t.a, to: b, d: `M${f1(sx)} ${f1(ay)}H${f1(lx + r)}Q${f1(lx)} ${f1(ay)} ${f1(lx)} ${f1(ay + s * r)}V${f1(by - s * r)}Q${f1(lx)} ${f1(by)} ${f1(lx + r)} ${f1(by)}H${f1(ex - 5)}`, tip: `M${f1(ex)} ${f1(by)}l-8 -4.6v9.2Z` }); } }
  return { width: W, height: H, tall, crowd, units, twice, stations: STATIONS.map((name, i) => ({ name, x: X(i / 5), w: (x1 - x0) / 5 })), coast, seams, strips, rows, more, arrows, undrawn: hidden.flatMap(t => t.bs.map(b => [t.a, b])), nameW, wordsW, says: tally(all), count: all.length };
}

const FOLD = '<svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5"/></svg>';
const YOU = '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="5.4" fill="currentColor"/><path d="M4.4 4.7a1.6 1.6 0 1 1 2.3 1.5c-.5.25-.7.5-.7.95M6 8.9v.1" fill="none" stroke="var(--warning)" stroke-width="1.3" stroke-linecap="round"/></svg>';
let count = 0;

export function draw(el, data, ctx) {
  const { esc, icon } = ctx, still = () => matchMedia('(prefers-reduced-motion: reduce)').matches, me = 'work-' + ++count, quote = s => CSS.escape(s);
  let now = data, open = null, g = null, width = 0, unfolded = new Set(), first = true, gone = false;
  const short = u => { const k = u.name.indexOf(': '); return k > 7 && k < 60 ? u.name.slice(0, k) : u.name; }, U = id => g.units.get(id), stop = s => /[.?!]$/.test(s) ? s : s + '.';
  const pill = u => u.who ? `<span class="who ${u.stuck ? 'stuck' : u.who.state}">${icon[u.stuck ? 'stuck' : u.who.state]}<span>${esc(u.who.name ? u.who.name + (u.stuck ? ', stuck' : u.who.state === 'quiet' ? ', quiet' : '') : u.stuck ? 'Stuck' : u.who.state === 'quiet' ? 'Quiet' : 'At work')}</span></span>` : u.stuck ? `<span class="who stuck">${icon.stuck}<span>Stuck</span></span>` : '';
  const you = '<span class="who work-you">' + YOU + '<span>Waits for you</span></span>';
  const does = u => u.state === 'odd' ? `It says “${u.said}”` : u.state === 'none' ? 'Nobody has said how far it is' : DOES[u.state], time = u => u.round > 1 && u.state !== 'live' ? `${TIMES[u.round] ?? u.round + 'th'} time` : '';
  function waitsFor(u) { // in words, whatever the arrows show
    const out = []; if (u.self) out.push('It is said to wait for itself, so it cannot begin.'); if (u.ring?.length) out.push(`It and ${list(u.ring.map(i => `“${short(U(i))}”`))} wait for each other, so none of them can go on.`);
    const other = u.open.filter(n => !u.ring?.includes(n.id)); if (other.length) out.push(`Waits for ${list(other.map(n => `“${short(U(n.id))}”`))}.`);
    if (u.lost.length) out.push(`Waits for ${u.lost.length > 1 ? low(word(u.lost.length)) + ' pieces that are' : 'a piece that is'} not in this list.`); return out;
  }
  function words(u, tall, behind) {
    const out = [], say = (s, c) => out.push(c ? `<span class="${c}">${esc(s)}</span>` : esc(s)), work = ['building', 'reading', 'repair', 'going live'].includes(u.state);
    if (u.stuck) say(u.who?.last || u.since ? `Nothing has moved since ${ctx.since(u.who?.last || u.since)}.` : 'Nothing moves there.', 'work-strong');
    if (tall && u.state !== 'stuck' || ['waits', 'odd', 'none'].includes(u.state) && !u.open.length && !u.lost.length && !u.self) say(does(u) + '.');
    if (time(u)) say(time(u) + '.', 'work-strong'); if (work && !u.who) say('Nobody is at work on it.', 'work-strong'); if (u.state === 'ready' && !tall) say('Ready.');
    waitsFor(u).forEach(s => say(s)); const n = u.next || THEN[u.state]; if (n && u.state !== 'live') say(`Next: ${stop(n)}`); if (behind) say(`${word(behind)} folded ${behind > 1 ? 'pieces wait' : 'piece waits'} for it.`); return out.join(' ');
  }
  const tell = u => [stop(u.name), u.asks ? 'Waits for your answer.' : '', does(u) + '.', time(u) ? time(u) + '.' : '', u.who ? `${u.who.name || 'Somebody'} is ${{ alive: 'at work on it', quiet: 'quiet', stuck: 'stuck' }[u.stuck ? 'stuck' : u.who.state]}${u.who.last ? `, last moved ${ctx.when(u.who.last)}` : ''}.` : u.state === 'live' ? '' : 'Nobody is at work on it.', ...waitsFor(u), u.next ? `Next: ${stop(u.next)}` : ''].filter(Boolean).join(' ');

  el.innerHTML = `<p class="work-say"></p><div class="stage work-stage"><div class="work-field"><div class="work-head" aria-hidden="true"></div><div class="work-land" role="group" aria-label="The pieces of work, by ticket"></div><p class="work-key"></p></div><aside class="part work-part" aria-labelledby="${me}-name" hidden></aside></div>`;
  const $ = s => el.querySelector(s), stage = $('.work-stage'), field = $('.work-field'), land = $('.work-land'), head = $('.work-head'), panel = $('.work-part'), wide = () => stage.clientWidth >= 900;
  const row = id => land.querySelector(`.work-piece[data-id="${quote(id)}"]`);

  function sentence() {
    const us = [...g.units.values()], n = us.filter(u => u.rank < 6).length, by = r => us.filter(u => u.rank === r).length; if (!g.count) return ''; const made = +now?.made || 0, stale = made && ctx.now() - made > 1800 ? `Reported last ${esc(ctx.when(made))}: ` : '';
    const urgent = list([by(0) ? `${low(word(by(0)))} ${KIND[0][by(0) > 1 ? 1 : 0]}` : '', by(1) ? `${low(word(by(1)))} ${KIND[1][by(1) > 1 ? 1 : 0]}` : ''].filter(Boolean)), other = tally(us.filter(u => u.rank > 1));
    const lead = n ? `${word(n)} ${n > 1 ? 'pieces are' : 'piece is'} being made` : 'Everything that was begun is live', begin = stale + (stale ? low(lead) : lead);
    if (!n) return begin + '.'; if (g.count === 1) { const u = us[0], s = `it ${KIND[u.rank][0]}`; return `${begin}, and ${u.rank < 2 ? `<strong>${s}</strong>` : s}.`; }
    return `${begin}${urgent ? `. <strong>${urgent[0].toUpperCase() + urgent.slice(1)}</strong>` : ''}${other ? `${urgent ? ', ' : ': '}${other}` : ''}.`;
  }
  function paint() {
    if (gone) return; const held = land.contains(document.activeElement) ? document.activeElement.dataset : null, was = new Map([...land.querySelectorAll('.work-pill')].map(p => [p.parentElement.dataset.id, p.getBoundingClientRect()])), topWas = land.getBoundingClientRect();
    width = el.clientWidth; const probe = lay(now, { width: 1200 }); if (open !== null && !probe.units.has(open)) open = null;
    stage.classList.toggle('beside', open !== null && wide() && probe.count > 0); panel.hidden = open === null; panel.classList.toggle('sheet', !wide());
    const o = { width: field.clientWidth, unfolded: [...unfolded], open }; g = lay(now, o);
    el.classList.toggle('work-tall', g.tall); $('.work-say').innerHTML = sentence(); $('.work-say').hidden = !g.count; stage.hidden = !g.count; el.querySelector('.work-none')?.remove();
    if (!g.count) { el.insertAdjacentHTML('beforeend', '<p class="empty work-none">Nothing is being made at the moment.<small>As soon as somebody begins, the piece appears here with the way it has to go.</small></p>'); return; }
    const near = open === null ? new Set() : new Set([...U(open).open, ...U(open).holds].map(n => n.id));
    const behind = new Map(g.rows.map(r => [r.id, r.behind])), piece = id => { const u = U(id), p = pill(u) || (u.asks ? you : ''); return `<li><button type="button" class="work-piece${id === open ? ' self' : near.has(id) ? ' near' : ''}" data-id="${esc(id)}" aria-expanded="${id === open}" aria-label="${esc(tell(u))}"><span class="work-name">${esc(u.name)}</span><span class="work-pill">${p}</span><span class="work-words">${pill(u) && u.asks ? you + ' ' : ''}${words(u, g.tall, behind.get(id))}</span></button></li>`; };
    const fold = (f, c = '') => `<button type="button" class="work-fold${c}" data-fold="${esc(f.key)}" aria-expanded="${f.wide}" aria-label="${esc((f.tells ?? f.says).replace(/^./, c => c.toUpperCase()))}" style="${f.end ? `right:${g.width - f.x - f.w}px` : `left:${f.x}px`};top:${f.y}px;max-width:${f.w}px"><span>${esc(f.says.replace(/^./, c => c.toUpperCase()))}</span>${FOLD}</button>`;
    const html = () => '<svg class="work-svg work-ground" aria-hidden="true"></svg><svg class="work-svg work-ways" aria-hidden="true"></svg>' + g.strips.map((s, i) => s.name ? `<section class="h${s.heat}" aria-labelledby="${me}-${i}"><h2 id="${me}-${i}" class="work-ticket">${esc(s.name)}</h2><ul>${s.rows.map(piece).join('')}</ul>${s.fold ? fold(s.fold) : ''}</section>` : '').join('') + (g.more ? fold(g.more, ' rest') : '');
    land.innerHTML = html(); // written once to be measured, then laid out with what the letters really need
    const sizes = {}; for (const b of land.querySelectorAll('.work-piece')) { const [n, p, w] = b.children; n.style.width = g.nameW + 'px'; w.style.maxWidth = g.wordsW + 'px'; w.style.width = g.tall ? g.nameW + 'px' : 'max-content'; sizes[b.dataset.id] = { name: n.offsetHeight, pill: p.offsetWidth, wide: w.offsetWidth, words: w.offsetHeight, high: p.offsetHeight }; }
    const heads = {}, folds = {}; g.strips.forEach((s, i) => { const h = document.getElementById(`${me}-${i}`); if (h) { h.style.maxWidth = (s.fold?.end ? s.w - 150 : s.w) + 'px'; heads[s.key] = h.offsetHeight; } }); for (const f of land.querySelectorAll('.work-fold')) folds[f.dataset.fold] = f.offsetHeight;
    g = lay(now, { ...o, sizes, heads, folds }); land.style.height = g.height + 'px';
    g.strips.forEach((s, i) => { const h = document.getElementById(`${me}-${i}`); if (h) h.style.cssText = `left:${s.x}px;top:${s.y}px;max-width:${s.fold?.end ? s.w - 150 : s.w}px`; });
    for (const r of g.rows) { const b = row(r.id), [n, p, w] = b.children, x = g.tall ? r.name.x - 9 : 16, y = g.crowd && !g.tall ? 5 : 7; b.style.cssText = `left:${x}px;top:${r.y - y}px;width:${g.width - x - (g.tall ? 8 : 16)}px;height:${r.h + 2 * y}px`;
      const put = (e, q) => { e.style.left = q.x - x + 'px'; e.style.top = q.y - r.y + y + 'px'; }; b.dataset.ticket = r.ticket; put(n, r.name); put(p, r.pill); put(w, r.words); }
    for (const f of [...g.strips.map(s => s.fold), g.more].filter(Boolean)) land.querySelector(`[data-fold="${quote(f.key)}"]`).style.top = f.y + 'px';
    head.innerHTML = g.tall ? '' : g.stations.map(s => `<span style="left:${s.x.toFixed(1)}px;width:${s.w.toFixed(0)}px"><span>${s.name}</span></span>`).join('');
    const top = g.strips[0].top, dots = r => r.marks.map(m => m.here ? '' : `<circle class="${m.done ? 'been' : 'open'}" cx="${m.x.toFixed(1)}" cy="${m.y.toFixed(1)}" r="${g.tall ? 3 : 3.6}"/>`).join('');
    const stand = r => { const u = U(r.id); if (pill(u) || u.asks) return ''; return `<circle class="here${u.state === 'waits' ? ' none' : ''}" cx="${r.at.x.toFixed(1)}" cy="${r.at.y.toFixed(1)}" r="${u.state === 'waits' ? 4.6 : 6}"/>`; };
    const ground = $('.work-ground'), svg = $('.work-ways'); for (const s of [ground, svg]) { s.setAttribute('viewBox', `0 0 ${g.width} ${g.height}`); s.setAttribute('width', g.width); s.setAttribute('height', g.height); }
    ground.innerHTML = ['w1', 'w2', 'w3', 'w4'].map(c => `<path class="water ${c}" d="${g.coast}"/>`).join('') + g.strips.map(s => `<path class="h${s.heat}" d="${s.d}"/>`).join('') + g.seams.map(d => `<path class="work-gap" d="${d}"/><path class="seam" d="${d}"/>`).join('') + `<path class="coast" d="${g.coast}"/>` +
      (g.tall ? '' : `<g class="work-lines">${g.stations.map(s => `<path d="M${s.x.toFixed(1)} ${top - 2}V${g.more ? g.more.top : g.height}"/>`).join('')}</g>`);
    svg.innerHTML = `<g class="work-ahead">${g.rows.map(r => (r.ahead ? `<path d="${r.ahead}"/>` : '') + (r.back && !r.back.done ? `<path d="${r.back.path}"/>` : '')).join('')}</g><g class="work-done">${g.rows.map(r => (r.done ? `<path d="${r.done}"/>` : '') + (r.back?.done ? `<path d="${r.back.path}"/>` : '')).join('')}</g><g class="work-dots">${g.rows.map(r => dots(r) + stand(r) + (r.back ? `<path class="turn" d="${r.back.tip}"/>` : '')).join('')}</g>` +
      `<g class="work-arrows">${g.arrows.map(a => `<g data-from="${esc(a.from)}" data-to="${esc(a.to)}"><path class="shaft" d="${a.d}"/><path class="tip" d="${a.tip}"/></g>`).join('')}</g>`;
    warm(open);
    $('.work-key').innerHTML = `<span><svg width="30" height="8" aria-hidden="true"><path class="k-done" d="M1 4H29"/></svg>Behind it</span><span><svg width="30" height="8" aria-hidden="true"><path class="k-ahead" d="M2 4H29"/></svg>Still ahead</span>${g.arrows.length ? '<span><svg width="30" height="10" aria-hidden="true"><path class="k-arrow" d="M1 5H22"/><path class="tip" d="M29 5l-8 -4.6v9.2Z"/></svg>Leads to the piece that waits</span>' : ''}<span><span class="sw" aria-hidden="true"><i></i><i></i><i></i><i></i></span>Greener: more is moving there</span>${g.twice.length ? `<span>${word(g.twice.length)} ${g.twice.length > 1 ? 'pieces came' : 'piece came'} twice and ${g.twice.length > 1 ? 'are' : 'is'} shown once</span>` : ''}`;
    if (first) { first = false; if (!still()) svg.classList.add('work-first'); }
    else if (!still()) for (const p of land.querySelectorAll('.work-pill')) { const a = was.get(p.parentElement.dataset.id); if (!a) continue; const b = p.getBoundingClientRect(), t = land.getBoundingClientRect(), dx = a.left - topWas.left - b.left + t.left, dy = a.top - topWas.top - b.top + t.top; if (Math.abs(dx) + Math.abs(dy) > 2) p.animate([{ transform: `translate(${dx}px,${dy}px)` }, { transform: 'none' }], { duration: 420, easing: 'cubic-bezier(.2,.7,.2,1)' }); }
    if (held) (held.id !== undefined ? row(held.id) : land.querySelector(`[data-fold="${quote(held.fold ?? '')}"]`))?.focus({ preventScroll: true });
    if (open !== null) tellAll();
  }
  function warm(id) { for (const a of land.querySelectorAll('.work-arrows > g')) a.classList.toggle('hot', id !== null && (a.dataset.from === id || a.dataset.to === id)); land.classList.toggle('some', id !== null && !!land.querySelector('.hot')); }

  const long = s => { const m = Math.max(1, Math.round(s / 60)), h = Math.floor(m / 60), d = Math.floor(h / 24), n = (k, w) => `${k} ${w}${k > 1 ? 's' : ''}`; return d > 1 ? n(d, 'day') : h > 0 ? n(h, 'hour') + (h < 6 && m % 60 ? ' and ' + n(m % 60, 'minute') : '') : n(m, 'minute'); };
  function tellAll() { // the opened piece
    const u = U(open), to = n => `<button type="button" data-to="${esc(n.id)}">${esc(U(n.id).name)}</button>${n.why ? `<span class="m">${esc(stop(n.why[0].toUpperCase() + n.why.slice(1)))}</span>` : ''}`, group = (t, a) => a.length ? `<dt>${t}</dt><dd>${a.map(n => `<span class="work-to">${to(n)}</span>`).join('')}</dd>` : '';
    const from = u.state === 'stuck' && u.who?.last || u.since, ago = from ? ctx.now() - from : 0, w = u.who, href = w ? ctx.href(w.link) : '', parts = u.parts.filter(i => ctx.parts?.[i]), was = u.needs.filter(n => !u.open.includes(n)), scroll = panel.dataset.id === u.id ? panel.scrollTop : 0;
    const ties = group('Waits for', u.open) + (u.lost.length ? `<dt>${u.open.length ? 'And for' : 'Waits for'}</dt><dd>${u.lost.map(y => `<span class="work-to">A piece that is not in this list${y ? `<span class="m">${esc(stop(y[0].toUpperCase() + y.slice(1)))}</span>` : ''}</span>`).join('')}</dd>` : '') + group('Waited for, live now', was) + group('Waits for it', u.state === 'live' ? [] : u.holds) + group('Same files', u.beside.filter(b => b.kind === 'same files')) + group('Part of', u.beside.filter(b => b.kind === 'part of')) + group('Holds', u.beside.filter(b => b.kind === 'holds'));
    panel.dataset.id = u.id;
    panel.innerHTML = `<h2 id="${me}-name" tabindex="-1">${esc(u.name)}</h2><button type="button" class="close" aria-label="Close ${esc(u.name)}">${icon.close}</button>${u.says ? `<p class="does">${esc(u.says)}</p>` : ''}` +
      (u.asks ? `<p class="work-ask">${you}<span>${esc(u.asks.asks)}</span></p>` : '') +
      `<h3>How far it is</h3><p class="work-far">${esc(u.state === 'waits' && ago > 0 ? 'Waiting to begin' : does(u))}${ago > 0 ? ` for ${long(ago)}, since ${esc(ctx.since(from))}` : ''}.${u.stuck && u.state !== 'stuck' && u.who?.last ? ` Nothing has moved since ${esc(ctx.since(u.who.last))}.` : ''}${time(u) ? ` ${time(u)}.` : ''}${u.state === 'stuck' ? ' At which step it stopped was not said.' : ''}${u.next && u.state !== 'live' ? ` Next: ${esc(stop(u.next))}` : ''}</p>${u.ring?.length ? `<p class="work-far work-strong">${esc(waitsFor(u)[0])}</p>` : ''}` +
      (w ? `<h3>At work on it</h3><ul><li class="job">${pill(u)}${href ? `<a href="${esc(href)}">Open the thread ${icon.up}</a>` : '<span></span>'}${w.says && !u.name.toLowerCase().includes(w.says.toLowerCase()) ? `<span class="t">${esc(w.says[0].toUpperCase() + w.says.slice(1))}</span>` : ''}<p class="m">${[u.ticket ? esc(u.ticket) : '', w.last ? `last moved ${esc(ctx.when(w.last))}` : 'nobody has said when it last moved', w.machine ? `on ${esc(w.machine)}` : ''].filter(Boolean).join(', ').replace(/^[a-z]/, c => c.toUpperCase())}</p></li></ul>` : `<p class="none">${u.state === 'live' ? 'Nobody has to work on it any more' : 'Nobody is at work on it'}${u.ticket ? `. It belongs to ${esc(u.ticket)}` : ''}.</p>`) +
      (ties ? `<h3>Hangs together with</h3><dl class="ties work-ties">${ties}</dl>` : '') + (parts.length ? `<h3>Where in the program</h3><div class="work-inset"></div><ul class="work-parts">${parts.map(i => `<li><button type="button" data-part="${i}">${esc(ctx.parts[i].name)}</button></li>`).join('')}</ul>` : '');
    const box = panel.querySelector('.work-inset'); if (box) ctx.inset(box, { lit: parts }); panel.scrollTop = scroll;
  }
  function choose(id, how) {
    id = id === null || id === undefined ? null : String(id); if (id !== null && !lay(now, { width: 1200 }).units.has(id)) id = null; const was = open; if (id === was && how !== 'start') return; open = id; paint(); ctx.keep?.(open);
    if (open === null) { if (was !== null) row(was)?.focus({ preventScroll: true }); return; }
    if (how !== 'start') panel.querySelector('h2').focus({ preventScroll: true });
    const r = row(open).getBoundingClientRect(), sheet = panel.classList.contains('sheet'), free = innerHeight * (sheet ? .38 : 1); // on the phone the sheet lies over the lower part: the piece moves into what is left
    if (sheet || r.top < 90 || r.bottom > innerHeight) scrollBy({ top: r.top + r.height / 2 - 52 - (free - 52) / 2, behavior: how === 'start' || still() ? 'instant' : 'smooth' });
  }
  const at = e => e.target.closest?.('.work-piece')?.dataset.id ?? null, on = (n, f) => el.addEventListener(n, f);
  const listen = { click(e) {
    const b = e.target.closest('button'); if (e.target.closest('a')) return;
    if (!b) { if (land.contains(e.target) && open !== null) choose(null); return; }
    if (b.classList.contains('close')) choose(null); else if (b.dataset.to !== undefined) choose(b.dataset.to); else if (b.dataset.part !== undefined) ctx.go('map', +b.dataset.part);
    else if (b.dataset.fold !== undefined) { const k = b.dataset.fold, shut = b.getAttribute('aria-expanded') === 'true'; if (shut) { unfolded.delete(k); if (open !== null) { open = null; ctx.keep?.(null); } } else unfolded.add(k); b.focus({ preventScroll: true }); paint(); }
    else if (b.dataset.id !== undefined) choose(b.dataset.id === open ? null : b.dataset.id); },
  keydown(e) {
    if (e.key === 'Escape' && open !== null) { e.preventDefault(); e.stopPropagation(); choose(null); return; } if (e.altKey || e.ctrlKey || e.metaKey || !land.contains(e.target)) return;
    const all = [...land.querySelectorAll('.work-piece, .work-fold')], i = all.indexOf(e.target.closest('button')), id = at(e); let to;
    if (e.key === 'ArrowDown') to = all[i + 1]; else if (e.key === 'ArrowUp') to = all[i - 1]; else if (e.key === 'Home') to = all[0]; else if (e.key === 'End') to = all.at(-1);
    else if (id !== null && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) to = (e.key === 'ArrowLeft' ? U(id).open : U(id).holds).map(n => row(n.id)).find(Boolean); else return; // left: what it waits for, right: what waits for it
    e.preventDefault(); if (to) { to.focus({ preventScroll: true }); to.scrollIntoView({ block: 'nearest' }); } },
  pointerover(e) { if (e.pointerType === 'mouse') warm(at(e) ?? open); }, pointerleave() { warm(open); }, focusin(e) { if (e.target.matches?.(':focus-visible') && at(e) !== null) warm(at(e)); }, focusout() { warm(open); } };
  for (const [n, f] of Object.entries(listen)) on(n, f);
  const see = new ResizeObserver(() => { if (el.clientWidth && el.clientWidth !== width) paint(); }); see.observe(el);
  paint(); if (ctx.start !== null && ctx.start !== undefined) choose(ctx.start, 'start');
  return { update(d) { now = d; const was = open; paint(); if (was !== null && open === null) ctx.keep?.(null); }, choose: id => choose(id), destroy() { gone = true; see.disconnect(); for (const [n, f] of Object.entries(listen)) el.removeEventListener(n, f); el.classList.remove('work-tall'); el.innerHTML = ''; } };
}
