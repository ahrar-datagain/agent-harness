# Mapped test runs

Run `harness verify-changed` with the changed paths and any additional test
files that exercise them. Use `--no-cache` to repeat the checks instead of
using a fresh receipt. A test file supplied explicitly joins the same batch
as the tests discovered from source files.

The harness needs Git 2.54.0 or newer
([why, and how to get it](protect-a-repository.md#which-git-it-needs)). For portable proof
the verifier uses `git cat-file --batch-check` with `%(objectmode)` and
`-Z` to read file modes and object IDs from the recorded tree. If Git
cannot read that format, the test result still stands, but it cannot
prove the tree, and a [strict check](#strict-landing-and-submission) does not pass. Run `harness doctor` and check repository access, then rerun
`harness verify --no-cache` on the same source paths.

## When a result can be used again

After this update every cached verification misses once. Run verification
again to produce a current receipt. An older installation cannot repair
proof it already accepted by receipt ID. Mapped pytest runs no longer
write bytecode into the checkout. The local pytest signature changes from
`mapped-v2` to `mapped-pytest-v3` in the same update. Mapped pytest drops
`PYTHONOPTIMIZE`, `PYTHONWARNINGS` and `PYTEST_DISABLE_PLUGIN_AUTOLOAD`
from the caller's environment. Source assertions stay enabled. Set warning
and plugin options in the project configuration or declared pytest command.

The verifier checks uncommitted changes outside the selected paths, including
staged entries, deletions and untracked files. A change to a document also
invalidates the result. Unchanged local edits allow a local cache hit. For
proof by branch alone, verify in a checkout without edits outside the paths
being verified. If other files change during a run, the executed result
stands. The receipt cannot be reused. The command shows a count and a sample
of changed paths so you can move generated files outside the checkout.

The verifier reads all untracked files that Git reports before and after
the tests. On one local checkout, a single snapshot of 1,000 untracked
files totaling 4,096,000 bytes took 0.36 seconds (median of five runs).
Move large generated directories outside the checkout or ignore them in
Git when the tests do not depend on them.

The verifier checks ignored pytest configuration and conftest.py files
and Node package.json files from each selected test up to the repository
root. Other ignored files, installed packages behind a lockfile and files
outside the repository are outside this check. Without Git, only the targets,
selected tests and loader filenames are bound. Use `--no-cache` to check a
change outside those boundaries. For Python, only the repository root's
`uv.lock` is a bound lockfile. Uncommitted changes to other Python lockfiles
or a nested `uv.lock` count as surroundings when Git reports them. Node
binds the root `package-lock.json`, `pnpm-lock.yaml` and `yarn.lock`.

## Reading the verification proof

The `verification_proof` object in `harness verify --json` and landing
JSON gives the `code`, `paths`, `path_count`, `message` and `grade`.
For a sample, `paths` contains up to three names and `path_count` gives
the total. Only the command that runs the tests shows a sample of unrelated
files. The receipt keeps their count. A cache hit or later close omits their
names, including names saved by earlier versions. Those older names remain
in the underlying local store until the receipt expires and is pruned.
If Git cannot hash a batch, the sample identifies inputs to
that batch. The failing file may be outside the sample.

A tested result with an empty code and grade `exact_tree` means the
bound inputs matched the tree under Git's conversion rules and Git
reported no other file differences during the checks. Git can miss an
ignored helper or edits to a file marked `skip-worktree`. Dependencies,
interpreter switches and other state outside the tree can also change
the result. Only running on a clean export isolates the run from extra
checkout files. The execution environment still matters.

A linked checkout takes its live settings from the owning workspace.
For proof, the verifier checks the first committed settings in owner order.
Deleting a working file cannot hide a committed owner policy. In a plain
container with its own settings outside Git, the container's policy overrides
the member's file for both execution and proof. Changes there have no
history or approval from a landing line, so keep the settings in a repository
or accept that limitation.

Verification trusts `origin/qa`, `origin/main` and `origin/master`. Keep
`qa` reserved for integration, since pushing a branch with that name makes
it a trusted line. If the root checkout follows one of the three, that
upstream wins. The recorded default of `origin` is also trusted. Otherwise
the fallback order is `origin/qa`, `origin/main`, `origin/master`, then the
recorded default. Another remote's default counts only when it is the sole
remote. Without remote branches the order is local `main`, `master`, then
`HEAD`.

Only the settings committed on the trusted line may redirect verification
to another cached line. If that line has no settings, the first policy
still applies. Editing the working file or pushing an ordinary feature
branch with its own upstream cannot select the policy.

If remote branches exist but Git cannot identify the line, run
`git remote set-head origin --auto` in the owning repository and retry.
A missing configured line, damaged repository or unreadable policy cannot
establish a match. Check the nearest Git directory in or above the settings
folder.

The run must cover each required test for the source that selects it, using
the required runner command. Additional tests on a branch are welcome.
Settings for unrelated sources leave that comparison unchanged. If a
requirement is missing, a fresh local check can still pass with a warning.
Strict hand-in, proof at close and landing with `--run-tests` all refuse a
missing requirement, even when the run itself recorded the omission.
Run with the settings on the line named in the message. To rename a test,
first land the new test and its mapping while keeping the old file. Then
land the source change and remove the old test.

If the landing line has no settings file yet, the first one can add test
mappings. Its command must still match the default pytest or Node command
to supply proof. A plain container outside Git can declare the command it
needs and uses the digest comparison below.

Approval covers the mappings and test command in `.harness.toml`.
It does not approve the contents of `pytest.ini` or the test framework's
other configuration. Those files can still change selection, for example
through `addopts`. Review changes to them separately.

Where Git holds no version, compare the effective mapping for each subject
and the member's commands with what the run recorded. A real change means
that the earlier run cannot count. Comments, key order, repeated test names
and unrelated sections do not change this comparison. Rows predating the
path-specific digest need a matching workspace settings digest or a fresh
run. A change that was already present when work began and stays in place
through verification and close cannot be detected this way.

For settings outside Git, hand-in and close compare the effective workspace
mappings and commands with the digest saved at work start. A change prints
both digests and their observation times in one warning. This warning never
blocks a hand-in or a close. Older items have no starting digest and get no warning. Resuming
an existing item preserves its original observation. The warning records
neither the contents of the file nor the exact moment it was edited.

The grade from `proof_plan.recorded` describes the original run. Reading
it does not recheck the proof or look for a later failure. In particular,
a landing that reuses a cached pass can miss a later failed run. A null
grade gives no tested proof. The proof object itself can be null when
there is no tested result to describe.

| Code | Meaning | Grade |
| --- | --- | --- |
| `proof_landing_line_missing` | Record the remote default with `git remote set-head origin --auto`. | null |
| `proof_git_unavailable` | Git could not read the proof inventory. Check Git and repository access. | null |
| `proof_policy_dirty` | The recorded plan no longer meets the owning workspace's committed requirements. | null |
| `proof_inputs_unbound` | The run could not establish that its inputs matched the tree. | null |
| `proof_surroundings_local` | Inputs matched, but other files or settings differed or their state was uncertain. | `surroundings` |
| `proof_identity_missing` | A historical tested run predates portable identities. | `legacy` |
| `test_plan_changed` | Today's settings require different tests or a different runner. | null |
| `no_executed_tests` | The receipt lacks evidence of the required test run. | null |
| `failed_later` | A later check that was given one of the same files failed on the same tree. | null |
| `proof_stale` | The proof expired or its timestamp is in the future. | null |
| `proof_other_targets` | The recorded check covered a different set of paths. | null |
| `proof_missing` | No tested receipt was found for this tree and selection. | null |

For a repository inside a multi-repository workspace, a branch name
can miss a receipt because the workspace records paths with the member
prefix. Give `harness land --run-tests` the path to the clean task
checkout as its source and keep the same `--repo` selection. That
landing runs the member's tests with the mappings and runner declared by
the owning workspace. Use member-relative paths inside the checkout and
member-prefixed paths from the container.

A landing with `--run-tests` asks the source commit which tests belong to it, by
the settings that hold here and by its own `.harness.toml`. A deleted file, both
names of a renamed one and a path that gets other tests there count as changed.
Each of these tests has to have run. A failed check of the same content stops the
landing until a newer one passes with the same files and tests, in the checkout or
in the folder around several repositories. A failure in another repository alone
does not count. A landing by path reads whole files, and `harness verify` compares
lines, so what failed there in a whole file needs a landing by path to pass. Only if
no test belongs to it and no check has failed, it lands and says so.

## Deleted paths in strict checks

Strict submission checks every declared path, even when `--files` names
a subset. The verifier first checks the index, changes relative to HEAD
and the comparison tree. Before the first commit only the index can
establish a deletion. When there is one common ancestor with the landing
line, its tree also identifies mapped tests that must be accounted for.

For unresolved names the verifier searches the available history of
`HEAD` for the exact deleted paths, including old names in renames.
A removal can already be on the landing line. The search also works
without a line or a unique common ancestor. It runs once per affected
repository and its cost grows with the history reachable from `HEAD`.
The search excludes merge commits, so a removal made only by a merge
cannot be proved by this search. A shallow checkout can lack an earlier
removal. Fetch the missing history before retrying. If Git times out,
retry when the machine is less busy.

Name individual deleted files, including any removed tests. If a mapped
test remains in the index or comparison tree but is missing on disk,
restore it or include its deletion in the check. A file marked
`skip-worktree` or `assume-unchanged` can be absent while Git still
tracks it. Resolve the flag before claiming a deletion.
A confirmed deletion still runs surviving mapped tests. If none remain,
strict mode requires no test for that deletion.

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
| usage_error | 2 | No paths were selected in text or JSON mode. |
| failed | 3 | A check found a defect or the runner reported a test failure. |
| timeout | 124 | The supervisor reached the idle deadline. |
| unverified | 3 | A runner reported no completion, or a file had no cases collected or all cases skipped or deselected. |
| unavailable_runner | 3 | The test command could not start. |

Usage errors return 2. A child process exiting with code 124 alone does not
establish that the supervisor timed it out. A failed, incomplete or timed-out
attempt invalidates an earlier successful receipt for the same selection.

### Which test files ran

Each new mapped step in the JSON report and receipt carries an `execution`
object with `schema: 1`. Its `selected_count` gives the number of paths at
the end of the step's `command`, immediately after `--`. When there was no
test command or a Node version probe stopped the run, use the explicit
`execution.selected` list instead. Paths are relative to the step's repository.

`execution.attempts` is in run order, including a failed first attempt
when the runner retried. Each entry has its own `status` and `duration_ms`.
`complete: true` means every selected file produced a positive event.
Otherwise `observed_indexes` lists the zero-based positions with positive
events. A missing position means execution is unknown. Pytest reports
non-skipped calls, including failures. Node supplies positive evidence
only for passing cases. A failed Node file can therefore have no evidence.

`stream_complete` says whether the reporter finished cleanly. Pytest and
inline Node report individual calls or cases as they happen. In isolated
Node runs the last file summary wins, even if it arrives after the worker
finishes. Those summaries remain provisional until the stream ends. If
the stream is cut before then, even a file with a passing summary has
unknown execution. Neither completeness flag determines the verdict.
Older or cached steps without this object have unknown file-level evidence.

## Node test files

Native Node tests run together in one invocation. The event reporter follows
each active file worker independently. A busy file cannot keep a stalled
sibling alive. Only an executed test supplies evidence. Skipped and todo
cases do not. Unsupported runtimes that never report completion or per-file
execution leave the selection unverified. The ordinary spec reporter still
supplies test diagnostics.

CI reads the repository's Node line from `.node-version`. The mapped runner
requires Node 22.10.0 or later. It reports the executable and version, and
marks other lines than those we check with, without refusing them. Missing or malformed
execution evidence leaves the run unverified. Under process isolation it
counts a pass only from the file's own summary. Without isolation it uses completed cases
with source locations. Empty modules and skipped-only files do not qualify.
Pyright may use its bundled Node independently of this selection.

## Which changes select a test in this repository

A test should run when a source file it exercises changes. Adjacent test
names are automatic. For a shared test or one in a nested directory, add
the paths of the real sources to `[verify.mappings]`. A source without a test
is fine: this repository has [at most 100 test files](release-check.md#at-most-100-test-files).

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

### Finding gaps in the selection

Run `harness verify --unmapped` to list Python and JavaScript/TypeScript
sources for which the normal filename rules and mappings select no tests.
The inventory includes new, nonignored files in each checkout. It excludes
test files, declared test targets and pytest's `conftest.py`. It runs no tests
and creates no verification receipt. Add `--json` for `count` and `unmapped`.

For a normal verification, `import_gaps.sources` lists each changed Python
module, the count of direct importing tests outside the combined selection
and up to ten names. In JSON, `import_gaps.tests` contains the complete,
sorted list of missed test files, each once across all sources. The text
report shows how many additional files appear in JSON. Add the suggested
line under `[verify.mappings]`, replacing the entry for that source if
present. It keeps existing mappings. With `--no-tests`, first omit that
flag to enable normal selection.

A test selected through a second source or passed explicitly counts as
selected for the whole run. A missed test importing two changed modules
appears under both, once in the distinct total. The receipt records that
total as `unselected_importers` for land-check. A cached receipt keeps its
original count while verification recomputes the advice from current files.
Old receipts, incomplete scans and selections without Python sources have
a null count. Zero missed imports can coexist with an `untested` source
when no test imports it.

This advice leaves exit codes and test selection unchanged. It recognizes
static Python imports in `test_*.py`, `*_test.py` and mapped Python tests
within the same checkout. When import roots vary, a dotted name can match
more than one package with the same suffix. Bare module names under a
nested root other than `src` can be missed, as can dynamic imports,
indirect calls, custom discovery and JavaScript/TypeScript imports.
An import alone does not show that a test exercised the changed behavior.

## Strict landing and submission

`harness land-check --strict` and `harness work submit --strict` check
which selected test files ran and passed in the recorded attempt. A
matching filename, workspace mapping or import does not show that the
test called the changed code. For example, a test with the same name in
another package might call a different module.

Strict mode asks only for tests that are there. A source that no filename or
mapping gives a test needs none, and nobody has to write one for a change.
If a test does belong to a target, or is named itself, it has to run. Missing
evidence then blocks with exit 3 in text and JSON.
For a confirmed deletion, surviving mapped tests still run. All other
safety checks still apply.

A test with an unrelated name can import a removed module and fail at
collection even after strict checks pass. Include that test explicitly
or declare a mapping so the verifier selects it.

Strict mode never starts a test only because it imports the source. Name it
too: `harness land-check --strict queue.py tests/test_delivery.py`. For a test
with an unrecognized filename, add a mapping in the owner's file. Keep the
member prefix there even when running a strict check from the member checkout.

An explicit test must itself run. A skipped or filtered-out file cannot
supply evidence. A cached result missing current file evidence triggers
one fresh verification. If the run passed but evidence is missing, a strict
submission leaves the work item, receipt history and outbound queue untouched.
Failed, timed-out and unverified attempts still enter verification history.

What the tests read in a repository has to match the tree being checked. An
edit that is not in the check refuses it, also when files outside that
repository are checked with it. A folder without Git, such as the one around
several repositories, has no commit to compare its files with. A strict check
runs their tests, does not compare the files and names them in its note. That
alone refuses nothing. If the approved settings of a repository ask for a test
that was not selected, `harness work submit --strict` refuses for that reason,
with such files in the check or without them. `harness land-check --strict` does
not compare those settings.

A file counts as one in a folder without Git only if no `.git` of any kind stands
between the two. A workspace sees the repositories right below it. If there is one
further down, or a `.git` that leads nowhere, the strict check refuses its files,
names that `.git` and says which `--workspace` to use.

## Repository commands

Each batch starts in the actual checkout that owns its paths. The current
directory of the caller and the Python running the CLI do not select a test
runner. A repository declaring pytest via pytest.ini, pytest.toml, setup.cfg,
tox.ini or the pytest table in pyproject.toml uses its own .venv/bin/python
or venv/bin/python with -m pytest. An exact native node --test script in the
root package.json selects the Node reporter. No shell script is evaluated.

Override either in the owning workspace's policy. Use "." for a single
checkout, or name each repository relative to the container. Commands are
argument arrays. Omit test paths, which come from the selection. Use
repository-relative executables for virtual environments. A bare node uses
the checkout's local binary directory followed by the host search path.

```toml
[verify.commands.backend]
pytest = ["tools/bin/python", "-m", "pytest", "--strict-markers"]

[verify.commands.frontend]
node = ["node", "--test"]
```

A mapped selection without a declared command reports
`no test command known for <repo>` and exits 3 as unverified. A declared
executable that cannot start reports unavailable_runner and exits 3.
Checks in other repositories still run. A partial selection never certifies
the combined result. Reuse requires matching commands, interpreter identity,
selected test paths and contents, project settings and timeout policy.
Changing the Node reporter also invalidates earlier Node results.
Historical receipts remain readable but cannot substitute for these checks.

Pass individual files to `verify-changed` and `land-check`. Both commands
reject folder arguments, including a folder mixed with named files, with
exit 2. This keeps unrelated edits out of path-scoped receipts. No partial
receipt or staging suggestion is produced for that invocation.

From a member checkout, use the same relative file names as in the shell.
An existing member file takes precedence over a same-named container file.
Workspace-relative names still work when the member has no matching path.
With `--workspace`, relative names start at that explicit root. A supplied
path outside the workspace is a usage error, distinct from an empty selection.

## New and older findings

The quick commands compare the selected files with HEAD in a shared checkout
or a merge base with the canonical checkout in a linked worktree. With
several best common ancestors, Git chooses one. With no common ancestor,
every finding in the selection counts as new. In a shallow clone the common
commit can be missing because the history was fetched in part. The comparison
is then unverified and says so: run `git fetch --unshallow`. A failed Git
read leaves it unverified too. The commands run the same architectural
rules, local leak policy and formatter on both
sides. An occurrence already present in the base is listed under
`older_findings` and counted in `older_count`. A copy that increases the
count is new. Removing a finding does not grant credit for a different one.
The commands use Git rename detection and match moved statements by rule
and code instead of line number. An incomplete comparison is unverified.
A Python file that could not be parsed before has no older findings of Ruff
and of the code sensors. So after the repair of a syntax error, all that they
find in that file is new, and a `[note]` names it. The others are compared as
usual.
The review packet still refuses to emit private material.

Check the older count even on a passing run. It describes remaining cleanup.
A quick-check receipt is bound to the comparison. It cannot certify a
whole-tree release check. Standalone scans and branch-landing ranges retain
their existing behavior.

Ruff lint uses the same occurrence comparison as formatting and sensors.
Both revisions are checked. For example, removing the last use of a name
can make an unchanged import newly unused. Such a finding still blocks.
Reports give the rule and current location without copying the source text.
Each machine uses its own Ruff, and versions differ in what they find by
default. A repository that wants the same answer everywhere names its rules.

Pyright, ESLint and Oxlint can depend on project imports, plugins and
configuration beyond the selected files. The quick checks cannot reconstruct
those inputs from the selected parent files. These steps show `not compared`
in text and JSON. Their errors still block, including errors on unchanged
lines caused by changed dependencies.
