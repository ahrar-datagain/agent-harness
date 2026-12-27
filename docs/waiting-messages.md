# Messages that wait in T3's queue

A message to a thread that is working can end in T3's queue. T3 gives the thread one of them for each turn, and a turn can
last for hours. **Once one has waited for five minutes, T3 queues every automatic message to that thread.** So they pile up,
and nobody notices. On 24 December 2026 two threads had 17 and 15 of them waiting, the oldest for hours.

Nothing here changes T3's store. It is only read.

## What the thread reads

Between two steps, each message in full once, the oldest first:

> Messages wait for you in T3's queue. T3 itself would bring only one of them, after this turn.
>
> From an agent, not your user: thread mcp:… "Its title", 3 h ago:
> The text of the message.
> -> Take it into this turn: `t3_queue(action="promote_to_steer", …)`. If it is of no use any more: `t3_queue(action="cancel", …)`,
> and it is gone from this thread.
>
> Each that you don't drop comes once more as a message of its own, soon if you take it in, else after this turn. It is the same
> one: don't do it twice. What you take in has left the queue. A command that runs when it comes may be moved to the background,
> where it goes on.

The first line and the last paragraph come [once in a conversation](listener.md#nothing-is-said-twice), the messages always.

**A message that would take the thread back to a provider it has left has no such call.** Most messages follow the thread. But with
what its user has typed, and with what was to go into a turn that ended before it was read, T3 keeps the provider and the model
that the thread had then, and takes it back to those. On 26 December 2026 a reader whose account was empty was taken back to it that
way, 17 seconds after it had gone on with another one. So the note says why, and:

> -> Don't take it into this turn: it came when you worked with Gemini (gemini-4-neon), and T3 would take you back to that. Do what
> it says, and drop it only once that is done: `t3_queue(action="cancel", …)`.

In this order, because one that was dropped first is lost if the turn is cut off. What the user has typed and what has an
attachment is not dropped. **If the thread has left a provider because its account was empty, [its messages go along](desk.md#an-empty-account)**
soon after, those of the user too. Then the ordinary call is right again.

A drop hides the message for both sides. User messages have no drop call.
You get one warning if a Claude or Codex sender withdraws a message you saw.
You get none for Antigravity senders or messages you remove yourself.

If one still waits ten minutes after that, one more line says how many, since when, and the calls. It comes again only when another one is
the oldest. As soon as the old ones have left the queue, T3 lets automatic messages through again.

| Provider | When it reads | Its own entry |
| --- | --- | --- |
| Claude | After each step, once for all calls that ran side by side | none, [the listener](listener.md) brings it |
| T3 Antigravity | Before each call of the model | none, the listener brings it |
| Codex | After each tool. Hosted ones such as web search start no hook | none, the listener brings it, once a person has approved [its entries](listener.md#where-a-hook-has-to-be-a-program) |

- T3 is asked every 20 seconds for each thread at most, and at the beginning of each turn. In between
  nothing is started for it. The listener only looks at each step whether T3 has just called a helper
  [cancelled](#cancelled-of-a-helper-that-works-on), which takes 2 ms.
- A message that its sender has changed since is shown once more, and says so.
- What does not fit comes at the next step. Of a very long message the beginning is shown, with the call that reads the rest.
- One that was sent for a later turn on purpose says so.
- **Nothing is lost by following the calls.** One with an attachment is never to be dropped, because only T3 can hand that over.
  Some only T3 can deliver: the result of a child, and one that asks for a fresh session or for a result as data. They are shown
  without a call. A message such as `/compact` says that T3 carries out a command itself.
- **A short task is done at once.** T3 calls every message to a child of another thread a task and gives each a turn of its own. On 25 and
  26 December 2026 125 of them waited for more than ten minutes on one machine, the longest for 136, and half of those that got their
  turn were over within a minute. So what is short, or about what the thread is doing, it does now, tells the sender in one line what came
  of it if it asks for something, and only then drops it, [with a call of ours](#cancelled-of-a-helper-that-works-on). A new piece of work stays in the queue
  and gets its own turn, and so does the order for [a reading](readings.md), because its verdict counts only at the end of its own turn.
- A helper inside the turn sees nothing.
- If T3 cannot be read, the step goes on without this, and `harness radar` names it.

**Nobody can reach a thread inside one long command, or one that waits for an answer.** T3 itself cannot either.

## What the sender reads

Once a day in each thread, after you send your lead a status update, the hook suggests the `harness desk say` call
for next time. It looks for a commit ID or words such as “ready” and “handed in”. It skips questions, warnings and
messages that start a separate task. This is advice after the call. It changes no delivery and keeps only the day.
You can see the [latest lines across the project](desk.md#all-the-units-of-a-project) with `harness desk units`.

If T3 answers `queued` to `t3_thread_send`, the sender gets one line with what becomes of the message, once for each thread:

> "REVIEW K3" reads your message at one of its next steps. Nothing to do.

That is said only if a hook has shown that thread its queue before, here or on its machine. Otherwise it says that the message comes when
the present turn ends, with the call that makes it part of the turn, for what can't wait. If the recipient has taken the message in
meanwhile, the call fails, and nothing is lost by that. The line also says when nobody reads the message: no turn runs there, or
somebody has stopped the thread. If the call would take the recipient back to a provider it has left, the line says to leave the
message in the queue.

**If the recipient stands still because its account is empty, the sender hears that right after sending.** T3 itself only says that
a turn has begun, and that one ends within seconds. On 26 December 2026 three agents wrote to such a reader, and none of them knew.

> "REVIEW K3" stands still since 12:12 IST: Gemini's account has no room left. It goes on by itself in 2 h at the latest, at
> 14:44 IST. Your message is kept, and it reads that as soon as it goes on. So don't wait for it now, and send no second one. If
> it can't wait, write to its lead "Bills": `t3_thread_send(…)`.

This is what [the desk](desk.md#an-empty-account) of its lead says too, also for a thread on another machine, with how long ago that
machine has said it. Nothing is said to whoever has just given the thread another provider.

If the message did not get through to another machine at all, [it is kept](kept-messages.md).

## "Cancelled" of a helper that works on

As soon as the message of a task leaves the queue without a turn of its own, T3 tells whoever leads the helper "Delegated task … [cancelled]". That
reads as if the helper was stopped, and it begins a turn of the lead. In the three days before 27 December 2026 it was said about 620 times on one machine,
to six leads, and of 716 such helpers nobody had stopped one.

- **`harness radar drop RUN` takes a message out so that nobody hears that.** It takes the message out, and in the next moment tells T3 that nobody
  waits for this task (`delegated_task.completion-delivery.dispose`), in one connection of under two seconds (`move_t3.drop`). In that order, because
  T3 never takes this word back and wouldn't tell how the task ends either. If anything fails in between, the lead hears "cancelled" with the line
  below, and never nothing. There is time for it: of 160 such messages T3 told the lead of the quickest after 90 ms, and after 1.4 s on the busy
  machine. Our word is there after 25.
- **It drops only what was read.** If the sender has changed the message since it was shown, it stays, and the answer has it as it stands now. The same
  for one that was ever changed if nobody here knows when it was read: another hook or T3 itself has shown it, or the note is from a version before
  27 Dec 2026, which wrote its own time then. If the change comes in the very moment in which the message goes, whoever dropped it gets the new
  text. A thread drops only its own messages, and none that its user has typed. A shell that doesn't say which thread it belongs to drops none.
- **If T3 says it all the same,** the lead reads beside it, at its next step (`waiting._works_on`):

  > "REVIEW K3" works on. It has read your message of 12:12 IST and taken it out of its queue, and T3 calls that "cancelled".

  That happens when a message is taken into the turn that runs, when somebody drops one with T3's own call, and for a helper on another machine. Of
  that one it is said once its machine has been heard after the "cancelled", for an hour at most. Until then nobody here knows whether it works on.
- **Whoever was really stopped is still called stopped.** T3 calls a turn that somebody has ended "interrupted", and says why it never began one. Of those
  nothing is said here, and nothing of a helper that was stopped after its message had gone: how it is comes from the same look as the "cancelled".

## What everybody sees

`harness radar` names each thread, on all machines, whose oldest unread message has waited for longer than 15 minutes. `harness
brief` has the first three, in the main folder of a project. What a thread has been shown doesn't count, though T3 keeps it in
its queue. If nobody works there, after a stop or an error, all of them count: it has done nothing about the last ones either.
**Other machines get the number, the age, whether the thread was stopped and whether one of them would take it back to a
provider it has left, never a text and never a sender.**

Nobody hears of it at the start of a conversation any more: of 100 who did, three or four looked. **What nobody has read for an hour lies on one
desk instead,** that of whoever leads the project of the thread, until it is read or dropped (`waiting.unread`, once an hour on the machine
of the thread).

## Another hook that does the same

Where a machine already has one, `host.toml` says where it keeps what it has shown:

```toml
[waiting]
others = ["~/.local/state/FOLDER"]
```

There it has one `THREAD.json` for each thread, with `last_read` in seconds, written at each look and also if nothing waits, and
`shown` by the ID of the queued run. In the name of the file everything but letters, digits, `.`, `_` and `-` is a `_`. As long as that hook looks whenever this one does, this
one stays silent for the thread. It does not matter for which projects or providers the other one is there. If it stops, this
one speaks at the next look, and does not repeat what was shown.

## The hooks

[Each installation](release-check.md#refresh-installed-hooks) sets them. One of its own has only what comes after a card. **In Codex** a person
has to approve it as well, under `/hooks`. `harness doctor` says when they are missing or not approved, and what Codex doesn't
hear until then.
`HARNESS_RADAR=0` switches them off as well.
