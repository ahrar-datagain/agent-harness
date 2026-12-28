# Local model runs

Run `harness roster sync` until it reports no more pages. The first call fixes a
rolling 14-day starting instant. Further calls import new host runs, recheck
one page for reused row IDs and refresh unfinished runs and the last 24 hours
of completions by run ID. A later change to an older completion can be missed.
The store also holds a mark that names the rules its runs were read by. When
those rules change, `sync` rechecks every stored run in bounded pages until
drained, and advice reads nothing until then. The same happens after an older
build has run `sync` on the same store, whether or not that build knows the
mark. A stored run that T3 no longer returns is corrected from the names kept
here. Annotations are never changed by a recheck.
There is no background job. Advice reads only committed evidence.

## When T3's database was replaced

Ordinary sync and upgrade still stop at `t3_run_source_changed`. If you expect
an exact copy, run `harness roster reconcile` **from a terminal before the
first new T3 run on the replacement**. Asking a T3 agent there to do it adds
a run that prevents a match. Keep both stores quiet through `--apply`.

The first command checks the whole history without changing the binding.
The answer, also available with `--json`, gives only the result, a count on
success and what to do next.

Each run must have one settled counterpart in both stores, with the same
identity, workspace, attempt, times, model and answer evidence, status and stop.
The source must still have the recorded migration and highest row ID so the
saved cursor stays usable. The check also covers runs before the first sync
window. An extra run anywhere, even a genuine new one, prevents proof. So do
pending pages, refusals, retired detail, a receipt whose run is missing,
uncertain answers and obsolete reading rules.

Even an identical copy can lack the evidence needed for a match.

- A run cancelled before it started has no start time.
- A run with an answer needs the turn's list of models that answered.
  The last model name alone is insufficient.
- A failure with no answer needs the original failure record and evidence
  that the model did no work. After two days T3 may have removed the steps,
  so an older unanswered failure prevents a match.

The check establishes agreement of recorded facts at that time. It cannot
establish where a file came from.

If all runs match, `harness roster reconcile --apply` repeats the entire
check and changes only the binding. It preserves judgments, receipts,
the last sync time and any recorded failure. Only a successful
`harness roster sync` refreshes the record. An older complete record can
match and still be too old for version decisions.

If either store changes during the check, retry when both are quiet.
On the original bound file, use `harness roster sync` for new runs or
outdated reading rules. Repeat until all pages are complete. If T3 is
missing, there is nothing to import. If the ledger is missing, read-only
or damaged, check the harness state directory and its permissions.

If a replacement cannot be proved to match, keep the original ledger.
Use a separate harness state directory for a different history. There is
no merge or force option.

## Recording work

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

`--broke` names a rule of ours that the model broke, as one lower-case word with
underscores, for example `pushed_unasked`. Use the same word for the same rule:
twice in two threads sends a [new version](roster.md#what-decides) back.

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
without keeping their values. So is a run whose own record, thread, last turn or
failure holds broken JSON. What was recorded of it stays, and it comes in once
it can be read. One that had ended is refused until then, because it shows
nothing. A changed required schema still rejects the entire page.

A run belongs to one thread and was asked for once. One that started and ended
also keeps its place in the thread, its start and what it was asked to run on. It
keeps them while T3 has it waiting again, so that a review that is read later still
counts for the model it was about.
Until its first end the stored row follows T3, also when a check has already been
recorded: T3 settles the place of a waiting run when it starts, and can begin a
running one anew on another model. After a restart T3 also puts a message that never
reached the provider back into the queue, without its start.

An existing run ID that contradicts this is refused. The recorded facts stay as
they were, the rest of the page is stored, and `sync`, `report` and `harness
doctor` name the run and what differs. The refusal ends when T3 returns the run
as recorded.

`roster advise`, `report` and `doctor` show the age of the last sync that worked
and the error of a later one that failed. `advise` also warns when that age
passes 24 hours. A failed sync is recorded in the same store, so whoever reads
the evidence next is told, not only the one who ran the command.

## Which model a run counts for

`catalog.credited` holds the rule, for new and stored runs alike.

- Antigravity adds the effort to the model name. That ending is removed when
  the rest is the name that was asked for. T3 lists other models whose own name
  ends in an effort word, and those keep it.
- T3 lists every model that answered in a turn. If one model did the whole run,
  the run counts for that model, also when another one was asked for.
- If more than one answered, the run counts for no model. This includes a run
  that changed and came back to the model it started with.
- Without that list, the last model counts only when it is the one asked for,
  or when the request named no version.
- A list this build cannot read, or a different model with an effort ending,
  counts for no model.

Such a run stays in the store and can still be annotated. `report` shows how
many there are in its window. T3 keeps one list per attempt. If a run was
restarted, only the last attempt is seen.

`sync`, `report` and `harness doctor` name every line that has runs but that no
advice looks up, with the number of hand-backs lost to it. In `doctor` this is a
failed check. A line is looked up when T3 lists it or when a run asked for it.
If T3's model list cannot be read, the check says so and does not pass. Correct
the rule in `catalog.credited` and raise `_READING` in `t3_runs.py`, so that the
stored runs follow.

## Local evidence

Sync also reads local harness telemetry and the workspace receipt databases
after the host cursor catches up: a page of each with the last page of runs,
then more pages for up to 15 seconds, each in a transaction of its own. That
needs no other round over the runs. Each event is read once, so one that was
written after the sync began waits for the next sync, which has its run too. All of
them wait if the telemetry cannot be read when the sync begins. `facts_errors` does
not count that if it can be read again a moment later. The receipt files rotate so
later verdicts are picked up. `facts_more` indicates more pages in the current pass,
and `facts_left` how many receipt files it has not read to their end.
`facts_errors` counts local sources that cannot be read.
A missing receipt is an unknown result. Local facts join only by run and
thread, or by a unique run interval for the thread at the event's timestamp.
A second shared by two runs is ambiguous. A cached verification does not
count as an attempt. A run counts as verified clean when the last check in it
passed. A test that was written first and failed does not count against it.
This covers every check, also one that ran no tests.
`harness work submit` records what came of each hand-in, a refused one too. The
first one of a unit counts for the run that made it: *accepted* when it went
through and tests ran and passed on exactly this code, *returned* when the code
itself had a fault. Everything else is *not known*: no test ran, another thread
holds a path, a file is missing, a proof is still to come. Only a hand-in by the
owner of the unit counts, because nobody else wrote it, and none that another
attempt of the same run made. In the second in which an attempt began nobody can tell
whose it was, so it counts for neither. `report` shows these
counts below the marks of the lead and never adds the two. The threads that handed
nothing in are those without such a hand-in in the same days. An accepted first
hand-in is weak evidence, since writers check until it is green before they hand
in. A returned one is a clear sign. Neither decides anything by itself.
A review assignment and its verdict share an opaque key. Neither is used
as a finding against the writer. Explicit lead judgments remain separate.
