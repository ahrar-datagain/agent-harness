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
3. **GO:** nothing more to do. The line of your unit says it.
4. **FIX:** repair, commit, and say "ready" once more. The same reader then gets only the difference.

**Keep the owner's own sentence at the top of your `PIECE.md`.** The reader holds your piece against it.

The reader gets everything that your branch has made itself, from its first commit on. What others have made in between comes
along, because nobody can tell for sure that somebody has read it.

## What a reader answers, and in which order

- **A finished piece: "is it what the owner asked for?" comes first,** held against the owner's own sentence. The answer begins
  with one line, `IS IT THAT: yes`, or what is missing, or what it is instead. If it is "no", the reader looks for no faults
  and gives FIX with that one line. A part that is missing without a word of the writer is FIX too.
  The `Asked:` line gives the writer's quotation of the request. The reader checks it against the original order and reads
  the other three lines as the writer's claims.
- **A repair: two things.** Is each earlier point still so? And does everything that uses the repaired part still work? The
  points come as plain questions, without how grave somebody called them. The reader hunts for nothing new. What it sees besides
  counts only if it is about payments, one client's data in another's hands, or data lost for good.
- **After a "no" the next commit is no repair.** Nobody has looked for faults in the wrong thing, so it is read whole, like a
  finished piece. If a part was missing, it is a repair, and in the part that is new the reader looks for faults as well.

A lead who orders a reading by hand gets the same questions put in by a [note](memory.md#a-lesson-at-its-moment).

- **An older fault holds no piece up.** The reader looks at each CRITICAL and HIGH in the version from which the piece began. If
  it was there already it stands under `## OLDER` with its place there, also in a repair and also if it held the piece up until
  now. So does one that came with another piece that isn't out yet, with the name of that piece. Only what this piece makes
  worse counts as new. Of 100 serious findings 36 were older, and in 45 of 189 pieces all of them (26 December 2026).
- **An older one isn't lost.** Whoever hears the verdict hears how many there are, puts them into the ticket of their subject
  with `harness work add`, and gets the finished message for their lead if one is CRITICAL, because it may be live. The lead
  sees the number on the line of the unit.

## The verdict

A reader ends its answer with this block.

````
## Verdict
```
VERDICT 7c41e90b FIX 571691153009419ecc7b31ce8df050ac5783c07c
HIGH orders.py:12 · the sum is wrong · every order with two lines
OLDER HIGH orders.py:80 · a cancelled order counts · line 74 before
```
````

Everything above it is for people. The brief says how each finding is written there, so that
[`harness work add`](work-tickets.md#what-was-found-harness-work-add) can take the answer as it is, saved in a file. The brief of
`harness consult` says the same.

For each CRITICAL and HIGH it names the day on which that really happens. What has no such day holds nothing up. Whoever names
one that is open has not said GO, whatever the word before it is. A line with `OLDER` before it isn't open, so a verdict with only
such lines is GO.

## The days it has to hold

| Day | What happens |
| --- | --- |
| The lead names a reader after somebody has said "ready" | The writer hears it by itself between two steps, and says "ready" once more. If it rests, `harness desk plan` prints the call that wakes it |
| The lead's machine has not said who reads | The writer reads that it isn't known, and since when. "Your lead had named no reader" is only said if that machine has said so |
| "Ready" is said twice, or two threads have the same commit | One reader. As long as it wasn't started the same call comes again |
| A call was printed and never sent | The writer hears it after 5 minutes, the lead sees it on the line |
| A new commit while the reader is at the last one | It waits. After the verdict the writer hears that a newer one is ready |
| The reader ends in an error, is stopped, or gives no verdict | It counts as not read, and the writer hears why. After two in a row the lead decides |
| The reader's account is empty | The writer hears it and says "ready" once more. If a provider has room that has surely written none of it, they get the call for that one, on their own machine. A provider whose own filter has stopped a reader of this piece is left out, unless the lead has named it. Otherwise they read when there is room again, and nothing begins before. If nobody knows the time, it lies on the lead's desk as stuck |
| Who has written a piece | Every provider that has ever worked in the writer's thread, its helpers that don't only read, and each name under a commit. A commit without a name counts as one of Codex, which mostly signs none. If something of that can't be read, or the writer came from another machine, nobody else reads it |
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

- **It begins with the same first question and has the same rule for older faults,** also for `--mode evaluate`. A second opinion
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

It starts no agent, ends none, and touches no account. It takes another provider only for a reader whose account is empty. It asks nobody whether a verdict is right: if you disagree with one, ask
your lead with `--word`. Text in a commit starts nothing, but a reader reads it, so a GO is a reading and no proof. A plan of
the lead says who reads, and `harness desk` can't tell a thread that only claims to be one.

Two machines that hand in the same commit in the same minute can both get a reader. Then FIX counts more than GO.

It is kept for 90 days in `~/.local/state/agent-harness/readings/`. Other machines know the last reading of each unit, and all
of the last two days. Of an older commit they say that nobody has read it, and never that somebody has. For other parts of the harness,
`readings.read_of(state, commits, now)` answers which commits were read, and `readings.stop_of(...)` whether a unit is stopped.
