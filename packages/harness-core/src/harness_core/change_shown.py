"""The change in some files, as whoever is to read it gets it: for `harness consult` and `land-check --review-packet`.

A reader needs the difference and not the files. It begins where the branch has begun, so what is committed is in it, and
what is still open as well. There is not room for everything, and not everything may go out. What is missing is named, each
time with the reason and with the way to it, because a reader takes what they are shown for all there is.

The number of questions to Git does not depend on how many files there are."""

import os
import re
from collections.abc import Collection, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Final, NamedTuple

from harness_core import calm_git, leak, open_file, own_changes, screen
from harness_core.errors import HarnessError
from harness_core.leak.scan import Scanner

LINES: Final = ("main", "master")
"""On a line where the work of all comes together nobody can tell which commits somebody means."""
LARGE_MB: Final = 1
FEW: Final = 12
"""So many names help. Of more is said how many there are."""

_SETTINGS: Final = (
    *("-c", "core.quotePath=false", "-c", "core.bigFileThreshold=2m"),
    "--literal-pathspecs",
)
_PATCH: Final = (
    *("--no-color", "--no-renames", "--relative", "--ignore-submodules=none"),
    *("--src-prefix=a/", "--dst-prefix=b/"),
)
"""The prefixes are said, because somebody can have set up other ones, or none."""
_FROM: Final = "`harness consult --from COMMIT`"
_FILE: Final = re.compile(r"^(?=diff --git )", re.MULTILINE)


class Change(NamedTuple):
    """`text` goes between the marks for code, and `about` are lines about it: where it begins, and what is missing."""

    text: str
    about: list[str]


class Held(HarnessError):
    """Something that stands in these files now may not leave this machine. So nothing goes out until it is repaired."""

    def __init__(self, hits: list[dict[str, Any]]) -> None:
        super().__init__("change_holds_secret")
        self.hits = hits


def _said(raw: bytes) -> str:
    return os.fsdecode(raw).strip()


def _commit(repo: Path, name: str) -> str:
    asked = "rev-parse", "--verify", "--quiet", "--end-of-options", name + "^{commit}"
    return _said(calm_git.look(repo, *asked, missing=True))


def _begins(repo: Path, since: str) -> tuple[str, str]:
    """The commit from which on it is shown, and in words what that means. Without a commit it is all that is there. Where Git
    can't say it, only what is open is shown. That is better than whole files."""
    head = _commit(repo, "HEAD")
    if since:
        if not (start := _commit(repo, since)):
            raise HarnessError("change_since_unknown")
        return start, f"everything since `{start[:12]}`, committed or not."
    if not head:
        return "", "all of it, because nothing is committed here yet."
    branch = _said(calm_git.look(repo, "symbolic-ref", "--quiet", "--short", "HEAD", missing=True))  # fmt: skip
    if branch in LINES:
        return (
            head,
            f"only what is not committed. On `{branch}` nobody can tell which commits are meant: {_FROM} says it.",
        )
    name = f"`{screen.name(branch)}`" if branch else "this checkout"
    open_ = "only what is not committed, because"
    try:
        since_ = own_changes.since(repo, branch, head)
    except HarnessError as exc:
        return head, f"{open_} Git can't say where the branch began ({exc.code}). {_FROM} says it."  # fmt: skip
    if not since_:
        return head, f"{open_} the log of {name} doesn't say where it began. {_FROM} says it."  # fmt: skip
    start = since_.commit
    if not start:
        return "", f"all of it, because {name} began with the very first commit."
    if since_.published:
        said = f"{open_} all commits of {name} are published." if start == head else f"everything since `{start[:12]}`, the newest published commit in it, committed or not."  # fmt: skip
        return start, said
    lie = "lies 1 commit that is" if since_.below == 1 else f"lie {since_.below} commits that are"  # fmt: skip
    more = f" Below that {lie} not published either: {_FROM} takes that in." if since_.below else ""  # fmt: skip
    if start == head:
        return head, f"{open_} nothing was committed on {name} since it was made.{more}"
    return start, f"everything since `{start[:12]}`, where {name} began, committed or not.{more}"  # fmt: skip


def _whole(root: Path, path: str, what: str) -> tuple[str, str]:
    """All of a file, written like a difference, with what it is. Or nothing, and why. It counts like a file of a commit: every
    kind of text, but no rows that somebody only put there for a test, and nothing whose name says that it holds secrets."""
    raw = open_file.read(root, path, LARGE_MB, known=True)
    if raw.why:
        return "", raw.why
    if not raw.mode:
        return "", "it is no file any more"
    if b"\0" in raw.data:
        return "", "it is no text"
    *rows, last = raw.data.decode(errors="replace").split("\n")
    body = ["+" + row for row in rows]
    if last:
        body += ["+" + last, "\\ No newline at end of file"]
    name = screen.name(path)
    head = f"diff --git a/{name} b/{name}\n{what}\n--- /dev/null\n+++ b/{name}"
    count = len(rows) + bool(last)
    return "\n".join([head, f"@@ -0,0 +1,{count} @@", *body]) + "\n", ""


def _names(paths: Sequence[str]) -> str:
    more = f" and {len(paths) - FEW} more" if len(paths) > FEW else ""
    return ", ".join(f"`{screen.name(path)}`" for path in paths[:FEW]) + more


def _around(paths: Collection[str]) -> set[str]:
    """These paths and every folder that one of them is in."""
    return {*paths, *(str(up) for path in paths for up in PurePosixPath(path).parents)}


def _listed(repo: Path, names: Sequence[str]) -> tuple[list[str], set[str]]:
    """Which files under these names Git does not know, and which it does."""
    asked = "ls-files", "-z", "-t", "--cached", "--others", "--exclude-standard"
    raw = calm_git.look(repo, *_SETTINGS, *asked, "--", *names)
    rows = [os.fsdecode(row).split(" ", 1) for row in raw.split(b"\0") if row]
    new = [path for kind, path in rows if kind == "?"]
    return new, {path for kind, path in rows if kind != "?"}


def shown(
    repo: Path,
    names: Sequence[str],
    room: int,
    *,
    since: str = "",
    first: Collection[str] = (),
    rules: leak.Ruleset | None = None,
    at: str = "",
) -> Change:
    """The change in these files and folders of one repository, in at most `room` letters.

    It begins with the commit `since`, or where the branch began. Files that are named in `first` come before the others. A
    file goes in whole or not at all, or a reader would take its beginning for all of it.

    With `rules` nothing goes out that may not leave this machine, and that is judged of every file before the room is shared
    out: a reader is also sent to what does not fit. If it stands in the file now, that is `Held`. If it is only in a line
    that was removed, nobody can repair it any more, so just this file stays out, and no command shows it.

    `at` is the folder of the repository, for the command, if that is not where the reader begins. Before the first file Git
    says which ones somebody still has to merge. Only if not one file fits, the beginning of one goes in, and it says that it is
    one."""
    names = list(dict.fromkeys(names))
    few = names if len(names) <= own_changes.FEW else []
    try:
        start, begins = _begins(repo, since)
        base = start or _said(calm_git.look(repo, "hash-object", "-t", "tree", "--stdin"))  # fmt: skip
        raw = calm_git.look(repo, *_SETTINGS, "diff", *_PATCH, base, "--", *few)
        new, known = _listed(repo, few)
        what = "new file, not committed"
    except HarnessError as exc:
        if exc.code == "change_since_unknown":
            raise
        what, raw, base, known = "the whole file as it is now", b"", "", set[str]()
        new = [name for name in names if (repo / name).is_file()]
        begins = f"the files as they are now. Git can't say what was changed in them ({exc.code})."  # fmt: skip

    wanted, root = {*names}, Path(os.path.realpath(repo))
    said, pieces, why = list[str](), list[tuple[str, str]](), dict[str, str]()
    for text in _FILE.split(os.fsdecode(raw)):
        if not text.startswith("diff --git "):
            said += [f"- {screen.line(row)}" for row in text.splitlines() if row]
            continue
        path = own_changes.path_in(text.partition("\n")[0])
        if few or wanted & _around([path]):
            pieces.append((path, text))
    for path in new:
        if few or wanted & _around([path]):
            text, reason = _whole(root, path, what)
            if reason:
                why[path] = reason
            else:
                pieces.append((path, text))

    changed = _around([path for path, _ in pieces] + [*why])
    out, long, kept = list[str](), list[tuple[str, str]](), list[str]()
    held = list[dict[str, Any]]()

    def may(path: str, text: str) -> bool:
        """A name that says that the file holds secrets is no matter any more once the file is gone. The name can hold one
        itself, so it is shown without."""
        if rules is None:
            return True
        names = rules.path_hits(path)
        if not names and not leak.scan_text(rules, text, path=path).hits:
            return True
        now = "\n".join(row for row in text.split("\n") if row[:1] != "-")
        found = [hit.pattern_id for hit in leak.scan_text(rules, now, path=path).hits]
        found += names if os.path.lexists(repo / path) else []
        name = Scanner(rules).display(path)
        held.extend({"path": name, "line": 0, "col": 0, "pattern": one} for one in found)  # fmt: skip
        kept.append(path)
        return False

    fits = [one for one in pieces if may(*one)]
    if held:
        raise Held(held)
    for path, text in sorted(fits, key=lambda one: one[0] not in first):
        if len(text) > room:
            long.append((path, text))
        else:
            out.append(text)
            room -= len(text)
    fresh, cut = {*new}, ""
    if long and not out and (begin := long[0][1][: max(room, 0)].rpartition("\n")[0]):
        cut = long[0][0]
        out.append(begin + "\n")

    def way(paths: Sequence[str]) -> str:
        """The command that shows these. Empty if no quoting makes it safe."""
        named = [*paths] if len(paths) <= FEW else list[str]()
        if at and named:
            return screen.command("git -C {} diff {} -- {}", at, base, named)
        if at:
            return screen.command("git -C {} diff {}", at, base)
        return screen.command("git diff {} -- {}", base, named) if named else screen.command("git diff {}", base)  # fmt: skip

    if cut:
        shows = way([cut]) if cut not in fresh else ""
        rest_ = f"`{shows}` shows all of it" if shows else "Read all of it there"
        said.append(f"- Of {_names([cut])} this is only the beginning, because the rest has no room. {rest_}.")  # fmt: skip
    if old := [path for path, _ in long if path not in fresh and path != cut]:
        shows = way(old)
        ends = f" `{shows}` shows it." if shows else ""
        said.append(f"- Not in here, because there is no room for it: {_names(old)}.{ends}")  # fmt: skip
    if new_ := [path for path, _ in long if path in fresh and path != cut]:
        said.append(f"- Too long for here, so read them there: {_names(new_)}.")
    said += [f"- Not in here: {_names([path])}, {reason}." for path, reason in list(why.items())[:FEW]]  # fmt: skip
    if len(why) > FEW:
        said.append(f"- And {len(why) - FEW} more files that are not in here.")
    if kept:
        said.append(f"- Left out, because something in a line that was removed may not leave this machine: {_names(kept)}.")  # fmt: skip

    rest = [name for name in names if name not in changed]
    there = _around(known) if rest else set[str]()
    for reason, found in (
        ("No difference", [name for name in rest if name in there]),
        ("Not known to Git, or ignored by it", [name for name in rest if name not in there and os.path.lexists(repo / name)]),
        ("Not there", [name for name in rest if name not in there and not os.path.lexists(repo / name)]),
    ):  # fmt: skip
        if found:
            said.append(f"- {reason}: {_names(found)}.")
    text = "".join(out).encode(errors="surrogateescape").decode(errors="replace")
    return Change(text, [f"- What is shown: {begins}", *said])
