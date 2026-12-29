# Kafka Streams, tables and recovery

Pick an ordering key such as a scoped record ID. Estimate key frequency,
bytes, peak burst, partition skew, compression, replicas, retention and
restore traffic. Check producer acknowledgements and retry semantics.
Measure the oldest pending event and partition lag, including idle or
unassigned partitions. Distinguish application topics from internal ones.
An existing topic with no progress cannot establish delivery.

[Stream tasks](https://kafka.apache.org/43/streams/architecture/) depend
on the input partitions. Check the actual topology before adding threads
or pods. One hot partition can remain a bottleneck. Rekeying may require a
repartition topic and extra network, disk and serialization. A partition
count change can remap keys. Plan ordering and migration explicitly.

- Use a stream for occurrences. Use a [KTable](https://kafka.apache.org/43/streams/developer-guide/dsl-api/)
  for the latest value per key. A change replaces the former contribution.
  A tombstone removes a key. Test old and new groups, deletes, replays,
  late input, null keys and schema evolution. Deduplicate logical events
  before counting where required.
- Decide how to serve state through the existing authorized API. Account for
  key routing, isolation between scopes, rebalancing, freshness and the version a
  writer just saved. A second serving copy needs its own recovery checks.
- Bound state through legitimate windows, expiry or deletion semantics.
  Check changelog retention against restore needs and late arrivals.
  [Budget native memory](https://kafka.apache.org/43/streams/developer-guide/memory-mgmt/)
  separately from heap. Count stores per task, block cache, write buffers,
  pinned blocks, OS cache, local disk, compaction and standby copies.
- Isolate Kafka's [processing guarantees](https://kafka.apache.org/43/streams/core-concepts/)
  from external writes. Use idempotent sinks, compare source versions
  and carry deduplication through retries. Verify rebuild time while live
  traffic continues. Compare totals and selected keys in each scope with
  the authoritative source.
