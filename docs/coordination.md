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

## Route work once

Assume a new example project at generation 1 and the worker and reviewer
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

Other intake intents are `continue`, `correction`, `clarification`, `hold`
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
A project may waive independent review for
work where its rules permit that choice. The result then says reported.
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

For a separate export, redirect `harness team board --html`
to a new private file outside any repository with a restrictive umask.
For a human at the terminal, `harness team --operator board --html`
allows that output redirect while input and diagnostics remain interactive.
It is an offline snapshot. Search by task, participant, input or ticket,
filter the queue and follow links between tasks. Back returns to the
original selection with filters intact. Expand the policy summary to
check delivery coverage and unresolved actions before a handover.
Regenerate after a change.
It makes no remote requests. A previously exported file cannot be revoked.

The CLI pages by stable positions. Follow `next` with `--after` on boards
and task history. For changes, continue with the returned `position` and
the first page's `through` until `more` is false, including empty pages.
The limit counts source events. One event can affect multiple tasks.
Read and acknowledge the inbox page with `inbox --ack`. An interrupted
read can always be recovered with `changes`. Check the current task before
acting, even after reading a notice.

## Lead terms and project settings

Run `harness team --operator configure` to change the term, routing,
successor, model choice, simultaneous pending launches, independent review
and active delivery. Changes use the project position displayed on read.
A stale configuration form cannot overwrite a newer decision.
`harness team --operator settings --help` shows individual controls.
Choose the exact model and provider instance offered by the host.
Use `--model-options` with a JSON object of supported strings and booleans.
A changed provider, model, options, routing or budget invalidates an
unconsumed launch packet. Confirm the original attempt at the host before
releasing the reservation. Only a fresh authorization allows another start.

The default term is 24 hours from appointment. A provider restart or
compaction never resets it. At expiry the next covered action holds new
lead commitments. It does not kill a running job, automatically assign
another person or wake a settled thread. An operator can name a successor
before expiry. A lead can initiate an early transfer to that nominee with
`handover`. If no successor is available, the project reports the hold.
An operator can explicitly `extend` the term with a reason.

1. The successor runs `harness team inspect` and reconciles pending jobs,
   claims, unfinished reviews, scope changes and personal permissions.
2. Run `harness team accept --generation N --position P` as that successor.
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

Use `prepare` with a stable action and exact target. The operator reads
the proposal on the current task and approves that exact effect using
`--operator approve`. The worker runs `begin` with the effect ID before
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

The first command is a preview. Review the profiles and mode, then repeat
the same add command with the printed `--apply-sha256` value to install.
List additional nested repository roots with repeated `--include-root`.
Each command is pinned to the reviewed policy and runtime. Re-preview after
a change. Sync only repairs a previously approved setup. Review Codex trust
in its native interface if requested. Do not edit trust records by hand.

- Notify mode injects a short context hint on session start and relevant
  provider events. Claude Code and Codex also use prompt and post-tool
  events. Antigravity uses the next pre-invocation event. The hook never
  stores the raw prompt or command.
- Use `--context summary` in the preview and approval only if those providers
  may receive the selected task's current objective, inputs, due date and
  progress. The default `signals` mode sends task and status hints. Oversized
  summaries prompt a full read, without including partial facts. Neither
  mode streams chats or private reasoning.
- Guard mode additionally holds covered writes before a current assignment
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
  An explicit delivery window returns exit 3 for remaining pages or if
  any target remains queued, deferred or uncertain. Follow `more` to
  drain fresh changes. For `pending`, reconcile the retained receipts.
  Never busy-loop an unavailable recipient. A committed task update keeps its own success
  receipt even if the notification fails. Check delivery separately.

Provider sessions may cache registrations. A successful local mode change
or removal records the previous pin, so the matching old command can
respect that transition. Reload the provider to receive new notices or
changed commands. A missing or corrupt policy without a removal receipt
holds covered writes. Inspection and `harness hooks team status` remain
available. Remove overlapping registrations in reverse installation order
for an exact restoration. Otherwise some providers retain empty slots to
preserve the positions of unrelated trusted handlers.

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
