# Workspace readiness, and how a change gets onto the line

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
cleanup requires the full scan. The close of a single work item
uses `topic_comparison="ancestry"`. It checks real ancestry, ownership and registrations without computing patch
IDs. A patch match never authorizes removal.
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
general cleanup.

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

The workspace is not ready while there is such a branch. A close or a
hand-in stops only where it depends on it: as its source,
as its line, or as the branch that the root is on. Neither goes on with
another line in its place.

**Of some damage Git says nothing**: a folder of branches that nobody may open, or
a damaged table of all names. Then nobody knows which branches are missing
(`parity_names_unreadable`). A close goes on if every branch that it
needs is there. A clean-up and a migration number wait.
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
upstream, then the first cached origin/qa, origin/main or origin/master,
then what the server itself calls its main line (`origin/HEAD`), such as `dev`.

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

`harness work done` checks each repository the item touches. The check is offline and sees the remote line
as of the last fetch or push. Pushing a topic to its own upstream does not publish
the work unless that upstream is the approved destination. A local close still needs
no submission in a repository without a remote. An item without files does not
inherit the entire workspace's unpublished work.

A submission saves its commit in each repository. A later hand-in replaces the
previous result, even if a new uncommitted fix means there is no commit to save.
`harness work done ID --sha COMMIT` names the commit that took its place on the line.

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
at another commit than the one named for it, because a merge or a pull does not touch its
files. That is nobody's edit, and the refusal prints the command that updates it, and says
where that has to ask the remote. While somebody has a file open that the update would
change, Git does not update. Then the refusal names this file and the close by commit.
Where only the first answer has something, the close goes through. It names the place and
the first few files (`parity_work_elsewhere`) and certifies nothing. A helper that is not
on the item's list, a commit from before the start and the base of a stacked branch all
look like somebody else's work to Git, so they stop nobody.

A hand-in and a commit named with `--sha` say which work is meant.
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
`harness work done ID --sha COMMIT`: that commit can be deployed, and the merge is in no line. Otherwise have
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
  fast-forward. Or Git keeps no logs here.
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
case the parent branch was merged here and then removed with its worktree, and the line got this
item's change alone. That takes one step, and the commits stay in: once that merge is published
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

`harness work done ID --repo NAME --sha COMMIT` judges the named, published commit.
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
`[parity.repos]` for future items.

A deployment profile applies only to its named repositories. Explicit entries
in `[land.environments.test.repos]` replace the role list from
`[ui].frontend_repo` and `[ui].backend_repo`. A value of `[]` explicitly
waives the check for that member. With no
named members, a single repository is implicit. Multiple repositories need
a named scope for any non-empty `require_deployed_on` list.

A listed line requires a deployment: an item in that repository closes as unverified, after somebody
looked themselves ([work-close.md](work-close.md#a-required-deployment)).
Either list asks for it: `require_deployed_on`, or the lines of a repository under
`[land.environments.<name>.repos]`. An older version on the same store does not know
the requirement, and the store keeps it from closing such an item
([work-close.md](work-close.md#an-older-version-on-the-same-store)).

A missing scope blocks the close of an item. An unavailable declared
remote line blocks terminal work commands. Other readers
warn once.
Session start checks the declared structure without looking up deployment refs.
It can warn about a missing scope without running Git for that check. Ref
comparisons use only cached remote-tracking refs. Existing flat `[ui]` files
do not select any protected destination.

## Onto the line

**What was handed in goes there by itself once its reader has said yes.** Nobody has to see the yes, merge the branch or start the release.
The look [every minute](neighbours.md) finds it, on the machine that [brings the versions out](live.md), if all of this holds:

1. **Our own reader has said yes to exactly this commit,** or [it needs none](readings.md#as-a-lead). Everything that it brings along has a yes as
   well. A `READY yes` that somebody has written into an answer lets nothing in, because nobody can tell who made the commit.
2. **Nobody holds it:** no no, wherever it was said, no `harness desk stop`, and no *don't* about it, from its writer or to them. A machine of its writer,
   their lead or its reader that isn't heard could have one, so it waits for that too. The same for any machine that says of itself that it can't read
   right now what was said there. One that is only away for the night holds up nobody else's work.
3. **It joins today's main line without a clash.** A join that nobody had to change by hand needs no reading of its own. A clash that somebody has
   solved does, also if they took one side as it was: that can take out what the main line had.
   Where `merge=union` in `.gitattributes` hid a clash and brought back what one side had taken out, that is one.
4. **The full check is green on the joined state** (`check` in `[live]`, and what takes seconds). So the line only moves to what was checked, and the
   release doesn't check the same tree again, unless the command of the check names `$LIVE`. The main ways decide after that whether it goes out.

What is ready together goes as one. If that is red, they go one by one.

| What happens | Who hears it |
| --- | --- |
| It clashes, it is red, or it brings along what nobody has said yes to | Its writer, once, with the files or with what failed. If they rest they are woken. If they are gone, whoever is above them hears it |
| Somebody says no while it is checked | It stays where it is, and everything is looked at anew |
| The line moves meanwhile, also by hand | It is joined with the new state and checked again |
| Somebody has open changes to the same files in the main checkout | The lead. Nothing of theirs is touched |
| The line itself is red | `harness live` says so, and no writer gets it back |

`harness live` says under "Waits" what has its yes and isn't on the line yet, and why. **You hold a piece?** `harness desk stop UNIT`, or a
*don't* about it. **It was read by somebody whom you have asked yourself?** `harness desk plan --nobody --unit UNIT`. What was handed in before a machine began with this
stays with its lead, until somebody hands it in once more.

It needs a main line that is a branch of the checkout (`line = "main"` in `[live]`). Where one lies at a remote and moves by pull requests, you still do it.
The item is closed by the commit on the line: `harness work done ITEM --sha COMMIT`. For work that came in as another commit, by a
squash or a rebase, name that one. Which branch holds a commit is asked of Git (`harness radar who --commit COMMIT`).

A submodule is a part of the repository whose index names it. It is not cleaned up or listed by
itself, whatever its `.git` looks like. Paths in it still belong to it for `verify`, claims and
reviews. A work item with files in it is one of the repository that names it. A
repository that only lies below another one is its own.

A linked checkout keeps a store of its own for each submodule. What was committed in it there is in no other checkout
until it is pushed in the submodule's own repository. Such a commit certifies nothing ([work-close.md](work-close.md)),
and a checkout whose submodules were initialised is never removed by the harness: commits can be in them alone.

A repository below the workspace can have the workspace's own name. It is then called
`./NAME` everywhere, in `--repo`, in items, receipts, claims and migration numbers, and
the workspace keeps the plain `NAME`. Earlier versions wrote the plain name
for both. An open item is still read right, by its checkout. Receipts and migration numbers
from then count for the workspace. Settings by folder name apply to both.

**One repository of a workspace can be broken**, for example because its `.git` file leads to a folder that is gone.
Whatever only shows something names it and shows the others all the same: `harness radar`, `harness brief`,
`harness migration status` and who works where. Whatever changes something by the whole workspace, such as
`harness gc`, refuses all of it. In the program the first is `parity.apart` (or `parity.usable`), the second
`parity.checked_workspace`.

## What cleaning up removes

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

## Where branches are compared

A close and a hand-in ask Git what a merge would bring, one merge per pair in a batch. No checkout
changes. The objects it makes live only in a private `harness-<workspace-id>-preview-<pid>-<time>-…` directory. It is
in `/dev/shm`, or in the temporary folder of the user (`TMPDIR`) where there is no `/dev/shm` to write to, as on a Mac.
A short-lived helper removes the directory on success, failure, timeout or caller death. If the parent is unavailable,
inside the workspace or full, there is no comparison, and whoever asked says so with the reason. The helper does not lock
the directory. If a sweep removes it before the end of the merge, that comparison has failed.

In a synthetic one-file conflict per distinct source, the largest measured allocations at 1, 100 and 1,000 sources were
8, 800 and 8,000 KiB respectively, measured by `du -sk` after the batch. Larger files and more conflicts can use more memory.

Killing the cleanup helper itself is different from killing the caller.
A forced kill of the helper can leave its private object directory behind.
Git is in its own session. It normally finishes the submitted input and
exits on EOF, but the helper can no longer enforce its timeout.

Currently `harness gc --fix --scratch` only considers directories reported
by the scratch warnings. With the default settings a directory must be at
least 12 hours old and at least 50 MiB, carry this workspace's prefix, belong
to the current user and have no open handles. Smaller abandoned directories,
including all three examples above, stay behind under the current sweep
rule even after 12 hours. That command looks only into `/dev/shm`. What a killed helper
leaves in the temporary folder is for the system to clear, or for you.
