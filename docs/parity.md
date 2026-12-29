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
cleanup requires the full scan. A patch match never authorizes removal.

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

The workspace is not ready while there is such a branch, and nothing goes on with
another line in its place.

**Of some damage Git says nothing**: a folder of branches that nobody may open, or
a damaged table of all names. Then nobody knows which branches are missing
(`parity_names_unreadable`). A clean-up and a migration number wait.
`git refs verify` can say more. The harness asks it itself, once for each
repository, and a second time if something is wrong. That takes a few
milliseconds, and up to 0.4 seconds with 35,000 names. Hooks don't ask it.

**A sentence of Git that the harness does not know stops nothing.** Most are
about something else, for example a file such as `.git/ORIG_HEAD`. `harness
radar` shows it. Only a migration number waits until somebody has looked, because
one that is given twice is with other people before anybody sees it.

Two things are known and not covered, with no real case so far: a folder below
`.git/worktrees` that nobody may open, of which Git says nothing at all, and the
branch that a repository with Git's `reftable` format is on.

A current Radar claim indicates a lease for a path in one checkout. It
does not establish that a process is running. It ends at once if somebody
settles, archives or stops the thread, if a child has done its task, or if
its turn was asked for an hour ago and never began. The
last holder is still named beside a changed file. A thread that T3 has only
put to rest keeps its claims until the lease runs out. An old claim without checkout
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
line = "origin/main"
display_limit = 20
regenerable_dirs = [".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"]

[parity.repos]
api = "origin/qa"
```

Unknown keys and unresolved explicit refs are errors. An absent remote is
informational. A remote with an unpublished line requires a push by the lead.
Nothing reads `enforce` any more. A file that still has it is in order.

The display limit bounds examples per list. Totals still
use all paths. Hooks summarize untracked directories. A full status walk
visits every untracked path, while the number of Git processes is independent
of the number of paths and branch names. Each linked checkout needs its own
status read.

The example shows the default list of rebuildable directory names. A list
in the workspace replaces the defaults. Add a directory only if **all** its
ignored contents can be regenerated. Use an empty list to preserve all ignored
content. Arbitrary patterns and paths are rejected.

## Onto the line

**What was handed in goes there by itself once its reader has said yes.** Nobody has to see the yes, merge the branch or start the release.
The machine that [brings the versions out](live.md) does it as soon as it hears of the yes from another one, or with its next [look](neighbours.md), if all
of this holds:

1. **Our own reader has said yes to exactly this commit,** or [it needs none](readings.md#as-a-lead). Everything that it brings along has a yes as
   well. A `READY yes` that somebody has written into an answer lets nothing in, because nobody can tell who made the commit.
2. **Nobody holds it:** no refusal from [its reader](readings.md), no `harness desk stop`, and no *don't* about it, from its writer or to them. A machine of its writer,
   their lead or its reader that isn't heard could have one, so it waits for that too. The same for any machine that says of itself that it can't read
   right now what was said there. One that is only away for the night holds up nobody else's work.
   It waits as well if it shares commits with another open piece that somebody holds, unless that one is built on it. And "nobody has to read it"
   doesn't count for a commit that such a piece has handed in too, as long as that one has no yes.
3. **It joins today's main line without a clash.** A join that nobody had to change by hand needs no reading of its own. A clash that somebody has
   solved does, also if they took one side as it was: that can take out what the main line had.
   Where `merge=union` in `.gitattributes` hid a clash and brought back what one side had taken out, that is one.
4. **The full check is green on the joined state** (`check` in `[live]`, and what takes seconds). So the line only moves to what was checked, and the
   release doesn't check the same tree again, unless the command of the check names `$LIVE`. The main ways decide after that whether it goes out.
   A `check` that doesn't name `$COMMIT`, like `make check`, sees the files of the main checkout. So it can't look at anything before it is on the line,
   and only the release asks it. Its answer counts only if that version lay there from beginning to end. Otherwise the version waits and is tried again.

What is ready together goes as one. If that is red, they go one by one. A join is called "Join" and what the newest commit of the piece says of itself that is no merge. Each piece
gets one, also if it has the main line in it already, so the first parent of what comes onto the line is always the line as it was.

| What happens | Who hears it |
| --- | --- |
| It goes there | Nobody. Until then `harness desk` says where it is, and then it leaves the desk |
| It clashes, it is red, or it brings along what nobody has said yes to | Its writer, once, with the files or with what failed, and again if it is something else by now. If they rest they are woken. If they are gone, whoever is above them hears it |
| It isn't there an hour after its yes, whatever holds it up | Its lead, once, with the reason that `harness live` has. Half of the first 45 pieces took 4 minutes, and the slowest took 35 |
| Somebody says no while it is checked | It stays where it is, and everything is looked at anew |
| Its reader says no after it joined | On a local line the harness checks a reversal of that join, tells the writer when it comes off and brings the whole piece back on approval. The lead hears of a clash, a failed check or an already merged pull request. |
| The line moves meanwhile, also by hand | It is joined with the new state and checked again |
| Somebody has open changes to the same files in the main checkout | The lead. Nothing of theirs is touched |
| The line itself is red | `harness live` says so, and no writer gets it back. After an hour the leads of what waits hear it |

`harness live` says under "Waits" what has its yes and isn't on the line yet, and why. **You hold a piece?** `harness desk stop UNIT`, or a
*don't* about it. **It was read by somebody whom you have asked yourself?** `harness desk plan --nobody --unit UNIT`. What was handed in before a machine began with this
stays with its lead, until somebody hands it in once more.

It needs a main line that is a branch of the checkout (`line = "main"` in `[live]`).

**Where the main line lies at GitHub** (`line = "origin/main"`, nothing else is needed) a yes merges the pull request. It has to be an open one of ours that ends with
the commit that was handed in. Once all its checks there are green, the harness squashes it, and what happens after a merge stays as it is in that project. While checks are at
work it looks every half minute, and a no still stops it. A red check or a clash goes back to the writer, as above. If there is no such pull request, `harness live` says so.
Its ticket hears of it by itself. Which branch holds a commit is asked of Git (`harness radar who --commit COMMIT`).

A submodule is a part of the repository whose index names it. It is not cleaned up or listed by
itself, whatever its `.git` looks like. Paths in it still belong to it for `verify`, claims and
reviews. A repository that only lies below another one is its own.

A linked checkout keeps a store of its own for each submodule. What was committed in it there is in no other checkout
until it is pushed in the submodule's own repository. So a checkout whose submodules were initialised is never removed by the harness: commits can be in them alone.

A repository below the workspace can have the workspace's own name. It is then called
`./NAME` everywhere, in `--repo`, in receipts, claims and migration numbers, and
the workspace keeps the plain `NAME`. Earlier versions wrote the plain name
for both. Receipts and migration numbers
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

An open thread or a turn that runs or waits keeps its checkout and branch, even without a claim.
If T3's list can't be read, nothing is removed.

On Linux the hourly disk check also cleans up T3 checkouts for projects with a `line` in `[live]`.
Every thread using the checkout must have been settled, archived or deleted for at least two days.
A claim, a process using the folder, a Git operation, a missing branch or an uncertain check keeps it.
So does any edit or extra file, including ignored files, except for disposable caches and installed packages.

A lone, untracked `.lane/PIECE.md` may go on a later pass once its bytes match the [confirmed copy](commits.md) under `refs/harness/open/FOLDER`, where FOLDER is the checkout's last path component.

If the cached main line contains the tip, the branch goes with the checkout. Otherwise the folder can go
only after [the shared machine](commits.md) has acknowledged the unchanged Git names. The branch stays
so that a message to the thread brings its own work back. The hourly check leaves stashes and unrelated
branches alone. Each removal goes into `disk/worktrees.jsonl` with the day, path, branch, commit and allocated bytes.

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
