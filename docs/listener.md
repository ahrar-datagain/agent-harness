# One listener for all hooks

`harness listener` shows availability, time per step and cost by part. `harness doctor` and `harness machines` include the average.
The installed harness starts `harness-listener.service` on Linux or `agent-harness.listener` on macOS.
Workers share loaded code and reopen replaced stores. Only local requests with the user's key reach them.

## What is asked when

| Provider | Event | Work |
| --- | --- | --- |
| All | `SessionStart` | [The rules for whoever leads](shared-rules.md#whoever-leads-others), to them alone. Brief, migrations and other threads. After compaction, Claude and Codex also get [their thread, lead and files](compact.md#after-compaction-in-t3). Claude restores its checkpoint |
| Claude | `PreToolUse` for `t3_thread_launch` and `delegate_task` only | [Place a helper](neighbours.md#a-new-thread-goes-to-the-machine-with-the-most-room) within 14 seconds. Discard late decisions |
| All | `PreToolUse` for `t3_thread_send` only | Let a helper [begin a piece with a small conversation](compact.md#a-piece-begins-with-a-small-conversation). Any other message goes on after a few milliseconds |
| Claude | `PostToolBatch` | Messages, delivery, conflicts, migrations, scale, compaction, tickets, completed commands and leftovers |
| Codex | `PostToolUse` | Messages, delivery, conflicts, migrations, scale and the local clock |
| Claude and Codex | `UserPromptSubmit`, `SessionEnd` | Say the [lessons](memory.md#a-lesson-at-its-moment) that another agent's order lacks, and report messages, scale risks and migrations at a prompt. Release claims at the end |
| Claude | `PreCompact`, `PostCompact` | Supply plain summary instructions before compaction and reset advice afterward |
| T3 Antigravity | `PostToolUse` on file writes and edits | Record changes and queue advice |
| T3 Antigravity | `PreInvocation` | Say the lessons that an order lacks. Deliver messages and queued advice. Check the initial prompt and migrations |
| All | `Stop`, also Claude `StopFailure` | Notify the caller. In a thread in which a person has written, [read the end in their place](reader.md). A reader that ends with `FIX` is held until its writer [has the findings](compact.md#a-piece-begins-with-a-small-conversation), mostly 2 to 3 seconds |

The separate [card hook](waiting-messages.md#the-hooks) enforces vault rules even during outages.

## Where a hook has to be a program

Claude posts directly except for `SessionStart` and `PreCompact`. These two events and the Codex and T3 Antigravity hooks
use a Bash client at `listener/ask` in the state folder. The listener installs it from `listener_ask.sh`.
A missing listener gives an empty answer immediately (`{}` for Antigravity). Standalone Antigravity profiles stay untouched.

T3 runs all its Codex threads in one program whose environment names none of them. The worker finds the thread of a session in
T3's own store (`t3_runs.thread_of`). Without that a Codex thread hears nothing of what waits for it.
**The hourly look begins an hour after the last one began or ended,** whoever did it, and not at the full hour. So a new release, a
listener that was away and a laptop that slept lose none: it comes within a minute after they are back. After more than two and a
half hours everything looks late, so that look says and changes nothing, and the next one comes ten minutes later.
Once an hour the last finished step of each running thread is compared with our last look at it (`waiting.unheard`). If that is
more than a quarter of an hour behind, the lead of the harness gets one line, until the steps reach us again.

In Codex review the six `agent-harness-listener-v1-` commands under `/hooks`. Each calls
`/bin/bash <absolute-client-path> codex <event>`. The timeout is 20 seconds for SessionStart, 15 for PreToolUse, one for
SessionEnd and five for the rest. Releases keep these entries stable. Until all six are approved the old
commands remain. The next install or `harness doctor --fix` clears their slots without shifting other approvals.
Start a fresh Codex session.

## Nothing is said twice

Every text of a hook leaves through one place, `Front.reply`, on all three providers. There `said_once` remembers for each
conversation, and for each helper in it, what it has been told. On 26 December 2026 the numbers of the migrations were said 11,506
times on two machines. Each part had decided by itself whether it speaks, and none knew what stood in the conversation already.

| Kind | Which | What is said |
| --- | --- | --- |
| How something stands | the parts in `said_once.STATES`: brief, migrations, other threads, same file, scale, commands, where a message went, lessons, the rules for whoever leads | Each line once, and again when it says something else. Times, ages and counts alone are nothing else |
| What has happened | every other part: a message, a verdict, a result, a finding | Always, as it is. Only its explanations (`said_once.once`) come once |
| The time | `clock` | At the start of a turn, and after five minutes |

It begins anew with a new conversation and after a summary. After a resume it goes on, so the brief says only what has changed.
Gemini gives no sign of a summary, so there everything counts as new after three hours. What a listener knows it saves once a minute
and hands over to the next release. If that can't be read, everything is said. An answer that comes after whoever asked has given up
doesn't count as told: it comes with the next step.

**One answer has at most 9,500 letters,** because Claude puts a longer one into a file that nobody reads. What doesn't fit comes with the next
answer, at whichever event, and only then counts as told. A state that is longer than that alone goes out in several.

**A new part counts as something that has happened** until it stands in `STATES`, because a message that is swallowed costs more than a
line that comes twice. Three marks stand before a line where that isn't enough: `once` for an explanation, `EVERY` for what is to be
said each time, and `about` for something that can go back to how it was. A program that prints by itself takes them out with `plain`.

## A new check

Register a function in `listener_work.PARTS` for each relevant provider. Put urgent answers first.
Use the requesting agent's environment (`PASSES`) and keep per-session state outside the worker.
New events need a deadline in `listener.LIMITS` (HTTP) or `ASKS` (Bash). List replaced entries in `harness_cli.listener.GONE`.
A normal step waits up to 12 ms and a prompt up to 20 ms. Late text follows at the same agent's next step. Stuck workers are replaced after ten seconds.
Claude's `Stop` waits until a part has said that it needs more time (`Ask.holds`) or that nobody has to wait (`Ask.ready`), mostly a few
milliseconds and at most 0.25 seconds. Five of them can be held for up to 20 seconds each. Others go on. Their waiting is counted apart,
as `Stop read`. What such a part says together with `go_on` makes Claude go on instead of ending its turn.
Only a ready answer waiting for Git gets extra time. All its scans share 160 ms, with up to 30 ms
more to verify the files. If Git is still busy, findings carry their check time and a clean reply waits.

## A command over ssh that nobody waits for any more

sshd doesn't end a command without a terminal when its caller is gone. A long search then reads on for nobody and slows down
everybody else. Every Linux machine looks for these once a minute (`leftovers.forgotten`, two milliseconds). One is forgotten if
all three are true:

1. Its topmost program was adopted by the system or by the manager of this user.
2. It runs in a session of ssh.
3. Nobody can receive anything from it: no process has its pipe open for reading, and it writes no file.

| It | What happens |
| --- | --- |
| only reads: `grep`, `rg`, `ugrep`, `find`, `bfs`, `du`, alone or with plain filters such as `sort` and `head` | After a minute it is ended, with all that it has started |
| does or may do more: another program, `find -delete`, `rg --pre`, a loop or `$(…)` in its shell | It is never ended. After ten minutes whoever leads that project gets one line with its number. The line goes when it is gone |
| writes into a file or to a program that is still there, or runs under `nohup` with its output in a file | Nothing. It is looked at again each minute. What `sort` lays down for itself doesn't count |

What was ended last is in `forgotten.json` in the state folder. Only the names of the programs stand there and in the line, never what
they were started with, because a password can stand anywhere in that. The line has the call that shows it. A caller with a shared connection (`ControlMaster`) is gone only
when that connection is. To end your own far command with you, start it with `ssh -tt`, or give it a `timeout`.

## What only one machine wants

Configure local behavior in `host.toml`.

```toml
[listener]
clock = "Asia/Kolkata"
leftovers = ["/usr/bin/python3", "~/tools/clean.py", "left"]
light = true

[listener.run]
"~/work/project" = "./run-on-worker.sh COMMAND"
```

Cleanup receives `{"pids": [[pid, start]], "scope": …, "session": …, "agent": …}` for adopted children
of finished Claude commands, excluding other units and possible background work. It decides what stays and returns advice.

On Linux under `[listener.checks."~/work/project"]` set `tools = ["ruff", "pyright"]` for Python or give a trusted local
`command = ["~/bin/quick", "server"]` and `suffixes = [".py"]`. Worktrees inherit their repository’s entry.
The command receives relative paths in the checkout and returns JSON with completed `tools`, `findings` (path,
one-based line and column, rule, message, optional fix, and `"new": true` for verified changes including dependencies) and
optional `unavailable`. Exit 0 means clean, 1 findings and 2 incomplete. Each checker gets a separate service
with `memory_mib = 2048` and `seconds = 90` by default. `harness listener --findings ID` shows overflow until the next edit.
Light hosts run only native Ruff. The listener runs up to three jobs per machine at idle CPU weight.
Each project gets one at a time by default. Set `jobs` to 2 or 3 to allow more across its worktrees.
Optional `threads` selects writers. Omit it to include everyone.

With `quick = ["~/bin/quick", "server", "--small"]` a second command runs right after each edit, in three places
of its own. It gets the same paths and answers in the same form, but should only look at the changed files. The writer
hears what is wrong and nothing else. Its silence is never reported, because only the whole look can call files clean.
With `pause = 90` the whole look begins after that many seconds without an edit in the checkout, and at the latest
three pauses after the first edit. A commit, a hand-in and the end of a turn begin it at once and go to the head of
the queue. Light hosts run only `quick` where it is given, so an entry there needs no `command`. There `jobs` counts
for `quick`, it runs at idle CPU weight, and nothing starts while [another project holds the starts](room.md).

With `line = ["~/bin/check", "server"]` in place of `command` the whole look runs on another machine. The program sends
the files there, waits for room and gives back the same answer. End 2 with `{"error": …}` means that there was none, or
that the files changed meanwhile. Nothing runs here instead and nobody is told: the listener asks again after a pause,
three times at most, and then with the next edit. `jobs` counts all such looks of the machine together, and `seconds`
is 240 by default. A machine with a `line` counts as one that people work on, whatever `light` says: its quick looks run
at idle CPU weight, no more than `jobs` at once, and wait while the starts are held. So don't give one to a busy machine
for agents without changing that first.

A writer often works in a worktree that is not their own folder. The look follows them there if one command names the
worktree by a whole path, also through `~` or a variable, names the file too, and the file was written while it ran. An edit
tool names its file anyway. Others may be at work in the same worktree. So a visitor hears only about files that they have
changed themselves and nobody else there has, each time with the name of the worktree. "Clean" still means the whole
checkout: if something is wrong in another's file, the visitor hears nothing. Whoever lives there isn't told what a visitor
has written. What a command changes without naming it, such as a cherry-pick, stays unseen. If both have changed one file
and the listener has seen only the visitor do it, lines of the other count as theirs.

In every list what breaks when the program runs stands before what is only untidy, such as an unused import.

`harness listener` shows hourly queue times,
new findings and findings gone at recheck. It counts replies by provider in the hour sent, timing each from
the queued edit through the next hook that returns the result. Silent checks and hand-in reminders do not count.
The hourly count of replies waiting over two minutes starts when the look was due and includes answers still waiting for a hook.
A step normally waits 12 ms for its parts. Only if a finished check lies there for whoever asks does it wait for the part
that knows what they have just edited, 100 ms at most, because nothing older may be said without that. How many steps went
by all the same is counted too.
For each kind of look it shows the pause, the queue, the time asking and the wait for the next step. It compares each whole
look with the quick one before it if both saw the same files, and counts each mistake once: named by both, by one, or missed.

Unmerged Git entries pause checks for that checkout. The listener stops the running job, holds the edits
and checks again once the last conflict clears, even when only the index changed.

A project command can name a hand-in command it fully covers in the optional one-line `equals` field.
Only send it when the same checks and baseline rules apply. The listener tells the writer to skip that
command only on a fresh exit 0 with completed tools, nothing unavailable and no new findings.
If exit 1 reports only existing problems, the writer sees the number of distinct locations and the first one.
Other hand-in requirements still apply. A manual run always does its own checks.

## Which commands used the machine

On Linux the report lists the five busiest Claude threads over the last hour. After matching process start times,
it measures increases in waited-for child CPU between samples. Parallel work adds up. Background work can appear later.
Running children and separate units are excluded. Only light hosts advise after more than 60 CPU seconds,
once per hour per thread. The most specific project path supplies the suggested command, otherwise `harness run --on auto`.

## What it costs can't grow unseen

`listener/costs.json` keeps 48 hourly totals. They include text accounting (`counts`) and children collected later
(`background`). An hour over 20 ms per step alerts the lead once a day with the costliest part.

## When something is wrong

An empty queue needs one indexed query. Independent notices run after the urgent checks on the same 20-second schedule.
The reply can leave before text counts are written. Hourly `waits` groups elapsed time by event. The headline divides
time across all events by completed steps. A busy CPU store leaves the baseline intact until the next sample.
At the next migration map refresh, the writer separates the index of names from large values in the same transaction.
This keeps reservation lookups small even when many worktrees share a map.

The supervisor restarts a dead listener. A 20-second watchdog covers a frozen front. A port conflict updates
the HTTP settings and client address. Every two seconds the listener checks the installed release. It tests loading,
drains accepted requests, preserves pending replies and hands the open port to the new version. A failed load keeps the old one.

## Why like this

T3's per-thread stream includes all generated text and cannot inject a reply into the step.
