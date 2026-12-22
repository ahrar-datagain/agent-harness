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
A conflict names the files and contributing units. Resolve it on your branch,
commit and retry. There is no conflict editor in the candidate record.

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
* A hold excludes the unit from release. Include lifts it. Withdraw removes
  any position from both lines. Each rebuild starts from the original parent
  of the first commit that belongs to a unit. A later branch cannot import its
  withdrawn parent simply because its author built on that parent.
* Every command accepts `--workspace DIR` and `--json`. In a folder of
  sibling repositories, name each participating source explicitly. For
  example, `harness candidate accept tax --owner writer-a --source api=tax --source web=tax`.
  Unchanged siblings keep their pinned commits. One conflict stops the update
  for the whole workspace.
* Use the exact release IDs as the heads for the full check and subsequent
  authorized push. Where Build on and Release differ, a pass on Build on
  cannot approve Release. Never replay a checked result to publish it.

## When a line moves or a command stops

The command reads the published line selected by the workspace parity policy.
Its remote tip and local tracking ref must agree. Fetch first if instructed.
Run `harness candidate refresh` after publication or a competing advance.
Refresh drops a member only when all its release commits are on the published
lines. It keeps held members. A rewritten or missing base requires inspection.

If refresh conflicts, use the generation shown in the moved-base diagnostic
with `accept ... --again --expect GENERATION` after correcting the source,
or `withdraw UNIT --expect GENERATION`. A stale generation cannot overwrite a
newer record. An unsuccessful edit leaves the previous membership in effect.
Check status before relying on a hold.

The canonical workspace work database owns one candidate row. Private refs
under `refs/harness/candidates/` retain its objects. A writer records the next
generation there before creating its refs. After the pointer switches, it
retires the preceding generation. If interrupted, the next modifying command
reconciles the inactive refs against their expected IDs. Run refresh if
status reports an interrupted update. A live lock names its holder. Retry
after release or expiry. A mismatched ref or unreadable record needs
inspection and is never silently replaced. Never delete a writer's branch
or worktree to repair a candidate.
