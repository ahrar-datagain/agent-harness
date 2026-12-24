# Measure a user journey

Use [Walkthrough](../skills/walkthrough/SKILL.md) when a change affects a
decision, the steps to complete work, or an established interaction.
Project data and rules belong with the project. This repository supplies
the checks, a browser helper, a synthetic example and a review process.

## Try it locally

Run from the Harness checkout after [setup](../CONTRIBUTING.md#set-up).
Use the absolute path to the checkout's `.venv/bin/harness` when working in
another repository. An application is unnecessary for the example.

```sh
H=.venv/bin/harness
P=skills/walkthrough/references/example/plan.json
"$H" ux plan --plan "$P"
"$H" ux inspect --plan "$P" --brief --case 1
"$H" ux inventory --root path/to/frontend --patterns skills/walkthrough/references/example/patterns.json
```

With local Chrome, Node 22+ and npm installed, run the browser calibration.

```sh
npm ci --prefix integrations/playwright --no-audit --no-fund --ignore-scripts
node --test integrations/playwright/ux.test.mjs
bash integrations/playwright/check.sh
```

An isolated fixture first shows four controls with the same label. The
first is unique and the other three repeat it. The corrected group names
the work and the excluded items. Keyboard activation, a reload, a denied
write and a retry each exercise the same fixture. Compare one, fourteen
and one thousand items. The fixture never contacts a project service.
Its results cannot pass release verification.

## Define the task

[The example](../skills/walkthrough/references/example/plan.json) is a
complete JSON plan. Record one role and one sample per case. Add a new
case ID for each additional role, attempt, viewport or input shape. Make
an explicit case for the most consequential failure. Keep the approved
case list outside the proposed changes. Record the request, business
rules and who verified them in the private project record.

- Set `basis` to `observed`, `owner-confirmed`, `inferred` or `unverified`.
  Preserve the open question when an assumption is still a hypothesis.
- Give the independent participant the output of `inspect --brief --case N`
  for their one-based case number. Use neutral fixture names. Review the
  wording before sending. With no case number the brief lists all participants.
- Use `scripted` for repeatable interaction checks, `blind-agent` for a fresh
  agent with only the goal, and `human` for a participant. Obtain appropriate
  consent and project authority first. Never claim human time savings from
  automation. Distinguish the actual operator from the person who wrote the change.
- Specify effective role, scope and fixture aliases. Keep the real mapping
  in an authorized verifier. Bind the input, permissions, device, build
  conditions and cache state there. Demonstrate a second role cannot change
  the same records. Check that the selected identities match the actual
  affected and held records with `members` for all multi-item cases.
- Approval, accessibility and correctness are independent of effort. Set
  `maximum` to an agreed absolute limit or null, and `increase` to the largest
  permitted candidate minus baseline change or null. Use null for every
  relative limit when `baseline` is false. Budgets are per case, in native
  counts or milliseconds. Use an empty limits list while measuring an
  unfamiliar task. The example's numbers have no effect on other plans.

The [pattern catalog](../skills/walkthrough/references/example/patterns.json)
classifies each component name as approved, specialized, legacy or deprecated.
The inventory counts files in plan order, including a file once per matching
pattern. One file can contain multiple signals. Use `--include-scripts` for
JavaScript and TypeScript helpers. Add `--paths` for a private
list with names and migration guidance. Source matching uses tags and
filename extensions. It can miss aliases, composed controls and generated
markup, and mistake a comment for a component. Symlinks and common build
directories are skipped. Unreadable sources and empty scans are incomplete.
Use the findings to select real flows for review. A text match cannot block
release by itself.

## Collect the evidence

Import [the Playwright helper](../integrations/playwright/ux.mjs) into a
trusted project test. [The runnable example](../integrations/playwright/example.mjs)
shows the order of the calls. The project owns the browser, setup, assertions,
authentication, readback and guaranteed teardown. Isolate each role. For
private QA derive identity and revision from independent sources and verify
the actual serving build. Do not copy planned role names into observations
without checking them. Retain the original application evidence privately.

1. Begin after setup with `beginTask(page, context)`. The context supplies
   `id, role, scope, fixture, mode, items, operator`. The top-level page
   supplies its actual width and height. Start at the same task boundary in
   each run. Keep one task per page.
2. Before acting, call `await task.choices(locator)` on each visible group of
   competing actions. A visible duplicate label, duplicate estimated accessible
   name, unnamed action or empty group needs attention. Inspect icon-only
   controls, dynamically opened menus and screen-reader output manually.
   The helper compares names inside the browser and sends only counts. It
   cannot infer that two actions have the same business meaning.
3. Call `task.check(name, boolean)` for the real observation of each required
   condition. The core sequence is `before`, `action`, `visible`, `reload`,
   `persisted`. Also record `denied` using an independently authenticated
   negative control. A previous failed check stays failed. Never call
   `check("choice", true)`. The group inspection owns that result. The
   [check names](../packages/harness-core/src/harness_core/ux/model.py) cover
   recovery, scope, membership, keyboard use, responsive layouts and other
   risks. An unknown check is invalid.
4. Use `await task.waitFor(condition)` around application waits only. Nested
   waits are refused. Call `task.mark("backtracks")`, `mark("mistakes")`,
   `mark("dialogs")` or `mark("assists")` when an observer sees them.
   The helper counts main-frame navigations (including a page load or reload
   inside the timed interval) and popups. It excludes zero-detail clicks
   such as keyboard activations already counted by keydown. Trusted pointer
   clicks, key presses and committed changes concern the top-level document. Repeated
   entries count the same element across changes. Remounts, separate frames,
   closed shadow roots and other tabs require project-specific checks.
5. Call `await task.endInteraction()` at the user's stopping point before
   independent reloads and service checks. Otherwise `finish` ends the clock.
   Active time is elapsed time less marked waits. It includes anything else
   between the boundaries, including script overhead. Keep measurement methods
   consistent. Discuss repeat observations with real users before interpreting
   them. A failed or interrupted task needs an explicit record.
6. Call `await task.finish({visible, persisted, belief, evidence})` with
   independently measured counts, an observation of `done`, `abandoned`,
   `unsure` or `unknown`, and the SHA-256 of a unique private artifact.
   Human and blind-agent samples require a known belief. Retain a mistaken
   success even when a later retry recovers. The helper does not record page
   text, typed values, URLs or media. Keep context labels opaque.
7. Emit a single JSON document with `report({plan, revision, writer, venue,
   runtime}, rows)`. Pass the exact plan bytes. Use a full commit ID, stable
   opaque actor IDs (64 lowercase hex characters), `fixture` or `private-qa`,
   and a runtime identifier for comparable conditions. Store approved evidence
   in a private directory, named by its SHA-256 without a file extension. A
   digest is not a confidentiality control. Avoid hashing low-entropy secrets.

## Evaluate and review

```sh
"$H" ux baseline --plan "$PLAN" --run "$OLD"
"$H" ux walk --plan "$PLAN" --run "$NEW"
"$H" ux compare --plan "$PLAN" --run "$NEW" --baseline "$OLD"
"$H" ux review --plan "$PLAN" --run "$NEW" --baseline "$OLD" --template
"$H" ux review --plan "$PLAN" --run "$NEW" --baseline "$OLD" --review "$REVIEW"
```

The commands consume observations. They never run application code from a
plan. The case numbers in a summary use plan order. Omit the baseline flags
for a plan without an earlier observation. A baseline can record defects.
An incomplete comparison, mismatched scope, stale revision, failed condition
or budget regression holds the result. A failed completion cannot establish
a time saving. Inspect each case and the number of failed attempts.

Generate the private review template only after the evaluator attempted the
task. It starts with no reviewer and no evidence. An independent reviewer
records their verified actor ID, a distinct artifact digest for each case,
whether the evaluator saw only the goal, and the six [review dimensions](../skills/walkthrough/references/review-person.md).
Use `pass`, `change` or `unseen`. The reviewer must be separate from the
author and the measured operator. Record the concrete observation and requested
change in the private artifact. Each unobserved dimension stays open.

## Use in a protected job

```sh
"$H" ux verify --revision "$REVISION" --evidence-dir "$EVIDENCE" \
  --plan "$PLAN" --plan-sha256 "$PLAN_PIN" \
  --baseline "$OLD" --baseline-sha256 "$OLD_PIN" \
  --run "$NEW" --run-sha256 "$NEW_PIN" \
  --review "$REVIEW" --review-sha256 "$REVIEW_PIN"
```

Exit 0 means the requested stage completed, 2 signals invalid input, and
3 holds an incomplete or failed check. A successful baseline only records a
measurement. A template is never a review. The release check rejects fixture
runs, repeated evidence, missing files, changed bytes and mismatched approvals.

Supply trusted pins from the approved plan, baseline job, candidate collector
and independent review job. Never calculate all four from files supplied
by the change and call that approval. Pin the [composite action](../.github/actions/ux-check/action.yml)
and its environment to an independently reviewed checkout. Have the job
install its frozen workspace before running it. Set an appropriate job timeout.
Do not run an untrusted pull request with private evidence or credentials.

The CLI checks consistency and integrity, including the existence of evidence.
It cannot authenticate the claim inside an arbitrary artifact. For an existing
private decision workflow, wrap the project's independent journey verifier in
[UXJourneyVerifier](../packages/harness-core/src/harness_core/ux/release.py).
Provide the trusted workflow, the opaque deployment revision for the selected
commit and a mapping of case IDs to private receipt IDs. Pass that wrapper to
`check_journey`. It requires the original verifier and the UX check to agree on
the actual receipt bytes, operator and reviewer. Existing authority, time,
scope, independent calculations and coverage checks still apply.

## Optional reminders and planning rules

```sh
"$H" ux hooks show --agent codex
"$H" ux hooks add --agent codex --dry-run
"$H" ux hooks add --agent codex
"$H" ux hooks status --agent codex
"$H" ux enable --root "$FRONTEND" --include-scripts
"$H" ux plan --plan "$PLAN" --root "$FRONTEND" --bind
"$H" ux pending --root "$FRONTEND"
"$H" ux acknowledge "$TICKET" --root "$FRONTEND"
```

Select `claude`, `codex` or `antigravity`. With no selector registration covers
discovered homes. Inspect the proposed commands before authorizing installation.
The installer preserves neighboring settings and never grants Codex trust.
Restart or reload only when the host requires it. Confirm delivery with a
harmless prompt in a new authorized session. A registered command alone
cannot prove a live invocation.

Enable only approved workspace roots. The default is advisory. Add
`--require-plan` to the enable command to refuse supported UI edits without
a bound plan. This checks for a valid written plan, not human approval.
Use `--include-scripts` on a frontend-only root to cover JavaScript and
TypeScript helpers too. Other projects stay quiet. A more specific root
wins. A single patch spanning multiple configured roots needs a plan in each
required scope. Repeated edits share one unread reminder. Reading it with
`ux pending` issues a ticket. Rebinding or editing invalidates that ticket.
Acknowledging the latest ticket closes the reminder and clears the binding. It changes no
verification result. Rebind when starting a different task.

Claude Code and Codex use session start, prompt submission and before/after
edit events. Antigravity uses the next pre-invocation for deferred edit
reminders. Shell redirects, generated files and providers without relevant
events require the same independent change review. Unknown sessions cannot
bind a plan. Provider callbacks only use local state and fixed messages.
Their session files retain digests, random acknowledgement tickets and flags.
The active working directory matters for prompt and resume events.

To deactivate one root use `harness ux disable --root ROOT`. To inspect
removal use `harness ux hooks remove --agent codex --dry-run` before the
corresponding remove command. Disabling a root invalidates its binding.
Removal alone leaves private state and the skill intact.
