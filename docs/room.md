# Room for heavy commands

`harness run` starts a command once this machine has room for it. Agents that
share a machine need not ask each other for a turn.

## Which machine has room

`harness machines` lists the emptiest machines first. Read **Why** for the
measurement that decided the state. **Runs** shows how many heavy commands
are running and how many are waiting. An idle machine can have runs paused,
no `[room]` settings (`unset`), or no service manager. A peer that answers
with an invalid `[room]` or unreadable `host.toml` keeps its available
measurements. Use `--details` to see the error. The table grants no permission
to send a job or a checkout.

| State | What the machine reported |
| --- | --- |
| empty | All four main measurements are known and below the first level of use. |
| partly | A first limit was reached, or a main measurement or its limits are unknown. |
| full | At least one resource reached the second level, even if another is unknown. |
| away | No current answer. At 300 seconds old a reading expires and its numbers disappear. |

CPU is the percentage used across the whole machine, including processors
outside the set reserved for runs. RAM and disk show available GiB. I/O is
the percentage of the last minute in which at least one task waited for I/O.
CPU and memory waits can also decide the state where the kernel measures them.
On Linux, the table and automatic placement use the first available CPU wait
reading from the agents’ cgroup, T3’s own cgroup or the whole machine, in that order.
A question mark means unknown. An `empty` reading needs CPU use and core count,
RAM, free disk and I/O wait. On systems without I/O wait accounting, both
disk rates must be known instead. They measure throughput and never supply
a wait percentage. T3 and the other waits contribute when known. A measured
limit takes priority in **Why** over a missing reading.
The command reuses the listener's latest reading.
If it has no recent CPU reading, it measures the host twice, 0.2 seconds apart.
Direct replies carry their sender's time so a difference between clocks
does not change a reading's age. Older reports up to one sampling interval
ahead count as just received.

| Measurement | Partly | Full |
| --- | ---: | ---: |
| CPU used | ≥20% | ≥95% |
| Free memory | <8 GiB | <4 GiB |
| Free disk | <20 GiB | <10 GiB |
| I/O wait | >2% | >10% |
| CPU wait | >10% | >25% |
| Memory wait | >0.5% | >2% |
| T3 main thread | >60% | >85% |

These are the defaults. Where `[room]` sets a positive reserve of idle
cores, free memory or free disk, or a maximum disk wait, that sets the
corresponding full boundary. The first boundary moves in the same proportion.
For example, a disk reserve of 40 GiB puts the first boundary at 80 GiB.

The machine supplies its limits. To override a pair for this machine, put
it under `[machine_table]` in its `host.toml`. The first number is the
boundary for `partly`, the second for `full`. For example, these settings
mark less than 16 GiB of free memory as partly used and less than 8 GiB as
full. I/O wait over 4% counts as partly used and over 10% as full.

```toml
[machine_table]
memory_free_gb = [16, 8]
disk_wait = [4, 10]
```

Use descending pairs for `memory_free_gb` and `disk_free_gb`. The percentages
`cpu_pct`, `cpu_wait`, `memory_wait`, `disk_wait` and `t3_main` go up.
CPU use counts at the boundary. Waits and T3 count above it. Ties within a
state favour the machine with more room before the next limit. The state
helps [rank destinations for agents](neighbours.md#a-new-thread-goes-to-the-machine-with-the-most-room).
The rules for [starting runs](#what-a-machine-gives) still apply.

**Virtual disks.** If a virtual disk can grow beyond the free space on its
[backing volume](https://learn.microsoft.com/en-us/windows/wsl/disk-space),
set `backing_volume = "/mount"` in `[machine_table]` on that machine.
Replace `/mount` with the absolute mount point of the volume holding the
virtual disk. The table uses whichever has less space available and the
total for that same volume. A limit reported by one login also counts
when another login on the same host has no backing volume configured.
If the mount is missing or unreadable, both numbers are unknown. The path
stays on that machine.

Before a job can start on the home filesystem, the receiver checks both
the job's filesystem and the configured backing drive in bytes. It takes
the smaller limit, allows for work already promised and the reserve, and
checks again while a job waits. An unavailable mount gives
`disk_unavailable`. A job on a separate filesystem uses that filesystem's
own space. The direct and background probes use the actual work folder
when known. An older probe without the disk limit triggers a direct look.

The same local measurement limits the disk space advertised for a new
thread. The receiver checks free space again before accepting a start.
This cannot grant permission to host a thread or run a check.

The command asks every name in `[machines]`, even one that takes no runs from
this checkout. Only the [helpers allowed here](#allow-a-machine) get a
receiver bundle. For an inventory host whose helper has no checkouts, the
command asks the **installed** `harness machines --sample` for its numbers.
That command reads only the local host and never sends a job or queries
another machine. `view only` also marks a helper known through another
machine's recent measurement. This does not give it a route for jobs. Names
that report the same machine identity for this boot share a row. Without
that identity each name stands alone. The latest host reading counts, with
the tightest limits of the answering accounts. If one login cannot read its
settings, use the most recent unexpired disk reading from another login.
A missing configured backing volume makes disk space unknown on the whole row.
**Runs** lists one entry per name in the same order.
For example, `3 (9 waiting)/1` means three active and
nine waiting under the first name and one active under the second. Names
can refer to the same manager, so do not add their counts. Each account
keeps its own permissions.

Separate T3 logins on the same host contribute their agent counts and
their three busiest threads to one host summary. The details identify each
login's provider readings by its machine label. A direct run list replaces
only the corresponding manager's last report. Other logins keep their
recent runs. If a reinstall reuses a label, a current reading wins. If
neither has a current reading, the most recent contact wins. A helper
observed under another name never renames a host reached directly.

- `harness machines --details` adds disk and network rates, disk latency,
  free and total space, each name's runs, waiting list, pause, warnings,
  setup instructions, trip counts and [versions](release-check.md#which-version-is-where).
  On a Mac the disk counters come from the storage drivers. The system
  supplies no equivalent of the Linux I/O wait percentage, so that stays unknown.
- `harness machines --json` keeps schema 1 and its `machines` list by name,
  `trips`, `unknown` and `versions`. The additional `table` is the same ordered
  list as in the terminal. Each row includes `aliases`, `state`, `reason`,
  the time `at` in Unix seconds and numeric measurements, with `null` for unknown.
  The `host` reading in each answer is separate from `machine`, which describes
  the processors available to runs.

**Who is using the machine.** As in the [work graph](graph.md), **Running**
counts threads whose current turn T3 reports as running. A turn blocked on
an answer is waiting. **Requested** counts threads whose current turn is
queued, preparing or starting, for an hour at most: after that it [hangs](neighbours.md) and counts nowhere.
Messages behind a running turn add no agents.
Only open threads still on that machine count. Placement still reserves room
for preparing and starting turns.

The details split each count by provider. In JSON, `table[].activity.agents`
and `table[].activity.requested` carry those counts. Older reports combined
starts and running agents. When only the thread states show the split,
the provider is `unknown`. If one of the host's current logins lacks a
count, that total stays unknown. A measured zero still counts as zero.
When a known T3 login answers directly without a current shared report
for this boot, `harness machines` warns and leaves both totals unknown.
This includes a T3 login listed here as a `view only` helper. A helper
without a T3 entry in the shared list leaves both totals alone.
An expired report alone does not keep a retired login in the sum.
Turn state alone says nothing about CPU usage.
Only completed Claude commands in the last hour contribute CPU seconds
to the list of the three busiest threads. Heavy runs show elapsed time,
from the manager when asked directly and from the unit's timestamp otherwise.
An unknown duration stays unknown. Missing observations show a question
mark or `unknown`. A measured idle section says `none`.

Provider states in the details and in `table[].activity` are for planning.
They use the same model limits and reset times as placement. A full provider
has no model with room. An empty one has all its measured allowance left.
Incomplete readings do not count as free. The display sends no warning.

**What still fits.** The last column shows two alternatives that use the
same headroom. For example, `3 or 8` means about three more Claude agents
on Linux or one run using eight cores. Only Linux Claude processes contribute
to the agent estimate. A row with `fits.agents` identifies that population
in `agent_basis`. The estimates never reserve a place. The receiving
machine still decides whether a particular request can start.

Each machine keeps the highs from occupied ten-minute intervals for up
to seven days. One busy interval gets one vote regardless of how many
commands ended in it. The 90th percentile of CPU use and of resident memory
size an agent. A run uses its service's peak memory per busy core, with at
least one core in that calculation. The details give the interval counts.
A measurement skipped while another update is in progress gets no vote.

The listener samples one active Linux Claude process in rotation. Its CPU
time includes children it waited for. Its memory covers that process alone.
There is no estimate for a machine with no applicable measurements. A
question mark marks an unknown value. A measured zero means no more fit.
When several logins supply estimates for a host, the table shows the
smallest count they agree is available for each alternative. If any current
login lacks an estimate, the table leaves that alternative unknown. Missing
limits or an unmeasured backing drive also leave the estimate unknown.
The direct view accounts for limits, work already promised and the
processors available to the run manager. The shared list omits an estimate
when it cannot measure those reservations. The `fits` fields in the shared
view give the alternatives separately as `agents` and `cores`.

**The shared list.** The existing look adds the latest sample and activity
once a minute. Run observers and explicit table requests contribute helper
readings without a second polling loop. Five minutes without a reading makes
the machine `away`. When the list cannot be read, `harness machines` still shows
direct answers and warns that helpers, agent counts and provider availability
may be missing. The JSON output includes that warning in `unknown`.

**Where to see the report.** Use `harness machines` at the command line.
This version has no caller for `machine_view.body`. Publishing the table
on the Harness project page requires a separate sender.

`machine_view.body` accepts only the Harness project with its sole repository.
It can use `machine_table.public` to prepare a table from the same readings.
A successful read with no machines produces an empty table. A missing, busy
or unreadable list produces no view. In either case a sender should leave
the previous table in place.
If a single report is unreadable, the other machines keep their readings.
Without a current sample, the prepared table marks that machine `away`
and explains that its report could not be read.

The prepared table uses a configured machine name when one is available.
If the only name is a hostname with capitals, dots or other characters
outside the machine naming rules, the table shows a stable `host-` code
until the machine gets a usable name. The code grants no route for work.

A sender must check every text field before publishing, including machine
identifiers, and replace private identifiers with stable codes. The table
includes measurements, agent counts, filtered run names and elapsed times.
It omits private provider status, thread names, addresses and unknown values.

**T3** shows the share of one processor used by the server's main thread over the last two to three
minutes. The listener samples user and system time on the main task of `t3 serve` in its regular pass.
After a restart, a long gap or a missing reading, the figure is unknown. Over 85% counts as busy for
placement of helpers and independent readers. A missing figure leaves that choice to the other readings.
An overload or its end triggers an update. While the overload lasts, the listener renews the warning
about once a minute. Other measurements travel with the next ordinary update.
For several accounts the table shows the busiest current main thread and the largest write log.
The details omit the T3 line on machines reporting neither measurement.

The same line shows the size of the write-ahead log. Above 256 MiB the listener samples SQLite read locks.
The machine report names the program and process ID of the longest observed reader still holding a lock.
Readers first seen together share that distinction. A large log alone cannot identify a reader.
The measurement opens neither the database nor its log and changes no process. In JSON these fields are
under `t3` on each machine. Shared offers contain the load, reading time and log size only.

```sh
harness machines --set-up      # once on each machine, see "What a machine gives"
harness run --cores 4 --memory 6 --disk 2 --limit 20m --for hand-in -- uv run pytest -q
harness machines
harness machines --details
```

Starting a run needs Linux with systemd and a user service manager that answers. Without
one it refuses with `room_no_manager` and starts nothing.

**What it holds is the command and all processes that stay within its run.** Not
held are containers, browsers and services that something else manages, processes
that somebody moves out of the run, and whatever is started without `harness run`.
"Everything" and "ended" on this page mean the processes within the run. See
[the limits](#know-these-limits).

## What you ask for

| Option | Default | Meaning |
| --- | --- | --- |
| `--limit TIME` | required | The command is ended after this time. Write `90s`, `5m` or `1h`. |
| `--cores N` | 1 | Processor cores. The command cannot use more. |
| `--memory GB` | 2 | Memory for the command and all it starts. It is ended if it needs more. |
| `--disk GB` | 1 | Disk space it will need where it starts. **This is only counted, not enforced**: a command that writes more is not stopped. |
| `--for` | `check` | `release` goes first, then `hand-in`, then `check`, and last `look`: what no one has started by hand, such as a look after each edit. Otherwise a `look` is like a `check`. Within one purpose, first come, first served. |
| `--wait TIME` | `1h` | How long to wait for room. `0s` asks once. |
| `--label TEXT` | none | Shown by `harness machines --details`. Every user of the machine can read it, so keep private names out. |
| `--report FILE` | none | A new file for the outcome as JSON. An empty one says nothing about the run: the caller was ended, or the report could not be written. It never passes a gate. |

The command gets your folder, environment, file mode mask and the processors you
are kept to, for example by `taskset`. It gets no input.
Its output goes where yours goes.

**`harness run` inside a run is refused.** The outer run already holds the place
and everything the command starts, so call the inner command itself. The name of
the service gives it away, whatever `HOME` the command has been given. Where the
service cannot be told, as in some containers, nothing starts.

## How it ends

| Exit | Outcome in the report | Meaning | What a gate does |
| --- | --- | --- | --- |
| the command's own | `finished` | It ran to its end. A signal gives 128 and its number. | 0 passes, anything else fails. |
| 75 | `no_room` | It never ran. `reason` says what was missing at the end. | No result. Ask again later. |
| 124 | `timed_out` | Ended at `--limit`. | Fails, or runs again with more time. |
| 130 | `cancelled` | You ended `harness run`, for example with Ctrl-C, and nothing of it is left. | No result. |
| 70 | `cancelled` | You ended it, and nobody has seen its end. Something may still run. | No result. Look with `harness machines --details`. |
| 137 | `out_of_memory` | Ended because it needed more than `--memory`. | Fails, or runs again with more memory. |
| 70 | `lost` | It may have run in part and there is no result. | **No result, neither passed nor failed.** Start it again. |
| 70 | `not_started` | The command never began. With `--on`, once the content is there, [that is only said](#what-an-answer-is-worth). | No result. Correct what `reason` names. |
| 70 | `incomplete` | Only with `--tests`: the run proves nothing, whatever pytest returned. | Never passes. Look at the named tests or files. |
| 70 | `refused` | The request or the settings are wrong, or no manager answers. | No result. Correct the request. |

**70 never means that a test failed.** The last line on standard error says in
words which of them it was. A command can return any of these numbers too, so a
gate reads `outcome` in `--report`. Nothing is repeated on its own, except when a
machine goes away: then [`--on auto`](#wherever-there-is-room) starts a check again on another one, and
[`--on all`](#on-all-machines-at-once) gives its parts to the others.

**`proof` in the report says what a pass rests on.** `tests`: every single result
was counted here. `exit_code`: only the command's own number, which is all there
is without `--tests`. A gate that wants tests to have passed asks for `tests`.

Every report has a `schema`, now 1, and two times in UTC by the clock of the
machine that asked: `started_at`, when `harness run` was called, and
`finished_at`, when it had the answer. The wait for room is between them.

A program in Python reads it with `harness_core.results.read_report(path)`. That
refuses whatever is cut off, has another `schema` or contradicts itself, with
`report_unreadable`. A run that ended badly is a good report. Whether it was the
right commit and the right tests is for you to look at. Fields may be added
within one `schema`, so leave alone what you don't know.

The report keeps three more facts apart from how the command ended. Each is
true only if somebody saw it.

| In the report | True means |
| --- | --- |
| `ended` | The kernel sees no process within the run any more. |
| `removed` | Its folder is gone. |
| `looked` | With `--on`: what the command left was compared with the commit, to the end. |

What does not fit together is no outcome, whoever says it. Then the run is `lost`:

| Outcome | `exit_code` | `looked` | `ended` |
| --- | --- | --- | --- |
| `finished` | always there, -64 to 255. A negative one is a signal | true or false | true or false |
| `incomplete` | there or `null` | true or false | true or false |
| any other | always `null` | always false | true or false |

## What a machine gives

The limit belongs to the machine, and no caller can raise it. **Until a machine
has said what runs may take, nothing runs there.** `harness machines --details` then shows
the lines for `host.toml` in the user's harness config folder
(`~/.config/agent-harness` unless you moved it), filled in with a quarter of that
machine. `harness machines --set-up` writes them if there is no such file yet.
Into one that is there, you put them yourself.

```toml
[room]
cores = 12
memory_gb = 48
disk_gb = 100
max_load = 28              # no start that would go beyond this load; at least `cores` and a half
keep_idle_cores = 3        # leave this many cores idle, on average over the last minute
max_disk_wait = 10         # no start while somebody waits for the disk in more than 10 % of the last minute
keep_free_memory_gb = 26   # always leave this much to others
keep_free_disk_gb = 50
only_on_cpus = "16-31"     # runs stay on these processors, at least as many as `cores`
pause_file = "~/check-room/pause"
end = true                 # the last line. Without it the file was cut off
```

**All of them have to be there.** For a limit that you do not want, write `"off"`.
So a line that is missing, or has a slip in its name, stops every start. It never
means a wider limit.

**Change the file in one step.** Write a new one beside it, then give it the name:
`cp host.toml new.toml`, edit `new.toml`, `mv new.toml host.toml`. If you save it
in place, somebody may read half of it. That half is refused, and whoever waits
at that moment goes on waiting.

A start needs all of this at the same moment: nobody ahead in line, no pause,
enough of the machine's limit left, and enough memory, disk and idle cores
right now. Some of a core is always busy, so whoever asks for all cores may start
when all but half a core are idle. With `keep_idle_cores` that reserve counts in
full, so together with `cores` it has to leave half a core over. A run counts with
its full size from its start to the end of its last process. Of the memory that is
free right now it only takes away what it doesn't hold yet. A run that needs many
cores waits at the front of its line until enough
others are through. A small one behind it does not pass. **So let `cores` hold the two
largest runs that are usual there.** With 8, a run of 6 can't start beside one of 4: eight
others stood behind it for up to eight minutes, most of them for work of seconds.
`--wait` holds for all of that together. Everybody in line is told what is in the way, and not only whoever
is first. The first time, a line also says how long it waits at most. An agent
whose own command may not take that long gives a shorter `--wait`.

**Processors.** A run stays on the processors its caller is kept to, and with
`only_on_cpus` on those that are in both. Idle cores are counted on the same
ones. If they are fewer than `--cores`, the run is refused and does not wait.

**Disk.** Free space is read on the file system of the folder the command starts
in. What all runs together asked for is taken off it. Space that a command needs
somewhere else, for example in `/tmp`, is not looked at.

**The settings are read again before every decision.** A change also holds for
those who wait already. One of them that asks for more than the new limit is
refused. Runs that have started keep what they have.

**Which limit to set** when another project shares the machine: a run gives way to
other work on the processors but not on the disk, so `max_disk_wait` protects
others best. A service that says that it can wait (`IOSchedulingClass=idle`), such as a clean-up at night, doesn't count
there. `keep_idle_cores` keeps room for work that comes in bursts. Where
the machine's own weights put runs last anyway, it only makes them wait, so write `"off"`
there. Load counts both at once, and says less about which of the two is short. After a quiet
time the first run goes by the load of the last minute, because there is nothing else
to look at yet. With `only_on_cpus` that says nothing, so there it waits up to a minute. What a run used in that minute and is over by now
counts as idle, so the next one can have its cores at once.

A wrong setting stops every start with `room_settings_invalid`. That includes
settings that are possible one by one and never together, such as `memory_gb`
plus `keep_free_memory_gb` beyond what the machine has: a run of the full size
would wait for ever. The file may hold only parts that the harness knows, so a
misspelled `[rooom]` stops every start too.

## Let another project go first

Another project on the machine can hold back new starts for as long as its own
command runs. It needs no harness, only `flock`:

```sh
mkdir -p ~/check-room
flock -s -o ~/check-room/pause their-command
```

Runs that have started go on. Keep `-o`: without it, a server that the command
leaves behind holds the pause for good. The pause ends with `flock` itself, so
ending only `flock` lets runs start while the other command still works. If the
file cannot be read, nothing starts.

## Run on another machine

```sh
harness run --on big --cores 4 --memory 4 --limit 20m --tests -- uv run --no-sync pytest -q
```

The command runs at the top of the checkout, on exactly the commit you name with
`--commit` (default `HEAD`). It need not be pushed. What is not committed does
not travel. What the command prints comes back, all of it on standard output.
To receive files as well, use [`--bring`](#what-a-machine-has-to-be-able-to-do-and-what-comes-back).

1. The files of this harness that the other machine needs go there
   by name, as they are committed or released. If you have changed one of
   them, the trip is refused.
2. The command takes its place in **that** machine's room, by that machine's
   `[room]`. Until it has one, nothing else goes there.
3. The content of the commit goes there: folders and files, no history, no
   author. The place is held while it travels.
4. All that follows is one run there, with its limits and its end: unpack, build
   the environment, compare, the command, compare again. What a step leaves
   running is ended before the next one. Everything before the command has ten
   minutes together, and what comes after it two. `--limit` is for the command,
   and for `--prepare`.
   - With a `uv.lock`, the environment is built outside the source. A stale lock
     file is refused.
   - Every file is compared with the commit as raw bytes, with its executable bit
     and link target. A difference is named with its side, and the command does
     not run. New files are named and allowed, because a build may make some. A
     folder in which nothing is from the commit is named once, as `built/`.
   - The command gets a new, empty home and a short, fixed environment.
5. The run's home and the folder for temporary files are removed. The latter is in
   `/var/tmp`, where paths stay short enough for sockets. It lies on a disk also
   where `/tmp` is in memory. Downloaded packages can stay, up to 3 GB.
   [Automatic checks](#wherever-there-is-room) can also keep the source and installed packages.

**`--temp-in-memory`** puts that folder into `/dev/shm` instead. Tests that write
many small databases wait for the disk more than half of their time, and there
they do not. What lies in it counts in `--memory`, so a run that writes more than
that ends as `out_of_memory`. All runs share `/dev/shm`, which often has half of the
memory. If it is full before that, tests see "No space left on device". Nothing there
waits for a disk, and it is another file system. So the report says
`temp_in_memory`.

Some of our own tests need a real disk, and have the marker `on_disk`. `tmp_path`
gives them a folder in `/var/tmp`, also in a run like this:

- Placing skills has to tell a removed file from a new one with the same number, and
  a volume in memory never gives a number twice. A test without the marker that asks
  for that proof in memory fails and says so, unless a process of its own asks.
- Some commands want room: 20 GB for a copy of unfinished work, 10 GB where new work
  is offered, 5 GB for the shared place. A new test of that kind needs the marker, and
  only shows it once the memory is nearly full.
- Files that are exchanged, or whose writer is stopped in the middle, are tested on a
  file system that real files lie on.

**`--tests`** is for a pytest run that has to prove something. It is believed only
if every test found has a name of its own and exactly one result, and the command
left the content as it was. Otherwise the outcome is `incomplete`. A test that
failed makes it exit 1, also when the command itself returned 0. `--report` has
the counts, the names of all tests found (`collected_names`), of the failed and
of the skipped ones, and a digest of all names and of all results. An expected
failure counts as skipped.

- **The report does not know which tests you need.** Whoever does compares
  `collected_names` and `skipped_names` with their own list. It also cannot say
  that a run was the whole suite: what `-k` or a path leaves out was never found.
  So compare `command` too.
- **`runtimes`** has the versions of `python`, `node` and `uv` that a test finds
  there under these names, also where the command brings its own. `none`: there is
  no such program. `unknown`: it gave no version. More than one: the parts of a set
  did not find the same. Without `--tests` nobody looks, so it is not there.

A run spread over several processes by `pytest-xdist` always ends as
`incomplete`: its main process sees the results, but not which tests were found.
Add `-n 0` at the end of the command, which also undoes an `-n` in the project's
settings. For more speed, use `--parts`.

**When the connection drops, the run ends.** On a machine that you have named, nothing is repeated on its own.
`harness machines --details` shows how the trips of the last 30 days ended.

### Programs and preparations that a run needs

```sh
harness run --on big --tool node-22 --prepare 'npm ci' --limit 10m --tests -- uv run --no-sync pytest -q
```

**`--tool node-22` asks for a program and the first number of its version.** Where it
is, the machine that runs says in its own `host.toml`:

```toml
[tools]
node-22 = "~/tools/node-22/bin/node"    # the program itself, absolute or below the home folder
```

- Nothing is searched, fetched or chosen. **If the line is missing, leads to no
  program called `node`, or that one says that it has another version, the run is
  `not_started`** before it waits for room. One line says what is missing and on
  which machine. `--on auto` passes over such a machine.
- Its folder comes first on the path of everything that runs: the preparations,
  the search for the tests and each part. So `npm` beside `node` is found too.
- `tools` in the report has the whole version: `{"node-22": "22.24.0"}`. With
  `--tests`, `runtimes.node` says what a test found under that name. Compare the
  two if the command brings an environment of its own, which may have another one.
- A machine needs no `[tools]`. Put the line there only when this version of the
  harness is installed: an older one refuses a part that it does not know.

**`--prepare 'npm ci'` runs one command once**, at the top of the copy, after the
environment is built and before everything is compared with the commit. Give it
again for the next one. It is split into words as a shell would, and there is no
shell: for a variable or a pipe, write `--prepare "sh -c '…'"`.

- **Its time is taken off `--limit`.** With `--parts` that is the limit of the
  search for the tests, which comes right after it. What it made is there for all parts.
- One that does not succeed is the last, and the run is `not_started` with
  `prepare_failed`. What it leaves running is ended.
- **What it writes has to be new.** If it changes a file of the commit, the command
  does not run.
- `prepare` in the report has one row for each that has begun, with `argv`,
  `exit_code` and `ran_s`. Without an exit code it was ended at the limit, or
  there is no such program.

### What a machine has to be able to do, and what comes back

```sh
harness run --on auto --need small-db --bring out --limit 10m -- sh -c 'run-it > "$HARNESS_OUT/log.txt"'
```

**`--need small-db` sends the run only to a machine that says it can do that.** The word is yours. A machine says it in its
own `[room]`. Put this optional line before the final `end = true` line.

```toml
can = ["small-db", "copies"]
```

A run that needs a word which no machine has is refused at once, with the reason for each machine. Write `can` only when this
version of the harness is installed: an older one refuses a `[room]` with a line that it doesn't know.

**`--bring FOLDER` brings back what the command writes into `$HARNESS_OUT`**, even if the command failed.
Use a new or empty folder. Files appear together after the complete archive and the result arrive.
Symbolic links stay behind. A lost run leaves no files. The report says `brought: true` only after delivery.
If delivery fails after a command exited successfully, the run is `incomplete` and exits with 70.
Use this for a single command without `--parts`.

**A newer check ends the older one of the same thread**, if it has the same command in the same folder and the commit has moved
on since. Whoever asks the same again no longer reads the first answer. The older one says so and exits with 130.

- Two on the same commit both run. So does everything with `--commit`, `--for hand-in` and `--for release`.
- Use `--instead-of NAME` to keep separate series of checks. Only checks with that same name, thread, checkout and command
  replace each other. Preparation steps, requested tools, capabilities and test selection must also match.

For a single command the report includes `cpu_us`, the CPU microseconds used by the command and its children,
and `peak_bytes`, peak memory charged to the service through the end of the command, including setup.
Divide `cpu_us` by `ran_s * 1000000` for average cores when `ran_s` is positive. A missing measurement is `null`.
For a test set, read the counters for each part in `tests.parts`.

The folder there may have another name each time. A command that needs it in a variable
says so itself: `-- sh -c 'PACKS="$PWD/packs" exec uv run --no-sync pytest -q'`.

### A test set in parts

```sh
harness run --on big  --parts 48 --limit 10m --for release --tests -- uv run --no-sync pytest -q
harness run --on here --parts 14 --limit 5m --tests -- uv run --no-sync pytest -q tests/test_a.py
```

The tests are found once and cut into at most `N` parts, 200 at the most. Each
part is a run of its own, with its own place, home and temporary folder. So
`--cores`, `--memory`, `--limit` and `--wait` hold for one part, and as many run
side by side as the machine has room for.

**The parts are cut by time.** The harness remembers how long each test took in the
runs that you asked for on this machine, and gives every part about the same
seconds. **The quick tests go first, and the new ones with them.** Quick means half
a second at most. In this repository that is five out of six tests in a fifth of
the time, and six of its last nine red runs had an error in one of them. After them
the longest part goes first, so that nobody waits for one that began last. If the
longest part would grow by more than a fifth that way, as it can with few parts, all
go by their length.

A file stays in one part unless it takes longer than a part's share. Then it is cut
into pieces, so few parts load it. Its quick tests and its other ones can be in
different parts. A new test counts like the middle one, and without any times all
count the same. A time decides the cut and never the verdict. So about as many parts
as the machine has cores for you are enough. Only the first run of a repository
needs more.

The times are in `durations/` in the state folder, one file for all worktrees of a
repository. It has a digest instead of each test's name, because the name can hold
values and all of these times go along with the content. Each goes half the way to
the new one, and one that is 30 days old is forgotten. Only tests that passed are
measured. If the file cannot be read, the run names it and goes on without it. Delete
it then.

**To repeat a part that did not pass**, take `given` in its row of the report: its
tests, in their order. Written into a file, one on each line, they run again with
`pytest @FILE`. A new run of the set is cut in another way.

**`--on here`** does the same on this machine: on a clean copy of the commit and
not in your folder. It is a trip like any other, so it needs a `[machines]` in
`host.toml` too. An empty one is enough. Its folder is in
`~/.cache/agent-harness/trips`.

### Wherever there is room

```sh
harness run --on auto --limit 5m -- uv run --no-sync pytest -q tests/test_a.py
```

**`--on auto` finds the machine by itself.** Nobody has to know which one is empty, and nobody names one.

1. On Linux with systemd, the listener asks each eligible machine for room every two seconds over one connection
   while someone has asked for it in the last ten minutes. The run goes straight to the most idle machine with
   room among replies at most three seconds old: the one of which the largest part is idle, in fifths, and among equals
   the one with more places. A big machine on which others work can have more free places and still be ten times slower.
   Missing replies matter only if none of those machines can start.
   The listener retries a broken connection after ten seconds. With no fresh replies the run asks everyone at once
   and waits at most half a second after the first free reply. Each machine checks its queue and limits before accepting.
   A refusal gives the next machine its turn immediately. The run, its files and its answer have one private connection.
   For each remote machine recently asked, the listener also opens one unused connection and loads the helper.
   It reserves no place. One check can take that connection if its destination and helper code match.
   The listener starts a replacement as soon as the check takes it. Other checks open their own connections
   when none is ready. A connection waits unused for at most ten minutes. Releases always open a fresh one.
2. **If none has room, the run stands in line at all of them at the same time**, and the first one that really
   has room gets it. The others are let go before anything has reached them. So it runs once, and it never waits
   at a full machine while another one becomes free.
3. **If that machine goes away in the middle, a check starts again on another one**, at most twice. That is said,
   and the report has it in `went_away`. For `--for release` it is `lost`, as everywhere: whoever releases decides.

**On a machine with [`light = true` in `[listener]`](listener.md#what-only-one-machine-wants),**
`--on auto` and `--on all` first use only the other machines. If one can take the work but is busy,
the run waits there. Reaching `--wait` ends the wait. Only if no other machine can take the work
does the harness announce that it will try here. An explicit `--on here` still runs here.

- **Another machine is asked only if its entry says `any = true`.** Without that line, work goes there only when
  somebody names the machine. `checkouts` holds as well. To let only some checkouts go there unasked, write two
  entries for the same machine.
- Whoever gives no sign of life for 10 seconds is passed over, and so is one that could never take this run.
- As with every trip, only the content of the commit goes there: no environment variables, no sign-in, nothing
  uncommitted.
- `--wait` holds for all of it together, also for a second start.
- `--on any` is the old name of the same thing.

**A single automatic check can use a workspace again.** Only the machine that got the run receives
the files missing from its store. It holds the workspace for this run alone, restores the requested
tree and checks the files against the commit before starting the command. It removes leftovers
between runs and checks the installed packages before reusing them. A timeout, interrupted cleanup
or change to a tracked file makes the next run start fresh.

The store and workspaces live under `~/harness-places` on the chosen machine. In `--report`,
`workplace.warm` says whether the folder was reused, `sent_bytes` counts the Git pack,
and `files_ms` and `packages_ms` give the time to prepare each. An empty store receives the whole
tree. If the store fails before setup, the caller tries a fresh copy on the same machine.
A failing preparation or command does not trigger this retry. Named machines, hand-ins,
releases and `--parts` always use a fresh copy without the store.

**With `--prepare` an automatic check uses the store only for transfer.** It gets a fresh folder
with its own Git objects and runs every preparation there. The report lists preparation time
under `prepare`. The answer can return with `cleanup` set to `pending` and `removed` false.
The machine reserves disk while removal is running. `harness machines --details` lists a failed
removal with its path. Leftovers use disk but hold no reservation. The next trip in the same
location clears folders that have no lock holder or live service.

**A receiver that manages pnpm itself** can use `--on auto --packages pnpm` for a single check
without `--prepare`. Each slot has its own stable path and lock. The caller still runs its checks
and selects the pinned Node and pnpm before asking for packages. No installation runs on its behalf.

1. If the project requires install scripts or has an unrecognized build policy, use its normal
   installer. Do the same when `HARNESS_PNPM` is absent, including on a fresh fallback.
2. Otherwise, with `CI=true`, `HUSKY=0` and the store selected, run
   `"$HARNESS_PNPM" restore "$pin"`, where `pin` names the pinned `pnpm.cjs`.
   Only a successful `ready` skips installation. A successful `fallback` means use the normal
   installer. A nonzero status stops setup because a clean folder could not be confirmed.
3. On `install`, run `pnpm install --frozen-lockfile --prefer-offline --package-import-method=copy --ignore-scripts --ignore-pnpmfile`
   using that pin. Stop on failure. Immediately after success, before any command can change
   a package, call `"$HARNESS_PNPM" installed "$pin"` to record the installation.

The helper compares the project manifests, lock, patches, configuration, tool identities and
installed files. Changed or interrupted installations are discarded. Packages are moved out of
the source between checks, so another check cannot see them before verification. Retained pnpm
slots share a 40 GB machine budget. The oldest unused slots go first. The report gives
`workplace.pnpm` and `workplace.packages_ms` for the guarded step. A fallback's own installation
time belongs to the caller. The helper also writes `$TMPDIR/harness-pnpm.json`.

**Only one part of a set waits in line at a time.** The next one joins when that
one has started. So whoever comes later with a small check waits for one part and
not for the whole set.

**The set passes only if every test found has exactly one result over all parts,
none has failed, and no part has changed the content.** What a passed part prints
is not shown. You hear of a failed test as soon as its part has ended. Once the parts
of three quarters of the tests have ended, a line says how many have a result.
**Neither is the verdict**, which needs all of them. At the end you see one line for
the whole, the failed tests, and each part that did not end well.

| What happens to a part | The whole says |
| --- | --- |
| A test in it fails | `finished`, exit 1. The other parts run to their end, so you see all failures |
| `timed_out`, `out_of_memory`, `lost` | The same, after the other parts are through |
| It gets no room, or cannot be started | `incomplete`, and no further part starts. If no part has run: `not_started` if one of them could not be started, otherwise `no_room` |
| No further part was started | It is in the report too, with the reason `not_tried` |
| Nothing is heard of it, though the other end says that all is over | `incomplete`, `ended` is false. Nobody knows what it does |
| You cancel, or the line breaks | `cancelled` or `lost`. All parts end |

Nothing is repeated on its own. In `--report`, `tests.rest` names every test
without a result, also when the set broke off, and `tests.parts` has one row for
each part.

### On all machines at once

```sh
harness run --on all --parts 60 --limit 5m --tests -- uv run --no-sync pytest -q
```

`--on all` shares one set between the machines [eligible for `--on auto`](#wherever-there-is-room).
It needs `--parts`.
There is one queue and one verdict.

- Each machine gets the content, finds the tests and cuts them itself. All cut them
  in the same way, so part 7 is the same everywhere.
- **A place asks for its part only once it has room.** So a machine that is busy or
  slow gets fewer parts, and none is kept from the others by it. Cut the set into
  more parts than there are places. Only then can the faster one take more.
- **A machine that goes away gives its parts back**, and the others run them. What
  it had told before that counts. The others begin about 45 seconds after its line
  broke, because by then its end has noticed that and ended the run. Only a machine
  that was suspended goes on for a moment when it wakes up. Nobody listens to it then.
- **So a part can run twice, and that is said**: on the terminal, and in `broke_off`
  in the row of the machine that went away. A part that ends its machine and passes
  on the next one is worth a look. It is given again only once. If the next machine
  goes away with it too, or nobody runs it again, it is `lost`, and the others go on
  with the rest.
- Nobody waits for a machine that never got room, once all parts have ended.
- **The first list of tests is the one that is shared out.** A machine that finds
  other tests gets no part and is done (`other_tests`). A test that only it has found
  has no result, so the whole is `incomplete`. If nobody finds any test, the whole
  is `incomplete` too (`not_all_found`), whatever the command returns.

The set passes by the same rule as on one machine. In the report `machine` is
`all`, and `machines` says for each how it ended there and which `parts` it had.
`removed` is true only if every machine that had a part has said that its folder is
gone. `clean_up_not_heard` names one that had not after 10 seconds.
Each row in `parts` of `tests` has the name of its machine in `on`.

**A machine that should take no part** says so itself, in its own `[room]`:
`shared_sets = false`. That holds for whoever asks, also when it is the one you sit
at. Only this line of `[room]` and `can` may be missing. Everything else still
runs there.

### What cannot travel

| In the commit | Why it is refused | Instead |
| --- | --- | --- |
| A submodule | It is a pointer to another repository. That content is not in the commit. | Run it on this machine. |
| Files behind a filter, such as Git LFS | The commit holds only a pointer to them. A test that just asks whether the file is there would pass. | Run it on this machine. |
| Files that Git rewrites on checkout: `eol=crlf`, `ident`, `working-tree-encoding` | The file there would differ from the bytes in the commit, so the proof fails and names it. | Run it on this machine, or store those files as they should be and mark them `-text`. |

The first two are refused here, before anything connects. The third is found by
the proof there, before anything runs.

### Allow a machine

**`[machines]` in `host.toml` is the switch for everything with `--on`**, also for
`here`, `auto`, `all` and `--parts`. Without it nothing goes anywhere, and neither if it is
no table or one of its entries is wrong. One table for each machine, on this
machine:

```toml
[machines.big]
ssh = "big"                       # a name from ~/.ssh/config that needs no password
folder = "harness-trips"          # ours there, in the home folder or absolute
python = "/usr/bin/python3.15"    # the version this harness needs
uv = ".local/bin/uv"
checkouts = ["~/code/project"]    # whose commits may go there, with all their worktrees. A folder with several of them is one line
any = true                        # `--on auto` and `--on all` may choose it. Without this line: only by name
```

**A Linux inside Windows** needs one line more, because SSH ends in Windows there:

```toml
shell = "wsl.exe -- bash -ls"     # starts bash, which takes its commands from its input. No other shell will do
```

`numbers = true` has nothing to do with runs: that machine
[gives the numbers of migrations](migrations.md#on-several-machines) for this one.

**A machine that may help with one project only** goes into `[helpers.NAME]`, with
the same lines as above:

```toml
[helpers.spare]
ssh = "spare"
folder = "harness-trips"
python = "/usr/bin/python3.15"
uv = ".local/bin/uv"
checkouts = ["~/code/our-own"]    # for all others this machine does not exist. An empty list: for none
any = true
```

Only `harness run` and `harness machines` read that table, and only in one of these
checkouts. Whoever works in another one doesn't see the name, and `--on spare` is
`machine_unknown` there. Once an hour each one is asked whether it answers
and [which version it has](release-check.md#which-version-is-where), unless
`[machines]` has the same address. If one with `any = true` doesn't,
[a line](desk.md#as-a-lead) says so: a run only passes it by. A name stands in one of the two tables, and what has
nothing to do with runs, such as `numbers`, is refused here. **A harness from
before 25 December 2026 knows neither this table nor `shared_sets`** and refuses the
whole file, so write them only when every harness that reads it is newer.

`folder` has to lie in the file system of Linux, not below `/mnt/c`. On the drive
of Windows every file counts as a program, so no file would be as in the commit.

**List only a machine that you trust to tell the truth.** What runs there is proven
by our own program, but that machine runs the program. All checks here are
against faults, broken lines and answers that do not add up. None of them helps
against a machine that lies.

**An entry has to hold when something leaves.** It is read before the connection,
and once more right before the content goes, because hours of waiting may lie
between. If the machine, its folder or programs, this checkout or, with `--on auto` or
`all`, `any = true` is no longer the same, the content stays here and the run is
`not_started` with `machine_settings_changed`. By then something holds the place
there. It is ended, and `ended` is true only if that was heard. Other changes in
the file do not matter. **After the first byte of the content nothing can be taken
back.** Whoever removes the entry then does not end the run. A cancel does.

A checkout is known by its folder and not by the address of its remote, which
anyone can change in a clone. The other machine needs Linux with systemd, a user
service manager, Git, and a shell that prints nothing by itself. Set its `[room]`
there. `harness machines` then asks every listed machine as well.

## What holds a run

Each run is one transient service of your user service manager. All processes that
stay within it are ended when the command ends, at a limit, or when `harness run`
ends, also those that open a session of their own. A caller that is stopped or
hangs for 30 seconds loses its run, because it no longer says that it is there.
The service manager is the only record of runs, so there is no list to repair
after a crash.

**Whether somebody is still in there, only the kernel says.** Each run is a group
of its own there. In it are the process that supervises the run, and one group,
`work`, for all steps. After a step, all of `work` is ended with one write. The
next step begins only when `work` is empty, nobody but the supervisor is beside
it, and `work` is empty at a second look. Only the supervisor starts processes in
there, and each of them enters `work` before it becomes a step. So whoever is
beside it has moved there. After the last step the service itself ends, and all that is left with
it.

A run is over when somebody was seen in its group before, and now it is empty or
gone. That the manager does not list it any more proves nothing.

### What a run counts as

Nobody gives room back. Whoever wants to start looks at all runs anew, at what the
service manager says and at what the kernel sees:

| The manager says | Somebody is in its group | It is empty or gone | That cannot be seen |
| --- | --- | --- | --- |
| It is being started | its size | its size. The manager gives up after 30 seconds | everything |
| It is active, stopping, has failed, or is over | its size | nothing | everything |
| It does not list it | everything | nothing | everything |
| It lists it without a size in whole numbers | everything | nothing. While it is being started: everything | everything |
| It lists it in another place | everything | everything | everything |

**"Active, and nobody in it" counts as nothing.** The supervisor lives in that
group for as long as the run does. So an empty one is no run that is about to work.

**"Everything" means that nobody starts until it is over**, however old it is:
nobody can say what it takes, and it may be needed. Everybody in line is told so
with `run_unknown`. `harness machines --details`, and whoever runs out of patience, names the
machine and the service, says why and since when, and gives the one command that
ends it. As soon as nobody is in its group any more, all goes on by itself. Only a
run in another place has to be ended by a person.

### One moment decides

The service starts empty and gets its command only when the manager lists it.
**The last byte of that command is the moment of no return.** For another machine
it is the end of the content. Before it, "not started" is a fact. After it, only
an answer says how it ended. Without one it is `lost`. `lost` is neither passed
nor failed: ask again.

| When | You cancel | The caller is killed, or the line breaks | Something fails |
| --- | --- | --- | --- |
| It waits for a place | `cancelled` | Nothing began. It leaves the line. With `--on`: `not_started` | `no_room` when the patience ends |
| The service starts, the content travels | `cancelled` | Nothing began, the service ends. With `--on`: `not_started` | `not_started` |
| **The last byte** | It is not sent. In the very same instant it may still go out. Then the row below holds | `lost` if nobody knows whether it arrived | `not_started` if it could not be written |
| Build and compare there | `cancelled` | `lost` | `not_started`, with the step |
| The command runs | `cancelled` | All of it ends. With `--on`: `lost` | as recorded there, else `lost` |
| A look at what it left | as the command ended, `looked` is false | With `--on`: `lost` | as the command ended, `looked` is false |
| The answer has arrived | as it says | as it says, `removed` is false | as it says, `removed` is false |

**A cancel closes the line to the supervisor at once**, and no step begins after
that. On another machine it takes the way there and up to 0.2 seconds more, so a
step may still begin. It is ended with the rest.

If this machine sleeps, a run on it goes on when it wakes, and the time between
does not count. With `--on`, the other machine hears nothing in the meantime. After
30 seconds it ends the run, and the answer is `lost`.

### What an answer is worth

The other machine says how a run there has ended. This one believes what fits to
where it stands, and works out the rest itself. **What the other end says of itself
can take a pass away. It never makes one.**

| Where this machine stands | "It ended so" | "It never began" | Silence, a broken line, something unknown | You cancel |
| --- | --- | --- | --- | --- |
| Before the end of the content | not believed: `not_started` | believed. Nothing can have run | `not_started` | `cancelled` as soon as it answers. Without an answer after a minute `ended` is false, and the exit is 70 |
| After it | believed if it adds up, otherwise `lost` | **only said** | `lost` | the same as above |
| Parts of a set have come in | worked out here, as soon as every part is heard, also those that were never tried | only if every part says so | `lost`, with all results so far and the tests without one | the same as above |
| The result is there | it stays | it stays | it stays, `removed` is false | it stays |

**"It never began" is only said once the content is there.** If that word is wrong,
whoever starts the job again runs it twice. The harness does that by itself only
with `--on auto` and without `--for release`. For a job that must not run twice, look at what it has
done before you start it again.

| In the report | What it is |
| --- | --- |
| `tests` | Counted here, result by result: found once, one result each, none failed. The parts have to be exactly what was found, and each of them is asked with exactly the tests it was given. |
| `exit_code` | The word of the other end. With `--tests` it can only take a pass away. |
| `looked`, `changed` | Its word too. Both can only take a pass away. |
| `ended`, `removed` | Its word too. If one is missing, a line says so. |
| `waited_s`, `ran_s`, `run`, `reason` | Its word, to read. Nothing depends on them. |

### Know these limits

- Containers, browsers and services that something else manages are outside.
  A command that starts a container has to end it, and its use is not counted.
- **A process that its own user moves out of the run is seen by nobody.** The
  same user may put it into any other group of theirs. It is then neither ended
  nor counted, and it could still write into the content between two steps. Only
  an account of its own for runs would prevent that. What leaves only `work` and
  stays within the run is noticed, and no further step begins. Missed is only
  what moves at least twice between these looks, on purpose.
- A process that hangs in the kernel, for example on a disk that does not answer,
  cannot be ended by anybody. The step then fails after 10 seconds, and the run
  keeps its place until the process is gone.
- With `--on`, a short temporary folder is made in `/var/tmp` or `/dev/shm`,
  for programs that need a short path. If the machine kills the trip between making it
  and noting its name, that empty folder stays there.
- A command that reads its own limits from its group finds no `cpu.max` there, but
  two levels above. The limits hold all the same. A program that sizes itself by
  them may start more threads than it has cores.
- A run takes only the processor time that other work of the same service
  manager leaves over. One for `release` does not stand back like that: it has the
  weight of any other service, so it gets its cores also where other runs want the
  same ones. No run gives way to work outside of the service manager, such as a
  login session over SSH. On a machine whose service manager has a higher weight
  than its sessions, the session got 1 of 10 seconds of a core they shared.
  `harness machines --details` says so on such a machine. Set `only_on_cpus` and `max_load`
  there.
- Runs end when the user's service manager ends. Without lingering
  (`loginctl enable-linger`) that is the last sign-out.
- A different harness state folder is a different room. The two do not count
  each other's runs, but both see what is in use.
- Commands that somebody starts without `harness run` are not held back. They
  are seen as busy cores, memory and load.

## Messages

| Code | What to do |
| --- | --- |
| `room_no_manager` | Check `systemctl --user status`. In a service or container, set `XDG_RUNTIME_DIR`. |
| `room_too_large` | Ask for no more than the shown limit, or let the machine's owner raise it. |
| `room_too_few_processors` | You are kept to fewer processors than you ask for. Ask for fewer cores, or start it without `taskset`. With `processors=0`, `only_on_cpus` and your own processors exclude each other. |
| `room_disk_never_enough` | The whole file system is smaller than what you ask for plus `keep_free_disk_gb`. Start it in a folder on a larger one. |
| `room_no_such_folder` | The folder to start in is gone. |
| `room_not_set` | This machine has not said what runs may take. `harness machines --set-up`, or add the lines it shows to your `host.toml`. On another machine, do it there. |
| `room_run_inside_a_run` | Call the command itself. The run around it holds its place already. |
| `room_group_unknown` | It cannot be told whether this is a run already, as in some containers. Start it outside. |
| `trip_code_changed` | You have changed a file of the harness that would go there. Commit it, or use an installed release. |
| `room_settings_invalid` | Correct the named setting in `host.toml`. `missing`: write it, or `"off"`. With `reason=never_met`, `with` names the other setting it cannot go together with. |
| `host_settings_invalid` | `host.toml` has a part that nobody knows (`known` lists them), or is not TOML. |
| `room_pause_unreadable` | Correct the pause file or its folder. |
| `room_run_unknown` | Nobody can say what one of the runs takes. The line below names it and what ends it. See [what a run counts as](#what-a-run-counts-as). `why=not_listed`: the manager does not list it. `listed_without_a_size`. `listed_elsewhere`: in another place than runs have. `not_to_be_seen`: the kernel does not say whether anybody is in it. |
| `no_group_control`, `group_elsewhere` | This machine does not let a run have a group of its own, or puts it somewhere unexpected. Nothing can be held there, so nothing starts. |
| `machine_settings_invalid` | Correct the named setting of that machine in `host.toml`. |
| `machines_not_set` | `host.toml` has no `[machines]`, so nothing goes with `--on`. Add it. An empty one is enough for `here`. |
| `machine_not_for_this_checkout` | The machine's owner has to list this checkout. |
| `machine_lacks` | That machine doesn't say in `can` that it can do what `--need` asks for. |
| `machine_only_by_name` | It has no `any = true`. Name it with `--on`. |
| `machine_settings_changed` | Its entry in `host.toml` has changed since it was chosen. The content was not sent. Start it again. |
| `tool_unknown`, `tool_missing`, `tool_wrong_version` | That machine lacks a program that `--tool` asks for. The line in the output names it, and what is wrong with `[tools]` in its `host.toml`: no such line, no such program there, or one with another version. |
| `tool_hidden`, `tool_settings_invalid` | The folder of one tool also has a program with the name of another. Or `[tools]` is no table. |
| `prepare_failed` | A command given with `--prepare` did not return 0, or was ended at `--limit`. What it printed stands above. `prepare_timed_out`: it could not even be ended in time. |
| `content_has_submodule`, `content_has_filter` | See [what cannot travel](#what-cannot-travel). |
| `connection_…` | `closed`: the line broke or the other end stopped. `silent`: 30 seconds without a sign of life. `one_way`: it no longer heard us. `stuck`: alive, but no answer long after its own limits. `not_understood`: something else spoke first, such as a greeting of the shell, or the answer is not one of ours. |
| `room_not_for_shared_sets` | That machine takes no part in `--on all` (`shared_sets = false`). The others do its share. |
| `names_timed_out` | With `--on all`: the place had room, but heard for a minute not which part it was for. The part went to somebody else. |
| `report_unreadable` | There is no result. `missing`: no plain file of yours is there. `empty`: the caller was ended, or it could not be written. `not_json`, `malformed`: it is cut off or not from `harness run`. `unknown_schema`: another version of the harness wrote it. Start the run again. |
| `room_place_lost` | Somebody removed the waiting file. Ask again. |
