---
name: "workflow-ux"
description: "Use for frontend work that changes how people complete tasks. Plan a role-specific journey, measure effort and recovery, review visual consistency and verify the outcome. Skip backend-only edits."
---

# Workflow UX

Start with what a person needs to accomplish. A mock, a build and a screenshot
each answer a different question. Check the real task on an approved build.

## Before changing the interface

1. Read the current product rules, design system, permissions, open findings
   and recent decisions. Choose one task with a clear starting state, the
   least privileged participant and the next person who depends on the result.
   Record whether the need is observed, owner-confirmed, inferred or unverified.
2. Walk the current version. Note the first place the person has to guess,
   remember information from another screen, repeat work or doubt completion.
   Separate the effort of acting from the wait for the service. Preserve failed
   attempts. Use the [planning worksheet](references/plan.md).
3. Find the shared interaction and all its consumers before adding a component.
   Root the design in the evidence the operator actually needs. Keep useful
   checks before consequential actions. Reuse validated preferences and
   workflows for choices that vary by role or organization.

For a narrow copy correction, check the affected label in its actual context.
For a changed task, use the [example plan](references/example/plan.json).
If the Harness CLI is available, validate it with `harness ux plan --plan PLAN`.
Where required, add `--bind --root ROOT` from the editing session.

## While building

Use the [interaction review](references/review.md) for action groups, interrupted
work, visual hierarchy, keyboard access, terms and recovery. Trace loading,
empty, unavailable and partial states through the actual API response and
the next reader. Check a single record, a mixed selection and all matches
where applicable. Preserve permissions, data boundaries and explicit scope.

## Before handoff

Give an independent evaluator the goal, role, start and allowed environment.
Withhold navigation hints and expected controls. A script verifies mechanics.
Its timing cannot establish how quickly people work. Use observations from
real participants for human productivity claims.

Use the [evidence guide](references/evidence.md) to compare matched runs.
Check the visible result, reload, persisted record, denied action and next
role. Include what changed, who benefited, what remains untested and the
largest observed obstacle. Keep personal details and raw evidence private.
If a host cannot run a required check, report the gap. A reminder or an
acknowledgement never establishes readiness.
