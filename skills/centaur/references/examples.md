# Worked examples

These are generalized exercises. Each starts at the last point when a different question could still prevent a mistake. Treat the outcomes as examples of decisions. Use fresh evidence on your own task.

## A. A list hangs after going back

**Before code.** A clearer retry message sounds helpful. What creates the need to retry? Follow the actual route from a filtered list to an item and back. Look for an unexpected restoration mode, two back controls and a loop. The wording explains none of them.

**Change course.** Preserve the list's state through navigation and remove the extra mode if it caused the loop. Reproduce the hang first. Check both back controls, selection, filters, pagination, reload and supported older links as each affected role.

## B. A service grows until it restarts

**Mid-run.** More memory delays failure. Disabling a cache reduces growth. What writes the entries? Compare job starts with useful work and storage writes. Check earlier analyses and parked fixes. A recurring job may create an entire new history every interval.

**Change course.** Fix the job lifecycle and give outstanding findings an owner. Check the original workload over the same interval. Confirm growth, writes, retries, restarts and user-visible interruptions all improve without losing work.

## C. A slow check runs cold

**Before giving a cause.** Is a cold cache exceptional? Compare the normal release path, work per file, parallelism and invalidation. Verify the input set. A fresh export may always start cold, use one worker and miss files.

**Change course.** Fix unnecessary work and coverage. Measure cold and warm runs with the intended inputs. Plant a defect in a previously skipped path and run the complete check. A speedup from reading less required input is a failure.

## D. Short challenges

| Premise | First question and action |
|---|---|
| A writer says old rows never disappear. | Which path removes them? Search retention, cleanup, migrations and manual operations before approving the design. |
| A build is ready for users. | Which revision does the target actually serve? Distinguish checked from live. |
| A shortlist contains the best options. | Did the search assume the winner? Repeat it from requirements and check the primary sources. |
| The owner suspects an invalid request. | Compare the actual request, current contract and error. Explain disagreement when the evidence contradicts the hypothesis. |

## E. Current data allows just one relationship

**Before a plan.** The current code and data both show one sender per message. Could a recent change have made that the only representable state? Compare requirements, history and the last working version. A removed many-to-many link changes the diagnosis.

**Change course.** Check which relationships must survive. If intent remains undocumented, ask once during planning. Exercise several valid links, changing their order, removing one and preserving old data.

## F. A deployment appears late

**Before status.** A successful pipeline can coexist with stale configuration. Follow the revision through delivery, configuration refresh, restart and each serving instance. Check warnings as well as errors.

**Change course.** Make a failed refresh visible. Simulate it in an approved test environment and require the release check to fail. After recovery, verify the loaded configuration before making a live claim.

## G. A rule is evaluated across unrelated projects

**Before approval.** What grows when an unrelated project adds data? Could another project's private configuration change the answer someone sees here? Require both a cost measurement and an isolation check using synthetic data. A flat request count settles neither question.

**Change course.** Restrict work to the authorized scope. Compare the same outcome with unrelated data absent and present. Test multiple input shapes, including cold runs. If cost still grows, identify the representation or repeated work responsible before considering a limit.

## H. A shared assumption turns out to be false

**Before a steer.** A brief says a write already runs under a lock. Find the exact call, scope and release point. A helper elsewhere is insufficient. If the call is absent, withdraw that premise before another agent builds on it.

**Change course.** Reuse the correct coordination mechanism. Show the conflict with two concurrent actions first, then verify both results under the corrected ordering. Update every affected approval.

## I. A clock reminder failed twice

**Before sending.** A remembered time looks plausible and is close to the current minute. What generated the header? Proximity cannot tell. Remove the typed field. Let the publishing tool stamp the message or use its native event time.

**At review.** Test an incorrect time only a minute away and an accurately quoted earlier event. The first must fail as a current stamp. The second keeps its original source and time.

## J. Two customers need different export columns

**Before planning.** One customer needs the date first and calls the amount “Balance”. Another needs the amount first and calls it “Total”. Find the existing format editor, stored definition and export worker. Column order and labels are business choices. The amount, its precision and permission to see it must survive every format.

**While building.** Let an authorized administrator choose fields, labels and order in the editor. Validate and save the definition for that customer. Use the same definition for preview and download. If a valid field is missing, add it to the shared catalog once. A customer name in the renderer or a developer-edited file would force another code change next time.

**At review.** On the same build, change “Balance” to “Due” in the UI. Reload, run a new export and open the file. If only the preview changes, the feature fails. Check the other customer's file still says “Total” and both amounts are correct. Verify a user without permission cannot change the format or expose a restricted field.

## K. An approval threshold changes next month

**Before planning.** A second approval is required at or above a threshold. The business owner can change the threshold and its effective date. Determine whose rule wins and which version applies to a request already submitted. The server must always enforce who may approve.

**At review.** Set a future threshold through the UI. Check requests just below, exactly at and just above the boundary before and after it takes effect. Verify the actual approval steps, including a retry of an older request. Check that the audit record identifies the rule used and that a threshold change grants nobody new permissions.
