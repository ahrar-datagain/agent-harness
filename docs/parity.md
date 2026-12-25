# Workspace readiness and local landing

Run `harness radar --workspace .` to see the workspace. Add `--check` when a
script should stop on drift, missing evidence or conflicting claims. A plain
`harness gc` reports findings and exits zero. Add `--check` to fail on
unresolved hygiene or parity findings. A failed repair exits nonzero. `harness doctor --workspace .` always checks readiness.
Exit 3 means action is required. All comparisons use local Git refs. Refresh
those refs separately before relying on them for a release.

For a quick overview, `harness brief` and plain `harness radar` list
branches and linked checkouts without walking topic history. Their JSON
reports `topic_comparison="not_requested"`. An unexamined branch has
`merge_kind="unknown"` and cannot authorize cleanup. A true `complete`
means the requested inventory succeeded. Run `harness radar --check`
for the full comparison (`topic_comparison="requested"`). Routine
cleanup requires the full scan. Lead handoff checks ancestry across the
whole workspace. Landing, fast-forward and an individual work item's close
also use `topic_comparison="ancestry"`. They
check real ancestry, ownership and registrations without computing patch
IDs. Only a pinned landing can use this level to retire its source and
independently proven siblings. A patch match never authorizes removal.
For a held, cherry-picked topic the `leftover` display flag can differ
between the ancestry and full scans. It affects display lists only.

A number about a checkout counts that checkout. The branch, the uncommitted
files and the commits behind that `harness brief`, `harness radar` and
`harness gc` name are those of the checkout the command runs in, also at
session start. The workspace summary labels the root's counts separately,
for example `api root behind=1`. If a line is named but the checkout
cannot be compared with it, the brief says `behind unknown`. With no
line, the brief omits that phrase. JSON reports `upstream_behind: null`
in both cases. A measured zero stays zero in JSON.
What a branch or the line lacks goes by the parents of the commits, never by
their dates. `git log A..B` goes by the dates. So after a machine whose clock
was behind has made commits, it can name some that `A` has, and the numbers
here are lower.
A task folder that holds some of a workspace's repositories
is told about those. `harness radar` counts the files of the other checkouts
in one line, `Other checkouts`. `parity_unowned_dirty` is one finding for
each checkout, with a command that shows the files there. The workspace is
ready only when no checkout has any.

Each unit scan records the refs and checkout paths it rechecked in the
repository’s `ref_scope`. Unrelated branch activity can continue while a
unit lands. A change to the selected line, root, source or a participating
registration stops the operation and identifies the moved input. Inspect
the reported state before rerunning. A preview also refuses a changed
input because its result would describe a stale source or target.
Ambiguous revisions, shorthand outside the listed branch names and
workspace checks keep the full branch and registration comparison. A scoped inventory cannot authorize
general cleanup or lead handoff.

If Git cannot compare patches, the full scan reports
`parity_patch_unavailable` with the affected names and a retry command.
Those topics stay in place. The scan still reports dirty paths and owners,
and cleanup can still use proven ancestry for independent branches.

**A branch that Git cannot read is not one that is not there.** Its file can be
empty after the power went off. Git then leaves the branch out of every list,
and none of its commands repairs it while that file is there. The scan names it
(`parity_name_unreadable`, or `parity_line_missing` where it is the line) and
says how it comes back:

- **Mostly with one command.** It keeps the file as `.git/damaged-…` and takes
  the branch from Git's log, or fetches the line again. If a step fails, for
  example because the server does not answer or has the branch no more, it puts
  the damaged file back, so that nobody takes the line for one that is not here.
  Two people can run the same command, also after somebody has gone on working:
  whoever finds the branch healthy changes nothing. If only the right to read the file is missing, it is a
  `chmod`. A second file such as `main 2`, which a copying program has made, gets
  a name that Git allows if it has a commit.
- **Without a command where one could lose work:** if Git's log does not say
  where the branch stood. Without its file it can then go back to an older commit
  that Git has packed. The answer says so, and `git fsck` names commits that no
  branch has any more.
- **In Git's list of all names, a name can have only zeros.** Git shows it like
  a healthy one, and `git refs verify` finds nothing. The harness takes it for a
  name that Git cannot read. No fetch works while a branch stands like that, so
  one of the server also goes back to where it stood by Git's log. The next
  fetch moves it on.
- A name that can hold a secret is not shown. `git refs verify` names it.

The workspace is not ready while there is such a branch. A landing, a close, a
hand-in or a release candidate stops only where it depends on it: as its source,
as its line, or as the branch that the root is on. None of them goes on with
another line in its place.

**Of some damage Git says nothing**: a folder of branches that nobody may open, or
a damaged table of all names. Then nobody knows which branches are missing
(`parity_names_unreadable`). A landing or a close goes on if every branch that it
needs is there. A clean-up, a hand-over and a migration number wait.
`git refs verify` can say more. The harness asks it itself, once for each
repository, and a second time if something is wrong. That takes a few
milliseconds, and up to 0.4 seconds with 35,000 names. Hooks don't ask it.

**A sentence of Git that the harness does not know closes nothing.** Most are
about something else, for example a file such as `.git/ORIG_HEAD`. `harness
radar` shows it. Only a migration number waits until somebody has looked, because
one that is given twice is with other people before anybody sees it.

Two things are known and not covered, with no real case so far: a folder below
`.git/worktrees` that nobody may open, of which Git says nothing at all, and the
branch that a repository with Git's `reftable` format is on.

A current Radar claim indicates a lease for a path in one checkout. It
does not establish that a process is running. An old claim without checkout
identity cannot account for two copies of the same file. Age is estimated
from file modification time and can be unknown for a deletion. Run the
[checkout audit](../skills/checkout-audit/SKILL.md) before reconciling local
work. The harness never pushes, discards uncommitted changes or drops stashes.

## Settings

The following example selects a default cached remote line and overrides
one sibling repository. Omit the line to use the current branch's remote
upstream, then the first cached origin/qa, origin/main or origin/master.

```toml
[parity]
enforce = true
line = "origin/main"
display_limit = 20
regenerable_dirs = [".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"]

[parity.repos]
api = "origin/qa"
```

Unknown keys and unresolved explicit refs are errors. An absent remote is
informational. A remote with an unpublished line requires a push by the lead.
Disabling enforcement changes the close gate only. It never makes a dirty
workspace ready or grants permission to clean a checkout.

The display limit bounds examples per list. Totals and closure checks still
use all paths. Hooks summarize untracked directories. A full status walk
visits every untracked path, while the number of Git processes is independent
of the number of paths and branch names. Each linked checkout needs its own
status read.

The example shows the default list of rebuildable directory names. A list
in the workspace replaces the defaults. Add a directory only if **all** its
ignored contents can be regenerated. Use an empty list to preserve all ignored
content. Arbitrary patterns and paths are rejected.

## Closing a work item

`harness work done`, `harness work land` and the close after `harness land --apply --work`
check each repository the item touches. The check is offline and sees the remote line
as of the last fetch or push. Pushing a topic to its own upstream does not publish
the work unless that upstream is the approved destination. A local close still needs
no submission in a repository without a remote. An item without files does not
inherit the entire workspace's unpublished work.

A submission saves its commit in each repository. A later hand-in replaces the
previous result, even if a new uncommitted fix means there is no commit to save.
An applied landing or a published candidate can identify the commit that took the
source's place. A candidate prepared only for testing does not count.

`harness work done` judges those results together. Another person's later commit
or edit, even in the same file, does not hold a published result open. If the line
has changed the files again since publication, the close reports that too.
Without a fixed result the close judges [the caller’s checkout](work-close.md#which-tree-and-which-commit-a-close-is-about).

**Nothing unpublished is passed over in silence.** The close looks at every place it
knows of the item: the caller's checkout, each folder the item was worked on in, as that
stands now, each branch that was seen there, and the hand-in. For each one Git answers
what a merge of it would still change in the remote line:

1. by everything since the two parted. That is every file, and also what was committed
   before the item was started.
2. by what was done since the start of the item, in the item's own files.

Where both answers have one of the item's files, that is certainly its work, and the
close is refused. So it is for uncommitted edits to these files. A submodule can also stand
at another commit than the one named for it, because a landing or a pull does not touch its
files. That is nobody's edit, and the refusal prints the command that updates it, and says
where that has to ask the remote. While somebody has a file open that the update would
change, Git does not update. Then the refusal names this file and the close by commit.
Where only the first answer has something, the close goes through. It names the place and
the first few files (`parity_work_elsewhere`) and certifies nothing. A helper that is not
on the item's list, a commit from before the start and the base of a stacked branch all
look like somebody else's work to Git, so they stop nobody.

A hand-in, a recorded landing and a commit named with `--sha` say which work is meant.
The last of them counts, also for a close that names no commit and once the item is closed.
Opening a closed item again (`harness work start --ticket <KEY>`) ends what was said
before: the second round is judged as it lies until somebody says something of it. A start
of an open item ends nothing. An older version can have opened it again and left the commit
of the first round with it. That one does not count either. Where the item's files are judged
as an earlier close judged them, and the line has newer changes of them, the close names those
and certifies nothing, also after a hand-in or with `--sha`. The tests and the review of that
round are about the old files. A fix is judged like the work of a first round, whoever goes on
with the files later, also where it was made before the item was opened again. Of a close that
did not write down what it judged, what was there at the opening tells which files are old.

What stays outside is only named then. After `--sha` the certificate goes all the same
where unpublished work is in the item's own files, where the last hand-in had changes
that were in no commit, and where another place has more of the item's files and the
item has no recorded start, which older versions did not write down. Of a hand-in that an
older version took, only the run it rested on says what was in it. Without that run nothing
is certified once a folder of the item is gone.

Every close asks all of this, also a second one. If that one is refused, the item stays
closed as it was.

In a linked folder every uncommitted file counts that Git shows. In the shared root only
the item's own files do. Other published work of the item that is missing from the result,
or a vanished source, allows the close and prevents certification too. The close removes
nothing.

An identical result covers a squash or a rebase, also where somebody else edited the same
file. A conflict counts as a difference, except where the same lines changed again after the
work was there. The history has to show it: a commit in it left the file exactly as the
folder, or a newer branch made from it, has it now. If an older state of the file came after
that commit, the work was taken back, and the difference stays. It also stays where somebody
else had changed the same file before a squash. The refusal then prints the command that
merges the line into that folder, and never into the shared root. Resolve it there and hand
in the result. If the line had the work already, close by the line's commit with the printed
`harness work land`: that commit can be deployed, and the merge is in no line. Otherwise have
the lead publish the result first. Where the line has the hand-in's own commit and has taken
it back or changed the same lines since, nothing has to be merged: name that commit, it was
published. A hand-in is compared in full since the start,
with helper files, later tests, renames and deletions. The item's own files in it count from
before the start too: whoever hands them in says that they are its work. Only where the line
has changed the same lines of such older work, the close names it and goes through, because
the work can be there. The comparison uses a private object directory with rename detection
disabled. The start counts as a base only where it shares history with the other side. Where
what is judged has the item's files only as they were at the start, or as an earlier close
judged them, a place of the item is compared in full as well: the work can have been finished
in it before.

An item can be started on top of commits that nobody has published, on a parent branch for
example. What it handed in itself is its own, if Git's log says that its branch made it, also
where another item handed in the same commit. Whose the others are is decided in this order:

1. Another item was open in the same folder or branch when it was made: it is that item's. A
   commit from the second in which that item was started or closed does not count for it.
2. Git's log of this item's own branch says that it was made there, by a commit, a rebase, a
   cherry-pick, a revert or a patch: it is this item's, whoever else has it by now or handed it
   in, for example an integration branch or an item that was started on it. That holds too if
   another branch made the very same commit, as a cherry-pick in the same second does. A move
   to a commit that was there already says nothing about whose it is: a fast-forward, a reset,
   and what a rebase was put on. Of a merge only its own commit counts, and not what it brought.
   A script that builds commits says it with `git update-ref -m "commit: SUBJECT"`, once for
   [each of them](neighbours.md#what-counts-as-the-same-place).
3. Another branch here has it, and that branch's own log says that it was made there: it stays
   there. The branch that is named like the line does not count, because a clone puts there
   whatever it finds. A branch that was renamed or copied from this item's takes the log along,
   also a copy of a copy. What that says of this item's branch still counts in 2.
4. Everything else is this item's. That somebody has a commit does not say whose it is: a branch
   that was started on this item, a backup, an integration branch, a copy on the remote and the
   hand-in of another item can all have it from here. Nor does it count that they had it
   earlier. Git's logs do not travel: a branch that came from another machine, or was made
   again, begins a new one.

One case stays open: somebody made a commit for this item on another branch that is still here.
It counts as that branch's, so the close goes through without it. It names the files, and that
branch still has the commit.

Git cannot tell every close that is in order from one where work is missing. So these are
refused too, though nothing of the item is missing:

- No log here says that another branch made what the item was started on. The parent branch is
  gone, was rebased, or is only on the remote. Or it only received the commit, by a
  fast-forward or by `harness land`. Or Git keeps no logs here.
- The log of the item's own branch says that it made commits of the parent branch, because both
  were rebased together before the start, or because the item's was made with `git branch -c`,
  which copies the log too.
- The item's own branch has a commit that was meant for another item, and that one was started
  only afterwards. That the other item handed it in does not change this.

The close goes through without somebody else's commits, and names the files in which the line
lacks something of them. Wherever a refusal sends somebody to publish commits from before the
start or from another branch, it names them, and prints the command that lists what is known of
each of them: `harness radar who --commit`
([what its lines say](neighbours.md#whose-is-this-commit-harness-radar-who---commit)). The
way on is to publish them too, or a hand-in without them, or the unverified close. In the usual
case the parent branch was landed and then removed with its worktree, and the line got this
item's change alone. That takes one step, and the commits stay in: once that landing is published
too, the same close goes through. No command that takes commits out is printed: whose a commit is
stays a guess where no log says it, and only somebody who knows takes work out of a branch. What
the item's own branch made before the start is named apart, as work that has to be published too.

Git combines incomparable bases in the same private directory. A submodule counts by the
commit named in the parent. Edits to unrelated paths inside it do not count. A close compares
trees, which an older `git merge-tree` refuses. The harness needs Git 2.54.0 or newer
([why, and how to get it](protect-a-repository.md#which-git-it-needs)).

A hand-in replaces an earlier one from the same folder and branch, also after an amended
commit. From anywhere else it has to have what the earlier one has. A folder with nothing
unpublished of its own cannot hand in while another one has unpublished work in the item's
files. With `--allow-cross-thread` the claims of the item's own owner do not stop a hand-in.
Everybody else's do.

`harness work land ID --repo NAME --sha COMMIT` judges the named, published commit.
It must carry any hand-in. The line carries one that only merged it and adds nothing to it.
A commit that has the item's files as they were at the start is
refused while a place has later work on them, committed or not. For a shallow history,
restore missing commits and retry. If Git has no common ancestor for the line and a place,
the close is refused and `parity_base_unknown` names the commits. To abandon work, record
why with `harness work done ID --unverified-close --reason "why"`.

## Deployment lines

When an item waits for deployment, it remembers the remote line it landed on
in each repository. The close checks that line even if someone changes branches,
detaches HEAD or sets a different default in `[parity.repos]`. If the cached ref
is missing, run the fetch command in the refusal. If the branch was renamed on
the server, use the alternative command with its new name, for example
`git -C api fetch origin release:refs/remotes/origin/stage`. This restores the
old local tracking ref only. Close the item right away because the next
`git fetch --prune` can remove that ref again. Set the new name in
`[parity.repos]` for future landings.

A deployment profile applies only to its named repositories. Explicit entries
in `[land.environments.test.repos]` replace the role list from
`[ui].frontend_repo` and `[ui].backend_repo`. A value of `[]` explicitly
waives the check for that member, and landing prints the waiver. With no
named members, a single repository is implicit. Multiple repositories need
a named scope for any non-empty `require_deployed_on` list.

A listed line requires a deployment: an item in that repository closes only once
one is shown ([work-close.md](work-close.md#a-required-walkthrough-and-a-deployment)).
Either list asks for it: `require_deployed_on`, or the lines of a repository under
`[land.environments.<name>.repos]`. An older version on the same store does not know
the requirement, and the store keeps it from closing such an item
([work-close.md](work-close.md#an-older-version-on-the-same-store)).

A missing scope blocks landing and the close of an item. An unavailable declared
remote line blocks landing, UI operations and terminal work commands. Other readers
warn once.
Session start checks the declared structure without looking up deployment refs.
It can warn about a missing scope without running Git for that check. Ref
comparisons use only cached remote-tracking refs. Existing flat `[ui]` files
do not select any protected destination.

## Local integration

Use `harness land SOURCE` for preflight, then `harness land SOURCE --apply`.
Specify `--repo NAME` in a multi-repository workspace. The source may be a
local branch or its linked checkout. Cleanup is the default. `--cleanup`
remains accepted. Use `--keep` to land the committed work while its author
continues in the source checkout.

A submodule is a part of the repository whose index names it. It is not landed in,
cleaned up or listed by itself, whatever its `.git` looks like, and `--repo` refuses it
with the reason. Paths in it still belong to it for `verify`, claims and reviews. A work
item with files in it is one of the repository that names it. A
repository that only lies below another one is its own. Where the workspace is a
repository itself, a landing without `--repo` means that one if the source is there and
in no repository below it. A source that is only below is refused with the command that
lands it there, and one that is in several is refused with all their names. Each
repository below the workspace is asked once for this. One that cannot answer, because
Git is too slow or a branch file cannot be read, is never taken for one without the
source: the landing asks for `--repo` then. With `--repo` no other repository is asked.
`--ff-only --apply` without `--repo` means the workspace.

A repository below the workspace can have the workspace's own name. It is then called
`./NAME` everywhere, in `--repo`, in items, receipts, claims and migration numbers, and
the workspace keeps the plain `NAME`. `--repo NAME` is refused for a landing there, with
both ways to say it: `--repo=.` and `--repo=./NAME`. Earlier versions wrote the plain name
for both. An open item is still read right, by its checkout. Receipts, migration numbers
and landings from then count for the workspace. Settings by folder name apply to both.

**One repository of a workspace can be broken**, for example because its `.git` file leads to a folder that is gone.
Whatever only shows something names it and shows the others all the same: `harness radar`, `harness brief`, `harness radar
units`, `harness migration status` and who works where. Whatever changes something by the whole workspace, such as
`harness gc`, refuses all of it. In the program the first is `parity.apart` (or `parity.usable`), the second
`parity.checked_workspace`.

`--workspace` can name a linked checkout of a repository, or the command can run in one.
A landing means its repository then, with the root checkout, the settings, the items and
the records of it. That linked checkout stays, also when it is the source: a landing does
not remove the folder it was asked from.

The sensors read each file as it would stand on the root, merged with what is there. A
finding that somebody else brought onto the root in a file that this source changed too
stops the landing as well, and the reason says that it can come from there. Tests,
callers and screens are asked about every file that changes on the root. That includes
what a source takes back after it was landed.

A landing looks only at its own repository. What is wrong in another repository of the
workspace neither stops it nor is reported by it: damage, a store in an unusual place,
or a configured line that is missing there. `gc`, `doctor` and `radar --check` go on
looking at all of them. The settings of the workspace, its claims, locks and migration
numbers count for every landing. The workspace folder itself has to be sound where it is
a repository. After a landing from a task folder the checkouts of other repositories in
that folder are looked at too. One that cannot be judged stays, and the folder with it.

A behind root catches up by fast-forward if the update leaves local edits intact. Use
`harness land --ff-only --apply` to catch up without a source. Resolve
divergence, staged edits and operations in progress before applying. Other
writers can retain unrelated unstaged edits during integration. The entire
incoming range must avoid their paths, even paths reverted later in the range.

Landing counts and scans commits reachable from the source that the
target does not already contain. Unrelated histories cannot land.
If the target has advanced and the source would require replaying a
merge commit, preview and apply both block. In the source checkout,
merge the target commit shown in the refusal, resolve any conflicts,
verify again and retry the landing. The target can then fast-forward
if it has not moved again.

**A refusal that comes from the state of a repository is an answer.** The verdict is
`BLOCKED`, the command exits 3, and `--json` prints one object with the reason in
`apply_error` or `reasons`. Where the landing could not begin, `code` says which kind:

| `code` | What is so | The way on |
| --- | --- | --- |
| `invalid_source`, `invalid_target` | No branch, commit or checkout has this name, or it names something else | The right name |
| `repo_not_found`, `repo_required`, `repo_is_submodule` | The repository has to be named, or another one | The names there are |
| `no_merge_base` | Source and target have no common commit | A branch from the target, and `git cherry-pick` |
| `history_cut` | A shallow clone, cut before the common commit | `git fetch --unshallow` |
| `git_cannot_read` | An object is missing or cannot be opened, or the file of a branch is damaged. That is never read as "not there" | `git fsck --connectivity-only` names the object. For a branch, the command that brings it back is printed |
| `git_no_answer` | Git took longer than the limit | The same command again |

Nothing has changed in these cases. A shallow root is refused in any case. The history
that proves where its line stands is not there, and one command brings it.

A preview asks nobody but the local store. In a partial clone the content of a source
that was never checked out is not there, and the preview fetches nothing. What is not
there cannot be scanned for secrets, so it stops the landing. It is not counted as a
finding, and the `git fetch` that brings it is printed.

The verdict of a preview is about the source. It can be `READY` while the root is not,
and then a warning says that a landing would stop now, and why.

Git writes the files and the index before it moves the branch. Where it refuses the last
step, for example at a stale lock, the root keeps those files staged. The landing names
them and prints the `git read-tree -m -u` command that takes back exactly that step. It
does not run it. The command refuses where somebody has edited one of the files since,
and leaves every other edit alone.

A landing that put its commit on the root checkout says so in its first line,
`APPLIED, do not re-apply`, whatever happens afterwards.
`APPLIED_PUSH_REQUIRED` means the commits are in local HEAD. The lead reviews
the reported push command and pushes after authorization. With `--work`, an
item that is still open is said next, with the reason and the command that
closes it by this commit, and the command exits 3. The reason can be that the
commit is not pushed yet, that the landing is not finished, that the close
refused the item, or an error. An item that is closed already is said to be, without
a command, one that nobody can read is called not known, and one that is not in this
workspace is called that. With `--json` the same
is in `work_update.not_closed`, `work_update.code` and `work_update.next_command`.
Where the landing itself is not finished, the command is that landing again: it looks at
what was left, and closes the item once nothing is.

When the landing says `landed here, not pushed yet`, the item is open.
After the authorized push, repeat the original landing command, including
`--work`. It recognizes the applied commit and retries the close.

With `--work`, the item is judged for the tree that will stand on the root, not only
for the source. Where the target has moved on, these are two trees: a rejection of
either one refuses the landing before the root moves, and a pass for the source is no
pass for the result. Re-chained migrations change the result once more. The preview
says that it cannot know that tree, and the landing judges it before the root moves.

Something else in the root can change at the same moment: a Git hook writes a
file, or somebody edits one. A step after the commit can fail too, or the source
is locked and cannot be removed. The commit is on the root all the same, so the
landing says `APPLIED`, its verdict is `APPLIED_INCOMPLETE`, it names the first
thing that is left with the way on, and exits 3.
A landing moves the pointer of a submodule and leaves the submodule's files as
they are. It prints the `git submodule update` command that brings them along, and is
finished once they stand there, on the first run as on every later one. With `--work`
the item waits for that too. Each submodule that the landing moved, and every one that is
checked out inside it, is compared with the commit that names it. No setting that hides a
submodule from `git status` or `git diff` counts for that, or for what a landing brings.
If somebody has staged another commit for one, the landing names the command that shows
it and leaves it alone: it can be theirs.

That is a question about the root. A close asks another one: it judges the item by the
commit that the root names for the submodule, whatever is checked out. So a direct close
(`harness work land`, `harness work done`) does not wait for the submodule's files. This
is on purpose.

A linked checkout keeps a store of its own for each submodule. What was committed in it
there is in no other checkout, and the root would name a commit that nobody else has. So
a landing brings that commit into the root's checkout of the submodule before the root
moves: its content alone, no branch and no file. The preview says that it will. If that
fails, the root does not move, and the refusal has the command that does it by hand.
Where neither the root nor the source has the commit, the landing says so and gives the
command that asks the submodule's remote. A commit that came this way is on no branch
until the submodule stands there. An ordinary `git gc` keeps such a commit for two weeks.
The commit still has to be pushed in the submodule's own repository, or nobody but this
machine can check the root out. The landing warns where no remote branch that is known
here holds it. It asks no remote for that. A close names such a commit too, and
[certifies nothing](work-close.md) until it is pushed.
A source checkout whose submodules were initialised stays after the landing: commits
can be in those submodules alone, and Git does not remove such a checkout by itself.
The landing says so and prints no command for it.
`--ff-only --apply` answers `FAST_FORWARDED` in these cases, and exits 3 too.

Where the root is decides the answer, never how the merge ended. If Git cannot say
it, asked twice, the verdict is `APPLY_UNKNOWN`, `applied` is `null` in JSON, and
the landing exits 3. It names the commit and prints the `git branch --contains`
command that shows whether the root's branch holds it. That says nothing about HEAD:
it can stand on another branch, and has to be put back before anything is landed.
The landing removes no source, closes no migration number and no item.
The same landing, run again once HEAD is back, knows and finishes it.

**To finish a landing, run the printed command.** It names the source by its commit ID and
the repository, so it means the same landing whatever became of the names since. The first
line is then `ALREADY APPLIED, do not re-apply`. It adds no commit, runs no gate again and
**removes nothing**. With `--work` it closes the item, or says what the item still waits
for. It exits 0 when the landing and the item are done. What is still there of the source
is named, with the command that removes it or why there is none (see "What is removed").
An unfinished landing does not stop another one, and other landings in between change
nothing about it.

The same command can be typed with the name again while that name means the same commit or
is gone. If the item has a landing on the root that is not finished, and the name is at
another commit now, `--apply` refuses (`name_moved_on`) and prints two commands: one that
finishes that landing, and one that lands the new commit for the same item. That holds for
the same repository and the same line only. An attempt of which nobody knows that it landed
counts for its own name alone, and stops no other branch of the item.

Every printed command names a commit, and a commit has no folder. With `--run-tests` its
tests run in the clean linked checkout that stands at this very commit, as they do for a
typed folder. Where there is none, the landing asks for a checkout or a receipt. Nothing
is removed for a source that was named by its commit.

The root is read once more after the move, on the first run and on each later one. If
somebody took it away from the landed commit meanwhile, nothing is removed and no item
is closed: the verdict is `BLOCKED` and names where the root is now. With `--work` it is
read again before the close and once more inside its write, before anybody can see the
close (`root_left_landing`). That last question is asked once and waits three seconds at
most, because others wait for the write. Without an answer the item stays open.

What is left is the moment between that answer and the end of the write. Git has no lock
for the two together. Somebody who moves the root in it leaves an item that is closed by a
commit that the root does not hold. Look for the commit: `git -C ROOT branch --contains
COMMIT`. Where the root was moved by mistake, put it back on the commit, and all is as
the item says. Where the landing was undone on purpose, open the item again: start it
from its ticket ([a closed work item](work-tickets.md#a-closed-work-item)), or start a
new one where it has none.

An interrupted command (Ctrl-C) exits 130 and says how the root stands, also when it was
only catching up with its line. With `--json` it prints one object, `code` is
`interrupted`. Two things are kept apart: `applied` is whether the root holds the commit
now, `root_moved` is whether it stands somewhere else than before. Each is `true`, `false`
or, where nobody can tell, `null`. `root_before`, `root_intended` and `root_at` are the
commits. `landed_sha` is what the source became, and is empty when the root only caught
up. `next_command` is the same landing again, by commit ID. If the writer has gone on in
the branch since, `later_commits` says so, and that work does not come along. A landing
that was killed prints nothing. Run it again: it knows from its record.

**What is recorded.** Each attempt writes one row before the root moves: which commit the
source *commit* is about to become, where the root stood, its line, its names and its item.
Once the root was seen to hold the result, the same facts are written again as applied. No
row is changed, and none takes the place of another. What a row says of the content counts
while the root holds the result, so an attempt that was refused or killed before the move
is followed by an ordinary landing. For its item a row counts only as applied, because
somebody else's landing can bring the very commit that this one failed to bring. Which
line the commit went to is a third question: an applied row says it, and for another one
Git says whether the branch that was about to move has the commit. A later try writes the
line down where the commit really is. A repository keeps its 500 latest rows. An older one
stays while its item is open, or while its branch or its checkout is still there. A branch
whose tip is on the root without a record stays, and the landing says so.

The code gives a reader what is known to have landed, and the attempts only by a name of
their own. A close also counts a landing that was cut off right after the move: a commit
that a replay made is on the branch only because that landing got there. A source that came
in as it was can have been brought by anybody, also after its own landing was refused. So
its attempt says which line has the commit, and nothing of the item. Where Git gives no
answer the close stops, and nothing is decided.

If the root holds several results of one source, the first in its history is the landing.
If they lie on two sides of a merge, nobody can tell, and the landing refuses and names
them (`several_results`).

Commits can reach the line in another way, combined with those of others. Whoever
publishes them that way records the pair alone: this source commit became that commit.
The close, the board and the next landing read both kinds in the same way, for that very
commit and for no later one of the same branch, and only while Git says that the commit
is on the line. Nothing is removed or finished for such a pair: a landing of that source
says what it was published as, and leaves the branch.

**What is removed.** Only the command that moves the root removes the source, once, and
only what is still exactly what it saw at its start: the checkout with its registration,
its branch and its commit, and the branch with its commit and its log. The checkouts of
other repositories in the same task folder are noted and compared in the same way. What
was made, renamed or switched meanwhile stays, and so does a branch without a checkout
where Git keeps no log (`core.logAllRefUpdates` is off). The landing exits 3 then, says
why, and closes no item. The next try closes it.

A branch that its writer went on in while it was landed stays too. Land the new commits, or
finish the landing without them by its commit ID.

No later command removes a source because it was landed: by then somebody else can work in
what goes by its name. `harness gc --worktrees --branches` lists each branch whose very tip
was landed and whose commit the root holds. A later try of the same landing names its own
source. Both print the command that removes it only where all of this is certain:

- The landing was applied, by a version that wrote down where it began.
- The root holds its commit, and still has all that the branch has of its own. Git is asked
  what it would change to bring all of that in once more, so a change that was taken back
  is noticed however that was done, in whole or in part. It is asked from each commit of
  the branch on: where a later one undid a part of an earlier one, the two together show
  nothing. Later work beside it does no harm. Where the root has changed the same places
  since, nobody can tell, and there is no command.
- A commit is the branch's own if neither the root nor its line had it yet when the branch
  first got it, however it came to the root later: by a landing, by an older version or by
  hand. Git's logs of these branches say that. Where they do not go back that far any more
  (Git drops lines after 90 days), there is no command. Of the root and its line, one that
  goes back far enough will do. What the root got in the very second in which the branch was
  made counts as the branch's own, so a command can be missing there.
- Git could be asked, as for the merge preview of the board: in a private folder outside the
  workspace, so nothing is written into the repository, and without a merge driver of the
  repository. Where it has one, or where there is no such folder, there is no command.
- There was time to ask. In each repository Git is asked for at most 30 seconds, about the
  newest landings first, and about the single commits of a branch only where it passes as a
  whole. A branch that was not reached has no command and says so. The others keep theirs.
- The checkout has nothing but what was landed: no edit, no file that is in no commit
  apart from the build folders of `regenerable_dirs`, no submodule with a store of its
  own, no lock, no claim and no Git operation in progress.

In every other case a sentence says what is there and why no command follows, also where
Git did not answer. The command looks again when it is run: another branch or commit by
then stops it, and Git gives up no edit. What Git ignores in the checkout by then goes with
it. Whether somebody uses the checkout, or keeps it to read, only a person knows. Sources
that are on the line as they are, are cleaned up by `gc` as before.

**Before an older version lands here again, somebody has to look.** Versions before this one
know a landing only while HEAD is exactly its commit. Once the root has moved on, they land
the same source again. If its change was taken back, that brings the change back. It can
happen by a branch, a tag or a commit ID, so no list is complete. The one of `harness gc`
helps with looking, and an empty one is no permission. Finish what is unfinished with this
version, and let the older one land only sources that were never landed.

With `--keep`, the writer can go on in the same branch. The next landing leaves out
what is on the target already, and says how many commits that are. `commits`,
`ahead` and `changed_files` name only what comes in, and `already_there` names the
rest. The receipts of the source still cover every file it ever changed.

A source that has merged the target since is taken as it is, by a fast-forward. What was
landed of it before, as other commits, is in the history twice then. The files are right,
and the landing says how many commits that are. To have each once, bring the new commits
alone onto a branch from the target.

**A landing that was taken back on the root** with `git revert` is still in the root's
history. The same landing answers `ALREADY APPLIED`, and the next one of that source
leaves its commits out, as a merge would. Both name the commit that took it back and the
way to bring it in again: `git cherry-pick -x` of exactly what this source had landed, in
a checkout made from the root. To revert the revert would bring in everything that it took
back, also what somebody else had landed. Nothing is refused. All landings of the same
branch are looked at, so it is also said after later landings, until the commits are
picked again with `-x`, the revert is itself reverted, or the source has taken the root
in and so has seen it. Only Git's own sentences in a message are read (`This reverts
commit ...`, `cherry picked from commit ...`). A change taken back or brought in by hand,
or in a squashed commit without that sentence, is not found.

`doctor --workspace . --fix` can remove unused branches and clean linked
checkouts already contained in the cached line. Patch equivalence alone
does not permit automatic deletion. Review retained content, claims and
failed cleanup in the report before retrying.


Scratch cleanup requires both `harness gc --fix --scratch` and an unused,
user-owned directory at least 12 hours old under the shared scratch root.
The name must start with the literal `scratch_prefix` printed by
`harness gc --json`, which includes the canonical workspace ID. Size or
age alone never authorizes deletion. Review other names separately.

The shared directory walk used by cleanup, private state and skills checks
opens each name without following links. Linux needs search permission on
ancestors and read permission on the final folder. On macOS, search-only
access has not been verified. The walk still requires readable ancestors
there and reports an error if it cannot open one.

Task cleanup records the project, task folder and mirror links before Git
removes a member. If the check finds a replacement or a new mirror, cleanup
leaves it for review. Git still takes a worktree path, so a concurrent
rename after the last identity check can race the removal. The same timing
limit applies to a final unlink or directory removal. If an empty directory
takes the name after the last check, `rmdir` can remove that replacement.
A nonempty replacement keeps its contents. Review retained paths with
`checkout-audit`.

## Open units in a workspace

Run `harness radar units [--workspace DIR] [--json]` for a read-only view of
retained local sources, their work items and their evidence. The command
leaves Git objects, refs, indexes, checkout files and harness records
unchanged. SQLite takes normal read locks and can create or update
`-shm` and `-wal` files beside the local databases, including Radar, work
and receipts. Keep these reads aware of the write-ahead log. In a test
with a concurrent writer, SQLite's `immutable=1` mode missed a committed receipt
that was still in the log. The board saw it. A merge preview also uses
temporary space as described below.

This full view runs on demand. Each physical checkout needs a separate
Git status read, so neither hooks nor `harness brief` run it. A plain folder
of sibling repositories gets one header per repository. Each header shows
the selected local branch, its checkout state and commits ahead of and
behind the cached remote line. The board uses the same policy, root
upstream and fallback order as landing (see Settings). It never fetches.

The header names the tip used for topic comparisons. A root on a protected
line such as `qa`, or on the line named by policy, supplies the local tip.
When the local line is strictly behind, landing first catches up, so the
board uses the cached remote tip. A known local line still works without
a remote. Shallow history or an unresolved explicit line leaves the
comparison unknown. A branch that Git cannot read is one of the unknowns
(`name_unreadable`), and no other line is measured against in its place.

When both counts are positive, the local and cached lines have diverged.
The board still measures each topic against the cached remote tip.
A preview can still say `READY`, with a warning. **`--apply` and `--ff-only --apply` are blocked
until the root is reconciled**, even for a clean preview or fast-forward. Run
the command printed under the warning in that repository. It marks local-only commits with `<` and remote-only
commits with `>`. Applied markers still use the sampled local head,
and work on the line stays bound to its local branch and checkout.
Refresh the comparison after reconciliation.

A topic or detached root remains a unit with a warning. A protected or
configured line identified by the resolver can provide a comparison
marked **fallback**. With no such evidence the comparison is unknown.
Other protected lines appear under the repository header, including the
state of their checkouts. They do not add topic rows.

Each topic row shows its tip, number of commits outside the comparison
tip, checkout state, ancestry and merge result. Detached worktrees keep
separate rows. A contained source stays visible until removed. A
fast-forward means the comparison tip is a strict ancestor of the topic.
It requires no three-way merge. Cherry-pick matches are advisory. A clean
preview says nothing about uncommitted changes or gate eligibility. Review
all named conflict paths. Missing folders or failed previews are unknown.

Checkout locations are relative to the workspace (`.` is its root).
For an external checkout, **worktree #N** means the Nth entry in
`git -C <repo> worktree list`, counting the root as 1. Read the folder
from that entry and confirm its branch or detached tip before acting.
Rerun the board if registrations changed. External paths stay private.

The same work ID can appear under multiple sources and counts once. Work
without a matching source gets its own row. An active claim on an integration
checkout without a matching work item also has a row, with the number of
paths and the age in seconds of the newest claim. A missing work store
reports `work_store_missing`. A missing or unreadable count is `null`.
Zero means the board read the store and found no matching work.
Claims expire under Radar's usual lease. An owner, claimant and verifier
can be different threads.

Verification results identify the actual steps and distinguish evidence for
the exact tip tree from an older tree. A later failed attempt for the same
scope supersedes a pass. A work item can still point to a check on a
different tree. That result applies only to the linked tree.
A result for selected targets does
not certify the whole branch. A combined receipt cannot prove an individual
repository's tree. Reviews and captures show recorded outcomes. The run
column reflects the last local roster sync. A workspace-local verification
or dispatch link must establish one host project for the thread before the
board shows its latest run in that project. Without that evidence the
board reports `run_scope_unproven` and keeps the opaque owner reference.
The board never refreshes the ledger. A host without T3 gets a single availability reason and no thread
column. No host database or provider cache is queried.

JSON schema 1 has `repos`, `units`, `work_count`, `observed_at`, `run_sync_at`,
`unknowns` and `unknown_count`. The header's `main` key names the selected
local line, which can be `qa` or another branch. `head` is its local tip.
`comparison_head` is the actual comparison commit, and `comparison_source`
is `local`, `cached`, `fallback_local`, `fallback_cached` or `null`.
`repos[].warnings` is normally empty. A `line_diverged` warning carries
`code`, `message` and a runnable `next_command` pinned to both sampled
commits. Show the warning with the header even when there are no unknowns.
`other_lines` describes the remaining local lines. A checkout's `location`
is a relative string or the external entry number.

Each source reports its `tip`, `tree`, `ahead` count and `based_on_main`
relative to `comparison_head` when known. `fast_forward` is a separate
boolean or `null`. The `merge` field remains `clean`, `conflict` or `null`.
The board keeps the commit graph internal. To list the commits outside
the comparison line, run `git rev-list <tip> ^<comparison_head>` in that
repository using the sampled IDs. Each unknown names its scope, field
and reason. Missing evidence is a successful observation (exit 0).
No usable inventory exits 1 and invalid usage exits 2. Version 1 excludes
pull request and CI state, hand-in cards, owner holds and active rulings.

The preview runs one Git merge per distinct tip in a batch. Generated objects
live only in a private `harness-<workspace-id>-preview-<pid>-<time>-…` directory. It is
in `/dev/shm`, or in the temporary folder of the user (`TMPDIR`) where there is no
`/dev/shm` to write to, as on a Mac. A close, a hand-in and the list of landed branches
compare in the same way. A short-lived helper removes the directory on success, failure,
timeout or caller death. If the parent is unavailable, inside the workspace or full,
there is no preview. A parent that goes away meanwhile reports `scratch_missing`.
The helper does not lock the directory.
If a sweep removes it before the end of the merge, the board withholds
the preview and reports a failed merge operation or unavailable scratch. In a synthetic
one-file conflict per distinct source, the largest measured allocations at
1, 100 and 1,000 sources were 8, 800 and 8,000 KiB respectively, measured by
`du -sk` after the batch. Larger files and more conflicts can use more memory.

Killing the cleanup helper itself is different from killing the caller.
A forced kill of the helper can leave its private object directory behind.
Git is in its own session. It normally finishes the submitted input and
exits on EOF, but the helper can no longer enforce its timeout.

Currently `harness gc --fix --scratch` only considers directories reported
by the scratch warnings. With the default settings a directory must be at
least 12 hours old and at least 50 MiB, carry this workspace's prefix, belong
to the current user and have no open handles. Smaller abandoned previews,
including all three examples above, stay behind under the current sweep
rule even after 12 hours. That command looks only into `/dev/shm`. What a killed helper
leaves in the temporary folder is for the system to clear, or for you.
