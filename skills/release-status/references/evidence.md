# Distinguish readiness from delivery

Use the project's own pipeline and environment names. For a library this
might end at an installed package, for a service at a serving artifact and
for a mobile client at an installed build. Mark a stage inapplicable only
when the release process establishes that.

| Observation | Supported conclusion | Next decisive read |
| --- | --- | --- |
| The edit appears in a workspace. | Local work exists. | Compare the content with the intended commit. |
| A branch contains the commit. | The commit is in its history. | Check for a revert, later replacement or disabled feature. |
| The patch was rebased or squashed. | The original ID may be absent. | Match the change and its behavior on the new revision. |
| A build passed before the last push. | Earlier revision checked. | Match the required checks to the candidate now under consideration. |
| CI is green. | The checks that ran succeeded. | Confirm their scope and whether a deployment actually followed. |
| An image tag moved. | The tag points somewhere new. | Match the immutable digest to the serving instances. |
| The rollout completed, then health checks failed. | Deployment occurred. | Check current health, automatic rollback and the live revision again. |
| A feature works for staff. | Verified for that role. | Check the intended role, scope and effective configuration using approved evidence. |

**Example.** An export fix was tested on candidate A. Candidate B superseded
it and passed CI. The UI serves B, a worker still serves the previous
version and the change is absent from B. Report the fix as missing from B,
the rollout as mixed and the requested behavior as unverified. Keep the
omitted fix on the handoff list.

For a proposed release, also check current human approvals, unresolved
findings, the approved rollout order, required migration evidence and the
recovery path. Show unavailable or stale evidence explicitly. Never infer
permission to release from a readiness verdict.

Use the forge's current check and deployment interfaces in read-only mode.
For Git, [ancestry checks](https://git-scm.com/docs/git-merge-base) establish
history. [Patch comparison](https://git-scm.com/docs/git-cherry) can suggest
a differently identified change. Neither establishes the behavior of a
running service.
