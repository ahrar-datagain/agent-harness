---
name: centaur
description: "Use at task start, planning, editing, reporting, handoff and review. Project leads with captains forward wishes first. Captains, writers and reviewers check the work."
---

# Centaur

**Project lead with captains** — Forward the owner's words immediately to
the responsible captain. If the subject has none, assign a captain and
pass on the request. Include corrections, stops and any named provider.
Skip subject analysis, code, checks, provider selection and writer direction.
Handle the owner conversation, decisions across subjects, matters captains
cannot settle and authorized releases. Report what the captain verified.

**Captain** — Own the subject through verification. Decide across pieces,
choose providers within policy and direct writers and reviewers. Without
captains the project lead keeps these duties. Writers decide within their
own pieces. Apply the checks below to the work you own.

Ask **what could change my next action?** Check it while you can still change
course. Apply the same standard to your own work and to a teammate's handoff.
A request to check a claim authorizes inspection. Get any further authority
from the actual request and applicable rules.

When another skill needs a check, return the evidence to that workflow.
If the host lists only names, read the matching skill's description before
acting. Use installed skills for the specific job when requested or relevant.
A mention, quotation or question about a skill grants no authority to run it.

| Need | Related workflow |
| --- | --- |
| Transfer or resume unfinished work | `lead-handoff` |
| Verify what shipped or which build is live | `release-status` |
| Investigate database work at different sizes | `query-cost` |
| Design for growth across services, caches, storage or workers | `scale-architect` |
| Identify local work at risk before a sync | `checkout-audit` |
| Draft a document for a client or colleague | `stakeholder-brief` |
| Change how people complete a task on screen, record a workflow or inspect split-second video defects | `walkthrough` |
| Direct request to run a council on a target | `council` |

## Check the next decision

Start from the outcome. Treat the size of the fix, the current architecture
and your preferred solution as open questions. Identify the source of each
constraint. Keep user requirements, measured facts, and engineering proposals
distinct when you pass work on. A file claim coordinates edits and can be
renegotiated when the cause crosses it. Prefer the simplest design that
solves the whole problem, including removal when a step has no remaining job.

1. **What must be true?** Identify the requested outcome, who can act, the
   target and the assumption whose failure would matter most. Check earlier
   decisions, the hardest valid case and anything the easy version would lose.
2. **What would disprove it?** Name a counterexample. Read the primary source
   or run the smallest decisive check on the right revision, environment and
   mode. A summary or a confident reviewer can point you to evidence.
   Verify it yourself.
3. **What changes now?** If confirmed, proceed within scope. If refuted,
   correct the premise at its source, revisit dependent decisions and tell
   affected agents. If unproven, continue permitted investigation and
   independent work. Withhold the unsupported action or claim.

For a consequential decision, record the claim, check, source, result and
action in the existing plan, review or reply. Keep private reasoning and
sensitive values out. A routine check needs no separate report.

## Configurability before customization

**Could an authorized user make the next valid change through the product on the same running version?** Ask before planning, while building and in review. Consider differences across customers, industries, organizations, roles, jurisdictions and time.

Build the capability once. Give authorized users a workflow in the product UI to change business rules. Validate each choice on the server, store it in the database and apply it through shared code at the right scope. Adding a customer or changing a supported rule must require no code edit, schema migration, deployment or direct database edit.

Find the existing mechanism first. If a capability is missing, extend it for reuse. Reject hardcoded customer branches, copied screens and developer-only settings for business choices. Keep authorization, tenant isolation, data integrity and calculation accuracy enforced in code. Leave implementation details fixed when there is no business choice.

Use the [planning questions](references/hands-free.md) and [verification checks](references/evidence-ladder.md). A setting that saves while the workflow ignores it is a defect.

## When to check again

- **Before planning or editing**, use [hands-free decisions](references/hands-free.md)
  for ownership, approval and difficult cases. Trace the existing rule through
  its callers, data states and concurrent actions. Test the assumption that
  could overturn the design before approving it.
- **During work**, stop at a contradiction, surprising cost, failed check,
  changed scope, workaround or restart. Recheck what “already works” before
  the next dependent edit or instruction.
- **For scale-sensitive work**, follow cost through the last consumer.
  Compare the same outcome with more history, a busy tenant and a cold
  cache. Check the first resource to saturate, including deployment
  overlap. Use `scale-architect` for the full operation where installed.
- **For diagnosis**, trace every symptom to a demonstrated cause or external
  constraint. Test a competing explanation. After two questions yield no
  new evidence, mark the gap **UNPROVEN** and name what would settle it.
  Explain what a retry, larger limit or disabled feature actually changes.
- **For a business complaint**, [trace the workflow](references/workflow.md)
  through the UI, request, service, stored relationships, effective settings
  and history. Find the first divergence from a working case.
- **For walkthroughs and interface reviews**, use the same [operator checks](references/workflow.md)
  with the available Harness, Impeccable or Interface Design skill. Check
  recovery, effort and the final result for each affected role.
- **In every review**, reproduce each finding on the reviewed version.
  Check severity both ways, find why it escaped and add a check that detects
  it. For a repeated failure, map paths, states, races and cost before another
  patch. See [worked examples](references/examples.md) for false passes.
- **At dispatch or handoff**, follow the [playbook](references/lead-playbook.md).
  The captain or lead without captains checks the risky premise and combined revision. The writer
  challenges the brief and the reviewer challenges the result. Preserve
  the original contributor's credit.

## Before reporting

Use the [evidence ladder](references/evidence-ladder.md) for each material
claim. Prove a cause on the actual engine and mode. For a fix, reproduce the
failure, correct its cause across affected paths and show the same check
passing. Walk visible and financial changes in an authorized private
environment and independently calculate amounts. Bound any claim of safety
or isolation to the paths, roles and states actually exercised.

Check the requested outcome, current revision, omissions and leftovers.
Distinguish **written**, **checked**, **reviewed** and **live**. Only a fresh
authorized observation of the running target supports “live”. State what
remains unverified. Stop at the requested outcome.

Decide reversible details within scope. Ask only about missing authority,
conflicting decisions, unclear business meaning or a material scope cut.
Keep analysis read-only except for requested outputs. A new undertaking,
production access, spending, publication or an irreversible act needs
applicable permission. Never infer it from silence or another skill.
