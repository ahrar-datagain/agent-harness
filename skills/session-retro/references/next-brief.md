# Turn a finding into the next brief

Choose only examples supported by the evidence. Replace the sample activity
with the user's task. Preserve useful checks already in place.

## Scope kept changing

Separate an actual change of direction from the agent solving the wrong
problem. When a readiness question got a deployment answer, try this wording.

> Say which decision you are answering and which changes it covers. For each
> named change, report the current tests, unresolved comments and missing
> proof. Stop at the readiness decision.

Count later requests to correct the scope. An intentional new requirement
does not count.

## Reviewers keep catching the same defect

Identify the first point where the author could have seen it. For a control
that stayed disabled after an error, try a short pre-review check.

> Exercise success, failure, cancellation and retry. Show that each leaves
> the control usable. Repeat with the relevant roles and check both what
> people see and what operations they can perform.

Keep independent review. Track how often the same type of defect first
surfaces there. If a repeatable check already exists, find out why it missed
the case before suggesting a new one.

## The proof came from the wrong build

A stale preview and an overloaded test host call for different changes.

> Verify that the private preview serves the intended revision before
> capturing evidence. If resource pressure is confirmed, separate the heavy
> checks. Label any behavior that could only be checked in a substitute view.

Count reruns caused by the environment separately from product test failures.

## A decision was lost at handoff

For work spanning multiple components, bring the approved behavior and
the dependency order into the next brief.

> Start from the agreed decisions. Name the shared interface, who changes
> it, and which consumers must still work. Show a failing example and the
> passing result for the combined revision. Flag any unresolved rollout step.

Track changes reopened because a consumer or a decision was missed.

## A recurring chore might already have a solution

For recurring branch updates or schema changes, identify what can be checked
without making changes. Separate the proposal from the act of publishing it.

> Compare only the named changes with the target revision. Use the project's
> migration checker to identify conflicts and describe the intended dependency
> order. List the checks that must run again after an update.

Check whether an existing skill or project rule already covers the work.
If so, find the missed step. Suggest a focused correction and a way to
replay the failure. A past approval for a write, cleanup or release does
not automatically apply to another one.

## Capture a successful workflow

When a user asks what to turn into a skill, look for a repeated task
with a verified example. Include checks and handoffs as candidates.
Ask what the person wants to keep doing themselves only if that boundary
is unclear. Separate the constant steps from personal preferences.

Tailor the prompt to the example. This one captures a readiness check.

> Turn the readiness check we just used into a reusable skill. Trigger
> on “check release readiness” for a named change. Compare its revision,
> required checks and unresolved reviews. Report what is missing and
> stop before publishing. A request to summarize release notes should
> leave it idle. Try it on a ready change and a stale one.

Keep the proposal in the report. Creating or editing a skill requires a
separate instruction, which may be part of the original request.
