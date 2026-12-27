# A message that didn't get through is kept

**What an agent writes to a thread on another machine arrives there once, also if T3 there is away just then.** T3 on each
machine renews itself about once a day and is away for some minutes. In eight days of December 2026, 191 messages from two
machines to a third one failed for that reason, and 155 of them never arrived as they were written.

Nobody has to do anything for it. There is no command and no switch.

## What the sender reads

Between two steps, once:

```
What T3 could not bring to another machine:
- Your message to "THE THREAD" on MACHINE of 08:21 IST, "Its first words…", did not get through, or T3 lost the answer. The harness has
  kept what you wrote and brings it there as soon as T3 there answers. Don't send it again, and you need not look.
```

Of many messages it names five and counts the others. After that nothing more, unless something is wrong. T3's own answer to the call says "tell the user the outcome is unknown". This line
takes its place.

| When | What the sender reads |
| --- | --- |
| It is still not there after an hour | Once that it is on its way, and why it isn't there yet. Whoever rests is woken for it |
| A day is over | That it was NOT delivered, and why. It is up to them again |
| The thread is settled, archived or gone, or is a child that has done its task | The same, at once. Nobody there is woken |
| Its address can't be read there, or with the lines around it it has more than 118,000 letters. T3 takes 120,000 | The same, at once. All others go on |
| It can't be kept: T3's record of it was cut (long calls of Antigravity), it is a command such as `/compact`, it asked for a fresh session, for data or for `restart`, or this machine has no way to that one | That, with the request to send it again |

If they have moved, the line follows them. A message that is up to them again goes to whoever has taken over.
A thread that [T3 itself has settled](handed-out.md#when-t3-itself-settles-a-thread) counts as open.

**Claude reads it with the call that failed or one step later, the others within 20 seconds of work.** Codex runs no hook after a call
that has failed, so there it comes after the next one that works.

A message around which the harness had put [a packet](compact.md#a-piece-begins-with-a-small-conversation) is kept as its sender wrote it. The packet was
true for that moment only.

## What the other thread reads

One message, as soon as T3 there has run for two minutes:

```
From another agent, not from your user. T3 on this machine did not answer when it was sent, so the harness has kept it and brings it now.

[5c689b] Thread mcp:… "ITS TITLE" on MACHINE wrote this at 08:21 IST, 6 min ago. An answer goes there with `t3_thread_send(…)`.

The text.
```

- Several for one thread come together, in the order in which they were written, as many as fit into one message.
- **Nothing goes before what the same sender wrote earlier to that thread** and is still kept, also if the thread has moved meanwhile.
- If the sender has written to it directly since, it says when, and that the newer one counts where the two differ.
- A thread that works gets it as [every message in T3's queue](waiting-messages.md), so between two steps.
- While a thread waits for a person's answer or for the click that moves it, the message stays where it is. T3 would take it for the
  answer.
- A thread that has moved gets it where it is now.

## Why it never comes twice

**The store of the T3 that it is for decides, right before it is handed over.** If it has the same text from the same sender, the message
has arrived, and nothing is handed over. A sender who has moved is known under both addresses. It is one search in T3's index of what others wrote to a thread, by thread and time.

- **The sender sends the same words again, and that gets through before the kept one:** the kept one is dropped. It waits for a minute
  after the failure, so that whoever repeats it at once is quicker.
- **That gets through after the kept one:** it can't be called back. Whoever gets it reads that the two are one message.
- **The same words fail once more:** they are the same message, also within an hour after it was handed over.
- **T3 lost the answer (HTTP 524 and the like):** the call can still land. So nothing is handed over until five minutes after it began.
  The latest one landed after two.
- **The answer to the hand-over itself is lost:** the message has an ID in its first line, and the next try finds it.

T3's `clientRequestId` doesn't do it alone: T3 mixes the session of the sender into it, and after a restart there the same number is new.

## How often it is tried

- The first time a minute after the failure. After that every minute, from ten minutes on every five, and after an hour every ten, by the
  age of the oldest from that sender to that thread. So one that waits for a person holds up no other. One visit over SSH takes along all that waits for that machine, and costs T3 nothing while it is away.
- **If somebody has stopped that thread since you wrote,** it gets the message once it goes on. What you write after the Stop is brought.
- **T3 is left alone for the first two minutes after it has begun. Then at most five threads get something in a minute,** whoever
  has written to them. So forty messages to twenty threads are there within six minutes.

## Which T3 is asked, and what it says

**The harness asks the T3 that runs on that machine, not the `t3` in the path** (`move_there.t3_program`, for all that it asks of T3).
The two can be different, for example if the running one came with an app. An older command refuses a newer store: on 26 December
2026 no message of ours reached a machine for hours, and nobody could see why. The harness checks that T3 holds the
lock on this home's store before trusting the saved process number. Another home's T3 could have taken that number.
For a standalone server it uses the running executable. For a desktop app it uses the command the app writes itself,
`~/.t3/bin/t3`. If the lock is free or an update has removed the running file, it falls back to the command in the path.

- **If T3 says no, its own reason goes back with the message,** in one line. The sender reads it after an hour, or when the day is over.
  What looks like a password or a key is left out, and so is everything about a sign-in.
- **If the two have different versions, or the one in the path doesn't start,** that machine says it once on the desk of whoever leads the harness, for all who type `t3`
  themselves. It doesn't change that by itself: the file belongs to T3's installer or to a person, and T3 clears its old folders away, so
  a link of ours could soon lead nowhere.

## Where it lies

Only at the machine of whoever wrote it, in `~/.local/state/agent-harness/kept/`, until it has arrived. It goes over SSH to the one machine
that it is for, in the way of [`harness handed`](handed-out.md), and never into the list of all machines. So the names in `host.toml` have to
reach each other. The other machine notes only the ID and a checksum of what it has handed over, for two days.

- What failed is found in T3's own record on that machine, so a restart there loses nothing. Every thread is looked at in which something
  happened in the last hour, also one that is settled or done by now.
- A call that broke off in the 15 minutes before T3 began there, or in the first minute after it, counts as one whose answer was lost:
  the restart has ended it. One that a person has stopped at another time is left alone.
- T3 sometimes drops an index with an update. Without the ones that this goes by nothing would be kept, so `harness doctor` asks for each
  index that our code names (`t3.indexes`), and [once an hour](listener.md) what it finds goes to a desk.
- An older harness on the other side can't take a message. It stays kept and is tried until that one is updated.
- What failed before this was installed is not sent any more.

## What it doesn't do

It is only for `t3_thread_send`. A launch or a delegated task that didn't get through is still up to whoever asked for it. So are messages
with files, which T3 doesn't take to another machine.
