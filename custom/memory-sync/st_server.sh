#!/usr/bin/env bash
# Join an empty folder using a dedicated Syncthing home and systemd user services.
# Usage: bash st_server.sh [--seeded] MACHINE [KEY=PROJECT ...]
set -euo pipefail
umask 077
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
seeded=0
if [[ ${1:-} == --seeded ]]; then seeded=1; shift; fi
me=${1:?provide the machine name}
shift
conf="$HOME/.config/agent-memory"
tools="$HOME/.local/share/agent-memory"
sthome="$HOME/.local/state/agent-memory/syncthing"
sync="$HOME/.local/bin/syncthing"
memory="$HOME/agent-memory"
units="$HOME/.config/systemd/user"

for file in "$here"/{st_config,memory_link,memory_files}.py "$conf/devices.json" "$sync" "$sthome/config.xml"; do
  [[ -f "$file" ]] || { echo "Missing $file. Follow the first setup steps." >&2; exit 1; }
done
for file in "$units"/agent-memory-{syncthing.service,drain.service,drain.timer} "$memory" "$conf" "$tools" "$sthome" "$memory/.stignore" "$memory/.stfolder" "$conf/gui-password"; do
  [[ ! -L "$file" ]] || { echo "Refusing a linked setup path." >&2; exit 1; }
done
if systemctl --user is-active --quiet agent-memory-syncthing.service; then
  echo "Stop the dedicated instance before changing its configuration." >&2
  exit 1
fi
if (( seeded )); then
  [[ -f "$memory/CLAUDE.md" && ! -L "$memory/CLAUDE.md" && -d "$memory/projects" ]] || {
    echo "Expected reviewed global instructions and a seeded projects directory." >&2; exit 1;
  }
else
shopt -s nullglob dotglob
for file in "$memory"/*; do
  case "${file##*/}" in
    .stfolder|.stignore) ;;
    *) echo "Join an empty memory folder only." >&2; exit 1 ;;
  esac
done
fi
mkdir -p "$memory" "$tools" "$units"
chmod 700 "$conf" "$tools" "$memory"
config=(python3 -IB "$here/st_config.py" "$sthome/config.xml" "$conf/devices.json" "$me" "$memory")
"${config[@]}" --preflight
python3 -IB "$here/memory_link.py" plan "$@"
mkdir -p "$memory/.stfolder"
if [[ ! -e "$memory/.stignore" ]]; then
  printf '.DS_Store\n._*\n*.tmp\n*.swp\n' > "$memory/.stignore"
fi
if [[ ! -e "$conf/gui-password" ]]; then
  head -c 18 /dev/urandom | base64 > "$conf/gui-password"
fi
[[ -s "$conf/gui-password" ]] || { echo "Missing GUI password." >&2; exit 1; }
chmod 600 "$conf/gui-password"
"$sync" generate --home="$sthome" --no-port-probing --gui-user=agent-memory --gui-password=- < "$conf/gui-password" >/dev/null
"${config[@]}"
install -m 600 "$here/memory_files.py" "$here/memory_link.py" "$tools/"

cat > "$units/agent-memory-syncthing.service" <<'UNIT'
[Unit]
Description=Syncthing for shared agent memory
After=network-online.target

[Service]
ExecStart="%h/.local/bin/syncthing" serve "--home=%h/.local/state/agent-memory/syncthing" --no-browser --no-restart --no-upgrade
Restart=on-failure
RestartSec=5
SuccessExitStatus=3 4
RestartForceExitStatus=3 4
Nice=10
UMask=0077

[Install]
WantedBy=default.target
UNIT
# Keep the project list in private JSON so spaces, percent signs and dollar
# signs in checkout paths never become systemd syntax.
cat > "$units/agent-memory-drain.service" <<'UNIT'
[Unit]
Description=Import changes from pre-migration memory folders

[Service]
Type=oneshot
Nice=15
UMask=0077
ExecStart=/usr/bin/python3 -IB "%h/.local/share/agent-memory/memory_link.py" scheduled
UNIT
cat > "$units/agent-memory-drain.timer" <<'UNIT'
[Unit]
Description=Hourly agent memory drain

[Timer]
OnBootSec=10min
OnUnitActiveSec=1h

[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now agent-memory-syncthing.service
if (( $# )); then
  systemctl --user enable --now agent-memory-drain.timer
fi
systemctl --user is-active agent-memory-syncthing.service
echo "After checking the shared file hashes, link each project as described in the README."
