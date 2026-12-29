"""Where the harness keeps its files on Linux and macOS: the one definition of every directory and named path.

Both OSes use the XDG layout, as uv does on macOS, honouring the ``XDG_*`` variables:

=========  ==========================  ================================================
base       variable                    default
=========  ==========================  ================================================
config     ``XDG_CONFIG_HOME``         ``$HOME/.config``
state      ``XDG_STATE_HOME``          ``$HOME/.local/state`` (or the user's ``state_dir``)
data       ``XDG_DATA_HOME``           ``$HOME/.local/share``
cache      ``XDG_CACHE_HOME``          ``$HOME/.cache``
runtime    ``XDG_RUNTIME_DIR``         none on Linux; ``$TMPDIR`` on macOS
=========  ==========================  ================================================

The harness's own directory is ``<base>/agent-harness``. An empty variable means the default. A relative one is
refused loudly (``paths_env_relative``): an input that is accepted but ignored is worse than one that is rejected.

Home and state roots are resolved at configuration time. Only the ``ensure_*`` helpers
create directories 0700 through `harness_core.files.ensure_private_dir`.
"""

import os
import pwd
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from harness_core.errors import HarnessError, Root, Roots
from harness_core.files import ensure_private_dir

__all__ = [
    "APP",
    "HarnessPaths",
    "Platform",
    "current_platform",
    "look_as_an_agent",
    "resolve",
    "safe_name",
    "search_path",
    "t3_home",
]

APP: Final = "agent-harness"
# The state folder for receipts of placements made from an installed release.
SKILL_RELEASE_RECORDS: Final = "skills-release"

type Platform = Literal["linux", "darwin"]

_SAFE_NAME_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def current_platform(platform: str | None = None) -> Platform:
    """``linux`` or ``darwin``. Any other platform is ``paths_platform_unsupported``: the profiles are Linux and
    macOS only."""
    value = sys.platform if platform is None else platform
    if value.startswith("linux"):
        return "linux"
    if value == "darwin":
        return "darwin"
    raise HarnessError("paths_platform_unsupported")


def safe_name(value: str, *, what: str) -> str:
    """A name that is safe as one path component (a session, project or user id): ``[A-Za-z0-9][A-Za-z0-9._-]{0,127}``.
    No ``/``, no ``..``, never empty. Anything else is ``paths_name_invalid``."""
    if type(value) is not str or _SAFE_NAME_RE.fullmatch(value) is None:
        raise HarnessError("paths_name_invalid", detail={"what": what})
    return value


def _home(env: Mapping[str, str]) -> Path:
    home = env.get("HOME", "")
    if home:
        if not os.path.isabs(home):
            raise HarnessError("paths_home_unset", detail={"reason": "relative"})
        return Path(os.path.normpath(home))
    try:
        entry = pwd.getpwuid(os.geteuid()).pw_dir
    except KeyError:
        raise HarnessError("paths_home_unset") from None
    if not entry or not os.path.isabs(entry):
        raise HarnessError("paths_home_unset")
    return Path(os.path.normpath(entry))


def t3_home(env: Mapping[str, str] | None = None, *, home: Path | None = None) -> Path:
    """Resolve the same T3 directory for explicit hook environments and CLI defaults."""
    from harness_core import move_there

    source = os.environ if env is None else env
    mine = home if home is not None else _home(source)
    try:
        return move_there.t3_home(source.get("T3CODE_HOME", ""), mine)
    except move_there.No:
        raise HarnessError("trial_reaches_real_t3", detail={"unset": "T3CODE_HOME"}) from None  # fmt: skip


def search_path(home: Path) -> str:
    """Where the shell of every agent looks for a program, whichever provider it is from. A login shell finds more."""
    return f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def look_as_an_agent() -> None:
    """A plain ssh, a timer and a service have a shorter path than an agent. What theirs lacks goes behind it, for each program
    that this process starts by its bare name and for what that one starts in turn. Only the command itself does this."""
    had = os.environ.get("PATH", "")
    more = [one for one in search_path(_home(os.environ)).split(":") if one not in had.split(os.pathsep) and os.path.isdir(one)]  # fmt: skip
    if more:
        os.environ["PATH"] = os.pathsep.join([*filter(None, [had]), *more])


def _xdg(env: Mapping[str, str], var: str, default: Path | None) -> Path | None:
    value = env.get(var, "")
    if not value:
        return default
    if not os.path.isabs(value):
        raise HarnessError("paths_env_relative", detail={"var": var})
    return Path(os.path.normpath(value))


def _required(path: Path | None) -> Path:
    assert path is not None  # the callers pass a default
    return path


def _state_override(value: str, home: Path) -> Path:
    if value == "~":
        return home
    if value.startswith("~/"):
        return Path(os.path.normpath(home / value[2:]))
    if os.path.isabs(value):
        return Path(os.path.normpath(value))
    raise HarnessError("paths_state_dir_relative")


@dataclass(frozen=True)
class HarnessPaths:
    """The harness's directories for one user on one machine, and every named path in them."""

    platform: Platform
    home: Path
    config: Path
    state: Path
    data: Path
    cache: Path
    runtime: Path | None

    # --- config (never committed) -----------------------------------------------------------------------------------
    @property
    def host_toml(self) -> Path:
        return self.config / "host.toml"

    @property
    def sign_in_toml(self) -> Path:
        """The screen on which a person can see a sign-in, and from where."""
        return self.config / "sign-in.toml"

    @property
    def history_toml(self) -> Path:
        """Where the daily text of what was said is kept, and the time zone that ends a day."""
        return self.config / "history.toml"

    @property
    def disk_toml(self) -> Path:
        """Whose which folder of this machine is."""
        return self.config / "disk.toml"

    @property
    def vault_toml(self) -> Path:
        """Who may use the vault on this machine, and what goes in by itself."""
        return self.config / "vault.toml"

    @property
    def leak_denylist(self) -> Path:
        return self.config / "leak-denylist.txt"

    @property
    def keys_dir(self) -> Path:
        return self.config / "keys"

    # --- state ----------------------------------------------------------------------------------------------------

    @property
    def memory_dir(self) -> Path:
        """Notes the harness owns: the machine-wide ones, and an old archive."""
        return self.state / "memory"

    @property
    def skills_dir(self) -> Path:
        return self.state / "skills"

    @property
    def skill_release_records_dir(self) -> Path:
        """Receipts of placements made from an installed release. Apart from `skills_dir`, whose receipts an
        older build in checkout mode acts on."""
        return self.state / SKILL_RELEASE_RECORDS

    @property
    def leak_seen_db(self) -> Path:
        return self.state / "leak" / "seen.sqlite"

    @property
    def salt_file(self) -> Path:
        """32 random bytes (0600) that key the `<path:xxxxxxxx>` tokens of value-free errors."""
        return self.state / "salt"

    # --- data -----------------------------------------------------------------------------------------------------
    @property
    def skill_releases_dir(self) -> Path:
        """Skill bundles, one folder per manifest digest. Beside the runtime, because a bundle must outlive a
        prefix that is backed up and restored whole."""
        return self.data / "skill-releases"

    @property
    def skill_revisions_dir(self) -> Path:
        """One record per released revision, naming the digest of the bundle it shipped."""
        return self.data / "skill-revisions"

    # --- creating -------------------------------------------------------------------------------------------------
    def ensure_state_dir(self, path: Path) -> Path:
        """Create a directory at or under the state directory 0700 (`harness_core.files.ensure_private_dir`)."""
        return ensure_private_dir(path, base=self.state)

    def ensure_config_dir(self, path: Path) -> Path:
        return ensure_private_dir(path, base=self.config)

    # --- value-free output ----------------------------------------------------------------------------------------
    def roots(
        self, projects: Mapping[str, str | os.PathLike[str]] | None = None
    ) -> Roots:
        """Roots for `harness_core.errors.relativise`: each project as ``<id>:``, then ``$STATE``, ``$CONFIG``,
        ``$DATA``, ``$CACHE``, ``$RUNTIME`` and ``$HOME``, each also by its real path when that differs."""
        named: list[tuple[str, str | os.PathLike[str]]] = [
            (safe_name(key, what="project"), value)
            for key, value in (projects or {}).items()
        ]
        named += [
            ("$STATE", self.state),
            ("$CONFIG", self.config),
            ("$DATA", self.data),
            ("$CACHE", self.cache),
        ]
        if self.runtime is not None:
            named.append(("$RUNTIME", self.runtime))
        named.append(("$HOME", self.home))
        roots: list[Root] = []
        for token, value in named:
            path = os.path.normpath(os.path.abspath(value))
            roots.append(Root(token, path))
            real = os.path.realpath(path)
            if real != path:
                roots.append(Root(token, real))
        return tuple(roots)


def resolve(
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    state_dir: str | None = None,
) -> HarnessPaths:
    """The harness's directories from the environment. ``state_dir`` is the user's ``[paths] state_dir`` (it replaces
    the whole harness state directory; ``~/`` is the home)."""
    environ: Mapping[str, str] = os.environ if env is None else env
    kind = current_platform(platform)
    home = _home(environ).resolve()
    # The user selects this base. Keep the application tree beneath it
    # unresolved so private file checks can still reject links inside it.
    config = (
        _required(_xdg(environ, "XDG_CONFIG_HOME", home / ".config")).resolve() / APP
    )
    if state_dir is not None:
        state = _state_override(state_dir, home)
    else:
        state = (
            _required(_xdg(environ, "XDG_STATE_HOME", home / ".local" / "state")) / APP
        )
    data = _required(_xdg(environ, "XDG_DATA_HOME", home / ".local" / "share")) / APP
    cache = _required(_xdg(environ, "XDG_CACHE_HOME", home / ".cache")) / APP
    runtime_base = _xdg(environ, "XDG_RUNTIME_DIR", None)
    if runtime_base is None and kind == "darwin":
        runtime_base = _xdg(environ, "TMPDIR", None)
    runtime = runtime_base / APP if runtime_base is not None else None
    return HarnessPaths(kind, home, config, state.resolve(), data, cache, runtime)
