# The desk of a lead

**One line for each unit, and only three things interrupt.** On 25 December 2026 a lead got 36 messages from agents in an
hour, one every 100 seconds. 5 of them had to come at once, and 10 were out of date within 45 minutes, because the same
sender wrote again about the same unit. A message has to be read when it comes. A line only says what holds now.

Nobody enrols. T3 knows who gave a thread its work. The machines tell each other the lines on the way that
[who works where](neighbours.md) uses.

## As an agent

```sh
harness desk say "The list loads in 0.2 s"                        # a report, which waits for a break
harness desk say "The list loads at once" --ready --unchecked "the full check"
harness desk say --word "May the old list go?" --until-then "I leave it in"
harness desk say --stuck "The test server is gone"
harness desk say --dont "Don't release before the walk is through"
harness desk close ID                                             # it is answered, or no longer holds
harness desk                                                      # what your lead has from you, and whether it was read
```

- **A newer line takes the place of the last one of the same unit.** The unit is the name in front of your thread's title.
  `--unit NAME` names another one. The branch and its commit come from the folder you are in.
- **What can't wait stays open,** whatever line follows: the lead's *word*, that you are *stuck*, and a *don't*, because
  something the lead relies on is wrong or must not happen yet. Say it with a line in one call, or alone.
- **With `--word` say what you do until then,** and do it. Wait only if it can't be undone.
- The answer to the command says whether there is anything to send. What can't wait goes out as a message as well, and a lead
  that rests is woken by one. The call is printed, with `mode="auto"`: T3 refuses `steer` for a thread that rests.
- 300 letters at most. What needs more goes into a file, `--file PATH`. A line goes to all your machines, so one that looks
  like a password is refused.
- If T3 names nobody who gave you your work, name your lead once: `--to THREAD`, and `--at MACHINE` for another machine.

## As a lead

```sh
harness desk                      # what lies there: first what is open, then the lines
harness desk answer ID "Yes"      # whoever asked reads it at their next step
harness desk take UNIT ...        # dealt with. The next line of that unit comes back by itself
```

Between two steps you read by yourself what is new:

| What | When |
| --- | --- |
| A question, somebody who is stuck, a don't | At once, as a message. If none came within a minute, at your next step |
| Lines | At the beginning of a turn, and then every 10 minutes at most, those that are ready first |

What doesn't fit comes at the next step. Each is shown once, and stays in `harness desk` until it is replaced, answered or
dealt with. If you answer with an ordinary message, whoever asked is reminded once to close it.

**Landing and `harness candidate` name an open don't first and go on.** Nothing is blocked. If it can't be read whether
there is one, they say that.

## The days it has to hold

| Day | What happens |
| --- | --- |
| The lead rests | Whoever says something gets the call that wakes them. If the lead rested only afterwards and nobody has read the line for 10 minutes, its writer hears that once |
| A turn of 40 minutes | Lines at a break. Nobody gets into one long command, T3 can't either |
| A summary | What is open is in `harness desk`, not in the conversation |
| The lead or the agent has moved to another machine | The desk follows, with all that was said before |
| No connection between two machines | The line comes with the next exchange. What can't wait went out as a message |
| A wrong label | A quiet line shows its text at the next break. So something urgent in it is seen, only later |
| An agent without the command, or whose hooks nobody has trusted | It writes messages as always |

## Whether it helps

`harness stats` has a part for each desk: how many messages an hour the lead got from agents before the first line and since,
how many of them were out of date within 45 minutes, and how long the open ones waited until they were read. T3 keeps every
message, so the time before is counted by the same rule.

## What it doesn't do

It sends nothing by itself, sorts no messages and stops nobody. It doesn't know what a line is worth, and never says that
something is done. Lines are kept for 14 days, questions for 90. Each machine keeps only what its own threads have said, in
`~/.local/state/agent-harness/desk/`.
