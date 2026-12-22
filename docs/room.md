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
| `--disk GB` | 1 | Disk space it will need where it starts. **This is only counted, not enforced**: a command that writes more is not stopped. |
| `--for` | `check` | `release` goes first, then `hand-in`, then `check`. Within one purpose, first come, first served. |
| `--wait TIME` | `1h` | How long to wait for room. `0s` asks once. |
| `--label TEXT` | none | Shown by `harness machines`. Every user of the machine can read it, so keep private names out. |
| `--report FILE` | none | A new file for the outcome as JSON. An empty one means that the caller itself was ended. |

The command gets your folder, environment, file mode mask and the processors you
are kept to, for example by `taskset`. It gets no input.
Its output goes where yours goes. A command that calls `harness run` again
keeps the room it has, under its own time limit. When that inner run is over,
everything it started is ended, as with any other run. Only if the inner
`harness run` itself is killed does the outer run end what is left of it.

## How it ends

| Exit | Outcome in the report | Meaning | What a gate does |
| --- | --- | --- | --- |
| the command's own | `finished` | It ran to its end. A signal gives 128 and its number. | 0 passes, anything else fails. |
| 75 | `no_room` | It never ran. `reason` says what was missing at the end. | No result. Ask again later. |
| 124 | `timed_out` | Ended at `--limit`. | Fails, or runs again with more time. |
| 130 | `cancelled` | You ended `harness run`, for example with Ctrl-C. | No result. |
| 137 | `out_of_memory` | Ended because it needed more than `--memory`. | Fails, or runs again with more memory. |
| 70 | `lost` | It may have run in part and there is no result. | **No result, neither passed nor failed.** Start it again. |
| 70 | `not_started` | The command never began: it was never handed over, or could not be started. | No result. Correct what `reason` names. |
| 70 | `incomplete` | Only with `--tests`: the run proves nothing, whatever pytest returned. | Never passes. Look at the named tests or files. |
| 70 | `refused` | The request or the settings are wrong, or no manager answers. | No result. Correct the request. |

**70 never means that a test failed.** The last line on standard error says in
words which of the four it was. A command can return any of these numbers too,
so a gate reads `outcome` in `--report`. Nothing is repeated on its own.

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
max_load = 28              # optional: no start that would go beyond this load; not less than `cores`
keep_idle_cores = 4        # optional: leave this many cores idle, on average over the last minute
max_disk_wait = 10         # optional: no start while somebody waits for the disk in more than 10 % of the last minute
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
others best. `keep_idle_cores` keeps room for work that comes in bursts. Load
counts both at once, and says less about which of the two is short. With
`keep_idle_cores`, the first run after a quiet time waits up to a minute, until
there is a minute to look at.

A wrong setting stops every start with `room_settings_invalid`. That includes
settings that are possible one by one and never together, such as `memory_gb`
plus `keep_free_memory_gb` beyond what the machine has: a run of the full size
would wait for ever. The file may hold only parts that the harness knows, so a
misspelled `[rooom]` stops every start too. It does not mean the defaults.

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
Files that it writes there do not.

1. The other machine gets this harness and asks whether its own pause is free.
   While another project holds it, nothing else goes there. That waiting counts.
2. The content of the commit goes there: folders and files, no history, no
   author. Every file is compared with the commit as raw bytes, with its
   executable bit and link target. A difference is named with its side, and
   nothing runs.
3. With a `uv.lock`, the environment is built outside the source. A stale lock
   file is refused.
4. The command takes its place in **that** machine's room, by that machine's
   `[room]`. It gets a new, empty home and a short, fixed environment.
5. The folder there is removed, and with it one for temporary files in `/tmp`,
   where paths stay short enough for sockets. Only downloaded packages stay, up
   to 3 GB.

**`--tests`** is for a pytest run that has to prove something. It is believed only
if every test found has exactly one result and the command left the content as it
was. Otherwise the outcome is `incomplete`. `--report` has the counts, the names
that did not pass, and a digest of all names and results.

A run spread over several processes by `pytest-xdist` always ends as
`incomplete`: its main process sees the results, but not which tests were found.
Add `-n 0` at the end of the command, which also undoes an `-n` in the project's
settings. For more speed, start several runs, each with its own test files.

**When the connection drops, the run ends.** Its answer is `lost`, or
`not_started` if the command cannot have run yet. `lost` is neither passed nor
failed: ask again. Nothing is repeated on its own. `harness machines` shows how
the trips of the last 30 days ended.

### What cannot travel

| In the commit | Why it is refused | Instead |
| --- | --- | --- |
| A submodule | It is a pointer to another repository. That content is not in the commit. | Run it on this machine. |
| Files behind a filter, such as Git LFS | The commit holds only a pointer to them. A test that just asks whether the file is there would pass. | Run it on this machine. |
| Files that Git rewrites on checkout: `eol=crlf`, `ident`, `working-tree-encoding` | The file there would differ from the bytes in the commit, so the proof fails and names it. | Run it on this machine, or store those files as they should be and mark them `-text`. |

The first two are refused here, before anything connects. The third is found by
the proof there, before anything runs.

### Allow a machine

In `host.toml` on this machine, one table for each:

```toml
[machines.big]
ssh = "big"                       # a name from ~/.ssh/config that needs no password
folder = "harness-trips"          # ours there, in the home folder or absolute
python = "/usr/bin/python3.15"    # the version this harness needs
uv = ".local/bin/uv"
checkouts = ["~/code/project"]    # whose commits may go there, with all their worktrees
```

A checkout is known by its folder and not by the address of its remote, which
anyone can change in a clone. The other machine needs Linux with systemd, a user
service manager, Git, and a shell that prints nothing by itself. Set its `[room]`
there. `harness machines` then asks every listed machine as well.

## What holds a run

Each run is one transient service of your user service manager. Everything it
starts is inside, also a process that opens a session of its own. All of it is
ended when the command ends, at a limit, or when `harness run` ends. A
caller that is stopped or hangs for 30 seconds loses its run, because it no
longer says that it is there. The service starts empty and gets its command only
when the manager lists it, so a caller that dies before leaves nothing that could
still begin. The service manager is the only record of runs,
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
| `room_too_few_processors` | You are kept to fewer processors than you ask for. Ask for fewer cores, or start it without `taskset`. With `processors=0`, `only_on_cpus` and your own processors exclude each other. |
| `room_disk_never_enough` | The whole file system is smaller than what you ask for plus `keep_free_disk_gb`. Start it in a folder on a larger one. |
| `room_no_such_folder` | The folder to start in is gone. |
| `room_no_inner_run` | A run inside a run could not get a group of its own. Call the command itself there, without `harness run`. The outer run holds it. |
| `room_settings_invalid` | Correct the named setting in `host.toml`. With `reason=never_met`, `with` names the other setting it cannot go together with. |
| `host_settings_invalid` | `host.toml` has a part that nobody knows (`known` lists them), or is not TOML. |
| `room_pause_unreadable` | Correct the pause file or its folder. |
| `room_run_unreadable` | A run was started by another version of the harness. Wait for it to end. |
| `machine_settings_invalid` | Correct the named setting of that machine in `host.toml`. |
| `machine_not_for_this_checkout` | The machine's owner has to list this checkout. |
| `content_has_submodule`, `content_has_filter` | See [what cannot travel](#what-cannot-travel). |
| `connection_…` | `closed`: the line broke or the other end stopped. `silent`: 30 seconds without a sign of life. `one_way`: it no longer heard us. `stuck`: alive, but no answer long after its own limits. `not_understood`: something else spoke first, such as a greeting of the shell. |
| `room_place_lost` | Somebody removed the waiting file. Ask again. |
