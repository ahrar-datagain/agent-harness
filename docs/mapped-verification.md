# Mapped test runs

Run `harness verify-changed` with the changed paths and any additional test
files that exercise them. Use `--no-cache` to repeat the checks instead of
using a fresh receipt. A test file supplied explicitly joins the same batch
as the tests discovered from source files.

## Quiet periods

The pytest runner watches collection and test phases over a dedicated pipe.
Finishing one case and starting another renew the deadline. Prints, warnings
and a process that merely stays alive do not. For example, 150 cases lasting
four seconds each can finish in one invocation even though their combined
runtime exceeds 450 seconds.

The operator default is 450 seconds without progress. It is a starting point,
not an upper bound measured for every test. A slow individual test, import
or fixture can exceed it. In that case measure the slow phase and set the
workspace's idle budget in seconds in `.harness.toml`.

```toml
[verify]
test_idle_seconds = 600
```

The value must be positive and finite. At 80% of the quiet interval the
runner writes a warning to stderr with the repository, phase and current
file when known. At the deadline it stops the private process group. If
startup stalled before collection, the report names that phase instead of
guessing a file. A timeout does not trigger a retry or train the flaky-test
detector. Normal test failures still qualify for the existing one-time retry
when the same selection has a history of flakiness.

## Results

For the direct verification CLI, the step status in text and JSON explains
the outcome. The process exit code describes the whole invocation.

| Status | Exit | Meaning |
| --- | ---: | --- |
| passed | 0 | All required checks passed and mapped tests ran. |
| untested | 0 | Other checks passed. There was no mapped test or tests were explicitly disabled. No test proof is recorded. |
| failed | 3 | A check found a defect or the runner reported a test failure. |
| timeout | 124 | The supervisor reached the idle deadline. |
| unverified | 3 | A runner reported no completion, or a file had no cases collected or all cases skipped or deselected. |
| unavailable_runner | 3 | The test command could not start. |

Usage errors return 2. A child process exiting with code 124 alone does not
establish that the supervisor timed it out. A failed, incomplete or timed-out
attempt invalidates an earlier successful receipt for the same selection.

## Node test files

Native Node tests run together in one invocation. The event reporter follows
each active file worker independently. A busy file cannot keep a stalled
sibling alive. Only an executed test supplies evidence. Skipped and todo
cases do not. Unsupported runtimes that never report completion or per-file
execution leave the selection unverified. The ordinary spec reporter still
supplies test diagnostics.

## Mapping a source file to shared tests

The workspace owner can map a source file to tests whose names differ.
Use exact workspace-relative paths for both sides, including the repository
folder in a container workspace. A mapping cannot cross into a sibling repo.

```toml
[verify.mappings]
"backend/src/queue.py" = ["backend/tests/test_delivery.py"]
"frontend/ui.mjs" = ["frontend/ui.spec.mjs"]
```

These tests join explicitly selected files and matching neighbors. Each file
runs once per attempt, even if several sources share it. A missing mapped
file is a configuration error. Unmapped sources appear under `untested`,
including when other files in the selection have tests. The review context
uses this same selection.
