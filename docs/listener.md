# One listener for all hooks

`harness listener` shows availability, time per step and cost by part, and `harness listener texts` [what each of our texts costs](#what-changes-nothing-goes-by-itself)
and [with how much a conversation begins](#what-a-conversation-begins-with). `harness doctor` and `harness machines --details` include the average.
The installed harness starts `harness-listener.service` on Linux or `agent-harness.listener` on macOS.
Workers share loaded code and reopen replaced stores. Only local requests with the user's key reach them.

## What is asked when

| Provider | Event | Work |
| --- | --- | --- |
| All | `SessionStart` | [The rules for whoever leads](shared-rules.md#whoever-leads-others), to them alone. Brief, migrations and other threads. After compaction, Claude and Codex also get [their thread, lead and files](compact.md#after-compaction-in-t3). Claude restores its checkpoint |
| All | `PreToolUse` for `t3_thread_launch` and `delegate_task` | [Place a thread or helper](neighbours.md#a-new-thread-goes-to-the-machine-with-the-most-room) within 14 seconds. Discard late decisions |
| All | `PreToolUse` for `t3_thread_send` only | Nothing is said about a message. The entry stays, because in Codex a person approves each one with its place. The same through T3's own `tool_call`, which T3 so far offers to Antigravity alone. Only `delegate_task` it has there directly, and at that call it gets the rules for leads |
| Claude | `PostToolBatch` | Messages, delivery, conflicts, migrations, scale, compaction, tickets, completed commands, leftovers and a picture of the program that came late |
| Codex | `PostToolUse` | Messages, delivery, conflicts, migrations, scale, the local clock and a picture of the program that came late |
| Claude and Codex | `UserPromptSubmit`, `SessionEnd` | Say the [lessons](memory.md#a-lesson-at-its-moment) that another agent's order lacks, and report messages, scale risks and migrations at a prompt. Release claims at the end |
| Claude | `PreCompact`, `PostCompact` | Supply plain summary instructions before compaction and reset advice afterward |
| T3 Antigravity | `PostToolUse` on file writes and edits, reads and commands | Record edits and skill reads. Advice waits for `PreInvocation` |
| T3 Antigravity | `PreInvocation` | Say the lessons that an order lacks. Deliver messages and queued advice. Check the initial prompt and migrations. Who leads is looked up at the first call of a turn only |
| All | `Stop`, also Claude `StopFailure` | Start pending checks and tell the other machines that the turn is over. |

The separate [card hook](waiting-messages.md#the-hooks) enforces vault rules even during outages.

After an edit the writer hears if an instruction file is too long, how large it is and how to shorten it. Claude and Codex show
the warning with the edit and Antigravity at the next `PreInvocation`. The edit always stands. `harness gc` and onboarding
use the same limits. Only `.agents/rules/agents-md-continued.md` beside an `AGENTS.md` counts as its continuation.

**When the owner writes to a project lead with captains,** the answer starts with who handles each subject, what they are doing and
the T3 call that reaches each one. The lead passes the request to the right captain at once. The captain investigates and directs the writers.
The list comes once with each owner prompt. At session start and on messages from agents the lead gets neither the list nor the code map.
The hook matches the prompt to its message in the active T3 turn and checks who sent it. This keeps the sender right even when
several messages arrive together or a notification follows the owner's request. The owner can quote another agent at the start of a request.
The subject description stays visible beside an open report. A completed hand-in drops out.
The hook checks the thread and the repositories of its folder together. It uses the same current assignments as the [desk](desk.md).
The list replaces the code map, file suggestions, test commands and advice about scaling the requested change. Checks after edits still run.

Each machine keeps a short local copy of the roles when it accepts a thread list, including its own. The listener fills in missing
copies at startup. A prompt first checks whether the thread could lead a project. Only then does it read the current roles, moves
and assignments. A version mismatch, a refused list or an expired address cannot send the lead to an old thread.
The listener discards late addresses and looks again at the next prompt.

If the desk cannot confirm any captain for this lead and project, the usual [program map](where.md#everybody-begins-with-the-picture)
applies. It comes at a start or, if still being made, with a later step. An order to change something also brings the writer
[the places it is about](where.md#beside-an-order-it-stands-by-itself). Other messages can bring the code they name.

## Where a hook has to be a program

Claude posts directly except for `SessionStart` and `PreCompact`. These two events and the Codex and T3 Antigravity hooks
use a Bash client at `listener/ask` in the state folder. The listener installs it from `listener_ask.sh`.
A missing listener gives an empty answer immediately (`{}` for Antigravity). Standalone Antigravity profiles stay untouched.

T3 runs all its Codex threads in one program whose environment names none of them. The worker finds the thread of a session in
T3's own store (`t3_runs.thread_of`). Without that a Codex thread hears nothing of what waits for it.
**The listener starts each hourly look an hour after it began the last one,** even if the disk timer ran in between. So a new release, a
listener that was away and a laptop that slept lose none: it comes within a minute after they are back. After more than two and a
half hours everything looks late, so that look says and changes nothing, and the next one comes ten minutes later.
Once an hour the last finished step of each running thread is compared with our last look at it (`waiting.unheard`). If that is
more than a quarter of an hour behind, the lead of the harness gets one line, until the steps reach us again.

In Codex, review the `agent-harness-listener-v1-` commands under `/hooks`. Each calls
`/bin/bash <absolute-client-path> codex <event>`. The timeout is 20 seconds for SessionStart, 15 for PreToolUse, one for
SessionEnd and five for the rest. A fresh install has six commands. The PreToolUse command handles sending,
launching and delegation, including calls through T3’s `tool_call`.

Codex links approval to a command’s matcher and position. When the existing PreToolUse command handles only
`t3_thread_send`, it stays exactly where it is. The installer appends `agent-harness-listener-v1-extra-PreToolUse`
for the remaining calls. The two matchers are disjoint. Only Codex can grant approval after the person confirms
each pending entry in `/hooks`. Restart the Codex session afterwards. The installer retires earlier hooks only
once Codex confirms all the required entries.

Whole seconds only stand in that client, because the Bash of a Mac refuses any other number and then waits for nothing.

## What an agent hears

Only what it needs for its own work. **Nothing about the harness itself:** not its health, not its settings, not how full a machine will be
in some hours, and no count of open things that are somebody else's. That goes to [whoever has to act](desk.md), once, with the
[hourly look](everywhere.md), and stands in `harness brief`, `harness radar` and `harness doctor` for whoever asks. The start of a
conversation has one gate for it, `radar.build_brief(advisory=True)`.

| At a start | Who hears it |
| --- | --- |
| Where you are, a missing commit, your checkout damaged, a disk that is full now, clashes and file collisions of your own, your own locks, notes and what was said | whoever begins |
| How much of what the owner said is open, forgotten pull requests, another machine's full disk | only whoever [leads now](shared-rules.md#whoever-leads-others), and no helper that a provider runs inside their turn |
| `.harness.toml` can't be read or Git fills in answers to clashes unasked | whoever leads that project, once |
| `host.toml`, the nightly text, a disk that will be full soon, a clean-up that leaves too much | whoever leads the harness or the machines, once |
| Files left in `/dev/shm`, old worktrees, uncommitted files of others, locks of others | nobody. It is in `harness radar` |

A start waits at most 15 seconds for its brief. Git gets half of that, and a repository that it doesn't answer for is named as `not read`.
`harness brief` looks again and says more.

## Skills at a review or edit

On a review request or the first named code edit, the listener supplies the first two numbered questions from the installed
`centaur`. A review can be a Harness reading, a reviewer assignment or a direct request to review a change.

The first edit to a screen brings the setup from `impeccable`, its `reference/craft-floor.md` and the opening of
`frontend-design`. App screens also get the questions about the person and task from `interface-design`. The listener
recognises component files and app folders, and leaves marketing and landing pages out of that last group.
It looks for .tsx, .jsx, .vue, .svelte, .astro, .css, .scss, .sass, .less and .html outside dependency and build folders.
An identifiable text or colour substitution stops there. A larger change brings the remaining sections over the next steps.

The listener reads the files under `~/.agents/skills` as needed. A successful skill call or a recognised read of its file
counts for that skill alone. No model call or scan of the conversation is needed. Missing files leave the edit alone
and can be tried again. When Claude's listener is registered, the two known forms of the old `require-design-skills.py`
registration are retired. A modified group stays for inspection.

Claude reports a batch and Codex reports a patch after it runs. Gemini receives advice before the next model call.
This lets the agent check the change it just made. No reply can revise the arguments it already sent.
Edits inside arbitrary commands can go unseen.

## Nothing is said twice

Every text of a hook leaves through one place, `Front.reply`, on all three providers. There `said_once` remembers for each
conversation, and for each helper in it, what it has been told. On 26 December 2026 the numbers of the migrations were said 11,506
times on two machines. Each part had decided by itself whether it speaks, and none knew what stood in the conversation already.

| Kind | Which | What is said |
| --- | --- | --- |
| How something stands, and [no count of what isn't yours](#what-an-agent-hears) | the parts in `said_once.STATES`: brief, migrations, other threads, same file, scale, commands, where a message went, lessons, the rules for whoever leads, [known faults](readings.md#known-faults) of a file | Each line once, and again when it says something else. Times, ages and counts alone are nothing else, but none and some are: "0 red", "1 red" and "0 red" again are said each time |
| What has happened | every other part: a message, a verdict, a result, a finding | Always, as it is. Only its explanations (`said_once.once`) come once |
| What everybody is to know once | `picture`, in `said_once.WHOLE` | Once, as one piece, whatever it says by then |
| Who handles each subject | `captains` | Once per owner prompt. A new turn replaces any remaining addresses from the previous one |
| Installed skills | `skills` | Once per skill and helper. A summary clears delivered and pending sections. A manual read also cancels pending sections of that skill |
| The time | `clock` | At the start of a turn, and after five minutes |

It begins anew with a new conversation and after a summary. After a resume it goes on, so the brief says only what has changed.
Gemini gives no sign of a summary. After three hours it hears ordinary notices again, but time alone does not repeat a skill.
What a listener knows it saves once a minute
and hands over to the next release. If that can't be read, everything is said. An answer that comes after whoever asked has given up
doesn't count as told: it comes with the next step.

**One answer has at most 9,500 letters,** because Claude puts a longer one into a file that nobody reads. What doesn't fit comes with the next
answer, at whichever event, and only then counts as told. A state that is longer than that alone goes out in several. **What has happened
goes first,** then how something stands, and the picture and [the places of an order](where.md#beside-an-order-it-stands-by-itself) last. So a message or a
red check never waits because of something long.

**A new part counts as something that has happened** until it stands in `STATES`, because a message that is swallowed costs more than a
line that comes twice. Three marks stand before a line where that isn't enough: `once` for an explanation, `EVERY` for what is to be
said each time, and `about` for something that can go back to how it was. A program that prints by itself takes them out with `plain`.

## What changes nothing goes by itself

Every text of ours has a line in `harness_core/texts.py`: its name, what should go differently because of it, and what shows that in the
next ten steps of whoever got it. `harness listener texts` shows what each costs a day on all machines, and what is known of it.

**One text at a time is tried** (`harness_core/improve.py`), the dearest first. Every second thread goes without it, the same ones on all
machines. In both halves the ten steps after the moment in which it came, or would have come, are looked at: did they have in them what
the text is for, how many failed, and how much was read.

| What is sure | What happens |
| --- | --- |
| No difference that matters, that is less than a third of what the text is for, after two days at least | It is gone for everybody within the hour. The next version takes out its code and its line |
| Without it that happens less, more steps fail, or they read more | It is back for everybody within the hour, and stays. After 60 days it can be tried again |
| Nothing after two weeks | It stays, also for 60 days |

- **Sure means at every look,** because somebody looks every hour (`sure.always`). An interval that holds for one look finds something in
  the end where nothing is. Threads are the cases, not steps, because the steps of one thread belong together.
- **Never tried** is what says `never`: a message, a result or a verdict of somebody, the same file in two hands, a change that a program
  would write over, lost commits, a full disk, other people's unsaved files. No decision can take these away, wherever it comes from. A text
  without a line in `texts.py`, or without anything that would show that it helps, isn't tried either.
- **What a trial leaves out counts as not said** and takes no room from others. It comes once the trial is over and the text stays. Until
  then it isn't asked for at each step, so both halves have the same moments.
- **A line is never taken along by the one above it,** unless that one says that the whole belongs to it.
- **Which machine decides:** the one that keeps the commits of all, or the only one. The others say their sums, without threads and texts, and
  take over what was decided last. If the one that decides is off for more than two weeks, everybody gets the text again.
- **It costs** no model and no word to an agent. A step in a tried conversation costs 0.2 ms more. Whoever leads the harness gets one line for
  a week in which something came out, with the numbers.
- **Antigravity** doesn't tell every step, so its threads are not divided. They follow what was found with the others.
- **A new wording is a new text.** Give it a new name, else the old answer holds for it.

**How often it is wrong,** tried on 24 to 26 December 2026 in random order, 500 times for each of nine texts: a text that really helps, without
which at least a third of its effect is missing, was taken away once in 7,500 times. One without any effect was gone after two to nine days in
two of three cases, stayed for want of an answer in most others, and was kept by chance in 24 of 1,000. The clock, before and after it came,
came out as "stays". The list of migrations came out as "not sure yet": in the same conversations somebody touched a migration in 18.8 % of the moments
after it and in 15.5 % of the others, and only halves can say whether that is the list or the work.

### What was counted by hand

739,000 steps of these three days on three machines, each once. "With and without" is what the ten steps after a start had in them where the line
stood there and where it didn't.

| Text | With and without | What became of it |
| --- | --- | --- |
| The list of migrations at each step | a migration touched in 3.3 and 2.8 % of the steps, in 3.2 % when it came less | only for whoever has one in hand |
| At a start: machines not reached, ahead and behind, who else works there, the board, work in hand | `harness radar` 3.2 and 3.0, 3.2 and 3.0, 2.9 and 3.7 %. The board 0.1 and 0.0, the ticket 0.3 % | gone there. `harness brief` has them |
| At a start: messages that wait for somebody else | read by 3.6 % | on one desk, that of whoever leads the project (`waiting.unread`) |
| Notes, and what was said | looked up in 1.6 and 0.2 %, 3.9 and 0.8 % | one line for both |
| What the owner has said, not settled yet | 0.6 and 0.1 %, 3.5 and 2.7 % | shorter |
| The clock | `date` by hand in 5.3 and 4.4 % of the steps before and after it came, Codex 10.3 and 6.4 % | stays |
| Same place, another thread | that thread got a message in 3 % before and 20 % after | stays |
| The rules for whoever leads, 1,383 words | 19 of 20 who got them at a start began nobody | only for whoever [leads now](shared-rules.md#whoever-leads-others) |
| "Checks: clean" | checks by hand in 37 and 20 % after an edit | the first trial |

A start has about 50 words of ours now instead of 200 to 260.

**What went on 27 December, and why.** These are the lines of 24 hours on one machine where most agents work, 98 conversations. Nobody did
anything with them:

| Line at a start | A day | What is now |
| --- | --- | --- |
| Git fills in earlier answers to clashes | 299 times, 10,166 words. It took a day until somebody ended it | one line to whoever leads the project |
| File collision | 491 times, 8,476 words, of 18 threads that would hear it now 16 hold none of the files | only to whoever holds one |
| Disk will be full in some hours | 145 times, 5,234 words | only if it is full now |
| What the owner has said: … open | 516 times, 14,608 words before it was shortened, 85 conversations | only to whoever leads |
| Files left in `/dev/shm` | 61 times, 488 words | gone |
| "No recorded edits to show", "Commit history unavailable" after a summary | 53 times, 1,007 words | which `git` command has it, or nothing |
| T3's list of models can't be used | 5 times on another machine | one line to whoever leads the harness |

For the same 24 threads a start has 59 words now instead of 87. What stands there is where they are, how to ask, and who changes the same place.

## What a conversation begins with

All that stands in a conversation before its order is read again at every step: the tools of the provider, its instructions, the files of
rules, the index of notes, what T3 and the hooks say. `harness listener texts` shows below our own texts how much that is, by provider,
project, machine and kind: whoever leads, a helper, a reader that the harness has started, a person in a terminal.

- **Counted from what was recorded** (`harness_core/starts.py`): the size of the first step, less the order. Once an hour each machine
  reads the head of each new conversation of Claude and Codex, the first time those of two weeks. That takes 0.1 to 0.3 seconds, and 3 to 24 the
  first time. Kept are 14 days of numbers, without a thread or a text.
- **If it has grown** by an eighth and by 2,500 tokens, whoever leads the harness gets one line, with the version of the provider before and
  after, and with the command that shows what is in it. It is compared with the smallest that it was in two days before, and only within
  one project: mixed, there was an alarm because on one day more was done in the project with the longer rules.
- **Not in it:** an order of more than 8,000 letters, because that is an older conversation which T3 hands over, a thread that T3 doesn't know
  yet, and Gemini, which tells nobody how large its first step was.

**What nobody uses is left out by one row for all machines** ([how](everywhere.md#names-in-a-list-of-settings)). A tool that stands with its bare name in
`permissions.deny` leaves Claude's context altogether, and a name that Claude doesn't know does no harm.

| Of Claude's own tools | Tokens at every step | Called in 310,094 steps of 429 conversations, 23 to 26 December 2026 |
| --- | --- | --- |
| `Workflow` | 8,500 | never, out since 27 December |
| `ScheduleWakeup` | 1,600 | never, out |
| `ReportFindings` | 900 | never, out |
| `Agent` | 3,400 | 179 times, by 45 of them |
| `ListAgents` | 500 | twice, so it stays |
| `AskUserQuestion` | in T3 only | once. It stays: it is how a person is asked |

On the machine where most agents work a conversation begins with 21,000 tokens since then instead of 32,200, by `claude -p "/context"`, and
in T3 with 13,000 to 17,000 more.

**The index of notes stays with everybody.** It has 7,500 tokens on one machine and 200 to 300 on the others. Claude can leave it out for a folder
(`autoMemoryEnabled` in `.claude/settings.local.json` of a worktree, tried on 2.1.358), but no folder says who works there: 43 of 47 who lead
work in a worktree of T3 as well.

## A new check

Register a function in `listener_work.PARTS` for each relevant provider. Put urgent answers first.
Give its text a line in `texts.py`: what it is for, and what would show that it helps.
Use the requesting agent's environment (`PASSES`) and keep per-session state outside the worker.
New events need a deadline in `listener.LIMITS` (HTTP) or `ASKS` (Bash). List replaced entries in `harness_cli.listener.GONE`.
A normal step waits up to 12 ms and a prompt up to 20 ms. If the desk is still looking up the captains at that point, the prompt
allows up to 100 ms in total so the lead can forward the request immediately. Late text follows at the same agent's next step. Whether somebody else has the edited file open is
asked right after the clock: that takes up to 10 ms, and the messages 30. Stuck workers are replaced after ten seconds.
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
| only reads and came from one of our machines: `grep`, `rg`, `ugrep`, `find`, `bfs`, `du`, `journalctl`, alone or with plain filters such as `sort` and `head` | After a minute it is ended, with all that it has started. Nobody gets a message |
| does or may do more: another program, `find -delete`, `journalctl --rotate`, a loop or `$(…)` in its shell. Or nobody here knows the machine that it came from | It is never ended. After ten minutes whoever leads that project gets one line with its number. The line goes when it is gone |
| writes into a file or to a program that is still there, or runs under `nohup` with its output in a file | Nothing. It is looked at again each minute. What `sort` lays down for itself doesn't count |

What was ended last is in `forgotten.json` in the state folder, with its command. A secret in that is replaced. The line has only the
names of the programs, because a password can stand anywhere in a command, and the call that shows it. A caller with a shared connection (`ControlMaster`) is gone only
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

### New comments

On Linux every checkout gets a quick look at its new comments, also without an entry in `host.toml`. It asks what `harness verify-changed` asks
([`arch.comment`](code-rules.md#archcomment)), about the files that were just changed, and takes about 0.3 seconds. One notice names the files
and lines and asks writers to remove only their own new comment text by hand. Nothing is said about older ones, nor again at the hand-in. Any other
finished look is thrown away when its writer edits on. This one is kept, because whoever edits at each step would never hear of it: each comment
that still stands between the same two lines is told with its line of now. One that has changed, or something right beside it, is left to the
next look, because it may be a good one by then. The latest commit supplies the old text. During a merge both sides do. Shell scripts without an
ending are only seen by `verify-changed`. Of more than 12 repositories in one folder only those count that `host.toml` names or that the writer
has changed something in.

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

## What a look between two steps reads

At most every 20 seconds a step looks for all that waits for its thread. The [messages](waiting-messages.md) come first and stand in the answer.
Everything else is read once the agent has its answer, and comes with the next step (`waiting.BESIDE`): what the owner has said, what could not be
sent, what has come back from work that was handed out, readings, the desk, commits of others, shared memory.

All of that has 4 seconds together, and nothing new begins after 2. **What had no turn comes first in the next look,** and what was cut off in the
middle after that, so nothing that is dear keeps the others out for good. `harness listener` shows for each hour how many looks ran out of time and at
which part. If it is more than one in ten, whoever leads the harness gets one line, until it isn't any more.

Before 29 December 2026 it was half a second, every look began at the front, and nobody counted. As soon as the first parts took that long on a full
machine, no look there reached the work that had come back. Its giver heard of it after 9 to 45 minutes instead of 15 seconds.

## What it costs can't grow unseen

`listener/costs.json` keeps 48 hourly totals. They include children collected later (`background`). A part that is ended after ten seconds can't say
what it took. That stands there as `ended after PART`, with the last part that came before it.
If they take more than 5 % of a machine in an hour, or an agent waits longer than 0.2 seconds for them at each step, whoever leads the harness gets
one line a day with the dearest part. Until 29 December 2026 the line was 20 ms for each step. No hour ever kept it, so nobody looked any more.

## When something is wrong

What goes wrong in one part of a hook costs only that part, and the rest is said as ever. Its agent goes on and can't know that something is missing, so
`unsaid.noted` keeps for each cause the part, since when, the kind of error and the place in the code. For a store it keeps SQLite's own words as
well, which name the table and the reason. The words of any other error can be somebody's text and stay out. What still comes after ten minutes
is a line in `harness doctor`, and the hourly look puts it on the desk of whoever leads the harness, once, until it has been away for a day. A store in which
somebody else is just writing doesn't count, and T3's own is named by `harness radar`. In the night of 29 December 2026 no end of a turn was
noted on nucleus for four hours, because an unfinished version had changed the table, and nobody heard of it.

An empty queue needs one indexed query. Independent notices run after the urgent checks on the same 20-second schedule.
Hourly `waits` groups elapsed time by event. The headline divides
time across all events by completed steps. A busy CPU store leaves the baseline intact until the next sample.
At the next migration map refresh, the writer separates the index of names from large values in the same transaction.
This keeps reservation lookups small even when many worktrees share a map.

The supervisor restarts a dead listener. A 20-second watchdog covers a frozen front. A port conflict updates
the HTTP settings and client address. Every two seconds the listener checks the installed release. It tests loading,
drains accepted requests, preserves pending replies and hands the open port to the new version. A failed load keeps the old one.

## Why like this

T3's per-thread stream includes all generated text and cannot inject a reply into the step.
