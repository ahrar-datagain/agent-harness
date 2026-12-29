# Share cached results safely

Choose the widest scope where both the answer and access are identical.
Avoid redundant copies. A user-specific miss must never fall
back to a broader answer unless it is independently safe to share.

| Result | Identity and version dependencies |
| --- | --- |
| Public | Namespace, deployment, schema, global version |
| Shared within a scope | Above plus scope ID and version |
| Private | All applicable keys above plus principal, user version, effective permissions and active scope |

Include relevant inputs, sorting, page, locale, policy version and actor
type. Canonicalize sets and keep ordered inputs ordered. When required scope
is unknown bypass caching. Enforce access on reads. Revoke access without
waiting for a stale authorization entry to expire.

1. On a committed change, advance the narrowest sufficient generation.
   Use fresh generations that cannot resurrect still-live values on marker
   eviction. Check old and new owners, shared records and local process
   caches. Test a late refill after invalidation. Broaden invalidation only
   when justified and budget the resulting misses.
2. Fetch missing markers together where supported. Check cluster hash
   slots and [pipeline](https://redis.io/docs/latest/develop/using-commands/pipelining/)
   limits. Bound response bytes. Count commands separately from trips.
3. Coalesce concurrent misses. Verify lock ownership on release, bound
   waits, add expiry jitter and protect the backing store during outages.
   Cache absence briefly only for safe, scoped results. Keep stale results
   out of irreversible bulk actions. Check the writer's immediate reread.
4. Separate disposable entries from leases, tickets, streams and counters.
   Verify [eviction policy](https://valkey.io/topics/lru-cache/), durability,
   restart behavior and handling of refused writes under memory pressure.
   A key prefix cannot isolate eviction policies.
5. Measure hits, misses, bytes, refill work, invalidations, failures,
   evictions and saved database time by family. Avoid per-user metric labels.
   Test two disjoint access scopes, two users sharing a scope, a role
   change, a cold burst and a cache outage. Retire a cache if its net
   benefit is negative.
