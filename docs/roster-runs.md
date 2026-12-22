# Local model runs

Run `harness roster sync` until it reports no more pages. The first call fixes a
rolling 14-day starting instant. Further calls import new host runs, recheck
one page for reused row IDs and refresh unfinished runs and the last 24 hours
of completions by run ID. A later change to an older completion can be missed.
When the harness adds a known stop code, `sync` also rechecks stored failed
runs marked `other` in bounded pages until drained. If an older build runs
`sync` on the same store after a newer build finishes, running `harness roster
sync` again with the newer build repairs what the older build put back to
`other` among the newest 1,000 runs and completions from the last 24 hours.
Older runs stay `other` until the set of stop codes changes again.
If the host database is replaced, use a separate harness state directory.
There is no background job. Advice reads only committed evidence.

Sync and report show the number of child threads with finished work and no
annotations in the window. T3 does not persist a structured task role. Declare
the kind explicitly when making a choice or recording the first hand-back.
A recommendation on its own does not write anything.

```sh
harness roster choice THREAD --kind writer --recommended local/alpha --reason capacity
harness roster handback THREAD --clean no
harness roster outcome THREAD --verdict partial --cause model --rounds 2 --confirmed 0,1,2,0
harness roster report --days 7
```

All commands accept `--json`. A thread binds to its latest finished run in
the host projection at the time of the command. Each annotation prints its bound run ID. Supply that exact
ID to correct an entry. Use a reason when the actual configured choice
differs from the first eligible line. The provider's executed model can
differ again. Only the executed model supplies evidence about a line.

The lead records whether the first read and gate found nothing to return.
A clean verification receipt alone cannot establish that. On close the
verdict is helpful, partial, letdown or rejected. The cause is model, brief,
environment, limit or filter. Passing `--rounds` attests that the unit
landed and states the number of fix rounds since first hand-back.
`--confirmed` accepts critical, high, medium and low counts in that order.
Include only confirmed findings attributable to this model, with cause model.
Supply four zeroes for a checked zero. Omit unmeasured values. If the model
changed, use the responsible hand-back's exact run ID for charges.
Corrections replace the entire event, so include all known measurements.

The weekly report groups by first hand-back time, instance, executed line and
kind. Each measure has a separate sample. A dash means no observations.
A partial-history flag means the requested interval exceeds recorded detail.
The advice reader groups stops for 14 days across kinds and outcomes for
90 days within kind. These counts do not rank models or assign blame.

The private, owner-only selection.sqlite3 in the harness state directory
pools workspaces on this host. It contains no prompts, titles, user or
account details, branch names or paths. The T3 reader uses a read-only
projection with named fields and a restricted error index. Unknown stops
remain other. Unknown statuses are counted. Doctor and report show source
health. A changed required schema or unreadable source stops import without
advancing the cursor. A newer compatible migration produces a notice.

Completed detail expires at 180 days or 50,000 rows, with a warning at 80%
of capacity. Retirement batches fold counts into monthly summaries. Active
records are retained until resolved. A partial window is never extrapolated
from monthly totals.

Both sync and report show how many individual rows the last sync page
could not accept. Malformed identifiers, selectors or timestamps are skipped
without keeping their values. An existing run ID reassigned to another thread
or ordinal still rejects the entire page, as does a changed required schema.

## Local evidence

Sync also processes a page of local harness telemetry and a page from one
workspace receipt database after the host cursor catches up. The receipt
files rotate so later verdicts are picked up. `facts_more` indicates more
pages in the current pass. `facts_errors` counts unavailable local sources.
A missing receipt is an unknown result. Local facts join only by run and
thread, or by a unique run interval for the thread at the event's timestamp.
A second shared by two runs is ambiguous. A cached verification does not
count as an attempt. A dry-run land does not count as an applied branch.
A review assignment and its verdict share an opaque key. Neither is used
as a finding against the writer. Explicit lead judgments remain separate.
