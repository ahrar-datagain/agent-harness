# Decide what belongs on the path

Draw the shortest complete route from action to verified result. Include the
writer, the authoritative record, every derived copy and the actual reader.
Trace edits, transfers, deletes, cancellations, delayed messages and retries.
Mark each boundary with its key, owner, consistency requirement, maximum
acceptable age, retry owner, repair mechanism and retention. Find every
producer of the same fact. Reuse shared logic before adding a new path.

Example. An authorized user edits a record that appears in several lists.
Validate scope and commit one versioned change. Return that version. A
consumer can coalesce affected keys and recompute from current truth. The
next reader checks its source position against the saved change. A lagging
reader needs a bounded primary read or a visible pending state. Never show
the old value as a successful save. Reconcile scoped counts with the same
visibility rules used for the list. When a record moves between access
scopes, verify that it disappears from the old scope too.

## Decide what can change on one build

- For configurable behavior, use the existing authorized controls. Trace
  validation, database persistence, precedence, inheritance, audit, reload
  and reversal. Pin a version for in-flight work. Try two valid choices
  and one prohibited change. Enforce calculation accuracy, authorization
  and isolation in code. Use Centaur's configurability checks where installed.
- Operations can tune validated batch sizes, pool limits, concurrency,
  retention and resource allocations. Give each a unit, authority, scope,
  safe range, effective time, restart behavior and rollback. Prove the
  running process honored the value. Keep engine internals out of user settings.
- Identify structural limits such as ordering by a single hot key, a data
  model that embeds history, or a full scan on every read. Adding replicas
  can multiply the problem. State which limit requires redesign.

## Decide when to split

Compare the existing application, an independently scaled worker from the
same codebase and a service boundary using the same workload. Account for
idle capacity, added calls, failure handling, deployment, migration and
ownership. Split only for a demonstrated bottleneck, isolation requirement
or materially different lifecycle. Require a reversible cutover with
parallel comparison and one authoritative writer. Record the condition
under which a rejected option becomes useful.
