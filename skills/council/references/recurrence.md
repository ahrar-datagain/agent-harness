# Why did this finding recur?

Use the existing review record. Ask for the closest prior case on the same
behavior. Match the invariant, failure mechanism, affected path and state.
Keep independent confirmations of the same problem under one finding ID.

| Classification | Evidence needed |
| --- | --- |
| Reopened | The previous correction left the same failure reachable. |
| Regression | A verified working case later failed under equivalent conditions. |
| Related gap | The cause is shared but a role, input, entry point or timing case was missed. |
| New | The earlier revision lacked the failing behavior or the requirement changed. |
| Unknown | The earlier scope, revision or proof cannot establish the history. |

For a repeated defect, identify where it first could have been detected.
Compare the prior brief, reviewed diff, environment, test selection, result
assertions and release revision. Check whether a green result actually
covered that case. Separate an overlooked finding from one that was reported
and deferred. Never assign blame or infer what a reviewer knew.

Record the ID, class, previous and current evidence, missed check, precise
correction and person responsible for the next check if known. State which
earlier controls still work. For authorized repairs, show a check that fails
on the old behavior and passes after the change. Verify a working neighbor
too. For review-only work, propose the check and stop.

**Example.** A preview honors a renamed column but the background export
uses the previous header. An earlier review checked the preview only.
Classify the download as a related gap if the same stored setting should
drive both. Compare the saved definition, preview and downloaded file on
one revision. Count one defect even if all three reviewers report it.
