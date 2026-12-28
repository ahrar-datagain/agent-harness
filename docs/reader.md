# An agent that waits for nothing hears of it before the person does

At the end of a turn a fresh small model compares the agent's message with what the person typed last. If the message waits for
something that the agent could do itself now, the agent gets one line and goes on:

> Before you stop: they wrote "install it today" (27 Dec, 00:46). Your message says "shall I install it now". If that is yours to do
> now, do it. If not, say in one sentence why. This is a check by the harness and no new permission.

`harness reader` shows how many ends were read, what that cost, how many points led to work, and the last ten points with what
followed. `--days` goes further back, `--json` gives every row. It counts this machine only. One line holds how often a person objected in
the week before it was on in every thread against the last week since, for all projects on all machines, from what
[`harness numbers`](numbers.md) has counted anyway. It can't say which of the changes of that day it was.

## Which ends are read

All of these have to be true. The program knows each of them at once, so nobody waits for a model where one isn't:

- A person has typed something in the thread in the last 24 hours, answered on a card or refused a request. That they let a command run is
  no word about anything else. Messages from agents, plans and the harness never count.
- The turn ended by itself: not stopped, not failed, not at a limit of the account or of the provider's own.
- Nothing waits for the person: no card, no approval, of whatever kind. One from before they wrote last doesn't count, they have passed it by.
- Nothing of its own runs in the background, and no command that it has [handed out](handed-out.md). No message waits in the queue.
- They have said something new since the last line that this thread got. All that they had said before was weighed then, so no thread is
  sent back twice for the same thing, whoever else has written in between.

Helpers at work don't keep an end from being read: a lead nearly always has some, and asks the person things that have nothing to do with
them. The model gets their titles, so that it knows what is in hand.

The model gets the person's last ten words (9,000 characters at most, passwords taken out), each with its number, and the agent's message,
each with its time. A word is what they typed, what they chose on a card with the question, or what they refused. It has no tools, no rules
and no session, and all of it ends after 20 seconds at most.

## When the agent hears nothing

In doubt it hears nothing. A wrong line makes an agent do what the person no longer wants, and that is worse than ten that are missed.

The model names the word it means by its number, and the program looks into exactly that one. There is no line if

- the copied words don't stand in that word, or stand there in two sentences, or their sentence is longer than 400 letters. The line quotes
  whole sentences only, a point of a list with all that stands above the list: "don't" and "only when" are a part of what was said. "1.",
  "e.g." and "..." end no sentence,
- the word is a no, or the person has said something later that changes, limits or answers it,
- it was chosen on a card in a helper's thread. There T3 doesn't say whether a person or an agent has chosen it, so it only counts against,
- the agent asks whether a picture, a page, a draft or a text is right as it is shown, or which of several to take. Only a person can look at
  it, and a wish for the thing is no yes to a picture of it,
- the sentence is the agent's own, which the person has pasted back to answer behind it. What they chose on a card is their answer,
- the model is less than 45 % sure, so it only guesses,
- a second look finds something against it. It gets the same and the point, and only looks for that: taken back, under way already, or only
  the person can do it. It is asked only where there would be a line, in about one of 30 ends,
- somebody has written or clicked meanwhile, or the thread works again,
- it is about something left open, and not about waiting. Such a point is only noted in its row. On recorded ends the person came back to
  5 of 28 of these, and to 13 of 26 where an agent waited. Counted as often as such ends really come, saying them would do harm for certain. The bench goes on comparing them,
- no answer came: too late, no room, no network, or not in the agreed form.

The turn then ends as it always did, and the row in the store says why. A line is written down before it is sent, so if anything breaks in
between it is never said rather than said twice.

## How the line arrives

| Provider | Way | What the person sees |
| --- | --- | --- |
| Claude | The answer to `Stop`. The turn goes on. It may wait up to 20 seconds, and only at the ends above | Nothing of the line. T3 folds the first message away, so the line asks the agent to say again what counts from it |
| Codex, Antigravity | The turn ends. A message comes into the thread a few seconds later, if it still rests | The message, as one from the harness |

A person has approved Codex's entry with five seconds, and changing it would end the approval. Antigravity names no last message in its
event, so the reader takes it from T3 once the turn is written down there.

## What is kept

One row for each end, in `reader/readings.sqlite3` in the state folder, for 90 days and only for the owner: time, thread, project,
provider, model, tokens, seconds, what was raised, why not, and what the agent did next (went on with work, answered why not,
nothing). Only the turn that got the line says that. If it was broken off, it stays "not known yet". An end that isn't read is a row
too, without a model and with the reason.

Until 27 December 2026 it was on in every second thread only. The column `half` is left from that: 0 is an end in a thread without it, and
nothing shows those any more. Every new row has 1, so a machine that goes back to the version before can still read them.

## For whoever changes it

- The two questions stand in `reader.QUESTION` and `reader.AGAINST` and in [the plan](plan-background.md#the-question-of-the-reader), with the numbers
  of their trial. Change them only together with a new trial: `harness bench try harness_core.reader:on_bench --at end`. The model reads
  the date: a trial on older ends has to say when the message was written, or "until tomorrow" is over.
- `ask.ask` asks any closed question the same way: JSON back, and nothing of it goes on afterwards. The model and why it was chosen
  stand in `ask.toml`.
- A part of `Stop` that needs time calls `ask.holds()`, and `ask.ready()` as soon as nobody has to wait. All other ends stay quick.
