# Coordinate a project across agents

Use `harness team` to keep one current view of work while agents change
providers, receive corrections or pass responsibility to a successor. Agents
on the same host and OS account share private state. A task records a goal,
completion criteria, an owner, optional independent reviewer, inputs, resource
claims and evidence. A ticket can still be the authoritative assignment.

## Start in the intended workspace

Run the commands from the project directory with the installed CLI. For a
source checkout use the absolute path to its `.venv/bin/harness`. Use a
trusted checkout and interpreter. Global options precede the subcommand.

```sh
harness team identity
harness team init --name "Example release"
harness team board
harness team brief
```

The current session becomes the first lead. Use `--workspace /work/example`
before the subcommand to select another approved root explicitly. The CLI
looks up the nearest enrolled parent by default. To avoid a second history,
inspect the existing root before enrolling a nested repository. Initialization
creates a local project only. It never writes to the repository or contacts a
provider. A missing or unreadable project must be reconciled before resuming.

A T3 session normally keeps its identity across a model change in the same thread.
Identifiable native child agents have separate identities. An Antigravity
conversation with no matching root marker gets a separate identity to
avoid inheriting the parent’s permissions. When a top-level provider
event confirms the same conversation and root, the CLI and the hook
can share that T3 identity again. Only a digest of that association is kept.
Each participant
runs `harness team identity` and gives the lead its opaque value. A lead
can also derive a T3 identity with `harness team identity --thread THREAD`.
Check the actual project and session before binding it. In a separate
interactive terminal with no agent markers, use `harness team --operator`
before commands that require operator control. For example, an operator
can initialize a project with an explicit `--lead ID`.

Older stable projects retain their assignments and upgrade on the first
successful local change. If a development preview asks for an upgrade,
the existing lead can run `harness team upgrade`. It rebuilds the open-work
index and keeps the original event positions. Check the same assignment
afterwards. Do not initialize a new project to bypass a version warning.

## Protect a requested outcome

On return run `harness team catch-up`, `harness team deadlines` and
`harness team inbox`. The first two report the visible page at the current
position. Pass that position back as `--position` to detect a changed project
between pages. Use the returned `next` as `--after` for catch-up and as
`--cursor` for deadlines or impact, including after an empty page.

Use `plan` for a new commitment and `protect` to adopt a basic assignment at
its current version. A plan preserves the original objective, acceptance
test and source. Only an interactive operator may replace these criteria,
remove required dependencies or cancel the plan. A lead can propose a
change, add a prerequisite or pause an unsafe attempt. Keep the source
reference short enough to follow back to the real instruction.

For example, the lead wants to know whether a tested release reaches the
last required workload in under ten minutes. The time starts at the source
push. Start a protected assignment with separate writer and reviewer
identities. Replace all example versions and times with the ones observed.

```sh
harness team plan release --generation 1 --source request-12 \
  --workflow delivery --owner "$writer" --reviewer "$reviewer" \
  --objective "Serve the tested revision on the QA system" \
  --done-when "The final required workload serves it less than ten minutes after push" \
  --metric '{"name":"Time to serving","unit":"seconds","rule":"below","target":600,"from":"push","to":"serving"}'
harness team requirements delivery
```

In the assigned session, investigate from the evidence before comparing
earlier interpretations. For a first version of 2 the writer might run

```sh
harness team refresh release
harness team investigate release --generation 1 --version 2 --exposure fresh \
  --note "Queued work could dominate the delay" --evidence timeline-1 \
  --trace '{"producer":"push","consumer":"worker","test":"compare queue time with actual processing"}' \
  --counterexample "The worker may be busy compressing a backup" \
  --reconsider "CPU usage and upload timestamps cover the delay"
harness team apply release --generation 1 --version 2 --stance revise \
  --note "Measure compression on a representative backup" --evidence sample-2
harness team check release --version 2
```

The original finding survives later progress. Declare `informed` when you
already saw advice. Harness can withhold proposed solutions and check known
prior exposure in this project. It cannot establish what someone learned
elsewhere. A current or former nominee with access during this assignment,
a lead, a prior contributor to the discussion or someone who examined an
objection must declare an informed view. A constraint needs an observation
and a condition for revisiting it. A provider preference or elapsed time
supplies no release authority.

Keep the stage explicit. `progress` accepts `--stage` with `--revision`
and `--evidence`. The available stages are prototype, source, tested,
integrated, deployed, observed and certified. Each describes a reported
milestone. A timed delivery requires a separate observation.

```sh
harness team measure release --generation 1 --version 2 --revision build-7 \
  --environment QA --evidence trace-7 \
  --timing '{"from":{"event":"push","at":"2030-01-02T09:00:00Z","source":"push-7"},"to":{"event":"serving","at":"2030-01-02T09:09:25Z","source":"last-worker-7"}}'
```

The clock uses both offset-aware timestamps, with up to six fractional
digits. Timed units are microseconds, milliseconds, seconds, minutes and
hours. Optional `spans` have a name, source and timestamps in `from` and
`to`. Overlaps count once. Uncovered time remains visible. Compare like
workloads. A workflow creation timestamp may only approximate an actual
push. Record a proxy honestly and keep the original measurement open.

Misses stay in history. On a pass, use the returned position as
`$measurement`. The environment, input version, revision and latest
measurement must agree. For other metrics the proof contains the integer
`measured`. Supported comparisons are below, at_most, at_least and exact.

```sh
harness team submit release --generation 1 --version 2 --measurement "$measurement" \
  --result "All required workloads serve build-7" --evidence trace-7 \
  --outcome-proof '{"revision":"build-7","environment":"QA","receipt":"job-7","observed":"All workloads passed","next_reader":"browser-7"}'
```

The independent reviewer records `assess` against the exact submission
with `--exposure fresh`, evidence, a first note, counterexample and
reconsideration condition. After comparing results use `review` with
the same submission, verdict, reason, `--stance retain` or `revise`,
and evidence. A reviewer already involved may return findings with
`--exposure informed`. Independent acceptance requires a fresh eligible
reviewer. Check the original source for every material claim. Strings in a
receipt cannot prove that a test ran.

### Choose the right proof

| Workflow | What a reviewer needs |
| --- | --- |
| change | Revision, regression case, observed result and next reader |
| diagnosis | Reproduction, cause, contrary test and next action under read-only access |
| delivery | Actual revision, environment, destination receipt, observation and next reader |
| journey | Persona, task, visible and persisted results, next reader, failure, retry and denial checks |
| cleanup | Read-only inventory, producer, current callers, retention and explicit next action |

Use `harness team requirements WORKFLOW` for the precise JSON fields.
Journey scores include active time and waiting in milliseconds, actions,
repeated entries and backtracks before and after the change. Label synthetic
results explicitly. Use the [operator evidence workflow](../skills/walkthrough/SKILL.md)
when the repository requires independent evidence.

### Disagreement, interruption and recovery

- Use `challenge TASK --version V --generation N` with reason, evidence and
  reconsideration condition. A separate responder uses `answer` with the
  challenge position, note and evidence. The challenger uses `resolve`
  with both `--challenge` and the exact `--reply` position, reason and
  evidence. Other open objections survive. Recheck replies after an
  input change. An operator can resolve an orphaned objection. A successor
  may resolve an inherited project objection raised by a retired lead only
  when the successor is independent of the task and the reply. A personal
  objection does not transfer with the role. Never remove a challenger to
  dispose of an unresolved finding.
- While other interpretations are hidden, `examine` records a first
  assessment and opens the questions for that actor. This makes later
  review informed. Use `history TASK` to trace evidence within your role.
- Use `return TASK` for unfinished work with reason, evidence and
  `--next-action`. Reconcile pending attempts first. A lead can reassign
  and `resume` after the hold is addressed. Silence or a stopped thread
  cannot establish that the outcome succeeded.

### Recurring cleanup

Give the role a real deadline and a separate reviewer. Use `--owner lead`
for a duty that transfers with leadership or give a specific agent identity.

```sh
harness team plan inventory --generation 1 --source maintenance-policy \
  --workflow cleanup --owner lead --reviewer "$reviewer" \
  --due 2030-01-02T12:00:00Z --cadence-hours 24 \
  --objective "Make the current checkout obvious to a new worker" \
  --done-when "Classify each copy, find its producer and check current callers"
```

Use `check TASK --version V --read-only` for cleanup and diagnosis.
They cannot acquire edit claims or authorize external actions. Keep
worktrees, local-only work and recovery evidence separate from disposal
candidates. Verify the default path a new user actually takes. Reconcile
`total = keep + uncertain + candidates` and report how to prevent recurrence.
An independent pass schedules the next review on the original cadence.
The next eligible reader sees `cleanup_due` and uses `renew` with the
current version, generation and `--last-pass` identifier. Missed intervals
do not manufacture successful reviews. No timer, worker launch or file
deletion occurs. Any disposal needs its own specific authorization.

## Route work once

The following compatibility example uses basic `work` assignments. They
remain unprotected until adopted. Assume a new example project at
generation 1 and the worker and reviewer
identities in `$writer` and `$reviewer`. Read actual positions and versions
from the command output. They advance independently of the lead generation.

```sh
harness team topic mapping --generation 1 --version 0 --origin interface \
  --source contract-1 --note "Use three workload groups"
harness team work schedule --generation 1 --objective "Schedule each group" \
  --done-when "A second attempt leaves healthy groups running" \
  --needs mapping --claims scheduler --owner "$writer" --reviewer "$reviewer"
harness team work verify --generation 1 --objective "Verify the combined rollout" \
  --done-when "A fresh worker completes the interrupted rollout" --after schedule
harness team label --generation 1 --member "$writer" --label Scheduler
```

- A parent groups related tasks. An `--after` edge waits for evidence from
  another task. A shared `--needs` topic invalidates every affected consumer
  when revised. Dependents use the newest applicable revision even if the
  delivery of a notification is late. Cyclic prerequisites are rejected.
- Use `plan --parent ID --contributes` or intake intent `slice` for work
  required to achieve a protected goal. The contributor receives the
  outcome and measurement boundaries. The parent waits for that
  contribution's independent pass. An ordinary child stays separate.
- To specify an interface exactly, use `topic --origin interface --contract`
  with a JSON object of field names and values. Each worker supplies the
  corresponding map keyed by topic in `apply --interfaces`, then a map
  such as `{"mapping":{"version":2,"receipt":"combined-run-4"}}` in
  `submit --integration`. Use `impact mapping` to see current visible
  consumers, reported application, disputes and combined-test evidence.
- Use the same claim ID for a shared function, interface, migration or file.
  A conflicting claim rolls back the entire change. Claims coordinate work.
  They do not infer ownership of every path from a shell command.
- Give the publisher of a shared fact its opaque `--editor` identity.
  Keep a human direction distinct from a proposal, decision or observation.
  Only the operator can record a direction. The person still owns the
  original decision. Avoid putting untrusted tool output into instructions.
- `--due` accepts a date through the end of its UTC day or a timestamp with
  an explicit time zone. `--ticket EX-1` requires the existing
  [ticket policy](ticket-guard.md) and its live read for the selected writer.
  Select that ticket with `harness tk refresh EX-1` first. A changed ticket
  receipt requires another task refresh. No ticket or raw conversation is
  imported, posted or assigned automatically.

For a new independent outcome, use a stable task identifier and request
identifier supplied by the host. A question and a continuation are read-only.

```sh
printf '%s\n' '{"intent":"question","id":"schedule"}' | harness team intake
printf '%s\n' '{"intent":"new","id":"inventory","parent":"schedule","objective":"Trace old copies","done_when":"Account for every copy","generation":1,"request":"request-3"}' | harness team intake
```

The `new` and `slice` intents create a protected plan. They default to
the change workflow with the request ID as source. Other intake intents
are `continue`, `correction`, `clarification`, `hold`
and `shared`. They use the fields of the corresponding `correct`, `pause`
or `topic` command. The agent classifies the request. A raw prompt cannot
execute a tool. For private inputs, `harness team record` accepts a JSON
object with `op` and the command fields instead of command-line arguments.
Field names use underscores. Repeating an identical operation key returns
its original position. A different payload under that key is refused.
Explicitly set `--request` for retries and repeated updates with identical text.

Manual routing is the default. In linked mode a ready unassigned child
returns one reserved delegation packet for the active lead. Check the
host's model capabilities, budget and permission to delegate. Submit that
packet once using the host's supported delegation tool, verify project,
parent, model and actual worker identity, and record the receipt with
`harness team bind TASK --generation N --version V --effect ID --owner WORKER --receipt REF`.
The reservation includes a stable client request ID. If transport failed,
inspect the original host action. Do not start a replacement on a timeout.
Use `dispatch` on an existing unassigned task when it becomes ready.
`assign` binds an existing agent without launching one.

### Work directly with the person who started your thread

Answer questions and show in-thread previews without a task. When someone
opens their own T3 project thread and asks you to do independent work, you
can claim it yourself. In an enrolled project, first check `harness team
refresh` for current assignments. If none covers the work, use the actual
goal, observable result and resource keys. For example, an agent preparing
a design can run the following command.

```sh
harness team take --workflow journey --claims design.registry \
  --objective 'Prepare the requested interactive registry design and guide' \
  --done-when 'A separate reader can open the approved version and follow each role'
```

The approved client verifies the running top-level thread, the current user
request and the enrolled project. The tool records a source fingerprint,
checks resource ownership and returns the selected task and version. No
lead action, pre-existing task ID or copied conversation is needed. A second
call for the same request reuses the assignment. A different scope under
the same request is refused. A conflict names the need to coordinate that
resource. A post from another agent cannot issue a personal request.

Record your own investigation and apply the inputs as usual. The result can
be submitted while an independent reviewer is still needed. That submission
stays unverified. Publication, sharing, repository access and release
authorization keep their normal controls. Use the existing assignment for
delegated work. A personal claim cannot discard a hold, active assignment
or read-only role.

### Split active work across project threads

The [scoped T3 binding](../integrations/t3-delivery/README.md) with
`--team --project-threads` adds a native route separate from the delegation
preference. Check `project_threads` in the brief. The capability is off
without this explicit installation. A later explicit manual routing decision
disables the route. Delivery of inbox messages remains a separate choice.
The host still enforces the user's permission to start new project threads.
Keep existing work in place when the request is a question, a continuation,
a correction or a change to an already owned scope.

The active lead checks `harness team roster` before taking on another outcome.
Each page maps assigned work to current T3 presence and open launches.
Use `--after` with the returned `next` and pin `--position`. Restart the read
on a changed project. A task may say `working` while its owner is no longer
confirmed active. Reconcile what was handed back before replacing anyone.
An active thread also needs an applied assignment before its work can count.

For a distinct user-authorized workstream, reuse an existing active owner
or launch the new linked plans through the [active provider procedure](../skills/lead-handoff/references/hosts/t3-code.md).
Only an active lead can request the native start. When the lead already has
work and needs to own an additional outcome personally, `--retain-reason`
records the specific reason in task history. A cleanup duty follows the
named role separately. File ownership does not narrow investigation.

For example, the following lead has two distinct approved outcomes under an
existing `release` parent. Use the actual generation and versions returned by
the commands. Leave the workers unassigned until the host proves the starts.

```sh
harness team plan memory --generation 1 --parent release --workflow diagnosis \
  --source issue-42 --objective 'Explain the memory surge' \
  --done-when 'Reproduce the trigger and test the strongest alternative'
harness team plan phase-times --generation 1 --parent release --workflow change \
  --source issue-43 --claims timeline.report --objective 'Show the full interval' \
  --done-when 'Verify queue, start and final observation against one run'
harness team split --generation 1 --request split-42-43 memory@7 phase-times@8
```

In the same lead turn, execute the returned native T3 call, once. One
thread uses `t3_thread_launch`. Its `notifyOnCompletion` wakes you only when
the first turn ends; [what stops later lies on your desk](desk.md#seen-from-outside).
A group uses `create_threads` with up to 20
entries per host call. Page additional groups under their own stable request
keys. In code mode use the tested host function to do the split and launch
together. A single ready `team intake` intent (`new` or `slice` with a
parent) can supply the native action directly under `launch`. Use `plan`
when preparing a group or recording future work without starting a thread.

The new thread runs its exact `team join` command. The project, active run,
first sender, opening assignment, revision and work boundary must match.
The client filters out other people and projects. Only the active provider
can create threads. No operator credentials, old conversations or independent
reviewer notes enter the assignment. The new worker must investigate, apply
and check. For tickets, select the current ticket first. On later assignments
use `harness team refresh` without an ID to discover work without changing
selection, then `refresh TASK`. Summary hooks also identify new assignments.
The roster returns `changed_during_probe` with the latest page if a worker
posts an update during the T3 read. New owners can be unconfirmed until a
later observation. A pending host match helps locate an original start.
Only a verified join grants a role.

Use `TASK@VERSION:reviewer` with `split` to fill an independent review seat.
The writer can keep working while the fresh reviewer joins. The writer's
version and evidence are preserved. For an unfinished task, record the old
owner's evidence and next step with `team return`. The current lead can
then use `TASK@VERSION:replace`. A returned or retired worker's claims move
in the new assignment transaction. Never infer a handback from silence.
After a verified failure or absence, use `team finish` for that single
effect with its actual receipt. Split the still-unowned task under a new
request only after reconciliation. Do not retry successfully started slots.

If a host returns only part of the batch, loses a reply or the lead changes,
check the original starts and the team roster. Joined workers retain their
individual receipts. Pending workers stay unassigned. Avoid starting any
replacement until the original attempt is accounted for. An exact replay
returns the original effects without an executable second request. A stale
or cancelled assignment cannot be claimed by an old thread. This workflow
does not transfer release authority or start a background listener.

## Continue and challenge the work

The worker reads the current version and records what it will do differently.
In the fresh example above, the first schedule revision is 3.

```sh
harness team refresh schedule
harness team apply schedule --generation 1 --version 3 --note "Use the shared mapping"
harness team investigate schedule --generation 1 --version 3 \
  --note "The second attempt selected the completed group" --evidence check-2 \
  --counterexample "The first result might have been stale" \
  --reconsider "A fresh read excludes the completed group"
harness team submit schedule --generation 1 --version 3 \
  --result "Only the unfinished group ran" --evidence check-3 \
  --counts '{"total":3,"passed":3,"failed":0,"errors":0,"skipped":0}'
```

Use `progress` for a summary, `dispute` for a conflicting assumption and
`history TASK` to inspect prior updates. Reading does not apply the change.
Applying does not verify a result. Optional test counts must reconcile and
all tests must pass. Evidence references are reported by participants. The
reviewer must inspect the original results.

A reviewer opens `brief TASK` and sees the goal and evidence before the
author's conclusion. Use the actual submitted position as `$submission`.

```sh
harness team assess schedule --generation 1 --version 3 --submission "$submission" \
  --note "Exercised a lost response" --counterexample "Two workers finish together" \
  --reconsider "A duplicate receipt would invalidate this"
harness team brief schedule
harness team review schedule --generation 1 --version 3 --submission "$submission" \
  --verdict pass --reason "The destination recorded one completion"
```

A former writer cannot review their own task. A failed review requires
refresh and fresh evidence. The finding and counterexample stay with the
rework through corrections and reassignment until another submission.
To change only the reviewer, keep the same owner and include
`--previous-reviewer` with the prior reviewer's identity on `assign`.
The writer keeps their revision and the new reviewer sees the existing
submission. A retired reviewer can be replaced while work continues.
The writer can submit evidence before a reviewer is named. The board
shows `awaiting_reviewer` until the seat is filled. A reviewer who starts
later receives the same version and submission, with the author's conclusion
hidden until the reviewer records a first assessment. Neither a missing
reviewer nor an in-flight reviewer launch can produce an approval, free
the claims or satisfy a prerequisite.
A project may waive independent review for basic
work where its rules permit that choice. The result then says reported.
Assign a reviewer before relying on it as a prerequisite.
Release authorization stays separate. Use `release` after completion to
free resource claims. Reclaim them before revising that work.

## See the graph and current context

```sh
harness team board --json
harness team brief schedule
harness team inbox
harness team inbox --ack
harness team changes --after 0 --limit 50
```

Use `harness team board --save` to print the path of a private interactive
snapshot. A later save by the same participant replaces it. The report
includes the time zone, unresolved work and delivery gaps. An open task
and an inbox acknowledgement describe different actions. Local hooks
can restore a current brief even when direct T3 delivery is off.

The board counts a task as open until it is cancelled or its independent
verification is current. A scheduled review, a hold and a self-report
still count. A change to a watched input reopens its consumers, including
those that depend on it through another task. The stored completion mark
can stay set while a retired input edition makes the task active again.
The brief, handoff, assignments and deadlines use that same result.
The relay considers retired editions and still checks the current role.
Access to history alone does not qualify someone for a notice.

In conflict mode, reopening a watched result does not immediately
reactivate its old path claims. They count again when the current owner
refreshes beyond the last proof. A reviewer's refresh does not count.
For a reopened task, the lead can coordinate with its owner and clear
all claims by revising the task with
`harness team correct TASK --generation G --version V --reason REASON --claims`.
Leave the final list empty. This changes the task version and keeps the
work open. Use `release` for completed work.

A new session waits at most 15 seconds for its summary. The other hooks of
Radar, scale and compaction have 5. Git gets half of the 15. A repository that
it does not answer for is named as `not read`, and everything else is said.
`harness brief` looks again. Hooks that an older build registered keep their 5
seconds until [they are refreshed](release-check.md#refresh-installed-hooks).

Automatic summaries have a per-workspace setting, `session_step_budget`.
The default allowance is 1,200,000 units. Each sampled SQLite step and
each fetched byte costs one unit. The team count and the separate
`harness task` summary each get the configured allowance. The optional
team hook shares one allowance across its matching policies, using the
smallest applicable setting. At the limit, look for “Team board: open
count not computed” or the corresponding task or notice message. Other
workspace warnings remain visible. A stopped notice leaves the inbox
and hint position alone. Use `harness brief` for the full count or
`harness team catch-up` for your work. Explicit reads use no such limit.

Use `harness doctor --workspace PATH` to measure current summary costs.
It warns at 80%. To change the allowance for that workspace, run
`harness radar config --workspace PATH --session-step-budget N` with a
positive integer. More distinct decision records can cost much more than
the same number of tasks sharing one decision. A larger allowance can
make session starts slower.

“Team board open count unavailable” means a read failed, for example
because the ledger layout is unsupported. Do not treat it as zero.
`team_graph_cycle` means prerequisites form a cycle. `team_graph_missing`
means an input task or required task event is missing. Have the lead
inspect the affected graph. Only readers with access to the full board
receive the task identifiers in these errors.

For the separate `harness task` list, every status except `done` counts
as open. Ready work is the subset awaiting a start with all dependencies
done. A blocked or in-progress task counts as open without being ready.

For a separate export, redirect `harness team board --html`
to a new private file outside any repository with a restrictive umask.
For a human at the terminal, `harness team --operator board --html`
allows that output redirect while input and diagnostics remain interactive.
It is an offline snapshot. Search by task, participant, input or ticket,
filter the queue and follow links between tasks. Back returns to the
original selection with filters intact. Expand the policy summary to
check delivery coverage and unresolved actions before a handover.
Regenerate after a change. Snapshots show open items by default.
Add `--include-closed` for the complete history of verified and cancelled
work. This explicit export can be large. Prefer paged reads for routine checks.
It makes no remote requests. A previously exported file cannot be revoked.

The CLI pages by stable positions. Follow `next` with `--after` on boards
and task history. For changes, continue with the returned `position` and
the first page's `through` until `more` is false, including empty pages.
The limit counts source events. One event can affect multiple tasks.
Read and acknowledge the inbox page with `inbox --ack`. An interrupted
read can always be recovered with `changes`. Check the current task before
acting, even after reading a notice.

## Lead terms and project settings

An active lead can update settings directly (`harness team settings --help`),
register a verified standby (`harness team standby --thread THREAD`),
initiate a `handover`, refresh an expired term (`check-in` or `extend`),
and `approve` effects without requiring an external `--operator` terminal.
Use `harness team --operator configure` or `harness team --operator settings`
when an operator explicitly overrides configuration, rotates generation with
`--operator extend`, or updates settings out of band. Changes use the project
position displayed on read so a stale configuration form cannot overwrite a
newer decision. Choose the exact model and provider instance offered by the
host, and use `--model-options` with a JSON object of supported strings and
booleans. A changed provider, model, options, routing or budget invalidates an
unconsumed launch packet. Confirm the original attempt at the host before
releasing the reservation. Only a fresh authorization allows another start.

The default review term is 24 hours from appointment. A provider restart or
compaction never resets it. Reaching the review date (`transfer_due`) does
**not** freeze ongoing work or block lead commitments, and never requires
asking the owner to open a terminal for `--operator extend`. When the review
window elapses while the incumbent remains active, `harness team check-in`
refreshes the review window at the same generation while preserving open jobs,
claims, approvals and any verified standby. Only an explicit in-flight
`handover` (`state=preparing`) holds new outgoing-lead commitments until the
nominated successor completes `inspect` and `accept`. An operator can still
run `--operator extend` explicitly to advance generation with a reason.
By default the next covered provider event warns one hour before a lead or
task deadline. Use `settings --notice-hours` to adjust the warning. Overdue
tasks name the lead as escalation contact. A dormant provider needs an
external event before it can display a new warning.

1. The successor runs `harness team inspect` and reconciles pending jobs,
   claims, unfinished reviews, scope changes and personal permissions.
2. Run `harness team accept --generation N --position P` as that successor.
   When `transfer.confirmation_required` is true, also pass `--cut` with
   the inspected digest, `--note` with your own next checks and
   `--counterexample` with an assumption to challenge. Never repeat a
   running action just to renew its receipt.
   Changes to ownership, evidence, assignments, settings or jobs since
   inspection require another read. Ordinary progress alone can proceed.
   When the receipt contains `progress_since`, use that position with
   `changes --after` to catch up on those notes. Exactly one
   acceptance can advance the generation. The old lead loses write
   authority. Reassign work it personally held after resolving pending
   effects. Other workers keep their valid assignments.
3. Check the current generation. Read any late results as evidence for
   their original version. Keep private decisions with the original
   requester. Changing coordination roles never transfers credentials,
   personal permissions, ticket ownership or host-level thread controls.

## External actions

Use `prepare` with a stable action and exact target. The lead or operator reads
the proposal on the current task and approves that exact effect using `approve`
(or `--operator approve`). The worker runs `begin` with the effect ID before
submitting the operation once through its approved destination. Only the
first reservation supplies the action. The destination must enforce its
own current permission, version and idempotency key. A reservation is a
coordination record and executes no external command.

While an effect is pending, new work waits. After a lost response check the
destination by the original identity. Record the observed outcome using
`finish` and a receipt reference. Mark absent only if the destination
confirms no effect. If unknown, keep it pending. Use `withdraw` only for
proposals or approvals that have not started. Neither a notification nor a
successful review authorizes a live write.

## Provider hooks

```sh
harness hooks team add --workspace /work/example --mode notify
harness hooks team status --workspace /work/example
harness hooks team remove --workspace /work/example --apply
```

Hooks are strictly opt-in and respect explicit removal. The first command is
a preview. Review the profiles and mode (`notify` by default; optional
`conflict` or `guard` only when explicitly requested), then repeat the same
add command with the printed `--apply-sha256` value to install.
List additional nested repository roots with repeated `--include-root`.
The provider registration installs one immutable global dispatcher per active
event (`agent-harness-team-v1-global-*`) so adding projects, switching modes,
or updating the local policy never rotates the registered command string.
In the default advisory-only `notify` mode, `PreToolUse` is not registered at
all — only non-blocking context hooks (`SessionStart`, `UserPromptSubmit`,
`PostToolUse`, and `PreInvocation`) are installed, and downgrading or removing
the last `conflict`/`guard` workspace cleanly vacates `PreToolUse`. Review
Codex trust in its native `/hooks` interface once for those entries if
requested. Do not edit trust records by hand.

- `conflict` mode scopes `PreToolUse` intervention to real conflicts and
  safety boundaries: it blocks overlapping path/resource claims (naming the
  holding task, owner and peer thread to steer), superseded/paused/challenged
  or read-only tasks, retired leads, unreserved launches and unauthorized
  native children. Unclaimed file edits auto-claim their relative path;
  outside-workspace scratch files, questions, previews, web search,
  browser/device tools and independent follow-up work while an earlier task
  awaits a reviewer proceed without ceremony.
- `notify` mode injects a short context hint on session start and relevant
  provider events. Claude Code and Codex also use prompt and post-tool
  events. Antigravity uses the next pre-invocation event. The hook never
  stores the raw prompt or command.
- Use `--context summary` in the preview and approval only if those providers
  may receive the selected task's current objective, inputs, due date and
  progress. The default `signals` mode sends task and status hints. Oversized
  summaries prompt a full read, without including partial facts. Neither
  mode streams chats or private reasoning.
- Questions and inline previews remain available without an assignment.
  Guard mode holds covered writes before a current assignment
  and `apply`, on a changed dependency or ticket, at a lead handover, and
  during an unresolved action. It lets agents inspect work and call the
  coordination CLI. A host-exposed delegation must match the pending packet
  exactly. Destination projects check their own assignment for explicit
  paths, patch moves and visible working directories, even if the session
  started under a different policy. A removed policy cannot authorize a
  new project. Only a selected writer carries a guard outside a working
  root. A reassignment clears the old selection. Use a separate session
  for a different starting project.
  Shell expansion, remote paths and tools without visible target metadata
  require their own checks. Review any overlapping native hooks.
  Keep release work in a separate, current integration assignment.
  A submitted, verified or closed task cannot authorize a release.
  The lead can inspect host status and steer an active member even when
  the lead has no open implementation task. Existing release approvals
  and host permissions still apply.
- For near-real-time notices, first approve a [local T3 delivery client](../integrations/t3-delivery/README.md)
  for this workspace with the installer's `--team` option. Initialize
  the workspace with its exact `--host-project` first. Opt in
  through operator settings and have each verified T3 participant run
  `harness team connect`. A successful change then attempts a bounded
  delivery window. `harness team deliver` drains further windows.
  `harness team receipts` shows the processing and acknowledgement positions.
  A queue receipt remains pending. A lost response stays uncertain until
  the receiver catches up. The client never launches an idle recipient.
  Ready notices for the lead, the successor and owners or reviewers of
  unfinished work go first. If their threads are idle, the relay retries.
  Topic editors and people whose work has reopened still receive relevant
  reminders, but the relay drops an idle reminder unless the person also
  has one of those priority roles. Uncertain attempts remain pending.
  An explicit delivery window returns exit 3 for remaining pages or if
  any target remains queued, deferred or uncertain. Follow `more` to
  drain fresh changes. For `pending`, reconcile the retained receipts.
  Never busy-loop an unavailable recipient. A committed task update keeps its own success
  receipt even if the notification fails. Check delivery separately.
  If an older relay passed over a change during an update, the recipient's
  next team hook can still show it. The hook tracks its own position.
  Use `harness team inbox` or `harness team catch-up` for an explicit
  read. Delivery does not replay earlier windows.

Provider sessions may cache registrations. A successful local mode change
or removal records the previous pin, so the matching old command can
respect that transition. Reload the provider to receive new notices or
changed commands. A missing or corrupt policy without a removal receipt
holds covered writes. Inspection and `harness hooks team status` remain
available. Remove overlapping registrations in reverse installation order
for an exact restoration. Otherwise some providers retain empty slots to
preserve the positions of unrelated trusted handlers.

## Continuity, standby and credentials

- **Unattended deadlines never freeze work.** When a 24-hour review term
  elapses while the incumbent remains active, `harness team check-in`
  refreshes the review window at the same generation while preserving open
  jobs, claims, assignments and any verified standby. Backward system clock
  jumps record `clock_drift` and use monotonic timestamps instead of halting
  writes.
- **Verified standby without premature authority.** Register a non-executing
  standby with `harness team standby --thread THREAD` (or `--actor ID`,
  `--clear`). With an active T3 binding, Harness verifies the candidate
  read-only without waking it and transfers zero release authority until the
  standby explicitly completes `inspect` and `accept`. Concurrent worker
  progress and submissions between `inspect` and `accept` do not invalidate
  an orderly transfer. Run `harness team status` for a compact overview of
  generation, standby, claims and pending deliveries.
- **Scoped credential vault (`harness creds`).** Store user-supplied secrets
  once via approved OS keyring backends (`macos-keychain`, `secret-service`),
  authenticated `openssl-sealed` storage (`0600` key and blobs), or external
  vault URI references (`--ref`). Secret bytes are never printed to stdout or
  stored in metadata, and `harness creds exec` injects them via an ephemeral
  `0600` file shredded on exit. Harness-managed entries inactive for 90 days
  are pruned automatically on access without touching unrelated credentials.
  What a person gives for all agents and machines belongs into [the vault](vault.md).

## Boundaries and storage

State is local to the current account and canonical workspace. Private files
live under `$XDG_STATE_HOME/agent-harness/teams`, normally
`~/.local/state/agent-harness/teams`. An event and its state changes commit
together. The existing decision history has a separate schema and remains
intact. For formal local evidence, initialize with both opaque `--tenant`
and `--project-key` values and supply exact decision version references in
`--pins`. Missing or superseded evidence holds the task.

Use a single trusted coordinator on the agent host. Other devices can use
the same host or [authorized private records](work-records.md) for a
handoff. Never copy a writable database between hosts to choose a leader.
Session markers and an interactive terminal help prevent mistakes. They
cannot authenticate a human or defend against someone with the same OS
account. Tool guards depend on provider coverage and cannot stop a command
already in flight or an unhooked terminal. Keep deployment checks, application
authorization and destination-side concurrency controls in force. No automatic
chat capture, active provider enrollment or publication is required.
