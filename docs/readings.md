# From "ready" to the reader and back

**A commit counts as read only if a reader of another provider has finished and has named exactly this commit in its
verdict.** Nobody has to ask, to look or to pass anything on: whoever says "ready" gets one finished call, and the verdict
comes back to them.

## As a lead

Name a reader once. Without that nobody reads anything by itself.

```sh
harness desk plan --reader '{"providerInstanceId": "codex", "model": "...", "options": {"reasoningEffort": "xhigh"}}'
harness desk plan --reader TARGET --unit ORDERS      # only this unit
harness desk plan --with LISTS --unit ORDERS         # one reader for both: whoever says "ready" for LISTS gets the call
harness desk plan --nobody --unit ORDERS             # nobody has to read it
harness desk plan                                    # what holds now
harness desk stop [UNIT ...]                         # no reader begins any more, without a name for all units
harness desk go-on [UNIT ...]                        # readers may begin again, with three new rounds
```

`TARGET` is what T3's `delegate_task` takes, with `environmentId` and `projectId` for another machine. The review policy of the
repository has to allow it.

What you see is one line for each unit: `being read by ... for 12 min, round 1 of 3`, `read: GO by ...`, or
`read: FIX by ..., 1 HIGH, round 2 of 3`. You are interrupted only if a piece gets no further.

`stop` and `go-on` also work in a shell without a thread. Then they count for all units of all leads, and only a shell lifts
what a shell has stopped. Another machine hears it with the next exchange, usually within a minute.

## As a writer

1. Commit, and [hand it in](desk.md#as-an-agent) with `harness desk say --ready` and the four sentences.
2. Send the call that comes back, as it is. The reader is your child, so T3 wakes you when it has finished.
3. **GO:** the line of your unit says it. If there is something beside it, file it, and repair today what is due today.
4. **FIX:** repair, commit, and say "ready" once more. The same reader then gets only the difference.

**Keep the owner's own sentence at the top of your `PIECE.md`.** The reader holds your piece against it.

The reader gets everything that your branch has made itself, from its first commit on. What others have made in between comes
along, because nobody can tell for sure that somebody has read it.

## What a reader answers, and in which order

- **A finished piece: "is it what the owner asked for?" comes first,** held against the owner's own sentence. The answer begins
  with one line, `IS IT THAT: yes`, or what is missing, or what it is instead. If it is "no", the reader looks for no faults
  and gives FIX with that one line. A part that is missing without a word of the writer is due the same day.
  The `Asked:` line gives the writer's quotation of the request. The reader checks it against the original order and reads
  the other three lines as the writer's claims.
- **A repair: two things.** Is each earlier point still so? And does everything that uses the repaired part still work? The
  points come as plain questions, without how grave somebody called them. One that may no longer stop the piece goes under its
  heading. The reader hunts for nothing new, and what it sees besides counts only if it may stop the piece.
- **After a "no" the next commit is no repair.** Nobody has looked for faults in the wrong thing, so it is read whole, like a
  finished piece. In a part that was missing and is newly made the reader looks for faults as well.

Whoever is asked for a reading by hand gets the same questions from a [note](memory.md#a-lesson-at-its-moment).

## What may stop a piece

The owner decided it on 26 December 2026. **Only a fault of the piece itself, and only if it would save something wrong, send
something out, or show a client what isn't theirs,** on a real day that the reader names. Nothing
else is FIX, except a piece that isn't what was asked for.

- **All else goes live and is repaired the same day.** It stands under `## SAME DAY`, also if somebody would call it HIGH. Each
  point has one form, because [a program](#what-is-due-the-same-day) brings it to its writer and into the ticket.
- **What was there before stops nothing.** Name it under [Older faults](#older-faults) with the commit the work
  began from, also in a repair and also if it stopped the piece until now. What this piece makes worse is its own.
- **Words, colours and layout** go live without a reader. The release tool of a project says from the changed files that a piece
  is only that, and never its writer. A reader who still gets such a piece says so and gives GO.
- **The verdict counts both kinds.** [What is due today](#what-is-due-the-same-day) goes into its ticket by itself. The harness collects
  [older faults](#older-faults) too. See `harness older` for their groups and any report it could not understand.

## What is due the same day

```
## SAME DAY

- LOW: 119: the badge is missing after a new sign-in · `web/bell.tsx:52` · on every new session
- GONE: 120: a late list opens slowly · `app/lists.py:74` · on Mondays
```

The weight, the number of the piece's ticket with a colon, then what, where and when. In a later reading `GONE` and the same words
say that it is repaired, also when the piece was laid anew and its commits have other numbers. From then on it goes by itself, for a
report in an answer and for one in a page that somebody names with its folder:

| When | What happens |
| --- | --- |
| At once | The writer reads it between two steps, in one line for each report. That is [the thread in whose run the commit was made](../packages/harness-core/src/harness_core/who_made.py), not whoever carried it on. |
| The writer rests or has gone on, or it could be one of several | It lies on the desk of their lead, with all the names. If nobody here made the commit, of whoever asked for the reading. |
| Within five minutes | It is a line in the open ticket of the piece. If that one is closed, in the ticket with the line that ends in its number. The program opens none: without one the lead is told. |
| `GONE` | The line is ticked. One that a person has ticked or taken out is through as well, and they may change its words. |
| At 21:00 | One line for each lead: what is still open, the oldest first, and since when it is live. Nothing if nothing is open. If nobody knows the lead, it is whoever leads in that project, and never the reader or the writer. |

- **A point is known by its number and its words.** So it doesn't matter who says `GONE`: the same reader, another one or one on
  another machine, only not whoever made it. Its line in the file may have moved. If the words are others, it comes back once
  with those that are open. What is there again in a later commit is a new point.
- **What has another form comes back to the reader once,** with the numbers of the lines, and so does a wrong `READY` line in the
  same message. A reader that has ended doesn't read it any more, so then it lies with whoever asked for the reading. After that it
  counts as read. The verdict stands all the same, and nothing of this ever holds up a piece.
- **A piece without a ticket has no number,** and "404 for an empty bill" is none either. Such a point goes the same way, only into
  no ticket. So nobody can tick it, and it is through once the lead takes the line off the desk
  (`harness desk take "due today, in no open ticket yet"`).
- The machine that writes [older faults](#older-faults) into tickets writes these lines too, because it has the list of
  private names. A point with such a name, or from a report with one, becomes a line with its weight, its number and six letters. The
  line of 21:00 has the same letters, and the words.
- What was written before this version came stays as it was.

## The verdict

A reader ends its answer with this block.

````
## Verdict
```
VERDICT 7c41e90b FIX 571691153009419ecc7b31ce8df050ac5783c07c
HIGH orders.py:12 · the sum is wrong · every order with two lines
```
````

It has one line for each fault that may stop the piece, and nothing else. Whoever names one has not said GO, whatever the word
before it is. FIX without such a line is no verdict, because nobody can repair what has no name: the same reader is asked again
about the same commit, and after two answers in a row without a verdict the lead decides.

Everything above it is for people. The brief says how each finding is written there, so that
[`harness work add`](work-tickets.md#what-was-found-harness-work-add) can take the answer as it is, saved in a file. What stands under
the two headings is counted in the same way. The brief of `harness consult` says the same.

## Who has read which commit

```sh
harness desk who-read BASE..TIP      # in the repository. Ends with 0 only if every commit has a reader's yes. Also with --json
```

A reader ends their answer with one line for each piece, also if it stands on their page:

```text
<piece> READY yes|no <every commit with all 40 characters, or BASE..TIP>
```

The look that runs anyway writes it down within about a minute, for 30 days and on every machine, and so it does with a GO or FIX from
above. **A yes that is missed costs a question, and a false one puts something live that nobody has read.** So nothing is guessed:

- **A yes counts only in an answer of one's own.** In a message to somebody it can be an order that shows what to say, and on a page
  nobody can tell whose it is. A no counts in a message too, and also if its line is wrong otherwise. Pages aren't read for either.
- **It counts for the commits that it names,** for each one in a range, and for the same change under another ID. A range has to begin
  below its end, and what was merged into it has its own reader. What was changed while it was laid is for a person. A piece that is
  named by its last commit alone leaves the others open.
- **A no ends only with a later yes of the same reader:** to the same commits, or to the same piece, word for word, if its repair lies on
  top and all that this yes names is in the version. So name the old commits again beside the new ones. Whoever passes a no on has said
  it too.
- **If a yes and a no stand against each other, a person looks.** Both are shown with their places.
- **"Read by nobody" is only said if every machine could be asked.** Otherwise it is "not known", with the machine and since when.

## Older faults

What was wrong in the version that the work began from goes under `## OLDER` in a reading.
Each fault gets a number. The piece under review can go on.

```
## OLDER

### HIGH: a cancelled order still counts in the total
Where: `app/orders.py:74` in 0123456789ab
When: an order is cancelled after the first count
```

Give the commit **the work began from**. Add `With:` and a ticket or commit when another piece has brought
the fault and has yet to go live. Give each fault its own heading, place and real example.
Without a commit the harness checks the base of the reading if it knows it, then the live line.
A file named without a folder must have a unique name in that version.

The harness reads new replies and messages from agents to other threads. On its first look it goes back one day.
The sender is the reader. A first message, a quotation, a block of code or a form with blanks gives nobody work.
When neither the named version nor the live one has that place, the list shows the thread and what was missing.

### Read the list

```sh
harness older
harness older --all
harness older --json
harness older --days 7
```

The first line counts open faults, critical ones and those past their day, and gives the age of the oldest.
Below it are the groups, who has each fault and what still waits for a mender. `--all` shows the faults of
lesser weight too. The daily counts run from 21:00 to 21:00 on the owner's clock. A fault that comes back
counts as new again. A repair counts when it is live. When the last open line closes, the lead gets
one final evening report showing zero open.

Machines share a closed group for 30 days, while a new finding at the same place can reopen it.
The whole group travels together until then, including its ticket, closed lines and history.
The machines keep their own records after they stop sending them. A fresh report made on another
machine after those 30 days takes precedence over the old closure, even if the two have the same ID.

A change of name or file keeps the same place when the lines around the fault identify it. When they do
not, the list says its place is gone. Check whether the fault is gone too. The same title at the same place
counts once, whoever says it and whatever its example. In other words both numbers stay, and the later one names
the first. Where no function is named the places must be within 40 lines of one another.

### Put related faults together

An older fault joins the group of that function, even a group closed less than 30 days ago. The rest wait
together for the project. Other groups in the same file are suggestions only. A name and a cause tell the
next reader what the group means. If the lines only happen to be near one another, begin the cause with
`none:` and explain why. In that case the 12 gravest and oldest stay and the others get their own group.

```sh
harness older group 3fa1b2c4 77b0c1d2 --new "Cancelled orders still count"
harness older group 3fa1b2c4 --to 91fce024
harness older group 91fce024 --cause "The count reads the old state" --name "Cancelled orders still count" --under EX-17
harness older group 91fce024 --cause "The count reads the old state" --explains 3fa1b2c4 77b0c1d2
harness older ticket 3fa1b2c4
harness older ticket 3fa1b2c4 EX-24
```

With `--explains` the other open faults leave this group. The answer says where each went.
Without it they stay. The ticket belongs to the group. Without a key the ticket command suggests open tickets.
Giving a key puts the fault on that ticket and remembers the choice for its group.

### Who gets a repair

If an unpublished piece caused the fault, its writer hears which piece must wait. Otherwise the first choice is
the person editing that function now, then the person who wrote those lines in the last seven days. Automatic
assignments stop at three open faults. A thread that has stopped or a child that has finished gets no new automatic work.

When the same report reaches two machines, the reader's machine assigns it first. The machine that received
a forwarded copy takes over if the reader lacks the repository. The longest it waits for an assignment is
two minutes for a critical fault and ten for a high one, from the time the copy arrived.

Once recorded, work stays with its original machine even if the connection fails. After an hour the lead
sees one line per silent machine, with its last contact and the number of open groups and separate faults.
It includes work assigned to someone there. The lead can wait or use `harness older give ID --to THREAD`.
The line clears on reconnection. A mender who already started a group that the lead has since given to
somebody else hears of the change at the next step.

The rest go to the project's menders, one group at a time. A mender's worktree must have all the repositories in
the group. A critical fault goes first, even in the middle of another repair. Then come groups with the most high
faults, oldest first. Medium and low faults included in a group stay with the group. Otherwise they wait
at their place. Whoever edits it next sees them once.

The lead can give a fault of any weight or a whole group to a particular writer. If the writer already has
three open repairs, the command mentions that and assigns the fault. A medium or low fault given by hand
gets the usual group deadline. Returning a separate one puts it back at its place in the code.
In the unsorted group, the lead for the affected file can also assign or close that individual fault.

A resting writer gets a message and a reminder before the deadline.
A helper whose turn has ended, a failed thread or one missing from the list
gets the assignment at its next step. For a missing thread, add `--at MACHINE` or write
`Who: THREAD on MACHINE` in the file. Use the machine's name or environment ID. If the thread is missing
from the open list or the machine has been silent for an hour, the command says so and keeps the assignment.
Work given by hand and the rest of the project always stay in the current conversation. Only a registered
mender starts an automatically assigned group with an empty memory. That waits until the mender's hand
assignments have no open lines left.

```sh
harness older give 91fce024 --to THREAD --until "30 Dec 14:00"
harness older give 91fce024 --until "5 Jan 16:00" "The change it needs goes out that morning"
harness older back 91fce024 "This belongs to a different mender"
```

Only the person who has the work can move the day, with a reason. A time alone means the next such time on
the owner's clock. A returned group goes to another mender and remembers who returned it. The person
named by hand keeps the group even after the deadline. Only a return, reassignment, archive or deletion
ends that assignment. If the person is unreachable for a day, the evening line names them and counts their
groups. An automatic assignment moves on after a full hour of unavailability. A silent machine alone gives
no reason to change writers.
The lead has already seen the lines in a hand assignment. A critical line that joins later alerts the lead
even if the report was written before the assignment.

### When it is due

Start a critical repair now for the next release. Its first check is due in two hours. A high fault is due at
22:00 today, or noon tomorrow if it came after 18:00. A group begun before noon is due at 22:00 today.
One begun later is due at 18:00 tomorrow. Until somebody takes it the group only has a waiting time.

Twenty minutes before the deadline the writer gets one reminder. A late individual repair goes to a mender.
For a late group the lead gets one line. If there is no mender, the lead receives the call to start one in a
worktree. A critical fault or half an hour of waiting wakes a resting lead. Another mender is needed when a
critical fault has waited over an hour or more than 24 lines have no writer.

At 21:00 the lead sees yesterday's open count, new faults, repairs, dismissals, the current open count and how
many menders are working. It also counts reports the harness could not understand. See `harness older` for
the missing information. Two days of growth in a row call for another mender.

### At the end of a repair

The first command in a mender's own thread is `harness older mender`. If you already have a group, continue
working on it. Before ending the turn, write down
outstanding tickets, dates, branches, agreements and who is waiting on the page it names. Keep that page
current and within 40 lines. Read it first. Check all the lines in the published version.
To stop taking groups, run `harness older mender --stop`. Unfinished automatic groups go back for
reassignment. Your notes, hand assignments and repairs awaiting publication stay in place.
Before coding, name the shared place, rule out another explanation and list the paths around the repair.
With several files or at least three faults, send those three lines to the lead first. If you need to rebuild
something or a decision is pending, wait for your lead's answer. Otherwise start after an answer or 30 minutes.
Move unrelated lines out. Repair the cause once and check each line again.

Hand in after five faults or about 400 changed lines, whichever comes first. For one shared cause, start with
the repair and two or three callers. Continue with the other callers while the first change is read.
Ask the reader whether the repair worked and what it broke.

The rest of the project waits together for sorting. A nearby group is only a hint. Move a line into a group
when its cause explains it. Put two or more with their own cause into a new group. Mend what stands alone
by itself. New lines here wait for a break in other work or an hour, except for a critical one.

Put `Mends: 3fa1b2c4 77b0c1d2` on a line of its own in the commit message, naming only the faults it ends.
If only your checkout has the change, record the commit by hand. In the original repository it must change
the file or an earlier name of it. In another repository of the same project it must name the fault in
`Mends:`. After a request for changes, name the replacement commit so its reading counts.

```sh
harness older mended 3fa1b2c4 --commit COMMIT
harness older no 77b0c1d2 "The cancelled order already drops out before the count"
harness older back 3fa1b2c4 "A different writer owns that change"
```

A repair closes when it is published. A dismissal closes at once. A second reader disputing it brings both
accounts to the lead. When more than 15 percent of at least 20 findings from a model were dismissed, the lead
hears that once. A mender gets the next group after the last repair has a GO, is published or has waited an hour
without a reader holding it. If the reader asked for changes, the mender keeps the conversation until the
repair passes or is published. A reminder about unfinished work also keeps the current conversation.

### Bring in an earlier reading

Run `harness older add FILE` in the repository. A file can hold the findings alone, or one group as below.
To give the group to somebody straight away, add `Who: THREAD` and optionally `Until: 30 Dec 18:00`
to the heading. The group and its assignment are saved together. If the thread cannot take it, the command
names the problem and keeps the group.
Leave out `Ticket:` when no ticket exists. Every fault in a file with a group heading belongs to the group,
including MEDIUM and LOW. In an ordinary verdict those two weights wait at the place in the code.
Reading the same file twice adds nothing. Give one repair commit in `Mended:` if it is waiting to go live.
A note in `Repair:` explains a partial repair and closes nothing. A second location in `Where:` goes in the
note of the line. The first location determines the place.

```
# Cancelled orders still count
Cause: the count reads the old state
Under: EX-17
Ticket: EX-24

### HIGH: the total includes a cancelled order
Where: `app/orders.py:74` in 0123456789ab
When: an order is cancelled after the first count
From: the first reading, line 19
```

### On the board

Each group has one ticket at Colophon. It says what the faults have in common, which agent has them and until when. Its lines are
the faults of the group, the heaviest first, and within a weight as they came. The title of a line is what goes wrong. Its note
has the place, the day on which it happens, what is known of its repair and where it was found. **A line is ticked when its repair is live, or when there was no fault**, and
its note says which. A ticket that the program has opened closes with its last line and opens again when a fault comes back.
Nobody writes there by hand, and nothing has to be switched on. A change is on the board within ten minutes.

- **The ticket opens by itself, once**, as soon as a group has an open line. It stands under the subject that `--under` names.
  Where the project asks for a subject and none is named yet, it waits under "Older faults, not looked through yet".
- **A ticket that is there already** goes on with `harness older ticket ID KEY`. What a person or a file has named always counts,
  on whichever machine it was said. Every other ticket that the group has had loses its lines then, so no fault stands on two. One
  that the program had opened is cancelled and says where they are now. A ticket has room for one group, so the command refuses one
  that belongs to another. If the program has opened it, the ticket itself says for which group. That counts also if the answer was
  lost on the way: the other group waits, and `harness older` says for what.
- **All tickets that the program has opened have the label `older-faults`,** so one link shows them. One that a person has made
  gets none.
- **What somebody else has set stays.** That includes a title, a day, an agent, words in the text, a tick or a line taken off. The program changes
  only what it has written itself, and `harness older` says where it leaves something alone. An agent that you have taken off stays
  off until the group gets another one.
- **The program moves only a ticket that is its own to the end.** It closes, cancels or opens one again only if it has opened that
  ticket itself and nobody else has moved it or touched one of its outcomes. It reads that in the history of the ticket. A history
  that lacks a change counts as touched, and so does a step whose answer was lost. An outcome that has failed is never met by the
  program. Every other ticket gets its ticks and stays where it is. Then the lead of the group reads once "All 5 faults of EX-12 are
  repaired and live. Close it." with the reason, on whichever machine they are, and `harness older` says it for as long as it is open.
- **A line with a private name or a key in its title** stands there as "a line that may not be shown" with its ID. If it stands only
  beside the title, only that part is missing. `harness older` says which rule it has met. A link to a file of one machine loses its
  target.
- **The ticket has one outcome of the program's own: every line is ticked.** When the program closes a ticket, it fulfils that one
  and those that the project gives to every ticket. The note on each names the readers who said GO to the repairs, and says of how
  many lines no reading was found. It also closes if none was found. If one of them asks for a proof or for a person's yes, the
  ticket stays open.
- **Which project a repository has** is what `.harness.toml` or `harness work config --project KEY` says there, on whichever machine
  it is. Otherwise it is the one project whose key, or every word of whose name, stands in the name of the folder. If none or
  several fit, the group has no ticket, and the list names the command. Every machine says of each of its repositories which project
  that is, or that nobody has said one. No ticket opens before a machine that has the repository has said it.

**One machine writes all tickets, and only one that has the list of private names,** because a reader's sentence can have the name
of a client in it. It writes them for the groups of all machines, and each list shows what it has to say. If no machine that has
been heard from has that list, nobody writes, and the list says so at its top. If the one that writes is silent, the
tickets wait for it, because only it knows what it has written. If Colophon doesn't answer, it tries again later, at least once an
hour, and the list says since when. After an hour the one who leads the harness hears of it, once. The same holds for a group that
waits for its ticket for so long, because a machine with its repository doesn't say which project that is.

## The days it has to hold

| Day | What happens |
| --- | --- |
| The lead names a reader after somebody has said "ready" | The writer hears it by itself between two steps, and says "ready" once more. If it rests, `harness desk plan` prints the call that wakes it |
| The lead's machine has not said who reads | The writer reads that it isn't known, and since when. "Your lead had named no reader" is only said if that machine has said so |
| "Ready" is said twice, or two threads have the same commit | One reader. As long as it wasn't started the same call comes again |
| A call was printed and never sent | The writer hears it after 5 minutes, the lead sees it on the line |
| A new commit while the reader is at the last one | It waits. After the verdict the writer hears that a newer one is ready |
| The reader ends in an error, is stopped, or gives no verdict | It counts as not read, and the writer hears why. After two in a row the lead decides |
| The reader's account is empty | The writer hears it and says "ready" once more. If a provider has room that has surely written none of it, they get the call for that one, on their own machine. The next round goes to whom is chosen then: once the first reader's provider has room again, a new one of it begins with the last verdict. A provider whose own filter has stopped a reader of this piece is left out, unless the lead has named it. Otherwise they read when there is room again, and nothing begins before. If nobody knows the time, it lies on the lead's desk as stuck |
| Who has written a piece | Every provider that has ever worked in the writer's thread, its helpers that don't only read, and each name under a commit. A helper counts with every provider that it has really worked with, and one that is called a fix or a repair writes. A model of Claude that has run at Antigravity counts as both. A commit without a name is Codex's if this very thread was on Codex when it was made. Otherwise it counts as one of Codex and of Gemini, which both sign none. If something of that can't be read, or the writer came from another machine, nobody else reads it |
| The lead names another reader after a FIX | The new one answers the first question, and then the two of a repair. It gets the points of the first reader, and the command that shows the whole piece |
| Three times FIX | The lead gets "stuck", with what is open and the proposal to split |
| The reader went on with another model | Every model that has worked on it since has to be of another provider. T3 doesn't say which run gave the answer |
| A rebase | It is another commit, so it needs a reading. The reader compares both versions |
| The writer rests, has moved, or another one goes on | Each look at the machine finds the verdict. After a move a new reader gets the old findings |
| A reader hangs | `harness desk go-on UNIT` gives it up |
| Nobody can say whether it was stopped | No reader begins: the other machines can't be read, or the lead's was silent for 30 minutes |

## Without a plan: `harness consult`

`harness consult PATH ...` writes the brief for a reader that somebody chooses themselves. It shows the change and not the
files: everything in the branch that isn't published yet, committed or not. If the branch was made on commits that aren't
published either, it begins there, and the brief says how many lie below.

- **It begins with the same first question and has the same rule for what may stop a piece,** also for `--mode evaluate`. A second opinion
  gets neither.
- **On `main` it shows only what isn't committed**, because nobody can tell there which commits are meant. `--from COMMIT`
  says it, and works on every branch.
- **24,000 characters fit in.** A file goes in whole or not at all, the critical ones first. The brief names what is missing,
  with the command that shows it.
- **A secret that stands in one of these files now stops the brief**, wherever it stands and whoever has put it there, because
  the reader reads more of the file than is shown. What somebody has accepted in the repository stops nothing. If it is only in a
  line that was removed, just that file stays out, and the brief says so.

`harness land-check --review-packet` shows the same. There is no `--from` for it.

## What it doesn't do

It starts no agent and touches no account. It ends none that works. If another reader has begun because the account of the first
was empty, the first one is closed in T3, but only if that order was the last thing that ever came to it: no other message, no matter
when, and no turn since. In doubt it stays open. Otherwise T3 would wake it
once there is room, and it would read what has been read long ago. It stays there to be read, and a message brings it back. It takes another provider only for a reader whose account is empty. It asks nobody whether a verdict is right: if you disagree with one, ask
your lead with `--word`. Text in a commit starts nothing, but a reader reads it, so a GO is a reading and no proof. A plan of
the lead says who reads, and `harness desk` can't tell a thread that only claims to be one.

Two machines that hand in the same commit in the same minute can both get a reader. Then FIX counts more than GO.

It is kept for 90 days in `~/.local/state/agent-harness/readings/`. Other machines know the last reading of each unit, and all
of the last two days. Of an older commit they say that nobody has read it, and never that somebody has. For other parts of the harness,
`readings.read_of(state, commits, now)` answers which commits were read, and `readings.stop_of(...)` whether a unit is stopped.
