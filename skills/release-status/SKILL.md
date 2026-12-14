---
name: "release-status"
description: "Use for 'did this ship?', 'what is live?' or release readiness. Trace a change through source, CI and each requested environment. Report only. Never deploy from this check."
---

# Release status

Answer **where is this change, and what is the first missing proof?**
Inspect only. Never push, merge, approve, rerun a pipeline, deploy, roll
back or change a ticket as part of this check.

## Pin the question

Resolve the requested change, repositories, deployment units, branch,
environments and user-visible result from the request and current project
configuration. A service, worker, migration and UI can ship separately.
Identify the intended customer, role or feature setting when it matters.
Ask about only the missing choice that changes the answer.

Read the last approved scope, candidate changes, replacements and release
records. Map every requested item to the actual change. Compare the full
set with the final candidate, including work omitted when a candidate was
dropped. Retain a row for every missing item. Never assume a successor
contains its predecessor's fixes.

## Follow the evidence

For scale-sensitive releases, match the `scale-architect` evidence to
the candidate, approved budgets and serving mode where available. Check
worker overlap, backlog and cache freshness after rollout. A passing
model or a healthy connector alone cannot establish service capacity.

1. **Workspace and commit.** Check actual edits and the exact committed
   revision. Use `checkout-audit` if available. Check ancestry, equivalent
   patches and the final behavior after possible squashes or reversions.
2. **Published source.** Verify the destination repository and current
   remote reference through an authorized read. A local tracking reference
   can be stale. Label any unconfirmed destination.
3. **Checks and reviews.** Match required checks, test coverage, review
   disposition and any exemptions to that exact revision. Reuse project
   results such as `harness status` where available. A pre-push release
   check only describes its inputs. Keep missing, skipped, pending and
   failing checks distinct.
4. **Deployed.** For each requested environment, map the release record to
   the immutable artifact and actually serving instances. Check the relevant
   workers, configuration and schema. Look for mixed rollouts or rollback
   after a successful job. Use the existing read-only host tools.
5. **Verified.** Find direct evidence of the intended behavior on that build
   and check its health window. Use approved private walkthrough evidence
   for QA and permitted read-only observations for production. A healthy
   process alone cannot verify a feature. Never submit production data to
   prove a release.

Follow [the evidence examples](references/evidence.md) when a change moved,
a dependency lagged or evidence conflicts. Recheck moving references before
answering. Keep unobserved stages unknown even if another stage passed.

## Answer

Lead with the result for the named target and observation time with zone.
Give a compact row per component and environment with the intended change,
verified revision or artifact, checks, deployment, observed behavior and
first gap. Cite the source and next safe action. Name an owner only when
verified. Keep blocked items and dropped changes explicit. Stop at the
verdict. A question about readiness does not authorize publication.
