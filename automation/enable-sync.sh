#!/bin/bash
set -eu
interval=$(jq -er '.interval_minutes | select(type == "number" and .>=1 and .<=1440)' state/platform.json)
cat >/etc/systemd/system/netops-sync.service <<'UNIT'
[Unit]
Description=Inventory observations to NetBox Data Files (no device admission)
After=docker.service network-online.target netops-boot.service
ConditionPathExists=/srv/netops/state/installed
ConditionPathExists=!/srv/netops/state/stopped
[Service]
Type=oneshot
WorkingDirectory=/srv/netops
ExecStart=/usr/local/bin/netopsctl sync
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
UMask=0077
ReadWritePaths=/srv/netops/state
InaccessiblePaths=/srv/netops/state/escrow /srv/netops/state/identity/data /srv/netops/state/foundation /var/run/docker.sock -/run/netops
TimeoutStartSec=12min
MemoryMax=512M
CPUQuota=75%
UNIT
cat >/etc/systemd/system/netops-sync.timer <<UNIT
[Unit]
Description=Refresh registered inventory feeds
[Timer]
OnBootSec=3min
OnUnitInactiveSec=${interval}min
RandomizedDelaySec=20s
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable netops-sync.timer
systemctl restart netops-sync.timer
