# Coordinate a project

Use the approved workspace and agent session. Do not initialize a replacement
when a known project is missing. Never bind another session's receipt.

## On a new request

Use `harness team refresh` without an ID to discover personal assignments
without changing the current selection on versions with `team roster`.
Read the objective and outstanding actions with `harness team brief`. Use
`harness team board --json` for ownership and dependency status. Follow
`next` with `--after` until null when reconciling all work.

On versions with `harness team plan`, use it for a new commitment and
`protect` for an existing basic assignment. Preserve the request reference,
role, observable end state and exact start and finish of any target. A local
prototype, merged change, live deployment and verified user outcome are
different milestones. Name each with its revision and actual evidence.
When priorities change, preserve unresolved work with `team return`,
its owner, evidence and next action.

- Answer a question from the relevant facts. Do not turn it into a new job.
- In a user-created project thread with an independent request and no active
  assignment, use `harness team take --objective GOAL --done-when PROOF --claims RESOURCE`
  on versions with `take`. Add `--workflow journey` for a UX task or
  `--workflow diagnosis` without any claims for read-only analysis.
  The agent owns this step. Do not ask the user to find an ID or contact a
  lead. Coordinate an actual collision directly with the resource owner.
  Keep the original boundaries for publication, sharing and repository work.
- Continue by reconciling prior attempts, including jobs still running.
- A clarification, correction or pause changes the existing work. Link
  affected tasks to one versioned topic. Preserve the source of each fact.
- For a distinct outcome, create a linked plan and check for
  existing work and a pending dispatch before requesting another worker.
  A child relationship is for grouping. Use `--after` for a true prerequisite.
  Use the `slice` intent only when the parent must wait for this contribution.
  It carries the parent's acceptance test and measurement boundaries.
- When authorized to start new project threads, use `team roster` to
  reconcile real ownership, then follow the native T3 route. If a separate
  task truly needs the same lead, record why using `--retain-reason`.
  Correct the assigned claims before steering a wider scope. Preserve
  material findings, current evidence and open questions in the project
  before sending a steer. Check that the recipient applied the revision.
- For structured routing, send `harness team intake` one JSON object with
  `intent`, the stable source `request`, current `generation` and the fields
  for `plan`, `correct`, `pause` or `topic`. Use only approved short summaries.
  Use `question` or `continue` with an optional task id for read-only intake.

## Before assigning

Give the worker the desired outcome, actual constraints and evidence.
Separate the owner's requirement from an engineering choice. Avoid prescribing
the size of the fix. Record the contrary case and the observation that would
change the recommendation. Exchange findings directly once independent first
assessments exist. Reuse an existing fact, with its source and uncertainty.
Ask what must remain true for the user, what produces the result, who
reads it next and how to disprove an attractive explanation. Give the
investigator room to recommend retirement, a local change or a redesign.
An edit boundary coordinates writers. It cannot settle the technical finding.

A reservation and a host launch are separate steps. Follow the
[host rules](hosts/t3-code.md) and check the exact worker before binding.
An uncertain launch stays unresolved until you verify it at the host.

## While working

Read updates with `harness team inbox`. Acknowledge the received page with
`harness team inbox --ack` and continue while `more` is true. Read a linked
ticket with `harness tk refresh ISSUE` in the assigned session. Select the
current task with `harness team refresh TASK`. Review the actual inputs and
their sources. Use `apply` to record what changed or `dispute` to hold work
and challenge an assumption. Do not infer approval from a message or receipt.

For a protected task use `harness team requirements WORKFLOW`. Record
`investigate` with producer, consumer, decisive test and exposure before
`apply`. State whether you retained or revised the earlier assessment and
cite the evidence. Keep informed feedback separate from an independent vote.
Use `challenge`, `answer` and `resolve` for objections that must survive a
lead change. An assigned reviewer can `examine` an open objection after
recording a first view. Their later critique counts as informed.

Publish a changed shared interface once. Check `harness team impact TOPIC`
for affected peers and combined proof. Follow every cursor, including
empty pages. Escalate missed deadlines with the outstanding check. Verify
the current relay status with `receipts` when authorized. If it is off,
use approved direct contact and the inbox. Never assume a thread was reached.
When comparing local ticket links with current work, use `harness tk coverage
PROJECT --team` in the same workspace. A local reference grants no access.

Use the read-only `cleanup` workflow for recurring inventory. Check the
canonical location from a fresh session, producers, active and historical
callers, protected evidence, uncommitted material and recurrence. Require
counts and a separate reviewer. Use `renew` on a due cycle. No automatic
deletions, including worktrees and candidate duplicates.

Record evidence through `investigate`, `progress` and `submit`. The independent
reviewer records `assess` before reading the author's conclusion and then
`review` for the same submission. Submit once even if the seat is vacant.
`awaiting_reviewer` preserves the evidence and keeps acceptance open. A new
input can supersede an earlier result.
An unknown write outcome must be reconciled at its destination. Approval,
receipt of delivery, applied work, review and release are separate.

## At handover

A due or preparing lead stops taking new commitments. Existing workers keep
their own current assignments. A nominated successor reads `harness team
inspect`, checks each open item and running job, and accepts at that exact
generation and position. Reinspect changed work, ownership and actions.
When the transfer requires a cut, supply the inspected `--cut` together
with your own `--note` and `--counterexample`. Continue observing the same
job IDs. Check role-owned cleanup duties and outstanding disagreements.
If the acceptance receipt reports only intervening progress notes, use
`harness team changes --after` with the returned `progress_since` position.
Confirm the new lead and old lead retirement. Reassign work held personally
by the retired lead only with current authority. Never transfer a personal
approval or silently redirect a private reply.
