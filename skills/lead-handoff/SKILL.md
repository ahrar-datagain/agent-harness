---
name: "lead-handoff"
description: "Use to coordinate linked tasks, route a changed decision to affected teammates, transfer leadership or resume after an interruption. Reconcile owners, pending actions and evidence."
---

# Lead handoff

See what is there before you assign or repeat anything. Nobody has to enrol,
and nothing has to be set up.

| Question | Command |
| --- | --- |
| Who works here right now, and what do I have to know? | `harness brief` |
| What have my agents handed in, asked or got stuck on? | `harness desk` |
| How far is each piece of the project? | `harness desk units` |
| Who changes these files right now? | `harness radar who PATH` |
| Does somebody already have this? Which machine has room? | `harness work place "WHAT IT IS ABOUT"` |
| What has the owner said, and what became of it? | `harness desk open` |

Protect the whole user outcome before assigning work. Keep an investigator's
first assessment independent of recommendations from the lead.
In an unassigned thread the user opened, take independent work directly. Do
not route ordinary user requests through the lead for permission. Respect
active claims and existing controls. When the user authorizes project threads
for separate outcomes, start them yourself through the
[T3 host procedure](references/hosts/t3-code.md). Do not have the user carry
messages between agents. While several agents work, follow the
[coordination workflow](references/coordination.md). If a command says that
something can't be read right now, state the gap and look again before you
assign or repeat work.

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

## Hand off at a safe interval

Check `harness work handoff --help` on the installed build first. If it
lacks `--lead`, `--check` or `--draft`, use the manual checklist and flag
the runtime gap.

1. At a completed unit or interval reminder, run
   `harness work handoff --check --json`. Correct any policy error named on
   stderr. Exit 3 means resolve the listed reasons and recheck. Close units,
   merge your outstanding checkouts and have each holder release finished
   locks and migration reservations. No selection overrides those checks.
   Repeat `--in-flight THREAD_ID` for every peer holding claims or open
   work, including clean checkouts. A screened alias also works. Match
   `actor_ref` in `harness radar --json` and confirm any contact hint with
   the host. Repeat `--carry ID` for all your open work and unassigned
   items, using the reported IDs.
   Carrying an item leaves its proof and ownership unchanged.
   A file nobody claimed in a linked checkout is accounted for when you name
   a thread with a live claim there, or one T3 records in that folder. Name
   the second by its thread ID. The reason `unowned_leftover` gives the
   checkout as `repository@branch`. In the checkout you run in, settle every
   file yourself.
2. A pass covers local state only. The reported fetch age cannot establish
   that remote refs are current. Confirm the remote, CI, host jobs,
   deployments and children without claims separately. A repository with
   no remote has no parity comparison. An unpublished line is still ahead.
   A workspace without repositories still has work and resource checks.
3. Use the same selections with `harness work handoff --lead --notes -`.
   Supply one JSON object on stdin with four nonempty strings. Use
   `decisions` for dated owner quotes, `in_flight` for holders and work,
   `unverified` for evidence gaps and `next_action` for the first safe
   action. Say “none” where appropriate. Correct any leak screening failure.
   Unsafe requests exit 3 without saving. To save an unfinished packet,
   use `--lead --draft`. A draft cannot displace a prepared packet.
   Only transfer a **prepared** packet after a fresh check. Confirm the
   author and revision if two leads are active.
4. When authorized, start a fresh lead in the same workspace with the
   [host procedure](references/hosts/t3-code.md). Give it the exact packet
   path. `harness brief` also locates the latest prepared packet, or a draft
   when none is prepared. Private state retains eight packets per workspace.
   The receiver checks the packet, assignment, current refs, claims and carried
   work before accepting, and answers the old lead which packet they accept.
   Follow the transfer checks below. Use the host guide to settle the old
   thread only after confirmed transfer and with settlement authority.
   The new lead runs `harness desk take-over THREAD` once, with the old
   lead's ID, and `--at MACHINE` if that was elsewhere. Without it the
   open questions and "don't"s stay on the old lead's desk.

The packet shows how long the thread has worked: observed Radar edits,
confirmed Claude commits, outer command attempts including failures
(`verify` and its `verify-changed` alias, `work verify`, `work submit`,
`land --apply`, `work land` and `work done`) and reported compactions.
Nothing reminds you of a hand-over. `harness stats` counts packet writes.
`harness gc --fix` removes watchdog slots idle for 30 days.

## Close or resume

For pending `scale-architect` work, carry the operation, evidence revision,
budget source, unresolved findings and next check. Use `harness scale
pending` where configured in this session. A new session needs the
handoff even if its own local reminder list is empty.

For an authorized transfer, obtain the receiver's explicit acceptance
against the same scope and revision. Verify that `harness desk take-over` has
said to the new lead what came over from the old one's desk, and that the
previous lead has stopped. A sent message or a closed thread alone proves
neither. While acceptance is missing, report **pending** and hold conflicting
actions. An outgoing lead whose authority ended must remain stopped.

For an authorized resume, re-read the actual state and current approval.
Continue the same work in place when possible. Check any uncertain side effect
before retrying it. Stop at a missing grant or changed business decision.

Return the transfer state, verified owners, conflicts, remaining work and
the first safe action. Keep the full record in the approved private location
when authorized. Otherwise return it in the conversation.
