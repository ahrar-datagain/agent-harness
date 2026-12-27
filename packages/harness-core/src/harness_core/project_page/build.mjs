// The page of your programs, one HTML file that loads nothing from elsewhere.
//
//   node build.mjs DATA OUT.html
//
// DATA has one folder for each program, with the bodies map.json, ways.json, work.json and live.json in it
// (each may be missing). Where the parts lie is kept in places.json beside them and is the start of the next
// drawing, so that a part stays where a person knows it. A body that can't be read is said and left out.
import fs from 'node:fs'; import path from 'node:path';
import { layMap } from './layout.mjs'; import { plain, title, piece } from './words.mjs';

const [data, out] = process.argv.slice(2); if (!data || !out) { console.error('node build.mjs DATA OUT.html'); process.exit(2); }
const here = new URL('.', import.meta.url), R = f => fs.readFileSync(new URL(f, here), 'utf8'), has = f => fs.existsSync(new URL(f, here));
const read = f => { if (!fs.existsSync(f)) return null; try { const b = JSON.parse(fs.readFileSync(f, 'utf8')); if (!b || typeof b !== 'object' || Array.isArray(b)) throw new Error('no object'); if (b.format !== undefined && b.format !== 1) throw new Error(`format ${b.format}, this page knows 1`); return b; } catch (e) { console.error(`${f} is left out: ${e.message}`); return null; } };
const list = x => Array.isArray(x) ? x.filter(y => y && typeof y === 'object') : [], number = x => Number.isFinite(+x) ? +x : 0;

// A part's number is only its rank by size. Workflows that name another commit than the map may count otherwise:
// a step whose file is a main file of a part lies in that part, and the numbers of the others hold only if all of those do.
function numbering(map, ways, parts, n) {
  const a = String(map?.commit ?? ''), b = String(ways?.commit ?? ''), steps = list(ways?.steps); if (!a || !b || a.startsWith(b) || b.startsWith(a)) return s => n(s.part);
  const file = s => { const at = String(s.at ?? ''), i = at ? parts.findIndex(p => (p.main_files ?? []).some(f => at === f || at.startsWith(f + ':'))) : -1; return i < 0 ? undefined : i; };
  const told = new Map(); for (const s of steps) { const i = file(s), k = String(s.part); if (i !== undefined && s.part !== undefined) told.set(k, told.has(k) && told.get(k) !== i ? undefined : i); }
  const holds = told.size > 0 && [...told].every(([k, i]) => n(k) === i);
  return s => file(s) ?? (told.has(String(s.part)) ? told.get(String(s.part)) : holds ? n(s.part) : undefined);
}
function program(dir) {
  const at = path.join(data, dir), [map, ways, work, live] = ['map', 'ways', 'work', 'live'].map(k => read(path.join(at, k + '.json')));
  const parts = list(map?.parts), index = new Map(parts.map((p, i) => [String(p.id ?? i), i])), n = k => index.get(String(k)), kept = path.join(at, 'places.json');
  let land = null; if (parts.length) { const l = layMap({ ...map, parts: parts.map((p, i) => ({ id: i, ...p })), places: map.places ?? read(kept) ?? undefined }); land = { wide: l.wide, tall: l.tall }; fs.writeFileSync(kept, JSON.stringify(l.places)); }
  const lies = numbering(map, ways, parts, n), units = list(work?.units).map(u => ({ ...u, parts: (Array.isArray(u.parts) ? u.parts : []).map(n).filter(i => i !== undefined) }));
  return { id: dir, name: title(map?.project ?? dir), commit: map?.commit ?? '', made: { map: number(map?.made), work: number(work?.made), ways: number(ways?.made) }, map: land,
    parts: parts.map(p => ({ name: String(p.name ?? ''), does: String(p.does ?? ''), files: number(p.files), lines: number(p.lines), main: (p.main_files ?? []).map(String), week: number(p.week?.commits) ? { n: number(p.week.commits), last: number(p.week.last), says: (p.week.says ?? []).map(plain) } : null })),
    links: list(map?.links).map(l => [n(l.from), n(l.to), number(l.weight)]).filter(l => l[0] !== undefined && l[1] !== undefined),
    // on the map stands who is at work: the pieces with somebody on them
    working: units.filter(u => u.who && u.state !== 'live').map(u => ({ id: u.id, ...piece(u), state: u.who.state, last: number(u.who.last), link: u.who.link, parts: u.parts, ticket: u.ticket ?? '' })),
    waits: list(work?.waits), nothing: Array.isArray(work?.waits) && !work.waits.length, live, work: work ? { ...work, units } : null, ways: ways ? { ...ways, steps: list(ways.steps).map(s => ({ ...s, part: lies(s) })) } : null };
}
const programs = fs.readdirSync(data, { withFileTypes: true }).filter(d => d.isDirectory()).map(d => d.name).sort().map(program); if (!programs.length) { console.error(`${data} has no folder of a program`); process.exit(1); }
const drawings = ['ways', 'work'].filter(k => has(k + '.mjs')), json = x => JSON.stringify(x).replace(/</g, '\\u003c');
const module = k => `const ${k.toUpperCase()} = (() => {\n${R(k + '.mjs').replace(/^export (default )?/gm, '')}\nreturn { draw }; })();\n`;
const js = drawings.map(module).join('') + `const DRAWINGS = { ${drawings.map(k => `${k}: ${k.toUpperCase()}`).join(', ')} };\n` + R('page.js'); if (/<\/script/i.test(js)) throw new Error('a script that ends itself');
const html = R('page.html').replace('/*TOKENS*/', () => R('fonts.css') + R('tokens.css')).replace('/*CSS*/', () => R('page.css') + drawings.map(k => R(k + '.css')).join('\n')).replace('/*DATA*/', () => 'const PROGRAMS=' + json(programs) + ';').replace('/*JS*/', () => js);
fs.mkdirSync(path.dirname(path.resolve(out)), { recursive: true }); fs.writeFileSync(out + '.part', html); fs.renameSync(out + '.part', out); console.log(`${out}: ${programs.map(p => p.name).join(', ')}, ${(html.length / 1024).toFixed(0)} KB`);
