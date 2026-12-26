# How long one action takes

Use the [page helper](../scripts/action.js) in the browser already doing the
walk, where measurement is allowed. Nothing here starts a walk, retries a
step, changes a page's controls or decides whether a release may go out.
Keep the observations private. Never arm it on sign-in or sensitive input.

## Before acting

Name the input, where something should change, the first visible cue, and
the exact fresh result a person could use. For example, switching views
might select a tab immediately. The goal is to use a control in the new
view with the right rows. Keep the walk's own check of those rows, their
freshness, focus and keyboard access. A picture, spinner, request or row
count alone cannot prove success.

Load the helper once in the trusted driver. Here the paths are relative to
the skill folder. Supply the walk's remaining time in milliseconds.

```js
const timed = require("./scripts/action.js");
const view = {
  target: "#next-view", area: "main", timeoutMs: remainingMs,
  feedback: '#next-view[aria-selected="true"]',
  ready: '#next-panel:not([aria-busy="true"]) button.open-item:enabled'
};
```

Wrap the existing step once. It acts through the browser, waits for the
expected outcome as usual and returns true only after verifying it.

```js
const sample = await timed(page, view, switchAndVerify);
```

An observation failure leaves the step in place. If the step throws, its
failure still reaches the caller. Record the failed attempt. Never repeat
a write to collect timing.

**In a preview tab** evaluate the same trusted file as a script once in
the document. Evaluate `beginWalkTiming(view)` with the settings above,
perform the real input through the browser and run the usual check.
Evaluate `await walkTiming(verified)` with the check's Boolean result.
On an interrupted step, finish with false if still armed. Read before the
next input. Remove the helper with `delete window.beginWalkTiming` when
finished. Close only your own resources.

- Use precise structural CSS selectors without private values. The first
  match is used. The target and enclosing area must exist before the
  action. Pick an area that stays mounted and a newly usable result
  inside it. Choose a visible, enabled control that distinguishes the
  intended result from stale content. If you cannot, say so.
- The default event is `click`. For a search character use `event: "keydown"`
  on the focused field. A field leaving its placeholder state can be the
  cue. The filtered results are the goal. Use a single intended key. Other
  starts include `beforeinput`, `input`, `change` and `wheel`. Omit `feedback`
  if the first expected change is the result itself.
- A sweep uses `event: "pointermove", buttons: 0`. A real drag uses
  `buttons: 1` with the primary button held during movement. Verify the
  path, end state and release. Hold speed, path and viewport fixed when
  comparing. Check for work after leaving the rows. A hover style alone
  can change without any changes to the page structure.
- One action per document at a time. A new tab, reload or navigation
  replacing the document loses the clock. Mark that observation unavailable.
  Never substitute the time taken by the driver or a pause in the walk.

## Read the result

Keep a short line per action with the observed build, role, data size,
viewport, browser, connection, cold or warm state and host load. Check the
build again at the end. Discard mixed versions. Without stable conditions
and a host with room, report observations only. For example, on a single
walk with invented data one search character showed up after about 25 ms.
The right rows were usable after about 209 ms. The one request began at
182 ms and took 3 ms. Check why the search waited before requesting data.

- `first_ms` estimates the first expected visible change. `usable_ms`
  requires the same usable result across two frame callbacks and a
  successful independent check. Both start at the trusted event on the
  target. Callbacks bracket a chance to paint. They cannot tell exactly
  when pixels reached the display. A missing number means unknown. Give
  the reason. Never present `observed_ms` as a result time.
- `data` covers completed fetch and XHR requests begun during the action.
  `first_start_ms` is relative to input. These requests can include
  unrelated work. Attribute a wait only with independent evidence.
  `long_tasks` covers reported long main-thread work. Each shows count
  and elapsed milliseconds with overlaps counted once. `both_ms` is
  shared time. `other_ms` is time neither explains. Rounding is independent.
- `input_delay_ms`, `long_frames` and `sampling_ms` (time in the observer's
  input, mutation and frame checks) can overlap those figures. Never add
  them. `changes` counts mutation records inside and outside the expected
  area. These say nothing conclusive about component renders, layout,
  paints or missed frames. Unsupported signals are unknown.

Give the most likely cost, evidence, uncertainty and next useful check.
Prioritize by observed frequency and time lost. Never invent frequency.
Only investigate further where authorized. For a costly or unexplained
step compare a quiet interval, isolate one factor in a private browser,
restore it and discard raw traces. Check the observer's own cost. When
repeats are permitted, alternate matched runs and report sample count,
median and spread. Preserve behavior, accessibility and fresh data.
Use the [journey method](measure.md) for a separate claim about human effort.
