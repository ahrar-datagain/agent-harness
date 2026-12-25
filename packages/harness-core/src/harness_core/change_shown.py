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
    # Somebody can have set up other ones, or none.
    *("--src-prefix=a/", "--dst-prefix=b/"),
)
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
    """The commit from which on it is shown, and in words what that means. Without a commit it is all that is there."""
    head = _commit(repo, "HEAD")
    if since:
        if not (start := _commit(repo, since)):
            raise HarnessError("change_since_unknown")
        return start, f"everything since `{start[:12]}`, committed or not"
    if not head:
        return "", "nothing is committed here yet, so all of it is new"
    branch = _said(calm_git.look(repo, "symbolic-ref", "--quiet", "--short", "HEAD", missing=True))  # fmt: skip
    if branch in LINES:
        return (
            head,
            f"only what is not committed. On `{branch}` nobody can tell which commits are meant: `harness consult --from COMMIT` says it",
        )
    try:
        start, open_ = own_changes.began(repo, branch, head)
    except HarnessError as exc:
        # What is open can still be told apart, and that is better than whole files.
        return head, f"only what is not committed, because Git can't say where the branch began ({exc.code}). `harness consult --from COMMIT` says it"  # fmt: skip
    if not open_:
        return head, "only what is not committed, because every commit here is published"  # fmt: skip
    if not start:
        return "", "all of it, because nothing here is published"
    return start, f"everything since `{start[:12]}`, where {f'`{screen.name(branch)}`' if branch else 'this checkout'} began, committed or not"  # fmt: skip


def _whole(root: Path, path: str, what: str) -> tuple[str, str]:
    """All of a file, written like a difference, with what it is. Or nothing, and why."""
    raw = open_file.read(root, path, LARGE_MB, known=False)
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
) -> Change:
    """The change in these files and folders of one repository, in at most `room` letters.

    It begins with the commit `since`, or where the branch began. Files that are named in `first` come before the others. A
    file goes in whole or not at all, or a reader would take its beginning for all of it.

    With `rules` nothing goes out that may not leave this machine. If it stands in the file now, that is `Held`. If it is
    only in a line that was removed, nobody can repair it any more, so just this file stays out."""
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
        begins = f"the files as they are now. Git can't say what was changed in them ({exc.code})"  # fmt: skip

    wanted, root = {*names}, Path(os.path.realpath(repo))
    said, pieces, why = list[str](), list[tuple[str, str]](), dict[str, str]()
    for text in _FILE.split(os.fsdecode(raw)):
        if not text.startswith("diff --git "):
            # Git says there which files somebody still has to merge.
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

    def goes(path: str, text: str) -> bool:
        if rules is not None and leak.scan_text(rules, text, path=path).hits:
            now = "\n".join(row for row in text.split("\n") if row[:1] != "-")
            hits = leak.scan_text(rules, now, path=path).hits
            held.extend(
                {"path": path, "line": 0, "col": 0, "pattern": hit.pattern_id}
                for hit in hits
            )
            kept.append(path)
            return False
        out.append(text.encode(errors="surrogateescape").decode(errors="replace"))
        return True

    for path, text in sorted(pieces, key=lambda one: one[0] not in first):
        if len(text) > room:
            long.append((path, text))
        elif goes(path, text):
            room -= len(text)
    if long and not out and (begin := long[0][1][: max(room, 0)].rpartition("\n")[0]):
        # The beginning of one is better than nothing, as long as it says that it is one.
        path = long[0][0]
        if goes(path, begin + "\n"):
            said.append(f"- Of {_names([path])} this is only the beginning. The rest did not fit.")  # fmt: skip

    if held:
        raise Held(held)
    fresh = {*new}
    if old := [path for path, _ in long if path not in fresh]:
        way = screen.command("git diff {} -- {}", base, old) if len(old) <= FEW else screen.command("git diff {}", base)  # fmt: skip
        ends = f" `{way}` shows it." if way else ""
        said.append(f"- Not in here, because there is no room for it: {_names(old)}.{ends}")  # fmt: skip
    if new_ := [path for path, _ in long if path in fresh]:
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
    return Change("".join(out), [f"- What is shown: {begins}.", *said])
