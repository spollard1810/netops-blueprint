#!/bin/sh
# Lab only: prove endpoint tracking on the lab switches. Run in a disposable guest from the repository root:
#   sh lab/endpoints_live.sh        # about 25 minutes: it waits for Netdisco's normal schedule, nothing is forced
#
# A test machine is plugged into lab-sw1 Ethernet2, moved to lab-sw2 Ethernet2, then unplugged. NetBox must show each
# step. It borrows the cables of lab-host-user1 and lab-host-user2, which are stopped meanwhile. A cable here cannot
# lose its link, so "unplugged" also shuts lab-sw2 Ethernet2 in the running config (never saved). Everything is put
# back at the end, also after a failure.
set -eu
cd "$(dirname "$0")/.."
PYTHONPATH=. state/venv/bin/python -m lab.release_review
LIMIT=${LIMIT:-1200} # seconds each step may take
mac=52:54:00$(od -An -N3 -tx1 /dev/urandom | tr ' ' ':') # a new one each run, so the test can be repeated
name=lab-host-probe
switch=172.31.0.12
admin=state/foundation/admin
work=$(mktemp -d)
printf '#!/bin/sh\ncat "%s/state/lab/lab_admin_password"\n' "$PWD" > "$work/askpass"
printf 'header = "Authorization: Bearer %s"\n' "$(cat "$admin/netbox-token")" > "$work/curl"
chmod 700 "$work/askpass"

port() { # port shutdown | no shutdown
  printf 'configure\ninterface Ethernet2\n%s\nend\n' "$1" |
    SSH_ASKPASS_REQUIRE=force SSH_ASKPASS="$work/askpass" ssh -Tq -o StrictHostKeyChecking=yes \
      -o UserKnownHostsFile=state/lab/switch_known_hosts -o PreferredAuthentications=password,keyboard-interactive \
      "admin@$switch" > /dev/null
}

restore() {
  docker rm -f "$name" > /dev/null 2>&1 || true
  port 'no shutdown' || echo "Could not reopen Ethernet2 on $switch: do it by hand" >&2
  docker start lab-host-user1 lab-host-user2 > /dev/null
  rm -rf "$work"
}
trap restore EXIT
trap 'exit 1' INT TERM

plug() { # plug WIRE_ADDRESS LINK ADDRESS GATEWAY
  docker rm -f "$name" > /dev/null 2>&1 || true
  docker run -d --name "$name" --init --cap-add NET_ADMIN --device /dev/net/tun --memory 64m \
    --network netops-lab-wire --ip "$1" -e "LINK=$2" -e "ADDRESS=$3" -e "GATEWAY=$4" -e "MAC=$mac" \
    netops/lab-host:1 > /dev/null
  docker exec -d "$name" ping -i 5 "$4"
}

row() { # the probe's row in NetBox as "status switch port moved"
  curl -fsS -K "$work/curl" "http://127.0.0.1:8081/api/plugins/netops/endpoints/?mac=$mac" | python3 -c '
import json, sys
for r in json.load(sys.stdin)["results"]:
    status = r["status"]
    print(status["value"] if isinstance(status, dict) else status, r["switch"], r["port"], "moved" if r["moved"] else "-")'
}

expect() { # expect STEP ROW, a pattern for the whole row
  start=$(date +%s)
  while :; do
    now=$(row || true)
    took=$(($(date +%s) - start))
    ! echo "$now" | grep -Eqx "$2" || { echo "ok   $1: '$now' after $((took / 60)) min $((took % 60)) s"; return; }
    [ "$took" -lt "$LIMIT" ] || { echo "FAIL $1: wanted '$2', NetBox shows '$now' after $LIMIT s" >&2; exit 1; }
    sleep 10
  done
}

docker stop lab-host-user1 lab-host-user2 > /dev/null

# Not as sure as "active" as long as the port also has the address of the machine whose cable it is.
found='(active|inferred)'
plug 172.31.255.21 10005:172.31.255.11:10005 192.168.10.99/24 192.168.10.1
expect 'plugged in' "$found lab-sw1 Ethernet2 -"

plug 172.31.255.23 10007:172.31.255.12:10007 192.168.12.99/24 192.168.12.1
expect 'moved' "$found lab-sw2 Ethernet2 moved"

docker rm -f "$name" > /dev/null
port shutdown
expect 'unplugged' 'missing lab-sw2 Ethernet2 moved'
echo 'Endpoint tracking works on the lab switches.'
