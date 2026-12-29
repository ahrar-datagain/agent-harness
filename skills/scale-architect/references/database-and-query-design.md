# Measure work inside the query

Start with compiled SQL, representative parameter classes, role, engine,
version, planner settings, pool mode, primary or replica, row counts and
data distribution. Inspect existing plans and normalized statistics.
Attribute observations to their window, role and query ID. Cumulative
statement counts cannot establish a particular request's latency.

Use `query-cost` for plan comparison. PostgreSQL [EXPLAIN ANALYZE](https://www.postgresql.org/docs/18/sql-explain.html)
executes the statement. Use an authorized bounded read and timeouts.
Avoid untrusted expressions, writes, shared statistics resets or cache flushes.
Check estimates against actual rows on the same loop basis, rows discarded,
buffer hits plus reads, heap fetches, temporary I/O and spills. Never add
inclusive parent and child work. Check cold and warm results separately.

## Choose a shape

- Apply access scope, permissions and indexed filters before expensive joins.
  For stable pagination use an ordered tuple with a unique tie breaker and
  matching index. Check deep pages, nulls and changes between pages.
- Use one grouped aggregate for related counts. Test the scope before
  aggregation. Materializing all history to serve one page can defeat an
  otherwise good join. Compare a [folded or materialized CTE](https://www.postgresql.org/docs/18/queries-with.html)
  using the same results. Reuse a costly subset, or allow restrictions to
  move inward when different callers need only fragments. Check loops.
- A CTE is scoped to the statement. A materialized view persists results.
  Compare refresh duration, locks, staleness and write cost with maintaining
  affected keys. [Concurrent refresh](https://www.postgresql.org/docs/18/sql-refreshmaterializedview.html)
  needs a suitable unique index and populated view. It still replaces
  contents and allows one refresh per view at a time.
- Check index order, selectivity, partial predicates, correlated columns,
  skew, statistics after backfill, dead tuples, long transactions, vacuum
  and WAL per write. Quantify index maintenance and bloat before adding
  coverage. Avoid updating unchanged rows. Keep locks and connections out
  of network waits. Check conflicts against the absent-row case.
- For a stored summary, define authoritative inputs, position, rebuild,
  drift check, scoped catch-up and historical corrections. Reuse one
  calculation across initial fill, incremental maintenance and repair.
