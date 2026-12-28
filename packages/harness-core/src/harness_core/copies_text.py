"""What people read of the copy of unfinished work: the list, and a text for each piece. And the tables that say which file
goes where, which a program reads to bring a piece back."""

import itertools
import re
import shlex
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from textwrap import wrap
from typing import Any, Final, NamedTuple

from harness_core import threads
from harness_core.copies_allowed import (
    FULL,
    HINT,
    KIND,
    KINDS,
    LARGE,
    LOOSE,
    MAY,
    NAMED,
    NO_TEXT,
    PART,
    ROWS,
    SAID,
    safe,
)
from harness_core.copies_pieces import (
    ASKED,
    BRANCH,
    FOLDER,
    PRIVATE,
    SHARED,
    STAGED,
    STASH,
    TOLD,
    UNCHECKED,
    UNDER,
    UNTRACKED,
    Commit,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]

IN: Final = "in"
CUT: Final = "cut"
OUT: Final = "out"

PATCH: Final = "\nWHAT CHANGED\n"
"""From here on a text of a piece shows lines of files."""


class File(NamedTuple):
    """One file of a piece. `state` says whether it is in the copy, and `why` what was cut out of it or keeps it out. `oid` is
    the number of the file as it was, and `rest` that of what is left of it if something was cut out."""

    where: str
    how: str
    mode: str
    oid: str
    state: str
    why: str
    path: str
    rest: str = ""


def quoted(path: str) -> str:
    """A path for a line of a table. One with a letter that could end the line or that is no text is between quotes, as Git
    writes it."""
    if path.isprintable() and not path.startswith('"'):
        return path
    marks = {"\\": "\\\\", '"': '\\"'}
    plain = (
        marks.get(one)
        or (one if one.isprintable() else "".join(f"\\{b:03o}" for b in _bytes(one)))
        for one in path
    )
    return f'"{"".join(plain)}"'


def _bytes(text: str) -> bytes:
    return text.encode(errors="surrogateescape")


def day(when: float) -> str:
    at = time.localtime(when)
    return f"{at.tm_mday:2} {time.strftime('%b %Y', at)}"


def moment(when: float) -> str:
    from harness_core import words

    if not when:
        return f"{'no date':22}"
    return words.told_at(when, "%e %b %Y, %H:%M")


def many(number: int, one: str, more: str = "") -> str:
    return f"{number:,} {one if number == 1 else more or one + 's'}"


def unquoted(said: str) -> str:
    """The path that `quoted` wrote down."""
    if not said.startswith('"'):
        return said
    parts = re.split(r"\\([0-3][0-7]{2}|.)", said[1:-1])
    raw = (
        bytes([int(one, 8)]) if n % 2 and len(one) == 3 else _bytes(one)
        for n, one in enumerate(parts)
    )
    return b"".join(raw).decode(errors="surrogateescape")


def table(about: Mapping[str, str], files: Iterable[File]) -> bytes:
    """The table of one piece. The path stands last, because everything else has no spaces that matter. It says itself how many
    files it has, so that one that lost its end does not count as whole."""
    head = dict(about)
    these: list[str] = []
    for one in files:
        if one.why == PRIVATE:
            # With neither the path nor the gitlink we cannot verify the whole tree.
            # Even older readers understand a missing tree and the table-wide warning.
            head["tree"] = ""
            lacks = head.get("lacks", "")
            if PRIVATE not in lacks:
                head["lacks"] = "; ".join(filter(None, (lacks, PRIVATE)))
        else:
            these.append(f"{_row(one)}\n")
    head.pop(_FILES, None)
    head[_FILES] = str(len(these))
    said = "".join(f"{key}\t{value}\n" for key, value in head.items())
    return _bytes(f"{said}\n{''.join(these)}")


_FILES: Final = "files"
_UNSAID: Final = "?"
"""The first tables did not say it."""


_CELLS: Final = 6


def _row(one: File) -> str:
    state = f"{one.state} {one.rest}" if one.rest else one.state
    state = f"{state}: {one.why}" if one.why else state
    cells = one.where, one.how, one.mode or "-", one.oid or "-", state
    return "\t".join((*cells, quoted(one.path)))


def rows(raw: bytes) -> list[File]:
    """The files of a table, or of several that stand one below the other."""
    return [one for its in tables(raw) for one in its.files]


class Table(NamedTuple):
    """One table: what stands above its files, and the files."""

    about: dict[str, str]
    files: list[File]


def tables(raw: bytes) -> list[Table]:
    """The tables of a file. Those of the old states of one week stand one below the other. Of one that was cut off comes what
    is left."""
    found: list[Table] = []
    for row in _lines(raw):
        key, _, value = row.partition("\t")
        if key == "form":
            found.append(Table({}, []))
        if not found:
            continue
        about, its = found[-1]
        if not row:
            about.setdefault(_FILES, _UNSAID)
        elif one := _file(row):
            its.append(one)
        else:
            about[key] = value
    for about, its in found:
        # Without an empty line below it what stands above the files has lost its end.
        many_ = about.setdefault(_FILES, "")
        about[_FILES] = str(len(its)) if many_ == _UNSAID else many_
    return found


def whole(these: Sequence[Table]) -> bool:
    """Whether tables have all files that they had."""
    return bool(these) and all(
        about.get(_FILES) == str(len(found)) for about, found in these
    )


def with_rows(raw: bytes, new: Callable[[File], File]) -> bytes:
    """The same table with something else said of its files, and what stands above them without secrets."""
    done = (_row(new(one)) if (one := _file(row)) else safe(row) for row in _lines(raw))
    return _bytes("".join(f"{row}\n" for row in done))


def _lines(raw: bytes) -> list[str]:
    """The last one counts only with its end. Half a path would be another one."""
    return raw.decode(errors="surrogateescape").split("\n")[:-1]


def _file(row: str) -> File | None:
    cells = row.split("\t")
    if len(cells) != _CELLS:
        return None
    where, how, mode, oid, state, path = cells
    state, _, why = state.partition(": ")
    state, _, rest = state.partition(" ")
    empty = {"-": ""}
    mode, oid = empty.get(mode, mode), empty.get(oid, oid)
    return File(where, how, mode, oid, state, why, unquoted(path), rest)


UNCERTAIN: Final = "Working text kept but not compared by Git. Check required filters and keep the originals"


def unchecked(one: File) -> bool:
    return one.how == UNCHECKED and one.state in (IN, CUT)


def _uncertain(paths: Sequence[str], table: str) -> str:
    """Only the repeated warning is shortened. The table retains all versions and their paths."""
    examples = [*paths[: _MOST - 1], paths[-1]]
    return (
        f"{many(len(paths), 'file')}. {UNCERTAIN}. "
        f"Examples include {', '.join(map(quoted, examples))}. All paths are in {table}"
    )


def missing(files: Iterable[File], table: str = "") -> list[str]:
    """What of these files is not in the copy as it is, one line for all of a kind in a folder."""
    out: dict[tuple[str, str], int] = defaultdict(int)
    found: list[str] = []
    uncertain: list[str] = []
    for one in files:
        if one.why == PRIVATE:
            found.append(PRIVATE)
            continue
        if unchecked(one):
            uncertain.append(one.path)
        if one.state == CUT:
            found.append(f"{quoted(one.path)}: {_CUT} ({one.why})")
        elif one.state == OUT and one.why.endswith((KIND, LOOSE)):
            out[quoted(one.path.rpartition("/")[0] or "."), one.why] += 1
        elif one.state == OUT:
            found.append(f"{quoted(one.path)}: {one.why}")
    if table and len(uncertain) > _MOST:
        found.append(_uncertain(uncertain, table))
    else:
        found.extend(f"{quoted(path)}: {UNCERTAIN}" for path in uncertain)
    kinds = [f"{at}/: {many(n, 'file')}, {why}" for (at, why), n in out.items()]
    return list(dict.fromkeys([*found, *kinds]))


_CUT: Final = "a password or key was cut out"


type Lacks = dict[str, int]
"""How many files are missing for each reason. In its words `*` is where many of them get an s."""

_GROUPS: Final = {
    "picture*": "avif bmp gif heic icns ico jpeg jpg png psd svg tif tiff webp",
    "PDF*": "pdf",
    "table*": "csv ods parquet tsv xls xlsb xlsm xlsx",
    "office file*": "doc docx odp odt ppt pptx rtf",
    "json file*": "json jsonl ndjson",
    "text file*": "txt",
    "log*": "log",
    "archive*": "7z bz2 gz jar rar tar tgz war whl xz zip zst",
    "database file*": "bak db dump sqlite sqlite3",
    "recording*": "m4a mov mp3 mp4 ogg wav webm",
    "font*": "eot otf ttf woff woff2",
}
_SAID: Final = {
    NAMED: "file* named like a secret",
    SAID: "file* with a password or key in the name",
    HINT: "file* that may hold secrets, going by name and contents",
    LARGE: "file* over the limit",
    FULL: "file* over the limit of one piece",
    ROWS: "sql file* that may hold data",
}
_BINARY: Final = "binary file*"
_COMMIT: Final = "submodule*, of which only the commit is noted"
_RULE: Final = frozenset((*_GROUPS, _SAID[NAMED], _BINARY, _COMMIT))
"""What never goes in by rule. Nobody has to look at it."""
_TEXTS: Final = KINDS | frozenset(
    "adoc cfg conf csv htm html ini json jsonl log rst srt svg tex tsv txt xml".split()
)
"""Whoever writes one of these in an old code page misses it if it is not in the copy."""
_WORDS: Final = {end: said for said, ends in _GROUPS.items() for end in ends.split()}


def _reason(one: File) -> str:
    """Why a file is not in the copy as it is, in words that count many of them. Empty if it is."""
    if one.why == PRIVATE:
        return PRIVATE
    if one.state == CUT:
        return "file* with a password or key cut out"
    if one.state != OUT:
        return f"file*: {UNCERTAIN}" if unchecked(one) else ""
    if one.why.endswith((KIND, LOOSE)):
        end = one.why.partition(",")[0]
        other = f"{end} file*" if end.isalnum() else "file* of other kinds"
        # Somebody may miss a text that only stays out because it is in no commit yet.
        return _WORDS.get(end, other) + " held back" * one.why.endswith(LOOSE)
    if one.mode == PART and one.oid:
        return _COMMIT
    if one.why == NO_TEXT:
        text = one.path.lower().rpartition(".")[2] in _TEXTS
        return "text file* that cannot be read" if text else _BINARY
    for end, said in _SAID.items():
        if one.why.endswith(end):
            return said
    return f"file*: {one.why}"


def reasons(files: Iterable[File]) -> set[tuple[str, str]]:
    """The same for the list: why a file is missing, and which. One that is there in several versions counts once."""
    return {(said, one.path) for one in files if (said := _reason(one))}


def lacks(found: Iterable[tuple[str, str]]) -> Lacks:
    return dict(Counter(said for said, _ in sorted(found)))


def pressing(these: Mapping[str, int]) -> Lacks:
    """The part of it that somebody has to look at."""
    return {said: n for said, n in these.items() if said not in _RULE}


def by_rule(these: Mapping[str, int]) -> Lacks:
    """The part of it that never goes in."""
    return {said: n for said, n in these.items() if said in _RULE}


def counted(these: Mapping[str, int]) -> list[str]:
    """`214 pictures`, `1 file over the limit`: the most first. What cannot be counted stands before them."""
    rows = sorted(these.items(), key=lambda one: ("*" in one[0], -one[1]))
    return [
        f"{n:,} {said.replace('*', '' if n == 1 else 's')}" if "*" in said else said
        for said, n in rows
    ]


# --- one piece ------------------------------------------------------------------------------------------------------------


def title(piece: Row) -> str:
    """What a piece is called in a sentence."""
    if piece["kind"] == FOLDER:
        return f"folder {piece['name']}"
    if piece["kind"] == STASH:
        return f"stash {piece['name']}"
    return f"{piece['kind']} {piece['name']}"


def _amount(piece: Row) -> str:
    said = [many(piece["commits"], "commit")] if piece["commits"] else []
    said += [many(piece["open"], "open file")] if piece["open"] else []
    none = "nothing of its own on top of the common line"
    return " and ".join(said) or (none if piece["line"] else "no commit of its own")


_LEFT: Final = "NOT IN THE COPY, OR NOT AS IT IS"
_MAY: Final = "IN THE COPY AS IT IS, BUT MAY HOLD A PASSWORD"
BELOW: Final = "THE SAME FOR FILES OF THE COMMON LINE THAT IT STANDS ON"


def verdict(lacks: Mapping[str, int], below: bool) -> str:
    """The first line of the text of a piece."""
    if lacks:
        said = ", ".join(counted(pressing(lacks)) + counted(by_rule(lacks)))
        return f"NOT COMPLETE. Not in the copy, or not as it is: {said}."
    if below:
        return "COMPLETE but for the common line that it stands on, see below."
    return "COMPLETE: every file that it changed is in the copy, as it is."


def doubtful(files: Iterable[File]) -> list[str]:
    """The files that are in the copy although they may hold a password."""
    return list(
        dict.fromkeys(
            quoted(one.path)
            for one in files
            if one.state in (IN, CUT) and one.why.endswith(MAY)
        )
    )


def _part(title: str, these: Iterable[str]) -> str:
    said = "".join(f"  {one}\n" for one in these)
    return f"\n{title}\n{said}" if said else ""


def head(
    piece: Row, left: Sequence[str], below: Sequence[str], may: Sequence[str]
) -> str:
    """The first part of the text of a piece. `left` is what it lacks, `below` what the common line under it lacks, and `may`
    are the files that may hold a password."""
    rows = [
        ("What", piece["subject"]),
        ("Thread", piece["thread"] and f'"{piece["thread"]}"'),
        ("Project", piece["project"]),
        (piece["kind"].capitalize(), piece["name"]),
        (
            "Holds",
            _amount(piece)
            + f", the last change on {moment(piece['when']).strip()}"
            * bool(piece["when"]),
        ),
        ("Folder", piece["folder"] if piece["kind"] != FOLDER else ""),
        ("Half done", piece["busy"] and f"it is in the middle of {piece['busy']}"),
        ("Stands on", _stands(piece)),
        (
            "Table",
            f"{piece['text']}.files says which file goes where. The files are in files/, by their number",
        ),
        ("Back", way_back(piece["project"], piece["name"], piece["text"])),
    ]
    text = f"{verdict(piece['lacks'], bool(below))}\n\n"
    text += "".join(f"{name:<10} {said}\n" for name, said in rows if said)
    return text + _part(_LEFT, left) + _part(BELOW, below) + _part(_MAY, may)


def _server(base: str) -> str:
    return f"{base[:12]} at the server" if base else "nothing that the server has"


def _stands(piece: Row) -> str:
    under = _server(piece["base"])
    if line := piece["line"][:12]:
        return f"{line} of the common line, and that on {under}"
    return under


def commits(found: Mapping[str, Commit], own: Sequence[str]) -> str:
    text = ""
    for oid in own:
        first, _, rest = safe(found[oid].said).partition("\n")
        text += f"\n  {oid[:12]}  {moment(found[oid].when)}  {first}\n"
        text += "".join(
            f"      {line}\n" if line else "\n"
            for line in rest.strip().split("\n")
            if rest.strip()
        )
    return f"{_COMMITS}{text}" if text else ""


_COMMITS: Final = "\nCOMMITS, THE NEWEST FIRST\n"


def messages(text: str) -> str:
    """What `commits` wrote into the text of a piece. No line of a message begins at the left."""
    _, _, rest = text.partition(_COMMITS)
    lines = itertools.takewhile(lambda one: not one or one[0] == " ", rest.split("\n"))
    return "\n".join(lines).strip("\n")


def way_back(project: str, name: str, text: str) -> str:
    """The command that brings a piece back. One whose name no shell takes is named by its text."""
    which = text if name.startswith('"') else name.removeprefix("~/")
    said = shlex.join([project.removeprefix("~/"), which])
    return f"harness copies back {said} --to FOLDER"


def names(files: Sequence[File]) -> str:
    """The files of a piece."""
    text = ""
    grouped = sum(map(unchecked, files)) > _MOST
    shown = (
        one for one in files if one.why != PRIVATE and not (grouped and unchecked(one))
    )
    for where, these in itertools.groupby(shown, key=lambda one: one.where):
        text += f"\n{WHERE[where]}\n"
        text += "".join(f"  {one.how:<11} {quoted(one.path)}\n" for one in these)
    return text


COMMITTED: Final = "committed"
KEPT: Final = "kept"
OPEN: Final = "open"
WHERE: Final = {
    COMMITTED: "FILES IN ITS COMMITS",
    KEPT: "FILES THAT WERE PUT ASIDE",
    OPEN: "FILES IN NO COMMIT YET",
    UNDER: "FILES IN THE COMMITS THAT IT WAS MADE ON",
    STAGED: "OTHER VERSIONS OF THESE FILES THAT WERE STAGED",
    UNTRACKED: "FILES THAT WERE IN NO COMMIT WHEN IT WAS STASHED",
}


def change(path: str, how: str, said: str) -> str:
    """The changed lines of one file."""
    return (
        f"\n=== {quoted(path)} ({how})\n{said or 'No lines to show.'}".rstrip("\n")
        + "\n"
    )


def common(
    name: str,
    line: str,
    stands: str,
    base: str,
    left: Sequence[str],
    may: Sequence[str],
    moved: bool,
) -> str:
    """The first part of the text of a commit that branches share, or that the server had when somebody last fetched."""
    text = f"Commit {line[:12]} of the common line of {name}.\n"
    if moved:
        text += "The server had it at the last fetch and has moved on since. Nobody here knows whether it still has it.\n"
    else:
        text += f"At least {SHARED} branches stand on it, and the server does not have it.\n"
    under = _server(base) if stands == base else f"{stands[:12]} of the common line"
    text += f"It stands on {under}. Here is only what comes on top of that.\n"
    return text + _part(_LEFT, left) + _part(_MAY, may)


_EARLIER: Final = "only from an earlier run"


def states(
    name: str, week: str, these: Iterable[Table], earlier: Collection[str]
) -> str:
    """The old states of one week. `earlier` are the commits of those that are not there any more."""
    text = f"Old states of {name}, week {week}, the newest first.\n"
    text += f"{week}.files says which file goes where, for one after the other.\n"
    text += f"To bring one back: {way_back(name, 'NAME', '')}\n"
    text += "NAME can also be the number of its commit. If several states have one name, only that says which.\n"
    for about, kept in these:
        text += f"\n{moment(int(about.get('when', 0)))}  {about['name']}  {about['commit'][:12]}"
        text += f"  {_EARLIER}\n" if about["commit"] in earlier else "\n"
        text += f"    {about.get('subject', '')}\n    {many(len(kept), 'file')}\n"
        text += "".join(
            f"    Not in the copy, or not as it is: {one}\n" for one in missing(kept)
        )
    return text


# --- the list -------------------------------------------------------------------------------------------------------------

_DAYS: Final = 7
_WIDE: Final = 110
_MOST: Final = 6
"""So many reasons are named in one line. The second file has all of them."""


def _what(piece: Row) -> str:
    words = piece["thread"] or piece["subject"]
    return f"{title(piece)}, {_amount(piece)}" + (f': "{words}"' if words else "")


def _not_copied(state: Row) -> dict[str, str]:
    waits = "not copied yet, because every call so far named other projects"
    return dict.fromkeys(state["unknown"], "not copied, no project knows it") | (
        dict.fromkeys(state["waiting"], waits)
    )


def lacking(state: Row) -> dict[str, Lacks]:
    """Everything of the open work that is not in the copy, or not as it is, and that somebody has to look at, by repository.
    This makes the copy incomplete, and nothing else does."""
    found: dict[str, Lacks] = {
        repo.get("excluded", name): dict.fromkeys(repo["trouble"], 1)
        | ({} if repo.get("excluded") else pressing(repo["lacks"]))
        for name, repo in state["repos"].items()
    }
    found |= {name: {said: 1} for name, said in _not_copied(state).items()}
    return {name: these for name, these in found.items() if these}


def number(left: Mapping[str, Lacks]) -> int:
    return sum(sum(these.values()) for these in left.values())


def _left(left: Mapping[str, Lacks]) -> str:
    """A line for each repository that lacks something. What cannot be counted comes first: it can be a whole repository. If
    it is the same for several of them, it is said once."""
    same: dict[tuple[str, ...], list[str]] = defaultdict(list)
    text = ""
    for name, its in left.items():
        if any("*" in said for said in its):
            text += _wrapped(f"{name}: {', '.join(counted(its))}", 6)
        else:
            same[tuple(its)].append(name)
    first = (f"{', '.join(names)}: {', '.join(said)}" for said, names in same.items())
    text = "".join(_wrapped(said, 6) for said in first) + text
    return f"\n\nSOMEBODY SHOULD LOOK AT THIS: IT IS NOT IN THE COPY, OR NOT AS IT IS\n\n{text}\n{MISSING} lists the names we know.\n"


def _wrapped(text: str, further: int, first: int = 2) -> str:
    rows = wrap(
        text,
        _WIDE,
        initial_indent=" " * first,
        subsequent_indent=" " * further,
        break_on_hyphens=False,
        break_long_words=False,
    )
    return "\n".join(rows) + "\n"


def _newest(piece: Row) -> tuple[float, str]:
    return -piece["when"], piece["name"]


LIST: Final = "LIST.txt"
MISSING: Final = "MISSING.txt"


def summary(state: Row) -> str:
    """The first lines of the list. Whoever reads no further knows whether something is missing."""
    attention = lacking(state)
    left = number(attention)
    live = {
        name: repo for name, repo in state["repos"].items() if not repo.get("excluded")
    }
    repos = [repo["pieces"] for repo in live.values() if repo["pieces"]]
    pieces = [piece for these in repos for piece in these.values()]
    open_ = sum(bool(one["open"]) for one in pieces)
    text = f"Unfinished work on {state['machine']}, copied on {moment(state['at']).strip()}\n"
    never: Counter[str] = Counter()
    for repo in live.values():
        never.update(by_rule(repo["lacks"]))
    out = f"{many(never.total(), 'file')} that never {'goes' if never.total() == 1 else 'go'} in by rule: "
    out += _some(counted(never), 4, "other kind")
    if left:
        text += f"{many(left, 'thing needs', 'things need')} a look, because the copy lacks {'it' if left == 1 else 'them'} or has "
        text += f"{'it' if left == 1 else 'them'} in another way. See below.\n"
        if any(
            PRIVATE in reason for reasons_ in attention.values() for reason in reasons_
        ):
            text += f"{PRIVATE}.\n"
        if any(
            "retained" in piece
            for repo in state["repos"].values()
            for piece in repo["pieces"].values()
        ):
            text += f"Earlier work was retained where the new copy was uncertain. See {LIST} for coverage.\n"
        text += f"It also lacks {out}.\n\n" if never else "\n"
    elif never:
        text += f"Everything is in it but {out}.\n\n"
    else:
        text += "Everything is in it.\n\n"
    text += f"It has {many(len(pieces), 'piece')} of work from {many(len(repos), 'repository', 'repositories')}."
    if open_:
        text += f" {many(open_, 'piece has', 'pieces have')} files that are in no commit yet."
    text += "\nUnfinished is what the server does not have."
    text += _how_old(state | {"repos": live})
    gone = [one for repo in live.values() for one in repo["gone"].values()]
    if part := sum(bool(_short_of(one)) for one in gone):
        text += f"\nOf {many(len(gone), 'piece')} that {'is' if len(gone) == 1 else 'are'} no longer on this machine, "
        text += f"{many(part, 'lacks', 'lack')} something. They stand further below."
    if kept := sum(sum(pressing(one["kept"]).values()) for one in live.values()):
        text += f"\nOf the old states that projects keep {many(kept, 'file needs', 'files need')} a look. They stand further below too."
    return text


def listing(state: Row) -> str:
    """The list that somebody reads first."""
    now = state["at"]
    repos: dict[str, Row] = {
        name: repo for name, repo in state["repos"].items() if not repo.get("excluded")
    }
    text = summary(state) + "\n"
    if left := lacking(state):
        text += _left(left)
    may = [
        f"  {name}: {many(repo['may'], 'file')}\n"
        for name, repo in repos.items()
        if repo["may"]
    ]
    if may:
        text += f"\n\n{_THESE}\n\n{''.join(may)}\n{MISSING} has their names at its end. Most of them are tests.\n"
    text += "\n\nTHE WORK, THE NEWEST FIRST\n"
    busy = {name: repo for name, repo in repos.items() if repo["pieces"]}
    for name, repo in sorted(
        busy.items(), key=lambda one: min(map(_newest, one[1]["pieces"].values()))
    ):
        pieces = sorted(repo["pieces"].values(), key=_newest)
        part = sum(bool(pressing(_short_of(piece))) for piece in pieces)
        text += f"\n{name}: {many(len(pieces), 'piece')}"
        text += f", {many(part, 'needs', 'need')} a look" if part else ""
        # Somebody who looks for one finds its text there.
        text += f". Their texts are in {pieces[0]['text'].rpartition('/')[0]}/\n"
        if repo["at"] < state["began"]:
            text += f"  As it was on {moment(repo['at']).strip()}. It was not copied since.\n"
        if shared := repo["shared"]:
            text += _wrapped(f"What many of them share: {_lacks(shared)}", 6)
        text += _pieces(pieces, now)
    text += _old(repos) + _gone(repos) + _about(state | {"repos": repos})
    return text


def _short_of(one: Row) -> Lacks:
    """What a piece lacks, and before that what is the matter with its table."""
    said = one.get("table")
    return {said: 1} | one["lacks"] if said else one["lacks"]


def _lacks(these: Mapping[str, int]) -> str:
    first, never = counted(pressing(these)), counted(by_rule(these))
    kind = "other kind"
    said = [f"NOT IN IT: {', '.join(first)}"] if first else []
    said += [f"not in it by rule: {_some(never, _MOST, kind)}"] if never else []
    return "; ".join(said)


def _pieces(pieces: Sequence[Row], now: float) -> str:
    """Each piece that somebody works on or that needs a look has a line, with the name of its text. The others are named by
    day, and by week after some days."""
    text = ""
    rest: list[Row] = []
    for one in pieces:
        if not (one["folder"] or one["open"] or pressing(_short_of(one))):
            rest.append(one)
            continue
        text += f"  {moment(one['when'])}  {_what(one)} -> {one['text'].rpartition('/')[2]}.txt\n"
        if said := _lacks(_short_of(one)):
            text += _wrapped(said, 24, 22)

    def when(piece: Row) -> str:
        if now - piece["when"] < _DAYS * 86_400:
            return day(piece["when"])
        first = piece["when"] - time.localtime(piece["when"]).tm_wday * 86_400
        return f"week of {day(first).strip()}"

    for name, these in itertools.groupby(rest, key=when):
        these = [*these]
        said = f"{name}, {many(len(these), 'piece')} without a folder: "
        said += ", ".join(
            one["name"] if one["kind"] == BRANCH else title(one) for one in these
        )
        text += _wrapped(said, 6)
    return text


def _old(repos: Mapping[str, Row]) -> str:
    text = ""
    for name, repo in repos.items():
        for week, one in sorted(repo["old"].items(), reverse=True):
            said = f"{name}, {week}: {many(one['states'], 'state')}"
            if one.get("earlier"):
                said += f", {one['earlier']} of them {_EARLIER}"
            said += f" -> {one['text']}.txt"
            text += (
                "  " + "  ".join(filter(None, (said, _lacks(_short_of(one))))) + "\n"
            )
    return text and f"\n\nOLD STATES THAT A PROJECT KEEPS\n\n{text}"


def _gone(repos: Mapping[str, Row]) -> str:
    text = ""
    for name, repo in repos.items():
        for one in sorted(repo["gone"].values(), key=lambda one: -one["since"]):
            why = "It is not at the server"
            if one["reached"]:
                why = "Its commits are at the server now"
                why += ", its open files may not be" if one["open"] else ""
            text += f"  {day(one['since'])}  {name}, {_what(one)}. {why} -> {one['text']}.txt\n"
            if said := _lacks(_short_of(one)):
                text += _wrapped(said, 17, 15)
    return text and "\n\nNO LONGER ON THIS MACHINE, BUT STILL IN THE COPY\n\n" + text


class Missing(NamedTuple):
    """A file that some of the work lacks, or something else that is the matter with it. That one has no path. A file that is
    in the copy although it may hold a password has no reason."""

    path: str
    why: str
    reason: str


def lost(commits: Sequence[str]) -> str:
    """What the list says of old states that the table of their week had."""
    return (
        f"its table has lost {many(len(commits), 'older state')}: {_some(commits, 3)}"
    )


CUT_OFF: Final = "its table has lost its end, so it no longer names all files"


def gather(repo: Row, read: Callable[[str], bytes | None]) -> dict[Missing, list[str]]:
    """Everything that is not in the copy of a repository or not as it is, and what lacks it. It comes from the tables, which
    say what the copy really has, and goes into the row of the repository in numbers."""
    parts = [(title(one), "", one) for one in repo["pieces"].values()]
    parts += [(_SHARE, "shared", one) for one in repo["lines"].values()]
    parts += [
        (f"old states of {week}", "old", one) for week, one in repo["old"].items()
    ]
    parts += [
        (f"{title(one)}, no longer here", "gone", one) for one in repo["gone"].values()
    ]
    found: dict[Missing, dict[str, None]] = defaultdict(dict)
    known: dict[str, set[tuple[str, str]]] = defaultdict(set)
    may: set[str] = set()
    for who, part, one in parts:
        its = {Missing("", said, said) for said in one["lacks"] if "*" not in said}
        at, raw = f"{one['text']}.files", b""
        try:
            raw = read(at)
            said = f"somebody took {at} away" if raw is None else CUT_OFF
        except HarnessError, OSError:
            # This runs for all repositories at once, and one table must not keep the list of the others back.
            said = f"{at} could not be read"
        these = tables(raw or b"")
        # Asked anew each time: somebody can bring it back.
        one.pop("table", None)
        if not whole(these):
            its.add(Missing("", said, said))
            one["table"] = said
        for file in (file for _, found_ in these for file in found_):
            if reason := _reason(file):
                why = f"{_CUT} ({file.why})" if file.state == CUT else file.why
                if unchecked(file):
                    why = f"{UNCERTAIN}. {why}" if why else UNCERTAIN
                its.add(Missing(file.path, why, reason))
            if file.state in (IN, CUT) and file.why.endswith(MAY):
                found[Missing(file.path, MAY, "")][who] = None
                may |= {file.path} if part not in ("gone", "old") else set()
        uncertain = sorted(it.path for it in its if it.why == UNCERTAIN)
        grouped = len(uncertain) > _MOST
        if grouped:
            found[Missing("", _uncertain(uncertain, at), UNCERTAIN)][who] = None
        for it in its:
            if not (grouped and it.why == UNCERTAIN):
                found[it][who] = None
            known[part].add((it.reason, it.path or who))
    # What is not on this machine any more is counted by itself, and so is what is kept of earlier days.
    repo["lacks"] = lacks(known[""] | known["shared"])
    repo["shared"] = lacks(known["shared"])
    repo["kept"] = lacks(known["old"])
    repo["may"] = len(may)
    return {it: [*who] for it, who in found.items()}


_SHARE: Final = "what many branches share"


def every(state: Row, found: Mapping[str, Mapping[Missing, Sequence[str]]]) -> str:
    """The reasons for omissions, the pieces affected and where to find the full lists of names."""
    text = (
        f"What is missing or different in the copy of {moment(state['at']).strip()}.\n"
    )
    text += f"{LIST} says the same in numbers.\n"
    may = ""
    for name, repo in state["repos"].items():
        said = [f"  {one}\n" for one in repo["trouble"]]
        if masked := repo.get("excluded"):
            text += f"\n{masked}\n{''.join(said)}"
            continue
        its = sorted(found[name].items(), key=lambda one: (one[0].reason in _RULE, one))
        for it, who in its:
            path = f"{quoted(it.path)}: " if it.path else ""
            if it.reason:
                said.append(f"  {path}{it.why} [{_some(who, 3)}]\n")
        text += f"\n{name}\n{''.join(said)}" if said else ""
        said = [
            f"  {quoted(it.path)} [{_some(who, 3)}]\n"
            for it, who in its
            if not it.reason
        ]
        may += f"\n{name}\n{''.join(said)}" if said else ""
    for name, one in _not_copied(state).items():
        text += f"\n{name}\n  {one}\n"
    return text + (f"\n\n{_THESE}\n{may}" if may else "")


_THESE: Final = "IN THE COPY AS THEY ARE, BUT THEY MAY HOLD A PASSWORD"


def _some(names: Sequence[str], most: int, other: str = "") -> str:
    """The first of them, and how many there are beside them if that is more than one."""
    if len(names) <= most + 1:
        return ", ".join(names)
    left = len(names) - most
    return f"{', '.join(names[:most])} and {many(left, other) if other else f'{left:,} more'}"


def _about(state: Row) -> str:
    """What the list cannot see, and by what it was decided what is unfinished."""
    text = "\n\nWHAT THIS LIST DOES NOT SAY\n\n"
    text += "  - Files that Git ignores were not looked at. They are not open work.\n"
    text += "  - A repository that no project in T3 knows is named only if it lies beside one that is known.\n"
    for name, repo in state["repos"].items():
        if repo["wanted"]:
            kinds = ", ".join(repo["wanted"])
            text += f"  - {name}: the project wants these files too, but nobody has confirmed it yet: {kinds}\n"
        if repo["others"]:
            more = ", ".join(f"{at} ({n:,})" for at, n in repo["others"].items())
            text += f"  - {name}: names of other kinds were only counted: {more}\n"
        if repo["held"]:
            text += f"  - {name}: {many(repo['held'], 'old state is', 'old states are')} at the server already or the same as a piece above.\n"
    text += "\n\nWHAT COUNTS AS THE SERVER\n\n"
    for name, repo in state["repos"].items():
        known = [
            f"{line}{'' if how == TOLD else f' at {oid[:12]}'}, {_since(when, how)}"
            for line, (oid, when, how) in repo["server"].items()
        ]
        known += [f"{one} did not answer" for one in repo["silent"]]
        if not repo["server"]:
            known.append("no server is known here, so everything counts as unfinished")
        text += _wrapped(f"{name}: {'. '.join(known)}", 6)
    return text


def _since(when: float, how: str) -> str:
    """How it is known where a line stands, and from when. A fetch that brings nothing new leaves no trace, so of a fetch
    only the last one that moved the line is known."""
    if not when:
        return "from a fetch, nobody knows when"
    on = day(when).strip()
    if how == TOLD:
        return f"as somebody said on {on}"
    return (
        f"{'as the server said' if how == ASKED else 'last moved by a fetch'} on {on}"
    )


def _how_old(state: Row) -> str:
    """How far one can go by what counts as the server. Whoever does not know it takes safe work for unfinished."""
    live = [repo for repo in state["repos"].values() if repo["pieces"]]
    none = sum(not repo["server"] for repo in live)
    old = sum(
        bool(repo["server"])
        and max(one[1] for one in repo["server"].values()) < state["at"] - 2 * 86_400
        for repo in live
    )
    text = ""
    if none:
        text += f"\nFor {many(none, 'repository', 'repositories')} no server is known here, so all their work counts as unfinished."
    if old:
        text += f"\nFor {many(old, 'repository', 'repositories')} the last news of the server is more than two days old, so work that is safe by now can be in it too."
    return text + ("\nThe end of the list says what counts." if text else "")


def slug(name: str) -> str:
    """A name of a branch or folder as part of the name of a file."""
    return re.sub(r"[^\w.-]+", "-", name, flags=re.ASCII).strip("-.")[-60:]


def line(text: str) -> str:
    """Words of somebody else for one line."""
    return threads.one_line(safe(text), 120)
