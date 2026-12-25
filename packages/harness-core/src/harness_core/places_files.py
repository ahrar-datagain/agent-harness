"""Which files a task names that lie beside the repositories: they go along when it starts on another machine.

A brief, the evidence and the place for the report mostly lie in a folder on the machine of whoever gives the work. Of 100
tasks that were read, 97 named such a path, and in 98 the single files came to less than 1 MB.

What is in Git goes as a commit. What somebody has changed there and not committed doesn't go, and neither does what lies in
somebody's worktree, in a folder that is shut by `[places.shut]` of host.toml, or what has a password or a key in it: then
the task stays where it is."""

import hashlib
import os
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import host, own_changes, paths, secret_files

type Row = dict[str, Any]
type Shut = Mapping[tuple[int, int], Sequence[str]]

LARGEST: Final = 20 << 20
MANY: Final = 2_000
AREAS: Final = ("/dev/shm/", "/tmp/", "/var/tmp/")
"""Beside the home folder these are the places where work lies that is in no repository."""
# Whoever reads a sentence knows where a path ends. Here it ends before what closes a sentence, a quote or a bracket.
_PATH: Final = re.compile(
    r"(?<![\w:/.@$-])(~?/[^\s`'\"<>|;,()\[\]]+|[\w.-]+/[^\s`'\"<>|;,()\[\]]+)"
)
_END: Final = ".:!?*"
_ENV: Final = re.compile(r"/\.env(\.[^/]*)?(/|$)")
_HOME: Final = re.compile(r"\$(HOME\b|\{HOME\})(?=/)")
_SHUT: Final = (".ssh", ".gnupg", ".config", ".aws", ".kube")
"""Folders of the home folder in which each machine has its own sign-ins. Nothing goes out of them."""


class Stays(Exception):
    """Why this task can only be done where it was given. In words that go on after "It stays here:"."""


class Rules(NamedTuple):
    """`[places]` of host.toml. `take` says whether agents of others may be put here, and `last` whether only if no other
    machine has room. `shut` has what never leaves this machine, each with the patterns of what may all the same."""

    take: bool = True
    last: bool = False
    shut: Mapping[Path, Sequence[str]] = {}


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


def rules(config: paths.HarnessPaths) -> Rules:
    """What this machine says. If something in it can't be understood, or what is shut isn't there, nobody knows what was
    meant. Then it raises `Stays`, and no thread goes or comes."""
    said: object = host.settings(config).get("places", {})
    table = cast(Row, said) if isinstance(said, dict) else {"places": said}
    if odd := [*(table.keys() - {"take", "last", "shut"})]:
        raise Stays(f"`[places]` of host.toml has something unknown in it ({odd[0]})")
    take, last = table.get("take", True), table.get("last", False)
    shut: object = table.get("shut", {})
    if type(take) is not bool or type(last) is not bool or not isinstance(shut, dict):
        raise Stays("in `[places]` of host.toml something has the wrong form")
    found: dict[Path, Sequence[str]] = {}
    for name, open_ in cast(dict[str, object], shut).items():
        at = host.place(config, name)
        some = cast(list[object], open_) if isinstance(open_, list) else [None]
        fits = [one for one in some if isinstance(one, str) and one]
        if len(fits) < len(some) or not at.is_absolute() or not at.exists():
            raise Stays(
                f"`[places.shut]` of host.toml names something that isn't there, or without a list of patterns ({name})"
            )
        found[at] = fits
    return Rules(take, last, found)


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


def _is_shut(at: str, shut: Shut) -> bool:
    """Whether it never leaves this machine, by its own path or by where a link leads. A folder is known by its number on the
    disk, so another way to write it is the same one."""
    for way in {at, os.path.realpath(at)}:
        if _ENV.search(way):
            return True
        for up in (Path(way), *Path(way).parents) if shut else ():
            with suppress(OSError):
                open_ = shut.get(_number(up))
                if open_ is not None and not any(
                    Path(way).relative_to(up).full_match(some) for some in open_
                ):
                    return True
    return False


def _number(at: Path) -> tuple[int, int]:
    info = at.stat()
    return info.st_dev, info.st_ino


def _private(at: str, home: Path) -> str:
    """What it is, if every machine has its own. Empty for what others may read."""
    for way in (at, os.path.realpath(at)):
        if secret_files.by_path(way):
            return "a file for keys or passwords"
        if _name(way, home).removeprefix("~/").partition("/")[0] in _SHUT:
            return "settings of this machine"
    return ""


def _by_name(text: str, folder: Path, shut: Iterable[Path]) -> list[str]:
    """What is shut in this project and stands in the text by its name alone, without a path."""
    return [
        str(one)
        for one in shut
        if one.is_relative_to(folder)
        and re.search(rf"(?<![\w/.~-]){re.escape(one.name)}/?(?![\w/-])", text)
    ]


def has_secret(data: bytes) -> bool:
    """Whether a password or a key stands in a file. An archive is looked into, and one that can't be opened counts as one that
    has it. A picture or a PDF can't be read here."""
    from harness_core import credential_text, leak
    from harness_core.leak.builtins import TOKEN_CLASSES

    with suppress(UnicodeDecodeError):
        if any(one.sure for one in credential_text.find(data.decode())):
            return True
    keys = leak.Ruleset.local(classes=frozenset(TOKEN_CLASSES))
    hits = leak.scan_archive(keys, data, path="file").hits
    return any(hit.pattern_id != "scan.unsupported" for hit in hits)


def _below(at: Path, left: int, home: Path, shut: Shut) -> list[Path]:
    """All files in a folder, up to one more than fit. Raises `Stays` if one of them, or where a link in it leads, never leaves
    this machine."""
    found: list[Path] = []
    for folder, inner, names in os.walk(at):
        inner[:] = [
            name
            for name in inner
            if name not in (".git", "node_modules", "__pycache__")
        ]
        for way in (Path(folder, name) for name in (*names, *inner)):
            link = way.is_symlink()
            if way.is_dir() and not link:
                continue
            if _is_shut(str(way), shut) or _private(str(way), home):
                raise Stays(
                    f"a folder that it names has something in it that never leaves this machine ({str(way)[-80:]})"
                )
            if not link:
                found.append(way)
        if len(found) > left:
            break
    return found


def named(
    text: str,
    folder: Path,
    repos: Collection[Path],
    home: Path,
    shut: Mapping[Path, Sequence[str]] = {},
    *,
    checkout: Path | None = None,
) -> Parcel:
    """What a task names, for a project in `folder` with these repositories. Raises `Stays` if something of it can't be taken
    along, or never leaves this machine."""
    trees = [str(one) for one in repos]
    asked: dict[Path, list[str]] = {}
    files, own = dict[str, Path](), dict[str, Path]()
    folders, paths = dict[str, None](), dict[str, str]()
    words = _words(_HOME.sub("~", text))
    if checkout and str(folder) in trees:
        # A helper's task often names a file in the top of the checkout without a directory.
        bare = re.findall(r"(?<![\w/.-])[\w-]+\.[\w.-]*\w(?![\w/-])", text)
        words.extend(bare)
    closed = {_number(one): open_ for one, open_ in shut.items()}
    # Whoever works in such a folder writes a path as it is in there.
    inner = [
        str(one / word)
        for word in words
        for one in shut
        if not word.startswith(("/", "~/")) and os.path.lexists(one / word)
    ]
    for word in (*words, *inner, *_by_name(text, folder, shut)):
        far = word.startswith(("/", "~/"))
        at = os.path.normpath(
            home / word[2:] if word.startswith("~/") else folder / word
        )
        real = os.path.realpath(at)
        # A folder in there may go if a pattern says so for every file that it has.
        if _is_shut(at, closed) and not (
            os.path.isdir(at) and _below(Path(real), MANY, home, closed)
        ):
            raise Stays(
                f"it names something that never leaves this machine ({word[-80:]})"
            )
        if at == str(folder):
            # Every machine with the project has it.
            continue
        name = _name(at, home) or _name(real, home)
        if not name:
            continue
        if far and not word.startswith("~"):
            paths[word] = name
        if hit := next((one for one in trees if _inside(at, [one])), ""):
            if at != hit:
                relative = os.path.relpath(at, hit)
                current = Path(hit)
                if checkout and checkout != folder:
                    current = checkout / current.relative_to(folder.resolve())
                # A deletion also counts, even when the path is already gone.
                asked.setdefault(current, []).append(relative)
            continue
        if "/.t3/worktrees/" in f"{at}/ {real}/":
            raise Stays(f"it names somebody's worktree ({word[-80:]})")
        if why := _private(at, home):
            raise Stays(f"it names {why} ({word[-80:]})")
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
            left = MANY - len(files) - len(own)
            for way in _below(Path(real), left, home, closed):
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
