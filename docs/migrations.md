# Everybody's migrations: `harness migration`

Several agents write Alembic migrations at once, each on a branch of its own. This shows each of them what is on the
published lines, what everybody else is writing, and which number is free. It reads Git itself, so nobody has to report
anything.

**It shows and warns. It never stops, refuses or locks anybody.** Only `next` can say no: it decides something, so it
never guesses. See [below](#take-a-number).

## What an agent sees

All numbers, in at most three lines: when a conversation begins, and when the agent opens, writes or runs a migration.
At the start of a turn only what has just become red for this thread. [Nothing is said twice](listener.md#nothing-is-said-twice): after the
next step with a migration only the line comes that says something else.

```
Migrations: before yours 1157 (QA) · yours 1158 > 9412 · use placeholder 9413 (free here), the lead gives the real one
Migrations RED: 1158 is 2 different migrations, on invoice-dates, search: one takes another number
```

The writer of a migration and whoever edited it hear about a clash under its number. This includes the writer of
an earlier version if another migration uses that number. A branch that only took the file over sees a count at
the end. In a shared checkout a file can name its writer. A new clash gets room first, even if it is in another
repository. A neighbour hears about a shared number only where different files use it.

At most two new clashes per folder are shown at once. Each explanation comes once per thread, even across a session
restart. The line with the steps before and after yours counts the clashes still open. A change to a clash or its
return after a repair brings back the explanation. A helper inside a turn leaves the warning for its parent.
What did not fit or could not be recorded waits for another turn. A folder without migrations gets nothing. Gemini takes no text after an
edit, so there the numbers come at the next step, and only after a file was written, because its other steps are not reported.

If the only difference is an earlier version on another unpublished branch, the comparison stays in
`harness migration status`. The same holds for a different parent alone when the full filename and parsed code
match. A split on your branch still gets a warning. If the map finds a newer published version, it says which one to
take. Once a commit is in published history, it no longer identifies a writer on an open branch.

Each published line is checked separately. Two files using one revision, a split, a cycle or a published number
reserved for someone else go in one report on the project lead's desk. The machine that keeps the commits sends it.
Reading the same problem again leaves it read. A repair clears it. Different ends on two published lines are normal.

**A copy without a published line gets nothing either,** if this machine hands its commits to another one. It would be
measured against its own old line, and everything published since then would look new. `status` still shows it all.

`a > b` means that b names a as its parent. Migrations with a comma between them do not follow each other.

An end is a revision that no migration in the same folder on that branch follows. The count includes the
unchanged files. If you edit an earlier revision, the next file still follows it even when that file is already
published. The warning and the choice of a parent for a new migration use the same count.

`harness brief` and `harness radar` show current hints on request. They leave the next turn's warnings unread.
For more, ask:

| Command | Shows |
| --- | --- |
| `harness migration status` | Before yours, yours, after yours, the next free number, and all that does not fit with yours. |
| `harness migration status --all` | Everything that does not fit, and every state of every open migration with its owner, place, tables and functions. |
| `harness migration status --json` | The same for a program: `maps` has the map, `migrations` the reservations, `unread` the repositories that Git cannot open. |

**The next free number in these texts is an estimate.** It is as old as the reading, and somebody else can take it. Only
`harness migration next` gives you one.

## What is read

- The published lines: what is live, and what is on QA.
- Every local branch, also one that is in no worktree.
- Every worktree with the migrations in it that are in no commit yet, also a worktree that is on no branch.

Only folders called `alembic/versions` or `migrations/versions` count. Each has its own numbers.

**This is not seen:**

- What is on a branch that is only on the server. If it is fetched, its numbers count as taken, and nothing else of it
  is shown.
- A change to a published migration that is in no commit yet. In a worktree only files are opened whose name is on no
  line. Once it is in a commit, it is seen.
- A folder that is on no line and not at the top of a worktree, until somebody takes a number in it with `--dir`.
- The name of a table or function that a migration computes. Such files are listed under `computed` in the JSON.

What could not be read is said under "Not read", for example a file that is no Python or a worktree that is gone. If Git
cannot open one repository of several, a line `NOT READ` names it with the reason and what to do, and the others are shown.

## What belongs together

Two files are one migration if a commit made one of the other. Without such a commit three things have to come together:
they have one name, they do the same, and every open migration that yours follows comes before the other one as well.
Comments, the number and the parent do not count for the content. So a second refresh, after another change, is not
taken for the first one.

**One name alone proves nothing, and neither does one content alone.** Then the text only says what they share: compare
them, or keep both if that is meant. You also read that where the line took your migration without those that it
follows.

Whoever follows a migration, or follows something that follows it, was written after it. So nothing is said where such a
one has the same name or does the same again.

Its owner is the branch that brought it in first and still has it like that, by the logs of the branches. A branch that
only joins others never owns what they wrote. `group` in the JSON brings together what has one name and one content or
is connected by a commit. It holds within one answer only.

## What is red

| Red | What to do |
| --- | --- |
| A number belongs to somebody else. | A person [gave it](#numbers-that-a-person-gives-out) to another ticket or thread. Take another one, or settle it with whoever gave it. |
| One number is several different migrations. | One of them takes another number. What is on the line stays. |
| One number is not the same everywhere. | Two went on from one state, or somebody changed what is on the line. Compare them and make one of it. What is on the line stays, and a further change needs a migration of its own. |
| Yours is on the line under its real number, take it out. | Take out your copy. It says this only if both are one migration, as described above, or if yours is a state that the file went through on the line before it got its number there. |
| One name stands for yours and for another one on the line, and they do different things. | Compare them. Keep both until then: yours can have something that the line has not. |
| Yours is an earlier state of another one. | Bring in the published version. If the newer one is still on another branch, check which one goes into the join. |
| Yours follows a number that is on no line and no branch. | Follow the number that the line gave it, which is named if it is known. |
| One migration has two real numbers. | Keep one. |
| A number is far above the line, for example 99999999 above 1168. | Give it one from `harness migration next`. Nobody else's next number goes on from it. |
| Two write the same function, and neither follows the other. | One of them follows the other and contains both changes. Otherwise the one that runs last wins. |
| Your branch has several ends. | One has to follow the other. |
| Two follow each other. | None of them can run. Give one of them another parent. |

Only said, not red: two change the same table, two do the same and are not proven to be one, a migration has both its
number and its placeholder, two open ones have one name, a branch no longer has a migration that it had at the last
look, or the file of a [given](#numbers-that-a-person-gives-out) number is on a line and nobody saw it on a branch
before. Then nobody can tell whose file it is. Whoever gave the number, and whoever it was for, reads that once.

## Take a number

```sh
harness migration next --slug invoice_dates
```

**A number is taken once it was seen anywhere:** at the beginning of a file name or as a revision, on any branch, on any
line, in any worktree, under `--base`, or in a reservation. The list of all numbers only grows. It lies beside the
reservations, and neither a lost map nor a changed setting takes anything from it. You get the first number above all of
them that is no placeholder, also when several ask at the same moment.

**A number far above the line moves nobody's next one.** Far above is what is more than twice as high as the next lower
number and a thousand on top. If the line ends with 1168 and nothing lies above it, that begins with 3336. Where all
numbers are dates, the line is as high as they are, and nothing changes. Such a number is red until it gets another one,
and nobody else gets it either. If it comes onto the line all the same, it counts again. This needs
[settings](#settings).

It follows the last migration on your own branch, or else the last one on the lines. `--base` names another commit.

`--dir` names another folder than `alembic/versions`. Write its path in the repository or in full, also through a link.
It is always kept under its one path in the repository.

It reserves nothing, exits with 3 and says why:

- The folder is not in the repository, or nobody can enter it. Or it holds no migrations: it has a folder of migrations
  in it, or its files have no revision.
- A line that is named in the settings is not here.
- **Nobody can read a file or a folder of migrations, in any worktree.** It can have any number, whatever its name says.
  The same holds where the number is computed, and where a file cannot be parsed and does not say one number in plain
  text. Open, repair or remove it.
- **Git cannot read a branch or a line**, for example because its file is empty after the power went off. Git leaves it out
  of every list, so its numbers would be given out a second time. The answer names it and mostly the command that brings
  it back ([what that does](parity.md)). The same holds for a branch whose commit is gone, and for a worktree on no
  branch whose own `HEAD` is damaged: only that has its commits. If something is wrong that nobody can name, the answer
  says so, and `git refs verify` can say more. The machine that gives the numbers says all this of its own branches too,
  before it calls a folder of migrations one that it does not have.
- The list of numbers or the reservations cannot be read, or somebody holds them.
- Nobody can tell what to follow: your branch or the lines have two ends, two migrations follow each other, a file on
  your branch does not say what it follows, or two files in your folder have one revision. Repair that, or say what to
  follow with `--base`. That is also how you get the number that you need for the repair.
- The folder has IDs and no numbers. Alembic makes the ID itself.
- There are no settings, and far above the numbers of the line begins another group, for example 9682 above 1168. These
  can be placeholders. [Write the settings](#settings), also if they are none.

It stops as well where [nobody can say which settings hold](workspace-policy.md#when-nobody-can-say-which-file-holds).

`harness migration release NUMBER` gives a reservation back, and `mark-landed NUMBER` closes it. The number stays taken.

## Numbers that a person gives out

`next` knows what it gave itself and what has a file. If a person gives numbers out as well, tell the harness, or it
gives them once more:

```sh
harness migration give 1242 --for SHOP-438
harness migration give 1234-1240 --for mcp:launch:0123 --by "the owner"
harness migration give < page.txt
```

A page has one line for each number or range, and whom or what it is for can be a ticket, a thread or any words:

```
1234-1235 = SHOP-775
1242 = author columns, part two
```

From then on each of them is a reservation like any other. `next` goes on above the highest one and leaves the gaps
alone. `status --all` shows it as "not on a branch yet" and who gave it, and a thread, or the branch of a ticket, reads
in its turn which numbers are for it. What `next` gives stands in the same list, and whoever has given numbers out reads
it once in a turn.

**All or none.** If somebody else has one of them, nothing is written and the answer says who. `--rest` then gives all
the others. These belong to somebody else:

- It is reserved or given to somebody else, also if that one has given it back.
- Its file is on a branch of another ticket or thread.
- It was here before. Nobody knows whose it is.

**What has its file already is simply done,** and the answer lists it. A given number is settled by itself: on a branch
the list says where it is, and on a line it leaves the list.

If the file clearly belongs to another ticket or thread, its writer gets a red warning. Whoever gave the number and
whoever it is for still get a note. The clash stays red in `status` when the file lands, until somebody releases the
number. Only tickets like `SHOP-438` and thread IDs can be told apart like that. With other words compare for
yourself what the list says.

**Where nobody can read something, a person gives no number either.** A damaged branch, a file that nobody can open or
a line that is not here can have the very number. So `give` stops for the same reasons as `next`, with exit 3, and says
the same reason and what to do. Repair that first, then give the number. Only for missing settings `give` does not wait.

Nothing is written either if a line is no number with somebody it is for, if one line has several numbers, if a number
is there for two or is a placeholder, or if it is far above the last one on the line: a number is never free again, so
one digit too many would stay.

A page can go in before there are [settings](#settings). `next` waits for them where placeholders are in use.

`release` gives it back for whoever has it and for whoever gave it. Given numbers hold up no hand-off to another lead.
Its text says how many there are.

Reservations are kept once for each repository, whether you ask in it, in a worktree or in the folder above it. Those of
older versions stay where they are and are read along. The other way round it does not work: an older harness does not
know the new list and can give out a number once more. So keep no older one beside it, for example in the environment of
a project.

## On several machines

Two lists for one repository give one number twice. So one machine has the list, and all others ask it over ssh. On each
of the others add one line to [its entry in `host.toml`](room.md#allow-a-machine). On the machine itself nothing
changes:

```toml
[machines.main]
# ... ssh, folder, python, uv and checkouts, as for runs
numbers = true     # it gives the numbers of migrations. Only one machine can have this line
```

**Install the harness on every machine first, then add the line.** The machine that has the list has to know the
question, and an older harness refuses a `host.toml` with a line that it does not know. So take the line out before you
go back to an older one.

From then on `next`, `give`, `release` and `mark-landed` are answered there, whichever machine they come from, and two
who ask at the same moment get two numbers. The list says on which machine a number was asked for.

All numbers that are known here go along with every question, also with those of the background reader below. So a file
that somebody numbered without asking counts there too. The answer brings a copy of the whole list. If the list is ever
lost there, the next question from here brings it back: every number, and whose the open ones are. A number that was
given back shortly before can stand there as reserved again. That costs a gap and nothing else.

**What nobody can read here holds up a number here**, whatever the other machine says: it cannot know of it.

**If it can't be reached, there is no number.** The answer says so, exits with 3 and tells you how to go on: with a
placeholder that is free here, or, in a project without placeholders, under any name until you join it. Then ask again.
The same holds if it does not have the repository at the same place below the home folder. `harness move project` puts
it there. And it holds for a folder of migrations that no branch there has yet: fetch yours there first.

If only the answer was lost, ask again in the same way. You get back exactly what was reserved for you, also what it
follows, and no second number. If you have found it in the list and written its file meanwhile, you get the next one.

`status` asks as well. **A turn never does.** It shows the reservations of that machine as they were when they were last
read, says how old they are, and names no next number. The reader in the background brings them at most every 15
minutes, and only while somebody works here. Nothing is decided by this copy. Landing and `work done` don't ask either:
a number that lands here is settled there once the line is fetched there.

`harness work handoff` and `harness move` name the numbers from this copy too, and the hand-off says how old it is. A
number that was asked for on this machine holds up a hand-off here, as before. One that was asked for on another machine
is only named, also on the machine that has the list.

What was reserved here before stays in the list here, and `release` finds it.

## Settings

In the [workspace policy](workspace-policy.md). All of them are optional.

```toml
[migrations]
live = "origin/main"          # default: origin/main, or else origin/master
qa = "origin/qa"              # default: origin/qa, where there is one
placeholder = "9"             # a number that starts with this ...
placeholder_digits = [4, 6]   # ... and has this many digits is not a real one yet
```

A placeholder is for a project whose migrations get their real number only when they are joined. It is shown as one,
never counts for the next free number and is never given out. Without the last two settings nothing is a placeholder.
With them, hints and `status` suggest a placeholder free here. If the open reservations without files name one giver
through `migration give --by`, the hint names them. Otherwise it says “whoever joins it gives the real one”.
Whoever joins the branches gets that number with `harness migration next`.

**Install the harness on every machine first, then add the table.** An older one warns about a table that it does not
know. Until the table is there, the next number is shown as not clear and none is given out.

## What is kept

One file for each repository in `~/.local/state/agent-harness/migrations`, shared by all its worktrees: what each
migration says, by its Git ID, and the last map. So only what is new is parsed again. If this file is broken, the next
reading makes it anew. A turn reads only its checkout's summary and asks Git nothing. One background reader per machine
collects requests for maps over three minutes old and starts at most once in three minutes. It has a minute to work.
Branches with the same migration folder share one reading of it. The reader checks the files on disk again, asks Git
for the changes in new commits and reuses comparisons whose inputs still agree. A branch that went away no longer
contributes a warning. Its numbers stay taken. Both `next` and `status --all` still count every local branch.

An unchanged summary stays in place. The reader records when it last checked the map separately. It removes summaries
of worktrees that are gone. Only the background reader compacts the database, and only when more than half the pages
are free and there is room for the temporary files. A turn never does this work.

The first `status` or `next` in a repository begins the map. A turn begins it by itself only where the folder is at the
top of the repository.

With `harness radar` switched off the turns say nothing from the next reading on, and the commands still work.

## What it costs

Git reads the branch tips and the new folder IDs in batches. A changed published line requires another look at which
commits are reachable. In an invented repository with 164 branches, 82 worktrees and 588 published migrations, on a
machine with much other work, the first look took 2.5 seconds, the next ones 0.6 and `next` about 1. A turn takes about
50 ms longer than without migrations. If its text is not there after half a second, the turn goes on without it.

Asking [another machine](#on-several-machines) takes longer. Between two of ours, with 112 worktrees and 339 branches on
the busy one that gives the numbers, `next` took 9 to 14 seconds, and up to 30 the first time: 3 to sign in there, 5 for
its look, 1 to start the harness, and the look here. A question is given up after a minute, and one of `status` or of
the reader in the background after 20 seconds.
