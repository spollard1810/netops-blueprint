#!/bin/bash
# Install the feed-sync units (deploy/ubuntu/netops-sync.*) and set their interval from state/platform.json.
set -eu
interval=$(jq -er '.interval_minutes | select(type == "number" and .>=1 and .<=1440)' state/platform.json)
install -m644 deploy/ubuntu/netops-sync.service deploy/ubuntu/netops-sync.timer /etc/systemd/system/
install -d /etc/systemd/system/netops-sync.timer.d
printf '[Timer]\nOnUnitInactiveSec=\nOnUnitInactiveSec=%smin\n' "$interval" > /etc/systemd/system/netops-sync.timer.d/interval.conf
systemctl daemon-reload
systemctl enable netops-sync.timer
systemctl restart netops-sync.timer
