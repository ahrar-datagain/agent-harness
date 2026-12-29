# Review the original at frame precision

For a supplied recording this page is enough. Do not ask a browser question,
open a live site or rerun the workflow.

Review every recording, including blocked and unsuccessful walks. Use the
original independent of any streaming preview. Confirm the first action,
each decision, handoffs, waits, errors, final result and the last frame.
Keep diagnostic files in approved private storage. Use a deadline on the
processing machine sized for the footage. Leave every picture and video in
place, including extracted frames and contact sheets. Keep any folder that
contains them. After successful verification, clean up only this run's
disposable non-media files under the approved retention policy.

Use the local timing and pixel scanner alongside the existing frame analysis
tool and, when available and authorized, native video understanding. Inspect
exact neighboring frames and check the business consequence before
classifying a defect.

## 1. Measure the video

From the skill folder use the [local scanner](../scripts/frame_scan.py)
with uv and its declared Python and media packages. Start with a new
private output directory. Set the target from the request or capture plan.

```sh
uv run --python 3.12 --script scripts/frame_scan.py scan "$VIDEO" "$PRIVATE/scan" --target-fps 60
```

- `summary.json` records SHA-256, frame count, dimensions, nominal and
  observed rate, timing gaps, adjacent repeats and the last frame's start.
  Use the actual video duration for delivery. Distinguish frame presentation
  time from wall time. A nominal 60 fps is no guarantee of 60 different
  pictures per second. Inspect repeated frames against ongoing motion.
- `frames.jsonl` covers every decoded frame in presentation order. Each
  index is zero-based. Time starts at the first displayed frame. Inspect
  large gaps and abrupt changes even when nothing returns to its old state.
  By default a gap longer than 1.5 target intervals is flagged. This
  catches a missed interval on a steady clock with some timestamp jitter.
  Override `--max-gap-ms` for the actual capture requirement.
- `returns.jsonl` lists possible reversals including a single-frame flash.
  It records the preceding, first changed, last visible and recovery frame,
  source times, pixel count and native x, y, width and height. The default
  threshold is a 12-level color change, one pixel and a 1,500 ms return
  window. Tune `--delta`, `--min-pixels` and `--window-ms` against a known
  control. Keep the original result. A cursor, caret, repeated animation
  or compression can generate candidates. A gradual fade can evade them.
- Exit 3 means timing or coverage concerns. Review what exists, report
  the blind intervals and recapture affected steps when permitted. Exit 2
  means incomplete analysis. Require a completed summary. Never call a
  quiet scan evidence that nothing went wrong.

## 2. Check both obvious and subtle failures

Use the installed frame-watch analyzer where available to examine
transients, settled changes, animations and text. Use a separate output
directory. Its contact sheet is only an index. Read the full events file.
Check OCR against the pictures. If unavailable, state that gap and use
the local timeline and manual checks.

```sh
frame-watch analyze "$VIDEO" --out "$PRIVATE/overview"
```

Combine both event lists with every user action, role transition and
reported symptom. Inspect the entire timeline in order. Check the frames
immediately before, during and after each suspect interval, including
the boundaries. Extract all requested indices in one pass using the
scanner's original digest. For example, inspect frame 36 and its neighbors.

```sh
uv run --python 3.12 --script scripts/frame_scan.py extract "$VIDEO" "$PRIVATE/selection" --sha256 "$DIGEST" --frames 35 36 37
```

Check one-frame wrong values, stale account or role labels, disabled
controls that briefly enable, double submissions, menu jumps, broken
layouts, unpainted views, misleading success, vanishing warnings, spinners,
focus loss and errors during handoff or reload. Compare a working control.
Review lasting changes as carefully as flashes. After your own walk, finish
by opening the actual saved record or file with the permitted role where
authorized. For a supplied recording, list the saved result as not verified.

## 3. Interpret and corroborate

Use the [host video workflow](hosts/video.md) for visual judgment when
available and permitted. Watch the full journey in chronological sections,
then inspect the suspect intervals at source cadence and resolution.
Check boundaries between sections. A sampled overview cannot certify
every frame. Local-only footage stays local.

For each issue record the workflow, build, role, action, original timestamp
range in seconds with milliseconds, exact frame IDs, affected area, expected
state, visible state, impact, repeatability and next check. Keep supporting
images and technical notes separate from the team video. Correlate with
permitted console, network, application, database and job evidence. A flash
is a symptom. Reproduce the cause before claiming it.

State what was decoded, visually inspected, sampled or unavailable. Include
the target and measured rate, largest gap, unreviewed spans and missing
roles. If the film missed the moment, label it unknown. Never turn a frame
count into a claim that a person or model examined every frame.
