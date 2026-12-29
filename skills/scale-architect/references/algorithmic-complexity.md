# Count the work an operation actually causes

Use [the source scanner](../scripts/complexity_checks.py) from a trusted
skill installation on regular Python or SQL files. It parses files locally
without importing the inspected module or executing SQL.

```sh
python3 -I -B scripts/complexity_checks.py "$AFTER" --before "$BEFORE"
```

An added hint returns 3. Invalid input returns 2. Zero means no increase
in the hints it counts. Without a baseline it reports every match. Compare
counts by enclosing scope and category. Moved lines, renamed functions,
same-name helpers, comments in SQL, changing one call for another and
explicit batch loops need human review. Look at all current locations.
It follows ordinary Python calls within a file. It cannot resolve dynamic
dispatch, other files, lazy ORM work or generated queries. For other
languages follow the same procedure with the project's analyzer.

## Distinguish useful work from amplification

For N records, returning every record costs at least linear work. A
single screen of fixed size should not re-read all N. Count separately
the work per page, total pages, peak live bytes and downstream calls.
Check CPU inside the loop even when SQL count stays flat.

- Replace a nested full scan per record with one scoped fetch and a keyed
  map per page. Preserve ordering, duplicates, missing keys and permission
  filters. A map over all history can trade a CPU failure for a memory one.
- Trace a loop through mapping functions, serializers, validation, logging,
  deferred relations, property access, triggers and callbacks. Count HTTP,
  model, cache, database, queue and workflow operations. Parallel N+1 still
  makes N calls. Bound concurrency and batch by bytes as well as items.
- Coalesce changes by identity when only the latest value matters. For
  historical effects preserve every required event. Batch related updates
  and the primary record path. Check empty, partial, last and retry batches.
- Use a visited set for graph walks. Avoid repeatedly copying growing lists,
  sorting each prefix or retaining all completed futures. Stream outputs
  with backpressure. Record what grows with input, unrelated history,
  the number of active access scopes and concurrency independently.

Treat an alert as a lead. Require counts, a regression test and a
correctness control before making it a blocking rule.
