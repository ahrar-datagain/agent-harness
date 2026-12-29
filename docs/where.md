# Where in this program does it belong?

A wish names no file. `harness where` says which places of a program it is about, before anybody has read the project.

```sh
harness where "a message sent twice"         # the places that fit, the likeliest first
harness where --show app/messages.py:send    # one place whole, with everything that uses it
harness where --show :send                   # the same, without knowing the file
harness where --files                        # files with a sentence or the names they define
harness where --parts                        # what the program consists of, what changed this week, who works where
harness where --ways                         # what happens in it from one end to the other, step by step
```

Each takes `--repo FOLDER` for another checkout and `--json`. In a folder with several repositories one answer covers them all.

## What you read

At most 9,000 letters, which is less than 3,500 tokens. Up to 20 places, grouped by file. The number says how likely each is. The first three come
with the first ten lines of their code, and all with who uses them and what they use. Code excerpts and `--show` keep comments
and tool directives as written, with credentials masked. Below stand up to twenty further files, the commit
that was read, and how many files of your own were read on top of it.

- **It's a beginning, not a list of everything.** See [how good it is](#how-good-it-is).
- **It says on which ways they lie,** if [the ways](#the-ways-through-a-program) are there: "step 5 of 6 of 'From new form to visitor submissions':
  Submit the form; before it 'Open the public page'; after it 'Read the submissions'".
- **"Uses" and "used by" show only what is sure,** two each. `--show` has up to 60.
- **It says what it hasn't read:** files in other languages, and program files above 2 MB, which no person writes. If more of a
  program is in other languages than in those, that stands first.
- **If it can't answer,** it says why in one sentence: no Git here, a repository that Git can't read, no commit yet, nothing in a language that
  is read, no such word, more than 12 repositories in one folder, or more than 3,000 open files that are in no commit.

## Where the sentences come from

A function's description comes from the [same code the search reads](#searching-without-comments). Both omit trailing
whitespace and empty lines. The map removes credentials and hashes the exact text of each item sent to the model. A file gets a description from
its public names and their available sentences. A leading underscore on a class, function or method keeps it out of this list.
The file key covers that input. SQLite keeps the answers beside the maps,
outside Git. A changed file, even one still open in an editor, can use a sentence only when its key still matches.
A question reads the local store. While a sentence is missing the answer shows callers, and `--files` lists definitions.

One background process per program on each machine reads the main line to make missing sentences. It takes what answers named in the past seven days
first, then workflow doors, then definitions another file uses, most used first. It also covers files named in answers or
needed for the picture. The hourly visit picks up requests even if the main line has stood still. Machines exchange keys,
recent requests and sentences through the same connection as the parts. A repeat upload keeps the first sentence and adds
any newly permitted machines to its readers. Machines reserve one question at a time per program.
A reservation expires after two minutes. A disconnected machine works locally and offers its answers when it can connect.
While separated, machines can duplicate work and each has its own budget. A machine out of model capacity waits an hour
before asking again. It can still read another machine's answers.

**How well it worked on 29 December 2026.** We drew 30 functions with existing descriptions from each of this program
and Colophon. Codex Astra 6.3 judged 180 shuffled pairs of code and description without knowing the source. It required
a true statement that says what the function is for. Sonnet 5.6 passed 58 of 60, Haiku 5.5 passed 55 and the existing
descriptions passed 41. Sonnet missed a qualification about control characters and one about typed links. The trial
judged the full replies. Four Sonnet replies and 34 Haiku replies ran past the 100 characters the map keeps.
Repeat that comparison if the model changes. Below 57 of 60, reconsider using its sentences.

**What it costs.** Two questions of 30 functions to Sonnet at low effort took 28.9 seconds and 21,142 tokens in and 4,346 out.
The worker takes up to 30 items together, splitting near 60,000 characters and taking a longer item alone. The limit of
200 questions per program per UTC day lets both these programs start in a day and spreads a much larger one across days.
Unfinished work stays eligible. The first run and a typical day below are estimates from real code, without private queries.

| Program | When | Items | Questions | Tokens in | Tokens out |
| --- | --- | ---: | ---: | ---: | ---: |
| Harness | First run | 3,728 | 126 | 1,002,000 | 270,000 |
| Harness | Typical day | 674 | 26 | 355,000 | 49,000 |
| Colophon | First run | 2,613 | 92 | 1,125,000 | 189,000 |
| Colophon | Typical day | 78 | 4 | 62,000 | 5,700 |

First runs use commits `439e58bf` and `17fdac4`. Typical means the median of each column over daily main-line snapshots
from 22 to 28 December, starting with a warm store on the 21st. We counted changed inputs and batches, estimated file
inputs using the trial's mean sentence length, and calibrated token estimates with the two replies. Intermediate commits,
retries and places seen only in answers can add work. These figures exclude the separate naming of parts and ways.

## Everybody begins with the picture

A [project lead with captains](listener.md#what-is-asked-when) skips the code map. Only when the owner writes does the lead see
who handles each subject, their current work and how to reach them. The lead sends the wish to the captain of that subject.

For everyone else the picture shows what the program consists of. Each part has its name, one sentence and the file it hangs on, [the ways through it](#the-ways-through-a-program)
with the place where each one begins, and the two commands that say more. Claude, Codex and Gemini, typed by a person or sent by an agent, in T3 or in a terminal. Nobody has to ask for it.

```text
What this program consists of, and the files that each part hangs on. harness_core/ lies in packages/harness-core/src/.
- Keeping secrets: Stores what a person gives once, so allowed agents use it by name … harness_core/vault_list.py
…
What people do here from beginning to end, and where that begins. `harness where --ways` says all 14, step by step.
- From upload to a live version: web/app/api/upload/route.ts:POST
…
Before you search by hand, ask: `harness where "what you want to change or find"` names the places in seconds, …
```

- **At most 900 tokens, however large the program is,** by a count that says rather too many: on ten texts it lay between 2 % below and 22 % above what the model counts.
  First the second file of each part goes, then the end of its sentence, then all but the first eight or five ways, and at last the smallest parts.
- **The ways come as soon as they are found.** The text is there before them, because the first time they take up to a minute, and nobody waits for that.
- **Once in a conversation,** also in one that was there before the harness could do this: then with its next message. After a summary it comes again, after a resume it doesn't.
- **Whoever begins before there is one gets it with a later step,** as soon as it is made. Nobody waits for it, and nobody has to write another message.
- **It is made before somebody asks** (`where_start.py`): when an agent begins or gets a message in a project with a new commit, and once an hour for all projects that T3 knows.
  The process takes only what no other program wants. A hook reads one small file, in one to two milliseconds.
- **Each new commit gets its map, made in the same way,** so whoever asks doesn't wait for that either.
- **A large program costs no more than a small one.** The text is made anew only when it is a hundred times as old as it took to make: after five minutes if that
  took three seconds, and after 80 minutes for a program of 22,000 files, where it takes 48.
- **It says what it lacks.** If a tenth of the program or more is in a language that nobody reads here, that stands below. If it is more than four fifths, one line says
  that there is no map and why, and that `git grep` is the way there.
- **The ways in it are those of the same commit.** They are looked for first, and everybody has the text of before meanwhile. If they can't be had, it goes out without
  them and is made again later. Only the first one of a program is there sooner, for the case that somebody stops the process. For five minutes nobody gets it:
  whoever begins then has it with the ways, at one of their next steps.
- **Files that nothing binds together are grouped by their folders,** such as fifty scripts that each do one thing. So they are beside others that hang together, if they are more
  than a fourth of the lines.
- **Copied code isn't in it, and gives no ways:** what lies in a folder whose name begins with a dot, wherever that is. In one program that was five files of six, and nothing else was to be seen.

Whether it helps isn't settled. [A study of 138 tasks](https://arxiv.org/html/2602.11988v1) found that files of context which a model had written cost a fifth more, and that an overview in
them brought agents no sooner to the first right file. That's why there is no advice in it, only names, files and what to ask.

## Beside an order it stands by itself

Whoever gets an order to change something finds the places with it, after their first step. Neither they nor whoever sent it has to do
anything, on every provider and machine. The order stays as it was written. `where_order.py` decides three things, and each was measured
on the orders of one week (1,197 on three machines, 20 to 27 December 2026):

**Who gets them.** Words don't tell a wish from a question, but what the lead has given along does: a worktree of its own, or the role
`implementation`. Then the first order gets them, and each new piece in the same thread. Readers, research and tasks marked
as read-only don't. 545 of the 1,197 orders had this sign. An agent read 130 of them, drawn by lot, and judged each:

| | Wish for a change | Unclear | Something else |
| --- | --- | --- | --- |
| Gets the places | 56 | 5 | 1 |
| Gets none | 9, of which 8 only go on with a piece at hand | 9 | 50 |

How well the words fit was no help: a wish fits another program nearly as well as its own (0.72 to 0.77, where 0.5 is chance). So
there is no limit for it.

**Which words are the wish.** The title, and the title with the first 4,000 letters, each asked alone. What stands high in both comes
first (`where_rank.together`): in one long text the title would be lost. Tried on 130 orders, that named half as many changed files again as
the whole order did.

- **An order's own words always count.** If a short one names a document, the beginning of the first one that is there is asked as
  well. It adds a wording and takes none away. The longest of several, or a part of each, found no more.
- **In a later piece the title of the thread isn't asked.** It can still be that of the piece before. What the new order calls its piece takes its place.
- **Each wording puts files in an order, not places.** A second place that fits counts half. So a file with two of them comes before
  one with a single one. Each further place of a file is worth less than the one before it, so that the first ones don't all lie in one file.

**How good that is.** 263 orders from 18 to 27 December 2026, of five projects on three machines, whose threads then changed files that were there
before. Is one of them among the first five files?

| | Orders | Before | Now |
| --- | --- | --- | --- |
| The large project, a server and its screens | 180 | 95 (53 %) | 101 (56 %) |
| This program | 69 | 51 (74 %) | 48 (70 %) |
| Three others | 14 | 9 | 11 |
| **All** | **263** | **155 (59 %)** | **160 (61 %)** |
| Of the changed files the answer names, all orders | | 33 % | 38 % |

- **For the first five that is no proven gain:** 28 orders won and 23 lost, which chance does as well. 100 of the 263 were kept apart until the way was chosen. There it was
  57 before and 56 now, and 23 and 26 % of the changed files.
- **It's a bit too good, before and now.** T3 keeps only the last title of a thread, and a title is often written anew once it is known what the work
  became. "Before" also asked with it in later pieces.
- **New weights don't help.** Fitted on the large project they won 7 orders in the others, and the other way round they lost 2. So those that were found on commits stay.
- Plain search for words finds one of the right files among the first five in 57 to 65 % of the reports of faults in open programs
  ([one study](https://arxiv.org/abs/2507.18319), [another](https://arxiv.org/abs/2512.07022)). A model that writes the question anew first brings 8 to 12 points more, for a call with each order.

**When they come.** Nobody waits for them. The prompt goes on after 20 ms, and the places come with the next step. 107 of 114 helpers
hadn't searched for anything until then. If there is no map yet, that order goes without, and the next one has it.

**Other messages can bring the code they name** (`where_named.py`). This works for a person typing in T3 or a terminal and for another
agent writing in the middle of a piece. A project lead who gets the captains for this work gets no code suggestions.

```text
Named in this message, looked up by a program:
- src/messages.py: Messages, and who gets them.
- src/names.py:14 name: How one of them is shown, in the language of the reader. (step 2 of 5 of 'From draft to sent message')
```

A file or a name from the code, letter by letter, in at most five lines or 200 tokens. A name counts if up to four places have it. A plain word in backticks doesn't, and what stands
in quotation marks neither. In a project with several repositories `server/src/messages.py` is the file of `server` alone. If 200 tokens are too few, what the places do is said in fewer
letters, and then the last ones go. The best places for the whole message were wrong more often than right, so they stay away:

| One of the five was changed or opened | Right | By chance |
| --- | --- | --- |
| 107 sentences that a person typed and that led to changes, four projects, November and December 2026 | 18 (17 %) | |
| 90 orders to change something, with a worktree of their own (they get the larger answer) | 57 (63 %) | 19 |
| 21 other orders | 6 (29 %) | 2 |
| **46 orders that name something, and only what they name** | **41 (89 %)** | |

- **No sign tells a sentence for which it would be right.** How many words the map knows, how rare they are, how well they fit, how close together the places lie: of the best 20
  by each of 14 signs 0 to 30 % were right. Most sentences name no place at all ("yes, go ahead"), and those that lead go on to a helper as an order.
- **So it comes seldom.** Of 3,533 sentences on one machine 85 name something that is in the map, and of 58 orders that only look at something nine.

Whether it helps shows by itself: it is the text `where to begin` in [`harness listener texts`](listener.md#what-changes-nothing-goes-by-itself), and is
left out for half of the threads when its turn comes.

## Beside a search by hand nothing stands

When an agent searches by hand (`rg`, `grep`, `git grep`), the map's answer could stand beside the result: the places with that name, and who uses them. Tried on 1,440 recorded
searches of three programs in December 2026, each with the three searches that came next: in 0 of them all three had been saved, and 1.1 % of the next searches (2.9 % if
one of several new names is enough, 0.9 % with the answer to somebody else's search). An agent then looks for something else, and not for more of the same. So it wasn't built.

## One map for all, and your own changes on top

There is one map for each program and commit on a machine. It lies in the harness's cache folder, outside every checkout, so
nothing of it is in Git, nobody edits it, and two agents can't clash over it.

- **Nobody draws it on purpose.** Whoever asks first after a new commit has it made, in a process of its own. It goes on from the map
  before, so only the changed files are read. There is no service and no timer.
- **Nobody waits for it but the very first.** As long as a new one is being made, the one before answers.
- **Search includes your edits.** The harness reads the files that differ from the map when you ask.
- **Nobody reads half of one.** It gets its name only when it is whole. If its maker is ended, the next who asks begins anew.
- **One whose commit is gone is passed over.** That happens after a branch was written anew. The next one is made from it all the same,
  because it goes by the files.
- **Your own changes cost only what they touch.** They go into a transaction on the map of all that is never ended. SQLite keeps those pages in
  memory, writes none of them, and refuses to end it. Before, each asker with one open file had the whole map in memory.
- **A map stays for an hour after use.** Beyond that, the most recently used maps stay for up to a day within 512 MiB per repository.
  The next build drops older maps and those of repositories that are gone.

When a checkout differs from the main line in more than 150 program files, the nearest saved map within 150 files answers.
Only if none fits does the harness make a map of the commit where the checkout left the line, or of its own commit.
The main line still gets its own map at each new commit.

At the start of a turn the whole question has three seconds, including all repositories and retries. A build can finish in the background.
For names in a message, the harness skips hits in changed files and looks for the names in their current text. Ties go by file path
and line. If a definition has no description, “used by” lists callers from the saved map. Edits to callers and re-exports can take
until the next map to appear there. `harness where` and an order that starts a piece both search with all the checkout's changes.

On a machine with little else to do:

| | Files | First map | A question | Map |
| --- | --- | --- | --- | --- |
| This program | 400 | 4 s | 0.6 s | 13 MB |
| A server with its screens elsewhere | 1,500 | 22 s | 0.9 s | 56 MB |
| The largest one that was tried | 33,000 | 60 s | 3.5 s | 196 MB |

Twenty agents in twenty worktrees, each with changes of its own, asked in the same second when there was no map. Each got its own answer
after 4 seconds here and 15 in the server, and the map was made once.

Ten who asked in the same second in the largest one, each with 14 open files, held 2.6 GB of memory together while everybody had a copy, and
hold 0.9 GB now. They have their answer after 4.6 seconds instead of 6.4.

## For a program

```python
where.places(root, [wish], above)
where.parts(root)
where.working(root)
where.ways_at(root, ["app/messages.py:send"])
```

- **`places`** gives the answer as text, with `above` before it, and `{}` in that is the commit. Several texts are one wish in several wordings. It's
  empty if there is no answer, or if [more of the program can't be read than can](#another-language). It never fails, and waits at most 5 seconds for a map.
- **`parts`** gives the picture as data: each part with its name, sentence, files and week, and how much each uses the others.
- **`working`** says who is at work now, and in which parts. It is the list of `harness radar threads`.

- **`ways_at`** reads [the ways](#the-ways-through-a-program) that are kept, in about 5 ms, and is empty as long as there are none. `ways_found.keep(root)`
  makes them, for whoever may wait. `ways_found.data(root)` is what `harness where --ways --json` prints.

The first question about a new program can come back empty after those five seconds. The map is then made all the same, and is there
the next time.

## The parts of a program

A program groups the files by who uses whom, into 9 to 16 parts. A small model gives each one a name and a sentence, once. It
gets the names and generated sentences of its central files, never code. A new part waits for those sentences before the
model names it. Until then it takes its name from a folder. Changing the question alone keeps existing names.

**No part swallows the program.** In the largest program one part had 41 % of the lines and half of all changes, and for most wishes the picture said no more than "in the large one". So of
a part with more than a fourth of the lines the largest subjects become parts of their own, as long as there are at most 16. What a subject is, the links inside that part say. The one that the others hang on
most stays with the rest, and all other parts keep their number and name.

- Of 17 programs 11 had such a part. In eight of them none is above a fourth now. In the other three that part has one core that nothing divides.
- Ten files by lot from each of the four new parts of the largest one: 30 of 40 belong to what the name says. An agent had judged 100 of 120 in the twelve parts before.
- Subjects that are joined first, so that all of the large part is in new ones, were worse: 27 of 40.

**A part with more than a tenth of the lines says which subjects are in it:** "Publishing and review: Uploads and approval, Sharing and versions, Visits and limits, Page comments".
They stand in `harness where --parts` and in [the program map](#everybody-begins-with-the-picture), and are named in the same question to the model.

**Whoever knows the picture finds it again.** The parts of a new commit begin from those before. A file stays where it is, unless it
clearly belongs elsewhere now. A part keeps its number, and gets a new name only if more than a third of its files are others.
Over 600 commits of this program at most four files changed their part in 30 commits. Everything is grouped anew only if
that would be clearly better.

### The same picture on every machine

The first commits of the repositories with readable code identify the program. Their main lines identify its version.
Moving a checkout or putting a repository of notes beside it leaves the picture alone. When repository folders have
different names, the picture keeps the names it began with. A question about a local file still finds its steps.

Before asking a model, the maker asks [the place that keeps the commits](commits.md) for the parts or the ways.
The first complete copy accepted there wins for those commits. So a machine that comes back after a day away
cannot renumber everybody's parts. A later commit can start from an earlier shared picture after Git confirms
the ancestry in every repository. The place keeps the last two versions each machine used, including a slower reader's.

- When two ask at once, one reserves the work. The other can still answer from the code. The reservation expires
  if the maker stops. With no connection a machine works on its own and offers its copy on the next visit.
- If the model couldn't answer, everybody can use the picture immediately. Another machine can fill in the names at the same commit.
  A machine that tried waits at least ten minutes before asking again. An answer that leaves out a name still counts as an answer.
  The page refreshes the parts and ways when the names arrive or their format changes. Hooks still read one small local file.
  The commands and the page use the same names, numbers and steps. Activity and the week's changes are read locally.
- After a format change, the maker starts from the last readable picture and applies the new rules.
  A machine on an earlier commit can keep its own answer without moving that starting point back.
- Both machines must have the repositories. The sender's and receiver's `not_here` settings apply to each one.
  Only compatible versions exchange pictures. A machine running the older harness keeps using its own files.

## The ways through a program

`harness where --ways` tells what somebody goes through from beginning to end, for a program that it has never seen. Each step is a door,
where somebody or something comes in, with its file, the data that it reads and changes, and whom it calls outside:

```text
From new form to visitor submissions
  A form and its page are made and published, a visitor fills it in, and the answers are read.
  1. Create a form  (POST /forms)
     backend/app/routes/forms.py:create_form · part 6
     reads form · changes form
  2. Create a landing page  (POST /landing-pages)
  …
Beside it, on none of these ways: analysis template (7), agent definition (5), …
```

**How they are found.** All but the third point comes from the code, with no model:

1. **Doors:** pages, routes, commands, scheduled jobs, messages that somebody waits for, and what a screen starts on the server. In a library its public
   calls. What each does with data is gathered along the calls behind it, up to the next door. What nearly every door goes through says nothing.
2. **Groups:** doors belong together if one writes what another one reads. Doors that do the same are one.
3. **The story:** a small model gets each new group once the doors it can choose have their descriptions. It gets labels, names of data and those descriptions, never code. It picks three to eight doors, puts them in their
   order and names them, or says that there is no story. One call for the whole program. It can only pick doors that are there.
4. **The order is checked:** `/lists/{id}/rows` needs `POST /lists` before it, and a job comes after whoever starts it. That overrules the model.

While descriptions are missing or the model is unavailable the ways have names from the code, in the order for which most speaks.
In a fresh comparison without descriptions a release command looked like opening a web page. With its sentence that mistake
went away. A function that lists who can read an investigation still looked like a list of who had read it. Existing names
survive, so a correct name already there stays.

**One for all, and nobody edits it.** They are made by themselves after the picture of the program, for each new main line, and the first who asks before that makes
them. Everybody else reads those. Twenty who asked at once in a new program got the
same answer from one call, after 15 s. A normal commit asks no model and takes 1.5 to 5 s of local work.

A way keeps its name, sentence, ID and chosen steps as long as all those steps stay together in one group.
If a step disappears or the steps split across groups, the old story no longer fits. A story can fit several groups,
and a group can fit several stories. The program matches the pairs with the most doors in common first, using each
story and each group once. It then keeps an earlier answer of “no story” for a remaining group only if at most a
third of the doors have changed.

| | Doors | Ways | First time, with the map | Tokens in and out |
| --- | --- | --- | --- | --- |
| A small server | 42 | 2 | 8 s | 3,000 and 900 |
| This program | 86 | 5 | 20 s | 7,600 and 2,600 |
| A server with its screens | 358 | 15 | 36 s | 18,000 and 5,200 |
| A large one | 1,026 | 18 | 50 s | 37,000 and 5,300 |

### How right they are

An agent of another provider read them against the code, on 27 December 2026. "In part" means that one step doesn't belong there or one is missing.

| | Right | In part | Wrong | Order right |
| --- | --- | --- | --- | --- |
| The first version, two programs | 5 | 9 | 1 | 11 of 20 steps |
| The large one, after the repairs | 8 | 8 | 2 | 11 of 18 ways |
| The server with its screens, after them | 8 | 6 | 0 | 11 of 14 ways |

Of 135 tables, files and services named for twenty steps, 127 were right. Many steps have more of them than the six that are named. After these readings three more causes were
repaired, and nobody has read that version as a whole.

**Against two lists that had been written by hand before:** of 13 ways 7 are found, 1 in part, and 5 are not. Of the seven for the server it has publishing, a ticket,
who may see a page, and the settings of a project. It lacks the search, a stranger who publishes without an account, and taking everything out and in
elsewhere. Of the six of this program it has a change before it's committed, the notes and an installation, and in part the desk. It lacks what
an agent hears from the harness, and two agents side by side.

- **The order can still be wrong where something has to happen outside,** such as an entry at a name server or a consent on another page.
- **It differs a little if it's made anew.** Which groups are a story is the model's judgment, and some runs had the search as well.
  That's why all machines share the chosen ways.
- **What the name of a record's state says didn't help.** In 14 pairs of steps where it said anything about the order, it was wrong in 9.
- **Not read:** SQL that is put together from pieces, and a server that a screen asks by an address from its settings.

## How good it is

Measured on changes that were really made: the sentence of the commit was the wish, and the code was the one before it. Counted is how much of
what was then changed the answer names, with 20 places and 8 further files. No model is asked.

| Changes | Files | Places |
| --- | --- | --- |
| 12 that were kept apart until the end | 78 % | 41 % |
| 12 of four programs that were never used for tuning | 77 % | 62 % |
| 152 of the same four programs | 79 % | 64 % |
| The search of the first trial on those 152, its first 14 places | 58 % | 31 % |
| This one there, only what stands in the list by itself | 72 % | 54 % |

Twelve changes are few: twelve drawn by lot from the 152 name anything from 42 to 83 % of the places. All 152 together are good to 6 points.
It was lowest in the server, 42 %.

The files are put in order by their best two places since 27 December. On 67 other commits of five programs one of the first five files was right
in 67 % instead of 64 %. The answer named 63 % of the changed files instead of 60 %, and 23 % of the places instead of 25 %.

### Searching without comments

The map looks for words in names, paths and code. A message, a URL or a value compared by the program still counts.
A remark or a string that stands alone as a description does not. The Python tokenizer and the script parser in
ast-grep tell the two apart. This happens when the map reads a file, including an open edit.

Earlier changes help choose the file. The map looks for similar words in commit messages and gives more weight to a
change of a few files. A name in the question counts on its own. The strongest matches pass some of their weight to
callers and callees once. Size counts more when choosing a function inside the file. It is measured in searchable
words, so breaking a line in two adds nothing. A second place from the same file gets half the weight of its first.

We tried the alternatives separately. On 55 descriptions of faults here, naming the functions touched by earlier
commits with similar words won six and lost two against the old search on stripped code. Reading those patches alone
took 6.8 seconds. Giving messages, data and commands, or names of callers and callees extra weight won no functions
on balance. The search uses the existing file history. It asks neither a model nor a network service.

We used alternating entries of sets A, B and C to choose the weights. We opened the other halves once on 29 December
2026. The two open projects took no part in choosing the weights. The tables show gains and losses against the previous
search on code with comments. Set A has its own table because the history available changes the result.

| Set | Questions | Changed file in five, before → after (won, lost) | Changed file in twenty | Changed function named |
| --- | ---: | --- | --- | --- |
| B · First sentence of a harness change description | 109 | 82 → 85 (+4, −1) | 94 → 96 (+3, −1) | 61 → 57 (+7, −11) |
| C · Colophon titles | 60 | 55 → 52 (+1, −4) | 59 → 59 (+0, −0) | 51 → 49 (+3, −5) |
| D · HTTPX and Vue titles | 80 | 71 → 73 (+3, −1) | 76 → 76 (+0, −0) | — |

B, C and D used the code and history of the parent commit. B and C required a changed place already present there.
We counted a function only if the answer showed its name and line range. The loss on functions in B and on both
measures in C exceeded the target of three percentage points. In the halves held out, B named 30 of 54 functions
against 32 and C named 24 of 30 against 25. Of 40 titles each, HTTPX found 36 in five both times and Vue went
from 35 to 37. Both found 38 in twenty both times.

**Why A needs care.** For 200 Harness commit titles the exercise keeps the program at `4a1adb6117` and compares the old code with a version
after removing comments and formatting at 160 columns. The first pass includes the very commits being asked about.
The second hides their changed paths but still knows later history. Each pair below counts hits in five and in twenty.

| History available | Before | Old search without comments | New search (won, lost) |
| --- | --- | --- | --- |
| All commits | 155 / 181 | 143 / 171 | 179 (+27, −3) / 192 (+13, −2) |
| Changed paths hidden | 139 / 169 | 126 / 161 | 149 (+19, −9) / 177 (+12, −4) |
| Only history through each parent | 176 / 192 | — | 172 (+6, −10) / 191 (+4, −5) |

The last comparison is the better guide to a new question. In its held-out half we found 85 instead of 88 in five
and 95 in twenty both times. With this cutoff A, B and C together found 309 files in five against 313 before.

After that judgment we corrected two effects of formatting. A type annotation can wrap before the equals sign,
and adjacent strings can join. With the same weights, all 200 answers put the same 20 places in the same order at
80 and 160 columns in both passes. The final replay gave **180 (+28, −3) / 192 (+13, −2)** with all commits and
**150 (+19, −8) / 177 (+12, −4)** with changed paths hidden. The other rows above are the original judgments.

Deleting comments and descriptions independently left the search index and links unchanged for all 13,347 places
here and 6,555 in Colophon. On the same machine the first map took 8.70 seconds here, up from 7.75, and 4.81
seconds in Colophon, up from 4.76. The harness map shrank from 16.8 to 12.9 MB.

With an existing map and 58 changed files, 100 of 100 turn-start questions returned an answer in under one
second. The median was 0.681 seconds and the 95th percentile was 0.828. In a separate trial with 60 changed files
the first question took 1.67 seconds against 1.28 before. The next four took 0.44 to 0.57 seconds against 0.80 to
0.91. A worker now keeps up to 16 MiB of parsed open files for its last checkout. The former 4 MiB allowance
made it read most of the edits again on every question.

**The links** were compared with Python's own parser, in this program and in the server. 93 and 97 % of the shown ones are right, and 98 and 99 % of
those that are there are found. The first version went by the name alone. Then 65 % were right.

### What comes from whom

- [Sourcegraph](https://sourcegraph.com/blog/keeping-it-boring-and-relevant-with-bm25f): name, path and text are weighed together in one sum. SQLite can do that by itself.
- [aider](https://github.com/Aider-AI/aider/blob/main/aider/repomap.py): the weight goes on from what fits to what it uses and who uses it. A rare name says more
  than one that many have, and a name said letter by letter says most.
- [A study of old commits](https://arxiv.org/abs/2502.07067): what earlier commits with like words have changed. In our trials it helped much less than there.
- [ivar](https://dev.to/mnzs/a-code-graph-for-agents-that-spans-repos-and-parallel-features-dme) and the users of CodeGraph: one map for all, and each one's changes on top.
- **Not taken:** [Cursor's search by meaning](https://cursor.com/blog/semsearch) needs a model of its own and a service. CodeGraph and Graphify answer who calls
  a function, but a wish names none ([compared](plan-background.md#10-a-map-of-the-code-that-draws-itself)).

## Another language

**How much of a program can be read is known before there is a map,** from the names of its files, in one question to Git. All languages that
nobody reads count together. Migrations, tests, test data and what comes from elsewhere don't count on either side. If more can't be read than
can, no order gets places and no map is made for it. `harness where` still answers, because somebody has asked, and says it first.

It reads Python, TypeScript and JavaScript through `reach.py`. Only script files load the Python binding of ast-grep.
An earlier trial of 27 lines found 87 % of the functions in a program of 5,100 Rust files, and did Dart as well. The trial used the following approach.

- **Once, for all languages with braces** (Go, Rust, Java, Kotlin, Swift, C#, Dart, PHP, C): one shared reader of 40 to 60 lines in `reach.py`.
- **For each of them** about five lines, which say what the head of a function looks like and how comments and quotes are written, and
  a comparison with a real program.
- **Ruby, Elixir and others without braces** need a reader of their own, about as long as the shared one.

None is built yet. The first project that needs one brings it.

## Whoever changes it

- `where_map.FORM` goes up with every change of the tables or of what goes into them. Old maps are then left alone. So it is if `where_facts` reads
  something else out of the code. `ways_found.FORM` goes up if the ways are told in another way: then they are made anew, and
  keep their names (`_NAMED`).
- A map that went on for long is made anew now and then: SQLite weighs words by all places there ever were (`where_map.worn`).
- The weights are fitted, not chosen. Whoever changes a sign measures again, on programs that the weights have not seen.
