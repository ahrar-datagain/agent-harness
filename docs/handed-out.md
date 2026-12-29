# What is handed out comes back by itself

**Whoever starts something that goes on elsewhere hears when it has ended. Nobody goes and looks.** In 33 hours on 24 and
25 December 2026 a lead looked by hand about 575 times, and two times in three there was nothing new yet. About 190 commands
had been started so that they go on elsewhere, and fewer than ten of them could come back.

```sh
harness handed run --on MACHINE --name check --limit 40m -- bash check.sh     # it goes on there when you are gone
harness handed run -- 'npm ci && npm test'                                    # here. One text in quotes is run by bash as it is
harness handed                                                                # pending work, unread results and a short recap
harness handed --recent                                                       # individual jobs and helper turns from the last day
harness handed --json                                                         # all retained results
harness handed show check                                                     # the end of what it has printed, also from there
harness handed stop check                                                     # ends it
```

A command takes the place of `ssh MACHINE 'nohup …'`, `systemd-run` and of every loop that waits for a file. MACHINE is a name in `host.toml`. Then you read, between two steps:

```
What you handed out has come back:
- check on MACHINE FAILED (exit 1) after 18 min [3f9a1c]. Its last line: "3 of 912 tests failed". More: `harness handed show 3f9a1c`.
Read the last day's job details with `harness handed --recent`.
```

- `--in FOLDER` selects the execution directory. A relative directory starts at the caller's current folder locally
  and at the receiving user's home with `--on`. For remote work or a local folder outside any project, timing uses
  the launching project.
- **The plain list** shows unread results even after a day. Its recap puts failures before stopped jobs and counts clean exits
  even when leftover processes were stopped. A later success can answer a problem only for the same explicit `--name`,
  project, machine and execution folder. The giver or a successor must start the retry after the failure and, for a
  successor, after taking over. A shortened name or missing folder evidence leaves the problem visible.
  Use `--recent` for the last day's details or `--json` for all retained results (up to 14 days).
  Reading the details as a successor also clears the earlier summary for you. A recap alone leaves it pending.
  A successful write and flush counts as delivery even when a pipe filters the output. A failed write or flush
  leaves those results unread.
- **At work** you read it at your next step, each end once and all that came meanwhile together. **If you rest,** you are woken
  by one message. What ends within two minutes after that comes with the next one.
- **A helper may end its turn while the command runs.** If its turn completed normally, the result starts another turn
  for it. A late notice alone never starts one. If the helper stopped, failed or disappeared, its lead gets the result once.
  A stopped lead is skipped. A lead whose turn failed has an hour to resume before the result goes up
  the chain. If nobody above can hear it, the harness looks for the project lead.
  If the helper resumes, it reads that result once at its next step too.
- **What has been read is over,** also if the other machine doesn't answer or the list can't be read for a moment. How it ended is
  noted here as well.
- `--result FILE` names a file that is to be there at the end, and the line says whether it is.
- `--by 15m` says after how long it should be through. If it isn't, you read once how it stands. **Without it, that goes by the
  record,** if you give the work a name: once five commands of the same `--name` have finished in this project, the next one is
  late after half as long again as nine of ten took. The answer to `run` says so. Waiting for room doesn't count.
- `--limit` is 2 h if you don't name one. So nothing is left running without an end.
  A timeout during shutdown counts as a stop when the service confirmed your request while the original
  command was still running on the same boot. An earlier timeout or an out-of-memory kill keeps its own cause.
- **Jobs share one CPU weight.** The harness requests a weight of 5 for the group. T3 has 10. On a busy machine a job
  can take longer, so mind the `--limit`. Use `--full-speed` to run outside that group. The [disk weight](disk.md#when-disk-priority-works)
  depends on the device and the controls available to the user's services.
- **Name the work itself, and nothing that starts it elsewhere.** `docker run -d` or `swctl run` end at once. What a command
  leaves running in the background is ended with it. Then it isn't called finished, and the line names what it was.
- For heavy work: `harness handed run -- harness run --limit 20m --cores 4 -- COMMAND`. `harness run` waits for
  [room](room.md) and lives only as long as whoever called it. So it gets a caller that stays.

**A script that is started in another way** says its end itself, on the machine where it was announced:

```sh
harness handed begin "night check"                                  # by whoever hands it out
harness handed end "night check" --code $? --said "2 of 90 failed"  # by the script
```

**What waits for its place is said to wait.** If the command is a `harness run`, it neither runs nor is it late until it has
[room](room.md): "has waited for room for 20 min and does not run yet: too few cores are idle". You read that once after ten
minutes, and at the end how much of the time was waiting. It doesn't count for `--by`.

## Threads

**A thread that you began says its end itself.** Nobody enters anything: T3 knows who began a thread and who has written to
it. If it ends its turn and has neither written to you nor put a line on [your desk](desk.md) since your last message, you
read once:

```
- ORDERS on MACHINE has ended its turn, 2 min ago, without a word to you. Its last words: "The page is there: PAGE.md, 40 lines."
```

- **The plain list** shows pending work and up to six failed or held turns. It counts the rest.
  `harness handed --recent` lists each turn in the last day and older unread turns. Use `--json` for the
  retained history, including the source machine, original launcher, run and receipt ID. A count alone leaves the
  individual results unread.
- **Each run has its own receipt.** Two answers to the same message can finish between looks, even at the same
  instant. The original request time and run identify them across clock differences and retries. Last words travel
  only when both hooks identify the same run. Missing or conflicting evidence stays visible for inspection.
- The first look after an upgrade wakes nobody for earlier results. At your next step you see unread failures
  and a pointer to recent unread answers. When an older relay gave only the message ID, the pointer names the
  affected work and says how many possible matches failed. A count never marks the details as read.
- **One order can take several turns.** One wake covers ordinary answers to that order. Further answers come at
  your next step. A new failure can wake you again. If a later successful run on that order has reported to you,
  an earlier failure stays available for inspection without claiming the helper is still stopped.
- Each wake or ordinary step takes up to 300 results, starting with the oldest problems and leaving room for ordinary answers.
  The list keeps the full 14 days of results for you and whoever takes over. A machine with the previous version
  can see only the last turn it knows about. A receipt from it keeps its original recipient and message ID.
- Whoever has written or said something to its lead is not told on, also if a later report has taken the place of that one, or if
  T3 has brought the result (`delegate_task`, `notifyOnCompletion`). What came as a message counts as read, also for whoever leads after
  you. A message to anybody else, such as whoever checks its
  commit, is no word to the lead. Nor is one told on whose command still runs in the background, and T3 tells of its own
  children itself. A thread that has failed lies on [the desk](desk.md) as stuck,
  and one whose account is empty [goes on by itself](desk.md#an-empty-account).
- **Only the lead's own order counts.** If another agent or a person began the turn with a message of their own, its end tells the lead
  nothing. A turn counts that was begun by the lead, by whoever is above, by a helper of the thread or by the harness, and also one into
  which the lead wrote. That such a turn failed the lead hears all the same, and `harness handed --recent` lists every one.
- **The current lead receives the result.** An assignment or handover follows the desk. A message to somebody else
  leaves responsibility where it was. If that lead is settled, stopped by hand or done, the result goes up the
  [known chain of leads](desk.md). A failed lead or one with a held queue has an hour to resume. A lead waiting
  for a person or a move reads it after that. Nobody wakes a stopped thread or guesses a missing recipient.
- **Without any hook it works too:** what T3 has written down counts, ten minutes later and without the last words.
- **If somebody has stopped it,** you read that at your next step. Nobody wakes you for it, and nothing starts the thread again.

### The hook at the end of a turn

Each provider can call a hook when a turn ends. If both hooks identify the same current run, you read its last words
after a minute and a half, even if T3 still says it runs. If the turn ended with an error, [the desk](desk.md)
says so after five minutes, because many go on by themselves. After ten minutes a silent failure can come here too.
If the account is full or signed out, the list and your next step show the hold. A hold or uncertain hook alone
never wakes anybody. A later confirmation from T3 keeps the same run ID. If T3 reports a failure after you
saw a clean result for that run, your next step points out the correction once without waking you.

**Each installation sets it for every provider**, and `harness doctor --fix` keeps it up. All of them ask
[the listener](listener.md). In Codex a person approves the entry once, under `/hooks`.

| Provider | Hook | What it says |
| --- | --- | --- |
| Claude | `Stop`, and `StopFailure` for an error | Last words, what still runs in the background, limit or sign-in. Tried with the real program |
| Codex | `Stop` | Last words |
| Antigravity | `Stop` | The reason, the error, and whether all is quiet |

An agent that was killed calls no hook. T3 writes that down as a rule, and otherwise the thread stands in the list with the
time of your last message.

## Where the end of a command comes from

| Source | What it does |
| --- | --- |
| The work itself | A command is a service of the user's systemd. That one runs a last line however it ended, and the line first writes a file and then tells it. No process waits meanwhile |
| The exchange | [The one that all machines have](neighbours.md) brings it to whoever handed it out. Between two machines at rest it took 4 seconds |
| A clock at whoever handed it out | As long as something is out, that machine asks every ten minutes, also directly over SSH. So it also holds if the other machine can't reach this one, if nobody works anywhere, or if T3 is broken there |

**Nothing of it needs T3, except to wake a thread that rests.** If T3 does not answer then, the end stays unread, it is tried
again after ten minutes, and it is read at the next turn in any case.

## When T3 itself settles a thread

T3 settles a thread by itself once it counts it as a delegated one and it rests: each child, and **each thread that was begun from another machine**,
whenever a turn of it ends. A thread that was begun on its own machine it settles only after some quiet days, after a merged pull request or after a
scheduled turn without a word, as its settings say. On 26 and 27 Dec 2026 it settled 89 of 100 threads that were begun from another machine, some 350
times, and none of about 200 others. Nobody has closed those. If one had something out, its lead was told instead, with the words
"handed this out and cannot hear the result". It was rare: 6 of 2,200 ends in 36 hours.

- **What T3 has recorded says who it was.** The thread itself doesn't say it, but the last order to settle it does: T3's own is a `thread.auto-settle`
  (`threads.put_to_rest`). A `thread.settle` was somebody, also an agent that asked for it at the end of its turn. T3 deletes its events after some days,
  so they don't answer it: for 112 of 457 settled threads on one machine they were gone. What came of each order stays.
- **Such a thread hears everything as before:** the end of a run, of a thread that it has begun, and answers to its questions. A message takes it out of
  its rest, and T3 settles it again after that turn.
- **What somebody has done with it holds.** If they have stopped it, also after its last turn had ended by itself, it isn't woken: leads had stopped 33
  finished threads that way on two machines. Nor does it get anything while a move waits for its click, however its last turn has ended.
- **A child** is woken only for the end of what it has handed out itself. All else goes to its lead, as before.
- **Each machine says it of its own threads,** once a minute, for the last 14 days (`rested` in the list). Before a message goes out T3 is asked again.
  If T3 can't say it, the thread counts as settled. One that began after the last list, and has already handed something out, is asked for by name.

## The days it has to hold

| Day | What you read |
| --- | --- |
| It was killed, ran out of memory or of time | Just that. Only exit code 0 is ever called "finished" |
| The machine was restarted | "is GONE, and nobody knows how it ended" |
| The connection breaks while it is started | "Nobody knows whether it began", until that machine is heard. It is never started twice |
| A machine is off or can't be reached | "nobody knows. It was last heard 20 min ago, and then it was running". Never "still running". After half an hour you read that once by yourself, with all that you have out there |
| Your own machine was asleep | Nothing. Only a visit that has failed half an hour after the last word says that another one can't be reached |
| Its last line looks like a password | That it does, and the line stays there. What a command was given goes nowhere either, so choose a name |
| Whoever handed it out has moved | The end follows them, and what they have read already doesn't come again. That something takes too long is only said on the machine where it was handed out |
| T3 itself has settled whoever handed it out | They are woken for it, as if they were open. [How we know](#when-t3-itself-settles-a-thread) |
| A person or an agent stopped or settled the helper, its account ran out, or its thread is gone | The lead hears how the command ended. If no lead is known the result stays on the list |
| Whoever handed it out waits for a person | They read it at their next step. T3 would take a message for the answer |
| Somebody else leads in their place (`harness desk take-over`) | That one hears of all that was out by then, commands and threads. What the first one starts later is its own. What had come back to the first one in the last day is one line: "12 ended earlier … and that went to whoever led until now", with the names. Nobody is woken for it. The same holds for whoever is above |
| A Mac | It has no systemd, so nothing can be handed to it, and that is said. It can hand out. Its clock is a shell that sleeps, which is gone after a restart until somebody works there again |
| The day of the update | An older harness leaves this part of the list alone and doesn't hand it on. Its own list then names "1 parts of what it says cannot be read here" until it is updated. `--on` such a machine is refused with "too old" |

## What it doesn't do

It starts nothing because something has ended, repeats nothing and judges nothing: "finished" only means exit code 0. Ends are
kept for 14 days and what was printed for two, in `~/.local/state/agent-harness/handed/` of the machine where it ran. Something that
is needed for longer belongs in a file of yours.
