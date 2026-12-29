# The desk of a lead

**One line for each unit, and only three things interrupt.** On 25 December 2026 a lead got 36 messages from agents in an
hour, one every 100 seconds. 5 of them had to come at once, and 10 were out of date within 45 minutes, because the same
sender wrote again about the same unit. A message has to be read when it comes. A line only says what holds now.

**For a writer, “your lead” means the captain of your subject when one is assigned.** That captain answers questions,
receives hand-ins, names independent readers and decides how a stopped writer goes on. The project lead delegates the
subject, hears from its captain and handles escalations. The machines exchange these relationships with
[who works where](neighbours.md).

The project lead declares the project once with `harness desk take-over project`. Give a thread under that desk the
title `CAPTAIN · Orders · dispatch (EX-7)`. Its writers normally start there. If the project lead starts one directly,
`WRITER · Orders · print labels` identifies the subject before the writer speaks. An exact heading like
`Orders · print labels` also works. A normal title like `EX-7 · print labels` can use the ticket when the project's
current assignments identify one captain for it. A captain can cover several tickets. Each ticket in a heading
such as `(EX-7, 8)` counts alongside the captain's own work record. A title that merely mentions orders gives no one the work.

The first ordinary report, question or hand-in records the assignment on the same desk. A missing, stale or ambiguous
match leaves the work with its existing lead. If two captains share a subject name or ticket, a failed turn,
a held queue, a finished task or a silent machine does not give the other captain sole responsibility.
If a thread moves directly under a project lead and its subject is missing from the lists, the lead keeps new
work in the affected repositories until the destination confirms who arrived. Existing assignments still apply.
To settle a doubt, the captain can take the writer by ID with
`harness desk mine ID --yes`, or the writer can name the captain in a report with `--to THREAD` and, if needed,
`--at MACHINE`. An explicitly addressed question goes only to that recipient. Moving a thread keeps the assignment.
Starting or stopping a [ticket](ticket-starts.md) and consenting to its plan remain decisions for the person or project lead.

## As an agent

```sh
harness desk say "The list loads in 0.2 s"                        # a report, which waits for a break
harness desk say "The list loads at once" --ready \
  --asked "Open the list within one second." \
  --seen "The list opened in 0.2 s in the review copy at 10:30." \
  --not-done "Nothing." --different "Nothing." \
  --people "The list of orders is there at once."
harness desk say --before old.txt --now new.txt                   # what people see of the change, added to the last hand-in
harness desk say --word "May the old list go?" --until-then "I leave it in"
harness desk say --stuck "The test server is gone"
harness desk say --dont "Don't release before the walk is through"
harness desk close ID                                             # it is answered, or no longer holds
harness desk                                                      # what your lead has from you, and whether it was read
```

- **A newer line takes the place of the last one of the same unit.** The unit is the name in front of your thread's title.
  `--unit NAME` names another one. The branch and its commit come from the folder you are in.
- **A hand-in has five sentences.** With `--asked`, give the request in the words of whoever made it, or say nobody asked
  and explain why. With `--seen`, say what you used, where, when, and what came out. You can include a picture path as text.
  With `--not-done`, say what the order asked for that is still missing. With `--different`, say what you did otherwise and
  why. With `--people`, say what is new for somebody who uses it, in words that they use themselves, or `nothing` if they notice
  nothing. Write `nothing` where it applies. If an answer is missing, the command prints the same call with the gaps to fill.
  If a file of the piece was changed after the time in `--seen`, the desk says so. The hand-in counts all the same.
  `--unchecked` is another name for `--not-done`. A hand-in from an older machine can still show only what was unchecked.
- **Show the change, if it is no screen:** you use it once anyway, so keep what came out before and what comes out now, each in a
  file, and hand in both with `--before FILE --now FILE`. For what is new say `--before nothing`. The first 12 rows go along, each up to 100
  letters, and you hear what was left out. A row with a password, a private name or somebody's home folder is refused. You can add
  them afterwards, alone, and they go to the last commit handed in. With a report, which hands in nothing, they are refused. Without them the change goes live all the same, and the
  command says how to add them unless you changed `ways/` or people notice nothing. Pictures of a screen go in with
  [`harness ui attach --before`](walks.md). If you can't show the change, give the reason for its page with
  `--before "nothing: WHY"` without `--now`, with the hand-in or afterwards.
- **The sentence for people and both outputs belong to the commit** and not to the line, so the next hand-in of the unit takes nothing away.
  They are kept for 14 days, reach every machine with [the commits handed in](board.md), and stand below the
  hand-in in `harness desk`. An older harness doesn't show them, and a hand-in from one has none.
- **If you hand in with your last message,** end it with `Asked:`, `Seen:`, `Not done:`, `Different from the order:` and
  `For people:`.
  Whoever gets a first order that lacks this form hears of it [with the order](memory.md#a-lesson-at-its-moment). An order to
  review or to research keeps its own form.
- **What can't wait stays open,** whatever line follows: the lead's *word*, that you are *stuck*, and a *don't*, because
  something the lead relies on is wrong or must not happen yet. Say it with a line in one call, or alone.
- **A don't about a piece that is dropped or wrong** names it with `--unit`, and its thread with `--to`:
  `harness desk say --dont "ORDERS is dropped, don't build on it" --unit ORDERS --to THREAD`. Writers whose branches have
  commits of that piece read it once between two steps, even after a rebase. Say it while the thread is still open so
  the harness knows whose commits they are. A captain's hold addressed to their writer stays with the captain when
  the writer settles. It still blocks automatic landing. The project lead hears it when the captain addresses it to them.
- **With `--word` say what you do until then,** and do it. Wait only if it can't be undone.
- Only a question, being stuck or a don't calls for a message to your lead. Send the call the desk prints. Its ID tells the
  desk that the message arrived. A report stays on the desk. When you hand in, say `--ready` once and leave delivery to the
  desk. [Its reader begins by itself](readings.md#as-a-writer), and you go on with what is next.
- `--people "..."` also works before you hand in: what the piece is good for, in plain words, for [the project page](board.md).
- 300 letters at most (`--help` has the limit of each part, and a refusal names all that is too long at once, with its count). What needs
  more goes into a file, `--file PATH`. A line goes to all your machines, so one that looks
  like a password is refused.
  An answer takes no file: what needs more than 300 letters there goes to them as a message, and the call is printed.
- To name your lead once or change leads, use `--to THREAD` in a report. Add `--at MACHINE` for another machine, with its name or its ID.
  A shared repository counts even if project names differ. You can also return to a former lead, including whoever
  started you in another project or took over that desk. Each previous lead hears once when responsibility changes.
  If both sides have known repositories and none match, matching project titles do not establish a relationship.
  A report to a confirmed subject captain names them as your lead even if you are their first writer.
  Between writers who started under the same lead and have no writers of their own, a report is an answer.
  To change leads, hand in with `--ready --to THREAD` or have the other writer take the work with `harness desk mine`.
- An addressed question or warning stays with its recipient, even when they used to lead you. A report to one of
  your writers, including those several levels below you, or to another project is for that recipient alone.
  It lies on their desk as "ORDERS (note)", beside what you have said of ORDERS itself, and neither replaces the other.
  In JSON, `names_lead` says whether a report with `--to` named your lead.
- For an earlier report the harness checks the original recipient's project, even after they close their thread.
  A handover transfers their desk. It cannot turn a note from another project into an assignment. If the project
  cannot be confirmed, the CLI warns you and keeps your last known lead. A reply from the new desk cannot reverse
  that relationship. The list carries the project and repository names still needed for this check. This gives
  nobody permission to wake a closed thread.

## All the units of a project

`harness desk units` shows the latest line of each unit, newest first. Each line gives the state, the writer's words,
the branch, the full commit ID and how long ago the writer spoke. What is over isn't there: what is live, dealt with or stopped, and a report
that was read and whose writer is gone or at something else. The last line counts those. `--all` shows them too, with what became of
them. Anyone can look without marking a line as read.

The command uses the repositories of your thread or, at a shell, of your folder. With
`harness desk units "Project title"` it uses all the repositories known under that title. A writer who shares
one of them appears even if the project has a different title on their machine. If the writer has left the list of
threads, the lead's repositories count. Where either side has no repository, the titles have to match.
Add `--json` for the time and fields separately, including the number hidden. The list uses the same exchange as the desk.

## As a lead

```sh
harness desk                      # what lies there: first what is open, then the lines
harness desk answer ID "Yes"      # whoever asked reads it at their next step, or gets a message if they rest
harness desk take UNIT ...        # dealt with. The next line of that unit comes back by itself
harness desk take-over project    # you lead all of this project: said once
harness desk take-over THREAD     # you lead in the place of that thread now
harness desk mine                 # preview the writers you could take over
harness desk mine --yes           # take responsibility for the selected writers
harness desk mine ID --yes        # also of one whose thread is closed, if something of it still lies on a desk
```

**You put a piece off?** Say it to its agent: `harness desk say "Rests until Monday: the client sends the file then" --unit NAME --to THREAD`. It wakes nobody. The agent reads it when it goes on, and until then
[it stands on the ticket](work-tickets.md#what-happens-shows-on-the-ticket-by-itself), so nobody takes the piece for forgotten.

**You drop a piece?** `harness desk stop NAME ...`, once. It leaves every desk, the list and [the page](graph.md), its questions go with it, and no
reader begins for it. A lead can also drop a piece of whoever they lead, and a person any piece at a shell. `harness desk go-on NAME` takes
it back, and nothing else does. What is handed in under that name later lies on the desk again, but gets a reader only after `go-on`.

**The desk clears itself.** It holds what is still true and what you can do something about. What is over goes without a word, and
`harness desk units --all` still has the latest of every piece. One place decides it for every page: `World.open` and `World.dealt` in
`harness_core/desk.py`.

| What | It goes |
| --- | --- |
| A report | Once you were shown it |
| What is ready | Once it is on the main line, once you have taken it, or once you have stopped the piece by name |
| A question, a "stuck", a "don't" | Once you answer it, it is taken back, or the piece is on the main line. A "don't" about the hand-in itself stays |
| What a program has said | Once its question has another answer: a reader has begun, the thread goes on, a newer version is live, every machine has switched its account |

Nothing goes because it is old. In doubt it stays. On 29 December 2026 one desk had 42 open notices and 170 lines, and only seven of the
notices were still true.

**A hand-in is on the main line** as it is or as the same change under another number. Where the harness [brings it there](parity.md#onto-the-line), it has
noted as which commit, also for a pull request that was squashed. Only in a project without such a line, or if it was handed in before the project had one, it is compared, because somebody can have put
it together anew. Then at least half the lines that were new with each of its commits stand there, each counted once, or stood there when the commit came in under its
old name. What the file had before proves nothing. That stays a guess: a piece that has the same few lines again and
again can count as there although they differ. It came up in none of 1,380 commits (29 December 2026). It stays if a commit adds nothing that can be looked for, if a small one isn't there whole, or if
all of it is less than ten lines. `harness desk units --all` says what became of it: `went live by itself`, `is on the main line` if it doesn't [run yet](readings.md#when-a-repair-is-live), or `was taken back`. Only a
machine that can see what runs says that it is live, and none that can't takes that back.

What goes [onto the main line by itself](parity.md#onto-the-line) with its yes leaves the desk with that. Otherwise you have to have read the hand-in first if its
commit can be somebody else's. It is their own only if T3 has this folder for their thread
alone, if they began before it was made there, and if nobody else has handed in the same one before. A hand-in without a new commit says
something else, perhaps that the commit was forgotten, so it stays until you take it.

Between two steps you read by yourself what is new:

| What | When |
| --- | --- |
| A question, somebody who is stuck, a don't | At once, as a message. If none came within a minute, at your next step |
| What is ready | At the next step. If you rest with an unread hand-in, your machine wakes you once. Where pieces go [onto the main line by themselves](parity.md#onto-the-line): only what wasn't done or is different from the order, once, in one line at your next step. All of it only once nothing has moved it for an hour, with what holds it up |
| Reports | At the beginning of a turn, and then every 10 minutes at most |

A line is short there: what is ready, how it was read, and what is missing or different. What was asked for and seen stands in
`harness desk`. What doesn't fit comes at the next step. A turn begins with ten lines at most, the gravest first, and the number of the
others.

**An answer comes by itself,** also to an agent that rests, so send nothing after `harness desk answer` or `harness desk go-on`. They print
the call for a message only if the harness can't wake that agent itself, because its machine can't say how it is or its last turn ended with
an error. If somebody has closed or stopped it, or if it waits for a person, there is none. If you answer with an ordinary message, whoever
asked is reminded once to close it.

**The number of a question works as soon as its message is with you.** T3 brings a message to another machine at once, and the desk follows when the machines meet, which takes minutes while one of
them is busy. A number that isn't on the desk yet is looked up in the messages that agents have sent you within a day. The first one that names it counts, and T3 says who has sent it.

**`harness run --on` and `harness handed run --on` name an open don't and go on.**
Nothing is blocked. If it can't be read whether there is one, they say that. It doesn't have to be your own desk: they name
what lies with you or with a lead above you, and what anybody has said who works in the same repository. So whoever puts
versions together hears it too, and a person at a shell. The project lead skips holds between a captain and their writers.

**Whoever leads a whole project says so once:** `harness desk take-over project`, in their own thread. What is about the project and
nobody's own piece comes to them then, from every machine, and wakes nobody else: known faults, tickets that nothing reaches, what
went live, messages that nobody reads, forgotten programs. A project is its repositories, so it is the same one on every machine,
whatever T3 calls it there. If two say it, the last word counts, and the desk of the one before stays theirs. `harness desk` says at its
end who leads all of it, and at a shell who leads which project.

**It is never worked out.** From 17 to 27 December 2026 no sign was right on every day in two projects: whom the person writes to was
wrong on 4 of 11 days, who has begun the most helpers on 7, and the most open work on a desk named the lead of a part. So as long as
nobody has said it, or that one is settled, stopped or done, the line lies with whoever leads the harness and says why. It moves
by itself to whoever says it later. Whoever leads others in a project of which nobody has said it is asked for it at the beginning.
The harness is a project like any other. If nobody leads it, its lines wait, and a person sees them with `harness desk` at a shell.

**When the lead changes, the new one runs `harness desk take-over THREAD` once,** with the ID of the one before, and
`--at MACHINE` if that was elsewhere. All that lies there is theirs then, and whatever agents say to the old lead comes to
them, and the whole project if the old lead led it. The old lead sees in `harness desk` who leads now, and takes it back in the same way.

**To take over part of a desk, run `harness desk mine`.** It suggests open writers you wrote to at least three times in
the last two days. It lists less frequent contacts, likely readers and leads separately. You get a daily reminder
at five suggestions.

- Without names, `--yes` takes the suggested writers. With title words, it takes eligible writers whose titles contain
  any of those words, even if you wrote less often. Both selections require a shared repository or project.
  `harness desk mine ORDERS --but ARCHIVE` previews the selection with an exclusion.
- Give exact thread IDs or T3 links to choose specific writers, including across projects or when a title mentions
  a lead. A moved ID follows the writer. Shared readers, desk holders, your own leads, owner conversations and
  threads whose lead is unknown stay out. An unanswered question or untaken report keeps a lead's desk active
  after the writer settles. A thread on a silent machine waits until there is a current list.
- Add `--yes` to apply the selection at that moment. If another lead got there first or the clock went backwards,
  look again. Each previous lead gets one notice for their writers in this selection.
- Open work follows a writer's latest assignment, including hand-ins, pending readings, verdicts, stops and questions
  to their lead. Moving a thread or handing over a desk keeps that relationship. If the lead stops, the harness tries
  their own lead and then the writer's previous leads. Project ownership and project warnings stay as they were.
- Older machines can pass assignments along. Until they upgrade or get the latest list they may send ordinary work
  to the former lead. A machine that knows the assignment redirects it even when it arrived later. Older messages
  did not distinguish an explicit question to the then-lead from an ordinary question. Those follow the work.
- Notices last 14 days. The list keeps the current assignment while the writer or its work is active. At publication,
  choices for closed writers without work expire after 42 days. Older choices for active writers last up to 90 days,
  as long as a question can remain open. The desk keeps a writer's current lead for up to 84 days after either
  a description or a hand-in, even if nobody reviewed the commit. A missing machine is no evidence of closure.

**What the harness itself knows to be broken lies there too.** Once an hour each machine asks its own `harness doctor`. Each
thing that somebody has to do is one line, once, until it says something else, and it goes away when it is over. Such as: no
notes or commits have come through since a certain time, a timer has not done its work for two of its periods, another machine
is silent, a server that only does runs gave no answer in two looks one after the other, or a password that is typed into a
card could be read there. That a project stays on a machine by a setting is
asked once, if agents work on it there. What this machine lacks of [what holds on every machine](everywhere.md) is there as
well. What nobody has to do anything about, and what belongs to a provider that nobody uses
there, is not said. It goes to whoever leads the harness. **Whoever leads its machines runs `harness desk take-over machines`
once** and gets it instead, but for sign-ins and what only an installation puts right.

**What will soon be used up is said before it stops somebody,** as one line that stays the same until it is over:

- **The disk,** as `harness disk` says it, once it is full within five days.
- **The file watchers** that Linux gives one user, from 80 % on and until it is less than 60 %.
- **An AGENTS.md of which Codex or Gemini reads only a part.** They leave out the rest and tell nobody. One machine says it: the
  first by name of those on which an agent worked on the project in the last week.

An account that is used up has no line of its own. Its owner takes care of it, and a lead hears of a thread that stands still because of it: [an empty account](#an-empty-account).

**A machine or account that doesn't get the versions of the harness says so too,** once, until it has caught up: its name, its
version, since when, and why the next one was refused, in the words of whoever did that. It goes to whoever leads the harness. More
in [which version is where](release-check.md#which-version-is-where).

What is ready can go to its reader by itself, and the verdict back to its writer: [who reads what is ready](readings.md).

### What agents say is wrong with our tools

Once an hour each machine checks what agents have said in the last 24 hours. When three of them report trouble with
the same tool, the harness lead gets one line on the desk. A thread and all its children count once. The line waits
for a break and wakes nobody.

> On NAME: 3 agents report trouble with the migrations hint since 24 Dec 12:16 IST — “The migration warning is a false alarm.” (12:16)

The number changes on the desk. You hear of it again when the count doubles. If you put the line away with
`harness desk take "migrations hint"`, it comes back when three **other** agents have spoken since then.
A day without a complaint clears it.

Each line names the machine that counted the complaints. **Two agents here and one elsewhere make no line.** T3
message delivery and ticket links have a line each if enough agents speak up. Other T3 failures share one line.

Each machine reads new T3 replies outside the harness's own project, leaving out its moved threads too. The first
look and the first after sleep go back at most one day. If a read covering more than an hour runs out of its 30 seconds,
the next look reads only the newest hour. Older unread complaints are then lost. A busy store or changed tables
leave the position in place for a retry. Deleted threads drop out at the next good look.

If nobody leads the harness, complaints still count for the day. When the list of other machines cannot be read
and the lead cannot be found, existing reports stay on the desk.

The words in `harness_core/noticed.py` pick out commands, hints and complaints. A refusal alone doesn't show that a
guard was wrong. A message that failed to reach its thread is worth hearing about even when the tool followed its rules.
The line quotes the shortest whole sentence that fits. If none is safe to quote, you get the count alone. A report
can miss unfamiliar wording or bring together different problems with one tool.

## Seen from outside

Whoever has stopped can't say so. T3 tells a lead how a task ended that it has *delegated*. Of a thread that was *launched* it
tells only how the first turn ended (`notifyOnCompletion`). In the night of 24 December 2026 20 turns on one machine ended
with an error within 50 minutes, 14 because an account was full and 6 because the provider refused the content. Some of
these threads stood still until the morning, and nobody heard of it.

So each machine looks at its own open threads, and what it sees lies on the desk of the lead like something they have said:

| What | When | What it says |
| --- | --- | --- |
| The last turn ended with an error | It still stands there after 5 minutes. Many go on by themselves | The reason that T3 has noted, and the address |
| The account has no room left | Only if the thread doesn't [go on by itself](#an-empty-account) soon | Why it waits, and when it goes on at the latest. No address, because a message only fails too |
| It has gone on by itself after that | At the next step, once. It wakes nobody | When it stopped, and with which provider it has gone on since when |
| It rests, it owes you an answer, and nothing will wake it | After 10 minutes, or as soon as the last thing that was out is gone. Once for each time that you wrote to it, however often it rests after that | When you wrote, its last words, and the address |

**It owes you an answer** if you have written to it in its conversation and it has said nothing to you since: no report, no question, no hand-in and
no message. If T3 itself has told you of its end, as of each child and of the first turn of a thread that you launched, that is an answer too. A
note with `harness desk say --to` asks nothing. When the project lead started a writer, a reply or completion
sent to that lead leaves a separate request from the captain open. Reporting to the captain answers earlier
requests from both. The captain hears about the latest unanswered request.
**Something will wake it** as long as one of these is out: a reader at its piece, a command that it has [handed out](handed-out.md), something in the
background, a message in its queue, or a helper of its own that works, waits for something itself or is about to be reported to it.
Who is settled or archived, was stopped by hand or was put away until a certain time owes nothing. T3 settles a task by itself once its result is there,
and brings that to whoever gave it.

In the three days before 29 Dec 2026 leads had 307 messages about ends of turns, and after 166 of 233 of them nothing followed. By the first
form of this rule it was 45.

Each is said once, and stays in `harness desk` until the thread goes on, is settled, has nothing left to do, or you answer it to put it
away. Whoever has handed in has nothing left to do, unless the reader has found a fault or they have begun something else since. What you
have read and is open all the same is named once in an hour, at the beginning of a turn.

**If you rest,** your machine groups unread hand-ins and urgent matters into one message through `t3 thread send`.
It allows a minute for a hand-in to reach you or for its reader to start, and ten minutes for a question to reach you.
While the reader or writer has the next move, the verdict can wait. A report waits for your next turn.
T3 is asked right before sending whether you still rest. A hand-in more than a day old stays
on the desk without waking anyone.

**Who hears it if you can't** stands in [Who hears of a thread](#who-hears-of-a-thread): if you are settled or were stopped by
hand, whoever is above you, and if nobody is, the owner.

**The owner hears of it through `account-helper tell`.** Only of this: a thread that ended with an error, a question that nobody
else can answer, and a lead that couldn't be reached for an hour. The phone waits 5 minutes for more of the same moment, and 15
between 23:00 and 7:00, and then rings once for all of it. The line names no thread and quotes nothing, because it leaves our
machines. That an account is full is said by `account-helper` itself, and that a thread is done is never said.

**All that no lead hears of** a person sees with `harness desk` at a shell, on any machine, and answers it there. That is what
nobody leads, and what can't wait and could not reach its lead for an hour.

**When nobody works anywhere,** no hook starts a look. So each look says at its end when the next thing is due, as the time of the file
`desk/alarm`, and the listener starts one then. It asks for that time every two seconds, and while nothing is due that is all. When it starts a
look it sets the time to 0. If that still stands there after 5 minutes, the look was ended on the way, and it is made again. The listener also
starts one when it begins, so after a restart what was due meanwhile comes at once.
What is due and could not be done, for whatever reason, is tried again after 5 minutes. Other parts can ask for a look too:
`neighbours.wakes_at(state, at)`. Only a sooner time takes the place of another one.

**What it can't see or tell, it says** in `harness desk`, and to each lead once a day: that T3 can't be read, that
`account-helper` is missing, or that no phone has shown the line yet. If a machine can't read its own desk or readings, what it said
last stays here, and the line says since when.

A turn that hangs while it runs is not looked for. In 6,139 turns that ended well no step took longer than 3 minutes to follow
the one before, and among those that were cut off there was one silence of more than 10.

### An empty account

**A thread whose account is empty goes on by itself, in the same thread, with a provider that has room.** On 25 December 2026 a
helper lay for seven hours because of that, and 41 threads were switched by hand, more than an hour after the first had
stopped. `harness_core/goes_on.py` decides about each stop on the thread's own machine, two minutes after it.

**Another failed delivery does not restart those two minutes.** Each message can start another turn that ends immediately
on the same empty account. The wait, the order of starts, the next look and the times on the desk all count from the first
such stop. A turn that did work before it stopped starts a fresh wait. The decision and the check just before sending
still use the newest turn, so a thread that has already resumed gets no second start.

| What holds | What happens |
| --- | --- |
| Its own provider has room again, after a new sign-in | It goes on there |
| Another one has room and may take it | T3 is told to run the thread with that one, with the model that `harness roster` names first for a writer, and the same effort, or the nearest that it has |
| None has room | It waits. T3 starts it when the account has room again, and until then it is looked every five minutes whether somebody has |
| The account has room again in less than 20 minutes | It is left to T3 |

It gets one message: when and why it stopped, with whom it worked until then and with whom it works from now on, because its
title goes on naming the old model, and that it signs its commits with the new one from now on. It goes on where it stopped. **Each
message to a thread that stands still begins a turn that ends at once, so nobody has read it.** If any came in, the message
says how many since when, and to read them first and answer what asks something. It quotes none of them.

**A provider has room** if T3 has read less than 80 % in every window that counts for the model, not more than half an hour ago
and after an account of it was empty here last. T3 reads that by itself only while somebody uses one of its windows, so without them
an old number stays. If somebody stands still and a number is older than half an hour, the harness has T3 read it again first, and once
an hour in any case. A number that leaves no room is read again every five minutes for them, so they also go on soon after somebody
has signed in with another account. T3 does that with its own sign-ins. If it can't, that provider has no room. At most five threads begin in a minute on one machine: first whoever leads
others, then what names a release in its title, then the others as they have stopped. So a very large number at once takes longer
than ten minutes.

**These stay with their own provider:** readers, by their title; one whose title says why it is with its provider ("Claude because
…"); one whose beginner nobody knows; and one in whose conversation something looks like a password, a key or a code, as far as
T3 would hand it on. **A provider whose own filter has stopped a thread before** doesn't get it, and every other one may. To
Gemini goes only what has fewer than 60 messages and 200,000 letters. **These are left alone altogether:** what a person has begun, stopped, snoozed or closed, what waits for an answer or is
moving, readers that the harness has started, and T3's own children, because T3 has told their parent at once.

**If somebody has set a thread that stands still to another provider and written nothing,** that one comes first among the others. All of
this holds for it as well, so a reader waits for the word of its lead there too. If it may go nowhere, it goes back to its own provider
once that has room.

**A machine can keep an account for readers.** Then nobody else goes to that provider by itself, and waits. Its `host.toml` says it:

```toml
[moves]
only_readers_to = ["gemini"]
```

The names are `claude`, `codex` and `gemini`. Readers are offered that provider as before, whoever works with it already stays there,
and a lead can still send anybody there with `harness desk let-go-on ID --with gemini`. That line stands in what the lead reads, with
the reason, and the thread reads the reason once it goes on. An older harness refuses a `host.toml` with this part, so install first.

**A project can name single threads that never move,** neither to another provider nor to another machine, because their history holds
access codes or a sign-in. The `.harness.toml` in the main folder of the project, on the machine of the thread, says it:

```toml
[moves]
stay = ["mcp:launch:…"]
```

Such a thread waits for its own provider. Its lead reads that at once, also if it is only for minutes, and gets no offer, and `harness move thread` leaves it where it is. **If the
file can't be read, all threads of that project stay.**

**A reader goes on once whoever waits for it says with whom.** Only they know who wrote what it reads, and it must not run on that
provider. The name under a commit doesn't say it for sure: a thread that has changed its provider often goes on signing as before.
So their line has the finished call with the provider that has room now: `harness desk let-go-on ID --with claude`. The reader's own
machine then looks for a secret once more, gives it the provider with the same effort, starts it and takes along what waits for it. It
also tells the reader to give back what its new provider has written, because a reader often has orders from several writers. A machine
with an older harness doesn't know that call, so its line names the two calls for T3 with the thread instead. If the lead names several
and some of them can't go on that way, the others do, and the answer says who can't and why. If Codex is among the ways, the line says for what it is
no good: its own filter stops a thread that reads who may see what, or a sign-in. If nobody has room, if its conversation holds something
like a secret, or if something of it still runs in the background, the line only says until when it waits. For the secret it also
says of what kind it is and in which message or command it stands, never the text. What waits in its queue is searched again at
every look and once more right before the start, because somebody can write to it until then. The number of a ticket is none. If a way opens later, that is news once more, and not again if it
comes and goes. For readings that
the harness has started itself, [another one begins by itself](readings.md#if-the-reader-cant-read).

**What waits in the queue of a thread goes along to its new provider,** whoever has let the thread go on. With [some of them](waiting-messages.md#what-the-thread-reads)
T3 keeps the old provider, and would take the thread back with it. So the thread's own machine gives those the new one, as T3
does it when somebody edits a message: words, sender and attachments stay. That is done right after a start and at every look, also
for what the user has typed. What looks like a secret stays with the old provider. If the user has written to a thread that stands
still, its line says since when nobody has read that.

**If one empty account stops several threads of a lead, all of them stand in one text,** and there is one answer for all. They stop one
after the other. So it comes five minutes after the first of them at the earliest, and as soon as none has stopped for two minutes,
or ten minutes after the first at the latest:

> 4 THREADS ARE STUCK since 14:45 IST: Codex's account has no room left. They go on by themselves in 18 h at the latest, at 08:00 IST.
> A message to one only fails too.
> - These read what others wrote, and there is room with Claude: REVIEW K2, REVIEW K7. One answer for all:
>   `harness desk let-go-on 3f2a91 77c0de --with claude`. Leave out the ID of each that would read what that provider has written.
> - ORDERS: no other provider has room that may take it.

Their own machine lets them go on then, at its pace. A thread that its project has named stays all the same, and so does one whose
history holds something like a secret. **A lead's word opens that provider and closes no other.** For a reader it holds as long as that
provider has room, and with nobody else. If it has none, the other ways are offered again. Whoever writes goes on with whoever has
room. Whenever a thread can't go on as its lead has said, the lead hears that and why, once for each such word. What was tried before
the word counts no more, so it also lets a thread go on that has stopped after three starts.

**Who hears of it** is the subject captain for an assigned writer. For other threads the last sender also hears it
if they can receive it themselves and the lead has a different address. After an hour the desk wakes the recipients if they rest.

| Day | What happens |
| --- | --- |
| Two look at the same moment, or T3 is restarting | One of them starts it. If T3 shows nothing after three minutes, it is tried again, and only if the stop is still the last thing that has happened |
| The last check before sending cannot read T3 | That thread waits for the next look. Its line says why. Other threads can still start and those that started get their waiting messages |
| T3 refuses another provider, because something of the thread still runs in the background, also a command that is long gone | What the thread has begun in the last turn that did something may end by itself, for ten minutes at most after the stop. After that, and at once if the command is older, Stop is pressed as T3 does it, and it goes on. What still ran is ended with that, and its message says so. What it has delegated goes on, and messages that waited in its queue follow. If its own account has room again within the hour, it waits instead |
| T3 doesn't let its waiting messages go along | The next look tries it again. Until then the thread reads each at its next step, [without the call that would take it back](waiting-messages.md#what-the-thread-reads) |
| Somebody has written to it meanwhile, or T3 has started it | Nothing. That is asked right before |
| The next provider is empty after five minutes too | The next one that has room, never the same one twice within an hour |
| It stops again after each of three starts, and no turn has ended well | Its lead decides, and reads that |
| An older harness on the lead's machine | It reads the stop as it did before, and nothing of what has gone on |
| T3's own setting is off | `harness doctor` says it. A thread goes on all the same once its account has room, ten minutes later |

Nobody switches an account or a sign-in.

## The days it has to hold

| Day | What happens |
| --- | --- |
| The lead rests | An unread hand-in wakes the lead even if they were working when it arrived. Its writer sends nothing beside it. One that [goes onto the main line by itself](parity.md#onto-the-line) wakes nobody, unless nothing has moved it for an hour |
| A turn of 40 minutes | Lines at a break. Nobody gets into one long command, T3 can't either |
| A summary | What is open is in `harness desk`, not in the conversation. At the beginning of a turn, once in an hour, the lead reads how much that is |
| The lead or the agent has moved to another machine | The desk follows, with all that was said before |
| Another thread leads from now on | `harness desk take-over` brings all of it, also what comes later |
| A message waits in the lead's queue | The lead works all the same. Nobody is told that it rests |
| The lead is on another machine, and what is known of it is old | Only the lead's own machine can wake them for a hand-in or a thread that stands still |
| No connection between two machines | The line comes with the next exchange. What can't wait went out as a message |
| A wrong label | A quiet line shows its text at the next break. So something urgent in it is seen, only later |
| An agent without the command, or whose hooks nobody has trusted | It writes messages as always |

## Who hears of a thread

There is news about thread X. Who hears it now, and how? `harness_core/who_hears.py` answers that for everybody, so nobody works
it out again.

```
world = desk.world(state, here)                        # read once, some ms
of(world, x, at=None, waited=0)          -> Hears      # beginning at the lead of x
belongs(world, repos, about="")          -> address    # the desk of a project or of a part of the harness, for `hears`
hears(world, lead, at=None, x=None, waited=0) -> Hears # beginning at this address
reach(world, x)                          -> Hears      # how x itself hears it
whose(world, x, at=None)                 -> address    # where x is now, or who leads in its place
leads(world, x, at=None)                 -> address | None
before(world, me)                        -> [address]  # in whose place I lead
same(world, a, b)                        -> bool       # one thread before and after a move
has_read(world, news, whom)              -> bool
rings(world, hears, kind, x, age, waited=age) -> bool  # whether this machine rings the owner's phone now
fresh(world)                             -> bool       # the states of this machine anew from T3, 20 ms
wake(state, world, whom, {key: line}, now, head=...) -> bool
woken(state, whom)                       -> float

Hears(whom, how, why, passed, after)     # whom: None is the owner. passed: who would have heard it before, and why not
```

Only `fresh`, `wake` and `woken` look at T3 or into the store. A hook may ask all others for many threads at once.

`at` is when the thing was begun or handed out, by the clock here. **It is never the time of the news.** Leave it out for all that
a thread says: that always goes to whoever leads now. It decides only whose the thing is. Above that one, it is always whoever
leads now. `waited` is how long nobody has heard it. For `rings`, `age` is how old the news is, and `waited` since when it was
tried to wake somebody or to know how they are.

### Who leads X

The first that is known counts.

On the same desk snapshot, `who_hears.subjects(world, lead, repos)` lists the captains who can receive work and
`who_hears.subject_captain(world, writer)` finds a writer's captain. A captain needs an open thread in the declared project,
a current list and a direct relationship to that project's lead. A move follows the current address. A reader, a
similarly named thread in another repository or an inherited ticket cannot establish a writer's subject.
If lists arrive out of order, the receiving desk resolves ordinary messages again, keeping the original address and
the read and answer marks. T3 delivers its own delegated task results, first-turn launch notices and direct messages
to the addresses it was given. Harness can choose the address it prints for a question and the desk for a report.

| No. | What is known | Who leads |
| --- | --- | --- |
| A1 | A lead confirmed `harness desk mine` or X named a lead in a report with `--to` | the latest assignment. If that lead is gone and nobody above them can hear, try earlier leads |
| A1 | An earlier report names a lead | the most recent one in the same project. The person who started X and their successor count even in a different project |
| A2 | The project lead started X and one current subject matches | the subject captain, including for the first question |
| A2 | T3 says who gave X its work | that one. Each machine notes it as long as X is there: after a move T3 keeps nothing of it |
| A3 | T3 says that a person began X | the owner |
| A3 | An older question in the same project is the only evidence of a lead | the person X asked. A question never replaces a known lead |
| A4 | none of these, as with a thread that has moved and was never noted | not known. See C13 |
| B1 | The lead has moved, however often, also back | the same person at the newest address |
| B2–B5 | It has handed over, before or after a move, once or several times | whoever leads last. Any old address leads there |
| B6 | It has taken its desk back | itself, also for what the other one had led |
| B7, B8 | `at` is before the hand-over, or after it | the new one, or the old one |
| B10 | Lists contradict each other in a circle | whoever was asked about. It comes to an end |
| B14 | X leads a whole project | whoever gave X that work, or else the owner. Never whomever X writes to |
| B12, B13 | `same`, `before` | A take-over is another person. `before` leaves out one's own old addresses |

### Who hears it, by the state of the lead L

| No. | L | Who hears it | `how` |
| --- | --- | --- | --- |
| C1 | works, or its first turn waits in a queue that is free to run | L | `step` |
| C2 | waits for a person: for the answer to a question, also if its turn is over since. That is also whoever rests only until a click moves them to another machine, for a day | L, after the answer. T3 would take a message for the answer, and after the click it would keep them here. So whoever has news for them is told to send nothing, by every command that otherwise prints a message for them | `step` |
| C3, C4 | rests because its last turn has ended by itself, or has had no turn yet after a move | L | `wake` |
| | T3 holds the queue after an error or while L rests, even before a first turn | L when it goes on. A message cannot wake it. After an hour, whoever is above L hears it | `later` |
| C5 | ended with an error | L, when it goes on. That it has stopped is news of its own. After an hour: whoever is above L | `later` |
| C6–C8 | is settled, was stopped by hand, or is a child of T3 that has done its task | whoever is above L. `passed` names L and why | by their state |
| C6 | was settled by T3 itself, and by nobody after that ([why](handed-out.md#when-t3-itself-settles-a-thread)) | L, as if it were open. A child only what it has out itself | by its last turn |
| C9 | was stopped by hand, and nobody but the owner is above | the owner, after an hour: they did it themselves | `owner` |
| C10 | is X itself, which has taken over | whoever led the one before. For what X had said to that one before nobody needs to ask: it is on its own desk | by their state |
| C12 | nobody: a person began X | the owner | `owner` |
| C13 | not known | whoever leads the project in which X works, or else whoever leads the harness, with the words "nobody knows who gave it its work" and the reason | by their state |
| C14 | not known, and nobody leads the harness either, or X leads that project itself | the owner | `owner` |
| C15–C17 | its machine is silent for 30 minutes, its T3 can't be read, or its state is unknown here | L. Never taken for settled | `unknown` |
| C18 | the way up goes in a circle | the owner | `owner` |
| C19 | isn't in the list of its machine, and the list is older than its move, its take-over, its first thread or the first line to it | L | `unknown` |

**Stopped means stopped.** T3 calls a turn `interrupted` that a person or an agent has stopped, and notes who asked for it: of 196 in ten
days there was one for each. So no notice, no end of a command and no older fault starts such a thread again. What is for it waits
until somebody writes to it. `cancelled` is what a restart of T3 leaves, for the minute until T3 goes on with that turn itself.

### What is about a whole project

Such a line lies on the desk of the project, and who that is, is asked when somebody reads it.

| No. | What is known | Who reads it |
| --- | --- | --- |
| D1 | Somebody has said that they lead it, or one of its repositories | whoever said it last, however much lies on the desks of others |
| D2 | That one has moved or handed over, or it was said after the line was written | whoever leads it now |
| D3 | Nobody has said it, or that one is settled, stopped by hand or done | whoever leads the harness. The line says why, and how to say it |
| D4 | It is about our machines | whoever leads them, or else the harness. If it lies in a project that somebody leads, that one |
| D5 | Nobody leads the harness either | the owner, at a shell |

**`takes_work(world, x)`** says whether X can take a new assignment. An ordinary thread that T3 put to rest can still take one.
A completed child, a thread somebody closed or stopped, a pending move and an explicitly held queue cannot. Someone waiting for
a person's answer reads the assignment after the answer. A failed lookup gives no permission to wake a thread.
If T3 cannot say which queues it holds or which threads it put to rest, the machine reports the problem with its last
known list. Other machines wait for a successful check. A kept message waits for another attempt when its recipient's
settlement cannot be checked.
The shared list keeps the three values in `rested` for older readers. The title and start of an automatically rested thread
travel beside them. A missing start from an older reader leaves the answer unknown. An explicit zero means no turn began.

**`reach`** goes no way up. E1: a thread that isn't among the open ones, and that T3 hasn't settled by itself, is `unknown`, because T3 settles its own children when
they are done. If you want to know whether it is settled, look for `"settled"` in `hears(world, x).passed`.

Only the end of a command the helper handed out can wake a normally completed child. A failed, stopped or closed
helper leaves the result to its lead and reads it once at its own next step if it resumes.

### When the owner's phone rings

| No. | News | Phone |
| --- | --- | --- |
| F1, F2 | ended with an error, or a question, stuck, a don't, and it is the owner's | yes, once `after` is over, from the machine where X is now |
| F3 | the same, and L couldn't be woken for an hour | yes, from the machine of L |
| F4 | the same, and for an hour nobody knows how L is | yes, from the machine where X is now |
| F5 | somebody reads it at the next step, or later | no |
| F6 | an account is full | no. Whoever looks after the accounts says it |
| F7 | stands still, a report, ready, a command has ended | never. That a thread is done can be seen in T3 |
| F9 | anything older than a day | no. It is on the desk |

### Once for each person

| No. | Day | Result |
| --- | --- | --- |
| G1, G2 | L has read it | L has, also after a move. Whoever takes over or is above hasn't |
| G3, G4 | Something newer in the same place. Answered | New for everybody. Over for everybody, whoever has read it |
| H1–H3 | `wake` | One message with all lines, each key once. Whoever takes over gets it too |
| H4–H6 | T3 says by now that L works, waits, is settled, done, stopped or gone. L has a question open, also one of an earlier turn: `t3 thread send` would answer it. T3 can't be read. L is elsewhere | No message, `False` |
| H7 | T3 didn't take it | `False`. It is tried again after 10 minutes |
| H10 | L was woken and moves then | No second message |
| H11 | Two wake L at the same moment | One message |

If the news is about a thread of this machine, ask `fresh` first and look once more whether it still holds. `wake` only looks
whether the lead still rests.

## What it doesn't do

It sends nothing by itself except [what wakes a lead that rests](#seen-from-outside), sorts no messages and stops nobody.
It doesn't know what a line is worth, and never says that something is done. Lines are kept for 14 days, questions for 90. The newest 5,000 of each go to every machine, without the questions that were taken back more than 14 days ago. Each machine keeps only what its own threads have said, in
`~/.local/state/agent-harness/desk/`.
