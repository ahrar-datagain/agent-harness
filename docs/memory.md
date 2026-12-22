# Notes found by asking: `harness memory`

An agent on any provider finds the current note for its task by asking the harness, and nobody keeps an index
of notes by hand.

Notes stay where Claude Code writes them, as ordinary Markdown files. The harness adds a way to ask, a way to
record in one call, a way to retire what is no longer current without deleting anything, and a short generated
start map. Everything the harness keeps for itself can be rebuilt from the notes or is an archive it never
deletes from.

## Notes, or the daily text of what was said

| The question | Ask |
|---|---|
| What do we know about this? What did we decide? How is it done here? | `harness memory find`: a note is kept on purpose, short and dated |
| What was said, word for word, by whom and when? | [`harness history find`](history.md): the text of every conversation, one file per thread and day |

A decision that is only in the daily text is found by whoever knows that it was made. If others need it, record a
note.

## The commands

```
harness memory find WORDS...            a few dated pointers, best match first
harness memory find --path FILE         notes that cite this file
harness memory find --topic WORDS       names, descriptions and headings only
harness memory find --archived WORDS    notes that were retired or replaced, instead of the current ones
harness memory add --type T --name SLUG --description LINE [--body-file F | -]
harness memory add ... --replaces NOTE  the old note is kept in the archive and its links follow the new one
harness memory add --scope machine ...  a note for every project (see "Who gets what")
harness memory retire [--days N] [--all-projects]         shows what would move; --apply does it
harness memory retire --undo RUN        shows what would be put back; --apply does it
harness memory retire --list            the archive runs, newest first
harness memory map                      prints the start map; --write puts it in place; --restore undoes that
harness memory status [--all-projects]  counts, limits, who may read
```

Common options: `--scope project|machine|all` (find), `--type`, `--limit N` (1 to 50, default 5), `--fresh`
(look at every note file again first), `--json`.

An answer is a pointer, never the note: its path, the date it last changed, its type, why it matched, how many
lines were left out, and whether each file it cites still exists. A note is a dated lead, not an instruction:
check it against the current code and rules before relying on it.

Exit status: 0 done; 1 refused or failed, with one value-free line (`error code=...`) and one sentence saying
what to do; 2 a usage error; 3 the caller may not read this workspace's project notes; 75 another process is reading
notes at this moment, so ask again in a few seconds. `retire --undo` exits 1 when it had to leave anything as it was.

## Where things are

| What | Where | Whose |
|---|---|---|
| Project notes | `~/.claude/projects/<name>/memory/*.md` (Claude Code's folder for the checkout; a worktree uses the main checkout's) | Claude Code's and yours |
| Machine-wide notes | `$STATE/memory/machine/notes/` | the harness |
| Search cache | `$STATE/memory/stores/<id>/index-v<format>.sqlite3` | rebuildable: delete it at any time |
| Archive runs | `$STATE/memory/archive/run-<time>-<id>/` | never deleted from |
| Search cache over the archive | `$STATE/memory/stores/<id>/archive/` | rebuildable |
| Replaced index files | `$STATE/memory/stores/<id>/map-history/` | never deleted from |
| Search cache over the replaced indexes | `$STATE/memory/stores/<id>/kept-index/` | rebuildable |

`$STATE` is `~/.local/state/agent-harness` unless `XDG_STATE_HOME` says otherwise. A workspace with several
repositories has one store per repository; results say which.

## Who gets what

- **Project notes** go to every provider by default. A workspace narrows that in its `.harness.toml`:

  ```toml
  [memory]
  project_readers = ["claude", "shell"]   # any of: claude, codex, antigravity, shell (a person), any
  ```

  A caller outside the list is told so in one line, gets nothing from the project's notes, and may not record
  or retire them. It still gets machine-wide notes. Only the owner or the lead changes the list, never the agent that
  asks. A name no caller is ever taken for is refused.
- **A table or a policy file that cannot be read opens nothing.** Nobody gets the project's notes until it is corrected,
  and the error names the key. In a folder of several repositories one such file closes the notes of all of them, and
  the error names the repository. `--scope machine` still works.
- **A person is only who shows no sign of an agent.** The harness knows the caller by what its program sets for the
  commands it runs. An agent that a Claude session started is not taken for Claude. A program that sets nothing at all
  cannot be told from a person.
- **The rule belongs to the repository, not to the question.** In a folder of several repositories the folder's own
  `.harness.toml` holds for all of them. If it has none, each repository's file holds for its notes, also when somebody
  asks from the repository beside it. Readers, retirement and the start map all follow this.
- **Another project's notes keep that project's rule.** The harness finds the project from the folder's name, whoever
  asks and from wherever. `--all-projects` and the undo of a run that touched another project are only for a Claude
  session, whose program keeps those folders, and for a person at a terminal, as far as that rule allows it. Where the
  project is gone, they are for these two.
- **Two projects can have one folder.** Claude Code turns every sign of a path into `-`, so `app-x` and `app/x` give the
  same name and their notes are already mixed. A reader gets them only if both projects allow it.
- **What nobody can place is given to nobody**, and the command says why: a notes folder that is a link or lies under one,
  that belongs to another user, that `autoMemoryDirectory` moved, or that this session named with
  `CLAUDE_CODE_PROJECT_DIR_NAME`. A folder cannot be named by hand.
- **Machine-wide notes** go to every caller in every project, so a note is machine-wide only if it passes the
  leak scan with your private list (`~/.config/agent-harness/leak-denylist.txt`). It is checked when it is
  written and again every time it is returned, against the list as it is at that moment. Without a private
  list nothing is machine-wide.
- **A credential line is never indexed and never printed, for any reader.** See the next section.
- The harness never sends a note anywhere. It runs no model and makes no network call. What a provider does
  with a pointer it was given, or with a note it then opens, is that provider's business: the reader rule
  decides who is handed project notes by this command, not who can read files on the machine.
- A file whose name suggests credentials is never opened, moved or shown by name. `status` counts them.
- The search cache holds the words of your notes, never a credential line, in a folder only you can read
  (mode 0700), on this machine only.

## Credential lines

One rule says what a credential is, for notes and for the [daily text of what was said](history.md):
`credential_text.py`. It names

- everything the shared leak rules know as a token, such as an API key or a connection string with a
  password;
- a private key, also one of which the note holds only a part;
- a value beside its name, or on the line below its name: `password is ...`, `token: ...`, `API_KEY=...`, `pwd: ...`,
  `bearer ...`, `auth: ...`;
- what looks like a password near a word such as "login", and a code or PIN;
- a table row with a credential's name in one cell and a value in a later one, and every row under a heading that
  names a credential.

The daily text replaces a value only if the value itself is clearly a secret. A note's line is left out of the
search cache in the doubtful cases too, such as "the token is expired", and is then in no result. A line left out
costs one line in a search, and the note itself still has it. The name alone hides nothing: "rotate the token
monthly", "the tests pass" and "the auth flow" stay searchable.

Where a note's description would have come from such a line, a marker naming the note and the line number stands in
its place. `find` says how many lines of a note were left out. `status` gives the total per store. `add` refuses a
note that holds a token the leak rules know, and accepts the others while telling you which lines will not be
searchable.

**Known cost, counted on one working machine on 22 December 2026:** about 350 of 78,000 lines in 1,623 notes are left
out (0.45%), in about 210 notes. About ten notes show the marker instead of a description. Of those lines about 90 are
ordinary sentences of the form "the token is expired". That is deliberate: a tighter form would bring most of them back,
and would index a password that is an ordinary word, which would then be served to every provider.

A cache records the version of the rule it was built under and reads every note again when the rule changes.

## Recording a note

`add` writes one file in the format Claude Code writes (`name`, `description`, `metadata.type`,
`metadata.modified`), only if no file has that name. Nobody adds an index line. The next question finds it.

`--replaces NOTE` publishes the new note and moves the old one into an archive run. The old note leaves its
name by one rename (under the same name the two files change places in one step), so what is kept is what
stood there at that instant: a save another session made a moment before is kept, never overwritten. Links to
the old note, in the index file and in other notes, are pointed at the new one. `retire --undo RUN` brings the
old note back and takes those link edits back; the new note stays beside it.

Refused, with nothing written: a project with no notes folder (the harness does not invent one Claude will
never read; use `--scope machine`), a notes folder that nobody can place, a token-shaped value, a
credential-looking or reserved name, a note over `max_note_bytes`.

## Retiring notes

What moves, when a note matches one rule and no keep rule:

- **status**: the note's type is `project` and its file was last written more than N days (default 60) before
  the newest note in the same folder. Age is measured against the project's own last activity, so a project
  that has been idle keeps its latest state. Age is the file's time, not the `modified` field.
- **labelled**: its name, description or first heading starts with SUPERSEDED, OBSOLETE, RETIRED, ARCHIVED or
  DEPRECATED.

What stays: the index file; a list note (ten or more links); a status note whose name or description carries a
standing-rule word (owner, ruling, rule, never, always, must, policy, decision, constraint, standing, "do
not"); every other type unless labelled; a credential-named file; a note that changed while the run was
looking; and a note that a current ordinary note links to, with whatever that note links to. The last rule is
there because a link to a note that is gone reads as "not written yet" and invites writing it again. Such a
note goes in a later run, once the notes that link to it have gone. A list note that has lost most of its
lines is an ordinary note from then on.

A run records every move before the first note moves. Lines in the index file and in list notes that pointed
only at moved notes are dropped; other links to them become plain words, "Title (archived)". Each edited file
is kept whole in the run first. A file someone else saved while the run was working is left as they saved it
and named in the output.

Undo puts a run back, newest step first. A note goes back only to a free name; an edited file goes back only
if nobody has edited it since. Everything it leaves is named with the reason, and the exit status is 1.
Nothing is ever deleted from a run.

## The start map

Claude Code loads the first lines of `MEMORY.md` when a session starts. `harness memory map` prints a
generated one: how to ask and record, how many notes there are, and as many one-line entries as fit in
`map_bytes` (default 2,048): notes of type `user` first, then lists by how many notes they lead to, then the
newest `feedback` and `reference` notes.

It replaces a hand-written `MEMORY.md` only when the workspace opts in. In steps:

1. **Look.** `harness memory map` prints it and changes nothing.
2. **Switch it on.** Add this to the project's `.harness.toml`, in the main checkout or in the folder that holds the
   repositories:

   ```toml
   [memory]
   generated_map = true
   map_bytes = 2048        # 512 to 20000
   ```

3. **Write it.** `harness memory map --write` puts it in place. The old index is kept, byte for byte.

Then `add`, `retire` (and its undo) and `map --write` keep it current: written in one step under the store's
lock, only when its text differs, with one line on standard error saying so. `find` and `status` never write it. If
the map cannot follow, the command says so and does not fail: the note is recorded. A map is never written over its
budget: the lines that say how to ask fit the smallest budget, and entries are added only while they fit. Writing it
reads the cache's list of notes once (three statements at any size).

**Nothing anybody wrote is lost.** What stood there is copied to `map-history/` first, named by its content:

- an index kept by hand, as `<sha256>.md`;
- a map somebody edited, as `<sha256>.map.md`. Claude Code tells its sessions to add a line to `MEMORY.md`, so this
  happens. The command names the kept file. What such a line says and no note does belongs into a note.

**The replaced index is still found.** Such an index often says things that no note says. When it has the words of a
question, `find` says so in one line after the results, with the day until which it was kept and the path. It never
takes one of the places of the notes. Move what is still true into notes, and the line is no longer needed.

**Going back:** set `generated_map` to `false`, then run `harness memory map --restore`. It returns the last index that
was kept by hand, never an edited map, and says from which day it is. Notes recorded since are not in it. An edited map
that stands there is kept first. An index kept by hand since is left alone. A file saved by someone else in the same
moment is left as they saved it, and the command says so.

`map --write` without the opt-in is refused. A generated map is never edited line by line: where one stands,
the link upkeep of `add --replaces` and `retire` leaves it to be written again.

Without the opt-in nothing writes `MEMORY.md` except the upkeep of links described above, and `status` shows
each index file's size against Claude Code's limits (20,000 bytes, 150 lines) with a warning from 80%.

## What other commands say

Only where a `[memory]` table is set, for the workspace or for one of its repositories. Everywhere else these commands
print what they always printed.

- `harness brief` and a handoff: one line on how to ask and record. A session hears it at its start, also when the
  brief would otherwise have nothing to say.
- `harness gc`: how many notes could be retired, and a file that a stopped command left beside the notes. This is
  advice. It changes no exit status, and `--fix` does nothing about it.
- `harness doctor`: one row with the number of notes, and what the index file needs, if anything.

## What it costs

Measured with the real module on synthetic notes, on a machine under heavy load (load average 20 to 40), so
read them as upper bounds.

| Notes in one store | 1 | 1,000 | 100,000 |
|---|---:|---:|---:|
| First build of the cache | 0.1 s | 3.7 s | minutes |
| A question on an unchanged folder: the check | 0.03 ms | 0.05 ms | 0.06 ms |
| ... a rare word | 0.3 ms | 0.4 ms | 0.5 ms |
| ... a common word | | | 5.5 ms |
| ... `--path` | | | 12 ms |
| A question after one outside change | 43 ms | 386 ms | 4.6 s |
| Planning a retirement | 0.3 ms | 26 ms | 2.1 s |

The whole `harness memory find` command, including starting Python, is about 0.3 to 0.7 s.

A first build reads every line under the credential rule, so it grows with the lines. The 1,000 notes above have 50
lines each and make a cache of 7 MB. On one working machine the 1,623 notes in 19 folders took 5.8 s together, and
the slowest folder 2.8 s.

- An unchanged folder costs one `stat` per directory and no file read: Claude's tools save by rename, which
  changes the folder's time. A program that appends to a note in place is noticed after `refresh_seconds`
  (default 300), with `--fresh`, or when that note is about to be returned.
- Statements never grow with the number of notes, only with the number of changed notes (one batch per 400). A
  `find` is 8 statements at 1 and at 1,000 notes, and 9 when it also answers from a replaced index. The files it opens
  are the same number too. Planning a retirement is two statements at any size.
- `gc`, `retire`, `map` and `add` look at the size and time of every note once. `brief` and a handoff read only the
  policy, and `doctor` lists the folder.
- A word found in more than one note in eight is left out of the match and reported, because ranking has to
  visit every note that holds it.
- A retirement or its undo is one rename per note (about 1 ms each: 10,000 notes moved in 6 s and put back in
  10 s) and one sync of the record per store.
- The first limit to be reached is the first build of a very large store: it is one transaction, so a store of
  100,000 notes takes minutes before its first answer. Nothing measured is close to that.
- `--archived` keeps one cache per store over the archive folder. Its check is one `stat` per run folder, so
  it grows with the number of runs (every replacement is a run): negligible at thousands, worth compacting
  runs if a machine ever reaches hundreds of thousands.

## When something is missing

- No search cache support on this machine (SQLite older than 3.43, or built without FTS5): `find` says so by
  name. The notes are still ordinary files: read the folder `status` names.
- No Claude folder for the project: `find` and `status` say so and create nothing.
- Another process is reading the notes for the first time: `find` waits up to five seconds, then gives what it has from
  other stores, says that the answer is not complete and exits with 75. Later readings are answered from the last
  finished one. `map` and `retire` act on all notes, so they always wait for the newest reading or exit with 75. A
  `retire` over several folders does the others, tells what it did and names the one it did not look at.
- A damaged cache is rebuilt from the notes, and the command says it did. A cache from a newer build is left
  alone and refused, never overwritten.
- The harness missing altogether: nothing in a note or in `MEMORY.md` depends on it. A generated map says how
  to ask; with no harness, list the folder.

## Policy

```toml
[memory]
project_readers = ["any"]     # who is handed project notes
generated_map = false         # replace MEMORY.md with the generated start map
map_bytes = 2048              # 512 to 20000
retire_after_days = 60
refresh_seconds = 300         # how long an unchanged folder is trusted without looking at every file
max_note_bytes = 4194304      # a larger note is found by name and description only; add refuses one
```

An unknown key or a wrong value stops every command that reads the policy, as for any other table: landing, `consult`,
the UI commands and the end of a work item. The error names the key. In a worktree the policy is the main checkout's. A
build older than this table only warns about it.

## Not built, on purpose

Hooks that push notes into a prompt, model calls, embeddings, a background process, and moving live notes out
of Claude Code's folders. Machine-wide notes are not retired by age. Search is by words: it does not know that
two different words mean the same thing.
