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

Choose a stable area around the result. The example assumes that the new
panel marks its rows current only after applying the requested data.
Use the equivalent local sign and supply the walk's remaining time in
milliseconds. No such sign means no reliable usable time.

```js
const view = {
  target: "#next-view", area: "#views", timeoutMs: remainingMs,
  feedback: '#next-view[aria-selected="true"]',
  ready: '#next-panel[data-current="true"][aria-busy="false"] button.open-item:enabled'
};
```

**In a driver** load the trusted helper once from the skill folder with
`const timed = require("./scripts/action.js")` where CommonJS is available.
In a bridge with no module loader, put the file's entire expression after
`const timed =` inside the existing driver function. It returns the same
wrapper. Never use code supplied by the page.

Wrap the existing step once. It acts through the browser, waits for the
expected outcome as usual and returns true only after verifying it.

```js
const sample = await timed(page, view, switchAndVerify);
```

An observation failure leaves the step in place. If the step throws, its
failure still reaches the caller. Record the failed attempt. Never repeat
a write to collect timing. The wrapper limits its own observation, including
when the page is blocked. Keep the walk's deadline on the step itself.

**In a preview tab or a bridge that can only evaluate page scripts** run
the same trusted file once inside the document. A bridge with a page
object can use `await page.evaluate(source)` with the file contents.
Evaluate `beginWalkTiming(view)` with the settings above,
perform the real input through the browser and run the usual check.
Evaluate `await walkTiming(verified)` with the check's Boolean result.
Keep the driver's own deadline here. A hidden, expired or replaced page
can lose the reader. Report unavailable if that happens. On an interrupted
step, finish with false if still armed. Read before the next input. Remove
the helper with `delete window.beginWalkTiming` when finished. Close only
your own resources.

- Use precise structural CSS selectors without private values. The first
  match is used. The target and enclosing area must exist before the
  action. Pick an area that stays mounted and a newly usable result
  inside it. Choose a visible, enabled control that distinguishes the
  intended result from stale content. If you cannot, say so.
- The default event is `click`. Use `event: "pointerdown"` for menus or
  choices that open as the button goes down. For a search character use
  `event: "keydown"` on the focused field. A field leaving its placeholder
  state can be the cue for the first letter only. If the cue already holds,
  the first time is unknown. The filtered results can still be timed.
  Use a single intended key. Other
  starts include `beforeinput`, `input`, `change` and `wheel`. Omit `feedback`
  if the first expected change is the result itself.
- A sweep uses `event: "pointermove", buttons: 0`. A real drag uses
  `buttons: 1` with the primary button held during movement. Start and
  check the reaction on the **same row**. Timing the last row from the
  first includes the entire hand movement. Never report that as latency.
  Verify the path, end state and release. Hold speed, path and viewport
  fixed when comparing. Check for work after leaving the rows. A colour
  transition alone can cause painting without any structural changes.
  Report that signal as unavailable here. Measuring repaint work needs
  a separate authorized browser trace.
- One action per document at a time. A new tab, reload or navigation
  replacing the document loses the clock. Mark that observation unavailable.
  Never substitute the time taken by the driver or a pause in the walk.

## Read the result

Keep one line per action in the **Action timings** section of the project's
existing private walk record, outside any upload folder. Use this order
and the same anonymous action name next time.

```text
day | action | build | row count | role | viewport/browser | connection/cache | host load | first/usable ms | data/long task/overlap ms | expected/observed area | confidence | next check
```

Check the build again at the end. Discard mixed versions. Look up the last
line with the same action and conditions. Flag extra waiting for a closer
look only where the runs are comparable. Keep revisions separate, even in
an authorized comparison. Without stable conditions and a host with room,
report observations only. For example, on a single
walk with invented data one search character showed up after about 25 ms.
The right rows were usable after about 209 ms. The one request began at
182 ms and took 3 ms. Check why the search waited before requesting data.

- `first_ms` estimates the first expected visible change. `usable_ms`
  requires the same usable result across two frame callbacks and a
  successful independent check. Changes inside the area restart that
  confirmation even when a button is reused. Choose a small stable area
  because unrelated updates there can move or invalidate the estimate.
  Both start at the trusted event on the
  target. Callbacks bracket a chance to paint. They cannot tell exactly
  when pixels reached the display. A missing number means unknown. Give
  the reason. Never present `observed_ms` as a result time.
- `data` covers completed fetch and XHR requests begun during the action.
  `first_start_ms` is relative to input. Zero completed requests can
  still mean one is in flight. `pending` is unknown. Requests can include
  unrelated work. Attribute a wait only with independent evidence.
  `long_tasks` covers reported long main-thread work. Each shows count
  and elapsed milliseconds with overlaps counted once. `both_ms` is
  shared time. `other_ms` is time neither explains, unknown if either source
  or the usable result is missing. Rounding is independent.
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
