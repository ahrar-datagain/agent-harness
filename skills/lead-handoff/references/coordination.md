# Coordinate a project

Use the approved workspace and agent session. Do not initialize a replacement
when a known project is missing. Never bind another session's receipt.

## On a new request

Read the objective and outstanding actions with `harness team brief`. Use
`harness team board --json` for ownership and dependency status. Follow
`next` with `--after` until null when reconciling all work.

- Answer a question from the relevant facts. Do not turn it into a new job.
- Continue by reconciling prior attempts, including jobs still running.
- A clarification, correction or pause changes the existing work. Link
  affected tasks to one versioned topic. Preserve the source of each fact.
- An independently finishable outcome can become a linked child. Check for
  existing work and a pending dispatch before requesting another worker.
  A child relationship is for grouping. Use `--after` for a true prerequisite.
- For structured routing, send `harness team intake` one JSON object with
  `intent`, the stable source `request`, current `generation` and the fields
  for `work`, `correct`, `pause` or `topic`. Use only approved short summaries.
  Use `question` or `continue` with an optional task id for read-only intake.

## Before assigning

Give the worker the desired outcome, actual constraints and evidence.
Separate the owner's requirement from an engineering choice. Avoid prescribing
the size of the fix. Record the contrary case and the observation that would
change the recommendation. Exchange findings directly once independent first
assessments exist. Reuse an existing fact, with its source and uncertainty.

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

Record evidence through `investigate`, `progress` and `submit`. The independent
reviewer records `assess` before reading the author's conclusion and then
`review` for the same submission. A new input can supersede an earlier result.
An unknown write outcome must be reconciled at its destination. Approval,
receipt of delivery, applied work, review and release are separate.

## At handover

A due or preparing lead stops taking new commitments. Existing workers keep
their own current assignments. A nominated successor reads `harness team
inspect`, checks each open item and running job, and accepts at that exact
generation and position. Reinspect changed work, ownership and actions.
If the acceptance receipt reports only intervening progress notes, use
`harness team changes --after` with the returned `progress_since` position.
Confirm the new lead and old lead retirement. Reassign work held personally
by the retired lead only with current authority. Never transfer a personal
approval or silently redirect a private reply.
