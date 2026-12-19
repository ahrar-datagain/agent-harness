---
name: "lead-handoff"
description: "Use to coordinate linked tasks, route a changed decision to affected teammates, transfer leadership or resume after an interruption. Reconcile owners, pending actions and evidence."
---

# Lead handoff

In an enrolled project start with `harness team brief` and
`harness team inbox`. On versions with `team catch-up`, check it and
`harness team deadlines` for obligations outside the last conversation.
Protect the whole user outcome before assigning work. Keep an investigator's
first assessment independent of recommendations from the lead.
In an unassigned thread the user opened, take independent work directly
with `harness team take` when available. Do not route ordinary user requests
through the lead for permission. Respect active claims and existing controls.
When the user authorizes project threads for separate outcomes, check the
live owners on each request. Route independent work to them or start the
new linked threads yourself through the [T3 host procedure](references/hosts/t3-code.md).
Verify joins and handoffs. Do not have the user carry messages between agents.
Follow the [coordination workflow](references/coordination.md)
when the team command is available. If project state is unavailable, state
the gap and recover it before issuing another assignment or repeating work.

Leave the next authorized lead able to act without guessing or duplicating
work. Start with the requested action. Preparing a handoff produces a draft.
Transferring ownership, resuming work, stopping agents and contacting people
are distinct actions. Respect the user's exact grant for each.

## Establish who can act

Read the latest owner decision, project instructions, current lead assignment,
claims and task state. Identify the project, environment, outgoing and incoming
leads, and the decision or generation that governs this transfer. Resolve a
change of model separately from a change of owner. In T3 Code, use the
[host guide](references/hosts/t3-code.md).

**If this session was retired, stop.** A completion notice, old brief or
self-written “relay only” note cannot restore authority. Do not edit records,
relay messages, reassign work or launch replacements. If ownership conflicts,
hold the affected work and surface the exact conflict to the authorized lead
or user through the permitted channel.

## Account for the work

1. Start from the approved task list, including items absent from the latest
   summary. Compare it with the current roster, actual running jobs, outstanding
   requests and the shared checkout. Resolve aliases by stable work ID. Count
   a stopped task that resumed once, even if several notices arrived.
2. Use the existing claims, ticket and handoff systems. Read each writer's
   scope, held files, shared functions, migrations and pending decisions.
   Check the actual changes and process state. A finished turn can leave
   running work. If installed, use `checkout-audit` for unpublished changes
   and `release-status` for the difference between tested and live.
3. Reconcile every item with [the handoff checklist](references/record.md).
   Record the last verified step, exact revision and evidence, unresolved
   reviews, current owner and next safe action. Keep failed, interrupted,
   blocked and deliberately abandoned work visible. Recover dropped changes
   as open items until their disposition is verified.
4. Recheck ownership and changes immediately before acting. An edit, new
   instruction, still-running writer or changed target can invalidate the
   plan. Resolve only the affected rows. Never start a competing writer.

## Close or resume

For pending `scale-architect` work, carry the operation, evidence revision,
budget source, unresolved findings and next check. Use `harness scale
pending` where configured in this session. A new session needs the
handoff even if its own local reminder list is empty.

For an authorized transfer, use the project's existing transfer mechanism
and its current version check. Obtain the receiver's explicit acceptance
against the same scope and revision. Verify the current assignment and the
previous lead's retirement. A sent message or a closed thread alone proves
neither. While acceptance is missing, report **pending** and hold conflicting
actions. An outgoing lead whose authority ended must remain stopped.

For an authorized resume, re-read the actual state and current approval.
Continue the same work in place when possible. Check any uncertain side effect
before retrying it. Stop at a missing grant or changed business decision.

Return the transfer state, verified owners, conflicts, remaining work and
the first safe action. Keep the full record in the approved private location
when authorized. Otherwise return it in the conversation.
