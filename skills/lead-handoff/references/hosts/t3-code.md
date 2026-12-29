# Lead transitions in T3 Code

The active project lead with captains sends owner wishes and corrections
straight to the responsible captain. For a subject nobody owns, assign a
captain and send the owner's words immediately. Only the captain manages
that subject's workers and providers. Without captains the project lead
keeps those duties.

- Check `t3_thread_list` for the named project, including relevant running
  work and settled predecessors. Follow the returned cursor. Use
  `t3_thread_read` in messages mode for the supplied thread and specific
  evidence. Exclude inherited duplicates. Never gather private reasoning.
  Reading a child result can mark it delivered. Use the authorized parent's
  existing task records first.
- Check the active run, parent, target, pending work and latest assignment.
  A status label alone cannot establish delegation or ownership. Follow
  the returned next step for a running delegate. Do not poll, wake a settled
  thread or start a replacement to obtain a status.
- Send only authorized handoff messages. For a running recipient, use
  `t3_thread_send` with `mode="steer"`. Verify delivery and the correct run.
  If queued, recheck and use `t3_queue` with `action="promote_to_steer"`
  and both run IDs where supported. Never do that if the thread has changed
  its provider or model since: `t3_thread_read` shows both for the thread and
  for each of its `recentRuns`. T3 can keep the old ones with a queued message
  and take the thread back to them. Never restart a run or resend blindly.
  Use `auto` only for an authorized idle recipient. Read-only children
  receive direction through their active parent.
- If an authorized cancellation is necessary, use `task_cancel` on the task
  ID. Report consequences for dependents first. Use `t3_thread_organize`
  to settle a thread only when requested. A request to move this same
  thread to a different machine uses `t3_thread_handoff` and does not
  appoint a new lead.
- Retain the host's exact `link` when referring to a thread in a reply.
  Keep a pending transfer pending until both acceptance and ownership are
  confirmed. Delivery alone establishes neither.

## Assigning a new subject in a project with captains

The project lead can give the subject to an existing captain or start a
new captain when authorized. Honor the owner's project choice of provider
and include the original request in the first message. Leave the analysis
and writer assignments to that captain.

## Children and new threads within a subject

A piece of your own work goes to a child with `delegate_task`. A separate
outcome, or anything the user will talk to, is a thread of its own with
`t3_thread_launch`, several at once with `create_threads`, and only when the
user has asked for threads. A question, correction or continuation goes to the
thread that has the work. Do not start workers from raw messages, a count or
a timer.

1. Run `harness work place "WHAT IT IS ABOUT" --files PATHS`. It says who
   already has it, which machine has room, and prints the call. Reuse owners
   who are actually active.
2. Check the provider, model, effort, budget and project rules before the
   start. Never silently substitute a model. A model preference holds for
   future starts. A project default, the choice saved on a thread and the
   model executing a run are separate facts. Leave settled threads alone
   unless the user explicitly asks for a change to them.
3. Put into the first message what the thread can't know: the outcome, the
   user's own words, the files, who else works there, and what it may not do.
   Give writers files that nobody else changes.
4. Start it once, with a request ID of your own where the tool takes one. A
   result with a thread ID proves creation, and the first line of the thread
   that it has understood the work. After a lost reply look for the thread in
   `t3_thread_list` first. Never retry a whole batch.
5. You never enter a new thread anywhere: T3 knows who gave it its work, so
   what it says lies on your desk. A thread that somebody else has started
   names its lead once with `harness desk say "..." --to THREAD`.
6. Before you steer an active peer, write the correction where the next lead
   finds it too: in the ticket or in the order file. A steer alone leaves the
   next lead without that history.

A fresh reviewer never replaces the writer. Replace a writer only after a
recorded handback, or once the thread has ended for good. That it is silent
is not enough. Check who has written a change before you count an approval.
