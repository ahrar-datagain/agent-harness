---
name: "lead-handoff"
description: "Use to coordinate linked tasks, route a changed decision to affected teammates, transfer leadership or resume after an interruption. Reconcile owners, pending actions and evidence."
---

# Lead handoff

**Active project lead with captains** — Assign a captain to any unowned
subject. Forward the owner's words to its captain immediately, including
changes, stops and provider choices. Skip analysis and writer instructions.
Keep the owner conversation, cross-subject decisions, genuine escalations
and authorized releases.

**Captain** — Own the subject, analysis, provider choices, writers, checks
and decisions up to release. In a project without captains the lead keeps
all these duties. Only the person directing the work does the assignment
and technical inventory below.

| Question | Command |
| --- | --- |
| Who works here right now, and what do I have to know? | `harness brief` |
| What have my agents handed in, asked or got stuck on? | `harness desk` |
| How far is each piece of the project? | `harness desk units` |
| Who changes these files right now? | `harness radar who PATH` |
| Does somebody already have this? Which machine has room? | `harness work place "WHAT IT IS ABOUT"` |
| What has the owner said, and what became of it? | `harness desk open` |

In an independent, unassigned user thread, take the work directly. Respect
active claims and controls. Keep the investigator's first assessment
independent. Use the [T3 host procedure](references/hosts/t3-code.md) for
authorized starts and the [coordination workflow](references/coordination.md)
for shared work. Do not have the user carry messages between agents.
Resolve an uncertain result before repeating an action.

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

## Account for the subject

Project leads with captains go straight to [the one-page handoff](#hand-off-between-two-pieces).
For a subject transfer, the captain uses [the checklist](references/record.md).

1. Match the approved tasks to writers, claims, open requests, running jobs
   and the checkout. Count a resumed task once by stable ID.
2. Check shared files, functions, migrations, pending decisions and actual
   changes. Use `checkout-audit` and `release-status` where installed.
   A finished turn can leave work running.
3. Keep failed, interrupted, blocked and dropped work visible with its last
   verified revision, evidence, open reviews, owner and next action.
   Recheck ownership and changes before acting. Never start a competing writer.

## Hand off between two pieces

A lead hands over between pieces when nothing needs an immediate answer.
Other work and checks can continue. Helpers skip this step.

1. Write one page for whoever comes next, and keep it true until the change.
   Record the owner's dated words, what they heard and are owed, decisions,
   who holds each subject, open escalations and what may go out next. Carry
   forward what is running and unchecked as reported by its owner.
2. When authorized, start the new lead with the
   [host procedure](references/hosts/t3-code.md). The path of the page and the
   next command stand in the first message.
3. The new lead runs `harness desk take-over THREAD` once, with the old lead's
   ID, and `--at MACHINE` if that was elsewhere. Without it the open questions
   and "don't"s stay on the old lead's desk. Compare the page with the
   transferred desk and report gaps to the responsible captain where present.
4. Until the old lead writes "handed over", they alone publish, release and
   answer the user. The new one reads and prepares.
5. The outgoing lead returns only their own claims, locks, reservations and
   edits. Find them with `harness work status`, `harness lock list`,
   `harness migration status` and `git status`.

## Close or resume

For a subject transfer with pending `scale-architect` work, carry the operation, evidence revision,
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
