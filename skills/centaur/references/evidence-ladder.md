# Evidence ladder

Match the evidence to the exact claim. A live health reading cannot establish design intent. A successful walkthrough cannot establish what runs on every replica. Combine the rungs the claim needs.

| Rung | What you read | What it can establish |
|---|---|---|
| 0 | Memory, summaries, estimates and assertions from any agent | Where to investigate |
| 1 | Original requirement, history, file, config or primary documentation | Recorded intent, code paths, definitions and documented support |
| 2 | Controlled fixture, mock, static analysis or isolated experiment | Calibration and behavior under the stated assumptions |
| 3 | Actual engine, version, mode and configuration at the relevant venue, with representative inputs and permissions | Behavior in that mode, including a reproduced failure and a verified repair |
| 4 | Current state from the authoritative system | What is running, deployed or healthy in that environment at observation time |
| 5 | The real workflow on the authorized private test copy as each affected role | What people see and can accomplish, including independently checked amounts |

## What a claim needs

- **Written** needs the artifact or diff at a named revision. **Checked** needs the actual result, scope and omissions. **Reviewed** needs the verdict for that revision and disposition of findings. **Live** needs rung 4. Report each separately.
- **Root cause** needs rung 3. List symptoms and sources. Reproduce the failure, test a competing explanation, vary the suspected cause and check the predicted effect. Include side effects and normal operating conditions. Account for all symptoms, even if they have separate causes.
- **Fixed** needs rung 3 with evidence of a failing check before the repair, success afterwards and coverage of the affected class. Add rung 5 for visible or financial changes. Inspect the final combined revision.
- **Safe or unaffected** needs a scoped search, data states, failure modes, concurrent actors and rung 3 checks. Bound the conclusion to what was exercised.
- **A value** needs its own source field, scope and unit. Read names, identifiers, paths, counts and times from the source each time freshness matters. Explain unfamiliar terms in plain language. Render times from the original event, with zone, using the same clock reading for all displays. Keep observation and publication separate. Use elapsed time from a monotonic clock for durations.
- **An external fact** needs a current primary source with retrieval date. A capability claim also needs the running backend, version, mode, venue and a probe in that mode. Verify the executing process separately from the file installed on disk. Check for ignored inputs and misleading error classifications.

## Prove a business choice is configurable

Use the real engine and an authorized private workflow (rungs 3 and 5). Record the build, role, scope, setting, expected result and observed result. Use synthetic values.

1. On one build, give two customers different valid choices through the UI. Hold the relevant input constant. Run the same operation for each and compare the actual outputs with the expected difference. For a single-customer product, compare two applicable scopes or successive settings.
2. Change one choice through the supported workflow. Verify the saved database value, reload the UI and repeat the operation. Check persistence after an authorized restart or equivalent fresh process. Never restart a shared service without permission. Confirm unrelated customers and scopes are unchanged.
3. Try an invalid value and an unauthorized change. Verify clear refusals, no partial write and the prior behavior intact. Where overrides exist, check the default, precedence and removal of the override.
4. Verify the audit trail and reversal where applicable. When versions matter, compare an earlier result, a pending or retried operation and a new one against the versions each should use.

A direct database edit, environment change, code change or redeployment cannot prove that the user controls this choice. State any unverified step. See the [export and approval examples](examples.md).

## Calibrate the check

1. Establish the intended failure. On an existing defect, reproduce it first. For a planted defect, show the clean baseline, introduce one known fault in an authorized test setting, then remove it.
2. Keep the case, selection, command, relevant settings and environment comparable. For each causal link check whether the supposed trigger is routine and whether changing it explains the observed effect. Record the input change. Confirm the same assertion failed for the expected reason and then passed. A setup failure or unrelated red does not qualify.
3. Keep the check. Compare required cases with those actually executed. Show skipped, deselected, missing, retried and unexpected outcomes separately. A broken report, timeout or unknown count leaves coverage unproven.

| Apparent success | Check that can disprove it |
|---|---|
| Zero conflicts | Supply a known conflict and verify that the intended inputs were read. |
| A tool exits successfully | Check the changed paths and postconditions. Detect skipped paths, empty input and the wrong working directory. |
| A setting is accepted | Change just that setting and demonstrate the expected change in behavior. |
| The export passed | Check that required inputs, files and checks survived export. Exercise a planted defect inside that boundary. |
| Nothing in the logs | Prove the event would be recorded. Check time windows, sampling, thresholds, every replica and relevant warnings. |
| An alert cleared | Inspect the series and other active alerts before acting. A brief dip may hide sustained pressure. |
| A walk looks right | Exercise the action, failure, return path and reload. Compare roles, persistent state and independently derived expected values. |

Use an authorized reviewer where required. Provide the full facts and give conclusions only as hypotheses. Check the review against original evidence. Agreement alone adds no runtime proof. Keep findings **CONFIRMED**, **REFUTED** or **UNPROVEN**, with sources and the next check for any uncertainty.
