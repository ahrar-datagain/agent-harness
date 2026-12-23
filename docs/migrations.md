# Everybody's migrations: `harness migration`

Several agents write Alembic migrations at once, each on a branch of its own. This shows each of them what is on the
published lines, what everybody else is writing, and which number is free. It reads Git itself, so nobody has to report
anything.

**It shows and warns. It never stops, refuses or locks anybody.** The one command that can say no is `next`, see
[below](#take-a-number).

## What an agent sees

At the start of a turn, without asking, at most three lines:

```
Migrations, since your last turn: 1160 went to filing-days, next free is now 1161
Migrations: before yours 1157 (QA) · yours 1158 > 9412 · next free 1161 · read just now
RED: 1158 invoice_dates on your branch is older than search
```

All of them come at the first turn and whenever something has changed. Otherwise it is one line, and what is red stays in
it as a count. An agent that has no migration reads one line, and only when something has changed. A folder without
migrations gets nothing.

`harness brief` and `harness radar` show the same lines. For more, ask:

| Command | Shows |
| --- | --- |
| `harness migration status` | Before yours, yours, after yours, the next free number, and all that does not fit with yours. |
| `harness migration status --all` | Every open migration with its owner, place, tables and functions. First what goes wrong when branches are joined, then old copies. For the lead. |
| `harness migration status --json` | Everything, for a program: `maps` has the map, `migrations` the reservations. |
| `harness migration status --fresh` | The same as without it, after forgetting what was kept. See [what is kept](#what-is-kept). |

## What is read

- The published lines: what is live, and what is on QA.
- Every local branch, also one that is in no worktree.
- Every worktree with the migrations in it that are in no commit yet, also a worktree that is on no branch.

Only folders called `alembic/versions` or `migrations/versions` count, wherever they are in the repository. Each has its
own numbers.

**This is not seen:**

- A branch that is only on the server. Fetch it and check it out.
- A change to a published migration that is in no commit yet. In a worktree only files are opened whose name is on no
  line. Once it is in a commit, it is seen.
- The name of a table or function that a migration computes. Such files are listed under `computed` in the JSON.

What could not be read is said under "Not read", for example a file that is no Python or a worktree that is gone.

## What is one migration

Two files are the same migration if they have the same name without the number, or the same content, or if a commit made
one of the other. So a migration stays the same one when it gets another number. Comments do not count. Two with one name
are different ones if both say which tables and functions they change, and share none.

Its owner is the branch that brought it in first, by the logs of the branches. A branch that only joins others never
owns what they wrote.

## What is red

| Red | What to do |
| --- | --- |
| Two different migrations have one number. | One of them takes another number. If one agent wrote both, only that agent is told, and it is not red. |
| Yours is on the line under its real number. | Take out your copy. |
| Yours is on the line under the same number, with other content. | Take the one from the line. A further change needs a migration of its own. |
| Your copy is older than another branch's. | Bring in the newer one. It says whose that is. |
| It follows a number that is on no line and no branch. | Follow the number that the line gave it, which is named if it is known. |
| One migration has two real numbers. | Keep one. |
| Two write the same function, and neither follows the other. | One of them follows the other and contains both changes. Otherwise the one that runs last wins. |

Only said, not red: two change the same table, a migration has both its number and its placeholder, or a branch no longer
has a migration that it had at the last look.

## Take a number

```sh
harness migration next --slug invoice_dates
```

It reserves the number that `status` names, also when several ask at the same moment. That number is one more than the
highest on any line, branch or worktree, the highest ever seen, and all that were ever reserved. The new migration follows
the last one on your own branch, or else the last one on the line that is furthest ahead. `--base` names another ref.

It reserves nothing and exits with 3, and says why:

- The folder has IDs and no numbers. Alembic makes the ID itself.
- The next number is not clear. Far above the numbers of the line begins another group, for example 9682 above 1168.
  These are placeholders that no setting names, so [write the settings](#settings). If it was a slip, give that migration
  another number and run `harness migration status --fresh`.
- [Nobody can say which settings hold](workspace-policy.md#when-nobody-can-say-which-file-holds).

`harness migration release NUMBER` gives a reservation back, and `mark-landed NUMBER` closes it.

## Settings

In the [workspace policy](workspace-policy.md). All of them are optional.

```toml
[migrations]
live = "origin/main"          # default: origin/main, or else origin/master
qa = "origin/qa"              # default: origin/qa, where there is one
placeholder = "9"             # a number that starts with this ...
placeholder_digits = [4, 6]   # ... and has this many digits is not a real one yet
```

A placeholder is for a project whose migrations get their real number only when they are joined. It is shown as one and
never counts for the next free number. Without the last two settings nothing is a placeholder.

**Install the harness on every machine first, then add the table.** An older one warns about a table that it does not
know. Until the table is there, the next number is shown as not clear and none is given out.

## What is kept

One file for each repository in `~/.local/state/agent-harness/migrations`, shared by all its worktrees: what each
migration says, by its Git ID, and the last map. So only what is new is read again. A turn reads this file and asks Git
nothing. If it is more than a minute old, one reader starts in the background, however many turns ask, and the next turn
has the result. Until then the line names what was written in your folder since.

The first `status` or `next` in a repository begins the map. A turn begins it by itself only where the folder is at the
top of the repository.

The highest number is kept even if its branch is deleted, because a copy of a database can still have it. `--fresh`
forgets that too. Use it after a wrong number that nobody used.

With `harness radar` switched off the turns say nothing, and the commands still work.

## What it costs

Git is asked five times for any number of branches, and once more if a migration follows a number that nobody has. In an
invented repository with 164 branches, 82 worktrees and 588 published migrations the first look took 1.6 seconds and the
next ones 0.35. A turn takes about 40 ms longer than without migrations. If its text is not there after half a second, the
turn goes on without it.
