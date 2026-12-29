"""What goes on although nobody waits for it: what a command of an agent has left running, and what came over ssh and has lost
its caller (`forgotten`, on every Linux machine).

**After a command of an agent** only a machine whose settings name a program that stops such things looks for them:

    [listener]
    leftovers = ["/usr/bin/python3", "~/tools/clean.py", "left"]

What a command starts belongs to it as long as its shell runs. After that it is adopted by the manager of this user. So it is
enough to look at the few that were adopted, and nothing has to be put into a command before. The program is started only if there
is something, gets the list as JSON, and decides itself what has to stay. What it prints is told to the agent.

**A command over ssh** goes on when its caller is gone: without a terminal sshd doesn't end it. On 26 December 2026 two such
searches read for 19 and 10 minutes, and everybody else there waited 2.3 times as long. One is forgotten if it hangs on whoever
adopts such programs, runs in a session of ssh, and nothing of what it says can reach anybody (`_unheard`). After a minute it is
ended if it only reads and came from one of our machines, and what it was is written down. Everything else is never ended, and named
once if it goes on. What writes into a file, or to a program that is still there, isn't forgotten."""

import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

type Tags = Mapping[str, str]

LOOKS_AGAIN_S: Final = 60
_PROC: Final = Path("/proc")
_MINE: Final = "CLAUDE_CODE_SESSION_ID"
_COMMAND: Final = "CLAUDE_CODE_EXECPATH"
"""Claude gives this to a command alone."""
_ELSE: Final = "CLAUDE_PROJECT_DIR"
"""And this to hooks and to tool servers. They may leave something running."""
_AGENT: Final = "CLAUDE_PID"
_TAGS: Final = (_MINE, _COMMAND, _ELSE, _AGENT)

_others: dict[int, float] = {}
"""Programs that are no command's, and when that was seen. It can't change while they run, so for a minute they aren't read
again."""


def _managers() -> list[int]:
    """Who adopts what nobody waits for any more: the first program of the machine, and the manager of this user. The manager's
    helper for sign-ins stands there as well, and has no children."""
    me = os.getuid()
    its = f"/sys/fs/cgroup/user.slice/user-{me}.slice/user@{me}.service/init.scope/cgroup.procs"
    try:
        return [1, *map(int, Path(its).read_text().split())]
    except OSError:
        return [1]


def children(pid: int) -> Iterator[int]:
    try:
        for task in (_PROC / str(pid) / "task").iterdir():
            yield from map(int, (task / "children").read_text().split())
    except OSError:
        return


def _tags(pid: int) -> Tags:
    """Only commands with both an agent and a session can be ours. Skip decoding unrelated environments."""
    try:
        data = (_PROC / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    if b"CLAUDE_PID=" not in data or b"CLAUDE_CODE_SESSION_ID=" not in data:
        return {}
    pairs = (
        row.decode(errors="replace").partition("=")
        for row in data.split(b"\0")
        if row.startswith(b"CLAUDE_")
    )
    return {name: value for name, _, value in pairs if name in _TAGS}


def _group(pid: int) -> str:
    try:
        return (_PROC / str(pid) / "cgroup").read_text().rpartition("::")[2].strip()
    except OSError:
        return ""


def _started(pid: int) -> int:
    """When it began, in the clock of the machine. With the number this names one program for good. 0 if it is gone or only
    waits to be cleared away."""
    try:
        rest = (_PROC / str(pid) / "stat").read_text().rpartition(")")[2].split()
    except OSError:
        return 0
    return 0 if rest[0] in "ZX" else int(rest[19])


def _goes_on(pid: int, agent: int) -> bool:
    """Whether the command that it belongs to may still run, which is one in the background then. Each command has a shell that
    leads a session of its own. Whoever has left that session belongs to nobody that can be found, so any that runs counts."""
    try:
        leader = os.getsid(pid)
    except OSError:
        return True
    if leader != pid:
        return bool(_started(leader))
    return any(_session(one) == one and _is_shell(one) for one in children(agent))


def _session(pid: int) -> int:
    try:
        return os.getsid(pid)
    except OSError:
        return 0


def _is_shell(pid: int) -> bool:
    try:
        return (_PROC / str(pid) / "comm").read_text().strip() in ("bash", "zsh", "sh")
    except OSError:
        return False


def found(session: str, managers: Sequence[int] = ()) -> dict[int, int]:
    """What the ended commands of this session have left running: its number, and when it began. One that was put into a unit of
    its own is to go on, so it isn't among them."""
    now, out = time.monotonic(), dict[int, int]()
    seen = [pid for one in managers or _managers() for pid in children(one)]
    for pid in _others.keys() - set(seen):
        del _others[pid]
    for pid in seen:
        if now - _others.get(pid, -LOOKS_AGAIN_S) < LOOKS_AGAIN_S:
            continue
        tags = _tags(pid)
        if _COMMAND not in tags or _ELSE in tags:
            _others[pid] = now
            continue
        agent = int(tags.get(_AGENT, "")) if tags.get(_AGENT, "").isdigit() else 0
        if tags.get(_MINE) != session or not agent or _group(pid) != _group(agent):
            continue
        if (began := _started(pid)) and not _goes_on(pid, agent):
            out[pid] = began
    return out


def after_step(session: str, agent: str, program: Sequence[str]) -> str:
    """Have the program stop them, and say what it says."""
    if sys.platform != "linux" or not session or not (left := found(session)):
        return ""
    asks = {
        "pids": [[pid, began] for pid, began in left.items()],
        "scope": _group(next(iter(left))),
        "session": session,
        "agent": agent,
    }
    done = subprocess.run(program, input=json.dumps(asks), capture_output=True, text=True, timeout=9)  # fmt: skip
    if done.returncode:
        print(f"What stops leftovers ended with {done.returncode}.", file=sys.stderr)
        return ""
    return done.stdout.strip()


WAITS_S: Final = 60
NAMED_S: Final = 600
"""What isn't ended is named only after so long. Most of it is through by then, and each line costs somebody a turn. As long as it
is there and has no line, it is tried again after the same time."""
POLITE_S: Final = 10
KEPT: Final = 50
COMMAND: Final = 400
"""So many letters of an ended command are written down."""
STRANGE: Final = "nobody here knows the machine that it came from"
_READERS: Final = frozenset(("grep", "egrep", "fgrep", "rg", "ugrep", "ug", "find", "bfs", "du", "journalctl"))  # fmt: skip
_FILTERS: Final = frozenset(("head", "tail", "cut", "tr", "wc", "uniq", "sort", "cat"))
_SMALL: Final = frozenset(("cd", "echo", "ls", "date", "pwd", "true", ":"))
_SHELLS: Final = frozenset(("bash", "dash", "sh"))
_FOLDERS: Final = frozenset(("", "/bin", "/usr/bin", "/usr/local/bin", "~/.local/bin", f"{Path.home()}/.local/bin"))  # fmt: skip
"""Where these programs lie if somebody names the folder. In any other, one that is called `find` can be anything."""
_OPTIONS: Final = {
    **dict.fromkeys(("find", "bfs"), re.compile(r"-(exec|ok|delete|rm|fprint|fls)")),
    "rg": re.compile(r"--(pre|hostname-bin)"),
    "journalctl": re.compile(r"--(vac|rot|fl|syn|rel|sm|se|up|cursor-)"),
    **dict.fromkeys(
        ("ugrep", "ug"),
        re.compile(r"--(filter|save-config|pager|view|query|index)|-[^-]*Q"),
    ),
    "sort": re.compile(r"--(o|co)|-[^-]*o"),
    "date": re.compile(r"--s|-[Ru]*s"),
}
"""What starts a program or writes a file. A longer name that begins like one is refused as well."""
_OPEN: Final = "\0"
"""Stands in a word for what the shell only fills in later."""
_TIMEOUT: Final = re.compile(
    r"--(foreground|preserve-status|verbose|kill-after=.*|signal=.*)|-v"
)
_SORTS: Final = re.compile(r"/sort\w{6}$")
"""What `sort` lays down while it sorts more than fits into its memory. It clears that away itself, also when it is asked to end."""
_LANGUAGE: Final = re.compile(r"(LC_[A-Z]+|LANG)=[\w.-]*")
_TEXT: Final = re.compile(
    r"""(?P<space>[ \t]+)
      | (?P<joined>\\\n)
      | (?P<next>\|\||&&|[|;\n](?![|&;]))
      | (?P<away>[012&]?>{1,2}[ \t]*/dev/null(?=[\s;|&]|$) | [12]>&[12](?=[\s;|&]|$) | <[ \t]*/dev/null(?=[\s;|&]|$))
      | '(?P<single>[^']*)'
      | "(?P<double>(?:[^"$`\\]|\\[^\n]|\$HOME\b|\$(?="))*)"
      | \\(?P<sign>[^\n])
      | (?P<open>\$HOME\b|[{}*?\[])
      | (?P<plain>[^\s'"\\$`|&;<>(){}*?\[\#]+|(?<=[^\s;|&])\#)
    """,
    re.VERBOSE,
)
"""The few things of a shell that are understood here. Whatever has anything else in it isn't known to only read."""


_EXITING: Final = 4
"""`PF_EXITING` of the kernel, among the flags of a program: it is ending."""


class Program(NamedTuple):
    pid: int
    began: int
    parent: int
    session: int
    """The same for all that one command over ssh has started: sshd gives each a session of its own."""
    name: str
    """The program file itself. What it calls itself can be anything."""
    words: tuple[str, ...]


def program(pid: int) -> Program | None:
    at = _PROC / str(pid)
    try:
        if at.stat().st_uid != os.getuid():
            return None
        fields = (at / "stat").read_bytes().rpartition(b")")[2].split()
        name = Path(os.readlink(at / "exe").removesuffix(" (deleted)")).name
        words = (at / "cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
    except OSError, LookupError:
        return None
    if fields[0] in (b"Z", b"X"):
        return None
    return Program(pid, int(fields[19]), int(fields[1]), int(fields[3]), name, tuple(words))  # fmt: skip


def _key(one: Program) -> str:
    return f"{one.pid}:{one.began}"


def _unheard(path: Path) -> bool:
    """Whether nobody has this pipe open for reading, in any process, also of others. `ENXIO` says that only of a pipe with a
    name. But whoever opens this one for writing, and that always works, hears it from `poll`: an error means that there is no
    reader."""
    handle = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        ask = select.poll()
        ask.register(handle, 0)
        return any(said & select.POLLERR for _, said in ask.poll(0))
    finally:
        os.close(handle)


def forgotten() -> list[Program]:
    """What hangs on whoever adopts such programs, came over ssh, and says what nobody can receive any more. There are few that
    hang there, so this takes a millisecond."""
    out: list[Program] = []
    for pid in [pid for one in _managers() for pid in children(one)]:
        at = _PROC / str(pid)
        with suppress(OSError):
            if at.stat().st_uid != os.getuid() or not stat.S_ISFIFO(os.stat(at / "fd/1").st_mode):  # fmt: skip
                continue
            if not re.search(r"/session-[^/]+\.scope$", _group(pid)):
                continue
            if b"\0SSH_CONNECTION=" not in b"\0" + (at / "environ").read_bytes():
                continue
            if _unheard(at / "fd/1") and (one := program(pid)):
                out.append(one)
    return out


def together(session: int) -> list[Program]:
    """All that this command has started, but what has left its session. Whatever can't be looked at is in it without a name.
    Whoever could start something else comes first. What has no beginning any more only waits to be cleared away."""
    pids = [int(name) for name in os.listdir(_PROC) if name.isdigit()]
    found = [program(pid) or Program(pid, _started(pid), 0, session, "?", ()) for pid in pids if _session(pid) == session]  # fmt: skip
    return sorted((one for one in found if one.began), key=lambda one: one.name not in _SHELLS)  # fmt: skip


def heard(all_: Sequence[Program], beside: Sequence[os.stat_result] = ()) -> bool:
    """Whether one of these writes to where somebody can still find or receive it: a file, a program, a connection. Then it was
    meant to go on, and isn't forgotten. What lies ``beside`` a store and only SQLite writes doesn't count. What belongs to
    somebody else is for `_does_more` to say. A place for events of the kernel has no kind, and a file without a name is one for
    sorting, so neither counts."""
    inside, ends = set[tuple[int, int]](), list[tuple[Program, Path, os.stat_result]]()
    for one in all_:
        if one.name == "?":
            continue
        folder = _PROC / str(one.pid)
        with _while_there(one):
            for handle in os.listdir(folder / "fd"):
                with suppress(FileNotFoundError):
                    what = os.stat(folder / "fd" / handle)
                    flags = (folder / "fdinfo" / handle).read_text().split("flags:", 1)[1]  # fmt: skip
                    mode = int(flags.split()[0], 8) & os.O_ACCMODE
                    if one.name == "sort" and _SORTS.search(os.readlink(folder / "fd" / handle)):  # fmt: skip
                        continue
                    if stat.S_ISFIFO(what.st_mode) and mode != os.O_WRONLY:
                        inside.add((what.st_dev, what.st_ino))
                    if mode != os.O_RDONLY:
                        ends.append((one, folder / "fd" / handle, what))
    for one, path, what in ends:
        kind = stat.S_IFMT(what.st_mode)
        if not kind or kind == stat.S_IFREG and not what.st_nlink or any(os.path.samestat(what, each) for each in beside):  # fmt: skip
            continue
        if kind == stat.S_IFCHR and what.st_rdev == os.makedev(1, 3):
            continue
        with _while_there(one):
            if kind != stat.S_IFIFO or not ((what.st_dev, what.st_ino) in inside or _unheard(path)):  # fmt: skip
                return True
    return False


@contextmanager
def _while_there(one: Program) -> Generator[None]:
    """What goes wrong with this one counts only as long as it is there. While it ends, the kernel lets nobody look at it any more,
    and it writes nothing."""
    try:
        yield
    except FileNotFoundError:
        return
    except OSError:
        if _goes(one):
            return
        raise


def _goes(one: Program) -> bool:
    """Whether it is gone or just ending."""
    try:
        rest = (_PROC / str(one.pid) / "stat").read_text().rpartition(")")[2].split()
    except OSError:
        return True
    return int(rest[19]) != one.began or bool(int(rest[6]) & _EXITING)


def _commands(text: str) -> list[list[str]] | None:
    """The commands of a shell text and their words. None if there is more in it than words, joined by `|`, `;`, `&&`, `||` or a
    new line. To a shell a backslash at the end of a line joins it with the next one, also in the middle of a word."""
    out, word, at = [list[str]()], "", 0
    inside = False
    while at < len(text):
        if not (found := _TEXT.match(text, at)):
            return None
        at, kind = found.end(), str(found.lastgroup)
        if kind == "joined":
            continue
        if kind in ("space", "next", "away"):
            if inside:
                out[-1].append(word)
            word, inside = "", False
            if kind == "next":
                out.append([])
            continue
        said = _OPEN if kind == "open" else str(found[kind])
        word += re.sub(r'\\([$`"\\])', r"\1", said) if kind == "double" else said
        inside = True
    if inside:
        out[-1].append(word)
    return [one for one in out if one]


def _reads(words: Sequence[str]) -> bool:
    """Whether this command can do nothing but read, and say what it has read. The second file of `uniq` is where it writes to,
    and one word with a star can become two."""
    words = [*words]
    while words and _LANGUAGE.fullmatch(words[0]):
        words.pop(0)
    if not words:
        return False
    name, *rest = words
    folder, slash, name = name.rpartition("/")
    if (folder or slash) not in _FOLDERS:
        return False
    if name == "timeout":
        while rest and rest[0].startswith("-"):
            if rest[0] in ("-k", "-s"):
                rest.pop(0)
            elif not _TIMEOUT.fullmatch(rest[0]):
                return False
            rest = rest[1:]
        return len(rest) > 1 and _reads(rest[1:])
    if name not in _READERS | _FILTERS | _SMALL:
        return False
    refused = _OPTIONS.get(name)
    if refused and any(refused.match(one) or one.startswith(_OPEN) or one.startswith("-") and _OPEN in one for one in rest):  # fmt: skip
        return False
    several = "--" in rest or _OPEN in "".join(rest) or sum(one == "-" or not one.startswith("-") for one in rest) > 1  # fmt: skip
    return name != "uniq" or not several


def _text(one: Program) -> str:
    """What a shell was given to do. Empty if it reads that from somewhere else, and for every other program."""
    given = one.name in _SHELLS and len(one.words) == 3 and one.words[1] in ("-c", "-lc")  # fmt: skip
    return one.words[2] if given else ""


def _does_more(all_: Sequence[Program]) -> str:
    """What of these does more than read, or could do more later. Empty if nothing does."""
    for one in all_:
        if one.name in _SHELLS:
            commands = _commands(_text(one))
            if not commands or not all(map(_reads, commands)):
                return "its shell may still do something else than read"
        elif one.name == "timeout" or one.name in _READERS | _FILTERS:
            if not _reads(one.words):
                return f"`{one.name}` may do more than read here"
        elif one.name == "?":
            return "it has started something that belongs to somebody else"
        else:
            return f"`{one.name}` isn't known to only read"
    return "" if any(one.name in _READERS for one in all_) else "nothing in it searches"


_first: dict[str, float] = {}
"""Since when each of them is known to be forgotten, by a clock that is never set."""
_asked: dict[str, int] = {}
"""After how long each of them was handed on last. The one without a name says that this listener has begun."""


def _note(state: Path) -> Path:
    return state / "forgotten.json"


def _named(state: Path) -> list[str]:
    from harness_core import files

    kept = files.read_state(_note(state), default={"named": []})
    return cast(dict[str, list[str]], kept)["named"]


def _writes(one: Program) -> bool:
    """Whether somebody hears it after all, or it writes a file. That can be over in a minute, so it is looked at again then."""
    with suppress(OSError):
        return heard(together(one.session))
    return False


def look(state: Path) -> None:
    """Once a minute, for the listener. An end can take twenty seconds, so that has a process of its own. What the listener
    before this one has named only the note knows."""
    if sys.platform != "linux":
        return
    from harness_core import migration_view

    now, here = time.monotonic(), {_key(one): one for one in forgotten()}
    for key in _first.keys() - here.keys():
        del _first[key]
    if not _asked:
        _asked.update({"": 0, **dict.fromkeys(_named(state), NAMED_S)})
    waited = {key: now - _first.setdefault(key, now) for key in here}
    due = {key: int(s // NAMED_S) * NAMED_S or WAITS_S for key, s in waited.items() if s >= WAITS_S}  # fmt: skip
    if new := [key for key, after in due.items() if _asked.get(key) != after]:
        named = _named(state)
        new = [key for key in new if key not in named and not _writes(here[key])]
    over = [key for key, after in _asked.items() if after >= NAMED_S and key not in here]  # fmt: skip
    if new or over:
        ask = json.dumps({"due": new, "named": [key for key in new if due[key] >= NAMED_S]})  # fmt: skip
        migration_view.away("from harness_core.leftovers import ends; ends(*sys.argv[2:])", ask)  # fmt: skip
    for key in _asked.keys() - {"", *here}:
        del _asked[key]
    _asked.update({key: due[key] for key in new})


def ends(ask: str) -> None:
    """End those of them that only read, and name the others once. An end takes twenty seconds at most, and there can be
    several, so it waits long for its lock. Its programs are asked for before it is ended, and whatever is said waits until all
    of them are."""
    from harness_core import files, neighbours, paths
    from harness_core.errors import HarnessError

    config, asked = paths.resolve(), cast(dict[str, list[str]], json.loads(ask))
    config.ensure_state_dir(config.state)
    note = _note(config.state)
    with suppress(HarnessError), files.exclusive_lock(note.with_suffix(".lock"), timeout_s=300):  # fmt: skip
        kept = cast(dict[str, Any], files.read_state(note, default={"named": [], "ended": []}))  # fmt: skip
        before = json.dumps(kept)
        kept["named"] = [key for key in kept["named"] if not _over(config.state, key)]
        went: list[tuple[Program, str, str, str]] = []
        for key in asked["due"]:
            if not (one := _still(key)) or key in kept["named"]:
                continue
            programs, came = _programs(one)
            why = _end(one, neighbours.name_of(config.state, came) != came)
            if why is not None and (not why or key in asked["named"]):
                went.append((one, programs, came, why))
        for one, programs, came, why in went:
            what = _what(config.state, one, programs, came)
            if not why:
                _add(kept, what, one)
            elif _names(config.state, one, what, why):
                kept["named"].append(_key(one))
        if json.dumps(kept) != before:
            files.atomic_write(note, json.dumps(kept).encode())


def _add(kept: dict[str, Any], what: str, one: Program) -> None:
    from harness_core import screen

    command = screen.line(_text(one) or " ".join(one.words), COMMAND)
    kept["ended"] = [*kept["ended"], {"what": what, "command": command, "at": time.time()}][-KEPT:]  # fmt: skip


def ended(state: Path, what: str, one: Program) -> None:
    """Write down what another part has ended for the same reason, with the command. Nobody gets a line for it."""
    from harness_core import files

    note = _note(state)
    with files.exclusive_lock(note.with_suffix(".lock"), timeout_s=300):
        kept = cast(dict[str, Any], files.read_state(note, default={"named": [], "ended": []}))  # fmt: skip
        _add(kept, what, one)
        files.atomic_write(note, json.dumps(kept).encode())


def _still(key: str) -> Program | None:
    return next((one for one in forgotten() if _key(one) == key), None)


def _over(state: Path, key: str) -> bool:
    """Whether one that was named is gone. Then its line goes as well."""
    from harness_core import who_hears

    pid, _, began = key.partition(":")
    if _started(int(pid)) == int(began):
        return False
    who_hears.matter(state, f"forgotten.{key}", "", "")
    return True


def _programs(one: Program) -> tuple[str, str]:
    """Its programs, and the address that it came from. Never what they were started with, because a password can stand anywhere
    in that."""
    names = dict.fromkeys(each.name for each in together(one.session))
    what = ", ".join([name for name in names if name not in (*_SHELLS, "?")][:4]) or one.name  # fmt: skip
    try:
        around = (
            (_PROC / str(one.pid) / "environ").read_bytes().decode(errors="replace")
        )
    except OSError:
        around = ""
    came = re.search(r"(?:^|\0)SSH_CONNECTION=(\S+)", around)
    return what, came[1] if came else ""


def _what(state: Path, one: Program, programs: str, came: str) -> str:
    from harness_core import desk, neighbours, write_log

    where = f", from {neighbours.name_of(state, came)}" if came else ""
    return f"`{programs}` (process {one.pid}{where}, since {desk.clock(write_log.began(one.began))})"  # fmt: skip


def _names(state: Path, one: Program, what: str, why: str) -> bool:
    from harness_core import desk, neighbours, who_hears

    at = neighbours.name_here(state) or os.uname().nodename
    folder = None
    with suppress(OSError):
        folder = Path(os.readlink(_PROC / str(one.pid) / "cwd"))
    text = f"On {at} {what} goes on, though the ssh that waited for it is gone. Not ended: {why}. What it is: `ps -ww -o args= -p {one.pid}`. If nobody needs it: `kill {one.pid}`."  # fmt: skip
    return who_hears.matter(state, f"forgotten.{_key(one)}", "OUR MACHINES", text[: desk.LETTERS], about="machines", folder=folder)  # fmt: skip


def _end(one: Program, ours: bool) -> str | None:
    """End it with all that it has started, politely, and after ten seconds for good. Empty if it is gone, otherwise why not, and
    None if somebody hears it after all. A number can belong to somebody else a moment later, and a handle can't. So all of it
    is looked at once more behind the handles."""
    handles: dict[str, int] = {}
    try:
        for each in together(one.session):
            with suppress(ProcessLookupError):
                handles[_key(each)] = os.pidfd_open(each.pid)
        all_ = together(one.session)
        if not _still(_key(one)) or not all_ or {_key(each) for each in all_} - handles.keys():  # fmt: skip
            return "it was no longer the same when it was looked at again"
        if heard(all_):
            return None
        if why := _does_more(all_) or ("" if ours else STRANGE):
            return why
        for how in (signal.SIGTERM, signal.SIGKILL):
            for each in all_:
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(handles[_key(each)], how)
            until = time.monotonic() + POLITE_S
            left = {handles[_key(each)] for each in all_}
            while left and (rest := until - time.monotonic()) > 0:
                left -= {*select.select([*left], [], [], rest)[0]}
            if not left:
                return ""
        return "it did not go"
    except (OSError, ValueError) as exc:
        return f"that failed ({type(exc).__name__})"
    finally:
        for handle in handles.values():
            os.close(handle)
