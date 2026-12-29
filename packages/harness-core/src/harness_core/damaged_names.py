"""Names that Git leaves out of its lists: what cannot be trusted, and how each of them comes back.

A name that Git cannot read is not one that is not there. Git leaves both out. Of some it says so beside its answer, in
words that can change. Of others it says nothing: of a folder that nobody may open, or of a damaged list of all names.
`git refs verify` says that without any words of its own being read. So whoever only shows names asks for nothing more, and
whoever decides something asks that as well."""

import os
import re
import shlex
from collections.abc import Container, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final

from harness_core import credential_text, parity
from harness_core.errors import HarnessError
from harness_core.parity import REMOTE, Way

REST: Final = ""
"""The key of a doubt that has no name. While there is one, nobody knows that a name that is missing is not there."""
_MANY: Final = "*"
_NOBODY_KNOWS: Final = "?"
"""What a sentence of Git can be about instead of one name. Neither can be a name in Git."""

_KINDS: Final = ("error: ", "warning: ", "fatal: ")
_LEFT_OUT: Final = re.compile(
    r"warning: ignoring (broken ref|ref with broken name) (.+)", re.DOTALL
)
_NAMED: Final = re.compile(
    r"(?:error|warning): ((?:refs|worktrees)/[^:]+): \w+: .*", re.DOTALL
)
"""What `git refs verify` calls by its name."""
# Git can read such a name all the same (INFO). An alias has no commit itself: https://git-scm.com/docs/git-fsck
_ADVICE: Final = re.compile(
    r"(?:error|warning): (?:HEAD|(?:refs|worktrees)/[^:]+):"
    r" (?:refMissingNewline|trailingRefContent|symlinkRef|symrefTargetIsNotARef): .*",
    re.DOTALL,
)
_QUOTED: Final = re.compile(r"'(.+)'", re.DOTALL)
"""What it only quotes: a path, or a line of `packed-refs`."""
_ASKED: Final = ("refs/heads/", REMOTE, "refs/stash")
# Git allows none of these in a name (`git check-ref-format`).
_ODD: Final = re.compile(
    r"[\x00-\x20~^:?*\[\\\x7f]|\.\.|@\{|//|(?:^|/)\.|\.lock(?:/|$)|[/.]$"
)
_OID: Final = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def shown(ref: str) -> str:
    """A name as people know it. Empty where it can hold a secret, or a sign that nobody sees. Then nobody is shown it."""
    name = ref.removeprefix("refs/heads/").removeprefix(REMOTE)
    return "" if not name.isprintable() or credential_text.find(name) else name


def _look(repo: Path) -> str:
    return shlex.join(["git", "-C", str(repo), "refs", "verify"])


def _whole(said: Iterable[str]) -> list[str]:
    """What Git has said, by sentence. A name with a line break in it goes over several lines. Its advice is about no name."""
    found: list[str] = []
    for line in said:
        if line.startswith("hint:"):
            continue
        if found and not line.startswith(_KINDS):
            found[-1] += "\n" + line
        else:
            found.append(line)
    return found


def _about(repo: Path, line: str) -> str:
    """The name that a sentence quotes, or whose file. Empty where that is no name of this repository. A folder on the way can
    be called like a part of a name. So it counts from where the names begin."""
    if not (quoted := _QUOTED.search(line)):
        return ""
    if quoted[1].startswith("refs/"):
        return quoted[1]
    at, store = Path(repo, quoted[1]), os.path.realpath(parity.store(repo))
    return os.path.relpath(os.path.realpath(at.parent), store) + "/" + at.name


def _verified(repo: Path) -> list[str]:
    """What is wrong by `git refs verify`. An empty sentence where Git gives up without a word. If it only takes too long,
    nothing need be wrong, and the error goes on."""
    said: list[str] = []
    try:
        parity.read(repo, "refs", "verify", warned=said, anyway=True)
    except HarnessError as exc:
        if exc.detail.get("reason") == "timeout":
            raise
        return [""]
    return _whole(said)


def _always(repo: Path) -> set[str]:
    """What Git says here whatever it is asked, for example of settings that it may not read."""
    said: list[str] = []
    parity.read(repo, "rev-parse", "--git-dir", warned=said)
    return {*_whole(said)}


def standing(refs: Mapping[str, str], warned: list[str]) -> dict[str, str]:
    """Those of these names that stand on a commit.

    Git's list of all names can hold one with only zeros. Git hands it out, and says nothing of it. So `warned` gets that
    here, as if Git had left it out."""
    lost = [ref for ref, tip in refs.items() if not tip.strip("0")]
    warned += [f"warning: ignoring broken ref {ref}" for ref in lost]
    return {ref: tip for ref, tip in refs.items() if tip.strip("0")}


def ways(
    repo: Path,
    warned: Iterable[str],
    listed: Container[str],
    *,
    decides: bool = False,
    asked: tuple[str, ...] = _ASKED,
    remarks: list[str] | None = None,
) -> dict[str, Way]:
    """What nobody can rely on among the names of a repository, each with the way back.

    `listed` are the names that Git has listed, and `warned` is what it said beside them. A checkout whose own `HEAD` is
    damaged stands under its folder. Where more than one name can be missing, that stands under `REST`.

    `decides` is for whoever decides something by what is there or not. It is one question more. `asked` says how the names
    begin that somebody wants to know of. What is wrong with others is nothing to them. A sentence that we do not know
    closes nothing, because most of them are about something else. `remarks` gets those. A name that was cut or changed on the
    way can be that of a healthy one, so that only stands under `REST`. Git's check is asked twice, because somebody can have
    moved a branch just then. A Git that gives up the second time takes nothing back. And it calls an empty list of tables
    healthy, though that has no name any more."""
    found: dict[str, Way] = {}
    rest, unknown = False, list[str]()
    for line in _whole(warned):
        about = _LEFT_OUT.fullmatch(line)
        if not about:
            unknown.append(line)
            continue
        odd = about[1] != "broken ref"
        if about[2] not in listed and odd is bool(_ODD.search(about[2])):
            found[about[2]] = _way_back(repo, about[2], listed)
        else:
            rest = True
    if decides:
        said = {
            line: _means(repo, line, asked, listed, found) for line in _verified(repo)
        }
        if told := {line: ref for line, ref in said.items() if ref}:
            again = _verified(repo)
            told = {k: ref for k, ref in told.items() if k in again or again == [""]}
        for line, ref in told.items():
            if ref == _NOBODY_KNOWS:
                unknown.append(line)
            elif ref == _MANY:
                rest = True
            elif ref.startswith("worktrees/"):
                folder, way = _checkout(repo, ref)
                found[folder] = way
            else:
                found[ref] = _way_back(repo, ref, listed)
        tables = parity.store(repo) / "reftable/tables.list"
        rest |= tables.parent.is_dir() and not (
            tables.is_file() and tables.stat().st_size
        )
    if rest:
        said = (
            "Git cannot read every branch here, and nobody knows which ones are missing"
        )
        found[REST] = Way(f"{said}: `{_look(repo)}` can say more")
    if unknown and remarks is not None:
        always = _always(repo)
        remarks += [_remark(line) for line in unknown if line not in always]
    return found


def _means(
    repo: Path,
    line: str,
    asked: tuple[str, ...],
    listed: Container[str],
    found: Container[str],
) -> str:
    """What is missing by a sentence of Git's check: a name, `_MANY`, or `_NOBODY_KNOWS`. Empty if it is nothing of what
    is asked for here, or known already. After `fatal` it gave up on the way. A file that it can't read it names, but a folder
    can have any number of names in it, also a folder of another kind."""
    if _ADVICE.fullmatch(line):
        return ""
    if not line or line.startswith("fatal: "):
        return _MANY
    named = _NAMED.fullmatch(line)
    ref = named[1] if named else _about(repo, line)
    if ref in listed or ref in found:
        return ""
    if ref.startswith("worktrees/"):
        return ref if ref.endswith("/HEAD") else ""
    if ref.startswith(asked):
        return ref if named else _MANY
    if ref.startswith("refs"):
        return _MANY if any(one.startswith(ref) for one in asked) else ""
    if line.startswith("error: ") and "packed-refs" in line:
        return _MANY
    return _NOBODY_KNOWS


def _remark(line: str) -> str:
    """What Git has said, for people. Not where it can hold a secret, or a sign that nobody sees."""
    if not line.isprintable() or credential_text.find(line):
        return "Git says something that the harness does not know, and that is not shown here"
    return f"Git says something that the harness does not know: {line[:300]}"


def _checkout(repo: Path, name: str) -> tuple[str, Way]:
    """A linked checkout whose own `HEAD` is damaged. Its folder is no repository for Git any more."""
    at = parity.store(repo) / name
    folder = str(at.parent)
    try:
        said = os.fsdecode((at.parent / "gitdir").read_bytes()).removesuffix("\n")
        folder = os.path.dirname(os.path.normpath(at.parent / said))
    except OSError, ValueError:
        pass
    return folder, checkout_way(folder, at)


def headless(trees: Iterable[Mapping[str, str]]) -> dict[str, Way]:
    """The linked checkouts whose own `HEAD` is damaged, as far as Git's list and the folders show it."""
    found: dict[str, Way] = {}
    for tree in trees:
        folder = tree["worktree"]
        if tree.get("HEAD", "0").strip("0") or {"branch", "bare"} & tree.keys():
            continue
        try:
            slot = (Path(folder) / ".git").read_text().removeprefix("gitdir: ").strip()
        except OSError, ValueError:
            continue
        found[folder] = checkout_way(folder, Path(folder, slot, "HEAD"))
    return found


def checkout_way(folder: str, head: Path) -> Way:
    said = f"Git cannot read what {folder} stands on"
    if head.is_file() and not os.access(head, os.R_OK):
        said += ", because nobody may read its file"
        return Way(said, shlex.join(["chmod", "u+r", str(head)]))
    said += f": {head} is damaged"
    try:
        moves = [new for _, new, *_ in parity.moves_in(head.parent / "logs/HEAD")]
    except OSError, ValueError:
        moves = []
    last = moves[-1] if moves else ""
    return Way(said + (f". By its log it stood at {last}" if last.strip("0") else ""))


def _content(file: Path) -> str:
    """The commit in the file of a name. Empty where it has none."""
    text = file.read_bytes()[:200].decode("ascii", errors="replace").strip()
    return text if _OID.fullmatch(text) and text.strip("0") else ""


def _packed(repo: Path, ref: str) -> str:
    """Where a name stood when Git put many into one file. It counts again as soon as the file of the name is gone."""
    try:
        for row in (parity.store(repo) / "packed-refs").read_bytes().splitlines():
            oid, _, name = os.fsdecode(row).partition(" ")
            if name == ref and _OID.fullmatch(oid):
                return oid
    except OSError:
        pass
    return ""


def _tip(repo: Path, ref: str) -> str:
    """The commit of a name whose file Git can read. Empty where there is none."""
    with suppress(OSError):
        return _content(parity.store(repo) / ref)
    return _packed(repo, ref).strip("0")


def _way_back(repo: Path, ref: str, listed: Container[str]) -> Way:
    """As long as its file is there, no command of Git repairs or removes a name. So the file goes first, and is kept.

    No way loses a commit, or puts a name back to an older one, without saying so. Two people can run the same one, or one
    person twice: whoever finds the name healthy changes nothing. If a step fails, all is as it was. In the place where the file
    is kept two names never share one. If the name has a commit by now, somebody was just writing it, or Git has another
    reason. Of a remote only this name is fetched. A fetch of all goes well too where the server has it no more, and an older
    one would count. Git is told where the name stands without its file, and refuses if that is another place by then. The check
    asks for a commit, because one with only zeros is a name for Git too."""
    name, look = shown(ref), _look(repo)
    if not name:
        return Way(
            "Git cannot read a name that is not shown here, as it can hold a secret or signs that nobody sees:"
            f" `{look}` says which"
        )
    head = ref.startswith("refs/heads/")
    what = f"Git cannot read {'the branch ' if head else ''}{name}"
    store, git = parity.store(repo), ["git", "-C", str(repo)]
    file = store / ref
    said = ref.removeprefix("refs/").replace("%", "%25").replace("/", "%2F")
    kept = store / f"damaged-{said}"
    aside = shlex.join(["mv", str(file), str(kept)])
    try:
        commit = _content(file)
    except PermissionError:
        if os.access(file.parent, os.X_OK):
            said = f"{what}, because nobody may read its file"
            return Way(said, shlex.join(["chmod", "u+r", str(file)]))
        return Way(f"{what}: `{look}` says why")
    except FileNotFoundError:
        return _on_nothing(repo, ref, what)
    except OSError:
        return Way(f"{what}: `{look}` says why")
    if _ODD.search(ref):
        said = f"Git allows no {'branch' if head else 'name'} called {name}"
        if not commit:
            return Way(said, aside, "puts it aside")
        new = re.sub(r"[^\w-]+|_+", "-", name, flags=re.ASCII).strip("-")
        new = f"refs/heads/{new or 'found'}-{commit[:7]}"
        said += f". It has commit {commit[:12]}"
        if new in listed and _tip(repo, new) == commit:
            return Way(f"{said}, and so has {shown(new)}", aside, "puts it aside")
        make = shlex.join([*git, "update-ref", new, commit, "0" * len(commit)])
        return Way(said, f"{make} && {aside}", f"keeps that as {shown(new)}")
    if commit:
        return Way(f"{what}: `{look}` says why")
    below = _packed(repo, ref)
    if remote := _remote(repo, ref):
        back = [*git, "remote", "set-head", remote, "--auto"]
        if ref != f"{REMOTE}{remote}/HEAD":
            theirs = "refs/heads/" + ref.removeprefix(f"{REMOTE}{remote}/")
            back = [*git, "fetch", remote, f"+{theirs}:{ref}"]
    elif last := parity.stood(repo, ref):
        back = [*git, "update-ref", ref, last, below or "0" * len(last)]
    else:
        said = f"{what}, and Git's log does not say where it stood"
        if below.strip("0"):
            said += f". Without {file} it goes back to {below[:12]}, which can be an older commit"
        fsck = shlex.join([*git, "fsck"])
        return Way(f"{said}. Before you move that file away, look with `{fsck}` for commits that no branch has any more")  # fmt: skip
    healthy = shlex.join(
        [*git, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]
    )
    undo = shlex.join(["mv", str(kept), str(file)])
    return Way(
        what,
        f"{healthy} || {{ {aside} && {{ {shlex.join(back)} || {{ {undo}; false; }}; }}; }}",
    )


def _remote(repo: Path, ref: str) -> str:
    """The server from which a name comes. Its own name can have a slash. Empty for any other name."""
    if not ref.startswith(REMOTE):
        return ""
    remotes = os.fsdecode(parity.read(repo, "remote")).splitlines()
    mine = [one for one in remotes if ref.startswith(f"{REMOTE}{one}/")]
    return max(mine, key=len, default="")


def _on_nothing(repo: Path, ref: str, what: str) -> Way:
    """A name without a file of its own. In the list of all names it can stand on nothing.

    As long as one does, no fetch works. So also one of a server goes back to where it stood, and the next fetch moves it.
    Git refuses that as soon as the name stands on something."""
    git = ["git", "-C", str(repo)]
    below = _packed(repo, ref)
    if not below or below.strip("0"):
        return Way(f"{what}: `{_look(repo)}` says why")
    if last := parity.stood(repo, ref):
        return Way(what, shlex.join([*git, "update-ref", ref, last, below]))
    if remote := _remote(repo, ref):
        asks = [*git, "ls-remote", remote, "refs/heads/" + ref.removeprefix(f"{REMOTE}{remote}/")]  # fmt: skip
        return Way(f"{what}, and Git's log does not say where it stood: `{shlex.join(asks)}` says where the server has it")  # fmt: skip
    fsck = shlex.join([*git, "fsck"])
    return Way(f"{what}, and Git's log does not say where it stood: look with `{fsck}` for commits that no branch has any more")  # fmt: skip
