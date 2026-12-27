"""Goes the ways of one version once, on one copy of the program. A process of its own, so that whoever holds the place ends all of it.

It gets a file that says what to do, and leaves `done.json` beside it. It uses nothing but Python itself."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

MARK: Final = "HARNESS_WAYS_RUN"
_END_S: Final = 10
_LOOK_S: Final = 0.1
_CHILDREN: Final[list[subprocess.Popen[bytes]]] = []
_OVER: Final = threading.Event()


def _free_port() -> int:
    with socket.socket() as line:
        line.bind(("127.0.0.1", 0))
        return int(line.getsockname()[1])


def _answers(port: int) -> bool:
    with socket.socket() as line:
        line.settimeout(1)
        return line.connect_ex(("127.0.0.1", port)) == 0


def _end(child: subprocess.Popen[bytes], kind: int = signal.SIGTERM) -> None:
    """First a word, so that a program can put away what it has started elsewhere. Then the end of its whole group."""
    if child.poll() is None:
        with suppress(OSError):
            os.killpg(child.pid, kind)
        with suppress(subprocess.TimeoutExpired):
            child.wait(_END_S)
    with suppress(OSError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()


def _interrupted(_number: int, _frame: object) -> None:
    """Whoever holds the place wants all of it to end. What runs here has groups of its own, so it hears it only from here.

    Not at SIGTERM: a service manager says that to every process itself, and a second word would hit what the first one has started."""
    _OVER.set()
    for child in _CHILDREN:
        with suppress(OSError):
            os.killpg(child.pid, signal.SIGTERM)
    until = time.monotonic() + _END_S
    while any(one.poll() is None for one in _CHILDREN) and time.monotonic() < until:
        time.sleep(_LOOK_S)
    for child in _CHILDREN:
        with suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)
    raise SystemExit(128 + signal.SIGINT)


def _begin(command: str, source: str, env: dict[str, str], log: Path) -> subprocess.Popen[bytes]:  # fmt: skip
    if _OVER.is_set():
        raise RuntimeError("interrupted")
    with log.open("ab") as out:
        child = subprocess.Popen(
            ["/bin/sh", "-c", command],
            cwd=source,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
        )
    _CHILDREN.append(child)
    return child


def _start(job: dict[str, Any], env: dict[str, str], port: int) -> tuple[subprocess.Popen[bytes], str]:  # fmt: skip
    began, ended = time.monotonic(), 0.0
    child = _begin(job["start"], job["source"], env, Path(job["folder"], "log", "start"))  # fmt: skip
    while not _answers(port):
        now = time.monotonic()
        if child.poll():
            return child, f"the copy didn't start (it ended with {child.returncode})"
        if child.returncode == 0:
            # What it has left running gets a moment to answer.
            ended = ended or now
            if now - ended > _END_S:
                return child, f"nothing answered on $PORT within {_END_S} s after `start` had ended with 0. It has to stay in the foreground"  # fmt: skip
        if now - began > job["limit"]:
            return child, f"the copy didn't answer on $PORT within {job['limit']:g} s"
        time.sleep(_LOOK_S)
    return child, ""


def _go(job: dict[str, Any], name: str, command: str, env: dict[str, str]) -> dict[str, Any]:  # fmt: skip
    folder = Path(job["folder"])
    out = folder / "out" / name
    out.mkdir(parents=True)
    began, late = time.monotonic(), False
    child = _begin(command, job["source"], env | {"OUT": str(out)}, folder / "log" / name)  # fmt: skip
    try:
        child.wait(job["limit"])
    except subprocess.TimeoutExpired:
        late = True
    seconds = round(time.monotonic() - began, 2)
    _end(child)
    return {
        "code": None if late else child.returncode,
        "late": late,
        "seconds": seconds,
    }


def _own(folder: Path, env: dict[str, str]) -> dict[str, str]:
    """Empty folders of its own, so that no run finds what another one has left."""
    places = {name: folder / name.lower() for name in ("HOME", "DATA", "TMPDIR")}
    for place in places.values():
        place.mkdir(parents=True)
    return env | {name: str(place) for name, place in places.items()}


def _rest(folder: str) -> None:
    """What has left its group is still known by its environment."""
    mark = f"{MARK}={folder}\0".encode()
    for one in Path("/proc").glob("[0-9]*"):
        with suppress(OSError):
            if int(one.name) != os.getpid() and mark in (one / "environ").read_bytes():
                os.kill(int(one.name), signal.SIGKILL)


def main(file: str) -> int:
    job: dict[str, Any] = json.loads(Path(file).read_text())
    signal.signal(signal.SIGINT, _interrupted)
    folder = Path(job["folder"])
    (folder / "log").mkdir()
    env = dict(os.environ) | {MARK: job["folder"]}
    done: dict[str, Any] = {"why": "", "ways": {}}
    ways: list[list[str]] = job["ways"]
    try:
        if job["start"]:
            port = _free_port()
            env = _own(folder, env) | {
                "PORT": str(port),
                "AT": f"http://127.0.0.1:{port}",
            }
            done["port"] = port
            copy, done["why"] = _start(job, env, port)
            try:
                if not done["why"]:
                    for name, command in ways:
                        done["ways"][name] = _go(job, name, command, env)
            finally:
                _end(copy)
        else:
            with ThreadPoolExecutor(job["beside"]) as those:
                runs = {
                    name: those.submit(
                        _go, job, name, command, _own(folder / "own" / name, env)
                    )  # fmt: skip
                    for name, command in ways
                }
                done["ways"] = {name: run.result() for name, run in runs.items()}
    finally:
        _rest(job["folder"])
    half = folder / "done.half"
    half.write_text(json.dumps(done))
    half.rename(folder / "done.json")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
