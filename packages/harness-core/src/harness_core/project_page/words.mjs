// What the four bodies say, in words for somebody who reads no code. Pure, no DOM.
const CODE = /^(feat|fix|chore|refactor|docs|test)\b.*?:|\b(AST|SHA|CI|CLI|API|TQL|SQL|RLS|JSON|outbox|dispatcher|verify-changed|land-check|parity|schemas?|receipts|sensors|Postgres|round trips?|statement|refactor|regex|pytest|worktrees?|stdin|stdout)\b|V\d\b|^Feat|[_`{}<>]|\w\/\w+\.\w|\w\(\)/;
// What changed: without the marks of the release, one thought long. ok: somebody who reads no code understands it.
export function plain(s) {
  let t = String(s).replace(/\s*\(#\d+\)|\s*\(in progress\)/g, '').replace(/^Release [\d.]+: /, '').replace(/^Copies: /, '').trim(); const all = t;
  for (const sep of [': ', '; ', ', and ', ', ']) if (t.length > 84) { const k = t.indexOf(sep, 34); if (k > 0 && k < 110) t = t.slice(0, k); }
  t = t.replace(/[,;:]?\s*…$/, '…'); t = t && t[0].toUpperCase() + t.slice(1); return { t, ok: !!t && !CODE.test(t), all };
}
// "agent-harness" and "Sales_Profiler" as a person writes them.
export const title = s => String(s ?? '').replace(/[-_]+/g, ' ').replace(/(^| )\p{L}/gu, c => c.toUpperCase());
const SMALL = s => s.length > 1 && s === s.toUpperCase() && /\p{L}/u.test(s) && !/^[A-Z][A-Z0-9]*-\d+$/.test(s) ? s[0] + s.slice(1).toLowerCase() : s;
// A piece of work: a short name for the sign, and the rest of its title as what it is about.
export function piece(u) {
  const cut = String(u.name || u.who?.title || u.id || '').split(' · ').map(x => x.trim()).filter(Boolean), two = /^[^a-z]*[A-Z][^a-z]*$/.test(cut[0] ?? '') && /^[^a-z]*[A-Z][^a-z]*$/.test(cut[1] ?? '') && !/-\d+$/.test(cut[0]) && (cut[0] + cut[1]).length < 30, head = two ? `${SMALL(cut[0])}: ${cut[1].toLowerCase()}` : SMALL(cut[0] ?? ''), rest = cut.slice(two ? 2 : 1).find(x => !/^(Opus|Sonnet|Haiku|Fable|Claude|Codex|Gemini|gpt)\b/i.test(x)) ?? '';
  let says = String(u.says || SMALL(rest)).replace(/\s*\([A-Z][A-Z0-9]*-\d+(, *[A-Z0-9-]+)*\)/g, '').replace(/\.\.\.$/, '…');
  if (says.endsWith('…')) { const k = says.lastIndexOf(', '); says = k > 24 ? says.slice(0, k) : says.slice(0, says.lastIndexOf(' ')) + '…'; }
  if (head.length > 26) { const other = !two && u.who?.title && u.name ? piece({ name: u.who.title }).name : ''; let t = ''; for (const w of head.split(/[\s:]+/)) { if (t && t.length + w.length > 21) break; t += (t && ' ') + w; }
    if (!says) says = head; return { name: other && other.length <= 26 ? other : t.replace(/(?: (?:a|an|the|of|in|on|at|to|for|by|and|or|is|are|that|who|which|with|its|it|may))+$/i, '').replace(/[,;.]$/, ''), says: says[0].toUpperCase() + says.slice(1) }; }
  return { name: head, says: says && says[0].toUpperCase() + says.slice(1) };
}
