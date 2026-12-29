# Measure cost per completed operation

Choose a useful denominator such as a correctly processed document or
a completed export. Include retries, failed work, database time, background
consumers, logging, API calls and egress for the same interval. Report
attempts separately. Compare the same workload, hardware, duration and
success criteria. Divide total cost by successful completions. Zero
completions leave the cost per completion undefined.

Use the [capacity calculator](../scripts/capacity_budget.py) with the
[example input](verification.md). It predicts a ceiling under supplied
linear assumptions. Show each constraint and keep the tightest one.

- Sum peak connections across API, jobs, schedulers and consumers.
  For each pool use (replicas + simultaneous rollout overlap) × processes
  per replica × (pool size + overflow). Account for other users and reserve.
  Model application clients and pooled database backends separately.
- For each rate resource subtract reserve and fixed load from sustainable
  supply, then divide by measured per-operation demand. For example,
  4,000 CPU milliseconds per second less 500 reserved and 300 baseline,
  divided by 40 CPU milliseconds per completion, gives 80 completions/s.
  Elapsed SQL time includes waits. It cannot stand in for CPU.
- For a simple partitioned stage limit usable workers by partitions. One
  worker processing 20/s and a hottest partition carrying half the work
  limits total throughput to at most 40/s. Check actual assignment where
  one worker owns several hot partitions. Recalculate for each stage.
- At 80/s sustained and 50/s arriving, 600 queued operations take at least
  20 seconds to clear. If incoming work consumes the whole budget, no
  finite catch-up time exists for positive backlog.
- Budget resident memory separately. Include baseline, peak concurrent
  payloads, native allocations, buffers, caches, compaction and deployment
  overlap. Size retained storage from measured bytes per period, growth,
  copies, lifecycle, temporary files and rebuilds. Check disk throughput
  and IOPS independently.

Measure saturation, tail latency, errors and fairness across access scopes
before and after tuning one control. Recheck the next limiting stage. Record a
warning threshold, stop condition, fallback and rollback with the owner.
Do not declare a load target proven from arithmetic alone.
