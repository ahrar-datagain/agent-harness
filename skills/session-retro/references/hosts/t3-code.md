# Reading selected T3 Code conversations

Use the visible conversation when it suffices. For a supplied thread ID,
use `t3_thread_read` with `view="messages"`. For a requested project window,
use `t3_thread_list` scoped to that project with `includeSubagents=false`.
Follow `nextCursor`. A thread can start before the window and still have
messages in it. Check message dates. A thread's last update alone cannot
establish when the work happened.

- For the whole thread, start at `afterPosition=-1`, then use the returned
  `nextPosition` as `afterPosition` while `hasMore` is true. For a recent
  slice start at the newest page and walk backwards using
  `beforePosition=earlierPosition`. On the newest page, `hasMore=false`
  can still come with an earlier page. Stop at the requested boundary or
  when there is no earlier position.
- For a cut-off message relevant to a finding, request the same `itemId`
  with `textOffset=nextTextOffset` until that offset is null. Count it
  once. A failed read or a cursor that stops advancing leaves a gap.
- Count local human requests separately from inherited fork history,
  agent messages, synthetic events and forwarded results. Deduplicate by
  source thread and item identity. Keep the parent as the session unit.
  Reading a child result can mark it delivered. Avoid opening child threads
  during a retrospective.
- Use evidence already in the messages when judging completion. The
  messages view cannot measure the full number of tool calls. Do not
  read private reasoning or open a host database to fill a missing metric.

Keep the mapping to S1, S2 and similar labels out of the report. When
referring to a thread in a T3 reply, use its returned `link` verbatim.
