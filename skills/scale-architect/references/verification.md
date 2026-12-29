# Collect evidence and gate the result

Run the standard-library tools from a trusted copy of this skill with
Python 3.11+ on Linux or macOS. Use a time limit on the executing machine.
The tools read local input. They never run SQL, import the project or
start a load test. Hooks and rules are optional and installed separately.

## Choose a representative operation

Capture the exact revision, engine and mode, environment, role scope,
test data shape, time window and configuration in a private observation
record. Hold the output contract constant. Separate successes from
attempts, total work from per-page cost, and cold from warm caches.
Record comparable repetitions, variability, percentiles and failures.
Use the full path, including consumers, retries and final visibility.
For SQL use Query Cost's measured plans. Compare queue delay, active
time, memory, CPU, bytes and cost per completion as applicable.

Establish an approved policy before judging results. A known-bad control
should fail the intended check and a good one should pass. Exercise skew,
unrelated data growth, interrupted batches, permission changes and the
largest supported workload in the authorized test venue. Never convert
a missing observation to zero. A synthetic example verifies the checker
only.

## Try the example

Read the [policy](example/policy.json), [measurements](example/observed.json)
and [fictional observations](example/observations.txt). Use these commands
from the skill folder. The sample covers a database and cache. Expect 48
peak pool connections, 12 spare, a modeled rate of 80/s and 20 s to drain.
Changing `many.calls.sql` in the samples to 1,000 must fail.

```sh
p=references/example/policy.json
r=references/example/observed.json
python3 -I -B scripts/workload_analysis.py --policy "$p" < "$r"
python3 -I -B scripts/capacity_budget.py --policy "$p" < "$r"
python3 -I -B scripts/evidence_check.py review --revision 1111111111111111111111111111111111111111 \
  --policy "$p" --policy-sha256 d65314c96db1f216c0f8c622425f0a66422e0f2fd784140d5b20a8ea0ad870bc < "$r"
```

Use `--before FILE` on the workload tool for candidate minus baseline
deltas under the same policy. Supply matching cases and categories.
The two diagnostic tools judge their own section only.

## Supply project inputs

Use UTF-8 JSON with unique keys, lowercase anonymous labels and consistent
units. The example shows the exact shape. Omit a missing case or required
metric to report a gap. Use no personal identifiers or secrets.

Every report requires `checks.access_boundary`. Verify that the operation
allows authorized access and denies access outside the permitted scope.
An unrecognized check name makes the report invalid, even if it also
contains the required check. For historical reports, use the trusted
checker that matches their format. For a current review or release,
collect fresh evidence and obtain new pins. Renaming a field alone
cannot establish that the boundary was checked.

- Match `operation` and `mode`. Use a separate run for another engine,
  environment or access boundary. Bind each report to the full 40 or 64
  hex revision and the SHA-256 of the approved policy's raw bytes.
- Each case fixes items, concurrent callers, unrelated rows, cache state
  (`cold`, `warm` or `none`) and whether traffic is skewed. Include a matched
  1 and 1,000 pair, two otherwise identical cases differing in unrelated
  rows, concurrent skew and a representative largest case. Caches also
  need a matched cold and warm pair.
- Each call category has a maximum of `fixed + per_batch × ceil(items /
  batch_size)`. Count actual trips across the operation. Include `sql`,
  `cache` and `search` when those paths are present. Add remote, model and
  queue categories where relevant. Report logical commands and physical
  round trips separately. Do not hide per-item work in a batch allowance.
- Each case sets upper bounds for `p95_ms` and `peak_bytes` plus `db_pages`
  for database paths. Add limits for every material resource or risk.
  Extra measurements without limits are displayed only. `correct` and
  each check's `ok` are true, false or null. Use null for unknown results.
- `paths` selects checks. Read `COMMON` and `CHECKS` in the [evidence
  checker](../scripts/evidence_check.py) for exact names. Combine every
  applicable path. `stream` includes the event checks. For each check
  supply a SHA-256 `source` of its independent evidence file. One report
  may cover multiple checks. Keep sensitive details out of those files.
- Under `capacity`, rates use operations per second. For each resource
  use the same unit per second for available, reserved and fixed load,
  and that unit per operation for demand. For an operation without pools
  use zero connections, zero reserve and an empty pools object. Otherwise
  include each pool. Use `workers` of the form
  `{"count":4,"per_s":25,"partitions":8,"hottest_share":0.2}` for an
  observed partitioned stage. Use null for both partition fields on
  unpartitioned workers. Null workers means no worker stage. Set cost to
  null when unavailable. See [capacity assumptions](resource-economics.md).

## Handoff and release

At review give the candidate, work per completion, bottleneck, failures,
gaps and first corrective action. Before release use the same checker
with `release` and independently approved pins. The evidence directory
contains a regular file per distinct source, named by its lowercase
SHA-256 without a suffix. The checker hashes each source once.

```sh
python3 -I -B scripts/evidence_check.py release --revision "$REVISION" \
  --policy "$POLICY" --policy-sha256 "$APPROVED_POLICY_SHA" \
  --evidence-sha256 "$COLLECTOR_OUTPUT_SHA" --sources "$SOURCES" < "$REPORT"
```

Use a trusted runner, policy and observation channel outside the candidate's
control. A digest checks identity. It cannot prove a measurement is truthful
or the chosen scope is complete. Compare source content with the claims.
Exit 0 means the supplied checks passed. Exit 1 means a measured failure,
2 invalid input or mismatched pins, and 3 incomplete evidence. Only 0
satisfies a required gate. Treat an absent, interrupted or skipped check
as unverified. Never auto-deploy from this check. Use Release Status to
establish what actually reached users.
