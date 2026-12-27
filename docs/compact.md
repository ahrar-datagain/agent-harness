# After a conversation is compacted

## After compaction in T3

Claude Code and Codex get the thread title, thread ID, environment ID and lead at the next step.
[The listener](listener.md) lists files by checkout in this order.

1. **Uncommitted files first.** If this is the only open thread bound to a T3 worktree, Git supplies
   the open files in each repository there. This includes new files, staged changes and shell writes.
2. **Files this thread committed.** Each checkout's own HEAD log names its direct commits since the
   thread began. A rebase or cherry-pick does not add the files it brought in. A file still open
   appears only in the first list.
3. **Edits elsewhere.** In a shared checkout or outside the worktree only completed edits recorded
   by T3 for this thread count. These include both paths of a move. Shell writes can be missing,
   and T3 may have deleted older edit records.
   Claims and another writer's changes cannot add a path to this list.

If Git doesn't answer for a checkout, the list says which `git` command has what is missing. What T3 or the harness could not find out
otherwise stands only in the answer of `harness compact files`.

`*` means Git sees uncommitted changes at that path now. In a shared checkout another writer
may have changed the same file since. Check the diff before committing. `?` means status unknown.

As space allows, the listener names up to 60 open files in the thread's own worktree and 20 other
paths in all. It gives the number left in each list. Run `harness compact files` in the same thread
for all of them.

After that [nothing counts as told any more](listener.md#nothing-is-said-twice): the brief comes whole, and every state once again.

Both providers send `SessionStart` with source `compact`. Codex 0.180
[queues that event](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/session/mod.rs#L5541-L5545)
when it installs the compacted history and [runs it before continuing](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/session/turn.rs#L875-L903).
Ordinary steps do no extra bookkeeping. The existing listener registration covers this event.

## A piece begins with a small conversation

A helper that has handed in begins the next piece, or the repair, in a new conversation. It stays the same thread, and T3 keeps
everything that was said before. Nobody orders it, and no rule mentions it. It happens at two moments and at no other:

| Moment | How it is known | How the message gets there |
| --- | --- | --- |
| Its lead gives it a new piece, and its conversation has 100,000 tokens or more | The first lines of the message say so ("your next unit", "New piece: …"), and the helper has handed in | The lead's own `t3_thread_send` is changed before it goes out: `freshContext`, and the packet below the order. The order itself stays word for word |
| A reader's findings come back after the hand-in, whatever its length | The same, or the answer of [its own reader](readings.md) says `FIX`. Then handing in this very commit has to be the last thing that the helper did | From the lead as above. From its own reader at the reader's last hook, because T3 waits for that before it reports the end |

**Handed in** is what a helper has said on the [desk](desk.md#as-an-agent) with `--ready`. A child that has never said anything there has
handed in with the end of its task, also one that was delegated from another machine. One with a thread of its own has done it as well if its
last word to its lead says so at once ("Done", "ready", or our four lines), doesn't say that anything goes on, and was the last thing it did.
A commit alone is none, nor is a question. All of it is over as soon as a new piece or findings have come since, whoever sent them. In
doubt the conversation goes on. **Of its own reader's findings nobody begins anew who has done anything since:** a turn or a message since then, a fourth command, a change to a file,
another line on the desk, or an order that came while the helper was still at the piece before. T3 gives a message that waits the time at which it was sent, so the order for what the helper
does now can be older than its hand-in. On two machines 80 of 122 hand-ins had another turn before their verdict. Whoever doesn't begin anew reads the
findings in the conversation that they are in. Of 134 last words before a new piece in one week 40 were plainly a hand-in.

**With the order it gets a packet** ([`packet.py`](../packages/harness-core/src/harness_core/packet.py)). A program puts it together, never a
model. Its first line names the thread for `t3_thread_read` and the thread of the lead. From the second piece on it asks for the first order of the thread to
be read before anything else, because a lead writes there what holds for every piece. Then comes the message, word for word, and below it:

1. what a person has said about the piece, with the time
2. what the lead has written since the piece began, up to 400 words of each message, and a little of what the helper and others have written
3. at a repair **the order of this piece, whole**, and how it was handed in. At a new piece the order is the message itself, and the piece before
   has its last words
4. the files and lines that are named, with what the helper has changed there, the checkout with everything that isn't committed, and the last
   checks word for word

**Nothing is left out in silence.** Each part has room of its own, so a long order takes none from another part. The last line, "Not shown here", names
what was cut and what is missing, with the way to it: so many messages in the thread, so many commits, the person's older words. Of eight packets from 26 and 27 December 2026
three were for a repair, with orders of 1,200 to 2,000 words. Two of them had nothing of what was decided and one had no order, and none said so.
Now all of it together, made for five of the same threads, has between 700 and 2,600 words, the message and the order with it. Only an order with
which the whole message would be longer than T3 takes (120,000 letters, as T3 counts them) loses its end, and that is named too. If the order of a piece can't be found, that
is said, and no other order stands in its place.

**A note at the end of our own first line says how long the message is.** A message can have every line of a packet in it, also a whole
packet that it quotes or goes on with. By that length it is found again word for word, for example when it didn't arrive and is sent once more. A machine with the version
before looks for the first heading below the message instead, so one that it knows always comes first. If such a machine sends it once more, it has
kept only what stands above a heading in the message itself. So whoever looks whether a message has arrived reads it as each version that was live does, and compares all of them.

**It never happens** in a thread in which a person has ever written or answered something, or that has moved here from another machine: T3
writes all that was said before the move as a person's words, also what agents had written. What an agent sends over a link is no such case.
T3 marks it as an agent's by itself, from the key of that link. Nor while the helper works, waits, asks something, has a command in the background or a helper of
its own at work. Then the message goes as it was. It is only ever added to: nothing is held back and nothing is sent twice. If T3
doesn't take a reader's findings in time, nothing is sent and T3 brings them as always. If it does, T3's own report can still come after
them as a short turn. T3 isn't told to leave it out: as long as it shows the reader at work, the next order goes into the same round, and then the
answer to that one would never come.

**The two may sit on two machines.** Right before the message goes out, the lead's machine asks the helper's one over SSH, in the way of
[`harness handed`](handed-out.md). That one decides, makes the whole message and writes the row, because only there somebody sees how the
helper is at that moment, what it has changed and what it has checked. From the lead's machine comes only what the helper has written to them. A reader's last hook asks the
writer's machine in the same way, and that one sends.

| Day | What happens |
| --- | --- |
| The other machine sleeps: nothing has come from it for three minutes | It isn't asked, and nobody waits |
| It is away, slow or hangs | After 8 seconds the message goes as it was. For the next ten minutes it isn't asked again |
| Its harness is older | It isn't asked. Each machine says with its part in the exchange which version it has |
| It has the packet ready after the time is over | It gives nothing, sends nothing and writes nothing down. The message has gone as it was, once |
| T3 there doesn't take the message | It is [kept](kept-messages.md) as the lead wrote it, without the packet, and comes once |

**No clock is compared** ([`in_time.py`](../packages/harness-core/src/harness_core/in_time.py)). To open a connection and to start a program takes
longer than all the rest. So the other machine first says that it is there, and only then hears how much time is left. Counted from its own word
that is never more than the asker has. And a packet only counts once the asker has said that they take it. When findings go
out, one lock decides between "sent" and "too late". If T3 never says whether it has taken them, or the line breaks after that, its store does.

A question takes about a second over the connection that stays open for two minutes, and three to four with a new one. It is only asked about a
message that one of the two moments could be in, and only by whoever leads the helper, as far as that is known.

**Every piece begins like this,** since 27 December 2026. Before that it was every second one. `harness compact packets` says for all machines together with
how many words a piece begins now and with how many tokens of conversation it began before, what a finished one took before and since, which provider could not begin anew, how long the other machine was asked, and for which reason a message went as it was. Each time is a row in `packets/packets.sqlite3` in the state folder, without a word of what
anybody has said, on the machine of the helper. `packet_pieces` there adds them up for each piece: tokens, steps and how often it came back.
The pieces from before stay in the list for 90 days. One that was under way when that changed counts by how it began.

| | Begins anew | A lead there sends the packet along |
| --- | --- | --- |
| Claude | yes | yes |
| Antigravity | yes | yes. T3's tools have one name there, so its hook sees every call of them |
| Codex | yes | once a person has approved the entry `PreToolUse`. Its last hook has 5 seconds in all, so on a busy machine a reader's findings can come as always |

What it doesn't reach: a thread that has moved to another machine, and a reader of Codex whose writer sits on another machine than it does, if no connection is
open there: 3.4 seconds are too short for a new one.

## Claude Code checkpoints and advice

Claude Code compacts a conversation when its context reaches a fixed
threshold, often in the middle of a task. `harness compact` makes every
summary keep the working state, and outside T3 tells the agent when a
finished task or a commit at large context is a good point to compact.

It never ends a turn and never blocks a compaction. It sends nothing anywhere, but
for one question to Colophon after a new ticket: [which number is new](work-tickets.md#what-was-found-harness-work-add).
Claude Code's own auto-compaction stays the safety net.
Scheduling a compaction at a logical point belongs to the host that owns the
conversation (for example a T3 Code client sending a bare `/compact` between
turns), not to this hook.

## What runs

| Event | Behavior |
| --- | --- |
| After each step, asked of [the listener](listener.md) | Records the last commit or finished task. At a verified logical point with context at or above the advice threshold, adds advice for the agent, once per step of further growth. Not in T3. |
| PreCompact | Adds fixed summary instructions (what to keep and drop, and word for word the lines that the next steps need) and the checkpoint counts. Never blocks. |
| PostCompact | Resets the advice baseline for that native session. |
| SessionStart (`compact`) | Counts edits from zero again. It says nothing to the agent. |

A logical point is one of:

- a task that `TaskUpdate` has set to completed.
- one direct foreground `git commit` whose output has exactly one commit
  summary line. Leading `cd dir &&` and `git add ... &&` steps and a `$(...)`
  message are fine. Nested shell scripts, other chains, `;`, `||`, pipes and
  dry runs (`--dry-run`, `--short`, `--porcelain`) do not count.
- a `git commit` that Git's own log shows. This is for `-q`, where Git prints no
  summary, and for a commit with other steps around it. The commit has to be in
  the log of the folder that the command names, made during this call, and its
  subject has to stand in the command, as a whole line or between quotes. So what
  somebody else commits in a shared folder does not count. Nor does an amend
  without a new message, a message from a file, a dry run, a commit that counted
  already, or what a rebase or cherry-pick replays. How far back it
  looks goes by the last step of the same agent.

Context size is read from the tail of the session's own transcript, counted
the way T3 Code counts it. The hook never reads across a compaction, and
ignores samples older than the last compaction. When it cannot tell, it
gives no advice.

In a plain terminal the advice also shows to the person as "a good time to
run /compact". Inside T3 Code (`T3CODE_THREAD_ID` set) there is none: T3 sums
up by itself. In a native subagent the advice suggests ending with a short hand-off
report if more of its assignment remains.

## Data it keeps

The checkpoint holds the kind and time of the last logical point and the last
commit id. It holds no commit subjects, commands, paths or tool output.
The list of files above is read on demand. Checkpoints live in the
harness state directory under `compact/sessions/`, named by a hash. Inside
T3 Code the checkpoint follows the T3 thread, so a prepared compaction copy
with a new native session finds it. Advice bookkeeping follows the native
session. A subagent has its own checkpoint and advice counters.

For a commit without a printed summary the hook starts `git reflog` in that
folder, reads at most 20 lines and keeps the id alone.

The hook reads a transcript only when it is the session's own file
(`<session_id>.jsonl`) directly inside a project folder of the installed
Claude home or of `CLAUDE_CONFIG_DIR`, after resolving links. Homes that
link their `projects` folder to a shared one work. It opens the file
without following a final link and reads at most 256 KB.

## Set up

[Each installation](release-check.md#refresh-installed-hooks) has Claude Code ask [the listener](listener.md) at these moments. If its settings don't say when it
compacts, the installation also writes `autoCompactWindow` = 500,000 there. A value that is there stays. These commands show
and change the thresholds:

```sh
"$HOME/.local/bin/harness" compact show
"$HOME/.local/bin/harness" compact add --dry-run
"$HOME/.local/bin/harness" compact add            # advice from 200,000 tokens, then every 50,000
"$HOME/.local/bin/harness" compact add --soft 200000 --step 50000
"$HOME/.local/bin/harness" compact status
"$HOME/.local/bin/harness" compact remove --dry-run
"$HOME/.local/bin/harness" compact remove
```

The thresholds are saved, so `status` and later `add` calls keep them.
`status` prints the configured auto-compact windows it can read (top level,
per model and `CLAUDE_CODE_AUTO_COMPACT_WINDOW`) and warns when Claude would
compact (window minus about 33,000 tokens) at or before the advice point. It
cannot see per-launch flags or provider overrides.

These advice settings apply only to Claude Code. Install once into the settings file that all
your Claude homes load. A file named `disabled` in
`<state>/compact/` disables the advice and checkpoint hooks. While it exists, `status`
reports disabled and exits 3. Re-registering keeps the switch in place.
If an install or removal is interrupted, preview the original command with
`--dry-run` and retry it. The installer recovers only its own staged write.

`remove` unregisters legacy commands and deletes their checkpoints and saved thresholds.
Where the listener has replaced those commands, it keeps running and retains this state.

Subagent compaction hooks need Claude Code 2.1.323 or later. Earlier versions
omit `agent_id` there, so a subagent's compaction could touch the main
agent's checkpoint.

## Limits

- Advice is advice. The agent can ignore it, and it cannot trigger a
  compaction itself.
- A prepared T3 compaction copy that is later discarded can still reset the
  shared edit count.
- Task tools are off by default on some models. Without `TodoWrite` or task
  tools, only commits are logical points.
- Codex gets the thread and file list only. Antigravity has no compaction hook here.
