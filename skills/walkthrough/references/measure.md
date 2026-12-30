# Judge a measured journey

Compare matched runs. A script verifies mechanics. Its timing cannot establish
how quickly people work. Use observations from real participants for human
productivity claims. A recorded take gives the viewer reading time, so it
supports no claim about effort. Measure in a separate run.

## Choose a baseline

Use the same starting data, policy, account permissions, build conditions,
device, viewport, connection and cache state on both revisions. Put a stable
opaque identifier for these conditions in the fixture and runtime fields.
Test cold starts and repeat visits separately. Preserve every attempt, including
the ones that reached the wrong record or looked complete too early.

Use limits agreed for this job. An extra confirmation before an irreversible
action can be valuable. A repeated confirmation for the same choice rarely is.
Measure whether an operator can make the decision without looking elsewhere.
If no valid earlier observation exists, use a plan with no baseline and no
relative thresholds. Report absolute observations only.

## Collect and compare

Follow this sequence with private inputs.

1. Write the plan down as in the [example](example/plan.json). Give an
   evaluator only the task and the starting state of the intended case.
   Look for clues in it first.
2. Collect the baseline and candidate separately. Have the project driver
   compare the actual role, environment and starting state with the plan.
   Mark the action, visible outcome, reload and independent persisted read.
   Use a separate denied role. For multiple records compare actual member
   identities as well as counts. Save one private receipt per case.
3. Check each group of competing controls before using it. Measure application
   waits, clicks, key presses and repeated field changes. Observe assistance,
   mistakes and backtracking. Stop the interaction clock before control checks.
4. Compare the two runs case by case under the same conditions. Include
   failed and abandoned attempts. Separate
   human, blind-agent and scripted results. A scripted change measures the
   tested path. Never extrapolate it into time saved by real people.
5. After the blind task, an independent reviewer rates each case by the
   [review criteria](review-person.md). Each case needs its own evidence.
   An unseen criterion stays open.
6. Keep separate checks for application authority, calculations, permissions,
   integration and deployment. A measured journey replaces none of them.

## If something fails

Name the step, observed effect, missing evidence and next check. Keep an
unconfirmed write in doubt until a fresh read establishes its outcome.
Never retry by changing the request identity. A successful retry must not
erase the first failure. Reproduce the issue against the earlier revision
and add a repeatable case. Keep sensitive observations and links out of
public logs, reusable prompts and example files.

A retry is a planned case in a permitted test environment, with the same
request identity. Never retry while the result is unknown.
