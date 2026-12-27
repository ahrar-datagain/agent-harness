# Every commit goes to one place by itself

Whoever commits on one of our machines need not send it to anybody. Within about a minute it is on the machine that is the
place for all, in the root checkout of the same project. Nobody packs a bundle, and "commit X is ready" is a whole hand-in.
Whoever wants it on another machine types [its number](neighbours.md#a-commit-from-another-machine---get), and it comes.

**It never stops a commit, a push or a turn, and nobody waits for it.** If the place is away, the commits go later.

## What it is called there

| On the machine that made it | At the place |
| --- | --- |
| `refs/heads/fix/totals` | `refs/shared/big/heads/fix/totals` |
| `refs/harness/open/shop-1a2b` | `refs/shared/big/open/shop-1a2b`, a snapshot of work that is in no commit yet |
| What `fix/totals` had before it was rewritten or deleted | `refs/shared/big/before/heads/fix/totals/20261225T010203Z-0123456789ab` |

- `big` is the name of the machine in `[machines]` of the place. The time is when it was over, by the clock of the place.
- None of these names is in `git branch`, nothing is checked out, and nobody's branch moves. `git show NUMBER` just works.
- **Only branches and open work go to the place by themselves.** T3 keeps snapshots of its own under `refs/t3`, and those
  can hold secrets and files of clients. They stay where they are, and so do tags and the stash.
- A branch that only goes on gets no name for what it had before, because it still has it. Nor does a snapshot of open work
  that is replaced by a newer one. Once nothing is open any more, its last state is kept.
- A commit that is on the published line at the place gets no new name.

## What comes back

Even a machine that cannot reach the server can run `git log origin/main`. Every two minutes the same process asks the
place what it has seen on the server. It asks once for all the repositories here, including those in a project with
several. Only missing commits need a transfer. A machine that was away catches up on its next visit.

The place reads `refs/remotes/origin/main` and `refs/remotes/origin/qa`. A project without a main line can have
`origin/master` instead. Both ends also check the names in the [migration settings](migrations.md#settings) and
[parity settings](parity.md). **A commit on a local branch at the place never counts as publication.** What the server
has changed comes only once the place has seen it.

- Both machines must already have the repository and allow it by `not_here`. No repository or remote is set up.
- Each name stands on its own. For `origin/main` the harness keeps the same number under
  `refs/harness/published/origin/main`. It checks both again after the transfer and moves them together.
  A fetch that changes one leaves that name in the hands of whoever fetched it. Other names still go on.
- A name copied with the repository can follow the line too. Both machines must have the same remote address.
  The last entry in that name's Git log here must also be in its log at the place. Only a digest of the entry and
  address goes over the connection. Even a copy made before a later publication can catch up. If the log is absent
  or the entry cannot be found, the name stays put. `harness commits` says how far behind it is when known.
- A name moves only forward. If the server goes back or rewrites the line, the old name stays and `harness commits`
  says which one and at what commit. Other lines go on. A name that disappears stays here too.
- No branch, checkout, stash, tag, `FETCH_HEAD` or address changes. Git runs no hook, pruning or clean-up.
- An older version can still send commits. Until both ends know how to bring the lines back, they stay as they were.
  `harness commits` shows when the machine last asked and what went wrong.

For a T3 worktree on a machine that cannot reach the server, use `baseRef: "origin/main"` with `startFromOrigin: false`.
That uses the copy here. If the last visit failed for this repository or the last confirmation is at least an hour old,
the start still works. The placement suggestion says how old the copy is, or that the time is unknown. It never waits
for another visit. With `true`, T3 tries the remote address if it has one and a failed fetch can prevent the start.

## To set it up

On each machine whose commits are to go there, one line in the table of the place in `host.toml`:

```toml
[machines.big]
# … the lines that are there already
commits = true
```

**Install the new version on that machine first.** Versions from before 25 December 2026 refuse the whole table because of a
word that they don't know. From then on such a word costs only itself, and `harness machines` names it.

Then, on the same machine:

```
$ harness commits send
The commits of this machine go to big.
  shop: 12 names are there, 3 new (0 min ago)
```

It exits with 1 if something has not arrived, and says why. `harness commits` shows the same without sending. At the place
itself it shows how many names lie there of each machine.

The place has to be able to sign in to the machines of its own `[machines]`, as for
[who works where](neighbours.md#several-machines).

**What the place itself makes and has not published lies nowhere else.** So let it send that to one of the others, with one line in the table of that
machine in the `host.toml` of the place:

```toml
[machines.small]
copy = true
```

Then each commit lies on two machines. Nothing else changes: the place stays the place, also for the notes, and what the others
have sent goes no further. States from before and names that are no branch don't go. The place may name itself with `commits =
true`, and the file may be the same on all machines: `copy` counts only at the place. If it stands with two machines, nothing goes from
the place, and `harness commits` says so. What the others send arrives all the same. The machine that gets the copy shows it with `harness commits` too.

## Who may bring and take

**Nothing is pushed.** The machine with a new commit opens an ssh line to the place and offers its commits there for reading.
The place fetches them. So the [check of every push](protect-a-repository.md) stays as it is: it knows no exception, and a push
to the place is checked like any other.

- **The way out takes no address.** It knows only the one machine with `commits = true` in `[machines]`. One that stands
  only in `[helpers]` is refused. If a machine takes runs of checks as well, for which it stands in both under two names, it takes part.
- **Only what was listed can be fetched.** Git serves a small repository that is made for this one visit. It has one name for
  each listed commit and nothing else, and only borrows the files. Whoever asks for any other number gets nothing.
- **The place knows who comes by a secret that it has left on that machine itself**, over its own ssh. The first time a machine
  only says its name. Then the place opens a line of its own to that name and leaves the secret there. So whoever takes the
  name of another machine gets nothing.
- **The secret holds until the machine is started anew.** Then the place leaves another one by itself. So a copy of a disk or a
  restored backup is not taken for the machine that it comes from. It lies in a file that only its user can read, and the
  place keeps only a hash of it.
- **What is set up at the place for the work in a repository is not run**: no hook, no clean-up, no pruning.
- **This is against mistakes.** Whoever has a shell at the place can read the repositories there without the harness.

**To keep a project away from a machine**, name its folder in the table of that machine, on the machine where the project is:

```toml
[machines.small]
not_here = ["~/Documents/shop"]
```

Then nothing of it goes there, also not by way of the place: with each visit a machine says who may have the project by its
own settings. A change of that goes to the place by itself, also without a new commit. What the place has already stays
there. So if the place itself is not to have the project any more, remove its names there. Without the word, or with an empty
list, every machine in `[machines]` may have everything. A folder that is not there keeps nothing away, and `harness
machines` names it. `checkouts` is something else: which projects may run something on that machine with `harness run --on`.

## When it goes

A hook of an agent says that there may be something new. One process on each machine then looks every three seconds whether a
name has moved, and ends 90 seconds after the last hook. It respects `harness radar config --disable` for a project and
`HARNESS_RADAR=0` for a session.

**For what a person commits in a shell** no hook says anything. So each installation on a machine with systemd sets a service.
That is the same process, only that it stays and looks every ten seconds. `harness commits service` shows its file. **On a Mac there is no such service yet.** There a commit from a shell goes with
the next hook of any agent. `harness commits` says so.

## What goes away again

**No commit goes away.** What a branch had before somebody rewrote or deleted it stays as a state from before. `harness
commits` at the place counts them for each machine and says how old the first one is:

```
$ harness commits
The commits of all machines come here.
  /home/me/Documents/shop
    from big: 41 branches, 2 with open work, 18 states from before, the first 3 days ago
A state from before is what a branch had until somebody rewrote or deleted it. It stays, so that no commit is lost, and it
costs nothing. `harness radar who --commit NUMBER` finds it.
The names were last put together 5 hours ago, so that Git stays fast.
```

**Once a night the place does two things by itself**, between one and four o'clock by its own clock. It begins after a visit,
in the background, at the lowest CPU priority, and does one repository after another:

1. **It puts the names together in one file.** A visit writes a file for each name, and with 50,000 of those the start of a
   session took 2.3 seconds instead of 1.0. In one file it took 1.2. That is about the names below `refs/shared` only. All
   other names there stay as they are, and nobody waits for it.
2. **A state from before goes if its commit also lies in a name that stays**: a branch of the same machine as it is now, a
   later state of that machine, or the published line. It is found there as before. Nothing goes because of a branch of
   somebody at the place, of another machine or of open work: those can be gone tomorrow. `harness commits` names one that
   went, `harness commits --json` all of the last night.

While a name of the shared place can't be read there, neither is done in that repository. `harness commits` says so.

**The commits themselves are not packed.** Git can [lose a pack](git-packs.md) while several fetch, and what had come from
another machine could be lost with it. What is stored one by one can't be lost that way.

**While another project [goes first](room.md#let-another-project-go-first)** at the place, nothing of this begins. It is tried
again with a visit after 15 minutes, for as long as it is night. So a release at night that needs a quiet machine takes that
pause. A night without a visit is left out.

From about 20,000 names in one repository on, `harness commits` says that they slow Git down.

Whoever is sure removes a name there with `git update-ref -d NAME`.

## Days that go wrong

| What happens | What it does |
| --- | --- |
| The place is away, or its harness is too old | It tries again after 30 seconds, then after 1, 2, 4 and 5 minutes |
| Two machines come at the same time | The second one waits up to a minute, and then tries again after 30 seconds. Their names never meet |
| The place is restarted in the middle | What was before has its name already. The next visit brings the rest |
| Its disk has less than 5 GB free | It takes nothing and says so |
| A machine was started anew and sends several projects at once | One secret is left for all of them, and each comes again with it. Whoever loses it within 20 seconds gets the next one with the next try, after 30 seconds |
| The place can't sign in to a machine | It takes nothing from that one and says why. It tries again as if it had been away |
| The file of a branch is damaged, or a file beside the branches has a name that Git does not allow (`main 2`) | All other branches go. This one is named, and it is not taken for deleted |
| The name of a branch has a sign in it that nobody sees, or that is no text | All other branches go. This one is named with that sign spelled out, and goes once somebody has given it another name |
| A name at the place is damaged | Git takes nothing into that repository until it is repaired. That is said with the name, and all other repositories go on |
| The place loses its power in the very moment in which the names are put together | Git leaves the file `packed-refs.lock` in the `.git` of that repository, and nothing of it comes any more: `leak_git_failed there`. Once no Git runs there, delete that file |
| A repository is damaged in another way, on either side | That one stays behind with the reason, and all others go on |
| The repository is no project of T3 there | It is named, and asked for again after an hour, or at once with `harness commits send` |
| Two repositories there have the same first commit | The one with the same address or folder counts, else the same name. If that is not one, it is named and nothing goes |
| The clock of the place is wrong | The names from before have a wrong time in them. Nothing is lost |

## What it does not do

- **A shallow clone** is not recognised as the same repository. It is named.
- **Of two clones of a project on the same machine** only one goes, and it stays the same one for as long as it is there: the
  one that came first, and if both come for the first time, the one with the shorter path. `harness commits` names the other
  one, with the folder that goes instead. Use worktrees.
- **A commit that no branch has**, in a worktree without a branch, stays on its machine.
- Files of Git LFS and submodules stay behind. Only what is in the repository itself goes.

## What it costs

Measured on 25 December 2026 with an invented repository of 12,000 commits and 8,000 names, between two folders on one machine
and without a network:

| | Time | Processor, both ends together | Disk at the place |
| --- | --- | --- | --- |
| One commit | 0.7 s | 0.7 s | 28 KB |
| 100 commits | 1.1 s | 1.1 s | 1.2 MB |
| 200 new branches | 1.0 s | 0.8 s | |
| Nothing new | 0.4 s | 0.4 s | |

What the place does itself on each visit was measured on a real one with 25 repositories, while the machine had much other work.
Only the look was measured there, and nothing was sent:

| | Time |
| --- | --- |
| Find the same repository, the first time | 0.7 to 2.8 s |
| Find it again | 0.1 s |
| See what is published there | 0.15 s |
| See what lies there of one machine, before the first visit | 0.01 s |

Between two of our machines a connection takes about a second more. Looking whether something is new asks no Git: 5 milliseconds
for 15 repositories.

Up to 2,000 objects are stored one by one, as if they had been committed there. Only more than that makes a pack. That matters
because Git can [lose a pack that two processes fetch at once](git-packs.md).
