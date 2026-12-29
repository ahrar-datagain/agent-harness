import hashlib
import os
import re
import signal
import threading
import time
from collections import Counter
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import host, own_changes, paths, screen, secret_files
from harness_core.errors import HarnessError
from harness_core.leak.repository import git, within
from harness_core.leak.scan import regular_reader

type Row = dict[str, Any]
type Shut = Mapping[tuple[int, int], Sequence[str]]
type Skipped = dict[str, str] | None

LARGEST: Final = 20 << 20
MANY: Final = 2_000
LOOK_S: Final = 3.0
_REFERENCE: Final = f"~/.local/state/{paths.APP}/reference"
_SETTINGS: Final = {
    ".config",
    ".claude",
    ".codex",
    ".gemini",
    ".t3",
    ".agents",
    ".local",
}
AREAS: Final = ("/dev/shm/", "/tmp/", "/var/tmp/")
_PATH: Final = re.compile(
    r"(?<![\w:/.@$-])(~?/[^\s`'\"<>|;,()\[\]]+|[\w.-]+/[^\s`'\"<>|;,()\[\]]+)"
)
_END: Final = ".:!?*"
_ENV: Final = re.compile(r"/\.env(\.[^/]*)?(/|$)")
_HOME: Final = re.compile(r"\$(HOME\b|\{HOME\})(?=/)")
_SHUT: Final = (".ssh", ".gnupg", ".config", ".aws", ".kube")


class Stays(Exception):
    pass


class _Over(Exception):
    pass


@dataclass
class Look:
    projects: set[str] = field(default_factory=set[str])
    end: float = field(default_factory=lambda: time.monotonic() + LOOK_S)
    left: int = MANY

    def check(self, *, file: bool = False) -> None:
        if time.monotonic() >= self.end:
            raise _Over(f"{LOOK_S:g} s file check limit")
        if file:
            if not self.left:
                raise _Over(f"{MANY:,} files in total")
            self.left -= 1

    @contextmanager
    def limited(self) -> Generator[None]:

        def expired(*_: object) -> None:
            raise _Over(f"{LOOK_S:g} s file check limit")

        self.check()
        if (
            threading.current_thread() is not threading.main_thread()
            or signal.getitimer(signal.ITIMER_REAL)[0]
        ):
            yield
        else:
            before = signal.signal(signal.SIGALRM, expired)
            try:
                signal.setitimer(
                    signal.ITIMER_REAL, max(0.000001, self.end - time.monotonic())
                )
                yield
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, before)
        self.check()


def _skip(skipped: Skipped, name: str, reason: str) -> None:
    if skipped is None:
        raise Stays(f"{screen.line(name)} ({reason})")
    skipped[name] = reason


class Rules(NamedTuple):
    take: bool = True
    last: bool = False
    shut: Mapping[Path, Sequence[str]] = {}
    reader_slots: int = 0


class File(NamedTuple):
    name: str
    data: bytes
    info: os.stat_result
    mark: str


@dataclass
class Parcel:
    files: list[File]
    own: list[File]
    folders: list[str]
    paths: dict[str, str]
    skipped: Skipped = None
    labels: dict[str, str] = field(default_factory=dict[str, str])
    settings: list[str] = field(default_factory=list[str])
    in_repo: dict[Path, set[str]] = field(default_factory=dict[Path, set[str]])

    def for_peer(self, absent: Iterable[Path]) -> Parcel:
        skipped = None if self.skipped is None else self.skipped.copy()
        for repo in absent:
            for path in self.in_repo.get(repo, ()):
                _skip(skipped, path, f"{repo.name} not there")
        return replace(self, skipped=skipped)

    def omissions(self) -> str:
        groups: dict[str, Counter[str]] = {}
        folders: set[str] = set()
        for path, why in (self.skipped or {}).items():
            root = path
            while root and root not in self.labels:
                root = root.rpartition("/")[0]
            label = self.labels.get(root, path)
            if root != path:
                folders.add(label)
            groups.setdefault(label, Counter())[why] += 1
        if not groups:
            return ""
        background = {
            "another project",
            "settings file missing there",
            "uncommitted changes",
            "ignored by Git",
            "somebody's worktree",
        }
        names = sorted(groups, key=lambda name: not groups[name].keys() - background)
        items: list[str] = []
        for name in names[:3]:
            reasons = groups[name]
            why = ", ".join(reasons)
            count = reasons.total()
            number = (
                f"{count} file{'s' if count != 1 else ''}, " if name in folders else ""
            )
            path = screen.line(name, screen.MOST)
            if len(path) > 62:
                path = path[:17] + "…" + path[-44:]
            items.append(f"{path} ({number}{screen.line(why, 42)})")
        more = f" and {len(names) - 3} more" if len(names) > 3 else ""
        return " Not taken along: " + ", ".join(items) + more


def rules(config: paths.HarnessPaths) -> Rules:
    said: object = host.settings(config).get("places", {})
    table = cast(Row, said) if isinstance(said, dict) else {"places": said}
    if odd := [*(table.keys() - {"take", "last", "shut", "reader_slots"})]:
        raise Stays(f"`[places]` of host.toml has something unknown in it ({odd[0]})")
    take, last = table.get("take", True), table.get("last", False)
    slots = table.get("reader_slots", 0)
    shut: object = table.get("shut", {})
    if type(take) is not bool or type(last) is not bool or not isinstance(shut, dict):
        raise Stays("in `[places]` of host.toml something has the wrong form")
    if type(slots) is not int or not 0 <= slots <= 3:
        raise Stays("`[places].reader_slots` must be an integer from 0 to 3")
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
    return Rules(take, last, found, slots)


def mark(at: Path) -> str:
    with at.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _name(at: str, home: Path) -> str:
    for one in {str(home), os.path.realpath(home)}:
        if at.startswith(f"{one}/"):
            return "~" + at.removeprefix(one)
    return at if at.startswith(AREAS) else ""


def _words(text: str) -> list[str]:
    found: dict[str, None] = {}
    for word in _PATH.findall(text):
        plain = re.split(r"[*{}]", word, maxsplit=1)
        said = plain[0].rpartition("/")[0] if plain[1:] else word.rstrip(_END)
        if said.strip("~/"):
            found[said.rstrip("/")] = None
    return [*found]


def _changed(
    repo: Path, prefix: str, paths: Sequence[str], skipped: Skipped, look: Look
) -> None:
    try:
        with within(look.end - time.monotonic()):
            rows = own_changes.ask(
                repo,
                "--literal-pathspecs",
                "status",
                "--porcelain",
                "--no-renames",
                "--untracked-files=all",
                "-z",
                *(["--ignored"] if skipped is None else []),
                "--",
                *paths,
            )
            if skipped is not None:
                names = b"".join(os.fsencode(path) + b"\0" for path in paths)
                ignored = git(
                    repo,
                    "--no-optional-locks",
                    "check-ignore",
                    "--stdin",
                    "-z",
                    data=names,
                    missing=True,
                )
                for one in os.fsdecode(ignored).split("\0"):
                    if one:
                        _skip(skipped, f"{prefix}/{one}", "ignored by Git")
    except OSError, HarnessError:
        for path in paths:
            _skip(skipped, f"{prefix}/{path}", "cannot check uncommitted changes")
        return
    for row in rows.split("\0"):
        if row:
            _skip(skipped, f"{prefix}/{row[3:].rstrip('/')}", "uncommitted changes")


def _is_shut(at: str, shut: Shut, *, directory: bool = False) -> bool:
    for way in {at, os.path.realpath(at)}:
        if _ENV.search(way):
            return True
        for up in (Path(way), *Path(way).parents) if shut else ():
            with suppress(OSError):
                open_ = shut.get(_number(up))
                if (
                    open_ is not None
                    and not (directory and open_)
                    and not any(
                        Path(way).relative_to(up).full_match(some) for some in open_
                    )
                ):
                    return True
    return False


def _number(at: Path) -> tuple[int, int]:
    info = at.stat()
    return info.st_dev, info.st_ino


def _private(at: str, home: Path) -> str:
    for way in (at, os.path.realpath(at)):
        if secret_files.by_path(way):
            return "a file for keys or passwords"
        if _name(way, home).removeprefix("~/").partition("/")[0] in _SHUT:
            return "settings of this machine"
    return ""


def _by_name(text: str, folder: Path, shut: Iterable[Path]) -> list[str]:
    return [
        str(one)
        for one in shut
        if one.is_relative_to(folder)
        and re.search(rf"(?<![\w/.~-]){re.escape(one.name)}/?(?![\w/-])", text)
    ]


def has_secret(data: bytes) -> bool:
    from harness_core import credential_text, leak
    from harness_core.leak.builtins import TOKEN_CLASSES

    if any(one.sure for one in credential_text.find(data.decode(errors="replace"))):
        return True
    keys = leak.Ruleset.local(classes=frozenset(TOKEN_CLASSES))
    hits = leak.scan_archive(keys, data, path="file").hits
    return any(hit.pattern_id != "scan.unsupported" for hit in hits)


def _below(
    at: Path, home: Path, shut: Shut, skipped: Skipped, look: Look
) -> list[Path]:
    found: list[Path] = []
    todo = [at]
    while todo:
        folder = todo.pop()
        with os.scandir(folder) as entries:
            for item in entries:
                look.check()
                if item.name in ("node_modules", "__pycache__"):
                    continue
                way = Path(item.path)
                directory = item.is_dir(follow_symlinks=False)
                if (
                    item.name == ".git"
                    or directory
                    and (str(way) in look.projects or (way / ".git").exists())
                ):
                    raise _Over("another project")
                if not directory:
                    look.check(file=True)
                if (
                    _is_shut(item.path, shut, directory=directory)
                    or _private(item.path, home)
                    or "/.t3/worktrees/" in item.path
                ):
                    _skip(
                        skipped,
                        _name(item.path, home) or item.path,
                        "restricted",
                    )
                elif directory:
                    todo.append(way)
                elif item.is_symlink():
                    if skipped is not None:
                        _skip(
                            skipped,
                            _name(item.path, home) or item.path,
                            "link inside a folder",
                        )
                else:
                    found.append(way)
    return found


def _read(at: Path, room: int, look: Look, skipped: Skipped, name: str) -> File | None:
    look.check()
    try:
        with open(at, "rb", opener=regular_reader) as stream:
            info = os.fstat(stream.fileno())
            if info.st_size > room:
                _skip(skipped, name, "over 20 MB")
                return None
            data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            _skip(skipped, name, "changed while reading")
        elif skipped is not None and has_secret(data):
            _skip(skipped, name, "password or key")
        else:
            return File(name, data, info, hashlib.sha256(data).hexdigest())
    except OSError, HarnessError:
        _skip(skipped, name, "cannot read or check this file")
    return None


def named(
    text: str,
    folder: Path,
    repos: Collection[Path],
    home: Path,
    shut: Mapping[Path, Sequence[str]] = {},
    *,
    checkout: Path | None = None,
    auto: bool = False,
    look: Look | None = None,
) -> Parcel:
    look = look or Look()
    trees = {repo: repo.resolve() for repo in repos}
    root = folder.resolve()
    skipped: Skipped = {} if auto else None
    parcel = Parcel([], [], [], {}, skipped)
    asked: dict[tuple[Path, str], list[str]] = {}
    sent: set[str] = set()
    room = LARGEST
    words = _words(_HOME.sub("~", text))
    if checkout and root in trees.values():
        words.extend(re.findall(r"(?<![\w/.-])[\w-]+\.[\w.-]*\w(?![\w/-])", text))
    closed = {_number(one): open_ for one, open_ in shut.items()}
    inner = [
        str(one / word)
        for word in words
        for one in shut
        if not word.startswith(("/", "~/")) and os.path.lexists(one / word)
    ]
    for word in dict.fromkeys(
        (*words, *inner, *_by_name(text, folder, (*shut, *trees)))
    ):
        far = word.startswith(("/", "~/"))
        at = Path(
            os.path.normpath(
                home / word[2:] if word.startswith("~/") else folder / word
            )
        )
        if at == folder:
            continue
        real = os.path.realpath(at)
        resolved = Path(real)
        hit = next(
            (repo for repo, base in trees.items() if resolved.is_relative_to(base)),
            None,
        )
        if hit is None:
            hit = next((repo for repo in trees if at.is_relative_to(repo)), None)
        name = _name(str(at), home) or _name(real, home)
        if not name and hit is None:
            continue
        name = name or str(at)
        parcel.labels.setdefault(name, word)
        directory = at.is_dir()
        if _is_shut(str(at), closed, directory=directory):
            _skip(skipped, name, "never leaves this machine")
            continue
        if far and not word.startswith("~"):
            parcel.paths[word] = name
        if hit is not None:
            base = trees[hit]
            relative = (
                resolved.relative_to(base)
                if resolved.is_relative_to(base)
                else at.relative_to(hit)
            )
            prefix = _name(str(base), home) or str(base)
            canonical = f"{prefix}/{relative}" if relative.parts else prefix
            parcel.labels.setdefault(canonical, word)
            parcel.in_repo.setdefault(hit, set()).add(canonical)
            if word in parcel.paths:
                parcel.paths[word] = canonical
            if relative.parts:
                current = base
                if checkout and checkout != folder and base.is_relative_to(root):
                    current = checkout / base.relative_to(root)
                asked.setdefault((current, prefix), []).append(str(relative))
            continue
        if "/.t3/worktrees/" in f"{at}/ {real}/":
            _skip(skipped, name, "somebody's worktree")
            continue
        if auto and (setting(name) or setting(_name(real, home))):
            if directory:
                _skip(skipped, name, "settings folder on this machine")
            elif (
                setting(name) and name.count("/") > 1 and not secret_files.by_path(name)
            ):
                parcel.settings.append(name)
            continue
        if why := _private(str(at), home):
            _skip(skipped, name, why)
            continue
        if not os.path.exists(real):
            above = os.path.dirname(name)
            if far and at.parent.is_dir() and above != "~":
                parcel.folders.append(above)
            continue
        if not far and not at.is_relative_to(folder):
            continue
        if directory and (real in look.projects or str(at) in look.projects):
            _skip(skipped, name, "another project")
            continue
        if directory and name.startswith("~/.") and not (auto and _reference(name)):
            if auto:
                _skip(skipped, name, "hidden folder on this machine")
            continue
        if directory and (
            at.parent == home or real == str(home) or Path(real).parent == home
        ):
            if not auto:
                raise Stays("the task names a top-level folder")
            _skip(skipped, name, "top-level folder on this machine")
            continue
        if not at.is_relative_to(folder) and any(
            (up / ".git").exists() for up in (at, *at.parents)
        ):
            if auto:
                _skip(skipped, name, "another project")
            continue
        group: Skipped = {} if auto else None
        found: list[File] = []
        size = 0
        before = look.left
        try:
            with look.limited():
                if directory:
                    children = _below(at, home, closed, group, look)
                else:
                    if name in sent:
                        continue
                    look.check(file=True)
                    children = [Path(real)]
                for child in children:
                    label = f"{name}/{child.relative_to(at)}" if directory else name
                    if label not in sent and (
                        one := _read(child, room - size, look, group, label)
                    ):
                        found.append(one)
                        size += len(one.data)
        except (_Over, OSError) as exc:
            why = str(exc) if isinstance(exc, _Over) else "cannot read folder"
            if directory and before > look.left and why != "another project":
                n = before - look.left
                why += f", {n:,} file{'s' if n != 1 else ''} checked"
            _skip(skipped, name, why)
            continue
        if skipped is not None and group:
            skipped.update(group)
        if directory and not _is_shut(str(at), closed):
            parcel.folders.append(name)
        goes = (
            parcel.own
            if name.startswith("~/.") or at.is_relative_to(folder)
            else parcel.files
        )
        goes.extend(found)
        sent.update(one.name for one in found)
        room -= size
    for (repo, prefix), names in asked.items():
        _changed(repo, prefix, names, skipped, look)
    return parcel


def _reference(name: str) -> bool:
    return name == _REFERENCE or name.startswith(_REFERENCE + "/")


def setting(name: str) -> bool:
    return (
        name.startswith("~/")
        and name[2:].partition("/")[0] in _SETTINGS
        and not _reference(name)
    )


def there(text: str, parcel: Parcel, home: str) -> str:
    turned = {
        word: home + name[1:]
        for word, name in parcel.paths.items()
        if name.startswith("~/")
        and home + name[1:] != word
        and name not in (parcel.skipped or {})
    }
    if not turned:
        return text
    some = "|".join(re.escape(word) for word in sorted(turned, key=len, reverse=True))
    return re.sub(rf"(?<![\w/.~-])({some})(?![\w/-])", lambda hit: turned[hit[1]], text)
