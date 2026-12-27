# An agent that waits for nothing hears of it before the person does

At the end of a turn a fresh small model compares the agent's message with what the person typed last. If the message waits for
something that the agent could do itself now, the agent gets one line and goes on:

> Before you stop: they wrote "install it today" (27 Dec, 00:46). Your message says "shall I install it now". If that is yours to do
> now, do it. If not, say in one sentence why. This is a check by the harness and no new permission.

`harness reader` shows how many ends were read, what that cost, how many points led to work, and the last ten points with what
followed. `--days` goes further back, `--json` gives every row. It counts this machine only.

## Which ends are read

All of these have to be true:

- A person has typed something into the thread in the last 24 hours. Messages from agents, plans and the harness never count.
- The thread is in the half that has the reader. Its ID decides that (`halves.with_it`), so it stays the same for its whole life.
- The turn ended by itself: not stopped, not failed, not at a limit, not with a question on a card, and no message waits in the queue.
- It doesn't go on because of an earlier line already.

The model gets the person's last ten typed messages (9,000 characters at most, passwords taken out) and the agent's message. It has no
tools, no rules and no session, and it ends after 20 seconds at most.

## When the agent hears nothing

The program checks the answer. There is no line if

- the copied words don't stand in the texts,
- the model is less than 60 % sure,
- the thread was reminded of the same words before,
- somebody has written meanwhile, or the thread works again,
- it is about something left open, and not about waiting. Such a point is only noted in its row. On recorded ends the person came back to
  5 of 28 of these, and to 13 of 26 where an agent waited. Counted as often as such ends really come, saying them would do harm for certain. The bench goes on comparing them,
- no answer came: too late, no room, no network, or not in the agreed form.

The turn then ends as it always did, and the row in the store says why.

## How the line arrives

| Provider | Way | What the person sees |
| --- | --- | --- |
| Claude | The answer to `Stop`. The turn goes on. It may wait up to 20 seconds, and only in the threads above | Nothing of the line. T3 folds the first message away, so the line asks the agent to say again what counts from it |
| Codex, Antigravity | The turn ends. A message comes into the thread a few seconds later, if it still rests | The message, as one from the harness |

A person has approved Codex's entry with five seconds, and changing it would end the approval. Antigravity names no last message in its
event, so the reader takes it from T3 once the turn is written down there.

## What is kept

One row for each end, in `reader/readings.sqlite3` in the state folder, for 90 days and only for the owner: time, thread, project,
provider, half, model, tokens, seconds, what was raised, why not, and what the agent did next (went on with work, answered why not,
nothing). An end in the other half is a row too, without a model. So both halves can be compared.

## For whoever changes it

- The question stands in `reader.QUESTION` and in [the plan](plan.md#the-question-of-the-reader), with the numbers of its trial. Change it
  only together with a new trial: `harness bench try harness_core.reader:on_bench --at end`.
- `ask.ask` asks any closed question the same way: JSON back, and nothing of it goes on afterwards. The model and why it was chosen
  stand in `ask.toml`.
- A part of `Stop` that needs time calls `ask.holds()`, and `ask.ready()` as soon as nobody has to wait. All other ends stay quick.
