"""Ask a model one closed question and get JSON back: no tools, no rules, no hooks, no saved session, and nothing goes on after it.

The provider's own program is asked, with the sign-in of this user. It gets nothing of whoever asks: with their environment it
would count as part of their session. Its answer is only handed on as JSON, so no text of a model ever stands in a reason."""

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import everywhere, paths, processes

_USUAL: Final = tomllib.loads(Path(__file__).with_suffix(".toml").read_text())
MODEL: Final[str] = _USUAL["model"]
EFFORT: Final[str] = _USUAL["effort"]
"""What is asked if nobody names another one. The file says why this one. It is read once, because a new release writes over it while
the listener still runs."""
LIMIT_S: Final = 20.0

NO_PROGRAM, LATE, NO_ROOM, SIGNED_OUT = "no program", "no answer in time", "no room", "signed out"  # fmt: skip
NO_NETWORK, BROKEN, FAILED = "no network", "a broken answer", "it failed"

_WHY: Final = (
    (NO_ROOM, re.compile(r"limit|overloaded|capacity|\b(?:429|529)\b", re.I)),
    (
        SIGNED_OUT,
        re.compile(
            r"log ?in|sign(?:ed)? ?(?:in|out)|oauth|api key|\b(?:401|403)\b", re.I
        ),
    ),  # fmt: skip
    (
        NO_NETWORK,
        re.compile(
            r"connect|network|resolve|ENOTFOUND|ECONN|ETIMEDOUT|fetch failed|socket",
            re.I,
        ),
    ),  # fmt: skip
)
_ONLY_THEIRS: Final = re.compile(r"CLAUDE(?!_CONFIG_DIR$|_CODE_OAUTH_TOKEN$)|T3|MCP_")
"""What an agent's own environment says of its session."""
_ENDS_ITSELF: Final = "import os,signal,sys; signal.alarm(int(sys.argv[1])); os.execv(sys.argv[2],sys.argv[2:])"
"""If whoever asks is ended, nobody is left to end the program. An alarm outlives the change into another program."""


class Reply(NamedTuple):
    answer: dict[str, Any] | None
    why: str
    """Why there is no answer, in words of ours. Empty if there is one."""
    tokens_in: int
    """With what came from the provider's store."""
    tokens_out: int
    seconds: float


def ask(system: str, text: str, *, model: str = MODEL, effort: str = EFFORT, limit_s: float = LIMIT_S) -> Reply:  # fmt: skip
    """One answer, or why there is none. It never raises for what the other side does. Several threads may ask at once.

    What somebody has said belongs into `text`: everybody on this machine can see `system` in the list of processes. It runs in
    an empty folder, so no project says anything to it."""
    config, began = paths.resolve(), time.monotonic()

    def none(why: str, tokens: tuple[int, int] = (0, 0)) -> Reply:
        return Reply(None, why, *tokens, round(time.monotonic() - began, 1))

    if not (program := shutil.which("claude", path=everywhere.search_path(config))):
        return none(NO_PROGRAM)
    folder = config.state / "ask"
    config.ensure_state_dir(folder)
    argv = [
        *(sys.executable, "-I", "-S", "-c", _ENDS_ITSELF, str(math.ceil(limit_s) + 2)),
        *(program, "-p", "--model", model, "--effort", effort, "--tools", ""),
        *("--setting-sources", "", "--strict-mcp-config", "--no-chrome"),
        *("--disable-slash-commands", "--no-session-persistence"),
        *("--system-prompt", system, "--output-format", "json"),
    ]
    env = {k: v for k, v in os.environ.items() if not _ONLY_THEIRS.match(k)}
    env |= {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}
    try:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=folder,
            env=env,
            start_new_session=True,
        )
    except OSError:
        return none(FAILED)
    with child:
        try:
            out, _ = child.communicate(text.encode(errors="replace"), timeout=limit_s)
        except subprocess.TimeoutExpired:
            return none(LATE)
        finally:
            processes.finish_group(child)
            if child.returncode < 0:
                _forget(child.pid, env)
    said = _result(out)
    tokens = _tokens(said)
    body = said.get("result")
    if said.get("is_error") or not isinstance(body, str):
        about = f"{said.get('api_error_status') or ''} {body or ''}"
        return none(next((why for why, looks in _WHY if looks.search(about)), FAILED), tokens)  # fmt: skip
    if (answer := _object(body)) is None:
        return none(BROKEN, tokens)
    return Reply(answer, "", *tokens, round(time.monotonic() - began, 1))


def _result(out: bytes) -> dict[str, Any]:
    """The last thing that the program says. With some settings it says all that came before as well."""
    with suppress(ValueError):
        said: object = json.loads(out)
        rows = cast(list[object], said) if isinstance(said, list) else [said]
        for row in reversed(rows):
            if isinstance(row, dict) and "result" in row:
                return cast(dict[str, Any], row)
    return {}


def _tokens(said: dict[str, Any]) -> tuple[int, int]:
    used = cast(dict[str, Any], said.get("usage") or {})
    read = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    return sum(int(used.get(one) or 0) for one in read), int(used.get("output_tokens") or 0)  # fmt: skip


def _object(body: str) -> dict[str, Any] | None:
    """The first object in it, and only that: inside a broken one a whole one can stand that means something else."""
    with suppress(ValueError):
        said: object = json.JSONDecoder(strict=False).raw_decode(body, body.index("{"))[0]  # fmt: skip
        return cast(dict[str, Any], said) if isinstance(said, dict) else None
    return None


def _forget(pid: int, env: dict[str, str]) -> None:
    """One that was ended can't take itself off the provider's list of open sessions."""
    home = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    for file in (home / "sessions").glob(f"{pid}.*"):
        file.unlink(missing_ok=True)
