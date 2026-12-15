# Shared Claude memory across machines

One Claude Code memory and one global `CLAUDE.md` for every agent machine, kept in sync live by
Syncthing over a Tailscale network. It lives on the `custom` branch.

## How it works

- `~/agent-memory/` is the same on every machine:
  - `CLAUDE.md`: global rules. `~/.claude/CLAUDE.md` is a link to it. Each extra Claude account
    (`~/.claude-<name>/CLAUDE.md`) links to `~/.claude/CLAUDE.md`.
  - `projects/<key>/`: one memory folder per project, for example `projects/acme`.
- Each project folder's `.claude/settings.local.json` sets `autoMemoryDirectory` to
  `~/agent-memory/projects/<key>`. This is Claude's own setting, not a link: Claude's Write and
  Edit tools refuse to write through a linked memory folder.
- The same project may sit at a different path on each machine (`~/Desktop/work/acme` on a laptop,
  `~/work/acme` on a server). The key, not the path, joins them.
- Syncthing (folder id `agent-memory`, every machine shares with every other) listens only on the
  machine's tailnet address, port 22000. Global and local discovery, relays, NAT traversal, usage
  and crash reports and auto-upgrade are off. The GUI is on `127.0.0.1:8384` with a password in
  `~/.config/agent-memory/gui-password`. Staggered versioning keeps old copies for 30 days in
  `~/agent-memory/.stversions/`.
- An hourly drain job copies notes that sessions started before the switch still write to the old
  per-path folders (`~/.claude/projects/<slug>/memory`). It never deletes and never overwrites
  `MEMORY.md`. It lists new notes in `merged-index.md`.

## Files

| File | What it does |
|---|---|
| `devices.example.json` | Shape of the machine list. Keep the real one at `~/.config/agent-memory/devices.json`, never in the repository. |
| `merge_seed.py` | One-time merge of several machines' memory folders for one project. The first source is the base and keeps its `MEMORY.md`. The newest copy of a note wins and the others go to the backup's `conflicts/`. Notes only other machines had are listed in `merged-index.md`, linked from line 2 of `MEMORY.md`, inside Claude's 200-line / 25 KB load limit. |
| `st_config.py` | Hardens a freshly generated Syncthing `config.xml` and adds the machines and the folder. Run it before the first start. |
| `st_server.sh` | Linux setup: empty `~/agent-memory`, GUI password, `st_config.py`, systemd user units for Syncthing and the drain timer, start. |
| `memory_link.py` | `link`: seed a new project's shared folder from its old one, set `autoMemoryDirectory`, link `CLAUDE.md`, drain. `drain`: the hourly job. |

## First setup

1. On every machine, install Syncthing 2.x for the user from the release archive and check it
   against `sha256sum.txt.asc`. Run `syncthing generate --no-port-probing` and
   `syncthing device-id`. Do not start it yet.
2. Write `~/.config/agent-memory/devices.json` on every machine (same content everywhere).
3. On the machine with the best memory, merge each project once:
   `merge_seed.py ~/agent-memory/projects ~/agent-memory-backup <key> here=<old dir> other=<copy> ...`
   Copy `~/.claude/CLAUDE.md` to `~/agent-memory/CLAUDE.md`, then configure with `st_config.py`
   and start Syncthing.
4. On each other machine, with an empty `~/agent-memory`:
   `st_server.sh <name> <key>=<project dir> ...` (Linux). Wait until its file hashes match the
   first machine's. A "100%" figure is not enough: it also shows for an empty folder.
5. Then, on every machine: `python3 ~/.local/share/agent-memory/memory_link.py link <key>=<project dir> ...`

On a Mac, run Syncthing and the drain from launchd agents (`syncthing serve --no-browser
--no-restart`, `RunAtLoad`, `KeepAlive`; drain with `StartInterval` 3600). For a busy host, add a
systemd drop-in with CPU and memory limits before step 4.

## Add a project

On every machine: `python3 ~/.local/share/agent-memory/memory_link.py link <key>=<project dir>`.
The first machine to link it seeds the shared folder from its old memory. On the others, link it
after that has synced. Then add `<key>=<project dir>` to that machine's drain job.

## Add a machine

Add it to `devices.json` everywhere, re-run `st_config.py` on each existing machine (stop
Syncthing first, start it after), then do steps 1, 4 and 5 on the new one.

## Editing the shared files

- Edit `~/agent-memory/CLAUDE.md`, not `~/.claude/CLAUDE.md`: Claude's Edit and Write tools do
  not write through the link.
- Two machines writing the same note within seconds leave a `*.sync-conflict-*` copy next to it.
  Merge it by hand and delete the copy.

## Undo on one machine

```sh
systemctl --user disable --now syncthing agent-memory-drain.timer   # Linux
launchctl bootout gui/$(id -u)/<label>                              # Mac, for each agent
```

Remove `autoMemoryDirectory` from each project's `.claude/settings.local.json` (a
`settings.local.json.bak-memsync` copy is kept) and restore `~/.claude/CLAUDE.md` from the backup
folder. The old per-path memory folders are never changed.
