# Model the access pattern

Start with actual reads, write frequency, required atomicity, document
size distribution and lifetime. Keep a working relational design if it
meets the target. Flexible attributes alone do not require a separate store.

1. Embed bounded data read and updated together. Reference independently
   changing or unbounded children. Consider a small recent subset with a
   separately paged history. Measure [array growth](https://www.mongodb.com/docs/manual/data-modeling/design-antipatterns/unbounded-arrays/),
   document rewrite cost, multikey index growth and working-set pressure.
2. Prove access scope and uniqueness across every read, update and upsert.
   Use atomic conditional updates with version checks for competing edits.
   Check the chosen consistency, durability and retry semantics. For
   multiple documents, justify the transaction boundary and its cost.
3. Match compound indexes to equality, sort and range patterns. Inspect
   keys and documents examined versus returned, sorts, spill and returned
   bytes. Restrict early before expensive lookups, unwinds and groups.
   Test large fan-out, one heavily used scope and deep pages. Avoid fetching
   complete documents where a projection suffices.
4. Before sharding measure [cardinality, frequency and monotonicity](https://www.mongodb.com/docs/manual/core/sharding-choose-a-shard-key/).
   Test routing for actual queries, hot writes, scatter-gather, unique
   constraints and rebalancing. Sharding by scope alone can direct all
   writes for the busiest scope to one shard. Distributing writes can
   make reads more expensive.
5. For [change streams](https://www.mongodb.com/docs/manual/changestreams/)
   checkpoint after durable handling. Test restarts, invalidation, deletes,
   duplicate effects and a resume point outside retained history. Plan a
   scoped rebuild and tail reconciliation. Avoid a second feed for the
   same effect without a documented merge and deduplication rule.
