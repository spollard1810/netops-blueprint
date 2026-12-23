#!/bin/sh
# Lab only: prove that a switch added in SolarWinds is imported, polled and backed up with no other step.
# Run on the platform host from the repository root:
#   sh lab/onboard_live.sh          # about 25 minutes, most of it booting the switch and waiting for normal schedules
#   KEEP=1 sh lab/onboard_live.sh   # leave the new switch and its records in place
#   SNMPV3=1 sh lab/onboard_live.sh # the new switch answers SNMPv3 only, with the user Netdisco is set up with
#
# A new vEOS switch, lab-sw3, is started; nothing knows it. A simulated SolarWinds (lab/swis.py) lists it. The jobs
# `onboard` and `discover` are started once each, as their schedules would. Everything after that must happen by itself.
# VEOS_IMAGE_DIR: the directory lab/devices/compose.yaml uses.
set -eu
cd "$(dirname "$0")/.."
: "${VEOS_IMAGE_DIR:?set VEOS_IMAGE_DIR}"
LIMIT=${LIMIT:-1500} # seconds each step may take
admin=state/foundation/admin
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' state/foundation/compose.env)
name=lab-sw3 address=172.31.0.15 mac=52:54:00:31:1a:01
work=$(mktemp -d)
chmod 700 "$work"

root() { python3 -c 'import json; print(json.load(open("state/foundation/admin/openbao-init.json"))["root_token"])'; }
bao() { BAO_TOKEN=$(root) docker exec -i -e BAO_TOKEN "$project-openbao-1" bao "$@"; }
sql() { docker exec "$project-postgres-1" psql -U postgres -d "$1" -Atc "$2"; }
nb() { curl -fsS -K "$work/curl" -H 'Content-Type: application/json' "$@"; }

cleanup() {
  docker rm -f lab-solarwinds > /dev/null 2>&1 || true
  bao kv metadata delete -mount=netops solarwinds/read > /dev/null 2>&1 || true
  if [ -z "${KEEP:-}" ]; then
    docker rm -f "$name" lab-host-sw3 > /dev/null 2>&1 || true
    docker volume rm -f lab-sw3-disk > /dev/null
    id=$(nb "http://127.0.0.1:8081/api/dcim/devices/?name=$name" | python3 -c 'import json, sys; print(*[r["id"] for r in json.load(sys.stdin)["results"]])')
    [ -z "$id" ] || nb -X DELETE "http://127.0.0.1:8081/api/dcim/devices/$id/" > /dev/null
    docker exec "$project-nd-backend-1" /home/netdisco/bin/netdisco-do delete -d "$address" > /dev/null 2>&1 || true
    docker exec "$project-oxidized-1" targets forget "$address" > /dev/null || true
  fi
  rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' INT TERM

job() { # job PROJECT TEMPLATE: start it as its schedule would, wait, print its report
  python3 - "$1" "$2" <<'PY'
import json, sys, time, urllib.request
token = open("state/foundation/admin/semaphore-token").read().strip()
def call(path, body=None):
    request = urllib.request.Request("http://127.0.0.1:3001/api" + path, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(request, timeout=30).read())
project = next(p["id"] for p in call("/projects") if p["name"] == sys.argv[1])
template = next(t["id"] for t in call(f"/project/{project}/templates") if t["name"] == sys.argv[2])
task = call(f"/project/{project}/tasks", {"template_id": template, "message": "lab/onboard_live.sh"})["id"]
while (status := call(f"/project/{project}/tasks/{task}")["status"]) not in ("success", "error", "stopped"):
    time.sleep(3)
lines = [line["output"] for line in call(f"/project/{project}/tasks/{task}/output")]
print(f"job {sys.argv[2]}: {status}")
if status != "success":
    print("\n".join(lines[-30:]))
    sys.exit(1)
PY
}

expect() { # expect STEP COMMAND...: until the command succeeds
  step=$1; shift
  start=$(date +%s)
  until "$@" > /dev/null 2>&1; do
    [ $(($(date +%s) - start)) -lt "$LIMIT" ] || { echo "FAIL $step after $LIMIT s" >&2; exit 1; }
    sleep 10
  done
  took=$(($(date +%s) - start))
  echo "ok   $step after $((took / 60)) min $((took % 60)) s"
}
has() { [ -n "$(sql "$1" "$2")" ]; }
answers() { ssh-keyscan -T 3 "$address" 2> /dev/null | grep -q .; }
listed() { docker exec "$project-runner-1" grep -q "\"$name\"" /srv/inventory/devices.yml; }
target() { docker exec "$project-oxidized-1" grep -q "^$name," /run/oxidized/home/router.db; }
archived() { docker exec "$project-oxidized-1" test -s "/var/lib/oxidized/archive-state/$name.json"; }

printf 'header = "Authorization: Bearer %s"\n' "$(cat "$admin/netbox-token")" > "$work/curl"
[ "$(nb "http://127.0.0.1:8081/api/dcim/devices/?name=$name" | python3 -c 'import json, sys; print(json.load(sys.stdin)["count"])')" = 0 ] ||
  { echo "NetBox already has $name" >&2; KEEP=1; exit 1; }

# The switch: lab-sw2's configuration under another name, one end host on Ethernet2.
sed -e "s/lab-sw2/$name/g" -e "s/172\.31\.0\.12/$address/g" -e 's/192\.168\.12\./192.168.13./g' \
  -e 's/192\.168\.255\.7/192.168.255.17/; s/192\.168\.255\.5/192.168.255.15/' lab/devices/configs/lab-sw2.cfg > "$work/$name.cfg"
if [ -n "${SNMPV3:-}" ]; then
  # The v3 login of this installation (docs/platform.md, SNMP), and no community.
  sed -n 's/^NETDISCO_WITH_CONFIGURATION=//p' state/foundation/compose.env | python3 -c '
import json, sys
login = next(a for a in json.load(sys.stdin)["device_auth"] if a.get("user"))
auth, priv = login["auth"], login["priv"]
# vEOS refuses a user in a startup configuration that sets no engine ID.
print("snmp-server engineID local 80007571045254003100")
print("snmp-server group netops v3 priv")
print("snmp-server user %s netops v3 auth %s %s priv %s %s" % (login["user"], auth["proto"].lower(), auth["pass"], priv["proto"].lower(), priv["pass"]))
' > "$work/snmp"
  sed -i -e "/^snmp-server community/{r $work/snmp
d}" "$work/$name.cfg"
  ! grep -q '^snmp-server community' "$work/$name.cfg"
fi
chmod 755 "$work"; chmod 644 "$work/$name.cfg"
# shellcheck disable=SC2046 # one word per mount
docker run -d --name "$name" --hostname "$name" --device /dev/kvm -i --memory 2560m --network netops-mgmt --ip "$address" \
  -e SERIAL=LABSW3000001 -e SYSTEM_MAC=52:54:00:31:0e:00 -e MGMT_ADDRESS="$address" \
  -e LINKS='10021:172.31.255.30:10021 10022:172.31.255.31:10022' \
  -v "$(realpath "$VEOS_IMAGE_DIR"):/images:ro" -v "$work/$name.cfg:/etc/veos/startup-config:ro" -v lab-sw3-disk:/var/lib/veos \
  $(for s in lab_admin_password lab_ro_password lab_rw_password lab_snmp_community; do printf -- '-v %s/state/lab/%s:/run/secrets/%s:ro ' "$PWD" "$s" "$s"; done) \
  netops/veos-lab:1 > /dev/null
docker network connect --ip 172.31.255.14 netops-lab-wire "$name"
docker run -d --name lab-host-sw3 --init --cap-add NET_ADMIN --device /dev/net/tun --memory 64m --network netops-lab-wire \
  --ip 172.31.255.31 -e LINK=10022:172.31.255.14:10022 -e ADDRESS=192.168.13.11/24 -e GATEWAY=192.168.13.1 -e "MAC=$mac" \
  netops/lab-host:1 > /dev/null
docker exec -d lab-host-sw3 ping -i 5 192.168.13.1
expect 'the new switch booted' answers

# SolarWinds: a certificate from the platform's own CA, so the jobs trust it like any internal server.
umask 077
for file in root.crt root.key; do docker cp -q "$project-caddy-1:/data/caddy/pki/authorities/local/$file" "$work/$file"; done
printf 'subjectAltName=DNS:solarwinds.netops.internal\n' > "$work/ext"
openssl req -newkey rsa:2048 -nodes -subj /CN=solarwinds.netops.internal -keyout "$work/key.pem" -out "$work/csr" 2> /dev/null
openssl x509 -req -in "$work/csr" -CA "$work/root.crt" -CAkey "$work/root.key" -days 1 -extfile "$work/ext" -out "$work/cert.pem" 2> /dev/null
rm -f "$work/root.key"
password=$(openssl rand -hex 20)
printf '[{"NodeID": 4711, "IPAddress": "%s", "Caption": "%s", "SysName": "%s.example.net", "MachineType": "Arista vEOS", "custom": {"Site": "lab", "Building": "Rack room"}}]\n' \
  "$address" "$name" "$name" > "$work/nodes.json"
mkdir "$work/sim"; mv "$work/key.pem" "$work/cert.pem" "$work/nodes.json" "$work/sim/"; chmod 755 "$work/sim"; chmod 644 "$work/sim/"*
SWIS_PASSWORD=$password docker run -d --name lab-solarwinds --network "${project}_default" --network-alias solarwinds.netops.internal \
  -e SWIS_USER=import -e SWIS_PASSWORD -v "$PWD:/repo:ro" -v "$work/sim:/sim:ro" -w /repo -e PYTHONPATH=/repo --entrypoint python \
  "$(docker inspect --format '{{.Config.Image}}' "$project-runner-1")" -m lab.swis /sim/nodes.json /sim/cert.pem /sim/key.pem > /dev/null
printf '{"url": "https://solarwinds.netops.internal:17774", "username": "import", "password": "%s"}' "$password" |
  bao kv put -mount=netops solarwinds/read - > /dev/null

job NetOps onboard_check
! has netbox "select 1 from dcim_device where name='$name'" || { echo 'FAIL the check wrote to NetBox' >&2; exit 1; }
job 'NetOps write' onboard
expect 'NetBox has it, placed at its site' has netbox \
  "select 1 from dcim_device d join dcim_site s on s.id=d.site_id join dcim_location l on l.id=d.location_id where d.name='$name' and s.slug='lab' and l.name='Rack room'"
expect 'it is on the device list' listed
job NetOps discover
expect 'Oxidized recorded its host key and backs it up' target
expect 'its configuration is archived' archived
expect 'Netdisco read it' has netdisco "select 1 from device where ip='$address' and last_macsuck is not null"
expect 'its end host shows in NetBox' has netbox \
  "select 1 from netops_netbox_endpoint where mac='$mac' and switch='$name' and port='Ethernet2' and status='active'"
echo 'A switch added in SolarWinds is imported, polled and backed up by itself.'
