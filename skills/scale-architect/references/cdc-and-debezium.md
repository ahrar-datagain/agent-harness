# Follow a committed change

Change data capture (CDC) reads committed changes from a database log.
For PostgreSQL, a publication selects the tables, logical decoding turns
write-ahead log (WAL) changes into records and a replication slot tracks
the consumer's position. [Debezium](https://debezium.io/documentation/reference/stable/connectors/postgresql.html)
can take an initial snapshot and continue from a log position. Check
snapshot mode, start position, schema history where applicable and the
cutover boundary. Verify actual connector and task states.

## Choose the input once per effect

- Use an [outbox](https://debezium.io/documentation/reference/stable/transformations/outbox-event-router.html)
  to record the intended action. Commit record and event together. Include stable
  event ID, scoped aggregate identity, version, type and minimal payload.
  Preserve ordering for one aggregate. Test rollback, duplicate delivery
  and schema changes with older consumers.
- Use raw row changes for derived state when the affected rows can be
  identified reliably. Trace updates to references and join tables, edits
  that move ownership, soft and hard deletes, tombstones and incomplete
  before images. Check replica identity before relying on old columns.
  Resolve parents in batches. Never feed consumer writes back into the
  same capture path. Deduplicate overlapping sources explicitly.

Commit the durable result or a recoverable work item before advancing
the relevant offset. A crash in between can redeliver. Make processing
idempotent. Verify a later successful commit cannot skip an earlier
failure on the same partition. Check retry, quarantine and replay ownership.

## Observe without changing state

For each [slot](https://www.postgresql.org/docs/18/view-pg-replication-slots.html)
compare activity, restart position, confirmed flush position, WAL distance,
retention status and free disk over time. A quiet database may need an
appropriate heartbeat. A slot can hold disk even with an idle reader.
A lost slot needs an approved recovery plan. Do not advance or drop it
during diagnosis. Trace source version to published record, downstream
checkpoint and returned value. Check lag and reconciliation separately.
