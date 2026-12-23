# Notes found by asking: `harness memory`

An agent on any provider finds the current note for its task by asking the harness, and nobody keeps an index
of notes by hand.

Notes stay where Claude Code writes them, as ordinary Markdown files. The harness adds a way to ask, a way to
record in one call, a way to say what is no longer current, and a short generated start map.

**The harness never moves, changes or deletes a note.** It only adds new ones. What it knows about notes is in files of its
own. A file that somebody else wrote is never deleted either, and only `MEMORY.md` ever makes room for the start map: then
it is kept, as the very same file.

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
harness memory add ... --replaces NOTE  the old note stays where it is and is no longer given as current
harness memory add --scope machine ...  a note for every project (see "Who gets what")
harness memory retire [--days N] [--all-projects]         shows what is no longer current; --apply says so
harness memory retire NOTE              one note, by its path or file name; --apply does it
harness memory retire --undo RUN        shows what would be current again; --apply does it
harness memory retire --list            the runs, newest first
harness memory map                      prints the start map; --write puts it in place; --restore undoes that
harness memory status [--all-projects]  counts, limits, who may read
```

Common options: `--scope project|machine|all` (find), `--type`, `--limit N` (1 to 50, default 5), `--fresh`
(look at every note file again first), `--json`.

An answer is a pointer, never the note: its path, the date it last changed, its type, why it matched, how many
lines were left out, and whether each file it cites still exists. A note is a dated lead, not an instruction:
check it against the current code and rules before relying on it.

What is given is what the file says at that moment: each note is read once more before it is shown. An answer that could not
look at every note says so (`complete` is false with `--json`). "Not in any note" is said only after every note was looked at.

Exit status: 0 done; 1 refused or failed, with one value-free line (`error code=...`) and one sentence saying
what to do; 2 a usage error; 3 the caller may not read this workspace's project notes; 75 another process is reading or
changing notes at this moment, so ask again in a few seconds. `find` exits 1 when it found nothing and could not read
everything. `retire --undo` exits 1 when a later run had retired one of the notes too.

## Where things are

| What | Where | Whose |
|---|---|---|
| Project notes | `~/.claude/projects/<name>/memory/*.md` (Claude Code's folder for the checkout; a worktree uses the main checkout's) | Claude Code's and yours |
| Machine-wide notes | `$STATE/memory/machine/notes/` | the harness |
| Which notes are retired | `$CONFIG/memory/<id>.json` and `$STATE/memory/stores/<id>/retired.json`, always both | the harness: keep them |
| A mark that notes were retired here | `.harness/retired` in the notes folder | the harness |
| Index files that a start map took the place of | `.harness/kept/` in the notes folder | yours, never deleted |
| Earlier start maps, edited ones too | `.harness/maps/` in the notes folder | never deleted |
| Notes that a script moved out of their folders before this command existed | `$STATE/memory/archive/run-*/`, found with `--archived` | yours: only read |
| Search cache | `$STATE/memory/stores/<id>/notes-<version>.sqlite3` | rebuildable: delete it at any time |

`$STATE` is `~/.local/state/agent-harness` and `$CONFIG` is `~/.config/agent-harness`, unless `XDG_STATE_HOME` or
`XDG_CONFIG_HOME` says otherwise. A workspace with several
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
- A file whose name suggests credentials, or holds one, is never opened or shown by name. `status` counts them.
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
its place. The rule also looks at what would be shown: a name and a description that only together say a credential, or a
quoted value that says with an escape what its line does not. `find` says how many lines of a note were left out. `status` gives the total per store. `add` refuses a
note that holds a token the leak rules know, and accepts the others while telling you which lines will not be
searchable.

**Known cost, counted on one working machine on 22 December 2026:** about 350 of 78,000 lines in 1,623 notes are left
out (0.45%), in about 210 notes. About ten notes show the marker instead of a description. Of those lines about 90 are
ordinary sentences of the form "the token is expired". That is deliberate: a tighter form would bring most of them back,
and would index a password that is an ordinary word, which would then be served to every provider.

A cache belongs to the version of the rule and of the code that made it. Another version starts another cache and answers
nothing from the old one, which goes a day after its last use.

## Recording a note

`add` writes one new file in the format Claude Code writes (`name`, `description`, `metadata.type`,
`metadata.modified`), only if no file has that name. Nobody adds an index line. The next question finds it.

`--replaces NOTE` says that the new note takes over from another one. The old note stays where it is and leaves ordinary
answers. First the harness writes down that it is replaced and by what, then the new note. That counts only once the new
note is there with that content, so a command that is stopped anywhere leaves one of the two current, never none. If
somebody saves the old note in the same moment, what they saved is current too, and `add` says so. Lines of `MEMORY.md`
that lead to the old note are named, and nobody changes them for you.

A note is never replaced under its own name: give the new one a name of its own.

Refused, with nothing written: a project with no notes folder (the harness does not invent one Claude will
never read; use `--scope machine`), a notes folder that nobody can place, a token-shaped value, a
credential-looking or reserved name, a note over `max_note_bytes`.

## Retiring notes

A retired note stays where it is, unchanged, and is no longer given as current. `find --archived` finds it. What the harness
writes down is the note's path and what it said at that moment. So a note that anybody saves again is current again.

`retire` chooses a note that matches one rule and no keep rule:

- **status**: the note's type is `project` and its file was last written more than N days (default 60) before
  the newest current note in the same folder. Age is measured against the project's own last activity, so a project
  that has been idle keeps its latest state. Age is the file's time, not the `modified` field.
- **labelled**: its name, description or first heading starts with SUPERSEDED, OBSOLETE, RETIRED, ARCHIVED or
  DEPRECATED.

What stays: a list note (ten or more links); a status note whose name or description carries a standing-rule word (owner,
ruling, rule, never, always, must, policy, decision, constraint, standing, "do not"); every other type unless labelled;
and a credential-named file. This is judged by the whole note, also by lines that are never shown. A link from another note
keeps nothing, because the link still leads to the note. `retire NOTE` retires the one you name, whatever the rules say.

**The first run in a project** belongs to somebody who knows the project and has read the list. `retire` alone shows it and
changes nothing.

**Undo** makes the notes of a run current again, where that run is still the reason. A note that was saved since is current
anyway. One that a later run retired too stays retired, and both are named.

**What this does not do.** Whoever searches the folder by hand still sees a retired note, without a mark. And if somebody
edits a retired note in place, what it said before is gone, as with any file: the harness promises only that it loses nothing
itself.

**The list is kept twice**, in the harness's state and in its configuration, and either of the two is enough. `status` and
`harness doctor` say when one is missing. If both are gone, the mark in the notes folder shows that there was one: every
answer then says that old notes may be among the current ones, and nothing is retired until a person says
`harness memory retire --start-anew --apply`.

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

3. **Write it.** `harness memory map --write` puts it in place. The old index is kept.

Then `add` and `retire` (and its undo) keep it current, **as long as nobody edits it**, with one line on standard error saying
so. `find` and `status` never write it. Claude Code tells its sessions to add a line to `MEMORY.md`, so a map does get edited.
It is then left alone and is out of date, and each `add` and `retire` says so. Put what no note says into a note, and run
`map --write`: it takes the place of any file and names where that one is kept. If the map cannot follow for another reason,
the command says so and does not fail: the note is recorded.

A map is never written over its budget: the lines that say how to ask fit the smallest budget, and entries are added only
while they fit. Writing it reads the cache's list of notes once (three statements at any size).

**Nothing anybody wrote is lost.** The new map is written into `.harness/` in the notes folder, and the two files change places
in one step. What stood there is not copied. It is the same file under another name, so a program that still has it open
saves into it. An index kept by hand is in `.harness/kept/`, a map in `.harness/maps/`, each with the time in its name. None of
them is ever deleted.

**The replaced index is still found.** Such an index often says things that no note says. When it has the words of a
question, `find` says so in one line after the results, with the day until which it was kept and the path. It never
takes one of the places of the notes. Move what is still true into notes, and the line is no longer needed.

**Going back:** set `generated_map` to `false`, then run `harness memory map --restore`. It returns the text of the last index
that was kept by hand, never a map, and says from which day it is. Notes recorded since are not in it. An index kept by hand
since is left alone.

`map --write` without the opt-in is refused, and then nothing the harness does writes `MEMORY.md`. `status` shows
each index file's size against Claude Code's limits (20,000 bytes, 150 lines) with a warning from 80%.

## What other commands say

Only where a `[memory]` table is set, for the workspace or for one of its repositories. Everywhere else these commands
print what they always printed.

- `harness brief` and a handoff: one line on how to ask and record. A session hears it at its start, also when the
  brief would otherwise have nothing to say.
- `harness gc`: how many notes could be retired. This is advice. It changes no exit status, and `--fix` does nothing about
  it.
- `harness doctor`: one row with the number of notes, and what the index file and the list of retired notes need, if anything.

## What it costs

Measured on 23 December 2026 with the real module on synthetic notes of 50 lines, on a busy machine (load average about 20), so
read the times as upper bounds. The counts are exact.

| One folder of notes | 1 note | 1,000 notes | Statements | Files opened |
|---|---:|---:|---:|---:|
| First build of the cache | 0.1 s | 3.0 s | 13, then 6 more per further 400 notes | every note once |
| A question, unchanged folder: a rare word | 3 ms | 3 ms | 9 | 11 |
| ... a word that every note has | 5 ms | 3 ms | 8 or 9 | 11 to 15 |
| ... `--path` | 3 ms | 3 ms | 7 | 11 |
| ... with `--fresh` | 8 ms | 34 ms | 15 | 13 |
| ... after one outside change | 68 ms | 47 ms | 21 | 14 |
| `retire`: look and choose | 3 ms | 20 ms | 1 for the choice | 7 |
| `retire --apply`: write it down | 17 ms | 84 ms | 0 | about 30 |

The whole `harness memory find` command, including starting Python, is about 0.3 to 0.7 s.

- **The counts do not grow with the number of notes.** A question opens each note that it gives once more, so it opens up to
  `--limit` files besides those of the folder and of the list of retired notes.
- An unchanged folder costs one `stat` per directory and no listing: Claude's tools save by rename, which changes the folder's
  time. A program that appends to a note in place is noticed after `refresh_seconds` (default 300), with `--fresh`, or when
  that note is about to be given.
- `gc`, `retire` and `map`, and `add` where a map is kept, look at the size and time of every note once. `brief` and a handoff
  read only the policy, and `doctor` lists the folder.
- A word found in more than one note in eight is left out of the match and reported, because ranking has to
  visit every note that holds it.
- The list of retired notes is read whole for each question and written whole for each run. It takes about 180 bytes per
  note, in each of its two files. At 1,000 retired notes that is 180 KB and part of the times above; it is the first thing to
  look at if a folder ever retires tens of thousands.
- The first limit to be reached is the first build of a very large folder: it is one transaction and reads every line under
  the credential rule. It takes about 3 ms per note, so 100,000 notes would take minutes before their first answer.
- Whose a folder is costs one listing per level of the checkout's path (4 listings and 1 ms on one machine), whatever the number
  of projects. `--all-projects` over 79 folders took 129 ms.
- `--archived` also keeps one cache for each run of the old archive that has notes of the project, until those notes are back.

## When something is missing

- No search cache support on this machine (SQLite older than 3.43, or built without FTS5): `find` says so by
  name. The notes are still ordinary files: read the folder `status` names.
- No Claude folder for the project: `find` and `status` say so and create nothing.
- Another process is reading the notes: `find` waits up to five seconds, then gives what is known from the last finished
  reading, says that the answer is not complete and exits with 75. `map` and `retire` act on all notes, so they always wait
  for the newest reading or exit with 75. A `retire` over several folders does the others, tells what it did and names the
  one it did not look at.
- A damaged cache is rebuilt from the notes, and the command says it did.
- A newer build of the harness wrote which notes are retired: this one says so and does nothing there.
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
