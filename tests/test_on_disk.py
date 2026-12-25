"""A test marked `on_disk` lies on a disk, also in a run that keeps its temporary files in memory."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# The second one stands for a `/tmp` in memory, which some systems have.
MEMORY = (Path("/dev/shm"), Path(f"/run/user/{os.getuid()}"))


@pytest.mark.parametrize("volume", MEMORY, ids=["shm", "another"])
def test_only_a_marked_test_leaves_the_memory(tmp_path: Path, volume: Path) -> None:
    if not volume.is_dir():
        pytest.skip("no such volume in memory here")
    said, inner = tmp_path / "said", ROOT / "tests/inner_on_disk.py"
    left = Path(tempfile.mkdtemp(prefix="harness-on-disk-", dir="/var/tmp"))
    os.utime(left, (0, 0))
    # Old links there lead to a folder that somebody needs as it is, and to nothing.
    needed, links = tmp_path / "needed", [Path(f"{left}-{n}") for n in "ab"]
    needed.mkdir(mode=0o500)
    os.utime(needed, (0, 0))
    for link, to in zip(links, (needed, tmp_path / "nothing"), strict=True):
        link.symlink_to(to)
        os.utime(link, (0, 0), follow_symlinks=False)
    before = set(Path("/var/tmp").glob("harness-on-disk-*"))
    with tempfile.TemporaryDirectory(dir=volume) as memory:
        done = subprocess.run(
            [
                *(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"),
                *(f"--basetemp={memory}/t", str(inner)),
            ],
            cwd=ROOT,
            env=os.environ | {"SAID": str(said), "VOLUME": str(volume)},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    kept = [link.is_symlink() for link in links]
    for link in links:
        link.unlink(missing_ok=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert kept == [True, True] and needed.stat().st_mode & 0o777 == 0o500
    marked, other = said.read_text().split()
    assert (marked, other) == ("disk", "memory")
    # What it made there is gone, also a folder that nobody may write in, and so is what a killed run had left.
    assert set(Path("/var/tmp").glob("harness-on-disk-*")) <= before - {left, *links}
