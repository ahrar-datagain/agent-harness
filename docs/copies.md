# A copy of unfinished work

`harness copies` keeps all unfinished work of a machine as text that anyone can open: every branch, stash and open file that
the server does not have. It is there for the day on which a disk or a whole server is lost.

```sh
harness copies write              # all projects that T3 knows here. Ends with 1 if something is not in the copy
harness copies write PROJECT      # only this one, by a folder of it or the end of its name
harness copies write --ask PROJECT  # ask its server first what it has by now. `--ask all` asks for each
harness copies status             # how old the copy is, and how much is missing
```

**This is the first step.** The copy lies on the same machine, somebody has to start it, and no command brings a piece back
yet. Fetching it from another machine every night, bringing back and tidying up come later.

## What you read

`LIST.txt` begins with one line: `Everything is in it.` or `3 things are not in it, see below.` Then come:

1. A line for each repository that lacks something, with the reasons counted: `214 pictures, 3 files over the limit`.
2. The work, the newest first, with a line for each piece and below it what that piece lacks. Branches that lack nothing of
   their own and have no folder stand together, by day or week. What many branches share is said once.
3. What is no longer on the machine but still in the copy, and what the list can't see.

What is no longer on the machine doesn't count in that first line, because nothing can complete it any more. If some of it lacks
something, a sentence of its own says so at the top. Files that may hold a password are in the copy and count beside it, too.

`MISSING.txt` beside it has the name of every single file that is not in the copy or not as it is, with the reason and the
pieces that lack it.

Each piece of work has a text in `pieces/`: what it is about, the thread that works on it, its commits, its files, and the
lines that changed. It says at the top whether it is complete.

| Folder | What is in it |
| --- | --- |
| `pieces/` | a text (`.txt`) for each piece, and a table (`.files`) that says which file goes where |
| `lines/` | the same for commits that five or more branches share and that the server lacks. They are written down once |
| `old/` | old states that a project keeps under a name, one text and one table for each week |
| `files/` | each version of a file once and whole. Its name is Git's number of the content |
| `lists/` | the list of each day |

## What counts as unfinished

A commit is finished only if it is in a lasting line of the server: its `main` or `master`, the lines in
[`[migrations]`](migrations.md#settings), and those that the project names below. A local `main` never counts. Neither does a
remote that is a folder or one of our own machines. If no server is known, everything is copied.

What counts is what this machine knows of the server, and that is as old as its last `git fetch`. Work that has landed since then
is copied as unfinished. So the list says at its end for each repository what counted and since when, and at its top for how many
the last news is older than two days. A fetch that brings nothing new leaves no trace, so the last day on which one moved the line
stands there. Two things make it newer:

- `--ask PROJECT` asks the servers of that project where their lasting lines stand (`git ls-remote`). It fetches nothing and
  never waits for a password. A commit that is not here can't count, so then the last fetch does. All servers together have 40
  seconds. One that does not answer is named, and what was known still counts. **Without `--ask` nobody is asked.** Ask only
  servers that this machine may ask.
- `--at-server COMMIT` says of a commit that it is at the server, for a machine that knows none.

Later runs remember both. An answer counts until a later answer or a later fetch, also if it was that the server has no such line.
A commit that somebody names takes the place of those named before in the same repository.

Every branch is copied, also one that has landed here or is inside another one. So is every stash, every folder without a
branch, and work in the middle of a merge or rebase. A file that was staged and changed again is there in both versions.

What Git ignores isn't looked at. Repositories that no project in T3 knows are named if they lie beside one that is known, and
not copied.

## What goes in, and what never does

| Where it is | What goes in |
| --- | --- |
| In a commit of a branch or worktree | all text in UTF-8, whatever its ending, also tables such as `csv` |
| In no commit yet, in a stash, or in an old state | programs, scripts, settings, `md` and `sql`. Reports, exports and clients' files lie there too, so `html`, `json`, `txt`, `csv` and all others stay out |
| Anywhere | never pictures, `pdf`, office files, archives, recordings, fonts and dumps |

What stays out is named. The full lists of endings are in `copies_allowed.py`. An `sql` file goes in only if every statement in it
defines something and brings no rows along.

- **Files whose name says that they hold a secret** stay out, whatever is in them and also from a commit: every `.env*`, keys,
  sign-ins, `.ssh/`, `passwords.txt`, cookies and recordings of a browser, the history of a shell. The list is in `secret_files.py`.
- **A password or key inside a file is cut out**, and a note stands in its place. The rest of the file is there, and the piece
  says that it is not complete. What counts is what is certain in code too: tokens, whole private keys, and the password in an
  address or a command.
- **A short password beside its name is not cut out**, as in `password = "Winter-26"`, or without quotes in a file of settings.
  Nearly all of them are inventions of a test. The list counts such files as `may hold a password`, and `MISSING.txt` names each.
- Lines that changed are shown only if both the old and the new file have nothing to cut out.
- Of a link only goes in where it leads to. Nobody follows it.

When a rule here changes, the next run first looks at everything in the copy again: names, kinds and contents, also of work that
is gone from the machine. What may no longer be there goes away, and the lists say so.

**The copy can hold clients' names and other private text from the code.** Only the owner's account can read its folder, and it
must never lie in a repository: the command refuses that.

## Settings

In the `.harness.toml` of the project's main folder. What a branch or a worktree says there doesn't count.

```toml
[copies]
lines = ["origin/release"]        # more lines of the server that last
old = ["refs/keep"]               # names that keep old states. Without this they are only counted
file_mb = 2                       # a larger file is named with its size and left out
piece_mb = 100                    # so much of one piece. What is in no commit goes first
paths = ["contracts/**/*.json"]   # more files that the project wants in
```

**`paths` has no effect yet.** Such an entry counts only after the project's lead has confirmed it, and that comes in a later
step. Until then the list names it as not confirmed.

The copy lies in the state folder of the harness, in `copies-1/`. `--to FOLDER` takes another one, which has to be new or empty.
With less than 20 GB free on its disk nothing more is copied, and the list says so.

## What it costs

Reading changes nothing in a repository. For each one Git is asked a fixed number of times, however many branches and files there
are, and once more for each checkout. Only new versions of files are read: about 10 MB in a second.
