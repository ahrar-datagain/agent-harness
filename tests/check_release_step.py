"""Release fixtures needing an absolute module path or a file on standard input."""

import os
import sys
from pathlib import Path
from tempfile import TemporaryFile


def main(step: str, *args: str) -> None:
    if step == "browser":
        module = Path("integrations/playwright/node_modules/playwright-core")
        os.environ["HARNESS_PLAYWRIGHT_MODULE"] = str(module.resolve(strict=True))
        os.execv(sys.executable, [sys.executable, "-m", "pytest", *args])
    if step == "scale":
        # The scale checker reads observations on stdin. The policy supplies its pins.
        with Path(args[0]).open("rb") as observations:
            os.dup2(observations.fileno(), 0)
        os.execv(sys.executable, [sys.executable, "-I", "-B", *args[1:]])
    if step == "frames":
        scanner = Path("skills/video-walkthrough/scripts/frame_scan.py")
        with TemporaryFile() as script:
            with scanner.open("rb") as source:
                for _ in range(4):
                    script.write(source.readline())
            script.write(Path("tests/check_video_frames.py").read_bytes())
            script.seek(0)
            os.dup2(script.fileno(), 0)
        os.execvp("uv", ["uv", "run", "--python", "3.12", "--script", "-"])
    raise SystemExit("Expected browser, scale or frames")


if __name__ == "__main__":
    main(sys.argv[1], *sys.argv[2:])
