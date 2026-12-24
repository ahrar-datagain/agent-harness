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

* A hand-in records each repository's tip and the commit after which this
  unit's work starts. A repeated acceptance with the same range is a no-op.
  For a correction, run accept again without flags first. The reply shows
  the old and proposed tips and a command with `--again` and
  `--expect GENERATION`. The replacement is tried out for this, and the reply
  names the accepted commits that the line would lack.
  The replacement keeps the unit's place and hold, with the retry exception
  below. A source may be a branch, ref or commit
  ID. Migration re-chaining requires `--rechain-migrations`.
* A branch based on another unit’s end starts after that end. The candidate
  remembers previously shown ends while the unit is listed. If an earlier
  unit tries to take a later unit’s end, acceptance gives a rebase command.
  See [what a printed command leaves out](#what-a-printed-command-leaves-out).
  A partial overlap stays in both submitted ranges. The first unit on a
  line supplies it once. Accept lists what it added and what another unit
  or a publication already supplied. A change of supplier is reported.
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
  From a linked checkout of just one member, use the displayed
  `--workspace` folder for the group. The command still resolves that
  member’s `HEAD` in your checkout. The member cannot open a second list.
  One conflict in a new source stops acceptance for the whole workspace.
* Before saving, the harness reads both resulting Git histories together.
  It checks the parents and trees against each planned replay, including
  migration rewrites. A missing or unexpected step stops the update.
* Use the exact release IDs as the heads for the full check and subsequent
  authorized push. Where Build on and Release differ, a pass on Build on
  cannot approve Release. Never replay a checked result to publish it.

## When two units share a commit

Suppose a feature and its fix are on one branch. Another branch contains
the same feature followed by a different change. If the second branch is
accepted first, it supplies the feature. Holding that unit keeps the fix
off Release too. Holding only the unit with the fix leaves the feature on
Release with its supplier, and the reply says so. If the supplier clashes,
is withdrawn or drops the feature, the remaining unit tries to bring its
whole range, including the feature.

A rebase can give a held change a new commit ID. A change already present
on Build on that would be introduced on Release keeps the whole unit off
Release, including its other repositories. If the supplier is uncertain,
review the copied changes and rebase just this unit’s work. When the copy
starts supplying the change itself, the reply names the commit.

If the supplier now ends exactly at the shared commit, the dependent still
retains its whole range. To accept only what comes after that commit, use
the generation-pinned replacement command printed by status. It names
only the affected repositories and keeps every tip unchanged. The reply
names the sole supplier and the commit that will leave with it. An ordinary
retry or a correction in a sibling preserves the saved start. Lifting the
supplier's hold restores the original contributions without another hand-in.

## What a printed command leaves out

A printed `git rebase --onto` takes commits out of a branch, and so does the
replacement of an accepted source. Before one is printed, the harness looks at
the line as it will be afterwards. Only that counts, never which unit has a
commit. A commit is on the line if merging it there adds nothing. A commit
that the line had, and that was changed further since, counts as well.

The reply names every other one and prints no rebase:

* **Nobody else brings it to the line.** Hand it in with the unit, or take it
  out on purpose. A unit that is set aside brings nothing.
* **The line no longer has it, and a unit undid it.** Settle that with the unit.
  Handing the commit in again may not bring it back.

Next to each such command stands a `git log`, which shows everything that the
command leaves out. One day goes without a word: a unit undoes a change and
changes the line right beside it in the same commit. That cannot be told from a
later version. When a published unit is retired, nothing says yet that its
change was undone on the line before.

The plain `git rebase` onto a commit of the line leaves out what was made in a
merge commit itself. The reply names that commit and shows how to look at it.

## When a line moves or a command stops

The command reads the published line selected by the workspace parity policy.
Its remote tip and local tracking ref must agree. Fetch first if instructed.
Run `harness candidate refresh` after publication or a competing advance.
Refresh drops a member only when all its release commits are on the published
lines. It keeps held members. A rewritten or missing base requires inspection.
Before retiring a published member, the command records each source commit
it supplied and the Release commit that carried it. An ordinary landing
covers the history leading to it. A combined publication can leave out a
held parent, so only its recorded IDs count. A subsequent hand-in can
bring the missing changes when that parent leaves, whether the hand-in
came before or after withdrawal. The reply names those commits and who
restored them. A later change to the same file does not erase the mapping.
It counts while Git still finds the release commit on the line. A hold
set after a push started cannot recall published work. Refresh also checks
the exact Build on commits, keeps the hold and names what is already on
the line. Publication grants no
permission to remove branches, clean up a checkout or finish a local landing.

Refresh records published commits first, then rebuilds the remaining units.
Where a unit now conflicts, it stays listed with the reason and is set aside
on both lines. Other units can still go ahead. For a conflict with the
published base, run the displayed `git rebase` command on the writer’s
branch in the named repository. Resolve the conflicts, finish the rebase
and run `accept ... --again` with the current generation.

If a correction to an earlier unit conflicts with a later unit that used to
fit, the original hand-in remains unchanged. Follow the printed rebase on
the later writer’s branch. Submit that resolution first, then retry the
earlier correction. Where both clash in several repositories, the reply has
one part for each and one command for all of them.

For clashes in several repositories, submit all corrections in one command.
Replace each `BRANCH` in the printed command with the corrected branch in
that repository. The command pins other sources by commit ID. A literal
`BRANCH` is refused. A partial correction that still conflicts leaves the
previous candidate available. Use a branch with commits above the published
line. A root checkout’s `HEAD` may point to the published line itself.

A returning parent goes before all units waiting for the exact commits it
brings back, even under a different name. The pinned IDs must match across
the repositories. Reusing the name alone frees nobody. A branch built on
the waiting unit itself stays behind it. Each waiter keeps its own hold,
and a clash in one does not prevent the others from returning.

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

The canonical workspace work database owns one candidate row. This build
reads only format 4. It refuses records written by another version. The
last exact result stays available for status and publication. If a
published unit shared commits with a remaining unit, the candidate keeps
evidence for the shared IDs. A squash under another ID needs a confirmed
source mapping. Matching file contents alone do not prove publication.
Private refs under `refs/harness/candidates/` retain the objects. Before creating refs,
the writer checks the exact proposed bytes with the same reader as status.
It switches the row conditionally and retires other generations. The
lock ends with the process. Status reads the local row and immediately checks
its refs. It rereads a generation replaced during that check, without
contacting the remote. After interruption, refresh removes inactive refs by expected ID. A mismatched ref or
unreadable record requires inspection. Never delete a writer's branch or
worktree to repair a candidate.

## Check the exact release on a machine

This version keeps candidate writes disabled, including starting a run.
The following sequence describes the lead's workflow once writes are enabled.

```sh
harness candidate status
harness candidate run release --on here --expect GENERATION
harness candidate check release --expect GENERATION --json
```

Use the generation printed by status. Replace `here` with a machine named in
the host settings to run there. Use `testing` instead of `release` to check the
Build on line. A complete attempt counts for both only if every repository
has the same tip on both lines.

* **Status** reads local refs and the last attempt. It can show a previous pass
  while disconnected. Always use **check** before publishing.
* **Run** starts a fresh attempt in the workspace receipts database. Each step
  uses `harness run --on` with the exact commit, a time limit and a new private
  report file. The machine reserves room, prepares and checks its own copy and
  cleans up. An unconfirmed cleanup appears separately. The lead can't submit a
  report file. Reports and the workspace database are trusted to the extent
  that the local account and the participating machines are trusted.
* **Check** starts no jobs. It verifies the published branch and returns 0 only
  if the latest attempt passed for every participating repository. A failed
  check or unconfirmed result returns 3. Use `--timeout SECONDS` on check or
  status to limit retries while reading a changing candidate.

The latest start replaces the previous attempt even if the new one crashes.
An older run finishing late cannot replace it. A changed generation, published
base, tip, tree or plan requires another complete attempt. After review and the
other release checks, publish only the exact Release commits that passed.

### Define the plan

Only after every machine runs this version, replace the legacy `[candidate]`
table in `.harness.toml` with the [prepared steps](candidate-plan.toml) and
publish the change.

Each participating repository supplies its steps in the **published**
`.harness.toml`. A proposed change to the plan is reported, and takes effect
after publication. To rename a test or file named in the published plan, publish
the plan change alone under the old checks, then publish the rename immediately
under the new checks. A missing plan or a legacy list of check names leaves the
result unconfirmed. Here is a small example.

```toml
[[candidate.steps]]
name = "lint"
command = ["uv", "run", "--no-sync", "ruff", "check"]
limit_s = 300

[[candidate.steps]]
name = "all"
scope = "full"
command = ["uv", "run", "--no-sync", "pytest"]
parts = 4
runtimes = { python = "3.15" }

[[candidate.steps]]
name = "browser"
scope = "required"
on = "here"
command = ["uv", "run", "--no-sync", "pytest"]
must_pass = ["tests/test_ui.py::test_checkout"]
```

Give every step a unique name and an argument list. A command step needs a
successful exit. The other scopes require machine-counted pytest results.

* Exactly one `full` step runs the whole collection with `pytest`,
  `python -m pytest` or `uv run --no-sync pytest`. Filters and paths are refused.
  Every collected test must report once and all parts must finish successfully.
* A `selection` can add a runtime or a group of files. It cannot replace the
  full collection. Use `tool` to request a provisioned executable by name.
  Its full version must match what pytest observed. Each requested runtime
  must have a single version matching the specified numeric prefix.
* A `required` step appends its exact `must_pass` IDs as separate arguments.
  Every listed ID must be in the full collection. Each may skip there only
  because it must pass in this step. The step must report precisely those
  IDs, with no skips. The full step may also list platform-specific IDs with
  their evidence in `platform_only`. These exceptions stay visible and must
  still be collected. An unlisted skip or any failure blocks a pass.

Optional `prepare` takes one argument list for a command that must succeed in
the same temporary directory before the check. A step can specify `on = "here"`
to run on the calling machine. Only such a step may use the argument `{repo}`
in `prepare`. The harness substitutes the repository's own folder. For example,
the history check uses a local, depth-one fetch by the older commit ID. It
adds objects to the temporary copy and leaves both checkouts' refs unchanged.
The attempt records the preparation's exit code and duration. The arguments
must match the published plan exactly. Preparation shares the command's time
limit. Use `prepare_hint` for advice when preparation fails. For each platform-only
test, record the last verified commit, UTC time and recorder in the published
description. If no proof exists, say so explicitly.

The default limit is 2,700 seconds per command
or part. Missing tools, interrupted attempts, unreadable reports, differences
in tracked files and incomplete proof all leave the result unconfirmed.
