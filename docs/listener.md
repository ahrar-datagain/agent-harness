# One listener for all hooks

`harness listener` shows availability, time per step and cost by part. `harness doctor` and `harness machines` include the average.
The installed harness starts `harness-listener.service` on Linux or `agent-harness.listener` on macOS.
Workers share loaded code and reopen replaced stores. Only local requests with the user's key reach them.

## What is asked when

| Provider | Event | Work |
| --- | --- | --- |
| Claude | `PreToolUse` on `t3_thread_launch` and `delegate_task` | [Place a helper](neighbours.md#a-new-thread-goes-to-the-machine-with-the-most-room) within 14 seconds. Discard late decisions |
| Claude | `PostToolBatch` | Messages, delivery, conflicts, scale, compaction, tickets, completed commands and leftovers |
| Claude | `UserPromptSubmit` | Messages, scale and migrations |
| Claude | `SessionEnd`, `PostCompact` | Release claims or reset advice |
| Claude | `Stop`, `StopFailure` | Notify the caller. Returning text could prolong the turn |

The [card hook](waiting-messages.md#the-hooks) enforces vault rules even during outages.
Session start and pre-compaction still use commands.

## A new check

Register a function in `listener_work.PARTS`. Put urgent answers first.
Use the requesting agent's environment (`PASSES`) and keep per-session state outside the worker.
New events need a deadline in `listener.LIMITS`. List replaced entries in `harness_cli.listener.GONE`.
A normal step waits up to 12 ms and a prompt up to 20 ms. Late text follows at the same agent's next step. Stuck workers are replaced after ten seconds.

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

The supervisor restarts a dead listener. A 20-second watchdog covers a frozen front. A port conflict updates
the HTTP settings and client address. Every two seconds the listener checks the installed release. It tests loading,
drains accepted requests, preserves pending replies and hands the open port to the new version. A failed load keeps the old one.

## Why like this

T3's per-thread stream includes all generated text and cannot inject a reply into the step.
