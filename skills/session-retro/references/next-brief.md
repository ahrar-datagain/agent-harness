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

## A recurring chore is a candidate for a skill

For recurring branch updates or schema changes, identify what can be checked
without making changes. Separate the proposal from the act of publishing it.

> Compare only the named changes with the target revision. Use the project's
> migration checker to identify conflicts and describe the intended dependency
> order. List the checks that must run again after an update.

Suggest a reusable checklist if the same decisions recur. Turn it into a
skill only when requested. A past approval for a write, cleanup or release
does not automatically apply to another one.
