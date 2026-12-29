const $ = s => document.querySelector(s), esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]);
const q = new URLSearchParams(location.hash.slice(1));
let P, view = 'map', open = null, size = '', shown = {}; const laid = new Map();
const WORDS = ['No', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine', 'Ten'], word = n => WORDS[n] ?? String(n), low = s => s && s[0].toLowerCase() + s.slice(1);
const NOW = () => Date.now(), day = t => new Date(t).toLocaleDateString('en-GB', { day: 'numeric', month: 'long' }), hour = t => new Date(t).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
const when = t => { const d = day(t * 1000); return d === day(NOW()) ? `at ${hour(t * 1000)} today` : d === day(NOW() - 864e5) ? `at ${hour(t * 1000)} yesterday` : `on ${d}`; };
const since = t => when(t).replace(/^(at|on) /, ''), href = u => /^(https?|t3-thread):\/\//i.test(String(u ?? '')) ? String(u) : '';
// For so many seconds the signs of work count as now.
const FRESH = 30 * 60, old = made => NOW() / 1000 - made > FRESH;
const icon = { up: '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3H3v10h10v-3M9.5 2.5h4v4M13.5 2.5 7.5 8.5"/></svg>',
  alive: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><circle class="halo" cx="6" cy="6" r="5" fill="none" stroke="currentColor"/><circle cx="6" cy="6" r="3.2" fill="currentColor"/></svg>',
  quiet: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="4" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>',
  stuck: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M6 1 11.5 11H.5Z" fill="currentColor"/><path d="M6 4.6v3M6 9.2v.1" stroke="var(--danger)" stroke-width="1.4" stroke-linecap="round"/></svg>',
  close: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>' };

// stuck: nothing has moved for an hour. quiet: nothing is asked of it. Whoever sends it says which.
const state = w => ['alive', 'quiet', 'stuck'].includes(w.state) ? w.state : 'quiet';
const mark = w => { const s = state(w); return `<span class="who ${s}">${icon[s]}<span>${esc(w.name)}${s === 'alive' ? '' : `<span class="w">, ${s}</span>`}</span></span>`; };
const heat = p => { if (!p.week) return 0; const x = p.week.n / Math.max(...P.parts.map(p => p.week?.n ?? 0)); return x >= .6 ? 4 : x >= .35 ? 3 : x >= .15 ? 2 : 1; };
const RANK = { stuck: 0, alive: 1, quiet: 2 }, mine = i => P.working.filter(w => w.parts[0] === i).sort((a, b) => RANK[state(a)] - RANK[state(b)] || b.last - a.last), my = b => mine(+b.dataset.i), alsoHere = i => P.working.filter(w => w.parts.indexOf(i) > 0), nowhere = () => P.working.filter(w => !w.parts.length);

// What it uses and what uses it: the strong ones, never all.
function ties(i) {
  const o = P.parts.map((_, j) => ({ j, out: 0, in: 0 })); for (const [a, b, w] of P.links) { if (a === i) o[b].out = w; if (b === i) o[a].in = w; }
  const top = Math.max(...o.map(x => Math.max(x.out, x.in))) || 1;
  return o.map(x => ({ ...x, w: Math.max(x.out, x.in) / top, way: x.out > 1.6 * x.in ? 'uses' : x.in > 1.6 * x.out ? 'used' : 'both' })).filter(x => x.w >= .3).sort((a, b) => b.w - a.w).slice(0, 6);
}
function sentence() {
  const n = P.working.length, on = P.working.filter(w => state(w) === 'alive'), stuck = P.working.filter(w => state(w) === 'stuck'), quiet = P.working.filter(w => state(w) === 'quiet');
  const most = P.parts.filter(p => p.week).sort((a, b) => b.week.n - a.week.n)[0], out = [], at = new Map();
  if (P.made.work && old(P.made.work)) out.push(`${when(P.made.work).replace(/^./, c => c.toUpperCase())}, when this was reported last:`);
  if (P.nothing) out.push('Nothing waits for you.');
  if (!P.made.work) out.push('Nobody has reported yet who is at work.');
  else if (!n) out.push(most || !P.parts.length ? 'Nobody is at work.' : 'Nobody is at work, and nothing has changed in the last seven days.');
  else {
    if (stuck.length) out.push(`<strong>${stuck.length > 1 ? `${word(stuck.length)} are stuck.` : `${esc(stuck[0].name)} is stuck:`}</strong>${stuck.length > 1 ? '' : ` nothing has moved there since ${since(stuck[0].last)}.`}`);
    if (on.length) { for (const w of on) if (w.parts.length) at.set(w.parts[0], (at.get(w.parts[0]) ?? 0) + 1);
      const [k, m] = [...at].sort((a, b) => b[1] - a[1])[0] ?? [], where = k === undefined ? '' : `<button type="button" class="to" data-go="${k}">${esc(P.parts[k].name)}</button>`;
      out.push(`${word(on.length)} ${on.length > 1 ? 'agents are' : 'agent is'} at work${!where ? '' : m === on.length ? ` in ${where}` : `, ${low(word(m))} of them in ${where}`}.`); }
    if (quiet.length) out.push(`${word(quiet.length)} ${quiet.length > 1 ? 'are' : 'is'} quiet.`);
  }
  return out.join(' ') + (most ? ` <button type="button" class="to" data-go="${P.parts.indexOf(most)}">${esc(most.name)}</button> changed most this week.` : '');
}
function live() {
  const l = P.live, out = []; if (!l) return 'Nobody has reported yet what is live.';
  const of = Number.isFinite(l.of) && Number.isFinite(l.on) && !(l.of === 1 && l.on === 1) ? ` on ${l.on === l.of ? l.of === 2 ? 'both' : `all ${low(word(l.of))}` : `${low(word(l.on))} of ${low(word(l.of))}`} machines` : '';
  if (l.version) out.push(`<strong>${esc(l.version)}</strong> is live${of}${l.since ? ` since ${since(l.since)}` : ''}.`); if (l.rest) out.push(esc(l.rest)); if (l.next?.length) out.push(`Next: ${l.next.slice(0, 2).map(n => esc(n.name) + (n.state ? `, ${esc(n.state)}` : '')).join('; ')}.`);
  return out.join(' ') || 'Nobody has reported yet what is live.';
}
// A page alone can't take an answer: it says what the answers are and leads to where one gives it.
function waits() {
  $('#waits').innerHTML = P.waits.map(w => { const to = href(w.link), says = w.answers ?? [];
    return `<div class="wait"><div><h2>${esc(w.asks)}</h2><p>${w.since ? `Waits for you since ${since(w.since)}.` : 'Waits for you.'}${says.length ? ` You can say: ${says.map(a => `“${esc(a)}”`).join(' or ')}.` : ''}</p></div>${to ? `<div class="answers"><a class="btn primary" href="${esc(to)}">Answer there ${icon.up}</a></div>` : ''}</div>`; }).join('');
}

function shapeOf() { const w = $('#land').clientWidth, tall = w < 620; return P.map[tall ? 'tall' : 'wide']; }
// The larger a part, the larger its letters, as in an atlas. The box that lets them be larger wins.
function draw() {
  const m = shapeOf(), near = open === null || open === 'sea' ? [] : ties(open), cls = i => open === null || open === 'sea' ? '' : i === open ? ' self' : near.some(t => t.j === i) ? ' near' : '';
  const land = $('#land'); land.className = 'land' + (m.W < 500 && nowhere().length ? ' tall' : '') + (m.W < 500 ? ' tall-letters' : '') + (open === null || open === 'sea' ? '' : ' chosen'); land.setAttribute('aria-label', `The parts of ${P.name}`);
  const held = land.contains(document.activeElement) ? document.activeElement.dataset.i : undefined;
  const ds = m.parts.map(p => p.d);
  const tall = m.W < 500; land.style.height = tall ? land.clientWidth * m.H / m.W + 'px' : Math.max(470, Math.min(680, innerHeight - land.getBoundingClientRect().top - scrollY - 58)) + 'px';
  const coast = ['w1', 'w2', 'w3', 'w4'].map(c => `<path class="water ${c}" d="${m.coast}"/>`).join('');
  land.innerHTML = `<svg viewBox="0 0 ${m.W} ${m.H}" preserveAspectRatio="none" aria-hidden="true">${coast}${ds.map((d, i) => `<path class="d h${heat(P.parts[i])}${cls(i)}" data-i="${i}" d="${d}"/>`).join('')}${ds.map(d => `<path class="seam" d="${d}"/>`).join('')}<path class="coast" d="${m.coast}"/>${ds.map((d, i) => `<path class="edge${i === open ? ' on' : ''}" data-e="${i}" d="${d}"/>`).join('')}</svg><svg id="ties" aria-hidden="true"></svg>` +
    order(m).map(i => { const p = P.parts[i], b = m.parts[i].box[0], my = mine(i), al = alsoHere(i);
      const tell = [p.name + '.', my.length ? my.map(w => `${w.name} is ${({ alive: 'at work', quiet: 'quiet', stuck: 'stuck' })[state(w)]} here.`).join(' ') : '', al.length ? `Also ${al.map(w => w.name).join(', ')}.` : '', p.week ? `Changed ${p.week.n} times this week.` : 'Not changed this week.'].join(' ');
      return `<button type="button" class="label h${heat(p)}${cls(i)}" data-i="${i}" aria-expanded="${i === open}" aria-controls="part" aria-label="${esc(tell)}" style="left:${b[0]}%;top:${b[1]}%;width:${b[2]}%;height:${b[3]}%"><span class="n">${esc(p.name)}</span>${my.length ? `<span class="pills">${my.map(w => mark(w)).join('')}<span class="who more" hidden></span></span>` : ''}${al.length ? `<span class="also" data-few="${esc(al.slice(0, 5).map(w => icon[state(w)]).join(''))}" data-all="${esc(al.length > 4 ? `also ${al.length} more` : 'also ' + al.map(w => w.name).join(', '))}"></span>` : ''}</button>`; }).join('');
  const sea = nowhere(); if (sea.length) { const few = sea.slice(0, sea.length > 2 ? 1 : 2), rest = sea.length - few.length, link = w => href(w.link) ? `<a href="${esc(href(w.link))}">${mark(w)}</a>` : mark(w);
    land.insertAdjacentHTML('beforeend', `<p class="sea">${few.map(link).join('')}${rest ? `<button type="button" data-sea>and ${low(word(rest))} more in no single part</button>` : '<span>in no single part</span>'}</p>`); }
  for (const b of land.querySelectorAll('.label')) {
    const n = b.querySelector('.n'), top = tall ? 19 : 25, extra = [b.querySelector('.also')].filter(Boolean);
    const full = () => { const k = [...b.children].filter(c => !c.hidden); return k.reduce((t, c) => t + c.offsetHeight, 0) + 6 * (k.length - 1) > b.clientHeight + 2 || k.some(c => c.scrollWidth > b.clientWidth + 1 || c.offsetWidth > b.clientWidth + 1); };
    const pills = [...b.querySelectorAll('.pills > .who:not(.more)')], more = b.querySelector('.who.more'), few = k => { if (!more) return; pills.forEach((p, i) => { p.hidden = i >= k; }); more.hidden = k >= pills.length; more.classList.toggle('signs', !k); if (k) more.textContent = `+${pills.length - k}`; else more.innerHTML = my(b).map(w => icon[state(w)]).slice(0, 4).join(''); };
    const lay = o => { b.classList.remove('short'); few(Math.min(pills.length, tall ? 3 : 5) + (pills.length === (tall ? 4 : 6) ? 1 : 0)); if (o) ['left', 'top', 'width', 'height'].forEach((k, j) => b.style[k] = o[j] + '%'); extra.forEach(e => { e.hidden = false; if (e.dataset.all) { e.classList.remove('few'); e.textContent = e.dataset.all; } }); const all = Math.sqrt(b.clientWidth * b.clientHeight); let s = Math.round(Math.max(13, Math.min(top, (tall ? 7 : 8) + all / (tall ? 11 : 11.5))));
      n.style.fontSize = s + 'px'; while (full() && s > 13) n.style.fontSize = --s + 'px'; for (const e of extra) { if (full() && e.dataset.few) { e.classList.add('few'); e.innerHTML = e.dataset.few; } if (full()) e.hidden = true; } while (full() && s > (tall ? 11 : 12)) n.style.fontSize = --s + 'px'; b.classList.toggle('short', full()); for (let k = pills.filter(p => !p.hidden).length - 1; full() && k >= 0; k--) few(k); b.dataset.fits = !full(); b.dataset.pills = pills.filter(p => !p.hidden).length; return s - extra.reduce((t, e) => t + (e.hidden ? 4 : e.matches('.few') ? 2 : 0), 0) - (b.querySelector('.pills')?.offsetHeight ?? 0) / 24 - (full() ? 20 : 0) + (pills.length ? b.dataset.pills * 3 : 0); };
    const key = [P.id, m.W, land.clientWidth, land.clientHeight, b.dataset.i].join(), was = laid.get(key);
    if (was) { b.style.cssText = was.box; n.style.fontSize = was.size; extra.forEach((e, k) => { e.hidden = was.hidden[k]; if (e.dataset.all) { const few = was.few[k]; e.classList.toggle('few', few); few ? e.innerHTML = e.dataset.few : e.textContent = e.dataset.all; } }); b.classList.toggle('short', was.short); b.dataset.fits = was.fits; few(was.pills); continue; }
    const o = m.parts[b.dataset.i].box, got = o.map(lay); lay(o[got[1] > got[0] ? 1 : 0]);
    laid.set(key, { box: b.style.cssText, size: n.style.fontSize, hidden: extra.map(e => e.hidden), few: extra.map(e => e.matches('.few')), short: b.matches('.short'), fits: b.dataset.fits, pills: pills.filter(p => !p.hidden).length });
  }
  if (held !== undefined) land.querySelector(`.label[data-i="${held}"]`)?.focus({ preventScroll: true });
  arrows(open);
}
const order = m => P.parts.map((_, i) => i).sort((a, b) => { const c = i => { const [x, y, w, h] = m.parts[i].box[0]; return [x + w / 2, y + h / 2]; }; const [x, y] = c(a), [u, v] = c(b); return Math.round(y / 22) - Math.round(v / 22) || x - u; });
function arrows(i) {
  const s = $('#ties'), L = $('#land').getBoundingClientRect(); if (i === null || i === undefined || i === 'sea') { s.innerHTML = ''; return; }
  const box = j => { const r = [...document.querySelector(`.label[data-i="${j}"]`).children].filter(c => !c.hidden).map(c => c.getBoundingClientRect()); const x = Math.min(...r.map(a => a.left)) - L.left - 8, y = Math.min(...r.map(a => a.top)) - L.top - 6, u = Math.max(...r.map(a => a.right)) - L.left + 8, v = Math.max(...r.map(a => a.bottom)) - L.top + 6; return { x, y, u, v, cx: (x + u) / 2, cy: (y + v) / 2 }; };
  const hit = (p, b) => p[0] > b.x && p[0] < b.u && p[1] > b.y && p[1] < b.v, all = P.parts.map((_, j) => box(j)), A = all[i], m = shapeOf(), home = document.querySelector(`.d[data-i="${i}"]`), svg = home.ownerSVGElement;
  const at = p => { const q = svg.createSVGPoint(); q.x = p[0] / L.width * m.W; q.y = p[1] / L.height * m.H; return home.isPointInFill(q); };
  const aims = (b, far) => [[b.cx, b.cy], [b.cx, b.y - far], [b.cx, b.v + far], [b.x - far, b.cy], [b.u + far, b.cy]];
  s.innerHTML = ties(i).map(t => { const B = all[t.j], dx = B.cx - A.cx, dy = B.cy - A.cy, others = all.filter((_, j) => j !== i && j !== t.j); let best;
    for (const [sx, sy] of aims(A, 0)) for (const [ex, ey] of aims(B, 3)) for (const bend of [.08, -.08, .2, -.2, .34, -.34, .5, -.5]) { const vx = ex - sx, vy = ey - sy, mx = (sx + ex) / 2 - vy * bend, my = (sy + ey) / 2 + vx * bend;
      let cost = Math.abs(bend) * 16 + (Math.abs(bend) > .3 ? 6 : 0) + Math.hypot(vx, vy) / 60, own = 0; const free = ex !== B.cx || ey !== B.cy;
      for (let k = 1; k < 30 && !(best && cost >= best[0]); k++) { const f = k / 30, g = 1 - f, x = g * g * sx + 2 * g * f * mx + f * f * ex, y = g * g * sy + 2 * g * f * my + f * f * ey; if (x < 14 || y < 14 || x > L.width - 14 || y > L.height - 14) cost += 9; for (const o of others) if (x > o.x && x < o.u && y > o.y && y < o.v) { cost += 7; break; } if (free && x > B.x && x < B.u && y > B.y && y < B.v) own = 30; }
      cost += free ? 1 + own : 0; if (!best || cost < best[0]) best = [cost, [sx, sy, mx, my, ex, ey]]; }
    { const [sx, sy, mx, my, ex, ey] = best[1]; best[1] = Array.from({ length: 101 }, (_, k) => { const f = k / 100, g = 1 - f; return [g * g * sx + 2 * g * f * mx + f * f * ex, g * g * sy + 2 * g * f * my + f * f * ey]; }); }
    { const line = best[1], step = Math.hypot(line[51][0] - line[50][0], line[51][1] - line[50][1]) || 1, last = line.findLastIndex(at), k = line.findIndex((p, k) => k > last - 40 && k > 5 && hit(p, B)), end = k < 0 ? 101 : k, away = line.findLastIndex(p => hit(p, A)); best[1] = line.slice(Math.max(away + 1, Math.min(last + 1, end - Math.ceil(34 / step))), end); }
    let pts = best[1]; const long = pts.length > 1 ? Math.hypot(pts.at(-1)[0] - pts[0][0], pts.at(-1)[1] - pts[0][1]) : 0;
    if (long < 24) { const l = Math.hypot(dx, dy), ux = dx / l, uy = dy / l, edge = (b, k) => Math.min(Math.abs(ux) > .01 ? (b.u - b.x) / 2 / Math.abs(ux) : 1e9, Math.abs(uy) > .01 ? (b.v - b.y) / 2 / Math.abs(uy) : 1e9), mid = (edge(A) + l - edge(B)) / 2; pts = Array.from({ length: 13 }, (_, k) => { const f = mid - 12 + k * 2; return [A.cx + ux * f, A.cy + uy * f]; }); }
    const w = long < 24 ? 2 : 1 + t.w * 2.5, head = (p, o) => { const a = Math.atan2(p[1] - o[1], p[0] - o[0]), z = long < 24 ? 7 : 5 + w * 1.6; return `<path class="tip" d="M${p[0] + Math.cos(a) * 3} ${p[1] + Math.sin(a) * 3}L${p[0] - Math.cos(a - .5) * z} ${p[1] - Math.sin(a - .5) * z}L${p[0] - Math.cos(a + .5) * z} ${p[1] - Math.sin(a + .5) * z}Z"/>`; };
    const to = t.way !== 'used', from = t.way !== 'uses', n = Math.max(1, Math.round(6 / Math.hypot(pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]))), cut = pts.length > 2 * n + 2 ? pts.slice(from ? n : 0, to ? -n : undefined) : pts;
    return `<path class="tie" stroke-width="${w}" d="M${cut.map(p => p.map(v => v.toFixed(1)).join(' ')).join('L')}"/>${to ? head(pts.at(-1), pts.at(-4)) : ''}${from ? head(pts[0], pts[3]) : ''}`; }).join('');
}
const job = (w, here) => { const s = state(w), home = w.parts[0], to = href(w.link); return `<li class="job">${mark(w)}${to ? `<a href="${esc(to)}">Open the thread ${icon.up}</a>` : ''}${w.says ? `<span class="t">${esc(w.says)}</span>` : ''}<p class="m">${w.ticket ? esc(w.ticket) + ', ' : ''}${w.last ? `${s === 'alive' ? '' : s + ', '}last moved ${when(w.last)}` : s === 'alive' ? 'at work' : s}${home !== undefined && here !== undefined && home !== here ? `, mostly in ${esc(P.parts[home].name)}` : ''}</p></li>`; };
function panel() {
  const el = $('#part'); el.hidden = open === null; const wide = $('#stage').clientWidth >= 900; $('#stage').classList.toggle('beside', open !== null && wide); el.classList.toggle('sheet', !wide); if (open === null) return;
  const close = name => `<button type="button" class="close" aria-label="Close ${esc(name)}">${icon.close}</button>`;
  if (open === 'sea') el.innerHTML = `<h2 id="part-name" tabindex="-1">In no single part</h2>${close('this list')}<p class="does">At work on something that lies in several places, or hasn't touched any yet.</p><h3>At work</h3><ul>${nowhere().map(w => job(w)).join('')}</ul>`;
  else {
    const p = P.parts[open], who = [...mine(open), ...alsoHere(open)], says = p.week?.says.filter(s => s.ok).slice(0, 4) ?? [], t = ties(open);
    const none = [P.made.work && !who.length && 'nobody is at work here', !p.week && 'nothing has changed here in the last seven days'].filter(Boolean);
    const group = (way, label) => { const g = t.filter(x => x.way === way); return g.length ? `<dt>${label}</dt><dd>${g.map(x => `<button type="button" data-go="${x.j}">${esc(P.parts[x.j].name)}</button>`).join('')}</dd>` : ''; };
    el.innerHTML = `<h2 id="part-name" tabindex="-1">${esc(p.name)}</h2>${close(p.name)}<p class="does">${esc(p.does)}</p>` +
      (who.length ? `<h3>At work here</h3><ul>${who.map(w => job(w, open)).join('')}</ul>` : '') +
      (p.week ? `<h3>Changed this week</h3>${says.length ? `<ul class="says">${says.map(s => `<li>${esc(s.t)}</li>`).join('')}</ul>` : ''}<p class="m" style="margin-top:6px">${p.week.n.toLocaleString('en-GB')} ${p.week.n > 1 ? 'changes' : 'change'}${p.week.last ? `, the last ${when(p.week.last)}` : ''}</p>` : '') +
      (none.length ? `<p class="none">${none.join(' and ').replace(/^./, c => c.toUpperCase())}.</p>` : '') +
      (t.length ? `<h3>Hangs together with</h3><dl class="ties" style="margin:0">${group('uses', 'Uses')}${group('used', 'Used by')}${group('both', 'Both ways')}</dl>` : '') +
      `<details><summary>For programmers: ${p.files} files, ${p.lines.toLocaleString('en-GB')} lines</summary><ul style="margin-top:8px">${p.main.map(f => `<li>${esc(f)}</li>`).join('')}</ul>${p.week?.says.length ? `<p>This week, as written in the code:</p><ul style="margin-top:4px">${p.week.says.map(s => `<li>${esc(s.all)}</li>`).join('')}</ul>` : ''}</details>`;
  }
  el.scrollTop = 0; el.style.maxHeight = ''; if (wide) el.style.maxHeight = $('#land').offsetHeight + 'px';
}
const spot = i => i === 'sea' ? $('#land [data-sea]') : document.querySelector(`.label[data-i="${i}"]`);
function choose(i, how) { const was = open; open = i; panel(); draw(); panel(); keep();
  if (i !== null) { if (how !== 'start') $('#part-name').focus({ preventScroll: true }); if ($('#part').classList.contains('sheet') && spot(i)) { const r = spot(i).getBoundingClientRect(); const free = innerHeight * .38; scrollBy({ top: r.top + r.height / 2 - 52 - (free - 52) / 2, behavior: how === 'start' || matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' }); } }
  else if (was !== null) spot(was)?.focus({ preventScroll: true }); }
// What is open stands in the address. Shown inside another page, it has none of its own.
function keep() { const h = new URLSearchParams(); if (P.id !== PROGRAMS[0].id || PROGRAMS.length > 1) h.set('p', P.id); if (view !== 'map') h.set('view', view); if (view === 'map' && open !== null) h.set('part', open); if (view !== 'map' && shown.id) h.set('at', shown.id); const t = document.documentElement.dataset.theme; if (t) h.set('theme', t); try { history.replaceState(null, '', '#' + h); } catch {} }
function fit() { size = $('#stage').clientWidth + 'x' + innerHeight; if (view !== 'map' || !P.map) return; panel(); draw(); panel(); }

// The three views. A drawing that isn't built in has no tab.
const VIEWS = { map: 'Map', ...(DRAWINGS.ways ? { ways: 'Workflows' } : {}), ...(DRAWINGS.work ? { work: 'Work' } : {}) };
const ctx = name => ({ parts: P.parts.map(p => ({ name: p.name, does: p.does, heat: heat(p) })), inset, workers: i => [...mine(i), ...alsoHere(i)], go, when, since, now: () => NOW() / 1000, icon, esc, href, keep: id => { shown.id = id ?? null; keep(); }, start: shown.id ?? null, waits: P.waits });
function show(name, id, how) { if (typeof id === 'string' && /^\d+$/.test(id) && (!VIEWS[name] || name === 'map')) id = +id;
  view = VIEWS[name] ? name : 'map'; shown.drawn?.destroy?.(); shown = { id: view === 'map' ? null : id ?? null };
  $('#views').hidden = Object.keys(VIEWS).length < 2; $('#views').innerHTML = Object.entries(VIEWS).map(([k, t]) => `<a href="#p=${esc(P.id)}&view=${k}" data-v="${k}"${k === view ? ' aria-current="page"' : ''}>${t}</a>`).join('');
  $('#stage').hidden = view !== 'map' || !P.map; for (const k of ['ways', 'work']) { $('#' + k).hidden = view !== k; $('#' + k).innerHTML = ''; }
  let none = $('#none'); none?.remove(); if (view === 'map' && !P.map) $('#stage').insertAdjacentHTML('afterend', '<p class="empty" id="none">No map has been sent yet.<small>It draws itself from the code as soon as this program sends one.</small></p>');
  $('#key').hidden = $('#drawn').hidden = view !== 'map' || !P.map; open = null;
  if (view === 'map') { fit(); if (P.map && id !== undefined && id !== null && (id === 'sea' ? nowhere().length : P.parts[id])) choose(id, how); else keep(); }
  else { shown.drawn = DRAWINGS[view].draw($('#' + view), P[view], ctx(view)); keep(); }
}
function go(name, id) { show(name, id); if (name !== 'map') document.querySelector('#views [aria-current]')?.focus({ preventScroll: true }); $('#views').scrollIntoView({ block: 'nearest' }); }
function program(id, how) {
  P = PROGRAMS.find(p => p.id === id) ?? PROGRAMS[0]; document.body.classList.toggle('old', !!P.made.work && old(P.made.work));
  document.title = P.name; $('#title').textContent = P.name;
  $('#programs').hidden = PROGRAMS.length < 2; $('#programs').innerHTML = PROGRAMS.map(p => `<a href="#p=${esc(p.id)}" data-p="${esc(p.id)}"${p.id === P.id ? ' aria-current="page"' : ''}>${esc(p.name)}${p.waits.length && p.id !== P.id ? `<span class="count" title="Waits for you there">${p.waits.length}<span class="sr-only"> waits for you</span></span>` : ''}</a>`).join('');
  waits(); $('#say').innerHTML = sentence(); $('#live').innerHTML = live();
  $('#key').innerHTML = '<span>Larger: more code</span>' + (P.parts.some(p => p.week) ? '<span><span class="sw" aria-hidden="true"><i></i><i></i><i></i><i></i></span>Greener: changed more this week</span>' : '');
  $('#drawn').innerHTML = P.made.map ? `Drawn ${when(P.made.map)}${P.commit ? ` from version <span class="hash">${esc(String(P.commit).slice(0, 9))}</span> of the code` : ''}` : '';
  const start = how === 'start'; show(start ? q.get('view') ?? 'map' : view, start ? q.get(q.get('view') && q.get('view') !== 'map' ? 'at' : 'part') : null, 'start');
}
// The land once more, small: which parts light up, and with an order the way across them.
function inset(el, { lit = [], order = [] } = {}) {
  if (!P.map) return; const m = P.map.wide, on = new Set(lit.concat(order)), pts = order.filter((k, i) => m.parts[k] && k !== order[i - 1]).map(k => m.parts[k].mid.map((v, j) => v * (j ? m.H : m.W) / 100));
  el.classList.add('inset'); el.innerHTML = `<svg viewBox="0 0 ${m.W} ${m.H}" role="img" aria-label="${esc(on.size ? 'On the map: ' + [...on].filter(k => P.parts[k]).map(k => P.parts[k].name).join(', ') : 'The map')}">${m.parts.map((p, i) => `<path class="in${on.has(i) ? ' lit' : ''}" d="${p.d}"/>`).join('')}<path class="coast" d="${m.coast}"/>${pts.length > 1 ? `<path class="way" d="M${pts.map(p => p.map(v => v.toFixed(1)).join(' ')).join('L')}"/>` : ''}${pts.map(p => `<circle class="stop" cx="${p[0]}" cy="${p[1]}" r="13"/>`).join('')}</svg>`;
}
$('#programs').addEventListener('click', e => { const a = e.target.closest('a'); if (!a) return; e.preventDefault(); shown.id = null; program(a.dataset.p); document.querySelector('#programs [aria-current]').focus(); });
$('#views').addEventListener('click', e => { const a = e.target.closest('a'); if (!a) return; e.preventDefault(); show(a.dataset.v, null); document.querySelector('#views [aria-current]').focus(); });
const land = $('#land'), at = e => { const t = e.target.closest('[data-i]'); return t ? +t.dataset.i : null; };
land.addEventListener('click', e => { if (e.target.closest('a')) return; if (e.target.closest('[data-sea]')) { choose(open === 'sea' ? null : 'sea'); return; } const i = at(e); if (i !== null) choose(i === open ? null : i); else if (open !== null) choose(null); });
const warm = i => { land.querySelectorAll('.edge').forEach(p => p.classList.toggle('hot', +p.dataset.e === i)); if (open === null || open === 'sea') arrows(i); };
land.addEventListener('pointerover', e => { if (e.pointerType === 'mouse') warm(at(e)); }); land.addEventListener('pointerleave', () => warm(null));
land.addEventListener('focusin', e => { if (e.target.matches(':focus-visible')) warm(at(e)); }); land.addEventListener('focusout', () => warm(null));
land.addEventListener('keydown', e => { const v = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key]; if (!v) return; e.preventDefault(); const c = b => { const r = b.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; }, [x, y] = c(e.target); let best;
  for (const b of land.querySelectorAll('.label')) { const [u, w] = c(b), f = (u - x) * v[0] + (w - y) * v[1], s = Math.abs((u - x) * v[1]) + Math.abs((w - y) * v[0]); if (f > 8) { const k = f + 2 * s; if (!best || k < best[0]) best = [k, b]; } } best?.[1].focus(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape' && view === 'map' && open !== null) choose(null); });
$('#part').addEventListener('click', e => { if (e.target.closest('.close')) choose(null); const g = e.target.closest('[data-go]'); if (g) choose(+g.dataset.go); });
$('#say').addEventListener('click', e => { const g = e.target.closest('[data-go]'); if (g) { if (view !== 'map') show('map'); choose(+g.dataset.go); } });
document.querySelectorAll('[name=theme]').forEach(r => { r.checked = r.value === (q.get('theme') ?? ''); r.onchange = () => { r.value ? document.documentElement.dataset.theme = r.value : delete document.documentElement.dataset.theme; keep(); }; }); if (q.get('theme')) document.documentElement.dataset.theme = q.get('theme');
new ResizeObserver(() => { if (P && document.querySelector('#stage').clientWidth + 'x' + innerHeight !== size) fit(); }).observe(document.querySelector('#stage')); addEventListener('resize', () => { if (P) fit(); });
// Every size is measured, so the letters have to be there first.
const loaded = Promise.all(['500 16px Newsreader', '400 14px "Schibsted Grotesk"', '600 12px "Schibsted Grotesk"'].map(f => document.fonts.load(f)));
loaded.catch(() => {}).then(() => {
  program(q.get('p'), 'start'); document.documentElement.dataset.ready = '1'; });
