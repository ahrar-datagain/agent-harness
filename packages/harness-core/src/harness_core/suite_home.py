"""Shared private environment for the suite launcher and opted-in mapped runs."""

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

_PARENT = "_AGENT_TEST_PARENT"
_INPUTS = "_AGENT_TEST_INPUTS"


@dataclass(frozen=True)
class Inputs:
    wheel_cache: Path | None = None
    browser_module: Path | None = None
    chrome_bin: Path | None = None

    def checked(self) -> Inputs:
        def external(path: Path | None) -> Path | None:
            if path is None:
                return None
            if not path.is_absolute() or path.is_relative_to(Path.home()):
                raise OSError(
                    "Suite inputs must be absolute paths outside the caller's home"
                )
            resolved = path.resolve(strict=True)
            if resolved.is_relative_to(Path.home().resolve()):
                raise OSError("Suite inputs cannot link into the caller's home")
            return resolved

        cache, module, chrome = map(
            external, (self.wheel_cache, self.browser_module, self.chrome_bin)
        )
        if cache and not (cache / "CACHEDIR.TAG").is_file():
            raise OSError("--wheel-cache needs a uv cache prepared by a frozen sync")
        if bool(module) != bool(chrome):
            raise OSError("Supply --browser-module and --chrome-bin together")
        if module and not (module / "package.json").is_file():
            raise OSError("--browser-module needs a prepared Playwright module")
        if chrome and (not chrome.is_file() or not os.access(chrome, os.X_OK)):
            raise OSError("--chrome-bin needs an executable browser")
        return Inputs(cache, module, chrome)


def copy_wheel_cache(seed: Path, destination: Path) -> None:
    """Keep uv's archive links within the case copy, including absolute internal links."""
    shutil.copytree(seed, destination, symlinks=True)
    links: list[Path] = []
    folders = [destination]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry))
                elif entry.is_symlink():
                    link = Path(entry)
                    target = link.readlink()
                    if target.is_absolute():
                        if not target.is_relative_to(seed):
                            raise OSError("Wheel cache link leaves the prepared cache")
                        link.unlink()
                        link.symlink_to(destination / target.relative_to(seed))
                    links.append(link)
    for link in links:
        if not link.resolve().is_relative_to(destination):
            raise OSError("Wheel cache link leaves the private copy")


def filesystem_type(path: Path) -> str:
    """The filesystem type under ``path``: ``stat -f -c %T`` on Linux, the mount table on macOS."""
    if sys.platform.startswith("linux"):
        result = subprocess.run(
            ["/usr/bin/stat", "-f", "-c", "%T", str(path)],
            env={"LANG": "C"},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return result.stdout.strip()
    result = subprocess.run(
        ["/sbin/mount"],
        env={"LANG": "C"},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    best, kind = "", "unknown"
    real = os.path.realpath(path)
    for line in result.stdout.splitlines():
        # "<device> on <mount point> (<type>, <options>)"
        if " on " not in line or " (" not in line:
            continue
        point = line.split(" on ", 1)[1].rsplit(" (", 1)[0]
        if (real == point or real.startswith(point.rstrip("/") + "/")) and len(
            point
        ) > len(best):
            best, kind = point, line.rsplit(" (", 1)[1].split(",", 1)[0].rstrip(")")
    return kind


def _disk(parent: Path | None) -> Path:
    # Never use the caller's TMPDIR. Short paths also leave room for Unix sockets.
    for folder in (parent,) if parent else (Path("/tmp"), Path("/var/tmp")):
        path = folder.resolve()
        if (
            path.is_dir()
            and os.access(path, os.W_OK | os.X_OK)
            and filesystem_type(path) not in {"tmpfs", "ramfs", "unknown", ""}
        ):
            return path
    raise OSError(
        "Tests require a writable disk-backed directory. Supply --temp-root DIR."
    )


def directories(root: Path) -> dict[str, str]:
    home, temp = root / "home", root / "tmp"
    home.mkdir(mode=0o700)
    temp.mkdir(mode=0o700)
    return dict(HOME=str(home), TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp))


def _path(root: Path) -> str:
    # Include individual tools, never the developer's entire search path.
    tools = root / "bin"
    tools.mkdir(mode=0o700)
    for name in ("git", "uv", "node", "npm", "ffmpeg", "ffprobe", "timeout"):
        binary = shutil.which(name)
        if binary and os.path.isabs(binary):
            (tools / name).symlink_to(binary)
    return os.pathsep.join((str(Path(sys.executable).parent), str(tools), os.defpath))


@contextlib.contextmanager
def environment(
    *,
    parent: Path | None = None,
    inputs: Inputs = Inputs(),
    progress: int | None = None,
) -> Generator[dict[str, str]]:
    """Construct from scratch. XDG and tool defaults must follow HOME, even if replaced."""
    with tempfile.TemporaryDirectory(prefix="ah-", dir=_disk(parent)) as folder:
        root = Path(folder)
        env = directories(root)
        env.update(
            PATH=_path(root),
            LANG="C.UTF-8",
            PYTHONNOUSERSITE="1",
            PYTHONDONTWRITEBYTECODE="1",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            PYTEST_ADDOPTS=shlex.join(
                ["-o", f"cache_dir={root}/cache", f"--basetemp={root}/cases"]
            ),
        )
        env[_PARENT] = str(os.getpid())
        if inputs != Inputs():
            checked = inputs.checked()
            env[_INPUTS] = json.dumps(
                [
                    str(p) if p else None
                    for p in (
                        checked.wheel_cache,
                        checked.browser_module,
                        checked.chrome_bin,
                    )
                ]
            )
        if expected := os.environ.get("EXPECTED_NODE_BIN"):
            selected = shutil.which("node", path=env["PATH"])
            if not selected or not os.path.samefile(selected, expected):
                raise OSError("The private PATH did not select EXPECTED_NODE_BIN")
            env["EXPECTED_NODE_BIN"] = selected
        if "CI" in os.environ:
            env["CI"] = os.environ["CI"]
        if progress is not None:
            env["HARNESS_PROGRESS_FD"] = str(progress)
            env["PYTHONPATH"] = str(Path(__file__).with_name("_verify_plugins"))
        yield env


def entered() -> Inputs | None:
    """Consume the supervisor marker. A nested pytest needs a new run."""
    if os.environ.pop(_PARENT, None) != str(os.getppid()):
        return None
    os.environ.pop("PYTEST_ADDOPTS", None)
    if raw := os.environ.pop(_INPUTS, None):
        return Inputs(*(Path(p) if p else None for p in json.loads(raw)))
    return Inputs()
