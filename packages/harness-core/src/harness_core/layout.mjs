import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const hash = s => { let h = 2166136261; for (const c of s) h = Math.imul(h ^ c.charCodeAt(0), 16777619); return h >>> 0; };
const rng = s => () => { s = s + 0x6D2B79F5 | 0; let t = Math.imul(s ^ s >>> 15, 1 | s); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
const area = p => { let a = 0; for (let i = 0; i < p.length; i++) { const [x, y] = p[i], [u, v] = p[(i + 1) % p.length]; a += x * v - u * y; } return a / 2; };
const centre = p => { let a = 0, cx = 0, cy = 0; for (let i = 0; i < p.length; i++) { const [x, y] = p[i], [u, v] = p[(i + 1) % p.length], k = x * v - u * y; a += k; cx += (x + u) * k; cy += (y + v) * k; } return [cx / (3 * a), cy / (3 * a)]; };
const clip = (p, nx, ny, c) => { let cut = false; for (let i = 0; i < p.length; i++) if (nx * p[i][0] + ny * p[i][1] - c > 0) { cut = true; break; } if (!cut) return p;
  const o = []; for (let i = 0; i < p.length; i++) { const a = p[i], b = p[(i + 1) % p.length], da = nx * a[0] + ny * a[1] - c, db = nx * b[0] + ny * b[1] - c; if (da <= 0) o.push(a); if (da < 0 && db > 0 || da > 0 && db < 0) { const t = da / (da - db); o.push([a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])]); } } return o; };
function cells(land, s) {
  const n = s.length, xs = new Float64Array(n), ys = new Float64Array(n), ws = new Float64Array(n), out = [];
  for (let i = 0; i < n; i++) { xs[i] = s[i].x; ys[i] = s[i].y; ws[i] = s[i].w; }
  for (let i = 0; i < n; i++) {
    const ax = xs[i], ay = ys[i], aw = ws[i], reach = p => { let r = 0; for (let k = 0; k < p.length; k++) { const u = p[k][0] - ax, v = p[k][1] - ay, q = u * u + v * v; if (q > r) r = q; } return r * 4; };
    let p = land, far = reach(p);
    for (let j = 0; j < n && p.length; j++) if (j !== i) {
      const dx = xs[j] - ax, dy = ys[j] - ay, d = dx * dx + dy * dy, t = d + aw - ws[j]; if (t > 0 && t * t > d * far) continue;
      const cut = clip(p, 2 * dx, 2 * dy, xs[j] ** 2 + ys[j] ** 2 - ws[j] - (ax ** 2 + ay ** 2 - aw)); if (cut !== p) { p = cut; far = reach(p); }
    }
    out.push(p);
  }
  return out;
}

function shape(seed, W, H, n = 3.1) {
  const r = rng(seed), k = [2, 3, 5].map(f => [f, (r() - .5) * .16 / Math.sqrt(f - 1), r() * 6.28]), p = [];
  for (let i = 0; i < 90; i++) { const t = i / 90 * 2 * Math.PI, c = Math.cos(t), s = Math.sin(t); let q = (Math.abs(c) ** n + Math.abs(s) ** n) ** (-1 / n); for (const [f, a, o] of k) q *= 1 + a * Math.cos(f * t + o); p.push([q * c, q * s]); }
  const x = p.map(a => a[0]), y = p.map(a => a[1]), x0 = Math.min(...x), x1 = Math.max(...x), y0 = Math.min(...y), y1 = Math.max(...y);
  const q = p.map(([a, b]) => [(a - x0) / (x1 - x0) * W, (b - y0) / (y1 - y0) * H]).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const half = q => { const o = []; for (const c of q) { while (o.length > 1) { const [a, b] = o.slice(-2); if ((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) > 0) break; o.pop(); } o.push(c); } o.pop(); return o; };
  return [...half(q), ...half([...q].reverse())];
}
const ROUNDS = 420;
const triesFor = (n, from) => Math.max(4, Math.round((from ? 36 : 24) * Math.min(1, (16 / n) ** 2)));
function place(d, W, H, damp, stretch, from, stay) {
  const n = d.parts.length, w = W / stretch, land = shape(hash(d.project), w, H), all = Math.abs(area(land));
  const m = d.parts.map(p => p.lines ** damp), sum = m.reduce((a, b) => a + b), want = m.map(x => x / sum * all);
  const near = Array.from({ length: n }, () => Array(n).fill(0));
  for (const l of d.links) { const a = l.from, b = l.to, v = l.weight / Math.sqrt(d.parts[a].lines * d.parts[b].lines); near[a][b] += v; near[b][a] += v; }
  const top = Math.max(...near.flat()) || 1;
  const settle = (s, rounds) => { let c = cells(land, s);
    for (let k = 0; k < (rounds || ROUNDS); k++) {
      s.forEach((a, i) => { const p = c[i]; if (p.length > 2) { const [x, y] = centre(p); a.x += (x - a.x) * .6; a.y += (y - a.y) * .6; } else a.w += want[i] * .3; });
      c = cells(land, s);
      s.forEach((a, i) => { a.w += (want[i] - Math.abs(area(c[i]))) * .16; });
      const mean = s.reduce((t, a) => t + a.w, 0) / n; s.forEach(a => { a.w -= mean; });
      c = cells(land, s); if (!rounds && k > 40 && k % 10 === 0 && c.every((p, i) => Math.abs(Math.abs(area(p)) / want[i] - 1) < 5e-3)) break;
    }
    return c; };
  let best;
  const tries = stay ? 1 : triesFor(n, from);
  for (let turn = 0; turn < tries; turn++) {
    const r = rng(hash(d.project) + turn), c = centre(land);
    const s = d.parts.map((p, i) => from ? { x: Math.min(.94, Math.max(.06, from[i][0] + (turn ? (r() - .5) * .3 : 0))) * w, y: Math.min(.95, Math.max(.05, from[i][1] + (turn ? (r() - .5) * .3 : 0))) * H, w: 0 } : { x: c[0] + (r() - .5) * w * .7, y: c[1] + (r() - .5) * H * .7, w: 0 });
    if (!from) for (let k = 0; k < 300; k++) { const f = s.map(() => [0, 0]); for (let i = 0; i < n; i++) for (let j = 0; j < n; j++) if (i !== j) { const dx = s[j].x - s[i].x, dy = s[j].y - s[i].y, l = Math.hypot(dx, dy) || 1, ideal = (Math.sqrt(want[i]) + Math.sqrt(want[j])) * (.95 - .45 * near[i][j] / top); const g = (l - ideal) / l * (l < ideal ? .12 : .02 + .1 * near[i][j] / top); f[i][0] += dx * g; f[i][1] += dy * g; } s.forEach((a, i) => { a.x = Math.min(w * .94, Math.max(w * .06, a.x + f[i][0] * .5)); a.y = Math.min(H * .94, Math.max(H * .06, a.y + f[i][1] * .5)); }); }
    const c2 = settle(s, stay ? ROUNDS : 0);
    const off = Math.max(...c2.map((p, i) => Math.abs(Math.abs(area(p)) / want[i] - 1)));
    let far = 0, tot = 0; for (let i = 0; i < n; i++) for (let j = 0; j < i; j++) { far += near[i][j] * Math.hypot(s[i].x - s[j].x, s[i].y - s[j].y); tot += near[i][j]; }
    let thin = 0; c2.forEach(p => { if (p.length > 2) { const xs = p.map(a => a[0]), ys = p.map(a => a[1]), q = (Math.max(...xs) - Math.min(...xs)) / (Math.max(...ys) - Math.min(...ys)); thin += Math.max(0, Math.abs(Math.log(q)) - .35); } });
    let turned = 0; if (from) for (let i = 0; i < n; i++) for (let j = 0; j < i; j++) for (const [q, v, u] of [[0, s[i].x - s[j].x, w], [1, s[i].y - s[j].y, H]]) { const was = from[i][q] - from[j][q]; if (Math.abs(was) > .18 && was * v < 0) turned += Math.abs(was) + Math.abs(v / u); }
    const cost = from ? turned + thin * .25 + off * 2 : (tot ? far / tot / Math.sqrt(all) : 0) + thin * .12 + off * 2;
    if (!best || cost < best.cost) best = { cost, s };
  }
  if (!stay) settle(best.s, ROUNDS);
  return best.s.map(a => [a.x / w, a.y / H]);
}

function places(map) {
  const ids = map.parts.map(p => String(p.id)), at = new Map(ids.map((k, i) => [k, i]));
  const d = { project: String(map.project ?? ''), parts: map.parts.map(p => ({ lines: Math.max(1, +p.lines || 1) })),
    links: (map.links ?? []).map(l => ({ from: at.get(String(l.from)), to: at.get(String(l.to)), weight: +l.weight || 0 })).filter(l => l.from !== undefined && l.to !== undefined && l.from !== l.to) };
  const files = map.parts.map(p => (p.main_files ?? []).map(String)), of = map.places?.of;
  const was = ids.map((k, i) => { if (!of || !files[i].length) return k; let best = null; for (const [o, f] of Object.entries(of)) { const n = files[i].filter(x => f.includes(x)).length; if (n && (!best || n > best[1])) best = [o, n]; } return best?.[0]; });
  const first = was.map((k, i) => k !== undefined && was.indexOf(k) === i ? k : undefined);
  const known = key => { const p = map.places?.[key]; if (!p) return null; const has = first.map(k => k !== undefined && Array.isArray(p[k]) && p[k].length === 2 && p[k].every(Number.isFinite) ? p[k] : null); if (has.filter(Boolean).length < Math.max(2, ids.length / 2)) return null;
    return has.map((q, i) => { if (q) return q;
      const l = d.links.filter(l => l.from === i && has[l.to] || l.to === i && has[l.from]).sort((a, b) => b.weight - a.weight)[0], [x, y] = l ? has[l.from === i ? l.to : l.from] : [.5, .5], r = rng(hash(files[i][0] ?? ids[i])); return [x + (r() - .5) * .1, y + (r() - .5) * .1]; }); };
  const wide = known('wide'), tall = known('tall');
  const pad = 2 * 2.1;
  const across = place(d, 1152 - pad * 11, 600 - pad * 11, .8, 1.3, wide, !!wide);
  const down = place(d, 358 - pad * 5, 640 - pad * 5, .5, 1.12, tall ?? across, !!tall);
  const keep = at => Object.fromEntries(ids.map((k, i) => [k, at[i].map(v => +v.toFixed(4))]));
  return { wide: keep(across), tall: keep(down), of: Object.fromEntries(ids.map((k, i) => [k, files[i]])) };
}

function read(name) {
  try {
    const body = JSON.parse(readFileSync(join(process.argv[2], name), 'utf8'));
    if (body && typeof body === 'object' && !Array.isArray(body) && (body.format === undefined || body.format === 1)) return body;
  } catch (error) {
    if (error.code !== 'ENOENT' && !(error instanceof SyntaxError)) throw error;
  }
}

const map = read('map.json');
if (Array.isArray(map?.parts)) {
  const parts = map.parts.filter(p => p && typeof p === 'object').map((p, id) => ({ id, ...p }));
  if (parts.length) process.stdout.write(JSON.stringify(places({ ...map, parts, places: map.places ?? read('places.json') })));
}
