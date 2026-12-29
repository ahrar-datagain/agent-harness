# Search and filtering

Use search for measured full-text, ranking, filtering or aggregation
requirements. Compare a keyed relational read or existing projection on
the same permission scopes and expected results first. Keep authoritative
edits in the owning store.

- Choose one versioned input per document. Map the stable ID, access scope,
  queryable fields, analyzer, keywords, sortable values and nested data
  from actual queries. Bound field growth from customizable attributes.
  Avoid mapping every arbitrary input key. Reindex when mapping changes
  require it.
- Coalesce updates only where latest state suffices. Use deterministic
  scoped IDs, ordering or version checks and explicit deletes. Handle each
  [bulk item](https://docs.opensearch.org/latest/api-reference/document-apis/bulk/)
  independently. A successful transport can include rejected operations.
  Retry only appropriate failures with bounded backoff. Measure byte sizes,
  refresh interval, rejection rate, merge pressure and freshness.
- Apply access filters before hits, highlights, facets, counts and exports.
  Avoid trusting stale index permissions after revocation. Test a move
  between access scopes. Report approximate totals explicitly. For consistent
  deep pagination use a stable tie breaker and [point in time with search after](https://docs.opensearch.org/latest/search-plugins/searching-data/paginate/).
  Close the search context when done.
- Measure shard sizes and fan-out, hot shards, heap, disk, query tail latency
  and indexing throughput with refresh and replicas enabled. Budget
  coexistence of both indexes during a rebuild. Backfill at a known
  position, apply the tail, compare scoped results, switch the alias and
  preserve a rollback route. A stale search hit must never undo a newer save.
