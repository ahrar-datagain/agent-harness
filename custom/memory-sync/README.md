# Shared Claude memory across machines

These optional scripts synchronize a global `CLAUDE.md` and selected project
memory between trusted machines using Syncthing 2.x over Tailscale. Installing
Harness leaves them inactive. Each peer can read and change the entire shared
folder, including instructions. Review the files and membership before sharing.
Keep private account data, keys, unrelated projects and backup folders outside it.

A project uses the same key on each machine even when checkout paths differ.
The scripts set `autoMemoryDirectory` in the project's `.claude/settings.local.json`.
[Claude Code’s memory guide](https://code.claude.com/docs/en/memory) explains
workspace trust, access restrictions and the first 200 lines or 25 KB of
`MEMORY.md`. Check the resolved directory in a fresh trusted session with
`/memory`. A linked global instructions file and a project memory directory
are separate.

## Prepare each machine

Use Python 3.11 or newer. Run the following from `custom/memory-sync`. Install
the verified [Syncthing release](https://syncthing.net/downloads/) in
`~/.local/bin`. Use a dedicated Syncthing home on every peer. Stop here if a
different instance already uses the intended folder or ports.

```sh
umask 077
state="$HOME/.local/state/agent-memory/syncthing"
mkdir -p "$HOME/.config/agent-memory"
"$HOME/.local/bin/syncthing" generate --home="$state" --no-port-probing
"$HOME/.local/bin/syncthing" device-id --home="$state"
```

Copy [the template](devices.example.json) to
`~/.config/agent-memory/devices.json` on each machine and replace every
placeholder with a peer's real ID and its Tailscale IP. Use the same list
everywhere. Do not start synchronization yet. Keys and machine names start
with an ASCII letter or digit and may contain letters, digits, dots, hyphens
and underscores. Use physical directories without symlinks.

## Create the initial copy once

On the machine with the best index, provide each project's old memory folders
as separate sources. Use private offline copies from the other machines.
Only specify sources that exist. For example, with `base` and `peer` set to
the two directories, run

```sh
python3 -IB merge_seed.py "$HOME/agent-memory/projects" "$HOME/agent-memory-backup" \
  demo "laptop=$base" "server-a=$peer"
```

The first source supplies `MEMORY.md`. The newest note wins. If modification
times tie, the lexically last machine name wins. Review
`~/agent-memory-backup/report-demo.txt` and the losing copies in
`conflicts/demo/`. Check `merged-index.md` and its pointer near the start of
`MEMORY.md`. Shorten an oversized index before linking, and move what only the index
says into a note first. The merge stages its work and refuses a nonempty destination.

Once a project is linked, [`harness memory`](../../docs/memory.md) no longer reads its
notes and says so: it serves only notes in Claude Code's own folder for the project.

Review and copy the intended global rules to `~/agent-memory/CLAUDE.md` on
this first machine. Do not replace an existing shared file without comparing it.

## Start the dedicated instance

On the **initial Linux machine** with the prepared files, run

```sh
bash st_server.sh --seeded laptop "demo=$HOME/work/demo"
```

On each **joining Linux machine**, leave `~/agent-memory` empty and omit
`--seeded`. For example, run

```sh
bash st_server.sh server-a "demo=$HOME/work projects/demo"
```

The installer checks the machine's ID and folder before configuring it.
It installs only the dedicated user units. The GUI is on
`127.0.0.1:8384`. Its user is `agent-memory` and its password stays in
`~/.config/agent-memory/gui-password`. The sync port is TCP 22000 on the
selected Tailscale address. Discovery, relays, NAT traversal, reports and
automatic upgrades are disabled. Keep Syncthing updated yourself.
[Staggered versioning](https://docs.syncthing.net/users/versioning.html)
retains old versions for up to 30 days after remote changes.

On **macOS**, generate and store a private GUI password in the same file.
With the dedicated instance stopped, replace `laptop` with its local name.

```sh
mkdir -p "$HOME/agent-memory/.stfolder" "$HOME/.local/share/agent-memory"
"$HOME/.local/bin/syncthing" generate --home="$state" --no-port-probing \
  --gui-user=agent-memory --gui-password=- < "$HOME/.config/agent-memory/gui-password"
python3 -IB st_config.py "$state/config.xml" "$HOME/.config/agent-memory/devices.json" \
  laptop "$HOME/agent-memory"
cp memory_files.py memory_link.py "$HOME/.local/share/agent-memory/"
python3 -IB memory_link.py plan "demo=$HOME/work/demo"
```

Use a launchd agent for `syncthing serve` with the same `--home`,
`--no-browser`, `--no-restart` and `--no-upgrade`. Set RunAtLoad and KeepAlive.
Run the installed `memory_link.py scheduled` hourly with a second launchd agent
and a Python 3.11+ interpreter. Use absolute paths.

## Verify and link

Compare the relative file names and SHA-256 hashes of the shared rules and
project notes on each machine. An empty folder can also show 100% complete.
After they match, use each machine's own project path.

```sh
python3 -IB "$HOME/.local/share/agent-memory/memory_link.py" link "demo=$HOME/work/demo"
```

Linking saves original settings and global rules under `~/agent-memory-backup`
before changing them. A missing shared rules file leaves local rules alone.
The hourly drain skips projects until they point to the shared folder. It
imports new or newer notes from old sessions, preserves displaced copies and
keeps the existing indexes. A local checkpoint prevents an unchanged note
from reappearing after deletion by a peer. Concurrent edits on different
machines can still create `*.sync-conflict-*` copies. Reconcile them manually.
A first import cannot infer deletions made before its checkpoint.

To add a project, link the first copy and wait for its contents to reach
the others before linking them. Run `memory_link.py plan` with the complete
list of quoted `KEY=PROJECT` arguments on each machine. If the Linux timer
was never enabled, enable `agent-memory-drain.timer` after linking.

To add a peer, update the device list everywhere. Stop each existing
dedicated instance, rerun the `st_config.py` command with its own local name,
then restart it. Use the joining steps on the new machine. The configuration
tool refuses unrelated folders and silent removal of existing devices.

## Undo on one machine

Stop the dedicated units with
`systemctl --user disable --now agent-memory-drain.timer agent-memory-syncthing.service`
on Linux or unload the two launchd agents on macOS. Wait for any drain in
progress to finish. Review each project's settings against the corresponding
`~/agent-memory-backup/settings/<key>/settings.local.json`. Restore just the
previous `autoMemoryDirectory` value or remove the field if it was absent.
Copy any new shared notes you need before switching back. Replace only the
instructions link you created with your saved `~/agent-memory-backup/CLAUDE.md`.
Remove any extra profile links created by this setup. Original old memory
directories were left in place.
