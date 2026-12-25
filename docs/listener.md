# One listener for all hooks

Agents run a command every few seconds, and at each one our checks used to start programs: up to ten, for about a second of
processor. Now one program per machine is always on and has everything loaded. A hook asks it over a local connection and starts
nothing. A quiet step in a test home used about 1.5 ms of processor. The cost on a working machine includes background
readers, messages and the checks required by that project.

`harness listener` shows whether it answers, what a step costs, and what each part of it costs. The same number stands in
`harness machines` and in `harness doctor`.

## What is asked when

| Provider | Event | What is said |
| --- | --- | --- |
| Claude | `PreToolUse` for `t3_thread_launch` and `delegate_task` only | [where a new thread or helper starts](neighbours.md#a-new-thread-goes-to-the-machine-with-the-most-room) |
| Claude | `PostToolBatch`: once after a step, with all calls in it, also those that failed | what the owner and others have said (`waiting`), what is new about threads that change the same (`others`), why a message that was sent waits (`sent`), that somebody else changes the same file and what an edit has made worse (`same file`), what can become slow with much data (`scale`), a good moment to sum up (`compact`), where a new ticket belongs (`tickets`) |
| Claude | `UserPromptSubmit` | the same of others, and which migrations concern this turn (`migrations`) |
| Claude | `Stop`, `StopFailure` | nothing: whoever began the thread hears that its turn is over |
| Claude | `SessionEnd`, `PostCompact` | nothing: what the session had claimed is free again, and the advice to sum up begins anew |

Placement has up to 14 seconds to prepare a checkout and its files. A late answer is discarded because the original call has
already gone out. Ordinary commands skip this check. `SessionStart`
takes no address, and the text of `PreCompact` has to be plain, so both still start a program. So does the hook after a card
(`waiting`): it takes a password away from an agent that is to get none, and that must not depend on whether somebody listens.

## A new check

Write a function that takes what the hook was given and returns a text, and put it into `PARTS` in `listener_work.py`. That is all:
no entry in any settings, no approval, and the next release has it on every machine. The most important part stands first.

- It runs with the environment of the agent that asks (`PASSES` in `listener.py`) and may use everything that a hook could.
- It must not remember anything in the program from one call to the next. What it knows lies in a file or a store.
- After 0.15 s the agent goes on. What a part says later is not lost: it comes with the next step of the same agent.
- After 10 s its worker is ended. The others go on, each in a worker of its own.
- Another event needs a line in `LIMITS`, with how long an agent may wait and for which tools it is asked. What it takes the place
  of goes into `GONE` (`harness_cli/listener.py`), and disappears with the same installation. Only a step, a new message and
  `PreToolUse` are answered. At the end of a turn a text would make the turn go on, so the front drops it.

## What only one machine wants

`host.toml` sets the clock, cleanup program and advice for a machine intended for light work.

```toml
[listener]
# The time after each step, in this zone.
clock = "Asia/Kolkata"
# What stops programs that a command has left running after it ended.
leftovers = ["/usr/bin/python3", "~/tools/clean.py", "left"]
# Advise a thread after a step that used more than 60 CPU seconds.
light = true

# Optional, by project root. All other projects get harness run --on auto.
[listener.run]
"~/work/project" = "./run-on-worker.sh COMMAND"
```

The listener only finds what was left: it looks at the few programs that the manager of this user has adopted, and takes those that
carry the session of this agent and come from a command. What a hook or a tool server has started is never named, nor what has a
unit of its own, nor what may belong to a command that still runs in the background. The program gets
`{"pids": [[number, start]], "scope": …, "session": …, "agent": …}` and decides itself what has to stay. What it prints is
said to the agent. An older harness calls the whole file invalid if it finds `[listener]` there, so write it once the machine has this version.

## Which commands used the machine

On Linux, `harness listener` also shows the five Claude threads with the most CPU time in the last hour.
It matches Claude's local session record to the process start time. The first observation is the baseline.
Later steps count the increase in CPU time of children that Claude has waited for. Parallel commands add up.
The kernel can report background work at a later step. Work still running or in a separate unit is outside the count.
If there is no matching process, there is no sample. These seconds are separate from the cost of the checks.

Only machines with `light = true` give advice. It comes at most once an hour per thread and never blocks a command.
The most specific matching project path wins. The listener prints the configured text and never runs it.

## What it costs can't grow unseen

Each part's processor time is measured, together with the programs that it waits for, and added up by the hour
(`listener/costs.json` in the state folder, two days). If a step costs more than 20 ms for a whole hour, whoever leads the harness
finds one line on their desk, at most once a day, with the most expensive part. It goes away when it is cheap again.
The `counts` row is the cost of recording text lengths, once per answer. The `background` row counts children collected
between questions. Work is counted when a worker collects the child, which can be much later than the step that began it.
Workers can reuse read-only connections. Each question has fresh transactions and checks for a replaced store.

## When something is wrong

- **It isn't there:** the connection is refused at once, and the agent goes on without a word. The service begins it anew after a second.
- **It hangs:** Claude waits half a second and goes on. The front does no work itself, and if it stands still for 20 s it ends and is
  begun anew.
- **Its port is taken** by another program: it takes a new one and writes that into the settings. Running sessions follow by themselves.
- **A new release:** the listener sees it within two seconds, tries whether it loads, and goes on as the new one. Its port stays open
  meanwhile, so whoever asks at that moment waits for a fifth of a second and is answered. A release that can't be loaded never
  takes its place. The entry in the settings has no version in it and never changes.

The service is `harness-listener.service` for systemd, and `agent-harness.listener` for launchd on a Mac. Every installation puts it
there and starts it (`harness_cli/always.py`), and removes the old hooks once it answers. Only the installed harness does that,
never a checkout. It listens on this machine alone, and only to who knows the key in this user's settings.

## Why like this

- T3 has a stream of all events, but one for each thread, with every letter an agent writes. It would load T3's server and couldn't
  say anything into a step.
- Programs like `eslint_d` or Gradle's daemon had their trouble with versions and old state. So the listener compares itself with
  what is installed, and its workers forget everything after each question.
- The settings name an address and not a program. So a release changes no entry.
