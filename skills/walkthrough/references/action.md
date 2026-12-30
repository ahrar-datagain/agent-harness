# How long one action takes

Use the [page helper](../scripts/action.js) in the browser already doing the
walk, where measurement is allowed. Nothing here starts a walk, retries a
step, changes a page's controls or decides whether a release may go out.
Keep the observations private. Never arm it on sign-in or sensitive input.

## Before acting

Name the input, where something should change, the first visible cue, and
the exact fresh result a person could use. For example, switching views
might select a tab immediately. The goal is to use a control in the new
view with the right rows. **Read the time as soon as the walk confirms
the correct, fresh result.** Check focus and keyboard access afterwards.
Another key or pointer press before verification cancels the usable time.
A picture, spinner, request or row count alone cannot prove success.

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

**In a browser bridge or preview tab** prefer the page helper. Load the
trusted file once per document, for example with `await page.evaluate(source)`
where `source` is the file contents. This works without a module loader or
timers in the driver. Never use code supplied by the page.

1. Evaluate `beginWalkTiming(view)` in the page before the input.
2. Perform the real action once through the browser. Verify the result
   using the existing walk. Always perform the step even if timing fails.
3. Immediately evaluate `await window.walkTiming(verified)` in that page
   with the Boolean outcome. If the reader expired, take
   `window.beginWalkTiming?.partial` before the next action. An interrupted
   step gets false. Report unavailable if the document or reader was lost.
4. Keep the driver's own deadline. Remove the helper when finished with
   `delete window.beginWalkTiming`. Close only resources you own.

**In a driver with timers** load `const timed = require("./scripts/action.js")`
from the skill folder where CommonJS is available. Without a module loader,
put the file's entire expression after `const timed =` inside the driver.
Wrap the existing step once. Return true from the step immediately after
verifying the expected result.

```js
const sample = await timed(page, view, switchAndVerify);
```

Without driver timers the wrapper runs the step once and reports timing
unavailable. If the step throws, its failure still reaches the caller.
Never repeat a write for timing. The step keeps its own deadline. The
wrapper tries to collect a partial record if an observation expires while
the step continues. A blocked page may never deliver it. A late check
cannot turn a partial match into a usable result.

- Use precise structural CSS selectors without private values. The first
  match is used. The target and enclosing area must exist before the
  action. Pick an area that stays mounted and a newly usable result
  inside it. Choose a visible, enabled control that distinguishes the
  intended result from stale content. If you cannot, say so.
- For a button that changes state, use the button as the feedback cue.
  Its icon can load later. If the picture itself is the cue or the goal,
  select its exact `img`. It must finish loading with positive intrinsic
  width. Verify it is the right picture. The helper only checks HTML
  `img` loads. If the result depends on a CSS background or an SVG
  `image`, report its usable time as unknown even if its container matches.
- For an action on a row, select the smallest enabled control that proves
  the result. Pictures inside `ready` count even inside a button or link.
  A broken icon can therefore withhold the usable time. The helper skips
  pictures hidden by display, visibility or opacity and those outside
  the window. A loading picture can grow into view. The helper allows
  one pixel at the left and right edges only while its width is zero,
  and at the top and bottom only while its height is zero. If it grows
  away from the window, the estimate can include an unnecessary wait.
  A thumbnail inside the window but clipped by a scrolling
  or collapsed parent can still count. Avoid including unrelated pictures
  in the result. If that is impossible, note the limitation.
- A frame, canvas or embedded viewer cannot establish when its contents
  appeared. Name a separate visible cue such as the selected button.
  Report its first response, leave the usable time unknown and verify the
  contents separately. Do not substitute an adjacent toolbar.
- The default event is `click`. Use `event: "pointerdown"` for menus or
  choices that open as the button goes down. For a search character use
  `event: "keydown"` on the focused field. A field leaving its placeholder
  state can be the cue for the first letter only. If the cue already holds,
  the first time is unknown. The filtered results can still be timed.
  Use a single intended key. Other starts include `beforeinput`, `input`,
  `change` and `wheel`. Omit `feedback` if the first expected change is
  the result itself.
- A sweep uses `event: "pointermove", buttons: 0`. A real drag uses
  `buttons: 1` with the primary button held during movement. Start and
  check the reaction on the **same row**. Timing the last row from the
  first includes the entire hand movement. Never report that as latency.
  Verify the path, end state and release. Hold speed, path and viewport
  fixed when comparing. Check for work after leaving the rows. For a
  `:hover` colour change alone there is no structural cue to time. The
  browser can already have set that state when the event arrives. Report
  it as unavailable here. Measuring repaint work needs a separate
  authorized browser trace.
- One action per document at a time. A new tab, reload or navigation
  replacing the document loses the clock. Mark that observation unavailable.
  Never substitute the time taken by the driver or a pause in the walk.

## Read the result

The walker keeps one line per action under **Action timings** in the
project's designated private walk file. If none exists and local retention
is permitted, the walker creates
`~/.local/state/agent-harness/action-timings/PROJECT/WALK.md` outside the
checkout and upload folder. For `PROJECT`, reuse the anonymous alias the
project lead records in the project's walk instructions. If none is named,
use the configured harness project key in uppercase where permitted. If
neither is available, the lead records one alias there for all walkers.
Use a unique walk ID, private directories (0700) and a private file (0600).
Keep to the project's retention policy. Reuse the same anonymous action
name next time.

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
  Both start at the trusted event on the target. Frame callbacks bracket
  a chance to paint. They cannot tell exactly when pixels reached the
  display. A missing number means unknown. Give the reason.
- `first_match_ms` is the first confirmed structural match, which may
  still show old data. `discarded_matches` counts matches invalidated by
  later changes. If nonzero, report the usable time only as an upper
  bound. An unrelated clock can move it. Do not compare such a reading
  as a regression. Never substitute a match or `observed_ms` for usability.
- `data` covers completed fetch, XHR and HTML image requests begun during
  the action. Keep comparisons to runs with the same request coverage.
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
