"""A ruleset: the active classes, the deny-list in local (plaintext) or CI (sealed) form, the binary allow-list, and the
matcher that applies them to one piece of text. Immutable once built, so one ruleset serves many threads or calls.

**Local deny-list matching** is one Aho-Corasick pass over the glued stream (`text.glue`). A candidate counts when it
crosses only one-separator joins and, if it crosses a space, starts and ends on token boundaries (`text.GluedLine`):
that is G.1's sub-token, n-gram and substring matching, from one pass, O(text + candidates), with no limit on how many
tokens an entry has.

**CI matching** has no plaintext. Per position of the glued stream it takes the ``q``-character slice, computes its
keyed prefix fingerprint once per distinct slice, and only where the fingerprint names entries does it HMAC the
candidate spans of those entries' lengths and check the same two rules (the substring rule only for changed blobs).
For a literal entry, a changed blob is refused in CI exactly when the local pass refuses it.
"""

import bisect
import hashlib
import re
from typing import Final, Literal, Self, final

from .ac import Automaton
from .allow import AllowBinary
from .builtins import (
    ALL_CLASSES,
    BUILTIN_DIGEST,
    DENYLIST_CLASS,
    STRICT,
    VALUE_RULES,
    Span,
    ValueRule,
    path_classes,
)
from .denylist import Denylist, Salt, SealedDenylist
from .model import LeakError
from .text import GluedLine, glue, newline_offsets

# Earlier versions cached partial CI scans as full scans. Never reuse those rows.
ENGINE_VERSION: Final = "2"
_NEWLINE_BYTES: Final = re.compile(rb"\n")

type Mode = Literal["local", "ci"]


def _line_bounds(offsets: list[int], k: int, size: int) -> tuple[int, int]:
    """[start, end) of line k (0-based) given the offsets of every newline."""
    start = offsets[k - 1] + 1 if k > 0 else 0
    end = offsets[k] if k < len(offsets) else size
    return start, end


@final
class Ruleset:
    """Build with `Ruleset.local` or `Ruleset.ci`. ``hash`` keys the scan cache; it is private state, never printed."""

    __slots__ = (
        "_allow",
        "_automaton",
        "_ci_lengths",
        "_ci_macs",
        "_has_denylist",
        "_local_ids",
        "_local_lengths",
        "_q",
        "_regexes",
        "_rules",
        "_salt",
        "classes",
        "hash",
        "mode",
        "notes",
    )

    def __init__(
        self,
        mode: Mode,
        classes: frozenset[str],
        allow_binary: AllowBinary | None,
        denylist: Denylist | None,
        sealed: SealedDenylist | None,
        salt: Salt | None,
    ) -> None:
        unknown = classes - ALL_CLASSES
        if unknown:
            raise LeakError(
                "leak_unknown_class", rule="G.1", detail={"count": len(unknown)}
            )
        if (
            denylist is not None or sealed is not None
        ) and DENYLIST_CLASS not in classes:
            raise LeakError("leak_denylist_class_off", rule="G.1")
        self.mode: Mode = mode
        self._has_denylist = denylist is not None or (
            sealed is not None and salt is not None
        )
        self.classes = classes
        self._allow = allow_binary if allow_binary is not None else AllowBinary.empty()
        self._rules: tuple[tuple[int, ValueRule], ...] = tuple(
            (n, rule)
            for n, rule in enumerate(VALUE_RULES)
            if set(rule.classes) & classes
        )
        self._automaton: Automaton | None = None
        self._local_ids: tuple[str, ...] = ()
        self._local_lengths: tuple[int, ...] = ()
        self._regexes: tuple[tuple[str, re.Pattern[str]], ...] = ()
        self._salt = salt
        self._ci_macs: dict[str, str] = {}
        self._ci_lengths: dict[str, tuple[int, ...]] = {}
        self._q = 0
        notes: list[str] = []
        parts = [
            "agent-harness/leak/ruleset/v1",
            f"engine={ENGINE_VERSION}",
            f"builtins={BUILTIN_DIGEST}",
            f"mode={mode}",
            "classes=" + ",".join(sorted(classes)),
            "allow=" + self._allow.canonical(),
        ]
        if denylist is not None:
            literals = denylist.literals()
            if literals:
                self._automaton = Automaton(
                    [normal.encode("utf-8", "surrogatepass") for _, normal in literals]
                )
                self._local_ids = tuple(f"denylist:L{line}" for line, _ in literals)
                self._local_lengths = tuple(len(normal) for _, normal in literals)
            self._regexes = tuple(
                (f"denylist:L{line}", rx) for line, rx in denylist.regexes()
            )
            parts.append(
                "literals=" + "\x1f".join(sorted(normal for _, normal in literals))
            )
            parts.append(
                "regexes="
                + "\x1f".join(
                    sorted(f"{rx.pattern}\x1e{rx.flags}" for _, rx in self._regexes)
                )
            )
        if sealed is not None and salt is not None:
            if sealed.salt_id != salt.id:
                raise LeakError("leak_sealed_salt_mismatch", rule="S10")
            lengths: dict[str, set[int]] = {}
            for n, (mac, length, fp) in enumerate(sealed.entries(), start=1):
                self._ci_macs[mac] = f"denylist:S{n}"
                lengths.setdefault(fp, set()).add(length)
            self._ci_lengths = {fp: tuple(sorted(ls)) for fp, ls in lengths.items()}
            self._q = sealed.q
            if sealed.regex_local_only:
                notes.append(
                    f"{sealed.regex_local_only} regex entries are checked locally only"
                )
            parts += [
                f"salt-id={salt.id}",
                "sealed=" + sealed.lines,
                f"regex-local-only={sealed.regex_local_only}",
            ]
        self.notes = tuple(notes)
        self.hash = hashlib.sha256(
            "\n".join(parts).encode("utf-8", "surrogatepass")
        ).hexdigest()

    @classmethod
    def local(
        cls,
        denylist: Denylist | None = None,
        *,
        allow_binary: AllowBinary | None = None,
        classes: frozenset[str] = STRICT,
    ) -> Self:
        """The local ruleset: built-ins of ``classes`` plus the plaintext deny-list (sub-tokens, n-grams, substrings and
        ``re:`` entries)."""
        return cls("local", classes, allow_binary, denylist, None, None)

    @classmethod
    def ci(
        cls,
        sealed: SealedDenylist,
        salt: Salt,
        *,
        allow_binary: AllowBinary | None = None,
        classes: frozenset[str] = STRICT,
    ) -> Self:
        """The CI ruleset: built-ins of ``classes`` plus the sealed deny-list. Refuses a list sealed with another salt."""
        return cls("ci", classes, allow_binary, None, sealed, salt)

    @property
    def has_denylist(self) -> bool:
        """Whether the caller configured a list, including an explicitly empty one."""
        return self._has_denylist

    # --- what the scanners ask ---------------------------------------------------------------------------------------

    def path_hits(self, path: str) -> list[str]:
        """The active path classes ``path`` falls in."""
        return [c for c in path_classes(path) if c in self.classes]

    def binary_allowed(self, path: str) -> bool:
        return self._allow.allows(path)

    def spans(
        self, text: str, *, substring: bool = True, denylist: bool = True
    ) -> list[Span]:
        """Every match in ``text`` as (start, end, pattern id), sorted. ``substring`` turns CI's substring windows on
        (changed blobs); the local pass always runs in full. ``denylist=False`` skips the deny-list (the configured
        identity's own name in commit metadata) but keeps every active built-in class."""
        found: list[tuple[int, int, int, str]] = []
        for prio, rule in self._rules:
            for start, end, cls in rule.find(text):
                if cls in self.classes:
                    found.append((start, prio, end, cls))
        if denylist:
            deny: list[Span] = []
            if self._automaton is not None:
                deny += self._local_literals(text)
            for pid, rx in self._regexes:
                deny += [(m.start(), m.end(), pid) for m in rx.finditer(text)]
            if self._q:
                deny += self._sealed(text, substring)
            found += [(s, len(VALUE_RULES), e, pid) for s, e, pid in deny]
        found.sort()
        out: list[Span] = []
        token_starts: set[int] = set()
        for start, _, end, pid in found:
            if pid.startswith("token."):
                if start in token_starts:
                    continue  # two token rules at one place (an Anthropic key is also a bare OpenAI-shaped key): keep the first
                token_starts.add(start)
            out.append((start, end, pid))
        return out

    # --- the deny-list matchers ----------------------------------------------------------------------------------------

    def _local_literals(self, text: str) -> list[Span]:
        automaton = self._automaton
        assert automaton is not None
        glued = glue(text)
        data = glued.encode("utf-8", "surrogatepass")
        found = automaton.find(data)
        if not found:
            return []
        g_newlines = [m.start() for m in _NEWLINE_BYTES.finditer(data)]
        t_newlines = newline_offsets(text)
        out: list[Span] = []
        # The DFA emits nondecreasing ends. Starts can move backwards for
        # overlapping literals. Advance by ends and subtract the character
        # length, so no match needs another pass over a UTF-8 prefix.
        k = gs = ts = byte_pos = char_pos = 0
        ascii_line = True
        line: GluedLine | None = None
        for end, n in found:
            while k < len(g_newlines) and g_newlines[k] < end:
                k += 1
                line = None
            if line is None:
                gs, ge = _line_bounds(g_newlines, k, len(data))
                ts, te = _line_bounds(t_newlines, k, len(text))
                line = GluedLine.build(text[ts:te])
                if line.text.encode("utf-8", "surrogatepass") != data[gs:ge]:
                    raise LeakError("leak_internal_glue_mismatch", rule="G.1")
                ascii_line = line.text.isascii()
                byte_pos, char_pos = gs, 0
            if ascii_line:
                b = end - gs
            else:
                while byte_pos < end:
                    if data[byte_pos] & 0xC0 != 0x80:
                        char_pos += 1
                    byte_pos += 1
                b = char_pos
            a = b - self._local_lengths[n]
            if line.allows(a, b, substring=True):
                out.append(
                    (ts + line.cols[a], ts + line.stops[b - 1], self._local_ids[n])
                )
        return out

    def _sealed(self, text: str, substring: bool) -> list[Span]:
        salt = self._salt
        assert salt is not None
        glued = glue(text)
        q = self._q
        if len(glued) < q:
            return []
        fp_lengths = self._ci_lengths
        prefix = salt.prefix_hasher()
        memo: dict[str, tuple[int, ...]] = {}
        candidates: list[tuple[int, tuple[int, ...]]] = []
        for p in range(len(glued) - q + 1):
            gram = glued[p : p + q]
            hit = memo.get(gram)
            if hit is None:
                h = prefix.copy()
                h.update(gram.encode("utf-8", "surrogatepass"))
                hit = fp_lengths.get(h.hexdigest(), ())
                memo[gram] = hit
            if hit:
                candidates.append((p, hit))
        if not candidates:
            return []
        g_newlines = newline_offsets(glued)
        t_newlines = newline_offsets(text)
        lines: dict[int, tuple[GluedLine, int, int]] = {}
        entry_hasher = salt.entry_hasher()
        macs: dict[str, str | None] = {}
        out: list[Span] = []
        for p, lengths in candidates:
            k = bisect.bisect_left(g_newlines, p)
            entry = lines.get(k)
            if entry is None:
                gs, ge = _line_bounds(g_newlines, k, len(glued))
                ts, te = _line_bounds(t_newlines, k, len(text))
                line = GluedLine.build(text[ts:te])
                if line.text != glued[gs:ge]:
                    raise LeakError("leak_internal_glue_mismatch", rule="G.1")
                entry = (line, ts, gs)
                lines[k] = entry
            line, ts, gs = entry
            a = p - gs
            for length in lengths:
                b = a + length
                if not line.allows(a, b, substring=substring):
                    continue
                piece = glued[p : p + length]
                if piece in macs:
                    pid = macs[piece]
                else:
                    h = entry_hasher.copy()
                    h.update(piece.encode("utf-8", "surrogatepass"))
                    pid = self._ci_macs.get(h.hexdigest())
                    macs[piece] = pid
                if pid is not None:
                    out.append((ts + line.cols[a], ts + line.stops[b - 1], pid))
        return out

    def __repr__(self) -> str:
        return (
            f"Ruleset(mode={self.mode}, classes={len(self.classes)}, local_literals={len(self._local_ids)},"
            f" regexes={len(self._regexes)}, sealed={len(self._ci_macs)})"
        )
