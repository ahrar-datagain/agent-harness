"""The page of your programs: what is known about each project (map, ways, work, live), drawn as one HTML file that loads nothing from elsewhere."""

import os
import pathlib
import shutil
import signal
import subprocess
import sys

from harness_core.errors import HarnessError

HERE = pathlib.Path(__file__).parent


def draw(data: pathlib.Path, page: pathlib.Path, *, limit: float = 120) -> str:
    """Draw DATA (one folder for each program with map.json, ways.json, work.json and live.json, each may be missing) into PAGE.

    Where the parts of a map lie is kept as places.json beside it and comes back as the start of the next drawing. A new map takes
    about a second, one with places a third of that. What it says is one line, with a line before it for each body left out.
    """
    node = shutil.which("node")
    if node is None:
        raise HarnessError("page_needs_node", detail={"tool": "node"})
    with subprocess.Popen(
        [node, str(HERE / "build.mjs"), str(data), str(page)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as run:
        try:
            said, _ = run.communicate(timeout=limit)
        except subprocess.TimeoutExpired as late:
            os.killpg(run.pid, signal.SIGKILL)
            raise HarnessError(
                "page_took_too_long", detail={"seconds": limit}
            ) from late
    if run.returncode:
        sys.stderr.write(said)
        raise HarnessError("page_not_drawn", detail={"code": run.returncode})
    return said.strip()
