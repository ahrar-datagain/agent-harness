# From "ready" to the reader and back

**A commit counts as read only if a reader of another provider has finished and has named exactly this commit in its
verdict.** Nobody has to ask, to look or to pass anything on: whoever says "ready" goes on with what is next. The reader begins by
itself, and the verdict comes back to the writer. **If that reader can't read, another one begins by itself.**

## As a lead

Here the piece's lead is its captain, or the project lead in a project without captains.
Name a reader once. Otherwise automatic reading waits and you are asked once, ten minutes after a hand-in.

```sh
harness desk plan --reader '{"providerInstanceId": "codex", "model": "...", "options": {"reasoningEffort": "xhigh"}}'
harness desk plan --reader any                       # whoever has room and has written none of it
harness desk plan --reader TARGET --unit ORDERS      # only this unit
harness desk plan --with LISTS --unit ORDERS         # one reader for both: it begins for whoever says "ready" for LISTS
harness desk plan --nobody --unit ORDERS             # nobody has to read it
harness desk plan                                    # what holds now
harness desk stop UNIT ...                           # the piece is dropped: it leaves every desk, and nobody reads it
harness desk stop                                    # no reader begins any more, for all units
harness desk go-on [UNIT ...]                        # readers may begin again, with three new rounds
```

`TARGET` is what T3's `delegate_task` takes, with `environmentId` and `projectId` for another machine. The review policy of the
repository has to allow it.

What you see is one line for each unit: `being read by ... for 12 min, round 1 of 3`, `read: GO by ...`, or
`read: FIX by ..., 1 HIGH, round 2 of 3`. You are interrupted only if a piece gets no further.
If nobody has room, the line says at what time somebody will.

`stop` and `go-on` also work in a shell without a thread. Then they count for all units of all leads, and only a shell lifts
what a shell has stopped. By its name a lead can also stop a piece of whoever they lead, or of the whole project if they lead that, and
only they lift it. That goes for the piece of a closed thread too. A piece that was dropped by its name stays dropped until its name
is said again: `stop` and `go-on` for all units leave it alone. Another machine hears it with the next exchange, usually within a minute.

## As a writer

1. Commit, and [hand it in](desk.md#as-an-agent) with `harness desk say --ready` and its five sentences.
2. Go on with what is next, or end your turn. There is nothing to send and nothing to wait for: the reader begins within a minute,
   whether you work or rest, and [another one does if it can't](#if-the-reader-cant-read). The verdict comes to you between two
   steps, and wakes you if you rest. With a GO the commit [goes onto the main line by itself](parity.md#onto-the-line).
3. **GO:** the line of your unit says it. If there is something beside it, file it, and repair today what is due today.
4. **FIX:** you read it in the conversation that you are in, whether you have gone on or rest. Only [a long one begins anew](#a-long-conversation-begins-anew)
   if you rest. Repair, commit, and say "ready" once more with the `--unit` that stands there: another name is
   another piece. The same reader then reads only what is new.
5. **A newer commit while the reader is still at the last one:** hand it in, and forget it. It is read after that by itself. If the last
   one gets a FIX, the newer one waits for the repair. Is it in there already? Then say "ready" once more.
6. **Something bars its way,** a stop, three times FIX, or that nobody has to read it: hand it in all the same. It is kept, and its
   reader begins by itself once your lead has said `go-on`, or has named a reader. You needn't say "ready" again.

**Keep the owner's own sentence at the top of your `PIECE.md`.** The reader holds your piece against it.

The reader gets everything that your branch has made itself, from its first commit on. What others have made in between comes
along, because nobody can tell for sure that somebody has read it.

## A long conversation begins anew

The owner has decided it on 28 and 29 December 2026: a short conversation goes on, a long one doesn't, and the harness decides that without a
model. It holds at two places: when a FIX wakes a writer who rests, and when a reader gets the next round. Long is more than 100,000 tokens
by T3's own number. It stays the same thread, and what was said there can still be read in it.

**What goes along:** the verdict with its findings and the commit that was read, the first order, what others have written since, the last
answer, the twelve files that were open most and the path of the record. `packet.along` puts it together.

**It goes on as it is** if T3 doesn't say how long it is, if something still runs there, or if a person has written there. A writer's also
does with the third FIX, if anybody but the harness has written since the hand-in, and if they went on with something else after it.

T3 can't be told to send only if nothing has changed. So what somebody writes there in the second between the look and the message stands in
the thread, but not in the new conversation.

## If the reader can't read

One program looks at every hand-in that has no reader at work, every ten seconds if something is due. It asks which provider has room,
on whichever machine, and begins one there: the first one, the same one after a repair, and another one if it can't. Its writer needn't
be awake. In T3 the reader stands beside its writer and not below it, and is closed once the verdict has arrived. If the piece is in the
repository of another project than its writer's thread, the reader begins in that other project.

| What happened | When another one begins |
| --- | --- |
| Its account is empty | at once |
| It ended with an error, or its machine refused it | at once. The same provider there is then asked again ever less often |
| Its turn doesn't begin | after a minute |
| It ended without a verdict | at once the same one is asked for it, because it has read all of it. After the second time the lead decides |
| Its machine is gone: no answer, and not heard of for 10 minutes | then |
| The reader that was named is of the provider that has written it | another one begins right away |
| Nobody has room | at the time that the hand-in names, and it is tried again every 5 minutes at the latest. The desk also says who isn't asked and why, for example because a helper of the writer worked with that provider. A lead who rests is woken for it after an hour |
| Somebody has stopped it, or has stopped its unit | never by itself. After `go-on` it is another one, and also if its lead has given up one that hung |
| **It is at work, and its text comes late** | **never.** Its own machine is asked whether its turn has begun |

- **One verdict counts.** The first reader keeps the piece until the turn of the new one has really begun. Then the piece goes over in a
  single write. A verdict that was there before counts, one that comes after it doesn't. The first one is stopped with the reason, and T3
  doesn't let it go on later either. If nobody has begun in its place, the word of one that waited for its account still counts, for a week.
- **The new one has never written any of it,** has everything that the first one had, and the findings of the round before. If somebody
  may have written it and nobody can say for sure, for example after a move, only a reader that the lead has named reads it.
- **Its verdict is written down by itself,** and its writer reads where the whole answer stands. A writer who rests is woken for it, also a
  helper that has finished, and a thread that T3 itself has put to rest. Whoever was settled by hand reads it on the desk.
- **What a reader has just said counts,** also if its lead says `go-on` in the same moment. Only one that has said nothing is given up,
  and its verdict still counts until the next one has begun.
- **Its writer and their lead read one line:** who reads now, and why it isn't the first one.
- **After two readers in a row without a verdict the lead decides,** as before. An empty account doesn't count as one.

### How long they wait

```sh
harness readings              # the last 7 days against the 7 before, on all machines: how many, how long until a reader began, and why they waited
harness readings --days 1     # also with --json
```

It names every hand-in of which no reader is known. If somebody was asked by hand, only the time of their answer is known.

## What a reader does, and in which order

1. **"Is it what was asked for?"** comes first, held against the sentence of whoever asked. The answer begins with one line, `IS IT THAT: yes`, or
   what is missing, or what it is instead. If it is "no", the reader stops there, and the next commit is no repair but a new piece.
2. **They use it.** [`harness ways try BASE..TIP`](ways.md#both-versions-to-use-by-hand) lays out both versions with a copy of what is really there. They
   do what people do with it: on what the version before has left, twice in a row, from another machine, on a full list, while others work there.
3. **They write down only what is real:** who loses what, where, what they had to make for it (`MADE:` a file, a setting, an edit, a name, a moment,
   or nothing), and one of four words with its evidence. All else is left out, and a finding without such a word stops nothing and gets no line in a
   ticket. Its reader is asked about it once. The same goes for `SEEN` if something was made for it, and for `HERE` without its two numbers.

   | Word | What it says |
   | --- | --- |
   | `SEEN` | It went wrong in everyday use, on what is really there. Nothing was made for it |
   | `HERE 3 of 120` | What was made for it is there without the reader too, 3 times in 120. They count the file, edit or moment that they made, and not what it would harm. That the code or a document provides for it is no proof |
   | `FOR GOOD` | It can't be undone: money or a message is out, work is lost, somebody sees what isn't theirs. What people here really do leads there, and a failure on the way has happened here before |
   | `GROWS` | It piles up here, and with ten times what lies there today it takes far longer, breaks or leaves something out. Both counts |

   Of what can be undone, only what comes up here is written down. Otherwise one made-up case becomes the proof of the next: it gets code, and the
   next reader reads there that such a case exists. They count in this project and in the try-out, and look into no other one. Whoever reads for one
   client has nothing to do with another.

4. **They name what is too much:** a case that nobody asked for and no record shows, or a second way for the same. It stands under `## TOO MUCH` with
   the place where they looked for it, and goes out again the same day like everything that is due then.

**Whoever repairs does the steps of a finding first.** What doesn't happen here gets no code: the writer says what they counted in `--not-done`, and
the reader decides. If that is all that was found, their lead hears it with `--word`.

**After a repair** the reader does the steps of each earlier finding again: it is gone, still there, or not real here. Then they use what the repair
has changed. The commits that no reader of this piece has had are named one by one. What in them is no repair is read like a finished piece.

Until ten of these readings have been looked at, only this repository and Colophon have this order. The others, and whoever is asked with
[`harness consult`](#without-a-plan-harness-consult), have the one from before, in which each finding names a day and has a weight down to LOW.

### How it was tried

On 29 December 2026 thirteen pieces that had been read before were read once more, by Codex and by Gemini, with the code and the lists of their own
day. Every finding was judged by its steps: does it happen with what is really there?

| | The order before | This one |
| --- | --- | --- |
| Five that had a yes and broke something afterwards | seen in one, as due the same day | seen in all five, in four of them by both |
| Five that had come back 43 times | 6 h 17 min of reading | 7 of 10 readers say yes at once. The other three name a real fault that all 43 had let through |
| Three whose no was right | no | no for two of them, by both. The third goes live, and both name its fault as due the same day |
| Made up | 38 of 69 findings: Codex 26 of 34, Gemini 12 of 28, Claude none of 7 | Codex 8 of 85, Gemini 23 of 116 |
| One reading | 9 min | Codex 9 min, Gemini 20 min |

The findings of both are judged by one rule. For the order before it is the last reading of each of the same thirteen commits, for this one all 52
readings of the trial. What couldn't be settled of the older ones counts as real.

The text changed while it was tried, because of made-up findings that had come through:

- The proof was that a document provides for a case that nobody here has. So real ones are counted.
- What was counted was what it would harm, or what is only half like it: 361 of 363 files, but never the moment that it takes. So what was made is
  counted, with all that it takes.
- `SEEN` stood there for something that the reader had built. So each finding says what was made for it.
- "Count what is really here" was read as everything on the machine. So a reader looks into no other project.

Once it was too strict. A reader who had named grave faults in a piece named none of them any more, because everything had to have happened already.
What can't be undone needs only the steps that lead there.

## What may stop a piece

The owner decided it on 26 December 2026. **Only a real fault of the piece itself, and only if it would save something wrong, send something out, or
show a client what isn't theirs.** That is HIGH. Nothing else is FIX, except a piece that isn't what was asked for.

- **All else is MEDIUM, goes live and is repaired the same day.** Each point has one form, because [a program](#what-is-due-the-same-day) brings it to
  its writer and into the ticket.
- **What was there before stops nothing,** however grave. It stands under [`## OLDER`](#known-faults).
- **Words, colours and layout** go live without a reader. The release tool of a project says from the changed files that a piece is only that, and
  never its writer.

## What is due the same day

```
## SAME DAY

- MEDIUM: whoever signs in again misses the badge · `web/bell.tsx:52` · MADE: nothing · SEEN: signed out and in, the badge was gone until a reload

## TOO MUCH

- MEDIUM: a sign-in without a name · `web/bell.tsx:60-71` · 0 of 4,210 sessions
```

The weight, then who loses what, where, and how it is real. Each point becomes [a line in the ticket of the
piece](#known-faults) within a minute or two, and whoever works there reads it once. If that ticket is closed or has no number, the point goes the way of
an older fault. [What closes it](#when-a-line-is-over) is the commit that names it. Of `## TOO MUCH` only what a reader of the harness says becomes a
line. The places there are lines of the commit that was read, and of anybody else's answer nobody knows which one that was.

What nobody can take out of a report comes back to its reader once, and so does a `READY` line in another form. If the reader has ended,
it lies for a week with whoever leads the project in which they have read: whose answer or page it is, of when, and the line itself. The
verdict stands all the same, and nothing of this ever holds up a piece.

## The verdict

A reader ends its answer with this block.

````
## Verdict
```
VERDICT 7c41e90b FIX 571691153009419ecc7b31ce8df050ac5783c07c
HIGH orders.py:12 · a buyer pays too much · MADE: nothing · SEEN: ordered two things, the sum had the first one twice
```
````

It has one line for each fault that may stop the piece, and nothing else. Whoever names one has not said GO, whatever the word
before it is. FIX without such a line is no verdict, because nobody can repair what has no name: the same reader is asked again
about the same commit, and after two answers in a row without a verdict the lead decides.

Everything above it is for people. The brief says how each finding is written there, so that
[`harness work add`](work-tickets.md#what-was-found-harness-work-add) can take the answer as it is, saved in a file. What stands under
the other headings is counted in the same way.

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
- **Only a verdict of a reader whom the harness has asked lets a commit in,** onto the main line and out. There it is known that somebody of another
  provider has read it. This command also shows the lines that anybody can write.
  Where `[live]` names a `line`, only a no from a reader the harness asked counts against the exact commit they refused.
- **A no ends only with a later yes from its reader or the replacement who got its points.** The replacement's GO counts,
  and so does what they write by hand from that GO onward. The yes must name the refused commit or a repair on top of it
  with exactly the same piece name. Everything the yes names must be in this version, even when the original reader
  answers. To approve just one commit, name just that commit. Whoever passes a no on has said it too.
- **If a yes and a no stand against each other, a person looks.** Both are shown with their places.
- **"Read by nobody" is only said if every machine could be asked.** Otherwise it is "not known", with the machine and since when.

## Known faults

**A known fault stands as a line in the ticket of its group, and nowhere else.** Open the ticket, and you see how grave each one is, where it
is, on which day it happens, who found it, and what became of it. Nobody writes there by hand, no agent keeps a list of their own, and no
model has a part in it.

A reader names what was there before the work under its own heading, in the same form. HIGH is what would stop a new piece:

```
## OLDER

- HIGH: a cancelled order still counts in the total · `app/orders.py:74` · MADE: an order cancelled after the first count · HERE 12 of 4,100: so many were cancelled then
```

The version in which they saw it is the one from which the piece began. In a file the form with a heading and the lines `Where:`, `When:` and `With:`
is understood as well. A place that nobody finds in Git loses no fault: the line has it as the reader wrote it.
Below a "None." only a point with a weight counts: what else stands there was looked at and is in order.

### What happens by itself

| When | What |
| --- | --- |
| Within a minute or two | It is a line in a ticket. Of all machines one writes them, one after the other, so two readers in the same minute are no clash. A report on a page counts too, also if only the last message names it with its folder. |
| It is there already | Nobody gets a second line. Two reports are one fault if they are about the same function, or about lines near each other where there is none, and three quarters of the words of the shorter one stand in the other. The line notes the second number too, and counts as grave as the graver of the two. |
| Somebody opens the file | They read its known faults once, before they change it, with the ticket. |
| It is new | One of those who work on the ticket hears of it: who changes most of the files that the report names, at least half of them. If there is none, all of them hear it, and whoever has written the file takes it. What somebody brings with `harness older add` they give out themselves, and the program tells nobody. |
| Somebody works on the ticket | Its faults are theirs, and they read once what comes in later. |
| Nobody works on a ticket with a CRITICAL or a HIGH | The [project lead](desk.md#as-a-lead) forwards the tickets to their captains. Each captain assigns one writer per ticket. Without captains the lead assigns them. |
| A live commit names it | [The line gets its tick](#when-a-line-is-over), whoever has made that commit. |
| All lines have their tick | The ticket closes. One that asks for a person or a proof doesn't. |

**Into which ticket:** the one with an open line about the same function. On 231 faults that people had put together by hand that was right
for 37 of 45. What fits nowhere goes into "Known faults that nobody has sorted yet", with 25 open lines at most in each. Whoever takes such a
ticket looks there first for what has one cause.

**A fault that was there before stops nothing.** All faults with one cause at one place go to one agent, in one ticket.

### When a line is over

**A commit on the live line names its number,** on a line of its own in its message, with a space between several. Words can follow behind them:

```
Mends: 3fa1b2c4 77b0c1d2
```

**Or somebody says why it is no fault.** Nothing else closes a line, and the program never opens one again. [What is live](#when-a-repair-is-live)
is asked at one place, and a commit that was taken back there names nothing.

- **The repair is in, and its commit doesn't name the fault:** `git commit --allow-empty -m "..."` with that line does it as well.
- **It comes back:** then it is a new line with a number of its own, because the old one is used up. The same words about the same version, or
  without one, are only the old report once more.
- **Is there a repair that isn't live yet?** `harness older 3fa1b2c4` looks for a commit on this machine that names it. Nobody watches that.

```sh
harness older                                   # the tickets with open faults, the gravest first, and who works on each
harness older EX-24                             # its open lines, with their numbers
harness older no 77b0c1d2 "The cancelled order already drops out before the count"       # no fault, for everybody
harness older group 3fa1b2c4 77b0c1d2 --new "Cancelled orders still count" --cause "The count reads the old state"
harness older group 3fa1b2c4 --to EX-24         # into a ticket that is there
harness older add FILE                          # a report that no reader has said here
harness older rule RULE.yml                     # whether a rule would have seen what your last commit repairs
```

A file for `add` can hold the findings alone, or one group: `# NAME` at the top, with `Cause:` and `Ticket:` below it.

You may rename a line, write below its note, tick it, open it again or take it off, and that stays: a commit ticks a line that you have
opened again no second time. If a new name leaves out how grave it is, the note keeps that. If you write it before the new name, that counts.

### When a repair is live

`running.py` is the one place that says whether a commit runs. The tick of a line, "Live" on a ticket and the mark on the desk all ask it.
**It has three answers: yes, no, and "it can't be seen from here".** The third one writes nothing and overrules nobody. Then what another machine has seen
counts, and after that what was known last. A yes or a no from whoever can look goes before both. A repository that never had the commit can't see it either: a ticket often has work in several,
and then the one that has it answers. If two machines have looked, the later look is right: one from which something was
brought out only once knows no more than that.

| The project | A commit is live |
| --- | --- |
| says [how to see what runs](live.md) | once a version that has it was seen running and stayed. On the main line it only waits. A machine that brings nothing out can't see what runs, and leaves it to those that do |
| says nothing of it | as soon as it stands on the live line of the repository |
| either way | nobody can say it while its repository or the commit isn't here. Then everything stays as it is |
| either way | not any more once a later commit there says `This reverts commit …`, with the whole number or its first characters. Of a merge everything goes that came in with it, and of a commit that has put several pieces together anew each piece whose lines it had |

### Where it lies, and what if something is missing

- **A machine keeps only what isn't on a ticket yet,** in `older/words.sqlite3`. The one that writes keeps a copy of the lines so that it needn't read
  them each time. If that is lost, it reads the tickets.
- **Colophon doesn't answer:** the words wait and are tried again. After an hour whoever leads the project hears of it.
- **The project has no tickets in Colophon:** its faults stay on the machines, and `harness older` shows them on each one. Whoever opens the file
  reads them all the same. A day after it is over, a fault is gone from there.
- **A private name or a key** never goes out: that sentence is left out and the line says so.
  The name of a repository that is private goes out as "a repository" with six characters of its number, and that of a reader as "a reader with a private name".
  That is asked each time. A name that is put on the list of private names later also goes from the open lines that have it.
- **Who writes:** one machine that has the list of private names. It goes on for as long as the others hear it. If it sleeps, another one takes over after a
  quarter of an hour. Each turn has a number, and the highest one counts. So a machine that wakes up doesn't take the work back, and if its turn comes again it first reads
  all tickets anew. If several could write, the one that hears less than half of all machines stops after ten minutes, so two halves that are cut off from each other never write both.
  A machine that can't know whose turn it is writes nothing and changes nothing: one that was set up just now beside others, or that can't read what another one has said.
- **Machines with different versions of the harness:** the version before 27 December 2026 asks nobody and writes if it comes first by name. As long as it is heard, all others leave it to
  that one. A word that only a newer version knows waits until the one that writes has it. Colophon refuses whoever has read an older state of a ticket, so nothing is written over.

## The days it has to hold

| Day | What happens |
| --- | --- |
| The lead names a reader after somebody has said "ready" | It begins by itself within 5 minutes, whether its writer works or rests. After a day it can take an hour |
| The lead has named nobody | They are asked once whether it needs a reader. Whether it does can't be seen from here: of 40 such hand-ins 6 needed one, and the others were read by hand, only layout, or parts of something bigger |
| The lead's machine has not said who reads | The writer reads that it isn't known, and since when. "Your lead had named no reader" is only said if that machine has said so |
| "Ready" is said twice | One reader |
| Two threads hand in the same commit, or one does for two units | One reader, for whoever got it first, and its verdict counts for both. The other one waits, reads in one line whose reading it was, and gets a reader of their own if that one ends without a verdict. What a lead says of one unit never ends the reader of the other |
| A writer still has a call to send, from the version before | Once they send it, it counts. If they don't, a reader begins after a minute and a half |
| A new commit while the reader is at the last one | It waits, and is read by itself after a GO. After a FIX it waits for the repair, because the fault is still in it |
| The reader ends in an error or gives no verdict | It counts as not read, and the writer hears why. After an error another one begins, and without a verdict the same one is asked for it. After two in a row the lead decides |
| The reader is stopped by a person or an agent | It counts as not read, and nobody begins in its place until its writer says "ready" once more or its lead `go-on` |
| Its lead says `stop` or `--nobody`, or puts the piece out, while a reader reads or is about to begin | It ends within a minute, and nobody begins. The writer hears it |
| The reader's account is empty | Another one begins that has surely written none of it. A provider that has failed at a commit, also by its own filter, isn't asked again for that one unless the lead names it after that. The next commit it may read. If T3 lets the first one go on before anybody has begun, its verdict counts. If nobody has begun for an hour, it lies on the lead's desk as stuck |
| Two begin at the same moment, or the answer to a start is lost | The same order goes out again and begins no second one. A reader that begins after somebody else was asked is told that it is over |
| The machine of the writer is off | Nobody begins until it is back. Its hand-ins lie there |
| Who has written a piece | Every provider that has ever worked in the writer's thread, its helpers that don't only read, and each name under a commit. A helper counts with every provider that it has really worked with, and one that is called a fix or a repair writes. A model of Claude that has run at Antigravity counts as both. A commit without a name is Codex's if this very thread was on Codex when it was made. Otherwise it counts as one of Codex and of Gemini, which both sign none. If something of that can't be read, or the writer came from another machine, nobody else reads it |
| The lead names another reader after a FIX | The new one answers the first question, and then the two of a repair. It gets the points of the first reader, and the command that shows the whole piece |
| Three times FIX | The lead gets "stuck", with what is open and the proposal to split. What is handed in then waits, and is read by itself after `go-on` |
| The reader went on with another model | Every model that has worked on it since has to be of another provider. T3 doesn't say which run gave the answer |
| A rebase | It is another commit, so it needs a reading. The reader compares both versions |
| The writer rests, has moved, or another one goes on | Each look at the machine finds the verdict. After a move the same reader goes on with it |
| A reader hangs, though its turn has begun | `harness desk go-on UNIT` gives it up. Another one begins by itself, and then the first one is ended |
| Nobody can say whether it was stopped | No reader begins: the other machines can't be read, or the lead's was silent for 30 minutes |

## Without a plan: `harness consult`

`harness consult PATH ...` writes the brief for a reader that somebody chooses themselves. It shows the change and not the
files: everything in the branch that isn't published yet, committed or not. If the branch was made on commits that aren't
published either, it begins there, and the brief says how many lie below.

- **It begins with the same first question and has the same rule for what may stop a piece.** A second opinion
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

It touches no account. It starts readers and nobody else, and ends only one whose place another one has taken, if this very order was the last
thing that came to it. That one stays there to be read. A hand-in without a commit gets no reader, because nobody can say what it is. It asks nobody whether a verdict is right: if you disagree with one, ask
your lead with `--word`. Text in a commit starts nothing, but a reader reads it, so a GO is a reading and no proof. A plan of
the lead says who reads, and `harness desk` can't tell a thread that only claims to be one.

Two machines that hand in the same commit in the same minute can both get a reader. Then FIX counts more than GO.

It is kept for 90 days in `~/.local/state/agent-harness/readings/`. Other machines know the last reading of each unit, and all
of the last two days. Of an older commit they say that nobody has read it, and never that somebody has. For other parts of the harness,
`readings.read_of(state, commits, now)` answers which commits were read, and `readings.stop_of(...)` whether a unit is stopped.
