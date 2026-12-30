# Run a job on another machine

## Allow a machine

Choose a receiver you trust with the whole commit. It needs Linux, a systemd user manager
and a quiet shell over passwordless SSH. Set its `[room]` limits with `harness machines --set-up`.
If the file exists, add the proposed lines and replace it atomically.

On the sender, in `~/.config/agent-harness/host.toml`, name the destination and allowed local checkouts.

```toml
[machines.big]
ssh = "big"
folder = "harness-trips"
python = "/usr/bin/python3.15"
uv = ".local/bin/uv"
checkouts = ["~/code/project"]
any = true
```

Worktrees count too. Use `[helpers.big]` for a receiver limited to those projects.
Omit `any` to require an explicit destination. For WSL add `shell = "wsl.exe -- bash -ls"`
and keep the work folder on Linux storage.

## Which machine has room

Start no new agent once CPU, memory, disk or T3’s main thread reaches 80% use.
Set thresholds under `[machine_table]` in each machine’s `host.toml`. The default CPU limit can be as high as 95%.
For example, `cpu_pct = [50, 80]` and `t3_main = [50, 80]` give percentages for partly used and full.
For `memory_free_gb` and `disk_free_gb` use remaining GiB, for example `[61, 24.6]`
on a 123 GiB device. Set `backing_volume` to the mount point behind a virtual disk.

## Wherever there is room

Match `--need` to the receiver’s `can` list under `[room]`. `--disk` reserves space only where
the command starts. Larger writes can still fill the disk.

Use `--on auto` only for repeatable work. A broken connection can trigger another run elsewhere.
After a lost reply, check for changes outside the job folder before retrying.

## Let another project go first

With `pause_file = "~/check-room/pause"` in `[room]`, create the parent folder and run
`flock -s -o ~/check-room/pause COMMAND`. Keep `flock` running until the command ends.
The `-o` prevents children from holding the pause indefinitely. Running jobs continue.
