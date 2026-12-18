# Lead transitions in T3 Code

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
  and both run IDs where supported. Never restart a run or resend blindly.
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

## Linked assignments

On T3 Code, a returned `delegate_task` packet is a reservation. Follow the
host rules above, current provider availability, model choice,
budget and user authority. Only the active authorized lead submits the
matching host request. Verify the destination project, parent, actual session
and model. Bind its receipt with `harness team bind`. If a response was lost,
reconcile the original request first. Never launch a replacement as a retry.
