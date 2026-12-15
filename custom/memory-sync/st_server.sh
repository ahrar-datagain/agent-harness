#!/usr/bin/env bash
# Linux setup for one machine: hardened Syncthing for ~/agent-memory plus the hourly drain timer.
# usage: st_server.sh <self-name> [<key>=<project dir> ...]
#   needs ~/.config/agent-memory/devices.json (see st_config.py) and Syncthing in ~/.local/bin.
# Optional limits for a busy host: put a drop-in in ~/.config/systemd/user/syncthing.service.d/
# before running (for example CPUQuota=50%, MemoryMax=256M).
set -eu
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ME=$1; shift
DEVICES=~/.config/agent-memory/devices.json
for f in "$HERE/st_config.py" "$HERE/memory_link.py" "$DEVICES" ~/.local/bin/syncthing; do
  [ -e "$f" ] || { echo "missing $f"; exit 1; }
done
# A rerun after a failed attempt is fine: only Syncthing's own marker files may be present.
if [ -d ~/agent-memory ] && [ -n "$(ls -A ~/agent-memory | grep -vxE '\.stfolder|\.stignore')" ]; then
  echo "~/agent-memory already has files; join an empty folder only"; exit 1
fi
mkdir -p ~/agent-memory/.stfolder ~/.config/agent-memory ~/.local/share/agent-memory
printf '.DS_Store\n._*\n*.tmp\n*.swp\n' > ~/agent-memory/.stignore
chmod 700 ~/.config/agent-memory
[ -f ~/.config/agent-memory/gui-password ] || (umask 077; head -c 18 /dev/urandom | base64 > ~/.config/agent-memory/gui-password)
[ -f ~/.local/state/syncthing/config.xml ] || ~/.local/bin/syncthing generate --no-port-probing >/dev/null
~/.local/bin/syncthing generate --gui-user=agent-memory --gui-password="$(cat ~/.config/agent-memory/gui-password)" >/dev/null 2>&1
python3 "$HERE/st_config.py" ~/.local/state/syncthing/config.xml "$DEVICES" "$ME" "$HOME/agent-memory"
cp "$HERE/memory_link.py" ~/.local/share/agent-memory/memory_link.py
U=~/.config/systemd/user; mkdir -p $U
cat > $U/syncthing.service <<UNIT
[Unit]
Description=Syncthing (agent-memory, tailnet only)
After=network-online.target

[Service]
ExecStart=%h/.local/bin/syncthing serve --no-browser --no-restart
Restart=on-failure
RestartSec=5
SuccessExitStatus=3 4
RestartForceExitStatus=3 4
Nice=10

[Install]
WantedBy=default.target
UNIT
ARGS=""; for p in "$@"; do ARGS="$ARGS ${p/\~/%h}"; done
cat > $U/agent-memory-drain.service <<UNIT
[Unit]
Description=Copy newer Claude memory notes from old per-path folders into ~/agent-memory

[Service]
Type=oneshot
Nice=15
ExecStart=/usr/bin/python3 %h/.local/share/agent-memory/memory_link.py drain$ARGS
UNIT
cat > $U/agent-memory-drain.timer <<UNIT
[Unit]
Description=Hourly agent-memory drain

[Timer]
OnBootSec=10min
OnUnitActiveSec=1h

[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now syncthing.service >/dev/null 2>&1
[ $# -gt 0 ] && systemctl --user enable --now agent-memory-drain.timer >/dev/null 2>&1
sleep 5
systemctl --user is-active syncthing.service
ss -H -ltnup 2>/dev/null | grep -i syncthing | awk '{print $1, $5}'
echo "When ~/agent-memory matches another machine, run: python3 ~/.local/share/agent-memory/memory_link.py link $*"
