# Compare measurements without connecting to a database

From this skill folder, run `python3 -I -B scripts/compare.py` with a
UTF-8 JSON object on standard input. Python 3.10 or later is required.
Prepare the input from authorized evidence. Never include SQL, parameters,
application data, credentials or private paths. Use short anonymous labels.

The [synthetic example](sample.json) deliberately exceeds its illustrative
estimate budget. Both workloads use six calls. Try the following from the
skill folder and expect exit 3 with `estimate_factor_over_budget`.

```sh
python3 -I -B scripts/compare.py < references/sample.json
```

- Supply one operation, engine and mode per comparison. Use separate
  comparisons for different cache states and repeated trials. Each series
  needs at least two distinct positive sizes with the same call categories.
  Use `before` with the same shape as `after` for a matched baseline.
  Verify the same workload and expected result at each matched size.
- `calls` counts the complete operation. `elapsed_ms` is end-to-end time.
  Set `correct` only from separate evidence. Missing or null means unverified.
  For each sample supply one comparable representative statement's plan,
  or measured `pages` and `peak_rows` using the same definitions in each run.
  For multiple heavy statements compare each separately and keep the total
  operation count distinct. A statement's buffers cannot represent the whole job.
- For PostgreSQL use a previously captured, sanitized JSON execution plan.
  [EXPLAIN ANALYZE executes the statement](https://www.postgresql.org/docs/current/sql-explain.html).
  Do not run it against writes or untrusted expressions. Missing execution
  data requires a new approved observation. Preserve the plan structure,
  counts and loop fields when removing private details.
- A node's [row count is per execution](https://www.postgresql.org/docs/18/using-explain.html).
  The helper compares estimates per execution and multiplies output by
  loops to estimate total rows emitted at that node. `peak_rows` is the
  maximum across nodes. `peak_removed` reports the largest observed discard
  counter times loops. Neither is a total scan count. Zero loops mean
  unexecuted. A zero compared with a positive count is flagged separately.
- `pages` adds root shared hits and reads once. Parent counts include child
  work. The result counts accesses, including repeat accesses. Temporary
  reads and writes stay separate. Node paths begin at 0 and use zero-based
  child positions. Check parallel workers and partial execution separately.
- Optional project `limits` are maxima for `elapsed_ms`, `pages`, `peak_rows`
  or `estimate_factor` (the larger of estimated and actual rows divided by
  the smaller). Only supplied budgets are checked. Inspect unbudgeted
  metrics. Before/after deltas are after minus before. Omit a speedup
  claim when either result is unverified.
- Exit 2 indicates invalid input. Exit 3 flags a current issue, growth in
  calls, missing evidence, a withheld comparison or no supplied budgets.
  Without budgets the verdict is `measurement_only`. Inspect the findings
  even then. Never supply an arbitrary threshold to clear a review.
  Exit 0 means the supplied checks found no such issue. It cannot certify
  the data source, representativeness or scalability.
