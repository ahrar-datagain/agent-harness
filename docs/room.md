# Room for heavy commands

`harness run` starts a command once this machine has room for it. Agents that
share a machine need not ask each other for a turn. `harness machines` shows
who has room, who waits and what is idle.

```sh
harness run --cores 4 --memory 6 --disk 2 --limit 20m --for hand-in -- uv run pytest -q
harness machines
```

It needs Linux with systemd and a user service manager that answers. Without
one it refuses with `room_no_manager` and starts nothing.

## What you ask for

| Option | Default | Meaning |
| --- | --- | --- |
| `--limit TIME` | required | The command is ended after this time. Write `90s`, `5m` or `1h`. |
| `--cores N` | 1 | Processor cores. The command cannot use more. |
| `--memory GB` | 2 | Memory for the command and all it starts. It is ended if it needs more. |
| `--disk GB` | 1 | Disk space it will need. This is only counted, not enforced. |
| `--for` | `check` | `release` goes first, then `hand-in`, then `check`. Within one purpose, first come, first served. |
| `--wait TIME` | `1h` | How long to wait for room. `0s` asks once. |
| `--label TEXT` | none | Shown by `harness machines`. Every user of the machine can read it, so keep private names out. |
| `--report FILE` | none | A new file for the outcome as JSON. An empty one means that the caller itself was ended. |

The command gets your folder, environment, file mode mask and the processors you
are kept to, for example by `taskset`. It gets no input.
Its output goes where yours goes. A command that calls `harness run` again
keeps the room it has, under its own time limit.

## How it ends

| Exit | Outcome in the report | Meaning |
| --- | --- | --- |
| the command's own | `finished` | It ran to its end. A signal gives 128 and its number. |
| 75 | `no_room` | It never ran. `reason` says what was missing at the end. |
| 124 | `timed_out` | Ended at `--limit`. |
| 130 | `cancelled` | You ended `harness run`, for example with Ctrl-C. |
| 137 | `out_of_memory` | Ended because it needed more than `--memory`. |
| 70 | `lost` | It may have run in part and there is no result. |
| 70 | `not_started` | The command could not be started. |
| 70 | `refused` | The request or the settings are wrong, or no manager answers. |

A command can return these numbers too. Read `--report` where it matters.
Nothing is repeated on its own.

## What a machine gives

The limit belongs to the machine. No caller can raise it. Without settings,
all runs together get a quarter of the cores, memory and free disk space.
Change that in `host.toml` in the user's harness config folder
(`~/.config/agent-harness` unless you moved it):

```toml
[room]
cores = 12
memory_gb = 48
disk_gb = 100
max_load = 28              # optional: no start that would go beyond this load
keep_free_memory_gb = 26   # optional: always leave this much to others
keep_free_disk_gb = 50     # optional
only_on_cpus = "20-31"     # optional: runs stay on these processors, at least as many as `cores`
pause_file = "~/check-room/pause"   # optional, this is the default
```

A start needs all of this at the same moment: nobody ahead in line, no pause,
enough of the machine's limit left, and enough memory, disk and idle cores
right now. A run counts with its full size from its start to the end of its
last process. That errs on the full side. A run that needs many cores waits
at the front of its line until enough others are through.

With `only_on_cpus`, idle cores are counted only among those.

A wrong setting stops every start with `room_settings_invalid`.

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

## What holds a run

Each run is one transient service of your user service manager. Everything it
starts is inside, also a process that opens a session of its own. All of it is
ended when the command ends, at a limit, or when `harness run` ends. A
caller that is stopped or hangs for 30 seconds loses its run, because it no
longer says that it is there. The service manager is the only record of runs,
so there is no list to repair after a crash.

Know these limits:

- Containers, browsers and services that something else manages are outside.
  A command that starts a container has to end it, and its use is not counted.
- A run takes only the processor time that other work of the same service
  manager leaves over. It does **not** give way to work outside of it, such as a
  login session over SSH. On a machine whose service manager has a higher weight
  than its sessions, the session got 1 of 10 seconds of a core they shared.
  `harness machines` says so on such a machine. Set `only_on_cpus` and `max_load`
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
| `room_settings_invalid` | Correct the named setting in `host.toml`. |
| `room_pause_unreadable` | Correct the pause file or its folder. |
| `room_run_unreadable` | A run was started by another version of the harness. Wait for it to end. |
| `room_place_lost` | Somebody removed the waiting file. Ask again. |
