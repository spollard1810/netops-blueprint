#!/bin/sh
# Lab end host: data0 is a TAP interface whose frames travel to and from one switch port over UDP.
# Environment (set per host in lab/devices/compose.yaml):
#   LINK      "<local udp port>:<peer address>:<peer udp port>" (the switch end of the cable)
#   ADDRESS   the host's address on its VLAN (CIDR)
#   GATEWAY   the VLAN's gateway on the switch; every lab network (192.168.0.0/16) is reached through it
#   MAC       data0's MAC address (what the switch learns and Netdisco reports)
set -eu
: "${LINK:?}" "${ADDRESS:?}" "${GATEWAY:?}" "${MAC:?}"
local_port=${LINK%%:*} rest=${LINK#*:}
peer=${rest%%:*} peer_port=${rest#*:}

ip tuntap add dev data0 mode tap
ip link set dev data0 address "$MAC" up
ip address add "$ADDRESS" dev data0
socat -b 9216 TUN,tun-name=data0,tun-type=tap,iff-no-pi,iff-up "UDP-DATAGRAM:$peer:$peer_port,bind=:$local_port" &
cable=$!
sleep 1
ip route add 192.168.0.0/16 via "$GATEWAY" dev data0
wait "$cable"
