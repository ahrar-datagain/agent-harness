# Follow one complaint to its cause

Start with the person's task. An operator saying “I cannot upload” gives
you a symptom. The fix might belong in validation, data, configuration,
copy or a later job. Test the alternatives before proposing a change.

## Trace one real case

Use an authorized private environment and representative test data. Fix the
revision, role, customer, effective settings, starting state and expected
result. Pick a working control that differs in one relevant respect. Use
anonymous identifiers in the report.

| Step | Evidence to compare |
| --- | --- |
| UI | Exact action, field values, validation, disabled reason and recovery. Confirm which build is serving. |
| Request | Whether a request was sent. Compare the submitted fields, omitted values, response and visible error. |
| Service | Validation, permissions, effective rule and scope. Trace discarded inputs and fallbacks. |
| Database and jobs | Check the authoritative row, its relationships and timestamps using permitted reads. Follow pending jobs, projections and caches to the next reader. |
| Configuration | Identify the active version, defaults, overrides and who can change the choice through the UI. |
| History | Find the last working case and the first differing version. Verify the executing path and data at each point. A matching word in a diff cannot prove when behavior changed. |

Report the **first observed divergence**, evidence on each side and what
remains unknown. Separate a missing record from a missing link, a stale
view or a denied read. If a valid step never existed, describe the new
capability separately from a regression. If a source is unavailable, state
the gap and the next decisive observation. Never bypass a permission check.

## Walk the complete task

For a recording, follow `video-walkthrough` before using any browser.
Use its session choice, full journey, timing and delivery checks. For an
existing video, start with inspection and skip browser selection.

Use the project's existing walkthrough tools and venue. Confirm authority
before starting any write. Follow a realistic entry through selection,
confirmation, the resulting record or artifact and the next person's view.
Compare the final state after reload. For amounts, recompute from the inputs.
Use a representative multi-item batch as well as a single record.

Exercise the relevant branches. Record when a branch could not be tested.

- Bad or missing input, denied role and the boundary between two customers.
- Cancel before submission, interruption mid-task, retry after a known failure,
  duplicate submission and an uncertain response. Resolve an unknown result
  before any retry. Verify no partial or duplicate effects.
- A batch with one invalid item, a background completion and a return after
  navigation. Confirm which items succeeded, which need attention and whether
  progress survives reload.
- A slow or narrow device, a long document or crowded queue where relevant.
  Inspect network errors, messages that disappear and focus after recovery.

## Judge the operator's effort

Use this check alongside the available design or usability review. Compare
the same task, role, inputs, viewport and build conditions before and after.
For each run record completion, active time and waiting time separately,
clicks or taps, keyboard steps, repeated entries, backtracking and mistakes.
Normalize by completed item for bulk work. Keep failed attempts visible.

Ask what the person must remember between screens, which fields repeat,
which decision lacks visible evidence, and which state or action is hard to
find. Check keyboard navigation, focus, error recovery and preservation of
context. A confirmation protecting an important choice may be worth a click.
Prioritize the largest demonstrated obstacle and explain what can be removed
without losing control, accessibility or clarity.

Return the tested task and result, the most expensive step, the proposed
improvement and the check to repeat. If there is no baseline, report current
measurements and withhold improvement claims. If you have only a design,
label predicted friction and name the real task that would test it.

**Example.** A blank batch name is valid. The button stays disabled because
a new destination needs confirmation. Compare the unchanged destination,
the new destination before confirmation and the confirmed destination.
Verify the saved destination and generated name. Make the actual requirement
visible and preserve the operator's other selections.
