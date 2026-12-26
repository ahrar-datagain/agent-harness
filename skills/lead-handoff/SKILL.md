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

## Hand off between two pieces

A helper needs none of this: what it has to know comes with its next piece by
itself. A lead hands over when a piece is done and nothing waits for them in
the next minutes. What others have open never stops it, and no check has to
pass first.

1. Write one page for whoever comes next, and keep it true until the change.
   It says what no program knows: the user's words with their dates, what they
   have been told and are still owed, what is decided so that nobody asks
   again, what runs now and who has it, what goes out next, and what nobody
   has checked. Tickets, `harness desk` and Git have the rest. Hold it against
   [the checklist](references/record.md).
2. When authorized, start the new lead with the
   [host procedure](references/hosts/t3-code.md). The path of the page and the
   next command stand in the first message.
3. The new lead runs `harness desk take-over THREAD` once, with the old lead's
   ID, and `--at MACHINE` if that was elsewhere. Without it the open questions
   and "don't"s stay on the old lead's desk. Then they compare the page with
   what is really there and say what is missing.
4. Until the old lead writes "handed over", they alone publish, release and
   answer the user. The new one reads and prepares.
5. The old lead gives back what is in their name: `harness work status`,
   `harness lock list`, `harness migration status`, and files not committed.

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
