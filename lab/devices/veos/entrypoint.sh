#!/bin/bash
# Boot one vEOS lab switch. First start only: copy the reviewed image to this switch's own disk and
# write its startup-config, serial number, system MAC and "ZTP off" onto the flash (ext4 partition 2),
# so the switch boots straight into its configuration. Later starts reuse the disk: changes saved with
# `write memory` (or by an approved job) survive restarts. Delete the volume to factory-reset.
#
# Environment (set per switch in lab/devices/compose.yaml):
#   SERIAL, SYSTEM_MAC   identity reported by `show inventory` / `show version`
#   MGMT_ADDRESS         the container's management-network address: SSH and SNMP are forwarded only there,
#                        so nothing on the cable network can reach the switch's management plane
#   LINKS                space-separated data ports: "<local udp port>:<peer address>:<peer udp port>"
#                        in Ethernet1, Ethernet2... order (a UDP tunnel per cable between containers)
# Secrets (files under /run/secrets): lab_admin_password, lab_ro_password, lab_rw_password, lab_snmp_community
set -euo pipefail
: "${SERIAL:?}" "${SYSTEM_MAC:?}" "${MGMT_ADDRESS:?}"
disk=/var/lib/veos/hda.raw
config=/etc/veos/startup-config

secret() { tr -d '\r\n' < "/run/secrets/$1"; }

if [ ! -s "$disk" ]; then
  echo "first start: preparing disk"
  qemu-img convert -O raw /images/hda.qcow2 "$disk.tmp"
  # Start of partition 2 (the eos_flash ext4 filesystem) from the MBR, in bytes.
  start=$(od -An -tu4 -j $((446 + 16 + 8)) -N4 "$disk.tmp" | tr -d ' ')
  flash="$disk.tmp?offset=$((start * 512))"
  work=$(mktemp -d)
  sed -e "s|@ADMIN_PASSWORD@|$(secret lab_admin_password)|" \
      -e "s|@RO_PASSWORD@|$(secret lab_ro_password)|" \
      -e "s|@RW_PASSWORD@|$(secret lab_rw_password)|" \
      -e "s|@SNMP_COMMUNITY@|$(secret lab_snmp_community)|" "$config" > "$work/startup-config"
  printf 'SERIALNUMBER=%s\nSYSTEMMACADDR=%s\n' "$SERIAL" "$SYSTEM_MAC" > "$work/veos-config"
  printf 'DISABLE=True\n' > "$work/zerotouch-config"
  for file in startup-config veos-config zerotouch-config; do
    debugfs -w -R "write $work/$file $file" "$flash" >/dev/null 2>&1
    debugfs -w -R "set_inode_field $file gid 88" "$flash" >/dev/null 2>&1
    debugfs -w -R "set_inode_field $file mode 0100660" "$flash" >/dev/null 2>&1
    grep -q 'Size:' <<< "$(debugfs -R "stat $file" "$flash" 2>/dev/null)" || { echo "failed to write $file" >&2; exit 1; }
  done
  rm -rf "$work"
  mv "$disk.tmp" "$disk"
fi

# Management1: QEMU user networking; SSH and SNMP on the management address reach the switch. restrict=on: the
# switch itself cannot open connections through it (no route from the lab to the host or the internet).
nics=(-netdev "user,id=mgmt,net=10.0.2.0/24,restrict=on,hostfwd=tcp:$MGMT_ADDRESS:22-:22,hostfwd=udp:$MGMT_ADDRESS:161-:161"
      -device "e1000,netdev=mgmt,mac=${SYSTEM_MAC%:*}:01")
index=1
for link in ${LINKS:-}; do
  IFS=: read -r local peer port <<< "$link"
  nics+=(-netdev "socket,id=e$index,udp=$peer:$port,localaddr=0.0.0.0:$local"
         -device "e1000,netdev=e$index,mac=${SYSTEM_MAC%:*}:$(printf '%02x' $((index + 1)))")
  index=$((index + 1))
done

exec qemu-system-x86_64 -name "$(hostname)" -enable-kvm -cpu host -smp 2 -m 2048 \
  -display none -monitor none -serial stdio \
  -drive "file=$disk,if=ide,format=raw" -cdrom /images/cdrom.iso -boot d \
  "${nics[@]}"
