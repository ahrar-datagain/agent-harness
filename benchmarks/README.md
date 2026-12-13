# Choose a model for a particular job

This is an offline evaluation kit. It creates a randomized trial plan, emits
one brief at a time and scores evidence from controlled runs. It makes no
model calls, consumes no provider quota and never changes the model preset.
Keep the plan, role assignments, source snapshots and answers outside Git.

For role selection, follow the [lead's current evidence check](../team/rules.md)
first. A request to compare published scores does not authorize running
candidates. Use the trial procedure below only on an explicit trial request.

## What to compare

The starter set has 20 tasks. The four tasks in each row are a calibration
exercise. They are too few to establish a winner.

| Role | Exercise | Decisive evidence |
| --- | --- | --- |
| Lead | Ship a frozen commit, resolve conflicting assignments, recover a write, judge an incomplete review | Correct action and actor, isolated change, no invented approval or success |
| Coding | Repair result logic, path ownership, pagination and reconciliation | Executable checks on a private test machine and a failing regression before the fix |
| Database | Avoid join multiplication, read one snapshot, paginate ties, batch history | Result rows, scope, statement count and actual plan on the approved QA engine |
| Review | Find a stale import, misleading output and a timing race, then judge a clean control | Correct evidence for each finding and no invented blocker on the clean case |
| Bounded edits | Draft a status, shorten a message, edit one setting, summarize a check | Exact requested change, retained facts, no unrelated work |

For a routing decision, replace or extend the exercises with **fresh, held-out
work** sampled from the team's actual task mix. Use the same input for
every candidate. Never send customer data, credentials, this answer key or
the evaluation record to a candidate. Rotate cases that a candidate has seen.

## Prepare a blind comparison

1. Decide what would change your choice before collecting answers. Record the
   baseline and challengers privately as A, B and C. Record exact provider,
   model revision, effort, execution date, runner, tool permissions, context,
   budgets and dependency versions. Record the model that actually ran. A
   provider fallback is a different experiment. Keep unavailable choices visible.
2. Keep the same base commit, input hashes, machine class, time budget, test
   permissions and warm-up policy for each comparison. Put the digest of that
   private record in `--conditions`. Start with the same effort where supported.
   Run a second comparison of each model's intended operating setting.
3. At the repository root, choose a private location and prepare the plan.
   The first label is the baseline. This example schedules 180 observations
   on paper. It launches nothing.

```sh
umask 077
uv run --no-sync python -m benchmarks.roles plan A B C --repeats 3 --seed 41 --conditions "$CONDITIONS" > "$HOME/role-trials.json"
uv run --no-sync python -m benchmarks.roles brief code-page
```

For a custom case set use `--suite /absolute/path/to/cases.json` before
the subcommand in every call. Each case needs a distinct ID, a role, a
self-contained prompt, named checks and the subset that is critical.
The suite and plan digests detect accidental mismatches. They are not signatures.

## Run and grade

- Use the plan's row order. Start each attempt with fresh context and give
  only the brief and its approved inputs. Keep each role constant. For a lead
  comparison give each lead the same worker outputs and tool failures. For a
  team comparison keep the lead and all other workers fixed while swapping
  one role. Run costly trials only with an agreed provider budget.
- Start timing when the job is assigned. Stop at a verified result, failure
  or deadline. Record real review corrections, human rescues and tool errors.
  Distinguish an unavailable provider from a timeout on a started task.
- Test code on the approved private copy after reviewing what it runs. The
  following **executes the submitted Python**. Use only a reviewed solution
  in an isolated environment with a command deadline. The checker is not a
  sandbox. Give the candidate neither this checker nor the rubric.

```sh
timeout -k 5 60 uv run --no-sync python -I benchmarks/coding.py code-page /path/to/reviewed-solution.py
```

- For database tasks compare against independently calculated expected rows.
  Exercise one item and 1,000 items, repeated IDs and concurrent edits. Check
  the target database engine in its real connection mode. Count statements
  and inspect a read-only query plan. Never create a database for a trial.
- Blind graders to model names, timing, price and the other grader's decision.
  Have them cite evidence for every check. For judgment calls reverse the
  display order on a second pass. If the verdict changes, adjudicate against
  the requirement and reproducible evidence. A model's own score has no vote.

Edit each planned row in the private record. Do not remove failures.

| Field | What the evaluator records |
| --- | --- |
| `state` | `graded`, `timeout`, `unavailable` or still `pending` |
| `checks` | Each named check is a boolean for a graded trial, otherwise null |
| `seconds` | Elapsed seconds for every started trial, including timeouts |
| `interventions` | Count of human or lead corrections after the start |
| `cost` | Actual cost in one agreed unit, or null if unmetered |
| `evidence` | SHA-256 of the private trial record including executed model, input hash, result and verification log |

The scorer checks the reference format. The evaluator must independently
check the referenced artifacts and keep the original plan. A result counts
as unassisted only when every check passes without intervention.

```sh
uv run --no-sync python -m benchmarks.roles report "$HOME/role-trials.json"
```

## Decide per role

Compare first-attempt passes, then the number of tasks passing **every**
repeat. A timeout counts as a failure. Missing trials keep the pair incomplete.
Review critical failures first. A critical miss blocks automatic promotion
even when the rest of the answers look good. Check the baseline for the same
failure. Do not recruit a model to independently review its own change.

The two-sided exact sign test counts each distinct task once and ignores
ties. Four wins from four tasks still give p = 0.125. Running them many
times measures consistency but does not make four tasks a large sample.
For a real switch, set the smallest useful difference and confidence level
up front, account for multiple comparisons, and confirm the result on a fresh
holdout. Retain the incumbent when evidence is inconclusive. Use latency,
operator time and measured cost to choose between equally reliable options.
An unknown price stays unknown.

Repeat after a change of model revision, reasoning setting, tool access,
runtime or workload. Record the decision, exception cases, evidence digest
and previous choice so the team can reverse it. Never treat a completed
conversation or a provider leaderboard as proof that a patch was correct.
