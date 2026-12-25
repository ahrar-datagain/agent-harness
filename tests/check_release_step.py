"""Steps of the check of a version that need more than one command: the limits for tests, an absolute module path, or a file
on standard input."""

import os
import sys
from pathlib import Path
from tempfile import TemporaryFile

from limits import wrong


def main(step: str, *args: str) -> None:
    if step == "limits":
        said = wrong(Path.cwd())
        raise SystemExit("\n".join(said) or None)
    if step == "scale":
        # The scale checker reads observations on stdin. The policy supplies its pins.
        with Path(args[0]).open("rb") as observations:
            os.dup2(observations.fileno(), 0)
        os.execv(sys.executable, [sys.executable, "-I", "-B", *args[1:]])
    if step == "frames":
        scanner = Path("skills/walkthrough/scripts/frame_scan.py")
        with TemporaryFile() as script:
            with scanner.open("rb") as source:
                for _ in range(4):
                    script.write(source.readline())
            script.write(Path("tests/check_video_frames.py").read_bytes())
            script.seek(0)
            os.dup2(script.fileno(), 0)
        os.execvp("uv", ["uv", "run", "--python", "3.12", "--script", "-"])
    raise SystemExit("Expected limits, scale or frames")


if __name__ == "__main__":
    main(sys.argv[1], *sys.argv[2:])
