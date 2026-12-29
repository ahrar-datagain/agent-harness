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
_MANY: Final = "*"
_NOBODY_KNOWS: Final = "?"

_KINDS: Final = ("error: ", "warning: ", "fatal: ")
_LEFT_OUT: Final = re.compile(
    r"warning: ignoring (broken ref|ref with broken name) (.+)", re.DOTALL
)
_NAMED: Final = re.compile(
    r"(?:error|warning): ((?:refs|worktrees)/[^:]+): \w+: .*", re.DOTALL
)
# Git can read such a name all the same (INFO). An alias has no commit itself: https://git-scm.com/docs/git-fsck
_ADVICE: Final = re.compile(
    r"(?:error|warning): (?:HEAD|(?:refs|worktrees)/[^:]+):"
    r" (?:refMissingNewline|trailingRefContent|symlinkRef|symrefTargetIsNotARef): .*",
    re.DOTALL,
)
_QUOTED: Final = re.compile(r"'(.+)'", re.DOTALL)
_ASKED: Final = ("refs/heads/", REMOTE, "refs/stash")
_ODD: Final = re.compile(
    r"[\x00-\x20~^:?*\[\\\x7f]|\.\.|@\{|//|(?:^|/)\.|\.lock(?:/|$)|[/.]$"
)
_OID: Final = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def shown(ref: str) -> str:
    name = ref.removeprefix("refs/heads/").removeprefix(REMOTE)
    return "" if not name.isprintable() or credential_text.find(name) else name


def _look(repo: Path) -> str:
    return shlex.join(["git", "-C", str(repo), "refs", "verify"])


def _whole(said: Iterable[str]) -> list[str]:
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
    if not (quoted := _QUOTED.search(line)):
        return ""
    if quoted[1].startswith("refs/"):
        return quoted[1]
    at, store = Path(repo, quoted[1]), os.path.realpath(parity.store(repo))
    return os.path.relpath(os.path.realpath(at.parent), store) + "/" + at.name


def _verified(repo: Path) -> list[str]:
    said: list[str] = []
    try:
        parity.read(repo, "refs", "verify", warned=said, anyway=True)
    except HarnessError as exc:
        if exc.detail.get("reason") == "timeout":
            raise
        return [""]
    return _whole(said)


def _always(repo: Path) -> set[str]:
    said: list[str] = []
    parity.read(repo, "rev-parse", "--git-dir", warned=said)
    return {*_whole(said)}


def standing(refs: Mapping[str, str], warned: list[str]) -> dict[str, str]:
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
    if not line.isprintable() or credential_text.find(line):
        return "Git says something that the harness does not know, and that is not shown here"
    return f"Git says something that the harness does not know: {line[:300]}"


def _checkout(repo: Path, name: str) -> tuple[str, Way]:
    at = parity.store(repo) / name
    folder = str(at.parent)
    try:
        said = os.fsdecode((at.parent / "gitdir").read_bytes()).removesuffix("\n")
        folder = os.path.dirname(os.path.normpath(at.parent / said))
    except OSError, ValueError:
        pass
    return folder, checkout_way(folder, at)


def headless(trees: Iterable[Mapping[str, str]]) -> dict[str, Way]:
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
    text = file.read_bytes()[:200].decode("ascii", errors="replace").strip()
    return text if _OID.fullmatch(text) and text.strip("0") else ""


def _packed(repo: Path, ref: str) -> str:
    try:
        for row in (parity.store(repo) / "packed-refs").read_bytes().splitlines():
            oid, _, name = os.fsdecode(row).partition(" ")
            if name == ref and _OID.fullmatch(oid):
                return oid
    except OSError:
        pass
    return ""


def _tip(repo: Path, ref: str) -> str:
    with suppress(OSError):
        return _content(parity.store(repo) / ref)
    return _packed(repo, ref).strip("0")


def _way_back(repo: Path, ref: str, listed: Container[str]) -> Way:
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
    if not ref.startswith(REMOTE):
        return ""
    remotes = os.fsdecode(parity.read(repo, "remote")).splitlines()
    mine = [one for one in remotes if ref.startswith(f"{REMOTE}{one}/")]
    return max(mine, key=len, default="")


def _on_nothing(repo: Path, ref: str, what: str) -> Way:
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
