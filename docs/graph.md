# The graph of the work

**`harness desk graph` says in one screen what is going on in a project.** Every piece that isn't finished stands under its ticket, with who
works on it, how far it is, what it waits for, and what comes next and who does that. What waits for the person stands on top, and what
went live today below. A lead who has just begun reads it instead of ten other looks.

```sh
harness desk graph                 # the project of this folder, at most 60 lines, the rest by number
harness desk graph PIECE           # one piece by its name, ticket or thread
harness desk graph EX-12           # a ticket: its open pieces, and how long it took from the wish to each part that is live
harness desk graph --waits         # what stands still, by cause and time, and who can do something about it now
harness desk graph PROJECT --all   # another one, by its name in T3, and every piece
harness desk graph --json          # the same as data, `work` and `live`
harness desk graph --send          # to the page that people see, now instead of within a minute
```

Nobody keeps it. It is worked out each time from what is said and seen anyway, and no model is asked. How often a store, Git and Colophon
are asked doesn't depend on how many pieces there are, only Colophon gets one more question for each ticket that has to wait. What is wrong
in it is wrong in one of these places, and is put right there.

A name that comes more than once gets behind it what tells it apart, `Verify (1/4)` or its ticket, or else a number, so no two rows are called the same.

## One piece by itself

`harness desk graph PIECE` answers what an agent otherwise looks for in five places: who writes it, who is its captain and who leads the project,
each with **alive** or **quiet**, what they are at, how many pieces wait for them, and the link with which one writes to them. Below that stands
what comes next and who does that, what really holds the piece back and who can do something about it now, and what it makes possible: the pieces
whose tickets wait for it. Who changes the same files stands apart, because that holds nobody back.

A piece of another project is found too. If several fit, they are named. If it isn't open any more, it says since when it is live.

## A ticket: from the wish to live

`harness desk graph EX-12` also says when somebody asked for it, each part that went live with the hours since then, and how long that part only
waited. With `--json` the same stands under `wish_to_live`.

```text
From the wish to live, EX-12:
  27 Dec 16:05 IST  asked for: “the list should open at once”
  28 Dec 14:36 IST  live after 22.5 h: EX-12 Open the list at once (1a3fcfc55)
      it only waited 0.2 h for the release, 3.1 h for a reader
  29 Dec 04:20 IST  live after 36.3 h: EX-12 Show the shop for each delivery (d0b11bce3)
      it only waited 6.2 h for the release, the yes came 5.6 h after the hand-in, and when that reader began isn't recorded
```

- **Asked for** is the first time in the ticket's text of the form `The owner's words, 27 Dec 16:05: "…"`, in the owner's own time zone. Without such
  a line it is when the ticket was opened, and the answer says that.
- **A part** is a version that was seen running, with a commit whose title names the ticket. If the title names none, a line that has nothing but
  the ticket in it counts too. A ticket that is only mentioned, as in `Only-with:`, doesn't. A commit that names no ticket isn't found.
- **The yes** is that of [any reader](readings.md#who-has-read-which-commit), as the release asks for it: for each commit the first one with which no refusal was
  left, and for the part the one that came last. A no holds until the reader who said it takes it back, for a repair that was live by then too. What is said
  later doesn't count.
  What somebody has put together anew is found by half of its lines, as in the graph. A commit that only takes lines out can't be found like that. It is not known
  if a reader had a piece that touches all of its files.
- **For a reader** it waited from the hand-in until the reader with that yes began. Both are only recorded for readers that a hand-in brings by itself.
  Whoever was asked by hand has a yes, and nobody noted when they began. The hand-in is always that of the commit with this yes, never that of another one.
- **For the release** it waited from the yes until it was live, or from the last commit after the yes: work that went on is no waiting.
- **Nobody read it** is only said of the last two days, and only if every machine that has readers was heard since then. Else it is not known. If a no was left when it
  went live, it says that.

Nothing is estimated: what no record says is `null` in the data. **Ask on the machine that brings the versions out,** because only that one has seen
them run. It keeps the last 400, and the answer says since when.

A program asks for one ticket or for many with `wish_to_live.of(state, world, keys)`, and without `keys` for all that went live. The records and Git
are asked equally often for one and for a hundred. Colophon is asked twice for each two hundred tickets and once more for each that has the owner's words in it, because
its lists come without the text. Each ticket has its `wish` (`at`, `from`, `words`) and its `parts`: `live`, `after_h`, `commits` and how many of them had a yes
(`read`), `reader` (`yes`, `no`, `nobody` or `unknown`), the times `handed`, `began`, `yes` and `ready`, and the hours `reader_h` and `release_h`.

## What stands still

`harness desk graph --waits` shows the costliest delay first, then the piece that has waited longest.
Each piece names who can act now (`held` in the data). Without captains the project lead takes the captain's part below.
With captains the lead handles owner contact, cross-subject decisions, escalations and authorized release.

| Cause | It waits since | Who can do something |
|---|---|---|
| `reader` nobody reads it yet | the first word of this commit | the captain names another reader |
| `verdict` it is being read | the reader began | the reader, or the captain if the reader isn't at work |
| `needs` another piece comes first | it was ready itself. Colophon doesn't say since when a ticket waits | whoever can do something about that other piece |
| `landing` ready, and not on the main line | the verdict | it goes [by itself](parity.md#onto-the-line). The captain handles delays |
| `live` on the main line, and doesn't run yet | it came there | the captain checks why and escalates any release decision |
| `answer` it has asked whoever leads it, or says that it is stuck | the question | with whom the question lies now |
| `person` a question or a click for the person | the question | the person, in its conversation |
| `account` its account is empty | that was said | the captain waits or chooses a permitted provider |
| `start` a requested turn has yet to begin after five minutes | the request | the captain checks why |
| `stopped` somebody has stopped it, or its readers | the stop | the agent who stopped it, otherwise the captain |
| `error` its last turn ended with an error | the error | the captain |
| `silence` it rests and nobody has said why, or nobody is at a repair | its last step | the captain |

Who waits only for their own helpers at work stands still for nobody, and isn't in it. That a machine has no room can't be told: a run that waits
for it says nowhere whose it is.

## What each word means

| Word | When |
|---|---|
| building | Its thread has a turn. If its record (`.lane/PIECE.md`) has a ticked list, the first open step comes next |
| waits | It is handed in and nobody has it yet, its ticket needs another one first, its thread rests or was stopped, or a person has to answer. What for stands behind it |
| reading | A reader has the commit. The round is the reader's |
| repair | The reader said FIX. The writer repairs, and hands it in for the next round |
| ready | The reader said GO, or nobody has to read it. It goes onto the main line by itself |
| going live | It is on the main line, and doesn't run yet. Only where the project says how to see what runs (`seen` in `[live]`) |
| stuck | Its last turn ended with an error, its account is empty, or it has said so itself |

- **alive, quiet, stuck** describes the conversation. A running turn is alive. A requested turn stays quiet until it starts, with the request time in `who.now`. A failed turn or an interruption with no known stopper is stuck. A question on one piece leaves the writer's other pieces alone.
- **When a person or an identified agent stops a thread**, it is quiet even if its last turn had already finished successfully.
  After a day its current piece leaves the project page. Open hand-ins stay visible. The graph for agents keeps the stopped piece
  for the captain or direct lead.
- **When a piece leaves the graph:** a lead has taken it or [dropped it](desk.md#as-a-lead), or its commit is on the live line, also if a lead
  has put it together anew. Then at least half of the lines that
  its own commits added stand there. Of 40 hand-ins of one day those that had landed had 63 % and more, all others 9 % and less.
  Files that the line has deleted since don't count. When it came there is the time of the first commit after the hand-in that has most
  of its files.
  Where the project says how to see what runs, it is when the first version with it was seen running.
- **On the line, and nobody can see here whether it runs,** or **live once and taken back:** that stands on top, with the names of the last two
  days, and as `unseen` and `back` in the data. It is no open piece, and not live either.
- **Who rests** is only an open piece if something says so: its last word lies unread on the desk, a step of its record is open, or it has
  changed what isn't on the line yet. Whoever has rested for half a day without a word is only counted.
- **What was handed in long ago** (a day with a verdict, half a day without one) and is nowhere on the line is only counted as well, by name.

## The links

| Link | Comes from | Holds back |
|---|---|---|
| `needs` | the ticket: another one blocks it and isn't done, in whichever project. Colophon is asked about all tickets of the graph at once, and if it doesn't answer, that stands on top | yes |
| `after` | Git: it has the commits of the other piece. Only the nearest one is named | no |
| `same files` | the list of who changes what ([who works where](neighbours.md)). Only the three with the most in common, and nothing that more than three change | no |
| `part of` | T3: the thread has its work from the other one | no |

## The page that people see

The same graph goes to a page by itself, with the map of the program (`harness where --parts`), the ways through it once `harness where
--ways` has them, and what is live. Nobody has to send anything. `harness desk graph --send` does the same at once.

- **For which projects:** every one whose map lies on the machine that sends. `harness where --parts` in its folder makes it once.
- **Who sends:** the machine that writes the tickets, for all of them, wherever their leads work. It always has the list of private names.
- **When:** the look that runs once a minute anyway sees whether anything has happened, and only then begins a run. It goes out if it says
  something else than before. Who was at work when goes along, and alone only every ten minutes. The map and the ways go with each new commit
  on the main line, as soon as somebody has made them for it, and after ten minutes they are begun from here. No run waits for them, and what
  takes a minute is asked less often. `work` has the numbers of the parts of the map that goes out with it, and its commit. If something
  lands while the map is asked for, the one before stays, and all of it is asked again with the next look.
- **Whose work:** that of every repository of the project, also of one without code, such as its documentation. That one is in no map. Outside the
  map only what somebody has named belongs to a project: with `project = "KEY"` under `[work]` in the settings of the repository or of the folder
  around it (`.harness.toml`). That it lies beside one, or that a ticket of the project was once worked on there, isn't enough.
- **Where to:** Colophon takes each body by itself (`colophon project view put KEY map|ways|work|live`), and the project's page there draws it.
  As long as the program `colophon` on that machine doesn't know that call, all projects stand on one page of the workspace that is signed
  in, `project-map`, and the machine that writes the tickets publishes it. It is private, always, and after each send it is opened once
  signed out to see that it asks for the sign-in. The five newest versions stay.
- **What never goes out:** a word with a private name or a key in it. A machine without a list of private names sends nothing. On all but the one
  that sends, the last line of `harness desk graph` says which one that is.
- **What Colophon doesn't know yet** (an older server answers 404 for a kind) is said once, tried again after six hours, and holds nothing else up.
- **If it doesn't get through:** it tries again after four minutes, then later and later, and after an hour whoever leads that project hears of
  it, with why. What is about all pages at once goes to the lead of the harness. `harness desk graph` says in its last line when it went out
  last, or since when it doesn't and why.
- **If a page stands still:** once an hour the machine that sends asks Colophon what is on each page, and compares it with the project itself.
  Its map is old if the main line has something that the map lacks. Its work is old if other pieces are open than on the page, or one has moved
  since. What a page lacked is kept for the next look. If the same page still lacks something an hour later, it lies on the desk of whoever leads
  that project, once, until the page moves again. A quiet project is no fault. While nobody can read a page, what its lead has heard stays, and
  nothing new is said.

What was sent and where the parts of each map lie is kept in `views/` in the state folder. Without `places.json` there a part lies somewhere else
in the next drawing.

## Where to look

Run it where the lead of the project works. That machine has the commits of all pieces. Another one says on top which commits it doesn't
have, because it can't see whether those have landed.

What Git was asked about two commits is kept in `graph/` in the state folder of the harness. It is only there so that the same lines aren't
compared every minute, and can be deleted at any time.

`packages/harness-core/src/harness_core/work_graph.py` works it out, `project_views.py` sends it, `wish_to_live.py` adds up a ticket, and `harness_cli/graph.py` is the command.

## The page of one change

On the machine that saw the releases, in the repository, run
`python -m harness_core.change_page PROJECT COMMIT` with the Python of the harness.
Give the Colophon project key and one or more hand-in commits. It prints the HTML.
Add `--publish` to send the pages privately to the workspace. For a separate release
log use `--releases FILE` with its newest-first list `last`. Only entries marked
`is live` count.

The title is the sentence for people. A change with no sentence or with `nothing`
has no page. The comparison comes from the [hand-in](desk.md), then the [main
ways](ways.md). Each difference belongs to the smallest hand-in containing the
commit the verdict names. A writer can explain why a change cannot be shown.
If a machine is away, run the same command later to pick up its pictures.
The manual command can publish a page. Only the automatic publisher follows
later corrections and withdrawals of the pages it sent.

One site holds a project's month. Keep the generated folders under `changes/` in
the publisher's state directory with that publisher. They hold the previous pages
and their addresses. A correction to the title leaves the address alone. A second
send with the same files creates no version. A new send checks the sign-in gate.

Only pictures attached by the writer appear on the page. A pair takes precedence.
Otherwise the reviewer supplies up to four rows about the title, each with a
label and the two results.
In their absence a writer's two texts count only if neither exceeds four lines.
The page distinguishes a long comparison from a missing one. On a live ticket
the full comparison is under what was done.

Once the desk can carry reviewer rows, the machine writing the tickets checks
new releases before its regular ticket update. A project needs its own record
of a successful release. That record gives the date. The ticket writer can
identify the commit under which a hand-in landed after a squash. The first check
sets the start time. Earlier releases can still be shown by hand. A release
never waits for a page. A missing hand-in commit waits for the next check
without holding up other pages. To replace refused pictures, hand in changed
words with the new pair. Pictures alone do not start another run.

A page that passed the sign-in check has one address. It goes on the ticket’s
“Live since” line for that hand-in and in `live.before[].url` beside `says`.
Without a confirmed address the sentence stays on its own. On a title correction,
a saved example stays only if it still matches the writer's comparison and the
reviewer's rows and passes the current privacy check. For 60 days a published
page follows corrections even after another hand-in or a later refusal by a
reader. Saying `nothing` for the title takes down the page and its link.
