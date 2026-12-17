# Judge a measured journey

The Harness CLI is optional for manual review. With it, follow this sequence
using private inputs. Full input contracts are in the harness checkout under
`docs/ux.md`. The collector is `integrations/playwright/ux.mjs`.

1. Validate the [plan](example/plan.json). Before giving the task to an
   evaluator run `harness ux inspect --plan PLAN --brief --case 1`.
   Inspect the brief for clues. Share only the intended case.
2. Collect the baseline and candidate separately. Have the project driver
   compare the actual role, environment and starting state with the plan.
   Mark the action, visible outcome, reload and independent persisted read.
   Use a separate denied role. For multiple records compare actual member
   identities as well as counts. Save one private receipt per case.
3. Check each group of competing controls before using it. Measure application
   waits, clicks, key presses and repeated field changes. Observe assistance,
   mistakes and backtracking. Stop the interaction clock before control checks.
4. Use `harness ux baseline`, `walk` and `compare` with the matching inputs.
   Keep the same conditions. Include failed and abandoned attempts. Separate
   human, blind-agent and scripted results. A scripted change measures the
   tested path. Never extrapolate it into time saved by real people.
5. After the blind task, an independent reviewer can request an unrated form
   with `harness ux review --template`. Use the [review criteria](review.md).
   Each case needs its own evidence. An unseen criterion stays open.
6. A trusted job runs `harness ux verify` on approved inputs with externally
   supplied digests and the exact revision. Preserve separate checks for
   application authority, money, permissions, integration and deployment.

## If something fails

Name the step, observed effect, missing evidence and next check. Keep an
unconfirmed write in doubt until a fresh read establishes its outcome.
Never retry by changing the request identity. A successful retry must not
erase the first failure. Reproduce the issue against the earlier revision
and add a repeatable case. Keep sensitive observations and links out of
public logs, reusable prompts and example files.
