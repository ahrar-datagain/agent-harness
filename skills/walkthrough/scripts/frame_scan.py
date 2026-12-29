# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = ["av==19.1.0", "numpy==2.5.5", "opencv-python-headless==4.14.0.94"]
# ///
"""Audit presentation timing and brief pixel reversals in an existing local video."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import stat
import sys
from collections import Counter
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any


def fingerprint(video: Path) -> dict[str, Any]:
    if not stat.S_ISREG(video.lstat().st_mode):
        raise ValueError("use a regular file")
    with video.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    return {"bytes": video.stat().st_size, "sha256": digest}


def quantile(histogram: Counter[Fraction], fraction: float) -> float | None:
    threshold = math.ceil(histogram.total() * fraction)
    count = 0
    for value, n in sorted(histogram.items()):
        count += n
        if count >= threshold:
            return float(value * 1000)
    return None


def interval_summary(histogram: Counter[Fraction], max_gap_ms: float) -> dict[str, Any]:
    result: dict[str, Any] = {
        "median_interval_ms": quantile(histogram, 0.5),
        "p95_interval_ms": quantile(histogram, 0.95),
        "longest_interval_ms": quantile(histogram, 1),
        "over_gap_limit": sum(
            n for gap, n in histogram.items() if float(gap * 1000) > max_gap_ms
        ),
    }
    duration = sum((gap * n for gap, n in histogram.items()), Fraction())
    result["observed_fps"] = float(histogram.total() / duration) if duration else None
    return result


def decode(video: Path, meta: dict[str, Any]) -> Iterator[tuple[int, Fraction, Any]]:
    import av  # pyright: ignore[reportMissingImports]

    # Limit supported formats to local self-contained recordings. No network playlists.
    with av.open(
        str(video.resolve()),
        options={
            "protocol_whitelist": "file",
            "format_whitelist": "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi",
        },
    ) as media:
        if len(media.streams.video) != 1:
            raise ValueError("expected one video track")
        stream = media.streams.video[0]
        meta["declared_frames"] = stream.frames or None
        meta["nominal_fps"] = (
            float(stream.average_rate) if stream.average_rate else None
        )
        meta["codec"] = stream.codec_context.name
        meta["time_base"] = str(stream.time_base)
        first = None
        previous = None
        for index, frame in enumerate(media.decode(stream)):
            if frame.pts is None or frame.time_base is None or frame.is_corrupt:
                raise ValueError("missing timestamp or damaged frame")
            pts = frame.pts * frame.time_base
            if previous is not None and pts <= previous:
                raise ValueError("timestamps did not increase")
            previous = pts
            if first is None:
                first = pts
                meta.update(
                    width=frame.width, height=frame.height, first_pts_seconds=float(pts)
                )
            if (frame.width, frame.height) != (meta["width"], meta["height"]):
                raise ValueError("frame size changed")
            yield index, pts - first, frame.to_ndarray(format="bgr24")
        if first is None:
            raise ValueError("no video frames")


def scan(
    video: Path,
    folder: Path,
    *,
    fps: float,
    delta: int = 12,
    minimum: int = 1,
    window_ms: float = 1500,
    gap_ms: float | None = None,
    calibration: bool = False,
) -> dict[str, Any]:
    import cv2  # pyright: ignore[reportMissingImports]
    import numpy as np  # pyright: ignore[reportMissingImports]

    if gap_ms is None:
        gap_ms = 1500 / fps if fps > 0 else 0
    if (
        not all(math.isfinite(x) and x > 0 for x in (fps, gap_ms, window_ms))
        or not 1 <= delta <= 255
        or minimum < 1
    ):
        raise ValueError("invalid thresholds")
    meta = fingerprint(video)
    folder.mkdir(mode=0o700, parents=False, exist_ok=False)
    hist: Counter[Fraction] = Counter()
    recent: dict[int, Fraction] = {}
    first_in_window = 0
    prior: Any = None
    original: Any = None
    began: Any = None
    last = Fraction()
    repeats = 0
    longest_repeat = 0
    run = 0
    events = 0
    total = 0
    pulses: list[int] = []
    red = False

    # Reuse frame-watch's 12-level movement threshold by default, at native resolution.
    def changed(a: Any, b: Any) -> Any:
        limit = (delta - 1,) * 3
        return cv2.bitwise_not(cv2.inRange(cv2.absdiff(a, b), (0, 0, 0), limit))

    cv2.setNumThreads(1)
    with (
        (folder / "frames.jsonl").open("x", encoding="utf-8") as frames,
        (folder / "returns.jsonl").open("x", encoding="utf-8") as returns,
    ):
        for i, t, image in decode(video, meta):
            total += 1
            if calibration:
                # Require at least half the 180 x 80 calibration patch after encoding.
                hit = (
                    cv2.countNonZero(cv2.inRange(image, (0, 0, 180), (70, 70, 255)))
                    >= 7200
                )
                if hit and not red:
                    pulses.append(0)
                if hit:
                    pulses[-1] += 1
                red = hit
            row: dict[str, Any] = {"frame": i, "seconds": float(t)}
            recent[i] = t
            while float((t - recent[first_in_window]) * 1000) > window_ms:
                del recent[first_in_window]
                first_in_window += 1
            if prior is None:
                original = image.copy()
                began = np.zeros(image.shape[:2], dtype=np.int32)
            else:
                gap = t - last
                hist[gap] += 1
                row["interval_ms"] = float(gap * 1000)
                row["gap"] = row["interval_ms"] > gap_ms
                diff = cv2.absdiff(image, prior)
                same = not cv2.hasNonZero(diff.reshape(-1))
                if same:
                    repeats += 1
                    run += 1
                    longest_repeat = max(longest_repeat, run)
                else:
                    run = 0
                row["identical"] = same
                if not same:
                    mask = cv2.bitwise_not(
                        cv2.inRange(diff, (0, 0, 0), (delta - 1,) * 3)
                    )
                    x, y, w, h = cv2.boundingRect(mask)
                    if w and h:
                        row.update(
                            changed_pixels=cv2.countNonZero(mask), box=[x, y, w, h]
                        )
                        region = np.s_[y : y + h, x : x + w]
                        moving = mask[region]
                        starts = began[region]
                        restored = cv2.bitwise_and(
                            moving,
                            cv2.bitwise_not(changed(image[region], original[region])),
                        )
                        valid = (restored != 0) & (starts >= max(1, first_in_window))
                        if np.any(valid):
                            ys, xs = np.nonzero(valid)
                            ids = starts[ys, xs]
                            unique, inv, counts = np.unique(
                                ids, return_inverse=True, return_counts=True
                            )
                            left = np.full(unique.shape, w)
                            top = np.full(unique.shape, h)
                            right = np.zeros_like(left)
                            bottom = np.zeros_like(top)
                            np.minimum.at(left, inv, xs)
                            np.minimum.at(top, inv, ys)
                            np.maximum.at(right, inv, xs)
                            np.maximum.at(bottom, inv, ys)
                            for pos in np.flatnonzero(counts >= minimum):
                                start = int(unique[pos])
                                event = {
                                    "before": start - 1,
                                    "during": start,
                                    "last_visible": i - 1,
                                    "after": i,
                                    "start_s": float(recent[start]),
                                    "end_s": float(t),
                                    "visible_ms": float((t - recent[start]) * 1000),
                                    "pixels": int(counts[pos]),
                                    "box": [
                                        int(x + left[pos]),
                                        int(y + top[pos]),
                                        int(right[pos] - left[pos] + 1),
                                        int(bottom[pos] - top[pos] + 1),
                                    ],
                                }
                                returns.write(json.dumps(event) + "\n")
                                events += 1
                        cv2.copyTo(prior[region], moving, original[region])
                        starts[moving != 0] = i
            frames.write(json.dumps(row) + "\n")
            prior = image
            last = t
    if meta["declared_frames"] and total != meta["declared_frames"]:
        raise ValueError("declared and decoded frame counts differ")
    if meta["sha256"] != fingerprint(video)["sha256"]:
        raise ValueError("source changed")
    meta.update(interval_summary(hist, gap_ms))
    issues = []
    if calibration:
        meta["pulse_frames"] = pulses
        if pulses != [1, 3, 12]:
            issues.append("calibration_mismatch")
    if total < 2:
        issues.append("too_short")
    if meta["over_gap_limit"]:
        issues.append("timestamp_gaps")
    # Allow one frame of start/end quantization. Check individual stalls separately.
    if last * fps > total:
        issues.append("below_target_rate")
    if total > 1 and longest_repeat == total - 1:
        issues.append("no_visible_motion")
    meta.update(
        frames=total,
        last_frame_s=float(last),
        target_fps=fps,
        gap_limit_ms=gap_ms,
        channel_delta=delta,
        min_pixels=minimum,
        return_window_ms=window_ms,
        adjacent_duplicates=repeats,
        max_duplicate_run=longest_repeat,
        return_candidates=events,
        timing_warnings=issues,
    )
    (folder / "summary.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )
    return meta


def extract(video: Path, folder: Path, indices: list[int], digest: str) -> None:
    import cv2  # pyright: ignore[reportMissingImports]

    if not indices or min(indices) < 0 or fingerprint(video)["sha256"] != digest:
        raise ValueError("invalid selection or changed video")
    folder.mkdir(mode=0o700, parents=False, exist_ok=False)
    wanted = set(indices)
    meta: dict[str, Any] = {}
    times = {}
    for i, t, image in decode(video, meta):
        if i not in wanted:
            continue
        ok, raw = cv2.imencode(".png", image)
        if not ok:
            raise ValueError("could not write image")
        with (folder / f"frame-{i:08d}.png").open("xb") as file:
            file.write(raw.tobytes())
        times[i] = float(t)
        wanted.remove(i)
    if wanted or fingerprint(video)["sha256"] != digest:
        raise ValueError("missing frame or changed video")
    (folder / "selection.json").write_text(
        json.dumps({"sha256": digest, "seconds": times}) + "\n", encoding="utf-8"
    )


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="action", required=True)
    for action in ("scan", "extract"):
        parser = modes.add_parser(action)
        parser.add_argument("video", type=Path)
        parser.add_argument("directory", type=Path)
        if action == "scan":
            parser.add_argument("--target-fps", type=float, required=True)
            parser.add_argument("--calibration", action="store_true")
            parser.add_argument("--max-gap-ms", type=float)
            parser.add_argument("--delta", type=int, default=12)
            parser.add_argument("--min-pixels", type=int, default=1)
            parser.add_argument("--window-ms", type=float, default=1500)
        else:
            parser.add_argument("--sha256", required=True)
            parser.add_argument("--frames", nargs="+", type=int, required=True)
    args = cli.parse_args()
    os.umask(0o077)
    try:
        if args.action == "extract":
            extract(args.video, args.directory, args.frames, args.sha256)
            return 0
        out = scan(
            args.video,
            args.directory,
            fps=args.target_fps,
            delta=args.delta,
            minimum=args.min_pixels,
            window_ms=args.window_ms,
            gap_ms=args.max_gap_ms,
            calibration=args.calibration,
        )
        print(json.dumps(out))
        return 3 if out["timing_warnings"] else 0
    except ImportError:
        print(
            "Use the locked media dependencies in the script header.", file=sys.stderr
        )
    except FileExistsError:
        print("Choose a new private output directory.", file=sys.stderr)
    except (ValueError, OSError, OverflowError, EOFError) as err:
        print(
            "Incomplete video analysis. Check source, timing, requested frames and output directory.",
            type(err).__name__,
            file=sys.stderr,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
