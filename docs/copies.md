# A copy of unfinished work

`harness copies` keeps all unfinished work of a machine as text that anyone can open: every branch, stash and open file that
the server does not have. It is there for the day on which a disk or a whole server is lost.

```sh
harness copies write              # all projects that T3 knows here. Ends with 1 if somebody has to look at something
harness copies write PROJECT      # only this one, by a folder of it or the end of its name
harness copies write --ask PROJECT  # ask its server first what it has by now. `--ask all` asks for each
harness copies status             # how old the copy is, and what somebody has to look at
harness copies back PROJECT NAME --to FOLDER  # bring one piece back into a clone, in a new folder on a new branch
```

**It runs every night by itself,** right after [the daily text](history.md) is written, on every Linux machine with the harness. There is
nothing to switch on: each installation sets the timer. The time is that of `nightly` in [the settings of the daily text](history.md),
and five minutes later. If the machine was off, the run comes when it is on again. It gives way to
[heavy work](room.md) that has the machine for itself, and tries again after 20 minutes, three times. On a Mac start it yourself, or
have launchd do it.

**If it doesn't come any more,** `harness doctor` says so and what to do, like for every other nightly run. A run fails only if it could copy
nothing at all, for example because the disk is full. What it could not read of one project is in `LIST.txt`, and `harness doctor` counts it.

**The copy lies on the same machine.** Fetching it from another one and tidying up come later.

## What you read

The second line of `LIST.txt` says whether somebody has to do something: `Everything is in it.` or `3 things need a look`. What is
not in the copy is in two groups, and they are never counted together:

| Group | What is in it |
| --- | --- |
| **Somebody should look at this** | a repository or folder that could not be read or is gone, what Git has lost, a file over the limit, a text that cannot be read, a file listed as `not compared` that would otherwise go in, a password that was cut out, a secret in a name, a new text file or changed rows of data that are in no commit yet and are therefore held back, a server that has moved on without a fetch here |
| **Never goes in by rule** | pictures, PDFs, office files, archives, recordings, fonts, databases, other binary files, files named like a secret, and of a submodule all but its commit |

Of the first group the list names every reason. The second is one line with a number. Then come:

1. The work, the newest first, with a line for each piece, the name of its text, and below it what that piece lacks. Branches that
   nobody has to look at and that have no folder stand together, by day or week. What many branches share is said once.
2. Old states that a project keeps, and what is no longer on the machine but still in the copy. Neither counts as the work of
   today. If some of it needs a look, a sentence of its own says so at the top.
3. What the list can't see, and what counted as the server.

Files that may hold a password are in the copy and count beside all that.

`MISSING.txt` gives the reasons and the pieces affected. In each repository those that somebody has to look at
stand first. For a long list of files Git could not compare, it gives a count, examples and the path to the
piece's `.files` table. A private submodule is reported without its name.

If Git cannot read a folder, it can leave out files without knowing their names. The copy keeps the files Git could
list and reports the incomplete scan in both lists, in the piece and when bringing it back. Keep the originals.
Run `git status -uall` in the affected checkout to see the warning, check access and run `harness copies write` again.
Only a new scan can detect a warning that an older version missed.

Each piece of work has a text in `pieces/`: what it is about, the thread that works on it, its commits, its files, and the
lines that changed. It says at the top whether it is complete.

| Folder | What is in it |
| --- | --- |
| `pieces/` | a text (`.txt`) for each piece, and a table (`.files`) that says which file goes where |
| `lines/` | the same for commits that five or more branches share and that the server lacks. They are written down once |
| `old/` | old states that a project keeps under a name, one text and one table for each week. One that is no longer there stays, and says so |
| `files/` | each version of a file once and whole. Its name is Git's number of the content |
| `lists/` | the list of each day |

## Bringing a piece back

It needs the copy and a clone of the project from its server, and asks nobody. The text of a piece has the command near its top.

```sh
harness copies back shop t3/fix --to ~/shop-fix --repo ~/shop
harness copies back shop 1f0c22aa91d3 --to ~/shop-stash --repo ~/shop --from /mnt/copy
```

`--repo` is the clone. Without it the project's own folder counts, as on the machine that wrote the copy. `--from` is the
folder of the copy if it isn't that of this machine. The name is the one in the list: a branch, the twelve signs of a stash, the
folder of work without a branch, or an old state. An old state can also be named by the number of its commit, because one name
can have had many of them. If several have the name, the command lists them and what to write instead.

What you get is a new folder on a new branch of that clone:

- **The commits come back as one commit** on the server's commit on which the work stood. Its message has what the earlier ones
  said. If many branches shared commits that the server lacked, those are one more commit below it.
- **What was in no commit lies there as open files**, byte for byte, also what was deleted. A version that was staged and then
  changed again is staged again. Other files that were staged come back as open files.
- The branch has the old name. Work without one gets `back/…`, and `--branch` takes another name.

**It is exactly what was copied, or it is named.** The number that Git had for all files together must come out again before
anything is written. Where Git had lost a part, a name was left out, or a table has lost its end, it can't, and the command says
so. Each file must have its own number, also one that a password was cut out of. What the copy lacks stands on the screen, in the message of the commit, and
in `harness-copies-back.txt` in the folder that Git keeps for the new worktree:

| It says | What lies there |
| --- | --- |
| `OLDER VERSION FROM THE SERVER` | the server's version, because the copy lacks the one that belongs there. It can also be from the common line or from the piece's last commit |
| `NOT THERE` | nothing. The copy lacks the file, and nothing older is known |
| `A PASSWORD OR KEY IS CUT OUT` | the file with a note in place of the password |
| `ONLY THE NUMBER OF THE COMMIT` | a repository inside this one. Its own work is a piece of its own |
| `ITS NAME WAS LEFT OUT` | the server's version if it has the file. The copy says that there was a file with a password or key in its name, and not which |
| `NOT AS IT WAS` | see the reason. For example, two names that this disk takes for one |

At the end every file is read once more in the new folder and compared with its number in the copy, so this also finds what went
wrong on the way.

**Nothing that is set up in the clone is started**: no hook, no filter, no Git LFS. If a file of a commit has such a filter, it lies
there as the commit has it, for Git LFS as the short text that names the large file, and the command says for how many that is so.
Check the filter and keep the originals before asking Git to rewrite a file. Line ends are those of the commit, whatever
`core.autocrlf` says. Only what `.gitattributes` or the clone's own attributes want is done, and that is said too.

It ends with 0 if everything is back, and with 1 if something is named or the command refused.

**Nothing that exists is changed**: no branch, no folder, no open file, no setting. The new folder must not be there yet, and it
may not lie in a repository or in the copy, also not by way of a link. If something is wrong with the copy or the clone, nothing
is written. If it is stopped later, the folder and the branch go away again. Contents that nothing points to can then stay in the
clone until Git clears them away.

Of the copy only the tables (`.files`) and `files/` are needed. Without the text of a piece the message lacks what its commits
said. To be rid of what came back: `git worktree remove FOLDER`, then `git branch -D BRANCH`.

A table that has lost its end gives back what is left of it, and the command says that it is not everything. One that cannot be read
at all keeps no other piece back: the command names it.

## What counts as unfinished

A commit is finished only if it is in a lasting line of the server: its `main` or `master`, the lines in
[`[migrations]`](migrations.md#settings), and those that the project names below. A local `main` never counts. Neither does a
remote that is a folder, this machine, or one of our own (`[machines.*]` and `[helpers.*]` in `host.toml`). If no server is known,
everything is copied.

What counts is what this machine knows of the server, and that is as old as its last `git fetch`. Work that has landed since then
is copied as unfinished. So the list says at its end for each repository what counted and since when, and at its top for how many
the last news is older than two days. A fetch that brings nothing new leaves no trace, so the last day on which one moved the line
stands there. Two things make it newer:

- `--ask PROJECT` asks the servers of that project where their lasting lines stand (`git ls-remote`). It fetches nothing and
  never waits for a password. All servers together have 40 seconds. One that does not answer is named, and what was known still
  counts. **Without `--ask` nobody is asked.** Ask only servers that this machine may ask.
- `--at-server COMMIT` says of a commit that it is at the server, for a machine that knows none. It takes the place of those that
  were named before in the same repository, and `--at-server none` takes them back.

Later runs remember both. An answer counts until a later answer or a later fetch, also if it was that the server has no such line.
What somebody said counts until there is later news of the server itself.

**If the server has moved a line on to a commit that is not here, that line is unknown.** The server may have dropped what it had
before, and unknown never counts as finished. So what the line had at the last fetch is copied too, once for all branches. That
can be a whole project. The list says so among what needs a look, and a `git fetch` there makes it small again.

Every branch is copied, also one that has landed here or is inside another one. So is every stash, and work in the middle of a
merge or rebase. A file that was staged and changed again is there in both versions.

If a linked checkout now lives elsewhere, the name Git registered can be a single link to its current folder.
The copy checks the checkout's `.git` file, the return path in the registration and the shared Git store. It reads
from the verified folder under the same rules as before. A link earlier in either path, a different checkout or
a registration that changes during the scan makes the copy incomplete. Keep the original and check the registration.

**Somebody can go on working meanwhile.** Git names the open files of a checkout and the commit that they stand on in one answer, and those files are
read from the disk, also if they were staged or committed since. Only if they are put aside, put back as they were, or the checkout goes to another
branch before that, the copy lacks them and says so. A file that Git calls deleted is deleted in the copy too, also if it lies on the disk: it was
only taken out of Git, or somebody has brought it back since.

Of a branch the copy has its last state and not those in between. So a folder without a branch and an old state are pieces of their
own as soon as they stand on another commit than the last one of a piece, also if a branch went on from there.

**A submodule that is checked out and allowed by name** is a repository of its own in the copy, with its branches, stashes and open files. In the piece
around it stands only the commit that it is on, and the one that was staged if that is another one. `--ask` for a project asks the
servers of its submodules too. A repository inside another one that is no submodule is named and not copied.

When the name excludes a submodule, the harness skips that repository. It cannot tell what work is inside.
Even if the parent has no edits, its piece and both lists warn of the omission. The warning also reaches recovery
through the table header. The copy leaves out the private gitlink's name and commit number. Keep the original.
Ordinary `copies write` and `copies status` calls exit with 1 for this warning.

An empty or absent submodule folder can be normal. If the harness cannot open the folder or verify the checkout inside,
the enclosing piece says that the scan is incomplete. A commit number cannot tell you what was open there. Check the
submodule and keep the originals until a new copy includes its work.

A file that somebody told Git not to look at (`git update-index --skip-worktree` or `--assume-unchanged`) counts as open when it
differs, although `git status` says nothing about it. The mark stays as it is.

`not compared` means Git could not establish what changed. A required filter can be missing for an ordinary file
or for one of the marked files. Git can even report a change by size without trying the filter. The harness checks
those edits too. If a comparison fails, it sets aside the affected regular files in a private index and asks about
the others again. A symbolic link can still be compared by its target.

The copy keeps the readable working text and any separately staged version that the rules below allow. It checks
the commit before treating a file as previously committed. Merely telling Git about a new file with `git add -N`
does not qualify. If the folder cannot be read, a name like `link.png` alone cannot tell whether it is a picture
or a link.

One failure can leave many files uncertain. The piece shows differences in the saved text and groups repeated
warnings. Its `.files` table keeps every affected path and each saved version, even when the bytes match.
`harness copies back` brings back the saved text, names the files
Git could not compare and exits with 1. Matching the bytes in the copy cannot establish what a filter would have done.

Files that always stay out by name or kind, such as `.env` and PDFs, still count under **Never goes in by rule**.
For the others, check that the account running the copy can reach the file and use any required filter, then run
`harness copies write` again. Until Git can compare them, they count among the things that need a look.

What Git ignores isn't looked at. Repositories that no project in T3 knows are named if they lie beside one that is known, and
not copied.

## What goes in, and what never does

| Where it is | What goes in |
| --- | --- |
| In a commit of a branch or worktree | all text in UTF-8, whatever its ending, also tables such as `csv` |
| New, and in no commit yet, in a stash, or in an old state | programs, scripts, settings, `md` and `sql`. Reports, exports and clients' files lie there too, so `html`, `json`, `txt`, `csv` and all others stay out |
| In the same places, but the commit below has the file already | all text, such as a changed `package.json` or `uv.lock`. Not `csv`, `tsv`, `jsonl`, `ndjson` and `log`: somebody may have put real rows in for a test |
| Anywhere | never pictures, `pdf`, office files, archives, recordings, fonts and dumps |

What stays out is named. The full lists of endings are in `copies_allowed.py`. An `sql` file goes in only if every statement in it
defines something and brings no rows along. What is in doubt stays out: the body of a function, texts that do not end where
they should, and a view, a rule or a trigger with any value of its own but 0 and 1.

Whoever else takes unfinished work along asks the same rule, and reads an open file only with `open_file.py`.

Every version of a file goes through the same questions, whether it is open, staged, committed or what stood there before: first its
name, then its size, and only then what is in it. The lines that changed are worked out from what came through there. So a deleted
`.env` shows nothing of what it held, and a file over the limit is not even read. A text shows at most 16 MB of such lines, or
`piece_mb` if that is less, and says so where it stops. The files themselves are in the copy whole.

- **Files whose name says that they hold a secret** stay out, whatever is in them and also from a commit: every `.env*`, keys,
  sign-ins, `.ssh/`, `passwords.txt` or `api_credentials.json`, cookies and recordings of a browser, the history of a shell. So do
  templates of them, because somebody may have filled one in. The list is in `secret_files.py`. A `tokens.json` stays out only if a
  value in it can be a key, because many hold the colours of a design.
- **A name, title or message that holds a password or key** is written without it everywhere, also in the names of the copy's own
  files. A file with one in its path stays out and is named.
- **A password or key inside a file is cut out**, and a note stands in its place. The rest of the file is there, and the piece
  says that it is not complete. What counts is what is certain in code too: tokens, whole private keys, and the password in an
  address or a command.
- **A short password beside its name is not cut out**, as in `password = "Winter-26"`, or without quotes in a file of settings.
  Nearly all of them are inventions of a test. The list counts such files as `may hold a password`, and `MISSING.txt` names each.
- Of a link only goes in where it leads to. Nobody follows it.

**When a rule here changes, the next run first makes the whole copy anew**, in `.new` inside it, out of what `state.json` names:
names, words, kinds and contents, also of work that is gone from the machine. Only when that is whole does it take the place of
the one before, so a run that is cut off leaves one whole copy. What may no longer be there stays behind, and the lists say so.
Versions that stay the same are linked and not written again. The folder belongs to the harness: a file that somebody else has put
into `pieces/`, `lines/`, `old/`, `files/` or `lists/` goes away then.

**The copy can hold clients' names and other private text from the code.** Only the owner's account can read its folder, and it
must never lie in a repository, also in one without a checkout: the command refuses that.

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
A link on the way to it counts as the folder that it leads to. One inside the copy is refused, however deep it lies, and the
message names it. With less than 20 GB free on its disk nothing more is copied, and the list says so.

A run that was cut off, also the very first one, goes on with the next call. A second one at the same moment hears that another
is at work. What goes wrong while one repository is read keeps no other one out: the list says what it was. Only when the
whole copy is made anew after a new rule, a part of it that cannot be read ends the run. Then the copy before stays as it is.

A table says how many files it has. One that has lost its end, for example because the power went out, keeps what is left of it, and
both lists name it. Of old states they also say which ones are lost.

## What it costs

Reading changes nothing in a repository. Each checkout takes a bounded number of Git calls, independent of the file
count. One check of staged deletions keeps Git from opening excluded submodules as untracked folders.
The harness checks filter attributes in a batch and retries a comparison at most once. It can also ask once
for the committed tree. Each checked-out submodule has its own scan. Branch comparisons run in batches of 200 and
text comparisons in batches of up to 2,000 files or 16 MB.

Measured on 27 December 2026 on a busy machine with 29 repositories, 1,048 pieces of unfinished work and a copy of 3 GB: the first run
took 43 minutes with 36 minutes of processor time, and the next one, with everything read once, 4 minutes with 2. Both stayed under
400 MB of memory. The timer lets a run take six hours and 4 GB, at the lowest CPU priority.
