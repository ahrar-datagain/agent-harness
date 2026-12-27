// Places the parts of a program on a land: areas follow the size, linked parts lie side by side.
// Pure: numbers in, shapes out, no DOM and no files. The same data gives the same land, and earlier
// `places` are the start of the next drawing, so that everything stays where a person knows it.
const hash = s => { let h = 2166136261; for (const c of s) h = Math.imul(h ^ c.charCodeAt(0), 16777619); return h >>> 0; };
const rng = s => () => { s = s + 0x6D2B79F5 | 0; let t = Math.imul(s ^ s >>> 15, 1 | s); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
const area = p => { let a = 0; for (let i = 0; i < p.length; i++) { const [x, y] = p[i], [u, v] = p[(i + 1) % p.length]; a += x * v - u * y; } return a / 2; };
const centre = p => { let a = 0, cx = 0, cy = 0; for (let i = 0; i < p.length; i++) { const [x, y] = p[i], [u, v] = p[(i + 1) % p.length], k = x * v - u * y; a += k; cx += (x + u) * k; cy += (y + v) * k; } return [cx / (3 * a), cy / (3 * a)]; };
const clip = (p, nx, ny, c) => { let cut = false; for (let i = 0; i < p.length; i++) if (nx * p[i][0] + ny * p[i][1] - c > 0) { cut = true; break; } if (!cut) return p; // most lines miss the cell
  const o = []; for (let i = 0; i < p.length; i++) { const a = p[i], b = p[(i + 1) % p.length], da = nx * a[0] + ny * a[1] - c, db = nx * b[0] + ny * b[1] - c; if (da <= 0) o.push(a); if (da < 0 && db > 0 || da > 0 && db < 0) { const t = da / (da - db); o.push([a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])]); } } return o; };
// Most sites are too far away to touch a cell, and its reach alone says so (squared and times four): clipping by every one, sixty parts took twelve seconds.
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

function shape(seed, W, H, n = 3.1) { // a convex land, a little different for every program
  const r = rng(seed), k = [2, 3, 5].map(f => [f, (r() - .5) * .16 / Math.sqrt(f - 1), r() * 6.28]), p = [];
  for (let i = 0; i < 90; i++) { const t = i / 90 * 2 * Math.PI, c = Math.cos(t), s = Math.sin(t); let q = (Math.abs(c) ** n + Math.abs(s) ** n) ** (-1 / n); for (const [f, a, o] of k) q *= 1 + a * Math.cos(f * t + o); p.push([q * c, q * s]); }
  const x = p.map(a => a[0]), y = p.map(a => a[1]), x0 = Math.min(...x), x1 = Math.max(...x), y0 = Math.min(...y), y1 = Math.max(...y);
  const q = p.map(([a, b]) => [(a - x0) / (x1 - x0) * W, (b - y0) / (y1 - y0) * H]).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const half = q => { const o = []; for (const c of q) { while (o.length > 1) { const [a, b] = o.slice(-2); if ((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) > 0) break; o.pop(); } o.push(c); } o.pop(); return o; };
  return [...half(q), ...half([...q].reverse())];
}
function place(d, W, H, damp, stretch, from, stay) { // stay: these are the places a person knows already, so one try from exactly there
  const n = d.parts.length, w = W / stretch, land = shape(hash(d.project), w, H), all = Math.abs(area(land));
  const m = d.parts.map(p => p.lines ** damp), sum = m.reduce((a, b) => a + b), want = m.map(x => x / sum * all);
  const near = Array.from({ length: n }, () => Array(n).fill(0));
  for (const l of d.links) { const a = l.from, b = l.to, v = l.weight / Math.sqrt(d.parts[a].lines * d.parts[b].lines); near[a][b] += v; near[b][a] += v; }
  const top = Math.max(...near.flat()) || 1;
  // Weights until every area is right, places towards the middle of their cell. A try stops as soon as its areas are right (rounds = 0);
  // what is drawn gets all rounds, so that the next drawing begins where this one came to rest.
  const settle = (s, rounds) => { let c = cells(land, s);
    for (let k = 0; k < (rounds || 420); k++) {
      s.forEach((a, i) => { const p = c[i]; if (p.length > 2) { const [x, y] = centre(p); a.x += (x - a.x) * .6; a.y += (y - a.y) * .6; } else a.w += want[i] * .3; });
      c = cells(land, s);
      s.forEach((a, i) => { a.w += (want[i] - Math.abs(area(c[i]))) * .16; });
      const mean = s.reduce((t, a) => t + a.w, 0) / n; s.forEach(a => { a.w -= mean; });
      c = cells(land, s); if (!rounds && k > 40 && k % 10 === 0 && c.every((p, i) => Math.abs(Math.abs(area(p)) / want[i] - 1) < 5e-3)) break;
    }
    return c; };
  let best;
  // A try costs the square of the parts, so many parts get fewer: sixty are drawn in about a second, as twenty are.
  const tries = stay ? 1 : Math.max(4, Math.round((from ? 36 : 24) * Math.min(1, (16 / n) ** 2)));
  for (let turn = 0; turn < tries; turn++) {
    const r = rng(hash(d.project) + turn), c = centre(land);
    const s = d.parts.map((p, i) => from ? { x: Math.min(.94, Math.max(.06, from[i][0] + (turn ? (r() - .5) * .3 : 0))) * w, y: Math.min(.95, Math.max(.05, from[i][1] + (turn ? (r() - .5) * .3 : 0))) * H, w: 0 } : { x: c[0] + (r() - .5) * w * .7, y: c[1] + (r() - .5) * H * .7, w: 0 });
    if (!from) for (let k = 0; k < 300; k++) { const f = s.map(() => [0, 0]); for (let i = 0; i < n; i++) for (let j = 0; j < n; j++) if (i !== j) { const dx = s[j].x - s[i].x, dy = s[j].y - s[i].y, l = Math.hypot(dx, dy) || 1, ideal = (Math.sqrt(want[i]) + Math.sqrt(want[j])) * (.95 - .45 * near[i][j] / top); const g = (l - ideal) / l * (l < ideal ? .12 : .02 + .1 * near[i][j] / top); f[i][0] += dx * g; f[i][1] += dy * g; } s.forEach((a, i) => { a.x = Math.min(w * .94, Math.max(w * .06, a.x + f[i][0] * .5)); a.y = Math.min(H * .94, Math.max(H * .06, a.y + f[i][1] * .5)); }); }
    const c2 = settle(s, stay ? 420 : 0);
    const off = Math.max(...c2.map((p, i) => Math.abs(Math.abs(area(p)) / want[i] - 1)));
    let far = 0, tot = 0; for (let i = 0; i < n; i++) for (let j = 0; j < i; j++) { far += near[i][j] * Math.hypot(s[i].x - s[j].x, s[i].y - s[j].y); tot += near[i][j]; }
    let thin = 0; c2.forEach(p => { if (p.length > 2) { const xs = p.map(a => a[0]), ys = p.map(a => a[1]), q = (Math.max(...xs) - Math.min(...xs)) / (Math.max(...ys) - Math.min(...ys)); thin += Math.max(0, Math.abs(Math.log(q)) - .35); } });
    let turned = 0; if (from) for (let i = 0; i < n; i++) for (let j = 0; j < i; j++) for (const [q, v, u] of [[0, s[i].x - s[j].x, w], [1, s[i].y - s[j].y, H]]) { const was = from[i][q] - from[j][q]; if (Math.abs(was) > .18 && was * v < 0) turned += Math.abs(was) + Math.abs(v / u); }
    const cost = from ? turned + thin * .25 + off * 2 : (tot ? far / tot / Math.sqrt(all) : 0) + thin * .12 + off * 2;
    if (!best || cost < best.cost) best = { cost, c: c2, s, off, w, turned };
  }
  if (!stay) { best.c = settle(best.s, 420); best.off = Math.max(...best.c.map((p, i) => Math.abs(Math.abs(area(p)) / want[i] - 1))); }
  return { cells: best.c.map(p => p.map(([x, y]) => [x * stretch, y])), at: best.s.map(a => [a.x / best.w, a.y / H]), off: best.off, turned: best.turned, land: land.map(([x, y]) => [x * stretch, y]) };
}
// Bays and bends: one movement of the whole plane, so that two neighbours keep the same border.
function bend(seed, W, H, amp) {
  const r = rng(seed), g = [];
  const wave = (len, a, n) => { for (let i = 0; i < n; i++) { const t = r() * 6.283; g.push([Math.cos(t) / len * 6.283, Math.sin(t) / len * 6.283, r() * 6.283, a * (r() - .5) * 2, a * (r() - .5) * 2, len]); } };
  wave(260, amp, 4); wave(110, amp * .55, 6); wave(46, amp * .3, 7); wave(22, amp * .13, 7);
  const f = ([x, y]) => { let u = x, v = y; for (const [a, b, o, p, q] of g) { const s = Math.sin(a * x + b * y + o); u += p * s; v += q * s; } return [u, v]; };
  // The plane may bend but never fold: the short waves are made flatter until every little square keeps its side up.
  // How often they are flattened is searched by halves, and the slopes are worked out, not measured: that was nearly all of the time of a drawing.
  const flat = (w, k) => w[5] < 40 ? .9 ** k : w[5] < 200 ? .9 ** Math.max(0, k - 12) : 1;
  const open = k => { const h = g.map(w => [w[0], w[1], w[2], w[3] * flat(w, k), w[4] * flat(w, k)]);
    for (let x = -20; x < W + 20; x += 8) for (let y = -20; y < H + 20; y += 8) { let ux = 1, uy = 0, vx = 0, vy = 1; for (let i = 0; i < h.length; i++) { const w = h[i], c = Math.cos(w[0] * x + w[1] * y + w[2]), p = w[3] * c, q = w[4] * c; ux += p * w[0]; uy += p * w[1]; vx += q * w[0]; vy += q * w[1]; } if (ux * vy - uy * vx <= .2) return false; } return true; };
  if (!open(0)) { let lo = 0, hi = 40; while (hi - lo > 1) { const m = lo + hi >> 1; open(m) ? hi = m : lo = m; } for (const w of g) { const a = flat(w, hi); w[3] *= a; w[4] *= a; } }
  return f;
}
const dense = (p, step) => p.flatMap((a, i) => { const b = p[(i + 1) % p.length], k = Math.max(1, Math.round(Math.hypot(b[0] - a[0], b[1] - a[1]) / step)); return Array.from({ length: k }, (_, t) => [a[0] + (b[0] - a[0]) * t / k, a[1] + (b[1] - a[1]) * t / k]); });
const inside = (p, x, y) => { let c = false; for (let i = 0, j = p.length - 1; i < p.length; j = i++) if (p[i][1] > y !== p[j][1] > y && x < (p[j][0] - p[i][0]) * (y - p[i][1]) / (p[j][1] - p[i][1]) + p[i][0]) c = !c; return c; };
function room(p, maxW, best = [1.15, 2.3]) { // the largest box for the name
  const g = 5, xs = p.map(a => a[0]), ys = p.map(a => a[1]), x0 = Math.min(...xs), y0 = Math.min(...ys), nx = Math.ceil((Math.max(...xs) - x0) / g), ny = Math.ceil((Math.max(...ys) - y0) / g);
  const h = Array(nx).fill(0); let top = [0];
  for (let j = 0; j < ny; j++) { for (let i = 0; i < nx; i++) h[i] = inside(p, x0 + (i + .5) * g, y0 + (j + .5) * g) ? h[i] + 1 : 0;
    for (let i = 0; i < nx; i++) { let m = Infinity; for (let k = i; k < nx && h[k]; k++) { m = Math.min(m, h[k]); const w = (k - i + 1) * g, t = m * g, q = w / t; const v = Math.min(w, maxW) * t * (q < best[0] ? (q / best[0]) ** 1.2 : q > best[1] ? (best[1] / q) ** .7 : 1); if (v > top[0]) top = [v, x0 + i * g, y0 + (j - m + 1) * g, w, t]; } } }
  return [top[1] + 4, top[2] + 3, top[3] - 8, top[4] - 6];
}
const path = p => 'M' + p.map(([x, y]) => `${+x.toFixed(1)} ${+y.toFixed(1)}`).join('L') + 'Z';
// (kept for the page: which parts touch)
export function neighbours(c) { const key = c.map(p => p.map(a => a.map(v => Math.round(v)))); return c.map((_, i) => c.map((_, j) => j).filter(j => j !== i && key[i].filter(a => key[j].some(b => Math.abs(a[0] - b[0]) < 2 && Math.abs(a[1] - b[1]) < 2)).length > 1)); }

// map: the body of kind "map". Gives the two lands (wide, tall) and the places to hand in the next time.
export function layMap(map) {
  const ids = map.parts.map(p => String(p.id)), at = new Map(ids.map((k, i) => [k, i]));
  const d = { project: String(map.project ?? ''), parts: map.parts.map(p => ({ lines: Math.max(1, +p.lines || 1) })),
    links: (map.links ?? []).map(l => ({ from: at.get(String(l.from)), to: at.get(String(l.to)), weight: +l.weight || 0 })).filter(l => l.from !== undefined && l.to !== undefined && l.from !== l.to) };
  const seed = hash(d.project);
  const files = map.parts.map(p => (p.main_files ?? []).map(String)), of = map.places?.of;
  // A part is found again by its main files: its number is only its rank by size and its name is given anew.
  const was = ids.map((k, i) => { if (!of || !files[i].length) return k; let best = null; for (const [o, f] of Object.entries(of)) { const n = files[i].filter(x => f.includes(x)).length; if (n && (!best || n > best[1])) best = [o, n]; } return best?.[0]; });
  const first = was.map((k, i) => k !== undefined && was.indexOf(k) === i ? k : undefined);
  const known = key => { const p = map.places?.[key]; if (!p) return null; const has = first.map(k => k !== undefined && Array.isArray(p[k]) && p[k].length === 2 && p[k].every(Number.isFinite) ? p[k] : null); if (has.filter(Boolean).length < Math.max(2, ids.length / 2)) return null;
    return has.map((q, i) => { if (q) return q; // a new part begins beside the one it hangs together with most
      const l = d.links.filter(l => l.from === i && has[l.to] || l.to === i && has[l.from]).sort((a, b) => b.weight - a.weight)[0], [x, y] = l ? has[l.from === i ? l.to : l.from] : [.5, .5], r = rng(hash(files[i][0] ?? ids[i])); return [x + (r() - .5) * .1, y + (r() - .5) * .1]; }); };
  const one = (key, W, H, damp, stretch, amp, from, maxW, best) => {
    const pad = amp * 2.1, stay = known(key), l = place(d, W - 2 * pad, H - 2 * pad, damp, stretch, stay ?? from, !!stay), f = bend(seed + 7, W, H, amp), warp = p => dense(p, key === 'wide' ? 7 : 6).map(f).map(([x, y]) => [x + pad, y + pad]);
    const c = l.cells.map(warp), coast = warp(l.land), pc = ([x, y]) => [+(x / W * 100).toFixed(2), +(y / H * 100).toFixed(2)];
    return { at: l.at, off: l.off, out: { W, H, coast: path(coast), parts: c.map(p => ({ d: path(p), mid: pc(p.length ? centre(p) : [W / 2, H / 2]), box: best.map(q => room(p, maxW, q)).map(b => [b[0] / W * 100, b[1] / H * 100, b[2] / W * 100, b[3] / H * 100].map(v => +v.toFixed(2))) })) } };
  };
  const wide = one('wide', 1152, 600, .8, 1.3, 11, null, 260, [[1.15, 2.3], [2, 3.2]]), tall = one('tall', 358, 640, .5, 1.12, 5, wide.at, 190, [[1, 1.8], [1.5, 2.6]]);
  const keep = at => Object.fromEntries(ids.map((k, i) => [k, at[i].map(v => +v.toFixed(4))]));
  return { wide: wide.out, tall: tall.out, places: { wide: keep(wide.at), tall: keep(tall.at), of: Object.fromEntries(ids.map((k, i) => [k, files[i]])) }, off: [wide.off, tall.off] };
}
