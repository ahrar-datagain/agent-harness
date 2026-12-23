# Prepare a combination before pushing

`harness candidate` puts committed work together without moving a checkout or
pushing anything. **Prepared, unchecked** means Git could assemble the result.
A clean merge can still introduce a duplicate setting, break a caller or fail
a test. Keep the existing review, leak, test and publication gates.

## For a writer

Run `harness candidate status`. Start from the exact **Build on** commit for
your repository. Status also lists the owners, review holds and reasons, the
generation and a separate **Release** commit. A held unit stays in Build on.

Run `harness candidate preview tax --source HEAD` to try your committed tip.
Uncommitted edits stay outside the preview. It uses disposable Git objects.
The preview IDs can disappear immediately. Use status for a retained tip.
A conflict names the files and the first place on the line where it occurs,
including the published base. Resolve it on your branch, commit and retry.
Rebase onto Build on when the line moves. Acceptance refuses merge commits. There is no conflict editor in the candidate record.

## For the lead

Use a distinct unit name for each writer's contribution, including your own
fixes. The owner is a label for attribution. As with local landing, only the
lead should change the shared line. This command does not enforce a separate
identity for people sharing an operating-system account.

```sh
harness candidate accept tax --owner writer-a --source feature/tax
harness candidate accept mapping --owner lead --source fix/mapping
harness candidate hold tax --reason "Review H needs a correction"
harness candidate status --json
harness candidate include tax
harness candidate withdraw mapping
```

* An identical acceptance is a no-op. For a changed source, run accept again
  without flags first. The refusal shows the previous and proposed tips and a
  command with `--again` and `--expect GENERATION`. The replacement keeps the
  unit's place and its hold. A source may be a branch, ref or commit ID. A
  source that needs migration re-chaining requires `--rechain-migrations`.
* Acceptance lists the commits taken in. Each belongs to the earliest unit in
  the accepted order that supplies it, also after a fix round. If a change
  arrives on the published line under a different ID, status says when the
  member adds nothing. Withdraw it after checking the published result.
* A hold keeps the unit on Build on and excludes it from Release. Units that
  cannot replay without it get a “needs” hold. Include retries them and keeps
  any independent hold. Withdrawal removes only the named member. A dependent
  that cannot replay stays listed with its sources pinned, off both lines.
  Refresh retries it against the current base. A corrected hand-in can also
  free it. Holds apply across every repository of the unit.
* Every command accepts `--workspace DIR` and `--json`. In a folder of
  sibling repositories, name each participating source explicitly. For
  example, `harness candidate accept tax --owner writer-a --source api=tax --source web=tax`.
  Only participating repositories are checked. An empty group asks no remote.
  One conflict in a new source stops acceptance for the whole workspace.
* Use the exact release IDs as the heads for the full check and subsequent
  authorized push. Where Build on and Release differ, a pass on Build on
  cannot approve Release. Never replay a checked result to publish it.

## When a line moves or a command stops

The command reads the published line selected by the workspace parity policy.
Its remote tip and local tracking ref must agree. Fetch first if instructed.
Run `harness candidate refresh` after publication or a competing advance.
Refresh drops a member only when all its release commits are on the published
lines. It keeps held members. A rewritten or missing base requires inspection.
Before retiring a published member, the command records the original tip
and its exact release commit in the shared landing history. This includes
unchanged IDs. A later change to the same file does not erase the mapping.
It counts while Git still finds the release commit on the line. It grants no
permission to remove branches, clean up a checkout or finish a local landing.

If refresh conflicts, use the generation shown in the moved-base diagnostic
with `accept ... --again --expect GENERATION` after correcting the source,
or `withdraw UNIT --expect GENERATION`. A stale generation cannot overwrite a
newer record. An unsuccessful edit leaves the previous membership in effect.
Check status before relying on a hold.

The canonical workspace work database owns one candidate row. Private refs
under `refs/harness/candidates/` retain its objects. The writer creates the
new refs, switches the row conditionally and retires other generations. The
lock ends with the process. After interruption, status reads the last valid
row and refresh removes inactive refs by expected ID. A mismatched ref or
unreadable record requires inspection. Never delete a writer's branch or
worktree to repair a candidate.

## Attach the results of a trial

A check request records the intended commits. It never pushes, opens a pull
request or starts a workflow. The lead sends those exact commits through the
usual GitHub gate. Run these commands in the same workspace.

```sh
harness candidate check release
harness candidate record REQUEST --github RUN_ID --attempt 1
harness candidate record REQUEST
harness candidate status --json
```

Replace REQUEST with the ID from the first command and RUN_ID with the numeric
Actions run ID. In a workspace of siblings, add `--repo NAME` to each record
command and supply each repository's run. Repeat with the new attempt number
after a rerun. Omitting both numbers refreshes the latest recorded run and
attempt for those commits in that repository. The command uses the GitHub CLI
in the owning checkout. The result belongs to that repository and exact head.
A record command returns 3 for a non-passing or superseded attempt. Status is
an inspection command. Read the release verdict before relying on a result.

Use `check testing` for the line that includes held work. A result counts
for both purposes when all repository tips, tracked settings and required
checks agree. Moving any sibling to another commit changes the combination.
A check cannot lift a hold. Status starts with the release result and points
to the recorded evidence. An absent result leaves that member unchecked.
A changed required list makes an earlier verdict stale.

GitHub's branch rules supply required check names and any application
restrictions. Every required job must finish successfully on the same
attempt. A skipped required check cannot count. All jobs count if GitHub
returns a complete list with no required checks or explicitly says the
repository's plan has no branch rules. The latter requires HTTP 403, a
message starting with `Upgrade to GitHub` and the documentation link for
the branch rules endpoint. At least one job must succeed, and the rest must
succeed or be skipped. Skips are shown.

An unreadable rules response blocks both recording and confirming a pass.
Prior evidence stays in history. Resolve the reported sign-in, permission,
rate limit or network issue, then retry the same run and attempt. On a
404 the command checks whether the checkout's account can see the repository
before reporting a missing run, attempt or rules response.

The job that reconciles the pytest
parts already checks that each collected test reported exactly once.
The reader uses GitHub job conclusions. It reads logs only after failure
to identify test cases. Missing logs leave a failure red.

To identify a previously recorded failure for the next few days, use the
failure ID and the request that demonstrates it.

```sh
harness candidate known FAILURE --from REQUEST --owner writer-a --until YYYY-MM-DD
```

Add `--repo NAME` for sibling workspaces. The label expires at the start of
that UTC date, at most seven days away, or on the first subsequent comparable
passing run. It applies to the same repository, workflow, check set, settings
and failure signature. A different failure stays new. Labels never waive
failures. Only GitHub Actions results are supported.
