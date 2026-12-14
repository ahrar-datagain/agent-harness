"""Synthetic real-codec checks. Run with the frame scanner's declared dependencies."""

import json
import runpy
from fractions import Fraction
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

av: Any = import_module("av")
np: Any = import_module("numpy")
cv: Any = import_module("cv2")
tool = runpy.run_path("skills/video-walkthrough/scripts/frame_scan.py")


def encode(
    path: Path,
    *,
    gap: bool = False,
    static: bool = False,
    probe: bool = False,
    dropped: bool = False,
) -> None:
    with av.open(str(path), "w") as out:
        track = out.add_stream("ffv1", rate=60)
        track.cctx.width, track.cctx.height, track.cctx.pix_fmt = 320, 180, "bgr0"
        track.time_base = Fraction(1, 60)
        for i in range(120):
            rgb = np.zeros((180, 320, 3), dtype=np.uint8)
            if probe:
                if (i == 30 and not dropped) or 60 <= i < 63 or 90 <= i < 102:
                    rgb[80:160, 10:190, 2] = 255
            elif not static:
                if i == 36:
                    rgb[14:17, 28:33, 2] = 255
                if 68 <= i < 71:
                    rgb[90:110, 150:210, 0] = 255
                if i >= 90:
                    rgb[120:140, 60:180, 1] = 255
            frame = av.VideoFrame.from_ndarray(rgb, format="bgr24")
            frame.pts = i + (12 if gap and i >= 80 else 0)
            frame.time_base = Fraction(1, 60)
            for packet in track.encode(frame):
                out.mux(packet)
        for packet in track.encode():
            out.mux(packet)


def main() -> None:
    with TemporaryDirectory() as work:
        folder = Path(work)
        path = folder / "sample.mkv"
        encode(path)
        root = folder / "report"
        data = tool["scan"](path, root, fps=60)
        assert data["frames"] == 120 and not data["timing_warnings"]
        assert data["return_candidates"] == 2
        events = [
            json.loads(line)
            for line in (root / "returns.jsonl").read_text().splitlines()
        ]
        short, long = events
        assert (
            short["before"],
            short["during"],
            short["last_visible"],
            short["after"],
        ) == (35, 36, 36, 37)
        assert short["pixels"] == 15 and short["box"] == [28, 14, 5, 3]
        assert abs(short["start_s"] - 0.6) < 0.001 and 16 <= short["visible_ms"] <= 17
        assert (
            long["during"] == 68
            and long["after"] == 71
            and 49 <= long["visible_ms"] <= 51
        )
        frames = [
            json.loads(line)
            for line in (root / "frames.jsonl").read_text().splitlines()
        ]
        assert [x["frame"] for x in frames] == list(range(120))
        assert frames[90]["box"] == [60, 120, 120, 20]
        selection = folder / "selection"
        tool["extract"](path, selection, [35, 36, 37], data["sha256"])
        assert [
            int(cv.imread(str(selection / f"frame-{i:08d}.png"))[14, 28, 2])
            for i in (35, 36, 37)
        ] == [0, 255, 0]
        print(
            "Single-frame event, three-frame banner, lasting change and exact extraction verified."
        )
        encode(path, gap=True)
        try:
            tool["extract"](path, folder / "moved", [36], data["sha256"])
        except ValueError:
            pass
        else:
            raise AssertionError(
                "an old report authorized extraction on changed footage"
            )
        jump = tool["scan"](path, folder / "jump", fps=60)
        assert "timestamp_gaps" in jump["timing_warnings"]
        assert "below_target_rate" in jump["timing_warnings"]
        assert jump["over_gap_limit"] == 1 and jump["longest_interval_ms"] > 200
        encode(path, static=True)
        frozen = tool["scan"](path, folder / "still", fps=60)
        assert (
            "no_visible_motion" in frozen["timing_warnings"]
            and not frozen["return_candidates"]
        )
        assert frozen["adjacent_duplicates"] == 119
        print(
            "A changed source, dropped interval and frozen footage cannot pass as a clean walk."
        )
        encode(path, probe=True)
        okay = tool["scan"](path, folder / "calibration", fps=60, calibration=True)
        assert okay["pulse_frames"] == [1, 3, 12] and not okay["timing_warnings"]
        encode(path, probe=True, dropped=True)
        lost = tool["scan"](path, folder / "lost", fps=60, calibration=True)
        assert lost["pulse_frames"] == [3, 12]
        assert lost["timing_warnings"] == ["calibration_mismatch"]
        assert lost["frames"] == 120 and lost["over_gap_limit"] == 0
        print("Missing single-refresh pulse detected even with steady timestamps.")


if __name__ == "__main__":
    main()
