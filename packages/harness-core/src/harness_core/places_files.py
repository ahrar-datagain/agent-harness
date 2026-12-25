"""Which files a task names that lie beside the repositories: they go along when it starts on another machine.

A brief, the evidence and the place for the report mostly lie in a folder on the machine of whoever gives the work. Of 100
tasks that were read, 97 named such a path, and in 98 the single files came to less than 1 MB.

What is in Git goes as a commit. What somebody has changed there and not committed doesn't go, and neither does what lies in
somebody's worktree: then the task stays where it is."""

import hashlib
import os
import re
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import own_changes

type Row = dict[str, Any]

LARGEST: Final = 20 << 20
MANY: Final = 2_000
AREAS: Final = ("/dev/shm/", "/tmp/", "/var/tmp/")
"""Beside the home folder these are the places where work lies that is in no repository."""
# Whoever reads a sentence knows where a path ends. Here it ends before what closes a sentence, a quote or a bracket.
_PATH: Final = re.compile(
    r"(?<![\w:/.@$-])(~?/[^\s`'\"<>|;,()\[\]]+|[\w.-]+/[^\s`'\"<>|;,()\[\]]+)"
)
_END: Final = ".:!?*"
_SHUT: Final = (".ssh", ".gnupg", ".config", ".aws", ".kube")
"""Folders of the home folder in which each machine has its own sign-ins. Nothing goes out of them."""


class Stays(Exception):
    """Why this task can only be done where it was given. In words that go on after "It stays here:"."""


class File(NamedTuple):
    # From the home folder with `~/`, or absolute.
    name: str
    at: Path
    size: int
    mark: str


class Parcel(NamedTuple):
    """What goes along. `own` are files that each machine has for itself: they go only where there is none. `folders` are
    those in which something is to be written. `paths` are all that the task names below the home folder, as they stand in it."""

    files: list[File]
    own: list[File]
    folders: list[str]
    paths: dict[str, str]


def mark(at: Path) -> str:
    with at.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _name(at: str, home: Path) -> str:
    """How a path is called on every machine. Empty for one that is nobody's work, such as a program."""
    for one in {str(home), os.path.realpath(home)}:
        if at.startswith(f"{one}/"):
            return "~" + at.removeprefix(one)
    return at if at.startswith(AREAS) else ""


def _words(text: str) -> list[str]:
    """The paths in a text. Of one with a pattern in it the folder before that."""
    found: dict[str, None] = {}
    for word in _PATH.findall(text):
        plain = re.split(r"[*{}]", word, maxsplit=1)
        said = plain[0].rpartition("/")[0] if plain[1:] else word.rstrip(_END)
        if said.strip("~/"):
            found[said.rstrip("/")] = None
    return [*found]


def _inside(at: str, some: Collection[str]) -> bool:
    return any(at == one or at.startswith(f"{one}/") for one in some)


def _changed(repo: Path, paths: Sequence[str]) -> bool:
    """Whether something of it is not as in a commit. Ignored files count too: nobody else has them."""
    asked = ("status", "--porcelain", "--ignored", "-z", "--", *paths)
    return bool(own_changes.ask(repo, *asked))


def _below(at: Path, left: int) -> list[Path]:
    """All files in a folder, up to one more than fit."""
    found: list[Path] = []
    for folder, inner, names in os.walk(at):
        inner[:] = [
            name
            for name in inner
            if name not in (".git", "node_modules", "__pycache__")
        ]
        found += [way for name in names if not (way := Path(folder, name)).is_symlink()]
        if len(found) > left:
            break
    return found


def named(text: str, folder: Path, repos: Mapping[Path, Path], home: Path) -> Parcel:
    """What a task names, for a project in `folder` with these repositories and where each has its Git folder. Raises `Stays`
    if it can't be taken along."""
    trees = [str(one) for one in repos]
    asked: dict[Path, list[str]] = {}
    files, own = dict[str, Path](), dict[str, Path]()
    folders, paths = dict[str, None](), dict[str, str]()
    for word in _words(text):
        far = word.startswith(("/", "~/"))
        at = os.path.normpath(
            home / word[2:] if word.startswith("~/") else folder / word
        )
        name = _name(at, home) or _name(os.path.realpath(at), home)
        if not name:
            continue
        if far and not word.startswith("~"):
            paths[word] = name
        real = os.path.realpath(at)
        if hit := next((one for one in trees if _inside(at, [one])), ""):
            if at != hit and os.path.lexists(at):
                asked.setdefault(Path(hit), []).append(os.path.relpath(at, hit))
            continue
        if "/.t3/worktrees/" in f"{at}/":
            raise Stays(f"it names somebody's worktree ({word[-80:]})")
        first = name.removeprefix("~/").partition("/")[0]
        if name.startswith("~/") and first in _SHUT:
            raise Stays(f"it names settings of this machine ({word[-80:]})")
        if not os.path.exists(real):
            # Where the result is to go. A word that only looks like a path has no such folder.
            above = os.path.dirname(name)
            if far and os.path.isdir(os.path.dirname(real)) and above != "~":
                folders[above] = None
            continue
        if not far and not at.startswith(f"{folder}/"):
            continue
        if _name(at, home).removeprefix("~/").startswith("Documents/") and not _inside(
            at, [str(folder)]
        ):
            top = next(
                (up for up in (Path(at), *Path(at).parents) if (up / ".git").exists()),
                None,
            )
            if top:
                # Of another project. Whether it is the same there nobody has looked at.
                continue
        # The rules and tools of a project lie on each machine that has it, and so do those of the home folder.
        goes = own if name.startswith("~/.") or _inside(at, [str(folder)]) else files
        if os.path.isdir(real):
            if name.startswith("~/."):
                continue
            folders[name] = None
            for way in _below(Path(real), MANY - len(files) - len(own)):
                goes[f"{name}/{way.relative_to(real)}"] = way
        else:
            goes[name] = Path(real)
        if len(files) + len(own) > MANY:
            raise Stays(f"it names folders with more than {MANY} files")
    for repo, inner in asked.items():
        if _changed(repo, inner):
            raise Stays(f"it names files in {repo.name} that are in no commit")
    size = 0
    parts: list[list[File]] = [[], []]
    for n, group in enumerate((files, own)):
        for name, at in group.items():
            with suppress(OSError):
                many = at.stat().st_size
                size += many
                if size > LARGEST:
                    raise Stays("the files that it names come to more than 20 MB")
                parts[n].append(File(name, at, many, mark(at)))
    return Parcel(parts[0], parts[1], [*folders], paths)


def there(text: str, parcel: Parcel, home: str) -> str:
    """The text with the paths as they are on a machine with this home folder."""
    turned = {
        word: home + name[1:]
        for word, name in parcel.paths.items()
        if name.startswith("~/") and home + name[1:] != word
    }
    if not turned:
        return text
    # The longest first, and each only where it ends: one path can begin another one.
    some = "|".join(re.escape(word) for word in sorted(turned, key=len, reverse=True))
    return re.sub(rf"(?<![\w/.~-])({some})(?![\w-])", lambda hit: turned[hit[1]], text)
