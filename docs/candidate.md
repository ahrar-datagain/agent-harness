# Prepare a combination before pushing

`harness candidate` puts committed work together without moving a checkout or
pushing anything. **Prepared, unchecked** means Git could assemble the result.
A clean merge can still introduce a duplicate setting, break a caller or fail
a test. Keep the existing review, leak, test and publication gates.

## For a writer

Run `harness candidate status`. Start a **new unit** from the exact **Build on**
commit for your repository. For an ordinary fix, append it to the unit’s own
branch. If the published line conflicts with it, follow the rebase advice
below. Rebasing onto the latest Build on tip can bring later units into the
earlier one. Status also lists the owners, review holds, reasons, generation
and a separate **Release** commit. An ordinary review hold keeps the unit
on Build on.

Run `harness candidate preview tax --source HEAD` to try your committed tip.
Uncommitted edits stay outside the preview. It uses disposable Git objects.
The preview IDs can disappear immediately. Use status for a retained tip.
A conflict names the files and the first place on the line where it occurs,
including the published base. Resolve it on your branch, commit and retry.
Before first acceptance, rebase onto Build on if the line moves. Acceptance
refuses merge commits. There is no conflict editor in the candidate record.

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

* An identical acceptance is a no-op unless you explicitly retry a unit
  waiting for a withdrawn parent. For a changed source, run accept again
  without flags first. The refusal shows the previous and proposed tips and a
  command with `--again` and `--expect GENERATION`. The replacement keeps the
  unit's place and its hold. A source may be a branch, ref or commit ID. A
  source that needs migration re-chaining requires `--rechain-migrations`.
* Acceptance lists the commits taken in. It starts after the last commit that
  belongs to another earlier unit, even if a later amendment replaced it. The
  record remembers those IDs while the unit is active in that repository.
  A fix can take a leading commit from a later branch, even after a rebase.
  It names the previous owner. If that commit ever ended the later unit,
  acceptance stops and offers a rebase. If an older record
  cannot establish that distinction, check with both writers before changing
  either branch. The command withholds rebase advice.
  If a change arrives on the published line under a different ID, status says when the
  member adds nothing. Withdraw it after checking the published result.
* A hold keeps the unit on Build on and excludes it from Release. Units that
  cannot replay without it get a “needs” hold. Include retries them and keeps
  any independent hold. Withdrawal ends the named unit’s ownership of all
  its commits and reports the reason and setter of any hold that ended.
  A new hand-in can bring the commits back under any name. Check the
  list of commits printed by accept, especially after withdrawing another unit.
  Existing dependants keep their pinned parents. A dependent that cannot
  replay stays listed off both lines, even if the published line moves again.
  Refresh retries it against the current base. A corrected hand-in can also
  free it. Holds apply across every repository of the unit.
* Every command accepts `--workspace DIR` and `--json`. On the first hand-in,
  name each participating repository. For example, run
  `harness candidate accept tax --owner writer-a --source api=tax --source web=tax`.
  To correct web alone, run
  `harness candidate accept tax --owner writer-a --source web=tax --again`.
  Both preview and acceptance keep the exact API commit already accepted,
  even if its branch has moved. The reply to `--again` lists the repositories
  kept from before (`kept` in JSON). To remove a repository, withdraw the unit
  and accept it again with just the repositories you want to keep.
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

Refresh records published commits first, then rebuilds the remaining units.
Where a unit now conflicts, it stays listed with the reason and is set aside
on both lines. Other units can still go ahead. For a conflict with the
published base, run the displayed `git rebase` command on the writer’s
branch in the named repository. Resolve the conflicts, finish the rebase
and run `accept ... --again` with the current generation.

For clashes in several repositories, submit all corrections in one command.
Replace each `BRANCH` in the printed command with the corrected branch in
that repository. The command pins other sources by commit ID. A literal
`BRANCH` is refused. A partial correction that still conflicts leaves the
previous candidate available. Use a branch with commits above the published
line. A root checkout’s `HEAD` may point to the published line itself.

A fresh hand-in of a withdrawn unit goes before its waiting dependants.

If the name changed, the candidate looks for a single waiting unit whose
pinned parent commits the new source brings in across every repository.
Only commits after the last commit owned by another unit count. A branch
built on the waiting unit itself stays behind it. When the match succeeds,
the reply names the returning unit, its old name and the unit that resumed.

With no clear match, the order stays the same. Status prints one
`accept ... --again --expect GENERATION` command for each unit still waiting
for a withdrawn parent. Review its sources first. The retry can bring back
withdrawn commits. It keeps the hold, its setter and its reason. Only
`include` clears the hold while the unit remains listed.

The retry puts the unit after the last listed source it uses, including held
and set-aside units. Intervening dependants follow it, even when they depend
on it in a different repository. The reply lists the incoming commits and
every unit that returned to Build on. A cycle, stale generation or failed
replay leaves the old candidate intact. Check status again before retrying.

The canonical workspace work database owns one candidate row. Version 4
retains old commit boundaries for active units without keeping old Git objects
alive. Reading an older row leaves it intact. The next change writes version 4,
which older builds refuse. Use one harness version across hand-ins. Private refs
under `refs/harness/candidates/` retain its objects. Before creating refs,
the writer checks the exact proposed bytes with the same reader as status.
It switches the row conditionally and retires other generations. The
lock ends with the process. After interruption, status reads the last valid
row and refresh removes inactive refs by expected ID. A mismatched ref or
unreadable record requires inspection. Never delete a writer's branch or
worktree to repair a candidate.

## Check a candidate on GitHub

The lead pushes the exact trial heads and starts the workflows. The harness
only reads GitHub. From the workspace, run one of these commands.

```sh
harness candidate status
harness candidate check release --timeout 10
harness candidate check testing --json
```

Status starts with the release result and keeps the local commits, holds and
owners visible if GitHub cannot answer. Status is an inspection command.
Use `check release` as a gate. It returns 0 only for a complete pass of
every participating repository, and 3 for a red or unconfirmed release.
`check testing` judges Build on. Both read current results each time.
No verdict or failure exemption is stored. The former `record` and `known`
commands are retired. Previous attempts in older stores cannot grant a pass.

The GitHub CLI uses the checkout's account. Repositories are checked in
parallel. All lookups share a ten-second budget by default. Change it with
`--timeout SECONDS`. The output gives elapsed time and names unanswered
requests. Each repository needs the branch rules, the branch itself for
classic protection and published commit identity, and the latest check runs
for each distinct tip across workflows. Additional pages share that budget.

### Which checks count

The required names come from GitHub branch rules and classic branch
protection. Where the application is specified, the matching check must
come from that application. Unreadable protection, conflicting applications
or requirements this command cannot confirm, such as a required workflow,
withhold a pass. A private repository's explicit GitHub plan restriction on
rulesets still requires the separate classic protection check.

To add requirements, commit the following section to the **published line**
of the repository. Replace the example names with the actual check names.

```toml
[candidate]
required_checks = ["tests", "lint"]
```

The list can add checks to GitHub's rules. It cannot remove a check or change
the required application. When only the published settings name checks, the
result lists them explicitly. Pull requests, signed commits and linear history
are admission rules. They are listed as **not checked here**. A proposed branch cannot approve itself by changing
its settings. If neither source names a check, the result stays unconfirmed.

For each required name, the latest rows from all matching check suites must
include at least one success. Other matching rows must be successes or skips.
A skipped push job beside a successful PR job is acceptable. A skip alone,
missing result, failure, cancellation or unfinished row blocks a pass.
Additional failures are listed separately with links to their runs.

### What the commit ID proves

The check run must name the exact tip. A workflow that checks out a synthetic
merge with the target branch tests a different commit, even if GitHub links
the result to the PR head. Ensure the workflow checks out the explicit head
SHA before relying on its result. The harness cannot inspect the runner's
checkout through the checks API.

The branch protection reader has been tested with simulated branch responses.
The test cases for latest check runs and branch rules include shortened
responses from two real commits. No live classic-protection response was
available for this verification.
