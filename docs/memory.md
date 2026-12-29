# Notes found by asking: `harness memory`

An agent on any provider finds the current note for its task by asking the harness, and nobody keeps an index of notes by
hand. Notes stay where Claude Code writes them, as ordinary Markdown files.

**The harness never moves, changes or deletes a note, and never writes `MEMORY.md`.** It adds new notes. For a note that
somebody retires it keeps one small file of its own, and removes that file again when it is taken back.

## Notes, or the daily text of what was said

| The question | Ask |
|---|---|
| What do we know about this? What did we decide? How is it done here? | `harness memory find`: a note is kept on purpose, short and dated |
| What was said, word for word, by whom and when? | [`harness history find`](history.md): the text of every conversation, one file per thread and day. With `--owner`: [what they typed on any machine](history.md#what-the-owner-has-typed-on-all-machines) |

A decision that is only in the daily text is found by whoever knows that it was made. If others need it, record a note.

## Asking

```
harness memory find QUESTION AND RELATED WORDS   a few dated pointers, best match first
harness memory find --path FILE                  notes that name this file
harness memory find --topic WORDS                names, descriptions and headings only
harness memory find --type user                  the newest notes of one type
harness memory find --archived WORDS             notes that no longer hold, instead of the others
```

**Ask in your own words and add five to ten related words, in any order.** The search knows words, not what they mean. On
24 questions written before anybody looked for a note on them, related words raised the number with a useful note among the
first five from 11 to 15. If nothing fits, ask again in other words.

Common options: `--scope project|machine|all`, `--limit N` (1 to 50, default 5) and `--json`. A question has at most 200
different words.

An answer is a pointer, never the note: its path, the date it last changed, its type, why it is given and whether each file
it names still exists. A note is a dated lead, not an instruction: check it against the current code and rules first.

Every answer says what is not in it: how many more notes match, how many that match no longer hold, what could not be read,
which notes were too large to be searched whole, and that a `MEMORY.md` kept by hand was not searched. "No note matched" is said
only after all of every note was read. If somebody kept changing notes all the while, the answer says so and the command exits
with 75. Where the daily text is set up and is for whoever asks, every answer also points to it, because what was found may not
be what was asked for.

## Which notes still hold

Only what somebody *said* takes a note out of ordinary answers:

| Said how | By whom |
|---|---|
| **Replaced:** another note says that it took over from it | `add --replaces NOTE` |
| **Retired by name** | `retire NOTE` |
| **Labelled:** its name, description or first heading starts with SUPERSEDED, OBSOLETE, RETIRED, ARCHIVED or DEPRECATED, in capitals | its author |

- **An old word leads to the current note.** If only a replaced note has the words, `find` gives the note that took over from
  it, along the whole chain, and names the old one.
- **Two notes that took over from the same one both stand**, and `find` and `status` say so.
- **Age hides nothing.** A `project` note whose file is more than 60 days behind the newest current note of its folder is
  *old*. Old notes come after the others, marked, in two places of their own (more where the others leave some free). An idle
  project keeps its latest state, because age is counted from its own last activity.

```
harness memory retire NOTE --reason WHY   this one no longer holds; by its path or its file name
harness memory retire NOTE --back         take that back
```

**Whoever finds a retired note also reads who did that, on which machine, when and why,** and how to write to that thread:
`find --archived` says it with the note, and `status` names the three that were retired last. So a wrong one is found and taken
back. A machine-wide note needs a reason, because it is gone for every agent on every machine. The reason is one line of at
most 200 characters without credentials and private names. For a project's own notes it can be left out.

**A command is about the text that you have read.** `find --json` gives the number of each text, and with `--seen NUMBER` (its
first 8 digits are enough) `retire` and `add --replaces` do nothing if the note says something else by now. If a command fails
because the other machine didn't answer, it says which number to use when you run it again. A note with a line that is left
out has no number there, and neither has one that is too long to be read whole.

`--scope project|machine` says which one is meant if a name is there twice. A machine-wide note can be retired by every agent,
also by one that doesn't get this project's notes.

**To take back a replacement, retire the new note.** The command names the note that is current again because of it.

`retire` and `add --replaces` look again when they are done, and say only what holds then:

| What they say | Exit |
|---|---:|
| It is retired, or replaced | 0 |
| Somebody changed the note, or decided otherwise about it, in the same moment. What it says now stays as it is: repeat the command if that should go too | 1 |
| The notes were being changed all the while, so nobody can say for certain | 75 |

Neither takes anything back by itself. `add` records the new note in all three cases. Only if the old one was changed before
that, it writes nothing.

What follows from this:

- A replacement names the old note's path and everything in it. If somebody goes on writing in the old note, or renames it, it
  is current again. `find` says so beside both notes, and `status` lists it.
- If somebody rewrites the new note and drops the line that says what it replaced, both are current and nothing is left to
  tell it.
- Retiring is about exactly this content under this name. A note that is saved again is current again. The same bytes under the
  same name are retired again.
- If the folder is copied without `.harness/`, notes retired by name are current again and nothing says so: a note too many,
  never one too few. If it is copied without the files' times, no note is old for a while.

## Recording a note

```
harness memory add --type T --name SLUG --description LINE [--body-file FILE | -]
harness memory add ... --replaces NOTE       the old note stays where it is and is no longer given as current
harness memory add ... --scope machine       a note for every project, on all machines
```

`add` writes one new file in the format Claude Code writes, only if no file has that name. The file gets its name when it is
complete and flushed, so nobody ever reads half of one. A note is never written over, and one that replaces another needs a
name of its own.

Refused, with nothing written: a project with no notes folder (use `--scope machine`), a notes folder that nobody can place, a
token-shaped value, a credential-looking or reserved name, a note over `max_note_bytes`, and a body file that is itself a note
this caller does not get.

A refusal says where: `in=body line=3` is the third line of your text, and `in=name` or `in=description` is the option.

**Three lines for the top of a `MEMORY.md`,** for whoever keeps one:

```
Notes are found by asking, not by reading this list: `harness memory find QUESTION` with five to ten related words.
Record with `harness memory add`. Nobody has to add a line here for a note.
What stands only here is not searched. Move it into a note.
```

## A lesson at its moment

A note is read at the start of a session, or when somebody asks. By the time it matters nobody thinks of it. So a note can name
its moment in the first line of its text:

```
Moment: order. Not for: review, reader. Unless: how others, others solve.

**First step, before anything is built:** ...

**Why:** ...
```

What stands between the first line and `**Why:**` is said to whoever gets the message, together with the message. So it doesn't
matter who wrote it or on which provider, and nobody has to think of it before they order.

- `order` is for a thread or a helper that gets its first order from another agent. It is said once in each thread. If a note is
  newer than the thread, it comes with the next piece ("your next piece", "a new job for you").
- `reading` is for whoever is to read a finished piece: a helper that was begun with the role `review`, or a thread that its title
  calls a reader, a review or "reads ...". It is said with each new piece: with the first order, and with a message that names a commit,
  a difference, a packet or a page. How the last line of the answer looks is said each time, because a program counts it. The rest comes
  [once in a conversation](listener.md#nothing-is-said-twice). A reader gets no `order` lesson, and a writer no `reading` one.
- It is left out if the title or the role has one of the words after `Not for`, or if the message has one of those after `Unless`
  or says it already. At most two of all machines are said with one message, and two of the project, the newest first.
- What a person types gets none, and neither does the brief that [`harness desk say --ready`](readings.md) prints, because it
  asks already.
- With the first order also come the five lines of a [hand-in](desk.md#as-an-agent), if the order doesn't have them. If a person
  has begun the thread, that is the first message of an agent that says "your next piece". An order to read or to research gets
  none.
- `harness memory status` says how often a lesson had to be said, how often the message had it itself, and when last. Lessons of a
  project are only shown to whoever may read its notes.
- **If the messages nearly always have it already, the lesson has been learned:** retire the note. If the mistake comes again
  although the lesson is said, text is not enough: build it into the step itself.

A changed note counts from the next message on. The notes for all machines come with the message. Those of a single project can come
one step later, because its folder has to be found first.

## On all machines

A machine-wide note is written once, and every one of our machines has it. One machine keeps them for all: the one with
`commits = true` in `[machines]`, which is [the place for every commit](commits.md) too. Only that one has the private list.

| You want | You type, on any machine |
|---|---|
| To tell all agents everywhere something | `harness memory add --scope machine ...` as always |
| To replace a note that came from there | the same with `--replaces NOTE`. If somebody has changed it since it came here, nothing is recorded, and the new text is here to be read |
| To retire one, or take that back | `harness memory retire NOTE --reason WHY`, `harness memory retire NOTE --back` |
| To see whether a note has arrived everywhere | `harness memory status`, on the machine that keeps them |

- **`find` and the line at a session's start show them like any other,** with the word where they come from:
  `(machine-wide, from big, 4 min ago)`. The time says when that machine was asked last.
- **When it goes:** `add` takes the note there at once. Every other machine asks every 5 minutes while an agent works there,
  and at the start of a session if the last time is longer ago. The process that [sends the commits](commits.md) does it, so
  nobody waits.
- **It is screened there,** when it is written and each time a machine asks. What is retired, replaced or no longer passes
  goes everywhere with the next visit, and a note that no longer passes is deleted from the copies.
- **No word of the list is ever in an answer.** Only where in your note something was found.
- **A note with a line that looks like a credential stays there.** `find` leaves out only that line, but a copy would have the
  whole file. From another machine such a note is refused before anything is sent.
- **Who gets them:** the machines in `[machines]` of the one that keeps them. One that stands only in `[helpers]` gets nothing,
  and neither does one that nobody knows there.

| What happens | What it does |
|---|---|
| The machine that keeps them doesn't answer | What came last goes on being shown with its age, and the answer says since when and why. `add` ends with 1. Type it again later: nothing is recorded twice, and the answer says all that the first one would have said |
| It doesn't answer when you retire a note | Nothing was retired, and `retire` says so and ends with 1. If the line breaks off only after it was asked, nobody knows, and that is said too. The same command says later which it was: run it with the `--seen NUMBER` that it names, as somebody can have changed the note by then |
| Somebody has changed the note since it came here | It is not retired, `retire` says so, and the new text is here to be read |
| Two machines retire the same note at once | One of them does it. The other one hears that it was retired already, by whom and why |
| The note was replaced before you take it back | It is taken back, and the command names the note that has replaced it and has to go too |
| The harness of the machine that keeps them is older than this | Nothing was retired, and `retire` says so |
| It has never answered yet | `find` says "No full answer" and why, and never that there is no such note |
| Nothing has come for more than a day | `harness doctor` says so too |
| Somebody changes a copy | It is not given any more, `find` says so, and the next visit brings it back |
| A visit is cut off | What was there before is shown whole, with its true age. The next visit goes on where this one ended |
| Somebody searches during a visit | The search sees the state before or the one after, never a part. The old one stays for ten minutes, but without a note that was taken back, and without a reason that may not be said any more |
| Another machine is set to keep them | If it is this one, its own notes count and the copy no longer does. If none is set any more, the copy is still shown, and it is said that nothing new comes |
| It no longer lets a machine in | That machine keeps what it has, with the age and the reason |
| A machine is switched off | It keeps a note that was taken back until it asks again. Nothing can prevent that |

A visit takes one connection of about 2 seconds, and only what is new is sent. `retire` from another machine takes two. Screening costs the machine that keeps them
0.15 seconds of one processor with 100 notes of 4 KB, and 1.3 seconds with 1,000 (25 December 2026).

Where no machine is set for that, machine-wide notes are only for the machine on which they are written, and that one needs the
list.

## Who gets what

- **Project notes** go to every provider by default. A workspace narrows that in its `.harness.toml`:

  ```toml
  [memory]
  project_readers = ["claude", "shell"]   # any of: claude, codex, antigravity, shell (a person), any
  ```

  A caller outside the list is told so in one line, gets nothing from the project's notes, and may not record or retire them.
  It still gets machine-wide notes. Only the owner or the lead changes the list, never the agent that asks.
- **A policy file that cannot be read opens nothing.** The error names the key, and in a folder of several repositories the
  repository. `--scope machine` still works.
- **A person is only who shows no sign of an agent.** The harness knows the caller by what its program sets for the commands it
  runs. A program that sets nothing at all cannot be told from a person.
- **The rule belongs to the repository, not to the question.** In a folder of several repositories the folder's own
  `.harness.toml` holds for all of them. If it has none, each repository's file holds for its notes, from wherever somebody asks.
- **No command looks into the notes of a project outside its workspace.**
- **Two projects can have one folder.** Claude Code turns every sign of a path into `-`, so `app-x` and `app/x` give the same
  name and their notes are already mixed. A reader gets them only if both projects allow it.
- **A linked worktree has the rules of its main checkout.** If its `.git` cannot be read or does not lead to a checkout that is
  there, nobody gets the notes. The same holds for a plain folder with such a repository in it or beside it.
- **The table of the folder around holds as long as its repositories show that it is one.** If that table does not hold and a
  repository beside this one cannot be read, nobody knows why, and nobody gets the notes.
- **The answer names the folder** that could not be read or leads nowhere, and says what to do: open, repair or remove it, and
  the notes are there again. If it belongs to another project with the same notes folder, only the path is named that this
  folder's name gives away. `harness memory status` there says the rest. A closed folder of another user, such as the files of
  a database, counts as no repository. If it does hold a worktree of yours, nobody notices.
- **What nobody can place is given to nobody**, and the command says why: a notes folder that is a link or lies under one, that
  belongs to another user, that `autoMemoryDirectory` moved, or that this session named with `CLAUDE_CODE_PROJECT_DIR_NAME`. The
  same holds if a folder on the way to the project cannot be listed: another project may then have the same notes folder.
- **Machine-wide notes** go to every caller in every project, so a note is machine-wide only if all of it passes the leak scan
  with your private list (`~/.config/agent-harness/leak-denylist.txt`). It is checked when it is written and each time it is
  given. A note over the size limit is withheld, because nobody checked all of it. Without a private list nothing is
  machine-wide. Whoever names a note that is withheld gets the same answer as for one that is not there.
- The harness runs no model, and only machine-wide notes ever leave a machine, for [our other ones](#on-all-machines). The
  reader rule decides who is handed notes by this command, not who can read files on the machine: every agent runs as the
  same user.

## Credential lines

One rule says what a credential is, for notes and for the [daily text of what was said](history.md): `credential_text.py`. It
names tokens the shared leak rules know, private keys, a value beside or below its name (`password is ...`, `token: ...`,
`pwd: ...`), what looks like a password near a word such as "login", a code or PIN, and a table row under a heading that names
a credential.

**Such a line is taken out of every note, and of `MEMORY.md`, before anything is read from it.** So it is in no answer, and no
answer depends on it: not on a word in it, nor on a type, an "OBSOLETE", a link or a replaced note that only such a line names. A
hidden word that made another word rarer would show itself in the order of the results. A name or a description that would have
come from such a line comes from the next thing that can stand there: the file's name, the heading or the first line. What is
printed is checked once more as it is printed.

A line left out costs one line in a search, and the note itself still has it. The name alone hides nothing: "rotate the token
monthly" stays searchable. A file whose name, or the name of a folder it lies in, suggests credentials is
never opened, and `status` counts them.

## What a session hears

- `harness brief` says in one line how many notes there are and how to ask, wherever this caller gets some. It lists the
  folder and opens no note. In the same line stands that all that was said can be searched, where this caller [may](history.md).
- `harness doctor` has one row: how many notes, a folder nobody can open or place, and a `MEMORY.md` at 80% of what a session
  loads.
- `harness memory status` has the rest: notes by type, what no longer holds and why, what could not be read, the lines of
  `MEMORY.md` that lead to notes that no longer hold, and notes in the folder of a linked worktree. Claude Code keeps notes in the
  main checkout's folder, so nobody finds those.

## What it costs

There is no search store. Every question reads the notes of its workspace, so there is nothing to repair and nothing out of
date. Counted for one folder, the same at 1 and at 1,000 notes: 3 SQL statements on a table in memory and 2 listings, and each
note is opened once. `retire` looks twice: before and after.

Whole commands, start of Python included, on invented notes shaped like real ones, on a machine with 18 cores and a load between 50 and
95 (23 December 2026):

| Notes | Read from memory | Read from disk |
|---:|---:|---:|
| 50 (0.3 MB) | 0.5 to 0.9 s | 0.8 s |
| 925 (3.8 MB) | 1.7 to 2.4 s | 3.6 s |
| 5,000 (22 MB) | 14 to 29 s | 51 s |

The credential rule takes most of it. In processor time it is about 1.6 ms for each note, so 5,000 notes take about 8 s on an
idle machine. `status` says so from 3,000 notes on.

## Where things are

| What | Where | Whose |
|---|---|---|
| Project notes | `~/.claude/projects/<name>/memory/*.md` (a worktree uses the main checkout's) | Claude Code's and yours |
| Which of them are retired by name | `.harness/retired/` in that folder: one small file each, with who, where and why | the harness |
| Machine-wide notes | `$STATE/memory/machine/notes/` | the harness |
| Those of the machine that keeps them for all | `$STATE/memory/machine/copy/notes/`, a link to the newest state, and `said.json` beside it says what was screened and when | the harness: only a copy |
| Notes that a script moved out of their folders on 21 December 2026 | `$STATE/memory/archive/run-*/`, found with `--archived` | yours: only read |

`$STATE` is `~/.local/state/agent-harness`, unless `XDG_STATE_HOME` says otherwise.

## Exit status

0 done; 1 refused or failed, with one value-free line (`error code=...`) and one sentence saying what to do, or nothing found
and not everything read, or a note recorded without replacing the old one; 2 a usage error; 3 the caller may not read this
workspace's project notes; 75 the notes were being changed all the while, so ask again in a few seconds.

An SQLite built without FTS5 is named (`memory_search_unsupported`). The notes are still ordinary files.

## Policy

```toml
[memory]
project_readers = ["any"]     # who is handed project notes
old_after_days = 60           # a status note this far behind the newest one is given last, and marked
max_note_bytes = 4194304      # a larger note is found by name and description only; add refuses one
```

An unknown key or a wrong value stops every command that reads the policy, as for any other table. The error names the key. In
a worktree the policy is the main checkout's.

## Not built, on purpose

A search store or index, a generated `MEMORY.md`, hiding notes by age, hooks that push notes into a prompt, model calls,
embeddings, a background process of its own, and moving notes out of Claude Code's folders.
