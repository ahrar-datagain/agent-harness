# Who works where: every thread on every machine

Whoever changes something is told who else is changing the same place, on whichever machine, and how to write to them.
Nobody runs a command for it.

**It shows, tells and records. It never stops anybody, never wakes a thread and sends no messages.** The two threads
settle it with each other.

## What a thread reads

After an edit, a shell command (Claude) or at the start of a turn, one line for each place and thread, and one that says how to settle it:

```
Same place, another thread: "Export by batch" on big (running) also changes total in app/export.py (backend).
Settle it directly with that thread, and copy the lead only on a decision. Write to it now: `t3_thread_send(…)`
```

The second line is the same for the next place of that thread, so it comes [once in a conversation](listener.md#nothing-is-said-twice). The
first one comes again when it says something else, for example that the lines clash now.

- **A line comes only if there is something to do.** That is one of three things:
  - What the two share is a tenth or more of what one of them changes. Whoever takes away or rewrites a whole file shares
    every place in it. Then all that they share is named, and both are told.
  - Both have a migration with the same number. Both are told.
  - Both change the same function, however long ago, and no more than three threads change it. What more than three
    threads change is mostly a large screen or a helper of many tests. What is said then depends on what Git says, below.
- **Everything else is a small part and only listed**, in `harness radar` and `harness radar who`. Most threads of a large
  project share something small with many others. A small part that grows is told then.
- **Where both work on one machine, Git is asked whether their lines clash**, with what lies in the two folders now:
  - "Your lines would clash in total in app/export.py": Git could not merge there what the two have done themselves. Then
    they are asked to settle it, however small it is, also where more than three threads change it, and at the top of a file
    outside of any function.
  - "Git would merge your lines without a clash so far": it says no more than that. Two that share much are still asked to
    settle it, because one can break the other's work without a clash. Two that share only a function are told nothing.
  - Nothing is said where nobody can know it: two machines, a file that is new, renamed or deleted, one that is not text or
    has another way to merge in `.gitattributes`, or no answer from Git. Nor if one of them works right beside a line that
    the other one only took over from others: then it could be a clash with somebody else. Then of one function both are
    told "Write to it only if your lines meet", and nobody waits for an answer.
  - Nothing new is said to two threads while Git is asked for them, except one number for two migrations. A clash that begins
    later is told, once for each pair and place. That it is over is only shown in `harness radar`. Once the two have talked
    about it, nothing more is said of it. A talk from before it began does not count.
  - Each place is asked for once a minute at most, for up to 300 files and 15 seconds in one go. Who was never answered comes
    first. No hook and no other machine waits for it: only the one process that looks here asks Git.
- **Whoever waits for a person is named without an address**, for an answer or for the click that moves them. T3 refuses a
  message to a turn that waits, and a thread that has ended its turn would begin another one past the question, or stay
  where it is. It reads its own line once it goes on, and `harness radar` has the address again then.
- **So is a thread that somebody has stopped, and one whose turn was asked for an hour ago and never began.** Nobody reads a message there.
  From 27 December 2026 one of these hung for 36 hours, and other agents wrote it 38 messages. It holds no claim and no room either,
  however many messages it gets. The hour counts from its first message that waits, or from the end of the turn before if that was later.
- **Each is told by its own machine**, once for each pair and place. More edits there are no new reason. At most three
  other threads are named in one reading: first a migration number, then a clash, then others that wait for an answer, then
  those who were at it last.
- **Where an answer is expected, only one is asked to write**: the one whose change made them meet. The other one reads "It has
  been told to write to you, so answer there", and the call for the case that nothing comes by its next turn.
- A thread that rests reads its lines when its next turn starts. Until then it changes nothing.
- **Whoever was stopped by a person is sent nothing**, because a message would start it again. The line says so.
- A child thread that is done is named as finished, with its branch and the thread it worked for. A message to it would
  start a new task. What is published is no reason at all, and a settled thread holds nothing.
- What was there before the list first knew both machines is only listed. It is new as soon as one of the two changes that
  place again.
- More than 20 threads at one place are told nothing. `harness radar` shows them as one line with their number.

**It is settled once both have heard from each other**, counted from half an hour before it began. T3 records who writes
to whom, so nobody reports it. Until then `harness radar` shows it as not answered.

**Two that are in touch are told nothing**: both have heard from each other in the last half hour. On 24 December the first
two pairs had both agreed on it before the line came. If they have talked about something else, it is said as soon as half
an hour has gone by without a word and one of them changes that place again. After a line with "only if your lines meet"
nobody waits for an answer.

## Commands

| Command | Shows |
| --- | --- |
| `harness radar` | Every machine with its threads and when it was last heard, and what this thread shares with others |
| `harness radar threads` | Every open thread that works in these repositories: state, files, migrations, address. `--all` for every project, `--json` for all of it |
| `harness radar who PATH` | Who changes this file, on which machine and in which function |
| `harness radar who --commit COMMIT` | [What is known of a commit](#whose-is-this-commit-harness-radar-who---commit), here and at the shared place: where it was made and lies, and who handed it in. With `--get` [it comes here](#a-commit-from-another-machine---get) |
| `harness brief` | The other machines in one line, and what is not settled yet |

## Whose is this commit: `harness radar who --commit`

```
harness radar who --commit origin/main..05ad472a8fce --work=EX-2

bd57aaf  24 Dec 15:03  Writer  Read the pins once
    Made on 'b1'. On 'b3', 'b2'.
    24 Dec 15:05     EX-1 handed it in, open, ticket last seen as 'In Review'.
    24 Dec 15:11     EX-3 handed it in, open. It was already there when EX-3 started.
    24 Dec 15:17     EX-2, which asks, handed it in, open. It was already there when EX-2 started.
05ad472  24 Dec 15:15  Writer  Sort the slots by time
    Made on 'b2'. On 'b2'.
    24 Dec 15:17     EX-2, which asks, handed it in, open.
    This list knows no more of it. Look at the branches and the author, and run this on the other machines.
```

A refused close prints this command for commits that are not the item's own. It takes commits and ranges as `git log`
does in the folder where you are. `--work` names the item that asks, by its ticket or its ID, so nobody is sent back to
themselves. Git goes by the dates of the commits: if a clock was behind, `git log A..B` can name some that `A` has. This
list doesn't.

**It lists facts and draws no conclusion.** Whoever reads them says who has to publish the commit. Every rule that tried
to say it named the wrong item on some ordinary day.

| What it says | Where that is from |
| --- | --- |
| Made on 'b1' | Git's log of that branch says that this very commit was made there. A rebase or a pick makes a commit of its own. If 'b1' is not among the branches after it, it was most likely amended, rebased or reset since |
| On 'main', 'b3' | The branches that have it now, here and at the server as of the last fetch: first the published line and the root's branch, then those that went on from it the least. Five at most, and how many more |
| Git has it under 'refs/lead/x' | The list knows no branch that has it, only this name. Of all such names it says one: first a folder without a branch ("HEAD in …"), then a tag or what a lead keeps, then what T3 keeps for itself |
| EX-1 handed it in | A hand-in of that item had it |
| It was already there when EX-3 started | The start of that item. So EX-3 went on from the commit, or had made it before |
| Its last hand-in, from …, is not known to have it | That item has handed in again since. Usually it amended the commit |

- **It never says that something did not happen.** Git throws commits away, the store forgets, and there are other
  machines. If the list knows no more of a commit, its branches or its other name, the author and those machines are the
  way to whoever made it.
- **What nobody can look into here is named once at the end,** and the command exits with 1: a hand-in whose
  commits are not all in Git here, a hand-in that names no commit (it was not committed, or an older version did not
  write it down), a history that was fetched in part, a tag or another name below which Git has lost a commit, a damaged
  store, and a branch, a tag or a folder that Git itself cannot read, with the command that
  [brings it back](parity.md). Of such a branch the list still says what was made there, because its log is another
  file. The list also asks `git refs verify`, for damage of which Git itself says nothing. Only what is older than the
  commit by more than a day is left out. So much the clocks of two machines can differ.
- If Git has lost a commit below a branch, a hand-in or a commit that you ask for, it answers nothing about that
  repository. Then the list says so, and which command names what is lost.
- **It knows this workspace on this machine.** A folder with several repositories is one workspace, and each of them is
  another, for threads that have that one alone. So ask there as well, with `--workspace`.
- A submodule counts as a part of the repository that names it. Its own commits are not listed.
- Known, and left as it is: of a commit that was made on two branches in the same second, the list names one. Git's log
  doesn't tell it where a commit without a title was made, or a pick of one that is called "fast-forward".
- Commits of a range of which the same is known stand together. A long range begins with those of which the store says
  something, and every part says how much it leaves out. `--json` has all of it.

### A commit from another machine: `--get`

Where a machine is [the shared place](commits.md) for the commits of all, the command asks there too. So the number
of a commit is enough, on whichever machine it was made, and a short one works:

```
harness radar who --commit 3a18edd95c5e --get

On big, where the commits of all machines lie:
3a18edd  25 Dec 07:40  Writer  Sort the slots by time
    From small: branch 't3/slots'. Thread “The slots”, running: `t3_thread_send(threadId="…", environmentId="…")`.
It came here just now, whole, under refs/harness/got/3a18edd95c5e…. No branch and no file has changed. Look at it with:
    git -C /home/me/project show 3a18edd95c5e
    git -C /home/me/project log 3a18edd95c5e
    git -C /home/me/project diff origin/main...3a18edd95c5e
```

| What to type after `--commit` | What it is |
| --- | --- |
| `3a18edd95c5e` | This commit, wherever it was made |
| `small:t3/slots` | A branch by its machine, as it is at the shared place now |
| `small:refs/harness/open/shop-1a2b3c4d` | The newest snapshot of what is open in that folder there and not committed yet |

Several go in one command. A range is refused with `--get`: its last commit brings the others.

- **Without `--get` it only says whose it is,** and whether it is here. With it, a commit comes here with all commits
  before it and all their files. A name keeps it, because [Git can lose one without](git-packs.md). It gets none where a
  branch or a tag here, or the published line, has it. A later commit of the same line takes the place of that name. To let
  one go: `git update-ref -d refs/harness/got/COMMIT`. If the line breaks off after some of several, those are kept.
- **"Whole" means that Git here has found every object** of that very commit and of all commits before it. If something is
  missing, all of it comes once more. If that doesn't help, nothing is kept and the command says so. In a shallow clone
  nothing is ever called whole.
- **What it doesn't bring:** the content of a submodule and of files in Git LFS. Of a submodule ask for its own commit.
- **"Open work of the folder"** is a snapshot. Its message says what is not in it. **"As it was until"** is what a branch
  had before a rebase or an amend.
- **If the shared place doesn't answer,** the command says why, lists what is known here, and ends with 1. The same if it
  couldn't look into something there. It asks for 30 seconds at most.
- **If a few digits begin one commit here and another one there,** it takes neither and asks for more digits.

**The place decides who gets what, and never the question.** It hands out what a name there holds that is meant for others:
branches, open work, what a branch had before, and what is published. What only T3's own snapshots, a tag or the stash hold
is not there for anybody, also not by its number.

| Who asks | What it gets |
| --- | --- |
| A machine in `[machines]` of the place | All that, if the machine that made it lets it go on to that one ([who may have what](commits.md)) |
| A machine that stands only in `[helpers]`, or one that the place doesn't know | Branches of this harness's own repository, and no word on who works there |

On 594 of 711 collected days the list leads to whoever made the commit. On seven it names a hand-in that nobody can look
into. On the others that branch was deleted without a trace.

## Before a thread is opened: `harness work place`

```
harness work place "Totals per year in the export" --ticket PROJ-12 --files app/export.py app/totals.py
```

It asks no other machine, starts nothing and keeps nothing. Whoever asked decides. One of three things comes first:

| Answer | What it prints |
| --- | --- |
| **Somebody holds it** | At most three open threads that have the ticket or change some of the named files, where in them, and the address. A thread that is done comes after those that are not, with the address of the one it worked for |
| **Nobody holds these files now** | Only if every machine was heard within a quarter of an hour and every named file is there. Most threads still meet somebody later, and both are told then |
| **I don't know who holds it** | The reason: no files were named, one is not in the project, a machine was not heard or not reached, or T3 or a repository of this project can't be read there. Then the three threads whose words are nearest, and no call to begin anything |

Name the files. A title alone says little: tried on 66 real threads, the nearest by its words was a true neighbour in 24.

**The machine.** Each machine reports its projects, links, provider models and limits, processor load, free memory
and disk once a minute. The command lists the machines with room for the current thread’s model, or for any available
model when run outside a thread. It counts recent reservations without making one. A machine that declines work, omits
the project, has an unknown limit or lacks room appears with the reason. A machine marked `last` comes after the
other eligible machines. A file holder can only bring an eligible machine forward.

**The call** for `t3_thread_launch` includes the addresses of the holders in its message. Quoted names are data.
In Claude, Codex and Antigravity with the harness hook, the call uses `auto` and the local project. The hook checks
the selected model at launch. A caller outside those providers gets a concrete destination and its project.

**`notifyOnCompletion` wakes you once, when the first turn of the thread ends, and never again.** For all that comes later
the thread has to say something, and if it can't, [the desk notices](desk.md#seen-from-outside).

What is left unpublished on the branch of a settled thread is not in it.

### A new thread goes to the machine with the most room

Automatic placement and `harness work place` use the same capacity states
as [the machine table](room.md#which-machine-has-room). The preview shows
the state and reason in the terminal and as `state` and `reason` in JSON. Project permissions and provider limits
still apply to each login, even if another login on the same host has room.
When logins report the same boot identity, the sender groups their current
agents and the starts it has promised to any of them. A receiver sees its
own login's reservations from all senders. Two logins on the same host
have separate stores. A promise seen only by the other login is invisible
until the running work is reported. Reader slots remain per login.
An expired host sample supplies no load measurement. A current offer can
still identify the host. Without an identity each destination stands alone.

Avoid busy processors first, then a `full` machine. An eligible offer
with an expired or missing host sample comes after a measured machine
with room, ahead of one known to be overloaded. It stays labelled
`away`. A stale offer, a missing account limit or an unconfirmed project
still disqualifies it. The receiver checks again before accepting. If it
has become `full` since the sender chose it, ordinary and ticket starts
try another eligible choice, even when busy processors were allowed.
When only one choice remains, the sender allows the same fallback as when
it already knew the host was full. An independent reader already selected
can also proceed. Project, account, reader slot, memory and disk requirements
still apply. Permission to use busy processors remains separate.
The preferred reader and machines marked `last` keep their order within that group.
An `empty` machine keeps its advantage while projected CPU use and free
memory per start stay within the host's empty range. The table still shows
the actual reading. The chooser adds the promised starts and the next one to
measured CPU use, and compares that with the processor demand of active
and promised agents. It divides available RAM among the promised starts
and the next one. The 4 GiB start minimum divided by that share gives a
relative memory load for ranking only. The larger of processor and memory
load decides among comparable choices. Complete readings come first and
the sampled limiting resource adjusts close choices. A nearly exhausted account still
carries its usual penalty. A file holder can bring its
machine forward within the chosen state. If all the offers predate the
table, the previous preferences still decide. A named destination stays named.

With the harness hook in Claude, Codex or Antigravity, ask for `auto` to let the harness choose the machine and its project at launch.
Omit `projectId` for the current project, or use an ID from any known machine. The harness matches the project by its
repositories and uses the chosen machine's ID, including when this machine is chosen. A launch can keep its `delegatedFrom`.
The match must be unique and cover more than half of the repositories in the two projects combined. Two out of
three is enough. One out of two is not. If two projects tie for first, name the machine and project explicitly.

| Tool | Example input for work in the project's main folder | For a checkout of its own, add |
| --- | --- | --- |
| `t3_thread_launch` | `{"title":"Read the change","message":"Review the change","environmentId":"auto"}` | `"workspaceStrategy":{"type":"worktree"}` |
| `delegate_task` | `{"task":"Review the change","target":{"environmentId":"auto"}}` | `"isolation":"worktree"` |

The sender counts a start before transferring files. The receiver checks its own latest limits and reserves a
place across all senders before taking the transfer. Neither machine holds a database lock during the trip. A refusal
frees the place and the sender tries the next eligible machine. A reservation expires after 60 seconds, by which time
the active thread normally appears in the list. Each start needs 0.35 of a processor in addition to the measured
load. When all processors are busy, `auto` still chooses a machine and tells the caller. It uses the same
preferences as usual for the chosen reader, machines kept for last and nearly full accounts, then takes
the lowest projected load, including pending starts. An older `empty` or `partly`
reading cannot override that order when every choice is busy. The same applies
to a ticket without a local checkout. A worktree starting here by default
still counts toward this machine's load. Memory, disk, account limits and project permissions still apply. A machine with
`light = true` in `[listener]` prefers another machine for automatic starts and can still run work locally.
A project without Git can start under its confirmed local T3 ID. Its folder name cannot identify it elsewhere.

For helpers and independent readers, a T3 main thread using more than 85% of one CPU counts as busy even when
the rest of the machine is idle. A less busy eligible destination comes first. If the T3 reading is missing
or more than three minutes old, the other measurements decide. The receiver checks its own load for helpers
in both shared and separate checkouts. The [machine report](room.md) also shows the log size.
Neither this measurement nor the size of the log changes the queue for builds or checks.

If the local machine wins, the hook removes `auto` and explains why. When the requested machine has no current
reading for the model or the project has no repository identity, the start stays where it was requested. A named
destination stays named. For `auto` the original local T3 call goes through with one sentence explaining the gap.
A confirmed full account can still prevent automatic placement when no eligible machine has room. In that case
the reply leaves `auto` in place for T3 to refuse and explains when to retry. A missing or timed-out hook cannot
rewrite `auto`. A ticket without a local project stays waiting
until it has a confirmed place. Reuse the same `clientRequestId` for a retry. The harness remembers up to 300
decisions for a week. A failed automatic selection can be tried again.

The roster resolves each limit’s provider, model and family on its own machine. A model must be offered, signed in
and covered by a measurement from the past half hour before it can receive work from another machine.
A missing, future, rounded-only or expired measurement never identifies a free destination.
A reset calls for a fresh measurement even if the last reading was recent. A peer with an older harness cannot
confirm an automatic placement. While versions differ, a new caller can use current local limits before
the next offer arrives. A peer becomes eligible once it publishes scoped limits and can accept a reservation.

The listener checks the local T3 cache at startup and every 30 seconds, outside agent calls. It does this on
machines that accept work or readings and on machines with a local agent active in the past day. At 15 minutes
it asks T3 for a fresh reading of limits only. A reset is due at the first check in the new window. The machine
keeping shared commits leaves 60 seconds between grants per provider. Each machine reads its own account in turn.
During the request, the previous reading counts until its window ends or it is 30 minutes old.
If the keeper is unreachable, the request waits for the next check. A failed provider refresh leaves that
account unmeasured until T3 supplies a new reading. The next exchange publishes changes even on an idle machine.
The receiving machine adjusts the reading time by the clock difference. Provider reset times stay absolute.

Gemini can call `delegate_task` directly or through `tool_call`. The direct answer replaces the arguments
at the top level. A local answer names this machine so even a merge replaces `auto`. The wrapped answer
replaces `arguments`. Placement messages arrive once at the next `PreInvocation`.

**Without an environment ID**, only work with a checkout of its own can move. Naming a machine always wins.
If a named peer has clearly more to do than another, the caller hears about `auto` at most once an hour.
**If the account of a named peer is used up, the caller hears it each time.** T3 accepts such a helper, holds it until the
account has room again, and says nothing.
Explicitly naming this machine is silent.

**A shared helper** works in the project's main folder on the chosen peer. It cannot see edits in the caller's checkout.
T3 still owns the helper. The parent sees it in Lineage and receives its answer or failure.
Use the original `taskId` here for `task_status` or `task_cancel`. A waiting call still waits as requested.

T3 starts a remote helper **with its own worktree** from the other project's default branch. Before sending files the harness checks that this
would give it the same commit as a local helper in each repository. A different or unknown start keeps it here. The branch
can still move between this check and T3's fetch. If the peer fetches from the caller's exact SSH address and repository,
the caller checks its branch directly. Other remotes share the time left in the 11-second trip after the peer answers.

A helper on an unpublished branch can therefore stay here even when another machine has room. With `auto`, the caller
hears why each time. Without an environment ID, the explanation comes at most once an hour.
For independent work, `t3_thread_launch` with a worktree can send an exact starting commit.
In a project with several repositories, a repository excluded by `not_here` stays behind. Every remaining repository
must be present with the same starting commit for a worktree helper.

| It goes to | It stays where it is called |
| --- | --- |
| The machine with the least work per processor, measured by how long programs wait and how many agents run | The call names this machine |
| A linked machine with the project, 4 GB of free memory, 10 GB of free disk and the provider signed in with less than 97 % of its limit used. From 90 % on another machine is preferred | A shared checkout without `auto` or a named destination |
| A machine with room after counting the proposed start and earlier reservations | Scratch work, a specific existing checkout or an explicit list of repositories |

**What travels over SSH**

- For a new thread with its own worktree, the commit that it would begin from here. There it is called `refs/harness/start/…`
  for a day. The main folder stays on its own branch. To bring a commit mentioned in a message, use
  `harness radar who --commit COMMIT --get` there.
- Files the message names outside the repositories, such as a brief in `/dev/shm` or the home folder.
  The harness adjusts home paths for the destination.
- What the new thread writes there stays there. It says in a message what it has found.

The harness checks the files once before contacting any peer. For a worktree launch, repositories refresh in parallel
with four seconds in total. If a peer is silent for four seconds, `auto` can try another with the same brief and
starting commits. All attempts share the listener's 14 seconds. The provider waits 15 seconds for the hook.

**A machine that is to get no agents of others** says so in its own `host.toml`, and one with an older harness gets none either:

```toml
[places]
take = false
```

`last = true` there makes a machine the last choice: it gets a thread only once no other one has room, for example because it may
go to sleep. `not_here` in `[machines.NAME]` holds here too: a project named there doesn't go to that machine.

**Independent readings.** Set `reader_slots` in `[places]` to a number from 1 to 3 to limit simultaneous readings
across projects. A positive value permits those readings even with `take = false`. At the default of zero, `take`
applies to other machines without a separate reading allowance. A reader for a local writer can still confirm
a reservation made on that same machine. A remote request cannot use that exception. The chosen model must satisfy the project’s policy and come from
a provider and model family independent of the writers. The last fifth of each account stays available for leads.
The chooser skips recently failed machine and provider pairs, including accounts with no known reset, and the
receiver checks again just before starting. Existing threads stay on their machines.

**What never leaves this machine** stands in its `host.toml` as well, each with the patterns of what may go all the same:

```toml
[places.shut]
"~/Documents/shop/access" = ["notes/**/*.md"]
"~/Documents/shop/PASSWORDS.md" = []
```

**With `auto`**, the task can travel without a file. The harness leaves behind closed paths and links to them, `.env`
files, passwords or keys, uncommitted changes and files beyond the total of 20 MB. A different file already at the
destination stays untouched. The whole call has three seconds to check up to 2,000 files. A folder that exceeds
either budget stays behind as a unit. Files already checked from other folders can still go.

Name the brief or its specific folder. The harness skips the home folder, its top-level folders, project roots and
folders containing repositories. Each machine keeps its own settings. When you name a settings file, the peer checks
only whether it exists. The caller hears about it only if it is missing.
Skipped folders keep their original spelling in the task. The hint names any requested repository missing on the
chosen machine. Paths through links count as repository paths when they point into the repository.

With `auto`, a named note or folder under `~/.local/state/agent-harness/reference/` travels like any other brief.
The same limits apply, and an existing copy stays untouched. A file that doesn't exist here is a place for the result.

The placement hint fits in 600 characters. It names at most three requested paths with reasons, groups skipped
children by folder and counts any further paths. Git-ignored files are silent unless named directly.

**Without `auto`**, an unpinned task stays with a file that cannot travel. Untouched earlier copies can be refreshed
and each machine keeps its own local rules and tools. The file rules apply to every provider. Invalid `[places]`
settings stop automatic placement.

## What counts as the same place

**What a thread has changed itself.** A branch holds much that others made. Its own are the commits that its own Git log
says were made there, and what is in no commit yet. A commit that several branches have belongs to the one that made it
first. A copy, by cherry-pick or rebase, is the same commit. In one that was amended, only what is new in it is new.

**A script that makes commits has to say so.** Of `git commit-tree` with `git update-ref`, and of a branch that is put on a
finished commit, Git's log only says that the branch was moved. That can be somebody else's commit as well, so nobody is
named for it. Whoever builds commits that way moves the branch once for each of them, in Git's own words:

```bash
git update-ref -m "commit: SUBJECT" refs/heads/BRANCH NEW OLD
```

**Whether lines clash is what Git's own merge says.** It gets only the files that two threads share, in an empty
repository of our own that is gone afterwards. So nothing is written where somebody works, no merge that somebody has set
up is run, and it costs about the same for one pair as for a hundred. Of each thread counts what came after the last commit
that it took over from others, for each file by itself: a commit of others on the same branch that has not changed the file
is passed over. If the two began with different contents, what one has done is first carried over to what the other one
began with, and the other way round. "Git would merge" is only said if all that both have done to the file is known.

**Very many files at once count a little later.** If more than 30 files are open in a folder that were not at its last
look, they count at the first look half a minute later, if they are still open. A check that swaps the files of its folder
for a moment would else meet everybody. The number comes from 1,111 commits on three machines: 98 of 100 change no more
files than that, and between two looks lies much less than a commit.

**What is published is nobody's open change**, on all machines as soon as one of them knows it. The lines are `live` and
`qa` from the [settings of the migrations](migrations.md#settings), and `main` or `master` of every remote. Only the
parents of the commits decide what a line has. Git goes by their dates as well, and after a clock that was behind it calls
some published commits open.

**What a branch began from is not its own**, whoever made it. Work that is finished and not published yet, and whose
thread is settled, belongs to nobody here.

**The function around the change**, as Git names it. Where Git names none, as in JSON or at the top of a file, the file
is the place. Two files with the same migration number are the same place too.

**Where several threads share a folder** Git can't say who it was, neither of open files nor of commits. There the claims
of the radar say it. In a worktree of its own, what nobody has claimed belongs to the thread that has the worktree.
A repository that a worktree only links to is such a shared folder.

A settled, archived or deleted thread holds nothing. A thread that has moved to another machine keeps what it made, under
its new address, also once somebody has settled or deleted its old entry in T3. Whoever was told of it before is not told
again. Each machine follows the 2,000 threads that have left it last.

## Several machines

Each machine keeps the whole list. When two of them meet, each gives the other what it lacks, also what it knows of third
machines. So any machine may be off.

A machine with an older version drops what it does not know, and passes on the rest. So each part says which version of the
form it went through (`DOOR` in `neighbours_list.py`), and one with a gap is asked for again from whoever has it without. A new
field gets a line in `NEW` there.
What a machine says of itself has no gap, whichever version wrote it down there.

They meet as soon as there is something new. During ordinary looks they also ask quiet peers after
two minutes, respecting any longer rest the other machine requested. The verdict of a reader, a no written by hand, a stop, a *don't*
and the end of either don't wait for the end of that rest: a busy machine asks for ten minutes, and that long a yes lay before its piece
went on the main line. Reading a local offer uses the latest local sample without waiting for an exchange. This starts no extra scans when idle. On a quiet
machine, a changed account reading or a T3 main thread crossing the busy threshold still triggers an update.
A busy reading is renewed about once a minute until it clears or becomes unavailable. A new timestamp on
an idle main thread does not start a repository scan. A machine that does not
answer is asked again after half a minute, then after one, two and four, and from then on every five minutes. `harness
radar` names it with the reason, and its threads stay in the list with the time it was last heard.

**Only the usual state folder speaks for a machine.** If you try something with another `XDG_STATE_HOME`, but with the real T3,
that one tells no machine anything, wakes nobody and looks for nothing. On 26 December 2026 such a trial said in the name of a
real machine that threads rest which only waited, and a lead was woken. To play it through, give it a T3 of its own as well.

A repository or a folder in which Git fails is left alone in the same way. What was last read of it goes on, and `harness
radar` names it until it can be read. Git has 30 seconds for each step, so one that hangs does not hold up the others.

**If the file of a branch is damaged**, for example empty after the power went off, its thread keeps the changes that it
had. Git itself then calls every file in that folder new, and none of that counts. `harness radar` names the folder with
`branch_unreadable`. In the folder itself `harness brief` and `harness radar` have the command that
[brings the branch back](parity.md).

**From an edit on one machine until a thread on another one can know it: a few seconds in a repository of ordinary
size, and about ten where a look is expensive.** Measured between three machines at a load of 35 to 55, with a small
invented repository: half within 0.2 seconds, or 6 seconds with a very busy machine, and at most 16. In a workspace
with 60 threads, two large repositories and nearly one command a second one look takes 0.6 to 1.4 seconds of processor
time. What is edited in the pause after it waits for the next one: 10 seconds on average, and 20 at most in 95 of 100
cases.

**To set it up**, name the machines in `host.toml` on each of them, in the same table that [`harness run --on`](room.md)
uses:

```toml
[machines.big]
ssh = "me@big"
folder = "~/.cache/harness-trips"
python = "python3"
uv = "~/.local/bin/uv"
checkouts = []
```

- The same tables can stand on every machine. One that meets itself remembers its name and leaves itself out.
- **A machine has the name that it has there**, in every line and on every machine. What it calls itself doesn't count.
- `ssh` must sign in as the user that T3 runs under, without a password.
- Without any `[machines]` the list has this machine only. One that is only visited has the whole list all the same.
- An older harness, a machine without T3 and a T3 that can't be read are named, each with the reason. Threads that were
  known before stay in the list.
- If a disk was copied, two machines have the same T3 ID. The second one is named and left out until T3 has given it one
  of its own.

**What travels:** titles of threads, names of projects, branches, files and functions, folders, and who wrote to whom and
when. Of our own [forgotten pull requests](pull-requests.md) also the address, the title and what is wrong. Never the text of a message, and never the content of a file. It goes to the machines in `[machines]` and nowhere
else.

**What comes in is checked** before it is kept, and again when it is read: the form, the size, and every text becomes
one plain line without quotes or control characters. A part that doesn't pass is left out, and its machine is named. The
same holds for one that did pass and doesn't fit: it is found by trying, and all others count.

## Files that everybody touches

Generated lists and registries say nothing about who works together. Name them in the project's `.harness.toml`, by name
or by path, also with `*`:

```toml
[neighbours]
ignore = ["registry.json", "app/generated/*", "docs/plan.md#What we learned"]
```

If everybody adds a line to one part of a file, name only that part: its heading or function stands behind `#`. All else in the file goes on counting.

While that file cannot be read, the last settings that could be read go on, and `harness radar` says so. It is read again
when somebody works in the repository and ten minutes have passed, and then it holds in all its folders on this machine.

`harness radar config --disable` switches it off for a project, and then nothing in it is read. `HARNESS_RADAR=0` does it
for a session.

## What it costs

A hook reads one small file and notes which folder was edited. One process on each machine looks for all threads, in the
background and with the lowest CPU priority. It reads the repository that was edited, and with it one folder that nobody has
named for a while: that of a running thread after a minute, of the others after ten. The rules of a project are read again
after ten minutes.

After each piece of work there is a pause that is a multiple of the processor time it took: 20 times after a look, 50
times after Git was asked whether lines would clash, and a minute at most. A machine that is visited says itself how
long it wants to be left alone, for all its visitors together.

**Where there is little to read, all of it together takes 6 to 7 % of one processor, however many others there are.**
Measured with nine invented machines, 60 threads and an edit every four seconds on each: 6.5 % at most with 200 MB of
memory. Half of the edits were known everywhere after 0.3 seconds, and 9 of 10 after 0.8.

**On a large machine it is more, because a pause never takes longer than a minute.** With the pause of 50 times that
there was before, two of our machines took 9 to 11 % of one of 32 processors (51 folders of large repositories) and 7 to
10 % of one of 18 (38 folders in 18 repositories, still without the questions about lines), measured on 24 December 2026
while people worked there. An edit waited 34 seconds on average. The same commands of three minutes were then run
through a copy of the list of the first machine that met nobody, before and after the change: 5.6 and 7.8 % of one
processor, and 34 and 10 seconds until an edit was seen.

**It also goes on with [what is left of a move](move.md#when-the-old-entry-in-t3-may-go)**, and as long as something of one is
open it stays, or begins again. A machine that does not answer a move does not hold up the looks or the exchange, and the
other way round.

The process remembers what Git has said: which commits are open, and for each open file what has changed in it. It asks
again for a file once somebody has written it, for all of a folder once its branch has moved or its `.gitattributes`
have changed, and for everything after somebody has set the clock. What a thread was told is kept for a week, and read
only if it begins again.

The process ends a minute after the last edit, and after ten minutes in any case. As soon as another version of the harness
lies there it ends within seconds, and the next one looks at everything once more. The same goes for whoever answers another
machine, and for whoever brings commits to one place.

## What it does not see

- Sessions outside T3. They have no address.
- A Codex thread that changes files only through its shell is told at its next patch or turn.
- A plan that nobody has begun to write, and two changes in different functions that depend on each other.
- Work on a branch whose thread is settled or gone, also where another thread goes on from it.
- Commits in a submodule, and which one the outer repository names.
- A repository whose history is cut off (a shallow clone) is not recognised as the same one.
- In Python, a change below a function at the top level carries the name of that function.
